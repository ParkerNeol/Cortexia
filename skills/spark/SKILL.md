---
name: spark
description: 当用户想要新点子、做头脑风暴、找创新方向，或想让 Cortexia 主动产出创意构想时使用。火花（Spark）是随机锁定方向、多轮生成候选并自评迭代的创意引擎，结果存进火花库。
---

# 火花（Spark）· Cortexia 创新能力

不是等用户提问才想，而是随节拍主动「想点东西」。核心是一个受控的发散—收敛循环：随机锁方向 → 生成候选 → 自评 wow/新颖/可行 → 淘汰并变异精英 → 收敛出胜出构想。

## 什么时候用

- 用户说「给我点创意」「头脑风暴一下」「来个新点子」「围绕 X 想点东西」。
- 想做产品/功能/研究方向发散，需要跳出常规组合。
- 节拍（drive beat）在 live 模式下会按间隔自动跑一轮并把结果推送给用户。

不要用它做事实查询、代码生成、正式方案——那些走正常工具。火花只产出「值得继续推演的构想」。

## 工具

| 工具 | 作用 | 写盘 |
|------|------|------|
| `spark_ideas` | 跑一轮火花：可选 direction（research/tool/language/systems）、rounds、aim | 是（.cortexia/spark/ideas.json） |
| `spark_list` | 看火花库里最近的创意 | 否 |
| `spark_save` | 把一条火花收藏进「火花专区」：ref（标题关键词/序号/id，留空=最新）+ note 备注 | 是（.cortexia/spark/saved.json） |
| `spark_saved` | 看已收藏的火花专区列表 | 否 |
| `spark_unsave` | 从火花专区移除（ref=save_id/idea_id） | 是 |

不给 direction 时随机锁方向；想聚焦某个方向或加额外目标就传 direction / aim。

## 火花专区（收藏）

用户对某条火花感兴趣想留着做，就说「把这个火花存进火花专区」「这条火花收藏一下」「写进火花专区」「这个想法留着」。这时调 `spark_save`，ref 传到那条火花（标题关键词最稳，不明就留空收藏最近一条），note 里可写为什么感兴趣。存下来的火花在桌面项目页的「火花专区」里展示、可继续开发、可删除。自然语言和桌面推送卡片上的「火花」按钮写的是同一份 `.cortexia/spark/saved.json`。

## 评分离谱怎么办

composite = 0.5*wow + 0.25*novelty + 0.25*feasibility（0-10 分）。wow 太低会显得平庸，可行太低是空想。看返回的 `rounds` 里每轮候选的 scores，如果全是可行性低的高分空想，说明该在 aim 里压一句「要能落地」。

## 节拍集成

`cortexia_drive_beat.run_once` 每轮问一次 `cortexia_spark.should_run`；`config.spark.beat.enabled` 打开且到间隔就跑，仅 live 模式真正调用 LLM 并推 outbox（kind=spark）。observe 模式只记 `would_spark` 不动手。配置在 `.cortexia/spark.json`。

## 常见失败

- 返回空/解析失败：模型没按 JSON 输出，`parse_candidates` 会兜底重试解析；持续失败多半是当前档位模型太弱，换 capable。
- 一轮就 converged：首轮最高分已过 `converge_wow`（默认 9.5），正常收住，不必强凑轮数。

最后校验: 2026-12-28
