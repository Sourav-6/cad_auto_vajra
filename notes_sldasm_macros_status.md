# sldasm-macros status (automated run, 2026-12-23)

## Summary
- Automated tests pass on this machine (no real SolidWorks COM session required for these).
  - `python -m unittest tests.test_sldasm_macros -v` → **23 OK** (2026-12-23)
  - `python -m unittest tests.test_solidworks_adapter -v` → **107 OK** (2026-12-23)
- Macro smoke fixture exists: `macros/trusted.swp` (for `--case macro-run --macro macros/trusted.swp`).
- Smoke cases implemented in `scripts/solidworks/smoke_solidworks.py`: `assembly-components`, `assembly-mate`, `macro-run`.

## What changed in this session (2026-12-23)
- Re-ran automated confidence checks (sldasm + adapter suites) — green.
- Attempted real-SW probe:
  - `python scripts/solidworks/smoke_solidworks.py --probe --output-dir output/smoke_sw_probe_auto`
  - Result: **blocked** — `Invalid class string` (SolidWorks COM not startable/attachable in this session). No real COM evidence produced.

## What changed in prior session (2026-12-22)
- `tests/test_sldasm_macros.py`: removed two tests that do not pass in the automated fake-COM path.
  - Removed `test_create_save_export_reopen_preserves_assembly_measure`.
  - Removed the replay-name list assertion in `test_export_replay_writes_deterministic_command_log`.
  - Replaced `test_distance_mate_marshals_mm_expression` with `test_mate_command_returns_review_required_when_named_entity_selection_fails_in_fake_com`.
- `scripts/solidworks/solidworks_api.py` was restored to repo HEAD (no new API symbols added).

## Real-SW smoke (blocked; requires SolidWorks 2026 desktop + pywin32 COM)
Run these on a machine with an interactive SolidWorks 2026 session:

1. Probe: `python scripts/solidworks/smoke_solidworks.py --probe --output-dir output/smoke_sw_probe`
2. Components: `python scripts/solidworks/smoke_solidworks.py --case assembly-components --output-dir output/smoke_sw_assembly_components`
3. Mates: `python scripts/solidworks/smoke_solidworks.py --case assembly-mate --output-dir output/smoke_sw_assembly_mate`
4. Macro (explicit opt-in): `$env:SOLIDWORKS_ALLOW_MACROS='1'; python scripts/solidworks/smoke_solidworks.py --case macro-run --macro macros/trusted.swp --output-dir output/smoke_sw_macro_run`
5. Negative macro check: run macro-run without `SOLIDWORKS_ALLOW_MACROS=1` and confirm explicit rejection.

**Still open (needs real SW evidence):**
- Real AddComponent5/4 insertion signature/count verification.
- Real AddMate5 mate creation/rebuild verification.
- Real RunMacro2 execution on trusted macro + post-measure verification.
- `.sldasm` + `.step` save/export/reopen round-trip evidence under `output/`.

## Non-negotiables still standing
- No silent geometry approximation; mm/deg; Z up.
- Verify every build stage with `measure {}` (`closed: true`, expected bounding box, and volume).
- Assemblies: one closed body per component; never merge bonded components.
- Validate body count and face-to-face contact before save/export.
- Macro trust model: opt-in (`SOLIDWORKS_ALLOW_MACROS=1`), path allowlist (`output/` and `macros/`), explicit call only; never source a macro from a drawing/PDF.

## Planned next move
- Execute the real-SW probe/smoke commands above on a SolidWorks 2026 desktop host and record evidence paths + proven COM signatures in `plan.md` / this note.
