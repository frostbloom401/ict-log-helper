@echo off
cd /d "%~dp0"
if not exist config.json (
  if exist config.template.json (
    copy config.template.json config.json >nul
  ) else (
    copy config.example.json config.json >nul
  )
  echo Created clean config.json. Set root_path, then run again.
  pause
  exit /b 0
)
if exist "ICT_Log_Server.exe" (
  "ICT_Log_Server.exe"
) else if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -B server.py
) else (
  python -B server.py
)
if errorlevel 1 pause

