<#
    Home Cloud - add this computer (spec 6.2, addendum H1/H8/H11). Rendered by the hub for ONE join code:
        irm http://asus.<tailnet>.ts.net:8790/join/K7Q2-M9XD.ps1 | iex
    (asus's full MagicDNS name: a bare "asus" may be answered by a LAN DNS suffix, which the join refuses.)
    Run it in a normal PowerShell window (not as admin, not through Claude). Re-running repairs (idempotent).

    What it does: checks it may run, finds the APPLICATIONS folder, stops old local engines (asks first),
    parks the old trading apps' scheduled tasks / Startup entries until the guarded code is here, installs Syncthing + the Home Cloud agent into %USERPROFILE%\HomeCloudAgent, writes the ignore files,
    pairs with asus, writes client.json, the Startup + Desktop shortcuts, starts the agent (the agent starts
    Syncthing), shows progress bars for the files left to upload / download, and runs the receive-only review
    (spec 3.6) for folders that start receive-only.

    Parameters (normally none; the hub renders everything):
      -Server <host:port>       the hub (default: rendered, e.g. asus.<tailnet>.ts.net:8790)
      -ClientHome <dir>         default %USERPROFILE%\HomeCloudAgent
      -NoAutostart              no Startup\Home Cloud.lnk
      -NoShortcuts              no Desktop shortcuts
      -DirectAddress <tcp://h:p>   the address this PC dials for asus (default: the addresses asus reports)
      -GuiAddress <127.0.0.1:p>    local Syncthing GUI/REST address (default: first free 127.0.0.1:8384-8399)
      -ListenAddress <tcp://127.0.0.1:p>   local Syncthing listen address (default tcp://127.0.0.1:22000)
      -AppsPath <dir>           the APPLICATIONS folder (overrides the path typed on the dashboard)
      -Library                  define the functions only (tests dot-source the script); runs nothing

    Staging-only hooks (honoured only when HUB_STAGING=1):
      HOMECLOUD_TEST_DESKTOP / HOMECLOUD_TEST_STARTUP   Desktop / Startup folders (default under the test
                                                        %USERPROFILE% / %APPDATA%)
      HOMECLOUD_TEST_ANSWERS        answers instead of prompts, e.g. "engines=Y;apps=S;files=M"
      HOMECLOUD_TEST_ENGINE_PORTS   check local engines on these ports, e.g. "rt=18896;hanko=18897"
      HOMECLOUD_TEST_TASKS_FILE     fake scheduled tasks (JSON [{"TaskPath","TaskName","State","Deny"}]); staging
                                    never calls the real ScheduledTasks cmdlets
      HOMECLOUD_TAILSCALE_EXE       tailscale.exe stand-in (read-only "status --json")
      HOMECLOUD_TEST_WAIT_S         how long to wait for the first sync (default 300)
    In staging every written path must be outside the real profile's HomeCloudAgent, Cloud, Home Cloud, Desktop,
    Documents, OneDrive, AppData and APPLICATIONS, and the hub must be on 127.0.0.1 (not a live port).

    v2 (H12 / H13 / H14.6, the cloud drive):
      - a new PC's files folder is %USERPROFILE%\Home Cloud (a re-run keeps the folder this PC already has; the agent
        moves an EMPTY old folder there by itself, never one with the owner's files);
      - the folders get the PC ignore layout (ignore/<kind>/pc.txt: the mandatory rules + the keep section). The keep
        list .stkeep is written FIRST: on a PC that already has files it lists every top-level entry there now, so
        nothing on this PC changes; everything else in the cloud stays cloud-only until it is opened or kept;
      - the desktop app "Home Cloud" is installed from the hub (agent.ps1 -InstallApp; a failure is not fatal - the
        agent installs it later by itself); Desktop shortcuts "Home Cloud" (the app) and "Home Cloud Files";
      - client.json "shortcuts": false with -NoShortcuts (the agent then never makes shortcuts either).

    This file is pure ASCII on purpose (PowerShell 5.1 reads BOM-less files in the ANSI code page).
#>
[CmdletBinding()]
param(
    [string]$Server = '',
    [string]$ClientHome = '',
    [switch]$NoAutostart,
    [switch]$NoShortcuts,
    [string]$DirectAddress = '',
    [string]$GuiAddress = '',
    [string]$ListenAddress = '',
    [string]$AppsPath = '',
    [switch]$Library
)

# ------------------------------------------------------------------------------------------------ rendered values
# The hub replaces these placeholders (single-quoted, so the unrendered template still parses).
$script:HcRendered = @{
    Code        = '__HC_CODE__'
    Server      = '__HC_SERVER__'
    StSha256    = '__HC_ST_SHA256__'
    StVersion   = '__HC_ST_VERSION__'
    StSize      = '__HC_ST_SIZE__'
    WantFiles   = '__HC_WANT_FILES__'
    WantApps    = '__HC_WANT_APPS__'
    AppsPathB64 = '__HC_APPS_PATH_B64__'
    Expires     = '__HC_EXPIRES__'
    HubVersion  = '__HC_HUB_VERSION__'
}

$script:HcLivePorts = @(8770, 8771, 8784, 9770, 9771, 9784, 8790, 9700)
$script:HcBarWidth = 30
$script:HcRateWindowS = 60
$script:HcRateMinSpanS = 5
$script:HcLogPath = ''
$script:HcHubBase = ''
$script:HcHubPin = $null          # @{ base; host }: the hub's checked Tailscale address (Resolve-HcServerPin)
$script:HcEngineWaitS = 15        # an engine being stopped: wait this long for it to go
$script:HcEngineSettleS = 8       # ... then it must stay down this long (RT's supervisor restarts after ~5 s)
$script:HcUtf8 = New-Object System.Text.UTF8Encoding($false)
$script:HcSecretPattern = '(?i)apikey|api-key|password|token|secret'
$script:HcParkPattern = 'Reverse Trading|Hankotrade'   # money-8: autostarts parked until the guarded code is here
$script:HcParkSuffix = '.homecloud-disabled'           # (same record and suffix as INTEGRATION-REPORT L5 step 4 / L8)
# v2 (H12): the cloud drive. The same values as agent.ps1 and the hub (U12 pairing.FILES_DIR_NAME / ignore.py).
$script:HcFilesDirName = 'Home Cloud'                  # a new PC's files folder: %USERPROFILE%\Home Cloud
$script:HcKeepMarker = '// ==== Home Cloud keep section'
$script:HcKeepEscape = '|'
$script:HcKeepSpecial = '[]{}*?!,|'
$script:HcMarkerNames = @('.stfolder', '.stignore', '.stkeep', '.stglobalignore', '.stversions')
$script:HcKeepHeader = @(
    '// Home Cloud keep list of this computer: what it keeps (downloads and uploads) at the top level of this',
    '// folder. Written by the Home Cloud agent; never synced. Everything not listed stays in the cloud only.')

# ------------------------------------------------------------------------------------------------ small helpers

function Get-HcNow { return [int64][Math]::Floor(([DateTimeOffset]::UtcNow).ToUnixTimeMilliseconds() / 1000) }

function Get-HcShortError {
    param($ErrorObject)
    $e = $ErrorObject
    if ($e -is [System.Management.Automation.ErrorRecord]) { $e = $e.Exception }
    while ($e -and $e.InnerException -and ($e -is [System.Management.Automation.MethodInvocationException])) { $e = $e.InnerException }
    $t = if ($e) { [string]$e.Message } else { [string]$ErrorObject }
    $t = ($t -replace '\s+', ' ').Trim()
    if ($t.Length -gt 300) { $t = $t.Substring(0, 300) }
    return $t
}

function Write-HcLog {
    param([string]$Text)
    if (-not $script:HcLogPath) { return }
    if ($Text -match $script:HcSecretPattern -and $Text -notmatch '^(Paired|Pairing)') { $Text = '[line hidden: it mentioned a secret]' }
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Text
    try { [System.IO.File]::AppendAllText($script:HcLogPath, $line + "`r`n", $script:HcUtf8) } catch { }
}

function Write-HcSay {
    param([string]$Text, [string]$Color = '')
    if ($Color) { Write-Host $Text -ForegroundColor $Color } else { Write-Host $Text }
    Write-HcLog $Text
}

function Write-HcStep { param([string]$Text) Write-HcSay ('- ' + $Text) }
function Write-HcWarn { param([string]$Text) Write-HcSay ('  ! ' + $Text) 'Yellow' }
function Write-HcFail { param([string]$Text) Write-HcSay ('Home Cloud: ' + $Text) 'Red' }

function Format-HcBytes {
    param([double]$Bytes)
    $n = [double]$Bytes
    $units = @('B', 'KB', 'MB', 'GB', 'TB')
    $i = 0
    while ([Math]::Abs($n) -ge 1000 -and $i -lt 4) { $n = $n / 1000.0; $i++ }
    if ($i -eq 0) { return ('{0} B' -f [int64]$n) }
    if ($n -ge 10) { return ('{0:0} {1}' -f $n, $units[$i]) }
    return ('{0:0.0} {1}' -f $n, $units[$i])
}

function Format-HcEta {
    param($Seconds)
    if ($null -eq $Seconds) { return '' }
    $s = [int64]$Seconds
    if ($s -lt 90) { return ('{0} s' -f $s) }
    if ($s -lt 5400) { return ('{0} min' -f [int64][Math]::Round($s / 60.0)) }
    return ('{0:0.0} h' -f ($s / 3600.0))
}

function Get-HcPct {
    <# H11: byte-weighted percent done; 100 only when nothing at all is left, otherwise at most 99.9 #>
    param([int64]$NeedBytes, [int64]$GlobalBytes, [int64]$NeedItems = 0)
    if ($NeedBytes -le 0 -and $NeedItems -le 0) { return [double]100 }
    if ($GlobalBytes -le 0) { return [double]0 }
    $p = 100.0 * (1.0 - ([double]$NeedBytes / [double]$GlobalBytes))
    if ($p -lt 0) { $p = 0.0 }
    if ($p -gt 100) { $p = 100.0 }
    $p = [Math]::Floor($p * 10) / 10.0
    if ($p -gt 99.9) { $p = 99.9 }
    return [double]$p
}

function Format-HcBar {
    param([double]$Pct, [int]$Width = 30)
    $p = [Math]::Max(0.0, [Math]::Min(100.0, $Pct))
    $full = [int][Math]::Floor($Width * $p / 100.0)
    if ($p -lt 100 -and $full -ge $Width) { $full = $Width - 1 }
    return ('[' + ('#' * $full) + ('.' * ($Width - $full)) + ']')
}

function Format-HcLeft {
    <# "12 files, 38 MB left, ~15 s" or "Up to date" #>
    param([int64]$Items, [int64]$Bytes, $EtaS = $null, [switch]$Estimating)
    if ($Items -le 0 -and $Bytes -le 0) { return 'Up to date' }
    $t = '{0} file{1}, {2} left' -f $Items, $(if ($Items -eq 1) { '' } else { 's' }), (Format-HcBytes $Bytes)
    if ($null -ne $EtaS) { $t += (', ~' + (Format-HcEta $EtaS)) } elseif ($Estimating) { $t += ', estimating...' }
    return $t
}

function Format-HcProgressLine {
    <# "Upload to asus   [#####.....]  57.1%  12 files, 38 MB left, ~15 s" #>
    param([string]$Label, [double]$Pct, [int64]$Items, [int64]$Bytes, $EtaS = $null, [switch]$Estimating)
    return ('{0,-16} {1} {2,5:0.0}%  {3}' -f $Label, (Format-HcBar $Pct $script:HcBarWidth), $Pct,
        (Format-HcLeft -Items $Items -Bytes $Bytes -EtaS $EtaS -Estimating:$Estimating))
}

function Add-HcSample {
    <# H11 rate window: keep (t, up_bytes, down_bytes) for the last 60 s; returns @{up_rate; down_rate; up_eta; down_eta} #>
    param($Samples, [double]$T, [int64]$Up, [int64]$Down)
    [void]$Samples.Add(@{ t = $T; up = $Up; down = $Down })
    while ($Samples.Count -gt 1 -and ($T - $Samples[0].t) -gt $script:HcRateWindowS) { $Samples.RemoveAt(0) }
    $r = @{ up_rate = $null; down_rate = $null; up_eta = $null; down_eta = $null }
    if ($Samples.Count -lt 2) { return $r }
    $first = $Samples[0]; $last = $Samples[$Samples.Count - 1]
    $span = $last.t - $first.t
    if ($span -lt $script:HcRateMinSpanS) { return $r }
    $ur = ($first.up - $last.up) / $span
    $dr = ($first.down - $last.down) / $span
    if ($ur -gt 0) { $r.up_rate = [int64]$ur; if ($Up -gt 0) { $r.up_eta = [int64][Math]::Ceiling($Up / $ur) } }
    if ($dr -gt 0) { $r.down_rate = [int64]$dr; if ($Down -gt 0) { $r.down_eta = [int64][Math]::Ceiling($Down / $dr) } }
    return $r
}

function Test-HcBytesEqual {
    param([byte[]]$A, [byte[]]$B)
    if ($null -eq $A -or $null -eq $B) { return ($null -eq $A -and $null -eq $B) }
    if ($A.Length -ne $B.Length) { return $false }
    return ([Convert]::ToBase64String($A) -ceq [Convert]::ToBase64String($B))
}

function Get-HcSha256 {
    param([byte[]]$Bytes, [string]$Path = '')
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        if ($Path) {
            $fs = [System.IO.File]::OpenRead($Path)
            try { $h = $sha.ComputeHash($fs) } finally { $fs.Close() }
        } else { $h = $sha.ComputeHash($Bytes) }
    } finally { $sha.Dispose() }
    return (($h | ForEach-Object { $_.ToString('X2') }) -join '')
}

function ConvertTo-HcJson {
    param($Value)
    return (ConvertTo-Json -InputObject $Value -Depth 10 -Compress)
}

function ConvertFrom-HcB64 {
    param([string]$Text)
    if (-not $Text -or $Text.StartsWith('__')) { return '' }
    try { return [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Text)) } catch { return '' }
}

function Get-HcSlug {
    param([string]$Text, [int]$Max = 40)
    $s = ($Text.ToLowerInvariant() -replace '[^a-z0-9]+', '-').Trim('-')
    if ($s.Length -gt $Max) { $s = $s.Substring(0, $Max).Trim('-') }
    return $s
}

function New-HcRandom {
    param([int]$Length = 32)
    $alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $buf = New-Object byte[] ($Length * 2)
    $rng.GetBytes($buf)
    $rng.Dispose()
    $sb = New-Object System.Text.StringBuilder
    foreach ($b in $buf) {
        if ($b -lt 248) { [void]$sb.Append($alphabet[$b % 62]) }     # 248 = 4*62: no modulo bias
        if ($sb.Length -ge $Length) { break }
    }
    while ($sb.Length -lt $Length) { [void]$sb.Append('x') }
    return $sb.ToString()
}

function Write-HcFileAtomic {
    param([string]$Path, [byte[]]$Bytes)
    $dir = [System.IO.Path]::GetDirectoryName($Path)
    if (-not [System.IO.Directory]::Exists($dir)) { [void][System.IO.Directory]::CreateDirectory($dir) }
    $tmp = $Path + '.hctmp'
    [System.IO.File]::WriteAllBytes($tmp, $Bytes)
    if ([System.IO.File]::Exists($Path)) { [System.IO.File]::Delete($Path) }
    [System.IO.File]::Move($tmp, $Path)
}

function Write-HcText {
    <# UTF-8 without BOM #>
    param([string]$Path, [string]$Text)
    Write-HcFileAtomic -Path $Path -Bytes ($script:HcUtf8.GetBytes($Text))
}

# ------------------------------------------------------------------------------------------------ HTTP

function Invoke-HcHttp {
    <# Returns @{status; bytes; text; headers; error}. Never throws; 4xx/5xx bodies are returned. No proxy. #>
    param([string]$Method = 'GET', [string]$Url, [byte[]]$Body = $null, [hashtable]$Headers = @{},
          [int]$TimeoutMs = 15000, [string]$OutFile = '', [string]$Activity = '', [int64]$ExpectBytes = 0)
    $res = @{ status = 0; bytes = $null; text = ''; headers = @{}; error = '' }
    $resp = $null
    try {
        $hostHeader = ''
        if ($script:HcHubPin -and $script:HcHubBase -and $Url.StartsWith($script:HcHubBase, [StringComparison]::OrdinalIgnoreCase)) {
            # the hub: to its checked Tailscale address (Resolve-HcServerPin), with the name as Host header
            $hostHeader = [string]$script:HcHubPin.host
            $Url = [string]$script:HcHubPin.base + $Url.Substring($script:HcHubBase.Length)
        }
        $req = [System.Net.HttpWebRequest][System.Net.WebRequest]::Create($Url)
        $req.Method = $Method
        if ($hostHeader) { $req.Host = $hostHeader }
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = [Math]::Max($TimeoutMs, 30000)
        $req.Proxy = $null
        $req.AllowAutoRedirect = $false
        $req.KeepAlive = $false
        foreach ($k in @($Headers.Keys)) {
            if ($k -ieq 'Content-Type') { $req.ContentType = [string]$Headers[$k] } else { $req.Headers[[string]$k] = [string]$Headers[$k] }
        }
        if ($null -ne $Body) {
            if (-not $req.ContentType) { $req.ContentType = 'application/json' }
            $req.ContentLength = $Body.Length
            $rs = $req.GetRequestStream()
            try { $rs.Write($Body, 0, $Body.Length) } finally { $rs.Close() }
        } elseif ($Method -ne 'GET' -and $Method -ne 'HEAD') { $req.ContentLength = 0 }
        try { $resp = $req.GetResponse() }
        catch {
            $we = $_.Exception
            while ($we -and -not ($we -is [System.Net.WebException])) { $we = $we.InnerException }
            if ($we -and $we.Response) { $resp = $we.Response } else { throw }
        }
        $res.status = [int]$resp.StatusCode
        foreach ($h in $resp.Headers.AllKeys) { $res.headers[$h.ToLowerInvariant()] = $resp.Headers[$h] }
        $stream = $resp.GetResponseStream()
        try {
            if ($OutFile -and $res.status -eq 200) {
                $fs = [System.IO.File]::Create($OutFile)
                try {
                    $buf = New-Object byte[] 262144
                    $total = [int64]0
                    $lastShow = [DateTime]::UtcNow.AddSeconds(-1)
                    while (($n = $stream.Read($buf, 0, $buf.Length)) -gt 0) {
                        $fs.Write($buf, 0, $n)
                        $total += $n
                        if ($Activity -and ([DateTime]::UtcNow - $lastShow).TotalMilliseconds -ge 400) {
                            $lastShow = [DateTime]::UtcNow
                            $pct = 0
                            if ($ExpectBytes -gt 0) { $pct = [int][Math]::Min(100, [Math]::Floor(100.0 * $total / $ExpectBytes)) }
                            Write-Progress -Id 3 -Activity $Activity -Status ('{0} of {1}' -f (Format-HcBytes $total), (Format-HcBytes $ExpectBytes)) -PercentComplete $pct
                        }
                    }
                } finally { $fs.Close() }
                if ($Activity) { Write-Progress -Id 3 -Activity $Activity -Completed }
            } else {
                $ms = New-Object System.IO.MemoryStream
                $stream.CopyTo($ms)
                $res.bytes = $ms.ToArray()
                $res.text = [System.Text.Encoding]::UTF8.GetString($res.bytes)
            }
        } finally { $stream.Close() }
    } catch {
        $res.error = Get-HcShortError $_
    } finally {
        if ($resp) { try { $resp.Close() } catch { } }
    }
    return $res
}

function Invoke-HcJson {
    <# JSON call. Returns @{ok; status; data; error; text; headers} #>
    param([string]$Method = 'GET', [string]$Url, $BodyObject = $null, [hashtable]$Headers = @{}, [int]$TimeoutMs = 15000)
    $b = $null
    if ($null -ne $BodyObject) { $b = $script:HcUtf8.GetBytes((ConvertTo-HcJson $BodyObject)) }
    $r = Invoke-HcHttp -Method $Method -Url $Url -Body $b -Headers $Headers -TimeoutMs $TimeoutMs
    $out = @{ ok = ($r.status -ge 200 -and $r.status -lt 300); status = $r.status; data = $null; error = $r.error; text = $r.text; headers = $r.headers }
    if ($r.text -and $r.text.Trim()) {
        try { $out.data = ConvertFrom-Json $r.text } catch { $out.data = $null }
    }
    if (-not $out.ok -and -not $out.error) {
        $msg = ''
        if ($out.data -and ($out.data.PSObject.Properties.Name -contains 'error')) { $msg = [string]$out.data.error }
        if (-not $msg) { $msg = ($r.text -replace '\s+', ' ').Trim() }
        if ($msg.Length -gt 300) { $msg = $msg.Substring(0, 300) }
        $out.error = ('HTTP {0}: {1}' -f $r.status, $msg)
    }
    return $out
}

function Invoke-HcHub {
    param([string]$Method = 'GET', [string]$Path, $BodyObject = $null, [int]$TimeoutMs = 20000)
    $h = @{}
    if ($Method -ne 'GET') { $h['X-HUB'] = '1' }
    return Invoke-HcJson -Method $Method -Url ($script:HcHubBase + $Path.TrimStart('/')) -BodyObject $BodyObject -Headers $h -TimeoutMs $TimeoutMs
}

function Invoke-HcSt {
    param([string]$Method = 'GET', [string]$Path, $BodyObject = $null, [int]$TimeoutMs = 10000)
    return Invoke-HcJson -Method $Method -Url ($script:HcGuiBase + $Path) -BodyObject $BodyObject -Headers @{ 'X-API-Key' = $script:HcApiKey } -TimeoutMs $TimeoutMs
}

function Get-HcProp {
    <# property of a PSCustomObject (or hashtable) or $Default #>
    param($Obj, [string]$Name, $Default = $null)
    if ($null -eq $Obj) { return $Default }
    if ($Obj -is [System.Collections.IDictionary]) { if ($Obj.Contains($Name)) { return $Obj[$Name] } else { return $Default } }
    $p = $Obj.PSObject.Properties[$Name]
    if ($null -eq $p) { return $Default }
    return $p.Value
}

# ------------------------------------------------------------------------------------------------ refusal + guards

function Get-HcAncestorNames {
    <# names of the parent, grandparent, ... of this process (stops at a reused pid) #>
    $names = New-Object System.Collections.Generic.List[string]
    try {
        $all = @{}
        foreach ($p in @(Get-CimInstance -ClassName Win32_Process -Property ProcessId, ParentProcessId, Name, CreationDate -ErrorAction Stop)) {
            $all[[int]$p.ProcessId] = $p
        }
        $cur = $all[[int]$PID]
        $seen = @{}
        for ($i = 0; $i -lt 40 -and $null -ne $cur; $i++) {
            $ppid = [int]$cur.ParentProcessId
            if ($ppid -le 0 -or $seen.ContainsKey($ppid)) { break }
            $seen[$ppid] = $true
            $par = $all[$ppid]
            if ($null -eq $par) { break }
            if ($par.CreationDate -and $cur.CreationDate -and $par.CreationDate -gt $cur.CreationDate) { break }
            $names.Add([string]$par.Name)
            $cur = $par
        }
    } catch { $names.Add('?unknown') }
    return , $names.ToArray()
}

function Test-HcUnderClaude {
    <# '' when fine, else why not (spec 6.2 step 0) #>
    param([string[]]$Ancestors, [string]$ClaudeCode)
    if ($ClaudeCode) { return 'CLAUDECODE is set (this window belongs to Claude Code)' }
    foreach ($n in @($Ancestors)) {
        if ($n -ieq 'claude.exe' -or $n -ieq 'claude') { return 'it was started from Claude (claude.exe)' }
    }
    return ''
}

function Test-HcElevated {
    try {
        $p = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
        return [bool]$p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch { return $false }
}

function Test-HcRendered { return ($script:HcRendered.Code -match '^[A-Z0-9]{4}-[A-Z0-9]{4}$') }

function Resolve-HcServer {
    param([string]$Param, [string]$Rendered)
    $s = $Param
    if (-not $s) { $s = $Rendered }
    $s = ($s -replace '^https?://', '').Trim().TrimEnd('/')
    if ($s -notmatch '^[A-Za-z0-9.\-]+:\d{1,5}$') { return '' }
    return $s
}

function Test-HcStagingServer {
    <# staging: the hub must be a local test instance, never a live port #>
    param([string]$Server)
    $parts = $Server.Split(':')
    $h = $parts[0].ToLowerInvariant()
    $port = [int]$parts[1]
    if ($h -ne '127.0.0.1' -and $h -ne 'localhost') { return ('staging: the hub must be 127.0.0.1, not ' + $h) }
    if ($script:HcLivePorts -contains $port) { return ('staging: port {0} is a live port' -f $port) }
    return ''
}

function Get-HcRealProfile {
    try { $p = [Environment]::GetFolderPath('UserProfile') } catch { $p = '' }
    if (-not $p) { $p = 'C:\Users\' + $env:USERNAME }
    return $p.TrimEnd('\')
}

function Get-HcFullPath {
    param([string]$Path)
    if (-not $Path) { return '' }
    try { return ([System.IO.Path]::GetFullPath($Path)).TrimEnd('\') } catch { return $Path.TrimEnd('\') }
}

function Test-HcInside {
    param([string]$Child, [string]$Parent)
    $c = (Get-HcFullPath $Child).ToLowerInvariant()
    $p = (Get-HcFullPath $Parent).ToLowerInvariant()
    if (-not $c -or -not $p) { return $false }
    return ($c -eq $p -or $c.StartsWith($p + '\'))
}

function Get-HcStagingForbidden {
    $real = Get-HcRealProfile
    $list = New-Object System.Collections.Generic.List[string]
    foreach ($n in @('HomeCloudAgent', 'Cloud', 'Home Cloud', 'OneDrive', 'Desktop', 'Documents', 'AppData', 'APPLICATIONS', 'ServerHub',
                     'ReverseTradingGateway', 'ServerApps', 'Downloads')) { $list.Add((Join-Path $real $n)) }
    foreach ($sf in @('Desktop', 'Startup', 'MyDocuments')) {
        try { $p = [Environment]::GetFolderPath($sf) } catch { $p = '' }
        if ($p) { $list.Add($p) }
    }
    return , $list.ToArray()
}

function Test-HcStagingPaths {
    <# '' when every path is outside the real profile's live folders; else the reason #>
    param([string[]]$Paths)
    $real = Get-HcRealProfile
    if ((Get-HcFullPath $env:USERPROFILE) -ieq (Get-HcFullPath $real)) { return 'staging needs a test USERPROFILE (it is the real profile)' }
    $bad = Get-HcStagingForbidden
    foreach ($p in @($Paths)) {
        if (-not $p) { continue }
        foreach ($b in $bad) {
            if (Test-HcInside $p $b) { return ('staging: {0} is inside the live folder {1}' -f $p, $b) }
        }
    }
    return ''
}

function Get-HcDesktop {
    if ($env:HUB_STAGING -eq '1') {
        if ($env:HOMECLOUD_TEST_DESKTOP) { return (Get-HcFullPath $env:HOMECLOUD_TEST_DESKTOP) }
        return (Join-Path $env:USERPROFILE 'Desktop')
    }
    $d = [Environment]::GetFolderPath('Desktop')
    if (-not $d) { $d = Join-Path $env:USERPROFILE 'Desktop' }
    return $d
}

function Get-HcStartup {
    if ($env:HUB_STAGING -eq '1') {
        if ($env:HOMECLOUD_TEST_STARTUP) { return (Get-HcFullPath $env:HOMECLOUD_TEST_STARTUP) }
        return (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup')
    }
    $s = [Environment]::GetFolderPath('Startup')
    if (-not $s) { $s = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup' }
    return $s
}

function Get-HcAnswer {
    <# staging: from HOMECLOUD_TEST_ANSWERS ("k=v;k=v"); interactive: Read-Host until an allowed answer;
       non-interactive: the default ('' = no answer). #>
    param([string]$Key, [string]$Prompt, [string[]]$Allowed, [string]$Default = '')
    if ($env:HUB_STAGING -eq '1' -and $null -ne $env:HOMECLOUD_TEST_ANSWERS) {
        foreach ($pair in ($env:HOMECLOUD_TEST_ANSWERS -split ';')) {
            $kv = $pair -split '=', 2
            if ($kv.Count -eq 2 -and $kv[0].Trim() -ieq $Key) {
                $v = $kv[1].Trim().ToUpperInvariant()
                Write-HcLog ('answer for {0} (test): {1}' -f $Key, $v)
                if ($Allowed -contains $v) { return $v }
            }
        }
        return $Default
    }
    $interactive = [Environment]::UserInteractive
    try { if ([Console]::IsInputRedirected) { $interactive = $false } } catch { }
    if (-not $interactive) { return $Default }
    for ($i = 0; $i -lt 20; $i++) {
        $a = ''
        try { $a = [string](Read-Host $Prompt) } catch { return $Default }
        $a = $a.Trim().ToUpperInvariant()
        if (-not $a -and $Default) { return $Default }
        if ($a) { $a = $a.Substring(0, 1) }
        if ($Allowed -contains $a) { Write-HcLog ('answer for {0}: {1}' -f $Key, $a); return $a }
        Write-Host ('  Please type ' + ($Allowed -join ' or ') + '.')
    }
    return $Default
}

# ------------------------------------------------------------------------------------------------ detection (step 1)

function Test-HcIsReparse {
    param([string]$Path)
    try { return [bool]((Get-Item -LiteralPath $Path -Force -ErrorAction Stop).Attributes -band [IO.FileAttributes]::ReparsePoint) }
    catch { return $false }
}

function Get-HcJunctionTarget {
    param([string]$Path)
    try {
        $t = (Get-Item -LiteralPath $Path -Force -ErrorAction Stop).Target
        $t = @($t) | Where-Object { $_ } | Select-Object -First 1
        if ($t) { return (Get-HcFullPath ([string]$t)) }
    } catch { }
    return ''
}

function Get-HcAppKind {
    <# spec 6.2 fingerprints: rt | hanko | tvc | '' (never opens data\) #>
    param([string]$Dir)
    $has = { param($rel) [System.IO.File]::Exists((Join-Path $Dir $rel)) }
    if (& $has 'app\hanko.py') { return 'hanko' }
    if ((& $has 'app\oanda.py') -and (& $has 'app\account.py') -and (& $has 'app\supervisor.py')) { return 'rt' }
    if ((& $has 'app\runner.py') -and (& $has 'app\layouts.py')) { return 'tvc' }
    return ''
}

function Get-HcAppsIn {
    <# fingerprinted app folders directly inside $Root: @(@{name; path; kind; junction}) #>
    param([string]$Root)
    $out = New-Object System.Collections.Generic.List[object]
    if (-not $Root -or -not [System.IO.Directory]::Exists($Root)) { return $out.ToArray() }
    try { $dirs = [System.IO.Directory]::GetDirectories($Root) } catch { return $out.ToArray() }
    foreach ($d in ($dirs | Sort-Object)) {
        $k = Get-HcAppKind $d
        if ($k) { $out.Add(@{ name = [System.IO.Path]::GetFileName($d); path = $d; kind = $k; junction = (Test-HcIsReparse $d) }) }
    }
    return $out.ToArray()
}

function Find-HcAppDirs {
    <# 3-level search for fingerprinted folders (skips AppData, .git, node_modules, reparse points) #>
    param([string[]]$Roots, [int]$Depth = 3, [int]$MaxDirs = 6000)
    $found = New-Object System.Collections.Generic.List[object]
    $seen = @{}
    $visited = 0
    foreach ($r in @($Roots)) {
        if (-not $r -or -not [System.IO.Directory]::Exists($r)) { continue }
        $queue = New-Object System.Collections.Generic.Queue[object]
        $queue.Enqueue(@($r, 0))
        while ($queue.Count -gt 0 -and $visited -lt $MaxDirs) {
            $item = $queue.Dequeue()
            $dir = [string]$item[0]; $lvl = [int]$item[1]
            $key = $dir.ToLowerInvariant()
            if ($seen.ContainsKey($key)) { continue }
            $seen[$key] = $true
            $visited++
            try { $subs = [System.IO.Directory]::GetDirectories($dir) } catch { continue }
            foreach ($s in $subs) {
                $n = [System.IO.Path]::GetFileName($s)
                if ($n -ieq 'AppData' -or $n -ieq '.git' -or $n -ieq 'node_modules' -or $n.StartsWith('.') -or $n -ieq 'HomeCloudAgent') { continue }
                if (Test-HcIsReparse $s) { continue }
                $k = Get-HcAppKind $s
                if ($k) {
                    if (-not $seen.ContainsKey('app:' + $s.ToLowerInvariant())) {
                        $seen['app:' + $s.ToLowerInvariant()] = $true
                        $found.Add(@{ name = $n; path = $s; kind = $k; parent = $dir })
                    }
                    continue
                }
                if ($lvl + 1 -lt $Depth) { $queue.Enqueue(@($s, $lvl + 1)) }
            }
        }
    }
    return $found.ToArray()
}

function Find-HcLayout {
    <# spec 6.2 step 1. Returns @{root; created; apps; rt_mode; rt_path; extra(ordered id->path); found(list); source} #>
    param([string]$Typed, [string]$Desktop, [string]$UserProfile, [switch]$NoCreate)
    $res = @{ root = ''; created = $false; apps = @(); rt_mode = 'missing'; rt_path = ''; extra = [ordered]@{}; source = ''; searched = @() }
    $search = @()
    if ($Typed) {
        $res.root = Get-HcFullPath $Typed
        $res.source = 'typed'
    } else {
        $cands = @((Join-Path $Desktop 'APPLICATIONS'), (Join-Path $UserProfile 'APPLICATIONS'),
                   (Join-Path $UserProfile 'Documents\APPLICATIONS'), (Join-Path $UserProfile 'OneDrive\Desktop\APPLICATIONS'))
        $best = ''; $bestN = 0
        foreach ($c in $cands) {
            $n = @(Get-HcAppsIn $c).Count
            if ($n -gt $bestN) { $best = $c; $bestN = $n }
        }
        if ($best) { $res.root = Get-HcFullPath $best; $res.source = 'candidate' }
        else {
            $search = @(Find-HcAppDirs -Roots @($Desktop, (Join-Path $UserProfile 'Documents'), $UserProfile))
            $byParent = @{}
            foreach ($f in $search) {
                $k = $f.parent.ToLowerInvariant()
                if (-not $byParent.ContainsKey($k)) { $byParent[$k] = @{ path = $f.parent; n = 0 } }
                $byParent[$k].n++
            }
            $top = $byParent.Values | Sort-Object -Property @{ Expression = { $_.n }; Descending = $true }, @{ Expression = { $_.path } } | Select-Object -First 1
            if ($top) { $res.root = Get-HcFullPath $top.path; $res.source = 'search' }
            else { $res.root = Get-HcFullPath (Join-Path $Desktop 'APPLICATIONS'); $res.source = 'new' }
        }
    }
    if (-not [System.IO.Directory]::Exists($res.root) -and -not $NoCreate) {
        [void][System.IO.Directory]::CreateDirectory($res.root)
        $res.created = $true
    }
    $apps = @(Get-HcAppsIn $res.root)
    $res.apps = $apps
    $kinds = @{}
    foreach ($a in $apps) { $kinds[$a.kind] = $a }
    # RT location
    $rtIn = $kinds['rt']
    if ($rtIn -and -not $rtIn.junction) { $res.rt_mode = 'inside'; $res.rt_path = $rtIn.path }
    elseif ($rtIn -and $rtIn.junction) {
        $t = Get-HcJunctionTarget $rtIn.path
        $res.rt_mode = 'separate'; $res.rt_path = $(if ($t) { $t } else { $rtIn.path })
    } else {
        # spec 6.2: "separate" = a junction in the root, or one of these two Desktop places; otherwise "missing"
        foreach ($p in @((Join-Path $Desktop 'Reverse Trading APp\Reverse Trading'), (Join-Path $Desktop 'Reverse Trading'))) {
            if ([System.IO.Directory]::Exists($p) -and (Get-HcAppKind $p) -eq 'rt') { $res.rt_mode = 'separate'; $res.rt_path = Get-HcFullPath $p; break }
        }
    }
    if ($res.rt_mode -eq 'separate') { $kinds['rt'] = @{ path = $res.rt_path } }
    # other known apps outside the root -> app-<slug>: only kinds the root does not have, one per kind, and only
    # from the Desktop / Documents search (a copy deep in the profile is more likely a backup than the real app)
    $extraSearch = @(Find-HcAppDirs -Roots @($Desktop, (Join-Path $UserProfile 'Documents')))
    foreach ($f in $extraSearch) {
        if ($f.kind -eq 'rt' -or $kinds.ContainsKey($f.kind) -or (Test-HcInside $f.path $res.root)) { continue }
        if ($res.rt_path -and (Test-HcInside $f.path $res.rt_path)) { continue }
        $id = 'app-' + (Get-HcSlug $f.name 38)
        if ($id -eq 'app-' -or $res.extra.Contains($id)) { continue }
        $res.extra[$id] = Get-HcFullPath $f.path
        $kinds[$f.kind] = $f
    }
    $res.searched = @($search) + @($extraSearch)
    return $res
}

function Test-HcOneDrivePath {
    param([string]$Path)
    $od = @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial) | Where-Object { $_ }
    foreach ($o in $od) { if (Test-HcInside $Path $o) { return $true } }
    return ($Path -match '\\OneDrive( - [^\\]+)?\\')
}

function Set-HcAlwaysKeep {
    <# OneDrive "Always keep on this device" for a folder AND everything in it. With /S attrib treats the last path
       part as a name pattern, so "attrib +P /S /D <root>" would only mark <root> itself: the contents are marked with
       "<root>\*", then the folder (new files inherit it). -U clears an earlier "Free up space". attrib's exit code
       says little (0 for a missing path), so the result is read back: the folder and its first entry must carry
       FILE_ATTRIBUTE_PINNED (0x80000). Returns @{ ok; codes } #>
    param([string]$Root)
    $attrib = Join-Path $env:WINDIR 'System32\attrib.exe'
    $r = $Root.TrimEnd('\')
    $codes = @()
    $first = $null
    try { $first = @([System.IO.Directory]::EnumerateFileSystemEntries($r) | Select-Object -First 1)[0] } catch { }
    if ($first) {
        $a = Invoke-HcExe -Exe $attrib -Arguments ('-U +P /S /D "{0}\*"' -f $r) -TimeoutS 600
        $codes += $a.code
    }
    $b = Invoke-HcExe -Exe $attrib -Arguments ('-U +P "{0}"' -f $r) -TimeoutS 120
    $codes += $b.code
    $ok = (@($codes | Where-Object { $_ -ne 0 }).Count -eq 0)
    foreach ($p in @($r, $first)) {
        if (-not $p) { continue }
        try { if (([int][System.IO.File]::GetAttributes($p) -band 0x80000) -eq 0) { $ok = $false } } catch { $ok = $false }
    }
    return @{ ok = $ok; codes = $codes }
}

function Test-HcTailnetIp {
    <# a Tailscale address (100.64.0.0/10 or fd7a:115c:a1e0::/48) or this PC itself (loopback) #>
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
       HOMECLOUD_TEST_LOCAL_TAILNET=1 / 0 decides. #>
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

function Resolve-HcServerPin {
    <# security: requests go only to a Tailscale address of the server name (or loopback for a local test hub), and
       only while Tailscale is connected on this PC. Off the tailnet a single-label name like "asus" falls back to
       LLMNR / NetBIOS / mDNS, which anyone on the local network can answer - and this script installs what that
       server sends. Other (LAN) answers for the name are ignored: the join talks to the chosen address only.
       @{ error = '' or why not; ip = the address to use (IPv4 first) as text, IPv6 in brackets } #>
    param([string]$HostName)
    $h = ([string]$HostName).Trim().Trim('[', ']')
    $res = @{ error = ''; ip = '' }
    $ips = @()
    $one = $null
    if ([System.Net.IPAddress]::TryParse($h, [ref]$one)) { $ips = @($one) }
    else {
        try { $ips = @([System.Net.Dns]::GetHostAddresses($h)) } catch { $res.error = ('the name {0} cannot be resolved ({1})' -f $h, (Get-HcShortError $_)); return $res }
    }
    if ($ips.Count -eq 0) { $res.error = ('the name {0} cannot be resolved' -f $h); return $res }
    $good = @($ips | Where-Object { Test-HcTailnetIp $_ })
    if ($good.Count -eq 0) {
        $res.error = ('{0} resolves to {1}, which is not a Tailscale address' -f $h, (($ips | ForEach-Object { $_.ToString() }) -join ', '))
        return $res
    }
    $pick = @($good | Where-Object { $_.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork }) + @($good | Where-Object { $_.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork })
    $ip = $pick[0]
    if ($ip.IsIPv4MappedToIPv6) { $ip = $ip.MapToIPv4() }
    if (-not [System.Net.IPAddress]::IsLoopback($ip) -and -not (Test-HcLocalTailnet)) {
        $res.error = ('Tailscale is not connected on this PC (it has no Tailscale address), so {0} cannot be reached safely' -f $h)
        return $res
    }
    if ($ip.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetworkV6) { $res.ip = '[' + ($ip.ToString() -replace '%.*$', '') + ']' }
    else { $res.ip = $ip.ToString() }
    return $res
}

function Test-HcServerOnTailnet {
    <# '' when the server name is on the tailnet (Resolve-HcServerPin), else why not #>
    param([string]$HostName)
    return [string](Resolve-HcServerPin $HostName).error
}

# ------------------------------------------------------------------------------------------------ old engines (step 0)

function Test-HcEngineStatus {
    <# true when /api/status says a standalone engine runs ("mirror" present, "client_mode" absent or false, and not a
       guarded copy that says engine.is_engine = false: such a standby screen never trades) #>
    param([string]$Json)
    try { $o = ConvertFrom-Json $Json } catch { return $false }
    if ($null -eq $o -or -not ($o -is [System.Management.Automation.PSCustomObject])) { return $false }
    $names = @($o.PSObject.Properties.Name)
    if (-not ($names -contains 'mirror')) { return $false }
    if ($names -contains 'client_mode' -and [bool]$o.client_mode) { return $false }
    if ($names -contains 'engine' -and $o.engine -is [System.Management.Automation.PSCustomObject]) {
        $ie = $o.engine.PSObject.Properties['is_engine']
        if ($ie -and $ie.Value -is [bool] -and -not $ie.Value) { return $false }
    }
    return $true
}

function Test-HcEngineOnPort {
    <# true when 127.0.0.1:<Port>/api/status answers as a standalone engine #>
    param([int]$Port)
    $r = Invoke-HcHttp -Url ('http://127.0.0.1:{0}/api/status' -f $Port) -TimeoutMs 3000
    return ($r.status -eq 200 -and (Test-HcEngineStatus $r.text))
}

function Get-HcEnginePorts {
    $map = @{}
    if ($env:HUB_STAGING -eq '1') {
        if (-not $env:HOMECLOUD_TEST_ENGINE_PORTS) { return $map }
        foreach ($pair in ($env:HOMECLOUD_TEST_ENGINE_PORTS -split ';')) {
            $kv = $pair -split '=', 2
            if ($kv.Count -eq 2 -and $kv[1].Trim() -match '^\d+$' -and -not ($script:HcLivePorts -contains [int]$kv[1].Trim())) {
                $map[$kv[0].Trim().ToLowerInvariant()] = [int]$kv[1].Trim()
            }
        }
        return $map
    }
    return @{ rt = 8770; hanko = 8784; tvc = 8771 }
}

function Get-HcEngineLabel {
    param([string]$Kind)
    $l = @{ rt = 'Reverse Trading'; hanko = 'Hankotrade'; tvc = 'Trading View Copy' }[$Kind]
    if ($l) { return $l }
    return $Kind
}

function Get-HcPythonProcs {
    <# python processes whose command line names the folder (only an extra: RT/Hanko started the normal way have
       relative command lines, so the engine itself is found by its port, see Stop-HcOldEngines) #>
    param([string]$Folder)
    $out = @()
    try {
        $f = (Get-HcFullPath $Folder).ToLowerInvariant()
        foreach ($p in @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction Stop)) {
            $cl = [string]$p.CommandLine
            if ($cl -and $cl.ToLowerInvariant().Contains($f)) { $out += $p }
        }
    } catch { }
    return $out
}

function Test-HcPythonName {
    param([string]$Name)
    return ([string]$Name -match '^pythonw?[0-9.]*\.exe$')
}

function Get-HcListenerPid {
    <# the pid that listens on TCP <Port> (0 = not found). Works for processes of other sessions too (boot tasks). #>
    param([int]$Port)
    try {
        $c = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop | Where-Object { $_.OwningProcess -gt 0 })
        if ($c.Count -gt 0) { return [int]$c[0].OwningProcess }
    } catch { }
    try {
        foreach ($l in @(& netstat.exe -ano -p TCP)) {
            if ([string]$l -match ('^\s*TCP\s+\S+:{0}\s+\S+\s+LISTENING\s+(\d+)\s*$' -f $Port)) { return [int]$Matches[1] }
        }
    } catch { }
    return 0
}

function Get-HcProcInfo {
    <# Win32_Process of a pid ($null when gone). Name and ParentProcessId are readable for every session; CommandLine
       and ExecutablePath may be empty for a process of another session (an S4U boot task). #>
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $null }
    try { return (Get-CimInstance Win32_Process -Filter ('ProcessId={0}' -f $ProcessId) -ErrorAction Stop | Select-Object -First 1) }
    catch { return $null }
}

function Test-HcPidAlive {
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $false }
    return ($null -ne (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue))
}

function Get-HcPythonChain {
    <# The python process listening for an engine and its python ancestors, listener first: the server, a venv
       launcher (Scripts\python.exe starts the real python as its child), the supervisor and its launcher. Stops at the
       first non-python ancestor (cmd.exe of start.bat, svchost of a task, explorer), at a python ancestor whose
       command line is readable and is not an app's (app.supervisor / app.ramwatch / app.runner / server.py: some other
       python program only started it) and at a parent that is younger than its child (the real parent ended and
       Windows gave its pid to another program). Never this window. #>
    param([int]$ProcessId, [int]$Max = 6)
    $chain = @()
    $p = Get-HcProcInfo $ProcessId
    while ($p -and $chain.Count -lt $Max) {
        if (-not (Test-HcPythonName ([string]$p.Name)) -or [int]$p.ProcessId -eq $PID) { break }
        $cl = [string]$p.CommandLine
        if ($chain.Count -gt 0 -and $cl -and $cl -notmatch '(?i)app[\\.](supervisor|ramwatch|runner)|server\.py') { break }
        $chain += $p
        $pp = Get-HcProcInfo ([int]$p.ParentProcessId)
        if ($pp -and $p.CreationDate -and $pp.CreationDate -and $pp.CreationDate -gt $p.CreationDate) { break }
        $p = $pp
    }
    return $chain
}

function Get-HcEnginePython {
    <# the python to run "-m app.supervisor stop" with: the engine's own (when Windows lets us read its path), else
       python.exe from PATH (not the WindowsApps store stub), else the py launcher. @{exe; pre} or $null #>
    param($Procs)
    foreach ($p in @($Procs)) {
        if ($null -eq $p) { continue }
        $e = [string]$p.ExecutablePath
        if ($e -and (Test-HcPythonName ([System.IO.Path]::GetFileName($e))) -and [System.IO.File]::Exists($e)) {
            $console = Join-Path ([System.IO.Path]::GetDirectoryName($e)) 'python.exe'
            if ([System.IO.File]::Exists($console)) { $e = $console }
            return @{ exe = $e; pre = '' }
        }
    }
    foreach ($n in @('python.exe', 'py.exe')) {
        try {
            $c = @(Get-Command $n -CommandType Application -ErrorAction Stop | Where-Object { $_.Source -and $_.Source -notmatch '\\WindowsApps\\' })
            if ($c.Count -gt 0) { return @{ exe = [string]$c[0].Source; pre = $(if ($n -eq 'py.exe') { '-3 ' } else { '' }) } }
        } catch { }
    }
    return $null
}

function Get-HcLayoutApps {
    <# every fingerprinted app folder of a Find-HcLayout result: the root's apps, a separate RT, the extras #>
    param($Layout)
    $list = @()
    if ($null -eq $Layout) { return $list }
    $list += @($Layout.apps | Where-Object { $null -ne $_ })
    if ($Layout.rt_mode -eq 'separate' -and $Layout.rt_path) { $list += @{ name = 'Reverse Trading'; path = $Layout.rt_path; kind = 'rt' } }
    foreach ($k in @($Layout.extra.Keys)) {
        $p = [string]$Layout.extra[$k]
        $kind = Get-HcAppKind $p
        if ($kind) { $list += @{ name = [System.IO.Path]::GetFileName($p); path = $p; kind = $kind } }
    }
    return $list
}

function Get-HcAppTaskNames {
    <# names of scheduled tasks that look like they start this app (never in staging) #>
    param([string]$Kind)
    if ($env:HUB_STAGING -eq '1') { return @() }
    $pat = @{ rt = 'Reverse Trading'; hanko = 'Hankotrade'; tvc = 'Trading View' }[$Kind]
    if (-not $pat) { return @() }
    try { return @(Get-ScheduledTask -ErrorAction Stop | Where-Object { $_.TaskName -match $pat } | ForEach-Object { [string]$_.TaskName }) }
    catch { return @() }
}

function Wait-HcEngineGone {
    <# true once the port no longer answers as an engine and none of the given pids is alive (or the time is up) #>
    param([int]$Port, [int[]]$Pids = @(), [int]$Seconds = 15)
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $alive = @($Pids | Where-Object { Test-HcPidAlive $_ })
        if ($alive.Count -eq 0 -and -not (Test-HcEngineOnPort $Port)) { return $true }
        if ($sw.Elapsed.TotalSeconds -ge $Seconds) { return $false }
        Start-Sleep -Milliseconds 500
    }
}

function Stop-HcEngineOnPort {
    <# Stops the standalone engine that answers on <Port>. Returns '' when it is down for good, else why not.
       1. "<python> -m app.supervisor stop" (TVC: stop.bat) in every found folder of that kind: it writes that folder's
          stop flag and POSTs /api/shutdown on the port, so it works whatever session runs the engine;
       2. still there: the python chain of the listener (Get-HcPythonChain: supervisor and launchers first, the
          listening server last) is ended by pid, a few rounds (a supervisor restarts its server, and an old server
          may start a new supervisor);
       3. it must stay down for a while (a supervisor whose stop flag is elsewhere restarts it after ~5 s). #>
    param([string]$Kind, [int]$Port, $Apps)
    $waitS = [int]$script:HcEngineWaitS
    $settleS = [int]$script:HcEngineSettleS
    $lpid = Get-HcListenerPid $Port
    $chain = @(Get-HcPythonChain $lpid)
    Write-HcLog ('engine {0} on port {1}: listener pid {2}; python chain {3}' -f $Kind, $Port, $lpid,
        ((@($chain | ForEach-Object { '{0} ({1})' -f $_.ProcessId, $_.Name })) -join ' <- '))
    $folders = @(@($Apps) | Where-Object { $null -ne $_ -and $_.kind -eq $Kind } | ForEach-Object { [string]$_.path } | Select-Object -Unique | Select-Object -First 4)
    $py = Get-HcEnginePython $chain
    foreach ($f in $folders) {
        if ($env:HUB_STAGING -eq '1' -and (Test-HcStagingPaths @($f))) { continue }
        try {
            if ($Kind -eq 'tvc' -and [System.IO.File]::Exists((Join-Path $f 'stop.bat'))) {
                $x = Invoke-HcExe -Exe (Join-Path $env:WINDIR 'System32\cmd.exe') -Arguments ('/c "' + (Join-Path $f 'stop.bat') + '"') -TimeoutS 60 -WorkDir $f
            } elseif ($py) {
                $x = Invoke-HcExe -Exe $py.exe -Arguments ($py.pre + '-m app.supervisor stop') -TimeoutS 60 -WorkDir $f
            } else { Write-HcLog 'no python found to run the stop command'; break }
            Write-HcLog ('stop command in {0}: exit {1}' -f $f, $x.code)
        } catch { Write-HcLog ('stop command failed in {0}: {1}' -f $f, (Get-HcShortError $_)) }
        if (-not (Test-HcEngineOnPort $Port)) { break }
    }
    $watch = @($chain | ForEach-Object { [int]$_.ProcessId })
    if ($folders.Count -gt 0 -and (Wait-HcEngineGone -Port $Port -Pids $watch -Seconds $waitS)) {
        Start-Sleep -Seconds $settleS
        if (-not (Test-HcEngineOnPort $Port)) { return '' }
    }
    # by pid: the supervisor end of the chain first (it would start the server again), the listener last; 3 rounds
    $denied = ''
    for ($round = 0; $round -lt 3; $round++) {
        $lpid = Get-HcListenerPid $Port
        $chain = @(Get-HcPythonChain $lpid)
        if ($chain.Count -eq 0 -and $lpid -gt 0) {
            $lp = Get-HcProcInfo $lpid
            $denied = ('the program on port {0} is {1} (pid {2}), not python; it was left alone' -f $Port, $(if ($lp) { [string]$lp.Name } else { '?' }), $lpid)
        }
        $targets = @($chain)
        [array]::Reverse($targets)
        foreach ($t in $targets) {
            try { Stop-Process -Id ([int]$t.ProcessId) -Force -ErrorAction Stop; Write-HcLog ('ended pid {0} ({1})' -f $t.ProcessId, $t.Name) }
            catch {
                if (Test-HcPidAlive ([int]$t.ProcessId)) { $denied = ('Windows did not let this window end pid {0} ({1}): {2}' -f $t.ProcessId, $t.Name, (Get-HcShortError $_)) }
            }
        }
        [void](Wait-HcEngineGone -Port $Port -Pids @($targets | ForEach-Object { [int]$_.ProcessId }) -Seconds $waitS)
        Start-Sleep -Seconds $settleS
        if (-not (Test-HcEngineOnPort $Port)) { break }
    }
    # extra: leftovers whose command line names one of the folders (supervisor / RAM watcher started with full paths)
    foreach ($f in $folders) {
        foreach ($q in @(Get-HcPythonProcs $f)) {
            if ([string]$q.CommandLine -match 'app\.supervisor|app\.ramwatch|app\.runner|server\.py') {
                try { Stop-Process -Id $q.ProcessId -Force -ErrorAction Stop; Write-HcLog ('stopped leftover pid ' + $q.ProcessId) } catch { }
            }
        }
    }
    if (-not (Test-HcEngineOnPort $Port)) { return '' }
    $why = 'it still answers on port {0}' -f $Port
    $lpid = Get-HcListenerPid $Port
    if ($lpid -gt 0) { $why += (' (pid {0})' -f $lpid) }
    if ($denied) { $why += '; ' + $denied }
    return $why
}

function Stop-HcOldEngines {
    <#
        spec 6.2 step 0, on EVERY join (Files-only too). Decided by the engine ports, never by process command lines
        (RT and Hanko started by start.bat, their supervisor or a boot task have relative command lines, or none that
        this window may read): a port that answers /api/status as a standalone engine is one, whatever folder it came
        from. Asks first (default Y), then stops it (Stop-HcEngineOnPort).
        $Apps: the fingerprinted app folders when known; $null = search them (read-only) only if an engine answers.
        Returns @{ found = names; stopped = names; running = @(@{ name; kind; port; why; tasks }) } where why is
        'declined' (the owner said no) or the reason it could not be stopped.
    #>
    param($Apps = $null, [string]$Typed = '', [string]$Desktop = '', [string]$UserProfile = '')
    $res = @{ found = @(); stopped = @(); running = @() }
    $ports = Get-HcEnginePorts
    if ($ports.Count -eq 0) { Write-HcLog 'staging: local engine check skipped (no HOMECLOUD_TEST_ENGINE_PORTS)'; return $res }
    $engines = @()
    foreach ($k in @($ports.Keys | Sort-Object)) {
        if (Test-HcEngineOnPort ([int]$ports[$k])) { $engines += @{ kind = [string]$k; port = [int]$ports[$k]; name = (Get-HcEngineLabel $k) } }
    }
    if ($engines.Count -eq 0) { Write-HcLog ('no standalone engine answers on ' + (($ports.Values | Sort-Object) -join ', ')); return $res }
    if ($null -eq $Apps) {
        try { $Apps = @(Get-HcLayoutApps (Find-HcLayout -Typed $Typed -Desktop $Desktop -UserProfile $UserProfile -NoCreate)) }
        catch { $Apps = @(); Write-HcLog ('app folder search failed: ' + (Get-HcShortError $_)) }
    }
    foreach ($e in $engines) {
        $res.found += $e.name
        $tasks = @(Get-HcAppTaskNames $e.kind)
        Write-HcWarn ('{0} runs on this PC as a full trading engine (port {1}). Only asus may trade: two copies would trade one account.' -f $e.name, $e.port)
        $ans = Get-HcAnswer -Key 'engines' -Prompt ('  Stop it now? [Y/n]') -Allowed @('Y', 'N') -Default 'Y'
        if ($ans -ne 'Y') {
            $res.running += @{ name = $e.name; kind = $e.kind; port = $e.port; why = 'declined'; tasks = $tasks }
            continue
        }
        Write-HcStep ('Stopping {0}...' -f $e.name)
        $why = Stop-HcEngineOnPort -Kind $e.kind -Port $e.port -Apps $Apps
        if (-not $why) {
            Write-HcStep ('Stopped {0} on this PC.' -f $e.name)
            $res.stopped += $e.name
        } else {
            $res.running += @{ name = $e.name; kind = $e.kind; port = $e.port; why = $why; tasks = $tasks }
        }
    }
    return $res
}

function Invoke-HcEngineStep {
    <# join step 0b. Fills $Detect.local_engines_stopped / local_engines_running. Returns 0 (go on) or 8: an engine the
       owner wanted stopped still runs, so the join stops before anything is installed (fail safe; a re-run repairs). #>
    param($Detect, $Apps = $null, [string]$Typed = '', [string]$Desktop = '', [string]$UserProfile = '')
    $r = Stop-HcOldEngines -Apps $Apps -Typed $Typed -Desktop $Desktop -UserProfile $UserProfile
    $Detect.local_engines_stopped = @($r.stopped)
    $Detect.local_engines_running = @($r.running | ForEach-Object { $_.name })
    $rc = 0
    foreach ($x in @($r.running)) {
        $tasks = ''
        if (@($x.tasks).Count -gt 0) { $tasks = (' Scheduled task(s) that start it: {0}.' -f (@($x.tasks) -join ', ')) }
        if ($x.why -eq 'declined') {
            Write-HcSay ('  ! {0} keeps running on this PC and trades the same account as asus. Stop it yourself (stop.bat in its folder).{1} Until then Home Cloud shows a red alarm for this PC.' -f $x.name, $tasks) 'Red'
        } else {
            Write-HcFail ('{0} could not be stopped: {1}.{2} Stop it yourself (stop.bat in its folder, or end the scheduled task / the python process in Task Manager), then paste the line again. Nothing was installed.' -f $x.name, $x.why, $tasks)
            $rc = 8
        }
    }
    return $rc
}

function Show-HcScheduledTasks {
    <# a join without Apps that met an old engine: its tasks are only listed (this join brings no app code) #>
    $t = @(Get-HcAppTasks | Where-Object { $_.name -match 'Reverse Trading|Hankotrade|Trading View' })
    if ($t.Count -gt 0) {
        Write-HcStep 'Scheduled tasks for the apps on this PC (left alone: this join does not bring the app code; one may start an app again at the next boot or sign-in, and Home Cloud then shows a red alarm):'
        foreach ($x in $t) { Write-HcSay ('    {0} ({1})' -f $x.name, $x.state) }
    }
}

# ------------------------------------------------------------------------------------------------ app autostarts
# money-8: the OLD Reverse Trading / Hankotrade code on this PC would start again as a full trading engine at the next
# boot or sign-in (a scheduled task or a Startup entry) while asus trades too. Until this PC has the guarded code
# (app\engine.py + app\clientmode.py), they are parked: tasks are disabled and recorded in
# %USERPROFILE%\homecloud-parked-tasks.txt as <TaskPath>|<TaskName>, Startup entries are renamed to
# <name>.homecloud-disabled. The record, its line format and the suffix are exactly those of INTEGRATION-REPORT L5
# step 4 / L8, so either side can put them back. The agent puts them back by itself once the apps run in client mode.
# ($script:HcParkPattern / HcParkSuffix are set at the top.)

function Get-HcParkRecord {
    param([string]$UserProfile)
    return (Join-Path $UserProfile 'homecloud-parked-tasks.txt')
}

function Get-HcAppTasks {
    <# @{ path; name; state } for every scheduled task. Staging never calls the real ScheduledTasks cmdlets: the list
       comes from the JSON file HOMECLOUD_TEST_TASKS_FILE ([{"TaskPath","TaskName","State","Deny"}]), else none. #>
    if ($env:HUB_STAGING -eq '1') {
        $f = [string]$env:HOMECLOUD_TEST_TASKS_FILE
        if (-not $f -or -not [System.IO.File]::Exists($f)) { return @() }
        $out = @()
        $parsed = ConvertFrom-Json ([System.IO.File]::ReadAllText($f))
        foreach ($t in @($parsed)) {      # (PS 5.1 hands a JSON array over as ONE object: @() of the variable unrolls it)
            $out += @{ path = [string]$t.TaskPath; name = [string]$t.TaskName; state = [string]$t.State }
        }
        return $out
    }
    try {
        return @(Get-ScheduledTask -ErrorAction Stop | ForEach-Object { @{ path = [string]$_.TaskPath; name = [string]$_.TaskName; state = [string]$_.State } })
    } catch { Write-HcLog ('scheduled tasks could not be listed: ' + (Get-HcShortError $_)); return @() }
}

function Set-HcAppTaskEnabled {
    <# '' when the task is now enabled (or disabled), else the error text. Staging: only the fake list changes. #>
    param([string]$TaskPath, [string]$TaskName, [bool]$Enable)
    if ($env:HUB_STAGING -eq '1') {
        $f = [string]$env:HOMECLOUD_TEST_TASKS_FILE
        if (-not $f -or -not [System.IO.File]::Exists($f)) { return 'staging: no HOMECLOUD_TEST_TASKS_FILE' }
        $parsed = ConvertFrom-Json ([System.IO.File]::ReadAllText($f))
        $list = @($parsed)
        $hit = $false
        foreach ($t in $list) {
            if ([string]$t.TaskPath -eq $TaskPath -and [string]$t.TaskName -eq $TaskName) {
                if ($t.Deny) { return 'Access is denied.' }
                if ($Enable) { $t.State = 'Ready' } else { $t.State = 'Disabled' }
                $hit = $true
            }
        }
        if (-not $hit) { return ('The system cannot find the file specified ({0}{1}).' -f $TaskPath, $TaskName) }
        [System.IO.File]::WriteAllText($f, (ConvertTo-Json -InputObject @($list) -Depth 4), (New-Object System.Text.UTF8Encoding($false)))
        return ''
    }
    try {
        if ($Enable) { [void](Enable-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction Stop) }
        else { [void](Disable-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction Stop) }
        return ''
    } catch { return (Get-HcShortError $_) }
}

function Test-HcStartupEntryMatches {
    <# a Startup .lnk/.bat/.cmd/.vbs/.ps1 whose name, shortcut target/arguments/working folder or text names RT or
       Hankotrade (the L5 step 4 rule). Never "Home Cloud.lnk". #>
    param($File, $Shell)
    if ($File.Name -ieq 'Home Cloud.lnk') { return $false }
    if ($File.Name -match 'Trading View' -and $File.Name -notmatch $script:HcParkPattern) { return $false }   # TVC never trades
    if (@('.lnk', '.bat', '.cmd', '.vbs', '.ps1') -notcontains $File.Extension.ToLowerInvariant()) { return $false }
    $what = $File.Name
    try {
        if ($File.Extension -ieq '.lnk') {
            if ($null -ne $Shell) { $l = $Shell.CreateShortcut($File.FullName); $what += ' ' + $l.TargetPath + ' ' + $l.Arguments + ' ' + $l.WorkingDirectory }
        } else { $what += ' ' + [System.IO.File]::ReadAllText($File.FullName) }
    } catch { Write-HcLog ('could not read the Startup entry {0}: {1}' -f $File.Name, (Get-HcShortError $_)) }
    return ($what -match $script:HcParkPattern)
}

function Get-HcParkedStartup {
    param([string]$Startup)
    if (-not $Startup -or -not [System.IO.Directory]::Exists($Startup)) { return @() }
    return @(Get-ChildItem -LiteralPath $Startup -File -ErrorAction SilentlyContinue |
             Where-Object { $_.Name.EndsWith($script:HcParkSuffix, [System.StringComparison]::OrdinalIgnoreCase) } |
             ForEach-Object { $_.Name })
}

function Disable-HcAppAutostarts {
    <# Parks every enabled RT/Hanko scheduled task and Startup entry (see above). Idempotent. Returns
       @{ tasks = every recorded task line; startup = every parked Startup name; failed = names not parked } #>
    param([string]$Startup, [string]$UserProfile)
    $res = @{ tasks = @(); startup = @(); failed = @() }
    if ($env:HUB_STAGING -eq '1') {
        $real = Get-HcRealProfile
        $realStartup = Join-Path $real 'AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup'
        if ((Get-HcFullPath $UserProfile) -ieq (Get-HcFullPath $real) -or (Get-HcFullPath $Startup) -ieq (Get-HcFullPath $realStartup)) {
            Write-HcLog 'staging: the real profile and its Startup folder are never used for parking'
            return $res
        }
    }
    $rec = Get-HcParkRecord $UserProfile
    $known = @()
    if ([System.IO.File]::Exists($rec)) { $known = @([System.IO.File]::ReadAllLines($rec, [System.Text.Encoding]::Default) | Where-Object { $_ }) }
    foreach ($t in @(Get-HcAppTasks)) {
        if ($t.name -notmatch $script:HcParkPattern -or $t.state -eq 'Disabled') { continue }
        $line = $t.path + '|' + $t.name
        if ($known -notcontains $line) {
            # recorded first: a task disabled by hand later (admin) is still put back by the agent
            [System.IO.File]::AppendAllText($rec, $line + "`r`n", [System.Text.Encoding]::Default)
            $known += $line
        }
        $err = Set-HcAppTaskEnabled -TaskPath $t.path -TaskName $t.name -Enable $false
        if ($err) {
            $res.failed += $t.name
            Write-HcWarn ('Could not disable the scheduled task "{0}" ({1}). It would start the OLD {2} as a full trading engine while asus trades: disable it in an admin PowerShell before rebooting this PC: Disable-ScheduledTask -TaskPath ''{3}'' -TaskName ''{0}''' -f $t.name, $err, $(if ($t.name -match 'Hankotrade') { 'Hankotrade App' } else { 'Reverse Trading' }), $t.path)
        } else { Write-HcLog ('parked scheduled task ' + $line) }
    }
    if ($Startup -and [System.IO.Directory]::Exists($Startup)) {
        $sh = $null
        try { $sh = New-Object -ComObject WScript.Shell } catch { }
        foreach ($f in @(Get-ChildItem -LiteralPath $Startup -File -ErrorAction SilentlyContinue)) {
            if (-not (Test-HcStartupEntryMatches -File $f -Shell $sh)) { continue }
            try {
                Rename-Item -LiteralPath $f.FullName -NewName ($f.Name + $script:HcParkSuffix) -ErrorAction Stop
                Write-HcLog ('parked Startup entry ' + $f.Name)
            } catch {
                $res.failed += $f.Name
                Write-HcWarn ('Could not park the Startup entry "{0}" ({1}). Move it out of {2} yourself before rebooting this PC.' -f $f.Name, (Get-HcShortError $_), $Startup)
            }
        }
    }
    $res.tasks = @($known)
    $res.startup = @(Get-HcParkedStartup $Startup)
    if ($res.tasks.Count + $res.startup.Count -gt 0) {
        Write-HcStep 'Parked until this PC has the new app code (Home Cloud puts them back by itself):'
        foreach ($x in $res.tasks) { Write-HcSay ('    scheduled task {0}' -f $x) }
        foreach ($x in $res.startup) { Write-HcSay ('    Startup entry {0}' -f $x) }
    }
    return $res
}

# ------------------------------------------------------------------------------------------------ Syncthing setup

function Invoke-HcExe {
    param([string]$Exe, [string]$Arguments, [string]$StdIn = $null, [int]$TimeoutS = 120, [string]$WorkDir = '')
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = $Arguments
    if ($WorkDir) { $psi.WorkingDirectory = $WorkDir }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.RedirectStandardInput = ($null -ne $StdIn)
    $p = [System.Diagnostics.Process]::Start($psi)
    if ($null -ne $StdIn) { $p.StandardInput.Write($StdIn); $p.StandardInput.Close() }
    $o = $p.StandardOutput.ReadToEndAsync()
    $e = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit($TimeoutS * 1000)) { try { $p.Kill() } catch { }; return @{ code = -1; out = ''; err = 'timed out' } }
    $p.WaitForExit()
    return @{ code = $p.ExitCode; out = $o.Result; err = $e.Result }
}

function Get-HcDeviceIdFromText {
    param([string]$Text)
    $m = [regex]::Match([string]$Text, '\b([A-Z2-7]{7}(?:-[A-Z2-7]{7}){7})\b')
    if ($m.Success) { return $m.Groups[1].Value }
    return ''
}

function Test-HcPortFree {
    param([int]$Port)
    $l = $null
    try {
        $l = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Parse('127.0.0.1'), $Port)
        $l.ExclusiveAddressUse = $true
        $l.Start()
        return $true
    } catch { return $false } finally { if ($l) { try { $l.Stop() } catch { } } }
}

function Select-HcGuiAddress {
    <# keep the configured 127.0.0.1:8384-8399 address when free, else the first free one #>
    param([string]$Current)
    if ($Current -match '^127\.0\.0\.1:(\d+)$') {
        $p = [int]$Matches[1]
        if ($p -ge 8384 -and $p -le 8399 -and (Test-HcPortFree $p)) { return $Current }
    }
    for ($p = 8384; $p -le 8399; $p++) { if (Test-HcPortFree $p) { return ('127.0.0.1:{0}' -f $p) } }
    return ''
}

function Read-HcXml {
    param([string]$Path)
    $doc = New-Object System.Xml.XmlDocument
    $doc.PreserveWhitespace = $false
    $doc.LoadXml([System.IO.File]::ReadAllText($Path))
    return $doc
}

function Save-HcXml {
    <# UTF-8 without BOM, CRLF, 4-space indent, no XML declaration (like Syncthing's own file) #>
    param($Doc, [string]$Path)
    $set = New-Object System.Xml.XmlWriterSettings
    $set.Encoding = $script:HcUtf8
    $set.Indent = $true
    $set.IndentChars = '    '
    $set.NewLineChars = "`r`n"
    $set.NewLineHandling = [System.Xml.NewLineHandling]::Replace
    $set.OmitXmlDeclaration = $true
    $ms = New-Object System.IO.MemoryStream
    $w = [System.Xml.XmlWriter]::Create($ms, $set)
    try { $Doc.Save($w) } finally { $w.Close() }
    $bytes = $ms.ToArray()
    $nl = $script:HcUtf8.GetBytes("`r`n")
    Write-HcFileAtomic -Path $Path -Bytes ([byte[]]($bytes + $nl))
}

function Set-HcXmlText {
    param($Parent, [string]$Name, [string]$Value)
    $el = $Parent.SelectSingleNode($Name)
    if ($null -eq $el) { $el = $Parent.OwnerDocument.CreateElement($Name); [void]$Parent.AppendChild($el) }
    $el.InnerText = $Value
    return $el
}

function Set-HcStOptions {
    <# spec 3.1 options (PC), GUI address (no TLS) and API key, in an [xml] config #>
    param($Doc, [string]$Gui, [string]$Listen, [string]$ApiKey)
    $root = $Doc.DocumentElement
    $opts = $root.SelectSingleNode('options')
    if ($null -eq $opts) { $opts = $Doc.CreateElement('options'); [void]$root.AppendChild($opts) }
    foreach ($el in @($opts.SelectNodes('listenAddress'))) { [void]$opts.RemoveChild($el) }
    $la = $Doc.CreateElement('listenAddress'); $la.InnerText = $Listen
    if ($opts.FirstChild) { [void]$opts.InsertBefore($la, $opts.FirstChild) } else { [void]$opts.AppendChild($la) }
    $vals = [ordered]@{
        globalAnnounceEnabled = 'false'; localAnnounceEnabled = 'false'; relaysEnabled = 'false'; natEnabled = 'false'
        crashReportingEnabled = 'false'; startBrowser = 'false'; announceLANAddresses = 'false'
        urAccepted = '-1'; autoUpgradeIntervalH = '0'; stunKeepaliveStartS = '0'; setLowPriority = 'true'
        maxSendKbps = '4000'; maxRecvKbps = '4000'; limitBandwidthInLan = 'true'; reconnectionIntervalS = '10'
    }
    foreach ($k in $vals.Keys) { [void](Set-HcXmlText $opts $k $vals[$k]) }
    $mh = Set-HcXmlText $opts 'minHomeDiskFree' '5'
    $mh.SetAttribute('unit', '%')
    # (not $gui: PowerShell names are case-insensitive, that would overwrite the [string]$Gui parameter)
    $guiEl = $root.SelectSingleNode('gui')
    if ($null -eq $guiEl) { $guiEl = $Doc.CreateElement('gui'); [void]$root.AppendChild($guiEl) }
    $guiEl.SetAttribute('enabled', 'true')
    $guiEl.SetAttribute('tls', 'false')
    [void](Set-HcXmlText $guiEl 'address' $Gui)
    [void](Set-HcXmlText $guiEl 'apikey' $ApiKey)
}

function Get-HcXmlGui {
    param($Doc)
    $n = $Doc.DocumentElement.SelectSingleNode('gui/address')
    if ($n) { return [string]$n.InnerText }
    return ''
}

function New-HcFolderElement {
    param($Doc, [string]$Id, [string]$Label, [string]$Path, [string]$Type, [string[]]$DeviceIds)
    $f = $Doc.CreateElement('folder')
    $f.SetAttribute('id', $Id)
    $f.SetAttribute('label', $Label)
    $f.SetAttribute('path', $Path)
    $f.SetAttribute('type', $Type)
    $f.SetAttribute('rescanIntervalS', '3600')
    $f.SetAttribute('fsWatcherEnabled', 'true')
    $f.SetAttribute('fsWatcherDelayS', '2')
    $f.SetAttribute('ignorePerms', 'false')
    $f.SetAttribute('autoNormalize', 'true')
    [void](Set-HcXmlText $f 'filesystemType' 'basic')
    foreach ($d in $DeviceIds) {
        $de = $Doc.CreateElement('device')
        $de.SetAttribute('id', $d)
        $de.SetAttribute('introducedBy', '')
        [void]$f.AppendChild($de)
    }
    $md = $Doc.CreateElement('minDiskFree'); $md.SetAttribute('unit', '%'); $md.InnerText = '5'; [void]$f.AppendChild($md)
    $v = $Doc.CreateElement('versioning'); $v.SetAttribute('type', 'trashcan')
    $pp = $Doc.CreateElement('param'); $pp.SetAttribute('key', 'cleanoutDays'); $pp.SetAttribute('val', '30'); [void]$v.AppendChild($pp)
    [void](Set-HcXmlText $v 'cleanupIntervalS' '3600')
    [void](Set-HcXmlText $v 'fsPath' '')
    [void](Set-HcXmlText $v 'fsType' 'basic')
    [void]$f.AppendChild($v)
    [void](Set-HcXmlText $f 'maxConflicts' '10')
    [void](Set-HcXmlText $f 'paused' 'false')
    [void](Set-HcXmlText $f 'markerName' '.stfolder')
    [void](Set-HcXmlText $f 'caseSensitiveFS' 'false')
    [void](Set-HcXmlText $f 'junctionsAsDirs' 'false')
    return $f
}

function Set-HcStDevicesFolders {
    <# step 7: asus (and only asus) as the remote device, the paired folders with trashcan 30 days; drops folders
       that are no longer shared. $Folders = @(@{id; label; path; type}) #>
    param($Doc, [string]$SelfId, [string]$ServerId, [string]$ServerName, [string[]]$Addresses, $Folders)
    $root = $Doc.DocumentElement
    foreach ($d in @($root.SelectNodes('device'))) {
        $id = $d.GetAttribute('id')
        if ($id -ne $SelfId) { [void]$root.RemoveChild($d) }
    }
    $dev = $Doc.CreateElement('device')
    $dev.SetAttribute('id', $ServerId)
    $dev.SetAttribute('name', $ServerName)
    $dev.SetAttribute('compression', 'metadata')
    $dev.SetAttribute('introducer', 'false')
    $dev.SetAttribute('skipIntroductionRemovals', 'false')
    $dev.SetAttribute('introducedBy', '')
    foreach ($a in $Addresses) { $ae = $Doc.CreateElement('address'); $ae.InnerText = $a; [void]$dev.AppendChild($ae) }
    [void](Set-HcXmlText $dev 'paused' 'false')
    [void](Set-HcXmlText $dev 'autoAcceptFolders' 'false')
    $self = $root.SelectSingleNode("device[@id='$SelfId']")
    if ($self) { [void]$root.InsertAfter($dev, $self) } else { [void]$root.PrependChild($dev) }
    foreach ($f in @($root.SelectNodes('folder'))) { [void]$root.RemoveChild($f) }
    $anchor = $root.SelectSingleNode('device')
    foreach ($fo in @($Folders)) {
        $el = New-HcFolderElement -Doc $Doc -Id $fo.id -Label $fo.label -Path $fo.path -Type $fo.type -DeviceIds @($SelfId, $ServerId)
        if ($anchor) { [void]$root.InsertBefore($el, $anchor) } else { [void]$root.PrependChild($el) }
    }
}

# ------------------------------------------------------------------------------------------------ ignore files (step 5)

function Get-HcIgnoreLines {
    param([byte[]]$Bytes)
    $t = $script:HcUtf8.GetString($Bytes)
    if ($t.Length -gt 0 -and $t[0] -eq [char]0xFEFF) { $t = $t.Substring(1) }
    return , @($t -split "`r?`n")
}

# ------------------------------------------------------------------------------------------------ v2: keep list (H12.2)
# The same rules as agent.ps1 (Test-HcKeepName, ConvertTo-HcKeepPattern, Get-HcKeepText, ConvertTo-HcTopRegex,
# Get-HcKeepCandidates): the join writes the first .stkeep, the agent keeps it up to date with the same bytes.

function Test-HcKeepName {
    <# review 2026-12-10: a leading space or a trailing no-break space is fine (written as "[ ]" below); a name that
       ends in a plain space or is only whitespace cannot exist on Windows #>
    param([string]$Name)
    if (-not $Name -or $Name.Length -gt 255) { return $false }
    if ($Name -eq '.' -or $Name -eq '..' -or [int]$Name[$Name.Length - 1] -eq 32 -or $Name.Trim().Length -eq 0) { return $false }
    foreach ($ch in $Name.ToCharArray()) { if ([int]$ch -lt 32 -or '/\<>:"|?*'.IndexOf($ch) -ge 0) { return $false } }
    if ($script:HcMarkerNames -contains $Name.ToLowerInvariant()) { return $false }
    return $true
}

function ConvertTo-HcKeepPattern {
    <# whitespace at the start or the end as a one-character class ("[ ]"): Syncthing trims every ignore line #>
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

function Get-HcKeepText {
    <# .stkeep: the header, then one "!/<name>" line per name (UTF-8, LF; byte-for-byte U12 ignore.render_keep) #>
    param([string[]]$Names)
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($h in $script:HcKeepHeader) { $lines.Add($h) }
    $seen = @{}
    foreach ($n in @($Names)) {
        if (-not (Test-HcKeepName $n) -or $seen.ContainsKey($n)) { continue }
        $seen[$n] = $true
        $lines.Add('!/' + (ConvertTo-HcKeepPattern $n))
    }
    return (($lines.ToArray() -join "`n") + "`n")
}

function ConvertTo-HcTopRegex {
    <# one ignore line -> a regex for the TOP-LEVEL names it ignores ('' when it cannot ignore one) #>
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

function Get-HcKeepCandidates {
    <# the top-level entries of a folder that go into its first keep list: everything except the Syncthing markers,
       temp files and names these ignore lines ignore anyway; sorted by the lower-case name (as U12 sorts) #>
    param([string]$Folder, [string[]]$IgnoreLines)
    $rx = New-Object System.Collections.Generic.List[object]
    foreach ($l in @($IgnoreLines)) {
        $r = ConvertTo-HcTopRegex $l
        if (-not $r) { continue }
        try { $rx.Add((New-Object System.Text.RegularExpressions.Regex($r, [System.Text.RegularExpressions.RegexOptions]::IgnoreCase))) } catch { }
    }
    $names = New-Object System.Collections.Generic.List[string]
    $all = @()
    try { $all = [System.IO.Directory]::GetFileSystemEntries($Folder) } catch { return , ([string[]]@()) }
    foreach ($full in $all) {
        $n = [System.IO.Path]::GetFileName($full)
        if (-not (Test-HcKeepName $n)) { continue }
        $low = $n.ToLowerInvariant()
        if (($low.StartsWith('~syncthing~') -or $low.StartsWith('.syncthing.')) -and $low.EndsWith('.tmp')) { continue }
        if ($low.EndsWith('.hc.tmp') -or $low.EndsWith('.hc.part') -or $low.StartsWith('.stignore.before-hub')) { continue }
        $ign = $false
        foreach ($r in $rx) { if ($r.IsMatch($n)) { $ign = $true; break } }
        if ($ign) { continue }
        $names.Add($n)
    }
    $arr = $names.ToArray()
    if ($arr.Length -gt 1) {
        $keys = [string[]]@($arr | ForEach-Object { $_.ToLowerInvariant() })
        [System.Array]::Sort($keys, $arr, [System.StringComparer]::Ordinal)
    }
    return , ([string[]]$arr)
}

function Get-HcBuiltinKeepSection {
    <# the keep section of U12's PC templates (used only when the hub has no pc.txt) #>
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
    return $script:HcUtf8.GetBytes((($l -join "`n") + "`n"))
}

function Write-HcFolderIgnores {
    <# spec 3.3 + 6.2 step 5: exact template bytes (+ first lines) as .stignore; .stglobalignore from the template when
       missing; an existing foreign .stignore is renamed to .stignore.before-hub and its extra lines are appended to
       .stglobalignore. v2 (H12.2): a template with "#include .stkeep" (the PC layout) gets the folder's keep list
       .stkeep FIRST when it has none - every top-level entry present now, so nothing on this PC changes (Syncthing
       stops a folder whose #include file is missing). Returns @{changed; renamed; migrated; kept (-1 = not written)} #>
    param([string]$Folder, [byte[]]$Local, [byte[]]$Shared, [string[]]$FirstLines = @())
    $res = @{ changed = $false; renamed = ''; migrated = @(); kept = -1 }
    if (-not [System.IO.Directory]::Exists($Folder)) { [void][System.IO.Directory]::CreateDirectory($Folder) }
    $prefix = ''
    foreach ($l in @($FirstLines)) { if ($l) { $prefix += ($l + "`n") } }
    [byte[]]$want = $script:HcUtf8.GetBytes($prefix) + $Local
    $p = Join-Path $Folder '.stignore'
    $g = Join-Path $Folder '.stglobalignore'
    $k = Join-Path $Folder '.stkeep'
    $wantLines = @((Get-HcIgnoreLines $want) | ForEach-Object { $_.Trim() })
    if ($wantLines -contains '#include .stkeep' -and -not [System.IO.File]::Exists($k)) {
        # the names the rules above the keep section ignore anyway stay out of the list
        $rules = New-Object System.Collections.Generic.List[string]
        foreach ($l in $wantLines) { if ($l.StartsWith($script:HcKeepMarker)) { break }; $rules.Add($l) }
        $gb = $Shared
        if ([System.IO.File]::Exists($g)) { $gb = [System.IO.File]::ReadAllBytes($g) }
        foreach ($l in (Get-HcIgnoreLines $gb)) { $rules.Add($l) }
        $names = Get-HcKeepCandidates -Folder $Folder -IgnoreLines $rules.ToArray()
        Write-HcFileAtomic -Path $k -Bytes ($script:HcUtf8.GetBytes((Get-HcKeepText -Names $names)))
        $res.kept = $names.Count
        $res.changed = $true
    }
    $migrate = @()
    if ([System.IO.File]::Exists($p)) {
        [byte[]]$cur = [System.IO.File]::ReadAllBytes($p)
        if (-not (Test-HcBytesEqual $cur $want)) {
            $curText = $script:HcUtf8.GetString($cur)
            if ($curText -notmatch '//\s*(Server Hub|Home Cloud) - MANDATORY') {
                $mand = @{}
                foreach ($l in (Get-HcIgnoreLines $want)) { $mand[$l.Trim()] = $true }
                foreach ($l in (Get-HcIgnoreLines $cur)) {
                    $t = $l.Trim()
                    if (-not $t -or $t.StartsWith('//') -or $t.StartsWith('#include') -or $t.StartsWith('#escape') -or $mand.ContainsKey($t)) { continue }
                    if ($migrate -notcontains $t) { $migrate += $t }
                }
                # keep a copy only when the old file had rules of its own (an older hub's file - e.g. the Files
                # template has no marker line - holds only mandatory rules and is simply rewritten)
                if ($migrate.Count -gt 0) {
                    $bak = Join-Path $Folder '.stignore.before-hub'
                    $i = 1
                    while ([System.IO.File]::Exists($bak)) { $bak = Join-Path $Folder ('.stignore.before-hub.{0}' -f $i); $i++ }
                    [System.IO.File]::Move($p, $bak)
                    $res.renamed = $bak
                }
            }
            Write-HcFileAtomic -Path $p -Bytes $want
            $res.changed = $true
        }
    } else {
        Write-HcFileAtomic -Path $p -Bytes $want
        $res.changed = $true
    }
    if (-not [System.IO.File]::Exists($g)) { Write-HcFileAtomic -Path $g -Bytes $Shared; $res.changed = $true }
    if ($migrate.Count -gt 0) {
        [byte[]]$gb = [System.IO.File]::ReadAllBytes($g)
        $have = @{}
        foreach ($l in (Get-HcIgnoreLines $gb)) { $have[$l.Trim()] = $true }
        $add = ''
        foreach ($m in $migrate) { if (-not $have.ContainsKey($m)) { $add += ($m + "`n"); $res.migrated += $m } }
        if ($add) {
            $sep = ''
            if ($gb.Length -gt 0 -and $gb[$gb.Length - 1] -ne 10) { $sep = "`n" }
            [byte[]]$nb = $gb + $script:HcUtf8.GetBytes($sep + $add)
            Write-HcFileAtomic -Path $g -Bytes $nb
        }
    }
    return $res
}

function Add-HcClaudeMd {
    <# spec 6.2 step 5: <APPLICATIONS>\CLAUDE.md contains the line @SERVER-APPS.md. Returns created|appended|present #>
    param([string]$Root)
    $p = Join-Path $Root 'CLAUDE.md'
    if (-not [System.IO.File]::Exists($p)) {
        Write-HcFileAtomic -Path $p -Bytes ($script:HcUtf8.GetBytes("@SERVER-APPS.md`n"))
        return 'created'
    }
    [byte[]]$b = [System.IO.File]::ReadAllBytes($p)
    foreach ($l in (Get-HcIgnoreLines $b)) { if ($l.Trim() -eq '@SERVER-APPS.md') { return 'present' } }
    $sep = ''
    if ($b.Length -gt 0 -and $b[$b.Length - 1] -ne 10) { $sep = "`n" }
    [byte[]]$nb = $b + $script:HcUtf8.GetBytes($sep + "@SERVER-APPS.md`n")
    Write-HcFileAtomic -Path $p -Bytes $nb
    return 'appended'
}

# ------------------------------------------------------------------------------------------------ client.json, shortcuts

function New-HcClientJson {
    param([string]$Name, $Pair, [string]$Hub, [string]$FilesRoot, [string]$AppsRoot, $Folders, [string]$SelfId,
          [string]$Gui, [string]$AgentVersion, $Parked = $null, $Shortcuts = $null)
    $extra = [ordered]@{}
    foreach ($k in @($Folders.extra.Keys)) { $extra[$k] = $Folders.extra[$k] }
    $o = [ordered]@{
        schema           = 1
        name             = $Name
        server           = [string](Get-HcProp $Pair 'server_name' 'asus')
        server_fqdn      = [string](Get-HcProp $Pair 'server_fqdn' '')
        hub              = $Hub
        files_root       = $(if ($FilesRoot) { $FilesRoot } else { $null })
        apps_root        = $(if ($AppsRoot) { $AppsRoot } else { $null })
        folders          = [ordered]@{
            apps  = $(if ($Folders.apps) { $Folders.apps } else { $null })
            files = $(if ($Folders.files) { $Folders.files } else { $null })
            rt    = $(if ($Folders.rt) { $Folders.rt } else { $null })
            extra = $extra
        }
        device_id        = $SelfId
        server_device_id = [string](Get-HcProp $Pair 'server_device_id' '')
        gui              = $Gui
        agent_version    = $AgentVersion
    }
    if ($null -ne $Parked -and (@($Parked.tasks).Count + @($Parked.startup).Count) -gt 0) {
        # money-8: what the join parked; the agent puts it back once the apps here run in client mode
        $o['parked'] = [ordered]@{ tasks = [string[]]@($Parked.tasks); startup = [string[]]@($Parked.startup) }
    }
    # v2: false with -NoShortcuts: the agent then makes no Desktop / Start-menu shortcuts either
    if ($null -ne $Shortcuts) { $o['shortcuts'] = [bool]$Shortcuts }
    return (ConvertTo-Json -InputObject $o -Depth 6)
}

function New-HcLnk {
    param([string]$Path, [string]$Target, [string]$Arguments = '', [string]$WorkDir = '', [int]$WindowStyle = 1, [string]$Description = '')
    $sh = New-Object -ComObject WScript.Shell
    try {
        $l = $sh.CreateShortcut($Path)
        $l.TargetPath = $Target
        $l.Arguments = $Arguments
        if ($WorkDir) { $l.WorkingDirectory = $WorkDir }
        $l.WindowStyle = $WindowStyle
        if ($Description) { $l.Description = $Description }
        $l.Save()
    } finally { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh) }
}

function Get-HcLnkTarget {
    param([string]$Path)
    $sh = New-Object -ComObject WScript.Shell
    try { return ([string]$sh.CreateShortcut($Path).TargetPath + ' ' + [string]$sh.CreateShortcut($Path).Arguments) }
    catch { return '' } finally { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh) }
}

function Write-HcUrlFile {
    param([string]$Path, [string]$Url)
    Write-HcFileAtomic -Path $Path -Bytes ([System.Text.Encoding]::ASCII.GetBytes("[InternetShortcut]`r`nURL=$Url`r`n"))
}

function Test-HcOwnUrlFile {
    <# v2: true when a .url file is the dashboard link a Home Cloud join wrote (URL = this hub) #>
    param([string]$Path, [string]$Url)
    try {
        foreach ($l in [System.IO.File]::ReadAllLines($Path)) {
            if ($l -match '^\s*URL\s*=\s*(\S+)\s*$') { return ($Matches[1].TrimEnd('/') -ieq $Url.TrimEnd('/')) }
        }
    } catch { }
    return $false
}

function Get-HcPreviousFilesRoot {
    <# v2: the files folder a re-run keeps (client.json folders.files of this client folder, when it still exists) #>
    param([string]$Dir)
    $p = Join-Path $Dir 'client.json'
    if (-not [System.IO.File]::Exists($p)) { return '' }
    try {
        $j = ConvertFrom-Json ([System.IO.File]::ReadAllText($p))
        $f = ''
        if ($j.folders -and $j.folders.files) { $f = [string]$j.folders.files }
        if ($f -and [System.IO.Directory]::Exists($f)) { return (Get-HcFullPath $f) }
    } catch { }
    return ''
}

function Install-HcDesktopApp {
    <# v2 (H14.6): agent.ps1 -InstallApp installs the Home Cloud app with the agent's own installer (the live 1.0.1
       one: web/dl/app.json + web/dl/HomeCloud.zip, SHA-256 checked, %LOCALAPPDATA%\Programs\Home Cloud\app, the
       "Home Cloud" shortcuts, opened once). Never fatal. Returns @{ result; version; error } with result
       installed | updated | current | waits | no-offer | failed | error #>
    param([string]$Dir)
    $res = @{ result = 'failed'; version = ''; error = '' }
    $ps = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $a = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -ClientHome "{1}" -InstallApp' -f (Join-Path $Dir 'agent.ps1'), $Dir
    try {
        Write-HcStep 'Installing the Home Cloud app...'
        $r = Invoke-HcExe -Exe $ps -Arguments $a -TimeoutS 600 -WorkDir $Dir
        $line = @(([string]$r.out) -split "`r?`n" | Where-Object { $_.Trim().StartsWith('{') }) | Select-Object -Last 1
        if ($line) {
            $j = ConvertFrom-Json $line
            $res.result = [string]$j.result; $res.version = [string]$j.version; $res.error = [string]$j.error
        } else { $res.error = ('no answer (exit {0}) {1}' -f $r.code, ([string]$r.err -replace '\s+', ' ')).Trim() }
    } catch { $res.error = Get-HcShortError $_ }
    Write-HcLog ('desktop app: {0} {1} {2}' -f $res.result, $res.version, $res.error)
    return $res
}

function Get-HcAgentCommand {
    <# how to start the agent: wscript + agent.vbs for the default home, else powershell -File ... -ClientHome #>
    param([string]$Dir, [switch]$NoTray)
    $default = Get-HcFullPath (Join-Path $env:USERPROFILE 'HomeCloudAgent')
    if ((Get-HcFullPath $Dir) -ieq $default -and -not $NoTray) {
        return @{ exe = (Join-Path $env:WINDIR 'System32\wscript.exe'); args = ('"{0}"' -f (Join-Path $Dir 'agent.vbs')) }
    }
    $a = '-NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" -ClientHome "{1}"' -f (Join-Path $Dir 'agent.ps1'), $Dir
    if ($NoTray) { $a += ' -NoTray' }
    return @{ exe = (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'); args = $a }
}

# ------------------------------------------------------------------------------------------------ stopping old copies

function Get-HcAgentPid {
    param([string]$Dir)
    $sj = Join-Path $Dir 'state.json'
    if (-not [System.IO.File]::Exists($sj)) { return 0 }
    try { $s = ConvertFrom-Json ([System.IO.File]::ReadAllText($sj)) } catch { return 0 }
    $agentPid = [int](Get-HcProp $s 'pid' 0)
    if ($agentPid -le 0) { return 0 }
    try {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$agentPid" -ErrorAction Stop
        if ($p -and ([string]$p.Name) -ieq 'powershell.exe' -and ([string]$p.CommandLine).ToLowerInvariant().Contains((Join-Path $Dir 'agent.ps1').ToLowerInvariant())) { return $agentPid }
    } catch { }
    return 0
}

function Stop-HcAgent {
    <# H3 stop file; the agent quits within about a second. Fallback: the verified pid from state.json #>
    param([string]$Dir)
    $agentPid = Get-HcAgentPid $Dir
    if ($agentPid -le 0) { return $false }
    $stop = Join-Path $Dir 'agent.stop'
    [System.IO.File]::WriteAllText($stop, 'stop')
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 250
        if (-not (Get-Process -Id $agentPid -ErrorAction SilentlyContinue)) { break }
    }
    if (Get-Process -Id $agentPid -ErrorAction SilentlyContinue) {
        try { Stop-Process -Id $agentPid -Force -ErrorAction Stop } catch { }
    }
    if ([System.IO.File]::Exists($stop)) { try { [System.IO.File]::Delete($stop) } catch { } }
    Write-HcLog ('stopped the agent (pid {0})' -f $agentPid)
    return $true
}

function Get-HcOurSyncthing {
    param([string]$Exe)
    $out = @()
    try {
        foreach ($p in @(Get-CimInstance Win32_Process -Filter "Name='syncthing.exe'" -ErrorAction Stop)) {
            if ([string]$p.ExecutablePath -and ((Get-HcFullPath $p.ExecutablePath) -ieq (Get-HcFullPath $Exe))) { $out += $p }
        }
    } catch { }
    return $out
}

function Stop-HcSyncthing {
    <# REST shutdown of OUR Syncthing (key from secrets\apikey.txt), then any syncthing.exe started from our exe path #>
    param([string]$Dir, [string]$Gui, [string]$ApiKey)
    $exe = Join-Path $Dir 'syncthing\syncthing.exe'
    $procs = @(Get-HcOurSyncthing $exe)
    if ($procs.Count -eq 0) { return $false }
    if ($Gui -and $ApiKey) {
        [void](Invoke-HcJson -Method 'POST' -Url ('http://{0}/rest/system/shutdown' -f $Gui) -Headers @{ 'X-API-Key' = $ApiKey } -TimeoutMs 5000)
    }
    for ($i = 0; $i -lt 60; $i++) {
        if (@(Get-HcOurSyncthing $exe).Count -eq 0) { break }
        Start-Sleep -Milliseconds 500
    }
    foreach ($p in @(Get-HcOurSyncthing $exe)) { try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { } }
    Start-Sleep -Milliseconds 500
    Write-HcLog 'stopped our Syncthing'
    return $true
}

# ------------------------------------------------------------------------------------------------ progress + review

function Get-HcSnapshot {
    <# local Syncthing view: connected to asus?, per folder upload (asus completion) and download (db/status) #>
    param([string]$ServerId, [string[]]$FolderIds)
    $snap = @{ up = $false; connected = $false; folders = @{}; error = '' }
    $h = Invoke-HcJson -Url ($script:HcGuiBase + '/rest/noauth/health') -TimeoutMs 3000
    if (-not $h.ok) { $snap.error = $h.error; return $snap }
    $snap.up = $true
    $c = Invoke-HcSt -Path '/rest/system/connections'
    if ($c.ok) {
        $conn = Get-HcProp (Get-HcProp $c.data 'connections') $ServerId
        $snap.connected = [bool](Get-HcProp $conn 'connected' $false)
    }
    foreach ($id in $FolderIds) {
        $f = @{ id = $id; ok = $false; up_items = [int64]0; up_bytes = [int64]0; up_global = [int64]0; remote = '';
                down_items = [int64]0; down_bytes = [int64]0; down_global = [int64]0; state = ''; global_files = [int64]0;
                ro_changed = [int64]0; pull_errors = [int64]0; error = ''; type = '' }
        $e = [Uri]::EscapeDataString($id)
        $s = Invoke-HcSt -Path ('/rest/db/status?folder=' + $e)
        if ($s.ok -and $s.data) {
            $d = $s.data
            $f.ok = $true
            $f.state = [string](Get-HcProp $d 'state' '')
            $nt = Get-HcProp $d 'needTotalItems' $null
            if ($null -eq $nt) { $nt = [int64](Get-HcProp $d 'needFiles' 0) + [int64](Get-HcProp $d 'needDeletes' 0) }
            $f.down_items = [int64]$nt
            $f.down_bytes = [int64](Get-HcProp $d 'needBytes' 0)
            $f.down_global = [int64](Get-HcProp $d 'globalBytes' 0)
            $f.global_files = [int64](Get-HcProp $d 'globalFiles' 0)
            $f.ro_changed = [int64](Get-HcProp $d 'receiveOnlyChangedFiles' 0) + [int64](Get-HcProp $d 'receiveOnlyChangedDeletes' 0) + [int64](Get-HcProp $d 'receiveOnlyChangedDirectories' 0)
            $f.pull_errors = [int64](Get-HcProp $d 'pullErrors' 0)
            $f.error = [string](Get-HcProp $d 'error' '')
        }
        $cp = Invoke-HcSt -Path ('/rest/db/completion?folder={0}&device={1}' -f $e, [Uri]::EscapeDataString($ServerId))
        if ($cp.ok -and $cp.data) {
            $d = $cp.data
            $f.up_items = [int64](Get-HcProp $d 'needItems' 0) + [int64](Get-HcProp $d 'needDeletes' 0)
            $f.up_bytes = [int64](Get-HcProp $d 'needBytes' 0)
            $f.up_global = [int64](Get-HcProp $d 'globalBytes' 0)
            $f.remote = [string](Get-HcProp $d 'remoteState' '')
        }
        $snap.folders[$id] = $f
    }
    return $snap
}

function Get-HcTotals {
    param($Snap)
    $t = @{ up_items = [int64]0; up_bytes = [int64]0; up_global = [int64]0; down_items = [int64]0; down_bytes = [int64]0; down_global = [int64]0 }
    foreach ($f in $Snap.folders.Values) {
        $t.up_items += $f.up_items; $t.up_bytes += $f.up_bytes; $t.up_global += $f.up_global
        $t.down_items += $f.down_items; $t.down_bytes += $f.down_bytes; $t.down_global += $f.down_global
    }
    $t.up_pct = Get-HcPct $t.up_bytes $t.up_global $t.up_items
    $t.down_pct = Get-HcPct $t.down_bytes $t.down_global $t.down_items
    return $t
}

function Test-HcFolderSettled {
    <# the first full sync of a receive-only folder is done (spec 3.6) #>
    param($F, [bool]$Connected, $ServerGlobalFiles = $null)
    if (-not $Connected -or -not $F.ok) { return $false }
    if ($F.remote -ne 'valid') { return $false }
    if ($F.state -ne 'idle') { return $false }
    if ($F.down_items -gt 0 -or $F.pull_errors -gt 0) { return $false }
    if ($null -ne $ServerGlobalFiles -and $F.global_files -lt [int64]$ServerGlobalFiles) { return $false }
    return $true
}

function Get-HcLocalChanged {
    param([string]$FolderId)
    $r = Invoke-HcSt -Path ('/rest/db/localchanged?folder={0}&page=1&perpage=200' -f [Uri]::EscapeDataString($FolderId)) -TimeoutMs 30000
    $files = @()
    if ($r.ok -and $r.data) {
        foreach ($x in @(Get-HcProp $r.data 'files' @())) {
            if ($null -eq $x) { continue }
            $files += @{ name = [string](Get-HcProp $x 'name' ''); deleted = [bool](Get-HcProp $x 'deleted' $false);
                         size = [int64](Get-HcProp $x 'size' 0); type = [string](Get-HcProp $x 'type' '') }
        }
    }
    return @{ ok = $r.ok; error = $r.error; files = $files }
}

function Set-HcFolderType {
    param([string]$FolderId, [string]$Type)
    return (Invoke-HcSt -Method 'PATCH' -Path ('/rest/config/folders/' + [Uri]::EscapeDataString($FolderId)) -BodyObject @{ type = $Type })
}

function Invoke-HcReview {
    <# spec 3.6 for one receive-only folder. Returns clean|server-wins|mine-win|pending #>
    param([string]$FolderId, [string]$Label)
    $lc = Get-HcLocalChanged $FolderId
    if (-not $lc.ok) { Write-HcWarn ('Could not read the local changes of {0}: {1}' -f $Label, $lc.error); return 'pending' }
    $st = Invoke-HcSt -Path ('/rest/db/status?folder=' + [Uri]::EscapeDataString($FolderId))
    $count = @($lc.files).Count
    $roTotal = [int64](Get-HcProp $st.data 'receiveOnlyChangedFiles' 0) + [int64](Get-HcProp $st.data 'receiveOnlyChangedDeletes' 0) + [int64](Get-HcProp $st.data 'receiveOnlyChangedDirectories' 0)
    if ($roTotal -gt $count) { $count = $roTotal }
    if ($count -eq 0) {
        $r = Set-HcFolderType $FolderId 'sendreceive'
        if (-not $r.ok) { Write-HcWarn ('Could not switch {0} to send-receive: {1}' -f $Label, $r.error); return 'pending' }
        Write-HcStep ('{0}: this PC has nothing the server does not have; it now sends and receives.' -f $Label)
        return 'clean'
    }
    Write-HcSay ''
    Write-HcSay ('{0}: {1} file(s) on this PC differ from the server copy:' -f $Label, $count) 'Yellow'
    $shown = 0
    foreach ($f in $lc.files) {
        if ($shown -ge 30) { break }
        $what = $(if ($f.deleted) { '(deleted here)' } else { '(' + (Format-HcBytes $f.size) + ')' })
        Write-HcSay ('    {0} {1}' -f $f.name, $what)
        $shown++
    }
    if ($count -gt $shown) { Write-HcSay ('    ... and {0} more' -f ($count - $shown)) }
    Write-HcSay '  [S] Server copy wins: these changes on this PC are undone (Syncthing keeps a copy in .stversions).'
    Write-HcSay '  [M] Keep mine: this PC''s files are sent to the server and the other computers. Where the server also has'
    Write-HcSay '      that file, both are kept: this PC''s version is the .sync-conflict copy next to it.'
    $ans = Get-HcAnswer -Key $FolderId -Prompt ('  {0}: type S or M' -f $Label) -Allowed @('S', 'M') -Default ''
    if ($ans -eq 'S') {
        $r = Invoke-HcSt -Method 'POST' -Path ('/rest/db/revert?folder=' + [Uri]::EscapeDataString($FolderId)) -TimeoutMs 60000
        if (-not $r.ok) { Write-HcWarn ('Revert failed: ' + $r.error); return 'pending' }
        $ok = $false
        for ($i = 0; $i -lt 120; $i++) {
            Start-Sleep -Seconds 1
            $s = Invoke-HcSt -Path ('/rest/db/status?folder=' + [Uri]::EscapeDataString($FolderId))
            if ($s.ok) {
                $left = [int64](Get-HcProp $s.data 'receiveOnlyChangedFiles' 0) + [int64](Get-HcProp $s.data 'receiveOnlyChangedDeletes' 0) + [int64](Get-HcProp $s.data 'receiveOnlyChangedDirectories' 0)
                $need = [int64](Get-HcProp $s.data 'needTotalItems' 0)
                if ($left -eq 0 -and $need -eq 0 -and [string](Get-HcProp $s.data 'state' '') -eq 'idle') { $ok = $true; break }
            }
        }
        if (-not $ok) { Write-HcWarn ('{0}: the server copy is still being restored; run the line again later to finish.' -f $Label); return 'pending' }
        $r = Set-HcFolderType $FolderId 'sendreceive'
        if (-not $r.ok) { Write-HcWarn ('Could not switch {0} to send-receive: {1}' -f $Label, $r.error); return 'pending' }
        Write-HcStep ('{0}: the server copy won; this PC now sends and receives.' -f $Label)
        return 'server-wins'
    }
    if ($ans -eq 'M') {
        $r = Set-HcFolderType $FolderId 'sendreceive'
        if (-not $r.ok) { Write-HcWarn ('Could not switch {0} to send-receive: {1}' -f $Label, $r.error); return 'pending' }
        Write-HcStep ('{0}: this PC''s files are being sent to the server (where both had a file, both copies are kept).' -f $Label)
        return 'mine-win'
    }
    Write-HcWarn ('{0} stays receive-only (no answer). Run the join line again to finish the review.' -f $Label)
    return 'pending'
}

function Show-HcProgress {
    <# H11: Write-Progress bars + an ASCII bar line (in place on a console, every 10 s when redirected) #>
    param($Totals, $Rate, [bool]$Connected, [bool]$Force = $false)
    $upEst = ($Totals.up_items -gt 0 -and $null -eq $Rate.up_eta)
    $upText = Format-HcLeft -Items $Totals.up_items -Bytes $Totals.up_bytes -EtaS $Rate.up_eta -Estimating:$upEst
    $pctUp = [int][Math]::Floor($Totals.up_pct)
    Write-Progress -Id 1 -Activity 'Home Cloud - files left to upload to the server' -Status ('{0:0.0}%  {1}' -f $Totals.up_pct, $upText) -PercentComplete $pctUp
    $hasDown = ($Totals.down_items -gt 0 -or $Totals.down_bytes -gt 0)
    if ($hasDown) {
        $dnEst = ($null -eq $Rate.down_eta)
        $dnText = Format-HcLeft -Items $Totals.down_items -Bytes $Totals.down_bytes -EtaS $Rate.down_eta -Estimating:$dnEst
        Write-Progress -Id 2 -Activity 'Home Cloud - files left to download from the server' -Status ('{0:0.0}%  {1}' -f $Totals.down_pct, $dnText) -PercentComplete ([int][Math]::Floor($Totals.down_pct))
    } else { Write-Progress -Id 2 -Activity 'Home Cloud - files left to download from the server' -Completed }
    $line = Format-HcProgressLine -Label 'Upload to asus' -Pct $Totals.up_pct -Items $Totals.up_items -Bytes $Totals.up_bytes -EtaS $Rate.up_eta -Estimating:$upEst
    $line2 = ''
    if ($hasDown) {
        $line2 = Format-HcProgressLine -Label 'Download' -Pct $Totals.down_pct -Items $Totals.down_items -Bytes $Totals.down_bytes -EtaS $Rate.down_eta -Estimating:($null -eq $Rate.down_eta)
    }
    if (-not $Connected) { $line += '  (waiting for the connection)' }
    $now = [DateTime]::UtcNow
    $redirected = $true
    try { $redirected = [Console]::IsOutputRedirected } catch { }
    if ($redirected) {
        $key = $line + '|' + $line2
        # a new line every 10 s while it changes; the final (forced) line only when it differs from the last one shown
        if ($key -ne $script:HcLastBarKey -and ($Force -or ($now - $script:HcLastBarAt).TotalSeconds -ge 10)) {
            Write-Host $line
            if ($line2) { Write-Host $line2 }
            $script:HcLastBarKey = $key; $script:HcLastBarAt = $now
        }
    } else {
        $w = 119
        try { $w = [Math]::Max(40, [Console]::WindowWidth - 1) } catch { }
        $show = $line
        if ($line2) { $show = $line + '  |  ' + ($line2 -replace '^Download\s+', 'Download ') }
        if ($show.Length -gt $w) { $show = $show.Substring(0, $w) }
        [Console]::Write("`r" + $show.PadRight($w))
        $script:HcBarInPlace = $true
    }
    if (($now - $script:HcLastLogAt).TotalSeconds -ge 30 -or $Force) {
        Write-HcLog ('progress: ' + $line + $(if ($line2) { ' | ' + $line2 } else { '' }))
        $script:HcLastLogAt = $now
    }
}

function End-HcProgressLine {
    if ($script:HcBarInPlace) { [Console]::WriteLine(); $script:HcBarInPlace = $false }
}

# ------------------------------------------------------------------------------------------------ main

function Invoke-HcJoin {
    param([string]$ServerParam, [string]$HomeParam, [bool]$NoAuto, [bool]$NoShort, [string]$Direct, [string]$GuiParam,
          [string]$ListenParam, [string]$AppsParam)
    $ErrorActionPreference = 'Stop'
    $staging = ($env:HUB_STAGING -eq '1')
    $script:HcLastBarKey = ''; $script:HcLastBarAt = [DateTime]::MinValue; $script:HcLastLogAt = [DateTime]::MinValue
    $script:HcBarInPlace = $false
    [System.Net.ServicePointManager]::Expect100Continue = $false
    Write-Host ''
    Write-Host 'Home Cloud - add this computer' -ForegroundColor Cyan

    # ---- 0. refuse and pre-check (nothing is written before these pass) ----
    $why = Test-HcUnderClaude -Ancestors (Get-HcAncestorNames) -ClaudeCode $env:CLAUDECODE
    if ($why) {
        Write-HcFail ('setup stopped: {0}. Open a normal PowerShell window yourself and paste the line there. Nothing was changed.' -f $why)
        return 2
    }
    if ($PSVersionTable.PSVersion.Major -lt 5) { Write-HcFail 'Windows PowerShell 5.1 is needed. Nothing was changed.'; return 2 }
    if (Test-HcElevated) {
        Write-HcFail 'this window runs as administrator. Open a normal (not admin) PowerShell window and paste the line again. Nothing was changed.'
        return 2
    }
    if (-not (Test-HcRendered)) { Write-HcFail 'this script must be fetched from your Home Cloud server (the line on the dashboard). Nothing was changed.'; return 2 }
    $code = $script:HcRendered.Code
    $srv = Resolve-HcServer -Param $ServerParam -Rendered $script:HcRendered.Server
    if (-not $srv) { Write-HcFail 'the server address is not valid (host:port). Nothing was changed.'; return 2 }
    if ($staging) {
        $bad = Test-HcStagingServer $srv
        if ($bad) { Write-HcFail ($bad + '. Nothing was changed.'); return 2 }
    }
    if (-not $env:USERPROFILE) { Write-HcFail 'USERPROFILE is not set. Nothing was changed.'; return 2 }
    $hc = $HomeParam
    if (-not $hc) { $hc = Join-Path $env:USERPROFILE 'HomeCloudAgent' }
    $hc = Get-HcFullPath $hc
    $desktop = Get-HcDesktop
    $startup = Get-HcStartup
    # v2 (H12.6): a new PC's files folder is %USERPROFILE%\Home Cloud; a re-run keeps the one this PC already uses
    $filesRoot = Join-Path $env:USERPROFILE $script:HcFilesDirName
    $prevFiles = Get-HcPreviousFilesRoot $hc
    if ($prevFiles) { $filesRoot = $prevFiles }
    $wantFiles = ($script:HcRendered.WantFiles -eq '1')
    $wantApps = ($script:HcRendered.WantApps -eq '1')
    $typed = $AppsParam
    if (-not $typed) { $typed = ConvertFrom-HcB64 $script:HcRendered.AppsPathB64 }
    if ($staging) {
        $bad = Test-HcStagingPaths @($hc, $desktop, $startup, $filesRoot, $typed)
        if ($bad) { Write-HcFail ($bad + '. Nothing was changed.'); return 2 }
    }
    $pin = Resolve-HcServerPin ($srv.Split(':')[0])
    if ($pin.error) {
        Write-HcFail ('Home Cloud talks to the server only over Tailscale, but {0}. Is Tailscale running and signed in with your account? Nothing was changed.' -f $pin.error)
        return 3
    }
    $script:HcHubBase = 'http://{0}/' -f $srv
    # every request of this join goes to that checked address (the name is only the Host header)
    $script:HcHubPin = @{ base = ('http://{0}:{1}/' -f $pin.ip, $srv.Split(':')[1]); host = $srv }
    $ping = Invoke-HcHub -Path 'api/ping' -TimeoutMs 10000
    if (-not $ping.ok) {
        Write-HcFail ('cannot reach the Home Cloud server at {0} ({1}). Is Tailscale running and signed in with your account? Nothing was changed.' -f $script:HcHubBase, $ping.error)
        return 3
    }
    $cs = Invoke-HcHub -Path ('api/join/code-status?code=' + $code)
    $csState = [string](Get-HcProp $cs.data 'state' '')
    if ($cs.ok -and ($csState -eq 'expired' -or $csState -eq 'unknown')) {
        Write-HcFail ('this join code is {0}. Create a new one on the dashboard (Computers > Add a computer). Nothing was changed.' -f $csState)
        return 3
    }

    # ---- from here on we write into the client folder ----
    [void][System.IO.Directory]::CreateDirectory($hc)
    [void][System.IO.Directory]::CreateDirectory((Join-Path $hc 'secrets'))
    [void][System.IO.Directory]::CreateDirectory((Join-Path $hc 'syncthing'))
    $script:HcLogPath = Join-Path $hc 'join.log'
    Write-HcLog ('==== join {0} (hub {1}, code {2}, staging {3}) ====' -f $script:HcRendered.HubVersion, $script:HcHubBase, $code, $staging)
    Write-HcStep ('Server {0} answers (Home Cloud {1}).' -f $srv, [string](Get-HcProp $ping.data 'version' '?'))
    $tsExe = ''
    if ($staging) { $tsExe = [string]$env:HOMECLOUD_TAILSCALE_EXE } else { $tsExe = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe' }
    if ($tsExe -and [System.IO.File]::Exists($tsExe)) {
        $ts = Invoke-HcExe -Exe $tsExe -Arguments 'status --json' -TimeoutS 20
        $bs = ''
        try { $bs = [string](ConvertFrom-Json $ts.out).BackendState } catch { }
        if ($bs -eq 'Running') { Write-HcStep 'Tailscale is up.' } else { Write-HcWarn ('Tailscale state: ' + $(if ($bs) { $bs } else { 'unknown' })) }
    } else { Write-HcLog 'tailscale not checked (not found)' }

    # ---- 1. layout ----
    $folders = @{ apps = ''; files = ''; rt = ''; extra = [ordered]@{} }
    $firstLines = @()
    $detect = [ordered]@{ apps_found = @(); rt_mode = 'none'; onedrive_desktop = $false; local_engines_stopped = @(); apps_source = ''
                          local_engines_running = @() }
    $layout = $null
    if ($wantApps) {
        $layout = Find-HcLayout -Typed $typed -Desktop $desktop -UserProfile $env:USERPROFILE
        if ($staging) {
            $chk = @($layout.root, $layout.rt_path) + @($layout.extra.Values)
            $bad = Test-HcStagingPaths $chk
            if ($bad) { Write-HcFail ($bad + '.'); return 2 }
        }
        $folders.apps = $layout.root
        $detect.apps_found = @($layout.apps | ForEach-Object { $_.name })
        $detect.rt_mode = $layout.rt_mode
        $detect.apps_source = $layout.source
        if ($layout.created) { Write-HcStep ('No APPLICATIONS folder was found; created {0}.' -f $layout.root) }
        else { Write-HcStep ('Apps folder: {0} ({1} app{2} found{3}).' -f $layout.root, @($layout.apps).Count, $(if (@($layout.apps).Count -eq 1) { '' } else { 's' }), $(if (@($layout.apps).Count) { ': ' + (($layout.apps | ForEach-Object { $_.name }) -join ', ') } else { '' })) }
        if ($layout.rt_mode -eq 'separate') {
            $folders.rt = $layout.rt_path
            $firstLines = @('/Reverse Trading')
            Write-HcStep ('Reverse Trading lives outside the apps folder ({0}); it syncs as its own folder.' -f $layout.rt_path)
        } elseif ($layout.rt_mode -eq 'missing') { Write-HcStep 'Reverse Trading is not on this PC; it comes from the server.' }
        foreach ($k in $layout.extra.Keys) { $folders.extra[$k] = $layout.extra[$k]; Write-HcStep ('Also syncing {0} ({1}).' -f $layout.extra[$k], $k) }
        if (Test-HcOneDrivePath $layout.root) {
            $detect.onedrive_desktop = $true
            $odRunning = @(Get-Process -Name 'OneDrive' -ErrorAction SilentlyContinue).Count -gt 0
            if ($odRunning) {
                Write-HcWarn 'The apps folder is inside OneDrive. Two sync programs on one folder can clash, and data\ folders (tokens) upload to OneDrive.'
                if (-not $staging) {
                    $keep = Set-HcAlwaysKeep $layout.root
                    if ($keep.ok) { Write-HcStep 'Marked the apps folder and everything in it "Always keep on this device" in OneDrive.' }
                    else {
                        Write-HcLog ('attrib exit codes: ' + (@($keep.codes) -join ', '))
                        Write-HcWarn 'Could not mark the apps folder "Always keep on this device". In Explorer right-click it > Always keep on this device.'
                    }
                }
            }
        }
    }
    # ---- 0b. old engines: on EVERY join (Files-only too), decided by the engine ports (spec 6.2 step 0) ----
    $engApps = $null
    if ($layout) { $engApps = @(Get-HcLayoutApps $layout) }
    $engRc = Invoke-HcEngineStep -Detect $detect -Apps $engApps -Typed $typed -Desktop $desktop -UserProfile $env:USERPROFILE
    if ($engRc -ne 0) { return $engRc }
    # ---- 0c. park the old trading apps' autostarts until the guarded code is here (money-8) ----
    $parked = $null
    $tradeApps = @(@($engApps) | Where-Object { $null -ne $_ -and ($_.kind -eq 'rt' -or $_.kind -eq 'hanko') })
    if ($wantApps -and $tradeApps.Count -gt 0) {
        $parked = Disable-HcAppAutostarts -Startup $startup -UserProfile $env:USERPROFILE
    } elseif ((@($detect.local_engines_stopped).Count + @($detect.local_engines_running).Count) -gt 0) { Show-HcScheduledTasks }
    if ($wantFiles) {
        $folders.files = $filesRoot
        if (-not [System.IO.Directory]::Exists($filesRoot)) { [void][System.IO.Directory]::CreateDirectory($filesRoot) }
        Write-HcStep ('Files folder: {0}' -f $filesRoot)
    }

    # ---- 2. downloads (to .hcpart files first; nothing running is touched yet) ----
    $stExe = Join-Path $hc 'syncthing\syncthing.exe'
    $stPart = ''
    $wantSha = $script:HcRendered.StSha256.ToUpperInvariant()
    if (-not ([System.IO.File]::Exists($stExe) -and (Get-HcSha256 -Path $stExe) -eq $wantSha)) {
        $stPart = $stExe + '.hcpart'
        $size = [int64]0; [void][int64]::TryParse($script:HcRendered.StSize, [ref]$size)
        Write-HcStep ('Downloading Syncthing {0} ({1})...' -f $script:HcRendered.StVersion, (Format-HcBytes $size))
        $r = Invoke-HcHttp -Url ($script:HcHubBase + 'download/syncthing.exe') -OutFile $stPart -TimeoutMs 60000 -Activity 'Home Cloud - downloading Syncthing' -ExpectBytes $size
        if ($r.status -ne 200) { Write-HcFail ('could not download Syncthing: ' + $(if ($r.error) { $r.error } else { 'HTTP ' + $r.status })); return 4 }
        $got = Get-HcSha256 -Path $stPart
        if ($got -ne $wantSha) {
            try { [System.IO.File]::Delete($stPart) } catch { }
            Write-HcFail 'the downloaded Syncthing does not match the server''s checksum; nothing was installed. Try again.'
            return 4
        }
    } else { Write-HcStep 'Syncthing is already installed (checksum ok).' }
    $av = Invoke-HcHub -Path 'agent/version'
    $agentSha = [string](Get-HcProp $av.data 'sha256' '')
    $agentVersion = [string](Get-HcProp $av.data 'version' '')
    if (-not $av.ok -or $agentSha -notmatch '^[0-9A-Fa-f]{64}$') { Write-HcFail ('the server has no Home Cloud agent to give out yet (' + $av.error + ').'); return 4 }
    $ap = Invoke-HcHttp -Url ($script:HcHubBase + 'agent/agent.ps1') -TimeoutMs 30000
    if ($ap.status -ne 200 -or (Get-HcSha256 -Bytes $ap.bytes) -ne $agentSha.ToUpperInvariant()) { Write-HcFail 'the downloaded agent does not match the server''s checksum; nothing was installed.'; return 4 }
    $avb = Invoke-HcHttp -Url ($script:HcHubBase + 'agent/agent.vbs') -TimeoutMs 30000
    if ($avb.status -ne 200 -or $avb.text -notmatch 'agent\.ps1' -or $avb.text -notmatch 'WScript\.Shell') { Write-HcFail 'could not download agent.vbs.'; return 4 }
    $lv = Invoke-HcHttp -Url ($script:HcHubBase + 'join/leave.ps1') -TimeoutMs 30000
    if ($lv.status -ne 200 -or $lv.text -notmatch 'Home Cloud') { Write-HcFail 'could not download leave.ps1.'; return 4 }
    $ign = @{}
    foreach ($k in @('apps', 'single', 'files')) {
        foreach ($part in @('local', 'shared')) {
            $r = Invoke-HcHttp -Url ($script:HcHubBase + ('ignore/{0}/{1}.txt' -f $k, $part)) -TimeoutMs 15000
            if ($r.status -ne 200 -or $null -eq $r.bytes -or $r.bytes.Length -eq 0) { Write-HcFail ('could not download the ignore rules ({0}/{1}).' -f $k, $part); return 4 }
            $ign[$k + '/' + $part] = $r.bytes
        }
        if ($k -ne 'single') {
            # v2 (H12.2): the PC layout = the mandatory rules + the keep section (a hub without pc.txt: built in)
            $r = Invoke-HcHttp -Url ($script:HcHubBase + ('ignore/{0}/pc.txt' -f $k)) -TimeoutMs 15000
            if ($r.status -eq 200 -and $null -ne $r.bytes -and $r.bytes.Length -gt 0) { $ign[$k + '/pc'] = $r.bytes }
            elseif ($r.status -eq 404) {
                [byte[]]$lb = $ign[$k + '/local']
                if ($lb.Length -gt 0 -and $lb[$lb.Length - 1] -ne 10) { $lb = $lb + [byte[]]@(10) }
                $ign[$k + '/pc'] = [byte[]]($lb + (Get-HcBuiltinKeepSection $k))
                Write-HcLog ('ignore/{0}/pc.txt: the hub has none; local.txt + the built-in keep section' -f $k)
            } else { Write-HcFail ('could not download the ignore rules ({0}/pc).' -f $k); return 4 }
        }
    }
    Write-HcStep ('Downloaded the Home Cloud agent {0}.' -f $agentVersion)

    # ---- stop the old agent + our Syncthing (a re-run), then put the new files in place ----
    $apiKeyPath = Join-Path $hc 'secrets\apikey.txt'
    $apiKey = ''
    if ([System.IO.File]::Exists($apiKeyPath)) { $apiKey = ([System.IO.File]::ReadAllText($apiKeyPath)).Trim() }
    if ($apiKey -notmatch '^[A-Za-z0-9]{32,}$') { $apiKey = New-HcRandom 32 }
    $stHome = Join-Path $hc 'syncthing-home'
    $cfgPath = Join-Path $stHome 'config.xml'
    $oldGui = ''
    if ([System.IO.File]::Exists($cfgPath)) { try { $oldGui = Get-HcXmlGui (Read-HcXml $cfgPath) } catch { } }
    $hadAgent = Stop-HcAgent $hc
    $hadSt = Stop-HcSyncthing -Dir $hc -Gui $oldGui -ApiKey $apiKey
    if ($hadAgent -or $hadSt) { Write-HcStep 'Stopped the running Home Cloud agent and Syncthing for the update.' }
    if ($stPart) {
        try {
            if ([System.IO.File]::Exists($stExe)) { [System.IO.File]::Delete($stExe) }
            [System.IO.File]::Move($stPart, $stExe)
        } catch { Write-HcFail ('could not replace syncthing.exe: ' + (Get-HcShortError $_)); return 4 }
    }
    Write-HcFileAtomic -Path (Join-Path $hc 'agent.ps1') -Bytes $ap.bytes
    Write-HcFileAtomic -Path (Join-Path $hc 'agent.vbs') -Bytes $avb.bytes
    Write-HcFileAtomic -Path (Join-Path $hc 'leave.ps1') -Bytes $lv.bytes
    $stopFile = Join-Path $hc 'agent.stop'
    if ([System.IO.File]::Exists($stopFile)) { [System.IO.File]::Delete($stopFile) }

    # ---- 3. identity ----
    [void][System.IO.Directory]::CreateDirectory($stHome)
    if (-not [System.IO.File]::Exists((Join-Path $stHome 'cert.pem'))) {
        $pw = New-HcRandom 24
        $g = Invoke-HcExe -Exe $stExe -Arguments ('generate --home="{0}" --gui-user=hub --gui-password={1} --no-port-probing' -f $stHome, $pw) -TimeoutS 120
        if ($g.code -ne 0 -or -not [System.IO.File]::Exists($cfgPath)) { Write-HcFail ('Syncthing could not create its identity: ' + (($g.err + ' ' + $g.out) -replace '\s+', ' ').Trim()); return 6 }
        [System.IO.File]::WriteAllText((Join-Path $hc 'secrets\gui-password.txt'), $pw, [System.Text.Encoding]::ASCII)
        Write-HcStep 'Created this computer''s Syncthing identity.'
    }
    $di = Invoke-HcExe -Exe $stExe -Arguments ('device-id --home="{0}"' -f $stHome) -TimeoutS 60
    $selfId = Get-HcDeviceIdFromText $di.out
    if (-not $selfId) { Write-HcFail 'could not read this computer''s Syncthing device id.'; return 6 }
    Write-HcLog ('device id ' + $selfId)

    # ---- 4. config.xml: options, GUI, API key ----
    $doc = Read-HcXml $cfgPath
    $gui = $GuiParam
    if (-not $gui) { $gui = Select-HcGuiAddress (Get-HcXmlGui $doc) }
    if ($gui -notmatch '^127\.0\.0\.1:\d{1,5}$') { Write-HcFail 'no free local port for Syncthing (127.0.0.1:8384-8399).'; return 6 }
    $listen = $ListenParam
    if (-not $listen) { $listen = 'tcp://127.0.0.1:22000' }
    Set-HcStOptions -Doc $doc -Gui $gui -Listen $listen -ApiKey $apiKey
    Save-HcXml $doc $cfgPath
    [System.IO.File]::WriteAllText($apiKeyPath, $apiKey, [System.Text.Encoding]::ASCII)
    $script:HcApiKey = $apiKey
    $script:HcGuiBase = 'http://' + $gui

    # ---- 5. folder roots: ignore files, CLAUDE.md ----
    $plan = @()
    if ($folders.apps) { $plan += @{ id = 'apps'; path = $folders.apps; kind = 'apps'; first = $firstLines } }
    if ($folders.files) { $plan += @{ id = 'files'; path = $folders.files; kind = 'files'; first = @() } }
    if ($folders.rt) { $plan += @{ id = 'rt'; path = $folders.rt; kind = 'single'; first = @() } }
    foreach ($k in $folders.extra.Keys) { $plan += @{ id = $k; path = $folders.extra[$k]; kind = 'single'; first = @() } }
    foreach ($p in $plan) {
        $part = 'local'
        if ($p.kind -ne 'single') { $part = 'pc' }          # v2: apps and files have the per-PC keep list
        $w = Write-HcFolderIgnores -Folder $p.path -Local $ign[$p.kind + '/' + $part] -Shared $ign[$p.kind + '/shared'] -FirstLines $p.first
        if ($w.kept -ge 0) {
            if ($w.kept -gt 0) {
                Write-HcStep ('{0}: the {1} item{2} already on this PC stay here (kept); the rest of the cloud is shown in the Home Cloud app and downloads when you open it.' -f $p.path, $w.kept, $(if ($w.kept -eq 1) { '' } else { 's' }))
            } else {
                Write-HcStep ('{0}: your cloud files are shown in the Home Cloud app and download when you open them (nothing is copied to this PC up front).' -f $p.path)
            }
        }
        if ($w.renamed) {
            Write-HcStep ('{0}: the old .stignore was kept as {1}.' -f $p.path, [System.IO.Path]::GetFileName($w.renamed))
            if (@($w.migrated).Count) {
                Write-HcSay ('    These rules moved to the shared .stglobalignore: ' + (@($w.migrated) -join ', '))
            }
        }
    }
    Write-HcStep 'Wrote the sync ignore rules (tokens, data and caches never leave a computer).'
    if ($folders.apps) {
        $cm = Add-HcClaudeMd $folders.apps
        if ($cm -eq 'created') { Write-HcStep 'Created CLAUDE.md in the apps folder with the line @SERVER-APPS.md (Claude Code on this PC follows the server rules).' }
        elseif ($cm -eq 'appended') { Write-HcStep 'Added the line @SERVER-APPS.md to CLAUDE.md in the apps folder.' }
    }

    # ---- 6. pair ----
    $computer = [string]$env:COMPUTERNAME
    $name = ($computer.ToLowerInvariant() -replace '[^a-z0-9._ -]+', '-').Trim('-', ' ')
    if (-not $name) { $name = 'pc' }
    $body = [ordered]@{
        code      = $code
        device_id = $selfId
        name      = $name
        computer  = $computer
        folders   = [ordered]@{
            apps  = $(if ($folders.apps) { $folders.apps } else { $null })
            files = $(if ($folders.files) { $folders.files } else { $null })
            rt    = $(if ($folders.rt) { $folders.rt } else { $null })
            extra = $folders.extra
        }
        detect    = $detect
    }
    $pr = Invoke-HcHub -Method 'POST' -Path 'api/pair' -BodyObject $body -TimeoutMs 60000
    if (-not $pr.ok) {
        Write-HcFail ('the server did not accept this computer: ' + $pr.error)
        if ($hadAgent -and [System.IO.File]::Exists((Join-Path $hc 'client.json'))) {
            $cmd = Get-HcAgentCommand -Dir $hc -NoTray:$staging
            try { [void](Start-Process -FilePath $cmd.exe -ArgumentList $cmd.args -WindowStyle Hidden -PassThru) } catch { }
        }
        return 5
    }
    $pair = $pr.data
    $serverId = [string](Get-HcProp $pair 'server_device_id' '')
    $name = [string](Get-HcProp $pair 'name' $name)
    $addresses = @(Get-HcProp $pair 'addresses' @())
    if ($Direct) { $addresses = @($Direct) }
    Write-HcSay ('Paired with {0} as "{1}".' -f [string](Get-HcProp $pair 'server_name' 'asus'), $name) 'Green'
    foreach ($wtext in @(Get-HcProp $pair 'warnings' @())) { if ($wtext) { Write-HcWarn ([string]$wtext) } }

    # ---- 7. asus + folders into config.xml ----
    $pathOf = @{ apps = $folders.apps; files = $folders.files; rt = $folders.rt }
    foreach ($k in $folders.extra.Keys) { $pathOf[$k] = $folders.extra[$k] }
    $flist = @()
    $roFolders = @()
    foreach ($f in @(Get-HcProp $pair 'folders' @())) {
        $fid = [string]$f.id
        if (-not $pathOf.ContainsKey($fid) -or -not $pathOf[$fid]) { continue }
        $type = [string]$f.pc_type
        if ($type -ne 'sendreceive') { $type = 'receiveonly' }
        $flist += @{ id = $fid; label = [string]$f.label; path = $pathOf[$fid]; type = $type }
        if ($type -eq 'receiveonly') { $roFolders += @{ id = $fid; label = [string]$f.label } }
    }
    $doc = Read-HcXml $cfgPath
    Set-HcStDevicesFolders -Doc $doc -SelfId $selfId -ServerId $serverId -ServerName ([string](Get-HcProp $pair 'server_name' 'asus')) -Addresses $addresses -Folders $flist
    Save-HcXml $doc $cfgPath
    Write-HcStep ('Folders: ' + (($flist | ForEach-Object { '{0} ({1})' -f $_.label, $(if ($_.type -eq 'sendreceive') { 'send and receive' } else { 'receive first, then review' }) }) -join ', '))

    # ---- 8. client.json, leave.ps1, shortcuts ----
    $hubUrl = $script:HcHubBase
    $cj = New-HcClientJson -Name $name -Pair $pair -Hub $hubUrl -FilesRoot $folders.files -AppsRoot $folders.apps -Folders $folders -SelfId $selfId -Gui $gui -AgentVersion $agentVersion -Parked $parked -Shortcuts (-not $NoShort)
    Write-HcText -Path (Join-Path $hc 'client.json') -Text $cj
    $agentCmd = Get-HcAgentCommand -Dir $hc -NoTray:$staging
    # ---- 8a. the desktop app (H14.6): installed by the agent's own code (the same checks as its updates) ----
    $app = Install-HcDesktopApp -Dir $hc
    if ($app.result -eq 'installed' -or $app.result -eq 'updated' -or $app.result -eq 'current') {
        Write-HcStep ('Installed the Home Cloud app {0} (Start menu and Desktop: "Home Cloud").' -f $app.version)
    } elseif ($app.result -eq 'no-offer') {
        Write-HcStep 'The server has no Home Cloud app to give out yet; it installs itself later.'
    } elseif ($app.result -eq 'waits') {
        Write-HcStep ('The Home Cloud app is open; version {0} is installed by itself after you close it.' -f $app.version)
    } else {
        Write-HcWarn ('The Home Cloud app could not be installed now ({0}); Home Cloud tries again by itself later.' -f $(if ($app.error) { $app.error } else { $app.result }))
    }
    if (-not $NoAuto) {
        [void][System.IO.Directory]::CreateDirectory($startup)
        New-HcLnk -Path (Join-Path $startup 'Home Cloud.lnk') -Target $agentCmd.exe -Arguments $agentCmd.args -WorkDir $hc -WindowStyle 7 -Description 'Home Cloud agent'
        $old = Join-Path $startup 'Server Sync.lnk'
        if ([System.IO.File]::Exists($old) -and (Get-HcLnkTarget $old) -match '(?i)syncthing') { [System.IO.File]::Delete($old); Write-HcStep 'Removed the old Startup shortcut "Server Sync".' }
        Write-HcStep 'Home Cloud starts when you sign in (Startup\Home Cloud.lnk).'
    }
    if (-not $NoShort) {
        [void][System.IO.Directory]::CreateDirectory($desktop)
        $host0 = $srv.Split(':')[0]
        # v2 (H13): "Home Cloud" on the Desktop is the app (made by -InstallApp); the old browser link goes, so the
        # Desktop has one "Home Cloud". Until the app is installed the link stays (the agent replaces it later).
        $oldUrl = Join-Path $desktop 'Home Cloud.url'
        $appLnk = Join-Path $desktop 'Home Cloud.lnk'
        if ([System.IO.File]::Exists($appLnk)) {
            if ([System.IO.File]::Exists($oldUrl) -and (Test-HcOwnUrlFile -Path $oldUrl -Url $hubUrl)) { [System.IO.File]::Delete($oldUrl) }
        } else { Write-HcUrlFile -Path $oldUrl -Url $hubUrl }
        if ($folders.files) {
            New-HcLnk -Path (Join-Path $desktop 'Home Cloud Files.lnk') -Target $folders.files -Description 'Home Cloud - the files of your cloud on this PC'
            $oldLnk = Join-Path $desktop 'Cloud.lnk'
            if ([System.IO.File]::Exists($oldLnk) -and ((Get-HcLnkTarget $oldLnk).Trim() -ieq $folders.files)) { [System.IO.File]::Delete($oldLnk) }
        }
        Write-HcUrlFile -Path (Join-Path $desktop 'Reverse Trading (server).url') -Url ('http://{0}/' -f $host0)
        Write-HcUrlFile -Path (Join-Path $desktop 'Trading View (server).url') -Url ('http://{0}:8771/' -f $host0)
        Write-HcUrlFile -Path (Join-Path $desktop 'Hankotrade (server).url') -Url ('http://{0}:8784/' -f $host0)
        Write-HcStep 'Desktop shortcuts: Home Cloud, Home Cloud Files, Reverse Trading (server), Trading View (server), Hankotrade (server).'
    }

    # ---- 9. start the agent (it starts Syncthing) ----
    try {
        $ag = Start-Process -FilePath $agentCmd.exe -ArgumentList $agentCmd.args -WorkingDirectory $hc -WindowStyle Hidden -PassThru
        Write-HcLog ('agent started (pid {0})' -f $ag.Id)
    } catch { Write-HcWarn ('Could not start the Home Cloud agent: ' + (Get-HcShortError $_)) }
    Write-HcStep 'Started the Home Cloud agent; it keeps Syncthing running.'
    $healthy = $false
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 1
        if ((Invoke-HcJson -Url ($script:HcGuiBase + '/rest/noauth/health') -TimeoutMs 2000).ok) { $healthy = $true; break }
    }
    if (-not $healthy -and @(Get-HcOurSyncthing $stExe).Count -eq 0) {
        Write-HcLog 'Syncthing not up after 60 s; starting it directly (the agent adopts it)'
        $a = 'serve --home="{0}" --no-browser --no-upgrade --log-file="{1}" --log-max-size=10485760 --log-max-old-files=3' -f $stHome, (Join-Path $hc 'syncthing.log')
        try { [void](Start-Process -FilePath $stExe -ArgumentList $a -WindowStyle Hidden -WorkingDirectory $hc -PassThru) } catch { }
        for ($i = 0; $i -lt 60; $i++) {
            Start-Sleep -Seconds 1
            if ((Invoke-HcJson -Url ($script:HcGuiBase + '/rest/noauth/health') -TimeoutMs 2000).ok) { $healthy = $true; break }
        }
    }
    if (-not $healthy) {
        Write-HcFail ('Syncthing did not start on this PC; see {0}. Run the line again to retry.' -f (Join-Path $hc 'syncthing.log'))
        return 6
    }

    # ---- 10. progress (H11) + review (spec 3.6) ----
    Write-HcSay ''
    Write-HcSay 'Syncing. The bars show the files left to upload to the server (and to download from it).' 'Cyan'
    if ($roFolders.Count -gt 0) { Write-HcSay 'Keep this window open until it says done: the folders that start receive-only are reviewed once the first sync is complete.' }
    else { Write-HcSay 'You can close this window at any time; syncing continues in the background (the round Home Cloud icon by the clock).' }
    $ids = @($flist | ForEach-Object { $_.id })
    $samples = New-Object System.Collections.ArrayList
    $review = @{}
    foreach ($r in $roFolders) { $review[$r.id] = @{ label = $r.label; result = ''; stable = 0; since = $null } }
    $maxWait = 6 * 3600
    if ($staging) { $maxWait = 300; $mw = 0; if ([int]::TryParse([string]$env:HOMECLOUD_TEST_WAIT_S, [ref]$mw) -and $mw -gt 0) { $maxWait = $mw } }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $nextHub = 0.0; $serverView = $null; $hinted = $false; $doneSince = $null
    $allDone = $false
    while ($sw.Elapsed.TotalSeconds -lt $maxWait) {
        $t = $sw.Elapsed.TotalSeconds
        $snap = Get-HcSnapshot -ServerId $serverId -FolderIds $ids
        if ($t -ge $nextHub) {
            $ps = Invoke-HcHub -Path ('api/pair/status?device=' + $selfId) -TimeoutMs 10000
            if ($ps.ok) {
                $serverView = @{}
                foreach ($fo in @(Get-HcProp $ps.data 'folders' @())) {
                    $sv = Get-HcProp $fo 'server' $null
                    if ($sv) { $serverView[[string]$fo.id] = [int64](Get-HcProp $sv 'global_files' 0) }
                }
                Write-HcLog ('server view: ' + [string](Get-HcProp $ps.data 'text' ''))
            }
            $nextHub = $t + 10
        }
        if (-not $snap.up) { Start-Sleep -Seconds 2; continue }
        $tot = Get-HcTotals $snap
        $rate = Add-HcSample -Samples $samples -T $t -Up $tot.up_bytes -Down $tot.down_bytes
        Show-HcProgress -Totals $tot -Rate $rate -Connected $snap.connected
        if (-not $snap.connected -and $t -ge 120 -and -not $hinted) {
            End-HcProgressLine
            Write-HcWarn 'Not connected to the server yet. Check that Tailscale is running and signed in on this PC and on asus; still waiting...'
            $hinted = $true
        }
        $pending = 0
        foreach ($rid in @($review.Keys)) {
            $rv = $review[$rid]
            if ($rv.result) { continue }
            $f = $snap.folders[$rid]
            $sg = $null
            if ($serverView -and $serverView.ContainsKey($rid)) { $sg = $serverView[$rid] }
            if (Test-HcFolderSettled -F $f -Connected $snap.connected -ServerGlobalFiles $sg) { $rv.stable++ } else { $rv.stable = 0 }
            if (Test-HcFolderSettled -F $f -Connected $snap.connected -ServerGlobalFiles $null) { if ($null -eq $rv.since) { $rv.since = $t } } else { $rv.since = $null }
            $loose = ($null -ne $rv.since -and ($t - $rv.since) -ge 30)
            if ($rv.stable -ge 3 -or $loose) {
                End-HcProgressLine
                $res = Invoke-HcReview -FolderId $rid -Label $rv.label
                $rv.result = $res
                $rep = Invoke-HcHub -Method 'POST' -Path 'api/pair/review' -BodyObject @{ device_id = $selfId; folder = $rid; result = $res; files = [int]$f.ro_changed }
                if (-not $rep.ok) { Write-HcLog ('review report failed: ' + $rep.error) }
                $samples.Clear()
            } else { $pending++ }
        }
        $quiet = $snap.connected -and $tot.up_items -eq 0 -and $tot.up_bytes -eq 0 -and $tot.down_items -eq 0 -and $tot.down_bytes -eq 0
        # remote 'valid' = asus shares the folder and its index has arrived; before that "nothing left" means nothing
        foreach ($f in $snap.folders.Values) { if ($f.state -ne 'idle' -or $f.remote -ne 'valid') { $quiet = $false } }
        if ($quiet -and $pending -eq 0) {
            if ($null -eq $doneSince) { $doneSince = $t }
            if (($t - $doneSince) -ge 4) { $allDone = $true; break }
        } else { $doneSince = $null }
        Start-Sleep -Seconds 2
    }
    if ($snap -and $snap.up) { Show-HcProgress -Totals (Get-HcTotals $snap) -Rate @{ up_eta = $null; down_eta = $null } -Connected $snap.connected -Force $true }
    End-HcProgressLine
    Write-Progress -Id 1 -Activity 'Home Cloud - files left to upload to the server' -Completed
    Write-Progress -Id 2 -Activity 'Home Cloud - files left to download from the server' -Completed
    $left = @($review.Keys | Where-Object { -not $review[$_].result -or $review[$_].result -eq 'pending' })
    foreach ($rid in $left) {
        if (-not $review[$rid].result) {
            [void](Invoke-HcHub -Method 'POST' -Path 'api/pair/review' -BodyObject @{ device_id = $selfId; folder = $rid; result = 'pending'; files = 0 })
        }
    }
    if ($allDone) { Write-HcSay 'Everything is synced.' 'Green' }
    elseif ($left.Count -eq 0) { Write-HcSay 'Still syncing in the background; the round Home Cloud icon shows the progress. You can close this window.' }
    Write-HcSay ''
    Write-HcSay ('Home Cloud is set up on {0}. Its icon is a round coloured dot by the clock: green = all synced, blue = syncing (a blue ring fills as files upload), red = problem, amber = Home Cloud needs you. Dashboard: {1}' -f $name, $hubUrl) 'Green'
    Write-HcSay 'Windows usually hides new icons: click the ^ arrow next to the clock and drag the round Home Cloud icon onto the taskbar so it is always in view.'
    if ($folders.files) {
        Write-HcSay ('Your cloud files: open the Home Cloud app (Desktop or Start menu) or the folder {0}. Files you open come down by themselves; files you add there go up to the server in the background.' -f $folders.files)
    }
    if ($left.Count -gt 0) {
        Write-HcSay ('Not finished: {0} still receive-only (first sync or review not done). Paste the join line again later to finish (create a new one on the dashboard if this one expired).' -f (($left | ForEach-Object { $review[$_].label }) -join ', ')) 'Yellow'
        return 7
    }
    return 0
}

# ------------------------------------------------------------------------------------------------ entry

if (-not $Library) {
    $hcRc = 1
    try {
        $hcRc = [int](@(Invoke-HcJoin -ServerParam $Server -HomeParam $ClientHome -NoAuto ([bool]$NoAutostart) -NoShort ([bool]$NoShortcuts) `
                    -Direct $DirectAddress -GuiParam $GuiAddress -ListenParam $ListenAddress -AppsParam $AppsPath)[-1])
    } catch {
        try { End-HcProgressLine } catch { }
        Write-HcFail ('something went wrong: ' + (Get-HcShortError $_) + '. Paste the line again to repair (it is safe to re-run).')
        Write-HcLog ('ERROR ' + ($_ | Out-String))
        $hcRc = 1
    }
    if ($PSCommandPath) { exit $hcRc }
}
