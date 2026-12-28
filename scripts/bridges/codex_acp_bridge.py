# Copyright (c) 2026 Upstage AI, Inc. \u00a9 All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Codex ACP bridge for SolidFlow CAD workspace.

Drives @agentclientprotocol/codex-acp (stdio JSON-RPC) with a CAD kernel MCP
server attached so a 2D blueprint or specification can be analyzed and modeled
live as a 3D CAD solid, then verified, saved (.sc / .sldprt), and exported
(.step).  The kernel is chosen by the caller: SolidCraft stays the default and
SolidWorks uses the same MCP tool contract.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import sys
import threading
import queue
import re
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import cv2
    import fitz  # PyMuPDF
    import numpy as np
except Exception:
    cv2 = None
    fitz = None
    np = None

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent.parent

PathLike = Any  # kept broad for JSON-serializable path strings


# ----------------------------------------------------------------------------
# PNG <-> base64 helpers
# ----------------------------------------------------------------------------

_DEFAULT_CODEX_OPTIONS = {
    "models": [
        {"value": "gpt-6.2-astra", "name": "6.2 Astra", "description": "Most capable for complex CAD & coding", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6.2-sol", "name": "6.2 Sol", "description": "Fast, go-to model for coding & CAD", "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]},
        {"value": "gpt-6-luna", "name": "6 Luna", "description": "Fast and affordable for easier tasks", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    ],
    "reasoning_efforts": [
        {"value": "low", "name": "Low", "description": "Fast responses with lighter reasoning"},
        {"value": "medium", "name": "Medium", "description": "Balanced speed and reasoning depth"},
        {"value": "high", "name": "High", "description": "Greater reasoning depth for complex parts"},
        {"value": "xhigh", "name": "Xhigh", "description": "Extra high reasoning depth"},
        {"value": "max", "name": "Max", "description": "Maximum reasoning depth"},
        {"value": "ultra", "name": "Ultra", "description": "Maximum reasoning with automatic delegation"},
    ],
    "fast_modes": [{"value": "off", "name": "Standard"}, {"value": "on", "name": "Fast (1.5x)"}],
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
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=5)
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
    candidates = [shutil.which("codex-acp.cmd"), shutil.which("codex-acp")]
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
    return {"available": bool(cmd), "command": cmd, "status": "READY" if cmd else "NOT INSTALLED"}


def list_codex_options(force_refresh=False, timeout_s=25):
    global _CACHED_CODEX_OPTIONS
    if _CACHED_CODEX_OPTIONS and not force_refresh:
        return _CACHED_CODEX_OPTIONS
    codex_cmd = find_codex_acp_cmd()
    if not codex_cmd:
        return dict(_DEFAULT_CODEX_OPTIONS, source="default")
    proc = None
    try:
        env = os.environ.copy(); env.setdefault("NO_BROWSER", "1")
        proc = subprocess.Popen([codex_cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT_DIR), env=env, text=True, encoding="utf-8", errors="replace", bufsize=1)
        def _drain_opts_stderr():
            try:
                for _ in proc.stderr:
                    pass
            except Exception:
                pass
        threading.Thread(target=_drain_opts_stderr, daemon=True).start()
        def rpc(mid, method, params):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n"); proc.stdin.flush()
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                line = proc.stdout.readline()
                if not line: return None
                try: msg = json.loads(line)
                except Exception: continue
                if msg.get("id") == mid and "method" not in msg: return msg
            return None
        rpc(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": {"name": "solidflow-studio", "version": "2.0"}})
        sess = rpc(2, "session/new", {"cwd": str(ROOT_DIR), "mcpServers": []})
        res = (sess or {}).get("result") or {}
        cfg_opts = res.get("configOptions") or []
        parsed_models, parsed_efforts, parsed_fast = [], [], []
        for opt in cfg_opts:
            oid = opt.get("id")
            if oid == "model":
                for item in opt.get("options") or []:
                    if item.get("value"): parsed_models.append({"value": item["value"], "name": item.get("name") or item["value"], "description": item.get("description") or "", "efforts": ["low","medium","high","xhigh","max","ultra"]})
            elif oid == "reasoning_effort":
                for item in opt.get("options") or []:
                    if item.get("value"): parsed_efforts.append({"value": item["value"], "name": item.get("name") or item["value"].title(), "description": item.get("description") or ""})
            elif oid == "fast-mode":
                for item in opt.get("options") or []:
                    if item.get("value"): parsed_fast.append({"value": item["value"], "name": "Fast (1.5x)" if item["value"] == "on" else "Standard"})
        if parsed_models:
            _CACHED_CODEX_OPTIONS = {"models": parsed_models, "reasoning_efforts": parsed_efforts or _DEFAULT_CODEX_OPTIONS["reasoning_efforts"], "fast_modes": parsed_fast or _DEFAULT_CODEX_OPTIONS["fast_modes"], "default_model": "gpt-6.2-astra", "default_reasoning": "high", "default_fast_mode": "off", "source": "live"}
            return _CACHED_CODEX_OPTIONS
    except Exception:
        pass
    finally:
        _kill_process_tree(proc)
    return dict(_DEFAULT_CODEX_OPTIONS, source="default")


def _choose_permission_option(options):
    """Select an allow option for non-interactive SolidCraft CAD tool execution."""
    if not options:
        return None
    for preferred in ("allow_always", "allow_once", "allow"):
        for opt in options:
            if opt.get("kind") == preferred or preferred in str(opt.get("optionId", "")).lower():
                return opt.get("optionId")
    return options[0].get("optionId")

def _encode_pil_or_cv_to_png_b64(img_bgr, max_dim=1800):
    """
    Reduce PNG dimensions if needed, then return base64-encoded PNG bytes.

    `img_bgr` may be a numpy BGR image (H,W,3), a PIL Image, or None.
    """
    if img_bgr is None:
        return ""
    if np is not None and isinstance(img_bgr, np.ndarray) and img_bgr.ndim == 3 and img_bgr.shape[2] in (3, 4):
        h, w = img_bgr.shape[:2]
        scale = min(1.0, float(max_dim) / max(1, h, w))
        if scale < 1.0:
            new_w = int(w * scale)
            new_h = int(h * scale)
            img_bgr = cv2.resize(img_bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
        if img_bgr.shape[2] == 4:
            img_bgr = cv2.cvtColor(img_bgr, cv2.COLOR_BGRA2BGR)
        # Encode small PNG
        ok, buf = cv2.imencode('.png', img_bgr, [cv2.IMWRITE_PNG_COMPRESSION, 3])
        if not ok:
            return ""
        data = buf.tobytes()
    elif np is not None and isinstance(img_bgr, np.ndarray) and img_bgr.ndim == 2:
        # Grayscale
        h, w = img_bgr.shape[:2]
        scale = min(1.0, float(max_dim) / max(1, h, w))
        if scale < 1.0:
            new_w = int(w * scale)
            new_h = int(h * scale)
            img_bgr = cv2.resize(img_bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode('.png', img_bgr, [cv2.IMWRITE_PNG_COMPRESSION, 3])
        if not ok:
            return ""
        data = buf.tobytes()
    else:
        import PIL.Image as PILImage
        if isinstance(img_bgr, PILImage.Image):
            img_pil = img_bgr
        else:
            img_pil = PILImage.fromarray(img_bgr)
        w, h = img_pil.size
        scale = min(1.0, float(max_dim) / max(1, h, w))
        if scale < 1.0:
            new_w = int(w * scale)
            new_h = int(h * scale)
            img_pil = img_pil.resize((new_w, new_h), PILImage.LANCZOS)
        buf = io.BytesIO()
        img_pil.save(buf, format='PNG', optimize=True)
        data = buf.getvalue()

    return base64.b64encode(data).decode('utf-8')


def _read_pdf_images_at_dpi(file_path, dpi=240, max_total_images=6):
    """Return a list of (label, base64_png) for up to max_total_images pages."""
    images: List[Tuple[str, str]] = []
    if fitz is None or cv2 is None or np is None:
        return images
    p = Path(file_path)
    if not p.exists():
        return images
    try:
        with fitz.open(str(p)) as doc:
            for page_idx in range(min(max_total_images, len(doc))):
                page = doc[page_idx]
                pix = page.get_pixmap(dpi=dpi)
                if pix is None:
                    continue
                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
                if pix.n == 4:
                    bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
                elif pix.n == 3:
                    bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
                else:
                    bgr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
                b64 = _encode_pil_or_cv_to_png_b64(bgr, max_dim=2200)
                if b64:
                    images.append((f"{p.name} (page {page_idx + 1})", b64))
    except Exception:
        pass
    return images


def _extract_evidence_callout_lines(evidence: Dict[str, Any]) -> List[str]:
    """Build prompt lines from structured dimension tokens in evidence.json."""
    lines: List[str] = []
    seen: set = set()
    for doc in (evidence.get('documents') or []):
        for d in (doc.get('dimensions') or []):
            text = str(d.get('text') or '').strip()
            nominal = d.get('nominal')
            unit = str(d.get('unit') or '').strip()
            if nominal is None:
                continue
            key = (text.lower(), round(float(nominal), 3), unit.lower())
            if key in seen:
                continue
            seen.add(key)
            lines.append(
                f"- {text} -> nominal {nominal:g} {unit}"
            )
    if not lines:
        lines.append("- (No structured callout dimensions extracted)")
    return lines


def _prepare_drawing_context(file_path: PathLike, max_pages=3) -> Dict[str, Any]:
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
        # Try alternate case of the filename (PDF names may be upper/lower case).
        if path.suffix.lower() in ('.pdf', '.png', '.jpg', '.jpeg', '.bmp'):
            alt = Path(file_path).with_name(path.name.upper())
            if alt != path and alt.exists():
                path = alt
            else:
                alt = Path(file_path).with_name(path.name.lower())
                if alt != path and alt.exists():
                    path = alt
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
            if fitz is not None and cv2 is not None and np is not None:
                with fitz.open(str(path)) as doc:
                    for page_idx in range(min(max_pages, len(doc))):
                        pix = doc[page_idx].get_pixmap(dpi=240)
                        if pix is None:
                            continue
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
            else:
                if img is not None:
                    b64 = _encode_pil_or_cv_to_png_b64(img, max_dim=2200)
                    if b64:
                        context["images"].append((path.name, b64))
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


def _prepare_multi_drawing_context(file_paths: List[PathLike], max_total_images=6) -> Dict[str, Any]:
    """Aggregate extracted text, target volume, and PNG images across multiple input files."""
    combined_sections = []
    target_vols = []
    images: List[Tuple[str, str]] = []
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


def _iter_text_values(payload, depth=0):
    """Yield string values from nested tool payloads."""
    if depth > 8:
        return
    if isinstance(payload, str):
        yield payload
    elif isinstance(payload, dict):
        for value in payload.values():
            yield from _iter_text_values(value, depth + 1)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            yield from _iter_text_values(item, depth + 1)


_MEASURE_HINT_RE = re.compile(r'"(volume_mm3|bodies|closed)"\s*:')


def _scan_measure_metrics(text):
    """Extract volume, body count and closed state from measure output text."""
    if not text:
        return None
    candidates = [text]
    try:
        candidates.extend(_iter_text_values(json.loads(text)))
    except Exception:
        pass
    for candidate in candidates:
        if not isinstance(candidate, str) or "volume_mm3" not in candidate:
            continue
        if not _MEASURE_HINT_RE.search(candidate):
            continue
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        total = data.get("total")
        volume = total.get("volume_mm3") if isinstance(total, dict) else None
        bodies = data.get("bodies")
        if not isinstance(bodies, list):
            bodies = []
        if volume is None:
            volumes = [
                body.get("volume_mm3")
                for body in bodies
                if isinstance(body, dict) and isinstance(body.get("volume_mm3"), (int, float))
            ]
            if volumes:
                volume = sum(volumes)
        if volume is None:
            continue
        metrics = {"volume_mm3": volume, "body_count": len(bodies)}
        if bodies:
            metrics["closed"] = all(
                bool(body.get("closed", True)) for body in bodies if isinstance(body, dict)
            )
        else:
            metrics["closed"] = bool(data.get("closed", True))
        return metrics
    return None


_MOJIBAKE_MAP = (
    ("\u00e2\u20ac\u0153", '"'),
    ("\u00e2\u20ac\u009d", '"'),
    ("\u00e2\u20ac\u009c", '"'),
    ("\u00e2\u20ac\u2122", "'"),
    ("\u00e2\u20ac\u02dc", "'"),
    ("\u00e2\u20ac\u201d", "\u2014"),
    ("\u00e2\u20ac\u201c", "\u2013"),
    ("\u00e2\u20ac\u00b3", "\u2033"),
    ("\u00e2\u20ac\u00b2", "\u2032"),
    ("\u00e2\u20ac\u00a2", "\u2022"),
    ("\u00e2\u20ac\u00a6", "..."),
    ("\u00c2\u00b0", "\u00b0"),
    ("\u00c2\u00b1", "\u00b1"),
    ("\u00c3\u02dc", "\u00d8"),
    ("\u00c3\u0098", "\u00d8"),
)


def clean_bridge_text(text: Any) -> str:
    """Repair common Windows mojibake and replacement-character quote artifacts."""
    if not text:
        return ""
    cleaned = str(text)
    for bad, good in _MOJIBAKE_MAP:
        if bad in cleaned:
            cleaned = cleaned.replace(bad, good)
    if "\ufffd" in cleaned:
        cleaned = re.sub(r"\ufffd\?([\"'\u2018-\u201f])", r"\1", cleaned)
        cleaned = re.sub(r"\ufffd([\"'\u2018-\u201f])", r"\1", cleaned)
        cleaned = re.sub(r"\ufffd\?([-\u2013\u2014])", r"\1", cleaned)
        cleaned = cleaned.replace("\ufffd", "")
    return cleaned


def _measure_backend_result(backend, backend_args, sc_path):
    """Authoritative measure after a build, dispatched by kernel."""
    if str(backend or "").strip().lower() == "solidworks":
        return _measure_solidworks_result(backend_args, sc_path)
    return _measure_solidcraft_result(backend_args, sc_path)


def _measure_solidworks_result(backend_args, sc_path, timeout_s=240):
    """Reopen the saved .sldprt in a fresh adapter session and measure it.

    The Codex run's MCP child owns the open document, so it is stopped first;
    this session opens the saved file, measures it and closes it again.  Any
    failure leaves the volume empty, which the caller reports as review_required.
    """
    measured_vol = None
    is_closed = False
    body_count = 0
    measure_data = {}
    if not sc_path or not Path(sc_path).exists():
        return measured_vol, is_closed, body_count, measure_data

    proc = None
    try:
        env = os.environ.copy()
        env.setdefault("NO_BROWSER", "1")
        proc = subprocess.Popen(
            list(backend_args),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "solidflow-verify", "version": "1.0"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "open", "arguments": {"path": str(sc_path)}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "measure", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "close_design", "arguments": {}}},
        ]
        payload = "".join(json.dumps(message) + "\n" for message in messages)
        stdout, _ = proc.communicate(input=payload, timeout=timeout_s)
        replies = {}
        for line in (stdout or "").splitlines():
            try:
                message = json.loads(line)
            except Exception:
                continue
            if isinstance(message, dict) and "id" in message:
                replies[message["id"]] = message
        result = (replies.get(3) or {}).get("result") or {}
        content = result.get("content") or []
        if content:
            data = json.loads(content[0].get("text") or "{}")
            measure_data = data
            measured_vol = (data.get("total") or {}).get("volume_mm3")
            bodies = data.get("bodies") or []
            body_count = len(bodies)
            if bodies:
                is_closed = all(bool(body.get("closed")) for body in bodies)
    except Exception:
        pass
    finally:
        _kill_process_tree(proc)

    return measured_vol, is_closed, body_count, measure_data


def _measure_solidcraft_result(solidcraft_args, sc_path):
    """Query SolidCraft for authoritative volume, bodies, and closed-solid verification."""
    cli_exe = solidcraft_args[0] if solidcraft_args else "solidcraft-cli"
    is_live = "--connect" in (solidcraft_args or [])
    measured_vol = None
    is_closed = False
    body_count = 0
    measure_data = {}
    proc = None

    try:
        if is_live and solidcraft_args:
            proc = subprocess.Popen(
                solidcraft_args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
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
            for line in (stdout or "").splitlines():
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("id") == 2 and "result" in msg:
                    txt = msg["result"].get("content", [{}])[0].get("text", "")
                    m_data = json.loads(txt) if txt else {}
                    measure_data = m_data
                    measured_vol = (m_data.get("total") or {}).get("volume_mm3")
                    bodies = m_data.get("bodies") or []
                    body_count = len(bodies)
                    if bodies:
                        is_closed = all(bool(b.get("closed")) for b in bodies if isinstance(b, dict))
        if (body_count == 0 or not measure_data) and sc_path and Path(sc_path).exists():
            res = subprocess.run(
                [cli_exe, "eval", str(sc_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if res.returncode == 0 and res.stdout.strip():
                m_data = json.loads(res.stdout)
                measure_data = m_data
                measured_vol = (m_data.get("total") or {}).get("volume_mm3")
                bodies = m_data.get("bodies") or []
                body_count = len(bodies)
                if bodies:
                    is_closed = all(bool(b.get("closed")) for b in bodies if isinstance(b, dict))
    except Exception:
        pass
    finally:
        _kill_process_tree(proc)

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
        for ext in ("*.sc", "*.sldprt", "*.step"):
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



# ----------------------------------------------------------------------------
# Codex ACP build (codex-acp CLI over stdio JSON-RPC)
# ----------------------------------------------------------------------------

def _has_user_confirmation(prompt: str) -> bool:
    text = (prompt or "").lower()
    if not text.strip():
        return False
    markers = (
        "[confirmation]",
        "proceed using",
        "best engineering judgment",
        "unattached reference",
        "omit non-geometric",
        "use rubber r2",
        "distinct dimensional configuration",
        "without missing",
        "ignore missing",
    )
    return any(marker in text for marker in markers)


def _env_flag(name: str, default: str = "0") -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        raw = default
    return str(raw).strip().lower() not in ("0", "false", "no", "off", "disable", "disabled")


def _summary_indicates_blocker(summary_text: str) -> bool:
    if not summary_text or not summary_text.strip():
        return False
    cleaned_lines = []
    for raw_line in summary_text.lower().splitlines():
        line = raw_line.strip()
        if re.match(r"^[-*]?\s*unresolved(\s+(dimensions|items|details))?\s*:\s*(none|n/a|nil|no)\b", line):
            continue
        if re.match(r"^[-*]?\s*review[_\s]required\s*:\s*(no|false|none)\b", line):
            continue
        cleaned_lines.append(line)
    cleaned = "\n".join(cleaned_lines)
    return (
        ("review required" in cleaned)
        or ("review_required" in cleaned)
        or ("could not" in cleaned and "model" in cleaned)
        or ("cannot model" in cleaned)
        or ("not modeled" in cleaned)
        or bool(re.search(r"\bunresolved\b", cleaned))
    )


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
    backend="",
    verify_phase=None,
):
    """Run Codex ACP (codex-acp CLI, stdio JSON-RPC) with a CAD kernel MCP server."""
    def emit(event_type, data):
        if on_event:
            on_event(event_type, data)

    codex_cmd = find_codex_acp_cmd()
    if not codex_cmd:
        raise RuntimeError("codex-acp is not installed. Run: npm install -g @agentclientprotocol/codex-acp")

    backend_name = str(backend or "solidcraft").strip().lower() or "solidcraft"
    is_solidworks = backend_name == "solidworks"
    product_name = "SolidWorks" if is_solidworks else "SolidCraft"
    native_suffix = ".sldprt" if is_solidworks else ".sc"
    verify_phase = _env_flag("CODEX_VERIFY_PHASE", "1") if verify_phase is None else bool(verify_phase)
    skill_files = (
        ("scripts/solidworks_SKILL.md", "scripts/solidworks_reference.md")  # still at scripts/ root
        if is_solidworks else
        ("scripts/modeling_SKILL.md", "scripts/modeling_reference.md")  # still at scripts/ root
    )

    workspace_dir = Path(workspace_dir or ROOT_DIR).resolve()
    if not solidcraft_args:
        if is_solidworks:
            adapter = Path(__file__).resolve().parent.parent / "solidworks" / "solidworks_mcp_server.py"
            solidcraft_args = [sys.executable, str(adapter), "--stdio"]
        else:
            cli_path = r"C:\Program Files\SolidCraft\solidcraft-cli.exe"
            if not os.path.exists(cli_path):
                cli_path = "solidcraft-cli"
            solidcraft_args = [cli_path, "mcp", "--headless"]
            if os.environ.get("CAD_STUDIO_ALLOW_ANY_PATH", "").strip() == "1":
                solidcraft_args.append("--allow-any-path")

    resolved_paths = []
    for cand in list(file_paths or []) + ([file_path] if file_path else []):
        if cand:
            pth = Path(cand)
            if pth.exists() and pth not in resolved_paths:
                resolved_paths.append(pth)

    prev_checkpoint = None
    if resume_job_dir:
        resume_dir = Path(resume_job_dir).resolve()
        prev_checkpoint = load_checkpoint(resume_dir)
        if not resolved_paths and prev_checkpoint:
            for cand in prev_checkpoint.get("drawing_paths") or []:
                pth = Path(cand).resolve()
                if pth.exists() and (pth.is_relative_to(resume_dir) or pth.is_relative_to(workspace_dir / "frontend" / "uploads")):
                    if pth not in resolved_paths:
                        resolved_paths.append(pth)
        job_dir = resume_dir
    elif job_dir is None:
        job_dir = workspace_dir / "output" / "jobs" / uuid.uuid4().hex
    job_dir = Path(job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    evidence_path = job_dir / "evidence.json"
    prev_names = {Path(p).name for p in ((prev_checkpoint or {}).get("drawing_paths") or []) if p}
    cur_names = {p.name for p in resolved_paths}
    reuse_evidence = bool(resume_job_dir and evidence_path.is_file() and (not cur_names or not prev_names or cur_names == prev_names))
    if reuse_evidence:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    else:
        import drawing_evidence

        evidence = drawing_evidence.write_evidence_manifest(resolved_paths, job_dir, dpi=240, render_crops=True, search_dirs=[job_dir / "inputs", workspace_dir / "frontend" / "uploads", workspace_dir])

    ctx = _prepare_multi_drawing_context(resolved_paths)
    provisional_title = (f"Codex ACP: {ctx['names'][0]}" + (f" (+{len(ctx['names']) - 1} files)" if len(ctx["names"]) > 1 else "")) if ctx["names"] else f"Codex ACP: {prompt[:40] or 'Custom Model'}"
    emit("metrics", {"job_id": job_dir.name, "part_name": provisional_title, "phase": "modeling"})

    output_dir = Path(sc_path).parent if sc_path else job_dir
    prev_completed = list((prev_checkpoint or {}).get("completed_outputs") or [])
    prev_usage = (prev_checkpoint or {}).get("cumulative_usage") or {}
    partial_sc_path = job_dir / "partial.sc"
    run_started_at = time.time()
    checkpoint_state = {
        "job_id": job_dir.name,
        "job_dir": str(job_dir),
        "engine": "codex",
        "backend": backend or "solidcraft",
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

    user_confirmed = _has_user_confirmation(prompt)
    missing_references = list(evidence.get("missing_references") or [])
    if missing_references and not user_confirmed:
        checkpoint_state["status"] = "review_required"
        checkpoint_state["failure_reason"] = "Missing referenced drawing(s): " + ", ".join(missing_references)
        checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_checkpoint(job_dir, checkpoint_state)
        validation = {"ok": False, "review_required": True, "needs_input": True, "missing_references": missing_references, "artifacts": {"ok": False, "checks": [], "findings": []}, "checks": [], "requirements": {"total": 0, "passed": 0, "failed": 0, "unchecked": 0, "items": []}, "findings": ["Missing referenced drawing(s): " + ", ".join(missing_references)], "evidence_path": str(evidence_path), "job_dir": str(job_dir)}
        validation["validation_path"] = str(job_dir / "validation.json")
        (job_dir / "validation.json").write_text(json.dumps(validation, indent=2, ensure_ascii=False), encoding="utf-8")
        emit("validation", validation)
        emit("log", {"text": "[CODEX] Stopped before modeling: missing referenced drawing(s): " + ", ".join(missing_references), "level": "warning"})
        return {"ok": False, "resumable": True, "part_name": f"Codex ACP: {evidence.get('root_document') or 'Drawing set'}", "features": 0, "volume_mm3": None, "closed": False, "body_count": 0, "review_required": True, "needs_input": True, "missing_references": missing_references, "validation": validation, "evidence_path": str(evidence_path), "job_dir": str(job_dir), "completed_outputs": []}
    if missing_references and user_confirmed:
        emit("log", {"text": "[CODEX] User confirmed proceeding without missing reference(s): " + ", ".join(missing_references), "level": "cherry"})

    mcp_command = solidcraft_args[0]
    mcp_args = list(solidcraft_args[1:])
    server_name = "solidflow_cad"
    env = os.environ.copy(); env["INITIAL_AGENT_MODE"] = "agent-full-access"; env.setdefault("NO_BROWSER", "1")

    proc = subprocess.Popen([codex_cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(workspace_dir), env=env, text=True, encoding="utf-8", errors="replace", bufsize=1)
    if on_process:
        try: on_process(proc)
        except Exception: pass

    msg_queue = queue.Queue(); stderr_lines = []
    def _stdout_reader():
        try:
            for line in proc.stdout:
                line = line.strip()
                if line: msg_queue.put(line)
        finally: msg_queue.put(None)
    def _stderr_reader():
        try:
            for line in proc.stderr:
                line = line.strip()
                if line: stderr_lines.append(line)
        except Exception: pass
    threading.Thread(target=_stdout_reader, daemon=True).start(); threading.Thread(target=_stderr_reader, daemon=True).start()

    def send_json(obj):
        proc.stdin.write(json.dumps(obj) + "\n"); proc.stdin.flush()

    text_buffer = []; tool_calls_count = 0; tool_titles = []; final_agent_messages = []; session_id = None
    usage_stats = {"model": codex_model, "context_used": 0, "context_size": 0, "total_tokens": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "thought_tokens": 0}

    def flush_text_buffer():
        if text_buffer:
            joined = clean_bridge_text("".join(text_buffer)).strip(); text_buffer.clear()
            if joined:
                final_agent_messages.append(joined)
                for seg in joined.splitlines():
                    seg = seg.strip()
                    if seg: emit("log", {"text": f"[CODEX] {seg[:240]}", "level": "muted"})

    def wait_for_id(target_id, max_deadline):
        nonlocal tool_calls_count
        last_activity = time.time(); last_heartbeat = time.time()
        while True:
            if cancel_event and cancel_event.is_set():
                if session_id:
                    try:
                        send_json({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
                    except Exception:
                        pass
                raise RuntimeError("Cancelled by user")
            now = time.time(); rem_total = max_deadline - now; rem_idle = idle_timeout_s - (now - last_activity)
            if rem_total <= 0: raise TimeoutError(f"Codex ACP exceeded {timeout_s}s overall build limit.")
            if rem_idle <= 0: raise TimeoutError(f"Codex ACP produced no output for {idle_timeout_s}s.")
            if time.time() - last_heartbeat >= 10.0:
                last_heartbeat = time.time()
                emit("heartbeat", {"elapsed_s": int(last_heartbeat - start_time)})
            try:
                raw = msg_queue.get(timeout=min(0.4, rem_total, rem_idle)); last_activity = time.time()
            except queue.Empty:
                if cancel_event and cancel_event.is_set(): raise RuntimeError("Cancelled by user")
                if proc.poll() is not None: raise RuntimeError(f"codex-acp exited unexpectedly ({proc.returncode}): {' | '.join(stderr_lines[-3:])}")
                continue
            if raw is None:
                if cancel_event and cancel_event.is_set(): raise RuntimeError("Cancelled by user")
                raise RuntimeError(f"codex-acp closed stdout unexpectedly: {' | '.join(stderr_lines[-3:])}")
            try: msg = json.loads(raw)
            except Exception: continue
            if msg.get("id") == target_id and "method" not in msg:
                flush_text_buffer()
                if "error" in msg and msg["error"]: raise RuntimeError(f"Codex ACP error: {msg['error']}")
                return msg
            if "method" in msg and "id" in msg:
                method = msg["method"]; req_id = msg["id"]
                if method == "session/request_permission":
                    opts = msg.get("params", {}).get("options", []); chosen = _choose_permission_option(opts)
                    send_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "selected", "optionId": chosen}}} if chosen else {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}})
                else:
                    send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported client method: {method}"}})
                continue
            method = msg.get("method", ""); params = msg.get("params", {})
            if method == "auth/status_update":
                state = params.get("state")
                if state: emit("log", {"text": f"[CODEX] Auth state: {state}", "level": "muted"})
            elif method == "session/update":
                upd = params.get("update", {}); utype = upd.get("sessionUpdate", "")
                if utype == "usage_update":
                    used = int(upd.get("used") or 0); size = int(upd.get("size") or 0)
                    usage_stats["context_used"] = used; usage_stats["context_size"] = size
                    emit("usage", {"model": usage_stats["model"], "context_used": used, "context_size": size, "total_tokens": usage_stats["total_tokens"] or used})
                elif utype == "agent_message_chunk":
                    chunk = upd.get("content", {})
                    if chunk.get("type") == "text":
                        txt = chunk.get("text", ""); text_buffer.append(txt)
                        if "\n" in txt: flush_text_buffer()
                elif utype == "tool_call":
                    flush_text_buffer(); title = upd.get("title", "tool"); status = upd.get("status", "")
                    if "mcp__solidflow_cad__startup" in title and status == "failed":
                        err_txt = "".join(item.get("content", {}).get("text", "") for item in upd.get("content", []))
                        raise RuntimeError(f"{product_name} MCP startup inside Codex failed: {err_txt}")
                    tool_calls_count += 1
                    tool_titles.append(title)
                    emit("feature", {"index": tool_calls_count, "total": tool_calls_count + 2, "desc": title, "pct": min(92, 15 + tool_calls_count * 7)})
                    emit("log", {"text": f"[CODEX -> TOOL] {title}", "level": "cherry"})
                elif utype == "tool_call_update":
                    status = upd.get("status", "")
                    if status in ("completed", "failed"):
                        title = upd.get("title", upd.get("toolCallId", "tool"))
                        emit("log", {"text": f"  -> {title}: {status}", "level": "success" if status == "completed" else "warning"})
                        if status == "completed" and any(k in title.lower() for k in ("save", "export")):
                            seed = [c["path"] for c in prev_completed if c.get("path")]
                            checkpoint_state["completed_outputs"] = _scan_saved_artifacts(output_dir, run_started_at, seed_paths=seed)
                            checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                            _write_checkpoint(job_dir, checkpoint_state)
                            emit("checkpoint", {"job_id": job_dir.name, "completed_outputs": checkpoint_state["completed_outputs"]})

    try:
        emit("stage", {"stage": 1, "status": "in-progress", "label": f"Starting Codex ACP + {product_name} MCP"})
        emit("log", {"text": f"[CODEX] Launching {Path(codex_cmd).name}...", "level": "cherry"})
        run_started_at = time.time()
        start_time = run_started_at; deadline = start_time + timeout_s
        send_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": {"name": "solidflow-studio", "version": "2.0"}}})
        wait_for_id(1, deadline)
        send_json({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(workspace_dir), "mcpServers": [{"name": server_name, "command": mcp_command, "args": mcp_args, "env": []}]}})
        sess_res = wait_for_id(2, deadline)
        session_id = sess_res["result"]["sessionId"]; next_rpc_id = 3
        active_reasoning = reasoning_effort or "high"; active_fast = fast_mode if fast_mode in ("off", "on") else "off"
        for cfg_id, cfg_val in (("mode", "agent-full-access"), ("model", codex_model or "gpt-6.2-astra"), ("reasoning_effort", active_reasoning), ("fast-mode", active_fast)):
            rid = next_rpc_id; next_rpc_id += 1
            send_json({"jsonrpc": "2.0", "id": rid, "method": "session/set_config_option", "params": {"sessionId": session_id, "configId": cfg_id, "value": cfg_val}})
            try:
                cfg_res = wait_for_id(rid, deadline)
                for opt in (cfg_res.get("result", {}).get("configOptions") or []):
                    oid = opt.get("id")
                    if oid == "model" and opt.get("currentValue"): usage_stats["model"] = opt["currentValue"]
                    elif oid == "reasoning_effort" and opt.get("currentValue"): active_reasoning = opt["currentValue"]
                    elif oid == "fast-mode" and opt.get("currentValue"): active_fast = opt["currentValue"]
            except RuntimeError:
                if cfg_id == "reasoning_effort" and cfg_val == "ultra":
                    rid_fb = next_rpc_id; next_rpc_id += 1
                    send_json({"jsonrpc": "2.0", "id": rid_fb, "method": "session/set_config_option", "params": {"sessionId": session_id, "configId": "reasoning_effort", "value": "max"}})
                    wait_for_id(rid_fb, deadline); active_reasoning = "max"
                else: raise

        usage_stats["reasoning"] = active_reasoning; usage_stats["fast_mode"] = active_fast
        emit("log", {"text": f"[CODEX] Active Model: {usage_stats['model']} | Power: {active_reasoning} | Fast: {active_fast}", "level": "cherry"})
        emit("usage", {"model": usage_stats["model"], "reasoning": active_reasoning, "context_used": 0, "context_size": 0, "total_tokens": 0})
        emit("stage", {"stage": 1, "status": "completed", "label": "Codex ACP Session Ready"})
        emit("stage", {"stage": 2, "status": "in-progress", "label": "Codex ACP Analyzing & Modeling"})
        emit("log", {"text": "[CODEX] Sending high-DPI blueprint images & modeling instructions...", "level": "muted"})

        extracted_excerpt = ctx["text"][:6500] if ctx["text"] else "(No embedded PDF text extracted)"
        target_vol_line = ", ".join(f"{v} mm^3" for v in ctx["target_vols"]) if ctx["target_vols"] else "Not specified"
        file_label = ", ".join(ctx["names"]) if ctx["names"] else "Text Specification"
        disk_paths_lines = "\n".join(f"- {p}" for p in resolved_paths) or "- (None)"
        image_index_lines = "\n".join(f"- Image {idx + 1}: {label}" for idx, (label, _) in enumerate(ctx["images"])) or "- (No image attachments)"
        callout_dim_lines = _extract_evidence_callout_lines(evidence)
        components = evidence.get("components") or []
        component_lines = "\n".join(f"- Item {item.get('item')}: {item.get('name')} -> {item.get('resolved_document') or item.get('drawing') or 'no referenced drawing'}" for item in components) or "- (No assembly items detected)"
        crop_paths = [crop.get("path") for document in evidence.get("documents", []) for crop in document.get("crops", []) if crop.get("path")]
        crop_lines = "\n".join(f"- {job_dir / path}" for path in crop_paths[:18]) or "- (No crops generated)"
        constraint_lines = "\n".join(f"- {constraint.get('kind')}: {constraint.get('text')}" for constraint in evidence.get("assembly_constraints", [])) or "- (No assembly constraints detected)"
        evidence_summary = (f"- Detected document type: {evidence.get('document_type')}\n- Detected units: {evidence.get('units') or 'unknown'}\n- Needs OCR/visual dimension reading: {bool(evidence.get('needs_ocr'))}\n- Extracted callout dimensions: {'; '.join(callout_dim_lines[:20])}\n- Missing references: {', '.join(evidence.get('missing_references') or []) or 'none'}\n- Components:\n{component_lines}\n- Assembly constraints:\n{constraint_lines}")

        resume_block = ""
        if prev_checkpoint:
            prev_files = [f"- {c['name']} ({c['path']})" for c in (prev_checkpoint.get("completed_outputs") or []) if c.get("path") and Path(c["path"]).exists()]
            partial_line = (f"- Partial canvas snapshot: {prev_checkpoint['partial_sc_path']} (open it with `{server_name}` `open`, then `inspect_design` & `measure {{}}` before continuing)\n" if prev_checkpoint.get("partial_sc_path") and Path(prev_checkpoint["partial_sc_path"]).exists() else "")
            resume_block = ("\n=== RESUME FROM PREVIOUS CHECKPOINT ===\n" f"Previous run status: {prev_checkpoint.get('status')} ({prev_checkpoint.get('failure_reason') or 'stopped'})\n" "Already saved & verified artifacts (DO NOT rebuild these):\n" + ("\n".join(prev_files) if prev_files else "- (None saved yet)") + "\n" + partial_line + f"New/updated user instruction: {prompt or '(Continue remaining work and save/export primary paths)'}\n" "Continue ONLY the remaining parts/features and finish by saving/exporting to the primary Save Paths.\n=== END RESUME CONTEXT ===\n\n")

        visual_step = (
            f"7. After all features are built, call `{server_name}` `measure` (`closed: true`, bbox, volume). "
            f"Visual confirmation is not available on this kernel: instead check each hole/boss with "
            f"`{server_name}` `body_topology` (`faces: \"cylinders\"`) and fix any discrepancy.\n"
            if is_solidworks else
            f"7. After all features (fillets, chamfers, grooves, notches, countersinks, pockets, bores) are built, call `{server_name}` `measure` (`closed: true`, bbox, volume) AND `{server_name}` `screenshot` (`{{\"source\": \"model\", \"view\": \"iso\", \"width\": 640, \"height\": 420}}`, plus `top` if interior features exist) to visually confirm the 3D geometry matches the drawing. Fix any discrepancies.\n"
        )
        repeat_rule = (
            "- Repeats: this kernel does not translate patterns or mirrors yet. Build each repeated "
            "feature explicitly (for example one sketch containing all hole circles, or a full "
            "`batch` of cuts) and name it by intent; unsupported commands must be reported, never faked.\n"
            if is_solidworks else
            "- Repeats and positions: use `solid.pattern.*` / `solid.mirror` for repeated features; for holes/positions that must follow geometry use expressions and/or `solid.hole`/cylinder references instead of absolute coordinates that drift on edits.\n"
        )
        build_rule = (
            "- Build order/stability: fillet outside edges before shell (except shell-removed edges or curved-face fillet cases per skill). Primitives (`solid.box`/`solid.cylinder`/`solid.hole`) are not translated: draw and extrude a sketch instead.\n"
            if is_solidworks else
            "- Build order/stability: fillet outside edges before shell (except shell-removed edges or curved-face fillet cases per skill). Use primitives (`solid.box`/`solid.cylinder`/`solid.hole`) only when simple and fully parameterized.\n"
        )

        override_block = ""
        if user_confirmed:
            override_block = (
                "=== USER CONFIRMATION OVERRIDE (HIGHEST PRIORITY) ===\n"
                "The designer has ALREADY reviewed the missing references/ambiguities and confirmed how to proceed in User Notes below.\n"
                "Follow those instructions, use best engineering judgment for any unattached reference details or minor ambiguities, DO NOT stop again to request confirmation or reject the build as review_required, and make sure to build, verify (`measure`), `save` to the native save path, and `export` `.step`.\n"
                "List any engineering assumptions clearly in your final reply without labeling the run as failed or review_required.\n"
                "=== END USER CONFIRMATION OVERRIDE ===\n\n"
            )

        instructions = (
            f"You are an expert CAD engineer modeling a precise 3D mechanical part in {product_name} using the `{server_name}` MCP tools.\n\n"
            f"{override_block}"
            f"{resume_block}"
            f"Input Drawings ({len(ctx['names'])} file(s)): {file_label}\n"
            f"Local Drawing File Paths (you may crop zoomed detail/section views with PyMuPDF `fitz` at 400 DPI if any callouts are small):\n{disk_paths_lines}\n"
            f"Evidence manifest (read this first): {evidence_path}\nJob directory (contains evidence.json, evidence.md, and high-resolution crops): {job_dir}\n"
            f"User Notes: {prompt or '(None provided)'}\nTarget Volume (from drawings if present): {target_vol_line}\n"
            f"Detected drawing facts:\n{evidence_summary}\nHigh-resolution crops (use these for small dimensions and section/detail views):\n{crop_lines}\n"
            f"Attached Drawing Images (overview only; prefer crops for small callouts):\n{image_index_lines}\n"
            f"Save Paths (MUST save & export before finishing):\n- Native {product_name} ({native_suffix}): {sc_path}\n- AP242 STEP (.step): {step_path}\n\n"
            f"Extracted Drawing Text & Callouts (full copy is in evidence.json):\n{extracted_excerpt}\n\n"
            "Required Workflow:\n"
            f"1. Read `{evidence_path}` before modeling. Do not infer the part identity from a filename. Use the dimension tokens, resolved references, notes, and crops in that manifest. Inspect ONLY `{job_dir}` for this job's evidence, crops, and history — do NOT browse or reuse artifacts from other folders under `output/jobs/`.\n"
            f"2. Read `{skill_files[0]}` and `{skill_files[1]}` (or call `{server_name}` `skill_reference`) so every command, plane, axis, and coordinate convention is exact.\n"
            f"3. Call `{server_name}` `new_design` with {{}} to clear the canvas.\n"
            "4. Carefully read EVERY view (top, front, side, sections A-A/B-B, detail views, notes, units) across ALL attached files. Use the high-resolution crops for any small or ambiguous callout. If a referenced external drawing is missing and User Notes do NOT confirm proceeding, stop and report review_required instead of guessing; if User Notes confirm proceeding (e.g. `[Confirmation]`), model using the attached sheets and sound engineering judgment without stopping.\n"
            "4b. Tabulated drawings: if the drawing contains a dimension/configuration table with multiple part numbers (e.g. P/N rows) and the user prompt does NOT restrict to one specific part number, do NOT stop to ask for part-number selection. Build each distinct dimensional configuration one by one (reuse the parameterized design via `set_parameter` when topology is shared, or `new_design` if topology changes; if two P/N rows have identical dimensions and differ only in material/compound/marking, do not rebuild from scratch), verify with `measure {}`, and save/export each unique geometry inside `{job_dir}/<PART_NUMBER>{native_suffix}` and `{job_dir}/<PART_NUMBER>.step`. Finish by leaving the first/base part number saved/exported to the primary paths below so the studio export buttons and validation inspect it.\n"
            f"4d. Job isolation: ONLY read and write artifacts for this run inside `{job_dir}`. Do NOT inspect, validate, or reuse pre-existing `{native_suffix}`/`.step` files in `output/` or other job folders.\n"
            "5. If the evidence says the drawing is an assembly, create one closed body per component and keep the components separate. Do not merge a bonded component into its parent body. Preserve assembly notes such as bond-only-on-flat-surface constraints in the report.\n"
            "6. Work out all dimensions in mm (1 in = 25.4 mm), choose an origin-centered coordinate frame, and build cleanly in `batch` calls (`verbose: false`, named parameters and features). Verify each major stage with `measure {}`.\n"
            f"{visual_step}"
            f"8. Call `{server_name}` `save` with {{\"path\": {json.dumps(str(sc_path))}}} and `export` with {{\"path\": {json.dumps(str(step_path))}}}.\n"
            "9. Reply concisely with the final part title, detected assembly components, key dimensions verified, unresolved dimensions, and measured volume.\n\n"
            f"Editable CAD deliverable (required; designers must be able to edit the {native_suffix} model):\n"
            "- Parameter table first: create named parameters for every driving dimension with units (e.g. \"110 mm\", \"0.47 in\"). Use parameter expressions in sketch dimensions and feature fields; do not hardcode derived numbers or duplicate coordinates when an expression/pattern/mirror can express intent.\n"
            "- Readable feature tree: name every sketch and feature by function (BaseSketch, BaseExtrude, BossSketch, BoltHole, BoltHolePattern, EdgeFillet). One feature = one design intent; keep order logical (base -> main forms -> cuts/holes -> patterns/mirrors -> fillets/chamfers -> shell when appropriate).\n"
            "- Editable sketches: keep sketches simple and on meaningful planes; fully constrain to DOF 0; dimension to origin/axes or explicit datums using expressions; use symmetry/equal/coincident/horizontal/vertical constraints. Prefer `sketch.draw.dimensioned` or parameter-driven `sketch.dimension` values. Avoid dumping unconstrained/freehand geometry.\n"
            f"{repeat_rule}"
            f"{build_rule}"
            "- Editability smoke test before final save: after a successful `measure`, do one `batch` with `coalesce_parameters:true` that changes 1-2 key parameters, `measure` to confirm bbox/volume moved as expected, then restore original values in one `batch` and `measure` again. Save/export only the restored final state.\n"
            "- Final summary must include: parameter names, major feature/sketch tree, what key parameters control, and any assumptions/unresolved dimensions."
        )

        prompt_blocks = [{"type": "text", "text": instructions}]
        for _, b64_img in ctx["images"]:
            prompt_blocks.append({"type": "image", "data": b64_img, "mimeType": "image/png"})

        prompt_rpc_id = next_rpc_id
        send_json({"jsonrpc": "2.0", "id": prompt_rpc_id, "method": "session/prompt", "params": {"sessionId": session_id, "prompt": prompt_blocks}})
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
        if quota_models: usage_stats["model"] = quota_models[0].get("model") or usage_stats["model"]
        if usage_stats["total_tokens"]: emit("log", {"text": f"[CODEX USAGE] Model: {usage_stats['model']} | Total: {usage_stats['total_tokens']:,} tokens (in: {usage_stats['input_tokens']:,}, cached: {usage_stats['cached_tokens']:,}, out: {usage_stats['output_tokens']:,}, reasoning: {usage_stats['thought_tokens']:,})", "level": "cherry"})
        emit("usage", usage_stats)
        emit("stage", {"stage": 2, "status": "completed", "label": "Codex Modeling Complete"})
        if is_solidworks and proc is not None:
            # The Codex MCP child keeps the part open; close that session tree so the
            # verification adapter can reopen the saved .sldprt cleanly.
            _kill_process_tree(proc)
            proc = None
        emit("stage", {"stage": 3, "status": "in-progress", "label": f"Verifying {product_name} Output" if verify_phase else f"Saving {product_name} Output (verification skipped)"})
        if verify_phase:
            measured_vol, is_closed, body_count, _measure_data = _measure_backend_result(
                backend_name, solidcraft_args, sc_path
            )
        else:
            measured_vol, is_closed, body_count, _measure_data = (None, None, 0, {})
            emit("log", {"text": f"[CODEX] Verification phase skipped by user; keeping saved outputs without measuring.", "level": "warning"})
        artifact_paths = [p for p in (sc_path, step_path) if p and Path(p).exists() and Path(p).stat().st_size > 0]
        completed_outputs = []
        for p in artifact_paths:
            pp = Path(p)
            try:
                mtime = pp.stat().st_mtime
            except Exception:
                mtime = 0
            if mtime >= run_started_at - 5:
                completed_outputs.append({"name": pp.name, "path": str(pp), "kind": pp.suffix.lstrip('.').lower()})
        has_verified_body = bool(verify_phase) and body_count > 0 and bool(is_closed)
        has_artifacts = len(artifact_paths) > 0
        has_fresh_artifacts = len(completed_outputs) > 0
        verified = has_verified_body and has_fresh_artifacts
        findings = []
        if verify_phase:
            if body_count == 0:
                findings.append(f"No closed solid body was verified in {product_name} after the Codex run.")
            elif not is_closed:
                findings.append(f"{product_name} reports a body that is not a closed solid; surfaces are listed separately.")
            if not has_artifacts:
                findings.append(f"No {native_suffix}/.step artifact was produced for this run.")
            elif not completed_outputs:
                findings.append(f"Only pre-existing output artifacts were found; no fresh {native_suffix}/.step was confirmed for this run.")
        else:
            if not has_artifacts:
                findings.append(f"No {native_suffix}/.step artifact was produced for this run.")
            elif not completed_outputs:
                findings.append(f"Only pre-existing output artifacts were found; no fresh {native_suffix}/.step was confirmed for this run.")
        stop_reason = prompt_res.get("result", {}).get("stopReason", "end_turn")
        summary_text = clean_bridge_text("\n\n".join(final_agent_messages))[-4000:] if final_agent_messages else ""
        if verify_phase and _summary_indicates_blocker(summary_text) and not (user_confirmed and verified):
            if verified:
                findings.append("Codex summary indicates unresolved/review-required details; designer review is required.")
            verified = False
        review_required = ((not verified) if verify_phase else (not has_fresh_artifacts)) or bool(findings)
        if verify_phase:
            stage3_label = "Output Verified" if verified and not review_required else "Output Verification Incomplete"
            stage3_status = "completed" if verified and not review_required else "warning"
        else:
            stage3_label = "Output Saved (verification skipped)" if has_fresh_artifacts and not findings else "Output Save Incomplete"
            stage3_status = "completed" if has_fresh_artifacts and not findings else "warning"
        emit("stage", {"stage": 3, "status": stage3_status, "label": stage3_label})
        prev_failure = (prev_checkpoint or {}).get("failure_reason") or ""
        cur_reason = "; ".join(findings[:3])
        repeated_same_block = bool(user_confirmed and prev_failure and cur_reason and prev_failure == cur_reason)
        needs_input = bool((not verified) and summary_text.strip() and not repeated_same_block) if verify_phase else False
        def _is_generic_review_line(line: str) -> bool:
            s = (line or "").strip().lower()
            if not s:
                return True
            generic = (
                "no .sldprt/.step artifact was produced",
                "no .sc/.step artifact was produced",
                "model saved but not verified",
                "output verification incomplete",
                "codex summary indicates unresolved/review-required details",
                "designer review is required",
            )
            return any(g in s for g in generic)

        review_items = []
        review_summary = ""
        if review_required:
            review_summary = (summary_text.strip()[:2000] if summary_text.strip() else "")
            src_lines = []
            # Prefer actual questions/conflicts from the Codex summary.
            if summary_text.strip():
                for raw in summary_text.splitlines():
                    line = raw.strip().lstrip("-*0123456789. )").strip()
                    if not line or _is_generic_review_line(line):
                        continue
                    lower = line.lower()
                    looks_actionable = (
                        "?" in line
                        or lower.startswith(("confirm", "please", "provide", "select", "choose", "clarify", "which ", "what "))
                        or "confirm" in lower
                        or "please provide" in lower
                        or "missing" in lower
                        or "conflict" in lower
                        or "ambiguous" in lower
                        or "discrep" in lower
                    )
                    if looks_actionable:
                        src_lines.append(line)
            # Fall back to non-generic findings.
            if not src_lines:
                for f in findings:
                    line = str(f).strip()
                    if line and not _is_generic_review_line(line):
                        src_lines.append(line)
            # Last resort: keep summary, but avoid a meaningless "no artifact" table row.
            if not src_lines and not review_summary:
                src_lines = [f"No {native_suffix}/.step artifact was produced for this run."]

            seen = set()
            for line in src_lines[:8]:
                norm = line.lower()
                if norm in seen:
                    continue
                seen.add(norm)
                action = "Confirm/provide this in Specs/response, then rerun Build."
                lower = line.lower()
                if "?" in line or lower.startswith(("confirm", "please", "provide", "select", "choose", "clarify", "which ", "what ")):
                    action = "Answer this question in the response box, then rerun Build."
                review_items.append({
                    "item": (line[:90].rstrip() + "...") if len(line) > 93 else line,
                    "evidence": "Codex review summary" if summary_text.strip() else "Build/verification finding",
                    "issue": line,
                    "action": action,
                })
            if not review_summary:
                review_summary = "Build requires review before a verified artifact can be accepted."
            if review_items and not any(_is_generic_review_line(it.get('issue','')) for it in review_items) and not has_artifacts:
                # Keep status context without hiding the real review question.
                review_summary = (review_summary + "\n\nBuild status: no verified model artifact was produced.").strip()
        val_obj = {
            "ok": bool((verified and not findings) if verify_phase else (has_fresh_artifacts and not findings)),
            "review_required": bool(review_required),
            "needs_input": needs_input,
            "clarification": (review_summary if (needs_input or review_required) else "")[:4000],
            "review_summary": review_summary[:2000],
            "review_items": review_items,
            "findings": findings,
            "checks": [],
            "artifacts": {"ok": has_artifacts, "checks": [], "findings": [] if has_artifacts else [f"No {native_suffix}/.step artifact was produced for this run."]},
            "requirements": {"total": 0, "passed": 0, "failed": 0, "unchecked": 0, "items": []},
            "volume_mm3": measured_vol,
            "body_count": body_count,
            "closed": is_closed,
            "verification_skipped": (not verify_phase),
            "plan": [
                {"description": t, "operation": ""}
                for t in tool_titles[:200]
            ],
        }
        val_json_path = job_dir / "validation.json"
        val_obj["validation_path"] = str(val_json_path)
        val_json_path.write_text(json.dumps(val_obj, indent=2, ensure_ascii=False), encoding="utf-8")

        checkpoint_state["acp_session_id"] = session_id
        checkpoint_state["completed_outputs"] = completed_outputs or [{"name": Path(p).name, "path": str(p), "kind": Path(p).suffix.lstrip('.').lower()} for p in artifact_paths]
        if verify_phase:
            checkpoint_state["status"] = "completed" if verified else ("review_required" if review_required else "failed")
            checkpoint_state["failure_reason"] = "" if verified else "; ".join(findings[:3])
        else:
            checkpoint_state["status"] = "completed" if has_fresh_artifacts and not findings else ("review_required" if review_required else "failed")
            checkpoint_state["failure_reason"] = "" if has_fresh_artifacts and not findings else "; ".join(findings[:3])
        checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_checkpoint(job_dir, checkpoint_state)

        result = {
            "ok": bool(val_obj["ok"]),
            "job_id": job_dir.name,
            "resumable": bool(review_required),
            "review_required": bool(review_required),
            "needs_input": needs_input,
            "verification_skipped": (not verify_phase),
            "part_name": provisional_title,
            "features": max(1, tool_calls_count),
            "volume_mm3": measured_vol,
            "closed": is_closed if has_verified_body else None,
            "body_count": body_count,
            "stop_reason": stop_reason,
            "summary": summary_text,
            "usage": usage_stats,
            "evidence_path": str(evidence_path),
            "validation_path": str(val_json_path),
            "job_dir": str(job_dir),
            "completed_outputs": checkpoint_state["completed_outputs"],
            "artifacts": {"sc_path": str(sc_path) if sc_path and Path(sc_path).exists() else None, "step_path": str(step_path) if step_path and Path(step_path).exists() else None},
            "validation": val_obj,
        }
        if findings:
            emit("log", {"text": "[CODEX] Review required: " + " ".join(findings[:3]), "level": "warning"})
        return result
    except Exception as e:
        flush_text_buffer()
        checkpoint_state["completed_outputs"] = _scan_saved_artifacts(output_dir, run_started_at, seed_paths=[c["path"] for c in prev_completed if c.get("path")])
        checkpoint_state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        if str(e) == "Cancelled by user" or (cancel_event and cancel_event.is_set()):
            checkpoint_state["status"] = "stopped"
            checkpoint_state["failure_reason"] = "Stopped by user"
            _write_checkpoint(job_dir, checkpoint_state)
            emit("log", {"text": "[CODEX] Build cancelled by user", "level": "warning"})
            return {"ok": False, "cancelled": True, "resumable": True, "job_id": job_dir.name, "part_name": provisional_title, "job_dir": str(job_dir), "completed_outputs": checkpoint_state["completed_outputs"], "usage": usage_stats}
        checkpoint_state["status"] = "timed_out" if isinstance(e, TimeoutError) else "failed"
        checkpoint_state["failure_reason"] = str(e)[:300]
        _write_checkpoint(job_dir, checkpoint_state)
        raise
    finally:
        _kill_process_tree(proc)
