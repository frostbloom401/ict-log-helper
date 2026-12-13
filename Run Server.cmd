@echo off
cd /d "%~dp0"
if not exist config.json (
  copy config.template.json config.json >nul
  echo Created clean config.json from config.template.json.
  echo Set root_path to the folder containing company and board folders.
  echo Then run this command again.
  pause
  exit /b 0
)
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -B server.py
) else (
  python -B server.py
)
if errorlevel 1 pause
