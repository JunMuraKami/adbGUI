@echo off
setlocal
cd /d "%~dp0"
echo ============================================================
echo  Build adb_gui.exe  (adb / fastboot are bundled inside)
echo ============================================================
echo.

rem --- find Python (the Microsoft Store stub does not count) ---
set "PY="
python --version >nul 2>&1 && set "PY=python"
if not defined PY (
    py -3 --version >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
    echo [ERROR] Python was not found.
    echo Install Python 3.9 or later from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" in the installer.
    goto :end
)
echo Using: %PY%
%PY% --version
echo.

rem --- 1) platform-tools: download from Google if missing ---
if not exist "platform-tools\adb.exe" (
    echo Downloading platform-tools ...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri 'https://dl.google.com/android/repository/platform-tools-latest-windows.zip' -OutFile 'platform-tools.zip'"
    if errorlevel 1 goto :error
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Path 'platform-tools.zip' -DestinationPath '.' -Force"
    if errorlevel 1 goto :error
    del platform-tools.zip
)
if not exist "platform-tools\adb.exe" (
    echo [ERROR] platform-tools\adb.exe not found.
    goto :error
)

rem --- 2) packages ---
echo Installing PyQt6 and PyInstaller ...
%PY% -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto :error

rem --- 3) build ---
echo Building exe ...
if exist "adb_gui.ico" (
    %PY% -m PyInstaller --noconsole --onefile --name adb_gui --icon adb_gui.ico --add-data "adb_gui.ico;." --add-data "platform-tools;platform-tools" adb_gui.py
) else (
    echo adb_gui.ico not found - building without an icon.
    %PY% -m PyInstaller --noconsole --onefile --name adb_gui --add-data "platform-tools;platform-tools" adb_gui.py
)
if errorlevel 1 goto :error

echo.
echo DONE: dist\adb_gui.exe
echo Copy this single exe to any PC. Python and adb are not required there.
goto :end

:error
echo.
echo [FAILED] Please check the messages above.

:end
echo.
pause
