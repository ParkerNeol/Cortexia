---
name: chain-recall-debug
description: 当链图召回不到内容、召回结果不相关或怀疑链图数据不对时使用，按链首存在性、分词、打分、引力扩散四层逐级定位
---

# 链图召回调试

链图召回分四层，按顺序排查，不要跳步。

## 0. 先跑评测，别凭体感

改召回前后各跑一次：

```bash
python cortexia_recall_eval.py
```

用例在 `eval/recall_cases.json`。看 direct（精确召回）和 ctx（同簇提示覆盖）两列，不要只看合并后的数字。
## 1. 确认链首存在

```bash
python cortexia-ai.py chain stats
```

看输出里的链首总数和 Top 链首。如果目标关键词根本不在链首里，问题在导入阶段，不是召回阶段。

## 2. 直接试召回

```bash
python cortexia-ai.py chain recall <关键词> --top-k 5
```

- 召回为空 → 进第 3 步
- 召回有结果但不相关 → 进第 4 步

## 3. 召回为空：查分词

召回用 `cortexia_note_search.query_tokens` 分词，打分公式是 `0.7*覆盖率 + 0.3*精确度²`。

```python
from cortexia_note_search import query_tokens, content_tokens
print(query_tokens("你的查询"))
```

常见原因：
- 关键词被当虚词删掉了（查 `_STOPWORDS`）
- 中文复合词切分不符合预期
- 链首存的是全称，查询用的是简称（或反过来）

## 4. 召回不相关：查打分和引力

- 覆盖率分母是 `content_tokens` 的结果，分母太大分数会被稀释
- 引力扩散会把高分链尾的邻居也带进来，邻居太多会稀释相关性
- 检查 `chain show <链尾ID>` 看这个链尾挂了哪些链首

## 5. 数据层问题

```bash
python cortexia-ai.py chain rebuild
```

重建引力/相关度缓存。如果重建后行为变化，说明缓存和实际边不一致。

## 6. 同簇提示

查询能对上某个生活面却召回为空时，看分面：

```bash
python cortexia_chain_hubs.py report
```

分面由 LLM 完成，簇清单在 `.cortexia/hubs.json`，没有关键词表。hub 只做"同簇记忆"标题提示，
不进精确打分。重新分面用 `build --apply`，清空回滚用 `reset --apply`。
## 注意

- 权重小于 2 的边不缓存，这是设计行为不是 bug
- 脉线（pulse）不受缓存阈值过滤，排查时留意
- hub 边不进引力/相关度缓存，也不进精确度分母

最后校验: 2026-12-11
