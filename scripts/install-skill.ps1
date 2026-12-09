<#
.SYNOPSIS
  Copies the `orchestrate` skill to your user skills folder (~/.claude/skills/orchestrate). Dry run unless -Apply.
  Never overwrites an existing skill and never edits Claude settings.
#>
[CmdletBinding()]
param([switch]$Apply)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
$Src = Join-Path $Repo "skills\orchestrate"
$Dst = Join-Path $env:USERPROFILE ".claude\skills\orchestrate"
Write-Host "Source:      $Src"
Write-Host "Destination: $Dst"
if (Test-Path $Dst) { Write-Error "Destination exists; not overwriting. Remove it first if you want to reinstall." }
if (-not $Apply) { Write-Host "Dry run only. Re-run with -Apply."; return }
New-Item -ItemType Directory -Force (Split-Path -Parent $Dst) | Out-Null
Copy-Item -Recurse $Src $Dst
Write-Host "Installed. Remove with: Remove-Item -Recurse '$Dst'"
