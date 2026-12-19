# 自进化知识库 · 模板（Karpathy 同款思路）

三个文件夹 + 一个说明书，让 Claude 当图书管理员，给你建一个**越用越聪明**的第二大脑。
不用 obsidian、不用向量库、不用写代码。方法源自 Andrej Karpathy 2026-04 公开的 LLM 知识库思路。

## 怎么用（五步）
1. **搭**：把本文件夹放进你的项目（或单独一个文件夹），用 Claude Code 指着它。
2. **倒**：把资料全丢进 `raw/`（文章/笔记/截图/PDF），别整理。
3. **建 wiki**：让 Claude「读完 raw 全部，先建 index，再每主题一篇并互链」。
4. **提问**：问它问题，答案带来源、存进 `outputs/`，好的回流进 `wiki/`。
5. **体检**：每月调用 `kb-health-check` skill（或挂定时任务）自动审计、自我进化。

## 文件
- `CLAUDE.md` — 说明书 / schema（Claude 每次先读它）
- `writing_rules.md` — 反 AI 腔写作规则
- `changelog.md` — 系统记忆
- `.claude/skills/kb-health-check/` — 月度体检 skill
- `raw/ wiki/ outputs/` — 捕获 / 整理 / 产出

> `raw/` 与 `wiki/` 里各有一条 `示例` 文件，跑通一次后可删。
