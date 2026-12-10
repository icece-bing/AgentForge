# BearCode Windows 本地部署

部署日期：2026-09-28。项目实际路径：`E:\Ai_Agent\BearCode`。

## 环境

- 独立环境：项目内 `.venv`，Python 3.12.6。
- 使用独立 Python 3.12 创建，`include-system-site-packages = false`。
- 按原始 `requirements.txt` 安装；本次版本保存在 `requirements.windows.lock.txt`。
- 通过模型 API 使用；本次部署没有下载本地大模型或 CUDA 依赖。

## 配置

编辑项目根目录 `.env`，填写 `APIKEY`、`API`、`MODEL`。
`API` 填服务商提供的完整 Base URL；路径包含 `/anthropic` 时使用 Anthropic-compatible 协议，否则按 OpenAI-compatible 协议。
不要在密钥中附加 `Bearer ` 前缀。模型名使用服务商支持的实际 ID。

启动代码读取的是 `MODEL`；复制 `.env.example` 为 `.env` 后填写服务商支持的模型 ID。
项目 `.gitignore` 已忽略 `.env` 和 `.venv`。

## 启动（PowerShell）

```powershell
Set-Location 'E:\Ai_Agent\BearCode'
.\start-bear.cmd
```

启动脚本固定使用项目 `.venv`，并启用 UTF-8。默认使用原项目的交互确认权限模式。
也可直接运行：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m agents.main
```

无需激活环境即可使用以上两种方式。如果希望当前终端使用该环境：

```powershell
.\.venv\Scripts\Activate.ps1
python -X utf8 -m agents.main
```

如果 PowerShell 阻止执行 Activate.ps1，使用前面的启动脚本或完整解释器路径即可。

常用命令：

```powershell
.\start-bear.cmd --help
.\start-bear.cmd --plan '说明这个项目的 Agent Loop'
.\start-bear.cmd --resume
.\start-bear.cmd --accept-edits
```

`--accept-edits` 按 README 用于允许文件编辑及后台 Skill 写入。首次连通测试可使用：

```powershell
.\start-bear.cmd --dont-ask --max-turns 1 '不要调用工具，只回复：连接成功'
```

`--max-turns` 约束主循环，不代表严格的 API 调用次数或费用上限。

## 已完成验证

- 独立环境检查通过；`pip check` 无依赖冲突。
- 原生 Windows CLI `--help` 导入和入口验证通过。
- 使用临时用户目录、测试凭据和网络拦截，验证 REPL 初始化、`/skills`、`/memory`、`/cost`、`exit`。
- 成功加载项目内四个 Skills，包括中文内容。
- 离线验证没有模型请求，Tokens 为 0。

真实模型验证已通过（2026-09-28）：

- 接口：`https://api.deepseek.com`；模型：`deepseek-flash`。
- 实际 CLI 请求成功，模型回复“连接成功。”。
- 实际调用一次 `read_file` 读取 `requirements.txt`，回传工具结果后，模型正确总结五项依赖。
- 会话 `4125a38c` 已保存并重新加载，确认包含工具结果。
- 本次验证仅在验证进程中关闭后台 Skill 演化；项目 `.env` 保持用户配置。
- 结果记录：`.bear/deployment-check.json`（不包含密钥）。

外部 MCP 服务、文件编辑和在线 Skill 演化效果未在本次部署验证中测试。

## 复现依赖

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.windows.lock.txt
.\.venv\Scripts\python.exe -m pip check
```

实际运行的 Memory 位于用户目录 `.BearCode\projects\...\memory`，Session 位于 `.bear-code\sessions`。退出交互界面请输入 `exit`。
