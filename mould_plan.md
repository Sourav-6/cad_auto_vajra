# Plan — Mould (Tooling) Creation for the SolidWorks CAD backend

Branch: `feat/mould-creation` (from `feat/solidworks` at commit `dc96fc5`)
Created: 2026-12-19
Plan file: `mould_plan.md` (repository root)
Related: `plan.md` (SolidWorks backend M0–M5), `AGENTS.md` (workspace rules)

---

## 1. Goal

Enable CAD Studio to ask the SolidWorks kernel to produce a **mould/tooling set** from a
finished part: add draft, create a parting line + parting surfaces, build shut-off
surfaces, split the part into **core** and **cavity** bodies, and save/export the
resulting tooling solids (`.sldprt`/`.sldasm` + `.step`) with the same
`measure`/validation contract used everywhere else.

No change to SolidCraft behaviour. All new command ids are behind `kernel=solidworks`
and fail explicitly with `review_required` when a COM method or input is unavailable.
Nothing is approximated silently.

### Success definition

A part built in CAD Studio (or opened from `.sldprt`) can be turned into a verified
mould set through MCP tool calls:

1. `mould.draft` tapers the nominated faces by a chosen angle.
2. `mould.parting_line` derives an edge loop from a plane / pull direction.
3. `mould.parting_surface` creates the parting face(s) from that loop.
4. `mould.shutoff` closes openings (holes, through cuts) so the split is watertight.
5. `mould.split` (tooling split) produces separate **core** and **cavity** closed
   solid bodies.
6. `measure` shows >=2 closed solids with expected volume/bbox, surfaces (if any)
   reported separately (D11), and files are saved/exported under `output/`.

---

## 2. Current capability inventory (what we can reuse)

From `scripts/solidworks/`:

- `solid.draft` (W2b) — taper selected faces by angle; best-effort COM `InsertDraft`
  (needs real SW; otherwise `review_required`). This is the base for `mould.draft`.
- `surface.*` (M3.5) — `extrude`, `revolve`, `patch` (filled/planar), `offset`,
  `extend`, `trim`, `untrim`, `ruled`, `sweep`, `loft`, `cut`, `stitch`, `thicken`,
  `replace_face`, `flatten`. These are the building blocks for parting/shut-off
  surfaces and for turning surface sets into solids.
- `body_topology` — face/edge/cylinder data for picking parting edges and holes.
- `measure` — SolidCraft-shaped `{total, bodies[], surfaces[], closed}` with D11
  (surfaces never counted as closed solids).
- `parameters` + `timeline` hooks — `parameters.change`, rebuild, rollback.
- `assembly` (M4 partial) — `new_design {type:"assembly"}`, `assembly.add_component`,
  `AddComponent5`/`AddComponent4`, `.sldasm` export path. (Mates are still open.)
- `screenshot` — captures the current view (useful for visual tooling checks).
- Command registry with tiers/`needs`/`review_required`, capability manifest,
  fake-COM tests (no SW install needed here).

Gaps that block full tooling: parting-line/surface APIs are not probed; shut-off and
tooling-split APIs are not implemented; the M3.5 surface set has not yet been proven
to knit/thicken into a closed solid on this SW build (see `plan.md`); mates and
`compare_picture` remain open.

---

## 3. Decisions / constraints

| # | Decision | Proposed default | State |
|---|---|---|---|
| M1 | Mould support target | SolidWorks 2026 + `pywin32`, interactive desktop | Accepted (same as backend) |
| M2 | Mould artifacts | Separate closed solid bodies for core+cavity; optional assembly containing both; `.step` per body | Proposed |
| M3 | Parting-plane input | Explicit pull direction + offset plane (mm/deg at boundary) | Proposed |
| M4 | Draft handling | Reuse `solid.draft`; `mould.draft` is a thin alias that records mould context | Proposed |
| M5 | Feature coverage | Draft, parting line/surface, shut-off, tooling split first; ejection/cooling/runner later | Proposed |
| M6 | Verification | `measure` contract + body-count/closed checks; no geometry approximation | Accepted (workspace rule) |
| M7 | COM gaps | Every unsupported COM path returns `UnsupportedCommand` + `review_required`, never a rough box | Accepted |
| M8 | STEP repair/surfacing intent | Inherit D12 from `plan.md`: model from drawing/part, not STEP repair | Accepted |
| M9 | Freeform | Still unsupported; mould freeform needs explicit design review | Accepted |

---

## 4. Command contract additions

All ids are new; add each to `MANIFEST_VERSION` bump, registry, fake-COM tests, and
`list_commands`/`describe_command`.

| Command | Params | Needs | Tier | Result |
|---|---|---|---|---|
| `mould.draft` | `faces` ([[x,y,z]...]), `angle` (deg), `direction` (axis/plane ref), `name` | `solid` | cheap | Draft feature; delegates to `solid.draft` |
| `mould.parting_line` | `pull_direction` ([x,y,z]), `plane_offset` (mm) or `edges` ([[x,y,z]...]), `name` | `solid` | medium | Edge loop id + picked face refs; uses `body_topology`/`SelectByRay` |
| `mould.parting_surface` | `edges` or `loop`, `extend_mm`, `name` | `parting_line` | medium | Sheet body (D11 `surfaces[]`), planar/extruded from the loop |
| `mould.shutoff` | `faces` or `holes` (points), `name` | `solid` | medium | Fills through-holes with temporary faces so the split can close |
| `mould.split` | `parting_surface` (name), `keep_tooling` (bool), `core_name`, `cavity_name` | `parting_surface`, `shutoff` | medium | Two closed solid bodies (core+cavity) via surface cut/stitch/thicken/split path |
| `mould.save_set` | `core_path`, `cavity_path`, optional `assembly_path` | `mould.split` | cheap | Saves `.sldprt` per body and optional `.sldasm`; exports `.step` |

Notes:
- `mould.split` must not report success unless `measure` shows the expected closed
  solids; otherwise `review_required` with observed body/surface counts.
- If a SW build lacks the native Tooling Split COM API, implement the equivalent
  with existing `surface.cut` + `surface.stitch` + `surface.thicken` primitives and
  verify via `measure` (explicit fallback, documented in result).

---

## 5. Implementation phases

### M1 — Contract + fake-COM scaffolding (do here, no SW needed)
- [ ] Add the six `mould.*` command ids to the registry with schema/`needs`/tiers.
- [ ] Add `solidworks_api.py` methods with deterministic fake-COM call recording:
      `parting_line`, `parting_surface`, `shutoff`, `split`, `save_tooling_set`.
- [ ] Tests in `tests/test_solidworks_adapter.py`: unit conversion (mm/deg),
      command order, `review_required` when COM method missing/bad input, D11
      surface separation, body-count assertions on split.
- [ ] Bump `MANIFEST_VERSION`; update `list_commands`/`describe_command` output test.
- [ ] Run `python -m unittest discover -s tests` (green) and commit.

### M2 — Real COM probe (do on SW machine)
- [ ] Probe which Tooling APIs exist on SW 2026 (FeatureManager/ModelDoc2):
      parting line/surface, shut-off, tooling split, draft, knit/thicken/split body.
- [ ] Record exact method names/signatures that work (or confirm none exist).
- [ ] Capture a minimal reference model (a simple block with one through hole)
      and the expected core/cavity volumes.

### M3 — Implement real paths + smoke (do here for code, SW machine for verification)
- [ ] Implement native path if APIs exist; otherwise implement primitive-based
      fallback using existing `surface.*` commands.
- [ ] Add `scripts/solidworks/smoke_mould.py` (fake-safe locally, real on SW):
      1. build a 40×30×20 block with one through hole,
      2. draft 1–2 faces, derive parting line/surface, shut-off the hole, split,
      3. `measure` -> expected closed core+cavity, `save_set` writes `.sldprt`/`.step`.
- [ ] SW-machine verification: run smoke, record volumes/body counts/artifacts.

### M4 — Assembly + validation integration
- [ ] Optionally place core+cavity into an assembly (`assembly.add_component`) and
      save `.sldasm`.
- [ ] Add validation requirement: two closed bodies, no surface counted solid,
      parting faces match, expected volume split within tolerance.
- [ ] Document in README: mould command list, prerequisites, known limits.

### M5 — Hardening + docs
- [ ] Freeform/unsupported mould cases return `review_required`.
- [ ] Add capability-manifest entries and skill/reference docs when to use.
- [ ] Final tests + SW-machine evidence + close out this plan's tracker.

---

## 6. Verification contract

- Every geometry step followed by `measure {}`; compare volume/bbox/body count.
- `mould.split` pass criteria:
  - `len(bodies) >= 2`, all `closed: true`;
  - sum of core+cavity volumes ≈ original part volume (minus intended draft/shrink
    adjustments) within tolerance;
  - `surfaces[]` (if any) reported separately, never as closed solids (D11);
  - feature list contains draft/parting/shut-off/split features;
  - files written and reopened without COM error.
- Use `body_topology` to confirm the parting faces and hole locations used.
- Use `screenshot` (view iso/top/front) for visual confirmation; `compare_picture`
  only after its behaviour is defined (see `plan.md`).

---

## 7. SW machine runbook (for M2/M3 verification)

1. Prereqs: SolidWorks 2026 installed, interactive desktop, 64-bit Python + `pywin32`
   (`python -c "import win32com.client; print('ok')"`).
2. Probe: `python scripts/solidworks/smoke_solidworks.py --probe`.
3. Baseline: `python -m unittest discover -s tests` on the same commit.
4. Probe Tooling APIs in a scratch part and record exact COM signatures.
5. Run `python scripts/solidworks/smoke_mould.py --output-dir output/smoke_mould_manual`.
6. Capture `report.json`, `.sldprt`/`.step` artifacts, `measure` outputs, and any
   `review_required` failures. Update this plan's tracker rows with pass/fail and
   SW build/version before committing.

---

## 8. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Tooling COM API absent on this build | Primitive-based split fallback + explicit `review_required`; record probe evidence |
| Surface knit/thicken not producing closed solid (known M3.5 gap) | Verify on SW machine first; if blocked, mark `mould.split` blocked, do not fake success |
| Parting edge picking fragile | `body_topology` + `SelectByRay` first, coordinate fallback, explicit failure |
| Draft changes volume | Record pre/post draft measure; tolerance accounts for intended taper |
| Silent half-supported feature | Tiered commands, per-command definition of done, manifest fingerprint |
| SolidCraft regressions | New ids only behind `kernel=solidworks`; full test suite before merge |
| Assembly mates still open | Mould set can be saved as separate solids first; assembly/mates are optional M4 |

---

## 9. Progress tracker

| Phase | State | Evidence |
|---|---|---|
| M1 Contract + fake-COM | Not started | — |
| M2 Real COM probe | Not started | — |
| M3 Real paths + smoke | Not started | — |
| M4 Assembly + validation | Not started | — |
| M5 Hardening + docs | Not started | — |

State values: `Not started`, `In progress`, `Blocked`, `Done`.

---

## 10. Change log

- 2026-12-19 — Branch `feat/mould-creation` created from `feat/solidworks` (`dc96fc5`);
  plan drafted for draft → parting → shut-off → tooling split → save/export with
  `measure`-based verification and SW-machine runbook.
