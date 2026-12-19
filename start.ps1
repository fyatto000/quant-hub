param([switch]$CheckOnly)
$ErrorActionPreference = "Stop"
$RootDir = $PSScriptRoot
Set-Location $RootDir
$PythonExe = Join-Path $RootDir ".venv\Scripts\python.exe"

# Check changed revisions before touching the running service.
$revision = if (Get-Command git -ErrorAction SilentlyContinue) { git rev-parse --verify HEAD 2>$null }
$stamp = Join-Path $RootDir "data\verified-revision.txt"
if ($revision -and (!(Test-Path -LiteralPath $stamp) -or (Get-Content -LiteralPath $stamp -Raw).Trim() -ne $revision)) {
    & $PythonExe -X utf8 -m compileall -q backend
    if ($LASTEXITCODE -ne 0) { throw "Backend validation failed. Existing server kept." }
    & $PythonExe -X utf8 -m unittest discover -s tests -p test_p21.py
    if ($LASTEXITCODE -ne 0) { throw "Calendar validation failed. Existing server kept." }
    if (Get-Command node -ErrorAction SilentlyContinue) {
        node --test tests/refresh.test.cjs
        if ($LASTEXITCODE -ne 0) { throw "Frontend validation failed. Existing server kept." }
    }
    New-Item -ItemType Directory -Path (Join-Path $RootDir "data") -Force | Out-Null
    Set-Content -LiteralPath $stamp -Value $revision -Encoding ASCII
}

if ($CheckOnly) { return }

$existingConns = Get-NetTCPConnection -LocalPort 8788 -State Listen -ErrorAction SilentlyContinue
if ($existingConns) {
    $pids = $existingConns | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($procId in $pids) {
        if ($procId -gt 0) {
            $service = Get-CimInstance Win32_Process -Filter "ProcessId=$procId"
            if ($service.CommandLine -match '\s-m\s+backend\.desktop_server\s*$') {
                $desktop = Invoke-RestMethod "http://127.0.0.1:8788/api/paper/intraday" -TimeoutSec 5
                if (!$desktop.config.pool_id) { throw "Unexpected service on port 8788." }
                Start-Process 'http://127.0.0.1:8788'
                return
            }
            if ($service.CommandLine -notmatch 'uvicorn backend\.app:app\s+--host 127\.0\.0\.1 --port 8788') {
                throw "Port 8788 is in use by another application. Existing process kept."
            }
            $status = Invoke-RestMethod "http://127.0.0.1:8788/api/system/evolution-report" -TimeoutSec 5
            $paper = Invoke-RestMethod "http://127.0.0.1:8788/api/paper/intraday" -TimeoutSec 5
            if ($status.active -or ($paper.active -and $paper.phase -ne "closed")) {
                throw "Quant Hub is active. Existing service kept."
            }
            Stop-Process -Id $procId -ErrorAction Stop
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
