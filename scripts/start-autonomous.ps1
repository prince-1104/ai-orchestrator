<#
.SYNOPSIS
  OPERATOR launcher: grants one autonomous session (typed confirmation), runs Claude Code in Auto mode in the
  repository, and revokes the session when Claude exits.

.EXAMPLE
  .\scripts\start-autonomous.ps1 -Repo C:\work\app -Minutes 60 -Providers cursor,antigravity -AnalysisOnly -AnalysisBudget 4

.EXAMPLE
  .\scripts\start-autonomous.ps1 -Repo C:\work\app -Minutes 90 -Providers cursor,antigravity -Tasks feat-login `
      -Budget 6 -AllowPaths 'src/**','tests/**' -Profiles app-unit -Concurrency 2 -DevBranch ai-dev/login
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory)][string]$Repo,
  [Parameter(Mandatory)][int]$Minutes,
  [Parameter(Mandatory)][ValidateSet("cursor", "antigravity")][string[]]$Providers,
  [string[]]$Tasks = @(),
  [int]$Budget = 0,
  [int]$AnalysisBudget = 2,
  [string[]]$AllowPaths = @(),
  [string[]]$ProtectPaths = @(),
  [string[]]$Profiles = @(),
  [ValidateRange(1, 2)][int]$Concurrency = 1,
  [ValidateRange(0, 1)][int]$Corrections = 1,
  [string]$DevBranch = "",
  [switch]$AnalysisOnly,
  [switch]$NoLaunch
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root ".venv-mcp\Scripts\python.exe"
$RepoPath = (Resolve-Path -LiteralPath $Repo).Path

$cli = @("-m", "orchestrator", "mcp-auth", "autonomous", "--workspace", $RepoPath, "--minutes", $Minutes,
         "--analysis-budget", $AnalysisBudget)
foreach ($p in $Providers) { $cli += @("--provider", $p) }
foreach ($t in $Tasks) { $cli += @("--task-id", $t) }
if ($AnalysisOnly) { $cli += "--analysis-only" }
else {
  $cli += @("--budget", $Budget, "--concurrency", $Concurrency, "--corrections", $Corrections)
  foreach ($a in $AllowPaths) { $cli += @("--allow-path", $a) }
  foreach ($a in $ProtectPaths) { $cli += @("--protect-path", $a) }
  foreach ($a in $Profiles) { $cli += @("--profile", $a) }
}
if ($DevBranch) { $cli += @("--dev-branch", $DevBranch) }

# The guard removes API billing overrides from this process; the caller's shell gets them back at exit.
$Saved = @{}
Get-ChildItem Env: | Where-Object { $_.Name -match '^(ANTHROPIC_|CLAUDE_CODE_USE_)' } |
  ForEach-Object { $Saved[$_.Name] = $_.Value }
try {
  # Verified before any session is granted, so a refusal leaves no authority behind.
  & (Join-Path $PSScriptRoot "check-claude-auth.ps1") -Directory $RepoPath

  Push-Location $Root
  try {
    & $Py @cli
    if ($LASTEXITCODE -ne 0) { throw "No session was granted; Claude was not started." }
  } finally { Pop-Location }
  if ($NoLaunch) { return }

  Push-Location $RepoPath
  try {
    & claude --settings (Join-Path $Root "config\claude-autonomous-session.json") --permission-mode auto
  } finally {
    Pop-Location
    Push-Location $Root
    & $Py -m orchestrator mcp-auth revoke
    & $Py -m orchestrator mcp-auth revoke-write
    Pop-Location
  }
} finally {
  foreach ($name in $Saved.Keys) { Set-Item -LiteralPath "Env:$name" -Value $Saved[$name] }
}
