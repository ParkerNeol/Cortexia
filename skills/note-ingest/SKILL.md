---
name: note-ingest
description: 当需要把 待处理/ 下的原始文本提取成知识笔记、或提取质量差/出现重复笔记/领域分类错误时使用
---

# 笔记摄入

## 基本流程

```bash
python cortexia-ai.py ingest --all
```

处理 `待处理/` 下所有文件。单个文件用 `-f`：

```bash
python cortexia-ai.py ingest -f 待处理/xxx.md
```

## 提取质量差

Cortexia 用 LLM 判断笔记类型（知识/经验/准知识）和领域。质量差通常是：

1. **原文太碎** — 一段话里塞了多个主题。先手动拆成多个文件再摄入
2. **原文没有上下文** — 只有结论没有情境。经验类笔记需要"情境/行动/结果"三要素
3. **模型档位太低** — 检查 `.cortexia/config.json`，摄入默认用 capable 档

## 重复笔记

摄入前先查重：

```bash
python cortexia-ai.py chain recall <主题关键词> --top-k 10
```

已有相似笔记时：
- 补充到原笔记，不要新建
- 或者用 `chain remove` 删掉重复的链尾再重新摄入

## 分类错误

笔记落在 `知识/<领域>/` 下，领域由 `cortexia_note_import.FOLDER_DOMAIN` 映射。如果分错了：

1. 直接移动文件到正确目录
2. 重新导入链图：`python cortexia-ai.py chain import-notes --apply`

## 摄入后验证

```bash
python cortexia-ai.py chain stats
python cortexia-ai.py health-check
```

`health-check` 会报告断链、缺来源、未处理 raw 等问题。

最后校验: 2026-11-24
