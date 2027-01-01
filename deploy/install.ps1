# Explicit local wheelhouse only. Default is preflight; -Apply creates a fresh venv.
param(
    [Parameter(Mandatory=$true)][string]$Root,
    [Parameter(Mandatory=$true)][string]$Wheel,
    [Parameter(Mandatory=$true)][string]$Wheelhouse,
    [Parameter(Mandatory=$true)][string]$Sha256,
    [switch]$Apply
)
$ErrorActionPreference = "Stop"
$installArgs = @("--root",$Root,"--wheel",$Wheel,"--wheelhouse",$Wheelhouse,"--sha256",$Sha256)
if ($Apply) { $installArgs += "--apply" }
& py -3.12 -I (Join-Path $PSScriptRoot "install.py") @installArgs
exit $LASTEXITCODE
