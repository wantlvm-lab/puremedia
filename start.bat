@echo off
setlocal enabledelayedexpansion

set "ROOT_DIR=%~dp0"
if "%PUREMEDIA_MODE%"=="" set "PUREMEDIA_MODE=local"
if "%PORT%"=="" set "PORT=8765"
if "%HOST%"=="" (
  if /I "%PUREMEDIA_MODE%"=="public" (
    set "HOST=0.0.0.0"
  ) else (
    set "HOST=127.0.0.1"
  )
)

if not exist "%ROOT_DIR%.venv\Scripts\python.exe" (
  echo [PureMedia] Initializing Python virtual environment...
  python -m venv "%ROOT_DIR%.venv"
  if errorlevel 1 (
    echo [Error] Python 3.11+ is required and must be on PATH.
    exit /b 1
  )
  "%ROOT_DIR%.venv\Scripts\python.exe" -m pip install --upgrade pip
  "%ROOT_DIR%.venv\Scripts\pip.exe" install -e "%ROOT_DIR%"
)

where ffmpeg >nul 2>&1
if errorlevel 1 (
  echo [Warning] FFmpeg not found on PATH. YouTube HD merge and X GIF export require FFmpeg.
)

echo [PureMedia] Starting (%PUREMEDIA_MODE% mode): http://%HOST%:%PORT%
if /I "%PUREMEDIA_MODE%"=="public" (
  "%ROOT_DIR%.venv\Scripts\uvicorn.exe" backend.main:app --host %HOST% --port %PORT%
) else (
  "%ROOT_DIR%.venv\Scripts\uvicorn.exe" backend.main:app --host %HOST% --port %PORT% --reload
)
