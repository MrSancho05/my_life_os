# Installs the Life OS PC watcher on Windows.
#   powershell -ExecutionPolicy Bypass -File install.ps1 -ServerIp <ip> -Secret <webhook-secret>
param(
    [Parameter(Mandatory = $true)][string]$ServerIp,
    [Parameter(Mandatory = $true)][string]$Secret
)
$ErrorActionPreference = "Stop"

$dest = "C:\life_os"
New-Item -ItemType Directory -Force -Path $dest | Out-Null

# 1. Copy the script, filling in the placeholders (the repo copy holds no secrets).
$text = (Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot "pc_watcher.py")).Replace("<SERVER_IP>", $ServerIp).Replace("<WEBHOOK_SECRET>", $Secret)
[System.IO.File]::WriteAllText("$dest\pc_watcher.py", $text, (New-Object System.Text.UTF8Encoding($false)))

# 2. Dependencies + end-to-end test (ActivityWatch on :5600 must be running).
python -m pip install requests
python "$dest\pc_watcher.py" --test
if ($LASTEXITCODE -ne 0) {
    Write-Error "Diagnostics failed - fix the problem above (see $dest\watcher.log) and re-run. Startup entry NOT installed."
    exit 1
}

# 3. Hidden launcher in the Startup folder, then start it now.
$pythonw = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
if (-not $pythonw) { $pythonw = Join-Path (Split-Path (Get-Command python).Source) "pythonw.exe" }
$vbs = Join-Path ([Environment]::GetFolderPath("Startup")) "life_os_watcher.vbs"
$line = 'CreateObject("WScript.Shell").Run """' + $pythonw + '"" ""' + $dest + '\pc_watcher.py""", 0, False'
Set-Content -Path $vbs -Value $line -Encoding ASCII
Start-Process wscript.exe -ArgumentList ('"' + $vbs + '"')
Write-Host "Installed: $vbs  (log: $dest\watcher.log)"
