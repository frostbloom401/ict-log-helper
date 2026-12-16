@echo off
setlocal
cd /d "%~dp0"

echo === ICT Log Server setup and launch ===

where py >nul 2>nul
if not errorlevel 1 (
  set "PYTHON_LAUNCHER=py -3"
) else (
  where python >nul 2>nul
  if errorlevel 1 (
    echo ERROR: Python 3 was not found. Install Python 3 and enable "Add Python to PATH", then run this file again.
    pause
    exit /b 1
  )
  set "PYTHON_LAUNCHER=python"
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PYTHON_LAUNCHER% -m venv .venv
  if errorlevel 1 goto :error
)

echo Installing required libraries...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :error

if not exist "config.json" (
  if exist "config.template.json" (
    copy "config.template.json" "config.json" >nul
  ) else (
    powershell -NoProfile -Command "$src=Get-Content -Raw 'config.example.json'; $clean=($src -split \"`r?`n\" | ForEach-Object { ($_ -split '//',2)[0].TrimEnd() }) -join [Environment]::NewLine; $clean | Set-Content -NoNewline -Encoding utf8 'config.json'"
    if errorlevel 1 goto :error
  )
  echo Created config.json. Edit root_path, then run run.bat again.
  pause
  exit /b 0
)

".venv\Scripts\python.exe" -c "import json,pathlib; json.loads(pathlib.Path('config.json').read_text(encoding='utf-8-sig'))" >nul 2>nul
if errorlevel 1 (
  echo ERROR: config.json is invalid. Use forward slashes in Windows paths, such as Y:/Agilent_ICT/boards.
  pause
  exit /b 1
)

echo Opening folder scanner terminal...
start "ICT Folder Scanner" /D "%~dp0" "%ComSpec%" /k ""%~dp0.venv\Scripts\python.exe" -B "%~dp0scan_folders.py""
if errorlevel 1 goto :error

echo Opening log processor terminal...
start "ICT Log Processor" /D "%~dp0" "%ComSpec%" /k ""%~dp0.venv\Scripts\python.exe" -B "%~dp0server.py""
if errorlevel 1 goto :error

echo Scanner and log processor opened in separate terminals.
echo Opening local dashboard...
timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:8765"
exit /b 0

:error
echo.
echo Setup or launch failed. See the error above.
pause
exit /b 1
