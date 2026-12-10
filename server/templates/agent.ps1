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

    PowerShell 5.1 only, no modules. Started by agent.vbs (hidden, no console flash).

    Parameters (test hooks):
      -ClientHome <dir>     default %USERPROFILE%\HomeCloudAgent
      -Once                 one keeper + state + report cycle, print the computed state JSON to stdout, exit 0
      -NoTray               no tray icon (headless loop, or with -Once)
      -NoSyncthingStart     never start Syncthing (keeper disabled)
      -Library              define the functions only (for dot-sourcing by tests); runs nothing

    Staging-only hooks (honoured only when the environment variable HUB_STAGING is 1):
      HOMECLOUD_AGENT_NOW             injected clock (unix seconds)
      HOMECLOUD_TAILSCALE_EXE         tailscale.exe replacement used by the diag action
      HOMECLOUD_TEST_PROGRESS_WINDOW  seconds (1-30): the tray opens the sync progress window once (as a left-click
                                      would) when the first Syncthing data is in, and closes it after that many seconds
      HOMECLOUD_TEST_TASKS_FILE       fake scheduled tasks (JSON, as join.ps1); the real cmdlets are never called
      HOMECLOUD_TEST_STARTUP          the Startup folder
      HOMECLOUD_TEST_PYTHON           python.exe for the client-mode check ('none' = no python on this PC)

    This file is pure ASCII on purpose (PowerShell 5.1 reads BOM-less files in the ANSI code page).
#>
param(
    [string]$ClientHome = '',
    [switch]$Once,
    [switch]$NoTray,
    [switch]$NoSyncthingStart,
    [switch]$Library
)

# The hub (hub.py init) reads the version from this exact line.
$script:AgentVersion = '1.0.1'

# ------------------------------------------------------------------------------------------------ constants
$script:HcSecretPattern = '(?i)apikey|api-key|password|token|secret'
$script:HcAllowedActions = @('ping', 'diag', 'rescan', 'restart-sync', 'pause-all', 'resume-all', 'start-sync')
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
$script:HcAppNoStart = $false          # tests: never open the app after the first install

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
    $result = @{ status = 0; body = ''; bytes = $null; error = '' }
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
        if ($Headers) { foreach ($k in $Headers.Keys) { $req.Headers[[string]$k] = [string]$Headers[$k] } }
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
    param($Cfg, [string]$Method = 'GET', [string]$Path, [byte[]]$Body = $null, [int]$TimeoutMs = 10000, [int]$MaxBytes = 8388608)
    $t = Resolve-HcHubTarget $Cfg
    if (-not $t.ok) { return @{ status = 0; body = ''; bytes = $null; error = $t.error } }
    $headers = @{}
    if ($Method -ne 'GET') { $headers['X-HUB'] = '1' }
    return (Invoke-HcHttp -Method $Method -Url ($t.base + $Path.TrimStart('/')) -Headers $headers -Body $Body -TimeoutMs $TimeoutMs -MaxBytes $MaxBytes -HostHeader $t.host)
}

function Invoke-HcSt {
    <# Syncthing REST call with the API key. Returns @{ok; status; data; error}. -BodyObject is sent as JSON. #>
    param($Cfg, [string]$Path, [string]$Method = 'GET', [int]$TimeoutMs = 5000, $BodyObject = $null)
    $body = $null
    if ($null -ne $BodyObject) { $body = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $BodyObject)) }
    $r = Invoke-HcHttp -Method $Method -Url ($Cfg.gui_base + $Path) -Headers @{ 'X-API-Key' = $script:HcApiKey } -TimeoutMs $TimeoutMs -Body $body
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
    foreach ($f in @($Snap.folders)) {
        if ($null -eq $f -or [string]$f.folder_type -ne 'receiveonly' -or [int64]$f.ro_changed -le 0) { continue }
        if (-not (Test-HcRoSettled $f $Snap)) { continue }
        $out.Add(@{ id = [string]$f.id; label = [string]$f.label; changes = [int64]$f.ro_changed })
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
        notify = @(); actions = @(); agent = $null }
    if ($Response.status -eq 200) {
        $j = $null
        try { $j = ConvertFrom-HcJsonText $Response.body } catch { }
        if ($j -is [System.Collections.IDictionary] -and $j['ok'] -ne $false) {
            $r.kind = 'ok'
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
                return @{ ok = $true; output = ('pong from {0} ({1}), agent {2}, {3}' -f $cfg.name, $env:COMPUTERNAME,
                        $script:AgentVersion, [DateTimeOffset]::Now.ToString('yyyy-MM-dd HH:mm:ss zzz', [Globalization.CultureInfo]::InvariantCulture)) }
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
        }
    } catch {
        return @{ ok = $false; output = ('action failed: ' + (Get-HcShortError $_)) }
    }
    return @{ ok = $false; output = 'action not allowed' }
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

# ------------------------------------------------------------------------------------------------ the Home Cloud app (1.0.1)
<#
    The Home Cloud desktop app (2.x) is installed and kept current by the agent, so no PC needs a command or GitHub:
    the hub serves web/dl/app.json (version, sha256) and web/dl/HomeCloud.zip; the agent fetches both through the
    checked Tailscale address (Invoke-HcHubHttp), installs into %LOCALAPPDATA%\Programs\Home Cloud\app only when the
    SHA-256 matches, writes the Desktop + Start menu shortcut "Home Cloud.lnk" and opens the app once after the first
    install. An update never closes a running app: it waits until the app is closed.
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
    <# "Home Cloud.lnk" on the Desktop and in the Start menu -> the app; the old browser shortcut Home Cloud.url goes. #>
    param([string]$Exe, [string]$Hub, [string]$WorkDir)
    $dirs = $script:HcAppShortcutDirs
    if (-not $dirs -and $env:HUB_STAGING -eq '1') {
        # staging never touches the real Desktop / Start menu
        $dirs = @((Join-Path $env:LOCALAPPDATA 'hc-test-desktop'), (Join-Path $env:LOCALAPPDATA 'hc-test-programs'))
    }
    if (-not $dirs) { $dirs = @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) }
    $args0 = '--hub ' + $Hub
    $sh = New-Object -ComObject WScript.Shell
    try {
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
        $url = Join-Path ([string]@($dirs)[0]) 'Home Cloud.url'
        if ([System.IO.File]::Exists($url) -and [System.IO.File]::Exists($Exe)) {
            if ([System.IO.File]::ReadAllText($url) -match '(?im)^URL=https?://[^/\s]+:8790/') {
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
        Set-HcAppShortcuts -Exe $p.Exe -Hub $hub -WorkDir $p.App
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
    Set-HcAppShortcuts -Exe $p.Exe -Hub $hub -WorkDir $p.App
    if ($first -and -not $script:HcAppNoStart -and $env:HUB_STAGING -ne '1') {
        try { Start-Process -FilePath $p.Exe -ArgumentList @('--hub', $hub) -WorkingDirectory $p.App -WindowStyle Normal -ErrorAction Stop }
        catch { Write-HcLog ('Could not open the Home Cloud app: ' + (Get-HcShortError $_)) 'WARN' }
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

# ------------------------------------------------------------------------------------------------ runtime cycles

function Initialize-HcRuntime {
    param([switch]$NoSyncthingStart)
    $script:Hc = @{
        cfg = $null; config_error = ''; mem = (Read-HcMemory); keeper = (New-HcKeeper -Disabled:$NoSyncthingStart)
        snap = $null; computed = $null; last_saved = ''; action_cache = [ordered]@{}; update_ready = $false
        logged_state = ''; status_seq = 0
        samples = (New-Object System.Collections.Generic.List[object]); progress = $null
        upload_tracker = (New-HcUploadTracker); upload_note = $null
        peaks = (New-HcSampleMap)                    # batch percent per side / folder (Get-HcBatchPct)
        engines = @(); engines_key = ''              # full trading engines on this PC (Get-HcLocalEngines)
        ro_since = (New-HcSampleMap)                 # receive-only folder id -> since when it is settled and clean
        ro_reverted = (New-HcSampleMap)              # folder id -> changes undone from the tray ("server copy wins")
        ro_files = (New-HcSampleMap)                 # folder id -> @{ at; files } (local changes, for the tray review)
        autostarts = ''                              # money-8: parked autostarts ('' = none parked), for the report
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
    $out.report = $report
    $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes((ConvertTo-HcJson $report))
    $resp = Invoke-HcHubHttp -Cfg $cfg -Method POST -Path 'api/agent/report' -Body $bytes -TimeoutMs 10000
    $reply = Read-HcHubReply $resp
    $out.reply = $reply
    $wasJoined = -not $mem.not_joined
    Update-HcHubObservation -Mem $mem -Reply $reply -Now $now
    if ($reply.kind -eq 'fail') { Write-HcLogLimited 'report-fail' ('Report to the hub failed: ' + $reply.error) }
    elseif ($reply.kind -eq 'not_joined' -and $wasJoined) { Write-HcLog 'The hub does not know this device (403 unknown device)' 'WARN' }
    if ($reply.kind -eq 'ok') {
        $new = Select-HcNewNotifications -Notify $reply.notify -Mem $mem -DefaultUrl ($cfg.hub + '#chat')
        $ids = New-Object System.Collections.Generic.List[string]
        foreach ($n in $new) {
            $ids.Add($n.id)
            if ($Shared -and $Shared.HasTray) { $Shared.Balloons.Enqueue($n) }
            Write-HcLog ('Message {0}: {1} - {2}' -f $n.id, $n.title, $n.text)
        }
        $out.notified = $ids.ToArray()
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
        } catch {
            Write-HcLogLimited ('loop:' + (Get-HcShortError $_)) ('Agent loop error: ' + (Get-HcShortError $_)) 'ERROR'
        }
        Start-Sleep -Milliseconds 250
    }
    Save-HcMemory $script:Hc.mem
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
    $rc = Invoke-HcReportCycle
    Save-HcMemory $script:Hc.mem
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

function Invoke-HcMain {
    param([switch]$OnceMode, [switch]$NoTrayMode, [switch]$NoStartMode)
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    [System.Net.ServicePointManager]::Expect100Continue = $false
    if ($OnceMode) {
        try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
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
    $code = @(Invoke-HcMain -OnceMode:$Once -NoTrayMode:$NoTray -NoStartMode:$NoSyncthingStart)[-1]
    # the tray's worker runspace may still be winding down; end the process for sure
    if (-not $Once -and -not $NoTray) { [Environment]::Exit([int]$code) }
    exit ([int]$code)
}
