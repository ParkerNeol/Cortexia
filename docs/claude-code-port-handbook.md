# Claude Code 源码移植手册（第一批）

来源：`第三方参考项目/ClaudeCode泄露源码/`（约 54 万行，TypeScript）。
目标：只挑与 Cortexia 同构、改动小、可回归验证的部分，不做架构级重写。

这份手册是临时的落地工作单，做完一批就更新状态；不适合长期留在 docs 里，
稳定后把结论并进 CLAUDE.md 或 changelog。

## 第一批范围

四项，全部落在现有文件内，不新增独立模块（除本手册）。

| 序号 | 项目 | 来源 | Cortexia 落点 | 状态 |
|------|------|------|---------------|------|
| 1 | 记忆年龄与新鲜度提示 | `src/memdir/memoryAge.ts` | `cortexia_chain.py`、`cortexia_semantic_recall.py`、`cortexia_api.py` | 完成 |
| 2 | 已投喂记忆的软去重 | `src/memdir/findRelevantMemories.ts` | `cortexia_api._recent_tails_context`、`cortexia_semantic_recall.select_tails` | 完成 |
| 3 | 工具循环清理旧工具结果 | `src/services/compact/microCompact.ts` | `cortexia-ai.py run_tool_loop` | 完成 |
| 4 | 插件工具 schema 按需加载 | `src/tools/ToolSearchTool/` | `cortexia_api.py` 工具装配 + `cortexia-ai.py run_tool_loop` | 完成 |

## 设计说明

### 1 记忆年龄

Claude Code 的做法：把 mtime 换成人话（today / yesterday / 47 days ago），
超过一天再附一句“这是时间点观测，不是实时状态，引用前先核对”。

Cortexia 移植：
- `cortexia_chain.memory_age_label(created_at)` 返回“今天/昨天/N 天前”，
  未来时间或解析失败返回空串，调用方不加括号。
- 注入点只在展示层，不碰存储和打分：
  - `cortexia_semantic_recall.format_context`
  - `cortexia_api._chain_context`
  - `cortexia_api._recent_tails_context`
- 事实层不加年龄：稳定事实不会过期，标“120 天前”反而降低可信度，
  这一条只用于会话链尾。
- 不做硬性拦截，不因“旧”降低召回分数。召回评测基线必须不变。

### 2 已投喂记忆的软去重

Claude Code 的 `alreadySurfaced` 是硬过滤，因为它把记忆作为 system-reminder
留在会话里，重复注入没有意义。

Cortexia 不同：记忆块只拼进当前轮的用户提示，不进入 `_format_history`，
所以跨轮硬排除会丢上下文。移植时改成两层：
- 同轮硬去重：`_recent_tails_context` 接受 `exclude_ids`，跳过本轮已由
  语义召回/预取注入过的链尾。
- 跨轮软提示：会话状态记 `surfaced`（tail_id → 轮次），选择器 prompt 里
  附上“最近几轮已提过这些标题，仍相关可以选，但优先选没提过的”。
  选择权留给 LLM，不改变候选集合。

### 3 工具循环清理旧工具结果

Claude Code 的 microCompact：只清可压缩工具（Read/Bash/Grep/Glob/Web/Edit/Write）
的旧 tool_result，保留最近 5 条，对话结构不动。

Cortexia 移植：
- 新增 `_clear_old_tool_results(messages)`，在每步开始、`_compact_tool_messages`
  之前调用。
- 只清 `role=tool`、长度超过 1500 字符、且不在最近 6 条里的结果；
  保留头 600 字符 + 一句“旧工具结果已清理”。
- 错误结果、中止结果不清。不改变总预算 12 万字符的整体摘要逻辑。

### 4 插件工具 schema 按需加载

Claude Code 的 ToolSearch：MCP 和 shouldDefer 工具初始只给名字，模型调
tool_search 拿到完整 schema 后才能用。

Cortexia 现状：57 个插件工具，完整 schema 约 2 万字符，每轮工具循环全量发；
系统提示里已经列过一遍工具名和描述。

移植方案：
- 初始 `loop_tools` 只放核心工具 + `tool_search`，不放插件 schema。
- `_execute_tool` 处理 `tool_search`：按 `select:名字` / 关键词 / `+必须词`
  匹配延迟工具，把命中的 schema 追加进 `loop_tools`（同一个 list 对象，
  下一轮 `call_llm_with_tools` 自然带上），返回工具名和 schema。
- 模型直接调用未加载的插件工具时，执行层兜底自动加载再执行，避免死路。
- 系统提示里已有的“已安装插件提供的工具”清单保持不变，模型靠它决定搜什么。

## 改动文件

- `docs/claude-code-port-handbook.md` 本手册
- `cortexia_chain.py` 年龄函数
- `cortexia_semantic_recall.py` 注入年龄、选择器软提示
- `cortexia_api.py` 注入年龄、同轮去重、延迟工具
- `cortexia-ai.py` 旧工具结果清理

## 第一批结果

- 召回评测改前改后一致：all hit@1=0.25 hit@3=0.33 covered=1.00。
- 插件工具 57 个，常驻 13 个（约 5.8K 字符），延迟 44 个；
  每轮工具 schema 从约 20.1K 字符降到约 5.8K + tool_search，省约 14.3K。
- 旧工具结果清理：11 条工具消息、阈值 6 条时，清掉 4 条陈旧长结果，
  错误结果和最近 6 条保持原样。
- 年龄标签：今天 / 昨天 / N 天前；解析失败和未来时间返回空，不显示括号。
- 回归测试全过：test_semantic_recall、test_chain、test_recall、
  test_plugins、test_memory_policy、test_multimodal。
- 兼容处理：`_recent_tails_context` 在排除集为空时不传参数，保持旧测试桩
  的 `limit` 签名可用。

## 验证

1. `python cortexia_recall_eval.py --top-k 8`
   基线：all hit@1=0.25 hit@3=0.33 covered=1.00；改完必须不变。
2. `python -m py_compile cortexia_chain.py cortexia_semantic_recall.py cortexia_api.py cortexia_session_extract.py cortexia-ai.py`
3. 工具循环单元验证：用假工具和假 LLM 不可行，改为直接构造 messages 调
   `_clear_old_tool_results`，断言最近 6 条原样、旧长结果被清理、错误结果保留。
4. 延迟工具验证：构造 registry，调 `tool_search` 的匹配函数，断言
   `select:`、关键词、`+必须词` 三种查询都能命中，且 schema 被追加进 active list。
5. 手动起一次会话页，看记忆块是否带年龄、工具数是否从 60+ 降到核心工具数。

## 回滚

四处都是局部改动，`git diff` 可逐文件回退。不涉及数据格式变更，
不写链图、不迁移配置。

## 不做

- 不引入 prompt cache 相关（后端不支持）
- 不改变召回打分、分簇、维度
- 不新增 pytest（`tests/` 是只读内核）
- 不做 autoDream / SessionMemory（第二批）

---

# 第二批

## 范围

| 序号 | 项目 | 来源 | Cortexia 落点 | 状态 |
|------|------|------|---------------|------|
| 5 | 会话内记忆 SessionMemory | `src/services/SessionMemory/` | 新模块 `cortexia_session_memory.py` + `cortexia_api.py` | 完成 |
| 6 | 夜间记忆整合 Dream | `src/services/autoDream/` | 新模块 `cortexia_dream.py` + 守护进程 | 完成 |
| 7 | 技能改进建议 | `src/utils/hooks/skillImprovement.ts` | 新模块 `cortexia_skill_improve.py` + 工具执行层 | 完成 |

## 5 会话内记忆

Claude Code 的做法：后台 fork 子代理每增长 5000 token + 3 次工具调用更新一份
结构化会话笔记，在自然停顿处触发。

Cortexia 落点：
- `.cortexia/session_memory/<session>.md`，四节固定结构：目标与进展 /
  用户明确要求与纠正 / 已确认的事实与结论 / 未决问题与下一步。
- 门控：至少 4 轮才第一次写，之后每新增 3 轮更新；后台串行，忙则跳过。
- 注入：只在历史超过 12 条消息时拼进记忆块，短会话不重复历史。
- 不写链图、不进事实层，与结束后的三层提取分工。

## 6 夜间记忆整合

Claude Code 的门控：距上次 >= 24 小时、新增会话 >= 5、抢锁；LLM 分四阶段
（定位、收集、整合、修剪索引），直接改记忆文件。

Cortexia 落点更保守：
- 门控：`dream.min_hours`（默认 24）+ `dream.min_sessions`（默认 3）+ 锁。
- 只自动应用 duplicates：删掉的条目移入 `memory/history/`，注明被谁合并；
- contradictions 只写 `待处理/dream-YYYY-MM-DD.md`，不自动删；
- pinned、task、随笔、history 不碰；单次自动删除上限 20 条。
- 产物：`.cortexia/dream/journal.jsonl` + 报告；守护进程每轮调用，门控通过才调 LLM。

## 7 技能改进建议

Claude Code 每 5 条用户消息分析一次技能执行中的纠正，直接重写 SKILL.md。

Cortexia 落点：不自动改，只产出待审报告。
- 技能工具执行成功后记一次使用（会话级）；
- 之后每新增 3 条用户消息，模型看技能正文 + 最近对话，产出
  `{"section","change","reason"}` 数组；
- 写到 `待处理/skill-improve-<技能>-YYYYMMDD-HHMM.md`，相同建议按 hash 去重；
- 人审后再改 `skills/<name>/SKILL.md`，改完跑 `skill check`。

## 新增配置与命令

`.cortexia/proactive.json` 增加：

```json
"dream": {"enabled": true, "min_hours": 24, "min_sessions": 3}
```

新 LLM 操作（设置页「模型操作」可见）：
`session.memory`、`skill.improve`、`dream.consolidate`。

```bash
python cortexia_session_memory.py --show <session_id>
python cortexia_session_memory.py --clear <session_id>
python cortexia_dream.py --dry-run --force
python cortexia_dream.py --report
python cortexia_skill_improve.py --list
```

## 验证与风险

- 三个模块都用假 LLM 跑过：门控、落盘、注入、去重、报告、history 归档。
- 现有回归测试（含 smoke）全过。
- 召回评测：同一会话内早先测得 hit@1=0.25 / hit@3=0.33，收尾时稳定为
  0.25 / 0.25。差的是“Cortexia 的链图召回”这一条 context 用例，它的
  direct 分数 0.145 贴着 0.2 阈值。第二批没有改召回代码路径；把
  `cortexia_hubs.classify_query` 停掉后 direct 仍是 0.25，说明不是分簇引起。
  记录在这里，后续单独查这次漂移，不要把它算到第二批头上。
- 真实对话验证：7 轮会话中途生成 `.cortexia/session_memory/batch2_test.md`，
  四节内容正确，包含“导出暂缓”这条纠正；测试笔记已删除。
- Dream 真实数据：`--report-only` 扫 160 条事实，给出 16 条重复合并建议和
  2 处真实状态冲突（眼镜、发型），报告在 `待处理/dream-2026-12-15.md`。
  未自动应用，等人工确认；守护进程下一次门控通过时才按同一逻辑处理。
- 风险控制：dream 只删重复、矛盾只报告；技能建议不自动改；三条链路都在
  后台线程或守护进程里跑，失败只记日志，不影响回复。
- 会话内记忆只在长会话注入；短会话不改变现有上下文。
- 守护进程需要重启才会执行 dream 步骤。

---

# 第三批

## 范围

| 序号 | 项目 | 来源 | Cortexia 落点 | 状态 |
|------|------|------|---------------|------|
| 8 | 子代理进度回传 | `tools/AgentTool/runAgent` 的 onMessage 进度 | `cortexia_subagent.py` + `cortexia_api.py` + 会话页标签 | 完成 |
| 9 | 离开回来摘要 | `services/awaySummary.ts` | 新模块 + `POST /away/summary` + BFF + 会话页卡片 | 完成 |
| 10 | 使用洞察 facets | `commands/insights.ts` | 新模块 `cortexia_insights.py` | 完成 |

## 8 子代理进度

Claude Code 把子代理的消息实时映射成任务状态，用户能看到它卡在哪。

Cortexia 落点：不改事件协议，复用现有 `tool_start` / `tool_result`。
- `run_subagent` 接受 `on_event` 并透传给工具循环；
- 主循环把内层工具名加上 `subagent:` 前缀再发给前端，step 事件留给主循环，
  避免步数计数串位；
- 会话页 `toolLabel` 识别前缀，显示成“子代理 · 找文件”。
真实测试：子代理连续调用 glob/list/read/grep，前端收到 7 条
`subagent:*` 事件，最终结论正确。

## 9 离开回来摘要

Claude Code 用 fast 模型 + 会话记忆写 1-3 句“刚才在做什么、下一步”。

Cortexia 落点：
- `cortexia_away_summary.build`：会话中途笔记 + 最近 30 条消息，1-2 句、80 字内；
- 按消息数缓存 `.cortexia/away_summary/<session>.json`，同一段对话只调一次；
- `POST /away/summary`，优先服务端历史，客户端历史更长时用客户端的；
- Desktop 会话页在离开超过 10 分钟后重新聚焦时请求，顶部显示可关闭的续接卡片；
- BFF 路由 `/api/chat/away`，helper `awaySummaryWithCortexia`。
真实测试：3 轮会话后生成摘要，14.9s；第二次命中缓存 0.0s。
GUI 卡片编译通过，但未在 Electron 里实际点击验证。

## 10 使用洞察

Claude Code 的 /insights：从会话抽 facets（目标、结果、摩擦），再汇总成报告。

Cortexia 落点：
- `cortexia_insights.py` 扫描 `project/_sessions/*.log`，按 `### user` /
  `### assistant` 解析；空日志、少于两轮用户发言的跳过；
- facets 固定五项：目标类型 / 结果 / 摩擦点 / 沟通风格 / 一句话备忘；
- 缓存 `.cortexia/insights/facets/<session>.json`，日志 mtime 变了才重抽；
- `--report` 汇总分布 + 会话备忘，用 LLM 写 2-3 段分析，落
  `待处理/insights-YYYY-MM.md`；
- 不自动跑，按需调用；不进链图、不进事实层。

## 新增配置与命令

新 LLM 操作：`away.summary`、`insights.facets`、`insights.narrative`。

```bash
python cortexia_away_summary.py --show <session_id>
python cortexia_insights.py --limit 30
python cortexia_insights.py --rebuild --limit 10
python cortexia_insights.py --report --month 2026-12
```

## 验证与风险

- 子代理事件映射、away 缓存、insights 解析与报告都用假 LLM 跑过。
- 真实链路：away 摘要生成并命中缓存；子代理 7 条内层工具事件；insights
  3 个真实会话生成报告，期间一个后端 400，自动切到备用后端成功。
- Desktop 生产构建通过，`/api/chat/away` 已出现在构建产物里。
- GUI 未做交互点击验证，只验证了编译和接口。
- 风险控制：away 有缓存和 10 分钟门槛，不会频繁调 LLM；insights 只在手动
  运行时扫描，不写用户数据，只写 `.cortexia/insights/` 和 `待处理/`。
