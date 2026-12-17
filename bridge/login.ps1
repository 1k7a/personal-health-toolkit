param(
    [string]$Session = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot

if (-not $Session) {
    $Session = Join-Path $Root ".secrets\huawei-health\session.json"
}

$Node = (Get-Command node -ErrorAction SilentlyContinue).Source
if (-not $Node) {
    throw "未找到 Node.js。请先安装 Node.js LTS。"
}

$NodePath = @(
    (Join-Path $Root ".local\browser\node_modules"),
    (Join-Path $Root "node_modules")
) | Where-Object { Test-Path (Join-Path $_ "playwright") } | Select-Object -First 1
if (-not $NodePath) {
    throw "未找到 Playwright。请在项目根目录执行：npm install; npx playwright install chromium"
}

$env:NODE_PATH = $NodePath
& $Node (Join-Path $Root "bridge\login_huawei.js") --out $Session --timeout-ms 900000
if ($LASTEXITCODE -ne 0) {
    throw "授权未完成。请查看上方日志中的阶段信息。"
}

Write-Host ""
Write-Host "授权完成。之后日常导出不需要手机，也不需要再登录。" -ForegroundColor Green
