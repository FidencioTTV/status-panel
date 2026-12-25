# Starts the localhost-only status-panel review bridge.
# Serves this script's own folder on http://127.0.0.1:8765 only.
# The webhook secret lives outside the synced panel folder:
#   %LOCALAPPDATA%\status-panel-bridge\review-bridge.secret.json
# Nothing here changes panel files; it only runs panel_server.py.
$ErrorActionPreference = 'Stop'
$PanelDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Server    = Join-Path $PanelDir 'panel_server.py'
$ConfigDir = Join-Path $env:LOCALAPPDATA 'status-panel-bridge'
$Config    = Join-Path $ConfigDir 'review-bridge.secret.json'
$Port      = 8765
$Log       = Join-Path $ConfigDir 'panel-server.log'

if (-not (Test-Path -LiteralPath $Server)) { Write-Output "missing $Server"; exit 1 }
if (-not (Test-Path -LiteralPath $ConfigDir)) { New-Item -ItemType Directory -Path $ConfigDir | Out-Null }
if (-not (Test-Path -LiteralPath $Config)) { Write-Output "note: $Config not found; review actions stay unavailable until it exists" }

# Already running? Don't start a second copy.
$busy = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Where-Object { $_.LocalAddress -eq '127.0.0.1' }
if ($busy) { Write-Output "port $Port already listening; not starting another server"; exit 0 }

$python = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
if (-not $python) { Write-Output 'python not found'; exit 1 }

$argList = @("`"$Server`"", '--host', '127.0.0.1', '--port', "$Port", '--dir', "`"$PanelDir`"", '--config', "`"$Config`"")
Start-Process -FilePath $python -ArgumentList $argList -WorkingDirectory $PanelDir -WindowStyle Hidden -RedirectStandardOutput $Log -RedirectStandardError "$Log.err"
Start-Sleep -Seconds 2
try {
  $h = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 5
  Write-Output ("health ok bind={0} webhook_configured={1} auth_mode={2}" -f $h.bind, $h.webhook_configured, $h.auth_mode)
} catch {
  Write-Output "server did not answer /api/health; see $Log"
  exit 1
}
Write-Output "Fid's browser:   http://127.0.0.1:$Port/panel.html"
Write-Output "OBS (read-only): http://127.0.0.1:$Port/panel.html?readonly=1"
