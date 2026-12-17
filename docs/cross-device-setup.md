# 跨电脑安装与迁移

这份清单按“公开代码”和“私人健康数据”彻底分离来设计。公开代码可以从 GitHub 重新拉取；私人档案单独迁移，不经过公开仓库。

## 推荐目录

```text
D:\APP\personal-health-toolkit     # 公开代码，git 仓库
D:\HealthData\personal-health      # 私人健康档案，独立目录或私有仓库
D:\HealthData\exports              # 生成的 SQLite、CSV、报告
```

三个目录互不嵌套。`bridge/members.json` 是唯一把代码和私人数据连接起来的地方，而且它本身不进入 Git。

## 新电脑安装

1. 安装 Git、Python 3.10+、Node.js LTS、PowerShell 7。
2. 克隆公开仓库并拉取子模块：

   ```powershell
   git clone --recurse-submodules https://github.com/1k7a/personal-health-toolkit.git D:\APP\personal-health-toolkit
   ```

3. 安装 Python 与 Playwright：

   ```powershell
   cd D:\APP\personal-health-toolkit
   python -m venv .venv
   .\.venv\Scripts\pip install -r requirements.txt
   npm install
   npx playwright install chromium
   ```

4. 复制示例配置：

   ```powershell
   Copy-Item .\bridge\members.example.json .\bridge\members.json
   ```

5. 编辑 `bridge/members.json`，把 `archive_root`、`clinical_entry`、`output`、`database`、`analysis_dir` 改成新电脑上的实际路径。建议：

   ```json
   {
     "archive_root": "..\\..\\HealthData\\personal-health\\01_本人",
     "clinical_entry": "..\\..\\HealthData\\personal-health\\01_本人\\README.md",
     "output": "..\\..\\HealthData\\exports\\huawei-history",
     "database": "..\\..\\HealthData\\exports\\huawei-history\\health.sqlite3",
     "analysis_dir": "..\\..\\HealthData\\exports\\huawei-history\\analysis"
   }
   ```

   也可以把私人数据放在仓库外的任意位置；只要 `members.json` 指向它即可。

## 私人档案迁移

| 内容 | 是否迁移 | 方式 |
| --- | --- | --- |
| 健康档案 Markdown | 必须 | 加密移动硬盘，或克隆你自己的私有仓库 |
| 原始体检 PDF、门诊 JPG/PNG、DICOM | 必须 | 加密移动硬盘；这些文件从未进入 Git |
| `bridge/members.json` | 重新生成 | 路径随电脑变化，按示例重建比复制更安全 |
| `.secrets/` 会话与 token | 不迁移 | 新电脑重新登录；token 不应跨机复制 |
| `exports/` SQLite、CSV | 可选 | 建议重新同步；2 GB 级数据库不适合搬来搬去 |
| 个人报告 PDF/HTML | 可选 | 需要留档时从私有存储单独复制 |

私人档案可以用你自己的私有 Git 仓库管理，但**不要**把它放进公开工具仓库，也不要使用公开仓库的 remote。

## 迁移后验证

```powershell
cd D:\APP\personal-health-toolkit

# 1. 检查成员路径是否都存在
pwsh -NoProfile -File .\bridge\member_paths.ps1 -Member self -Check

# 2. 跑单元测试
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s bridge\tests -v

# 3. 小窗口试同步（不会重建完整历史）
.\bridge\history.ps1 -Action backfill -Since (Get-Date).AddDays(-7).ToString("yyyy-MM-dd")

# 4. 生成一次报告
.\.venv\Scripts\python.exe -X utf8 .\bridge\analyze_history.py
```

检查 `member_paths.ps1` 输出中的 `ready` 应为 `true`；同步退出码 `0` 表示完整，`2` 表示部分完成但已保存断点。

## 隐私检查

- 提交前运行 `git status`，确认没有 `health-data/`、`01_本人/`、`02_爸爸/`、`03_妈妈/`、`exports/`、`.secrets/` 或 `bridge/members.json`。
- 永远不要使用 `git add -f` 绕过 `.gitignore`。
- 私人档案至少保留两份加密备份，其中一份与电脑分开存放。
- 公开仓库只放代码和通用文档；任何真实姓名、生日、户籍、身份证号、手机号、住址、医院、报告编号和化验值都不应出现。

## 常见问题

**新电脑必须重新登录华为吗？**
是。会话文件属于设备本地凭据，不建议复制；重新运行 `.\bridge\login.ps1` 即可。

**旧电脑的导出数据要带走吗？**
通常不需要。华为云端有原始数据时可以重新同步；只有云端已删除、而本地仍保留的历史报告才需要单独备份。

**可以把私人档案放在公开仓库目录里的 `health-data/` 吗？**
可以，但它只是被 `.gitignore` 忽略，仍然物理位于公开仓库目录内。更推荐把私人档案放到仓库外的独立目录，减少误提交风险。
