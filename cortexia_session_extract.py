#!/usr/bin/env python3
"""cortexia_session_extract — 会话三层提取 Skill

在会话结束后，调用 LLM 分析完整会话内容，执行三层提取：

  Layer 3 — 会话记录（清洁版）
    目录: project/<项目名>/sessions/<session_id>.yaml
    内容: 去除无用的寒暄/纠错等对话后，将有用对话整理为干净的 YAML 记录

  Layer 2 — 尾链摘要（链尾描述）
    目录: project/<项目名>/tails/<tail_id>.yaml
    内容: 从会话记录中提取结构化项目描述，包含：
      - 5个链首关键词及其在项目中的贡献定位
      - 会话记录文件地址
      - 项目定位（方式、目标用户、解决痛点）
      - 功能边界（做什么/不做什么）
      - 技术框架图
      - 硬件清单（如适用）
      - 软件结构
      - 遇到的问题与解决方案（经验）
      - 后续规划
    核心标准：未来的 LLM 回来能看懂，能接手，用户能复现

  Layer 1 — 云团节点
    目录: project/<项目名>/cloud/<tail_id>_cloud.yaml
    内容: 5个链首关键词（链首编号），链首/链尾之间的引力数据，节点定位信息
    同时将链首关键词注入 ChainGraph，更新引力/相关度/脉线

用法:
    from cortexia_session_extract import run_session_extraction
    run_session_extraction(vault_dir, session_text, session_id="...")

    # 或 CLI:
    python cortexia-ai.py session-extract --session-id 2026-06-26-001 --text "..."
    python cortexia-ai.py session-import 第三方会话记录/ --session-id ds_20260620-125706
"""

import importlib.util
import json
import os
import re
import sys
import time
import yaml
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# 导入 Cortexia 核心模块
# ---------------------------------------------------------------------------

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
sys.path.insert(0, str(CODE_DIR))

# cortexia-ai 包含连字符，需用 importlib 加载。
# 必须惰性加载：cortexia-ai.py 会在导入时反向 import 本模块，
# 模块级立即加载会触发循环导入并静默失败。
_ai_mod = None
_ai_load_error: Optional[str] = None


def _load_ai_module():
    """按需加载 cortexia-ai.py，避免循环导入。"""
    global _ai_mod, _ai_load_error
    if _ai_mod is not None:
        return _ai_mod
    if _ai_load_error is not None:
        return None

    _ai_path = CODE_DIR / "cortexia-ai.py"
    if not _ai_path.exists():
        _ai_load_error = "cortexia-ai.py 不存在"
        return None

    _spec = importlib.util.spec_from_file_location("cortexia_ai_mod", str(_ai_path))
    if not _spec or not _spec.loader:
        _ai_load_error = "无法创建模块 spec"
        return None

    mod = importlib.util.module_from_spec(_spec)
    try:
        _spec.loader.exec_module(mod)
    except Exception as e:
        _ai_load_error = str(e)
        print(f"  [WARN] 加载 cortexia-ai.py 失败: {e}")
        return None

    _ai_mod = mod
    return _ai_mod


def _get_config():
    """获取配置（封装延迟导入）。"""
    mod = _load_ai_module()
    if mod and hasattr(mod, "get_config"):
        return mod.get_config()
    return {}


def _call_llm_with_failover(cfg, tier, system, user):
    """调用 LLM（封装延迟导入）。tier 参数保留只为兼容旧调用方。"""
    try:
        import cortexia_llm_ops as llm_ops

        if llm_ops.enabled():
            text = llm_ops.call_operation("session.extract", system, user)
            if text:
                return text
    except Exception:
        pass
    mod = _load_ai_module()
    if mod and hasattr(mod, "call_llm_with_failover"):
        return mod.call_llm_with_failover(cfg, system, user)
    return ""


try:
    from cortexia_chain import ChainGraph
except ImportError:
    ChainGraph = None

try:
    import cortexia_llm_meter as _meter
except ImportError:
    _meter = None

from cortexia_journal import (
    atomic_write_text,
    journal_write,
    recover as journal_recover,
)
from cortexia_writeguard import WriteGuard


def _set_stage(stage: str) -> None:
    """标记当前提取阶段，LLM 计量行会带上它。"""
    if _meter is not None:
        _meter.set_stage(stage)


# 提取日志目录：处理数据备份/会话提取日志/
EXTRACT_LOG_DIR = VAULT_DIR / "处理数据备份" / "会话提取日志"


def _write_extract_log(log_name: str, session_id: str, tier: str,
                       entries: list, results: list, started_at: float,
                       session_ref: str = "") -> None:
    """把一个会话的 LLM 调用计量写成 md 日志。

    log_name: 文件名（不含 .md），一般是会话文件名加 "-提取日志"
    """
    from datetime import datetime as _dt
    try:
        out_dir = _ensure_dir(EXTRACT_LOG_DIR)
    except Exception:
        return

    ok_calls = [e for e in entries if e.get("ok")]
    fail_calls = [e for e in entries if not e.get("ok")]
    total_prompt = sum(e.get("prompt_tokens", 0) for e in entries)
    total_completion = sum(e.get("completion_tokens", 0) for e in entries)
    total_tokens = total_prompt + total_completion
    total_ms = sum(e.get("ms", 0) for e in entries)
    estimated = any(e.get("estimated") for e in entries)

    backends: dict[str, dict] = {}
    for e in entries:
        key = f"{e.get('backend', '?')} · {e.get('model', '')}".strip(" ·")
        b = backends.setdefault(key, {"calls": 0, "ok": 0, "tokens": 0, "ms": 0})
        b["calls"] += 1
        b["ok"] += 1 if e.get("ok") else 0
        b["tokens"] += e.get("total_tokens", 0)
        b["ms"] += e.get("ms", 0)

    lines = [
        f"# {log_name}",
        "",
        f"- 会话 ID：`{session_id}`",
        f"- 提取时间：{_dt.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 总耗时：{total_ms / 1000:.1f} 秒",
        f"- 模型层级：{tier}",
    ]
    if session_ref:
        lines.append(f"- 来源文件：`{session_ref}`")
    lines += [
        "",
        "## 汇总",
        "",
        "| 项目 | 数值 |",
        "|------|------|",
        f"| LLM 调用次数 | {len(entries)}（成功 {len(ok_calls)} / 失败 {len(fail_calls)}） |",
        f"| 输入 token | {total_prompt:,} |",
        f"| 输出 token | {total_completion:,} |",
        f"| 总 token | {total_tokens:,}{'（含估算）' if estimated else ''} |",
    ]
    if backends:
        lines += ["", "## 使用模型", "", "| 后端 · 模型 | 调用 | 成功 | token | 耗时 |",
                  "|------|------|------|------|------|"]
        for key, b in backends.items():
            lines.append(f"| {key} | {b['calls']} | {b['ok']} | {b['tokens']:,} | {b['ms'] / 1000:.1f}s |")

    if results:
        lines += ["", "## 提取结果", ""]
        for r in results:
            lines.append(f"- {r.get('project')}：`{r.get('tail_id')}`")
    else:
        lines += ["", "## 提取结果", "", "- 未识别到项目，提取失败"]

    if entries:
        lines += ["", "## 调用明细", "",
                  "| # | 阶段 | 后端 · 模型 | 状态 | 输入 | 输出 | 耗时 |",
                  "|---|------|------|------|------|------|------|"]
        for i, e in enumerate(entries, 1):
            status = "OK" if e.get("ok") else f"失败：{(e.get('error') or '')[:40]}"
            lines.append(
                f"| {i} | {e.get('stage') or '-'} | {e.get('backend', '?')} · {e.get('model', '')} "
                f"| {status} | {e.get('prompt_tokens', 0):,} | {e.get('completion_tokens', 0):,} "
                f"| {e.get('ms', 0) / 1000:.1f}s |"
            )

    try:
        (out_dir / f"{log_name}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception as e:
        print(f"  [提取日志] 写入失败: {e}")

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------

PROJECT_DIR = VAULT_DIR / "project"
SESSION_LOG_DIR = VAULT_DIR / "project" / "_sessions"   # 原始会话日志
SESSION_PENDING_DIR = VAULT_DIR / "project" / "_pending"  # 待处理的已完结会话

_INVALID_SESSION_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_session_id(session_id: str) -> str:
    """把会话 ID 转成 Windows 文件名安全的形式。

    企业微信的原始 ID 是 wecom:user，冒号在 NTFS 上会被当成备用数据流，
    日志实际写到 0 字节的 wecom 文件里，必须替换掉。
    """
    text = _INVALID_SESSION_CHARS.sub("_", str(session_id or "")).strip().strip(".")
    return text[:120] or "session"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# 事实抽取（M1）：把会话压成可去重、可取代的一行条事实
#
# 与三层提取的分工：三层提取产出的是"项目/会话"粒度的链尾（情景记忆），
# 这里产出的是"一条事实一行"的长期记忆，带 topic 与取代关系。两者并行，
# 事实层负责跨会话的精确召回，链尾负责关系扩展。
# ---------------------------------------------------------------------------

FACTS_DIR = VAULT_DIR / "memory"
ESSAY_DIR_NAME = "随笔"


def _is_essay_path(path: Path) -> bool:
    """memory/随笔/ 存长文想法，不参与事实抽取和检索。"""
    try:
        return ESSAY_DIR_NAME in path.relative_to(FACTS_DIR).parts
    except ValueError:
        return ESSAY_DIR_NAME in path.parts


FACT_DEDUP_THRESHOLD = 0.85   # 同主题内文本相似度超过此值视为同一条
FACT_MAX_CHARS = 120          # 单条事实超过这个长度多半是整段复述，丢弃
COMMITMENTS_FILE = "commitments.json"
# 逾期超过这么多天的 open 承诺，维护时自动作废（当 stale 处理），避免无限堆积。
COMMITMENT_OVERDUE_DROP_DAYS = 21

# 生命周期：turn 随会话结束失效，task 随任务关闭或到期失效，long 只被新事实取代。
# 判定口径：这条事实换到下个会话还需要吗？需要就是 long；只到任务结束就是 task；
# 只到这句话说完就是 turn。拿不准判 task 并给 expiresAt——判高了挤占常驻上下文，
# 判低了最多重问一次。
LIFECYCLES = ("turn", "task", "long")
DEFAULT_LIFECYCLE = "long"    # 旧条目没有 lifecycle 字段时按 long 读
FACT_TOPIC_CAP = 30           # 单主题 long 条目上限，超了把最旧的合并成一条摘要

SYSTEM_EXTRACT_FACTS = """你是一个记忆抽取器。从对话里抽出**用户明确说出或确认**的事实，每条一行陈述句。

只输出 JSON，不要任何其他文字：
{"facts":[{"text":"一行陈述句","topic":"主题/子主题","confidence":"stated","lifecycle":"long","expires":"2026-12-05"}]}

规则：
- 只抽长期成立的事实：身份、偏好、习惯、项目设定、决定、纠正。寒暄、提问、助手的建议都不抽。
- 用户说"我养了只狗"→抽；用户问"我养狗了吗"→不抽。
- 用户纠正旧说法（"之前说养猫是搞错了"）→把纠正后的事实抽出来，text 写纠正后的状态。
- **习惯性行为一定要抽**，哪怕它顺带出现在选购/购物话题里：
  "我每天吃鱼油""一直在喝牛奶""正在补 omega-3""钙片一天两片"都是 long 习惯事实，
  topic 归 健康/补剂 或 健康/饮食。这类事实是回答"我平时怎么吃"的底料，漏了就会失忆。
- 区分意向与习惯：「考虑买/打算买/在比较」是意向，不抽成习惯；「已经买了/正在用/每天吃」才是习惯。
- text 用第三人称陈述句，不带"我觉得""可能"。长度不超过 60 字。
- topic 用"大类/子类"，如 健康/减脂、项目/cortexia、偏好/沟通。
- confidence 只有两档：用户原话或明确确认是 stated，其余一律 inferred。
- lifecycle 三档，按"换到下个会话还需要吗"判：
  - long：身份、长期偏好、项目设定、习惯。下次、下个月都还成立。
  - task：任务内的约定和顺序，或**进度状态**（见下条）。任务结束或进度推进后就不需要了。
  - turn：只对本次修改有意义的中间决定，如"先把这版写到 03:52 那一稿"。这类通常不该抽，除非用户明确要求记住。
  - 拿不准就判 task。
- **进度型事实**：当对话里出现"某个项目/任务推进到哪一步了"的状态时，抽一条 task 事实，
  格式是"<对象> 的 <阶段> 已完成/进行中/未开始"。这类事实的价值是让搁置的话题再聊时能接上。
  例：
  - "Cortexia 的 M1 事实层已完成，M2 读取分层未开始。" → task，expires 给一个合理期限（如两周后）
  - "减脂计划进行到第 3 周，体脂 18%。" → task
  - "论文文献综述部分写完了，实验部分还没动。" → task
  进度型事实必须带 expires（默认两周后），到期没继续推进就自动清掉，避免永久占用。
  只有用户明确说了进度才抽；助手总结的进度不算。
- 以下一律不抽，哪怕用户说了：密码、令牌、API key、连接串等凭据；对他人的人格评价；一次性的临时状态（此刻在做什么、几点吃饭）；外部系统随时能查到的实时值（余额、未读数、日程），这类只记"去哪查"。
- 没有可抽的事实就输出 {"facts":[]}。"""

SYSTEM_EXTRACT_COMMITMENTS = """你是一个承诺抽取器。从对话里抽出**用户本人明确答应要亲自去做、且能判定什么时候算完**的事。

只输出 JSON，不要任何其他文字：
{"commitments":[{"text":"要做什么","due":"2026-11-29T23:59:00+08:00"}]}

规则：
- 只抽**用户本人说要做的**。助手建议"你可以试试测腰围"、助手列出的待办清单，都不抽。
- **给助手派活的指令一律不抽**。用户对助手说"继续改板""持续迭代""修一下这个问题"
  "驱动你一直做到 X""看守一轮""盯着一轮""帮我确认/查看/检查一下 X"这类，是在安排
  助手干活，不是用户自己的承诺。哪怕用了"我让你""我们继续"也不抽。
- **开放式、没有明确终点的事不抽**。"持续迭代项目""自行选择方向""继续改进""开始下一步
  探索"都没有"做完"的判定标准，不算承诺。承诺必须是一件具体、可判定完成的事
  （有明确动作和对象，比如"明天交报告""周五前把代码推上去"）。
- 只有"要做什么、什么时候算完"两样齐了才抽。意向不进：「我打算看看」「也许可以试试」不抽。
- **对话里已经做完的事不抽**。用户或助手已经完成、交付、确认完成的，不要再抽成承诺。
- 用户说"明天给你补上例子"→抽，due 是明天 23:59。
- 用户说"回头再说"→不抽，没有期限也没有明确承诺。
- due 用 ISO 8601 带时区，且必须是**晚于今天的将来时间**。用户说了期限就用用户的；
  用户没说期限但确实是承诺，按次日 23:59 兜底，**这时不要**在 text 里加"无明确期限"
  ——既然给了兜底期限，就按有期限处理。**不要臆造过去的日期**（过去日期会被直接丢弃）。
- text 用"动词 + 对象"的短句，不超过 40 字。不要写"用户"开头。
- 没有可抽的承诺就输出 {"commitments":[]}。"""

SYSTEM_MERGE_COMMITMENTS = """下面是从一段长对话的不同片段里抽出的承诺，可能有重复（同一件事被不同片段各抽了一次）。

只输出 JSON，不要任何其他文字：
{"commitments":[{"text":"要做什么","due":"2026-11-29T23:59:00+08:00"}]}

规则：
- 语义相同的合并成一条。比如"测腰围""量腰围""空腹测腰围"是同一件事，只留一条，
  text 取最完整的那条。
- 合并时 due 取最早的那个（同一件事，谁先说期限用谁的）。
- 不改变原意，不新增原文没有的承诺。
- 没有重复就原样返回。"""

SYSTEM_RECONCILE_COMMITMENTS = """下面是用户之前挂着的一批待办承诺，以及刚刚结束的一段对话。
判断每条承诺是否已经在这段对话里**完成或被用户明确放弃**。

只输出 JSON，不要任何其他文字：
{"done":["cm_20261201_01"],"dropped":["cm_20261201_02"]}

规则：
- 只有对话里确实有完成/交付的证据才放进 done：用户明确说做完了、助手实际完成且被认可、
  结果已经产出并交付。只是又提了一嘴、计划还没做，不放。
- 用户明确表示不做了/改主意了/不需要了 → 放进 dropped。
- 拿不准就不动，不要猜。宁可漏标也不要误关。
- 只填清单里出现过的 id，不要编造 id。
- 没有就输出 {"done":[],"dropped":[]}。"""

SYSTEM_SUMMARIZE_FACTS = """下面是关于同一主题的一批事实条目，有的重复、有的过时、有的只是细节补充。
请把它们压缩成一段简洁的摘要，保留关键信息和最新状态。

只输出 JSON，不要任何其他文字：
{"summary":"一段不超过 200 字的摘要"}

规则：
- 合并重复的表述。同一个事实说了三遍，摘要里只说一遍。
- 保留具体数值、决定、状态（"已实现""未开始""采用方案B"这类）。
- 丢弃过时的中间状态，只留最新结论。
- 用陈述句，不要分点，不要"用户"以外的称呼。
- 摘要要能独立读懂，不依赖原文。"""


def _facts_path(topic: str) -> Path:
    """topic -> memory/<大类>/<子类>.md，路径即索引。"""
    parts = [p.strip() for p in re.split(r"[/／\\]", topic or "未分类") if p.strip()]
    parts = [p for p in parts if p not in (".", "..")]
    if not parts:
        parts = ["未分类"]
    # 去掉路径分隔符和非法字符，防止 topic 里带 ../ 之类越界
    safe = [re.sub(r'[\\:*?"<>|\s.]+', "-", p).strip("-")[:40] or "未分类" for p in parts[:3]]
    return FACTS_DIR.joinpath(*safe[:-1], safe[-1] + ".md")


def _norm_fact_text(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip().lower())


def _fact_similarity(a: str, b: str) -> float:
    """字符二元组 Jaccard，够用且不引第三方依赖。"""
    a, b = _norm_fact_text(a), _norm_fact_text(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ga = {a[i:i + 2] for i in range(len(a) - 1)} or {a}
    gb = {b[i:i + 2] for i in range(len(b) - 1)} or {b}
    return len(ga & gb) / len(ga | gb)


_FACT_LINE_RE = re.compile(
    r"^- (.+?)（(mem_\w+)，(\d{4}-\d{2}-\d{2})，(stated|inferred)"
    r"(?:，(turn|task|long))?(?:，到期 (\d{4}-\d{2}-\d{2}))?(?:，(candidate))?(，pinned)?）\s*$"
)

# 不记清单的兜底：提示词拦不住的凭据形态，落盘前再扫一遍
_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password|passwd|pwd)\b\s*[:=：]\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}"),
    re.compile(r"(?i)\b(?:mongodb|mysql|postgres|redis|amqp)://\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


def _looks_like_secret(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_PATTERNS)


def _read_facts(path: Path) -> list[dict]:
    if not path.exists():
        return []
    facts = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            m = _FACT_LINE_RE.match(line.strip())
            if m:
                facts.append({
                    "text": m.group(1),
                    "id": m.group(2),
                    "date": m.group(3),
                    "confidence": m.group(4),
                    "lifecycle": m.group(5) or DEFAULT_LIFECYCLE,
                    "expires": m.group(6) or "",
                    "candidate": bool(m.group(7)),
                    "pinned": bool(m.group(8)),
                })
    except Exception:
        return []
    return facts


def _format_fact_line(fact: dict, fid: str, today: str) -> str:
    """一条事实的落盘格式。lifecycle 为 long 且无到期时不写，保持旧格式可读。

    candidate 条目带 candidate 标记：落盘但不进召回，等二次出现或用户确认。
    """
    lc = fact.get("lifecycle") or DEFAULT_LIFECYCLE
    parts = [fid, today, fact["confidence"]]
    if lc != DEFAULT_LIFECYCLE:
        parts.append(lc)
    line = f"- {fact['text']}（{'，'.join(parts)}"
    if fact.get("expires"):
        line += f"，到期 {fact['expires']}"
    if fact.get("candidate"):
        line += "，candidate"
    if fact.get("pinned"):
        line += "，pinned"
    return line + "）"


def _next_fact_id(path: Path, date: str = "") -> str:
    """生成事实 id。取文件里当天最大序号 +1，避免与已有条目重号。

    date: YYYY-MM-DD，id 前缀用它；不传用当天。导入历史对话时 id 日期要和
    事实日期一致，否则时间轴上 id 和日期对不上。
    """
    day = date.replace("-", "") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or "") \
        else datetime.now().strftime("%Y%m%d")
    prefix = f"mem_{day}_"
    max_n = 0
    for f in _read_facts(path):
        fid = f["id"]
        if fid.startswith(prefix):
            try:
                max_n = max(max_n, int(fid[len(prefix):]))
            except ValueError:
                pass
    return f"{prefix}{max_n + 1:02d}"


def _history_path(topic: str) -> Path:
    p = _facts_path(topic)
    return FACTS_DIR / "history" / p.relative_to(FACTS_DIR)


def _facts_guard() -> WriteGuard:
    """按当前 FACTS_DIR 取写入守卫（测试会重设 FACTS_DIR，不能模块级缓存）。

    首次运行时把现有事实文件登记为基线，避免历史文件被误判成手改；
    顺带补完上次中断留下的 journal。
    """
    base = Path(FACTS_DIR)
    try:
        journal_recover(base)
    except Exception:
        pass
    guard = WriteGuard(base)
    if not guard.state_path.exists():
        seeds: list[Path] = []
        if base.exists():
            seeds = [p for p in base.rglob("*.md") if "history" not in p.parts]
        cp = base / COMMITMENTS_FILE
        if cp.exists():
            seeds.append(cp)
        guard.ensure(seeds)
    return guard


def _confirm_fact_line(path: Path, fid: str, guard: WriteGuard | None = None) -> bool:
    """去掉指定事实行的 candidate 标记（转正）。文件不存在或没这行返回 False。"""
    if not path.exists():
        return False
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return False
    changed = False
    for i, ln in enumerate(lines):
        if fid in ln and "，candidate" in ln:
            lines[i] = ln.replace("，candidate", "", 1)
            changed = True
            break
    if not changed:
        return False
    new_text = "\n".join(lines) + "\n"
    atomic_write_text(path, new_text)
    (guard or _facts_guard()).record_write(path, new_text)
    return True


def list_candidates() -> list[dict]:
    """列出所有候选事实（未转正，不参与召回）。"""
    if not Path(FACTS_DIR).exists():
        return []
    out: list[dict] = []
    for path in Path(FACTS_DIR).rglob("*.md"):
        if "history" in path.parts or _is_essay_path(path):
            continue
        topic = path.relative_to(FACTS_DIR).with_suffix("").as_posix()
        for f in _read_facts(path):
            if f.get("candidate"):
                out.append({**f, "topic": topic, "path": path})
    out.sort(key=lambda f: (f.get("date", ""), f.get("id", "")))
    return out


def confirm_candidates(fids: list[str] | None = None) -> dict:
    """用户确认候选事实转正。fids 为 None 表示全部确认。

    返回 {"confirmed": n, "missing": [未找到的 id]}。
    """
    guard = _facts_guard()
    cands = list_candidates()
    if fids is None:
        targets = [c["id"] for c in cands]
    else:
        targets = [fid for fid in fids if fid]
    by_id = {c["id"]: c for c in cands}
    done = 0
    missing: list[str] = []
    for fid in targets:
        c = by_id.get(fid)
        if not c:
            missing.append(fid)
            continue
        if _confirm_fact_line(c["path"], fid, guard):
            done += 1
        else:
            missing.append(fid)
    return {"confirmed": done, "missing": missing}


FACT_CHUNK_CHARS = 8000   # 单次抽取的会话窗口；长会话按 user 边界切块逐块抽
CHUNK_INTERVAL = 1.5      # 分块之间的间隔秒数，降低触发 LLM 限流的概率


def _parse_fact_json(raw: str) -> list[dict]:
    """解析 LLM 返回的事实 JSON。失败返回空列表。"""
    if not raw or raw.startswith("ERROR:"):
        return []
    data = None
    try:
        data = json.loads(raw.strip())
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
    if not isinstance(data, dict):
        return []
    out = []
    for f in data.get("facts") or []:
        if not isinstance(f, dict):
            continue
        text = (f.get("text") or "").strip()
        if not text or len(text) > FACT_MAX_CHARS:
            continue
        if _looks_like_secret(text):
            continue
        conf = f.get("confidence")
        lc = f.get("lifecycle")
        lifecycle = lc if lc in LIFECYCLES else "task"
        expires = (f.get("expires") or "").strip()
        # 只接受 YYYY-MM-DD 形态，其它一律忽略
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires):
            expires = ""
        # task 型事实没给到期时间时，兜底两周后——避免永久占用
        if lifecycle == "task" and not expires:
            expires = (datetime.now() + timedelta(days=14)).strftime("%Y-%m-%d")
        out.append({
            "text": text,
            "topic": (f.get("topic") or "未分类").strip(),
            "confidence": "stated" if conf == "stated" else "inferred",
            "lifecycle": lifecycle,
            "expires": expires,
        })
    return out


def extract_facts(session_text: str, tier: str = "fast") -> list[dict]:
    """LLM 抽取候选事实。长会话按 user 边界切块逐块抽，再合并去重。

    只取末尾 N 字符会漏掉长会话前半段的事实（一次 355 轮的导入会话，
    末尾 8000 字符只覆盖 4 轮）。

    跨块去重：精确相同 + 相似度 >= 阈值。同一件事在不同块里措辞不同
    （"用户在做 Cortexia 项目" / "用户的项目叫 Cortexia"），精确去重拦不住。
    """
    if not session_text or len(session_text.strip()) < 20:
        return []
    chunks = _split_session_blocks(session_text, FACT_CHUNK_CHARS)
    out: list[dict] = []
    for i, chunk in enumerate(chunks):
        if i > 0:
            time.sleep(CHUNK_INTERVAL)
        for f in _parse_fact_json(_call_llm(SYSTEM_EXTRACT_FACTS, chunk, tier)):
            # 与已收集的同类事实比对：同主题内相似度超阈值就跳过
            dup = next(
                (e for e in out
                 if e["topic"] == f["topic"]
                 and _fact_similarity(e["text"], f["text"]) >= FACT_DEDUP_THRESHOLD),
                None,
            )
            if dup:
                continue
            out.append(f)
    return out


_JUNK_COMMITMENT_PATTERNS = [
    r"持续迭代", r"继续迭代", r"持续改进", r"一直迭代",
    r"(自行|自主|自选)[^，。,；]{0,8}方向",
    r"驱动\s*[Cc]ortexia",
    r"看守一轮", r"盯着一轮",
    r"继续改板", r"持续改板", r"继续[^，。]{0,8}改板子", r"一直改板",
    r"修复[^，。]{0,24}(过程中|改板)[^，。]{0,16}(发现)[^，。]{0,16}(工具|代码|机制)",
    r"修复工具[/、,，]?代码[/、,，]?机制",
    r"开始下一步实验", r"开始下一步",
    r"确认[^，。]{0,12}卡死", r"查看[^，。]{0,12}persisted",
    r"检查[^，。]{0,12}persisted", r"确认[^，。]{0,12}set_pour",
    r"查看[^，。]{0,10}drc_config",
]
_JUNK_COMMITMENT_RE = re.compile("|".join(_JUNK_COMMITMENT_PATTERNS), re.I)


def is_junk_commitment(text: str) -> bool:
    """判断一条承诺是不是「对助手派活的开放式指令」而非用户本人的可完成承诺。

    这类条目（持续迭代项目/自行选择方向/驱动 Cortexia 继续改板/看守一轮…）
    是 Cortexia 从对话里把自己的下一步当成了用户承诺，只会无限堆积。
    """
    return bool(_JUNK_COMMITMENT_RE.search(text or ""))


def _clean_commitment_due(due: str, today: str | None = None) -> str:
    """校验 LLM 给的 due：过去的日期或荒诞远期直接丢弃（返回空，由调用方兜底次日）。

    LLM 抽历史对话时常臆造过去日期（如 2025-01-01、上月某天），留着只会变成
    永远消不掉的逾期条目。返回空串时 add_commitments 会按次日 23:59 兜底。
    """
    due = (due or "").strip()
    if not due:
        return ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", due)
    if not m:
        return ""
    today = today or datetime.now().strftime("%Y-%m-%d")
    if m.group(0) < today:  # 过去日期
        return ""
    try:
        year = int(m.group(1))
    except ValueError:
        return ""
    if year > datetime.now().year + 3:  # 荒诞远期
        return ""
    return due


def _parse_commitment_json(raw: str) -> list[dict]:
    if not raw or raw.startswith("ERROR:"):
        return []
    data = None
    try:
        data = json.loads(raw.strip())
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
    if not isinstance(data, dict):
        return []
    out = []
    for c in data.get("commitments") or []:
        if not isinstance(c, dict):
            continue
        text = (c.get("text") or "").strip()
        if not text or len(text) > 80:
            continue
        if is_junk_commitment(text):
            continue
        out.append({"text": text, "due": _clean_commitment_due(c.get("due") or "")})
    return out


def extract_commitments(session_text: str, tier: str = "fast") -> list[dict]:
    """LLM 抽取承诺。长会话按 user 边界切块逐块抽，再全局归并去重。

    承诺是短句（"测腰围""量腰围"），字符二元组 Jaccard 对短句不敏感，
    相似度去重拦不住同义改写。所以分两步：分块抽 → 一次 LLM 归并。
    """
    if not session_text or len(session_text.strip()) < 20:
        return []
    chunks = _split_session_blocks(session_text, FACT_CHUNK_CHARS)
    raw_out: list[dict] = []
    for i, chunk in enumerate(chunks):
        if i > 0:
            time.sleep(CHUNK_INTERVAL)
        raw_out.extend(_parse_commitment_json(_call_llm(SYSTEM_EXTRACT_COMMITMENTS, chunk, tier)))
    if len(raw_out) <= 1:
        return raw_out

    # 全局归并：把候选列表交给 LLM 去重
    listing = json.dumps(raw_out, ensure_ascii=False)
    merged = _parse_commitment_json(_call_llm(SYSTEM_MERGE_COMMITMENTS, listing, tier))
    # 归并失败（LLM 不可用/解析失败）就退回原始列表，不丢数据
    return merged if merged else raw_out


def write_facts(facts: list[dict], source_ref: str = "chat",
                fact_date: str = "") -> dict:
    """五步写入：归一 → 去重 → 冲突取代 → 落盘 → 回读校验。

    fact_date: 事实的日期（YYYY-MM-DD）。导入的历史对话用它标原始日期，
    不传则用当天。时间轴视图靠这个日期聚合。

    candidate 态：agent 新抽出的不确定事实（confidence=inferred，或显式
    candidate=True）先标候选，不参与召回；同主题再次出现（相似度达阈值）
    或用户确认后转正。stated 事实直接生效。

    返回 {"written", "merged", "promoted", "superseded", "dropped_turn", "failed"}。
    turn 层不落盘——那是中间过程，会话结束即丢。
    """
    stats = {"written": 0, "merged": 0, "promoted": 0, "superseded": 0,
             "dropped_turn": 0, "failed": 0}
    today = fact_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", fact_date or "") \
        else datetime.now().strftime("%Y-%m-%d")
    guard = _facts_guard()
    for fact in facts:
        try:
            if _looks_like_secret(fact.get("text", "")):
                continue
            if fact.get("lifecycle") == "turn":
                stats["dropped_turn"] += 1
                continue
            if not str(fact.get("topic") or "").strip():
                continue
            path = _facts_path(fact["topic"])
            _ensure_dir(path.parent)
            existing = _read_facts(path)

            # 去重：同主题内相似度超阈值，不新增。
            # 已有条目是候选 → 同一事实二次出现，转为正式。
            dup = next((e for e in existing
                        if _fact_similarity(e["text"], fact["text"]) >= FACT_DEDUP_THRESHOLD), None)
            if dup:
                if dup.get("candidate") and not guard.is_user_modified(path) \
                        and _confirm_fact_line(path, dup["id"], guard):
                    stats["promoted"] += 1
                else:
                    stats["merged"] += 1
                continue

            # candidate 判定：显式 candidate 优先；否则 inferred 先当候选，
            # stated 直接生效。pinned 一律直接生效。
            is_candidate = fact.get("candidate")
            if is_candidate is None:
                is_candidate = fact.get("confidence") != "stated"
            if fact.get("pinned"):
                is_candidate = False
            is_candidate = bool(is_candidate)

            # 冲突：新事实与旧事实相似度落在 [0.5, 阈值)，视为改口。
            # 候选事实不取代正式事实——不确定的新说法不该顶掉已确认的旧说法。
            superseded = []
            if not is_candidate:
                for e in existing:
                    if e.get("candidate"):
                        continue
                    sim = _fact_similarity(e["text"], fact["text"])
                    if 0.5 <= sim < FACT_DEDUP_THRESHOLD:
                        superseded.append(e)

            fid = _next_fact_id(path, today)
            line_fact = dict(fact)
            line_fact["candidate"] = is_candidate
            line = _format_fact_line(line_fact, fid, today)
            lines = []
            if path.exists():
                lines = path.read_text(encoding="utf-8").splitlines()
            if not lines:
                lines = [f"# {fact['topic']}", ""]
            lines.append(line)
            user_edited = guard.is_user_modified(path)
            if user_edited:
                # 用户手改过的文件只追加，不删用户的行，也不把旧条移入 history
                superseded = []
            elif superseded:
                lines = [ln for ln in lines
                         if not any(e["id"] in ln for e in superseded)]
            new_text = "\n".join(lines) + "\n"

            changes: dict[Path, str] = {path: new_text}
            if superseded:
                hpath = _history_path(fact["topic"])
                _ensure_dir(hpath.parent)
                hlines = hpath.read_text(encoding="utf-8").splitlines() \
                    if hpath.exists() else [f"# {fact['topic']}（历史）", ""]
                for e in superseded:
                    hlines.append(f"- {e['text']}（{e['id']}，{e['date']}，{e['confidence']}）"
                                  f" → 被 {fid} 取代（{today}）")
                changes[hpath] = "\n".join(hlines) + "\n"
            # 正文和历史作为一个 journal 事务写，中途崩溃下次访问补完
            journal_write(FACTS_DIR, changes)

            # 回读校验：新行必须在文件里
            if line not in path.read_text(encoding="utf-8"):
                stats["failed"] += 1
                continue
            # 已手改的文件保持 user_edited 标记，后续自动整理仍跳过它
            guard.record_write(path, new_text, user_edited=True if user_edited else None)
            if superseded:
                stats["superseded"] += len(superseded)

            stats["written"] += 1
        except Exception as e:
            print(f"  [facts] 写入失败: {e}")
            stats["failed"] += 1
    return stats


# 事实主题索引：每个记忆主题文件归到同一套生活面（cortexia_hubs 的 LLM 分类）。
# 查询先映射到生活面，再带出该面下的事实文件。这比"让 LLM 直接挑文件"稳：
# 问饮食时，"健康"面下的补剂、体脂、健身会一起出来。
FACT_HUB_INDEX_PATH = FACTS_DIR / ".fact_hub_index.json"
FACT_INDEX_VERSION = 1


def _fact_topic_text(path: Path) -> str:
    rel = path.relative_to(FACTS_DIR).with_suffix("").as_posix()
    facts = [f for f in _read_facts(path) if not f.get("candidate")][:8]
    body = "\n".join(f["text"] for f in facts)
    return f"{rel}\n{body}"


def _fact_index_path() -> Path:
    """索引文件按当前 FACTS_DIR 动态取（测试会重设 FACTS_DIR）。"""
    return Path(FACTS_DIR) / ".fact_hub_index.json"


def _load_fact_index() -> dict:
    try:
        data = json.loads(_fact_index_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get("version") != FACT_INDEX_VERSION:
        return {}
    topics = data.get("topics")
    return topics if isinstance(topics, dict) else {}


def _save_fact_index(topics: dict) -> None:
    try:
        atomic_write_text(_fact_index_path(), json.dumps(
            {"version": FACT_INDEX_VERSION, "topics": topics},
            ensure_ascii=False, indent=2))
    except Exception:
        pass


def _ensure_fact_hub_index(topic_files: list[tuple[str, Path]]) -> dict[str, list[str]]:
    """确保每个事实主题都有生活面标签。缺的交给 LLM 批量补，结果落盘。"""
    stored = _load_fact_index()
    index: dict[str, list[str]] = {}
    pending: list[tuple[str, Path]] = []
    for rel, path in topic_files:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        row = stored.get(rel)
        if isinstance(row, dict) and row.get("mtime") == mtime:
            hubs = row.get("hubs")
            index[rel] = list(hubs) if isinstance(hubs, list) else []
        else:
            pending.append((rel, path))
    if not pending:
        return index

    try:
        from cortexia_hubs import classify_items, hub_names, load_store
    except Exception:
        return index

    store = load_store()
    # 事实层只复用链图已经长出来的生活面，不再自己发明新面，避免两边漂移
    allow_new = not hub_names(store)
    for start in range(0, len(pending), 25):
        batch = pending[start:start + 25]
        items = [{"id": rel, "text": _fact_topic_text(path)}
                 for rel, path in batch]
        got = classify_items(items, store, allow_new=allow_new)
        for rel, path in batch:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0
            hubs = got.get(rel) or []
            index[rel] = hubs
            stored[rel] = {"hubs": hubs, "mtime": mtime}
    _save_fact_index(stored)
    return index


def collect_facts(vault_dir: Path, message: str, max_facts: int = 8) -> list[dict]:
    """按消息路由挑选事实文件，返回结构化事实列表（含 topic/id/confidence/lifecycle 等）。

    与 build_facts_block 共用同一套选文件逻辑（主题路径命中 → 生活面补全 → 正文兜底）。
    返回的事实保留 candidate 标记：调用方决定是否展示（build_facts_block 会过滤候选）。
    """
    del vault_dir  # 兼容旧签名，实际用模块级 FACTS_DIR
    try:
        from cortexia_note_search import rule_query_tokens
    except Exception:
        return []
    tokens = rule_query_tokens(message)
    if not tokens:
        return []
    files = sorted(FACTS_DIR.rglob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if FACTS_DIR.exists() else []

    def _eligible(p: Path) -> bool:
        if "history" in p.parts or _is_essay_path(p):
            return False
        return p.relative_to(FACTS_DIR).as_posix() != L0_PROFILE_REL

    picked: list[Path] = []
    seen: set[Path] = set()
    for p in files:
        if not _eligible(p):
            continue
        rel = p.relative_to(FACTS_DIR).with_suffix("").as_posix().lower()
        if any(len(t) >= 2 and t in rel for t in tokens) and p not in seen:
            picked.append(p)
            seen.add(p)

    # 生活面补全：事实主题也归到同一套面，查询命中哪个面就带出该面的事实文件。
    topic_files = [(p.relative_to(FACTS_DIR).with_suffix("").as_posix(), p)
                   for p in files if _eligible(p)]
    hub_index = _ensure_fact_hub_index(topic_files)
    try:
        from cortexia_hubs import classify_query

        query_hubs = set(classify_query(message))
    except Exception:
        query_hubs = set()
    if query_hubs:
        for rel, p in topic_files:
            if p in seen:
                continue
            if set(hub_index.get(rel) or []) & query_hubs:
                picked.append(p)
                seen.add(p)

    # 正文兜底：路径没命中时，按事实正文的 token 重合挑
    if not picked:
        scored: list[tuple[int, Path]] = []
        for p in files:
            if not _eligible(p):
                continue
            hits = sum(
                1 for f in _read_facts(p)
                if not f.get("candidate")
                and any(len(t) >= 2 and t in f["text"].lower() for t in tokens)
            )
            if hits:
                scored.append((hits, p))
        scored.sort(key=lambda x: x[0], reverse=True)
        picked = [p for _, p in scored[:2]]

    if not picked:
        return []
    picked = picked[:L1_MAX_FILES]

    out: list[dict] = []
    used = 0
    for p in picked:
        topic = p.relative_to(FACTS_DIR).with_suffix("").as_posix()
        facts = [f for f in _read_facts(p) if not f.get("pinned")]
        for f in facts[-max_facts:]:
            cost = _estimate_tokens(f["text"])
            if used + cost > L1_TOKEN_BUDGET:
                break
            item = dict(f)
            item["topic"] = topic
            out.append(item)
            used += cost
    return out


def build_facts_block(vault_dir: Path, message: str, max_facts: int = 8) -> str:
    """按消息命中的主题加载事实（L1），作为问答上下文。

    三层选择，从精确到宽：
      1. 主题路径命中：消息分词出现在哪个主题文件路径里；
      2. LLM 语义路由：让模型按语义从主题清单里挑相关文件，跨目录把
         "问饮食要想起补剂"这类词面够不到的事实带出来；
      3. 正文兜底：前两层都没命中时，按事实正文里的 token 重合挑最近的。
    一个主题都没命中就不注入，避免把无关事实塞进上下文。

    L1 预算：最多 8 个文件、3200 token。pinned 条目已在 L0 里，这里跳过避免重复；
    candidate 候选事实不注入（未确认）。
    """
    try:
        items = [f for f in collect_facts(vault_dir, message, max_facts)
                 if not f.get("candidate")]
    except Exception:
        return ""
    if not items:
        return ""
    lines: list[str] = []
    current = None
    for f in items:
        topic = f.get("topic") or ""
        if topic != current:
            current = topic
            lines.append(f"【{topic}】")
        lines.append(f"- {f['text']}")
    if not lines:
        return ""
    return "关于用户的已知事实（来自历史会话，可直接使用）：\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# L0/L1 分层加载（M2）
#
# L0 = 常驻：about-user/profile.md + 所有 pinned 条目，每轮都进上下文。
# L1 = 按主题命中：build_facts_block 按消息路由加载。
# 预算是成本约束：常驻越少，留给推理的空间越大。
# ---------------------------------------------------------------------------

L0_PROFILE_REL = "about-user/profile.md"
L0_TOKEN_BUDGET = 800      # L0 常驻上限
L1_TOKEN_BUDGET = 3200     # L1 单次命中上限
L1_MAX_FILES = 8           # L1 最多加载几个主题文件


def _estimate_tokens(text: str) -> int:
    """粗估 token 数：中文约 1 字 1 token，英文约 4 字符 1 token。

    不引 tiktoken（依赖重），这个估算对预算控制够用。
    """
    if not text:
        return 0
    cjk = sum(1 for c in text if "一" <= c <= "鿿")
    other = len(text) - cjk
    return cjk + other // 4


def build_l0_block(vault_dir: Path) -> str:
    """构建 L0 常驻块：身份画像 + 所有 pinned 条目。

    预算 800 token，超了按条目顺序截断（profile 优先，pinned 按日期新到旧）。
    """
    parts: list[str] = []

    # 1. 身份画像文件
    profile_path = FACTS_DIR / L0_PROFILE_REL
    if profile_path.exists():
        try:
            body = profile_path.read_text(encoding="utf-8").strip()
            # 去掉 markdown 标题行，保留正文
            body = "\n".join(ln for ln in body.splitlines() if not ln.startswith("#")).strip()
            if body:
                parts.append(body)
        except Exception:
            pass

    # 2. 所有 pinned 条目（跨主题）
    pinned: list[dict] = []
    if FACTS_DIR.exists():
        for p in FACTS_DIR.rglob("*.md"):
            if "history" in p.parts or _is_essay_path(p):
                continue
            for f in _read_facts(p):
                if f.get("pinned") and not f.get("candidate"):
                    pinned.append(f)
    pinned.sort(key=lambda f: f["date"], reverse=True)

    lines = list(parts)
    used = _estimate_tokens("\n".join(lines))
    for f in pinned:
        cost = _estimate_tokens(f["text"])
        if used + cost > L0_TOKEN_BUDGET:
            break
        lines.append(f"- {f['text']}")
        used += cost

    if not lines:
        return ""
    return "【L0 常驻】关于用户的核心信息：\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# 承诺表（M1）：承诺与待办不混进事实，单独一张表
#
# 只有"要做什么、什么时候算完"两样齐了才进表。意向不进，否则会话开启会
# 载入一堆永不关闭的条目。
# ---------------------------------------------------------------------------

def _commitments_path() -> Path:
    return FACTS_DIR / COMMITMENTS_FILE


def load_commitments() -> list[dict]:
    p = _commitments_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_commitments(items: list[dict]) -> None:
    p = _commitments_path()
    _ensure_dir(p.parent)
    text = json.dumps(items, ensure_ascii=False, indent=2)
    guard = _facts_guard()
    if guard.is_user_modified(p):
        # 用户手改过的承诺文件先备份再接管，避免直接覆盖用户的修改
        guard.backup_user_file(p)
    atomic_write_text(p, text)
    guard.record_write(p, text, user_edited=False)


def _next_commitment_id(items: list[dict]) -> str:
    today = datetime.now().strftime("%Y%m%d")
    n = sum(1 for c in items if str(c.get("id", "")).startswith(f"cm_{today}"))
    return f"cm_{today}_{n + 1:02d}"


def add_commitments(cands: list[dict], source_ref: str = "chat") -> dict:
    """写入承诺。同文本已存在且未关闭的，不重复新建。

    返回 {"added": n, "merged": n, "junk": n, "failed": n}。
    """
    stats = {"added": 0, "merged": 0, "junk": 0, "failed": 0}
    items = load_commitments()
    now = datetime.now().isoformat(timespec="seconds")
    for c in cands:
        try:
            text = (c.get("text") or "").strip()
            if not text:
                continue
            if is_junk_commitment(text):
                stats["junk"] = stats.get("junk", 0) + 1
                continue
            dup = next((x for x in items
                        if x.get("status") == "open"
                        and _fact_similarity(x.get("text", ""), text) >= FACT_DEDUP_THRESHOLD), None)
            if dup:
                stats["merged"] += 1
                continue
            due = (c.get("due") or "").strip()
            if not due:
                # 没给期限按次日 23:59 兜底。既然给了兜底期限，就不再标"无明确期限"，
                # 否则 text 和 due 自相矛盾。
                tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
                due = f"{tomorrow}T23:59:00+08:00"
            items.append({
                "id": _next_commitment_id(items),
                "text": text,
                "due": due,
                "status": "open",
                "source_ref": source_ref,
                "created_at": now,
                "done_at": None,
            })
            stats["added"] += 1
        except Exception as e:
            print(f"  [commitment] 写入失败: {e}")
            stats["failed"] += 1
    if stats["added"]:
        _save_commitments(items)
    return stats


def open_commitments(limit: int = 5) -> list[dict]:
    """按 due 升序返回未关闭的承诺。会话开启时载入。"""
    items = [c for c in load_commitments() if c.get("status") == "open"]
    items.sort(key=lambda c: c.get("due") or "9999")
    return items[:limit]


def overdue_commitments(now: str | None = None) -> list[dict]:
    """已过 due 但未完成的承诺。不改 status，由晨报标 overdue。"""
    now = now or datetime.now().isoformat(timespec="seconds")
    out = []
    for c in load_commitments():
        if c.get("status") != "open":
            continue
        due = c.get("due") or ""
        if due and due < now:
            out.append(c)
    return out


def update_commitment_status(cid: str, status: str) -> bool:
    """改承诺状态：done / dropped。"""
    if status not in ("done", "dropped"):
        return False
    items = load_commitments()
    for c in items:
        if c.get("id") == cid:
            c["status"] = status
            if status == "done":
                c["done_at"] = datetime.now().isoformat(timespec="seconds")
            _save_commitments(items)
            return True
    return False


def reconcile_commitments(session_text: str, tier: str = "fast",
                          max_chars: int = 8000) -> dict:
    """会话结束时对账：把本轮对话里已经完成/被放弃的 open 承诺标 done/dropped。

    解决"事情做完了但承诺不删"的问题——抽取只负责新建，关账靠这一步。
    LLM 不可用或解析失败时不做任何改动，宁可漏关也不误关。
    """
    stats = {"done": 0, "dropped": 0}
    if not session_text or len(session_text.strip()) < 40:
        return stats
    open_items = [c for c in load_commitments() if c.get("status") == "open"]
    if not open_items:
        return stats
    listing = "\n".join(f"- {c['id']}: {c.get('text', '')}" for c in open_items[:60])
    user = ("【承诺清单】\n" + listing + "\n\n【对话】\n" + session_text[:max_chars])
    raw = _call_llm(SYSTEM_RECONCILE_COMMITMENTS, user, tier)
    if not raw or raw.startswith("ERROR:"):
        return stats
    data = None
    try:
        data = json.loads(raw.strip())
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
    if not isinstance(data, dict):
        return stats
    valid_ids = {c["id"] for c in open_items}
    done_ids = [str(x) for x in (data.get("done") or []) if str(x) in valid_ids]
    drop_ids = [str(x) for x in (data.get("dropped") or []) if str(x) in valid_ids]
    for cid in done_ids:
        if update_commitment_status(cid, "done"):
            stats["done"] += 1
    for cid in drop_ids:
        if update_commitment_status(cid, "dropped"):
            stats["dropped"] += 1
    return stats


def prune_commitments(now: str | None = None,
                      overdue_drop_days: int = COMMITMENT_OVERDUE_DROP_DAYS,
                      drop_junk: bool = True) -> dict:
    """一次性/周期性清理：作废对助手派活的 junk 承诺与长期逾期未动的陈旧承诺。

    - junk：匹配 is_junk_commitment（持续迭代/自行选择方向/驱动 Cortexia…）
    - stale：open 且逾期超过 overdue_drop_days 天
    返回 {"dropped_junk": n, "dropped_stale": n, "kept": n}。
    """
    now_dt = datetime.fromisoformat(now) if now else datetime.now()
    now_iso = now_dt.isoformat(timespec="seconds")
    cutoff = (now_dt - timedelta(days=overdue_drop_days)).strftime("%Y-%m-%d")
    items = load_commitments()
    stats = {"dropped_junk": 0, "dropped_stale": 0, "kept": 0}
    changed = False
    for c in items:
        if c.get("status") != "open":
            continue
        text = c.get("text") or ""
        due = c.get("due") or ""
        if drop_junk and is_junk_commitment(text):
            c["status"] = "dropped"
            c["dropped_at"] = now_iso
            c["dropped_reason"] = "junk"
            stats["dropped_junk"] += 1
            changed = True
            continue
        if due and due[:10] < cutoff:
            c["status"] = "dropped"
            c["dropped_at"] = now_iso
            c["dropped_reason"] = "stale"
            stats["dropped_stale"] += 1
            changed = True
            continue
        stats["kept"] += 1
    if changed:
        _save_commitments(items)
    return stats


def build_commitments_block(limit: int = 5) -> str:
    """会话开启时注入的 open 承诺。没有就不注入。"""
    items = open_commitments(limit)
    if not items:
        return ""
    lines = ["还挂着的承诺（按到期时间排序）："]
    for c in items:
        due = (c.get("due") or "")[:16].replace("T", " ")
        lines.append(f"- {c['text']}（{due} 前）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 每日维护（M1）：压缩同主题条目、清理超期 task、标 overdue
#
# 和晨报同一批跑，07:00 之前跑完。幂等：同一天重复跑结果不变。
# ---------------------------------------------------------------------------

def _summarize_facts(facts: list[dict], tier: str = "fast") -> str:
    """把一批事实交给 LLM 合成一段摘要。失败返回空串。"""
    if not facts:
        return ""
    listing = "\n".join(f"- {f['text']}" for f in facts)
    raw = _call_llm(SYSTEM_SUMMARIZE_FACTS, listing, tier)
    if not raw or raw.startswith("ERROR:"):
        return ""
    try:
        data = json.loads(raw.strip())
        summary = (data.get("summary") or "").strip()
        return summary if summary else ""
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return (json.loads(m.group(0)).get("summary") or "").strip()
            except Exception:
                pass
    return ""


def daily_maintenance(now: str | None = None) -> dict:
    """跑一次维护，返回统计。幂等。

    用户手改过的文件只计数不整篇改写（压缩/删除会丢用户的修改）。
    所有写入走原子写并登记哈希。
    """
    now = now or datetime.now().isoformat(timespec="seconds")
    today = now[:10]
    stats = {"compressed": 0, "dropped_task": 0, "overdue": 0, "kept_long": 0,
             "skipped_user_edited": 0}

    if not FACTS_DIR.exists():
        return stats
    guard = _facts_guard()

    for path in FACTS_DIR.rglob("*.md"):
        if "history" in path.parts or _is_essay_path(path):
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        facts = _read_facts(path)
        if not facts:
            continue
        if guard.is_user_modified(path):
            stats["skipped_user_edited"] += 1
            stats["kept_long"] += sum(1 for f in facts if f["lifecycle"] == "long")
            continue

        def _commit(new_lines: list[str]) -> None:
            text = "\n".join(new_lines) + "\n"
            atomic_write_text(path, text)
            guard.record_write(path, text)

        # 1. 超期 task 条目删除（不进 history——那是任务约定，不是被推翻的事实）
        expired = {f["id"] for f in facts
                   if f["lifecycle"] == "task" and f["expires"] and f["expires"] < today}
        if expired:
            kept = [ln for ln in lines if not any(fid in ln for fid in expired)]
            _commit(kept)
            stats["dropped_task"] += len(expired)

        # 2. 同主题近义条目合并：相似度 >= 0.9 的成簇，保留最早一条，其余删掉。
        # 阈值定在 0.9 只抓几乎完全重复的条目（差标点、差空格）。同义改写（Jaccard
        # 常掉到 0.5）不在这里合并——那是"压缩"该做的事，靠第 3 步的条数上限兜底。
        remaining = [f for f in facts if f["id"] not in expired]
        merged_ids: set[str] = set()
        for i, a in enumerate(remaining):
            if a["id"] in merged_ids:
                continue
            cluster = [b for b in remaining[i + 1:]
                       if b["id"] not in merged_ids
                       and _fact_similarity(a["text"], b["text"]) >= 0.9]
            if cluster:
                for b in cluster:
                    merged_ids.add(b["id"])
                    stats["compressed"] += 1
        if merged_ids:
            new_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                         if not any(fid in ln for fid in merged_ids)]
            _commit(new_lines)

        # 3. 条数上限：同主题 long 条目超过 FACT_TOPIC_CAP 时，把最旧的几条合并成一条摘要。
        # 这是"压缩"的真正兜底——相似度抓不到的近义条目，靠条数上限逼出来。
        # 多删一条给摘要腾位置，保证压缩后总条数 <= CAP。
        alive = [f for f in remaining if f["id"] not in merged_ids]
        long_facts = [f for f in alive if f["lifecycle"] == "long"]
        if len(long_facts) > FACT_TOPIC_CAP:
            overflow = long_facts[:len(long_facts) - FACT_TOPIC_CAP + 1]
            summary_text = _summarize_facts(overflow)
            if not summary_text:
                # LLM 不可用时退回拼接，但至少不丢数据
                summary_text = "；".join(f["text"].rstrip("。") for f in overflow) + "。"
            summary_id = f"mem_{today.replace('-', '')}_sum"
            summary_line = f"- {summary_text}（{summary_id}，{today}，stated，long）"
            drop_ids = {f["id"] for f in overflow}
            new_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                         if not any(fid in ln for fid in drop_ids)]
            # 摘要插在标题后
            if new_lines and new_lines[0].startswith("#"):
                new_lines.insert(1, "")
                new_lines.insert(2, summary_line)
            else:
                new_lines.insert(0, summary_line)
            _commit(new_lines)
            stats["compressed"] += len(overflow)
            alive = [f for f in alive if f["id"] not in drop_ids]
            alive.append({"id": summary_id, "text": summary_text, "lifecycle": "long"})

        stats["kept_long"] += sum(1 for f in alive if f["lifecycle"] == "long")

    # 3. 过期未完成的承诺标 overdue（不改 status，只计数给晨报用）
    stats["overdue"] = len(overdue_commitments(now))
    # 4. 承诺清理：作废 junk（对助手派活的开放指令）与逾期过久的陈旧承诺，避免无限堆积
    try:
        cs = prune_commitments(now, drop_junk=True)
        stats["commit_dropped_junk"] = cs["dropped_junk"]
        stats["commit_dropped_stale"] = cs["dropped_stale"]
        stats["overdue"] = len(overdue_commitments(now))
    except Exception:
        pass
    return stats


def build_maintenance_log(stats: dict, date: str) -> str:
    return json.dumps({"date": date, **stats}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# LLM 辅助函数
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^\s*```[A-Za-z0-9_-]*[ \t]*\r?\n(.*?)\r?\n```\s*$", re.DOTALL)
# 块标量里的续行：缩进比父键深，且不是 "- " 列表项
_BLOCK_CONT_RE = re.compile(r"^(\s+)(?!- )(\S.*)$")
# 块标量里出现 "key: value" 形态（编译器报错、代码片段常见），YAML 会误判成映射
_KEY_VALUE_RE = re.compile(r"^[^\s:：\"'#\[\]{}][^:：\"'#\[\]{}]*\s*:\s")
# 顶层的键（projects: / 其他），续行扫描到这里就停
_TOP_KEY_RE = re.compile(r"^[^\s:#-][^:]*:\s*$")
# 键名后面跟的是列表（`session_parts:` 之类），不是标量正文
_LIST_KEY_RE = re.compile(r"^(?:- )?[^\s:#-][^:]*:\s*$")
# 列表项里的键（`- role: user` / `content: ...`）
_ITEM_KEY_RE = re.compile(r"^(\s*)(- )?([^\s:#-][^:]*?):\s*(\S.*)$")


def _quote_block_scalars(text: str) -> str:
    """把块标量（`key: 正文` 后跟缩进续行）改写成一行的双引号字符串。

    LLM 把会话原文抄进 YAML 时经常不转义，正文里一句
    `main.c(16): error C202: 'P35': undefined identifier`
    就会被 YAML 当成嵌套映射而整份解析失败。这里按缩进把续行收成
    一个引号字符串，parse_llm_yaml 失败时作为兜底再试一次。
    """
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _ITEM_KEY_RE.match(line)
        if not m or _LIST_KEY_RE.match(line):
            out.append(line)
            i += 1
            continue
        indent = len(m.group(1))
        parts = [m.group(4)]
        j = i + 1
        while j < len(lines):
            nxt = lines[j]
            if not nxt.strip():
                j += 1
                continue
            if _TOP_KEY_RE.match(nxt):
                break
            cont = _BLOCK_CONT_RE.match(nxt)
            if not cont or len(cont.group(1)) <= indent:
                break
            # 同缩进的兄弟键（name/confidence/description）或列表项不是续行
            sib = _ITEM_KEY_RE.match(nxt)
            if sib and len(sib.group(1)) == indent:
                break
            # 键名后没值（`session_parts:`）是嵌套结构的开头，不是正文
            if nxt.rstrip().endswith(":"):
                break
            # 列表项里同缩进的 `content:` 是兄弟键，不是续行
            sib2 = re.match(r"^(\s+)([A-Za-z_][\w-]*):\s*\S", nxt)
            if sib2 and len(sib2.group(1)) == indent:
                break
            # 正文里冒号后紧跟空格（`main.c(1): warning`）会被 YAML 当成
            # 键值对，续行一律收进引号
            if _KEY_VALUE_RE.match(nxt.strip()):
                break
            parts.append(nxt.strip())
            j += 1
        body = " ".join(parts)
        # 正文里冒号后跟空格（`main.c(1): warning C318: ...`）YAML 会当成
        # 映射而解析失败，所有块标量正文一律收成双引号字符串。
        prefix = line[: line.index(m.group(4))]
        body = body.replace("\\", "\\\\").replace('"', '\\"')
        out.append(f'{prefix}"{body}"')
        i = j
    return "\n".join(out)


def parse_llm_yaml(text: str):
    """解析 LLM 返回的 YAML。

    提示词里写了"不要用 ```yaml 包裹"，但模型经常照包不误。
    这里先剥掉代码围栏再解析，避免整段输出被当成非法 YAML 丢掉。
    直接解析失败时，再把块标量里未转义的 `key: value` 收成引号字符串重试。
    """
    if not text:
        return None
    cleaned = text.strip()
    m = _FENCE_RE.match(cleaned)
    if m:
        cleaned = m.group(1).strip()
    elif cleaned.startswith("```"):
        # 围栏没闭合（输出被截断），去掉首行围栏再试
        cleaned = cleaned.split("\n", 1)[1].strip() if "\n" in cleaned else ""
    try:
        return yaml.safe_load(cleaned)
    except yaml.YAMLError:
        data = yaml.safe_load(_quote_block_scalars(cleaned))
        # 兜底解析会把同缩进的兄弟键（confidence/description）吞进
        # 上一行的引号里，这里从原文里补回来
        if isinstance(data, dict):
            for p in data.get("projects") or []:
                if isinstance(p, dict):
                    _refill_project_fields(p, cleaned)
                    if isinstance(p.get("confidence"), str):
                        try:
                            p["confidence"] = float(p["confidence"])
                        except ValueError:
                            pass
        return data


def _refill_project_fields(project: dict, text: str) -> None:
    """从 LLM 原始输出里补回被吞掉的 confidence / description。"""
    name = str(project.get("name", ""))[:20]
    if not name:
        return
    lines = text.split("\n")
    for idx, ln in enumerate(lines):
        if name in ln and ln.lstrip().startswith("- name:"):
            for nxt in lines[idx + 1: idx + 8]:
                m = re.match(r"^\s+(confidence|description):\s*(.+)$", nxt)
                if not m:
                    break
                key, val = m.group(1), m.group(2).strip()
                if key == "confidence":
                    try:
                        project.setdefault("confidence", float(val))
                    except ValueError:
                        pass
                else:
                    project.setdefault("description", val)
            return


def _call_llm(system: str, user: str, tier: str = "capable") -> str:
    """统一 LLM 调用（带 failover）。"""
    try:
        cfg = _get_config()
        if not cfg:
            return ""
        return _call_llm_with_failover(cfg, tier, system, user)
    except Exception as e:
        print(f"  [LLM 调用失败] {e}")
        return ""


# ---------------------------------------------------------------------------
# 会话自动保存（逐轮追加）
# ---------------------------------------------------------------------------

def _get_current_session_id() -> str:
    """获取或创建当前的会话 ID（基于文件锁）。"""
    lock_file = SESSION_LOG_DIR / ".session_lock"
    if lock_file.exists():
        try:
            return lock_file.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    sid = datetime.now().strftime("session_%Y%m%d_%H%M%S")
    _ensure_dir(SESSION_LOG_DIR)
    try:
        lock_file.write_text(sid, encoding="utf-8")
    except Exception:
        pass
    return sid


def append_session_turn(vault_dir: Path, role: str, content: str,
                        session_id: str = None) -> str:
    """将一轮对话追加到当前会话日志。

    参数:
        vault_dir: 项目根目录
        role: "user" 或 "assistant"
        content: 对话内容
        session_id: 会话 ID（None 则自动获取/创建）

    返回:
        当前 session_id
    """
    global SESSION_LOG_DIR, SESSION_PENDING_DIR
    SESSION_LOG_DIR = vault_dir / "project" / "_sessions"
    SESSION_PENDING_DIR = vault_dir / "project" / "_pending"

    sid = session_id or _get_current_session_id()
    safe = safe_session_id(sid)
    log_file = _ensure_dir(SESSION_LOG_DIR) / f"{safe}.log"

    timestamp = datetime.now().strftime("%H:%M:%S")
    # 检查是否是新会话（文件为空），加 header
    is_new = not log_file.exists() or log_file.stat().st_size == 0

    with open(log_file, "a", encoding="utf-8") as f:
        if is_new:
            f.write(f"# 会话 {sid}\n")
            f.write(f"# 开始时间: {_timestamp()}\n")
            f.write(f"# {'=' * 40}\n\n")
        f.write(f"### {role} [{timestamp}]\n")
        f.write(f"{content.strip()}\n\n")

    return sid


def finalize_session(vault_dir: Path, session_id: str = None) -> Optional[Path]:
    """完结一个会话：将日志移到待处理队列，等待批量提取。

    返回 pending 目录下的文件路径，或 None（无日志）。
    """
    global SESSION_LOG_DIR, SESSION_PENDING_DIR
    SESSION_LOG_DIR = vault_dir / "project" / "_sessions"
    SESSION_PENDING_DIR = vault_dir / "project" / "_pending"

    sid = session_id or _get_current_session_id()
    safe = safe_session_id(sid)
    log_file = SESSION_LOG_DIR / f"{safe}.log"

    if not log_file.exists() or log_file.stat().st_size == 0:
        return None

    # 追加结束标记
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"# 结束时间: {_timestamp()}\n")

    # 移到 pending 目录
    _ensure_dir(SESSION_PENDING_DIR)
    pending_file = SESSION_PENDING_DIR / f"{safe}.log"
    import shutil
    shutil.copy2(str(log_file), str(pending_file))

    # 清理锁
    lock_file = SESSION_LOG_DIR / ".session_lock"
    if lock_file.exists():
        try:
            lock_file.unlink()
        except Exception:
            pass

    print(f"  [session] 会话已完结，等待提取: {pending_file}")
    return pending_file


def _extract_session_memory(text: str, session_id: str,
                            log_path: Path, tier: str) -> dict:
    """从一段会话同时更新事实层和承诺表。失败返回空统计，不阻断提取。"""
    stats: dict = {"facts": {}, "commitments": {}}
    try:
        fact_date = _session_fact_date(log_path)
        facts = extract_facts(text, tier)
        if facts:
            stats["facts"] = write_facts(
                facts, source_ref=f"chat:{session_id}", fact_date=fact_date)
        commits = extract_commitments(text, tier)
        if commits:
            stats["commitments"] = add_commitments(
                commits, source_ref=f"chat:{session_id}")
        # 对账：本轮里做完/放弃的旧承诺关掉，避免"做了不删"
        stats["reconcile"] = reconcile_commitments(text, tier)
    except Exception as exc:  # noqa: BLE001
        print(f"  [memory] 写入失败: {type(exc).__name__}: {exc}")
    return stats


# ---------------------------------------------------------------------------
# 会话导出：把 _sessions 日志转成干净的 Markdown
# ---------------------------------------------------------------------------

TURN_RE = re.compile(
    r"^###\s+(user|assistant)\s*(?:\[(\d{1,2}:\d{2}(?::\d{2})?)\])?\s*$")
EXPORT_ROLES = {"user": "用户", "assistant": "Cortexia"}


def _session_log_candidates(vault_dir: Path) -> list[Path]:
    base = Path(vault_dir) / "project"
    files: list[Path] = []
    for sub in ("_sessions", "_pending", "_sessions/_archive"):
        directory = base / sub
        if directory.is_dir():
            files.extend(p for p in directory.glob("*.log") if p.is_file())
    return files


def _find_session_log(vault_dir: Path, session_id: str = "") -> Optional[Path]:
    """按会话 ID 找日志；不给 ID 时取 _sessions 里最近修改的一份。"""
    if session_id:
        return _session_log_path(Path(vault_dir), session_id)
    active = Path(vault_dir) / "project" / "_sessions"
    if not active.is_dir():
        return None
    logs = [p for p in active.glob("*.log") if p.is_file()]
    if not logs:
        return None
    return max(logs, key=lambda p: p.stat().st_mtime)


def parse_session_log(path: Path) -> dict:
    """解析会话日志。返回会话元信息和按时间排序的对话轮。"""
    text = path.read_text(encoding="utf-8")
    meta = {
        "session_id": path.stem,
        "started": "",
        "name": "",
        "source": "",
        "project": "",
        "path": str(path),
    }
    turns: list[dict] = []
    role: Optional[str] = None
    turn_time = ""
    buffer: list[str] = []

    def flush() -> None:
        nonlocal role, buffer, turn_time
        if role is not None:
            content = "\n".join(buffer).strip()
            if content:
                turns.append({"role": role, "time": turn_time, "content": content})
        role = None
        buffer = []

    for line in text.splitlines():
        match = TURN_RE.match(line.strip())
        if match:
            flush()
            role = match.group(1)
            turn_time = match.group(2) or ""
            continue
        if role is None:
            stripped = line.strip()
            if stripped.startswith("# 会话 "):
                meta["session_id"] = stripped[len("# 会话 "):].strip() or meta["session_id"]
            elif stripped.startswith("# 开始时间:"):
                meta["started"] = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("# 名称:"):
                meta["name"] = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("# 来源:"):
                meta["source"] = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("# 项目:"):
                meta["project"] = stripped.split(":", 1)[1].strip()
            continue
        buffer.append(line)
    flush()

    meta["turns"] = turns
    return meta


def _hhmm_to_minutes(value: str) -> Optional[int]:
    if not value or not value.strip():
        return None
    parts = value.strip().split(":")
    try:
        hour, minute = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except (TypeError, ValueError):
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return hour * 60 + minute


def _turn_minutes(turn: dict) -> Optional[int]:
    return _hhmm_to_minutes(str(turn.get("time") or ""))


def filter_session_turns(turns: list[dict], from_min: Optional[int] = None,
                         to_min: Optional[int] = None,
                         keyword: str = "") -> list[dict]:
    """按时间窗（可跨午夜）和关键词筛选轮次。"""
    if keyword:
        needle = keyword.lower()
        keep: set[int] = set()
        for index, turn in enumerate(turns):
            if needle not in turn["content"].lower():
                continue
            keep.add(index)
            # 把问题连同紧随的回答一起保留，反之亦然
            if turn["role"] == "user" and index + 1 < len(turns) \
                    and turns[index + 1]["role"] == "assistant":
                keep.add(index + 1)
            if turn["role"] == "assistant" and index > 0:
                keep.add(index - 1)
        turns = [turn for index, turn in enumerate(turns) if index in keep]

    if from_min is None and to_min is None:
        return turns

    def in_range(turn: dict) -> bool:
        minutes = _turn_minutes(turn)
        if minutes is None:
            return True
        if from_min is not None and to_min is not None:
            if from_min <= to_min:
                return from_min <= minutes <= to_min
            return minutes >= from_min or minutes <= to_min
        if from_min is not None:
            return minutes >= from_min
        return minutes <= to_min  # type: ignore[operator]

    return [turn for turn in turns if in_range(turn)]


def _desktop_dir() -> Path:
    # 桌面可能被移到别的盘，注册表里的 User Shell Folders 才是真实位置
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer"
                r"\User Shell Folders",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "Desktop")
            expanded = os.path.expandvars(str(value))
            if expanded:
                path = Path(expanded).expanduser()
                if path.is_dir():
                    return path
        except OSError:
            pass
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    for candidate in (home / "Desktop", home / "OneDrive" / "Desktop",
                      home / "桌面", home / "OneDrive" / "桌面"):
        if candidate.is_dir():
            return candidate
    return home / "Desktop"


def _safe_export_name(text: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(text or "")).strip().strip(".")
    return (cleaned or "session")[:60]


def _default_export_path(title: str, session_id: str, from_time: str,
                         to_time: str) -> Path:
    stem = _safe_export_name(title or session_id)
    stamp = datetime.now().strftime("%Y%m%d")
    suffix = ""
    if from_time or to_time:
        span = f"{from_time or 'start'}-{to_time or 'end'}".replace(":", "")
        suffix = f"-{span}"
    candidate = _desktop_dir() / f"{stem}-{stamp}{suffix}.md"
    counter = 2
    while candidate.exists():
        candidate = _desktop_dir() / f"{stem}-{stamp}{suffix}-{counter}.md"
        counter += 1
    return candidate


def render_session_markdown(meta: dict, turns: list[dict],
                            title: str = "") -> str:
    heading = title or meta.get("name") or f"会话 {meta.get('session_id', '')}"
    questions = sum(1 for turn in turns if turn["role"] == "user")
    lines = [f"# {heading}", ""]
    lines.append(f"> 会话 ID：`{meta.get('session_id', '')}`")
    if meta.get("started"):
        lines.append(f"> 开始时间：{meta['started']}")
    if meta.get("source"):
        lines.append(f"> 来源：{meta['source']}")
    lines.append(f"> 导出时间：{_timestamp()}")
    lines.append(f"> 轮次：{questions} 问 / {len(turns) - questions} 答")
    lines.append("")

    for index, turn in enumerate(turns):
        label = EXPORT_ROLES.get(turn["role"], turn["role"])
        stamp = f" · {turn['time']}" if turn.get("time") else ""
        lines.append(f"### {label}{stamp}")
        lines.append("")
        lines.append(turn["content"])
        lines.append("")
        if index != len(turns) - 1:
            lines.append("---")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def export_session(vault_dir: Path, session_id: str = "", output: str = "",
                   from_time: str = "", to_time: str = "", keyword: str = "",
                   title: str = "") -> dict:
    """把会话日志导出成 Markdown。默认落到桌面。"""
    log_path = _find_session_log(vault_dir, session_id)
    if log_path is None:
        raise FileNotFoundError(
            f"找不到会话日志: {session_id or '(最近会话)'}")

    meta = parse_session_log(log_path)
    from_min = _hhmm_to_minutes(from_time)
    to_min = _hhmm_to_minutes(to_time)
    if (from_time and from_min is None) or (to_time and to_min is None):
        raise ValueError("时间格式应为 HH:MM 或 HH:MM:SS")

    turns = filter_session_turns(meta["turns"], from_min, to_min, keyword)
    if not turns:
        raise ValueError("筛选后没有对话内容")

    markdown = render_session_markdown(meta, turns, title)
    out_path = Path(output).expanduser() if output else _default_export_path(
        title or meta.get("name", ""), meta.get("session_id", ""),
        from_time, to_time)
    if not out_path.is_absolute():
        out_path = Path(vault_dir) / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(markdown, encoding="utf-8")

    return {
        "path": str(out_path),
        "session_id": meta.get("session_id", ""),
        "turns": len(turns),
        "chars": len(markdown),
    }


def list_session_logs(vault_dir: Path, limit: int = 20) -> list[dict]:
    """列出最近的会话日志，供导出前挑选。"""
    rows: list[dict] = []
    for path in _session_log_candidates(vault_dir):
        try:
            meta = parse_session_log(path)
            stat = path.stat()
        except Exception:  # noqa: BLE001
            continue
        preview = ""
        for turn in meta["turns"]:
            if turn["role"] == "user":
                preview = turn["content"].replace("\n", " ")[:80]
                break
        rows.append({
            "session_id": meta.get("session_id", ""),
            "name": meta.get("name", ""),
            "started": meta.get("started", ""),
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="minutes"),
            "turns": len(meta["turns"]),
            "preview": preview,
        })
    rows.sort(key=lambda row: row["modified"], reverse=True)
    return rows[:max(1, limit)]


def cmd_session_export(args, vault_dir: Path) -> None:
    """会话导出：把会话日志转成 Markdown 写盘。"""
    try:
        result = export_session(
            vault_dir,
            session_id=args.session_id or "",
            output=args.output or "",
            from_time=args.from_time or "",
            to_time=args.to_time or "",
            keyword=args.grep or "",
            title=args.title or "",
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"  [导出失败] {exc}")
        sys.exit(1)
    print(f"  [OK] 已导出 {result['turns']} 轮 -> {result['path']}")


def cmd_session_list(args, vault_dir: Path) -> None:
    """列出最近的会话日志。"""
    rows = list_session_logs(vault_dir, limit=args.limit or 20)
    if not rows:
        print("  没有会话日志。")
        return
    for row in rows:
        name = f"（{row['name']}）" if row["name"] else ""
        print(f"  {row['session_id']}{name}  {row['started'] or row['modified']}"
              f"  {row['turns']} 轮  {row['preview']}")


def process_pending_sessions(vault_dir: Path, tier: str = "capable",
                              delete_after: bool = True) -> list[dict]:
    """批量处理所有待处理的会话日志。

    对 _pending 目录中的每个 .log 文件执行三层提取。
    处理完成后可选择删除日志或移回 _sessions 归档。

    返回所有提取结果列表。
    """
    global SESSION_PENDING_DIR, FACTS_DIR
    SESSION_PENDING_DIR = vault_dir / "project" / "_pending"
    FACTS_DIR = vault_dir / "memory"
    pending_dir = _ensure_dir(SESSION_PENDING_DIR)

    log_files = sorted(pending_dir.glob("*.log"))
    if not log_files:
        print("  没有待处理的会话日志。")
        return []

    all_results = []
    print(f"\n  发现 {len(log_files)} 个待处理会话:\n")
    for lf in log_files:
        session_id = lf.stem
        print(f"  +-- 处理: {lf.name}")
        text = lf.read_text(encoding="utf-8")
        if len(text.strip()) < 20:
            print(f"  +--- 跳过（内容过短）")
            if delete_after:
                lf.unlink()
            continue

        # 事实层与承诺表：和三层提取一起更新，失败不影响主流程
        mem = _extract_session_memory(text, session_id, lf, tier)
        fstats = mem.get("facts") or {}
        cstats = mem.get("commitments") or {}
        if fstats.get("written") or fstats.get("merged") or fstats.get("superseded"):
            print(f"  +--- [facts] 新增 {fstats.get('written', 0)}，"
                  f"合并 {fstats.get('merged', 0)}，"
                  f"取代 {fstats.get('superseded', 0)}")
        if cstats.get("added") or cstats.get("merged"):
            print(f"  +--- [commitments] 新增 {cstats.get('added', 0)}，"
                  f"合并 {cstats.get('merged', 0)}")

        results = run_session_extraction(
            vault_dir=vault_dir,
            session_text=text,
            session_id=session_id,
            tier=tier,
            session_ref=str(lf),
            log_name=f"{lf.stem}-提取日志",
        )
        all_results.extend(results)

        # 处理完后删除或归档。提取失败（LLM 断网、识别不到项目）时保留日志，
        # 下次 session-auto 重试，避免一次网络抖动就丢掉整份会话。
        if not results:
            print(f"  +--- 提取失败，保留待重试: {lf.name}")
            continue
        if delete_after:
            lf.unlink()
            print(f"  +--- 已删除: {lf.name}")
        else:
            archive_dir = _ensure_dir(vault_dir / "project" / "_sessions" / "_archive")
            dest = archive_dir / lf.name
            import shutil
            shutil.move(str(lf), str(dest))
            print(f"  +--- 已归档: {dest}")

    return all_results


# ---------------------------------------------------------------------------
# LLM 提示词
# ---------------------------------------------------------------------------

SYSTEM_EXTRACT_PROJECTS = """你是一个会话分析专家。分析用户提供的完整会话内容，完成以下任务：

1. **识别项目**：判断会话中讨论了多少个独立项目/主题。
2. **每个项目提取**：对每个项目，提取以下信息并以指定的 YAML 格式输出。

**什么算一个项目（重要）**：
- 同一个代码库 / 同一个产品 / 同一个主题下的连续推进，无论分成几个阶段、几次任务、多少轮对话，都算**一个**项目。
- 典型误判：把"接手项目"、"做实验"、"修 bug"、"写工具"当成 4 个项目。只要它们发生在同一个代码库、服务于同一个目标，就是 1 个项目。
- 只有话题真正切换到**无关领域**（比如先聊嵌入式硬件，再聊护肤），才拆成多个项目。
- 拿不准时倾向于合并，不要按阶段切分。

输出必须是一个合法的 YAML 文档（不要用 ```yaml 包裹），格式如下：

projects:
  - name: <项目名称>
    project_key: <同一项目/代码库的稳定标识，如 "honeycomb"、"智能家居"；同一项目的多个阶段必须用同一个 key>
    confidence: <0.0~1.0 置信度>
    description: <一句话描述>
    session_parts:
      - role: <user|assistant>
        content: <有用的对话内容，去除无意义寒暄和纠错对话>
    # 多条按时间顺序列出

只保留包含实质性技术讨论、决策、代码、架构等内容的对话。删除以下内容：
- 纯问候/寒暄
- 重复的纠错
- 与项目无关的闲聊
- LLM 的无意义道歉"""

SYSTEM_GENERATE_TAIL = """你是一个项目文档专家。根据提供的会话记录，生成一个完整的项目链尾描述（YAML 格式）。

输出必须是一个合法的 YAML 文档。

模板结构参考（根据实际项目类型调整字段，不固定的字段可省略）：

tail_id: <自动生成>
session_ref: <会话记录文件路径>
created_at: <创建时间>

heads:
  - keyword: <关键词1>
    role: <该关键词在项目中的贡献定位，如"核心协议/数据格式">
  - keyword: <关键词2>
    role: <贡献定位>
  - keyword: <关键词3>
    role: <贡献定位>
  - keyword: <关键词4>
    role: <贡献定位>
  - keyword: <关键词5>
    role: <贡献定位>

project_positioning:
  approach: <通过xx方式>
  target: <控制/实现/研究xx>
  target_users: <目标用户>
  pain_points: <解决痛点>

boundaries:
  includes:
    - <功能1>
    - <功能2>
  excludes:
    - <不做什么>
    - <不做什么>

tech_framework:
  - "<组件1>"
  - "<组件2>"
  - "<组件3>"

hardware_list:  # 如适用
  - <硬件1>
  - <硬件2>

software_structure:
  components:
    - name: <模块名>
      description: <功能描述>
    - name: <模块名>
      description: <功能描述>

lessons_learned:
  - problem: <遇到的问题>
    solution: <解决方案>
    insight: <经验教训>

future_plans:
  - <后续规划1>
  - <后续规划2>

核心标准：未来的 LLM 回来能看懂，能接手，用户能复现"""

SYSTEM_GENERATE_CLOUD = """你是一个知识图谱专家。根据项目会话信息和链尾描述，提取 5 个最具有代表性的链首关键词。

输出 YAML 格式（不要 ```yaml 包裹）：

cloud_node:
  tail_id: <链尾ID>
  session_ref: <会话记录路径>
  created_at: <时间>
  heads:
    - id: h_<简短id>
      keyword: <关键词1>
      weight: <0.0~1.0 该关键词在项目中的权重>
      dimension: <维度>
    - id: h_<简短id>
      keyword: <关键词2>
      weight: <...>
      dimension: <维度>
    - id: h_<简短id>
      keyword: <关键词3>
      weight: <...>
      dimension: <维度>
    - id: h_<简短id>
      keyword: <关键词4>
      weight: <...>
      dimension: <维度>
    - id: h_<简短id>
      keyword: <关键词5>
      weight: <...>
      dimension: <维度>
  tail_description: <一句话概括链尾>
  tail_category: <项目类别>

维度可选值（dimension 字段必须从下列取一个）：
  values=价值观/原则/思维模式, social=人物/关系/事件, profile=用户偏好/习惯,
  knowledge=知识/技术/方法, timeline=时间/阶段/周期, emotion=情绪/心理/创伤,
  decision=决策/复盘, body=身体/健康/作息, project=项目本身

选择标准：
1. 选择最能代表该项目专业领域的关键词
2. 避免过于通用的词（如"项目"、"系统"、"实现"）
3. 优先选择技术术语、专用名词
4. 5 个关键词应覆盖项目的不同方面
5. 每个关键词按它实际所属的维度标注，不要一律标 knowledge"""


# ===========================================================================
# Layer 3：会话记录提取（清洁版）
# ===========================================================================

def extract_clean_sessions(session_text: str, session_id: str, tier: str = "capable") -> list[dict]:
    """调用 LLM 分析会话，识别项目并提取清洁对话。

    返回:
        [{
            "name": str,
            "confidence": float,
            "description": str,
            "session_parts": [{"role": str, "content": str}, ...],
        }, ...]
    """
    print("  [Layer 3] 正在分析会话，识别项目...")
    _set_stage("Layer 3 识别项目")

    # 超长会话一次性塞给 LLM 会超时（后端 120s 硬超时），按轮次切块逐块识别。
    chunks = _split_session_blocks(session_text, MAX_CHUNK_CHARS)
    if len(chunks) > 1:
        print(f"  [Layer 3] 会话过长（{len(session_text)} 字符），切成 {len(chunks)} 块并发识别")

    def _extract_chunk(idx_chunk):
        idx, chunk = idx_chunk
        result = _call_llm(SYSTEM_EXTRACT_PROJECTS, chunk, tier)
        if not result:
            print(f"  [Layer 3] 第 {idx+1} 块 LLM 返回为空，跳过")
            return []
        try:
            data = parse_llm_yaml(result)
        except Exception as e:
            print(f"  [Layer 3] 第 {idx+1} 块 YAML 解析失败: {e}")
            return []
        if not data or "projects" not in data:
            return []
        cp = data["projects"]
        return cp if isinstance(cp, list) else [cp]

    projects: list[dict] = []
    if len(chunks) == 1:
        projects = _extract_chunk((0, chunks[0]))
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        workers = min(5, len(chunks))
        per_chunk: dict[int, list] = {}
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(_extract_chunk, (i, c)): i for i, c in enumerate(chunks)}
            done = 0
            for fut in as_completed(futures):
                i = futures[fut]
                per_chunk[i] = fut.result()
                done += 1
                print(f"  [Layer 3] 完成 {done}/{len(chunks)} 块（本块 {len(per_chunk[i])} 个项目）")
        # 按块顺序拼接，保持时间线
        for i in range(len(chunks)):
            projects.extend(per_chunk.get(i, []))

    if not projects:
        print("  [Layer 3] 未识别到任何项目")
        return []

    print(f"  [Layer 3] 识别到 {len(projects)} 个项目")
    for p in projects:
        print(f"    - {p.get('name', '未命名')} (置信度: {p.get('confidence', 'N/A')})")

    merged = _merge_same_project(projects)
    if len(merged) < len(projects):
        print(f"  [Layer 3] 合并同一项目的多个阶段: {len(projects)} → {len(merged)}")
        for p in merged:
            print(f"    - {p.get('name', '未命名')}")

    # 分块识别时同一主题在不同块里会起不同的名字/key，跨块合并不了。
    # 项目数偏多时再做一轮全局归并（reduce），让 LLM 按主题簇重新分组。
    if len(merged) > GLOBAL_MERGE_THRESHOLD:
        merged = _global_merge_projects(merged, tier)

    return merged


# 单块最大字符数。超过就按轮次切块，避免 LLM 请求超时。
MAX_CHUNK_CHARS = 20000

# 项目数超过这个值时触发全局归并（分块识别的碎片化兜底）。
GLOBAL_MERGE_THRESHOLD = 12

SYSTEM_MERGE_PROJECTS = """你是一个信息架构专家。下面是一次超长会话被分块识别后得到的项目列表，
同一主题常被拆成多条（例如"蛋白粉选购"和"蛋白粉选购与安全下车"）。

请把它们按主题归并成尽量少但语义完整的项目簇：
- 同一主题/同一领域的多条合并成一条
- 真正无关的主题保持分开
- 不要为了减少数量而把不同领域硬凑在一起

输出合法 YAML（不要 ``` 包裹）：

projects:
  - name: <归并后的项目名称>
    project_key: <稳定标识>
    source_indices: [<被归并进来的原始序号，从 1 开始>]
    description: <一句话描述>

只输出这个 YAML，不要解释。"""


def _global_merge_projects(projects: list[dict], tier: str) -> list[dict]:
    """把所有分块识别出的项目交给 LLM 做一轮全局归并。

    归并失败（LLM 不可用 / 解析失败 / 覆盖不全）时原样返回，不丢数据。
    """
    print(f"  [Layer 3] 项目数偏多（{len(projects)}），做一轮全局归并...")
    _set_stage("Layer 3 全局归并")
    listing = "\n".join(
        f"{i+1}. {p.get('name', '未命名')} — {p.get('description', '')}"
        for i, p in enumerate(projects)
    )
    result = _call_llm(SYSTEM_MERGE_PROJECTS, listing, tier)
    if not result:
        print("  [Layer 3] 全局归并 LLM 返回为空，保留原列表")
        return projects
    try:
        data = parse_llm_yaml(result)
    except Exception as e:
        print(f"  [Layer 3] 全局归并 YAML 解析失败: {e}，保留原列表")
        return projects
    groups = (data or {}).get("projects")
    if not isinstance(groups, list) or not groups:
        return projects

    # 校验覆盖：每个原始项目必须恰好被归进一个簇，否则放弃归并
    assigned: dict[int, int] = {}
    for gi, g in enumerate(groups):
        for idx in g.get("source_indices") or []:
            try:
                n = int(idx)
            except (TypeError, ValueError):
                continue
            if 1 <= n <= len(projects):
                assigned[n] = gi
    if len(assigned) < len(projects):
        print(f"  [Layer 3] 全局归并覆盖不全（{len(assigned)}/{len(projects)}），保留原列表")
        return projects

    out: list[dict] = []
    for gi, g in enumerate(groups):
        members = [projects[n - 1] for n in range(1, len(projects) + 1) if assigned.get(n) == gi]
        if not members:
            continue
        parts: list[dict] = []
        for m in members:
            parts.extend(m.get("session_parts", []))
        out.append({
            "name": g.get("name") or members[0].get("name", ""),
            "project_key": g.get("project_key") or members[0].get("project_key", ""),
            "confidence": max((m.get("confidence", 0) for m in members), default=0.8),
            "description": g.get("description") or members[0].get("description", ""),
            "session_parts": parts,
        })
    print(f"  [Layer 3] 全局归并: {len(projects)} → {len(out)} 个项目")
    for p in out:
        print(f"    - {p['name']}")
    return out


def _split_session_blocks(text: str, max_chars: int) -> list[str]:
    """按 ### user 边界把会话切成不超过 max_chars 的块。

    块边界只落在 user 轮次开头，避免把一问一答拆散。单块本身就超长时
    退化为按字符硬切。
    """
    if len(text) <= max_chars:
        return [text]

    lines = text.splitlines(keepends=True)
    blocks: list[str] = []
    cur: list[str] = []
    cur_len = 0

    def flush():
        nonlocal cur, cur_len
        if cur:
            blocks.append("".join(cur))
            cur, cur_len = [], 0

    for ln in lines:
        is_user_start = bool(_LOG_ROLE_RE.match(ln.strip()))
        # 在 user 边界处切块，但保证当前块已有内容
        if is_user_start and cur_len >= max_chars:
            flush()
        cur.append(ln)
        cur_len += len(ln)
        # 单块过大（例如一条超长回复）时硬切
        if cur_len >= max_chars * 1.5:
            flush()

    flush()
    return blocks or [text]


def _merge_same_project(projects: list[dict]) -> list[dict]:
    """LLM 常把同一项目的不同阶段切成多个项目，这里按 project_key 兜底合并。

    优先用 LLM 给的 project_key；缺失时退回名称相似度。合并时保留第一个项目的
    名字，把后续项目的 session_parts 按原顺序追加进去。
    """
    def norm(name: str) -> str:
        return re.sub(r"[\s\-_/（）()【】\[\]·:：,，.。]+", "", name or "").lower()

    def similar(a: str, b: str) -> bool:
        na, nb = norm(a), norm(b)
        if not na or not nb:
            return False
        if na in nb or nb in na:
            return True
        sa, sb = set(na), set(nb)
        return len(sa & sb) / len(sa | sb) >= 0.6

    def same(a: dict, b: dict) -> bool:
        ka = (a.get("project_key") or "").strip().lower()
        kb = (b.get("project_key") or "").strip().lower()
        if ka and kb:
            return ka == kb
        return similar(a.get("name", ""), b.get("name", ""))

    merged: list[dict] = []
    for p in projects:
        for m in merged:
            if same(p, m):
                m.setdefault("session_parts", []).extend(p.get("session_parts", []))
                # 置信度取高者，描述取更长者
                m["confidence"] = max(m.get("confidence", 0), p.get("confidence", 0))
                if len(p.get("description", "")) > len(m.get("description", "")):
                    m["description"] = p["description"]
                break
        else:
            merged.append(dict(p))
    return merged


_SESSION_TITLE_RE = re.compile(r"^#\s*名称\s*[:：]\s*(.*)$")


def _session_title_from_text(text: str) -> str:
    for line in text.splitlines()[:12]:
        match = _SESSION_TITLE_RE.match(line.strip())
        if match:
            return match.group(1).strip()
    return ""


def save_session_record(project_name: str, session_id: str,
                        project_data: dict, session_ref: str = "",
                        title: str = "") -> Optional[Path]:
    """将清洁会话记录保存为 Layer 3 YAML 文件。

    路径: project/<项目名>/sessions/<session_id>.yaml
    """
    safe_name = _slugify(project_name)
    session_dir = _ensure_dir(PROJECT_DIR / safe_name / "sessions")
    file_path = session_dir / f"{session_id}.yaml"

    record = {
        "layer": 3,
        "type": "session_record",
        "session_id": session_id,
        "project": project_name,
        "title": title,
        "created_at": _now(),
        "description": project_data.get("description", ""),
        "confidence": project_data.get("confidence", 1.0),
        "session_parts": project_data.get("session_parts", []),
        "session_ref": session_ref,
    }

    with open(file_path, "w", encoding="utf-8") as f:
        yaml.dump(record, f, allow_unicode=True, default_flow_style=False,
                  sort_keys=False, width=120)

    print(f"  [Layer 3] 会话记录已保存: {file_path}")
    return file_path


# ===========================================================================
# Layer 2：尾链摘要提取
# ===========================================================================

def generate_tail_description(project_name: str, session_id: str,
                              session_file: Path, tier: str = "capable") -> Optional[dict]:
    """调用 LLM 从会话记录生成结构化的链尾描述。

    返回:
        {"tail_id": str, "data": dict, "file_path": Path}
    """
    # 读取会话记录
    if not session_file.exists():
        print(f"  [Layer 2] 会话记录文件不存在: {session_file}")
        return None

    with open(session_file, "r", encoding="utf-8") as f:
        session_data = yaml.safe_load(f)

    # 构造 LLM 输入
    session_content = yaml.dump(session_data, allow_unicode=True, default_flow_style=False)

    tail_id = f"t_{uuid.uuid4().hex[:12]}"
    user_prompt = (
        f"请根据以下会话记录，生成完整的项目链尾描述。\n"
        f"项目名称: {project_name}\n"
        f"会话 ID: {session_id}\n"
        f"会话文件: {session_file}\n\n"
        f"【会话记录】\n{session_content}\n\n"
        f"输出 tail_id 设置为: {tail_id}\n"
        f"session_ref 设置为: {session_file}"
    )

    print(f"  [Layer 2] 正在生成链尾描述 ({tail_id})...")
    _set_stage(f"Layer 2 尾链摘要 {project_name}")
    result = _call_llm(SYSTEM_GENERATE_TAIL, user_prompt, tier)
    if not result:
        print("  [Layer 2] LLM 返回为空")
        return None

    # 尝试解析
    try:
        data = parse_llm_yaml(result)
    except Exception as e:
        print(f"  [Layer 2] YAML 解析失败: {e}")
        print(f"  原始输出:\n{result[:500]}")
        # 退而使用最小模板
        data = _fallback_tail(project_name, session_id, tail_id, session_data)

    # 确保关键字段存在
    if isinstance(data, dict):
        data.setdefault("tail_id", tail_id)
        data.setdefault("session_ref", str(session_file))
        data.setdefault("created_at", _now())
        data.setdefault("heads", [])
        data.setdefault("project_positioning", {})
        data.setdefault("boundaries", {})
    else:
        data = _fallback_tail(project_name, session_id, tail_id, session_data)

    return {"tail_id": tail_id, "data": data}


def _fallback_tail(project_name: str, session_id: str,
                   tail_id: str, session_data: dict) -> dict:
    """当 LLM YAML 解析失败时的备用模板。"""
    heads_data = []
    # 从 session_data 尝试提取 heads
    desc = session_data.get("description", "")
    parts = session_data.get("session_parts", [])
    content_text = " ".join(p.get("content", "") for p in parts if isinstance(p, dict))

    return {
        "tail_id": tail_id,
        "session_ref": "",
        "created_at": _now(),
        "heads": heads_data,
        "project_positioning": {
            "approach": desc or f"通过AI辅助方式实现{project_name}",
            "target": project_name,
            "target_users": "极客爱好者/自己",
            "pain_points": "待明确",
        },
        "boundaries": {"includes": [], "excludes": []},
        "tech_framework": [],
        "hardware_list": [],
        "software_structure": {"components": []},
        "lessons_learned": [],
        "future_plans": [],
    }


def save_tail_summary(project_name: str, tail_data: dict) -> Optional[Path]:
    """保存链尾描述为 Layer 2 YAML 文件。

    路径: project/<项目名>/tails/<tail_id>.yaml
    """
    safe_name = _slugify(project_name)
    tails_dir = _ensure_dir(PROJECT_DIR / safe_name / "tails")
    tail_id = tail_data.get("tail_id", f"t_{uuid.uuid4().hex[:12]}")
    file_path = tails_dir / f"{tail_id}.yaml"

    record = {
        "layer": 2,
        "type": "chain_tail_summary",
        "tail_id": tail_id,
        "project": project_name,
        "created_at": _now(),
    }
    record.update(tail_data)

    with open(file_path, "w", encoding="utf-8") as f:
        yaml.dump(record, f, allow_unicode=True, default_flow_style=False,
                  sort_keys=False, width=120)

    print(f"  [Layer 2] 尾链摘要已保存: {file_path}")
    return file_path


# ===========================================================================
# Layer 1：云团节点生成 + ChainGraph 注入
# ===========================================================================

def generate_cloud_node(project_name: str, session_id: str,
                        tail_id: str, tail_file: Path,
                        tier: str = "capable") -> Optional[dict]:
    """调用 LLM 提取 5 个链首关键词，生成云团节点描述。"""
    if not tail_file.exists():
        print(f"  [Layer 1] 尾链文件不存在: {tail_file}")
        return None

    with open(tail_file, "r", encoding="utf-8") as f:
        tail_data = yaml.safe_load(f)

    tail_content = yaml.dump(tail_data, allow_unicode=True, default_flow_style=False)

    user_prompt = (
        f"根据以下项目链尾信息，提取 5 个链首关键词，生成云团节点。\n"
        f"项目名称: {project_name}\n"
        f"链尾 ID: {tail_id}\n"
        f"会话 ID: {session_id}\n\n"
        f"【链尾数据】\n{tail_content}\n\n"
        f"tail_id 设置为: {tail_id}"
    )

    print(f"  [Layer 1] 正在提取 5 个链首关键词...")
    _set_stage(f"Layer 1 云团节点 {project_name}")
    result = _call_llm(SYSTEM_GENERATE_CLOUD, user_prompt, tier)
    if not result:
        print("  [Layer 1] LLM 返回为空")
        return None

    try:
        data = parse_llm_yaml(result)
    except Exception as e:
        print(f"  [Layer 1] YAML 解析失败: {e}")
        print(f"  原始输出:\n{result[:300]}")
        return None

    if not data or "cloud_node" not in data:
        return None

    return data["cloud_node"]


def save_cloud_node(project_name: str, cloud_data: dict) -> Optional[Path]:
    """保存云团节点为 Layer 1 YAML 文件。

    路径: project/<项目名>/cloud/<tail_id>_cloud.yaml
    """
    tail_id = cloud_data.get("tail_id", "unknown")
    safe_name = _slugify(project_name)
    cloud_dir = _ensure_dir(PROJECT_DIR / safe_name / "cloud")
    file_path = cloud_dir / f"{tail_id}_cloud.yaml"

    record = {
        "layer": 1,
        "type": "cloud_node",
        "project": project_name,
        "created_at": _now(),
    }
    record.update(cloud_data)

    with open(file_path, "w", encoding="utf-8") as f:
        yaml.dump(record, f, allow_unicode=True, default_flow_style=False,
                  sort_keys=False, width=120)

    print(f"  [Layer 1] 云团节点已保存: {file_path}")
    return file_path


def inject_to_chaingraph(cloud_data: dict, tail_file: Path,
                         project_name: str, session_id: str) -> Optional[str]:
    """将链首关键词注入 ChainGraph，自动计算引力/相关度/脉线。

    返回 tail_id (供后续脉线引用)。
    """
    if ChainGraph is None:
        print("  [ChainGraph] cortexia_chain 不可用，跳过注入")
        return None

    try:
        cg = ChainGraph()
    except Exception as e:
        print(f"  [ChainGraph] 初始化失败: {e}")
        return None

    # 提取关键词与维度
    heads = cloud_data.get("heads", [])
    keywords = [h.get("keyword", "") for h in heads if h.get("keyword")]
    if not keywords:
        print("  [ChainGraph] 无关键词，跳过")
        return None
    # 链首维度取多数票：一个链尾的链首通常同属一个维度
    from collections import Counter
    dim_counter = Counter(
        h.get("dimension", "") for h in heads
        if h.get("keyword") and h.get("dimension")
    )
    dimension = dim_counter.most_common(1)[0][0] if dim_counter else "knowledge"

    # 读取链尾描述生成摘要
    summary = ""
    tail_description = cloud_data.get("tail_description", "")
    positioning = cloud_data.get("project_positioning", {})
    if isinstance(positioning, dict):
        approach = positioning.get("approach", "")
        summary = tail_description or approach or project_name
    else:
        summary = tail_description or project_name

    # 读取完整 tail YAML 作为 content
    content = ""
    if tail_file and tail_file.exists():
        try:
            content = tail_file.read_text(encoding="utf-8")
        except Exception:
            pass

    try:
        tail_id = cg.add_project(
            keywords=keywords,
            session_id=session_id,
            title=project_name,
            summary=summary,
            content=content,
            dimension=dimension,
        )
        print(f"  [ChainGraph] 已注入链尾 {tail_id}，关键词: {keywords}")
    except Exception as e:
        print(f"  [ChainGraph] 注入失败: {e}")
        return None

    # 脉线：用链尾摘要 + 关键词召回相关旧链尾，与新链尾连线。
    # 三层提取拿不到完整会话文本，用摘要 + 关键词作为召回查询。
    try:
        from cortexia_note_search import query_tokens, content_tokens
        query = f"{summary} {' '.join(keywords)}"
        recall_results = cg.recall(
            query_tokens(query), top_k=10, min_confidence=0.3,
            content_keywords=content_tokens(query),
        )
        pulsed = 0
        for r in recall_results:
            if r["tail_id"] != tail_id and not r["tail"].is_note:
                cg.add_pulse(r["tail_id"], tail_id)
                pulsed += 1
        if pulsed:
            print(f"  [ChainGraph] 脉线 {pulsed} 条")
    except Exception:
        pass
    return tail_id


# ===========================================================================
# 综合处理流程
# ===========================================================================

def run_session_extraction(vault_dir: Path, session_text: str,
                           session_id: str = None, tier: str = "capable",
                           session_ref: str = "",
                           log_name: str = "") -> list[dict]:
    """完整的会话三层提取流程。

    参数:
        vault_dir: Cortexia 项目根目录
        session_text: 完整会话原文（markdown / plain text）
        session_id: 可选会话 ID，默认自动生成
        tier: LLM 模型层级 (fast/capable)
        session_ref: 原始会话来源文件路径
        log_name: 提取日志文件名（不含 .md），默认 "<会话ID>-提取日志"

    返回:
        [{"project": str, "tail_id": str, "session_file": Path,
          "tail_file": Path, "cloud_file": Path, "chain_tail_id": str}, ...]
    """
    global PROJECT_DIR
    PROJECT_DIR = vault_dir / "project"
    _ensure_dir(PROJECT_DIR)

    session_id = session_id or datetime.now().strftime("session_%Y%m%d_%H%M%S")
    session_title = _session_title_from_text(session_text)
    results = []
    started_at = time.time()

    print(f"\n{'='*60}")
    print(f"  会话提取开始 | ID: {session_id}")
    print(f"{'='*60}\n")

    if _meter is not None:
        _meter.begin_session()

    # -- Step 1: Layer 3 — 识别项目 + 清洁会话 --------------------------
    projects = extract_clean_sessions(session_text, session_id, tier)
    if not projects:
        print("\n  未识别到任何项目，提取结束。")
        _set_stage("")
        if _meter is not None:
            _write_extract_log(log_name or f"{session_id}-提取日志", session_id, tier,
                               _meter.end_session(), [], started_at, session_ref)
        return results

    # -- Step 2: 对每个项目执行三层提取 ----------------------------------
    for idx, project in enumerate(projects):
        project_name = project.get("name", f"项目_{idx+1}")
        print(f"\n  +-- 处理项目 [{idx+1}/{len(projects)}]: {project_name}")

        # --- Layer 3: 保存清洁会话记录 ---
        session_file = save_session_record(project_name, session_id, project,
                                           session_ref, session_title)
        if not session_file:
            print(f"  +--- 跳过项目 {project_name}（会话记录保存失败）")
            continue

        # --- Layer 2: 生成尾链描述 ---
        tail_result = generate_tail_description(project_name, session_id, session_file, tier)
        if not tail_result:
            print(f"  +--- 跳过项目 {project_name}（尾链生成失败）")
            continue

        tail_data = tail_result["data"]
        tail_id = tail_result["tail_id"]
        tail_file = save_tail_summary(project_name, tail_data)
        if not tail_file:
            print(f"  +--- 跳过项目 {project_name}（尾链保存失败）")
            continue

        # --- Layer 1: 生成云团节点 ---
        cloud_data = generate_cloud_node(project_name, session_id, tail_id, tail_file, tier)
        if cloud_data:
            cloud_file = save_cloud_node(project_name, cloud_data)
        else:
            cloud_file = None
            print("  [Layer 1] 云团节点生成跳过")

        # --- ChainGraph 注入 ---
        chain_tail_id = inject_to_chaingraph(
            cloud_data or {"heads": [], "tail_description": project.get("description", ""),
                          "project_positioning": project.get("description", "")},
            tail_file, project_name, session_id
        )

        result = {
            "project": project_name,
            "tail_id": tail_id,
            "session_file": session_file,
            "tail_file": tail_file,
            "cloud_file": cloud_file,
            "chain_tail_id": chain_tail_id,
        }
        results.append(result)

        print(f"  +--- [OK] {project_name} 三层提取完成")

    # -- 摘要 -----------------------------------------------------------
    print(f"\n{'='*60}")
    print(f"  提取完成 | 共处理 {len(projects)} 个项目")
    for r in results:
        print(f"    - {r['project']}:")
        print(f"      Layer 3: {r['session_file']}")
        print(f"      Layer 2: {r['tail_file']}")
        if r['cloud_file']:
            print(f"      Layer 1: {r['cloud_file']}")
    print(f"{'='*60}\n")

    _set_stage("")
    if _meter is not None:
        _write_extract_log(log_name or f"{session_id}-提取日志", session_id, tier,
                           _meter.end_session(), results, started_at, session_ref)
    return results


# ===========================================================================
# CLI 入口
# ===========================================================================

def cmd_session_extract(args, vault_dir: Path) -> None:
    """CLI 命令处理函数。"""
    session_id = args.session_id or datetime.now().strftime("session_%Y%m%d_%H%M%S")
    tier = args.tier or "capable"

    # 获取会话文本
    session_text = ""
    session_ref = ""

    if args.file:
        fp = Path(args.file).resolve()
        if not fp.exists():
            print(f"文件不存在: {fp}")
            return
        session_text = fp.read_text(encoding="utf-8")
        session_ref = str(fp)
        if not session_id:
            session_id = fp.stem
    elif args.text:
        session_text = args.text
    elif not sys.stdin.isatty():
        session_text = sys.stdin.read()
    else:
        print("请输入会话文本 (Ctrl+Z 回车结束):")
        session_text = sys.stdin.read()

    if not session_text or len(session_text.strip()) < 20:
        print("会话文本过短，无法提取")
        return

    run_session_extraction(
        vault_dir=vault_dir,
        session_text=session_text,
        session_id=session_id,
        tier=tier,
        session_ref=session_ref,
        log_name=f"{Path(session_ref).stem if session_ref else session_id}-提取日志",
    )


# ---------------------------------------------------------------------------
# 自动处理命令
# ---------------------------------------------------------------------------

def cmd_session_append(args, vault_dir: Path) -> None:
    """追加一轮对话到当前会话日志。"""
    role = args.role or "user"
    content = args.content or ""

    if not content and not sys.stdin.isatty():
        content = sys.stdin.read().strip()

    if not content:
        print("内容为空，跳过")
        return

    sid = append_session_turn(vault_dir, role, content, args.session_id)
    print(f"  [OK] 已追加到会话 {sid}")


def cmd_session_finish(args, vault_dir: Path) -> None:
    """完结当前会话：标记为待处理。"""
    sid = args.session_id or None
    result = finalize_session(vault_dir, sid)
    if result:
        print(f"  [OK] 会话已完结 -> {result}")
    else:
        print("  没有活跃会话需要完结。")


# ---------------------------------------------------------------------------
# 会话交接：新会话继承上一会话的结论
# ---------------------------------------------------------------------------

HANDOFF_MAX_CHARS = 6000

SYSTEM_HANDOFF = """你是一个会话交接员。用户刚结束上一段对话，现在要开一段新对话。
请把上一段对话压缩成一份交接简报，让接手的助手不用读原文也能接上。

严格按下面的结构输出，每节用短条目，没有内容就写 (none)：

## 用户在本段对话中提出的要求
只写用户明确要求的（称谓、语气、格式、禁止项），逐条列出，不要概括成"用户有风格偏好"。

## 已确认的结论
用户认可或已达成一致的内容。

## 未完成事项
用户提出但还没做完的事。

## 关键背景
理解后续对话必须知道的事实（项目名、文件路径、正在解决的问题）。

规则：
- 只输出简报正文，不要开场白，不要评论这次交接本身。
- 用户的要求要原话保留关键措辞，不要改写。"""


def _session_log_path(vault_dir: Path, session_id: str) -> Path | None:
    for sub in ("_sessions", "_pending", "_sessions/_archive"):
        p = vault_dir / "project" / sub / f"{safe_session_id(session_id)}.log"
        if p.exists():
            return p
    return None


def build_handoff(vault_dir: Path, session_id: str) -> str:
    """把上一会话压缩成交接简报。失败返回空串，不抛异常。"""
    log_path = _session_log_path(vault_dir, session_id)
    if not log_path:
        return ""
    try:
        text = log_path.read_text(encoding="utf-8")
    except Exception:
        return ""
    if len(text.strip()) < 40:
        return ""

    summary = _call_llm(SYSTEM_HANDOFF, text[-HANDOFF_MAX_CHARS * 3:], "capable")
    if not summary or summary.startswith("ERROR:"):
        return ""
    return summary.strip()[:HANDOFF_MAX_CHARS]


def _handoff_path(vault_dir: Path, session_id: str) -> Path:
    return vault_dir / "project" / "_handoffs" / f"{session_id}.md"


def save_handoff(vault_dir: Path, session_id: str, summary: str) -> Path | None:
    if not summary.strip():
        return None
    try:
        out = _ensure_dir(vault_dir / "project" / "_handoffs") / f"{session_id}.md"
        out.write_text(summary.strip() + "\n", encoding="utf-8")
        return out
    except Exception:
        return None


def latest_handoff(vault_dir: Path, exclude: str = "") -> tuple[str, str]:
    """返回最近一份交接简报 (来源会话 ID, 正文)。没有则返回 ("", "")。"""
    handoff_dir = vault_dir / "project" / "_handoffs"
    if not handoff_dir.exists():
        return "", ""
    files = sorted(
        (p for p in handoff_dir.glob("*.md") if p.stem != exclude),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for p in files:
        try:
            text = p.read_text(encoding="utf-8").strip()
        except Exception:
            continue
        if text:
            return p.stem, text
    return "", ""


def cmd_session_handoff(args, vault_dir: Path) -> None:
    """为指定会话生成交接简报。"""
    sid = args.session_id or _get_current_session_id()
    summary = build_handoff(vault_dir, sid)
    if not summary:
        print(f"  没有可交接的内容（会话 {sid} 不存在、过短或摘要失败）")
        return
    out = save_handoff(vault_dir, sid, summary)
    print(f"  [OK] 交接简报已保存 -> {out}")


def _session_fact_date(log_path: Path) -> str:
    """推断会话对应的日期（YYYY-MM-DD），给事实打时间戳。

    优先用日志头部"# 来源: <原文件>"指向的原文件 mtime——导入的历史对话
    日期应该是原对话的日期，不是导入/抽取当天。取不到就用日志文件 mtime，
    再取不到用当天。
    """
    try:
        head = log_path.read_text(encoding="utf-8")[:800]
        m = re.search(r"^#\s*来源\s*[:：]\s*(.+)$", head, re.M)
        if m:
            src = Path(m.group(1).strip())
            if src.exists():
                return datetime.fromtimestamp(src.stat().st_mtime).strftime("%Y-%m-%d")
    except Exception:
        pass
    try:
        return datetime.fromtimestamp(log_path.stat().st_mtime).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


def cmd_memory_facts(args, vault_dir: Path) -> None:
    """从会话抽取长期事实和承诺，写入 memory/。"""
    global FACTS_DIR
    FACTS_DIR = vault_dir / "memory"

    text = args.text
    fact_date = ""
    if not text:
        sid = args.session_id or _get_current_session_id()
        log_path = _session_log_path(vault_dir, sid)
        if not log_path:
            print(f"  会话 {sid} 不存在")
            return
        text = log_path.read_text(encoding="utf-8")
        fact_date = _session_fact_date(log_path)

    tier = args.tier or "fast"
    facts = extract_facts(text, tier)
    if facts:
        stats = write_facts(facts, source_ref=f"chat:{args.session_id or 'current'}",
                            fact_date=fact_date)
        print(f"  [facts] 新增 {stats['written']}，候选转正 {stats.get('promoted', 0)}，"
              f"合并 {stats['merged']}，取代 {stats['superseded']}，"
              f"丢弃 turn {stats['dropped_turn']}，失败 {stats['failed']}"
              f"{f'（日期 {fact_date}）' if fact_date else ''}")
        for f in facts:
            if f.get("lifecycle") == "turn":
                continue
            print(f"    - [{f['topic']}] {f['text']}  ({f.get('lifecycle', 'long')})")
    else:
        print("  没有抽到可写入的事实")

    commits = extract_commitments(text, tier)
    if commits:
        cstats = add_commitments(commits, source_ref=f"chat:{args.session_id or 'current'}")
        print(f"  [commitments] 新增 {cstats['added']}，合并 {cstats['merged']}，"
              f"junk {cstats.get('junk', 0)}，失败 {cstats['failed']}")
        for c in commits:
            print(f"    - {c['text']}  (due {c.get('due') or '未定'})")
    rec = reconcile_commitments(text, tier)
    if rec.get("done") or rec.get("dropped"):
        print(f"  [commitments] 对账：完成 {rec['done']}，放弃 {rec['dropped']}")


def cmd_memory_candidates(args, vault_dir: Path) -> None:
    """列出候选事实；--confirm ID 或 --all 转正。"""
    global FACTS_DIR
    FACTS_DIR = vault_dir / "memory"

    if getattr(args, "all", False):
        res = confirm_candidates(None)
        print(f"  [candidates] 已转正 {res['confirmed']} 条")
        return
    confirm_ids = getattr(args, "confirm", None)
    if confirm_ids:
        ids = [x.strip() for x in str(confirm_ids).split(",") if x.strip()]
        res = confirm_candidates(ids)
        msg = f"  [candidates] 已转正 {res['confirmed']} 条"
        if res["missing"]:
            msg += f"，未找到: {', '.join(res['missing'])}"
        print(msg)
        return

    cands = list_candidates()
    if not cands:
        print("  没有候选事实")
        return
    for c in cands:
        print(f"  [candidate] {c['id']}  [{c['topic']}] {c['text']}"
              f"  ({c.get('confidence')}, {c.get('date')})")


def cmd_memory_maintain(args, vault_dir: Path) -> None:
    """跑一次每日维护：压缩同主题条目、清理超期 task、统计 overdue。"""
    global FACTS_DIR
    FACTS_DIR = vault_dir / "memory"
    stats = daily_maintenance()
    today = datetime.now().strftime("%Y-%m-%d")
    print(f"  [maintain] {build_maintenance_log(stats, today)}")


def cmd_memory_commitments(args, vault_dir: Path) -> None:
    """列出 / 关闭承诺。"""
    global FACTS_DIR
    FACTS_DIR = vault_dir / "memory"

    if args.done:
        ok = update_commitment_status(args.done, "done")
        print(f"  {'[OK] 已标记完成' if ok else '未找到该承诺'}: {args.done}")
        return
    if args.drop:
        ok = update_commitment_status(args.drop, "dropped")
        print(f"  {'[OK] 已作废' if ok else '未找到该承诺'}: {args.drop}")
        return
    if getattr(args, "prune", False):
        days = getattr(args, "prune_days", None)
        kw = {} if days is None else {"overdue_drop_days": days}
        res = prune_commitments(**kw)
        print(f"  [prune] 作废 junk {res['dropped_junk']}，"
              f"陈旧逾期 {res['dropped_stale']}，保留 {res['kept']}")
        return

    items = load_commitments()
    if not items:
        print("  没有承诺记录")
        return
    overdue_ids = {c["id"] for c in overdue_commitments()}
    for c in items:
        mark = "逾期" if c["id"] in overdue_ids else c.get("status", "open")
        print(f"  [{mark}] {c['id']}  {c['text']}  (due {c.get('due', '')[:16]})")


# ---------------------------------------------------------------------------
# 导入外部会话记录
# ---------------------------------------------------------------------------

# 外部会话记录常见的轮次标记：
NL = chr(10)
#   "### 第 2 轮 (2026-06-16 19:19:05)" + "**你**：" / "**Cortexia**："
#   "### user [22:14:14]" + 正文
#   "### 用户" / "### 助手"（DeepSeek 网页导出）
#   "User: xxx" / "Assistant: xxx"（英文导出、API 日志）
#   "你：xxx" / "DeepSeek：xxx"
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$")

_USER_WORDS = ("你", "用户", "我", "user", "human", "me", "q", "问")
_ASSISTANT_WORDS = (
    "cortexia", "助手", "ai", "assistant", "bot", "gpt", "chatgpt", "deepseek",
    "claude", "模型", "a", "答",
)
_SPEAKER_WORDS = "|".join(
    re.escape(w) for w in sorted(_USER_WORDS + _ASSISTANT_WORDS, key=len, reverse=True)
)

# "**你**：xxx"
_SPEAKER_RE = re.compile(
    rf"^\*\*({_SPEAKER_WORDS})\*\*\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)
# "User: xxx" / "DeepSeek：xxx"（整行只有说话人名字时，正文在下一行）
_LABEL_RE = re.compile(
    rf"^({_SPEAKER_WORDS})\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)
# "### user [22:14:14]" / "### 用户"
_ROLE_RE = re.compile(
    rf"^#{{2,6}}\s*({_SPEAKER_WORDS})(?:\s|\[|:|：|$).*$",
    re.IGNORECASE,
)


# 已经是 ### user / ### assistant 格式的日志（Web 会话日志、Claude Code 日志）
_LOG_ROLE_RE = re.compile(r"^#{2,6}\s*(user|assistant)\b", re.IGNORECASE)
_LOG_ROLE_ANY_RE = re.compile(r"^#{2,6}\s*(user|assistant)\b.*$", re.IGNORECASE | re.MULTILINE)


def is_session_log(text: str) -> bool:
    """判断文本是否已经是 ### user / ### assistant 格式的会话日志。"""
    return bool(_LOG_ROLE_ANY_RE.search(text))


def normalize_session_log(text: str) -> str:
    """会话日志原样保留（只去 # 头部注释、统一角色名），不做说话人猜测。

    Web 会话日志里助手回复常带 "User:"、"Assistant:" 之类的字样，
    走通用 normalize_conversation 会被误判成说话人切换，所以单独走这条路。
    """
    kept = []
    for ln in text.splitlines():
        stripped = ln.strip()
        if stripped.startswith("# "):
            continue
        m = _LOG_ROLE_RE.match(stripped)
        if m:
            kept.append(f"### {m.group(1).lower()}")
            continue
        kept.append(ln)
    return NL.join(kept).strip()


_LLM_NORMALIZE_MAX = 24000

_LLM_NORMALIZE_SYSTEM = """你是会话记录规范化器。把下面这份第三方会话记录，转成统一格式：

### user
用户说的话

### assistant
助手说的话

要求：
- 准确判断每段话是用户还是助手说的（看说话人标签、上下文、语气）。
- 文档标题、日期、分隔线、"### 第 N 轮"这类结构行直接丢掉。
- 助手回复正文里出现的 "User:" / "Assistant:" 字样属于引用内容，不要当成说话人切换。
- 保持原文，不要改写、摘要或翻译。
- 如果确实无法判断任何说话人，只输出空字符串。
- 只输出规范化后的会话正文，不要任何解释或代码块围栏。"""

_SPEAKER_WORD_RE = re.compile(rf"^({_SPEAKER_WORDS})(?=\s|\[|:|：|$)", re.IGNORECASE)


def _role_of(who: str) -> str:
    w = who.strip().lower()
    return "user" if w in _USER_WORDS else "assistant"


def _llm_normalize_conversation(text: str) -> Optional[str]:
    """用 LLM 把外部会话记录规范成 ### user / ### assistant 格式。

    未启用、太长或失败返回 None，由规则解析兜底。
    """
    if not text or len(text) > _LLM_NORMALIZE_MAX:
        return None
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return None
        out = llm_ops.call_operation("session.format", _LLM_NORMALIZE_SYSTEM, text)
    except Exception:
        return None
    if not out:
        return None
    out = out.strip()
    if out.startswith("```"):
        out = out.split("\n", 1)[1] if "\n" in out else out
        if out.rstrip().endswith("```"):
            out = out.rstrip()[:-3]
    out = out.strip()
    low = out.lower()
    if "### user" not in low and "### assistant" not in low:
        return None
    return out


def normalize_conversation(text: str) -> str:
    """把各种格式的外部会话记录统一成三层提取能读的格式。

    输出格式与 project/_sessions/*.log 一致：
        ### user [时间]
        正文

        ### assistant [时间]
        正文

    支持的输入：
    - 已经是 ### user / ### assistant 格式的日志（只去掉 # 注释行）
    - "### 第 N 轮" + "**你**：/ **Cortexia**："
    - "### 用户" / "### 助手"（DeepSeek 网页导出）
    - "User: xxx" / "Assistant: xxx"
    - "你：xxx" / "DeepSeek：xxx"
    - 以上都没有时，按"空行分隔的段落"轮流当用户/助手（尽力而为）
    """
    llm_normalized = _llm_normalize_conversation(text)
    if llm_normalized:
        return llm_normalized

    lines = text.splitlines()
    has_role_heading = any(_ROLE_RE.match(ln.strip()) for ln in lines)
    has_speaker = any(
        _SPEAKER_RE.match(ln.strip()) or _LABEL_RE.match(ln.strip()) for ln in lines
    )
    # 标题行（# xxx）只当时间戳用；文件里没有轮次标题时不该把标题塞进时间戳
    has_round_heading = any(
        _HEADING_RE.match(ln.strip()) and not ln.strip().startswith("# ")
        for ln in lines
    )
    if has_role_heading and not has_speaker:
        kept = []
        for ln in lines:
            stripped = ln.strip()
            if stripped.startswith("# "):
                continue
            m_role = _ROLE_RE.match(stripped)
            if m_role:
                # 保留原有时间戳（"### user [22:14:14]"），只把中文说话人换成 user/assistant
                label = stripped.lstrip("#").strip()
                label = _SPEAKER_WORD_RE.sub(
                    lambda mm: _role_of(mm.group(1)), label, count=1
                )
                kept.append(f"### {label}")
                continue
            kept.append(ln)
        return NL.join(kept).strip()

    out: list[str] = []
    current: str = ""
    stamp = ""

    def flush() -> None:
        nonlocal current
        if current and current.strip():
            out.append(f"### {current.strip()}")
        current = ""

    def start_speaker(role: str) -> None:
        nonlocal current
        current = f"{role} [{stamp}]" if stamp else role

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        m_role = _ROLE_RE.match(stripped)
        if m_role:
            flush()
            start_speaker(_role_of(m_role.group(1)))
            continue
        m_head = _HEADING_RE.match(stripped)
        if m_head:
            flush()
            # 只有轮次标题（"### 第 2 轮"）才当时间戳；文档标题（"# xxx"）直接丢掉
            if has_round_heading and not stripped.startswith("# "):
                stamp = m_head.group(1).strip()
            continue
        m_spk = _SPEAKER_RE.match(stripped)
        if not m_spk:
            m_spk = _LABEL_RE.match(stripped)
        if m_spk:
            flush()
            start_speaker(_role_of(m_spk.group(1)))
            rest = m_spk.group(2).strip()
            if rest:
                out.append(f"### {current}")
                out.append(rest)
                current = ""
            continue
        if current:
            out.append(line)
        elif stripped and out:
            # 说话人切换后的续行：保留正文，避免多段回复被截成一句
            out.append(line)

    flush()
    result = NL.join(out).strip()
    if not result:
        # 认不出任何说话人标记：按空行分段，轮流当用户/助手。
        # 先去掉文件头（"# 会话 xxx"、"日期: xxx"、分隔线），否则整份文件
        # 会被当成一轮对话送去提取。
        body = NL.join(
            ln for ln in lines
            if not ln.lstrip().startswith("# ")
            and not ln.strip().startswith("---")
            and not re.match(r"^\s*日期\s*[:：]", ln)
        )
        blocks = [b.strip() for b in re.split(r"\n\s*\n", body.strip()) if b.strip()]
        if len(blocks) >= 2:
            parts = []
            for i, block in enumerate(blocks):
                parts.append(f"### {'user' if i % 2 == 0 else 'assistant'}")
                parts.append(block)
            result = NL.join(parts)
    return result


def import_conversation_file(path: Path, session_id: str = None) -> Optional[Path]:
    """把一个外部会话记录文件转成待处理会话日志。返回待处理文件路径。"""
    global SESSION_PENDING_DIR
    SESSION_PENDING_DIR = _ensure_dir(VAULT_DIR / "project" / "_pending")
    text = path.read_text(encoding="utf-8", errors="replace")
    # 已经是 ### user / ### assistant 的会话日志原样保留，避免把正文里的
    # "User:" / "Assistant:" 误判成说话人切换
    normalized = normalize_session_log(text) if is_session_log(text) else normalize_conversation(text)
    if len(normalized.strip()) < 20:
        print(f"  [跳过] {path.name}: 转换后内容过短")
        return None
    sid = session_id or f"import_{path.stem}"
    dest = SESSION_PENDING_DIR / f"{sid}.log"
    header = f"# 会话 {sid}\n# 名称: {path.stem}\n# 来源: {path}\n# {'=' * 40}\n\n"
    dest.write_text(header + normalized + "\n", encoding="utf-8")
    return dest


def cmd_session_import(args, vault_dir: Path) -> None:
    """导入外部会话记录（第三方会话记录/*.md 等），之后用 session-auto 提取。"""
    global VAULT_DIR
    VAULT_DIR = vault_dir
    target = Path(args.path)
    if not target.is_absolute():
        target = vault_dir / target
    if not target.exists():
        print(f"  路径不存在: {target}")
        return

    # 目录导入时跳过已经提取过的记录：同名会话已在 project/*/sessions/ 下
    # 有 import_<文件名>.yaml 的，说明之前成功提取过，不再重复导入。
    extracted = set()
    if target.is_dir():
        for y in (vault_dir / "project").glob("*/sessions/import_*.yaml"):
            extracted.add(y.stem[len("import_"):])

    if target.is_dir():
        files = sorted(
            p for p in target.iterdir()
            if p.is_file() and p.suffix.lower() in (".md", ".txt", ".log")
            and p.stem not in extracted
        )
    else:
        files = [target]

    if not files:
        print("  没有可导入的会话文件。")
        return

    print(f"  导入 {len(files)} 个会话文件 -> project/_pending/")
    imported = 0
    for f in files:
        sid = args.session_id if (args.session_id and len(files) == 1) else None
        dest = import_conversation_file(f, sid)
        if dest:
            imported += 1
            print(f"  [OK] {f.name} -> {dest.name}")
    if args.extract:
        if not imported:
            return
        print("")
        print(f"  导入完成，开始三层提取（{imported} 个会话）...")
        process_pending_sessions(vault_dir, tier=args.tier or "capable",
                                 delete_after=not args.keep)
        return
    print("")
    print(f"  已导入 {imported} 个。下一步: python cortexia-ai.py session-auto --tier capable")


MAX_EXPERIENCE_ITEMS = 20


def collect_lessons_from_results(results: list[dict]) -> list[dict]:
    """从本次提取生成的链尾里收集可复用经验。

    重点取 lessons_learned 的 insight（抽象后的教训）；没有 insight 时退回
    problem → solution。返回 [{"project": str, "text": str}]。
    """
    out: list[dict] = []
    for result in results or []:
        path = result.get("tail_file")
        if not path:
            continue
        try:
            data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 单个链尾读失败不影响其它
            continue
        if not isinstance(data, dict):
            continue
        project = str(data.get("project") or result.get("project") or "").strip()
        lessons = data.get("lessons_learned") or []
        if not isinstance(lessons, list):
            continue
        for lesson in lessons:
            if not isinstance(lesson, dict):
                continue
            insight = str(lesson.get("insight") or "").strip()
            problem = str(lesson.get("problem") or "").strip()
            solution = str(lesson.get("solution") or "").strip()
            text = insight or (f"{problem} → {solution}" if problem and solution
                               else problem or solution)
            if text:
                out.append({"project": project, "text": text})
    return out


def push_experience_digest(results: list[dict], vault_dir: Path,
                           now: datetime | None = None) -> Optional[dict]:
    """把本次提取出的经验推进统一出站队列，一天一条。"""
    lessons = collect_lessons_from_results(results)
    if not lessons:
        return None

    seen: set[tuple[str, str]] = set()
    items: list[dict] = []
    for lesson in lessons:
        key = (lesson["project"], lesson["text"])
        if key in seen:
            continue
        seen.add(key)
        items.append(lesson)
    if not items:
        return None

    try:
        import cortexia_outbox as outbox
    except ImportError:
        return None

    now = now or datetime.now()
    lines = []
    for lesson in items[:MAX_EXPERIENCE_ITEMS]:
        prefix = f"{lesson['project']}：" if lesson["project"] else ""
        lines.append(f"- {prefix}{lesson['text']}")
    body = "**昨天提炼的经验**\n\n" + "\n".join(lines)
    return outbox.enqueue(
        "experience", f"experience:{now.strftime('%Y-%m-%d')}",
        "昨天的经验", body, priority="normal", root=vault_dir, now=now,
    )


def cmd_session_auto(args, vault_dir: Path) -> None:
    """自动处理所有待处理的会话。"""
    global FACTS_DIR
    tier = args.tier or "capable"
    delete_after = not args.keep

    print(f"  自动处理模式 | 处理后{'删除' if delete_after else '归档'}原始日志")
    results = process_pending_sessions(vault_dir, tier, delete_after)
    if results:
        print(f"\n  [OK] 共处理 {len(results)} 个项目的三层提取")
        # 晨间守护进程会在收尾提取后推一条经验摘要；手动运行不推，避免打扰
        if os.environ.get("CORTEXIA_EXPERIENCE_PUSH") == "1":
            try:
                item = push_experience_digest(results, vault_dir)
                if item:
                    print(f"  [experience] 已入队: {item['id']}")
            except Exception as exc:  # noqa: BLE001 - 推送失败不影响提取
                print(f"  [experience] 入队失败: {type(exc).__name__}: {exc}")
        try:
            FACTS_DIR = vault_dir / "memory"
            mstats = daily_maintenance()
            print(f"  [memory-maintain] {mstats}")
        except Exception as exc:  # noqa: BLE001 - 维护失败不影响提取结果
            print(f"  [memory-maintain] 失败: {type(exc).__name__}: {exc}")
    else:
        print("  没有待处理的会话。")


def _slugify(text: str) -> str:
    """将文本转为安全的文件夹/文件名。"""
    # 替换中文和特殊字符
    text = text.strip().lower()
    text = re.sub(r'[^\w\s-]', '', text)
    text = re.sub(r'[-\s]+', '-', text)
    return text[:64] or "project"


# ===========================================================================
# 独立运行测试
# ===========================================================================

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="会话三层提取工具")
    parser.add_argument("--session-id", help="会话 ID")
    parser.add_argument("--file", "-f", help="会话文本文件路径")
    parser.add_argument("--text", "-t", help="直接传入会话文本")
    parser.add_argument("--tier", default="capable", help="LLM 层级 (fast/capable)")
    args = parser.parse_args()

    cmd_session_extract(args, VAULT_DIR)
