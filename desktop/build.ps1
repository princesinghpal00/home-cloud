# Home Cloud desktop app - build script (v2 H14.7). Windows PowerShell 5.1, ASCII only.
#
# Compiles desktop\src\*.cs with the .NET Framework 4.8 C# compiler (csc.exe, C# 5; no SDK install) into
#   desktop\out\Home Cloud.exe  + Microsoft.Web.WebView2.Core.dll, Microsoft.Web.WebView2.WinForms.dll,
#   WebView2Loader.dll (x64) + build.json (version and SHA-256 of every file).
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1 [-Out DIR] [-WebView2Pkg DIR] [-Offline]
#       [-Icon] [-SelfTest [-SelfTestRoot DIR] [-SelfTestPort 19341]]
#
# The WebView2 SDK is the official Microsoft.Web.WebView2 1.0.4370.26 NuGet package. It is looked for in -WebView2Pkg,
# %HOMECLOUD_WEBVIEW2_PKG%, desktop\packages\Microsoft.Web.WebView2.1.0.4370.26\ and
# C:\Users\princ\ServerBuild\_bin\webview2\pkg. Only when none exists (and -Offline is not given) it is downloaded
# from nuget.org and its SHA-256 is checked against the pinned value before it is unpacked. The three DLLs are
# always checked against their pinned SHA-256 values. Exit code 0 = built (and self-test passed), 1 = failed.
param(
    [string]$Out = '',
    [string]$WebView2Pkg = '',
    [switch]$Offline,
    [switch]$Icon,
    [switch]$SelfTest,
    [string]$SelfTestRoot = '',
    [int]$SelfTestPort = 19341
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2

$Here = $PSScriptRoot
if (-not $Out) { $Out = Join-Path $Here 'out' }
$Out = [System.IO.Path]::GetFullPath($Out)
$Src = Join-Path $Here 'src'
$Tools = Join-Path $Here 'tools'
$Fw = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319'
$Csc = Join-Path $Fw 'csc.exe'

$PkgId = 'Microsoft.Web.WebView2'
$PkgVersion = '1.0.4370.26'
$PkgSha256 = '1C0DACAC84B70109B3FD42F90C53A0BA942ABC3A87590D7A4E0CCD86E4A06CF4'
$PkgUrl = 'https://www.nuget.org/api/v2/package/Microsoft.Web.WebView2/1.0.4370.26'
$Dlls = [ordered]@{
    'Microsoft.Web.WebView2.Core.dll'     = @{ rel = 'lib\net462\Microsoft.Web.WebView2.Core.dll'; sha = '43319ABB99F77A74CC7E05C987E8E3DC9029BFD95BB2BBB9EEF61C4976998313' }
    'Microsoft.Web.WebView2.WinForms.dll' = @{ rel = 'lib\net462\Microsoft.Web.WebView2.WinForms.dll'; sha = 'AD7FA76950F997368C17E8CC83CBAA2E75F8F9B4E66AD793CED7DB82CB66CAEC' }
    'WebView2Loader.dll'                  = @{ rel = 'runtimes\win-x64\native\WebView2Loader.dll'; sha = '37996D81F0F3A13E93549F74F722FCE25D70B00E93E4A470C34B75D7231BFD1D' }
}

function Write-Step([string]$Text) { Write-Host ('[build] ' + $Text) }
function Stop-Build([string]$Text) { Write-Host ('[build] FAILED: ' + $Text); exit 1 }

function Get-Sha256([string]$Path) { return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToUpperInvariant() }

function Test-Pkg([string]$Dir) {
    if (-not $Dir) { return $false }
    foreach ($k in $Dlls.Keys) {
        if (-not (Test-Path -LiteralPath (Join-Path $Dir $Dlls[$k].rel) -PathType Leaf)) { return $false }
    }
    return $true
}

function Get-WebView2Pkg {
    $candidates = @()
    if ($WebView2Pkg) { $candidates += $WebView2Pkg }
    if ($env:HOMECLOUD_WEBVIEW2_PKG) { $candidates += $env:HOMECLOUD_WEBVIEW2_PKG }
    $local = Join-Path $Here ('packages\' + $PkgId + '.' + $PkgVersion)
    $candidates += $local
    $candidates += 'C:\Users\princ\ServerBuild\_bin\webview2\pkg'
    foreach ($c in $candidates) {
        if (Test-Pkg $c) { return [System.IO.Path]::GetFullPath($c) }
    }
    if ($WebView2Pkg) { Stop-Build ('-WebView2Pkg ' + $WebView2Pkg + ' does not hold the WebView2 DLLs') }
    if ($Offline) { Stop-Build ('the WebView2 SDK ' + $PkgVersion + ' is not here and -Offline forbids downloading it') }
    $dl = Join-Path $Here 'packages'
    New-Item -ItemType Directory -Force $dl | Out-Null
    $nupkg = Join-Path $dl ($PkgId.ToLowerInvariant() + '.' + $PkgVersion + '.nupkg')
    if (-not (Test-Path -LiteralPath $nupkg)) {
        Write-Step ('downloading ' + $PkgUrl)
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $tmp = $nupkg + '.download'
        (New-Object System.Net.WebClient).DownloadFile($PkgUrl, $tmp)
        Move-Item -LiteralPath $tmp -Destination $nupkg -Force
    }
    $h = Get-Sha256 $nupkg
    if ($h -ne $PkgSha256) {
        Remove-Item -LiteralPath $nupkg -Force
        Stop-Build ('the downloaded WebView2 package has SHA-256 ' + $h + ', expected ' + $PkgSha256 + ' (deleted)')
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    if (Test-Path -LiteralPath $local) { Remove-Item -LiteralPath $local -Recurse -Force }
    [System.IO.Compression.ZipFile]::ExtractToDirectory($nupkg, $local)
    if (-not (Test-Pkg $local)) { Stop-Build 'the WebView2 package does not hold the expected DLLs' }
    return $local
}

function Get-AppVersion {
    $text = [System.IO.File]::ReadAllText((Join-Path $Src 'Program.cs'))
    $m = [regex]::Match($text, 'const string Version = "([0-9]+\.[0-9]+\.[0-9]+)"')
    if (-not $m.Success) { Stop-Build 'Program.cs has no Version constant' }
    return $m.Groups[1].Value
}

function Invoke-Csc([string[]]$CscArgs, [string]$What) {
    $output = & $Csc @CscArgs 2>&1 | ForEach-Object { [string]$_ }
    $rc = $LASTEXITCODE
    foreach ($line in $output) { if ($line.Trim()) { Write-Host ('  ' + $line) } }
    if ($rc -ne 0) { Stop-Build ($What + ': csc exit code ' + $rc) }
}

if (-not (Test-Path -LiteralPath $Csc)) { Stop-Build ('csc.exe not found at ' + $Csc) }
$pkg = Get-WebView2Pkg
Write-Step ('WebView2 SDK ' + $PkgVersion + ' from ' + $pkg)
foreach ($k in $Dlls.Keys) {
    $p = Join-Path $pkg $Dlls[$k].rel
    $h = Get-Sha256 $p
    if ($h -ne $Dlls[$k].sha) { Stop-Build ($k + ' has SHA-256 ' + $h + ', expected ' + $Dlls[$k].sha) }
}

New-Item -ItemType Directory -Force $Out | Out-Null
$work = Join-Path $Out '_build'
New-Item -ItemType Directory -Force $work | Out-Null

# 1. the app icon (drawn by tools\IconGen.cs) - kept in src\ so the build does not change it
$ico = Join-Path $Src 'HomeCloud.ico'
if ($Icon -or -not (Test-Path -LiteralPath $ico)) {
    $gen = Join-Path $work 'IconGen.exe'
    Invoke-Csc @('/nologo', '/noconfig', '/target:exe', '/optimize+', ('/out:' + $gen),
        ('/reference:' + (Join-Path $Fw 'System.dll')), ('/reference:' + (Join-Path $Fw 'System.Drawing.dll')),
        (Join-Path $Tools 'IconGen.cs')) 'IconGen'
    & $gen $ico (Join-Path $work 'HomeCloud-256.png')
    if ($LASTEXITCODE -ne 0) { Stop-Build 'IconGen failed' }
}

# 2. the app
$version = Get-AppVersion
$exe = Join-Path $Out 'Home Cloud.exe'
$sources = @(Get-ChildItem -LiteralPath $Src -Filter '*.cs' | Sort-Object Name | ForEach-Object { $_.FullName })
$refs = @('System.dll', 'System.Core.dll', 'System.Drawing.dll', 'System.Windows.Forms.dll', 'System.Web.Extensions.dll',
    'System.Net.Http.dll', 'Microsoft.CSharp.dll') | ForEach-Object { '/reference:' + (Join-Path $Fw $_) }
$refs += '/reference:' + (Join-Path $pkg $Dlls['Microsoft.Web.WebView2.Core.dll'].rel)
$refs += '/reference:' + (Join-Path $pkg $Dlls['Microsoft.Web.WebView2.WinForms.dll'].rel)
$tmpExe = Join-Path $work 'Home Cloud.exe'
$cscArgs = @('/nologo', '/noconfig', '/target:winexe', '/platform:x64', '/optimize+', '/langversion:5', '/utf8output',
    '/warn:4', '/nowarn:1591', ('/out:' + $tmpExe), ('/win32icon:' + $ico), ('/win32manifest:' + (Join-Path $Src 'app.manifest')),
    ('/resource:' + $ico + ',HomeCloud.HomeCloud.ico'), ('/resource:' + (Join-Path $Src 'offline.html') + ',HomeCloud.offline.html')) + $refs + $sources
Write-Step ('compiling Home Cloud ' + $version + ' (' + $sources.Count + ' files)')
Invoke-Csc $cscArgs 'Home Cloud.exe'

try { Copy-Item -LiteralPath $tmpExe -Destination $exe -Force }
catch { Stop-Build ('cannot replace ' + $exe + ' (is Home Cloud running from this folder?): ' + $_.Exception.Message) }
foreach ($k in $Dlls.Keys) { Copy-Item -LiteralPath (Join-Path $pkg $Dlls[$k].rel) -Destination (Join-Path $Out $k) -Force }
Copy-Item -LiteralPath $ico -Destination (Join-Path $Out 'HomeCloud.ico') -Force

$files = [ordered]@{}
foreach ($n in @('Home Cloud.exe') + @($Dlls.Keys) + @('HomeCloud.ico')) {
    $p = Join-Path $Out $n
    $files[$n] = [ordered]@{ sha256 = (Get-Sha256 $p); size = (Get-Item -LiteralPath $p).Length }
}
$build = [ordered]@{
    schema = 1; name = 'Home Cloud'; version = $version; built = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    webview2_sdk = $PkgVersion; files = $files
}
$json = ConvertTo-Json -InputObject $build -Depth 5
[System.IO.File]::WriteAllText((Join-Path $Out 'build.json'), $json, (New-Object System.Text.UTF8Encoding($false)))
Remove-Item -LiteralPath $tmpExe -Force -ErrorAction SilentlyContinue
Write-Step ('built ' + $exe + ' (' + $files['Home Cloud.exe'].size + ' bytes)')

# 3. optional self-test (H14.7): a GUI exe, so wait for it with Start-Process and read its JSON results
if ($SelfTest) {
    if (-not $SelfTestRoot) { $SelfTestRoot = Join-Path $work ('selftest-' + $PID) }
    New-Item -ItemType Directory -Force $SelfTestRoot | Out-Null
    $res = Join-Path $SelfTestRoot 'selftest.json'
    $argLine = '--selftest --data "' + $SelfTestRoot + '\run" --selftest-out "' + $res + '" --selftest-port ' + $SelfTestPort
    Write-Step ('self-test: "' + $exe + '" ' + $argLine)
    $p = Start-Process -FilePath $exe -ArgumentList $argLine -PassThru -Wait
    $rc = $p.ExitCode
    if (Test-Path -LiteralPath $res) {
        $r = Get-Content -LiteralPath $res -Raw | ConvertFrom-Json
        foreach ($c in $r.checks) {
            $mark = 'FAIL'
            if ($c.ok) { $mark = 'ok  ' }
            Write-Host ('  ' + $mark + ' ' + $c.name + $(if ($c.detail) { ' - ' + $c.detail } else { '' }))
        }
    }
    if ($rc -ne 0) { Stop-Build ('self-test exit code ' + $rc) }
    Write-Step 'self-test passed'
}
exit 0
