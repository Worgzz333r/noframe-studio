# Filthy Studios — майстер установки (PowerShell, WinForms).
# Режими:
#   powershell -ExecutionPolicy Bypass -File install.ps1                # GUI-майстер
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Auto -DryRun  # перевірка без записів
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Auto -SkipVenv -NoShortcuts
# Логіка: перевірки стека → копіювання коду в цільову папку → app_config.json
# → venv (створення + pip install requirements.txt з cu130 index) → ярлики → запуск.
param(
    [string]$TargetDir = "",
    [string]$ComfyDir = "",
    [string]$LlmDir = "",
    [switch]$Auto,        # headless: без GUI, усі рішення за дефолтами
    [switch]$DryRun,      # нічого не писати — тільки перевірки і план
    [switch]$SkipVenv,    # не створювати/не оновлювати venv (для тестів)
    [switch]$NoShortcuts
)

$ErrorActionPreference = "Stop"
$SourceDir = Split-Path -Parent $PSScriptRoot   # папка репо (батько installer\)

# ---------- файл-копії коду ----------
$AppFiles = @("app_comfy.py","comfy_api.py","history.py","enhancer.py",
              "ui_history.py","fs_config.py","fs_common.py","qwen_tab.py",
              "mask_canvas.py","convert_uc_convrot.py","requirements.txt",
              "qwen_enhancer_prompt.txt","app_config.example.json",
              "start_studio.bat","start.bat","restart_interface.bat",
              "filthy_studios.vbs","launch_comfy_hidden.vbs","filthy.ico","startup.html")
$AppDirs  = @("design","static","tests")

# ---------- перевірки стека ----------
$ModelsCheck = @(
    @{ Rel = "models\diffusion_models\qwen_image_2.1_int8_convrot.safetensors"; Desc = "Qwen 2.1 int8 (штатна)" },
    @{ Rel = "models\diffusion_models\qwen-image-2.1-UC-Q4_K_M-int8.safetensors"; Desc = "UC int8 (uncensored, дефолт)" },
    @{ Rel = "models\text_encoders\qwen3vl_8b_w4a8.safetensors"; Desc = "Text encoder" },
    @{ Rel = "models\vae\qwen_image_2.1_vae_bf16.safetensors"; Desc = "VAE" },
    @{ Rel = "models\loras\chatrlabs-omni-lora-v0.1-bf16.safetensors"; Desc = "LoRA uncensor (опційна)" }
)
$LlmCheck = @(
    @{ Rel = "llama-server.exe"; Desc = "llama-server" },
    @{ Rel = "models\Qwen3-VL-4B-Q4_K_M.gguf"; Desc = "Qwen3-VL 4B (enhancer)" },
    @{ Rel = "models\mmproj-F16.gguf"; Desc = "mmproj для VLM" }
)

function Get-CheckResults {
    param([string]$Comfy, [string]$Llm)
    $out = @()
    $py = Get-Command python -ErrorAction SilentlyContinue
    $out += @{ Ok = ($null -ne $py); Desc = "Python у PATH"; Fix = "встанови Python 3.10+ з python.org (Add to PATH)" }
    foreach ($m in $ModelsCheck) {
        $p = Join-Path $Comfy $m.Rel
        $out += @{ Ok = (Test-Path $p); Desc = "ComfyUI: $($m.Desc)"; Fix = $p }
    }
    foreach ($m in $LlmCheck) {
        $p = Join-Path $Llm $m.Rel
        $out += @{ Ok = (Test-Path $p); Desc = "Sidecar: $($m.Desc)"; Fix = $p }
    }
    return $out
}

function Write-Config {
    param([string]$Dir, [string]$Comfy, [string]$Llm)
    $json = [ordered]@{ comfy_dir = $Comfy; llm_dir = $Llm }
    $json | ConvertTo-Json | Set-Content -Path (Join-Path $Dir "app_config.json") -Encoding UTF8
}

function Copy-AppCode {
    param([string]$Target)
    foreach ($f in $AppFiles) {
        $src = Join-Path $SourceDir $f
        if (Test-Path $src) { Copy-Item $src -Destination $Target -Force }
    }
    foreach ($d in $AppDirs) {
        $src = Join-Path $SourceDir $d
        if (Test-Path $src) { Copy-Item $src -Destination $Target -Recurse -Force }
    }
}

function New-Shortcuts {
    param([string]$Target)
    $ws = New-Object -ComObject WScript.Shell
    foreach ($pair in @(@("Filthy Studios", [Environment]::GetFolderPath("Desktop")),
                        @("Filthy Studios", [Environment]::GetFolderPath("Programs")))) {
        $lnk = $ws.CreateShortcut((Join-Path $pair[1] "$($pair[0]).lnk"))
        $lnk.TargetPath = "wscript.exe"
        $lnk.Arguments  = '"' + (Join-Path $Target "filthy_studios.vbs") + '"'
        $lnk.WorkingDirectory = $Target
        $lnk.IconLocation = Join-Path $Target "filthy.ico"
        $lnk.Save()
    }
}

function Start-Install {
    # головний прогін; повертає підсумковий текст
    $log = New-Object System.Collections.Generic.List[string]
    if (-not (Test-Path $TargetDir)) { New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null }

    if ($DryRun) { $log.Add("[DRY RUN] записи не виконуються") }

    $checks = Get-CheckResults -Comfy $ComfyDir -Llm $LlmDir
    $bad = @($checks | Where-Object { -not $_.Ok })
    foreach ($c in $checks) {
        $log.Add(("{0} {1}" -f ($(if ($c.Ok) {"[OK] "} else {"[!!] "})), $c.Desc))
    }
    if ($bad.Count -gt 0) {
        foreach ($b in $bad) { $log.Add("   → " + $b.Fix) }
    }

    if (-not $DryRun) {
        $log.Add("Копіювання коду → $TargetDir")
        Copy-AppCode -Target $TargetDir
        $log.Add("app_config.json ← comfy_dir=$ComfyDir, llm_dir=$LlmDir")
        Write-Config -Dir $TargetDir -Comfy $ComfyDir -Llm $LlmDir

        $venvPython = Join-Path $TargetDir ".venv\Scripts\python.exe"
        if (-not $SkipVenv) {
            if (-not (Test-Path $venvPython)) {
                $log.Add("Створення venv (це разово, кілька хвилин на torch)…")
                & python -m venv (Join-Path $TargetDir ".venv") 2>&1 | ForEach-Object { $log.Add("  venv: $_") }
            }
            if (Test-Path $venvPython) {
                $log.Add("pip install -r requirements.txt (cu130 index)…")
                & $venvPython -m pip install -r (Join-Path $TargetDir "requirements.txt") `
                    --extra-index-url https://download.pytorch.org/whl/cu130 --quiet 2>&1 |
                    Select-Object -Last 3 | ForEach-Object { $log.Add("  pip: $_") }
            } else {
                $log.Add("[!!] venv не створився — python у PATH відсутній")
            }
        } else {
            $log.Add("venv пропущено (-SkipVenv)")
        }

        if (-not $NoShortcuts) {
            $log.Add("Ярлики: Робочий стіл + Меню Пуск")
            New-Shortcuts -Target $TargetDir
        }
        $log.Add("ГОТОВО. Запуск: " + (Join-Path $TargetDir "start_studio.bat"))
    }
    return $log
}

# ---------- headless / GUI ----------
if (-not $ComfyDir) { $ComfyDir = "D:\AI\ComfyUI" }
if (-not $LlmDir)   { $LlmDir   = "D:\AI\llm" }
if (-not $TargetDir) { $TargetDir = "D:\AI\imagegen" }

if ($Auto) {
    $res = Start-Install
    $res | ForEach-Object { Write-Host $_ }
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$form = New-Object System.Windows.Forms.Form
$form.Text = "Filthy Studios — майстер установки"
$form.Size = New-Object System.Drawing.Size(720, 560)
$form.FormBorderStyle = "FixedDialog"
$form.StartPosition = "CenterScreen"

$lblTitle = New-Object System.Windows.Forms.Label
$lblTitle.Text = "Встановлення NoFrame Studio (FastAPI UI + ComfyUI + sidecar-LLM)"
$lblTitle.Font = New-Object System.Drawing.Font("Segoe UI", 12, [System.Drawing.FontStyle]::Bold)
$lblTitle.Location = New-Object System.Drawing.Point(20, 15)
$lblTitle.Size = New-Object System.Drawing.Size(660, 30)
$form.Controls.Add($lblTitle)

function Add-FieldRow {
    param($Y, $LabelText, $Initial)
    $l = New-Object System.Windows.Forms.Label
    $l.Text = $LabelText; $l.Location = New-Object System.Drawing.Point(20, $Y)
    $l.Size = New-Object System.Drawing.Size(180, 23)
    $t = New-Object System.Windows.Forms.TextBox
    $t.Text = $Initial; $t.Location = New-Object System.Drawing.Point(205, ($Y - 2))
    $t.Size = New-Object System.Drawing.Size(470, 23)
    $form.Controls.Add($l); $form.Controls.Add($t)
    return $t
}
$tTarget = Add-FieldRow 60 "Папка застосунку:" $TargetDir
$tComfy  = Add-FieldRow 92 "Папка ComfyUI:" $ComfyDir
$tLlm    = Add-FieldRow 124 "Папка sidecar-LLM:" $LlmDir

$chkVenv = New-Object System.Windows.Forms.CheckBox
$chkVenv.Text = "Створити venv і встановити залежності (torch cu130 — довго)"
$chkVenv.Checked = $true; $chkVenv.Location = New-Object System.Drawing.Point(20, 160)
$chkVenv.Size = New-Object System.Drawing.Size(640, 24)
$form.Controls.Add($chkVenv)
$chkShort = New-Object System.Windows.Forms.CheckBox
$chkShort.Text = "Створити ярлики (Робочий стіл + Меню Пуск)"
$chkShort.Checked = $true; $chkShort.Location = New-Object System.Drawing.Point(20, 186)
$chkShort.Size = New-Object System.Drawing.Size(640, 24)
$form.Controls.Add($chkShort)

$logBox = New-Object System.Windows.Forms.TextBox
$logBox.Multiline = $true; $logBox.ReadOnly = $true
$logBox.ScrollBars = "Vertical"; $logBox.Font = New-Object System.Drawing.Font("Consolas", 9)
$logBox.Location = New-Object System.Drawing.Point(20, 220)
$logBox.Size = New-Object System.Drawing.Size(655, 240)
$form.Controls.Add($logBox)

$btnInstall = New-Object System.Windows.Forms.Button
$btnInstall.Text = "Встановити"
$btnInstall.Location = New-Object System.Drawing.Point(455, 470)
$btnInstall.Size = New-Object System.Drawing.Size(220, 40)
$form.Controls.Add($btnInstall)

$btnInstall.Add_Click({
    $script:TargetDir = $tTarget.Text.Trim()
    $script:ComfyDir = $tComfy.Text.Trim()
    $script:LlmDir = $tLlm.Text.Trim()
    if ($chkVenv.Checked) { $script:SkipVenv = $false } else { $script:SkipVenv = $true }
    if ($chkShort.Checked) { $script:NoShortcuts = $false } else { $script:NoShortcuts = $true }
    $btnInstall.Enabled = $false
    $logBox.AppendText("Встановлення…`r`n")
    foreach ($line in (Start-Install)) { $logBox.AppendText($line + "`r`n") }
    $btnInstall.Enabled = $true
})

$form.ShowDialog() | Out-Null
