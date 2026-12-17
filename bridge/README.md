# 华为健康数据桥

这个目录只负责两件事：

1. 首次或令牌失效时，打开华为官方授权页。
2. 日常从华为健康云只读导出数据。

## 首次或重新授权

在项目根目录执行：

```powershell
npm install
npx playwright install chromium
.\bridge\login.ps1
```

会打开一个 Chrome 窗口。你只需要：

1. 在华为官方页面登录。
2. 完成短信/身份验证。
3. 等待脚本自动处理授权和令牌保存。

密码不会写入脚本、日志或文件。登录成功后窗口会自动关闭。

## 日常导出

默认导出最近 30 天：

```powershell
.\bridge\export.ps1
```

导出最近 90 天：

```powershell
.\bridge\export.ps1 -Days 90
```

同时生成离线健康大屏：

```powershell
.\bridge\export.ps1 -Days 30 -Dashboard
```

指定输出目录：

```powershell
.\bridge\export.ps1 -Days 30 -Output ".\exports\my-run"
```

## 是否需要连手机

不需要把手机连接到电脑，也不需要 ADB。

前提是手机上的华为运动健康已经把数据同步到华为云。电脑端只读取云端已有数据。

## 什么时候需要重新登录

- refresh token 过期或被撤销时。
- 华为账号在手机上退出登录或安全策略要求重新验证时。
- 脚本提示会话无效时。

这时重新运行 `.\bridge\login.ps1`，不需要删除旧导出。

## 数据位置

- 会话：`.secrets\huawei-health\session.json`，已被 `.gitignore` 排除。
- 导出：`exports\huawei-时间戳\`
- 覆盖报告：每次导出目录中的 `manifest.json`
- 原始数据包：每次导出目录中的 `huawei-health-data.zip`

不要提交 `.secrets\` 或 `exports\`。refresh token 等同于长期访问凭据。

## 成员路由

`bridge\members.json` 是本人和家人的唯一路径注册表，记录各自的 `clinical_entry`、session、输出目录、数据库和分析目录。默认只同步和读取本人；家人按需同步，使用独立 session/output，不共用会话文件。目录调整后只改这个注册表，不需要改 skill。

仓库只提供脱敏的 `bridge\members.example.json`。首次使用时复制为 `bridge\members.json`，再按自己的目录修改；真实注册表已被 `.gitignore` 排除。

查看成员路径和接入状态：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\bridge\member_paths.ps1 -Member self -Check
pwsh -NoProfile -ExecutionPolicy Bypass -File .\bridge\member_paths.ps1 -Member dad -Check
```

未接入的成员会显示 `ready: false` 和缺失项，不会读取或猜测目录。

## 全历史与本地健康库

首次使用先做一次全历史回填，之后按滚动窗口增量同步。本机数据覆盖、表结构、每周增量命令和边界说明可以记录在工作区的 `HEALTH_DATA.md`（该文件默认不提交）：

```text
HEALTH_DATA.md
```

日常推荐命令：

```powershell
$since = (Get-Date).AddDays(-60).ToString("yyyy-MM-dd")
.\bridge\history.ps1 -Action backfill -Since $since
```

只查看状态：

```powershell
.\bridge\history.ps1 -Action status
```

历史任务支持断点续跑；中断后再次执行相同命令即可。已完成的分页不会重复请求。

桥接代码使用项目内 `vendor\huawei-health-cloud-export` submodule 的只读接口实现。它指向
`Ithrael/huawei-health-cloud-export` 的公开提交；当前项目不会向上游仓库推送修改。
