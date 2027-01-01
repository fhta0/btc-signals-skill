# Private local wheelhouse only. Acknowledge ACLs after manual verification.
param(
    [Parameter(Mandatory=$true)][string]$Root,
    [Parameter(Mandatory=$true)][string]$Wheel,
    [Parameter(Mandatory=$true)][string]$Wheelhouse,
    [Parameter(Mandatory=$true)][string]$Sha256,
    [switch]$Apply,
    [switch]$WindowsAclAcknowledged
)
$ErrorActionPreference = "Stop"
$installArgs = @("--root",$Root,"--wheel",$Wheel,"--wheelhouse",$Wheelhouse,"--sha256",$Sha256)
if ($Apply) { $installArgs += "--apply" }
if ($WindowsAclAcknowledged) { $installArgs += "--windows-acl-acknowledged" }
try {
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
    $usable = $false
    if ($launcher) {
        try {
            & $launcher.Source -3.12 -I -c "import sys; sys.exit(0 if sys.version_info[:2] == (3,12) else 2)" *> $null
            $usable = ($LASTEXITCODE -eq 0)
        } catch { $usable = $false }
    }
    if ($usable) {
        & $launcher.Source -3.12 -I (Join-Path $PSScriptRoot "install.py") @installArgs
    } else {
        $python = Get-Command python.exe -CommandType Application -ErrorAction Stop
        & $python.Source -I (Join-Path $PSScriptRoot "install.py") @installArgs
    }
    exit $LASTEXITCODE
} catch {
    Write-Output "installation_blocked"
    exit 2
}
