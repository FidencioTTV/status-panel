# Opens the Status Panel on the second monitor, unless one is already open.
# Native WebView2 host: starts StatusPanelHost.exe when it has been built; otherwise falls back
# to the previous Chrome --app= launch unchanged. Placement: 2560,-427, size 380x980, topmost.
# The window title stays exactly "twitch.tv/fidencio - Status Panel" (em dash), so the existing
# "already open" check and the watcher keep working for both the native host and Chrome.
$ErrorActionPreference = "Stop"
Add-Type @"
using System;
using System.Text;
using System.Runtime.InteropServices;
public class PanelOpen {
  public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc lpEnumFunc, IntPtr lParam);
  [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
  [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr hWnd, int nIndex);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
  [DllImport("user32.dll")] public static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint dwFlags);
  [DllImport("user32.dll", CharSet=CharSet.Auto)] public static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO lpmi);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }
  [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Auto)] public struct MONITORINFO {
    public int cbSize; public RECT rcMonitor; public RECT rcWork; public uint dwFlags;
  }
}
"@
function Get-Panels {
  $list = New-Object System.Collections.Generic.List[object]
  $cb = [PanelOpen+EnumProc]{
    param($h, $l)
    if (-not [PanelOpen]::IsWindowVisible($h)) { return $true }
    $sb = New-Object System.Text.StringBuilder 512
    [void][PanelOpen]::GetWindowText($h, $sb, $sb.Capacity)
    if ($sb.ToString() -eq "twitch.tv/fidencio — Status Panel") {
      $r = New-Object PanelOpen+RECT
      [void][PanelOpen]::GetWindowRect($h, [ref]$r)
      $ex = [PanelOpen]::GetWindowLong($h, -20)
      [uint32]$wpid = 0
      [void][PanelOpen]::GetWindowThreadProcessId($h, [ref]$wpid)
      $pname = ""
      try { $pname = (Get-Process -Id $wpid -ErrorAction Stop).ProcessName } catch {}
      $mon = [PanelOpen]::MonitorFromWindow($h, 2)
      $mi = New-Object PanelOpen+MONITORINFO
      $mi.cbSize = [Runtime.InteropServices.Marshal]::SizeOf($mi)
      [void][PanelOpen]::GetMonitorInfo($mon, [ref]$mi)
      $list.Add([pscustomobject]@{
        Left=$r.Left; Top=$r.Top; Right=$r.Right; Bottom=$r.Bottom
        Topmost=(($ex -band 0x8) -ne 0); Primary=[int]$mi.dwFlags; Process=$pname
        MonLeft=$mi.rcMonitor.Left; MonTop=$mi.rcMonitor.Top; MonRight=$mi.rcMonitor.Right; MonBottom=$mi.rcMonitor.Bottom
      })
    }
    return $true
  }
  [void][PanelOpen]::EnumWindows($cb, [IntPtr]::Zero)
  return $list
}
$panelDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$log = Join-Path $panelDir "open-with-grok-bot.log"
function Write-Log($msg) { "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg" | Add-Content -Path $log }

$existing = @(Get-Panels)
if ($existing.Count -ge 1) {
  Write-Log "panel already open count=$($existing.Count); not opening another"
  Write-Output "already_open=$($existing.Count)"
  exit 0
}

try { $null = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:8765/api/health" } catch { & powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File (Join-Path $panelDir "start-panel-server.ps1") | Out-Null; Start-Sleep -Seconds 2 }

$hostExe = Join-Path $panelDir "host\StatusPanelHost.exe"
if (Test-Path -LiteralPath $hostExe) {
  # Native host: own top-level window, Windows 11 DWM title bar, places itself at 2560,-427 380x980 topmost.
  Start-Process -FilePath $hostExe -ArgumentList @("--port", "8765", "--x", "2560", "--y", "-427") -WorkingDirectory (Split-Path -Parent $hostExe)
  $mode = "native-host"
} else {
  $chrome = "C:\Program Files\Google\Chrome\Application\chrome.exe"
  $profile = Join-Path $panelDir "chrome-profile"
  $url = "http://127.0.0.1:8765/panel.html"
  Start-Process -FilePath $chrome -ArgumentList @(
    "--user-data-dir=$profile",
    "--app=$url",
    "--window-position=2560,-427",
    "--window-size=380,980",
    "--no-first-run",
    "--no-default-browser-check"
  )
  $mode = "chrome-app"
}
$opened = @()
for ($i = 0; $i -lt 40; $i++) {
  Start-Sleep -Milliseconds 250
  $opened = @(Get-Panels)
  if ($opened.Count -ge 1) { break }
}
if ($opened.Count -lt 1) {
  Write-Log "panel window did not appear ($mode)"
  Write-Output "opened=0 mode=$mode"
  exit 1
}
if ($mode -eq "chrome-app") {
  # Chrome fallback only: place + topmost, as before. The native host places itself.
  $place = [PanelOpen+EnumProc]{
    param($h, $l)
    if (-not [PanelOpen]::IsWindowVisible($h)) { return $true }
    $sb = New-Object System.Text.StringBuilder 512
    [void][PanelOpen]::GetWindowText($h, $sb, $sb.Capacity)
    if ($sb.ToString() -eq "twitch.tv/fidencio — Status Panel") {
      [void][PanelOpen]::SetWindowPos($h, [IntPtr](-1), 2560, -427, 380, 980, 0x0040)
    }
    return $true
  }
  [void][PanelOpen]::EnumWindows($place, [IntPtr]::Zero)
  Start-Sleep -Milliseconds 400
}
$after = @(Get-Panels)
Write-Output "opened_count=$($after.Count) mode=$mode"
foreach ($a in $after) {
  $line = "mode=$mode process=$($a.Process) rect=$($a.Left),$($a.Top),$($a.Right),$($a.Bottom) size=$($a.Right-$a.Left)x$($a.Bottom-$a.Top) topmost=$($a.Topmost) primaryFlag=$($a.Primary) monitor=$($a.MonLeft),$($a.MonTop) to $($a.MonRight),$($a.MonBottom)"
  Write-Output $line
  Write-Log "opened $line"
}
