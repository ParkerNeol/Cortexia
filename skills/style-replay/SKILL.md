---
name: style-replay
description: 当改动沟通层规则（cortexia_style.py 的档位信号词/禁止项、memory/style.md 的长度上限或开关、重写提示词）之后使用，自动跑回放集对比基线，确认改动没把别的搞坏
---

# 沟通层规则改动后的回放验证

改了沟通层规则，必须跑回放确认没搞坏别的。不要凭感觉判断"应该没问题"。

## 什么算改规则

- `cortexia_style.py` 里的 `_L3_SIGNALS` / `_L2_SIGNALS`（档位信号词）
- `cortexia_style.py` 里的 `_FILLER_OPENINGS` / `_CLOSING_SUMMARY` / `_UNSOLICITED`（禁止项词表）
- `cortexia_style.py` 里的 `check_answer` 逻辑（阈值、检查项）
- `cortexia_style.py` 里的 `REWRITE_SYSTEM`（重写提示词）
- `memory/style.md` 里的长度上限或禁止项开关

改这些之后，跑下面的流程。

## 流程

### 1. 确认有基线

```bash
ls memory/replay-baselines/base.json
```

没有就先存一份：

```bash
python cortexia_replay.py --save base
```

### 2. 跑对比

```bash
python cortexia_replay.py --diff base
```

输出三行关键数字：

```
档位判定:   20/20 (100%)
首轮合规:   19/20 (95%)
重写后合规: 20/20 (100%)
```

以及逐条的档位变化（如果有）。

### 3. 判断

| 情况 | 处理 |
|---|---|
| 数字没跌 | 改动安全，可以保留 |
| 档位跌了 | 看逐条变化，判断是新信号词误伤还是旧信号词删多了 |
| 合规跌了 | 看是哪条不合规，是规则太严还是回答质量下降 |
| 想判语义 | 加 `--judge`，多花 20 次 LLM 调用，输出"结论在前/无废话"的比例 |

### 4. 更新基线

改动确认没问题后，更新基线：

```bash
python cortexia_replay.py --save base
```

这样下次改动对比的是新基线。

## 常见失败

**回放集没覆盖新场景**：如果改动针对的问题不在 20 条里，回放测不出来。往 `memory/replay.jsonl` 补一条：

```json
{"q": "新问题", "level": "l2", "note": "备注"}
```

**LLM 限流**：20 条连续调用可能触发 429。脚本已经走 failover 的退避重试，一般能扛住。真失败了重跑。

**基线过期**：如果基线是很久以前存的，中间改过很多次规则，对比意义不大。重新存一份。

## 不要做的事

- 不要跳过回放直接提交规则改动
- 不要因为"数字涨了"就认为改对了——数字涨了但回答变啰嗦是可能的，需要 `--judge` 或人工看
- 不要改 `replay.jsonl` 来让数字好看

最后校验: 2026-11-28
