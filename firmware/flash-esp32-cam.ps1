<#
.SYNOPSIS
    Autonomous Windows deployment, diagnostics, reset, flashing, and runtime validation
    for firmware/esp32_cam_serial_terminal/esp32_cam_serial_terminal.ino.
#>
[CmdletBinding()]
param(
    [string]$Port,

    [ValidateSet(57600, 115200, 256000, 460800, 512000, 921600)]
    [int]$UploadSpeed = 115200,

    [switch]$DiagnoseOnly,
    [switch]$CompileOnly,
    [switch]$SkipValidate,

    [string]$WifiSsid,
    [object]$WifiPassword,
    [string]$WifiConfigPath,

    [switch]$ManualBootloaderFallback,
    [string]$LogDir,
    [string]$JsonReport,
    [int]$BootTimeoutSeconds = 25,
    [switch]$AllowFullErase,
    [switch]$ConfirmFullErase
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path

function Resolve-PySerialPython {
    param([string]$Root)

    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:LAF_PYTHON) {
        $candidates.Add($env:LAF_PYTHON)
    }
    $candidates.Add((Join-Path $Root '.local-runtime\venv\Scripts\python.exe'))
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pyCmd) {
        $candidates.Add($pyCmd.Source)
    }

    foreach ($candidate in $candidates) {
        if (-not $candidate -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            continue
        }
        try {
            & $candidate -c "import serial" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return (Resolve-Path -LiteralPath $candidate).Path
            }
        } catch {
            continue
        }
    }
    return $null
}

function Invoke-PowerShellSerialFallback {
    <#
    .SYNOPSIS
        Pure PowerShell System.IO.Ports.SerialPort diagnostic/DTR-RTS probe when pyserial is unavailable.
    #>
    param(
        [Parameter(Mandatory = $true)]
        [string]$PortName
    )

    $serial = $null
    try {
        $serial = New-Object System.IO.Ports.SerialPort($PortName, 115200, [System.IO.Ports.Parity]::None, 8, [System.IO.Ports.StopBits]::One)
        $serial.ReadTimeout = 250
        $serial.DtrEnable = $false
        $serial.RtsEnable = $false
        $serial.Open()

        # Standard ESP32 download sequence via .NET SerialPort
        $serial.RtsEnable = $true
        Start-Sleep -Milliseconds 150
        $serial.DtrEnable = $true
        $serial.RtsEnable = $false
        Start-Sleep -Milliseconds 100
        $serial.DtrEnable = $false
        Start-Sleep -Milliseconds 400

        $received = $serial.ReadExisting()
        return @{
            Opened = $true
            Bytes = $received.Length
            Text = $received
        }
    } catch {
        return @{
            Opened = $false
            Error = $_.Exception.Message
        }
    } finally {
        if ($null -ne $serial) {
            try {
                $serial.DtrEnable = $false
                $serial.RtsEnable = $false
            } catch {
            }
            if ($serial.IsOpen) {
                $serial.Close()
            }
            $serial.Dispose()
        }
    }
}

$pythonExe = Resolve-PySerialPython -Root $RepoRoot
if (-not $pythonExe) {
    Write-Warning 'Python runtime with pyserial not found (checked LAF_PYTHON, .local-runtime\venv, PATH).'
    if ($Port -and $DiagnoseOnly) {
        $probe = Invoke-PowerShellSerialFallback -PortName $Port
        Write-Output ($probe | ConvertTo-Json -Compress)
    }
    exit 10
}

$plainWifiPassword = $null
if ($null -ne $WifiPassword) {
    if ($WifiPassword -is [System.Security.SecureString]) {
        $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($WifiPassword)
        try {
            $plainWifiPassword = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
        } finally {
            [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
        }
    } else {
        $plainWifiPassword = [string]$WifiPassword
    }
}

$cliArgs = @('-u', '-m', 'firmware.esp32_cam_deploy', '--upload-speed', [string]$UploadSpeed, '--boot-timeout', [string]$BootTimeoutSeconds)
if ($Port) { $cliArgs += @('--port', $Port) }
if ($DiagnoseOnly) { $cliArgs += '--diagnose-only' }
if ($CompileOnly) { $cliArgs += '--compile-only' }
if ($SkipValidate) { $cliArgs += '--skip-validate' }
if ($WifiConfigPath) { $cliArgs += @('--wifi-config-path', $WifiConfigPath) }
if ($ManualBootloaderFallback) { $cliArgs += '--manual-bootloader-fallback' }
if ($LogDir) { $cliArgs += @('--log-dir', $LogDir) }
if ($JsonReport) { $cliArgs += @('--json-report', $JsonReport) }
if ($AllowFullErase) { $cliArgs += '--allow-full-erase' }
if ($ConfirmFullErase) { $cliArgs += '--confirm-full-erase' }

$prevSsid = $env:LAF_ESP32_WIFI_SSID
$prevPass = $env:LAF_ESP32_WIFI_PASSWORD
$prevPythonPath = $env:PYTHONPATH

Push-Location -LiteralPath $RepoRoot
try {
    if ($WifiSsid) { $env:LAF_ESP32_WIFI_SSID = $WifiSsid }
    if ($plainWifiPassword) { $env:LAF_ESP32_WIFI_PASSWORD = $plainWifiPassword }
    if ($env:PYTHONPATH) {
        $env:PYTHONPATH = "$RepoRoot;$($env:PYTHONPATH)"
    } else {
        $env:PYTHONPATH = $RepoRoot
    }
    & $pythonExe @cliArgs
    exit $LASTEXITCODE
} finally {
    $plainWifiPassword = $null
    if ($null -ne $prevSsid) { $env:LAF_ESP32_WIFI_SSID = $prevSsid } else { Remove-Item Env:LAF_ESP32_WIFI_SSID -ErrorAction SilentlyContinue }
    if ($null -ne $prevPass) { $env:LAF_ESP32_WIFI_PASSWORD = $prevPass } else { Remove-Item Env:LAF_ESP32_WIFI_PASSWORD -ErrorAction SilentlyContinue }
    if ($null -ne $prevPythonPath) { $env:PYTHONPATH = $prevPythonPath } else { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
    Pop-Location
}
