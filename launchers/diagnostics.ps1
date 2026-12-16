param([string]$DesktopDir = '')
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# "Nightshift - Diagnostics" shortcut: a diagnostics zip on the Desktop, and the window says which one it is.
#  1. 'ns doctor --bundle', the full zip (ns_supervisor/doctor.py build_bundle). It runs from the supervisor
#     environment, which an interrupted update may have left half-filled (the launch script lets this
#     shortcut through after a repair that failed): its exit code and the zip it names are checked.
#  2. When that did not make a zip: a smaller zip made WITHOUT Python (Compress-Archive of Windows
#     PowerShell 5.1). It holds the files the full zip carries: the logs folder, config\install_state.json,
#     the program's VERSION, and two files of run: the repair record venv-repair.json and update_state.json
#     (paths, versions, uv command lines and messages). Not config\answers.json (the full zip removes its
#     keys first), not the key store, not the settings. Every file is copied through Hide-NsPrivate, which
#     masks what the dev kit's scrub masks (dev/kit/gpukit.py scrub_text): this install's folder
#     (<home>), the profile folder (<profile>), the PC's name (<pc>), the user's name where a name stands
#     (<user>), and anything shaped like a key (***). A file over 5 MB keeps its last 5 MB, as in the full zip.
#  3. When that fails too: no zip, said plainly, with what to send instead.
# The Desktop: -DesktopDir (the launch script passes its own); otherwise the one Windows names. A test run
# never names the real Desktop (NS_UNDER_TEST, PYTEST_CURRENT_TEST: then only -DesktopDir counts), and
# never opens Explorer.
. (Join-Path $PSScriptRoot '_common.ps1')

$underTest = [bool]($env:NS_UNDER_TEST -or $env:PYTEST_CURRENT_TEST)
$nsHome = Get-NsHome
$desk = $DesktopDir
if (-not $desk) {
    if ($underTest) { Exit-NsWithPause 'No diagnostics zip was made: a test run never writes to the real Desktop (pass -DesktopDir).' 1 }
    $desk = [Environment]::GetFolderPath('Desktop')
}
$stamp = [DateTime]::Now.ToString('yyyy-MM-dd-HHmm', [Globalization.CultureInfo]::InvariantCulture)

# ---- hiding what is private (10b-13) -----------------------------------------------------------------------
$script:MaxCopyBytes = 5MB
$script:KeyShapes = @(
    '\b\d{6,10}-[0-9a-fA-F]{32}\b',                       # Pixabay
    '(?<![A-Za-z0-9])[A-Za-z0-9]{56}(?![A-Za-z0-9])',     # Pexels
    '\bhf_[A-Za-z0-9]{30,}\b',                            # Hugging Face
    '\bgh[pousr]_[A-Za-z0-9]{30,}\b',                     # GitHub
    '(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}',
    '\bS-1-5-21-\d+-\d+-\d+(?:-\d+)?\b'                   # the account's security id
)
$script:NamedSecret = '(?i)(["'']?[\w-]*(?:api[_-]?key|key|token|secret|password|passwd|authorization)["'']?\s*[:=]\s*)("[^"\r\n]*"|''[^''\r\n]*''|[^\s,;&"''{}\[\]]+)'

function New-NsMaskList {
    # (pattern, replacement) pairs, longest text first: the path forms as written, with doubled backslashes (JSON)
    # and with forward slashes; the PC's name as a whole word; the user's name after a separator or a label.
    $pairs = New-Object System.Collections.ArrayList
    $forms = {
        param([string]$v)
        @($v, $v.Replace('\', '\\'), $v.Replace('\', '/'), $v.Replace('\', '/').Replace('/', '\\')) | Select-Object -Unique
    }
    foreach ($item in @(@($nsHome, '<home>'), @([string]$env:USERPROFILE, '<profile>'))) {
        if ($item[0].Length -ge 3) {
            foreach ($f in (& $forms $item[0].TrimEnd('\'))) { [void]$pairs.Add(@([regex]::Escape($f), $item[1])) }
        }
    }
    $sorted = @($pairs | Sort-Object { -($_[0].Length) })
    $pc = [string]$env:COMPUTERNAME
    if ($pc.Length -ge 2) { $sorted += , @(('(?<![A-Za-z0-9])' + [regex]::Escape($pc) + '(?![A-Za-z0-9])'), '<pc>') }
    $user = [string]$env:USERNAME
    if ($user.Length -ge 2) {
        $e = [regex]::Escape($user)
        $sorted += , @(('(?<=[\\/])' + $e + '(?![A-Za-z0-9])'), '<user>')
        $sorted += , @(('(?<label>\b(?:USERNAME|USER_NAME|user|owner)\b["'']?\s*[:=]\s*["'']?)' + $e + '(?![A-Za-z0-9])'), '${label}<user>')
    }
    return , $sorted
}

function Hide-NsPrivate {
    param([string]$Text, $Masks)
    foreach ($shape in $script:KeyShapes) { $Text = [regex]::Replace($Text, $shape, '***') }
    $hide = [Text.RegularExpressions.MatchEvaluator] {
        param($m)
        $v = $m.Groups[2].Value
        if ($v.Length -gt 0 -and ($v[0] -eq '"' -or $v[0] -eq "'")) { return $m.Groups[1].Value + $v[0] + '***' + $v[0] }
        return $m.Groups[1].Value + '***'
    }
    $Text = [regex]::Replace($Text, $script:NamedSecret, $hide)
    foreach ($pair in $Masks) { $Text = [regex]::Replace($Text, $pair[0], $pair[1], [Text.RegularExpressions.RegexOptions]::IgnoreCase) }
    return $Text
}

function Read-NsCopyText {
    # The text of a file as it is now (its last 5 MB when it is longer), in its own encoding: a byte order mark
    # names UTF-8 or UTF-16, else UTF-8, else the PC's ANSI code page.
    param([IO.Stream]$Stream)
    $len = $Stream.Length
    if ($len -gt $script:MaxCopyBytes) { [void]$Stream.Seek($len - $script:MaxCopyBytes, [IO.SeekOrigin]::Begin); $len = $script:MaxCopyBytes }
    $buf = New-Object byte[] ([int]$len)
    $got = 0
    while ($got -lt $len) { $n = $Stream.Read($buf, $got, [int]($len - $got)); if ($n -le 0) { break }; $got += $n }
    if ($got -lt $len) { $buf = [byte[]]($buf[0..([Math]::Max($got, 1) - 1)]); if ($got -eq 0) { return '' } }
    if ($buf.Length -ge 3 -and $buf[0] -eq 0xEF -and $buf[1] -eq 0xBB -and $buf[2] -eq 0xBF) { return [Text.Encoding]::UTF8.GetString($buf, 3, $buf.Length - 3) }
    if ($buf.Length -ge 2 -and $buf[0] -eq 0xFF -and $buf[1] -eq 0xFE) { return [Text.Encoding]::Unicode.GetString($buf, 2, $buf.Length - 2) }
    if ($buf.Length -ge 2 -and $buf[0] -eq 0xFE -and $buf[1] -eq 0xFF) { return [Text.Encoding]::BigEndianUnicode.GetString($buf, 2, $buf.Length - 2) }
    try { return (New-Object Text.UTF8Encoding($false, $true)).GetString($buf) } catch { return [Text.Encoding]::Default.GetString($buf) }
}

function Get-FullZip {
    # The Python route: the zip 'ns doctor --bundle' names, when it ended with 0 and that file is there; else
    # @{ zip = $null; why = <what went wrong> }.
    $ns = Get-NsVenvExe 'supervisor' 'ns.exe'
    if (-not (Test-Path -LiteralPath $ns -PathType Leaf)) { return @{ zip = $null; why = ($ns + ' is missing') } }
    $eap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $global:LASTEXITCODE = 0
        $out = @(& $ns doctor --bundle --out-dir $desk 2>&1 | ForEach-Object { [string]$_ })
        $code = $LASTEXITCODE
    } catch {
        return @{ zip = $null; why = ('it could not be run: ' + $_.Exception.Message) }
    } finally { $ErrorActionPreference = $eap }
    $out | ForEach-Object { Write-Host $_ }
    $named = $null
    foreach ($line in $out) { if ($line -match '^Diagnostics written to (.+\.zip)\s*$') { $named = $Matches[1] } }
    if ($code -eq 0 -and $named -and (Test-Path -LiteralPath $named -PathType Leaf)) { return @{ zip = $named; why = '' } }
    $last = [string](@($out | Where-Object { $_.Trim() }) | Select-Object -Last 1)
    $why = 'ns doctor --bundle ended with exit code ' + $code
    if ($code -eq 0) { $why = 'ns doctor --bundle named no zip that exists' }
    if ($last) { $why += ': ' + $last.Trim() }
    return @{ zip = $null; why = $why }
}

function Get-SmallZip {
    # Without Python. @{ zip = <path or $null>; why = ''; left = <files that could not be read> }
    $stage = Join-Path (Join-Path $nsHome 'run') ('diagnostics-' + $PID)
    $zip = Join-Path $desk ('nightshift-diagnostics-small-' + $stamp + '.zip')
    $left = @()
    $masks = New-NsMaskList
    try {
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
        [void](New-Item -ItemType Directory -Path $stage -Force)
        $items = @(
            @((Join-Path $nsHome 'logs'), 'logs'),
            @((Join-Path $nsHome 'config\install_state.json'), 'install_state.json'),
            @((Join-Path (Get-NsAppPath) 'VERSION'), 'VERSION'),
            @((Join-Path $nsHome 'run\venv-repair.json'), 'run\venv-repair.json'),
            @((Join-Path $nsHome 'run\update_state.json'), 'run\update_state.json')
        )
        foreach ($item in $items) {
            if (-not (Test-Path -LiteralPath $item[0])) { $left += ($item[1] + ': not there'); continue }
            $files = New-Object System.Collections.ArrayList
            if (Test-Path -LiteralPath $item[0] -PathType Container) {
                foreach ($fi in @(Get-ChildItem -LiteralPath $item[0] -Recurse -File -ErrorAction SilentlyContinue)) {
                    [void]$files.Add([pscustomobject]@{ From = $fi.FullName; To = (Join-Path $item[1] $fi.FullName.Substring($item[0].Length).TrimStart('\')) })
                }
            } else { [void]$files.Add([pscustomobject]@{ From = $item[0]; To = $item[1] }) }
            foreach ($f in $files) {
                $to = Join-Path $stage $f.To
                try {
                    [void](New-Item -ItemType Directory -Path (Split-Path -Parent $to) -Force)
                    # (read with every share mode: a log another program still writes is copied as it is now)
                    $src = New-Object System.IO.FileStream($f.From, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
                    try {
                        $bytes = [Text.UTF8Encoding]::new($false).GetBytes((Hide-NsPrivate (Read-NsCopyText $src) $masks))
                        # (a private copy in this run's own scratch folder, which nothing else reads: written
                        # directly, not swapped; the launcher write guard allows exactly this line)
                        $dst = [IO.File]::Create($to)
                        try { $dst.Write($bytes, 0, $bytes.Length) } finally { $dst.Dispose() }
                    } finally { $src.Dispose() }
                } catch { $left += ($f.To + ': ' + $_.Exception.Message) }
            }
        }
        $notes = @('A smaller diagnostics zip, made without Python on ' + [DateTime]::Now.ToString('s') + ' because the full one could not be made.')
        $notes += 'Hidden in every file: this install folder (<home>), the profile folder (<profile>), the PC name (<pc>), the user name (<user>) and anything shaped like a key (***). A file over 5 MB keeps its last 5 MB.'
        $notes += @($left | ForEach-Object { Hide-NsPrivate $_ $masks })
        [IO.File]::WriteAllLines((Join-Path $stage 'bundle-notes.txt'), [string[]]$notes)
        if (-not (Test-Path -LiteralPath $desk -PathType Container)) { throw ('the Desktop folder ' + $desk + ' is not there') }
        Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $zip -Force
        return @{ zip = $zip; why = ''; left = $left }
    } catch {
        try { if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force } } catch { Write-Verbose 'partial zip left' }
        return @{ zip = $null; why = $_.Exception.Message; left = $left }
    } finally {
        try { if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force } } catch { Write-Verbose 'staging folder left' }
    }
}

function Show-Zip {
    param([string]$Zip)
    if (-not $underTest) { Start-Process -FilePath 'explorer.exe' -ArgumentList ('/select,"' + $Zip + '"') }
}

$full = Get-FullZip
if ($full.zip) {
    Show-Zip $full.zip
    Exit-NsWithPause ('The diagnostics zip is on your Desktop: ' + $full.zip) 0
}
Write-Host ''
# shown here: the command it names by this install's full path (FN-3, Format-NsCommands in _common.ps1)
Write-Host ('The full diagnostics zip could not be made (' + (Format-NsCommands $full.why $nsHome) + ').')
$small = Get-SmallZip
if ($small.zip) {
    Show-Zip $small.zip
    $said = 'A smaller diagnostics zip was made without Python instead: ' + $small.zip + '. It holds the logs folder, config\install_state.json, the VERSION file, run\venv-repair.json and run\update_state.json, with the PC names and any key hidden in them (no settings and no keys; bundle-notes.txt in it names what was missing). Send that zip.'
    Exit-NsWithPause $said 0
}
$logs = Join-Path $nsHome 'logs'
Exit-NsWithPause ('No diagnostics zip was made: the smaller zip without Python failed too (' + $small.why + '). Instead, send the folder ' + $logs + ' (in Explorer: right-click it, Send to, Compressed (zipped) folder) and, if it is there, the file ' + (Join-Path $nsHome 'run\venv-repair.json') + '.') 1
