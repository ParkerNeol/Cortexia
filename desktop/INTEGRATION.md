# Cortexia Web 集成说明

这个 Next.js 前端原本是扣子平台生成的纯 mock 界面。现在它通过服务端数据层
直接读取 Cortexia 的本地数据，写操作则调用现有的 Python CLI。

## 架构

```
浏览器
  │
  ├── 页面（src/app/*/page.tsx）        客户端组件，fetch /api/*
  │
  └── BFF（src/app/api/*/route.ts）     只在本机运行的 Node 服务端
        │
        ├── 读：fs 直接读 .cortexia/、project/、知识/
        ├── 写：execFile python cortexia-ai.py <子命令>
        └── 聊天：自动拉起 cortexia_api.py（127.0.0.1:8765）并转发 /chat
              └── 每轮对话同时写入 project/_sessions/<会话ID>.log
```

数据层集中在 `src/lib/cortexia.ts`。项目根目录默认取 `desktop` 的上一级，
也可以用环境变量 `CORTEXIA_ROOT` 覆盖；Python 解释器默认 `python`，
可用 `CORTEXIA_PYTHON` 覆盖。

## 启动

```bash
cd desktop
corepack pnpm install          # 只装项目依赖，不动全局
corepack pnpm dev:local        # http://127.0.0.1:5000
```

本地脚本只绑定 127.0.0.1。供应商接口会返回完整密钥用于编辑，不要改成
0.0.0.0 暴露到局域网。

生产模式：

```bash
corepack pnpm build:local
corepack pnpm start:local
```

## 已接入的接口

| 接口 | 方法 | 数据来源 / 动作 |
|------|------|-----------------|
| `/api/overview` | GET | 链图统计 + 知识笔记数 + 会话队列 + 健康度 |
| `/api/chain` | GET | `.cortexia/chain_graph/{heads,tails,head_to_tail,cache}.json` |
| `/api/chain` | POST | `python cortexia-ai.py chain add` |
| `/api/knowledge` | GET | `.cortexia/note_abstracts.json` + `知识/` 文件计数 |
| `/api/knowledge/ingest` | GET | `待处理/` 目录文件清单（含是否已有 frontmatter）+ 可用后端 |
| `/api/knowledge/ingest` | POST | 起后台摄入任务：`python cortexia-ai.py ingest -f 待处理/<文件> --tier capable [--backend <名>]` |
| `/api/knowledge/upload` | POST | multipart 上传知识文件到 `待处理/`（.md/.txt/.pdf/.docx，单文件 ≤50MB，一次 ≤20 个） |
| `/api/sessions/upload` | POST | multipart 上传第三方会话记录到 `第三方会话记录/`（.md/.txt，单文件 ≤20MB） |
| `/api/projects` | GET | `project/` 三层提取产物与队列计数 |
| `/api/projects` | POST | `python cortexia-ai.py scaffold --create` |
| `/api/health` | GET | 本地推导的 7 项检查（重复链尾、孤立边、空链首、三层完整性、队列、新鲜度、规模） |
| `/api/settings` | GET | `.cortexia/config.json`（密钥脱敏）与 `user_preferences.yml` 摘录 |
| `/api/sessions` | GET | `project/_sessions`、`project/_pending`、`第三方会话记录` |
| `/api/sessions` | POST | `python cortexia-ai.py session-extract -f <文件>` |
| `/api/history` | GET | `project/<项目>/sessions/*.yaml`（L3 清洁会话）+ `tails/*.yaml` 反查链尾 ID，附带未提取的会话日志 |
| `/api/history` | DELETE | 删除已提取会话（三层 YAML + `chain remove <链尾> --prune-heads`），或传 `logPath` 删除聊天日志 |
| `/api/chat` | POST | 转发到 `cortexia_api.py` 的 `/chat`，自动写入会话日志 |
| `/api/chat/status` | GET | 确认聊天后端在运行（必要时自动拉起），返回配置警告 |
| `/api/chat/finish` | POST | `session-finish` + `session-extract`，结束并提取当前会话 |
| `/api/settings/providers` | GET | 读取 `llm_backends` 完整配置（含密钥，仅本机） |
| `/api/settings/providers` | PUT | 校验后写回 `.cortexia/config.json`，写入前自动备份 |
| `/api/settings/providers/test` | POST | 用表单里的地址/认证头/模型发一次最小请求，测试连通性 |

聊天后端由 BFF 自动启动：`python cortexia_api.py --port 8765`，最多等待 45 秒；
输出写入 `.cortexia/web_chat_backend.log`。如果自动启动失败，可以先手动执行
`corepack pnpm api`，再刷新页面。

写操作都会在服务端校验参数：链尾关键词最多 10 个、标题最多 120 字；
提取接口只接受 `project/_sessions` 与 `project/_pending` 下的文件。

## 聊天

会话页是主功能。对话通过 BFF 转发到 `cortexia_api.py`，每轮完成后由 Python 侧
写入 `project/_sessions/<会话ID>.log`，所以聊天记录可以直接做三层提取。

- 对话历史会带入模型上下文：前端每次附带最近 20 条，后端启动时也会从
  `project/_sessions/<会话ID>.log` 恢复历史，所以后端重启不会丢上下文。
- 上下文注入有触发闸门，不是每轮全量注入：
  - 普通问候/寒暄：不注入用户资料、链尾或知识笔记，只做简短回应
  - 命中链首关键词或笔记概念/标签（如 MQTT）：才检索对应链尾和笔记
  - 明确问“我是什么样的人/你了解我什么”：才注入精简的用户本人信息
  - 问“之前聊过什么/继续”这类回忆或追问：才带最近对话历史
  - 其他普通问题：只用当前问题回答，不复述历史里的其他话题
- 用户信息只包含工作风格、偏好和近期项目，敏感个人信息不注入。
- 链图召回按关键词命中；如果问题像“我们聊过什么”且没有命中关键词，
  会自动注入最近几条链尾摘要作为回忆回退。
- 网页默认关闭工具执行（allow_tools=false），避免聊天直接跑命令或改文件；
  需要时在输入框下方手动勾选。
- 「结束并提取」会先 `session-finish`，再对 pending 日志跑 `session-extract`。
- 会话 ID、聊天记录存在浏览器 localStorage；换浏览器就是新会话。

## 历史会话

侧栏「历史」页（`/history`）读的是三层提取的 L3 产物 `project/<项目>/sessions/*.yaml`，
按项目分组、支持关键词搜索（标题/项目/正文）和项目筛选，点开右侧抽屉按轮次回放对话。
链尾 ID 通过同项目 `tails/*.yaml` 的 `session_ref` 反查；YAML 用轻量解析器读
（只认 `session_parts` 的 `- role:` / `content: |` 结构），不引第三方依赖。

页面分三段，每段标题可点击折叠。每段右侧「批量删除」进入勾选模式：每行出现复选框，
标题旁可「全选/全不选」、点「取消」退出；勾好后点「删除选中 N」弹窗确认，只删勾中的项：
- 「已提取」：L3 会话，点开回放，可删除；来自第三方记录的会话带「第三方会话记录」标签。
- 「Cortexia 聊天记录」：`project/_sessions`（含 `_archive`）下的 `.log`，按 `### user/assistant`
  解析成轮次，点开回放，可「提取」（`session-extract -f <log> -s <log 名>`）或删除。
  默认显示最近 8 段，可展开；`import_*` 的日志带「第三方导入」标签。
- 「第三方会话记录」：`第三方会话记录/*.md`，点开可查看文件信息；「导入并提取」走
  `/api/sessions/import`（`session-import --extract -s import_<文件名>`），完成后自动出现在「已提取」。
  已经导入过的文件不再列出（按 `import_<文件名>` 会话 ID 或 `session_ref` 反查）。

批量删除走 `DELETE /api/history` 的 `batch: { sessions, logs, conversations }`，逐项尽力删除，
单项失败不影响其他项，返回 `errors` 列表。

聊天日志提取时 Python 侧会识别 `### user / ### assistant` 格式并原样保留（`normalize_session_log`），
不会把正文里的 "User:" / "Assistant:" 误判成说话人切换；导入的日志头部会写 `# 名称: <文件名>`。

会话页顶部会显示空壳日志数量，并提供「清理空壳」按钮（`GET/POST /api/sessions/cleanup`）。

会话页原来的「日志与提取」标签已并入这里，会话页顶部有「历史会话」入口。

删除规则：
- 已提取会话：弹窗确认后删 `sessions/`、`tails/`、`cloud/` 三个 YAML，
  再调 `python cortexia-ai.py chain remove <tail_id...> --prune-heads` 删链尾、
  重建引力/相关度缓存并清理空链首（只清会话产生的，带 `领域:xx` 别名的笔记链首保留）；项目目录空了会一并移除。

## 供应商配置

设置页按 cc switch 的方式管理供应商，左侧列表、右侧编辑：

- 字段：名称、备注、官网链接、API Key、请求地址、API 格式、认证字段、认证前缀、
  默认模型、fast/capable/primary 模型映射、层级、优先级、负载权重、启用状态
- 原始 JSON：可直接编辑单个供应商的完整配置，保存时以 JSON 内容为准
- 操作：新增、删除、设为默认、测试连接、保存全部
- 保存会先备份到 `.cortexia/backups/config-<时间>.json`，再原子覆盖主配置
- 认证字段和模型映射会传给 Python 运行时，不是页面摆设：
  `auth_header`/`auth_prefix` 控制请求头，`model_map` 按层级选模型，
  Anthropic 格式也支持自定义请求地址
- 配置保存后，CLI 和聊天后端下一次调用就会读取新值；聊天后端不需要重启

## 本机工具与权限

Web 聊天只暴露三个受控工具，全部限制在工作区
`<项目根>/workspace`：

| 工具 | 作用 | 额外限制 |
|------|------|----------|
| `read_file` | 读取工作区文本文件 | 只读；最大 2MB |
| `write_file` | 创建或覆盖工作区文件 | 写入前审批；默认不覆盖，需 `overwrite=true` |
| `execute_command` | 在工作区内执行终端命令 | cwd 必须在工作区；危险命令硬拦截 |

会话页的模式：

- 关闭：不调用任何本机工具
- 只读：只允许 `read_file`
- 每次确认：读取自动放行，写入和命令会弹出审批
- 自动执行：工作区内自动执行，高危命令仍会要求确认

审批链路：

```text
工具 -> ToolPermission -> PermissionBroker
                         -> GET /permissions/pending（前端轮询）
                         -> POST /permissions/{id}（once/always/reject）
                         -> 工具继续或返回拒绝
```

- 聊天请求在 `asyncio.to_thread` 中执行，审批接口不会被阻塞
- 选择“总是允许”会把这个精确的 action + resource 写入
  `.cortexia/workspace_permissions.json`
- 前端 BFF 接口：`GET/POST /api/permissions`

安全边界：

- `cortexia_workspace.py` 拒绝 `..`、工作区外绝对路径、UNC、备用数据流和符号链接逃逸
- `execute_command` 的 cwd 必须在工作区内，并拦截删除根目录、格式化、关机、
  改启动项、递归删除等灾难命令；`rm -rf`、`curl | sh` 等高风险命令即使 auto 也要确认
- 这是应用层守卫，不是操作系统沙箱。不要把这个 Web 服务暴露到局域网

## 当前边界

- 知识摄入：知识页底部列出 `待处理/` 里的 .md/.txt/.pdf/.docx，点「摄入」起后台任务
  （与历史页共用 `/api/sessions/extract` 的任务列表，`kind: knowledge`）。「上传文件」走
  `/api/knowledge/upload` 直接落到 `待处理/`。摄入完成后自动写
  `知识/`、挂链图、同步 `note_import_state.json`、更新 `note_abstracts.json`。
- 健康检查是本地规则推导，不替代 `python cortexia-ai.py health-check` 的完整 LLM 审计。
- `scaffold` 与 `session-extract` 的写接口会调用配置中的 LLM，可能耗时 1-3 分钟。
- 主 LLM 后端若认证失败，聊天会回退到本地模型；会话页顶部会给出提示。
  修复密钥请编辑 `.cortexia/config.json`。
- 三层提取对简短闲聊可能识别不到项目，这是预期行为。
- 上传接口只取文件名、丢弃路径部分，同名文件自动加 `_2`、`_3`，不覆盖已有文件；
  上传只落盘，不会自动触发摄入或提取，需要在页面上再点一次。
