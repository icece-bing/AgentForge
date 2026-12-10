# 可信 Skill 评测

本改造回答一个具体问题：同一批任务、同一个模型配置下，注入新版 Skill 后的回答是否比不使用 Skill 或注入旧版 Skill 更好。

它评测的是 **Skill 指令对文本任务的影响**。目前不会执行工具、检索 Skill、调用 MCP 或修改代码，因此不能把分数写成整个 Coding Agent 的任务成功率。

## 已修复的原有问题

1. replay 输入曾包含待评分的历史答案；现在只保留目标请求之前的上下文。
2. “用户提问 → 助手回答 → 用户纠正”的窗口曾把纠正和前一个回答错配；现在定位最后一个已回答的用户轮次。
3. 冻结池追加样本时曾重算划分、覆盖样本内容；现在已有记录不再改变，新诊断池使用 `replay_pool.v2.jsonl`，旧池保留但不再混入。
4. 历史回复曾被用作当前版本成绩，与新生成回复比较；历史分数不再用于晋升 champion，也不再自动生成候选变体。
5. LLM judge 的字符串 `"false"` 曾被 Python 转成 True；现在只有 JSON 布尔值 `true` 才通过。生成接口失败也不再返回一个可被“非空规则”判为通过的错误字符串。

`/skill-eval` 现在明确显示为历史诊断。参与过 Skill 生成的来源对话只进入开发诊断，不能充当独立测试。旧 champion 文件保留为历史产物，不再根据这条诊断链路更新。

## 直接运行演示

在 `E:\Ai_Agent\BearCode` 的 PowerShell 中，全部使用项目 `.venv`：

```powershell
# 1. 校验并冻结示例题目，不调用模型
.\.venv\Scripts\python.exe -X utf8 -B -m agents.skill_benchmark freeze examples/skill-eval/cases.json --out examples/skill-eval/dataset.v1.json

# 2. 预览开发集运行量，不读取 API Key、不调用模型
.\.venv\Scripts\python.exe -X utf8 -B -m agents.skill_benchmark plan --dataset examples/skill-eval/dataset.v1.json --baseline examples/skill-eval/baseline.SKILL.md --candidate examples/skill-eval/candidate.SKILL.md --split dev

# 3. 真正运行开发集：读取现有 .env，使用配置的模型，会产生 API 费用
.\.venv\Scripts\python.exe -X utf8 -B -m agents.skill_benchmark run --dataset examples/skill-eval/dataset.v1.json --baseline examples/skill-eval/baseline.SKILL.md --candidate examples/skill-eval/candidate.SKILL.md --split dev
```

示例开发集是 2 题 × 3 个版本 × 3 次重复，共 18 次模型请求；每次最多输出 1024 Token。示例只有少量任务组，演示报告将判为 `inconclusive`，不能据此宣称 Skill 有稳定提升。

不提供 `--baseline` 时，只比较“不使用 Skill”和“候选 Skill”。可以用 `--model`、`--max-tokens`、`--repeats` 调整运行配置；默认最多 300 次请求，超过则在调用前拒绝，可以用 `--max-calls` 明确调整。单次 SDK 请求超时 60 秒，自动重试关闭。开始正式运行前建议先执行 `plan`。

候选和旧版均读取指定文件的正文，不依赖当前已激活的 Skill，不把旧的系统提示词、长期记忆或用户会话混入题目。

## 如何准备自己的题目

参考 `examples/skill-eval/cases.json`。每题包括：

- `id`：唯一题目 ID。
- `group`：独立任务组。同一原始问题、同一会话或近似改写应归入同一组，不能用重复样本虚增样本数。
- `split`：人工事先指定 `dev` 或 `test`，同一个组不能跨集合。
- `origin`：`independent` 或 `skill_source`；Skill 来源对话不允许进入测试集。
- `messages`：只包含模型可见的历史上下文，最后一条必须是尚未回答的用户问题。
- `checks`：独立于候选 Skill 制定的任务验收标准，不会发送给生成模型。

目前支持 `text_equals`、`json_equals` 和 `json_schema`。每题必须有至少一个基于参考答案的内容检查，不能只检查“非空”“看起来是 JSON”就声称任务做对了。JSON 精确比较会区分布尔值与整数，不接受 Markdown 代码围栏；远程 Schema 引用禁止访问。

验收标准应该来自任务要求，而不是从新版 Skill 中临时抽取。对于开放式回答，需要另行设计可靠验收，当前实现不会用随意的 LLM 打分冒充客观正确率。

冻结后会保存规范化数据和 SHA-256。再次冻结到同一路径时，只允许完全相同的数据；加载时校验哈希。增加或修改题目应创建新版本。哈希证明内容未漂移，不证明题目独立、没有被模型预训练见过或没有被人用于调参，这些仍需人工审查。

## 正式比较方法

1. 先确定任务、分组、评分标准及 dev/test，冻结数据。
2. 在 dev 上开发 Skill，保存旧版、新版文件。
3. 停止修改候选后使用 `--split test` 进行确认性评测。
4. 如果看过 test 的失败样本并据此修改 Skill，该测试集已成为开发信息；下一次确认需要新的、独立准备的题目。

每题每次重复都会分别生成三组回答。模型、温度 0、输出长度限制、原始上下文一致，只改变 Skill 正文；版本执行顺序按固定种子打乱，减少固定调用顺序带来的影响。所有版本都重新回答，不拿历史答案当 baseline。

每题全部检查通过才算任务成功。程序先在同题重复间取平均，再在任务组内取平均，最后比较任务组的成功率差值。使用任务组 bootstrap（2000 次重采样）给出 95% 区间，不把同题重复当成独立样本。

确认性正向结论要求：test 集、至少 10 个独立任务组、每题至少 3 次重复、没有调用/评分错误、未重复暴露该测试集、差值区间下界大于 0，且没有逐检查项的硬性要求退步。10 组是最低工程门槛，不是通用统计充分性保证；正式结论通常需要更多、覆盖真实场景的独立任务。

结论分别比较 candidate 与 no_skill、baseline：

- `improved_on_this_benchmark`：达到上述门槛，仅支持在当前基准上的提升。
- `regressed`：差值区间完全小于 0。
- `inconclusive`：证据不足、无明确差异、存在调用错误或硬性退步等。

每次 test 运行会在输出目录登记暴露记录，包括中断运行。同一数据集再次运行会标记为探索性，不再给出确认性提升结论。该记录按本地输出目录管理，不能防止人为删记录、换输出目录或重新包装数据来绕过；不要用这些方法制造“新测试”。

## 输出产物与复现

默认位置：`.bear/skill-evolution/trusted-eval/runs/<时间与唯一ID>/`。

- `manifest.json`：模型、协议、API 主机、参数、调用顺序种子、运行状态；不记录 API Key、URL 凭据或查询参数。
- `dataset.json`、`variants.json`：本次题目、评分标准及各版本 Skill 正文快照与哈希。
- `outputs.jsonl`：逐题、逐次、逐版本的原始回答、检查结果、延迟与 Token 用量。中断时保留已完成记录。
- `report.json`、`report.md`：通过率、配对胜负、硬性退步和差值区间。

API 失败、空回复、输出截断均单独记为错误并阻止正向确认；缺少 Token 数据时显示未知，不伪造为 0。不按过期单价估算账单。

同样的快照和配置可以再次运行以检查结果稳定性，但远程模型未必能保证逐字一致。测试集复用的结果仍保留，但性质是探索性。不会自动覆盖、删除或提升线上 Skill。

## 验证与项目表达

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -v
```

新增 29 项离线测试，总计 86 项回归测试。测试使用模拟响应验证泄漏防护、对照公平性、错误处理、冻结数据、分组统计、门槛、SDK 参数与历史诊断兼容。测试桩的分数不代表真实 Skill 增益。

可以据实描述：“修复 Skill replay 的答案泄漏、轮次错配与冻结集漂移，构建无 Skill/旧版/新版同题对照评测，支持独立验收、版本哈希、重复试验、任务组置信区间及失败样本审计。”真实提升百分比必须在正式任务集上跑出结果后再写。
