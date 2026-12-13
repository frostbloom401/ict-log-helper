@echo off
cd /d "%~dp0"
if not exist config.json (
  copy /-Y config.example.json config.json
  echo Edit root_path and output_path in config.json, then run again.
  pause
  exit /b 1
)
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -B server.py
) else (
  python -B server.py
)
if errorlevel 1 pause
