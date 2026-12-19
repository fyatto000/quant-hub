param([switch]$BuildOnly, [switch]$Software, [switch]$InstallShortcut, [switch]$NoDialog)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$icon = Join-Path $PSScriptRoot 'desktop\QuantHub.ico'

# Explorer and PowerShell 7 can pass different module paths to Windows
# PowerShell. Keep the checksum independent of Get-FileHash auto-loading.
function Get-QuantSha256([string]$Path) {
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try { return [BitConverter]::ToString($hash.ComputeHash($stream)).Replace('-', '') }
        finally { $stream.Dispose() }
    } finally { $hash.Dispose() }
}

function Build-QuantDesktop {
    $cache = Join-Path $PSScriptRoot 'data\desktop-build'
    $bin = Join-Path $cache 'bin'
    $src = Join-Path $PSScriptRoot 'desktop\QuantHub.cs'
    $exe = Join-Path $bin 'QuantHub.exe'
    $stamp = Join-Path $bin 'verified.txt'
    $sdk = '1.0.3405.78'
    $expected = 'D035807B2AABA871E8C014759626F566E96934E6CE6F0587056EE81D5228C373'
    $iconHash = Get-QuantSha256 $icon
    $version = (Get-QuantSha256 $src) + '-' + $sdk + '-' + $iconHash
    $core = 'Microsoft.Web.WebView2.Core.dll'
    $forms = 'Microsoft.Web.WebView2.WinForms.dll'
    if ((Test-Path $stamp) -and (Get-Content -LiteralPath $stamp -Raw).Trim() -eq $version -and
        (Test-Path $exe) -and (Test-Path "$bin\$core") -and (Test-Path "$bin\$forms") -and
        (Test-Path "$bin\WebView2Loader.dll") -and (Test-Path "$bin\QuantHub.ico") -and
        (Get-QuantSha256 "$bin\QuantHub.ico") -eq $iconHash) { return $exe }

    New-Item -ItemType Directory -Path $bin -Force | Out-Null
    $file = Join-Path $cache 'sdk.zip'
    if (!(Test-Path $file) -or (Get-QuantSha256 $file) -ne $expected) {
        $url = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$sdk/microsoft.web.webview2.$sdk.nupkg"
        Invoke-WebRequest $url -OutFile $file -UseBasicParsing -TimeoutSec 90
    }
    if ((Get-QuantSha256 $file) -ne $expected) { throw 'WebView2 SDK integrity check failed.' }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($file)
    try {
        foreach ($item in @("lib/net462/$core","lib/net462/$forms",'runtimes/win-x64/native/WebView2Loader.dll','LICENSE.txt')) {
            $entry = $zip.GetEntry($item)
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry,(Join-Path $bin $entry.Name),$true)
        }
    } finally { $zip.Dispose() }
    $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    Copy-Item -LiteralPath $icon -Destination "$bin\QuantHub.ico" -Force
    & $csc "/win32icon:$bin\QuantHub.ico" /nologo /codepage:65001 /target:winexe /platform:x64 /optimize+ "/out:$exe" "/r:$bin\$core" "/r:$bin\$forms" /r:System.Windows.Forms.dll /r:System.Drawing.dll $src | Out-Host
    if ($LASTEXITCODE -ne 0) { throw 'Failed to compile QuantHub desktop.' }
    Set-Content -LiteralPath $stamp -Value $version -Encoding ASCII
    return $exe
}

try {
    $app = Build-QuantDesktop
    if ($InstallShortcut) {
        $path = Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'QuantHub 桌面版.lnk'
        $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
        if ((Test-Path $path) -and !$shortcut.Arguments.Contains($PSCommandPath)) { throw "Shortcut already exists: $path" }
        $shortcut.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
        $shortcut.Arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"'
        $shortcut.WorkingDirectory = $PSScriptRoot
        # A dedicated icon path also refreshes shortcuts cached against the older EXE.
        $shortcut.IconLocation = "$icon,0"
        $shortcut.Description = '星云量化工作台'
        $shortcut.Save()
        Write-Output $path
    }
    if ($BuildOnly) { Write-Output $app; return }
    $endpoint = 'http://127.0.0.1:8788/api/paper/intraday'
    $server = $null
    $ports = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    if ($ports.Port -notcontains 8788) {
        & (Join-Path $PSScriptRoot 'start.ps1') -CheckOnly
        $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
        $server = Start-Process -FilePath $python -WindowStyle Hidden -PassThru -WorkingDirectory $PSScriptRoot -ArgumentList @(
            '-X','utf8','-m','backend.desktop_server'
        ) -RedirectStandardOutput "$PSScriptRoot\data\desktop-server.log" -RedirectStandardError "$PSScriptRoot\data\desktop-server.err.log"
    }
    $ready = $false
    for ($i = 0; $i -lt 90; $i++) {
        try {
            $status = Invoke-RestMethod $endpoint -TimeoutSec 3
            if ($status.config.pool_id -and $status.phase) { $ready = $true; break }
        } catch { }
        if (($server -and $server.HasExited) -or (!$server -and $i -ge 4)) { break }
        Start-Sleep -Milliseconds 750
    }
    if (!$ready) { throw 'Cannot reach Quant Hub on port 8788. Check data\desktop-server.err.log.' }
    if ($Software) { Start-Process -FilePath $app -ArgumentList '--software' -WindowStyle Normal }
    else { Start-Process -FilePath $app -WindowStyle Normal }
} catch {
    $launchError = $_
    try {
        $launchError | Out-String | Set-Content -LiteralPath "$PSScriptRoot\data\desktop-launch.err.log" -Encoding UTF8
    } catch { }
    if ($BuildOnly -or $NoDialog) { throw $launchError }
    Add-Type -AssemblyName System.Windows.Forms
    [Windows.Forms.MessageBox]::Show($launchError.Exception.Message, 'QuantHub') | Out-Null
    exit 1
}
