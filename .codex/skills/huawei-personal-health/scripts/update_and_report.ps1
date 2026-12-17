param(
    [string]$Root = "",
    [ValidateRange(1, 365)][int]$SinceDays = 60,
    [ValidateSet("self", "dad", "mom")]
    [string]$Member = "self"
)

$ErrorActionPreference = "Stop"
if (-not $Root) {
    $Root = Join-Path $PSScriptRoot "..\..\..\.."
}
$Root = [System.IO.Path]::GetFullPath($Root)
$History = Join-Path $Root "bridge\history.ps1"
$Login = Join-Path $Root "bridge\login.ps1"
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$Analyzer = Join-Path $Root "bridge\analyze_history.py"
$ConfigPath = Join-Path $Root "bridge\members.json"
if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
    throw "项目缺少成员注册表：$ConfigPath"
}
$Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Entry = $Config.members.$Member
if (-not $Entry) {
    throw "成员注册表中没有：$Member"
}
function Resolve-MemberPath {
    param([string]$Relative)
    if ([string]::IsNullOrWhiteSpace($Relative)) { return $null }
    return [System.IO.Path]::GetFullPath((Join-Path $Root $Relative))
}
$Session = Resolve-MemberPath $Entry.session
$Output = Resolve-MemberPath $Entry.output
$Database = Resolve-MemberPath $Entry.database
$Analysis = Resolve-MemberPath $Entry.analysis_dir
$ArchiveRoot = Resolve-MemberPath $Entry.archive_root
$Inventory = Join-Path $Output "inventory.json"
$Report = Join-Path $Analysis "PERSONAL_HEALTH_BASELINE.md"
$Baseline = Join-Path $Analysis "personal_baseline.json"

foreach ($required in @($History, $Login, $Python, $Analyzer)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
        throw "项目缺少必要文件：$required"
    }
}

function Test-AuthFailure {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return $false }
    return $Text -match '(?i)401|403|unauthori[sz]ed|forbidden|认证|授权|会话|令牌|token|refresh|未找到华为会话'
}

function Invoke-Sync {
    param([string]$Since)
    $shell = Get-Command pwsh -ErrorAction SilentlyContinue
    if (-not $shell) {
        $shell = Get-Command powershell -ErrorAction SilentlyContinue
    }
    if (-not $shell) {
        throw "未找到 PowerShell，无法调用 bridge\history.ps1。"
    }
    $lines = @(
        & $shell.Source -NoProfile -File $History `
            -Action backfill -Session $Session -Output $Output -Since $Since 2>&1
    )
    $code = $LASTEXITCODE
    return [pscustomobject]@{
        Code = $code
        Text = ($lines | ForEach-Object { [string]$_ }) -join "`n"
    }
}

Set-Location -LiteralPath $Root
$since = (Get-Date).AddDays(-$SinceDays).ToString("yyyy-MM-dd")
$sync = $null
$needsLogin = $false

if (-not (Test-Path -LiteralPath $Session -PathType Leaf)) {
    $needsLogin = $true
    $sync = [pscustomobject]@{ Code = 1; Text = "未找到华为会话" }
}
else {
    $sync = Invoke-Sync -Since $since
    $needsLogin = (($sync.Code -eq 1 -or $sync.Code -eq 2) -and (Test-AuthFailure -Text $sync.Text))
}

if ($needsLogin) {
    if ($Member -ne "self") {
        throw "成员 $($Entry.display_name) 的会话缺失或失效，需要该成员本人在场完成登录；脚本不会自动打开家人的登录窗口。"
    }
    & $Login -Session $Session
    if ($LASTEXITCODE -ne 0) {
        throw "华为登录未完成；没有生成新报告。"
    }
    $sync = Invoke-Sync -Since $since
    if (($sync.Code -eq 1 -or $sync.Code -eq 2) -and (Test-AuthFailure -Text $sync.Text)) {
        throw "重新登录后仍无法验证华为会话；没有生成新报告。"
    }
}

if ($sync.Code -eq 1) {
    throw "同步失败；没有生成新报告。若提示会话失效，请重新登录后再试。"
}
if ($sync.Code -ne 0 -and $sync.Code -ne 2) {
    throw "同步返回未识别的退出码；没有生成新报告。"
}
if (-not (Test-Path -LiteralPath $Database -PathType Leaf)) {
    throw "同步没有形成本地数据库；没有生成新报告。"
}

$null = @(& $Python -X utf8 $Analyzer --database $Database --output $Analysis 2>&1)
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $Report -PathType Leaf)) {
    throw "本地健康分析失败；请检查项目环境。"
}

$inventoryStatus = "unknown"
$inventorySummary = $null
if (Test-Path -LiteralPath $Inventory -PathType Leaf) {
    try {
        $inventoryObject = Get-Content -LiteralPath $Inventory -Raw -Encoding UTF8 | ConvertFrom-Json
        $inventoryStatus = [string]$inventoryObject.status
        $inventorySummary = $inventoryObject.summary
    }
    catch { $inventoryStatus = "unreadable" }
}

$cutoff = $null
if (Test-Path -LiteralPath $Baseline -PathType Leaf) {
    try {
        $baselineObject = Get-Content -LiteralPath $Baseline -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($name in @("analysis_cutoff", "cutoff", "analysisCutoff")) {
            if ($baselineObject.PSObject.Properties.Name -contains $name) {
                $cutoff = [string]$baselineObject.$name
                break
            }
        }
    }
    catch { }
}

$MedicalRoot = $ArchiveRoot
$ExamRoot = Join-Path $MedicalRoot "02_体检报告"
$ClinicRoot = Join-Path $MedicalRoot "03_就医记录"
$DashboardRoot = Join-Path $Root "exports\health-dashboard"
$MobileRoot = Join-Path $Root "exports\health-mobile"
$ExamCount = 0
$ClinicCount = 0
if (Test-Path -LiteralPath $ExamRoot -PathType Container) {
    $ExamCount = @(Get-ChildItem -LiteralPath $ExamRoot -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -ieq ".pdf" }).Count
}
if (Test-Path -LiteralPath $ClinicRoot -PathType Container) {
    $ClinicCount = @(Get-ChildItem -LiteralPath $ClinicRoot -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -match '^\.(jpg|jpeg|png)$' }).Count
}
$MedicalStatus = if (Test-Path -LiteralPath $MedicalRoot -PathType Container) {
    "已接入：体检 PDF $ExamCount 份；门诊图片 $ClinicCount 张"
} else {
    "未接入"
}

$result = [ordered]@{
    member = $Member
    display_name = $Entry.display_name
    connected = [bool]$Entry.connected
    sync_exit_code = $sync.Code
    sync_status = $inventoryStatus
    partial = ($sync.Code -eq 2 -or $inventoryStatus -ne "complete")
    since = $since
    analysis_cutoff = $cutoff
    report = $Report
    baseline = $Baseline
    latest_28d = (Join-Path $Analysis "latest_28d.csv")
    anomalies = (Join-Path $Analysis "anomalies.csv")
    medical_exams = $MedicalStatus
    medical_archive = $MedicalRoot
    dashboard_html = (Join-Path $DashboardRoot "health-visit-dashboard.html")
    dashboard_data = (Join-Path $DashboardRoot "dashboard_data.json")
    dashboard_validation = (Join-Path $DashboardRoot "validation_report.md")
    mobile_bundle = $MobileRoot
    mobile_pdf = (Join-Path $MobileRoot "health-visit-report.pdf")
}
if ($null -ne $inventorySummary) { $result.inventory_summary = $inventorySummary }
Write-Output ($result | ConvertTo-Json -Depth 5)
