<#
.SYNOPSIS
  Refuses to continue unless Claude Code, started from this process, would bill a Claude subscription.

.DESCRIPTION
  Removes API billing override variables from THIS process only (user, machine and other projects'
  credentials are untouched; no value is ever printed), then requires `claude auth status` to report a
  claude.ai subscription login. Anything else, including output that cannot be read, is refused.
#>
[CmdletBinding()]
param([string]$Directory = (Get-Location).Path)
$ErrorActionPreference = "Stop"

$Overrides = "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
             "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"
foreach ($name in $Overrides) {
  if (Test-Path -LiteralPath "Env:$name") {
    Remove-Item -LiteralPath "Env:$name"
    Write-Host "Removed $name from this session's environment."
  }
}

foreach ($file in ".claude\settings.json", ".claude\settings.local.json") {
  $path = Join-Path $Directory $file
  if ((Test-Path -LiteralPath $path) -and (Select-String -LiteralPath $path -Quiet -Pattern (($Overrides + "apiKeyHelper") -join "|"))) {
    throw "Refusing to launch: $path configures an API billing override."
  }
}

Push-Location -LiteralPath $Directory
try {
  $raw = & claude auth status
  $code = $LASTEXITCODE
} finally { Pop-Location }
$status = $null
try { $status = ($raw -join "`n") | ConvertFrom-Json } catch { }

if ($code -ne 0 -or $null -eq $status -or $status.loggedIn -ne $true -or $status.authMethod -cne "claude.ai" `
    -or $status.apiProvider -cne "firstParty" -or $status.apiKeySource -or -not $status.subscriptionType) {
  $seen = if ($status) { "loggedIn=$($status.loggedIn), authMethod=$($status.authMethod), apiKeySource=$($status.apiKeySource)" } else { "unreadable status" }
  throw "Refusing to launch: Claude subscription login not verified ($seen). Run 'claude auth login' with your subscription."
}
Write-Host "Claude subscription login verified ($($status.subscriptionType))."
