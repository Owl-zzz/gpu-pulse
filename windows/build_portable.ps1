# Build a completely self-contained Windows portable package (no Python needed on target PC).
# Requires: Python 3.9+, PyInstaller (`pip install pyinstaller`), and Windows built-in .NET 4.x csc.exe.

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$DistRoot = Join-Path $ProjectDir "dist"
$StageDir = Join-Path $DistRoot "GPU-Pulse-Windows-x64"
$ZipPath = Join-Path $DistRoot "GPU-Pulse-Windows-x64.zip"

Write-Host "[1/4] Preparing staging directory..."
if (Test-Path $StageDir) { Remove-Item -Recurse -Force $StageDir }
if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
New-Item -ItemType Directory -Path $StageDir | Out-Null

Write-Host "[2/4] Bundling standalone gpu-pulse-server.exe with PyInstaller..."
Push-Location $ProjectDir
try {
    $WebDir = Join-Path $ProjectDir "web"
    $AgentFile = Join-Path $ProjectDir "agent\gpu_agent.py"
    $EntryFile = Join-Path $ProjectDir "server\main.py"
    python -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --noconsole `
        --name "gpu-pulse-server" `
        --paths "$ProjectDir" `
        --hidden-import "agent.gpu_agent" `
        --add-data "$WebDir;web" `
        --add-data "$AgentFile;agent" `
        --distpath $StageDir `
        --workpath (Join-Path $ProjectDir "build\pyinstaller") `
        --specpath (Join-Path $ProjectDir "build") `
        "$EntryFile"
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

Write-Host "[3/4] Compiling native Windows system tray app (GPU Pulse.exe)..."
$Csc = Join-Path $env:SystemRoot "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path $Csc)) {
    $Csc = Join-Path $env:SystemRoot "Microsoft.NET\Framework\v4.0.30319\csc.exe"
}
if (-not (Test-Path $Csc)) {
    throw "Could not find .NET Framework 4.x csc.exe"
}

$TrayExe = Join-Path $StageDir "GPU Pulse.exe"
$IconPath = Join-Path $ScriptDir "app.ico"
$CscArgs = @(
    "/nologo",
    "/optimize+",
    "/target:winexe",
    "/codepage:65001",
    "/reference:System.Windows.Forms.dll",
    "/reference:System.Drawing.dll",
    "/reference:System.Web.Extensions.dll",
    "/out:$TrayExe"
)
if (Test-Path $IconPath) {
    $CscArgs += "/win32icon:$IconPath"
}
$CscArgs += (Join-Path $ScriptDir "GPUPulseTray.cs")

& $Csc @CscArgs
if ($LASTEXITCODE -ne 0) {
    throw "csc.exe failed with exit code $LASTEXITCODE"
}

Write-Host "[4/4] Copying config template, agent, and creating ZIP..."
Copy-Item (Join-Path $ProjectDir "config.example.json") (Join-Path $StageDir "config.example.json")
Copy-Item (Join-Path $ProjectDir "README.md") (Join-Path $StageDir "README.md")
New-Item -ItemType Directory -Path (Join-Path $StageDir "agent") | Out-Null
Copy-Item (Join-Path $ProjectDir "agent\gpu_agent.py") (Join-Path $StageDir "agent\gpu_agent.py")

Compress-Archive -Path "$StageDir\*" -DestinationPath $ZipPath -Force
Write-Host "Done! Portable package created at: $ZipPath"
