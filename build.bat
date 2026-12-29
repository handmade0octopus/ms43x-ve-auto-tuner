@echo off
rem Build the standalone MS43XVEAutoTuner.exe (app window + local server).
rem Requires: Python 3.12+ on PATH with `pip install -r requirements.txt pyinstaller pywebview`
setlocal
rem without pywebview the exe would run without any window and could not be closed
python -c "import webview, PyInstaller, fastapi, uvicorn, multipart, datastar_py"
if errorlevel 1 (echo Missing packages: pip install -r requirements.txt pyinstaller pywebview & exit /b 1)
python -m PyInstaller --onefile --noconsole server.py -i icon.ico -n MS43XVEAutoTuner ^
  --add-data "web;web" --add-data "firmware;firmware" --add-data "CHANGELOG.md;." --collect-submodules uvicorn --collect-submodules webview -y
if errorlevel 1 (echo BUILD FAILED & exit /b 1)
echo.
echo Done: dist\MS43XVEAutoTuner.exe  (double-click: app window opens; closing it stops the server)
pause
