<#
    Review fixes money-1 / windows-1 / install-1 / money-6 (old engines found by their PORT on every join), security-2
    (server name must be a Tailscale address), windows-5 (OneDrive pin of everything). Dot-sources templates\join.ps1
    -Library. Driven by tests\u7_rv_engines.py, which starts and removes the fake engines.
        -Scenario unit      offline checks; prints "PASS <name>" / "FAIL <name> :: <why>" and "SUMMARY pass=N fail=M"
        -Scenario apps|search|nofolder|declined|stubborn
                            runs the engine step against the fake engine(s) of HOMECLOUD_TEST_ENGINE_PORTS and prints one
                            line "RESULT <json>"
    Needs HUB_STAGING=1 and a test USERPROFILE / LOCALAPPDATA / APPDATA / TEMP.
#>
param(
    [Parameter(Mandatory = $true)][string]$Scenario,
    [Parameter(Mandatory = $true)][string]$Work,
    [string]$AppsRoot = ''
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if ($env:HUB_STAGING -ne '1') { Write-Host 'FAIL setup :: HUB_STAGING must be 1'; exit 1 }
$here = Split-Path -Parent $PSCommandPath
$joinPs1 = Join-Path (Split-Path -Parent $here) 'templates\join.ps1'
$Work = [System.IO.Path]::GetFullPath($Work)
[void][System.IO.Directory]::CreateDirectory($Work)

. $joinPs1 -Library

# the fake supervisor restarts its server after 2 s: 3 s of quiet proves the engine stays down
$script:HcEngineWaitS = 6
$script:HcEngineSettleS = 3

if ($Scenario -ne 'unit') {
    if ($Scenario -eq 'stubborn') {
        # Windows refuses to end the engine (e.g. a boot task running with higher rights)
        function Stop-Process { throw 'Access is denied' }
    }
    $detect = [ordered]@{ apps_found = @(); rt_mode = 'none'; onedrive_desktop = $false; local_engines_stopped = @(); apps_source = ''
        local_engines_running = @() }
    $apps = $null
    if ($Scenario -eq 'apps' -or $Scenario -eq 'stubborn') {
        $apps = @(Get-HcLayoutApps (Find-HcLayout -Typed $AppsRoot -Desktop (Join-Path $env:USERPROFILE 'Desktop') -UserProfile $env:USERPROFILE -NoCreate))
    } elseif ($Scenario -eq 'nofolder') {
        $apps = @()
    }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $rc = Invoke-HcEngineStep -Detect $detect -Apps $apps -Typed $AppsRoot -Desktop (Join-Path $env:USERPROFILE 'Desktop') -UserProfile $env:USERPROFILE
    $after = @{}
    foreach ($k in @((Get-HcEnginePorts).Keys)) { $after[$k] = [bool](Test-HcEngineOnPort ([int](Get-HcEnginePorts)[$k])) }
    $out = [ordered]@{ rc = $rc; stopped = @($detect.local_engines_stopped); running = @($detect.local_engines_running)
        engine_after = $after; seconds = [int]$sw.Elapsed.TotalSeconds; apps = @(@($apps) | ForEach-Object { $_.path }) }
    Write-Host ('RESULT ' + (ConvertTo-Json -InputObject $out -Compress -Depth 5))
    exit 0
}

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

Test-Check 'rv engine status: a guarded copy in standby (engine.is_engine=false) is not an engine' {
    Assert-True (Test-HcEngineStatus '{"mirror":{},"engine":{"is_engine":true}}') 'is_engine true'
    Assert-True (-not (Test-HcEngineStatus '{"mirror":{},"engine":{"is_engine":false}}')) 'is_engine false'
    Assert-True (Test-HcEngineStatus '{"mirror":{},"engine":{"note":"x"}}') 'no is_engine = still an engine'
    Assert-True (Test-HcEngineStatus '{"mirror":{},"engine":{"is_engine":"false"}}') 'only a real false counts'
}

Test-Check 'rv engine ports: staging never uses a live port' {
    $saved = $env:HOMECLOUD_TEST_ENGINE_PORTS
    try {
        $env:HOMECLOUD_TEST_ENGINE_PORTS = 'rt=8770;hanko=19185'
        $m = Get-HcEnginePorts
        Assert-Equal $m.Count 1 'live port dropped'
        Assert-Equal $m['hanko'] 19185 'test port kept'
    } finally { $env:HOMECLOUD_TEST_ENGINE_PORTS = $saved }
}

Test-Check 'rv python chain: never this window, never a non-python process' {
    Assert-Equal @(Get-HcPythonChain $PID).Count 0 'this powershell is not python'
    Assert-Equal @(Get-HcPythonChain 0).Count 0 'pid 0'
    Assert-True (Test-HcPythonName 'python.exe') 'python.exe'
    Assert-True (Test-HcPythonName 'pythonw.exe') 'pythonw.exe'
    Assert-True (Test-HcPythonName 'python3.12.exe') 'python3.12.exe'
    Assert-True (-not (Test-HcPythonName 'py.exe')) 'py launcher is not the engine'
    Assert-True (-not (Test-HcPythonName 'pythonservice.exe')) 'other'
}

Test-Check 'rv tailnet: only Tailscale (100.64.0.0/10, fd7a:115c:a1e0::/48) or loopback addresses' {
    foreach ($ok in @('100.64.0.1', '100.85.250.28', '100.127.255.254', 'fd7a:115c:a1e0::1', 'fd7a:115c:a1e0:ab12::5', '127.0.0.1', '::1')) {
        Assert-True (Test-HcTailnetIp ([System.Net.IPAddress]::Parse($ok))) ('should pass: ' + $ok)
    }
    foreach ($bad in @('100.63.255.255', '100.128.0.1', '192.168.1.20', '10.0.0.5', '8.8.8.8', 'fd7a:115c:a1e1::1', 'fe80::1', '169.254.1.1')) {
        Assert-True (-not (Test-HcTailnetIp ([System.Net.IPAddress]::Parse($bad)))) ('should fail: ' + $bad)
    }
}

Test-Check 'rv server pin: a LAN / public answer for the server name is refused, a Tailscale one is pinned' {
    $saved = $env:HOMECLOUD_TEST_LOCAL_TAILNET
    try {
        $env:HOMECLOUD_TEST_LOCAL_TAILNET = '1'
        $r = Resolve-HcServerPin '192.0.2.10'
        Assert-True ($r.error -like '*not a Tailscale address*') ('LAN address refused: ' + $r.error)
        Assert-Equal (Test-HcServerOnTailnet '192.0.2.10') $r.error 'same text'
        $r = Resolve-HcServerPin '100.101.102.103'
        Assert-Equal "$($r.error)|$($r.ip)" '|100.101.102.103' 'tailscale IPv4'
        $r = Resolve-HcServerPin 'fd7a:115c:a1e0::7'
        Assert-Equal "$($r.error)|$($r.ip)" '|[fd7a:115c:a1e0::7]' 'tailscale IPv6'
        $r = Resolve-HcServerPin 'localhost'
        Assert-Equal "$($r.error)|$($r.ip)" '|127.0.0.1' 'loopback test hub (IPv4 first)'
        $r = Resolve-HcServerPin 'no-such-host-rv.invalid'
        Assert-True ($r.error -like '*cannot be resolved*') ('unresolvable: ' + $r.error)
        # Tailscale not connected on this PC: a 100.x answer would be carried by the local router -> refused
        $env:HOMECLOUD_TEST_LOCAL_TAILNET = '0'
        $r = Resolve-HcServerPin '100.101.102.103'
        Assert-True ($r.error -like 'Tailscale is not connected on this PC*') ('tailscale down: ' + $r.error)
        $r = Resolve-HcServerPin 'localhost'
        Assert-Equal "$($r.error)|$($r.ip)" '|127.0.0.1' 'a loopback test hub needs no Tailscale'
    } finally { $env:HOMECLOUD_TEST_LOCAL_TAILNET = $saved }
}

Test-Check 'rv server pin: hub requests go to the checked address with the name as Host' {
    $script:HcHubBase = 'http://rv-hub.invalid:19189/'
    $script:HcHubPin = @{ base = 'http://127.0.0.1:19189/'; host = 'rv-hub.invalid:19189' }
    try {
        # nothing listens on 19189: the request went to the pinned address (a lookup of the name would fail with
        # "the remote name could not be resolved: 'rv-hub.invalid'")
        $r = Invoke-HcHttp -Url 'http://rv-hub.invalid:19189/api/ping' -TimeoutMs 3000
        Assert-Equal $r.status 0 'nothing listens'
        Assert-True ($r.error -notlike '*rv-hub.invalid*') ('the name was looked up again: ' + $r.error)
        $script:HcHubPin = $null
        $r = Invoke-HcHttp -Url 'http://rv-hub.invalid:19189/api/ping' -TimeoutMs 3000
        Assert-True ($r.error -like '*rv-hub.invalid*') ('control: without the pin the name is looked up: ' + $r.error)
    } finally { $script:HcHubBase = ''; $script:HcHubPin = $null }
}

Test-Check 'rv OneDrive pin: everything inside the apps folder gets "Always keep on this device"' {
    $root = Join-Path $Work 'pin root'
    [void][System.IO.Directory]::CreateDirectory((Join-Path $root 'Reverse Trading\app'))
    [System.IO.File]::WriteAllText((Join-Path $root 'Reverse Trading\app\x.py'), '#')
    [System.IO.File]::WriteAllText((Join-Path $root 'top.txt'), 'x')
    $r = Set-HcAlwaysKeep $root
    Assert-True $r.ok ('attrib failed: ' + (@($r.codes) -join ','))
    foreach ($p in @('', 'Reverse Trading', 'Reverse Trading\app', 'Reverse Trading\app\x.py', 'top.txt')) {
        $a = [int][System.IO.File]::GetAttributes((Join-Path $root $p))
        Assert-True (($a -band 0x80000) -ne 0) ('not pinned: ' + $p)
    }
    $empty = Join-Path $Work 'pin empty'
    [void][System.IO.Directory]::CreateDirectory($empty)
    $r = Set-HcAlwaysKeep $empty
    Assert-True ($r.ok -and @($r.codes).Count -eq 1) 'an empty folder: only the folder itself'
    $r = Set-HcAlwaysKeep (Join-Path $Work 'pin missing')
    Assert-True (-not $r.ok) 'a missing folder is reported, not ignored'
}

Test-Check 'rv join flow: the engine step runs on every join, before anything is downloaded' {
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($joinPs1, [ref]$null, [ref]$null)
    $fn = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-HcJoin' }, $true)
    Assert-True ($null -ne $fn) 'Invoke-HcJoin'
    $calls = @($fn.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Invoke-HcEngineStep' }, $true))
    Assert-Equal $calls.Count 1 'one engine step'
    $p = $calls[0].Parent
    while ($p -and $p -ne $fn) {
        if ($p -is [System.Management.Automation.Language.IfStatementAst]) {
            foreach ($c in $p.Clauses) { Assert-True ($c.Item1.Extent.Text -notmatch 'wantApps|wantFiles') ('inside ' + $c.Item1.Extent.Text) }
        }
        $p = $p.Parent
    }
    $dl = $fn.Extent.Text.IndexOf('download/syncthing.exe')
    $step = $fn.Extent.Text.IndexOf('Invoke-HcEngineStep')
    Assert-True ($step -gt 0 -and $dl -gt $step) 'before the Syncthing download'
    Assert-True ($fn.Extent.Text -match 'if \(\$engRc -ne 0\) \{ return \$engRc \}') 'a failed stop ends the join'
    $old = @($fn.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Get-HcPythonProcs' }, $true))
    Assert-Equal $old.Count 0 'no command-line gate in the join'
}

Test-Check 'rv tray wording: the round icon and the ^ overflow, no "cloud icon"' {
    $t = [System.IO.File]::ReadAllText($joinPs1)
    Assert-True ($t -cnotmatch 'cloud icon') 'old wording'
    Assert-True ($t -match 'click the \^ arrow next to the clock') 'overflow hint'
    Assert-True ($t -match 'round Home Cloud icon') 'round icon'
}

Write-Host ('SUMMARY pass={0} fail={1}' -f $script:Pass, $script:Fail)
exit $script:Fail
