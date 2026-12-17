---
name: huawei-personal-health
description: 登录华为云后增量同步本机华为运动健康数据，并整合本机体检 PDF、门诊截图与 Markdown 健康档案，生成个人趋势、随访和年度报告；适用于长期个人健康管理，医疗资料缺失时明确标记。
---

# 华为个人健康报告

当用户说“已经登录华为云”“更新我的健康报告”“继续分析”，或要求整理体检 PDF、门诊截图、就医记录、更新个人健康档案时，使用这个 skill。以项目根目录作为工作区；首次全量历史完成后，日常任务只需要增量同步并重建分析结果。

## 两条数据线

- **华为穿戴数据**：`exports\huawei-history\`，用于运动、睡眠、心率、压力、血氧、体重等长期趋势。不要把它当成诊断依据。
- **医疗检查数据**：目标成员的 `archive_root\02_体检报告\`、`archive_root\03_就医记录\` 及其 Markdown 汇总。原始 PDF/图片只保存在本机；分析结论写入 `archive_root\07_健康问题与指标跟踪\`、`08_趋势分析\`、`09_年度健康报告\`。

两份数据必须分源标注：华为数据只能说明趋势和缺口，体检/门诊报告才是医疗事实来源。两者冲突时，以原始报告为准。

## 按问题选择数据范围

默认只读本人。家人档案不是默认上下文，只有问题涉及家族史、某位家人或共享风险指标时，才按需读取。

- 家族史属于本人档案：先读 `bridge/members.json` 中 `self.family_history_entry`，不要默认拉父母的设备数据。
- 明确问某位家人：只读该成员的 `clinical_entry` 和必要的同指标摘要，不读其他成员。
- 共享风险指标（血压、血糖、血脂、体重、尿蛋白、肾功能等）：先读本人；本人结果异常或边界时，默认检查已接入家人的同指标摘要（只读该指标最近记录），并标注来源；本人正常时不主动跨成员读取。
- 全家汇总、多人对比：用户明确要求后才跨成员读取。
- 所有路径从项目根目录的 `bridge/members.json` 解析，不要写死具体成员的目录名。
- 家人数据必须标分析截止日期；超过 30 天未同步标为历史参考。回答家人问题时不自动同步或登录。

读取层级和预算：

```text
L0 路由：members.json + 家庭索引（仅家人问题）
L1 摘要：clinical_entry + personal_baseline.json（最多 2 个文件）
L2 指标：一个问题页或一个指标序列（家人最多 60 行）
L3 原件：PDF/JPG/SQLite，仅核对关键值或用户明确要求
```

详细触发矩阵见 [data_routing.md](references/data_routing.md)。

## 固定流程

1. 执行 [scripts/update_and_report.ps1](scripts/update_and_report.ps1)，默认回看最近 60 天、默认成员为本人。脚本从已有 checkpoint 继续，不重复下载完整历史。家人同步只在用户明确要求时，按 `bridge/members.json` 的独立 session/output 执行；未接入的成员不要声称已更新。
2. 如果本人会话文件不存在或同步明确返回认证失效，脚本最多自动运行一次 `bridge\login.ps1`，等待用户在华为官方页面完成登录，然后只重试一次。不要因为限流、分页暂停或普通本地错误重新登录，也不要无限重试。家人会话失效时不要自动打开登录窗口，先确认该成员在场并能接收短信。
3. 同步退出码为 `0` 表示 inventory 完整；`2` 表示 partial、限流、分页暂停或部分类型未完成。只要本地数据库存在，`2` 仍可生成报告，但必须告诉用户报告可能基于不完整同步。退出码为 `1` 且没有成功重试时，不要声称生成了新报告。
4. 读取医疗档案时先读 `bridge/members.json` 的 `clinical_entry`，再按该成员自己的索引进入。示例顺序：`README.md` → `00_个人基本档案\个人基本档案.md` → `00_个人基本档案\症状与生活方式问答.md` → `07_健康问题与指标跟踪\` → `08_趋势分析\` → `09_年度健康报告\`；实际以注册表路径为准。只有核对关键数值或版式时才打开原始 PDF/图片。
5. 成功分析后返回报告绝对路径、同步状态、分析截止日期、覆盖缺口和异常摘要。华为报告主文件是 `exports\huawei-history\analysis\PERSONAL_HEALTH_BASELINE.md`；整合后的个人档案以 `members.self.clinical_entry` 指向的当前入口和年度报告为准。

脚本不读取或打印 `.secrets`、UID、access token、refresh token、原始响应、完整 SQLite 或 `raw\`。电脑端读取的是已同步到华为云的数据，不需要连接手机或 ADB。登录窗口完成后自动关闭属于正常流程；refresh token 失效时仍需用户重新登录，不能承诺永久免登录。

## 就诊看板与手机携带

当用户要求“更新看板”“给医生看”“手机上看”或整理后的数据需要交付时，按下面的顺序处理。看板是派生视图，不是事实源；事实仍以 `exports\health-dashboard\` 的 CSV 底账和原始报告为准。

1. 先确保证据与映射通过验证：运行 `exports\health-dashboard\build_evidence_index.py`、`build_migration_map.py`、`validate_health_data.py`，要求 `overall=pass`；有 `unresolved`、哈希不一致或关键事实失败时不能交付。
2. 重建看板、医生版 PDF 和各页签 PNG。源文件在 `exports\health-dashboard\`，手机离线包在 `exports\health-mobile\`；具体命令见 [workflow.md](references/workflow.md#就诊看板与手机携带)。
3. 手机端优先发 `health-visit-report.pdf`；微信快速看图发 PNG；交互版 `health-visit-report-standalone.html` 用手机浏览器打开。不要把个人健康资料放到公开网页或公开网盘。
4. 每次生成后检查：5 个页签、无 page/console error、PDF 有页脚、最新日期和标本类型正确、P1/P2/P3 未变。没有重新生成 PDF 时，不要声称手机端已更新。

## 给 personal agent 的数据口径

日常问题默认只读本人，先读取：

- `exports\huawei-history\analysis\personal_baseline.json`
- `exports\huawei-history\analysis\latest_28d.csv`

只有需要较长趋势、异常复核或周期比较时，才加入 `latest_90d.csv`、`weekly_summary.csv`、`monthly_summary.csv`、`anomalies.csv` 或按指标查询数据库。不要例行把约 2 GB 的 SQLite 或原始响应发送给模型。

家人数据只在触发条件下读取，且只读目标成员：家庭成员索引 + 该成员摘要 + 必要的同指标行。回答必须标注 `【爸爸｜华为数据截至 YYYY-MM-DD】` 这类来源；家族史标 `【家族史｜本人档案自述】`。不要把家人指标合并进本人基线。

医疗资料状态必须按实际目录判断：

- 目标成员的 `archive_root\02_体检报告\` 存在且有 PDF 时，写“医疗资料已接入：体检 X 份、门诊图片 Y 张”，并引用该成员的 `clinical_entry`。
- 只有目录不存在或为空时，才写“体检数据未接入”。
- 华为穿戴数据只用于趋势、缺口和行为偏离筛查，不能替代体检/门诊结论，也不是疾病诊断、用药建议或医疗预测。
- 家人目录不存在、为空或 `connected=false` 时，写“档案未接入”，不要用本人数据代替。

## 医疗资料规则

- 证据优先级：原始报告 > 提取后的 Markdown > 本人回忆 > 华为趋势。冲突时回看原件；无法确认写“识别不清”，不要猜。
- 已复查正常的项目标“已闭环”，不再要求复查；低概率项标“低概率、仅观察”，不要主动安排一串检查。
- 扫描 PDF 先渲染 300 DPI：原生图片理解看表格和版式，OCR 核数字、单位和参考区间；关键值必须回看原件。
- 报告结论用“最典型可能 + 置信度 + 建议 + 待确认”，不写成确诊。
- 详细规则、命名、OCR 取舍和断链检查见 [references/medical_records.md](references/medical_records.md)。

## 隐私与提交

- `.secrets\`、`exports\`、体检/门诊原始 PDF、JPG、PNG、SQLite 和 `raw\` 一律不入 Git。
- 提交 Markdown 前检查姓名、出生日期、户籍、身份证号、手机号和住址；公开仓库不要提交个人健康档案。
- 修改 Markdown 后运行断链检查；失败就先修链接，不要提交。
- 家人数据按最小必要读取；没有明确要求时，不生成全家对比、家庭风险排名或跨成员聚合报告。

## 输出要求

更新报告时同时说明两个层面：华为同步状态（完整/部分/失败、缺口）和医疗资料状态（已接入/未接入、覆盖年份）。返回整合报告路径、同步状态、分析截止日期和异常摘要。

详细文件清单、退出码和增量分析策略见 [references/workflow.md](references/workflow.md)。
