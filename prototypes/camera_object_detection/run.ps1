<#
.SYNOPSIS
  One-command launcher for the PROTOTYPE photo-search + gesture-driving server (unqualified Fixture).

.DESCRIPTION
  Checks the runtime, ports and camera, optionally stops the old prototype, starts the server in this
  terminal, and opens the browser once the server is ready. Ctrl+C stops it (the server sends a final
  STOP to the car).

.EXAMPLE
  .\prototypes\camera_object_detection\run.ps1 -CameraUrl http://192.168.1.152
  Simulated car, real webcam, real ESP32-CAM.

.EXAMPLE
  .\prototypes\camera_object_detection\run.ps1 -CameraUrl http://192.168.1.152 -RealCar
  Real car over HC-05 BLE (wheels off the ground for the first test).

.EXAMPLE
  .\prototypes\camera_object_detection\run.ps1 -Test
  Run the automated tests only (no hardware).
#>
[CmdletBinding()]
param(
  [string]$CameraUrl = "http://192.168.1.152",
  [int]$Port = 8766,
  [switch]$RealCar,            # drive the real car; default is a simulated car
  [switch]$NoWebcam,           # matching only, no gesture input
  [string]$BleAddress,         # HC-05 BLE address (default: find it by name)
  [switch]$StopOldPrototype,   # stop an old prototype server on port 8765 (matched by command line)
  [switch]$NoBrowser,          # do not open the browser
  [switch]$Test,               # run the unit tests and exit
  [switch]$DryRun              # show what would run, start nothing
)

$ErrorActionPreference = "Stop"

function Fail([string]$Message) { Write-Host "ERROR: $Message" -ForegroundColor Red; exit 1 }
function Info([string]$Message) { Write-Host $Message -ForegroundColor Cyan }
function Warn([string]$Message) { Write-Host "WARNING: $Message" -ForegroundColor Yellow }

# --- locate the repo checkout and the shared runtime (a worktree has no .local-runtime of its own) ---
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$runtime = Join-Path $root ".local-runtime"
if (-not (Test-Path $runtime)) {
  $common = (& git -C $root rev-parse --path-format=absolute --git-common-dir 2>$null)
  if ($common) {
    $candidate = Join-Path (Split-Path $common -Parent) ".local-runtime"
    if (Test-Path $candidate) { $runtime = $candidate }
  }
}
$python = Join-Path $runtime "venv\Scripts\python.exe"
$assets = Join-Path $runtime "assets"
$server = Join-Path $PSScriptRoot "server.py"
if (-not (Test-Path $python)) { Fail "Python runtime not found at $python. Run the project's runtime setup first." }
if (-not (Test-Path $server)) { Fail "server.py not found next to this script." }
foreach ($file in "yoloe-26s-seg.pt", "hand_landmarker.task") {
  if (-not (Test-Path (Join-Path $assets $file))) { Fail "Missing model file $file in $assets" }
}
$env:LAF_YOLOE_ASSETS = $assets

# --- tests only ---
if ($Test) {
  Info "Running prototype tests..."
  & $python -m pytest (Join-Path $PSScriptRoot "tests") -q -p no:cacheprovider
  exit $LASTEXITCODE
}

# --- helpers ---
function Get-Listener([int]$P) { Get-NetTCPConnection -LocalPort $P -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1 }
function Get-Owner([int]$ProcessId) { Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue }

# --- the old prototype (only ever stopped on request, and only if it really is that script) ---
$old = Get-Listener 8765
if ($old) {
  $owner = Get-Owner $old.OwningProcess
  $isOld = $owner -and ($owner.CommandLine -match "camera_object_detection[\\/]server\.py")
  if ($StopOldPrototype -and $isOld -and -not $DryRun) {
    Stop-Process -Id $old.OwningProcess -Force
    Info "Stopped the old prototype on 8765 (pid $($old.OwningProcess))."
    for ($i = 0; $i -lt 20 -and (Get-Listener 8765); $i++) { Start-Sleep -Milliseconds 250 }  # let the port free up
  } elseif ($Port -eq 8765) {
    Fail "Port 8765 is in use (pid $($old.OwningProcess)). Re-run with -StopOldPrototype or pick another -Port."
  } else {
    Warn "Something is listening on 8765 (pid $($old.OwningProcess)); using port $Port instead. Add -StopOldPrototype to stop an old prototype."
  }
}

# --- the chosen port must be free ---
$busy = Get-Listener $Port
if ($busy) {
  $owner = Get-Owner $busy.OwningProcess
  Fail "Port $Port is already in use by pid $($busy.OwningProcess) ($($owner.Name)). Pick another -Port."
}

# --- the real backend would fight for the webcam and the HC-05 ---
if (Get-Listener 8000) {
  if ($RealCar -or -not $NoWebcam) {
    Warn "The real backend seems to be running on port 8000. It may hold the webcam and the HC-05; stop it first if the prototype cannot open them."
  }
}

# --- is the ESP32-CAM reachable? (warn only; the server keeps retrying) ---
try {
  $uri = [uri]$CameraUrl
  $streamPort = if ($uri.AbsolutePath.Trim("/")) { $uri.Port } elseif ($uri.IsDefaultPort) { 81 } else { $uri.Port }
  $reach = Test-NetConnection -ComputerName $uri.Host -Port $streamPort -WarningAction SilentlyContinue -InformationLevel Quiet
  if ($reach) { Info "Camera reachable at $($uri.Host):$streamPort" }
  else { Warn "Cannot reach the camera at $($uri.Host):$streamPort. Check its IP, power and Wi-Fi; the page will show 'no stream' until it connects." }
} catch {
  Fail "Invalid -CameraUrl '$CameraUrl'."
}

# --- build the command ---
$serverArgs = @($server, "--camera-url", $CameraUrl, "--port", "$Port")
if (-not $RealCar) { $serverArgs += "--sim-car" }
if ($NoWebcam) { $serverArgs += "--no-webcam" }
if ($BleAddress) { $serverArgs += @("--ble-address", $BleAddress) }

$mode = if ($RealCar) { "REAL car (HC-05 BLE)" } else { "SIMULATED car" }
Write-Host ""
Info "PROTOTYPE - unqualified Fixture"
Info "Car: $mode | Gestures: $(if ($NoWebcam) { 'off' } else { 'on' }) | Camera: $CameraUrl"
Info "Page: http://127.0.0.1:$Port   (Ctrl+C to stop; the server sends a final STOP to the car)"
if ($RealCar) { Warn "Real car selected: keep the wheels off the ground for the first test." }
Write-Host ""

if ($DryRun) {
  Info "Dry run, would run:"
  Write-Host "  `"$python`" $($serverArgs -join ' ')"
  exit 0
}

# --- open the browser once the server is listening (models take ~20-30 s to import) ---
$opener = $null
if (-not $NoBrowser) {
  $opener = Start-Job -ArgumentList $Port -ScriptBlock {
    param($P)
    $deadline = (Get-Date).AddSeconds(180)
    while ((Get-Date) -lt $deadline) {
      if (Get-NetTCPConnection -LocalPort $P -State Listen -ErrorAction SilentlyContinue) {
        Start-Process "http://127.0.0.1:$P"
        return
      }
      Start-Sleep -Milliseconds 500
    }
  }
}

try {
  & $python @serverArgs
} finally {
  if ($opener) { Stop-Job $opener -ErrorAction SilentlyContinue; Remove-Job $opener -Force -ErrorAction SilentlyContinue }
}
