#!/usr/bin/env python3
"""cortexia_style — 沟通层（M3）

两个钩子，生成前约束、生成后校验：

  StyleResolver  生成前：判定档位（L1/L2/L3），拼装对应约束片段。
  PostChecker    生成后：检查长度、复述、垫场、结尾总结、emoji、未问的建议。
                 命中就重写一次，仍不合规放行并记日志。

提示词会被稀释，检查器不会。所以两道都做，不是二选一。
"""

import json
import re
import threading
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# 档位
# ---------------------------------------------------------------------------

LEVEL_L1 = "l1"
LEVEL_L2 = "l2"
LEVEL_L3 = "l3"

# 各档位的长度上限（字符）。None 表示不设上限。
LEVEL_MAX_CHARS = {LEVEL_L1: 40, LEVEL_L2: 300, LEVEL_L3: None}

# 禁止项开关。style.md 可以覆盖。
_BANNED_DEFAULT = {
    "restate_user_message": True,
    "closing_summary": True,
    "unsolicited_next_step": True,
    "emoji_by_default": True,
    "filler_opening": True,
}

_STYLE_CACHE: dict = {}


def load_style(vault_dir: Path) -> dict:
    """读 memory/style.md 覆盖默认配置。失败返回默认值。

    只支持简单的 key: value 平铺格式，不引 yaml 依赖。
    """
    key = str(vault_dir)
    if key in _STYLE_CACHE:
        return _STYLE_CACHE[key]

    cfg = {"levels": dict(LEVEL_MAX_CHARS), "banned": dict(_BANNED_DEFAULT)}
    path = vault_dir / "memory" / "style.md"
    if path.exists():
        try:
            section = ""
            for line in path.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.endswith(":"):
                    section = s[:-1].strip()
                    continue
                if ":" not in s:
                    continue
                k, v = (x.strip() for x in s.split(":", 1))
                v = v.split("#", 1)[0].strip()
                if section == "response_levels" and k in ("l1", "l2", "l3"):
                    cfg["levels"][k] = None if v == "null" else int(v)
                elif section == "banned" and k in _BANNED_DEFAULT:
                    cfg["banned"][k] = v.lower() == "true"
        except Exception:
            pass
    _STYLE_CACHE[key] = cfg
    return cfg

# 各档位的约束片段，拼进 prompt
LEVEL_CONSTRAINTS = {
    LEVEL_L1: "用一句话回答，不超过 40 字，不加铺垫，不展开。",
    LEVEL_L2: "结论先行，再用 2-4 条要点展开，总长 100-300 字。",
    LEVEL_L3: "分节组织，配结构体或示例，按需展开，不设上限。",
}

# 触发 L3 的信号：明确要产出物或要操作
_L3_SIGNALS = ("帮我做", "帮我写", "帮我生成", "帮我实现", "写一个", "写个",
               "生成一个", "实现一个", "做个方案", "写份文档", "写代码", "改代码",
               "只改一个文件", "改一个文件", "排查一下", "你来排查", "放大", "缩小",
               "调整一下", "把.*改成", "把.*换成", "接手一个", "做实际开发")
# 触发 L2 的信号：有具体问题、需要取舍或判断
_L2_SIGNALS = ("怎么", "为什么", "区别", "哪个好", "要不要", "如何", "能不能",
               "是不是", "该不该", "对比", "优缺点",
               "有什么看法", "有异议", "怎么看", "你觉得", "有效果吗", "有用吗",
               "多少钱", "有风险吗", "适合吗", "行不行", "好不好", "怎么办",
               "有什么", "吗？", "吗", "呢")


_LLM_LEVEL_SYSTEM = """判断这条用户消息应该用哪一档长度来回答，只输出 JSON：

{"level": "l1|l2|l3"}

- l1：一句话能回答，寒暄、确认、简单事实（不超过 40 字）
- l2：需要结论 + 2~4 条要点展开（100~300 字）
- l3：需要分节、代码、示例或长篇展开（要产出物、要操作、要排查）
只输出 JSON，不要解释。"""


_LEVEL_CACHE: dict[str, str] = {}
_LEVEL_CACHE_MAX = 200
# 预取线程和主流程会同时问同一句话的档位，只让一个真去调 LLM
_LEVEL_INFLIGHT: dict[str, threading.Event] = {}
_LEVEL_LOCK = threading.Lock()


def _llm_level(message: str) -> str | None:
    """用 LLM 判定回答档位。未启用/失败返回 None。"""
    text = (message or "").strip()
    if not text:
        return None
    cached = _LEVEL_CACHE.get(text)
    if cached:
        return cached
    with _LEVEL_LOCK:
        waiting = _LEVEL_INFLIGHT.get(text)
        owner = waiting is None
        if owner:
            _LEVEL_INFLIGHT[text] = threading.Event()
    if not owner:
        waiting.wait(timeout=30)
        return _LEVEL_CACHE.get(text)
    try:
        try:
            import cortexia_llm_ops as llm_ops

            if not llm_ops.enabled():
                return None
            data = llm_ops.call_operation_json("style.level", _LLM_LEVEL_SYSTEM, text)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        level = str(data.get("level", "")).strip().lower()
        if level not in (LEVEL_L1, LEVEL_L2, LEVEL_L3):
            return None
        if len(_LEVEL_CACHE) >= _LEVEL_CACHE_MAX:
            _LEVEL_CACHE.clear()
        _LEVEL_CACHE[text] = level
        return level
    finally:
        with _LEVEL_LOCK:
            done = _LEVEL_INFLIGHT.pop(text, None)
        if done is not None:
            done.set()


def resolve_level(message: str) -> str:
    """判定回答档位。优先用 LLM，失败退回关键词规则。"""
    text = (message or "").strip()
    if not text:
        return LEVEL_L1
    llm = _llm_level(text)
    if llm:
        return llm
    # L3 信号：字符串包含或正则匹配（"把X改成"这类带通配）
    for s in _L3_SIGNALS:
        if s in text or re.search(s, text):
            return LEVEL_L3
    if any(s in text for s in _L2_SIGNALS) or len(text) > 30:
        return LEVEL_L2
    return LEVEL_L1


def style_constraint(level: str) -> str:
    """档位对应的约束片段。"""
    return LEVEL_CONSTRAINTS.get(level, LEVEL_CONSTRAINTS[LEVEL_L2])


# ---------------------------------------------------------------------------
# 禁止项
# ---------------------------------------------------------------------------

# 垫场开头
_FILLER_OPENINGS = ("这是个好问题", "很好的问题", "好问题", "让我来", "让我想想",
                    "这个问题问得好", "首先让我", "简单来说", "总的来说")
# 结尾总结
_CLOSING_SUMMARY = ("总之", "综上", "总结一下", "总而言之", "总的来说", "以上就是")
# 未问的建议（L1/L2 档不该出现）
_UNSOLICITED = ("你还可以", "建议你", "不妨试试", "可以考虑", "你也可以")
# emoji 范围
_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F0FF]"
)


def _bigrams(text: str) -> set[str]:
    t = re.sub(r"\s+", "", (text or "").lower())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else {t}


def _restates(answer: str, message: str) -> bool:
    """回答开头是否复述了用户提问。用字符二元组重合度判定。"""
    head = (answer or "").strip()[:60]
    if not head or not message:
        return False
    a, b = _bigrams(head), _bigrams(message)
    if not a or not b:
        return False
    return len(a & b) / len(a | b) > 0.6


_LLM_CHECK_SYSTEM = """你是 Cortexia 的回答质检器。检查下面这条回答是否违反给定规则，只输出 JSON：

{"violations": ["规则名", ...]}

规则含义：
- restate_user_message：开头复述了用户刚说的话
- filler_opening：用了"这是个好问题/让我来/简单来说"这类垫场开头
- closing_summary：结尾做了"总之/综上/总结一下"式的总结
- unsolicited_next_step：主动加了用户没问的建议（"你还可以…""建议你…"）

只报确实违反的规则；没有违规就返回空数组。只输出 JSON，不要解释。"""


def _llm_semantic_check(answer: str, message: str, level: str,
                        rules: list[str]) -> list[str] | None:
    """用 LLM 检查语义类违规。未启用/失败返回 None，由规则兜底。"""
    if not rules:
        return None
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return None
    except Exception:
        return None
    user = (
        f"档位：{level}\n"
        f"需要检查的规则：{', '.join(rules)}\n\n"
        f"用户提问：{message}\n\n"
        f"回答：{answer}"
    )
    data = llm_ops.call_operation_json("style.check", _LLM_CHECK_SYSTEM, user)
    if not isinstance(data, dict):
        return None
    violations = data.get("violations")
    if not isinstance(violations, list):
        return None
    return [v for v in violations if isinstance(v, str) and v in rules]


def check_answer(answer: str, message: str, level: str,
                 vault_dir: Path | None = None, strict: bool = True) -> list[str]:
    """检查回答是否合规，返回命中的问题列表（空表示合规）。

    strict=False 时跳过长度和未问建议检查——工具路径的回答常含代码/命令，
    长度限制会误伤。vault_dir 给了就读 style.md 覆盖默认配置。
    语义类判断（复述/垫场/总结/未问建议）优先交给 LLM，失败退回规则。
    """
    problems: list[str] = []
    text = (answer or "").strip()
    if not text:
        return problems

    cfg = load_style(vault_dir) if vault_dir else {
        "levels": LEVEL_MAX_CHARS, "banned": _BANNED_DEFAULT,
    }
    levels = cfg["levels"]
    banned = cfg["banned"]

    if strict:
        max_chars = levels.get(level)
        if max_chars is not None and len(text) > max_chars:
            problems.append(f"length:{len(text)}>{max_chars}")

    if banned.get("emoji_by_default") and _EMOJI_RE.search(text):
        problems.append("emoji_by_default")

    semantic_rules: list[str] = []
    if banned.get("restate_user_message") and level != LEVEL_L3:
        semantic_rules.append("restate_user_message")
    if banned.get("filler_opening"):
        semantic_rules.append("filler_opening")
    if banned.get("closing_summary"):
        semantic_rules.append("closing_summary")
    if strict and banned.get("unsolicited_next_step") and level in (LEVEL_L1, LEVEL_L2):
        semantic_rules.append("unsolicited_next_step")

    llm_problems = _llm_semantic_check(text, message, level, semantic_rules)
    if llm_problems is not None:
        for p in llm_problems:
            if p not in problems:
                problems.append(p)
        return problems

    # ---- 规则兜底 ----
    if "restate_user_message" in semantic_rules and _restates(text, message):
        problems.append("restate_user_message")

    head = text[:20]
    if "filler_opening" in semantic_rules and any(head.startswith(f) for f in _FILLER_OPENINGS):
        problems.append("filler_opening")

    tail = text[-40:]
    if "closing_summary" in semantic_rules and any(c in tail for c in _CLOSING_SUMMARY):
        problems.append("closing_summary")

    if "unsolicited_next_step" in semantic_rules and any(u in text for u in _UNSOLICITED):
        problems.append("unsolicited_next_step")

    return problems


# ---------------------------------------------------------------------------
# 重写
# ---------------------------------------------------------------------------

REWRITE_SYSTEM = """你是一个回答改写器。下面这条回答违反了以下规则，请改写它，只输出改写后的回答本身。

规则：
- 不复述用户刚说的话
- 不用"这是个好问题"这类垫场开头
- 结尾不总结（不要"总之""综上"）
- 不用 emoji
- 不主动加用户没问的建议
- 严格遵守长度要求

不要解释你改了什么，直接输出改写后的回答。"""


def _rewrite_prompt(answer: str, problems: list[str], level: str,
                    vault_dir: Path | None = None) -> str:
    levels = load_style(vault_dir)["levels"] if vault_dir else LEVEL_MAX_CHARS
    max_chars = levels.get(level)
    limit = f"不超过 {max_chars} 字" if max_chars else "长度不限"
    return (
        f"长度要求：{limit}\n"
        f"违反的规则：{', '.join(problems)}\n\n"
        f"原回答：\n{answer}"
    )


# ---------------------------------------------------------------------------
# 违规日志
# ---------------------------------------------------------------------------

def _log_path(vault_dir: Path) -> Path:
    return vault_dir / "memory" / "style-violations.log"


def log_violation(vault_dir: Path, level: str, problems: list[str],
                  answer: str, rewritten: bool) -> None:
    """记一条违规。日志是后续调规则的数据来源。"""
    try:
        p = _log_path(vault_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "level": level,
            "problems": problems,
            "rewritten": rewritten,
            "preview": (answer or "")[:50],
        }
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def dedupe_adjacent(answer: str) -> str:
    """删掉相邻的重复整句。模型偶尔会把同一句话连着说两遍。"""
    text = answer or ""
    if not text:
        return text
    lines = []
    for line in text.split("\n"):
        parts = re.findall(r"[^。！？!?；;\n]+[。！？!?；;]?", line)
        kept = []
        previous = ""
        for part in parts:
            normalized = re.sub(r"\s+", "", part)
            if normalized and normalized == previous:
                continue
            kept.append(part)
            previous = normalized
        lines.append("".join(kept))
    return "\n".join(lines)


def post_check(vault_dir: Path, answer: str, message: str, level: str,
               rewrite_fn, strict: bool = True) -> str:
    """生成后校验。命中就调 rewrite_fn 重写一次；仍不合规放行并记日志。

    rewrite_fn(answer, problems, level) -> 新回答。失败返回原回答。
    重写只做一次，避免死循环。strict=False 跳过长度检查（工具路径用）。
    """
    answer = dedupe_adjacent(answer)
    problems = check_answer(answer, message, level, vault_dir=vault_dir, strict=strict)
    if not problems:
        return answer

    try:
        rewritten = rewrite_fn(answer, problems, level)
    except Exception:
        rewritten = ""

    if rewritten and rewritten.strip():
        log_violation(vault_dir, level, problems, answer, True)
        # 重写后仍不合规也放行——规则本身可能要调，不能无限重写
        return rewritten.strip()

    log_violation(vault_dir, level, problems, answer, False)
    return answer
