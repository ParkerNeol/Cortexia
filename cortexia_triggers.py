#!/usr/bin/env python3
"""cortexia_triggers — 条件触发器

日程是"到点提醒"；触发器是"条件成立时提醒"。用户说"帮我盯着链尾数量，
到 500 提醒我采用 embedding 方案"，模型就写一个 check(ctx) 脚本，守护进程
每隔一段时间跑一次，命中后走 outbox 推送。

安全边界（这不是真沙箱，只是防误操作）：
  - 脚本由模型生成，创建后默认 pending，必须 approve 才启用
  - AST 黑名单：只允许少量标准库，禁止 os/sys/subprocess/open/eval 等
  - 独立子进程执行，-I 隔离、最小环境变量、默认 15 秒超时
  - 只读 ctx：链图统计、笔记数、会话数、文件读取（限制在 vault 内）
  - 连续失败 3 次自动禁用；脚本全文可 list 出来人工审阅

脚本契约：
    def check(ctx):
        n = ctx.chain_stats()["tails_count"]
        return {"fire": n >= 500, "value": n, "detail": "..."}
返回 dict，fire 为真时把 message 里的 {value} 替换后推送。
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

import cortexia_outbox as outbox

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()

DEFAULT_INTERVAL_SECONDS = 300
MIN_INTERVAL_SECONDS = 30
DEFAULT_TIMEOUT_SECONDS = 10
DEFAULT_BUDGET_SECONDS = 25
DEFAULT_MAX_PER_TICK = 3
MAX_CODE_CHARS = 6000
MAX_OUTPUT_CHARS = 4000
MAX_CONSECUTIVE_ERRORS = 3

ALLOWED_IMPORTS = {
    "json", "math", "re", "datetime", "statistics", "collections",
}

# 这些名字直接拒绝：它们能绕过 import 限制或打开任意文件
DENY_NAMES = {
    "eval", "exec", "compile", "open", "__import__", "input", "breakpoint",
    "globals", "locals", "vars", "setattr", "delattr", "getattr",
    "memoryview", "help", "exit", "quit",
    "__builtins__", "__loader__", "__spec__", "__package__",
}

# 即便通过某种方式拿到对象，也挡住这些显式危险方法
DENY_ATTRIBUTES = {
    "system", "popen", "spawn", "spawnl", "spawnv", "fork", "forkpty",
    "execv", "execve", "import_module", "write_text", "write_bytes",
    "rmtree", "unlink", "rmdir", "chmod", "symlink",
}


RUNNER_SOURCE = r'''import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve()
CODE_PATH = Path(sys.argv[2])


class Ctx:
    """脚本能看到的只读上下文。所有路径都限制在 vault 内。"""

    def _safe(self, rel):
        path = (ROOT / str(rel)).resolve()
        if path != ROOT and ROOT not in path.parents:
            raise ValueError("path outside vault: %s" % rel)
        return path

    def chain_stats(self):
        base = ROOT / ".cortexia" / "chain_graph"

        def count(name):
            try:
                return len(json.loads((base / name).read_text(encoding="utf-8")))
            except Exception:
                return 0

        heads = count("heads.json")
        tails = count("tails.json")
        edges = 0
        try:
            data = json.loads((base / "head_to_tail.json").read_text(encoding="utf-8"))
            edges = sum(len(v) for v in data.values() if isinstance(v, list))
        except Exception:
            pass
        return {"heads_count": heads, "tails_count": tails, "edges_count": edges}

    def notes_count(self):
        base = ROOT / "知识"
        if not base.is_dir():
            return 0
        return sum(1 for _ in base.rglob("*.md"))

    def sessions_count(self):
        total = 0
        for pattern in ("project/*/sessions/*.yaml", "project/_sessions/*.log"):
            try:
                total += sum(1 for _ in ROOT.glob(pattern))
            except Exception:
                pass
        return total

    def file_exists(self, rel):
        try:
            return self._safe(rel).exists()
        except Exception:
            return False

    def read_text(self, rel, max_chars=20000):
        path = self._safe(rel)
        return path.read_text(encoding="utf-8", errors="replace")[:int(max_chars)]

    def list_dir(self, rel):
        path = self._safe(rel)
        if not path.is_dir():
            return []
        return sorted(p.name for p in path.iterdir())[:500]

    def today(self):
        return datetime.now().date().isoformat()

    def now(self):
        return datetime.now().astimezone().isoformat(timespec="seconds")


def main():
    code = CODE_PATH.read_text(encoding="utf-8")
    namespace = {"__name__": "trigger_script"}
    exec(compile(code, str(CODE_PATH), "exec"), namespace)
    check = namespace.get("check")
    if not callable(check):
        raise ValueError("脚本必须定义 check(ctx)")
    result = check(Ctx())
    if not isinstance(result, dict):
        raise TypeError("check(ctx) 必须返回 dict")
    sys.stdout.write(
        "@@RESULT@@" + json.dumps(result, ensure_ascii=False, default=str) + "\n"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stdout.write("@@ERROR@@" + traceback.format_exc()[-2000:] + "\n")
        sys.exit(1)
'''


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

def store_path(root: str | Path | None = None) -> Path:
    return outbox.proactive_dir(root) / "triggers.json"


def load_store(root: str | Path | None = None) -> dict:
    path = store_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("triggers"), list):
        data["triggers"] = []
    return data


def save_store(data: dict, root: str | Path | None = None) -> None:
    path = store_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    outbox.atomic_write_json(path, data)


def _now_iso(now: datetime | None = None) -> str:
    return outbox.to_iso(outbox.as_cst(now or outbox.now_cst()))


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def validate_script(code: str) -> tuple[bool, str]:
    """静态检查脚本。返回 (是否通过, 原因)。"""
    text = str(code or "")
    if not text.strip():
        return False, "脚本为空"
    if len(text) > MAX_CODE_CHARS:
        return False, f"脚本超过 {MAX_CODE_CHARS} 字符"
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return False, f"语法错误：{exc}"

    has_check = any(
        isinstance(node, ast.FunctionDef) and node.name == "check"
        for node in tree.body
    )
    if not has_check:
        return False, "必须定义顶层 check(ctx) 函数"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name.split(".")[0]
                if name not in ALLOWED_IMPORTS:
                    return False, f"不允许 import {name}"
        elif isinstance(node, ast.ImportFrom):
            name = (node.module or "").split(".")[0]
            if not name or name not in ALLOWED_IMPORTS:
                return False, f"不允许 from {node.module or '?'} import"
        elif isinstance(node, ast.Name):
            if node.id in DENY_NAMES:
                return False, f"不允许使用 {node.id}"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                return False, "不允许访问 dunder 属性"
            if node.attr in DENY_ATTRIBUTES:
                return False, f"不允许调用 .{node.attr}"
        elif isinstance(node, ast.Global | ast.Nonlocal):
            return False, "不允许 global/nonlocal"
    return True, ""


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def _python_exe() -> str | None:
    # 打包版 sys.executable 是后端 exe，不能拿来跑脚本；要求本机有 Python。
    if not getattr(sys, "frozen", False):
        return sys.executable
    for name in ("py", "python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    return None


def run_script(trigger: dict, root: str | Path | None = None,
               timeout: float | None = None) -> dict:
    """在受限子进程里执行一次脚本，返回 {ok, fire, value, error, ...}。"""
    code = str((trigger or {}).get("code") or "")
    ok, reason = validate_script(code)
    if not ok:
        return {"ok": False, "fire": False, "error": f"脚本校验失败：{reason}"}

    exe = _python_exe()
    if not exe:
        return {"ok": False, "fire": False,
                "error": "脚本触发器需要本机安装 Python（打包版暂不支持）"}

    vault = Path(root or VAULT_DIR).resolve()
    limit = max(1, min(int(timeout or DEFAULT_TIMEOUT_SECONDS), 120))

    try:
        with tempfile.TemporaryDirectory(prefix="cortexia_trigger_") as tmp:
            tmp_path = Path(tmp)
            code_path = tmp_path / "script.py"
            runner_path = tmp_path / "runner.py"
            code_path.write_text(code, encoding="utf-8")
            runner_path.write_text(RUNNER_SOURCE, encoding="utf-8")

            env = {k: os.environ.get(k, "") for k in
                   ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")}
            env.update({"PYTHONIOENCODING": "utf-8",
                        "PYTHONDONTWRITEBYTECODE": "1"})
            kwargs = {}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.run(
                [exe, "-I", str(runner_path), str(vault), str(code_path)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=limit, cwd=str(tmp_path), env=env,
                **kwargs,
            )
            stdout = (proc.stdout or "")[:MAX_OUTPUT_CHARS]
            stderr = (proc.stderr or "")[:MAX_OUTPUT_CHARS]
    except subprocess.TimeoutExpired:
        return {"ok": False, "fire": False, "error": f"脚本超时（>{limit}s）"}
    except Exception as exc:  # noqa: BLE001 - 执行失败不能拖垮守护进程
        return {"ok": False, "fire": False,
                "error": f"{type(exc).__name__}: {exc}"}

    lines = stdout.splitlines()
    result_line = next((l for l in reversed(lines) if l.startswith("@@RESULT@@")), None)
    if result_line is not None:
        payload = result_line[len("@@RESULT@@"):]
        # 脚本自己也可能 print，标记后的 JSON 在同一行；多行结果直接拼接
        marker = stdout.rfind("@@RESULT@@")
        if marker >= 0:
            payload = stdout[marker + len("@@RESULT@@"):].strip().splitlines()[0]
        try:
            result = json.loads(payload)
        except ValueError as exc:
            return {"ok": False, "fire": False, "error": f"结果不是 JSON：{exc}"}
        if not isinstance(result, dict):
            return {"ok": False, "fire": False, "error": "结果必须是 dict"}
        result["fire"] = bool(result.get("fire"))
        result["ok"] = True
        if stderr:
            result["stderr"] = stderr
        return result

    marker = stdout.rfind("@@ERROR@@")
    if marker >= 0:
        detail = stdout[marker + len("@@ERROR@@"):].strip()
    else:
        detail = stderr or "脚本没有返回结果"
    return {"ok": False, "fire": False, "error": detail[:MAX_OUTPUT_CHARS]}


# ---------------------------------------------------------------------------
# 增删查
# ---------------------------------------------------------------------------

def _new_id() -> str:
    return "trg_" + uuid.uuid4().hex[:10]


def add_trigger(name: str, code: str, message: str = "", *,
                fire_once: bool = True,
                interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
                cooldown_seconds: int = 0,
                status: str = "pending",
                root: str | Path | None = None) -> dict:
    ok, reason = validate_script(code)
    if not ok:
        raise ValueError(f"脚本校验失败：{reason}")
    trigger = {
        "id": _new_id(),
        "name": str(name or "").strip() or "未命名触发器",
        "code": str(code),
        "message": str(message or "").strip(),
        "status": status if status in ("pending", "active", "disabled", "done", "cancelled") else "pending",
        "fire_once": bool(fire_once),
        "interval_seconds": max(int(interval_seconds or DEFAULT_INTERVAL_SECONDS),
                                MIN_INTERVAL_SECONDS),
        "cooldown_seconds": max(int(cooldown_seconds or 0), 0),
        "created_at": _now_iso(),
        "approved_at": None,
        "last_checked_at": None,
        "last_fired_at": None,
        "last_result": None,
        "last_error": "",
        "consecutive_errors": 0,
    }
    store = load_store(root)
    store["triggers"].append(trigger)
    save_store(store, root)
    return trigger


def get_trigger(trigger_id: str, root: str | Path | None = None) -> dict | None:
    for trigger in load_store(root)["triggers"]:
        if trigger.get("id") == trigger_id:
            return trigger
    return None


def list_triggers(root: str | Path | None = None) -> list[dict]:
    return list(load_store(root)["triggers"])


def _set_status(trigger_id: str, status: str,
                root: str | Path | None = None) -> bool:
    store = load_store(root)
    for trigger in store["triggers"]:
        if trigger.get("id") != trigger_id:
            continue
        trigger["status"] = status
        if status == "active":
            trigger["approved_at"] = _now_iso()
        save_store(store, root)
        return True
    return False


def approve_trigger(trigger_id: str, root: str | Path | None = None) -> bool:
    return _set_status(trigger_id, "active", root=root)


def cancel_trigger(trigger_id: str, root: str | Path | None = None) -> bool:
    return _set_status(trigger_id, "cancelled", root=root)


# ---------------------------------------------------------------------------
# 渲染与调度
# ---------------------------------------------------------------------------

def render_message(trigger: dict, result: dict) -> str:
    template = str(trigger.get("message") or trigger.get("name") or "触发器命中")
    text = str(result.get("message") or template)
    for key in ("value", "detail"):
        value = result.get(key)
        if value is not None:
            text = text.replace("{" + key + "}", str(value))
    return text.strip()


def run(now: datetime | None = None, root: str | Path | None = None,
        cfg: dict | None = None, dry_run: bool = False) -> dict:
    """守护进程每轮调用：评估到期的 active 触发器。"""
    if dry_run:
        return {"skipped": "dry_run"}
    cfg = cfg if isinstance(cfg, dict) else outbox.load_config(root)
    tcfg = cfg.get("triggers") if isinstance(cfg.get("triggers"), dict) else {}
    if tcfg.get("enabled", True) is False:
        return {"enabled": False}

    now = outbox.as_cst(now or outbox.now_cst())
    store = load_store(root)
    stats = {"active": 0, "checked": 0, "fired": 0, "errors": 0, "skipped": 0}
    budget = max(1, int(tcfg.get("max_per_tick") or DEFAULT_MAX_PER_TICK))
    timeout = tcfg.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS
    budget_seconds = float(tcfg.get("budget_seconds") or DEFAULT_BUDGET_SECONDS)
    started = time.monotonic()
    changed = False

    for trigger in store["triggers"]:
        if trigger.get("status") != "active":
            stats["skipped"] += 1
            continue
        stats["active"] += 1
        interval = max(int(trigger.get("interval_seconds") or DEFAULT_INTERVAL_SECONDS),
                       MIN_INTERVAL_SECONDS)
        last_checked = outbox.parse_iso(trigger.get("last_checked_at"))
        if last_checked and (now - last_checked).total_seconds() < interval:
            stats["skipped"] += 1
            continue
        if trigger.get("fire_once", True) and trigger.get("last_fired_at"):
            trigger["status"] = "done"
            changed = True
            stats["skipped"] += 1
            continue
        if budget <= 0 or time.monotonic() - started >= budget_seconds:
            stats["skipped"] += 1
            continue
        budget -= 1

        result = run_script(trigger, root=root, timeout=timeout)
        trigger["last_checked_at"] = outbox.to_iso(now)
        changed = True
        stats["checked"] += 1

        if not result.get("ok"):
            trigger["consecutive_errors"] = int(trigger.get("consecutive_errors") or 0) + 1
            trigger["last_error"] = str(result.get("error") or "")[:500]
            stats["errors"] += 1
            if trigger["consecutive_errors"] >= MAX_CONSECUTIVE_ERRORS:
                trigger["status"] = "disabled"
                trigger["disabled_reason"] = "连续失败"
            continue

        trigger["consecutive_errors"] = 0
        trigger["last_error"] = ""
        trigger["last_result"] = {k: result.get(k) for k in
                                  ("fire", "value", "detail", "message")
                                  if k in result}
        if not result.get("fire"):
            continue

        cooldown = int(trigger.get("cooldown_seconds") or 0)
        last_fired = outbox.parse_iso(trigger.get("last_fired_at"))
        if last_fired and cooldown and (now - last_fired).total_seconds() < cooldown:
            stats["skipped"] += 1
            continue

        body = render_message(trigger, result)
        slot = now.strftime("%Y-%m-%d")
        item = outbox.enqueue(
            "trigger", f"trigger:{trigger.get('id')}:{slot}",
            trigger.get("name") or "触发器", body,
            priority="normal", root=root, cfg=cfg, now=now,
        )
        if item:
            stats["fired"] += 1
            trigger["last_fired_at"] = outbox.to_iso(now)
            if trigger.get("fire_once", True):
                trigger["status"] = "done"

    if changed:
        save_store(store, root)
    return stats


# ---------------------------------------------------------------------------
# 从聊天抽取条件触发器（后台，不阻塞回复）
# ---------------------------------------------------------------------------

EXTRACT_SYSTEM = """你是条件触发器解析器。判断用户这句话是不是在要求
"当某个条件成立时提醒我"。只处理条件型需求；具体日期/钟点的日程不属于你，
网站/话题订阅也不属于你。宁缺毋滥，拿不准就输出 null。

只输出 JSON：
{"trigger": {"name": "不超过20字", "message": "命中时说的话，可用 {value}",
 "code": "def check(ctx):\\n    ...", "fire_once": true, "interval_seconds": 300}}
没有就输出 {"trigger": null}

脚本契约：
- 必须定义 check(ctx)，返回 {"fire": bool, "value": ...}
- ctx 只读：chain_stats() 返回 heads_count/tails_count/edges_count；notes_count()；
  sessions_count()；file_exists(rel)；read_text(rel)；list_dir(rel)；today()；now()
- 只允许 import json/math/re/datetime/statistics/collections
- 禁止 os/sys/subprocess/open/eval 等
- 条件无法用这些探针表达时输出 null，不要编造

示例：用户"盯着链尾数量，到500提醒我采用embedding方案"
{"trigger":{"name":"链尾到500","message":"链尾已有 {value} 条，该评估 embedding 了",
"code":"def check(ctx):\\n    n = ctx.chain_stats()[\\"tails_count\\"]\\n    return {\\"fire\\": n >= 500, \\"value\\": n}",
"fire_once":true,"interval_seconds":300}}
"""


def should_extract(message: str) -> bool:
    text = (message or "").strip()
    if len(text) < 4:
        return False
    if text.startswith("/"):
        return False
    if "```" in text or text in ("你好", "在吗", "谢谢", "好的", "嗯", "哈哈", "晚安", "早"):
        return False
    return True


def _history_text(history: list[dict] | None, limit: int = 6) -> str:
    lines = []
    for item in (history or [])[-limit:]:
        role = "用户" if item.get("role") == "user" else "助手"
        text = str(item.get("content") or "").strip().replace("\n", " ")
        if text:
            lines.append(f"{role}：{text[:300]}")
    return "\n".join(lines) or "（无）"


def _parse_json_object(raw: str) -> dict | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def extract_and_create(message: str, history: list[dict] | None = None,
                       call_llm=None, root: str | Path | None = None) -> dict:
    """从一条用户消息里抽取条件触发器并落成 pending。

    call_llm(system, user) -> str。失败/无需创建时返回 {"created": None}。
    """
    if not should_extract(message):
        return {"created": None, "reason": "skipped"}
    user = (
        "最近对话：\n"
        f"{_history_text(history)}\n\n"
        f"用户这句话：{message}\n\n"
        "只输出 JSON。"
    )
    raw = ""
    try:
        raw = call_llm(EXTRACT_SYSTEM, user) if call_llm else ""
    except Exception:  # noqa: BLE001 - 抽取失败不能影响对话
        raw = ""
    data = _parse_json_object(raw)
    if not data or not isinstance(data.get("trigger"), dict):
        return {"created": None, "reason": "no_trigger"}

    spec = data["trigger"]
    code = str(spec.get("code") or "")
    ok, reason = validate_script(code)
    if not ok:
        return {"created": None, "reason": f"invalid_code: {reason}"}

    try:
        trigger = add_trigger(
            str(spec.get("name") or "条件提醒"), code,
            str(spec.get("message") or ""),
            fire_once=bool(spec.get("fire_once", True)),
            interval_seconds=int(spec.get("interval_seconds") or DEFAULT_INTERVAL_SECONDS),
            status="pending",
            root=root,
        )
    except Exception as exc:  # noqa: BLE001
        return {"created": None, "reason": f"add_failed: {exc}"}

    # 触发器要用户批准才启用，静默创建会让人莫名其妙；推一条待批准通知。
    try:
        outbox.enqueue(
            "trigger_pending", f"trigger_pending:{trigger['id']}",
            "条件触发器待批准",
            f"{trigger['name']}\n回复「批准触发器 {trigger['id']}」启用，"
            f"或运行 python cortexia_triggers.py approve {trigger['id']}。",
            priority="normal", root=root,
        )
    except Exception:  # noqa: BLE001
        pass
    return {"created": trigger}


# ---------------------------------------------------------------------------
# CLI（管理/调试）
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="条件触发器")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("list", help="列出所有触发器")
    p_approve = sub.add_parser("approve", help="批准并启用")
    p_approve.add_argument("id")
    p_cancel = sub.add_parser("cancel", help="取消")
    p_cancel.add_argument("id")
    p_run = sub.add_parser("run", help="立即执行一次（不推送）")
    p_run.add_argument("id")
    sub.add_parser("due", help="评估所有到期触发器")

    args = parser.parse_args(argv)
    if args.cmd == "list":
        for trigger in list_triggers():
            print(f"{trigger.get('id')}  [{trigger.get('status')}]  "
                  f"{trigger.get('name')}  interval={trigger.get('interval_seconds')}s")
        return 0
    if args.cmd == "approve":
        print("已启用" if approve_trigger(args.id) else "未找到")
        return 0 if get_trigger(args.id) else 1
    if args.cmd == "cancel":
        print("已取消" if cancel_trigger(args.id) else "未找到")
        return 0
    if args.cmd == "run":
        trigger = get_trigger(args.id)
        if not trigger:
            print("未找到")
            return 1
        print(json.dumps(run_script(trigger), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "due":
        print(json.dumps(run(), ensure_ascii=False, indent=2))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
