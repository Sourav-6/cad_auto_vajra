# CAD Studio PDF conversion

The local web interface gives an uploaded engineering PDF to a GPT CAD agent. The agent reads labeled dimensions, writes a SolidCraft command history, runs it in SolidCraft, inspects build feedback, and can revise the model up to three times. Each job saves a native `.sc` file, a STEP export, a JSON report, and SolidCraft validation results under `output/jobs/<job-id>/`.

## Run

In PowerShell, from this folder, run the secure local launcher:

```powershell
& .\start-cad-studio.ps1
```

It prompts for the API key with hidden input and starts the updated server on the first free local port from 8080 to 8090. The key stays in that PowerShell process and its server child process; it is not saved to the project or to your user environment. Keep the window open while using the CAD agent. If your PowerShell execution policy prevents running the script, you can set the process environment variable manually:

```powershell
$env:OPENAI_API_KEY = "your_api_key"
$env:OPENAI_CAD_MODEL = "gpt-6.2-astra" # optional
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

## Verify

```powershell
python -m unittest discover -s tests
```
