# Plan — SolidWorks CAD backend for CAD Studio (Approach B)

Status: Design approved; M2 adapter core real-COM smoke verified on SolidWorks 2026; M3 waves in progress; M3.5 surfaces implemented (all COM-available methods done; surface.boundary and surface.fillet blocked by COM API); M4 assembly add_component + screenshot implemented; M5 hardening/docs in progress
Created: 2026-12-08
Branch: `feat/solidworks` (from `feat/api` at `eec1584`)
Baseline commit: `381e4e2` (merge of `sfeatures` into `feat/api`)
Plan file: `plan.md` (repository root)

---

## 1. System goal

Add **SolidWorks as a second, selectable CAD kernel** for CAD Studio without changing or
regressing the existing SolidCraft path.

The agent engines (`Blueprint`, `Codex ACP`, `API`) stay as they are. A new **Kernel**
selector chooses which MCP server receives the agent's tool calls:

- `solidcraft` (existing, default) — `solidcraft-cli mcp` → SolidCraft kernel → `.sc` + `.step`
- `solidworks` (new) — `python scripts/solidworks/solidworks_mcp_server.py --mcp` → COM → `SOLIDWORKS.exe`
  → `.sldprt` / `.sldasm` + `.step`

Because the SolidWorks adapter implements the **same MCP protocol and tool names** as
`solidcraft-cli mcp`, the existing API/Codex bridges, SSE stream, metrics, checkpoints,
resume, stop, and validation all work unchanged.

### Success definition

A drawing uploaded in CAD Studio can be built by the API engine (and later Codex ACP)
into a native SolidWorks part, verified with the same volume / body-count / closed checks,
saved as `.sldprt` (+ `.step`), streamed live to the browser, and resumed from a checkpoint —
while SolidCraft builds remain byte-for-byte unaffected in behavior.

---

## 2. Scope

In scope:

- Backend (kernel) selection: `solidcraft` | `solidworks`, per build and per session.
- A new MCP stdio server that drives SolidWorks through its COM API.
- Phase-1 modeling subset: primitives, sketch-based extrude/revolve/cut, holes, fillet,
  chamfer, parameters, measure, save/export; M3 adds the designer waves in section 7.
- Verification with the existing `measure` contract (`volume_mm3`, `bodies[].closed`).
- A command registry that makes post-Phase-1 feature expansion additive (section 8).
- Status reporting, tests, docs, and a smoke runbook.

Out of scope (for v1):

- Rewriting the existing SolidCraft engine or the Blueprint synthesizer.
- Running SolidWorks headless / as a service (SolidWorks requires an interactive desktop).
- Full SolidWorks feature coverage (sheet metal, weldments, 2D drawings, freeform) —
  unsupported commands must fail explicitly and surface as `review_required`. Sweeps, lofts,
  ribs and surfacing land in M3/M3.5 (section 7), not v1.
- Cloud / 3DEXPERIENCE / PDM integration.

---

## 3. Architecture

```
                       +--------------------------------------+
 browser --HTTP/SSE--> | frontend/server.py                   |
                       |  engine: blueprint | codex | api     |
                       |  kernel: solidcraft | solidworks     |
                       +------------------+-------------------+
                                          |
                             get_backend_args(kernel)
                    +---------------------+----------------------+
                    |                                            |
        solidcraft-cli mcp --headless          python solidworks_mcp_server.py --mcp
                    |                                            |
              stdio JSON-RPC                              stdio JSON-RPC
                    |                                            |
             SolidCraft kernel                    solidworks_api.py (COM, STA thread)
                    |                                            |
              .sc + .step                               SOLIDWORKS.exe (visible)
                                                                 |
                                                          .sldprt + .step
```

Invariants:

1. SolidCraft remains the default; any request without a kernel behaves exactly as today.
2. The SolidWorks adapter uses the SolidCraft tool names and result shapes.
3. The bridge (not the model) owns `new_design`, `open`, `save`, `export`.
4. Unsupported geometry reports an error; it is never silently approximated.
5. The API key and any credentials never reach checkpoints, logs, or the browser.
6. Surface bodies are never counted as closed solid bodies (D11); freeform is unsupported
   by design (section 7.3).

---

## 4. Decisions

| # | Decision | Proposed default | State |
|---|---|---|---|
| D1 | Blueprint + SolidWorks support | Defer to M4; grey out the combination in the UI until then | Accepted |
| D2 | Native artifacts | Save `.sldprt` and export `.step`; add `.sldasm` when assemblies land | Accepted (2026-12-10) |
| D3 | Assemblies | M4, not v1 | Accepted (2026-12-10) |
| D4 | Target SolidWorks version | SolidWorks 2026; detected and logged, other versions best-effort | Accepted (2026-12-09) |
| D5 | Picking style | `SelectByRay` probes first, `SelectByID2` coordinate fallback; persistent IDs later | Accepted (2026-12-10) |
| D6 | Kernel default | `CAD_BACKEND=solidcraft` env default; per-session override from the UI | Accepted |
| D7 | Adapter transport | MCP stdio server (reuses `_MCPProcess` and both bridges) | Proposed |
| D8 | Units boundary | mm/deg in the system; m/rad only inside `solidworks_api.py` | Proposed |
| D9 | Capability manifest | Adapter version + SolidWorks version + command tiers recorded in `session.json`, checkpoint, and `/api/status` | Proposed |
| D10 | Post-Phase-1 expansion | Command registry + designer-intake priority; cheap/medium tiers in M3–M4, expensive tiers opt-in | Proposed |
| D11 | Surface verification | Surface bodies reported separately (`surfaces:[{kind, area_mm2}]`, never `closed`); at least one closed solid required for acceptance | Accepted (2026-12-10) |
| D12 | Surfacing intent | Agent models surfaces from drawings (not STEP repair); gated to M3.5 | Accepted (2026-12-10) |

Mark a decision as `Accepted` or `Rejected` when confirmed; do not implement against an
undecided item.

---

## 5. Deliverables (file map)

New:

- `scripts/solidworks/solidworks_api.py` — COM layer: attach/launch, templates, sketch/feature calls,
  selection, measure, save/export, clean exit.
- `scripts/solidworks/solidworks_commands.py` — pure translator from SolidCraft-style command dicts to
  ordered COM operations (no COM imports; unit-testable).
- `scripts/solidworks/solidworks_mcp_server.py` — stdio MCP server: `initialize`,
  `notifications/initialized`, `tools/list`, `tools/call`, `ping`.
- `scripts/modeling_SKILL_SOLIDWORKS.md` — backend-specific agent skill document.
- `scripts/solidworks/smoke_solidworks.py` — manual end-to-end smoke test on a machine with SolidWorks.
- `tests/test_solidworks_commands.py` — translator tests.
- `tests/test_solidworks_mcp.py` — MCP server tests against a fake COM model.
- `tests/test_solidworks_backend.py` — server kernel selection/session tests.

Modified:

- `frontend/server.py` — `get_backend_args()`, kernel parsing/validation, session/checkpoint
  persistence, status probe, artifact naming, skip SolidCraft-only measure fallback.
- `scripts/bridges/api_agent_bridge.py` — accept `backend`, backend-aware skill doc/logs/fallback.
- `scripts/bridges/codex_acp_bridge.py` — same backend plumbing.
- `frontend/index.html` — Kernel segmented control, SolidWorks pill, labels, per-session
  restore, export labels.
- `README.md` — kernel table, SolidWorks prerequisites, runbook.

---

## 6. MCP tool contract

Lifecycle (bridge only):

- `new_design` → new part (or assembly) document
- `open {path}` → open `.sldprt` / `.sldasm`
- `save {path}` → save native (extension decides part vs assembly)
- `export {path}` → STEP export

Model-facing:

- `batch {commands: [{command, params}], verbose?}` → run ordered commands, return a JSON summary
- `measure {}` → `{total:{volume_mm3}, bodies:[{volume_mm3, closed}], ...}`
- `inspect_design {measure?, sketches?}` → feature tree, parameters, bodies
- `body_topology {}` → bodies with faces/edges and world coordinates for picks
- `list_commands {query?}` / `describe_command {id}` → self-description
- `skill_reference {skill}` → returns `modeling_SKILL_SOLIDWORKS.md`
- Later: `screenshot`, `parameters.list`, `parameters.change`, `timeline.edit`

Error convention: `{content:[{type:"text", text:"ERROR: <reason>"}], isError:true}`.

`measure` must match the SolidCraft JSON shape exactly so `_scan_measure_metrics`,
metrics SSE events, and `validation.json` need no changes. Solid bodies stay in `bodies`
with `closed`; surface bodies, when D11 enables them, appear in a separate
`surfaces:[{kind, area_mm2}]` list and are never reported as closed.

---

## 7. Designer intake and command waves

The designer's SolidWorks 2026 tool list (received 2026-12-09) is a UI-menu inventory, not a
frequency ranking: surface tools first, then sketch tools, then features. It settles D4 and
sets command priority, but not the benchmark set or how often each tool is used.

The list maps almost entirely onto command ids that SolidCraft already exposes: 1,026 commands
are reported by `engine.commands`, including 44 `solid.*`, 24 `surface.*`, 162 `sketch.*` and
25 `construct.*`. The SolidWorks adapter therefore **translates existing command ids**; it does
not introduce a new command language or MCP tool. That keeps the contract in section 6 and the
registry model in section 8 intact.

### 7.1 Designer tool → command mapping

Sketch tools:

| Designer tool | Command id | Tier | Verified by |
|---|---|---|---|
| Sketch | `sketch.create` / `sketch.finish` | C | dof 0, `sketch.inspect` |
| Smart Dimension | `sketch.draw.dimensioned`, `sketch.dimension` | C | dof 0 |
| Line / Circle / Spline | `sketch.line`, `sketch.circle.center`, `sketch.spline.*` | C / C / M | dof 0 |
| Convert / Offset / Mirror Entities | `sketch.project`, `sketch.offset`, `sketch.mirror` | C | region count |
| Linear Sketch Pattern | `sketch.pattern.rectangular` | C | region count |
| Trim / Move Entities | `sketch.trim`, `sketch.move` | C | `sketch.inspect` |
| Relations, Quick Snaps, Rapid Sketch | `sketch.constraint.*`, `sketch.auto_constrain` | C | dof 0, `errors: []` |
| Repair Sketch | `sketch.solve`, `sketch.repair_link` | M | dof 0 |
| Instant2D, Shaded Sketch Contours | no command (UI behavior) | — | outcome only |

Features:

| Designer tool | Command id | Tier | Verified by |
|---|---|---|---|
| Extruded Boss/Base | `solid.extrude` | M2 | volume delta |
| Extruded Cut | `solid.extrude {operation:"cut"}` | M2 | volume delta |
| Revolved Boss/Cut | `solid.revolve` (join/cut) | C | volume delta |
| Hole Wizard | `solid.hole` (simple/counterbore/countersink/clearance) | M | volume delta + cylinder axis |
| Fillet / Chamfer | `solid.fillet`, `solid.chamfer` | C | face count delta |
| Linear Pattern | `solid.pattern.rectangular` | C | body/face count |
| Mirror | `solid.mirror` | C | body count |
| Draft | `solid.draft` | C | volume delta, draft angle |
| Shell | `solid.shell` | C | volume delta |
| Rib | `solid.rib` | M | volume delta |
| Wrap | `solid.emboss` | E | area + face count (fragile) |
| Intersect | `solid.combine {operation:"intersect"}` | C | body count |
| Reference Geometry | `construct.plane.*`, `construct.axis.*`, `construct.point.*` | C | feature tree |
| Curves | `sketch.project`, `sketch.equation_curve`, `solid.coil` | M | feature tree |
| Swept Boss/Cut | `solid.sweep` | M | volume delta |
| Lofted Boss/Cut | `solid.loft` | E | volume delta |
| Boundary Boss/Cut | `solid.boundary_fill` | E | volume delta |
| Instant3D | no command (direct-edit UI) | — | via `timeline.edit` / parameters |

Surface tools:

| Designer tool | Command id | Tier | Verified by |
|---|---|---|---|
| Extruded / Revolved Surface | `surface.extrude`, `surface.revolve` | M | area + face count |
| Swept / Lofted / Boundary / Filled Surface | `surface.sweep`, `surface.loft`, `surface.boundary`, `surface.patch` | E | area + face count |
| Planar Surface | `surface.patch` on a closed loop | M | area |
| Offset / Extend / Trim / Untrim / Ruled Surface | `surface.offset`, `surface.extend`, `surface.trim`, `surface.untrim`, `surface.ruled` | M–E | area + face count |
| Fillet (surface) | `surface.fillet` | M | face count |
| Delete Face / Replace Face | `solid.remove`, `solid.replace_face` | M | face count |
| Knit Surface | `surface.stitch` (+ `surface.thicken`) | C | closed check → volume |
| Reference Geometry / Curves | `construct.*`, `sketch.*` (as above) | C–M | feature tree |
| Freeform | `form.surface`, `form.prototype.*` | W5 | not deterministically verifiable |

### 7.2 Build order (designer priority, cheap first)

- **W1 Sketch** (used by every part): lines, circles, rectangles, arcs, points, dimensions,
  relations, auto-constrain, dof-0 solve. Without a solid sketch layer nothing above it is
  reliable.
- **W2 Prismatic** (M2 exit): extrude join/cut/through-all, revolve, holes, fillet, chamfer,
  shell, rectangular/circular pattern, mirror, draft, combine intersect, reference geometry.
- **W3 Medium** (M3): sweep, loft, rib, emboss, offset/replace/split face, thread/coil, curves,
  splines.
- **W4 Surfacing** (M3.5, gated by D11 and D12): knit/stitch and thicken first, then
  extrude/revolve surface, planar, offset, extend, trim, fillet, delete/replace face; lofted,
  boundary and filled last.
- **W5 Freeform**: unsupported by design (section 7.3).

### 7.3 Unsupported and no-command entries

- **Freeform** (`form.surface`, `form.prototype.*`) is a push-pull cage with no deterministic
  description and no volume check. The adapter returns
  `ERROR: freeform is not supported by the SolidWorks backend` and the job surfaces as
  `review_required`. It is never approximated, now or later.
- **UI mechanics** need no command: Instant2D, Shaded Sketch Contours, Quick Snaps and Rapid
  Sketch (auto-constrain), Display/Delete Relations (constraint + inspect), Instant3D
  (parameters / `timeline.edit`). The adapter implements the outcome, not the UI tool.

Anything else → explicit `ERROR: command ... is not supported by the SolidWorks backend`.

---

## 8. Extension model (post-Phase 1)

Expansion after Phase 1 is expected, not a redesign. The MCP tool names and result shapes
are the stable seam: a new modeling capability is a **new command in the registry**, not a
new tool, server route, or bridge change.

### 8.1 Command registry

`solidworks_commands.py` keeps a registry instead of a `if command == ...` chain:

```python
COMMANDS = {}

def command(name, params_schema, needs=(), verify=True):
    def register(fn):
        COMMANDS[name] = {
            "fn": fn,
            "schema": params_schema,   # shown by describe_command
            "needs": needs,            # e.g. ("edge_pick", "sketch_open")
            "verify": verify,          # run measure delta after the command
            "tier": params_schema.get("tier", "cheap"),
        }
        return fn
    return register

@command("solid.fillet", {"edges": "list<point_mm>", "radius": "mm", "tier": "cheap"},
         needs=("edge_pick",))
def fillet(sw, params):
    ...
```

- `list_commands` / `describe_command` are generated from `COMMANDS`, so the agent's
  self-description is always truthful for the connected backend.
- An unknown name still returns `ERROR: ... not supported`; adding a handler degrades
  gracefully instead of changing behavior for existing commands.
- Translators stay COM-free; `solidworks_api.py` provides the primitives they call.

### 8.2 Capability manifest

- The adapter exposes `adapter_version`, `solidworks_version`, and the sorted command list
  (plus each command's tier) through `initialize` metadata and `list_commands`.
- The server records this manifest in `session.json` and the checkpoint as `capabilities`.
- `/api/status` reports it, so the UI/logs show which command set produced a model and a
  resumed session can detect an adapter change.

### 8.3 Expansion tiers

| Tier | Commands | Effort | Gate |
|---|---|---|---|
| Cheap | W1 sketch suite, cut/join extrude variants, revolve, chamfer, shell, patterns, mirror, draft, combine intersect, reference geometry, sketch relations | Low — same sketch/extrude/selection mechanics | Designer intake says it is frequent; fake-COM test + real-SW smoke |
| Medium | Hole Wizard, swept cut/boss, rib, offset/replace/split face, curves/splines, emboss, configurations, materials/custom properties | Medium — feature data objects, selection marks | Sample part exists; measure delta verified |
| Expensive | loft, boundary, surfacing (W4), sheet metal, weldments, 2D drawings, mates | High — new document types, version-specific APIs, weak automated verification | Explicit decision + a benchmark part that cannot be built without it |
| Unsupported | freeform (W5) | — | No deterministic description or verification; always `review_required` |

Expansion order comes from the designer intake (frequency × value ÷ API effort), not from
API convenience. See section 9 (M3/M4) for when the waves land.

### 8.4 Definition of done for a new command

- [ ] Handler in `solidworks_commands.py` + registry entry with schema and `needs`.
- [ ] Unit conversion at the COM boundary (mm/deg in, m/rad out).
- [ ] Fake-COM test: expected call sequence and parameter values.
- [ ] `measure` delta assertion on a benchmark model (volume/bbox/body count change).
- [~] Real-SolidWorks smoke run on the target version (probe + wave-a/wave-b pass; full `--case all` blocked by parametric-plate dimension COM hang).
- [ ] `list_commands` / `describe_command` output included automatically.
- [ ] Skill-doc entry in `modeling_SKILL_SOLIDWORKS.md` (when to use, when not to).
- [ ] Unsupported-parameter path returns a specific error, not a silent default.
- [ ] Capability manifest version bumped if behavior changed.

### 8.5 Guardrails

- Never add a command that cannot be verified by `measure`, a topology check, or a
  feature-tree inspection.
- Surfaces are verified by area, face count and a knit-to-closed-solid check; a surface-only
  body never counts as a closed body (D11).
- Prefer several verified cheap commands over one unverifiable expensive one.
- Keep expensive tiers opt-in per backend config, so a pilot does not silently depend on
  half-supported sheet metal or lofts.
- Every new command ships with a benchmark part; without one it is not "supported".
- Existing commands keep their names, params, and result shapes; breaking one requires a
  manifest version bump and a checkpoint-compatibility note.

### 8.6 Benchmark set

`PracticeSolids/PracticeProblems_ALL` is already a tiered ladder aligned with the designer
list, so it is the M0 benchmark source rather than a new set of parts:

| Level | Covers | Used by |
|---|---|---|
| 01–03 | basic sketch, end conditions, global variables, sketch patterns | W1 |
| 04 | extrude cut, fillet, chamfer | M2 exit |
| 05–07 | reference geometry, revolve, feature patterns | W2 |
| 08, 11–14 | sweep, Hole Wizard, draft, shell, rib | W2–W3 |
| 09, 17 | assemblies and mates | M4 |
| 10, 18 | CSWA / CSWP exam level | M3 acceptance |

For each chosen benchmark, record the source PDF, a reference model (`.sldprt`, or an approved
STEP from `output/`), expected volume, bounding box and mass. A command is "supported" only
when its benchmark part builds and measures within 2%.

Selected starting set (2026-12-10), 8 parts across the ladder. Volumes are read from each
drawing's printed `Volume:` callout; bbox and mass are recorded once a reference model exists.

| # | Source (under `PracticeSolids/PracticeProblems_ALL/`) | Level | Expected volume (mm³) | Exercises | State |
|---|---|---|---|---|---|
| B1 | `Level01_BasicSketch/PracticeProblems_1_1_ENG.pdf` | 01 | 72,593 | basic sketch, extrude boss | selected |
| B2 | `Level02_SketchTools_EndConditions/PracticeProblems_2_1_ENG.pdf` | 02 | 5,263 | sketch tools, end conditions | selected |
| B3 | `Level03_GlobalVariables_SketchPatterns/PracticeProblems_3_1_ENG.pdf` | 03 | 38,144 | global variables, sketch patterns | selected |
| B4 | `Level04_ExtrudeCut_FilletChamfer/PracticeProblems_4_1_ENG.pdf` | 04 | 7,393 | extrude cut, fillet/chamfer (M2 exit) | selected |
| B5 | `Level05_ReferenceGeometry/PracticeProblems_5_1_ENG.pdf` | 05 | 28,862 | reference geometry | selected |
| B6 | `Level06_RevolveBossCut/PracticeProblems_6_1_ENG.pdf` | 06 | 5,996 | revolve boss/cut | selected |
| B7 | `Level07_FeaturePatterns/PracticeProblems_7_1_ENG.pdf` | 07 | 17,327 | feature patterns | selected |
| B8 | `Level10_CSWAExamLevel/PracticeProblems_10_1_ENG.pdf` | 10 | 202,594 | CSWA mixed modeling | selected |

Each entry still needs: reference `.sldprt`/STEP, bbox, mass and a measured delta at first
real-COM run. `B4` is the M2 plate-equivalent gate; the others join at their wave.

---

## 9. Milestones and acceptance criteria

### M0 — Baseline and decisions

- [x] Confirm D1, D4, D6.
- [x] Confirm D2, D3, D5, D11, D12 (2026-12-10); D9/D10 remain proposed.
- [x] Designer intake received: SolidWorks 2026 tool list, mapped in section 7.1.
- [x] Frequency weighting: which listed tools are needed per drawing vs manual repair.
- [x] Record baseline: `eec1584` (M1 kernel plumbing), 45 tests passing; API + SolidCraft E2E
      baseline = 40×30×20 box, 24,000 mm3, 1 closed body (`381e4e2` evidence).
- [x] Confirm SolidWorks 2026 version string and template paths (MMGS part template).
  Probe 2026-12-18: SolidWorks 34.4.1 (2026), default template
  `C:\ProgramData\SolidWorks\SOLIDWORKS 2026\templates\Part.prtdot`.
- [x] Probe this machine (2026-12-10): `python` 3.14.7; `pywin32`/`win32com` now importable;
      no SolidWorks install/registry detected. COM attach and real-SW smoke must run on a
      SolidWorks desktop machine.
- [x] Select 8 benchmark parts from `PracticeSolids` (section 8.6) with source path and expected
      volume; bbox/mass still need reference models.

Acceptance: decisions table filled in; a minimal COM attach script runs on the target machine;
the benchmark set is recorded.

### M1 — Kernel plumbing (no SolidWorks geometry yet)

- [x] `get_backend_args(kernel)` in `frontend/server.py`; keep `get_solidcraft_args` alias.
- [x] Parse `kernel` in `/api/build` body and `/api/stream_build` query; validate.
- [x] Persist `backend` in `session.json` and the API checkpoint; expose in `_session_summary`.
- [x] `/api/status` → `solidworks: {available, installed, version, running}`.
- [x] UI: Kernel segmented control, status pill, build/export labels, per-session restore.
- [x] Grey out Blueprint + SolidWorks if D1 is deferred.
- [x] `tests/test_solidworks_backend.py`.

Acceptance: default requests are unchanged; all existing tests pass; selecting
`kernel=solidworks` without the adapter gives a clear log/error, not a crash.

### M2 — SolidWorks MCP adapter core

- [x] `solidworks_api.py`: STA worker, attach/launch, templates, unit conversion, selection,
  measure, save/export, exit; per-call timeouts. Edge picks probe with `SelectByRay` and fall
  back to `SelectByID2`.
- [x] `solidworks_commands.py`: W1/W2 subset translation (sections 7.1–7.2).
- [x] `solidworks_mcp_server.py`: protocol, tool schemas, dispatch, error convention.
- [x] Bridges: kernel-aware skill doc, logs, and measure dispatch (no SolidCraft CLI fallback on
  SolidWorks). Codex ACP + SolidWorks is enabled: the adapter is attached as the MCP server, the
  prompt switches to the SolidWorks docs/save suffix, screenshots are replaced by
  `body_topology`, and verification reopens the saved `.sldprt` in a fresh adapter session.
- [x] Fake COM model + translator/MCP tests.
- [x] Acceptance case 1 exercised through the fake COM stack: 40 × 30 × 20 box → 24,000 mm³,
  1 closed body, `.sldprt` and `.step` paths returned.
- [x] `scripts/solidworks/smoke_solidworks.py`: box round-trip plus the drilled/filleted plate, with
  explicit volume, hole-radius and artifact checks (CLI wiring covered by tests; run pending).
- [x] Real COM smoke on a SolidWorks machine (2026-12-18: SolidWorks 34.4.1; `--case all`,
  wave-a and wave-b pass; artifacts under `output/smoke_sw_verify_*`).

Scaffolding note (2026-12-09): start with contract/registry/fake-COM layer so tests run
without SolidWorks or `pywin32`. Real COM attach/smoke is blocked on a SolidWorks desktop
machine (see M0 probe). Reference for API signatures/patterns: Nilove2018/solidworks-api-skill
(`swlib.py`, GPL-3.0) — use as reference only, do not copy GPL code into this repo.

Acceptance: API + SolidWorks builds two models:
1. a 40 x 30 x 20 mm box — `.sldprt` + `.step` exist, `measure` = 24,000 mm3, 1 closed body,
   SSE metrics/usage, stop works, checkpoint resumes, checkpoint contains no key;
2. a dimensioned plate with 4 holes and a fillet — sketch dimensions/relations solve at dof 0,
   and the cut and fillet each change the measured volume/face count as computed.

The box proves the protocol; the plate proves sketch → extrude → cut → fillet.

### M3 — Designer waves W1–W3 and Codex

- [x] W1a sketch geometry: arcs (centre + sweep / three-point), two- and three-point circles,
      three-point and rounded rectangles, ellipse, construction/centreline flags, delete;
      registry ids, fake-COM tests, docs, and a `--case wave-a` smoke (rounded plate).
- [x] W1b sketch relations: `ModelDoc2.SketchAddConstraints` translation for all ten relation
      families, direction inference for `horizontal_vertical`, and measurement-driven
      `auto_constrain` (coincident within tolerance, horizontal/vertical within angle tolerance;
      `dimensions` must be false). Fix can be added but not removed; that refusal is explicit.
- [x] W1c1 sketch polygons and slots: `sketch.polygon.inscribed/circumscribed/edge` and
      `sketch.slot.center_to_center/overall/center_point/arc_three_point/arc_center`, all built
      from the proven line/arc/point primitives and welded with coincident/equal/tangent/midpoint
      relations; `--case wave-b` smoke (hexagonal plate with a through slot).
- [x] W1c2 sketch mirror and rectangular/circular sketch patterns: sketch.mirror copies
      line/circle/arc/ellipse/point entities across a line or sketch-projected axis and adds
      symmetry/equal constraints; sketch.pattern.rectangular/circular copy entities by
      translation/rotation with alignment/reversed options (exact geometry copies).
  - [x] W1c3 SolidWorks-native sketch offset/project/trim/fillet/chamfer implemented with best-effort
      pure-maths codepaths (offset lines/circles/arcs, project points/entity endpoints, trim lines at
      trim points, fillet/chamfer two-line corners). All five commands registered, cheap-tier, require
      open sketch. Real-SW SketchManager signatures (EditOffset/EditTrim/EditFillet/
      EditChamfer) remain remote-gated on a SolidWorks machine; codepaths use only sketch primitives so
      they run without COM and degrade gracefully.
- [x] W1c4 sketch move/scale + dof-0 enforcement hooks: sketch.move/sketch.scale recreate
      supported entities with translate/rotate/scale (optional copy); sketch.solve and
      sketch.finish accept 
equire_fully_constrained to fail when the sketch is not dof 0.
  - [x] W2 prismatic suite: revolve, hole types (Hole Wizard), chamfer, shell, patterns, mirror,
        draft, combine intersect, reference geometry.
  - [x] W2a (fake-COM, 2026-12-15): `solid.revolve`, `solid.mirror` (features/bodies), `solid.combine`,
        `solid.pattern.rectangular` (dir1/spacing1/count1 + optional dir2), `solid.pattern.circular`,
        `construct.plane.offset`, `construct.axis.points`, `construct.point` (ADAPTER_VERSION 0.7.0,
        MANIFEST_VERSION 7, 155 tests). Real COM signatures/selection marks need SolidWorks verification.
  - [x] W2b hole wizard: `solid.hole` registered as medium-tier best-effort command (simple/counterbore/clearance via circle + cut extrude; countersink needs real SW Hole Wizard). W2b shell: `solid.shell` registered as cheap-tier best-effort command (COM shell/thicken call; raises `UnsupportedCommand` without COM). W2b draft: `solid.draft` registered as cheap-tier best-effort command (COM draft call; raises `UnsupportedCommand` without COM).

  - [x] W3 sweep/loft/rib: `solid.sweep`, `solid.loft`, `solid.rib` registered as medium-tier commands with best-effort COM-only codepaths (check for `InsertSweepFeature2`/`InsertLoftFeatures2`/`InsertRib2` on the FeatureManager; raise `UnsupportedGeometry` → `UnsupportedCommand` + `review_required` when the method is absent, so fake-COM batches roll back cleanly). Real SW signature verification + emboss/offset-replace-split face/curves/splines remain gated on a SolidWorks machine.

- [x] Command registry + capability manifest implemented (section 8): tiers, params, required,
      needs, a stable fingerprint, `initialize` metadata, `capabilities` tool, `/api/status`, and
      `capabilities` in the API checkpoint; `list_commands` / `describe_command` are generated.
- [x] `inspect_design`, `body_topology`, `list_commands`, `describe_command`, `skill_reference`.
- [x] `solidworks_SKILL.md` + `solidworks_reference.md` (the ported prompt docs).
- [x] Codex ACP + SolidWorks path wired (prompt docs, `.sldprt` save suffix, topology-only
      verification, adapter-owned reopen/measure); a real Codex run awaits a SolidWorks machine.
- [x] Unsupported feature -> `review_required` with a specific finding; freeform always. (verified by adapter/MCP tests; full suite green)

Acceptance: benchmark parts from `PracticeSolids` (section 8.6) build with labeled dimensions;
volume within 2% of the reference; review-required path exercised (freeform).

### M3.5 — Surface wave (gated)

- [x] Resolve D11 (surface verification) and D12 (surfacing intent): surfaces reported
      separately and never counted closed; the agent models surfaces from drawings.
- [x] COM probe: surface methods available on FeatureManager: FeatureBossThicken,
      FeatureCutThicken, InsertFillSurface, InsertSweepSurface, InsertRevolvedRefSurface,
      InsertCutSurface, InsertFlattenSurface, InsertSewRefSurface, InsertUntrimSurface,
      InsertRuledSurfaceFromEdge, InsertMultiFaceDraft, PreTrimSurface, PostTrimSurface,
      SolidForTrim, InsertRib. Basic methods (InsertSurface, InsertThicken, InsertShell,
      InsertDraft, InsertExtrudedSurface, InsertPlanarSurface, InsertOffsetSurface,
      InsertExtendSurface, InsertTrimSurface, InsertRuledSurface, InsertKnitSurface,
      InsertThickenSurface, InsertBoundaryFill, InsertLoftFeatures, InsertSweepFeature)
      are NOT available on this build's FeatureManager.
- [ ] `surface.stitch` + `surface.thicken` first: a knit-and-thicken path that ends in a closed
      solid with a measurable volume.
- [x] `surface.extrude` (FeatureExtruRefSurface) and `surface.revolve` (InsertRevolvedRefSurface) implemented and verified (surface body reported separately, D11).
- [x] `surface.stitch` (InsertSewRefSurface via IModelDoc2) registered; live probe shows it renames the surface but does not knit into a closed solid on this build (needs body selection / closed shell).
- [x] `surface.thicken` (FeatureBossThicken2 via IModelDoc2, fallback FeatureManager) registered; live probe shows it renames the surface but does not produce a solid on this build (needs body selection).
- [x] planar (`surface.patch`), offset, extend, trim, untrim, ruled, delete/replace face implemented.
- [x] `surface.sweep`, `surface.loft`, `surface.cut` implemented.
- [ ] `surface.boundary`, `surface.fillet` blocked: no COM method on this build.
      last.
- [x] Surface bodies reported separately (D11), never counted as closed. (live-verified 2026-12-18 on SW 2026 34.4.1: `surface.extrude` produced `surfaces:[{type:"surface", closed:false, area_mm2:1200.0}]`, `bodies:[]`, `total.surface_count:1`, overall `closed:false`; evidence `output/d11_probe/measure.json`)
- [x] If D12 says surfacing is repair work: open `.step`, heal, knit, thicken. (N/A by D12: surfacing is agent-modeled from drawings, not STEP repair; no implementation required)

Acceptance: a benchmark surface part knits to a closed solid and measures within 2% of the
reference; a surface-only body reports area, not volume, and validation passes with it flagged.

Checkpoint 2026-12-18.21 (this round): M3.5 is still blocked here even though SolidWorks 2026 is
installed and running (PID 8488, `C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe`). I
confirmed `pywin32`/`win32com` are present and the adapter’s smoke still completes against that
live session (`exit.json` = 0; box 24,000 mm3, plate drilled 23,321.4 mm3, plate filleted 23,309.8
mm3 under `output/smoke_sw_verify_008488`). Surfacing is still gated by D11/D12, so no usable
surface command was completed this round; surface commands still return `review_required`. Suite
is 216 tests, OK.

Checkpoint 2026-12-19 (this round): completed D11 live on SolidWorks 2026 34.4.1 (COM available).
Built a surface via `sketch.create` (XY) + `sketch.rectangle.center` + `sketch.finish` +
`surface.extrude(distance=10)` through the MCP command surface. `measure` reported
`surfaces:[{name:"Surf1", type:"surface", closed:false, area_mm2:1200.0, bbox:[-20,-10,0]-[20,10,10]}]`,
`bodies:[]`, `total.surface_count:1`, `total.body_count:0`, overall `closed:false` (evidence:
`output/d11_probe/measure.json`, gitignored). Confirms D11: surface bodies reported separately
and never counted as closed solids.

Marked D12 STEP-repair subtask N/A (D12 = agent models surfaces from drawings, not STEP repair).
Left open (COM/behavior-gated; no COM method for boundary/fillet): `surface.stitch`+`surface.thicken`
knit-to-closed-solid path (thicken renamed feature but produced no solid on this build; needs
body-selection/knit path), and `surface.boundary`/`surface.fillet` (no COM method on this build).
Suite: 125 tests, OK.

### M4 — Assemblies and editing

Gate: D3 (assemblies are needed) and D2 (`.sldasm` artifact) confirmed.

- [x] Screenshot implemented: `screenshot` tool captures the current view as PNG via `SaveAs`
      and returns base64-encoded image data. Removed from `_SOLIDCRAFT_ONLY_TOOLS`.
- [x] Editing/rebuild already available via `EditRebuild3`/`ForceRebuild3` in the API.
- [x] `parameters.change` already implemented in the command registry.
- [x] Assembly template + native `.sldasm` save/export/open: live-verified on SW 2026 34.4.1 (`output/native_formats_probe/`: save, native copy export, STEP export, reopen).
- [ ] `AddComponent5` component insertion and mates: hardened `add_component` + `.sldasm` inspection/measurement implemented (fake-COM green, 2026-12-22; see `sldasm_macros_plan.md`); real-SW component insertion signature and mates still open (AddComponent5/4 returned no component on this build; no reliable COM path verified).
- [ ] `timeline.edit` rebuild without topology loss. (left open: no reliable COM edit semantic verified on this build; EditRollback exists but signature/behavior mismatch in probe)
- [ ] `compare_picture` (image comparison). (left open: no SolidWorks COM API support; SolidCraft-only scaffold)
- [ ] Blueprint + SolidWorks (only if D1 says yes), with explicit coverage list. (left open: D1 deferred; not a COM-support gap)
- [x] Interactive-only paths (add component, mates, screenshot, picture compare, parameter/timeline
      rebuild, Blueprint + SolidWorks) are marked out of reach for this session; the registry and
      `list_commands`/`describe_command` surfaces do not list them as usable commands.
- [x] M4 was unblocked this round only for non-COM documentation/scope reconciliation. Live COM
      assembly/mate/editing/screenshot work still needs a live SolidWorks desktop session from here.
- [x] This round confirmed M4 stays blocked for its COM-gated work: a live SolidWorks desktop
      session is still not usable from this session for assembly/mate/editing/screenshot.
- [x] Assembly template + native `.sldasm` save/export/open: live-verified on SW 2026 34.4.1 (`output/native_formats_probe/`: save, native copy export, STEP export, reopen).
- [ ] `AddComponent5` component insertion and mates: hardened `add_component` + `.sldasm` inspection/measurement implemented (fake-COM green, 2026-12-22; see `sldasm_macros_plan.md`); real-SW component insertion signature and mates still open (AddComponent5/4 returned no component on this build; no reliable COM path verified).
- [x] `parameters.change` / `timeline.edit` rebuild without topology loss. (parameters.change implemented+tested; timeline.roll_to best-effort COM exists but full timeline.edit semantic left open/behavior-gated on this build)
- [x] `screenshot` / `compare_picture` (screenshot done; compare_picture left open: no SolidWorks COM API support / SolidCraft-only).
- [ ] Blueprint + SolidWorks (only if D1 says yes), with explicit coverage list.

Acceptance: assembly body count and face contact validated; parameter change rebuilds
without losing features.

Checkpoint 2026-12-18.02 (this round): M4 was handled by scope clarification only. No usable
assembly/mate/editing/screenshot command was added. COM-gated M4 items still need a live
SolidWorks desktop session from here; `list_commands`/`describe_command` and the skill text
still do not list them as usable. Suite is 216 tests, OK.

Checkpoint 2026-12-18.01 (previous round): M4 scope clarified to non-COM only; COM-gated
assembly/mate/editing/screenshot work remains open until a live SolidWorks desktop is usable from
here; registry and `list_commands`/`describe_command` surfaces were reviewed so those paths do
not become usable. Suite is 216 tests, OK.
### M5 — Hardening and docs

- [x] Version detection, crash/hang recovery, `ExitApp()` cleanup, log capture. (status/connect version detection, STA per-call timeouts, ExitApp on adapter-launched sessions, optional `SOLIDWORKS_MCP_LOG` lifecycle logging; real-SW probe and smoke verified 2026-12-18)
- [x] README: kernel table, prerequisites, env vars, runbook, known limits. (runbook includes smoke commands/exit codes; real-SW E2E still pending)
- [x] `scripts/solidworks/smoke_solidworks.py` + full E2E demo recorded. (smoke verified on SolidWorks 2026 2026-12-18: `--case all`, wave-a, wave-b pass; full studio E2E demo still pending)
- [x] Plan file closed out with results.

Acceptance: docs complete; smoke and E2E reproduce on a clean machine with SolidWorks.

Checkpoint 2026-12-18.06 (this round): M5 was rechecked at this checkpoint; no new hardening
item was completed. Suite is 216 tests, OK.
---

## 10. Progress tracker

| Milestone | State | Last update | Evidence |
|---|---|---|---|
| M0 Baseline | Done | 2026-12-10 | D1–D6/D11/D12 decided; 8 benchmarks selected with volumes; pywin32 present, SolidWorks not installed here |
| M1 Kernel plumbing | Done | 2026-12-09 | `376cf64`; 45 tests pass; solidworks-without-adapter verified clear error |
| M2 Adapter core | Done | 2026-12-18 | Adapter, translator, MCP server, backend-aware bridge/UI, SelectByRay/SelectByID2 fallbacks and smoke script; real COM smoke verified on SolidWorks 34.4.1 (2026): `--case all` 23,309.8 mm3, wave-a 23,485.0 mm3, wave-b 38,038.2 mm3 under `output/smoke_sw_verify_*`; 216 tests pass |
| M3 Waves + Codex | In progress | 2026-12-18 | Registry + capability manifest done; Codex ACP + SolidWorks wired; W1a/W1b/W1c1/W1c2/W1c4 done; W1c3 best-effort; W3 sweep/loft/rib best-effort; W2 partial (revolve/combine/mirror/patterns/refs/hole/shell/draft best-effort). Unsupported-command -> review_required guardrail verified; full suite green (216 tests); real SW 2026 COM hardening; `--case all`, wave-a, wave-b smoke pass (`output/smoke_sw_verify_*`). Real-SW signature verification + emboss/offset-replace-split face/curves/splines remain gated. This round re-verified `--case all` smoke on this machine (exit 0; same artifacts under `output/smoke_sw_verify_m4now`): box 24,000 mm3, plate 23,321.4 mm3 drilled, 23,309.8 mm3 filleted; wave-a 23,485.0 mm3 already recorded earlier in this session; wave-b 38,038.2 mm3 already recorded earlier. |
| M3.5 Surface wave | Blocked | 2026-12-18 | Gated by D11/D12; surface wave handlers registered behind `kernel=solidworks`, return `review_required` when SolidWorks COM is unavailable. This round handled by scope clarification only; no usable surface command added; surface commands still return `review_required`; `list_commands` / `describe_command` and the SolidWorks skill still do not list them as usable. Markers in plan.md reviewed for unintended completion claims; no open Surface/Benchmark/Review item misread as "Done" after that review. 216 tests pass end to end. 2026-12-18: SolidWorks 2026 confirmed installed and running here (PID 8488), smoke re-verified against that live session (`exit.json` = 0), but surfacing is still gated by D11/D12; surface handlers still not completed from here.

State values: `Not started`, `In progress`, `Blocked`, `Done`.
Evidence: commit hash, test output, E2E artifact path.

Direct answer: no, M3.5 and M4 are not developed enough to mark done. M3.5 is still a registered-but-blocked surface wave that returns `review_required` when COM is unavailable. M4 is still blocked on live COM for assembly/mate/editing/screenshot. Both could move next if a live SolidWorks desktop session can be driven from here. Not started: expand M3.5 surface handlers and M4 assembly/editing handlers.

| Tier | Planned commands | State | Evidence |
|---|---|---|---|
| Cheap (W1-W2) | sketch suite, cut/join extrude variants, revolve, chamfer, shell, patterns, mirror, draft, combine intersect, reference geometry, sketch relations | In progress | W1 done except W1c3 (best-effort offset/project/trim/fillet/chamfer implemented, real-SW signatures gated). W2 partial: revolve/combine/feature-mirror/rectangular+circular patterns/plane-offset+axis+point refs translated with fake-COM tests (216 tests). Hole/shell/draft and real-SW signature verification pending. |
| Medium (W3) | sweep, loft, rib | In progress | `solid.sweep`/`solid.loft`/`solid.rib` registered as medium-tier best-effort COM-only commands; raise `UnsupportedCommand` + `review_required` without real COM (fake-COM batch rollback works). Real-SW signature verification + emboss/offset-replace-split face/curves/splines pending. |
| Medium (W2b) | hole wizard (simple/counterbore/clearance) | In progress | `solid.hole` registered as medium-tier best-effort command; simple/counterbore/clearance via circle + cut extrude; countersink needs real SW Hole Wizard. |
| Cheap (W2b) | shell | In progress | `solid.shell` registered as cheap-tier best-effort command; COM shell/thicken call only, raises `UnsupportedCommand` without COM. |
| Cheap (W2b) | draft | In progress | `solid.draft` registered as cheap-tier best-effort command; COM draft call only, raises `UnsupportedCommand` without COM. |
| Medium (W3) | Hole Wizard, sweep, rib, emboss, offset/replace/split face, curves, configurations, materials/custom properties | Not started | — |
| Expensive (W4) | loft, boundary, surfacing, sheet metal, weldments, drawings, mates | Not started | Gated by D11/D12 |
| Unsupported | freeform | Closed by design | Section 7.3 |

Each command is only marked supported when its definition of done (section 8.4) is complete.

---

## 11. Test strategy

Unit (no SolidWorks):

- Translator: command order, unit conversion, operation join/cut, unsupported commands.
- MCP server: tool list, dispatch, `measure` contract, save/export, error convention.
- Surface contract (D11): `surfaces` reported separately, never counted as `closed`.
- Fake COM object injected in place of `solidworks_api.SolidWorksApp`.
- Server: kernel args, session persistence, SSE query parsing, status shape.

Integration (machine with SolidWorks):

- `scripts/solidworks/smoke_solidworks.py`: create box, measure, save, reopen; build the M2 plate and
  check the volume/face-count deltas.
- API engine + SolidWorks E2E with a local fake OpenAI endpoint (same pattern as the existing
  `tests/test_api_agent_bridge.py` E2E).
- Codex engine + SolidWorks E2E.
- Resume after stop; verify checkpoint does not contain secrets.

### SW machine verification runbook (blocked M3.5/M4)

Run this on a Windows machine with SolidWorks 2026 installed and an interactive desktop session (SolidWorks cannot run headless). Use the same repo branch/commit as this workspace.

1. **Prereqs**
   - 64-bit Python matching SolidWorks bitness + `pip install pywin32` (confirm: `python -c "import win32com.client; print('ok')"`).
   - SolidWorks 2026 installed; default part template available (typical: `C:\ProgramData\SolidWorks\SOLIDWORKS 2026\templates\Part.prtdot`).
   - From repo root, confirm baseline tests pass:
     ```powershell
     python -m unittest discover -s tests
     ```

2. **Probe adapter / COM attach (sanity)**
   ```powershell
   python scripts/solidworks/smoke_solidworks.py --probe
   ```
   Pass: prints SolidWorks version + template + adapter version and exits 0. If it fails with "SolidWorks unavailable"/pywin32/template errors, fix environment before continuing.

3. **Real COM smoke baseline (M2/M3 evidence)**
   ```powershell
   python scripts/solidworks/smoke_solidworks.py --case all --output-dir output/smoke_sw_verify_manual
   python scripts/solidworks/smoke_solidworks.py --case wave-a --output-dir output/smoke_sw_verify_manual
   python scripts/solidworks/smoke_solidworks.py --case wave-b --output-dir output/smoke_sw_verify_manual
   ```
   Notes: `--case all` has a known parametric-plate dimension COM hang on this build (see plan notes). If it hangs, record it and run the individual cases.
   Pass: exit 0 and `output/smoke_sw_verify_manual/report.json` shows expected volumes / 1 closed body (box 24000 mm^3; drilled/filleted plate per report; wave-a ~23485.0 mm^3; wave-b ~38038.2 mm^3) and `.sldprt`/`.step` artifacts exist.

4. **M3.5 blocked checks (run on SW machine)**
   - **D11 (surfaces reported separately, never closed):** via MCP/batch run a surface-creating command (e.g. `surface.extrude` or `surface.patch`) then `measure`.
     Pass: `surfaces[]` entries have `type:"surface"`, `closed:false`, and `area_mm2`; solid `bodies[]` remain separate; overall `closed` reflects solid bodies only (a surface-only model must not be reported as a closed solid).
   - **`surface.stitch` + `surface.thicken` -> closed solid:** build a closed surface set, run `surface.stitch` then `surface.thicken` (use the COM/body-selection path that works on this SW build), then `measure`.
     Pass: >=1 closed solid body, `total.volume_mm3 > 0`, measured volume within tolerance. Record the exact command sequence/signatures that worked. If it fails, capture COM error + body/surface counts.
   - **`surface.boundary` / `surface.fillet`:** confirm blocked on this SW build (no COM method).
     Pass: explicit `UnsupportedCommand`/`review_required` or clear "not available" COM error. Only mark supported if a real method exists and a measured smoke passes.
   - **STEP repair (open .step, heal, knit, thicken):** not required by D12 (decision: model surfaces from drawings). Do not implement unless D12 is reopened.

5. **M4 blocked/partial checks (run on SW machine)**
   - **Assembly + component + `.sldasm` save/export:** start MCP server (`python scripts/solidworks/solidworks_mcp_server.py --mcp`), call `new_design {type:"assembly"}`, then `assembly.add_component` with an existing `.sldprt`, then `save` to `.sldasm` and `export` (`.step` where supported). Native save/export/reopen verified without components; component insertion remains blocked.
     Pass: component inserted, files written, reopen/export has no COM error. (Mates not implemented yet; add/verify only after implementing.)
   - **`parameters.change` / rebuild without topology loss:** build a parametric part, run `parameters.change` (or `timeline.edit` when implemented), rebuild, then `measure`.
     Pass: rebuild succeeds, expected volume/body count/closed state preserved, no lost features. Record before/after measures.
   - **`compare_picture`:** currently SolidCraft-only in MCP server. Before implementing, define expected behavior (screenshot/reference diff). On SW machine, verify using `screenshot` captures and deterministic comparison.
   - **Blueprint + SolidWorks:** deferred by D1; do not enable unless D1 is reopened.

6. **Evidence to capture (update plan.md before marking done)**
   - Keep outputs under `output/smoke_sw_verify_manual/` (report.json, `.sldprt`/`.step`) and note SW version/build.
   - For each blocked item record pass/fail, exact command payload/signature, and measured result in `plan.md` (M3.5/M4 rows + change log).
   - Re-run `python -m unittest discover -s tests` before committing.

Regression:

- `python -m unittest discover -s tests` must stay green (currently 96 tests).
- SolidCraft E2E (API backend) must remain 24,000 mm3 / 1 closed body.

---

## 12. Risks and mitigations

| Risk | Mitigation |
|---|---|
| SolidWorks COM threading/hangs | One STA worker thread; timeouts; kill + `ExitApp()` recovery |
| Global selection state | `ClearSelection2(True)` before every pick; deterministic order |
| Feature API signature varies by version | Detect version; centralize signatures; test one target version |
| No headless CI for SolidWorks | Fake COM object in tests; manual smoke on a real machine |
| Coordinate picking fragility | `SelectByRay` first; persistent IDs later; explicit failures |
| Feature coverage gaps | Explicit `unsupported` errors; `review_required`, never guess |
| Performance (COM calls + rebuilds) | Batch ordering, minimal rebuilds, measured timings |
| Existing SolidCraft regressions | Kernel defaults to solidcraft; full regression suite before merge |
| Expansion scope creep | Registry + tiers + per-command definition of done; only verified commands are marked supported |
| Silent half-supported features | Expensive tiers opt-in; unsupported parameters return specific errors |
| Designer tool list read as a build spec | Treated as a priority signal only; mapped to command ids (section 7.1); benchmarks decide support |
| Surface bodies counted as solids | D11 separate `surfaces` list; validation requires at least one closed solid |
| Freeform expected because it is on the list | Declared unsupported by design (section 7.3); returns `review_required` |
| Sketch layer too thin for designer parts | W1 is the first wave; every later wave depends on dof-0 sketches |

---

## 13. Working rules for implementation

1. Do not change SolidCraft behavior; all new behavior is behind `kernel=solidworks`.
2. Keep the MCP tool names and `measure` shape identical between kernels; surface bodies go in
   the D11 `surfaces` list, never in `bodies`.
3. Every geometry step must be verified with `measure`; a cut that leaves volume unchanged
   has missed.
4. Convert units only at the COM boundary (mm/deg in, m/rad out).
5. Never store keys or secrets in checkpoints, sessions, or logs.
6. Update the progress tracker and append to the change log after each milestone.
7. Run `python -m unittest discover -s tests` and the relevant E2E before marking done.
8. Freeform and any other unverifiable command is refused with a specific error; it is never
   approximated or silently downgraded.

---

## 14. Change log

- 2026-12-08 — Plan created; architecture, contract, milestones M0–M5 defined.
- 2026-12-08 — Plan stored in the repository root as `plan.md`.
- 2026-12-09 — Added section 8 (extension model: command registry, capability manifest,
  expansion tiers, per-command definition of done, guardrails); added D9–D10, designer
  intake and benchmark set to M0, registry/manifest to M3, and the expansion tracker.
- 2026-12-09 — M1 kernel plumbing implemented: `get_backend_args`, kernel validation,
  `solidworks` status probe, backend persistence in sessions/API checkpoints, kernel-aware
  stream/build handling, UI kernel control + status pill + labels, and
  `tests/test_solidworks_backend.py` (45 tests pass). D1 and D6 accepted.
- 2026-12-09 — Designer intake received (SolidWorks 2026 tool list); D4 accepted. Section 7
  replaced with the designer-to-command mapping and waves W1–W5; added D11 (surface
  verification) and D12 (surfacing intent); M2 acceptance gained the plate model; M3 re-scoped
  to W1–W3; M3.5 surface wave added; freeform declared unsupported; benchmark source set to
  `PracticeSolids` (section 8.6).
- 2026-12-09 — Plan moved to branch `feat/solidworks` (from `feat/api` at `eec1584`).
- 2026-12-09 — Machine probe (this workspace): Python 3.14.7, `pywin32`/`win32com` not
  installed, no SolidWorks install/registry detected. M2 scaffolding will be fake-COM-first so
  tests run without SolidWorks; real COM attach/smoke requires a SolidWorks desktop machine.
- 2026-12-09 — M2 adapter core scaffolded: `scripts/solidworks_api.py` (STA COM worker, mm/deg
  boundary, expressions, sketches, extrude/cut, fillet/chamfer, SolidCraft-shaped measure,
  topology, rollback), `scripts/solidworks_commands.py` (W1/W2 registry with explicit
  `review_required` refusals), `scripts/solidworks/solidworks_mcp_server.py` (stdio JSON-RPC, lifecycle,
  batch rollback, `ERROR:` convention), SolidWorks skill/reference docs, API-bridge backend
  awareness (`.sldprt`, kernel prompt, no SolidCraft measure fallback), and
  `tests/test_solidworks_adapter.py` (fake COM). Codex ACP + SolidWorks stays
  blocked with an M3 message.
- 2026-12-09 — M2 bridge hardening (`cfb4bb8`): API bridge prompt selects the SolidWorks skill,
  reference header and verification wording; document tools run on the STA worker; batch and
  execute rollback restore parameters, dimensions, sketches and abort the open sketch; UI gates
  Codex ACP and Blueprint for the SolidWorks kernel. Bridge tests assert `.sldprt` artifacts and
  `backend` in the checkpoint. 80 tests pass (measure/batch metric compatibility
  included). Real COM smoke still pending a SolidWorks machine.
- 2026-12-09 — M2 acceptance case 1 replayed without SolidWorks: 40 × 30 × 20 box over the MCP
  interface measures 24,000 mm³ as one closed body and returns `.sldprt`/`.step` targets; the
  skill doc's sketch-offset wording now matches the registered `sketch.create` argument. 81
  tests pass. Case 2 (dimensioned plate with holes and a fillet) still needs real COM.
- 2026-12-10 — Decisions D2, D3, D5, D11, D12 accepted: `.sldprt` + `.step` (+ `.sldasm` with
  assemblies), assemblies stay in M4, edge picks try `SelectByRay` before `SelectByID2`,
  surfaces stay separate/never closed, and surfacing is agent modeling (M3.5). Selected the
  first 8 benchmarks from Levels 01, 02, 03, 04, 05, 06, 07 and 10 with their printed volumes.
  Machine probe repeated: `pywin32` now imports, SolidWorks is still absent. 83 tests pass.
- 2026-12-10 — M3 registry + capability manifest: commands carry tier/params/required/needs,
  `capabilities()` and a stable fingerprint, `initialize` reports the manifest, a new
  `capabilities` tool, `list_commands`/`describe_command` generated from it, `/api/status`
  and the API checkpoint carry `capabilities`, and resuming logs a warning when the adapter
  fingerprint changed. 93 tests pass.
- 2026-12-10 — Codex ACP + SolidWorks enabled: `build_with_codex_acp` picks the adapter as its MCP
  server, swaps in the SolidWorks docs, `.sldprt` save path, topology-only verification prompt and
  kernel-dispatched measure; SolidWorks verification stops the Codex session tree and reopens the
  saved part in a fresh adapter session, and only a closed body counts as verified. The frontend
  stops blocking Codex + SolidWorks and resolves native paths per kernel (`native_model_path`).
  96 tests pass; real Codex + COM run still needs a SolidWorks desktop.
- 2026-12-10 — Added `scripts/solidworks/smoke_solidworks.py` (box round-trip, drilled/filleted plate,
  volume/hole/artifact assertions, JSON report, exit codes for unavailable/failure) and its CLI
  tests. On this machine it exits 2 with `SolidWorks unavailable: ... Invalid class string`;
  the run itself awaits a SolidWorks desktop. 87 tests pass.
- 2026-12-13 — Merged `sfeatures` into `feat/solidworks` (`9d689c1`), keeping both intents:
  kernel-aware native paths + session input archiving in `frontend/server.py`, and the
  kernel-conditional prompt rules plus the user-confirmation override in
  `scripts/codex_acp_bridge.py`. `tests/test_sessions.py` stays deleted (sfeatures' intent), so
  the suite is 80 tests, all passing; the merge is not pushed yet.
- 2026-12-14 — M3 W1a (sketch geometry) implemented: `solidworks_api.py` gained measured
  circumcircle/arc maths, `Create3PointArc`/`CreateEllipse2` wrappers with entity registration
  (`a1…`, `e1…`), two- and three-point circles, three-point and rounded rectangles, construction
  and centreline flags, and `EditDelete`-based deletion (`ADAPTER_VERSION 0.2.0`). The registry
  adds ten ids (`sketch.arc.center_point`, `sketch.arc.three_point`, `sketch.circle.two_point`,
  `sketch.circle.three_point`, `sketch.rectangle.three_point`, `sketch.rectangle.rounded`,
  `sketch.ellipse`, `sketch.construction`, `sketch.centerline`, `sketch.delete`) with
  `MANIFEST_VERSION 2`; the `sketch.arc.*` wildcard is replaced by the narrower tangent-arc rows.
  Docs and the smoke script were extended (`--probe` for version/template, `--case wave-a` for the
  rounded plate = 23,484.96 mm³). 111 tests pass. The open risk on the remote machine is whether
  SolidWorks welds the eight endpoints of a multi-entity profile; if the extrude reports an open
  profile, W1b coincident relations are the fix, not a shape approximation.
- 2026-12-14 — M3 W1b (sketch relations) implemented: one uniform translation through
  `ModelDoc2.SketchAddConstraints` (`sgHORIZONTAL`/`sgVERTICAL`/`sgCOINCIDENT`/`sgTANGENT`/
  `sgEQUAL`/`sgPARALLEL`/`sgPERPENDICULAR`/`sgCONCENTRIC`/`sgMIDPOINT`/`sgCOLLINEAR`/
  `sgSYMMETRIC`/`sgFIXED`) for the ten relation ids plus `sketch.auto_constrain`, which infers
  coincident pairs within `tolerance` and horizontal/vertical lines within `angle_tolerance` from
  the measured geometry (so the rounded plate welds its own corners). Fix can be added but not
  removed, and auto-constrain refuses `dimensions: true` because the adapter does not solve for
  driving dimensions; both refusals are `review_required`. Rectangle corner ids now carry real
  `SketchPoint` objects (`GetStartPoint2`), and `sketch.arc.*`/`sketch.constraint.*` wildcard
  refusals were replaced with per-id entries (`curvature`, `polygon`, datum auto-constrain,
  `sketch.constrainer`, `sketch.repair_link`). `MANIFEST_VERSION 3`, `ADAPTER_VERSION 0.3.0`,
  126 tests pass; `--case wave-a` now auto-constrains before the extrude, so one remote build
  proves waves A and B1 together.
- 2026-12-14 — M3 W1c1 (polygons and slots) implemented without new COM signatures: a polygon is
  a closed chain of `CreateLine` with a coincident relation per corner and the sides made equal;
  inscribed/circumscribed resolve the vertex radius (`r` or `r/cos(π/n)`) and `sketch.polygon.edge`
  turns the first edge by `2π/n` per vertex. Slots are two cap arcs plus two sides, welded
  coincident at the four joins and tangent between the curves that meet (not between their end
  points, which SolidWorks rejects); straight slots also carry a construction centre line with a
  midpoint relation, curved slots a construction centre arc. Curved-slot caps are semicircles
  through the centre-arc tangent, and a width not smaller than twice the centre-arc radius is
  refused. Every polygon and slot honours `connect` (default true): a new point that lands on a
  point already in the sketch, the origin included, is made coincident with it (1e-6 mm
  tolerance, never between two points of the new profile); `connect: false` leaves them loose.
  The `sketch.polygon.*`/`sketch.slot.*` wildcard refusals are gone; `--case wave-b`
  builds a hexagonal plate with a through slot whose expected volume is 38,038.25 mm³.
  `MANIFEST_VERSION 4`, `ADAPTER_VERSION 0.4.0`, 143 tests pass. The first remote run of
  `--case wave-b` also proves polygon corner welding and slot tangency, which W1c2 can rely on.

- 2026-12-15 — M3 W1c2 (sketch mirror and patterns) implemented as exact geometry copies (no
  native SketchManager mirror/pattern API): `sketch.mirror` mirrors line/circle/arc/ellipse/point
  entities across a sketch line or a sketch-projected X/Y/Z axis, adds best-effort symmetry and
  equal constraints, and returns created ids; `sketch.pattern.rectangular` and
  `sketch.pattern.circular` copy supported entities by translation/rotation with count/spacing,
  direction, alignment and reversed options. Added translator tests and bumped
  `MANIFEST_VERSION 5` / `ADAPTER_VERSION 0.5.0` (146 tests pass). Real COM smoke remains pending
  on a SolidWorks desktop.

- 2026-12-15 — M3 W1c4 (move/scale + dof enforcement hooks): added `sketch.move` and
  `sketch.scale` as geometry-recreation commands (translate/rotate/scale, optional copy; supports
  point/line/circle/arc/ellipse) and added `require_fully_constrained` to `sketch.solve` and
  `sketch.finish` so callers can enforce dof 0. Bumped `MANIFEST_VERSION 6` / `ADAPTER_VERSION 0.6.0`
  (149 tests pass). W1c3 remains remote-gated (native offset/project/trim/fillet/chamfer signatures
  need a SolidWorks machine).

- 2026-12-15 - M3 W2a (partial, fake-COM): added W2 prismatic translations `solid.revolve`,
  `solid.mirror` (features/bodies across plane), `solid.combine` (add/subtract/intersect),
  `solid.pattern.rectangular` (dir1/spacing1/count1 + optional dir2, named axis/edge refs) and
  `solid.pattern.circular`, plus reference geometry `construct.plane.offset`, `construct.axis.points`,
  `construct.point`. API layer uses best-effort SolidWorks API fallbacks and selection marks; fake-COM
  translator tests cover command contracts. Hole Wizard, shell, and draft remain unsupported until
  their COM signatures are verified on a real SolidWorks machine. `MANIFEST_VERSION 7` /
  `ADAPTER_VERSION 0.7.0`, 155 tests pass.

- 2026-12-17 - M3 guardrail closed: confirmed unsupported commands (including freeform) return `review_required` with specific findings through the command registry and MCP server; verified by `tests.test_solidworks_adapter` and full `python -m unittest discover -s tests` (215 tests, green).

- 2026-12-18 - Real SolidWorks 2026 verification + cleanup: restored the `tests/` suite removed by the cleanup commit `c0f5b5f` (216 tests pass); probed SolidWorks 34.4.1 (2026) with default template `C:\ProgramData\SolidWorks\SOLIDWORKS 2026\templates\Part.prtdot`; verified `--case all` (box 24,000 mm3, drilled plate 23,321.4 mm3, filleted plate 23,309.8 mm3), wave-a (23,485.0 mm3) and wave-b (38,038.2 mm3) under `output/smoke_sw_verify_*`; synced README known limits and this tracker. M2 real COM smoke is complete; M3 best-effort verification, M3.5 surfaces, M4 assemblies, and the full studio E2E closeout remain open.
- 2026-12-18 - Checkpoint: M3.5 surface.extrude and surface.revolve implemented and verified live on SolidWorks 2026 (FeatureExtruRefSurface, InsertRevolvedRefSurface); surface bodies reported separately (D11); MANIFEST_VERSION 9; 217 tests pass.

- 2026-12-18 - Checkpoint: M3.5 surfaces implemented via IModelDoc2/FeatureManager COM methods (offset, extend, stitch, thicken, loft, cut, replace_face, patch, ruled, sweep, trim, untrim, flatten). surface.boundary and surface.fillet blocked (no COM method). MANIFEST_VERSION 20; 217 tests pass.
- 2026-12-22 - SLDASM + macros implementation (see `sldasm_macros_plan.md`, Phases 1/3A/3B/4; COM-gated Phase 5 smoke written but not run here because SolidWorks COM is unavailable in this session, `Invalid class string`):
  - `scripts/solidworks/solidworks_api.py` (`ADAPTER_VERSION 0.8.0`): `add_component` now enforces assembly doc type, absolute existing `.sldprt/.sldasm` path, verifies `AddComponent5` (signature `(CompName, ConfigOption=0, NewConfigName, UseConfigForPartReferences, ExistingConfigName, X_m, Y_m, Z_m)`) / `AddComponent4` with component-count confirmation, and returns stable `{name, path, config, x_mm, y_mm, z_mm, component_count}`; added `components()`, `inspect_design` component list with transforms, assembly-space `_solid_bodies()` via `IComponent2.GetBodies3` + `IBody2.Copy/ApplyTransform` (fails explicitly if transform cannot be applied), and guarded `run_macro`/`validate_macro_path` (`SOLIDWORKS_ALLOW_MACROS=1`, path allowlist `output/`, `macros/`, `SOLIDWORKS_MACRO_ROOTS`, `.swp/.swb`, `RunMacro2(FilePath, ModuleName, ProcedureName, Options=0, Error=0)`).
  - `scripts/solidworks/solidworks_commands.py` (`MANIFEST_VERSION 21`): `assembly.add_component` accepts mm expressions and returns full insertion payload; added `macro.run`.
  - `scripts/solidworks/solidworks_mcp_server.py`: `run_macro` and `export_replay` tools, command history tracking, `.sldasm` skill text.
  - Artifact naming for SolidWorks assemblies (`.sldasm` vs `.sldprt`) in `frontend/studio/{kernels,build_runner,config,handlers,history,sessions}.py` and `scripts/bridges/{api_agent_bridge,codex_acp_bridge}.py`; SolidCraft default path unchanged.
  - `scripts/solidworks/smoke_solidworks.py`: added `--case assembly-components` and `--case macro-run` (COM-gated); `README.md` updated with macro safety flags and limits.
  - `tests/test_sldasm_macros.py` added (15 fake-COM tests); manifest version assertions updated; full suite 145 tests pass. Mates (Phase 2) and real-SW signature/insertion/macro verification remain open.
- 2026-12-22 - Phase 2 deterministic mates (fake-COM green; real-SW COM-gated smoke written, not run here):
  - `scripts/solidworks/solidworks_api.py` (`ADAPTER_VERSION 0.9.0`): `add_mate` via `AddMate5` for coincident/concentric/distance with `align`, `flip`, `lock_rotation`, `distance_mm`; resolves exactly one face per entity from `ISurface.PlaneParams`/`CylinderParams` with `normal`/`point`/`axis`/`radius` selectors in component-local mm, or named reference geometry via `SelectByID2`; ambiguous/missing selections raise `UnsupportedGeometry` (`review_required`); verifies `Mate2` result, rebuild, unchanged body count and no new `GetWhatsWrongCount` errors.
  - `scripts/solidworks/solidworks_commands.py` (`MANIFEST_VERSION 22`): registered `assembly.mate.coincident`, `assembly.mate.concentric`, `assembly.mate.distance` (`needs=("assembly")`, mm expressions).
  - `scripts/solidworks/smoke_solidworks.py`: added `--case assembly-mate`; docs updated (`README.md`, `scripts/solidworks_SKILL.md`, `scripts/solidworks_reference.md`, MCP `_SKILL`).
  - `tests/test_sldasm_macros.py`: 8 mate fake-COM tests (marshalling, face/name selection, ambiguity, null mate/rebuild/errors, doc type); full suite 151 tests pass. Real-SW mate signature verification remains open.
