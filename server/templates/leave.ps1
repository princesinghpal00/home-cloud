<#
    Home Cloud - take this computer out of Home Cloud (spec 6.2 leave.ps1, addendum H8).
    join.ps1 installs this file as %USERPROFILE%\HomeCloudAgent\leave.ps1. Run it in a normal PowerShell window:
        powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\HomeCloudAgent\leave.ps1"

    It stops the Home Cloud agent and Syncthing on this PC, removes Startup\Home Cloud.lnk, tells the server to forget
    this computer (POST /api/devices/<id>/remove) and renames client.json to client.json.left (so the apps on this PC
    stop acting as Home Cloud clients). Every file stays where it is - nothing in your folders is deleted.
    Autostarts of Reverse Trading / Hankotrade that the join parked stay parked; they are listed (never put back here).

    Parameters: -ClientHome <dir> (default: the folder this script is in, else %USERPROFILE%\HomeCloudAgent),
                -KeepServerEntry (do not tell the server), -Library (define functions only; for tests).
    Staging (HUB_STAGING=1): the Startup folder is HOMECLOUD_TEST_STARTUP or the one under the test %APPDATA%,
    and the hub must be on 127.0.0.1 (never a live port).
    Pure ASCII on purpose (PowerShell 5.1 reads BOM-less files in the ANSI code page).
#>
[CmdletBinding()]
param(
    [string]$ClientHome = '',
    [switch]$KeepServerEntry,
    [switch]$Library
)

$script:HlLivePorts = @(8770, 8771, 8784, 9770, 9771, 9784, 8790, 9700)

function Write-HlSay {
    param([string]$Text, [string]$Color = '')
    if ($Color) { Write-Host $Text -ForegroundColor $Color } else { Write-Host $Text }
    if ($script:HlLog) {
        try { [System.IO.File]::AppendAllText($script:HlLog, ('{0} leave: {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Text) + "`r`n", (New-Object System.Text.UTF8Encoding($false))) } catch { }
    }
}

function Get-HlShortError {
    param($ErrorObject)
    $e = $ErrorObject
    if ($e -is [System.Management.Automation.ErrorRecord]) { $e = $e.Exception }
    while ($e -and $e.InnerException -and ($e -is [System.Management.Automation.MethodInvocationException])) { $e = $e.InnerException }
    $t = if ($e) { [string]$e.Message } else { [string]$ErrorObject }
    return (($t -replace '\s+', ' ').Trim())
}

function Invoke-HlHttp {
    <# @{status; text; error}; never throws #>
    param([string]$Method = 'GET', [string]$Url, [hashtable]$Headers = @{}, [string]$Body = $null, [int]$TimeoutMs = 10000)
    $res = @{ status = 0; text = ''; error = '' }
    $resp = $null
    try {
        $req = [System.Net.HttpWebRequest][System.Net.WebRequest]::Create($Url)
        $req.Method = $Method
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.Proxy = $null
        $req.KeepAlive = $false
        $req.AllowAutoRedirect = $false
        foreach ($k in @($Headers.Keys)) { $req.Headers[[string]$k] = [string]$Headers[$k] }
        # (a [string] parameter is never $null: '' means "no body")
        if (-not [string]::IsNullOrEmpty($Body)) {
            $b = [System.Text.Encoding]::UTF8.GetBytes($Body)
            $req.ContentType = 'application/json'
            $req.ContentLength = $b.Length
            $s = $req.GetRequestStream(); try { $s.Write($b, 0, $b.Length) } finally { $s.Close() }
        } elseif ($Method -ne 'GET') { $req.ContentLength = 0 }
        try { $resp = $req.GetResponse() }
        catch {
            $we = $_.Exception
            while ($we -and -not ($we -is [System.Net.WebException])) { $we = $we.InnerException }
            if ($we -and $we.Response) { $resp = $we.Response } else { throw }
        }
        $res.status = [int]$resp.StatusCode
        $sr = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
        try { $res.text = $sr.ReadToEnd() } finally { $sr.Close() }
    } catch { $res.error = Get-HlShortError $_ } finally { if ($resp) { try { $resp.Close() } catch { } } }
    return $res
}

function Resolve-HlHome {
    param([string]$Param, [string]$ScriptDir)
    if ($Param) { return ([System.IO.Path]::GetFullPath($Param)).TrimEnd('\') }
    if ($ScriptDir -and [System.IO.File]::Exists((Join-Path $ScriptDir 'client.json'))) { return $ScriptDir.TrimEnd('\') }
    return (Join-Path $env:USERPROFILE 'HomeCloudAgent')
}

function Get-HlStartup {
    if ($env:HUB_STAGING -eq '1') {
        if ($env:HOMECLOUD_TEST_STARTUP) { return $env:HOMECLOUD_TEST_STARTUP }
        return (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup')
    }
    $s = [Environment]::GetFolderPath('Startup')
    if (-not $s) { $s = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup' }
    return $s
}

function Show-HlParked {
    <# money-8: the trading apps' autostarts that the join parked stay parked when this PC leaves (the agent that
       would put them back once the apps run in client mode is gone). Lists them; changes nothing. Returns the count. #>
    param([string]$UserProfile, [string]$Startup)
    $rec = Join-Path $UserProfile 'homecloud-parked-tasks.txt'
    $tasks = @()
    if ([System.IO.File]::Exists($rec)) { $tasks = @([System.IO.File]::ReadAllLines($rec, [System.Text.Encoding]::Default) | Where-Object { $_ -and $_.Trim() }) }
    $names = @()
    if ($Startup -and [System.IO.Directory]::Exists($Startup)) {
        $names = @(Get-ChildItem -LiteralPath $Startup -File -ErrorAction SilentlyContinue | Where-Object { $_.Name.EndsWith('.homecloud-disabled', [System.StringComparison]::OrdinalIgnoreCase) } | ForEach-Object { $_.Name })
    }
    if ($tasks.Count + $names.Count -eq 0) { return 0 }
    Write-HlSay '- These autostarts of Reverse Trading / Hankotrade stay parked (Home Cloud parked them at the join):' 'Yellow'
    foreach ($t in $tasks) { Write-HlSay ('    scheduled task ' + $t) }
    foreach ($n in $names) { Write-HlSay ('    Startup entry ' + $n) }
    Write-HlSay ('  Put them back by hand (Enable-ScheduledTask; rename the Startup entries without ".homecloud-disabled"; then delete {0}) only if this PC should start those apps by itself again - never while asus trades for the same account.' -f $rec) 'Yellow'
    return ($tasks.Count + $names.Count)
}

function Test-HlStagingHub {
    param([string]$Hub)
    try { $u = [Uri]$Hub } catch { return 'bad hub address' }
    if ($u.Host -ne '127.0.0.1' -and $u.Host -ne 'localhost') { return ('staging: the hub must be 127.0.0.1, not ' + $u.Host) }
    if ($script:HlLivePorts -contains $u.Port) { return ('staging: port {0} is a live port' -f $u.Port) }
    return ''
}

function Get-HlAgentPid {
    param([string]$Dir)
    $sj = Join-Path $Dir 'state.json'
    if (-not [System.IO.File]::Exists($sj)) { return 0 }
    try { $s = ConvertFrom-Json ([System.IO.File]::ReadAllText($sj)) } catch { return 0 }
    $p = 0
    try { $p = [int]$s.pid } catch { $p = 0 }
    if ($p -le 0) { return 0 }
    try {
        $pr = Get-CimInstance Win32_Process -Filter "ProcessId=$p" -ErrorAction Stop
        if ($pr -and ([string]$pr.Name) -ieq 'powershell.exe' -and ([string]$pr.CommandLine).ToLowerInvariant().Contains((Join-Path $Dir 'agent.ps1').ToLowerInvariant())) { return $p }
    } catch { }
    return 0
}

function Stop-HlAgent {
    <# stop file (the agent quits within about a second), then the verified pid from state.json #>
    param([string]$Dir)
    $p = Get-HlAgentPid $Dir
    if ($p -le 0) { return 'not running' }
    $stop = Join-Path $Dir 'agent.stop'
    [System.IO.File]::WriteAllText($stop, 'stop')
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 250
        if (-not (Get-Process -Id $p -ErrorAction SilentlyContinue)) { break }
    }
    $how = 'stopped'
    if (Get-Process -Id $p -ErrorAction SilentlyContinue) {
        try { Stop-Process -Id $p -Force -ErrorAction Stop; $how = 'ended' } catch { $how = 'could not stop it' }
    }
    if ([System.IO.File]::Exists($stop)) { try { [System.IO.File]::Delete($stop) } catch { } }
    return $how
}

function Get-HlOurSyncthing {
    param([string]$Exe)
    $out = @()
    try {
        $want = ([System.IO.Path]::GetFullPath($Exe)).ToLowerInvariant()
        foreach ($p in @(Get-CimInstance Win32_Process -Filter "Name='syncthing.exe'" -ErrorAction Stop)) {
            if ($p.ExecutablePath -and ([System.IO.Path]::GetFullPath([string]$p.ExecutablePath)).ToLowerInvariant() -eq $want) { $out += $p }
        }
    } catch { }
    return $out
}

function Stop-HlSyncthing {
    param([string]$Dir, [string]$Gui, [string]$ApiKey)
    $exe = Join-Path $Dir 'syncthing\syncthing.exe'
    if (@(Get-HlOurSyncthing $exe).Count -eq 0) { return 'not running' }
    if ($Gui -and $ApiKey) {
        [void](Invoke-HlHttp -Method 'POST' -Url ('http://{0}/rest/system/shutdown' -f $Gui) -Headers @{ 'X-API-Key' = $ApiKey } -TimeoutMs 5000)
    }
    for ($i = 0; $i -lt 60; $i++) {
        if (@(Get-HlOurSyncthing $exe).Count -eq 0) { return 'stopped' }
        Start-Sleep -Milliseconds 500
    }
    foreach ($p in @(Get-HlOurSyncthing $exe)) { try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { } }
    return 'ended'
}

function Invoke-HlLeave {
    param([string]$HomeParam, [bool]$KeepEntry, [string]$ScriptDir)
    $ErrorActionPreference = 'Stop'
    Write-Host ''
    Write-Host 'Home Cloud - take this computer out' -ForegroundColor Cyan
    $dir = Resolve-HlHome -Param $HomeParam -ScriptDir $ScriptDir
    $cj = Join-Path $dir 'client.json'
    if (-not [System.IO.File]::Exists($cj)) {
        Write-HlSay ('No Home Cloud client was found in {0} (client.json is missing). Nothing was changed.' -f $dir) 'Yellow'
        return 1
    }
    $script:HlLog = Join-Path $dir 'join.log'
    $c = ConvertFrom-Json ([System.IO.File]::ReadAllText($cj))
    $hub = [string]$c.hub
    if ($hub -and -not $hub.EndsWith('/')) { $hub += '/' }
    $gui = [string]$c.gui
    $dev = [string]$c.device_id
    $name = [string]$c.name
    if ($env:HUB_STAGING -eq '1' -and $hub) {
        $bad = Test-HlStagingHub $hub
        if ($bad) { Write-HlSay ($bad + '. Nothing was changed.') 'Red'; return 2 }
    }
    if ($gui -and $gui -notmatch '^(127\.0\.0\.1|localhost):\d+$') { $gui = '' }
    $key = ''
    $kp = Join-Path $dir 'secrets\apikey.txt'
    if ([System.IO.File]::Exists($kp)) { $key = ([System.IO.File]::ReadAllText($kp)).Trim() }

    $a = Stop-HlAgent $dir
    Write-HlSay ('- Home Cloud agent: ' + $a)
    $s = Stop-HlSyncthing -Dir $dir -Gui $gui -ApiKey $key
    Write-HlSay ('- Syncthing: ' + $s)
    $startup = Get-HlStartup
    $lnk = Join-Path $startup 'Home Cloud.lnk'
    if ([System.IO.File]::Exists($lnk)) { [System.IO.File]::Delete($lnk); Write-HlSay '- Removed Startup\Home Cloud.lnk' }
    else { Write-HlSay '- No Startup shortcut to remove' }
    [void](Show-HlParked -UserProfile $env:USERPROFILE -Startup $startup)

    $serverOk = $true
    if (-not $KeepEntry -and $hub -and $dev) {
        $r = Invoke-HlHttp -Method 'POST' -Url ($hub + 'api/devices/' + [Uri]::EscapeDataString($dev) + '/remove') -Headers @{ 'X-HUB' = '1' } -Body '{}' -TimeoutMs 20000
        if ($r.status -eq 200) { Write-HlSay ('- The server forgot this computer ({0}).' -f $name) }
        elseif ($r.status -eq 404) { Write-HlSay '- The server did not know this computer any more.' }
        else {
            $serverOk = $false
            Write-HlSay ('- Could not reach the server to remove this computer ({0}). Remove "{1}" on the dashboard (Computers > Remove).' -f $(if ($r.error) { $r.error } else { 'HTTP ' + $r.status }), $name) 'Yellow'
        }
    }
    $left = $cj + '.left'
    if ([System.IO.File]::Exists($left)) { [System.IO.File]::Delete($left) }
    [System.IO.File]::Move($cj, $left)
    Write-HlSay '- client.json renamed to client.json.left (the apps on this PC no longer act as Home Cloud clients).'
    Write-HlSay ''
    Write-HlSay ('This computer has left Home Cloud. Your files stay where they are. To join again, create a new line on the dashboard. The folder {0} can be deleted by hand.' -f $dir) 'Green'
    if (-not $serverOk) { return 3 }
    return 0
}

if (-not $Library) {
    $hlRc = 1
    $hlDir = ''
    if ($PSCommandPath) { $hlDir = Split-Path -Parent $PSCommandPath }
    try { $hlRc = [int](@(Invoke-HlLeave -HomeParam $ClientHome -KeepEntry ([bool]$KeepServerEntry) -ScriptDir $hlDir)[-1]) }
    catch { Write-Host ('Home Cloud: something went wrong: ' + (Get-HlShortError $_)) -ForegroundColor Red; $hlRc = 1 }
    if ($PSCommandPath) { exit $hlRc }
}
