<#
    Home Cloud agent (U10) - runs on every PC joined to Home Cloud (asus is the hub).

    What it does (addendum H3):
      * tray indicator (WinForms NotifyIcon, icons drawn at runtime): green idle, blue syncing, red error,
        amber "Home Cloud needs you", grey paused / starting
      * keeps the local Syncthing running (auto-resume), backoff 10 s, 30 s, 60 s, then every 5 min
      * computes the sync state every 3 s from the local Syncthing REST API
      * reports to the hub every 15 s (POST <hub>api/agent/report) and handles the reply:
        pop-up notifications, whitelisted safe actions, self-update (sha256 + parse check)
      * agent.log, rotated at 1 MB (keeps agent.log.1); secret-looking lines are never written
      * sync progress (addendum H11): per-folder upload (what the server still needs from this PC) and download
        (what this PC still needs), byte-weighted totals, rate and time left from a 60 s sample window, a blue
        progress-ring tray icon, the "Home Cloud - sync progress" window (left-click on the icon or the menu item
        "Show sync progress") and one "Upload finished" balloon after a large upload

    v2 (Home Cloud v2 addendum H12, H13, H14.6, H19) - the cloud drive on this PC:
      * keep lists: each linked folder (apps, files) has <folder>\.stkeep with one "!/<name>" line per top-level entry
        this PC keeps; the PC's .stignore ends with "#include .stkeep" and "/*" (everything else stays cloud-only).
        Migration: the first run keeps every entry that is on the PC now (nothing here changes). Auto-keep (every 5 s):
        a new local entry is kept and rescanned, so it uploads within seconds. Free up space: only after the server
        confirms it has this PC's latest version (hub api/cloud/insync), then the keep line goes and the local copy
        moves to the Recycle Bin (never a hard delete)
      * the Home Cloud folder (%USERPROFILE%\Home Cloud): an empty "files" folder is re-pointed there (markers only,
        never a user file is moved) and a Desktop shortcut "Home Cloud Files" is made
      * cloud-only files open through a cache (ranged downloads <= 8 MiB, sha256-checked); saved changes and files
        dropped into cloud-only folders go up through a resumable queue (4 MiB chunks, retried with backoff)
      * Obsidian: on a PC with Obsidian every vault in the cloud is kept (untick per vault = free it up)
      * the desktop app: state\status.json every 2 s and commands from state\cmd\*.json (no listening port). The app
        is installed / updated by the 1.0.1 installer, unchanged: web/dl/app.json + web/dl/HomeCloud.zip (SHA-256
        checked) into %LOCALAPPDATA%\Programs\Home Cloud\app, "Home Cloud" shortcuts, opened once after the first
        install, an update waits while the app is open. This agent keeps its own tray icon at all times.
      * 1.0.2: the hub action "send-rt-book" uploads this PC's Reverse Trading book (read-only here; never
        config.json, logs or anything named like a secret)

    PowerShell 5.1 only, no modules. Started by agent.vbs (hidden, no console flash).

    Parameters (test hooks):
      -ClientHome <dir>     default %USERPROFILE%\HomeCloudAgent
      -Once                 one keeper + state + cloud + report cycle, print the computed state JSON to stdout, exit 0
      -NoTray               no tray icon (headless loop, or with -Once)
      -NoSyncthingStart     never start Syncthing (keeper disabled)
      -Library              define the functions only (for dot-sourcing by tests); runs nothing
      -InstallApp           install / update the desktop app from the hub once (join.ps1 uses it), print JSON, exit

    Staging-only hooks (honoured only when the environment variable HUB_STAGING is 1):
      HOMECLOUD_AGENT_NOW             injected clock (unix seconds)
      HOMECLOUD_TAILSCALE_EXE         tailscale.exe replacement used by the diag action
      HOMECLOUD_TEST_PROGRESS_WINDOW  seconds (1-30): the tray opens the sync progress window once (as a left-click
                                      would) when the first Syncthing data is in, and closes it after that many seconds
      HOMECLOUD_TEST_TASKS_FILE       fake scheduled tasks (JSON, as join.ps1); the real cmdlets are never called
      HOMECLOUD_TEST_STARTUP          the Startup folder
      HOMECLOUD_TEST_PYTHON           python.exe for the client-mode check ('none' = no python on this PC)
      HOMECLOUD_TEST_RECYCLE          free up space moves entries into this folder (the real Recycle Bin is never used
                                      in staging; without it a free-up is refused at the last step)
      HOMECLOUD_TEST_RECYCLE_SETTINGS the Recycle Bin settings free up space sees, JSON {"off": true} or {"max_mb": 5}
                                      (live they are read from the registry, read only)
      HOMECLOUD_TEST_OPEN_LOG         "open" / "show in folder" (and "open the app after its first install") are
                                      written to this file instead of starting anything
      HOMECLOUD_TEST_DESKTOP / HOMECLOUD_TEST_STARTMENU   Desktop / Start-menu Programs folders for the shortcuts
                                      (the app's shortcuts: folders under LOCALAPPDATA when these are not set)
      HOMECLOUD_TEST_ONCE_WORK_S      -Once keeps working on cloud jobs (free up, transfers) this many seconds (0-120)

    This file is pure ASCII on purpose (PowerShell 5.1 reads BOM-less files in the ANSI code page).
#>
param(
    [string]$ClientHome = '',
    [switch]$Once,
    [switch]$NoTray,
    [switch]$NoSyncthingStart,
    [switch]$Library,
    [switch]$InstallApp
)

# The hub (hub.py init) reads the version from this exact line.
$script:AgentVersion = '2.0.13'

# ------------------------------------------------------------------------------------------------ constants
$script:HcSecretPattern = '(?i)apikey|api-key|password|token|secret'
$script:HcAllowedActions = @('ping', 'diag', 'rescan', 'restart-sync', 'pause-all', 'resume-all', 'start-sync', 'send-rt-book', 'keep', 'review', 'fs-list', 'fs-read', 'fs-write', 'fs-delete', 'run')
# 2.0.12 remote access (owner request 2026-12-14): Claude in the Home Cloud app works on this PC through the hub.
# Refused HERE, whatever the hub sends: when the hub's latest reply did not say remote_access=true, when the file
# <agent home>\remote-access-off exists on this PC, and for secrets, trading apps and Syncthing's own files.
$script:HcRemoteActions = @('fs-list', 'fs-read', 'fs-write', 'fs-delete', 'run')
$script:HcPullOrderFolders = @('apps', 'rt')   # 2.0.13: smallest waiting files first (app code before big files)
$script:HcRemoteReadMax = 184320       # raw bytes of one fs-read (the base64 of a binary file fits the 256 KB result)
$script:HcRemoteWriteMax = 1048576     # raw bytes of one fs-write
$script:HcRemoteListMax = 2000         # entries of one fs-list
$script:HcRemoteRunMaxS = 600
$script:HcRemoteRunOutMax = 200000     # characters of a run's output (stdout + stderr)
$script:HcStateIntervalS = 3
$script:HcKeeperIntervalS = 10
$script:HcReportIntervalS = 15
$script:HcGraceS = 120                 # server / hub unreachable longer than this -> error
$script:HcContinuityS = 60             # an observation older than this is a gap (agent was not running)
$script:HcSystemErrorWindowS = 600     # Syncthing system errors younger than this make the state red
$script:HcKeeperBackoff = @(10, 30, 60)
$script:HcKeeperLongDelayS = 300
$script:HcKeeperFailLimit = 3
$script:HcMaxOutputBytes = 262144      # action output cap (256 KB)
$script:HcLogMaxBytes = 1048576        # agent.log rotates at 1 MB
$script:HcMaxNotifyIds = 200
$script:HcMutexBase = 'Local\HomeCloudAgent'
$script:HcBusyStates = @('scanning', 'scan-waiting', 'syncing', 'sync-waiting', 'sync-preparing')
$script:HcRateWindowS = 60             # H11: rate = bytes cleared per second over the last 60 s
$script:HcRateMinSpanS = 5             # fewer seconds of samples than this: rate unknown ("estimating...")
$script:HcBigUploadItems = 50          # an upload of more than 50 files ...
$script:HcBigUploadBytes = 209715200   # ... or more than 200 MB gets an "Upload finished" balloon
$script:HcProgressTitle = 'Home Cloud - sync progress'
$script:HcRingColor = '#1A73E8'
$script:HcEngineIntervalS = 120        # money safety: look for a full trading engine on this PC every 2 minutes
$script:HcRoSettleS = 30               # a receive-only folder settled this long with no local change -> send-receive
$script:HcHubTargetTtlS = 30           # the hub's checked Tailscale address is reused this long
$script:HcReviewFilesMax = 15          # local changes listed in the tray review
$script:HcHubTarget = $null            # Resolve-HcHubTarget cache
$script:HcParkPattern = 'Reverse Trading|Hankotrade'   # money-8: autostarts the join parked (join.ps1, L5 step 4)
$script:HcParkSuffix = '.homecloud-disabled'
$script:HcParkCheckS = 600             # look this often whether the parked autostarts may come back
$script:HcAppCheckS = 600              # 1.0.1: look this often whether the Home Cloud app is installed and current
$script:HcAppFirstCheckS = 30          # ... the first look this long after the agent starts
$script:HcAppStatus = ''               # the last result, sent in the report as "app"
$script:HcAppShortcutDirs = $null      # tests: folders for the shortcuts instead of the Desktop and the Start menu
$script:HcDeskFolderName = 'HOME CLOUD DESKTOP'   # 2.0.11: the Desktop folder with the app and the files folder shortcut
$script:HcAppNoStart = $false          # tests: never open the app after the first install
# v2 cloud drive (addendum v2 H12, H13, H14.6, H19)
$script:HcKeepFolders = @('apps', 'files')               # the linked folders with a per-PC keep list (H12.2)
$script:HcKeepMarker = '// ==== Home Cloud keep section' # first line of the PC part of .stignore (U12 templates)
$script:HcKeepEscape = '|'                               # Syncthing's escape character on Windows ('\' separates)
$script:HcKeepSpecial = '[]{}*?!,|'                      # escaped in a keep line (U12 ignore.py, proven on Windows)
$script:HcAlwaysKept = @{ apps = @('.stglobalignore', 'SERVER-APPS.md', 'CLAUDE.md'); files = @('.stglobalignore', '.server') }
$script:HcMarkerNames = @('.stfolder', '.stignore', '.stkeep', '.stglobalignore', '.stversions')
$script:HcKeepHeader = @(
    '// Home Cloud keep list of this computer: what it keeps (downloads and uploads) at the top level of this',
    '// folder. Written by the Home Cloud agent; never synced. Everything not listed stays in the cloud only.')
$script:HcKeepIntervalS = 5             # H12.3: auto-keep looks at the top level of each linked folder this often
$script:HcStatusFileS = 2               # H13: state\status.json for the desktop app
$script:HcChunkUp = 4194304             # H12.8: upload chunks <= 4 MiB
$script:HcChunkDown = 8388608           # H12.8: ranged downloads <= 8 MiB
$script:HcTransferBudgetS = 1.5         # transfers work at most this long per loop turn (status keeps flowing)
$script:HcQueueBackoff = @(5, 15, 30, 60, 120, 300, 600)
$script:HcFreeWaitS = 600               # free up space: wait this long at most for the upload of the entry
$script:HcFreeVerifyS = 120             # ... and this long for Syncthing to take the removed keep line
$script:HcVaultCheckS = 600             # Obsidian: look for vaults in the cloud this often
$script:HcHomeCheckS = 300              # H12.6: the Home Cloud folder is checked this often
$script:HcTemplateRefreshS = 3600       # the PC ignore template is asked from the hub this often
$script:HcCmdMaxAgeS = 3600             # a bridge command older than this is answered "expired"
$script:HcReportSoftMax = 60000         # the hub takes reports up to 64 KiB: longer keep lists go to api/cloud/keep/report
$script:HcLockCheckMax = 5000           # free up space: files checked for "in use" before anything changes
$script:HcFreeCheckMax = 200000         # ... and at most this many files compared with Syncthing's index (more: refused)
$script:HcRecycleShare = 0.04           # free up space: larger than this share of the drive -> refused (H12.4 note);
                                        # also refused when the Recycle Bin is off or smaller (Get-HcRecycleRefusal)
$script:HcRiskyExt = @('.exe', '.com', '.bat', '.cmd', '.ps1', '.psm1', '.psd1', '.vbs', '.vbe', '.js', '.jse', '.wsf',
    '.wsh', '.msi', '.msp', '.scr', '.pif', '.lnk', '.url', '.hta', '.jar', '.reg', '.cpl', '.dll', '.msc', '.inf', '.scf',
    '.application', '.appref-ms', '.appx', '.msix', '.appinstaller', '.website', '.gadget', '.sys', '.psc1', '.ps1xml')

$script:HcScriptPath = $MyInvocation.MyCommand.Path
if (-not $script:HcScriptPath) { $script:HcScriptPath = $PSCommandPath }
if (-not $script:HcLogLock) { $script:HcLogLock = New-Object System.Object }
$script:HcNowOverride = $null
$script:HcApiKey = ''
$script:HcStVersion = @{ start = ''; version = '' }
$script:HcLogSeen = @{}

# ------------------------------------------------------------------------------------------------ paths

function Initialize-HcPaths {
    param([string]$Dir)
    if (-not $Dir) { $Dir = Join-Path $env:USERPROFILE 'HomeCloudAgent' }
    try { $Dir = [System.IO.Path]::GetFullPath($Dir) } catch { }
    $Dir = $Dir.TrimEnd('\')
    $script:HcPaths = @{
        Home       = $Dir
        ClientJson = Join-Path $Dir 'client.json'
        StateJson  = Join-Path $Dir 'state.json'
        Log        = Join-Path $Dir 'agent.log'
        Log1       = Join-Path $Dir 'agent.log.1'
        ApiKey     = Join-Path $Dir 'secrets\apikey.txt'
        StExe      = Join-Path $Dir 'syncthing\syncthing.exe'
        StHome     = Join-Path $Dir 'syncthing-home'
        StLog      = Join-Path $Dir 'syncthing.log'
        AgentPs1   = Join-Path $Dir 'agent.ps1'
        AgentVbs   = Join-Path $Dir 'agent.vbs'
        StopFile   = Join-Path $Dir 'agent.stop'
        # v2 (H12/H13): the cloud drive and the bridge to the desktop app
        StateDir   = Join-Path $Dir 'state'
        StatusJson = Join-Path $Dir 'state\status.json'
        CmdDir     = Join-Path $Dir 'state\cmd'
        QueueJson  = Join-Path $Dir 'state\queue.json'
        DownJson   = Join-Path $Dir 'state\downloads.json'
        CacheJson  = Join-Path $Dir 'state\cache.json'
        CloudJson  = Join-Path $Dir 'state\cloud.json'
        Templates  = Join-Path $Dir 'state\templates'
        CacheDir   = Join-Path $Dir 'cache'
    }
}

function Get-HcDefaultHome {
    $d = Join-Path $env:USERPROFILE 'HomeCloudAgent'
    try { $d = [System.IO.Path]::GetFullPath($d) } catch { }
    return $d.TrimEnd('\')
}

function Get-HcMutexName {
    if ($env:HUB_STAGING -eq '1') { return ($script:HcMutexBase + '-Staging') }
    return $script:HcMutexBase
}

# ------------------------------------------------------------------------------------------------ small helpers

function Get-HcNow {
    if ($null -ne $script:HcNowOverride) { return [int64]$script:HcNowOverride }
    if ($env:HUB_STAGING -eq '1' -and $env:HOMECLOUD_AGENT_NOW) {
        $v = [int64]0
        if ([int64]::TryParse($env:HOMECLOUD_AGENT_NOW, [ref]$v)) { return $v }
    }
    return [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
}

function Format-HcLocalTime {
    param([int64]$Unix)
    if ($Unix -le 0) { return '-' }
    return [DateTimeOffset]::FromUnixTimeSeconds($Unix).ToLocalTime().ToString('HH:mm', [Globalization.CultureInfo]::InvariantCulture)
}

function Find-HcException {
    param($Exception, [type]$Type)
    $e = $Exception
    while ($null -ne $e) {
        if ($Type.IsInstanceOfType($e)) { return $e }
        $e = $e.InnerException
    }
    return $null
}

function Get-HcShortError {
    param($ErrorObject)
    $ex = $null
    if ($ErrorObject -is [System.Management.Automation.ErrorRecord]) { $ex = $ErrorObject.Exception }
    elseif ($ErrorObject -is [System.Exception]) { $ex = $ErrorObject }
    $msg = ''
    if ($ex) {
        while ($ex.InnerException -and ($ex -is [System.Management.Automation.MethodInvocationException] -or
                $ex -is [System.Management.Automation.RuntimeException])) {
            $ex = $ex.InnerException
        }
        $msg = $ex.Message
    } else { $msg = [string]$ErrorObject }
    $msg = ($msg -replace '[\r\n]+', ' ').Trim()
    if ($msg.Length -gt 240) { $msg = $msg.Substring(0, 237) + '...' }
    return $msg
}

function Limit-HcText {
    param([string]$Text, [int]$Max)
    if ($null -eq $Text) { return '' }
    $t = ($Text -replace '[\r\n]+', ' ').Trim()
    if ($t.Length -gt $Max) { $t = $t.Substring(0, [Math]::Max(0, $Max - 3)) + '...' }
    return $t
}

function Limit-HcUtf8Text {
    param([string]$Text, [int]$MaxBytes)
    if ($null -eq $Text) { return '' }
    $enc = New-Object System.Text.UTF8Encoding($false)
    if ($enc.GetByteCount($Text) -le $MaxBytes) { return $Text }
    $marker = "`n[output truncated to 256 KB]"
    $budget = $MaxBytes - $enc.GetByteCount($marker)
    $bytes = $enc.GetBytes($Text)
    $cut = $budget
    # do not cut inside a multi-byte UTF-8 sequence
    while ($cut -gt 0 -and (($bytes[$cut] -band 0xC0) -eq 0x80)) { $cut-- }
    return ($enc.GetString($bytes, 0, $cut) + $marker)
}

function Format-HcBytes {
    param([double]$Bytes)
    $inv = [Globalization.CultureInfo]::InvariantCulture
    if ($Bytes -lt 1024) { return [string]::Format($inv, '{0} B', [int64][Math]::Max(0, $Bytes)) }
    $units = @('KB', 'MB', 'GB', 'TB')
    $v = [double]$Bytes
    $i = -1
    do { $v = $v / 1024.0; $i++ } while ($v -ge 1024 -and $i -lt ($units.Count - 1))
    if ($v -ge 10) { return [string]::Format($inv, '{0:0} {1}', [Math]::Floor($v + 0.5), $units[$i]) }
    return [string]::Format($inv, '{0:0.#} {1}', $v, $units[$i])
}

function Format-HcCount {
    param([int64]$N, [string]$One, [string]$Many)
    if ($N -eq 1) { return ('1 ' + $One) }
    return ('{0} {1}' -f $N, $Many)
}

function Format-HcEta {
    <# Time left for people: ~15 s, ~4 min, ~1 h 20 min, ~2 d 3 h. Empty for $null. #>
    param($Seconds)
    if ($null -eq $Seconds) { return '' }
    $s = [int64]$Seconds
    if ($s -lt 1) { $s = 1 }
    if ($s -lt 60) { return ('~{0} s' -f $s) }
    if ($s -lt 3600) {
        $m = [int64][Math]::Round($s / 60.0, [MidpointRounding]::AwayFromZero)
        if ($m -lt 60) { return ('~{0} min' -f $m) }
        return '~1 h'
    }
    if ($s -lt 86400) {
        $h = [int64][Math]::Floor($s / 3600.0)
        $m = [int64][Math]::Round(($s - $h * 3600) / 60.0, [MidpointRounding]::AwayFromZero)
        if ($m -ge 60) { $h++; $m = 0 }
        if ($h -ge 24) { return '~1 d' }
        if ($m -eq 0) { return ('~{0} h' -f $h) }
        return ('~{0} h {1} min' -f $h, $m)
    }
    $d = [int64][Math]::Floor($s / 86400.0)
    $h = [int64][Math]::Round(($s - $d * 86400) / 3600.0, [MidpointRounding]::AwayFromZero)
    if ($h -ge 24) { $d++; $h = 0 }
    if ($h -eq 0) { return ('~{0} d' -f $d) }
    return ('~{0} d {1} h' -f $d, $h)
}

function Get-HcMonoSeconds {
    <# Monotonic seconds (for the progress sample window; immune to clock changes). #>
    if (-not $script:HcMono) { $script:HcMono = [System.Diagnostics.Stopwatch]::StartNew() }
    return $script:HcMono.Elapsed.TotalSeconds
}

function Get-HcTooltip {
    param([string]$Detail)
    $t = 'Home Cloud: ' + (($Detail -replace '[\r\n]+', ' ').Trim())
    if ($t.Length -gt 63) { $t = $t.Substring(0, 60).TrimEnd() + '...' }
    return $t
}

function Get-HcSha256Hex {
    param([byte[]]$Bytes)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { return ([System.BitConverter]::ToString($sha.ComputeHash($Bytes)) -replace '-', '') }
    finally { $sha.Dispose() }
}

function Test-HcVersionNewer {
    param([string]$Remote, [string]$Local)
    $r = $null; $l = $null
    if (-not [version]::TryParse([string]$Remote, [ref]$r)) { return $false }
    if (-not [version]::TryParse([string]$Local, [ref]$l)) { return $false }
    return ($r -gt $l)
}

function Test-HcSamePath {
    param([string]$A, [string]$B)
    if (-not $A -or -not $B) { return $false }
    try { $A = [System.IO.Path]::GetFullPath($A) } catch { }
    try { $B = [System.IO.Path]::GetFullPath($B) } catch { }
    return [string]::Equals($A.TrimEnd('\', '/'), $B.TrimEnd('\', '/'), [StringComparison]::OrdinalIgnoreCase)
}

# ------------------------------------------------------------------------------------------------ JSON helpers

function ConvertTo-HcHashtable {
    param($InputObject)
    if ($null -eq $InputObject) { return $null }
    if ($InputObject -is [System.Management.Automation.PSCustomObject]) {
        $h = [ordered]@{}
        foreach ($p in $InputObject.PSObject.Properties) { $h[$p.Name] = ConvertTo-HcHashtable $p.Value }
        return $h
    }
    if ($InputObject -is [System.Collections.IDictionary]) {
        $h = [ordered]@{}
        foreach ($k in @($InputObject.Keys)) { $h[[string]$k] = ConvertTo-HcHashtable $InputObject[$k] }
        return $h
    }
    if ($InputObject -is [string]) { return $InputObject }
    if ($InputObject -is [System.Collections.IEnumerable]) {
        $list = New-Object System.Collections.ArrayList
        foreach ($i in $InputObject) { [void]$list.Add((ConvertTo-HcHashtable $i)) }
        return , ($list.ToArray())
    }
    return $InputObject
}

function ConvertFrom-HcJsonText {
    param([string]$Text)
    if (-not $Text) { return $null }
    $t = $Text.TrimStart([char]0xFEFF)
    # the leading comma keeps a top-level JSON array (even an empty one) from being unrolled
    return , (ConvertTo-HcHashtable (ConvertFrom-Json -InputObject $t))
}

function ConvertTo-HcJson {
    param($InputObject)
    return (ConvertTo-Json -InputObject $InputObject -Depth 12 -Compress)
}

function Write-HcFileAtomic {
    param([string]$Path, [string]$Text)
    $enc = New-Object System.Text.UTF8Encoding($false)
    $tmp = $Path + '.tmp'
    [System.IO.File]::WriteAllText($tmp, $Text, $enc)
    if ([System.IO.File]::Exists($Path)) {
        try { [System.IO.File]::Replace($tmp, $Path, $null) ; return }
        catch { [System.IO.File]::Copy($tmp, $Path, $true); [System.IO.File]::Delete($tmp); return }
    }
    [System.IO.File]::Move($tmp, $Path)
}

# ------------------------------------------------------------------------------------------------ log

function Test-HcSecretLine {
    param([string]$Line)
    if ($null -eq $Line) { return $false }
    if ($Line -match $script:HcSecretPattern) { return $true }
    if ($script:HcApiKey -and $script:HcApiKey.Length -ge 6 -and $Line.Contains($script:HcApiKey)) { return $true }
    return $false
}

function Select-HcSafeLines {
    <# Drops every line matching (?i)apikey|api-key|password|token|secret (and any line holding the API key). #>
    param([string[]]$Lines)
    $out = New-Object System.Collections.Generic.List[string]
    foreach ($l in @($Lines)) {
        if ($null -eq $l) { continue }
        if (Test-HcSecretLine $l) { continue }
        $out.Add([string]$l)
    }
    return , ($out.ToArray())
}

function Write-HcLog {
    param([string]$Message, [string]$Level = 'INFO')
    if (-not $script:HcPaths) { return }
    if (Test-HcSecretLine $Message) { return }      # never log anything that looks like a secret
    $line = '{0} [{1}] {2}{3}' -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss', [Globalization.CultureInfo]::InvariantCulture),
        $Level, (($Message -replace '[\r\n]+', ' ').Trim()), "`r`n"
    $lock = $script:HcLogLock
    [System.Threading.Monitor]::Enter($lock)
    try {
        $path = $script:HcPaths.Log
        if (-not [System.IO.Directory]::Exists($script:HcPaths.Home)) { return }
        try {
            $fi = New-Object System.IO.FileInfo($path)
            if ($fi.Exists -and $fi.Length -ge $script:HcLogMaxBytes) {
                if ([System.IO.File]::Exists($script:HcPaths.Log1)) { [System.IO.File]::Delete($script:HcPaths.Log1) }
                [System.IO.File]::Move($path, $script:HcPaths.Log1)
            }
        } catch { }
        try { [System.IO.File]::AppendAllText($path, $line, (New-Object System.Text.UTF8Encoding($false))) } catch { }
    } finally { [System.Threading.Monitor]::Exit($lock) }
}

function Write-HcLogLimited {
    <# Logs a repeating message at most once per 5 minutes. #>
    param([string]$Key, [string]$Message, [string]$Level = 'WARN')
    $now = [DateTime]::UtcNow
    if ($script:HcLogSeen.ContainsKey($Key) -and ($now - $script:HcLogSeen[$Key]).TotalSeconds -lt 300) { return }
    if ($script:HcLogSeen.Count -ge 200) { $script:HcLogSeen.Clear() }   # keys can carry error text: keep it bounded
    $script:HcLogSeen[$Key] = $now
    Write-HcLog $Message $Level
}

function Get-HcTailLines {
    param([string]$Path, [int]$Count, [int]$MaxBytes = 524288)
    if (-not $Path -or -not [System.IO.File]::Exists($Path)) { return , ([string[]]@()) }
    $fs = $null
    try {
        $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
        $fs = New-Object System.IO.FileStream($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, $share)
        $len = $fs.Length
        $start = [Math]::Max([int64]0, $len - $MaxBytes)
        [void]$fs.Seek($start, [System.IO.SeekOrigin]::Begin)
        $n = [int]($len - $start)
        $buf = New-Object byte[] $n
        $read = 0
        while ($read -lt $n) {
            $r = $fs.Read($buf, $read, $n - $read)
            if ($r -le 0) { break }
            $read += $r
        }
        $text = [System.Text.Encoding]::UTF8.GetString($buf, 0, $read)
    } catch {
        return , ([string[]]@('(could not read ' + [System.IO.Path]::GetFileName($Path) + ': ' + (Get-HcShortError $_) + ')'))
    } finally { if ($fs) { $fs.Dispose() } }
    $lines = $text -split "\r?\n"
    $list = New-Object System.Collections.Generic.List[string]
    $first = $true
    foreach ($l in $lines) {
        if ($first -and $start -gt 0) { $first = $false; continue }   # partial first line
        $first = $false
        $list.Add($l)
    }
    while ($list.Count -gt 0 -and $list[$list.Count - 1] -eq '') { $list.RemoveAt($list.Count - 1) }
    if ($list.Count -gt $Count) { $list.RemoveRange(0, $list.Count - $Count) }
    return , ($list.ToArray())
}

# ------------------------------------------------------------------------------------------------ HTTP

function Invoke-HcHttp {
    param(
        [string]$Method = 'GET',
        [string]$Url,
        [hashtable]$Headers = $null,
        [byte[]]$Body = $null,
        [string]$ContentType = 'application/json; charset=utf-8',
        [int]$TimeoutMs = 5000,
        [int]$MaxBytes = 8388608,
        [string]$HostHeader = ''
    )
    $result = @{ status = 0; body = ''; bytes = $null; error = ''; headers = @{} }
    $resp = $null
    try {
        $req = [System.Net.HttpWebRequest]([System.Net.WebRequest]::Create($Url))
        $req.Method = $Method
        if ($HostHeader) { $req.Host = $HostHeader }
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.Proxy = $null
        $req.KeepAlive = $false
        $req.AllowAutoRedirect = $false
        $req.UserAgent = 'HomeCloudAgent/' + $script:AgentVersion
        $req.ServicePoint.Expect100Continue = $false
        if ($Headers) {
            foreach ($k in $Headers.Keys) {
                # (Range is a restricted header in .NET: set through AddRange; "bytes=<from>-<to>" only)
                if ([string]$k -ieq 'Range' -and [string]$Headers[$k] -match '^bytes=(\d+)-(\d+)$') { $req.AddRange([int64]$Matches[1], [int64]$Matches[2]) }
                else { $req.Headers[[string]$k] = [string]$Headers[$k] }
            }
        }
        if ($null -ne $Body) {
            $req.ContentType = $ContentType
            $req.ContentLength = $Body.Length
            $rs = $req.GetRequestStream()
            try { $rs.Write($Body, 0, $Body.Length) } finally { $rs.Dispose() }
        } elseif ($Method -ne 'GET') {
            $req.ContentLength = 0
        }
        try { $resp = $req.GetResponse() }
        catch {
            $we = Find-HcException $_.Exception ([System.Net.WebException])
            if ($we -and $we.Response) { $resp = $we.Response } else { throw }
        }
        $result.status = [int]$resp.StatusCode
        try { foreach ($hk in @($resp.Headers.AllKeys)) { $result.headers[([string]$hk).ToLowerInvariant()] = [string]$resp.Headers[$hk] } } catch { }
        $stream = $resp.GetResponseStream()
        $ms = New-Object System.IO.MemoryStream
        $buf = New-Object byte[] 65536
        while ($true) {
            $n = $stream.Read($buf, 0, $buf.Length)
            if ($n -le 0) { break }
            if (($ms.Length + $n) -gt $MaxBytes) { throw ('response larger than {0} bytes' -f $MaxBytes) }
            $ms.Write($buf, 0, $n)
        }
        $result.bytes = $ms.ToArray()
        $result.body = [System.Text.Encoding]::UTF8.GetString($result.bytes)
    } catch {
        $result.error = Get-HcShortError $_
    } finally {
        if ($resp) { try { $resp.Close() } catch { } }
    }
    return $result
}

function Get-HcGuiBase {
    param([string]$Gui)
    $g = $Gui.Trim()
    if ($g -notmatch '^https?://') { $g = 'http://' + $g }
    $u = [Uri]$g
    $h = $u.Host.ToLowerInvariant()
    if ($h -ne '127.0.0.1' -and $h -ne 'localhost' -and $h -ne '[::1]' -and $h -ne '::1') {
        throw ('client.json gui must be a local address (127.0.0.1), got ' + $u.Host)
    }
    return ('{0}://{1}:{2}' -f $u.Scheme, $u.Host, $u.Port)
}

function Get-HcNormalizedHub {
    param([string]$Hub)
    $h = $Hub.Trim()
    if ($h -notmatch '^https?://[^\s/]+') { throw 'client.json hub is not an http(s) address' }
    if (-not $h.EndsWith('/')) { $h += '/' }
    return $h
}

function Test-HcTailnetIp {
    <# a Tailscale address (100.64.0.0/10 or fd7a:115c:a1e0::/48) or this PC itself (loopback: a local test hub) #>
    param($Ip)
    if ($null -eq $Ip) { return $false }
    if ([System.Net.IPAddress]::IsLoopback($Ip)) { return $true }
    if ($Ip.IsIPv4MappedToIPv6) { $Ip = $Ip.MapToIPv4() }
    $b = $Ip.GetAddressBytes()
    if ($b.Length -eq 4) { return ($b[0] -eq 100 -and $b[1] -ge 64 -and $b[1] -le 127) }
    if ($b.Length -eq 16) { return ($b[0] -eq 0xFD -and $b[1] -eq 0x7A -and $b[2] -eq 0x11 -and $b[3] -eq 0x5C -and $b[4] -eq 0xA1 -and $b[5] -eq 0xE0) }
    return $false
}

function Test-HcLocalTailnet {
    <# true when this PC itself has a Tailscale address on a working network interface (Tailscale is connected). Only
       then does a 100.64.0.0/10 address go into the tailnet; otherwise the local router would carry it. Staging:
       HOMECLOUD_TEST_LOCAL_TAILNET=1 / 0 decides. Same rule as join.ps1. #>
    if ($env:HUB_STAGING -eq '1' -and ($env:HOMECLOUD_TEST_LOCAL_TAILNET -eq '1' -or $env:HOMECLOUD_TEST_LOCAL_TAILNET -eq '0')) {
        return ($env:HOMECLOUD_TEST_LOCAL_TAILNET -eq '1')
    }
    try {
        foreach ($ni in [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
            if ($ni.OperationalStatus -ne [System.Net.NetworkInformation.OperationalStatus]::Up) { continue }
            foreach ($ua in $ni.GetIPProperties().UnicastAddresses) {
                $a = $ua.Address
                if (-not [System.Net.IPAddress]::IsLoopback($a) -and (Test-HcTailnetIp $a)) { return $true }
            }
        }
    } catch { }
    return $false
}

function Resolve-HcHubTarget {
    <#
        Security: the agent talks to the hub only over Tailscale. Off the tailnet (Tailscale off or signed out, public
        Wi-Fi) the single-label name "asus" falls back to LLMNR / NetBIOS / mDNS, which anyone on that network can
        answer - and the hub's replies can replace agent.ps1. So the hub name is resolved here (then client.json's
        server_fqdn, the MagicDNS name, when the short name gives no Tailscale address, e.g. a home router that also
        knows "asus"), a Tailscale address is picked (IPv4 first; loopback only for a local test hub) and the request
        goes to THAT address with the original Host header, only while Tailscale is connected on this PC. No
        Tailscale address = no request. Returns @{ ok; base; host; error } (cached 30 s).
    #>
    param($Cfg, [switch]$Fresh)
    $now = Get-HcMonoSeconds
    $c = $script:HcHubTarget
    if (-not $Fresh -and $c -and $c.hub -eq [string]$Cfg.hub -and ($now - [double]$c.at) -lt $script:HcHubTargetTtlS -and $now -ge [double]$c.at) { return $c }
    $res = @{ ok = $false; hub = [string]$Cfg.hub; base = ''; host = ''; error = ''; at = $now }
    try {
        $u = [Uri]([string]$Cfg.hub)
        $h = $u.DnsSafeHost
        $names = @($h)
        $one = $null
        $isIp = [System.Net.IPAddress]::TryParse($h, [ref]$one)
        $fq = ([string]$Cfg.server_fqdn).Trim().TrimEnd('.')
        if (-not $isIp -and $fq -and $fq -ne $h -and $fq -match '^[A-Za-z0-9.\-]+$') { $names += $fq }
        $pick = @(); $seen = @()
        foreach ($n in $names) {
            $ips = @()
            if ($isIp) { $ips = @($one) }
            else { try { $ips = @([System.Net.Dns]::GetHostAddresses($n)) } catch { $ips = @() } }
            $seen += @($ips | ForEach-Object { $_.ToString() })
            $good = @($ips | Where-Object { Test-HcTailnetIp $_ })
            $pick = @($good | Where-Object { $_.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork }) + @($good | Where-Object { $_.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork })
            if ($pick.Count -gt 0) { break }
        }
        $loop = ($pick.Count -gt 0 -and [System.Net.IPAddress]::IsLoopback($pick[0]))
        if ($pick.Count -eq 0) {
            $seenText = ($seen -join ', ')
            if (-not $seenText) { $seenText = 'no address' }
            $res.error = ("the server name {0} resolves to {1}, not to a Tailscale address - is Tailscale running and signed in on this PC?" -f ($names -join ' / '), $seenText)
        } elseif (-not $loop -and -not (Test-HcLocalTailnet)) {
            $res.error = 'Tailscale is not connected on this PC (it has no Tailscale address); Home Cloud waits for it'
        } elseif ($u.Scheme -eq 'https') {
            # TLS proves the server by its name: keep the name (a certificate is not issued for the IP)
            $res.base = [string]$Cfg.hub
            $res.ok = $true
        } else {
            $ip = $pick[0]
            if ($ip.IsIPv4MappedToIPv6) { $ip = $ip.MapToIPv4() }
            $ipText = $ip.ToString()
            if ($ip.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetworkV6) { $ipText = '[' + ($ipText -replace '%.*$', '') + ']' }
            $res.base = '{0}://{1}:{2}{3}' -f $u.Scheme, $ipText, $u.Port, $u.AbsolutePath
            if (-not $res.base.EndsWith('/')) { $res.base += '/' }
            $res.host = $u.Authority
            $res.ok = $true
        }
    } catch {
        $res.error = 'the server name in client.json cannot be resolved: ' + (Get-HcShortError $_)
    }
    $script:HcHubTarget = $res
    return $res
}

function Invoke-HcHubHttp {
    <# A request to the hub through its checked Tailscale address (Resolve-HcHubTarget); POSTs carry X-HUB. #>
    param($Cfg, [string]$Method = 'GET', [string]$Path, [byte[]]$Body = $null, [int]$TimeoutMs = 10000, [int]$MaxBytes = 8388608,
        [string]$ContentType = 'application/json; charset=utf-8', [hashtable]$Headers = $null)
    $t = Resolve-HcHubTarget $Cfg
    if (-not $t.ok) { return @{ status = 0; body = ''; bytes = $null; error = $t.error; headers = @{} } }
    $headers = @{}
    if ($Headers) { foreach ($k in $Headers.Keys) { $headers[$k] = $Headers[$k] } }
    if ($Method -ne 'GET') { $headers['X-HUB'] = '1' }
    return (Invoke-HcHttp -Method $Method -Url ($t.base + $Path.TrimStart('/')) -Headers $headers -Body $Body -TimeoutMs $TimeoutMs -MaxBytes $MaxBytes -HostHeader $t.host -ContentType $ContentType)
}

function Invoke-HcSt {
    <# Syncthing REST call with the API key. Returns @{ok; status; data; error}. -BodyObject is sent as JSON. #>
    param($Cfg, [string]$Path, [string]$Method = 'GET', [int]$TimeoutMs = 5000, $BodyObject = $null, [int]$MaxBytes = 8388608)
    $body = $null
    if ($null -ne $BodyObject) { $body = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $BodyObject)) }
    $r = Invoke-HcHttp -Method $Method -Url ($Cfg.gui_base + $Path) -Headers @{ 'X-API-Key' = $script:HcApiKey } -TimeoutMs $TimeoutMs -Body $body -MaxBytes $MaxBytes
    $res = @{ ok = ($r.status -ge 200 -and $r.status -lt 300); status = $r.status; data = $null; error = $r.error; body = $r.body }
    if (-not $res.error -and -not $res.ok) { $res.error = ('HTTP {0} {1}' -f $r.status, (Limit-HcText $r.body 120)) }
    if ($res.ok -and $r.body -and $r.body.Trim()) {
        try { $res.data = ConvertFrom-HcJsonText $r.body } catch { $res.data = $null }
    }
    return $res
}

function Get-HcEsc { param([string]$S) return [Uri]::EscapeDataString([string]$S) }

# ------------------------------------------------------------------------------------------------ config + memory

function Read-HcClientConfig {
    param([string]$Path)
    if (-not [System.IO.File]::Exists($Path)) { throw 'client.json is missing' }
    $c = ConvertFrom-HcJsonText ([System.IO.File]::ReadAllText($Path))
    if ($null -eq $c -or -not ($c -is [System.Collections.IDictionary])) { throw 'client.json is not a JSON object' }
    $cfg = @{
        name             = [string]$c['name']
        computer         = [string]$env:COMPUTERNAME
        server           = [string]$c['server']
        server_fqdn      = [string]$c['server_fqdn']
        hub              = Get-HcNormalizedHub ([string]$c['hub'])
        gui              = [string]$c['gui']
        gui_base         = ''
        device_id        = [string]$c['device_id']
        server_device_id = [string]$c['server_device_id']
        files_root       = [string]$c['files_root']
        apps_root        = [string]$c['apps_root']
        parked           = $c['parked']                  # money-8: what the join parked (or $null)
        folder_ids       = @()
        folder_paths     = @{}
        extra            = [ordered]@{}
    }
    if (-not $cfg.name) { $cfg.name = ([string]$env:COMPUTERNAME).ToLowerInvariant() }
    if (-not $cfg.server) { $cfg.server = 'asus' }
    if (-not $cfg.gui) { $cfg.gui = '127.0.0.1:8384' }
    $cfg.gui_base = Get-HcGuiBase $cfg.gui
    $ids = New-Object System.Collections.Generic.List[string]
    $f = $c['folders']
    if ($f -is [System.Collections.IDictionary]) {
        foreach ($k in @('apps', 'files', 'rt')) {
            $v = $f[$k]
            if ($v -is [string] -and $v) { $ids.Add($k); $cfg.folder_paths[$k] = $v }
        }
        $ex = $f['extra']
        if ($ex -is [System.Collections.IDictionary]) {
            foreach ($k in @($ex.Keys)) { if ($k) { $cfg.extra[[string]$k] = [string]$ex[$k] } }
        }
    } else {
        if ($cfg.apps_root) { $ids.Add('apps'); $cfg.folder_paths['apps'] = $cfg.apps_root }
        if ($cfg.files_root) { $ids.Add('files'); $cfg.folder_paths['files'] = $cfg.files_root }
    }
    $cfg.folder_ids = $ids.ToArray()
    return $cfg
}

function Read-HcApiKey {
    $p = $script:HcPaths.ApiKey
    if (-not [System.IO.File]::Exists($p)) { return '' }
    return ([System.IO.File]::ReadAllText($p)).Trim()
}

function New-HcMemory {
    return [ordered]@{
        schema                = 1
        agent_version         = $script:AgentVersion
        pid                   = [int64]0
        started_at            = [int64]0
        state                 = 'starting'
        detail                = ''
        since                 = [int64]0
        state_at              = [int64]0
        open_questions        = [int64]0
        not_joined            = $false
        server_disc_since     = [int64]0
        server_disc_seen      = [int64]0
        hub_fail_since        = [int64]0
        hub_fail_seen         = [int64]0
        hub_last_error        = ''
        hub_ok_at             = [int64]0
        last_report_at        = [int64]0
        shown_notify          = (New-Object System.Collections.Generic.List[string])
        update_failed_version = ''
        update_failed_at      = [int64]0
    }
}

function Read-HcMemory {
    $m = New-HcMemory
    $p = $script:HcPaths.StateJson
    if (-not [System.IO.File]::Exists($p)) { return $m }
    try {
        $j = ConvertFrom-HcJsonText ([System.IO.File]::ReadAllText($p))
        if (-not ($j -is [System.Collections.IDictionary])) { throw 'not an object' }
        foreach ($k in @($m.Keys)) {
            if (-not $j.Contains($k) -or $k -eq 'schema' -or $k -eq 'agent_version') { continue }
            $v = $j[$k]
            if ($k -eq 'shown_notify') {
                foreach ($id in @($v)) { if ($id -is [string] -and $id) { $m.shown_notify.Add($id) } }
                while ($m.shown_notify.Count -gt $script:HcMaxNotifyIds) { $m.shown_notify.RemoveAt(0) }
            } elseif ($m[$k] -is [bool]) { $m[$k] = [bool]$v }
            elseif ($m[$k] -is [int64]) { try { $m[$k] = [int64]$v } catch { $m[$k] = [int64]0 } }
            else { $m[$k] = [string]$v }
        }
    } catch {
        Write-HcLog ('state.json could not be read, starting fresh: ' + (Get-HcShortError $_)) 'WARN'
    }
    return $m
}

function Save-HcMemory {
    param($Mem)
    if (-not $Mem) { return }
    $copy = [ordered]@{}
    foreach ($k in @($Mem.Keys)) {
        if ($k -eq 'shown_notify') { $copy[$k] = [string[]]($Mem.shown_notify.ToArray()) }
        else { $copy[$k] = $Mem[$k] }
    }
    $copy['agent_version'] = $script:AgentVersion
    $json = ConvertTo-HcJson $copy
    if ($script:Hc -and $script:Hc.last_saved -eq $json) { return }
    try {
        if (-not [System.IO.Directory]::Exists($script:HcPaths.Home)) { return }
        Write-HcFileAtomic -Path $script:HcPaths.StateJson -Text $json
        if ($script:Hc) { $script:Hc.last_saved = $json }
    } catch {
        Write-HcLogLimited 'save-state' ('Could not write state.json: ' + (Get-HcShortError $_))
    }
}

# ------------------------------------------------------------------------------------------------ Syncthing state

function Test-HcSyncthingHealth {
    param($Cfg)
    $r = Invoke-HcHttp -Url ($Cfg.gui_base + '/rest/noauth/health') -TimeoutMs 3000
    return ($r.status -eq 200 -and $r.body -match 'OK')
}

function Resolve-HcFolderIds {
    param($Cfg, $StFolders)
    $ids = New-Object System.Collections.Generic.List[string]
    foreach ($id in @($Cfg.folder_ids)) { if ($id -and -not $ids.Contains($id)) { $ids.Add($id) } }
    foreach ($k in @($Cfg.extra.Keys)) {
        $p = [string]$Cfg.extra[$k]
        if ($StFolders -and $StFolders.Contains($k)) { if (-not $ids.Contains($k)) { $ids.Add($k) }; continue }
        if ($StFolders -and $p) {
            foreach ($sid in @($StFolders.Keys)) {
                if (Test-HcSamePath $StFolders[$sid].path $p) { if (-not $ids.Contains($sid)) { $ids.Add($sid) }; break }
            }
        }
    }
    if ($ids.Count -eq 0 -and $StFolders) {
        foreach ($sid in @($StFolders.Keys)) {
            $shared = $false
            foreach ($d in @($StFolders[$sid].devices)) { if ($d -eq $Cfg.server_device_id) { $shared = $true } }
            if ($shared) { $ids.Add($sid) }
        }
    }
    return , ($ids.ToArray())
}

function New-HcFolderEntry {
    param([string]$Id, [string]$Label)
    if (-not $Label) { $Label = $Id }
    return @{
        id = $Id; label = $Label; state = 'unknown'; paused = $false
        need_files = [int64]0; need_bytes = [int64]0; need_items = [int64]0
        server_completion = $null; server_need_bytes = [int64]0; server_need_items = [int64]0; remote_state = ''
        pull_errors = [int64]0; error = ''; folder_errors = @()
        # H11 progress inputs: db/status (download side) and db/completion for the server (upload side)
        status_known = $false; global_bytes = [int64]0; global_items = [int64]0; need_deletes = [int64]0
        completion_known = $false; server_global_bytes = [int64]0; server_global_items = [int64]0; server_need_deletes = [int64]0
        # spec 3.6: a receive-only folder never sends; ro_changed = its local changes that are not being sent
        folder_type = ''; ro_changed = [int64]0
        # v2 H12.4: this PC's own index sequence (db/status "sequence"); the hub's insync check compares it
        sequence = $null
    }
}

function Get-HcSyncthingSnapshot {
    <# Reads everything the state machine needs from the local Syncthing REST API. #>
    param($Cfg)
    $snap = @{
        running = $false; health_error = ''; rest_error = ''; version = ''; uptime_s = [int64]0; my_id = ''
        server_known = $false; server_connected = $false; server_paused = $false; server_address = ''
        server_dial_error = ''; folders = @(); system_errors = @(); devices = @()
        total_in_bytes = [int64]-1; total_out_bytes = [int64]-1
        local_engines = @()       # filled by the status cycle from the engine probe (Get-HcLocalEngines)
    }
    $unknown = New-Object System.Collections.Generic.List[object]
    foreach ($id in @($Cfg.folder_ids) + @($Cfg.extra.Keys)) { if ($id) { $unknown.Add((New-HcFolderEntry $id $id)) } }
    $snap.folders = $unknown.ToArray()

    $h = Invoke-HcHttp -Url ($Cfg.gui_base + '/rest/noauth/health') -TimeoutMs 3000
    if (-not ($h.status -eq 200 -and $h.body -match 'OK')) {
        $snap.health_error = $h.error
        if (-not $snap.health_error) { $snap.health_error = 'HTTP ' + $h.status }
        return $snap
    }
    $snap.running = $true
    if (-not $script:HcApiKey) {
        $snap.rest_error = 'The Syncthing key file (secrets\apikey.txt) is missing on this PC (run the join line again)'
        return $snap
    }
    $st = Invoke-HcSt -Cfg $Cfg -Path '/rest/system/status'
    if ($st.status -eq 401 -or $st.status -eq 403) {
        $snap.rest_error = "Syncthing refused the agent's key (secrets\apikey.txt). Run the join line again."
        return $snap
    }
    if (-not $st.ok -or -not ($st.data -is [System.Collections.IDictionary])) {
        $snap.rest_error = 'Syncthing is not answering its status request: ' + $st.error
        return $snap
    }
    $snap.my_id = [string]$st.data['myID']
    try { $snap.uptime_s = [int64]$st.data['uptime'] } catch { }
    $ld = $st.data['lastDialStatus']
    if ($ld -is [System.Collections.IDictionary]) {
        $best = ''
        foreach ($addr in @($ld.Keys)) {
            $e = $ld[$addr]
            if ($e -is [System.Collections.IDictionary] -and $e['error']) {
                $w = [string]$e['when']
                if ($w -ge $best) { $best = $w; $snap.server_dial_error = ('{0}: {1}' -f $addr, $e['error']) }
            }
        }
    }
    $start = [string]$st.data['startTime']
    if ($script:HcStVersion.start -ne $start -or -not $script:HcStVersion.version) {
        $v = Invoke-HcSt -Cfg $Cfg -Path '/rest/system/version'
        if ($v.ok -and $v.data) { $script:HcStVersion = @{ start = $start; version = [string]$v.data['version'] } }
    }
    $snap.version = [string]$script:HcStVersion.version

    $c = Invoke-HcSt -Cfg $Cfg -Path '/rest/system/connections'
    $devs = New-Object System.Collections.Generic.List[object]
    if ($c.ok -and $c.data -and ($c.data['connections'] -is [System.Collections.IDictionary])) {
        foreach ($id in @($c.data['connections'].Keys)) {
            $e = $c.data['connections'][$id]
            $d = @{ id = [string]$id; connected = [bool]$e['connected']; paused = [bool]$e['paused']
                address = [string]$e['address']; client = [string]$e['clientVersion'] }
            $devs.Add($d)
            if ($Cfg.server_device_id -and $id -eq $Cfg.server_device_id) {
                $snap.server_known = $true
                $snap.server_connected = $d.connected
                $snap.server_paused = $d.paused
                $snap.server_address = $d.address
            }
        }
        $tot = $c.data['total']
        if ($tot -is [System.Collections.IDictionary]) {
            try { $snap.total_in_bytes = [int64]$tot['inBytesTotal']; $snap.total_out_bytes = [int64]$tot['outBytesTotal'] }
            catch { $snap.total_in_bytes = [int64]-1; $snap.total_out_bytes = [int64]-1 }
        }
    }
    $snap.devices = $devs.ToArray()

    $stFolders = $null
    $cf = Invoke-HcSt -Cfg $Cfg -Path '/rest/config/folders'
    if ($cf.ok -and $null -ne $cf.data) {
        $stFolders = [ordered]@{}
        foreach ($fo in @($cf.data)) {
            if (-not ($fo -is [System.Collections.IDictionary])) { continue }
            $devIds = @()
            foreach ($dd in @($fo['devices'])) { if ($dd -is [System.Collections.IDictionary]) { $devIds += [string]$dd['deviceID'] } }
            $stFolders[[string]$fo['id']] = @{ label = [string]$fo['label']; path = [string]$fo['path']
                paused = [bool]$fo['paused']; devices = $devIds; type = [string]$fo['type'] }
        }
    }
    $folders = New-Object System.Collections.Generic.List[object]
    foreach ($id in (Resolve-HcFolderIds -Cfg $Cfg -StFolders $stFolders)) {
        $label = $id
        if ($stFolders -and $stFolders.Contains($id) -and $stFolders[$id].label) { $label = $stFolders[$id].label }
        $f = New-HcFolderEntry $id $label
        if ($stFolders -and -not $stFolders.Contains($id)) {
            $f.state = 'error'
            $f.error = ("folder '{0}' is not set up in Syncthing on this PC (run the join line again)" -f $id)
            $folders.Add($f); continue
        }
        if ($stFolders -and $stFolders.Contains($id)) { $f.folder_type = [string]$stFolders[$id].type }
        if ($stFolders -and $stFolders[$id].paused) { $f.state = 'paused'; $f.paused = $true; $folders.Add($f); continue }
        $ds = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/status?folder=' + (Get-HcEsc $id))
        if ($ds.status -eq 404) {
            $f.state = 'error'; $f.error = ("Syncthing has no folder '{0}'" -f $id)
        } elseif ($ds.ok -and ($ds.data -is [System.Collections.IDictionary])) {
            $d = $ds.data
            $f.state = [string]$d['state']
            $f.need_files = [int64]$d['needFiles']
            $f.need_bytes = [int64]$d['needBytes']
            $f.need_items = [int64]$d['needTotalItems']
            $f.pull_errors = [int64]$d['pullErrors']
            $f.error = [string]$d['error']
            if (-not $f.error -and $d['invalid']) { $f.error = [string]$d['invalid'] }
            try {
                $f.ro_changed = [int64]$d['receiveOnlyChangedFiles'] + [int64]$d['receiveOnlyChangedDirectories'] +
                    [int64]$d['receiveOnlyChangedSymlinks'] + [int64]$d['receiveOnlyChangedDeletes']
            } catch { $f.ro_changed = [int64]0 }
            if ($d.Contains('sequence')) { try { $f.sequence = [int64]$d['sequence'] } catch { $f.sequence = $null } }
            try {
                $f.global_bytes = [int64]$d['globalBytes']
                $f.need_deletes = [int64]$d['needDeletes']
                if ($d.Contains('globalTotalItems')) { $f.global_items = [int64]$d['globalTotalItems'] }
                else { $f.global_items = [int64]$d['globalFiles'] + [int64]$d['globalDirectories'] + [int64]$d['globalSymlinks'] }
                $f.status_known = $true
            } catch { $f.status_known = $false }
        }
        if ($Cfg.server_device_id) {
            $cp = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/completion?folder=' + (Get-HcEsc $id) + '&device=' + (Get-HcEsc $Cfg.server_device_id))
            if ($cp.ok -and ($cp.data -is [System.Collections.IDictionary])) {
                try { $f.server_completion = [double]$cp.data['completion'] } catch { }
                $f.server_need_bytes = [int64]$cp.data['needBytes']
                $f.server_need_items = [int64]$cp.data['needItems']
                $f.remote_state = [string]$cp.data['remoteState']
                try {
                    $f.server_need_deletes = [int64]$cp.data['needDeletes']
                    $f.server_global_bytes = [int64]$cp.data['globalBytes']
                    $f.server_global_items = [int64]$cp.data['globalItems']
                    $f.completion_known = $true
                } catch { $f.completion_known = $false }
            }
        }
        if ($f.pull_errors -gt 0) {
            $fe = Invoke-HcSt -Cfg $Cfg -Path ('/rest/folder/errors?folder=' + (Get-HcEsc $id))
            $list = New-Object System.Collections.Generic.List[object]
            if ($fe.ok -and $fe.data -and $null -ne $fe.data['errors']) {
                foreach ($e in @($fe.data['errors'])) {
                    if ($list.Count -ge 10) { break }
                    if ($e -is [System.Collections.IDictionary]) { $list.Add(@{ path = [string]$e['path']; error = [string]$e['error'] }) }
                }
            }
            $f.folder_errors = $list.ToArray()
        }
        $folders.Add($f)
    }
    $snap.folders = $folders.ToArray()

    $se = Invoke-HcSt -Cfg $Cfg -Path '/rest/system/error'
    $sysErrs = New-Object System.Collections.Generic.List[object]
    if ($se.ok -and $se.data -and $null -ne $se.data['errors']) {
        foreach ($e in @($se.data['errors'])) {
            if (-not ($e -is [System.Collections.IDictionary])) { continue }
            $when = [int64]0
            try {
                $when = [DateTimeOffset]::Parse([string]$e['when'], [Globalization.CultureInfo]::InvariantCulture).ToUnixTimeSeconds()
            } catch { }
            $sysErrs.Add(@{ when = $when; message = [string]$e['message'] })
        }
    }
    $snap.system_errors = $sysErrs.ToArray()
    return $snap
}

# ------------------------------------------------------------------------------------------------ local trading engines

function Get-HcEnginePortMap {
    <# kind -> port of the trading apps' engines on THIS PC. Staging: only HOMECLOUD_TEST_ENGINE_PORTS
       ("rt=19181;hanko=19182"), never the live ports. #>
    $map = [ordered]@{}
    if ($env:HUB_STAGING -eq '1') {
        $live = @(8770, 8771, 8784, 9770, 9771, 9784, 8790, 9700)
        foreach ($pair in ([string]$env:HOMECLOUD_TEST_ENGINE_PORTS -split ';')) {
            $kv = $pair -split '=', 2
            if ($kv.Count -eq 2 -and $kv[1].Trim() -match '^\d+$' -and -not ($live -contains [int]$kv[1].Trim())) {
                $map[$kv[0].Trim().ToLowerInvariant()] = [int]$kv[1].Trim()
            }
        }
        return $map
    }
    $map['rt'] = 8770
    $map['hanko'] = 8784
    return $map
}

function Get-HcEngineName {
    param([string]$Kind)
    $n = @{ rt = 'Reverse Trading'; hanko = 'Hankotrade' }[$Kind]
    if ($n) { return $n }
    return $Kind
}

function Test-HcEngineStatusText {
    <# /api/status of a full (standalone) trading engine: "mirror" present, not client mode, and not a guarded copy
       that says engine.is_engine = false (a standby screen never trades). Same rule as join.ps1. #>
    param([string]$Text)
    $j = $null
    try { $j = ConvertFrom-HcJsonText $Text } catch { return $false }
    if (-not ($j -is [System.Collections.IDictionary])) { return $false }
    if (-not $j.Contains('mirror')) { return $false }
    if ($j['client_mode'] -is [bool] -and $j['client_mode']) { return $false }
    $e = $j['engine']
    if ($e -is [System.Collections.IDictionary] -and $e['is_engine'] -is [bool] -and -not $e['is_engine']) { return $false }
    return $true
}

function Get-HcLocalEngines {
    <# Money safety (only asus places orders): the engine ports on THIS PC that answer /api/status as a full engine,
       e.g. an old Reverse Trading started again by its boot task. Emits @{ kind; port; name } per engine (callers
       wrap the call in @()). #>
    $out = New-Object System.Collections.Generic.List[object]
    $map = Get-HcEnginePortMap
    foreach ($k in @($map.Keys)) {
        $r = Invoke-HcHttp -Url ('http://127.0.0.1:{0}/api/status' -f $map[$k]) -TimeoutMs 2500 -MaxBytes 2097152
        if ($r.status -eq 200 -and (Test-HcEngineStatusText $r.body)) {
            $out.Add(@{ kind = [string]$k; port = [int]$map[$k]; name = (Get-HcEngineName $k) })
        }
    }
    return $out.ToArray()
}

function Get-HcEngineAlarm {
    param($Engines)
    $names = @(@($Engines) | Where-Object { $null -ne $_ } | ForEach-Object { [string]$_.name } | Select-Object -Unique)
    if ($names.Count -eq 0) { return '' }
    $verb = $(if ($names.Count -eq 1) { 'runs' } else { 'run' })
    return ('{0} {1} as a full trading engine on this PC - only asus may trade. Stop it (stop.bat in its folder).' -f ($names -join ' and '), $verb)
}

# ------------------------------------------------------------------------------------------------ parked autostarts (money-8)
# The join parks the OLD Reverse Trading / Hankotrade scheduled tasks and Startup entries (join.ps1
# Disable-HcAppAutostarts; or the owner did it by hand, INTEGRATION-REPORT L5 step 4): tasks are disabled and listed in
# %USERPROFILE%\homecloud-parked-tasks.txt as <TaskPath>|<TaskName>, Startup entries are renamed to
# <name>.homecloud-disabled. The agent puts them back by itself (the same as L8) once EVERY RT / Hankotrade folder on
# this PC has the guarded code (app\engine.py + app\clientmode.py) and, when python is here, `python -m app.engine
# status` says "mode": "client" in each. It never puts them back while no such folder is known.

function Get-HcParkRecordPath {
    param([string]$UserProfile = $env:USERPROFILE)
    return (Join-Path $UserProfile 'homecloud-parked-tasks.txt')
}

function Get-HcStartupDir {
    if ($env:HUB_STAGING -eq '1') {
        if ($env:HOMECLOUD_TEST_STARTUP) { return [string]$env:HOMECLOUD_TEST_STARTUP }
        return (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup')
    }
    $s = [Environment]::GetFolderPath('Startup')
    if (-not $s) { $s = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup' }
    return $s
}

function Get-HcParkedStartupNames {
    param([string]$Startup)
    if (-not $Startup -or -not [System.IO.Directory]::Exists($Startup)) { return @() }
    return @(Get-ChildItem -LiteralPath $Startup -File -ErrorAction SilentlyContinue |
             Where-Object { $_.Name.EndsWith($script:HcParkSuffix, [System.StringComparison]::OrdinalIgnoreCase) } |
             ForEach-Object { $_.Name })
}

function Enable-HcParkedTask {
    <# '' when the recorded task is enabled again, else the error text. The agent only ever ENABLES a task that the
       join (or the owner) recorded as parked; it never disables, creates or changes one. Staging never calls the real
       ScheduledTasks cmdlets: only the fake list of HOMECLOUD_TEST_TASKS_FILE changes (same format as join.ps1). #>
    param([string]$TaskPath, [string]$TaskName)
    if ($env:HUB_STAGING -eq '1') {
        $f = [string]$env:HOMECLOUD_TEST_TASKS_FILE
        if (-not $f -or -not [System.IO.File]::Exists($f)) { return 'staging: no HOMECLOUD_TEST_TASKS_FILE' }
        $parsed = ConvertFrom-Json ([System.IO.File]::ReadAllText($f))
        $list = @($parsed)        # (PS 5.1 hands a JSON array over as ONE object: @() of the variable unrolls it)
        $hit = $false
        foreach ($t in $list) {
            if ([string]$t.TaskPath -eq $TaskPath -and [string]$t.TaskName -eq $TaskName) {
                if ($t.Deny) { return 'Access is denied.' }
                $t.State = 'Ready'
                $hit = $true
            }
        }
        if (-not $hit) { return ('The system cannot find the file specified ({0}{1}).' -f $TaskPath, $TaskName) }
        [System.IO.File]::WriteAllText($f, (ConvertTo-Json -InputObject @($list) -Depth 4), (New-Object System.Text.UTF8Encoding($false)))
        return ''
    }
    try {
        [void](Enable-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction Stop)
        return ''
    } catch { return (Get-HcShortError $_) }
}

function Get-HcTradeAppFolders {
    <# the Reverse Trading / Hankotrade app folders of this PC that exist: client.json folders.rt and every folder of
       the apps root whose name names one of them (e.g. "Reverse Trading", "Hankotrade App") #>
    param($Cfg)
    $out = New-Object System.Collections.Generic.List[string]
    $cands = New-Object System.Collections.Generic.List[string]
    if ($Cfg.folder_paths -and $Cfg.folder_paths['rt']) { $cands.Add([string]$Cfg.folder_paths['rt']) }
    $roots = @()
    if ($Cfg.folder_paths -and $Cfg.folder_paths['apps']) { $roots += [string]$Cfg.folder_paths['apps'] }
    if ($Cfg.apps_root) { $roots += [string]$Cfg.apps_root }
    foreach ($r in ($roots | Select-Object -Unique)) {
        if (-not $r -or -not [System.IO.Directory]::Exists($r)) { continue }
        $cands.Add((Join-Path $r 'Reverse Trading'))
        $cands.Add((Join-Path $r 'Hankotrade App'))
        foreach ($d in @(Get-ChildItem -LiteralPath $r -Directory -ErrorAction SilentlyContinue)) {
            if ($d.Name -match $script:HcParkPattern) { $cands.Add($d.FullName) }
        }
    }
    foreach ($d in $cands) {
        if (-not $d -or -not [System.IO.Directory]::Exists($d)) { continue }
        $full = $d
        try { $full = [System.IO.Path]::GetFullPath($d).TrimEnd('\') } catch { }
        $dup = $false
        foreach ($o in $out) { if (Test-HcSamePath $o $full) { $dup = $true } }
        if (-not $dup) { $out.Add($full) }
    }
    return $out.ToArray()       # (callers wrap the call in @())
}

function Get-HcPythonExe {
    <# python.exe for the client-mode check, or ''. Staging: only HOMECLOUD_TEST_PYTHON ('none' or unset = none).
       The Microsoft Store alias (WindowsApps) is not a python: it would open the Store. #>
    if ($env:HUB_STAGING -eq '1') {
        $p = [string]$env:HOMECLOUD_TEST_PYTHON
        if (-not $p -or $p -eq 'none' -or -not [System.IO.File]::Exists($p)) { return '' }
        return $p
    }
    foreach ($c in @(Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue)) {
        $p = [string]$c.Source
        if ($p -and $p -notmatch '\\WindowsApps\\' -and [System.IO.File]::Exists($p)) { return $p }
    }
    return ''
}

function Get-HcAppEngineMode {
    <# "mode" of `python -m app.engine status` run in the app folder ('' when it gives none within 60 s) #>
    param([string]$Python, [string]$Folder)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Python
    $psi.Arguments = '-m app.engine status'
    $psi.WorkingDirectory = $Folder
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'     # no __pycache__ in the synced app folder
    $p = $null
    try {
        $p = [System.Diagnostics.Process]::Start($psi)
        $errTask = $p.StandardError.ReadToEndAsync()
        $outTask = $p.StandardOutput.ReadToEndAsync()
        if (-not $p.WaitForExit(60000)) { try { $p.Kill() } catch { }; return '' }
        $text = [string]$outTask.Result
        [void]$errTask.Result
        $m = [regex]::Match($text, '"mode"\s*:\s*"([a-z_-]+)"')
        if ($m.Success) { return $m.Groups[1].Value }
        return ''
    } catch { return '' }
    finally { if ($null -ne $p) { $p.Dispose() } }
}

function Test-HcParkedPending {
    param($Cfg, [string]$UserProfile, [string]$Startup)
    if ($null -ne $Cfg.parked) { return $true }
    if ([System.IO.File]::Exists((Get-HcParkRecordPath $UserProfile))) { return $true }
    return (@(Get-HcParkedStartupNames $Startup).Count -gt 0)
}

function Test-HcAppsClientReady {
    <# @{ ok; why }: may the parked autostarts come back? (see above) #>
    param($Cfg)
    $folders = @(Get-HcTradeAppFolders $Cfg)
    if ($folders.Count -eq 0) { return @{ ok = $false; why = 'no Reverse Trading or Hankotrade folder is known on this PC' } }
    foreach ($d in $folders) {
        $miss = @(@('app\engine.py', 'app\clientmode.py') | Where-Object { -not [System.IO.File]::Exists((Join-Path $d $_)) })
        if ($miss.Count -gt 0) {
            return @{ ok = $false; why = ('{0} does not have the new app code yet ({1} missing)' -f $d, ($miss -join ', ')) }
        }
    }
    $py = Get-HcPythonExe
    if ($py) {
        foreach ($d in $folders) {
            $m = Get-HcAppEngineMode -Python $py -Folder $d
            if ($m -ne 'client') {
                return @{ ok = $false; why = ('in {0}, python -m app.engine status says mode "{1}", not "client"' -f $d, $(if ($m) { $m } else { 'none' })) }
            }
        }
    }
    return @{ ok = $true; why = '' }
}

function Save-HcClientParked {
    <# writes client.json "parked" (or removes it when $Parked is $null); everything else in client.json stays #>
    param($Parked)
    $path = $script:HcPaths.ClientJson
    if (-not [System.IO.File]::Exists($path)) { return }
    $c = ConvertFrom-HcJsonText ([System.IO.File]::ReadAllText($path))
    if (-not ($c -is [System.Collections.IDictionary])) { return }
    if ($null -eq $Parked) {
        if (-not $c.Contains('parked')) { return }
        $c.Remove('parked')
    } else { $c['parked'] = $Parked }
    Write-HcFileAtomic -Path $path -Text (ConvertTo-Json -InputObject $c -Depth 12)
}

function Restore-HcAppAutostarts {
    <# Puts back the parked autostarts when Test-HcAppsClientReady allows it. Returns
       @{ result = 'none' | 'waiting' | 'restored' | 'partial'; detail; tasks = lines enabled; startup = names restored } #>
    param($Cfg, [string]$UserProfile = $env:USERPROFILE, [string]$Startup = '')
    if (-not $Startup) { $Startup = Get-HcStartupDir }
    $res = @{ result = 'none'; detail = ''; tasks = @(); startup = @() }
    if ($env:HUB_STAGING -eq '1') {
        # staging never touches the real profile's record or Startup folder
        $real = ''
        try { $real = [Environment]::GetFolderPath('UserProfile') } catch { }
        if (-not $real) { $real = 'C:\Users\' + $env:USERNAME }
        if (Test-HcSamePath $UserProfile $real) { return $res }
        if (Test-HcSamePath $Startup (Join-Path $real 'AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup')) { return $res }
    }
    if (-not (Test-HcParkedPending -Cfg $Cfg -UserProfile $UserProfile -Startup $Startup)) { return $res }
    $ready = Test-HcAppsClientReady $Cfg
    if (-not $ready.ok) { $res.result = 'waiting'; $res.detail = $ready.why; return $res }
    $failTasks = @(); $failStartup = @()
    $rec = Get-HcParkRecordPath $UserProfile
    if ([System.IO.File]::Exists($rec)) {
        foreach ($line in @([System.IO.File]::ReadAllLines($rec, [System.Text.Encoding]::Default) | Where-Object { $_ -and $_.Trim() })) {
            $parts = $line -split '\|', 2
            if ($parts.Count -ne 2 -or -not $parts[1]) { continue }
            $err = Enable-HcParkedTask -TaskPath $parts[0] -TaskName $parts[1]
            if ($err) {
                $failTasks += $line
                Write-HcLogLimited ('park-task:' + $line) ('Could not enable the parked scheduled task {0}: {1} - enable it in an admin PowerShell' -f $line, $err) 'ERROR'
            } else { $res.tasks += $line }
        }
        if ($failTasks.Count -gt 0) { [System.IO.File]::WriteAllLines($rec, [string[]]$failTasks, [System.Text.Encoding]::Default) }
        else { [System.IO.File]::Delete($rec) }
    }
    foreach ($n in @(Get-HcParkedStartupNames $Startup)) {
        $back = $n.Substring(0, $n.Length - $script:HcParkSuffix.Length)
        $src = Join-Path $Startup $n
        $dst = Join-Path $Startup $back
        try {
            if ([System.IO.File]::Exists($dst)) { throw ('{0} is there already' -f $back) }
            [System.IO.File]::Move($src, $dst)
            $res.startup += $back
        } catch {
            $failStartup += $n
            Write-HcLogLimited ('park-startup:' + $n) ('Could not put back the Startup entry {0}: {1}' -f $n, (Get-HcShortError $_)) 'ERROR'
        }
    }
    if ($failTasks.Count + $failStartup.Count -gt 0) {
        $left = [ordered]@{ tasks = [string[]]$failTasks; startup = [string[]]$failStartup }
        Save-HcClientParked $left
        $Cfg.parked = $left
        $res.result = 'partial'
        $res.detail = ('{0} autostart(s) could not be put back' -f ($failTasks.Count + $failStartup.Count))
    } else {
        Save-HcClientParked $null
        $Cfg.parked = $null
        $res.result = 'restored'
    }
    return $res
}

function Update-HcParkedAutostarts {
    <# loop step (every HcParkCheckS): log and remember for the report what happened to the parked autostarts #>
    $cfg = $script:Hc.cfg
    if ($null -eq $cfg) { return }
    $r = $null
    try { $r = Restore-HcAppAutostarts -Cfg $cfg } catch {
        Write-HcLogLimited 'park-err' ('Parked autostarts: ' + (Get-HcShortError $_)) 'ERROR'
        return
    }
    if ($r.result -eq 'waiting') {
        $script:Hc.autostarts = 'parked: ' + $r.detail
        Write-HcLogLimited 'park-wait' ('Autostarts of the trading apps stay parked: ' + $r.detail)
    } elseif ($r.result -eq 'restored' -or $r.result -eq 'partial') {
        $what = @(@($r.tasks | ForEach-Object { 'task ' + $_ }) + @($r.startup | ForEach-Object { 'Startup ' + $_ }))
        $script:Hc.autostarts = $(if ($r.result -eq 'restored') { 'autostarts restored (client mode)' } else { 'autostarts partly restored (client mode): ' + $r.detail })
        Write-HcLog ($script:Hc.autostarts + $(if ($what.Count -gt 0) { ': ' + ($what -join ', ') } else { '' })) $(if ($r.result -eq 'restored') { 'INFO' } else { 'WARN' })
    }
}

# ------------------------------------------------------------------------------------------------ receive-only folders (spec 3.6)

function Test-HcRoSettled {
    <# the first sync of a folder is done: server connected, its index in (remote valid), idle, nothing to pull #>
    param($Folder, $Snap)
    $f = $Folder
    if ($null -eq $f -or $null -eq $Snap) { return $false }
    if (-not $Snap.server_connected -or [bool]$f.paused) { return $false }
    if (-not [bool]$f.status_known -or -not [bool]$f.completion_known) { return $false }
    if ([string]$f.remote_state -ne 'valid' -or [string]$f.state -ne 'idle') { return $false }
    if ([int64]$f.need_files -gt 0 -or [int64]$f.need_bytes -gt 0 -or [int64]$f.need_items -gt 0) { return $false }
    if ([int64]$f.pull_errors -gt 0 -or [string]$f.error) { return $false }
    return $true
}

function Get-HcRoReview {
    <# receive-only folders whose first sync is done and that hold local changes the server does not get:
       emits @{ id; label; changes } per folder (callers wrap the call in @()) - these need the owner (keep mine /
       server copy wins) #>
    param($Snap)
    $out = New-Object System.Collections.Generic.List[object]
    if ($null -eq $Snap -or -not $Snap.running -or $Snap.rest_error) { return }
    # 2.0.12 (desktop-galdt6a, 2026-12-14): the review used to show only while the folder was "settled", which needs
    # the connection to asus. When that dropped for a while (a Syncthing restart, Wi-Fi) the tray item vanished
    # although the hub's card still asked for it. Now a review that was due once stays until the folder is clean
    # (ro_seen), as long as nothing is still arriving and the folder works.
    $seen = $null
    if ($script:Hc -and $script:Hc.ro_seen) { $seen = $script:Hc.ro_seen }
    foreach ($f in @($Snap.folders)) {
        if ($null -eq $f -or [string]$f.folder_type -ne 'receiveonly') { continue }
        $id = [string]$f.id
        if ([int64]$f.ro_changed -le 0) { if ($seen) { $seen.Remove($id) }; continue }
        $due = Test-HcRoSettled $f $Snap
        if ($due -and $seen) { $seen[$id] = $true }
        if (-not $due -and $seen -and $seen.ContainsKey($id) -and -not [bool]$f.paused -and -not [string]$f.error -and
            [int64]$f.need_files -le 0 -and [int64]$f.pull_errors -le 0 -and [string]$f.state -eq 'idle') { $due = $true }
        if (-not $due) { continue }
        $out.Add(@{ id = $id; label = [string]$f.label; changes = [int64]$f.ro_changed })
    }
    return $out.ToArray()
}

function Get-HcReviewPrompt {
    <# The tray review question for one folder: Yes = keep mine, No = server copy wins, Cancel = later. #>
    param([string]$Label, [int64]$Changes, $Files)
    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add(('{0}: {1} on this PC differ from the server copy. They are NOT being sent to the server or the other computers.' -f $Label, (Format-HcCount $Changes 'change' 'changes')))
    $shown = 0
    foreach ($x in @($Files)) {
        if ($null -eq $x) { continue }
        $what = $(if ($x.deleted) { ' (deleted here)' } else { '' })
        $lines.Add(('    ' + (Limit-HcText ([string]$x.name) 100) + $what))
        $shown++
    }
    if ($Changes -gt $shown -and $shown -gt 0) { $lines.Add(('    ... and {0} more' -f ($Changes - $shown))) }
    $lines.Add('')
    $lines.Add('Yes = Keep mine: send this PC''s files to the server and the other computers. Where the server also has that file, both are kept (this PC''s version becomes the .sync-conflict copy).')
    $lines.Add('No = Server copy wins: undo these changes on this PC (Syncthing keeps a copy in .stversions).')
    $lines.Add('Cancel = decide later.')
    return ($lines -join "`r`n")
}

# ------------------------------------------------------------------------------------------------ state machine (pure)

function Add-HcError {
    param($List, [string]$Text)
    if (-not $Text) { return }
    $t = Limit-HcText $Text 300
    if ($List.Count -ge 10 -or $List.Contains($t)) { return }
    $List.Add($t)
}

function Update-HcServerObservation {
    <# Tracks since when the server device has been disconnected (continuous observation only). #>
    param($Mem, $Snap, [int64]$Now)
    if (-not $Snap.running -or $Snap.rest_error) { return }
    if ($Snap.server_connected -or $Snap.server_paused) {
        $Mem.server_disc_since = [int64]0; $Mem.server_disc_seen = [int64]0; return
    }
    if ($Mem.server_disc_since -gt 0 -and $Now -ge $Mem.server_disc_since -and
        ($Now - $Mem.server_disc_seen) -le $script:HcContinuityS) {
        $Mem.server_disc_seen = $Now
    } else {
        $Mem.server_disc_since = $Now; $Mem.server_disc_seen = $Now
    }
}

function Update-HcHubObservation {
    <# Applies the outcome of a report POST to the memory (needs_you, not joined, hub unreachable). #>
    param($Mem, $Reply, [int64]$Now)
    switch ($Reply.kind) {
        'ok' {
            $Mem.hub_fail_since = [int64]0; $Mem.hub_fail_seen = [int64]0; $Mem.hub_last_error = ''
            $Mem.not_joined = $false; $Mem.open_questions = [int64]$Reply.open_questions
            $Mem.hub_ok_at = $Now; $Mem.last_report_at = $Now
        }
        'not_joined' {
            $Mem.hub_fail_since = [int64]0; $Mem.hub_fail_seen = [int64]0; $Mem.hub_last_error = ''
            $Mem.not_joined = $true; $Mem.open_questions = [int64]0
        }
        default {
            if ($Mem.hub_fail_since -gt 0 -and $Now -ge $Mem.hub_fail_since -and
                ($Now - $Mem.hub_fail_seen) -le $script:HcContinuityS) {
                $Mem.hub_fail_seen = $Now
            } else {
                $Mem.hub_fail_since = $Now; $Mem.hub_fail_seen = $Now
            }
            $Mem.hub_last_error = Limit-HcText ([string]$Reply.error) 200
        }
    }
}

function Get-HcComputedState {
    <#
        Pure: snapshot + memory + keeper -> @{state; detail; errors}.
        Priority: a full trading engine on this PC (money safety) > Syncthing down/unusable > not joined > needs_you
        (hub questions, then receive-only folders with unsent local changes) > paused > server unreachable >
        folder/system errors > hub unreachable > syncing > a receive-only folder still finishing its first sync
        (syncing, never "All synced": it sends nothing yet) > idle.
    #>
    param($Snap, $Mem, [int64]$Now, $Keeper, $Cfg)
    $server = [string]$Cfg.server
    if (-not $server) { $server = 'asus' }
    $errs = New-Object System.Collections.Generic.List[string]
    $res = @{ state = 'idle'; detail = 'All synced'; errors = $errs }

    # money safety first: a full engine on this PC trades the same account as asus
    $engineAlarm = Get-HcEngineAlarm $Snap.local_engines
    if ($engineAlarm) {
        Add-HcError $errs $engineAlarm
        $res.state = 'error'; $res.detail = $engineAlarm
        return $res
    }

    # error texts for the report (independent of the state shown)
    if ($Snap.rest_error) { Add-HcError $errs $Snap.rest_error }
    $recentSys = $null
    foreach ($e in @($Snap.system_errors)) {
        if ($null -eq $e) { continue }
        Add-HcError $errs ('Syncthing: ' + $e.message)
        if (-not $recentSys -and $e.when -gt 0 -and ($Now - $e.when) -le $script:HcSystemErrorWindowS) { $recentSys = $e }
    }
    $folderProblem = ''
    foreach ($f in @($Snap.folders)) {
        if ($null -eq $f) { continue }
        if ($f.error) {
            Add-HcError $errs ('{0}: {1}' -f $f.label, $f.error)
            if (-not $folderProblem) { $folderProblem = ('Problem with folder {0}: {1}' -f $f.label, $f.error) }
        }
        if ($f.pull_errors -gt 0) {
            Add-HcError $errs ("{0}: {1} can't sync" -f $f.label, (Format-HcCount $f.pull_errors 'file' 'files'))
            foreach ($fe in @($f.folder_errors)) { if ($fe) { Add-HcError $errs ('{0}: {1}: {2}' -f $f.label, $fe.path, $fe.error) } }
            if (-not $folderProblem) { $folderProblem = ("Some files can't sync ({0} in {1})" -f $f.pull_errors, $f.label) }
        }
        if ($f.remote_state -eq 'notSharing') { Add-HcError $errs ('{0}: the server does not share this folder yet' -f $f.label) }
    }
    $serverDownLong = ($Snap.running -and -not $Snap.rest_error -and $Snap.server_known -and -not $Snap.server_connected -and
        -not $Snap.server_paused -and $Mem.server_disc_since -gt 0 -and ($Now - $Mem.server_disc_since) -gt $script:HcGraceS)
    if ($serverDownLong) {
        $t = 'Server {0} not connected since {1}' -f $server, (Format-HcLocalTime $Mem.server_disc_since)
        if ($Snap.server_dial_error) { $t += ' (last try: ' + $Snap.server_dial_error + ')' }
        Add-HcError $errs $t
    }
    $hubDownLong = ($Mem.hub_fail_since -gt 0 -and ($Now - $Mem.hub_fail_since) -gt $script:HcGraceS)
    if ($Keeper -and $Keeper.last_error) { Add-HcError $errs ('Starting Syncthing: ' + $Keeper.last_error) }

    # the state
    if (-not $Snap.running) {
        if ($Keeper -and $Keeper.disabled) {
            $res.state = 'error'; $res.detail = 'Syncthing is not running on this PC'
        } elseif ($Keeper -and $Keeper.failures -ge $script:HcKeeperFailLimit) {
            $res.state = 'error'
            if ($Keeper.process_seen) { $res.detail = 'Syncthing is running but not answering' }
            else { $res.detail = "Sync (Syncthing) won't start - still trying" }
            Add-HcError $errs ('Syncthing down: ' + $Snap.health_error)
        } else {
            $res.state = 'starting'; $res.detail = 'Starting sync...'
        }
        return $res
    }
    if ($Snap.rest_error) { $res.state = 'error'; $res.detail = $Snap.rest_error; return $res }
    if ($Mem.not_joined) {
        $res.state = 'error'; $res.detail = 'This computer is not joined to Home Cloud (run the join line again)'
        return $res
    }
    if ($Mem.open_questions -gt 0 -and -not $hubDownLong) {
        $res.state = 'needs_you'
        $res.detail = 'Home Cloud needs you - see Messages ({0})' -f $Mem.open_questions
        return $res
    }
    $review = @(Get-HcRoReview $Snap)
    if ($review.Count -gt 0) {
        $n = [int64]0
        foreach ($rv in $review) { $n += [int64]$rv.changes }
        $res.state = 'needs_you'
        $res.detail = '{0}: {1} on this PC are not being sent - review them (tray menu: Review changes)' -f (($review | ForEach-Object { $_.label }) -join ', '), (Format-HcCount $n 'change' 'changes')
        Add-HcError $errs $res.detail
        return $res
    }
    $folders = @($Snap.folders | Where-Object { $null -ne $_ })
    $allPaused = ($folders.Count -gt 0)
    foreach ($f in $folders) { if (-not $f.paused) { $allPaused = $false } }
    if ($Snap.server_paused -or $allPaused) { $res.state = 'paused'; $res.detail = 'Syncing is paused'; return $res }
    if (-not $Snap.server_known -and $Cfg.server_device_id) {
        $res.state = 'error'
        $res.detail = 'The server ({0}) is not set up in Syncthing on this PC (run the join line again)' -f $server
        Add-HcError $errs $res.detail
        return $res
    }
    if ($serverDownLong) {
        $res.state = 'error'
        $res.detail = "Can't reach the server ({0}). Your changes are kept and will sync when it is back." -f $server
        return $res
    }
    if ($folderProblem) { $res.state = 'error'; $res.detail = $folderProblem; return $res }
    if ($recentSys) { $res.state = 'error'; $res.detail = 'Sync program error: ' + (Limit-HcText $recentSys.message 200); return $res }
    if ($hubDownLong -and $Snap.server_connected) {
        $res.state = 'error'; $res.detail = "Can't reach Home Cloud on {0}. Files still sync." -f $server
        return $res
    }

    # syncing?
    $needFiles = [int64]0; $needBytes = [int64]0; $needItems = [int64]0
    $sendBytes = [int64]0; $sendItems = [int64]0; $sending = $false; $busy = $false
    foreach ($f in $folders) {
        if ($f.paused) { continue }
        $needFiles += $f.need_files; $needBytes += $f.need_bytes; $needItems += $f.need_items
        if ($script:HcBusyStates -contains $f.state) { $busy = $true }
        if ($Snap.server_connected -and $null -ne $f.server_completion -and $f.remote_state -ne 'notSharing' -and
            [double]$f.server_completion -lt 100) {
            $sending = $true; $sendBytes += $f.server_need_bytes; $sendItems += $f.server_need_items
        }
    }
    if ($needFiles -gt 0 -or $needBytes -gt 0 -or $needItems -gt 0) {
        $res.state = 'syncing'
        if ($needFiles -gt 0 -and $needBytes -gt 0) {
            $res.detail = 'Syncing - {0}, {1} left' -f (Format-HcCount $needFiles 'file' 'files'), (Format-HcBytes $needBytes)
        } elseif ($needBytes -gt 0) { $res.detail = 'Syncing - {0} left' -f (Format-HcBytes $needBytes) }
        elseif ($needFiles -gt 0) { $res.detail = 'Syncing - {0} left' -f (Format-HcCount $needFiles 'file' 'files') }
        else { $res.detail = 'Syncing - {0} left' -f (Format-HcCount $needItems 'item' 'items') }
        return $res
    }
    if ($sending) {
        $res.state = 'syncing'
        if ($sendBytes -gt 0) { $res.detail = 'Sending to server - {0} left' -f (Format-HcBytes $sendBytes) }
        elseif ($sendItems -gt 0) { $res.detail = 'Sending to server - {0} left' -f (Format-HcCount $sendItems 'item' 'items') }
        else { $res.detail = 'Sending to server' }
        return $res
    }
    if ($busy) { $res.state = 'syncing'; $res.detail = 'Checking for changes'; return $res }
    if (-not $Snap.server_connected) {
        $res.state = 'syncing'; $res.detail = 'Connecting to the server ({0})' -f $server; return $res
    }
    $ro = @($folders | Where-Object { -not $_.paused -and [string]$_.folder_type -eq 'receiveonly' })
    if ($ro.Count -gt 0) {
        $res.state = 'syncing'
        $res.detail = 'Finishing the first sync of {0} (changes on this PC are sent once it is done)' -f (($ro | ForEach-Object { $_.label }) -join ', ')
        return $res
    }
    return $res
}

function Update-HcStateSince {
    param($Mem, [string]$State, [string]$Detail, [int64]$Now)
    $keep = ($Mem.state -eq $State -and $Mem.since -gt 0 -and $Mem.state_at -gt 0 -and $Now -ge $Mem.since -and
        ($Now - $Mem.state_at) -le $script:HcContinuityS)
    if (-not $keep) { $Mem.since = $Now }
    $Mem.state = $State; $Mem.detail = $Detail; $Mem.state_at = $Now
}

# ------------------------------------------------------------------------------------------------ sync progress (H11, pure)

function Get-HcPct {
    <#
        Byte-weighted completion: 100 * (1 - need / global), rounded DOWN to 0.1.
        100.0 only when nothing is needed; while anything is still needed it is at most 99.9 (so 99.97 never shows
        as done). Without a usable global size the fallback (Syncthing's own completion %, or an item ratio) is used.
    #>
    param([int64]$NeedBytes, [int64]$GlobalBytes, [bool]$Pending, $Fallback = $null)
    if (-not $Pending) { return 100.0 }
    $p = 0.0
    if ($GlobalBytes -gt 0) {
        $n = [Math]::Min([Math]::Max($NeedBytes, [int64]0), $GlobalBytes)
        $p10 = [Math]::Floor(([decimal]($GlobalBytes - $n) * [decimal]1000) / [decimal]$GlobalBytes)
        $p = [double]$p10 / 10.0
    } elseif ($null -ne $Fallback) {
        try { $p = [Math]::Floor([double]$Fallback * 10.0 + 1e-9) / 10.0 } catch { $p = 0.0 }
    }
    if ($p -lt 0.0) { $p = 0.0 }
    if ($p -gt 99.9) { $p = 99.9 }
    return [double]$p
}

function Get-HcFolderTransfer {
    <#
        One folder's H11 blocks. upload = what the server still needs from this PC (db/completion for the server
        device), download = what this PC still needs (db/status). A side is "known" only when Syncthing answered for
        it; unknown sides report zeros and pct $null (paused folder, folder missing, Syncthing down, server device not
        set up, or the server does not share the folder).
    #>
    param($Folder)
    $f = $Folder
    $up = [ordered]@{ need_items = [int64]0; need_bytes = [int64]0; need_deletes = [int64]0; pct = $null }
    $down = [ordered]@{ need_items = [int64]0; need_bytes = [int64]0; pct = $null }
    $res = @{ up = $up; down = $down; up_known = $false; down_known = $false; up_pending = $false; down_pending = $false }
    if ($null -eq $f) { return $res }
    $paused = [bool]$f.paused
    $res.up_known = ([bool]$f.completion_known -and -not $paused -and [string]$f.remote_state -ne 'notSharing')
    $res.down_known = ([bool]$f.status_known -and -not $paused)
    if ($res.up_known) {
        $up.need_items = [Math]::Max([int64]$f.server_need_items, [int64]0)
        $up.need_bytes = [Math]::Max([int64]$f.server_need_bytes, [int64]0)
        $up.need_deletes = [Math]::Max([int64]$f.server_need_deletes, [int64]0)
        $res.up_pending = ($up.need_items -gt 0 -or $up.need_bytes -gt 0 -or $up.need_deletes -gt 0)
        $up.pct = Get-HcPct -NeedBytes $up.need_bytes -GlobalBytes ([int64]$f.server_global_bytes) -Pending $res.up_pending -Fallback $f.server_completion
    }
    if ($res.down_known) {
        $down.need_items = [Math]::Max([int64]$f.need_files, [int64]0)
        $down.need_bytes = [Math]::Max([int64]$f.need_bytes, [int64]0)
        $res.down_pending = ($down.need_items -gt 0 -or $down.need_bytes -gt 0)
        $fb = $null
        if ([int64]$f.global_items -gt 0) { $fb = 100.0 * (1.0 - [double]$f.need_items / [double]$f.global_items) }
        $down.pct = Get-HcPct -NeedBytes $down.need_bytes -GlobalBytes ([int64]$f.global_bytes) -Pending $res.down_pending -Fallback $fb
    }
    return $res
}

function New-HcSampleMap {
    # folder ids are case-sensitive in Syncthing
    return (New-Object System.Collections.Hashtable([System.StringComparer]::Ordinal))
}

function Get-HcBatchPct {
    <#
        What the owner sees (tray ring, tooltip, progress window): how much of THIS upload (or download) is done, not of
        the whole folder - a 500 MB video in a 20 GB folder starts near 0 % instead of 97 %. Same rule as the hub's
        BatchTracker (views.py): total = what was left when the batch started + every later increase; pct =
        100 * (1 - left / total) on bytes (items when no bytes are involved), at most 99.9 while anything is left,
        100 when nothing is. $Peaks keeps the batches between calls; a finished side forgets its batch; an unknown
        side ($Known false) keeps it and returns $null.
    #>
    param($Peaks, [string]$Key, [bool]$Known, [bool]$Pending, [int64]$Bytes, [int64]$Items)
    if (-not $Known) { return $null }
    if ($Bytes -lt 0) { $Bytes = [int64]0 }
    if ($Items -lt 0) { $Items = [int64]0 }
    if (-not $Pending -or ($Bytes -le 0 -and $Items -le 0)) { $Peaks.Remove($Key); return 100.0 }
    $rec = $Peaks[$Key]
    if ($null -eq $rec) {
        $rec = @{ bytes = $Bytes; items = $Items; pb = $Bytes; pi = $Items }
        $Peaks[$Key] = $rec
    } else {
        if ($Bytes -gt $rec.pb) { $rec.bytes += ($Bytes - $rec.pb) }
        if ($Items -gt $rec.pi) { $rec.items += ($Items - $rec.pi) }
        $rec.pb = $Bytes; $rec.pi = $Items
    }
    $tb = [Math]::Max([int64]$rec.bytes, $Bytes)
    $ti = [Math]::Max([int64]$rec.items, $Items)
    $p = 0.0
    if ($tb -gt 0) { $p = 100.0 * (1.0 - [double]$Bytes / [double]$tb) }
    elseif ($ti -gt 0) { $p = 100.0 * (1.0 - [double]$Items / [double]$ti) }
    $p = [Math]::Floor($p * 10.0 + 1e-9) / 10.0
    if ($p -lt 0.0) { $p = 0.0 }
    if ($p -gt 99.9) { $p = 99.9 }
    return [double]$p
}

function ConvertTo-HcArray {
    <# Array copy of a list or array. (PowerShell 5.1 throws "Argument types do not match" for @() on a List[object].) #>
    param($Items)
    if ($null -eq $Items) { return , ([object[]]@()) }
    if ($Items -is [System.Collections.Generic.List[object]]) { return , ($Items.ToArray()) }
    return , ([object[]]@($Items))
}

function Add-HcProgressSample {
    <#
        Appends one sample (monotonic time, need bytes per folder for both directions, Syncthing's total byte
        counters) and drops samples older than the 60 s window. Nothing is added while Syncthing does not answer.
    #>
    param($Samples, $Snap, [double]$T)
    if ($null -eq $Samples -or $null -eq $Snap -or -not $Snap.running -or $Snap.rest_error) { return }
    $up = New-HcSampleMap; $down = New-HcSampleMap
    foreach ($f in @($Snap.folders)) {
        if ($null -eq $f) { continue }
        $x = Get-HcFolderTransfer $f
        if ($x.up_known) { $up[[string]$f.id] = [int64]$x.up.need_bytes }
        if ($x.down_known) { $down[[string]$f.id] = [int64]$x.down.need_bytes }
    }
    $Samples.Add(@{ t = $T; up = $up; down = $down; out = [int64]$Snap.total_out_bytes; in = [int64]$Snap.total_in_bytes })
    while ($Samples.Count -gt 0 -and ($T - [double]$Samples[0].t) -gt $script:HcRateWindowS) { $Samples.RemoveAt(0) }
    while ($Samples.Count -gt 64) { $Samples.RemoveAt(0) }
}

function Get-HcClearRate {
    <#
        Bytes cleared per second over the sample window: the sum of every DROP of a folder's need bytes between two
        consecutive samples, divided by the window's time span (new files added meanwhile do not count against it).
        $null = unknown (fewer than 2 samples or less than 5 s of history). -Folder limits it to one folder.
    #>
    param($Samples, [string]$Field, [string]$Folder = '')
    $list = ConvertTo-HcArray $Samples
    if ($list.Count -lt 2) { return $null }
    $span = [double]$list[$list.Count - 1].t - [double]$list[0].t
    if ($span -lt $script:HcRateMinSpanS) { return $null }
    $cleared = 0.0
    for ($i = 1; $i -lt $list.Count; $i++) {
        $a = $list[$i - 1][$Field]; $b = $list[$i][$Field]
        if ($null -eq $a -or $null -eq $b) { continue }
        foreach ($id in @($b.Keys)) {
            if ($Folder -and -not [string]::Equals([string]$id, $Folder, [StringComparison]::Ordinal)) { continue }
            if (-not $a.ContainsKey($id)) { continue }
            $d = [double]$a[$id] - [double]$b[$id]
            if ($d -gt 0) { $cleared += $d }
        }
    }
    return ($cleared / $span)
}

function Get-HcCounterRate {
    <# Fallback rate from Syncthing's total byte counters ('out' = sent, 'in' = received); a counter reset is skipped. #>
    param($Samples, [string]$Field)
    $list = ConvertTo-HcArray $Samples
    if ($list.Count -lt 2) { return $null }
    $span = [double]$list[$list.Count - 1].t - [double]$list[0].t
    if ($span -lt $script:HcRateMinSpanS) { return $null }
    $sum = 0.0
    for ($i = 1; $i -lt $list.Count; $i++) {
        $a = [int64]$list[$i - 1][$Field]; $b = [int64]$list[$i][$Field]
        if ($a -lt 0 -or $b -lt 0 -or $b -lt $a) { continue }
        $sum += [double]($b - $a)
    }
    return ($sum / $span)
}

function Get-HcEtaSeconds {
    <# need_bytes / rate, rounded; $null when nothing (in bytes) is left or the rate is 0/unknown. #>
    param([int64]$NeedBytes, $Rate)
    if ($NeedBytes -le 0 -or $null -eq $Rate -or [double]$Rate -le 0) { return $null }
    return [int64][Math]::Max(1, [Math]::Round([double]$NeedBytes / [double]$Rate, [MidpointRounding]::AwayFromZero))
}

function New-HcProgress {
    <#
        Pure: snapshot (+ optional samples) -> progress.
          total    the H11 report block (exact keys and order)
          folders  per folder: id, label, up/down blocks (exact H11 keys), known/pending flags, rate and eta
          by_id    the same entries by folder id
        Totals are byte-weighted across the folders whose side is known: 100 * (1 - need / global) - that is the H11
        report value (the hub derives the folder size from it).
        up_display_pct / down_display_pct (total and per folder) are what the tray and the progress window show: with
        -Peaks (the agent loop keeps them) the percent of the current batch (Get-HcBatchPct), without it the H11 value.
    #>
    param($Snap, $Samples = $null, $Peaks = $null)
    $folders = New-Object System.Collections.Generic.List[object]
    $byId = New-HcSampleMap
    $s = @{ ui = [int64]0; ub = [int64]0; ud = [int64]0; ug = [int64]0; uk = $false; upcts = (New-Object System.Collections.Generic.List[double])
        di = [int64]0; db = [int64]0; dg = [int64]0; dk = $false; dpcts = (New-Object System.Collections.Generic.List[double]) }
    if ($Snap) {
        foreach ($f in @($Snap.folders)) {
            if ($null -eq $f) { continue }
            $x = Get-HcFolderTransfer $f
            $label = [string]$f.label
            if (-not $label) { $label = [string]$f.id }
            $e = @{ id = [string]$f.id; label = $label; up = $x.up; down = $x.down; up_known = $x.up_known; down_known = $x.down_known
                up_pending = $x.up_pending; down_pending = $x.down_pending; up_rate = [int64]0; up_eta = $null; down_rate = [int64]0; down_eta = $null }
            if ($x.up_known) {
                $s.uk = $true; $s.ui += $x.up.need_items; $s.ub += $x.up.need_bytes; $s.ud += $x.up.need_deletes
                $s.ug += [Math]::Max([int64]$f.server_global_bytes, [int64]0); $s.upcts.Add([double]$x.up.pct)
            }
            if ($x.down_known) {
                $s.dk = $true; $s.di += $x.down.need_items; $s.db += $x.down.need_bytes
                $s.dg += [Math]::Max([int64]$f.global_bytes, [int64]0); $s.dpcts.Add([double]$x.down.pct)
            }
            $folders.Add($e)
            if (-not $byId.ContainsKey($e.id)) { $byId[$e.id] = $e }
        }
    }
    $upPending = ($s.uk -and ($s.ui -gt 0 -or $s.ub -gt 0 -or $s.ud -gt 0))
    $downPending = ($s.dk -and ($s.di -gt 0 -or $s.db -gt 0))
    $upPct = $null; $downPct = $null
    if ($s.uk) {
        $fb = $null; if ($s.upcts.Count -gt 0) { $fb = ($s.upcts | Measure-Object -Average).Average }
        $upPct = Get-HcPct -NeedBytes $s.ub -GlobalBytes $s.ug -Pending $upPending -Fallback $fb
    }
    if ($s.dk) {
        $fb = $null; if ($s.dpcts.Count -gt 0) { $fb = ($s.dpcts | Measure-Object -Average).Average }
        $downPct = Get-HcPct -NeedBytes $s.db -GlobalBytes $s.dg -Pending $downPending -Fallback $fb
    }

    # rates: bytes cleared per second over the window; fallback: Syncthing's byte counters
    $upRate = $null; $downRate = $null
    if ($Samples -and $upPending) {
        $upRate = Get-HcClearRate -Samples $Samples -Field 'up'
        if (($null -eq $upRate -or $upRate -le 0) -and $s.ub -gt 0) {
            $c = Get-HcCounterRate -Samples $Samples -Field 'out'
            if ($null -ne $c -and $c -gt 0) { $upRate = $c }
        }
    }
    if ($Samples -and $downPending) {
        $downRate = Get-HcClearRate -Samples $Samples -Field 'down'
        if (($null -eq $downRate -or $downRate -le 0) -and $s.db -gt 0) {
            $c = Get-HcCounterRate -Samples $Samples -Field 'in'
            if ($null -ne $c -and $c -gt 0) { $downRate = $c }
        }
    }
    $upBps = [int64]0; if ($null -ne $upRate -and $upRate -gt 0) { $upBps = [int64][Math]::Round([double]$upRate) }
    $downBps = [int64]0; if ($null -ne $downRate -and $downRate -gt 0) { $downBps = [int64][Math]::Round([double]$downRate) }

    # per-folder rate and time left (for the progress window): the folder's own rate, else the total rate
    foreach ($e in $folders) {
        if ($e.up_pending) {
            $r = $null
            if ($Samples) { $r = Get-HcClearRate -Samples $Samples -Field 'up' -Folder $e.id }
            if ($null -eq $r -or $r -le 0) { $r = [double]$upBps }
            if ($r -gt 0) { $e.up_rate = [int64][Math]::Round($r) }
            $e.up_eta = Get-HcEtaSeconds -NeedBytes $e.up.need_bytes -Rate $e.up_rate
        }
        if ($e.down_pending) {
            $r = $null
            if ($Samples) { $r = Get-HcClearRate -Samples $Samples -Field 'down' -Folder $e.id }
            if ($null -eq $r -or $r -le 0) { $r = [double]$downBps }
            if ($r -gt 0) { $e.down_rate = [int64][Math]::Round($r) }
            $e.down_eta = Get-HcEtaSeconds -NeedBytes $e.down.need_bytes -Rate $e.down_rate
        }
    }
    $total = [ordered]@{
        upload_items      = [int64]$s.ui
        upload_bytes      = [int64]$s.ub
        upload_pct        = $upPct
        upload_rate_bps   = $upBps
        upload_eta_s      = (Get-HcEtaSeconds -NeedBytes $s.ub -Rate $upBps)
        download_items    = [int64]$s.di
        download_bytes    = [int64]$s.db
        download_pct      = $downPct
        download_rate_bps = $downBps
        download_eta_s    = (Get-HcEtaSeconds -NeedBytes $s.db -Rate $downBps)
    }
    # what the owner sees: the batch percent (with -Peaks) or the H11 value
    $upShow = $upPct; $downShow = $downPct
    if ($null -ne $Peaks) {
        $upShow = Get-HcBatchPct -Peaks $Peaks -Key 'up' -Known $s.uk -Pending $upPending -Bytes $s.ub -Items ($s.ui + $s.ud)
        $downShow = Get-HcBatchPct -Peaks $Peaks -Key 'down' -Known $s.dk -Pending $downPending -Bytes $s.db -Items $s.di
    }
    foreach ($e in $folders) {
        if ($null -ne $Peaks) {
            $e.up_display_pct = Get-HcBatchPct -Peaks $Peaks -Key ('up:' + $e.id) -Known ([bool]$e.up_known) -Pending ([bool]$e.up_pending) `
                -Bytes ([int64]$e.up.need_bytes) -Items ([int64]$e.up.need_items + [int64]$e.up.need_deletes)
            $e.down_display_pct = Get-HcBatchPct -Peaks $Peaks -Key ('down:' + $e.id) -Known ([bool]$e.down_known) -Pending ([bool]$e.down_pending) `
                -Bytes ([int64]$e.down.need_bytes) -Items ([int64]$e.down.need_items)
        } else {
            $e.up_display_pct = $e.up.pct; $e.down_display_pct = $e.down.pct
        }
    }
    if ($null -ne $Peaks) {
        # forget the batches of folders that are gone
        $live = New-HcSampleMap
        $live['up'] = $true; $live['down'] = $true
        foreach ($e in $folders) { $live['up:' + $e.id] = $true; $live['down:' + $e.id] = $true }
        foreach ($k in @($Peaks.Keys)) { if (-not $live.ContainsKey([string]$k)) { $Peaks.Remove($k) } }
    }
    return @{ total = $total; folders = $folders.ToArray(); by_id = $byId; up_known = $s.uk; down_known = $s.dk
        up_pending = $upPending; down_pending = $downPending; up_deletes = [int64]$s.ud
        up_display_pct = $upShow; down_display_pct = $downShow }
}

function Format-HcTransferText {
    <#
        "12 files, 38 MB left, ~15 s" / "Up to date" / "Status unknown"; -WithPct adds "72%".
        Time part: "~15 s", "estimating..." (rate not known yet) or "waiting for the server" (not connected).
    #>
    param([bool]$Known, [bool]$Pending, [int64]$Items, [int64]$Bytes, [int64]$Deletes = 0, $Pct = $null, $Eta = $null,
        [bool]$Connected = $true, [switch]$WithPct, [string]$UpToDate = 'Up to date')
    if (-not $Known) { return 'Status unknown' }
    if (-not $Pending) { return $UpToDate }
    $parts = New-Object System.Collections.Generic.List[string]
    $count = ''
    if ($Items -gt 0) { $count = Format-HcCount $Items 'file' 'files' }
    if ($Bytes -gt 0) {
        if ($count) { $parts.Add($count) }
        $parts.Add((Format-HcBytes $Bytes) + ' left')
    } elseif ($count) { $parts.Add($count + ' left') }
    elseif ($Deletes -gt 0) { $parts.Add((Format-HcCount $Deletes 'deletion' 'deletions') + ' left') }
    else { $parts.Add('finishing') }
    if ($WithPct -and $null -ne $Pct) { $parts.Add(('{0}%' -f [int64][Math]::Floor([double]$Pct))) }
    if (-not $Connected) { $parts.Add('waiting for the server') }
    elseif ($null -ne $Eta) { $parts.Add((Format-HcEta $Eta)) }
    elseif ($Bytes -gt 0) { $parts.Add('estimating...') }
    return ($parts -join ', ')
}

function Get-HcTrayView {
    <#
        Tray icon key + tooltip. While files are moving (state syncing, server connected, something left to upload or
        download) the icon is the blue progress ring: 'up:<pct>' (upload %, 5 % steps) or 'down:<pct>' when only
        downloading, and the tooltip reads "Uploading 12 files - 38 MB left - 72% - ~15 s". Otherwise the state icon
        and "Home Cloud: <detail>".
    #>
    param([string]$State, [string]$Detail, $Progress, [bool]$ServerConnected)
    $view = @{ icon = $State; tooltip = (Get-HcTooltip $Detail) }
    if ($State -ne 'syncing' -or -not $ServerConnected -or $null -eq $Progress -or $null -eq $Progress.total) { return $view }
    $t = $Progress.total
    # the batch percent (this upload) when the loop tracks it, else the H11 whole-folder value
    if ($Progress.up_pending) {
        $dir = 'up'; $verb = 'Uploading'; $items = [int64]$t.upload_items; $bytes = [int64]$t.upload_bytes
        $pct = $Progress.up_display_pct; if ($null -eq $pct) { $pct = $t.upload_pct }
        $eta = $t.upload_eta_s
    } elseif ($Progress.down_pending) {
        $dir = 'down'; $verb = 'Downloading'; $items = [int64]$t.download_items; $bytes = [int64]$t.download_bytes
        $pct = $Progress.down_display_pct; if ($null -eq $pct) { $pct = $t.download_pct }
        $eta = $t.download_eta_s
    } else { return $view }
    $p = 0.0
    if ($null -ne $pct) { $p = [double]$pct }
    $step = [int]([Math]::Floor($p / 5.0) * 5)
    if ($step -lt 0) { $step = 0 }
    if ($step -gt 100) { $step = 100 }
    $view.icon = '{0}:{1}' -f $dir, $step
    $head = $verb
    if ($items -gt 0) { $head += ' ' + (Format-HcCount $items 'file' 'files') }
    $parts = New-Object System.Collections.Generic.List[string]
    $parts.Add($head)
    if ($bytes -gt 0) { $parts.Add((Format-HcBytes $bytes) + ' left') }
    $parts.Add(('{0}%' -f [int64][Math]::Floor($p)))
    $tip = $parts -join ' - '
    $timePart = ''
    if ($null -ne $eta) { $timePart = Format-HcEta $eta } elseif ($bytes -gt 0) { $timePart = 'estimating...' }
    if ($timePart -and ($tip.Length + 3 + $timePart.Length) -le 63) { $tip += ' - ' + $timePart }
    if ($tip.Length -gt 63) { $tip = $tip.Substring(0, 60).TrimEnd() + '...' }
    $view.tooltip = $tip
    return $view
}

function New-HcUploadTracker {
    return @{ active = $false; total_items = [int64]0; total_bytes = [int64]0; last_items = [int64]0; last_bytes = [int64]0 }
}

function Update-HcUploadTracker {
    <#
        Follows one upload from start to finish. While uploading it adds every increase of the files/bytes left (new
        files saved meanwhile) to the session total. When nothing is left any more and the server is connected, it
        returns @{items; bytes} if the session was large (> 50 files or > 200 MB), else $null. An upload that "ends"
        while the server is not connected is dropped without a balloon. Unknown data changes nothing.
    #>
    param($Tracker, $Progress, [bool]$Connected)
    if ($null -eq $Tracker -or $null -eq $Progress -or -not $Progress.up_known) { return $null }
    $items = [int64]$Progress.total.upload_items
    $bytes = [int64]$Progress.total.upload_bytes
    if ($Progress.up_pending) {
        if (-not $Tracker.active) {
            $Tracker.active = $true; $Tracker.total_items = $items; $Tracker.total_bytes = $bytes
        } else {
            if ($items -gt $Tracker.last_items) { $Tracker.total_items += ($items - $Tracker.last_items) }
            if ($bytes -gt $Tracker.last_bytes) { $Tracker.total_bytes += ($bytes - $Tracker.last_bytes) }
        }
        $Tracker.last_items = $items; $Tracker.last_bytes = $bytes
        return $null
    }
    if (-not $Tracker.active) { return $null }
    $note = $null
    if ($Connected -and ($Tracker.total_items -gt $script:HcBigUploadItems -or $Tracker.total_bytes -gt $script:HcBigUploadBytes)) {
        $note = @{ items = [int64]$Tracker.total_items; bytes = [int64]$Tracker.total_bytes }
    }
    $Tracker.active = $false; $Tracker.total_items = [int64]0; $Tracker.total_bytes = [int64]0
    $Tracker.last_items = [int64]0; $Tracker.last_bytes = [int64]0
    return $note
}

function Get-HcDiskFree {
    param($Cfg)
    $res = [ordered]@{}
    $paths = @($script:HcPaths.Home)
    if ($Cfg) { $paths += @($Cfg.files_root, $Cfg.apps_root) + @($Cfg.folder_paths.Values) }
    foreach ($p in $paths) {
        if (-not $p) { continue }
        try {
            $root = [System.IO.Path]::GetPathRoot([string]$p)
            if ($root -notmatch '^[A-Za-z]:\\?$') { continue }
            $name = $root.Substring(0, 2).ToUpperInvariant()
            if ($res.Contains($name)) { continue }
            $di = New-Object System.IO.DriveInfo($name)
            if ($di.IsReady) { $res[$name] = [Math]::Round($di.AvailableFreeSpace / 1GB, 1) }
        } catch { }
    }
    return $res
}

function New-HcReport {
    <#
        Builds the report body exactly as addendum H3 specifies (key order included), extended by H11: every folder
        ends with "upload" and "download", and the body ends with the top-level "progress" block.
        -Progress is the New-HcProgress result for the same snapshot (computed here, without rates, when omitted).
    #>
    param($Cfg, $Snap, $Computed, [int64]$Now, [int64]$Since, $DiskFree, $Progress = $null)
    if ($null -eq $Progress) { $Progress = New-HcProgress -Snap $Snap }
    $folders = New-Object System.Collections.Generic.List[object]
    foreach ($f in @($Snap.folders)) {
        if ($null -eq $f) { continue }
        $comp = $null
        if ($null -ne $f.server_completion) { $comp = [Math]::Floor([double]$f.server_completion * 10) / 10.0 }
        $pe = $null
        if ($Progress.by_id -and $Progress.by_id.ContainsKey([string]$f.id)) { $pe = $Progress.by_id[[string]$f.id] }
        if ($null -eq $pe) { $pe = Get-HcFolderTransfer $f }
        $fo = [ordered]@{
            id                = [string]$f.id
            state             = [string]$f.state
            need_files        = [int64]$f.need_files
            need_bytes        = [int64]$f.need_bytes
            server_completion = $comp
            pull_errors       = [int64]$f.pull_errors
            error             = (Limit-HcText ([string]$f.error) 300)
            upload            = $pe.up
            download          = $pe.down
            sequence          = $f.sequence          # v2 extra (H12.4 insync): this PC's own index sequence, null = unknown
        }
        # spec 3.6 extra (only for a receive-only folder): it sends nothing yet; local changes waiting for the review
        if ([string]$f.folder_type -eq 'receiveonly') {
            $fo['receive_only'] = $true
            $fo['receive_only_changes'] = [int64]$f.ro_changed
        }
        $folders.Add($fo)
    }
    $devId = [string]$Cfg.device_id
    if (-not $devId) { $devId = [string]$Snap.my_id }
    $errs = [string[]]@($Computed.errors | Select-Object -First 10)
    if ($null -eq $DiskFree) { $DiskFree = [ordered]@{} }
    $rep = [ordered]@{
        device_id     = $devId
        name          = [string]$Cfg.name
        computer      = [string]$Cfg.computer
        agent_version = $script:AgentVersion
        at            = [int64]$Now
        state         = [string]$Computed.state
        detail        = [string]$Computed.detail
        since         = [int64]$Since
        syncthing     = [ordered]@{
            running          = [bool]$Snap.running
            version          = [string]$Snap.version
            uptime_s         = [int64]$Snap.uptime_s
            server_connected = [bool]$Snap.server_connected
        }
        folders       = $folders.ToArray()
        errors        = $errs
        disk_free_gb  = $DiskFree
        progress      = $Progress.total
    }
    # money-safety extra (only when one answers): full trading engines on this PC, e.g. ["rt"]
    $eng = @(@($Snap.local_engines) | Where-Object { $null -ne $_ } | ForEach-Object { [string]$_.kind })
    if ($eng.Count -gt 0) { $rep['local_engines'] = [string[]]$eng }
    return $rep
}

function Read-HcHubReply {
    param($Response)
    $r = @{ kind = 'fail'; status = [int]$Response.status; error = ''; open_questions = [int64]0
        notify = @(); actions = @(); agent = $null; remote_access = $false }
    if ($Response.status -eq 200) {
        $j = $null
        try { $j = ConvertFrom-HcJsonText $Response.body } catch { }
        if ($j -is [System.Collections.IDictionary] -and $j['ok'] -ne $false) {
            $r.kind = 'ok'
            $r.remote_access = ($j['remote_access'] -eq $true)     # 2.0.12: only an explicit true allows remote access
            try { $r.open_questions = [int64]$j['open_questions'] } catch { }
            if ($null -ne $j['notify']) { $r.notify = @($j['notify']) }
            if ($null -ne $j['actions']) { $r.actions = @($j['actions']) }
            if ($j['agent'] -is [System.Collections.IDictionary]) { $r.agent = $j['agent'] }
        } else { $r.error = 'the hub sent an unreadable reply' }
    } elseif ($Response.status -eq 403 -and $Response.body -match '(?i)unknown device') {
        $r.kind = 'not_joined'; $r.error = 'unknown device'
    } elseif ($Response.status -eq 0) {
        $r.error = $Response.error
    } else {
        $r.error = 'HTTP {0} {1}' -f $Response.status, (Limit-HcText $Response.body 120)
    }
    return $r
}

function Select-HcNewNotifications {
    <# Returns the notify entries not shown before and records their ids (last 200 kept). #>
    param($Notify, $Mem, [string]$DefaultUrl)
    $new = New-Object System.Collections.Generic.List[object]
    foreach ($n in @($Notify)) {
        if (-not ($n -is [System.Collections.IDictionary])) { continue }
        $id = [string]$n['id']
        if (-not $id -or $id.Length -gt 200) { continue }
        if ($Mem.shown_notify.Contains($id)) { continue }
        $title = Limit-HcText ([string]$n['title']) 63
        if (-not $title) { $title = 'Home Cloud' }
        $text = Limit-HcText ([string]$n['text']) 255
        if (-not $text) { $text = $title }
        $url = [string]$n['url']
        if ($url -notmatch '^https?://[^\s"<>]+$') { $url = $DefaultUrl }
        $new.Add(@{ id = $id; title = $title; text = $text; url = $url })
        $Mem.shown_notify.Add($id)
    }
    while ($Mem.shown_notify.Count -gt $script:HcMaxNotifyIds) { $Mem.shown_notify.RemoveAt(0) }
    return , ($new.ToArray())
}

# ------------------------------------------------------------------------------------------------ keeper

function New-HcKeeper {
    param([switch]$Disabled)
    return @{ disabled = [bool]$Disabled; failures = 0; attempts = 0; next_start_at = 0.0; last_error = ''
        process_seen = $false; healthy = $false; last_pid = 0 }
}

function Find-HcSyncthingProcess {
    param($Cfg)
    $homeArg = $script:HcPaths.StHome
    try {
        $procs = @(Get-CimInstance -ClassName Win32_Process -Filter "Name = 'syncthing.exe'" -ErrorAction Stop)
        foreach ($p in $procs) {
            $cl = [string]$p.CommandLine
            if ($cl -and $cl.IndexOf($homeArg, [StringComparison]::OrdinalIgnoreCase) -ge 0) { return [int]$p.ProcessId }
        }
    } catch { }
    return 0
}

function Start-HcSyncthingProcess {
    param($Cfg, $Keeper)
    $exe = $script:HcPaths.StExe
    if (-not [System.IO.File]::Exists($exe)) { $Keeper.last_error = 'syncthing\syncthing.exe is missing'; return $false }
    $argLine = 'serve --home="{0}" --no-browser --no-upgrade --log-file="{1}" --log-max-size=10485760 --log-max-old-files=3' -f
        $script:HcPaths.StHome, $script:HcPaths.StLog
    try {
        $p = Start-Process -FilePath $exe -ArgumentList $argLine -WindowStyle Hidden -WorkingDirectory $script:HcPaths.Home -PassThru -ErrorAction Stop
        $Keeper.last_pid = $p.Id
        $Keeper.last_error = ''
        Write-HcLog ('Started Syncthing (pid {0})' -f $p.Id)
        return $true
    } catch {
        $Keeper.last_error = Get-HcShortError $_
        Write-HcLog ('Could not start Syncthing: ' + $Keeper.last_error) 'ERROR'
        return $false
    }
}

function Set-HcKeeperHealthy {
    <# Syncthing answers (seen by the keeper or by the 3 s state cycle): the start attempts succeeded. #>
    param($Keeper)
    if ($Keeper.attempts -gt 0 -or $Keeper.failures -gt 0) { Write-HcLog 'Syncthing is running' }
    $Keeper.healthy = $true
    $Keeper.failures = 0; $Keeper.attempts = 0; $Keeper.next_start_at = 0.0
    $Keeper.process_seen = $false; $Keeper.last_error = ''
}

function Invoke-HcKeeperStep {
    <#
        Health check; when Syncthing is down, start it (unless disabled). Backoff between attempts:
        10 s, 30 s, 60 s, then every 5 min. failures = attempts that did not bring Syncthing up in time.
        $Clock is monotonic seconds.
    #>
    param($Keeper, $Cfg, [double]$Clock)
    $healthy = Test-HcSyncthingHealth $Cfg
    $Keeper.healthy = $healthy
    if ($healthy) { Set-HcKeeperHealthy $Keeper; return }
    if ($Keeper.disabled) { return }
    if ($Clock -lt $Keeper.next_start_at) { return }
    if ($Keeper.attempts -gt 0) { $Keeper.failures = $Keeper.attempts }
    $existing = Find-HcSyncthingProcess $Cfg
    if ($existing -gt 0) {
        $Keeper.process_seen = $true
        Write-HcLogLimited 'st-hung' ('Syncthing (pid {0}) is running but not answering on {1}' -f $existing, $Cfg.gui_base)
    } else {
        $Keeper.process_seen = $false
        if ($Keeper.attempts -eq 0) { Write-HcLog 'Syncthing is not running - starting it' }
        [void](Start-HcSyncthingProcess -Cfg $Cfg -Keeper $Keeper)
    }
    $Keeper.attempts++
    $idx = $Keeper.attempts - 1
    $delay = $script:HcKeeperLongDelayS
    if ($idx -lt $script:HcKeeperBackoff.Count) { $delay = $script:HcKeeperBackoff[$idx] }
    $Keeper.next_start_at = $Clock + $delay
}

# ------------------------------------------------------------------------------------------------ actions

function Get-HcKnownFolderIds {
    $ids = New-Object System.Collections.Generic.List[string]
    if ($script:Hc -and $script:Hc.snap) { foreach ($f in @($script:Hc.snap.folders)) { if ($f -and $f.id) { $ids.Add([string]$f.id) } } }
    if ($ids.Count -eq 0 -and $script:Hc -and $script:Hc.cfg) {
        foreach ($i in @($script:Hc.cfg.folder_ids) + @($script:Hc.cfg.extra.Keys)) { if ($i) { $ids.Add([string]$i) } }
    }
    return , ($ids.ToArray())
}

function Invoke-HcRescan {
    param($Cfg, [string]$Folder)
    $known = Get-HcKnownFolderIds
    if ($Folder) {
        if ($known -cnotcontains $Folder) { return @{ ok = $false; output = ("unknown folder '{0}'" -f (Limit-HcText $Folder 80)) } }
        $targets = @($Folder)
    } else { $targets = $known }
    if ($targets.Count -eq 0) { return @{ ok = $false; output = 'no folders configured' } }
    $ok = $true; $msgs = New-Object System.Collections.Generic.List[string]
    foreach ($id in $targets) {
        $r = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/scan?folder=' + (Get-HcEsc $id)) -Method POST -TimeoutMs 15000
        if ($r.ok) { $msgs.Add("rescan of '$id' requested") } else { $ok = $false; $msgs.Add("rescan of '$id' failed: " + $r.error) }
    }
    return @{ ok = $ok; output = ($msgs -join "`n") }
}

function Invoke-HcStPost {
    param($Cfg, [string]$Path, [string]$OkText)
    $r = Invoke-HcSt -Cfg $Cfg -Path $Path -Method POST -TimeoutMs 10000
    if ($r.ok) { return @{ ok = $true; output = $OkText } }
    return @{ ok = $false; output = ('Syncthing refused: ' + $r.error) }
}

function Invoke-HcStartSync {
    param($Cfg)
    if (Test-HcSyncthingHealth $Cfg) { return @{ ok = $true; output = 'Syncthing is already running' } }
    $k = $script:Hc.keeper
    if ($k.disabled) { return @{ ok = $false; output = 'Syncthing start is disabled for this agent (-NoSyncthingStart)' } }
    $existing = Find-HcSyncthingProcess $Cfg
    if ($existing -le 0) {
        if (-not (Start-HcSyncthingProcess -Cfg $Cfg -Keeper $k)) { return @{ ok = $false; output = ('could not start Syncthing: ' + $k.last_error) } }
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt 30) {
        if (Test-HcSyncthingHealth $Cfg) {
            $k.failures = 0; $k.attempts = 0; $k.next_start_at = 0.0; $k.process_seen = $false
            return @{ ok = $true; output = 'Syncthing started and answers' }
        }
        Start-Sleep -Milliseconds 500
    }
    if ($existing -gt 0) { return @{ ok = $false; output = ('Syncthing (pid {0}) is running but not answering' -f $existing) } }
    return @{ ok = $false; output = 'Syncthing was started but does not answer yet' }
}

function Invoke-HcCapture {
    param([string]$Exe, [string]$Arguments, [int]$TimeoutMs = 10000)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = $Arguments
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $p = [System.Diagnostics.Process]::Start($psi)
    $outTask = $p.StandardOutput.ReadToEndAsync()
    $errTask = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit($TimeoutMs)) {
        try { $p.Kill() } catch { }
        return @{ ok = $false; exit = -1; output = ''; error = 'timed out' }
    }
    $p.WaitForExit()
    return @{ ok = ($p.ExitCode -eq 0); exit = $p.ExitCode; output = $outTask.Result; error = $errTask.Result }
}

function Get-HcTailscaleExe {
    if ($env:HUB_STAGING -eq '1') {
        # staging/tests never touch the real tailscale
        if ($env:HOMECLOUD_TAILSCALE_EXE) { return $env:HOMECLOUD_TAILSCALE_EXE }
        return ''
    }
    return 'C:\Program Files\Tailscale\tailscale.exe'
}

function Get-HcTailscaleSummary {
    <# tailscale status --json reduced to Self.Online/HostName and the server peer's Online/LastSeen. #>
    param($Cfg)
    $exe = Get-HcTailscaleExe
    if (-not $exe) { return 'not checked (staging)' }
    if (-not [System.IO.File]::Exists($exe)) { return 'tailscale.exe not found' }
    try {
        $r = Invoke-HcCapture -Exe $exe -Arguments 'status --json' -TimeoutMs 10000
        if (-not $r.output) { return ('no output (exit {0}) {1}' -f $r.exit, (Limit-HcText $r.error 200)) }
        $j = ConvertFrom-HcJsonText $r.output
        $self = $j['Self']
        $out = [ordered]@{ self = [ordered]@{ online = $null; host_name = '' }; server = $null }
        if ($self -is [System.Collections.IDictionary]) {
            $out.self.online = $self['Online']; $out.self.host_name = [string]$self['HostName']
        }
        $peers = $j['Peer']
        $srv = [string]$Cfg.server
        $fqdn = ([string]$Cfg.server_fqdn).TrimEnd('.')
        if ($peers -is [System.Collections.IDictionary]) {
            foreach ($k in @($peers.Keys)) {
                $p = $peers[$k]
                if (-not ($p -is [System.Collections.IDictionary])) { continue }
                $hn = [string]$p['HostName']; $dn = ([string]$p['DNSName']).TrimEnd('.')
                $isServer = ($srv -and $hn -ieq $srv) -or ($fqdn -and $dn -ieq $fqdn) -or ($srv -and $dn -like ($srv + '.*'))
                if ($isServer) {
                    $out.server = [ordered]@{ host_name = $hn; online = $p['Online']; last_seen = [string]$p['LastSeen'] }
                    break
                }
            }
        }
        return (ConvertTo-Json -InputObject $out -Depth 5 -Compress)
    } catch { return ('could not read tailscale status: ' + (Get-HcShortError $_)) }
}

function Get-HcDiagText {
    param($Cfg)
    $diag = New-Object System.Collections.Generic.List[string]
    $mem = $script:Hc.mem
    $inv = [Globalization.CultureInfo]::InvariantCulture
    $diag.Add('== Home Cloud agent ==')
    $diag.Add(('version {0}, pid {1}, name {2}, computer {3}' -f $script:AgentVersion, $PID, $Cfg.name, $env:COMPUTERNAME))
    $diag.Add(('state: {0} - {1} (since {2})' -f $mem.state, $mem.detail, (Format-HcLocalTime $mem.since)))
    $diag.Add(('hub: {0}  last good report: {1}  hub error: {2}' -f $Cfg.hub, (Format-HcLocalTime $mem.hub_ok_at), $mem.hub_last_error))
    $diag.Add(('keeper: failures {0}, attempts {1}, disabled {2}, last error: {3}' -f $script:Hc.keeper.failures,
            $script:Hc.keeper.attempts, $script:Hc.keeper.disabled, $script:Hc.keeper.last_error))

    $diag.Add('== Syncthing ==')
    $snap = Get-HcSyncthingSnapshot -Cfg $Cfg
    $script:Hc.snap = $snap
    $diag.Add(('health: {0}{1}' -f $(if ($snap.running) { 'OK' } else { 'DOWN' }), $(if ($snap.health_error) { ' (' + $snap.health_error + ')' } else { '' })))
    $diag.Add(('version: {0}  uptime: {1} s  gui: {2}' -f $snap.version, $snap.uptime_s, $Cfg.gui_base))
    $myId = [string]$snap.my_id
    $diag.Add(('this device: {0}  client.json device_id matches: {1}' -f $myId, ($myId -eq $Cfg.device_id)))
    if ($snap.rest_error) { $diag.Add('REST problem: ' + $snap.rest_error) }

    $diag.Add('== Connections ==')
    foreach ($d in @($snap.devices)) {
        if (-not $d) { continue }
        $tag = ''
        if ($d.id -eq $Cfg.server_device_id) { $tag = ' (server ' + $Cfg.server + ')' }
        $diag.Add(('{0}{1}: connected={2} paused={3} address={4} client={5}' -f $d.id.Substring(0, [Math]::Min(7, $d.id.Length)),
                $tag, $d.connected, $d.paused, $d.address, $d.client))
    }
    if ($snap.server_dial_error) { $diag.Add('last dial error: ' + $snap.server_dial_error) }

    $diag.Add('== Folders ==')
    foreach ($f in @($snap.folders)) {
        if (-not $f) { continue }
        $diag.Add(('{0} ({1}): state={2} need_files={3} need_bytes={4} server_completion={5} remote={6} pull_errors={7} error={8}' -f
                $f.id, $f.label, $f.state, $f.need_files, $f.need_bytes, $f.server_completion, $f.remote_state, $f.pull_errors, $f.error))
        foreach ($fe in @($f.folder_errors)) { if ($fe) { $diag.Add(('   {0}: {1}' -f $fe.path, $fe.error)) } }
    }
    $diag.Add('== Progress ==')
    $prog = $script:Hc.progress
    if ($null -eq $prog) { $prog = New-HcProgress -Snap $snap }
    $diag.Add((ConvertTo-HcJson $prog.total))
    foreach ($pe in @($prog.folders)) {
        if (-not $pe) { continue }
        $diag.Add(('{0}: upload {1} | download {2}' -f $pe.id, (ConvertTo-HcJson $pe.up), (ConvertTo-HcJson $pe.down)))
    }
    $diag.Add('== Syncthing system errors ==')
    foreach ($e in @($snap.system_errors)) { if ($e) { $diag.Add(('{0}  {1}' -f (Format-HcLocalTime $e.when), $e.message)) } }

    $diag.Add('== Disk free (GB) ==')
    $df = Get-HcDiskFree $Cfg
    foreach ($k in @($df.Keys)) { $diag.Add(('{0} {1}' -f $k, [string]::Format($inv, '{0:0.0}', $df[$k]))) }

    $diag.Add('== Files folder entries (where they are now) ==')
    try { foreach ($ln in (Get-HcCloudFindLines $Cfg)) { $diag.Add($ln) } } catch { $diag.Add('could not look: ' + (Get-HcShortError $_)) }

    $diag.Add('== Time ==')
    $tz = [System.TimeZoneInfo]::Local
    $diag.Add(('local {0}  zone {1} ({2})  utc {3}' -f [DateTimeOffset]::Now.ToString('yyyy-MM-dd HH:mm:ss zzz', $inv), $tz.Id,
            $tz.DisplayName, [DateTime]::UtcNow.ToString('yyyy-MM-dd HH:mm:ss', $inv)))

    $diag.Add('== Tailscale ==')
    $diag.Add((Get-HcTailscaleSummary $Cfg))

    $diag.Add('== syncthing.log (last 200 lines, filtered) ==')
    foreach ($ln in (Get-HcTailLines -Path $script:HcPaths.StLog -Count 200)) { $diag.Add($ln) }
    $diag.Add('== agent.log (last 100 lines, filtered) ==')
    foreach ($ln in (Get-HcTailLines -Path $script:HcPaths.Log -Count 100)) { $diag.Add($ln) }

    $safe = Select-HcSafeLines -Lines $diag.ToArray()
    return (Limit-HcUtf8Text -Text ($safe -join "`n") -MaxBytes $script:HcMaxOutputBytes)
}

function Get-HcCloudFindLines {
    <#
        2.0.3 (2026-12-11, home-pc's Cloud folder went missing): where the files folder's entries are now - the files
        folder itself, the Desktop, the user folder, this user's Recycle Bin and every other drive (a USB copy).
        Read-only: nothing is moved or changed.
    #>
    param($Cfg)
    $out = New-Object System.Collections.Generic.List[string]
    $inv = [Globalization.CultureInfo]::InvariantCulture
    $fp = [string]$Cfg.folder_paths['files']
    $desk = Get-HcDesktopDir
    $prof = [string]$env:USERPROFILE
    $names = @{}
    foreach ($n in @('Cloud', 'Obsidian', 'Trading', 'Server + Cloud Shit', 'home-cloud-main.zip', 'Obsidian.zip')) { $names[$n] = $true }
    if ($fp -and [System.IO.Directory]::Exists($fp)) { foreach ($n in (Read-HcKeepFile $fp).names) { $names[$n] = $true } }
    $sizeOf = {
        param([string]$P)
        $s = Get-HcEntrySize -Path $P -LockCheckMax 0
        return ('files={0} GB={1}' -f $s.files, [string]::Format($inv, '{0:0.00}', $s.bytes / 1GB))
    }
    $fmtEntry = {
        param($E, [bool]$Big)
        $l = '  {0}{1}  modified {2}  created {3}' -f $E.Name, $(if ($E.PSIsContainer) { '\' } else { '' }),
            $E.LastWriteTime.ToString('yyyy-MM-dd HH:mm', $inv), $E.CreationTime.ToString('yyyy-MM-dd HH:mm', $inv)
        if ($Big) { $l += '  ' + (& $sizeOf $E.FullName) }
        return $l
    }
    $out.Add(('files folder {0}: exists={1}  names looked for: {2}' -f $fp, [bool]($fp -and [System.IO.Directory]::Exists($fp)), (@($names.Keys) -join ', ')))
    foreach ($root in @($fp, $desk)) {
        if (-not $root -or -not [System.IO.Directory]::Exists($root)) { continue }
        $out.Add(('-- {0}' -f $root))
        foreach ($e in @(Get-ChildItem -LiteralPath $root -Force -ErrorAction SilentlyContinue)) {
            $out.Add((& $fmtEntry $e (($root -ne $fp) -and $names.ContainsKey($e.Name))))      # 2.0.9: no sizes inside the files folder (too slow for a 60 s diag)
        }
    }
    if ($prof -and [System.IO.Directory]::Exists($prof)) {
        $out.Add(('-- {0} (entries named like the files folder or its entries, two levels)' -f $prof))
        foreach ($e in @(Get-ChildItem -LiteralPath $prof -Force -Directory -ErrorAction SilentlyContinue)) {
            if ($e.Name -eq 'AppData') { continue }
            if ($names.ContainsKey($e.Name) -or $e.Name -like 'Cloud*') { $out.Add((& $fmtEntry $e ($e.FullName -ne $fp))) }
            if ($e.FullName -eq $fp -or $e.FullName -eq $desk) { continue }
            foreach ($e2 in @(Get-ChildItem -LiteralPath $e.FullName -Force -ErrorAction SilentlyContinue)) {
                if ($e2.FullName -eq $desk -or $e2.FullName -eq $fp) { continue }
                if ($names.ContainsKey($e2.Name) -or $e2.Name -like 'Cloud*') { $out.Add(('  ' + $e.Name + '\' + ((& $fmtEntry $e2 $true).TrimStart()))) }
            }
        }
    }
    $out.Add('-- Recycle Bin (this user; entries deleted from ' + $prof + ', newest first)')
    $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $rows = New-Object System.Collections.Generic.List[object]
    foreach ($dr in [System.IO.DriveInfo]::GetDrives()) {
        if (-not $dr.IsReady -or $dr.DriveType -eq [System.IO.DriveType]::Network -or $dr.DriveType -eq [System.IO.DriveType]::CDRom) { continue }
        $bin = Join-Path $dr.RootDirectory.FullName ('$Recycle.Bin\' + $sid)
        if (-not [System.IO.Directory]::Exists($bin)) { continue }
        foreach ($i in @([System.IO.Directory]::GetFiles($bin, '$I*'))) {
            try {
                $b = [System.IO.File]::ReadAllBytes($i)
                if ($b.Length -lt 28) { continue }
                $ver = [BitConverter]::ToInt64($b, 0)
                $size = [BitConverter]::ToInt64($b, 8)
                $when = [DateTime]::FromFileTime([BitConverter]::ToInt64($b, 16))
                if ($ver -ge 2) {
                    $len = [BitConverter]::ToInt32($b, 24)
                    $orig = [System.Text.Encoding]::Unicode.GetString($b, 28, [Math]::Max(0, [Math]::Min(($len - 1) * 2, $b.Length - 28)))
                } else {
                    $orig = [System.Text.Encoding]::Unicode.GetString($b, 24, [Math]::Min(520, $b.Length - 24)).TrimEnd([char]0)
                }
                $orig = $orig.TrimEnd([char]0)
                if (-not $orig.StartsWith($prof, [StringComparison]::OrdinalIgnoreCase)) { continue }
                $rn = '$R' + [System.IO.Path]::GetFileName($i).Substring(2)
                $rp = Join-Path $bin $rn
                $rows.Add([pscustomobject]@{ when = $when; orig = $orig; size = $size; r = $rp
                        has = ([System.IO.Directory]::Exists($rp) -or [System.IO.File]::Exists($rp)) })
            } catch { }
        }
    }
    $sorted = @($rows | Sort-Object -Property when -Descending)
    $out.Add(('  {0} entries' -f $sorted.Count))
    foreach ($r in ($sorted | Select-Object -First 60)) {
        $out.Add(('  {0}  GB={1}  {2}  -> {3} (there: {4})' -f $r.when.ToString('yyyy-MM-dd HH:mm', $inv),
                [string]::Format($inv, '{0:0.00}', $r.size / 1GB), $r.orig, $r.r, $r.has))
    }
    $out.Add('-- Drives (entries named like the files folder or its entries, two levels; C: is above)')
    foreach ($dr in [System.IO.DriveInfo]::GetDrives()) {
        if (-not $dr.IsReady) { $out.Add(('  {0} {1} not ready' -f $dr.Name, $dr.DriveType)); continue }
        $out.Add(('  {0} {1} {2} label="{3}" free GB={4} of {5}' -f $dr.Name, $dr.DriveType, $dr.DriveFormat, $dr.VolumeLabel,
                [string]::Format($inv, '{0:0.0}', $dr.AvailableFreeSpace / 1GB), [string]::Format($inv, '{0:0.0}', $dr.TotalSize / 1GB)))
        if ($dr.RootDirectory.FullName -like 'C:*' -or $dr.DriveType -eq [System.IO.DriveType]::Network -or $dr.DriveType -eq [System.IO.DriveType]::CDRom) { continue }
        foreach ($t in @(Get-ChildItem -LiteralPath $dr.RootDirectory.FullName -Force -ErrorAction SilentlyContinue)) {
            if ($t.Name -like '$*' -or $t.Name -eq 'System Volume Information') { continue }
            if ($names.ContainsKey($t.Name) -or $t.Name -like 'Cloud*') { $out.Add(('  ' + $t.FullName + '  ' + (& $sizeOf $t.FullName))) }
            elseif ($t.PSIsContainer) {
                foreach ($t2 in @(Get-ChildItem -LiteralPath $t.FullName -Force -ErrorAction SilentlyContinue)) {
                    if ($names.ContainsKey($t2.Name) -or $t2.Name -like 'Cloud*') { $out.Add(('  ' + $t2.FullName + '  ' + (& $sizeOf $t2.FullName))) }
                }
            }
        }
    }
    return $out.ToArray()
}

function Invoke-HcAction {
    <# Fixed whitelist. Anything else -> @{ok=$false; output='action not allowed'}. #>
    param($Action)
    $name = ''
    $actionArgs = $null
    if ($Action -is [System.Collections.IDictionary]) { $name = [string]$Action['action']; $actionArgs = $Action['args'] }
    if ($script:HcAllowedActions -cnotcontains $name) { return @{ ok = $false; output = 'action not allowed' } }
    $cfg = $script:Hc.cfg
    try {
        switch -CaseSensitive ($name) {
            'ping' {
                $pong = ('pong from {0} ({1}), agent {2}, {3}' -f $cfg.name, $env:COMPUTERNAME,
                        $script:AgentVersion, [DateTimeOffset]::Now.ToString('yyyy-MM-dd HH:mm:ss zzz', [Globalization.CultureInfo]::InvariantCulture))
                if ($script:Hc.cloud -and $script:Hc.cloud['verify_summary']) { $pong += "`n" + [string]$script:Hc.cloud['verify_summary'] }
                if ($script:Hc.cloud -and $script:Hc.cloud['dupzip_summary']) { $pong += "`n" + [string]$script:Hc.cloud['dupzip_summary'] }
                $dm = Join-Path $script:HcPaths.Home 'dupzip-20261211.done'
                if (-not ($script:Hc.cloud -and $script:Hc.cloud['dupzip_summary']) -and [System.IO.File]::Exists($dm)) { try { $pong += "`n" + [System.IO.File]::ReadAllText($dm) } catch { } }
                $pong += "`nfolder guard (cannot be deleted, moved or renamed while Home Cloud runs): " + $(if ($script:HcGuard.Count) { (@($script:HcGuard.Keys) | Sort-Object) -join ' | ' } else { 'nothing' })
                if ($script:HcGuardOff.Count) { $pong += "`nfolder guard let go for now: " + ((@($script:HcGuardOff.Keys) | Sort-Object) -join ' | ') }
                return @{ ok = $true; output = $pong }
            }
            'diag' { return @{ ok = $true; output = (Get-HcDiagText $cfg) } }
            'rescan' {
                $folder = ''
                if ($actionArgs -is [System.Collections.IDictionary] -and $null -ne $actionArgs['folder']) { $folder = [string]$actionArgs['folder'] }
                return (Invoke-HcRescan -Cfg $cfg -Folder $folder)
            }
            'restart-sync' { return (Invoke-HcStPost -Cfg $cfg -Path '/rest/system/restart' -OkText 'Syncthing is restarting') }
            'pause-all' { return (Invoke-HcStPost -Cfg $cfg -Path '/rest/system/pause' -OkText 'Paused syncing with all devices') }
            'resume-all' { return (Invoke-HcStPost -Cfg $cfg -Path '/rest/system/resume' -OkText 'Resumed syncing with all devices') }
            'start-sync' { return (Invoke-HcStartSync -Cfg $cfg) }
            'send-rt-book' { return (Send-HcRtBook -Cfg $cfg) }
            'keep' { return (Invoke-HcActionKeep -Cfg $cfg -A $actionArgs) }
            'review' { return (Invoke-HcActionReview -Cfg $cfg -A $actionArgs) }
            { $script:HcRemoteActions -ccontains $_ } {
                $r = Invoke-HcRemoteAction -Name $name -A $actionArgs
                Write-HcLog ('Remote access: {0} -> {1}' -f (Get-HcRemoteSummary -Name $name -A $actionArgs),
                        $(if ($r.job) { 'started' } elseif ($r.ok) { 'done' } else { 'refused/failed: ' + (Limit-HcText ([string]$r.output) 200) }))
                return $r
            }
        }
    } catch {
        return @{ ok = $false; output = ('action failed: ' + (Get-HcShortError $_)) }
    }
    return @{ ok = $false; output = 'action not allowed' }
}

function Find-HcRtFolders {
    <# Reverse Trading folders on this PC (app\account.py + data\account.json), up to two levels under the apps root
       and the Desktop. (2.0.0: the Desktop through Get-HcDesktopDir - the same folder as 1.0.2, but staging never looks
       at the real Desktop.) #>
    param($Cfg)
    $roots = @()
    foreach ($r in @([string]$Cfg.apps_root, (Get-HcDesktopDir))) {
        if ($r -and [System.IO.Directory]::Exists($r) -and $roots -notcontains $r) { $roots += $r }
    }
    $found = @()
    foreach ($r in $roots) {
        $lvl1 = @(Get-ChildItem -LiteralPath $r -Directory -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
        $lvl2 = @()
        foreach ($c in $lvl1) { $lvl2 += @(Get-ChildItem -LiteralPath $c -Directory -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName }) }
        foreach ($d in (@($r) + $lvl1 + $lvl2)) {
            if ((Split-Path -Leaf $d) -like 'Reverse Trading*' -and [System.IO.File]::Exists((Join-Path $d 'data\account.json')) -and [System.IO.File]::Exists((Join-Path $d 'app\account.py'))) {
                if ($found -notcontains $d) { $found += $d }
            }
        }
    }
    return , $found
}

function Send-HcRtBook {
    <# 1.0.2: uploads this PC's Reverse Trading book (data\*.json + notes\ + drawings\, never config.json, logs or
       anything named like a secret) to the hub (api/agent/rtbook), which only stores it. Read-only on this PC. #>
    param($Cfg)
    $all = Find-HcRtFolders $Cfg
    if ($all.Count -eq 0) { return @{ ok = $false; output = 'no Reverse Trading folder with data\account.json on this PC' } }
    $best = $all | Sort-Object { [System.IO.File]::GetLastWriteTimeUtc((Join-Path $_ 'data\account.json')) } -Descending | Select-Object -First 1
    $data = Join-Path $best 'data'
    $skip = '(?i)^config\.json$|^news|^supervisor\.json$|before-restore|token|secret|password|apikey|api-key|\.log$'
    $files = [ordered]@{}
    $total = [int64]0
    $list = @(Get-ChildItem -LiteralPath $data -File -Filter '*.json' -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch $skip } | ForEach-Object { @{ rel = $_.Name; full = $_.FullName; len = $_.Length } })
    foreach ($sub in 'notes', 'drawings') {
        $sd = Join-Path $data $sub
        if ([System.IO.Directory]::Exists($sd)) {
            $list += @(Get-ChildItem -LiteralPath $sd -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -notmatch $skip -and $_.Name -match '^[A-Za-z0-9._ \-]{1,80}$' } | ForEach-Object { @{ rel = ($sub + '/' + $_.Name); full = $_.FullName; len = $_.Length } })
        }
    }
    foreach ($f in $list) {
        $total += [int64]$f.len
        if ($total -gt 3500000) { return @{ ok = $false; output = ('the book is larger than 3.5 MB (' + $total + ' bytes so far); nothing sent') } }
        $files[$f.rel] = [Convert]::ToBase64String([System.IO.File]::ReadAllBytes($f.full))
    }
    $acct = [System.IO.File]::GetLastWriteTime((Join-Path $data 'account.json')).ToString('yyyy-MM-dd HH:mm:ss', [Globalization.CultureInfo]::InvariantCulture)
    $body = [ordered]@{ device_id = [string]$Cfg.device_id; folder = $best; found = @($all); running = @($script:Hc.engines)
        agent_version = $script:AgentVersion; account_json_time = $acct; files = $files }
    $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $body))
    $r = Invoke-HcHubHttp -Cfg $Cfg -Method POST -Path 'api/agent/rtbook' -Body $bytes -TimeoutMs 60000
    if ($r.status -ne 200) { return @{ ok = $false; output = ('upload failed: ' + $(if ($r.error) { $r.error } else { 'HTTP ' + $r.status + ' ' + (Limit-HcText $r.body 200) })) } }
    Write-HcLog ('Sent the Reverse Trading book ({0} files, {1} bytes) from {2} to the server' -f $files.Count, $total, $best)
    return @{ ok = $true; output = ('sent {0} files ({1} bytes) from {2}; account.json written {3}; Reverse Trading folders here: {4}; trading engines running on this PC: {5}' -f $files.Count, $total, $best, $acct, ($all -join ' | '), @($script:Hc.engines).Count) }
}

function Send-HcActionResult {
    param($Cfg, [string]$Id, [bool]$Ok, [string]$Output)
    $body = [ordered]@{
        device_id = [string]$Cfg.device_id
        id        = $Id
        ok        = $Ok
        output    = (Limit-HcUtf8Text -Text $Output -MaxBytes $script:HcMaxOutputBytes)
    }
    $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $body))
    return (Invoke-HcHubHttp -Cfg $Cfg -Method POST -Path 'api/agent/result' -Body $bytes -TimeoutMs 15000)
}

# ------------------------------------------------------------------------------------------------ remote access (2.0.12)

function Invoke-HcActionReview {
    <# the hub's "review" action (the app's buttons / Claude in the app): server-wins = 'S', keep-mine = 'M' #>
    param($Cfg, $A)
    $folder = ''; $choice = ''
    if ($A -is [System.Collections.IDictionary]) { $folder = [string]$A['folder']; $choice = [string]$A['choice'] }
    if ($folder -notmatch '^[A-Za-z0-9._-]{1,64}$') { return @{ ok = $false; output = 'bad folder id' } }
    $c = ''
    if ($choice -ceq 'server-wins') { $c = 'S' } elseif ($choice -ceq 'keep-mine') { $c = 'M' }
    if (-not $c) { return @{ ok = $false; output = 'the choice must be server-wins or keep-mine' } }
    $r = Invoke-HcReviewCommand -Cfg $Cfg -Folder $folder -Choice $c
    Write-HcLog ('Review of {0} answered from the hub ({1}): {2}' -f $folder, $choice, $r.output)
    return $r
}

function Get-HcRemoteSummary {
    <# what a remote action does, for this PC's log (never file contents) #>
    param([string]$Name, $A)
    $p = ''; if ($A -is [System.Collections.IDictionary]) { $p = [string]$A['path'] }
    switch ($Name) {
        'run' { return ('run: ' + (Limit-HcText ([string]$A['command']) 200)) }
        'fs-write' { return ('write ' + $p) }
        'fs-delete' { return ('move to the Recycle Bin: ' + $p) }
        'fs-read' { return ('read ' + $p) }
        'fs-list' { return ('list ' + $p) }
    }
    return $Name
}

function Get-HcRemoteOff {
    <# '' when remote access is on; else why it is off (the hub's switch, or this PC's own off-file) #>
    $off = Join-Path $script:HcPaths.Home 'remote-access-off'
    if ([System.IO.File]::Exists($off)) { return ('remote access is switched off on this PC (the file ' + $off + ' exists)') }
    if (-not ($script:Hc -and $script:Hc.remote_ok)) { return 'remote access is switched off in the Home Cloud app (Settings)' }
    return ''
}

function Resolve-HcRemotePath {
    <# @{ ok; path; why }: an absolute local path (C:\...), normalised; no UNC/device form, no alternate data stream,
       no wildcard, no '..', and no junction or symbolic link on the way (they could lead into a refused folder) #>
    param([string]$Path)
    $p = ([string]$Path).Replace('/', '\').Trim()
    $bad = @{ ok = $false; path = ''; why = 'the path must be an absolute path on this PC, like C:\Users\me\file.txt' }
    if (-not $p -or $p.Length -gt 1024 -or $p -notmatch '^[A-Za-z]:\\' -or $p.Substring(2).Contains(':') -or $p -match '[\x00-\x1f<>"|?*]') { return $bad }
    if (@($p.Split('\') | Where-Object { $_ -eq '..' }).Count -gt 0) { return $bad }
    try { $full = [System.IO.Path]::GetFullPath($p) } catch { return $bad }
    if ($full -notmatch '^[A-Za-z]:\\') { return $bad }
    $full = $full.TrimEnd('\'); if ($full.Length -eq 2) { $full += '\' }
    $cur = $full.Substring(0, 3)
    foreach ($seg in @($full.Substring(3).Split([char[]]@('\'), [System.StringSplitOptions]::RemoveEmptyEntries))) {
        $cur = Join-Path $cur $seg
        try {
            $attr = [System.IO.File]::GetAttributes($cur)
            if (($attr -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                # cloud placeholders (OneDrive) are reparse points too, but files, not folders; folders on the way are refused
                if (($attr -band [System.IO.FileAttributes]::Directory) -ne 0) {
                    return @{ ok = $false; path = $full; why = ('refused: ' + $cur + ' is a junction or link (it could lead anywhere)') }
                }
            }
        } catch [System.IO.FileNotFoundException] { break } catch [System.IO.DirectoryNotFoundException] { break } catch { break }
    }
    return @{ ok = $true; path = $full; why = '' }
}

function Get-HcRemoteRefusal {
    <#
        Why this PC refuses a remote action on $Full ('' = allowed). $Mode: list | read | write | delete.
        Never: secrets (any app's data\ folder, .env, keys, tokens, passwords, hanko.json, config.json, browser and
        Windows credential stores, ssh/gpg/cloud keys), this agent's own folder (Syncthing's keys, client.json), Syncthing's
        own files (.stfolder .stignore .stkeep .stglobalignore .stversions ~syncthing~); never changing a trading app
        (Reverse Trading, Hankotrade, Trading View Copy) or Windows itself.
    #>
    param([string]$Full, [string]$Mode)
    $segs = @($Full.Split([char[]]@('\'), [System.StringSplitOptions]::RemoveEmptyEntries))
    $leaf = ''; if ($segs.Count -gt 1) { $leaf = $segs[-1] }
    $agentHome = [string]$script:HcPaths.Home
    if ($agentHome -and ($Full -ieq $agentHome.TrimEnd('\') -or $Full.StartsWith($agentHome.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase))) {
        return 'refused: the Home Cloud agent''s own folder (Syncthing keys, client.json, the agent itself)'
    }
    foreach ($s in $segs) {
        if ($s -ieq 'data') { return 'refused: an app''s data folder (it holds account tokens and keys)' }
        if ($s -match '^(?i)\.(ssh|gnupg|aws|azure|kube|docker)$') { return 'refused: a folder with keys' }
        if ($s -match '^(?i)(\.stfolder|\.stversions|\.stignore|\.stkeep|\.stglobalignore)$' -or $s -match '(?i)~syncthing~|^\.syncthing\.') {
            return 'refused: Syncthing''s own files are never touched'
        }
        if ($s -match '^(?i)(HankotradeApp|syncthing-home)$') { return 'refused: a folder with account keys' }
    }
    if ($Full -match '(?i)\\Microsoft\\(Credentials|Protect|Vault|Crypto|SystemCertificates)(\\|$)') { return 'refused: Windows'' own key and password store' }
    if ($leaf -and $Mode -ne 'list') {
        if ($leaf -match '(?i)^\.env(\..*)?$|\.(pem|key|pfx|p12|kdbx|ppk|gpg|asc|jks|keystore)$|^id_(rsa|dsa|ecdsa|ed25519)|token|secret|passw|apikey|api[-_]key|credential|^(hanko|config|client|logins)\.json$|^(login data|cookies|web data|local state|key[34]\.db|cert9\.db)$') {
            return 'refused: this file may hold a secret (key, token, password)'
        }
    }
    if ($Mode -eq 'write' -or $Mode -eq 'delete') {
        foreach ($s in $segs) {
            if ($s -match '(?i)reverse trading|hankotrade|trading view copy') {
                return 'refused: trading app files are only changed on asus (Home Cloud deploys them)'
            }
        }
        $win = [string]$env:windir
        foreach ($sys in @($win, [string]$env:ProgramFiles, [string]${env:ProgramFiles(x86)}, [string]$env:ProgramData)) {
            if ($sys -and ($Full -ieq $sys -or $Full.StartsWith($sys.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase))) {
                return 'refused: Windows and installed programs are not changed this way'
            }
        }
    }
    if ($Mode -eq 'delete') {
        if ($segs.Count -le 2) { return 'refused: a drive or a top-level folder is never removed' }
        $up = [string]$env:USERPROFILE
        if ($up -and $Full -ieq $up.TrimEnd('\')) { return 'refused: the user''s own profile folder is never removed' }
        foreach ($k in @('Desktop', 'MyDocuments', 'MyPictures', 'MyMusic', 'MyVideos')) {
            $kf = [Environment]::GetFolderPath($k)
            if ($kf -and $Full -ieq $kf.TrimEnd('\')) { return ('refused: the whole ' + $k + ' folder is never removed') }
        }
    }
    return ''
}

function Test-HcRemoteCommand {
    <# '' = the command may run; else why not. A command line can be written in endless ways, so this only stops the
       plain mentions (trading apps and engines, secrets, Syncthing's files, this agent); the real limits are the
       hub's switch, the log, and that only Claude in the app (on the owner's request) can send one. #>
    param([string]$Command)
    if ($Command -match '(?i)reverse trading|hankotrade|trading view copy|oanda|acttrader|app\.supervisor|engine\.py|clientmode') { return 'refused: commands about the trading apps or their engines are not run remotely' }
    if ($Command -match '(?i)\\data\\|config\.json|hanko\.json|client\.json|\.env\b|apikey|api[-_]key|token|secret|passw|credential|\.pem\b|\.key\b|\.ssh|Get-Credential|ConvertFrom-SecureString|cmdkey|vaultcmd|mimikatz') { return 'refused: the command touches secrets (tokens, keys, passwords, data folders)' }
    if ($Command -match '(?i)\.stfolder|\.stignore|\.stkeep|\.stglobalignore|\.stversions|~syncthing~|syncthing-home|HomeCloudAgent') { return 'refused: Syncthing''s own files and the Home Cloud agent are not changed remotely' }
    if ($Command -match '(?i)(Stop-Process|taskkill|kill|spps|Stop-Service|sc(\.exe)?\s+stop)\b[^\r\n]*syncthing|syncthing[^\r\n]*\|\s*(Stop-Process|spps|kill)\b') { return 'refused: Syncthing is restarted with the agent''s own restart-sync action, not by a command' }
    return ''
}

function Invoke-HcRemoteAction {
    <# fs-list / fs-read / fs-write / fs-delete / run. Returns @{ ok; output } (run: @{ ok; output; job }) #>
    param([string]$Name, $A)
    $off = Get-HcRemoteOff
    if ($off) { return @{ ok = $false; output = $off } }
    if (-not ($A -is [System.Collections.IDictionary])) { $A = @{} }
    if ($Name -eq 'run') { return (Start-HcRunJob -A $A) }
    $rp = Resolve-HcRemotePath ([string]$A['path'])
    if (-not $rp.ok) { return @{ ok = $false; output = $rp.why } }
    $full = $rp.path
    $mode = @{ 'fs-list' = 'list'; 'fs-read' = 'read'; 'fs-write' = 'write'; 'fs-delete' = 'delete' }[$Name]
    $why = Get-HcRemoteRefusal -Full $full -Mode $mode
    if ($why) { return @{ ok = $false; output = $why } }
    switch ($Name) {
        'fs-list' { return (Invoke-HcRemoteList $full) }
        'fs-read' { return (Invoke-HcRemoteRead $full $A['max_bytes']) }
        'fs-write' { return (Invoke-HcRemoteWrite $full $A) }
        'fs-delete' {
            if (-not (Test-HcPathExists $full)) { return @{ ok = $false; output = ('not found: ' + $full) } }
            Move-HcToRecycleBin $full
            return @{ ok = $true; output = ('moved to the Recycle Bin: ' + $full) }
        }
    }
    return @{ ok = $false; output = 'action not allowed' }
}

function Invoke-HcRemoteList {
    param([string]$Full)
    if (-not [System.IO.Directory]::Exists($Full)) {
        if ([System.IO.File]::Exists($Full)) { $fi = New-Object System.IO.FileInfo $Full; return @{ ok = $true; output = ('file  {0,14}  {1}  {2}' -f $fi.Length, $fi.LastWriteTime.ToString('yyyy-MM-dd HH:mm'), $Full) } }
        return @{ ok = $false; output = ('not found: ' + $Full) }
    }
    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add(('{0}' -f $Full))
    $n = 0
    $di = New-Object System.IO.DirectoryInfo $Full
    foreach ($e in $di.EnumerateFileSystemInfos()) {
        $n++
        if ($n -gt $script:HcRemoteListMax) { $lines.Add(('... more than {0} entries; list a subfolder' -f $script:HcRemoteListMax)); break }
        $isDir = (($e.Attributes -band [System.IO.FileAttributes]::Directory) -ne 0)
        $mark = ''
        $isLink = (($e.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
        if ($isLink -and $isDir) { $mark = '  (junction/link)' }
        elseif (Get-HcRemoteRefusal -Full $e.FullName -Mode 'read') { $mark = '  (protected)' }
        if ($isDir) { $lines.Add(('dir   {0,14}  {1}  {2}\{3}' -f '', $e.LastWriteTime.ToString('yyyy-MM-dd HH:mm'), $e.Name, $mark)) }
        else { $lines.Add(('file  {0,14}  {1}  {2}{3}' -f ([System.IO.FileInfo]$e).Length, $e.LastWriteTime.ToString('yyyy-MM-dd HH:mm'), $e.Name, $mark)) }
    }
    return @{ ok = $true; output = ($lines -join "`n") }
}

function Invoke-HcRemoteRead {
    param([string]$Full, $MaxBytes)
    if (-not [System.IO.File]::Exists($Full)) { return @{ ok = $false; output = ('not a file: ' + $Full) } }
    $max = $script:HcRemoteReadMax
    try { if ($null -ne $MaxBytes -and [int64]$MaxBytes -ge 1 -and [int64]$MaxBytes -lt $max) { $max = [int]$MaxBytes } } catch { }
    $fs = [System.IO.File]::Open($Full, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, ([System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete))
    try {
        $size = $fs.Length
        $buf = New-Object byte[] ([int][Math]::Min([int64]$max, $size))
        $got = 0
        while ($got -lt $buf.Length) { $k = $fs.Read($buf, $got, $buf.Length - $got); if ($k -le 0) { break }; $got += $k }
    } finally { $fs.Dispose() }
    if ($got -lt $buf.Length) { $b2 = New-Object byte[] $got; [Array]::Copy($buf, $b2, $got); $buf = $b2 }
    $enc = 'text'; $content = ''
    if ([Array]::IndexOf($buf, [byte]0) -ge 0) { $enc = 'base64' }
    else {
        try {
            $off = 0; if ($buf.Length -ge 3 -and $buf[0] -eq 0xEF -and $buf[1] -eq 0xBB -and $buf[2] -eq 0xBF) { $off = 3 }
            $content = (New-Object System.Text.UTF8Encoding($false, $true)).GetString($buf, $off, $buf.Length - $off)
        } catch { $enc = 'base64' }
    }
    if ($enc -eq 'base64') { $content = [Convert]::ToBase64String($buf) }
    $o = [ordered]@{ path = $Full; size = [int64]$size; returned = [int64]$buf.Length; truncated = ([int64]$buf.Length -lt [int64]$size)
        encoding = $enc; modified = [System.IO.File]::GetLastWriteTime($Full).ToString('yyyy-MM-dd HH:mm:ss'); content = $content }
    return @{ ok = $true; output = (ConvertTo-HcJson $o) }
}

function Invoke-HcRemoteWrite {
    <# writes the whole file: the new content goes to a temp file next to it, the old version (if any) to the Recycle
       Bin, then the temp file takes its place. The folder must exist. #>
    param([string]$Full, $A)
    $enc = [string]$A['encoding']; if (-not $enc) { $enc = 'text' }
    $content = [string]$A['content']
    if ($enc -eq 'base64') { try { $bytes = [Convert]::FromBase64String($content) } catch { return @{ ok = $false; output = 'content is not valid base64' } } }
    elseif ($enc -eq 'text') { $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($content) }
    else { return @{ ok = $false; output = 'encoding must be text or base64' } }
    if ($bytes.Length -gt $script:HcRemoteWriteMax) { return @{ ok = $false; output = 'the file is too big for one write' } }
    $dir = [System.IO.Path]::GetDirectoryName($Full)
    if (-not $dir -or -not [System.IO.Directory]::Exists($dir)) { return @{ ok = $false; output = ('the folder does not exist: ' + $dir) } }
    if ([System.IO.Directory]::Exists($Full)) { return @{ ok = $false; output = ('a folder has that name: ' + $Full) } }
    $tmp = Join-Path $dir ('.hc-write-' + [guid]::NewGuid().ToString('N') + '.tmp')
    [System.IO.File]::WriteAllBytes($tmp, $bytes)
    $old = [System.IO.File]::Exists($Full)
    try {
        if ($old) { Move-HcToRecycleBin $Full }
        [System.IO.File]::Move($tmp, $Full)
    } catch {
        try { if ([System.IO.File]::Exists($tmp)) { [System.IO.File]::Delete($tmp) } } catch { }
        throw
    }
    return @{ ok = $true; output = ('wrote {0} bytes to {1}{2}' -f $bytes.Length, $Full, $(if ($old) { '; the old version is in the Recycle Bin' } else { ' (new file)' })) }
}

function Start-HcRunJob {
    <# a remote PowerShell command as the signed-in user, hidden, with a timeout; the answer is posted when it ends
       (Step-HcRunJobs), so this agent keeps reporting while it runs #>
    param($A)
    $cmd = [string]$A['command']
    if (-not $cmd.Trim() -or $cmd.Length -gt 8000) { return @{ ok = $false; output = 'the command must be 1-8000 characters' } }
    $why = Test-HcRemoteCommand $cmd
    if ($why) { return @{ ok = $false; output = $why } }
    $t = 60; try { $t = [int]$A['timeout_s'] } catch { }
    if ($t -lt 1) { $t = 60 }; if ($t -gt $script:HcRemoteRunMaxS) { $t = $script:HcRemoteRunMaxS }
    $dir = Join-Path $script:HcPaths.Home 'remote-run'
    [void][System.IO.Directory]::CreateDirectory($dir)
    $id = [guid]::NewGuid().ToString('N')
    $outF = Join-Path $dir ($id + '.out.txt'); $errF = Join-Path $dir ($id + '.err.txt')
    $psF = Join-Path $dir ($id + '.ps1')
    # the command goes into a script file (UTF-8 with BOM, so PowerShell 5.1 reads any characters), run with -File
    $body = '$ProgressPreference=''SilentlyContinue''; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); $OutputEncoding=[Console]::OutputEncoding' + "`r`n" + $cmd + "`r`n"
    [System.IO.File]::WriteAllText($psF, $body, (New-Object System.Text.UTF8Encoding($true)))
    $wd = [string]$env:USERPROFILE; if (-not $wd -or -not [System.IO.Directory]::Exists($wd)) { $wd = $dir }
    $p = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -ArgumentList @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $psF + '"')) `
        -RedirectStandardOutput $outF -RedirectStandardError $errF -WorkingDirectory $wd -WindowStyle Hidden -PassThru
    try { $null = $p.Handle } catch { }   # opens the handle now, or ExitCode is empty once the process has ended
    $job = @{ result = $null; actions = @(); proc = $p; started = (Get-HcMonoSeconds); timeout = $t; out = $outF; err = $errF; ps = $psF; cmd = (Limit-HcText $cmd 200) }
    $script:Hc.run_jobs.Add($job)
    while ($script:Hc.run_jobs.Count -gt 20) { $script:Hc.run_jobs.RemoveAt(0) }
    return @{ ok = $true; output = ''; job = $job }
}

function Read-HcRunFile {
    param([string]$Path, [int]$Max)
    try {
        if (-not [System.IO.File]::Exists($Path)) { return '' }
        $t = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
        if ($t.Length -gt $Max) { $t = $t.Substring(0, $Max) + "`n[cut]" }
        return $t
    } catch { return '' }
}

function Stop-HcRunTree {
    <# ends a timed-out remote "run": its child processes first (found by parent id), then the process itself #>
    param([int]$ProcessId, [int]$Depth = 0)
    if ($ProcessId -le 0 -or $Depth -gt 8) { return }
    try {
        foreach ($c in @(Get-CimInstance Win32_Process -Filter ('ParentProcessId={0}' -f $ProcessId) -ErrorAction Stop)) {
            Stop-HcRunTree ([int]$c.ProcessId) ($Depth + 1)
        }
    } catch { }
    try { $null = Get-CimInstance Win32_Process -Filter ('ProcessId={0}' -f $ProcessId) -ErrorAction Stop | Invoke-CimMethod -MethodName Terminate -ErrorAction Stop } catch { }
}

function Step-HcRunJobs {
    <# finishes remote "run" jobs: exited or out of time (the whole process tree is stopped) -> post the answer #>
    if (-not $script:Hc -or -not $script:Hc.run_jobs) { return }
    foreach ($j in @($script:Hc.run_jobs.ToArray())) {
        if ($j.result) { continue }
        $p = $j.proc
        $timedOut = $false
        if (-not $p.HasExited) {
            if (((Get-HcMonoSeconds) - [double]$j.started) -lt [double]$j.timeout) { continue }
            $timedOut = $true
            Stop-HcRunTree ([int]$p.Id)
            try { [void]$p.WaitForExit(5000) } catch { }
        }
        $code = $null; try { $code = $p.ExitCode } catch { }
        $half = [int]($script:HcRemoteRunOutMax / 2)
        $o = Read-HcRunFile $j.out $half; $e = Read-HcRunFile $j.err $half
        foreach ($f in @($j.out, $j.err, $j.ps)) { try { if ([System.IO.File]::Exists($f)) { [System.IO.File]::Delete($f) } } catch { } }
        $head = $(if ($timedOut) { 'stopped after {0} s (timeout)' -f $j.timeout } else { 'exit code {0}' -f $code })
        $text = $head + "`n--- output ---`n" + $o.TrimEnd() + $(if ($e.Trim()) { "`n--- errors ---`n" + $e.TrimEnd() } else { '' })
        $ok = (-not $timedOut -and $code -eq 0)
        $j.result = @{ ok = $ok; output = $text }
        Write-HcLog ('Remote access: run finished ({0}): {1}' -f $head, $j.cmd)
        foreach ($aid in @($j.actions)) {
            $script:Hc.action_cache[$aid] = $j.result
            while ($script:Hc.action_cache.Count -gt 50) { $script:Hc.action_cache.RemoveAt(0) }
            $post = Send-HcActionResult -Cfg $script:Hc.cfg -Id $aid -Ok $ok -Output $text
            Write-HcLog ("Action {0} 'run': ok={1}, result posted (HTTP {2})" -f $aid, $ok, $post.status)
        }
    }
    while ($script:Hc.run_jobs.Count -gt 0 -and $script:Hc.run_jobs[0].result) { $script:Hc.run_jobs.RemoveAt(0) }
}

function Invoke-HcActions {
    param($Actions)
    $done = New-Object System.Collections.Generic.List[object]
    foreach ($a in @($Actions)) {
        if (-not ($a -is [System.Collections.IDictionary])) { continue }
        $id = [string]$a['id']
        if (-not $id -or $id.Length -gt 200) { continue }
        $name = Limit-HcText ([string]$a['action']) 60
        if ($script:Hc.action_cache.Contains($id)) {
            $r = $script:Hc.action_cache[$id]
        } else {
            Write-HcLog ("Action {0} '{1}' requested by the hub" -f $id, $name)
            $r = Invoke-HcAction -Action $a
            if ($r.job -and -not $r.job.result) {
                # v2 "keep" with keep:false (free up space): the answer goes to the hub when the job has finished
                if ($r.job.actions -notcontains $id) { $r.job.actions += $id }
                Write-HcLog ("Action {0} '{1}': started; the result follows when it is done" -f $id, $name)
                $done.Add([ordered]@{ id = $id; action = $name; ok = $true; posted = 0; deferred = $true })
                continue
            }
            $script:Hc.action_cache[$id] = $r
            while ($script:Hc.action_cache.Count -gt 50) { $script:Hc.action_cache.RemoveAt(0) }
        }
        $post = Send-HcActionResult -Cfg $script:Hc.cfg -Id $id -Ok ([bool]$r.ok) -Output ([string]$r.output)
        Write-HcLog ("Action {0} '{1}': ok={2}, result posted (HTTP {3})" -f $id, $name, [bool]$r.ok, $post.status)
        $done.Add([ordered]@{ id = $id; action = $name; ok = [bool]$r.ok; posted = [int]$post.status })
    }
    return , ($done.ToArray())
}

# ------------------------------------------------------------------------------------------------ self-update

function Get-HcScriptVersion {
    param([string]$Text)
    $m = [regex]::Match($Text, "(?m)^\s*\`$script:AgentVersion\s*=\s*'([^']+)'")
    if ($m.Success) { return $m.Groups[1].Value }
    return ''
}

function Test-HcAgentScript {
    <# sha256 must match, the text must parse with zero errors and carry the offered version. #>
    param([byte[]]$Bytes, [string]$ExpectedSha256, [string]$ExpectedVersion)
    if ($null -eq $Bytes -or $Bytes.Length -lt 1024) { return @{ ok = $false; reason = 'file is empty or too small' } }
    if ($ExpectedSha256 -notmatch '^[0-9a-fA-F]{64}$') { return @{ ok = $false; reason = 'no valid sha256 offered' } }
    $sha = Get-HcSha256Hex $Bytes
    if ($sha -ne $ExpectedSha256.ToUpperInvariant()) { return @{ ok = $false; reason = ('sha256 mismatch (got {0})' -f $sha) } }
    $offset = 0
    $hasBom = ($Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF)
    if ($hasBom) { $offset = 3 }
    if (-not $hasBom) {
        foreach ($b in $Bytes) { if ($b -gt 127) { return @{ ok = $false; reason = 'non-ASCII file without a UTF-8 BOM (PowerShell 5.1 would misread it)' } } }
    }
    $text = (New-Object System.Text.UTF8Encoding($false)).GetString($Bytes, $offset, $Bytes.Length - $offset)
    $tokens = $null; $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$errors)
    if ($errors -and $errors.Count -gt 0) {
        $e = $errors[0]
        return @{ ok = $false; reason = ('does not parse: {0} (line {1})' -f $e.Message, $e.Extent.StartLineNumber) }
    }
    $v = Get-HcScriptVersion $text
    if (-not $v) { return @{ ok = $false; reason = 'no version line found' } }
    if ($ExpectedVersion -and $v -ne $ExpectedVersion) { return @{ ok = $false; reason = ('file says version {0}, the hub offered {1}' -f $v, $ExpectedVersion) } }
    return @{ ok = $true; reason = ''; version = $v }
}

function Invoke-HcSelfUpdate {
    param($Cfg, $Info, $Mem, [int64]$Now)
    $res = [ordered]@{ result = 'none'; reason = ''; version = '' }
    if (-not ($Info -is [System.Collections.IDictionary])) { return $res }
    $remote = [string]$Info['version']
    $sha = [string]$Info['sha256']
    $res.version = $remote
    if (-not (Test-HcVersionNewer $remote $script:AgentVersion)) { return $res }
    if ($Mem.update_failed_version -eq $remote -and ($Now - $Mem.update_failed_at) -lt 1800 -and $Now -ge $Mem.update_failed_at) {
        $res.result = 'skipped'; $res.reason = 'this version was refused less than 30 minutes ago'; return $res
    }
    Write-HcLog ('Hub offers agent {0} (this is {1}); downloading' -f $remote, $script:AgentVersion)
    # only from the hub's Tailscale address, checked again right now (Resolve-HcHubTarget)
    $tgt = Resolve-HcHubTarget $Cfg -Fresh
    if (-not $tgt.ok) {
        $res.result = 'skipped'; $res.reason = $tgt.error
        Write-HcLog ('Agent update {0} skipped: {1}' -f $remote, $tgt.error) 'WARN'
        return $res
    }
    $dl = Invoke-HcHubHttp -Cfg $Cfg -Path 'agent/agent.ps1' -TimeoutMs 30000 -MaxBytes 4194304
    $check = $null
    if ($dl.status -ne 200) {
        $check = @{ ok = $false; reason = ('download failed: ' + $(if ($dl.error) { $dl.error } else { 'HTTP ' + $dl.status })) }
    } else {
        $check = Test-HcAgentScript -Bytes $dl.bytes -ExpectedSha256 $sha -ExpectedVersion $remote
    }
    if (-not $check.ok) {
        $Mem.update_failed_version = $remote; $Mem.update_failed_at = $Now
        $res.result = 'refused'; $res.reason = $check.reason
        Write-HcLog ('Agent update {0} refused: {1}' -f $remote, $check.reason) 'WARN'
        return $res
    }
    $lay = $null
    if (-not (Test-HcScriptKeepsLists $dl.bytes)) {
        # review 2026-12-10: the offered agent has no keep lists (a rollback to the 1.0.x code): put the v1 folder
        # layout back first, so nothing new on this PC stops uploading under the older agent
        Write-HcLog ('Agent {0} has no keep lists: putting back the v1 folder layout (everything syncs) before it takes over' -f $remote) 'WARN'
        $lay = Restore-HcV1Layout -Cfg $Cfg
        if (-not $lay.ok) {
            $Mem.update_failed_version = $remote; $Mem.update_failed_at = $Now
            $res.result = 'refused'; $res.reason = 'could not put back the v1 folder layout: ' + $lay.error
            Write-HcLog ('Agent update {0} refused: {1}' -f $remote, $res.reason) 'WARN'
            return $res
        }
    }
    $target = $script:HcPaths.AgentPs1
    $prev = $target + '.prev'
    $tmp = $target + '.new'
    try {
        [System.IO.File]::WriteAllBytes($tmp, $dl.bytes)
        if ([System.IO.File]::Exists($target)) {
            [System.IO.File]::Copy($target, $prev, $true)
            try { [System.IO.File]::Replace($tmp, $target, $null) }
            catch { [System.IO.File]::Copy($tmp, $target, $true); [System.IO.File]::Delete($tmp) }
        } else {
            [System.IO.File]::Move($tmp, $target)
        }
    } catch {
        $res.result = 'refused'; $res.reason = 'could not write agent.ps1: ' + (Get-HcShortError $_)
        Write-HcLog ('Agent update failed: ' + $res.reason) 'ERROR'
        if ($lay) { Undo-HcV1Layout $lay.undo }    # this agent stays: its keep layout comes back
        return $res
    }
    $Mem.update_failed_version = ''; $Mem.update_failed_at = [int64]0
    $res.result = 'updated'
    Write-HcLog ('Agent updated to {0} (previous copy kept as agent.ps1.prev)' -f $remote)
    return $res
}

function Start-HcAgentCopy {
    <# Starts the (updated) agent again: through agent.vbs for the normal install, directly otherwise. #>
    param([switch]$NoTrayFlag, [switch]$NoStartFlag)
    $isDefault = Test-HcSamePath $script:HcPaths.Home (Get-HcDefaultHome)
    try {
        if ($isDefault -and [System.IO.File]::Exists($script:HcPaths.AgentVbs) -and -not $NoTrayFlag -and -not $NoStartFlag) {
            Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\wscript.exe') -ArgumentList ('"{0}"' -f $script:HcPaths.AgentVbs) -ErrorAction Stop
        } else {
            $a = '-NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" -ClientHome "{1}"' -f $script:HcPaths.AgentPs1, $script:HcPaths.Home
            if ($NoTrayFlag) { $a += ' -NoTray' }
            if ($NoStartFlag) { $a += ' -NoSyncthingStart' }
            Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -ArgumentList $a -WindowStyle Hidden -ErrorAction Stop
        }
        Write-HcLog 'Started the updated agent'
    } catch { Write-HcLog ('Could not start the updated agent: ' + (Get-HcShortError $_)) 'ERROR' }
}

# ================================================================================================ v2: the cloud drive
# ------------------------------------------------------------------------------------------------ v2: small helpers

function Get-HcUnixReal {
    <# the real clock (unix seconds, 3 decimals) for the desktop-app bridge; never the injected test clock #>
    return ([Math]::Round([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0, 3))
}

function Get-HcUtf8Bytes {
    param([string]$Text)
    return , ((New-Object System.Text.UTF8Encoding($false)).GetBytes([string]$Text))
}

function Get-HcLfText {
    <# UTF-8 bytes -> text without a BOM and with LF line ends #>
    param([byte[]]$Bytes)
    if ($null -eq $Bytes -or $Bytes.Length -eq 0) { return '' }
    $t = (New-Object System.Text.UTF8Encoding($false)).GetString($Bytes)
    if ($t.Length -gt 0 -and $t[0] -eq [char]0xFEFF) { $t = $t.Substring(1) }
    return ($t -replace "`r`n", "`n")
}

function Write-HcBytesAtomic {
    <#
        Writes a file through a temp file and File.Replace: a reader never sees half a file and a HIDDEN target stays
        hidden (Syncthing marks .stignore hidden, and Windows refuses a plain truncating write of a hidden file). When
        Replace is refused, the attributes are cleared for a copy and put back. The temp name ends in ".tmp", which
        every Home Cloud ignore template ignores, so Syncthing never picks it up.
    #>
    param([string]$Path, [byte[]]$Bytes)
    $dir = [System.IO.Path]::GetDirectoryName($Path)
    if ($dir -and -not [System.IO.Directory]::Exists($dir)) { [void][System.IO.Directory]::CreateDirectory($dir) }
    $tmp = $Path + '.hc.tmp'
    [System.IO.File]::WriteAllBytes($tmp, $Bytes)
    if (-not [System.IO.File]::Exists($Path)) { [System.IO.File]::Move($tmp, $Path); return }
    try { [System.IO.File]::Replace($tmp, $Path, $null); return } catch { }
    $attr = [System.IO.File]::GetAttributes($Path)
    try {
        [System.IO.File]::SetAttributes($Path, [System.IO.FileAttributes]::Normal)
        [System.IO.File]::Copy($tmp, $Path, $true)
    } finally {
        try { [System.IO.File]::SetAttributes($Path, $attr) } catch { }
        try { [System.IO.File]::Delete($tmp) } catch { }
    }
}

function Write-HcJsonFile {
    param([string]$Path, $Object, [int]$Depth = 12)
    Write-HcBytesAtomic -Path $Path -Bytes (Get-HcUtf8Bytes (ConvertTo-Json -InputObject $Object -Depth $Depth -Compress))
}

function Read-HcJsonFile {
    <# the parsed JSON object (ordered hashtable), or $null when the file is missing or unreadable #>
    param([string]$Path)
    if (-not [System.IO.File]::Exists($Path)) { return $null }
    try {
        $o = ConvertFrom-HcJsonText ([System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8))
        if ($o -is [System.Collections.IDictionary]) { return $o }
    } catch { }
    return $null
}

function Invoke-HcSafely {
    <# runs one v2 step and returns its output; an error is logged (at most every 5 minutes per step and message) and
       never stops the loop ($null is returned then) #>
    param([string]$What, [scriptblock]$Block)
    try { return (& $Block) }
    catch { Write-HcLogLimited ('v2:' + $What + ':' + (Get-HcShortError $_)) ('{0} failed: {1}' -f $What, (Get-HcShortError $_)) 'ERROR' }
    return $null
}

function Get-HcSafeRel {
    <#
        A cloud path ("Photos/2024/a b.jpg", "\" or "/" separated) checked and normalised to forward slashes, or $null
        when it is not safe: "." or "..", a colon or drive, a leading slash, reserved names (CON, NUL, COM1...), a name
        ending in a dot or space, characters Windows does not allow, or a Syncthing marker at the top. -AllowEmpty:
        "" (the folder itself) is fine.
    #>
    param([string]$Rel, [switch]$AllowEmpty)
    $r = ([string]$Rel).Replace('\', '/')
    if ($r.IndexOf([char]0) -ge 0 -or $r.IndexOf(':') -ge 0 -or $r.StartsWith('/')) { return $null }
    $parts = @($r.Split([char[]]@('/'), [System.StringSplitOptions]::RemoveEmptyEntries))
    if ($parts.Count -eq 0) { if ($AllowEmpty) { return '' } else { return $null } }
    $bad = [System.IO.Path]::GetInvalidFileNameChars()
    foreach ($s in $parts) {
        if ($s -eq '.' -or $s -eq '..' -or $s.EndsWith('.') -or $s.EndsWith(' ') -or $s.Length -gt 255) { return $null }
        if ($s -match '^(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$') { return $null }
        if ($s.IndexOfAny($bad) -ge 0) { return $null }
    }
    if ($script:HcMarkerNames -contains $parts[0].ToLowerInvariant()) { return $null }
    return ($parts -join '/')
}

function Join-HcRel {
    param([string]$Root, [string]$Rel)
    if (-not $Rel) { return $Root }
    return (Join-Path $Root ($Rel.Replace('/', '\')))
}

function Test-HcPathExists {
    param([string]$Path)
    return ([System.IO.File]::Exists($Path) -or [System.IO.Directory]::Exists($Path))
}

function Get-HcFileStamp {
    <# "<size>:<last write ticks UTC>" of a file, '' when it is missing #>
    param([string]$Path)
    $fi = New-Object System.IO.FileInfo($Path)
    if (-not $fi.Exists) { return '' }
    return ('{0}:{1}' -f $fi.Length, $fi.LastWriteTimeUtc.Ticks)
}

function Get-HcFileSha256 {
    param([string]$Path)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $fs = New-Object System.IO.FileStream($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]'ReadWrite, Delete')
    try { return ([System.BitConverter]::ToString($sha.ComputeHash($fs)) -replace '-', '') }
    finally { $fs.Dispose(); $sha.Dispose() }
}

function Add-HcNote {
    <# a notification for the desktop app (status.json "notifications"; the app pops each id up once) #>
    param([string]$Id, [string]$Title, [string]$Text, [string]$Url = '#files')
    $cl = $script:Hc.cloud
    $cl.notes.Add(@{ id = $Id; title = (Limit-HcText $Title 63); text = (Limit-HcText $Text 255); url = $Url; at = (Get-HcUnixReal) })
    while ($cl.notes.Count -gt 20) { $cl.notes.RemoveAt(0) }
    Write-HcLog ('Note {0}: {1} - {2}' -f $Id, $Title, $Text)
}

function Get-HcCloudStore {
    <# state\cloud.json: what the cloud drive remembers between runs (Obsidian vaults the owner unticked, the pinned
       Home Cloud folder) #>
    $cl = $script:Hc.cloud
    if ($cl.store) { return $cl.store }
    $s = [ordered]@{ schema = 1; obsidian_skip = [ordered]@{ apps = @(); files = @() }; pinned_home = '' }
    $j = Read-HcJsonFile $script:HcPaths.CloudJson
    if ($j) {
        if ($j['obsidian_skip'] -is [System.Collections.IDictionary]) {
            foreach ($k in @('apps', 'files')) { $s.obsidian_skip[$k] = @(@($j['obsidian_skip'][$k]) | Where-Object { $_ -is [string] -and $_ }) }
        }
        $s.pinned_home = [string]$j['pinned_home']
    }
    $cl.store = $s
    return $s
}

function Save-HcCloudStore {
    $s = $script:Hc.cloud.store
    if (-not $s) { return }
    try { Write-HcJsonFile -Path $script:HcPaths.CloudJson -Object $s } catch { Write-HcLogLimited 'cloud-store' ('Could not write cloud.json: ' + (Get-HcShortError $_)) }
}

function Test-HcShortcutsAllowed {
    <# client.json "shortcuts": false (join -NoShortcuts) -> the agent never makes Desktop / Start-menu shortcuts #>
    $j = Read-HcJsonFile $script:HcPaths.ClientJson
    if ($j -and $j.Contains('shortcuts') -and $j['shortcuts'] -eq $false) { return $false }
    return $true
}

function Get-HcDesktopDir {
    if ($env:HUB_STAGING -eq '1') {
        if ($env:HOMECLOUD_TEST_DESKTOP) { return $env:HOMECLOUD_TEST_DESKTOP }
        return (Join-Path $env:USERPROFILE 'Desktop')
    }
    $d = [Environment]::GetFolderPath('Desktop')
    if (-not $d) { $d = Join-Path $env:USERPROFILE 'Desktop' }
    return $d
}

function Get-HcProgramsDir {
    <# the Start menu's Programs folder of this user #>
    if ($env:HUB_STAGING -eq '1') {
        if ($env:HOMECLOUD_TEST_STARTMENU) { return $env:HOMECLOUD_TEST_STARTMENU }
        return (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs')
    }
    $d = [Environment]::GetFolderPath('Programs')
    if (-not $d) { $d = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs' }
    return $d
}

function Set-HcShortcut {
    <# creates or corrects a .lnk (WScript.Shell). Returns $true when it was written. #>
    param([string]$Path, [string]$Target, [string]$Arguments = '', [string]$WorkDir = '', [string]$Description = '', [string]$Icon = '')
    $dir = [System.IO.Path]::GetDirectoryName($Path)
    if (-not [System.IO.Directory]::Exists($dir)) { [void][System.IO.Directory]::CreateDirectory($dir) }
    $sh = New-Object -ComObject WScript.Shell
    try {
        $l = $sh.CreateShortcut($Path)
        if ([System.IO.File]::Exists($Path) -and (Test-HcSamePath ([string]$l.TargetPath) $Target) -and [string]$l.Arguments -eq $Arguments) { return $false }
        $l.TargetPath = $Target
        $l.Arguments = $Arguments
        if ($WorkDir) { $l.WorkingDirectory = $WorkDir }
        if ($Description) { $l.Description = $Description }
        if ($Icon) { $l.IconLocation = $Icon }
        $l.Save()
        return $true
    } finally { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh) }
}

function Start-HcLocal {
    <#
        Opens a file / folder / obsidian:// link for the owner (default program, Explorer). Staging: nothing is started;
        the request is written to HOMECLOUD_TEST_OPEN_LOG instead ("<verb>|<target>" lines).
    #>
    param([string]$Verb, [string]$Target)
    if ($env:HUB_STAGING -eq '1') {
        if ($env:HOMECLOUD_TEST_OPEN_LOG) { [System.IO.File]::AppendAllText($env:HOMECLOUD_TEST_OPEN_LOG, ($Verb + '|' + $Target + "`r`n"), (New-Object System.Text.UTF8Encoding($false))) }
        return
    }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    switch ($Verb) {
        'reveal' { $psi.FileName = Join-Path $env:SystemRoot 'explorer.exe'; $psi.Arguments = '/select,"' + $Target + '"'; $psi.UseShellExecute = $true }
        'folder' { $psi.FileName = Join-Path $env:SystemRoot 'explorer.exe'; $psi.Arguments = '"' + $Target + '"'; $psi.UseShellExecute = $true }
        default { $psi.FileName = $Target; $psi.UseShellExecute = $true }
    }
    [void][System.Diagnostics.Process]::Start($psi)
}

# ------------------------------------------------------------------------------------------------ v2: keep lists (H12.2)

function Test-HcKeepName {
    <#
        a top-level name that may stand in a keep list (same rule as U12 ignore.valid_keep_name on Windows). Review
        2026-12-10: a name that starts with a space or ends with another space-like character (a no-break space) is
        valid - v1 synced it - and its keep line writes those characters as a one-character class ("[ ]"), so
        Syncthing's trimming of the line cannot change the name. A name that ends in a plain space or is only
        whitespace cannot exist on Windows (Syncthing refuses it).
    #>
    param([string]$Name)
    if (-not $Name -or $Name.Length -gt 255) { return $false }
    if ($Name -eq '.' -or $Name -eq '..' -or [int]$Name[$Name.Length - 1] -eq 32 -or $Name.Trim().Length -eq 0) { return $false }
    foreach ($ch in $Name.ToCharArray()) { if ([int]$ch -lt 32 -or '/\<>:"|?*'.IndexOf($ch) -ge 0) { return $false } }
    if ($script:HcMarkerNames -contains $Name.ToLowerInvariant()) { return $false }
    return $true
}

function ConvertTo-HcKeepPattern {
    <#
        a name as a literal Syncthing pattern: "Photos [2024]" -> "Photos |[2024|]" (escape character "|" on Windows).
        Whitespace at the start or the end becomes a one-character class (" x" -> "[ ]x"), because Syncthing trims
        every ignore line (U12 ignore.escape_name does the same).
    #>
    param([string]$Name)
    $sb = New-Object System.Text.StringBuilder
    $n = $Name.Length
    $lead = 0
    while ($lead -lt $n -and [char]::IsWhiteSpace($Name[$lead])) { $lead++ }
    $tail = $n
    while ($tail -gt $lead -and [char]::IsWhiteSpace($Name[$tail - 1])) { $tail-- }
    for ($i = 0; $i -lt $n; $i++) {
        $ch = $Name[$i]
        if ($i -lt $lead -or $i -ge $tail) { [void]$sb.Append('[').Append($ch).Append(']'); continue }
        if ($script:HcKeepSpecial.IndexOf($ch) -ge 0) { [void]$sb.Append($script:HcKeepEscape) }
        [void]$sb.Append($ch)
    }
    return $sb.ToString()
}

function ConvertFrom-HcKeepPattern {
    param([string]$Text)
    $sb = New-Object System.Text.StringBuilder
    $i = 0
    while ($i -lt $Text.Length) {
        if ($Text[$i] -eq $script:HcKeepEscape[0] -and ($i + 1) -lt $Text.Length) { [void]$sb.Append($Text[$i + 1]); $i += 2; continue }
        if ($Text[$i] -eq '[' -and ($i + 2) -lt $Text.Length -and $Text[$i + 2] -eq ']' -and [char]::IsWhiteSpace($Text[$i + 1])) {
            [void]$sb.Append($Text[$i + 1]); $i += 3; continue
        }
        [void]$sb.Append($Text[$i]); $i++
    }
    return $sb.ToString()
}

function Read-HcKeepFile {
    <# <folder>\.stkeep -> @{ exists; names (in file order, de-duplicated without regard to case); other (other lines) } #>
    param([string]$Folder)
    $res = @{ exists = $false; error = ''; names = (New-Object System.Collections.Generic.List[string]); other = (New-Object System.Collections.Generic.List[string]) }
    $p = Join-Path $Folder '.stkeep'
    if (-not [System.IO.File]::Exists($p)) { return $res }
    $res.exists = $true
    $text = ''
    try { $text = Get-HcLfText ([System.IO.File]::ReadAllBytes($p)) } catch { $res.error = Get-HcShortError $_; return $res }
    $seen = @{}
    foreach ($raw in ($text -split "`n")) {
        $line = $raw.Trim()
        if ($line.StartsWith('!/') -and $line.Length -gt 2) {
            $n = ConvertFrom-HcKeepPattern $line.Substring(2)
            if (Test-HcKeepName $n) {
                if (-not $seen.ContainsKey($n)) { $seen[$n] = $true; $res.names.Add($n) }
                continue
            }
        }
        if ($line) { $res.other.Add($line) }
    }
    return $res
}

function Get-HcKeepText {
    <# the text of a .stkeep file (UTF-8, LF): the header, the other lines kept, then one "!/<name>" line per name
       (byte-for-byte what U12's ignore.render_keep writes) #>
    param($Names, $Other = @())
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($h in $script:HcKeepHeader) { $lines.Add($h) }
    foreach ($o in @($Other)) {
        if (-not $o -or $o.StartsWith('// Home Cloud keep list') -or $o.StartsWith('// folder. Written by the Home Cloud agent')) { continue }
        $lines.Add([string]$o)
    }
    $seen = @{}
    foreach ($n in @($Names)) {
        if (-not (Test-HcKeepName $n) -or $seen.ContainsKey($n)) { continue }
        $seen[$n] = $true
        $lines.Add('!/' + (ConvertTo-HcKeepPattern $n))
    }
    return (($lines.ToArray() -join "`n") + "`n")
}

function Write-HcKeepFile {
    <# rewrites <folder>\.stkeep with these names (other lines kept). Returns $true when the bytes changed. #>
    param([string]$Folder, $Names, $Other = @())
    $p = Join-Path $Folder '.stkeep'
    $want = Get-HcUtf8Bytes (Get-HcKeepText -Names $Names -Other $Other)
    if ([System.IO.File]::Exists($p)) {
        $cur = [System.IO.File]::ReadAllBytes($p)
        if ($cur.Length -eq $want.Length -and [Convert]::ToBase64String($cur) -eq [Convert]::ToBase64String($want)) { return $false }
    }
    Write-HcBytesAtomic -Path $p -Bytes $want
    return $true
}

function Test-HcKeptName {
    param([string]$Folder, [string]$Name)
    $k = Read-HcKeepFile $Folder
    foreach ($n in $k.names) { if ([string]::Equals($n, $Name, [StringComparison]::OrdinalIgnoreCase)) { return $true } }
    return $false
}

# ------------------------------------------------------------------------------------------------ v2: which top-level names the rules ignore

function ConvertTo-HcTopRegex {
    <#
        One Syncthing ignore line -> a regex for the TOP-LEVEL names it ignores, or '' when it cannot ignore one ("!"
        and "#" lines, comments, patterns for deeper paths). Escape character "|"; Windows matching ignores case.
    #>
    param([string]$Line)
    $p = ([string]$Line).Trim()
    if (-not $p -or $p.StartsWith('//') -or $p.StartsWith('#') -or $p.StartsWith('!')) { return '' }
    while ($p.StartsWith('(?d)') -or $p.StartsWith('(?i)')) { $p = $p.Substring(4) }
    if ($p.StartsWith('/')) { $p = $p.Substring(1) }
    elseif ($p.StartsWith('**/')) { $p = $p.Substring(3) }
    if (-not $p -or $p.Contains('/')) { return '' }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('^')
    $i = 0
    while ($i -lt $p.Length) {
        $ch = [string]$p[$i]
        if ($ch -eq $script:HcKeepEscape -and ($i + 1) -lt $p.Length) { [void]$sb.Append([regex]::Escape([string]$p[$i + 1])); $i += 2; continue }
        if ($ch -eq '*') {
            if (($i + 1) -lt $p.Length -and [string]$p[$i + 1] -eq '*') { [void]$sb.Append('.*'); $i += 2; continue }
            [void]$sb.Append('[^/]*'); $i++; continue
        }
        if ($ch -eq '?') { [void]$sb.Append('[^/]'); $i++; continue }
        if ($ch -eq '[') {
            $j = $p.IndexOf(']', $i + 1)
            if ($j -gt ($i + 1)) {
                $cls = $p.Substring($i + 1, $j - $i - 1)
                $neg = $false
                if ($cls.StartsWith('!') -or $cls.StartsWith('^')) { $neg = $true; $cls = $cls.Substring(1) }
                [void]$sb.Append('[')
                if ($neg) { [void]$sb.Append('^') }
                [void]$sb.Append($cls.Replace('\', '\\').Replace('[', '\[')).Append(']')
                $i = $j + 1
                continue
            }
        }
        [void]$sb.Append([regex]::Escape($ch))
        $i++
    }
    [void]$sb.Append('$')
    return $sb.ToString()
}

function New-HcTopMatcher {
    <# compiled regexes for the top-level names these ignore lines ignore (only ignoring lines count) #>
    param([string[]]$Lines)
    $list = New-Object System.Collections.Generic.List[object]
    foreach ($l in @($Lines)) {
        $rx = ConvertTo-HcTopRegex $l
        if (-not $rx) { continue }
        try { $list.Add((New-Object System.Text.RegularExpressions.Regex($rx, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase))) } catch { }
    }
    return , ($list.ToArray())
}

function Test-HcTopIgnored {
    param($Matcher, [string]$Name)
    foreach ($rx in @($Matcher)) { if ($null -ne $rx -and $rx.IsMatch($Name)) { return $true } }
    return $false
}

function Get-HcKeepCandidates {
    <#
        The top-level entries of a PC folder that belong in its keep list (migration, auto-keep): every entry except
        the markers, Syncthing / Home Cloud temp files, names the rules ignore anyway and the names in -Skip. Sorted as
        U12's ignore.keep_candidates sorts (by the lower-case name).
    #>
    param([string]$Folder, $Matcher, [hashtable]$Skip = $null)
    $names = New-Object System.Collections.Generic.List[string]
    $all = @()
    try { $all = [System.IO.Directory]::GetFileSystemEntries($Folder) } catch { return , ([string[]]@()) }
    foreach ($full in $all) {
        $n = [System.IO.Path]::GetFileName($full)
        if (-not (Test-HcKeepName $n)) { continue }
        $low = $n.ToLowerInvariant()
        if (($low.StartsWith('~syncthing~') -or $low.StartsWith('.syncthing.')) -and $low.EndsWith('.tmp')) { continue }
        if ($low.EndsWith('.hc.tmp') -or $low.EndsWith('.hc.part') -or $low.StartsWith('.stignore.before-hub')) { continue }
        if (Test-HcTopIgnored $Matcher $n) { continue }
        if ($Skip -and $Skip.ContainsKey($n)) { continue }
        $names.Add($n)
    }
    $arr = $names.ToArray()
    if ($arr.Length -gt 1) {
        $keys = [string[]]@($arr | ForEach-Object { $_.ToLowerInvariant() })
        [System.Array]::Sort($keys, $arr, [System.StringComparer]::Ordinal)
    }
    return , ([string[]]$arr)
}

# ------------------------------------------------------------------------------------------------ v2: the PC .stignore layout

function Get-HcKeepSectionText {
    <# the keep section of the PC .stignore, exactly as U12's templates write it (used when the hub has no pc.txt) #>
    param([string]$Kind)
    $always = '// Always kept on every PC:'
    $alwaysLines = @('!/.stglobalignore', '!/SERVER-APPS.md', '!/CLAUDE.md')
    if ($Kind -eq 'files') {
        $always = '// Always kept on every PC (.server carries the trading engine claim between a PC and the server: never cloud-only):'
        $alwaysLines = @('!/.stglobalignore', '!/.server')
    }
    $l = @('// ==== Home Cloud keep section (PCs only: the server''s copy of this file ends above this line) ====', $always) + $alwaysLines + @(
        '// Kept on this PC: one "!/<name>" line per top-level entry, written by the Home Cloud agent (.stkeep is never synced)',
        '#include .stkeep',
        '// Everything else at the top level stays in the cloud only on this PC (not downloaded, never deleted on the server)',
        '/*')
    return (($l -join "`n") + "`n")
}

function Get-HcServerPart {
    <# the part of a .stignore text above the keep section (the whole text when it has none) #>
    param([string]$Text)
    if ($Text.StartsWith($script:HcKeepMarker)) { return '' }
    $i = $Text.IndexOf("`n" + $script:HcKeepMarker)
    if ($i -ge 0) { return $Text.Substring(0, $i + 1) }
    return $Text
}

function Test-HcPcTemplate {
    <# '' when the text is a usable PC template; else the reason #>
    param([string]$Text)
    if (-not $Text -or $Text.Length -gt 65536) { return 'empty or too large' }
    $lines = @($Text -split "`n" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($lines -notcontains '#include .stglobalignore') { return 'no "#include .stglobalignore" line' }
    if ($lines -notcontains '#include .stkeep') { return 'no "#include .stkeep" line' }
    if ($lines[-1] -ne '/*') { return 'the last rule is not "/*"' }
    if ($Text.IndexOf($script:HcKeepMarker) -lt 0) { return 'no keep section marker' }
    return ''
}

function Get-HcPcTemplate {
    <#
        The PC .stignore template (LF text) for apps|files: the hub's ignore/<kind>/pc.txt (U12); from a hub that has no
        pc.txt, its local.txt + the built-in keep section; offline, the copy cached in state\templates\<kind>-pc.txt.
        Asked from the hub at most once an hour (after a failure: a minute). Returns @{ ok; text; source; error }.
    #>
    param($Cfg, [string]$Kind, [switch]$Force)
    $cl = $script:Hc.cloud
    $cache = Join-Path $script:HcPaths.Templates ('{0}-pc.txt' -f $Kind)
    $now = Get-HcMonoSeconds
    $mem = $cl.templates[$Kind]
    if ($mem -and -not $Force -and $now -ge [double]$mem.at -and ($now - [double]$mem.at) -lt [double]$mem.ttl) { return $mem }
    $res = @{ ok = $false; text = ''; source = ''; error = ''; at = $now; ttl = 60 }
    $text = ''
    $r = Invoke-HcHubHttp -Cfg $Cfg -Path ('ignore/{0}/pc.txt' -f $Kind) -TimeoutMs 10000 -MaxBytes 65536
    if ($r.status -eq 200) { $text = Get-HcLfText $r.bytes; $res.source = 'hub' }
    elseif ($r.status -ge 400 -and $r.status -lt 500) {
        $r2 = Invoke-HcHubHttp -Cfg $Cfg -Path ('ignore/{0}/local.txt' -f $Kind) -TimeoutMs 10000 -MaxBytes 65536
        if ($r2.status -eq 200) {
            $t = Get-HcServerPart (Get-HcLfText $r2.bytes)
            if ($t -and -not $t.EndsWith("`n")) { $t += "`n" }
            if ($t) { $text = $t + (Get-HcKeepSectionText $Kind); $res.source = 'hub+builtin' }
        } else { $res.error = 'the hub has no ignore template: ' + $(if ($r2.error) { $r2.error } else { 'HTTP ' + $r2.status }) }
    } else { $res.error = 'the hub did not answer: ' + $(if ($r.error) { $r.error } else { 'HTTP ' + $r.status }) }
    if ($text) {
        $why = Test-HcPcTemplate $text
        if ($why) { $res.error = 'the hub''s ignore template is not usable (' + $why + ')'; $text = '' }
    }
    if ($text) {
        $res.ok = $true; $res.text = $text; $res.ttl = $script:HcTemplateRefreshS
        try {
            $old = ''
            if ([System.IO.File]::Exists($cache)) { $old = Get-HcLfText ([System.IO.File]::ReadAllBytes($cache)) }
            if ($old -ne $text) { Write-HcBytesAtomic -Path $cache -Bytes (Get-HcUtf8Bytes $text) }
        } catch { }
    } elseif ([System.IO.File]::Exists($cache)) {
        $t = Get-HcLfText ([System.IO.File]::ReadAllBytes($cache))
        if (-not (Test-HcPcTemplate $t)) { $res.ok = $true; $res.text = $t; $res.source = 'cache' }
    }
    $cl.templates[$Kind] = $res
    return $res
}

function Get-HcFirstLines {
    <# the folder's own rules above the template (e.g. "/Reverse Trading" when RT syncs as its own folder): the
       leading lines of the .stignore before its first comment or directive #>
    param([string]$Text)
    $out = New-Object System.Collections.Generic.List[string]
    foreach ($l in ($Text -split "`n")) {
        $t = $l.Trim()
        if (-not $t) { continue }
        if ($t.StartsWith('//') -or $t.StartsWith('#')) { break }
        $out.Add($t)
    }
    return , ([string[]]$out.ToArray())
}

function Test-HcOwnIgnore {
    <# true when a .stignore was written by Home Cloud (every version includes .stglobalignore) #>
    param([string]$Text)
    foreach ($l in ($Text -split "`n")) { if ($l.Trim() -eq '#include .stglobalignore') { return $true } }
    return $false
}

function Get-HcPcIgnoreText {
    <#
        THE layout of a PC folder's .stignore (one function, so it can follow U12's KEEP-MECHANICS): the folder's own
        first lines, then the PC template = the mandatory rules, "#include .stglobalignore", the keep section (always
        kept names, "#include .stkeep", the final "/*"). LF line ends, no BOM.
    #>
    param([string]$Template, [string[]]$FirstLines = @())
    $pre = ''
    foreach ($l in @($FirstLines)) { if ($l) { $pre += ($l + "`n") } }
    return ($pre + $Template)
}

function Get-HcFolderMatcherLines {
    <# the ignore lines that decide whether a top-level name is ignored anyway: first lines, the mandatory rules and
       the folder's shared .stglobalignore #>
    param([string]$Folder, [string]$IgnoreText)
    $lines = @(Get-HcServerPart $IgnoreText) -split "`n"
    $g = Join-Path $Folder '.stglobalignore'
    if ([System.IO.File]::Exists($g)) { try { $lines += @((Get-HcLfText ([System.IO.File]::ReadAllBytes($g))) -split "`n") } catch { } }
    return , ([string[]]$lines)
}

function Set-HcControlFilesHidden {
    <# marks Syncthing's control files in a linked folder hidden (the apps folder can be the Desktop) #>
    param([string]$Folder)
    foreach ($n in @('.stignore', '.stglobalignore', '.stkeep', 'SERVER-APPS.md')) {    # 2.0.2: SERVER-APPS.md too (Claude still reads it)
        $p = Join-Path $Folder $n
        try {
            if ([System.IO.File]::Exists($p)) {
                $a = [System.IO.File]::GetAttributes($p)
                if (($a -band [System.IO.FileAttributes]::Hidden) -eq 0) { [System.IO.File]::SetAttributes($p, ($a -bor [System.IO.FileAttributes]::Hidden)) }
            }
        } catch { }
    }
}

function Update-HcFolderLayout {
    <#
        H12.2 for one linked folder (@{kind; id; path}): migration + upkeep. .stkeep FIRST (Syncthing stops a folder whose
        #include file is missing): when missing it gets every top-level entry present now (nothing on this PC changes).
        Then .stignore = Get-HcPcIgnoreText when it differs. Only a .stignore that Home Cloud wrote is touched (a folder
        without one, or with somebody else's, is left alone). Syncthing reloads the rules and rescans after a change.
        Returns @{ state = ok|missing|no-ignore-file|foreign|error; changed; migrated (-1 = no migration); keep; error }.
    #>
    param($Cfg, $Folder, [switch]$NoHub)
    $res = @{ state = 'ok'; changed = $false; migrated = -1; error = ''; keep = $false; source = '' }
    $path = [string]$Folder.path
    if (-not [System.IO.Directory]::Exists($path)) { $res.state = 'missing'; return $res }
    $ign = Join-Path $path '.stignore'
    if (-not [System.IO.File]::Exists($ign)) { $res.state = 'no-ignore-file'; return $res }
    $cur = Get-HcLfText ([System.IO.File]::ReadAllBytes($ign))
    if (-not (Test-HcOwnIgnore $cur)) { $res.state = 'foreign'; return $res }
    $first = Get-HcFirstLines $cur
    # 2026-12-10: Syncthing stops the WHOLE folder when an #include file is missing (home-pc's Desktop lost its
    # .stglobalignore at 12:32 and nothing synced after). Put the shared file back from the hub, then hide the
    # control files so they do not look like clutter on a Desktop.
    $gpath = Join-Path $path '.stglobalignore'
    if (-not $NoHub -and -not [System.IO.File]::Exists($gpath) -and (($cur -split "`n" | ForEach-Object { $_.Trim() }) -contains '#include .stglobalignore')) {
        $gr = Invoke-HcHubHttp -Cfg $Cfg -Path ('ignore/{0}/shared.txt' -f $Folder.kind) -TimeoutMs 10000 -MaxBytes 65536
        if ($gr.status -eq 200 -and $null -ne $gr.bytes) {
            Write-HcBytesAtomic -Path $gpath -Bytes ([byte[]]$gr.bytes)
            $res.changed = $true
            Write-HcLog ('{0}: .stglobalignore was missing, so Syncthing had stopped this folder; put back from the server' -f $path) 'WARN'
        } else {
            Write-HcLogLimited ('stglobal:' + $path) ('{0}: .stglobalignore is missing and the server copy could not be fetched ({1})' -f $path, $(if ($gr.error) { $gr.error } else { 'HTTP ' + $gr.status }))
        }
    }
    Set-HcControlFilesHidden $path
    $template = ''
    $tpl = $null
    if (-not $NoHub) { $tpl = Get-HcPcTemplate -Cfg $Cfg -Kind $Folder.kind }
    if ($tpl -and $tpl.ok) { $template = $tpl.text; $res.source = $tpl.source }
    elseif ($cur.IndexOf($script:HcKeepMarker) -lt 0) {
        # no template from the hub (offline, older hub): this file's own mandatory rules + the built-in keep section
        $lines = @($cur -split "`n")
        $start = 0
        while ($start -lt $lines.Count -and -not ($lines[$start].Trim().StartsWith('//') -or $lines[$start].Trim().StartsWith('#'))) { $start++ }
        if ($start -lt $lines.Count) {
            $body = (@($lines[$start..($lines.Count - 1)]) -join "`n").TrimEnd([char[]]@("`n")) + "`n"
            $template = $body + (Get-HcKeepSectionText $Folder.kind)
            $res.source = 'builtin'
        }
    }
    $want = ''
    if ($template) { $want = Get-HcPcIgnoreText -Template $template -FirstLines $first }
    $layoutText = $cur
    if ($want) { $layoutText = $want }
    $res.keep = ($layoutText -split "`n" | ForEach-Object { $_.Trim() }) -contains '#include .stkeep'
    $keepPath = Join-Path $path '.stkeep'
    if ($res.keep -and -not [System.IO.File]::Exists($keepPath)) {
        # (a function that returns ", $array" must not be wrapped in @(): that would nest the array)
        $ml = Get-HcFolderMatcherLines -Folder $path -IgnoreText $layoutText
        $matcher = New-HcTopMatcher ([string[]](@($first) + @($ml)))
        $names = Get-HcKeepCandidates -Folder $path -Matcher $matcher
        [void](Write-HcKeepFile -Folder $path -Names $names)
        $res.migrated = $names.Count
        $res.changed = $true
        Write-HcLog ('{0}: keep list created - the {1} top-level entries on this PC stay kept (synced both ways); everything else in the cloud stays cloud-only here' -f $path, $names.Count)
    }
    if ($want -and $want -ne $cur) {
        Write-HcBytesAtomic -Path $ign -Bytes (Get-HcUtf8Bytes $want)
        $res.changed = $true
        Write-HcLog ('{0}: .stignore written with the keep section (template from {1})' -f $path, $res.source)
    }
    if ($res.changed) {
        [void](Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/ignores?folder=' + (Get-HcEsc $Folder.id)) -TimeoutMs 10000)
        [void](Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/scan?folder=' + (Get-HcEsc $Folder.id)) -Method POST -TimeoutMs 15000)
    }
    return $res
}

function Get-HcKeepFolderList {
    <# @(@{ kind; id; path }) for the linked folders that can have keep lists (apps, files) #>
    param($Cfg)
    $out = @()
    if (-not $Cfg) { return , $out }
    foreach ($k in $script:HcKeepFolders) {
        $p = [string]$Cfg.folder_paths[$k]
        if ($p) { $out += @{ kind = $k; id = $k; path = $p } }
    }
    return , $out
}

function Get-HcFolderMatcher {
    <# cached matcher of one folder (rebuilt when its .stignore or .stglobalignore changes) #>
    param($Folder)
    $cl = $script:Hc.cloud
    $ign = Join-Path $Folder.path '.stignore'
    $key = (Get-HcFileStamp $ign) + '|' + (Get-HcFileStamp (Join-Path $Folder.path '.stglobalignore'))
    $c = $cl.matchers[$Folder.kind]
    if ($c -and $c.key -eq $key) { return , $c.m }
    $text = ''
    if ([System.IO.File]::Exists($ign)) { $text = Get-HcLfText ([System.IO.File]::ReadAllBytes($ign)) }
    $fl = Get-HcFirstLines $text
    $ml = Get-HcFolderMatcherLines -Folder $Folder.path -IgnoreText $text
    $m = New-HcTopMatcher ([string[]](@($fl) + @($ml)))
    $cl.matchers[$Folder.kind] = @{ key = $key; m = $m }
    return , $m
}

function Invoke-HcStScan {
    param($Cfg, [string]$FolderId, [string]$Sub = '')
    $p = '/rest/db/scan?folder=' + (Get-HcEsc $FolderId)
    if ($Sub) { $p += '&sub=' + (Get-HcEsc $Sub) }
    return (Invoke-HcSt -Cfg $Cfg -Path $p -Method POST -TimeoutMs 15000)
}

function Invoke-HcAutoKeep {
    <#
        H12.3: every top-level entry of a linked folder that is not kept yet (not a marker, not ignored by the rules,
        not being freed) goes into .stkeep, then Syncthing rescans exactly that entry: whatever the owner drops into
        the folder uploads within seconds. Returns the names added.
    #>
    param($Cfg, $Folder)
    $kf = Read-HcKeepFile $Folder.path
    if (-not $kf.exists -or $kf.error) { return , ([string[]]@()) }
    $skip = @{}
    foreach ($n in $kf.names) { $skip[$n] = $true }
    $fr = $script:Hc.cloud.freeing[$Folder.kind]
    if ($fr) { foreach ($n in @($fr.Keys)) { $skip[$n] = $true } }
    $add = Get-HcKeepCandidates -Folder $Folder.path -Matcher (Get-HcFolderMatcher $Folder) -Skip $skip
    if ($add.Length -eq 0) { return , ([string[]]@()) }
    [void](Write-HcKeepFile -Folder $Folder.path -Names (@($kf.names) + @($add)) -Other $kf.other)
    if ($add.Length -gt 20) { [void](Invoke-HcStScan -Cfg $Cfg -FolderId $Folder.id) }
    else { foreach ($n in $add) { [void](Invoke-HcStScan -Cfg $Cfg -FolderId $Folder.id -Sub $n) } }
    Write-HcLog ('{0}: kept on this PC (new here, uploading): {1}' -f $Folder.kind, (Limit-HcText ($add -join ', ') 300))
    return , $add
}

function Set-HcKeep {
    <#
        Keeps one top-level cloud entry on this PC (add its line; Syncthing then downloads it) - or, with -Remove, takes
        the line out (only Start-HcFreeJob does that, after the server confirmed it has everything). Rescans the entry.
        Returns @{ ok; output; changed }.
    #>
    param($Cfg, [string]$Kind, [string]$Name, [switch]$Remove)
    $path = [string]$Cfg.folder_paths[$Kind]
    if ($script:HcKeepFolders -notcontains $Kind -or -not $path) { return @{ ok = $false; changed = $false; output = ('This PC does not link the {0} folder.' -f (Limit-HcText $Kind 40)) } }
    if (-not (Test-HcKeepName $Name)) { return @{ ok = $false; changed = $false; output = 'That is not a name at the top of the folder.' } }
    $kf = Read-HcKeepFile $path
    if (-not $kf.exists) { return @{ ok = $false; changed = $false; output = 'This folder has no keep list on this PC yet (Home Cloud sets it up within a minute).' } }
    $names = New-Object System.Collections.Generic.List[string]
    $found = $false
    foreach ($n in $kf.names) {
        if ([string]::Equals($n, $Name, [StringComparison]::OrdinalIgnoreCase)) { $found = $true; if ($Remove) { continue } }
        $names.Add($n)
    }
    if (-not $Remove -and -not $found) { $names.Add($Name) }
    $changed = Write-HcKeepFile -Folder $path -Names $names.ToArray() -Other $kf.other
    [void](Invoke-HcStScan -Cfg $Cfg -FolderId $Kind -Sub $Name)
    if ($Remove) { return @{ ok = $true; changed = $changed; output = ('{0} is no longer kept on this PC' -f $Name) } }
    if ($changed) { Write-HcLog ('{0}: {1} is now kept on this PC (downloading)' -f $Kind, $Name) }
    return @{ ok = $true; changed = $changed; output = ('{0} is kept on this PC' -f $Name) }
}

function Get-HcKeepReport {
    <# H13 report "keep": {apps: [names] | null, files: [names] | null} - null = that folder has no keep list on this
       PC (v1 layout: everything syncs); folders this PC does not link are left out #>
    param($Cfg)
    $out = [ordered]@{}
    foreach ($f in (Get-HcKeepFolderList $Cfg)) {
        $kf = Read-HcKeepFile $f.path
        if ($kf.exists) { $out[$f.kind] = [string[]]@($kf.names | Select-Object -First 20000) } else { $out[$f.kind] = $null }
    }
    return $out
}

function Test-HcScriptKeepsLists {
    <# true when an agent script maintains keep lists (v2 and later); the 1.0.x code has no .stkeep at all #>
    param([byte[]]$Bytes)
    if ($null -eq $Bytes) { return $false }
    $t = [System.Text.Encoding]::ASCII.GetString($Bytes)
    # the real definition at the start of a line (this function's own pattern text is not one)
    return ([regex]::IsMatch($t, '(?m)^function[ \t]+Invoke-HcAutoKeep[ \t]*\{') -and $t.Contains('#include .stkeep'))
}

function Undo-HcV1Layout {
    <# puts back what Restore-HcV1Layout changed (the update did not happen after all) #>
    param($Undo)
    foreach ($u in @($Undo)) {
        try {
            if ($u.backup -and [System.IO.File]::Exists($u.backup) -and -not [System.IO.File]::Exists($u.keep)) { [System.IO.File]::Copy($u.backup, $u.keep, $false) }
            if ($null -ne $u.ign_bytes) { Write-HcBytesAtomic -Path $u.ign -Bytes $u.ign_bytes }
            Write-HcLog ('{0}: keep layout put back (the agent update did not happen)' -f $u.path)
        } catch { Write-HcLog ('{0}: could not put the keep layout back: {1}' -f $u.path, (Get-HcShortError $_)) 'WARN' }
    }
    $script:Hc.v1_layout = $false
}

function Restore-HcV1Layout {
    <#
        Review 2026-12-10 (agent rollback): before an agent WITHOUT keep lists takes over (agent-rollback publishes
        the 1.0.2 code under a higher version number), every linked folder gets the v1 layout back, because 1.0.2
        never maintains .stkeep and new top-level entries would silently stop uploading. .stignore loses its keep
        section and the final "/*" FIRST (Syncthing stops a folder whose #include file is missing), then .stkeep moves
        to state\keep-backup. Everything syncs again as in v1: entries that were cloud-only here download again.
        Returns @{ ok; error; folders }.
    #>
    param($Cfg)
    $res = @{ ok = $true; error = ''; folders = @(); undo = @() }
    foreach ($f in (Get-HcKeepFolderList $Cfg)) {
        try {
            $changed = $false
            $u = @{ path = $f.path; ign = (Join-Path $f.path '.stignore'); ign_bytes = $null; keep = (Join-Path $f.path '.stkeep'); backup = '' }
            $ign = $u.ign
            if ([System.IO.File]::Exists($ign)) {
                $raw = [System.IO.File]::ReadAllBytes($ign)
                $cur = Get-HcLfText $raw
                if ((Test-HcOwnIgnore $cur) -and $cur.IndexOf($script:HcKeepMarker) -ge 0) {
                    $v1 = Get-HcServerPart $cur
                    if ($v1 -and -not $v1.EndsWith("`n")) { $v1 += "`n" }
                    if (-not $v1 -or $v1.IndexOf('#include .stkeep') -ge 0) { throw 'its .stignore has no rules above the keep section' }
                    $u.ign_bytes = $raw
                    $res.undo += $u
                    Write-HcBytesAtomic -Path $ign -Bytes (Get-HcUtf8Bytes $v1)
                    $changed = $true
                }
            }
            $keep = $u.keep
            if ([System.IO.File]::Exists($keep)) {
                $bk = Join-Path $script:HcPaths.StateDir 'keep-backup'
                [void][System.IO.Directory]::CreateDirectory($bk)
                $dst = Join-Path $bk ('{0}-{1}.stkeep' -f $f.kind, [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss'))
                [System.IO.File]::Copy($keep, $dst, $true)
                $u.backup = $dst
                if ($res.undo -notcontains $u) { $res.undo += $u }
                [System.IO.File]::Delete($keep)
                $changed = $true
            }
            if ($changed) {
                $res.folders += $f.kind
                [void](Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/ignores?folder=' + (Get-HcEsc $f.id)) -TimeoutMs 10000)
                [void](Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/scan?folder=' + (Get-HcEsc $f.id)) -Method POST -TimeoutMs 15000)
                Write-HcLog ('{0}: v1 layout put back for the older agent - everything syncs again (the keep list is in state\keep-backup)' -f $f.path) 'WARN'
            }
        } catch {
            $res.ok = $false; $res.error = ('{0}: {1}' -f $f.kind, (Get-HcShortError $_))
            Undo-HcV1Layout $res.undo
            return $res
        }
    }
    if ($res.folders.Count -gt 0) { $script:Hc.v1_layout = $true }
    return $res
}

function Invoke-HcPutBackOnce {
    <#
        2.0.4 (2026-12-11, one time): home-pc's files folder entries were moved to the Desktop by accident (at 01:37 the
        Desktop got Obsidian, Trading and Server + Cloud Shit; the files folder kept only its zip files). Every entry on
        the files folder's keep list that is missing there but sits on the Desktop as a folder is moved back (same disk:
        a rename - nothing is copied or deleted), then its line leaves the Desktop's keep list. An entry whose zip is
        still being written (<name>.zip open on the Desktop or in the files folder) waits for it. Runs every 30 s until
        nothing is left to move (at most 24 h), then never again (marker file in the agent folder).
    #>
    param($Cfg)
    if ($env:HUB_STAGING -eq '1' -and -not $env:HOMECLOUD_TEST_PUTBACK) { return }
    $cl = $script:Hc.cloud
    if ($cl['putback_done']) { return }
    $marker = Join-Path $script:HcPaths.Home 'putback-20261211.done'
    if ([System.IO.File]::Exists($marker)) { $cl['putback_done'] = $true; return }
    $now = Get-HcMonoSeconds
    if ($null -ne $cl['putback_next'] -and $now -lt [double]$cl['putback_next']) { return }
    $cl['putback_next'] = $now + 30
    if ($null -eq $cl['putback_until']) { $cl['putback_until'] = $now + 86400 }
    $fp = [string]$Cfg.folder_paths['files']
    $ap = [string]$Cfg.folder_paths['apps']
    $desk = Get-HcDesktopDir
    if (-not $fp -or -not [System.IO.Directory]::Exists((Join-Path $fp '.stfolder'))) { return }
    if (-not $desk -or -not [System.IO.Directory]::Exists($desk)) { return }
    $left = 0
    foreach ($n in @((Read-HcKeepFile $fp).names)) {
        $dst = Join-Path $fp $n
        $src = Join-Path $desk $n
        if ((Test-HcPathExists $dst) -or -not [System.IO.Directory]::Exists($src)) { continue }
        $busy = ''
        foreach ($z in @((Join-Path $desk ($n + '.zip')), (Join-Path $fp ($n + '.zip')))) {
            if (-not [System.IO.File]::Exists($z)) { continue }
            try { $fs = [System.IO.File]::Open($z, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read); $fs.Dispose() }
            catch { $busy = $z }
        }
        if ($busy) {
            $left++
            Write-HcLogLimited ('putback-zip:' + $n) ('{0} goes back to {1} once {2} is finished' -f $src, $fp, $busy) 'INFO'
            continue
        }
        try {
            [System.IO.Directory]::Move($src, $dst)
        } catch {
            $left++
            Write-HcLogLimited ('putback:' + $n) ('{0} could not go back to {1} yet: {2}' -f $src, $fp, (Get-HcShortError $_))
            continue
        }
        Write-HcLog ('Put back into the files folder (it had been moved to the Desktop): {0} -> {1}' -f $src, $dst) 'WARN'
        if ($ap -and (Test-HcSamePath $ap $desk)) {
            try {
                $r = Set-HcKeep -Cfg $Cfg -Kind 'apps' -Name $n -Remove
                if ($r.changed) { Write-HcLog ('apps: {0} left the Desktop keep list (it is back in the files folder)' -f $n) }
            } catch { Write-HcLog ('apps: {0} could not leave the Desktop keep list: {1}' -f $n, (Get-HcShortError $_)) 'WARN' }
        }
    }
    if ($left -eq 0 -or $now -ge [double]$cl['putback_until']) {
        try { [System.IO.File]::WriteAllText($marker, [string](Get-HcNow)) } catch { }
        $cl['putback_done'] = $true
        Write-HcLog ('Put-back check finished ({0} entries still waiting)' -f $left)
    }
}

function Remove-HcDuplicateZipOnce {
    <#
        2.0.10 (2026-12-11, one time, the owner asked for it): the files folder's Obsidian.zip (27.7 GB) is a half-made
        zip of the Obsidian vault, which is intact beside it (checked against the sync index: 20,145 of 20,145 files the
        same) and on the server. It is not in the sync index, so deleting it changes nothing on the server. It filled
        the disk to 97% (Syncthing stops below 5% free). Deleted only while the Obsidian folder is there and nothing has
        the zip open; then never again (marker file in the agent folder).
    #>
    param($Cfg)
    if ($env:HUB_STAGING -eq '1' -and -not $env:HOMECLOUD_TEST_DUPZIP) { return }
    $cl = $script:Hc.cloud
    if ($cl['dupzip_done']) { return }
    $marker = Join-Path $script:HcPaths.Home 'dupzip-20261211.done'
    if ([System.IO.File]::Exists($marker)) { $cl['dupzip_done'] = $true; return }
    $now = Get-HcMonoSeconds
    if ($null -ne $cl['dupzip_next'] -and $now -lt [double]$cl['dupzip_next']) { return }
    $cl['dupzip_next'] = $now + 60
    $fp = [string]$Cfg.folder_paths['files']
    if (-not $fp -or -not [System.IO.Directory]::Exists((Join-Path $fp '.stfolder'))) { return }
    $zip = Join-Path $fp 'Obsidian.zip'
    $vault = Join-Path $fp 'Obsidian'
    $done = ''
    if (-not [System.IO.File]::Exists($zip)) {
        $done = 'Obsidian.zip was not there (nothing deleted)'
    } elseif (-not [System.IO.Directory]::Exists($vault)) {
        Write-HcLogLimited 'dupzip' ('{0} is kept: the Obsidian folder is not beside it' -f $zip) 'WARN'
        return
    } else {
        $size = (New-Object System.IO.FileInfo $zip).Length
        try {
            [System.IO.File]::Delete($zip)
            $done = ('Deleted the duplicate {0} ({1:N1} GB; the owner asked, the Obsidian folder is intact)' -f $zip, ($size / 1GB))
            Write-HcLog $done 'WARN'
        } catch {
            Write-HcLogLimited 'dupzip' ('{0} could not be deleted yet: {1}' -f $zip, (Get-HcShortError $_))
            return
        }
    }
    try {
        $drv = New-Object System.IO.DriveInfo ([System.IO.Path]::GetPathRoot($fp))
        $done += ('; {0} free: {1:N1} GB of {2:N0} GB' -f $drv.Name, ($drv.AvailableFreeSpace / 1GB), ($drv.TotalSize / 1GB))
    } catch { }
    $cl['dupzip_summary'] = $done
    try { [System.IO.File]::WriteAllText($marker, $done) } catch { }
    $cl['dupzip_done'] = $true
}

function Convert-HcStTime {
    <# Syncthing RFC 3339 time (up to 9 fractional digits) -> UTC DateTime, or $null #>
    param([string]$S)
    if (-not $S) { return $null }
    try { return [DateTimeOffset]::Parse(($S -replace '(\.\d{7})\d+', '$1'), [Globalization.CultureInfo]::InvariantCulture).UtcDateTime } catch { return $null }
}

function Test-HcFilesAgainstIndexOnce {
    <#
        2.0.6 (2026-12-11, the owner asked whether the folders put back are the originals): once, every file that
        Syncthing's index of the files folder lists (made before the folders were moved; the folder was stopped since)
        is compared with the disk - there, same size, same modified time. Files created this evening show copies (a
        moved file keeps its creation time). The Desktop's own "<entry>" folders of the same name are compared too.
        Result: agent log + the ping answer. Read-only.
    #>
    param($Cfg)
    if ($env:HUB_STAGING -eq '1' -and -not $env:HOMECLOUD_TEST_PUTBACK) { return }
    $cl = $script:Hc.cloud
    if ($cl['verify_done']) { return }
    $marker = Join-Path $script:HcPaths.Home 'verify-20261211.done'
    if ([System.IO.File]::Exists($marker)) {
        try { $cl['verify_summary'] = [System.IO.File]::ReadAllText($marker) } catch { }
        $cl['verify_done'] = $true; return
    }
    $now = Get-HcMonoSeconds
    if ($null -ne $cl['verify_next'] -and $now -lt [double]$cl['verify_next']) { return }
    $cl['verify_next'] = $now + 300
    $fp = [string]$Cfg.folder_paths['files']
    $fid = ''
    foreach ($f in (Get-HcKeepFolderList $Cfg)) { if ($f.kind -eq 'files') { $fid = [string]$f.id } }
    if (-not $fid -or -not $fp -or -not [System.IO.Directory]::Exists($fp)) { return }
    $r = Invoke-HcHttp -Method 'GET' -Url ($Cfg.gui_base + '/rest/db/browse?folder=' + (Get-HcEsc $fid) + '&levels=-1') -Headers @{ 'X-API-Key' = $script:HcApiKey } -TimeoutMs 180000 -MaxBytes 268435456
    if ($r.status -ne 200 -or -not $r.body) {
        Write-HcLogLimited 'verify-index' ('Check against the sync index: the index could not be read ({0}); trying again in 5 minutes' -f $(if ($r.error) { $r.error } else { 'HTTP ' + $r.status }))
        return
    }
    Add-Type -AssemblyName System.Web.Extensions
    $ser = New-Object System.Web.Script.Serialization.JavaScriptSerializer
    $ser.MaxJsonLength = [int]::MaxValue
    $ser.RecursionLimit = 1000
    $tree = $ser.DeserializeObject($r.body)
    $cut = (Get-Date).Date.AddHours(-5)          # from 19:00 yesterday
    $sum = @{ exp = 0; ok = 0; missing = 0; size = 0; time = 0; err = 0; today = 0 }
    $per = @{}
    $ex = New-Object System.Collections.Generic.List[string]
    $stack = New-Object System.Collections.Stack
    foreach ($n in @($tree)) { $stack.Push([object[]]@($n, '')) }
    while ($stack.Count -gt 0) {
        $it = $stack.Pop(); $n = $it[0]; $pre = [string]$it[1]
        $rel = [string]$n['name']
        if ($pre) { $rel = $pre + '\' + $rel }
        $kids = $null
        if ($n.ContainsKey('children')) { $kids = $n['children'] }
        $type = [string]$n['type']
        if ($type -like '*DIRECTORY*' -or $null -ne $kids) { foreach ($k in @($kids)) { if ($null -ne $k) { $stack.Push([object[]]@($k, $rel)) } }; continue }
        if ($type -like '*SYMLINK*') { continue }
        $sum.exp++
        $top = ($rel -split '\\', 2)[0]
        if (-not $per.ContainsKey($top)) { $per[$top] = @{ exp = 0; ok = 0 } }
        $per[$top].exp++
        try {
            $fi = New-Object System.IO.FileInfo((Join-Path $fp $rel))
            if (-not $fi.Exists) { $sum.missing++; if ($ex.Count -lt 15) { $ex.Add('missing: ' + $rel) }; continue }
            if ($fi.Length -ne [int64]$n['size']) { $sum.size++; if ($ex.Count -lt 15) { $ex.Add(('different size: {0} ({1} bytes now, {2} before)' -f $rel, $fi.Length, $n['size'])) }; continue }
            $mt = Convert-HcStTime ([string]$n['modTime'])
            if ($null -ne $mt -and [Math]::Abs(($fi.LastWriteTimeUtc - $mt).TotalSeconds) -gt 2) {
                $sum.time++; if ($ex.Count -lt 15) { $ex.Add(('different time: {0} ({1:u} now, {2:u} before)' -f $rel, $fi.LastWriteTimeUtc, $mt)) }; continue
            }
            if ($fi.CreationTime -gt $cut) { $sum.today++; if ($ex.Count -lt 15) { $ex.Add(('same, but created {0:yyyy-MM-dd HH:mm} (a copy): {1}' -f $fi.CreationTime, $rel)) } }
            $sum.ok++; $per[$top].ok++
        } catch { $sum.err++; if ($ex.Count -lt 15) { $ex.Add(('could not check: {0} ({1})' -f $rel, (Get-HcShortError $_))) } }
    }
    $line = ('Check of {0} against the sync index made before the move: {1} files listed, {2} identical (same size and time), {3} missing, {4} different size, {5} different time, {6} could not be checked; {7} of the identical ones were created this evening (copies)' -f
        $fp, $sum.exp, $sum.ok, $sum.missing, $sum.size, $sum.time, $sum.err, $sum.today)
    $parts = @(); foreach ($k in ($per.Keys | Sort-Object)) { $parts += ('{0} {1}/{2}' -f $k, $per[$k].ok, $per[$k].exp) }
    $line2 = 'Identical per entry: ' + ($parts -join '; ')
    Write-HcLog $line 'WARN'
    Write-HcLog $line2 'WARN'
    foreach ($e in $ex) { Write-HcLog ('  ' + $e) 'WARN' }
    # the Desktop's folders with the name of a files folder entry (made by hand this evening)
    $desk = Get-HcDesktopDir
    $extra = New-Object System.Collections.Generic.List[string]
    foreach ($k in @($per.Keys)) {
        $dd = Join-Path $desk $k
        if (-not [System.IO.Directory]::Exists($dd)) { continue }
        foreach ($f in @([System.IO.Directory]::GetFiles($dd, '*', [System.IO.SearchOption]::AllDirectories) | Select-Object -First 40)) {
            $rel = $f.Substring($desk.TrimEnd('\').Length + 1)
            $fi = New-Object System.IO.FileInfo($f)
            $cf = New-Object System.IO.FileInfo((Join-Path $fp $rel))
            $same = 'not in the Cloud folder'
            if ($cf.Exists) { $same = $(if ($cf.Length -eq $fi.Length) { 'same size as the Cloud copy' } else { 'differs from the Cloud copy' }) }
            $extra.Add(('Desktop {0}: {1} bytes, created {2:yyyy-MM-dd HH:mm} - {3}' -f $rel, $fi.Length, $fi.CreationTime, $same))
        }
    }
    foreach ($e in $extra) { Write-HcLog $e 'WARN' }
    $cl['verify_summary'] = (@($line, $line2) + @($ex) + @($extra)) -join "`n"
    try { [System.IO.File]::WriteAllText($marker, [string]$cl['verify_summary'], (New-Object System.Text.UTF8Encoding($false))) } catch { }
    $cl['verify_done'] = $true
}

# ------------------------------------------------------------------------------------------------ 2.0.7: folder guard

$script:HcGuardCs = @'
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class HcGuardNative {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern SafeFileHandle CreateFileW(string name, uint access, uint share, IntPtr sa, uint disposition, uint flags, IntPtr template);
}
'@
$script:HcGuard = @{}         # guarded path -> open directory handle
$script:HcGuardOff = @{}      # path -> mono seconds until which it is not guarded (Syncthing or the agent must change it)

function Add-HcGuard {
    <# opens the directory (list access, shared for reading and writing but NOT for delete): while the handle is open,
       Windows refuses to delete, move or rename that folder ("open in another program"); its contents stay free #>
    param([string]$Path)
    if (-not ('HcGuardNative' -as [type])) { Add-Type -TypeDefinition $script:HcGuardCs }
    $lp = $Path
    if (-not $lp.StartsWith('\\?\')) { $lp = '\\?\' + $lp }
    $h = [HcGuardNative]::CreateFileW($lp, [uint32]0x81, [uint32]0x3, [IntPtr]::Zero, [uint32]3, [uint32]0x02000000, [IntPtr]::Zero)
    if ($h.IsInvalid) {
        $e = [System.Runtime.InteropServices.Marshal]::GetLastWin32Error()
        $h.Dispose()
        Write-HcLogLimited ('guard:' + $Path) ('Could not protect {0} (Windows error {1})' -f $Path, $e)
        return $false
    }
    $script:HcGuard[$Path] = $h
    return $true
}

function Remove-HcGuard {
    param([string]$Path)
    $h = $script:HcGuard[$Path]
    if ($null -ne $h) { try { $h.Dispose() } catch { } }
    $script:HcGuard.Remove($Path)
}

function Suspend-HcGuard {
    <# the agent itself is about to move / delete this path (free up space, re-point): no guard on it or below it for
       10 minutes #>
    param([string]$Path, [double]$Seconds = 600)
    if (-not $Path) { return }
    $full = $Path.TrimEnd('\')
    foreach ($p in @($script:HcGuard.Keys)) {
        if ([string]::Equals($p, $full, [StringComparison]::OrdinalIgnoreCase) -or $p.StartsWith($full + '\', [StringComparison]::OrdinalIgnoreCase)) {
            Remove-HcGuard $p
            $script:HcGuardOff[$p] = (Get-HcMonoSeconds) + $Seconds
        }
    }
    $script:HcGuardOff[$full] = (Get-HcMonoSeconds) + $Seconds
}

function Update-HcFolderGuard {
    <#
        2.0.7 (2026-12-11, the owner: "this folder can never be deleted unless the cloud app is uninstalled"): while the
        agent runs, the files folder and every folder at its top level cannot be deleted, moved or renamed (Windows says
        the folder is open in another program); files and everything deeper stay free to edit, add and delete. When the
        agent stops (uninstall) the handles close. A top-level folder that Syncthing must delete or rename (a change
        made in the cloud) is let go for 10 minutes when Syncthing reports it in use; the agent's own free-up and re-point
        let go first (Suspend-HcGuard).
    #>
    param($Cfg)
    if ($env:HUB_STAGING -eq '1' -and -not $env:HOMECLOUD_TEST_GUARD) { return }
    $fp = [string]$Cfg.folder_paths['files']
    if ($fp) { $fp = $fp.TrimEnd('\') }
    $want = @{}
    if ($fp -and [System.IO.Directory]::Exists((Join-Path $fp '.stfolder'))) {
        $want[$fp] = $true
        foreach ($d in [System.IO.Directory]::GetDirectories($fp)) {
            if ([System.IO.Path]::GetFileName($d).StartsWith('.st')) { continue }      # Syncthing's own (.stfolder, .stversions)
            $want[$d] = $true
        }
    }
    $now = Get-HcMonoSeconds
    foreach ($k in @($script:HcGuardOff.Keys)) { if ($now -ge [double]$script:HcGuardOff[$k]) { $script:HcGuardOff.Remove($k) } }
    $snap = $script:Hc.snap
    if ($fp -and $snap) {
        foreach ($f in @($snap.folders)) {
            if (-not $f -or [string]$f.id -ne 'files') { continue }
            foreach ($fe in @($f.folder_errors)) {
                if (-not $fe -or [string]$fe.error -notmatch 'used by another process|sharing violation|Access is denied') { continue }
                $top = ([string]$fe.path -split '[\\/]')[0]
                if ($top) {
                    $tp = Join-Path $fp $top
                    if ($script:HcGuard.ContainsKey($tp)) { Write-HcLog ('{0}: let go for 10 minutes so Syncthing can apply a change from the cloud' -f $tp) }
                    $script:HcGuardOff[$tp] = $now + 600
                }
            }
        }
    }
    foreach ($p in @($script:HcGuard.Keys)) { if (-not $want.ContainsKey($p) -or $script:HcGuardOff.ContainsKey($p)) { Remove-HcGuard $p } }
    $added = 0
    foreach ($p in @($want.Keys)) {
        if ($script:HcGuard.ContainsKey($p) -or $script:HcGuardOff.ContainsKey($p)) { continue }
        if (Add-HcGuard $p) { $added++ }
    }
    if ($added -gt 0) {
        Write-HcLog ('Protected from delete / move / rename while Home Cloud runs: {0} and {1} folders at its top level' -f $fp, ($script:HcGuard.Count - 1))
    }
}

function Update-HcDesktopFolder {
    <#
        2.0.11 (2026-12-11, the owner): by default the Desktop has one folder "HOME CLOUD DESKTOP" with the Home Cloud app
        (Set-HcAppShortcuts puts "Home Cloud.lnk" there) and a shortcut to the connected files folder ("Cloud.lnk"). Kept
        there: checked every 10 minutes and made again when missing. The files folder itself never moves onto the
        Desktop (the Desktop can be synced and in OneDrive); only shortcuts go there (*.lnk is never synced). The 2.0.5
        Desktop "Cloud.lnk" moves into the folder. None when client.json says "shortcuts": false.
    #>
    param($Cfg)
    if ($env:HUB_STAGING -eq '1' -and -not $env:HOMECLOUD_TEST_PUTBACK) { return }
    if (-not (Test-HcShortcutsAllowed)) { return }
    $cl = $script:Hc.cloud
    $now = Get-HcMonoSeconds
    if ($null -ne $cl['deskdir_next'] -and $now -lt [double]$cl['deskdir_next']) { return }
    $cl['deskdir_next'] = $now + 600
    $fp = [string]$Cfg.folder_paths['files']
    $desk = Get-HcDesktopDir
    if (-not $fp -or -not [System.IO.Directory]::Exists($fp) -or -not $desk -or -not [System.IO.Directory]::Exists($desk)) { return }
    $dir = Join-Path $desk $script:HcDeskFolderName
    if (-not [System.IO.Directory]::Exists($dir)) {
        [void][System.IO.Directory]::CreateDirectory($dir)
        Write-HcLog ('Desktop folder "{0}" made (the Home Cloud app and the files folder)' -f $script:HcDeskFolderName)
    }
    $name = [System.IO.Path]::GetFileName($fp.TrimEnd('\'))
    if ($name -ieq 'Home Cloud') { $name = 'Home Cloud Files' }     # never the app's own shortcut name
    if (Set-HcShortcut -Path (Join-Path $dir ($name + '.lnk')) -Target $fp -Description 'Your Home Cloud files folder') {
        Write-HcLog ('Shortcut "{0}" made in the Desktop folder "{1}" (opens {2})' -f $name, $script:HcDeskFolderName, $fp)
    }
    $old = Join-Path $desk ($name + '.lnk')
    if ([System.IO.File]::Exists($old)) {
        $sh = $null
        try {
            $sh = New-Object -ComObject WScript.Shell
            if (Test-HcSamePath ([string]$sh.CreateShortcut($old).TargetPath) $fp) {
                [System.IO.File]::Delete($old)
                Write-HcLog ('Desktop shortcut "{0}" moved into "{1}"' -f $name, $script:HcDeskFolderName)
            }
        } catch { } finally { if ($sh) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh) } }
    }
    $p = Get-HcAppPaths
    if ([System.IO.File]::Exists($p.Exe)) {
        Set-HcAppShortcuts -Exe $p.Exe -Hub (Get-HcAppHubUrl $Cfg) -WorkDir $p.App -OwnHub ([string]$Cfg.hub)
    }
}

function Invoke-HcKeepPass {
    <# every 5 s: layout / migration of each linked folder, then auto-keep and the watch on cached files #>
    param($Cfg, [switch]$NoHub)
    if ($script:Hc.v1_layout) { return }      # an older agent without keep lists is about to take over
    [void](Invoke-HcSafely 'put back' { Invoke-HcPutBackOnce -Cfg $Cfg })
    [void](Invoke-HcSafely 'duplicate zip' { Remove-HcDuplicateZipOnce -Cfg $Cfg })
    [void](Invoke-HcSafely 'desktop folder' { Update-HcDesktopFolder -Cfg $Cfg })
    [void](Invoke-HcSafely 'index check' { Test-HcFilesAgainstIndexOnce -Cfg $Cfg })
    [void](Invoke-HcSafely 'folder guard' { Update-HcFolderGuard -Cfg $Cfg })
    $cl = $script:Hc.cloud
    foreach ($f in (Get-HcKeepFolderList $Cfg)) {
        $lay = Invoke-HcSafely ('keep layout ' + $f.kind) { Update-HcFolderLayout -Cfg $Cfg -Folder $f -NoHub:$NoHub }
        if (-not ($lay -is [hashtable])) { $lay = @{ state = 'error'; keep = $false; changed = $false; migrated = -1 } }
        $cl.layout[$f.kind] = $lay
        if ($lay.state -eq 'ok' -and $lay.keep) { [void](Invoke-HcSafely ('auto-keep ' + $f.kind) { Invoke-HcAutoKeep -Cfg $Cfg -Folder $f }) }
    }
    [void](Invoke-HcSafely 'cache watch' { Invoke-HcCacheWatch -Cfg $Cfg })
}

# ------------------------------------------------------------------------------------------------ v2: free up space (H12.4)

function Get-HcEntrySize {
    <# @{ bytes; files; locked (first file that is in use, '' = none); truncated } of a file or folder #>
    param([string]$Path, [int]$LockCheckMax = 5000)
    $res = @{ bytes = [int64]0; files = 0; locked = ''; truncated = $false }
    $list = @()
    if ([System.IO.File]::Exists($Path)) { $list = @($Path) }
    else {
        try { $list = [System.IO.Directory]::EnumerateFiles($Path, '*', [System.IO.SearchOption]::AllDirectories) }
        catch { $res.locked = $Path; return $res }
    }
    foreach ($f in $list) {
        $res.files++
        try { $res.bytes += (New-Object System.IO.FileInfo($f)).Length } catch { }
        if (-not $res.locked -and $res.files -le $LockCheckMax) {
            try { $fs = [System.IO.File]::Open($f, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None); $fs.Dispose() }
            catch { $res.locked = $f }
        }
        if ($res.files -gt $LockCheckMax) { $res.truncated = $true }
    }
    return $res
}

function Move-HcToRecycleBin {
    <#
        Moves a file or folder to the Recycle Bin (never a hard delete). Staging: into HOMECLOUD_TEST_RECYCLE instead
        (the real Recycle Bin is never used by tests; without the variable this throws, so nothing is removed).
    #>
    param([string]$Path)
    Suspend-HcGuard $Path            # 2.0.7: the folder guard lets go of it first
    if ($env:HUB_STAGING -eq '1') {
        $bin = [string]$env:HOMECLOUD_TEST_RECYCLE
        if (-not $bin) { throw 'staging: HOMECLOUD_TEST_RECYCLE is not set (tests never use the real Recycle Bin)' }
        [void][System.IO.Directory]::CreateDirectory($bin)
        $dst = Join-Path $bin ('{0} {1}' -f [DateTime]::UtcNow.Ticks, [System.IO.Path]::GetFileName($Path))
        if ([System.IO.Directory]::Exists($Path)) { [System.IO.Directory]::Move($Path, $dst) } else { [System.IO.File]::Move($Path, $dst) }
        return
    }
    Add-Type -AssemblyName Microsoft.VisualBasic
    $ui = [Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs
    $bin = [Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin
    if ([System.IO.Directory]::Exists($Path)) { [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($Path, $ui, $bin) }
    else { [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($Path, $ui, $bin) }
    if (Test-HcPathExists $Path) { throw 'it is still there after the move to the Recycle Bin' }
}

function Get-HcRegValue {
    <# one registry value, READ ONLY (OpenSubKey without write access); $null when it is not there #>
    param([string]$Hive, [string]$Key, [string]$Name)
    $root = $null
    if ($Hive -eq 'HKCU') { $root = [Microsoft.Win32.Registry]::CurrentUser } else { $root = [Microsoft.Win32.Registry]::LocalMachine }
    $k = $null
    try {
        $k = $root.OpenSubKey($Key, $false)
        if ($null -eq $k) { return $null }
        return $k.GetValue($Name, $null)
    } catch { return $null } finally { if ($k) { $k.Close() } }
}

function Get-HcRecycleInfo {
    <#
        Review 2026-12-10: what the Recycle Bin of the drive that holds $Path does with an item. Windows deletes for
        good, WITHOUT asking, when the Recycle Bin is switched off for that drive or the item is larger than the bin's
        maximum size, so free up space must know that before it moves anything. Only reads (the registry is never
        written). Returns @{ known; off; max_bytes (-1 = unknown); why }.
        Staging: HOMECLOUD_TEST_RECYCLE_SETTINGS, JSON {"off": true} or {"max_mb": 5}; without it nothing is known
        (staging never uses the real Recycle Bin anyway).
    #>
    param([string]$Path)
    $res = @{ known = $false; off = $false; max_bytes = [int64]-1; why = '' }
    if ($env:HUB_STAGING -eq '1') {
        $s = [string]$env:HOMECLOUD_TEST_RECYCLE_SETTINGS
        if ($s) {
            $j = $null
            try { $j = ConvertFrom-HcJsonText $s } catch { }
            if ($j -is [System.Collections.IDictionary]) {
                $res.known = $true
                if ($j['off'] -eq $true) { $res.off = $true; $res.why = 'the Recycle Bin is switched off for this drive' }
                if ($null -ne $j['max_mb']) { try { $res.max_bytes = [int64]([double]$j['max_mb'] * 1048576) } catch { } }
            }
        }
        return $res
    }
    $root = ''
    try { $root = [System.IO.Path]::GetPathRoot($Path) } catch { }
    if (-not $root -or $root.StartsWith('\\')) {
        $res.known = $true; $res.off = $true; $res.why = 'the folder is on a network drive, which has no Recycle Bin'; return $res
    }
    $drive = $null
    try { $drive = New-Object System.IO.DriveInfo($root) } catch { }
    if ($drive -and ($drive.DriveType -eq [System.IO.DriveType]::Network -or $drive.DriveType -eq [System.IO.DriveType]::Removable)) {
        $res.known = $true; $res.off = $true; $res.why = ('the folder is on a {0} drive, which has no Recycle Bin' -f $(if ($drive.DriveType -eq [System.IO.DriveType]::Network) { 'network' } else { 'removable' })); return $res
    }
    $pol = 'Software\Microsoft\Windows\CurrentVersion\Policies\Explorer'
    foreach ($h in @('HKLM', 'HKCU')) {
        $v = Get-HcRegValue -Hive $h -Key $pol -Name 'NoRecycleFiles'
        if ($null -ne $v -and [int64]$v -eq 1) { $res.known = $true; $res.off = $true; $res.why = 'a Windows policy switches the Recycle Bin off'; return $res }
        $pct = Get-HcRegValue -Hive $h -Key $pol -Name 'RecycleBinSize'
        if ($null -ne $pct -and $drive -and $drive.TotalSize -gt 0) {
            $res.known = $true
            $m = [int64]($drive.TotalSize * [double]$pct / 100.0)
            if ($res.max_bytes -lt 0 -or $m -lt $res.max_bytes) { $res.max_bytes = $m }
        }
    }
    # the drive's own setting: HKCU\...\BitBucket\Volume\{volume GUID} NukeOnDelete (1 = delete for good) and
    # MaxCapacity (MB); no key = the Windows default (on, a share of the drive)
    $guid = ''
    try {
        $letter = $root.Substring(0, 2)
        $vol = @(Get-CimInstance -ClassName Win32_Volume -Filter ("DriveLetter = '{0}'" -f $letter) -ErrorAction Stop)
        if ($vol.Count -gt 0) { $m = [regex]::Match([string]$vol[0].DeviceID, '\{[0-9A-Fa-f-]{36}\}'); if ($m.Success) { $guid = $m.Value } }
    } catch { }
    if ($guid) {
        $vk = 'Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume\' + $guid
        $nuke = Get-HcRegValue -Hive 'HKCU' -Key $vk -Name 'NukeOnDelete'
        if ($null -ne $nuke -and [int64]$nuke -eq 1) { $res.known = $true; $res.off = $true; $res.why = 'the Recycle Bin is switched off for this drive ("Don''t move files to the Recycle Bin")'; return $res }
        $cap = Get-HcRegValue -Hive 'HKCU' -Key $vk -Name 'MaxCapacity'
        if ($null -ne $cap) {
            $res.known = $true
            $m = [int64]$cap * 1048576
            if ($res.max_bytes -lt 0 -or $m -lt $res.max_bytes) { $res.max_bytes = $m }
        }
    }
    return $res
}

function Get-HcRecycleRefusal {
    <#
        '' when an item of $Bytes under $Path can safely go to the Recycle Bin; else the plain reason (nothing is
        removed). Larger than HcRecycleShare of the drive, or than 90 % of the bin's maximum size, or the bin is off:
        Windows would delete it for good (H12.4: Home Cloud never deletes for good).
    #>
    param([string]$Path, [string]$Name, [int64]$Bytes)
    $info = Get-HcRecycleInfo $Path
    $tail = 'Nothing was removed. If you need the space, delete it from this PC by hand once it is on the server.'
    if ($info.off) {
        return ('{0} cannot go to the Recycle Bin: {1}, so Windows would delete it for good, and Home Cloud never deletes for good. {2}' -f $Name, $info.why, $tail)
    }
    $limit = [double]-1
    $drive = $null
    try { $drive = New-Object System.IO.DriveInfo([System.IO.Path]::GetPathRoot($Path)) } catch { }
    if ($drive -and $drive.TotalSize -gt 0) { $limit = $drive.TotalSize * $script:HcRecycleShare }
    if ($info.max_bytes -ge 0) {
        $m = [double]$info.max_bytes * 0.9
        if ($limit -lt 0 -or $m -lt $limit) { $limit = $m }
    }
    if (($limit -ge 0 -and $Bytes -gt $limit) -or $info.max_bytes -eq 0) {
        return ('{0} ({1}) is too big for the Recycle Bin, and Home Cloud never deletes for good. {2}' -f $Name, (Format-HcBytes $Bytes), $tail)
    }
    return ''
}

function Get-HcStFolderSnap {
    param($Kind)
    if ($script:Hc.snap) { foreach ($f in @($script:Hc.snap.folders)) { if ($f -and [string]$f.id -ceq $Kind) { return $f } } }
    return $null
}

function Get-HcStagingSeconds {
    <# a waiting time; staging tests may shorten it with an environment variable (never used outside HUB_STAGING=1) #>
    param([string]$Name, [double]$Default)
    if ($env:HUB_STAGING -eq '1') {
        $v = [Environment]::GetEnvironmentVariable($Name)
        if ($v) { try { return [double]$v } catch { } }
    }
    return $Default
}

function New-HcJob {
    param([string]$Kind, [string]$Name, [string]$CmdId, [string]$By)
    return @{ id = ('free-{0}-{1}' -f [DateTime]::UtcNow.Ticks, (Get-Random -Maximum 100000)); type = 'free'; kind = $Kind; name = $Name
        cmd = $CmdId; by = $By; phase = 'check'; reason = ''; result = ''; local = $false; seq = [int64]0; hub_reason = ''; actions = @()
        started = (Get-HcUnixReal); finished = [double]0; next = [double]0; deadline = [double]0; verify_deadline = [double]0 }
}

function Complete-HcJob {
    <# ends a free-up job: 'done' or 'refused' (with the plain reason); answers the app's command and tells the owner #>
    param($Job, [string]$Result, [string]$Reason)
    $Job.result = $Result
    $Job.phase = $Result
    $Job.reason = $Reason
    $Job.finished = Get-HcUnixReal
    $fr = $script:Hc.cloud.freeing[$Job.kind]
    if ($fr) { $fr.Remove($Job.name) }
    if ($Result -eq 'done') { Write-HcLog ('Free up space: {0} / {1} - {2}' -f $Job.kind, $Job.name, $Reason) }
    else { Write-HcLog ('Free up space refused: {0} / {1} - {2}' -f $Job.kind, $Job.name, $Reason) 'WARN' }
    if ($Job.cmd) { Write-HcCmdResult -Id $Job.cmd -Ok ($Result -eq 'done') -Data ([ordered]@{ folder = $Job.kind; name = $Job.name; result = $Result; text = $Reason }) -ErrorText $(if ($Result -eq 'done') { '' } else { $Reason }) }
    foreach ($aid in @($Job.actions)) {
        # the hub's "keep" action waited for this result (Invoke-HcActions)
        $r = @{ ok = ($Result -eq 'done'); output = $Reason }
        $script:Hc.action_cache[$aid] = $r
        while ($script:Hc.action_cache.Count -gt 50) { $script:Hc.action_cache.RemoveAt(0) }
        $post = Send-HcActionResult -Cfg $script:Hc.cfg -Id $aid -Ok ([bool]$r.ok) -Output $Reason
        Write-HcLog ("Action {0} 'keep': ok={1}, result posted (HTTP {2})" -f $aid, [bool]$r.ok, $post.status)
    }
    if ($Job.by -eq 'hub') {
        if ($Result -eq 'done') { Add-HcNote -Id ('freed-' + $Job.id) -Title 'Space freed' -Text $Reason }
        else { Add-HcNote -Id ('free-refused-' + $Job.id) -Title 'Space not freed' -Text $Reason }
    }
}

function Start-HcFreeJob {
    <#
        H12.4 "keep in cloud only" for one top-level entry. Checks what can be refused at once, then queues a job that
        Step-HcFreeJob moves on: rescan -> wait until nothing of it is left to send -> the hub confirms the server has
        this PC's latest version -> the keep line goes -> Syncthing has taken that -> the local copy goes to the Recycle
        Bin. Returns the job (phase 'refused' = refused at once, with the reason).
    #>
    param($Cfg, [string]$Kind, [string]$Name, [string]$CmdId = '', [string]$By = 'app')
    $cl = $script:Hc.cloud
    $job = New-HcJob -Kind $Kind -Name $Name -CmdId $CmdId -By $By
    foreach ($j in $cl.jobs) {
        if ($j.kind -eq $Kind -and [string]::Equals($j.name, $Name, [StringComparison]::OrdinalIgnoreCase) -and -not $j.result) {
            if ($CmdId -and -not $j.cmd) { $j.cmd = $CmdId }
            elseif ($CmdId) { Write-HcCmdResult -Id $CmdId -Ok $false -ErrorText ('Home Cloud is already freeing up {0}.' -f $Name) }
            return $j
        }
    }
    $cl.jobs.Add($job)
    while ($cl.jobs.Count -gt 50) { $cl.jobs.RemoveAt(0) }
    $path = [string]$Cfg.folder_paths[$Kind]
    $why = ''
    if ($script:HcKeepFolders -notcontains $Kind -or -not $path) { $why = ('This PC does not link the {0} folder.' -f (Limit-HcText $Kind 40)) }
    elseif (-not (Test-HcKeepName $Name)) { $why = 'That is not a name at the top of the folder.' }
    elseif (@($script:HcAlwaysKept[$Kind]) -contains $Name) { $why = ('{0} is always kept on every PC.' -f $Name) }
    elseif ($Kind -eq 'apps' -and $Name -match $script:HcParkPattern) { $why = ('Home Cloud never removes {0} from a PC (it is a trading app).' -f $Name) }
    else {
        $lay = $cl.layout[$Kind]
        $fs = Get-HcStFolderSnap $Kind
        if (-not $lay -or $lay.state -ne 'ok' -or -not $lay.keep) { $why = 'This folder is not set up for "cloud only" on this PC yet (Home Cloud does that within a minute; try again then).' }
        elseif ($fs -and [string]$fs.folder_type -eq 'receiveonly') { $why = 'This folder is still in its first sync on this PC (receive only). Finish the review of this PC first.' }
    }
    if ($why) { Complete-HcJob -Job $job -Result 'refused' -Reason $why; return $job }
    if (-not $cl.freeing.ContainsKey($Kind)) { $cl.freeing[$Kind] = @{} }
    $cl.freeing[$Kind][$Name] = $true
    $job.deadline = (Get-HcMonoSeconds) + (Get-HcStagingSeconds 'HOMECLOUD_TEST_FREE_WAIT_S' $script:HcFreeWaitS)
    Write-HcLog ('Free up space requested ({0}): {1} / {2}' -f $By, $Kind, $Name)
    if ($CmdId) { Write-HcCmdProgress -Id $CmdId -Pct 5 -Text ('Checking that the server has everything in {0}...' -f $Name) }
    return $job
}

function Test-HcEntryUnsent {
    <# true while Syncthing still has something under <name> to send to the server (completion + remote need list) #>
    param($Cfg, [string]$Kind, [string]$Name)
    $dev = [string]$Cfg.server_device_id
    if (-not $dev) { return $false }
    $c = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/completion?folder={0}&device={1}' -f (Get-HcEsc $Kind), (Get-HcEsc $dev)) -TimeoutMs 10000
    if (-not $c.ok -or -not ($c.data -is [System.Collections.IDictionary])) { return $true }
    if ([int64]$c.data['needItems'] -eq 0 -and [int64]$c.data['needDeletes'] -eq 0 -and [int64]$c.data['needBytes'] -eq 0) { return $false }
    $low = $Name.ToLowerInvariant()
    for ($page = 1; $page -le 50; $page++) {
        $r = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/remoteneed?folder={0}&device={1}&page={2}&perpage=1000' -f (Get-HcEsc $Kind), (Get-HcEsc $dev), $page) -TimeoutMs 15000
        if (-not $r.ok -or -not ($r.data -is [System.Collections.IDictionary])) { return $true }
        $count = 0
        foreach ($k in @('files', 'progress', 'queued', 'rest')) {
            foreach ($x in @($r.data[$k])) {
                if (-not ($x -is [System.Collections.IDictionary])) { continue }
                $count++
                $n = ([string]$x['name']).Replace('\', '/').ToLowerInvariant()
                if ($n -eq $low -or $n.StartsWith($low + '/')) { return $true }
            }
        }
        if ($count -lt 1000) { return $false }
    }
    return $true                       # more than 50 000 items still to send: not now
}

function Test-HcJunkRel {
    <# per-machine leftovers that may go to the Recycle Bin with their entry although they never reach the server:
       Windows / Office / browser / Syncthing temp files and Obsidian's per-machine layout and cache. $Rel: lower case, "/". #>
    param([string]$Rel)
    $leaf = $Rel.Substring($Rel.LastIndexOf('/') + 1)
    if (@('desktop.ini', 'thumbs.db', '.ds_store') -contains $leaf) { return $true }
    if ($leaf.StartsWith('~$') -or $leaf.StartsWith('~syncthing~') -or $leaf.StartsWith('.syncthing.')) { return $true }
    foreach ($x in @('.tmp', '.crdownload', '.part', '.hubpart', '.hubtmp', '.pyc', '.pyo')) { if ($leaf.EndsWith($x)) { return $true } }
    if (('/' + $Rel).Contains('/__pycache__/')) { return $true }
    if ($Rel -match '(^|/)\.obsidian/(workspace[^/]*\.json$|cache(/|$))') { return $true }
    return $false
}

function Find-HcNeverSynced {
    <#
        H12.4 data safety: the server must have EVERYTHING under an entry before the copy here goes. Files that the
        mandatory rules never send (data\, .env, keys, .git, logs, environments ...) exist only on this PC, so an entry
        that holds one is never freed up. Compares the files on disk with Syncthing's index of the entry
        (/rest/db/browse lists no ignored file - proven with the real v2.1.7; a single file: /rest/db/file). Returns the
        first such file ("<entry>/<path>"), '' when there is none, $null when it cannot be checked.
    #>
    param($Cfg, [string]$Kind, [string]$Name, [string]$Path)
    if ([System.IO.File]::Exists($Path)) {
        if (Test-HcJunkRel $Name.ToLowerInvariant()) { return '' }
        $fi = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/file?folder={0}&file={1}' -f (Get-HcEsc $Kind), (Get-HcEsc $Name)) -TimeoutMs 10000
        if ($fi.status -eq 404) { return $Name }
        if (-not $fi.ok -or -not ($fi.data -is [System.Collections.IDictionary])) { return $null }
        $loc = $fi.data['local']
        if (-not ($loc -is [System.Collections.IDictionary]) -or [bool]$loc['ignored'] -or [bool]$loc['invalid'] -or [bool]$loc['deleted']) { return $Name }
        return ''
    }
    $b = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/browse?folder={0}&prefix={1}' -f (Get-HcEsc $Kind), (Get-HcEsc $Name)) -TimeoutMs 60000 -MaxBytes 67108864
    if (-not $b.ok -or $null -eq $b.data) { return $null }
    $known = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    $todo = New-Object System.Collections.Generic.Stack[object]
    $todo.Push(@($Name, $b.data))
    while ($todo.Count -gt 0) {
        $top = $todo.Pop()
        foreach ($e in @($top[1])) {
            if (-not ($e -is [System.Collections.IDictionary])) { continue }
            $rel = [string]$top[0] + '/' + [string]$e['name']
            if ([string]$e['type'] -match 'DIRECTORY') { if ($null -ne $e['children']) { $todo.Push(@($rel, $e['children'])) } }
            else { [void]$known.Add($rel) }
        }
    }
    $n = 0
    try {
        foreach ($f in [System.IO.Directory]::EnumerateFiles($Path, '*', [System.IO.SearchOption]::AllDirectories)) {
            $n++
            if ($n -gt $script:HcFreeCheckMax) { return $null }
            $rel = $Name + '/' + $f.Substring($Path.Length).TrimStart('\').Replace('\', '/')
            if ($known.Contains($rel) -or (Test-HcJunkRel $rel.ToLowerInvariant())) { continue }
            return $rel
        }
    } catch { return $null }
    return ''
}

function ConvertTo-HcPlainPattern {
    <# one "expanded" pattern as Syncthing reports it -> the pattern as written. Syncthing on Windows folds case: it
       reports "!/Taxes" as "(?i)!/taxes" and "(?d)x" as "(?d)(?i)x" (proven with the real v2.1.7, u13_test_realsync);
       callers compare without regard to case. #>
    param([string]$P)
    $t = ([string]$P).Trim()
    while ($t.StartsWith('(?d)') -or $t.StartsWith('(?i)')) { $t = $t.Substring(4) }
    return $t
}

function Test-HcEntryIgnoredNow {
    <# true once Syncthing has loaded the keep list without <name> and records it as ignored ("cloud only") #>
    param($Cfg, [string]$Kind, [string]$Name)
    $ig = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/ignores?folder=' + (Get-HcEsc $Kind)) -TimeoutMs 10000
    if (-not $ig.ok -or -not ($ig.data -is [System.Collections.IDictionary])) { return $false }
    $exp = @(@($ig.data['expanded']) | ForEach-Object { ConvertTo-HcPlainPattern ([string]$_) })
    $line = '!/' + (ConvertTo-HcKeepPattern $Name)
    foreach ($e in $exp) { if ([string]::Equals($e, $line, [StringComparison]::OrdinalIgnoreCase)) { return $false } }
    if ($exp -notcontains '/*') { return $false }
    $st = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/status?folder=' + (Get-HcEsc $Kind)) -TimeoutMs 10000
    if (-not $st.ok -or [string]$st.data['state'] -ne 'idle') { return $false }
    $fi = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/file?folder={0}&file={1}' -f (Get-HcEsc $Kind), (Get-HcEsc $Name)) -TimeoutMs 10000
    if ($fi.status -eq 404) { return $true }        # never indexed here: the rules alone decide
    if (-not $fi.ok -or -not ($fi.data -is [System.Collections.IDictionary])) { return $false }
    $loc = $fi.data['local']
    if ($loc -is [System.Collections.IDictionary] -and ([bool]$loc['ignored'] -or [bool]$loc['invalid'])) { return $true }
    return $false
}

function Step-HcFreeJob {
    <# moves one free-up job on by at most one step (callers repeat every loop turn) #>
    param($Cfg, $Job)
    if ($Job.result) { return }
    $now = Get-HcMonoSeconds
    if ($now -lt [double]$Job.next) { return }
    $Job.next = $now + 2
    $root = [string]$Cfg.folder_paths[$Job.kind]
    $path = Join-Path $root $Job.name
    switch ($Job.phase) {
        'check' {
            $Job.local = Test-HcPathExists $path
            $kept = Test-HcKeptName -Folder $root -Name $Job.name
            if (-not $Job.local) {
                if (-not $kept) { Complete-HcJob -Job $Job -Result 'done' -Reason ('{0} is already in the cloud only.' -f $Job.name); return }
                $Job.phase = 'unkeep'; $Job.next = 0; return          # nothing on this PC can be lost
            }
            $sz = Get-HcEntrySize -Path $path -LockCheckMax $script:HcLockCheckMax
            if ($sz.locked) {
                Complete-HcJob -Job $Job -Result 'refused' -Reason ('{0} is in use ({1} is open). Close it and try again.' -f $Job.name, [System.IO.Path]::GetFileName($sz.locked)); return
            }
            # review 2026-12-10: a Recycle Bin that is off, or smaller than the item, deletes for good without asking
            $rb = Get-HcRecycleRefusal -Path $path -Name $Job.name -Bytes ([int64]$sz.bytes)
            if ($rb) { Complete-HcJob -Job $Job -Result 'refused' -Reason $rb; return }
            $Job.bytes = $sz.bytes
            [void](Invoke-HcStScan -Cfg $Cfg -FolderId $Job.kind -Sub $Job.name)
            $Job.phase = 'wait'
            $Job.next = $now + 1
            if ($Job.cmd) { Write-HcCmdProgress -Id $Job.cmd -Pct 15 -Text ('Making sure everything in {0} is uploaded...' -f $Job.name) }
        }
        'wait' {
            if ($now -gt [double]$Job.deadline) {
                Complete-HcJob -Job $Job -Result 'refused' -Reason ('{0} is not fully on the server yet (still uploading, or the server is not connected). Nothing was removed; try again later.' -f $Job.name); return
            }
            $st = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/status?folder=' + (Get-HcEsc $Job.kind)) -TimeoutMs 10000
            if (-not $st.ok -or [string]$st.data['state'] -ne 'idle') { return }
            if (-not ($script:Hc.snap -and $script:Hc.snap.server_connected)) { return }
            if (Test-HcEntryUnsent -Cfg $Cfg -Kind $Job.kind -Name $Job.name) { return }
            if ($Job.local) {
                $never = Find-HcNeverSynced -Cfg $Cfg -Kind $Job.kind -Name $Job.name -Path $path
                if ($null -eq $never) {
                    Complete-HcJob -Job $Job -Result 'refused' -Reason ('Home Cloud could not check every file in {0} (more than {1} files, or Syncthing did not answer). Nothing was removed.' -f $Job.name, $script:HcFreeCheckMax); return
                }
                if ($never) {
                    Complete-HcJob -Job $Job -Result 'refused' -Reason ('{0} holds files that are never sent to the server (for example {1}), so its only copy is on this PC. Home Cloud only frees up space for what the server has. Nothing was removed.' -f $Job.name, $never); return
                }
            }
            $Job.seq = [int64]$st.data['sequence']
            $Job.phase = 'hub'
            $Job.next = 0
        }
        'hub' {
            if ($now -gt [double]$Job.deadline) {
                $more = ''
                if ($Job.hub_reason) { $more = ' (' + $Job.hub_reason + ')' }
                Complete-HcJob -Job $Job -Result 'refused' -Reason ('The server could not confirm that it has the latest {0}{1}. Nothing was removed; try again later.' -f $Job.name, $more); return
            }
            $q = 'api/cloud/insync?folder={0}&path={1}&device={2}&sequence={3}' -f (Get-HcEsc $Job.kind), (Get-HcEsc $Job.name), (Get-HcEsc ([string]$Cfg.device_id)), $Job.seq
            $r = Invoke-HcHubHttp -Cfg $Cfg -Path $q -TimeoutMs 15000 -MaxBytes 65536
            $j = $null
            if ($r.status -eq 200) { try { $j = ConvertFrom-HcJsonText $r.body } catch { } }
            if ($j -is [System.Collections.IDictionary]) {
                $yes = $false
                foreach ($k in @('in_sync', 'insync')) { if ($j.Contains($k) -and $j[$k] -eq $true) { $yes = $true } }
                if ($yes) {
                    $Job.phase = 'unkeep'; $Job.next = 0
                    if ($Job.cmd) { Write-HcCmdProgress -Id $Job.cmd -Pct 60 -Text ('The server has everything in {0}.' -f $Job.name) }
                    return
                }
                $Job.hub_reason = Limit-HcText ([string]$j['reason']) 200
                $Job.next = $now + 5
                $Job.phase = 'wait'                                  # look at this PC's side again, then ask again
                return
            }
            $ej = Read-HcHubJson $r -AnyStatus
            $etext = ''
            if ($ej) { $etext = [string]$ej['error'] }
            if ($r.status -eq 404 -and $etext -eq 'not found') {
                # a hub without the cloud drive (before v2): it can never confirm, so nothing is removed
                Complete-HcJob -Job $Job -Result 'refused' -Reason ('The server cannot confirm yet that it has {0} (its Home Cloud needs the v2 update). Nothing was removed.' -f $Job.name); return
            }
            if ($r.status -ne 0) { $Job.hub_reason = Get-HcHttpError $r }
            else { $Job.hub_reason = $r.error }
            $Job.next = $now + 10
        }
        'unkeep' {
            [void](Set-HcKeep -Cfg $Cfg -Kind $Job.kind -Name $Job.name -Remove)
            $Job.phase = 'verify'
            $Job.verify_deadline = $now + (Get-HcStagingSeconds 'HOMECLOUD_TEST_FREE_VERIFY_S' $script:HcFreeVerifyS)
            $Job.next = $now + 1
        }
        'verify' {
            if (-not $Job.local) { Complete-HcJob -Job $Job -Result 'done' -Reason ('{0} now stays in the cloud only on this PC.' -f $Job.name); return }
            if (Test-HcEntryIgnoredNow -Cfg $Cfg -Kind $Job.kind -Name $Job.name) { $Job.phase = 'recycle'; $Job.next = 0; return }
            if ($now -gt [double]$Job.verify_deadline) {
                [void](Set-HcKeep -Cfg $Cfg -Kind $Job.kind -Name $Job.name)
                Complete-HcJob -Job $Job -Result 'refused' -Reason ('Syncthing did not take the change in time; {0} stays on this PC (nothing was removed).' -f $Job.name); return
            }
        }
        'recycle' {
            # the same check again right before the move (the entry or the Recycle Bin settings may have changed)
            $sz2 = Get-HcEntrySize -Path $path -LockCheckMax 0
            $rb = Get-HcRecycleRefusal -Path $path -Name $Job.name -Bytes ([int64][Math]::Max([double]$sz2.bytes, [double]$Job.bytes))
            if ($rb) {
                [void](Set-HcKeep -Cfg $Cfg -Kind $Job.kind -Name $Job.name)
                Complete-HcJob -Job $Job -Result 'refused' -Reason ($rb + ' It stays on this PC and is kept again.'); return
            }
            try {
                Move-HcToRecycleBin -Path $path
            } catch {
                $e = Get-HcShortError $_
                [void](Set-HcKeep -Cfg $Cfg -Kind $Job.kind -Name $Job.name)
                Complete-HcJob -Job $Job -Result 'refused' -Reason ('Could not move {0} to the Recycle Bin ({1}). It stays on this PC and is kept again.' -f $Job.name, $e); return
            }
            Complete-HcJob -Job $Job -Result 'done' -Reason ('{0} now lives in the cloud only; the copy on this PC went to the Recycle Bin.' -f $Job.name)
        }
    }
}

# ------------------------------------------------------------------------------------------------ v2: the Home Cloud folder (H12.6)

function Get-HcHomeFolderPath { return (Join-Path $env:USERPROFILE 'Home Cloud') }

function Test-HcOnlyMarkers {
    <# true when a folder holds nothing but Syncthing markers and really is a Syncthing folder root (.stfolder) #>
    param([string]$Path)
    $all = @()
    try { $all = @([System.IO.Directory]::GetFileSystemEntries($Path)) } catch { return $false }
    $root = $false
    foreach ($e in $all) {
        $n = [System.IO.Path]::GetFileName($e).ToLowerInvariant()
        if ($n -eq '.stfolder') { $root = $true; continue }
        if ($script:HcMarkerNames -contains $n -or $n.StartsWith('.stignore.before-hub')) { continue }
        return $false
    }
    return $root
}

function Update-HcClientJsonFiles {
    <# client.json: folders.files and files_root -> the new path (every other key stays as it is) #>
    param([string]$Path)
    $j = Read-HcJsonFile $script:HcPaths.ClientJson
    if (-not $j) { throw 'client.json cannot be read' }
    if (-not ($j['folders'] -is [System.Collections.IDictionary])) { $j['folders'] = [ordered]@{} }
    $j['folders']['files'] = $Path
    $j['files_root'] = $Path
    Write-HcBytesAtomic -Path $script:HcPaths.ClientJson -Bytes (Get-HcUtf8Bytes (ConvertTo-Json -InputObject $j -Depth 8))
}

function Move-HcFilesFolder {
    <#
        H12.6 re-point: pause the "files" folder, move ONLY the Syncthing markers (.stfolder, .stignore, .stkeep,
        .stglobalignore, .stversions) from the old folder to the new one, set the new path through the PC's Syncthing
        REST, resume, update client.json. Any failure puts everything back. Returns @{ ok; error }.
    #>
    param($Cfg, [string]$From, [string]$To)
    $id = 'files'
    Suspend-HcGuard $From            # 2.0.7: the folder guard lets go of the old folder first
    $p = Invoke-HcSt -Cfg $Cfg -Path ('/rest/config/folders/' + $id) -Method PATCH -BodyObject @{ paused = $true } -TimeoutMs 15000
    if (-not $p.ok) { return @{ ok = $false; error = 'Syncthing did not pause the folder: ' + $p.error } }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt 15) {
        $c = Invoke-HcSt -Cfg $Cfg -Path ('/rest/config/folders/' + $id) -TimeoutMs 5000
        if ($c.ok -and $c.data -is [System.Collections.IDictionary] -and $c.data['paused'] -eq $true) { break }
        Start-Sleep -Milliseconds 250
    }
    Start-Sleep -Milliseconds 500
    $moved = New-Object System.Collections.Generic.List[object]
    try {
        if (-not [System.IO.Directory]::Exists($To)) { [void][System.IO.Directory]::CreateDirectory($To) }
        foreach ($e in @([System.IO.Directory]::GetFileSystemEntries($From))) {
            $n = [System.IO.Path]::GetFileName($e)
            $low = $n.ToLowerInvariant()
            if (-not ($script:HcMarkerNames -contains $low -or $low.StartsWith('.stignore.before-hub'))) { throw ('{0} appeared in the old folder' -f $n) }
            $dst = Join-Path $To $n
            if (Test-HcPathExists $dst) { throw ('{0} already exists in {1}' -f $n, $To) }
            if ([System.IO.Directory]::Exists($e)) { [System.IO.Directory]::Move($e, $dst) } else { [System.IO.File]::Move($e, $dst) }
            $moved.Add(@{ from = $e; to = $dst })
        }
        $q = Invoke-HcSt -Cfg $Cfg -Path ('/rest/config/folders/' + $id) -Method PATCH -BodyObject ([ordered]@{ path = $To; paused = $false }) -TimeoutMs 15000
        if (-not $q.ok) { throw ('Syncthing did not take the new path: ' + $q.error) }
    } catch {
        $err = Get-HcShortError $_
        for ($i = $moved.Count - 1; $i -ge 0; $i--) {
            $m = $moved[$i]
            try { if ([System.IO.Directory]::Exists($m.to)) { [System.IO.Directory]::Move($m.to, $m.from) } else { [System.IO.File]::Move($m.to, $m.from) } } catch { }
        }
        [void](Invoke-HcSt -Cfg $Cfg -Path ('/rest/config/folders/' + $id) -Method PATCH -BodyObject ([ordered]@{ path = $From; paused = $false }) -TimeoutMs 15000)
        return @{ ok = $false; error = $err }
    }
    try { Update-HcClientJsonFiles -Path $To }
    catch { Write-HcLog ('The folder moved, but client.json could not be updated: ' + (Get-HcShortError $_)) 'ERROR' }
    [void](Update-HcConfig)
    return @{ ok = $true; error = '' }
}

function Update-HcHomeShortcut {
    <#
        2.0.2: the files folder is pinned to Explorer's Quick access once (best effort, not in tests). No Desktop
        shortcut any more (the owner: everything of the server lives in the files folder, not on the Desktop); the
        "Home Cloud Files" shortcut that 2.0.0/2.0.1 made is removed when it points at the files folder.
    #>
    param([string]$Path)
    if (-not $Path -or -not [System.IO.Directory]::Exists($Path)) { return }
    $lnk = Join-Path (Get-HcDesktopDir) 'Home Cloud Files.lnk'
    if ([System.IO.File]::Exists($lnk)) {
        $sh = $null
        try {
            $sh = New-Object -ComObject WScript.Shell
            $t = [string]$sh.CreateShortcut($lnk).TargetPath
            if (Test-HcSamePath $t $Path) { [System.IO.File]::Delete($lnk); Write-HcLog 'Desktop shortcut "Home Cloud Files" removed (the files folder is in Quick access)' }
        } catch { } finally { if ($sh) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh) } }
    }
    if (-not (Test-HcShortcutsAllowed)) { return }
    $store = Get-HcCloudStore
    if ($env:HUB_STAGING -ne '1' -and -not (Test-HcSamePath $store.pinned_home $Path)) {
        try {
            $sh = New-Object -ComObject Shell.Application
            $ns = $sh.Namespace($Path)
            if ($ns) { $ns.Self.InvokeVerb('pintohome') }
            [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh)
        } catch { }
        $store.pinned_home = $Path
        Save-HcCloudStore
    }
}

function Invoke-HcHomeFolder {
    <#
        H12.6 on an existing PC: the "files" folder should be %USERPROFILE%\Home Cloud. An old folder that holds nothing
        but Syncthing markers is re-pointed there; a folder with the owner's files stays where it is (never moved).
        Returns @{ path; state = ok|repointed|kept-old|not-linked|missing|waiting|error; note }.
    #>
    param($Cfg)
    $target = Get-HcHomeFolderPath
    $res = @{ path = ''; state = ''; note = '' }
    $cur = [string]$Cfg.folder_paths['files']
    if (-not $cur) { $res.state = 'not-linked'; $res.note = 'This PC does not sync the Files folder.'; return $res }
    $res.path = $cur
    if (Test-HcSamePath $cur $target) {
        if ([System.IO.Directory]::Exists($cur)) { $res.state = 'ok'; Update-HcHomeShortcut $cur }
        else { $res.state = 'missing'; $res.note = ('{0} is missing; Syncthing waits for it (Home Cloud never re-creates it by itself, so nothing gets deleted on the server).' -f $cur) }
        return $res
    }
    if (-not [System.IO.Directory]::Exists($cur)) { $res.state = 'missing'; $res.note = ('The files folder {0} is missing.' -f $cur); return $res }
    if (-not (Test-HcOnlyMarkers $cur)) {
        $res.state = 'kept-old'; $res.note = ('Your files folder stays at {0} (Home Cloud moves only an empty one, never your files).' -f $cur)
        Update-HcHomeShortcut $cur
        return $res
    }
    if ([System.IO.Directory]::Exists($target) -and @([System.IO.Directory]::GetFileSystemEntries($target)).Count -gt 0) {
        $res.state = 'kept-old'; $res.note = ('{0} already exists and is not empty, so the files folder stays at {1}.' -f $target, $cur)
        Update-HcHomeShortcut $cur
        return $res
    }
    if (-not ($script:Hc.snap -and $script:Hc.snap.running)) { $res.state = 'waiting'; $res.note = 'Syncthing is not running yet.'; return $res }
    Write-HcLog ('Moving the files folder from {0} to {1} (it holds only Syncthing markers; nothing of yours moves)' -f $cur, $target)
    $m = Move-HcFilesFolder -Cfg $Cfg -From $cur -To $target
    if (-not $m.ok) {
        $res.state = 'error'; $res.note = ('The files folder could not move to {0}: {1}. It stays at {2}.' -f $target, $m.error, $cur)
        Write-HcLog $res.note 'ERROR'
        return $res
    }
    $res.state = 'repointed'; $res.path = $target; $res.note = ('Your files folder is now {0}.' -f $target)
    Write-HcLog $res.note
    Update-HcHomeShortcut $target
    return $res
}

# ------------------------------------------------------------------------------------------------ v2: Obsidian (H19)

function Test-HcObsidianInstalled {
    foreach ($p in @((Join-Path $env:LOCALAPPDATA 'Programs\Obsidian\Obsidian.exe'), (Join-Path $env:LOCALAPPDATA 'Obsidian\Obsidian.exe'),
            (Join-Path $env:APPDATA 'obsidian\obsidian.json'))) {
        if ($p -and [System.IO.File]::Exists($p)) { return $true }
    }
    return $false
}

function Set-HcObsidianSkip {
    <# remembers (or forgets) that the owner does not want this vault kept on this PC #>
    param([string]$Kind, [string]$Name, [bool]$Skip)
    $s = Get-HcCloudStore
    $list = @(@($s.obsidian_skip[$Kind]) | Where-Object { $_ -and -not [string]::Equals($_, $Name, [StringComparison]::OrdinalIgnoreCase) })
    if ($Skip) { $list += $Name }
    $s.obsidian_skip[$Kind] = [string[]]$list
    Save-HcCloudStore
}

function Get-HcLocalVaults {
    <#
        2.0.1: the Obsidian vaults that are on this PC already, anywhere: Obsidian's own vault list (obsidian.json) and
        vaults up to 3 levels down in the linked folders. Returns @{ <name> = @(<full paths>) } (names ignore case).
        Cached for 10 minutes (the folder walk is capped at 20 000 folders).
    #>
    param($Cfg, [switch]$Force)
    $cl = $script:Hc.cloud
    $now = Get-HcMonoSeconds
    $c = $cl['local_vaults']
    if ($c -and -not $Force -and $now -ge [double]$c.at -and ($now - [double]$c.at) -lt 600) { return $c.map }
    $map = New-Object 'System.Collections.Hashtable' ([StringComparer]::OrdinalIgnoreCase)
    $add = {
        param([string]$P)
        $leaf = [System.IO.Path]::GetFileName($P.TrimEnd([char[]]@('\', '/')))
        if (-not $leaf) { return }
        if (-not $map.ContainsKey($leaf)) { $map[$leaf] = @() }
        foreach ($x in @($map[$leaf])) { if (Test-HcSamePath $x $P) { return } }
        $map[$leaf] = @($map[$leaf]) + @($P)
    }
    try {
        $oj = Join-Path $env:APPDATA 'obsidian\obsidian.json'
        if ($env:APPDATA -and [System.IO.File]::Exists($oj)) {
            $j = Read-HcJsonFile $oj
            if ($j -and $j['vaults'] -is [System.Collections.IDictionary]) {
                foreach ($v in @($j['vaults'].Values)) {
                    if ($v -is [System.Collections.IDictionary] -and $v['path']) {
                        $p = [string]$v['path']
                        if ([System.IO.Directory]::Exists((Join-Path $p '.obsidian'))) { & $add $p }
                    }
                }
            }
        }
    } catch { }
    $budget = 20000
    foreach ($f in (Get-HcKeepFolderList $Cfg)) {
        $level = @([string]$f.path)
        for ($depth = 1; $depth -le 3 -and $level.Count -gt 0 -and $budget -gt 0; $depth++) {
            $next = New-Object System.Collections.Generic.List[string]
            foreach ($d in $level) {
                if ($budget -le 0) { break }
                try {
                    foreach ($s in [System.IO.Directory]::GetDirectories($d)) {
                        $budget--
                        if ($budget -le 0) { break }
                        $leaf = [System.IO.Path]::GetFileName($s)
                        if ($leaf.StartsWith('.')) { continue }
                        if ([System.IO.Directory]::Exists((Join-Path $s '.obsidian'))) { & $add $s; continue }
                        $next.Add($s)
                    }
                } catch { }
            }
            $level = @($next)
        }
    }
    $cl['local_vaults'] = @{ at = $now; map = $map }
    return $map
}

function Update-HcObsidian {
    <#
        H19: on a PC with Obsidian every vault (a top-level entry with .obsidian inside) is kept, so the notes are here
        and Obsidian works as before - except vaults the owner freed up on this PC (remembered in cloud.json). Vaults
        in the cloud come from the hub's list (obsidian_vault). Returns @{ installed; vaults; kept_now }.
    #>
    param($Cfg)
    $res = @{ installed = (Test-HcObsidianInstalled); vaults = @(); kept_now = @() }
    $store = Get-HcCloudStore
    $cloudVaults = $null                 # U12 GET api/cloud/vaults: [{folder, name, path}] of both folders
    foreach ($f in (Get-HcKeepFolderList $Cfg)) {
        $lay = $script:Hc.cloud.layout[$f.kind]
        $seen = @{}
        try {
            foreach ($d in [System.IO.Directory]::GetDirectories($f.path)) {
                if ([System.IO.Directory]::Exists((Join-Path $d '.obsidian'))) {
                    $n = [System.IO.Path]::GetFileName($d); $seen[$n] = $true
                    $res.vaults += [ordered]@{ folder = $f.kind; name = $n; kept = $true; path = $d }
                }
            }
        } catch { }
        if (-not $res.installed -or -not $lay -or $lay.state -ne 'ok' -or -not $lay.keep) { continue }
        if ($null -eq $cloudVaults) {
            $cloudVaults = @()
            $r = Invoke-HcHubHttp -Cfg $Cfg -Path 'api/cloud/vaults' -TimeoutMs 15000 -MaxBytes 1048576
            $j = Read-HcHubJson $r
            if ($j) { $cloudVaults = @(@($j['vaults']) | Where-Object { $_ -is [System.Collections.IDictionary] }) }
        }
        foreach ($e in $cloudVaults) {
            if ([string]$e['folder'] -ne $f.kind) { continue }
            $n = [string]$e['name']
            if (-not (Test-HcKeepName $n) -or $seen.ContainsKey($n)) { continue }
            $skip = @(@($store.obsidian_skip[$f.kind]) | Where-Object { [string]::Equals($_, $n, [StringComparison]::OrdinalIgnoreCase) }).Count -gt 0
            $kept = Test-HcKeptName -Folder $f.path -Name $n
            if (-not $kept -and -not $skip) {
                # 2.0.1: a vault the owner MOVED (for example from the Desktop into the Files folder) is still on this PC;
                # the old cloud copy must not come back next to it (home-pc, 2026-12-10: 100 GB of duplicates)
                $here = Join-Path $f.path $n
                $elsewhere = @(@((Get-HcLocalVaults $Cfg)[$n]) | Where-Object { $_ -and -not (Test-HcSamePath $_ $here) })
                if ($elsewhere.Count -gt 0) {
                    Set-HcObsidianSkip -Kind $f.kind -Name $n -Skip $true
                    $skip = $true
                    Write-HcLog ('Obsidian: the vault {0} is already on this PC ({1}); the copy in the cloud {2} folder stays cloud-only here' -f $n, $elsewhere[0], $f.kind)
                }
            }
            if (-not $kept -and -not $skip) {
                $k = Set-HcKeep -Cfg $Cfg -Kind $f.kind -Name $n
                if ($k.ok) { $kept = $true; $res.kept_now += $n; Write-HcLog ('Obsidian is on this PC: keeping the vault {0} here' -f $n) }
            }
            $res.vaults += [ordered]@{ folder = $f.kind; name = $n; kept = $kept; path = (Join-Path $f.path $n) }
        }
    }
    $script:Hc.cloud.obsidian = $res
    return $res
}

# ------------------------------------------------------------------------------------------------ v2: cache, downloads, upload queue (H12.7)

function Get-HcCacheIndex {
    <# state\cache.json: the cloud-only files fetched into the cache -> @{ "<folder>|<path>" = entry } #>
    $cl = $script:Hc.cloud
    if ($null -ne $cl.cache) { return $cl.cache }
    $idx = [ordered]@{}
    $j = Read-HcJsonFile $script:HcPaths.CacheJson
    if ($j -and $j['files'] -is [System.Collections.IDictionary]) {
        foreach ($k in @($j['files'].Keys)) {
            $e = $j['files'][$k]
            if ($e -is [System.Collections.IDictionary] -and $e['folder'] -and $e['path']) { $idx[[string]$k] = $e }
        }
    }
    $cl.cache = $idx
    return $idx
}

function Save-HcCacheIndex {
    $idx = $script:Hc.cloud.cache
    if ($null -eq $idx) { return }
    try { Write-HcJsonFile -Path $script:HcPaths.CacheJson -Object ([ordered]@{ schema = 1; files = $idx }) }
    catch { Write-HcLogLimited 'cache-json' ('Could not write cache.json: ' + (Get-HcShortError $_)) }
}

function Set-HcCacheEntry {
    param([string]$Kind, [string]$Rel, [string]$File, [string]$Sha, $Base)
    $idx = Get-HcCacheIndex
    $idx[$Kind + '|' + $Rel] = [ordered]@{ folder = $Kind; path = $Rel; file = $File; sha256 = $Sha; base = $Base; sent = $Sha; stamp = (Get-HcFileStamp $File); at = (Get-HcUnixReal) }
    Save-HcCacheIndex
}

function Test-HcUploadPending {
    <# is an upload of this cloud path still in the queue (waiting, running or failed)? #>
    param([string]$Kind, [string]$Rel)
    foreach ($it in @((Get-HcQueue).items)) {
        if ($it.folder -eq $Kind -and [string]::Equals([string]$it.path, $Rel, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Test-HcCacheReplaceable {
    <#
        Data safety (H12.7): may the cached copy of <Kind>/<Rel> be replaced by a newer version from the server? Only
        when it is exactly what the server had or was sent: a known cache entry, not changed since the agent last
        looked (stamp), its content = the version it came from ("base") or the version that went up ("sent"), and no
        upload of it waiting in the queue. Anything else holds the owner's changes and is never replaced.
    #>
    param([string]$Kind, [string]$Rel, [string]$File)
    $e = (Get-HcCacheIndex)[$Kind + '|' + $Rel]
    if (-not $e) { return $false }
    if (Test-HcUploadPending -Kind $Kind -Rel $Rel) { return $false }
    if ((Get-HcFileStamp $File) -ne [string]$e['stamp']) { return $false }
    $sha = [string]$e['sha256']
    if (-not $sha) { return $false }
    return ($sha -eq [string]$e['base'] -or $sha -eq [string]$e['sent'])
}

function Protect-HcCachedChanges {
    <# a cached copy that was not replaced: make sure its changes go up (the cache watch queues it with its base) #>
    param([string]$Kind, [string]$Rel, [string]$File)
    if (Test-HcUploadPending -Kind $Kind -Rel $Rel) { return }
    $idx = Get-HcCacheIndex
    $key = $Kind + '|' + $Rel
    if (-not $idx[$key]) {
        # unknown to the cache index (cache.json lost): it goes up as a new file - the hub keeps both versions
        $idx[$key] = [ordered]@{ folder = $Kind; path = $Rel; file = $File; sha256 = ''; base = ''; sent = ''; stamp = ''; at = (Get-HcUnixReal) }
        Save-HcCacheIndex
    }
}

function Get-HcQueue {
    <# state\queue.json: the uploads waiting for the hub (survives restarts) #>
    $cl = $script:Hc.cloud
    if ($null -ne $cl.queue) { return $cl.queue }
    $q = [ordered]@{ schema = 1; items = (New-Object System.Collections.ArrayList); batch_total = [int64]0; batch_done = [int64]0 }
    $j = Read-HcJsonFile $script:HcPaths.QueueJson
    if ($j) {
        foreach ($it in @($j['items'])) {
            if (-not ($it -is [System.Collections.IDictionary]) -or -not $it['src'] -or -not $it['path']) { continue }
            $o = [ordered]@{}
            foreach ($k in @($it.Keys)) { $o[$k] = $it[$k] }
            foreach ($k in @('size', 'offset', 'attempts', 'chunk')) { try { $o[$k] = [int64]$o[$k] } catch { $o[$k] = [int64]0 } }
            try { $o['next_at'] = [double]$o['next_at'] } catch { $o['next_at'] = [double]0 }
            [void]$q.items.Add($o)
        }
        try { $q.batch_total = [int64]$j['batch_total']; $q.batch_done = [int64]$j['batch_done'] } catch { }
    }
    $cl.queue = $q
    return $q
}

function Save-HcQueue {
    $q = $script:Hc.cloud.queue
    if ($null -eq $q) { return }
    try { Write-HcJsonFile -Path $script:HcPaths.QueueJson -Object ([ordered]@{ schema = 1; items = @($q.items.ToArray()); batch_total = $q.batch_total; batch_done = $q.batch_done }) }
    catch { Write-HcLogLimited 'queue-json' ('Could not write queue.json: ' + (Get-HcShortError $_)) }
}

function Add-HcUpload {
    <# queues one file for the hub (latest version wins: an item for the same cloud path that has not started yet is
       replaced). base = the server version it was made from (null for a new file). #>
    param([string]$Kind, [string]$Rel, [string]$Src, $Base = $null, [string]$From = 'cache')
    $q = Get-HcQueue
    $active = @($q.items | Where-Object { $_.state -ne 'failed' })
    if ($active.Count -eq 0) { $q.batch_total = [int64]0; $q.batch_done = [int64]0 }
    foreach ($it in @($q.items.ToArray())) {
        if ($it.folder -eq $Kind -and [string]::Equals([string]$it.path, $Rel, [StringComparison]::OrdinalIgnoreCase)) {
            $q.batch_total -= [int64]$it.size - [int64]$it.offset
            $q.items.Remove($it)
            if ($script:Hc.cloud.hashers.ContainsKey([string]$it.id)) { $script:Hc.cloud.hashers.Remove([string]$it.id) }
        }
    }
    $fi = New-Object System.IO.FileInfo($Src)
    $it = [ordered]@{ id = ('up-{0}-{1}' -f [DateTime]::UtcNow.Ticks, (Get-Random -Maximum 100000)); folder = $Kind; path = $Rel; src = $Src
        size = [int64]$fi.Length; stamp = (Get-HcFileStamp $Src); sha256 = ''; base = $Base; upload_id = ''; offset = [int64]0
        chunk = [int64]$script:HcChunkUp; attempts = [int64]0; next_at = [double]0; state = 'pending'; error = ''; from = $From; added = (Get-HcUnixReal) }
    [void]$q.items.Add($it)
    $q.batch_total += [int64]$fi.Length
    Save-HcQueue
    Write-HcLog ('Queued for upload: {0}/{1} ({2})' -f $Kind, $Rel, (Format-HcBytes $fi.Length))
    return $it
}

function Get-HcQueueSummary {
    <# H13 report "queue": {items, bytes, pct, eta_s, failed} (+ the first items for the app) #>
    param([switch]$WithItems)
    $q = Get-HcQueue
    $items = 0; $bytes = [int64]0; $failed = 0
    foreach ($it in $q.items) {
        if ($it.state -eq 'failed') { $failed++; continue }
        $items++
        $bytes += [Math]::Max([int64]0, [int64]$it.size - [int64]$it.offset)
    }
    $pct = 100.0
    if ($q.batch_total -gt 0 -and $items -gt 0) { $pct = [Math]::Floor(1000.0 * [Math]::Min(1.0, [Math]::Max(0.0, 1.0 - ($bytes / [double]$q.batch_total)))) / 10.0 }
    elseif ($items -gt 0) { $pct = 0.0 }
    $eta = $null
    $rate = Get-HcQueueRate
    if ($items -gt 0 -and $rate -gt 0) { $eta = [int64][Math]::Ceiling($bytes / $rate) }
    $o = [ordered]@{ items = [int64]$items; bytes = [int64]$bytes; pct = $pct; eta_s = $eta; failed = [int64]$failed }
    if ($WithItems) {
        $o['list'] = @($q.items | Select-Object -First 50 | ForEach-Object {
                [ordered]@{ folder = $_.folder; path = $_.path; size = [int64]$_.size; done = [int64]$_.offset; state = $_.state; error = $_.error; attempts = [int64]$_.attempts } })
    }
    return $o
}

function Add-HcQueueSample {
    param([int64]$Bytes)
    $cl = $script:Hc.cloud
    $cl.rate.Add(@{ t = (Get-HcMonoSeconds); b = $Bytes })
    $cut = (Get-HcMonoSeconds) - $script:HcRateWindowS
    while ($cl.rate.Count -gt 0 -and [double]$cl.rate[0].t -lt $cut) { $cl.rate.RemoveAt(0) }
}

function Get-HcQueueRate {
    <# bytes per second the queue moved in the last 60 s (0 = unknown) #>
    $cl = $script:Hc.cloud
    if ($cl.rate.Count -eq 0) { return 0.0 }
    $sum = [double]0
    foreach ($s in $cl.rate) { $sum += [double]$s.b }
    $span = (Get-HcMonoSeconds) - [double]$cl.rate[0].t
    if ($span -lt $script:HcRateMinSpanS) { $span = $script:HcRateMinSpanS }
    return ($sum / $span)
}

function Set-HcQueueRetry {
    param($Item, [string]$ErrorText, [switch]$Permanent)
    $Item.attempts = [int64]$Item.attempts + 1
    $Item.error = Limit-HcText $ErrorText 300
    if ($Permanent) { $Item.state = 'failed'; Write-HcLog ('Upload of {0}/{1} failed: {2}' -f $Item.folder, $Item.path, $ErrorText) 'WARN'; return }
    $i = [int][Math]::Min([int64]$Item.attempts - 1, $script:HcQueueBackoff.Count - 1)
    $Item.next_at = (Get-HcUnixReal) + $script:HcQueueBackoff[$i]
    Write-HcLogLimited ('queue:' + $Item.id) ('Upload of {0}/{1} will be retried: {2}' -f $Item.folder, $Item.path, $ErrorText)
}

function Reset-HcQueueItem {
    param($Item)
    $q = Get-HcQueue
    $q.batch_done -= [int64]$Item.offset
    if ($q.batch_done -lt 0) { $q.batch_done = [int64]0 }
    $Item.upload_id = ''; $Item.offset = [int64]0; $Item.sha256 = ''
    $fi = New-Object System.IO.FileInfo([string]$Item.src)
    if ($fi.Exists) { $q.batch_total += [int64]$fi.Length - [int64]$Item.size; $Item.size = [int64]$fi.Length }
    $Item.stamp = Get-HcFileStamp ([string]$Item.src)
    if ($script:Hc.cloud.hashers.ContainsKey([string]$Item.id)) { $script:Hc.cloud.hashers.Remove([string]$Item.id) }
}

function Step-HcHash {
    <# sha256 of an item's file, a slice per call (large files never stall the loop). $true when ready. #>
    param($Item, [double]$Until)
    $cl = $script:Hc.cloud
    $h = $cl.hashers[[string]$Item.id]
    if (-not $h) { $h = @{ sha = [System.Security.Cryptography.SHA256]::Create(); pos = [int64]0 }; $cl.hashers[[string]$Item.id] = $h }
    $fs = New-Object System.IO.FileStream([string]$Item.src, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]'ReadWrite, Delete')
    try {
        [void]$fs.Seek($h.pos, [System.IO.SeekOrigin]::Begin)
        $buf = New-Object byte[] 1048576
        while ($true) {
            $n = $fs.Read($buf, 0, $buf.Length)
            if ($n -le 0) { break }
            [void]$h.sha.TransformBlock($buf, 0, $n, $null, 0)
            $h.pos += $n
            if ((Get-HcMonoSeconds) -ge $Until) { return $false }
        }
    } finally { $fs.Dispose() }
    [void]$h.sha.TransformFinalBlock((New-Object byte[] 0), 0, 0)
    $Item.sha256 = ([System.BitConverter]::ToString($h.sha.Hash) -replace '-', '')
    $h.sha.Dispose()
    $cl.hashers.Remove([string]$Item.id)
    return $true
}

function Read-HcHubJson {
    <# the JSON object of a hub answer (2xx only; -AnyStatus: also the {ok:false, error, ...} body of a refusal) #>
    param($Response, [switch]$AnyStatus)
    if ($Response.status -eq 0 -or -not $Response.body) { return $null }
    if (-not $AnyStatus -and ($Response.status -lt 200 -or $Response.status -ge 300)) { return $null }
    try { $j = ConvertFrom-HcJsonText $Response.body; if ($j -is [System.Collections.IDictionary]) { return $j } } catch { }
    return $null
}

function Get-HcHttpError {
    param($Response)
    if ($Response.status -eq 0) { return [string]$Response.error }
    $j = Read-HcHubJson $Response -AnyStatus
    if ($j -and $j['error']) { return ('HTTP {0}: {1}' -f $Response.status, (Limit-HcText ([string]$j['error']) 160)) }
    return ('HTTP {0}' -f $Response.status)
}

function Get-HcReceived {
    <# "received" of a hub upload answer, clamped to 0..Size; -1 when the answer has none #>
    param($Json, [int64]$Size)
    if (-not ($Json -is [System.Collections.IDictionary]) -or -not $Json.Contains('received')) { return [int64]-1 }
    $v = [int64]-1
    try { $v = [int64]$Json['received'] } catch { return [int64]-1 }
    return [Math]::Max([int64]0, [Math]::Min($Size, $v))
}

function Set-HcQueueOffset {
    param($Item, [int64]$Offset)
    $q = Get-HcQueue
    $moved = $Offset - [int64]$Item.offset
    $q.batch_done += $moved
    if ($q.batch_done -lt 0) { $q.batch_done = [int64]0 }
    if ($moved -gt 0) { Add-HcQueueSample $moved }
    $Item.offset = $Offset
}

function Complete-HcUpload {
    param($Item, $Answer)
    $q = Get-HcQueue
    $q.items.Remove($Item)
    $conflict = [bool]$Answer['conflict']
    $written = [string]$Answer['path_written']
    $key = [string]$Item.folder + '|' + [string]$Item.path
    $idx = Get-HcCacheIndex
    if ($idx.Contains($key)) {
        $e = $idx[$key]
        if ($conflict) {
            # the cached copy is safe on the server as the conflict copy now ("sent"): the next open may fetch the
            # server's version over it, but only while it still is exactly what was sent
            $e['base'] = ''; $e['sent'] = [string]$Item.sha256
        } else { $e['base'] = [string]$Item.sha256; $e['sha256'] = [string]$Item.sha256; $e['sent'] = [string]$Item.sha256 }
        Save-HcCacheIndex
    }
    Save-HcQueue
    if ($conflict) {
        Add-HcNote -Id ('conflict-' + $Item.id) -Title 'Saved as a copy' -Text ('{0} was also changed elsewhere, so your version was saved next to it as {1}.' -f $Item.path, $written)
    }
    Write-HcLog ('Uploaded {0}/{1} ({2}){3}' -f $Item.folder, $Item.path, (Format-HcBytes $Item.size), $(if ($conflict) { ' as ' + $written + ' (conflict)' } else { '' }))
}

function Get-HcQueueReadError {
    <# the plain reason a queued file could not be read ("in use" for a sharing violation) #>
    param($Err)
    $ex = $Err.Exception
    while ($ex -and $ex.InnerException -and -not ($ex -is [System.IO.IOException]) -and -not ($ex -is [System.UnauthorizedAccessException])) { $ex = $ex.InnerException }
    if ($ex -is [System.IO.IOException] -and -not ($ex -is [System.IO.FileNotFoundException]) -and -not ($ex -is [System.IO.DirectoryNotFoundException])) {
        $code = $ex.HResult -band 0xFFFF
        if ($code -eq 32 -or $code -eq 33) { return 'the file is in use by another program; it is tried again later' }
    }
    return ('the file could not be read (' + (Get-HcShortError $Err) + '); it is tried again later')
}

function Step-HcQueue {
    <# uploads from the queue until the time budget ends: start -> 4 MiB chunks -> finish (H12.8), resumable #>
    param($Cfg, [double]$Until)
    $q = Get-HcQueue
    $now = Get-HcUnixReal
    foreach ($it in @($q.items.ToArray())) {
        if ((Get-HcMonoSeconds) -ge $Until) { return }
        if ($it.state -eq 'failed' -or [double]$it.next_at -gt $now) { continue }
        if (-not [System.IO.File]::Exists([string]$it.src)) {
            $q.items.Remove($it); $q.batch_total -= [int64]$it.size - [int64]$it.offset; Save-HcQueue
            Write-HcLog ('Upload of {0}/{1} dropped: the file is gone from this PC' -f $it.folder, $it.path) 'WARN'
            continue
        }
        if ((Get-HcFileStamp ([string]$it.src)) -ne [string]$it.stamp) { Reset-HcQueueItem $it; Save-HcQueue }
        if (-not $it.sha256) {
            $it.state = 'hashing'
            # review 2026-12-10: a file another program holds open without sharing (or any read error) must not stall
            # the whole queue: this item waits (backoff) and the next one goes on
            $ready = $false
            try { $ready = Step-HcHash -Item $it -Until $Until }
            catch {
                $it.state = 'pending'
                Set-HcQueueRetry -Item $it -ErrorText (Get-HcQueueReadError $_)
                Save-HcQueue; continue
            }
            if (-not $ready) { return }
            Save-HcQueue
        }
        if (-not $it.upload_id) {
            # the same file to the same place again is the same upload on the hub: "received" says where to go on
            $body = [ordered]@{ folder = $it.folder; path = $it.path; size = [int64]$it.size; sha256 = $it.sha256.ToLowerInvariant(); base_sha256 = $null
                device = [string]$Cfg.device_id }
            if ($it.base) { $body.base_sha256 = ([string]$it.base).ToLowerInvariant() }
            try {
                $mt = [int64][DateTimeOffset]::new((New-Object System.IO.FileInfo([string]$it.src)).LastWriteTimeUtc).ToUnixTimeSeconds()
                if ($mt -ge 315532800 -and $mt -le ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() + 3600)) { $body['mtime'] = $mt }
            } catch { }
            $r = Invoke-HcHubHttp -Cfg $Cfg -Method POST -Path 'api/cloud/upload/start' -Body (Get-HcUtf8Bytes (ConvertTo-HcJson $body)) -TimeoutMs 30000
            $j = Read-HcHubJson $r
            if (-not $j -or -not $j['upload_id']) {
                $perm = ($r.status -in @(400, 403, 413, 422))
                Set-HcQueueRetry -Item $it -ErrorText ('the hub did not start the upload: ' + (Get-HcHttpError $r)) -Permanent:$perm
                Save-HcQueue; continue
            }
            $it.upload_id = [string]$j['upload_id']
            $cs = [int64]$script:HcChunkUp
            try { if ([int64]$j['chunk_size'] -gt 0) { $cs = [Math]::Min($cs, [int64]$j['chunk_size']) } } catch { }
            $it.chunk = $cs
            $rec = Get-HcReceived $j ([int64]$it.size)
            if ($rec -lt 0) { $rec = [int64]0 }
            Set-HcQueueOffset $it $rec
            $it.state = 'uploading'
            Save-HcQueue
        }
        $it.state = 'uploading'
        $broken = $false
        $finishNow = $false
        while ([int64]$it.offset -lt [int64]$it.size -and (Get-HcMonoSeconds) -lt $Until) {
            $len = [int][Math]::Min([int64]$it.chunk, [int64]$it.size - [int64]$it.offset)
            $buf = New-Object byte[] $len
            $got = 0
            $readErr = ''
            try {
                $fs = New-Object System.IO.FileStream([string]$it.src, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]'ReadWrite, Delete')
                try {
                    [void]$fs.Seek([int64]$it.offset, [System.IO.SeekOrigin]::Begin)
                    while ($got -lt $len) { $n = $fs.Read($buf, $got, $len - $got); if ($n -le 0) { break }; $got += $n }
                } finally { $fs.Dispose() }
            } catch { $readErr = Get-HcQueueReadError $_ }
            if ($readErr) { Set-HcQueueRetry -Item $it -ErrorText $readErr; Save-HcQueue; $broken = $true; break }
            if ($got -ne $len) { Reset-HcQueueItem $it; Save-HcQueue; $broken = $true; break }
            $path = 'api/cloud/upload/chunk?upload_id={0}&offset={1}' -f (Get-HcEsc ([string]$it.upload_id)), [int64]$it.offset
            $r = Invoke-HcHubHttp -Cfg $Cfg -Method POST -Path $path -Body $buf -ContentType 'application/octet-stream' -TimeoutMs 120000
            $j = Read-HcHubJson $r -AnyStatus
            $rec = Get-HcReceived $j ([int64]$it.size)
            if ($r.status -eq 200 -and $rec -ge 0) {
                Set-HcQueueOffset $it $rec
                $it.attempts = [int64]0; $it.error = ''
                Save-HcQueue
                continue
            }
            if ($r.status -eq 404) { Reset-HcQueueItem $it; Set-HcQueueRetry -Item $it -ErrorText 'the hub forgot the upload; starting it again'; $broken = $true; Save-HcQueue; break }
            if ($r.status -eq 409 -and $j -and [string]$j['state'] -eq 'done') { $finishNow = $true; break }   # finished before
            if ($r.status -eq 409 -and $rec -ge 0) {
                # the hub has a different amount (a lost answer, a hub restart): continue from there
                Set-HcQueueOffset $it $rec
                Save-HcQueue
                continue
            }
            $perm = ($r.status -in @(400, 403, 413))
            Set-HcQueueRetry -Item $it -ErrorText ('a piece was refused: ' + (Get-HcHttpError $r)) -Permanent:$perm
            Save-HcQueue; $broken = $true; break
        }
        if ($broken -or (-not $finishNow -and [int64]$it.offset -lt [int64]$it.size)) { continue }
        $r = Invoke-HcHubHttp -Cfg $Cfg -Method POST -Path 'api/cloud/upload/finish' -Body (Get-HcUtf8Bytes (ConvertTo-HcJson ([ordered]@{ upload_id = [string]$it.upload_id }))) -TimeoutMs 120000
        $j = Read-HcHubJson $r -AnyStatus
        if ($r.status -eq 200 -and $j -and $j['ok'] -ne $false) { Complete-HcUpload -Item $it -Answer $j; continue }
        if ($r.status -eq 202) {
            # the hub checks a big file in the background: ask again in a few seconds (not a failure)
            $it.state = 'verifying'; $it.next_at = (Get-HcUnixReal) + 5
            Save-HcQueue; continue
        }
        $rec = Get-HcReceived $j ([int64]$it.size)
        $jstate = ''
        if ($j) { $jstate = [string]$j['state'] }
        if ($r.status -eq 409 -and $jstate -ne 'failed' -and $rec -ge 0 -and $rec -lt [int64]$it.size) {
            Set-HcQueueOffset $it $rec
            Set-HcQueueRetry -Item $it -ErrorText ('the hub has only part of the file; sending the rest')
        } elseif ($r.status -in @(404, 409, 422)) {
            Reset-HcQueueItem $it
            Set-HcQueueRetry -Item $it -ErrorText ('the hub did not accept the finished file (' + (Get-HcHttpError $r) + '); sending it again') -Permanent:([int64]$it.attempts -ge 4)
        } else { Set-HcQueueRetry -Item $it -ErrorText ('finish failed: ' + (Get-HcHttpError $r)) }
        Save-HcQueue
    }
}

function Invoke-HcCacheWatch {
    <# a cached file the owner changed (saved in its program) is queued for upload with base = the version it came from #>
    param($Cfg)
    $idx = Get-HcCacheIndex
    $changed = $false
    foreach ($k in @($idx.Keys)) {
        $e = $idx[$k]
        $f = [string]$e['file']
        if (-not [System.IO.File]::Exists($f)) {
            if (-not [System.IO.File]::Exists($f + '.hc.part')) { $idx.Remove($k); $changed = $true }
            continue
        }
        $stamp = Get-HcFileStamp $f
        if ($stamp -eq [string]$e['stamp']) { continue }
        $sha = ''
        try { $sha = Get-HcFileSha256 $f } catch { continue }        # still being written: next time
        $e['stamp'] = $stamp
        $changed = $true
        if ($sha -ne [string]$e['sha256']) {
            $e['sha256'] = $sha
            $base = $e['base']
            if (-not $base) { $base = $null }
            [void](Add-HcUpload -Kind ([string]$e['folder']) -Rel ([string]$e['path']) -Src $f -Base $base -From 'cache')
        }
    }
    if ($changed) { Save-HcCacheIndex }
}

function Get-HcDownloads {
    $cl = $script:Hc.cloud
    if ($null -ne $cl.downloads) { return , $cl.downloads }
    $list = New-Object System.Collections.ArrayList
    $j = Read-HcJsonFile $script:HcPaths.DownJson
    if ($j) {
        foreach ($d in @($j['items'])) {
            if (-not ($d -is [System.Collections.IDictionary]) -or -not $d['dest']) { continue }
            $o = [ordered]@{}
            foreach ($k in @($d.Keys)) { $o[$k] = $d[$k] }
            foreach ($k in @('offset', 'total', 'attempts')) { try { $o[$k] = [int64]$o[$k] } catch { $o[$k] = [int64]0 } }
            try { $o['next_at'] = [double]$o['next_at'] } catch { $o['next_at'] = [double]0 }
            [void]$list.Add($o)
        }
    }
    $cl.downloads = $list
    return , $list
}

function Save-HcDownloads {
    $l = $script:Hc.cloud.downloads
    if ($null -eq $l) { return }
    try { Write-HcJsonFile -Path $script:HcPaths.DownJson -Object ([ordered]@{ schema = 1; items = @($l.ToArray()) }) } catch { }
}

function Complete-HcCmdLater {
    <# the answer to a command whose download / wait finished (or failed) #>
    param([string]$CmdId, [bool]$Ok, $Data, [string]$ErrorText = '')
    if ($CmdId) { Write-HcCmdResult -Id $CmdId -Ok $Ok -Data $Data -ErrorText $ErrorText }
}

function Open-HcFileNow {
    <# opens a local / cached file or folder for the owner. Returns @{ ok; data; error } #>
    param([string]$Path, [string]$With = '')
    if ($With -eq 'obsidian') {
        Start-HcLocal -Verb 'open' -Target ('obsidian://open?path=' + [Uri]::EscapeDataString($Path))
        return @{ ok = $true; data = [ordered]@{ opened = $Path; with = 'obsidian' }; error = '' }
    }
    if ([System.IO.Directory]::Exists($Path)) { Start-HcLocal -Verb 'folder' -Target $Path; return @{ ok = $true; data = [ordered]@{ opened = $Path }; error = '' } }
    $ext = ([System.IO.Path]::GetExtension($Path)).ToLowerInvariant()
    if ($script:HcRiskyExt -contains $ext) {
        return @{ ok = $false; data = [ordered]@{ blocked = $true; path = $Path }; error = 'For safety, Home Cloud does not start programs or scripts. Use "Show in folder" instead.' }
    }
    Start-HcLocal -Verb 'open' -Target $Path
    return @{ ok = $true; data = [ordered]@{ opened = $Path }; error = '' }
}

function Get-HcRangeMeta {
    <#
        Size, sha256 and version of a file piece from api/cloud/file: X-Total-Size / X-SHA256 (straight from the hub),
        else the ETag (the gateway passes only that): '"sha256-<hex>-<size>"' or '"size-<size>-<mtime_ns>"'.
        Returns @{ size (-1 = unknown); sha ('' = unknown, upper case); mtag ('' or the mtime of a not yet hashed file) }.
    #>
    param($Response)
    $res = @{ size = [int64]-1; sha = ''; mtag = '' }
    $h = $Response.headers
    if (-not $h) { return $res }
    $ts = ([string]$h['x-total-size']).Trim()
    if ($ts -match '^\d{1,18}$') { $res.size = [int64]$ts }
    $sha = ([string]$h['x-sha256']).Trim()
    if ($sha -match '^[0-9A-Fa-f]{64}$') { $res.sha = $sha.ToUpperInvariant() }
    $et = ([string]$h['etag']).Trim()
    if ($et -match '^(W/)?"sha256-([0-9A-Fa-f]{64})-(\d{1,18})"$') {
        if (-not $res.sha) { $res.sha = $Matches[2].ToUpperInvariant() }
        if ($res.size -lt 0) { $res.size = [int64]$Matches[3] }
    } elseif ($et -match '^(W/)?"size-(\d{1,18})-(\d{1,25})"$') {
        if ($res.size -lt 0) { $res.size = [int64]$Matches[2] }
        $res.mtag = $Matches[3]
    }
    return $res
}

function Start-HcDownload {
    param([string]$Kind, [string]$Rel, [string]$Dest, [string]$CmdId, [string]$With)
    $l = Get-HcDownloads
    foreach ($d in $l) {
        if ($d.folder -eq $Kind -and [string]::Equals([string]$d.path, $Rel, [StringComparison]::OrdinalIgnoreCase)) {
            if ($CmdId) {
                if ($d.cmd) { Complete-HcCmdLater -CmdId $d.cmd -Ok $false -Data $null -ErrorText 'Opened again; the newer request continues.' }
                $d.cmd = $CmdId; $d.with = $With
            }
            Save-HcDownloads
            return $d
        }
    }
    $d = [ordered]@{ id = ('dl-{0}-{1}' -f [DateTime]::UtcNow.Ticks, (Get-Random -Maximum 100000)); folder = $Kind; path = $Rel; dest = $Dest
        offset = [int64]0; total = [int64]-1; sha256 = ''; mtag = ''; cmd = $CmdId; with = $With; attempts = [int64]0; next_at = [double]0
        started = (Get-HcUnixReal); error = '' }
    [void]$l.Add($d)
    Save-HcDownloads
    Write-HcLog ('Fetching {0}/{1} into the cache' -f $Kind, $Rel)
    return $d
}

function Step-HcDownloads {
    <# ranged GETs (<= 8 MiB, the gateway limit) of api/cloud/file into <cache file>.hc.part; resumable; sha256-checked #>
    param($Cfg, [double]$Until)
    $l = Get-HcDownloads
    $now = Get-HcUnixReal
    foreach ($d in @($l.ToArray())) {
        if ((Get-HcMonoSeconds) -ge $Until) { return }
        if ([double]$d.next_at -gt $now) { continue }
        if (($now - [double]$d.started) -gt $script:HcCmdMaxAgeS) {
            $l.Remove($d); Save-HcDownloads
            Complete-HcCmdLater -CmdId $d.cmd -Ok $false -Data $null -ErrorText ('Could not fetch {0} from the cloud: {1}' -f $d.path, $(if ($d.error) { $d.error } else { 'it took too long' }))
            continue
        }
        $part = [string]$d.dest + '.hc.part'
        $dir = [System.IO.Path]::GetDirectoryName($part)
        if (-not [System.IO.Directory]::Exists($dir)) { [void][System.IO.Directory]::CreateDirectory($dir) }
        if (-not [System.IO.File]::Exists($part)) { $d.offset = [int64]0 }
        else { $plen = (New-Object System.IO.FileInfo($part)).Length; if ($plen -lt [int64]$d.offset) { $d.offset = [int64]$plen } }
        $fail = ''
        while ((Get-HcMonoSeconds) -lt $Until) {
            if ([int64]$d.total -ge 0 -and [int64]$d.offset -ge [int64]$d.total) { break }
            $len = [int64]$script:HcChunkDown
            if ([int64]$d.total -ge 0) { $len = [Math]::Min($len, [int64]$d.total - [int64]$d.offset) }
            $p = 'api/cloud/file?folder={0}&path={1}&offset={2}&length={3}' -f (Get-HcEsc $d.folder), (Get-HcEsc $d.path), [int64]$d.offset, $len
            $r = Invoke-HcHubHttp -Cfg $Cfg -Path $p -TimeoutMs 120000 -MaxBytes ([int]$len + 65536)
            if ($r.status -eq 404) {
                $l.Remove($d); Save-HcDownloads
                Complete-HcCmdLater -CmdId $d.cmd -Ok $false -Data $null -ErrorText ('{0} is not in the cloud (any more).' -f $d.path)
                $fail = 'gone'; break
            }
            if ($r.status -eq 409 -or $r.status -eq 416) {
                # the file changed on the server while it was read (or got shorter): start again
                Write-HcLog ('{0}/{1} changed on the server while it was being fetched; starting again' -f $d.folder, $d.path)
                $d.offset = [int64]0; $d.total = [int64]-1; $d.sha256 = ''; $d.mtag = ''
                if ([System.IO.File]::Exists($part)) { [System.IO.File]::Delete($part) }
                $d.attempts = [int64]$d.attempts + 1
                if ([int64]$d.attempts -ge 5) { $fail = 'the file keeps changing on the server'; break }
                continue
            }
            if ($r.status -ne 200 -and $r.status -ne 206) { $fail = Get-HcHttpError $r; break }
            $meta = Get-HcRangeMeta $r
            $tot = $meta.size; $sha = $meta.sha
            if ($tot -lt 0) { $fail = 'the hub did not say how big the file is'; break }
            if ([int64]$d.total -lt 0) { $d.total = $tot; $d.sha256 = $sha; $d.mtag = $meta.mtag }
            elseif ($tot -ne [int64]$d.total -or ($sha -and $d.sha256 -and $sha -ne [string]$d.sha256) -or
                ($meta.mtag -and $d.mtag -and $meta.mtag -ne [string]$d.mtag)) {
                Write-HcLog ('{0}/{1} changed on the server while it was being fetched; starting again' -f $d.folder, $d.path)
                $d.offset = [int64]0; $d.total = $tot; $d.sha256 = $sha; $d.mtag = $meta.mtag
                if ([System.IO.File]::Exists($part)) { [System.IO.File]::Delete($part) }
                continue
            } else {
                if ($sha -and -not $d.sha256) { $d.sha256 = $sha }
                if ($meta.mtag -and -not $d.mtag) { $d.mtag = $meta.mtag }
            }
            $n = 0
            if ($r.bytes) { $n = $r.bytes.Length }
            if ($n -eq 0 -and [int64]$d.offset -lt [int64]$d.total) { $fail = 'the hub sent an empty piece'; break }
            $fs = New-Object System.IO.FileStream($part, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
            try { $fs.SetLength([int64]$d.offset); [void]$fs.Seek([int64]$d.offset, [System.IO.SeekOrigin]::Begin); if ($n -gt 0) { $fs.Write($r.bytes, 0, $n) } } finally { $fs.Dispose() }
            $d.offset = [int64]$d.offset + $n
            $d.attempts = [int64]0; $d.error = ''
            Save-HcDownloads
            if ($d.cmd -and [int64]$d.total -gt 0) { Write-HcCmdProgress -Id $d.cmd -Pct ([int][Math]::Floor(100.0 * [int64]$d.offset / [int64]$d.total)) -Text ('Fetching {0} ({1} of {2})' -f [System.IO.Path]::GetFileName([string]$d.dest), (Format-HcBytes $d.offset), (Format-HcBytes $d.total)) }
        }
        if ($fail -eq 'gone') { continue }
        if ($fail) {
            $d.attempts = [int64]$d.attempts + 1; $d.error = $fail
            $i = [int][Math]::Min([int64]$d.attempts - 1, $script:HcQueueBackoff.Count - 1)
            $d.next_at = (Get-HcUnixReal) + $script:HcQueueBackoff[$i]
            Save-HcDownloads
            continue
        }
        if ([int64]$d.total -lt 0 -or [int64]$d.offset -lt [int64]$d.total) { continue }
        if (-not [System.IO.File]::Exists($part)) { [System.IO.File]::WriteAllBytes($part, (New-Object byte[] 0)) }
        $got = Get-HcFileSha256 $part
        if ($d.sha256 -and $got -ne ([string]$d.sha256).ToUpperInvariant()) {
            [System.IO.File]::Delete($part)
            $d.offset = [int64]0; $d.total = [int64]-1; $d.attempts = [int64]$d.attempts + 1
            $d.error = 'the download did not match the server''s checksum'
            if ([int64]$d.attempts -ge 3) {
                $l.Remove($d); Save-HcDownloads
                Complete-HcCmdLater -CmdId $d.cmd -Ok $false -Data $null -ErrorText ('{0} could not be fetched correctly (checksum mismatch, 3 tries).' -f $d.path)
            } else { Save-HcDownloads }
            continue
        }
        if ([System.IO.File]::Exists([string]$d.dest) -and -not (Test-HcCacheReplaceable -Kind $d.folder -Rel $d.path -File ([string]$d.dest))) {
            # data safety: the cached copy has changes of the owner that are not on the server (made while the newer
            # version was fetched, or still waiting to go up): it is never replaced. It goes up with the version it
            # came from as base, so the hub keeps both (a conflict copy) - the fetched piece is dropped.
            [System.IO.File]::Delete($part)
            $l.Remove($d); Save-HcDownloads
            Protect-HcCachedChanges -Kind $d.folder -Rel $d.path -File ([string]$d.dest)
            Write-HcLog ('{0}/{1}: your changed copy on this PC was kept; the newer version from the cloud was not put over it' -f $d.folder, $d.path) 'WARN'
            if ($d.cmd) {
                $o = Open-HcFileNow -Path ([string]$d.dest) -With ([string]$d.with)
                if ($o.data) { $o.data['cached'] = $true; $o.data['kept_local'] = $true }
                Complete-HcCmdLater -CmdId $d.cmd -Ok $o.ok -Data $o.data -ErrorText $o.error
            }
            continue
        }
        if ([System.IO.File]::Exists([string]$d.dest)) { [System.IO.File]::Delete([string]$d.dest) }
        [System.IO.File]::Move($part, [string]$d.dest)
        Set-HcCacheEntry -Kind $d.folder -Rel $d.path -File ([string]$d.dest) -Sha $got -Base $got
        $l.Remove($d); Save-HcDownloads
        Write-HcLog ('Fetched {0}/{1} into the cache ({2})' -f $d.folder, $d.path, (Format-HcBytes $d.total))
        if ($d.cmd) {
            $o = Open-HcFileNow -Path ([string]$d.dest) -With ([string]$d.with)
            $o.data['cached'] = $true
            Complete-HcCmdLater -CmdId $d.cmd -Ok $o.ok -Data $o.data -ErrorText $o.error
        }
    }
}

function Start-HcOpen {
    <#
        "open" from the app: a kept (local) file or folder opens at once; a cloud-only file is fetched into the cache
        first (or opened from the cache when it is still the server's version, or has the owner's unsent changes).
        "with": "obsidian" opens a vault / note in Obsidian (a cloud-only vault is kept first, H19).
        Returns @{ done; ok; data; error } (done = $false: the answer comes when the download is finished).
    #>
    param($Cfg, [string]$CmdId, $A)
    $kind = ([string]$A['folder']).ToLowerInvariant()
    $rel = Get-HcSafeRel ([string]$A['path'])
    $with = [string]$A['with']
    $root = [string]$Cfg.folder_paths[$kind]
    if ($script:HcKeepFolders -notcontains $kind -or -not $root) { return @{ done = $true; ok = $false; error = 'That folder is not on this PC.' } }
    if ($null -eq $rel -or $rel -eq '') { return @{ done = $true; ok = $false; error = 'That path is not valid.' } }
    $local = Join-HcRel $root $rel
    $top = $rel.Split('/')[0]
    if ($with -eq 'obsidian') {
        if (Test-HcPathExists $local) { $o = Open-HcFileNow -Path $local -With 'obsidian'; return @{ done = $true; ok = $o.ok; data = $o.data; error = $o.error } }
        $k = Set-HcKeep -Cfg $Cfg -Kind $kind -Name $top
        if (-not $k.ok) { return @{ done = $true; ok = $false; error = $k.output } }
        Set-HcObsidianSkip -Kind $kind -Name $top -Skip $false
        $script:Hc.cloud.waits.Add(@{ cmd = $CmdId; path = $local; with = 'obsidian'; until = (Get-HcMonoSeconds) + $script:HcCmdMaxAgeS; name = $top })
        if ($CmdId) { Write-HcCmdProgress -Id $CmdId -Pct 10 -Text ('Downloading {0} to this PC for Obsidian...' -f $top) }
        return @{ done = $false }
    }
    if (Test-HcPathExists $local) { $o = Open-HcFileNow -Path $local; return @{ done = $true; ok = $o.ok; data = $o.data; error = $o.error } }
    $cache = Join-HcRel (Join-Path $script:HcPaths.CacheDir $kind) $rel
    $idx = Get-HcCacheIndex
    $e = $idx[$kind + '|' + $rel]
    if ([System.IO.File]::Exists($cache) -and $e) {
        $useCache = $true
        if (Test-HcCacheReplaceable -Kind $kind -Rel $rel -File $cache) {
            # unchanged here (and nothing of it waiting to go up): still the server's version? (one byte asked only for
            # the headers; offline: use the cache). A copy with the owner's unsent changes always opens as it is.
            $r = Invoke-HcHubHttp -Cfg $Cfg -Path ('api/cloud/file?folder={0}&path={1}&offset=0&length=1' -f (Get-HcEsc $kind), (Get-HcEsc $rel)) -TimeoutMs 10000 -MaxBytes 65536
            $sha = ''
            if ($r.status -eq 200 -or $r.status -eq 206) { $sha = (Get-HcRangeMeta $r).sha }
            if ($sha -and $sha.ToUpperInvariant() -ne ([string]$e['sha256']).ToUpperInvariant()) { $useCache = $false }
        }
        if ($useCache) {
            $o = Open-HcFileNow -Path $cache
            if ($o.ok) { $o.data['cached'] = $true }
            return @{ done = $true; ok = $o.ok; data = $o.data; error = $o.error }
        }
    }
    $ext = ([System.IO.Path]::GetExtension($rel)).ToLowerInvariant()
    if ($script:HcRiskyExt -contains $ext) {
        return @{ done = $true; ok = $false; data = [ordered]@{ blocked = $true }; error = 'For safety, Home Cloud does not start programs or scripts. Keep the folder on this PC and use "Show in folder" instead.' }
    }
    [void](Start-HcDownload -Kind $kind -Rel $rel -Dest $cache -CmdId $CmdId -With $with)
    if ($CmdId) { Write-HcCmdProgress -Id $CmdId -Pct 0 -Text ('Fetching {0} from the cloud...' -f [System.IO.Path]::GetFileName($cache)) }
    return @{ done = $false }
}

function Step-HcWaits {
    <# "open in Obsidian" of a vault that was cloud-only: opens it once Syncthing has brought it here #>
    $w = $script:Hc.cloud.waits
    foreach ($x in @($w.ToArray())) {
        if (Test-HcPathExists $x.path) {
            $w.Remove($x)
            $o = Open-HcFileNow -Path $x.path -With $x.with
            Complete-HcCmdLater -CmdId $x.cmd -Ok $o.ok -Data $o.data -ErrorText $o.error
        } elseif ((Get-HcMonoSeconds) -gt [double]$x.until) {
            $w.Remove($x)
            Complete-HcCmdLater -CmdId $x.cmd -Ok $false -Data $null -ErrorText ('{0} did not arrive on this PC in time; it stays kept and keeps downloading.' -f $x.name)
        }
    }
}

function Get-HcFreeName {
    <# "name.ext", or "name (2).ext", "name (3).ext"... - the first one that does not exist in that folder #>
    param([string]$Dir, [string]$Name, [hashtable]$Taken = $null)
    $cand = $Name
    $stem = [System.IO.Path]::GetFileNameWithoutExtension($Name)
    $ext = [System.IO.Path]::GetExtension($Name)
    $i = 2
    while ((Test-HcPathExists (Join-Path $Dir $cand)) -or ($Taken -and $Taken.ContainsKey((Join-Path $Dir $cand)))) {
        $cand = '{0} ({1}){2}' -f $stem, $i, $ext
        $i++
    }
    return $cand
}

function Start-HcUploadCmd {
    <#
        "upload" from the app (files dropped / picked): into a kept place they are copied into the linked folder (usable
        at once; Syncthing uploads them, auto-keep keeps a new top-level entry); into a cloud-only folder they go into
        the cache and the upload queue (H12.7). Names never overwrite: "x (2).txt". The copy runs in the background.
    #>
    param($Cfg, [string]$CmdId, $A)
    $kind = ([string]$A['folder']).ToLowerInvariant()
    if (-not $kind) { $kind = 'files' }
    $root = [string]$Cfg.folder_paths[$kind]
    if ($script:HcKeepFolders -notcontains $kind -or -not $root) { return @{ done = $true; ok = $false; error = 'That folder is not on this PC.' } }
    $destRel = Get-HcSafeRel ([string]$A['path']) -AllowEmpty
    if ($null -eq $destRel) { return @{ done = $true; ok = $false; error = 'That destination is not valid.' } }
    $mode = 'local'
    if ($destRel) {
        $top = $destRel.Split('/')[0]
        if (-not (Test-HcKeptName -Folder $root -Name $top) -and -not [System.IO.Directory]::Exists((Join-HcRel $root $destRel))) { $mode = 'cache' }
    }
    $base = Join-HcRel $root $destRel
    if ($mode -eq 'cache') { $base = Join-HcRel (Join-Path $script:HcPaths.CacheDir $kind) $destRel }
    $pairs = New-Object System.Collections.Generic.List[object]
    $taken = @{}
    $total = [int64]0
    foreach ($src in @($A['files'])) {
        $s = [string]$src
        if (-not $s) { continue }
        try { $s = [System.IO.Path]::GetFullPath($s) } catch { continue }
        if ((Test-HcSamePath $s $root) -or $s.StartsWith($root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { continue }
        $name = [System.IO.Path]::GetFileName($s.TrimEnd('\'))
        if (-not $name) { continue }
        $newName = Get-HcFreeName -Dir $base -Name $name -Taken $taken
        $taken[(Join-Path $base $newName)] = $true
        if ([System.IO.File]::Exists($s)) {
            $pairs.Add(@{ src = $s; dst = (Join-Path $base $newName); rel = (@($destRel, $newName) | Where-Object { $_ }) -join '/' })
            $total += (New-Object System.IO.FileInfo($s)).Length
        } elseif ([System.IO.Directory]::Exists($s)) {
            foreach ($f in [System.IO.Directory]::EnumerateFiles($s, '*', [System.IO.SearchOption]::AllDirectories)) {
                $sub = $f.Substring($s.TrimEnd('\').Length + 1)
                if ($null -eq (Get-HcSafeRel $sub)) { continue }
                $pairs.Add(@{ src = $f; dst = (Join-Path (Join-Path $base $newName) $sub); rel = (@($destRel, $newName, $sub.Replace('\', '/')) | Where-Object { $_ }) -join '/' })
                $total += (New-Object System.IO.FileInfo($f)).Length
                if ($pairs.Count -ge 20000) { break }
            }
        }
        if ($pairs.Count -ge 20000) { break }
    }
    if ($pairs.Count -eq 0) { return @{ done = $true; ok = $false; error = 'No files to upload.' } }
    $script:Hc.cloud.copies.Add(@{ cmd = $CmdId; kind = $kind; mode = $mode; pairs = $pairs; index = 0; pos = [int64]0; done = [int64]0; total = $total; queued = 0; to = $base })
    Write-HcLog ('Upload from the app: {0} file(s), {1}, into {2} ({3})' -f $pairs.Count, (Format-HcBytes $total), $base, $(if ($mode -eq 'cache') { 'cloud-only folder: cache + upload queue' } else { 'kept here: Syncthing uploads' }))
    return @{ done = $false }
}

function Step-HcCopies {
    <# copies of the "upload" command, 8 MiB at a time within the budget (into <name>.hc.part, then renamed) #>
    param([double]$Until)
    $cps = $script:Hc.cloud.copies
    foreach ($c in @($cps.ToArray())) {
        try {
            while ($c.index -lt $c.pairs.Count -and (Get-HcMonoSeconds) -lt $Until) {
                $p = $c.pairs[$c.index]
                $part = $p.dst + '.hc.part'
                $dir = [System.IO.Path]::GetDirectoryName($p.dst)
                if (-not [System.IO.Directory]::Exists($dir)) { [void][System.IO.Directory]::CreateDirectory($dir) }
                $in = New-Object System.IO.FileStream($p.src, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]'ReadWrite, Delete')
                $out = New-Object System.IO.FileStream($part, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
                $fin = $false
                try {
                    $out.SetLength($c.pos); [void]$out.Seek($c.pos, [System.IO.SeekOrigin]::Begin); [void]$in.Seek($c.pos, [System.IO.SeekOrigin]::Begin)
                    $buf = New-Object byte[] 1048576
                    $piece = [int64]0
                    while ($true) {
                        $n = $in.Read($buf, 0, $buf.Length)
                        if ($n -le 0) { $fin = $true; break }
                        $out.Write($buf, 0, $n); $c.pos += $n; $c.done += $n; $piece += $n
                        if ($piece -ge $script:HcChunkDown -and (Get-HcMonoSeconds) -ge $Until) { break }
                    }
                } finally { $in.Dispose(); $out.Dispose() }
                if (-not $fin) { break }
                $t = (New-Object System.IO.FileInfo($p.src)).LastWriteTimeUtc
                [System.IO.File]::Move($part, $p.dst)
                try { [System.IO.File]::SetLastWriteTimeUtc($p.dst, $t) } catch { }
                if ($c.mode -eq 'cache') {
                    Set-HcCacheEntry -Kind $c.kind -Rel $p.rel -File $p.dst -Sha '' -Base $null
                    $it = Add-HcUpload -Kind $c.kind -Rel $p.rel -Src $p.dst -Base $null -From 'upload'
                    $c.queued++
                    $idx = Get-HcCacheIndex
                    $idx[$c.kind + '|' + $p.rel]['stamp'] = $it.stamp
                    Save-HcCacheIndex
                }
                $c.index++; $c.pos = [int64]0
            }
        } catch {
            $cps.Remove($c)
            Complete-HcCmdLater -CmdId $c.cmd -Ok $false -Data ([ordered]@{ copied = $c.index }) -ErrorText ('Copying stopped: ' + (Get-HcShortError $_))
            continue
        }
        if ($c.cmd -and $c.total -gt 0) { Write-HcCmdProgress -Id $c.cmd -Pct ([int][Math]::Floor(100.0 * $c.done / [Math]::Max(1, $c.total))) -Text ('Copying {0} of {1} files' -f $c.index, $c.pairs.Count) }
        if ($c.index -ge $c.pairs.Count) {
            $cps.Remove($c)
            $msg = 'kept on this PC; uploading in the background'
            if ($c.mode -eq 'cache') { $msg = 'waiting in the upload queue (usable on this PC now)' }
            Complete-HcCmdLater -CmdId $c.cmd -Ok $true -Data ([ordered]@{ copied = $c.index; queued = $c.queued; to = $c.to; mode = $c.mode; text = $msg })
        }
    }
}

# ------------------------------------------------------------------------------------------------ the Home Cloud app (1.0.1)
<#
    The Home Cloud desktop app (2.x) is installed and kept current by the agent, so no PC needs a command or GitHub:
    the hub serves web/dl/app.json (version, sha256) and web/dl/HomeCloud.zip; the agent fetches both through the
    checked Tailscale address (Invoke-HcHubHttp), installs into %LOCALAPPDATA%\Programs\Home Cloud\app only when the
    SHA-256 matches, writes the Desktop + Start menu shortcut "Home Cloud.lnk" and opens the app once after the first
    install. An update never closes a running app: it waits until the app is closed.
    2.0.0 keeps this exactly (one installer, the live one). The agent keeps its own tray icon at all times: the app
    2.0.0 has no tray icon of its own unless it is started with --with-tray.
#>

function Get-HcAppPaths {
    $root = Join-Path $env:LOCALAPPDATA 'Programs\Home Cloud'
    return @{ Root = $root; App = (Join-Path $root 'app'); New = (Join-Path $root 'app.new'); Old = (Join-Path $root 'app.old')
        Exe = (Join-Path $root 'app\Home Cloud.exe'); Marker = (Join-Path $root 'app\installed.json'); Zip = (Join-Path $root 'download.zip') }
}

function Get-HcAppHubUrl {
    <# The hub address for the app's shortcuts: client.json's hub, with the MagicDNS name for a single-label host. #>
    param($Cfg)
    $hub = [string]$Cfg.hub
    try {
        $u = [Uri]$hub
        $fq = ([string]$Cfg.server_fqdn).Trim().TrimEnd('.')
        if ($fq -and $fq -match '^[A-Za-z0-9.\-]+$' -and $u.Host -notmatch '\.' -and $u.HostNameType -eq [System.UriHostNameType]::Dns) {
            $hub = '{0}://{1}:{2}/' -f $u.Scheme, $fq, $u.Port
        }
    } catch { }
    if (-not $hub.EndsWith('/')) { $hub += '/' }
    return $hub
}

function Set-HcAppShortcuts {
    <# "Home Cloud.lnk" on the Desktop and in the Start menu -> the app; the old browser shortcut Home Cloud.url goes.
       2.0.0: none when client.json says "shortcuts": false (join -NoShortcuts); staging uses HOMECLOUD_TEST_DESKTOP /
       HOMECLOUD_TEST_STARTMENU when they are set (the same folders as the join's), else folders under LOCALAPPDATA. #>
    param([string]$Exe, [string]$Hub, [string]$WorkDir, [string]$OwnHub = '')
    $dirs = $script:HcAppShortcutDirs
    if (-not $dirs) {
        if (-not (Test-HcShortcutsAllowed)) { return }
        if ($env:HUB_STAGING -eq '1') {
            # staging never touches the real Desktop / Start menu
            $d0 = [string]$env:HOMECLOUD_TEST_DESKTOP
            $p0 = [string]$env:HOMECLOUD_TEST_STARTMENU
            if (-not $d0) { $d0 = Join-Path $env:LOCALAPPDATA 'hc-test-desktop' }
            if (-not $p0) { $p0 = Join-Path $env:LOCALAPPDATA 'hc-test-programs' }
            $dirs = @($d0, $p0)
        }
    }
    if (-not $dirs) { $dirs = @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) }
    $args0 = '--hub ' + $Hub
    # 2.0.11: the Desktop one goes in the Desktop folder "HOME CLOUD DESKTOP" (the first folder is the Desktop)
    $deskRoot = [string]@($dirs)[0]
    $deskDir = ''
    if ($deskRoot -and [System.IO.Directory]::Exists($deskRoot)) {
        $deskDir = Join-Path $deskRoot $script:HcDeskFolderName
        if (-not [System.IO.Directory]::Exists($deskDir)) { [void][System.IO.Directory]::CreateDirectory($deskDir) }
    }
    $dirs = @(@($deskDir) + @(@($dirs) | Select-Object -Skip 1))
    $sh = New-Object -ComObject WScript.Shell
    try {
        # the Desktop "Home Cloud.lnk" of 2.0.10 and older moves into the folder (only when it opens this app)
        if ($deskDir) {
            $oldLnk = Join-Path $deskRoot 'Home Cloud.lnk'
            if ([System.IO.File]::Exists($oldLnk) -and (Test-HcSamePath ([string]$sh.CreateShortcut($oldLnk).TargetPath) $Exe)) {
                [System.IO.File]::Delete($oldLnk)
                Write-HcLog ('App shortcut moved into the Desktop folder ' + $script:HcDeskFolderName)
            }
        }
        foreach ($dir in $dirs) {
            if (-not $dir -or -not [System.IO.Directory]::Exists($dir)) { continue }
            $p = Join-Path $dir 'Home Cloud.lnk'
            $l = $sh.CreateShortcut($p)
            if ([System.IO.File]::Exists($p) -and $l.TargetPath -eq $Exe -and $l.Arguments -eq $args0) { continue }
            $l.TargetPath = $Exe
            $l.Arguments = $args0
            $l.WorkingDirectory = $WorkDir
            $l.IconLocation = $Exe + ',0'
            $l.Description = 'Home Cloud - your apps and Claude'
            $l.Save()
            Write-HcLog ('App shortcut written: ' + $p)
        }
    } finally {
        try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh) } catch { }
    }
    try {
        $url = Join-Path $deskRoot 'Home Cloud.url'
        if ([System.IO.File]::Exists($url) -and [System.IO.File]::Exists($Exe)) {
            $text = [System.IO.File]::ReadAllText($url)
            $own = ($text -match '(?im)^URL=https?://[^/\s]+:8790/')
            # 2.0.0: also the link the join wrote for this PC's own hub address (client.json "hub")
            if (-not $own -and $OwnHub -and $text -match '(?im)^URL=(\S+)\s*$') { $own = ($Matches[1].TrimEnd('/') -ieq $OwnHub.TrimEnd('/')) }
            if ($own) {
                [System.IO.File]::Delete($url)
                Write-HcLog 'Removed the Desktop browser shortcut Home Cloud.url (the Home Cloud app replaces it)'
            }
        }
    } catch { }
}

function Get-HcAppRunning {
    param([string]$AppDir)
    $pre = $AppDir.TrimEnd('\') + '\'
    return @(Get-Process -Name 'Home Cloud' -ErrorAction SilentlyContinue | Where-Object {
        $pp = $null; try { $pp = $_.Path } catch { }
        $pp -and $pp.StartsWith($pre, [System.StringComparison]::OrdinalIgnoreCase) })
}

function Sync-HcDesktopApp {
    <# Installs / updates the Home Cloud app from the hub. Returns a short result: current, installed, updated,
       waiting (the app is open), or why nothing was done. Throws only on unexpected file errors. #>
    param($Cfg, [string]$InfoPath = 'web/dl/app.json', [string]$ZipPath = 'web/dl/HomeCloud.zip')
    if (-not $Cfg) { return 'no client.json yet' }
    $p = Get-HcAppPaths
    $info = Invoke-HcHubHttp -Cfg $Cfg -Path $InfoPath -TimeoutMs 15000 -MaxBytes 65536
    if ($info.status -ne 200) { return ('no app package on the hub (' + $(if ($info.error) { $info.error } else { 'HTTP ' + $info.status }) + ')') }
    $meta = $null
    try { $meta = ConvertFrom-HcJsonText $info.body } catch { $meta = $null }
    if (-not ($meta -is [System.Collections.IDictionary])) { return 'the hub app.json is not JSON' }
    $sha = ([string]$meta['sha256']).Trim().ToUpperInvariant()
    $ver = [string]$meta['version']
    if ($sha -notmatch '^[0-9A-F]{64}$') { return 'the hub app.json has no valid sha256' }
    $hub = Get-HcAppHubUrl $Cfg
    $have = ''
    if ([System.IO.File]::Exists($p.Marker) -and [System.IO.File]::Exists($p.Exe)) {
        try {
            $m = ConvertFrom-HcJsonText ([System.IO.File]::ReadAllText($p.Marker))
            if ($m -is [System.Collections.IDictionary]) { $have = ([string]$m['sha256']).ToUpperInvariant() }
        } catch { $have = '' }
    }
    if ($have -eq $sha) {
        Set-HcAppShortcuts -Exe $p.Exe -Hub $hub -WorkDir $p.App -OwnHub ([string]$Cfg.hub)
        return ('current ' + $ver)
    }
    $first = -not [System.IO.File]::Exists($p.Exe)
    if ((Get-HcAppRunning $p.App).Count -gt 0) { return ('update to ' + $ver + ' waits until the app is closed') }
    $dl = Invoke-HcHubHttp -Cfg $Cfg -Path $ZipPath -TimeoutMs 180000 -MaxBytes 67108864
    if ($dl.status -ne 200 -or $null -eq $dl.bytes) { return ('download failed: ' + $(if ($dl.error) { $dl.error } else { 'HTTP ' + $dl.status })) }
    $hasher = [System.Security.Cryptography.SHA256]::Create()
    try { $got = [BitConverter]::ToString($hasher.ComputeHash([byte[]]$dl.bytes)) -replace '-', '' } finally { $hasher.Dispose() }
    if ($got -ne $sha) { return ('download damaged (SHA-256 ' + $got.Substring(0, 12) + '...), nothing changed') }
    [void][System.IO.Directory]::CreateDirectory($p.Root)
    try {
        [System.IO.File]::WriteAllBytes($p.Zip, [byte[]]$dl.bytes)
        if ([System.IO.Directory]::Exists($p.New)) { [System.IO.Directory]::Delete($p.New, $true) }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($p.Zip, $p.New)
        if (-not [System.IO.File]::Exists((Join-Path $p.New 'Home Cloud.exe'))) { throw 'the package has no Home Cloud.exe' }
        $mk = ConvertTo-HcJson ([ordered]@{ version = $ver; sha256 = $sha; installed_at = (Get-HcNow); by = ('agent ' + $script:AgentVersion) })
        [System.IO.File]::WriteAllText((Join-Path $p.New 'installed.json'), $mk, (New-Object System.Text.UTF8Encoding($false)))
        if ([System.IO.Directory]::Exists($p.Old)) { [System.IO.Directory]::Delete($p.Old, $true) }
        if ([System.IO.Directory]::Exists($p.App)) { [System.IO.Directory]::Move($p.App, $p.Old) }
        try { [System.IO.Directory]::Move($p.New, $p.App) }
        catch {
            if (-not [System.IO.Directory]::Exists($p.App) -and [System.IO.Directory]::Exists($p.Old)) { [System.IO.Directory]::Move($p.Old, $p.App) }
            throw
        }
        if ([System.IO.Directory]::Exists($p.Old)) { try { [System.IO.Directory]::Delete($p.Old, $true) } catch { } }
    } finally {
        if ([System.IO.File]::Exists($p.Zip)) { try { [System.IO.File]::Delete($p.Zip) } catch { } }
        if ([System.IO.Directory]::Exists($p.New)) { try { [System.IO.Directory]::Delete($p.New, $true) } catch { } }
    }
    Set-HcAppShortcuts -Exe $p.Exe -Hub $hub -WorkDir $p.App -OwnHub ([string]$Cfg.hub)
    if ($first -and -not $script:HcAppNoStart -and $env:HUB_STAGING -ne '1') {
        try { Start-Process -FilePath $p.Exe -ArgumentList @('--hub', $hub) -WorkingDirectory $p.App -WindowStyle Normal -ErrorAction Stop }
        catch { Write-HcLog ('Could not open the Home Cloud app: ' + (Get-HcShortError $_)) 'WARN' }
    } elseif ($first -and -not $script:HcAppNoStart -and $env:HOMECLOUD_TEST_OPEN_LOG) {
        # staging: the app is never started; the tests see that it would have been opened (once, after the first install)
        try { [System.IO.File]::AppendAllText($env:HOMECLOUD_TEST_OPEN_LOG, ('start-app|' + $p.Exe + '|--hub ' + $hub + "`r`n"), (New-Object System.Text.UTF8Encoding($false))) } catch { }
    }
    $what = 'updated'
    if ($first) { $what = 'installed' }
    Write-HcLog ('Home Cloud app {0} {1} in {2}' -f $ver, $what, $p.App)
    return ($what + ' ' + $ver)
}

function Invoke-HcAppStep {
    <# The loop's app step: never throws; logs a change of result once. #>
    param($Cfg)
    $r = ''
    try { $r = [string](Sync-HcDesktopApp $Cfg) }
    catch { $r = 'install failed: ' + (Get-HcShortError $_) }
    $r = Limit-HcText $r 200
    if ($r -ne $script:HcAppStatus) {
        $lvl = 'INFO'
        if ($r -match 'failed|damaged') { $lvl = 'WARN' }
        Write-HcLog ('Home Cloud app: ' + $r) $lvl
    }
    $script:HcAppStatus = $r
    return $r
}

function Get-HcAppInfo {
    <# 2.0.0: the app part of the report / status.json "cloud": installed here, which version, open now, the last result #>
    $p = Get-HcAppPaths
    $o = [ordered]@{ installed = [System.IO.File]::Exists($p.Exe); version = ''; running = $false; status = [string]$script:HcAppStatus }
    if ($o.installed) {
        $m = Read-HcJsonFile $p.Marker
        if ($m) { $o.version = [string]$m['version'] }
        $o.running = (@(Get-HcAppRunning $p.App).Count -gt 0)
    }
    return $o
}

# ------------------------------------------------------------------------------------------------ v2: the bridge to the desktop app (H13)

function Write-HcCmdResult {
    <# state\cmd\<id>.result.json {ok, data, error} (the app reads and deletes it) #>
    param([string]$Id, [bool]$Ok, $Data = $null, [string]$ErrorText = '')
    if (-not $Id) { return }
    $o = [ordered]@{ ok = $Ok; data = $Data; error = $null; at = (Get-HcUnixReal) }
    if ($ErrorText) { $o.error = $ErrorText }
    try { Write-HcJsonFile -Path (Join-Path $script:HcPaths.CmdDir ($Id + '.result.json')) -Object $o }
    catch { Write-HcLog ('Could not answer the app''s request {0}: {1}' -f $Id, (Get-HcShortError $_)) 'ERROR' }
    $pf = Join-Path $script:HcPaths.CmdDir ($Id + '.progress.json')
    if ([System.IO.File]::Exists($pf)) { try { [System.IO.File]::Delete($pf) } catch { } }
    if ($script:Hc -and $script:Hc.cloud) { $script:Hc.cloud.cmds.Remove($Id) }
}

function Write-HcCmdProgress {
    param([string]$Id, [int]$Pct, [string]$Text)
    if (-not $Id) { return }
    try { Write-HcJsonFile -Path (Join-Path $script:HcPaths.CmdDir ($Id + '.progress.json')) -Object ([ordered]@{ pct = [Math]::Max(0, [Math]::Min(100, $Pct)); text = $Text; at = (Get-HcUnixReal) }) } catch { }
}

function Get-HcBridgeArg {
    param($A, [string]$Name, $Default = $null)
    if ($A -is [System.Collections.IDictionary] -and $A.Contains($Name) -and $null -ne $A[$Name]) { return $A[$Name] }
    return $Default
}

function Invoke-HcBridgeCommand {
    <# one request of the desktop app. Returns @{ done; ok; data; error } (done = $false: a job answers later). #>
    param($Cfg, [string]$Id, [string]$Action, $A)
    if (-not ($A -is [System.Collections.IDictionary])) { $A = [ordered]@{} }
    $dev = ''
    if ($Cfg.server_device_id) { $dev = '?device=' + (Get-HcEsc $Cfg.server_device_id) }
    switch -CaseSensitive ($Action) {
        'ping' { return @{ done = $true; ok = $true; data = [ordered]@{ agent_version = $script:AgentVersion; pid = $PID } } }
        'status' { return @{ done = $true; ok = $true; data = (New-HcBridgeStatus) } }
        'pause' {
            $r = Invoke-HcSt -Cfg $Cfg -Path ('/rest/system/pause' + $dev) -Method POST -TimeoutMs 10000
            $script:Hc.force_state = $true
            return @{ done = $true; ok = $r.ok; data = [ordered]@{ paused = $r.ok }; error = $(if ($r.ok) { '' } else { 'Syncthing refused: ' + $r.error }) }
        }
        'resume' {
            $r = Invoke-HcSt -Cfg $Cfg -Path ('/rest/system/resume' + $dev) -Method POST -TimeoutMs 10000
            $script:Hc.force_state = $true
            return @{ done = $true; ok = $r.ok; data = [ordered]@{ paused = -not $r.ok }; error = $(if ($r.ok) { '' } else { 'Syncthing refused: ' + $r.error }) }
        }
        'rescan' {
            $r = Invoke-HcRescan -Cfg $Cfg -Folder ([string](Get-HcBridgeArg $A 'folder' ''))
            return @{ done = $true; ok = [bool]$r.ok; data = [ordered]@{ text = $r.output }; error = $(if ($r.ok) { '' } else { $r.output }) }
        }
        'keep' {
            $kind = ([string](Get-HcBridgeArg $A 'folder' 'files')).ToLowerInvariant(); $name = [string](Get-HcBridgeArg $A 'name' '')
            $keep = $true
            $kv = Get-HcBridgeArg $A 'keep' $true
            if ($kv -eq $false -or [string]$kv -eq 'false') { $keep = $false }
            if (-not $keep) {
                $vault = [System.IO.Directory]::Exists((Join-Path (Join-HcRel ([string]$Cfg.folder_paths[$kind]) $name) '.obsidian'))
                $j = Start-HcFreeJob -Cfg $Cfg -Kind $kind -Name $name -CmdId $Id -By 'app'
                if ($vault -and $j.result -ne 'refused') { Set-HcObsidianSkip -Kind $kind -Name $name -Skip $true }
                return @{ done = $false }
            }
            $k = Set-HcKeep -Cfg $Cfg -Kind $kind -Name $name
            if ($k.ok) { Set-HcObsidianSkip -Kind $kind -Name $name -Skip $false }
            return @{ done = $true; ok = $k.ok; data = [ordered]@{ folder = $kind; name = $name; kept = $k.ok }; error = $(if ($k.ok) { '' } else { $k.output }) }
        }
        'free' {
            $kind = ([string](Get-HcBridgeArg $A 'folder' 'files')).ToLowerInvariant(); $name = [string](Get-HcBridgeArg $A 'name' '')
            $vault = $false
            if ($Cfg.folder_paths[$kind]) { $vault = [System.IO.Directory]::Exists((Join-Path (Join-HcRel ([string]$Cfg.folder_paths[$kind]) $name) '.obsidian')) }
            $j = Start-HcFreeJob -Cfg $Cfg -Kind $kind -Name $name -CmdId $Id -By 'app'
            if ($vault -and $j.result -ne 'refused') { Set-HcObsidianSkip -Kind $kind -Name $name -Skip $true }
            return @{ done = $false }
        }
        'open' { return (Start-HcOpen -Cfg $Cfg -CmdId $Id -A $A) }
        'reveal' {
            $kind = ([string](Get-HcBridgeArg $A 'folder' 'files')).ToLowerInvariant(); $rel = Get-HcSafeRel ([string](Get-HcBridgeArg $A 'path' '')) -AllowEmpty
            $root = [string]$Cfg.folder_paths[$kind]
            if (-not $root -or $null -eq $rel) { return @{ done = $true; ok = $false; error = 'That is not on this PC.' } }
            $p = Join-HcRel $root $rel
            if (-not (Test-HcPathExists $p)) {
                $c = Join-HcRel (Join-Path $script:HcPaths.CacheDir $kind) $rel
                if (Test-HcPathExists $c) { $p = $c } else { return @{ done = $true; ok = $false; error = 'That file is only in the cloud (not on this PC).' } }
            }
            if ($rel) { Start-HcLocal -Verb 'reveal' -Target $p } else { Start-HcLocal -Verb 'folder' -Target $p }
            return @{ done = $true; ok = $true; data = [ordered]@{ shown = $p } }
        }
        'upload' { return (Start-HcUploadCmd -Cfg $Cfg -CmdId $Id -A $A) }
        'queue' { return @{ done = $true; ok = $true; data = (Get-HcQueueSummary -WithItems) } }
        'retry' {
            $q = Get-HcQueue
            $n = 0
            foreach ($it in $q.items) { if ($it.state -eq 'failed' -or [double]$it.next_at -gt 0) { $it.state = 'pending'; $it.next_at = [double]0; $it.attempts = [int64]0; $n++ } }
            foreach ($d in (Get-HcDownloads)) { $d.next_at = [double]0 }
            Save-HcQueue
            return @{ done = $true; ok = $true; data = [ordered]@{ retried = $n } }
        }
        'obsidian' { return @{ done = $true; ok = $true; data = $script:Hc.cloud.obsidian } }
    }
    return @{ done = $true; ok = $false; error = ('This Home Cloud agent does not know the request "{0}" (it may need an update).' -f (Limit-HcText $Action 40)) }
}

function Invoke-HcBridgeStep {
    <# picks up the app's requests (state\cmd\<id>.json; the file is deleted when taken) and answers the quick ones #>
    param($Cfg)
    $dir = $script:HcPaths.CmdDir
    if (-not [System.IO.Directory]::Exists($dir)) { [void][System.IO.Directory]::CreateDirectory($dir); return }
    foreach ($f in @([System.IO.Directory]::GetFiles($dir, '*.json'))) {
        $fn = [System.IO.Path]::GetFileName($f)
        if (-not $fn.EndsWith('.json', [StringComparison]::OrdinalIgnoreCase)) { continue }     # e.g. "<id>.json.tmp" being written
        if ($fn.EndsWith('.result.json') -or $fn.EndsWith('.progress.json')) {
            # answers the app never collected (it was closed): tidy up after an hour
            try { if (([DateTime]::UtcNow - [System.IO.File]::GetLastWriteTimeUtc($f)).TotalSeconds -gt 3600) { [System.IO.File]::Delete($f) } } catch { }
            continue
        }
        $id = $fn.Substring(0, $fn.Length - 5)
        if ($script:Hc.cloud.cmds.ContainsKey($id)) { continue }
        $req = Read-HcJsonFile $f
        try { [System.IO.File]::Delete($f) } catch { continue }
        if ($id -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$') { Write-HcLog ('Ignored a request file with a strange name: ' + (Limit-HcText $fn 80)) 'WARN'; continue }
        if (-not $req) { Write-HcCmdResult -Id $id -Ok $false -ErrorText 'The request could not be read.'; continue }
        $action = [string]$req['action']
        if ($action -notmatch '^[a-z][a-z0-9-]{0,31}$') { Write-HcCmdResult -Id $id -Ok $false -ErrorText 'That is not a valid request.'; continue }
        $at = [double]0
        try { $at = [double]$req['at'] } catch { }
        if ($at -gt 0 -and ((Get-HcUnixReal) - $at) -gt $script:HcCmdMaxAgeS) { Write-HcCmdResult -Id $id -Ok $false -ErrorText 'The request is too old.'; continue }
        $script:Hc.cloud.cmds[$id] = $action
        Write-HcLog ('Request from the app: {0} ({1})' -f $action, $id)
        $r = $null
        try { $r = Invoke-HcBridgeCommand -Cfg $Cfg -Id $id -Action $action -A $req['args'] }
        catch { $r = @{ done = $true; ok = $false; error = ('Home Cloud could not do that: ' + (Get-HcShortError $_)) } }
        if ($r.done) { Write-HcCmdResult -Id $id -Ok ([bool]$r.ok) -Data $r.data -ErrorText ([string]$r.error) }
    }
}

function Get-HcNotifications {
    <# what the app pops up: the hub's messages, this agent's own notes and "Home Cloud needs you" #>
    $cl = $script:Hc.cloud
    $out = New-Object System.Collections.Generic.List[object]
    foreach ($n in @($cl.hub_notify)) { $out.Add($n) }
    $cut = (Get-HcUnixReal) - 3600
    foreach ($n in $cl.notes) { if ([double]$n.at -ge $cut) { $out.Add([ordered]@{ id = $n.id; title = $n.title; text = $n.text; url = $n.url }) } }
    if ($script:Hc.computed -and $script:Hc.computed.state -eq 'needs_you') {
        $d = [string]$script:Hc.computed.detail
        $out.Add([ordered]@{ id = ('need-' + (Get-HcSha256Hex (Get-HcUtf8Bytes $d)).Substring(0, 12)); title = 'Home Cloud needs you'; text = (Limit-HcText $d 255); url = '#home' })
    }
    return , ($out.ToArray())
}

function Get-HcCloudReport {
    <# the v2 part of the hub report and of status.json: keep lists, the upload queue and the cloud-drive state #>
    param($Cfg)
    $cl = $script:Hc.cloud
    $lay = [ordered]@{}
    foreach ($k in @($cl.layout.Keys)) { $lay[$k] = [string]$cl.layout[$k].state }
    $jobs = @()
    $cut = (Get-HcUnixReal) - 3600
    foreach ($j in $cl.jobs) {
        if ($j.result -and [double]$j.finished -lt $cut) { continue }
        $jobs += [ordered]@{ folder = $j.kind; name = $j.name; action = 'free'; phase = $j.phase; reason = $j.reason; by = $j.by }
    }
    return [ordered]@{
        keep  = (Get-HcKeepReport $Cfg)
        queue = (Get-HcQueueSummary)
        cloud = [ordered]@{
            layout   = $lay
            home     = [ordered]@{ path = [string]$cl.home.path; state = [string]$cl.home.state; note = [string]$cl.home.note }
            jobs     = $jobs
            fetching = [int64]@($cl.downloads | Where-Object { $null -ne $_ }).Count
            obsidian = [ordered]@{ installed = [bool]$cl.obsidian.installed; vaults = @($cl.obsidian.vaults | ForEach-Object { [ordered]@{ folder = $_.folder; name = $_.name; kept = [bool]$_.kept } }) }
            app      = (Get-HcAppInfo)
        }
    }
}

function New-HcBridgeStatus {
    <# state\status.json for the desktop app (H13): written every 2 s; "at" is the real clock (the app calls it fresh
       for 30 s) #>
    $cfg = $script:Hc.cfg
    $c = $script:Hc.computed
    $mem = $script:Hc.mem
    $state = 'error'; $text = [string]$script:Hc.config_error
    if ($c) { $state = [string]$c.state; $text = [string]$c.detail }
    $prog = $null
    if ($script:Hc.progress) { $prog = $script:Hc.progress.total }
    $snap = $script:Hc.snap
    # the tray view the agent's own icon would show (U14 takes top-level "icon" + "tooltip" as they are)
    $view = Get-HcTrayView -State $state -Detail $text -Progress $script:Hc.progress -ServerConnected ([bool]($snap -and $snap.server_connected))
    $o = [ordered]@{
        schema           = 1
        at               = (Get-HcUnixReal)
        pid              = $PID
        agent_version    = $script:AgentVersion
        state            = $state
        text             = $text
        detail           = $text
        icon             = [string]$view.icon
        tooltip          = [string]$view.tooltip
        since            = [int64]$mem.since
        paused           = [bool]($snap -and $snap.server_paused)
        server_connected = [bool]($snap -and $snap.server_connected)
        hub              = [ordered]@{ online = ([int64]$mem.hub_fail_since -eq 0 -and [int64]$mem.hub_ok_at -gt 0); error = [string]$mem.hub_last_error; ok_at = [int64]$mem.hub_ok_at }
        open_questions   = [int64]$mem.open_questions
        progress         = $prog
        notifications    = (Get-HcNotifications)
        folders          = [ordered]@{}
    }
    if ($cfg) {
        foreach ($k in @('files', 'apps')) { if ($cfg.folder_paths[$k]) { $o.folders[$k] = [string]$cfg.folder_paths[$k] } }
        $rep = Get-HcCloudReport $cfg
        foreach ($k in @($rep.Keys)) { $o[$k] = $rep[$k] }
    }
    return $o
}

function Write-HcStatusFile {
    try { Write-HcJsonFile -Path $script:HcPaths.StatusJson -Object (New-HcBridgeStatus) }
    catch { Write-HcLogLimited 'status-json' ('Could not write status.json: ' + (Get-HcShortError $_)) }
}

function New-HcCloudState {
    return @{
        templates = @{}; layout = @{}; matchers = @{}; freeing = @{ apps = @{}; files = @{} }
        jobs = (New-Object System.Collections.Generic.List[object])          # free-up jobs (H12.4)
        waits = (New-Object System.Collections.Generic.List[object])         # "open in Obsidian" of a vault on its way
        copies = (New-Object System.Collections.Generic.List[object])        # copies of the app's "upload" requests
        renames = (New-Object System.Collections.Generic.List[object])       # keep lines of entries renamed in the cloud
        cmds = @{}                                                            # app request id -> action (in progress)
        queue = $null; downloads = $null; cache = $null; hashers = @{}
        hub_notify = @(); notes = (New-Object System.Collections.Generic.List[object])
        home = @{ path = ''; state = ''; note = '' }
        obsidian = @{ installed = $false; vaults = @() }
        store = $null; keep_sent = ''; keep_sent_at = [double]0
        rate = (New-Object System.Collections.Generic.List[object])
    }
}

function Invoke-HcCloudWork {
    <# one loop turn of the background jobs: free up, Obsidian waits, copies, downloads, the upload queue #>
    param($Cfg, [double]$BudgetS)
    $cl = $script:Hc.cloud
    $until = (Get-HcMonoSeconds) + $BudgetS
    foreach ($j in @($cl.jobs.ToArray())) { if (-not $j.result) { [void](Invoke-HcSafely ('free up ' + $j.name) { Step-HcFreeJob -Cfg $Cfg -Job $j }) } }
    [void](Invoke-HcSafely 'remote runs' { Step-HcRunJobs })            # 2.0.12
    [void](Invoke-HcSafely 'pull order' { Step-HcPullOrder -Cfg $Cfg })  # 2.0.13
    if ($cl.renames.Count -gt 0) { [void](Invoke-HcSafely 'renames' { Step-HcRenames -Cfg $Cfg }) }
    [void](Invoke-HcSafely 'obsidian waits' { Step-HcWaits })
    [void](Invoke-HcSafely 'copies' { Step-HcCopies -Until $until })
    [void](Invoke-HcSafely 'downloads' { Step-HcDownloads -Cfg $Cfg -Until $until })
    [void](Invoke-HcSafely 'upload queue' { Step-HcQueue -Cfg $Cfg -Until $until })
}

function Step-HcPullOrder {
    <# 2.0.13 (the owner, 2026-12-14: Reverse Trading updates sync first): this PC's Syncthing takes the smallest
       waiting files of the Apps folder (and an "rt" folder) first, so app code goes ahead of music, books and
       pictures. Same as asus. Checked at start and then hourly; only the folder's "order" field is changed. #>
    param($Cfg)
    if ($script:HcOnceRun) { return }
    $now = Get-HcMonoSeconds
    if ($null -ne $script:Hc.order_next -and $now -lt [double]$script:Hc.order_next) { return }
    $script:Hc.order_next = $now + 300
    $cf = Invoke-HcSt -Cfg $Cfg -Path '/rest/config/folders' -TimeoutMs 5000
    if (-not $cf.ok -or $null -eq $cf.data) { return }
    foreach ($fo in @($cf.data)) {
        if (-not ($fo -is [System.Collections.IDictionary])) { continue }
        $id = [string]$fo['id']
        if ($script:HcPullOrderFolders -notcontains $id -or [string]$fo['order'] -eq 'smallestFirst') { continue }
        $p = Invoke-HcSt -Cfg $Cfg -Path ('/rest/config/folders/' + (Get-HcEsc $id)) -Method PATCH -BodyObject @{ order = 'smallestFirst' } -TimeoutMs 15000
        if ($p.ok) { Write-HcLog ("Folder '{0}' now takes the smallest waiting files first (app code before big files)" -f $id) }
        else { Write-HcLog ("Could not set the pull order of folder '{0}' (HTTP {1}); tried again later" -f $id, $p.status) 'WARN'; return }
    }
    $script:Hc.order_next = $now + 3600
}

function Test-HcCloudBusy {
    <#
        true when cloud work is DUE now (the loop then turns every 20 ms instead of 250 ms). Review 2026-12-10: work
        that waits - a free-up job until its next step, a download or an upload in backoff, an Obsidian vault that
        Syncthing has not brought yet - does not count, so the loop does not spin for up to an hour.
    #>
    $cl = $script:Hc.cloud
    $mono = Get-HcMonoSeconds
    if (@($cl.jobs | Where-Object { -not $_.result -and $mono -ge [double]$_.next }).Count -gt 0) { return $true }
    if ($cl.copies.Count -gt 0) { return $true }
    $now = Get-HcUnixReal
    if (@((Get-HcDownloads).ToArray() | Where-Object { [double]$_.next_at -le $now }).Count -gt 0) { return $true }
    if (@((Get-HcQueue).items | Where-Object { $_.state -ne 'failed' -and [double]$_.next_at -le $now }).Count -gt 0) { return $true }
    return $false
}

function Test-HcCloudPending {
    <# true while any cloud work is unfinished, due or not (-Once keeps going until it is done or its time is up) #>
    $cl = $script:Hc.cloud
    if (Test-HcCloudBusy) { return $true }
    if (@($cl.jobs | Where-Object { -not $_.result }).Count -gt 0) { return $true }
    if ($cl.waits.Count -gt 0 -or (Get-HcDownloads).Count -gt 0) { return $true }
    if ($script:Hc.run_jobs -and @($script:Hc.run_jobs | Where-Object { -not $_.result }).Count -gt 0) { return $true }   # 2.0.12
    return $false
}

function Invoke-HcActionKeep {
    <#
        The hub's "keep" action (U12 clouddrive.request_keep): args {folder, name, keep: true|false, request_id?,
        rename_from?}. keep:true adds the name to this PC's keep list (Syncthing downloads it); rename_from = the old
        name of an entry renamed in the cloud (its line goes once the old copy is gone here). keep:false starts "free up
        space": the result is posted when that has finished (@{ job } tells Invoke-HcActions to wait for it).
    #>
    param($Cfg, $A)
    $kind = ([string](Get-HcBridgeArg $A 'folder' 'files')).ToLowerInvariant(); $name = [string](Get-HcBridgeArg $A 'name' '')
    $kv = Get-HcBridgeArg $A 'keep' $true
    $root = [string]$Cfg.folder_paths[$kind]
    if ($kv -eq $false -or [string]$kv -eq 'false') {
        $vault = $false
        if ($root -and (Test-HcKeepName $name)) { $vault = [System.IO.Directory]::Exists((Join-Path (Join-Path $root $name) '.obsidian')) }
        $j = Start-HcFreeJob -Cfg $Cfg -Kind $kind -Name $name -By 'hub'
        if ($j.result -eq 'refused') { return @{ ok = $false; output = $j.reason } }
        if ($vault) { Set-HcObsidianSkip -Kind $kind -Name $name -Skip $true }
        if ($j.result -eq 'done') { return @{ ok = $true; output = $j.reason } }
        return @{ ok = $true; job = $j; output = ('freeing up {0}' -f $name) }
    }
    $k = Set-HcKeep -Cfg $Cfg -Kind $kind -Name $name
    if ($k.ok) { Set-HcObsidianSkip -Kind $kind -Name $name -Skip $false }
    $rf = [string](Get-HcBridgeArg $A 'rename_from' '')
    if ($k.ok -and $rf -and (Test-HcKeepName $rf) -and -not [string]::Equals($rf, $name, [StringComparison]::OrdinalIgnoreCase)) {
        # renamed in the cloud: Syncthing removes the old name here; its keep line goes once that has happened
        $script:Hc.cloud.renames.Add(@{ kind = $kind; name = $rf; until = (Get-HcMonoSeconds) + 86400 })
        Write-HcLog ('{0}: {1} was renamed to {2} in the cloud; {2} is kept here now' -f $kind, $rf, $name)
    }
    return @{ ok = [bool]$k.ok; output = [string]$k.output }
}

function Step-HcRenames {
    <# drops the keep line of an entry renamed in the cloud once its old copy has left this PC #>
    param($Cfg)
    $rn = $script:Hc.cloud.renames
    foreach ($x in @($rn.ToArray())) {
        $root = [string]$Cfg.folder_paths[$x.kind]
        if (-not $root) { $rn.Remove($x); continue }
        if (-not (Test-HcPathExists (Join-Path $root $x.name))) {
            $rn.Remove($x)
            if (Test-HcKeptName -Folder $root -Name $x.name) {
                [void](Set-HcKeep -Cfg $Cfg -Kind $x.kind -Name $x.name -Remove)
                Write-HcLog ('{0}: {1} is gone after the rename; its keep line was removed' -f $x.kind, $x.name)
            }
        } elseif ((Get-HcMonoSeconds) -gt [double]$x.until) { $rn.Remove($x) }
    }
}

# ------------------------------------------------------------------------------------------------ runtime cycles

function Initialize-HcRuntime {
    param([switch]$NoSyncthingStart)
    $script:Hc = @{
        cfg = $null; config_error = ''; mem = (Read-HcMemory); keeper = (New-HcKeeper -Disabled:$NoSyncthingStart)
        snap = $null; computed = $null; last_saved = ''; action_cache = [ordered]@{}; update_ready = $false
        v1_layout = $false
        logged_state = ''; status_seq = 0
        samples = (New-Object System.Collections.Generic.List[object]); progress = $null
        upload_tracker = (New-HcUploadTracker); upload_note = $null
        peaks = (New-HcSampleMap)                    # batch percent per side / folder (Get-HcBatchPct)
        engines = @(); engines_key = ''              # full trading engines on this PC (Get-HcLocalEngines)
        ro_since = (New-HcSampleMap)                 # receive-only folder id -> since when it is settled and clean
        ro_reverted = (New-HcSampleMap)              # folder id -> changes undone from the tray ("server copy wins")
        ro_files = (New-HcSampleMap)                 # folder id -> @{ at; files } (local changes, for the tray review)
        ro_seen = (New-HcSampleMap)                  # 2.0.12: folder id -> a review was due once (stays until it is clean)
        remote_ok = $false                           # 2.0.12: the hub's latest reply allows remote access
        run_jobs = (New-Object System.Collections.Generic.List[object])   # 2.0.12: remote "run" commands
        autostarts = ''                              # money-8: parked autostarts ('' = none parked), for the report
        cloud = (New-HcCloudState)                   # v2: keep lists, free-up jobs, cache, upload queue, the desktop app
        force_state = $false                         # v2: a bridge request changed Syncthing: refresh the state now
    }
    return (Update-HcConfig)
}

function Update-HcConfig {
    try {
        $cfg = Read-HcClientConfig $script:HcPaths.ClientJson
        $script:HcApiKey = Read-HcApiKey
        $script:Hc.cfg = $cfg
        $script:Hc.config_error = ''
        return $true
    } catch {
        $script:Hc.config_error = 'Home Cloud is not set up on this PC: ' + (Get-HcShortError $_) + ' (run the join line)'
        return $false
    }
}

function Update-HcStatusCycle {
    $now = Get-HcNow
    $snap = Get-HcSyncthingSnapshot -Cfg $script:Hc.cfg
    $snap.local_engines = @($script:Hc.engines)
    $script:Hc.snap = $snap
    if ($snap.running) { Set-HcKeeperHealthy $script:Hc.keeper }
    Update-HcServerObservation -Mem $script:Hc.mem -Snap $snap -Now $now
    Update-HcComputed -Now $now
    Update-HcProgressState -Snap $snap
}

function Update-HcEngines {
    <# runs the engine probe and logs every change (found / gone) #>
    $e = @(Get-HcLocalEngines)
    $script:Hc.engines = $e
    $key = (@($e | ForEach-Object { '{0}:{1}' -f $_.kind, $_.port }) -join ',')
    if ($key -ne $script:Hc.engines_key) {
        if ($key) { Write-HcLog ('ALARM: ' + (Get-HcEngineAlarm $e)) 'ERROR' }
        elseif ($script:Hc.engines_key) { Write-HcLog 'The full trading engine on this PC is gone' }
        $script:Hc.engines_key = $key
    }
}

function Send-HcReview {
    <# spec 3.6 result to the hub: POST api/pair/review {device_id, folder, result, files} #>
    param($Cfg, [string]$Folder, [string]$Result, [int64]$Files = 0)
    $body = [ordered]@{ device_id = [string]$Cfg.device_id; folder = $Folder; result = $Result; files = [int64]$Files }
    $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $body))
    $r = Invoke-HcHubHttp -Cfg $Cfg -Method POST -Path 'api/pair/review' -Body $bytes -TimeoutMs 15000
    Write-HcLog ('Review of {0} sent to the hub: {1} (HTTP {2}{3})' -f $Folder, $Result, $r.status, $(if ($r.error) { ', ' + $r.error } else { '' }))
    return $r
}

function Set-HcFolderSendReceive {
    param($Cfg, [string]$Folder)
    return (Invoke-HcSt -Cfg $Cfg -Path ('/rest/config/folders/' + (Get-HcEsc $Folder)) -Method PATCH -BodyObject @{ type = 'sendreceive' } -TimeoutMs 15000)
}

function Invoke-HcReceiveOnlyStep {
    <#
        spec 3.6 after the join window: a receive-only folder whose first sync is done and that has no local change for
        30 s in a row becomes send-receive by itself (nothing on this PC can be lost by that), and the hub is told
        ("clean", or "server-wins" after the owner undid the changes from the tray). Folders with local changes wait
        for the owner (state needs_you, tray menu "Review changes"); their file list is read for that menu.
        Emits the ids switched (callers wrap the call in @()).
    #>
    param($Cfg, $Snap, [double]$Clock)
    $switched = New-Object System.Collections.Generic.List[string]
    if ($null -eq $Cfg -or $null -eq $Snap -or -not $Snap.running -or $Snap.rest_error) { return }
    $seen = New-HcSampleMap
    foreach ($f in @($Snap.folders)) {
        if ($null -eq $f -or [string]$f.folder_type -ne 'receiveonly') { continue }
        $id = [string]$f.id
        $seen[$id] = $true
        $settled = Test-HcRoSettled $f $Snap
        if ($settled -and [int64]$f.ro_changed -gt 0) {
            $c = $script:Hc.ro_files[$id]
            if ($null -eq $c -or ($Clock - [double]$c.at) -ge 60 -or $Clock -lt [double]$c.at) {
                $lc = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/localchanged?folder={0}&page=1&perpage={1}' -f (Get-HcEsc $id), $script:HcReviewFilesMax) -TimeoutMs 15000
                $files = New-Object System.Collections.Generic.List[object]
                if ($lc.ok -and $lc.data -is [System.Collections.IDictionary]) {
                    foreach ($x in @($lc.data['files'])) {
                        if ($x -is [System.Collections.IDictionary]) { $files.Add(@{ name = [string]$x['name']; deleted = [bool]$x['deleted'] }) }
                    }
                }
                $script:Hc.ro_files[$id] = @{ at = $Clock; files = $files.ToArray() }
            }
        }
        if (-not $settled -or [int64]$f.ro_changed -gt 0) { $script:Hc.ro_since.Remove($id); continue }
        if (-not $script:Hc.ro_since.ContainsKey($id)) { $script:Hc.ro_since[$id] = $Clock; continue }
        $since = [double]$script:Hc.ro_since[$id]
        if ($Clock -lt $since) { $script:Hc.ro_since[$id] = $Clock; continue }
        if (($Clock - $since) -lt $script:HcRoSettleS) { continue }
        $r = Set-HcFolderSendReceive -Cfg $Cfg -Folder $id
        if (-not $r.ok) { Write-HcLogLimited ('ro-switch:' + $id) ('Could not switch {0} to send-receive: {1}' -f $f.label, $r.error); continue }
        $result = 'clean'; $n = [int64]0
        if ($script:Hc.ro_reverted.ContainsKey($id)) { $result = 'server-wins'; $n = [int64]$script:Hc.ro_reverted[$id]; $script:Hc.ro_reverted.Remove($id) }
        $script:Hc.ro_since.Remove($id)
        $script:Hc.ro_files.Remove($id)
        Write-HcLog ('{0}: first sync done and nothing on this PC differs from the server; it now sends and receives ({1})' -f $f.label, $result)
        [void](Send-HcReview -Cfg $Cfg -Folder $id -Result $result -Files $n)
        $switched.Add($id)
    }
    foreach ($k in @($script:Hc.ro_since.Keys)) { if (-not $seen.ContainsKey([string]$k)) { $script:Hc.ro_since.Remove($k) } }
    foreach ($k in @($script:Hc.ro_files.Keys)) { if (-not $seen.ContainsKey([string]$k)) { $script:Hc.ro_files.Remove($k) } }
    return $switched.ToArray()
}

function Invoke-HcReviewCommand {
    <#
        The owner's answer from the tray review (spec 3.6): 'M' keep mine = the folder becomes send-receive now (this
        PC's files are sent; where the server also changed a file both copies are kept); 'S' server copy wins =
        Syncthing undoes the local changes (revert) and the folder switches by itself once it is clean again.
        Returns @{ ok; output }.
    #>
    param($Cfg, [string]$Folder, [string]$Choice)
    $snap = $script:Hc.snap
    $f = $null
    if ($snap) { foreach ($x in @($snap.folders)) { if ($x -and [string]$x.id -ceq $Folder) { $f = $x } } }
    if ($null -eq $f -or [string]$f.folder_type -ne 'receiveonly') { return @{ ok = $false; output = ("'{0}' is not a receive-only folder" -f (Limit-HcText $Folder 80)) } }
    $n = [int64]$f.ro_changed
    if ($Choice -ceq 'M') {
        $r = Set-HcFolderSendReceive -Cfg $Cfg -Folder $Folder
        if (-not $r.ok) { return @{ ok = $false; output = ('Syncthing refused: ' + $r.error) } }
        $script:Hc.ro_since.Remove($Folder); $script:Hc.ro_files.Remove($Folder)
        Write-HcLog ('Review of {0}: keep mine ({1} sent to the server)' -f $f.label, (Format-HcCount $n 'change' 'changes'))
        [void](Send-HcReview -Cfg $Cfg -Folder $Folder -Result 'mine-win' -Files $n)
        return @{ ok = $true; output = 'kept this PC''s files; the folder now sends and receives' }
    }
    if ($Choice -ceq 'S') {
        $r = Invoke-HcSt -Cfg $Cfg -Path ('/rest/db/revert?folder=' + (Get-HcEsc $Folder)) -Method POST -TimeoutMs 60000
        if (-not $r.ok) { return @{ ok = $false; output = ('Syncthing refused the revert: ' + $r.error) } }
        $script:Hc.ro_reverted[$Folder] = $n
        $script:Hc.ro_files.Remove($Folder)
        Write-HcLog ('Review of {0}: server copy wins ({1} undone; Syncthing keeps them in .stversions)' -f $f.label, (Format-HcCount $n 'change' 'changes'))
        return @{ ok = $true; output = 'the server copy is being restored; the folder sends and receives once that is done' }
    }
    return @{ ok = $false; output = 'answer must be M or S' }
}

function Update-HcProgressState {
    <# H11: adds a progress sample, recomputes the progress and follows large uploads (balloon when they finish). #>
    param($Snap)
    Add-HcProgressSample -Samples $script:Hc.samples -Snap $Snap -T (Get-HcMonoSeconds)
    $p = New-HcProgress -Snap $Snap -Samples $script:Hc.samples -Peaks $script:Hc.peaks
    $script:Hc.progress = $p
    $note = Update-HcUploadTracker -Tracker $script:Hc.upload_tracker -Progress $p -Connected ([bool]$Snap.server_connected)
    if ($note) { $script:Hc.upload_note = $note }
}

function Send-HcUploadFinished {
    <# Logs a finished large upload and (tray mode) queues the one "Upload finished" balloon. #>
    param($Shared)
    $n = $script:Hc.upload_note
    if (-not $n) { return }
    $script:Hc.upload_note = $null
    Write-HcLog ('Upload finished - everything is on the server ({0}, {1})' -f (Format-HcCount $n.items 'file' 'files'), (Format-HcBytes $n.bytes))
    if ($script:Hc.cloud) {
        # v2: the desktop app pops it up (its tray replaces the agent's while it runs)
        $script:Hc.cloud.notes.Add(@{ id = ('upload-finished-{0}' -f (Get-HcNow)); title = 'Home Cloud'; text = 'Upload finished - everything is on the server'; url = '#files'; at = (Get-HcUnixReal) })
        while ($script:Hc.cloud.notes.Count -gt 20) { $script:Hc.cloud.notes.RemoveAt(0) }
    }
    if ($Shared -and $Shared.HasTray) {
        $url = ''
        if ($script:Hc.cfg) { $url = [string]$script:Hc.cfg.hub }
        $Shared.Balloons.Enqueue(@{ id = ('upload-finished-{0}' -f (Get-HcNow)); title = 'Home Cloud'
                text = 'Upload finished - everything is on the server'; url = $url })
    }
}

function Update-HcComputed {
    param([int64]$Now)
    $c = Get-HcComputedState -Snap $script:Hc.snap -Mem $script:Hc.mem -Now $Now -Keeper $script:Hc.keeper -Cfg $script:Hc.cfg
    Update-HcStateSince -Mem $script:Hc.mem -State $c.state -Detail $c.detail -Now $Now
    $script:Hc.computed = $c
    $key = $c.state + '|' + $c.detail
    if ($script:Hc.logged_state -ne $key) {
        $script:Hc.logged_state = $key
        Write-HcLog ('State: {0} - {1}' -f $c.state, $c.detail)
    }
}

function Set-HcHubNotify {
    <# the hub's current messages for the desktop app (status.json "notifications"; the app shows each id once) #>
    param($Notify, [string]$DefaultUrl)
    if (-not $script:Hc.cloud) { return }
    $list = @()
    foreach ($n in @($Notify)) {
        if (-not ($n -is [System.Collections.IDictionary])) { continue }
        $id = [string]$n['id']
        if (-not $id -or $id.Length -gt 200) { continue }
        $title = Limit-HcText ([string]$n['title']) 63
        if (-not $title) { $title = 'Home Cloud' }
        $text = Limit-HcText ([string]$n['text']) 255
        if (-not $text) { $text = $title }
        $url = [string]$n['url']
        if ($url -notmatch '^https?://[^\s"<>]+$' -and $url -notmatch '^#[A-Za-z0-9_/-]{0,60}$') { $url = $DefaultUrl }
        $list += [ordered]@{ id = $id; title = $title; text = $text; url = $url }
        if ($list.Count -ge 20) { break }
    }
    $script:Hc.cloud.hub_notify = $list
}

function Send-HcKeepReport {
    <# POST api/cloud/keep/report {device_id, keep} when the keep lists changed (or every 10 minutes) #>
    param($Cfg, $Keep)
    $cl = $script:Hc.cloud
    $body = [ordered]@{ device_id = [string]$Cfg.device_id; keep = $Keep }
    $bytes = Get-HcUtf8Bytes (ConvertTo-HcJson $body)
    $key = Get-HcSha256Hex $bytes
    if ($cl.keep_sent -eq $key -and ((Get-HcMonoSeconds) - [double]$cl.keep_sent_at) -lt 600) { return }
    $r = Invoke-HcHubHttp -Cfg $Cfg -Method POST -Path 'api/cloud/keep/report' -Body $bytes -TimeoutMs 30000
    if ($r.status -eq 200) { $cl.keep_sent = $key; $cl.keep_sent_at = Get-HcMonoSeconds }
    else { Write-HcLogLimited 'keep-report' ('The keep lists could not be sent to the hub: ' + (Get-HcHttpError $r)) }
}

function Invoke-HcReportCycle {
    <# Sends the report, applies the reply (notify, actions, update) and recomputes the state. #>
    param($Shared = $null)
    $cfg = $script:Hc.cfg
    $mem = $script:Hc.mem
    $now = Get-HcNow
    $out = @{ report = $null; reply = $null; notified = @(); actions = @(); update = [ordered]@{ result = 'none'; reason = ''; version = '' } }
    $report = New-HcReport -Cfg $cfg -Snap $script:Hc.snap -Computed $script:Hc.computed -Now $now -Since $mem.since -DiskFree (Get-HcDiskFree $cfg) -Progress $script:Hc.progress
    if ($script:Hc.autostarts) { $report['autostarts'] = [string]$script:Hc.autostarts }   # money-8 (extra field)
    if ($script:HcAppStatus) { $report['app'] = [string]$script:HcAppStatus }               # 1.0.1 (extra field)
    # v2 (H13): the keep lists, the upload queue and the cloud-drive state (extra fields the hub keeps)
    $v2 = Invoke-HcSafely 'cloud report' { Get-HcCloudReport $cfg }
    if ($v2 -is [System.Collections.IDictionary]) { foreach ($k in @('keep', 'queue', 'cloud')) { $report[$k] = $v2[$k] } }
    # 2.0.12: the folders waiting for "Review changes on this PC" and their file names, so the hub's card (and the
    # app's buttons) show what the review is about
    $rvl = @()
    foreach ($rv in @(Get-HcRoReview $script:Hc.snap)) {
        $c = $null
        if ($script:Hc.ro_files) { $c = $script:Hc.ro_files[[string]$rv.id] }
        $fl = @()
        if ($c) { foreach ($x in @($c.files)) { if ($x) { $fl += [ordered]@{ name = (Limit-HcText ([string]$x.name) 200); deleted = [bool]$x.deleted } } } }
        $rvl += [ordered]@{ id = [string]$rv.id; label = [string]$rv.label; changes = [int64]$rv.changes; files = @($fl | Select-Object -First 15) }
    }
    $report['review'] = @($rvl)
    $out.report = $report
    $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $report))
    if ($bytes.Length -gt $script:HcReportSoftMax -and $report.Contains('keep')) {
        # long keep lists would make the report too big for the hub (64 KiB): they go on their own (U12
        # /api/cloud/keep/report); the report then carries an empty "keep" (the hub changes nothing for it)
        [void](Invoke-HcSafely 'keep report' { Send-HcKeepReport -Cfg $cfg -Keep $report['keep'] })
        $report['keep'] = [ordered]@{}
        $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $report))
    }
    $resp = Invoke-HcHubHttp -Cfg $cfg -Method POST -Path 'api/agent/report' -Body $bytes -TimeoutMs 10000
    $reply = Read-HcHubReply $resp
    $out.reply = $reply
    $wasJoined = -not $mem.not_joined
    Update-HcHubObservation -Mem $mem -Reply $reply -Now $now
    if ($reply.kind -eq 'fail') { Write-HcLogLimited 'report-fail' ('Report to the hub failed: ' + $reply.error) }
    elseif ($reply.kind -eq 'not_joined' -and $wasJoined) { Write-HcLog 'The hub does not know this device (403 unknown device)' 'WARN' }
    if ($reply.kind -eq 'ok') {
        Set-HcHubNotify -Notify $reply.notify -DefaultUrl ($cfg.hub + '#chat')       # v2: the desktop app's list
        $new = Select-HcNewNotifications -Notify $reply.notify -Mem $mem -DefaultUrl ($cfg.hub + '#chat')
        $ids = New-Object System.Collections.Generic.List[string]
        foreach ($n in $new) {
            $ids.Add($n.id)
            if ($Shared -and $Shared.HasTray) { $Shared.Balloons.Enqueue($n) }
            Write-HcLog ('Message {0}: {1} - {2}' -f $n.id, $n.title, $n.text)
        }
        $out.notified = $ids.ToArray()
        if ($script:Hc.remote_ok -ne $reply.remote_access) {
            Write-HcLog ('Remote access from the hub is now {0}' -f $(if ($reply.remote_access) { 'on' } else { 'off' }))
        }
        $script:Hc.remote_ok = [bool]$reply.remote_access
        if (@($reply.actions).Count -gt 0) { $out.actions = Invoke-HcActions -Actions $reply.actions }
        if ($reply.agent) {
            $out.update = Invoke-HcSelfUpdate -Cfg $cfg -Info $reply.agent -Mem $mem -Now (Get-HcNow)
            if ($out.update.result -eq 'updated') { $script:Hc.update_ready = $true }
        }
    }
    Update-HcComputed -Now (Get-HcNow)
    return $out
}

function Publish-HcStatus {
    param($Shared)
    if (-not $Shared) { return }
    $script:Hc.status_seq++
    $st = @{ seq = $script:Hc.status_seq; state = 'error'; detail = $script:Hc.config_error; open_questions = 0; paused = $false
        hub = ''; files_root = ''; apps_root = ''; server = 'asus'; server_connected = $false; progress = $null }
    if ($script:Hc.cfg) {
        $st.hub = $script:Hc.cfg.hub; $st.files_root = $script:Hc.cfg.files_root; $st.apps_root = $script:Hc.cfg.apps_root
        if ($script:Hc.cfg.server) { $st.server = [string]$script:Hc.cfg.server }
    }
    if ($script:Hc.computed) {
        $st.state = $script:Hc.computed.state; $st.detail = $script:Hc.computed.detail
        $st.open_questions = [int64]$script:Hc.mem.open_questions
        $st.paused = [bool]($script:Hc.snap -and $script:Hc.snap.server_paused)
        $st.server_connected = [bool]($script:Hc.snap -and $script:Hc.snap.server_connected)
        $st.progress = $script:Hc.progress      # a new object every cycle; the UI thread only reads it
    }
    # receive-only folders waiting for the owner (tray menu "Review changes on this PC...")
    $st.ro_review = @()
    if ($script:Hc.snap) {
        $list = @()
        foreach ($rv in @(Get-HcRoReview $script:Hc.snap)) {
            $c = $null
            if ($script:Hc.ro_files) { $c = $script:Hc.ro_files[[string]$rv.id] }
            $files = @()
            if ($c) { $files = @($c.files) }
            $list += @{ id = $rv.id; label = $rv.label; changes = $rv.changes; files = $files }
        }
        $st.ro_review = $list
    }
    $view = Get-HcTrayView -State $st.state -Detail $st.detail -Progress $st.progress -ServerConnected $st.server_connected
    $st.tooltip = $view.tooltip
    $st.icon = $view.icon
    $Shared.Status = $st
}

function Invoke-HcMenuCommand {
    param([string]$Command)
    $cfg = $script:Hc.cfg
    if (-not $cfg) { return }
    $dev = ''
    if ($cfg.server_device_id) { $dev = '?device=' + (Get-HcEsc $cfg.server_device_id) }
    if ($Command.StartsWith('review|')) {
        # 'review|M|<folder id>' (keep mine) or 'review|S|<folder id>' (server copy wins), from the tray review
        $parts = $Command.Split([char[]]@('|'), 3)
        if ($parts.Count -eq 3) {
            $r = Invoke-HcReviewCommand -Cfg $cfg -Folder $parts[2] -Choice $parts[1]
            Write-HcLog ('Menu: Review changes {0} {1} -> {2}' -f $parts[2], $parts[1], $r.output)
        }
        return
    }
    switch ($Command) {
        'scan' { $r = Invoke-HcRescan -Cfg $cfg -Folder ''; Write-HcLog ('Menu: Sync now -> ' + ($r.output -replace "`n", '; ')) }
        'pause' { $r = Invoke-HcSt -Cfg $cfg -Path ('/rest/system/pause' + $dev) -Method POST; Write-HcLog ('Menu: Pause syncing -> ok=' + $r.ok) }
        'resume' { $r = Invoke-HcSt -Cfg $cfg -Path ('/rest/system/resume' + $dev) -Method POST; Write-HcLog ('Menu: Resume syncing -> ok=' + $r.ok) }
        'restart' { $r = Invoke-HcSt -Cfg $cfg -Path '/rest/system/restart' -Method POST; Write-HcLog ('Menu: Restart sync -> ok=' + $r.ok) }
    }
}

function New-HcShared {
    param([bool]$HasTray)
    return [hashtable]::Synchronized(@{
            Stop = $false; QuitRequested = $false; UpdateRestart = $false; HasTray = $HasTray
            Status = $null
            Commands = (New-Object 'System.Collections.Concurrent.ConcurrentQueue[string]')
            Balloons = (New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]')
            LogLock = $script:HcLogLock
        })
}

function Start-HcWorkerLoop {
    <# The agent's work loop: keeper every 10 s, state every 3 s, report every 15 s, menu commands, stop file. #>
    param($Shared, [switch]$NoSyncthingStart)
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    [System.Net.ServicePointManager]::Expect100Continue = $false
    if ($Shared.LogLock) { $script:HcLogLock = $Shared.LogLock }
    [void](Initialize-HcRuntime -NoSyncthingStart:$NoSyncthingStart)
    $script:Hc.mem.pid = [int64]$PID
    $script:Hc.mem.started_at = Get-HcNow
    if ($script:Hc.config_error) { Write-HcLog $script:Hc.config_error 'ERROR' }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $nextKeeper = 0.0; $nextState = 0.0; $nextReport = 0.0; $nextConfig = 60.0; $nextEngines = 5.0; $nextPark = 20.0
    $nextApp = [double]$script:HcAppFirstCheckS
    # v2: the cloud drive and the bridge to the desktop app
    $nextBridge = 0.0; $nextStatusFile = 0.0; $nextKeep = 2.0; $nextHome = 3.0; $nextVault = 15.0; $busy = $false
    while (-not $Shared.Stop) {
        $t = $sw.Elapsed.TotalSeconds
        try {
            if ([System.IO.File]::Exists($script:HcPaths.StopFile)) {
                try { [System.IO.File]::Delete($script:HcPaths.StopFile) } catch { }
                Write-HcLog 'Stop file found - quitting'
                $Shared.QuitRequested = $true
                break
            }
            if (-not $script:Hc.cfg -or $t -ge $nextConfig) {
                $had = [bool]$script:Hc.cfg
                if (-not (Update-HcConfig) -and -not $had) {
                    Publish-HcStatus $Shared
                    Write-HcLogLimited 'cfg' $script:Hc.config_error 'ERROR'
                }
                $nextConfig = $t + 60
                if (-not $script:Hc.cfg) { Start-Sleep -Seconds 1; $nextConfig = $t + 30; continue }
            }
            $cmd = $null
            while ($Shared.Commands.TryDequeue([ref]$cmd)) {
                Invoke-HcMenuCommand $cmd
                $nextState = 0.0
            }
            if ($t -ge $nextKeeper) {
                Invoke-HcKeeperStep -Keeper $script:Hc.keeper -Cfg $script:Hc.cfg -Clock $t
                $nextKeeper = $t + $script:HcKeeperIntervalS
            }
            if ($t -ge $nextEngines) {
                Update-HcEngines
                $nextEngines = $t + $script:HcEngineIntervalS
                $nextState = 0.0
            }
            if ($t -ge $nextPark) {
                Update-HcParkedAutostarts
                $nextPark = $t + $script:HcParkCheckS
            }
            if ($t -ge $nextApp) {
                $nextApp = $t + $script:HcAppCheckS
                [void](Invoke-HcAppStep $script:Hc.cfg)
            }
            if ($t -ge $nextState) {
                Update-HcStatusCycle
                if (@(Invoke-HcReceiveOnlyStep -Cfg $script:Hc.cfg -Snap $script:Hc.snap -Clock $t).Count -gt 0) { Update-HcStatusCycle }
                Publish-HcStatus $Shared
                Send-HcUploadFinished $Shared
                Save-HcMemory $script:Hc.mem
                $nextState = $t + $script:HcStateIntervalS
            }
            if ($t -ge $nextReport) {
                [void](Invoke-HcReportCycle -Shared $Shared)
                Publish-HcStatus $Shared
                Save-HcMemory $script:Hc.mem
                $nextReport = $t + $script:HcReportIntervalS
                if ($script:Hc.update_ready) { $Shared.UpdateRestart = $true; break }
            }
            # ---- v2: the cloud drive (H12) and the desktop app (H13, H14.6)
            $cfg = $script:Hc.cfg
            if ($t -ge $nextBridge) {
                [void](Invoke-HcSafely 'app requests' { Invoke-HcBridgeStep -Cfg $cfg })
                $nextBridge = $t + 0.5
            }
            if ($t -ge $nextKeep) {
                Invoke-HcKeepPass -Cfg $cfg
                $nextKeep = $t + $script:HcKeepIntervalS
            }
            if ($t -ge $nextHome) {
                $h = Invoke-HcSafely 'Home Cloud folder' { Invoke-HcHomeFolder -Cfg $cfg }
                if ($h -is [hashtable]) { $script:Hc.cloud.home = $h }
                $nextHome = $t + $script:HcHomeCheckS
                if ($h -is [hashtable] -and $h.state -eq 'waiting') { $nextHome = $t + 15 }
            }
            if ($t -ge $nextVault) {
                [void](Invoke-HcSafely 'Obsidian' { Update-HcObsidian -Cfg $cfg })
                $nextVault = $t + $script:HcVaultCheckS
            }
            Invoke-HcCloudWork -Cfg $cfg -BudgetS $script:HcTransferBudgetS
            if ($script:Hc.force_state) { $script:Hc.force_state = $false; $nextState = 0.0 }
            $t2 = $sw.Elapsed.TotalSeconds
            if ($t2 -ge $nextStatusFile) {
                Write-HcStatusFile
                $nextStatusFile = $t2 + $script:HcStatusFileS
            }
            $busy = [bool](Invoke-HcSafely 'busy' { Test-HcCloudBusy })
        } catch {
            Write-HcLogLimited ('loop:' + (Get-HcShortError $_)) ('Agent loop error: ' + (Get-HcShortError $_)) 'ERROR'
        }
        if ($busy) { Start-Sleep -Milliseconds 20 } else { Start-Sleep -Milliseconds 250 }
    }
    Save-HcMemory $script:Hc.mem
}

function Invoke-HcOnceCloud {
    <#
        -Once: one pass of the v2 cloud drive - layout / migration and auto-keep of each linked folder, the Home Cloud
        folder, the desktop app's waiting requests and the background jobs (free up space, downloads, uploads). Staging
        can let the jobs run for up to HOMECLOUD_TEST_ONCE_WORK_S seconds (until they are done). No app update check.
    #>
    param($Cfg, [switch]$WorkOnly)
    if (-not $WorkOnly) {
        Invoke-HcKeepPass -Cfg $Cfg
        $h = Invoke-HcSafely 'Home Cloud folder' { Invoke-HcHomeFolder -Cfg $Cfg }
        if ($h -is [hashtable]) { $script:Hc.cloud.home = $h }
        [void](Invoke-HcSafely 'Obsidian' { Update-HcObsidian -Cfg $Cfg })
    }
    $limit = 0.0
    if ($env:HUB_STAGING -eq '1' -and $env:HOMECLOUD_TEST_ONCE_WORK_S) { try { $limit = [double]$env:HOMECLOUD_TEST_ONCE_WORK_S } catch { } }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $nextSnap = 2.0
    do {
        [void](Invoke-HcSafely 'app requests' { Invoke-HcBridgeStep -Cfg $Cfg })
        Invoke-HcCloudWork -Cfg $Cfg -BudgetS $script:HcTransferBudgetS
        if (-not (Test-HcCloudPending)) { break }
        if ($sw.Elapsed.TotalSeconds -ge $limit) { break }
        if ($script:Hc.force_state -or $sw.Elapsed.TotalSeconds -ge $nextSnap) {
            # the free-up job reads the server connection from the snapshot
            $script:Hc.force_state = $false
            Update-HcStatusCycle
            $nextSnap = $sw.Elapsed.TotalSeconds + 2
        }
        Start-Sleep -Milliseconds 100
    } while ($true)
    Invoke-HcKeepPass -Cfg $Cfg
}

function Invoke-HcOnce {
    <# One keeper + state + report cycle; prints the computed state JSON on stdout. #>
    param([switch]$NoSyncthingStart)
    $script:HcExitCode = 0
    $out = [ordered]@{ state = ''; detail = ''; since = [int64]0; open_questions = [int64]0; tooltip = ''; icon = ''
        progress = $null; hub = [ordered]@{ status = 0; result = ''; error = '' }; report = $null; notified = @(); actions = @()
        update = [ordered]@{ result = 'none'; reason = ''; version = '' } }
    if (-not (Initialize-HcRuntime -NoSyncthingStart:$NoSyncthingStart)) {
        $out.state = 'error'; $out.detail = $script:Hc.config_error; $out.tooltip = Get-HcTooltip $out.detail
        $out.icon = 'error'
        $script:HcExitCode = 2
        [Console]::Out.WriteLine((ConvertTo-HcJson $out))
        return
    }
    $cfg = $script:Hc.cfg
    $k = $script:Hc.keeper
    $script:Hc.peaks = $null           # one look: the H11 whole-folder percent (no batch to follow)
    Update-HcEngines
    Update-HcParkedAutostarts
    Invoke-HcKeeperStep -Keeper $k -Cfg $cfg -Clock 0.0
    if ($k.attempts -gt 0 -and -not $k.healthy) {
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        while ($sw.Elapsed.TotalSeconds -lt 20) {
            if (Test-HcSyncthingHealth $cfg) { Invoke-HcKeeperStep -Keeper $k -Cfg $cfg -Clock 1.0; break }
            Start-Sleep -Milliseconds 500
        }
    }
    Update-HcStatusCycle
    Invoke-HcOnceCloud -Cfg $cfg
    $rc = Invoke-HcReportCycle
    # a hub "keep" action may have started a free-up job: staging lets it run (its result is posted when it ends)
    if (Test-HcCloudPending) { Invoke-HcOnceCloud -Cfg $cfg -WorkOnly }
    Save-HcMemory $script:Hc.mem
    [void](Invoke-HcSafely 'status file' { Write-HcStatusFile })
    $mem = $script:Hc.mem
    $out.state = $script:Hc.computed.state
    $out.detail = $script:Hc.computed.detail
    $out.since = [int64]$mem.since
    $out.open_questions = [int64]$mem.open_questions
    $view = Get-HcTrayView -State $out.state -Detail $out.detail -Progress $script:Hc.progress -ServerConnected ([bool]$script:Hc.snap.server_connected)
    $out.tooltip = $view.tooltip
    $out.icon = $view.icon
    $out.progress = $script:Hc.progress.total
    $out.hub = [ordered]@{ status = [int]$rc.reply.status; result = [string]$rc.reply.kind; error = [string]$rc.reply.error }
    $out.report = $rc.report
    $out.notified = [string[]]@($rc.notified)
    $out.actions = @($rc.actions)
    $out.update = $rc.update
    [Console]::Out.WriteLine((ConvertTo-HcJson $out))
}

# ------------------------------------------------------------------------------------------------ tray (UI thread)

function New-HcStateBitmap {
    <# 16x16 (or Size) circle in the state colour with a white glyph, drawn with System.Drawing. #>
    param([string]$State, [int]$Size = 16)
    $colors = @{ idle = '#2E9E44'; syncing = '#1A73E8'; error = '#D93025'; needs_you = '#F29900'; paused = '#80868B'; starting = '#80868B' }
    $hex = $colors[$State]
    if (-not $hex) { $hex = '#80868B' }
    $bmp = New-Object System.Drawing.Bitmap($Size, $Size, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    try {
        $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
        $g.Clear([System.Drawing.Color]::Transparent)
        $brush = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml($hex))
        $g.FillEllipse($brush, [single]0, [single]0, [single]($Size - 1), [single]($Size - 1))
        $brush.Dispose()
        $s = $Size / 16.0
        $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::White, [single]([Math]::Max(1.5, 2.0 * $s)))
        $pen.StartCap = [System.Drawing.Drawing2D.LineCap]::Round
        $pen.EndCap = [System.Drawing.Drawing2D.LineCap]::Round
        $pen.LineJoin = [System.Drawing.Drawing2D.LineJoin]::Round
        $white = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::White)
        switch ($State) {
            'idle' {
                $pts = [System.Drawing.PointF[]]@(
                    (New-Object System.Drawing.PointF([single](4.2 * $s), [single](8.3 * $s))),
                    (New-Object System.Drawing.PointF([single](6.8 * $s), [single](10.9 * $s))),
                    (New-Object System.Drawing.PointF([single](11.6 * $s), [single](5.4 * $s))))
                $g.DrawLines($pen, $pts)
            }
            'syncing' {
                $cx = 7.5 * $s; $cy = 7.5 * $s; $r = 3.6 * $s
                $start = 300.0; $sweep = 260.0
                $g.DrawArc($pen, [single]($cx - $r), [single]($cy - $r), [single](2 * $r), [single](2 * $r), [single]$start, [single]$sweep)
                $end = ($start + $sweep) * [Math]::PI / 180.0
                $ex = $cx + $r * [Math]::Cos($end); $ey = $cy + $r * [Math]::Sin($end)
                $tx = - [Math]::Sin($end); $ty = [Math]::Cos($end)
                $nx = [Math]::Cos($end); $ny = [Math]::Sin($end)
                $a = 2.8 * $s
                $tri = [System.Drawing.PointF[]]@(
                    (New-Object System.Drawing.PointF([single]($ex + $tx * $a), [single]($ey + $ty * $a))),
                    (New-Object System.Drawing.PointF([single]($ex + $nx * $a * 0.8), [single]($ey + $ny * $a * 0.8))),
                    (New-Object System.Drawing.PointF([single]($ex - $nx * $a * 0.8), [single]($ey - $ny * $a * 0.8))))
                $g.FillPolygon($white, $tri)
            }
            'error' {
                $g.DrawLine($pen, [single](5 * $s), [single](5 * $s), [single](10 * $s), [single](10 * $s))
                $g.DrawLine($pen, [single](10 * $s), [single](5 * $s), [single](5 * $s), [single](10 * $s))
            }
            'needs_you' {
                $g.DrawLine($pen, [single](7.5 * $s), [single](3.6 * $s), [single](7.5 * $s), [single](8.6 * $s))
                $g.FillEllipse($white, [single](6.4 * $s), [single](10.2 * $s), [single](2.2 * $s), [single](2.2 * $s))
            }
            'paused' {
                $g.DrawLine($pen, [single](5.8 * $s), [single](4.8 * $s), [single](5.8 * $s), [single](10.2 * $s))
                $g.DrawLine($pen, [single](9.2 * $s), [single](4.8 * $s), [single](9.2 * $s), [single](10.2 * $s))
            }
            default {
                foreach ($x in @(2.9, 6.2, 9.5)) {
                    $g.FillEllipse($white, [single]($x * $s), [single](6.2 * $s), [single](2.6 * $s), [single](2.6 * $s))
                }
            }
        }
        $pen.Dispose(); $white.Dispose()
    } finally { $g.Dispose() }
    return $bmp
}

function New-HcStateIcon {
    param([string]$State, [int]$Size = 16)
    $bmp = New-HcStateBitmap -State $State -Size $Size
    try { return [System.Drawing.Icon]::FromHandle($bmp.GetHicon()) }
    finally { $bmp.Dispose() }
}

function New-HcRingBitmap {
    <#
        H11 progress ring (16x16 or Size): a faint blue track, a solid blue arc that fills clockwise from 12 o'clock
        with Pct, and a small blue arrow in the middle (up = uploading, down = downloading). Drawn at runtime.
    #>
    param([double]$Pct, [string]$Direction = 'up', [int]$Size = 16)
    if ($Pct -lt 0) { $Pct = 0.0 }
    if ($Pct -gt 100) { $Pct = 100.0 }
    $blue = [System.Drawing.ColorTranslator]::FromHtml($script:HcRingColor)
    $bmp = New-Object System.Drawing.Bitmap($Size, $Size, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    try {
        $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
        $g.Clear([System.Drawing.Color]::Transparent)
        $s = $Size / 16.0
        $c = 8.0 * $s
        $r = 6.25 * $s
        $box = New-Object System.Drawing.RectangleF([single]($c - $r), [single]($c - $r), [single](2 * $r), [single](2 * $r))
        $track = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(80, $blue.R, $blue.G, $blue.B), [single](3.0 * $s))
        $g.DrawEllipse($track, $box)
        $track.Dispose()
        $pen = New-Object System.Drawing.Pen($blue, [single](3.0 * $s))
        $pen.StartCap = [System.Drawing.Drawing2D.LineCap]::Flat
        $pen.EndCap = [System.Drawing.Drawing2D.LineCap]::Flat
        if ($Pct -ge 100) { $g.DrawEllipse($pen, $box) }
        elseif ($Pct -gt 0) { $g.DrawArc($pen, $box, [single]-90.0, [single](3.6 * $Pct)) }
        $pen.Dispose()
        $brush = New-Object System.Drawing.SolidBrush($blue)
        $ys = @(4.2, 7.4, 7.0, 11.6)          # arrow head tip, head base, stem top, stem bottom (pointing up)
        if ($Direction -eq 'down') { $ys = @((16 - 4.2), (16 - 7.4), (16 - 7.0), (16 - 11.6)) }
        $head = [System.Drawing.PointF[]]@(
            (New-Object System.Drawing.PointF([single](8.0 * $s), [single]($ys[0] * $s))),
            (New-Object System.Drawing.PointF([single](10.9 * $s), [single]($ys[1] * $s))),
            (New-Object System.Drawing.PointF([single](5.1 * $s), [single]($ys[1] * $s))))
        $g.FillPolygon($brush, $head)
        $top = [Math]::Min($ys[2], $ys[3]); $h = [Math]::Abs($ys[3] - $ys[2])
        $g.FillRectangle($brush, [single](7.1 * $s), [single]($top * $s), [single](1.8 * $s), [single]($h * $s))
        $brush.Dispose()
    } finally { $g.Dispose() }
    return $bmp
}

function Get-HcRingIcon {
    <# Ring icons are cached per direction and 5 % step (at most 42 handles), so no icon handle leaks. #>
    param([string]$Direction, [int]$Pct)
    $key = '{0}:{1}' -f $Direction, $Pct
    $cache = $script:HcUi.ringIcons
    if ($cache.ContainsKey($key)) { return $cache[$key] }
    $bmp = New-HcRingBitmap -Pct $Pct -Direction $Direction
    try { $icon = [System.Drawing.Icon]::FromHandle($bmp.GetHicon()) } finally { $bmp.Dispose() }
    $cache[$key] = $icon
    return $icon
}

# ------------------------------------------------------------------------------------------------ sync progress window (H11)

function New-HcPwLabel {
    param($Parent, [int]$X, [int]$Y, [int]$W, [int]$H, [string]$Text = '', $Font = $null, $Color = $null)
    $l = New-Object System.Windows.Forms.Label
    $l.AutoSize = $false
    $l.AutoEllipsis = $true
    $l.UseMnemonic = $false
    $l.Location = New-Object System.Drawing.Point($X, $Y)
    $l.Size = New-Object System.Drawing.Size($W, $H)
    $l.Text = $Text
    if ($Font) { $l.Font = $Font }
    if ($Color) { $l.ForeColor = $Color }
    $Parent.Controls.Add($l)
    return $l
}

function New-HcPwBar {
    param($Parent, [int]$X, [int]$Y, [int]$W, [int]$H)
    $b = New-Object System.Windows.Forms.ProgressBar
    $b.Minimum = 0
    $b.Maximum = 100
    $b.Value = 0
    $b.Style = [System.Windows.Forms.ProgressBarStyle]::Continuous
    $b.Location = New-Object System.Drawing.Point($X, $Y)
    $b.Size = New-Object System.Drawing.Size($W, $H)
    $Parent.Controls.Add($b)
    return $b
}

function Set-HcPwText {
    param($Label, [string]$Text, $Color = $null)
    if ($Label.Text -cne $Text) { $Label.Text = $Text }
    if ($null -ne $Color -and $Label.ForeColor -ne $Color) { $Label.ForeColor = $Color }
}

function Set-HcPwBar {
    param($Bar, $Pct)
    $v = 0
    if ($null -ne $Pct) { $v = [int][Math]::Floor([double]$Pct) }
    if ($v -lt 0) { $v = 0 }
    if ($v -gt 100) { $v = 100 }
    if ($Bar.Value -ne $v) { $Bar.Value = $v }
}

function New-HcProgressForm {
    <#
        Builds (does not show) the "Home Cloud - sync progress" window: a status line ("All synced" in green when
        done), the total upload bar + text, then one row per folder (name, upload bar + text, thinner download bar +
        text). Always on top, closes with Esc or X. Returns a view hashtable for Update-HcProgressForm.
    #>
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $font = [System.Drawing.SystemFonts]::MessageBoxFont
    if (-not $script:HcPwBold) { $script:HcPwBold = New-Object System.Drawing.Font($font, [System.Drawing.FontStyle]::Bold) }
    $bold = $script:HcPwBold      # one shared font object, so closing a window never leaks a GDI font
    $form = New-Object System.Windows.Forms.Form
    $form.Text = $script:HcProgressTitle
    $form.Font = $font
    $form.TopMost = $true
    $form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedSingle
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.KeyPreview = $true
    $form.StartPosition = [System.Windows.Forms.FormStartPosition]::Manual
    $form.BackColor = [System.Drawing.SystemColors]::Window
    $form.ClientSize = New-Object System.Drawing.Size(380, 112)
    $form.add_KeyDown({
            param($sender, $e)
            if ($e.KeyCode -eq [System.Windows.Forms.Keys]::Escape) { $e.Handled = $true; $sender.Close() }
        })
    $w = 356
    $v = @{ form = $form; bold = $bold; rows = (New-Object System.Collections.Generic.List[object]); sig = $null; rows_top = 112
        refreshes = 0; timer = $null; last_total = ''; last_status = ''; all_synced = $false }
    $v.status = New-HcPwLabel -Parent $form -X 12 -Y 10 -W $w -H 20 -Font $bold
    $v.total_title = New-HcPwLabel -Parent $form -X 12 -Y 34 -W $w -H 18 -Text 'Total upload to the server'
    $v.total_bar = New-HcPwBar -Parent $form -X 12 -Y 54 -W $w -H 20
    $v.total_text = New-HcPwLabel -Parent $form -X 12 -Y 78 -W $w -H 18
    $sep = New-Object System.Windows.Forms.Label
    $sep.AutoSize = $false
    $sep.BorderStyle = [System.Windows.Forms.BorderStyle]::Fixed3D
    $sep.Location = New-Object System.Drawing.Point(12, 102)
    $sep.Size = New-Object System.Drawing.Size($w, 2)
    $form.Controls.Add($sep)
    $v.sep = $sep
    return $v
}

function Set-HcPwRows {
    <# (Re)builds the folder rows when the folder list changes; the window keeps its bottom edge when it is shown. #>
    param($View, $Entries)
    $ids = @(@($Entries) | Where-Object { $null -ne $_ } | ForEach-Object { [string]$_.id })
    $sig = $ids -join "`n"
    if ($null -ne $View.sig -and $View.sig -ceq $sig) { return }
    $form = $View.form
    $oldBottom = $form.Bottom
    $form.SuspendLayout()
    try {
        foreach ($r in $View.rows.ToArray()) {
            foreach ($ctl in @($r.name, $r.up_bar, $r.up_text, $r.down_bar, $r.down_text)) { $form.Controls.Remove($ctl); $ctl.Dispose() }
        }
        $View.rows.Clear()
        $w = $form.ClientSize.Width - 24
        $y = [int]$View.rows_top
        foreach ($id in $ids) {
            $r = @{ id = $id }
            $r.name = New-HcPwLabel -Parent $form -X 12 -Y $y -W $w -H 18 -Font $View.bold -Text $id
            $r.up_bar = New-HcPwBar -Parent $form -X 12 -Y ($y + 20) -W $w -H 16
            $r.up_text = New-HcPwLabel -Parent $form -X 12 -Y ($y + 38) -W $w -H 18
            $r.down_bar = New-HcPwBar -Parent $form -X 12 -Y ($y + 58) -W $w -H 6
            $r.down_text = New-HcPwLabel -Parent $form -X 12 -Y ($y + 66) -W $w -H 18 -Color ([System.Drawing.SystemColors]::GrayText)
            $View.rows.Add($r)
            $y += 90
        }
        $form.ClientSize = New-Object System.Drawing.Size($form.ClientSize.Width, ($y + 4))
        $View.sig = $sig
    } finally { $form.ResumeLayout() }
    if ($form.Visible) {
        $wa = [System.Windows.Forms.Screen]::FromControl($form).WorkingArea
        $top = [Math]::Max($wa.Top, $oldBottom - $form.Height)
        if ($form.Top -ne $top) { $form.Top = $top }
    }
}

function Update-HcProgressForm {
    <#
        Fills the window from a published status. It only changes texts, colours and bar values: it never shows,
        activates or moves the window, so a refresh does not steal the focus.
    #>
    param($View, $Status)
    $v = $View
    if ($null -eq $v -or $v.form.IsDisposed) { return }
    $v.refreshes++
    $p = $null; $state = 'starting'; $detail = ''; $connected = $false
    if ($Status) {
        $p = $Status.progress; $state = [string]$Status.state; $detail = [string]$Status.detail
        $connected = [bool]$Status.server_connected
    }
    $entries = @()
    if ($p) { $entries = @($p.folders | Where-Object { $null -ne $_ }) }
    Set-HcPwRows -View $v -Entries $entries

    $green = [System.Drawing.ColorTranslator]::FromHtml('#1E8E3E')
    # only in the idle state: a receive-only folder still finishing its first sync (state syncing) or local changes
    # waiting for a review (needs_you) are never "All synced", even at 100 %
    $allSynced = [bool]($p -and $p.up_known -and $p.down_known -and $connected -and $state -eq 'idle' -and
        $null -ne $p.total.upload_pct -and $null -ne $p.total.download_pct -and
        [double]$p.total.upload_pct -ge 100 -and [double]$p.total.download_pct -ge 100)
    $v.all_synced = $allSynced
    if ($allSynced) {
        Set-HcPwText $v.status 'All synced' $green
    } else {
        $t = $detail
        if (-not $t) { $t = 'Starting...' }
        $col = [System.Drawing.SystemColors]::ControlText
        if ($state -eq 'error') { $col = [System.Drawing.ColorTranslator]::FromHtml('#D93025') }
        elseif ($state -eq 'needs_you') { $col = [System.Drawing.ColorTranslator]::FromHtml('#B06000') }
        Set-HcPwText $v.status $t $col
    }

    if ($p -and $p.up_known) {
        $tot = $p.total
        $show = $p.up_display_pct; if ($null -eq $show) { $show = $tot.upload_pct }
        $tt = Format-HcTransferText -Known $true -Pending ([bool]$p.up_pending) -Items ([int64]$tot.upload_items) -Bytes ([int64]$tot.upload_bytes) `
            -Deletes ([int64]$p.up_deletes) -Pct $show -Eta $tot.upload_eta_s -Connected $connected -WithPct
        Set-HcPwBar $v.total_bar $show
    } else {
        $tt = 'Status unknown'
        Set-HcPwBar $v.total_bar $null
    }
    Set-HcPwText $v.total_text $tt
    $v.last_total = $tt
    $v.last_status = $v.status.Text

    for ($i = 0; $i -lt $v.rows.Count -and $i -lt $entries.Count; $i++) {
        $e = $entries[$i]; $r = $v.rows[$i]
        Set-HcPwText $r.name ([string]$e.label)
        $ut = Format-HcTransferText -Known ([bool]$e.up_known) -Pending ([bool]$e.up_pending) -Items ([int64]$e.up.need_items) `
            -Bytes ([int64]$e.up.need_bytes) -Deletes ([int64]$e.up.need_deletes) -Eta $e.up_eta -Connected $connected
        Set-HcPwText $r.up_text $ut
        $ub = $e.up_display_pct; if ($null -eq $ub) { $ub = $e.up.pct }
        Set-HcPwBar $r.up_bar $ub
        $dt = Format-HcTransferText -Known ([bool]$e.down_known) -Pending ([bool]$e.down_pending) -Items ([int64]$e.down.need_items) `
            -Bytes ([int64]$e.down.need_bytes) -Eta $e.down_eta -Connected $connected -UpToDate 'up to date'
        if ($dt -ceq 'Status unknown') { $dt = 'not available' }
        Set-HcPwText $r.down_text ('Download: ' + $dt)
        $db = $e.down_display_pct; if ($null -eq $db) { $db = $e.down.pct }
        Set-HcPwBar $r.down_bar $db
    }
}

function Close-HcProgressForm {
    <# Stops the refresh timer and disposes the window (used on exit and by the tests for a window never shown). #>
    param($View)
    if ($null -eq $View) { return }
    try { if ($View.timer) { $View.timer.Stop(); $View.timer.Dispose(); $View.timer = $null } } catch { }
    try { if (-not $View.form.IsDisposed) { $View.form.Dispose() } } catch { }
}

function Show-HcProgressWindow {
    <# Left-click on the tray icon / "Show sync progress": opens the window (or brings the open one forward). #>
    $ui = $script:HcUi
    if (-not $ui -or $ui.closing) { return }
    $v = $ui.progress
    if ($v -and -not $v.form.IsDisposed) {
        if ($v.form.WindowState -eq [System.Windows.Forms.FormWindowState]::Minimized) {
            $v.form.WindowState = [System.Windows.Forms.FormWindowState]::Normal
        }
        $v.form.Activate()          # the owner asked for it; the 2 s refreshes never do this
        return
    }
    $v = New-HcProgressForm
    if ($ui.formIcon) { $v.form.Icon = $ui.formIcon }
    Update-HcProgressForm -View $v -Status $ui.shared.Status
    $wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
    $v.form.Location = New-Object System.Drawing.Point(($wa.Right - $v.form.Width - 16), ($wa.Bottom - $v.form.Height - 16))
    $timer = New-Object System.Windows.Forms.Timer
    $timer.Interval = 2000
    $timer.add_Tick({ Invoke-HcProgressTick })
    $v.timer = $timer
    $v.form.add_FormClosed({ try { Clear-HcProgressView } catch { } })
    $ui.progress = $v
    $v.form.Show()
    $timer.Start()
    Write-HcLog ('Sync progress window opened ({0})' -f (Format-HcCount $v.rows.Count 'folder' 'folders'))
}

function Invoke-HcProgressTick {
    try {
        $v = $script:HcUi.progress
        if ($v -and -not $v.form.IsDisposed) { Update-HcProgressForm -View $v -Status $script:HcUi.shared.Status }
    } catch { Write-HcLogLimited 'progress-tick' ('Sync progress window error: ' + (Get-HcShortError $_)) 'ERROR' }
}

function Clear-HcProgressView {
    <# FormClosed: stop the refresh timer and forget the window (a closed modeless form disposes itself). #>
    $ui = $script:HcUi
    $v = $ui.progress
    if (-not $v) { return }
    $ui.progress = $null
    try { if ($v.timer) { $v.timer.Stop(); $v.timer.Dispose(); $v.timer = $null } } catch { }
    Write-HcLog ('Sync progress window closed after {0} refreshes; last: {1} | {2}' -f $v.refreshes, $v.last_status, $v.last_total)
}

function Start-HcUrl {
    param([string]$Url)
    if ($Url -match '^https?://[^\s"<>]+$') {
        try { Start-Process -FilePath $Url -ErrorAction Stop } catch { Write-HcLog ('Could not open ' + $Url + ': ' + (Get-HcShortError $_)) 'WARN' }
    }
}

function Open-HcFolder {
    param([string]$Path)
    if ($Path -and [System.IO.Directory]::Exists($Path)) {
        try { Start-Process -FilePath (Join-Path $env:SystemRoot 'explorer.exe') -ArgumentList ('"{0}"' -f $Path) -ErrorAction Stop }
        catch { Write-HcLog ('Could not open folder: ' + (Get-HcShortError $_)) 'WARN' }
    }
}

function Start-HcWorkerRunspace {
    <# Runs Start-HcWorkerLoop on a background runspace so the tray never blocks on network calls. #>
    param($Shared, [bool]$NoStart)
    $iss = [System.Management.Automation.Runspaces.InitialSessionState]::CreateDefault()
    try { $iss.ExecutionPolicy = [Microsoft.PowerShell.ExecutionPolicy]::Bypass } catch { }
    $rs = [System.Management.Automation.Runspaces.RunspaceFactory]::CreateRunspace($iss)
    $rs.Open()
    $ps = [System.Management.Automation.PowerShell]::Create()
    $ps.Runspace = $rs
    $code = 'param($p, $h, $n, $s) . $p -Library -ClientHome $h; Start-HcWorkerLoop -Shared $s -NoSyncthingStart:$n'
    [void]$ps.AddScript($code).AddArgument($script:HcScriptPath).AddArgument($script:HcPaths.Home).AddArgument($NoStart).AddArgument($Shared)
    $handle = $ps.BeginInvoke()
    return @{ ps = $ps; rs = $rs; handle = $handle }
}

function Stop-HcUi {
    $ui = $script:HcUi
    if ($ui.closing) { return }
    $ui.closing = $true
    $ui.timer.Stop()
    try { if ($ui.clickTimer) { $ui.clickTimer.Stop() } } catch { }
    try { if ($ui.progress -and -not $ui.progress.form.IsDisposed) { $ui.progress.form.Close() } } catch { }
    $ui.shared.Stop = $true
    try { if ($ui.worker) { [void]$ui.worker.handle.AsyncWaitHandle.WaitOne(6000) } } catch { }
    try { $ui.ni.Visible = $false; $ui.ni.Dispose() } catch { }
    $ui.ctx.ExitThread()
}

function Invoke-HcUiTick {
    $ui = $script:HcUi
    if ($ui.closing) { return }
    $sh = $ui.shared
    if ($sh.QuitRequested -or $sh.UpdateRestart) { Stop-HcUi; return }
    $w = $ui.worker
    if ($w -and $w.handle.IsCompleted) {
        $why = ''
        try { foreach ($e in $w.ps.Streams.Error) { $why = [string]$e; break } } catch { }
        if ($sh.QuitRequested -or $sh.UpdateRestart) { Stop-HcUi; return }
        Write-HcLog ('Worker stopped unexpectedly: ' + $why) 'ERROR'
        try { $w.ps.Dispose(); $w.rs.Dispose() } catch { }
        $ui.worker = $null
        $ui.restartAt = [DateTime]::UtcNow.AddSeconds(30)
    }
    if (-not $ui.worker -and [DateTime]::UtcNow -ge $ui.restartAt) {
        $ui.worker = Start-HcWorkerRunspace -Shared $sh -NoStart $ui.noStart
    }
    $st = $sh.Status
    if ($st -and $st.seq -ne $ui.seq) {
        $ui.seq = $st.seq
        $icon = $null
        if ([string]$st.icon -match '^(up|down):(\d{1,3})$') { $icon = Get-HcRingIcon -Direction $Matches[1] -Pct ([int]$Matches[2]) }
        if (-not $icon) { $icon = $ui.icons[[string]$st.state] }
        if (-not $icon) { $icon = $ui.icons['starting'] }
        if ($ui.ni.Icon -ne $icon) { $ui.ni.Icon = $icon }
        $ui.ni.Text = [string]$st.tooltip
        $ui.miStatus.Text = (Limit-HcText ([string]$st.detail) 90) -replace '&', '&&'
        $ui.miMessages.Text = 'Messages ({0})' -f $st.open_questions
        if ($st.paused) { $ui.miPause.Text = 'Resume syncing' } else { $ui.miPause.Text = 'Pause syncing' }
        $ui.miApps.Available = [bool]$st.apps_root
        $ui.miCloud.Available = [bool]$st.files_root
        $ui.miReview.Available = (@($st.ro_review).Count -gt 0)
        # 2.0.0: the agent's tray icon stays visible at all times (the desktop app 2.0.0 has no tray icon by default)
        $ui.status = $st
    }
    if (([DateTime]::UtcNow - $ui.lastBalloon).TotalSeconds -ge 8) {
        $b = $null
        if ($sh.Balloons.TryDequeue([ref]$b)) {
            $ui.balloonUrl = [string]$b.url
            $ui.ni.ShowBalloonTip(15000, [string]$b.title, [string]$b.text, [System.Windows.Forms.ToolTipIcon]::Info)
            $ui.lastBalloon = [DateTime]::UtcNow
            Write-HcLog ('Pop-up shown: ' + $b.id)
        }
    }
    # staging-only test hook (HOMECLOUD_TEST_PROGRESS_WINDOW): open the window like a left-click, close it later
    if ($ui.testProgressS -gt 0 -and -not $ui.testProgressDone -and $ui.status -and $ui.status.progress -and
        ($ui.status.progress.up_known -or $ui.status.progress.down_known)) {
        $ui.testProgressDone = $true
        Show-HcProgressWindow
        $ui.testProgressCloseAt = [DateTime]::UtcNow.AddSeconds($ui.testProgressS)
    }
    if ($ui.testProgressCloseAt -ne [DateTime]::MinValue -and [DateTime]::UtcNow -ge $ui.testProgressCloseAt) {
        $ui.testProgressCloseAt = [DateTime]::MinValue
        if ($ui.progress -and -not $ui.progress.form.IsDisposed) { $ui.progress.form.Close() }
    }
}

function Show-HcReviewDialog {
    <# spec 3.6 tray review: one question per receive-only folder with unsent local changes. Yes = keep mine,
       No = server copy wins (asked twice: it undoes the changes on this PC), Cancel = later. #>
    $st = $script:HcUi.status
    if (-not $st) { return }
    foreach ($rv in @($st.ro_review)) {
        if ($null -eq $rv) { continue }
        $text = Get-HcReviewPrompt -Label ([string]$rv.label) -Changes ([int64]$rv.changes) -Files $rv.files
        $a = [System.Windows.Forms.MessageBox]::Show($text, 'Home Cloud - review changes on this PC',
            [System.Windows.Forms.MessageBoxButtons]::YesNoCancel, [System.Windows.Forms.MessageBoxIcon]::Question,
            [System.Windows.Forms.MessageBoxDefaultButton]::Button3)
        if ($a -eq [System.Windows.Forms.DialogResult]::Yes) {
            $script:HcUi.shared.Commands.Enqueue(('review|M|{0}' -f $rv.id))
        } elseif ($a -eq [System.Windows.Forms.DialogResult]::No) {
            $ok = [System.Windows.Forms.MessageBox]::Show(('Undo {0} on this PC in {1} and take the server copy? Syncthing keeps the undone files in the .stversions folder.' -f (Format-HcCount ([int64]$rv.changes) 'change' 'changes'), $rv.label),
                'Home Cloud - server copy wins', [System.Windows.Forms.MessageBoxButtons]::OKCancel, [System.Windows.Forms.MessageBoxIcon]::Warning,
                [System.Windows.Forms.MessageBoxDefaultButton]::Button2)
            if ($ok -eq [System.Windows.Forms.DialogResult]::OK) { $script:HcUi.shared.Commands.Enqueue(('review|S|{0}' -f $rv.id)) }
        }
    }
}

function Start-HcTray {
    param($Shared, [bool]$NoStart)
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [System.Windows.Forms.Application]::EnableVisualStyles()
    try { [System.Windows.Forms.Application]::SetUnhandledExceptionMode([System.Windows.Forms.UnhandledExceptionMode]::CatchException) } catch { }
    [System.Windows.Forms.Application]::add_ThreadException({
            param($sender, $e)
            Write-HcLog ('UI error: ' + $e.Exception.Message) 'ERROR'
        })
    $ui = @{ shared = $Shared; icons = @{}; seq = -1; lastBalloon = [DateTime]::MinValue; balloonUrl = ''; worker = $null
        restartAt = [DateTime]::MinValue; closing = $false; noStart = $NoStart; status = $null
        ringIcons = @{}; progress = $null; formIcon = $null; clickTimer = $null
        testProgressS = 0; testProgressDone = $false; testProgressCloseAt = [DateTime]::MinValue }
    $script:HcUi = $ui
    foreach ($s in @('idle', 'syncing', 'error', 'needs_you', 'paused', 'starting')) { $ui.icons[$s] = New-HcStateIcon -State $s }
    try { $ui.formIcon = New-HcStateIcon -State 'syncing' -Size 32 } catch { }
    if ($env:HUB_STAGING -eq '1' -and $env:HOMECLOUD_TEST_PROGRESS_WINDOW) {
        $n = 0
        if ([int]::TryParse($env:HOMECLOUD_TEST_PROGRESS_WINDOW, [ref]$n) -and $n -ge 1 -and $n -le 30) { $ui.testProgressS = $n }
    }

    $ni = New-Object System.Windows.Forms.NotifyIcon
    $ni.Icon = $ui.icons['starting']
    $ni.Text = Get-HcTooltip 'starting'
    $ui.ni = $ni
    $menu = New-Object System.Windows.Forms.ContextMenuStrip
    $ui.miStatus = New-Object System.Windows.Forms.ToolStripMenuItem('Starting...')
    $ui.miStatus.Enabled = $false
    $miOpen = New-Object System.Windows.Forms.ToolStripMenuItem('Open Home Cloud')
    $miOpen.Font = New-Object System.Drawing.Font($miOpen.Font, [System.Drawing.FontStyle]::Bold)
    $miProgress = New-Object System.Windows.Forms.ToolStripMenuItem('Show sync progress')
    $ui.miCloud = New-Object System.Windows.Forms.ToolStripMenuItem('Open my Cloud folder')
    $ui.miApps = New-Object System.Windows.Forms.ToolStripMenuItem('Open Apps folder')
    $ui.miMessages = New-Object System.Windows.Forms.ToolStripMenuItem('Messages (0)')
    $ui.miReview = New-Object System.Windows.Forms.ToolStripMenuItem('Review changes on this PC...')
    $ui.miReview.Available = $false
    $miSync = New-Object System.Windows.Forms.ToolStripMenuItem('Sync now')
    $ui.miPause = New-Object System.Windows.Forms.ToolStripMenuItem('Pause syncing')
    $miRestart = New-Object System.Windows.Forms.ToolStripMenuItem('Restart sync')
    $miQuit = New-Object System.Windows.Forms.ToolStripMenuItem('Quit Home Cloud agent')

    $miOpen.add_Click({ try { if ($script:HcUi.status) { Start-HcUrl $script:HcUi.status.hub } } catch { } })
    $ui.miCloud.add_Click({ try { if ($script:HcUi.status) { Open-HcFolder $script:HcUi.status.files_root } } catch { } })
    $ui.miApps.add_Click({ try { if ($script:HcUi.status) { Open-HcFolder $script:HcUi.status.apps_root } } catch { } })
    $ui.miMessages.add_Click({ try { if ($script:HcUi.status -and $script:HcUi.status.hub) { Start-HcUrl ($script:HcUi.status.hub + '#chat') } } catch { } })
    $ui.miReview.add_Click({ try { Show-HcReviewDialog } catch { Write-HcLog ('Could not show the review: ' + (Get-HcShortError $_)) 'ERROR' } })
    $miSync.add_Click({ $script:HcUi.shared.Commands.Enqueue('scan') })
    $ui.miPause.add_Click({
            if ($script:HcUi.status -and $script:HcUi.status.paused) { $script:HcUi.shared.Commands.Enqueue('resume') }
            else { $script:HcUi.shared.Commands.Enqueue('pause') }
        })
    $miRestart.add_Click({ $script:HcUi.shared.Commands.Enqueue('restart') })
    $miQuit.add_Click({ Write-HcLog 'Quit from the tray menu'; Stop-HcUi })
    $miProgress.add_Click({ try { Show-HcProgressWindow } catch { Write-HcLog ('Could not open the sync progress window: ' + (Get-HcShortError $_)) 'ERROR' } })
    # a single left-click opens the progress window; it waits for the double-click time so that a double-click
    # (which opens the dashboard) does not open both
    $clickTimer = New-Object System.Windows.Forms.Timer
    $clickTimer.Interval = [Math]::Max(200, [System.Windows.Forms.SystemInformation]::DoubleClickTime)
    $clickTimer.add_Tick({
            $script:HcUi.clickTimer.Stop()
            try { Show-HcProgressWindow } catch { Write-HcLog ('Could not open the sync progress window: ' + (Get-HcShortError $_)) 'ERROR' }
        })
    $ui.clickTimer = $clickTimer
    $ni.add_MouseClick({
            param($sender, $e)
            if ($e.Button -eq [System.Windows.Forms.MouseButtons]::Left) { $script:HcUi.clickTimer.Stop(); $script:HcUi.clickTimer.Start() }
        })
    $ni.add_DoubleClick({
            $script:HcUi.clickTimer.Stop()
            try { if ($script:HcUi.status) { Start-HcUrl $script:HcUi.status.hub } } catch { }
        })
    $ni.add_BalloonTipClicked({ try { Start-HcUrl $script:HcUi.balloonUrl } catch { } })

    [void]$menu.Items.Add($ui.miStatus)
    [void]$menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
    foreach ($i in @($miOpen, $miProgress, $ui.miCloud, $ui.miApps, $ui.miMessages, $ui.miReview)) { [void]$menu.Items.Add($i) }
    [void]$menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
    foreach ($i in @($miSync, $ui.miPause, $miRestart)) { [void]$menu.Items.Add($i) }
    [void]$menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
    [void]$menu.Items.Add($miQuit)
    $ni.ContextMenuStrip = $menu
    $ni.Visible = $true

    $timer = New-Object System.Windows.Forms.Timer
    $timer.Interval = 500
    $timer.add_Tick({ try { Invoke-HcUiTick } catch { Write-HcLogLimited 'tick' ('UI tick error: ' + (Get-HcShortError $_)) 'ERROR' } })
    $ui.timer = $timer
    $ui.ctx = New-Object System.Windows.Forms.ApplicationContext
    $ui.worker = Start-HcWorkerRunspace -Shared $Shared -NoStart $NoStart
    $timer.Start()
    [System.Windows.Forms.Application]::Run($ui.ctx)
    try { $ni.Visible = $false; $ni.Dispose() } catch { }
}

# ------------------------------------------------------------------------------------------------ main

function Invoke-HcInstallApp {
    <#
        -InstallApp (join.ps1): installs or updates the desktop app from the hub now with the agent's own installer
        (Sync-HcDesktopApp: web/dl/app.json + web/dl/HomeCloud.zip, SHA-256 checked, %LOCALAPPDATA%\Programs\Home
        Cloud\app, the "Home Cloud" shortcuts, opened once after the first install; an open app is never replaced).
        Prints one JSON line: {result: installed|updated|current|waits|no-offer|failed|error, version, error, text,
        app}. Exit code 0 when the app is in place (or waits for the owner to close it), else 1.
    #>
    $p = Get-HcAppPaths
    $out = [ordered]@{ result = 'error'; version = ''; error = ''; text = ''; app = $p.Exe }
    $script:HcExitCode = 1
    if (-not (Initialize-HcRuntime -NoSyncthingStart)) { $out.error = $script:Hc.config_error; return $out }
    $r = Invoke-HcAppStep $script:Hc.cfg
    $out.text = $r
    if ($r -match '^(installed|updated|current) (\S*)$') { $out.result = $Matches[1]; $out.version = $Matches[2] }
    elseif ($r -match '^update to (\S*) waits') { $out.result = 'waits'; $out.version = $Matches[1] }
    elseif ($r -like 'no app package on the hub*') { $out.result = 'no-offer'; $out.error = 'the server has no Home Cloud app to install yet (it is installed later by itself)' }
    else { $out.result = 'failed'; $out.error = $r }
    if ($out.result -in @('installed', 'updated', 'current', 'waits')) { $script:HcExitCode = 0 }
    return $out
}

function Invoke-HcMain {
    param([switch]$OnceMode, [switch]$NoTrayMode, [switch]$NoStartMode, [switch]$InstallAppMode)
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    [System.Net.ServicePointManager]::Expect100Continue = $false
    if ($InstallAppMode) {
        try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
        $res = @(Invoke-HcInstallApp)[-1]
        [Console]::Out.WriteLine((ConvertTo-HcJson $res))
        return $script:HcExitCode
    }
    if ($OnceMode) {
        try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
        $script:HcOnceRun = $true                    # a check run changes no Syncthing setting (pull order: 2.0.13)
        Invoke-HcOnce -NoSyncthingStart:$NoStartMode | Out-Null
        return $script:HcExitCode
    }
    $mutex = New-Object System.Threading.Mutex($false, (Get-HcMutexName))
    $owned = $false
    try { $owned = $mutex.WaitOne(0) }
    catch {
        if (Find-HcException $_.Exception ([System.Threading.AbandonedMutexException])) { $owned = $true } else { throw }
    }
    if (-not $owned) { $mutex.Dispose(); return 0 }     # another copy runs: exit silently
    $shared = $null
    try {
        Write-HcLog ('Home Cloud agent {0} starting (pid {1}, tray {2})' -f $script:AgentVersion, $PID, (-not $NoTrayMode))
        $shared = New-HcShared -HasTray (-not $NoTrayMode)
        if ($NoTrayMode) { Start-HcWorkerLoop -Shared $shared -NoSyncthingStart:$NoStartMode }
        else { Start-HcTray -Shared $shared -NoStart ([bool]$NoStartMode) }
    } catch {
        Write-HcLog ('Agent stopped after an error: ' + (Get-HcShortError $_)) 'ERROR'
    } finally {
        try { $mutex.ReleaseMutex() } catch { }
        $mutex.Dispose()
    }
    if ($shared -and $shared.UpdateRestart) { Start-HcAgentCopy -NoTrayFlag:$NoTrayMode -NoStartFlag:$NoStartMode }
    Write-HcLog 'Home Cloud agent stopped (Syncthing keeps running)'
    return 0
}

Initialize-HcPaths -Dir $ClientHome

if (-not $Library) {
    $code = @(Invoke-HcMain -OnceMode:$Once -NoTrayMode:$NoTray -NoStartMode:$NoSyncthingStart -InstallAppMode:$InstallApp)[-1]
    # the tray's worker runspace may still be winding down; end the process for sure
    if (-not $Once -and -not $NoTray -and -not $InstallApp) { [Environment]::Exit([int]$code) }
    exit ([int]$code)
}
