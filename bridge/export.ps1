param(
    [int]$Days = 30,
    [int]$MaxPages = 100,
    [string]$Output = "",
    [switch]$Dashboard
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$Session = Join-Path $Root ".secrets\huawei-health\session.json"
$HealthScript = Join-Path $Root "vendor\huawei-health-cloud-export\scripts\health.py"
$DashboardScript = Join-Path $Root "vendor\huawei-health-cloud-export\scripts\dashboard.py"

if (-not (Test-Path $Python)) {
    throw "未找到项目 Python 环境：$Python"
}
if (-not (Test-Path $Session)) {
    throw "未找到华为会话。请先运行 bridge\login.ps1 完成一次浏览器授权。"
}
if ($Days -lt 1) {
    throw "Days 必须大于 0。"
}

if (-not $Output) {
    $Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $Output = Join-Path $Root "exports\huawei-$Stamp"
}

$Output = [System.IO.Path]::GetFullPath($Output)
$env:PYTHONUTF8 = "1"

Write-Host "开始导出最近 $Days 天数据..." -ForegroundColor Cyan
Write-Host "输出目录：$Output"

& $Python -X utf8 $HealthScript export `
    --session $Session `
    --output $Output `
    --days $Days `
    --max-pages $MaxPages
$ExitCode = $LASTEXITCODE

if ($ExitCode -eq 1) {
    throw "导出失败。已保留的错误信息见上方输出。"
}

$Manifest = Join-Path $Output "manifest.json"
if (-not (Test-Path $Manifest)) {
    throw "导出结束但未找到 manifest.json。"
}

if ($Dashboard) {
    Write-Host "生成离线健康大屏..." -ForegroundColor Cyan
    & $Python -X utf8 $DashboardScript `
        --input $Output `
        --output (Join-Path $Output "dashboard.html")
    if ($LASTEXITCODE -eq 1) {
        throw "大屏生成失败。"
    }
}

Write-Host ""
Write-Host "导出完成。状态：$(
    if ($ExitCode -eq 2) { '部分覆盖（这是正常的 partial 结果）' } else { '完整' }
)" -ForegroundColor Green
Write-Host "数据目录：$Output"
Write-Host "覆盖报告：$Manifest"
if ($Dashboard) {
    Write-Host "离线大屏：$(Join-Path $Output 'dashboard.html')"
}
