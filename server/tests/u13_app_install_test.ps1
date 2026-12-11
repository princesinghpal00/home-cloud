# U13: the live agent 1.0.1 app-installer test (simple\agent\test-app-install.ps1) adapted to the U13 agent 2.0.0 and
# to a LOCAL test hub on a U13 port (never the live hub). Run by u13_test_live_ports.py, which starts the fake hub
# (u13_support.CloudFakeHub: web/dl/app.json, web/dl/HomeCloud.zip, web/dl/install.ps1) and passes its port.
# Nothing outside $T is written: LOCALAPPDATA, the shortcut folders and the agent home all point into $T.
param([string]$Agent, [int]$Port, [string]$Sha, [string]$Version = '2.0.0', [string]$TmpRoot)
$ErrorActionPreference = 'Stop'
if ($env:HUB_STAGING -ne '1') { 'FAILS: refusing to run outside staging (HUB_STAGING=1)'; exit 99 }
$T = Join-Path $TmpRoot ('appinst ' + [guid]::NewGuid().ToString('N').Substring(0, 8))
foreach ($d in 'lad', 'desk', 'progs', 'home') { [void](New-Item -ItemType Directory -Force (Join-Path $T $d)) }
$env:LOCALAPPDATA = Join-Path $T 'lad'
. $Agent -Library -ClientHome (Join-Path $T 'home')
Initialize-HcPaths (Join-Path $T 'home')
$script:HcAppShortcutDirs = @((Join-Path $T 'desk'), (Join-Path $T 'progs'))
$script:HcAppNoStart = $true
$fails = 0
function Assert-That([bool]$Ok, [string]$What) { if ($Ok) { "  ok   $What" } else { "  FAIL $What"; $script:fails++ } }

[IO.File]::WriteAllText((Join-Path $T 'desk\Home Cloud.url'), "[InternetShortcut]`r`nURL=http://asus:8790/`r`n")
[IO.File]::WriteAllText((Join-Path $T 'desk\Other.url'), "[InternetShortcut]`r`nURL=http://example.invalid/`r`n")
# "localhost" is a single-label name like "asus": the shortcuts get the MagicDNS name (as live: asus -> asus.<tailnet>)
$cfg = @{ hub = ('http://localhost:{0}/' -f $Port); server_fqdn = 'asus.example.ts.net' }
$p = Get-HcAppPaths
$want = 'http://asus.example.ts.net:{0}/' -f $Port
Assert-That ($p.Root -eq (Join-Path $T 'lad\Programs\Home Cloud')) 'installs into LOCALAPPDATA\Programs\Home Cloud'

'1 first install'
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq "installed $Version") "result installed $Version"
Assert-That (Test-Path -LiteralPath $p.Exe) 'Home Cloud.exe in place'
Assert-That ((Get-Content -LiteralPath $p.Marker -Raw) -match $Sha.Substring(0, 8)) 'installed.json has the sha'
Assert-That (-not (Test-Path -LiteralPath $p.New) -and -not (Test-Path -LiteralPath $p.Old) -and -not (Test-Path -LiteralPath $p.Zip)) 'no leftovers'
$sh = New-Object -ComObject WScript.Shell
foreach ($d in 'desk\HOME CLOUD DESKTOP', 'progs') {
    $l = $sh.CreateShortcut((Join-Path $T "$d\Home Cloud.lnk"))
    Assert-That ($l.TargetPath -eq $p.Exe -and $l.Arguments -eq "--hub $want") "$d shortcut -> app --hub $want"
}
Assert-That (-not (Test-Path -LiteralPath (Join-Path $T 'desk\Home Cloud.url'))) 'old Home Cloud.url removed'
Assert-That (Test-Path -LiteralPath (Join-Path $T 'desk\Other.url')) 'other .url kept'

'2 second look'
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq "current $Version") 'current'

'3 update when the marker differs'
[IO.File]::WriteAllText($p.Marker, '{"sha256":"' + ('0' * 64) + '"}')
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq "updated $Version") 'updated'

'4 damaged download changes nothing'
[IO.File]::WriteAllText($p.Marker, '{"sha256":"' + ('0' * 64) + '"}')
$before = (Get-Item -LiteralPath $p.Exe).LastWriteTimeUtc
$r = Sync-HcDesktopApp $cfg -ZipPath 'web/dl/install.ps1'; "  -> $r"
Assert-That ($r -like 'download damaged*') 'refused as damaged'
Assert-That ((Test-Path -LiteralPath $p.Exe) -and (Get-Item -LiteralPath $p.Exe).LastWriteTimeUtc -eq $before) 'app untouched'

'5 an open app is never replaced'
$fake = Join-Path $p.App 'Home Cloud.exe'
$keep = Join-Path $T 'real.exe'
Copy-Item -LiteralPath $fake -Destination $keep
Copy-Item -LiteralPath "$env:SystemRoot\System32\PING.EXE" -Destination $fake -Force
$proc = Start-Process -FilePath $fake -ArgumentList '-n', '40', '127.0.0.1' -WindowStyle Hidden -PassThru
Start-Sleep -Milliseconds 800
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -like "update to $Version waits*") 'waits while open'
Assert-That (-not $proc.HasExited) 'the open app was not closed'
Stop-Process -Id $proc.Id -Force; $proc.WaitForExit(5000) | Out-Null
Start-Sleep -Milliseconds 500
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq "updated $Version") 'updated after it closed'
Assert-That ((Get-FileHash -LiteralPath $p.Exe).Hash -eq (Get-FileHash -LiteralPath $keep).Hash) 'real exe back'

'6 no package on the hub'
$r = Sync-HcDesktopApp $cfg -InfoPath 'web/dl/nope.json'; "  -> $r"
Assert-That ($r -like 'no app package on the hub*') 'quiet when missing'

'7 loop step and report field'
$script:HcAppStatus = ''
$r = Invoke-HcAppStep $cfg; "  -> $r"
Assert-That ($script:HcAppStatus -eq "current $Version") 'status kept for the report'
$r = Invoke-HcAppStep $null; "  -> $r"
Assert-That ($r -eq 'no client.json yet') 'no config'

'8 hub url'
Assert-That ((Get-HcAppHubUrl @{ hub = 'http://100.85.250.28:8790/'; server_fqdn = 'asus.taila43958.ts.net' }) -eq 'http://100.85.250.28:8790/') 'IP hub unchanged'
Assert-That ((Get-HcAppHubUrl @{ hub = 'http://asus.taila43958.ts.net:8790'; server_fqdn = '' }) -eq 'http://asus.taila43958.ts.net:8790/') 'FQDN hub kept, slash added'
Assert-That ((Get-HcAppHubUrl @{ hub = 'http://asus:8790/'; server_fqdn = 'asus.taila43958.ts.net' }) -eq 'http://asus.taila43958.ts.net:8790/') 'single-label hub -> MagicDNS name'

"agent log:"; Get-Content -LiteralPath (Join-Path $T 'home\agent.log') | ForEach-Object { "  $_" }
Remove-Item -LiteralPath $T -Recurse -Force
"FAILS: $fails"
exit $fails
