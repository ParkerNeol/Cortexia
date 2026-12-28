# 持久 shell 会话 与 LSP 代码智能

两个从 Claude Code / Codex 工具清单里挑出来、Cortexia 原本没有的能力，都按零依赖实现、包成插件。

## 1. 持久交互式 shell 会话（plugins/shell-session）

核心：`cortexia_shell_session.py`。区别于一次性 `execute_command`：

| | execute_command | shell-session |
|---|---|---|
| 生命周期 | 拉起→等退出/超时→杀 | 一直挂着，跨工具调用存活 |
| 交互 | 不能中途喂 stdin | shell_write 分次写 stdin |
| 输出 | 一次性全量 | 分次读增量（游标不重复） |
| 状态 | 每条命令干净 shell | cwd/环境变量/REPL 变量/服务器运行态保留 |

形态：
- `shell_open(command="npm run dev")` 跑常驻命令；
- `shell_open(command="")` 起交互式 shell，之后 `shell_write("cd x\\n")`、`shell_write("export Y=1\\n")` 一条条喂，同一进程里状态延续。

工具：`shell_open` / `shell_write` / `shell_read` / `shell_close` / `shell_list`。

实现要点：subprocess + 管道，后台线程 `os.read` 增量读、stderr 并入 stdout；按上次读到位置切片返回；`taskkill /T /F` 杀进程树；会话内存登记、上限 8、缓冲 256KB。默认 shell 走 Git Bash（没有则 cmd）。

已知限制：管道模式没有伪终端（PTY），进度条/密码提示这类强依赖 tty 的程序会降级；要真 PTY 需另接 pywinpty（当前未引入，保持零依赖）。

## 2. LSP 代码智能（plugins/lsp）

核心：`cortexia_lsp.py`，一个轻量 LSP 客户端（stdio + JSON-RPC，Content-Length 分帧）。

工具：`lsp_status` / `lsp_diagnostics` / `lsp_definition` / `lsp_references` / `lsp_hover` / `lsp_symbols` / `lsp_stop`。

为什么有：review 子代理是纯静态读代码，靠 grep 猜；LSP 给的是真编译器/类型检查器的判断，bug 定位更准。

设计：
- 一个语言服务器按 (语言, 工作区根) 缓存一个进程，进程内复用。
- 位置对外统一 1-based line/column（同 grep / review 的 file:line），内部转 0-based。
- 语言→服务器候选：python(pylsp/pyright/basedpyright)、c/cpp(clangd)、ts/js(typescript-language-server)、rust(rust-analyzer)、go(gopls)。`lsp_status` 先看本机装了哪些。
- 找不到服务器返回明确错误 + 安装建议，不抛栈。

## 测试

```
python eval/test_shell_session.py     # 7 项：状态保留/游标/command 模式/上限/关闭
python eval/test_lsp.py               # 8 项：自带假 LSP 服务器，握手+五类查询+报错
python cortexia-ai.py tool check      # v2 元数据校验
python cortexia-ai.py plugin check    # 清单校验
```

LSP 测试用内置假服务器，不依赖本机装真实语言服务器。

最后校验: 2026-12-28
