# NoFrame Studio - Build Windows Installer (.exe)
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

# 2. Locate uv.exe (pass path directly to ISCC without temporary staging copy)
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

# 4. Build native Win32 launcher (NoFrameStudio.exe)
$LauncherBuild = Join-Path $RootDir "launcher\build_launcher.ps1"
$LauncherExe = Join-Path $RootDir "dist\NoFrameStudio.exe"
Write-Host "[NoFrame Studio] Building native launcher..."
& powershell -ExecutionPolicy Bypass -File $LauncherBuild -OutPath $LauncherExe
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $LauncherExe)) {
    throw "Native launcher build failed with exit code $LASTEXITCODE"
}

# 5. Compile installer
$IssFile = Join-Path $ScriptDir "NoFrameStudio.iss"
Write-Host "[NoFrame Studio] Building installer v$AppVersion using $Iscc ..."
& $Iscc "/DMyAppVersion=$AppVersion" "/DUvExePath=$UvPath" "/DLauncherExePath=$LauncherExe" $IssFile
if ($LASTEXITCODE -ne 0) {
    throw "ISCC.exe failed with exit code $LASTEXITCODE"
}

$OutExe = Join-Path $RootDir "dist\NoFrameStudio-Setup-$AppVersion.exe"
if (-not (Test-Path $OutExe)) {
    throw "Expected installer output not found: $OutExe"
}

$Info = Get-Item $OutExe
$Hash = (Get-FileHash -Path $Info.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
$SumsPath = Join-Path $RootDir "dist\SHA256SUMS.txt"
[System.IO.File]::WriteAllText($SumsPath, "$Hash  $($Info.Name)`n", [System.Text.UTF8Encoding]::new($false))

Write-Host ("[NoFrame Studio] Built: {0} ({1:N2} MB)" -f $Info.FullName, ($Info.Length / 1MB))
Write-Host ("[NoFrame Studio] SHA256: {0}" -f $Hash)
