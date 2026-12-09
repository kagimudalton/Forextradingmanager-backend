# QUANTIS Bridge — one-shot setup for Windows.
# Run from the bridge folder:  powershell -ExecutionPolicy Bypass -File .\setup_bridge.ps1
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Say($m)  { Write-Host "`n==> $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "    OK  $m" -ForegroundColor Green }
function Warn($m) { Write-Host "    !!  $m" -ForegroundColor Yellow }
function Ask($q, $default) {
    $a = Read-Host "$q [$default]"
    if ([string]::IsNullOrWhiteSpace($a)) { return $default } else { return $a.Trim() }
}

Write-Host "QUANTIS Bridge setup" -ForegroundColor White

# ---- 1. Python -----------------------------------------------------------
Say "Checking Python"
$py = $null
foreach ($c in @("py", "python")) {
    if (Get-Command $c -ErrorAction SilentlyContinue) { $py = $c; break }
}
if (-not $py) {
    Warn "Python not found. Installing with winget (this can take a minute)..."
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "winget is not available. Install Python from https://www.python.org/downloads/ (tick 'Add Python to PATH'), then run this script again." -ForegroundColor Red
        exit 1
    }
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
    Write-Host "`nPython installed. CLOSE this window, open a NEW PowerShell, and run the same command again." -ForegroundColor Yellow
    exit 0
}
Ok "Using '$py' ($(& $py --version))"

# ---- 2. MetaTrader5 package ----------------------------------------------
Say "Installing the MetaTrader5 package"
& $py -m pip install --quiet --upgrade pip
& $py -m pip install --quiet MetaTrader5
if ($LASTEXITCODE -ne 0) { Write-Host "pip install failed. Check your internet and run again." -ForegroundColor Red; exit 1 }
Ok "MetaTrader5 installed"

# ---- 3. Settings (.env) --------------------------------------------------
Say "Creating your settings"
$envPath = Join-Path $PSScriptRoot ".env"
$existingKey = $null
if (Test-Path $envPath) {
    $line = Get-Content $envPath | Where-Object { $_ -match '^BRIDGE_KEY=' } | Select-Object -First 1
    if ($line) { $existingKey = $line.Substring(11).Trim() }
}
if ($existingKey -and $existingKey -ne "paste-your-long-random-secret-here") {
    $key = $existingKey
    Ok "Keeping your existing secret key"
} else {
    $key = ([guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N"))
    Ok "Generated a new secret key"
}
$backend = Ask "Backend URL" "https://forextradingmanager-backend.onrender.com"
$backend = $backend.TrimEnd('/')
$suffix  = Ask "Symbol suffix (Exness Standard = m, Pro/Raw/Zero = leave empty, type none)" "m"
if ($suffix -eq "none") { $suffix = "" }
$maxlot  = Ask "Largest single order the bridge may place (lots)" "0.10"

$lines = @(
    "BACKEND_URL=$backend",
    "BRIDGE_KEY=$key",
    "SYMBOL_SUFFIX=$suffix",
    "SYMBOL_MAP={}",
    "MAX_LOT=$maxlot",
    "ALLOW_LIVE=0",
    "ALLOW_TRADING=1"
)
[System.IO.File]::WriteAllLines($envPath, $lines, (New-Object System.Text.UTF8Encoding($false)))
Ok "Saved settings to .env (keep this file private)"

# ---- 4. Secret -> Render -------------------------------------------------
Say "Add the secret key to Render"
try { Set-Clipboard -Value $key; Ok "The key is copied to your clipboard" } catch { }
Write-Host ""
Write-Host "  1. Open your backend service on Render > Environment" -ForegroundColor White
Write-Host "  2. Add variable   BRIDGE_SECRET   with this value (paste it):" -ForegroundColor White
Write-Host ""
Write-Host "     $key" -ForegroundColor Green
Write-Host ""
Write-Host "  3. If METAAPI_TOKEN exists there, delete it." -ForegroundColor White
Write-Host "  4. Save, and wait until Render shows 'Live' again." -ForegroundColor White
Write-Host ""
Read-Host "Press Enter once Render is Live"

# ---- 5. Check the link to Render ----------------------------------------
Say "Testing the connection to your backend"
$linked = $false
for ($i = 1; $i -le 6 -and -not $linked; $i++) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri "$backend/api/bridge/poll?wait=1" `
             -Headers @{ "X-Bridge-Key" = $key } -TimeoutSec 60
        if ($r.StatusCode -eq 200) { $linked = $true; Ok "Backend accepted the secret key" }
    } catch {
        $code = $null
        if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        if ($code -eq 401) { Write-Host "Backend says the key is WRONG. BRIDGE_SECRET on Render must equal the key above exactly." -ForegroundColor Red; break }
        elseif ($code -eq 404) { Warn "Backend doesn't have the bridge code yet. Push the updated backend and wait for Render to go Live. Retry $i/6..."; Start-Sleep -Seconds 15 }
        elseif ($code -eq 503) { Warn "Backend is up but BRIDGE_SECRET isn't active yet (still redeploying?). Retry $i/6..."; Start-Sleep -Seconds 15 }
        else { Warn "Could not reach the backend ($($_.Exception.Message)). It may be waking up. Retry $i/6..."; Start-Sleep -Seconds 15 }
    }
}
if (-not $linked) {
    Write-Host "Could not confirm the connection. Fix the problem above, then run this script again (your key is kept)." -ForegroundColor Red
    exit 1
}

# ---- 6. MT5 and sleep ----------------------------------------------------
Say "Checking MetaTrader 5"
if (Get-Process -Name terminal64 -ErrorAction SilentlyContinue) { Ok "MT5 is running" }
else { Warn "MT5 is NOT running. Open it and log in to your DEMO account before the bridge starts." }
Write-Host "    In MT5: Tools > Options > Expert Advisors > tick 'Allow algorithmic trading'." -ForegroundColor Gray

$sleep = Read-Host "Stop this PC from sleeping while plugged in, so the bridge keeps running? (y/n) [y]"
if ($sleep -ne "n") {
    powercfg /change standby-timeout-ac 0 | Out-Null
    powercfg /change hibernate-timeout-ac 0 | Out-Null
    Ok "Sleep disabled while on power"
}

# ---- 7. Start ------------------------------------------------------------
Say "Starting the bridge"
Write-Host "You should see:  MT5 connected ... type=demo   and   Trading ENABLED" -ForegroundColor White
Write-Host "Leave this window open. Next time, just double-click start_bridge.bat`n" -ForegroundColor White
& $py .\quantis_bridge.py
