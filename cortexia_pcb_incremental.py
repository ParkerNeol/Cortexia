"""PCB 增量编辑支撑：基线快照、差异审计、局部回滚。

PCB 画布类操作（挪器件、重布、清走线、挪丝印文字等）在改动前把当前板子状态
存进 `.cortexia/pcb_incremental/state_<hash>.json`：

- `baseline`：第一次改动前的接手基线（也可由 pcb_baseline 显式保存）
- `history`：每次写操作前的自动快照（加上手动快照），用于逐步回滚

每个快照是规范化后的几何快照：器件（位号/坐标/旋转/焊盘网络）、走线、过孔、
铺铜、禁布区、丝印文字/属性字、挖槽、安装孔、铜层、板框。坐标统一保留 3 位小数，
走线/过孔按几何签名排序，保证「重建走线」不会产生假差异。

回滚能精确恢复器件位置/旋转、全部走线/过孔、丝印文字/属性字位置与旋转；
铺铜、禁布区、挖槽、安装孔、铜层数以及新增/删除器件不做自动还原，会在
`remaining` / `warnings` 里列出来供人工处理。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from collections import Counter
from pathlib import Path

STATE_VERSION = 1
MAX_HISTORY = 12

_RESTORE_SILK = r"""
const items = %s;
const out = [];
for (const it of items) {
  let o = null;
  let kind = it.kind || 'text';
  try {
    if (kind === 'attr') o = await eda.pcb_PrimitiveAttribute.get(it.id);
    if (!o) { o = await eda.pcb_PrimitiveString.get(it.id); if (o) kind = 'text'; }
    if (!o) { o = await eda.pcb_PrimitiveAttribute.get(it.id); if (o) kind = 'attr'; }
  } catch (e) {}
  if (!o) { out.push({ id: it.id, ok: false, error: '找不到文字' }); continue; }
  const prop = {};
  if (it.x !== undefined && it.x !== null) prop.x = it.x;
  if (it.y !== undefined && it.y !== null) prop.y = it.y;
  if (it.rotation !== undefined && it.rotation !== null) prop.rotation = it.rotation;
  try {
    if (kind === 'attr') await eda.pcb_PrimitiveAttribute.modify(it.id, prop);
    else await eda.pcb_PrimitiveString.modify(it.id, prop);
    const r = kind === 'attr'
      ? await eda.pcb_PrimitiveAttribute.get(it.id)
      : await eda.pcb_PrimitiveString.get(it.id);
    out.push({ id: it.id, ok: true, x: Number(r.getState_X()), y: Number(r.getState_Y()),
               rotation: Number(r.getState_Rotation()) });
  } catch (e) {
    out.push({ id: it.id, ok: false, error: String(e && e.message || e) });
  }
}
if (out.some(o => o.ok)) await eda.pcb_Document.save();
return out;
"""


# ---------------------------------------------------------------- 存储

def _key_hash(key: str) -> str:
    return hashlib.sha1(str(key or "").encode("utf-8")).hexdigest()[:16]


def state_file(root, key: str) -> Path:
    return Path(root) / ".cortexia" / "pcb_incremental" / f"state_{_key_hash(key)}.json"


def _blank_state(key: str) -> dict:
    return {"version": STATE_VERSION, "key": str(key or ""), "seq": 0,
            "baseline": None, "history": []}


def load_state(root, key: str) -> dict:
    path = state_file(root, key)
    base = _blank_state(key)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    if not isinstance(raw, dict):
        return base
    base.update({k: raw.get(k) for k in ("seq", "baseline", "history") if k in raw})
    if not isinstance(base.get("history"), list):
        base["history"] = []
    if not isinstance(base.get("seq"), int):
        base["seq"] = len(base["history"]) + (1 if base.get("baseline") else 0)
    base["key"] = str(key or "")
    base["version"] = STATE_VERSION
    return base


def save_state(root, key: str, state: dict) -> Path:
    path = state_file(root, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    state["version"] = STATE_VERSION
    state["key"] = str(key or "")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


@contextlib.contextmanager
def state_lock(root, key: str, timeout_s: float = 15.0):
    """跨进程互斥锁：多个进程（API 后端、EDA 插件、直接脚本）并发读改写
    state 文件时防止丢快照。锁文件与 state 同目录，进程崩溃后锁自动释放。"""
    lock_path = state_file(root, key).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            deadline = time.time() + timeout_s
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.time() >= deadline:
                        break
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            locked = True
        try:
            yield locked
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        fh.close()


# ---------------------------------------------------------------- 规范化快照

def _num(v, nd: int = 3) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    if x != x or x in (float("inf"), float("-inf")):
        return 0.0
    return round(x, nd)


def _rect(v):
    if not isinstance(v, dict):
        return None
    try:
        return {k: _num(v[k]) for k in ("minX", "minY", "maxX", "maxY")}
    except KeyError:
        return None


def _line_rec(ln: dict) -> dict | None:
    try:
        a = [_num(ln["a"][0]), _num(ln["a"][1])]
        b = [_num(ln["b"][0]), _num(ln["b"][1])]
    except (KeyError, TypeError, IndexError, ValueError):
        return None
    if a > b:
        a, b = b, a
    try:
        layer = int(ln.get("layer") or 1)
    except (TypeError, ValueError):
        layer = 1
    return {"net": str(ln.get("net") or ""), "layer": layer, "a": a, "b": b,
            "w": _num(ln.get("w") or 8.0)}


def _line_sig(ln: dict) -> tuple:
    return (ln["net"], ln["layer"], ln["a"][0], ln["a"][1], ln["b"][0], ln["b"][1], ln["w"])


def _via_rec(v: dict) -> dict | None:
    try:
        x, y = _num(v["x"]), _num(v["y"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"net": str(v.get("net") or ""), "x": x, "y": y,
            "dia": _num(v.get("dia") or 24.0), "hole": _num(v.get("hole") or 12.0)}


def _via_sig(v: dict) -> tuple:
    return (v["net"], v["x"], v["y"], v["dia"], v["hole"])


def _bbox_key(bb: dict | None):
    if not bb:
        return None
    return (bb["minX"], bb["minY"], bb["maxX"], bb["maxY"])


def canonical_state(raw: dict, box: dict | None = None) -> dict:
    """把 router.snapshot() 的输出压成稳定、可比较、可回滚的快照结构。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("components"), list):
        raise ValueError("PCB 快照格式不对（缺少 components）")
    comps = []
    for c in raw.get("components") or []:
        pads = []
        for p in c.get("pads") or []:
            pads.append({"number": str(p.get("number") or ""),
                         "net": str(p.get("net") or ""),
                         "x": _num(p.get("x")), "y": _num(p.get("y")),
                         "layer": p.get("layer"), "hole": bool(p.get("hole"))})
        pads.sort(key=lambda p: (p["number"], p["net"], p["x"], p["y"]))
        comps.append({"designator": str(c.get("designator") or ""),
                      "x": _num(c.get("x")), "y": _num(c.get("y")),
                      "rotation": _num(c.get("rotation")),
                      "layer": c.get("layer"),
                      "bbox": _rect(c.get("bbox")), "pads": pads})
    comps.sort(key=lambda c: c["designator"])

    lines = [r for l in (raw.get("lines") or []) if (r := _line_rec(l))]
    lines.sort(key=_line_sig)
    vias = [r for v in (raw.get("vias") or []) if (r := _via_rec(v))]
    vias.sort(key=_via_sig)

    pours = []
    for p in raw.get("pours") or []:
        pours.append({"net": str(p.get("net") or ""), "layer": p.get("layer"),
                      "bbox": _rect(p.get("bbox"))})
    pours.sort(key=lambda p: (p["net"], str(p["layer"]), str(_bbox_key(p["bbox"]))))

    regions = []
    for r in raw.get("regions") or []:
        regions.append({"layer": r.get("layer"),
                        "rule_type": [str(x) for x in (r.get("rule_type") or [])],
                        "name": str(r.get("name") or ""), "bbox": _rect(r.get("bbox"))})
    regions.sort(key=lambda r: (str(r["layer"]), r["name"], str(_bbox_key(r["bbox"]))))

    silk = []
    other_silk = Counter()
    for s in raw.get("silk") or []:
        kind = str(s.get("kind") or "")
        if kind not in ("text", "attr"):
            other_silk[kind] += 1
            continue
        rec = {"id": s.get("id"), "kind": kind, "layer": s.get("layer"),
               "text": str(s.get("text") or ""),
               "x": _num(s.get("x")), "y": _num(s.get("y")),
               "rotation": _num(s.get("rotation")),
               "key": str(s.get("key") or ""), "parent": str(s.get("parent") or ""),
               "bbox": _rect(s.get("bbox"))}
        silk.append(rec)
    silk.sort(key=lambda s: (str(s["id"]), s["kind"]))

    cutouts = [{"bbox": _rect(c.get("bbox"))} for c in (raw.get("cutouts") or []) if c.get("bbox")]
    cutouts.sort(key=lambda c: str(_bbox_key(c["bbox"])))
    holes = []
    for h in raw.get("holes") or []:
        holes.append({"x": _num(h.get("x")), "y": _num(h.get("y")),
                      "hole": _num(h.get("hole")), "bbox": _rect(h.get("bbox"))})
    holes.sort(key=lambda h: (h["x"], h["y"], h["hole"]))
    layers = sorted([{"id": l.get("id"), "name": str(l.get("name") or ""),
                      "status": l.get("status")}
                     for l in (raw.get("layers") or [])],
                    key=lambda l: str(l["id"]))
    return {
        "board": _rect(box) or _rect(raw.get("board")),
        "components": comps,
        "lines": lines,
        "vias": vias,
        "pours": pours,
        "regions": regions,
        "silk": silk,
        "silk_other": dict(other_silk),
        "cutouts": cutouts,
        "holes": holes,
        "layers": layers,
    }


def capture_state(pcb, session_id: str) -> dict:
    raw = pcb.snapshot(session_id)
    box = None
    try:
        box = pcb.board_box(session_id)
    except Exception:  # noqa: BLE001 - 板框读不到不影响快照
        box = None
    return canonical_state(raw, box)


def _stats(state: dict) -> dict:
    nets = set()
    for c in state.get("components") or []:
        for p in c.get("pads") or []:
            if p.get("net"):
                nets.add(p["net"])
    for key in ("lines", "vias", "pours"):
        for it in state.get(key) or []:
            if it.get("net"):
                nets.add(it["net"])
    return {"components": len(state.get("components") or []),
            "lines": len(state.get("lines") or []),
            "vias": len(state.get("vias") or []),
            "texts": len(state.get("silk") or []),
            "nets": len(nets)}


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _public(entry: dict | None) -> dict | None:
    if not entry:
        return None
    return {k: entry.get(k) for k in ("id", "saved_at", "kind", "label", "note", "stats")}


# ---------------------------------------------------------------- 差异

def _multiset_diff(before: list, after: list, sig_fn) -> tuple[Counter, Counter]:
    b = Counter(sig_fn(x) for x in before)
    a = Counter(sig_fn(x) for x in after)
    return a - b, b - a


def _line_len(sig: tuple) -> float:
    return ((sig[4] - sig[2]) ** 2 + (sig[5] - sig[3]) ** 2) ** 0.5


def diff_states(before: dict, after: dict) -> dict:
    """比较两个规范化快照，返回组件/网络/走线/过孔/铺铜/丝印等变化与受影响网络。"""
    affected = set()
    affected_by = {"components": set(), "routing": set(), "pours": set()}

    def pad_nets(comp: dict) -> set:
        return {p["net"] for p in comp.get("pads") or [] if p.get("net")}

    # ---- 组件
    bmap = {c["designator"]: c for c in before.get("components") or []}
    amap = {c["designator"]: c for c in after.get("components") or []}
    added_comps = sorted(set(amap) - set(bmap))
    removed_comps = sorted(set(bmap) - set(amap))
    for d in added_comps:
        affected_by["components"] |= pad_nets(amap[d])
    for d in removed_comps:
        affected_by["components"] |= pad_nets(bmap[d])
    moved_comps = []
    pad_changes = []
    for d in sorted(set(bmap) & set(amap)):
        b, a = bmap[d], amap[d]
        dx = round(a["x"] - b["x"], 3)
        dy = round(a["y"] - b["y"], 3)
        drot = round(a["rotation"] - b["rotation"], 3)
        bp = {p["number"]: p for p in b.get("pads") or []}
        ap = {p["number"]: p for p in a.get("pads") or []}
        pin_changes = []
        for num in sorted(set(bp) | set(ap)):
            bn = (bp.get(num) or {}).get("net", "")
            an = (ap.get(num) or {}).get("net", "")
            if bn != an:
                pin_changes.append({"pad": num, "from": bn, "to": an})
                if bn:
                    affected_by["components"].add(bn)
                if an:
                    affected_by["components"].add(an)
        if pin_changes:
            pad_changes.append({"designator": d, "pads": pin_changes})
        if abs(dx) > 0.01 or abs(dy) > 0.01 or abs(drot) > 0.01:
            moved_comps.append({
                "designator": d, "dx": dx, "dy": dy,
                "from": {"x": b["x"], "y": b["y"], "rotation": b["rotation"]},
                "to": {"x": a["x"], "y": a["y"], "rotation": a["rotation"]},
            })
            affected_by["components"] |= pad_nets(b) | pad_nets(a)
    moved_comps.sort(key=lambda x: x["designator"])

    # ---- 走线 / 过孔
    add_l, rem_l = _multiset_diff(before.get("lines") or [], after.get("lines") or [], _line_sig)
    lines_added, lines_removed = Counter(), Counter()
    lines_added_len, lines_removed_len = Counter(), Counter()
    for sig, n in add_l.items():
        lines_added[sig[0] or ""] += n
        lines_added_len[sig[0] or ""] += _line_len(sig) * n
        if sig[0]:
            affected_by["routing"].add(sig[0])
    for sig, n in rem_l.items():
        lines_removed[sig[0] or ""] += n
        lines_removed_len[sig[0] or ""] += _line_len(sig) * n
        if sig[0]:
            affected_by["routing"].add(sig[0])

    add_v, rem_v = _multiset_diff(before.get("vias") or [], after.get("vias") or [], _via_sig)
    vias_added, vias_removed = Counter(), Counter()
    for sig, n in add_v.items():
        vias_added[sig[0] or ""] += n
        if sig[0]:
            affected_by["routing"].add(sig[0])
    for sig, n in rem_v.items():
        vias_removed[sig[0] or ""] += n
        if sig[0]:
            affected_by["routing"].add(sig[0])

    routing_nets = sorted({k for k in lines_added if lines_added[k]}
                          | {k for k in lines_removed if lines_removed[k]}
                          | {k for k in vias_added if vias_added[k]}
                          | {k for k in vias_removed if vias_removed[k]})
    routing = {
        "nets_changed": routing_nets,
        "lines": {
            "added": sum(lines_added.values()), "removed": sum(lines_removed.values()),
            "added_by_net": {k: lines_added[k] for k in sorted(lines_added) if lines_added[k]},
            "removed_by_net": {k: lines_removed[k] for k in sorted(lines_removed) if lines_removed[k]},
            "added_length_by_net": {k: round(lines_added_len[k], 1) for k in sorted(lines_added_len) if lines_added[k]},
            "removed_length_by_net": {k: round(lines_removed_len[k], 1) for k in sorted(lines_removed_len) if lines_removed[k]},
        },
        "vias": {
            "added": sum(vias_added.values()), "removed": sum(vias_removed.values()),
            "added_by_net": {k: vias_added[k] for k in sorted(vias_added) if vias_added[k]},
            "removed_by_net": {k: vias_removed[k] for k in sorted(vias_removed) if vias_removed[k]},
        },
    }

    # ---- 铺铜 / 禁布区 / 挖槽 / 安装孔 / 铜层 / 板框
    def _pour_sig(p):
        return (p.get("net") or "", str(p.get("layer")), str(_bbox_key(p.get("bbox"))))

    add_p, rem_p = _multiset_diff(before.get("pours") or [], after.get("pours") or [], _pour_sig)
    pours = {"added": sum(add_p.values()), "removed": sum(rem_p.values()),
             "added_by_net": {k[0]: n for k, n in add_p.items() if k[0]},
             "removed_by_net": {k[0]: n for k, n in rem_p.items() if k[0]}}
    for k, n in list(add_p.items()) + list(rem_p.items()):
        if k[0] and n:
            affected_by["pours"].add(k[0])

    def _region_sig(r):
        return (str(r.get("layer")), str(r.get("name")), tuple(r.get("rule_type") or []),
                str(_bbox_key(r.get("bbox"))))

    add_r, rem_r = _multiset_diff(before.get("regions") or [], after.get("regions") or [], _region_sig)
    add_c, rem_c = _multiset_diff(before.get("cutouts") or [], after.get("cutouts") or [],
                                  lambda c: str(_bbox_key(c.get("bbox"))))
    add_h, rem_h = _multiset_diff(before.get("holes") or [], after.get("holes") or [],
                                  lambda h: (h.get("x"), h.get("y"), h.get("hole")))
    layers_changed = (before.get("layers") or []) != (after.get("layers") or [])
    board_changed = (before.get("board") or None) != (after.get("board") or None)

    # ---- 丝印文字/属性字
    b_txt = {s["id"]: s for s in before.get("silk") or [] if s.get("id") is not None}
    a_txt = {s["id"]: s for s in after.get("silk") or [] if s.get("id") is not None}
    texts_added = sorted(set(a_txt) - set(b_txt), key=str)
    texts_removed = sorted(set(b_txt) - set(a_txt), key=str)
    texts_moved = []
    for tid in sorted(set(b_txt) & set(a_txt), key=str):
        b, a = b_txt[tid], a_txt[tid]
        if (abs(a["x"] - b["x"]) > 0.01 or abs(a["y"] - b["y"]) > 0.01
                or abs(a["rotation"] - b["rotation"]) > 0.01 or a.get("text") != b.get("text")):
            texts_moved.append({
                "id": tid, "kind": a.get("kind"), "text": a.get("text"),
                "dx": round(a["x"] - b["x"], 3), "dy": round(a["y"] - b["y"], 3),
                "rotation_from": b["rotation"], "rotation_to": a["rotation"],
                "text_changed": a.get("text") != b.get("text"),
            })
    silk_other_changed = (before.get("silk_other") or {}) != (after.get("silk_other") or {})

    affected_nets = sorted(affected_by["components"] | affected_by["routing"] | affected_by["pours"])
    changes = {
        "components": {
            "added": added_comps, "removed": removed_comps,
            "moved": moved_comps, "pads": pad_changes,
        },
        "routing": routing,
        "pours": pours,
        "regions": {"added": sum(add_r.values()), "removed": sum(rem_r.values())},
        "cutouts": {"added": sum(add_c.values()), "removed": sum(rem_c.values())},
        "holes": {"added": sum(add_h.values()), "removed": sum(rem_h.values())},
        "layers_changed": layers_changed,
        "board_changed": board_changed,
        "board": {"before": before.get("board"), "after": after.get("board")} if board_changed else None,
        "texts": {
            "added": len(texts_added), "removed": len(texts_removed),
            "moved": texts_moved, "graphics_changed": silk_other_changed,
        },
    }
    changed = bool(
        added_comps or removed_comps or moved_comps or pad_changes
        or routing["lines"]["added"] or routing["lines"]["removed"]
        or routing["vias"]["added"] or routing["vias"]["removed"]
        or pours["added"] or pours["removed"]
        or changes["regions"]["added"] or changes["regions"]["removed"]
        or changes["cutouts"]["added"] or changes["cutouts"]["removed"]
        or changes["holes"]["added"] or changes["holes"]["removed"]
        or layers_changed or board_changed
        or texts_added or texts_removed or texts_moved or silk_other_changed
    )
    summary = {
        "components_added": len(added_comps),
        "components_removed": len(removed_comps),
        "components_moved": len(moved_comps),
        "pad_nets_changed": len(pad_changes),
        "nets_with_routing_changes": len(routing_nets),
        "lines_added": routing["lines"]["added"],
        "lines_removed": routing["lines"]["removed"],
        "vias_added": routing["vias"]["added"],
        "vias_removed": routing["vias"]["removed"],
        "pours_added": pours["added"], "pours_removed": pours["removed"],
        "regions_added": changes["regions"]["added"], "regions_removed": changes["regions"]["removed"],
        "cutouts_added": changes["cutouts"]["added"], "cutouts_removed": changes["cutouts"]["removed"],
        "holes_added": changes["holes"]["added"], "holes_removed": changes["holes"]["removed"],
        "texts_added": len(texts_added), "texts_removed": len(texts_removed),
        "texts_moved": len(texts_moved),
        "layers_changed": layers_changed, "board_changed": board_changed,
    }
    return {
        "changed": changed,
        "affected_nets": affected_nets,
        "affected_by": {k: sorted(v) for k, v in affected_by.items()},
        "changes": changes,
        "summary": summary,
    }


# ---------------------------------------------------------------- 快照管理

def _trim_history(state: dict) -> None:
    hist = state.get("history") or []
    if len(hist) > MAX_HISTORY:
        state["history"] = hist[-MAX_HISTORY:]


def save_snapshot(root, key: str, pcb, session_id: str, kind: str = "manual",
                  label: str = "", note: str = "") -> dict:
    """保存当前板子为快照；kind='baseline'（或尚无基线）时设为基线。"""
    current = capture_state(pcb, session_id)
    with state_lock(root, key):
        state = load_state(root, key)
        state["seq"] = int(state.get("seq") or 0) + 1
        entry = {"id": f"s{state['seq']:04d}", "saved_at": _now(), "kind": kind,
                 "label": str(label or ""), "note": str(note or ""),
                 "stats": _stats(current), "state": current}
        if kind == "baseline" or not state.get("baseline"):
            state["baseline"] = entry
            state["history"] = []
            role = "baseline"
        else:
            state.setdefault("history", []).append(entry)
            _trim_history(state)
            role = "history"
        save_state(root, key, state)
        baseline_id = (state.get("baseline") or {}).get("id")
    out = _public(entry)
    out.update({"role": role, "baseline_id": baseline_id})
    return out


def auto_snapshot(root, key: str, pcb, session_id: str, reason: str = "") -> dict:
    """写操作前自动留底：第一次留作基线，之后逐次压入历史（内容没变则跳过）。"""
    current = capture_state(pcb, session_id)
    with state_lock(root, key):
        state = load_state(root, key)
        baseline = state.get("baseline")
        hist = state.get("history") or []
        last = hist[-1] if hist else baseline
        if last and last.get("state") == current:
            out = _public(last)
            out.update({"skipped": True, "role": "baseline" if last is baseline else "history",
                        "baseline_id": (baseline or {}).get("id")})
            return out
        state["seq"] = int(state.get("seq") or 0) + 1
        is_baseline = baseline is None
        entry = {"id": f"s{state['seq']:04d}", "saved_at": _now(),
                 "kind": "auto-baseline" if is_baseline else "auto",
                 "label": str(reason or ""), "note": "", "stats": _stats(current),
                 "state": current}
        if is_baseline:
            state["baseline"] = entry
            role = "baseline"
        else:
            state["history"] = hist + [entry]
            state.setdefault("history", [])
            _trim_history(state)
            role = "history"
        save_state(root, key, state)
        baseline_id = (state.get("baseline") or {}).get("id")
    out = _public(entry)
    out.update({"skipped": False, "role": role, "baseline_id": baseline_id})
    return out


def list_snapshots(root, key: str) -> dict:
    state = load_state(root, key)
    baseline = state.get("baseline")
    hist = state.get("history") or []
    return {
        "key": key,
        "baseline": _public(baseline),
        "history": [_public(h) for h in hist],
        "count": (1 if baseline else 0) + len(hist),
    }


def _resolve_target(state: dict, target: str):
    """返回 (entry, role, history_index)。target: baseline / last / previous / 快照 id。"""
    baseline = state.get("baseline")
    hist = state.get("history") or []
    t = str(target or "").strip()
    if t in ("", "baseline"):
        if not baseline:
            raise ValueError("还没有基线快照，先调 pcb_baseline 保存当前板子")
        return baseline, "baseline", None
    if t in ("last", "latest", "previous"):
        if hist:
            return hist[-1], "history", len(hist) - 1
        if baseline:
            # 只做过一次改动时，基线就是改动前的状态
            return baseline, "baseline", None
        raise ValueError("还没有基线快照，先调 pcb_baseline 保存当前板子")
    if baseline and t == baseline.get("id"):
        return baseline, "baseline", None
    for idx, h in enumerate(hist):
        if str(h.get("id")) == t:
            return h, "history", idx
    raise ValueError(f"找不到快照 {t}（可用 baseline / last 或 pcb_baseline action=list 查 id）")


def diff_against(root, key: str, pcb, session_id: str, against: str = "baseline") -> dict:
    """当前板子对比指定快照（默认接手基线）。"""
    state = load_state(root, key)
    entry, role, _ = _resolve_target(state, against)
    current = capture_state(pcb, session_id)
    d = diff_states(entry["state"], current)
    return {
        "snapshot": _public(entry),
        "role": role,
        "baseline_id": (state.get("baseline") or {}).get("id"),
        "history_count": len(state.get("history") or []),
        "current": _stats(current),
        "changed": d["changed"],
        "unchanged": not d["changed"],
        "affected_nets": d["affected_nets"],
        "affected_by": d["affected_by"],
        "summary": d["summary"],
        "changes": d["changes"],
    }


# ---------------------------------------------------------------- 回滚

def _apply_target(pcb, session_id: str, target_state: dict, current_state: dict) -> dict:
    applied = {"components_moved": 0, "component_moves_failed": [],
               "routing_restored": False, "lines": 0, "vias": 0,
               "texts_moved": 0, "texts_failed": 0, "rebuilt": False}
    changes = []

    # 1) 器件位置/旋转（只动仍存在的位号；新增/删除器件无法自动处理）
    t_comps = {c["designator"]: c for c in target_state.get("components") or []}
    c_comps = {c["designator"]: c for c in current_state.get("components") or []}
    moves = []
    for d in sorted(set(t_comps) & set(c_comps)):
        t, c = t_comps[d], c_comps[d]
        if (abs(t["x"] - c["x"]) > 0.01 or abs(t["y"] - c["y"]) > 0.01
                or abs(t["rotation"] - c["rotation"]) > 0.01):
            moves.append({"designator": d, "x": t["x"], "y": t["y"], "rotation": t["rotation"]})
    if moves:
        res = pcb.move_components(session_id, moves, post_text=False)
        applied["components_moved"] = int(res.get("count") or 0)
        applied["component_moves_failed"] = [m.get("designator") for m in res.get("failed") or []]
        changes.append("components")
        # 挪器件会带着位号属性字一起平移，重新读一次现场再对目标位置
        try:
            current_state = capture_state(pcb, session_id)
        except Exception:  # noqa: BLE001 - 读不到就按挪之前的状态算文字
            pass

    # 2) 走线/过孔：有差异就清空整板走线后按目标快照精确重建
    cur_lines = current_state.get("lines") or []
    cur_vias = current_state.get("vias") or []
    tgt_lines = target_state.get("lines") or []
    tgt_vias = target_state.get("vias") or []
    if cur_lines != tgt_lines or cur_vias != tgt_vias:
        pcb._invoke(session_id, pcb._CLEAR, 600000)
        segs = [{"net": l["net"], "layer": l["layer"], "a": list(l["a"]),
                 "b": list(l["b"]), "w": l["w"]} for l in tgt_lines]
        vias = [{"net": v["net"], "x": v["x"], "y": v["y"],
                 "hole": v.get("hole") or 12, "dia": v.get("dia") or 24} for v in tgt_vias]
        if segs or vias:
            emit_res = pcb._emit(session_id, segs, vias, 1200)
            if isinstance(emit_res, dict):
                applied["emit_created"] = emit_res.get("created")
                applied["emit_failed"] = emit_res.get("failed")
        applied["routing_restored"] = True
        applied["lines"] = len(segs)
        applied["vias"] = len(vias)
        changes.append("routing")

    # 3) 丝印文字/属性字：按 primitive id 还原锚点与旋转
    cur_txt = {s["id"]: s for s in current_state.get("silk") or [] if s.get("id") is not None}
    items = []
    for t in target_state.get("silk") or []:
        tid = t.get("id")
        if tid is None:
            continue
        c = cur_txt.get(tid)
        if not c:
            continue
        if (abs(t["x"] - c["x"]) > 0.01 or abs(t["y"] - c["y"]) > 0.01
                or abs(t["rotation"] - c["rotation"]) > 0.01):
            items.append({"id": tid, "kind": t.get("kind") or "text",
                          "x": t["x"], "y": t["y"], "rotation": t["rotation"]})
    if items:
        res = pcb._invoke(session_id, _RESTORE_SILK % json.dumps(items, ensure_ascii=False), 180000) or []
        ok = [r for r in res if isinstance(r, dict) and r.get("ok")]
        applied["texts_moved"] = len(ok)
        applied["texts_failed"] = max(0, len(items) - len(ok))
        changes.append("texts")

    # 4) 重建铺铜（走线变了要让铺铜避让重新生成）
    try:
        pcb._rebuild(session_id)
        applied["rebuilt"] = True
    except Exception as exc:  # noqa: BLE001
        applied["rebuild_error"] = str(exc)
    applied["changed_parts"] = changes
    return applied


def revert(root, key: str, pcb, session_id: str, to: str = "last", dry_run: bool = False) -> dict:
    """把板子回滚到上一个快照 / 基线 / 指定快照 id。

    回滚后可自动恢复的：器件位置与旋转、全部走线/过孔、丝印文字与属性字位置旋转。
    铺铜、禁布区、挖槽、安装孔、铜层数、增删器件不自动还原，会在 remaining 里列出。
    """
    state = load_state(root, key)
    entry, role, hist_idx = _resolve_target(state, to)
    current = capture_state(pcb, session_id)
    target_state = entry["state"]
    plan = diff_states(target_state, current)

    if dry_run:
        return {
            "reverted": False, "dry_run": True, "role": role,
            "target": _public(entry),
            "plan": plan["summary"],
            "would_change": plan["changes"],
            "affected_nets": plan["affected_nets"],
        }

    applied = _apply_target(pcb, session_id, target_state, current)
    after = capture_state(pcb, session_id)
    remaining = diff_states(target_state, after)

    # 更新历史：回滚到某条历史快照就把这条及之后的分支丢掉；回滚基线则清空历史。
    # 锁内重读 state，避免并发写入的快照被这次保存覆盖。
    try:
        with state_lock(root, key):
            fresh = load_state(root, key)
            if role == "baseline":
                fresh["history"] = []
            else:
                hist_now = fresh.get("history") or []
                cut = None
                for idx, h in enumerate(hist_now):
                    if str(h.get("id")) == str(entry.get("id")):
                        cut = idx
                        break
                if cut is not None:
                    fresh["history"] = hist_now[:cut]
                elif hist_idx is not None:
                    fresh["history"] = hist_now[:hist_idx]
            save_state(root, key, fresh)
    except OSError:
        pass

    warnings = []
    for d in plan["changes"]["components"]["added"]:
        warnings.append(f"新增器件 {d} 无法自动删除")
    for d in plan["changes"]["components"]["removed"]:
        warnings.append(f"已删除器件 {d} 无法自动恢复")
    for k, v in (remaining["summary"].items()):
        if k.startswith(("pours_", "regions_", "cutouts_", "holes_", "texts_added", "texts_removed")) and v:
            warnings.append(f"{k}: {v}")
    if remaining["summary"].get("layers_changed"):
        warnings.append("铜层数变化未自动还原")
    if remaining["summary"].get("board_changed"):
        warnings.append("板框变化未自动还原")

    return {
        "reverted": True,
        "target": _public(entry),
        "role": role,
        "restored": applied,
        "remaining_changes": remaining["summary"],
        "remaining_affected_nets": remaining["affected_nets"],
        "fully_restored": not remaining["changed"],
        "warnings": warnings,
    }


_LOADED_MTIME = None
try:
    _LOADED_MTIME = Path(__file__).stat().st_mtime
except OSError:
    pass
