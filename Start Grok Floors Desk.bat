@echo off
rem Opens Grok Floors Desk with a console window, so any error is visible.
cd /d "%~dp0"
where py >nul 2>nul && (py -3 "%~dp0desk_app.py" & goto :end)
python "%~dp0desk_app.py"
:end
if errorlevel 1 pause
