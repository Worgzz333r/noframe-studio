# NoFrame Studio - Build Native Win32 Launcher (NoFrameStudio.exe)
param(
    [string]$OutPath = "",
    [switch]$CopyToRoot
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir

if (-not $OutPath) {
    $OutPath = Join-Path $RootDir "dist\NoFrameStudio.exe"
}
$OutDir = Split-Path -Parent $OutPath
if ($OutDir -and -not (Test-Path $OutDir)) {
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
}

# 1. Read APP_VERSION from fs/__init__.py
$InitPy = Get-Content -Path (Join-Path $RootDir "fs\__init__.py") -Raw -Encoding UTF8
if ($InitPy -match 'APP_VERSION\s*=\s*"([^"]+)"') {
    $AppVersion = $Matches[1]
} else {
    throw "Could not parse APP_VERSION from fs/__init__.py"
}
if ($AppVersion -match '^(\d+)\.(\d+)\.(\d+)') {
    $VerMajor = $Matches[1]
    $VerMinor = $Matches[2]
    $VerPatch = $Matches[3]
} else {
    $VerMajor = "0"
    $VerMinor = "1"
    $VerPatch = "0"
}

# 2. Locate vcvars64.bat via vswhere.exe
$VsWhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
$VsInstall = ""
if (Test-Path $VsWhere) {
    $VsInstall = (& $VsWhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath | Select-Object -First 1)
}
$VcVars = ""
if ($VsInstall) {
    $cand = Join-Path $VsInstall "VC\Auxiliary\Build\vcvars64.bat"
    if (Test-Path $cand) { $VcVars = $cand }
}
if (-not $VcVars) {
    $fallbacks = @(
        Get-ChildItem "${env:ProgramFiles}\Microsoft Visual Studio" -Recurse -Filter "vcvars64.bat" -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
    ) | Where-Object { $_ }
    if ($fallbacks) { $VcVars = $fallbacks[0] }
}
if (-not $VcVars) {
    throw "MSVC vcvars64.bat not found. Install Visual Studio Build Tools (C++ x64)."
}

# 3. Compile resource + C source inside a temporary folder
$TempBuild = Join-Path ([System.IO.Path]::GetTempPath()) ("fs_launcher_build_" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $TempBuild | Out-Null
try {
    $CFile = Join-Path $ScriptDir "NoFrameStudio.c"
    $RcFile = Join-Path $ScriptDir "NoFrameStudio.rc"
    $ResFile = Join-Path $TempBuild "NoFrameStudio.res"
    $ObjFile = Join-Path $TempBuild "NoFrameStudio.obj"

    Write-Host "[NoFrame Studio] Building native launcher v$AppVersion ..."
    $Batch = "call `"$VcVars`" >nul && rc.exe /nologo /dFS_VER_MAJOR=$VerMajor /dFS_VER_MINOR=$VerMinor /dFS_VER_PATCH=$VerPatch /dFS_VER_STR=$AppVersion /fo `"$ResFile`" `"$RcFile`" && cl.exe /nologo /O2 /W4 /MT /DNDEBUG /DUNICODE /D_UNICODE `"$CFile`" `"$ResFile`" /Fo`"$ObjFile`" /Fe`"$OutPath`" /link /SUBSYSTEM:WINDOWS user32.lib shell32.lib"
    cmd.exe /d /s /c $Batch
    if ($LASTEXITCODE -ne 0) {
        throw "Launcher build failed with exit code $LASTEXITCODE"
    }
} finally {
    if (Test-Path $TempBuild) {
        Remove-Item -Recurse -Force $TempBuild -ErrorAction SilentlyContinue
    }
}

if (-not (Test-Path $OutPath) -or (Get-Item $OutPath).Length -le 0) {
    throw "Expected launcher output not found or empty: $OutPath"
}

$Info = Get-Item $OutPath
Write-Host ("[NoFrame Studio] Built launcher: {0} ({1:N1} KB)" -f $Info.FullName, ($Info.Length / 1KB))

if ($CopyToRoot) {
    $RootExe = Join-Path $RootDir "NoFrameStudio.exe"
    Copy-Item -Force -Path $OutPath -Destination $RootExe
    Write-Host ("[NoFrame Studio] Copied launcher to: {0}" -f $RootExe)
}
