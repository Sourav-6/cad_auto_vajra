# Plan — SolidWorks CAD backend for CAD Studio (Approach B)

Status: Planning / awaiting implementation approval
Created: 2026-12-08
Baseline commit: `381e4e2` (merge of `sfeatures` into `feat/api`)
Plan file: `plan.md` (repository root)

---

## 1. System goal

Add **SolidWorks as a second, selectable CAD kernel** for CAD Studio without changing or
regressing the existing SolidCraft path.

The agent engines (`Blueprint`, `Codex ACP`, `API`) stay as they are. A new **Kernel**
selector chooses which MCP server receives the agent's tool calls:

- `solidcraft` (existing, default) — `solidcraft-cli mcp` → SolidCraft kernel → `.sc` + `.step`
- `solidworks` (new) — `python scripts/solidworks_mcp_server.py --mcp` → COM → `SOLIDWORKS.exe`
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
  chamfer, parameters, measure, save/export.
- Verification with the existing `measure` contract (`volume_mm3`, `bodies[].closed`).
- A command registry that makes post-Phase-1 feature expansion additive (section 8).
- Status reporting, tests, docs, and a smoke runbook.

Out of scope (for v1):

- Rewriting the existing SolidCraft engine or the Blueprint synthesizer.
- Running SolidWorks headless / as a service (SolidWorks requires an interactive desktop).
- Full SolidWorks feature coverage (e.g. lofts, sweeps, sheet metal, surfacing) — unsupported
  commands must fail explicitly and surface as `review_required`.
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

---

## 4. Decisions

| # | Decision | Proposed default | State |
|---|---|---|---|
| D1 | Blueprint + SolidWorks support | Defer to M4; grey out the combination in the UI until then | Accepted |
| D2 | Native artifacts | Save `.sldprt` and also export `.step` | Open |
| D3 | Assemblies | M4, not v1 | Open |
| D4 | Target SolidWorks version | One primary version, detected and logged; other versions best-effort | Open (user will confirm) |
| D5 | Picking style | Coordinate picks via `SelectByRay` first; persistent IDs later | Open |
| D6 | Kernel default | `CAD_BACKEND=solidcraft` env default; per-session override from the UI | Accepted |
| D7 | Adapter transport | MCP stdio server (reuses `_MCPProcess` and both bridges) | Proposed |
| D8 | Units boundary | mm/deg in the system; m/rad only inside `solidworks_api.py` | Proposed |
| D9 | Capability manifest | Adapter version + SolidWorks version + command tiers recorded in `session.json`, checkpoint, and `/api/status` | Proposed |
| D10 | Post-Phase-1 expansion | Command registry + designer-intake priority; cheap/medium tiers in M3–M4, expensive tiers opt-in | Proposed |

Mark a decision as `Accepted` or `Rejected` when confirmed; do not implement against an
undecided item.

---

## 5. Deliverables (file map)

New:

- `scripts/solidworks_api.py` — COM layer: attach/launch, templates, sketch/feature calls,
  selection, measure, save/export, clean exit.
- `scripts/solidworks_commands.py` — pure translator from SolidCraft-style command dicts to
  ordered COM operations (no COM imports; unit-testable).
- `scripts/solidworks_mcp_server.py` — stdio MCP server: `initialize`,
  `notifications/initialized`, `tools/list`, `tools/call`, `ping`.
- `scripts/modeling_SKILL_SOLIDWORKS.md` — backend-specific agent skill document.
- `scripts/smoke_solidworks.py` — manual end-to-end smoke test on a machine with SolidWorks.
- `tests/test_solidworks_commands.py` — translator tests.
- `tests/test_solidworks_mcp.py` — MCP server tests against a fake COM model.
- `tests/test_solidworks_backend.py` — server kernel selection/session tests.

Modified:

- `frontend/server.py` — `get_backend_args()`, kernel parsing/validation, session/checkpoint
  persistence, status probe, artifact naming, skip SolidCraft-only measure fallback.
- `scripts/api_agent_bridge.py` — accept `backend`, backend-aware skill doc/logs/fallback.
- `scripts/codex_acp_bridge.py` — same backend plumbing.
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
metrics SSE events, and `validation.json` need no changes.

---

## 7. Phase-1 command subset

| Command | SolidWorks mapping |
|---|---|
| `solid.box` | plane select → `CreateCornerRectangle` → `FeatureExtrusion3` (`operation: cut` → `FeatureCut4`) |
| `solid.cylinder` | `CreateCircleByRadius` + extrude/cut |
| `sketch.create/line/circle/rectangle/finish` | `SketchManager.InsertSketch`, `CreateLine`, `CreateCircleByRadius`, `CreateCornerRectangle` |
| `solid.extrude` / `solid.revolve` | `FeatureExtrusion3` / `FeatureRevolve2` |
| `solid.hole` | Hole Wizard or circle sketch + `FeatureCut4` |
| `solid.fillet` / `solid.chamfer` | `FeatureFillet3` / `InsertFeatureChamfer` after `SelectByRay` |
| `parameters.add` / `parameters.change` | equation manager / `SetSystemValue3` |
| `measure` | mass property, part box, `GetBodies2`, body type |

Anything else → explicit `ERROR: command ... is not supported by the SolidWorks backend`.

The subset is deliberately small; section 8 defines how it grows after Phase 1 without
touching the MCP contract, the server, or the UI.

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
| Cheap | extrude cut/join variants, chamfer, shell, linear/circular pattern, mirror, parameters/equations, sketch relations | Low — same sketch/extrude/selection mechanics | Designer intake says it is frequent; fake-COM test + real-SW smoke |
| Medium | Hole Wizard, revolved cut, swept cut with a supplied path, configurations, materials/custom properties | Medium — feature data objects, selection marks | Sample part exists; measure delta verified |
| Expensive | loft, boundary, sheet metal, weldments, surfacing, 2D drawings, mates | High — new document types, version-specific APIs, weak automated verification | Explicit decision + a benchmark part that cannot be built without it |

Expansion order comes from the designer intake (frequency × value ÷ API effort), not from
API convenience. See section 9 (M3/M4) for when the waves land.

### 8.4 Definition of done for a new command

- [ ] Handler in `solidworks_commands.py` + registry entry with schema and `needs`.
- [ ] Unit conversion at the COM boundary (mm/deg in, m/rad out).
- [ ] Fake-COM test: expected call sequence and parameter values.
- [ ] `measure` delta assertion on a benchmark model (volume/bbox/body count change).
- [ ] Real-SolidWorks smoke run on the target version.
- [ ] `list_commands` / `describe_command` output included automatically.
- [ ] Skill-doc entry in `modeling_SKILL_SOLIDWORKS.md` (when to use, when not to).
- [ ] Unsupported-parameter path returns a specific error, not a silent default.
- [ ] Capability manifest version bumped if behavior changed.

### 8.5 Guardrails

- Never add a command that cannot be verified by `measure`, a topology check, or a
  feature-tree inspection.
- Prefer several verified cheap commands over one unverifiable expensive one.
- Keep expensive tiers opt-in per backend config, so a pilot does not silently depend on
  half-supported sheet metal or lofts.
- Every new command ships with a benchmark part; without one it is not "supported".
- Existing commands keep their names, params, and result shapes; breaking one requires a
  manifest version bump and a checkpoint-compatibility note.

---

## 9. Milestones and acceptance criteria

### M0 — Baseline and decisions

- [ ] Confirm D1–D6, D9, D10.
- [ ] Record baseline: `381e4e2`, 27 tests passing, API + SolidCraft E2E = box 24,000 mm3.
- [ ] Confirm target SolidWorks version and template paths on the build machine.
- [ ] Confirm `pywin32` installs and `Dispatch("SldWorks.Application")` works.
- [ ] Designer intake: top features by frequency/value, 5–10 benchmark parts + reference models.
- [ ] Store the benchmark set (drawings + expected volume/bbox) for M2–M4 acceptance.

Acceptance: decisions table filled in; a minimal COM attach script runs on the target machine.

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

- [ ] `solidworks_api.py`: STA worker, attach/launch, templates, unit conversion, selection,
  measure, save/export, exit; per-call timeouts.
- [ ] `solidworks_commands.py`: phase-1 subset translation.
- [ ] `solidworks_mcp_server.py`: protocol, tool schemas, dispatch, error convention.
- [ ] Bridges: backend-aware skill doc, logs, disable SolidCraft CLI measure fallback.
- [ ] Fake COM model + translator/MCP tests.

Acceptance: API + SolidWorks builds a 40 x 30 x 20 mm box:
`.sldprt` + `.step` exist, `measure` = 24,000 mm3, 1 closed body, SSE metrics/usage,
stop works, checkpoint resumes, checkpoint contains no key.

### M3 — Feature depth and Codex

- [ ] Arc/rounded rectangle sketches, cut/join extrude, revolve, holes, fillet, chamfer.
- [ ] Command registry + capability manifest implemented (section 8); `list_commands` generated.
- [ ] First expansion wave ordered by the designer intake (cheap tier).
- [ ] `inspect_design`, `body_topology`, `list_commands`, `describe_command`, `skill_reference`.
- [ ] `modeling_SKILL_SOLIDWORKS.md`.
- [ ] Codex ACP + SolidWorks path.
- [ ] Unsupported feature → `review_required` with a specific finding.

Acceptance: a bracket/plate drawing builds with labeled dimensions; volume compared to
expected within 2%; review-required path exercised.

### M4 — Assemblies and editing

- [ ] Assembly template, `AddComponent5`, mates, `.sldasm` save/export.
- [ ] `parameters.change` / `timeline.edit` rebuild without topology loss.
- [ ] `screenshot` / `compare_picture`.
- [ ] Blueprint + SolidWorks (only if D1 says yes), with explicit coverage list.

Acceptance: assembly body count and face contact validated; parameter change rebuilds
without losing features.

### M5 — Hardening and docs

- [ ] Version detection, crash/hang recovery, `ExitApp()` cleanup, log capture.
- [ ] README: kernel table, prerequisites, env vars, runbook, known limits.
- [ ] `scripts/smoke_solidworks.py` + full E2E demo recorded.
- [ ] Plan file closed out with results.

Acceptance: docs complete; smoke and E2E reproduce on a clean machine with SolidWorks.

---

## 10. Progress tracker

| Milestone | State | Last update | Evidence |
|---|---|---|---|
| M0 Baseline | In progress | 2026-12-09 | D1/D6 accepted; designer intake pending |
| M1 Kernel plumbing | Done | 2026-12-09 | `376cf64`; 45 tests pass; solidworks-without-adapter verified clear error |
| M2 Adapter core | Not started | — | — |
| M3 Feature depth / Codex | Not started | — | — |
| M4 Assemblies / editing | Not started | — | — |
| M5 Hardening / docs | Not started | — | — |

State values: `Not started`, `In progress`, `Blocked`, `Done`.
Evidence: commit hash, test output, E2E artifact path.

### Expansion tracker (after Phase 1)

| Tier | Planned commands | State | Evidence |
|---|---|---|---|
| Cheap | cut/join extrude variants, chamfer, shell, patterns, mirror, equations, sketch relations | Not started | — |
| Medium | Hole Wizard, revolved/swept cut, configurations, materials/custom properties | Not started | — |
| Expensive | loft, boundary, sheet metal, weldments, surfacing, drawings, mates | Not started | — |

Each command is only marked supported when its definition of done (section 8.4) is complete.

---

## 11. Test strategy

Unit (no SolidWorks):

- Translator: command order, unit conversion, operation join/cut, unsupported commands.
- MCP server: tool list, dispatch, `measure` contract, save/export, error convention.
- Fake COM object injected in place of `solidworks_api.SolidWorksApp`.
- Server: kernel args, session persistence, SSE query parsing, status shape.

Integration (machine with SolidWorks):

- `scripts/smoke_solidworks.py`: create box, measure, save, reopen.
- API engine + SolidWorks E2E with a local fake OpenAI endpoint (same pattern as the existing
  `tests/test_api_agent_bridge.py` E2E).
- Codex engine + SolidWorks E2E.
- Resume after stop; verify checkpoint does not contain secrets.

Regression:

- `python -m unittest discover -s tests` must stay green (currently 27 tests).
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

---

## 13. Working rules for implementation

1. Do not change SolidCraft behavior; all new behavior is behind `kernel=solidworks`.
2. Keep the MCP tool names and `measure` shape identical between kernels.
3. Every geometry step must be verified with `measure`; a cut that leaves volume unchanged
   has missed.
4. Convert units only at the COM boundary (mm/deg in, m/rad out).
5. Never store keys or secrets in checkpoints, sessions, or logs.
6. Update the progress tracker and append to the change log after each milestone.
7. Run `python -m unittest discover -s tests` and the relevant E2E before marking done.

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
