<#
.SYNOPSIS
  Registers (or unregisters) the ai-orchestrator MCP server with Claude Code. Dry-run unless -Apply.

.DESCRIPTION
  * Uses Claude Code's native `claude mcp add|remove|get` (flags are verified against the installed version).
  * Absolute paths only: the isolated interpreter and the launcher script. Works from any project.
  * Default scope is `local` (this project, private to you) for validation. `-Scope user` registers it for
    every project: do that only after validating, and only with your approval.
  * Never overwrites an existing server of the same name, never edits other MCP servers, never writes
    permission rules or settings. Before any change it copies ~/.claude.json to a timestamped backup.
  * Registration does NOT grant tool permissions: Claude Code still asks before each MCP tool call unless
    you add allow rules yourself. Do not allow delegate_task without review.

.PARAMETER Apply       Actually run the change (default: print what would happen).
.PARAMETER Scope       local (default) | user | project. `project` writes .mcp.json into the project and is
                       not recommended (it would be committed to that repository).
.PARAMETER ProjectDir  The project the local-scope registration belongs to (default: this repo).
.PARAMETER Unregister  Remove the registration instead (also backed up first).
.PARAMETER Name        Server name (default: ai-orchestrator).

.EXAMPLE
  .\scripts\register-mcp.ps1                                   # dry run, local scope
  .\scripts\register-mcp.ps1 -Apply                            # local scope, this repo
  .\scripts\register-mcp.ps1 -Apply -ProjectDir C:\work\myapp  # local scope for another project
  .\scripts\register-mcp.ps1 -Apply -Scope user                # global (after approval)
  .\scripts\register-mcp.ps1 -Apply -Unregister -Scope local   # rollback
#>
[CmdletBinding()]
param(
  [switch]$Apply,
  [ValidateSet("local", "user", "project")][string]$Scope = "local",
  [string]$ProjectDir = "",
  [switch]$Unregister,
  [string]$Name = "ai-orchestrator"
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Repo ".venv-mcp\Scripts\python.exe"
$Launcher = Join-Path $Repo "scripts\orchestrator_mcp.py"
if (-not $ProjectDir) { $ProjectDir = $Repo }
$ProjectDir = (Resolve-Path $ProjectDir).Path

$claude = Get-Command claude -ErrorAction SilentlyContinue
if (-not $claude) { Write-Error "claude CLI not found on PATH." }
Write-Host ("Claude Code: " + (& claude --version))

# Discover supported flags from the installed version instead of assuming them.
$addHelp = (& claude mcp add --help) -join "`n"
foreach ($flag in "--scope", "--transport") {
  if ($addHelp -notmatch [regex]::Escape($flag)) { Write-Error "installed 'claude mcp add' lacks $flag; update this script." }
}
if ($addHelp -notmatch "local, user, or project") { Write-Warning "scope names may have changed; check 'claude mcp add --help'." }

if (-not $Unregister) {
  if (-not (Test-Path $Py)) { Write-Error "Isolated interpreter missing: $Py. Run scripts\setup-mcp-env.ps1 first." }
  if (-not (Test-Path $Launcher)) { Write-Error "Launcher missing: $Launcher" }
  & $Py $Launcher --check
  if ($LASTEXITCODE -ne 0) { Write-Error "server configuration check failed; not registering." }
}

if ($Unregister) {
  $cmd = @("mcp", "remove", $Name, "--scope", $Scope)
} else {
  $cmd = @("mcp", "add", "--scope", $Scope, "--transport", "stdio", $Name, "--", $Py, $Launcher)
}
Write-Host ("Working directory (decides which project a 'local' registration belongs to): " + $ProjectDir)
Write-Host ("Command: claude " + ($cmd -join " "))

if (-not $Apply) { Write-Host "Dry run only. Re-run with -Apply to execute."; return }

# Never overwrite or clobber: refuse if the name already exists when adding.
Push-Location $ProjectDir
try {
  if (-not $Unregister) {
    # A missing server makes `claude mcp get` write to stderr and exit non-zero; that is the expected answer here.
    $prevPref = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    $null = & claude mcp get $Name 2>$null
    $exists = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prevPref
    if ($exists) { Write-Error "An MCP server named '$Name' already exists. Unregister it first (-Unregister) or pick another -Name." }
  }
  $cfg = Join-Path $env:USERPROFILE ".claude.json"
  if (Test-Path $cfg) {
    $backup = "$cfg.bak-" + (Get-Date -Format "yyyyMMdd-HHmmss")
    Copy-Item $cfg $backup
    Write-Host "Backed up $cfg -> $backup"
  }
  & claude @cmd
  if ($LASTEXITCODE -ne 0) { Write-Error "claude mcp command failed (exit $LASTEXITCODE). Restore from the backup if needed." }
  $ErrorActionPreference = "Continue"
  & claude mcp get $Name
} finally { Pop-Location }
Write-Host "Done. Rollback: .\scripts\register-mcp.ps1 -Apply -Unregister -Scope $Scope -ProjectDir `"$ProjectDir`""
