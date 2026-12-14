$RootDir = $PSScriptRoot
Set-Location $RootDir
$PythonExe = Join-Path $RootDir ".venv\Scripts\python.exe"
& $PythonExe -m uvicorn backend.app:app --host 127.0.0.1 --port 8788
