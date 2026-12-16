Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# "Nightshift - Stop All" shortcut: stop the engine and every model process.
# `ns stop` says what it ends (a running night or job is named, and kept for resume), prints what it could not
# end, and exits non-zero then. This script shows that, says in one plain line whether Nightshift is stopped,
# closes the Nightshift windows only after a good stop, and leaves the console open (with the exit code) when
# the stop failed: a flash of text that closes by itself must never be the only word of a failure.
. (Join-Path $PSScriptRoot '_common.ps1')

$ns = Get-NsVenvExe 'supervisor' 'ns.exe'
if (Test-Path -LiteralPath $ns) {
    & $ns stop
}
else {
    $py = Get-NsVenvExe 'supervisor' 'python.exe'
    if (-not (Test-Path -LiteralPath $py)) { Exit-NsWithPause ('Nightshift is not installed (missing ' + $py + ').') }
    & $py -m ns_supervisor.cli stop
}
$stopCode = $LASTEXITCODE
Write-NsLaunchLog 'stop-all' ('ns stop ended with exit ' + $stopCode)
if ($stopCode -ne 0) {
    Exit-NsWithPause ('Nightshift is NOT stopped (exit code ' + $stopCode + '): the lines above say what is still running. Its windows were left open. Close what they name, then run Stop All again.') $stopCode
}
Start-Sleep -Seconds 2
Close-NsHostWindows
Write-Host 'Nightshift is stopped.'
Start-Sleep -Seconds 3      # the shortcut's console closes with this script: long enough to read the line
