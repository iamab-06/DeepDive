param(
  [ValidateSet("chrome", "edge", "brave")]
  [string]$Browser = "brave",
  [int]$Port = 9222,
  [string]$ProfileDir = "C:\DeepDive\browser_profile"
)

# Launches an explicitly authorized Chromium browser using a DEDICATED profile
# bound strictly to loopback (127.0.0.1). Never attaches to your default profile.

$paths = @{
  "chrome" = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
  )
  "edge" = @(
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
  )
  "brave" = @(
    "$env:ProgramFiles\BraveSoftware\Brave-Browser\Application\brave.exe",
    "${env:ProgramFiles(x86)}\BraveSoftware\Brave-Browser\Application\brave.exe",
    "$env:LOCALAPPDATA\BraveSoftware\Brave-Browser\Application\brave.exe"
  )
}

$exe = $paths[$Browser] | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $exe) {
  Write-Error "Could not find $Browser executable."
  exit 1
}

New-Item -ItemType Directory -Force -Path $ProfileDir | Out-Null

Start-Process -FilePath $exe -ArgumentList @(
  "--remote-debugging-address=127.0.0.1",
  "--remote-debugging-port=$Port",
  "--user-data-dir=$ProfileDir",
  "--no-first-run"
)

Write-Host "Started $Browser with dedicated authorized profile '$ProfileDir' on http://127.0.0.1:$Port"
Write-Host "Set BROWSER_MODE=cdp and CDP_URL=http://127.0.0.1:$Port in backend/.env to connect DEEPDIVE."
