# 백엔드와 UI를 함께 띄운다. Ctrl+C로 함께 내린다. -Mock을 붙이면 mock 실행이다.
param([switch]$Mock)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Host '먼저 설치하세요: powershell -ExecutionPolicy Bypass -File scripts\setup.ps1' -ForegroundColor Yellow
    exit 1
}
Push-Location $root
$previous = $env:AGENT_MOCK
try {
    if ($Mock) { $env:AGENT_MOCK = 'true' }
    & $python -m gach serve
    exit $LASTEXITCODE
} finally {
    $env:AGENT_MOCK = $previous
    Pop-Location
}
