# Build SolidFlow CAD Studio as a standalone local Windows app (PyInstaller onedir).
# Run from repo root:
#   powershell -ExecutionPolicy Bypass -File .\build-cad-studio.ps1
param(
    [switch]$CleanOnly,
    [switch]$SkipInstall,
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

$name = "CadStudio"
$entry = Join-Path $root "frontend\server.py"
$dist = Join-Path $root "dist"
$build = Join-Path $root "build"
$spec = Join-Path $build "$name.spec"

if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) {
    throw "Entrypoint not found: $entry (run from repo root)"
}

Write-Host "==> Cleaning old build artifacts"
foreach ($p in @($dist, $build, $spec, (Join-Path $root "$name.spec"))) {
    if (-not (Test-Path -LiteralPath $p)) { continue }
    try {
        Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction Stop
    } catch {
        # A terminal whose working directory is inside build\ can hold the empty
        # folder open on Windows; that does not block the build itself.
        $item = Get-Item -LiteralPath $p -Force
        $leftoverFiles = @(Get-ChildItem -LiteralPath $p -Recurse -Force -File -ErrorAction SilentlyContinue)
        if ($item.PSIsContainer -and $leftoverFiles.Count -eq 0) {
            Write-Warning "Could not remove empty directory '$p' (held open by another process); continuing."
        } else {
            throw
        }
    }
}
if ($CleanOnly) { Write-Host "Clean complete."; exit 0 }

if (-not $SkipInstall) {
    Write-Host "==> Installing build/runtime deps from requirements-win.txt"
    & $Python -m pip install --upgrade pip
    & $Python -m pip install -r (Join-Path $root "requirements-win.txt")
    if ($LASTEXITCODE -ne 0) { throw "Dependency install failed ($LASTEXITCODE)" }
}

# Sanity check
& $Python -c "import PyInstaller, fitz; print('PyInstaller+PyMuPDF OK')" | Write-Host

Write-Host "==> Building $name (onedir)"
$pyiArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--specpath", $build,         # keep generated .spec out of the repo root
    "--name", $name,
    "--onedir",
    "--console",                 # keep console for logs / Ctrl+C
    "--paths", (Join-Path $root 'frontend'),
    "--paths", (Join-Path $root 'scripts'),
    "--paths", (Join-Path $root 'scripts\bridges'),
    "--paths", (Join-Path $root 'scripts\builders'),
    "--paths", (Join-Path $root 'scripts\evidence'),
    "--paths", (Join-Path $root 'scripts\blueprint'),
    "--paths", (Join-Path $root 'scripts\solidworks'),
    # Frontend static assets + package (absolute sources: --specpath makes relative datas resolve from build/)
    "--add-data", "$(Join-Path $root 'frontend\index.html');frontend",
    "--add-data", "$(Join-Path $root 'frontend\admin.html');frontend",
    "--add-data", "$(Join-Path $root 'frontend\css');frontend/css",
    "--add-data", "$(Join-Path $root 'frontend\js');frontend/js",
    "--add-data", "$(Join-Path $root 'frontend\studio');frontend/studio",
    "--add-data", "$(Join-Path $root 'frontend\pdf_cad.py');frontend",
    # Scripts used by kernels/bridges/evidence at runtime
    "--add-data", "$(Join-Path $root 'scripts');scripts",
    # Dynamic/optional imports
    "--collect-submodules", "studio",
    "--hidden-import", "pdf_cad",
    "--hidden-import", "cad_synthesizer",
    "--hidden-import", "blueprint_analyzer",
    "--hidden-import", "codex_acp_bridge",
    "--hidden-import", "api_agent_bridge",
    "--hidden-import", "studio.admin_api",
    "--hidden-import", "studio.agent_api",
    "--hidden-import", "studio.agent_jobs",
    "--hidden-import", "studio.analytics_pdf",
    "--hidden-import", "studio.appwrite",
    "--hidden-import", "studio.appwrite_db",
    "--hidden-import", "studio.auth",
    "--hidden-import", "drawing_evidence",
    "--hidden-import", "model_validation",
    "--hidden-import", "solidworks_commands",
    "--hidden-import", "solidworks_api",
    "--hidden-import", "win32com",
    "--hidden-import", "win32com.client",
    "--hidden-import", "pythoncom",
    "--hidden-import", "fitz",
    "frontend/server.py"
)

& $Python @pyiArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed ($LASTEXITCODE)" }

# Ship a config template next to the EXE
$outDir = Join-Path $dist $name
Copy-Item -LiteralPath (Join-Path $root ".env.example") -Destination (Join-Path $outDir ".env.example") -Force

# Convenience launcher (sets local defaults, warns if .env missing, auto-opens browser)
$launcher = @'
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$env:CAD_STUDIO_HOST = if ($env:CAD_STUDIO_HOST) { $env:CAD_STUDIO_HOST } else { "127.0.0.1" }
$env:CAD_STUDIO_PORT = if ($env:CAD_STUDIO_PORT) { $env:CAD_STUDIO_PORT } else { "8080" }
Set-Location $here
if (-not (Test-Path -LiteralPath (Join-Path $here ".env") -PathType Leaf)) {
    Write-Warning "No .env file found in $here. Copy .env from IT (or rename .env.example to .env) before signing in."
}
$url = "http://$($env:CAD_STUDIO_HOST):$($env:CAD_STUDIO_PORT)"
$healthUrl = "$url/healthz"
$browserJob = Start-Job -ArgumentList $url, $healthUrl -ScriptBlock {
    param($OpenUrl, $CheckUrl)
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        try {
            Invoke-WebRequest -Uri $CheckUrl -UseBasicParsing -TimeoutSec 2 | Out-Null
            Start-Process $OpenUrl
            return
        } catch {
            Start-Sleep -Milliseconds 300
        }
    }
}
try {
    Write-Host "Starting CAD Studio at $url"
    Write-Host "Keep this window open while using CAD Studio. Press Ctrl+C to stop."
    & (Join-Path $here "CadStudio.exe")
} finally {
    Stop-Job -Job $browserJob -ErrorAction SilentlyContinue
    Remove-Job -Job $browserJob -Force -ErrorAction SilentlyContinue
}
'@
Set-Content -LiteralPath (Join-Path $outDir "Start-CadStudio.ps1") -Value $launcher -Encoding UTF8

Write-Host ""
Write-Host "==> Build complete: $outDir"
Write-Host "Distribute the whole '$name' folder (onedir)."
Write-Host "Prereqs on target machine: SolidCraft CLI and/or SolidWorks installed; API key env vars."
