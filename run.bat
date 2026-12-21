@echo off
rem SCADALGERIA Client Emulator launcher for Windows.
rem Installs uv (user-local, no admin) when it is missing, then runs the emulator with
rem a uv-managed Python that includes Tkinter. Safe to run every time (double-click it).
setlocal
cd /d "%~dp0"

set "UV="
where uv >nul 2>nul && set "UV=uv"
if not defined UV if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV=%USERPROFILE%\.cargo\bin\uv.exe"
if not defined UV (
    echo uv not found: installing it for this user ^(https://docs.astral.sh/uv/^) ...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$env:UV_NO_MODIFY_PATH='1'; irm https://astral.sh/uv/install.ps1 | iex"
    if errorlevel 1 goto :failed
    set "UV=%USERPROFILE%\.local\bin\uv.exe"
)

"%UV%" run --frozen scadalgeria_client_emulator.py %*
if errorlevel 1 goto :failed
exit /b 0

:failed
echo.
echo The emulator could not start. See the messages above.
pause
exit /b 1
