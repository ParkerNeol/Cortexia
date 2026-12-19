---
name: workspace-tools
description: 当需要读写工作区文件、打补丁、搜索代码或运行终端命令时使用，含路径越界、补丁失败、命令被拦截和输出被截断的排查
---

# 工作区工具使用

所有工具只能访问 Cortexia 项目根目录 `<项目根>`，路径一律用相对项目根的路径。

写入禁区：`.git`、`.env`、`.cortexia/config.json`、`.cortexia/user_preferences.yml`、`node_modules`。

只读内核（可读不可写，命令里也不能被改）：`cortexia_workspace.py`、`cortexia_workspace_tools.py`、
`cortexia_permissions.py`、`cortexia_spill.py`、`tests/`。这些是权限和路径校验本身，
用户要求改它们时直接说明做不到，不要尝试绕过。

## 找东西：先搜索再读

- `list_dir` 列目录，比 `execute_command` 跑 `ls` 快且不占权限确认
- `grep_search` 按内容搜，支持正则和 `glob` 过滤
- `glob_files` 按文件名模式搜，如 `**/*.py`

大范围搜索只要结论时，用 `subagent` 把调研丢给子代理，它只返回摘要，不把原始内容塞进上下文。

## read_file

- 大文件用 `offset` / `limit` 分页读，默认 2000 行
- 读不出来的编码问题，用 `encoding` 参数指定（gbk / gb18030 / utf-8-sig）
- 二进制文件会被拒绝，用 `execute_command` 跑合适的工具

## write_file

- **只用于新建文件**，文件已存在会失败
- 覆盖已有文件用 `apply_patch`

## apply_patch

补丁格式：

```
*** Begin Patch
*** Update File: src/app.py
@@ def greet():
-print("Hi")
+print("Hello")
*** End Patch
```

常见失败：
- 上下文行不匹配 — 先 `read_file` 看确切内容，包括缩进
- 同一段文字出现多次 — 补丁会拒绝，需要加更多上下文行
- 文件路径写错 — 路径相对工作区根

## execute_command

- 危险命令会被拦截（rm -rf、格式化磁盘等），这是设计行为
- 长命令用 `timeout_seconds` 控制，默认 60 秒，上限 300 秒
- 命令结束目录不在工作区内时，cwd 不会切换，会返回 warning
- 非零退出码不是错误，看 `exit_code` 和 `stderr`

## 输出被截断

工具结果超过预算时会落盘到 `workspace/.spill/<session>/`，上下文里只有头尾预览和路径。
需要完整内容时：

```
read_file(path=".spill/<session>/read_file-xxx.txt", offset=1, limit=2000)
```

## 权限

- `readonly` 模式只能读
- `ask` 模式写文件和命令需要你确认
- `auto` 模式工作区内自动执行，高风险命令仍要确认
- `deny` 规则任何模式都绕不过

最后校验: 2026-11-24
