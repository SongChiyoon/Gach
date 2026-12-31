# 의존성을 설치한다. 필요한 런타임이 없으면 안내하고 멈춘다.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$tools = Join-Path $root '.tools'

function Find-Tool([string]$name, [string]$local) {
    $path = Join-Path $tools $local
    if (Test-Path $path) { return $path }
    $found = Get-Command $name -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    return $null
}

$uv = Find-Tool 'uv' 'uv\uv.exe'
$node = Find-Tool 'node' 'node\node.exe'
$chrome = @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA) |
    Where-Object { $_ } |
    ForEach-Object { Join-Path $_ 'Google\Chrome\Application\chrome.exe' } |
    Where-Object { Test-Path $_ } | Select-Object -First 1

$missing = @()
if (-not $uv) { $missing += 'uv (Python 관리 도구): https://docs.astral.sh/uv/getting-started/installation/' }
if (-not $node) { $missing += 'Node.js 20 이상: https://nodejs.org/ko/download' }
if (-not $chrome) { $missing += 'Google Chrome: https://www.google.com/chrome/' }
if ($missing) {
    Write-Host '다음을 설치한 뒤 다시 실행하세요.' -ForegroundColor Yellow
    $missing | ForEach-Object { Write-Host "  - $_" }
    exit 1
}

# .tools에 설치했으면 Python과 캐시도 그 안에 둔다
if (Test-Path (Join-Path $tools 'uv\uv.exe')) {
    $env:UV_CACHE_DIR = Join-Path $tools 'uv-cache'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $tools 'python'
    $env:npm_config_cache = Join-Path $tools 'npm-cache'
}
$env:PATH = (Split-Path -Parent $node) + ';' + $env:PATH

Push-Location $root
try {
    & $uv sync --locked
    if ($LASTEXITCODE) { throw 'Python 의존성 설치에 실패했습니다.' }
    & (Join-Path (Split-Path -Parent $node) 'npm.cmd') ci --ignore-scripts --no-fund --no-audit
    if ($LASTEXITCODE) { throw 'Node.js 의존성 설치에 실패했습니다.' }
    if (-not (Test-Path '.env')) {
        Copy-Item '.env.example' '.env'
        Write-Host '.env를 만들었습니다. ANTHROPIC_API_KEY를 넣거나 AGENT_MOCK=true로 바꾸세요.'
    }
    Write-Host '설치를 마쳤습니다. 실행: powershell -ExecutionPolicy Bypass -File scripts\run.ps1' -ForegroundColor Green
} finally { Pop-Location }
