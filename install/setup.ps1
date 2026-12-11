# Home Cloud - set up a new PC. Run it in a normal PowerShell window (not as administrator):
#
#   irm https://raw.githubusercontent.com/princesinghpal00/home-cloud/main/install/setup.ps1 | iex
#
# It walks through every step a PC needs before it can use Home Cloud, asks before it installs anything, and
# can be run again at any time (steps that are already done are skipped):
#
#   1 winget            the Windows package installer (part of "App Installer" from the Microsoft Store)
#   2 Tailscale         the private network between this PC and the server (nothing is open to the internet)
#   3 the server        this PC can reach the Home Cloud server over Tailscale
#   4 GitHub            GitHub Desktop and Git (the Home Cloud code and its updates live on GitHub)
#   5 WebView2          the Microsoft Edge runtime the Home Cloud app draws its window with
#   6 join              pairs this PC with the server: installs Syncthing (the file sync) and the Home Cloud helper,
#                       which installs the Home Cloud app and the Desktop folder "HOME CLOUD DESKTOP"
#   7 open the app      only when every step above is done
#
# Settings (environment variables, all optional):
#   HOMECLOUD_SERVER   the server's Tailscale machine name (default: asus)
#   HOMECLOUD_PORT     the Home Cloud port on the server (default: 8790)
#   HOMECLOUD_YES=1    answer "yes" to every question
#   HOMECLOUD_CHECK=1  only show which steps are done; install and change nothing
#
# This file is pure ASCII on purpose (Windows PowerShell 5.1 reads BOM-less files in the ANSI code page).
& {
    $ErrorActionPreference = 'Stop'
    $server = if ($env:HOMECLOUD_SERVER) { $env:HOMECLOUD_SERVER } else { 'asus' }
    $port = if ($env:HOMECLOUD_PORT) { [int]$env:HOMECLOUD_PORT } else { 8790 }
    $yes = ($env:HOMECLOUD_YES -eq '1')
    $checkOnly = ($env:HOMECLOUD_CHECK -eq '1')
    $agentHome = Join-Path $env:USERPROFILE 'HomeCloudAgent'
    $appExe = Join-Path $env:LOCALAPPDATA 'Programs\Home Cloud\app\Home Cloud.exe'
    $steps = [ordered]@{ winget = 'Windows package installer (winget)'; tailscale = 'Tailscale (private network)';
        server = 'Reach the Home Cloud server'; github = 'GitHub Desktop and Git'; webview = 'Microsoft Edge WebView2 runtime';
        join = 'Join Home Cloud (Syncthing + helper + app)'; app = 'Open the Home Cloud app' }
    $done = @{}
    $script:hcHub = ''

    function Say([string]$t, [string]$c = 'Gray') { Write-Host $t -ForegroundColor $c }
    function Ask([string]$q) {
        if ($yes) { Say ($q + ' [Y/n] y') 'Cyan'; return $true }
        $a = Read-Host ($q + ' [Y/n]')
        return (-not $a -or $a.Trim() -match '^(y|yes)$')
    }
    function Show-List {
        Say ''
        Say 'Home Cloud setup' 'Cyan'
        $i = 0
        foreach ($k in $steps.Keys) {
            $i++
            $mark = if ($done[$k]) { '[done]' } else { '[    ]' }
            $col = if ($done[$k]) { 'Green' } else { 'Gray' }
            Say ('  {0} {1}. {2}' -f $mark, $i, $steps[$k]) $col
        }
        Say ''
    }
    function Refresh-Path {
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
    }
    function Install-Pkg([string]$id, [string]$name) {
        if ($checkOnly) { return $false }
        if (-not (Ask ('Install ' + $name + ' now?'))) { Say ('  ' + $name + ' is needed. Run this setup again when you are ready.') 'Yellow'; return $false }
        Say ('  Installing ' + $name + ' (Windows may ask you to allow it) ...')
        & winget install --id $id -e --silent --accept-source-agreements --accept-package-agreements
        Refresh-Path
        return $true
    }
    function Find-Tailscale {
        $c = Get-Command tailscale.exe -ErrorAction SilentlyContinue
        if ($c) { return $c.Source }
        foreach ($p in @((Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'), (Join-Path ${env:ProgramFiles(x86)} 'Tailscale\tailscale.exe'))) {
            if ($p -and (Test-Path -LiteralPath $p)) { return $p }
        }
        return ''
    }
    function Get-TsStatus([string]$ts) {
        try { return ((& $ts status --json 2>$null) -join "`n" | ConvertFrom-Json) } catch { return $null }
    }
    function Test-WebView2 {
        $g = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
        foreach ($k in @("HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\$g", "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$g",
                         "HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$g")) {
            try { $v = (Get-ItemProperty -Path $k -ErrorAction Stop).pv; if ($v -and $v -ne '0.0.0.0') { return $true } } catch { }
        }
        return $false
    }
    function Test-GitHub {
        $gd = Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'GitHubDesktop\GitHubDesktop.exe')
        $git = [bool](Get-Command git.exe -ErrorAction SilentlyContinue) -or (Test-Path -LiteralPath (Join-Path $env:ProgramFiles 'Git\cmd\git.exe'))
        return @{ desktop = $gd; git = $git }
    }

    $elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if ($elevated) { Say 'Please run this setup in a normal PowerShell window, not as administrator.' 'Red'; return }

    # ---- 1 winget
    if (Get-Command winget.exe -ErrorAction SilentlyContinue) { $done.winget = $true }
    elseif (-not $checkOnly) {
        Say 'Step 1: winget (the Windows package installer) is missing. The Microsoft Store opens on "App Installer":' 'Yellow'
        Say '        click Get / Update there, then come back here.'
        Start-Process 'ms-windows-store://pdp/?productid=9NBLGGH4NNS1'
        for ($i = 0; $i -lt 120 -and -not (Get-Command winget.exe -ErrorAction SilentlyContinue); $i++) { Start-Sleep 5; Refresh-Path }
        $done.winget = [bool](Get-Command winget.exe -ErrorAction SilentlyContinue)
    }
    Show-List
    if (-not $done.winget) { Say 'Setup stops here until winget is installed.' 'Yellow'; return }

    # ---- 2 Tailscale
    $ts = Find-Tailscale
    if (-not $ts) {
        Say 'Step 2: Tailscale connects this PC to your Home Cloud server privately.' 'Cyan'
        if (Install-Pkg 'Tailscale.Tailscale' 'Tailscale') { $ts = Find-Tailscale }
    }
    if ($ts) {
        $st = Get-TsStatus $ts
        if ((-not $st -or $st.BackendState -ne 'Running') -and -not $checkOnly) {
            Say 'Step 2: sign in to Tailscale with the SAME account the server uses. A sign-in page opens now.' 'Cyan'
            $ipn = Join-Path (Split-Path $ts) 'tailscale-ipn.exe'
            if (Test-Path -LiteralPath $ipn) { Start-Process $ipn }
            try { Start-Process -FilePath $ts -ArgumentList 'up' -WindowStyle Hidden } catch { }
            for ($i = 0; $i -lt 180; $i++) {
                Start-Sleep 5
                $st = Get-TsStatus $ts
                if ($st -and $st.BackendState -eq 'Running') { break }
            }
        }
        $done.tailscale = ($st -and $st.BackendState -eq 'Running')
    }
    if (-not $done.tailscale) { Show-List; Say 'Setup stops here until Tailscale is installed and signed in.' 'Yellow'; return }

    # ---- 3 the server
    $suffix = ([string]$st.MagicDNSSuffix).TrimEnd('.')
    $hostName = if ($suffix) { $server + '.' + $suffix } else { $server }
    $peer = @($st.Peer.PSObject.Properties | ForEach-Object { $_.Value } | Where-Object { $_.HostName -ieq $server -or ([string]$_.DNSName).TrimEnd('.') -ieq $hostName })
    $script:hcHub = 'http://{0}:{1}/' -f $hostName, $port
    try {
        $v = Invoke-RestMethod -Uri ($script:hcHub + 'api/simple/version') -TimeoutSec 15
        $done.server = [bool]$v.ok
    } catch { $done.server = $false }
    if (-not $done.server) {
        Show-List
        if (-not $peer) { Say ('The server "' + $server + '" is not in this Tailscale network. Sign in with the account the server uses.') 'Yellow' }
        else { Say ('The server ' + $hostName + ' is in your Tailscale network but Home Cloud does not answer on port ' + $port + '. Is the server on?') 'Yellow' }
        return
    }

    # ---- 4 GitHub Desktop and Git
    $gh = Test-GitHub
    if (-not $gh.desktop) { Say 'Step 4: GitHub Desktop (the Home Cloud code and its updates are on GitHub).' 'Cyan'; [void](Install-Pkg 'GitHub.GitHubDesktop' 'GitHub Desktop') }
    if (-not $gh.git) { [void](Install-Pkg 'Git.Git' 'Git') }
    $gh = Test-GitHub
    $done.github = ($gh.desktop -and $gh.git)

    # ---- 5 WebView2
    if (-not (Test-WebView2)) { Say 'Step 5: the WebView2 runtime draws the Home Cloud app window.' 'Cyan'; [void](Install-Pkg 'Microsoft.EdgeWebView2Runtime' 'Microsoft Edge WebView2 runtime') }
    $done.webview = Test-WebView2

    # ---- 6 join (Syncthing, the helper, the app)
    $done.join = Test-Path -LiteralPath (Join-Path $agentHome 'client.json')
    if (-not $done.join -and -not $checkOnly) {
        if (-not ($done.github -and $done.webview)) { Show-List; Say 'Finish the steps above first, then run this setup again.' 'Yellow'; return }
        Say 'Step 6: join Home Cloud. This installs Syncthing (it keeps your files in sync with the server) and the' 'Cyan'
        Say '        Home Cloud helper, which then installs the Home Cloud app.'
        if (Ask 'Join this PC to Home Cloud now?') {
            $code = Invoke-RestMethod -Method Post -Uri ($script:hcHub + 'api/join/new-code') -Headers @{ 'X-HUB' = '1' } `
                -ContentType 'application/json' -Body '{"files": true}' -TimeoutSec 30
            Say ('  Join code ' + $code.code + ' - the join asks a few questions of its own.')
            $line = "irm '" + $code.url + "' | iex"
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -Command $line
            $done.join = Test-Path -LiteralPath (Join-Path $agentHome 'client.json')
        }
    }

    # ---- 7 the app: only when every step is done
    $ready = $true
    foreach ($k in @('winget', 'tailscale', 'server', 'github', 'webview', 'join')) { if (-not $done[$k]) { $ready = $false } }
    if ($ready -and -not $checkOnly) {
        for ($i = 0; $i -lt 36 -and -not (Test-Path -LiteralPath $appExe); $i++) {
            if ($i -eq 0) { Say '  Waiting for the Home Cloud helper to install the app ...' }
            Start-Sleep 5
        }
        if (Test-Path -LiteralPath $appExe) {
            $mark = [ordered]@{ done_at = (Get-Date).ToString('o'); server = $hostName; steps = @($steps.Keys) }
            ($mark | ConvertTo-Json) | Set-Content -LiteralPath (Join-Path $agentHome 'setup-done.json') -Encoding ASCII
            Start-Process -FilePath $appExe -ArgumentList @('--hub', $script:hcHub) -WorkingDirectory (Split-Path $appExe)
            $done.app = $true
        }
    }
    Show-List
    if ($done.app) { Say 'Home Cloud is ready. The app is open, and it is in the Desktop folder "HOME CLOUD DESKTOP".' 'Green' }
    elseif ($checkOnly) { Say 'Check only: nothing was installed or changed.' }
    elseif ($ready) { Say 'Every step is done; the helper is still installing the app. It opens by itself in a minute or two.' 'Yellow' }
    else { Say 'Some steps are not done yet. Run this setup again to continue where it stopped.' 'Yellow' }
}
