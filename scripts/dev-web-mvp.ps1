<#
.SYNOPSIS
    Starts the local FlowTracer SaaS Web MVP backend stack on Windows.
.DESCRIPTION
    Loads backend/.env (or warns if missing), starts Postgres and Redis via Docker Compose,
    runs Alembic migrations, starts the API, Celery worker, and Celery beat processes,
    and probes /api/v1/health/ready until the API reports ready.
#>
[CmdletBinding()]
param(
    [string]$EnvFile = "",
    [string]$ComposeFile = "",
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

function Import-DotEnvFile {
    param([Parameter(Mandatory = $true)][string]$Path)

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        Write-Warning "Environment file '$Path' was not found. Copy backend/.env.example to backend/.env before starting; continuing with current process environment."
        return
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

    Write-Host "Loaded $loadedCount environment variable(s) from $Path."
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

Import-DotEnvFile -Path $EnvFile
Assert-CommandExists -Name "uv"

if (-not $SkipDocker) {
    Assert-CommandExists -Name "docker"
    if (-not (Test-Path -LiteralPath $ComposeFile -PathType Leaf)) {
        throw "Compose file '$ComposeFile' was not found."
    }
    Write-Host "Starting postgres and redis via $ComposeFile..."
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

$apiHost = if ([string]::IsNullOrWhiteSpace($env:FLOWTRACER_API_HOST)) { "127.0.0.1" } else { $env:FLOWTRACER_API_HOST }
$apiPort = if ([string]::IsNullOrWhiteSpace($env:FLOWTRACER_API_PORT)) { "8000" } else { $env:FLOWTRACER_API_PORT }
$logDir = Join-Path ([System.IO.Path]::GetTempPath()) "flowtracer-dev-mvp"
New-Item -ItemType Directory -Path $logDir -Force | Out-Null

$beatSchedule = Join-Path $logDir "celerybeat-schedule"
$started = @()

try {
    Write-Host "Starting API, Celery worker, and Celery beat processes..."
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
