@echo off
rem Double-click to start the Product Scraper web page (opens in your browser).
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)
"%PY%" -m app.webui
if errorlevel 1 (
    echo.
    echo Something went wrong. If packages are missing, run:
    echo     pip install -r requirements.txt -r requirements-app.txt
)
pause
