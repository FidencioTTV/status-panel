# Builds StatusPanelHost.exe with the .NET Framework 4.x C# compiler that ships with Windows.
# No .NET SDK, no NuGet restore, no downloads.
# Output: StatusPanelHost.exe in this host folder (+ WebView2 DLLs beside it). Pass -OutDir to build elsewhere.
param([string]$OutDir = "")
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $OutDir) { $OutDir = $here }
$csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path -LiteralPath $csc)) { Write-Output "csc.exe not found: $csc"; exit 1 }
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Path $OutDir | Out-Null }
$lib = Join-Path $here "lib"
$out = Join-Path $OutDir "StatusPanelHost.exe"
& $csc /nologo /target:winexe /optimize+ /platform:x64 /out:"$out" `
  /win32icon:"$(Join-Path $here 'twitch.ico')" /win32manifest:"$(Join-Path $here 'StatusPanelHost.manifest')" `
  /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:System.Web.Extensions.dll `
  /r:"$(Join-Path $lib 'Microsoft.Web.WebView2.Core.dll')" /r:"$(Join-Path $lib 'Microsoft.Web.WebView2.WinForms.dll')" `
  "$(Join-Path $here 'HostProtocol.cs')" "$(Join-Path $here 'StatusPanelHost.cs')"
if ($LASTEXITCODE -ne 0) { Write-Output "build failed ($LASTEXITCODE)"; exit 1 }
foreach ($f in "Microsoft.Web.WebView2.Core.dll", "Microsoft.Web.WebView2.WinForms.dll", "WebView2Loader.dll") {
  Copy-Item -LiteralPath (Join-Path $lib $f) -Destination (Join-Path $OutDir $f) -Force
}
Get-ChildItem -LiteralPath $OutDir -File | Get-FileHash -Algorithm SHA256 | ForEach-Object { "{0}  {1}" -f $_.Hash.ToLower(), (Split-Path $_.Path -Leaf) }
