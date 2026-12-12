[CmdletBinding()]
param(
    [ValidateSet('Up','Down','Status','Reset')]
    [string]$Action = 'Status',
    [switch]$Full
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$compose = Join-Path $root 'compose.dev.yaml'
$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) {
    throw 'Docker Desktop with the Compose v2 plugin is required for the development stack.'
}

$composeArgs = @('compose', '--project-directory', $root, '-f', $compose)
$envFile = Join-Path $root '.env'
if (Test-Path -LiteralPath $envFile) {
    $composeArgs += @('--env-file', $envFile)
}
if ($Full) {
    $composeArgs += @('--profile', 'full')
}

function Invoke-Compose {
    param([Parameter(Mandatory)][string[]]$Arguments)
    & $docker.Source @composeArgs @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose failed with exit code $LASTEXITCODE"
    }
}

switch ($Action) {
    'Up' {
        # Validate interpolation before creating containers, then wait for every
        # healthcheck so a successful command means the stack is usable.
        Invoke-Compose @('config', '--quiet')
        Invoke-Compose @('up', '-d', '--wait', '--wait-timeout', '180')
        Invoke-Compose @('ps')
        Write-Output 'PostgreSQL audit database: postgresql://127.0.0.1:5432/ethnomed'
        if ($Full) {
            Write-Output 'Langfuse: http://127.0.0.1:3000'
            Write-Output 'Report API: http://127.0.0.1:18868'
            Write-Output 'Neo4j browser: http://127.0.0.1:17474'
        }
    }
    'Down' {
        Invoke-Compose @('down')
    }
    'Status' {
        Invoke-Compose @('ps', '--all')
    }
    'Reset' {
        $answer = Read-Host 'Reset removes local development volumes. Type RESET to continue'
        if ($answer -ne 'RESET') {
            throw 'Reset cancelled.'
        }
        Invoke-Compose @('down', '-v')
    }
}
