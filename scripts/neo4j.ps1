param(
    [ValidateSet('Start','Console','Stop','Env')][string]$Action = 'Start',
    [string]$JavaHome = 'C:\Program Files\Java\jdk-17'
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$runtimeDir = Join-Path $projectRoot 'runtime\neo4j-server'
$serverDir = Join-Path $runtimeDir 'neo4j-community-5.26.34'
$archivePath = Join-Path $runtimeDir 'neo4j-community-5.26.34-windows.zip'
$authPath = Join-Path $runtimeDir 'local-auth.json'
$projectPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $authPath)) {
    if ($Action -in @('Stop','Env')) { throw 'Start the local Neo4j instance first.' }
    New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null
    # Store credentials only in the ignored local runtime, never in console output.
    & $projectPython -c "import json,secrets,sys; from pathlib import Path; Path(sys.argv[1]).write_text(json.dumps({'password':secrets.token_urlsafe(32)}),encoding='utf-8')" $authPath
    if ($LASTEXITCODE -ne 0) { throw 'Could not initialize local credentials.' }
}
$auth = Get-Content -LiteralPath $authPath -Raw | ConvertFrom-Json
$env:NEO4J_URI = 'bolt://127.0.0.1:17687'
$env:NEO4J_USER = 'neo4j'
$env:NEO4J_PASSWORD = $auth.password
$env:NEO4J_DATABASE = 'neo4j'
if ($Action -eq 'Env') { Write-Output 'Configured this shell for the local project Neo4j instance.'; return }
$env:JAVA_HOME = $JavaHome
if (-not (Test-Path -LiteralPath (Join-Path $JavaHome 'bin\java.exe'))) { throw 'Java 17 or 21 is required; set -JavaHome.' }
if (-not (Test-Path -LiteralPath $serverDir)) {
    if ($Action -eq 'Stop') { throw 'Server is not installed.' }
    if (-not (Test-Path -LiteralPath $archivePath)) {
        throw 'Download https://dist.neo4j.org/neo4j-community-5.26.34-windows.zip to runtime/neo4j-server/ first.'
    }
    $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $archivePath).Hash
    if ($actualHash -ne 'B9E110CA379B06FDE84BAAC0F0AE31AE2453D6C314E0F474F98253736BEEFD25') {
        throw 'Neo4j archive does not match the pinned distribution hash.'
    }
    Expand-Archive -LiteralPath $archivePath -DestinationPath $runtimeDir
    @'
server.default_listen_address=127.0.0.1
server.bolt.enabled=true
server.bolt.listen_address=127.0.0.1:17687
server.bolt.advertised_address=127.0.0.1:17687
server.http.enabled=true
server.http.listen_address=127.0.0.1:17474
server.http.advertised_address=127.0.0.1:17474
server.https.enabled=false
server.memory.heap.initial_size=512m
server.memory.heap.max_size=1g
server.memory.pagecache.size=512m
dbms.security.auth_enabled=true
'@ | Set-Content -LiteralPath (Join-Path $serverDir 'conf\neo4j.conf') -Encoding utf8
    & (Join-Path $serverDir 'bin\neo4j-admin.bat') dbms set-initial-password $auth.password | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Neo4j password initialization failed.' }
}
if ($Action -eq 'Console') {
    & (Join-Path $serverDir 'bin\neo4j.bat') console
    exit $LASTEXITCODE
}
if ($Action -eq 'Stop') {
    & $projectPython (Join-Path $PSScriptRoot 'local_neo4j_control.py') stop
    if ($LASTEXITCODE -eq 0) { Write-Output 'Stopped the recorded local Neo4j JVM with Ctrl-C.' }
    exit $LASTEXITCODE
}
$consoleRecorded = Test-Path -LiteralPath (Join-Path $runtimeDir 'console-process.json')
$consoleRunning = $false
if ($consoleRecorded) {
    & $projectPython (Join-Path $PSScriptRoot 'local_neo4j_control.py') running 2>$null
    $consoleRunning = $LASTEXITCODE -eq 0
}
if (-not $consoleRunning) {
    & $projectPython (Join-Path $PSScriptRoot 'local_neo4j_control.py') start --java-home $JavaHome
    if ($LASTEXITCODE -ne 0) { throw 'Could not start and record local console identity.' }
}
Write-Output 'Local Neo4j is starting at bolt://127.0.0.1:17687 (Browser http://127.0.0.1:17474).'
Write-Output 'Run scripts/check_graph.py to check readiness; credentials were set in this shell only.'
