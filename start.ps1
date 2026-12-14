$ErrorActionPreference = "Stop"
$RootDir = $PSScriptRoot
Set-Location $RootDir
$PythonExe = Join-Path $RootDir ".venv\Scripts\python.exe"

$existingConns = Get-NetTCPConnection -LocalPort 8788 -State Listen -ErrorAction SilentlyContinue
if ($existingConns) {
    $pids = $existingConns | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($procId in $pids) {
        if ($procId -gt 0) {
            Write-Host "Stopping previous Quant-Hub server (PID $procId) on port 8788..." -ForegroundColor Yellow
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Seconds 1
}

$url = "http://127.0.0.1:8788"
Start-Job -ScriptBlock {
    param($targetUrl)
    for ($i = 0; $i -lt 40; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri "$targetUrl/health" -TimeoutSec 2 -UseBasicParsing
            if ($resp.StatusCode -eq 200) {
                Start-Process $targetUrl
                break
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
} -ArgumentList $url | Out-Null

Write-Host "Starting Quant-Hub Web Workbench at $url ..." -ForegroundColor Cyan
Write-Host "Press Ctrl+C to stop." -ForegroundColor DarkGray
& $PythonExe -m uvicorn backend.app:app --host 127.0.0.1 --port 8788
