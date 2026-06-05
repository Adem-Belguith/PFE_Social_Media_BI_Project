<#
  start.ps1 — one-command local launch of the Engagement Intelligence stack.

  The project runs entirely on your machine (no paid server needed). This
  script brings the stack up, waits until it is healthy, checks the warehouse
  has data, and prints the URLs to open.

  Usage:
    .\start.ps1            Pull the published GHCR images, run the lean app
                           (database + MLflow + API + web). Recommended.
    .\start.ps1 -Full      Also run Airflow + Grafana/Prometheus + n8n.
    .\start.ps1 -Build     Build the images locally instead of pulling GHCR
                           (use when you have uncommitted code changes).
    .\start.ps1 -Down      Stop the stack (keeps data) and exit.

  First run on a fresh machine: the warehouse starts empty, so the API is
  "healthy but degraded" (scoring returns 503) until the pipeline has run
  once. The script detects this and prints the exact seed commands.
#>
param(
    [switch]$Full,
    [switch]$Build,
    [switch]$Tunnel,
    [switch]$Down
)

# Docker writes progress to stderr; with ErrorActionPreference 'Stop' PowerShell
# would treat that as fatal. Use 'Continue' and check $LASTEXITCODE explicitly.
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot

# --- compose file selection -------------------------------------------------
# Base file always; the GHCR overlay swaps build: -> image: ghcr.io/... so we
# run the published images. With -Build we omit it and build locally instead.
$composeArgs = @("-f", "docker-compose.yml")
if (-not $Build) { $composeArgs += @("-f", "docker-compose.ghcr.yml") }

# Lean = the user-facing product; -Full adds orchestration + observability.
$lean = @("newsroom-db", "mlflow", "api", "web")
$services = if ($Full) { @() } else { $lean }   # empty = all services

# Tunnel mode uses its own overlay (web rebuilt with a relative /api base,
# plus Caddy + cloudflared). Defined here so -Down can target it too.
$tunnelArgs = @("-f", "docker-compose.yml", "-f", "docker-compose.tunnel.yml")

# --- stop and exit ----------------------------------------------------------
if ($Down) {
    $dargs = if ($Tunnel) { $tunnelArgs } else { $composeArgs }
    Write-Host "Stopping the stack (data is kept)..." -ForegroundColor Cyan
    docker compose @dargs down
    exit 0
}

# --- free public URL via Cloudflare quick tunnel ----------------------------
if ($Tunnel) {
    docker info *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Docker is not running. Start Docker Desktop and retry." -ForegroundColor Red
        exit 1
    }
    if (-not (Test-Path .env)) { Copy-Item .env.example .env }

    Write-Host "Building the web image with a relative API path (/api)..." -ForegroundColor Cyan
    docker compose @tunnelArgs build web
    if ($LASTEXITCODE -ne 0) { Write-Host "web build failed." -ForegroundColor Red; exit 1 }

    Write-Host "Pulling the API image..." -ForegroundColor Cyan
    docker compose @tunnelArgs pull api

    Write-Host "Starting stack + Caddy + Cloudflare tunnel..." -ForegroundColor Cyan
    docker compose @tunnelArgs up -d newsroom-db mlflow api web caddy cloudflared
    if ($LASTEXITCODE -ne 0) { Write-Host "Failed to start. See: docker compose logs" -ForegroundColor Red; exit 1 }

    Write-Host -NoNewline "Waiting for the API"
    for ($i = 0; $i -lt 48; $i++) {
        $h = curl.exe -s --max-time 5 http://localhost:8001/health 2>$null
        if ($h -match '"status":"healthy"') { break }
        Write-Host -NoNewline "."; Start-Sleep 5
    }
    Write-Host ""

    Write-Host -NoNewline "Waiting for the public URL"
    $pub = $null
    for ($i = 0; $i -lt 24; $i++) {
        $logs = docker compose @tunnelArgs logs cloudflared 2>$null
        $m = [regex]::Match(($logs -join "`n"), 'https://[a-z0-9-]+\.trycloudflare\.com')
        if ($m.Success) { $pub = $m.Value; break }
        Write-Host -NoNewline "."; Start-Sleep 5
    }
    Write-Host ""

    Write-Host ""
    Write-Host "==================================================" -ForegroundColor Green
    if ($pub) {
        Write-Host " PUBLIC URL (share this to let people test):" -ForegroundColor Green
        Write-Host "   $pub" -ForegroundColor Green
    } else {
        Write-Host " Tunnel is starting but no URL yet. Check:" -ForegroundColor Yellow
        Write-Host "   docker compose -f docker-compose.yml -f docker-compose.tunnel.yml logs cloudflared" -ForegroundColor Yellow
    }
    Write-Host "==================================================" -ForegroundColor Green
    Write-Host "  Local check (same routing): http://localhost:8088"
    Write-Host "  The URL is valid while this stays running."
    Write-Host "  A quick-tunnel URL changes each restart (free, no account)."
    Write-Host "  Stop with:  .\start.ps1 -Tunnel -Down"
    Write-Host ""
    exit 0
}

# --- 1. ensure .env ---------------------------------------------------------
if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    Write-Host "Created .env from .env.example." -ForegroundColor Yellow
    Write-Host "  -> Set GOOGLE_API_KEY in .env to enable the AI assistant." -ForegroundColor Yellow
}

# --- 2. docker daemon up? ---------------------------------------------------
docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Docker does not appear to be running. Start Docker Desktop and retry." -ForegroundColor Red
    exit 1
}

# --- 3. pull or build -------------------------------------------------------
if ($Build) {
    Write-Host "Building images locally..." -ForegroundColor Cyan
    docker compose @composeArgs build @services
    if ($LASTEXITCODE -ne 0) { Write-Host "Build failed." -ForegroundColor Red; exit 1 }
} else {
    Write-Host "Pulling published images from GHCR (progress on stderr is normal)..." -ForegroundColor Cyan
    docker compose @composeArgs pull @services
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Pull reported an issue - continuing with any local images." -ForegroundColor Yellow
    }
}

# --- 4. start ---------------------------------------------------------------
Write-Host "Starting containers..." -ForegroundColor Cyan
docker compose @composeArgs up -d @services
if ($LASTEXITCODE -ne 0) {
    Write-Host "Failed to start containers. See: docker compose logs" -ForegroundColor Red
    exit 1
}

# --- 5. wait for the API ----------------------------------------------------
Write-Host -NoNewline "Waiting for the API"
$health = $null
for ($i = 0; $i -lt 48; $i++) {
    $health = curl.exe -s --max-time 5 http://localhost:8001/health 2>$null
    if ($health -match '"status":"healthy"') { break }
    Write-Host -NoNewline "."
    Start-Sleep 5
}
Write-Host ""
if ($health -notmatch '"status":"healthy"') {
    Write-Host "API did not become healthy in time. Check: docker compose logs api" -ForegroundColor Red
    exit 1
}
$modelLoaded = $health -match '"model_loaded":true'

# --- 6. is the warehouse seeded? --------------------------------------------
$facts = (docker compose @composeArgs exec -T newsroom-db `
        psql -U postgres -d newsroom -tAc `
        "SELECT COUNT(*) FROM warehouse.fact_post_metrics" 2>$null)
$facts = ("$facts").Trim()
$seeded = $false
if ($facts -match '^\d+$' -and [int]$facts -ge 80) { $seeded = $true }

# --- 7. summary -------------------------------------------------------------
Write-Host ""
Write-Host "==================================================" -ForegroundColor Green
Write-Host " Engagement Intelligence - stack is up" -ForegroundColor Green
Write-Host "==================================================" -ForegroundColor Green
Write-Host "  Web app   : http://localhost:3000"
Write-Host "  API docs  : http://localhost:8001/docs"
Write-Host "  MLflow    : http://localhost:5000"
if ($Full) {
    Write-Host "  Airflow   : http://localhost:8080  (admin / admin)"
    Write-Host "  Grafana   : http://localhost:3001  (admin / admin)"
    Write-Host "  Prometheus: http://localhost:9090"
    Write-Host "  n8n       : http://localhost:5678"
    Write-Host "  pgAdmin   : http://localhost:5050"
}
Write-Host ""
if ($seeded) {
    Write-Host "  Warehouse: $facts posts loaded." -ForegroundColor Green
    if ($modelLoaded) {
        Write-Host "  Model    : loaded - scoring + assistant are ready." -ForegroundColor Green
    } else {
        Write-Host "  Model    : NOT loaded. Train it once, then refresh:" -ForegroundColor Yellow
        Write-Host "             docker compose $($composeArgs -join ' ') run --rm airflow-scheduler python run_pipeline.py --with-ml" -ForegroundColor Yellow
    }
} else {
    Write-Host "  Warehouse is EMPTY - seed it once (first run only):" -ForegroundColor Yellow
    Write-Host "    docker compose $($composeArgs -join ' ') run --rm airflow-scheduler python scripts/init_db.py" -ForegroundColor Yellow
    Write-Host "    docker compose $($composeArgs -join ' ') run --rm airflow-scheduler python run_pipeline.py --with-ml" -ForegroundColor Yellow
    Write-Host "  (this pulls the airflow image once; afterwards the data persists in the volume)" -ForegroundColor Yellow
}
Write-Host ""
Write-Host "  Stop with:  .\start.ps1 -Down" -ForegroundColor DarkGray
Write-Host ""
