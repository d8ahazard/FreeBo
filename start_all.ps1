# FreeBo full-stack launcher (Windows): Ollama cortex warm -> VLM eyes -> the app, in order, with health
# checks. Guards against duplicate instances (the June 28 double-VLM). Usage:  ./start_all.ps1
# The app itself then boot-auto-arms the robot control plane (AUTOBOT_AUTO_ARM) — no manual ceremony.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

$AppPort = if ($env:AUTOBOT_PORT) { $env:AUTOBOT_PORT } else { "8200" }
$VlmPort = if ($env:VLM_PORT) { $env:VLM_PORT } else { "8360" }
$Cortex  = if ($env:AUTOBOT_AI_MODEL) { $env:AUTOBOT_AI_MODEL } else {
    $m = Select-String -Path (Join-Path $root ".env") -Pattern '^AUTOBOT_AI_MODEL=(.+)$' -ErrorAction SilentlyContinue
    if ($m) { $m.Matches[0].Groups[1].Value.Trim() } else { "qwen3:30b" }
}

function Wait-Healthy([string]$Name, [string]$Url, [int]$TimeoutS) {
    $deadline = (Get-Date).AddSeconds($TimeoutS)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -eq 200) { Write-Host "[start_all] $Name healthy ($Url)"; return $true }
        } catch { }
        Start-Sleep -Seconds 2
    }
    Write-Warning "[start_all] $Name did NOT become healthy within ${TimeoutS}s ($Url)"
    return $false
}

# ---- 1. Ollama up + cortex model warm (KEEP_ALIVE should be -1 in the user env so it stays resident) ----
Write-Host "[start_all] checking Ollama..."
try {
    Invoke-WebRequest -Uri "http://localhost:11434/api/version" -UseBasicParsing -TimeoutSec 5 | Out-Null
} catch {
    Write-Host "[start_all] Ollama not responding - starting it"
    Start-Process "ollama" -ArgumentList "serve" -WindowStyle Hidden
    if (-not (Wait-Healthy "Ollama" "http://localhost:11434/api/version" 30)) { exit 1 }
}
Write-Host "[start_all] warming cortex model '$Cortex' (first load can take a minute)..."
try {
    $body = @{ model = $Cortex; prompt = ""; keep_alive = -1 } | ConvertTo-Json
    Invoke-RestMethod -Uri "http://localhost:11434/api/generate" -Method Post -Body $body `
        -ContentType "application/json" -TimeoutSec 300 | Out-Null
    Write-Host "[start_all] cortex resident."
} catch { Write-Warning "[start_all] cortex warm-up failed: $_ (the app will trigger a load on first use)" }

# ---- 2. VLM eyes service (run_vlm.ps1 kills any prior instance first - no duplicate spawn) ----
$vlmUp = $false
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:$VlmPort/health" -UseBasicParsing -TimeoutSec 3
    if ($r.StatusCode -eq 200) { $vlmUp = $true; Write-Host "[start_all] VLM eyes already healthy - leaving it." }
} catch { }
if (-not $vlmUp) {
    Write-Host "[start_all] starting VLM eyes service..."
    Start-Process "powershell" -ArgumentList "-NoProfile", "-File", (Join-Path $root "scripts\run_vlm.ps1") `
        -WindowStyle Hidden
    # First-ever start JIT-compiles Triton kernels (~90s); later starts ~15s + model load.
    if (-not (Wait-Healthy "VLM eyes" "http://127.0.0.1:$VlmPort/health" 300)) {
        Write-Warning "[start_all] continuing without eyes - the cortex falls back to direct camera vision"
    }
}

# ---- 3. The app (kill any prior instance + its RTM sidecar so exactly ONE session owns the robot) ----
Write-Host "[start_all] stopping any prior app/sidecar instance..."
Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*-m autobot*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*rtm_sidecar*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2

Write-Host "[start_all] starting the app (python -m autobot)..."
Start-Process "python" -ArgumentList "-m", "autobot" -WorkingDirectory $root -WindowStyle Hidden
if (-not (Wait-Healthy "app" "http://127.0.0.1:$AppPort/api/state" 90)) { exit 1 }

Write-Host ""
Write-Host "[start_all] stack is up:"
Write-Host "  app      http://127.0.0.1:$AppPort  (boot auto-arm runs in the background; watch the UI readiness)"
Write-Host "  eyes     http://127.0.0.1:$VlmPort/health"
Write-Host "  cortex   $Cortex on Ollama (resident)"
