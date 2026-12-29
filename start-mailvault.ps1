# One-click launcher for MailVault. Double-click MailVault.bat (or run this script).
# First run: creates a private Python environment (unless the package ships one in .\python) and builds the dashboard.
# The dashboard then asks you to sign in with Google; no email is typed here.
# Every run: starts the local dashboard and opens a one-time sign-in link in your browser.
param(
    [switch]$Check,           # set everything up and verify, but do not start the server
    [switch]$CreateShortcut,  # put a MailVault shortcut on the Desktop
    [int]$Port = 8765
)
$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $PSScriptRoot
$home_dir = Join-Path $PSScriptRoot '.mailvault'
$venv = Join-Path $PSScriptRoot '.venv'
$python = Join-Path $venv 'Scripts\python.exe'
$bundled = Join-Path $PSScriptRoot 'python\python.exe'   # present in the shareable package: nothing to install
if (Test-Path $bundled) { $python = $bundled }

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host "`nERROR: $text" -ForegroundColor Red; if (-not $Check) { Read-Host 'Press Enter to close' }; exit 1 }

if ($CreateShortcut) {
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'MailVault.lnk'))
    $link.TargetPath = Join-Path $PSScriptRoot 'MailVault.bat'
    $link.WorkingDirectory = $PSScriptRoot
    $link.Description = 'Start MailVault'
    $link.Save()
    Write-Host 'Desktop shortcut created.' -ForegroundColor Green
    exit 0
}

Step 'Checking Python'
if (-not (Test-Path $python) -and -not (Test-Path $bundled)) {
    $launcher = Get-Command py -ErrorAction SilentlyContinue
    $system = Get-Command python -ErrorAction SilentlyContinue
    if ($launcher) { & py -3.13 -m venv $venv 2>$null; if ($LASTEXITCODE -ne 0) { & py -3 -m venv $venv } }
    elseif ($system) { & $system.Source -m venv $venv }
    else { Fail 'Python 3.13 was not found. Install it from python.org, then run this again.' }
    if (-not (Test-Path $python)) { Fail 'Could not create the Python environment (.venv).' }
}
& $python -c "import googleapiclient, fastapi, uvicorn, google_auth_oauthlib" 2>$null
if ($LASTEXITCODE -ne 0) {
    Step 'Installing Python packages (first run only)'
    & $python -m pip install --disable-pip-version-check -q -r requirements.txt
    if ($LASTEXITCODE -ne 0) { Fail 'Package install failed. Check your internet connection.' }
}

Step 'Checking the dashboard'
if (-not (Test-Path 'frontend\dist\index.html')) {
    if (-not (Get-Command npm -ErrorAction SilentlyContinue)) { Fail 'Node.js 22.12 or newer is needed once to build the dashboard. Install it from nodejs.org.' }
    $nodeVersion = [version]((node --version) -replace '^v', '')
    if ($nodeVersion -lt [version]'22.12') { Fail "Node.js $nodeVersion is too old to build the dashboard; install 22.12 or newer from nodejs.org." }
    Push-Location frontend
    try {
        npm ci --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { Fail 'npm ci failed.' }
        npm run build; if ($LASTEXITCODE -ne 0) { Fail 'Dashboard build failed.' }
    } finally { Pop-Location }
}

Step 'Checking Google credentials'
$secrets = @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'client_secret*.json' -File)
if ($secrets.Count -gt 1) { Fail "Found $($secrets.Count) client_secret*.json files. Keep exactly one in this folder." }
$secret = $secrets | Select-Object -First 1
if (-not $secret) { Fail 'Put your Google OAuth desktop client file (client_secret*.json) in this folder, then run again. How to create one (free): docs\GOOGLE_SETUP.md or https://github.com/ParulKumar7/mailvault/blob/main/docs/GOOGLE_SETUP.md' }
try { $client = Get-Content -LiteralPath $secret.FullName -Raw | ConvertFrom-Json } catch { $client = $null }
if (-not $client -or -not $client.installed) { Fail "$($secret.Name) is not a Google 'Desktop app' OAuth client file. Create a Desktop app client (docs\GOOGLE_SETUP.md) and download its JSON again." }
Write-Host "Using $($secret.Name)"

Step 'Checking accounts'
$registry = Join-Path $home_dir 'accounts.json'
if (-not (Test-Path $registry)) {
    Write-Host 'No account yet. The dashboard will ask you to sign in with Google.' -ForegroundColor Yellow
} else {
    & $python -m mailvault --home $home_dir accounts | Select-String '"email"'
    if ($LASTEXITCODE -ne 0) { Fail 'Could not read the account list (.mailvault\accounts.json).' }
}

if ($Check) {
    & $python -m compileall -q mailvault | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail 'MailVault''s Python files did not compile.' }
    Write-Host "`nAll checks passed. Run MailVault.bat to start." -ForegroundColor Green
    exit 0
}

Step 'Starting MailVault'
$busyPort = $null
try { $busyPort = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop | Select-Object -First 1 } catch { }
if ($busyPort) { Fail "Port $Port is already in use (MailVault may already be running in another window). Close it, or run: powershell -File start-mailvault.ps1 -Port 8766" }
Write-Host 'A one-time sign-in link will open in your browser. Keep this window open; close it to stop MailVault.'
& $python -m mailvault.web --home $home_dir --credentials $secret.FullName --port $Port
if ($LASTEXITCODE -ne 0) { Fail 'MailVault stopped with an error.' }
