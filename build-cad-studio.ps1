# Build SolidFlow CAD Studio as a standalone local Windows app (PyInstaller onedir).
# Run from repo root:
#   powershell -ExecutionPolicy Bypass -File .\build-cad-studio.ps1
param(
    [switch]$CleanOnly,
    [switch]$SkipInstall,
    [string]$Python = "python",
    [string]$Version = "1.0.0"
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

$iconPath = Join-Path $root "frontend\assets\cad-studio.ico"
Write-Host "==> Building $name (onedir)"
$pyiArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--specpath", $build,         # keep generated .spec out of the repo root
    "--name", $name,
    "--onedir",
    "--console",                 # keep console for logs / Ctrl+C
    "--icon", $iconPath,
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
    "--collect-data", "certifi",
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
    "--hidden-import", "solidworks_mcp_server",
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

# Ship config template, version file, and custom icon next to the EXE
$outDir = Join-Path $dist $name
Copy-Item -LiteralPath (Join-Path $root ".env.example") -Destination (Join-Path $outDir ".env.example") -Force
Set-Content -LiteralPath (Join-Path $outDir "version.txt") -Value ($Version.Trim()) -Encoding ASCII -NoNewline
if (Test-Path -LiteralPath $iconPath -PathType Leaf) {
    Copy-Item -LiteralPath $iconPath -Destination (Join-Path $outDir "cad-studio.ico") -Force
}

# Smart launcher: auto-updates from CAD_STUDIO_UPDATE_DIR (optional), detects if already
# running, opens Chrome/Edge --app window, warns on missing .env.
$launcher = @'
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$env:CAD_STUDIO_HOST = if ($env:CAD_STUDIO_HOST) { $env:CAD_STUDIO_HOST } else { "127.0.0.1" }
$env:CAD_STUDIO_PORT = if ($env:CAD_STUDIO_PORT) { $env:CAD_STUDIO_PORT } else { "8080" }
$url = "http://$($env:CAD_STUDIO_HOST):$($env:CAD_STUDIO_PORT)"
$healthUrl = "$url/healthz"

function Read-DotEnvValue([string]$Path, [string]$Key) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return "" }
    try {
        foreach ($raw in [System.IO.File]::ReadAllLines($Path)) {
            $line = $raw.Trim()
            if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { continue }
            $idx = $line.IndexOf("=")
            $k = $line.Substring(0, $idx).Trim()
            if ($k -ine $Key) { continue }
            $val = $line.Substring($idx + 1).Trim()
            if ($val.Length -ge 2 -and ($val[0] -eq '"' -or $val[0] -eq "'")) {
                $q = $val[0]
                $end = $val.IndexOf($q, 1)
                if ($end -gt 0) { $val = $val.Substring(1, $end - 1) }
            } else {
                $val = ($val -replace "\s+#.*$", "").Trim()
            }
            return $val
        }
    } catch {}
    return ""
}

function Invoke-SharedFolderUpdate([string]$InstallDir) {
    $updateDir = if ($env:CAD_STUDIO_UPDATE_DIR) { $env:CAD_STUDIO_UPDATE_DIR.Trim() } else { Read-DotEnvValue (Join-Path $InstallDir ".env") "CAD_STUDIO_UPDATE_DIR" }
    if (-not $updateDir) { return }

    # Quick timeout probe so offline/WFH PCs do not wait on unreachable network shares.
    $probeJob = Start-Job -ArgumentList $updateDir -ScriptBlock {
        param($Dir)
        $verFile = Join-Path $Dir "version.txt"
        $exeFile = Join-Path $Dir "CadStudio.exe"
        if ((Test-Path -LiteralPath $verFile -PathType Leaf) -and (Test-Path -LiteralPath $exeFile -PathType Leaf)) {
            return ([System.IO.File]::ReadAllText($verFile)).Trim()
        }
        return ""
    }
    $finished = Wait-Job -Job $probeJob -Timeout 4
    if (-not $finished) {
        Stop-Job -Job $probeJob -ErrorAction SilentlyContinue
        Remove-Job -Job $probeJob -Force -ErrorAction SilentlyContinue
        Write-Host "[UPDATE] Shared folder unreachable right now; starting current version."
        return
    }
    $remoteVer = ""
    try { $remoteVer = [string](Receive-Job -Job $probeJob -ErrorAction SilentlyContinue) } catch {}
    Remove-Job -Job $probeJob -Force -ErrorAction SilentlyContinue
    $remoteVer = $remoteVer.Trim()
    if (-not $remoteVer) { return }

    $localVerPath = Join-Path $InstallDir "version.txt"
    $localVer = if (Test-Path -LiteralPath $localVerPath -PathType Leaf) { ([System.IO.File]::ReadAllText($localVerPath)).Trim() } else { "0.0.0" }
    if ($remoteVer -eq $localVer) { return }

    Write-Host "[UPDATE] Updating CAD Studio: $localVer -> $remoteVer ..."
    Write-Host "[UPDATE] Keeping your .env and output/ folder safe."
    $rcArgs = @(
        $updateDir, $InstallDir,
        "/MIR",
        "/XF", ".env", ".env.local", "version.txt",
        "/XD", "output", "uploads", ".git",
        "/R:2", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP"
    )
    & robocopy @rcArgs | Out-Null
    $rc = $LASTEXITCODE
    if ($rc -lt 8) {
        [System.IO.File]::WriteAllText($localVerPath, $remoteVer)
        Write-Host "[UPDATE] Updated CAD Studio to v$remoteVer!"
    } else {
        Write-Warning "[UPDATE] Update copy failed (robocopy exit $rc). Starting current version v$localVer."
    }
}

function ConvertTo-PemCert([byte[]]$DerBytes) {
    $b64 = [Convert]::ToBase64String($DerBytes)
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.AppendLine("-----BEGIN CERTIFICATE-----")
    for ($i = 0; $i -lt $b64.Length; $i += 64) {
        $len = [Math]::Min(64, $b64.Length - $i)
        [void]$sb.AppendLine($b64.Substring($i, $len))
    }
    [void]$sb.AppendLine("-----END CERTIFICATE-----")
    return $sb.ToString()
}

function Ensure-AppwriteTlsBundle([string]$InstallDir) {
    # Windows SChannel fetches missing intermediate/root CAs automatically, while OpenSSL
    # inside Python does not. Warm the chain and export Windows Trusted Roots + intermediates
    # into output\data\appwrite-ca-bundle.pem without ever disabling TLS verification.
    $insecure = "$env:APPWRITE_TLS_INSECURE".Trim().ToLowerInvariant()
    if ($insecure -in @("1", "true", "yes", "on")) { return }
    if ($env:APPWRITE_CA_FILE -or $env:APPWRITE_CA_BUNDLE) { return }
    $envPath = Join-Path $InstallDir ".env"
    if (Read-DotEnvValue $envPath "APPWRITE_CA_FILE") { return }
    if (Read-DotEnvValue $envPath "APPWRITE_CA_BUNDLE") { return }
    $ep = if ($env:APPWRITE_ENDPOINT) { $env:APPWRITE_ENDPOINT.Trim() } else { Read-DotEnvValue $envPath "APPWRITE_ENDPOINT" }
    if (-not $ep) { $ep = "https://cloud.appwrite.io/v1" }
    try { $uri = [Uri]$ep } catch { return }
    if ($uri.Scheme -ne "https") { return }
    $hostName = $uri.Host
    $port = if ($uri.Port -gt 0) { $uri.Port } else { 443 }

    $chainDers = New-Object System.Collections.Generic.List[byte[]]
    $tcp = $null
    $ssl = $null
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $iar = $tcp.BeginConnect($hostName, $port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(5000)) {
            $tcp.EndConnect($iar)
            $stream = $tcp.GetStream()
            $stream.ReadTimeout = 5000
            $stream.WriteTimeout = 5000
            $ssl = New-Object System.Net.Security.SslStream($stream, $false, { param($s, $c, $ch, $e) return $true })
            $ssl.AuthenticateAsClient($hostName)
            $leaf = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($ssl.RemoteCertificate)
            $chain = New-Object System.Security.Cryptography.X509Certificates.X509Chain
            $chain.ChainPolicy.RevocationMode = [System.Security.Cryptography.X509Certificates.X509RevocationMode]::NoCheck
            $chain.ChainPolicy.UrlRetrievalTimeout = [TimeSpan]::FromSeconds(5)
            $null = $chain.Build($leaf)
            foreach ($el in $chain.ChainElements) { $chainDers.Add($el.Certificate.RawData) }
        }
    } catch {
        return
    } finally {
        if ($ssl) { $ssl.Dispose() }
        if ($tcp) { $tcp.Close() }
    }

    $seen = @{}
    $parts = New-Object System.Collections.Generic.List[string]
    foreach ($scope in @("LocalMachine", "CurrentUser")) {
        $store = New-Object System.Security.Cryptography.X509Certificates.X509Store("Root", [System.Security.Cryptography.X509Certificates.StoreLocation]::$scope)
        try {
            $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadOnly)
            foreach ($cert in $store.Certificates) {
                if (-not $seen.ContainsKey($cert.Thumbprint)) {
                    $seen[$cert.Thumbprint] = $true
                    $parts.Add((ConvertTo-PemCert $cert.RawData))
                }
            }
        } catch {} finally {
            $store.Close()
        }
    }
    foreach ($der in $chainDers) {
        $cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($der)
        if (-not $seen.ContainsKey($cert.Thumbprint)) {
            $seen[$cert.Thumbprint] = $true
            $parts.Add((ConvertTo-PemCert $cert.RawData))
        }
    }
    if ($parts.Count -eq 0) { return }
    $bundlePath = Join-Path $InstallDir "output\data\appwrite-ca-bundle.pem"
    try {
        $dir = Split-Path -Parent $bundlePath
        if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
        [System.IO.File]::WriteAllText($bundlePath, ($parts -join "`n"))
        $env:APPWRITE_CA_FILE = $bundlePath
    } catch {}
}

function Open-CadStudioWindow([string]$OpenUrl) {
    $candidates = @(
        (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe"),
        (Join-Path $env:LocalAppData "Google\Chrome\Application\chrome.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
        (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe")
    )
    foreach ($browser in $candidates) {
        if ($browser -and (Test-Path -LiteralPath $browser -PathType Leaf)) {
            try {
                Start-Process -FilePath $browser -ArgumentList "--app=$OpenUrl"
                return
            } catch {}
        }
    }
    try {
        Start-Process $OpenUrl
    } catch {
        Write-Warning "Could not auto-open browser. Open manually: $OpenUrl"
    }
}

function Test-CadStudioAlive([string]$CheckUrl) {
    try {
        $r = Invoke-WebRequest -Uri $CheckUrl -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

try { $Host.UI.RawUI.WindowTitle = "CAD Studio - Close this window to stop" } catch {}
Set-Location $here

# If CAD Studio is already running, just open the app window and exit cleanly.
if (Test-CadStudioAlive $healthUrl) {
    Open-CadStudioWindow $url
    exit 0
}

# Check optional shared folder for updates before launching CadStudio.exe.
Invoke-SharedFolderUpdate $here

# Ensure Python/OpenSSL trusts Appwrite TLS on fresh Windows PCs or corporate proxies.
Ensure-AppwriteTlsBundle $here

if (-not (Test-Path -LiteralPath (Join-Path $here ".env") -PathType Leaf)) {
    Write-Warning "No .env file found in $here. Copy .env from IT (or rename .env.example to .env) before signing in."
}

$exePath = Join-Path $here "CadStudio.exe"
if (-not (Test-Path -LiteralPath $exePath -PathType Leaf)) {
    Write-Warning "CadStudio.exe not found in $here."
    Read-Host "Press Enter to close"
    exit 1
}

Write-Host "Starting CAD Studio at $url"
Write-Host "Keep this window open (minimized is fine) while using CAD Studio. Close it or press Ctrl+C to stop."
# Stream Python logs immediately and let this main process open the browser once ready
# (avoids Start-Job silent failures on Windows Terminal / Desktop shortcuts).
$env:PYTHONUNBUFFERED = "1"
$env:CAD_STUDIO_NO_BROWSER = "1"

$proc = $null
try {
    $proc = Start-Process -FilePath $exePath -WorkingDirectory $here -NoNewWindow -PassThru
    $deadline = (Get-Date).AddSeconds(45)
    $ready = $false
    while ((Get-Date) -lt $deadline) {
        if ($proc.HasExited) {
            Write-Host ""
            Write-Warning "CAD Studio exited early (exit code $($proc.ExitCode)). See messages above."
            Read-Host "Press Enter to close"
            exit $proc.ExitCode
        }
        if (Test-CadStudioAlive $healthUrl) {
            $ready = $true
            break
        }
        Start-Sleep -Milliseconds 300
    }
    if ($ready) {
        Write-Host "[OK]   CAD Studio is ready! Opening window..."
        Open-CadStudioWindow $url
        Write-Host "[INFO] If no window opened automatically, open this link in your browser: $url"
    } else {
        Write-Warning "CAD Studio is taking longer than expected to respond at $healthUrl."
        Write-Host "[INFO] Try opening $url in your browser once you see the startup banner above."
    }
    Wait-Process -Id $proc.Id -ErrorAction SilentlyContinue
} finally {
    if ($proc -and -not $proc.HasExited) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    }
}
'@
Set-Content -LiteralPath (Join-Path $outDir "Start-CadStudio.ps1") -Value $launcher -Encoding UTF8

# One-click helper to create the "CAD Studio" Desktop shortcut with the custom icon
$shortcutScript = @'
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$launcher = Join-Path $here "Start-CadStudio.ps1"
$icon = Join-Path $here "cad-studio.ico"
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw "Start-CadStudio.ps1 not found in $here"
}
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "CAD Studio.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($lnkPath)
$shortcut.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File `"$launcher`""
$shortcut.WorkingDirectory = $here
$shortcut.Description = "Launch SolidFlow CAD Studio"
if (Test-Path -LiteralPath $icon -PathType Leaf) {
    $shortcut.IconLocation = "$icon,0"
} else {
    $shortcut.IconLocation = "$(Join-Path $here 'CadStudio.exe'),0"
}
$shortcut.Save()
Write-Host "Desktop shortcut created: $lnkPath"
Write-Host "Designers can now double-click 'CAD Studio' on the Desktop anytime."
'@
Set-Content -LiteralPath (Join-Path $outDir "Create-Desktop-Shortcut.ps1") -Value $shortcutScript -Encoding UTF8

# One-click designer PC setup: installs Node.js + codex-acp (pinned) if missing,
# checks SolidWorks/SolidCraft/.env, and creates the Desktop shortcut.
$setupScript = @'
param(
    [switch]$SkipShortcut,
    [string]$CodexAcpVersion = "2.13.0"
)
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
Write-Host ""
Write-Host "=== SolidFlow CAD Studio - Designer PC Setup ==="
Write-Host "Folder: $here"
Write-Host ""

function Refresh-SessionPath {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = ($machine, $user | Where-Object { $_ }) -join ";"
}

# 1. Node.js (required for Codex ACP)
$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if (-not $nodeCmd) {
    Write-Host "[1/5] Node.js not found. Installing Node.js LTS via winget..."
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) {
        Write-Warning "winget is not available. Please install Node.js LTS manually from https://nodejs.org and re-run this script."
    } else {
        & winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements
        Refresh-SessionPath
        $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    }
}
$nodeOk = [bool]$nodeCmd
if ($nodeOk) {
    Write-Host "[OK]   Node.js: $(& node --version)"
} else {
    Write-Warning "[MISS] Node.js is still not installed."
}

# 2. @agentclientprotocol/codex-acp (pinned verified version)
$codexCmd = Get-Command codex-acp.cmd -ErrorAction SilentlyContinue
if (-not $codexCmd) { $codexCmd = Get-Command codex-acp -ErrorAction SilentlyContinue }
if (-not $codexCmd -and $env:APPDATA) {
    $cand = Join-Path $env:APPDATA "npm\codex-acp.cmd"
    if (Test-Path -LiteralPath $cand -PathType Leaf) { $codexCmd = Get-Item -LiteralPath $cand }
}
if (-not $codexCmd -and $nodeOk) {
    Write-Host "[2/5] Installing @agentclientprotocol/codex-acp@$CodexAcpVersion ..."
    $npmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $npmCmd) { $npmCmd = Get-Command npm -ErrorAction SilentlyContinue }
    if ($npmCmd) {
        & $npmCmd.Source install -g "@agentclientprotocol/codex-acp@$CodexAcpVersion"
        Refresh-SessionPath
        $codexCmd = Get-Command codex-acp.cmd -ErrorAction SilentlyContinue
        if (-not $codexCmd -and $env:APPDATA) {
            $cand = Join-Path $env:APPDATA "npm\codex-acp.cmd"
            if (Test-Path -LiteralPath $cand -PathType Leaf) { $codexCmd = Get-Item -LiteralPath $cand }
        }
    }
}
$codexOk = [bool]$codexCmd
if ($codexOk) {
    Write-Host "[OK]   codex-acp ready (sign in to your Codex account if prompted on first build)."
} else {
    Write-Warning "[MISS] codex-acp not installed. Run: npm install -g @agentclientprotocol/codex-acp@$CodexAcpVersion"
}

# 3. SolidWorks (primary CAD engine - supports 2026, 2027, and earlier via COM + Program Files)
$swFound = $null
$swVer = ""
if ($env:SOLIDWORKS_EXE -and (Test-Path -LiteralPath $env:SOLIDWORKS_EXE -PathType Leaf)) {
    $swFound = $env:SOLIDWORKS_EXE
}
if (-not $swFound) {
    $progMap = @(
        @{ ProgId = "SldWorks.Application"; Year = "" },
        @{ ProgId = "SldWorks.Application.35"; Year = "2027" },
        @{ ProgId = "SldWorks.Application.34"; Year = "2026" },
        @{ ProgId = "SldWorks.Application.33"; Year = "2025" },
        @{ ProgId = "SldWorks.Application.32"; Year = "2024" }
    )
    foreach ($entry in $progMap) {
        try {
            $clsid = (Get-ItemProperty -Path "Registry::HKEY_CLASSES_ROOT\$($entry.ProgId)\CLSID" -ErrorAction Stop)."(default)"
            if (-not $clsid) { continue }
            $rawSrv = [string](Get-ItemProperty -Path "Registry::HKEY_CLASSES_ROOT\CLSID\$clsid\LocalServer32" -ErrorAction Stop)."(default)"
            if ($rawSrv -match '^"([^"]+)"') { $cand = $Matches[1] }
            elseif ($rawSrv -match '^(.*?sldworks\.exe)') { $cand = $Matches[1].Trim() }
            else { $cand = ($rawSrv -split '\s+')[0] }
            if ($cand -and (Test-Path -LiteralPath $cand -PathType Leaf)) {
                $swFound = $cand
                $swVer = $entry.Year
                break
            }
        } catch {}
    }
}
if (-not $swFound) {
    foreach ($envName in @("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")) {
        $base = [Environment]::GetEnvironmentVariable($envName)
        if (-not $base) { continue }
        $hit = Get-ChildItem -Path $base -Filter "SLDWORKS.exe" -Recurse -Depth 4 -ErrorAction SilentlyContinue |
            Sort-Object { if ($_.FullName -match '(20\d{2})') { [int]$Matches[1] } else { 0 } } -Descending |
            Select-Object -First 1
        if ($hit) { $swFound = $hit.FullName; break }
    }
}
if ($swFound) {
    if (-not $swVer -and $swFound -match '(20\d{2})') { $swVer = $Matches[1] }
    $label = if ($swVer) { "SolidWorks $swVer" } else { "SolidWorks" }
    Write-Host "[OK]   $label found: $swFound"
} else {
    Write-Warning "[NOTE] SolidWorks was not auto-detected in COM registry or Program Files."
}

# 4. SolidCraft CLI (backup CAD engine)
$scFound = $null
if ($env:SOLIDCRAFT_CLI -and (Test-Path -LiteralPath $env:SOLIDCRAFT_CLI -PathType Leaf)) {
    $scFound = $env:SOLIDCRAFT_CLI
} else {
    $scCmd = Get-Command solidcraft-cli -ErrorAction SilentlyContinue
    if ($scCmd) { $scFound = $scCmd.Source }
    elseif (Test-Path -LiteralPath "C:\Program Files\SolidCraft\solidcraft-cli.exe" -PathType Leaf) {
        $scFound = "C:\Program Files\SolidCraft\solidcraft-cli.exe"
    }
}
if ($scFound) {
    Write-Host "[OK]   SolidCraft CLI (backup) found: $scFound"
} else {
    Write-Warning "[NOTE] SolidCraft CLI (backup) not installed. Install SolidCraft later if backup engine is needed."
}

# 5. .env file + Desktop shortcut
$envOk = Test-Path -LiteralPath (Join-Path $here ".env") -PathType Leaf
if ($envOk) {
    Write-Host "[OK]   .env file found."
} else {
    Write-Warning "[MISS] Copy your team .env file separately into: $here\.env"
}

if (-not $SkipShortcut) {
    $scScript = Join-Path $here "Create-Desktop-Shortcut.ps1"
    if (Test-Path -LiteralPath $scScript -PathType Leaf) {
        & $scScript
    }
}

Write-Host ""
if ($nodeOk -and $codexOk -and $envOk) {
    Write-Host "Setup complete! Double-click 'CAD Studio' on your Desktop to launch."
} else {
    Write-Host "Setup finished with items noted above. Fix any [MISS] lines, then launch 'CAD Studio'."
}
Write-Host ""
'@
Set-Content -LiteralPath (Join-Path $outDir "Setup-Designer-PC.ps1") -Value $setupScript -Encoding UTF8

Write-Host ""
Write-Host "==> Build complete: $outDir"
Write-Host "Distribute the whole '$name' folder (onedir)."
Write-Host "Prereqs on target machine: SolidCraft CLI and/or SolidWorks installed; API key env vars."
