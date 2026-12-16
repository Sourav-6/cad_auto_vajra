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
PDF validation uses PyMuPDF (`pip install pymupdf`) or Poppler's `pdfinfo` on `PATH`.

The job states are `analyzing`, `building`, `completed`, `review_required`, `unsupported`, and `failed`. Downloads appear only after SolidCraft writes a native file, a STEP file, and a validation report for one closed solid. When three overall dimensions are available, the converter checks the model bounding box against them within 1% or 0.5 mm. `review_required` includes drawings with ambiguity, assumptions, missing overall dimensions, or a size mismatch. Always compare detailed features with the labeled views before using the model for fit or manufacturing. A valid solid is not proof of full dimensional conformity.

The agent can use SolidCraft sketches, extrudes, revolves, sweeps, lofts, holes, fillets, patterns, mirrors, and other approved feature commands. It can submit at most 160 commands per build and make three build attempts. Complex freeform surfaces, assemblies, many annotations and tolerances, and drawings without enough views can still need manual modeling. The PDF input limit is 20 MB and 12 pages. OpenAI API use incurs account charges.

The older text and image builder remains available through **Watch Agent Build**. For a selected PDF, that button routes to the validated PDF conversion flow.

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

## Verify

```powershell
python -m unittest discover -s tests
```
