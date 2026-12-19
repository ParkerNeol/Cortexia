#!/usr/bin/env python3
"""cortexia-review — 跨模型审稿/交叉验证模块

移植自 AutoSci (PKU DAIR Lab) 的 llm-review MCP Server。
将 AutoSci 的跨模型审稿能力内化为 Python 函数，无需 MCP。

核心功能:
  - review(): 单轮审稿/分析
  - create_thread() / reply(): 多轮对话
  - review_code(): 代码审查快捷方式
  - review_idea(): 研究想法评审
  - adversarial_question(): 对抗性质疑

配置（从 .env 读取）:
  LLM_API_KEY    - API key (required)
  LLM_BASE_URL   - API base URL (required, 如 https://api.deepseek.com/v1)
  LLM_MODEL      - 主模型名 (required, 如 deepseek-chat)
  LLM_FALLBACK   - 备用模型 (optional)

用法:
    from cortexia_review import review, review_code, adversarial_question
    result = review("分析这段代码的复杂度")
    verdict = adversarial_question("这个方法是最优的")
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# 环境变量
# ---------------------------------------------------------------------------

def _load_env():
    """加载 .env 文件（不覆盖已有变量）。"""
    for env_path in [os.path.expanduser("~/.env"), ".env"]:
        if not os.path.exists(env_path):
            continue
        try:
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    key, value = key.strip(), value.strip()
                    if key and key not in os.environ:
                        os.environ[key] = value
        except OSError:
            pass

_load_env()

API_KEY = os.environ.get("LLM_API_KEY", "")
BASE_URL = os.environ.get("LLM_BASE_URL", "")
DEFAULT_MODEL = os.environ.get("LLM_MODEL", "")
FALLBACK_MODEL = os.environ.get("LLM_FALLBACK", "") or DEFAULT_MODEL

REVIEW_AVAILABLE = bool(API_KEY and BASE_URL and DEFAULT_MODEL)


# ---------------------------------------------------------------------------
# 线程存储（多轮对话）
# ---------------------------------------------------------------------------

_threads: dict[str, dict] = {}


def _get_http_client():
    """获取 HTTP 客户端（延迟导入 httpx）。"""
    import httpx
    return httpx.Client(timeout=300.0)


def call_llm(
    messages: list[dict],
    model: str | None = None,
    temperature: float = 0.3,
    max_tokens: int = 16384,
) -> tuple[str | None, str | None]:
    """调用 OpenAI 兼容的 Chat Completions API。

    Args:
        messages: 消息列表 [{"role": "user", "content": "..."}]
        model: 模型名（默认 DEFAULT_MODEL）
        temperature: 采样温度
        max_tokens: 最大输出 token

    Returns:
        (content: str | None, error: str | None)
    """
    if not API_KEY:
        return None, "LLM_API_KEY 未设置。在 .env 中配置 LLM_API_KEY、LLM_BASE_URL、LLM_MODEL"
    if not BASE_URL:
        return None, "LLM_BASE_URL 未设置"
    if not DEFAULT_MODEL and not model:
        return None, "LLM_MODEL 未设置"

    use_model = model or DEFAULT_MODEL
    url = f"{BASE_URL.rstrip('/')}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {API_KEY}",
    }
    payload = {
        "model": use_model,
        "messages": messages,
        "max_completion_tokens": max_tokens,
        "temperature": temperature,
    }

    last_error = None
    for attempt in range(3):
        current_model = use_model if attempt < 2 else FALLBACK_MODEL
        if current_model != use_model:
            payload["model"] = current_model

        try:
            client = _get_http_client()
            resp = client.post(url, headers=headers, json=payload)
            client.close()

            if resp.status_code in (504, 429):
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                return None, f"API {resp.status_code}: rate limited after retries"

            if resp.status_code != 200:
                error_msg = f"API error {resp.status_code}: {resp.text[:500]}"
                return None, error_msg

            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            if current_model != use_model:
                content = f"[备用模型: {current_model}]\n{content}"
            return content, None

        except ImportError:
            return None, "需要安装 httpx: pip install httpx"
        except Exception as e:
            last_error = str(e)
            if attempt < 2:
                time.sleep(1)

    return None, last_error or "所有重试均失败"


# ---------------------------------------------------------------------------
# 审稿功能
# ---------------------------------------------------------------------------

def review(
    prompt: str,
    system_prompt: str | None = None,
    model: str | None = None,
    temperature: float = 0.3,
) -> dict:
    """执行单轮审稿/分析。

    Args:
        prompt: 审稿提示
        system_prompt: 系统提示词（可选）
        model: 模型名（可选）
        temperature: 温度

    Returns:
        {"success": True, "content": "..."} 或 {"success": False, "error": "..."}
    """
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    content, error = call_llm(messages, model, temperature)
    if error:
        return {"success": False, "error": error}
    return {"success": True, "content": content}


def create_thread(
    prompt: str,
    system_prompt: str | None = None,
    model: str | None = None,
) -> dict:
    """创建多轮审稿对话线程。

    Returns:
        {"success": True, "thread_id": "...", "content": "..."}
    """
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    content, error = call_llm(messages, model)
    if error:
        return {"success": False, "error": error}

    thread_id = str(uuid.uuid4())[:8]
    messages.append({"role": "assistant", "content": content})
    _threads[thread_id] = {"messages": messages, "model": model or DEFAULT_MODEL}

    return {
        "success": True,
        "thread_id": thread_id,
        "content": content,
    }


def reply(thread_id: str, prompt: str) -> dict:
    """在已有线程中继续对话。

    Args:
        thread_id: create_thread 返回的线程 ID
        prompt: 后续问题

    Returns:
        {"success": True, "content": "..."}
    """
    if thread_id not in _threads:
        return {"success": False, "error": f"线程 {thread_id} 不存在"}

    thread = _threads[thread_id]
    thread["messages"].append({"role": "user", "content": prompt})

    content, error = call_llm(thread["messages"], thread["model"])
    if error:
        thread["messages"].pop()  # 回滚
        return {"success": False, "error": error}

    thread["messages"].append({"role": "assistant", "content": content})
    return {"success": True, "content": content, "thread_id": thread_id}


# ---------------------------------------------------------------------------
# 预置审稿模板
# ---------------------------------------------------------------------------

_CODE_REVIEW_PROMPT = """你是一位资深代码审查专家。请审查以下代码并给出结构化反馈。

审查维度:
1. 正确性 — 逻辑是否有 bug？边界条件是否处理？
2. 性能 — 是否有性能瓶颈？算法复杂度是否合理？
3. 可读性 — 命名、注释、代码组织是否清晰？
4. 安全性 — 有无注入风险、数据泄露、权限问题？
5. 可维护性 — 是否有重复代码？耦合度如何？

请用以下格式输出:
## 总体评价
[一句话总体评价]

## 问题列表
- **[严重度: 高/中/低]** [问题描述]
  - 位置: [文件名/行号]
  - 建议: [改进方案]

## 改进建议
[如有，列出前 3 个最重要的改进]

## 代码质量评分
[1-10]"""


def review_code(
    code: str,
    context: str | None = None,
    language: str = "python",
) -> dict:
    """审查代码片段。

    Args:
        code: 代码内容
        context: 附加上下文（如需求描述）
        language: 编程语言

    Returns:
        审查结果
    """
    prompt = f"语言: {language}\n\n"
    if context:
        prompt += f"上下文: {context}\n\n"
    prompt += f"```{language}\n{code}\n```"

    return review(prompt, system_prompt=_CODE_REVIEW_PROMPT)


_IDEA_REVIEW_PROMPT = """你是一位严谨的科研评审专家。请从以下维度评审这个研究想法：

1. 新颖性 — 该想法与现有工作的区别是什么？
2. 可行性 — 在技术/资源上是否可行？
3. 影响力 — 如果成功，对领域的推动作用有多大？
4. 完整性 — 是否有明显的漏洞或未考虑的场景？
5. 可验证性 — 能否设计实验验证？

输出格式:
## 总体评估
[一句话判断: 强烈推荐/推荐/需大幅修改/拒绝]

## 优势
- ...

## 风险/问题
- **[严重度: 高/中/低]** [描述]

## 改进建议
- ...

## 综合评分
[1-10]"""


def review_idea(idea_description: str) -> dict:
    """评审研究想法。

    Args:
        idea_description: 想法描述

    Returns:
        评审结果
    """
    return review(idea_description, system_prompt=_IDEA_REVIEW_PROMPT, temperature=0.4)


_ADVERSARIAL_PROMPT = """你是一位对抗性质疑专家，你的任务是对以下观点提出最严格的质疑。

要求:
1. 找出逻辑漏洞和假设前提
2. 提出反例和边界情况
3. 质疑证据的充分性
4. 指出可能的混淆变量或替代解释
5. 诚实评估：如果这个观点有实质性缺陷，明确指出

不要为了质疑而质疑 — 如果观点确实正确，也要承认。
但默认假设是：这个观点可能有问题，你的任务是找出问题。

输出格式:
## 核心假设
[列出该观点依赖的未经验证的假设]

## 质疑点
- **[严重度: 高/中/低]** [质疑描述]

## 替代方案
[如果有，提出替代解释]

## 最终判断
[可靠/需补充证据/有严重缺陷]"""


def adversarial_question(claim: str, context: str | None = None) -> dict:
    """对抗性质疑一个观点/结论。

    Args:
        claim: 要质疑的观点
        context: 背景信息（可选）

    Returns:
        质疑结果
    """
    prompt = claim
    if context:
        prompt = f"背景: {context}\n\n观点: {claim}"
    return review(prompt, system_prompt=_ADVERSARIAL_PROMPT, temperature=0.5)


def self_check(content: str, role: str = "研究者") -> dict:
    """对生成的内容进行自我检查，找出潜在问题。

    Args:
        content: 要检查的内容
        role: 审查角色

    Returns:
        检查结果
    """
    prompt = f"角色: {role}\n\n请严格审查以下内容:\n\n{content}"
    system = """你是一位严格的质量检查员。请检查以下方面：
1. 事实性错误
2. 逻辑矛盾
3. 表述不准确
4. 缺少关键信息
5. 过度声明

按严重度排序。如果没有问题，也请明确说明。"""

    return review(prompt, system_prompt=system, temperature=0.2)


# ---------------------------------------------------------------------------
# 工具状态查询
# ---------------------------------------------------------------------------

def check_config() -> dict:
    """检查审核模块配置状态。"""
    return {
        "available": REVIEW_AVAILABLE,
        "has_api_key": bool(API_KEY),
        "has_base_url": bool(BASE_URL),
        "has_model": bool(DEFAULT_MODEL),
        "model": DEFAULT_MODEL or "未配置",
        "fallback": FALLBACK_MODEL or "无",
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    import argparse

    parser = argparse.ArgumentParser(description="Cortexia 跨模型审稿工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_review = sub.add_parser("review", help="执行审稿")
    p_review.add_argument("prompt", help="审稿提示")
    p_review.add_argument("--system", help="系统提示词")
    p_review.add_argument("--model", help="模型名")
    p_review.add_argument("--temperature", type=float, default=0.3)

    p_code = sub.add_parser("code", help="审查代码")
    p_code.add_argument("file", help="代码文件路径")
    p_code.add_argument("--language", default="python")
    p_code.add_argument("--context", help="附加上下文")

    p_idea = sub.add_parser("idea", help="评审研究想法")
    p_idea.add_argument("description", help="想法描述")

    p_adversarial = sub.add_parser("adversarial", help="对抗性质疑")
    p_adversarial.add_argument("claim", help="要质疑的观点")
    p_adversarial.add_argument("--context", help="背景信息")

    p_thread = sub.add_parser("thread", help="创建多轮审稿")
    p_thread.add_argument("prompt")
    p_thread.add_argument("--system")

    p_reply = sub.add_parser("reply", help="继续多轮对话")
    p_reply.add_argument("thread_id")
    p_reply.add_argument("prompt")

    p_config = sub.add_parser("config", help="查看配置状态")

    args = parser.parse_args()

    if args.command == "review":
        result = review(args.prompt, args.system, args.model, args.temperature)
    elif args.command == "code":
        try:
            code = Path(args.file).read_text(encoding="utf-8")
        except Exception as e:
            print(f"读取文件失败: {e}")
            return
        result = review_code(code, args.context, args.language)
    elif args.command == "idea":
        result = review_idea(args.description)
    elif args.command == "adversarial":
        result = adversarial_question(args.claim, args.context)
    elif args.command == "thread":
        result = create_thread(args.prompt, args.system)
    elif args.command == "reply":
        result = reply(args.thread_id, args.prompt)
    elif args.command == "config":
        result = check_config()
    else:
        return

    if result.get("success"):
        print(f"\n{result.get('content', '')}")
        if result.get("thread_id"):
            print(f"\n[线程 ID: {result['thread_id']}]")
    else:
        print(f"错误: {result.get('error', '未知错误')}")


if __name__ == "__main__":
    main()
