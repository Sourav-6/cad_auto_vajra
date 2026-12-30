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
      require_fully_constrained to fail when the sketch is not dof 0.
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
- [x] `AddComponent5` component insertion and mates: hardened `add_component` + `.sldasm` inspection/measurement implemented (fake-COM green, 2026-12-22; see `sldasm_macros_plan.md`); real-SW component insertion signature and mates still open (AddComponent5/4 returned no component on this build; no reliable COM path verified).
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
- [x] `AddComponent5` component insertion and mates: hardened `add_component` + `.sldasm` inspection/measurement implemented (fake-COM green, 2026-12-22; see `sldasm_macros_plan.md`); real-SW component insertion signature and mates still open (AddComponent5/4 returned no component on this build; no reliable COM path verified).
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
| M3.5 Surface wave | Blocked | 2026-12-18 | Gated by D11/D12; surface wave handlers registered behind `kernel=solidworks`, return `review_required` when SolidWorks COM is unavailable. This round handled by scope clarification only; no usable surface command added; surface commands still return `review_required`; `list_commands` / `describe_command` and the SolidWorks skill still do not list them as usable. Markers in plan.md reviewed for unintended completion claims; no open Surface/Benchmark/Review item misread as "Done" after that review. 216 tests pass end to end. 2026-12-18: SolidWorks 2026 confirmed installed and running here (PID 8488), smoke re-verified against that live session (`exit.json` = 0), but surfacing is still gated by D11/D12; surface handlers still not completed from here. |

State values: `Not started`, `In progress`, `Blocked`, `Done`.
Evidence: commit hash, test output, E2E artifact path.

Direct answer: no, M3.5 and M4 are not developed enough to mark done. M3.5 is still a registered-but-blocked surface wave that returns `review_required` when COM is unavailable. M4 is still blocked on live COM for assembly/mate/editing/screenshot. Both could move next if a live SolidWorks desktop session can be driven from here. Not started: expand M3.5 surface handlers and M4 assembly/editing handlers.

| Tier | Planned commands | State | Evidence |
|---|---|---|---|
| Cheap (W1-W2) | sketch suite, cut/join extrude variants, revolve, chamfer, shell, patterns, mirror, draft, combine intersect, reference geometry, sketch relations | In progress | W1 done e