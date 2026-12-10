# U13: the live agent 1.0.2 "send-rt-book" test (simple\agent\test-rt-book.ps1) adapted to the U13 agent 2.0.0. It
# NEVER reads a real Reverse Trading folder: it builds a FAKE one (fake data) inside $T, points the apps root and the
# (staging) Desktop at $T, and sends to a LOCAL test hub on a U13 port (u13_support.CloudFakeHub, the live hub's
# api/agent/rtbook checks), which stores what it got under $Store. Run by u13_test_live_ports.py.
param([string]$Agent, [int]$Port, [string]$DeviceId, [string]$Store, [string]$TmpRoot)
$ErrorActionPreference = 'Stop'
if ($env:HUB_STAGING -ne '1') { 'FAILS: refusing to run outside staging (HUB_STAGING=1)'; exit 99 }
$T = Join-Path $TmpRoot ('rtbook ' + [guid]::NewGuid().ToString('N').Substring(0, 8))
foreach ($d in 'home', 'apps', 'desk') { [void](New-Item -ItemType Directory -Force (Join-Path $T $d)) }
$env:HOMECLOUD_TEST_DESKTOP = Join-Path $T 'desk'          # Find-HcRtFolders looks at the staging Desktop only
. $Agent -Library -ClientHome (Join-Path $T 'home')
Initialize-HcPaths (Join-Path $T 'home')
$script:Hc = @{ engines = @(); cfg = $null }
$fails = 0
function Assert-That([bool]$Ok, [string]$What) { if ($Ok) { "  ok   $What" } else { "  FAIL $What"; $script:fails++ } }
function Write-Fake([string]$Rel, [string]$Text) {
    $f = Join-Path $T $Rel
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($f))
    [IO.File]::WriteAllText($f, $Text, (New-Object Text.UTF8Encoding($false)))
    return $f
}

# a fake Reverse Trading folder one level down in the apps root (as live: APPLICATIONS\Reverse Trading)
$rt = 'apps\Reverse Trading'
[void](Write-Fake "$rt\app\account.py" '# fake')
$acct = Write-Fake "$rt\data\account.json" '{"fake": true, "balance": 1000}'
[void](Write-Fake "$rt\data\mirror.json" '{"fake": "mirror"}')
[void](Write-Fake "$rt\data\config.json" '{"FAKE-NOT-SENT": "config"}')
[void](Write-Fake "$rt\data\news_cache.json" '{"n": 1}')
[void](Write-Fake "$rt\data\supervisor.json" '{"s": 1}')
[void](Write-Fake "$rt\data\account.before-restore.json" '{"b": 1}')
[void](Write-Fake "$rt\data\broker_token.json" '{"FAKE-NOT-SENT": "token"}')
[void](Write-Fake "$rt\data\engine.log" 'log line')
[void](Write-Fake "$rt\data\notes\day1.md" 'note one')
[void](Write-Fake "$rt\data\notes\my password.txt" 'FAKE-NOT-SENT')
[void](Write-Fake "$rt\data\notes\bad;name.md" 'not a safe name')
[void](Write-Fake "$rt\data\drawings\eurusd.json" '{"lines": []}')
[void](Write-Fake "$rt\data\drawings\apikey-backup.json" '{"FAKE-NOT-SENT": 1}')
# an older second copy on the (staging) Desktop: found, but the newest account.json wins
$old = 'desk\Reverse Trading old'
[void](Write-Fake "$old\app\account.py" '# fake')
$oldAcct = Write-Fake "$old\data\account.json" '{"fake": "older"}'
[IO.File]::SetLastWriteTimeUtc($oldAcct, [DateTime]::UtcNow.AddDays(-3))
# a folder that is not Reverse Trading
[void](Write-Fake 'apps\Other App\data\account.json' '{}')

$cfg = @{ hub = ('http://127.0.0.1:{0}/' -f $Port); server_fqdn = 'asus.example.ts.net'; device_id = $DeviceId; apps_root = (Join-Path $T 'apps') }
$script:Hc.cfg = $cfg

'1 find the Reverse Trading folders'
$found = Find-HcRtFolders $cfg
"  found: $($found -join ' | ')"
Assert-That ($found -contains (Join-Path $T $rt)) 'finds the RT folder one level down in the apps root'
Assert-That ($found -contains (Join-Path $T $old)) 'finds the one on the Desktop'
Assert-That ($found.Count -eq 2) 'nothing else'
Assert-That (@($found | Where-Object { -not $_.StartsWith($T, [StringComparison]::OrdinalIgnoreCase) }).Count -eq 0) 'only folders of this test (never a real one)'

'2 send the book (the hub action, through the whitelist)'
$r = Invoke-HcAction -Action @{ id = 'a1'; action = 'send-rt-book'; args = @{} }
"  -> ok=$($r.ok) $($r.output)"
Assert-That ([bool]$r.ok) 'upload ok'
Assert-That ($r.output -like ('sent 4 files * from ' + (Join-Path $T $rt) + ';*')) 'four files from the newest folder'
$dir = Get-ChildItem -LiteralPath $Store -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$names = @(Get-ChildItem -LiteralPath $dir.FullName -Recurse -File | ForEach-Object { $_.FullName.Substring($dir.FullName.Length + 1).Replace('\', '/') } | Sort-Object)
"  stored: $($names -join ', ')"
Assert-That (($names -join ',') -eq 'account.json,drawings/eurusd.json,mirror.json,notes/day1.md') 'only the book files'
Assert-That (-not ($names | Where-Object { $_ -match '(?i)config\.json|\.log$|^news|supervisor|token|password|apikey|before-restore|;' })) 'no config.json / logs / news / supervisor / secrets / unsafe names'
Assert-That ((Get-FileHash -LiteralPath (Join-Path $dir.FullName 'account.json')).Hash -eq (Get-FileHash -LiteralPath $acct).Hash) 'account.json identical'
$sent = Get-ChildItem -LiteralPath $Store -Recurse -File | Where-Object { (Get-Content -LiteralPath $_.FullName -Raw) -match 'FAKE-NOT-SENT' }
Assert-That (@($sent).Count -eq 0) 'nothing marked FAKE-NOT-SENT reached the hub'

'3 a device the hub does not know'
$cfg2 = @{ hub = $cfg.hub; device_id = ('ZZZZZZZ-' * 7) + 'ZZZZZZZ'; apps_root = $cfg.apps_root }
$r = Send-HcRtBook -Cfg $cfg2; "  -> ok=$($r.ok) $($r.output)"
Assert-That (-not $r.ok -and $r.output -like 'upload failed: HTTP 403*') 'refused (403)'

'4 no Reverse Trading folder'
$cfg3 = @{ hub = $cfg.hub; device_id = $DeviceId; apps_root = (Join-Path $T 'home') }
$env:HOMECLOUD_TEST_DESKTOP = Join-Path $T 'home'
$r = Send-HcRtBook -Cfg $cfg3; "  -> ok=$($r.ok) $($r.output)"
Assert-That (-not $r.ok -and $r.output -like 'no Reverse Trading folder*') 'says so, sends nothing'
$env:HOMECLOUD_TEST_DESKTOP = Join-Path $T 'desk'

'5 a book larger than 3.5 MB is not sent'
$before = @(Get-ChildItem -LiteralPath $Store -Directory).Count
[IO.File]::WriteAllBytes((Join-Path $T "$rt\data\big.json"), (New-Object byte[] 3600000))
$r = Send-HcRtBook -Cfg $cfg; "  -> ok=$($r.ok) $($r.output)"
Assert-That (-not $r.ok -and $r.output -like '*larger than 3.5 MB*nothing sent') 'refused before sending'
Assert-That (@(Get-ChildItem -LiteralPath $Store -Directory).Count -eq $before) 'the hub got nothing'

'6 the fake folder is unchanged (read-only)'
Assert-That ((Get-Content -LiteralPath (Join-Path $T "$rt\data\config.json") -Raw) -match 'FAKE-NOT-SENT') 'config.json untouched'
Assert-That (@(Get-ChildItem -LiteralPath (Join-Path $T "$rt\data") -Recurse -File).Count -eq 14) 'no file added or removed'

Remove-Item -LiteralPath $T -Recurse -Force
"FAILS: $fails"
exit $fails
