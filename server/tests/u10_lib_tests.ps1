<#
    U10 library tests: dot-sources agent.ps1 with -Library (defines functions, runs nothing) and checks the pure
    functions. Prints one JSON line per check: {"name","ok","detail"}. Driven by u10_test_library.py.
    Run only with HUB_STAGING=1 and a temp USERPROFILE/LOCALAPPDATA/APPDATA/TEMP (the Python driver does that).
#>
param([string]$AgentPath, [string]$WorkDir)
$ErrorActionPreference = 'Stop'
if ($env:HUB_STAGING -ne '1') { throw 'run with HUB_STAGING=1' }
$U10Home = Join-Path $WorkDir 'HomeCloudAgent'
New-Item -ItemType Directory -Force $U10Home | Out-Null
. $AgentPath -Library -ClientHome $U10Home

function Write-U10Result {
    param([string]$Name, [bool]$Ok, [string]$Detail = '')
    $o = [ordered]@{ name = $Name; ok = $Ok; detail = $Detail }
    [Console]::Out.WriteLine((ConvertTo-Json -InputObject $o -Compress))
}

function Invoke-U10Check {
    param([string]$Name, [scriptblock]$Body)
    try {
        & $Body | Out-Null
        Write-U10Result $Name $true
    } catch {
        Write-U10Result $Name $false ($_.Exception.Message + ' @ ' + $_.InvocationInfo.PositionMessage)
    }
}

function Assert-U10 {
    param($Condition, [string]$Message)
    if (-not $Condition) { throw ('assert failed: ' + $Message) }
}

function Assert-U10Eq {
    param($Actual, $Expected, [string]$Message)
    if (-not ([object]::Equals($Actual, $Expected) -or ("$Actual" -ceq "$Expected" -and $null -ne $Actual -and $null -ne $Expected))) {
        throw ('{0}: expected <{1}> got <{2}>' -f $Message, $Expected, $Actual)
    }
}

function New-U10Folder {
    param([hashtable]$Over = @{})
    $f = @{ id = 'files'; label = 'Files'; state = 'idle'; paused = $false; need_files = [int64]0; need_bytes = [int64]0
        need_items = [int64]0; server_completion = 100.0; server_need_bytes = [int64]0; server_need_items = [int64]0
        remote_state = 'valid'; pull_errors = [int64]0; error = ''; folder_errors = @()
        status_known = $true; global_bytes = [int64]0; global_items = [int64]0; need_deletes = [int64]0
        completion_known = $true; server_global_bytes = [int64]0; server_global_items = [int64]0; server_need_deletes = [int64]0 }
    foreach ($k in $Over.Keys) { $f[$k] = $Over[$k] }
    return $f
}

function New-U10Snap {
    param([hashtable]$Over = @{}, $Folders = $null)
    $s = @{ running = $true; health_error = ''; rest_error = ''; version = 'v2.1.7'; uptime_s = [int64]10; my_id = 'ME'
        server_known = $true; server_connected = $true; server_paused = $false; server_address = 'x'; server_dial_error = ''
        folders = @(New-U10Folder); system_errors = @(); devices = @() }
    if ($null -ne $Folders) { $s.folders = $Folders }
    foreach ($k in $Over.Keys) { $s[$k] = $Over[$k] }
    return $s
}

$U10Cfg = @{ name = 'home-pc'; computer = 'HOME-PC'; server = 'asus'; server_fqdn = 'asus.taila43958.ts.net'
    hub = 'http://127.0.0.1:18961/'; gui = '127.0.0.1:18960'; gui_base = 'http://127.0.0.1:18960'; device_id = 'DEV-ID'
    server_device_id = 'SRV-ID'; files_root = $WorkDir; apps_root = ''; folder_ids = @('files'); folder_paths = @{ files = $WorkDir }
    extra = [ordered]@{} }

function Get-U10State {
    param($Snap, $Mem = $null, [int64]$Now = 1000000, $Keeper = $null)
    if ($null -eq $Mem) { $Mem = New-HcMemory }
    if ($null -eq $Keeper) { $Keeper = New-HcKeeper }
    return (Get-HcComputedState -Snap $Snap -Mem $Mem -Now $Now -Keeper $Keeper -Cfg $U10Cfg)
}

# ------------------------------------------------------------------------------------------ paths and names
Invoke-U10Check 'paths: default ClientHome is %USERPROFILE%\HomeCloudAgent (USERPROFILE is a temp folder here)' {
    # Integration: the suite also runs from hub-integrated, so check for a temp folder inside ServerBuild rather than
    # the U10 unit folder name.
    Assert-U10 ($env:USERPROFILE -like 'C:\Users\princ\ServerBuild\*\_tmp\*') ('USERPROFILE not isolated: ' + $env:USERPROFILE)
    Initialize-HcPaths -Dir ''
    Assert-U10Eq $script:HcPaths.Home (Join-Path $env:USERPROFILE 'HomeCloudAgent') 'default home'
    Assert-U10Eq $script:HcPaths.ApiKey (Join-Path $env:USERPROFILE 'HomeCloudAgent\secrets\apikey.txt') 'apikey path'
    Assert-U10Eq $script:HcPaths.StExe (Join-Path $env:USERPROFILE 'HomeCloudAgent\syncthing\syncthing.exe') 'exe path'
    Initialize-HcPaths -Dir $U10Home
    Assert-U10Eq $script:HcPaths.Home $U10Home 'explicit home'
}

Invoke-U10Check 'mutex: Local\HomeCloudAgent (staging uses a separate name)' {
    Assert-U10Eq (Get-HcMutexName) 'Local\HomeCloudAgent-Staging' 'staging name'
    $env:HUB_STAGING = '0'
    try { Assert-U10Eq (Get-HcMutexName) 'Local\HomeCloudAgent' 'live name' } finally { $env:HUB_STAGING = '1' }
}

# ------------------------------------------------------------------------------------------ formatting
Invoke-U10Check 'Format-HcBytes' {
    $cases = @(@(0, '0 B'), @(1023, '1023 B'), @(1024, '1 KB'), @(1536, '1.5 KB'), @((38 * 1MB), '38 MB'),
        @((120 * 1MB), '120 MB'), @((1.5 * 1GB), '1.5 GB'), @((10.4 * 1GB), '10 GB'), @((9.96 * 1MB), '10 MB'))
    foreach ($c in $cases) { Assert-U10Eq (Format-HcBytes $c[0]) $c[1] ('bytes ' + $c[0]) }
}

Invoke-U10Check 'tooltip is at most 63 characters' {
    Assert-U10Eq (Get-HcTooltip 'All synced') 'Home Cloud: All synced' 'short'
    $long = Get-HcTooltip "Can't reach the server (asus). Your changes are kept and will sync when it is back."
    Assert-U10 ($long.Length -le 63) ('length ' + $long.Length)
    Assert-U10 ($long.EndsWith('...')) $long
    Assert-U10 ((Get-HcTooltip ("a`r`nb")) -eq 'Home Cloud: a b') 'newlines'
}

Invoke-U10Check 'Test-HcVersionNewer' {
    Assert-U10 (Test-HcVersionNewer '1.0.1' '1.0.0') '1.0.1>1.0.0'
    Assert-U10 (Test-HcVersionNewer '1.10.0' '1.9.0') '1.10>1.9'
    Assert-U10 (-not (Test-HcVersionNewer '1.0.0' '1.0.0')) 'equal'
    Assert-U10 (-not (Test-HcVersionNewer '0.9' '1.0.0')) 'older'
    Assert-U10 (-not (Test-HcVersionNewer 'abc' '1.0.0')) 'garbage'
    Assert-U10 (-not (Test-HcVersionNewer '' '1.0.0')) 'empty'
}

Invoke-U10Check 'Limit-HcUtf8Text caps at 256 KB without breaking UTF-8' {
    $big = 'x' * 300000
    $r = Limit-HcUtf8Text $big 262144
    $n = [System.Text.Encoding]::UTF8.GetByteCount($r)
    Assert-U10 ($n -le 262144) ("bytes $n")
    Assert-U10 ($r.EndsWith('[output truncated to 256 KB]')) 'marker'
    $multi = ([string][char]0x00E9) * 200000
    $r2 = Limit-HcUtf8Text $multi 262144
    Assert-U10 ([System.Text.Encoding]::UTF8.GetByteCount($r2) -le 262144) 'multi bytes'
    Assert-U10 (-not $r2.Contains([char]0xFFFD)) 'no broken char'
    Assert-U10Eq (Limit-HcUtf8Text 'short' 262144) 'short' 'unchanged'
}

# ------------------------------------------------------------------------------------------ JSON helpers
Invoke-U10Check 'ConvertFrom-HcJsonText keeps arrays (PowerShell 5.1 unrolling)' {
    $a = ConvertFrom-HcJsonText '[]'
    Assert-U10 ($a -is [array]) 'empty array is an array'
    Assert-U10Eq $a.Count 0 'empty count'
    $b = ConvertFrom-HcJsonText '[{"id":"files","devices":[{"deviceID":"X"}]}]'
    Assert-U10 ($b -is [array]) 'one-element array is an array'
    Assert-U10Eq $b.Count 1 'one count'
    Assert-U10Eq $b[0]['id'] 'files' 'id'
    Assert-U10 ($b[0]['devices'] -is [array]) 'nested array'
    $c = ConvertFrom-HcJsonText ([string][char]0xFEFF + '{"a":[1],"b":null,"c":{"d":true}}')
    Assert-U10 ($c -is [System.Collections.IDictionary]) 'dict'
    Assert-U10 ($c['a'] -is [array]) 'a array'
    Assert-U10 ($null -eq $c['b']) 'b null'
    Assert-U10 ($c['c']['d'] -eq $true) 'c.d'
}

# ------------------------------------------------------------------------------------------ log filter + log
Invoke-U10Check 'log filter drops apikey/api-key/password/token/secret lines and the key itself' {
    $script:HcApiKey = 'KEYVALUE12345'
    $in = @('ok line 1', 'GUI apikey=abc', 'header API-KEY: x', 'Password: y', 'bearer token', 'my SECRET',
        'raw KEYVALUE12345 here', 'ok line 2', 'apiKey camel', 'Tokens are fun')
    $out = Select-HcSafeLines -Lines $in
    Assert-U10Eq ($out -join '|') 'ok line 1|ok line 2' 'filtered'
    Assert-U10 (Test-HcSecretLine 'X-API-Key: z') 'x-api-key'
    Assert-U10 (-not (Test-HcSecretLine 'nothing to see')) 'plain'
    $script:HcApiKey = ''
}

Invoke-U10Check 'Write-HcLog never writes secret lines; UTF-8 without BOM, CRLF' {
    $log = $script:HcPaths.Log
    if (Test-Path -LiteralPath $log) { Remove-Item -LiteralPath $log -Force }
    $script:HcApiKey = 'KEYVALUE12345'
    Write-HcLog 'hello normal line'
    Write-HcLog 'the apikey is abc'
    Write-HcLog 'got token xyz'
    Write-HcLog 'Password changed'
    Write-HcLog 'value KEYVALUE12345'
    Write-HcLog "multi`r`nline"
    $script:HcApiKey = ''
    $bytes = [System.IO.File]::ReadAllBytes($log)
    Assert-U10 (-not ($bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB)) 'BOM'
    $text = [System.Text.Encoding]::UTF8.GetString($bytes)
    Assert-U10 ($text.Contains('hello normal line')) 'normal kept'
    Assert-U10 ($text.Contains('multi line')) 'newlines flattened'
    Assert-U10 (-not ($text -match '(?i)apikey|token|password|KEYVALUE')) ('secret leaked: ' + $text)
    $lines = $text -split "`r`n"
    Assert-U10Eq $lines.Count 3 'two lines + trailing empty'
    Assert-U10 ($lines[0] -match '^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[INFO\] hello normal line$') $lines[0]
}

Invoke-U10Check 'agent.log rotates at 1 MB and keeps one old file' {
    $log = $script:HcPaths.Log
    [System.IO.File]::WriteAllText($log, ('a' * 1100000))
    Write-HcLog 'after rotate 1'
    Assert-U10 ([System.IO.File]::Exists($script:HcPaths.Log1)) 'agent.log.1'
    Assert-U10 ((New-Object System.IO.FileInfo($script:HcPaths.Log1)).Length -ge 1048576) 'old size'
    Assert-U10 ((New-Object System.IO.FileInfo($log)).Length -lt 1000) 'new small'
    [System.IO.File]::WriteAllText($log, ('b' * 1100000))
    Write-HcLog 'after rotate 2'
    $old = [System.IO.File]::ReadAllText($script:HcPaths.Log1)
    Assert-U10 ($old.StartsWith('bbbb')) 'second rotation replaced .1'
    Assert-U10 (-not (Test-Path -LiteralPath ($log + '.2'))) 'only one old file'
    Assert-U10 ([System.IO.File]::ReadAllText($log).Contains('after rotate 2')) 'new line'
}

Invoke-U10Check 'Get-HcTailLines reads the end of a file another process has open' {
    $p = Join-Path $WorkDir 'tail.log'
    [System.IO.File]::WriteAllText($p, "l1`nl2`r`nl3`nl4`nl5`n")
    $fs = New-Object System.IO.FileStream($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::ReadWrite)
    try { $t = Get-HcTailLines -Path $p -Count 3 } finally { $fs.Dispose() }
    Assert-U10Eq ($t -join ',') 'l3,l4,l5' 'tail'
    $none = Get-HcTailLines -Path (Join-Path $WorkDir 'missing.log') -Count 3
    Assert-U10 ($none -is [array]) 'missing file gives an array'
    Assert-U10Eq $none.Count 0 'missing file'
    $t2 = Get-HcTailLines -Path $p -Count 10 -MaxBytes 7
    Assert-U10Eq ($t2 -join ',') 'l4,l5' 'partial first line dropped'
}

# ------------------------------------------------------------------------------------------ state machine
Invoke-U10Check 'state: idle / syncing / sending / scanning texts' {
    $s = Get-U10State (New-U10Snap)
    Assert-U10Eq "$($s.state)|$($s.detail)" 'idle|All synced' 'idle'
    $s = Get-U10State (New-U10Snap -Folders @(New-U10Folder @{ state = 'syncing'; need_files = [int64]1; need_bytes = [int64](5 * 1MB) }))
    Assert-U10Eq $s.detail 'Syncing - 1 file, 5 MB left' 'one file'
    $s = Get-U10State (New-U10Snap -Folders @(New-U10Folder @{ need_items = [int64]4 }))
    Assert-U10Eq $s.detail 'Syncing - 4 items left' 'items only'
    $s = Get-U10State (New-U10Snap -Folders @(New-U10Folder @{ server_completion = 99.5 }))
    Assert-U10Eq "$($s.state)|$($s.detail)" 'syncing|Sending to server' 'sending no bytes'
    $s = Get-U10State (New-U10Snap -Folders @(New-U10Folder @{ state = 'sync-preparing' }))
    Assert-U10Eq "$($s.state)|$($s.detail)" 'syncing|Checking for changes' 'busy'
    $s = Get-U10State (New-U10Snap -Folders @(New-U10Folder @{ server_completion = 0.0; remote_state = 'notSharing' }))
    Assert-U10Eq $s.state 'idle' 'notSharing is not syncing'
    Assert-U10 (@($s.errors) -contains 'Files: the server does not share this folder yet') 'notSharing listed'
    $s = Get-U10State (New-U10Snap -Over @{ server_connected = $false } -Folders @(New-U10Folder @{ server_completion = 50.0 }))
    Assert-U10Eq "$($s.state)|$($s.detail)" 'syncing|Connecting to the server (asus)' 'completion ignored while disconnected'
}

Invoke-U10Check 'state: priorities' {
    $m = New-HcMemory; $m.open_questions = [int64]1
    Assert-U10Eq (Get-U10State (New-U10Snap) $m).state 'needs_you' 'needs_you over idle'
    Assert-U10Eq (Get-U10State (New-U10Snap -Folders @(New-U10Folder @{ pull_errors = [int64]2 })) $m).state 'needs_you' 'needs_you over pull errors'
    Assert-U10Eq (Get-U10State (New-U10Snap -Over @{ server_paused = $true; server_connected = $false }) $m).state 'needs_you' 'needs_you over paused'
    $k = New-HcKeeper -Disabled
    $s = Get-U10State (New-U10Snap -Over @{ running = $false }) $m 1000000 $k
    Assert-U10Eq "$($s.state)|$($s.detail)" 'error|Syncthing is not running on this PC' 'Syncthing down beats needs_you'
    $s = Get-U10State (New-U10Snap -Over @{ running = $false }) $m 1000000 (New-HcKeeper)
    Assert-U10Eq "$($s.state)|$($s.detail)" 'starting|Starting sync...' 'keeper still trying'
    $s = Get-U10State (New-U10Snap -Over @{ rest_error = 'bad key' }) $m
    Assert-U10Eq "$($s.state)|$($s.detail)" 'error|bad key' 'rest error beats needs_you'
    $mj = New-HcMemory; $mj.not_joined = $true; $mj.open_questions = [int64]2
    $s = Get-U10State (New-U10Snap) $mj
    Assert-U10Eq $s.detail 'This computer is not joined to Home Cloud (run the join line again)' 'not joined'
    Assert-U10Eq (Get-U10State (New-U10Snap -Over @{ server_paused = $true; server_connected = $false } -Folders @(New-U10Folder @{ pull_errors = [int64]1 }))).state 'paused' 'paused over pull errors'
    $md = New-HcMemory; $md.server_disc_since = [int64](1000000 - 200); $md.server_disc_seen = [int64](1000000 - 3)
    $s = Get-U10State (New-U10Snap -Over @{ server_connected = $false } -Folders @(New-U10Folder @{ pull_errors = [int64]1 })) $md
    Assert-U10Eq $s.detail "Can't reach the server (asus). Your changes are kept and will sync when it is back." 'server down first'
    $md.server_disc_since = [int64](1000000 - 120)
    Assert-U10Eq (Get-U10State (New-U10Snap -Over @{ server_connected = $false }) $md).state 'syncing' 'exactly 120 s is not yet an error'
    $mh = New-HcMemory; $mh.hub_fail_since = [int64](1000000 - 200)
    Assert-U10Eq (Get-U10State (New-U10Snap) $mh).detail "Can't reach Home Cloud on asus. Files still sync." 'hub down'
    Assert-U10Eq (Get-U10State (New-U10Snap -Over @{ server_connected = $false }) $mh).state 'syncing' 'hub down while server disconnected (short) is not the hub error'
    $s = Get-U10State (New-U10Snap -Over @{ server_known = $false })
    Assert-U10Eq $s.state 'error' 'server device missing'
    $s = Get-U10State (New-U10Snap -Over @{ system_errors = @(@{ when = [int64](1000000 - 30); message = 'boom' }) })
    Assert-U10Eq $s.detail 'Sync program error: boom' 'recent system error'
    $s = Get-U10State (New-U10Snap -Over @{ system_errors = @(@{ when = [int64](1000000 - 3600); message = 'old' }) })
    Assert-U10Eq $s.state 'idle' 'old system error'
}

Invoke-U10Check 'since: continuity rule' {
    $m = New-HcMemory
    Update-HcStateSince -Mem $m -State 'idle' -Detail 'All synced' -Now 1000
    Assert-U10Eq $m.since 1000 'first'
    Update-HcStateSince -Mem $m -State 'idle' -Detail 'All synced' -Now 1050
    Assert-U10Eq $m.since 1000 'kept'
    Update-HcStateSince -Mem $m -State 'idle' -Detail 'All synced' -Now 1200
    Assert-U10Eq $m.since 1200 'gap resets'
    Update-HcStateSince -Mem $m -State 'syncing' -Detail 'x' -Now 1203
    Assert-U10Eq $m.since 1203 'change resets'
    $snap = New-U10Snap -Over @{ server_connected = $false }
    $m2 = New-HcMemory
    Update-HcServerObservation -Mem $m2 -Snap $snap -Now 5000
    Update-HcServerObservation -Mem $m2 -Snap $snap -Now 5050
    Assert-U10Eq $m2.server_disc_since 5000 'disc kept'
    Update-HcServerObservation -Mem $m2 -Snap (New-U10Snap) -Now 5053
    Assert-U10Eq $m2.server_disc_since 0 'connected clears'
    Update-HcServerObservation -Mem $m2 -Snap (New-U10Snap -Over @{ running = $false }) -Now 5060
    Assert-U10Eq $m2.server_disc_since 0 'Syncthing down: no observation'
    $m3 = New-HcMemory
    Update-HcHubObservation -Mem $m3 -Reply @{ kind = 'fail'; error = 'x' } -Now 100
    Update-HcHubObservation -Mem $m3 -Reply @{ kind = 'fail'; error = 'y' } -Now 115
    Assert-U10Eq "$($m3.hub_fail_since)|$($m3.hub_last_error)" '100|y' 'hub fail kept'
    Update-HcHubObservation -Mem $m3 -Reply @{ kind = 'ok'; open_questions = [int64]4 } -Now 130
    Assert-U10Eq "$($m3.hub_fail_since)|$($m3.open_questions)|$($m3.not_joined)" '0|4|False' 'hub ok'
    Update-HcHubObservation -Mem $m3 -Reply @{ kind = 'not_joined' } -Now 145
    Assert-U10Eq "$($m3.not_joined)|$($m3.open_questions)" 'True|0' 'not joined'
}

Invoke-U10Check 'Read-HcHubReply classifies replies' {
    $r = Read-HcHubReply @{ status = 200; body = '{"ok":true,"open_questions":1,"notify":[{"id":"m-1"}],"actions":[],"agent":{"version":"1.0.1","sha256":"x"}}'; error = '' }
    Assert-U10Eq "$($r.kind)|$($r.open_questions)|$(@($r.notify).Count)|$($r.agent['version'])" 'ok|1|1|1.0.1' 'ok'
    Assert-U10Eq (Read-HcHubReply @{ status = 403; body = '{"ok":false,"error":"unknown device"}'; error = '' }).kind 'not_joined' '403 unknown'
    Assert-U10Eq (Read-HcHubReply @{ status = 403; body = '{"ok":false,"error":"bad host"}'; error = '' }).kind 'fail' '403 other'
    Assert-U10Eq (Read-HcHubReply @{ status = 0; body = ''; error = 'refused' }).error 'refused' 'no connection'
    Assert-U10Eq (Read-HcHubReply @{ status = 200; body = '<html>'; error = '' }).kind 'fail' 'garbage'
    Assert-U10Eq (Read-HcHubReply @{ status = 200; body = '{"ok":false}'; error = '' }).kind 'fail' 'ok false'
    Assert-U10Eq (Read-HcHubReply @{ status = 500; body = 'x'; error = '' }).kind 'fail' '500'
}

Invoke-U10Check 'New-HcReport has exactly the H3 keys in order (+ the H11 blocks at the end)' {
    $c = Get-U10State (New-U10Snap)
    $r = New-HcReport -Cfg $U10Cfg -Snap (New-U10Snap) -Computed $c -Now 1765030500 -Since 1765030400 -DiskFree ([ordered]@{ 'C:' = 120.5 })
    $j = ConvertTo-HcJson $r
    $expected = '{"device_id":"DEV-ID","name":"home-pc","computer":"HOME-PC","agent_version":"2.0.13","at":1765030500,' +
        '"state":"idle","detail":"All synced","since":1765030400,"syncthing":{"running":true,"version":"v2.1.7","uptime_s":10,' +
        '"server_connected":true},"folders":[{"id":"files","state":"idle","need_files":0,"need_bytes":0,"server_completion":100,' +
        '"pull_errors":0,"error":"","upload":{"need_items":0,"need_bytes":0,"need_deletes":0,"pct":100},' +
        '"download":{"need_items":0,"need_bytes":0,"pct":100},"sequence":null}],"errors":[],"disk_free_gb":{"C:":120.5},' +
        '"progress":{"upload_items":0,"upload_bytes":0,"upload_pct":100,"upload_rate_bps":0,"upload_eta_s":null,' +
        '"download_items":0,"download_bytes":0,"download_pct":100,"download_rate_bps":0,"download_eta_s":null}}'
    Assert-U10Eq $j $expected 'json'
    $one = New-HcReport -Cfg $U10Cfg -Snap (New-U10Snap -Over @{ running = $false }) -Computed @{ state = 'error'; detail = 'x'; errors = (New-Object System.Collections.Generic.List[string]) } -Now 1 -Since 1 -DiskFree $null
    Assert-U10 ((ConvertTo-HcJson $one).Contains('"folders":[{"id":"files"')) 'single folder stays an array'
    Assert-U10 ((ConvertTo-HcJson $one).Contains('"errors":[]')) 'errors array'
    Assert-U10 ((ConvertTo-HcJson $one).Contains('"disk_free_gb":{}')) 'disk object'
}

Invoke-U10Check 'Select-HcNewNotifications: validation, defaults, 200 cap' {
    $m = New-HcMemory
    for ($i = 0; $i -lt 199; $i++) { $m.shown_notify.Add("old-$i") }
    $n = Select-HcNewNotifications -Mem $m -DefaultUrl 'http://hub/#chat' -Notify @(
        @{ id = 'a'; title = ''; text = ''; url = 'file:///C:/x' },
        @{ id = 'b'; title = ('T' * 100); text = ('x' * 400); url = 'https://asus.taila43958.ts.net/#chat' },
        @{ id = ''; title = 'no id' }, 'not-a-dict', @{ id = 'old-5'; title = 'seen' })
    Assert-U10Eq $n.Count 2 'two new'
    Assert-U10Eq "$($n[0].title)|$($n[0].text)|$($n[0].url)" 'Home Cloud|Home Cloud|http://hub/#chat' 'defaults'
    Assert-U10 ($n[1].title.Length -le 63 -and $n[1].text.Length -le 255) 'balloon limits'
    Assert-U10Eq $n[1].url 'https://asus.taila43958.ts.net/#chat' 'https kept'
    Assert-U10Eq $m.shown_notify.Count 200 'cap'
    Assert-U10Eq $m.shown_notify[199] 'b' 'newest last'
    Assert-U10Eq $m.shown_notify[0] 'old-1' 'oldest dropped'
}

Invoke-U10Check 'Invoke-HcAction refuses everything outside the whitelist' {
    foreach ($a in @(@{ action = 'rm' }, @{ action = 'PING' }, @{ action = '' }, @{ action = 'Diag' }, @{ action = 'ping ' },
            @{ action = 'diag; Get-ChildItem C:\' }, @{ action = $null }, 'ping', $null)) {
        $r = Invoke-HcAction -Action $a
        Assert-U10Eq "$($r.ok)|$($r.output)" 'False|action not allowed' ('refused ' + ($a | Out-String).Trim())
    }
    Assert-U10Eq ($script:HcAllowedActions -join ',') 'ping,diag,rescan,restart-sync,pause-all,resume-all,start-sync,send-rt-book,keep,review,fs-list,fs-read,fs-write,fs-delete,run' 'whitelist'
}

# ------------------------------------------------------------------------------------------ keeper
$global:U10Health = $false
$global:U10Proc = 0
$global:U10Clock = 0.0
$global:U10Starts = New-Object System.Collections.Generic.List[double]
function Test-HcSyncthingHealth { param($Cfg) return $global:U10Health }
function Find-HcSyncthingProcess { param($Cfg) return $global:U10Proc }
function Start-HcSyncthingProcess { param($Cfg, $Keeper) $global:U10Starts.Add($global:U10Clock); return $true }

Invoke-U10Check 'keeper: backoff 10 s, 30 s, 60 s, then every 5 min; error after 3 failed starts' {
    $k = New-HcKeeper
    $global:U10Health = $false; $global:U10Proc = 0; $global:U10Starts.Clear()
    $fails = New-Object System.Collections.Generic.List[string]
    foreach ($t in @(0, 5, 9.9, 10, 20, 39, 40, 60, 99, 100, 200, 399, 400, 699, 700)) {
        $global:U10Clock = [double]$t
        Invoke-HcKeeperStep -Keeper $k -Cfg $U10Cfg -Clock $t
        $fails.Add(('{0}:{1}' -f $t, $k.failures))
    }
    Assert-U10Eq ($global:U10Starts -join ',') '0,10,40,100,400,700' 'start times'
    Assert-U10Eq ($fails -join ' ') '0:0 5:0 9.9:0 10:1 20:1 39:1 40:2 60:2 99:2 100:3 200:3 399:3 400:4 699:4 700:5' 'failures'
    $k2 = New-HcKeeper; $k2.failures = 2
    Assert-U10Eq (Get-U10State (New-U10Snap -Over @{ running = $false }) $null 1 $k2).state 'starting' 'two failures'
    $k2.failures = 3
    $s = Get-U10State (New-U10Snap -Over @{ running = $false }) $null 1 $k2
    Assert-U10Eq "$($s.state)|$($s.detail)" "error|Sync (Syncthing) won't start - still trying" 'three failures'
    $global:U10Health = $true
    Invoke-HcKeeperStep -Keeper $k -Cfg $U10Cfg -Clock 701
    Assert-U10Eq "$($k.failures)|$($k.attempts)|$($k.next_start_at)" '0|0|0' 'reset when healthy'
}

Invoke-U10Check 'keeper: never starts a second Syncthing when one is running but not answering' {
    $k = New-HcKeeper
    $global:U10Health = $false; $global:U10Proc = 4242; $global:U10Starts.Clear()
    foreach ($t in @(0, 10, 40, 100)) { $global:U10Clock = [double]$t; Invoke-HcKeeperStep -Keeper $k -Cfg $U10Cfg -Clock $t }
    Assert-U10Eq $global:U10Starts.Count 0 'no start'
    Assert-U10Eq $k.failures 3 'failures counted'
    $s = Get-U10State (New-U10Snap -Over @{ running = $false }) $null 1 $k
    Assert-U10Eq $s.detail 'Syncthing is running but not answering' 'hung text'
}

Invoke-U10Check 'keeper: disabled (-NoSyncthingStart) never starts' {
    $k = New-HcKeeper -Disabled
    $global:U10Health = $false; $global:U10Proc = 0; $global:U10Starts.Clear()
    foreach ($t in @(0, 10, 40, 100, 400)) { $global:U10Clock = [double]$t; Invoke-HcKeeperStep -Keeper $k -Cfg $U10Cfg -Clock $t }
    Assert-U10Eq $global:U10Starts.Count 0 'no start'
}

# ------------------------------------------------------------------------------------------ self-update checks
Invoke-U10Check 'Test-HcAgentScript: sha256 + parse + version' {
    $bytes = [System.IO.File]::ReadAllBytes($AgentPath)
    $sha = Get-HcSha256Hex $bytes
    $ok = Test-HcAgentScript -Bytes $bytes -ExpectedSha256 $sha.ToLowerInvariant() -ExpectedVersion '2.0.13'
    Assert-U10 $ok.ok ('good file refused: ' + $ok.reason)
    Assert-U10Eq $ok.version '2.0.13' 'version'
    $bad = Test-HcAgentScript -Bytes $bytes -ExpectedSha256 ('0' * 64) -ExpectedVersion '1.0.0'
    Assert-U10 ((-not $bad.ok) -and $bad.reason.StartsWith('sha256 mismatch')) $bad.reason
    $noSha = Test-HcAgentScript -Bytes $bytes -ExpectedSha256 'abc' -ExpectedVersion '1.0.0'
    Assert-U10Eq $noSha.reason 'no valid sha256 offered' 'no sha'
    $broken = [System.Text.Encoding]::ASCII.GetBytes(([System.Text.Encoding]::ASCII.GetString($bytes) + "`r`nfunction X { if (`$true) {`r`n"))
    $r = Test-HcAgentScript -Bytes $broken -ExpectedSha256 (Get-HcSha256Hex $broken) -ExpectedVersion '1.0.0'
    Assert-U10 ((-not $r.ok) -and $r.reason.StartsWith('does not parse')) $r.reason
    $tiny = [System.Text.Encoding]::ASCII.GetBytes("`$script:AgentVersion = '1.0.1'")
    Assert-U10Eq (Test-HcAgentScript -Bytes $tiny -ExpectedSha256 (Get-HcSha256Hex $tiny) -ExpectedVersion '1.0.1').reason 'file is empty or too small' 'tiny'
    $text = [System.Text.Encoding]::ASCII.GetString($bytes) + "`r`n# check mark " + [string][char]0x2713 + "`r`n"
    $utf = (New-Object System.Text.UTF8Encoding($false)).GetBytes($text)
    $r = Test-HcAgentScript -Bytes $utf -ExpectedSha256 (Get-HcSha256Hex $utf) -ExpectedVersion '1.0.0'
    Assert-U10 ((-not $r.ok) -and $r.reason.StartsWith('non-ASCII')) $r.reason
    $bom = [byte[]](@(0xEF, 0xBB, 0xBF) + $utf)
    $r = Test-HcAgentScript -Bytes $bom -ExpectedSha256 (Get-HcSha256Hex $bom) -ExpectedVersion '2.0.13'
    Assert-U10 $r.ok ('UTF-8 with BOM should pass: ' + $r.reason)
}

Invoke-U10Check 'version line is readable by the hub regex' {
    $text = [System.IO.File]::ReadAllText($AgentPath)
    Assert-U10Eq (Get-HcScriptVersion $text) '2.0.13' 'agent version'
    $m = [regex]::Matches($text, "(?m)^\`$script:AgentVersion\s*=\s*'([0-9.]+)'")
    Assert-U10Eq $m.Count 1 'exactly one version line'
}

# ------------------------------------------------------------------------------------------ folders
Invoke-U10Check 'Resolve-HcFolderIds: client.json ids, extra by id or path, fallback to shared folders' {
    $st = [ordered]@{}
    $st['files'] = @{ label = 'Files'; path = 'C:\x\files'; paused = $false; devices = @('ME', 'SRV-ID') }
    $st['app-tools'] = @{ label = 'Tools'; path = 'C:\x\Tools'; paused = $false; devices = @('ME', 'SRV-ID') }
    $st['other'] = @{ label = 'Other'; path = 'C:\x\other'; paused = $false; devices = @('ME') }
    $cfg = $U10Cfg.Clone(); $cfg.extra = [ordered]@{ 'Tools' = 'c:\X\tools\'; 'Missing' = 'C:\nope' }
    Assert-U10Eq ((Resolve-HcFolderIds -Cfg $cfg -StFolders $st) -join ',') 'files,app-tools' 'by path'
    $cfg.extra = [ordered]@{ 'app-tools' = '' }
    Assert-U10Eq ((Resolve-HcFolderIds -Cfg $cfg -StFolders $st) -join ',') 'files,app-tools' 'by id'
    $cfg.folder_ids = @(); $cfg.extra = [ordered]@{}
    Assert-U10Eq ((Resolve-HcFolderIds -Cfg $cfg -StFolders $st) -join ',') 'files,app-tools' 'fallback: shared with server'
    $one = Resolve-HcFolderIds -Cfg $U10Cfg -StFolders $st
    Assert-U10 ($one -is [array]) 'single id stays an array'
}

# ------------------------------------------------------------------------------------------ icons
Invoke-U10Check 'icons: 16x16, drawn at runtime, state colour + white glyph' {
    Add-Type -AssemblyName System.Drawing
    $want = @{ idle = '#2E9E44'; syncing = '#1A73E8'; error = '#D93025'; needs_you = '#F29900'; paused = '#80868B'; starting = '#80868B' }
    foreach ($s in @($want.Keys)) {
        $bmp = New-HcStateBitmap -State $s
        try {
            Assert-U10 ($bmp.Width -eq 16 -and $bmp.Height -eq 16) "$s size"
            $px = $bmp.GetPixel(8, 1)
            $c = [System.Drawing.ColorTranslator]::FromHtml($want[$s])
            Assert-U10 ($px.A -eq 255 -and $px.R -eq $c.R -and $px.G -eq $c.G -and $px.B -eq $c.B) ("$s colour " + $px)
            Assert-U10 ($bmp.GetPixel(0, 0).A -eq 0) "$s transparent corner"
            $white = 0
            for ($x = 0; $x -lt 16; $x++) { for ($y = 0; $y -lt 16; $y++) { $p = $bmp.GetPixel($x, $y); if ($p.R -gt 220 -and $p.G -gt 220 -and $p.B -gt 220 -and $p.A -gt 200) { $white++ } } }
            Assert-U10 ($white -ge 3) "$s glyph pixels $white"
        } finally { $bmp.Dispose() }
        $icon = New-HcStateIcon -State $s
        Assert-U10 ($icon.Width -eq 16 -and $icon.Height -eq 16) "$s icon"
    }
}

# ------------------------------------------------------------------------------------------ H11 progress
function New-U10Sample {
    param([double]$T, [hashtable]$Up = @{}, [hashtable]$Down = @{}, [int64]$Out = -1, [int64]$In = -1)
    $u = New-HcSampleMap; foreach ($k in $Up.Keys) { $u[$k] = [int64]$Up[$k] }
    $d = New-HcSampleMap; foreach ($k in $Down.Keys) { $d[$k] = [int64]$Down[$k] }
    return @{ t = $T; up = $u; down = $d; out = $Out; in = $In }
}

function New-U10Samples {
    param([object[]]$Rows)     # each row: @(t, up-need-of-apps) or @(t, up, out)
    $l = New-Object System.Collections.Generic.List[object]
    foreach ($r in $Rows) {
        $out = [int64]-1
        if ($r.Count -gt 2) { $out = [int64]$r[2] }
        $l.Add((New-U10Sample -T $r[0] -Up @{ apps = $r[1] } -Out $out))
    }
    return , $l
}

Invoke-U10Check 'H11 Get-HcPct: byte-weighted, rounded down to 0.1, 100 only when nothing is left' {
    Assert-U10Eq (Get-HcPct 0 100 $false) 100.0 'nothing needed'
    Assert-U10 ((Get-HcPct 0 100 $false) -is [double]) 'double'
    Assert-U10Eq (Get-HcPct 38 100 $true) 62.0 '62'
    Assert-U10Eq (Get-HcPct 38000000 137700000 $true) 72.4 'the H11 example'
    Assert-U10Eq (Get-HcPct 1 1000000 $true) 99.9 'almost done is not 100'
    Assert-U10Eq (Get-HcPct 0 100 $true) 99.9 'deletes only: still pending'
    Assert-U10Eq (Get-HcPct 100 100 $true) 0.0 'nothing there yet'
    Assert-U10Eq (Get-HcPct 150 100 $true) 0.0 'need > global is clamped'
    Assert-U10Eq (Get-HcPct 5 0 $true -Fallback 37.46) 37.4 'fallback (Syncthing completion), rounded down'
    Assert-U10Eq (Get-HcPct 5 0 $true -Fallback 100) 99.9 'fallback capped while pending'
    Assert-U10Eq (Get-HcPct 5 0 $true) 0.0 'no global, no fallback'
    Assert-U10Eq (Get-HcPct 5 400 $true) 98.7 '98.75 rounds down'
}

Invoke-U10Check 'H11 New-HcProgress: per-folder blocks (exact keys) and byte-weighted totals' {
    $fa = New-U10Folder @{ id = 'apps'; label = 'Apps'; server_need_items = [int64]12; server_need_bytes = [int64](38MB)
        server_global_bytes = [int64](100MB); server_completion = 62.0; global_bytes = [int64](100MB) }
    $ff = New-U10Folder @{ id = 'files'; label = 'Files'; need_files = [int64]3; need_bytes = [int64](5MB); need_items = [int64]3
        global_bytes = [int64](300MB); server_global_bytes = [int64](300MB) }
    $p = New-HcProgress -Snap (New-U10Snap -Folders @($fa, $ff))
    Assert-U10Eq (ConvertTo-HcJson $p.total) ('{"upload_items":12,"upload_bytes":39845888,"upload_pct":90.5,"upload_rate_bps":0,' +
        '"upload_eta_s":null,"download_items":3,"download_bytes":5242880,"download_pct":98.7,"download_rate_bps":0,' +
        '"download_eta_s":null}') 'totals'
    Assert-U10Eq (ConvertTo-HcJson $p.by_id['apps'].up) '{"need_items":12,"need_bytes":39845888,"need_deletes":0,"pct":62}' 'apps up'
    Assert-U10Eq (ConvertTo-HcJson $p.by_id['apps'].down) '{"need_items":0,"need_bytes":0,"pct":100}' 'apps down'
    Assert-U10Eq (ConvertTo-HcJson $p.by_id['files'].down) '{"need_items":3,"need_bytes":5242880,"pct":98.3}' 'files down'
    Assert-U10 ($p.up_pending -and $p.down_pending -and $p.up_known -and $p.down_known) 'flags'
    Assert-U10Eq (($p.folders | ForEach-Object { $_.label }) -join ',') 'Apps,Files' 'labels in order'
    # unknown sides: paused folder / Syncthing down / server does not share -> zeros + null, excluded from totals
    $pp = New-HcProgress -Snap (New-U10Snap -Folders @((New-U10Folder @{ paused = $true; state = 'paused' })))
    Assert-U10Eq (ConvertTo-HcJson $pp.total) ('{"upload_items":0,"upload_bytes":0,"upload_pct":null,"upload_rate_bps":0,' +
        '"upload_eta_s":null,"download_items":0,"download_bytes":0,"download_pct":null,"download_rate_bps":0,"download_eta_s":null}') 'paused'
    $pn = New-HcProgress -Snap (New-U10Snap -Folders @((New-U10Folder @{ remote_state = 'notSharing'; server_need_bytes = [int64]99 })))
    Assert-U10 ($null -eq $pn.total.upload_pct -and $pn.total.download_pct -eq 100) 'notSharing: upload unknown'
    $pe = New-HcProgress -Snap (New-U10Snap -Folders @((New-HcFolderEntry 'files' 'Files')))
    Assert-U10 ($null -eq $pe.total.upload_pct -and $null -eq $pe.total.download_pct) 'fresh entry (Syncthing down) is unknown'
    $one = New-HcProgress -Snap (New-U10Snap -Folders @($fa))
    Assert-U10 ($one.folders -is [array]) 'single folder stays an array'
}

Invoke-U10Check 'H11 rate and ETA from injected samples (60 s window; null when the rate is 0)' {
    $f = New-U10Folder @{ id = 'apps'; label = 'Apps'; server_need_items = [int64]12; server_need_bytes = [int64]38000000
        server_global_bytes = [int64]137700000 }
    $snap = New-U10Snap -Folders @($f)
    # 25 MB cleared, 12 MB of new files added (not counted), 25 MB cleared: 50 MB in 20 s = 2.5 MB/s
    $S = New-U10Samples @(@(0, 76000000), @(10, 51000000), @(12, 63000000), @(20, 38000000))
    $p = New-HcProgress -Snap $snap -Samples $S
    Assert-U10Eq (ConvertTo-HcJson $p.total) ('{"upload_items":12,"upload_bytes":38000000,"upload_pct":72.4,"upload_rate_bps":2500000,' +
        '"upload_eta_s":15,"download_items":0,"download_bytes":0,"download_pct":100,"download_rate_bps":0,"download_eta_s":null}') 'H11 example'
    Assert-U10Eq "$($p.folders[0].up_rate)|$($p.folders[0].up_eta)" '2500000|15' 'folder rate + eta'
    # no progress over the window -> rate 0, eta null
    $p0 = New-HcProgress -Snap $snap -Samples (New-U10Samples @(@(0, 38000000), @(10, 38000000), @(20, 38000000)))
    Assert-U10Eq "$($p0.total.upload_rate_bps)|$($null -eq $p0.total.upload_eta_s)" '0|True' 'rate 0'
    # fallback: Syncthing's total outBytesTotal grows 1 MB per 10 s while the need does not move yet (one big file)
    $pc = New-HcProgress -Snap $snap -Samples (New-U10Samples @(@(0, 38000000, 0), @(10, 38000000, 1000000), @(20, 38000000, 2000000)))
    Assert-U10Eq "$($pc.total.upload_rate_bps)|$($pc.total.upload_eta_s)" '100000|380' 'counter fallback'
    # a counter reset (Syncthing restarted) is skipped
    $pr = New-HcProgress -Snap $snap -Samples (New-U10Samples @(@(0, 38000000, 5000000), @(10, 38000000, 100), @(20, 38000000, 1000100)))
    Assert-U10Eq "$($pr.total.upload_rate_bps)|$($pr.total.upload_eta_s)" '50000|760' 'counter reset'
    # less than 5 s of history: unknown -> 0 / null ("estimating...")
    $pu = New-HcProgress -Snap $snap -Samples (New-U10Samples @(@(0, 39000000), @(3, 38000000)))
    Assert-U10Eq "$($pu.total.upload_rate_bps)|$($null -eq $pu.total.upload_eta_s)" '0|True' 'too short'
    Assert-U10 ($null -eq (Get-HcClearRate -Samples (New-U10Samples (, @(0, 5))) -Field 'up')) 'one sample: unknown'
    # download side: 10 MB cleared in 10 s
    $fd = New-U10Folder @{ id = 'files'; need_files = [int64]2; need_bytes = [int64]10000000; global_bytes = [int64]50000000 }
    $Sd = New-Object System.Collections.Generic.List[object]
    $Sd.Add((New-U10Sample -T 0 -Down @{ files = 20000000 })); $Sd.Add((New-U10Sample -T 10 -Down @{ files = 10000000 }))
    $pd = New-HcProgress -Snap (New-U10Snap -Folders @($fd)) -Samples $Sd
    Assert-U10Eq "$($pd.total.download_rate_bps)|$($pd.total.download_eta_s)|$($pd.total.download_pct)" '1000000|10|80' 'download'
    # a folder that is not moving gets the total rate for its own time left
    $fa = New-U10Folder @{ id = 'apps'; server_need_items = [int64]1; server_need_bytes = [int64]38000000; server_global_bytes = [int64]100000000 }
    $fb = New-U10Folder @{ id = 'b'; server_need_items = [int64]1; server_need_bytes = [int64]5000000; server_global_bytes = [int64]10000000 }
    $S2 = New-Object System.Collections.Generic.List[object]
    $S2.Add((New-U10Sample -T 0 -Up @{ apps = 63000000; b = 5000000 })); $S2.Add((New-U10Sample -T 10 -Up @{ apps = 38000000; b = 5000000 }))
    $p2 = New-HcProgress -Snap (New-U10Snap -Folders @($fa, $fb)) -Samples $S2
    Assert-U10Eq "$($p2.total.upload_rate_bps)|$($p2.total.upload_eta_s)|$($p2.by_id['b'].up_eta)" '2500000|17|2' 'per-folder eta'
    # the window: Add-HcProgressSample keeps the last 60 s and skips snapshots without Syncthing
    $SP = New-Object System.Collections.Generic.List[object]
    foreach ($t in @(0, 30, 61)) { Add-HcProgressSample -Samples $SP -Snap $snap -T $t }
    Assert-U10Eq "$($SP.Count)|$($SP[0].t)|$($SP[1].up['apps'])" '2|30|38000000' 'window'
    Add-HcProgressSample -Samples $SP -Snap (New-U10Snap -Over @{ running = $false }) -T 62
    Assert-U10Eq $SP.Count 2 'no sample while Syncthing is down'
}

Invoke-U10Check 'H11 texts: time left, folder/total texts' {
    $cases = @(@(15, '~15 s'), @(0, '~1 s'), @(59, '~59 s'), @(60, '~1 min'), @(89, '~1 min'), @(90, '~2 min'), @(3599, '~1 h'),
        @(4800, '~1 h 20 min'), @(7200, '~2 h'), @(86399, '~1 d'), @(183600, '~2 d 3 h'))
    foreach ($c in $cases) { Assert-U10Eq (Format-HcEta $c[0]) $c[1] ('eta ' + $c[0]) }
    Assert-U10Eq (Format-HcEta $null) '' 'eta null'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $true -Items 12 -Bytes (38MB) -Eta 15) '12 files, 38 MB left, ~15 s' 'spec text'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $true -Items 12 -Bytes (38MB) -Pct 72.4 -Eta 15 -WithPct) '12 files, 38 MB left, 72%, ~15 s' 'with pct'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $false -Items 0 -Bytes 0) 'Up to date' 'done'
    Assert-U10Eq (Format-HcTransferText -Known $false -Pending $false -Items 0 -Bytes 0) 'Status unknown' 'unknown'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $true -Items 12 -Bytes (38MB)) '12 files, 38 MB left, estimating...' 'no rate yet'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $true -Items 12 -Bytes (38MB) -Eta 15 -Connected $false) '12 files, 38 MB left, waiting for the server' 'offline'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $true -Items 3 -Bytes 0) '3 files left' 'items only'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $true -Items 0 -Bytes 0 -Deletes 2) '2 deletions left' 'deletes only'
    Assert-U10Eq (Format-HcTransferText -Known $true -Pending $true -Items 1 -Bytes 1024 -Eta 1) '1 file, 1 KB left, ~1 s' 'one file'
}

function New-U10TrayProg {
    param([bool]$Up, [bool]$Down, [int64]$Items, [int64]$Bytes, $Pct, $Eta)
    $t = [ordered]@{ upload_items = [int64]0; upload_bytes = [int64]0; upload_pct = 100.0; upload_rate_bps = [int64]0; upload_eta_s = $null
        download_items = [int64]0; download_bytes = [int64]0; download_pct = 100.0; download_rate_bps = [int64]0; download_eta_s = $null }
    if ($Up) { $t.upload_items = $Items; $t.upload_bytes = $Bytes; $t.upload_pct = $Pct; $t.upload_eta_s = $Eta }
    elseif ($Down) { $t.download_items = $Items; $t.download_bytes = $Bytes; $t.download_pct = $Pct; $t.download_eta_s = $Eta }
    return @{ up_pending = $Up; down_pending = $Down; up_known = $true; down_known = $true; total = $t; folders = @() }
}

Invoke-U10Check 'H11 tray view: progress ring + tooltip while moving, state icon otherwise' {
    $pr = New-U10TrayProg -Up $true -Down $false -Items 12 -Bytes (38MB) -Pct 72.4 -Eta 15
    $v = Get-HcTrayView -State 'syncing' -Detail 'Sending to server - 38 MB left' -Progress $pr -ServerConnected $true
    Assert-U10Eq $v.tooltip 'Uploading 12 files - 38 MB left - 72% - ~15 s' 'H11 tooltip'
    Assert-U10Eq $v.icon 'up:70' 'ring step'
    $v = Get-HcTrayView -State 'syncing' -Detail 'Sending to server - 38 MB left' -Progress $pr -ServerConnected $false
    Assert-U10Eq "$($v.icon)|$($v.tooltip)" 'syncing|Home Cloud: Sending to server - 38 MB left' 'not connected: no ring'
    Assert-U10Eq (Get-HcTrayView -State 'error' -Detail 'x' -Progress $pr -ServerConnected $true).icon 'error' 'errors keep their icon'
    Assert-U10Eq (Get-HcTrayView -State 'needs_you' -Detail 'x' -Progress $pr -ServerConnected $true).icon 'needs_you' 'needs_you keeps its icon'
    $pd = New-U10TrayProg -Up $false -Down $true -Items 3 -Bytes (5MB) -Pct 40.0 -Eta 125
    $v = Get-HcTrayView -State 'syncing' -Detail 'Syncing - 3 files, 5 MB left' -Progress $pd -ServerConnected $true
    Assert-U10Eq "$($v.icon)|$($v.tooltip)" 'down:40|Downloading 3 files - 5 MB left - 40% - ~2 min' 'download only'
    $pn = New-U10TrayProg -Up $true -Down $false -Items 12 -Bytes (38MB) -Pct 99.9 -Eta $null
    $v = Get-HcTrayView -State 'syncing' -Detail 'x' -Progress $pn -ServerConnected $true
    Assert-U10Eq "$($v.icon)|$($v.tooltip)" 'up:95|Uploading 12 files - 38 MB left - 99% - estimating...' 'no eta yet'
    $pl = New-U10TrayProg -Up $true -Down $false -Items 1234567 -Bytes ([int64]1500 * 1GB) -Pct 3.3 -Eta 200000
    $v = Get-HcTrayView -State 'syncing' -Detail 'x' -Progress $pl -ServerConnected $true
    Assert-U10 ($v.tooltip.Length -le 63) ('tooltip too long: ' + $v.tooltip)
    Assert-U10Eq $v.icon 'up:0' 'low pct'
    Assert-U10Eq (Get-HcTrayView -State 'syncing' -Detail 'Checking for changes' -Progress (New-U10TrayProg -Up $false -Down $false) -ServerConnected $true).icon 'syncing' 'nothing moving'
    Assert-U10Eq (Get-HcTrayView -State 'idle' -Detail 'All synced' -Progress $null -ServerConnected $true).tooltip 'Home Cloud: All synced' 'no progress'
}

Invoke-U10Check 'H11 upload tracker: one balloon only when a large upload (> 50 files or > 200 MB) finishes' {
    function New-U10Up { param([int64]$I, [int64]$B, [int64]$D = 0, [bool]$K = $true)
        return @{ up_known = $K; up_pending = ($K -and ($I -gt 0 -or $B -gt 0 -or $D -gt 0)); total = @{ upload_items = $I; upload_bytes = $B } } }
    $t = New-HcUploadTracker
    Assert-U10 ($null -eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 60 (60MB)) -Connected $true)) 'start'
    Assert-U10 ($null -eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 30 (30MB)) -Connected $true)) 'half'
    $n = Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 0 0) -Connected $true
    Assert-U10Eq "$($n.items)|$($n.bytes)" "60|$(60MB)" 'finished large'
    Assert-U10 ($null -eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 0 0) -Connected $true)) 'only once'
    foreach ($s in @(10, 0)) { $n = Update-HcUploadTracker -Tracker $t -Progress (New-U10Up $s ($s * 1MB)) -Connected $true }
    Assert-U10 ($null -eq $n) 'small upload: no balloon'
    foreach ($s in @(40, 20, 35, 0)) { $n = Update-HcUploadTracker -Tracker $t -Progress (New-U10Up $s ($s * 1KB)) -Connected $true }
    Assert-U10Eq $n.items 55 'files added during the upload count (40 + 15)'
    foreach ($b in @((250MB), 0)) { $n = Update-HcUploadTracker -Tracker $t -Progress (New-U10Up ([int64]($b -gt 0)) $b) -Connected $true }
    Assert-U10Eq $n.bytes (250MB) 'large by bytes'
    $null = Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 50 (200MB)) -Connected $true
    Assert-U10 ($null -eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 0 0) -Connected $true)) 'exactly 50 files / 200 MB is not large'
    $null = Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 60 (60MB)) -Connected $true
    Assert-U10 ($null -eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 0 0) -Connected $false)) 'ended while not connected'
    Assert-U10 ($null -eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 0 0) -Connected $true)) 'and it was dropped'
    $null = Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 60 (60MB)) -Connected $true
    Assert-U10 ($null -eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 0 0 0 $false) -Connected $true)) 'unknown changes nothing'
    Assert-U10Eq (Update-HcUploadTracker -Tracker $t -Progress (New-U10Up 0 0) -Connected $true).items 60 'still finishes after unknown'
}

Invoke-U10Check 'H11 ring icon: 16x16 blue ring filling clockwise for 0/50/100 %, arrow up/down' {
    Add-Type -AssemblyName System.Drawing
    $blue = [System.Drawing.ColorTranslator]::FromHtml('#1A73E8')
    $solid = { param($px) $px.A -eq 255 -and [Math]::Abs($px.R - $blue.R) -le 2 -and [Math]::Abs($px.G - $blue.G) -le 2 -and [Math]::Abs($px.B - $blue.B) -le 2 }
    $track = { param($px) $px.A -ge 60 -and $px.A -le 100 }
    foreach ($dir in @('up', 'down')) {
        foreach ($pct in @(0, 50, 100)) {
            $bmp = New-HcRingBitmap -Pct $pct -Direction $dir
            try {
                Assert-U10 ($bmp.Width -eq 16 -and $bmp.Height -eq 16) "$dir $pct size"
                Assert-U10 ($bmp.GetPixel(0, 0).A -eq 0 -and $bmp.GetPixel(15, 15).A -eq 0) "$dir $pct transparent corners"
                # 3 o'clock, 9 o'clock and about 1 o'clock (32 deg clockwise from the top), all fully inside the ring band
                $right = $bmp.GetPixel(14, 8); $left = $bmp.GetPixel(1, 8); $top = $bmp.GetPixel(11, 2)
                if ($pct -eq 0) {
                    Assert-U10 ((& $track $right) -and (& $track $left) -and (& $track $top)) "0 %: track only ($right $left $top)"
                } elseif ($pct -eq 50) {
                    Assert-U10 ((& $solid $right) -and (& $solid $top)) "50 %: right half filled ($right $top)"
                    Assert-U10 (& $track $left) "50 %: left half empty ($left)"
                } else {
                    Assert-U10 ((& $solid $right) -and (& $solid $left) -and (& $solid $top)) "100 %: full ring ($right $left $top)"
                }
                $upper = 0; $lower = 0
                for ($x = 0; $x -lt 16; $x++) {
                    for ($y = 0; $y -lt 16; $y++) {
                        $dx = $x + 0.5 - 8; $dy = $y + 0.5 - 8
                        if ([Math]::Sqrt($dx * $dx + $dy * $dy) -ge 4.0) { continue }
                        $a = $bmp.GetPixel($x, $y).A
                        if ($y -lt 8) { $upper += $a } else { $lower += $a }
                    }
                }
                if ($dir -eq 'up') { Assert-U10 ($upper -gt $lower * 1.2) "up arrow ($upper / $lower)" }
                else { Assert-U10 ($lower -gt $upper * 1.2) "down arrow ($upper / $lower)" }
                $icon = [System.Drawing.Icon]::FromHandle($bmp.GetHicon())
                Assert-U10 ($icon.Width -eq 16 -and $icon.Height -eq 16) "$dir $pct icon"
            } finally { $bmp.Dispose() }
        }
    }
}

Invoke-U10Check 'H11 progress window: built and filled without being shown, then closed with Esc (disposed)' {
    Add-Type -AssemblyName System.Windows.Forms
    $fa = New-U10Folder @{ id = 'apps'; label = 'Apps'; server_need_items = [int64]12; server_need_bytes = [int64](63MB)
        server_global_bytes = [int64](100MB); global_bytes = [int64](100MB) }
    $ff = New-U10Folder @{ id = 'files'; label = 'Files'; need_files = [int64]3; need_bytes = [int64](5MB); need_items = [int64]3
        global_bytes = [int64](300MB); server_global_bytes = [int64](300MB) }
    $S = New-Object System.Collections.Generic.List[object]
    Add-HcProgressSample -Samples $S -Snap (New-U10Snap -Folders @($fa, $ff)) -T 0
    $fa2 = $fa.Clone(); $fa2.server_need_bytes = [int64](38MB)
    $snap = New-U10Snap -Folders @($fa2, $ff)
    Add-HcProgressSample -Samples $S -Snap $snap -T 10
    $p = New-HcProgress -Snap $snap -Samples $S
    $st = @{ state = 'syncing'; detail = 'Syncing - 3 files, 5 MB left'; server_connected = $true; progress = $p; server = 'asus' }
    $v = New-HcProgressForm
    try {
        $f = $v.form
        Assert-U10Eq $f.Text 'Home Cloud - sync progress' 'title'
        Assert-U10 ($f.TopMost -and $f.KeyPreview -and -not $f.MaximizeBox) 'always on top, Esc, no maximize'
        Assert-U10Eq $f.FormBorderStyle ([System.Windows.Forms.FormBorderStyle]::FixedSingle) 'border'
        Update-HcProgressForm -View $v -Status $st
        Assert-U10Eq $v.rows.Count 2 'two rows'
        $r0 = $v.rows[0]; $r1 = $v.rows[1]
        Assert-U10Eq $r0.name.Text 'Apps' 'row name'
        Assert-U10Eq $r0.up_text.Text '12 files, 38 MB left, ~15 s' 'upload text (2.5 MB/s)'
        Assert-U10Eq $r0.up_bar.Value 62 'upload bar'
        Assert-U10Eq $r0.down_text.Text 'Download: up to date' 'download text'
        Assert-U10Eq $r0.down_bar.Value 100 'download bar'
        Assert-U10 ($r0.down_bar.Height -lt $r0.up_bar.Height) 'thinner download bar'
        Assert-U10Eq $r1.up_text.Text 'Up to date' 'files upload'
        Assert-U10Eq $r1.down_text.Text 'Download: 3 files, 5 MB left, estimating...' 'files download'
        Assert-U10Eq $r1.down_bar.Value 98 'files download bar'
        Assert-U10Eq $v.total_bar.Value 90 'total bar (90.5 %)'
        Assert-U10Eq $v.total_text.Text '12 files, 38 MB left, 90%, ~15 s' 'total text'
        Assert-U10Eq $v.status.Text 'Syncing - 3 files, 5 MB left' 'status'
        Assert-U10 (-not $v.all_synced) 'not all synced'
        Assert-U10Eq $f.ClientSize.Height (112 + 2 * 90 + 4) 'height for 2 rows'
        # the server goes away
        $st.server_connected = $false
        Update-HcProgressForm -View $v -Status $st
        Assert-U10Eq $r0.up_text.Text '12 files, 38 MB left, waiting for the server' 'offline text'
        # everything at 100 % -> "All synced" in green
        $done = New-HcProgress -Snap (New-U10Snap -Folders @((New-U10Folder @{ id = 'apps'; label = 'Apps' }), (New-U10Folder @{ id = 'files'; label = 'Files' })))
        Update-HcProgressForm -View $v -Status @{ state = 'idle'; detail = 'All synced'; server_connected = $true; progress = $done }
        Assert-U10Eq $v.status.Text 'All synced' 'all synced text'
        $g = [System.Drawing.ColorTranslator]::FromHtml('#1E8E3E')
        Assert-U10 ($v.status.ForeColor.ToArgb() -eq $g.ToArgb()) ('green: ' + $v.status.ForeColor)
        Assert-U10 $v.all_synced 'flag'
        Assert-U10Eq "$($v.total_bar.Value)|$($v.total_text.Text)|$($r0.up_text.Text)|$($r0.down_text.Text)" '100|Up to date|Up to date|Download: up to date' 'all done'
        Assert-U10Eq $v.rows.Count 2 'same folders: rows reused'
        Assert-U10 ([object]::ReferenceEquals($r0, $v.rows[0])) 'rows not rebuilt'
        # an error is never "All synced", even at 100 %
        Update-HcProgressForm -View $v -Status @{ state = 'error'; detail = "Can't reach Home Cloud on asus. Files still sync."; server_connected = $true; progress = $done }
        Assert-U10 ($v.status.Text -ne 'All synced' -and $v.status.ForeColor.ToArgb() -eq ([System.Drawing.ColorTranslator]::FromHtml('#D93025')).ToArgb()) 'error in red'
        # the folder list changes -> rows rebuilt, window grows
        $three = New-HcProgress -Snap (New-U10Snap -Folders @((New-U10Folder @{ id = 'apps'; label = 'Apps' }), (New-U10Folder @{ id = 'files'; label = 'Files' }), (New-U10Folder @{ id = 'rt'; label = 'RT' })))
        Update-HcProgressForm -View $v -Status @{ state = 'idle'; detail = 'All synced'; server_connected = $true; progress = $three }
        Assert-U10Eq "$($v.rows.Count)|$($v.rows[2].name.Text)|$($f.ClientSize.Height)" ('3|RT|' + (112 + 3 * 90 + 4)) 'three rows'
        # no data yet
        Update-HcProgressForm -View $v -Status $null
        Assert-U10Eq "$($v.rows.Count)|$($v.status.Text)|$($v.total_text.Text)|$($v.total_bar.Value)" '0|Starting...|Status unknown|0' 'no status'
        Assert-U10 ($v.refreshes -eq 6) ('refreshes ' + $v.refreshes)
        Assert-U10 (-not $f.Visible) 'never shown'
        # Esc closes the window (a window that was never shown is disposed by Close)
        $m = [System.Windows.Forms.Form].GetMethod('OnKeyDown', [System.Reflection.BindingFlags]'NonPublic,Instance')
        $kea = [System.Windows.Forms.KeyEventArgs]::new([System.Windows.Forms.Keys]::Escape)
        [void]$m.Invoke($f, [object[]]@($kea))
        Assert-U10 $f.IsDisposed 'Esc closed it'
    } finally { Close-HcProgressForm $v }
    Assert-U10 $v.form.IsDisposed 'disposed'
    Update-HcProgressForm -View $v -Status $st      # a disposed window is ignored
}
