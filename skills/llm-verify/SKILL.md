---
name: llm-verify
description: 当用户怀疑某个 LLM API 端点被换模型/降级/套壳、或者想确认某端点背后真是宣称的那个模型时使用。底层是接口测谎仪3.0 指纹哨兵（cortexia_llm_verify）。
---

# LLM 接口验真（llm-verify）

判断一个 OpenAI 兼容端点「自称背后是 X 模型」到底是不是真的。不是猜，是拿三类指纹比对参考库。

## 什么时候用

- 用户说「这个 API 是不是真的 Claude/GPT/某模型」「续费后回答突然变笨，是不是被偷偷降级了」。
- 验收新上线的第三方中转/供应商，怀疑套壳。
- 想给某个可信端点建档（收录指纹），以后定期比对。

不要靠问端点「你是谁」——模型会照着系统提示撒谎；验真靠的是它藏不住的切分/方言/风格指纹。

## 工具

| 工具 | 作用 | 写盘 |
|------|------|------|
| `llm_verify` | 验真一次，出 verdict + 排名 + 指纹摘要 | 否 |
| `llm_verify_enroll` | 把可信端点指纹收录进参考库 | 是（默认 .cortexia/llm_verify/library.json） |
| `llm_verify_library` | 看参考库有哪些模型 | 否 |

两种给端点的方式：
- 直接给 `base_url` + `model`（+ 可选 `api_key`）。
- 给 `provider`（Cortexia 设置里已配的供应商名，如 Ollama），自动从 `.cortexia/config.json` 取 OpenAI 兼容端点和 key。仅对 openai_compat 类型供应商有效，其它协议请显式给 base_url。

## 怎么读结果

verdict 四档：
- `identified`：硬锚命中，实际后端就是 matched 这个模型。
- `uncertain`：有接近候选但没命中硬锚（可能是库外同家族模型或伪装），不点名。
- `unknown`：库里没有足够接近的模型。
- `degraded`：上游没返回 logprobs 或 logprobs 自洽校验失败（疑似伪造），只能出方言+风格旁证，不点名。

关键旁证：`claimed_in_library`（宣称的名字在不在库里）、`logprobs_suspicious`（token 串拼不回正文=被篡改）、`fingerprint_sha256`（留档，日后逐位比对）、`ranking`（前几名候选分数）。

## 能力边界（要如实告诉用户）

- 硬锚只认「每次回显都很稳定」的模型；退化重复型、思考型模型可能被保守拒识（unknown）。
- 库外只能拒识、不能起名；要认某个模型先用 `llm_verify_enroll` 用它自己的可信端点建档。
- 伪造只抓「偷懒的」：改字段/删字段/拼不回正文能抓；对手真懂 tokenizer 逐 token 造自洽假 logprobs 能过，只是成本极高。
- 强制验真较慢：本地小模型一次 2~10 分钟，是本机冷启动 + 串行探针的大头；云端端点会快些。
- 结论写成「疑似+置信度+证据」，不要当法律意义上的实锤。

## 常见失败

- 返回 degraded：端点不给 logprobs（很多中转站如此），换不了身份判断，只能看旁证。
- provider 解析报「只支持 OpenAI 兼容」：该供应商走 anthropic 等协议，直接传 OpenAI 兼容 base_url。
- 全 unknown：库里没有同家族模型，先 enroll。

最后校验: 2026-12-28
