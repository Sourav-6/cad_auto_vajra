"""
SolidWorks COM adapter, command translator, and MCP server.

Re-export so flat imports like ``import solidworks_api``,
``import solidworks_commands``, ``import solidworks_mcp_server``, and ``import smoke_solidworks``
still work when ``scripts/`` is on ``sys.path``.
"""

from .solidworks_api import (  # noqa: F401
    SolidWorksSession,
    SolidWorksDocument,
    SolidWorksError,
    SolidWorksUnavailable,
    SolidWorksTimeout,
    UnsupportedGeometry,
    ExpressionError,
    evaluate_expression,
    mm_to_m,
    m_to_mm,
    mm3_to_m3,
    m3_to_mm3,
    deg_to_rad,
    rad_to_deg,
    ADAPTER_VERSION,
    KERNEL,
    SW_CONSTRAINED_FULL,
    SW_DOC_PART,
    SW_DOC_ASSEMBLY,
)
from .solidworks_commands import (  # noqa: F401
    CommandContext,
    CommandError,
    UnsupportedCommand,
    UnknownCommand,
    ParameterStore,
    capabilities,
    list_commands,
    describe_command,
    execute_step,
    supported_command_ids,
    manifest_fingerprint,
    MANIFEST_VERSION,
    KERNEL as COMMANDS_KERNEL,
)
from .solidworks_mcp_server import (  # noqa: F401
    SolidWorksServer,
    SERVER_NAME,
    PROTOCOL_VERSION,
    _SKILL,
)
from .smoke_solidworks import (  # noqa: F401
    run,
    probe,
    main,
    SmokeFailure,
)
