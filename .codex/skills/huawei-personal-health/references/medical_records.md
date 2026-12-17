# 医疗资料整理规则

## 目录

以下是示例布局，实际根目录由 `bridge/members.json` 中该成员的 `archive_root` 决定。

- `{archive_root}/02_体检报告/YYYY/`：历年体检 PDF，按年份分目录。
- `{archive_root}/03_就医记录/门诊/YYYY/`：门诊检验截图、就诊记录。
- `{archive_root}/03_就医记录/口腔/`：牙科治疗史和计划。
- `{archive_root}/07_健康问题与指标跟踪/`：问题清单、证据链、随访节奏。
- `{archive_root}/08_趋势分析/`：跨年度指标趋势。
- `{archive_root}/09_年度健康报告/`：年度摘要和行动清单。
- `exports/health-dashboard/`：结构化底账、来源索引、验证报告和派生看板；不是原始资料。
- `exports/health-mobile/`：手机离线就诊包（PDF、PNG、独立 HTML）；不是事实源。

## 命名

- 体检：`YYYY-MM-DD_机构_资料类型.pdf`
- 门诊：`YYYY-MM-DD_机构_资料类型_科室.jpg`
- 同一报告多页：追加 `_第N页`
- 同一报告多次截图：追加 `_截图N`
- 日期只能确认到月：写 `YYYY-MM`，并在索引中注明“以原件为准”

## 读取顺序

1. `{archive_root}/README.md`：当前状态、资料边界、未完成事项。
2. `{archive_root}/00_个人基本档案/个人基本档案.md`：身份、体检机构、关键异常。
3. `{archive_root}/00_个人基本档案/症状与生活方式问答.md`：主观症状、追问记录、已确认事实。
4. `{archive_root}/07_健康问题与指标跟踪/健康问题与指标跟踪.md`：问题编号、证据链、状态。
5. `{archive_root}/07_健康问题与指标跟踪/症状问题解读与建议.md`：最典型可能、置信度、建议。
6. `{archive_root}/08_趋势分析/`、`{archive_root}/09_年度健康报告/`：跨年度趋势和年度行动。

原始 PDF/图片只在两种情况下打开：核对关键数值、核对表格/分期/病理描述。

## 证据优先级

1. 原始报告 PDF/图片（最高）。
2. 从原件提取并标注来源的 Markdown。
3. 本人回忆和补充（标“本人补充”）。
4. 华为穿戴趋势（只说明行为/趋势，不作诊断）。

冲突时以原始报告为准；原件看不清就写“识别不清”，不要补猜测值。

## 体检/门诊提取

- 有文字层的 PDF：先提取文本，再抽查关键值。
- 扫描版 PDF：渲染 300 DPI，用原生图片理解读表格、箭头、分期和手写；用 OCR 复核数字、单位、参考区间。
- 门诊截图：原生图片理解优先看版式和箭头，OCR 复核数值；截图可能裁掉抬头、参考区间或备注，必要时标注“以原件为准”。
- 同一指标跨年度比较时，先确认单位和参考区间是否一致。

## 结论写法

- 用“最典型可能 / 置信度 / 建议 / 待确认”，不写确诊。
- 置信度分高、中、低；低置信度不等于低概率，低概率项要单独标“低概率、仅观察”。
- 只列有资料支持的方向；不要为了显得全面而堆罕见病。

## 闭环与低概率

- 之前异常、后来复查正常：标“已闭环”，不再要求复查；除非风险很高或出现新症状。
- 已根除的感染写明治疗、复查日期和结果，不再重复治疗。
- 已正常的甲功、肝酶、空腹血糖、肌酐等，不因“曾经异常”反复开单。
- 低概率鉴别可以列，但必须写“低概率、仅观察”，不要配套安排检查。

## 隐私

- 原始 PDF、JPG、PNG、DICOM、SQLite、`exports/`、`.secrets/`、`raw/` 不入 Git。
- Markdown 提交前检查姓名、出生日期、户籍、身份证号、手机号、住址。
- 公开仓库不提交个人健康档案；需要提交时先脱敏或改为私有仓库。
- 报告只写与健康管理相关的信息，不复述完整身份证号、住址和联系方式。

## 断链检查

修改 Markdown 后，在仓库根目录运行：

```powershell
$root = (Get-Location).Path
$bad = @()
@('health-data') | ForEach-Object {
  $base = Join-Path $root $_
  if (Test-Path -LiteralPath $base) {
    Get-ChildItem -Recurse -Filter *.md -LiteralPath $base | ForEach-Object {
      $file = $_
      $dir = $file.DirectoryName
      $content = Get-Content -Raw -LiteralPath $file.FullName
      [regex]::Matches($content, '\]\(([^)]+)\)') | ForEach-Object {
        $target = $_.Groups[1].Value.Trim()
        if ($target -match '^(https?:|mailto:|#)') { return }
        $target = ($target -split '#')[0]
        if ([string]::IsNullOrWhiteSpace($target)) { return }
        if (-not (Test-Path -LiteralPath (Join-Path $dir $target))) {
          $bad += [pscustomobject]@{ File = $file.FullName; Target = $target }
        }
      }
    }
  }
}
if ($bad.Count -eq 0) { 'OK: 0 broken links' } else { $bad | Format-Table -AutoSize }
```

## 常见错误

- 把华为趋势当成诊断。
- 看到旧异常就要求复查，忽略后来已正常的结果。
- 只读 OCR 不核原件，导致日期、单位或分期错误。
- 把体检 PDF、门诊截图提交到 Git。
- 报告里写“体检未接入”，但本地其实已有 `{archive_root}/02_体检报告/`。
