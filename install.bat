@echo off
setlocal EnableExtensions
title Grok Floors Desk installer
cd /d "%~dp0"
set "LOG=%~dp0install.log"
echo Grok Floors Desk installer, %DATE% %TIME% > "%LOG%"
echo.
echo ==============================================
echo   Grok Floors Desk installer  (paper only)
echo ==============================================
echo Folder: %~dp0
echo Log:    %LOG%
echo.

if not exist "%~dp0desk_app.py" (
  echo ERROR: desk_app.py is not in this folder.
  echo Unzip the whole ZIP first, open the unzipped folder that contains
  echo desk_app.py, and double-click install.bat there.
  echo ERROR desk_app.py missing in %~dp0 >> "%LOG%"
  goto :fail
)

echo [1/3] Looking for Python 3.11 or newer...
call :findpython
if defined PYEXE goto :havepython

echo Python was not found on this computer.
echo Python not found >> "%LOG%"
where winget >nul 2>nul
if errorlevel 1 goto :manualpython
echo.
choice /C YN /M "Install Python 3.12 now (free, from python.org via winget)"
if errorlevel 2 goto :manualpython
echo Installing Python 3.12, this can take a few minutes...
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements >> "%LOG%" 2>&1
call :findpython
if defined PYEXE goto :havepython
echo Python was installed but this window can't see it yet.
echo Close this window and double-click install.bat again.
goto :fail

:manualpython
echo.
echo Please install Python 3.12 from https://www.python.org/downloads/
echo IMPORTANT: on the first installer screen tick "Add python.exe to PATH".
echo Then double-click install.bat again.
start "" "https://www.python.org/downloads/"
goto :fail

:havepython
echo Found: %PYEXE%
echo Python: %PYEXE% >> "%LOG%"

echo.
echo [2/3] Checking the app can start...
"%PYEXE%" "%~dp0desk_app.py" --selftest >> "%LOG%" 2>&1
if errorlevel 1 (
  echo ERROR: the app could not start. Details:
  type "%LOG%"
  goto :fail
)
echo OK

echo.
echo [3/3] Creating Start Menu and Desktop shortcuts...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -PythonExe "%PYEXE%" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo ERROR: creating shortcuts failed. Details:
  type "%LOG%"
  goto :fail
)
echo OK
echo.
echo Done. Grok Floors Desk is opening now.
echo To pin it: open Start, find "Grok Floors Desk", right-click, Pin to taskbar
echo (Windows 11: Start, All apps, right-click Grok Floors Desk, More, Pin to taskbar).
echo You can also open it any time with "Start Grok Floors Desk.bat" in this folder.
start "" "%PYW%" "%~dp0desk_app.py"
echo.
pause
exit /b 0

:fail
echo.
echo Installation did not finish. Send the text above (or install.log) to Claude.
echo.
pause
exit /b 1

:findpython
set "PYEXE="
for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable) if sys.version_info>=(3,11) else None" 2^>nul') do set "PYEXE=%%i"
if defined PYEXE goto :gotpy
for /f "delims=" %%i in ('python -c "import sys;print(sys.executable) if sys.version_info>=(3,11) else None" 2^>nul') do set "PYEXE=%%i"
if defined PYEXE goto :gotpy
for %%v in (313 312 311) do (
  if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\Python\Python%%v\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python%%v\python.exe"
)
if not defined PYEXE exit /b 0
:gotpy
if /i "%PYEXE%"=="None" set "PYEXE=" & exit /b 0
set "PYW=%PYEXE:python.exe=pythonw.exe%"
if not exist "%PYW%" set "PYW=%PYEXE%"
exit /b 0
