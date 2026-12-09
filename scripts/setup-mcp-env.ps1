<#
.SYNOPSIS
  Creates the isolated MCP runtime (.venv-mcp) for the ai-orchestrator MCP server.

.DESCRIPTION
  * Never touches system Python or application environments: everything goes into <repo>\.venv-mcp.
  * Installs the pinned dependencies from requirements-mcp.txt (mcp 2.3.0 and its locked dependency set).
  * Requires Python 3.10+ (mcp 2.3.0 declares Requires-Python >=3.10). Nothing is installed system-wide;
    if no suitable interpreter exists the script reports the prerequisite and stops.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\setup-mcp-env.ps1
  powershell -ExecutionPolicy Bypass -File scripts\setup-mcp-env.ps1 -Python "C:\Python312\python.exe"
#>
[CmdletBinding()]
param(
  [string]$Python = "",
  [switch]$Recreate
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Repo ".venv-mcp"
$VenvPython = Join-Path $Venv "Scripts\python.exe"
$Req = Join-Path $Repo "requirements-mcp.txt"

function Find-Python {
  if ($Python) { return $Python }
  foreach ($v in "3.12", "3.11", "3.10") {
    try {
      $p = & py "-$v" -c "import sys; print(sys.executable)" 2>$null
      if ($LASTEXITCODE -eq 0 -and $p) { return $p.Trim() }
    } catch { }
  }
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  return $null
}

$base = Find-Python
if (-not $base) {
  Write-Error "No Python 3.10+ interpreter found. Install one (not done automatically) and re-run, or pass -Python <path>."
}
$ver = & $base -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ([version]$ver -lt [version]"3.10") { Write-Error "Python $ver is too old; mcp 2.3.0 needs >= 3.10." }
Write-Host "Base interpreter: $base (Python $ver)"

if ((Test-Path $Venv) -and $Recreate) { Remove-Item -Recurse -Force $Venv }
if (-not (Test-Path $VenvPython)) {
  & $base -m venv $Venv
  if ($LASTEXITCODE -ne 0) { Write-Error "venv creation failed" }
}
& $VenvPython -m pip install --disable-pip-version-check -r $Req
if ($LASTEXITCODE -ne 0) { Write-Error "dependency installation failed" }

& $VenvPython -c "import mcp, importlib.metadata as m; print('mcp', m.version('mcp'))"
& $VenvPython (Join-Path $Repo "scripts\orchestrator_mcp.py") --check
if ($LASTEXITCODE -ne 0) { Write-Error "server configuration check failed" }
Write-Host "OK. Interpreter: $VenvPython"
