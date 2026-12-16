# dev\release_keys.ps1 -Create [-IfMissing] [-BackupFolder <a folder of your choice>]
#
# Makes the release key for signed update packages (card update-signing, OPERATOR.md "The release key"). No step
# of the owner: run it, with no -BackupFolder, on the PC with the repository, signed in to GitHub with gh, in
# Windows PowerShell (the release preparation does this before the tag, when ns_common\release_keys.py pins no key):
#
#   powershell -ExecutionPolicy Bypass -File dev\release_keys.ps1 -Create -IfMissing
#
# What it does, in this order, and what is true when it stops at each point:
#   1. checks (nothing changed when one fails): ns_common\release_keys.py pins no key yet; the backup folder is not
#      inside this checkout (the default is %LOCALAPPDATA%\Nightshift release key, made readable for the
#      current Windows account only; -BackupFolder names another); a backup file already there is a valid one of
#      this script (a run that stopped earlier: this run goes on from it) or the run stops and never touches it;
#      Python and gh are there; gh is signed in and names the repository (gh repo view)
#   2. makes the Ed25519 private keys in memory (32 random bytes each; a saved backup key is read, not made again)
#      and asks dev\sign_release.py --public-key for their public halves (the private key goes to it on stdin,
#      never as an argument)
#   3. writes the BACKUP private key to <folder>\nightshift-release-backup-key.txt (never over a file, never
#      anywhere else) and reads it back; only then does it go on
#   4. gives the PRIMARY private key to `gh secret set NS_RELEASE_SIGNING_KEY` on stdin: it is never written
#      to a disk of this PC and never printed (gh fails: the backup stays, nothing is pinned, run it again)
#   5. writes the two PUBLIC keys into ns_common\release_keys.py (fails: the backup stays; run it again)
#   6. prints the two key ids and where the backup is
# A run when the keys are already pinned refuses (with -IfMissing: says so and succeeds, there is nothing to do);
# to replace them see "Lost key" in OPERATOR.md. This script never deletes or overwrites a key file that held a key.
# The key is never printed, logged, an argument of a process or left in a temporary file.
#
# -DryRun -GhExe <stand-in> -KeysFile <copy> [-Python <exe>] is for the tests: every outward effect goes to a
# stand-in. The stand-ins are accepted only with -DryRun, and a test run without -DryRun is refused.
# Windows PowerShell 5.1, ASCII only.
param(
    [switch]$Create,
    [switch]$IfMissing,
    [string]$BackupFolder = "",
    [switch]$DryRun,
    [string]$GhExe = "",
    [string]$KeysFile = "",
    [string]$Python = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$OutputEncoding = New-Object System.Text.ASCIIEncoding
$SecretName = "NS_RELEASE_SIGNING_KEY"
$BackupName = "nightshift-release-backup-key.txt"
$Unchanged = "Nothing was changed."
$Root = Split-Path -Parent $PSScriptRoot
$SignScript = Join-Path $PSScriptRoot "sign_release.py"
# What this run has changed so far, in the owner's words ("" = nothing yet). Steps 3, 4 and 5 set it as they
# finish, so an error nobody planned for (the trap below) still ends with the true state and the way out.
$Changed = ""
$Why = ""

function Stop-Here([string]$Text) {
    Write-Output $Text
    exit 1
}

function Invoke-Native([scriptblock]$Call) {
    # gh and Python say what went wrong on stderr and with their exit code, which the caller reads: under
    # 'Stop' Windows PowerShell 5.1 can turn such a line into an error of this script, so these calls, and
    # only they, run as they always did
    $ErrorActionPreference = 'Continue'
    # A private key is piped to these programs. On a console whose input encoding is UTF-8 with a byte-order
    # mark (code page 65001) Windows PowerShell 5.1 writes that mark before what it pipes, whatever
    # $OutputEncoding says: Python then finds no key, and gh would store the mark as part of the secret. So for
    # the length of the call the console's input encoding is one without a mark; with no console there is
    # nothing to set and no mark either.
    $Was = $null
    try {
        $Was = [Console]::InputEncoding
        [Console]::InputEncoding = New-Object System.Text.ASCIIEncoding
    } catch {
        $Was = $null
    }
    try {
        & $Call
    } finally {
        if ($Was) { try { [Console]::InputEncoding = $Was } catch { } }
    }
}

trap {
    Write-Output ("dev\release_keys.ps1 stopped on an error it did not plan for: " + $_.Exception.Message)
    if ($Changed) { Write-Output $Changed } else { Write-Output $Unchanged }
    exit 1
}

if (-not $Create) {
    Stop-Here ("Usage: powershell -ExecutionPolicy Bypass -File dev\release_keys.ps1 -Create [-IfMissing] " +
        "[-BackupFolder <a folder of your choice>]. It makes the release key once (OPERATOR.md, 'The release key'). $Unchanged")
}
if (-not $DryRun) {
    if ($env:PYTEST_CURRENT_TEST) {
        Stop-Here "A test run must pass -DryRun with -GhExe and -KeysFile: the real GitHub secret and this checkout are not for tests. $Unchanged"
    }
    if ($GhExe -or $KeysFile -or $Python) {
        Stop-Here "-GhExe, -KeysFile and -Python are stand-ins for tests and count only with -DryRun. $Unchanged"
    }
    $GhExe = "gh"
    $KeysFile = Join-Path $Root "ns_common\release_keys.py"
    $Python = "python"
} else {
    if (-not $GhExe -or -not $KeysFile) {
        Stop-Here "-DryRun needs -GhExe <stand-in> and -KeysFile <copy>: it never reaches the real gh or this checkout. $Unchanged"
    }
    if (-not $Python) { $Python = "python" }
}

# What the owner reads when gh is refused: what GitHub itself says an Actions secret of a repository needs
# (docs.github.com, "Using secrets in GitHub Actions": write access to an organization's repository, collaborator
# of a personal one; the REST page "Create or update a repository secret": collaborator access, and the repo
# scope for an OAuth or classic token). Admin rights are not named there.
$GhNeeds = "What GitHub asks for a repository secret: this GitHub account needs write access to the repository " +
    "(push access is enough; an organization owner may also restrict who can manage secrets), and the gh login " +
    "needs the repo scope: run 'gh auth status', and if the scope is missing 'gh auth refresh -s repo'."

# ---- 1. checks: nothing is made or changed before all of them pass
# (the keys file first: a second run is answered with "the keys already exist", whatever else is true)
if (-not (Test-Path -LiteralPath $KeysFile -PathType Leaf)) {
    Stop-Here "$KeysFile is missing: run this from the Nightshift repository. $Unchanged"
}
$Utf8 = New-Object System.Text.UTF8Encoding $false
$KeysText = [System.IO.File]::ReadAllText($KeysFile, $Utf8)
$Block = [regex]::Match($KeysText, "(?s)(# BEGIN TRUSTED[^\n]*\n)(.*?)(# END TRUSTED)")
if (-not $Block.Success) {
    Stop-Here "$KeysFile has no BEGIN TRUSTED and END TRUSTED lines, so it is not the file this script writes. $Unchanged"
}
if ($Block.Groups[2].Value.Trim() -notmatch '^TRUSTED: dict\[str, str\] = \{\s*\}$') {
    if ($IfMissing) {
        Write-Output "The release keys already exist ($KeysFile pins them). Nothing to do."
        exit 0
    }
    Stop-Here "The release keys already exist ($KeysFile pins them); to replace them see ""Lost key"" in OPERATOR.md. $Unchanged"
}
$RootFull = (Resolve-Path -LiteralPath $Root).ProviderPath.TrimEnd("\")
$DefaultFolder = ""
if ($BackupFolder) {
    if (-not (Test-Path -LiteralPath $BackupFolder -PathType Container)) {
        Stop-Here "The backup folder $BackupFolder does not exist (is the USB stick plugged in?). $Unchanged"
    }
    $BackupFull = (Resolve-Path -LiteralPath $BackupFolder).ProviderPath.TrimEnd("\")
} else {
    # no folder named: never under LOCALAPPDATA\Nightshift, which an uninstall clears. A folder of this Windows account's own, outside the repository, made readable for that
    # account only (the check below makes sure of it before a key is made)
    if (-not $env:LOCALAPPDATA) {
        Stop-Here "This Windows account has no LOCALAPPDATA folder for the backup key. Name one with -BackupFolder <a folder of your choice>. $Unchanged"
    }
    $DefaultFolder = Join-Path $env:LOCALAPPDATA "Nightshift release key"
    $BackupFull = $DefaultFolder.TrimEnd("\")
}
if (($BackupFull -ieq $RootFull) -or $BackupFull.StartsWith($RootFull + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
    Stop-Here "The backup folder $BackupFull is inside the repository: a private key there could be committed. Name a folder outside it. $Unchanged"
}
$BackupFile = Join-Path $BackupFull $BackupName
# A backup file that is already there is one of a run of this script that stopped (the secret or the public keys
# were not done): its key is kept and used again. Anything else of that name is left exactly as it is.
$Backup = $null
$Resumed = $false
$SavedId = ""
if (Test-Path -LiteralPath $BackupFile) {
    $Lines = @()
    try { $Lines = @([System.IO.File]::ReadAllLines($BackupFile, [System.Text.Encoding]::ASCII)) } catch { $Lines = @() }
    $KeyLines = @($Lines | Where-Object { ($_ -ne "") -and (-not $_.StartsWith("#")) })
    $IdLines = @($Lines | Where-Object { $_ -match '^# Key id ([0-9a-f]{16}), made ' })
    if (($KeyLines.Count -ne 1) -or ($IdLines.Count -ne 1) -or ($KeyLines[0] -notmatch '^[A-Za-z0-9+/]{43}=$')) {
        Stop-Here ("$BackupFile already exists and is not a backup key of this script, and this script never overwrites " +
            "or deletes a key file. $Unchanged Move that file away, then run this again.")
    }
    $Backup = $KeyLines[0]
    $SavedId = ([regex]::Match($IdLines[0], '^# Key id ([0-9a-f]{16}), made ')).Groups[1].Value
    $Resumed = $true
}
if (-not (Test-Path -LiteralPath $SignScript -PathType Leaf)) {
    Stop-Here "$SignScript is missing: run this from the Nightshift repository. $Unchanged"
}
if (-not (Get-Command $Python -ErrorAction SilentlyContinue)) {
    Stop-Here "Python was not found ($Python). $Unchanged"
}
if (-not (Get-Command $GhExe -ErrorAction SilentlyContinue)) {
    Stop-Here "The GitHub command line (gh) was not found. Install it from https://cli.github.com, run 'gh auth login', then run this again. $Unchanged"
}
Invoke-Native { & $GhExe auth status } | Out-Null
if ($LASTEXITCODE -ne 0) {
    Stop-Here "gh is not signed in to GitHub. Run 'gh auth login', then run this again. $Unchanged"
}
# The repository is the one gh names for this checkout (its git remote), so no account name is written here
# and a fork or a moved repository gets its own secret.
$Repo = (@(Invoke-Native { & $GhExe repo view --json nameWithOwner --jq .nameWithOwner }) -join "").Trim()
if (($LASTEXITCODE -ne 0) -or ($Repo -notmatch '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')) {
    Stop-Here "gh could not say which GitHub repository this checkout is ('gh repo view' failed). Run this from the Nightshift repository with a GitHub remote, then run it again. $Unchanged"
}

# The default folder: made if it is not there, then its access list is replaced by one rule, this Windows
# account, with nothing inherited, and read back; if that does not hold, nothing is made. (A folder the owner
# names keeps its own access rule.)
function Test-OnlyMe([string]$Path) {
    $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = Get-Acl -LiteralPath $Path
    $rules = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
    return ($acl.AreAccessRulesProtected -and ($rules.Count -eq 1) -and ($rules[0].IdentityReference.Value -eq $me.Value) -and
        ($rules[0].AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow))
}
if ($DefaultFolder) {
    try {
        New-Item -ItemType Directory -Path $DefaultFolder -Force | Out-Null
        $me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
        $acl = New-Object System.Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule($me,
            [System.Security.AccessControl.FileSystemRights]::FullControl,
            ([System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit),
            [System.Security.AccessControl.PropagationFlags]::None,
            [System.Security.AccessControl.AccessControlType]::Allow)
        $acl.AddAccessRule($rule)
        Set-Acl -LiteralPath $DefaultFolder -AclObject $acl
        $Only = Test-OnlyMe $DefaultFolder
    } catch {
        $Why = $_.Exception.Message
        $Only = $false
    }
    if (-not $Only) {
        Stop-Here ("The folder $DefaultFolder could not be made readable for this Windows account only ($Why). " +
            "$Unchanged Name a folder of your own with -BackupFolder <folder>, then run this again.")
    }
}

# ---- 2. the private keys, in memory only; their public halves from the shipped code
function New-Seed {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $text = [System.Convert]::ToBase64String($bytes)
    [System.Array]::Clear($bytes, 0, 32)
    return $text
}

$Primary = New-Seed
if (-not $Resumed) { $Backup = New-Seed }
# (the private key is the pipe's input, never an argument: arguments can be read by other programs)
$PrimaryPublic = [string](Invoke-Native { $Primary | & $Python $SignScript --public-key })
$CodeA = $LASTEXITCODE
$BackupPublic = [string](Invoke-Native { $Backup | & $Python $SignScript --public-key })
$CodeB = $LASTEXITCODE
$Shape = '^([0-9a-f]{16}) ([A-Za-z0-9+/]{43}=)$'
if (($CodeA -ne 0) -or ($CodeB -ne 0) -or ($PrimaryPublic.Trim() -notmatch $Shape) -or ($BackupPublic.Trim() -notmatch $Shape)) {
    $Primary = $null; $Backup = $null
    Stop-Here "Python could not work out the public keys (dev\sign_release.py --public-key failed; its own message is above). $Unchanged"
}
$PrimaryId, $PrimaryKey = $PrimaryPublic.Trim().Split(" ")
$BackupId, $BackupKey = $BackupPublic.Trim().Split(" ")
if (($Primary -eq $Backup) -or ($PrimaryId -eq $BackupId)) {
    $Primary = $null; $Backup = $null
    Stop-Here "The two keys came out the same, which must not happen. $Unchanged Run this again."
}
if ($Resumed -and ($SavedId -ne $BackupId)) {
    $Primary = $null; $Backup = $null
    Stop-Here ("$BackupFile names key $SavedId but holds a different key, so it is not a backup key of this script, " +
        "and this script never overwrites or deletes a key file. $Unchanged Move that file away, then run this again.")
}

# ---- 3. the backup private key goes to the folder, and nowhere else (never over an existing file); it is read
# back, and only then is the primary key given to GitHub
$Day = (Get-Date).ToString("yyyy-MM-dd")
if (-not $Resumed) {
    $BackupText = "# Nightshift release BACKUP key (Ed25519 private key, base64 of 32 bytes). SECRET: never share or commit this file.`n" +
        "# Key id $BackupId, made $Day. It signs a release when the GitHub secret is lost (OPERATOR.md, 'Lost key').`n" +
        "$Backup`n"
    $Wrote = $false
    $Why = ""
    try {
        $stream = [System.IO.File]::Open($BackupFile, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write)
        try {
            $raw = [System.Text.Encoding]::ASCII.GetBytes($BackupText)
            $stream.Write($raw, 0, $raw.Length)
            $stream.Flush($true)
            $Wrote = $true
        } finally {
            $stream.Dispose()
        }
    } catch {
        $Why = $_.Exception.Message
    }
    $Read = ""
    if ($Wrote) {
        try { $Read = [System.IO.File]::ReadAllText($BackupFile, [System.Text.Encoding]::ASCII) } catch { $Read = "" }
        if ($Read -cne $BackupText) { $Wrote = $false; $Why = "what was read back is not what was written" }
    }
    $BackupText = $null
    $Read = $null
    if (-not $Wrote) {
        # the file of this run (made with CreateNew, so none that was there before) holds a key nothing uses yet
        if (Test-Path -LiteralPath $BackupFile) { Remove-Item -LiteralPath $BackupFile -Force -ErrorAction SilentlyContinue }
        $Primary = $null; $Backup = $null
        Stop-Here "The backup key could not be saved to $BackupFile ($Why). $Unchanged Name another folder with -BackupFolder <folder>, then run this again."
    }
}
$Backup = $null
$Changed = "The backup key is saved in $BackupFile; the GitHub secret $SecretName was not set and ns_common\release_keys.py " +
    "pins nothing. Run this again: it goes on from that backup and makes no other backup key."

# ---- 4. the primary private key goes to the GitHub secret, on stdin
Invoke-Native { $Primary | & $GhExe secret set $SecretName --repo $Repo } | Out-Null
$Code = $LASTEXITCODE
$Primary = $null
if ($Code -ne 0) {
    Stop-Here ("gh could not set the secret $SecretName of $Repo (it ended with code $Code; its own message is above). " +
        "The backup key is kept in $BackupFile and nothing is pinned in ns_common\release_keys.py, so nothing trusts these keys yet. " +
        "$GhNeeds Then run this again: it goes on from the saved backup and makes no other backup key.")
}
$Changed = "The GitHub secret $SecretName of $Repo was set, but to a key that no version of Nightshift knows, so it must " +
    "not be used: ns_common\release_keys.py was not changed. The backup key is kept in $BackupFile. Run this again: " +
    "it goes on from that backup, makes a new primary key and replaces the secret."

# ---- 5. the two public keys go into the checkout (public halves only)
$NewBlock = $Block.Groups[1].Value +
    "TRUSTED: dict[str, str] = {`n" +
    "    ""$PrimaryId"": ""$PrimaryKey"",  # primary, ${Day}`n" +
    "    ""$BackupId"": ""$BackupKey"",  # backup, ${Day}`n" +
    "}`n" +
    $Block.Groups[3].Value
$NewText = $KeysText.Substring(0, $Block.Index) + $NewBlock + $KeysText.Substring($Block.Index + $Block.Length)
$Tmp = "$KeysFile.new"
try {
    [System.IO.File]::WriteAllText($Tmp, $NewText, $Utf8)
    Move-Item -LiteralPath $Tmp -Destination $KeysFile -Force -ErrorAction Stop
} catch {
    $Why = $_.Exception.Message
    Remove-Item -LiteralPath $Tmp -Force -ErrorAction SilentlyContinue
    Stop-Here ("The public keys could not be written to $KeysFile ($Why). The backup key is kept in $BackupFile; " +
        "the GitHub secret $SecretName was set to a key no version of Nightshift knows, so it must not be used: " +
        "close whatever has that file open and run this again (it goes on from the backup, makes a new primary key " +
        "and replaces the secret).")
}
$Changed = "The release keys WERE made before this error: the GitHub secret $SecretName is set, the backup key is " +
    "in $BackupFile and the two public keys are in $KeysFile (commit that file). Do not run this again."

# ---- 6. what is read
Write-Output "The release keys were made."
Write-Output "  primary key $PrimaryId : its private half is the GitHub secret $SecretName of $Repo (not on this PC)"
Write-Output "  backup key  $BackupId : its private half is $BackupFile"
if ($DefaultFolder) {
    Write-Output "The backup file is in a folder only this Windows account can read, outside the repository. Nothing for you to do."
    Write-Output "It is the only way to sign a release if the GitHub secret is lost, and it is on this PC only (it does not survive losing this PC)."
} else {
    Write-Output "Keep the backup file safe; it is the only way to sign a release if the GitHub secret is lost."
    $Drive = [System.IO.Path]::GetPathRoot($BackupFull)
    try {
        if ((New-Object System.IO.DriveInfo $Drive).DriveType -eq [System.IO.DriveType]::Fixed) {
            Write-Output "Note: $BackupFull is on a disk of this PC."
        }
    } catch { }
}
Write-Output "The two public keys are in $KeysFile (public halves only): commit that file. From the release that carries it, every update package must be signed."
exit 0
