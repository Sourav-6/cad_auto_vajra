# Plan: SolidWorks SLDASM (Assemblies) + Macros

**Workspace:** `C:\vajra\cad_auto_vajra` (branch context: `feat/solidworks`, SolidCraft default kernel must remain unaffected)  
**Date:** 2026-12-22 (automated checks re-run 2026-12-23)  
**Status:** Phases 1 / 2 / 3A / 3B / 4 implemented (fake-COM green). Automated (no SW): `tests.test_sldasm_macros` 23 OK, `tests.test_solidworks_adapter` 107 OK, full `tests` discover 151 OK (2026-12-23). Macro guard smoke (`--case macro-run`, no SW/opt-in) passes (`output/smoke_sw_macro_guard_auto/`). Real-SW COM-gated smoke/evidence still open (probe blocked: `Invalid class string`); 3C VBA generation deferred.

## 1. Grounded current state

### SLDASM / assemblies (partially implemented)
- `scripts/solidworks/solidworks_api.py`
  - `new_assembly()` creates an assembly document (`SW_DOC_ASSEMBLY`, template from env/default/user pref/common paths).
  - `open_document()` infers `.sldprt` vs `.sldasm` by suffix.
  - `save()` / `export()` accept native `.sldprt`/`.sldasm` and STEP `.step/.stp`.
  - `add_component(path, config, x,y,z)` tries `AddComponent5` then `AddComponent4`; positions in mm (converted to m).
- `scripts/solidworks/solidworks_commands.py`
  - `assembly.add_component` registered (`tier=medium`, `needs=("assembly")`, params: path/config/x/y/z).
- `scripts/solidworks/solidworks_mcp_server.py`
  - `new_design` supports `type: part|assembly`; tool descriptions mention `.sldasm`.
- `scripts/evidence/model_validation.py`
  - Expects assembly body count from evidence/components when known.
  - Coarse assembly face-contact check via bounding-box overlap/touch (`_assembly_contact_check`).
- `frontend/studio/kernels.py`
  - `native_model_path()` returns `.sldprt` for SolidWorks kernel (part-oriented); assembly artifact naming needs confirmation.
- `plan.md` (M4): assembly template + native `.sldasm` save/export/open live-verified on SW 2026 34.4.1; **component insertion/mates left open** (`AddComponent5/4` returned no component in that session); assembly/mate/editing/screenshot need a live desktop session.

### Macros (not implemented)
- No `.swp/.swb`/VBA handling, no macro-run command/tool, no macro export/generation in `scripts/` or `frontend/`.
- `plan.md` explicitly notes interactive-only paths (macro-like workflows) remain open / not in scope yet.

## 2. Goals / definition of done

### SLDASM (v1)
An agent can, on a SolidWorks 2026 desktop session:
1. Create/open an assembly (`.sldasm`).
2. Insert existing part components at deterministic positions.
3. `measure {}` and confirm: expected body count, bodies closed/positive volume, bboxes sane.
4. Validate assembly contact (face-to-face/bbox contact per existing validator) before save/export.
5. Save native `.sldasm` and export `.step` under `output/`.
6. Reopen/exported artifact has no COM error.

### Mates (v1.1, only if required by evidence)
- Deterministic mates (coincident/concentric/distance first) with stable selection references, verified post-rebuild; no guessed picks.

### Macros (v1)
- A safe, explicit mechanism to run a **trusted, local** SolidWorks macro (`.swp`) and/or export a deterministic replay artifact for the build. No macro execution sourced from drawing/PDF text. No silent failure.

## 3. Non-negotiable constraints (AGENTS/plan)
- No silent geometry approximation; unsupported/ambiguous -> explicit error, mark `review_required` where appropriate.
- Units mm/deg, Z up. Convert to m/rad only at COM boundary.
- Verify every build stage with `measure {}` (closed, bbox, volume); a cut/join that doesn't change volume as expected is a failure.
- Assemblies: **one closed body per component; never merge bonded components into a parent body**.
- Validate body count and face-to-face contact before save/export.
- Do not regress SolidCraft path or existing SolidWorks part smoke cases (box, wave-a, wave-b).

## 4. Scope decisions (confirm before implementation)

| Decision | Recommended default | Notes |
|---|---|---|
| Macro meaning | **A + B**: (A) run trusted local `.swp` macro; (B) export deterministic command script artifact. Defer (C) VBA generation. | C is brittle across SW versions/templates. |
| Assembly v1 | **Positioned insert + validation first**; mates second. | Positioned inserts are deterministic and align with current contact validator; mates need stable face/edge selection. |
| Macro trust model | Opt-in, path-allowlisted, explicit tool call only. | Macros execute code; never auto-run from document content. |
| COM-gated acceptance | Requires SW 2026 + pywin32 desktop. | Fake-COM tests cover logic in CI/headless. |

## 5. Phased implementation plan

### Phase 0 — Baseline & scope lock (no behavior change)
- Confirm scope choices above (macro A/B/C, mates needed now?).
- Baseline tests on non-SW machine:
  - `python -m unittest tests.test_solidworks_adapter -v`
  - `python -m unittest discover -s tests`
- Capture current command manifest/fingerprint (`capabilities` / `list_commands`) for later diff.
- Confirm SolidWorks 2026 + pywin32 desktop availability for COM-gated phases.
- **Exit:** scope decided; baseline green.

### Phase 1 — SLDASM component insertion hardening (COM-gated core)
*Files:* `scripts/solidworks/solidworks_api.py`, `scripts/solidworks/solidworks_commands.py`, `scripts/solidworks/solidworks_mcp_server.py`, `tests/test_solidworks_adapter.py`, (as needed) `frontend/studio/kernels.py`, `frontend/studio/build_runner.py`

1. **Reproduce/fix `add_component` on real SW 2026**
   - Confirm active doc is assembly; resolve absolute component path; validate file exists/readable.
   - Prove correct `AddComponent5` signature (verify arg order/units for SW 2026). Keep `AddComponent4` fallback only with verified signature.
   - After call, verify insertion actually happened (component count increased / returned component object valid / component name resolvable). **If no component added: raise `SolidWorksError` with actionable detail** (no silent success).
   - Record the proven signature in code comment and in `plan.md`.

2. **Stable component identity & inspection**
   - Return `{name, path, config, transform:{x_mm,y_mm,z_mm}}` (or equivalent) from command result.
   - Extend `inspect_design`/topology for assemblies: list components, per-component bodies, transforms/bboxes where available.
   - Keep body/component naming stable for follow-up mate/validation steps.

3. **Deterministic placement semantics**
   - Document/implement whether x/y/z is placement at insert vs post-transform; keep mm at API boundary.
   - Do not auto-mate or guess position; missing/ambiguous position -> explicit error.

4. **Artifact naming/path correctness**
   - Audit `frontend/studio/kernels.py:native_model_path()` and build runner artifact handling for assembly builds: SolidWorks assembly native should be `.sldasm` (not forced `.sldprt`) when the build produces an assembly; STEP remains `.step`.
   - Ensure save/export/validation/report paths work for `.sldasm`.

5. **Assembly validation integration**
   - Ensure expected body count comes from evidence/components when known (already supported) and is enforced for assembly jobs.
   - Run `model_validation` (body count + contact) before final save/export in assembly flows where applicable; failures surfaced as `review_required` with specific findings.
   - Preserve rule: separate bodies per component; never merge bonded components.

6. **Tests (fake-COM, no SW required)**
   - `add_component` success returns component identity; None/empty return -> error.
   - mm->m marshalling for coordinates.
   - wrong-doc-type (part) rejected / clear error.
   - assembly inspect lists components.
   - `.sldasm` save/export path handling and native artifact naming logic.

- **Exit (real SW):** insert 2 components -> `measure` shows >=2 closed bodies, expected bboxes/contact -> save `.sldasm` + export `.step` -> reopen cleanly. Evidence recorded in `plan.md`.

### Phase 2 — Mates (COM-gated; implemented fake-COM green, real-SW smoke pending)
*Files:* `scripts/solidworks/solidworks_api.py`, `scripts/solidworks/solidworks_commands.py`, `tests/test_sldasm_macros.py`, `scripts/solidworks/smoke_solidworks.py`

Implemented: `add_mate` (`AddMate5`) + `assembly.mate.coincident`/`concentric`/`distance`,
topology-resolved face selectors (`normal`/`point`/`axis`/`radius`, component-local mm)
or named reference geometry, ambiguity -> `review_required`, post-rebuild body/error checks;
`ADAPTER_VERSION 0.9.0`, `MANIFEST_VERSION 22`, `--case assembly-mate`.

1. **Minimal mate set (deterministic)**
   - Start with: `assembly.mate.coincident`, `assembly.mate.concentric`, `assembly.mate.distance` (as needed).
   - Params must reference stable entities (component name/id + face/edge selector strategy consistent with existing pick/topology model). No free-text guessed selections.

2. **Selection strategy (critical)**
   - Prefer topology-resolved references (face role/point/axis) over raw coordinates where possible; if point-pick used, reuse existing tolerance/snap semantics and verify the resolved entity.
   - Ambiguous/missing selection -> explicit error / `review_required`.

3. **Verification per mate**
   - Mate object created; rebuild/suppression state OK.
   - Bodies remain separate (count unchanged except intended), contact/constraint satisfied where measurable.
   - `measure {}` after mate application.

4. **Manifest/tests**
   - Register commands with params/needs/tier; bump `MANIFEST_VERSION` and `ADAPTER_VERSION`.
   - Fake-COM tests for arg marshalling, selection resolution errors, failure on missing mate result.

- **Exit (real SW):** two-component assembly mated deterministically; measure/contact/validation pass; `.sldasm` + `.step` saved.

### Phase 3 — Macros (safe, explicit)
*Files:* `scripts/solidworks/solidworks_api.py`, `scripts/solidworks/solidworks_commands.py`, `scripts/solidworks/solidworks_mcp_server.py`, optionally `frontend/studio/*`, tests

#### 3A. Run trusted local macro (recommended first)
1. **API/command**: `macro.run` (or `solidworks.run_macro`) with `{path, module?, procedure?, args?, timeout_s?}`.
   - Use COM `RunMacro2` (verify signature on SW 2026); check return code / error details.
   - Require active document context as declared (`needs`), or allow document-less only when explicitly safe.
2. **Safety guardrails**
   - Explicit opt-in (env/config flag e.g. `SOLIDWORKS_ALLOW_MACROS=1` and/or per-call confirmation path policy). Default off.
   - Path must resolve to allowed root (workspace/output/job dir) or a configured allowlist; reject traversal/UNC surprises per policy; require `.swp`/`.swb` extension as appropriate.
   - Never accept macro path/content derived from PDF/drawing evidence automatically.
   - Log path + result (no secrets); enforce timeout; no shell execution.
3. **Post-run verification**
   - Run `measure`/`inspect_design` after macro; caller/agent must compare to expected outcome; failures are explicit.

#### 3B. Export deterministic replay artifact (recommended)
1. Emit a command script/manifest (JSON) capturing executed batch/commands, parameters, kernel/adapter/manifest versions, and source job id.
2. Store under `output/jobs/<id>/` alongside `.sldasm`/`.step` and validation report.
3. Optionally generate a VBA stub only behind a real SW-2026-validated template (deferred if not proven).

#### 3C. VBA generation/recording (deferred)
- Only after A/B stable; requires golden-file verification on real SW and clear maintenance owner.

4. **Tests (fake-COM)**
   - `RunMacro2` called with correct args; nonzero/failure return -> error.
   - Allowlist/extension/opt-in rejection.
   - Deterministic export artifact content.

- **Exit (real SW):** known-good `.swp` runs on test part, return code checked, measure confirms expected geometry; replay artifact written to job output.

### Phase 4 — Frontend / workflow integration
*Files:* `frontend/studio/kernels.py`, `frontend/studio/build_runner.py`, `frontend/studio/handlers.py`, frontend JS only if needed

- Fix native artifact handling for SolidWorks assemblies (`.sldasm` vs `.sldprt`) in path selection/download/display.
- Expose macro run only as explicit/advanced action (disabled by default); clear warning that macros execute code.
- Do not add macro execution to Blueprint path.
- Keep SSE/metrics/checkpoint/resume/stop behavior unchanged (same MCP tool contract).

### Phase 5 — Real-SW smoke, evidence, docs
*Files:* `scripts/solidworks/smoke_solidworks.py` (add cases), `plan.md` (status update), `README.md`, optional `scripts/solidworks_reference.md`

**Smoke cases (SW 2026 desktop):**
1. `assembly-create`: `new_design type=assembly` -> save/export / confirm behavior.
2. `assembly-components`: build/open 2 parts (or use fixtures) -> new assembly -> insert 2 components at known positions -> `measure` (2 closed bodies, bboxes contact) -> save `.sldasm` + export `.step` -> reopen.
3. `assembly-mate` (if Phase 2): apply mate -> verify state -> save/export.
4. `macro-run` (if Phase 3A): run known-good macro on fixture part -> verify expected measure delta/result.
5. `macro-artifact` (if Phase 3B): confirm deterministic artifact emitted.

**Docs/status updates:**
- Update `plan.md` M4 checkboxes with evidence paths under `output/`, proven COM signatures, and remaining gaps.
- README: document SLDASM support level, macro opt-in flag, limitations (desktop-only, no mates/limited mates, macro trust).
- Record `MANIFEST_VERSION`/`ADAPTER_VERSION` bumps and capability fingerprint changes.

## 6. Verification checklist

### Automated (no SW required)
- [x] `python -m unittest tests.test_solidworks_adapter -v` (107 OK, 2026-12-23)
- [x] `python -m unittest tests.test_sldasm_macros -v` (23 OK, 2026-12-23)
- [x] `python -m unittest discover -s tests` (151 tests pass, 2026-12-23)
- [x] Manifest/capability test updated for new commands/versions (`MANIFEST_VERSION 22`).
- [x] Macro guardrail smoke (no SW): `--case macro-run` without opt-in denied (`output/smoke_sw_macro_guard_auto/smoke_solidworks_macro_run.json`).

### Real SolidWorks 2026 (COM-gated)
- [ ] `smoke_solidworks.py --probe` passes.
- [ ] Existing `--case box|wave-a|wave-b` still pass.
- [ ] Assembly component insert: components actually present (count/names), not null return.
- [ ] `measure {}` after each stage: closed bodies, expected bbox/volume.
- [ ] Assembly: body count matches components; no merged bonded component.
- [ ] Assembly contact check passes before save/export.
- [ ] `.sldasm` + `.step` saved under `output/` and reopen/export clean.
- [ ] Macro run (if enabled): explicit opt-in, return code checked, post-measure verified.
- [ ] No macro executes from drawing/PDF content.

## 7. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| `AddComponent5/4` signature/version variance | Component not inserted / silent null | Prove on SW 2026; validate returned object + component count; fail loudly. |
| Part-vs-assembly command confusion | Wrong API calls / corrupt state | Enforce `needs=("assembly")`/doc type checks; clear errors. |
| Mates need stable face/edge selection | Wrong constraints, hard-to-debug | Start with positioned insert; mates only with topology-resolved refs + post-verify. |
| Macro executes arbitrary code | Security/repro risk | Default off, allowlist, explicit call, no PDF-sourced macros, timeout, audit log. |
| Desktop-only COM | No headless CI for real SW | Fake-COM unit tests + documented manual smoke runbook. |
| Artifact naming assumes part (`.sldprt`) | Assembly outputs mislabeled/missing | Audit/fix `native_model_path` + build runner for assembly. |
| Bounding-box contact is coarse | False positive/negative contact | Keep as conservative check; add topology/face contact evidence when available; mark unchecked cases. |

## 8. Deliverables

- Code: hardened `add_component`, assembly inspection, (optional) mates, (optional) macro.run + artifact export.
- Tests: fake-COM coverage for all new command paths/failure modes.
- Smoke: new `smoke_solidworks.py` assembly/macro cases.
- Docs: `plan.md` M4 updated with evidence; README limitations; macro safety notes.
- Artifacts (real run): `output/` contains `.sldasm` + `.step` + validation/report for the smoke assembly.

## 9. Suggested implementation order (small, verifiable PRs)

1. Phase 0 baseline + scope lock.
2. Phase 1 API+command hardening + fake-COM tests (no UI change).
3. Real-SW smoke for component insertion; record proven signatures.
4. Phase 4 artifact naming fix (if needed).
5. Phase 2 mates (only if required).
6. Phase 3A macro.run (guarded) + tests; 3B artifact export.
7. Docs/plan update with evidence.
