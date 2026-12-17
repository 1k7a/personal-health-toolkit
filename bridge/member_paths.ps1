param(
    [ValidateSet("self", "dad", "mom")]
    [string]$Member = "self",
    [switch]$Check
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $Root "bridge\members.json"

if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
    throw "未找到成员注册表：$ConfigPath"
}

$Config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Entry = $Config.members.$Member
if (-not $Entry) {
    throw "注册表中没有成员：$Member"
}

function Resolve-ProjectPath {
    param([string]$Relative)
    if ([string]::IsNullOrWhiteSpace($Relative)) { return $null }
    return [System.IO.Path]::GetFullPath((Join-Path $Root $Relative))
}

$Result = [ordered]@{
    member = $Member
    display_name = $Entry.display_name
    connected = [bool]$Entry.connected
    sync_policy = $Entry.sync_policy
    read_policy = $Entry.read_policy
    archive_root = Resolve-ProjectPath $Entry.archive_root
    clinical_entry = Resolve-ProjectPath $Entry.clinical_entry
    family_history_entry = Resolve-ProjectPath $Entry.family_history_entry
    session = Resolve-ProjectPath $Entry.session
    output = Resolve-ProjectPath $Entry.output
    database = Resolve-ProjectPath $Entry.database
    analysis_dir = Resolve-ProjectPath $Entry.analysis_dir
}

if ($Check) {
    $Checks = [ordered]@{}
    foreach ($Key in @("archive_root", "clinical_entry", "family_history_entry", "session", "output", "database", "analysis_dir")) {
        $Path = $Result[$Key]
        $Checks[$Key] = if ($null -eq $Path) { "not_configured" } elseif (Test-Path -LiteralPath $Path) { "ok" } else { "missing" }
    }
    $Result["checks"] = $Checks
    $Required = @("archive_root", "clinical_entry", "session", "output", "analysis_dir")
    $MissingRequired = @($Required | Where-Object { $Checks[$_] -eq "missing" })
    $Result["ready"] = ($MissingRequired.Count -eq 0)
}

$Result | ConvertTo-Json -Depth 5
