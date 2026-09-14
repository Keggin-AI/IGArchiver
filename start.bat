@echo off
setlocal
title IGArchiver

cd /d "%~dp0"

rem ----------------------------------------------------------------
rem  IGArchiver one-click setup + launch
rem  1. Finds or installs Python
rem  2. Creates a local virtual environment (first run only)
rem  3. Installs dependencies (first run only)
rem  4. Starts the server and opens the browser
rem ----------------------------------------------------------------

set VENV=.venv
set PY=%VENV%\Scripts\python.exe

echo ============================================================
echo   IGArchiver
echo ============================================================
echo.

rem ---- 1. Locate Python 3.9 - 3.12 -------------------------------
set PYTHON_CMD=
py -3.12 -c "import sys" >nul 2>&1 && set PYTHON_CMD=py -3.12
if not defined PYTHON_CMD py -3.11 -c "import sys" >nul 2>&1 && set PYTHON_CMD=py -3.11
if not defined PYTHON_CMD py -3.10 -c "import sys" >nul 2>&1 && set PYTHON_CMD=py -3.10
if not defined PYTHON_CMD py -3.9 -c "import sys" >nul 2>&1 && set PYTHON_CMD=py -3.9
if not defined PYTHON_CMD python -c "import sys" >nul 2>&1 && set PYTHON_CMD=python

if not defined PYTHON_CMD (
    echo [X] Python 3.9-3.12 not found.
    echo.
    echo     Install Python from https://www.python.org/downloads/
    echo     ^(tick "Add python.exe to PATH" during install^), then
    echo     run this file again.
    echo.
    pause
    exit /b 1
)

for /f "tokens=*" %%v in ('%PYTHON_CMD% -c "import sys; print(sys.version.split()[0])"') do set PYVER=%%v
echo [1/4] Found Python %PYVER%

rem ---- 2. Virtual environment ------------------------------------
if exist "%PY%" (
    echo [2/4] Virtual environment already set up
) else (
    echo [2/4] Creating virtual environment...
    %PYTHON_CMD% -m venv %VENV%
    if errorlevel 1 (
        echo [X] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

rem ---- 3. Dependencies -------------------------------------------
%PY% -c "import flask, curl_cffi, onnxruntime, tokenizers" >nul 2>&1
if errorlevel 1 (
    echo [3/4] Installing dependencies - this can take a few minutes on first run...
    %PY% -m pip install --upgrade pip >nul 2>&1
    %PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [X] Dependency installation failed. Check your internet connection
        echo     and run this file again.
        pause
        exit /b 1
    )
) else (
    echo [3/4] Dependencies already installed
)

rem ---- 4. Launch --------------------------------------------------
echo [4/4] Starting IGArchiver...
echo.
echo     The archive UI will open in your browser.
echo     Close this window to stop the server.
echo.

start "" http://127.0.0.1:5000
%PY% app.py

endlocal
