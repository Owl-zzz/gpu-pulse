@echo off
chcp 65001 >nul
set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "PROJECT_DIR=%%~fI"

if exist "%PROJECT_DIR%\GPU Pulse.exe" (
    start "" "%PROJECT_DIR%\GPU Pulse.exe"
    exit /b 0
)

cd /d "%PROJECT_DIR%"
python gpu-pulse open
