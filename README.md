# Cortexia — 个人第二大脑

> 一个本地运行的个人认知伙伴：笔记进链图，语义召回，桌面里看三维图谱，聊天时自动想起相关经验和事实。

- **形态**：Electron 桌面应用（Next.js 16 + Canvas 三维图谱）
- **后端**：Python（`cortexia-ai.py` CLI + `cortexia_api.py` REST）
- **数据**：全部在本机，不依赖云端

---

## 核心技术

### 链图（Chain Graph）

二分图记忆结构：**链首（关键词）↔ 链尾（项目笔记 / 知识笔记）**。

- 链首：会话结束由 LLM 提取的 5 个代表性术语；知识笔记取高频 tags/domain
- 链尾：一次会话产生的项目笔记，或一篇知识笔记
- 引力：两链尾共享链首越多，引力越大
- 相关度：两链首共享链尾越多，相关度越高
- 脉线：新链尾与召回过的旧链尾自动加固

### 三层提取（Three-Layer Extraction）

会话结束后自动处理：

1. **Layer 3** — 清洁会话记录：`project/<项目>/sessions/<id>.yaml`
2. **Layer 2** — 尾链摘要：`project/<项目>/tails/<id>.yaml`
3. **Layer 1** — 云团节点：`project/<项目>/cloud/<id>_cloud.yaml`

同时将链首注入 ChainGraph。

### 语义召回

记忆的主路径。把链尾目录（标题 + 摘要）喂给 fast 档 LLM 选相关编号，每轮都跑。

- 先用 embedding 取 top-K（默认 24）候选，再交给 LLM 挑 3 条
- 短追问（≤8 字）复用上一轮选中的记忆
- 失败返回空，退回关键词快路径，不拖垮聊天

### 记忆闸门

每句话一次 LLM 判断两个布尔值，替代关键词表：

- `explicit_topic`：用户是否主动进入情绪/心理话题
- `memory_probe`：用户是否在指出助手忘记/遗漏或要求回忆原话

### 脑-手闭环

5 种问题类型（事实/操作/诊断/决策/创造）→ 知识激活 → 执行追踪 → 结果固化。

### 工具循环（Agent Loop）

模型自主调用工具的多轮循环，带四层保护：

- **输出落盘**：超大工具输出写进 `workspace/.spill/`，上下文只留头尾
- **重复调用守卫**：连续重复调用时注入提醒
- **交付闸门**：修改类任务必须当轮交付，写入后回读验证
- **上下文压缩**：超长时保留首条任务 + 最近 6 条，中间交给 LLM 摘要

### 工具权限边界

五档模式：`off` / `readonly` / `ask` / `auto` / `trust`。

- **禁写**：`.git`、`.env`、`.cortexia/config.json`、`node_modules`、构建产物
- **只读内核**：`cortexia_workspace.py`、`cortexia_workspace_tools.py`、`cortexia_permissions.py`、`cortexia_spill.py`、`tests/`
- **其余全部可写**：可改自身源码

### 主动式智能

- **日程**：聊天后置 LLM 抽取，提醒 slot
- **天气**：Open-Meteo 预报，雨雪/大风/降温/高温预警
- **信息源订阅**：RSS/网页扫描，指纹去重，LLM 筛选摘要
- **条件触发器**：模型写 `check(ctx)` 脚本，受限子进程执行，命中走 outbox
- **统一出站队列**：去重账本、静默时段、日配额、合并、稍后/静音

### 技能与插件

- **技能**：`skills/<name>/SKILL.md`，按需加载的操作手册
- **插件**：`plugins/<name>/plugin.json + tools.py`，注册新工具函数
- 现有插件：`localclaw`（设备控制）、`project`、`map-trip`、`trip-research`、`schedule`、`watch`、`weather`、`trigger`、`memory-search`、`devtools`、`component-hub`、`hardware`（MQTT 设备）、`eda`（嘉立创EDA）、`external-agent`（外部智能体调度）、`session-export`（会话导出）

### 硬件设计能力（功能完善中）

需求 → 方案文档 → component-hub 查库存 → eda 插件驱动嘉立创EDA画原理图/PCB → DRC → 导出 BOM/Gerber/坐标文件。

- 原理图排版：`cortexia_sch_layout.py`（`sch_layout` 功能分区画框、器件排开、自动升图幅；`sch_audit` 重叠审计；`sch_read` 读器件与网络标签）
- 找料：`eda_search`（搜系统库器件，返回立创编号/封装/uuid）+ component-hub `ch_search` 查库存
- PCB 布局：`pcb_ca_place`（按连线代价 + 分区软偏好自动重排，支持固定器件）、`pcb_place`、`pcb_review`（布局前/中/后三阶段检查，输出几何度量与规则失败项）
- PCB 布线：`cortexia_pcb_router.py`（`pcb_route` 4 层 + 内层平面 + 45 度；`pcb_clear_routing` 只清走线和过孔）
- PCB 审计与导出：`pcb_audit` 基本规则（丝印、过孔压焊盘、电感禁布区、器件重叠、焊盘短路、连通）；`pcb_export` 导出 Gerber/BOM/坐标/网表
- 前置校验：接入 `jlc-pcb-layout` 的计算器与网表 ERC（`skills/hardware-design/jlc/`，只做数值计算与原理图校验，不引入其 PCB 审计规则）

完整流程见技能 `skills/hardware-design/`。硬件任务给更大的工具额度，长流程靠「一次做完」闸门避免中途停下。

> component-hub（元器件库管理）是独立项目：https://github.com/ParkerNeol/component-hub
> 部署后监听本机 5000 端口，`ch_*` 工具会自动连接。不部署时跳过库存查询即可，不影响原理图/PCB 流程。

#### 前置配置：嘉立创EDA

原理图和 PCB 操作依赖嘉立创EDA专业版：

1. 下载并安装 **嘉立创EDA专业版**（默认路径 `D:/software/嘉立创EDA/lceda-pro/lceda-pro.exe`，可在 `.cortexia/eda.json` 的 `exe` 覆盖）
2. 启动 EDA 后打开「高级 → 扩展管理器」，导入 `eda-extension/` 构建出的 `.eext` 扩展包（扩展提供 `external.cortexia.*` 接口，用于批量放置器件、添加网络标签、连线和更新属性）
3. 扩展只在**可见会话**加载（headless 调不到），画原理图/PCB 时需保持 EDA 窗口打开

> `eda-extension/` 是独立仓库，不随主仓库分发。未加载扩展时 `eda_*` 基础工具仍可用，`sch_*` 批量写入工具会返回导入提示。

---

## 快速开始

### 源码运行

前置条件：Python 3.10+、Node 18+、pnpm。

```bash
# 1. Python 依赖
pip install pymupdf python-docx pypdf openpyxl xlrd python-pptx beautifulsoup4 pillow winsdk paho-mqtt

# 2. 前端依赖
cd desktop
corepack pnpm install

# 3. 启动桌面壳（首次会自动 next build，1-3 分钟；之后秒开）
corepack pnpm desktop
```

### 配置 LLM

编辑 `.cortexia/config.json`，配置供应商、模型和 API Key。支持 OpenAI 兼容端点和 Anthropic 协议，一个供应商（一个 key）可以有多个 `apis` 数组。

设置页 `/settings/llm/model` 可可视化配置供应商、模型列表、调度参数。

### 导入外部会话记录

可以把和其他 AI 的对话记录导入 Cortexia，它会自动做记忆提取（三层提取 + 链图注入）。

支持格式：

- `### 用户` / `### 助手` 分段
- `User:` / `Assistant:` 分段
- `你：` / `DeepSeek：` 分段
- `**你**：` / `**Cortexia**：` 分段

用法：

```bash
python cortexia-ai.py session-import 第三方会话记录/ --extract
```

也可以把文件放到 `第三方会话记录/` 目录，在桌面端「历史」页点「导入并提取」。

### 自动发现本机 agent 会话

`session-discover` 会扫描本机各 agent 的会话记录，自动收进待处理队列并后台做三层提取：

- Claude Code：`~/.claude/projects/<项目>/<会话>.jsonl`
- CodeBuddy / WorkBuddy：`~/.codebuddy/projects/`、`~/.workbuddy/projects/`
- Codex：`~/.codex/sessions/**/*.jsonl`

去重靠 `.cortexia/session_discovery.json` 里记录的文件大小/修改时间，只处理安静下来的会话（默认 10 分钟内有写入的跳过），同一文件变化后按修订版重新导入。同时从会话文件里解析真实的 token / cache 字段（含 `cache_read_tokens`、`cache_creation_tokens`）写入 `.cortexia/llm_usage.jsonl`。

主动守护进程会每 30 分钟自动跑一次；也可以手动执行：

```bash
python cortexia-ai.py session-discover --dry-run   # 先看会导入哪些
python cortexia-ai.py session-discover --days 7
```

---

## 配置说明

### 配置文件一览

| 文件 | 作用 | 是否必需 |
|------|------|----------|
| `.cortexia/config.json` | LLM 后端、workspace_root、embeddings、llm_operations、amap | 必需 |
| `.cortexia/user_preferences.yml` | 用户偏好（沟通风格、自定义规则） | 可选 |
| `.cortexia/proactive.json` | 主动式智能：静默时段、日配额、天气阈值、通道开关 | 可选 |
| `.cortexia/watch_sources.json` | 信息源订阅清单（RSS/网页） | 可选 |
| `.cortexia/hardware.json` | MQTT 设备清单（broker + 设备主题/指令模板） | 可选 |
| `.cortexia/wecom.json` | 企业微信网关（bot_id、secret、allowed_users） | 可选 |
| `.cortexia/mqtt.json` | MQTT broker 连接配置 | 可选 |
| `.cortexia/eda.json` | 嘉立创EDA 可执行文件路径覆盖 | 可选 |
| `.cortexia/external_agents.json` | 外部智能体清单（adapter、命令、模型、权限模式、超时） | 可选 |

### 首次运行目录

以下目录不会自动创建，首次运行前可手动建好（或由程序在首次写入时创建）：

```
知识/                  # 知识笔记（按学科分目录）
memory/                # 事实层、日程、课程表、随笔
project/               # 会话提取产物（_sessions/、_pending/、<项目名>/）
workspace/             # 工作区（工具可读写范围）
```

### 可选功能配置

**Embedding（语义召回预筛）**

语义召回本身走 LLM 配置里的 fast 档模型（在 `config.json` 的 `llm_backends` 里配置，支持多模态模型）。embedding 只是可选的预筛层，把链尾目录从全量缩到 top-K 再交给 LLM 挑选：

```json
{
  "embeddings": {
    "provider": "ollama",
    "model": "qwen3-embedding:0.6b",
    "host": "http://localhost:11434",
    "top_k": 24
  }
}
```

支持 `ollama`（本地）和 `xunfei`（讯飞云端）。不配置时退回全量目录交给 LLM，功能不降级。

**高德地图（行程规划）**

在 `.cortexia/config.json` 中配置 `amap.webservice_key`，`map-trip` / `trip-research` 插件使用。

**企业微信网关**

复制 `.cortexia/wecom.json.example` 为 `.cortexia/wecom.json`，填入 `bot_id`、`secret`、`allowed_users`。启动：

```bash
python cortexia_wecom_start.py    # 幂等启动：8765 没起就先起 API
```

**主动式守护进程**

```bash
python cortexia-ai.py proactive daemon
```

配置在 `.cortexia/proactive.json`，天气默认城市在 `weather.default_city`（默认"天津"，按需修改）。

**MQTT 设备（hardware 插件）**

在 `.cortexia/hardware.json` 中配置 broker 地址和设备清单（每个设备声明 cmd/state/avail 主题和指令模板）。

**嘉立创EDA**

见上方「硬件设计能力」的前置配置。

**外部智能体（external-agent 插件）**

把任务派给本机 CLI agent（CodeBuddy Code）后台执行，跑完验收后写回链图。配置在 `.cortexia/external_agents.json`，声明 `adapter`（`codebuddy_cli` / `codebuddy_sdk`）、命令、模型、权限模式、超时等。设置页 `/settings/agents` 可改主 agent 字段并「测试连接」；登录态归 CLI 自己管，Cortexia 不碰 token。命令：

```bash
python cortexia-ai.py external-agent show|save --json '{...}'|test|list|agent-add|agent-update|agent-remove
```

---

## 界面

| 页面 | 作用 |
|------|------|
| **会话** | 和 Cortexia 聊天，支持工具调用 + 审批弹窗，同一会话多任务并行；可以「结束并提取」 |
| **锚点** | 日程页签（未来 30 天日程，可确认/完成/取消）+ 巡查页签（条件触发器管理） |
| **历史** | 三层提取产物回放、聊天日志、第三方会话记录导入、会话导出 |
| **记忆** | 事实层按主题浏览、用户画像、随笔分区、承诺 |
| **图谱** | 链图三维可视化（分区、双层、力导向） |
| **项目** | `workspace/项目/` 工作区项目管理，进入目录树打开文件 |
| **MQTT** | 连 broker、订阅主题、收发消息 |
| **教程** | 上手教程：分章节步骤 + 检查点，跟着做一遍就能上手 |
| **设置** | LLM 配置 / 模型操作 / Token 流量 / 插件 / 外部智能体 / 系统信息 |

---

## 项目结构

```
Cortexia/
├── cortexia-ai.py              # 主 CLI 入口
├── cortexia_api.py             # REST API（8765 端口）
├── cortexia_chain.py           # 链图系统
├── cortexia_session_extract.py # 三层提取
├── cortexia_semantic_recall.py # 语义召回
├── cortexia_embeddings.py      # 向量预筛
├── cortexia_workspace_tools.py # 工作区工具
├── cortexia_permissions.py     # 工具权限
├── cortexia_experience.py      # 工具失败经验层
├── cortexia_proactive_daemon.py # 主动式守护进程
├── cortexia_sch_layout.py      # 原理图布局
├── cortexia_pcb_router.py      # PCB 布线器
├── cortexia_external_agent_spec.py  # 外部智能体配置规范
├── cortexia_external_agent.py  # 外部智能体调度执行
├── cortexia_application/       # 知识应用引擎
├── cortexia_localclaw/         # 设备控制层
├── plugins/                    # 插件目录
├── skills/                     # 技能目录（含 hardware-design/jlc 计算器）
├── desktop/                    # Next.js 16 + Electron 桌面壳
├── 专家知识/电子/               # 硬件设计专家知识
├── docs/                       # 设计文档
├── tests/                      # 测试
└── .cortexia/                  # 配置与运行时数据
```

---

## 命令行

```bash
# 链图
python cortexia-ai.py chain stats
python cortexia-ai.py chain recall transformer nlp --top-k 5
python cortexia-ai.py chain add -k "transformer attention" -t "标题" -m "摘要"

# 三层提取
python cortexia-ai.py session-extract -t "会话全文..."
python cortexia-ai.py session-auto

# 健康检查 / 技能 / 插件校验
python cortexia-ai.py health-check
python cortexia-ai.py skill check
python cortexia-ai.py plugin list

# 工具失败经验层
python cortexia-ai.py experience stats
python cortexia-ai.py experience gaps

# 外部智能体
python cortexia-ai.py external-agent list

# 机器可读工具接口（stdout 单个 JSON，供脚本/定时任务用）
python cortexia-ai.py tool list
python cortexia-ai.py tool invoke chain_stats
python cortexia-ai.py tool invoke chain_recall --input '{"query":"transformer","top_k":3}'
```

---

## 开发与打包

```bash
cd desktop
node scripts/package-desktop.mjs                 # 全量：next build + 后端 exe + 安装包
node scripts/package-desktop.mjs --skip-next     # 前端没改，复用现有构建
```

产物：`desktop/release/Cortexia-Setup-<版本>.exe`。

---

## 测试

```bash
python -m pytest tests/
```

---

## 许可

MIT
