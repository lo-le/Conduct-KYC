@echo off
setlocal
cd /d "%~dp0"
set "API_URL=http://127.0.0.1:8081"

start "Conduct KYB API" cmd /k "cd /d ""%~dp0"" && call "".\venv\Scripts\activate.bat"" && python app.py"

:wait_for_api
curl.exe -fsS "%API_URL%/api/state" >nul 2>nul
if not errorlevel 1 goto api_ready
set /a API_WAIT_ATTEMPTS+=1
if %API_WAIT_ATTEMPTS% GEQ 30 (
  echo Conduct KYB API did not become ready on %API_URL%
  pause
  exit /b 1
)
timeout /t 1 >nul
goto wait_for_api

:api_ready
start "Conduct KYB Agent Worker" cmd /k "cd /d ""%~dp0"" && call "".\venv\Scripts\activate.bat"" && set ""CONDUCT_API_BASE=%API_URL%"" && python agent_worker.py"
start %API_URL%
