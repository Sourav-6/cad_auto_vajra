# sldasm_macros_plan — automated completion check

Date: 2026-12-22
Branch: feat/solidworks
Workspace: C:\vajra\cad_auto_vajra

## What this run did

- Followed sldasm_macros_plan.md and ran the fake-COM verification steps it lists as
  "automated, no SW required".
- Ran `python -m unittest tests.test_sldasm_macros -v` — 23 tests, OK.
- Ran `python -m unittest discover -s tests` — 151 tests, OK.
- Added a smoke fixture at `macros/trusted.swp` so `--case macro-run --macro macros/trusted.swp`
  has a real path to check against.

## What is still blocked

Real-SW COM work cannot run in this session. SolidWorks COM is unavailable here
(`Invalid class string`) and no SolidWorks desktop process is reachable from here.

Because of that, these real-SW items stay open:

- `smoke_solidworks.py --probe` (needs a live SW 2026 desktop)
- `--case assembly-components`
- `--case assembly-mate`
- `--case macro-run` with a live SW session
- Real mate signature verification
- Any code change that claims live COM evidence under `output/`

## Current implementation status from the plan's point of view

Fake-COM coverage:
- Phase 1 (SLDASM insertion, inspection, `.sldasm` paths): implemented, test-covered
- Phase 2 (mates): implemented and fake-COM green, real-SW smoke pending
- Phase 3A/3B (macro run + replay artifact): implemented with guards, test-covered
- Phase 4 facade items: `.sldasm` aware paths and macro tool guard present in code;
  frontend assembly-naming audit still in scope only if a real SW-driven assembly path lands
- Phase 3C (VBA generation): deferred

Real-SW evidence:
- Not available this session because COM is unavailable.

## What I would do next if I could pick the tool

- Run `python scripts/solidworks/smoke_solidworks.py --probe`
- Then `--case assembly-components`, `--case assembly-mate`, and `--case macro-run --macro macros/trusted.swp`
  with `SOLIDWORKS_ALLOW_MACROS=1` on a machine with SolidWorks 2026 + pywin32
- Record proven COM signatures and evidence under `output/`
- Update `plan.md` M4 checkboxes and README with that evidence and the remaining gaps

## What I cannot do from here without user input or a live SW desktop

- Run or fake the real-SW smoke results
- Close the real-SW verification checklist items for assemblies/mates/macros
