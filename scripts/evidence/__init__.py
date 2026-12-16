"""
Drawing evidence extraction and model validation modules.

Re-export so ``import drawing_evidence`` and ``import model_validation``
still work when ``scripts/`` is on ``sys.path``.
"""

from .drawing_evidence import (  # noqa: F401
    extract_evidence,
    write_evidence_manifest,
    load_evidence,
    extract_references,
    extract_assembly_items,
    parse_dimensions,
    detect_units,
    detect_projection,
)
from .model_validation import (  # noqa: F401
    validate_model,
    validate_artifacts,
)
