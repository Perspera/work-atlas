param(
  [string]$Python = "python"
)
$ErrorActionPreference = "Stop"
$scriptDir = $PSScriptRoot
$installer = Join-Path $scriptDir "install_task.py"
if (-not (Test-Path $installer)) { throw "Missing $installer" }

Write-Host "Removing all WMS download tasks"
& $Python $installer --remove-all
exit $LASTEXITCODE
