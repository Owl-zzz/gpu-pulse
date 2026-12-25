@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "PROJECT_DIR=%%~fI"
set "OUT_EXE=%PROJECT_DIR%\GPU Pulse.exe"

set "CSC=%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%SystemRoot%\Microsoft.NET\Framework\v4.0.30319\csc.exe"

if not exist "%CSC%" (
    echo [ERROR] 未找到 .NET Framework 4.x 编译器 csc.exe。
    echo 请直接使用 windows\GPU-Pulse.bat 启动，或从 GitHub Releases 下载免安装压缩包。
    pause
    exit /b 1
)

echo [1/2] 正在编译原生 Windows 托盘程序 GPU Pulse.exe ...
set "ICON_FLAG="
if exist "%SCRIPT_DIR%app.ico" set "ICON_FLAG=/win32icon:%SCRIPT_DIR%app.ico"

"%CSC%" /nologo /optimize+ /target:winexe /codepage:65001 ^
    %ICON_FLAG% ^
    /reference:System.Windows.Forms.dll ^
    /reference:System.Drawing.dll ^
    /reference:System.Web.Extensions.dll ^
    /out:"%OUT_EXE%" ^
    "%SCRIPT_DIR%GPUPulseTray.cs"

if errorlevel 1 (
    echo [ERROR] 编译失败。
    pause
    exit /b 1
)

echo [2/2] 编译成功：%OUT_EXE%
echo.
echo 现在可以双击项目根目录的 "GPU Pulse.exe" 启动！
echo （支持系统托盘一键启动/停止、打开网页、配置开机自启）
endlocal
