# Focused test of the agent 1.0.1 app installer (Sync-HcDesktopApp) against the live hub, in a throw-away folder.
# Nothing outside $T is written: LOCALAPPDATA, the shortcut folders and the agent home all point into $T.
param([string]$Agent = "$PSScriptRoot\..\server\templates\agent.ps1")
$ErrorActionPreference = 'Stop'
$T = Join-Path $PSScriptRoot ('_t\' + [guid]::NewGuid().ToString('N').Substring(0, 8))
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
$cfg = @{ hub = 'http://asus:8790/'; server_fqdn = 'asus.taila43958.ts.net' }
$p = Get-HcAppPaths
$want = 'http://asus.taila43958.ts.net:8790/'

'1 first install'
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq 'installed 2.0.0') 'result installed 2.0.0'
Assert-That (Test-Path -LiteralPath $p.Exe) 'Home Cloud.exe in place'
Assert-That ((Get-Content -LiteralPath $p.Marker -Raw) -match '1D3F970F') 'installed.json has the sha'
Assert-That (-not (Test-Path -LiteralPath $p.New) -and -not (Test-Path -LiteralPath $p.Old) -and -not (Test-Path -LiteralPath $p.Zip)) 'no leftovers'
$sh = New-Object -ComObject WScript.Shell
foreach ($d in 'desk', 'progs') {
    $l = $sh.CreateShortcut((Join-Path $T "$d\Home Cloud.lnk"))
    Assert-That ($l.TargetPath -eq $p.Exe -and $l.Arguments -eq "--hub $want") "$d shortcut -> app --hub $want"
}
Assert-That (-not (Test-Path -LiteralPath (Join-Path $T 'desk\Home Cloud.url'))) 'old Home Cloud.url removed'
Assert-That (Test-Path -LiteralPath (Join-Path $T 'desk\Other.url')) 'other .url kept'

'2 second look'
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq 'current 2.0.0') 'current'

'3 update when the marker differs'
[IO.File]::WriteAllText($p.Marker, '{"sha256":"' + ('0' * 64) + '"}')
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq 'updated 2.0.0') 'updated'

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
Assert-That ($r -like 'update to 2.0.0 waits*') 'waits while open'
Stop-Process -Id $proc.Id -Force; $proc.WaitForExit(5000) | Out-Null
Start-Sleep -Milliseconds 500
$r = Sync-HcDesktopApp $cfg; "  -> $r"
Assert-That ($r -eq 'updated 2.0.0') 'updated after it closed'
Assert-That ((Get-FileHash -LiteralPath $p.Exe).Hash -eq (Get-FileHash -LiteralPath $keep).Hash) 'real exe back'

'6 no package on the hub'
$r = Sync-HcDesktopApp $cfg -InfoPath 'web/dl/nope.json'; "  -> $r"
Assert-That ($r -like 'no app package on the hub*') 'quiet when missing'

'7 loop step and report field'
$script:HcAppStatus = ''
$r = Invoke-HcAppStep $cfg; "  -> $r"
Assert-That ($script:HcAppStatus -eq 'current 2.0.0') 'status kept for the report'
$r = Invoke-HcAppStep $null; "  -> $r"
Assert-That ($r -eq 'no client.json yet') 'no config'

'8 hub url'
Assert-That ((Get-HcAppHubUrl @{ hub = 'http://100.85.250.28:8790/'; server_fqdn = 'asus.taila43958.ts.net' }) -eq 'http://100.85.250.28:8790/') 'IP hub unchanged'
Assert-That ((Get-HcAppHubUrl @{ hub = 'http://asus.taila43958.ts.net:8790'; server_fqdn = '' }) -eq 'http://asus.taila43958.ts.net:8790/') 'FQDN hub kept, slash added'

"agent log:"; Get-Content -LiteralPath (Join-Path $T 'home\agent.log') | ForEach-Object { "  $_" }
Remove-Item -LiteralPath $T -Recurse -Force
"FAILS: $fails"
exit $fails
