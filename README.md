# Huawei Personal Health Toolkit

一个本地优先的华为运动健康（中国区）数据工具包：把云端数据导出到本机 SQLite，生成个人趋势、基线和异常摘要，并提供一个可复用的 Codex/agent skill，把穿戴数据与私有 Markdown 健康档案整合起来。

> 这个仓库只包含代码、测试和通用文档。**不包含任何真实健康档案、身份信息、会话令牌、数据库或原始报告。**

## 能力

- 使用华为官方 OAuth 页面完成一次登录，令牌只保存在本机 `.secrets/`。
- 从已经同步到华为云的数据读取步数、心率、睡眠、压力、血氧、运动和体重等记录。
- 通过断点和版本分页做全历史回填，后续按滚动窗口增量同步。
- 生成个人基线、近期窗口、周期汇总和相对基线的异常清单。
- 可选地读取本地 Markdown 健康档案，按证据优先级整合趋势、问题清单和年度报告。
- 电脑端直接读取华为云，不要求连接手机或使用 ADB。

## 环境

- Python 3.10+
- Node.js LTS
- Playwright（首次登录使用）
- PowerShell 7（推荐；Windows PowerShell 5.1 对无 BOM UTF-8 中文解析较差）

## 快速开始

```powershell
git clone --recurse-submodules https://github.com/1k7a/personal-health-toolkit.git
cd personal-health-toolkit
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
npm install
npx playwright install chromium
Copy-Item .\bridge\members.example.json .\bridge\members.json
```

编辑 `bridge/members.json`，把示例路径改成你自己的本地目录。这个文件已被 `.gitignore` 排除，不要提交。

首次授权：

```powershell
.\bridge\login.ps1
```

首次回填或继续增量同步：

```powershell
$since = (Get-Date).AddDays(-60).ToString("yyyy-MM-dd")
.\bridge\history.ps1 -Action backfill -Since $since
```

生成报告：

```powershell
.\.venv\Scripts\python.exe -X utf8 .\bridge\analyze_history.py
```

长期复用可以直接调用 skill：

```powershell
pwsh -NoProfile -File .\.codex\skills\huawei-personal-health\scripts\update_and_report.ps1
```

## 目录

- `bridge/`：登录、同步、SQLite 建库和报告分析。
- `.codex/skills/huawei-personal-health/`：可重复调用的个人健康 skill 与通用规则。
- `vendor/huawei-health-cloud-export/`：上游接口实现的固定提交，作为 Git submodule 引入。

## 隐私边界

- `.secrets/`、`exports/`、`raw/`、`research/`、`medical_exams/` 和健康档案目录默认不入 Git。
- 真实体检 PDF、门诊图片、DICOM、SQLite 和数据库文件默认不入 Git。
- `bridge/members.json` 是本地成员注册表，默认被忽略；仓库只提供 `bridge/members.example.json`。
- 提交前检查姓名、出生日期、户籍、身份证号、手机号、住址、医院和报告编号。
- 健康数据只保存在本机或你控制的私有存储中；不要上传到公开网页、公开网盘或公开仓库。

这是华为运动健康的私有云接口适配，不是官方开放 API；接口可能随 App 升级变化。报告用于个人基线、趋势和数据质量检查，不替代医学诊断。

## 上游来源

见 [UPSTREAMS.md](UPSTREAMS.md)。
