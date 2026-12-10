# AgentForge：面向研发团队的代码审查 SOP 评测与发布平台

提交 Python 代码变更，按生效 SOP 审查，再用独立案例验证规则更新；发布者可核验证据、发布和回退。工作台沿用下方 Coding Agent Runtime，提供本地团队角色、任务队列与版本记录。

**[工作台快速启动、演示和评测说明](AGENTFORGE.md)**

## 工作台功能

- 提交 Python Diff 与关联附件，按提交时固定的 SOP 审查；附件模式只允许读取指定文件。
- 编辑者提交候选 SOP，比较无 SOP、当前版与候选版在相同样本上的表现。
- 开发集用于失败分析；冻结候选后进行正式验证，检查误报、漏报、无效输出与统计不确定性。
- 发布者核验版本与评测证据，明确发布或拒绝更新；支持版本回退与操作审计。
- 使用 Python 标准库 HTTP 服务、SQLite 和后台工作进程管理任务，提供 viewer / editor / publisher 角色。

这是本地单项目工作台，默认绑定 `127.0.0.1`。评测样本是公开手工构造题；文本基准不等于生产 PR 效果，也不能代替附件工具能力评测。

## 快速启动（Windows PowerShell）

```powershell
git clone https://github.com/icece-bing/AgentForge.git
cd AgentForge
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.windows.lock.txt
Copy-Item .env.example .env
# 编辑 .env，填写 API、APIKEY 和 MODEL 后再启动。
.\.venv\Scripts\python.exe -X utf8 -m agentforge.app member demo publisher
.\.venv\Scripts\python.exe -X utf8 -m agentforge.app serve
```

打开 `http://127.0.0.1:8765`，使用创建成员时显示的密钥进入工作台。提交审查或评测会调用你配置的模型 API 并产生费用。不要上传 `.env` 或本地运行数据。

离线自动化测试使用临时目录与模拟服务，不消耗真实模型额度：

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -v
```

仓库包含 `agentforge/` 平台源码、`agents/` Runtime、`tests/`、审查样本及初始 SOP。论文、第三方下载数据、个人笔记和本地实验输出不随代码发布。以下章节介绍底层 Runtime。

## 来源与许可

本项目的基础 Agent Runtime 参考并复用了 [claude-code-from-scratch](https://github.com/Windy3f3f3f3f/claude-code-from-scratch) 的实现，包括工具、提示词、Memory、MCP 和子 Agent 等模块。上游代码采用 MIT 许可，原作者版权与完整许可文本见仓库根目录 [LICENSE](LICENSE)。BearCode 在此基础上进行了修改和扩展。

Bear Agent 是一个基于 Python 实现的通用 **Agent Runtime**。它不是简单的命令行聊天工具，而是一个可运行、可阅读、可扩展的本地 runtime：统一编排模型推理、工具调用、权限控制、长期记忆、Skills、自进化、MCP 外部工具、子 Agent 和会话恢复。

项目重点是 **Harness**。模型只负责推理和提出工具调用意图，真正的环境操作由 Runtime 统一做权限判断、工具执行、结果回写、上下文压缩和经验沉淀。它适合学习通用 Agent 的底层机制，也适合作为个人 Agent、项目分析助手或领域 Agent 的二次开发基础。

## 核心亮点

- **通用 Agent Runtime**：统一编排模型、工具、权限、上下文、Memory、Skills 和外部扩展。
- **完整 Agent Loop**：模型请求、tool call 解析、权限检查、工具执行、tool result 回写、继续推理、会话保存形成闭环。
- **OpenAI / Anthropic 双协议**：支持 OpenAI-compatible 和 Anthropic-compatible 接口。
- **工具系统与权限控制**：支持读写文件、精确编辑、搜索、Shell、Skill 调用、子 Agent 和 MCP 工具；Plan Mode 下阻断写操作和 Shell。
- **Skills 体系**：通过项目级和用户级 `SKILL.md` 保存可复用方法，支持检索、调用、inline / fork 执行和版本化演化。
- **长期 Memory**：按项目路径 hash 隔离记忆，保存用户偏好、项目背景、历史决策和参考资料。
- **Skills 自进化与发布**：从用户反馈中抽取候选规则，经过独立评测和版本核验后发布，支持历史版本回退；未验证候选不参与检索或执行。
- **MCP 外部工具扩展**：基于上游实现的 stdio JSON-RPC MCP Client，把外部 MCP Server 工具包装为 `mcp__server__tool`。
- **子 Agent**：支持 `explore`、`plan`、`general` 以及自定义子 Agent。
- **会话恢复和上下文压缩**：自动保存 session，支持 `--resume`、`/compact`，并对大工具结果做截断或持久化。
- **运行控制与开销统计**：Ctrl+C 取消、任务/请求/工具超时、Shell 进程树清理；主任务和辅助调用共享预算，统计 Token、配置单价下的费用及未知用量。见 [运行控制与开销统计](wiki/运行控制与开销统计.md)。

## 项目架构

![Bear Agent 总体架构](wiki/assets/architecture/01-overall-architecture.svg)

核心运行链路：

```text
用户输入
  -> agents/main.py
  -> Agent.chat()
  -> 构建 Prompt / 检索 Skills / 预取 Memory / 初始化 MCP
  -> 调用 OpenAI-compatible 或 Anthropic-compatible 模型
  -> 模型返回文本或 tool call
  -> Runtime 做权限检查
  -> 执行工具 / Skill / MCP / 子 Agent
  -> tool result 回写模型
  -> 保存 Session
  -> 后台执行 Skill usage tracking 和 online skill evolution
```

## 目录结构

```text
BearCode/
├── agents/
│   ├── main.py                    # CLI 入口、REPL、参数解析
│   ├── agent.py                   # Agent Runtime、模型调用、工具调度、上下文压缩
│   ├── tools.py                   # 内置工具和权限系统
│   ├── prompt.py                  # System prompt 动态构建
│   ├── skills.py                  # Skills 加载、检索、执行、创建和演化封装
│   ├── online_skill_evolution.py  # 在线 Skill 抽取和 add/merge/discard 决策
│   ├── skill_evolution.py         # Skill 落盘、版本快照、审计统计
│   ├── skill_benchmark.py         # 独立任务集、同题对照、统计门槛
│   ├── skill_release.py           # 候选隔离、验证、发布和回退
│   ├── run_control.py             # 请求账本、预算、可取消子进程和输入
│   ├── memory.py                  # 长期记忆系统
│   ├── mcp_client.py              # MCP stdio JSON-RPC 客户端
│   ├── subagent.py                # 子 Agent 配置
│   ├── session.py                 # 会话保存与恢复
│   └── ui.py                      # 终端 UI 输出
├── .bear/
│   ├── skills/                    # 项目级 Skills
│   └── skill-evolution/           # Skills 自进化审计产物
├── wiki/                          # 项目文档中心
├── Dockerfile
├── requirements.txt
└── README.md
```

## 快速启动

### 1. 准备环境

推荐环境：

- Python 3.11+
- macOS / Linux
- Git
- ripgrep，可选但推荐
- 一个 OpenAI-compatible 或 Anthropic-compatible 模型接口

安装依赖：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 配置 `.env`

项目会自动读取当前目录或父目录中的 `.env`。

Anthropic-compatible 示例：

```env
APIKEY=sk-your-api-key
API=https://your-host/anthropic
MODEL=claude-sonnet-4-6
```

OpenAI-compatible 示例：

```env
OPENAI_API_KEY=sk-your-api-key
OPENAI_BASE_URL=https://your-host/v1
MODEL=gpt-4o
```

也可以使用通用变量：

```env
APIKEY=sk-your-api-key
API=https://your-host/v1
MODEL=deepseek-chat
```

协议判断规则：

- `API` 或 `--api-base` 路径包含 `/anthropic` 时，按 Anthropic-compatible 调用。
- 否则有 OpenAI base URL 时，按 OpenAI-compatible 调用。
- `--model` 会覆盖 `.env` 中的 `MODEL`。

### 3. 启动 REPL

```bash
python3 -m agents.main
```

启动后直接输入任务，例如：

```text
阅读这个项目，告诉我 agent loop 是怎么跑起来的
```

### 4. 执行一次性任务

```bash
python3 -m agents.main "总结这个项目的目录结构和核心模块"
```

### 5. 使用 Plan Mode

Plan Mode 适合重构、复杂修复和多文件修改。它会先只读分析和写计划，用户审批后再执行。

```bash
python3 -m agents.main --plan "分析 Skills 检索逻辑应该如何优化"
```

REPL 中也可以输入：

```text
/plan
```

### 6. 恢复最近会话

```bash
python3 -m agents.main --resume
```

## Skills 自进化

Bear Agent 的核心特色是 **Skills 自进化**。它从用户明确反馈中抽取可复用规则，保存为项目级候选。旧版继续使用，候选经过独立评测、`validate` 核验和 `publish` 发布后才生效。完整流程与命令见 [Skill 发布与回退](wiki/Skill发布与回退.md)。

### 1. 开启自动自进化

默认 `BEAR_AUTO_SKILL_EVOLUTION` 是开启的。为了明确配置，建议在 `.env` 中写：

```env
BEAR_AUTO_SKILL_EVOLUTION=1
BEAR_AUTO_SKILL_TARGET=project
```

含义：

- `BEAR_AUTO_SKILL_EVOLUTION=1`：启用在线 Skill 自进化。
- `BEAR_AUTO_SKILL_TARGET=project`：候选写入当前项目发布目录，不立即生效。当前不支持 `user` 自动写入；原有用户级 Skill 仍可读取，经过验证的更新只覆盖当前项目。

候选路径：

```text
<project>/.bear/skill-evolution/releases/candidates/<candidate_id>/SKILL.md
```

### 2. 用允许写入的权限模式启动

后台保存 Skill 候选需要当前权限模式允许写文件。推荐使用：

```bash
BEAR_AUTO_SKILL_EVOLUTION=1 \
BEAR_AUTO_SKILL_TARGET=project \
python3 -m agents.main --accept-edits
```

也可以使用更激进的模式：

```bash
python3 -m agents.main --yolo
```

不建议长期默认使用 `--yolo`，因为它会跳过确认。日常推荐 `--accept-edits`。

### 3. 给出可复用反馈

自进化不是把每一句话都写成 Skill。它只适合沉淀稳定、明确、未来同类任务仍适用的规则。

不太适合沉淀：

```text
帮我写一篇 500 字政府报告。
```

适合沉淀：

```text
以后写政府报告、工作汇报、调研材料时，默认先给可直接使用的初稿，不要连续追问；结构按“标题、背景、主要情况、问题分析、工作举措、下一步计划”组织，语言要正式克制。
```

适合演化已有 Skill：

```text
以后这类政府报告还要加入关键数据指标，不能只写概念性表述。
```

### 4. 自进化链路如何工作

```text
第 N 轮用户任务
  -> Agent 输出结果
  -> 保存 pending extraction window
第 N+1 轮用户反馈
  -> 合并进上一轮 window
  -> online_ingest()
  -> Extractor 抽取候选 Skill
  -> Maintainer 判断 add / merge / discard
  -> create_skill_file() 或 evolve_skill_file()
  -> 保存候选 SKILL.md 和冻结 baseline（不生效）
  -> 记录 provenance 和 usage stats
  -> 独立 benchmark → validate → publish（单独执行）
  -> 原子切换生效版本；可 history / rollback
```

核心文件：

```text
agents/agent.py
agents/online_skill_evolution.py
agents/skills.py
agents/skill_evolution.py
agents/skill_benchmark.py
agents/skill_release.py
```

审计产物：

```text
.bear/skill-evolution/usage.jsonl
.bear/skill-evolution/online_provenance.jsonl
.bear/skill-evolution/online_skill_provenance.json
.bear/skill-evolution/skill_usage_stats.json
.bear/skill-evolution/releases/
```

## 更多文档

- [运行控制与开销统计](wiki/运行控制与开销统计.md)
- [Skill发布与回退](wiki/Skill发布与回退.md)
- [可信Skill评测](wiki/可信Skill评测.md)
- [从0到1学习了解项目](wiki/从0到1学习了解项目.md)
- [架构设计](wiki/架构设计.md)
- [核心源码阅读指南](wiki/核心源码阅读指南.md)
- [技术亮点](wiki/技术亮点.md)
- [Skills自进化逻辑与实现思路](wiki/Skills自进化逻辑与实现思路.md)
