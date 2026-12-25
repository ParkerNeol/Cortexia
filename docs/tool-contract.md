# 工作区工具契约（Tool Contract）

状态：已并入 v2 封套（2026-12-25，Phase 3 完成）。工作区 7 个工具现在同时返回本文定义的顶层字段和 Tool Runtime Spec v2 的 `_meta`；字段对照见附录 C。
本文件是后续所有阶段（Phase 1 起）的唯一权威契约。实现与本文冲突时，以本文为准；需要改契约，先改本文。

适用范围：`cortexia_workspace_tools.py` 中的工作区工具层（`WORKSPACE_TOOLS` / `WORKSPACE_TOOL_FUNCTIONS` / `WorkspaceToolContext` / `execute_workspace_task`），以及它依赖的 `cortexia_workspace.Workspace` 和 `cortexia_permissions.ToolPermission`。

---

## 0. 现状基线（改造前，必须保持兼容）

现有三个工具：`read_file`、`write_file`、`execute_command`。
现有返回结构（真实代码，见附录 B）：

| 工具 | 成功返回 | 失败返回 |
|------|----------|----------|
| `read_file` | `{path, content, line_start, line_count, total_lines, truncated}` | `{"error": str}` |
| `write_file` | `{success: true, path, bytes}` | `{"error": str}` |
| `execute_command` | `{stdout, stderr, exit_code, cwd}` | `{"error": str, ...}`（超时）/ 抛 `PermissionDenied` / `WorkspaceViolation` |

兼容性硬约束：
- `read_file` 不传任何新参数时，返回字段是旧字段的超集：可多、不可少、不可改名。`content` 字符串必须与改造前逐字节一致（仍是 `"\n".join(selected_lines)`，不含行号、不追加截断标注）。
- `read_file` 的 `offset` 是 1-based（现状如此），沿用，禁止改成 0-based。`limit` 现状默认 2000、上限 2000，沿用。
- `write_file` 返回字段集合不变。
- `execute_command` 返回字段集合不变；显式传 `cwd` 的调用行为必须与改造前完全一致（见第 9 节会话状态层）。
- 现有 `tests/test_workspace_tools.py` 不改一行也必须全部通过。
- 新增字段一律为“有值时才出现”或“始终出现但为向后兼容的默认值”，不得改变旧字段的类型。

---

## 1. 工具总表

工具分三个工具组（Toolkit），由 `tool_mode` 决定开放哪些组，与用户措辞无关：

| 工具组 | 工具 |
|--------|------|
| 读取组 `read` | `list_dir`、`read_file`、`grep_search`、`glob_files` |
| 修改组 `modify` | `write_file`、`apply_patch` |
| 执行组 `exec` | `execute_command` |

工具放权（`router._toolkits_for`）：

| tool_mode | 开放工具组 | 工具数 |
|-----------|-----------|--------|
| `off` | 无 | 0 |
| `readonly` | read | 4 |
| `ask` | read + modify + exec | 7 |
| `auto` | read + modify + exec | 7 |

除寒暄（`smalltalk`）外，所有路由（`default_chat`、`knowledge_topic`、`recall`、`profile_question`、`workspace_tool`、`shell`、`command`）都按上表注入工具。模型通过原生 Function Calling 自己决定调哪个工具，代码里不再做任何前置意图推断。

| 工具 | 类型 | 用途 | 默认开放模式 |
|------|------|------|--------------|
| `read_file` | 改造 | 读文本文件，新增二进制探测 / 编码探测 / token 上限 / 分页元信息 / 单行截断 | readonly 起 |
| `list_dir` | 新增 | 列目录，带类型/大小/修改时间 | readonly 起 |
| `glob_files` | 新增 | 按 glob 模式列文件 | readonly 起 |
| `grep_search` | 新增 | 内容检索（rg 优先，python-fallback 兜底） | readonly 起 |
| `apply_patch` | 改造 | OpenCode 补丁语言（多文件增删改 + 移动），旧 old_text/new_text 参数兼容 | ask / auto |
| `write_file` | 不变 | 整文件创建/覆盖 | ask / auto |
| `execute_command` | 改造 | 执行终端命令，新增会话 PWD 状态层 + Git Bash 显式调用 | ask / auto |

权限模型（写死，不得偏离）：

| 模式 | 开放工具 |
|------|----------|
| `off` | 无 |
| `readonly` | `read_file`、`list_dir`、`glob_files`、`grep_search` |
| `ask` | 以上 + `apply_patch`、`write_file`、`execute_command` |
| `auto` | 同 `ask`，区别只在于 `auto` 对 `risk != high` 的操作免审批 |

`ToolPermission.check()` 对 `READ_ONLY_ACTIONS = ("read_file", "list_dir", "glob_files", "grep_search")` 一律放行（`off` 模式除外），其余动作按模式判定。原实现只放行 `read_file`，新增三个只读工具时同步扩展。

`apply_patch` 是写操作，与 `write_file` 同级，必须走 `ToolPermission.check("apply_patch", relative, {...})`，`readonly` 模式下必须被拒绝。

`allow_tools` 退化路径（`cortexia_api.py:355` 与 `:551`）：
```python
mode = tool_mode if tool_mode in VALID_MODES else ("auto" if allow_tools else "off")
```
`tool_mode` 为空或非法时，`allow_tools=True` 直接退化为 `auto`。结论：`apply_patch` 进 `auto` 白名单，已定案，见 1.1。

### 1.1 apply_patch 权限决策（已定案：选项 A + 改动摘要审计）

决策：选项 A，`apply_patch` 进 `auto` 白名单，与 `write_file` 同权限，`auto` 下无确认执行。
附加强制要求：每次成功返回必须带改动摘要（`changes`），并落进 `ctx.results` 供事后审计。

现状（代码事实，非推测）：
- `cortexia_api.py:355` 与 `:551` 两处逻辑一致：`mode = tool_mode if tool_mode in VALID_MODES else ("auto" if allow_tools else "off")`。前端若只传 `allow_tools=true` 而不传 `tool_mode`，实际就是 `auto`。
- `cortexia_permissions.ToolPermission.check()` 在 `auto` 模式下对 `risk != "high"` 直接放行，不询问用户；`write_file` 今天就是这个待遇。
- `apply_patch` 与 `write_file` 共用同一套沙箱校验（`Workspace.resolve(for_write=True)`）和同一套大小上限（`MAX_WRITE_BYTES = 2 MiB`）。

为什么 auto 下允许无确认：
- `auto` 的定位就是“工作区内自动干活，只有高风险才拦”。若 `apply_patch` 在 `auto` 下仍需确认，模型会退回到整文件 `write_file` 重写来绕过确认，局部修改的价值归零。

不可逆风险与兜底：
- 风险：覆盖已有内容、删行（`new_text` 为空串即删除 `old_text`）、`replace_all=true` 时批量删除。这些与 `write_file` 覆盖整文件属于同一量级。
- 兜底：路径锁在沙箱内、单次写入 ≤ 2 MiB、`old_text` 必须唯一匹配（多处匹配报 `AMBIGUOUS`）。没有 dry_run，没有行数上限，没有自动备份。
- 真正的风险不是“能写”，是“能盲改”：auto 下无确认，如果返回值只给一个 `ok`，模型和用户都无法知道改了哪几行、删了多少。因此改动摘要不是可选项，是这条决策的前提。

改动摘要（`changes`）契约：
- 成功返回必须包含 `changes`，结构见 6.5。
- `changes` 必须同时进入 `WorkspaceToolContext.results` 的记录（`{"tool": "apply_patch", "input": ..., "result": ...}` 里 `result.changes` 原样保留），供事后审计。
- 审计记录不落盘到 `workspace/`，随 `ctx` 生命周期存在，由调用方（`cortexia_api.py`）决定是否写入会话日志。

已否决的选项（保留记录，不再讨论）：
- 选项 B（仅 ask）：auto 下模型只能用 `write_file`，风险从“局部误删”转移到“整文件误覆盖”，不降反升。
- 选项 C（dry_run / 行数上限 / 备份）：dry_run 削弱 auto 语义；行数上限挡住合法批量重构；备份要写 `.cortexia/`（沙箱外），增加清理逻辑。改动摘要以更低成本覆盖了“盲改”这一核心风险。

注册方式（沿用现有约定）：
1. 在 `WORKSPACE_TOOLS` 列表里追加 schema 字典（`name` / `description` / `input_schema`）。
2. 写 `def tool_<name>(args: dict, ctx: WorkspaceToolContext) -> dict`。
3. 在文件末尾 `WORKSPACE_TOOL_FUNCTIONS.update({...})` 里登记。
4. 在 `router.capability_for()` 的 `readonly` / 其他模式元组里加工具名。
5. 在 `cortexia_permissions.ToolPermission.check()` 里为新写工具补权限分支（`apply_patch` 按写操作处理）。

---

## 2. 统一返回结构

所有工具函数返回一个 `dict`。顶层字段：

| 字段 | 类型 | 何时出现 | 说明 |
|------|------|----------|------|
| `ok` | `bool` | 始终（新增工具与改造后的 `read_file`） | 是否成功 |
| `error_code` | `str` | 失败时 | 见第 3 节错误码表 |
| `error` | `str` | 失败时 | 给模型看的中文建议文案（模板见第 3 节） |
| `truncated` | `bool` | 可能截断的工具始终出现 | 输出是否被截断（结果没显示全），见第 5 节 |
| `truncation` | `object \| null` | 截断时出现 | 见第 5 节 |
| `search_complete` | `bool` | `grep_search` 始终出现 | 搜索本身是否完整（false = 有文件没被搜到），与 `truncated` 语义独立 |
| `warnings` | `list[str]` | 有警告时出现 | 如“文件含 NUL 字节” |

`truncated` 与 `search_complete` 的语义边界（写死，调用方必须能一眼分清）：
- `truncated=true`：搜索/读取做完了，但结果太多，没全部显示。数据是完整的，只是被裁掉。
- `search_complete=false`：结果可能全部显示了，但搜索范围本身不全（fallback 达到扫描上限、跳过目录）。数据可能缺失。
- 两者可以同时为真，也可以同时为假，互不推导。

`warnings` 的强制使用场景（写死，不得省略）：
- `execute_command` 命令结束后 PWD 出沙箱、`ctx.cwd` 未切换时，必须返回
  `warnings: ["命令结束目录 {pwd} 不在工作区内，cwd 未切换，仍为 {old_cwd}"]`。
  模型据此知道下一条命令仍在旧目录，不得假设已切换。
- `execute_command` PWD 标记行缺失（命令 `exit` / `exec` / 超时被杀）时，必须返回
  `warnings: ["未能获取命令结束目录，cwd 保持为 {old_cwd}"]`。
- `grep_search` 走 python-fallback 时，必须返回 fallback 提示（见 6.4）。
- `grep_search` 的 `search_complete=false` 时，必须同步在 `warnings` 写一条人类可读说明，字段与文案双通道。

| 工具专属字段 | — | 见各工具 | |

`WorkspaceToolContext.execute_one()` 的判定逻辑改为：`"error" in result` 或 `result.get("ok") is False` 都视为失败。这样旧工具不需要加 `ok` 也能工作。

失败时 `error` 必须是可直接展示给模型的中文句子，包含下一步建议，不能只写异常类名。

---

## 3. 错误码表

错误码是稳定字符串，模型侧可据此分支。`error` 文案用模板生成，`{...}` 为占位符。

| 错误码 | 触发条件 | 建议文案模板 |
|--------|----------|--------------|
| `NOT_FOUND` | 路径不存在（文件或目录） | `路径不存在：{path}。请用 list_dir 或 glob_files 确认实际路径后再试。` |
| `AMBIGUOUS` | glob 或路径匹配到多个候选，无法唯一确定 | `匹配到 {count} 个候选：{examples}。请提供更具体的路径或模式。` |
| `TOO_LARGE` | 文件或输出超过大小上限 | `文件过大（{size} 字节，上限 {limit} 字节）：{path}。请用 offset/limit 分段读取，或用 grep_search 定位关键行。` |
| `BINARY` | 探测到二进制内容（前 8KB 含 `\x00`） | `{path} 看起来是二进制文件，无法按文本读取。如需查看请用 execute_command 运行合适工具。` |
| `OUT_OF_RANGE` | `offset` 大于总行数 + 1（`offset > total_lines + 1`）；`offset == total_lines + 1` 视为合法空页 | `offset={offset} 超出文件总行数 {total_lines}。请使用 1 到 {total_lines} 之间的 offset。` |
| `TIMEOUT` | 命令或检索超时 | `操作超过 {timeout} 秒已终止。请缩小范围（更具体的路径/模式）或提高 timeout_seconds 后重试。` |
| `PATH_ESCAPE` | 路径解析后不在沙箱根内（含符号链接逃逸、`..`、绝对路径、UNC、ADS） | `访问被拒绝：{path} 不在工作区 {root} 内。只能使用工作区内的相对路径。` |
| `BAD_PATTERN` | glob 或正则语法错误 | `模式无效：{pattern}。错误：{detail}。请检查语法后重试。` |
| `ENCODING` | 编码判定表（6.1）判定失败：无 BOM 且 utf-8 / gb18030 都无法可信解码 | `无法可靠解码 {path}（{detail}）。请用 encoding 参数指定正确编码（如 gbk / gb18030 / utf-8-sig），或确认文件是否损坏。` |
| `SHELL_MISSING` | 找不到 Git Bash 的 `bash.exe` | `未找到 bash。请安装 Git for Windows 或设置 CORTEXIA_BASH_PATH。` |

已删除的错误码（不得再出现在实现里）：
- `RG_MISSING`：rg 缺失时一律走 python-fallback（6.4），不存在“rg 缺失即失败”的路径，保留即死代码。
- `CWD_CONVERT`：按 9.3 实测结论，PWD 由 `pwd -W` 直接给出 Windows 格式，Python 侧零转换，该码无触发场景。PWD 异常统一归入 `INTERNAL`（见 9.3 第 5 条）。

补充约定：
- `PermissionDenied` 与用户拒绝不归入上表，沿用现有 `{"error": str, "denied": true}` 结构，`error_code` 固定为 `DENIED`（新增，仅作扩展，不改变旧字段）。
- 未归类异常：`error_code = "INTERNAL"`，`error = "{tool} 执行失败: {exc}"`，保持现有文案格式。
- `write_file` 目标已存在且 `overwrite=false`：`error_code = "EXISTS"`，文案沿用现有 `文件已存在：{path}。如需覆盖，请设置 overwrite=true`。

---

## 4. 沙箱根目录策略

### 4.1 配置
- 优先级：`Workspace(root)` 显式参数 > 环境变量 `CORTEXIA_WORKSPACE` > 默认 `<项目根>/workspace`。
- 根目录在构造时 `expanduser().resolve()`，并 `mkdir(parents=True, exist_ok=True)`。
- 根目录本身不允许被当作写入目标。

### 4.1b rg 可执行文件定位（配置优先级链）
`grep_search` 定位 rg 的顺序，写死如下（越靠前优先级越高）：
1. `shutil.which("rg")`（即 PATH）。
2. 环境变量 `CORTEXIA_RG_PATH`（显式指定绝对路径，必须 `Path.is_file()` 通过）。
3. 以上都未命中 → 进入 python-fallback（见 6.4），返回 `backend="python-fallback"` 并附 warning。

`CORTEXIA_RG_PATH` 排在 PATH 之后，即 PATH 命中时优先用 PATH 的 rg；只有 PATH 未命中才看 `CORTEXIA_RG_PATH`。若 `CORTEXIA_RG_PATH` 指向的文件不存在，忽略该配置并记 warning，继续走 fallback。

rg 缺失与 fallback 失败的返回码（写死，不留死代码）：
- rg 缺失 → python-fallback 正常执行 → `ok=true`，`backend="python-fallback"`，附 warning。不返回任何错误码。
- fallback 超过 30 秒或 20000 文件上限 → `ok=true`，`search_complete=false`（不是 `truncated`），`backend="python-fallback"`，`warnings` 写明达到扫描上限。不返回错误码，因为已有部分结果可用。
- fallback 正则编译失败 → `BAD_PATTERN`。
- fallback 遍历时遇到 `PermissionError` → 跳过该目录，记 warning，不中断。
- 结论：不存在“rg 缺失即失败”的路径，`RG_MISSING` 已从错误码表删除。

当前机器实测：`shutil.which("rg")` 返回 `None`，`subprocess` 调用 `rg` 抛 `FileNotFoundError`；`which rg` 命中的是 Claude Code 注入的 bash 函数（包装 `claude.exe`），不是真实 rg。因此当前环境默认走 python-fallback。

### 4.2 校验（所有工具统一走 `Workspace.resolve()`）
1. 类型必须是 `str` / `os.PathLike`，否则 `PATH_ESCAPE`。
2. 去空白后非空，长度 ≤ 4096，不含 `\x00`，不含 `< 32` 的控制字符。
3. 拒绝 UNC（`\\` 或 `//` 开头）。
4. 拒绝 Windows 备用数据流：盘符之后出现 `:`；非盘符路径出现任何 `:`。
5. 相对路径拼到根目录；绝对路径原样。
6. `resolve(strict=False)` 后再判断：`resolved == root` 或 `root in resolved.parents`，否则 `PATH_ESCAPE`。
7. `must_exist`：不存在抛 `FileNotFoundError` → 映射为 `NOT_FOUND`；存在但不是普通文件 → `PATH_ESCAPE`（保留现有语义，文案改为“不是文件”）。
8. `must_be_dir`：不存在 → `NOT_FOUND`；不是目录 → `PATH_ESCAPE`。
9. `for_write`：目标是根目录或已存在的目录 → `PATH_ESCAPE`。

### 4.3 符号链接
- 一律先 `resolve()` 再判断包含关系，符号链接指向沙箱外时按 `PATH_ESCAPE` 拒绝。
- 新增工具不得使用 `os.path.abspath` 或字符串前缀比较做包含判断，必须用 `Path.resolve()` + `parents`。
- `glob_files` / `grep_search` 遍历时，遇到指向沙箱外的符号链接跳过并写入 `warnings`，不中断整个操作；Windows 上遇到 `PermissionError` 同样跳过并记 warning。
- `execute_command` 的 `cwd` 同样走 `resolve(must_exist=True, must_be_dir=True)`。

### 4.4 命令层路径检查（现有机制，保留）
`command_risk()` 扫描命令文本中的绝对路径与 `cd ..` 等，命中沙箱外路径直接 `deny`。这是启发式，不是沙箱，契约里明确声明：`execute_command` 不提供进程级隔离。

### 4.5 Windows 大小写与 8.3 短文件名
`Path.resolve()` 在 Windows 上不保证返回磁盘上的真实大小写，也不保证展开 8.3 短名（`PROGRA~1`）。包含判断因此必须做规范化，不能直接比较字符串：

1. 根目录与目标都用 `os.path.normcase(str(Path(...).resolve()))` 后再比较。
2. 已存在的路径额外用 `os.path.realpath()` 展开（Windows 上会解析 8.3 短名与 junction）。
3. 判断包含关系用 `os.path.commonpath([root_norm, target_norm]) == root_norm`，禁止 `str.startswith`。
4. 不存在的目标（`for_write`）只做 `normcase`，不做 `realpath`，避免对不存在路径抛异常。

沙箱校验测试用例清单（Phase 1 必须覆盖，Windows 上执行）：

| 编号 | 用例 | 期望 |
|------|------|------|
| S1 | 根目录 `D:\...\workspace`，请求 `d:\...\WORKSPACE\notes\a.txt`（全小写盘符 + 大写目录名） | 允许，解析到同一文件 |
| S2 | 请求 `D:\...\workspace\..\WORKSPACE\..\outside.txt`（大小写混用 + `..`） | `PATH_ESCAPE` |
| S3 | 根目录路径含 8.3 短名（如 `C:\Users\alice\AppData\Local\Temp\` 的短名形式），请求用长名访问根内文件 | 允许，不被误判为逃逸 |
| S4 | 请求 `C:\Users\alice\AppData\Local\Temp\...` 的 8.3 短名形式指向根外 | `PATH_ESCAPE` |
| S5 | 根目录本身以 8.3 短名传入 `Workspace(root=...)`，再请求长名子路径 | 允许 |

S3 / S4 在无法构造 8.3 短名的文件系统（8.3 生成被禁用）上打印 `SKIP` 并跳过，不得失败。

---

## 5. 输出截断统一规则

适用于所有返回文本内容的工具（`read_file`、`list_dir`、`glob_files`、`grep_search`、`execute_command` 的 stdout/stderr）。

1. 上限：最多 200 行，且最多 4000 token。
2. token 估算：`ceil(字符数 / 3)`（中英混合保守估计），不引入 tokenizer 依赖。
3. 先按行截断，再按 token 截断；两者取更小者。
4. 按 token 截断时按字符边界切，绝不切断多字节字符（Python `str` 天然是码点，禁止对 `bytes` 切片后 `decode`）。
5. 截断后结尾追加一行标注：
   `\n... [已截断：显示 {shown_lines}/{total_lines} 行，约 {shown_tokens}/{total_tokens} token；用 offset={next_offset} 继续]`
6. 返回结构里同步给出：
   ```json
   "truncated": true,
   "truncation": {
     "shown_lines": 200,
     "total_lines": 1843,
     "shown_tokens": 3980,
     "total_tokens": 42100,
     "next_offset": 201
   }
   ```
7. 未截断时 `truncated=false`，不出现 `truncation` 字段（`read_file` 旧路径保持原有 `truncated` 布尔语义）。
8. `execute_command` 现有 `MAX_OUTPUT_CHARS=8000` / `MAX_ERROR_CHARS=4000` 的尾部截断保留，作为第二道上限；新增的 200 行 / 4000 token 规则叠加在最外层。
9. 单行超长：任何一行超过 2000 字符时，按 2000 字符截断并追加 `…[本行已截断，原长 {n} 字符]`。截断点必须落在字符边界，不得切断多字节字符。适用于 `read_file` 的 `content` 与 `grep_search` 的 `text` 字段。

---

## 6. 工具签名与参数

### 6.1 `read_file`（改造）

改造目标（写死，除此之外不改）：
1. 二进制探测：读前 8KB，含 `\x00` → `BINARY`。
2. 编码探测：按 6.1.1 判定表，禁止先试 utf-8。
3. token 上限：按第 5 节规则。
4. 分页元信息：新增 `has_more` / `next_offset`。
5. 单行超长截断：按第 5 节第 9 条。

分页本身不是工作项：`offset`（1-based）/ `limit` 现状已有，沿用，只补 `has_more` / `next_offset`。

`OUT_OF_RANGE` 判定（与实现对齐）：
- `offset <= total_lines + 1`：正常返回。`offset == total_lines + 1` 时返回空 `content`、`line_count=0`、`has_more=false`，这是合法的“读到末尾之后”的空页。
- `offset > total_lines + 1`：`ok=false`，`error_code="OUT_OF_RANGE"`，文案见第 3 节。
- 空文件（`total_lines == 0`）：`offset=1` 合法，返回空页。

#### 6.1.1 编码判定表（写死）

现状问题：`read_text(encoding="utf-8", errors="replace")` 对 GBK 文件静默产生乱码，属数据损坏级问题。但简单改成“先试 utf-8 再试 gb18030”同样错：utf-8 对带 BOM 的文件不会失败，只会把 `﻿` 留在首字符，导致第一步就误判成功。

判定顺序（严格按字节，不按“解码是否抛异常”）：

| 步骤 | 条件 | 结果 |
|------|------|------|
| 1 | 前 3 字节 `EF BB BF` | 用 `utf-8-sig` 解码，`encoding="utf-8-sig"` |
| 2 | 前 2 字节 `FF FE` 或 `FE FF` | 用 `utf-16` 解码，`encoding="utf-16"` |
| 3 | 无 BOM，且 `encoding` 参数为默认 `utf-8` | 严格 `utf-8` 解码（`errors="strict"`）；成功则 `encoding="utf-8"` |
| 4 | 步骤 3 失败，或 `encoding` 参数显式指定了非 utf-8 编码 | 用参数指定编码严格解码；参数为 `utf-8` 时进入步骤 5 |
| 5 | 用 `gb18030` 严格解码 | 解码成功后再做启发式校验（见下），通过则 `encoding="gb18030"` 并附 warning |
| 6 | 以上全部失败或启发式校验不通过 | `ENCODING` |

gb18030 启发式校验（gb18030 几乎不会解码失败，必须二次判定，不许硬猜）：
- 解码后统计控制字符占比：码点 < 0x20 且不在 `\t \n \r` 之内，以及 0x7F–0x9F（含 C1 控制字符）。
- 出现 `�`（替换字符）→ 直接判失败。
- 控制字符占比 > 2% → 判失败。
- 判失败时 `ENCODING`，`detail` 写明“gb18030 解码后控制字符占比 {pct}%”。
- 实测依据：`b"\x81\x30\x81\x30" × 50` 会被 gb18030 解成 U+0080 一类的 C1 控制字符，只判 0x7F 会漏掉，必须覆盖 0x7F–0x9F。

编码参数语义：
- `encoding` 显式指定（非 `utf-8`）时，跳过 BOM 探测与 utf-8 尝试，直接用该编码严格解码；失败 → `ENCODING`。
- `encoding="utf-8"`（默认）时走完整判定表。
- 返回的 `encoding` 字段回显实际使用的编码，模型可据此判断文件真实编码。

BOM 剥离（显式例外，写死）：
- 带 BOM 的 UTF-8 文件，`content` 中不包含 `﻿`。这是对“不传新参数时 content 逐字节不变”的唯一例外，已确认保留。
- 判定依据：BOM 是编码标记，不是文件内容。保留 BOM 会让调用方在比较首行、做正则匹配、计算行首偏移时全部错位。
- 影响范围：仅限前 3 字节为 `EF BB BF` 的文件。无 BOM 的 UTF-8、GBK、ASCII 文件 content 与改造前逐字节一致。
- 若调用方确实需要原始 BOM，用 `encoding="utf-8"` 显式指定可绕过 BOM 探测（此时 `﻿` 会作为首字符出现在 content 中）。

测试用例（Phase 1 必须覆盖，写入 `tests/test_workspace_tools.py`）：

| 编号 | 构造 | 期望 |
|------|------|------|
| E1 | 带 BOM 的 UTF-8 文件：`b"\xef\xbb\xbfhello"` | `ok=true`，`encoding="utf-8-sig"`，`content` 首字符不是 `﻿`，`content == "hello"` |
| E2 | 真 GBK 文件：`"中文测试".encode("gbk")` | `ok=true`，`encoding="gb18030"`，`content == "中文测试"`，`warnings` 含编码回退提示 |
| E3 | 故意损坏的二进制文本文件：`b"hello\x00world"` 或随机字节 | `ok=false`，`error_code` 为 `BINARY`（含 NUL）或 `ENCODING`（无 NUL 但解码不可信） |
| E4 | 纯 ASCII 文件 | `ok=true`，`encoding="utf-8"`，无 warning |
| E5 | `encoding="gbk"` 显式指定 + GBK 文件 | `ok=true`，`encoding="gbk"`，无 warning |

```jsonc
{
  "name": "read_file",
  "input_schema": {
    "type": "object",
    "properties": {
      "path":       {"type": "string",  "description": "工作区相对路径"},
      "offset":     {"type": "integer", "minimum": 1, "default": 1, "description": "起始行，1-based（沿用现有语义，禁止改成 0-based）"},
      "limit":      {"type": "integer", "minimum": 1, "maximum": 2000, "default": 2000, "description": "最多读取行数"},
      "show_line_numbers": {"type": "boolean", "default": false, "description": "是否在每行前加行号"},
      "encoding":   {"type": "string",  "default": "utf-8", "description": "首选文本编码"},
      "detect_binary": {"type": "boolean", "default": true, "description": "是否探测二进制并拒绝"}
    },
    "required": ["path"],
    "additionalProperties": false
  }
}
```

新增字段清单：

| 字段 | 类型 | 默认 | 行为 |
|------|------|------|------|
| `show_line_numbers` | bool | `false` | `true` 时每行前缀 `{n:>6}\t`，行号基于文件绝对行号 |
| `encoding` | str | `"utf-8"` | 首选编码；默认值走 6.1.1 判定表；显式指定非 utf-8 时直接严格解码 |
| `detect_binary` | bool | `true` | 读取前 8KB，含 `\x00` → `BINARY`；`false` 时跳过探测 |

新增返回字段：

| 字段 | 类型 | 出现条件 |
|------|------|----------|
| `ok` | bool | 始终 |
| `encoding` | str | 始终（回显实际使用的编码） |
| `has_more` | bool | 始终（`offset - 1 + line_count < total_lines`） |
| `next_offset` | int \| null | 始终；`has_more` 为真时等于 `offset + line_count`，否则 `null` |
| `truncation` | object | 被 200 行 / 4000 token 规则截断时 |
| `warnings` | list[str] | 有警告时（如编码回退到 gb18030） |

向后兼容边界（写死）：
- 不传新参数时，`offset=1`、`limit=2000`、`show_line_numbers=false`、`encoding="utf-8"`、`detect_binary=true`。
- 返回字段是旧字段的超集：旧字段 `{path, content, line_start, line_count, total_lines, truncated}` 一个不少、一个不改名、类型不变；新增 `ok`、`encoding`、`has_more`、`next_offset`。
- `content` 字符串必须与改造前逐字节一致（UTF-8 文件、不含行号、不追加截断标注）。
- `truncated` 语义不变：`offset - 1 + limit < total_lines`。
- 200 行 / 4000 token 规则只在显式传参或内容确实超过上限时生效；默认 `limit=2000` 的旧调用路径不套用 200 行规则，以保证兼容。
- `has_more` 与 `truncated` 可能不一致：`truncated` 只看 `limit`，`has_more` 看实际返回行数。两者都保留，语义分开。

### 6.2 `list_dir`（新增）

```jsonc
{
  "name": "list_dir",
  "input_schema": {
    "type": "object",
    "properties": {
      "path":            {"type": "string",  "default": ".", "description": "工作区相对目录"},
      "include_hidden":  {"type": "boolean", "default": false, "description": "是否包含点文件"},
      "recursive":       {"type": "boolean", "default": false, "description": "是否递归"},
      "max_depth":       {"type": "integer", "minimum": 1, "maximum": 10, "default": 3, "description": "递归深度，仅 recursive=true 时生效"},
      "max_entries":     {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500, "description": "最多返回条目数"}
    },
    "required": [],
    "additionalProperties": false
  }
}
```

返回：
```json
{
  "ok": true,
  "path": "notes",
  "entries": [
    {"name": "a.txt", "path": "notes/a.txt", "type": "file", "size": 1234, "mtime": "2026-11-17T22:15:00"}
  ],
  "count": 1,
  "truncated": false
}
```
`type` 取值：`file` / `dir` / `symlink`。排序：目录在前，再按名称。

实现补充（Phase 1 落地时确定）：
- 起点目录不存在时，`Workspace.resolve(must_be_dir=True)` 抛 `WorkspaceViolation`，经 `execute_one` 映射为 `PATH_ESCAPE`。这是现有 `Workspace` 的既有语义，不改。
- 符号链接：指向工作区外的直接跳过并记 warning；指向工作区内的按 `lstat` 记为 `symlink`，不跟随。
- 递归时 `max_depth` 从起点算起，起点本身为第 1 层。
- 达到 `max_entries` 时 `truncated=true`，`truncation.reason` 写明上限。

### 6.3 `glob_files`（新增）

```jsonc
{
  "name": "glob_files",
  "input_schema": {
    "type": "object",
    "properties": {
      "pattern":     {"type": "string", "description": "glob 模式，相对工作区，如 **/*.py"},
      "path":        {"type": "string", "default": ".", "description": "搜索起点目录"},
      "max_results": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500},
      "include_dirs": {"type": "boolean", "default": false}
    },
    "required": ["pattern"],
    "additionalProperties": false
  }
}
```

返回：
```json
{"ok": true, "pattern": "**/*.py", "files": ["a.py"], "count": 1, "truncated": false}
```
`files` 为工作区相对 POSIX 路径，按路径排序。模式非法 → `BAD_PATTERN`。

实现约束：用 `Path(root).glob(pattern)`，禁止 `glob.glob(pattern, root_dir=...)`。后者在 Windows 上返回带反斜杠的路径且以 `**` 开头时会输出绝对路径（已实测），会破坏“相对 POSIX 路径”约定。遍历时对每个结果 `resolve()` 后做包含校验，逃逸的跳过并记 warning。

实现补充（Phase 1 落地时确定）：
- `pattern` 为空 → `BAD_PATTERN`；`Path.glob` 抛 `ValueError` / `NotImplementedError` / `OSError` → `BAD_PATTERN`。
- `include_dirs=false` 时过滤掉目录；`include_dirs=true` 时目录也返回。
- 达到 `max_results` 时 `truncated=true`，`truncation.reason` 写明上限。

### 6.4 `grep_search`（新增）

```jsonc
{
  "name": "grep_search",
  "input_schema": {
    "type": "object",
    "properties": {
      "pattern":       {"type": "string",  "description": "正则表达式（ripgrep 语法）"},
      "path":          {"type": "string",  "default": ".", "description": "搜索起点"},
      "glob":          {"type": "string",  "description": "文件过滤，如 *.py"},
      "case_sensitive": {"type": "boolean", "default": false},
      "max_results":   {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
      "context_lines": {"type": "integer", "minimum": 0, "maximum": 10, "default": 0},
      "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 120, "default": 30}
    },
    "required": ["pattern"],
    "additionalProperties": false
  }
}
```

返回：
```json
{
  "ok": true,
  "backend": "rg",
  "matches": [
    {"path": "a.py", "line": 12, "text": "def foo():"}
  ],
  "count": 1,
  "truncated": false,
  "search_complete": true
}
```
`backend` 取值：`"rg"` 或 `"python-fallback"`。

`truncated` 与 `search_complete` 分工（不得混用）：
- `truncated`：只表示“匹配结果超过 `max_results` 或输出超过 200 行 / 4000 token，没显示全”。搜索本身是完整的。
- `search_complete`：只表示“搜索范围是否覆盖了全部应搜文件”。`backend="rg"` 且正常退出时为 `true`；`backend="python-fallback"` 且未达扫描上限时为 `true`；fallback 达到 20000 文件或 30 秒上限、或因 `PermissionError` 跳过目录时为 `false`。
- 禁止用 `truncated` 表达搜索不全，也禁止用 `search_complete` 表达输出被裁。

rg 路径实现：`rg --json`（或 `--vimgrep`）子进程，`cwd` 为沙箱根，`--no-config`，显式 `--glob '!**/.git/**'`。退出码 1（无匹配）视为成功且 `count=0`；退出码 2 → `BAD_PATTERN`；`FileNotFoundError` → 转入 python-fallback；超时 → `TIMEOUT`。

rg 定位顺序见 4.1b：PATH → `CORTEXIA_RG_PATH` → python-fallback。

python-fallback 规则（写死）：
- 触发条件：rg 不可用。此时返回 `backend="python-fallback"`，`warnings` 追加 `未找到 ripgrep，已使用 python-fallback，结果可能不完整且较慢。`
- 必须真递归：用 `os.scandir()` 逐层下钻，禁止 `os.walk` 全量扫描（`os.walk` 无法在进入目录前剪枝）。
- 必须遵守 `.gitignore` 子集并剪枝：读取沙箱根及各级目录的 `.gitignore`，只支持以下语法——空行与 `#` 注释、`!` 取反、`/` 锚定、尾部 `/` 仅匹配目录、`*` / `?` / `**` 通配。命中忽略规则时，目录在 `scandir` 阶段直接跳过，不进入。不支持嵌套 gitignore 的优先级合并（以最近一层的规则为准）。
- 固定剪枝：`.git`、`node_modules`、`__pycache__`、`.venv`、`venv`、`dist`、`build`、`.next` 一律跳过。
- 二进制跳过：文件前 8KB 含 `\x00` 直接跳过，不记 warning。
- 性能边界：单次检索最多访问 20000 个文件或 30 秒（取先到者），超限时 `search_complete=false`（不是 `truncated`），`warnings` 追加 `fallback 达到扫描上限（{files} 文件 / {seconds} 秒），部分文件未被搜索，结果可能不完整`。
- `PermissionError` 跳过目录时同样 `search_complete=false`，`warnings` 追加 `跳过 {n} 个无权限目录`。
- 正则：`re.compile(pattern)` 失败 → `BAD_PATTERN`。逐行匹配，`text` 字段按第 5 节第 9 条做单行截断。

rg 后端实现补充（Phase 1 落地时确定）：
- 参数形式：`[rg, "--json", "--no-config", "--no-messages", "--max-count=N", "--glob", "!**/.git/**", ("--glob", glob), ("--ignore-case"), "--regexp", pattern, "--", start]`，`shell=False`。
- `pattern` 永远作为单个 argv 元素传入，不经 shell。这是硬约束。
- Windows 上若 `rg` 实际是 `.cmd` / `.bat`（如测试替身），`subprocess` 的 list 形式会被 cmd.exe 重新分词，`&` 等会被拆开。此时改用 `subprocess.list2cmdline(argv)` + `shell=True`，实测 pattern 原样到达。真实 rg 是 `.exe`，走 `shell=False`。
- rg 返回的相对路径先拼工作区根再 `relative_to`，否则相对路径会被解析到进程 cwd 导致误判。
- `--max-count=N` 是每文件上限，总上限仍由 `max_results` 在解析阶段截断。

### 6.5 `apply_patch`（OpenCode 补丁语言，旧参数兼容）

主模式（模型默认使用）：`patchText` 承载 OpenCode 的补丁语言，一次调用可增删改多个文件。

```jsonc
{
  "name": "apply_patch",
  "input_schema": {
    "type": "object",
    "properties": {
      "patchText":   {"type": "string", "description": "The full patch text describing add, update, and delete operations"},
      "path":        {"type": "string", "description": "Legacy single-file mode: workspace-relative file path"},
      "old_text":    {"type": "string", "description": "Legacy single-file mode: exact text to replace"},
      "new_text":    {"type": "string", "description": "Legacy single-file mode: replacement text"},
      "replace_all": {"type": "boolean", "description": "Legacy single-file mode: replace every match"}
    },
    "required": [],
    "additionalProperties": false
  }
}
```

补丁语言（与 OpenCode `util/patch.ts` 逐条对齐）：

```
*** Begin Patch
*** Add File: <path>         每行必须是 + 开头
*** Delete File: <path>      后面不能跟正文行
*** Update File: <path>      [*** Move to: <path>]  [@@ 上下文]  change+  [*** End of File]
*** End Patch
```

严格校验规则（任一不满足即 `BAD_PATCH`，整批不落盘）：
- 首行必须是 `*** Begin Patch`，末行必须是 `*** End Patch`（允许前后空白，允许 `cat <<EOF` 包裹）。
- 只允许 Add / Delete / Update 三种头部；其他 `*** Xxx File:` 头部报 `Invalid hunk at line N`。
- Add 的每一行必须以 `+` 开头；Delete 后面紧跟非边界行即报错。
- Update 的每一行必须以 ` `（上下文）、`+`（新增）、`-`（删除）开头；空行视为上下文空行。
- `@@` 或 `@@ 文本` 作为上下文锚点；空 hunk、连续 `@@` 报错。
- `*** Move to:` 目标不能为空；`*** End of File` 只能出现在非空 hunk 之后。
- 空补丁（只有 Begin/End）报 `patch rejected: empty patch`。

应用规则：
- 第一阶段全部 hunk 在内存中校验、派生新内容；任何一步失败都不写盘。
- 匹配按 OpenCode 的四级宽松度：精确 → 去行尾空白 → 去首尾空白 → 引号/破折号/空格归一化。
- 找不到上下文报 `Failed to find expected lines in <path>:\n<old lines>`。
- Add 目标已存在时直接覆盖（与 OpenCode 一致）；父目录自动创建。
- Update 可带 `*** Move to:` 移动文件；同一文件可连续多个 Update，后者基于前者结果。
- 文件带 UTF-8 BOM 时保留 BOM；文件是 CRLF 时按 LF 匹配、写回仍为 CRLF。
- 所有路径走 `Workspace.resolve(for_write=True)`，`..` 穿越和绝对路径报 `PATH_ESCAPE`。
- 单次补丁 ≤ 1 MiB、≤ 200 个文件操作；单个文件写入 ≤ `MAX_WRITE_BYTES`。
- 写前走 `ToolPermission.check("apply_patch", "<文件列表>", {...})`；`readonly` 拒绝，`ask` 审批，`auto` 免审批。

成功返回：

```json
{
  "ok": true,
  "summary": "Success. Updated the following files:\nA nested/new.txt\nM update.txt\nD remove.txt",
  "files": [
    {"file": "nested/new.txt", "status": "added", "additions": 1, "deletions": 0, "patch": ""},
    {"file": "update.txt", "status": "modified", "additions": 1, "deletions": 1, "patch": ""}
  ],
  "additions": 2,
  "deletions": 1
}
```

- `summary` 第一行固定为 `Success. Updated the following files:`，随后每行 `A/M/D <path>`，与 OpenCode 一致。
- `additions` / `deletions` 按写入前后的行数计算（删除文件时 `deletions` 为原文件行数）。
- 失败返回 `{"ok": false, "error_code": "BAD_PATCH|ENCODING|TOO_LARGE|INTERNAL|PATH_ESCAPE", "error": "..."}`，不带 `files`。

旧参数兼容（`path` + `old_text` + `new_text` + `replace_all`）：
- 参数里没有 `patchText` 且出现 `old_text` / `new_text` 时走旧语义：唯一匹配、`replace_all`、CRLF 保留。
- 返回旧结构 `{ok, path, replacements, bytes, changes{line_start, line_end, lines_added, lines_removed, lines_changed, regions}}`。
- 错误码沿用 `BAD_PATTERN` / `NOT_FOUND` / `AMBIGUOUS` / `ENCODING` / `TOO_LARGE` / `INTERNAL`。
- 旧语义等价于 `*** Update File` 单文件补丁，新代码只保留这一条兼容路径，不再扩展。

### 6.6 `write_file`（不变）

签名与返回保持现状。仅补充：内容超限 → `error_code="TOO_LARGE"`；已存在未覆盖 → `error_code="EXISTS"`。字段集合不变。

### 6.7 `execute_command`（改造：会话 PWD 状态层）

现状问题：每次调用都从 `ctx.workspace.resolve(".")` 重新推导 cwd，没有会话状态。`cd notes && ls` 之后的下一条命令又回到工作区根，模型无法连续操作。

改造：在 `WorkspaceToolContext` 上增加会话级状态 `self.cwd: Path`，初始为 `workspace.root`。

签名新增一个可选参数：

```jsonc
"cwd": {
  "type": "string",
  "description": "工作区相对工作目录。不传时沿用本会话上一条命令结束时的 PWD；会话首条命令不传时为工作区根目录"
}
```

行为规则：
1. 显式传 `cwd`：完全沿用现状——`resolve(cwd, must_exist=True, must_be_dir=True)`，执行结束后把 `ctx.cwd` 更新为该目录。这是向后兼容边界：显式传 `cwd` 的旧调用，其解析、校验、返回的 `cwd` 字段、权限检查参数全部与改造前一致。
2. 不传 `cwd`：使用 `ctx.cwd`（会话状态），不再从 `.` 推导。
3. 命令结束后，从 bash 侧取回最终 PWD 并写回 `ctx.cwd`，见第 10 节。
4. 取回的 PWD 若不在沙箱内 → 不更新 `ctx.cwd`，保留旧值，并且必须返回 `warnings: ["命令结束目录 {pwd} 不在工作区内，cwd 未切换，仍为 {old_cwd}"]`。这条 warning 是强制的，模型据此知道下一条命令仍在旧目录，不得假设已切换。
5. 取回的 PWD 格式异常（非绝对路径、空、无法 `normcase` 归一）→ `error_code="INTERNAL"`，`error` 写明原始 PWD 字符串。禁止静默沿用旧 cwd，禁止猜测（见 9.3）。
6. PWD 标记行缺失 → 不更新 `ctx.cwd`，必须返回 `warnings: ["未能获取命令结束目录，cwd 保持为 {old_cwd}"]`。
7. `ctx.cwd` 只在单个 `WorkspaceToolContext` 生命周期内有效，即单次 `execute_workspace_task` 调用。跨请求不持久化。

实现补充（Phase 1 落地时确定）：
- 返回字段集合仍为 `{stdout, stderr, exit_code, cwd}`，新增 `warnings`（有值时）。`cwd` 字段回显本次命令实际使用的目录（相对工作区 POSIX 路径）。
- 超时返回 `ok=false` + `error_code="TIMEOUT"`，并带已捕获的部分 `stdout` / `stderr` / `cwd` / `warnings`。
- 找不到 bash → `ok=false` + `error_code="SHELL_MISSING"`。
- `cd ..` 这类命令仍由 `command_risk` 的 `_CD_OUTSIDE_RE` 直接 deny（`PermissionDenied`），不会走到 PWD 回写。
- 实测：`cd /c/Windows`、`pushd /c/Windows`、`cd $(cygpath -u 'C:/Windows')` 三种写法都被 `command_risk` 拦截（`_CD_OUTSIDE_RE` 或 `_OUTSIDE_PATH_RE`），无法通过 `execute_command` 构造出“PWD 出沙箱”的场景。因此第 4 条 warning 分支在当前拦截规则下是防御性代码，保留但不作为主要路径；若将来放宽拦截规则，该分支必须仍然生效。
- `exit N` 会跳过 PWD 回写，触发第 6 条 warning（实测 `exit 3` → `exit_code=3` + warning）。

返回字段不变：`{stdout, stderr, exit_code, cwd}`。`cwd` 字段回显的是本次命令实际使用的目录（相对工作区 POSIX 路径）。新增 `warnings`（有值时）。

---

## 7. 超时与上限汇总

| 项 | 值 | 位置 |
|----|-----|------|
| `read_file` 单文件上限 | 2 MiB | `MAX_READ_BYTES` |
| `write_file` / `apply_patch` 单次写入上限 | 2 MiB | `MAX_WRITE_BYTES` |
| `execute_command` 默认超时 | 60 s | `DEFAULT_TIMEOUT_SECONDS` |
| `execute_command` 最大超时 | 300 s | `MAX_TIMEOUT_SECONDS` |
| `grep_search` 默认/最大超时 | 30 s / 120 s | 工具参数 |
| 文本输出行数上限 | 200 行 | 第 5 节 |
| 文本输出 token 上限 | 4000 token（≈12000 字符） | 第 5 节 |
| `execute_command` stdout/stderr 字符上限 | 8000 / 4000 | `MAX_OUTPUT_CHARS` / `MAX_ERROR_CHARS` |
| 单行字符上限 | 2000 字符 | 第 5 节第 9 条 |
| python-fallback 扫描上限 | 20000 文件 / 30 s | 6.4 |

---

## 8. 测试契约

- 框架：零第三方依赖。测试风格写死为 `assert` + `if __name__ == "__main__"`，用 `python -I` 单跑。禁止引入 pytest（不写 `conftest.py`、不加 `pytest` 到任何依赖清单、不用 `pytest.raises` / fixture）。现有测试函数签名带 `tmp_path` 只是历史遗留，新用例不要依赖它。
- 统一入口：`tests/run_all.py`（Phase 1 新增）。CI 必须用这个入口，禁止使用 `python -m unittest discover`。
  - 用法：`python -I tests/run_all.py`
  - 输出格式：`通过 N / 失败 M / 共 T`，任一失败 `sys.exit(1)`，全部通过 `sys.exit(0)`。
  - 枚举方式：显式列表，不靠 glob 猜。列表写死在 `run_all.py` 顶部：
    ```python
    TEST_FILES = [
        "tests/test_workspace_tools.py",
        "tests/test_router.py",
        "tests/test_memory_policy.py",
        "tests/test_chain.py",
        "tests/test_session_extract.py",
        "tests/test_smoke.py",
    ]
    ```
  - 执行方式：每个文件用 `subprocess.run([sys.executable, "-I", path])` 子进程跑，捕获退出码与输出；退出码非 0 记为失败并打印该文件的完整输出。新增测试文件必须手动加进 `TEST_FILES`，这是有意的：避免误把临时脚本当测试。
  - 单个测试文件内部若自行打印 `[OK]` / `[FAIL]`，`run_all.py` 只认进程退出码，不解析文本。
- `tests/__init__.py`：建议补一个空文件，让 `tests` 成为包。补 `__init__.py` 不得改动任何现有测试文件的逻辑。即使补了，`python -m unittest discover` 仍会跑 0 个测试（函数不是 `TestCase`），所以 discover 不是有效入口，CI 一律走 `run_all.py`。
- Phase 1 起每个新工具都要在 `tests/test_workspace_tools.py` 增加用例，覆盖：成功路径、每个错误码至少一次、截断规则、单行超长截断、6.1.1 的 E1–E5 编码用例、符号链接逃逸（Windows 上无法创建符号链接时跳过并打印 SKIP）、第 4.5 节 S1–S5 大小写/8.3 用例、`execute_command` 会话 PWD 状态层（连续 `cd` 后不传 cwd 沿用上次目录；显式传 cwd 行为不变；PWD 出沙箱时返回强制 warning 且 `ctx.cwd` 不变；PWD 标记缺失时返回 warning）。
- 额外必须覆盖：`grep_search` 的 `truncated` 与 `search_complete` 四种组合（都真 / 都假 / 只 truncated / 只 search_complete），确认两者互不推导；`apply_patch` 的 `changes` 字段（单处替换、`replace_all` 多处替换、删行 `new_text=""`、增行），并断言 `changes` 出现在 `ctx.results` 里。
- 所有测试写入 `tempfile.TemporaryDirectory()`，不得触碰真实 `workspace/` 和 `.cortexia/`。

---

## 9. 平台差异（Windows + mingw64）

当前环境：Windows 11，shell 为 Git Bash（mingw64），`bash` 版本 `5.3.9(1)-release (x86_64-pc-cygwin)`。契约不得默认 Linux 语义。

### 9.1 进程树清理
- 禁止使用 `os.killpg` / `os.setsid`。`os.killpg` 在 Windows 上根本不存在，`os.setsid` 也不可用，写进契约即为错误。
- 方案：`subprocess.Popen(command, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, ...)` 启动，超时时执行
  ```
  taskkill /F /T /PID <pid>
  ```
  `/T` 杀整棵进程树，`/F` 强制。`taskkill` 绝对路径 `C:\Windows\System32\taskkill.exe`（已实测存在）。
- 超时后先 `taskkill`，再 `proc.wait(timeout=5)`；仍不退出则记 warning，不阻塞。
- 验证孙进程也被杀的方法（Phase 1 测试用例必须包含）：
  1. 启动 `bash -c "sleep 60 & sleep 60 & wait"`，拿到 `pid`。
  2. 用 `wmic process where "ParentProcessId=<pid>" get ProcessId` 或 `tasklist /FI "PID eq <child_pid>"` 记录子进程 PID。
  3. 触发超时，等待 `taskkill` 返回。
  4. 再次 `tasklist /FI "PID eq <child_pid>"`，输出必须是 `INFO: No tasks are running which match the specified criteria.`（中文系统为“信息: 没有运行的任务匹配指定标准。”）。
  5. 若 `wmic` 不可用（新版 Windows 已移除），改用 PowerShell `Get-CimInstance Win32_Process -Filter "ParentProcessId=<pid>"`。

### 9.2 shell 选择
- 禁止依赖 `subprocess.run(shell=True)` 默认的 `cmd.exe`。`shell=True` 在 Windows 上走 `COMSPEC`，行为不可控。
- 显式使用 Git Bash：
  - 可执行文件：`C:\Program Files\Git\bin\bash.exe`（已实测存在，`--version` 输出 `GNU bash, version 5.3.9(1)-release (x86_64-pc-cygwin)`）。
  - 调用形式：`[bash_exe, "-c", command]`，`shell=False`。
  - 定位顺序：环境变量 `CORTEXIA_BASH_PATH` → `C:\Program Files\Git\bin\bash.exe` → `shutil.which("bash")`。全部失败 → `error_code="SHELL_MISSING"`（新增错误码），文案 `未找到 bash。请安装 Git for Windows 或设置 CORTEXIA_BASH_PATH。`
- 环境变量：保留现有 `PYTHONIOENCODING` / `PYTHONUTF8` / `CORTEXIA_WORKSPACE`。
- `MSYS_NO_PATHCONV` 实测结论：对 `echo $PWD`、`ls /d/...`、`ls "D:\..."` 均无影响（见 9.3 实测输出），不写进契约，不设置。原“另加 `MSYS_NO_PATHCONV=1`”的说法删除。
- 关键：启动 bash 前必须从环境变量里删除 `PWD`。实测表明，若父进程环境里有 `PWD`（Git Bash 本身就会导出），bash 会原样继承，`$PWD` 变成 `<项目根>\workspace`（反斜杠 Windows 形式）；删除 `PWD` 后，`$PWD` 稳定为 `/<盘符>/<项目根>/workspace`（POSIX 形式）。契约按“删除 PWD”执行，保证 9.3 的格式结论成立。
- 兼容性说明：`shell=True` 改为 `bash -c` 会改变部分命令的解释（如 `dir`、`type` 在 bash 下不存在）。这是有意的契约变更，Phase 1 需在测试里覆盖 `dir` 类命令的失败路径，并在 `execute_command` 的 description 里提示使用 bash 语法。
- 实测补充（Phase 1）：`bash` 定位顺序实际实现为 `CORTEXIA_BASH_PATH` → `C:\Program Files\Git\bin\bash.exe` → `C:\Program Files (x86)\Git\bin\bash.exe` → `shutil.which("bash")`。
- `taskkill` 实测：用 `[TASKKILL_EXE, "/F", "/T", "/PID", pid]` 直接调用（不经 `cmd`）可以杀掉整棵进程树，孙进程事后 `tasklist` 返回“没有运行的任务匹配指定标准”。

### 9.3 路径风格：实测结论与唯一方案

实测矩阵（Python 3.12.5 直接调 `C:\Program Files\Git\bin\bash.exe`，原始输出见本轮汇报）：

| 序号 | 条件 | `$PWD` 输出 |
|------|------|-------------|
| M1 | `bash -c 'echo $PWD'`，cwd=`<项目根>`，继承父进程 `PWD` | `<盘符>:/<项目根>` |
| M2 | `bash -lc 'echo $PWD'`，同上 | `<盘符>:/<项目根>` |
| M3 | M1 + `MSYS_NO_PATHCONV=1` | `<盘符>:/<项目根>` |
| M4 | M2 + `MSYS_NO_PATHCONV=1` | `<盘符>:/<项目根>` |
| M5 | cwd 参数传 `/<盘符>/<项目根>` | `NotADirectoryError [WinError 267]`，Python 侧直接失败 |
| M6 | 删除环境变量 `PWD` 后 `bash -c 'echo $PWD'` | `/<盘符>/<项目根>` |
| M7 | 删除 `PWD` 后 `bash -lc 'echo $PWD'` | `/<盘符>/<项目根>` |
| M8 | 删除 `PWD`，`cd notes && echo $PWD` | `/<盘符>/<项目根>/workspace/notes` |
| M9 | 继承 `PWD=D:\...\workspace`，`cd notes && echo $PWD` | `/<盘符>/<项目根>/workspace/notes`（`cd` 后 bash 重算） |
| M10 | `pwd -W`（任意条件） | `<盘符>:/<项目根>` |
| M11 | `cygpath -w "$PWD"` | `<盘符>:\<项目根>` |
| M12 | `cygpath -w garbage` / `cygpath -w relative/path` | `garbage` / `relative\path`，退出码 0（不校验合法性） |
| M13 | `cygpath -w /nonexistent/x` | `C:\Program Files\Git\nonexistent\x`，退出码 0（把不存在的 POSIX 路径映射到 Git 安装目录，危险） |

结论：`$PWD` 的格式取决于是否继承 `PWD` 环境变量，两种都可能出现。因此不能选“零转换”，也不能选“总是转换”。唯一方案：

1. 启动 bash 时删除 `PWD` 环境变量（9.2）。
2. 命令包装里不读 `$PWD`，直接读 `pwd -W`（M10 证明它永远输出 Windows 格式 `D:/...`，且不受 `PWD` 继承影响）。
3. Python 侧零路径转换，只做 `os.path.normcase(os.path.normpath(pwd_w))` 归一（`D:/x` → `D:\x`）。
4. 不使用 `cygpath`（M12 / M13 证明它不校验合法性，会把垃圾输入或越界路径静默映射成合法 Windows 路径）。
5. 归一后若不是绝对路径（`os.path.isabs` 为假）或为空 → `error_code="INTERNAL"`，`error` 附原始 `pwd -W` 输出。禁止静默沿用旧 cwd，禁止猜测。
6. 归一后走 `Workspace.resolve()` 做沙箱校验（第 4.2 节），不在沙箱内按 6.7 第 4 条处理。

`CWD_CONVERT` 错误码在选定方案下无触发场景，已从第 3 节删除。原“cygpath 优先 + Python 自实现兜底”的两套并存方案作废。

### 9.4 编码与换行
- Windows 控制台默认 GBK（cp936）。子进程输出统一按 `encoding="utf-8", errors="replace"` 解码，并设置 `PYTHONIOENCODING=utf-8`，沿用现状。
- 读写文件一律 `newline=""` 语义：`read_file` 用 `splitlines()`（现状），`write_file` 用 `write_text(..., newline="")` 保留原始 `\r\n`，禁止自动转换换行符。

---

## 10. 会话状态层（execute_command PWD）

状态载体：`WorkspaceToolContext.cwd: Path`，构造时初始化为 `workspace.root`。

命令包装方式：每条命令在执行前注入 PWD 回写，执行后读取：

```bash
cd -- "<cwd_posix>" && { <user_command> ; } ; __rc=$? ; printf '\n__CORTEXIA_PWD__%s\n' "$(pwd -W)" ; exit $__rc
```

- `<cwd_posix>` 由 `ctx.cwd` 经 Python 反向转换 `D:\x` → `/d/x` 得到（仅用于 `cd` 参数，不用于回读）。
- 回读用 `pwd -W`，不读 `$PWD`（见 9.3）。
- 从 stdout 末尾剥离 `__CORTEXIA_PWD__` 标记行，该行不进入返回给模型的 `stdout`。
- 若命令自身 `exit` 或 `exec` 导致标记行缺失：不更新 `ctx.cwd`，必须返回 `warnings: ["未能获取命令结束目录，cwd 保持为 {old_cwd}"]`。
- 若标记行存在但 `pwd -W` 输出不是绝对路径或为空：`INTERNAL`，见 9.3 第 5 条。
- 若归一后不在沙箱内：不更新 `ctx.cwd`，必须返回 `warnings: ["命令结束目录 {pwd} 不在工作区内，cwd 未切换，仍为 {old_cwd}"]`，见 6.7 第 4 条。
- 超时路径：`taskkill` 后没有标记行，`ctx.cwd` 保持不变，返回对应 warning。

向后兼容边界（再强调一次）：显式传 `cwd` 的调用，执行前 `cd` 到该目录、返回的 `cwd` 字段为该目录，与改造前一致；唯一可见差异是 stdout 里不再包含标记行（改造前也不包含），以及多了一个可选 `warnings` 字段。

实现补充（Phase 1 落地时确定）：
- 包装脚本实际为：`cd -- "<posix>" && { <command> ; } ; __rc=$? ; printf "\n__CORTEXIA_PWD__%s\n" "$(pwd -W)" ; exit $__rc`。
- 启动 bash 时 `env` 里删除 `PWD`，避免继承父进程的 Windows 风格 `PWD`。
- `Popen` 用 `CREATE_NEW_PROCESS_GROUP`，超时后用 `taskkill /F /T /PID` 杀整棵树，再 `communicate(timeout=5)` 收尾。
- 标记行用 `rfind` 定位（命令自身输出里若出现同名字符串，取最后一个）。
- `exit N` 会跳过标记行，触发“未能获取命令结束目录”warning（实测 `exit 3` → `exit_code=3`）。
- 显式传 `cwd` 时执行完仍会把 `ctx.cwd` 更新为命令结束目录，与不传 `cwd` 的差异只在起始目录。

---

## 11. 工具调用：模型原生 Function Calling

已废弃（本次重构移除）：
- `detect_tool_request()` 关键词识别（查看/读取/修改/列出/搜索/执行……）。
- `router.route_explicit()` 里的 `WORKSPACE_TOOL` 关键词分支。
- `execute_workspace_task()` / `_PLANNING_PROMPT` / `_extract_steps()` / `_fallback_steps()` 两段式“先规划 JSON 再执行”。
- `cortexia_intent._ACTION_PATTERNS` 全部行动类关键词。

现行流程（`cortexia_api._process_chat`）：

1. `route_explicit()` 只做宏观判断：显式 shell/command 模式、用户画像、寒暄、回忆、主题命中，其余下沉 `DEFAULT_CHAT`。
2. `capability_for(route, tool_mode)` 按 `tool_mode` 给出工具组，`tools_for_bundle()` 转成 JSON Schema。
3. `cortexia-ai.py` 的 `run_tool_loop()` 把 `tools` 直接传给模型：
   - Anthropic 协议：`tools: [{name, description, input_schema}]`，解析 `tool_use` 块。
   - OpenAI 兼容协议：`tools: [{type: "function", function: {...}}]`，解析 `tool_calls`。
   - 最多 6 步；每步执行后把结果作为 `tool_result` 回灌；步数用尽再请求一次要求直接作答。
4. 工具执行统一走 `WorkspaceToolContext.execute_one()`：权限审批（`ToolPermission`）和路径校验（`Workspace.resolve`）都在这一层。

已验证：讯飞 `spark-x2.5-4b`（Anthropic 协议）原生支持 `tools` 与 `tool_result` 回灌。

安全兜底不变：
- `ask` 模式下 `write_file` / `apply_patch` / `execute_command` 触发前端审批弹窗（`BrokerApprover`）。
- 路径越界由 `Workspace.resolve()` 拒绝，返回 `PATH_ESCAPE`。
- 无法静态分析的命令由 shell 扫描器拒绝。

---

## 附录 A：注册入口

- 工具 schema 列表：`cortexia_workspace_tools.py` `WORKSPACE_TOOLS`
- 函数注册表：`cortexia_workspace_tools.py` 末尾 `WORKSPACE_TOOL_FUNCTIONS.update({...})`，当前注册 7 个：`read_file` / `write_file` / `execute_command` / `grep_search` / `list_dir` / `glob_files` / `apply_patch`
- 执行入口：`WorkspaceToolContext.execute_one()`
- 规划器白名单：`_extract_steps()`（只接受注册表里的工具）
- 模式白名单：`router.py` `capability_for()`，readonly 为 4 个只读工具，ask/auto 为 7 个
- 权限层：`cortexia_permissions.py` `ToolPermission.check()`，`READ_ONLY_ACTIONS = ("read_file", "list_dir", "glob_files", "grep_search")`
- 调用方：`cortexia_api.py` `execute_workspace_task(...)`
- `allow_tools` 退化路径：`cortexia_api.py:355`（`_process_chat`）与 `cortexia_api.py:551`（HTTP 入口），两处逻辑相同
- Git Bash：`C:\Program Files\Git\bin\bash.exe`；taskkill：`C:\Windows\System32\taskkill.exe`（均已实测存在）。cygpath 存在但不使用（见 9.3）。

## 附录 B：改造前真实契约（代码摘录）

```python
def tool_read_file(args: dict, ctx: WorkspaceToolContext) -> dict:
    path = args.get("path")
    target = ctx.workspace.resolve(path, must_exist=True)
    relative = ctx.workspace.relative(target)

    size = target.stat().st_size
    if size > MAX_READ_BYTES:
        return {
            "error": f"文件过大（{size} 字节），上限 {MAX_READ_BYTES} 字节"
        }

    ctx.permission.check(
        "read_file",
        relative,
        {"path": relative, "size": size},
    )

    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return {"error": f"读取失败: {exc}"}

    lines = text.splitlines()
    offset = max(1, _as_int(args.get("offset"), 1) or 1)
    limit = _as_int(args.get("limit"), 2000) or 2000
    limit = max(1, min(limit, 2000))

    selected = lines[offset - 1 : offset - 1 + limit]
    return {
        "path": relative,
        "content": "\n".join(selected),
        "line_start": offset,
        "line_count": len(selected),
        "total_lines": len(lines),
        "truncated": offset - 1 + limit < len(lines),
    }
```

```python
def tool_write_file(args: dict, ctx: WorkspaceToolContext) -> dict:
    path = args.get("path")
    content = args.get("content")
    if not isinstance(content, str):
        return {"error": "content 必须是字符串"}

    encoded = content.encode("utf-8")
    if len(encoded) > MAX_WRITE_BYTES:
        return {"error": f"写入内容过大，上限 {MAX_WRITE_BYTES} 字节"}

    target = ctx.workspace.resolve(path, for_write=True)
    relative = ctx.workspace.relative(target)
    exists = target.exists()
    overwrite = args.get("overwrite") is True

    if exists and not overwrite:
        return {
            "error": f"文件已存在：{relative}。如需覆盖，请设置 overwrite=true"
        }

    ctx.permission.check(
        "write_file",
        relative,
        {
            "path": relative,
            "bytes": len(encoded),
            "overwrite": exists,
            "preview": content[:500],
        },
    )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except Exception as exc:
        return {"error": f"写入失败: {exc}"}

    return {"success": True, "path": relative, "bytes": len(encoded)}
```

```python
def tool_execute_command(args: dict, ctx: WorkspaceToolContext) -> dict:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return {"error": "command 不能为空"}

    cwd_arg = args.get("cwd") or "."
    cwd = ctx.workspace.resolve(cwd_arg, must_exist=True, must_be_dir=True)
    cwd_relative = ctx.workspace.relative(cwd)

    timeout = _as_int(args.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS)
    timeout = max(1, min(timeout or DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS))

    risk, reason = command_risk(command, ctx.workspace)
    if risk == "deny":
        raise PermissionDenied(f"危险命令已拦截：{reason}")

    ctx.permission.check(
        "execute_command",
        command,
        {
            "command": command,
            "cwd": cwd_relative,
            "timeout_seconds": timeout,
            "risk": risk,
            "risk_reason": reason,
        },
        risk=risk,
    )

    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "CORTEXIA_WORKSPACE": str(ctx.workspace.root),
    }

    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "error": f"命令执行超过 {timeout} 秒，已终止",
            "stdout": (exc.stdout or "")[:MAX_OUTPUT_CHARS] if isinstance(exc.stdout, str) else "",
            "stderr": (exc.stderr or "")[:MAX_ERROR_CHARS] if isinstance(exc.stderr, str) else "",
        }

    return {
        "stdout": proc.stdout[-MAX_OUTPUT_CHARS:],
        "stderr": proc.stderr[-MAX_ERROR_CHARS:],
        "exit_code": proc.returncode,
        "cwd": cwd_relative,
    }
```

```python
    def execute_one(self, tool_name: str, tool_input: dict) -> dict:
        if (
            self.allowed_tools is not None
            and tool_name not in self.allowed_tools
        ):
            result = {
                "error": f"工具未对本次请求开放: {tool_name}",
                "denied": True,
            }
        else:
            func = WORKSPACE_TOOL_FUNCTIONS.get(tool_name)
            if func is None:
                result = {"error": f"未知工具: {tool_name}"}
            else:
                try:
                    result = func(tool_input, self)
                except PermissionDenied as exc:
                    result = {"error": str(exc), "denied": True}
                except WorkspaceViolation as exc:
                    result = {"error": str(exc), "denied": True}
                except Exception as exc:
                    result = {"error": f"{tool_name} 执行失败: {exc}"}

        self.results.append({"tool": tool_name, "input": tool_input, "result": result})
        if "error" in result:
            self.errors.append(f"{tool_name}: {result['error'][:300]}")
        return result
```


---

## 附录 C：与 Tool Runtime Spec v2 的字段对照（Phase 3）

工作区 7 工具（`read_file` / `list_dir` / `glob_files` / `grep_search` / `write_file` / `apply_patch` / `execute_command`）
的顶层业务字段与本文契约保持一致；框架在 `WorkspaceToolContext.execute_one` 出口统一补 `_meta`
（`spec_version=2`），不改变旧字段类型和语义。

| 本文 / 顶层字段 | v2 `_meta` 对应 | 说明 |
|---|---|---|
| `ok` | `_meta.status == "success"` / `ok` | 只有 `success`（job 的 `running`）为 true；`partial` / `timeout` / `aborted` 都置 false |
| `error_code` | `_meta.error.category` + `_meta.status` | 错误码表沿用本文，另补 `TIMEOUT` / `ABORTED` / `BUSY` / `VERIFY_FAILED` / `EXTERNAL_*` 等控制与外部类别 |
| `error` | `_meta.error.reason` / `_meta.summary` | 顶层文案仍直接给模型看；`_meta.error` 给分类与可重试性 |
| `warnings` | `_meta.warnings` | 顶层和 `_meta.warnings` 同步，旧字段保留 |
| `truncated` / `truncation` / `search_complete` | 顶层保留 | 截断语义不变，不进 `_meta` |
| — | `_meta.evidence`（`write_file` / `apply_patch`） | 写后回读证据：`kind="readback"`，含 `path`、`ok`、`bytes`、`lines`、`sha256`、`op`、`changes` |
| — | `_meta.evidence`（`execute_command`） | 进程证据：`kind="process"`，含 `exit_code`、`duration_ms`、`killed`、`killed_tree`、`timeout_seconds`、`cwd`、`command` |
| — | `_meta.artifacts` | 超大工具输出落盘时的 `{"kind":"spill","path":".spill/<session>/..."}` |
| — | `_meta.run_id` / `duration_ms` | 框架计时与 run 标识，写入账本 `.cortexia/tool_runs.jsonl` |
| `changes`（apply_patch 旧参数） | `_meta.evidence[].changes` | 顶层 `changes` 原样保留，`_meta` 内附该文件聚合的 additions / deletions / status |
| `exit_code`（execute_command） | `_meta.evidence[].exit_code` | 顶层 `exit_code` 原样保留，非零退出码仍按顶层业务字段判断；`evidence.ok` 反映是否为 0 |

资源锁：`write_file` / `apply_patch` 以及带写动作的 `execute_command` 拿 `workspace:write` 独占锁
（只读命令不拿锁）；拿不到返回 `BUSY` 并带 holder 信息。`execute_command` 超时返回
`error_code="TIMEOUT"`、`_meta.status="timeout"`，并记录是否杀过进程树；等待期间轮询 Esc / deadline。
