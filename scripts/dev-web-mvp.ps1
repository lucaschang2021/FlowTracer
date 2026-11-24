<#
.SYNOPSIS
    Starts the local FlowTracer SaaS Web MVP backend stack on Windows.
.DESCRIPTION
    Loads backend/.env (or warns if missing), ensures unique per-machine local
    JWT_SECRET and POSTGRES_PASSWORD values (never reusing checked-in public example
    secrets), binds services to 127.0.0.1 by default, starts Postgres and Redis via
    Docker Compose, runs Alembic migrations, starts the API, Celery worker, and Celery
    beat processes, and probes /api/v1/health/ready until the API reports ready.
#>
[CmdletBinding()]
param(
    [string]$EnvFile = "",
    [string]$ComposeFile = "",
    [string]$BindHost = "127.0.0.1",
    [switch]$SkipDocker,
    [switch]$SkipMigrations,
    [int]$ReadyTimeoutSeconds = 60
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BackendDir = Join-Path $RepoRoot "backend"
if ([string]::IsNullOrWhiteSpace($EnvFile)) {
    $EnvFile = Join-Path $BackendDir ".env"
}
if ([string]::IsNullOrWhiteSpace($ComposeFile)) {
    $ComposeFile = Join-Path $RepoRoot "infra\compose.saas.yaml"
}

$KnownExampleJwtSecrets = @(
    "local-example-only-change-before-any-shared-deployment",
    "unit-test-jwt-secret-at-least-32-bytes-long",
    "openapi-export-placeholder-at-least-32-bytes"
)
$KnownExampleDbPasswords = @(
    "local-example-only",
    "flowtracer-local-only"
)

function New-RandomSecret {
    param([int]$ByteCount = 36)

    $bytes = New-Object byte[] $ByteCount
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    }
    finally {
        $rng.Dispose()
    }
    return ([Convert]::ToBase64String($bytes)).Replace("+", "-").Replace("/", "_").TrimEnd("=")
}

function Import-DotEnvFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [switch]$WarnIfMissing
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        if ($WarnIfMissing) {
            Write-Warning "Environment file '$Path' was not found. Copy backend/.env.example to backend/.env; continuing with current process environment and unique generated local secrets."
        }
        return 0
    }

    $loadedCount = 0
    foreach ($rawLine in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $line = $rawLine.Trim()
        if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith("#")) {
            continue
        }
        if ($line.StartsWith("export ")) {
            $line = $line.Substring(7).Trim()
        }
        $separatorIndex = $line.IndexOf("=")
        if ($separatorIndex -le 0) {
            continue
        }
        $key = $line.Substring(0, $separatorIndex).Trim()
        $value = $line.Substring($separatorIndex + 1).Trim()
        if ($value.Length -ge 2) {
            $firstChar = $value[0]
            $lastChar = $value[$value.Length - 1]
            if (($firstChar -eq '"' -and $lastChar -eq '"') -or ($firstChar -eq "'" -and $lastChar -eq "'")) {
                $value = $value.Substring(1, $value.Length - 2)
            }
        }
        if (-not [string]::IsNullOrWhiteSpace($key)) {
            [System.Environment]::SetEnvironmentVariable($key, $value, "Process")
            $loadedCount += 1
        }
    }
    return $loadedCount
}

function Read-LocalSecretsMap {
    param([Parameter(Mandatory = $true)][string]$Path)

    $map = @{}
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $map
    }
    foreach ($rawLine in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $line = $rawLine.Trim()
        $sep = $line.IndexOf("=")
        if ($sep -gt 0) {
            $map[$line.Substring(0, $sep).Trim()] = $line.Substring($sep + 1).Trim()
        }
    }
    return $map
}

function Save-LocalSecretsMap {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][hashtable]$Map
    )

    $parent = Split-Path -Path $Path -Parent
    if (-not [string]::IsNullOrWhiteSpace($parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $lines = foreach ($key in ($Map.Keys | Sort-Object)) { "$key=$($Map[$key])" }
    Set-Content -LiteralPath $Path -Value $lines -Encoding UTF8
}

function Ensure-UniqueLocalSecrets {
    param([Parameter(Mandatory = $true)][string]$StateDir)

    $secretsFile = Join-Path $StateDir "local-secrets.env"
    $stored = Read-LocalSecretsMap -Path $secretsFile
    $dirty = $false

    $jwtValue = $env:JWT_SECRET
    if ([string]::IsNullOrWhiteSpace($jwtValue) -or ($KnownExampleJwtSecrets -contains $jwtValue.Trim())) {
        if (-not $stored.ContainsKey("JWT_SECRET") -or [string]::IsNullOrWhiteSpace($stored["JWT_SECRET"])) {
            $stored["JWT_SECRET"] = New-RandomSecret -ByteCount 36
            $dirty = $true
        }
        [System.Environment]::SetEnvironmentVariable("JWT_SECRET", $stored["JWT_SECRET"], "Process")
        Write-Host "Using unique per-machine local JWT_SECRET (never reusing checked-in example secret)."
    }

    $pgPass = $env:POSTGRES_PASSWORD
    if ([string]::IsNullOrWhiteSpace($pgPass) -or ($KnownExampleDbPasswords -contains $pgPass.Trim())) {
        if (-not $stored.ContainsKey("POSTGRES_PASSWORD") -or [string]::IsNullOrWhiteSpace($stored["POSTGRES_PASSWORD"])) {
            $stored["POSTGRES_PASSWORD"] = New-RandomSecret -ByteCount 24
            $dirty = $true
        }
        $pgPass = $stored["POSTGRES_PASSWORD"]
        [System.Environment]::SetEnvironmentVariable("POSTGRES_PASSWORD", $pgPass, "Process")
        Write-Host "Using unique per-machine local POSTGRES_PASSWORD."
    }

    if ($dirty) {
        Save-LocalSecretsMap -Path $secretsFile -Map $stored
    }

    $dbUrl = $env:DATABASE_URL
    $needsGeneratedDbUrl = [string]::IsNullOrWhiteSpace($dbUrl)
    if (-not $needsGeneratedDbUrl) {
        foreach ($examplePw in $KnownExampleDbPasswords) {
            if ($dbUrl.Contains(":$examplePw@")) {
                $needsGeneratedDbUrl = $true
                break
            }
        }
    }
    if ($needsGeneratedDbUrl) {
        $pgPort = if ([string]::IsNullOrWhiteSpace($env:POSTGRES_PORT)) { "5432" } else { $env:POSTGRES_PORT }
        [System.Environment]::SetEnvironmentVariable(
            "DATABASE_URL",
            "postgresql+asyncpg://flowtracer:$pgPass@127.0.0.1:$pgPort/flowtracer",
            "Process"
        )
    }
}

function Assert-CommandExists {
    param([Parameter(Mandatory = $true)][string]$Name)

    if (-not (Get-Command -Name $Name -ErrorAction SilentlyContinue)) {
        throw "Required command '$Name' was not found on PATH."
    }
}

function Wait-ComposeServicesHealthy {
    param(
        [Parameter(Mandatory = $true)][string]$ComposePath,
        [Parameter(Mandatory = $true)][string[]]$Services,
        [int]$TimeoutSeconds = 60
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $allHealthy = $true
        foreach ($service in $Services) {
            $containerId = (& docker compose -f $ComposePath ps -q $service 2>$null | Select-Object -First 1)
            if ([string]::IsNullOrWhiteSpace($containerId)) {
                $allHealthy = $false
                break
            }
            $health = (& docker inspect --format "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}" $containerId.Trim() 2>$null)
            if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($health) -or $health.Trim() -notin @("healthy", "running")) {
                $allHealthy = $false
                break
            }
        }
        if ($allHealthy) {
            return
        }
        Start-Sleep -Seconds 2
    }

    throw "Timed out waiting for Docker services ($($Services -join ', ')) to become healthy."
}

function Stop-StartedProcesses {
    param([System.Diagnostics.Process[]]$Processes)

    foreach ($proc in $Processes) {
        if ($null -ne $proc -and -not $proc.HasExited) {
            Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        }
    }
}

$loadedCount = Import-DotEnvFile -Path $EnvFile -WarnIfMissing
if ($loadedCount -gt 0) {
    Write-Host "Loaded $loadedCount environment variable(s) from $EnvFile."
}

$stateRoot = if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
    Join-Path ([System.IO.Path]::GetTempPath()) "flowtracer-dev-mvp"
} else {
    Join-Path $env:LOCALAPPDATA "FlowTracer\dev-mvp"
}
Ensure-UniqueLocalSecrets -StateDir $stateRoot
[System.Environment]::SetEnvironmentVariable("FLOWTRACER_BIND_HOST", $BindHost, "Process")
[System.Environment]::SetEnvironmentVariable("FLOWTRACER_API_HOST", $BindHost, "Process")

Assert-CommandExists -Name "uv"

if (-not $SkipDocker) {
    Assert-CommandExists -Name "docker"
    if (-not (Test-Path -LiteralPath $ComposeFile -PathType Leaf)) {
        throw "Compose file '$ComposeFile' was not found."
    }
    Write-Host "Starting postgres and redis via $ComposeFile (loopback binding: $BindHost)..."
    & docker compose -f $ComposeFile up -d postgres redis
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to start postgres and redis via Docker Compose."
    }
    Wait-ComposeServicesHealthy -ComposePath $ComposeFile -Services @("postgres", "redis") -TimeoutSeconds $ReadyTimeoutSeconds
    Write-Host "Postgres and Redis are healthy."
}

if (-not $SkipMigrations) {
    Write-Host "Running database migrations (alembic upgrade head)..."
    Push-Location -LiteralPath $BackendDir
    try {
        & uv run alembic upgrade head
        if ($LASTEXITCODE -ne 0) {
            throw "Alembic migration failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
}

$apiHost = $BindHost
$apiPort = if ([string]::IsNullOrWhiteSpace($env:FLOWTRACER_API_PORT)) { "8000" } else { $env:FLOWTRACER_API_PORT }
$logDir = Join-Path ([System.IO.Path]::GetTempPath()) "flowtracer-dev-mvp"
New-Item -ItemType Directory -Path $logDir -Force | Out-Null

$beatSchedule = Join-Path $logDir "celerybeat-schedule"
$started = @()

try {
    Write-Host "Starting API ($apiHost`:$apiPort), Celery worker, and Celery beat processes..."
    $apiProc = Start-Process -FilePath "uv" `
        -ArgumentList @("run", "uvicorn", "app.main:app", "--host", $apiHost, "--port", $apiPort, "--no-access-log") `
        -WorkingDirectory $BackendDir `
        -RedirectStandardOutput (Join-Path $logDir "api.stdout.log") `
        -RedirectStandardError (Join-Path $logDir "api.stderr.log") `
        -NoNewWindow -PassThru
    $started += $apiProc

    $workerProc = Start-Process -FilePath "uv" `
        -ArgumentList @("run", "celery", "--quiet", "-A", "app.tasks.celery_app:celery_app", "worker", "--pool=solo", "--loglevel=INFO") `
        -WorkingDirectory $BackendDir `
        -RedirectStandardOutput (Join-Path $logDir "worker.stdout.log") `
        -RedirectStandardError (Join-Path $logDir "worker.stderr.log") `
        -NoNewWindow -PassThru
    $started += $workerProc

    $beatProc = Start-Process -FilePath "uv" `
        -ArgumentList @("run", "celery", "--quiet", "-A", "app.tasks.celery_app:celery_app", "beat", "--schedule", $beatSchedule, "--loglevel=INFO") `
        -WorkingDirectory $BackendDir `
        -RedirectStandardOutput (Join-Path $logDir "beat.stdout.log") `
        -RedirectStandardError (Join-Path $logDir "beat.stderr.log") `
        -NoNewWindow -PassThru
    $started += $beatProc

    $readyUrl = "http://127.0.0.1:$apiPort/api/v1/health/ready"
    Write-Host "Probing readiness endpoint $readyUrl (timeout: ${ReadyTimeoutSeconds}s)..."

    $deadline = (Get-Date).AddSeconds($ReadyTimeoutSeconds)
    $ready = $false
    while ((Get-Date) -lt $deadline) {
        if ($apiProc.HasExited) {
            throw "API process exited early with code $($apiProc.ExitCode). Inspect logs in $logDir."
        }
        try {
            $response = Invoke-WebRequest -Uri $readyUrl -UseBasicParsing -TimeoutSec 3
            if ($response.StatusCode -eq 200) {
                $ready = $true
                break
            }
        }
        catch {
            Start-Sleep -Seconds 1
        }
    }

    if (-not $ready) {
        throw "API readiness probe at $readyUrl did not return HTTP 200 within ${ReadyTimeoutSeconds}s. Inspect logs in $logDir."
    }

    Write-Host ""
    Write-Host "FlowTracer SaaS Web MVP backend is READY."
    Write-Host "  Health ready : $readyUrl"
    Write-Host "  Bind host    : $apiHost"
    Write-Host "  API PID      : $($apiProc.Id)"
    Write-Host "  Worker PID   : $($workerProc.Id)"
    Write-Host "  Beat PID     : $($beatProc.Id)"
    Write-Host "  Logs         : $logDir"
    Write-Host "  Stop command : Stop-Process -Id $($apiProc.Id), $($workerProc.Id), $($beatProc.Id)"
}
catch {
    Stop-StartedProcesses -Processes $started
    throw
}
