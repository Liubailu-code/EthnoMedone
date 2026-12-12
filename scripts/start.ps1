param([int]$Port = 8000, [switch]$Baseline, [switch]$Synthetic, [switch]$Graph)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$projectPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $projectPython)) { throw 'Create .venv and install requirements-lock.txt first; see README.md.' }
if ($Baseline) {
    $env:ETHNOMED_BACKEND = 'sqlite-baseline'
    if (-not (Test-Path -LiteralPath 'data\ethnomedone.sqlite')) { throw 'Run scripts/create_demo.py for the SQLite baseline.' }
} else {
    $env:ETHNOMED_BACKEND = 'neo4j'
    & (Join-Path $PSScriptRoot 'neo4j.ps1') -Action Start
    $available = $false
    for ($attempt=0; $attempt -lt 30; $attempt++) {
        & $projectPython -c "from app import graph; s=graph.driver().session(); s.run('RETURN 1').consume(); s.close()" 2>$null
        if ($LASTEXITCODE -eq 0) { $available=$true; break }
        Start-Sleep -Seconds 1
    }
    if (-not $available) { throw 'Neo4j did not start; inspect runtime/neo4j-server logs.' }
    if ($Synthetic) {
        if (-not (Test-Path -LiteralPath 'data\synthetic-demo\versions.json')) {
            & $projectPython (Join-Path $PSScriptRoot 'synthetic_demo.py') generate data/synthetic-demo
            if ($LASTEXITCODE -ne 0) { throw 'Synthetic generation failed.' }
        }
        & $projectPython (Join-Path $PSScriptRoot 'synthetic_demo.py') install data/synthetic-demo --activate
        if ($LASTEXITCODE -ne 0) { throw 'Synthetic graph import failed.' }
    }
    & $projectPython -c "from app.graph import status; s=status(); print(s['status'], s['data_mode']); raise SystemExit(0 if s['ready'] else 1)"
    if ($LASTEXITCODE -ne 0) { throw 'Published core, evidence, identities or indexes are not ready. No implicit SQLite fallback.' }
}
& $projectPython -m uvicorn app.main:app --host 127.0.0.1 --port $Port
