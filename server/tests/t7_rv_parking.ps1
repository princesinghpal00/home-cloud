<#
    Review fix money-8 (root fix): the join parks the OLD trading apps' autostarts and the agent puts them back once
    the guarded code runs in client mode. Dot-sources templates\join.ps1 -Library (and templates\agent.ps1 -Library for
    -Scenario restore). Driven by tests\u7_rv_parking.py.
        -Scenario setup      makes the Startup entries (.lnk through WScript.Shell, in the test Startup folder only)
        -Scenario park       runs Disable-HcAppAutostarts; prints "RESULT <json>"
        -Scenario clientjson prints "RESULT <client.json text>" of New-HcClientJson -Parked (the last park result)
        -Scenario restore    runs the agent's Restore-HcAppAutostarts for -AppsRoot; prints "RESULT <json>"
        -Scenario leave      runs leave.ps1's Show-HlParked (lists, changes nothing); prints "RESULT <json>"
    Needs HUB_STAGING=1, a test USERPROFILE / LOCALAPPDATA / APPDATA / TEMP, HOMECLOUD_TEST_TASKS_FILE (fake scheduled
    tasks: the real ScheduledTasks cmdlets are never called) and -Startup (a test folder, never the real Startup).
#>
param(
    [Parameter(Mandatory = $true)][string]$Scenario,
    [Parameter(Mandatory = $true)][string]$Startup,
    [string]$AppsRoot = '',
    [string]$AgentHome = ''
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if ($env:HUB_STAGING -ne '1') { Write-Host 'FAIL setup :: HUB_STAGING must be 1'; exit 1 }
$realProfile = [Environment]::GetFolderPath('UserProfile')
if ([System.IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\') -ieq $realProfile.TrimEnd('\')) { Write-Host 'FAIL setup :: USERPROFILE is the real profile'; exit 1 }
$Startup = [System.IO.Path]::GetFullPath($Startup)
if ($Startup.StartsWith($realProfile.TrimEnd('\') + '\AppData', [System.StringComparison]::OrdinalIgnoreCase)) { Write-Host 'FAIL setup :: -Startup is the real one'; exit 1 }
foreach ($n in @('Get-ScheduledTask', 'Disable-ScheduledTask', 'Enable-ScheduledTask')) {
    # belt and braces: should staging ever reach a ScheduledTasks cmdlet, it fails here instead of changing a real task
    Set-Item -Path ('function:global:' + $n) -Value ([scriptblock]::Create("throw 'test: the real $n was called'"))
}
$here = Split-Path -Parent $PSCommandPath
$templates = Join-Path (Split-Path -Parent $here) 'templates'
[void][System.IO.Directory]::CreateDirectory($Startup)

if ($Scenario -eq 'leave') {
    . (Join-Path $templates 'leave.ps1') -Library
    $n = Show-HlParked -UserProfile $env:USERPROFILE -Startup $Startup
    Write-Host ('RESULT ' + (ConvertTo-Json -InputObject ([ordered]@{ listed = [int]$n }) -Compress))
    exit 0
}

if ($Scenario -eq 'restore') {
    . (Join-Path $templates 'agent.ps1') -Library -ClientHome $AgentHome
    $cfg = @{ folder_paths = @{ apps = $AppsRoot }; apps_root = $AppsRoot; parked = @{ tasks = @(); startup = @() } }
    $r = Restore-HcAppAutostarts -Cfg $cfg -UserProfile $env:USERPROFILE -Startup $Startup
    Write-Host ('RESULT ' + (ConvertTo-Json -InputObject ([ordered]@{ result = $r.result; detail = $r.detail
        tasks = [string[]]@($r.tasks); startup = [string[]]@($r.startup) }) -Compress -Depth 5))
    exit 0
}

. (Join-Path $templates 'join.ps1') -Library

if ($Scenario -eq 'setup') {
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    # name says nothing; the shortcut's working folder names Reverse Trading
    New-HcLnk -Path (Join-Path $Startup 'Start trading.lnk') -Target $ps -Arguments '-File start.ps1' -WorkDir 'C:\Apps\Reverse Trading'
    # Home Cloud's own shortcut is never touched, even when its arguments mention an app
    New-HcLnk -Path (Join-Path $Startup 'Home Cloud.lnk') -Target $ps -Arguments '-File "C:\x\Reverse Trading\agent.ps1"' -WorkDir 'C:\x'
    # Trading View Copy never trades: left alone
    New-HcLnk -Path (Join-Path $Startup 'Trading View Copy.lnk') -Target $ps -Arguments '-File start.ps1' -WorkDir 'C:\APPLICATIONS\Trading View Copy'
    New-HcLnk -Path (Join-Path $Startup 'Notepad.lnk') -Target $ps -Arguments '' -WorkDir 'C:\Windows'
    [System.IO.File]::WriteAllText((Join-Path $Startup 'hanko.bat'), "@echo off`r`ncd /d ""C:\APPLICATIONS\Hankotrade App""`r`ncall start.bat`r`n")
    [System.IO.File]::WriteAllText((Join-Path $Startup 'notes.txt'), "Reverse Trading starts at boot`r`n")
    Write-Host 'RESULT {"ok": true}'
    exit 0
}

$script:HcLogPath = Join-Path $env:TEMP 'join-test.log'
if ($Scenario -eq 'park' -or $Scenario -eq 'clientjson') {
    $r = Disable-HcAppAutostarts -Startup $Startup -UserProfile $env:USERPROFILE
    if ($Scenario -eq 'park') {
        Write-Host ('RESULT ' + (ConvertTo-Json -InputObject ([ordered]@{ tasks = [string[]]@($r.tasks)
            startup = [string[]]@($r.startup); failed = [string[]]@($r.failed) }) -Compress -Depth 5))
        exit 0
    }
    $folders = @{ apps = 'C:\Apps'; files = 'C:\Cloud'; rt = ''; extra = [ordered]@{} }
    $pair = [pscustomobject]@{ server_name = 'asus'; server_fqdn = 'asus.example.ts.net'; server_device_id = 'SRV' }
    $none = New-HcClientJson -Name 'home-pc' -Pair $pair -Hub 'http://asus.example.ts.net:8790/' -FilesRoot 'C:\Cloud' -AppsRoot 'C:\Apps' -Folders $folders -SelfId 'SELF' -Gui '127.0.0.1:8384' -AgentVersion '1.0.0' -Parked @{ tasks = @(); startup = @() }
    $cj = New-HcClientJson -Name 'home-pc' -Pair $pair -Hub 'http://asus.example.ts.net:8790/' -FilesRoot 'C:\Cloud' -AppsRoot 'C:\Apps' -Folders $folders -SelfId 'SELF' -Gui '127.0.0.1:8384' -AgentVersion '1.0.0' -Parked $r
    Write-Host ('NONE ' + (($none | ConvertFrom-Json) | ConvertTo-Json -Compress -Depth 6))
    Write-Host ('RESULT ' + (($cj | ConvertFrom-Json) | ConvertTo-Json -Compress -Depth 6))
    exit 0
}
Write-Host ('FAIL setup :: unknown scenario ' + $Scenario)
exit 1
