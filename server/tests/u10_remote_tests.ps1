<#
    U10 remote access tests (agent 2.0.12): the agent's own checks for the hub's remote actions fs-list / fs-read /
    fs-write / fs-delete / run / review - allowed cases work, refused cases (secrets, trading apps, Syncthing files,
    system folders, odd paths, switches off) are refused by the agent itself. Also the review staying in the tray
    once it was due (desktop-galdt6a). Prints one JSON line per check. Driven by u10_test_remote.py.
    Run only with HUB_STAGING=1, HOMECLOUD_TEST_RECYCLE and a temp USERPROFILE/LOCALAPPDATA/APPDATA/TEMP.
#>
param([string]$AgentPath, [string]$WorkDir)
$ErrorActionPreference = 'Stop'
if ($env:HUB_STAGING -ne '1') { throw 'run with HUB_STAGING=1' }
if (-not $env:HOMECLOUD_TEST_RECYCLE) { throw 'set HOMECLOUD_TEST_RECYCLE' }
$U10Home = Join-Path $WorkDir 'HomeCloudAgent'
New-Item -ItemType Directory -Force $U10Home | Out-Null
. $AgentPath -Library -ClientHome $U10Home
$script:Hc = @{ remote_ok = $true; run_jobs = (New-Object System.Collections.Generic.List[object]); action_cache = [ordered]@{}
    cfg = $null; ro_seen = @{} }

function Write-U10Result {
    param([string]$Name, [bool]$Ok, [string]$Detail = '')
    $o = [ordered]@{ name = $Name; ok = $Ok; detail = $Detail }
    [Console]::Out.WriteLine((ConvertTo-Json -InputObject $o -Compress))
}
function Invoke-U10Check {
    param([string]$Name, [scriptblock]$Body)
    try { & $Body | Out-Null; Write-U10Result $Name $true }
    catch { Write-U10Result $Name $false ($_.Exception.Message + ' @ ' + $_.InvocationInfo.PositionMessage) }
}
function Assert-U10 {
    param($Condition, [string]$Message)
    if (-not $Condition) { throw ('assert failed: ' + $Message) }
}
function Invoke-U10Remote {
    param([string]$Name, $A)
    return Invoke-HcRemoteAction -Name $Name -A $A
}
function Wait-U10Job {
    param($Job, [int]$Seconds)
    $t0 = [DateTime]::UtcNow
    while (-not $Job.result -and ([DateTime]::UtcNow - $t0).TotalSeconds -lt $Seconds) { Step-HcRunJobs; Start-Sleep -Milliseconds 200 }
    return $Job.result
}

$w = Join-Path $WorkDir 'work'
New-Item -ItemType Directory -Force $w | Out-Null
$bin = $env:HOMECLOUD_TEST_RECYCLE

Invoke-U10Check 'remote: whitelist has the new actions' {
    foreach ($n in @('review', 'fs-list', 'fs-read', 'fs-write', 'fs-delete', 'run')) {
        Assert-U10 ($script:HcAllowedActions -contains $n) "missing $n"
    }
    Assert-U10 (-not (Invoke-HcAction -Action @{ action = 'format-c'; args = @{} }).ok) 'unknown action refused'
}

Invoke-U10Check 'remote: write a new file, then replace it (old copy to the Recycle Bin)' {
    $r = Invoke-U10Remote 'fs-write' @{ path = "$w\a.txt"; content = 'hello'; encoding = 'text' }
    Assert-U10 ($r.ok -and [IO.File]::ReadAllText("$w\a.txt") -eq 'hello') ('write new: ' + $r.output)
    $r = Invoke-U10Remote 'fs-write' @{ path = "$w\a.txt"; content = 'v2'; encoding = 'text' }
    Assert-U10 ($r.ok -and [IO.File]::ReadAllText("$w\a.txt") -eq 'v2') ('replace: ' + $r.output)
    Assert-U10 (@(Get-ChildItem $bin).Count -eq 1) 'old version in the bin'
    $r = Invoke-U10Remote 'fs-write' @{ path = "$w\b.bin"; content = 'AAEC/w=='; encoding = 'base64' }
    Assert-U10 ($r.ok -and [IO.File]::ReadAllBytes("$w\b.bin").Length -eq 4) 'base64 write'
}

Invoke-U10Check 'remote: read text and binary, list a folder' {
    $j = (Invoke-U10Remote 'fs-read' @{ path = "$w\a.txt" }).output | ConvertFrom-Json
    Assert-U10 ($j.content -eq 'v2' -and $j.encoding -eq 'text') 'text read'
    $j = (Invoke-U10Remote 'fs-read' @{ path = "$w\b.bin" }).output | ConvertFrom-Json
    Assert-U10 ($j.encoding -eq 'base64' -and $j.content -eq 'AAEC/w==') 'binary read'
    $j = (Invoke-U10Remote 'fs-read' @{ path = "$w\a.txt"; max_bytes = 1 }).output | ConvertFrom-Json
    Assert-U10 ($j.content -eq 'v') 'max_bytes'
    $r = Invoke-U10Remote 'fs-list' @{ path = $w }
    Assert-U10 ($r.ok -and $r.output -match 'a\.txt' -and $r.output -match 'b\.bin') $r.output
}

Invoke-U10Check 'remote: delete goes to the Recycle Bin' {
    $r = Invoke-U10Remote 'fs-delete' @{ path = "$w\b.bin" }
    Assert-U10 ($r.ok -and -not (Test-Path "$w\b.bin")) $r.output
    Assert-U10 (@(Get-ChildItem $bin).Count -eq 2) 'in the bin'
}

New-Item -ItemType Directory -Force "$w\data", "$w\Reverse Trading", "$w\HankotradeApp", "$w\.stfolder", "$w\.ssh" | Out-Null
Set-Content "$w\data\x.json" '{}'; Set-Content "$w\.env" 'A=1'; Set-Content "$w\Reverse Trading\app.py" 'x'
Set-Content "$w\hanko.json" '{}'; Set-Content "$w\.stignore" 'x'; Set-Content "$w\my.pem" 'x'

Invoke-U10Check 'remote: refused paths (secrets, trading, Syncthing, system, odd paths)' {
    $cases = @(
        @('fs-read', "$w\data\x.json", 'data folder'), @('fs-read', "$w\.env", '.env'), @('fs-read', "$w\hanko.json", 'hanko.json'),
        @('fs-read', "$w\my.pem", 'pem key'), @('fs-list', "$w\.ssh", '.ssh'), @('fs-list', "$w\.stfolder", '.stfolder'),
        @('fs-write', "$w\.stignore", '.stignore'), @('fs-delete', "$w\.stignore", '.stignore delete'),
        @('fs-read', "$w\x.sync-conflict~syncthing~tmp", '~syncthing~'), @('fs-write', "$w\.stkeep", '.stkeep'),
        @('fs-write', "$w\Reverse Trading\app.py", 'trading write'), @('fs-delete', "$w\Reverse Trading", 'trading delete'),
        @('fs-read', "$w\HankotradeApp\x.py", 'Hankotrade'),
        @('fs-read', "$U10Home\client.json", 'agent home'), @('fs-read', '\\server\share\x', 'UNC'),
        @('fs-read', "$w\a.txt:secret", 'ADS'), @('fs-read', "$w\..\x", 'dotdot'), @('fs-delete', 'C:\Users', 'top-level delete'),
        @('fs-delete', 'C:\', 'drive delete'), @('fs-write', "$env:windir\x.txt", 'Windows write'),
        @('fs-write', "$env:ProgramFiles\x.txt", 'Program Files write'), @('fs-read', 'relative\x', 'relative'),
        @('fs-read', "$w\*.txt", 'wildcard'))
    $bad = @()
    foreach ($c in $cases) {
        $r = Invoke-U10Remote $c[0] @{ path = $c[1]; content = 'x' }
        if ($r.ok) { $bad += $c[2] }
    }
    Assert-U10 ($bad.Count -eq 0) ('not refused: ' + ($bad -join ', '))
    Assert-U10 ([IO.File]::ReadAllText("$w\.stignore").Trim() -eq 'x') '.stignore untouched'
    Assert-U10 (Test-Path "$w\Reverse Trading\app.py") 'trading file untouched'
}

Invoke-U10Check 'remote: reading trading code is allowed; listings mark protected items' {
    Assert-U10 ((Invoke-U10Remote 'fs-read' @{ path = "$w\Reverse Trading\app.py" }).ok) 'read trading code'
    $r = Invoke-U10Remote 'fs-list' @{ path = $w }
    Assert-U10 ($r.output -match 'data\\  \(protected\)' -and $r.output -match '\.env  \(protected\)') $r.output
}

Invoke-U10Check 'remote: a junction on the way is refused' {
    cmd /c mklink /J "$w\jx" "$w\data" | Out-Null
    Assert-U10 (-not (Invoke-U10Remote 'fs-list' @{ path = "$w\jx" }).ok) 'junction'
}

Invoke-U10Check 'remote: switched off on the hub or by the PC file -> refused' {
    $script:Hc.remote_ok = $false
    Assert-U10 (-not (Invoke-U10Remote 'fs-list' @{ path = $w }).ok) 'hub switch'
    Assert-U10 (-not (Invoke-U10Remote 'run' @{ command = 'Get-Date'; timeout_s = 5 }).ok) 'hub switch run'
    $script:Hc.remote_ok = $true
    Set-Content (Join-Path $U10Home 'remote-access-off') ''
    Assert-U10 (-not (Invoke-U10Remote 'fs-read' @{ path = "$w\a.txt" }).ok) 'PC off-file'
    Remove-Item (Join-Path $U10Home 'remote-access-off')
    Assert-U10 ((Invoke-U10Remote 'fs-list' @{ path = $w }).ok) 'back on'
}

Invoke-U10Check 'remote: run refuses trading / secret / Syncthing commands' {
    $bad = @()
    foreach ($c in @('Get-Content C:\x\data\config.json', 'Stop-Process -Name python; cd "C:\Reverse Trading"',
            'Remove-Item .stfolder', 'echo $env:OANDA_TOKEN', 'Get-Content hanko.json', 'python -m app.supervisor stop',
            'Stop-Process -Name syncthing')) {
        if ((Invoke-U10Remote 'run' @{ command = $c; timeout_s = 10 }).ok) { $bad += $c }
    }
    Assert-U10 ($bad.Count -eq 0) ('not refused: ' + ($bad -join ' | '))
}

Invoke-U10Check 'remote: run returns exit code and output' {
    $r = Invoke-U10Remote 'run' @{ command = 'Write-Output "hi there"; exit 3'; timeout_s = 30 }
    Assert-U10 ($r.ok -and $r.job) 'started'
    $res = Wait-U10Job $r.job 40
    Assert-U10 ($res -and $res.output -match 'exit code 3' -and $res.output -match 'hi there' -and -not $res.ok) ([string]$res.output)
    $r = Invoke-U10Remote 'run' @{ command = 'Write-Output ok'; timeout_s = 30 }
    $res = Wait-U10Job $r.job 40
    Assert-U10 ($res.ok -and $res.output -match 'exit code 0') ([string]$res.output)
}

Invoke-U10Check 'remote: run is stopped at its timeout and leaves no temp files' {
    $r = Invoke-U10Remote 'run' @{ command = 'Start-Sleep 60'; timeout_s = 2 }
    $res = Wait-U10Job $r.job 25
    Assert-U10 ($res -and $res.output -match 'timeout' -and -not $res.ok) ([string]$res.output)
    Assert-U10 (@(Get-ChildItem (Join-Path $U10Home 'remote-run') -File).Count -eq 0) 'temp files removed'
}

Invoke-U10Check 'review: bad choice / folder refused' {
    Assert-U10 (-not (Invoke-HcActionReview -Cfg $null -A @{ folder = 'files'; choice = 'both' }).ok) 'choice'
    Assert-U10 (-not (Invoke-HcActionReview -Cfg $null -A @{ folder = '..\x'; choice = 'keep-mine' }).ok) 'folder'
}

Invoke-U10Check 'review: stays in the tray once due while the connection is down (desktop-galdt6a)' {
    $f = @{ id = 'files'; label = 'Files'; folder_type = 'receiveonly'; ro_changed = 1; paused = $false; error = ''
        need_files = 0; pull_errors = 0; state = 'idle' }
    $snap = @{ running = $true; rest_error = ''; folders = @($f); connected = $false }
    $script:Hc.ro_seen = @{}
    Assert-U10 (@(Get-HcRoReview $snap).Count -eq 0) 'not shown before it was ever due (not settled)'
    $script:Hc.ro_seen['files'] = $true                  # it was due once (settled, connected)
    $r = @(Get-HcRoReview $snap)
    Assert-U10 ($r.Count -eq 1 -and $r[0].id -eq 'files') 'kept while not connected'
    $f.need_files = 3
    Assert-U10 (@(Get-HcRoReview $snap).Count -eq 0) 'hidden while files still arrive'
    $f.need_files = 0; $f.ro_changed = 0
    Assert-U10 (@(Get-HcRoReview $snap).Count -eq 0) 'clean folder: nothing'
    Assert-U10 (-not $script:Hc.ro_seen.ContainsKey('files')) 'forgotten once clean'
}

Invoke-U10Check 'pull order: Apps (and rt) take the smallest files first; Files untouched; hourly' {
    $script:U10Patches = New-Object System.Collections.Generic.List[string]
    $script:U10Folders = @(@{ id = 'apps'; order = 'random' }, @{ id = 'files'; order = 'random' }, @{ id = 'rt'; order = 'smallestFirst' })
    function Invoke-HcSt { param($Cfg, [string]$Path, [string]$Method = 'GET', $BodyObject, [int]$TimeoutMs = 0)
        if ($Method -eq 'PATCH') { $script:U10Patches.Add($Path + '=' + $BodyObject['order']); return @{ ok = $true; status = 200; data = @{} } }
        return @{ ok = $true; status = 200; data = $script:U10Folders } }
    $script:Hc.order_next = $null
    Step-HcPullOrder -Cfg $null
    Assert-U10 (($script:U10Patches -join ',') -eq '/rest/config/folders/apps=smallestFirst') ($script:U10Patches -join ',')
    Step-HcPullOrder -Cfg $null                                  # not again within the hour
    Assert-U10 ($script:U10Patches.Count -eq 1) 'hourly'
    Remove-Item Function:\Invoke-HcSt
}