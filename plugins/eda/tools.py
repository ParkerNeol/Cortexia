"""eda 插件入口：把嘉立创EDA专业版（lceda-pro）的命令行封装成对话工具。

权限由框架层按 plugin.json 的 risk 统一执行，这里不调 permission.check。
可执行文件路径读 `.cortexia/eda.json` 的 `exe`，默认 `D:/software/嘉立创EDA/lceda-pro/lceda-pro.exe`。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

DEFAULT_EXE = r"D:\software\嘉立创EDA\lceda-pro\lceda-pro.exe"
DEFAULT_TIMEOUT_MS = 60000
MAX_TIMEOUT_MS = 600000

# 当前工具调用所属任务（question_id）：EDA CLI 子进程等待期间靠它轮询中止
_TASK_ID: contextvars.ContextVar[str] = contextvars.ContextVar("eda_tools_task_id", default="")


@contextlib.contextmanager
def _task_scope(task_id: str):
    token = _TASK_ID.set(str(task_id or ""))
    try:
        yield
    finally:
        _TASK_ID.reset(token)


def _abort_check() -> None:
    """当前任务被取消时抛 cortexia_abort.Aborted（主线程/无任务时为 no-op）。"""
    import cortexia_abort
    cortexia_abort.check(_TASK_ID.get() or None)


def _root(ctx) -> Path:
    return Path(getattr(ctx, "vault_dir", None) or ".")


def _exe(root: Path) -> str:
    path = root / ".cortexia" / "eda.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            exe = str(data.get("exe") or "").strip()
            if exe and Path(exe).is_file():
                return exe
    except (OSError, ValueError):
        pass
    return DEFAULT_EXE


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str, **extra) -> dict:
    return {"ok": False, "error": message, **extra}


def _run(root: Path, args: list[str], timeout_ms: int = DEFAULT_TIMEOUT_MS,
         stdin_text: str | None = None) -> dict:
    exe = _exe(root)
    if not Path(exe).is_file():
        return _fail(f"找不到 lceda-pro: {exe}。请在 .cortexia/eda.json 里配置 exe 路径")
    _abort_check()
    timeout_s = max(1.0, min(timeout_ms / 1000.0, MAX_TIMEOUT_MS / 1000.0) + 15.0)
    run_args = [exe, *args]
    tmp_path = None
    stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    # --code-file - 走临时文件：既避开 Windows 32KB 命令行限制，也方便轮询超时/中止时杀进程
    if stdin_text is not None and "--code-file" in run_args:
        idx = run_args.index("--code-file")
        if idx + 1 < len(run_args) and run_args[idx + 1] == "-":
            fd, tmp_path = tempfile.mkstemp(suffix=".js", prefix="cortexia_eda_tool_")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(stdin_text)
            run_args[idx + 1] = tmp_path
            stdin_bytes = None
    try:
        try:
            proc = subprocess.Popen(
                run_args,
                stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            return _fail(f"无法启动 lceda-pro: {exc}")
        deadline = time.time() + timeout_s
        first = True
        try:
            while True:
                try:
                    if first and stdin_bytes is not None:
                        out, err = proc.communicate(input=stdin_bytes, timeout=0.2)
                    else:
                        first = False
                        out, err = proc.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    first = False
                    _abort_check()
                    if time.time() > deadline:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        try:
                            proc.communicate(timeout=5)
                        except Exception:
                            pass
                        return _fail(f"lceda-pro 命令超时（{timeout_ms} ms）")
        except BaseException:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            raise
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    raw = out.decode("utf-8", "replace").strip()
    envelope = None
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                envelope = json.loads(line)
                break
            except ValueError:
                continue
    if envelope is None:
        err = err.decode("utf-8", "replace").strip()
        return _fail(f"lceda-pro 返回非 JSON（exit {proc.returncode}）: {(raw or err)[:500]}")

    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        return _fail(
            str(error.get("message") or "lceda-pro 返回失败"),
            code=error.get("code"),
            cause=error.get("cause"),
        )
    result = _ok(value=envelope.get("value"))
    if envelope.get("logs"):
        result["logs"] = envelope["logs"]
    if envelope.get("durationMs") is not None:
        result["duration_ms"] = envelope["durationMs"]
    return result


def _sessions(root: Path) -> list[dict]:
    res = _run(root, ["session", "list"])
    if not res.get("ok"):
        return []
    value = res.get("value")
    return value if isinstance(value, list) else []


def _prefer_visible(root: Path, args: dict) -> tuple[str, str | None]:
    """文档层（画布读/排版/DRC）需要可见窗口：headless 会话 openDocument 后
    ready 永远是 false。优先返回可见会话；显式指到 headless 时，若有标题相同的
    可见会话就自动改用它。"""
    sid = str(args.get("session_id") or "").strip()
    alive = [s for s in _sessions(root) if s.get("status") == "alive"]
    visible = [s for s in alive if not s.get("headless")]
    if sid:
        info = next((s for s in alive if s.get("sessionId") == sid), None)
        if info and not info.get("headless"):
            return sid, None
        if info:
            same = [s for s in visible if s.get("title") == info.get("title")]
            if len(same) == 1:
                return str(same[0]["sessionId"]), None
        if len(visible) == 1:
            return str(visible[0]["sessionId"]), None
    pool = visible or alive
    if not pool:
        return "", "没有打开的编辑器会话，先调 eda_open 打开一个（文档层操作要用非 headless 会话）"
    if len(pool) > 1:
        names = ", ".join(
            f"{s.get('sessionId')}({'visible' if not s.get('headless') else 'headless'})"
            for s in pool)
        return "", f"有多个可见会话，请显式传 session_id：{names}"
    return str(pool[0].get("sessionId")), None


def _any_session(root: Path, args: dict) -> tuple[str, str | None]:
    """库检索/路径这类不依赖工程的操作用：优先有工程路径的活着会话。"""
    sid = str(args.get("session_id") or "").strip()
    if sid:
        return sid, None
    alive = [s for s in _sessions(root) if s.get("status") == "alive"]
    if not alive:
        return "", "没有打开的编辑器会话，先调 eda_open 打开一个（headless 即可）"
    with_path = [s for s in alive if s.get("path")]
    return str((with_path or alive)[0].get("sessionId")), None


def _invoke_code(root: Path, sid: str, code: str, invoke_args: dict | None = None,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS) -> dict:
    """在会话里跑一段异步函数体源码（走 stdin，绕开 Windows 32KB 命令行限制）。"""
    timeout_ms = max(1000, min(int(timeout_ms), MAX_TIMEOUT_MS))
    cmd = ["invoke", "--session", sid, "--timeout", str(timeout_ms), "--code-file", "-"]
    if invoke_args is not None:
        cmd += ["--args", json.dumps(invoke_args, ensure_ascii=False)]
    return _run(root, cmd, timeout_ms=timeout_ms, stdin_text=code)


_PCB_ACTIVATE_JS = r"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const b = (info.data || []).find(x => x.pcb);
if (!b || !b.pcb) throw new Error('工程里没有 PCB');
const tab = await eda.dmt_EditorControl.openDocument(b.pcb.uuid);
await eda.dmt_EditorControl.waitForDocumentReady(tab, 30000);
try { await eda.dmt_EditorControl.activateDocument(tab); } catch (e) {}
return { pcb: b.pcb.name, uuid: b.pcb.uuid };
"""


def _ensure_pcb_active(root: Path, sid: str) -> dict:
    """PCB 画布类接口只作用在激活文档上；不先激活会返回内部 null 错误。"""
    return _invoke_code(root, sid, _PCB_ACTIVATE_JS, {}, 60000)


_SCH_ACTIVATE_JS = r"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const board = (info.data || []).find(x => x.schematic && x.schematic.page && x.schematic.page.length);
if (!board) throw new Error('工程里没有原理图');
const page = board.schematic.page[0];
const tab = await eda.dmt_EditorControl.openDocument(page.uuid);
await eda.dmt_EditorControl.waitForDocumentReady(tab, 30000);
try { await eda.dmt_EditorControl.activateDocument(tab); } catch (e) {}
return { schematic: board.schematic.name, page: page.name, uuid: page.uuid, tabId: tab };
"""


def _ensure_sch_active(root: Path, sid: str) -> dict:
    """扩展原理图工具需要激活画布；可见会话里先把首张图页打开。"""
    return _invoke_code(root, sid, _SCH_ACTIVATE_JS, {}, 60000)


# 在已有 Board 下重建/新建 PCB（v4.1.128 实测）：
# EDA 公开 API 没有「给已有 Board 直接挂新 PCB」的路径——createPcb({boardName}) 无效，
# 而 createBoard(原理图实体 UUID, PCB UUID) 会新建一块板并吃掉原原理图。所以固定流程是：
# 删旧 PCB → createPcb() 建游离 PCB → createBoard(schUuid, pcbUuid) → modifyBoardName 改回原板名，
# 每步后 waitForReady() 并回读 parentBoardName 校验。
_PCB_RECREATE_JS = r"""
const a = __CLI__.args || {};
const waitReady = async () => {
  try { return await eda.dmt_Project.waitForReady(); } catch (e) { return false; }
};
const snapshot = async () => ({
  boards: ((await eda.dmt_Board.getAllBoardsInfo()) || []).map(b => ({
    name: b.name,
    schematic: b.schematic && b.schematic.uuid
      ? { name: b.schematic.name, uuid: b.schematic.uuid,
          pages: (b.schematic.page || []).map(p => ({ name: p.name, uuid: p.uuid })) }
      : null,
    pcb: b.pcb && b.pcb.uuid ? { name: b.pcb.name, uuid: b.pcb.uuid } : null,
  })),
  pcbs: ((await eda.dmt_Pcb.getAllPcbsInfo()) || []).map(p => ({
    uuid: p.uuid, name: p.name, parentBoardName: p.parentBoardName || null,
  })),
});
const before = await snapshot();
const wanted = String(a.board || '').trim();
let board = null;
if (wanted) {
  board = before.boards.find(b => b.name === wanted) || null;
} else {
  const candidates = before.boards.filter(b => b.schematic && b.schematic.uuid);
  if (candidates.length === 1) board = candidates[0];
  else if (candidates.length === 0) throw new Error('工程里没有带原理图的板子，先建板子和原理图');
  else throw new Error('工程里有多块板子，请传 board 指定板子名：' + candidates.map(b => b.name).join(', '));
}
if (!board) throw new Error('找不到板子: ' + wanted);
if (!board.schematic || !board.schematic.uuid) {
  throw new Error('板子 ' + board.name + ' 没有关联原理图，无法重建 PCB（EDA 只能通过 原理图+PCB 建板）');
}
const originalBoard = board.name;
const schUuid = board.schematic.uuid;
const deleteExisting = a.delete_existing !== false;
let deleted = null;
if (board.pcb && board.pcb.uuid) {
  if (!deleteExisting) {
    throw new Error('板子 ' + originalBoard + ' 下已有 PCB ' + board.pcb.name +
      '；EDA 不支持一块板挂两块 PCB，重建请设 delete_existing=true（默认）');
  }
  await eda.dmt_Pcb.deletePcb(board.pcb.uuid);
  await waitReady();
  const checked = await snapshot();
  if (checked.pcbs.some(p => p.uuid === board.pcb.uuid)) {
    throw new Error('删除旧 PCB 失败: ' + board.pcb.name);
  }
  deleted = { uuid: board.pcb.uuid, name: board.pcb.name };
}
const pcbUuid = await eda.dmt_Pcb.createPcb();
await waitReady();
if (!pcbUuid) throw new Error('createPcb 返回空，新 PCB 未创建');
let newBoard = null;
try { newBoard = await eda.dmt_Board.createBoard(schUuid, pcbUuid); } catch (e) { newBoard = null; }
await waitReady();
if (!newBoard) {
  try { await eda.dmt_Pcb.deletePcb(pcbUuid); await waitReady(); } catch (e) {}
  throw new Error('createBoard(schematicUuid, pcbUuid) 返回空，已清理新建的游离 PCB');
}
let renamed = false;
if (newBoard !== originalBoard) {
  try { renamed = await eda.dmt_Board.modifyBoardName(newBoard, originalBoard); } catch (e) { renamed = false; }
  await waitReady();
}
const after = await snapshot();
const finalBoard = after.boards.find(b => b.name === originalBoard)
  || after.boards.find(b => b.name === newBoard) || null;
const finalPcb = after.pcbs.find(p => p.uuid === pcbUuid) || null;
const ok = !!(finalBoard && finalBoard.schematic && finalBoard.schematic.uuid === schUuid &&
              finalBoard.pcb && finalBoard.pcb.uuid === pcbUuid &&
              finalPcb && finalPcb.parentBoardName === finalBoard.name);
if (!ok) {
  throw new Error('重建后回读校验失败: board=' + JSON.stringify(finalBoard) + ' pcb=' + JSON.stringify(finalPcb));
}
return {
  board: finalBoard.name,
  schematic: finalBoard.schematic,
  deleted_pcb: deleted,
  pcb: finalPcb,
  created_board: newBoard,
  renamed: renamed,
  boards: after.boards,
  pcbs: after.pcbs,
};
"""


# 路由/渲染模块热重载：后端进程首次 import 后会一直用 sys.modules 里的旧模块，
# 改了 cortexia_pcb_router.py / cortexia_pcb_render.py 要重启后端才生效。
# 模块自己在 import 时记下 `_LOADED_MTIME`，这里每次比对文件 mtime，变了就
# importlib.reload（实测 ~6ms），没变直接复用，不用重启后端。
_MODULE_STATE: dict[str, tuple[float, object]] = {}
_MODULE_LOCK = __import__("threading").RLock()


def _fresh_module(name: str, root: Path):
    import importlib
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        mtime = (Path(root) / f"{name}.py").stat().st_mtime
    except OSError:
        mtime = None
    mod = sys.modules.get(name)
    if mod is None:
        mod = importlib.import_module(name)
        _MODULE_STATE[name] = (mtime, mod)
        return mod
    loaded = getattr(mod, "_LOADED_MTIME", None)
    with _MODULE_LOCK:
        # loaded is None：进程里缓存的是加 _LOADED_MTIME 之前的旧版本，重载一次换新
        if mtime is not None and (loaded is None or loaded != mtime):
            try:
                mod = importlib.reload(mod)
            except Exception:
                pass
            _MODULE_STATE[name] = (mtime, mod)
    return mod


def _pcb_router(root: Path):
    return _fresh_module("cortexia_pcb_router", root)


def _pcb_render(root: Path):
    mod = _fresh_module("cortexia_pcb_render", root)
    # 渲染模块持有一份 router 引用，router 重载后要让它也指向新模块
    router = sys.modules.get("cortexia_pcb_router")
    if router is not None and getattr(mod, "pcb", None) is not router:
        try:
            mod.pcb = router
        except Exception:
            pass
    return mod


def _pcb_incremental(root: Path):
    return _fresh_module("cortexia_pcb_incremental", root)


def _pcb_key(act, sid: str) -> str:
    """快照归属键：优先用 PCB uuid（跨会话/重启仍能对上同一块板）。"""
    val = act.get("value") if isinstance(act, dict) else None
    if isinstance(val, dict):
        key = str(val.get("uuid") or val.get("pcb") or "").strip()
        if key:
            return "pcb:" + key
    return "sid:" + str(sid or "").strip()


def _pcb_autobackup(root: Path, pcb, act, sid: str, reason: str):
    """PCB 写操作前自动留底（首次为基线，之后进历史）；失败不阻断操作。

    测试/未激活 PCB 场景下 act 没有 pcb/uuid 信息，直接跳过。
    """
    val = act.get("value") if isinstance(act, dict) else None
    if not isinstance(val, dict) or not (val.get("uuid") or val.get("pcb")):
        return None
    try:
        inc = _pcb_incremental(root)
        snap = inc.auto_snapshot(root, _pcb_key(act, sid), pcb, sid, reason=reason)
        return {k: snap.get(k) for k in ("id", "role", "skipped", "baseline_id")}
    except Exception as exc:  # noqa: BLE001 - 留底失败不影响正式修改
        return {"error": str(exc)}


def _attach_backup(result: dict, backup):
    if backup and isinstance(result, dict) and result.get("ok") is not False:
        result["backup"] = backup
    return result


def execute(tool_name: str, args: dict, ctx) -> dict:
    root = _root(ctx)
    tid = str(getattr(ctx, "task_id", "") or "")
    import cortexia_abort
    cortexia_abort.check(tid or None)
    token = _TASK_ID.set(tid)
    try:
        extra = _fresh_module("cortexia_eda_extra", root)
        bridge = SimpleNamespace(
            ok=_ok,
            fail=_fail,
            prefer_visible=lambda a: _prefer_visible(root, a),
            any_session=lambda a: _any_session(root, a),
            ensure_pcb_active=lambda sid: _ensure_pcb_active(root, sid),
            ensure_sch_active=lambda sid: _ensure_sch_active(root, sid),
            invoke=lambda sid, code, payload, timeout_ms: _invoke_code(root, sid, code, payload, timeout_ms),
        )
        extra_result = extra.execute(tool_name, args, root, bridge)
        if extra_result is not None:
            return extra_result

        if tool_name == "eda_status":
            doctor = _run(root, ["doctor"])
            mode = _run(root, ["mode", "query"])
            sessions = _sessions(root)
            alive = [s for s in sessions if s.get("status") == "alive"]
            return _ok(
                connected=bool(doctor.get("ok") and (doctor.get("value") or {}).get("connected")),
                doctor=doctor.get("value") if doctor.get("ok") else doctor.get("error"),
                mode=(mode.get("value") or {}).get("mode") if mode.get("ok") else None,
                sessions=alive,
                alive_count=len(alive),
            )

        if tool_name == "eda_sessions":
            sessions = _sessions(root)
            alive = [s for s in sessions if s.get("status") == "alive"]
            return _ok(sessions=alive, total=len(sessions))

        if tool_name == "eda_open":
            path = str(args.get("path") or "").strip()
            headless = args.get("headless", True)
            cmd = ["open"]
            if path:
                p = Path(path)
                # 允许直接给工程目录：自动找目录下的 .eprj3 / .eprj2 / .eprj
                if p.is_dir():
                    for suffix in (".eprj3", ".eprj2", ".eprj"):
                        hits = sorted(p.glob(f"*{suffix}"))
                        if hits:
                            p = hits[0]
                            break
                if not p.is_file():
                    return _fail(f"项目文件不存在: {path}（可给 .eprj3 文件或工程目录）")
                cmd += ["--path", str(p)]
            cmd += ["--headless", "true" if headless else "false"]
            return _run(root, cmd)

        if tool_name == "eda_close":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            for s in _sessions(root):
                if s.get("sessionId") == sid and s.get("origin") == "user":
                    return _fail("拒绝关闭用户手动打开的会话（origin=user），请让用户自己关闭")
            return _run(root, ["session", "close", "--session", sid, "--destroy"])

        if tool_name == "eda_invoke":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            code = args.get("code")
            code_file = args.get("code_file")
            if not code and not code_file:
                return _fail("code 和 code_file 至少给一个")
            timeout_ms = int(args.get("timeout_ms") or DEFAULT_TIMEOUT_MS)
            timeout_ms = max(1000, min(timeout_ms, MAX_TIMEOUT_MS))
            cmd = ["invoke", "--session", sid, "--timeout", str(timeout_ms)]
            ext_uuid = str(args.get("ext_uuid") or "").strip()
            if ext_uuid:
                cmd += ["--ext-uuid", ext_uuid]
            fn_name = str(args.get("fn") or "").strip()
            if fn_name:
                cmd += ["--fn", fn_name]
            stdin_text = None
            if code_file:
                path = Path(str(code_file))
                if not path.is_file():
                    return _fail(f"code_file 不存在: {code_file}")
                cmd += ["--code-file", str(path)]
            else:
                # 走 stdin 绕开 Windows 32KB 命令行长度限制
                cmd += ["--code-file", "-"]
                stdin_text = str(code)
            if args.get("args") is not None:
                cmd += ["--args", json.dumps(args["args"], ensure_ascii=False)]
            return _run(root, cmd, timeout_ms=timeout_ms, stdin_text=stdin_text)

        if tool_name == "eda_doc_api":
            cmd = ["doc", "api"]
            if args.get("search"):
                cmd += ["--search", str(args["search"])]
            else:
                if args.get("class_name"):
                    cmd += ["--class-name", str(args["class_name"])]
                if args.get("method_name"):
                    cmd += ["--method-name", str(args["method_name"])]
            return _run(root, cmd)

        if tool_name == "eda_doc_format":
            cmd = ["doc", "format"]
            if args.get("search"):
                cmd += ["--search", str(args["search"])]
            elif args.get("class_name"):
                cmd += ["--class-name", str(args["class_name"])]
            return _run(root, cmd)

        if tool_name == "eda_validate":
            file = str(args.get("file") or "").strip()
            if not file:
                return _fail("缺少 file")
            if not Path(file).is_file():
                return _fail(f"文件不存在: {file}")
            cmd = ["format", "validate", "--file", file]
            if args.get("lenient"):
                cmd += ["--lenient", "true"]
            if args.get("no_schema"):
                cmd += ["--no-schema", "true"]
            if args.get("max_problems"):
                cmd += ["--max-problems", str(int(args["max_problems"]))]
            if args.get("fail_on_problem"):
                cmd += ["--fail-on-problem"]
            return _run(root, cmd)

        if tool_name == "eda_functions":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            return _run(root, ["functions", "--session", sid])

        if tool_name == "eda_mode":
            target = str(args.get("target") or "").strip()
            if not target:
                return _run(root, ["mode", "query"])
            if target not in ("offline", "half_offline"):
                return _fail("target 只支持 offline / half_offline")
            return _run(root, ["mode", "switch", "--target", target])

        if tool_name == "sch_read":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            data = sch_layout.read_schematic(sid, args.get("schematic"), args.get("page"))
            comps = data.get("components") or []
            labels = data.get("labels") or []
            wires = data.get("wires") or []
            flags = data.get("flags") or []
            return _ok(
                session=sid,
                target=data.get("target"),
                components=[
                    {"designator": c.get("designator"), "name": c.get("name"),
                     "x": c.get("x"), "y": c.get("y"), "bbox": c.get("bbox"),
                     "pins": [{"number": p.get("number"), "name": p.get("name"),
                               "x": p.get("x"), "y": p.get("y"),
                               "id": p.get("id"), "noConnected": bool(p.get("noConnected"))}
                              for p in (c.get("pins") or [])]}
                    for c in comps
                ],
                labels=[{"id": l.get("id"), "net": l.get("net"), "x": l.get("x"), "y": l.get("y")}
                        for l in labels],
                net_flags=[{"id": f.get("id"), "net": f.get("net"), "x": f.get("x"),
                            "y": f.get("y"), "rotation": f.get("rotation")}
                           for f in flags],
                texts=[{"id": t.get("id"), "text": t.get("text"), "x": t.get("x"), "y": t.get("y")}
                       for t in (data.get("texts") or [])],
                wires=[{"id": w.get("id"), "net": w.get("net"), "line": w.get("line")} for w in wires],
                wires_count=len(wires),
            )

        if tool_name == "sch_layout":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            groups = args.get("groups") or None
            result = sch_layout.layout_schematic(
                sid, groups=groups,
                schematic=args.get("schematic"), page=args.get("page"),
                apply=bool(args.get("apply", True)),
                draw_frames=bool(args.get("draw_frames", True)),
                sheet_width=args.get("sheet_width"), zone_width=args.get("zone_width"),
                page_size=args.get("page_size"),
                clean_orphans=bool(args.get("clean_orphans", True)),
                verify=bool(args.get("verify", True)),
                wire_first=bool(args.get("wire_first", True)),
                auto_nc=bool(args.get("auto_nc", True)),
            )
            return result if isinstance(result, dict) else _fail("布局返回格式异常")

        if tool_name == "sch_audit":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            return _ok(**sch_layout.audit_schematic(
                sid, schematic=args.get("schematic"), page=args.get("page")))

        if tool_name == "sch_no_connect":
            items = args.get("items") or args.get("pins")
            if not isinstance(items, list) or not items:
                return _fail("缺少非空的 items（每项: {designator, pin, noConnect?}）")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            result = sch_layout.set_no_connect(
                sid, items, schematic=args.get("schematic"), page=args.get("page"),
                timeout_ms=timeout_ms)
            return result if isinstance(result, dict) else _fail("设置非连接返回格式异常")

        if tool_name == "sch_add_net_flags":
            flags = args.get("flags")
            if not isinstance(flags, list) or not flags:
                return _fail("缺少非空的 flags（每项: {type, net, x, y}）")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            result = sch_layout.add_net_flags(
                sid, flags, schematic=args.get("schematic"), page=args.get("page"),
                timeout_ms=timeout_ms)
            return result if isinstance(result, dict) else _fail("放置网络符号返回格式异常")

        if tool_name == "sch_route_nets":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 300000), MAX_TIMEOUT_MS))
            result = sch_layout.route_nets(
                sid, schematic=args.get("schematic"), page=args.get("page"),
                apply=bool(args.get("apply", True)),
                wire_first=bool(args.get("wire_first", True)),
                auto_nc=bool(args.get("auto_nc", True)),
                verify=bool(args.get("verify", True)),
                timeout_ms=timeout_ms)
            return result if isinstance(result, dict) else _fail("重布线返回格式异常")

        if tool_name == "sch_rect_list":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            res = sch_layout.list_rectangles(
                sid, schematic=args.get("schematic"), page=args.get("page"),
                layout_frames_only=bool(args.get("layout_frames_only", False)))
            return res if isinstance(res, dict) else _fail("读取矩形返回格式异常")

        if tool_name == "sch_rect_remove":
            ids = args.get("ids")
            if ids is not None and (not isinstance(ids, list) or not ids):
                return _fail("ids 必须是非空列表，或改用 layout_frames_only=true")
            if not ids and not bool(args.get("layout_frames_only", False)):
                return _fail("缺少 ids 或 layout_frames_only=true")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            sys.path.insert(0, str(root))
            import cortexia_sch_layout as sch_layout
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            res = sch_layout.remove_rectangles(
                sid, ids=ids,
                layout_frames_only=bool(args.get("layout_frames_only", False)),
                remove_titles=bool(args.get("remove_titles", True)),
                schematic=args.get("schematic"), page=args.get("page"),
                timeout_ms=timeout_ms)
            return res if isinstance(res, dict) else _fail("删除矩形返回格式异常")

        if tool_name == "pcb_review":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            return _ok(**pcb.review_board(
                sid, stage=str(args.get("stage") or "during")))

        if tool_name == "pcb_audit":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            return _ok(**pcb.audit_board(sid))

        if tool_name == "pcb_place":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_place") if args.get("apply") is not False else None
            opts = {k: args[k] for k in ("margin", "max_radius", "apply", "fixed") if args.get(k) is not None}
            return _attach_backup(_ok(**pcb.resolve_overlaps(sid, **opts)), backup)

        if tool_name == "pcb_ca_place":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_ca_place") if args.get("apply") is not False else None
            opts = {k: args[k] for k in ("grid_step", "iterations", "stride", "apply", "groups", "relations", "fixed") if args.get(k) is not None}
            if tid:
                opts["task_id"] = tid
            return _attach_backup(_ok(**pcb.ca_place(sid, **opts)), backup)

        if tool_name == "pcb_layout":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            return _ok(**pcb.layout_map(sid))

        if tool_name == "pcb_move":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_move")
            opts = {}
            if args.get("post_text") is not None:
                opts["post_text"] = bool(args["post_text"])
            if tid:
                opts["task_id"] = tid
            return _attach_backup(_ok(**pcb.move_components(sid, args.get("moves") or [], **opts)), backup)

        if tool_name == "pcb_move_text":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            items = args.get("items")
            if not isinstance(items, list) or not items:
                return _fail("缺少非空的 items（每项给 designator / id / text 之一，以及 x/y 或 cx/cy）")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_move_text")
            return _attach_backup(_ok(**pcb.move_text(sid, items)), backup)

        if tool_name == "pcb_normalize_text":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_normalize_text")
            return _attach_backup(_ok(**pcb.normalize_text(sid)), backup)

        if tool_name in ("pcb_add_texts", "pcb_label_pins", "pcb_place_designators",
                         "pcb_add_cutout", "pcb_add_holes"):
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            if tool_name == "pcb_add_texts":
                texts = args.get("texts")
                if not isinstance(texts, list) or not texts:
                    return _fail("缺少非空的 texts")
            if tool_name == "pcb_add_holes":
                holes = args.get("holes")
                if not isinstance(holes, list) or not holes:
                    return _fail("缺少非空的 holes")
            if tool_name == "pcb_add_cutout" and not args.get("rect") and not args.get("outline"):
                return _fail("缺少 rect 或 outline")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            if tool_name in ("pcb_label_pins", "pcb_place_designators"):
                apply = args.get("apply")
                do_backup = True if apply is None else bool(apply)
            else:
                do_backup = True
            backup = _pcb_autobackup(root, pcb, act, sid, tool_name) if do_backup else None
            if tool_name == "pcb_add_texts":
                return _attach_backup(_ok(**pcb.add_texts(sid, args.get("texts") or [])), backup)
            if tool_name == "pcb_label_pins":
                apply = args.get("apply")
                return _attach_backup(_ok(**pcb.label_connector_pins(
                    sid, apply=True if apply is None else bool(apply))), backup)
            if tool_name == "pcb_place_designators":
                apply = args.get("apply")
                opts = {"apply": True if apply is None else bool(apply)}
                if tid:
                    opts["task_id"] = tid
                return _attach_backup(_ok(**pcb.place_designators(sid, **opts)), backup)
            if tool_name == "pcb_add_cutout":
                opts = {}
                if args.get("width") is not None:
                    opts["width"] = float(args["width"])
                return _attach_backup(_ok(**pcb.add_cutout(
                    sid, rect=args.get("rect"), outline=args.get("outline"), **opts)), backup)
            return _attach_backup(_ok(**pcb.add_holes(sid, args.get("holes") or [])), backup)

        if tool_name == "pcb_resize_pads":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            items = args.get("items")
            if items is not None:
                if not isinstance(items, list):
                    return _fail("items 必须是列表")
                if not items:
                    return _fail("缺少非空的 items，或改用 designator")
            if items is None and not args.get("designator"):
                return _fail("缺少 items 或 designator")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            keys = ("items", "designator", "numbers", "width", "height", "scale",
                    "delta_width", "delta_height", "apply", "min_ring", "min_size")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            try:
                return _ok(**pcb.resize_pads(sid, **opts))
            except ValueError as exc:
                return _fail(str(exc))

        if tool_name == "pcb_remove_texts":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            ids = args.get("ids")
            texts = args.get("texts")
            if ids is not None and (not isinstance(ids, list) or not ids):
                return _fail("ids 必须是非空列表（缺少要删除的文字 id）")
            if texts is not None and (not isinstance(texts, list) or not texts):
                return _fail("texts 必须是非空列表（缺少要匹配的文字内容）")
            if not ids and not texts and not bool(args.get("connector_power_labels", False)):
                return _fail("缺少 ids / texts / connector_power_labels=true 之一")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            keys = ("ids", "texts", "layer", "connector_power_labels", "apply")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            try:
                return _ok(**pcb.remove_texts(sid, **opts))
            except ValueError as exc:
                return _fail(str(exc))

        if tool_name == "pcb_remove_vias":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            ids = args.get("ids")
            if ids is not None and (not isinstance(ids, list) or not ids):
                return _fail("ids 必须是非空列表（缺少要删除的过孔 id）")
            if not ids and not bool(args.get("on_pad", False)):
                return _fail("缺少 ids 或 on_pad=true")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            keys = ("ids", "on_pad", "apply")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            try:
                return _ok(**pcb.remove_vias(sid, **opts))
            except ValueError as exc:
                return _fail(str(exc))

        if tool_name == "pcb_visualize":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb_render = _pcb_render(_root(ctx))
            return _ok(**pcb_render.render_board(
                sid, out_path=args.get("out_path"), scale=args.get("scale")))

        if tool_name == "pcb_check_drc":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            limit = int(args.get("limit") or 30)
            res = pcb._drc_summary(sid, limit=max(1, min(limit, 200)))
            if res.get("passed") is None and res.get("error"):
                return _fail(str(res["error"]))
            return _ok(**res)

        if tool_name == "pcb_clear_routing":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_clear_routing")
            opts = {"nets": args["nets"]} if args.get("nets") else {}
            if tid:
                opts["task_id"] = tid
            return _attach_backup(_ok(**pcb.clear_routing(sid, **opts)), backup)

        if tool_name == "pcb_recreate":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            payload = {
                "board": str(args.get("board") or "").strip(),
                "delete_existing": args.get("delete_existing", True) is not False,
            }
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            res = _invoke_code(root, sid, _PCB_RECREATE_JS, payload, timeout_ms)
            if not res.get("ok"):
                return res
            value = res.get("value")
            if isinstance(value, dict):
                return _ok(session=sid, **value)
            return res

        if tool_name == "pcb_route":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(_root(ctx), sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            pcb = _pcb_router(_root(ctx))
            backup = _pcb_autobackup(root, pcb, act, sid, "pcb_route")
            keys = ("grid", "clearance", "track", "sensitive_clearance", "stub_distance",
                    "clear_existing", "chunk", "layers", "nets", "ripup_nets",
                    "keep_existing", "finish", "auto_adjust_layout",
                    "layout_rounds", "layout_step", "layout_fixed",
                    "net_widths", "net_order", "allow_vias", "power_net")
            opts = {k: args[k] for k in keys if args.get(k) is not None}
            if tid:
                opts["task_id"] = tid
            return _attach_backup(_ok(**pcb.route_board(sid, **opts)), backup)

        if tool_name == "pcb_baseline":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(root, sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            inc = _pcb_incremental(root)
            key = _pcb_key(act, sid)
            action = str(args.get("action") or "save").strip().lower()
            if action == "list":
                return _ok(**inc.list_snapshots(root, key))
            if action != "save":
                return _fail("action 只支持 save / list")
            pcb = _pcb_router(root)
            res = inc.save_snapshot(root, key, pcb, sid, kind="baseline",
                                    label=str(args.get("label") or ""),
                                    note=str(args.get("note") or ""))
            return _ok(key=key, **res)

        if tool_name == "pcb_diff":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(root, sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            inc = _pcb_incremental(root)
            pcb = _pcb_router(root)
            try:
                res = inc.diff_against(root, _pcb_key(act, sid), pcb, sid,
                                       against=str(args.get("against") or "baseline"))
            except ValueError as exc:
                return _fail(str(exc))
            return _ok(key=_pcb_key(act, sid), **res)

        if tool_name == "pcb_rollback":
            sid = str(args.get("session_id") or "").strip()
            if not sid:
                return _fail("缺少 session_id")
            act = _ensure_pcb_active(root, sid)
            if not act.get("ok"):
                return _fail("PCB 未就绪或工程里没有 PCB："
                             + str(act.get("error") or act.get("value") or ""))
            inc = _pcb_incremental(root)
            pcb = _pcb_router(root)
            try:
                res = inc.revert(root, _pcb_key(act, sid), pcb, sid,
                                 to=str(args.get("to") or "last"),
                                 dry_run=bool(args.get("dry_run")))
            except (ValueError, RuntimeError) as exc:
                return _fail(str(exc))
            return _ok(key=_pcb_key(act, sid), **res)

        if tool_name == "eda_search":
            query = str(args.get("query") or "").strip()
            if not query:
                return _fail("缺少 query")
            sid, err = _any_session(root, args)
            if err:
                return _fail(err)
            code = r"""
const a = __CLI__.args || {};
const q = String(a.query || '');
const limit = Math.max(1, Math.min(50, Number(a.limit) || 10));
const sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
const items = (await eda.lib_Device.search(q)) || [];
const picked = items.slice(0, limit).map(function (it) {
  return {
    name: it.name,
    uuid: it.uuid,
    libraryUuid: it.libraryUuid,
    lcsc: it.supplierId,
    footprint: it.footprintName || it.footprint || null,
    description: it.description || it.comment || null
  };
});
return { query: q, systemLibrary: sysLib, total: items.length, items: picked };
"""
            return _invoke_code(
                root, sid, code,
                {"query": query, "limit": int(args.get("limit") or 10)},
                int(args.get("timeout_ms") or DEFAULT_TIMEOUT_MS))

        if tool_name == "eda_paths":
            sid, err = _any_session(root, args)
            if err:
                return _fail(err)
            code = r"""
const out = { halfOffline: await eda.sys_Environment.isHalfOfflineMode() };
async function safe(key, fn) {
  try { out[key] = await fn(); } catch (e) { out[key] = null; out[key + 'Error'] = String((e && e.message) || e); }
}
await safe('projects', () => eda.sys_FileSystem.getProjectsPaths());
await safe('eda', () => eda.sys_FileSystem.getEdaPath());
await safe('libraries', () => eda.sys_FileSystem.getLibrariesPaths());
return out;
"""
            return _invoke_code(root, sid, code, None)

        if tool_name == "eda_documents":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            code = r"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const schematics = [], pcbs = [];
for (const b of (info.data || [])) {
  if (b.schematic && b.schematic.page) {
    for (const p of b.schematic.page) {
      schematics.push({ schematic: b.schematic.name, page: p.name, uuid: p.uuid });
    }
  }
  if (b.pcb) pcbs.push({ pcb: b.pcb.name, uuid: b.pcb.uuid });
}
return {
  project: info.uuid,
  name: info.name || (info.data && info.data[0] && info.data[0].name) || null,
  schematics: schematics,
  pcbs: pcbs
};
"""
            return _invoke_code(root, sid, code, None)

        if tool_name == "eda_open_document":
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            wait_ms = max(1000, int(args.get("timeout_ms") or 60000))
            payload = {
                "uuid": str(args.get("uuid") or "").strip(),
                "schematic": args.get("schematic"),
                "page": args.get("page"),
                "pcb": args.get("pcb"),
                "timeout_ms": wait_ms,
            }
            code = r"""
const a = __CLI__.args || {};
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
let target = a.uuid || '';
if (!target) {
  for (const b of (info.data || [])) {
    if (a.pcb && b.pcb && b.pcb.name === a.pcb) target = b.pcb.uuid;
    if (b.schematic && b.schematic.page) {
      for (const p of b.schematic.page) {
        const okSch = !a.schematic || b.schematic.name === a.schematic;
        if (a.page && okSch && p.name === a.page) target = p.uuid;
      }
    }
  }
}
if (!target) throw new Error('找不到目标文档，先用 eda_documents 列出 uuid');
const tabId = await eda.dmt_EditorControl.openDocument(target);
if (!tabId) throw new Error('openDocument 返回空 tabId，文档可能无法打开');
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId, Number(a.timeout_ms) || 60000);
return { uuid: target, tabId: tabId, ready: !!ready };
"""
            # 内层等待比 CLI 超时短 10s，先返回 ready 状态而不是被 CLI 判超时
            result = _invoke_code(root, sid, code, payload, wait_ms + 10000)
            value = result.get("value") if isinstance(result, dict) else None
            if isinstance(value, dict) and value.get("ready") is False:
                value["session"] = sid
                value["hint"] = ("文档未就绪。headless 会话 openDocument 后 ready 恒为 false，"
                                 "文件层操作请改用可见会话：eda_open(headless=false) 或用户已开的窗口。")
            return result

        if tool_name in (
            "sch_place_components", "sch_add_net_labels",
            "sch_add_wires", "sch_connect_pins",
            "sch_update_components", "sch_replace_components",
            "sch_remove_primitives", "sch_add_texts", "sch_remove_pin_wires",
        ):
            api_name, list_key = {
                "sch_place_components": ("placeComponents", "parts"),
                "sch_add_net_labels": ("addNetLabels", "labels"),
                "sch_add_wires": ("addWires", "wires"),
                "sch_connect_pins": ("connectPins", "connections"),
                "sch_update_components": ("updateComponents", "updates"),
                "sch_replace_components": ("replaceComponents", "replacements"),
                "sch_remove_primitives": ("removePrimitives", "items"),
                "sch_add_texts": ("addTexts", "texts"),
                "sch_remove_pin_wires": ("removePinWires", "items"),
            }[tool_name]
            items = args.get(list_key)
            if not isinstance(items, list) or not items:
                return _fail(f"缺少非空的 {list_key}")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            payload = {list_key: items}
            for key in ("projectId", "schematicName", "pageName"):
                if args.get(key):
                    payload[key] = args[key]
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 180000), MAX_TIMEOUT_MS))
            code = f"return await external.cortexia.{api_name}(__CLI__.args);"
            result = _invoke_code(root, sid, code, payload, timeout_ms)
            if isinstance(result, dict) and result.get("ok") is False:
                if "未注册" in str(result.get("error") or ""):
                    result["hint"] = (
                        "Cortexia EDA Bridge 扩展未加载或是旧版本：在 EDA「高级→扩展管理器」导入 "
                        "eda-extension/build/dist 下的最新 .eext，重启 EDA 后再试。")
            return result

        if tool_name in (
            "pcb_state", "pcb_add_components", "pcb_add_tracks", "pcb_add_vias",
            "pcb_set_outline", "pcb_set_copper_layers",
            "pcb_export", "pcb_sync_schematic",
        ):
            spec = {
                "pcb_state": ("pcbState", None),
                "pcb_add_components": ("pcbAddComponents", "components"),
                "pcb_add_tracks": ("pcbAddTracks", "tracks"),
                "pcb_add_vias": ("pcbAddVias", "vias"),
                "pcb_set_outline": ("pcbSetBoardOutline", ("rect", "outline")),
                "pcb_set_copper_layers": ("pcbSetCopperLayers", "count"),
                "pcb_export": ("pcbExport", "dir"),
                "pcb_sync_schematic": ("pcbSyncSchematic", None),
            }[tool_name]
            api_name, required = spec
            if required:
                keys = required if isinstance(required, tuple) else (required,)
                if not any(args.get(k) for k in keys):
                    return _fail("缺少 " + " 或 ".join(keys))
                for k in keys:
                    v = args.get(k)
                    if isinstance(v, list) and not v:
                        return _fail(f"缺少非空的 {k}")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            payload = {k: v for k, v in args.items()
                       if k not in ("session_id", "timeout_ms")}
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 180000), MAX_TIMEOUT_MS))
            code = f"return await external.cortexia.{api_name}(__CLI__.args);"
            result = _invoke_code(root, sid, code, payload, timeout_ms)
            if isinstance(result, dict) and result.get("ok") is False:
                if "未注册" in str(result.get("error") or ""):
                    result["hint"] = (
                        "Cortexia EDA Bridge 扩展未加载或是旧版本：在 EDA「高级→扩展管理器」导入 "
                        "eda-extension/build/dist 下的最新 .eext（PCB 批次需要 0.3.0+），重启 EDA 后再试。")
            return result

        if tool_name == "eda_ext_call":
            ns = str(args.get("namespace") or "").strip()
            api = str(args.get("api") or "").strip()
            if not ns or not api:
                return _fail("缺少 namespace 或 api")
            sid, err = _prefer_visible(root, args)
            if err:
                return _fail(err)
            code = ("const a = __CLI__.args; "
                    "return await external[a.namespace][a.api](a.args || {});")
            payload = {"namespace": ns, "api": api, "args": args.get("args") or {}}
            timeout_ms = max(1000, min(int(args.get("timeout_ms") or 120000), MAX_TIMEOUT_MS))
            return _invoke_code(root, sid, code, payload, timeout_ms)

        return _fail(f"未知工具: {tool_name}")
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, cortexia_abort.Aborted):
            raise
        return _fail(f"{type(exc).__name__}: {exc}")
    finally:
        _TASK_ID.reset(token)
