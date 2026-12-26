#!/usr/bin/env python3
"""cortexia_experience — 工具失败经验层

第一阶段：记录与检索。
1. 工具失败按签名落盘：.cortexia/experience/failures.jsonl
   签名 = 工具名 + 归一化错误消息 + 参数键集合，路径/数字/ID 都抹成占位符。
2. 新失败发生时，把同签名的历史失败附回工具结果（similar_failures）。

第二阶段：每日 LLM 抽象 + 实际使用闭环验证。
3. 每天把新增失败和现有规则交给 LLM 归纳，产出带触发条件/检查/动作/验证方式的规则，
   存 .cortexia/experience/rules.json；格式不全或引用不存在签名的规则直接丢弃。
4. 命中规则时把规则注入工具结果（rule_hints），并记录 inject 事件；
   之后同一会话里的结果先压成一条会话级记录，再按 Beta(1,1) 后验均值升降：
   至少 4 个会话、3 个成功、后验 >= 0.75 且留一会话不翻转才升 active；
   后验 <= 0.5 降回候选；后验 <= 0.3 且失败 >= 2 退役。单次调用不再决定状态。
5. 规则有上限（40 条）和 30 天未命中过期。
6. `replay()` 只读回放历史 inject/outcome，对比旧判据和新会话级判据，
   输出会升级、降级、退役的规则与 held-out 结果。

成功调用记 kind=ok 事件。事件文件超过 2MB 自动只保留最近 2000 行。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

VAULT_DIR = Path(
    os.environ.get("CORTEXIA_HOME") or Path(__file__).resolve().parent
).resolve()

MAX_BYTES = 2_000_000
KEEP_LINES = 2000
MAX_SIMILAR = 3

RULE_FIELDS = ("trigger", "check", "action", "verify")
RULE_STATUSES = ("candidate", "active", "retired")
MAX_RULES = 40
RULE_STALE_DAYS = 30
MAX_INJECT = 3

# 规则升降级判据（按会话分桶，不用单次调用做二值判断）
#
# 先验取 Beta(1,1)，后验均值 = (成功会话 + 1) / (有结论会话 + 2)。
# 0.75 / 0.5 / 0.3 是以 0.5 为中心的对称决策边界，不来自任何一轮观测结果；
# 4 个会话是“留一会话”还能保持同一结论的最低样本量。
RULE_ACTIVE_MIN_SESSIONS = 4
RULE_ACTIVE_MIN_SUCCESS_SESSIONS = 3
RULE_ACTIVE_MIN_POSTERIOR = 0.75
RULE_ACTIVE_MAX_LOSO_FLIPS = 0
RULE_DEMOTE_MIN_SESSIONS = 3
RULE_DEMOTE_MAX_POSTERIOR = 0.5
RULE_RETIRE_MAX_POSTERIOR = 0.3
RULE_RETIRE_MIN_FAIL_SESSIONS = 2
RULE_MAX_SESSIONS = 40

_LOCK = threading.Lock()
# path -> (mtime_ns, size, events)
_CACHE: dict[str, tuple[int, int, list[dict]]] = {}

_NORMALIZE_RULES = (
    (r"[A-Za-z]:\\[^\s\"']+", "<path>"),
    (r"/(?:[\w.-]+/)+[\w.-]*", "<path>"),
    # 相对路径也要归组：grep_search/目录不存在 的失败常常只差文件名
    (r"(不是目录|目录不存在)[:：]\s*[^\s，。]+", r"\1：<path>"),
    (r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\b", "<time>"),
    (r"(?<!\d)\d{6,}(?!\d)", "<id>"),
    (r"(?<![0-9a-fA-F])[0-9a-fA-F]{8,}(?![0-9a-fA-F])", "<id>"),
    (r"\b\d+(?:\.\d+)?\b", "<n>"),
)


def _store_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "experience" / "failures.jsonl"


def _rules_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "experience" / "rules.json"


def _review_state_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "experience" / "review_state.json"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_time(value: object) -> datetime | None:
    """统一成 naive 本地时间，避免 aware/naive 相减直接崩。"""
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


# 每条经验都要能说清来源，归纳只吃真实使用。来源由会话类型显式归类，
# 不再只靠猜名字：探测/评测/子代理/外部 agent 的样本一律隔离。
_EXPERIMENT_PREFIXES = ("probe_", "test_", "eval_", "sess_")
_SOURCE_LABELS = ("real", "probe", "test", "eval", "subagent", "external", "unknown")
_REAL_SOURCES = ("real", "unknown")


def classify_source(session_id: object) -> str:
    """按会话类型归来源。连字符/下划线都认，外部 agent、子代理单列。"""
    raw = str(session_id or "").strip()
    if not raw:
        return "unknown"
    low = raw.lower()
    if low.startswith("external:") or low.startswith("external_") or low.startswith("ext:"):
        return "external"
    norm = re.sub(r"[-]+", "_", low)
    if norm.startswith("subagent"):
        return "subagent"
    if norm.startswith("probe_"):
        return "probe"
    if norm.startswith("test_"):
        return "test"
    if norm.startswith("eval_"):
        return "eval"
    if norm.startswith("sess_"):
        return "test"
    return "real"


def _is_experiment_session(session_id: object) -> bool:
    return classify_source(session_id) not in _REAL_SOURCES


def event_source(event: dict) -> str:
    """读取事件来源；历史事件没有 source 字段就按会话名回推。"""
    src = str((event or {}).get("source") or "").strip()
    if src in _SOURCE_LABELS:
        return src
    return classify_source((event or {}).get("session"))


def _event_is_real(event: dict) -> bool:
    return event_source(event) in _REAL_SOURCES


def _read_json(path: Path) -> dict | list | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, payload: object) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        return


def load_rules(root: str | Path | None = None) -> list[dict]:
    data = _read_json(_rules_path(root))
    rules = data.get("rules") if isinstance(data, dict) else data
    if not isinstance(rules, list):
        return []
    return [rule for rule in rules if isinstance(rule, dict) and rule.get("id")]


def save_rules(rules: list[dict], root: str | Path | None = None) -> None:
    _write_json(_rules_path(root), {"updated": _now(), "rules": rules})


def _load_state(root: str | Path | None = None) -> dict:
    data = _read_json(_review_state_path(root))
    return data if isinstance(data, dict) else {}


def _save_state(state: dict, root: str | Path | None = None) -> None:
    _write_json(_review_state_path(root), state)


def rule_stats(root: str | Path | None = None) -> dict:
    rules = load_rules(root)
    counts = {status: 0 for status in RULE_STATUSES}
    for rule in rules:
        status = rule.get("status") or "candidate"
        counts[status] = counts.get(status, 0) + 1
    return {
        "total": len(rules),
        "counts": counts,
        "last": _load_state(root).get("last_summary") or {},
    }


# ---------------------------------------------------------------------------
# 能力缺口（gaps）
#
# rules 是"提示层"，教模型下次怎么做；gaps 是"能力层"，登记根本做不到的事。
# 两类不混：gaps 没有 action 可写，只记录证据、影响面和我给出的绕行方案。
# ---------------------------------------------------------------------------

GAP_TYPES = ("external_unavailable", "tool_missing")
MAX_GAPS = 60
MAX_GAP_EVIDENCE = 5

_EXTERNAL_KINDS = (
    (r"ModuleNotFoundError|No module named|ImportError", "missing_module"),
    (r"not available|unavailable|not installed|未安装|不可用", "unavailable"),
    (r"unauthorized|forbidden|invalid api key|missing key|no api key|401|403", "auth"),
    (r"connection|timed out|timeout|unreachable|network|ssl|certificate|连接失败|超时", "network"),
    (r"pip install|请安装|需要安装", "missing_dependency"),
    (r"is not recognized|command not found|不是内部或外部命令", "missing_command"),
)

_GAP_MARKER = re.compile(r"\[CAPABILITY_GAP[:：]\s*([^\]]{1,200})\]")


def _gaps_path(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "experience" / "gaps.json"


def load_gaps(root: str | Path | None = None) -> list[dict]:
    data = _read_json(_gaps_path(root))
    gaps = data.get("gaps") if isinstance(data, dict) else data
    if not isinstance(gaps, list):
        return []
    return [gap for gap in gaps if isinstance(gap, dict) and gap.get("id")]


def save_gaps(gaps: list[dict], root: str | Path | None = None) -> None:
    if len(gaps) > MAX_GAPS:
        gaps = sorted(
            gaps,
            key=lambda gap: (gap.get("status") == "resolved",
                             gap.get("last_seen") or gap.get("first_seen") or ""),
        )[-MAX_GAPS:]
    _write_json(_gaps_path(root), {"updated": _now(), "gaps": gaps})


def _external_kind(error: object) -> str | None:
    text = str(error or "")
    for pattern, kind in _EXTERNAL_KINDS:
        if re.search(pattern, text, re.IGNORECASE):
            return kind
    return None


_TOOL_NAME_RE = re.compile(
    r"\b(eda_[a-z0-9_]+|pcb_[a-z0-9_]+|sch_[a-z0-9_]+|claw_[a-z0-9_]+|ch_[a-z0-9_]+"
    r"|task_[a-z0-9_]+|memory_[a-z0-9_]+|hw_[a-z0-9_]+|ext_[a-z0-9_]+|job_[a-z0-9_]+"
    r"|write_file|read_file|apply_patch|execute_command|grep_search|list_dir|glob_files"
    r"|vision_assist|skill|subagent|project_probe)\b")


def _extract_tool_names(text: object) -> list[str]:
    """从「缺什么能力」的描述里抽出具体工具名，作为 gap 的可判定标识。"""
    return sorted({m.group(1) for m in _TOOL_NAME_RE.finditer(str(text or ""))})


def _gap_id(gap_type: str, capability: str, error_kind: str) -> str:
    raw = f"{gap_type}|{capability}|{error_kind}"
    return "gap_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _upsert_gap(gap_type: str, capability: str, error_kind: str,
                evidence: dict | None, root: str | Path | None,
                tools: list[str] | None = None,
                ) -> None:
    gaps = load_gaps(root)
    stamp = _now()
    gap_id = _gap_id(gap_type, capability, error_kind)
    toolset = sorted({t for t in (tools or []) if t})
    target = None
    for gap in gaps:
        if gap.get("type") != gap_type:
            continue
        if gap.get("id") == gap_id:
            target = gap
            break
        # 工具集有交集就并到同一条，避免同一能力换种措辞就重复登记
        if toolset and set(toolset) & set(gap.get("tools") or []):
            target = gap
            break
    if target is not None:
        target["blocked_calls"] = int(target.get("blocked_calls") or 0) + 1
        target["last_seen"] = stamp
        target["status"] = "open"
        if toolset:
            target["tools"] = sorted(set(target.get("tools") or []) | set(toolset))
        items = target.get("evidence") or []
        if evidence:
            items = (items + [evidence])[-MAX_GAP_EVIDENCE:]
        target["evidence"] = items
        save_gaps(gaps, root)
        return

    gaps.append({
        "id": gap_id,
        "type": gap_type,
        "capability": capability,
        "detail": capability,
        "error_kind": error_kind,
        "tools": toolset,
        "status": "open",
        "blocked_calls": 1,
        "first_seen": stamp,
        "last_seen": stamp,
        "workaround": "",
        "evidence": [evidence] if evidence else [],
    })
    save_gaps(gaps, root)


def _record_external_gap(session_id: str, tool: str, error: object,
                         args: dict | None, events: list[dict],
                         root: str | Path | None = None) -> None:
    """外部依赖缺失：要满足「有失败证据」且「这个工具从没成功过」。"""
    kind = _external_kind(error)
    if kind is None:
        return
    if any(event.get("kind") == "ok" and event.get("tool") == tool
           for event in events):
        return
    _upsert_gap(
        "external_unavailable", tool, kind,
        {
            "ts": _now(), "session": session_id, "tool": tool,
            "error": str(error)[:300], "args": _brief_args(args),
        },
        root,
        tools=[tool],
    )


def _resolve_gaps_for_tool(tool: str, root: str | Path | None = None) -> None:
    """工具后来成功了，说明缺口恢复，登记为 resolved。

    external_unavailable 按工具名匹配；tool_missing 按登记时抽取的工具名匹配——
    以前 tool_missing 用自由文本当标识，永远没法自动恢复，只能人工清。
    """
    gaps = load_gaps(root)
    changed = False
    for gap in gaps:
        if gap.get("status") != "open":
            continue
        hit = False
        if gap.get("type") == "external_unavailable" and gap.get("capability") == tool:
            hit = True
        if tool and tool in (gap.get("tools") or []):
            hit = True
        if hit:
            gap["status"] = "resolved"
            gap["resolved_at"] = _now()
            changed = True
    if changed:
        save_gaps(gaps, root)


def record_missing_capability(description: str, session_id: str = "",
                              source: str = "marker",
                              root: str | Path | None = None) -> str:
    """登记「压根没有对应工具」的能力缺口，返回去重后的能力描述。"""
    capability = re.sub(r"\s+", " ", str(description or "")).strip()[:120]
    if not capability:
        return ""
    _upsert_gap(
        "tool_missing", capability, "no_tool",
        {"ts": _now(), "session": session_id, "source": source},
        root,
        tools=_extract_tool_names(capability),
    )
    return capability


def process_gap_markers(text: str, session_id: str = "",
                        root: str | Path | None = None) -> str:
    """摘掉回答里的 [CAPABILITY_GAP: ...] 标记并登记，返回清理后的文本。

    标记是模型对「我没有这个能力」的主动声明，比事后扫自然语言可靠。
    """
    if not text or "CAPABILITY_GAP" not in text:
        return text
    for match in _GAP_MARKER.finditer(text):
        record_missing_capability(match.group(1), session_id, root=root)
    cleaned = _GAP_MARKER.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def record_low_efficiency(category: str, detail: str = "", session_id: str = "",
                          tool: str = "", root: str | Path | None = None) -> None:
    """记录「没报错但低效」的信号：停摆、质量停滞、重复探测。

    经验层原来只认工具失败。工具循环的看门狗能发现反复打转、DRC 不降这类
    低效模式，但它们不产生 error，进不了失败记录。这里把这类负反馈也落进
    事件流，归纳时当作「低效经验」处理，避免经验层只看见报错的坑。
    """
    try:
        if not session_id:
            return
        if _is_experiment_session(session_id):
            return
        _append(_store_path(root), {
            "kind": "signal", "ts": _now(),
            "category": str(category or "")[:40],
            "detail": str(detail or "")[:300],
            "tool": str(tool or ""), "session": session_id,
            "source": classify_source(session_id),
        })
    except Exception:  # noqa: BLE001
        return


# ---------------------------------------------------------------------------
# 待修复清单
#
# 提示词规则已经教过、同一签名还是复发，说明不是措辞问题而是实现问题。
# 达到阈值就落一份清单到 待处理/，由人看源码；系统不自动改实现。
# ---------------------------------------------------------------------------

REPAIR_RELAPSE_THRESHOLD = 3
REPAIR_DIR_NAME = "待处理"


def _repair_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / REPAIR_DIR_NAME


# 工具 → 实现文件。修复候选据此把「提示教不动的坑」直接指到要改的源码，
# 让经验链条从「提醒」延伸到「改这一处」。只做定位，不自动改源码。
_TOOL_IMPL_MAP = {
    "read_file": "cortexia_workspace_tools.py",
    "grep_search": "cortexia_workspace_tools.py",
    "list_dir": "cortexia_workspace_tools.py",
    "glob_files": "cortexia_workspace_tools.py",
    "write_file": "cortexia_workspace_tools.py",
    "apply_patch": "cortexia_workspace_tools.py",
    "execute_command": "cortexia_workspace_tools.py",
    "eda_invoke": "plugins/eda/tools.py",
    "eda_open": "plugins/eda/tools.py",
    "eda_documents": "plugins/eda/tools.py",
    "eda_open_document": "plugins/eda/tools.py",
    "eda_doc_api": "plugins/eda/tools.py",
    "pcb_route": "cortexia_pcb_router.py",
    "pcb_check_drc": "plugins/eda/tools.py",
    "pcb_query": "plugins/eda/tools.py",
    "sch_read": "plugins/eda/tools.py",
    "memory_search": "cortexia_memory_search.py",
    "ch_status": "cortexia_component_hub.py",
    "ch_search": "cortexia_component_hub.py",
}


def _impl_file(tool: str) -> str:
    return _TOOL_IMPL_MAP.get(str(tool or ""), "")


def _stub_content(tool: str, signature: str, rule: dict) -> str:
    trigger = str(rule.get("trigger") or "").strip()
    verify = str(rule.get("verify") or "").strip()
    return (
        '"""回归测试桩：经验层判定的工具实现缺陷。\n\n'
        f"工具：{tool}  签名：{signature}\n"
        f"触发特征：{trigger}\n"
        f"期望行为：{verify}\n\n"
        "补上可离线跑的复现与断言后，迁到 tests/ 运行。\n"
        '"""\n\n\n'
        f"def test_{tool}_{signature}():\n"
        "    # TODO: 构造最小输入复现「上面描述的错误」\n"
        "    # TODO: 断言修复后返回正确结果 / 不再报该错误\n"
        '    raise NotImplementedError("补上复现与断言")\n'
    )


def export_repair_tickets(root: str | Path | None = None,
                          threshold: int = REPAIR_RELAPSE_THRESHOLD,
                          now: datetime | None = None) -> list[str]:
    """把复发到阈值的规则导出成待修复清单，返回新写出的文件路径。"""
    now = now or datetime.now()
    rules = load_rules(root)
    events = _load_events(_store_path(root))
    written: list[str] = []

    for rule in rules:
        relapses = int(rule.get("relapses") or 0)
        if relapses < threshold:
            continue
        if int(rule.get("repair_relapses") or 0) >= relapses:
            continue

        signatures = rule.get("signatures") or []
        evidence = [
            event for event in events
            if event.get("kind") == "fail"
            and event.get("signature") in signatures
        ][-3:]
        tool = (rule.get("tools") or ["（未限定工具）"])[0]
        first_sig = signatures[0] if signatures else rule.get("id", "unknown")

        lines = [
            f"# 工具实现缺陷待修复：{tool}",
            "",
            f"- 生成时间：{now.isoformat(timespec='seconds')}",
            f"- 规则：{rule.get('id')}（状态 {rule.get('status')}）",
            f"- 签名：{'、'.join(f'`{sig}`' for sig in signatures) or '无'}",
            f"- 命中 {rule.get('hits', 0)} 次 / 成功 {rule.get('successes', 0)} 次"
            f" / 复发 {relapses} 次",
            "",
            "## 规则说的是",
            "",
            f"- 触发：{rule.get('trigger', '')}",
            f"- 检查：{rule.get('check', '')}",
            f"- 动作：{rule.get('action', '')}",
            f"- 验证：{rule.get('verify', '')}",
            "",
            "## 复发证据",
            "",
        ]
        if evidence:
            for event in evidence:
                lines.extend([
                    f"### {event.get('ts')}  会话 {event.get('session')}",
                    "",
                    f"- 工具：{event.get('tool')}",
                    f"- 参数：`{json.dumps(event.get('args') or {}, ensure_ascii=False)}`",
                    f"- 错误：{str(event.get('error') or '')[:400]}",
                    "",
                ])
        else:
            lines.extend(["（日志已轮转，没有保留最近失败原文，按签名复现即可。）", ""])

        impl = _impl_file(tool)
        safe_tool = re.sub(r"[^A-Za-z0-9_]+", "_", tool).strip("_") or "tool"
        stub_rel = f"stubs/{safe_tool}-{first_sig}_test.py"
        lines.extend([
            "## 修复候选（经验→代码闭环）",
            "",
            f"- 目标实现：{impl or '（未映射到具体文件，需人工定位）'}",
            f"- 回归测试桩：`{stub_rel}`（已生成在同目录，补上复现与断言即可跑）",
            "- 落法：先补桩里的复现与断言，再改实现让测试通过，最后跑相关测试确认。",
            "",
            "## 为什么交给人",
            "",
            "提示词规则已经教过，仍然以同一签名失败，说明问题在调用路径、外部依赖"
            "或实现本身，不是措辞能解决的。系统生成修复候选和测试桩，但不自动改源码。",
            "",
            "## 处理建议",
            "",
            "1. 按上面的参数复现一次，确认错误可重现。",
            "2. 在「目标实现」里定位：优先看报错点附近的异常分支和外部依赖。",
            "3. 补全测试桩，改实现直到测试通过。",
            "4. 跑 `python cortexia-ai.py health-check` 和相关测试。",
            "5. 用 `python cortexia-ai.py experience rules` 看规则是否还在复发。",
            "",
            "注意：cortexia_workspace.py、cortexia_workspace_tools.py、"
            "cortexia_permissions.py、cortexia_spill.py、tests/ 是只读内核，不在可改范围。",
            "",
        ])

        directory = _repair_dir(root)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"待修复-{rule.get('id')}-{now.strftime('%Y%m%d')}.md"
            path.write_text("\n".join(lines), encoding="utf-8")
            stub_dir = directory / "stubs"
            stub_dir.mkdir(parents=True, exist_ok=True)
            (stub_dir / f"{safe_tool}-{first_sig}_test.py").write_text(
                _stub_content(tool, first_sig, rule), encoding="utf-8")
        except OSError:
            continue

        rule["repair_relapses"] = relapses
        rule["repair_ticket"] = str(path)
        rule["repair_exported"] = now.isoformat(timespec="seconds")
        written.append(str(path))

    if written:
        save_rules(rules, root)
    return written


def normalize_error(text: object) -> str:
    """把错误消息里的路径、数字、ID、时间、标点抹平，留结构。"""
    value = str(text or "").strip()
    for pattern, replacement in _NORMALIZE_RULES:
        value = re.sub(pattern, replacement, value)
    value = re.sub(r"[，。！？；：、,.!?;:()\[\]【】\"']+", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:160] or "unknown"


_PATH_FAMILY_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]{1,30})-[0-9a-f]{6,}")


def error_feature(error: object) -> str:
    """抽不参与抹平的结构特征：路径族这类能区分根因、又不该被合并的标记。

    .spill 下 pcb_query-<hash>.txt、read_file-<hash>.txt 这类临时文件，抹平路径
    后全变成一个签名，但它们族不同、根因也不同。保留族名让同类聚在一起、
    异类不混。
    """
    text = str(error or "")
    families = sorted({m.group(1) for m in _PATH_FAMILY_RE.finditer(text)})
    return ",".join(families)[:80]


def failure_signature(tool: str, error: object, args: dict | None,
                      error_code: object = "") -> str:
    """签名 = 工具 + 归一化错误模板 + 参数键 + error_code + 路径族。

    旧签名只看前三项，会把「同工具不同错误类别」并成一个坑；这里把
    error_code 和路径族带进来，让同签名真正同根因。
    """
    keys = ",".join(sorted((args or {}).keys()))
    code = str(error_code or "").strip()
    feature = error_feature(error)
    raw = f"{tool}|{normalize_error(error)}|{keys}|{code}|{feature}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _brief_args(args: dict | None, limit: int = 60) -> dict:
    brief: dict[str, str] = {}
    for key, value in (args or {}).items():
        text = str(value).replace("\n", " ")
        brief[key] = text[:limit] + ("…" if len(text) > limit else "")
    return brief


def _load_events(path: Path) -> list[dict]:
    try:
        stat = path.stat()
    except OSError:
        return []
    cache_key = str(path)
    cached = _CACHE.get(cache_key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    events: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    _CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, events)
    return events


def _rotate(path: Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    path.write_text("\n".join(lines[-KEEP_LINES:]) + "\n", encoding="utf-8")


def _append(path: Path, event: dict) -> None:
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > MAX_BYTES:
                _rotate(path)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            return
        _CACHE.pop(str(path), None)


def _resolved_after(events: list[dict], failure: dict) -> bool:
    """失败之后，同工具、同会话有没有成功过。"""
    tool = failure.get("tool")
    session = failure.get("session")
    at = failure.get("ts") or ""
    return any(
        event.get("kind") == "ok"
        and event.get("tool") == tool
        and event.get("session") == session
        and (event.get("ts") or "") >= at
        for event in events
    )


def similar_failures(events: list[dict], signature: str,
                     limit: int = MAX_SIMILAR) -> list[dict]:
    prior = [
        event for event in events
        if event.get("kind") == "fail"
        and event.get("signature") == signature
        and _event_is_real(event)
    ][-limit:]
    return [
        {
            "at": event.get("ts"),
            "tool": event.get("tool"),
            "session": event.get("session"),
            "error": str(event.get("error") or "")[:300],
            "args": event.get("args") or {},
            "resolved_after": _resolved_after(events, event),
        }
        for event in reversed(prior)
    ]


# 第二阶段（LLM 归纳）的启动条件：数据跨够一周、失败够量、确实有重复模式。
# 阈值写在代码里，晨报和 experience stats 都会显示，不用靠记忆判断。
REVIEW_MIN_DAYS = 7
REVIEW_MIN_FAILS = 10
REVIEW_MIN_REPEATED = 2


def summary(root: str | Path | None = None, days: int = 7,
            now: datetime | None = None) -> dict:
    """统计时间窗内的失败规模，判断是否到了做规则归纳的时候。"""
    now = now or datetime.now()
    cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")
    events = _load_events(_store_path(root))
    recent = [event for event in events
              if (event.get("ts") or "") >= cutoff
              and _event_is_real(event)]
    fails = [event for event in recent
             if event.get("kind") == "fail"
             and _event_is_real(event)]

    groups: dict[str, list[dict]] = {}
    for event in fails:
        groups.setdefault(event.get("signature") or "?", []).append(event)
    repeated = {sig: items for sig, items in groups.items() if len(items) >= 2}

    first_ts = min(
        (event.get("ts") for event in events
         if event.get("kind") == "fail" and event.get("ts")),
        default="")
    span_days = 0
    if first_ts:
        first = _parse_time(first_ts)
        if first is not None:
            span_days = (now.replace(tzinfo=None) - first).days

    unresolved = sum(
        1 for event in fails if not _resolved_after(events, event))

    signals = [event for event in recent
               if event.get("kind") == "signal" and _event_is_real(event)]
    signal_categories: dict[str, int] = {}
    for event in signals:
        cat = str(event.get("category") or "other")
        signal_categories[cat] = signal_categories.get(cat, 0) + 1

    return {
        "days": days,
        "events": len(recent),
        "fails": len(fails),
        "signatures": len(groups),
        "repeated": len(repeated),
        "unresolved": unresolved,
        "signals": len(signals),
        "signal_categories": signal_categories,
        "span_days": span_days,
        "max_repeat": max((len(items) for items in groups.values()), default=0),
        "ready": (
            span_days >= REVIEW_MIN_DAYS
            and len(fails) >= REVIEW_MIN_FAILS
            and len(repeated) >= REVIEW_MIN_REPEATED
        ),
    }


# ---------------------------------------------------------------------------
# 经验库体检（监察机制）
#
# 经验层会自己长东西：一次性噪声签名、空话规则、误报缺口、低效信号扎堆。
# 光靠每日归纳不会清掉这些，久了库就被垃圾撑大、规则也失真。audit 用确定性
# 判据给出「健康 / 需关注 / 脏」，分级列问题；prune 只清明确安全的垃圾
# （非真实来源事件、过期的已解决缺口），其余只报告不自动删。
# ---------------------------------------------------------------------------

AUDIT_ONE_SHOT_WARN = 0.5      # 一次性签名占比超过它，提示签名碎片化/噪声多
AUDIT_EMPTY_TEXT_MIN = 6       # 规则 trigger/action 短于它，疑似空话
AUDIT_INEFFECTIVE_MIN_HITS = 5  # 命中这么多次仍常复发，判定规则无效
AUDIT_INEFFECTIVE_MAX_RATE = 0.3
AUDIT_STALE_CANDIDATE_DAYS = 30
AUDIT_SIGNAL_FLOOD = 5          # 单会话低效信号达到它，提示扎堆
AUDIT_LOG_WARN_BYTES = 1_500_000
_VAGUE_RULE_WORDS = ("注意", "谨慎", "小心", "保持", "检查环境", "尽量", "适当", "尝试")


def _rule_looks_empty(rule: dict) -> bool:
    action = str(rule.get("action") or "").strip()
    trigger = str(rule.get("trigger") or "").strip()
    if len(action) < AUDIT_EMPTY_TEXT_MIN or len(trigger) < AUDIT_EMPTY_TEXT_MIN:
        return True
    return len(action) <= 24 and any(w in action for w in _VAGUE_RULE_WORDS)


def audit(root: str | Path | None = None, days: int = 7,
          now: datetime | None = None) -> dict:
    """对经验库做确定性体检，返回规模、规则质量、缺口、信号的判定与分级问题。"""
    now = now or datetime.now()
    events = _load_events(_store_path(root))
    real = [e for e in events if _event_is_real(e)]
    non_real = [e for e in events if not _event_is_real(e)]
    fails = [e for e in real if e.get("kind") == "fail"]
    oks = [e for e in real if e.get("kind") == "ok"]
    signals = [e for e in real if e.get("kind") == "signal"]
    rules = load_rules(root)
    gaps = load_gaps(root)

    groups: dict[str, list[dict]] = {}
    for event in fails:
        groups.setdefault(event.get("signature") or "?", []).append(event)
    one_shot = {s: items for s, items in groups.items() if len(items) == 1}
    one_shot_resolved = {s: items for s, items in one_shot.items()
                         if _resolved_after(events, items[0])}
    sig_count = len(groups)
    one_shot_ratio = len(one_shot) / sig_count if sig_count else 0.0

    empty_rules, ineffective, stale = [], [], []
    status_counts = {"active": 0, "candidate": 0, "retired": 0}
    for rule in rules:
        status = rule.get("status") or "candidate"
        status_counts[status] = status_counts.get(status, 0) + 1
        if status == "retired":
            continue
        rid = rule.get("id")
        if _rule_looks_empty(rule):
            empty_rules.append(rid)
        hits = int(rule.get("hits") or 0)
        succ = int(rule.get("successes") or 0)
        if hits >= AUDIT_INEFFECTIVE_MIN_HITS and (succ / max(hits, 1)) < AUDIT_INEFFECTIVE_MAX_RATE:
            ineffective.append(rid)
        if status == "candidate" and not rule_metrics(rule)["sessions"]:
            created = _parse_time(rule.get("created") or rule.get("updated") or "")
            if created and (now.replace(tzinfo=None) - created).days >= AUDIT_STALE_CANDIDATE_DAYS:
                stale.append(rid)

    ok_tools = {e.get("tool") for e in oks if e.get("tool")}
    fp_gaps = []
    for gap in gaps:
        if gap.get("status") != "open":
            continue
        if gap.get("type") == "tool_missing" and (set(gap.get("tools") or []) & ok_tools):
            fp_gaps.append(gap.get("id"))
        elif gap.get("type") == "external_unavailable" and gap.get("capability") in ok_tools:
            fp_gaps.append(gap.get("id"))

    session_signals: dict[str, int] = {}
    for event in signals:
        sess = event.get("session") or "?"
        session_signals[sess] = session_signals.get(sess, 0) + 1
    flood = [s for s, n in session_signals.items() if n >= AUDIT_SIGNAL_FLOOD]

    path = _store_path(root)
    try:
        size = path.stat().st_size if path.exists() else 0
    except OSError:
        size = 0

    findings: list[dict] = []

    def _add(level: str, kind: str, count: int, action: str, sample=None) -> None:
        if count > 0:
            findings.append({"level": level, "kind": kind, "count": count,
                             "action": action, "sample": (sample or [])[:5]})

    if one_shot and one_shot_ratio >= AUDIT_ONE_SHOT_WARN:
        resolved_sample = list(one_shot_resolved) or list(one_shot)
        _add("warn", "one_shot_noise", len(one_shot),
             f"一次性失败签名占比高（其中 {len(one_shot_resolved)} 条之后已成功，可为噪声）；"
             "确认后不必逐条追", resolved_sample)
    _add("bad", "empty_rule_text", len(empty_rules),
         "规则措辞空泛，收紧 trigger/action 或退役", empty_rules)
    _add("bad", "ineffective_rule", len(ineffective),
         "规则命中多却常复发，转 repair 出修复候选或退役", ineffective)
    _add("warn", "stale_candidate_rule", len(stale),
         "候选规则长期无验证，复核来源或退役", stale)
    _add("warn", "false_positive_gap", len(fp_gaps),
         "缺口对应工具已成功过，属误报；下次该工具成功会自动 resolved", fp_gaps)
    _add("warn", "signal_flood", len(flood),
         "低效信号集中在少数会话，排查是否真的低效或信号误记", flood)
    _add("warn", "non_real_residue", len(non_real),
         "库里有非真实来源事件，可 audit --prune 清掉", [
             f"{e.get('kind')}:{e.get('session') or '-'}" for e in non_real])
    if size >= AUDIT_LOG_WARN_BYTES:
        _add("bad", "log_size", 1,
             f"事件文件 {size} 字节接近上限，考虑清理旧记录", [size])

    verdict = ("dirty" if any(f["level"] == "bad" for f in findings)
               else "attention" if findings else "healthy")

    return {
        "generated": _now(),
        "window_days": days,
        "verdict": verdict,
        "scale": {
            "events": len(events),
            "failures": len(fails),
            "signatures": sig_count,
            "one_shot": len(one_shot),
            "one_shot_ratio": round(one_shot_ratio, 3),
            "one_shot_resolved": len(one_shot_resolved),
            "signals": len(signals),
            "file_bytes": size,
        },
        "rules": {
            "active": status_counts.get("active", 0),
            "candidate": status_counts.get("candidate", 0),
            "retired": status_counts.get("retired", 0),
            "empty_text": len(empty_rules),
            "ineffective": len(ineffective),
            "stale": len(stale),
        },
        "gaps": {
            "open": sum(1 for g in gaps if g.get("status") == "open"),
            "resolved": sum(1 for g in gaps if g.get("status") == "resolved"),
            "false_positive": len(fp_gaps),
        },
        "signals": {"total": len(signals), "flood_sessions": flood},
        "findings": findings,
        "prunable": {
            "non_real_events": len(non_real),
            "stale_resolved_gaps": sum(
                1 for g in gaps if g.get("status") == "resolved"),
        },
    }


def prune(root: str | Path | None = None, now: datetime | None = None,
          gap_days: int = 7) -> dict:
    """清掉明确安全的垃圾：非真实来源事件、已解决且过了 gap_days 的缺口。"""
    now = now or datetime.now()
    path = _store_path(root)
    events = _load_events(path)
    kept = [e for e in events if _event_is_real(e)]
    removed_events = len(events) - len(kept)
    if removed_events:
        backup = path.with_suffix(f".jsonl.bak-prune-{now.strftime('%Y%m%d_%H%M%S')}")
        try:
            shutil.copy2(path, backup)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                "\n".join(json.dumps(e, ensure_ascii=False) for e in kept) + "\n",
                encoding="utf-8")
            tmp.replace(path)
        except OSError:
            return {"error": "清理事件失败", "events": 0, "gaps": 0}

    gaps = load_gaps(root)
    kept_gaps = []
    for gap in gaps:
        if gap.get("status") == "resolved":
            rt = _parse_time(gap.get("resolved_at") or "")
            if rt and (now.replace(tzinfo=None) - rt).days >= gap_days:
                continue
        kept_gaps.append(gap)
    removed_gaps = len(gaps) - len(kept_gaps)
    if removed_gaps:
        save_gaps(kept_gaps, root)
    return {"events": removed_events, "gaps": removed_gaps}


SYSTEM_REVIEW = """你是经验归纳员。给你一批工具失败记录和现有规则。

任务：
1. 找出本质相同的失败（不同签名、不同工具、不同错误措辞都可能是一类），归纳成可执行规则。
2. 每条规则必须四项齐全，缺一不可：
   - trigger：什么条件下适用，要具体到工具、错误特征或参数结构
   - check：动手前先做哪一步确认
   - action：具体怎么做
   - verify：怎么判断这次做对了
3. 只能引用输入 failures 里出现过的 signature，不要编造。tools 可留空表示所有工具。
4. 宁可少，不要写“注意检查环境”“保持谨慎”这类空话。没有可靠规律就返回空 rules。
5. 现有规则可以改措辞（带 id 输出）或淘汰（放进 retire 数组），不要重复造同签名的规则。
6. 规则必须能在调用侧执行：选对工具、补齐真正缺失的参数、换参数、先查询再操作。不能要求修改源码或打补丁。
7. 参数结构以工具 schema 为准，不要臆造必填字段。错误里出现 traceback、插件内部路径、库内部报错，或 schema 本身没有缺失字段时，这是实现缺陷，不要写成“补齐参数”；这类不要产出规则，交给 relapse 待修复清单。
8. low_efficiency 里是「没报错但低效」的信号（反复探测、原地打转、质量指标不降）。这类可归纳成「换策略/不要同参重试」的规则，但不要写成具体工具调用步骤。

严格输出 JSON，不要 markdown 代码块：
{"rules":[{"id":"已有规则 id（可选）","signatures":["..."],"tools":["..."],"trigger":"...","check":"...","action":"...","verify":"..."}],"retire":["rule_id"]}"""


def _clean_rule(raw: dict, known_signatures: set[str]) -> dict | None:
    if not isinstance(raw, dict):
        return None
    signatures = [
        sig for sig in (raw.get("signatures") or [])
        if isinstance(sig, str) and sig in known_signatures
    ]
    if not signatures:
        return None
    fields: dict[str, str] = {}
    for key in RULE_FIELDS:
        value = str(raw.get(key) or "").strip()
        if len(value) < 4 or len(value) > 240:
            return None
        fields[key] = value
    tools = [
        tool for tool in (raw.get("tools") or [])
        if isinstance(tool, str) and tool.strip()
    ][:5]
    return {"signatures": sorted(set(signatures)), "tools": tools, **fields}


def _rule_matches(rule: dict, signature: str, tool: str) -> bool:
    if rule.get("status") not in ("candidate", "active"):
        return False
    if signature not in (rule.get("signatures") or []):
        return False
    tools = rule.get("tools") or []
    return not tools or tool in tools


# ---------------------------------------------------------------------------
# 规则判据：会话级连续量 + 留一会话稳定性
#
# 旧判据是“成功一次升级、复发两次降级”，同一个会话里连续失败会重复计数，
# 单次运行就能决定规则状态。新判据先把同一会话的多次结算压成一条结果，
# 再算 Beta 后验均值，并用留一会话重算状态，检查结论是否靠单个会话撑着。
# ---------------------------------------------------------------------------


def _posterior_mean(successes: int, total: int) -> float:
    return (successes + 1) / (total + 2) if total >= 0 else 0.5


def _suggest_status(successes: int, failures: int) -> str:
    total = successes + failures
    if total <= 0:
        return "candidate"
    mean = _posterior_mean(successes, total)
    if (total >= RULE_ACTIVE_MIN_SESSIONS
            and successes >= RULE_ACTIVE_MIN_SUCCESS_SESSIONS
            and mean >= RULE_ACTIVE_MIN_POSTERIOR):
        return "active"
    if (total >= RULE_DEMOTE_MIN_SESSIONS
            and failures >= RULE_RETIRE_MIN_FAIL_SESSIONS
            and mean <= RULE_RETIRE_MAX_POSTERIOR):
        return "retired"
    return "candidate"


def rule_session_items(rule: dict) -> list[dict]:
    """返回规则的会话级结果，同一会话只保留最后一次结算。"""
    items = rule.get("session_outcomes")
    if not isinstance(items, list):
        return []
    latest: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        session = str(item.get("session") or "")
        outcome = str(item.get("outcome") or "")
        if not session or outcome not in ("ok", "fail"):
            continue
        latest[session] = {
            "session": session,
            "outcome": outcome,
            "ts": str(item.get("ts") or ""),
        }
    return sorted(latest.values(), key=lambda item: item.get("ts") or "")


def rule_metrics(rule: dict) -> dict:
    """规则质量指标。全部来自会话级结果，不依赖单次调用计数。"""
    items = rule_session_items(rule)
    successes = sum(1 for item in items if item["outcome"] == "ok")
    failures = len(items) - successes
    total = len(items)
    mean = _posterior_mean(successes, total) if total else 0.5
    suggested = _suggest_status(successes, failures)

    flips = 0
    if total > 1:
        for index in range(total):
            remain = items[:index] + items[index + 1:]
            remain_ok = sum(1 for item in remain if item["outcome"] == "ok")
            remain_fail = len(remain) - remain_ok
            if _suggest_status(remain_ok, remain_fail) != suggested:
                flips += 1

    return {
        "sessions": total,
        "success_sessions": successes,
        "fail_sessions": failures,
        "success_rate": round(successes / total, 4) if total else 0.0,
        "posterior": round(mean, 4),
        "suggested": suggested,
        "promotion_stable": (
            suggested == "active" and flips <= RULE_ACTIVE_MAX_LOSO_FLIPS
        ),
        "loso_flips": flips,
        "unstable": flips > RULE_ACTIVE_MAX_LOSO_FLIPS,
        "degenerate": total > 0 and (successes == 0 or failures == 0) and total < 4,
    }


def _record_session_outcome(rule: dict, session: str, outcome: str,
                            stamp: str) -> None:
    session = str(session or "")
    if not session or outcome not in ("ok", "fail"):
        return
    items = [
        item for item in (rule.get("session_outcomes") or [])
        if isinstance(item, dict) and item.get("session") != session
    ]
    items.append({"session": session, "outcome": outcome, "ts": stamp})
    items.sort(key=lambda item: item.get("ts") or "")
    rule["session_outcomes"] = items[-RULE_MAX_SESSIONS:]


def _apply_rule_status(rule: dict) -> None:
    """按会话级指标更新状态。

    已退役的规则不自动复活。证据不足时保持现状，不因为样本少就降级。
    """
    status = rule.get("status") or "candidate"
    if status == "retired":
        return
    metrics = rule_metrics(rule)
    suggested = metrics["suggested"]
    sessions = metrics["sessions"]

    if status == "active":
        if suggested == "retired":
            rule["status"] = "retired"
        elif sessions < RULE_DEMOTE_MIN_SESSIONS:
            # 旧判据可能在只有一两次成功时就升级，证据不足不能继续算生效
            rule["status"] = "candidate"
        elif (metrics["posterior"] <= RULE_DEMOTE_MAX_POSTERIOR
              or (metrics["fail_sessions"] >= 3
                  and metrics["posterior"] <= 0.6)):
            rule["status"] = "candidate"
        return

    if metrics["promotion_stable"]:
        rule["status"] = "active"
    elif suggested == "retired":
        rule["status"] = "retired"
    else:
        rule["status"] = "candidate"


def _pending_injects(events: list[dict], session: str, tool: str,
                     signature: str | None = None) -> list[dict]:
    done = {
        event.get("inject") for event in events
        if event.get("kind") == "outcome"
    }
    return [
        event for event in events
        if event.get("kind") == "inject"
        and event.get("id") not in done
        and event.get("session") == session
        and event.get("tool") == tool
        and (signature is None or event.get("signature") == signature)
    ]


def _backfill_session_outcomes(rule: dict, events: list[dict]) -> None:
    """旧规则没有会话级记录时，从历史 inject/outcome 回填一次。"""
    if rule.get("session_outcomes"):
        return
    rule_id = str(rule.get("id") or "")
    if not rule_id:
        return
    injections = {
        event.get("id"): event for event in events
        if event.get("kind") == "inject" and event.get("id")
    }
    items: dict[str, dict] = {}
    for event in events:
        if event.get("kind") != "outcome":
            continue
        injection = injections.get(event.get("inject")) or {}
        if str(event.get("rule") or injection.get("rule") or "") != rule_id:
            continue
        session = str(
            event.get("session") or injection.get("session")
            or event.get("inject") or ""
        )
        if not session:
            continue
        items[session] = {
            "session": session,
            "outcome": str(event.get("outcome") or ""),
            "ts": str(event.get("ts") or ""),
        }
    if items:
        ordered = sorted(items.values(), key=lambda item: item.get("ts") or "")
        rule["session_outcomes"] = ordered[-RULE_MAX_SESSIONS:]


def _settle_outcomes(events: list[dict], session: str, tool: str,
                     signature: str | None, outcome: str,
                     root: str | Path | None = None) -> int:
    """把之前注入、还没结算的规则按本次实际结果升降。"""
    pending = _pending_injects(events, session, tool, signature)
    if not pending:
        return 0
    rules = load_rules(root)
    index = {rule.get("id"): rule for rule in rules}
    path = _store_path(root)
    stamp = _now()
    changed = False
    settled = 0
    relapsed = False
    for injection in pending:
        _append(path, {
            "kind": "outcome", "inject": injection.get("id"),
            "rule": injection.get("rule"), "outcome": outcome, "ts": stamp,
            "session": session, "signature": injection.get("signature") or "",
        })
        rule = index.get(injection.get("rule"))
        if rule is None:
            continue
        settled += 1
        _backfill_session_outcomes(rule, events)
        if outcome == "ok":
            rule["successes"] = int(rule.get("successes") or 0) + 1
        else:
            rule["relapses"] = int(rule.get("relapses") or 0) + 1
            relapsed = True
        # 会话级判据：同一会话的多次结算只保留最后一次结果
        _record_session_outcome(
            rule,
            session or str(injection.get("session") or injection.get("id") or ""),
            outcome, stamp,
        )
        _apply_rule_status(rule)
        rule["last_verified"] = stamp
        changed = True
    if changed:
        save_rules(rules, root)
    if relapsed:
        try:
            export_repair_tickets(root)
        except Exception:
            pass
    return settled


def _inject_rules(session: str, tool: str, signature: str,
                  root: str | Path | None = None) -> list[dict]:
    """命中规则时注入工具结果，并记录 inject 事件等待实际结果验证。"""
    rules = load_rules(root)
    matched = [rule for rule in rules if _rule_matches(rule, signature, tool)]
    matched.sort(
        key=lambda rule: (rule.get("status") != "active",
                          -int(rule.get("hits") or 0)),
    )
    matched = matched[:MAX_INJECT]
    if not matched:
        return []

    stamp = _now()
    path = _store_path(root)
    hints: list[dict] = []
    for rule in matched:
        rule["hits"] = int(rule.get("hits") or 0) + 1
        rule["last_hit"] = stamp
        _append(path, {
            "kind": "inject", "id": f"inj_{uuid.uuid4().hex[:8]}",
            "rule": rule.get("id"), "signature": signature,
            "tool": tool, "session": session, "ts": stamp,
        })
        hints.append({
            "id": rule.get("id"),
            "status": rule.get("status"),
            "trigger": rule.get("trigger"),
            "check": rule.get("check"),
            "action": rule.get("action"),
            "verify": rule.get("verify"),
            "hits": rule.get("hits"),
            "successes": int(rule.get("successes") or 0),
            "relapses": int(rule.get("relapses") or 0),
        })
    save_rules(rules, root)
    return hints


def _parse_review(raw: object) -> dict | None:
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _default_call_llm(system: str, user: str) -> str:
    try:
        import cortexia_llm_ops as llm_ops

        if llm_ops.enabled():
            text = llm_ops.call_operation("experience.review", system, user)
            if text:
                return text
    except Exception:
        pass
    from cortexia_session_extract import _call_llm
    return _call_llm(system, user)


def review(root: str | Path | None = None, now: datetime | None = None,
           call_llm=None, force: bool = False,
           dry_run: bool = False) -> dict:
    """每日经验抽象：把新失败和现有规则交给 LLM，产出候选规则。"""
    now = now or datetime.now()
    now_iso = now.isoformat(timespec="seconds")
    state = _load_state(root)
    last_review = state.get("last_review") or ""

    events = _load_events(_store_path(root))
    fails = [
        event for event in events
        if event.get("kind") == "fail"
        and (event.get("ts") or "") > last_review
        and _event_is_real(event)
    ]
    if not fails and not force:
        return {"skipped": "no_new_failures", "failures": 0}

    last_attempt = state.get("last_attempt") or ""
    if last_attempt and not force and not dry_run:
        attempt = _parse_time(last_attempt)
        if attempt is not None and now.replace(tzinfo=None) - attempt < timedelta(hours=1):
            return {"skipped": "retry_wait", "failures": len(fails)}

    rules = load_rules(root)
    known = {
        event.get("signature") for event in events
        if event.get("kind") == "fail" and event.get("signature")
    }
    # 事件文件会轮转，老规则的签名可能已经不在日志里，仍允许它们被更新
    for rule in rules:
        known.update(rule.get("signatures") or [])
    payload = {
        "failures": [
            {
                "signature": event.get("signature"),
                "tool": event.get("tool"),
                "session": event.get("session"),
                "ts": event.get("ts"),
                "error": str(event.get("error") or "")[:300],
                "args": event.get("args") or {},
            }
            for event in fails[-80:]
        ],
        "rules": [
            {
                "id": rule.get("id"),
                "status": rule.get("status"),
                "signatures": rule.get("signatures"),
                "trigger": rule.get("trigger"),
                "check": rule.get("check"),
                "action": rule.get("action"),
                "verify": rule.get("verify"),
                "hits": rule.get("hits", 0),
                "successes": rule.get("successes", 0),
                "relapses": rule.get("relapses", 0),
            }
            for rule in rules if rule.get("status") != "retired"
        ],
        "low_efficiency": [
            {
                "ts": event.get("ts"),
                "category": event.get("category"),
                "tool": event.get("tool"),
                "detail": str(event.get("detail") or "")[:200],
            }
            for event in events
            if event.get("kind") == "signal" and _event_is_real(event)
            and (event.get("ts") or "") > last_review
        ][-30:],
    }

    if not dry_run:
        state["last_attempt"] = now_iso
        _save_state(state, root)

    try:
        raw = (call_llm or _default_call_llm)(
            SYSTEM_REVIEW, json.dumps(payload, ensure_ascii=False, indent=1))
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}", "failures": len(fails)}
    if isinstance(raw, str) and raw.startswith("ERROR:"):
        return {"error": raw[:300], "failures": len(fails)}

    parsed = _parse_review(raw)
    if parsed is None:
        return {"error": "LLM 输出不是合法 JSON", "failures": len(fails)}

    index = {rule.get("id"): rule for rule in rules}
    by_signatures = {
        tuple(rule.get("signatures") or []): [rule]
        for rule in rules if rule.get("status") != "retired"
    }
    new_rules = 0
    updated = 0
    for raw_rule in parsed.get("rules") or []:
        clean = _clean_rule(raw_rule, known)
        if clean is None:
            continue
        key = tuple(clean["signatures"])
        existing = by_signatures.get(key)
        if existing:
            rule = existing[0]
            for field in RULE_FIELDS:
                rule[field] = clean[field]
            rule["tools"] = clean["tools"] or (rule.get("tools") or [])
            rule["updated"] = now_iso
            updated += 1
            continue

        rule_id = str(raw_rule.get("id") or "").strip()
        if rule_id and rule_id in index and index[rule_id].get("status") != "retired":
            rule = index[rule_id]
            for field in RULE_FIELDS:
                rule[field] = clean[field]
            rule["signatures"] = clean["signatures"]
            rule["tools"] = clean["tools"] or (rule.get("tools") or [])
            rule["updated"] = now_iso
            by_signatures[key] = [rule]
            updated += 1
            continue

        evidence = [
            {
                "ts": event.get("ts"),
                "session": event.get("session"),
                "error": str(event.get("error") or "")[:200],
                "signature": event.get("signature"),
            }
            for event in fails
            if event.get("signature") in clean["signatures"]
        ][-3:]
        rule = {
            "id": f"rule_{now.strftime('%Y%m%d')}_"
                  f"{hashlib.sha1('|'.join(clean['signatures']).encode()).hexdigest()[:6]}",
            "status": "candidate",
            "signatures": clean["signatures"],
            "tools": clean["tools"],
            **{field: clean[field] for field in RULE_FIELDS},
            "hits": 0, "successes": 0, "relapses": 0,
            "last_hit": "", "last_verified": "",
            "created": now_iso, "updated": now_iso,
            "evidence": evidence,
        }
        rules.append(rule)
        index[rule["id"]] = rule
        by_signatures[key] = [rule]
        new_rules += 1

    retired = 0
    for rule_id in parsed.get("retire") or []:
        rule = index.get(str(rule_id))
        if rule and rule.get("status") != "retired":
            rule["status"] = "retired"
            rule["updated"] = now_iso
            retired += 1

    for rule in rules:
        if rule.get("status") == "retired":
            continue
        last_seen = rule.get("last_hit") or rule.get("updated") or rule.get("created") or ""
        if not last_seen:
            continue
        seen = _parse_time(last_seen)
        if seen is not None and (now.replace(tzinfo=None) - seen).days >= RULE_STALE_DAYS:
            rule["status"] = "retired"
            retired += 1

    live = [rule for rule in rules if rule.get("status") != "retired"]
    if len(live) > MAX_RULES:
        live.sort(
            key=lambda rule: (rule.get("status") == "active",
                              int(rule.get("hits") or 0),
                              rule.get("last_hit") or rule.get("created") or ""),
            reverse=True,
        )
        for rule in live[MAX_RULES:]:
            rule["status"] = "retired"
            retired += 1

    counts = {status: 0 for status in RULE_STATUSES}
    for rule in rules:
        counts[rule.get("status") or "candidate"] = \
            counts.get(rule.get("status") or "candidate", 0) + 1

    result = {
        "failures": len(fails),
        "new": new_rules,
        "updated": updated,
        "retired": retired,
        "rules": counts,
        "dry_run": dry_run,
    }
    if not dry_run:
        save_rules(rules, root)
        state["last_review"] = now_iso
        state["last_summary"] = {
            "at": now_iso, "new": new_rules,
            "updated": updated, "retired": retired,
            "failures": len(fails),
        }
        _save_state(state, root)
        result["repair_tickets"] = len(export_repair_tickets(root, now=now))
    return result


def attach(session_id: str, tool: str, args: dict, result: dict,
           root: str | Path | None = None,
           source: str | None = None) -> dict:
    """给工具结果补历史失败和规则提示，并记录闭环验证事件。

    任何异常都吞掉，不影响工具调用本身。
    """
    try:
        # 只有真实会话才记录：测试、独立脚本、子代理的上下文没有会话 ID，
        # 记进来只会污染经验库
        if not session_id:
            return result
        if _is_experiment_session(session_id):
            return result
        src = source if source in _SOURCE_LABELS else classify_source(session_id)
        path = _store_path(root)
        # 用户主动拒绝 / Esc 中止不记，避免污染；但越权路径（denied 且带
        # error_code，如 PATH_ESCAPE）是 agent 的真实错误，必须记下来
        if result.get("aborted"):
            return result
        if result.get("denied") and not result.get("error_code"):
            return result

        events = _load_events(path)
        stamp = _now()

        if "error" not in result:
            _append(path, {
                "kind": "ok", "ts": stamp, "tool": tool,
                "session": session_id, "source": src,
            })
            _settle_outcomes(events, session_id, tool, None, "ok", root=root)
            _resolve_gaps_for_tool(tool, root=root)
            return result

        error = result.get("error")
        signature = failure_signature(tool, error, args, result.get("error_code"))

        prior = similar_failures(events, signature)

        # 先落盘本次失败，再结算旧规则：待修复清单要能读到这次失败的参数和错误原文
        _append(path, {
            "kind": "fail", "ts": stamp, "tool": tool,
            "session": session_id, "source": src, "signature": signature,
            "error_code": result.get("error_code", ""),
            "error": str(error)[:800],
            "args_keys": sorted((args or {}).keys()),
            "args": _brief_args(args),
        })

        # 结算之前注入的规则：同一会话同一签名再次失败，就算 relapse
        _settle_outcomes(events, session_id, tool, signature, "fail", root=root)

        hints = _inject_rules(session_id, tool, signature, root=root)

        # 外部依赖缺失单独登记，不混进 rules：它没有可执行动作，只能记 workaround
        _record_external_gap(session_id, tool, error, args, events, root=root)

        if prior or hints:
            result = dict(result)
            if prior:
                result["similar_failures"] = prior
            if hints:
                result["rule_hints"] = hints
            result["experience_hint"] = (
                "同类失败以前出现过。先看 similar_failures 里当时的环境，"
                "再按 rule_hints 的 trigger/check/action 做；规则不是真理，"
                "这次按它做成了还是又失败了，都会反过来更新规则。"
            )
        return result
    except Exception:  # noqa: BLE001
        return result


# ---------------------------------------------------------------------------
# 签名迁移：把历史事件的签名重算成新算法（加 error_code + 路径族）
#
# 新签名更细，会带来一批新哈希。为了让老规则不断链，迁移时把所有历史失败
# 重算一遍，建 旧→新 映射，再把规则里的 signatures 一并替换。
# ---------------------------------------------------------------------------


def migrate_signatures(root: str | Path | None = None) -> dict:
    path = _store_path(root)
    events = _load_events(path)
    mapping: dict[str, set[str]] = {}
    changed = 0
    for event in events:
        if event.get("kind") != "fail" or not event.get("signature"):
            continue
        old = str(event.get("signature"))
        new = failure_signature(
            event.get("tool") or "", event.get("error") or "",
            event.get("args") or {}, event.get("error_code") or "")
        if old != new:
            mapping.setdefault(old, set()).add(new)
            event["signature"] = new
            changed += 1

    if changed:
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(
                "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
                encoding="utf-8")
            tmp.replace(path)
        except OSError:
            return {"error": "写入事件文件失败", "events": 0, "rules": 0}

    rules = load_rules(root)
    rchanged = 0
    for rule in rules:
        sigs = rule.get("signatures") or []
        new_sigs: list[str] = []
        for sig in sigs:
            if sig in mapping:
                new_sigs.extend(sorted(mapping[sig]))
            else:
                new_sigs.append(sig)
        deduped = sorted(set(new_sigs))
        if deduped != sigs:
            rule["signatures"] = deduped
            rchanged += 1
    if rchanged:
        save_rules(rules, root)

    return {
        "events": changed,
        "rules": rchanged,
        "old_signatures": len(mapping),
    }


# ---------------------------------------------------------------------------
# 离线回放：同一批历史结算，旧判据 vs 新判据
# ---------------------------------------------------------------------------


def replay(root: str | Path | None = None) -> dict:
    """只读回放历史 inject/outcome，比较旧判据与新会话级判据。

    不修改规则库、不写事件。用于回答两个问题：
    1. 新判据会不会推翻现有规则状态；
    2. 有多少结论靠单个会话或机械同序撑着。
    """
    events = _load_events(_store_path(root))
    injections = {
        event.get("id"): event for event in events
        if event.get("kind") == "inject" and event.get("id")
    }
    grouped: dict[str, list[dict]] = {}
    unjoined = 0
    for outcome in events:
        if outcome.get("kind") != "outcome":
            continue
        injection = injections.get(outcome.get("inject")) or {}
        rule_id = str(outcome.get("rule") or injection.get("rule") or "")
        if not rule_id:
            continue
        session = str(
            outcome.get("session") or injection.get("session")
            or outcome.get("inject") or ""
        )
        if not injection:
            unjoined += 1
        grouped.setdefault(rule_id, []).append({
            "session": session,
            "outcome": str(outcome.get("outcome") or ""),
            "ts": str(outcome.get("ts") or ""),
            "signature": str(
                outcome.get("signature") or injection.get("signature") or ""
            ),
        })

    results: list[dict] = []
    for rule in load_rules(root):
        rule_id = str(rule.get("id") or "")
        outcomes = sorted(grouped.get(rule_id, []),
                          key=lambda item: item.get("ts") or "")

        # 旧判据回放：成功一次升级，复发两次降级，三次退役
        old_status = "candidate"
        old_successes = old_relapses = 0
        for item in outcomes:
            if item["outcome"] == "ok":
                old_successes += 1
                if old_status == "candidate" and old_relapses == 0:
                    old_status = "active"
            elif item["outcome"] == "fail":
                old_relapses += 1
                if old_status == "active" and old_relapses >= 2:
                    old_status = "candidate"
                if old_relapses >= 3:
                    old_status = "retired"

        # 新判据回放：同一会话压成一条，按会话级指标逐步更新状态
        new_status = "candidate"
        session_map: dict[str, dict] = {}
        for item in outcomes:
            session_map[item["session"]] = {
                "session": item["session"],
                "outcome": item["outcome"],
                "ts": item["ts"],
            }
            probe = {
                "status": new_status,
                "session_outcomes": sorted(
                    session_map.values(), key=lambda x: x.get("ts") or ""),
            }
            _apply_rule_status(probe)
            new_status = probe.get("status") or "candidate"

        metrics = rule_metrics({
            "status": new_status,
            "session_outcomes": sorted(
                session_map.values(), key=lambda x: x.get("ts") or ""),
        })

        # 时间顺序切分：前 70% 会话做训练，其余做 held-out（只报告，不参与升降级）
        ordered_sessions: list[str] = []
        for item in outcomes:
            if item["session"] not in ordered_sessions:
                ordered_sessions.append(item["session"])
        heldout = {"sessions": 0, "success_rate": None, "confirmed": None}
        if len(ordered_sessions) > 1:
            train_n = max(1, round(len(ordered_sessions) * 0.7))
            train = set(ordered_sessions[:train_n])
            test = set(ordered_sessions[train_n:])
            train_items = [
                item for item in session_map.values()
                if item["session"] in train
            ]
            test_items = [
                item for item in session_map.values()
                if item["session"] in test
            ]
            train_ok = sum(1 for item in train_items if item["outcome"] == "ok")
            train_metrics = rule_metrics({
                "session_outcomes": train_items,
            })
            test_ok = sum(1 for item in test_items if item["outcome"] == "ok")
            heldout = {
                "sessions": len(test_items),
                "success_rate": (
                    round(test_ok / len(test_items), 4) if test_items else None
                ),
                "confirmed": (
                    train_metrics["suggested"] == "active"
                    and bool(test_items)
                    and test_ok / len(test_items) >= RULE_ACTIVE_MIN_POSTERIOR
                ),
                "train_suggested": train_metrics["suggested"],
            }

        current = str(rule.get("status") or "candidate")
        # 已退役不自动复活；from_scratch 只用于说明新判据会怎么判
        new_from_scratch = new_status
        new_effective = "retired" if current == "retired" else new_from_scratch
        results.append({
            "id": rule_id,
            "tools": rule.get("tools") or [],
            "signatures": rule.get("signatures") or [],
            "current": current,
            "old_simulated": old_status,
            "new_from_scratch": new_from_scratch,
            "new_simulated": new_effective,
            "would_change": current != new_effective,
            "metrics": metrics,
            "legacy": {
                "hits": int(rule.get("hits") or 0),
                "successes": int(rule.get("successes") or 0),
                "relapses": int(rule.get("relapses") or 0),
            },
            "heldout": heldout,
        })

    results.sort(key=lambda item: item["id"])
    promote = [item["id"] for item in results
               if item["new_simulated"] == "active"
               and item["current"] != "active"]
    demote = [item["id"] for item in results
              if item["current"] == "active"
              and item["new_simulated"] != "active"]
    retire = [item["id"] for item in results
              if item["new_simulated"] == "retired"
              and item["current"] != "retired"]
    return {
        "rules": results,
        "summary": {
            "rules": len(results),
            "current_active": sum(1 for item in results if item["current"] == "active"),
            "new_active": sum(1 for item in results if item["new_simulated"] == "active"),
            "would_promote": promote,
            "would_demote": demote,
            "would_retire": retire,
            "unstable": sum(1 for item in results
                            if item["metrics"].get("unstable")),
            "heldout_confirmed": sum(
                1 for item in results if item["heldout"].get("confirmed")),
            "unjoined_outcomes": unjoined,
            "events": len(events),
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_experience(args, vault_dir: Path) -> None:
    """经验层查看与清理。"""
    sub = getattr(args, "experience_command", None) or "stats"
    path = _store_path(vault_dir)
    events = _load_events(path)
    fails = [event for event in events
             if event.get("kind") == "fail"
             and _event_is_real(event)]
    oks = [event for event in events
           if event.get("kind") == "ok"
           and _event_is_real(event)]

    if sub == "eval":
        result = replay(vault_dir)
        applied: list[str] = []
        if getattr(args, "apply", False):
            rules = load_rules(vault_dir)
            wanted = {
                item["id"]: item["new_simulated"] for item in result["rules"]
            }
            for rule in rules:
                target = wanted.get(rule.get("id") or "")
                if (target and rule.get("status") != "retired"
                        and rule.get("status") != target):
                    rule["status"] = target
                    rule["updated"] = _now()
                    applied.append(f"{rule.get('id')} -> {target}")
            if applied:
                save_rules(rules, vault_dir)
                # 应用后重新回放，保证输出和落盘状态一致
                result = replay(vault_dir)
        if getattr(args, "json", False):
            result["applied"] = applied
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        eval_summary = result["summary"]
        print(f"  回放规则 {eval_summary['rules']} 条，事件 {eval_summary['events']} 条")
        print(f"  当前生效 {eval_summary['current_active']} / "
              f"新判据生效 {eval_summary['new_active']}")
        if eval_summary["would_promote"]:
            print(f"  会升级: {', '.join(eval_summary['would_promote'])}")
        if eval_summary["would_demote"]:
            print(f"  会降级: {', '.join(eval_summary['would_demote'])}")
        if eval_summary["would_retire"]:
            print(f"  会退役: {', '.join(eval_summary['would_retire'])}")
        print(f"  留一会话不稳定 {eval_summary['unstable']} 条，"
              f"held-out 确认 {eval_summary['heldout_confirmed']} 条，"
              f"未关联 outcome {eval_summary['unjoined_outcomes']} 条")
        if applied:
            print(f"  已应用: {', '.join(applied)}")
        for item in result["rules"]:
            metrics = item["metrics"]
            heldout = item["heldout"]
            print(f"  {item['id']}  {item['current']} → {item['new_simulated']}"
                  f"  会话 {metrics['sessions']}"
                  f"（成功 {metrics['success_sessions']} / 失败 {metrics['fail_sessions']}）"
                  f"  后验 {metrics['posterior']:.3f}"
                  f"  留一翻转 {metrics['loso_flips']}")
            if heldout.get("sessions"):
                print(f"    held-out: {heldout['sessions']} 个会话，"
                      f"成功率 {heldout['success_rate']}，"
                      f"确认 {heldout['confirmed']}")
        return

    if sub == "clear":
        if not getattr(args, "yes", False):
            print("  加 --yes 确认清空。")
            return
        try:
            path.unlink()
            print("  已清空。")
        except FileNotFoundError:
            print("  没有记录。")
        except OSError as exc:
            print(f"  清空失败: {exc}")
        return

    if sub == "list":
        limit = getattr(args, "limit", 20) or 20
        if not fails:
            print("  没有失败记录。")
            return
        groups: dict[str, list[dict]] = {}
        for event in fails:
            groups.setdefault(event.get("signature", "?"), []).append(event)
        ordered = sorted(groups.items(), key=lambda item: item[1][-1].get("ts", ""),
                         reverse=True)
        for signature, items in ordered[:limit]:
            latest = items[-1]
            resolved = "已成功过" if _resolved_after(events, latest) else "未解决"
            print(f"  {signature}  x{len(items)}  {latest.get('ts')}  {resolved}")
            print(f"    {latest.get('tool')}: {str(latest.get('error'))[:120]}")
            print(f"    参数: {json.dumps(latest.get('args') or {}, ensure_ascii=False)[:160]}")
        return

    if sub == "rules":
        rules = load_rules(vault_dir)
        if not rules:
            print("  没有规则。")
            return
        history = {
            item["id"]: item for item in replay(vault_dir)["rules"]
        }
        for rule in rules:
            metrics = rule_metrics(rule)
            if metrics["sessions"] <= 0:
                seen = history.get(rule.get("id") or "")
                if seen and seen["metrics"]["sessions"] > 0:
                    metrics = seen["metrics"]
                    metrics = {**metrics, "source": "回放"}
            source = "（回放）" if metrics.get("source") == "回放" else ""
            print(f"  [{rule.get('status')}] {rule.get('id')}  "
                  f"命中 {rule.get('hits', 0)} / 成功 {rule.get('successes', 0)} / "
                  f"复发 {rule.get('relapses', 0)}  "
                  f"会话 {metrics['sessions']}（成功 {metrics['success_sessions']}）"
                  f"  后验 {metrics['posterior']:.3f}"
                  f"  留一翻转 {metrics['loso_flips']}{source}")
            print(f"    触发: {rule.get('trigger')}")
            print(f"    动作: {rule.get('action')}")
            if (rule.get("status") != "retired"
                    and metrics["sessions"] > 0
                    and metrics["suggested"] != rule.get("status")):
                print(f"    新判据建议: {metrics['suggested']}"
                      f"（experience eval 查看回放，--apply 可应用）")
        return

    if sub == "gaps":
        gaps = load_gaps(vault_dir)
        if not gaps:
            print("  没有能力缺口记录。")
            return
        for gap in gaps:
            print(f"  [{gap.get('status')}] {gap.get('type')}  "
                  f"{gap.get('capability')}  ({gap.get('error_kind')})  "
                  f"阻断 {gap.get('blocked_calls', 0)} 次")
            print(f"    最近: {gap.get('last_seen')}")
            evidence = gap.get("evidence") or []
            if evidence:
                print(f"    证据: {str(evidence[-1].get('error') or '')[:120]}")
            if gap.get("workaround"):
                print(f"    绕行: {gap.get('workaround')}")
        return

    if sub == "repair":
        written = export_repair_tickets(
            vault_dir,
            threshold=getattr(args, "threshold", REPAIR_RELAPSE_THRESHOLD),
        )
        if written:
            for path in written:
                print(f"  已生成: {path}")
        else:
            print("  没有达到阈值的规则。")
        return

    if sub == "migrate":
        result = migrate_signatures(vault_dir)
        print(f"  {json.dumps(result, ensure_ascii=False)}")
        return

    if sub == "signals":
        signals = [event for event in events
                   if event.get("kind") == "signal" and _event_is_real(event)]
        if not signals:
            print("  没有低效信号。")
            return
        for event in signals[-getattr(args, "limit", 20):]:
            print(f"  {event.get('ts')}  [{event.get('category')}]  "
                  f"{event.get('tool') or '-'}  {str(event.get('detail') or '')[:100]}")
        return

    if sub == "audit":
        result = audit(vault_dir)
        if getattr(args, "prune", False):
            result["pruned"] = prune(vault_dir)
        if getattr(args, "json", False):
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        print(f"  经验库体检: {result['verdict']}")
        s = result["scale"]
        print(f"  规模: 失败 {s['failures']} / 签名 {s['signatures']} / "
              f"一次性 {s['one_shot']}（{s['one_shot_ratio']:.0%}）/ 信号 {s['signals']}")
        if not result["findings"]:
            print("  未发现垃圾。")
        for f in result["findings"]:
            print(f"  [{f['level']}] {f['kind']} x{f['count']} -> {f['action']}")
            if f.get("sample"):
                print(f"      样本: {', '.join(str(x) for x in f['sample'])}")
        if result.get("pruned"):
            print(f"  已清理: {result['pruned']}")
        return

    if sub == "review":
        result = review(vault_dir, force=getattr(args, "force", False),
                        dry_run=getattr(args, "dry_run", False))
        print(f"  {json.dumps(result, ensure_ascii=False)}")
        return

    unique = len({event.get("signature") for event in fails})
    unresolved = sum(
        1 for event in fails if not _resolved_after(events, event))
    stats = summary(vault_dir, days=7)
    rules = rule_stats(vault_dir)
    gaps = load_gaps(vault_dir)
    open_gaps = sum(1 for gap in gaps if gap.get("status") == "open")
    print(f"  记录: {len(events)} 条（失败 {len(fails)} / 成功 {len(oks)}）")
    print(f"  失败签名: {unique} 种，未解决 {unresolved} 条")
    print(f"  近 7 天: 失败 {stats['fails']} 次 / {stats['signatures']} 类，"
          f"重复 {stats['repeated']} 类，未解决 {stats['unresolved']} 条")
    print(f"  规则: 生效 {rules['counts']['active']} / "
          f"候选 {rules['counts']['candidate']} / 退役 {rules['counts']['retired']}")
    print(f"  能力缺口: 未解决 {open_gaps} / 共 {len(gaps)}")
    if stats.get("signals"):
        cats = "、".join(f"{k} {v}"
                        for k, v in sorted(stats.get("signal_categories", {}).items()))
        print(f"  低效信号（近 7 天）: {stats['signals']} 条（{cats}）")
    if stats["ready"]:
        print("  状态: 数据量已过阈值，每日归纳会自动跑；也可以 experience review 手动触发。")
    else:
        print(f"  状态: 继续积累（阈值 {REVIEW_MIN_DAYS} 天 / "
              f"{REVIEW_MIN_FAILS} 次失败 / {REVIEW_MIN_REPEATED} 类重复；"
              f"当前跨度 {stats['span_days']} 天）")
    print(f"  文件: {path}")
