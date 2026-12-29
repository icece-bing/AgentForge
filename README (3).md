# AgentForge 工作台

前端使用 Vue 3、TypeScript、Vite、Element Plus 对话框和 ECharts。部署文件是 `agentforge/workbench.html`，不依赖 CDN 或 Node 服务。已有 Python API 负责鉴权、模型调用、评测、发布核验和审计。

## 演示与连接

- 双击 `agentforge/workbench.html` 可离线演示。默认只读，展示公开练习的历史结果。演示数据来自 `src/sample.json`，包含 4 个跨文件审查示例和 3 组各 36 个任务的回归记录，均不用于发布。不要将私有项目记录、保留集或密钥写入此文件。
- 从审查工作台点击意见的文件行号，查看对应变更，再展开执行记录查看工具调用。进入 SOP 评测中心，筛选未通过的任务，展开一行对比相同案例、相同轮次下的各版输出。
- 实际操作请在项目根目录执行 `.\.venv\Scripts\python.exe -m agentforge.app serve`，访问 http://127.0.0.1:8765/ ，点击「连接项目」，输入项目成员密钥。刷新页面或断开连接会清除前端内存中的密钥。模型任务需要另外确认。
- 「本地报告」按文件读取独立验证汇总、回归汇总或 Judge 校准 JSON，不发往服务端。版本管理中的正式核验仍走原有项目接口。

## 开发和打包

在 frontend 目录使用 Node.js 24 和 npm 运行下列 PowerShell 命令。

```powershell
npm.cmd ci
npm.cmd test
npm.cmd run build
Copy-Item -LiteralPath .\dist\index.html -Destination ..\agentforge\workbench.html
..\.venv\Scripts\python.exe -B -X utf8 tests\smoke.py
```

最后一步通过 Playwright 启动本机 Edge，检查已部署的单文件、登录、练习、任务取消、候选对比和评测队列。它使用临时目录和本地 HTTP 服务，不启动模型执行进程。可通过环境变量 BROWSER_CHANNEL 改用已安装的 Chrome（chrome）。

开发时可在本目录运行 `npx vite`，API 代理指向本机 8765 端口。连接真实项目后，提交操作将写入真实数据。