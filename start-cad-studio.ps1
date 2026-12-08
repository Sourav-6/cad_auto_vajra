# Starts CAD Studio and opens it in your default browser.
$ErrorActionPreference = 'Stop'
$project = $PSScriptRoot
$server = Join-Path $project 'frontend\server.py'
if (-not (Test-Path -LiteralPath $server -PathType Leaf)) {
    throw 'CAD Studio server.py was not found.'
}

function Test-LocalPortAvailable([int]$Port) {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    try {
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        $listener.Stop()
    }
}

$port = 8080
while ($port -le 8090 -and -not (Test-LocalPortAvailable $port)) {
    $port++
}
if ($port -gt 8090) {
    throw 'No free local CAD Studio port was found from 8080 through 8090.'
}

$apiBaseUrl = if (-not [string]::IsNullOrWhiteSpace($env:API_BASE_URL)) { $env:API_BASE_URL } else { $env:OPENAI_BASE_URL }
$apiModel = if (-not [string]::IsNullOrWhiteSpace($env:API_MODEL)) { $env:API_MODEL } else { $env:OPENAI_CAD_MODEL }
if (-not [string]::IsNullOrWhiteSpace($apiBaseUrl)) {
    Write-Host "API endpoint: $apiBaseUrl"
}
if (-not [string]::IsNullOrWhiteSpace($apiModel)) {
    Write-Host "API model: $apiModel"
}
$env:CAD_STUDIO_PORT = [string]$port
$url = "http://127.0.0.1:$port"

# Open the studio in the default browser in the background, as soon as the server responds,
# so the console stays free for the server process and for Ctrl+C.
$browserJob = Start-Job -ArgumentList $url -ScriptBlock {
    param($Url)
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        try {
            Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2 | Out-Null
            Start-Process $Url
            return
        } catch {
            Start-Sleep -Milliseconds 250
        }
    }
}

try {
    Write-Host "CAD Studio: $url"
    Write-Host 'Opening it in your default browser...'
    Write-Host 'Keep this window open while using the CAD agent. Press Ctrl+C to stop.'
    & python $server
} finally {
    Stop-Job -Job $browserJob -ErrorAction SilentlyContinue
    Remove-Job -Job $browserJob -Force -ErrorAction SilentlyContinue
    Remove-Item Env:CAD_STUDIO_PORT -ErrorAction SilentlyContinue
}
