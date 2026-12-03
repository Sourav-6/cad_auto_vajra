# Starts CAD Studio with a key held only in this PowerShell process and its child server.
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

$secureKey = Read-Host -Prompt 'Paste your OpenAI API key (input is hidden)' -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
try {
    $plainKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    if ([string]::IsNullOrWhiteSpace($plainKey)) {
        throw 'An API key is required.'
    }
    $env:OPENAI_API_KEY = $plainKey
    $env:CAD_STUDIO_PORT = [string]$port
    Remove-Variable plainKey -ErrorAction SilentlyContinue
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    Remove-Variable secureKey -ErrorAction SilentlyContinue
}

try {
    Write-Host "CAD Studio: http://127.0.0.1:$port"
    Write-Host 'Keep this window open while using the CAD agent. Press Ctrl+C to stop.'
    & python $server
} finally {
    Remove-Item Env:OPENAI_API_KEY -ErrorAction SilentlyContinue
    Remove-Item Env:CAD_STUDIO_PORT -ErrorAction SilentlyContinue
}
