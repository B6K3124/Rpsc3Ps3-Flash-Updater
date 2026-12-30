@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0psn_update_manager.py" gui
) else (
    python "%~dp0psn_update_manager.py" gui
)
