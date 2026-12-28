# Agent API v1 (`/api/v1/agent/*`) — Phase 3 Notes

Additive, opt-in integration layer exposing CAD Studio's PDF analysis, SolidCraft/SolidWorks CAD build, validation, and artifact export workflows to external AI agent skills without disrupting the existing Web UI.

## Running Modes

### Standalone Gateway (Recommended for External / Hosted Use)
Exposes **only** `/api/v1/agent/*` (never mounts `/api/execute_raw`, `/api/test_opencode`, `/api/open_folder`, `/api/sessions/open_folder`, or static files):

```powershell
$env:AGENT_API_MODE = "local"            # or "hosted"
$env:AGENT_API_TOKEN = "your-token"      # or AGENT_API_TOKENS JSON/CSV map
$env:AGENT_API_HOST = "127.0.0.1"
$env:AGENT_API_PORT = "8095"
python -m frontend.studio.agent_api
```

### Mounted on Existing CAD Studio Server
Disabled by default unless `AGENT_API_ENABLED=1` or `AGENT_API_TOKEN`/`AGENT_API_TOKENS` is set.

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `AGENT_API_ENABLED` | `0` | Enable `/api/v1/agent/*` on `frontend/server.py` |
| `AGENT_API_MODE` | `local` | `local` or `hosted` (hosted disables SolidWorks COM and Codex unless opted in) |
| `AGENT_API_TOKEN` | empty | Single Bearer token (hashed in memory via SHA-256) |
| `AGENT_API_TOKENS` | empty | Multi-tenant map (`{"tenant_a":"tok1"}` or `tenant_a:tok1,tenant_b:tok2`) |
| `AGENT_API_LOCAL_NO_AUTH` | `0` | Loopback-only no-auth opt-in when `AGENT_API_MODE=local` |
| `AGENT_API_ALLOWED_ORIGINS` | empty | Comma-separated CORS allowlist (never `*`) |
| `AGENT_API_RATE_LIMIT_RPM` | `60` | Per-tenant sliding-window requests per minute |
| `AGENT_MAX_CONCURRENT_SOLIDCRAFT` | `2` | Max concurrent SolidCraft worker jobs |
| `AGENT_MAX_CONCURRENT_SOLIDWORKS` | `1` | Max concurrent SolidWorks COM STA jobs |
| `AGENT_JOB_TTL_S` | `0` | Optional TTL for `agent_*` folders (disabled when `0`; pruned on `create_job()`) |

## BYOK LLM Headers (Ephemeral In-Memory Only)

- `X-LLM-API-Key` — User's OpenAI-compatible LLM API key (never written to disk or logs; redacted on errors).
- `X-LLM-Base-URL` — Optional endpoint override (`https://` or loopback `http://`).
- `X-LLM-Model` — Optional model ID override.

## Endpoints

- `GET /api/v1/agent/health` — Capability & kernel discovery (requires auth and counts toward rate limits)
- `POST /api/v1/agent/analyze` — Fast PDF/image evidence extraction (no CAD build)
- `POST /api/v1/agent/jobs` — Create async build job (`202`)
- `GET /api/v1/agent/jobs/{job_id}` — Poll status, evidence/validation summary, findings, review items, artifacts
- `POST /api/v1/agent/jobs/{job_id}/clarify` — Submit clarification answers (`response_text` and/or `table_responses`, both merged into the resumed prompt) to resume `review_required`
- `POST /api/v1/agent/jobs/{job_id}/approve` — Approve `review_required` job as `completed`
- `POST /api/v1/agent/jobs/{job_id}/cancel` — Cancel caller-owned job
- `GET /api/v1/agent/jobs/{job_id}/artifacts/{kind}` — Download allowlisted artifact (`sc`, `sldprt`, `step`, `stp`, `analytics_pdf`, `evidence_json`, `validation_json`, `preview_png`)
- `DELETE /api/v1/agent/jobs/{job_id}` — Delete caller-owned non-running job

## PyMuPDF AGPL-3.0 Licensing Alternatives (Pre-Hosted Evaluation)

PyMuPDF (`fitz`) is used in local/private development, but its AGPL-3.0 license triggers source-disclosure obligations for closed-source hosted SaaS APIs unless an Artifex commercial license is purchased.

| Library | License | Text & Layout | Page Rasterizing | PDF Generation | Notes |
| --- | --- | --- | --- | --- | --- |
| **PyMuPDF (`fitz`)** | AGPL-3.0 / Commercial | Fast, full text/vectors/drawings (`drawing_evidence.py`) | Very fast native | `fitz.Story` HTML-to-PDF (`analytics_pdf.py`) | Requires Artifex license for closed-source hosted SaaS; note replacing `fitz.Story` and vector/bbox extraction adds migration work |
| **`pypdfium2`** | Apache-2.0 / BSD-3 | Basic text extraction | Very fast (Chromium PDFium) | No | Best drop-in permissive rasterizer; C binary wheel |
| **`pypdf`** | BSD-3 | Good text & metadata | No | No (merge/split only) | Pure Python, lightweight page count + text validation |
| **`pdfplumber`** | MIT | Strong table/bbox/vector geometry | Needs `pypdfium2`/Pillow | No | Pure Python over `pdfminer.six` (MIT); slower on dense CAD vectors |

**Recommendation before Option A hosted launch:** Either purchase an Artifex commercial license to keep PyMuPDF unchanged, or swap to **`pypdfium2` + `pypdf` (plus `reportlab` BSD for analytics PDFs)** for a fully permissive closed-source stack.
