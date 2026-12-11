# Installs (or updates) the Home Cloud app on this PC. Run in PowerShell:
#   irm http://asus.taila43958.ts.net:8790/web/dl/install.ps1 | iex
# It downloads the app from your server (over Tailscale), checks it, puts it in
# %LOCALAPPDATA%\Programs\Home Cloud, adds "Home Cloud" to the Desktop and the Start menu and opens it.
& {
    $ErrorActionPreference = 'Stop'
    $hub = '__HUB__'
    $sha = '__SHA__'
    $ver = '__VER__'
    $dest = Join-Path $env:LOCALAPPDATA 'Programs\Home Cloud'
    $app = Join-Path $dest 'app'
    $exe = Join-Path $app 'Home Cloud.exe'
    # the app opens only on a PC that finished Home Cloud setup (Tailscale, GitHub, WebView2, joined with Syncthing)
    if (-not (Test-Path -LiteralPath (Join-Path $env:USERPROFILE 'HomeCloudAgent\client.json'))) {
        Write-Host ''
        Write-Host 'This PC has not finished Home Cloud setup yet. Run the setup first; it installs everything the app' -ForegroundColor Yellow
        Write-Host 'needs, joins this PC and then opens the app:' -ForegroundColor Yellow
        Write-Host '  irm https://raw.githubusercontent.com/princesinghpal00/home-cloud/main/install/setup.ps1 | iex' -ForegroundColor Cyan
        return
    }
    Write-Host ''
    Write-Host ('Installing Home Cloud ' + $ver + ' ...') -ForegroundColor Cyan
    $tmp = Join-Path $env:TEMP ('HomeCloud-' + [guid]::NewGuid().ToString('N') + '.zip')
    try {
        $wc = New-Object System.Net.WebClient
        $wc.Proxy = $null
        $wc.DownloadFile($hub + 'web/dl/HomeCloud.zip', $tmp)
        $got = (Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash
        if ($got -ne $sha) { throw ('the download is damaged (SHA-256 ' + $got + '), nothing was changed - try again') }
        Get-Process -Name 'Home Cloud' -ErrorAction SilentlyContinue | Where-Object {
            $_.Path -and $_.Path.StartsWith($app, [System.StringComparison]::OrdinalIgnoreCase) } | ForEach-Object {
            Write-Host 'Closing the running Home Cloud app ...'
            $_.CloseMainWindow() | Out-Null
            if (-not $_.WaitForExit(8000)) { $_.Kill(); $_.WaitForExit(5000) | Out-Null }
        }
        Start-Sleep -Milliseconds 500
        $new = Join-Path $dest 'app.new'
        if (Test-Path -LiteralPath $new) { Remove-Item -LiteralPath $new -Recurse -Force }
        New-Item -ItemType Directory -Force -Path $new | Out-Null
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($tmp, $new)
        if (Test-Path -LiteralPath $app) { Remove-Item -LiteralPath $app -Recurse -Force }
        Rename-Item -LiteralPath $new -NewName 'app'
        Get-ChildItem -LiteralPath $app -File | Unblock-File -ErrorAction SilentlyContinue
        $sh = New-Object -ComObject WScript.Shell
        foreach ($dir in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {
            if (-not $dir) { continue }
            $lnk = $sh.CreateShortcut((Join-Path $dir 'Home Cloud.lnk'))
            $lnk.TargetPath = $exe
            $lnk.Arguments = '--hub ' + $hub
            $lnk.WorkingDirectory = $app
            $lnk.IconLocation = $exe + ',0'
            $lnk.Description = 'Home Cloud - your apps and Claude'
            $lnk.Save()
        }
        Write-Host 'Home Cloud is installed. Opening it now (also on your Desktop and in the Start menu).' -ForegroundColor Green
        Start-Process -FilePath $exe -ArgumentList @('--hub', $hub) -WorkingDirectory $app
    }
    catch {
        Write-Host ('Home Cloud was not installed: ' + $_.Exception.Message) -ForegroundColor Red
    }
    finally {
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }
}
