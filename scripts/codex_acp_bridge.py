# Copyright (c) 2026 Upstage AI, Inc. \u00a9 All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Codex ACP bridge for SolidFlow CAD workspace.

Connects the SolidFlow CAD workspace (SolidCraft MCP / OpenCode bridge) to Codex
ACP so a 2D blueprint or specification can be analyzed and modeled live as a 3D CAD
solid, then verified, saved (.sc), and exported (.step).
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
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

ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent

PathLike = Any  # kept broad for JSON-serializable path strings


# ----------------------------------------------------------------------------
# PNG <-> base64 helpers
# ----------------------------------------------------------------------------

def _encode_pil_or_cv_to_png_b64(img_bgr, max_dim=1800):
    """
    Reduce PNG dimensions if needed, then return base64-encoded PNG bytes.

    `img_bgr` may be a numpy BGR image (H,W,3), a PIL Image, or None.
    """
    if img_bgr is None:
        return ""
    if isinstance(img_bgr, np.ndarray) and img_bgr.ndim == 3 and img_bgr.shape[2] in (3, 4):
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
    elif isinstance(img_bgr, np.ndarray) and img_bgr.ndim == 2:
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
    if fitz is None or cv2 is None:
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
            text = d.get('text') or ''
            nominal = d.get('nominal')
            unit = d.get('unit') or ''
            if nominal is None:
                continue
            key = round(float(nominal), 3)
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
            if fitz is not None and cv2 is not None:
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


# ----------------------------------------------------------------------------
# Codex ACP build (live JSONRPC session to the OpenCode bridge)
# ----------------------------------------------------------------------------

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
        import drawing_evidence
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
            "review_required": True,
            "needs_input": True,
            "missing_references": missing_references,
            "validation": validation,
            "evidence_path": str(evidence_path),
            "job_dir": str(job_dir),
            "completed_outputs": [],
        }

    session_id = (
        (prev_checkpoint or {}).get("session_id")
        or json.loads((workspace_dir / ".session.id").read_text(encoding="utf-8").strip())
        if (workspace_dir / ".session.id").exists()
        else str(uuid.uuid4())
    )

    session_name = (
        (prev_checkpoint or {}).get("session_name")
        or evidence.get("root_document")
        or ctx["names"][0]
        if ctx["names"]
        else "solidflow-cad-session"
    )

    # Connect to the OpenCode bridge and start a Codex ACP session.
    def _wait_for_socket(host, port, timeout_s=15.0):
        deadline = time.time() + timeout_s
        last_err = None
        while time.time() < deadline:
            try:
                s = socket.create_connection((host, port), timeout=1.5)
                s.close()
                return True
            except (ConnectionRefusedError, OSError) as e:
                last_err = e
                time.sleep(0.5)
        raise RuntimeError(f"OpenCode bridge at {host}:{port} not reachable: {last_err}")

    bridge_host = "127.0.0.1"
    bridge_port = 4096
    _wait_for_socket(bridge_host, bridge_port, timeout_s=30.0)

    s = socket.create_connection((bridge_host, bridge_port), timeout=20.0)
    s.settimeout(60.0)

    def send_json(msg):
        s.sendall(json.dumps(msg, ensure_ascii=False) + "\n")

    def recv_json():
        chunks = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                raise RuntimeError("OpenCode bridge closed the connection")
            chunks.append(chunk)
            if b"\n" in chunks[-1]:
                break
        raw = b"".join(chunks).split(b"\n", 1)[0]
        return json.loads(raw.decode("utf-8", errors="replace"))

    next_rpc_id = 1
    def next_id():
        nonlocal next_rpc_id
        rid = next_rpc_id
        next_rpc_id += 1
        return rid

    wait_for_id_deadline = None
    def wait_for_id(rid, deadline=None):
        nonlocal wait_for_id_deadline
        wait_for_id_deadline = deadline or (time.time() + 60.0)
        while time.time() < wait_for_id_deadline:
            try:
                msg = recv_json()
            except Exception:
                continue
            if msg.get("id") == rid:
                return msg
        raise RuntimeError(f"Timed out waiting for RPC response id={rid}")

    def flush_text_buffer():
        pass

    usage_stats = {
        "model": codex_model,
        "reasoning": reasoning_effort,
        "fast_mode": fast_mode,
        "total_tokens": 0,
    }

    # Initialize the OpenCode session.
    init_id = next_id()
    send_json({
        "jsonrpc": "2.0",
        "id": init_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "solidflow-cad", "version": "1.0"},
        },
    })
    init_res = wait_for_id(init_id)

    # Configure the session with the requested model / reasoning / fast mode.
    try:
        cfg_err = None
        if reasoning_effort != "high":
            rid_fb = next_id()
            send_json({
                "jsonrpc": "2.0",
                "id": rid_fb,
                "method": "config",
                "params": {"sessionId": session_id, "configId": "reasoning_effort", "value": reasoning_effort},
            })
            wait_for_id(rid_fb, deadline=time.time() + 15.0)
            active_reasoning = reasoning_effort
        else:
            active_reasoning = "high"
        if fast_mode != "off":
            rid_fb = next_id()
            send_json({
                "jsonrpc": "2.0",
                "id": rid_fb,
                "method": "config",
                "params": {"sessionId": session_id, "configId": "fast_mode", "value": fast_mode},
            })
            wait_for_id(rid_fb, deadline=time.time() + 15.0)
            active_fast = fast_mode
        else:
            active_fast = "off"

        if codex_model and codex_model.startswith("gpt-"):
            rid_m = next_id()
            send_json({
                "jsonrpc": "2.0",
                "id": rid_m,
                "method": "config",
                "params": {"sessionId": session_id, "configId": "model", "value": codex_model},
            })
            wait_for_id(rid_m, deadline=time.time() + 15.0)
            usage_stats["model"] = codex_model
        else:
            usage_stats["model"] = "gpt-6.2-astra"
    except Exception as e:
        cfg_err = e
        active_reasoning = reasoning_effort
        active_fast = fast_mode

    if cfg_err is not None:
        emit("log", {"text": f"[CODEX] Session configuration partially failed: {cfg_err}", "level": "warning"})

    emit("log", {
        "text": f"[CODEX] Active Model: {usage_stats['model']} | Power: {active_reasoning} | Fast: {active_fast}",
        "level": "cherry",
    })
    emit("usage", {
        "model": usage_stats["model"],
        "reasoning": usage_stats["reasoning"],
        "context_used": 0,
        "context_size": 0,
        "total_tokens": 0,
    })
    emit("stage", {"stage": 1, "status": "completed", "label": "Codex ACP Session Ready"})

    # Map the codex bridge into SolidCraft live control.
    server_name = "solidflow_cad"
    args, is_live, dest_desc = solidcraft_args, "--connect" in solidcraft_args, "SolidCraft Desktop (live MCP)"

    emit("log", {"text": f"[CODEX] Targeting {dest_desc} via {server_name} MCP tools", "level": "muted"})

    # Start a Codex ACP session that can call SolidCraft tools.
    session_create_id = next_id()
    send_json({
        "jsonrpc": "2.0",
        "id": session_create_id,
        "method": "session/create",
        "params": {
            "sessionId": session_id,
            "sessionName": session_name,
            "config": {
                "model": usage_stats["model"],
                "reasoning_effort": active_reasoning,
                "fast_mode": active_fast,
            },
        },
    })
    session_create_res = wait_for_id(session_create_id)
    session_active = session_create_res.get("result", {}).get("ok", False)

    if not session_active:
        emit("log", {"text": "[CODEX] Failed to start Codex ACP session", "level": "warning"})
        emit("complete", {
            "ok": False,
            "error": "Codex ACP session creation failed",
            "resumable": True,
            "job_id": job_dir.name,
        })
        s.close()
        return {
            "ok": False,
            "part_name": provisional_title,
            "features": 0,
            "volume_mm3": None,
            "closed": False,
            "body_count": 0,
            "review_required": False,
            "validation": {"ok": False, "checks": [], "findings": ["Codex ACP session creation failed"]},
            "evidence_path": str(evidence_path),
            "job_dir": str(job_dir),
            "completed_outputs": [],
        }

    emit("stage", {"stage": 1, "status": "in-progress", "label": "Codex ACP Session Ready"})
    emit("log", {"text": "[CODEX] Codex ACP session started", "level": "success"})
    emit("stage", {"stage": 1, "status": "completed", "label": "Codex ACP Session Ready"})

    # Build the prompt that tells Codex what to model.
    resumed_via_acp = bool(resume_job_dir)
    prev_checkpoint = prev_checkpoint or load_checkpoint(job_dir)

    # Extract callout dimensions from the evidence manifest so Codex gets structured
    # numeric callouts (e.g. "10.94 -> nominal 10.94 inch") rather than raw text.
    callout_dim_lines = _extract_evidence_callout_lines(evidence)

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
        f"- Extracted callout dimensions: {'\n'.join(callout_dim_lines)}\n"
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
            + ("\\n".join(prev_files) if prev_files else "- (None saved yet)")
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
            "Continue modeling from the current state, preserving a designer-editable parametric tree (named parameters, named sketches/features, fully constrained sketches, expressions not magic numbers). "
            "Verify with `measure {}`, save & export, and summarize."
        )
        prompt_blocks = [{"type": "text", "text": instructions}]
    else:
        instructions = (
            f"You are an expert CAD engineer modeling a precise 3D mechanical part in SolidCraft using the `{server_name}` MCP tools.\n\n"
            f"{judgment_override}"
            f"{resume_block}"
            f"Input Drawings ({len(ctx['names'])} file(s)): {', '.join(ctx['names']) or 'Text Specification'}\n"
            f"Local Drawing File Paths (you may crop zoomed detail/section views with PyMuPDF `fitz` at 400 DPI if any callouts are small):\n"
            + "\n".join(f"- {p}" for p in resolved_paths) or "- (None)\n"
            f"Evidence manifest (read this first): {evidence_path}\n"
            f"Job directory (contains evidence.json, evidence.md, and high-resolution crops): {job_dir}\n"
            f"User Notes: {prompt or '(None provided)'}\n"
            f"Target Volume (from drawings if present): {', '.join(f'{v} mm^3' for v in ctx['target_vols']) or 'Not specified'}\n"
            f"Detected drawing facts:\n{evidence_summary}\n"
            f"High-resolution crops (use these for small dimensions and section/detail views):\n{crop_lines}\n"
            f"Attached Drawing Images (overview only; prefer crops for small callouts):\n"
            + "\n".join(f"- Image {idx + 1}: {label}" for idx, (label, _) in enumerate(ctx["images"]))
            or "- (No image attachments)\n"
            f"Save Paths (MUST save & export before finishing):\n"
            f"- Native SolidCraft (.sc): {sc_path}\n"
            f"- AP242 STEP (.step): {step_path}\n\n"
            f"Extracted Drawing Text & Callouts (full copy is in evidence.json):\n{ctx['text'][:4000] or '(No embedded PDF text extracted)'}\n\n"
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
            "9. Reply concisely with the final part title, detected assembly components, key dimensions verified, unresolved dimensions, and measured volume.\n\n"
            "Editable CAD deliverable (required; designers must be able to edit the .sc):\n"
            "- Parameter table first: create named parameters for every driving dimension with units (e.g. \"110 mm\", \"0.47 in\"). Use parameter expressions in sketch dimensions and feature fields; do not hardcode derived numbers or duplicate coordinates when an expression/pattern/mirror can express intent.\n"
            "- Readable feature tree: name every sketch and feature by function (BaseSketch, BaseExtrude, BossSketch, BoltHole, BoltHolePattern, EdgeFillet). One feature = one design intent; keep order logical (base -> main forms -> cuts/holes -> patterns/mirrors -> fillets/chamfers -> shell when appropriate).\n"
            "- Editable sketches: keep sketches simple and on meaningful planes; fully constrain to DOF 0; dimension to origin/axes or explicit datums using expressions; use symmetry/equal/coincident/horizontal/vertical constraints. Prefer `sketch.draw.dimensioned` or parameter-driven `sketch.dimension` values. Avoid dumping unconstrained/freehand geometry.\n"
            "- Repeats and positions: use `solid.pattern.*` / `solid.mirror` for repeated features; for holes/positions that must follow geometry use expressions and/or `solid.hole`/cylinder references instead of absolute coordinates that drift on edits.\n"
            "- Build order/stability: fillet outside edges before shell (except shell-removed edges or curved-face fillet cases per skill). Use primitives (`solid.box`/`solid.cylinder`/`solid.hole`) only when simple and fully parameterized.\n"
            "- Editability smoke test before final save: after a successful `measure`, do one `batch` with `coalesce_parameters:true` that changes 1-2 key parameters, `measure` to confirm bbox/volume moved as expected, then restore original values in one `batch` and `measure` again. Save/export only the restored final state.\n"
            "- Final summary must include: parameter names, major feature/sketch tree, what key parameters control, and any assumptions/unresolved dimensions."
        )
        prompt_blocks = [{"type": "text", "text": instructions}]
        for _, b64_img in ctx["images"]:
            prompt_blocks.append({"type": "image", "data": b64_img, "mimeType": "image/png"})

    prompt_rpc_id = next_id()
    send_json({
        "jsonrpc": "2.0",
        "id": prompt_rpc_id,
        "method": "session/prompt",
        "params": {"sessionId": session_id, "prompt": prompt_blocks},
    })
    prompt_res = wait_for_id(prompt_rpc_id)
    flush_text_buffer()

    p_result = prompt_res.get("result", {})
    usage_obj = p_result.get("usage") or {}
    if usage_obj:
        usage_stats["total_tokens"] = int(usage_obj.get("totalTokens") or 0)

    emit("log", {"text": "[CODEX] Prompt sent to Codex ACP", "level": "muted"})
    emit("stage", {"stage": 2, "status": "in-progress", "label": "Codex ACP Analyzing & Modeling"})

    deadline = time.time() + timeout_s
    last_process = None
    while time.time() < deadline:
        if cancel_event and cancel_event.is_set():
            send_json({
                "jsonrpc": "2.0",
                "id": next_id(),
                "method": "session/cancel",
                "params": {"sessionId": session_id},
            })
            emit("log", {"text": "[CODEX] Build cancelled by user", "level": "warning"})
            emit("complete", {
                "ok": False,
                "cancelled": True,
                "resumable": True,
                "job_id": job_dir.name,
                "part_name": provisional_title,
            })
            s.close()
            return {
                "ok": False,
                "cancelled": True,
                "resumable": True,
                "part_name": provisional_title,
                "job_dir": str(job_dir),
                "completed_outputs": [],
            }

        if on_process:
            try:
                proc_info = on_process()
                if proc_info:
                    last_process = proc_info
            except Exception:
                pass

        try:
            msg = recv_json()
        except Exception:
            time.sleep(1.0)
            continue

        msg_type = msg.get("type")
        if msg_type == "log":
            text = msg.get("text", "")
            level = msg.get("level", "info")
            if text:
                emit("log", {"text": text, "level": level})
        elif msg_type == "metrics":
            emit("metrics", msg.get("data", {}))
        elif msg_type == "stage":
            emit("stage", msg.get("data", {}))
        elif msg_type == "usage":
            emit("usage", msg.get("data", {}))
        elif msg_type == "complete":
            result = msg.get("result", {})
            emit("complete", result)
            s.close()
            return result
        elif msg_type == "error":
            emit("log", {"text": f"[CODEX ERROR] {msg.get('text', msg)}", "level": "warning"})
        elif msg_type == "progress":
            # Codex ACP stream progress may include partial results.
            pass
        else:
            # Unknown event types are ignored.
            pass

    emit("log", {"text": "[CODEX] Build timed out after requested timeout", "level": "warning"})
    emit("complete", {
        "ok": False,
        "error": "build timed out",
        "resumable": True,
        "job_id": job_dir.name,
        "part_name": provisional_title,
    })
    s.close()
    return {
        "ok": False,
        "error": "build timed out",
        "resumable": True,
        "part_name": provisional_title,
        "job_dir": str(job_dir),
        "completed_outputs": [],
    }
