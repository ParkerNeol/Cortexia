---
name: session-import
description: 当需要把外部会话记录（ChatGPT/DeepSeek/Claude 导出）导入 Cortexia、或导入后格式识别失败/三层提取失败时使用
---

# 外部会话导入

## 基本流程

```bash
python cortexia-ai.py session-import 第三方会话记录/ --extract
```

`--extract` 表示导入后立刻三层提取。不加的话只生成 `_pending/*.log`，需要再跑 `session-auto`。

## 支持的格式

导入器能识别这些说话人标记：
- `### 用户` / `### 助手`
- `User:` / `Assistant:`
- `你：` / `DeepSeek：`
- `**你**：` / `**Cortexia**：`

## 格式识别失败怎么办

如果导入后 `_pending/` 里的日志是空的或只有标题：

1. 打开原始文件看实际格式
2. 如果说话人标记不在上面的列表里，先手动改一版
3. 或者直接构造日志：

```bash
python cortexia-ai.py session-append -r user -c "内容"
python cortexia-ai.py session-append -r assistant -c "内容"
python cortexia-ai.py session-finish
```

## 提取失败怎么办

`session-auto` 失败通常是 LLM 后端问题：

```bash
python cortexia-ai.py session-auto --tier capable
```

- 换 `capable` 档重试
- 检查 `.cortexia/config.json` 里的后端是否可用
- 单条会话太长时，先切分成多段

## 验证结果

提取成功后检查三处：
- `project/<项目>/sessions/` — Layer 3 清洁会话
- `project/<项目>/tails/` — Layer 2 尾链摘要
- 链图里是否新增了链首：`python cortexia-ai.py chain stats`

最后校验: 2026-11-24
