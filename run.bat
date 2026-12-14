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
    rem The example has // comments, so create a clean JSON config from it.
    powershell -NoProfile -Command "$src=Get-Content -Raw 'config.example.json'; $clean=($src -split \"`r?`n\" | ForEach-Object { ($_ -split '//',2)[0].TrimEnd() }) -join [Environment]::NewLine; $clean | Set-Content -NoNewline -Encoding utf8 'config.json'"
    if errorlevel 1 goto :error
  )
  echo Created config.json. Edit root_path, then run run.bat again.
  pause
  exit /b 0
)

echo Starting ICT Log Server...
".venv\Scripts\python.exe" -c "import json,pathlib,sys; json.loads(pathlib.Path('config.json').read_text(encoding='utf-8-sig'))" >nul 2>nul
if errorlevel 1 (
  echo ERROR: config.json is not valid JSON. For Windows paths, use forward slashes, for example Z:/ICT_2026/ict-log-helper-main.
  echo Or escape each backslash, for example Z:\\ICT_2026\\ict-log-helper-main.
  echo Edit config.json and run run.bat again.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -B server.py
if errorlevel 1 goto :error
exit /b 0

:error
echo.
echo Setup or server launch failed. See the error above.
pause
exit /b 1
