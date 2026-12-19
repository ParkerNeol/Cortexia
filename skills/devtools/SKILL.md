---
name: devtools
description: 当用户问某个目录是什么工程、该怎么构建/测试/运行，或要求编译、跑测试、构建检查时使用，先用 project_probe 识别再用 project_check 执行
---

# 工程探针与构建/测试

`project_probe` 静态识别工程类型和可用命令；`project_check` 只执行探针识别出的标准命令。
检测逻辑在 `cortexia_project_probe.py`，插件在 `plugins/devtools/`。

## 什么时候用

- 用户说「这是什么项目」「这个目录怎么跑起来」「帮我看看工程结构」→ `project_probe`
- 用户说「编译一下」「跑测试」「构建看看有没有报错」→ `project_check`
- 改完代码想验证 → `project_check`，action 用 `test`，没有测试再用 `build`

不要用 shell 手工猜 `npm install && npm run build`，先探测，命令由系统给。

## project_probe

参数：
- `path`：工作区内目录，默认 `.`
- `depth`：向下扫几层，默认 1，最大 3

返回每个工程的 `root`、`ecosystem`、`markers`、`actions`（install/build/test/run/lint）、
`tool`、`tool_available`、`notes`。`actions` 里每项是步骤列表，一步可能有多个命令（如 CMake 先 configure 再 build）。

识别范围：node（npm/pnpm/yarn/bun，读 package.json scripts）、python（pyproject/setup/requirements/poetry/uv/pytest）、
rust、go、java-maven、java-gradle、dotnet、cpp-cmake、make、ruby、php、swift、deno、elixir。

## project_check

参数：`path`、`action`（auto/install/build/test/run/lint）、`ecosystem`（多工程时指定）、`timeout_seconds`（默认 300）。

- `auto` 依次尝试 test → build → run → install → lint
- 多步命令遇到第一个非 0 退出码就停，返回每步的 exit_code、耗时、stdout/stderr 尾部
- 工具没装时该步返回错误，不会假装成功

## 安全边界

- `project_probe` 只读，不执行任何项目代码
- `project_check` 是 high 风险，`ask`/`auto` 模式会审批，`trust` 模式直接执行
- 只跑探针生成的命令；用户要给自定义命令，用 `execute_command`，不要试图塞进 `project_check`
- 命令工作目录必须落在工作区内；路径越界会被拒绝

## 常见失败

- 返回「没有找到常见工程标记文件」：目录可能只有源码没有构建配置，换上层目录探测，
  或用 `execute_command` 直接跑；不要硬造 package.json。
- 返回「有多个工程」：用 `path` 指到具体子目录，或用 `ecosystem` 指定类型。
- `tool_available=false` 或提示找不到可执行文件：本机没装对应工具链，先告诉用户装什么，
  不要反复重试同一命令。
- 测试失败不是工具错误：把失败用例和报错尾部读出来再解释，不要改测试让它通过。

最后校验: 2026-12-13
