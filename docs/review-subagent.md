# 代码评审子代理（cortexia_code_review）

学习 Codex `/review` 的「bug 定位骨架」：把「找 bug」从自由文本散文，升级成
rubric 判据 + 结构化 findings（file:line / priority / confidence / overall_correctness）。
不引入 Codex 的 Rust 运行时，只搬它的评审方法论与输出契约。

> 注意：仓库里已有一个 `cortexia_review.py`（移植自 AutoSci 的跨模型审稿模块，
> 提供 `review()` / `review_code()` / `review_idea()` 等函数，被 `cortexia_novelty.py`、
> `cortexia_tools.py` 使用）。本文这套是**独立的**代码评审子代理，模块名
> `cortexia_code_review.py`，工具名 `code_review`。两者不要混用。

## 三份文件

| 文件 | 作用 |
|------|------|
| `cortexia_code_review.py` | 模块本体，零第三方依赖，可 CLI 也可库调用 |
| `eval/test_cortexia_code_review.py` | 验收测试（unittest，16 项），`python -I` 可跑 |
| `docs/review-subagent.md` | 本文档：组成、用法、接入方式、限制 |

## 核心组成

- `REVIEW_RUBRIC`：8 条「什么算 bug」判据（有实质影响 / 定位可执行 / 本次引入 /
  作者会修 / 不靠未声明假设 / 能指认受影响处 / 非有意行为 / 有可复现触发条件）+
  P0–P3 严重度定义。
- `REVIEW_CONTRACT`：严格 JSON 输出契约，字段对齐 Codex：
  `overall_correctness / overall_explanation / overall_confidence_score /
  findings[{title, body, confidence_score, priority, code_location{absolute_file_path, line_range{start,end}}}]`。
- `parse_review_output(text)`：三级容错——整体 JSON → 截首个平衡 `{...}`（跳过字符串里的花括号）
  → 纯文本兜底（`parsed_mode=fallback`）。字段归一：容忍尾随逗号、`"P1"` 字符串优先级、
  0–100 置信度量表、`line_range` 为 `[s,e]` / `"5-8"` / `start_line+end_line` 等变体；
  结果按 priority 升序、同优先级按置信度降序。
- `render_review_markdown(result)`：渲染成 `- [ ] **P1** 标题 — path:start-end（置信度 0.95）`
  形式的可勾选清单，附分级计数；`summary_line(result)` 给一行结论。
- `collect_git_diff(cwd, base="HEAD", staged=False, paths=None, include_untracked=True)`：
  采集 diff 与变更文件；`include_untracked=True` 会把未跟踪文本文件作为「新增文件」一并纳入。
- `run_review(diff, files, runner, cwd=None, ...)`：注入式运行。`runner(system_prompt, user_prompt) -> str`
  返回子代理原文；`cwd` 给定时把 JSON + Markdown 落盘到 `.cortexia/reviews/`。

## CLI 用法

```bash
# 采集真实 diff 并打印将发给评审子代理的 prompt，不调用模型（验真用）
python cortexia_code_review.py --dry-run --cwd E:/Cortexia --base HEAD

# 解析子代理返回的评审文本（JSON 或 JSON 片段）并渲染成清单
python cortexia_code_review.py --parse-out review.txt

# 只跑模块内建自检
python cortexia_code_review.py --self-test

# 验收测试
python eval/test_cortexia_code_review.py
```

## 已接入 cortexia_api.py（工具名 code_review）

已经接好，无需再改。共三处：

1. 顶部 import：`from cortexia_code_review import REVIEW_TOOL_SCHEMA`，并在
   `from cortexia_subagent import ...` 里带上 `READ_ONLY_TOOLS`。
2. `_process_chat_inner` 内 `_run_subagent_tool` 之后新增 `_run_review_tool(tool_input)`：
   采集工作区 diff → 用 `REVIEW_SYSTEM_PROMPT` 作 system prompt、只读工具跑
   `cx.run_tool_loop` 当评审子代理 → `run_review` 解析并落盘 → 返回
   `{summary, verdict, markdown, findings, files, saved}`。
3. `_execute_tool` 里 `elif name == "code_review": result = _run_review_tool(tool_input)`，
   并把 `REVIEW_TOOL_SCHEMA` append 进 `loop_tools`。

对话里说「评审一下我改的代码 / 找找这次改动有没有 bug / review 一下」，模型会调
`code_review` 工具，返回按严重度排序的结构化 bug 清单。

## 限制（当前 MVP）

- 未跟踪的二进制 / 超大文件不纳入 diff；`.git`、`.cortexia`、`node_modules`、`tmp` 等目录跳过。
- 只评审工作区改动（相对 base）；不做跨 commit 历史扫描。
- `code_review` 是只读评审，不改代码；findings 交回模型 / 用户决定改哪些。

## 与 Codex 的对应

| Codex | 本模块 |
|-------|--------|
| `prompts/templates/review/rubric.md` | `REVIEW_RUBRIC` / `REVIEW_CONTRACT` |
| `core/src/tasks/review.rs`（子代理 + rubric + review_model + approval=never） | 注入 runner + 只读 `run_tool_loop` |
| `ReviewOutputEvent`（结构化 findings + overall_correctness） | `ReviewResult` / `ReviewFinding` |
| `parse_review_output_event`（三级容错） | `parse_review_output` |
| `protocol/src/review_format.rs`（findings block 渲染） | `render_review_markdown` |
| `seek_sequence`（模糊定位写入点） | 已有：`cortexia_workspace_tools.py` 的 `_patch_seek` |

最后校验: 2026-12-28
