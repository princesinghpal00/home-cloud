<#
    Review regression checks for the agent (dot-sources agent.ps1 -Library). Driven by u10_test_rv_client.py, which
    starts a fake Syncthing (-StPort) and a fake hub (-HubPort) on 127.0.0.1 and checks what they received.
    Prints one JSON line per check: {"name","ok","detail"}.
      money-6     a full trading engine on this PC is a red alarm (state error) and is reported
      dataloss-3  a receive-only folder is never "All synced"; local changes need the owner (needs_you + tray review);
                  a clean one becomes send-receive by itself and the hub is told
      security-2  the hub is reached only at a Tailscale (or loopback) address, pinned, with the name as Host
      ux-4        the tray / window show the percent of the current batch; the report keeps the H11 value
    Run only with HUB_STAGING=1 and a temp USERPROFILE/LOCALAPPDATA/APPDATA/TEMP.
#>
param([string]$AgentPath, [string]$WorkDir, [int]$StPort, [int]$HubPort, [string]$ApiKey)
$ErrorActionPreference = 'Stop'
if ($env:HUB_STAGING -ne '1') { throw 'run with HUB_STAGING=1' }
$RvHome = Join-Path $WorkDir 'HomeCloudAgent'
New-Item -ItemType Directory -Force $RvHome | Out-Null
. $AgentPath -Library -ClientHome $RvHome
Initialize-HcPaths -Dir $RvHome

function Write-RvResult {
    param([string]$Name, [bool]$Ok, [string]$Detail = '')
    $o = [ordered]@{ name = $Name; ok = $Ok; detail = $Detail }
    [Console]::Out.WriteLine((ConvertTo-Json -InputObject $o -Compress))
}
function Invoke-RvCheck {
    param([string]$Name, [scriptblock]$Body)
    try { & $Body | Out-Null; Write-RvResult $Name $true }
    catch { Write-RvResult $Name $false ($_.Exception.Message + ' @ ' + $_.InvocationInfo.PositionMessage) }
}
function Assert-Rv { param($Condition, [string]$Message) if (-not $Condition) { throw ('assert failed: ' + $Message) } }
function Assert-RvEq {
    param($Actual, $Expected, [string]$Message)
    if (-not ([object]::Equals($Actual, $Expected) -or ("$Actual" -ceq "$Expected" -and $null -ne $Actual -and $null -ne $Expected))) {
        throw ('{0}: expected <{1}> got <{2}>' -f $Message, $Expected, $Actual)
    }
}
function New-RvFolder {
    param([hashtable]$Over = @{})
    $f = New-HcFolderEntry -Id 'files' -Label 'Files'
    $f.state = 'idle'; $f.status_known = $true; $f.completion_known = $true; $f.remote_state = 'valid'; $f.server_completion = 100.0
    foreach ($k in $Over.Keys) { $f[$k] = $Over[$k] }
    return $f
}
function New-RvSnap {
    param($Folders, [hashtable]$Over = @{})
    $s = @{ running = $true; health_error = ''; rest_error = ''; version = 'v2.1.7'; uptime_s = [int64]10; my_id = 'ME'
        server_known = $true; server_connected = $true; server_paused = $false; server_address = 'x'; server_dial_error = ''
        folders = @(); system_errors = @(); devices = @(); total_in_bytes = [int64]-1; total_out_bytes = [int64]-1; local_engines = @() }
    $s.folders = @($Folders)
    foreach ($k in $Over.Keys) { $s[$k] = $Over[$k] }
    return $s
}
$RvCfg = @{ name = 'home-pc'; computer = 'HOME-PC'; server = 'asus'; server_fqdn = ''; hub = ('http://localhost:{0}/' -f $HubPort)
    gui = ('127.0.0.1:{0}' -f $StPort); gui_base = ('http://127.0.0.1:{0}' -f $StPort); device_id = 'DEV-RV'
    server_device_id = 'SRV-ID'; files_root = $WorkDir; apps_root = ''; folder_ids = @('files', 'apps')
    folder_paths = @{ files = $WorkDir; apps = $WorkDir }; extra = [ordered]@{} }
function Get-RvState {
    param($Snap)
    return (Get-HcComputedState -Snap $Snap -Mem (New-HcMemory) -Now 1000000 -Keeper (New-HcKeeper) -Cfg $RvCfg)
}
$RvEngine = @(@{ kind = 'rt'; port = 19182; name = 'Reverse Trading' })

# ------------------------------------------------------------------------------------------ money-6: engine alarm
Invoke-RvCheck 'rv engine: /api/status of a full engine (same rule as join.ps1)' {
    Assert-Rv (Test-HcEngineStatusText '{"mirror":{"on":true},"ok":true}') 'engine'
    Assert-Rv (Test-HcEngineStatusText '{"mirror":null,"client_mode":false}') 'client_mode false'
    Assert-Rv (-not (Test-HcEngineStatusText '{"mirror":{},"client_mode":true}')) 'client mode'
    Assert-Rv (-not (Test-HcEngineStatusText '{"mirror":{},"engine":{"is_engine":false}}')) 'standby copy'
    Assert-Rv (-not (Test-HcEngineStatusText '{"ok":true}')) 'no mirror'
    Assert-Rv (-not (Test-HcEngineStatusText 'not json')) 'garbage'
    Assert-Rv (-not (Test-HcEngineStatusText '[1,2]')) 'array'
}

Invoke-RvCheck 'rv engine: staging probes only HOMECLOUD_TEST_ENGINE_PORTS, never a live port' {
    $saved = $env:HOMECLOUD_TEST_ENGINE_PORTS
    try {
        $env:HOMECLOUD_TEST_ENGINE_PORTS = ''
        Assert-RvEq (Get-HcEnginePortMap).Count 0 'none'
        $env:HOMECLOUD_TEST_ENGINE_PORTS = 'rt=8770;hanko=19182;x=y'
        $m = Get-HcEnginePortMap
        Assert-RvEq "$($m.Count)|$($m['hanko'])" '1|19182' 'live port dropped'
    } finally { $env:HOMECLOUD_TEST_ENGINE_PORTS = $saved }
}

Invoke-RvCheck 'rv engine: a full engine on this PC is a red alarm before everything else' {
    $s = Get-RvState (New-RvSnap @(New-RvFolder) @{ local_engines = $RvEngine })
    Assert-RvEq $s.state 'error' 'state'
    Assert-Rv ($s.detail -like 'Reverse Trading runs as a full trading engine on this PC - only asus may trade.*') $s.detail
    Assert-Rv (@($s.errors) -contains $s.detail) 'in the report errors'
    $down = New-RvSnap @() @{ running = $false; local_engines = $RvEngine }
    Assert-RvEq (Get-RvState $down).state 'error' 'beats Syncthing starting'
    $two = @($RvEngine) + @(@{ kind = 'hanko'; port = 19183; name = 'Hankotrade' })
    Assert-Rv ((Get-RvState (New-RvSnap @(New-RvFolder) @{ local_engines = $two })).detail -like 'Reverse Trading and Hankotrade run as*') 'two'
    Assert-RvEq (Get-RvState (New-RvSnap @(New-RvFolder))).state 'idle' 'no engine: idle'
}

Invoke-RvCheck 'rv engine: the report carries local_engines only when one answers' {
    $snap = New-RvSnap @(New-RvFolder) @{ local_engines = $RvEngine }
    $c = Get-RvState $snap
    $p = New-HcProgress -Snap $snap
    $r = New-HcReport -Cfg $RvCfg -Snap $snap -Computed $c -Now 1000000 -Since 999000 -DiskFree $null -Progress $p
    Assert-RvEq ((@($r.local_engines)) -join ',') 'rt' 'local_engines'
    $snap2 = New-RvSnap @(New-RvFolder)
    $r2 = New-HcReport -Cfg $RvCfg -Snap $snap2 -Computed (Get-RvState $snap2) -Now 1000000 -Since 999000 -DiskFree $null -Progress (New-HcProgress -Snap $snap2)
    Assert-Rv (-not $r2.Contains('local_engines')) 'absent without an engine'
    Assert-RvEq (@($r2.Keys)[-1]) 'progress' 'H11 key order kept'
}

# ------------------------------------------------------------------------------------------ dataloss-3: receive-only
Invoke-RvCheck 'rv receive-only: never "All synced" while a folder is receive-only' {
    $s = Get-RvState (New-RvSnap @(New-RvFolder @{ folder_type = 'receiveonly' }))
    Assert-RvEq $s.state 'syncing' 'state'
    Assert-Rv ($s.detail -like 'Finishing the first sync of Files*') $s.detail
    Assert-RvEq (Get-RvState (New-RvSnap @(New-RvFolder @{ folder_type = 'sendreceive' }))).state 'idle' 'send-receive: idle'
    Assert-RvEq (Get-RvState (New-RvSnap @(New-RvFolder @{ folder_type = 'receiveonly'; paused = $true; state = 'paused' }))).state 'paused' 'paused stays paused'
}

Invoke-RvCheck 'rv receive-only: unsent local changes after the first sync need the owner (needs_you)' {
    $f = New-RvFolder @{ folder_type = 'receiveonly'; ro_changed = [int64]3 }
    $s = Get-RvState (New-RvSnap @($f))
    Assert-RvEq $s.state 'needs_you' 'state'
    Assert-Rv ($s.detail -like 'Files: 3 changes on this PC are not being sent - review them*') $s.detail
    Assert-Rv (@($s.errors) -contains $s.detail) 'reported'
    # still pulling: not settled yet -> the normal syncing state, no question yet
    $busy = New-RvFolder @{ folder_type = 'receiveonly'; ro_changed = [int64]3; need_files = [int64]4; need_bytes = [int64]100; need_items = [int64]4 }
    Assert-RvEq (Get-RvState (New-RvSnap @($busy))).state 'syncing' 'first sync running'
    Assert-RvEq @(Get-HcRoReview (New-RvSnap @($busy))).Count 0 'no review while pulling'
    Assert-RvEq @(Get-HcRoReview (New-RvSnap @($f) @{ server_connected = $false })).Count 0 'no review while the server is away'
    $rv = @(Get-HcRoReview (New-RvSnap @($f)))
    Assert-RvEq "$($rv.Count)|$($rv[0].id)|$($rv[0].changes)" '1|files|3' 'review list'
}

Invoke-RvCheck 'rv receive-only: the report marks receive-only folders and their unsent changes' {
    $snap = New-RvSnap @((New-RvFolder @{ folder_type = 'receiveonly'; ro_changed = [int64]2 }), (New-RvFolder @{ id = 'apps'; label = 'Apps'; folder_type = 'sendreceive' }))
    $r = New-HcReport -Cfg $RvCfg -Snap $snap -Computed (Get-RvState $snap) -Now 1000000 -Since 999000 -DiskFree $null -Progress (New-HcProgress -Snap $snap)
    $fo = @($r.folders)
    Assert-RvEq "$($fo[0]['receive_only'])|$($fo[0]['receive_only_changes'])" 'True|2' 'receive-only folder'
    Assert-Rv (-not $fo[1].Contains('receive_only')) 'send-receive folder unchanged'
    # v2 (U12 INTERFACES, H12.4): "sequence" (this PC's own index sequence) follows the v1 keys; the hub's insync check reads it
    Assert-RvEq (@($fo[1].Keys) -join ',') 'id,state,need_files,need_bytes,server_completion,pull_errors,error,upload,download,sequence' 'H3 folder keys'
}

Invoke-RvCheck 'rv receive-only: the tray review question' {
    $t = Get-HcReviewPrompt -Label 'Files' -Changes 4 -Files @(@{ name = 'notes\a.txt'; deleted = $false }, @{ name = 'b.docx'; deleted = $true })
    Assert-Rv ($t -like 'Files: 4 changes on this PC differ from the server copy.*') $t
    Assert-Rv ($t.Contains('    notes\a.txt') -and $t.Contains('    b.docx (deleted here)') -and $t.Contains('... and 2 more')) $t
    Assert-Rv ($t.Contains('Yes = Keep mine') -and $t.Contains('No = Server copy wins') -and $t.Contains('Cancel = decide later')) $t
}

Invoke-RvCheck 'rv receive-only: the progress window never says "All synced" outside the idle state' {
    Add-Type -AssemblyName System.Windows.Forms
    $snap = New-RvSnap @(New-RvFolder @{ folder_type = 'receiveonly'; ro_changed = [int64]1 })
    $done = New-HcProgress -Snap $snap
    $v = New-HcProgressForm
    try {
        Update-HcProgressForm -View $v -Status @{ state = 'needs_you'; detail = 'Files: 1 change on this PC are not being sent'; server_connected = $true; progress = $done }
        Assert-Rv (-not $v.all_synced -and $v.status.Text -ne 'All synced') 'needs_you'
        Update-HcProgressForm -View $v -Status @{ state = 'syncing'; detail = 'Finishing the first sync of Files'; server_connected = $true; progress = $done }
        Assert-Rv (-not $v.all_synced) 'syncing'
        Update-HcProgressForm -View $v -Status @{ state = 'idle'; detail = 'All synced'; server_connected = $true; progress = $done }
        Assert-Rv $v.all_synced 'idle at 100 %'
    } finally { Close-HcProgressForm $v }
}

# the worker parts run against the fake Syncthing / hub (the Python driver checks what they received)
$script:HcApiKey = $ApiKey
$script:Hc = @{ ro_since = (New-HcSampleMap); ro_reverted = (New-HcSampleMap); ro_files = (New-HcSampleMap); snap = $null; cfg = $RvCfg }

Invoke-RvCheck 'rv receive-only: settled and clean for 30 s -> send-receive + hub review "clean"' {
    $snap = New-RvSnap @(New-RvFolder @{ folder_type = 'receiveonly' })
    Assert-RvEq @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $snap -Clock 100).Count 0 'first look'
    Assert-RvEq @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $snap -Clock 120).Count 0 '20 s'
    $busy = New-RvSnap @(New-RvFolder @{ folder_type = 'receiveonly'; state = 'syncing' })
    Assert-RvEq @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $busy -Clock 125).Count 0 'busy resets the clock'
    Assert-RvEq @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $snap -Clock 140).Count 0 'again'
    Assert-RvEq @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $snap -Clock 165).Count 0 '25 s'
    $sw = @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $snap -Clock 171)
    Assert-RvEq ($sw -join ',') 'files' 'switched after 31 s'
}

Invoke-RvCheck 'rv receive-only: local changes never switch by themselves; the file list is read for the tray' {
    $snap = New-RvSnap @(New-RvFolder @{ id = 'apps'; label = 'Apps'; folder_type = 'receiveonly'; ro_changed = [int64]2 })
    foreach ($t in @(0, 20, 40, 55)) { Assert-RvEq @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $snap -Clock $t).Count 0 ('t=' + $t) }
    $c = $script:Hc.ro_files['apps']
    Assert-Rv ($null -ne $c) 'file list cached'
    Assert-RvEq ((@($c.files) | ForEach-Object { $_.name }) -join ',') 'mine.txt,gone.txt' 'names'
    Assert-RvEq ((@($c.files) | ForEach-Object { $_.deleted }) -join ',') 'False,True' 'deleted flags'
}

Invoke-RvCheck 'rv receive-only: tray "keep mine" -> send-receive + hub review "mine-win"' {
    $script:Hc.snap = New-RvSnap @(New-RvFolder @{ id = 'apps'; label = 'Apps'; folder_type = 'receiveonly'; ro_changed = [int64]2 })
    $r = Invoke-HcReviewCommand -Cfg $RvCfg -Folder 'apps' -Choice 'M'
    Assert-Rv $r.ok $r.output
    $r = Invoke-HcReviewCommand -Cfg $RvCfg -Folder 'nope' -Choice 'M'
    Assert-Rv (-not $r.ok) 'unknown folder'
    $r = Invoke-HcReviewCommand -Cfg $RvCfg -Folder 'apps' -Choice 'X'
    Assert-Rv (-not $r.ok) 'bad answer'
}

Invoke-RvCheck 'rv receive-only: tray "server copy wins" -> revert, then send-receive + review "server-wins"' {
    $script:Hc.snap = New-RvSnap @(New-RvFolder @{ folder_type = 'receiveonly'; ro_changed = [int64]5 })
    $r = Invoke-HcReviewCommand -Cfg $RvCfg -Folder 'files' -Choice 'S'
    Assert-Rv $r.ok $r.output
    Assert-RvEq $script:Hc.ro_reverted['files'] 5 'remembered'
    $clean = New-RvSnap @(New-RvFolder @{ folder_type = 'receiveonly' })
    [void](Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $clean -Clock 1000)
    $sw = @(Invoke-HcReceiveOnlyStep -Cfg $RvCfg -Snap $clean -Clock 1031)
    Assert-RvEq ($sw -join ',') 'files' 'switched'
    Assert-Rv (-not $script:Hc.ro_reverted.ContainsKey('files')) 'used once'
}

Invoke-RvCheck 'rv receive-only: menu command "review|M|<id>" reaches the review' {
    $script:Hc.snap = New-RvSnap @(New-RvFolder @{ id = 'odd|id'; label = 'Odd'; folder_type = 'receiveonly'; ro_changed = [int64]1 })
    Invoke-HcMenuCommand 'review|M|odd|id'
}

# ------------------------------------------------------------------------------------------ security-2: hub address
Invoke-RvCheck 'rv hub: only Tailscale or loopback addresses' {
    foreach ($ok in @('100.64.0.1', '100.85.250.28', '100.127.255.254', 'fd7a:115c:a1e0::1', '127.0.0.1', '::1')) {
        Assert-Rv (Test-HcTailnetIp ([System.Net.IPAddress]::Parse($ok))) ('should pass: ' + $ok)
    }
    foreach ($bad in @('100.63.255.255', '100.128.0.1', '192.168.1.20', '10.0.0.5', '8.8.8.8', 'fd7a:115c:a1e1::1', 'fe80::1')) {
        Assert-Rv (-not (Test-HcTailnetIp ([System.Net.IPAddress]::Parse($bad)))) ('should fail: ' + $bad)
    }
}

Invoke-RvCheck 'rv hub: a non-Tailscale answer for the hub name is refused (no request is sent)' {
    $cfg = $RvCfg.Clone(); $cfg.hub = 'http://192.0.2.1:19183/'
    $t = Resolve-HcHubTarget $cfg -Fresh
    Assert-Rv (-not $t.ok) 'refused'
    Assert-Rv ($t.error -like '*192.0.2.1*not to a Tailscale address*') $t.error
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-HcHubHttp -Cfg $cfg -Method POST -Path 'api/agent/report' -Body ([byte[]]@(123, 125))
    Assert-RvEq $r.status 0 'no answer'
    Assert-Rv ($r.error -like '*Tailscale*') $r.error
    Assert-Rv ($sw.Elapsed.TotalSeconds -lt 3) 'no connection attempt (192.0.2.1 would time out)'
}

Invoke-RvCheck 'rv hub: pinned to the checked address, with the name as Host header' {
    $saved = $env:HOMECLOUD_TEST_LOCAL_TAILNET
    try {
        $env:HOMECLOUD_TEST_LOCAL_TAILNET = '1'
        $cfg = $RvCfg.Clone(); $cfg.hub = 'http://100.100.100.100:8790/'
        $t = Resolve-HcHubTarget $cfg -Fresh
        Assert-RvEq "$($t.ok)|$($t.base)|$($t.host)" 'True|http://100.100.100.100:8790/|100.100.100.100:8790' 'tailscale IP'
        # the short name gives no Tailscale address (e.g. the home router knows "asus"): client.json's server_fqdn
        $cfg2 = $RvCfg.Clone(); $cfg2.hub = 'http://rv-short.invalid:8790/'; $cfg2.server_fqdn = '100.100.100.101'
        $t = Resolve-HcHubTarget $cfg2 -Fresh
        Assert-RvEq "$($t.ok)|$($t.base)|$($t.host)" 'True|http://100.100.100.101:8790/|rv-short.invalid:8790' 'fqdn fallback'
        # Tailscale not connected on this PC: a 100.x address would go to the local router -> nothing is sent
        $env:HOMECLOUD_TEST_LOCAL_TAILNET = '0'
        $t = Resolve-HcHubTarget $cfg -Fresh
        Assert-Rv (-not $t.ok -and $t.error -like 'Tailscale is not connected on this PC*') $t.error
        $t = Resolve-HcHubTarget $RvCfg -Fresh
        Assert-Rv $t.ok 'a loopback test hub needs no Tailscale'
    } finally { $env:HOMECLOUD_TEST_LOCAL_TAILNET = $saved }
    $t = Resolve-HcHubTarget $RvCfg -Fresh
    Assert-RvEq "$($t.ok)|$($t.base)|$($t.host)" ('True|http://127.0.0.1:{0}/|localhost:{0}' -f $HubPort) 'localhost -> 127.0.0.1'
    $script:HcHubTarget = $null
    $r = Send-HcReview -Cfg $RvCfg -Folder 'host-check' -Result 'pending' -Files 0
    Assert-RvEq $r.status 200 'the fake hub answered'
}

# ------------------------------------------------------------------------------------------ ux-4: batch percent
Invoke-RvCheck 'rv batch percent: Get-HcBatchPct follows one batch (peak since nothing was pending)' {
    $pk = New-HcSampleMap
    Assert-RvEq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $true -Pending $true -Bytes 400 -Items 4) 0.0 'start'
    Assert-RvEq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $true -Pending $true -Bytes 100 -Items 1) 75.0 'three quarters'
    Assert-RvEq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $true -Pending $true -Bytes 500 -Items 2) 37.5 'a new file joins the batch (400 + 400)'
    Assert-Rv ($null -eq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $false -Pending $false -Bytes 0 -Items 0)) 'unknown keeps the batch'
    Assert-RvEq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $true -Pending $true -Bytes 1 -Items 1) 99.8 'floor, < 100 while pending'
    Assert-RvEq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $true -Pending $true -Bytes 0 -Items 1) 99.9 'items left only'
    Assert-RvEq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $true -Pending $false -Bytes 0 -Items 0) 100.0 'done'
    Assert-Rv (-not $pk.ContainsKey('up')) 'batch forgotten'
    Assert-RvEq (Get-HcBatchPct -Peaks $pk -Key 'up' -Known $true -Pending $true -Bytes 0 -Items 3) 0.0 'deletes only: items'
}

Invoke-RvCheck 'rv batch percent: tray and window show the batch, the report keeps the whole-folder H11 value' {
    $gb20 = [int64]20 * 1GB
    $f = New-RvFolder @{ server_global_bytes = $gb20; global_bytes = $gb20; server_completion = 97.5
        server_need_bytes = [int64](500MB); server_need_items = [int64]1 }
    $pk = New-HcSampleMap
    $p = New-HcProgress -Snap (New-RvSnap @($f)) -Peaks $pk
    Assert-RvEq $p.total.upload_pct 97.5 'H11 report value (whole folder)'
    Assert-RvEq $p.up_display_pct 0.0 'what the owner sees: nothing of this upload is done yet'
    Assert-RvEq $p.folders[0].up_display_pct 0.0 'folder row'
    $v = Get-HcTrayView -State 'syncing' -Detail 'x' -Progress $p -ServerConnected $true
    Assert-RvEq $v.icon 'up:0' 'ring'
    Assert-Rv ($v.tooltip -like '*- 0% -*') $v.tooltip
    $f2 = $f.Clone(); $f2.server_need_bytes = [int64](250MB)
    $p = New-HcProgress -Snap (New-RvSnap @($f2)) -Peaks $pk
    Assert-RvEq $p.total.upload_pct 98.7 'H11 report value'
    Assert-RvEq $p.up_display_pct 50.0 'batch half done'
    Assert-RvEq (Get-HcTrayView -State 'syncing' -Detail 'x' -Progress $p -ServerConnected $true).icon 'up:50' 'ring'
    # without -Peaks (the -Once look) everything stays the H11 value
    $p1 = New-HcProgress -Snap (New-RvSnap @($f2))
    Assert-RvEq "$($p1.up_display_pct)|$($p1.folders[0].up_display_pct)" '98.7|98.7' 'no peaks'
    $f3 = $f.Clone(); $f3.server_need_bytes = [int64]0; $f3.server_need_items = [int64]0
    $p = New-HcProgress -Snap (New-RvSnap @($f3)) -Peaks $pk
    Assert-RvEq "$($p.up_display_pct)|$($p.total.upload_pct)" '100|100' 'done'
    Assert-RvEq $pk.Count 0 'all batches forgotten'
}
