param(
  [switch]$RemoveAll,
  [string]$Python = "python"
)
$ErrorActionPreference = "Stop"
$scriptDir = $PSScriptRoot
$installer = Join-Path $scriptDir "install_task.py"
if (-not (Test-Path $installer)) { throw "Missing $installer" }

$action = if ($RemoveAll) { "--remove-all" } else { "--all" }
Write-Host "Running $installer $action"
& $Python $installer $action
exit $LASTEXITCODE
