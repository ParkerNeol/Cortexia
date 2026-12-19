"""PCB 布线器与规范审计。

给 Cortexia 的 eda 插件和 CLI 共用：
- route_board(): 读当前 PCB 的焊盘，用栅格 A* 自己布线，写回走线与过孔。
  不用编辑器自带的自动布线（用户已明确不要）。
- audit_board(): 按 workspace/notes/PCB-Layout设计规范-提炼.md 的量化条目打分。

坐标单位 mil。EDA 侧只通过 lceda-pro CLI 调用，不依赖前端。
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections import defaultdict, deque
from pathlib import Path

DEFAULT_EXE = r"D:\software\嘉立创EDA\lceda-pro\lceda-pro.exe"

# 布线参数（4 层板，JLC 工艺）
GRID = 5.0          # 栅格 5 mil
CLEAR = 4.0         # 通用间距 4 mil
SENS_CLEAR = 10.0   # 时钟/SWD 按 3W 放宽
TRACK = 8.0         # 信号线宽
WIDE = {"GND": 40.0, "VCC3V3": 40.0, "VBUS5V": 20.0}  # >=1mm
SENSITIVE = {"OSC_IN", "OSC_OUT", "SWDIO", "SWCLK"}
POWER = ("GND", "VCC3V3", "VBUS5V")
# 两轴都超过这个值才算器件真的压在一起；小重叠多半是外框撑出来的（丝印/趴铜）
DEEP_OVERLAP = 30.0
# 4 层：1 顶、2 底、15 内1(GND)、16 内2(VCC)
LAYER_TOP, LAYER_BOTTOM, LAYER_GND, LAYER_VCC = 1, 2, 15, 16


def _root() -> Path:
    return Path(__file__).resolve().parent


def _exe() -> str:
    path = _root() / ".cortexia" / "eda.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            exe = str(data.get("exe") or "").strip()
            if exe and Path(exe).is_file():
                return exe
    except (OSError, ValueError):
        pass
    return DEFAULT_EXE


_ACTIVATE_PRELUDE = r"""
try {
  const _ok = await eda.pcb_PrimitiveComponent.getAll();
  if (!Array.isArray(_ok)) throw new Error('inactive');
} catch (_e) {
  try {
    const _info = await eda.dmt_Project.getCurrentProjectInfo();
    const _b = _info && (_info.data || []).find(x => x.pcb);
    if (_b && _b.pcb) {
      const _tab = await eda.dmt_EditorControl.openDocument(_b.pcb.uuid);
      if (_tab) {
        await eda.dmt_EditorControl.waitForDocumentReady(_tab, 30000);
        try { await eda.dmt_EditorControl.activateDocument(_tab); } catch (_e2) {}
      }
    }
  } catch (_e3) {}
}
"""


def _invoke(session_id: str, code: str, timeout_ms: int = 60000) -> dict:
    code = _ACTIVATE_PRELUDE + "\n" + code
    exe = _exe()
    if not Path(exe).is_file():
        raise RuntimeError(f"找不到 lceda-pro: {exe}")
    proc = subprocess.run(
        [exe, "invoke", "--session", session_id, "--code-file", "-", "--timeout", str(timeout_ms)],
        input=code.encode("utf-8"), capture_output=True,
        timeout=timeout_ms / 1000.0 + 30,
    )
    raw = proc.stdout.decode("utf-8", "replace").strip()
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
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"lceda-pro 返回非 JSON: {(raw or err)[:400]}")
    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        raise RuntimeError(f"{error.get('code')}: {error.get('message')}")
    return envelope.get("value")


# ---------------------------------------------------------------- 数据读取

_SNAPSHOT = r"""
const comps = await eda.pcb_PrimitiveComponent.getAll();
const out = { components: [], lines: [], vias: [], pours: [], layers: [] };
for (const c of comps) {
  const id = c.getState_PrimitiveId();
  const pins = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(id)) || [];
  const bb = (await eda.pcb_Primitive.getPrimitivesBBox([id])) || { minX: 0, minY: 0, maxX: 0, maxY: 0 };
  out.components.push({
    id, designator: c.getState_Designator(), x: c.getState_X(), y: c.getState_Y(),
    rotation: c.getState_Rotation(), layer: c.getState_Layer(),
    bbox: { minX: bb.minX, minY: bb.minY, maxX: bb.maxX, maxY: bb.maxY },
    pads: pins.map(p => ({ id: p.getState_PrimitiveId(), number: p.getState_PadNumber(), net: p.getState_Net(),
      x: p.getState_X(), y: p.getState_Y(), layer: p.getState_Layer(), pad: p.getState_Pad(),
      hole: p.getState_Hole(), metal: p.getState_Metallization() }))
  });
}
for (const l of await eda.pcb_PrimitiveLine.getAll()) {
  out.lines.push({ id: l.getState_PrimitiveId(), net: l.getState_Net(), layer: l.getState_Layer(),
    a: [l.getState_StartX(), l.getState_StartY()], b: [l.getState_EndX(), l.getState_EndY()],
    w: l.getState_LineWidth() });
}
for (const v of await eda.pcb_PrimitiveVia.getAll()) {
  out.vias.push({ id: v.getState_PrimitiveId(), net: v.getState_Net(), x: v.getState_X(), y: v.getState_Y() });
}
for (const p of await eda.pcb_PrimitivePour.getAll()) {
  out.pours.push({ id: p.getState_PrimitiveId(), net: p.getState_Net(), layer: p.getState_Layer() });
}
out.layers = (await eda.pcb_Layer.getAllLayers()).filter(l => l.type === 'SIGNAL').map(l => ({ id: l.id, name: l.name, status: l.layerStatus }));
return out;
"""


_SET_RULES = r"""
const cur = await eda.pcb_Drc.getCurrentRuleConfiguration();
if (!cur || !cur.config) return false;
const c = cur.config;
const lim = %s;
function patch(node) {
  if (Array.isArray(node)) { node.forEach(patch); return; }
  if (!node || typeof node !== 'object') return;
  for (const [k, v] of Object.entries(node)) {
    if (k === 'content' && Array.isArray(v)) {
      for (const row of v) if (Array.isArray(row)) for (let i = 0; i < row.length; i++) {
        if (typeof row[i] === 'number' && row[i] > lim) row[i] = lim;
      }
    } else patch(v);
  }
}
try { patch(c['Spacing']['Safe Spacing']); } catch (e) { return false; }
return await eda.pcb_Drc.overwriteCurrentRuleConfiguration(c);
"""


def set_drc_clearance(session_id: str, clearance_mil: float) -> bool:
    """把 DRC 的 Safe Spacing 收到布线器实际使用的间距，避免规则与走线脱节。"""
    mm = max(0.05, clearance_mil * 0.0254)
    return bool(_invoke(session_id, _SET_RULES % mm, 120000))


_BOARD_BOX = r"""
const pls = await eda.pcb_PrimitivePolyline.getAll();
const o = pls.find(p => p.getState_Layer() === 11);
if (!o) return null;
const bb = await eda.pcb_Primitive.getPrimitivesBBox([o.getState_PrimitiveId()]);
return { minX: bb.minX, minY: bb.minY, maxX: bb.maxX, maxY: bb.maxY };
"""


def board_box(session_id: str):
    return _invoke(session_id, _BOARD_BOX, 120000)


def snapshot(session_id: str) -> dict:
    return _invoke(session_id, _SNAPSHOT, 120000)


def _shape_wh(pad_item) -> tuple[float, float]:
    sh = pad_item.get("pad") or []
    if sh and sh[0] == "POLYGON":
        nums = [v for v in sh[1] if isinstance(v, (int, float))]
        xs, ys = nums[0::2], nums[1::2]
        return max(xs) - min(xs), max(ys) - min(ys)
    if len(sh) > 2:
        return float(sh[1]), float(sh[2])
    return 20.0, 20.0


# ---------------------------------------------------------------- 布线

class Grid:
    def __init__(self, box, step):
        self.box = box
        self.step = step
        self.nx = int(round((box["maxX"] - box["minX"]) / step)) + 1
        self.ny = int(round((box["maxY"] - box["minY"]) / step)) + 1

    def ci(self, x):
        return int(round((x - self.box["minX"]) / self.step))

    def cj(self, y):
        return int(round((y - self.box["minY"]) / self.step))

    def x(self, i):
        return round(self.box["minX"] + i * self.step, 3)

    def y(self, j):
        return round(self.box["minY"] + j * self.step, 3)

    def inside(self, i, j):
        return 0 <= i < self.nx and 0 <= j < self.ny


def _build_router(data, opts):
    step = opts.get("grid", GRID)
    clear = opts.get("clearance", CLEAR)
    sens_clear = opts.get("sensitive_clearance", SENS_CLEAR)
    skip = set(opts.get("skip_nets", ("GND", "VCC3V3")))

    pads = []
    for comp in data["components"]:
        for p in comp["pads"]:
            if not p.get("net"):
                continue
            w, h = _shape_wh(p)
            p = dict(p)
            p.update({"w": w, "h": h, "th": p.get("layer") == 12,
                      "designator": comp["designator"]})
            pads.append(p)

    box = opts.get("box")
    if not box:
        xs = [p["x"] for p in pads] + [p["bbox"]["minX"] for p in data["components"]] + [p["bbox"]["maxX"] for p in data["components"]]
        ys = [p["y"] for p in pads] + [p["bbox"]["minY"] for p in data["components"]] + [p["bbox"]["maxY"] for p in data["components"]]
        m = opts.get("margin", 60.0)
        box = {"minX": math.floor((min(xs) - m) / 50) * 50, "minY": math.floor((min(ys) - m) / 50) * 50,
               "maxX": math.ceil((max(xs) + m) / 50) * 50, "maxY": math.ceil((max(ys) + m) / 50) * 50}

    g = Grid(box, step)
    nets = defaultdict(list)
    for p in pads:
        nets[p["net"]].append(p)

    exact = [{}, {}]
    block = [{}, {}]
    occ = [{}, {}]

    def mark(li, i, j, net):
        if g.inside(i, j):
            cur = occ[li].get((i, j))
            if cur is None or cur == net:
                occ[li][(i, j)] = net

    for p in pads:
        net = p["net"]
        hw, hh = p["w"] / 2.0, p["h"] / 2.0
        li_list = [0, 1] if p["th"] else [p["layer"] - LAYER_TOP]
        li_list = [x for x in li_list if x in (0, 1)]
        i0, j0 = g.ci(p["x"]), g.cj(p["y"])
        for li in li_list:
            for di in range(-int(math.ceil(hw / step)), int(math.ceil(hw / step)) + 1):
                for dj in range(-int(math.ceil(hh / step)), int(math.ceil(hh / step)) + 1):
                    if abs(di) * step <= hw + 0.01 and abs(dj) * step <= hh + 0.01:
                        exact[li][(i0 + di, j0 + dj)] = net
            for di in range(-int(math.ceil((hw + clear + TRACK / 2) / step)), int(math.ceil((hw + clear + TRACK / 2) / step)) + 1):
                for dj in range(-int(math.ceil((hh + clear + TRACK / 2) / step)), int(math.ceil((hh + clear + TRACK / 2) / step)) + 1):
                    if abs(di) * step > hw + clear + TRACK / 2 + 0.01 or abs(dj) * step > hh + clear + TRACK / 2 + 0.01:
                        continue
                    cell = (i0 + di, j0 + dj)
                    cur = block[li].get(cell)
                    if cur is None:
                        block[li][cell] = net
                    elif cur != net:
                        block[li][cell] = "__MIX__"

    # 板边禁布
    edge = opts.get("edge_clearance", 30.0)
    for i in range(g.nx):
        for j in range(g.ny):
            if (i * step < edge or j * step < edge or
                    (box["maxX"] - box["minX"] - i * step) < edge or
                    (box["maxY"] - box["minY"] - j * step) < edge):
                block[0][(i, j)] = "__EDGE__"
                block[1][(i, j)] = "__EDGE__"

    # 晶振下方禁布信号（如果给了 keepout 组件）
    keepout = set()
    for ko in opts.get("keepouts", []):
        x0, y0, x1, y1 = ko["box"]
        for i in range(g.ci(x0), g.ci(x1) + 1):
            for j in range(g.cj(y0), g.cj(y1) + 1):
                keepout.add((i, j))

    def is_blocked(li, i, j, net, width):
        extra = int(math.ceil(max(0.0, (width - TRACK) / 2) / step))
        for di in range(-extra, extra + 1):
            for dj in range(-extra, extra + 1):
                ci2, cj2 = i + di, j + dj
                if not g.inside(ci2, cj2):
                    continue
                if exact[li].get((ci2, cj2)) == net:
                    continue
                b = block[li].get((ci2, cj2))
                if b is not None and b != net:
                    return True
                t = occ[li].get((ci2, cj2))
                if t is not None and t != net:
                    return True
        if net not in ("GND", "OSC_IN", "OSC_OUT") and (i, j) in keepout:
            return True
        return False

    def neighbors(i, j):
        for di, dj, c in ((1, 0, 1), (-1, 0, 1), (0, 1, 1), (0, -1, 1),
                          (1, 1, 1.4142), (1, -1, 1.4142), (-1, 1, 1.4142), (-1, -1, 1.4142)):
            ni, nj = i + di, j + dj
            if g.inside(ni, nj):
                yield ni, nj, c, (di, dj)

    def astar(net, start, goal, start_layers, goal_layers, width):
        si, sj = start
        gi, gj = goal
        INF = float("inf")
        dist = {}
        prev = {}
        pq = []
        import heapq
        for li in start_layers:
            st = (si, sj, li)
            dist[st] = 0.0
            heapq.heappush(pq, (0.0, st))
        goals = {(gi, gj, li) for li in goal_layers}
        best = None
        while pq:
            d, st = heapq.heappop(pq)
            if d > dist.get(st, INF) + 1e-9:
                continue
            if st in goals:
                best = st
                break
            i, j, li = st
            other = 1 - li
            if not is_blocked(other, i, j, net, width):
                nst = (i, j, other)
                nd = d + 8.0
                if nd < dist.get(nst, INF):
                    dist[nst] = nd
                    prev[nst] = st
                    heapq.heappush(pq, (nd, nst))
            for ni, nj, c, (di, dj) in neighbors(i, j):
                if di and dj and (is_blocked(li, i + di, j, net, width) or is_blocked(li, i, j + dj, net, width)):
                    continue
                if is_blocked(li, ni, nj, net, width):
                    continue
                nd = d + c
                nst = (ni, nj, li)
                if nd < dist.get(nst, INF):
                    dist[nst] = nd
                    prev[nst] = st
                    heapq.heappush(pq, (nd, nst))
        if best is None:
            return None
        path = []
        while True:
            path.append(best)
            if best not in prev:
                break
            best = prev[best]
        path.reverse()
        return path

    net_width = {}

    def route_net(name, clr_override=None, width_override=None):
        ps = nets[name]
        if len(ps) < 2:
            return True, []
        width = width_override if width_override is not None else opts.get("wide", WIDE).get(name, opts.get("track", TRACK))
        net_width[name] = width
        clr = clr_override if clr_override is not None else (sens_clear if name in SENSITIVE else clear)
        mx = sum(p["x"] for p in ps) / len(ps)
        my = sum(p["y"] for p in ps) / len(ps)
        remaining = sorted(ps, key=lambda p: (p["x"] - mx) ** 2 + (p["y"] - my) ** 2)
        connected = [remaining.pop(0)]
        routes = []
        fail = 0
        while remaining:
            best = None
            bestd = None
            for a in connected:
                for b in remaining:
                    d = (a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2
                    if bestd is None or d < bestd:
                        bestd = d
                        best = (a, b)
            a, b = best
            al = [0, 1] if a["th"] else [a["layer"] - LAYER_TOP]
            bl = [0, 1] if b["th"] else [b["layer"] - LAYER_TOP]
            al = [x for x in al if x in (0, 1)]
            bl = [x for x in bl if x in (0, 1)]
            path = astar(name, (g.ci(a["x"]), g.cj(a["y"])), (g.ci(b["x"]), g.cj(b["y"])), al, bl, width)
            if path is None:
                fail += 1
                remaining.remove(b)
                continue
            routes.append((a, b, path))
            rad = width / 2 + clr + TRACK / 2
            k0 = int(math.ceil(rad / step))
            for k in range(1, len(path)):
                i1, j1, l1 = path[k - 1]
                i2, j2, l2 = path[k]
                if l1 != l2:
                    for li2 in (l1, l2):
                        for di in range(-k0, k0 + 1):
                            for dj in range(-k0, k0 + 1):
                                if di * di + dj * dj <= k0 * k0 + 0.25:
                                    mark(li2, i2 + di, j2 + dj, name)
                    continue
                x0, y0 = g.x(i1), g.y(j1)
                x1, y1 = g.x(i2), g.y(j2)
                dx, dy = x1 - x0, y1 - y0
                L2 = dx * dx + dy * dy
                for ci in range(min(i1, i2) - k0, max(i1, i2) + k0 + 1):
                    for cj in range(min(j1, j2) - k0, max(j1, j2) + k0 + 1):
                        px, py = g.x(ci), g.y(cj)
                        if L2 <= 1e-9:
                            t = 0.0
                        else:
                            t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
                        if math.hypot(px - (x0 + t * dx), py - (y0 + t * dy)) <= rad:
                            mark(l1, ci, cj, name)
            connected.append(b)
            remaining.remove(b)
        return fail == 0, routes

    def span(n):
        ps = nets[n][:]
        rem = ps[:]
        cur = [rem.pop(0)]
        total = 0.0
        while rem:
            best = min(rem, key=lambda b: min((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2 for a in cur))
            total += min(((a["x"] - best["x"]) ** 2 + (a["y"] - best["y"]) ** 2) ** 0.5 for a in cur)
            rem.remove(best)
            cur.append(best)
        return total

    def _simplify_pts(pts):
        """把同方向的连续栅格点合并成一条线段，减少图元数量。"""
        if len(pts) < 3:
            return pts
        out = [pts[0]]
        for k in range(1, len(pts) - 1):
            ax, ay = pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1]
            bx, by = pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]
            la = math.hypot(ax, ay)
            lb = math.hypot(bx, by)
            if la < 1e-9 or lb < 1e-9:
                continue
            cross = abs(ax * by - ay * bx) / (la * lb)
            if cross > 1e-3:
                out.append(pts[k])
        out.append(pts[-1])
        return out

    def chamfer(pts, c=20.0):
        if len(pts) < 3:
            return pts
        out = [pts[0]]
        for k in range(1, len(pts) - 1):
            a, b, cc = pts[k - 1], pts[k], pts[k + 1]
            v1 = (b[0] - a[0], b[1] - a[1])
            v2 = (cc[0] - b[0], cc[1] - b[1])
            l1 = math.hypot(*v1)
            l2 = math.hypot(*v2)
            if l1 < 1e-6 or l2 < 1e-6:
                continue
            dot = (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)
            if abs(dot) < 0.01 and l1 > 2 * c and l2 > 2 * c:
                u1 = (v1[0] / l1, v1[1] / l1)
                u2 = (v2[0] / l2, v2[1] / l2)
                out.append([b[0] - u1[0] * c / 2, b[1] - u1[1] * c / 2])
                out.append([b[0] + u2[0] * c / 2, b[1] + u2[1] * c / 2])
            else:
                out.append(b)
        out.append(pts[-1])
        return out

    notes = []
    order = sorted((n for n in nets if n not in skip), key=span)
    route_map = {}
    stats = {}
    for name in order:
        ok, routes = route_net(name)
        stats[name] = {"pads": len(nets[name]), "edges": len(routes), "ok": ok}
        route_map[name] = routes

    # 二次布线：失败网络用更小间距和线宽再挤一次
    for name in [n for n in order if not stats[n]["ok"]]:
        ok, routes = route_net(name, clr_override=max(2.5, clear - 1.5),
                               width_override=max(5.0, TRACK - 2))
        if len(routes) > stats[name]["edges"]:
            route_map[name] = routes
        stats[name] = {"pads": len(nets[name]), "edges": len(routes), "ok": ok}

    segs = []
    vias = []
    for name in order:
        width = net_width.get(name, opts.get("wide", WIDE).get(name, opts.get("track", TRACK)))
        for a, b, path in route_map[name]:
            runs = []
            cur_layer = path[0][2]
            cur = [[a["x"], a["y"]], [g.x(path[0][0]), g.y(path[0][1])]]
            for k in range(1, len(path)):
                i, j, li = path[k]
                if li != cur_layer:
                    runs.append((cur_layer, cur))
                    vias.append({"net": name, "x": g.x(i), "y": g.y(j), "hole": 12, "dia": 24})
                    cur_layer = li
                    cur = [[g.x(i), g.y(j)]]
                else:
                    cur.append([g.x(i), g.y(j)])
            cur.append([b["x"], b["y"]])
            runs.append((cur_layer, cur))
            for li, pts in runs:
                pts = chamfer(_simplify_pts(pts))
                for k in range(1, len(pts)):
                    x1, y1 = pts[k - 1]
                    x2, y2 = pts[k]
                    if math.hypot(x2 - x1, y2 - y1) > 0.5:
                        segs.append({"net": name, "layer": LAYER_TOP + li,
                                     "a": [round(x1, 3), round(y1, 3)],
                                     "b": [round(x2, 3), round(y2, 3)], "w": width})
    notes.append({"net_order": order, "stats": stats})
    return segs, vias, stats, pads, box


_EMIT = r"""
const D = %s;
let created = 0, failed = 0; const errors = [];
async function mkLine(s) {
  try { await eda.pcb_PrimitiveLine.create(s.net, s.layer, s.a[0], s.a[1], s.b[0], s.b[1], s.w); created++; }
  catch (e) { failed++; if (errors.length < 5) errors.push(String(e && e.message || e)); }
}
async function mkVia(v) {
  try { await eda.pcb_PrimitiveVia.create(v.net, v.x, v.y, v.hole || 12, v.dia || 24); created++; }
  catch (e) { failed++; if (errors.length < 5) errors.push(String(e && e.message || e)); }
}
for (let i = 0; i < D.segs.length; i += 8) {
  await Promise.all(D.segs.slice(i, i + 8).map(mkLine));
}
for (let i = 0; i < D.vias.length; i += 8) {
  await Promise.all(D.vias.slice(i, i + 8).map(mkVia));
}
return { created, failed, errors };
"""


_REBUILD = "await eda.pcb_PrimitivePour.rebuildAllCopperRegions(); await eda.pcb_Document.save(); return true;"

_CLEAR = r"""
const lids = (await eda.pcb_PrimitiveLine.getAll()).map(l => l.getState_PrimitiveId());
if (lids.length) await eda.pcb_PrimitiveLine.delete(lids);
const vids = (await eda.pcb_PrimitiveVia.getAll()).map(v => v.getState_PrimitiveId());
if (vids.length) await eda.pcb_PrimitiveVia.delete(vids);
await eda.pcb_Document.save();
return { lines: lids.length, vias: vids.length };
"""


def _rebuild(session_id):
    return _invoke(session_id, _REBUILD, 240000)


_MOVE = r"""
const moves = %s;
const comps = await eda.pcb_PrimitiveComponent.getAll();
const out = [];
for (const m of moves) {
  const c = comps.find(x => x.getState_Designator() === m.designator);
  if (!c) { out.push({ designator: m.designator, ok: false, error: '找不到器件' }); continue; }
  const id = c.getState_PrimitiveId();
  const prop = {};
  if (m.x !== undefined && m.x !== null) prop.x = m.x;
  if (m.y !== undefined && m.y !== null) prop.y = m.y;
  if (m.rotation !== undefined && m.rotation !== null) prop.rotation = m.rotation;
  try {
    await eda.pcb_PrimitiveComponent.modify(id, prop);
    const r = await eda.pcb_PrimitiveComponent.get(id);
    out.push({ designator: m.designator, ok: true,
               x: r.getState_X(), y: r.getState_Y(), rotation: r.getState_Rotation() });
  } catch (e) {
    out.push({ designator: m.designator, ok: false, error: String(e && e.message || e) });
  }
}
await eda.pcb_Document.save();
return out;
"""


def layout_map(session_id: str) -> dict:
    """板子布局一览：板框 + 每个器件的位置和占位。挪器件前用它拿坐标，
    不要去读 pad 属性（`c.pads` 是空属性，坐标会全是 0）。"""
    data = snapshot(session_id)
    comps = []
    for c in data["components"]:
        bb = c["bbox"]
        comps.append({
            "designator": c["designator"], "x": round(c["x"], 1), "y": round(c["y"], 1),
            "rotation": c["rotation"], "layer": c["layer"],
            "minX": round(bb["minX"], 1), "minY": round(bb["minY"], 1),
            "maxX": round(bb["maxX"], 1), "maxY": round(bb["maxY"], 1),
            "w": round(bb["maxX"] - bb["minX"], 1), "h": round(bb["maxY"] - bb["minY"], 1),
        })
    return {"board": board_box(session_id), "components": sorted(comps, key=lambda c: c["designator"])}


def move_components(session_id: str, moves: list[dict]) -> dict:
    """按位号移动/旋转器件。moves: [{designator, x?, y?, rotation?}]。

    modify 之后必须 get() 才能读到画布上的新值，这里已经带上了。
    挪完位置要重新布线，旧走线不会跟着动。
    """
    cleaned = []
    for m in moves or []:
        if not isinstance(m, dict) or not str(m.get("designator") or "").strip():
            continue
        item = {"designator": str(m["designator"]).strip()}
        for k in ("x", "y", "rotation"):
            if m.get(k) is not None:
                item[k] = float(m[k])
        cleaned.append(item)
    if not cleaned:
        raise RuntimeError("moves 为空")
    result = _invoke(session_id, _MOVE % json.dumps(cleaned, ensure_ascii=False), 240000)
    moved = [r for r in result if r.get("ok")]
    failed = [r for r in result if not r.get("ok")]
    return {"moved": moved, "failed": failed, "count": len(moved)}


def _emit(session_id, segs, vias, chunk=1200):
    total = {"created": 0, "failed": 0, "errors": []}
    items = [("s", s) for s in segs] + [("v", v) for v in vias]
    for start in range(0, len(items), chunk):
        part = items[start:start + chunk]
        payload = {
            "segs": [x for k, x in part if k == "s"],
            "vias": [x for k, x in part if k == "v"],
        }
        res = _invoke(session_id, _EMIT % json.dumps(payload, ensure_ascii=False), 240000)
        total["created"] += int(res.get("created") or 0)
        total["failed"] += int(res.get("failed") or 0)
        total["errors"].extend(res.get("errors") or [])
    return total


_SURFACE_POURS = r"""
const pours = await eda.pcb_PrimitivePour.getAll();
const have = new Set(pours.map(p => p.getState_Layer() + ':' + p.getState_Net()));
const B = %s;
async function make(net, layer, name) {
  const poly = eda.pcb_MathPolygon.createPolygon([B.minX + 80, B.minY + 80, 'L', B.maxX - 80, B.minY + 80, B.maxX - 80, B.maxY - 80, B.minX + 80, B.maxY - 80, B.minX + 80, B.minY + 80]);
  const pl = await eda.pcb_PrimitivePolyline.create(net, layer, poly, 10, false);
  const pour = await pl.convertToPour();
  if (pour.setState_PourName) pour.setState_PourName(name);
  await pour.rebuildCopperRegion();
  return pour.getState_PrimitiveId();
}
const out = {};
if (!have.has('1:GND')) out.top = await make('GND', 1, 'GND_TOP');
if (!have.has('2:GND')) out.bottom = await make('GND', 2, 'GND_BOTTOM');
await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
await eda.pcb_Document.save();
return out;
"""


def ensure_surface_pours(session_id: str, box) -> dict:
    return _invoke(session_id, _SURFACE_POURS % json.dumps(box), 240000)


def _seg_dist(px, py, a, b):
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _stitch_vias(box, pads, segs, spacing=500.0, margin=120.0):
    """在板面按 ~13mm 间距布 GND 缝合过孔，避开焊盘和走线。"""
    vias = []
    x = box["minX"] + margin
    while x <= box["maxX"] - margin:
        y = box["minY"] + margin
        while y <= box["maxY"] - margin:
            ok = True
            for p in pads:
                if math.hypot(p["x"] - x, p["y"] - y) < max(p["w"], p["h"]) / 2 + 18:
                    ok = False
                    break
            if ok:
                for s in segs:
                    if _seg_dist(x, y, s["a"], s["b"]) < 16 + s.get("w", 8) / 2:
                        ok = False
                        break
            if ok:
                vias.append({"net": "GND", "x": round(x, 1), "y": round(y, 1), "hole": 12, "dia": 24})
            y += spacing
        x += spacing
    return vias


_PLANES = r"""
const pours = await eda.pcb_PrimitivePour.getAll();
const have = new Set(pours.map(p => p.getState_Layer() + ':' + p.getState_Net()));
const B = %s;
function box() { return eda.pcb_MathPolygon.createPolygon([B.minX + 40, B.minY + 40, 'L', B.maxX - 40, B.minY + 40, B.maxX - 40, B.maxY - 40, B.minX + 40, B.maxY - 40, B.minX + 40, B.minY + 40]); }
async function make(net, layer, name) {
  const pl = await eda.pcb_PrimitivePolyline.create(net, layer, box(), 10, false);
  const pour = await pl.convertToPour();
  if (pour.setState_PourName) pour.setState_PourName(name);
  await pour.rebuildCopperRegion();
  return pour.getState_PrimitiveId();
}
const out = {};
if (!have.has('15:GND')) out.gnd = await make('GND', 15, 'GND_PLANE');
if (!have.has('16:VCC3V3')) out.vcc = await make('VCC3V3', 16, 'VCC_PLANE');
await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
await eda.pcb_Document.save();
return out;
"""


def ensure_planes(session_id: str, box) -> dict:
    layers = _invoke(session_id, "return (await eda.pcb_Layer.getAllLayers()).filter(l=>l.type==='SIGNAL'&&l.layerStatus!==0).map(l=>l.id);")
    if 15 not in layers or 16 not in layers:
        _invoke(session_id, "await eda.pcb_Layer.setTheNumberOfCopperLayers(4); await eda.pcb_Document.save(); return true;")
    return _invoke(session_id, _PLANES % json.dumps(box), 240000)


def _power_stubs(pads, opts):
    """给 SMD 的电源/地焊盘加短线和过孔，连到内层平面。"""
    stubs, vias = [], []
    plane_nets = set(opts.get("plane_nets", ("GND", "VCC3V3")))
    others = [p for p in pads if p["net"] not in plane_nets]
    keepouts = opts.get("keepouts") or []
    for p in pads:
        if p["net"] not in plane_nets or p["th"]:
            continue
        w, h = p["w"], p["h"]
        cands = []
        for dx, dy in ((0, 1), (1, 0), (0, -1), (-1, 0), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            dist = opts.get("stub_distance", max(h, w) / 2 + 24)
            cands.append((p["x"] + dx * dist, p["y"] + dy * dist))
        chosen = None
        for cx, cy in cands:
            ok = True
            for ko in keepouts:
                x0, y0, x1, y1 = ko["box"]
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    ok = False
                    break
            if not ok:
                continue
            for o in others:
                if abs(o["x"] - cx) < o["w"] / 2 + 14 and abs(o["y"] - cy) < o["h"] / 2 + 14:
                    ok = False
                    break
            if ok:
                chosen = (cx, cy)
                break
        if chosen:
            vias.append({"net": p["net"], "x": round(chosen[0], 1), "y": round(chosen[1], 1), "hole": 12, "dia": 24})
            stubs.append({"net": p["net"], "layer": p["layer"] if p["layer"] in (1, 2) else LAYER_TOP,
                          "a": [round(p["x"], 3), round(p["y"], 3)],
                          "b": [round(chosen[0], 3), round(chosen[1], 3)],
                          "w": 20})
    return stubs, vias


def route_board(session_id: str, **opts) -> dict:
    cleared = None
    if opts.get("clear_existing"):
        cleared = _invoke(session_id, _CLEAR, 600000)
    board = board_box(session_id)
    if not board:
        raise RuntimeError("PCB 没有板框（BOARD_OUTLINE 层 11 的 Polyline），先画板框再布线")
    if opts.get("adjust_drc_rules", True):
        set_drc_clearance(session_id, float(opts.get("clearance", CLEAR)))
    opts.setdefault("box", board)
    ensure_planes(session_id, board)
    data = snapshot(session_id)
    # 晶振下方禁布：按 X1 的包围盒外扩
    keepouts = []
    for comp in data["components"]:
        if opts.get("crystal_designator", "X1") == comp["designator"]:
            bb = comp["bbox"]
            keepouts.append({"box": [bb["minX"] - 40, bb["minY"] - 40, bb["maxX"] + 40, bb["maxY"] + 40]})
    opts = dict(opts)
    opts.setdefault("keepouts", keepouts)
    opts.setdefault("plane_nets", ("VCC3V3",))
    segs, vias, stats, pads, box = _build_router(data, opts)
    stubs, pvias = _power_stubs(pads, opts)
    segs.extend(stubs)
    vias.extend(pvias)
    emitted = _emit(session_id, segs, vias, opts.get("chunk", 1200))
    pours = ensure_surface_pours(session_id, board)
    stitches = _stitch_vias(box, pads, segs)
    stitch_res = _emit(session_id, [], stitches, opts.get("chunk", 1200)) if stitches else {"created": 0}
    _rebuild(session_id)
    failed_nets = [n for n, s in stats.items() if not s["ok"]]
    return {"nets": len(stats), "segments": len(segs), "vias": len(vias) + len(stitches),
            "failed_nets": failed_nets, "emitted": emitted,
            "surface_pours": pours, "stitching_vias": stitch_res.get("created", 0), "box": box,
            "drc_clearance_mil": opts.get("clearance", CLEAR),
            "cleared": cleared}


# ---------------------------------------------------------------- 审计

def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _point_seg_dist(px, py, a, b):
    return _seg_dist(px, py, a, b)


def _seg_seg_dist(a1, a2, b1, b2):
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])
    d1 = cross(b1, b2, a1)
    d2 = cross(b1, b2, a2)
    d3 = cross(a1, a2, b1)
    d4 = cross(a1, a2, b2)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return 0.0
    return min(_seg_dist(a1[0], a1[1], b1, b2), _seg_dist(a2[0], a2[1], b1, b2),
               _seg_dist(b1[0], b1[1], a1, a2), _seg_dist(b2[0], b2[1], a1, a2))


def _net_islands(data, skip=("GND", "VCC3V3")):
    """按同网铜皮的几何接触算连通岛。返回 {net: 岛数}（仅统计有 >=2 个焊盘的网）。

    电源网靠内层平面连通，不走线段，直接跳过。
    """
    items_by_net = defaultdict(list)
    for comp in data["components"]:
        for p in comp["pads"]:
            net = p.get("net")
            if not net or net in skip:
                continue
            w, h = _shape_wh(p)
            layers = {1, 2} if p.get("hole") else {int(p.get("layer") or 1)}
            items_by_net[net].append({"kind": "pad", "layers": layers, "pt": (p["x"], p["y"]),
                                      "r": max(w, h) / 2.0, "designator": comp["designator"]})
    for l in data["lines"]:
        net = l.get("net")
        if not net or net in skip:
            continue
        items_by_net[net].append({"kind": "line", "layers": {int(l["layer"])},
                                  "seg": (tuple(l["a"]), tuple(l["b"])), "r": (l.get("w") or 8) / 2.0})
    for v in data["vias"]:
        net = v.get("net")
        if not net or net in skip:
            continue
        items_by_net[net].append({"kind": "via", "layers": {1, 2}, "pt": (v["x"], v["y"]), "r": 12.0})

    out = {}
    for net, items in items_by_net.items():
        pads = [(i, it) for i, it in enumerate(items) if it["kind"] == "pad"]
        if len(pads) < 2:
            continue
        parent = list(range(len(items)))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(x, y):
            rx, ry = find(x), find(y)
            if rx != ry:
                parent[ry] = rx

        def gap(a, b):
            if a["kind"] == "line" and b["kind"] == "line":
                d = _seg_seg_dist(a["seg"][0], a["seg"][1], b["seg"][0], b["seg"][1])
            elif a["kind"] == "line":
                d = _point_seg_dist(b["pt"][0], b["pt"][1], a["seg"][0], a["seg"][1])
            elif b["kind"] == "line":
                d = _point_seg_dist(a["pt"][0], a["pt"][1], b["seg"][0], b["seg"][1])
            else:
                d = _dist(a["pt"], b["pt"])
            return d - a["r"] - b["r"]

        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                if not (items[i]["layers"] & items[j]["layers"]):
                    continue
                if gap(items[i], items[j]) <= 1.0:
                    union(i, j)
        islands = len({find(i) for i, _ in pads})
        if islands > 1:
            out[net] = islands
    return out


def _pad_conflicts(data):
    """不同网络、可同层接触（含通孔）的焊盘重叠。返回 (a器件, a网, b器件, b网, 重叠面积)。"""
    items = []
    for comp in data["components"]:
        for p in comp["pads"]:
            if not p.get("net"):
                continue
            w, h = _shape_wh(p)
            items.append({"d": comp["designator"], "net": p["net"], "x": p["x"], "y": p["y"],
                          "w": w, "h": h, "layer": p.get("layer"), "hole": bool(p.get("hole"))})
    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            if a["d"] == b["d"] or a["net"] == b["net"]:
                continue
            if not (a["hole"] or b["hole"]) and a["layer"] != b["layer"]:
                continue
            ox = min(a["x"] + a["w"] / 2, b["x"] + b["w"] / 2) - max(a["x"] - a["w"] / 2, b["x"] - b["w"] / 2)
            oy = min(a["y"] + a["h"] / 2, b["y"] + b["h"] / 2) - max(a["y"] - a["h"] / 2, b["y"] - b["h"] / 2)
            if ox > 0 and oy > 0:
                out.append((a["d"], a["net"], b["d"], b["net"], round(ox * oy, 1)))
    return out


def _component_overlaps(data, min_overlap: float = DEEP_OVERLAP):
    """同层器件外框（含焊盘）在两轴上重叠都超过 min_overlap 的对。"""
    comps = data["components"]
    out = []
    for i in range(len(comps)):
        for j in range(i + 1, len(comps)):
            a, b = comps[i], comps[j]
            if a.get("layer") != b.get("layer"):
                continue
            ba, bb = a["bbox"], b["bbox"]
            ox = min(ba["maxX"], bb["maxX"]) - max(ba["minX"], bb["minX"])
            oy = min(ba["maxY"], bb["maxY"]) - max(ba["minY"], bb["minY"])
            if ox >= min_overlap and oy >= min_overlap:
                out.append((a["designator"], b["designator"], round(ox, 1), round(oy, 1)))
    return sorted(out, key=lambda t: -t[2] * t[3])


FROZEN_PARTS = ("U1", "X1", "U2", "SW1", "J1", "J2", "J3", "J4", "C9", "C10", "R4", "R5")
# 挪动上限：晶振负载电容必须贴着晶振，去耦电容不能离开 VDD 引脚太远
SHIFT_LIMIT = {"C9": 60.0, "C10": 60.0, "C1": 140.0, "C2": 140.0, "C3": 140.0, "C4": 140.0}


def _comp_state(data):
    """位号 -> {bbox, pads}，pads 带绝对坐标与网络。"""
    out = {}
    for c in data["components"]:
        pads = []
        for p in c["pads"]:
            if not p.get("net"):
                continue
            w, h = _shape_wh(p)
            pads.append({"net": p["net"], "x": p["x"], "y": p["y"], "w": w, "h": h,
                         "layer": p.get("layer"), "hole": bool(p.get("hole"))})
        out[c["designator"]] = {"bbox": dict(c["bbox"]), "pads": pads}
    return out


def _shift(state, dx, dy):
    bb = state["bbox"]
    return {
        "bbox": {"minX": bb["minX"] + dx, "minY": bb["minY"] + dy,
                 "maxX": bb["maxX"] + dx, "maxY": bb["maxY"] + dy},
        "pads": [dict(p, x=p["x"] + dx, y=p["y"] + dy) for p in state["pads"]],
    }


def _pads_short(a, b):
    for pa in a["pads"]:
        for pb in b["pads"]:
            if pa["net"] == pb["net"]:
                continue
            if not (pa["hole"] or pb["hole"]) and pa["layer"] != pb["layer"]:
                continue
            if (min(pa["x"] + pa["w"] / 2, pb["x"] + pb["w"] / 2)
                    - max(pa["x"] - pa["w"] / 2, pb["x"] - pb["w"] / 2) > 0
                    and min(pa["y"] + pa["h"] / 2, pb["y"] + pb["h"] / 2)
                    - max(pa["y"] - pa["h"] / 2, pb["y"] - pb["h"] / 2) > 0):
                return True
    return False


def _clash(a, b):
    ba, bb = a["bbox"], b["bbox"]
    ox = min(ba["maxX"], bb["maxX"]) - max(ba["minX"], bb["minX"])
    oy = min(ba["maxY"], bb["maxY"]) - max(ba["minY"], bb["minY"])
    if ox >= DEEP_OVERLAP and oy >= DEEP_OVERLAP:
        return True
    return _pads_short(a, b)


def _inside(state, box, margin):
    bb = state["bbox"]
    return (bb["minX"] >= box["minX"] + margin and bb["minY"] >= box["minY"] + margin
            and bb["maxX"] <= box["maxX"] - margin and bb["maxY"] <= box["maxY"] - margin)


def resolve_overlaps(session_id: str, margin: float = 30.0,
                     max_radius: float = 400.0, apply: bool = True) -> dict:
    """自动消解器件重叠：小件优先，沿最短方向挪到最近的无冲突空位。

    U1 / X1 / 连接器不动，晶振区外扩 60mil 当禁区。只算位置不改板，
    apply=True 时用 pcb_PrimitiveComponent.modify 一次性挪完并保存。
    """
    data = snapshot(session_id)
    box = board_box(session_id)
    if not box:
        raise RuntimeError("PCB 没有板框")
    states = _comp_state(data)
    designators = sorted(states)

    def area(d):
        bb = states[d]["bbox"]
        return (bb["maxX"] - bb["minX"]) * (bb["maxY"] - bb["minY"])

    movable = [d for d in designators if d not in FROZEN_PARTS]
    movable.sort(key=area)

    # 晶振区当禁区，扩张后参与判定
    obstacles = [d for d in designators if d not in movable]
    if "X1" in states:
        bb = states["X1"]["bbox"]
        states["__XTAL__"] = {"bbox": {"minX": bb["minX"] - 60, "minY": bb["minY"] - 60,
                                       "maxX": bb["maxX"] + 60, "maxY": bb["maxY"] + 60},
                              "pads": []}
        obstacles.append("__XTAL__")

    def conflict(d, cand):
        for other in designators:
            if other == d:
                continue
            if _clash(cand, states[other]):
                return True
        if "__XTAL__" in states and _clash(cand, states["__XTAL__"]):
            return True
        return False

    moves, unresolved = [], []
    for d in movable:
        if not conflict(d, states[d]):
            continue
        base = states[d]
        placed = None
        limit = min(SHIFT_LIMIT.get(d, max_radius), max_radius)
        r = 10.0
        while r <= limit and placed is None:
            for k in range(16):
                ang = 2 * math.pi * k / 16
                cand = _shift(base, r * math.cos(ang), r * math.sin(ang))
                dx = round(cand["bbox"]["minX"] - base["bbox"]["minX"], 1)
                dy = round(cand["bbox"]["minY"] - base["bbox"]["minY"], 1)
                if dx == 0 and dy == 0:
                    continue
                if not _inside(cand, box, margin):
                    continue
                if not conflict(d, cand):
                    placed = cand
                    moves.append({"designator": d, "_dx": dx, "_dy": dy})
                    break
            r += 10.0
        if placed is None:
            unresolved.append(d)
            continue
        states[d] = placed

    # 用器件中心坐标落盘：从 snapshot 里的原始中心加上位移
    center = {c["designator"]: (c["x"], c["y"]) for c in data["components"]}
    payload = []
    for m in moves:
        cx, cy = center[m["designator"]]
        payload.append({"designator": m["designator"],
                        "x": round(cx + m["_dx"], 1), "y": round(cy + m["_dy"], 1)})

    result = {"planned": payload, "unresolved": unresolved}
    if payload and apply:
        result["applied"] = move_components(session_id, payload)

    # 复核：重新读板子数冲突
    after = snapshot(session_id) if payload and apply else data
    result["remaining_shorts"] = len(_pad_conflicts(after))
    result["remaining_overlaps"] = len(_component_overlaps(after))
    result["conflicts_before"] = {"shorts": len(_pad_conflicts(data)),
                                  "overlaps": len(_component_overlaps(data))}
    return result


# ---------------------------------------------------------------- CA 布局

# 元胞自动机布局：整体重排。固定器件（主控/晶振/连接器/晶振电容/CC 电阻）当锚点，
# 其余器件在栅格上重新选址。两段式：
#   1. 全局选址：器件/器件组按大步长扫全部可行元胞，取势能最低处；
#   2. CA 松弛：按 grid_step 邻域逐单位扫过，只接受降势且可行的移动。
# 硬约束违反即判不可行，不靠惩罚项兜：出板框、进晶振禁区、外框重叠（留间隙）、
# 离开自身规则要求的锚点半径。软目标对齐 audit_board 的几何规则：
# 信号网 MST 长度、去耦电容贴 VCC 引脚、复位/BOOT 器件贴对应引脚、指示灯靠板边。
CA_STRIDE = 100.0          # 全局选址步长 mil
CA_GRID = 25.0             # CA 松弛元胞边长 mil
CA_ITERS = 12              # 松弛轮数上限
CA_PASSES = 2              # 全局选址扫几遍
CA_FINE = 10.0             # 第二遍锚定器件的细步长 mil
CA_EDGE = 60.0             # 板边留白 mil
CA_GAP = 10.0              # 器件外框最小间隙 mil
CA_CONNECTOR_GAP = 100.0   # 连接器相邻摆放的间距（插拔空间，约 2.5mm）
CA_DECOUPLE_RADIUS = 260.0  # 去耦电容焊盘到 VCC 引脚上限（audit 阈值 350）
CA_RESET_RADIUS = 300.0
CA_BOOT_RADIUS = 420.0
CA_LDO_RADIUS = 420.0
CA_LED_RADIUS = 700.0
CA_W_WIRE = 1.0
CA_W_ANCHOR = {"decouple": 0.40, "passive": 0.35, "reset": 0.15, "boot": 0.12, "ldo": 0.20, "led": 0.10}
CA_W_EDGE = 0.20
CA_LED_PAIRS = (("D1", "R6"), ("D2", "R7"))
# 通用角色识别：不写死 STM32 的网络名，按位号前缀 + 拓扑判定
CONNECTOR_PREFIXES = ("J", "CN", "P", "USB", "CON", "HDR", "XH", "SW")
_POWER_NET_RE = re.compile(r"^(?:VCC|VDD|VBUS|VIN|VOUT|PWR|3V3|5V|12V|24V|\+?\d+(?:\.\d+)?V)", re.I)
_GROUND_NET_RE = re.compile(r"^(?:A|D|P)?GND$", re.I)


def _is_power_net(net: str | None) -> bool:
    return bool(net and _POWER_NET_RE.match(net))


def _is_ground_net(net: str | None) -> bool:
    return bool(net and _GROUND_NET_RE.match(net))


def _designator_prefix(designator: str) -> str:
    m = re.match(r"^[A-Za-z]+", designator or "")
    return m.group(0).upper() if m else ""


def _ca_net_weight(net: str) -> float:
    """电源网不参与信号势（走平面），敏感网加权。"""
    if net in POWER:
        return 0.0
    if net in SENSITIVE:
        return 2.0
    return 1.0


def _ca_center(comp: dict) -> tuple[float, float]:
    bb = comp["bbox"]
    return (bb["minX"] + bb["maxX"]) / 2.0, (bb["minY"] + bb["maxY"]) / 2.0


def _ca_shift_comp(comp: dict, dx: float, dy: float) -> dict:
    bb = comp["bbox"]
    return {
        "designator": comp["designator"],
        "x": comp["x"] + dx,
        "y": comp["y"] + dy,
        "rotation": comp.get("rotation", 0),
        "layer": comp.get("layer", 1),
        "bbox": {"minX": bb["minX"] + dx, "minY": bb["minY"] + dy,
                 "maxX": bb["maxX"] + dx, "maxY": bb["maxY"] + dy},
        "pads": [dict(p, x=p["x"] + dx, y=p["y"] + dy) for p in comp.get("pads", [])],
    }


def _ca_overlap(a: dict, b: dict, margin: float = 0.0) -> float:
    ba, bb = a["bbox"], b["bbox"]
    ox = min(ba["maxX"], bb["maxX"]) - max(ba["minX"], bb["minX"]) + margin
    oy = min(ba["maxY"], bb["maxY"]) - max(ba["minY"], bb["minY"]) + margin
    if ox <= 0 or oy <= 0:
        return 0.0
    return ox * oy


def _ca_inside(comp: dict, box: dict, margin: float) -> bool:
    bb = comp["bbox"]
    return (bb["minX"] >= box["minX"] + margin and bb["minY"] >= box["minY"] + margin
            and bb["maxX"] <= box["maxX"] - margin and bb["maxY"] <= box["maxY"] - margin)


def _ca_span(points: list[tuple[float, float]]) -> float:
    """焊点集合的最小生成树长度，作为该网络的预计走线长度。"""
    if len(points) < 2:
        return 0.0
    rest = list(points)
    used = [rest.pop(0)]
    total = 0.0
    while rest:
        best = None
        for a in used:
            for b in rest:
                d = math.hypot(a[0] - b[0], a[1] - b[1])
                if best is None or d < best[0]:
                    best = (d, b)
        total += best[0]
        used.append(best[1])
        rest.remove(best[1])
    return total


def _ca_edge_dist(comp: dict, box: dict) -> float:
    bb = comp["bbox"]
    return min(bb["minX"] - box["minX"], box["maxX"] - bb["maxX"],
               bb["minY"] - box["minY"], box["maxY"] - bb["maxY"])


def _ca_is_decouple(comp: dict) -> bool:
    """去耦电容：C 位号、两脚、一端接电源网（非地）、一端接地。不写死网络名。"""
    if _designator_prefix(comp["designator"]) != "C":
        return False
    pads = comp.get("pads", [])
    if len(pads) != 2:
        return False
    nets = {p.get("net") for p in pads if p.get("net")}
    has_gnd = any(_is_ground_net(n) for n in nets)
    has_pwr = any(_is_power_net(n) and not _is_ground_net(n) for n in nets)
    return has_gnd and has_pwr


def _ca_anchor_dist(members: list[dict], anchors: list[tuple[float, float]],
                    net: str | None = None) -> float:
    best = None
    for m in members:
        for p in m.get("pads", []):
            if net and p.get("net") != net:
                continue
            for ax, ay in anchors:
                d = math.hypot(p["x"] - ax, p["y"] - ay)
                if best is None or d < best:
                    best = d
    return best if best is not None else float("inf")


def _ca_other_points(states: dict, exclude: set[str]) -> dict[str, list[tuple[float, float]]]:
    by_net = defaultdict(list)
    for d, c in states.items():
        if d in exclude:
            continue
        for p in c.get("pads", []):
            net = p.get("net")
            if net and _ca_net_weight(net) > 0:
                by_net[net].append((p["x"], p["y"]))
    return by_net


def _ca_wire_cost(members: list[dict], other_points: dict) -> float:
    nets = defaultdict(list)
    for m in members:
        for p in m.get("pads", []):
            net = p.get("net")
            if net and _ca_net_weight(net) > 0:
                nets[net].append((p["x"], p["y"]))
    return sum(_ca_net_weight(net) * _ca_span(pts + other_points.get(net, []))
               for net, pts in nets.items())


def _ca_feasible(members: list[dict], unit: dict, states: dict, exclude: set[str],
                 box: dict) -> bool:
    for m in members:
        if not _ca_inside(m, box, CA_EDGE):
            return False
        for d, other in states.items():
            if d in exclude:
                continue
            if _ca_overlap(m, other, CA_GAP) > 0:
                return False
    if unit.get("anchors"):
        if _ca_anchor_dist(members, unit["anchors"], unit.get("net")) > unit["radius"]:
            return False
    return True


def _ca_energy(members: list[dict], unit: dict, other_points: dict, box: dict) -> float:
    energy = _ca_wire_cost(members, other_points) * CA_W_WIRE
    if unit.get("anchors"):
        energy += _ca_anchor_dist(members, unit["anchors"], unit.get("net")) \
            * CA_W_ANCHOR.get(unit.get("kind"), 0.1)
    return energy


def _ca_pick_core(comps: dict) -> str:
    """核心 IC：非连接器里焊盘最多的器件，同数优先 U 前缀。"""
    best = None
    for d, c in comps.items():
        if _designator_prefix(d) in CONNECTOR_PREFIXES:
            continue
        score = (len(c.get("pads", [])), 1 if _designator_prefix(d) == "U" else 0)
        if best is None or score > best[0]:
            best = (score, d)
    return best[1] if best else ""


def _ca_recenter(states: dict, box: dict, core: str, connectors: list[str]) -> None:
    """固定件归位：连接器贴底边相邻成簇、水平居中；核心 IC 放在连接器带上方剩余区域的中点。

    importChanges 会把器件按原理图坐标抛到板上，直接把它们当锚点会把整块板
    拉歪，所以先归位再让可移动件围着它们排。
    连接器按插拔空间（CA_CONNECTOR_GAP）相邻摆放，不沿整条边撑开——撑开会
    在中间留下大片无法利用的空白（见专家知识「PCB布局-连接器与板框」）。
    """
    conns = sorted(d for d in connectors if d in states and d != core)
    conn_h = max((states[d]["bbox"]["maxY"] - states[d]["bbox"]["minY"] for d in conns), default=0.0)

    if core and core in states:
        c = states[core]
        mx, my = _ca_center(c)
        cx = (box["minX"] + box["maxX"]) / 2.0
        band_top = box["minY"] + CA_EDGE + conn_h + (CA_GAP if conns else 0.0)
        cy = (band_top + (box["maxY"] - CA_EDGE)) / 2.0
        cand = _ca_shift_comp(c, cx - mx, cy - my)
        others = [oc for od, oc in states.items() if od != core and od not in conns]
        if not (_ca_inside(cand, box, CA_EDGE)
                and all(_ca_overlap(cand, oc, CA_GAP) <= 0 for oc in others)):
            # 剩余区域放不下就退回板中心（至少别乱漂）
            cy = (box["minY"] + box["maxY"]) / 2.0
            cand = _ca_shift_comp(c, cx - mx, cy - my)
        if _ca_inside(cand, box, CA_EDGE):
            states[core] = cand

    if not conns:
        return
    widths = [states[d]["bbox"]["maxX"] - states[d]["bbox"]["minX"] for d in conns]
    inner = (box["maxX"] - box["minX"]) - 2 * CA_EDGE
    total = sum(widths)
    if total > inner:
        return
    gap = CA_CONNECTOR_GAP
    if len(conns) > 1 and total + gap * (len(conns) - 1) > inner:
        gap = max(CA_GAP, (inner - total) / (len(conns) - 1))
    cluster = total + gap * max(0, len(conns) - 1)
    x_cur = box["minX"] + CA_EDGE + max(0.0, (inner - cluster) / 2.0)
    y_edge = box["minY"] + CA_EDGE
    for d, w in zip(conns, widths):
        c = states[d]
        bb = c["bbox"]
        dx = (x_cur + w / 2.0) - (bb["minX"] + bb["maxX"]) / 2.0
        dy = y_edge - bb["minY"]
        cand = _ca_shift_comp(c, dx, dy)
        # 只和固定件（连接器/核心 IC）比重叠；可移动件之后由 CA 搜索重新摆放
        fixed = [oc for od, oc in states.items() if od != d and (od in conns or od == core)]
        ok = _ca_inside(cand, box, 0.0) and all(
            _ca_overlap(cand, oc, CA_GAP) <= 0 for oc in fixed)
        if ok:
            states[d] = cand
        x_cur += w + gap


def _ca_build_units(comps: dict, movable: list[str], core: str = "") -> list[dict]:
    """把可移动器件分成选址单位：去耦电容贴核心 IC 电源引脚，两脚无源件贴它服侍的引脚。"""
    def pads_of(designator, net=None):
        c = comps.get(designator)
        return [(p["x"], p["y"]) for p in (c or {}).get("pads", [])
                if net is None or p.get("net") == net]

    def nets_of(designator):
        return {p.get("net") for p in comps[designator].get("pads", []) if p.get("net")}

    units = []
    used = set()

    # 去耦电容：锚到核心 IC 同一电源网的引脚；核心 IC 没有该网就锚到其它器件的同网焊盘
    for d in movable:
        if d in used or not _ca_is_decouple(comps[d]):
            continue
        pwr = [n for n in sorted(nets_of(d)) if _is_power_net(n) and not _is_ground_net(n)]
        anchors, net = [], pwr[0] if pwr else None
        for n in pwr:
            anchors += pads_of(core, n) if core else []
        if not anchors:
            for n in pwr:
                for od in comps:
                    if od in (d, core):
                        continue
                    anchors += pads_of(od, n)
        if anchors:
            units.append({"members": [d], "anchors": anchors, "net": net,
                          "radius": CA_DECOUPLE_RADIUS, "kind": "decouple"})
            used.add(d)

    # 两脚无源件：锚到它和核心 IC 共用的信号网引脚，贴着引脚放
    for d in movable:
        if d in used:
            continue
        c = comps[d]
        if len(c.get("pads", [])) != 2:
            continue
        nets = sorted(n for n in nets_of(d) if n)
        anchors, net = [], None
        for n in nets:
            if _is_power_net(n):
                continue
            a = pads_of(core, n) if core else []
            if a:
                anchors += a
                net = n
                break
        if not anchors:
            continue
        units.append({"members": [d], "anchors": anchors, "net": net,
                      "radius": CA_RESET_RADIUS, "kind": "passive"})
        used.add(d)

    for d in movable:
        if d not in used:
            units.append({"members": [d], "anchors": None, "net": None,
                          "radius": None, "kind": "free"})
            used.add(d)

    units.sort(key=lambda u: (0 if u.get("anchors") else 1, u.get("radius") or 0))
    return units


def _ca_lattice(lo: float, hi: float, step: float) -> list[float]:
    out = []
    v = lo
    while v <= hi + 1e-6:
        out.append(round(v, 3))
        v += step
    return out


def _ca_translations(unit: dict, comps: dict, box: dict, step: float) -> list[tuple[float, float]]:
    members = [comps[d] for d in unit["members"]]
    cx, cy = _ca_center(members[0])
    if unit.get("anchors"):
        half = max(max(m["bbox"]["maxX"] - m["bbox"]["minX"],
                       m["bbox"]["maxY"] - m["bbox"]["minY"]) for m in members) / 2.0 + CA_GAP
        r = unit["radius"] + half
        xs, ys = [], []
        for ax, ay in unit["anchors"]:
            xs.extend(_ca_lattice(max(ax - r, box["minX"] + CA_EDGE),
                                  min(ax + r, box["maxX"] - CA_EDGE), step))
            ys.extend(_ca_lattice(max(ay - r, box["minY"] + CA_EDGE),
                                  min(ay + r, box["maxY"] - CA_EDGE), step))
        x_lo, x_hi = min(xs), max(xs)
        y_lo, y_hi = min(ys), max(ys)
    else:
        x_lo, x_hi = box["minX"] + CA_EDGE, box["maxX"] - CA_EDGE
        y_lo, y_hi = box["minY"] + CA_EDGE, box["maxY"] - CA_EDGE
    return [(tx - cx, ty - cy) for tx in _ca_lattice(x_lo, x_hi, step)
            for ty in _ca_lattice(y_lo, y_hi, step)]


def _ca_geometry_checks(states: dict, max_distance: float = 350.0) -> dict:
    """只算几何类审计规则，供重排前后对比；走线类规则不受器件位移影响。"""
    comps = list(states.values())

    def pads_of(net, designators=None):
        out = []
        for c in comps:
            if designators is not None and c["designator"] not in designators:
                continue
            for p in c.get("pads", []):
                if p.get("net") == net:
                    out.append((p, c["designator"]))
        return out

    def nearest(a, b):
        best = None
        for p, da in a:
            for q, db in b:
                if da == db:
                    continue
                d = math.hypot(p["x"] - q["x"], p["y"] - q["y"])
                if best is None or d < best[0]:
                    best = (d, da, db)
        return best

    rules = {}

    def put(name, ok, detail, value):
        rules[name] = {"ok": bool(ok), "detail": detail, "value": value}

    for net in ("OSC_IN", "OSC_OUT"):
        n = nearest(pads_of(net, {"U1"}), [(p, d) for p, d in pads_of(net) if d != "U1"])
        put(f"crystal_near_mcu:{net}", bool(n) and n[0] <= max_distance,
            f"{n[0]:.0f} mil" if n else "找不到 OSC 焊盘", round(n[0], 1) if n else None)

    core = _ca_pick_core(states)
    caps = {d for d in states if _designator_prefix(d) == "C"}
    pwr_nets = sorted({p.get("net") for p in states.get(core, {}).get("pads", [])
                       if _is_power_net(p.get("net")) and not _is_ground_net(p.get("net"))})
    for net in pwr_nets:
        vdd = pads_of(net, {core})
        cap_pads = pads_of(net, caps)
        if not cap_pads:
            put(f"decouple_vdd:{net}", False, f"没有接到 {net} 的电容", None)
            continue
        for i, (p, _) in enumerate(vdd):
            best = min(cap_pads, key=lambda t: math.hypot(p["x"] - t[0]["x"], p["y"] - t[0]["y"]))
            d = math.hypot(p["x"] - best[0]["x"], p["y"] - best[0]["y"])
            put(f"decouple_vdd:{net}", d <= max_distance,
                f"{core} 引脚 {p.get('number') or i} → {best[1]} {d:.0f} mil", round(d, 1))

    for net in ("CC1", "CC2"):
        usb = pads_of(net, {"J1"})
        res = [(p, d) for p, d in pads_of(net) if d.startswith("R") and d != "J1"]
        n = nearest(usb, res)
        if n:
            put(f"cc_resistor_near_usb:{net}", n[0] <= max_distance,
                f"J1/{n[1]} 距离 {n[0]:.0f} mil", round(n[0], 1))

    n = nearest(pads_of("NRST", {"U1"}), [(p, d) for p, d in pads_of("NRST") if d != "U1"])
    if n:
        put("reset_near_mcu", n[0] <= max_distance,
            f"U1 NRST → {n[2]} 距离 {n[0]:.0f} mil", round(n[0], 1))

    xs = [c["bbox"][k] for c in comps for k in ("minX", "maxX")]
    ys = [c["bbox"][k] for c in comps for k in ("minY", "maxY")]
    if xs and ys:
        bx = (min(xs), max(xs), min(ys), max(ys))
        for d in sorted(states):
            if _designator_prefix(d) not in CONNECTOR_PREFIXES:
                continue
            c = states[d]
            edge = min(c["bbox"]["minX"] - bx[0], c["bbox"]["minY"] - bx[2],
                       bx[1] - c["bbox"]["maxX"], bx[3] - c["bbox"]["maxY"])
            put(f"connector_at_edge:{d}", edge <= 250, f"距最外器件 {edge:.0f} mil", round(edge, 1))

    overlaps = _component_overlaps({"components": comps})
    put("component_overlap", not overlaps,
        "无重叠" if not overlaps else f"{len(overlaps)} 对重叠：{overlaps[:6]}", len(overlaps))
    shorts = _pad_conflicts({"components": comps})
    put("pad_short", not shorts,
        "无异网焊盘短路" if not shorts else f"{len(shorts)} 对短路", len(shorts))

    passed = sum(1 for r in rules.values() if r["ok"])
    return {"passed": passed, "total": len(rules), "rules": rules}


def ca_place(session_id: str, grid_step: float = CA_GRID, iterations: int = CA_ITERS,
             stride: float = CA_STRIDE, apply: bool = True) -> dict:
    """元胞自动机布局：整体重排。

    固定器件当锚点，其余器件/器件组先在 stride 栅格上全局选址，再用 grid_step
    邻域逐单位松弛（只接受降势且可行的移动）。违反硬约束的候选位置直接丢弃，
    不靠惩罚项。落盘后旧走线不会跟着动，需要重跑 pcb_route。
    """
    data = snapshot(session_id)
    box = board_box(session_id)
    if not box:
        raise RuntimeError("PCB 没有板框")
    comps = {c["designator"]: c for c in data["components"]}
    designators = sorted(comps)
    movable = [d for d in designators if d not in FROZEN_PARTS]
    original = {d: _ca_shift_comp(comps[d], 0.0, 0.0) for d in designators}
    states = {d: _ca_shift_comp(comps[d], 0.0, 0.0) for d in designators}
    core = _ca_pick_core(comps)
    connectors = [d for d in designators if _designator_prefix(d) in CONNECTOR_PREFIXES]
    _ca_recenter(states, box, core, connectors)
    units = _ca_build_units(states, movable, core)

    # 全局选址扫两遍：第一遍可能被尚未挪走的器件挡住，第二遍按最终位置重扫
    placements = []
    for pass_idx in range(CA_PASSES):
        for unit in units:
            ds = set(unit["members"])
            current = [states[d] for d in ds]
            other_points = _ca_other_points(states, ds)
            ref = unit["members"][0]
            best_dxy = (states[ref]["x"] - comps[ref]["x"], states[ref]["y"] - comps[ref]["y"])
            best_e = None
            if _ca_feasible(current, unit, states, ds, box):
                best_e = _ca_energy(current, unit, other_points, box)
            if unit.get("anchors"):
                step = CA_FINE if pass_idx else grid_step
            else:
                step = stride
            for dx, dy in _ca_translations(unit, comps, box, step):
                members = [_ca_shift_comp(comps[d], dx, dy) for d in ds]
                if not _ca_feasible(members, unit, states, ds, box):
                    continue
                e = _ca_energy(members, unit, other_points, box)
                if best_e is None or e < best_e - 1e-9:
                    best_e = e
                    best_dxy = (dx, dy)
            for d in ds:
                states[d] = _ca_shift_comp(comps[d], best_dxy[0], best_dxy[1])

    for unit in units:
        ref = unit["members"][0]
        placements.append({"members": sorted(unit["members"]), "kind": unit["kind"],
                           "dx": round(states[ref]["x"] - comps[ref]["x"], 1),
                           "dy": round(states[ref]["y"] - comps[ref]["y"], 1)})

    history = []
    for it in range(iterations):
        moved = 0
        for unit in units:
            ds = set(unit["members"])
            current = [states[d] for d in ds]
            if not _ca_feasible(current, unit, states, ds, box):
                continue
            other_points = _ca_other_points(states, ds)
            cur_e = _ca_energy(current, unit, other_points, box)
            ref = unit["members"][0]
            base_dx = states[ref]["x"] - comps[ref]["x"]
            base_dy = states[ref]["y"] - comps[ref]["y"]
            best = None
            for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                dx = base_dx + di * grid_step
                dy = base_dy + dj * grid_step
                members = [_ca_shift_comp(comps[d], dx, dy) for d in ds]
                if not _ca_feasible(members, unit, states, ds, box):
                    continue
                e = _ca_energy(members, unit, other_points, box)
                if e < cur_e - 1e-9 and (best is None or e < best[0]):
                    best = (e, dx, dy)
            if best:
                for d in ds:
                    states[d] = _ca_shift_comp(comps[d], best[1], best[2])
                moved += 1
        history.append({"iter": it, "moved": moved})
        if moved == 0:
            break

    payload = []
    for d in designators:
        s = states[d]
        if abs(s["x"] - comps[d]["x"]) > 0.5 or abs(s["y"] - comps[d]["y"]) > 0.5:
            payload.append({"designator": d, "x": round(s["x"], 1), "y": round(s["y"], 1)})

    result = {
        "planned": payload,
        "units": placements,
        "iterations": len(history),
        "history": history[-5:],
        "grid_step": grid_step,
        "checks": {
            "baseline": _ca_geometry_checks(original),
            "planned": _ca_geometry_checks(states),
        },
    }
    if payload and apply:
        result["applied"] = move_components(session_id, payload)
    after = snapshot(session_id) if payload and apply else data
    result["remaining_shorts"] = len(_pad_conflicts(after))
    result["remaining_overlaps"] = len(_component_overlaps(after))
    result["conflicts_before"] = {"shorts": len(_pad_conflicts(data)),
                                  "overlaps": len(_component_overlaps(data))}
    return result


def audit_board(session_id: str, max_distance: float = 350.0) -> dict:
    """按 layout 规范的可量化条目审计当前 PCB。"""
    data = snapshot(session_id)
    comps = {c["designator"]: c for c in data["components"]}
    pads = [(p, c["designator"]) for c in data["components"] for p in c["pads"] if p.get("net")]

    def pads_of(net, designators=None):
        out = []
        for p, d in pads:
            if p["net"] != net:
                continue
            if designators and d not in designators:
                continue
            out.append((p, d))
        return out

    def nearest(a_list, b_list):
        best = None
        for a, da in a_list:
            for b, db in b_list:
                if da == db:
                    continue
                d = _dist((a["x"], a["y"]), (b["x"], b["y"]))
                if best is None or d < best[0]:
                    best = (d, da, db)
        return best

    results = []

    def add(rule, ok, detail, value=None):
        results.append({"rule": rule, "ok": bool(ok), "detail": detail, "value": value})

    # 1 晶振贴 MCU OSC 引脚
    for net in ("OSC_IN", "OSC_OUT"):
        mcu = pads_of(net, {"U1"})
        other = [(p, d) for p, d in pads_of(net) if d != "U1"]
        n = nearest(mcu, other)
        if n:
            add(f"crystal_near_mcu:{net}", n[0] <= max_distance,
                f"{n[1]}/{n[2]} 距离 {n[0]:.0f} mil（上限 {max_distance:.0f}）", round(n[0], 1))
        else:
            add(f"crystal_near_mcu:{net}", False, "找不到 OSC 网络焊盘")

    # 2 去耦贴核心 IC 的每个电源引脚（电源网按名称模式识别，不写死 VCC3V3）
    core = _ca_pick_core(comps)
    caps = [d for d in comps if _designator_prefix(d) == "C"]
    pwr_nets = sorted({p.get("net") for p in comps.get(core, {}).get("pads", [])
                       if _is_power_net(p.get("net")) and not _is_ground_net(p.get("net"))})
    for net in pwr_nets:
        vdd = pads_of(net, {core})
        others = [(q, cd) for q, cd in pads_of(net, caps)]
        if not others:
            add(f"decouple_vdd:{net}", False, f"没有接到 {net} 的电容")
            continue
        for p, d in vdd:
            best = min(others, key=lambda t: _dist((p["x"], p["y"]), (t[0]["x"], t[0]["y"])))
            dist = _dist((p["x"], p["y"]), (best[0]["x"], best[0]["y"]))
            add(f"decouple_vdd:{net}", dist <= max_distance,
                f"{core} 引脚 {p.get('number')} 到最近电容 {best[1]} 距离 {dist:.0f} mil", round(dist, 1))

    # 3 CC 下拉贴 USB-C
    for net in ("CC1", "CC2"):
        usb = pads_of(net, {"J1"})
        res = [(p, d) for p, d in pads_of(net) if d.startswith("R")]
        n = nearest(usb, res)
        if n:
            add(f"cc_resistor_near_usb:{net}", n[0] <= max_distance,
                f"J1/{n[2]} 距离 {n[0]:.0f} mil", round(n[0], 1))

    # 4 NRST 器件靠近引脚
    mcu = pads_of("NRST", {"U1"})
    rest = [(p, d) for p, d in pads_of("NRST") if d != "U1"]
    n = nearest(mcu, rest)
    if n:
        add("reset_near_mcu", n[0] <= max_distance,
            f"U1 NRST 到 {n[2]} 距离 {n[0]:.0f} mil", round(n[0], 1))

    # 5 电源线宽：默认 >= 1mm，焊盘间距 < 60mil 的网（USB-C 25mil）按 0.5mm 要求
    power_lines = [l for l in data["lines"] if l["net"] in POWER]
    if power_lines:
        pitch_cache = {}

        def min_pitch(net):
            if net not in pitch_cache:
                pts = [(p["x"], p["y"]) for comp in data["components"] for p in comp["pads"] if p.get("net") == net]
                pitch_cache[net] = (
                    min((_dist(pts[i], pts[j]) for i in range(len(pts)) for j in range(i + 1, len(pts))), default=None)
                    if len(pts) > 1 else None
                )
            return pitch_cache[net]

        via_pts = defaultdict(list)
        for v in data["vias"]:
            via_pts[v.get("net")].append((v["x"], v["y"]))

        def is_fanout(line):
            """焊盘到过孔的引出短线：QFP 25mil 间距下只能细，不按主干线宽判。"""
            for end in (line["a"], line["b"]):
                if any(_dist(end, pt) <= 1.5 for pt in via_pts.get(line["net"], ())):
                    return True
            return False

        violations = []
        for l in power_lines:
            if is_fanout(l):
                continue
            pitch = min_pitch(l["net"])
            target = 19.68 if (pitch is not None and pitch < 60) else 39.37
            if (l["w"] or 0) < target - 0.1:
                violations.append(l["net"])
        mains = [l for l in power_lines if not is_fanout(l)]
        minw = min((l["w"] for l in mains), default=0)
        note = "" if not violations else f"，线宽不足 {sorted(set(violations))}"
        add("power_trace_width", not violations,
            f"主干最窄 {minw:.1f} mil（引出短线 {len(power_lines) - len(mains)} 条不计）{note}",
            round(minw, 2))
    else:
        pours = {p["net"] for p in data["pours"]}
        add("power_by_plane", {"GND", "VCC3V3"} <= pours, "电源靠内层平面，无电源走线")

    # 6 双面/内层铺地
    gnd_layers = {p["layer"] for p in data["pours"] if p["net"] == "GND"}
    add("ground_pour", len(gnd_layers) >= 1, f"GND 铺铜层 {sorted(gnd_layers)}")
    add("ground_pour_both_sides", {1, 2} <= gnd_layers, f"顶层/底层铺地 {sorted(gnd_layers & {1, 2})}")

    # 7 缝合过孔
    gnd_vias = [v for v in data["vias"] if v["net"] == "GND"]
    add("stitching_vias", len(gnd_vias) >= 8, f"GND 缝合过孔 {len(gnd_vias)} 个", len(gnd_vias))

    # 8 45 度规则：0/45/90 度，焊盘引出线（<=6mil，栅格贴合）不计
    bad = []
    for l in data["lines"]:
        dx = l["b"][0] - l["a"][0]
        dy = l["b"][1] - l["a"][1]
        if math.hypot(dx, dy) <= 6.0:
            continue
        ang = math.degrees(math.atan2(abs(dy), abs(dx)))
        if min(abs(ang - a) for a in (0, 45, 90)) > 1.0:
            bad.append(l["net"])
    extra = "" if not bad else f"（{sorted(set(bad))[:6]}）"
    add("routing_45deg", not bad, f"非 0/45/90 度线段 {len(bad)} 条{extra}", len(bad))

    # 9 晶振禁布区：晶振自己的网和地不算违规
    x1 = comps.get("X1")
    if x1:
        bb = x1["bbox"]
        own = {p.get("net") for p in x1.get("pads", []) if p.get("net")} | {"GND"}
        inside = []
        for l in data["lines"]:
            if l["net"] in own:
                continue
            for x, y in (l["a"], l["b"]):
                if bb["minX"] - 40 <= x <= bb["maxX"] + 40 and bb["minY"] - 40 <= y <= bb["maxY"] + 40:
                    inside.append(l["net"])
                    break
        add("crystal_keepout", not inside, f"晶振区非地走线 {sorted(set(inside))}")

    # 10 连接器靠板边
    xs = [c["bbox"][i] for c in data["components"] for i in ("minX", "maxX")]
    ys = [c["bbox"][i] for c in data["components"] for i in ("minY", "maxY")]
    if xs and ys:
        bx = (min(xs), max(xs), min(ys), max(ys))
        for d in sorted(comps):
            if _designator_prefix(d) not in CONNECTOR_PREFIXES:
                continue
            c = comps[d]
            edge = min(c["bbox"]["minX"] - bx[0], c["bbox"]["minY"] - bx[2],
                       bx[1] - c["bbox"]["maxX"], bx[3] - c["bbox"]["maxY"])
            add(f"connector_at_edge:{d}", edge <= 250, f"距最外器件包围盒 {edge:.0f} mil", round(edge, 1))

    # 11 布线完整性：同网焊盘必须连到同一个铜岛（电源网走平面，跳过）
    islands = _net_islands(data)
    if islands:
        listed = sorted(islands.items())
        head = "，".join(f"{n}（{k} 岛）" for n, k in listed[:8])
        more = f" 等 {len(listed)} 个" if len(listed) > 8 else ""
        add("routing_complete", False, f"未布通：{head}{more}", len(listed))
    else:
        add("routing_complete", True, "所有信号网已连通")

    # 12 异网焊盘短路（摆放错了，不是布线问题）
    shorts = _pad_conflicts(data)
    if shorts:
        head = "，".join(f"{a}.{na}×{b}.{nb}" for a, na, b, nb, _ in shorts[:6])
        add("pad_short", False, f"{len(shorts)} 处异网焊盘重叠：{head}", len(shorts))
    else:
        add("pad_short", True, "没有异网焊盘重叠")

    # 13 器件干涉（同层外框重叠）
    overlaps = _component_overlaps(data)
    if overlaps:
        head = "，".join(f"{a}/{b} {ox:.0f}×{oy:.0f}mil" for a, b, ox, oy in overlaps[:6])
        add("component_overlap", False, f"{len(overlaps)} 对器件外框重叠：{head}", len(overlaps))
    else:
        add("component_overlap", True, "器件外框没有重叠")

    passed = sum(1 for r in results if r["ok"])
    return {"passed": passed, "total": len(results), "rules": results}

# ---------------------------------------------------------------- 布局度量与三阶段检查

_MIL_TO_MM = 0.0254

_DRC_JS = r"""
const res = await eda.pcb_Drc.check(true, false, true);
const items = [];
function walk(nodes) {
  for (const n of (nodes || [])) {
    if (Array.isArray(n.list) && n.list.length) { walk(n.list); continue; }
    const exp = n.explanation;
    const msg = exp ? (typeof exp === 'string' ? exp : (exp.str || '')) : (n.name || '');
    if (!n.name && !msg && !n.ruleName) continue;
    items.push({ rule: n.ruleName || n.errorType || n.name || '',
                 type: n.errorType || '', message: msg });
  }
}
walk(Array.isArray(res) ? res : []);
return { passed: items.length === 0, count: items.length, items: items.slice(0, %d) };
"""


def _empty_space(box: dict, comps: list[dict], cell: float = 25.0) -> dict | None:
    """按 cell 划格：空白面积占比 + 最大空矩形（直方图法，比连通区更能反映“大片空白”）。"""
    bw = box["maxX"] - box["minX"]
    bh = box["maxY"] - box["minY"]
    cols = max(1, int(math.ceil(bw / cell)))
    rows = max(1, int(math.ceil(bh / cell)))
    if cols * rows > 120000:
        return None
    occ = [[False] * cols for _ in range(rows)]
    for c in comps:
        bb = c["bbox"]
        r0 = max(0, int((bb["minY"] - box["minY"]) // cell))
        r1 = min(rows - 1, int((bb["maxY"] - box["minY"]) // cell))
        c0 = max(0, int((bb["minX"] - box["minX"]) // cell))
        c1 = min(cols - 1, int((bb["maxX"] - box["minX"]) // cell))
        for r in range(r0, r1 + 1):
            y = box["minY"] + (r + 0.5) * cell
            if not (bb["minY"] <= y <= bb["maxY"]):
                continue
            for cc in range(c0, c1 + 1):
                x = box["minX"] + (cc + 0.5) * cell
                if bb["minX"] <= x <= bb["maxX"]:
                    occ[r][cc] = True
    total_empty = sum(1 for row in occ for v in row if not v)
    heights = [0] * cols
    best_area = 0
    best = None
    for r in range(rows):
        for c in range(cols):
            heights[c] = heights[c] + 1 if not occ[r][c] else 0
        stack = []
        for c in range(cols + 1):
            h = heights[c] if c < cols else 0
            start_c = c
            while stack and stack[-1][1] > h:
                idx, hh = stack.pop()
                area = hh * (c - idx)
                if area > best_area:
                    best_area = area
                    best = (idx, c - 1, r - hh + 1, r)
                start_c = idx
            if not stack or stack[-1][1] < h:
                stack.append((start_c, h))
    largest = None
    if best is not None:
        c0, c1, r0, r1 = best
        largest = {
            "area_ratio": round(best_area / (rows * cols), 3),
            "size_mil": [round((c1 - c0 + 1) * cell, 1), round((r1 - r0 + 1) * cell, 1)],
            "bbox": {
                "minX": round(min(box["minX"] + c0 * cell, box["maxX"]), 1),
                "maxX": round(min(box["minX"] + (c1 + 1) * cell, box["maxX"]), 1),
                "minY": round(min(box["minY"] + r0 * cell, box["maxY"]), 1),
                "maxY": round(min(box["minY"] + (r1 + 1) * cell, box["maxY"]), 1),
            },
        }
    return {"cell_mil": cell,
            "empty_ratio": round(total_empty / (rows * cols), 3) if rows * cols else None,
            "largest_rect": largest}


def layout_metrics(session_id: str) -> dict:
    """布局几何度量：板框、器件包络、板边余量、利用率、最大空白区、连接器间距、去耦距离。

    只给数值，判对错交给调用方（LLM + 专家知识），不在这里写阈值。
    """
    data = snapshot(session_id)
    box = board_box(session_id)
    comps = data["components"]
    out: dict = {"components": len(comps)}
    if not box:
        out["board"] = None
        out["note"] = "没有板框"
        return out
    bw = box["maxX"] - box["minX"]
    bh = box["maxY"] - box["minY"]
    out["board"] = {
        "minX": box["minX"], "minY": box["minY"], "maxX": box["maxX"], "maxY": box["maxY"],
        "size_mil": [round(bw, 1), round(bh, 1)],
        "size_mm": [round(bw * _MIL_TO_MM, 1), round(bh * _MIL_TO_MM, 1)],
    }
    if not comps:
        out["note"] = "板上没有器件"
        return out
    xs = [c["bbox"][k] for c in comps for k in ("minX", "maxX")]
    ys = [c["bbox"][k] for c in comps for k in ("minY", "maxY")]
    env = {"minX": min(xs), "maxX": max(xs), "minY": min(ys), "maxY": max(ys)}
    comp_area = sum((c["bbox"]["maxX"] - c["bbox"]["minX"]) * (c["bbox"]["maxY"] - c["bbox"]["minY"])
                    for c in comps)
    out["envelope"] = {
        "size_mil": [round(env["maxX"] - env["minX"], 1), round(env["maxY"] - env["minY"], 1)],
        "margins_to_board_mil": {
            "left": round(env["minX"] - box["minX"], 1),
            "right": round(box["maxX"] - env["maxX"], 1),
            "top": round(box["maxY"] - env["maxY"], 1),
            "bottom": round(env["minY"] - box["minY"], 1),
        },
        "utilization": round(comp_area / (bw * bh), 3) if bw * bh > 0 else None,
    }
    out["empty"] = _empty_space(box, comps)

    connectors = []
    for c in sorted(comps, key=lambda x: x["designator"]):
        d = c["designator"]
        if _designator_prefix(d) not in CONNECTOR_PREFIXES:
            continue
        bb = c["bbox"]
        connectors.append({
            "designator": d,
            "center": [round((bb["minX"] + bb["maxX"]) / 2, 1), round((bb["minY"] + bb["maxY"]) / 2, 1)],
            "size_mil": [round(bb["maxX"] - bb["minX"], 1), round(bb["maxY"] - bb["minY"], 1)],
            "edge_distance": round(min(bb["minX"] - box["minX"], box["maxX"] - bb["maxX"],
                                       bb["minY"] - box["minY"], box["maxY"] - bb["maxY"]), 1),
            "bbox": bb,
        })
    ordered = sorted(connectors, key=lambda t: t["bbox"]["minX"])
    for i in range(len(ordered) - 1):
        a, b = ordered[i], ordered[i + 1]
        a["gap_to_next_mil"] = round(max(0.0, b["bbox"]["minX"] - a["bbox"]["maxX"]), 1)
        a["next"] = b["designator"]
    for c in connectors:
        c.pop("bbox", None)
    out["connectors"] = connectors

    by_d = {c["designator"]: c for c in comps}
    core = _ca_pick_core(by_d)
    decoupling = []
    for c in comps:
        if not _ca_is_decouple(c):
            continue
        pwr = sorted({p.get("net") for p in c["pads"]
                      if p.get("net") and _is_power_net(p["net"]) and not _is_ground_net(p["net"])})
        best = None
        for n in pwr:
            for p in (by_d.get(core, {}).get("pads") or []):
                if p.get("net") != n:
                    continue
                for q in c["pads"]:
                    if q.get("net") != n:
                        continue
                    dist = math.hypot(p["x"] - q["x"], p["y"] - q["y"])
                    if best is None or dist < best[0]:
                        best = (dist, n, p.get("number"))
        if best:
            decoupling.append({"cap": c["designator"], "net": best[1], "core": core,
                               "pin": best[2], "distance_mil": round(best[0], 1)})
    out["decoupling"] = decoupling
    return out


def _drc_summary(session_id: str, limit: int = 30) -> dict:
    try:
        return _invoke(session_id, _DRC_JS % int(limit), 180000)
    except Exception as exc:
        return {"passed": None, "count": None, "error": str(exc)}


def recall_expert_notes(query: str = "", top_k: int = 6) -> list[dict]:
    """从链图 expert 维度召回专家知识（标题 + 摘要 + 源文件路径）。"""
    try:
        from cortexia_chain import ChainGraph
        from cortexia_note_search import rule_query_tokens, rule_content_tokens

        cg = ChainGraph()
        out: list[dict] = []
        seen: set[str] = set()
        keywords = rule_query_tokens(query) if query else []
        if keywords:
            for r in cg.recall(
                keywords, top_k=top_k, min_confidence=0.30, dimensions=["expert"],
                include_explicit_only=False, content_keywords=rule_content_tokens(query),
                query_text="", diffuse=False,
            ):
                t = r["tail"]
                if t.id in seen:
                    continue
                seen.add(t.id)
                out.append({"title": t.title, "summary": t.summary,
                            "source_path": t.source_path})
        # 专家笔记总量很小：召回不足时补齐其余专家链尾，别让模型拿不到规则
        expert_hids = {hid for hid, h in cg.heads.items()
                       if getattr(h, "dimension", "") == "expert"}
        for tid, hids in getattr(cg, "tail_heads", {}).items():
            if not (hids & expert_hids) or tid in seen:
                continue
            t = cg.tails.get(tid)
            if not t or not t.is_note:
                continue
            seen.add(tid)
            out.append({"title": t.title, "summary": t.summary,
                        "source_path": t.source_path})
        return out[:top_k + 4]
    except Exception:
        return []


_STAGE_QUERY = {
    "before": "PCB布局 布局原则 功能分区 板框 电源流向 连接器 排针 去耦电容",
    "during": "PCB布局 器件摆放 去耦电容 连接器 板框 空白区 反馈 功率环路 DC-DC",
    "after": "PCB布局 检查 布局检查 走线 电源走线 散热 铺铜",
}

_PRE_ROUTE_SKIP = ("routing_complete", "routing_45deg", "power_by_plane",
                   "ground_pour", "ground_pour_both_sides", "stitching_vias")


def review_board(session_id: str, stage: str = "during", query: str = "") -> dict:
    """布局前/中/后检查材料：几何度量 + 规范审计 + 专家知识条目。

    不直接下结论——把数字和规则一起交回给模型判断。stage:
      before  = 原理图同步后、摆放前：定分区/流向/板框
      during  = 摆放后、布线前：看重叠、去耦距离、连接器位置、空白区
      after   = 布线后、投板前：加上 DRC 和走线类规则
    """
    stage = stage if stage in ("before", "during", "after") else "during"
    out: dict = {"stage": stage}
    try:
        out["metrics"] = layout_metrics(session_id)
    except Exception as exc:
        out["metrics"] = {"error": str(exc)}
    try:
        audit = audit_board(session_id)
        rules = audit.get("rules") or []
        if stage in ("before", "during"):
            rules = [r for r in rules if r.get("rule") not in _PRE_ROUTE_SKIP
                     and not str(r.get("rule", "")).startswith("routing_")]
        out["audit"] = {
            "passed": sum(1 for r in rules if r.get("ok")),
            "total": len(rules),
            "failed": [{"rule": r.get("rule"), "detail": r.get("detail")}
                       for r in rules if not r.get("ok")],
        }
    except Exception as exc:
        out["audit"] = {"error": str(exc)}
    if stage == "after":
        out["drc"] = _drc_summary(session_id)
    q = " ".join(x for x in (_STAGE_QUERY.get(stage, ""), query) if x)
    out["knowledge"] = recall_expert_notes(q)
    return out
