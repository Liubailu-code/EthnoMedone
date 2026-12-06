[CmdletBinding()]
param(
    [ValidateSet('Up','Down','Status','Reset')]
    [string]$Action = 'Status',
    [switch]$Full
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$compose = Join-Path $root 'compose.dev.yaml'
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker Desktop is required for the development stack.'
}

$profiles = if ($Full) { @('--profile','full') } else { @() }
$args = @('compose','-f',$compose) + $profiles
switch ($Action) {
    'Up' {
        & docker @args up -d
        & docker @args ps
        Write-Output 'PostgreSQL: http://127.0.0.1:5432 (local protocol)'
        if ($Full) { Write-Output 'Langfuse: http://127.0.0.1:3000; Neo4j browser: http://127.0.0.1:17474' }
    }
    'Down' { & docker @args down }
    'Status' { & docker @args ps }
    'Reset' {
        $answer = Read-Host 'Reset removes local development volumes. Type RESET to continue'
        if ($answer -ne 'RESET') { throw 'Reset cancelled.' }
        & docker @args down -v
    }
}
