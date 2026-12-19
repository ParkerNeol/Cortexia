# 云团链图 · 无限记忆改造策划

状态：Phase 1–5 已完成。
本文是这轮改造的唯一计划文档。与代码冲突时，先改本文再改代码。

---

## 0. 目标

Cortexia 的核心功能是无限（理论）记忆。实现载体是云团链图：一个二分图，
链首是关键词，链尾是一次会话或一篇笔记，链首链尾之间的连接、引力、脉线
共同构成可检索的记忆地形。

现状问题（Phase 1 开工前的实测结论）：

| 问题 | 证据 |
|------|------|
| 旧云团引擎从未建起来过 | `.cortexia/clouds/clouds.msgpack` 不存在，`list_clouds()` 恒为 0 |
| 召回只做子串匹配 | `cortexia_api._chain_context` 把整条消息当关键词，`_match_heads` 做子串包含 |
| 知识笔记不在链图里 | 1502 篇 `知识/` 笔记只被旧云团检索，链图只覆盖会话笔记 |
| 打分公式偏差 | `score = 共享链首数 / active 链首数`，分母是本次命中数而非链尾自身链首数 |
| 脉线从未自动产生 | `add_pulse()` 只在备用 REPL 和手动 CLI 里调，主流程没接 |
| 存储是单文件 JSON | `tails.json` 存全文，每次 `_load` 全量读、`add_project` 全量写 |
| 引力/相关度 O(n²) 全量重算 | `_recompute_gravity_for` 每加一条链尾遍历所有链尾 |
| `project/` 为空 | 三层提取从未真正跑过，链图里 3 条链尾是手动测试数据 |

---

## 1. 维度模型

链图分维度组织。维度是链首的属性，不是链图的切分：只有一个链图，链首带
`dimension` 字段，同一个链尾可以同时挂在多个维度的链首上，跨维度联系由共享
链首自然产生，不需要额外机制。

| 维度 key | 名称 | 内容 | 备注 |
|----------|------|------|------|
| `values` | 价值观与心智底层 | 信念、原则、判断标准、思维模式 | 变化极慢，其他维度的锚 |
| `social` | 社会拓扑与人际关系网 | 人物、关系、事件、影响 | 天然是图，链首=人物/关系类型 |
| `profile` | 用户画像 | 偏好、习惯、能力边界、情绪基线 | 已有 `元笔记/个人画像` |
| `knowledge` | 知识 | 原子知识笔记 | 已有，Phase 3 进链图 |
| `timeline` | 时空与动态时间线 | 事件、阶段、项目周期 | 链尾自带 `created_at` |
| `emotion` | 情绪、创伤与心理流变 | 情绪事件、触发点、应对模式 | 默认不参与自动召回，见 §1.1 |
| `decision` | 决策与行动记录 | 决策、结果、复盘 | 对接 result_solidifier |
| `body` | 身体与生活状态 | 睡眠、健康、精力、作息 | 影响其他所有维度的底层变量 |
| `project` | 项目 | 进行中的工程/研究 | 见 §1.2 |

### 1.1 情绪维度的召回策略

情绪与创伤内容一旦进链图，会被 `recall()` 自动召回并注入上下文。用户随口一句
"今天好累"可能把半年前的创伤记录捞出来。因此链首增加 `recall_policy` 字段：

- `auto`（默认）：参与自动召回
- `explicit_only`：只在用户主动进入该话题时检索

`emotion` 维度的链首默认 `explicit_only`。

### 1.2 项目为什么单独成维度

项目不归入 `timeline`，也不归入 `knowledge`，理由：

1. 项目有生命周期（启动/进行/暂停/完成），`timeline` 只描述时间位置，不描述状态
2. 项目是跨维度的容器：一个项目同时涉及知识、决策、人际、身体状态。如果项目
   只是 `timeline` 下的一个链首，它和这些维度的联系只能靠共享链首间接表达，
   而项目本身需要作为"聚合点"被直接检索
3. 已有 `project/` 目录和 `cortexia_project_scaffold.py` 的七种模板，项目是
   一等公民，链图里也应该是一等公民

实现上，`project` 维度的链首就是项目名，链尾是项目下的会话笔记。项目状态
（active/paused/done）作为链首属性，用于检索时加权。

---

## 2. 五步计划

### Phase 1：旧云团拆分与删除（已完成）

目标：清掉从未生效的 `CloudRegistry` + `CloudRetrievalEngine`，功能不丢。

| 动作 | 结果 |
|------|------|
| 抽出 `parse_frontmatter` | 新建 `cortexia_frontmatter.py`，与 `cortexia-ai.parse_frontmatter` 对 1876 篇笔记逐条比对，0 差异 |
| 新建笔记检索 | `cortexia_note_search.NoteSearcher`，扫描 `知识/` `准知识/`，关键词覆盖率 + 标题加权 + 置信度 + 激活次数 + 时效性 |
| 工具层切换 | `tool_search_vault` / `tool_search_experience` / `tool_read_cloud` 改用 `NoteSearcher`；`read_cloud` 改为列知识领域目录 |
| API 切换 | `cortexia_api.cloud_engine` → `note_searcher`；`/clouds` 改为列领域；`/status` 统计改为直接扫目录 |
| 会话 REPL 切换 | `cortexia-session.py` 改用 `NoteSearcher`；观察者去掉云团密度；`/link` 命令停用 |
| 引擎切换 | `cortexia_engine.py` 的 `cloud` 意图改指 `chain stats` / `chain rebuild`；新建笔记不再调 `cloud add-note` |
| MCP 切换 | `cortexia_query` 的云团检索改为笔记检索 |
| 健康检查修复 | 扫描跳过 `node_modules` / `.git` / `opencode-dev`；经验计数改为按 `type: 经验` 统计 |
| 经验目录合并 | `经验/` 下 56 篇笔记并入 `知识/`，3 个同名冲突加 `-经验` 后缀；读写路径全部改为 `知识/` 回退 |
| 删除 | `cortexia_cloud.py`（67 KB）删除 |
| 文档 | `CLAUDE.md`、`README.md` 目录结构同步 |

保留不动：`.cortexia/clouds/prompt-*.yaml` 的提示词云团（`select_prompts` /
`build_prompt_from_clouds` 在用，这是"云团"一词唯一真正在跑的地方）。

验收：六个测试脚本全通过（`test_smoke` 31/31），全部模块可导入，`/chat`
端到端返回 10 条笔记命中，`health-check` 跑通。

### Phase 2：链首加维度字段 + 迁移（已完成）

目标：给链图引入维度，不改检索算法。

| 动作 | 结果 |
|------|------|
| `ChainHead` 增加字段 | `dimension`（默认 `knowledge`）、`recall_policy`（默认按维度）；`from_dict` 对旧数据补默认值 |
| 维度常量 | `DIMENSIONS`（9 个）、`DIMENSION_DEFAULT_POLICY`（emotion → explicit_only）、`normalize_dimension` / `normalize_recall_policy` |
| `add_project` | 新增 `dimension` / `recall_policy` 参数；已存在的链首保持原维度，改维度走 `set_head_dimension()` |
| `recall` | 新增 `dimensions` 过滤和 `include_explicit_only` 门控；结果带 `matched_dimensions` |
| 维度查询 | `dimension_stats()`、`get_heads_by_dimension()`；`stats()` 内嵌维度分布 |
| 迁移脚本 | `cortexia_chain_migrate.py`，正则规则推断维度，预览 / `--apply` / `--json`；emotion 链首自动收紧为 explicit_only |
| 写入路径 | 会话 REPL 的关键词提取 prompt 要求 LLM 标注维度；三层提取的云团节点 prompt 同样要求，`inject_to_chaingraph` 取多数票 |
| CLI | `chain add/recall/stats` 支持 `--dimension`、`--include-explicit-only`；`claude context` 同样支持 |
| MCP | `cortexia_chain_recall` / `cortexia_chain_add` 增加 `dimension` 与 `include_explicit_only` |
| 召回门控 | `cortexia_api._chain_context` 与 `cortexia-session` 只在消息命中情绪信号词时放行 explicit_only |
| Web | `ChainHeadView` 带 `dimension` / `recallPolicy`；链图页按维度着色、虚线圆表示 explicit_only、维度分布面板 |
| 测试 | 新增 `tests/test_chain_dimension.py`（9 组用例） |

验收：七个测试脚本全通过（`test_smoke` 31/31）；旧数据加载无损；迁移脚本在真实数据上跑通；
`chain stats` 输出维度分布。

### Phase 3：知识笔记进链图（已完成）

目标：1500+ 篇知识笔记成为链尾，这是"无限记忆"的主链路。

| 动作 | 结果 |
|------|------|
| 知识链尾定义 | `session_id = "note:<rel_path>"`；`ChainTail` 新增 `source_path` 字段与 `is_note` 属性；笔记正文不落盘，`read_tail_content()` 按需从路径读 |
| 链首来源 | 笔记 frontmatter 的 `tags` + `domain`，按出现频次过滤（默认 >= 2 篇才成为链首）；标签全是低频的笔记用目录名兜底；实测 2466 个 tag / 513 个 domain → 1198 个链首 |
| 批量导入脚本 | `cortexia_note_import.py`：解析 → 频率统计 → 计划（新增/更新/删除/跳过）→ 执行 → 重建缓存；`--apply` / `--json` / `--min-head-freq` / `--rebuild-only` |
| 增量导入 | `.cortexia/note_import_state.json` 记录每篇 mtime；未变更跳过，变更则删旧链尾重建，源文件消失则删链尾 |
| 链尾内容外置 | `tails.json` 只存元数据；实测 1541 篇笔记后 tails.json 约 0.5 MB |
| 写盘优化 | `save()` 改为脏文件增量写 + 原子替换 + 紧凑 JSON；批量导入时 `autosave=False`、每 200 篇写一次 |
| 缓存重建 | 引力/相关度改为倒排索引两两配对（不再是 O(n²) 全量扫描），权重 < `CACHE_MIN_WEIGHT`(2) 的边丢弃；全量重建 0.1s |
| 外部修改检测 | `reload_if_changed()` 比较文件 mtime，长驻进程（API/MCP）能感知批量导入 |
| 会话链尾隔离 | `get_top_tails` / `_recent_tails_context` / `_user_context` / 脉线检测默认排除笔记链尾，避免 1500+ 笔记挤掉会话记忆 |
| CLI | `chain import-notes`（预览/`--apply`/`--rebuild-only`）；`chain tails --notes`；`chain stats` 区分笔记/会话链尾 |
| Web | `getChain()` 返回 `noteTailsCount` / `sessionTailsCount` / `isNote` / `sourcePath`；链图数据截断（400 链首 / 400 链尾 / 4000 边 / 600 引力边），避免 1500+ 节点拖垮页面 |
| 测试 | 新增 `tests/test_note_import.py`（11 组用例） |

真实数据结果：1559 篇笔记全部成为链尾（标签全是低频的 18 篇用目录名兜底），
链图从 10 链首 / 3 链尾扩到 1198 链首 / 1562 链尾 / 7633 边 / 31349 引力边 / 3725 相关度边。
全量导入约 0.6s，缓存重建 0.1s，加载 0.1s。

验收：`chain stats` 链尾数 1562 ≥ 1500 ✅；"transformer 注意力机制"召回命中多头注意力笔记（score 100%）✅；
"git rebase" 命中 5 篇相关笔记 ✅；九个测试脚本全通过（`test_smoke` 31/31）✅。

遗留：`extract_keywords` 的 CJK 二元组分词在长句里会稀释匹配（"transformer 注意力机制怎么实现"
产生 7 个命中链首，分母变大导致分数降到 0.29，低于 API 的 0.35 阈值）。这是 Phase 4 打分公式要解决的问题。

### Phase 4：召回算法替换（已完成）

目标：从子串匹配换成能处理自然语言的召回。

| 动作 | 结果 |
|------|------|
| 查询分词 | `cortexia_note_search.query_tokens`：ASCII 词 + 中英混排复合词（PN结）+ 中文按停用词切段（约 120 个虚词），长实词段保留整段并补二元组；`content_tokens` 只返回实词段本身，不含碎片，用作覆盖率分母 |
| 打分公式 | `score = 0.7 * 覆盖率 + 0.3 * 精确度²`；覆盖率 = 命中链首数 / 查询期望命中数，精确度 = 命中链首数 / 链尾自身链首数；多词查询里部分命中降权 0.6 并封顶 0.65 |
| 覆盖率分母 | 只统计"能匹配到链首"的 token；长词在链图里不存在时拆二元组计入（"光学像差" → 光学 + 像差 = 2） |
| 别名扩展 | `ChainHead.aliases` 参与匹配，`expand_aliases=False` 可关闭；别名匹配受开关控制 |
| 子串匹配收紧 | 链首和 token 都必须 >= 3 字符，避免 "mqtt" 误命中 "Qt" |
| 引力扩散 | 直接命中链尾的强引力邻居按 `种子分数 * 引力权重 / 种子链首数 * 0.3` 折算召回；只从共享 >= 2 个链首的邻居扩散，每个种子最多 10 个邻居；`diffuse=False` 可关闭 |
| 脉线自动产生 | 会话 REPL 和三层提取在添加新链尾后，用全文/摘要召回相关旧链尾，与新链尾 `add_pulse()`；脉线边不受缓存阈值过滤 |
| 情绪策略 | `recall_policy=explicit_only` 门控保持不变，任何召回改动都不绕过 |
| 调用方切换 | `cortexia_api._chain_context`、`cortexia-ai claude context`、会话 REPL 全部改用 `query_tokens` + `content_tokens` |
| 测试 | 新增 `tests/test_recall.py`（16 组用例） |

真实数据结果：八个测试查询全部命中正确笔记，召回耗时 1–3ms。
"transformer 注意力机制" → 多头注意力笔记 100%；"光学像差" → zernike 光学像差笔记 100%；
"PN结 正向偏置" → PN结 笔记；"概率论 条件概率" → 概率论笔记。

验收：九个测试脚本全通过（`test_smoke` 31/31）✅；真实数据召回准确且快速 ✅。
可选 embedding 语义召回未做，留作后续增强：关键词召回已能独立工作。

### Phase 5：Web 可视化按维度分区（已完成）

目标：链图页能看出维度和聚类，而不是圆形星图。

| 动作 | 结果 |
|------|------|
| 学科领域层 | 知识笔记维度全是 knowledge，按维度分区只会得到一个球。新增"学科领域"：笔记按 `知识/<目录>` 归到 计算机/物理/光学/数学/电子/知识管理/其他（`cortexia_note_import.FOLDER_DOMAIN`），链尾写 `domain` 字段，链首按"连接最多的笔记目录"标注 `领域:xx` 别名（`cortexia_chain_migrate --domains`）。领域不是维度，链图仍只有 9 个维度 |
| 分区布局 | `graph-layout.buildPartitionLayout`：每个分区一个矩形，链首内圈、链尾外圈；分区按权重排成网格。链首/链尾按分区轮转取，小分区不会被大分区挤掉名额 |
| 时间轴视图 | `buildTimelineLayout`：横轴 `created_at`，纵轴分区，同一天的点纵向错开 |
| 边分层 | H→T 边 / 引力边 / 跨维度引力边三层独立开关；悬停或选中节点时其余边淡出，只留邻居 |
| 跨维度可视化 | `ChainTailView` 新增 `dimensions` / `primaryDimension` / `crossDimension`；`ChainData.crossGravity` 是两端主维度不同的引力边，用金色点线单独渲染；统计卡显示跨维度链尾数 |
| 节点详情 | 链首显示维度、领域、召回策略；链尾显示维度集合（跨维度加标记）、学科领域、创建时间、源文件、引力邻居、跨维度引力邻居 |
| 笔记时间 | `note_created_at` 增加正文"创建时间:"兜底，避免批量导入后 mtime 全是同一秒、时间轴退化成一根柱子 |
| 迁移规则收紧 | 原规则"关键词里出现某字即判定"误判严重（目标检测→values、矩阵选择→decision）。改为强特征词（出现即判定）+ 弱特征词（只在关键词以它结尾时判定），真实数据从 11 条误判降到 0 |
| 客户端打包修复 | `graph/page.tsx` 从 `@/lib/cortexia` 值导入 `DIMENSIONS`，把 `node:fs` 打进浏览器 bundle 导致 Turbopack 构建失败。共享类型与常量拆到 `src/lib/chain-types.ts`，客户端只从那里导入 |
| 测试 | 新增 `tests/test_graph_partition.py`（10 组用例） |

真实数据结果：1559 篇笔记全部带领域（计算机 514 / 光学 252 / 物理 239 / 数学 239 / 电子 190 / 其他 118 / 知识管理 7）；
1093 个 knowledge 链首标注了领域；400 链首 / 400 链尾的分区布局计算 1.4ms，时间轴 2.8ms。

验收：链尾数 1562 ≥ 1500，页面数据量固定在上限内（400/400/1394 边/600 引力边）✅；
跨维度链尾单独计数并在节点详情里标出 ✅；十个测试脚本全通过（`test_smoke` 31/31）✅。

遗留：当前真实数据里所有链首都是 knowledge 维度，跨维度链尾只有 5 条，跨维度引力边为 0。
分区布局的维度模式要等会话记忆、情绪、决策等维度真正有数据后才有意义；领域模式现在就能用。

### 收尾：摄入 / 提取 / 链图衔接检查（已完成）

| 检查项 | 结论 |
|------|------|
| LLM 后端 | tju-llm（0.9s）、xunfei（1.4s）、local-lumen（17s）三个都能用 |
| `ingest` 文件摄入 | 正常：第三方会话记录 → LLM 提取 4 条结构化笔记 → 写入 `知识/<domain>/` → 自动关联旧笔记 |
| `ingest` 与链图衔接 | 原来没有衔接（新笔记要等下一次 `chain import-notes` 才可召回）。已加 `_inject_notes_to_chain()`，写完即挂进链图 |
| 三层提取 | 正常：3 个项目 → Layer 3/2/1 全部产出 → 链图注入 + 脉线 |
| Layer 2 解析 | 修：tju-llm 爱用 ```yaml 包裹，原来整段解析失败退化成空模板。新增 `parse_llm_yaml()` 先剥围栏 |
| 外部会话记录导入 | 新增 `session-import`：`第三方会话记录/*.md`（`**你**：/ **Cortexia**：` 格式）转成 `_pending/*.log`，再 `session-auto` 提取 |
| 学科领域兜底 | 导入器写出的新目录（AI工程、大语言模型…）不在映射表里，原来全掉进"其他"。新增前缀规则兜底 |
| 测试 | `tests/test_session_extract.py` 新增 4 组用例 |

---

## 3. 风险与约束

- Phase 3 的批量导入会显著改变 `tails.json` 体积，必须先完成链尾内容外置（已通过 `source_path` 实现）
- Phase 4 的关键词召回已能独立工作；embedding 语义召回是可选的后续增强，不阻塞 Phase 5
- 情绪维度的 `explicit_only` 策略是硬约束，任何召回改动都不得绕过
- 每完成一个 Phase 跑一遍 `tests/` 下全部脚本，`test_smoke` 必须 31/31
- 笔记导入后链首数 1180、引力边 31349，任何新功能都要按这个规模做性能验证
