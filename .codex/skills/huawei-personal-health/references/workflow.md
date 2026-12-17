# 长期复用工作流

## 本地入口

优先用 PowerShell 7 从项目根目录执行（避免 Windows PowerShell 5.1 对无 BOM UTF-8 中文字符的解析问题）：

```powershell
pwsh -NoProfile -File .\.codex\skills\huawei-personal-health\scripts\update_and_report.ps1
```

也可以显式指定项目目录和增量窗口：

```powershell
pwsh -NoProfile -File .\.codex\skills\huawei-personal-health\scripts\update_and_report.ps1 -Root . -SinceDays 60
```

默认成员是本人。只有用户明确要求更新某位家人时，才指定成员：

```powershell
pwsh -NoProfile -File .\.codex\skills\huawei-personal-health\scripts\update_and_report.ps1 -Member dad -SinceDays 60
```

家人成员必须有自己独立的 session 和输出目录；会话缺失时脚本会直接停止，不会自动打开家人的登录窗口。

脚本使用 `bridge\history.ps1 -Action backfill -Since <日期>`。最近 60 天是安全的滚动窗口：云端按版本的分页从 checkpoint 继续，日汇总窗口会有少量重叠请求，但不会重复写入本地记录。

## 状态解释

- `sync_exit_code=0` 且 inventory 为 `complete`：本轮同步完整。
- `sync_exit_code=2` 或 inventory 为 `partial`：可以使用已生成报告，但报告可能缺少部分类型或日期；下一次运行会从断点继续。
- 退出码 `1`：本地数据库不应被当作本轮新结果。脚本只在明确认证错误时自动打开登录页一次，其他错误直接停止。

`bridge\history.ps1 -Action status` 只能查看旧 inventory 和数据库清单，不能证明当前会话有效；会话有效性由实际同步时的令牌检查确认。

## 华为报告读取顺序

1. `analysis\personal_baseline.json`：长期个人基线和覆盖摘要。
2. `analysis\latest_28d.csv`：日常问题的近期窗口。
3. `analysis\latest_90d.csv`、周/月汇总和 `anomalies.csv`：需要趋势或异常复核时再读取。
4. `health.sqlite3`：只有需要字段级细查时按 SQL 读取少量行；不要把整个数据库交给模型。

当前报告默认排除数据库最新的一天，避免把未结束日期当成完整日。睡眠主会话、午睡、稳健异常基线和相关分析口径以项目内的 `HEALTH_DATA.md` 与报告附录为准。

## 就诊看板与手机携带

看板是派生视图，不替代 `exports\health-dashboard\labs.csv`、`problems.csv` 和原始报告。更新顺序：

1. 先跑证据索引、迁移映射和验证；任何 `unresolved`、哈希不一致或关键事实失败都不能交付。
2. 重建医生版看板、PDF 和页签截图。
3. 把 PDF 和截图放进 `exports\health-mobile\`，手机端优先看 PDF，不依赖本机路径或网络。

PowerShell 参考命令：

```powershell
$env:PYTHONIOENCODING='utf-8'
python exports\health-dashboard\build_evidence_index.py
python exports\health-dashboard\build_migration_map.py
python exports\health-dashboard\validate_health_data.py
python exports\health-dashboard\build_dashboard.py `
  --out exports\health-dashboard\health-visit-dashboard.html `
  --json-out exports\health-dashboard\dashboard_data.json `
  --viz-dir <可视化输出目录>
```

然后使用项目的 `render.py` 生成 iframe 预览，再运行 `capture_dashboard.js`。`capture_dashboard.js` 依赖 Playwright；本机模块通常在 `.local\browser\node_modules`，需要时设置 `NODE_PATH`。输出应至少包含：

- `health-visit-report.pdf`：给医生的离线版，优先发到手机。
- `health-visit-report-standalone.html`：无网络时可打开的交互版。
- `renal.png`、`hepatobiliary.png`、`cardio.png`、`problems.png`：微信/相册快速查看。

`exports\health-mobile\` 只是手机副本，原始 PDF/JPG 和底账仍保留在原位置。不要把个人健康资料上传到公开网页、公开网盘或公开 GitHub；手机传输优先使用本机 USB、AirDrop、微信文件传输助手、OneDrive 等私有渠道。

## 数据范围路由

默认只读本人。家人档案不进入日常上下文，只有以下情况才读取：

- 问题明确提到某位家人：只读该成员的 `clinical_entry` 和必要的同指标摘要。
- 问题问家族史或遗传风险：读本人档案的 `family_history_entry`，不读家人的设备数据。
- 共享风险指标需要家族对照：先读本人；只有对照会改变判断时，才读目标家人的同指标行。
- 用户明确要求全家汇总或多人对比。

所有成员路径从项目根目录的 `bridge/members.json` 解析。`connected=false` 或目录不存在时，报告“档案未接入”，不要猜测或用本人数据代替。家人数据必须带分析截止日期，超过 30 天未同步标为历史参考。

详细触发矩阵和读取预算见 [data_routing.md](data_routing.md)。

## 医疗档案读取顺序

1. `bridge/members.json`：确认成员、连接状态和 `clinical_entry` 路径。
2. 目标成员入口 `{archive_root}\README.md`：当前状态和资料边界。
3. `{archive_root}\00_个人基本档案\个人基本档案.md`：身份、机构沿革、关键异常、家族史。
4. `{archive_root}\00_个人基本档案\症状与生活方式问答.md`：主观症状和追问记录。
5. `{archive_root}\07_健康问题与指标跟踪\`：问题清单、证据链、状态、随访节奏。
6. `{archive_root}\08_趋势分析\`、`{archive_root}\09_年度健康报告\`：趋势和年度行动。

wiki 迁移完成后，以 `bridge/members.json` 的 `clinical_entry` 为准，不再依赖上面的固定目录名。

原始体检 PDF 和门诊图片只在核对关键数值、表格、分期或病理描述时打开；不要例行把整份 PDF 或所有截图发给模型。命名、证据优先级、OCR/原生图取舍和断链检查见 [medical_records.md](medical_records.md)。

## 健康数据边界

本工具能做个人趋势、基线、数据覆盖检查和行为偏离筛查；心率、压力、血氧等存在缺口时保持缺失，不补零。医疗档案放在目标成员的 `archive_root\02_体检报告\`、`03_就医记录\` 及对应 Markdown 中，与华为原始响应分离；原始 PDF/图片不入 Git。只有 `02_体检报告\` 不存在或为空时，才写“体检数据未接入”。华为趋势不能替代体检/门诊结论，也不要把结果描述成疾病预测或医学诊断。
