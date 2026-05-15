# Express FM — Airflow Deployment Script (PowerShell)
# This script initializes and starts the Airflow Docker stack

Write-Host ""
Write-Host "╔════════════════════════════════════════════════════════════════╗" -ForegroundColor Cyan
Write-Host "║     Express FM — Airflow Stack Deployment                     ║" -ForegroundColor Cyan
Write-Host "╚════════════════════════════════════════════════════════════════╝" -ForegroundColor Cyan
Write-Host ""

# Check if Docker is installed
try {
    $dockerVersion = docker --version
    Write-Host "✅ Docker found: $dockerVersion" -ForegroundColor Green
} catch {
    Write-Host "❌ ERROR: Docker is not installed or not in PATH" -ForegroundColor Red
    Write-Host ""
    Write-Host "Please install Docker Desktop from: https://www.docker.com/products/docker-desktop" -ForegroundColor Yellow
    Write-Host "After installation, restart your terminal and run this script again."
    Read-Host "Press Enter to exit"
    exit 1
}

Write-Host ""

# Change to script directory
$scriptDir = Split-Path -Parent $MyInvocation.MyCommandPath
Set-Location $scriptDir
Write-Host "📁 Working directory: $(Get-Location)" -ForegroundColor Blue
Write-Host ""

# Check if docker-compose.yml exists
if (-not (Test-Path "docker-compose.yml")) {
    Write-Host "❌ ERROR: docker-compose.yml not found in current directory" -ForegroundColor Red
    Write-Host "Please ensure you're running this from the project root"
    Read-Host "Press Enter to exit"
    exit 1
}

Write-Host "✅ docker-compose.yml found" -ForegroundColor Green
Write-Host ""

# Check if .env exists
if (-not (Test-Path ".env")) {
    Write-Host "⚠️  WARNING: .env file not found!" -ForegroundColor Yellow
    if (Test-Path ".env.example") {
        Write-Host "Creating .env from .env.example..." -ForegroundColor Yellow
        Copy-Item ".env.example" ".env"
        Write-Host "✅ .env created from template" -ForegroundColor Green
    } else {
        Write-Host "❌ ERROR: .env.example not found either" -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }
}

Write-Host "✅ .env file configured" -ForegroundColor Green
Write-Host ""

# Check Docker daemon
Write-Host "Checking Docker daemon..." -ForegroundColor Blue
try {
    docker ps | Out-Null
    Write-Host "✅ Docker daemon is running" -ForegroundColor Green
} catch {
    Write-Host "⚠️  Docker daemon not running. Please start Docker Desktop and try again." -ForegroundColor Yellow
    Read-Host "Press Enter to exit"
    exit 1
}

Write-Host ""
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host "Step 1/2: Initialize Airflow Database" -ForegroundColor Cyan
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host ""
Write-Host "Running: docker compose up airflow-init" -ForegroundColor Blue
Write-Host "This will:" -ForegroundColor Blue
Write-Host "  • Create the Airflow metadata database" -ForegroundColor Blue
Write-Host "  • Create the admin user (admin / admin)" -ForegroundColor Blue
Write-Host "  • Install dependencies" -ForegroundColor Blue
Write-Host ""

& docker compose up airflow-init
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "❌ FAILED: Airflow initialization failed" -ForegroundColor Red
    Write-Host "Check the logs above for details" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

Write-Host ""
Write-Host "✅ Airflow database initialized successfully" -ForegroundColor Green
Write-Host ""

Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host "Step 2/2: Start Airflow Services" -ForegroundColor Cyan
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host ""
Write-Host "Running: docker compose up -d" -ForegroundColor Blue
Write-Host "This will start:" -ForegroundColor Blue
Write-Host "  • Airflow Scheduler (task orchestration)" -ForegroundColor Blue
Write-Host "  • Airflow Webserver (UI at http://localhost:8080)" -ForegroundColor Blue
Write-Host "  • PostgreSQL metadata database" -ForegroundColor Blue
Write-Host ""

& docker compose up -d
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "❌ FAILED: Could not start Docker services" -ForegroundColor Red
    Write-Host "Check the logs above for details" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

Write-Host ""
Write-Host "✅ Airflow services started!" -ForegroundColor Green
Write-Host ""

Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host ""
Write-Host "✅ Deployment Complete!" -ForegroundColor Green
Write-Host ""
Write-Host "🎯 Next Steps:" -ForegroundColor Green
Write-Host ""
Write-Host "   1. Wait 20-30 seconds for services to fully start" -ForegroundColor Green
Write-Host ""
Write-Host "   2. Open your browser: http://localhost:8080" -ForegroundColor Green
Write-Host ""
Write-Host "   3. Log in with:" -ForegroundColor Green
Write-Host "      • Username: admin" -ForegroundColor Yellow
Write-Host "      • Password: admin" -ForegroundColor Yellow
Write-Host ""
Write-Host "   4. Find the DAG 'express_fm_daily_etl' and toggle it ON" -ForegroundColor Green
Write-Host ""
Write-Host "   5. The DAG will run automatically at 06:00 AM daily (Africa/Tunis)" -ForegroundColor Green
Write-Host ""
Write-Host "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host ""
Write-Host "📊 Check Service Status:" -ForegroundColor Blue
Write-Host "    docker compose ps" -ForegroundColor Gray
Write-Host ""
Write-Host "📋 View Logs:" -ForegroundColor Blue
Write-Host "    docker compose logs -f airflow-scheduler" -ForegroundColor Gray
Write-Host ""
Write-Host "⏹️  Stop Services:" -ForegroundColor Blue
Write-Host "    docker compose down" -ForegroundColor Gray
Write-Host ""
Write-Host "For more details, see AIRFLOW_SETUP.md" -ForegroundColor Blue
Write-Host ""

Write-Host "Checking service status..." -ForegroundColor Blue
Start-Sleep -Seconds 5

& docker compose ps
Write-Host ""
Write-Host "✅ Done! Open http://localhost:8080 in your browser" -ForegroundColor Green
Write-Host ""

Read-Host "Press Enter to exit"
