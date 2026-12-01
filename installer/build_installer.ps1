# NoFrame Studio — Build Windows Installer (.exe)
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir

# 1. Read APP_VERSION from fs/__init__.py
$InitPy = Get-Content -Path (Join-Path $RootDir "fs\__init__.py") -Raw -Encoding UTF8
if ($InitPy -match 'APP_VERSION\s*=\s*"([^"]+)"') {
    $AppVersion = $Matches[1]
} else {
    throw "Could not parse APP_VERSION from fs/__init__.py"
}

# 2. Stage uv.exe into installer/stage/tools/uv.exe
$UvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $UvCmd) {
    $FallbackUv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (Test-Path $FallbackUv) {
        $UvPath = $FallbackUv
    } else {
        throw "uv.exe not found in PATH or $FallbackUv"
    }
} else {
    $UvPath = $UvCmd.Source
}

$StageTools = Join-Path $ScriptDir "stage\tools"
New-Item -ItemType Directory -Force -Path $StageTools | Out-Null
Copy-Item -Path $UvPath -Destination (Join-Path $StageTools "uv.exe") -Force

# 3. Locate Inno Setup Compiler (ISCC.exe)
$IsccCandidates = @(
    (Get-Command ISCC -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe",
    (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
) | Where-Object { $_ -and (Test-Path $_) }

$Iscc = $IsccCandidates | Select-Object -First 1
if (-not $Iscc) {
    throw "ISCC.exe (Inno Setup 6) not found. Install via: winget install JRSoftware.InnoSetup"
}

# 4. Compile installer & clean up temporary stage
$IssFile = Join-Path $ScriptDir "NoFrameStudio.iss"
Write-Host "[NoFrame Studio] Building installer v$AppVersion using $Iscc ..."
try {
    & $Iscc "/DMyAppVersion=$AppVersion" $IssFile
    if ($LASTEXITCODE -ne 0) {
        throw "ISCC.exe failed with exit code $LASTEXITCODE"
    }
} finally {
    $StageRoot = Join-Path $ScriptDir "stage"
    if (Test-Path $StageRoot) {
        Remove-Item -Path $StageRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$OutExe = Join-Path $RootDir "dist\NoFrameStudio-Setup-$AppVersion.exe"
if (-not (Test-Path $OutExe)) {
    throw "Expected installer output not found: $OutExe"
}

$Info = Get-Item $OutExe
Write-Host ("[NoFrame Studio] Built: {0} ({1:N2} MB)" -f $Info.FullName, ($Info.Length / 1MB))
