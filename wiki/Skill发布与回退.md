# Skill 发布与回退

以前：在线学习或 `skill_evolve` 成功后，直接改写正在使用的 `SKILL.md`。错误经验可能从下一轮开始影响回答。

现在：学习只生成候选，旧版继续使用。候选必须通过独立评测、版本核验，再由发布命令切换生效版本；出现问题可以回退。

```text
用户反馈 / skill_create / skill_evolve / 手动导入
    → pending_validation 候选（不参与检索或调用）
    → 独立基准对照评测
    → validate 核验文件、逐题结果与改进门槛
    → validated（仍不生效）或 rejected（保留旧版）
    → publish 原子切换版本记录
    → history 查看版本；rollback 切回历史快照
```

## 1. 使用独立环境

以下 PowerShell 命令在项目目录运行，不需要安装新依赖。

```powershell
Set-Location E:\Ai_Agent\BearCode
$py = '.\.venv\Scripts\python.exe'
& $py -X utf8 -m agents.skill_release --help
& $py -X utf8 -m agents.skill_release list
```

`list` 输出候选 ID、候选文件、冻结的旧版文件、状态与 `active`。`published` 表示曾经发布；是否当前生效以 `active` 为准。

## 2. 生成候选

现有 `/skill-create`、`/skill-evolve`、在线学习，以及模型的 `skill_create` / `skill_evolve` 工具都会生成候选，不再直接改写生效文件。也可以导入手写候选：

```powershell
& $py -X utf8 -m agents.skill_release stage '.\drafts\SKILL.md'
```

文件需要 frontmatter 中的 `name`、`description` 和非空正文。相同名称视为更新，自动冻结当前生效文件作为 baseline。修改候选文件后必须重新 stage，不能沿用旧的验证结果。

发布仅在当前项目生效。对于用户级已有 Skill，可以在当前项目创建经过验证的覆盖版本；不会改写用户级原件。`target=user` 不再支持自动创建或修改。

## 3. 做独立评测

先读 [可信 Skill 评测](可信Skill评测.md)，准备独立任务集。使用 dev 集调试候选，最终版本固定后再使用未暴露的 test 集。不能根据 test 答案反复调规则，再把同一批题当成新测试。

将以下路径替换为 `list` 输出和自己的冻结数据集：

```powershell
$candidateId = '替换为候选ID'
$candidateFile = '.bear\skill-evolution\releases\candidates\替换为候选ID\SKILL.md'
$baselineFile = '.bear\skill-evolution\releases\candidates\替换为候选ID\baseline.SKILL.md'
$datasetFile = '.\datasets\my-skill.v1.json'

# plan 只显示调用预算，不调用模型。
& $py -X utf8 -m agents.skill_benchmark plan --dataset $datasetFile --candidate $candidateFile --baseline $baselineFile --split test --repeats 3

# run 使用 .env 中配置的模型，会产生 API 费用。
& $py -X utf8 -m agents.skill_benchmark run --dataset $datasetFile --candidate $candidateFile --baseline $baselineFile --split test --repeats 3
```

**新增 Skill 没有 baseline 文件，删除 `--baseline $baselineFile` 参数。** 更新已有 Skill 必须对照冻结旧版，同时保留 no_skill 对照。不要用示例数据集代替真实独立任务来宣称收益。

发布门槛沿用可信评测：至少 10 个独立任务组，每题至少 3 次重复；所有对照的组均通过率差值之 95% bootstrap 区间下界大于零；无硬约束退步、调用错误或评分错误；候选正文确实发生变化。结论只适用于这份基准，不代表普遍能力提升。

## 4. 验证并发布

```powershell
$runDir = '.bear\skill-evolution\trusted-eval\runs\替换为本次运行ID'
& $py -X utf8 -m agents.skill_release validate $candidateId --run $runDir
# 仅 validated 才能发布；publish 内仍会重新检查。
& $py -X utf8 -m agents.skill_release publish $candidateId
& $py -X utf8 -m agents.skill_release history '替换为Skill名称'
```

`validate` 会复制完整评测证据到候选目录，并重新核算每题评分和统计结果。报告写着“提升”本身不能放行。检查内容包括：

- 候选、冻结 baseline 的完整文件 SHA-256 与评测版本一致。
- 当前生效版仍然是创建候选时的 baseline，避免覆盖其间的新发布。
- 评测完整、属于当前项目、test 首次暴露，模型配置与标准评测方式符合要求。
- 每题、每次重复、每个对照的输出齐全，无重复；原始输出重新评分与保存成绩一致。
- 验证后的证据副本、候选文件没有改变；发布时再次执行上述门禁。

旧评测产物若缺少新增加的项目和 runner 标识，需要重新评测，不能补写字段来冒充合格证据。失败原因通过 CLI 输出，旧版继续有效。

## 5. 回退

```powershell
& $py -X utf8 -m agents.skill_release rollback '替换为Skill名称'
# 也可以选择 history 中的一个历史 revision ID。
& $py -X utf8 -m agents.skill_release rollback '替换为Skill名称' --to '替换为历史revisionID'
```

默认切回最近一次切换前的版本。新 Skill 首次发布前没有旧版，因此回退会停用它。重复 rollback 会在最近两个状态之间切换；要确定回到某版，请指定 `--to`。

发布与回退都只原子替换 `registry.json` 中的选择，不重新生成规则。首次接管已有 Skill 时保存旧版快照；原有 `.bear/skills` 或用户目录原件保持不变。操作使用进程锁避免两个发布者同时更新记录。即使已发布文件损坏导致加载被拒绝，仍可回退到完整的历史快照。

Skill 发现缓存随发布记录变化刷新，后续检索或调用使用选定版本。**回退不会删除对话中已经注入的旧指令，也不会撤销已经执行的动作**；演示和验证回退行为时使用新会话。

## 存储结构与范围

```text
.bear/skill-evolution/releases/
├── candidates/<candidate-id>/
│   ├── SKILL.md / candidate.json
│   ├── baseline.SKILL.md      # 更新已有 Skill 时才有
│   ├── validation.json
│   └── evidence/<id>/         # 评测产物副本与 SHA-256
├── revisions/<revision-id>/   # 发布及旧版快照
├── registry.json             # 当前选择和 publish/rollback 历史
└── .lock                     # OS 文件锁，进程退出后释放
```

当前保证和限制：

- 门禁支持 **inline 文字指令 Skill**。fork 模式、新增工具授权、更新时工具授权变化均拒绝发布，需要另建工具执行评测。
- 版本化范围是 `SKILL.md` 全文及 frontmatter；脚本、references 等资源未整体快照，仍保留原资源目录定位。不能声称已实现完整 Skill 包回滚。
- 原有未纳管的 Skill 仍按原规则加载；本改造约束候选创建和演化路径，不会把全部已有 Skill 自动重评。
- 这是可信操作者控制的本地工作流与完整性核验，不是签名验证、OS 沙箱或不可伪造的模型调用证明。拥有 Shell 或目录写权限的进程仍可直接改文件；没有向模型注册专用 publish/rollback 工具不等于能阻止任意 Shell 命令。
- 创建、验证、发布、回退本身不调用模型；只有 benchmark run 调用 API。测试使用离线模拟输出，不能把测试通过数当成真实 Skill 的提升比例。

## 回归测试

```powershell
& $py -X utf8 -B -m unittest discover -s tests -q
```

新增 `tests/test_skill_release.py`，覆盖候选隔离、在线学习、旧版保留、证据重新评分、过期版本拒绝、发布失败原子性、缓存更新、损坏后回退以及并发锁。测试在临时目录运行，不发布项目中的真实 Skill。

简历可描述已实现的机制：**设计 Skill 候选—验证—发布—回退流程，结合对照评测、文件摘要绑定、原子版本切换和审计记录，隔离未验证的在线学习规则。** 真实任务收益需要另行运行基准并据实填写。
