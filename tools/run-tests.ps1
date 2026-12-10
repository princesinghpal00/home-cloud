# Runs Home Cloud's test suites from this repository (server\tests) in a staging environment:
# HUB_STAGING=1 and LOCALAPPDATA/APPDATA/TEMP/TMP inside <repo>\_tmp\env (never the real profile's app folders).
# The suites start their own test hubs, fake Syncthings and (for some) the real Syncthing on test ports
# 18000-18999 and 19100-19449, never the live ports (8384, 8770-8799, 9770-9799, 22000).
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\run-tests.ps1 -Pattern "u12_*.py" [-TempProfile]
# Suites: u4_*.py u5_test_*.py u6_*.py u7_*.py u10_test_*.py u11_*.py u12_*.py u13_test_*.py u16_*.py u17_*.py
# u18_*.py. -TempProfile also points USERPROFILE/HOME into _tmp\env\up (u12, u16 and u17 run that way).
# Run one suite at a time: several suites share ports and the staging agent mutex.
# The real-Syncthing suites need C:\Users\princ\ServerBuild\_bin\syncthing.exe (v2.1.7); they skip without it.
param([string]$Pattern = "u18_*.py", [string]$Name = "", [switch]$TempProfile)
$repo = Split-Path -Parent $PSScriptRoot
$server = Join-Path $repo "server"
$envRoot = Join-Path $repo "_tmp\env"
foreach ($d in "lad", "ad", "t", "up") { New-Item -ItemType Directory -Force (Join-Path $envRoot $d) | Out-Null }
$logs = Join-Path $repo "_tmp\logs"
New-Item -ItemType Directory -Force $logs | Out-Null
if (-not $Name) { $Name = ($Pattern -replace '[^A-Za-z0-9_]', '') }
$py = "C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
$env:HUB_STAGING = "1"
$env:LOCALAPPDATA = Join-Path $envRoot "lad"
$env:APPDATA = Join-Path $envRoot "ad"
$env:TEMP = Join-Path $envRoot "t"
$env:TMP = Join-Path $envRoot "t"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONIOENCODING = "utf-8"
if ($TempProfile) {
    $env:USERPROFILE = Join-Path $envRoot "up"
    $env:HOME = Join-Path $envRoot "up"
}
Remove-Item Env:CLAUDECODE -ErrorAction SilentlyContinue
Set-Location $server
$log = Join-Path $logs "$Name.txt"
Set-Content -Path $log -Value ("pattern=" + $Pattern) -Encoding ascii
cmd /c "`"$py`" -m unittest discover -s tests -p `"$Pattern`" -v >> `"$log`" 2>&1"
$rc = $LASTEXITCODE
Add-Content -Path $log -Value ("exit=" + $rc) -Encoding ascii
Get-Content $log -Tail 25
exit $rc
