# CAD Studio PDF conversion

The local web interface gives an uploaded engineering PDF to a GPT CAD agent. The agent reads labeled dimensions, writes a SolidCraft command history, runs it in SolidCraft, inspects build feedback, and can revise the model up to three times. Each job saves a native `.sc` file, a STEP export, a JSON report, and SolidCraft validation results under `output/jobs/<job-id>/`.

## Run

In PowerShell, from this folder, run the secure local launcher:

```powershell
& .\start-cad-studio.ps1
```

It starts the updated server on the first free local port from 8080 to 8090 and opens the studio in your default browser. The API engine reads its key from the server environment, so set it in that PowerShell window before launching (it is not saved to the project or to your user environment). Keep the window open while using the CAD agent. If your PowerShell execution policy prevents running the script, set the environment variables and start the server directly:

```powershell
$env:API_KEY = "your_api_key"
$env:API_MODEL = "gpt-4.1-mini" # optional; can also be selected/typed in the UI
python frontend/server.py
```

Open the local URL printed by the launcher, upload a PDF, select it, and click **Convert selected PDF with AI**. SolidCraft CLI must be installed (`C:\Program Files\SolidCraft\solidcraft-cli.exe` or on `PATH`). The API key is read only by the server process; do not put it in the browser or commit it to this folder.
PDF validation uses PyMuPDF or Poppler's `pdfinfo` on `PATH`. Install the Python runtime dependencies (NumPy, OpenCV, PyMuPDF, Pillow) with `python -m pip install -r requirements.txt`.

The job states are `analyzing`, `building`, `completed`, `review_required`, `unsupported`, and `failed`. Downloads appear only after SolidCraft writes a native file, a STEP file, and a validation report for one closed solid. When three overall dimensions are available, the converter checks the model bounding box against them within 1% or 0.5 mm. `review_required` includes drawings with ambiguity, assumptions, missing overall dimensions, or a size mismatch. Always compare detailed features with the labeled views before using the model for fit or manufacturing. A valid solid is not proof of full dimensional conformity.

The agent can use SolidCraft sketches, extrudes, revolves, sweeps, lofts, holes, fillets, patterns, mirrors, and other approved feature commands. It can submit at most 160 commands per build and make three build attempts. Complex freeform surfaces, assemblies, many annotations and tolerances, and drawings without enough views can still need manual modeling. The PDF input limit is 20 MB and 12 pages. OpenAI API use incurs account charges.

The older text and image builder remains available through **Watch Agent Build**. For a selected PDF, that button routes to the validated PDF conversion flow. A legacy `/api/convert` endpoint also remains on the server for backward compatibility (unused by the current modular UI).

For external AI agent integrations, see the opt-in authenticated `/api/v1/agent/*` gateway documented in [docs/AGENT_API.md](docs/AGENT_API.md). `.env` files in the repo root (or `frontend/.env`) are auto-loaded on startup without overriding shell environment variables.

## Appwrite Auth & Databases (Admin-Only Work Records)

Both authentication and persistent storage run directly on **Appwrite** (`frontend/studio/appwrite.py` + `frontend/studio/appwrite_db.py`, pure stdlib REST — no SQLite database or SDK dependency). Appwrite owns email/password accounts, sessions, admin role labels (`APPWRITE_ADMIN_LABEL`, default `admin`), and four server/admin-only collections:

- `working_sessions` — per-user CAD session state & token rollups (soft-deletable).
- `token_usage_events` — append-only, idempotent metered run ledger.
- `work_records` — permanent admin-only snapshot of every user build, resume, clarification, and approval (prompt, drawings, artifact metadata, CAD metrics, validation summary/findings, clarification text, last ~30 timeline events, tokens, duration).
- `audit_logs` — login/logout/admin action trail.

Configure `.env` with `APPWRITE_ENDPOINT`, `APPWRITE_PROJECT_ID`, `APPWRITE_API_KEY`, and `APPWRITE_DATABASE_ID` (never commit `.env`), then bootstrap the schema once:

```powershell
python scripts/setup_appwrite_db.py
```

Required Appwrite API key scopes: `users.read`, `users.write`, `sessions.write`, `databases.read`, `databases.write`, `collections.read`, `collections.write`, `attributes.read`, `attributes.write`, `indexes.read`, `indexes.write`, `documents.read`, `documents.write`.

All collections are created with empty client permissions (server API key only — no `Role.any()` or `Role.users()`). Every `/api/admin/*` and `/api/admin/work-records*` endpoint strictly enforces `require_admin` (`401` anonymous / `403` non-admin, even for a user requesting their own records). Deleting a CAD session folder leaves its Appwrite `working_sessions` rollup, `token_usage_events`, and `work_records` intact.

If sign-in reports `TLS certificate verification failed` / `CERTIFICATE_VERIFY_FAILED`, install the issuing CA in the system trust store or set `APPWRITE_CA_FILE` to a PEM bundle containing that CA (system roots remain trusted). `APPWRITE_TLS_INSECURE=1` disables verification and is only for local troubleshooting.

- **First-time admin setup:** Open the studio and create the first admin on the setup screen (or set `CAD_STUDIO_ADMIN_EMAIL` + `CAD_STUDIO_ADMIN_PASSWORD`, or add the `admin` label in Appwrite Console).
- **Admin Console (`/admin`):** Overview KPIs/charts, Live Monitor (force-stop running builds & revoke Appwrite login sessions), Users & Activity master-detail inspector, All Sessions, **Work Records** (permanent archive + CSV export), Token Analytics, and Audit & System info.

## Build sessions

The session bar above the workbench shows each build run under `output/jobs/<job-id>/` as a tab, newest first, with its status (new, building, completed, failed, stopped, review required, or archived). Selecting a tab restores that session's drawing preview when it is still in the upload queue or `frontend/uploads/`, otherwise it falls back to the job's overview crop, and it exposes the checkpoint resume action, saved STEP/SC artifacts, **Open folder**, and **Delete**. Tabs and the active session are remembered in browser storage; **+ New** asks for a session name, creates a real `output/jobs/` session folder immediately, and opens its tab, and **History** lists every session on disk. Starting a build without a pending name asks for one too; the name is stored in the job's `session.json` and used as the tab label. The next build reuses the folder created by **+ New**, so its checkpoint and artifacts stay in that tab. Closing a tab only hides it; **Delete** removes the folder and is refused while the build is running.

During a build the workbench metrics strip updates as the model progresses: the part name appears as soon as the input is recognized, the operations count follows the feature events, the measured volume appears once the geometry is measured, and the Codex context panel shows a live lower-bound token count until the exact totals arrive. Completed tabs restore their last part name, volume, and operation count when selected.

## Build engines

The **Engine** selector offers three build modes:

- **Blueprint** — the deterministic local synthesizer (`scripts/blueprint/cad_synthesizer.py`), no model quota.
- **Codex ACP** — the `codex-acp` agent driving the SolidCraft MCP server.
- **API** — any OpenAI-compatible Chat Completions endpoint driving the SolidCraft MCP server through tool calling. The agent reads the drawing evidence, builds with `batch`, verifies with `measure`, and streams logs, metrics, and usage over SSE exactly like the Codex engine.

The API engine keeps its endpoint and key on the server; the model is user-selectable in the browser (and can also be prefilled via env). Configure it through environment variables before starting the server:

```powershell
$env:API_BASE_URL = "https://openrouter.ai/api/v1"   # or Azure/vLLM/LM Studio, etc.
$env:API_KEY      = "your_api_key"
$env:API_MODEL    = "google/gemini-2.5-pro"          # optional default/prefill
python frontend/server.py
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `API_BASE_URL` (or `OPENAI_BASE_URL`) | `https://api.openai.com/v1` | Endpoint root; `/models` and `/chat/completions` are appended |
| `API_KEY` (or `OPENAI_API_KEY`) | empty | Optional for local endpoints |
| `API_MODEL` (or `OPENAI_CAD_MODEL`) | empty | Optional default model (prefills UI); model can be typed/selected in the UI |
| `API_CHAT_PATH` | `/chat/completions` | Override the chat path |
| `API_KEY_HEADER` / `API_KEY_PREFIX` | `Authorization` / `Bearer ` | Auth header for non-Bearer gateways |
| `API_EXTRA_HEADERS` | empty | JSON object of extra headers |
| `API_INCLUDE_IMAGES` | `1` | Set `0` for text-only endpoints; the agent falls back automatically if images are rejected |
| `API_MAX_STEPS` | `40` | Maximum model turns per build |
| `API_BUILD_TIMEOUT_S` / `API_IDLE_TIMEOUT_S` | `2400` / `300` | Whole-build and inactivity limits |
| `API_PARTIAL_SAVE` | `1` | Snapshot `partial.sc` after each batch so a stop is resumable |

The key is never written to `session.json`, `checkpoint.json`, browser storage, or logs.

## CAD kernels

The **Kernel** selector chooses which CAD kernel receives the agent's tool calls. Both
kernels expose the same MCP tool names and `measure` result shape, so the engine, bridges,
SSE stream, metrics, checkpoints, resume, stop, and validation behave identically regardless
of kernel. SolidCraft remains the default; any request without a kernel behaves exactly as
before.

| Kernel | Backend | Artifacts | Prerequisites |
| --- | --- | --- | --- |
| `solidcraft` (default) | `solidcraft-cli mcp` (stdio) | `.sc` + `.step` | SolidCraft CLI installed at `C:\Program Files\SolidCraft\solidcraft-cli.exe` or on `PATH` |
| `solidworks` | `python scripts/solidworks/solidworks_mcp_server.py --mcp` (stdio) | `.sldprt` / `.sldasm` + `.step` | SolidWorks 2026 installed and registered; `pywin32`/`win32com` importable; interactive desktop (SolidWorks cannot run headless) |

### SolidWorks prerequisites

- SolidWorks 2026 (target version; other versions are best-effort).
- `pywin32` (`pip install pywin32`) so `win32com.client` can reach the SolidWorks COM API.
- An interactive desktop session — SolidWorks requires a visible desktop and cannot run as a
  headless service or in a CI worker without a desktop.
- A part template accessible to the adapter (the smoke script probes template paths with
  `--probe`).

### Kernel selection

Set the default kernel with the `CAD_BACKEND` environment variable before starting the server:

```powershell
$env:CAD_BACKEND = "solidworks"   # or "solidcraft" (default)
python frontend/server.py
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `CAD_BACKEND` | `solidcraft` | Default kernel for new sessions; per-session override is available in the UI |

For SolidWorks adapter diagnostics (no secrets), you can also set:

| Variable | Default | Purpose |
| --- | --- | --- |
| `SOLIDWORKS_MCP_LOG` | empty | Optional path for SolidWorks MCP lifecycle log lines (connect/new/open/close). Useful when debugging adapter startup on a SolidWorks machine. |
| `SOLIDWORKS_ALLOW_MACROS` | unset (off) | Explicit opt-in required before `macro.run` / `run_macro` can execute any local `.swp`/`.swb` macro. Never enabled automatically. |
| `SOLIDWORKS_MACRO_ROOTS` | `output/`, `macros/` | Additional OS-separated directories allowed to contain trusted macros; resolved paths outside these roots are rejected. |

The UI's Kernel segmented control overrides the default for a given build/session. Selecting
`kernel=solidworks` on a machine without SolidWorks gives a clear log message and a 503
response, not a crash.

### SolidWorks smoke runbook (requires a SolidWorks desktop)

On a machine with SolidWorks 2026 + `pywin32`, probe the adapter and run the fake-safe smoke cases:

```powershell
python scripts/solidworks/smoke_solidworks.py --probe
python scripts/solidworks/smoke_solidworks.py --case box
python scripts/solidworks/smoke_solidworks.py --case wave-a
python scripts/solidworks/smoke_solidworks.py --case wave-b
python scripts/solidworks/smoke_solidworks.py --case assembly-components
python scripts/solidworks/smoke_solidworks.py --case assembly-mate
python scripts/solidworks/smoke_solidworks.py --case macro-run
# with explicit opt-in for a trusted local macro:
# $env:SOLIDWORKS_ALLOW_MACROS = "1"
# python scripts/solidworks/smoke_solidworks.py --case macro-run --macro output\trusted.swp
# full plate case (may hit the known dimension COM hang on some machines)
python scripts/solidworks/smoke_solidworks.py --case all --output-dir output/smoke_solidworks
```

Exit codes: `0` pass, `2` SolidWorks/pywin32 unavailable, `1` geometry/assertion failure. A JSON report is written next to artifacts.

### Known limits

- SolidWorks cannot run headless; builds require a live desktop session on a machine with
  SolidWorks installed.
- Freeform (`form.surface`, `form.prototype.*`) is unsupported by design and always surfaces
  as `review_required`; it is never approximated.
- Surfaces (when the M3.5 wave lands) are reported in a separate `surfaces` list and are never
  counted as closed solid bodies.
- Assemblies (`.sldasm`): open with `new_design {"type": "assembly"}` and insert existing parts at
  explicit mm positions with `assembly.add_component`; insertion is verified against the component
  count, component bodies are measured in assembly coordinates, and `inspect_design` lists component
  identities/transforms. Positioned inserts require deterministic
  coordinates from drawing evidence, never guessed positions. Deterministic mates
  (`assembly.mate.coincident`, `assembly.mate.concentric`, `assembly.mate.distance`) accept
  topology-resolved face selectors (`normal`/`point`/`axis`/`radius` in component-local mm) or named
  reference geometry; ambiguous or unmatched selections return `review_required`. Every mate is
  checked by rebuild, unchanged body count and assembly-error count.
- Macros: `macro.run` / `run_macro` executes a **trusted local** `.swp`/`.swb` via `RunMacro2` only
  when `SOLIDWORKS_ALLOW_MACROS=1` and the resolved path is inside an allowed root
  (`output/`, `macros/`, or `SOLIDWORKS_MACRO_ROOTS`). Macros are never sourced from drawing/PDF
  content. `export_replay` writes a deterministic JSON command log for the current design; VBA
  generation is not implemented.
- Real SolidWorks 2026 smoke verified (34.4.1): `--case all`, wave-a, and wave-b pass
  (`output/smoke_sw_verify_*`).
- `CAD_STUDIO_ALLOW_ANY_PATH=1` is required to opt in to `--allow-any-path` on `solidcraft-cli mcp`; `CAD_STUDIO_ALLOW_EXECUTE_RAW=1` is required to enable raw Python in `/api/execute_raw` (disabled by default for local security).
- `SOLIDWORKS_ALLOWED_ROOTS` optionally overrides the workspace roots permitted by the SolidWorks MCP server (`output/` and `frontend/uploads/` by default).
- Best-effort commands (W1c3 sketch offset/project/trim/fillet/chamfer, W2b Hole Wizard
  countersink/shell/draft, W3 sweep/loft/rib) still need real-SW signature verification;
  offset/replace/split face and some curve/spline commands are still pending.
- The SolidWorks translator currently registers 90 supported command IDs (`105` total including explicitly unsupported commands).
- Notebooks, headless CI, and cloud/3DEXPERIENCE/4D PDM integration are out of scope for v1.

## Verify

```powershell
python -m unittest discover -s tests
```
