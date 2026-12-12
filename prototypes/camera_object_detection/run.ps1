<#
.SYNOPSIS
  Launcher for the two-tab offline hardware PROTOTYPE (unqualified Fixture).

.DESCRIPTION
  Tab 1: ESP32-CAM (OV2640) LAN stream + local YOLOE visual-prompt detection, plus wireless
         HC-05 BLE car control (W/A/S/D/X) and HC-SR04 advisory ultrasonic distance telemetry.
  Tab 2: laptop DirectShow webcam + local MediaPipe hand gesture signals 1-4 / 0 STOP (display-only).

  Checks the shared .local-runtime venv and the pinned local model files (exact size + SHA-256),
  then starts the server on 127.0.0.1 and opens the browser once it listens. Nothing is downloaded
  and nothing is simulated. Ctrl+C stops the active camera and sends X to stop the car.

.EXAMPLE
  .\prototypes\camera_object_detection\run.ps1 -CameraUrl http://192.168.1.152

.EXAMPLE
  .\prototypes\camera_object_detection\run.ps1 -DefaultTab gestures -WebcamPath "\\?\usb#vid_04f2&pid_b7b9..."

.EXAMPLE
  .\prototypes\camera_object_detection\run.ps1 -Test
  Run the hardware-free unit tests and ruff, then exit.
#>
[CmdletBinding()]
param(
  [string]$CameraUrl = "http://192.168.1.152",
  [int]$Port = 8765,
  [string]$WebcamPath,
  [ValidateSet("vision", "gestures")]
  [string]$DefaultTab = "vision",
  [string]$BleAddress,
  [string]$BleName = "HC-05",
  [switch]$NoCar,      # disable wireless HC-05 BLE car control
  [switch]$NoBrowser,  # do not open the browser
  [switch]$Test,       # run the unit tests + ruff and exit
  [switch]$DryRun      # validate the runtime/assets and print the command; start nothing
)

$ErrorActionPreference = "Stop"

function Fail([string]$Message) { Write-Host "ERROR: $Message" -ForegroundColor Red; exit 1 }
function Info([string]$Message) { Write-Host $Message -ForegroundColor Cyan }
function Warn([string]$Message) { Write-Host "WARNING: $Message" -ForegroundColor Yellow }

$label = "PROTOTYPE - unqualified Fixture (no device or SM-2 qualification claimed)"
Write-Host $label -ForegroundColor Yellow

# --- locate the repo and the shared runtime (a git worktree has no .local-runtime of its own) ---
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
if (-not (Test-Path $python)) { Fail "Python runtime not found at $python. Run .\experiments\vision\setup.ps1 first." }
if (-not (Test-Path $server)) { Fail "server.py not found next to this script." }

# --- tests only (in-test fakes: no camera, webcam, GPU or model files needed) ---
if ($Test) {
  Info "Running prototype tests (hardware-free)..."
  & $python -m pytest (Join-Path $PSScriptRoot "tests") -q -p no:cacheprovider
  $pytestExit = $LASTEXITCODE
  Info "Running ruff..."
  # Run from the repo root: ruff's first-/third-party import grouping depends on the working directory.
  Push-Location $root
  try {
    & $python -m ruff check $PSScriptRoot --no-cache
    $ruffExit = $LASTEXITCODE
  } finally { Pop-Location }
  if ($pytestExit -ne 0 -or $ruffExit -ne 0) { exit 1 }
  exit 0
}

# --- local models only: exact size + SHA-256 (mirrors experiments/vision/assets.json) ---
$pinned = [ordered]@{
  "yoloe-26s-seg.pt"     = @{ Bytes = 31072171; Sha = "48f24206bc8680d60cbbfa296b0140da849669b9515058b72f5a945142df0654"; Required = $true }
  "yoloe-26n-seg.pt"     = @{ Bytes = 11710443; Sha = "1741c1f8da3cea47e2c01829c334a50dc0b9bbd05e685b90a3ce84fae32c8c1b"; Required = $false }
  "hand_landmarker.task" = @{ Bytes = 7819105;  Sha = "fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1"; Required = $true }
  # YOLOE-26 text encoder + CLIP tokenizer vocabulary (class names); provisioned by hand, see README
  "mobileclip2_b.ts"             = @{ Bytes = 253794476; Sha = "35d7f213e4d75f38514e4656ad3cb91158bd33e3805d8ac349f23b186f66982f"; Required = $false }
  "bpe_simple_vocab_16e6.txt.gz" = @{ Bytes = 1356917;   Sha = "924691ac288e54409236115652ad4aa250f48203de50a9e4722a6ecd48d6804a"; Required = $false }
}
foreach ($name in $pinned.Keys) {
  $pin = $pinned[$name]
  $path = Join-Path $assets $name
  $problem = $null
  if (-not (Test-Path $path)) { $problem = "missing" }
  elseif ((Get-Item $path).Length -ne $pin.Bytes) { $problem = "size $((Get-Item $path).Length) != $($pin.Bytes)" }
  elseif ((Get-FileHash -Algorithm SHA256 $path).Hash.ToLowerInvariant() -ne $pin.Sha) { $problem = "SHA-256 mismatch" }
  if ($problem) {
    if ($pin.Required) { Fail "Local model $name in $assets is invalid ($problem). Run .\experiments\vision\setup.ps1." }
    if ($name -like "*.pt") { Warn "Optional model $name is unavailable ($problem); only the others are selectable." }
    else { Warn "Optional $name is unavailable ($problem); detection by class name is off (teach by example still works). See README." }
  } else {
    Info "  $name OK (size + SHA-256)"
  }
}
$env:LAF_YOLOE_ASSETS = $assets
$env:YOLO_OFFLINE = "true"
$env:YOLO_AUTOINSTALL = "false"

# --- port and conflicting processes ---
function Get-Listener([int]$P) { Get-NetTCPConnection -LocalPort $P -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1 }
$busy = Get-Listener $Port
if ($busy) {
  $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($busy.OwningProcess)" -ErrorAction SilentlyContinue
  Fail "Port $Port is already in use by pid $($busy.OwningProcess) ($($owner.Name)). Stop it or pass -Port."
}
if (Get-Listener 8000) { Warn "Something listens on port 8000 (the real backend?). It may hold the webcam or HC-05; stop it first." }

# --- is the ESP32-CAM reachable? (warn only; Tab 1 keeps retrying) ---
try {
  $uri = [uri]$CameraUrl
  if ($uri.Scheme -ne "http") { Fail "-CameraUrl must be a plain http:// LAN address." }
  $streamPort = if ($uri.AbsolutePath.Trim("/") -and $uri.AbsolutePath.Trim("/") -ne "capture") { $uri.Port } elseif ($uri.IsDefaultPort) { 81 } else { $uri.Port }
  if (-not $DryRun) {
    $reach = Test-NetConnection -ComputerName $uri.Host -Port $streamPort -WarningAction SilentlyContinue -InformationLevel Quiet
    if ($reach) { Info "ESP32-CAM reachable at $($uri.Host):$streamPort" }
    else { Warn "Cannot reach the ESP32-CAM at $($uri.Host):$streamPort. Check its IP, power and Wi-Fi; Tab 1 will retry." }
  }
} catch {
  Fail "Invalid -CameraUrl '$CameraUrl'."
}

# --- build the command ---
$serverArgs = @($server, "--camera-url", $CameraUrl, "--port", "$Port", "--default-tab", $DefaultTab, "--assets-dir", $assets, "--ble-name", $BleName)
if ($WebcamPath) { $serverArgs += @("--webcam-path", $WebcamPath) }
if ($BleAddress) { $serverArgs += @("--ble-address", $BleAddress) }
if ($NoCar) { $serverArgs += "--no-car" }

$carMode = if ($NoCar) { "disabled (-NoCar)" } else { "HC-05 BLE auto-connect ($(if ($BleAddress) { $BleAddress } else { $BleName }))" }
Write-Host ""
Info "Tab 1: ESP32-CAM $CameraUrl + local YOLOE | Car: $carMode"
Info "Tab 2: webcam $(if ($WebcamPath) { $WebcamPath } else { 'auto (integrated)' }) + local gestures (display-only)"
Info "Default tab: $DefaultTab | Page: http://127.0.0.1:$Port   (Ctrl+C to stop)"
Write-Host ""

if ($DryRun) {
  Info "Dry run, would run:"
  $quoted = foreach ($arg in $serverArgs) { if ($arg -match '\s') { '"' + $arg + '"' } else { $arg } }
  Write-Host ('  "' + $python + '" ' + ($quoted -join ' '))
  exit 0
}

# --- open the browser once the server listens (torch/Ultralytics import in the background) ---
$opener = $null
if (-not $NoBrowser) {
  $opener = Start-Job -ArgumentList $Port -ScriptBlock {
    param($P)
    $deadline = (Get-Date).AddSeconds(120)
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
