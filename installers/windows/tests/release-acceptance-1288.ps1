param(
    [Parameter(Mandatory)]
    [ValidateSet('fresh', 'upgrade-rollback')]
    [string] $Scenario
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

if (-not $IsWindows -or $env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'This test requires a disposable GitHub-hosted Windows runner'
}

$assets = Join-Path $env:RUNNER_TEMP 'printops-1288-assets'
$installDir = Join-Path $env:ProgramFiles 'PrintOps'
$dataDir = Join-Path $env:ProgramData 'PrintOps\data'
$python = Join-Path $installDir 'python\python.exe'
$origin = 'http://127.0.0.1:8000'
$username = 'release-acceptance'
$password = 'Acceptance-4a!' + [guid]::NewGuid().ToString()
$expectedHashes = @{
    '1.2.8.7' = '9b4d49e3742bb57f1b6d82dfe713f4be5054b364fad7c360b82fa3360c0b4970'
    '1.2.8.8' = 'bf2ffb33e241549583eb8c7f6693a03dfe2ef0d1e40bc20bd69831a8ed06a051'
}
if ((Get-Service -Name PrintOps -ErrorAction SilentlyContinue) -or
    (Test-Path -LiteralPath $installDir) -or (Test-Path -LiteralPath $dataDir) -or
    (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)) {
    throw 'Runner has an existing installation, data or competing listener'
}

function Invoke-Installer {
    param([string] $Version)
    $name = "printops-$Version-windows-x64-setup-unsigned.exe"
    $file = Join-Path $assets $name
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ine $expectedHashes[$Version]) {
        throw "Unexpected SHA-256 for $name"
    }
    $process = Start-Process -FilePath $file -PassThru -Wait -ArgumentList @(
        '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/MERGETASKS="!firewallrule,!desktopicon"'
    )
    if ($process.ExitCode -ne 0) {
        throw "Installer $Version exited with code $($process.ExitCode)"
    }
}

function Assert-Service {
    param([string] $Version)
    $deadline = (Get-Date).AddSeconds(150)
    $ready = $false
    do {
        $service = Get-Service -Name PrintOps -ErrorAction SilentlyContinue
        try {
            if ($service -and $service.Status -eq 'Running') {
                $ready = (Invoke-RestMethod "$origin/health" -TimeoutSec 5).status -eq 'healthy'
            }
        } catch {
            $ready = $false
        }
        if (-not $ready) { Start-Sleep -Seconds 2 }
    } until ($ready -or (Get-Date) -ge $deadline)
    if (-not $ready) {
        $status = if ($service) { $service.Status } else { 'missing' }
        throw "PrintOps $Version did not become healthy. Service status: $status"
    }
    $startMode = (Get-CimInstance Win32_Service -Filter "Name='PrintOps'").StartMode
    $runtimeVersion = (Invoke-RestMethod "$origin/api/v1/updates/version" -TimeoutSec 10).version
    $stampedVersion = (Get-Content -LiteralPath (Join-Path $installDir 'VERSION') -Raw).Trim()
    if ($startMode -ne 'Auto' -or $runtimeVersion -ne $Version -or $stampedVersion -ne $Version) {
        throw "Unexpected service startup mode or version for $Version"
    }
    $page = (Invoke-WebRequest "$origin/" -TimeoutSec 10).Content
    if ($page -notmatch '<script\b[^>]*\bsrc="(/assets/[\w.-]+\.js)"') {
        throw 'Dashboard script reference missing'
    }
    $script = Invoke-WebRequest "$origin$($Matches[1])" -TimeoutSec 10
    if ($script.StatusCode -ne 200 -or -not $script.Content) {
        throw 'Dashboard script was not served'
    }
}

function Set-UpAdmin {
    $headers = @{ Origin = $origin }
    $appDir = Join-Path $installDir 'app'
    if (Test-Path -LiteralPath (Join-Path $appDir 'backend\app\core\setup_credential.py')) {
        $parameters = 'HKLM:\SYSTEM\CurrentControlSet\Services\PrintOps\Parameters'
        $extra = Get-ItemPropertyValue -Path $parameters -Name AppEnvironmentExtra
        $codePrefix = 'PRINTOPS_SETUP_CODE_FILE='
        $setting = $extra | Where-Object { $_.StartsWith($codePrefix) } | Select-Object -First 1
        $codePath = if ($setting) { $setting.Substring($codePrefix.Length) } else { Join-Path $dataDir '.setup-code' }
        $oldCodePath = $env:PRINTOPS_SETUP_CODE_FILE
        try {
            $env:PRINTOPS_SETUP_CODE_FILE = $codePath
            Push-Location $appDir
            try {
                & $python -m backend.app.core.setup_credential | Out-Null
            } finally {
                Pop-Location
            }
        } finally {
            $env:PRINTOPS_SETUP_CODE_FILE = $oldCodePath
        }
        $headers['X-PrintOps-Setup-Code'] = (Get-Content -LiteralPath $codePath -Raw).Trim()
    }
    $request = @{
        auth_enabled = $true
        admin_username = $username
        admin_password = $password
    } | ConvertTo-Json -Compress
    $result = Invoke-RestMethod "$origin/api/v1/auth/setup" -Method Post -Headers $headers -ContentType 'application/json' -Body $request -TimeoutSec 10
    if (-not $result.admin_created) {
        throw 'Could not create fixture admin'
    }
}

function New-Login {
    $credentials = @{ username = $username; password = $password } | ConvertTo-Json -Compress
    $session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    $session.Headers['Origin'] = $origin
    $result = Invoke-RestMethod "$origin/api/v1/auth/login" -Method Post -WebSession $session -ContentType 'application/json' -Body $credentials -TimeoutSec 10
    if ($result.user.username -ne $username) {
        throw 'Fixture admin sign-in failed'
    }
    $token = $result.PSObject.Properties['access_token']
    if ($token -and $token.Value) {
        $session.Headers['Authorization'] = "Bearer $($token.Value)"
    }
    return $session
}

function Assert-BetaDefaults {
    param($Session)
    $beta = Invoke-RestMethod "$origin/api/v1/printer-previews/configuration?provider=all" -WebSession $Session -TimeoutSec 10
    if ($beta.enabled -ne $false -or $beta.providers.moonraker -ne $false -or
        $beta.providers.prusalink -ne $false -or $beta.providers.octoprint -ne $false) {
        throw 'Unexpected printer beta defaults'
    }
}

function Set-TestPreferences {
    param($Session, [string] $Language)
    $body = @{ language = $Language; check_updates = $false; include_beta_updates = $false } | ConvertTo-Json -Compress
    Invoke-RestMethod "$origin/api/v1/settings/" -WebSession $Session -Method Put -ContentType 'application/json' -Body $body -TimeoutSec 10 | Out-Null
}

function Assert-Fixture {
    param($Session, [string] $Language)
    $settings = Invoke-RestMethod "$origin/api/v1/settings" -WebSession $Session -TimeoutSec 10
    if ($settings.language -ne $Language -or $settings.include_beta_updates -ne $false -or $settings.check_updates -ne $false) {
        throw 'Test settings did not match the saved state'
    }
    $printers = Invoke-RestMethod "$origin/api/v1/printers/" -WebSession $Session -TimeoutSec 10
    $printer = $printers | Where-Object { $_.id -eq 8128 }
    if (-not $printer -or $printer.name -ne 'Synthetic Windows acceptance printer' -or $printer.is_active -ne $false) {
        throw 'Synthetic printer identity was not preserved'
    }
}

if ($Scenario -eq 'fresh') {
    Invoke-Installer '1.2.8.8'
    Assert-Service '1.2.8.8'
    Set-UpAdmin
    $session = New-Login
    Assert-BetaDefaults $session
    Set-TestPreferences $session 'en'
    Restart-Service -Name PrintOps
    Assert-Service '1.2.8.8'
    Assert-BetaDefaults (New-Login)
    Write-Output '1.2.8.8 fresh install, automatic service start, restart, sign-in and three beta defaults passed.'
    exit 0
}

Invoke-Installer '1.2.8.7'
Assert-Service '1.2.8.7'
Set-UpAdmin
Set-TestPreferences (New-Login) 'de'
Stop-Service -Name PrintOps

@'
import sqlite3
import sys

fields = {
    "id": 8128, "name": "Synthetic Windows acceptance printer", "serial_number": "FIXTURE1288BAMBU",
    "ip_address": "192.0.2.128", "access_code": "00000000", "model": "P2S",
    "nozzle_count": 1, "is_active": False, "auto_archive": False,
    "print_hours_offset": 0.0, "runtime_seconds": 0, "camera_auto_start": False,
    "usage_tracking_enabled": False, "provider": "bambu",
}
with sqlite3.connect(sys.argv[1]) as db:
    columns = db.execute("PRAGMA table_info(printers)").fetchall()
    fields = {key: value for key, value in fields.items() if key in {column[1] for column in columns}}
    for _, name, value_type, required, default, primary in columns:
        if required and default is None and not primary and name not in fields:
            assert value_type.upper() in {"BOOLEAN", "INTEGER", "FLOAT"}, name
            fields[name] = 0
    db.execute(
        f"INSERT INTO printers ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})",
        tuple(fields.values()),
    )
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
'@ | & $python - (Join-Path $dataDir 'printops.db')

$snapshot = Join-Path $env:RUNNER_TEMP 'printops-before-upgrade'
Copy-Item -LiteralPath $dataDir -Destination $snapshot -Recurse
Start-Service -Name PrintOps
Assert-Service '1.2.8.7'
Assert-Fixture (New-Login) 'de'

Invoke-Installer '1.2.8.8'
Assert-Service '1.2.8.8'
$session = New-Login
Assert-Fixture $session 'de'
Assert-BetaDefaults $session
Set-TestPreferences $session 'en'
Assert-Fixture $session 'en'
Write-Output 'In-place upgrade from running 1.2.8.7 to 1.2.8.8 preserved fixture sign-in, data and three beta defaults.'

$uninstallers = @(Get-ChildItem -LiteralPath $installDir -Filter 'unins*.exe' -File)
if ($uninstallers.Count -ne 1) {
    throw 'Expected one installed PrintOps uninstaller'
}
$process = Start-Process -FilePath $uninstallers[0].FullName -PassThru -Wait -ArgumentList @(
    '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'
)
if ($process.ExitCode -ne 0) {
    throw "Candidate uninstaller exited with code $($process.ExitCode)"
}
$deadline = (Get-Date).AddSeconds(30)
while ((Get-Service -Name PrintOps -ErrorAction SilentlyContinue) -and (Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 1
}
if (Get-Service -Name PrintOps -ErrorAction SilentlyContinue) {
    throw 'Candidate uninstall did not stop and remove the service'
}
if (-not (Test-Path -LiteralPath (Join-Path $dataDir 'printops.db'))) {
    throw 'Candidate uninstall failed to preserve the database'
}
Move-Item -LiteralPath $dataDir -Destination (Join-Path (Split-Path -Parent $dataDir) 'after-upgrade')
Copy-Item -LiteralPath $snapshot -Destination $dataDir -Recurse
Invoke-Installer '1.2.8.7'
Assert-Service '1.2.8.7'
Assert-Fixture (New-Login) 'de'
Write-Output 'Rollback by reinstalling 1.2.8.7 with separate pre-upgrade snapshot preserved sign-in, original settings and fixture printer ID.'
