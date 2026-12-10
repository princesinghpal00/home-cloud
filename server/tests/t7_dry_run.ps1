<#
    U7 dry run: offline checks of templates\join.ps1 and templates\leave.ps1 (dot-sourced with -Library, so nothing
    runs). Needs HUB_STAGING=1 and a test USERPROFILE (the wrapper tests\u7_dry_run.py sets both).
        powershell -NoProfile -ExecutionPolicy Bypass -File tests\t7_dry_run.ps1 -Work <empty temp folder>
    Prints "PASS <name>" / "FAIL <name> :: <why>" per check and "SUMMARY pass=N fail=M"; the exit code is M.
    Uses the real Syncthing binary only for the offline "generate" and "device-id" commands (no server is started).
#>
param(
    [Parameter(Mandatory = $true)][string]$Work,
    [string]$Syncthing = 'C:\Users\princ\ServerBuild\_bin\syncthing.exe'
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if ($env:HUB_STAGING -ne '1') { Write-Host 'FAIL setup :: HUB_STAGING must be 1'; exit 1 }
$here = Split-Path -Parent $PSCommandPath
$tpl = Join-Path (Split-Path -Parent $here) 'templates'
$joinPs1 = Join-Path $tpl 'join.ps1'
$leavePs1 = Join-Path $tpl 'leave.ps1'
$Work = [System.IO.Path]::GetFullPath($Work)
[void][System.IO.Directory]::CreateDirectory($Work)

. $joinPs1 -Library
. $leavePs1 -Library

$script:Pass = 0
$script:Fail = 0
function Test-Check {
    param([string]$Name, [scriptblock]$Body)
    try {
        & $Body
        Write-Host ('PASS ' + $Name)
        $script:Pass++
    } catch {
        $m = ($_.Exception.Message -replace '\s+', ' ')
        Write-Host ('FAIL ' + $Name + ' :: ' + $m + ' (line ' + $_.InvocationInfo.ScriptLineNumber + ')')
        $script:Fail++
    }
}
function Assert-Equal { param($Actual, $Expected, [string]$What) if (-not ($Actual -ceq $Expected)) { throw ('{0}: expected [{1}] got [{2}]' -f $What, $Expected, $Actual) } }
function Assert-True { param($Cond, [string]$What) if (-not $Cond) { throw $What } }
function New-FakeApp {
    param([string]$Root, [string]$Name, [string]$Kind)
    $d = Join-Path $Root $Name
    $files = @{ rt = @('app\oanda.py', 'app\account.py', 'app\supervisor.py'); hanko = @('app\hanko.py'); tvc = @('app\runner.py', 'app\layouts.py') }[$Kind]
    foreach ($f in $files) {
        $p = Join-Path $d $f
        [void][System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($p))
        [System.IO.File]::WriteAllText($p, '# fake')
    }
    return $d
}
function Get-Bytes { param([string]$Path) return [System.IO.File]::ReadAllBytes($Path) }
function Get-TemplateBytes { param([string]$Name) return [System.IO.File]::ReadAllBytes((Join-Path $tpl $Name)) }
$utf8 = New-Object System.Text.UTF8Encoding($false)
$localApps = Get-TemplateBytes 'stignore-apps.txt'
$localFiles = Get-TemplateBytes 'stignore-files.txt'
$shared = Get-TemplateBytes 'stglobalignore.txt'

# ---------------------------------------------------------------------------------------------------------------
Test-Check 'scripts parse and are pure ASCII' {
    foreach ($p in @($joinPs1, $leavePs1, $PSCommandPath)) {
        $errs = $null
        [void][System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$null, [ref]$errs)
        Assert-Equal @($errs).Count 0 ("parse errors in " + $p)
        $b = Get-Bytes $p
        Assert-Equal @($b | Where-Object { $_ -gt 127 }).Count 0 ("non-ASCII bytes in " + $p)
    }
    Assert-True (-not (Test-HcRendered)) 'the template must not look rendered'
}

Test-Check 'fingerprints (spec 6.2)' {
    $r = Join-Path $Work 'fp'
    Assert-Equal (Get-HcAppKind (New-FakeApp $r 'Reverse Trading' 'rt')) 'rt' 'rt'
    Assert-Equal (Get-HcAppKind (New-FakeApp $r 'Hankotrade App' 'hanko')) 'hanko' 'hanko'
    Assert-Equal (Get-HcAppKind (New-FakeApp $r 'Trading View Copy' 'tvc')) 'tvc' 'tvc'
    $both = New-FakeApp $r 'Both' 'rt'
    [System.IO.File]::WriteAllText((Join-Path $both 'app\hanko.py'), '#')
    Assert-Equal (Get-HcAppKind $both) 'hanko' 'rt files + hanko.py = Hankotrade'
    $half = Join-Path $r 'Half'
    [void][System.IO.Directory]::CreateDirectory((Join-Path $half 'app'))
    [System.IO.File]::WriteAllText((Join-Path $half 'app\oanda.py'), '#')
    Assert-Equal (Get-HcAppKind $half) '' 'incomplete rt fingerprint'
    Assert-Equal @(Get-HcAppsIn $r).Count 4 'apps in root'
}

Test-Check 'layout: typed path wins (created when missing)' {
    $p = Join-Path $Work 'typed\My Apps'
    $l = Find-HcLayout -Typed $p -Desktop (Join-Path $Work 'typed\Desktop') -UserProfile (Join-Path $Work 'typed')
    Assert-Equal $l.root $p 'root'
    Assert-True $l.created 'created'
    Assert-Equal $l.source 'typed' 'source'
    Assert-Equal $l.rt_mode 'missing' 'rt'
}

Test-Check 'layout: the candidate with the most apps wins' {
    $prof = Join-Path $Work 'cand'
    $desk = Join-Path $prof 'Desktop'
    [void](New-FakeApp (Join-Path $desk 'APPLICATIONS') 'Hankotrade App' 'hanko')
    [void](New-FakeApp (Join-Path $desk 'APPLICATIONS') 'Reverse Trading' 'rt')
    [void](New-FakeApp (Join-Path $prof 'APPLICATIONS') 'Trading View Copy' 'tvc')
    $l = Find-HcLayout -Typed '' -Desktop $desk -UserProfile $prof
    Assert-Equal $l.root (Join-Path $desk 'APPLICATIONS') 'root'
    Assert-Equal $l.source 'candidate' 'source'
    Assert-Equal $l.rt_mode 'inside' 'rt mode'
    Assert-Equal @($l.apps).Count 2 'apps'
    Assert-Equal @($l.extra.Keys).Count 0 'no extras (the TVC copy is not under Desktop/Documents)'
}

Test-Check 'layout: 3-level search, then extras from Desktop/Documents' {
    $prof = Join-Path $Work 'search'
    $desk = Join-Path $prof 'Desktop'
    [void][System.IO.Directory]::CreateDirectory($desk)
    $proj = Join-Path $prof 'Documents\Work\Projects'
    [void](New-FakeApp $proj 'Hankotrade App' 'hanko')
    [void](New-FakeApp $proj 'Reverse Trading' 'rt')
    [void](New-FakeApp (Join-Path $desk 'Old') 'Trading View Copy' 'tvc')
    [void](New-FakeApp (Join-Path $prof 'AppData\Local') 'Hidden Hanko' 'hanko')
    $l = Find-HcLayout -Typed '' -Desktop $desk -UserProfile $prof
    Assert-Equal $l.root $proj 'root'
    Assert-Equal $l.source 'search' 'source'
    Assert-Equal ((@($l.extra.Keys)) -join ',') 'app-trading-view-copy' 'extras'
    Assert-Equal $l.extra['app-trading-view-copy'] (Join-Path $desk 'Old\Trading View Copy') 'extra path'
}

Test-Check 'layout: nothing found creates Desktop\APPLICATIONS' {
    $prof = Join-Path $Work 'empty'
    $desk = Join-Path $prof 'Desktop'
    [void][System.IO.Directory]::CreateDirectory($desk)
    $l = Find-HcLayout -Typed '' -Desktop $desk -UserProfile $prof
    Assert-Equal $l.root (Join-Path $desk 'APPLICATIONS') 'root'
    Assert-True $l.created 'created'
    Assert-Equal $l.source 'new' 'source'
}

Test-Check 'layout: RT separate (Desktop\Reverse Trading APp\Reverse Trading)' {
    $prof = Join-Path $Work 'rtsep'
    $desk = Join-Path $prof 'Desktop'
    [void](New-FakeApp (Join-Path $desk 'APPLICATIONS') 'Hankotrade App' 'hanko')
    $rt = New-FakeApp (Join-Path $desk 'Reverse Trading APp') 'Reverse Trading' 'rt'
    $l = Find-HcLayout -Typed '' -Desktop $desk -UserProfile $prof
    Assert-Equal $l.rt_mode 'separate' 'rt mode'
    Assert-Equal $l.rt_path $rt 'rt path'
}

Test-Check 'layout: RT junction inside APPLICATIONS is separate (its target is synced)' {
    $prof = Join-Path $Work 'rtjunc'
    $desk = Join-Path $prof 'Desktop'
    $root = Join-Path $desk 'APPLICATIONS'
    [void](New-FakeApp $root 'Hankotrade App' 'hanko')
    $real = New-FakeApp (Join-Path $prof 'Code') 'Reverse Trading' 'rt'
    $j = Join-Path $root 'Reverse Trading'
    $o = & cmd.exe /c ('mklink /J "{0}" "{1}"' -f $j, $real)
    Assert-True (Test-HcIsReparse $j) ('junction not created: ' + $o)
    $l = Find-HcLayout -Typed '' -Desktop $desk -UserProfile $prof
    Assert-Equal $l.rt_mode 'separate' 'rt mode'
    Assert-Equal $l.rt_path $real 'rt path = junction target'
    [System.IO.Directory]::Delete($j)
}

Test-Check 'ignore files: fresh folder gets the exact template bytes' {
    $f = Join-Path $Work 'ign\fresh folder'
    $r = Write-HcFolderIgnores -Folder $f -Local $localApps -Shared $shared
    Assert-True $r.changed 'changed'
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stignore')) $localApps) '.stignore bytes'
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stglobalignore')) $shared) '.stglobalignore bytes'
    $r2 = Write-HcFolderIgnores -Folder $f -Local $localApps -Shared $shared
    Assert-True (-not $r2.changed) 'second run changes nothing'
    $b = Get-Bytes (Join-Path $f '.stignore')
    Assert-True ($b[0] -ne 0xEF) 'no BOM'
    Assert-True (@($b | Where-Object { $_ -eq 13 }).Count -eq 0) 'LF only'
}

Test-Check 'ignore files: /Reverse Trading as the first line' {
    $f = Join-Path $Work 'ign\rt first'
    [void](Write-HcFolderIgnores -Folder $f -Local $localApps -Shared $shared -FirstLines @('/Reverse Trading'))
    [byte[]]$want = $utf8.GetBytes("/Reverse Trading`n") + $localApps
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stignore')) $want) 'prefixed bytes'
    [void](Write-HcFolderIgnores -Folder $f -Local $localApps -Shared $shared)
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stignore')) $localApps) 'our own older file is rewritten, not migrated'
    Assert-True (-not (Test-Path (Join-Path $f '.stignore.before-hub'))) 'no backup of our own file'
}

Test-Check 'ignore files: a foreign .stignore is kept aside and its extra lines move to .stglobalignore' {
    $f = Join-Path $Work 'ign\foreign'
    [void][System.IO.Directory]::CreateDirectory($f)
    $old = [byte[]](0xEF, 0xBB, 0xBF) + [System.Text.Encoding]::ASCII.GetBytes("// my rules`r`ndata`r`n*.bak`r`n#include .stglobalignore`r`n/build`r`n(?d)*.tmp`r`n")
    [System.IO.File]::WriteAllBytes((Join-Path $f '.stignore'), $old)
    $r = Write-HcFolderIgnores -Folder $f -Local $localFiles -Shared $shared
    Assert-Equal ([System.IO.Path]::GetFileName($r.renamed)) '.stignore.before-hub' 'backup name'
    Assert-True (Test-HcBytesEqual (Get-Bytes $r.renamed) $old) 'backup keeps the old bytes'
    Assert-Equal (@($r.migrated) -join '|') 'data|*.bak|/build' 'migrated lines'
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stignore')) $localFiles) 'new .stignore'
    [byte[]]$g = $shared + $utf8.GetBytes("data`n*.bak`n/build`n")
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stglobalignore')) $g) '.stglobalignore = template + migrated'
    [System.IO.File]::WriteAllBytes((Join-Path $f '.stignore'), [System.Text.Encoding]::ASCII.GetBytes("*.bak`n/other`n"))
    $r2 = Write-HcFolderIgnores -Folder $f -Local $localFiles -Shared $shared
    Assert-Equal ([System.IO.Path]::GetFileName($r2.renamed)) '.stignore.before-hub.1' 'second backup name'
    Assert-Equal (@($r2.migrated) -join '|') '/other' 'only new lines are added'
}

Test-Check 'ignore files: an older hub file with only mandatory rules is rewritten without a backup' {
    $f = Join-Path $Work 'ign\older files'
    [void][System.IO.Directory]::CreateDirectory($f)
    [System.IO.File]::WriteAllBytes((Join-Path $f '.stignore'), [System.Text.Encoding]::ASCII.GetBytes("(?d)*.tmp`r`n.git`r`n#include .stglobalignore`r`n"))
    $r = Write-HcFolderIgnores -Folder $f -Local $localFiles -Shared $shared
    Assert-True $r.changed 'changed'
    Assert-Equal $r.renamed '' 'no backup'
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stignore')) $localFiles) 'rewritten'
    Assert-Equal @(Get-ChildItem -LiteralPath $f -Force -Filter '.stignore.before-hub*').Count 0 'no backup file'
}

Test-Check 'ignore files: an existing .stglobalignore (synced extras) is kept' {
    $f = Join-Path $Work 'ign\shared kept'
    [void][System.IO.Directory]::CreateDirectory($f)
    [byte[]]$mine = $shared + $utf8.GetBytes("/big videos`n")
    [System.IO.File]::WriteAllBytes((Join-Path $f '.stglobalignore'), $mine)
    [void](Write-HcFolderIgnores -Folder $f -Local $localFiles -Shared $shared)
    Assert-True (Test-HcBytesEqual (Get-Bytes (Join-Path $f '.stglobalignore')) $mine) 'kept'
}

Test-Check 'CLAUDE.md gets @SERVER-APPS.md once' {
    $d = Join-Path $Work 'claude md'
    [void][System.IO.Directory]::CreateDirectory($d)
    Assert-Equal (Add-HcClaudeMd $d) 'created' 'first'
    Assert-Equal ([System.IO.File]::ReadAllText((Join-Path $d 'CLAUDE.md'))) "@SERVER-APPS.md`n" 'content'
    Assert-Equal (Add-HcClaudeMd $d) 'present' 'second'
    $d2 = Join-Path $Work 'claude md 2'
    [void][System.IO.Directory]::CreateDirectory($d2)
    [System.IO.File]::WriteAllText((Join-Path $d2 'CLAUDE.md'), '# my notes')
    Assert-Equal (Add-HcClaudeMd $d2) 'appended' 'append'
    Assert-Equal ([System.IO.File]::ReadAllText((Join-Path $d2 'CLAUDE.md'))) "# my notes`n@SERVER-APPS.md`n" 'appended content'
}

$script:GenHome = Join-Path $Work 'st home'
Test-Check 'syncthing generate + device-id (the join commands, offline)' {
    Assert-True ([System.IO.File]::Exists($Syncthing)) ('missing ' + $Syncthing)
    $g = Invoke-HcExe -Exe $Syncthing -Arguments ('generate --home="{0}" --gui-user=hub --gui-password={1} --no-port-probing' -f $script:GenHome, (New-HcRandom 24)) -TimeoutS 120
    Assert-Equal $g.code 0 ('generate: ' + $g.err)
    $di = Invoke-HcExe -Exe $Syncthing -Arguments ('device-id --home="{0}"' -f $script:GenHome) -TimeoutS 60
    $script:SelfId = Get-HcDeviceIdFromText $di.out
    Assert-True ($script:SelfId -match '^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$') ('device id: ' + $di.out)
}

Test-Check 'config.xml: spec 3.1 options, GUI, API key' {
    $cfg = Join-Path $script:GenHome 'config.xml'
    $doc = Read-HcXml $cfg
    Set-HcStOptions -Doc $doc -Gui '127.0.0.1:18386' -Listen 'tcp://127.0.0.1:18002' -ApiKey 'K1234567890123456789012345678901'
    Save-HcXml $doc $cfg
    $b = Get-Bytes $cfg
    Assert-True ($b[0] -eq 0x3C) 'no BOM / no declaration'
    $text = $utf8.GetString($b)
    Assert-True ($text.Contains("`r`n") -and -not ($text -match "[^`r]`n")) 'CRLF'
    $x = Read-HcXml $cfg
    $o = $x.configuration.options
    Assert-Equal @($o.SelectNodes('listenAddress')).Count 1 'one listen address'
    Assert-Equal $o.listenAddress 'tcp://127.0.0.1:18002' 'listen'
    foreach ($k in @('globalAnnounceEnabled', 'localAnnounceEnabled', 'relaysEnabled', 'natEnabled', 'crashReportingEnabled', 'startBrowser', 'announceLANAddresses')) {
        Assert-Equal ([string]$o.$k) 'false' $k
    }
    Assert-Equal ([string]$o.urAccepted) '-1' 'urAccepted'
    Assert-Equal ([string]$o.autoUpgradeIntervalH) '0' 'autoUpgradeIntervalH'
    Assert-Equal ([string]$o.stunKeepaliveStartS) '0' 'stunKeepaliveStartS'
    Assert-Equal ([string]$o.setLowPriority) 'true' 'setLowPriority'
    Assert-Equal ([string]$o.maxSendKbps) '4000' 'maxSendKbps'
    Assert-Equal ([string]$o.maxRecvKbps) '4000' 'maxRecvKbps'
    Assert-Equal ([string]$o.limitBandwidthInLan) 'true' 'limitBandwidthInLan'
    Assert-Equal ([string]$o.reconnectionIntervalS) '10' 'reconnectionIntervalS'
    Assert-Equal ([string]$o.minHomeDiskFree.'#text') '5' 'minHomeDiskFree'
    Assert-Equal ([string]$o.minHomeDiskFree.unit) '%' 'minHomeDiskFree unit'
    Assert-Equal ([string]$x.configuration.gui.address) '127.0.0.1:18386' 'gui'
    Assert-Equal ([string]$x.configuration.gui.apikey) 'K1234567890123456789012345678901' 'apikey'
    Assert-Equal ([string]$x.configuration.gui.tls) 'false' 'tls'
    Assert-Equal ([string]$x.configuration.gui.user) 'hub' 'gui user kept'
    Assert-Equal (Get-HcXmlGui $x) '127.0.0.1:18386' 'Get-HcXmlGui'
}

Test-Check 'config.xml: asus + folders (trashcan 30 days), stale ones dropped' {
    $cfg = Join-Path $script:GenHome 'config.xml'
    $srv = 'AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH'
    $folders = @(@{ id = 'apps'; label = 'Apps'; path = 'C:\x y\APPLICATIONS'; type = 'sendreceive' },
                 @{ id = 'files'; label = 'Files'; path = 'C:\x y\Cloud'; type = 'receiveonly' })
    $doc = Read-HcXml $cfg
    Set-HcStDevicesFolders -Doc $doc -SelfId $script:SelfId -ServerId $srv -ServerName 'asus' -Addresses @('tcp://127.0.0.1:18001', 'tcp://asus.x.ts.net:22000') -Folders $folders
    Save-HcXml $doc $cfg
    $x = Read-HcXml $cfg
    $devs = @($x.SelectNodes('/configuration/device'))
    Assert-Equal $devs.Count 2 'devices'
    $a = $x.SelectSingleNode("/configuration/device[@id='$srv']")
    Assert-Equal $a.name 'asus' 'name'
    Assert-Equal (@($a.SelectNodes('address') | ForEach-Object { $_.InnerText }) -join ',') 'tcp://127.0.0.1:18001,tcp://asus.x.ts.net:22000' 'addresses'
    Assert-Equal ([string]$a.autoAcceptFolders) 'false' 'autoAcceptFolders'
    $fs = @($x.SelectNodes('/configuration/folder'))
    Assert-Equal $fs.Count 2 'folders'
    $f = $x.SelectSingleNode("/configuration/folder[@id='files']")
    Assert-Equal $f.type 'receiveonly' 'type'
    Assert-Equal $f.path 'C:\x y\Cloud' 'path'
    Assert-Equal $f.fsWatcherDelayS '2' 'fsWatcherDelayS'
    Assert-Equal $f.rescanIntervalS '3600' 'rescanIntervalS'
    Assert-Equal $f.versioning.type 'trashcan' 'versioning'
    Assert-Equal $f.versioning.param.val '30' 'cleanoutDays'
    Assert-Equal ([string]$f.maxConflicts) '10' 'maxConflicts'
    Assert-Equal ([string]$f.minDiskFree.'#text') '5' 'minDiskFree'
    Assert-Equal ([string]$f.junctionsAsDirs) 'false' 'junctionsAsDirs'
    Assert-Equal ([string]$f.caseSensitiveFS) 'false' 'caseSensitiveFS'
    Assert-Equal (@($f.SelectNodes('device') | ForEach-Object { $_.id }) -join ',') ($script:SelfId + ',' + $srv) 'folder devices'
    # a re-join with another server id and fewer folders
    $srv2 = 'ZZZZZZZ-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH'
    $doc = Read-HcXml $cfg
    Set-HcStDevicesFolders -Doc $doc -SelfId $script:SelfId -ServerId $srv2 -ServerName 'asus' -Addresses @('tcp://127.0.0.1:18001') -Folders @($folders[1])
    Save-HcXml $doc $cfg
    $x = Read-HcXml $cfg
    Assert-Equal (@($x.SelectNodes('/configuration/device') | ForEach-Object { $_.id }) -join ',') ($script:SelfId + ',' + $srv2) 'old asus id dropped'
    Assert-Equal (@($x.SelectNodes('/configuration/folder') | ForEach-Object { $_.id }) -join ',') 'files' 'stale folder dropped'
    Assert-Equal @($x.SelectNodes('/configuration/defaults/folder')).Count 1 'defaults untouched'
}

Test-Check 'client.json: H1 shape, UTF-8 without BOM, readable by the agent' {
    $pair = [pscustomobject]@{ server_name = 'asus'; server_fqdn = 'asus.taila43958.ts.net'; server_device_id = 'AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH' }
    $folders = @{ apps = ''; files = 'C:\Users\x\Cloud'; rt = ''; extra = [ordered]@{} }
    $text = New-HcClientJson -Name 'home-pc' -Pair $pair -Hub 'http://127.0.0.1:18895/' -FilesRoot 'C:\Users\x\Cloud' -AppsRoot '' -Folders $folders -SelfId 'SELF' -Gui '127.0.0.1:18386' -AgentVersion '1.0.0'
    $p = Join-Path $Work 'client test\client.json'
    Write-HcText -Path $p -Text $text
    Assert-True ((Get-Bytes $p)[0] -eq 0x7B) 'no BOM'
    $c = ConvertFrom-Json ([System.IO.File]::ReadAllText($p))
    $keys = @($c.PSObject.Properties.Name) -join ','
    Assert-Equal $keys 'schema,name,server,server_fqdn,hub,files_root,apps_root,folders,device_id,server_device_id,gui,agent_version' 'keys'
    Assert-Equal $c.schema 1 'schema'
    Assert-True ($null -eq $c.apps_root) 'apps_root null without Apps'
    Assert-True ($null -eq $c.folders.apps -and $null -eq $c.folders.rt) 'folders.apps/rt null'
    Assert-Equal $c.folders.files 'C:\Users\x\Cloud' 'folders.files'
    Assert-Equal (@($c.folders.extra.PSObject.Properties).Count) 0 'extra {}'
    $agent = Join-Path $tpl 'agent.ps1'
    $cmd = ". '{0}' -Library; `$c = Read-HcClientConfig '{1}'; (`$c.folder_ids -join ',') + '|' + `$c.gui_base + '|' + `$c.hub" -f $agent, $p
    $out = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command $cmd
    Assert-Equal ([string]($out | Select-Object -Last 1)) 'files|http://127.0.0.1:18386|http://127.0.0.1:18895/' 'agent reads it'
}

Test-Check 'progress: percent, bar, texts (H11)' {
    Assert-Equal (Get-HcPct 0 0 0) 100.0 'nothing needed'
    Assert-Equal (Get-HcPct 250 1000 3) 75.0 '75'
    Assert-Equal (Get-HcPct 1 100000000 1) 99.9 'never 100 while something is left'
    Assert-Equal (Get-HcPct 5 0 1) 0.0 'unknown total'
    Assert-Equal (Format-HcBar 57.1 30) ('[' + ('#' * 17) + ('.' * 13) + ']') 'bar 57.1'
    Assert-Equal (Format-HcBar 99.9 30) ('[' + ('#' * 29) + '.]') 'bar 99.9 is not full'
    Assert-Equal (Format-HcBar 100 10) '[##########]' 'bar 100'
    Assert-Equal (Format-HcLeft 12 38000000 15) '12 files, 38 MB left, ~15 s' 'left'
    Assert-Equal (Format-HcLeft 1 1500 $null -Estimating) '1 file, 1.5 KB left, estimating...' 'estimating'
    Assert-Equal (Format-HcLeft 0 0) 'Up to date' 'up to date'
    Assert-Equal (Format-HcEta 4000) '67 min' 'eta min'
    Assert-Equal (Format-HcEta 7200) '2.0 h' 'eta h'
    $line = Format-HcProgressLine -Label 'Upload to asus' -Pct 72.4 -Items 12 -Bytes 38000000 -EtaS 15
    Assert-Equal $line ('Upload to asus   [' + ('#' * 21) + ('.' * 9) + ']  72.4%  12 files, 38 MB left, ~15 s') 'line'
}

Test-Check 'progress: 60 s rate window and time left' {
    $s = New-Object System.Collections.ArrayList
    $r = Add-HcSample -Samples $s -T 0 -Up 1000 -Down 0
    Assert-True ($null -eq $r.up_rate) 'one sample: unknown'
    $r = Add-HcSample -Samples $s -T 3 -Up 900 -Down 0
    Assert-True ($null -eq $r.up_eta) 'under 5 s: estimating'
    $r = Add-HcSample -Samples $s -T 10 -Up 500 -Down 0
    Assert-Equal $r.up_rate ([int64]50) 'rate'
    Assert-Equal $r.up_eta ([int64]10) 'eta'
    $r = Add-HcSample -Samples $s -T 100 -Up 400 -Down 0
    Assert-Equal $s.Count 1 'old samples dropped'
}

Test-Check 'refusal: CLAUDECODE or a claude.exe parent' {
    Assert-Equal (Test-HcUnderClaude -Ancestors @('explorer.exe', 'powershell.exe') -ClaudeCode '') '' 'normal window'
    Assert-True ((Test-HcUnderClaude -Ancestors @('explorer.exe') -ClaudeCode '1') -match 'CLAUDECODE') 'CLAUDECODE'
    Assert-True ((Test-HcUnderClaude -Ancestors @('cmd.exe', 'Claude.exe', 'explorer.exe') -ClaudeCode '') -match 'claude\.exe') 'claude.exe parent'
    Assert-True (@(Get-HcAncestorNames).Count -ge 1) 'ancestors readable'
    Assert-Equal (Test-HcElevated) $false 'not elevated'
}

Test-Check 'staging guards: live ports, real profile folders' {
    Assert-True ((Test-HcStagingServer '127.0.0.1:8790') -match 'live port') '8790'
    Assert-True ((Test-HcStagingServer '127.0.0.1:8770') -match 'live port') '8770'
    Assert-True ((Test-HcStagingServer 'asus:18895') -match '127.0.0.1') 'asus host'
    Assert-Equal (Test-HcStagingServer '127.0.0.1:18895') '' 'test port'
    Assert-Equal (Test-HcStagingPaths @($Work, (Join-Path $Work 'x'))) '' 'work folder is fine'
    $realDesk = [Environment]::GetFolderPath('Desktop')
    Assert-True ((Test-HcStagingPaths @($Work, (Join-Path $realDesk 'APPLICATIONS'))) -match 'live folder') 'real Desktop refused'
    $real = Get-HcRealProfile
    Assert-True ((Test-HcStagingPaths @((Join-Path $real 'HomeCloudAgent'))) -match 'live folder') 'real HomeCloudAgent refused'
    Assert-True ((Test-HcStagingPaths @((Join-Path $real 'Cloud'))) -match 'live folder') 'real Cloud refused'
    $saved = $env:USERPROFILE
    try {
        $env:USERPROFILE = $real
        Assert-True ((Test-HcStagingPaths @($Work)) -match 'test USERPROFILE') 'real USERPROFILE refused'
    } finally { $env:USERPROFILE = $saved }
    Assert-Equal (Resolve-HcServer -Param 'http://127.0.0.1:18895/' -Rendered 'asus:8790') '127.0.0.1:18895' 'param wins'
    Assert-Equal (Resolve-HcServer -Param '' -Rendered 'asus:8790') 'asus:8790' 'rendered'
    Assert-Equal (Resolve-HcServer -Param 'not a server' -Rendered '') '' 'bad'
    Assert-True ((Get-HcDesktop) -like ($env:USERPROFILE + '*')) 'staging Desktop is under the test profile'
    Assert-True ((Get-HcStartup) -like ($env:APPDATA + '*')) 'staging Startup is under the test APPDATA'
}

Test-Check 'old engines: /api/status decides' {
    Assert-True (Test-HcEngineStatus '{"mirror":{"on":true},"ok":true}') 'standalone engine'
    Assert-True (Test-HcEngineStatus '{"mirror":null,"client_mode":false}') 'client_mode false = still an engine'
    Assert-True (-not (Test-HcEngineStatus '{"mirror":{},"client_mode":true}')) 'client mode'
    Assert-True (-not (Test-HcEngineStatus '{"ok":true}')) 'no mirror'
    Assert-True (-not (Test-HcEngineStatus 'not json')) 'garbage'
    $saved = $env:HOMECLOUD_TEST_ENGINE_PORTS
    try {
        $env:HOMECLOUD_TEST_ENGINE_PORTS = ''
        Assert-Equal (Get-HcEnginePorts).Count 0 'staging without the hook: no engine check'
        $env:HOMECLOUD_TEST_ENGINE_PORTS = 'rt=18896;hanko=18897;bad=x'
        $m = Get-HcEnginePorts
        Assert-Equal $m['rt'] 18896 'rt'
        Assert-Equal $m.Count 2 'map'
    } finally { $env:HOMECLOUD_TEST_ENGINE_PORTS = $saved }
}

Test-Check 'answers from HOMECLOUD_TEST_ANSWERS (no prompts in tests)' {
    $saved = $env:HOMECLOUD_TEST_ANSWERS
    try {
        $env:HOMECLOUD_TEST_ANSWERS = 'apps=s; files=M;x=Q'
        Assert-Equal (Get-HcAnswer -Key 'apps' -Prompt '?' -Allowed @('S', 'M')) 'S' 'apps'
        Assert-Equal (Get-HcAnswer -Key 'files' -Prompt '?' -Allowed @('S', 'M')) 'M' 'files'
        Assert-Equal (Get-HcAnswer -Key 'x' -Prompt '?' -Allowed @('S', 'M')) '' 'not allowed'
        Assert-Equal (Get-HcAnswer -Key 'engines' -Prompt '?' -Allowed @('Y', 'N') -Default 'Y') 'Y' 'default'
    } finally { $env:HOMECLOUD_TEST_ANSWERS = $saved }
}

Test-Check 'small helpers' {
    Assert-Equal (Get-HcDeviceIdFromText "INFO x`nAAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH`n") 'AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH' 'device id'
    Assert-Equal (Get-HcDeviceIdFromText 'nothing') '' 'no id'
    $p = 'C:\Users\Zo' + [char]0xEB + '\Desktop\APPLICATIONS'
    Assert-Equal (ConvertFrom-HcB64 ([Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($p)))) $p 'base64 path (UTF-8)'
    Assert-Equal (ConvertFrom-HcB64 '__HC_APPS_PATH_B64__') '' 'unrendered'
    Assert-Equal (Get-HcSlug 'Trading View Copy!') 'trading-view-copy' 'slug'
    Assert-True ((New-HcRandom 32) -match '^[A-Za-z0-9]{32}$') 'random key'
    Assert-True (Test-HcInside 'C:\A\b\c' 'c:\a') 'inside'
    Assert-True (-not (Test-HcInside 'C:\AB' 'C:\A')) 'not inside'
    $l = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Parse('127.0.0.1'), 18899)
    $l.Start()
    try { Assert-True (-not (Test-HcPortFree 18899)) 'busy port' } finally { $l.Stop() }
    Assert-True (Test-HcPortFree 18899) 'free port'
    $g = Select-HcGuiAddress '127.0.0.1:9999'
    Assert-True ($g -match '^127\.0\.0\.1:(\d+)$' -and [int]$Matches[1] -ge 8384 -and [int]$Matches[1] -le 8399) ('gui in range: ' + $g)
}

Test-Check 'first sync settled (spec 3.6 review trigger)' {
    $f = @{ ok = $true; remote = 'valid'; state = 'idle'; down_items = 0; pull_errors = 0; global_files = 10 }
    Assert-True (Test-HcFolderSettled -F $f -Connected $true -ServerGlobalFiles 10) 'settled'
    Assert-True (-not (Test-HcFolderSettled -F $f -Connected $false)) 'not connected'
    Assert-True (-not (Test-HcFolderSettled -F $f -Connected $true -ServerGlobalFiles 11)) 'index incomplete'
    $f.state = 'syncing'
    Assert-True (-not (Test-HcFolderSettled -F $f -Connected $true)) 'syncing'
    $f.state = 'idle'; $f.remote = 'unknown'
    Assert-True (-not (Test-HcFolderSettled -F $f -Connected $true)) 'remote unknown'
}

Test-Check 'agent start command' {
    $def = Join-Path $env:USERPROFILE 'HomeCloudAgent'
    $c = Get-HcAgentCommand -Dir $def
    Assert-True ($c.exe -like '*wscript.exe') 'default home uses agent.vbs'
    Assert-Equal $c.args ('"' + (Join-Path $def 'agent.vbs') + '"') 'vbs path'
    $c = Get-HcAgentCommand -Dir 'C:\x y\Agent' -NoTray
    Assert-True ($c.exe -like '*powershell.exe') 'other home uses powershell'
    Assert-Equal $c.args '-NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File "C:\x y\Agent\agent.ps1" -ClientHome "C:\x y\Agent" -NoTray' 'args'
}

Test-Check 'leave.ps1 helpers' {
    Assert-Equal (Resolve-HlHome -Param 'C:\a b\Agent\' -ScriptDir '') 'C:\a b\Agent' 'param'
    $d = Join-Path $Work 'leave home'
    [void][System.IO.Directory]::CreateDirectory($d)
    [System.IO.File]::WriteAllText((Join-Path $d 'client.json'), '{}')
    Assert-Equal (Resolve-HlHome -Param '' -ScriptDir $d) $d 'script folder with client.json'
    Assert-Equal (Resolve-HlHome -Param '' -ScriptDir (Join-Path $Work 'nothing')) (Join-Path $env:USERPROFILE 'HomeCloudAgent') 'default'
    Assert-True ((Test-HlStagingHub 'http://127.0.0.1:8790/') -match 'live port') 'live port'
    Assert-True ((Test-HlStagingHub 'http://asus:18895/') -match '127.0.0.1') 'asus'
    Assert-Equal (Test-HlStagingHub 'http://127.0.0.1:18895/') '' 'test hub'
    Assert-Equal (Get-HlAgentPid $d) 0 'no state.json'
}

Write-Host ('SUMMARY pass={0} fail={1}' -f $script:Pass, $script:Fail)
exit $script:Fail
