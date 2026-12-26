---
name: task-runtime
description: 当任务预计超过 5 个工具步骤、跨多轮，或用户要求端到端/全流程/分阶段完成并验收时使用，用 task_create 建任务、task_plan 定里程碑和验收、task_checkpoint 续跑、task_complete 过闸门
---

# 长程任务运行时

把跨多轮、多工具的目标落成持久任务，防止目标漂移、上下文丢失和假完成。
运行时在 `cortexia_task_runtime.py`，工具在 `plugins/task-runtime/`。

## 什么时候建任务

- 预计超过 5 个工具步骤，或跨多轮、要交付多个文件/里程碑
- 用户说「端到端做完」「全流程」「分步骤」「按计划」「做完这个项目」
- 硬件设计、迁移、重构、批量处理这类长任务

一两步能答完的问题不要建任务。短追问继续用当前活动任务，不要重复 task_create。

## 标准流程

1. `task_create`：goal 写清交付物；constraints 放硬约束；acceptance 放可执行验收。
2. `task_plan`：拆里程碑，给每个阶段定验收。
3. 做一段 → `task_checkpoint`（summary + next_actions + artifacts）。
4. 完成一个里程碑 → `task_milestone` 标 done，会自动向用户发一条阶段汇报，再 checkpoint。
5. 全部做完 → `task_verify` 看缺口，补完后 `task_complete`。
6. 确实被外部阻塞 → `task_block` 写清原因和需要什么，不要静默停住。

## 阶段汇报

- 里程碑置 `done` 会自动播报（桌面工作台 + 企微 + 主动推送），任务不停、不等确认。
- 没走里程碑但做出了值得说一声的小成果，用 `task_report(text=...)` 主动补报一句。
- 同一里程碑只报一次，不要重复刷；汇报文案由 fast 模型一句话生成，失败退回模板。

## 验收类型

- `file_exists` / `file_nonempty`：交付文件必须存在/非空
- `file_contains`：文件包含指定文本，可加 `regex: true`
- `json_field`：JSON 字段等于期望值
- `command`：命令退出码等于 `expect_exit`（默认 0），高风险，会实际执行
- `manual`：人工确认，只能通过 `task_evidence` 标记

验收路径必须在工作区内。文件/命令类每次 verify 都重新检查，旧标记不能混过去。

## 看门狗与预算

- 连续 3 次没有新增证据/产物会被提示反思；连续 6 次要重规划或说明阻塞。
- 同一工具同一错误连续失败时不要原样重试，换工具/参数/路线。
- 任务可设预算：`max_steps` / `max_tool_calls` / `max_wall_seconds`。
  预算到点会自动保存检查点并收尾，先交付已完成部分。

## 续跑

后端重启、换会话、上下文压缩后，先 `task_resume` 或 `task_status` 读简报，
按「最近检查点 / 下一步 / 未完成验收」继续，不要从零重来。

## 常见失败

- 只汇报计划没调用 write_file：交付闸门会拉回，必须真正落盘。
- 没拆里程碑就说完成：`task_complete` 会返回 remaining，先 `task_plan`。
- 同一命令反复失败：先 task_note 记失败，再换路径；必要时 task_block。
- manual 验收没证据：先 `task_evidence` 补 detail/evidence，再 task_complete。

最后校验: 2026-12-26
