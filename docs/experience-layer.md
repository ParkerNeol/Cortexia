# 经验层（工具失败经验）设计文档

> 2026-12-11 第二版：每日 LLM 抽象 + 实际使用闭环验证已实现。
> 隔一段时间回来先读这份，再跑 `python cortexia-ai.py experience stats` 和 `experience rules`。

## 起点

讨论模型和智能体为什么缺少构造式抽象时得出的结论：模型侧补不了，只能把结构放到模型外面。
Cortexia 已经有链图、三层提取、经验固化（result_solidifier）这些外置结构，缺的是工具循环这一段：
失败原样返回给模型看一次，然后就丢了，同一个坑下次还要重新排查。

经验层就是补这一段。目标不是让模型自己发明概念，是让系统把踩过的坑显式记下来，
再定期压成规则；规则不是真理，靠实际调用结果决定升降。

## 第一阶段：记录与检索

数据流：

```
WorkspaceToolContext.execute_one 执行完
  → cortexia_experience.attach(session_id, tool, args, result)
      ├─ 成功：追加 kind=ok 事件，并结算之前注入的规则（成功）
      ├─ 失败：结算之前注入的规则（复发），按签名查历史同类失败，
      │        写入失败事件，命中规则时注入 rule_hints
      └─ 拒绝 / 中止：不记录
```

文件：`.cortexia/experience/failures.jsonl`（已 gitignore），超过 2MB 只保留最近 2000 行。

事件格式：

```json
{"kind":"fail","ts":"...","tool":"session_export","session":"web_xxx",
 "signature":"ab12cd34ef56","error_code":"","error":"...","args_keys":["from","to"],
 "args":{"from":"00:11","to":"00:59"}}
{"kind":"ok","ts":"...","tool":"session_export","session":"web_xxx"}
```json
{"kind":"inject","id":"inj_ab12cd34","rule":"rule_...","signature":"...","tool":"...","session":"...","ts":"..."}
{"kind":"outcome","inject":"inj_ab12cd34","rule":"rule_...","outcome":"ok|fail","session":"...","signature":"...","ts":"..."}
```

### 签名规则

`signature = sha1(工具名 | 归一化错误 | 排序后的参数键)[:12]`

归一化会抹掉：Windows/Unix 路径、长数字（6 位以上）、长十六进制 ID、ISO 时间、标点。
参数只取键不取值，因为值天然会变。目标是同一类坑能聚到一起，不同类不误合并。

例："找不到会话 web_20261211" 和 "找不到会话 web_20261212" 同签名；
`session_export` 与 `session_list` 不同签名；参数键不同也不同签名。

「已解决」判定是启发式：同工具、同会话在失败之后出现过 ok 事件，就算之后成功过，
不是严格证明这条失败被这次成功修好了。

### 边界决定

- 没有 session_id 的上下文不记录。测试、独立脚本、子代理都走这条，避免污染真实经验库。
- 经验层任何异常都吞掉，绝不影响工具调用本身。
- 拒绝（denied）和中止（aborted）不算失败，不记录。
- 子代理内部的失败目前不进库，需要的话后续再开口子。

## 第二阶段：每日抽象与闭环验证

### 每日抽象

守护进程每天 07:30 之后调用一次 `cortexia_experience.review()`：

1. 取上次 `last_review` 之后的新失败；没有新失败直接跳过，不空转
2. 把最多 80 条新失败和现有未退役规则交给 fast 档 LLM
3. LLM 输出 JSON，规则必须四项齐全：trigger / check / action / verify，
   并且 signatures 只能引用输入里真实出现过的。格式不全、引用编造签名、写空话的规则直接丢
4. 相同签名组已存在时更新措辞，不重复造规则
5. 可以淘汰指定规则；30 天没被命中、超过 40 条上限的规则自动退役
6. 成功一次后写入 `last_review`，同一轮 tick 不会重复跑

归纳 prompt 明确允许输出空规则：「没有可靠规律就返回空 rules」，不逼它必须产出。

文件：

```
.cortexia/experience/rules.json         # 规则正文 + 统计 + 证据
.cortexia/experience/review_state.json  # last_review / last_attempt / last_summary
```

### 规则结构与状态

```json
{
  "id": "rule_20261218_ab12cd",
  "status": "candidate | active | retired",
  "signatures": ["ab12cd34ef56"],
  "tools": ["session_export"],
  "trigger": "什么条件下适用",
  "check": "动手前先确认什么",
  "action": "具体怎么做",
  "verify": "怎么判断这次做对了",
  "hits": 0, "successes": 0, "relapses": 0,
  "last_hit": "", "last_verified": "",
  "created": "...", "updated": "...",
  "evidence": [{"ts": "...", "session": "...", "error": "...", "signature": "..."}]
}
```

`candidate` 可以注入，但不算认证；`active` 才有稳定优先级；`retired` 不再注入、不再参与归纳。

### 实际使用中的闭环验证（2026-12-16 判据重设计）

旧判据是“成功一次升级、同签名复发两次降级、三次退役”。它会重复计数：
同一个会话里连续失败算多次复发，单次成功就能把规则推上 active。元胞自动机项目
35 代的教训正好命中这一点：二值阈值会骗人，单次运行是噪声。

现在的判据：

- 命中规则时注入 `rule_hints`，写 `inject` 事件。
- 同一会话里的多次结算压成一条会话级结果，只保留最后一次 `ok/fail`。
- 用 Beta(1,1) 后验均值 `(成功会话 + 1) / (会话数 + 2)`，不用裸成功率。
- 升 active：至少 4 个会话、3 个成功、后验 >= 0.75，且留一会话重算仍是 active。
- 降回候选：后验 <= 0.5；或 3 个失败会话且后验 <= 0.6；或旧 active 不足 3 个会话。
- 退役：后验 <= 0.3 且失败 >= 2 个会话；已退役不自动复活。
- 每个规则保存 `session_outcomes`，最多 40 个会话，报告 `loso_flips`（留一会话翻转数）。
- 阈值来自对称决策边界和最低样本量，不是从某一轮结果倒推。

`held-out` 只在离线回放里做：按会话首次出现时间排序，前 70% 做训练、其余做 held-out，
只报告不参与运行时升降级。签名级 held-out 目前做不到，因为规则注入要求签名完全一致，
所有结算都来自归纳时的同一批签名，这一点在回放输出里如实标注。

离线回放：

```bash
python cortexia-ai.py experience eval          # 旧/新判据对比、held-out 结果
python cortexia-ai.py experience eval --json   # 机器可读
python cortexia-ai.py experience eval --apply  # 把回放结果应用到规则状态（退役不复活）
```

2026-12-16 首次回放结果：6 条规则里 `rule_20261213_06263e` 只有 1 个会话成功，
旧判据是 active，新判据降为 candidate；已用 `--apply` 应用，原规则库备份在
`rules.json.bak-20261216`。`rule_20261213_4ce73c` 有 5 个会话全成功、留一不翻转，
保持 active；其余规则不变。回放同时发现 6 条 outcome 因为 inject 事件轮转
无法关联到会话，这类数据只作参考，不参与判据。

## 阈值与观察

阈值仍保留，用于判断数据是否值得人工介入：

| 条件 | 值 |
|------|-----|
| 距首次失败 | ≥ 7 天 |
| 近 7 天失败次数 | ≥ 10 次 |
| 重复签名类别（同签名 ≥2 次） | ≥ 2 类 |

数据少也是结论：一周失败不到 10 次，签名可能需要调粗，或者本来就没多少坑。
每日归纳照常跑，没有新失败自动跳过。

看状态：

```bash
python cortexia-ai.py experience stats    # 事件规模、阈值、规则数量
python cortexia-ai.py experience list     # 按签名分组的失败
python cortexia-ai.py experience rules    # 规则正文与命中/成功/复发、会话级指标
python cortexia-ai.py experience eval     # 旧/新判据离线回放
python cortexia-ai.py experience review --dry-run --force   # 手动预览一次归纳
```

通知路径：

- 晨报「经验层」一节：近 7 天失败统计、生效/候选规则数、当日归纳的新增/更新/淘汰
- 日程提醒：2026-12-18 20:00 有一个人工检查点（自动归纳已上线，这条用于看第一周产出质量）

## 验收标准

同类失败第二次出现时，模型完成任务的步数明显下降，才算规则真的被用上。
只看规则条数增加没有意义。人工看规则时优先看：trigger 是否具体、verify 是否可判定、
successes / relapses 的比例是否站得住。

明确不做：规则全量注入系统提示；不经验证就上线；让模型自由生成规则文本；为归纳而归纳。

## 代码地图

| 位置 | 作用 |
|------|------|
| `cortexia_experience.py` | 记录、签名、检索、规则库、review、闭环结算、离线回放、CLI |
| `cortexia_workspace_tools.py` `execute_one` | 调用 attach 的唯一挂点 |
| `cortexia_proactive_daemon.py` `_experience_item` | 每天 07:30 后跑 review |
| `cortexia_api.py` `_tool_system_prompt` | 告诉模型 similar_failures / rule_hints 怎么用 |
| `cortexia_brief.py` `collect` | 晨报「经验层」一节 |
| `tests/test_experience.py` | 归一化、签名、附回、规则生命周期、归纳校验、阈值 |
| `.cortexia/experience/` | 运行数据与规则（gitignore） |

## 后续会话怎么接

1. 跑 `experience stats` 和 `experience rules`，看规则质量和 hits/successes/relapses
2. 规则全是空话或 trigger 太泛 → 收紧 `SYSTEM_REVIEW` 或提高证据门槛，不要直接删规则库
3. 规则命中多但 relapses 高 → 缩短退役阈值或加入 verify 强制检查
4. 如果改签名规则或事件格式，跑 `experience migrate` 把历史事件签名重算并同步规则，不要直接 clear 重来
5. 每日归纳失败会在 review_state 里留 last_attempt，一小时内不重试；排查看守护进程日志

## 升级 v2（断层修复，2026-12-26）

上一版机制只停在「记录失败 → 提示规则」，有三个断层：经验回不到代码层、签名太粗把
不同根因并成一个坑、来源靠猜名字。v2 把这几处补齐，并让经验层吸收非报错的低效信号。

### 1. 经验 → 代码闭环
`experience repair` 不再只导出给人看的清单。复发到阈值的规则会生成「修复候选」：
- 按 `_TOOL_IMPL_MAP` 把工具定位到实现文件（read_file/grep_search → cortexia_workspace_tools.py，
  eda_invoke/pcb_* → plugins/eda/tools.py，pcb_route → cortexia_pcb_router.py 等）
- 在同目录 `待处理/stubs/` 生成回归测试桩（`<tool>-<sig>_test.py`），桩里带上触发特征和期望行为
- 清单里给出「先补桩 → 改实现让桩通过 → 跑测试」的落地步骤
系统仍不自动改源码，只把经验的终点从「提醒」延伸到「改这一处 + 有测试兜底」。

### 2. 签名细分（error_code + 路径族）
`failure_signature` 从「工具 + 归一化错误 + 参数键」扩成再加 `error_code` 和 `error_feature`
（路径族，如 pcb_query-<hash>.txt 的 `pcb_query`）。同一工具的不同错误类别、不同临时文件族
不再并成一个签名，同签名才同根因。
新增 `experience migrate`：把历史事件签名用新算法重算，建 旧→新 映射并同步规则里的
signatures，老规则不断链。

### 3. 来源字段 + 更可靠的归类
每条 ok/fail 事件落 `source`（real/probe/test/eval/subagent/external/unknown），由
`classify_source` 按会话类型判定（连字符、下划线都认，external:/subagent 单列）。
归纳、统计、相似附回、回放统一用 `_event_is_real` 过滤，不再逐处猜前缀。
旧事件没有 source 字段时按会话名回推，向后兼容。

### 4. 能力缺口按工具归一、可自动恢复
`record_missing_capability` 从描述里抽具体工具名存进 `gap.tools`；工具集有交集就并到同一条，
换措辞不再重复登记；`_resolve_gaps_for_tool` 对 `tool_missing` 也按 tools 匹配，该工具后来
出现即自动 resolved。以前 tool_missing 用自由文本当标识，永远挂在那里只能人工清。

### 5. 吸收低效信号（非报错负反馈）
`record_low_efficiency(category, detail, session_id, tool)` 把「没报错但低效」的事件也落进
事件流（kind=signal）：工具循环的停摆看门狗（stall）和质量指标看门狗（quality_stall）在
强制中止本轮时调用它。空会话 / 探测会话不记。`summary` 统计 signals 与分类，
`review` 把 low_efficiency 一并交给 LLM 归纳成「换策略/别同参重试」的规则。
只用真实会话；看门狗测试（无 session）不会写进真实库。

### 新增命令
```
python cortexia-ai.py experience migrate        # 重算历史签名并同步规则
python cortexia-ai.py experience signals [--limit N]  # 列出低效信号
```
`experience stats` 增加「低效信号（近 7 天）」一行。

### 迁移记录
2026-12-26 首次迁移：338 条历史失败签名重算、58 条规则同步、188 个旧签名建立映射。
迁移前备份在 `.cortexia/experience/*.bak-migrate-*`。

## 监察机制（经验库体检，2026-12-26）

经验层会自己长东西：一次性噪声签名、空话规则、误报缺口、低效信号扎堆。光靠每日
归纳不会清掉这些，久了库被垃圾撑大、规则也失真。所以加了一层确定性体检。

### audit(root, days=7)
不调 LLM，纯规则判定，产出规模 + 分级问题 + 处理建议：

| 维度 | 判据 | 等级 |
|------|------|------|
| one_shot_noise | 一次性失败签名占比 ≥ 0.5 | warn |
| empty_rule_text | trigger/action 短于 6 字或只有「注意/谨慎」这类空话 | bad |
| ineffective_rule | 命中 ≥ 5 且成功率 < 0.3（教了没用） | bad |
| stale_candidate_rule | 候选规则 30 天无任何验证会话 | warn |
| false_positive_gap | 缺口对应的工具其实成功过（误报） | warn |
| signal_flood | 单会话低效信号 ≥ 5 条扎堆 | warn |
| non_real_residue | 库里有非真实来源事件 | warn |
| log_size | 事件文件 ≥ 1.5MB 接近轮转上限 | bad |

verdict：有 bad → dirty，有 warn → attention，否则 healthy。

### prune(root, gap_days=7)
只清明确安全的垃圾，清理前自动备份：
- 非真实来源事件（eval/probe/test/subagent/external 残留）
- 已 resolved 且过了 gap_days 的缺口
其余（空话规则、无效规则、噪声签名）只报告，不自动删——删规则属于判断，交给人或 repair。

### 挂载点
- CLI：`experience audit [--json] [--prune]`
- `health-check` 末尾输出 `[经验库]` 摘要（`cortexia_health.format_experience_audit`）
- 守护进程每天 07:30 review 之后顺带 audit；verdict 非 healthy 就入队一条
  「经验库需要清理」提醒（key 按天去重），不让垃圾无声累积

### 判据调整
阈值都在 `cortexia_experience.py` 顶部的 `AUDIT_*` 常量。一次性签名占比高也可能是
正常的长尾失败，warn 只提示「不必逐条追」，不是要清。真正危险的是空话规则、无效规则
（bad）和误报缺口，这几类优先处理。

