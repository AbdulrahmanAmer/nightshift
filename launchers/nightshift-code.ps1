Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# "Nightshift Code" shortcut: take the GPU as owner "opencode", run OpenCode, release on exit.
. (Join-Path $PSScriptRoot '_common.ps1')

# WP3: every step of this launcher goes to logs\code-<date>.log (Write-NsLaunchLog), so a Code window that
# ended with the model still loaded, or a model that died under it, can be read back afterwards.
$script:NsLaunchLogName = 'code'
$owner = 'opencode'
$script:NsCodeHeld = $false
$script:NsCodeGranted = $false      # the engine answered the acquire: the card is ours
$script:NsCodeStopped = $null       # why the launcher ended OpenCode itself (Wait-NsCodeSession), else $null

function Invoke-NsCodeRelease {
    # Give the card back once (an error after the acquire, or OpenCode ended). The engine unloads the coding
    # model at its next check unless another owner takes it (WP3); a release the engine did no longer need
    # (it freed the card itself) answers ok=False, which is fine.
    param([string]$Why)
    if (-not $script:NsCodeHeld) { return }
    $script:NsCodeHeld = $false
    try {
        if ($script:NsCodeGranted) {
            $answer = Invoke-NsPost -Path '/release' -Body @{ service = 'llama'; owner = $owner }
        }
        else {
            # still in the queue (an error, Ctrl+C or the time limit ended the wait): leave the queue too
            $answer = Invoke-NsPost -Path '/release_owner' -Body @{ owner = $owner }
        }
        $ok = ''
        if ($null -ne $answer -and $null -ne $answer.PSObject.Properties['ok']) { $ok = [string]$answer.ok }
        Write-NsLaunchLog 'release' ($Why + ': the engine answered ok=' + $ok)
    }
    catch {
        Write-NsLaunchLog 'release' ($Why + ': failed: ' + $_.Exception.Message) 'ERROR'
        Write-Host ('Could not release the GPU automatically: ' + $_.Exception.Message)
    }
}

# An error nothing below catches: logged, the card given back if it was taken, and the window kept open
# with the message (the shortcut's console would otherwise close with it).
trap {
    $failure = [string]$_.Exception.Message
    $where = ''
    try { $where = [string]$_.InvocationInfo.PositionMessage } catch { $where = '' }
    Write-NsLaunchLog 'error' ($failure + ' ' + $where) 'ERROR'
    Invoke-NsCodeRelease 'after the error'
    Exit-NsWithPause ('Nightshift Code stopped: ' + $failure + ' (The step it stopped at is in the newest code-*.log in the logs folder of the Nightshift home.)')
}

Write-NsLaunchLog 'launcher' ('started: ' + $PSCommandPath + ', pid ' + $PID + ', session ' + (Get-NsOwnSessionId) + ', PowerShell ' + $PSVersionTable.PSVersion + ' ' + (Get-NsTimingWords))

$opencode = Join-Path (Get-NsHome) 'bin\opencode\opencode.exe'
if (-not (Test-Path -LiteralPath $opencode)) {
    Exit-NsWithPause ('OpenCode is not installed (missing ' + $opencode + '). Re-run INSTALL.cmd with Nightshift Code enabled.')
}

# D-34: OpenCode's first request is about half of a 16384-token context (installer s07_configs MIN_CODE_CONTEXT).
# With less, the first question would fail after the model has been loaded, so say so now and take nothing.
# The number that counts is the one llama-server runs with, which the running engine reports in /status; the
# engine read config\runtime.json only when it started (see Get-NsCodeContextRefusal for the cases).
$minCtx = 16384
$fileCtx = $null
try {
    $llamaCfg = Read-NsLlamaConfig
    if ($null -ne $llamaCfg) { $fileCtx = $llamaCfg.Ctx }
}
catch { Write-Host ('Could not read runtime.json to check the context: ' + $_.Exception.Message) }
$engineUp = Test-NsSupervisor
$engineCtx = $null
if ($engineUp) { $engineCtx = Get-NsEngineLlamaCtx -Status (Get-NsStatus) }
$refusal = Get-NsCodeContextRefusal -MinCtx $minCtx -FileCtx $fileCtx -EngineUp $engineUp -EngineCtx $engineCtx
if ($refusal) { Exit-NsWithPause $refusal }

if (-not (Test-NsSupervisor)) {
    Write-NsLaunchLog 'engine' 'not running: starting it headless'
    Start-NsSupervisor -Headless
    if (-not (Wait-NsSupervisor -TimeoutSec 90)) { Exit-NsWithPause 'The Nightshift engine did not start.' }
}

$holderNow = Get-NsCardHolderWords -Status (Get-NsStatus)
if ($holderNow) {
    Write-Host ('The graphics card is in use by ' + $holderNow + '. Nightshift Code starts as soon as it is free. Press Ctrl+C to stop waiting.')
    Write-NsLaunchLog 'acquire' ('the card is held by ' + $holderNow + ': waiting for it')
}
Write-Host 'Loading the coding model (a minute or two the first time)...'
# pid: this console's own process. However Code is closed, the card comes back: OpenCode ending (normally or
# ended by its pid) runs the finally below; closing the window with X ends this process too, and the engine's
# next check (about a second) sees the pid gone, frees the GPU and unloads the model (WP3, F70).
$body = @{ service = 'llama'; owner = $owner; model_alias = 'code'; wait = $true; timeout_s = 7200; pid = $PID }
Write-NsLaunchLog 'acquire' ('asking the engine for the coding model as ' + $owner + ', pid ' + $PID)
$script:askedAt = Get-Date
$script:NsCodeHeld = $true      # from here an error releases: the engine may have granted before failing
# 10b-02: the wait for the card can be hours (a render holds it). Every 10 s without an answer says who has it
# and for how long this window has waited, so the console is never a silent frozen window. The same interval
# is how often OpenCode's model is looked at below. NS_CODE_POLL_S: that interval in seconds, for tests.
$poll = 10
if ($env:NS_CODE_POLL_S -match '^\d{1,3}$' -and [int]$env:NS_CODE_POLL_S -ge 1) { $poll = [int]$env:NS_CODE_POLL_S }
$tick = {
    $waited = [int]((Get-Date) - $script:askedAt).TotalSeconds
    $who = Get-NsCardHolderWords -Status (Get-NsStatus)
    if ($who) { $line = 'Still waiting for the graphics card: ' + $who + ' has it (' + $waited + ' s so far). Press Ctrl+C to stop waiting.' }
    else { $line = 'Still loading the coding model (' + $waited + ' s so far)...' }
    Write-Host $line
    Write-NsLaunchLog 'acquire' $line
}
try {
    $ep = Invoke-NsPostWaiting -Path '/acquire' -Body $body -TimeoutSec 7500 -TickSec $poll -OnTick $tick
    $script:NsCodeGranted = $true
}
finally {
    # a wait that ended without the card (Ctrl+C, an error, the time limit) leaves the queue
    if (-not $script:NsCodeGranted) { Invoke-NsCodeRelease 'the wait ended without the card' }
}
$askedAt = $script:askedAt

# /acquire answers with the exact address of the llama-server it started; use it rather than guessing.
$baseUrl = ''
if ($null -ne $ep -and ($ep.PSObject.Properties.Name -contains 'endpoint')) {
    $endpoint = [string]$ep.endpoint
    if ($endpoint -match '^https?://') { $baseUrl = $endpoint.TrimEnd('/') + '/v1' }
}
Write-NsLaunchLog 'acquire' ('granted after ' + [int]((Get-Date) - $askedAt).TotalSeconds + ' s: endpoint ' + $baseUrl)
# OpenCode is told the context llama-server runs with now (the engine started it from its own copy of the
# settings), not what the file says; 0 = the engine did not say, the file's number is used.
$runningCtx = Get-NsEngineLlamaCtx -Status (Get-NsStatus)
$syncCtx = 0
if ($null -ne $runningCtx) { $syncCtx = $runningCtx }
Sync-NsOpenCodePort -BaseUrl $baseUrl -Ctx $syncCtx

try {
    $env:OPENCODE_CONFIG = Join-Path (Get-NsHome) 'config\opencode.json'
    $projects = Join-Path $env:USERPROFILE 'Projects'
    New-Item -ItemType Directory -Force -Path $projects | Out-Null
    # 10b-02: say what this window now does to the card, and how to give it back
    Write-Host 'Nightshift Code now holds the graphics card. Closing OpenCode or this window gives it back; until then renders and the night''s run wait for it.'
    Write-NsLaunchLog 'opencode' ('starting ' + $opencode + ' (context ' + $syncCtx + ')')
    $ranAt = Get-Date
    # OpenCode runs as this window's child, which looks at the engine every few seconds while it runs
    # (10b-01): a model that stopped for good, the card taken back, or Nightshift stopped (Stop All, an update)
    # must not leave an OpenCode window with nothing behind it.
    $proc = Start-Process -FilePath $opencode -WorkingDirectory $projects -NoNewWindow -PassThru
    $null = $proc.Handle        # without it Windows PowerShell 5.1 cannot read ExitCode later
    try {
        $script:NsCodeStopped = Wait-NsCodeSession -Process $proc -Owner $owner -PollSec $poll
        if ($null -ne $script:NsCodeStopped) {
            Write-NsLaunchLog 'opencode' ('ending OpenCode (pid ' + $proc.Id + '): ' + $script:NsCodeStopped.text) 'WARN'
            Stop-NsProcessTree $proc
        }
        else {
            $proc.WaitForExit()
            Write-NsLaunchLog 'opencode' ('ended with exit code ' + $proc.ExitCode + ' after ' + [int]((Get-Date) - $ranAt).TotalSeconds + ' s')
        }
    }
    finally {
        Stop-NsProcessTree $proc    # Ctrl+C or an error: OpenCode is this launcher's own process, never left behind
    }
}
catch {
    # an error before or around OpenCode: the card goes back now, named for what it was, then the trap logs
    # the error and keeps the window open (the finally below then has nothing left to release)
    Invoke-NsCodeRelease 'after the error'
    throw
}
finally {
    if ($null -ne $script:NsCodeStopped -and $script:NsCodeStopped.why -eq 'engine') {
        $script:NsCodeHeld = $false     # the engine is gone: nobody is left to give the card back to
        Write-NsLaunchLog 'release' 'the engine stopped answering: nothing to release'
    }
    Invoke-NsCodeRelease 'OpenCode ended'
}
if ($null -ne $script:NsCodeStopped) {
    Exit-NsWithPause ($script:NsCodeStopped.text + ' Nightshift Code closed OpenCode and gave the graphics card back. Open Nightshift Code again to load the model.')
}
