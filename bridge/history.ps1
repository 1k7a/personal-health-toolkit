param(
    [ValidateSet("inventory", "backfill", "status", "build-db")]
    [string]$Action = "backfill",
    [string]$Output = "",
    [string]$Session = "",
    [string]$Since = "",
    [string]$Until = "",
    [int]$MaxPages = 0,
    [int]$MaxRequests = 0,
    [switch]$NoDb
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$HistoryScript = Join-Path $PSScriptRoot "huawei_history.py"
if (-not $Output) {
    $Output = Join-Path $Root "exports\huawei-history"
}
if (-not $Session) {
    $Session = Join-Path $Root ".secrets\huawei-health\session.json"
}
$Output = [System.IO.Path]::GetFullPath($Output)
$Session = [System.IO.Path]::GetFullPath($Session)

if (-not (Test-Path -LiteralPath $Python)) {
    throw "未找到项目 Python 环境：$Python"
}
if ($Action -ne "status" -and -not (Test-Path -LiteralPath $Session)) {
    throw "未找到华为会话。请先运行 bridge\login.ps1。"
}

function Protect-HealthDirectory {
    param([Parameter(Mandatory = $true)][string]$Path)

    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    $existingAcl = Get-Acl -LiteralPath $Path
    if ($existingAcl.AreAccessRulesProtected) {
        return
    }
    $acl = New-Object System.Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $identities = New-Object System.Collections.Generic.HashSet[string]
    [void]$identities.Add([System.Security.Principal.WindowsIdentity]::GetCurrent().Name)
    [void]$identities.Add(
        (New-Object System.Security.Principal.SecurityIdentifier("S-1-5-18")).Translate(
            [System.Security.Principal.NTAccount]
        ).Value
    )
    [void]$identities.Add(
        (New-Object System.Security.Principal.SecurityIdentifier("S-1-5-32-544")).Translate(
            [System.Security.Principal.NTAccount]
        ).Value
    )
    $sandbox = "$env:USERDOMAIN\CodexSandboxUsers"
    try {
        $null = (New-Object System.Security.Principal.NTAccount($sandbox)).Translate(
            [System.Security.Principal.SecurityIdentifier]
        )
        [void]$identities.Add($sandbox)
    }
    catch {
        # The group is present only when Codex sandboxing is installed.
    }
    foreach ($identity in $identities) {
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            $identity,
            [System.Security.AccessControl.FileSystemRights]::FullControl,
            [System.Security.AccessControl.InheritanceFlags]"ContainerInherit, ObjectInherit",
            [System.Security.AccessControl.PropagationFlags]::None,
            [System.Security.AccessControl.AccessControlType]::Allow
        )
        $acl.AddAccessRule($rule)
    }
    try {
        Set-Acl -LiteralPath $Path -AclObject $acl
    }
    catch {
        Write-Warning "无法加固数据目录 ACL；请确认该目录只允许本机账户访问。"
    }
}

if ($Action -ne "status") {
    Protect-HealthDirectory -Path $Output
}

$env:PYTHONUTF8 = "1"
$cliArguments = @(
    $HistoryScript,
    $Action,
    "--session", $Session,
    "--output", $Output
)
if ($Since) {
    $cliArguments += @("--since", $Since)
}
if ($Until) {
    $cliArguments += @("--until", $Until)
}
if ($MaxPages -gt 0) {
    $cliArguments += @("--max-pages-per-type", $MaxPages)
}
if ($MaxRequests -gt 0) {
    $cliArguments += @("--max-requests", $MaxRequests)
}
if ($NoDb) {
    $cliArguments += "--no-db"
}

& $Python -X utf8 @cliArguments
$ExitCode = $LASTEXITCODE
if ($ExitCode -eq 2) {
    Write-Host "历史任务尚未完整结束；已保存断点，可再次运行相同命令继续。" -ForegroundColor Yellow
}
exit $ExitCode
