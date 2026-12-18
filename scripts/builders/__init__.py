"""
CAD builders: live builder CLI.

Re-export so ``import live_builder`` still works when ``scripts/`` is on ``sys.path``.
"""

from .live_builder import (  # noqa: F401
    analyze_and_build,
    main as live_builder_main,
    find_candidate_drawings,
    get_solidcraft_args,
)
