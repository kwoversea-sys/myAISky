@echo off
chcp 65001 > nul
REM myAISky backend launcher (project root)
cd /d "%~dp0"

if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"

python -c "import fastapi, uvicorn, requests, dotenv" 2>nul || (
    echo [myAISky] Installing dependencies...
    python -m pip install -r requirements.txt || goto :error
)

echo [myAISky] Dashboard: http://127.0.0.1:8000/
echo [myAISky] API docs : http://127.0.0.1:8000/docs
python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
goto :eof

:error
echo [myAISky] Failed to install dependencies.
pause
