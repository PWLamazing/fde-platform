[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$WithPlatform,
    [switch]$WithFeishu,
    [switch]$NoBuild
)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
$composeFile = Join-Path $repoRoot 'docker-compose.yml'
$composeArgs = @('compose', '-f', $composeFile)
if ($WithPlatform) { $composeArgs += @('--profile', 'platform') }
if ($WithFeishu) { $composeArgs += @('--profile', 'feishu') }

& docker @composeArgs config --quiet
if ($LASTEXITCODE -ne 0) {
    throw "Docker Compose configuration check failed (exit $LASTEXITCODE)."
}
if ($CheckOnly) {
    Write-Output 'Docker Compose configuration check passed.'
    return
}

if (-not $NoBuild) {
    & docker compose -f $composeFile --profile sandbox build fde-v2-sandbox
    if ($LASTEXITCODE -ne 0) {
        throw "Building fde-v2-sandbox image failed (exit $LASTEXITCODE)."
    }
}
$upArgs = $composeArgs + @('up', '-d')
if (-not $NoBuild) { $upArgs += '--build' }
$upArgs += @('--wait', '--wait-timeout', '240')

& docker @upArgs
if ($LASTEXITCODE -ne 0) {
    throw "FDE did not become ready (exit $LASTEXITCODE)."
}

$consolePort = if ($env:FDE_CONSOLE_PORT) { $env:FDE_CONSOLE_PORT } else { '18095' }
$consoleOrigin = if ($env:FDE_CONSOLE_PUBLIC_ORIGIN) { $env:FDE_CONSOLE_PUBLIC_ORIGIN } else { "http://127.0.0.1:$consolePort" }
Write-Output "[OK] FDE is up and healthy!"
Write-Output "Web Console : $consoleOrigin"
Write-Output "Admin User  : admin"
Write-Output "Get Password: docker compose -f '$composeFile' exec fde-product-console cat /etc/fde/setup/admin-password"
