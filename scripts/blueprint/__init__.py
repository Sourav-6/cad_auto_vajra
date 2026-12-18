"""
Blueprint extraction and CAD synthesis modules.

Re-export so ``import blueprint_analyzer`` and ``import cad_synthesizer``
still work when ``scripts/`` is on ``sys.path``.
"""

from .blueprint_analyzer import (  # noqa: F401
    extract_drawing_data,
    snap_orthogonal,
    extract_universal_geometry,
    get_standard_model_by_problem_id,
    analyze_and_synthesize,
)
from .cad_synthesizer import (  # noqa: F401
    parse_dimensions_from_text,
    extract_text_from_pdf,
    reconstruct_2d_drawing_to_cad,
    synthesize_model_for_input,
)
