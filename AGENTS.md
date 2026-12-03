# SolidFlow CAD Workspace Guidelines (Codex)

This repository automates 2D engineering drawings to 3D parametric B-Rep CAD models in SolidCraft.

## SolidCraft Modeling Rules
- Before issuing multi-feature `batch` commands, read `scripts/modeling_SKILL.md` and `scripts/modeling_reference.md` (or call SolidCraft `skill_reference` for `solidcraft-modeling`).
- Units in SolidCraft expressions default to `mm` and `deg`; Z is up.
- Always verify every build stage with `measure {}` (`closed: true`, expected bounding box, and volume) and confirm cuts/holes actually changed the volume.
- Save native designs (`.sc`) and STEP exports (`.step`) under `output/`.

## Blueprint Extraction Utilities
- `scripts/blueprint_analyzer.py`: `extract_drawing_data(file_path)` extracts PDF text, units, callout dimensions, target volume, and renders page images.
- `scripts/live_builder.py`: CLI runner (`python scripts/live_builder.py <drawing.pdf>`) that connects to SolidCraft Desktop (`127.0.0.1:27878`).
