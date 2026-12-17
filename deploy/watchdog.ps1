# KAVACH host watchdog (Windows). Keeps the live link up for the demo.
#
# Starts the launcher (kavach.tools.serve), then every 30 s:
#   - local check  http://127.0.0.1:4173/kavach/health: after 3 misses in a row, it kills the launcher tree and
#     anything left on ports 8080/4173, then starts the launcher again;
#   - public check https://<host>/kavach/health: when the local check passes but the public one misses 3 times,
#     it re-opens the Tailscale Funnel.
# Log: data\logs\watchdog.log.  Stop: Ctrl+C in its window, then close the launcher window.
#
#   powershell -ExecutionPolicy Bypass -File deploy\watchdog.ps1 -PublicUrl https://kavach.tail51db02.ts.net

param(
    [string]$PublicUrl = "https://kavach.tail51db02.ts.net",
    [int]$IntervalSeconds = 30,
    [int]$MaxMisses = 3
)

$ErrorActionPreference = "Continue"
$Repo = Split-Path -Parent $PSScriptRoot
$LogDir = Join-Path $Repo "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "watchdog.log"
$Tailscale = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $Tailscale) { $Tailscale = "C:\Program Files\Tailscale\tailscale.exe" }

function Write-Log([string]$Text) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Text
    Write-Host $line
    Add-Content -Path $Log -Value $line
}

function Test-Health([string]$Url) {
    try {
        $reply = Invoke-WebRequest -Uri "$Url/kavach/health" -UseBasicParsing -TimeoutSec 10
        return $reply.StatusCode -eq 200
    } catch { return $false }
}

function Stop-Kavach([System.Diagnostics.Process]$Launcher) {
    if ($Launcher -and -not $Launcher.HasExited) { taskkill /T /F /PID $Launcher.Id | Out-Null }
    foreach ($port in 8080, 4173) {
        Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
            ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
    }
    Start-Sleep -Seconds 3
}

function Start-Kavach {
    Write-Log "starting the launcher"
    # --skip-build: the web app was built by the first manual run; a rebuild during the demo only adds risk.
    return Start-Process -FilePath "uv" -ArgumentList "run", "python", "-m", "kavach.tools.serve", "--skip-build" `
        -WorkingDirectory $Repo -PassThru
}

$launcher = Start-Kavach
$localMisses = 0
$publicMisses = 0
Start-Sleep -Seconds 60  # first start: server, web app, forecaster warm-up and funnel

while ($true) {
    if (Test-Health "http://127.0.0.1:4173") {
        $localMisses = 0
        if (Test-Health $PublicUrl) {
            $publicMisses = 0
        } else {
            $publicMisses++
            Write-Log "public check missed ($publicMisses/$MaxMisses)"
            if ($publicMisses -ge $MaxMisses) {
                Write-Log "re-opening the Tailscale Funnel"
                & $Tailscale funnel reset | Out-Null
                & $Tailscale funnel --bg 4173 | Out-Null
                $publicMisses = 0
            }
        }
    } else {
        $localMisses++
        Write-Log "local check missed ($localMisses/$MaxMisses)"
        if ($localMisses -ge $MaxMisses) {
            Write-Log "restarting KAVACH"
            Stop-Kavach $launcher
            $launcher = Start-Kavach
            $localMisses = 0
            $publicMisses = 0
            Start-Sleep -Seconds 60
        }
    }
    Start-Sleep -Seconds $IntervalSeconds
}
