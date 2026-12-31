"""
Live SolidCraft CAD Builder & 2D Blueprint Analyzer
===================================================
Analyzes ANY mechanical engineering drawing (PDF, PNG, JPG), extracts all nominal
measurements, dimensions, configuration tables, and design intent from the PDF,
and executes the parametric 3D CAD features live in the SolidCraft desktop application.

Usage:
    python scripts/live_builder.py [path/to/drawing.pdf]
    python scripts/live_builder.py --help
"""

import os
import shutil
import sys
import re
import json
import time
import socket
import threading
import queue
import argparse
import subprocess
from pathlib import Path

# Add project root and scripts directories to sys.path
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent.parent
for _p in (ROOT_DIR, SCRIPTS_DIR, SCRIPTS_DIR / 'blueprint'):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import blueprint_analyzer

def get_solidcraft_args(host='127.0.0.1', port=27878):
    """
    Finds SolidCraft CLI and reads the live control token from LocalAppData.
    """
    override = (os.environ.get('SOLIDCRAFT_CLI') or '').strip()
    if override:
        cli_path = override
    else:
        cli_path = shutil.which('solidcraft-cli') or (
            r'C:\Program Files\SolidCraft\solidcraft-cli.exe'
            if os.name == 'nt' and os.path.exists(r'C:\Program Files\SolidCraft\solidcraft-cli.exe')
            else 'solidcraft-cli'
        )

    token = None
    local_app_data = os.environ.get('LOCALAPPDATA', '')
    if local_app_data:
        candidates = [
            Path(local_app_data) / 'SolidCraft' / 'control' / f'{port}.token',
            Path(local_app_data) / 'SolidCraft' / 'control' / 'current.token',
        ]
        for tc in candidates:
            if tc.exists():
                try:
                    token = tc.read_text(encoding='utf-8').strip()
                    if token:
                        break
                except Exception:
                    pass

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    is_live = False
    try:
        res = s.connect_ex((host, port))
        is_live = (res == 0)
    except Exception:
        is_live = False
    finally:
        s.close()

    allow_any = os.environ.get('CAD_STUDIO_ALLOW_ANY_PATH', '').strip() == '1'
    if is_live:
        args = [cli_path, 'mcp', '--connect', f'{host}:{port}']
        if token:
            args.extend(['--token', token])
        if allow_any:
            args.append('--allow-any-path')
        return args, True, f"SolidCraft Desktop GUI ({host}:{port})"
    else:
        args = [cli_path, 'mcp', '--headless']
        if allow_any:
            args.append('--allow-any-path')
        return args, False, "SolidCraft Headless MCP Engine"

def rpc_call(proc, out_q, method, params=None, msg_id=1, timeout_s=120.0):
    req = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
    if params:
        req['params'] = params
    payload = json.dumps(req) + '\n'
    proc.stdin.write(payload)
    proc.stdin.flush()
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for SolidCraft RPC reply id={msg_id}")
        try:
            line = out_q.get(timeout=min(0.5, remaining))
        except queue.Empty:
            continue
        if line is None:
            return None
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get('id') == msg_id:
            return msg

def find_candidate_drawings():
    candidates = []
    uploads_dir = ROOT_DIR / 'frontend' / 'uploads'
    if uploads_dir.exists():
        for f in uploads_dir.glob('*.pdf'):
            candidates.append(f)
    for f in (ROOT_DIR / 'PracticeSolids').rglob('*.pdf'):
        candidates.append(f)
    return candidates

def analyze_and_build(drawing_path, execute=True):
    path = Path(drawing_path)
    if not path.exists():
        # Check in uploads
        alt = ROOT_DIR / 'frontend' / 'uploads' / drawing_path
        if alt.exists():
            path = alt
        else:
            print(f"Error: Drawing file not found: {drawing_path}")
            sys.exit(1)

    print("=" * 68)
    print("  SOLIDFLOW PRECISION BLUEPRINT ANALYZER & LIVE CAD BUILDER")
    print("=" * 68)
    print(f"Analyzing input document: {path.name}")
    print(f"Path: {path.resolve()}\n")

    # 1. Extract blueprint data
    img, text, target_vol, problem_id, callout_numbers = blueprint_analyzer.extract_drawing_data(path)

    # Clean display of extracted details
    units = "MMGS"
    if re.search(r'\b(?:ips|inch(?:es)?)\b', text, re.I):
        units = "IPS (Inches)"
    elif re.search(r'\b(?:mmgs|mm)\b', text, re.I):
        units = "MMGS (Millimeters)"

    first_lines = [l.strip() for l in text.splitlines() if l.strip()]
    header_info = ""
    for l in first_lines[:8]:
        if "level" in l.lower() or "practice" in l.lower() or "certification" in l.lower() or "cswa" in l.lower() or "cswp" in l.lower():
            header_info += f"  • {l}\n"

    print("--------------------------------------------------------------------")
    print(" 1. BLUEPRINT METADATA & DESIGN INTENT RECOGNITION")
    print("--------------------------------------------------------------------")
    if header_info:
        print("Header Info:")
        print(header_info.rstrip())
    print(f"Detected Units:       {units}")
    if target_vol:
        print(f"Target Volume:        {target_vol:,.2f} mm³")
    else:
        print("Target Volume:        Not specified in title block")

    if callout_numbers:
        print(f"Extracted Callouts:   {', '.join([str(n) for n in callout_numbers[:10]])}...")

    # Check for hints or configuration
    config_match = re.search(r'(?:current configuration|config\s*([a-d0-9]+))', text, re.I)
    if config_match:
        print(f"Active Configuration: {config_match.group(0).strip()}")

    hint_match = re.search(r'hint\s*:\s*([^\n]+)', text, re.I)
    if hint_match:
        print(f"Drawing Hint:         {hint_match.group(1).strip()}")

    # 2. Synthesize features
    print("\n--------------------------------------------------------------------")
    print(" 2. PARAMETRIC 3D CAD FEATURE DECOMPOSITION")
    print("--------------------------------------------------------------------")
    steps, part_title, meta = blueprint_analyzer.analyze_and_synthesize(path)

    print(f"Part Title:           {part_title}")
    print(f"Total Features:       {len(steps)} parametric operations")
    for i, (step_name, cmds) in enumerate(steps, start=1):
        cmd_names = ", ".join([c.get('command', 'op') for c in cmds])
        print(f"  [{i}/{len(steps)}] {step_name}")
        print(f"        └─ Operations: {cmd_names}")

    if not execute:
        print("\nAnalysis complete. (Dry-run mode, skipping live SolidCraft build)")
        return

    # 3. Connect to SolidCraft
    print("\n--------------------------------------------------------------------")
    print(" 3. CONNECTING TO SOLIDCRAFT CAD ENGINE")
    print("--------------------------------------------------------------------")
    args, is_live, dest_desc = get_solidcraft_args()
    print(f"Target Destination:   {dest_desc}")
    if is_live:
        print("Live Connection:      CONNECTED (Changes will stream live into your open desktop window!)")
    else:
        print("Live Connection:      Headless MCP Engine active (Model will be compiled & saved)")

    # 4. Stream commands
    print("\n--------------------------------------------------------------------")
    print(" 4. EXECUTING LIVE CAD CONSTRUCTION IN SOLIDCRAFT")
    print("--------------------------------------------------------------------")
    all_cmds = []
    for _, cmds in steps:
        all_cmds.extend(cmds)

    slug = re.sub(r'[^a-zA-Z0-9_-]', '_', part_title.split('(')[0].strip().lower()).strip('_') or 'custom_model'
    output_dir = ROOT_DIR / 'output'
    output_dir.mkdir(exist_ok=True)
    sc_file = output_dir / f"{slug}.sc"
    step_file = output_dir / f"{slug}.step"

    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1)
    out_q = queue.Queue()

    def _drain_stdout():
        try:
            for line in proc.stdout:
                out_q.put(line)
        except Exception:
            pass
        finally:
            out_q.put(None)

    def _drain_stderr():
        try:
            for _ in proc.stderr:
                pass
        except Exception:
            pass

    threading.Thread(target=_drain_stdout, daemon=True).start()
    threading.Thread(target=_drain_stderr, daemon=True).start()

    try:
        msg_id = 1
        # 1. Initialize
        rpc_call(proc, out_q, 'initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'solidflow-live', 'version': '2.0'}}, msg_id=msg_id)
        msg_id += 1

        # 2. Reset canvas
        print("→ Resetting SolidCraft canvas (new design)...")
        rpc_call(proc, out_q, 'tools/call', {'name': 'new_design', 'arguments': {}}, msg_id=msg_id)
        msg_id += 1

        # 3. Stream feature batches
        for i, (step_name, cmds) in enumerate(steps, start=1):
            print(f"→ [{i}/{len(steps)}] Building: {step_name} ({len(cmds)} ops)...", end="", flush=True)
            res = rpc_call(proc, out_q, 'tools/call', {'name': 'batch', 'arguments': {'commands': cmds, 'verbose': False}}, msg_id=msg_id)
            msg_id += 1
            if not res or res.get('error') or (res.get('result') or {}).get('isError'):
                print(" ! Notice")
            else:
                print(" ✓ Done")
            time.sleep(0.1)

        # 4. Measure volumetric accuracy
        print("\n--------------------------------------------------------------------")
        print(" 5. VOLUMETRIC ACCURACY & PHYSICAL VALIDATION")
        print("--------------------------------------------------------------------")
        meas_res = rpc_call(proc, out_q, 'tools/call', {'name': 'measure', 'arguments': {}}, msg_id=msg_id)
        msg_id += 1

        measured_vol = None
        if meas_res and 'result' in meas_res:
            try:
                content = json.loads(meas_res['result']['content'][0]['text'])
                total = content.get('total') or {}
                measured_vol = total.get('volume_mm3')
                area = total.get('area_mm2')
                mass = total.get('mass_g')
                bodies = content.get('bodies') or []
                bbox = bodies[0].get('bbox', {}) if bodies else {}

                if measured_vol is not None:
                    print(f"Measured Volume:      {measured_vol:,.2f} mm³")
                if area is not None:
                    print(f"Surface Area:         {area:,.2f} mm²")
                if mass is not None:
                    print(f"Total Mass:           {mass:,.2f} g")
                if bbox:
                    print(f"Bounding Box:         X:[{bbox.get('min', [0])[0]:.1f}, {bbox.get('max', [0])[0]:.1f}], Y:[{bbox.get('min', [0,0])[1]:.1f}, {bbox.get('max', [0,0])[1]:.1f}], Z:[{bbox.get('min', [0,0,0])[2]:.1f}, {bbox.get('max', [0,0,0])[2]:.1f}] mm")

                if target_vol and measured_vol:
                    err = abs(measured_vol - target_vol) / target_vol * 100
                    print(f"Target Volume:        {target_vol:,.2f} mm³")
                    print(f"Difference:           {measured_vol - target_vol:+,.2f} mm³ ({err:.2f}% error)")
                    if err < 1.0:
                        print("Accuracy Status:      ✓ HIGH PRECISION (< 1% error - Mechanical Standard Met)")
                    elif err < 5.0:
                        print("Accuracy Status:      ~ ACCEPTABLE (< 5% error)")
                    else:
                        print(f"Accuracy Status:      Noticeable variance ({err:.2f}%)")
            except Exception as pe:
                print(f"Notice: Parsing measurement: {pe}")

        # 5. Save & Export
        save_res = rpc_call(proc, out_q, 'tools/call', {'name': 'save', 'arguments': {'path': str(sc_file)}}, msg_id=msg_id)
        msg_id += 1
        exp_res = rpc_call(proc, out_q, 'tools/call', {'name': 'export', 'arguments': {'path': str(step_file)}}, msg_id=msg_id)
        msg_id += 1
        if (save_res or {}).get('error') or ((save_res or {}).get('result') or {}).get('isError'):
            raise RuntimeError(f"Save failed: {save_res}")
        if (exp_res or {}).get('error') or ((exp_res or {}).get('result') or {}).get('isError'):
            raise RuntimeError(f"Export failed: {exp_res}")
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    print("\n--------------------------------------------------------------------")
    print(" 6. EXPORT ARTIFACTS GENERATED")
    print("--------------------------------------------------------------------")
    print(f"SolidCraft Native (.sc):  {sc_file.resolve()}")
    print(f"STEP B-Rep Solid (.step): {step_file.resolve()}")
    print("=" * 68)
    print("✓ BUILD COMPLETED SUCCESSFULLY")
    print("=" * 68)

def main():
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="Live SolidCraft CAD Builder & 2D Blueprint Analyzer")
    parser.add_argument('drawing', nargs='?', default=None, help="Path to input 2D blueprint (PDF, PNG, JPG)")
    parser.add_argument('--dry-run', action='store_true', help="Analyze blueprint without executing in SolidCraft")
    args = parser.parse_args()

    drawing_file = args.drawing
    if not drawing_file:
        # Check most recent upload
        uploads = ROOT_DIR / 'frontend' / 'uploads'
        if uploads.exists():
            recent = sorted(uploads.glob('*.pdf'), key=lambda p: p.stat().st_mtime, reverse=True)
            if recent:
                drawing_file = str(recent[0])
                print(f"Auto-selected latest blueprint: {recent[0].name}")

    if not drawing_file:
        print("Usage: python scripts/live_builder.py <path_to_blueprint.pdf>")
        print("\nAvailable sample blueprints:")
        for p in find_candidate_drawings()[:12]:
            print(f"  - {p.relative_to(ROOT_DIR)}")
        sys.exit(1)

    analyze_and_build(drawing_file, execute=not args.dry_run)

if __name__ == '__main__':
    main()
