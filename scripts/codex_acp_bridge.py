"""
Codex ACP Bridge for SolidFlow CAD Studio
=========================================
Drives @agentclientprotocol/codex-acp over JSON-RPC stdio, attaches SolidCraft's
MCP server (`solidflow_cad`), passes rendered 2D drawing images + extracted PDF
annotations, and streams build tool calls and status back to callers.
"""

import base64
import io
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

try:
    import drawing_evidence
    import model_validation
except ImportError:  # pragma: no cover - supports importing as scripts.*
    from scripts import drawing_evidence, model_validation

ROOT_DIR = Path(__file__).resolve().parent.parent

_DEFAULT_CODEX_OPTIONS = {
    "models": [
        {"value": "gpt-6.2-astra", "name": "6.2 Astra", "description": "Most capable for complex CAD & coding", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6.2-sol", "name": "6.2 Sol", "description": "Fast, go-to model for coding & CAD", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6.1-terra", "name": "6.1 Terra", "description": "Visual understanding & computer use", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6.1-sol", "name": "6.1 Sol", "description": "Previous gen coding & everyday work", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6-astra", "name": "6 Astra", "description": "Previous gen complex CAD & coding", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6-sol", "name": "6 Sol", "description": "Legacy coding & everyday work", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6-luna", "name": "6 Luna", "description": "Fast and affordable for easier tasks", "efforts": ["low", "medium", "high", "xhigh", "max"]},
        {"value": "gpt-5.6-luna", "name": "5.6 Luna", "description": "Legacy fast model for simpler tasks", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    ],
    "reasoning_efforts": [
        {"value": "low", "name": "Low", "description": "Fast responses with lighter reasoning"},
        {"value": "medium", "name": "Medium", "description": "Balanced speed and reasoning depth"},
        {"value": "high", "name": "High", "description": "Greater reasoning depth for complex parts"},
        {"value": "xhigh", "name": "Xhigh", "description": "Extra high reasoning depth"},
        {"value": "max", "name": "Max", "description": "Maximum reasoning depth"},
        {"value": "ultra", "name": "Ultra", "description": "Maximum reasoning with automatic delegation"},
    ],
    "fast_modes": [
        {"value": "off", "name": "Standard"},
        {"value": "on", "name": "Fast (1.5x)"},
    ],
    "default_model": "gpt-6.2-astra",
    "default_reasoning": "high",
    "default_fast_mode": "off",
}
_CACHED_CODEX_OPTIONS = None


def _kill_process_tree(proc):
    """Cleanly terminate a subprocess and any Windows .cmd child processes."""
    if not proc:
        return
    try:
        if proc.stdin:
            proc.stdin.close()
    except Exception:
        pass
    try:
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=5,
                )
            else:
                proc.terminate()
                proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream:
                stream.close()
        except Exception:
            pass


def find_codex_acp_cmd():
    """Locate the codex-acp executable (.cmd on Windows preferred for GUI/daemon spawns)."""
    candidates = [
        shutil.which("codex-acp.cmd"),
        shutil.which("codex-acp"),
    ]
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        candidates.append(str(Path(appdata) / "npm" / "codex-acp.cmd"))
        candidates.append(str(Path(appdata) / "npm" / "codex-acp"))

    for cand in candidates:
        if cand and Path(cand).exists():
            return str(Path(cand))
    return None


def get_codex_acp_status():
    """Return availability status without spawning a subprocess."""
    cmd = find_codex_acp_cmd()
    return {
        "available": bool(cmd),
        "command": cmd,
        "status": "READY" if cmd else "NOT INSTALLED",
    }


def list_codex_options(force_refresh=False, timeout_s=25):
    """
    Return all Codex ACP models, reasoning powers, and fast-mode options.
    Uses live `codex-acp` discovery when requested or uncached, falling back
    cleanly to defaults if `codex-acp` is unavailable.
    """
    global _CACHED_CODEX_OPTIONS
    if _CACHED_CODEX_OPTIONS and not force_refresh:
        return _CACHED_CODEX_OPTIONS

    codex_cmd = find_codex_acp_cmd()
    if not codex_cmd:
        return dict(_DEFAULT_CODEX_OPTIONS, source="default")

    proc = None
    try:
        env = os.environ.copy()
        env.setdefault("NO_BROWSER", "1")
        proc = subprocess.Popen(
            [codex_cmd],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT_DIR),
            env=env,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

        def rpc(mid, method, params):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                line = proc.stdout.readline()
                if not line:
                    return None
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("id") == mid and "method" not in msg:
                    return msg
            return None

        rpc(1, "initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "solidflow-studio", "version": "2.0"},
        })
        sess = rpc(2, "session/new", {"cwd": str(ROOT_DIR), "mcpServers": []})
        res = (sess or {}).get("result") or {}
        avail = (res.get("models") or {}).get("availableModels") or []
        cfg_opts = res.get("configOptions") or []

        efforts_by_model = {}
        for m in avail:
            mid = str(m.get("modelId") or "")
            match = re.match(r"^([^\[]+)\[([^\]]+)\]$", mid)
            if match:
                base, eff = match.group(1), match.group(2)
                efforts_by_model.setdefault(base, [])
                if eff not in efforts_by_model[base]:
                    efforts_by_model[base].append(eff)

        parsed_models = []
        parsed_efforts = []
        parsed_fast = []

        for opt in cfg_opts:
            oid = opt.get("id")
            if oid == "model":
                for item in opt.get("options") or []:
                    val = item.get("value")
                    if not val:
                        continue
                    parsed_models.append({
                        "value": val,
                        "name": item.get("name") or val,
                        "description": item.get("description") or "",
                        "efforts": efforts_by_model.get(val, ["low", "medium", "high", "xhigh", "max"]),
                    })
            elif oid == "reasoning_effort":
                for item in opt.get("options") or []:
                    val = item.get("value")
                    if val:
                        parsed_efforts.append({
                            "value": val,
                            "name": item.get("name") or val.title(),
                            "description": item.get("description") or "",
                        })
            elif oid == "fast-mode":
                for item in opt.get("options") or []:
                    val = item.get("value")
                    if val:
                        parsed_fast.append({
                            "value": val,
                            "name": "Fast (1.5x)" if val == "on" else "Standard",
                        })

        if any("ultra" in effs for effs in efforts_by_model.values()) and not any(
            e["value"] == "ultra" for e in parsed_efforts
        ):
            parsed_efforts.append({
                "value": "ultra",
                "name": "Ultra",
                "description": "Maximum reasoning with automatic delegation",
            })

        if parsed_models:
            _CACHED_CODEX_OPTIONS = {
                "models": parsed_models,
                "reasoning_efforts": parsed_efforts or _DEFAULT_CODEX_OPTIONS["reasoning_efforts"],
                "fast_modes": parsed_fast or _DEFAULT_CODEX_OPTIONS["fast_modes"],
                "default_model": "gpt-6.2-astra",
                "default_reasoning": "high",
                "default_fast_mode": "off",
                "source": "live",
            }
            return _CACHED_CODEX_OPTIONS
    except Exception:
        pass
    finally:
        _kill_process_tree(proc)

    return dict(_DEFAULT_CODEX_OPTIONS, source="default")


def _encode_pil_or_cv_to_png_b64(img_bgr, max_dim=1800):
    """Encode an OpenCV BGR/gray numpy array to base64 PNG, resizing if oversized."""
    import cv2

    h, w = img_bgr.shape[:2]
    scale = min(1.0, float(max_dim) / max(1, h, w))
    if scale < 1.0:
        img_bgr = cv2.resize(
            img_bgr,
            (max(1, int(w * scale)), max(1, int(h * scale))),
            interpolation=cv2.INTER_AREA,
        )
    ok, buf = cv2.imencode(".png", img_bgr)
    if not ok:
        return None
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _prepare_drawing_context(file_path, max_pages=3):
    """Extract PDF/image text, metadata, and up to max_pages PNG images for Codex ACP."""
    context = {
        "name": Path(file_path).name if file_path else "",
        "text": "",
        "target_vol": None,
        "problem_id": None,
        "callouts": [],
        "images": [],
    }
    if not file_path:
        return context

    path = Path(file_path)
    if not path.exists():
        return context

    try:
        import blueprint_analyzer
    except ImportError:
        from scripts import blueprint_analyzer

    img, text, target_vol, problem_id, callouts = blueprint_analyzer.extract_drawing_data(path, dpi=240)
    context["text"] = (text or "").strip()
    context["target_vol"] = target_vol
    context["problem_id"] = problem_id
    context["callouts"] = callouts or []

    if path.suffix.lower() == ".pdf":
        try:
            import cv2
            import fitz
            import numpy as np

            with fitz.open(str(path)) as doc:
                for page_idx in range(min(max_pages, len(doc))):
                    pix = doc[page_idx].get_pixmap(dpi=240)
                    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
                    if pix.n == 4:
                        bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
                    elif pix.n == 3:
                        bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
                    else:
                        bgr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
                    b64 = _encode_pil_or_cv_to_png_b64(bgr, max_dim=2200)
                    if b64:
                        context["images"].append((f"{path.name} (page {page_idx + 1})", b64))
        except Exception:
            if img is not None:
                b64 = _encode_pil_or_cv_to_png_b64(img, max_dim=2200)
                if b64:
                    context["images"].append((path.name, b64))
    elif img is not None:
        b64 = _encode_pil_or_cv_to_png_b64(img, max_dim=2200)
        if b64:
            context["images"].append((path.name, b64))

    return context


def _prepare_multi_drawing_context(file_paths, max_total_images=6):
    """Aggregate extracted text, target volume, and PNG images across multiple input files."""
    combined_sections = []
    target_vols = []
    images = []
    names = []

    per_file_pages = 3 if len(file_paths) <= 2 else 2
    for fp in file_paths:
        if not fp:
            continue
        ctx = _prepare_drawing_context(fp, max_pages=per_file_pages)
        names.append(ctx["name"])
        if ctx["target_vol"] and ctx["target_vol"] not in target_vols:
            target_vols.append(ctx["target_vol"])
        excerpt = ctx["text"][:3000] if ctx["text"] else "(No embedded text; inspect attached image)"
        combined_sections.append(f"--- File: {ctx['name']} ---\n{excerpt}")
        for label, b64 in ctx["images"]:
            if len(images) < max_total_images:
                images.append((label, b64))

    return {
        "names": names,
        "text": "\n\n".join(combined_sections),
        "target_vol": target_vols[0] if len(target_vols) == 1 else None,
        "target_vols": target_vols,
        "images": images,
    }


def _measure_solidcraft_result(solidcraft_args, sc_path):
    """Query SolidCraft for authoritative volume, bodies, and closed-solid verification."""
    cli_exe = solidcraft_args[0]
    is_live = "--connect" in solidcraft_args
    measured_vol = None
    is_closed = True
    body_count = 0
    measure_data = {}

    try:
        if is_live:
            proc = subprocess.Popen(
                solidcraft_args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            payload = (
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "solidflow-verify", "version": "1.0"},
                    },
                }) + "\n"
                + json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "measure", "arguments": {}},
                }) + "\n"
            )
            stdout, _ = proc.communicate(input=payload, timeout=20)
            for line in stdout.splitlines():
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("id") == 2 and "result" in msg:
                    txt = msg["result"].get("content", [{}])[0].get("text", "")
                    m_data = json.loads(txt) if txt else {}
                    measure_data = m_data
                    measured_vol = m_data.get("total", {}).get("volume_mm3")
                    bodies = m_data.get("bodies", [])
                    body_count = len(bodies)
                    if bodies:
                        is_closed = all(b.get("closed", True) for b in bodies)
        if (body_count == 0 or not measure_data) and sc_path and Path(sc_path).exists():
            res = subprocess.run(
                [cli_exe, "eval", str(sc_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            if res.returncode == 0 and res.stdout.strip():
                m_data = json.loads(res.stdout)
                measure_data = m_data
                measured_vol = m_data.get("total", {}).get("volume_mm3")
                bodies = m_data.get("bodies", [])
                body_count = len(bodies)
                if bodies:
                    is_closed = all(b.get("closed", True) for b in bodies)
    except Exception:
        pass

    return measured_vol, is_closed, body_count, measure_data


def _scan_saved_artifacts(output_dir, since_epoch, seed_paths=None):
    """Find .sc/.step artifacts created or updated during a build."""
    out = {}
    for p_str in seed_paths or []:
        p = Path(p_str)
        if p.exists() and p.stat().st_size > 0:
            out[str(p.resolve())] = {
                "name": p.name,
                "path": str(p.resolve()),
                "size_bytes": p.stat().st_size,
            }
    out_dir = Path(output_dir)
    if out_dir.exists():
        for ext in ("*.sc", "*.step"):
            for p in out_dir.glob(ext):
                if p.name.startswith("latest_model."):
                    continue
                try:
                    st = p.stat()
                    if st.st_size > 0 and st.st_mtime >= (since_epoch - 2.0):
                        out[str(p.resolve())] = {
                            "name": p.name,
                            "path": str(p.resolve()),
                            "size_bytes": st.st_size,
                        }
                except OSError:
                    continue
    return sorted(out.values(), key=lambda x: x["name"])


def _write_checkpoint(job_dir, state):
    """Persist resumable job state to job_dir/checkpoint.json."""
    try:
        cp_path = Path(job_dir) / "checkpoint.json"
        cp_path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def load_checkpoint(job_dir):
    """Load checkpoint.json from a job directory if it exists."""
    cp_path = Path(job_dir) / "checkpoint.json"
    if not cp_path.is_file():
        return None
    try:
        return json.loads(cp_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _snapshot_live_solidcraft(solidcraft_args, partial_sc_path):
    """Best-effort save of live SolidCraft Desktop canvas before aborting."""
    if not solidcraft_args or "--connect" not in solidcraft_args:
        return False
    try:
        proc = subprocess.Popen(
            solidcraft_args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        payload = (
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "solidflow-checkpoint", "version": "1.0"},
                },
            }) + "\n"
            + json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "save", "arguments": {"path": str(partial_sc_path)}},
            }) + "\n"
        )
        proc.communicate(input=payload, timeout=6)
        return Path(partial_sc_path).exists() and Path(partial_sc_path).stat().st_size > 0
    except Exception:
        return False


def _merge_usage_totals(prev_usage, curr_usage):
    """Accumulate token usage across initial + resumed build attempts."""
    prev = prev_usage or {}
    curr = curr_usage or {}
    merged = dict(curr)
    for key in ("total_tokens", "input_tokens", "cached_tokens", "output_tokens", "thought_tokens"):
        merged[key] = int(prev.get(key) or 0) + int(curr.get(key) or 0)
    return merged


def _iter_text_values(value):
    """Yield every string nested inside a tool-update payload."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_text_values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_text_values(item)


def _scan_measure_metrics(text):
    """Pull volume / closed / body count out of a measure tool result.

    A measure payload carries the authoritative value in ``total.volume_mm3`` and
    repeats a per-body ``volume_mm3`` for each entry in ``bodies``; prefer the
    total so a multi-body result is not reported as just its last body.
    """
    if not text or "volume_mm3" not in text:
        return None
    found = {}

    def as_volume(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def extract(node, depth=0):
        if depth > 6 or node is None:
            return
        if isinstance(node, list):
            for item in node:
                extract(item, depth + 1)
            return
        if not isinstance(node, dict):
            return

        total = node.get("total")
        if isinstance(total, dict):
            vol = as_volume(total.get("volume_mm3"))
            if vol is not None and "volume_mm3" not in found:
                found["volume_mm3"] = vol
        vol = as_volume(node.get("volume_mm3"))
        if vol is not None and "volume_mm3" not in found:
            found["volume_mm3"] = vol

        bodies = node.get("bodies")
        if isinstance(bodies, list):
            if "body_count" not in found:
                found["body_count"] = len(bodies)
            flags = [
                body.get("closed")
                for body in bodies
                if isinstance(body, dict) and isinstance(body.get("closed"), bool)
            ]
            if flags and "closed" not in found:
                found["closed"] = all(flags)

        for key, value in node.items():
            if key in ("total", "bodies"):
                continue
            if isinstance(value, (dict, list)):
                extract(value, depth + 1)

    def parse_json(blob):
        try:
            return json.loads(blob)
        except Exception:
            return None

    data = parse_json(text)
    if data is not None:
        extract(data)

    # The payload may itself be a JSON string nested in another JSON document.
    if "volume_mm3" not in found and data is not None:
        for blob in _iter_text_values(data):
            inner = parse_json(blob.strip())
            if inner is not None:
                extract(inner)
            if "volume_mm3" in found:
                break

    if "volume_mm3" not in found:
        match = re.search(
            r'volume_mm3\\?"?\s*:\s*(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)',
            text,
        )
        if match:
            try:
                found["volume_mm3"] = float(match.group(1))
            except ValueError:
                pass
    if "closed" not in found:
        match = re.search(r'closed\\?"?\s*:\s*(true|false)', text, re.IGNORECASE)
        if match:
            found["closed"] = match.group(1).lower() == "true"
    return found or None


def _choose_permission_option(options):
    """Select an allow option for non-interactive SolidCraft CAD tool execution."""
    if not options:
        return None
    for preferred in ("allow_always", "allow_once", "allow"):
        for opt in options:
            if opt.get("kind") == preferred or preferred in str(opt.get("optionId", "")).lower():
                return opt.get("optionId")
    return options[0].get("optionId")


def build_with_codex_acp(
    file_path=None,
    file_paths=None,
    prompt="",
    sc_path=None,
    step_path=None,
    solidcraft_args=None,
    workspace_dir=None,
    job_dir=None,
    on_event=None,
    codex_model="gpt-6.2-astra",
    reasoning_effort="high",
    fast_mode="off",
    timeout_s=2400,
    idle_timeout_s=240,
    cancel_event=None,
    on_process=None,
    resume_job_dir=None,
):
    """
    Run Codex ACP with `solidflow_cad` SolidCraft MCP attached to analyze a 2D
    blueprint or specification, model the 3D CAD solid live, verify geometry, and
    save `.sc` / `.step` artifacts.
    """
    def emit(event_type, data):
        if on_event:
            on_event(event_type, data)

    workspace_dir = Path(workspace_dir or ROOT_DIR).resolve()
    if not solidcraft_args:
        cli_path = r"C:\Program Files\SolidCraft\solidcraft-cli.exe"
        if not os.path.exists(cli_path):
            cli_path = "solidcraft-cli"
        solidcraft_args = [cli_path, "mcp", "--headless", "--allow-any-path"]

    resolved_paths = []
    for cand in list(file_paths or []) + ([file_path] if file_path else []):
        if cand:
            p = Path(cand)
            if p.exists() and p not in resolved_paths:
                resolved_paths.append(p)

    prev_checkpoint = None
    if resume_job_dir:
        resume_dir = Path(resume_job_dir).resolve()
        prev_checkpoint = load_checkpoint(resume_dir)
        if not resolved_paths and prev_checkpoint:
            for cand in prev_checkpoint.get("drawing_paths") or []:
                p = Path(cand)
                if p.exists() and p not in resolved_paths:
                    resolved_paths.append(p)
        job_dir = resume_dir
    elif job_dir is None:
        job_dir = workspace_dir / "output" / "jobs" / uuid.uuid4().hex
    job_dir = Path(job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    evidence_path = job_dir / "evidence.json"
    if resume_job_dir and evidence_path.is_file():
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    else:
        evidence = drawing_evidence.write_evidence_manifest(
            resolved_paths,
            job_dir,
            dpi=240,
            render_crops=True,
            search_dirs=[workspace_dir, workspace_dir / "frontend" / "uploads"],
        )

    ctx = _prepare_multi_drawing_context(resolved_paths)

    provisional_title = (
        f"Codex ACP: {ctx['names'][0]}"
        + (f" (+{len(ctx['names']) - 1} files)" if len(ctx["names"]) > 1 else "")
        if ctx["names"]
        else f"Codex ACP: {prompt[:40] or 'Custom Model'}"
    )
    emit("metrics", {
        "job_id": job_dir.name,
        "part_name": provisional_title,
        "phase": "modeling",
    })

    missing_references = list(evidence.get("missing_references") or [])
    if missing_references:
        validation = {
            "ok": False,
            "review_required": True,
            "needs_input": True,
            "missing_references": missing_references,
            "artifacts": {"ok": False, "checks": [], "findings": []},
            "checks": [],
            "requirements": {
                "total": 0,
                "passed": 0,
                "failed": 0,
                "unchecked": 0,
                "items": [],
            },
            "findings": [
                "Missing referenced drawing(s): " + ", ".join(missing_references)
            ],
            "evidence_path": str(evidence_path),
            "job_dir": str(job_dir),
        }
        validation_json = job_dir / "validation.json"
        validation["validation_path"] = str(validation_json)
        validation_json.write_text(
            json.dumps(validation, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        emit("validation", validation)
        emit("log", {
            "text": "[CODEX] Stopped before modeling: missing referenced drawing(s): "
                    + ", ".join(missing_references),
            "level": "warning",
        })
        return {
            "ok": False,
            "part_name": f"Codex ACP: {evidence.get('root_document') or 'Drawing set'}",
            "features": 0,
            "volume_mm3": None,
            "closed": False,
            "body_count": 0,
            "validation": validation,
            "review_required": True,
            "needs_input": True,
            "evidence": evidence,
            "evidence_path": str(evidence_path),
            "validation_path": str(validation_json),
            "job_dir": str(job_dir),
            "stop_reason": "input_required",
            "summary": "Missing referenced drawing(s): " + ", ".join(missing_references),
            "usage": {},
        }

    # Evidence and the missing-reference preflight are deterministic and must run
    # even when Codex ACP is not installed, so check for the agent afterwards.
    codex_cmd = find_codex_acp_cmd()
    if not codex_cmd:
        raise RuntimeError(
            "codex-acp is not installed. Run: npm install -g @agentclientprotocol/codex-acp"
        )

    mcp_command = solidcraft_args[0]
    mcp_args = list(solidcraft_args[1:])
    server_name = "solidflow_cad"

    env = os.environ.copy()
    env["INITIAL_AGENT_MODE"] = "agent-full-access"
    env.setdefault("NO_BROWSER", "1")

    run_start_epoch = time.time()
    output_dir = Path(sc_path).parent if sc_path else (workspace_dir / "output")
    prev_completed = list((prev_checkpoint or {}).get("completed_outputs") or [])
    prev_usage = (prev_checkpoint or {}).get("cumulative_usage") or {}
    partial_sc_path = job_dir / "partial.sc"
    checkpoint_state = {
        "job_id": job_dir.name,
        "job_dir": str(job_dir),
        "drawing_paths": [str(p) for p in resolved_paths],
        "prompt": prompt,
        "model": codex_model,
        "reasoning": reasoning_effort,
        "fast_mode": fast_mode,
        "sc_path": str(sc_path) if sc_path else "",
        "step_path": str(step_path) if step_path else "",
        "acp_session_id": (prev_checkpoint or {}).get("acp_session_id"),
        "completed_outputs": prev_completed,
        "partial_sc_path": str(partial_sc_path) if partial_sc_path.exists() else "",
        "status": "running",
        "failure_reason": "",
        "cumulative_usage": prev_usage,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _write_checkpoint(job_dir, checkpoint_state)

    if cancel_event and cancel_event.is_set():
        return {
            "ok": False,
            "cancelled": True,
            "part_name": "Build Cancelled",
            "features": 0,
            "volume_mm3": None,
            "closed": False,
            "body_count": 0,
            "stop_reason": "cancelled",
            "summary": "Build stopped before Codex ACP started.",
            "usage": {"model": codex_model, "reasoning": reasoning_effort, "total_tokens": 0},
        }

    proc = subprocess.Popen(
        [codex_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(workspace_dir),
        env=env,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    if on_process:
        try:
            on_process(proc)
        except Exception:
            pass

    session_id = None

    class _BuildCancelled(Exception):
        pass

    msg_queue = queue.Queue()
    stderr_lines = []

    def _stdout_reader():
        try:
            for line in proc.stdout:
                line = line.strip()
                if line:
                    msg_queue.put(line)
        finally:
            msg_queue.put(None)

    def _stderr_reader():
        try:
            for line in proc.stderr:
                line = line.strip()
                if line:
                    stderr_lines.append(line)
        except Exception:
            pass

    threading.Thread(target=_stdout_reader, daemon=True).start()
    threading.Thread(target=_stderr_reader, daemon=True).start()

    def send_json(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    text_buffer = []
    tool_calls_count = 0
    live_volume = None
    final_agent_messages = []
    usage_stats = {
        "model": codex_model,
        "reasoning": reasoning_effort,
        "context_used": 0,
        "context_size": 0,
        "total_tokens": 0,
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "thought_tokens": 0,
        "is_final": False,
    }

    def flush_text_buffer():
        if text_buffer:
            joined = "".join(text_buffer).strip()
            text_buffer.clear()
            if joined:
                final_agent_messages.append(joined)
                for seg in joined.splitlines():
                    seg = seg.strip()
                    if seg:
                        emit("log", {"text": f"[CODEX] {seg[:240]}", "level": "muted"})

    def wait_for_id(target_id, max_deadline):
        nonlocal tool_calls_count, live_volume
        last_activity = time.time()
        last_heartbeat = time.time()
        while True:
            if cancel_event and cancel_event.is_set():
                if session_id:
                    try:
                        send_json({
                            "jsonrpc": "2.0",
                            "method": "session/cancel",
                            "params": {"sessionId": session_id},
                        })
                    except Exception:
                        pass
                raise _BuildCancelled()
            now = time.time()
            rem_total = max_deadline - now
            rem_idle = idle_timeout_s - (now - last_activity)
            if rem_total <= 0:
                raise TimeoutError(f"Codex ACP exceeded {timeout_s}s overall build limit.")
            if rem_idle <= 0:
                raise TimeoutError(f"Codex ACP produced no output for {idle_timeout_s}s.")
            try:
                raw = msg_queue.get(timeout=min(0.4, rem_total, rem_idle))
                last_activity = time.time()
            except queue.Empty:
                if cancel_event and cancel_event.is_set():
                    raise _BuildCancelled()
                if proc.poll() is not None:
                    err_tail = " | ".join(stderr_lines[-3:])
                    raise RuntimeError(f"codex-acp exited unexpectedly ({proc.returncode}): {err_tail}")
                if time.time() - last_heartbeat >= 15.0:
                    last_heartbeat = time.time()
                    emit("heartbeat", {"elapsed_s": int(last_heartbeat - start_time)})
                continue

            if raw is None:
                if cancel_event and cancel_event.is_set():
                    raise _BuildCancelled()
                err_tail = " | ".join(stderr_lines[-3:])
                raise RuntimeError(f"codex-acp closed stdout unexpectedly: {err_tail}")

            try:
                msg = json.loads(raw)
            except Exception:
                continue

            # Response to our request
            if msg.get("id") == target_id and "method" not in msg:
                flush_text_buffer()
                if "error" in msg and msg["error"]:
                    raise RuntimeError(f"Codex ACP error: {msg['error']}")
                return msg

            # Incoming request from agent (e.g. permission prompt)
            if "method" in msg and "id" in msg:
                method = msg["method"]
                req_id = msg["id"]
                if method == "session/request_permission":
                    opts = msg.get("params", {}).get("options", [])
                    chosen = _choose_permission_option(opts)
                    if chosen:
                        send_json({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"outcome": {"outcome": "selected", "optionId": chosen}},
                        })
                    else:
                        send_json({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"outcome": {"outcome": "cancelled"}},
                        })
                else:
                    send_json({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
                    })
                continue

            # Notifications
            method = msg.get("method", "")
            params = msg.get("params", {})
            if method == "auth/status_update":
                state = params.get("state")
                if state:
                    emit("log", {"text": f"[CODEX] Auth state: {state}", "level": "muted"})
            elif method == "session/update":
                upd = params.get("update", {})
                utype = upd.get("sessionUpdate", "")

                if utype == "usage_update":
                    used = int(upd.get("used") or 0)
                    size = int(upd.get("size") or 0)
                    usage_stats["context_used"] = used
                    usage_stats["context_size"] = size
                    emit("usage", {
                        "model": usage_stats["model"],
                        "reasoning": usage_stats.get("reasoning", reasoning_effort),
                        "context_used": used,
                        "context_size": size,
                        "total_tokens": usage_stats["total_tokens"],
                        "input_tokens": usage_stats["input_tokens"],
                        "cached_tokens": usage_stats["cached_tokens"],
                        "output_tokens": usage_stats["output_tokens"],
                        "thought_tokens": usage_stats["thought_tokens"],
                        "is_final": False,
                    })

                elif utype == "agent_message_chunk":
                    chunk = upd.get("content", {})
                    if chunk.get("type") == "text":
                        txt = chunk.get("text", "")
                        text_buffer.append(txt)
                        if "\n" in txt:
                            flush_text_buffer()

                elif utype == "tool_call":
                    flush_text_buffer()
                    title = upd.get("title", "tool")
                    status = upd.get("status", "")
                    if "mcp__solidflow_cad__startup" in title and status == "failed":
                        err_txt = ""
                        for item in upd.get("content", []):
                            err_txt += item.get("content", {}).get("text", "")
                        raise RuntimeError(f"SolidCraft MCP startup inside Codex failed: {err_txt}")
                    tool_calls_count += 1
                    pct = min(92, 15 + tool_calls_count * 7)
                    emit("feature", {"index": tool_calls_count, "total": tool_calls_count + 2, "desc": title, "pct": pct})
                    emit("log", {"text": f"[CODEX -> TOOL] {title}", "level": "cherry"})

                elif utype == "tool_call_update":
                    status = upd.get("status", "")
                    if status in ("completed", "failed"):
                        title = upd.get("title", upd.get("toolCallId", "tool"))
                        lvl = "success" if status == "completed" else "warning"
                        emit("log", {"text": f"  -> {title}: {status}", "level": lvl})
                        if status == "completed":
                            tool_text = "\n".join(_iter_text_values(upd.get("content")))
                            raw_output = upd.get("rawOutput")
                            if isinstance(raw_output, str):
                                tool_text += "\n" + raw_output
                            found = _scan_measure_metrics(tool_text)
                            if found and found.get("volume_mm3") is not None:
                                volume = found["volume_mm3"]
                                if volume != live_volume:
                                    live_volume = volume
                                    metrics_payload = {
                                        "job_id": job_dir.name,
                                        "part_name": provisional_title,
                                        "volume_mm3": volume,
                                        "phase": "measured",
                                    }
                                    if "closed" in found:
                                        metrics_payload["closed"] = found["closed"]
                                    if "body_count" in found:
                                        metrics_payload["body_count"] = found["body_count"]
                                    emit("metrics", metrics_payload)
                        if status == "completed" and any(k in title.lower() for k in ("save", "export")):
                            seed = [c["path"] for c in prev_completed if c.get("path")]
                            checkpoint_state["completed_outputs"] = _scan_saved_artifacts(
                                output_dir, run_start_epoch, seed_paths=seed
                            )
                            checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                            _write_checkpoint(job_dir, checkpoint_state)
                            emit("checkpoint", {
                                "job_id": job_dir.name,
                                "completed_outputs": checkpoint_state["completed_outputs"],
                            })

    try:
        emit("stage", {"stage": 1, "status": "in-progress", "label": "Starting Codex ACP + SolidCraft MCP"})
        emit("log", {"text": f"[CODEX] Launching {Path(codex_cmd).name}...", "level": "cherry"})

        start_time = time.time()
        deadline = start_time + timeout_s
        send_json({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "solidflow-studio", "version": "2.0"},
            },
        })
        init_res = wait_for_id(1, deadline)
        agent_caps = (init_res.get("result") or {}).get("agentCapabilities") or {}
        supports_load = bool(agent_caps.get("loadSession"))
        resumed_via_acp = False
        prev_acp_session = (prev_checkpoint or {}).get("acp_session_id")

        if prev_checkpoint and prev_acp_session and supports_load:
            try:
                emit("log", {"text": f"[CODEX] Resuming ACP session {prev_acp_session[:12]}...", "level": "cherry"})
                send_json({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/load",
                    "params": {
                        "sessionId": prev_acp_session,
                        "cwd": str(workspace_dir),
                        "mcpServers": [
                            {
                                "name": server_name,
                                "command": mcp_command,
                                "args": mcp_args,
                                "env": [],
                            }
                        ],
                    },
                })
                wait_for_id(2, deadline)
                session_id = prev_acp_session
                resumed_via_acp = True
            except Exception as load_err:
                emit("log", {"text": f"[CODEX] ACP session/load unavailable ({load_err}); resuming from checkpoint.", "level": "muted"})

        if not resumed_via_acp:
            send_json({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {
                    "cwd": str(workspace_dir),
                    "mcpServers": [
                        {
                            "name": server_name,
                            "command": mcp_command,
                            "args": mcp_args,
                            "env": [],
                        }
                    ],
                },
            })
            sess_res = wait_for_id(2, deadline)
            session_id = sess_res["result"]["sessionId"]

        checkpoint_state["acp_session_id"] = session_id
        _write_checkpoint(job_dir, checkpoint_state)
        next_rpc_id = 3
        active_reasoning = reasoning_effort or "high"
        active_fast = fast_mode if fast_mode in ("off", "on") else "off"

        for cfg_id, cfg_val in (
            ("mode", "agent-full-access"),
            ("model", codex_model or "gpt-6.2-astra"),
            ("reasoning_effort", active_reasoning),
            ("fast-mode", active_fast),
        ):
            rid = next_rpc_id
            next_rpc_id += 1
            send_json({
                "jsonrpc": "2.0",
                "id": rid,
                "method": "session/set_config_option",
                "params": {"sessionId": session_id, "configId": cfg_id, "value": cfg_val},
            })
            try:
                cfg_res = wait_for_id(rid, deadline)
                for opt in (cfg_res.get("result", {}).get("configOptions") or []):
                    oid = opt.get("id")
                    if oid == "model" and opt.get("currentValue"):
                        usage_stats["model"] = opt["currentValue"]
                    elif oid == "reasoning_effort" and opt.get("currentValue"):
                        active_reasoning = opt["currentValue"]
                    elif oid == "fast-mode" and opt.get("currentValue"):
                        active_fast = opt["currentValue"]
            except RuntimeError as cfg_err:
                if cfg_id == "reasoning_effort" and cfg_val == "ultra":
                    # Legacy models (e.g. Luna) max out at `max`; clamp gracefully.
                    rid_fb = next_rpc_id
                    next_rpc_id += 1
                    send_json({
                        "jsonrpc": "2.0",
                        "id": rid_fb,
                        "method": "session/set_config_option",
                        "params": {"sessionId": session_id, "configId": "reasoning_effort", "value": "max"},
                    })
                    wait_for_id(rid_fb, deadline)
                    active_reasoning = "max"
                else:
                    raise cfg_err

        usage_stats["reasoning"] = active_reasoning
        usage_stats["fast_mode"] = active_fast
        emit("log", {
            "text": f"[CODEX] Active Model: {usage_stats['model']} | Power: {active_reasoning} | Fast: {active_fast}",
            "level": "cherry",
        })
        emit("usage", {
            "model": usage_stats["model"],
            "reasoning": active_reasoning,
            "context_used": 0,
            "context_size": 0,
            "total_tokens": 0,
        })
        emit("stage", {"stage": 1, "status": "completed", "label": "Codex ACP Session Ready"})

        emit("stage", {"stage": 2, "status": "in-progress", "label": "Codex ACP Analyzing & Modeling"})
        emit("log", {"text": "[CODEX] Sending high-DPI blueprint images & modeling instructions...", "level": "muted"})

        extracted_excerpt = ctx["text"][:4000] if ctx["text"] else "(No embedded PDF text extracted)"
        target_vol_line = (
            ", ".join(f"{v} mm^3" for v in ctx["target_vols"])
            if ctx["target_vols"]
            else "Not specified"
        )
        file_label = ", ".join(ctx["names"]) if ctx["names"] else "Text Specification"
        disk_paths_lines = "\n".join(f"- {p}" for p in resolved_paths) or "- (None)"
        image_index_lines = "\n".join(
            f"- Image {idx + 1}: {label}" for idx, (label, _) in enumerate(ctx["images"])
        ) or "- (No image attachments)"

        components = evidence.get("components") or []
        component_lines = "\n".join(
            f"- Item {item.get('item')}: {item.get('name')} -> "
            f"{item.get('resolved_document') or item.get('drawing') or 'no referenced drawing'}"
            for item in components
        ) or "- (No assembly items detected)"
        crop_paths = [
            crop.get("path")
            for document in evidence.get("documents", [])
            for crop in document.get("crops", [])
            if crop.get("path")
        ]
        crop_lines = "\n".join(
            f"- {job_dir / path}" for path in crop_paths[:18]
        ) or "- (No crops generated)"
        constraint_lines = "\n".join(
            f"- {constraint.get('kind')}: {constraint.get('text')}"
            for constraint in evidence.get("assembly_constraints", [])
        ) or "- (No assembly constraints detected)"
        evidence_summary = (
            f"- Detected document type: {evidence.get('document_type')}\n"
            f"- Detected units: {evidence.get('units') or 'unknown'}\n"
            f"- Needs OCR/visual dimension reading: {bool(evidence.get('needs_ocr'))}\n"
            f"- Missing references: {', '.join(evidence.get('missing_references') or []) or 'none'}\n"
            f"- Components:\n{component_lines}\n"
            f"- Assembly constraints:\n{constraint_lines}"
        )

        resume_block = ""
        if prev_checkpoint:
            prev_files = [
                f"- {c['name']} ({c['path']})"
                for c in (prev_checkpoint.get("completed_outputs") or [])
                if c.get("path") and Path(c["path"]).exists()
            ]
            partial_line = (
                f"- Partial canvas snapshot: {prev_checkpoint['partial_sc_path']} "
                f"(call `{server_name}` `open` on this path, then `inspect_design` & `measure {{}}` before continuing)\n"
                if prev_checkpoint.get("partial_sc_path") and Path(prev_checkpoint["partial_sc_path"]).exists()
                else ""
            )
            resume_block = (
                "\n=== RESUME FROM PREVIOUS CHECKPOINT ===\n"
                f"Previous run status: {prev_checkpoint.get('status')} ({prev_checkpoint.get('failure_reason') or 'stopped'})\n"
                f"Already saved & verified artifacts (DO NOT rebuild these):\n"
                + ("\n".join(prev_files) if prev_files else "- (None saved yet)")
                + "\n"
                + partial_line
                + f"New/updated user instruction: {prompt or '(Continue remaining work and save/export primary paths)'}\n"
                "Continue ONLY the remaining parts/features and finish by saving/exporting to the primary Save Paths.\n"
                "=== END RESUME CONTEXT ===\n\n"
            )

        judgment_override = ""
        if any(
            kw in (prompt or "").lower()
            for kw in (
                "do it as you want",
                "best judgment",
                "engineering judgment",
                "go ahead",
                "proceed anyway",
                "authorize",
                "ignore marking",
                "assume",
            )
        ):
            judgment_override = (
                "=== USER AUTHORIZATION: BEST ENGINEERING JUDGMENT ===\n"
                "The user explicitly authorized proceeding with your best engineering judgment for any minor ambiguities or non-geometric/marking callouts. "
                "Do NOT stop empty-handed. You MUST build, verify, save, and export the 3D B-Rep model, and document any assumptions in your final report.\n\n"
            )

        if resumed_via_acp:
            instructions = (
                f"{judgment_override}"
                f"{resume_block}"
                f"Primary Save Paths: Native SolidCraft (.sc): {sc_path} | AP242 STEP (.step): {step_path}\n"
                "Continue modeling from the current state, verify with `measure {}`, save & export, and summarize."
            )
            prompt_blocks = [{"type": "text", "text": instructions}]
        else:
            instructions = (
                f"You are an expert CAD engineer modeling a precise 3D mechanical part in SolidCraft using the `{server_name}` MCP tools.\n\n"
                f"{judgment_override}"
                f"{resume_block}"
                f"Input Drawings ({len(ctx['names'])} file(s)): {file_label}\n"
            f"Local Drawing File Paths (you may crop zoomed detail/section views with PyMuPDF `fitz` at 400 DPI if any callouts are small):\n{disk_paths_lines}\n"
            f"Evidence manifest (read this first): {evidence_path}\n"
            f"Job directory (contains evidence.json, evidence.md, and high-resolution crops): {job_dir}\n"
            f"User Notes: {prompt or '(None provided)'}\n"
            f"Target Volume (from drawings if present): {target_vol_line}\n"
            f"Detected drawing facts:\n{evidence_summary}\n"
            f"High-resolution crops (use these for small dimensions and section/detail views):\n{crop_lines}\n"
            f"Attached Drawing Images (overview only; prefer crops for small callouts):\n{image_index_lines}\n"
            f"Save Paths (MUST save & export before finishing):\n"
            f"- Native SolidCraft (.sc): {sc_path}\n"
            f"- AP242 STEP (.step): {step_path}\n\n"
            f"Extracted Drawing Text & Callouts (full copy is in evidence.json):\n{extracted_excerpt}\n\n"
            "Required Workflow:\n"
            f"1. Read `{evidence_path}` before modeling. Do not infer the part identity from a filename. Use the dimension tokens, resolved references, notes, and crops in that manifest.\n"
            f"2. Read `scripts/modeling_SKILL.md` and `scripts/modeling_reference.md` (or call `{server_name}` `skill_reference`) so every SolidCraft command, plane, axis, and coordinate convention is exact.\n"
            f"3. Call `{server_name}` `new_design` with {{}} to clear the canvas.\n"
            "4. Carefully read EVERY view (top, front, side, sections A-A/B-B, detail views, notes, units) across ALL attached files. Use the high-resolution crops for any small or ambiguous callout. If a referenced external drawing is missing, stop and report review_required instead of guessing.\n"
            "4b. Tabulated drawings: if the drawing contains a dimension/configuration table with multiple part numbers (e.g. P/N rows) and the user prompt does NOT restrict to one specific part number, do NOT stop to ask for part-number selection. Build each distinct dimensional configuration one by one (reuse the parameterized design via `set_param` when topology is shared, or `new_design` if topology changes; if two P/N rows have identical dimensions and differ only in material/compound/marking, do not rebuild from scratch), verify with `measure {}`, and save/export each unique geometry as `output/<PART_NUMBER>.sc` and `output/<PART_NUMBER>.step`. Finish by leaving the first/base part number saved/exported to the primary paths below so the studio export buttons and validation inspect it.\n"
            "4c. Best-judgment override: if the user prompt authorizes proceeding (e.g. 'do it as you want', 'use best judgment', 'go ahead', 'authorize ...', 'assume'), or for cosmetic/marking callouts that do not affect 3D B-Rep geometry, do NOT stop empty-handed — build, verify, save, and export the best engineering interpretation and list any assumptions in your final summary.\n"
            "5. If the evidence says the drawing is an assembly, create one closed body per component and keep the components separate. Do not merge a bonded component into its parent body. Preserve assembly notes such as bond-only-on-flat-surface constraints in the report.\n"
            "6. Work out all dimensions in mm (1 in = 25.4 mm), choose an origin-centered coordinate frame, and build cleanly in `batch` calls (`verbose: false`, named parameters and features). Verify each major stage with `measure {}`.\n"
            f"7. After all features (fillets, chamfers, grooves, notches, countersinks, pockets, bores) are built, call `{server_name}` `measure` (`closed: true`, bbox, volume) AND `{server_name}` `screenshot` (`{{\"source\": \"model\", \"view\": \"iso\", \"width\": 640, \"height\": 420}}`, plus `top` if interior features exist) to visually confirm the 3D geometry matches the drawing. Fix any discrepancies.\n"
            f"8. Call `{server_name}` `save` with {{\"path\": {json.dumps(str(sc_path))}}} and `export` with {{\"path\": {json.dumps(str(step_path))}}}.\n"
            "9. Reply concisely with the final part title, detected assembly components, key dimensions verified, unresolved dimensions, and measured volume."
        )

        prompt_blocks = [{"type": "text", "text": instructions}] if not resumed_via_acp else prompt_blocks
        if not resumed_via_acp:
            for _, b64_img in ctx["images"]:
                prompt_blocks.append({"type": "image", "data": b64_img, "mimeType": "image/png"})

        prompt_rpc_id = next_rpc_id
        send_json({
            "jsonrpc": "2.0",
            "id": prompt_rpc_id,
            "method": "session/prompt",
            "params": {"sessionId": session_id, "prompt": prompt_blocks},
        })
        prompt_res = wait_for_id(prompt_rpc_id, deadline)
        flush_text_buffer()

        p_result = prompt_res.get("result", {})
        usage_obj = p_result.get("usage") or {}
        if usage_obj:
            usage_stats["total_tokens"] = int(usage_obj.get("totalTokens") or 0)
            usage_stats["input_tokens"] = int(usage_obj.get("inputTokens") or 0)
            usage_stats["cached_tokens"] = int(usage_obj.get("cachedReadTokens") or usage_obj.get("cachedInputTokens") or 0)
            usage_stats["output_tokens"] = int(usage_obj.get("outputTokens") or 0)
            usage_stats["thought_tokens"] = int(usage_obj.get("thoughtTokens") or 0)
        quota_models = (p_result.get("_meta") or {}).get("quota", {}).get("model_usage") or []
        if quota_models:
            usage_stats["model"] = quota_models[0].get("model") or usage_stats["model"]
            tc0 = quota_models[0].get("token_count") or {}
            if not usage_stats["total_tokens"] and tc0:
                usage_stats["total_tokens"] = int(tc0.get("totalTokens") or 0)
                usage_stats["input_tokens"] = int(tc0.get("inputTokens") or 0)
                usage_stats["cached_tokens"] = int(tc0.get("cachedInputTokens") or 0)
                usage_stats["output_tokens"] = int(tc0.get("outputTokens") or 0)
                usage_stats["thought_tokens"] = int(tc0.get("reasoningOutputTokens") or 0)
            usage_stats["model_breakdown"] = [
                {
                    "model": m.get("model"),
                    "total_tokens": (m.get("token_count") or {}).get("totalTokens", 0),
                }
                for m in quota_models
            ]

        usage_stats["is_final"] = True
        if usage_stats["total_tokens"]:
            breakdown_txt = ""
            if usage_stats.get("model_breakdown"):
                breakdown_txt = " | By model: " + ", ".join(
                    f"{b['model']}={b['total_tokens']:,}" for b in usage_stats["model_breakdown"]
                )
            emit("log", {
                "text": (
                    f"[CODEX USAGE] Model: {usage_stats['model']} | "
                    f"Total: {usage_stats['total_tokens']:,} tokens "
                    f"(in: {usage_stats['input_tokens']:,}, cached: {usage_stats['cached_tokens']:,}, "
                    f"out: {usage_stats['output_tokens']:,}, reasoning: {usage_stats['thought_tokens']:,})"
                    + breakdown_txt
                ),
                "level": "cherry",
            })
        emit("usage", usage_stats)
        emit("stage", {"stage": 2, "status": "completed", "label": "Codex Modeling Complete"})

        emit("stage", {"stage": 3, "status": "in-progress", "label": "Verifying SolidCraft Output"})
        measured_vol, is_closed, body_count, measure_data = _measure_solidcraft_result(
            solidcraft_args, sc_path
        )
        measurement_json = job_dir / "measurement.json"
        measurement_json.write_text(
            json.dumps(measure_data, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        validation = model_validation.validate_model(
            evidence,
            measure_data,
            sc_path=sc_path,
            step_path=step_path,
        )
        validation["evidence_path"] = str(evidence_path)
        validation["measurement_path"] = str(measurement_json)
        validation["job_dir"] = str(job_dir)
        validation_json = job_dir / "validation.json"
        validation["validation_path"] = str(validation_json)
        validation_json.write_text(
            json.dumps(validation, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        emit("validation", validation)
        if not validation.get("ok") or validation.get("review_required"):
            emit("log", {
                "text": "[VALIDATION] Model requires review: "
                        + "; ".join(validation.get("findings", [])[:4]),
                "level": "warning",
            })
        emit("stage", {"stage": 3, "status": "completed", "label": "Output Verified"})

        stop_reason = prompt_res.get("result", {}).get("stopReason", "end_turn")
        summary_text = "\n\n".join(final_agent_messages)[-4000:] if final_agent_messages else ""
        part_title = provisional_title

        seed_paths = [c["path"] for c in prev_completed if c.get("path")]
        checkpoint_state["completed_outputs"] = _scan_saved_artifacts(
            output_dir, run_start_epoch, seed_paths=seed_paths
        )
        checkpoint_state["cumulative_usage"] = _merge_usage_totals(prev_usage, usage_stats)
        checkpoint_state["status"] = "completed" if validation.get("ok") else "failed"
        checkpoint_state["failure_reason"] = (
            "" if validation.get("ok") else "; ".join((validation.get("findings") or [])[:3])
        )
        checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_checkpoint(job_dir, checkpoint_state)

        needs_clarification = bool(validation.get("needs_input")) or (
            not validation.get("ok")
            and bool(summary_text.strip())
            and (
                body_count == 0
                or any(
                    kw in summary_text.lower()
                    for kw in ("confirm", "clarify", "please ", "which ", "review_required", "?")
                )
            )
        )
        if needs_clarification:
            validation["needs_input"] = True

        return {
            "ok": bool(validation.get("ok")),
            "job_id": job_dir.name,
            "part_name": part_title,
            "features": max(1, tool_calls_count),
            "volume_mm3": measured_vol,
            "closed": is_closed if body_count > 0 else True,
            "body_count": body_count,
            "validation": validation,
            "review_required": bool(validation.get("review_required")),
            "needs_input": needs_clarification,
            "resumable": not bool(validation.get("ok")),
            "completed_outputs": checkpoint_state["completed_outputs"],
            "evidence": evidence,
            "evidence_path": str(evidence_path),
            "validation_path": str(validation_json),
            "job_dir": str(job_dir),
            "stop_reason": stop_reason,
            "summary": summary_text,
            "usage": usage_stats,
        }
    except _BuildCancelled:
        flush_text_buffer()
        emit("log", {"text": "[CODEX] Build stopped by user. Saving checkpoint...", "level": "warning"})
        if _snapshot_live_solidcraft(solidcraft_args, partial_sc_path):
            checkpoint_state["partial_sc_path"] = str(partial_sc_path)
        seed_paths = [c["path"] for c in prev_completed if c.get("path")]
        checkpoint_state["completed_outputs"] = _scan_saved_artifacts(
            output_dir, run_start_epoch, seed_paths=seed_paths
        )
        checkpoint_state["cumulative_usage"] = _merge_usage_totals(prev_usage, usage_stats)
        checkpoint_state["status"] = "stopped"
        checkpoint_state["failure_reason"] = "Stopped by user"
        checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_checkpoint(job_dir, checkpoint_state)
        if usage_stats.get("total_tokens"):
            emit("usage", usage_stats)
        part_title = provisional_title
        return {
            "ok": False,
            "cancelled": True,
            "resumable": True,
            "job_id": job_dir.name,
            "job_dir": str(job_dir),
            "completed_outputs": checkpoint_state["completed_outputs"],
            "part_name": part_title,
            "features": tool_calls_count,
            "volume_mm3": None,
            "closed": False,
            "body_count": 0,
            "stop_reason": "cancelled",
            "summary": "Build stopped by user.",
            "usage": usage_stats,
        }
    except Exception as exc:
        flush_text_buffer()
        if _snapshot_live_solidcraft(solidcraft_args, partial_sc_path):
            checkpoint_state["partial_sc_path"] = str(partial_sc_path)
        seed_paths = [c["path"] for c in prev_completed if c.get("path")]
        checkpoint_state["completed_outputs"] = _scan_saved_artifacts(
            output_dir, run_start_epoch, seed_paths=seed_paths
        )
        checkpoint_state["cumulative_usage"] = _merge_usage_totals(prev_usage, usage_stats)
        checkpoint_state["status"] = "timed_out" if isinstance(exc, TimeoutError) else "failed"
        checkpoint_state["failure_reason"] = str(exc)[:300]
        checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_checkpoint(job_dir, checkpoint_state)
        raise
    finally:
        _kill_process_tree(proc)
