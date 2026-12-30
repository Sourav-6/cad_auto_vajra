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

function Read-DotEnvValue([string]$Path, [string]$Name) {
    # Mirrors frontend/studio/config.py:_load_dotenv_file parsing rules.
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    try {
        foreach ($raw in [System.IO.File]::ReadAllLines($Path)) {
            $line = $raw.Trim()
            if (-not $line -or $line.StartsWith('#') -or -not $line.Contains('=')) { continue }
            $idx = $line.IndexOf('=')
            $key = $line.Substring(0, $idx).Trim()
            if ($key.ToLowerInvariant().StartsWith('export ')) { $key = $key.Substring(7).Trim() }
            if ($key -ine $Name) { continue }
            $value = $line.Substring($idx + 1).Trim()
            if ($value.Length -gt 0 -and ($value[0] -eq '"' -or $value[0] -eq "'")) {
                $quote = $value[0]
                $end = $value.IndexOf($quote, 1)
                if ($end -gt 0) {
                    $tail = $value.Substring($end + 1).Trim()
                    if (-not $tail -or $tail.StartsWith('#')) {
                        $value = $value.Substring(1, $end - 1)
                    }
                }
            } else {
                $value = ($value -replace '\s+#.*$', '').Trim()
            }
            return $value
        }
    } catch {
        return $null
    }
    return $null
}

function Get-AppwriteEndpoint([string]$ProjectDir) {
    if (-not [string]::IsNullOrWhiteSpace($env:APPWRITE_ENDPOINT)) {
        return $env:APPWRITE_ENDPOINT.Trim()
    }
    foreach ($envFile in @((Join-Path $ProjectDir '.env'), (Join-Path $ProjectDir 'frontend\.env'))) {
        $value = Read-DotEnvValue -Path $envFile -Name 'APPWRITE_ENDPOINT'
        if (-not [string]::IsNullOrWhiteSpace($value)) { return $value }
    }
    return 'https://cloud.appwrite.io/v1'
}

function Invoke-PythonTlsCheck([string]$PythonExe, [string]$HostName, [int]$Port) {
    # Returns 'ok', 'cert_error', or 'unreachable'. Uses Python's OpenSSL trust store (same as server).
    $code = @'
import os, socket, ssl, sys
host, port = sys.argv[1], int(sys.argv[2])
ctx = ssl.create_default_context()
bundle = (os.environ.get('APPWRITE_CA_FILE') or os.environ.get('APPWRITE_CA_BUNDLE') or '').strip()
if bundle:
    ctx.load_verify_locations(cafile=bundle)
with socket.create_connection((host, port), timeout=8) as raw:
    with ctx.wrap_socket(raw, server_hostname=host):
        pass
'@
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $PythonExe
    $psi.Arguments = '-c "' + ($code -replace '"', '\"') + '" ' + $HostName + ' ' + $Port
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    $p = [System.Diagnostics.Process]::Start($psi)
    try {
        $stderr = $p.StandardError.ReadToEnd()
        $null = $p.StandardOutput.ReadToEnd()
        if (-not $p.WaitForExit(15000)) {
            try { $p.Kill() } catch {}
            return 'unreachable'
        }
        if ($p.ExitCode -eq 0) { return 'ok' }
        if ($stderr -match 'CERTIFICATE_VERIFY_FAILED|SSLCertVerificationError') { return 'cert_error' }
        return 'unreachable'
    } finally {
        $p.Dispose()
    }
}

function Invoke-WindowsTlsChainWarmup([string]$HostName, [int]$Port) {
    # Windows SChannel/CryptoAPI fetches missing AIA intermediates and materializes trusted root CAs
    # from the Windows auto-root-update catalog into the ROOT store that Python/OpenSSL reads.
    $derList = New-Object System.Collections.Generic.List[byte[]]
    $tcp = $null
    $ssl = $null
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $iar = $tcp.BeginConnect($HostName, $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne(8000)) { return ,$derList.ToArray() }
        $tcp.EndConnect($iar)
        $stream = $tcp.GetStream()
        $stream.ReadTimeout = 8000
        $stream.WriteTimeout = 8000
        $ssl = New-Object System.Net.Security.SslStream($stream, $false, { param($s, $c, $ch, $e) return $true })
        $ssl.AuthenticateAsClient($HostName)
        $leaf = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($ssl.RemoteCertificate)
        $chain = New-Object System.Security.Cryptography.X509Certificates.X509Chain
        $chain.ChainPolicy.RevocationMode = [System.Security.Cryptography.X509Certificates.X509RevocationMode]::NoCheck
        $chain.ChainPolicy.UrlRetrievalTimeout = [TimeSpan]::FromSeconds(8)
        $null = $chain.Build($leaf)
        foreach ($element in $chain.ChainElements) {
            $derList.Add($element.Certificate.RawData)
        }
    } catch {
        # Best-effort warm-up; fall back to CA bundle or normal server error reporting.
    } finally {
        if ($ssl) { $ssl.Dispose() }
        if ($tcp) { $tcp.Close() }
    }
    return ,$derList.ToArray()
}

function ConvertTo-PemCertificate([byte[]]$DerBytes) {
    $b64 = [Convert]::ToBase64String($DerBytes)
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.AppendLine('-----BEGIN CERTIFICATE-----')
    for ($i = 0; $i -lt $b64.Length; $i += 64) {
        $len = [Math]::Min(64, $b64.Length - $i)
        [void]$sb.AppendLine($b64.Substring($i, $len))
    }
    [void]$sb.AppendLine('-----END CERTIFICATE-----')
    return $sb.ToString()
}

function Write-AppwriteCaBundle([string]$BundlePath, [byte[][]]$ChainCertDers) {
    $seen = @{}
    $parts = New-Object System.Collections.Generic.List[string]

    # Preserve any user-supplied CA bundle.
    $userBundle = if (-not [string]::IsNullOrWhiteSpace($env:APPWRITE_CA_FILE)) { $env:APPWRITE_CA_FILE } else { $env:APPWRITE_CA_BUNDLE }
    if ($userBundle -and (Test-Path -LiteralPath $userBundle -PathType Leaf)) {
        $parts.Add(([System.IO.File]::ReadAllText($userBundle).Trim()) + "`n")
    }

    foreach ($scope in @('LocalMachine', 'CurrentUser')) {
        $store = New-Object System.Security.Cryptography.X509Certificates.X509Store('Root', [System.Security.Cryptography.X509Certificates.StoreLocation]::$scope)
        try {
            $store.Open([System.Security.Cryptography.X509Certificates.OpenFlags]::ReadOnly)
            foreach ($cert in $store.Certificates) {
                if (-not $seen.ContainsKey($cert.Thumbprint)) {
                    $seen[$cert.Thumbprint] = $true
                    $parts.Add((ConvertTo-PemCertificate $cert.RawData))
                }
            }
        } catch {
            # Reading one root store scope may fail without rights; the other scope is sufficient.
        } finally {
            $store.Close()
        }
    }

    foreach ($der in $ChainCertDers) {
        $cert = [System.Security.Cryptography.X509Certificates.X509Certificate2]::new($der)
        if (-not $seen.ContainsKey($cert.Thumbprint)) {
            $seen[$cert.Thumbprint] = $true
            $parts.Add((ConvertTo-PemCertificate $cert.RawData))
        }
    }

    $dir = Split-Path -Parent $BundlePath
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    [System.IO.File]::WriteAllText($BundlePath, ($parts -join "`n"))
}

function Ensure-AppwriteTlsTrust([string]$ProjectDir) {
    # Python's OpenSSL does not do Windows automatic root updates, so a freshly rotated Appwrite
    # certificate can fail CERTIFICATE_VERIFY_FAILED even when browsers work. Fix trust without
    # ever disabling TLS verification.
    $insecure = "$env:APPWRITE_TLS_INSECURE".Trim().ToLowerInvariant()
    if ($insecure -in @('1', 'true', 'yes', 'on')) { return }
    if ([string]::IsNullOrWhiteSpace($env:APPWRITE_PROJECT_ID)) {
        $projectId = Read-DotEnvValue -Path (Join-Path $ProjectDir '.env') -Name 'APPWRITE_PROJECT_ID'
        if ([string]::IsNullOrWhiteSpace($projectId)) { return }
    }

    try {
        $uri = [Uri](Get-AppwriteEndpoint $ProjectDir)
    } catch {
        return
    }
    if ($uri.Scheme -ne 'https') { return }

    $hostName = $uri.Host
    $port = if ($uri.Port -gt 0) { $uri.Port } else { 443 }
    $pythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $pythonExe) { return }

    $status = Invoke-PythonTlsCheck $pythonExe $hostName $port
    if ($status -ne 'cert_error') { return }

    $chainDers = Invoke-WindowsTlsChainWarmup $hostName $port
    $status = Invoke-PythonTlsCheck $pythonExe $hostName $port
    if ($status -eq 'ok') {
        Write-Host 'Appwrite TLS trust refreshed from Windows root store.'
        return
    }

    if ($status -eq 'cert_error') {
        $bundlePath = Join-Path $ProjectDir 'output\data\appwrite-ca-bundle.pem'
        try {
            Write-AppwriteCaBundle $bundlePath $chainDers
            $env:APPWRITE_CA_FILE = $bundlePath
            $script:launcherSetAppwriteCaFile = $true
            $status = Invoke-PythonTlsCheck $pythonExe $hostName $port
            if ($status -eq 'ok') {
                Write-Host "Appwrite TLS trust configured via CA bundle ($bundlePath)."
                return
            }
        } catch {
            Write-Warning "Could not write Appwrite CA bundle: $($_.Exception.Message)"
        }
    }

    Write-Warning "Appwrite TLS certificate verification is still failing for $hostName. " +
        'Install the issuing CA in the Windows Trusted Root store or set APPWRITE_CA_FILE to a PEM CA bundle. ' +
        'For local troubleshooting only, APPWRITE_TLS_INSECURE=1 disables verification.'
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

$script:launcherSetAppwriteCaFile = $false
$previousCaFile = $env:APPWRITE_CA_FILE
Ensure-AppwriteTlsTrust $project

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
    if ($script:launcherSetAppwriteCaFile) {
        if ([string]::IsNullOrEmpty($previousCaFile)) {
            Remove-Item Env:APPWRITE_CA_FILE -ErrorAction SilentlyContinue
        } else {
            $env:APPWRITE_CA_FILE = $previousCaFile
        }
    }
}
