#!/usr/bin/env python3
"""cortexia_code_review — 代码评审子代理（学习 Codex /review 的 bug 定位骨架）

把「找 bug」从自由文本散文，升级成 rubric 判据 + 结构化 findings：

- REVIEW_RUBRIC      8 条「什么算 bug」判据 + P0-P3 严重度定义
- REVIEW_CONTRACT    严格 JSON 输出契约（file:line / priority / confidence / overall_correctness）
- parse_review_output 三级容错解析（整体 JSON → 截首个 {..} → 纯文本兜底），附字段归一
- render_review_markdown 渲染成带行号、可勾选的清单
- collect_git_diff   按 base 分支 / 暂存区取 diff 与变更文件（含未跟踪文本文件）
- run_review         注入式 runner，复用主循环的只读子代理，落盘到 .cortexia/reviews/

设计原则：模块零第三方依赖，不导入任何 cortexia 内部模块；子代理怎么跑由调用方注入
`runner(system_prompt, user_prompt) -> str`。这样既能在主循环里当工具用，也能在 CLI 里
dry-run 验真，还能单测。

用法（CLI）：
    python cortexia_code_review.py --dry-run --cwd E:/Cortexia --base HEAD
    python cortexia_code_review.py --parse-out review.txt      # 解析子代理返回并渲染
    python cortexia_code_review.py --self-test                 # 模块内建自检
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# rubric 与输出契约
# ---------------------------------------------------------------------------

REVIEW_RUBRIC = """你是一名严格的代码评审员，评审另一位工程师提交的改动。你的产出是「有价值、可执行的 bug 清单」，不是泛泛总结。

## 什么算一条合格的 finding（8 条判据，须尽量同时满足）
1. 有实质影响：真的影响正确性、性能、安全或可维护性，不是纯风格。
2. 定位明确、可执行：是一条具体的、能落地的缺陷，不是「这段代码整体有问题」这类模糊结论。
3. 由本次改动引入：只报这次 diff 带来的问题；历史遗留 bug 默认不报。
4. 作者知情后大概率会修：值得让原作者知道的，才报。
5. 不依赖未声明的假设：不能靠猜测作者意图或未写明的约定来判定为 bug。
6. 能指认受影响处：不能说「可能影响别处」，要能指出具体被影响的代码位置或路径。
7. 不是有意行为：明显是作者刻意为之的，不当 bug。
8. 有可复现的触发条件：能说清什么输入 / 场景会触发，以及触发后的错误结果。

若没有一条满足上述判据的问题，宁可返回空 findings，不要凑数。

## 严重度（priority）
- P0：数据损坏、越界 / 崩溃、静默伪造成功、安全漏洞等「放下一切先修」的问题。
- P1：功能错误、边界遗漏、错误被吞、契约字段缺失等「下个周期该修」的问题。
- P2：隐患、不一致、可维护性风险等「最终要修」的问题。
- P3：低价值改进（可读性等），锦上添花。"""

REVIEW_CONTRACT = """## 输出契约（必须严格遵守）
只输出一个 JSON 对象，不要 markdown 代码围栏，不要任何额外文字。字段如下：
{
  "overall_correctness": "patch is correct" 或 "patch is incorrect",
  "overall_explanation": "1-3 句，说明为什么给这个总体结论",
  "overall_confidence_score": 0.0 到 1.0,
  "findings": [
    {
      "title": "<=80 字，祈使句，概括问题",
      "body": "一段话，说清为什么是 bug：触发条件 + 错误结果 + 位置依据",
      "confidence_score": 0.0 到 1.0,
      "priority": 0 到 3（0=P0 1=P1 2=P2 3=P3）,
      "code_location": {
        "absolute_file_path": "文件路径",
        "line_range": {"start": 起始行, "end": 结束行}
      }
    }
  ]
}
纪律：
- line_range 尽量短（<=5-10 行），挑最能定位问题的子区间，且要落在本次 diff 内。
- body 一段话，不夸大严重度；拿不准的降低 confidence_score。
- 不输出修复补丁。"""

REVIEW_SYSTEM_PROMPT = REVIEW_RUBRIC + "\n\n" + REVIEW_CONTRACT

# 供 cortexia_api 直接把 code_review 挂进工具循环
REVIEW_TOOL_SCHEMA = {
    "name": "code_review",
    "description": (
        "以代码评审员视角评审当前工作区改动（相对 base，默认 HEAD），返回按严重度排序的"
        "结构化 bug 清单（文件:行 / P0-P3 / 置信度 / 总体结论）。只读，不改代码。"
        "适合用户说「评审一下我改的代码 / 找找这次改动有没有 bug / review 一下」时调用。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "base": {"type": "string", "description": "对比基线，默认 HEAD"},
            "intent": {"type": "string", "description": "额外关注点（可选，例如「重点看并发安全」）"},
            "max_steps": {
                "type": "integer",
                "minimum": 4,
                "maximum": 40,
                "description": "评审子代理的最大工具步数，默认 20",
            },
        },
    },
}


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class ReviewFinding:
    title: str
    body: str = ""
    confidence: float = 0.0
    priority: Optional[int] = None
    path: str = ""
    start: Optional[int] = None
    end: Optional[int] = None

    @property
    def priority_label(self) -> str:
        return "P%d" % self.priority if isinstance(self.priority, int) else "P?"

    def location(self) -> str:
        if not self.path:
            return ""
        if self.start is None:
            return self.path
        end = self.end if self.end is not None else self.start
        return "%s:%d-%d" % (self.path, self.start, end)

    def to_dict(self) -> dict:
        loc: dict = {"absolute_file_path": self.path}
        if self.start is not None:
            loc["line_range"] = {
                "start": self.start,
                "end": self.end if self.end is not None else self.start,
            }
        return {
            "title": self.title,
            "body": self.body,
            "confidence_score": round(self.confidence, 4),
            "priority": self.priority,
            "code_location": loc,
        }


@dataclass
class ReviewResult:
    overall_correctness: str = ""
    overall_explanation: str = ""
    overall_confidence: float = 0.0
    findings: list = field(default_factory=list)
    raw_text: str = ""
    parsed_mode: str = "fallback"  # "json" | "extracted" | "fallback"

    @property
    def display_verdict(self) -> str:
        if self.overall_correctness:
            return self.overall_correctness
        return "patch is incorrect" if self.findings else "patch is correct"

    @property
    def ok(self) -> bool:
        v = self.display_verdict.lower()
        return "correct" in v and "incorrect" not in v

    def counts(self) -> dict:
        out: dict = {}
        for f in self.findings:
            key = f.priority if isinstance(f.priority, int) else -1
            out[key] = out.get(key, 0) + 1
        return out

    def counts_label(self) -> str:
        counts = self.counts()
        parts = []
        for k in sorted(counts):
            label = "P%d" % k if k >= 0 else "P?"
            parts.append("%s×%d" % (label, counts[k]))
        return " / ".join(parts)

    def to_dict(self) -> dict:
        return {
            "overall_correctness": self.display_verdict,
            "overall_explanation": self.overall_explanation,
            "overall_confidence_score": round(self.overall_confidence, 4),
            "findings": [f.to_dict() for f in self.findings],
            "parsed_mode": self.parsed_mode,
        }


# ---------------------------------------------------------------------------
# 解析：三级容错 + 字段归一
# ---------------------------------------------------------------------------


def _strip_code_fences(text: str) -> str:
    t = (text or "").strip()
    # 去掉开头围栏行（如 ```json），无论围栏后是否紧跟内容
    if t.startswith("```"):
        nl = t.find("\n")
        t = (t[nl + 1:] if nl != -1 else "").strip()
    # 去掉结尾围栏（可能独占一行，也可能粘在最后一行末尾）
    if t.endswith("```"):
        t = t[:-3].strip()
    return t


def _remove_trailing_commas(text: str) -> str:
    out = []
    in_str = False
    esc = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
            elif ch == ",":
                j = i + 1
                while j < n and text[j] in " \t\r\n":
                    j += 1
                if j < n and text[j] in "}]":
                    i += 1  # 丢弃尾随逗号
                    continue
                out.append(ch)
            else:
                out.append(ch)
        i += 1
    return "".join(out)


def _first_json_object(text: str) -> Optional[str]:
    """截取第一个平衡的 {...}，跳过字符串里的花括号。"""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
    return None


def _try_load_json(text: str) -> Optional[dict]:
    candidate = _strip_code_fences(text)
    for attempt in (candidate, _remove_trailing_commas(candidate)):
        try:
            obj = json.loads(attempt)
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _as_float(value, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if 1.0 < f <= 100.0:  # 容忍 0-100 量表
        f = f / 100.0
    return max(0.0, min(1.0, f))


def _as_int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_priority(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 3 else None
    if isinstance(value, str):
        s = value.strip().upper()
        if s.startswith("P") and s[1:].isdigit():
            p = int(s[1:])
            return p if 0 <= p <= 3 else None
        if s.isdigit():
            p = int(s)
            return p if 0 <= p <= 3 else None
    return None


def _parse_line_range(value) -> tuple:
    start: Optional[int] = None
    end: Optional[int] = None
    if isinstance(value, dict):
        start = _as_int(value.get("start", value.get("start_line")))
        end = _as_int(value.get("end", value.get("end_line")))
    elif isinstance(value, (list, tuple)) and value:
        start = _as_int(value[0])
        if len(value) > 1:
            end = _as_int(value[1])
    elif isinstance(value, str):
        s = value.replace("\u2013", "-").replace("\u2014", "-").strip()
        if "-" in s:
            a, b = s.split("-", 1)
            start, end = _as_int(a), _as_int(b)
        else:
            start = _as_int(s)
    elif isinstance(value, int) and not isinstance(value, bool):
        start = value
    if start is not None and end is None:
        end = start
    return start, end


def _parse_finding(raw) -> Optional[ReviewFinding]:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or raw.get("summary") or raw.get("issue") or "").strip()
    body = str(raw.get("body") or raw.get("description") or raw.get("detail") or "").strip()
    conf = _as_float(raw.get("confidence_score", raw.get("confidence")))
    prio = _parse_priority(raw.get("priority", raw.get("severity")))

    loc = raw.get("code_location") or raw.get("location") or {}
    path = ""
    line_range = None
    if isinstance(loc, dict):
        path = str(
            loc.get("absolute_file_path")
            or loc.get("file_path")
            or loc.get("path")
            or loc.get("file")
            or ""
        ).strip()
        line_range = loc.get("line_range") or loc.get("lines")
    if not path:
        path = str(
            raw.get("absolute_file_path")
            or raw.get("file_path")
            or raw.get("path")
            or raw.get("file")
            or ""
        ).strip()
    if line_range is None:
        line_range = raw.get("line_range") or raw.get("lines")

    if line_range is not None:
        start, end = _parse_line_range(line_range)
    else:
        start = _as_int(raw.get("start_line", raw.get("line")))
        end = _as_int(raw.get("end_line"))
        if start is not None and end is None:
            end = start

    if not title and not body:
        return None
    return ReviewFinding(
        title=title or body[:60],
        body=body,
        confidence=conf,
        priority=prio,
        path=path,
        start=start,
        end=end,
    )


def parse_review_output(text: str) -> ReviewResult:
    """把子代理返回的文本解析成 ReviewResult，三级容错。"""
    raw = (text or "").strip()
    result = ReviewResult(raw_text=raw)

    obj = _try_load_json(raw)
    mode = "json"
    if obj is None:
        embedded = _first_json_object(raw)
        if embedded:
            obj = _try_load_json(embedded)
            if obj is not None:
                mode = "extracted"

    if obj is None:
        result.parsed_mode = "fallback"
        result.overall_explanation = raw
        result.overall_correctness = ""
        return result

    result.parsed_mode = mode
    result.overall_correctness = str(obj.get("overall_correctness") or "").strip()
    result.overall_explanation = str(
        obj.get("overall_explanation") or obj.get("overall_explanation_text") or ""
    ).strip()
    result.overall_confidence = _as_float(
        obj.get("overall_confidence_score", obj.get("overall_confidence"))
    )

    findings_raw = obj.get("findings") or []
    findings = []
    if isinstance(findings_raw, list):
        for item in findings_raw:
            parsed = _parse_finding(item)
            if parsed is not None:
                findings.append(parsed)
    # priority 升序（未知排最后），同优先级按置信度降序
    findings.sort(
        key=lambda f: (f.priority if isinstance(f.priority, int) else 9, -f.confidence)
    )
    result.findings = findings
    return result


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def render_review_markdown(result: ReviewResult, selection=None) -> str:
    lines = ["## 代码评审", ""]
    verdict = result.display_verdict
    lines.append("总体结论：%s（置信度 %.2f）" % (verdict, result.overall_confidence))
    if result.overall_explanation:
        lines.append("")
        lines.append(result.overall_explanation)

    if result.findings:
        lines.append("")
        lines.append("共 %d 条问题：%s" % (len(result.findings), result.counts_label()))
        lines.append("")
        for idx, f in enumerate(result.findings):
            if selection is None:
                checked = " "
            else:
                checked = "x" if (idx >= len(selection) or selection[idx]) else " "
            loc = f.location()
            loc_part = (" — %s" % loc) if loc else ""
            lines.append(
                "- [%s] %s %s%s（置信度 %.2f）"
                % (checked, f.priority_label, f.title, loc_part, f.confidence)
            )
            body = f.body or ""
            for body_line in body.splitlines() if body else []:
                lines.append("  %s" % body_line)
    else:
        lines.append("")
        lines.append("未发现符合判据的问题。")
    return "\n".join(lines).strip()


def summary_line(result: ReviewResult) -> str:
    short = "改动正确" if result.ok else "改动有问题"
    if result.findings:
        return "评审完成：%s，发现 %d 条（%s）" % (
            short,
            len(result.findings),
            result.counts_label(),
        )
    return "评审完成：%s，未发现问题" % short


# ---------------------------------------------------------------------------
# diff 采集
# ---------------------------------------------------------------------------

_SKIP_PREFIXES = (
    ".git/",
    ".cortexia/",
    "node_modules/",
    "desktop/node_modules/",
    "eda-extension/node_modules/",
    "dist/",
    "build/",
    "release/",
    "tmp/",
    "tools_tmp/",
    "__pycache__/",
)


def _run_git(args, cwd):
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as exc:  # git 不存在 / cwd 非仓库
        return 1, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _collect_untracked(cwd: str, files: list, max_file_chars: int = 8000,
                       max_total_chars: int = 30000) -> str:
    code, out, _ = _run_git(["ls-files", "--others", "--exclude-standard"], cwd)
    if code != 0:
        return ""
    chunks = []
    total = 0
    for rel in out.splitlines():
        rel = rel.strip()
        if not rel or any(rel.startswith(p) or ("/" + p) in ("/" + rel) for p in _SKIP_PREFIXES):
            continue
        full = os.path.join(cwd, rel)
        try:
            if os.path.getsize(full) > max_file_chars * 4:
                continue
            with open(full, "r", encoding="utf-8") as fh:
                content = fh.read(max_file_chars + 1)
        except (OSError, UnicodeDecodeError):
            continue
        if len(content) > max_file_chars:
            content = content[:max_file_chars] + "\n...[截断]...\n"
        block = "*** 新增文件（未跟踪）: %s\n%s\n" % (rel, content.rstrip())
        if total + len(block) > max_total_chars:
            break
        chunks.append(block)
        total += len(block)
        files.append(rel)
    return "\n".join(chunks)


def collect_git_diff(cwd, base="HEAD", staged=False, paths=None,
                     include_untracked=True) -> tuple:
    """返回 (diff_text, files, error)。base 为空则与工作区当前状态无关。

    base="HEAD" 时等价于评审「工作区相对 HEAD 的全部改动」（含已暂存+未暂存）。
    """
    cwd = str(cwd or ".")
    common = ["diff", "--no-color"]
    if staged:
        common.append("--cached")
    if base:
        common.append(base)

    file_args = list(common) + ["--name-only"]
    if paths:
        file_args += ["--", *paths]
    code, out, err = _run_git(file_args, cwd)
    if code != 0:
        return "", [], (err.strip() or "git diff 失败")
    files = [ln.strip() for ln in out.splitlines() if ln.strip()]

    diff_args = list(common)
    if paths:
        diff_args += ["--", *paths]
    code2, diff, err2 = _run_git(diff_args, cwd)
    if code2 != 0:
        return "", files, (err2.strip() or "git diff 失败")

    if include_untracked and not paths:
        extra = _collect_untracked(cwd, files)
        if extra:
            diff = diff.rstrip() + "\n\n" + extra
    return diff, files, ""


# ---------------------------------------------------------------------------
# prompt 组装与主流程
# ---------------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = max(0, limit - head - 40)
    omitted = len(text) - head - tail
    return "%s\n...[中间省略 %d 字符]...\n%s" % (text[:head], omitted, text[-tail:])


def build_review_prompt(diff, files=None, user_intent="", max_diff_chars=60000) -> str:
    diff = diff or ""
    files = files or []
    truncated = False
    if max_diff_chars and len(diff) > max_diff_chars:
        diff = _truncate(diff, max_diff_chars)
        truncated = True

    parts = ["请评审以下代码改动，按系统提示里的输出契约返回 JSON。"]
    if files:
        shown = files[:40]
        header = "变更文件（共 %d 个" % len(files)
        header += "，仅列前 40）：" if len(files) > 40 else "）："
        parts.append(header + "\n" + "\n".join("- %s" % p for p in shown))
    if user_intent and user_intent.strip():
        parts.append(
            "额外关注（用户意图，仅供聚焦，不构成放宽判据的理由）：\n" + user_intent.strip()
        )
    fence = "```diff\n" + diff.strip() + "\n```"
    if truncated:
        fence += "\n\n（注：diff 过长已截断，仅保留首尾部分）"
    parts.append(fence)
    return "\n\n".join(parts)


def run_review(diff, files, runner, cwd=None, user_intent="", out_dir=None,
               max_diff_chars=60000) -> dict:
    """注入式运行一次评审。

    runner(system_prompt, user_prompt) -> str  返回子代理的原始文本回答。
    cwd 给定时，把结果（JSON + Markdown）落盘到 .cortexia/reviews/。
    """
    user_prompt = build_review_prompt(
        diff, files, user_intent=user_intent, max_diff_chars=max_diff_chars
    )
    raw = runner(REVIEW_SYSTEM_PROMPT, user_prompt) or ""
    result = parse_review_output(raw)

    paths = {}
    if cwd:
        target_dir = out_dir or os.path.join(str(cwd), ".cortexia", "reviews")
        try:
            os.makedirs(target_dir, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            tag = os.urandom(2).hex()
            stem = "review-%s-%s" % (stamp, tag)
            json_path = os.path.join(target_dir, stem + ".json")
            md_path = os.path.join(target_dir, stem + ".md")
            with open(json_path, "w", encoding="utf-8") as fh:
                json.dump(result.to_dict(), fh, ensure_ascii=False, indent=2)
            with open(md_path, "w", encoding="utf-8") as fh:
                fh.write(render_review_markdown(result))
            paths = {"json": json_path, "md": md_path}
        except OSError as exc:
            paths = {"error": str(exc)}

    return {
        "result": result,
        "paths": paths,
        "system_prompt": REVIEW_SYSTEM_PROMPT,
        "user_prompt": user_prompt,
        "raw": raw,
    }


# ---------------------------------------------------------------------------
# 自检 / CLI
# ---------------------------------------------------------------------------


def _self_test() -> None:
    sample = """```json
    {
      "overall_correctness": "patch is incorrect",
      "overall_explanation": "有空指针风险。",
      "overall_confidence_score": 0.9,
      "findings": [
        {"title": "未判空直接取属性", "body": "user 可能为 None。",
         "confidence_score": 0.95, "priority": "P1",
         "code_location": {"absolute_file_path": "a.py",
                           "line_range": {"start": 10, "end": 12}}}
      ]
    }```"""
    r = parse_review_output(sample)
    assert r.parsed_mode == "json", r.parsed_mode
    assert len(r.findings) == 1
    f = r.findings[0]
    assert f.priority == 1 and f.start == 10 and f.end == 12, f
    assert "[ ] P1" in render_review_markdown(r)
    assert "a.py:10-12" in render_review_markdown(r)

    trail = '{"findings":[{"title":"x","priority":2,"confidence":50,},],}'
    r2 = parse_review_output(trail)
    assert r2.parsed_mode == "json" and r2.findings[0].priority == 2
    assert abs(r2.findings[0].confidence - 0.5) < 1e-6

    prose = "我先看了下，{这不是 json} 整体还行。"
    r3 = parse_review_output(prose)
    assert r3.parsed_mode == "fallback"
    print("self-test ok")


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Cortexia 代码评审子代理（dry-run / 解析渲染）")
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--base", default="HEAD")
    parser.add_argument("--staged", action="store_true")
    parser.add_argument("--paths", nargs="*")
    parser.add_argument("--intent", default="")
    parser.add_argument("--dry-run", action="store_true",
                        help="采集 diff 并打印将发给评审子代理的 prompt，不调用模型")
    parser.add_argument("--parse-out", metavar="FILE",
                        help="解析并渲染子代理返回的评审文本（JSON 或 JSON 片段）")
    parser.add_argument("--max-diff-chars", type=int, default=60000)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        _self_test()
        return 0

    if args.parse_out:
        with open(args.parse_out, "r", encoding="utf-8") as fh:
            text = fh.read()
        result = parse_review_output(text)
        print(summary_line(result))
        print()
        print(render_review_markdown(result))
        return 0

    diff, files, err = collect_git_diff(
        args.cwd, base=args.base, staged=args.staged, paths=args.paths
    )
    if err:
        print("[dry-run] git diff 失败: %s" % err, file=sys.stderr)
    prompt = build_review_prompt(
        diff, files, user_intent=args.intent, max_diff_chars=args.max_diff_chars
    )
    print("=== SYSTEM PROMPT ===")
    print(REVIEW_SYSTEM_PROMPT)
    print()
    print("=== USER PROMPT（预览）===")
    if len(prompt) > 2000:
        print(prompt[:2000])
        print("\n...(截断打印，实际 prompt %d 字符)..." % len(prompt))
    else:
        print(prompt)
    print()
    print("[dry-run] 变更文件 %d 个，diff %d 字符，prompt %d 字符" % (len(files), len(diff), len(prompt)))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
