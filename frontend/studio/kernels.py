"""CAD kernel discovery, capability probing, and launch argument resolution."""

import importlib.util
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .config import (
    DEFAULT_KERNEL,
    KERNELS,
    KERNEL_SOLIDCRAFT,
    KERNEL_SOLIDWORKS,
)

_SOLIDWORKS_STATUS_CACHE = {'value': None, 'at': 0.0}
_SOLIDWORKS_STATUS_TTL = 10.0


class BackendUnavailable(RuntimeError):
    """Raised when a requested CAD kernel cannot be used on this machine."""


def normalize_kernel(value, default=None):
    """Return a valid kernel name or raise ValueError for an unknown one."""
    raw = str(value or '').strip().lower()
    if not raw:
        return default or DEFAULT_KERNEL
    if raw in KERNELS:
        return raw
    raise ValueError(
        f"Unknown CAD backend '{raw}'. Choose one of: {', '.join(KERNELS)}."
    )


def get_solidcraft_args(host='127.0.0.1', port=27878):
    cli_path = config.find_solidcraft_cli() or 'solidcraft-cli'
    allow_any = os.environ.get('CAD_STUDIO_ALLOW_ANY_PATH', '').strip() == '1'
    if config.is_hosted_mode():
        args = [cli_path, 'mcp', '--headless']
        if allow_any:
            args.append('--allow-any-path')
        return args, False, "SolidCraft Engine (Headless MCP)"

    token = None
    local_app_data = os.environ.get('LOCALAPPDATA', '')
    if local_app_data:
        token_candidates = [
            Path(local_app_data) / 'SolidCraft' / 'control' / f'{port}.token',
            Path(local_app_data) / 'SolidCraft' / 'control' / 'current.token',
        ]
        for tc in token_candidates:
            try:
                if tc.exists():
                    token = tc.read_text(encoding='utf-8').strip()
                    if token:
                        break
            except OSError:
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

    if is_live:
        args = [cli_path, 'mcp', '--connect', f'{host}:{port}']
        if token:
            args.extend(['--token', token])
        if allow_any:
            args.append('--allow-any-path')
        return args, True, f"SolidCraft Desktop Window ({host}:{port})"
    args = [cli_path, 'mcp', '--headless']
    if allow_any:
        args.append('--allow-any-path')
    return args, False, "SolidCraft Engine (Headless MCP)"


_SW_PROGID_BY_YEAR = (
    (2027, 'SldWorks.Application.35'),
    (2026, 'SldWorks.Application.34'),
    (2025, 'SldWorks.Application.33'),
    (2024, 'SldWorks.Application.32'),
    (2023, 'SldWorks.Application.31'),
)
_SW_YEAR_BY_REV = {progid.rsplit('.', 1)[-1]: str(year) for year, progid in _SW_PROGID_BY_YEAR}


def _parse_local_server_exe(raw_cmd):
    """Extract the executable path from a Windows COM LocalServer32 command string."""
    text = str(raw_cmd or '').strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        if end > 1:
            return text[1:end].strip() or None
    lower = text.lower()
    idx = lower.find('sldworks.exe')
    if idx != -1:
        return text[: idx + len('sldworks.exe')].strip() or None
    return text.split()[0].strip() or None


def _solidworks_candidate_progids():
    """Return ordered SolidWorks COM ProgIDs honoring optional env overrides."""
    explicit_progid = (os.environ.get('SOLIDWORKS_PROGID') or '').strip()
    if explicit_progid:
        return [explicit_progid]
    explicit_ver = (os.environ.get('SOLIDWORKS_VERSION') or '').strip()
    if explicit_ver:
        for year, progid in _SW_PROGID_BY_YEAR:
            if explicit_ver == str(year) or explicit_ver == progid.rsplit('.', 1)[-1]:
                return [progid, 'SldWorks.Application']
    return ['SldWorks.Application'] + [progid for _, progid in _SW_PROGID_BY_YEAR]


def _solidworks_com_exe_and_version():
    """Resolve (exe_path, year_str, progid) from Windows COM registry keys."""
    if os.name != 'nt':
        return None, '', ''
    try:
        import winreg
    except ImportError:
        return None, '', ''
    for progid in _solidworks_candidate_progids():
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f'{progid}\\CLSID') as clsid_key:
                clsid = str(winreg.QueryValueEx(clsid_key, '')[0] or '').strip()
            if not clsid:
                continue
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f'CLSID\\{clsid}\\LocalServer32') as srv_key:
                raw_cmd = winreg.QueryValueEx(srv_key, '')[0]
        except OSError:
            continue
        exe_str = _parse_local_server_exe(raw_cmd)
        if not exe_str:
            continue
        exe = Path(exe_str)
        if exe.is_file():
            year = _SW_YEAR_BY_REV.get(progid.rsplit('.', 1)[-1], '')
            if not year:
                m = re.search(r'(20\d{2})', str(exe))
                year = m.group(1) if m else ''
            return exe, year, progid
    return None, '', ''


def _solidworks_exe_path():
    if os.name != 'nt':
        return None
    override = (os.environ.get('SOLIDWORKS_EXE') or '').strip()
    if override:
        cand = Path(override)
        if cand.is_file():
            return cand
    com_exe, _com_year, _com_progid = _solidworks_com_exe_and_version()
    if com_exe is not None:
        return com_exe
    roots = []
    for env_name in ('ProgramW6432', 'ProgramFiles', 'ProgramFiles(x86)'):
        base = os.environ.get(env_name)
        if base:
            roots.append(Path(base))
    matches = []
    for root in roots:
        for pattern in ('SOLIDWORKS*/*/SLDWORKS.exe', 'SOLIDWORKS*/*/*/SLDWORKS.exe', 'SolidWorks*/SLDWORKS.exe'):
            try:
                for candidate in root.glob(pattern):
                    if candidate.is_file():
                        matches.append(candidate)
            except OSError:
                continue
    if matches:
        def _sort_key(path):
            m = re.search(r'(20\d{2})', str(path))
            return (int(m.group(1)) if m else 0, str(path).lower())
        matches.sort(key=_sort_key, reverse=True)
        return matches[0]
    return None


def _solidworks_registry_version():
    if os.name != 'nt':
        return ''
    _com_exe, com_year, _com_progid = _solidworks_com_exe_and_version()
    if com_year:
        return com_year
    try:
        import winreg
    except ImportError:
        return ''
    years = []
    for hive, path in (
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\SolidWorks'),
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\SolidWorks'),
        (winreg.HKEY_CURRENT_USER, r'Software\SolidWorks'),
    ):
        try:
            with winreg.OpenKey(hive, path) as key:
                count = winreg.QueryInfoKey(key)[0]
                names = [winreg.EnumKey(key, i) for i in range(count)]
        except OSError:
            continue
        for name in names:
            match = re.search(r'(20\d{2})', name)
            if match:
                years.append(int(match.group(1)))
    if years:
        return str(max(years))
    return ''


def _solidworks_process_running():
    if os.name != 'nt':
        return False
    try:
        result = subprocess.run(
            ['tasklist', '/FI', 'IMAGENAME eq SLDWORKS.exe', '/NH'],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return 'sldworks.exe' in (result.stdout or '').lower()
    except Exception:
        return False


def _solidworks_capabilities():
    """Registry-derived command manifest, without touching COM."""
    try:
        import solidworks_commands
        manifest = solidworks_commands.capabilities()
    except Exception as exc:  # pragma: no cover - adapter import failure
        return {'available': False, 'reason': str(exc)}
    return {
        'available': True,
        'kernel': manifest.get('kernel'),
        'adapter_version': manifest.get('adapter_version'),
        'manifest_version': manifest.get('manifest_version'),
        'fingerprint': manifest.get('fingerprint'),
        'command_count': manifest.get('command_count'),
        'tiers': manifest.get('tiers'),
    }


def get_solidworks_status(refresh=False):
    """Report whether the SolidWorks kernel is installed, runnable, and running."""
    now = time.time()
    cached = _SOLIDWORKS_STATUS_CACHE.get('value')
    if (
        not refresh
        and cached is not None
        and now - _SOLIDWORKS_STATUS_CACHE.get('at', 0.0) < _SOLIDWORKS_STATUS_TTL
    ):
        return dict(cached)

    scripts_dir = Path(config.server_attr('SCRIPTS_DIR', config.SCRIPTS_DIR))
    exe_fn = config.server_attr('_solidworks_exe_path', _solidworks_exe_path)
    exe_path = exe_fn()
    installed = exe_path is not None
    reg_fn = config.server_attr('_solidworks_registry_version', _solidworks_registry_version)
    version = reg_fn() if installed else ''
    adapter_present = (scripts_dir / 'solidworks' / 'solidworks_mcp_server.py').is_file()
    com_ready = importlib.util.find_spec('win32com') is not None
    proc_fn = config.server_attr('_solidworks_process_running', _solidworks_process_running)
    running = proc_fn() if installed else False
    cap_fn = config.server_attr('_solidworks_capabilities', _solidworks_capabilities)
    available = bool(installed and adapter_present and com_ready)

    if not installed:
        reason = 'SolidWorks is not installed on this machine.'
    elif not adapter_present:
        reason = 'SolidWorks adapter is not installed (scripts/solidworks/solidworks_mcp_server.py is missing).'
    elif not com_ready:
        reason = 'pywin32 is not installed; run: pip install pywin32'
    else:
        reason = ''

    status = {
        'available': available,
        'installed': installed,
        'adapter': adapter_present,
        'com_ready': com_ready,
        'version': version,
        'running': running,
        'exe': str(exe_path) if exe_path else '',
        'reason': reason,
        'capabilities': cap_fn(),
        'status': 'ONLINE' if (available and running) else ('READY' if available else 'UNAVAILABLE'),
        'description': (
            'SolidWorks COM Adapter (running)'
            if (available and running)
            else ('SolidWorks COM Adapter (ready)' if available else reason)
        ),
    }
    _SOLIDWORKS_STATUS_CACHE['value'] = dict(status)
    _SOLIDWORKS_STATUS_CACHE['at'] = now
    return dict(status)


def _reset_solidworks_status_cache():
    _SOLIDWORKS_STATUS_CACHE['value'] = None
    _SOLIDWORKS_STATUS_CACHE['at'] = 0.0


def get_solidworks_args(*_args, **_kwargs):
    """Return the MCP launch command for the SolidWorks adapter."""
    status_fn = config.server_attr('get_solidworks_status', get_solidworks_status)
    status = status_fn()
    if not status.get('available'):
        raise BackendUnavailable(f"SolidWorks backend unavailable: {status.get('reason') or 'not ready'}")
    if getattr(sys, 'frozen', False):
        cmd = [sys.executable, '--solidworks-mcp', '--stdio']
    else:
        scripts_dir = Path(config.server_attr('SCRIPTS_DIR', config.SCRIPTS_DIR))
        adapter = scripts_dir / 'solidworks' / 'solidworks_mcp_server.py'
        cmd = [sys.executable, str(adapter), '--stdio']
    return (
        cmd,
        bool(status.get('running')),
        f"SolidWorks COM Adapter ({status.get('version') or 'detected'})",
    )


def get_backend_args(kernel=None, host='127.0.0.1', port=27878):
    """Resolve the MCP launch args for a kernel (SolidCraft stays the default)."""
    kernel = normalize_kernel(kernel)
    if kernel == KERNEL_SOLIDCRAFT:
        sc_fn = config.server_attr('get_solidcraft_args', get_solidcraft_args)
        return sc_fn(host, port)
    sw_fn = config.server_attr('get_solidworks_args', get_solidworks_args)
    return sw_fn()


def native_model_path(base_dir, slug, kernel=None, document_type=None):
    """Native model path for a kernel: ``.sldasm``/``.sldprt`` on SolidWorks, ``.sc`` otherwise."""
    if normalize_kernel(kernel) == KERNEL_SOLIDWORKS:
        suffix = '.sldasm' if str(document_type or '').strip().lower() == 'assembly' else '.sldprt'
        return Path(base_dir) / f"{slug}{suffix}"
    return Path(base_dir) / f"{slug}.sc"


def _kernel_combination_error(kernel, engine):
    """Return a user-facing error for an unsupported kernel/engine pair, else ''."""
    if kernel != KERNEL_SOLIDWORKS:
        return ''
    engine_name = str(engine or '').strip().lower()
    if engine_name in ('local', 'blueprint'):
        return (
            'The Blueprint engine does not support the SolidWorks backend yet (deferred to M4). '
            'Choose the API or Codex ACP engine.'
        )
    return ''


def _kernel_unavailable_error(kernel):
    if kernel != KERNEL_SOLIDWORKS:
        return ''
    status_fn = config.server_attr('get_solidworks_status', get_solidworks_status)
    status = status_fn()
    if status.get('available'):
        return ''
    return (
        'SolidWorks backend unavailable: '
        + (status.get('reason') or 'SolidWorks adapter is not ready')
        + ' Use the SolidCraft kernel for now.'
    )
