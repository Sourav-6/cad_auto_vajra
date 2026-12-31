"""Thin server entrypoint and compatibility facade for SolidFlow CAD Studio."""

import sys
from pathlib import Path

_FRONTEND_DIR = Path(__file__).resolve().parent
if str(_FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(_FRONTEND_DIR))

from studio import builds, config, handlers, history, kernels, preview, sessions  # noqa: E402
from studio.builds import (  # noqa: E402
    ACTIVE_BUILDS,
    ACTIVE_BUILDS_LOCK,
    _active_job_ids,
    _kill_proc_tree,
    _register_build,
    _set_build_job,
    _set_build_proc,
    _stop_active_build,
    _stop_active_builds_for_job,
    _unregister_build,
)
from studio.config import (  # noqa: E402
    DEFAULT_KERNEL,
    JOBS_DIR,
    KERNELS,
    KERNEL_SOLIDCRAFT,
    KERNEL_SOLIDWORKS,
    OUTPUT_DIR,
    ROOT_DIR,
    SCRIPTS_DIR,
    SESSION_FILE_EXTS,
    SESSION_ID_RE,
    UPLOADS_DIR,
    WORKSPACE_DIR,
    _load_dotenv_file,
    api_agent_bridge,
    cad_synthesizer,
    codex_acp_bridge,
    pdf_cad,
)
from studio.handlers import CADStudioHandler, ThreadedHTTPServer, main  # noqa: E402
from studio.kernels import (  # noqa: E402
    BackendUnavailable,
    _kernel_combination_error,
    _kernel_unavailable_error,
    _reset_solidworks_status_cache,
    _solidworks_capabilities,
    _solidworks_exe_path,
    _solidworks_process_running,
    _solidworks_registry_version,
    get_backend_args,
    get_solidcraft_args,
    get_solidworks_args,
    get_solidworks_status,
    native_model_path,
    normalize_kernel,
)
from studio.preview import (  # noqa: E402
    _compute_pdf_preview_scale,
    _render_pdf_page_pixmap,
    _resolve_pdf_file,
)
from studio.sessions import (  # noqa: E402
    _archive_session_inputs,
    _archive_session_outputs,
    _clean_review_text,
    _complete_review_fields,
    _copy_latest_outputs,
    _create_session,
    _delete_session,
    _mark_session_interrupted,
    _new_job_dir,
    _output_url,
    _parse_selected_filenames,
    _read_json_file,
    _resolve_drawing_path,
    _resolve_session_dir,
    _scan_sessions,
    _session_drawings,
    _session_inputs,
    _session_name,
    _session_outputs,
    _session_slug,
    _session_status,
    _session_summary,
    _session_title,
    _write_session_meta,
    _write_session_name,
)

__all__ = [
    'ACTIVE_BUILDS',
    'ACTIVE_BUILDS_LOCK',
    'BackendUnavailable',
    'CADStudioHandler',
    'DEFAULT_KERNEL',
    'JOBS_DIR',
    'KERNELS',
    'KERNEL_SOLIDCRAFT',
    'KERNEL_SOLIDWORKS',
    'OUTPUT_DIR',
    'ROOT_DIR',
    'SCRIPTS_DIR',
    'SESSION_FILE_EXTS',
    'SESSION_ID_RE',
    'ThreadedHTTPServer',
    'UPLOADS_DIR',
    'WORKSPACE_DIR',
    'builds',
    'config',
    'get_backend_args',
    'get_solidcraft_args',
    'get_solidworks_args',
    'get_solidworks_status',
    'handlers',
    'history',
    'kernels',
    'main',
    'native_model_path',
    'normalize_kernel',
    'preview',
    'sessions',
]


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == '--solidworks-mcp':
        import solidworks_mcp_server
        raise SystemExit(solidworks_mcp_server._main(sys.argv[2:]))
    main()
