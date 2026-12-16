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
# MetaTrader5 only works on 64-bit Python 3.9 - 3.13 (NOT 3.14). A broken 'py'
# launcher (e.g. pointing at a removed 3.14) must never be trusted, so every
# candidate is actually run before it is accepted.
Say "Checking Python"
function Test-Py($exe, $pyArgs) {
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try {
        $out = & $exe @pyArgs -c "import sys,struct;print(sys.executable+'|'+str(sys.version_info[0]*100+sys.version_info[1])+'|'+str(struct.calcsize('P')*8))" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        $p = ("$out").Trim().Split('|')
        if ([int]$p[1] -ge 309 -and [int]$p[1] -le 313 -and $p[2] -eq "64") { return $p[0] }
    } catch { } finally { $ErrorActionPreference = $old }
    return $null
}
function Find-Python {
    foreach ($v in @("3.12", "3.13", "3.11", "3.10")) {
        if (Get-Command py -ErrorAction SilentlyContinue) { $r = Test-Py "py" @("-$v"); if ($r) { return $r } }
    }
    foreach ($v in @("312", "313", "311", "310")) {
        $path = Join-Path $env:LOCALAPPDATA "Programs\Python\Python$v\python.exe"
        if (Test-Path $path) { $r = Test-Py $path @(); if ($r) { return $r } }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) { $r = Test-Py "python" @(); if ($r) { return $r } }
    return $null
}
$py = Find-Python
if (-not $py) {
    Warn "No working 64-bit Python 3.9-3.13 found. Installing Python 3.12 (about 25 MB)..."
    $inst = Join-Path $env:TEMP "python-3.12.8-amd64.exe"
    try {
        Invoke-WebRequest -UseBasicParsing -Uri "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe" -OutFile $inst
        Start-Process -FilePath $inst -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_launcher=0 Include_test=0" -Wait
    } catch {
        Write-Host "Could not download/install Python: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host "Install Python 3.12 (64-bit) from https://www.python.org/downloads/windows/ then run this again." -ForegroundColor Red
        exit 1
    }
    $py = Find-Python
    if (-not $py) { Write-Host "Python was installed but could not be started. Restart the PC and run this again." -ForegroundColor Red; exit 1 }
}
Ok "Using $py ($(& $py --version))"
[System.IO.File]::WriteAllText((Join-Path $PSScriptRoot "python_path.txt"), $py, (New-Object System.Text.UTF8Encoding($false)))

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
$backend = Ask "Backend URL" "https://forextradingmanager-backend.onrender.com"
$backend = $backend.TrimEnd('/')

$key = $null
if ($existingKey -and $existingKey -ne "paste-your-long-random-secret-here") {
    $key = $existingKey
    Ok "Keeping your existing link key (no pairing code needed)"
} else {
    Write-Host ""
    Write-Host "  Open your site > Admin Panel > System Status > 'Get pairing code'." -ForegroundColor White
    Write-Host "  It shows a short code like  WV23-YSXZ  (valid 10 minutes)." -ForegroundColor White
    for ($t = 1; $t -le 3 -and -not $key; $t++) {
        $code = Read-Host "Pairing code"
        if ([string]::IsNullOrWhiteSpace($code)) { break }
        try {
            $resp = Invoke-RestMethod -Method Post -Uri "$backend/api/bridge/redeem" `
                    -ContentType "application/json" -Body (@{ code = $code.Trim() } | ConvertTo-Json) -TimeoutSec 90
            $key = $resp.key
            Ok "Paired with your backend"
        } catch {
            $msg = $_.Exception.Message
            try { $msg = ($_.ErrorDetails.Message | ConvertFrom-Json).detail } catch { }
            Warn "$msg"
        }
    }
    if (-not $key) {
        Warn "No pairing. Using the manual method instead: this makes a new key that you paste into Render."
        $key = ([guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N"))
        try { Set-Clipboard -Value $key } catch { }
        Write-Host ""
        Write-Host "  In Render > Environment set   BRIDGE_SECRET   to this value (it is on your clipboard):" -ForegroundColor White
        Write-Host "     $key" -ForegroundColor Green
        Write-Host "  Save, wait until Render is Live." -ForegroundColor White
        Read-Host "Press Enter once Render is Live"
    }
}

$suffix  = Ask "Symbol suffix (Exness Standard = m, Pro/Raw/Zero = leave empty, type none)" "m"
if ($suffix -eq "none") { $suffix = "" }
$maxlot  = Ask "Largest single order the bridge may place (lots)" "0.10"

# find the MT5 terminal automatically
$mt5 = $null
foreach ($root in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
    if (-not $root) { continue }
    $hit = Get-ChildItem -Path $root -Filter "terminal64.exe" -Recurse -Depth 2 -ErrorAction SilentlyContinue |
           Where-Object { $_.FullName -match "MetaTrader|Exness|MT5" } | Select-Object -First 1
    if ($hit) { $mt5 = $hit.FullName; break }
}
if ($mt5) { Ok "Found MT5: $mt5" } else { Warn "Could not find MT5 automatically (the bridge will still try to find it)" }

$lines = @(
    "BACKEND_URL=$backend",
    "BRIDGE_KEY=$key",
    "SYMBOL_SUFFIX=$suffix",
    "SYMBOL_MAP={}",
    "MAX_LOT=$maxlot",
    "ALLOW_LIVE=0",
    "ALLOW_TRADING=1"
)
if ($mt5) { $lines += "MT5_PATH=$mt5" }
[System.IO.File]::WriteAllLines($envPath, $lines, (New-Object System.Text.UTF8Encoding($false)))
Ok "Saved settings to .env (keep this file private)"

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

# ---- 7. One-tap start + auto-start ----------------------------------------
Say "Creating the one-tap shortcut"
try {
    $w = New-Object -ComObject WScript.Shell
    foreach ($p in @((Join-Path ([Environment]::GetFolderPath("Desktop")) "Start QUANTIS Bridge.lnk"),
                     (Join-Path ([Environment]::GetFolderPath("Startup")) "QUANTIS Bridge.lnk"))) {
        $sc = $w.CreateShortcut($p)
        $sc.TargetPath = (Join-Path $PSScriptRoot "start_bridge.bat")
        $sc.WorkingDirectory = $PSScriptRoot
        $sc.WindowStyle = 7
        $sc.Save()
    }
    Ok "Desktop shortcut 'Start QUANTIS Bridge' created, and it starts by itself when Windows starts"
} catch { Warn "Could not create shortcuts: $($_.Exception.Message)" }

# ---- 8. Start ------------------------------------------------------------
Say "Starting the bridge"
Write-Host "You should see:  MT5 connected ... type=demo   and   Trading ENABLED" -ForegroundColor White
Write-Host "Leave this window open. Next time, just double-click "Start QUANTIS Bridge" on your desktop`n" -ForegroundColor White
& $py .\quantis_bridge.py
