import os
import sys
import json
import socket
import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_DIR = ROOT_DIR.parent
OUTPUT_DIR = WORKSPACE_DIR / 'output'
OUTPUT_DIR.mkdir(exist_ok=True)

SC_FILE = OUTPUT_DIR / 'packer_base_plate.sc'
STEP_FILE = OUTPUT_DIR / 'packer_base_plate.step'

def check_live_socket(host='127.0.0.1', port=27878, timeout=0.8):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        res = s.connect_ex((host, port))
        return res == 0
    except Exception:
        return False
    finally:
        s.close()

def get_mcp_args():
    cli_path = r'C:\Program Files\SolidCraft\solidcraft-cli.exe'
    if not os.path.exists(cli_path):
        cli_path = 'solidcraft-cli'

    if check_live_socket('127.0.0.1', 27878):
        print("[SOLIDFLOW] Detected live SolidCraft window on 127.0.0.1:27878 - Connecting live!")
        return [cli_path, 'mcp', '--connect', '127.0.0.1:27878', '--allow-any-path'], True
    else:
        print("[SOLIDFLOW] SolidCraft GUI not open on 27878 - Running high-performance headless MCP engine!")
        return [cli_path, 'mcp', '--headless', '--allow-any-path'], False

def build_model(progress_callback=None):
    args, is_live = get_mcp_args()
    
    # All 28 features in geometric order
    all_commands = [
        # Parameters
        {"command": "parameters.add", "params": {"name": "L_base", "expression": "11 in"}},
        {"command": "parameters.add", "params": {"name": "W_base", "expression": "5 in"}},
        {"command": "parameters.add", "params": {"name": "H_flange", "expression": "0.47 in"}},
        {"command": "parameters.add", "params": {"name": "H_total", "expression": "0.91 in"}},
        {"command": "parameters.add", "params": {"name": "H_floor", "expression": "0.33 in"}},
        {"command": "parameters.add", "params": {"name": "R_base", "expression": "1.9 in"}},
        {"command": "parameters.add", "params": {"name": "L_pocket", "expression": "9.48 in"}},
        {"command": "parameters.add", "params": {"name": "W_pocket", "expression": "3.48 in"}},
        {"command": "parameters.add", "params": {"name": "R_pocket", "expression": "1.14 in"}},
        {"command": "parameters.add", "params": {"name": "D_bore", "expression": "2.74 in"}},
        {"command": "parameters.add", "params": {"name": "D_cbore", "expression": "2.84 in"}},
        
        # 1. Base Flange
        {"command": "sketch.create", "params": {"plane": "XY", "name": "BaseSketch"}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-139.7, -63.5], "p1": [139.7, 63.5], "radius": "R_base"}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": "H_flange", "name": "BaseFlange"}},
        
        # 2. Raised Perimeter Collar
        {"command": "sketch.create", "params": {"plane": "XY", "name": "CollarSketch", "offset": "H_flange"}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-130.175, -53.975], "p1": [130.175, 53.975], "radius": 9.652}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-120.396, -44.196], "p1": [120.396, 44.196], "radius": "R_pocket"}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": "H_total - H_flange", "name": "RaisedCollar"}},

        # 3. Floor Recess & Center Boss
        {"command": "sketch.create", "params": {"plane": "XY", "name": "FloorRecessSketch", "offset": "H_flange"}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-120.396, -44.196], "p1": [120.396, 44.196], "radius": "R_pocket"}},
        {"command": "sketch.circle.center", "params": {"center": [0, 0], "radius": 46.99}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": -3.556, "operation": "cut", "name": "FloorRecess"}},

        # 4. Center Through Bore & Counterbore
        {"command": "solid.cylinder", "params": {"base": [0, 0, -1.0], "diameter": "D_bore", "height": "H_total + 2.0 mm", "operation": "cut", "name": "CenterBore"}},
        {"command": "solid.cylinder", "params": {"base": [0, 0, "H_flange - 0.06 in"], "diameter": "D_cbore", "height": "0.06 in + 1.0 mm", "operation": "cut", "name": "CenterCounterbore"}},

        # 5. 4X Side Collar Full-R Notches
        {"command": "solid.box", "params": {"center": [54.61, 48.641, 17.526], "length": "0.88 in", "width": "0.35 in", "height": 12.0, "operation": "cut", "name": "SideNotch_TR"}},
        {"command": "solid.box", "params": {"center": [-54.61, 48.641, 17.526], "length": "0.88 in", "width": "0.35 in", "height": 12.0, "operation": "cut", "name": "SideNotch_TL"}},
        {"command": "solid.box", "params": {"center": [54.61, -48.641, 17.526], "length": "0.88 in", "width": "0.35 in", "height": 12.0, "operation": "cut", "name": "SideNotch_BR"}},
        {"command": "solid.box", "params": {"center": [-54.61, -48.641, 17.526], "length": "0.88 in", "width": "0.35 in", "height": 12.0, "operation": "cut", "name": "SideNotch_BL"}},

        # 6. 4X Pocket Floor Relief Spotfaces
        {"command": "solid.cylinder", "params": {"base": [54.61, 34.0, 6.858], "diameter": "0.75 in", "height": "0.06 in + 0.1 mm", "operation": "cut", "name": "FloorRelief_TR"}},
        {"command": "solid.cylinder", "params": {"base": [-54.61, 34.0, 6.858], "diameter": "0.75 in", "height": "0.06 in + 0.1 mm", "operation": "cut", "name": "FloorRelief_TL"}},
        {"command": "solid.cylinder", "params": {"base": [54.61, -34.0, 6.858], "diameter": "0.75 in", "height": "0.06 in + 0.1 mm", "operation": "cut", "name": "FloorRelief_BR"}},
        {"command": "solid.cylinder", "params": {"base": [-54.61, -34.0, 6.858], "diameter": "0.75 in", "height": "0.06 in + 0.1 mm", "operation": "cut", "name": "FloorRelief_BL"}},

        # 7. 2X End Collar Interior Notches
        {"command": "solid.box", "params": {"center": [120.396, 0.0, 17.526], "length": "0.30 in", "width": "0.47 in", "height": 12.0, "operation": "cut", "name": "EndCollarNotch_Right"}},
        {"command": "solid.box", "params": {"center": [-120.396, 0.0, 17.526], "length": "0.30 in", "width": "0.47 in", "height": 12.0, "operation": "cut", "name": "EndCollarNotch_Left"}},

        # 8. 2X Outer End Semicircular Alignment Notches
        {"command": "solid.cylinder", "params": {"base": [139.7, 0, -1.0], "diameter": "0.76 in", "height": "H_total + 2.0 mm", "operation": "cut", "name": "OuterAlignNotch_Right"}},
        {"command": "solid.cylinder", "params": {"base": [-139.7, 0, -1.0], "diameter": "0.76 in", "height": "H_total + 2.0 mm", "operation": "cut", "name": "OuterAlignNotch_Left"}},

        # 9. Casing Crown Arch Cut (YZ plane)
        {"command": "sketch.create", "params": {"plane": "YZ", "name": "CrownSketch"}},
        {"command": "sketch.arc.three_point", "params": {"start": [-70.0, 6.477], "through": [0.0, 23.114], "end": [70.0, 6.477]}},
        {"command": "sketch.line", "params": {"points": [[70.0, 6.477], [70.0, 35.0], [-70.0, 35.0], [-70.0, 6.477]]}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": 320, "direction": "symmetric", "operation": "cut", "name": "CasingCrownCut"}},

        # 10. 4X Underside Blind Mounting Tapped Holes (.250-20 UNC)
        {"command": "solid.cylinder", "params": {"base": [43.18, 20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_TR"}},
        {"command": "solid.cylinder", "params": {"base": [-43.18, 20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_TL"}},
        {"command": "solid.cylinder", "params": {"base": [43.18, -20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_BR"}},
        {"command": "solid.cylinder", "params": {"base": [-43.18, -20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_BL"}},

        # 11. Detail C Perimeter Bottom Seal Track
        {"command": "sketch.create", "params": {"plane": "XY", "name": "SealGrooveSketch"}},
        {"command": "sketch.rectangle.center", "params": {"center": [0, 0], "corner": [130.175, 53.975]}},
        {"command": "sketch.rectangle.center", "params": {"center": [0, 0], "corner": [127.381, 51.181]}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": 8.636, "operation": "cut", "name": "DetailC_SealGroove"}}
    ]

    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8'
    )

    init_req = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'solidflow-studio', 'version': '2.0'}}}) + '\n'
    new_req = json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'new_design', 'arguments': {}}}) + '\n'
    batch_req = json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'batch', 'arguments': {'commands': all_commands, 'verbose': False}}}) + '\n'
    save_req = json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'save', 'arguments': {'path': str(SC_FILE)}}}) + '\n'
    export_req = json.dumps({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'export', 'arguments': {'path': str(STEP_FILE)}}}) + '\n'

    full_payload = init_req + new_req + batch_req + save_req + export_req
    stdout, stderr = proc.communicate(input=full_payload, timeout=35)

    batch_result = None
    for line in stdout.strip().splitlines():
        try:
            msg = json.loads(line)
            if msg.get('id') == 3:
                batch_result = msg.get('result')
        except Exception:
            pass

    return {
        'ok': True,
        'live': is_live,
        'features': len(all_commands),
        'step_file': str(STEP_FILE),
        'sc_file': str(SC_FILE),
        'step_size': STEP_FILE.stat().st_size if STEP_FILE.exists() else 0,
        'sc_size': SC_FILE.stat().st_size if SC_FILE.exists() else 0,
        'batch_result': batch_result
    }

if __name__ == '__main__':
    print("Testing build_model with communicate payload...")
    res = build_model(print)
    print("Result:", json.dumps(res, indent=2))


def get_full_model_commands():
    import build_full_model
    # Extract commands directly from build_model function logic
    # Or define standard Baker Hughes commands
    return [
        {"command": "parameters.add", "params": {"name": "L_base", "expression": "11 in"}},
        {"command": "parameters.add", "params": {"name": "W_base", "expression": "5 in"}},
        {"command": "parameters.add", "params": {"name": "H_flange", "expression": "0.47 in"}},
        {"command": "parameters.add", "params": {"name": "H_total", "expression": "0.91 in"}},
        {"command": "parameters.add", "params": {"name": "H_floor", "expression": "0.33 in"}},
        {"command": "parameters.add", "params": {"name": "R_base", "expression": "1.9 in"}},
        {"command": "parameters.add", "params": {"name": "L_pocket", "expression": "9.48 in"}},
        {"command": "parameters.add", "params": {"name": "W_pocket", "expression": "3.48 in"}},
        {"command": "parameters.add", "params": {"name": "R_pocket", "expression": "1.14 in"}},
        {"command": "parameters.add", "params": {"name": "D_bore", "expression": "2.74 in"}},
        {"command": "parameters.add", "params": {"name": "D_cbore", "expression": "2.84 in"}},
        {"command": "sketch.create", "params": {"plane": "XY", "name": "BaseSketch"}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-139.7, -63.5], "p1": [139.7, 63.5], "radius": "R_base"}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": "H_flange", "name": "BaseFlange"}},
        {"command": "sketch.create", "params": {"plane": "XY", "name": "CollarSketch", "offset": "H_flange"}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-130.175, -53.975], "p1": [130.175, 53.975], "radius": 9.652}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-120.396, -44.196], "p1": [120.396, 44.196], "radius": "R_pocket"}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": "H_total - H_flange", "name": "RaisedCollar"}},
        {"command": "sketch.create", "params": {"plane": "XY", "name": "FloorRecessSketch", "offset": "H_flange"}},
        {"command": "sketch.rectangle.rounded", "params": {"p0": [-120.396, -44.196], "p1": [120.396, 44.196], "radius": "R_pocket"}},
        {"command": "sketch.circle.center", "params": {"center": [0, 0], "radius": 46.99}},
        {"command": "sketch.finish", "params": {}},
        {"command": "solid.extrude", "params": {"distance": -3.556, "operation": "cut", "name": "FloorRecess"}},
        {"command": "solid.cylinder", "params": {"base": [0, 0, -1], "diameter": "D_bore", "height": 30.0, "operation": "cut", "name": "MainBore"}},
        {"command": "solid.cylinder", "params": {"base": [0, 0, 11.938], "diameter": "D_cbore", "height": 15.0, "operation": "cut", "name": "MainCounterBore"}},
        {"command": "solid.box", "params": {"center": [0, 53.975, 11.938], "length": 6.35, "width": 4.0, "height": 4.0, "operation": "cut", "name": "Notch_Top"}},
        {"command": "solid.box", "params": {"center": [0, -53.975, 11.938], "length": 6.35, "width": 4.0, "height": 4.0, "operation": "cut", "name": "Notch_Bottom"}},
        {"command": "solid.box", "params": {"center": [130.175, 0, 11.938], "length": 4.0, "width": 6.35, "height": 4.0, "operation": "cut", "name": "Notch_Right"}},
        {"command": "solid.box", "params": {"center": [-130.175, 0, 11.938], "length": 4.0, "width": 6.35, "height": 4.0, "operation": "cut", "name": "Notch_Left"}},
        {"command": "solid.cylinder", "params": {"base": [43.18, 20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_TR"}},
        {"command": "solid.cylinder", "params": {"base": [-43.18, 20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_TL"}},
        {"command": "solid.cylinder", "params": {"base": [43.18, -20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_BR"}},
        {"command": "solid.cylinder", "params": {"base": [-43.18, -20.135, -0.1], "diameter": "0.25 in", "height": "0.39 in + 0.1 mm", "operation": "cut", "name": "MountHole_BL"}}
    ]
