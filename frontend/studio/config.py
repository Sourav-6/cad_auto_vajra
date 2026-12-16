"""Configuration, path resolution, environment bootstrap, and optional bridge imports."""

import os
import re
import sys
from pathlib import Path


def _load_dotenv_file(path):
    """Load KEY=VALUE pairs from a .env file without overriding existing env vars."""
    try:
        env_path = Path(path)
        if not env_path.is_file():
            return False
        for raw in env_path.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            name = name.strip()
            if name.lower().startswith('export '):
                name = name[7:].strip()
            if not name:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if name not in os.environ:
                os.environ[name] = value
        return True
    except Exception:
        return False


ROOT_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_DIR = ROOT_DIR.parent
OUTPUT_DIR = WORKSPACE_DIR / 'output'
JOBS_DIR = OUTPUT_DIR / 'jobs'
SCRIPTS_DIR = WORKSPACE_DIR / 'scripts'
UPLOADS_DIR = ROOT_DIR / 'uploads'

SESSION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
SESSION_FILE_EXTS = ('.sc', '.sldprt', '.step', '.stp', '.json', '.png', '.stl', '.3mf', '.obj')

KERNEL_SOLIDCRAFT = 'solidcraft'
KERNEL_SOLIDWORKS = 'solidworks'
KERNELS = (KERNEL_SOLIDCRAFT, KERNEL_SOLIDWORKS)
DEFAULT_KERNEL = str(os.environ.get('CAD_BACKEND') or KERNEL_SOLIDCRAFT).strip().lower()
if DEFAULT_KERNEL not in KERNELS:
    DEFAULT_KERNEL = KERNEL_SOLIDCRAFT

for _dotenv_candidate in (WORKSPACE_DIR / '.env', ROOT_DIR / '.env'):
    _load_dotenv_file(_dotenv_candidate)

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
# Subfolder paths so flat imports like ``import solidworks_commands`` still resolve
# after the scripts/ reorganization (modules now live under scripts/<folder>/).
for _sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    _sub_dir = SCRIPTS_DIR / _sub
    if _sub_dir.is_dir() and str(_sub_dir) not in sys.path:
        sys.path.insert(0, str(_sub_dir))

import pdf_cad  # noqa: E402

OUTPUT_DIR.mkdir(exist_ok=True)
UPLOADS_DIR.mkdir(exist_ok=True)

try:
    import build_full_model  # noqa: E402
except ImportError:
    build_full_model = None

try:
    import cad_synthesizer  # noqa: E402
except ImportError:
    cad_synthesizer = None

try:
    import codex_acp_bridge  # noqa: E402
except ImportError:
    codex_acp_bridge = None

try:
    import api_agent_bridge  # noqa: E402
except ImportError:
    api_agent_bridge = None


def server_attr(name, default=None):
    """Read an overridable attribute from the `server` facade if loaded (for tests)."""
    for mod_name in ('server', 'frontend.server'):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, name):
            return getattr(mod, name)
    return default
