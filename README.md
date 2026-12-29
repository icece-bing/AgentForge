# AgentForge：面向研发团队的代码审查 SOP 评测与发布平台

**三组代码审查的通过率都是 75%，为什么还要逐题比较？**

AgentForge 帮助研发团队判断新版代码审查规范（SOP）是否值得发布。工作台让 Agent 结合 Python Diff 和关联文件审查代码，按案例对比新旧规则的误报、漏报与调用成本，并在发布前从原始输出复算评测结果。

[离线演示](#离线演示) · [评测结果](#评测结果) · [系统设计](#系统设计) · [本地运行](#本地运行) · [测试与开发](#测试与开发)

## 离线演示

从 GitHub 选择 **Code → Download ZIP**，解压后双击 [`agentforge/workbench.html`](agentforge/workbench.html)。页面内置公开练习的历史结果，无需安装依赖、配置密钥或调用模型。

### 一处字段改名，两种审查结论

订单发布方把 `amount` 改名为 `amount_cents`。在「审查工作台」依次打开 **订单事件字段兼容性** 和 **订单事件兼容分支**。两题的 Diff 完全相同，区别只在 `consumer.py`。

- 旧消费者仍读取 `event["amount"]`，收到新事件会触发 `KeyError`。
- 兼容消费者优先读取 `amount_cents`，仅在新字段缺失时回退到 `amount`，这次改名可以安全通过。

点击审查意见中的 `publisher.py:2` 定位变更行，展开「执行记录」查看工具调用和输出校验。

![审查工作台展示订单字段变更、消费者源码、缺陷依据和修复建议](docs/images/review.png)

### 从通过率追到一条误报

打开「SOP 评测中心」中的 **字段新增与版本路由**，筛选「候选 SOP」和「未通过」，展开 **区域路由 · A**。

题目只允许 `east` 和 `west`，旧处理器仅在 `north` 分支执行。候选版读完了两个附件，却仍将不可达分支中的异常报告为缺陷。同题三次运行中出现两次误报，整组通过数从原版的 **12/12** 降至 **10/12**。

![评测中心展示三版通过率、误报漏报、调用成本和同题审查意见](docs/images/evaluation.png)

## 评测结果

### 跨文件 Agent 回归

[12 个公开案例](agentforge/review_exercises.py)覆盖权限过滤、字段兼容、金额单位、零值和路由分支。[回归程序](agentforge/agent_regression.py)在同一模型下对比无 SOP、原版和候选版，每题每版重复 3 次，逐轮打乱执行顺序。下表记录 `deepseek-flash` 的一次完整回归，每格为通过次数 / 任务次数。

| 场景 | 无 SOP | 原版 SOP | 候选 SOP |
| --- | ---: | ---: | ---: |
| 跨文件基础回归 | 9/12 | 9/12 | 10/12 |
| 金额单位与零值 | 9/12 | 6/12 | 7/12 |
| 字段新增与版本路由 | 9/12 | 12/12 | 10/12 |
| **合计** | **27/36** | **27/36** | **27/36** |

**三版总通过率都是 75%，错误分布却不同。** 在路由组，无 SOP 漏报 3 次，候选版消除了这 3 次漏报，但引入 2 次误报。只看总分会漏掉这次变化。

[回归记录](frontend/src/sample.json)中的 **108 次任务**均通过了必需附件完整读取校验。任务通过还要求输出可交付、缺陷匹配正确且没有额外误报。失败任务计入分母，公开回归仅用于诊断。

### 文本 SOP 发布验证

两轮文本评测合计发起 **684 次模型请求**，单独统计，不包含上面的附件 Agent 回归。

| 轮次 | 开发集请求 | 保留集请求 | 发布决定 |
| --- | ---: | ---: | --- |
| v1 | 108 | 252 | 对照组出现截断和格式错误，拒绝发布 |
| v2 | 108 | 216 | 缺少稳定改善证据，且出现硬性检查退步，拒绝发布 |

v2 开发集上，三个版本均通过 36/36 次。进入保留集后，无 SOP 和原版各通过 **69/72** 次，候选版通过 **66/72** 次。候选版相对原版的组均通过率差为 **−4.17 个百分点**，95% Bootstrap 区间为 **[−12.50, 0.00]** 个百分点。平台保留原版。

<details>
<summary>如何处理重复采样、保留集曝光和发布凭证</summary>

1. [v2 保留集](agentforge/cases_v2.json)有 24 道题、12 个场景组。对同题同轮的结果做配对比较，先在题内平均，再在场景组内平均，按场景组重采样 2,000 次。三次重复用于观察波动。
2. 发布要求候选相对所有必要对照的 95% 区间下界均大于 0，且没有同题同轮的硬性检查退步。区间包含 0 时，无法确认稳定改善。
3. 本地登记已曝光的保留集，重复运行不能作为首次验证凭证。核验时检查 SOP 快照、数据集和模型配置，并从逐条输出重新评分。发布时再次检查凭证与当前版本是否匹配。
4. 发布者确认后才切换文本审查版本，支持审计与回退。附件审查仍沿用独立的基线规则。

实现见 [分组统计](agents/skill_benchmark.py) 和 [版本核验与发布](agents/skill_release.py)。

</details>

### LLM-as-a-Judge 语义复核

文件、行号和缺陷类别都正确，修复建议仍可能有错。例如，`x or 500` 会把合法的零值改成 500。模型即使说对了原因，建议改为 `x or 1` 仍然违反原有约定。

[语义裁判](agentforge/review_judge.py)结合题目、附件和原始意见，分别判断缺陷理由与修复建议，给出依据。调整评分准则后，在同一组 [16 条校准样本](agentforge/judge_calibration.py)上，两项判断同时符合参考标签的比例从 **10/16（62.5%）提升至 14/16（87.5%）**。

> **结果边界**　数据来自公开构造的练习和历史实验，不能直接推断生产 PR 上的准确率。Judge 只复核已报告的意见，无法单独衡量漏报。校准结果不代表独立测试表现，也不参与发布决策。

## 系统设计

`Python 3.12` · `Asyncio` · `SQLite` · `OpenAI / Anthropic SDK` · `JSON Schema` · `Vue 3` · `TypeScript` · `ECharts`

```mermaid
flowchart TD
    A["提交 Diff、上下文和可选附件"] --> B["固定 SOP 快照并加入任务队列"]
    B --> C["无附件 · 文本审查"]
    B --> D["有附件 · 只读工具与执行预算"]
    C --> E["校验结构化输出与 Diff 行号"]
    D --> E
    E --> F["展示审查意见或提示人工复核"]
    F --> G["编辑者起草候选 SOP"]
    G --> H["跨文件回归"]
    G --> I["文本对照评测"]
    H -.-> J["可选的 Judge 复核"]
    I -.-> J
    I --> K{"保留集证据核验通过？"}
    K -->|否| L["保留原版"]
    K -->|是| M["发布者确认后切换文本 SOP"]
```

| 工程问题 | 实现方式 |
| --- | --- |
| 如何确认 Agent 读到了代码？ | [附件 Agent](agentforge/attachment_agent.py) 仅允许 `read_file` 读取本次提交的文件。按工具调用 ID 关联参数与返回值，逐份比对带行号的完整内容。 |
| 如何避免反复重试？ | [任务执行器](agentforge/jobs.py) 在运行前检查上下文预算。按附件数设置 6 至 9 次模型请求的上限。在同一个 120 秒时限内，最多补读两轮、修复一次 JSON 输出。 |
| 如何处理证据不足？ | 缺少必需附件时标为 `needs_context`，无法将意见映射到 [Diff 新侧可见行](agentforge/review_locations.py) 时标为 `needs_review`，保留草稿供人工复核。 |
| 如何追踪版本变化？ | [本地服务](agentforge/app.py) 通过 SQLite 保存任务和审计记录，区分只读成员、编辑者与发布者。候选与生效规则隔离，评测结果关联具体版本。 |

## 本地运行

使用 Windows PowerShell 和 Python 3.12。仓库已包含打包后的工作台，运行服务无需安装 Node.js。

```powershell
git clone https://github.com/icece-bing/AgentForge.git
Set-Location AgentForge
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.windows.lock.txt
Copy-Item -LiteralPath .env.example -Destination .env
```

按 [.env.example](.env.example) 填写本地 `.env` 中的 `API`、`APIKEY`、`MODEL`。可用 `JUDGE_MODEL` 单独指定裁判模型。随后创建本地发布者并启动服务。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m agentforge.app member demo publisher
.\.venv\Scripts\python.exe -X utf8 -m agentforge.app serve
```

在浏览器打开 `http://127.0.0.1:8765/`，点击「连接项目」，输入第一条命令输出的**成员密钥**。在「新建审查」中选择「载入练习」可查看待提交的 Diff 与附件。每次最多提交 5 个 `.py` 附件，单个文件不超过 24 KiB，合计还需通过上下文预算检查。

> **数据与费用**　服务默认绑定本机。提交真实任务会将对应代码、上下文或审查意见发送到配置的模型端点，可能产生费用。请确认有权提交相关内容。不要提交 `.env`、成员密钥、私有代码或 `.bear/review-platform/` 下的本地记录。

## 测试与开发

在仓库根目录执行。Python 测试使用临时数据和模拟服务，前端单元测试使用 Node.js 24。下面的测试不会发起付费模型请求。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -v
npm.cmd --prefix frontend test
```

当前版本已通过 **214 项 Python 测试和 6 项前端单元测试**。另有浏览器联调测试覆盖成员连接、审查与评测入队、取消任务、候选对比和发布按钮状态。前端构建与联调步骤见 [前端开发说明](frontend/README.md)。

## 来源与许可

AgentForge 基于 BearCode 的 Python Agent Runtime 开发，项目主要扩展了跨文件审查、SOP 对照评测、语义复核、版本发布和可视化工作台。底层运行时参考并复用了 [claude-code-from-scratch](https://github.com/Windy3f3f3f3f/claude-code-from-scratch) 的工具、提示词、Memory、MCP 和子 Agent 等模块。上游作者版权声明与 MIT 许可见 [LICENSE](LICENSE)。
