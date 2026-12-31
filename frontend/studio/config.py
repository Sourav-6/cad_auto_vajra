"""Configuration, path resolution, environment bootstrap, and optional bridge imports."""

import os
import re
import shutil
import sys
from pathlib import Path


def _load_dotenv_file(path):
    """Load KEY=VALUE pairs from a .env file without overriding existing env vars."""
    try:
        env_path = Path(path)
        if not env_path.is_file():
            return False
        for raw in env_path.read_text(encoding='utf-8-sig').splitlines():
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
            if value[:1] in ('"', "'"):
                quote = value[0]
                end = value.find(quote, 1)
                tail = value[end + 1:].strip() if end != -1 else ''
                if end != -1 and (not tail or tail.startswith('#')):
                    value = value[1:end]
            else:
                # Unquoted inline comments (whitespace + '#') are documentation, not part of the value.
                value = re.sub(r'\s+#.*$', '', value).strip()
            if name not in os.environ:
                os.environ[name] = value
        return True
    except Exception:
        return False


def _resolve_dirs():
    """Resolve app directories for both source checkout and PyInstaller bundle.

    In a frozen onedir build, PyInstaller derives a bundled module's ``__file__``
    from its module name (e.g. ``_internal/studio/config.pyc``), so relying on
    ``Path(__file__).parent.parent`` lands in ``_internal`` instead of the
    ``_internal/frontend`` directory where index.html/css/js are bundled.
    """
    source_root = Path(__file__).resolve().parent.parent
    if getattr(sys, 'frozen', False):
        meipass = Path(getattr(sys, '_MEIPASS', ''))
        frontend = meipass / 'frontend'
        root_dir = frontend if (frontend / 'index.html').is_file() else (
            meipass if (meipass / 'index.html').is_file() else source_root
        )
        workspace_dir = Path(sys.executable).resolve().parent
        scripts_dir = meipass / 'scripts'
        if not scripts_dir.is_dir():
            scripts_dir = workspace_dir / 'scripts'
    else:
        root_dir = source_root
        workspace_dir = root_dir.parent
        scripts_dir = workspace_dir / 'scripts'
    return root_dir, workspace_dir, scripts_dir


ROOT_DIR, WORKSPACE_DIR, SCRIPTS_DIR = _resolve_dirs()
OUTPUT_DIR = WORKSPACE_DIR / 'output'
JOBS_DIR = OUTPUT_DIR / 'jobs'
UPLOADS_DIR = ROOT_DIR / 'uploads'

SESSION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
SESSION_FILE_EXTS = ('.sc', '.sldprt', '.sldasm', '.step', '.stp', '.json', '.png', '.stl', '.3mf', '.obj')

for _dotenv_candidate in (WORKSPACE_DIR / '.env', ROOT_DIR / '.env'):
    _load_dotenv_file(_dotenv_candidate)

KERNEL_SOLIDCRAFT = 'solidcraft'
KERNEL_SOLIDWORKS = 'solidworks'
KERNELS = (KERNEL_SOLIDCRAFT, KERNEL_SOLIDWORKS)
DEFAULT_KERNEL = str(os.environ.get('CAD_BACKEND') or KERNEL_SOLIDCRAFT).strip().lower()
if DEFAULT_KERNEL not in KERNELS:
    DEFAULT_KERNEL = KERNEL_SOLIDCRAFT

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


def is_hosted_mode() -> bool:
    """Return True when CAD_STUDIO_MODE=hosted (disables desktop-only actions)."""
    return (os.environ.get('CAD_STUDIO_MODE') or '').strip().lower() == 'hosted'


def find_solidcraft_cli() -> str | None:
    """Locate the solidcraft-cli binary honoring SOLIDCRAFT_CLI, PATH, and Windows default."""
    override = (os.environ.get('SOLIDCRAFT_CLI') or '').strip()
    if override:
        if Path(override).is_file():
            return override
        resolved = shutil.which(override)
        if resolved:
            return resolved
        return None
    on_path = shutil.which('solidcraft-cli')
    if on_path:
        return on_path
    if os.name == 'nt':
        win_default = r'C:\Program Files\SolidCraft\solidcraft-cli.exe'
        if os.path.isfile(win_default):
            return win_default
    return None


def server_attr(name, default=None):
    """Read an overridable attribute from the `server` facade if loaded (for tests)."""
    for mod_name in ('server', 'frontend.server'):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, name):
            return getattr(mod, name)
    return default
