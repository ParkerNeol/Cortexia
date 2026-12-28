"""PCB 布线器与基本规则审计。

给 Cortexia 的 eda 插件和 CLI 共用：
- route_board(): 读当前 PCB 的焊盘，用栅格 A* 自己布线，写回走线与过孔。
  不用编辑器自带的自动布线（用户已明确不要）。
- audit_board(): 基本规则审计（丝印、过孔压盘、电感禁布区、器件重叠、
  焊盘短路、信号连通），规则说明见 skills/hardware-design/SKILL.md。

坐标单位 mil。EDA 侧只通过 lceda-pro CLI 调用，不依赖前端。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import math
import os
import re
import subprocess
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path

DEFAULT_EXE = r"D:\software\嘉立创EDA\lceda-pro\lceda-pro.exe"

# 布线参数（默认两层，布不通才升四层，JLC 工艺）
GRID = 5.0          # 栅格 5 mil
CLEAR = 4.0         # 通用间距 4 mil
SENS_CLEAR = 10.0   # 时钟/SWD 按 3W 放宽
TRACK = 8.0         # 信号线宽
WIDE = {"GND": 40.0, "VCC3V3": 40.0, "VBUS5V": 20.0}  # >=1mm
POWER_TRACE = 24.0  # 未在 WIDE 里列出的电源网表层直连线宽（20~40mil）
SENSITIVE = {"OSC_IN", "OSC_OUT", "SWDIO", "SWCLK"}
POWER = ("GND", "VCC3V3", "VBUS5V")
INDUCTOR_PREFIXES = ("L", "FB")
SILK_TOP, SILK_BOTTOM = 3, 4
# 位号文字离所属器件外框的最大允许间距（mil）
DESIGNATOR_MAX_GAP = 60.0
# 位号丝印字号自适应：放不下时逐级缩小，最小字号（mil）
DESIGNATOR_MIN_FONT = 12.0
DESIGNATOR_FONT_SCALES = (1.0, 0.85, 0.72, 0.6, 0.5, 0.42, 0.35, 0.3)
# 需要加脚位网络名丝印的连接器位号前缀
PIN_LABEL_PREFIXES = ("J", "CN", "P", "USB", "CON", "HDR", "XH")
PIN_LABEL_MAX_DIST = 80.0
PIN_LABEL_FONT = 25.0
# 路由模块版本号：插件热重载时靠它判断后端进程里缓存的旧模块要不要 reload
_ROUTER_REV = 5
try:
    _LOADED_MTIME = Path(__file__).stat().st_mtime
except OSError:
    _LOADED_MTIME = None
MULTI_LAYER = 12
# EPCB_PrimitiveRegionRuleType：禁止布线 / 禁止铺铜（禁止区域）
KEEPOUT_NO_WIRES, KEEPOUT_NO_FILLS, KEEPOUT_NO_POURS = 5, 6, 7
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


_TASK_ID: contextvars.ContextVar[str] = contextvars.ContextVar("pcb_router_task_id", default="")


@contextlib.contextmanager
def _task_scope(task_id: str | None):
    token = _TASK_ID.set(str(task_id or ""))
    try:
        yield
    finally:
        _TASK_ID.reset(token)


def _abort_check(task_id: str | None = None) -> None:
    """当前任务被取消/Esc 中止时抛 cortexia_abort.Aborted。"""
    try:
        import cortexia_abort
    except Exception:
        return
    tid = task_id if task_id is not None else _TASK_ID.get()
    cortexia_abort.check(tid or None)


def _invoke(session_id: str, code: str, timeout_ms: int = 60000) -> dict:
    _abort_check()
    code = _ACTIVATE_PRELUDE + "\n" + code
    try:
        import cortexia_eda_mcp as _mcp
    except Exception:  # noqa: BLE001
        _mcp = None
    if _mcp is not None:
        try:
            return _mcp.invoke_code(session_id, code, timeout_ms)
        except Exception as _exc:  # noqa: BLE001
            if _exc.__class__.__name__ != "McpDown":
                raise
            # 常驻 MCP 不可达 -> 回退 spawn
    exe = _exe()
    if not Path(exe).is_file():
        raise RuntimeError(f"找不到 lceda-pro: {exe}")
    fd, tmp_path = tempfile.mkstemp(suffix=".js", prefix="cortexia_eda_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(code)
        proc = subprocess.Popen(
            [exe, "invoke", "--session", session_id, "--code-file", tmp_path,
             "--timeout", str(timeout_ms)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.time() + timeout_ms / 1000.0 + 30.0
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                try:
                    _abort_check()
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
                if time.time() > deadline:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.communicate(timeout=5)
                    except Exception:
                        pass
                    raise RuntimeError(f"lceda-pro 调用超时（{timeout_ms} ms）")
        raw = out.decode("utf-8", "replace").strip()
        stderr = err.decode("utf-8", "replace").strip()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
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
        raise RuntimeError(f"lceda-pro 返回非 JSON: {(raw or stderr)[:400]}")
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
  const rot = c.getState_Rotation();
  const pads = [];
  for (const p of pins) {
    // getState_Pad() 给的是未旋转的焊盘尺寸；旋转后的真实外框只能从画布 bbox 取
    let pbb = null;
    try { pbb = await eda.pcb_Primitive.getPrimitivesBBox([p.getState_PrimitiveId()]); } catch (e) {}
    pads.push({ id: p.getState_PrimitiveId(), number: p.getState_PadNumber(), net: p.getState_Net(),
      x: p.getState_X(), y: p.getState_Y(), layer: p.getState_Layer(), pad: p.getState_Pad(),
      hole: p.getState_Hole(), metal: p.getState_Metallization(), rot,
      bb: pbb ? { minX: pbb.minX, minY: pbb.minY, maxX: pbb.maxX, maxY: pbb.maxY } : null });
  }
  out.components.push({
    id, designator: c.getState_Designator(), x: c.getState_X(), y: c.getState_Y(),
    rotation: rot, layer: c.getState_Layer(),
    bbox: { minX: bb.minX, minY: bb.minY, maxX: bb.maxX, maxY: bb.maxY },
    pads
  });
}
for (const l of await eda.pcb_PrimitiveLine.getAll()) {
  out.lines.push({ id: l.getState_PrimitiveId(), net: l.getState_Net(), layer: l.getState_Layer(),
    a: [l.getState_StartX(), l.getState_StartY()], b: [l.getState_EndX(), l.getState_EndY()],
    w: l.getState_LineWidth() });
}
for (const v of await eda.pcb_PrimitiveVia.getAll()) {
  let vd = 24, vh = 12, vt = null;
  try { const d = v.getState_Diameter ? Number(v.getState_Diameter()) : 0; if (d) vd = d; } catch (e) {}
  try { const h = v.getState_HoleDiameter ? Number(v.getState_HoleDiameter()) : 0; if (h) vh = h; } catch (e) {}
  try { if (v.getState_ViaType) vt = v.getState_ViaType(); } catch (e) {}
  out.vias.push({ id: v.getState_PrimitiveId(), net: v.getState_Net(), x: v.getState_X(), y: v.getState_Y(),
    dia: vd, hole: vh, via_type: vt });
}
function polyBounds(src) {
  const xs = [], ys = [];
  function one(a) {
    if (!Array.isArray(a) || !a.length) return;
    if (Array.isArray(a[0])) { for (const sub of a) one(sub); return; }
    if (typeof a[0] === 'string') {
      if (a[0] === 'R' && typeof a[1] === 'number') {
        const x = a[1], y = a[2], w = a[3], h = a[4];
        // 'R' 的 (x, y) 是左上角、Y 向上为正，矩形范围是 y-h..y（不是 y..y+h）
        xs.push(x, x + w); ys.push(y - h, y); return;
      }
      if (a[0] === 'CIRCLE' && typeof a[1] === 'number') {
        const cx = a[1], cy = a[2], r = a[3];
        xs.push(cx - r, cx + r); ys.push(cy - r, cy + r); return;
      }
    }
    let i = 0;
    while (i < a.length) {
      if (typeof a[i] === 'number' && typeof a[i + 1] === 'number') {
        xs.push(a[i]); ys.push(a[i + 1]); i += 2;
      } else i++;
    }
  }
  one(src);
  if (!xs.length) return null;
  return { minX: Math.min(...xs), minY: Math.min(...ys), maxX: Math.max(...xs), maxY: Math.max(...ys) };
}
for (const p of await eda.pcb_PrimitivePour.getAll()) {
  const pid = p.getState_PrimitiveId();
  let pbb = null;
  try { pbb = await eda.pcb_Primitive.getPrimitivesBBox([pid]); } catch (e) {}
  let pout = null;
  try {
    const cp = p.getState_ComplexPolygon ? p.getState_ComplexPolygon() : null;
    if (cp && cp.getSource) pout = polyBounds(cp.getSource());
  } catch (e) {}
  out.pours.push({ id: pid, net: p.getState_Net(), layer: p.getState_Layer(),
    bbox: pbb ? { minX: pbb.minX, minY: pbb.minY, maxX: pbb.maxX, maxY: pbb.maxY } : null,
    outline: pout });
}
out.regions = [];
try {
  for (const r of (await eda.pcb_PrimitiveRegion.getAll()) || []) {
    const rid = r.getState_PrimitiveId();
    let rbb = null;
    try { rbb = await eda.pcb_Primitive.getPrimitivesBBox([rid]); } catch (e) {}
    let rt = [];
    try { rt = r.getState_RuleType() || []; } catch (e) {}
    let rname = "";
    try { rname = (r.getState_RegionName ? r.getState_RegionName() : "") || ""; } catch (e) {}
    out.regions.push({ id: rid, layer: r.getState_Layer(), rule_type: rt, name: rname,
      bbox: rbb ? { minX: rbb.minX, minY: rbb.minY, maxX: rbb.maxX, maxY: rbb.maxY } : null });
  }
} catch (e) {}
out.silk = [];
function lineBBox(l) {
  const w = (l.getState_LineWidth ? l.getState_LineWidth() : 0) || 0;
  const h = w / 2;
  return { minX: Math.min(l.getState_StartX(), l.getState_EndX()) - h,
           minY: Math.min(l.getState_StartY(), l.getState_EndY()) - h,
           maxX: Math.max(l.getState_StartX(), l.getState_EndX()) + h,
           maxY: Math.max(l.getState_StartY(), l.getState_EndY()) + h };
}
async function pushSilk(layer, kind, item, text, extra) {
  const sid = item.getState_PrimitiveId();
  let bb = null;
  if (kind === "line") { try { bb = lineBBox(item); } catch (e) {} }
  else { try { bb = await eda.pcb_Primitive.getPrimitivesBBox([sid]); } catch (e) {} }
  if (!bb || bb.minX === undefined) return;
  const rec = { id: sid, kind, layer, text: text || "",
    bbox: { minX: bb.minX, minY: bb.minY, maxX: bb.maxX, maxY: bb.maxY } };
  // 文字/位号属性：记下锚点 (x, y)、旋转和字号，挪位号字/自适应缩字号时要用（bbox 随 rotation/字号变化）
  if (kind === "attr" || kind === "text") {
    try { rec.x = item.getState_X(); rec.y = item.getState_Y(); rec.rotation = item.getState_Rotation(); } catch (e) {}
    try { const v = Number(item.getState_FontSize()); if (Number.isFinite(v) && v > 0) rec.font_size = v; } catch (e) {}
    try { const v = Number(item.getState_LineWidth()); if (Number.isFinite(v) && v > 0) rec.line_width = v; } catch (e) {}
  }
  if (extra) Object.assign(rec, extra);
  out.silk.push(rec);
}
for (const ly of [3, 4]) {
  try {
    for (const s of (await eda.pcb_PrimitiveString.getAll(ly)) || []) {
      let txt = ""; try { txt = s.getState_Text(); } catch (e) {}
      await pushSilk(ly, "text", s, txt);
    }
  } catch (e) {}
  try {
    for (const l of (await eda.pcb_PrimitiveLine.getAll(undefined, ly)) || []) {
      await pushSilk(ly, "line", l, "");
    }
  } catch (e) {}
  try {
    for (const a of (await eda.pcb_PrimitiveArc.getAll(undefined, ly)) || []) {
      await pushSilk(ly, "arc", a, "");
    }
  } catch (e) {}
  try {
    for (const p of (await eda.pcb_PrimitivePolyline.getAll(undefined, ly)) || []) {
      await pushSilk(ly, "polyline", p, "");
    }
  } catch (e) {}
  try {
    for (const t of (await eda.pcb_PrimitiveAttribute.getAll(undefined, ly)) || []) {
      let vis = true; try { vis = t.getState_ValueVisible(); } catch (e) {}
      if (vis === false) continue;
      let val = ""; try { val = t.getState_Value(); } catch (e) {}
      let key = ""; try { key = t.getState_Key(); } catch (e) {}
      let parent = ""; try { parent = t.getState_ParentPrimitiveId(); } catch (e) {}
      await pushSilk(ly, "attr", t, val, { key: key || "", parent: parent || "" });
    }
  } catch (e) {}
}
out.cutouts = [];
try {
  const pls11 = (await eda.pcb_PrimitivePolyline.getAll(undefined, 11)) || [];
  const boxes = [];
  for (const pl of pls11) {
    let b = null;
    try { b = await eda.pcb_Primitive.getPrimitivesBBox([pl.getState_PrimitiveId()]); } catch (e) {}
    if (b) boxes.push({ id: pl.getState_PrimitiveId(), bbox: { minX: b.minX, minY: b.minY, maxX: b.maxX, maxY: b.maxY } });
  }
  // 最大的是外框，其余闭合轮廓当挖槽
  boxes.sort((a, b) => (b.bbox.maxX - b.bbox.minX) * (b.bbox.maxY - b.bbox.minY)
    - (a.bbox.maxX - a.bbox.minX) * (a.bbox.maxY - a.bbox.minY));
  out.cutouts = boxes.slice(1);
} catch (e) {}
out.holes = [];
try {
  for (const pd of ((await eda.pcb_PrimitivePad.getAll()) || [])) {
    let hole = null; try { hole = pd.getState_Hole(); } catch (e) {}
    if (!hole) continue;
    let hnet = ''; try { hnet = pd.getState_Net(); } catch (e) {}
    if (hnet) continue;  // 器件通孔焊盘不算独立安装孔
    let b = null;
    try { b = await eda.pcb_Primitive.getPrimitivesBBox([pd.getState_PrimitiveId()]); } catch (e) {}
    out.holes.push({ id: pd.getState_PrimitiveId(), x: pd.getState_X(), y: pd.getState_Y(),
      hole: hole,
      bbox: b ? { minX: b.minX, minY: b.minY, maxX: b.maxX, maxY: b.maxY } : null });
  }
} catch (e) {}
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
const pls = (await eda.pcb_PrimitivePolyline.getAll() || []).filter(p => p.getState_Layer() === 11);
if (!pls.length) return null;
// 内层闭合轮廓是挖槽；外框取包围盒面积最大的那条
let o = null, bb = null, bestA = -1;
for (const p of pls) {
  let b = null;
  try { b = await eda.pcb_Primitive.getPrimitivesBBox([p.getState_PrimitiveId()]); } catch (e) {}
  if (!b) continue;
  const a = (b.maxX - b.minX) * (b.maxY - b.minY);
  if (a > bestA) { bestA = a; o = p; bb = b; }
}
if (!o || !bb) return null;
// bbox 包含板框描边线宽；板框实际边界取中心线（线宽的一半要扣掉）
let h = 0;
try { const lw = o.getState_LineWidth ? Number(o.getState_LineWidth()) : 0; if (lw > 0) h = lw / 2; } catch (e) {}
return { minX: bb.minX + h, minY: bb.minY + h, maxX: bb.maxX - h, maxY: bb.maxY - h };
"""


def board_box(session_id: str):
    return _invoke(session_id, _BOARD_BOX, 120000)


def snapshot(session_id: str) -> dict:
    return _invoke(session_id, _SNAPSHOT, 120000)


def _shape_wh(pad_item) -> tuple[float, float]:
    """焊盘在板上的实际宽高（含器件旋转）。

    snapshot 会带上焊盘画布 bbox（旋转后），优先用它；拿不到时退回
    getState_Pad() 的原始尺寸并按器件旋转角 90/270 交换宽高。
    """
    bb = pad_item.get("bb")
    if isinstance(bb, dict):
        try:
            w = float(bb["maxX"]) - float(bb["minX"])
            h = float(bb["maxY"]) - float(bb["minY"])
            if w > 0 and h > 0:
                return w, h
        except (KeyError, TypeError, ValueError):
            pass
    sh = pad_item.get("pad") or []
    if sh and sh[0] == "POLYGON":
        nums = [v for v in sh[1] if isinstance(v, (int, float))]
        xs, ys = nums[0::2], nums[1::2]
        return max(xs) - min(xs), max(ys) - min(ys)
    if len(sh) > 2:
        w, h = float(sh[1]), float(sh[2])
        try:
            rot = float(pad_item.get("rot") or 0)
        except (TypeError, ValueError):
            rot = 0.0
        if int(round(rot)) % 180 == 90:
            w, h = h, w
        return w, h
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


def _net_width(name: str, opts: dict) -> float:
    """网络走线宽度。AI 下发的 net_widths 优先；其次 wide；再退回内置兜底（电源宽、信号 track）。
    线宽是设计决策，应由 AI 按网络性质在 net_widths 里给；内置值只是未指定时的中性兜底。"""
    net_widths = opts.get("net_widths") or {}
    if name in net_widths:
        return float(net_widths[name])
    wide = opts.get("wide") or {}
    if name in wide:
        return float(wide[name])
    if name in WIDE:
        return float(WIDE[name])
    if _is_power_net(name) and not _is_ground_net(name):
        return float(opts.get("power_track", POWER_TRACE))
    return float(opts.get("track", TRACK))


def _router_limits(opts):
    """node_budget / net_budget：调用参数优先，其次 config.tool_runtime.pcb_route。"""
    node_budget = opts.get("node_budget")
    net_budget = opts.get("net_budget")
    if node_budget is None or net_budget is None:
        pc = {}
        try:
            import cortexia_tool_runtime as _tr
            cfg = _tr.runtime_config(_root())
            if isinstance(cfg, dict):
                pc = cfg.get("pcb_route") or {}
        except Exception:  # noqa: BLE001
            pc = {}
        if node_budget is None:
            node_budget = pc.get("node_budget", 40000)
        if net_budget is None:
            net_budget = pc.get("net_budget", 120000)
    try:
        node_budget = int(node_budget)
    except (TypeError, ValueError):
        node_budget = 40000
    try:
        net_budget = int(net_budget)
    except (TypeError, ValueError):
        net_budget = 120000
    if node_budget <= 0:
        node_budget = 40000
    if net_budget <= 0:
        net_budget = 120000
    return node_budget, net_budget


def _diagnose_route_failure(reason, expanded, edges_remaining) -> dict:
    """把布线失败原因翻成可执行的判断，避免模型把「局部堵死」当「预算不够」乱加预算。"""
    r = str(reason or "unroutable")
    e = int(expanded or 0)
    er = max(1, int(edges_remaining or 0))
    if r == "budget":
        return {"kind": "budget",
                "advice": "搜索预算耗尽（不是无路）：先单独布这条网或提高 node_budget；"
                          "若提高后变成 unroutable，说明确实被堵，别再堆预算"}
    if r == "deadline":
        return {"kind": "deadline", "advice": "超时：缩小范围分批布或提高 deadline"}
    if r == "aborted":
        return {"kind": "aborted", "advice": "被中止：重跑即可"}
    if r == "unroutable" and e < 300:
        return {"kind": "local_blocked",
                "advice": f"局部被堵死（只扩展 {e} 个节点就差 {er} 条边）：焊盘出口被相邻铜/走线按间距封住。"
                          "加预算无效，要挪旁边器件或挡路走线、在焊盘处打过孔换层、或临时缩线宽"}
    if r == "unroutable" and e >= 100000:
        return {"kind": "congestion",
                "advice": f"整板拥堵（搜了 {e} 个节点仍差 {er} 条边）：当前间距/线宽下没有合法路径。"
                          "考虑把这几个网挪内层（需用户同意升 4 层）、放宽间距、或改布局"}
    return {"kind": "unroutable",
            "advice": f"中等搜索无路（{e} 节点，差 {er} 边）：先试单独布或换 net_order；仍不行就腾空间"}


def _failures_from_stats(stats):
    """把 stats 里失败的网络整理成 route_board 的 failures 列表（附失败分型和下一步建议）。"""
    out = []
    for name, s in (stats or {}).items():
        if s.get("ok"):
            continue
        edges = int(s.get("edges") or 0)
        pads = int(s.get("pads") or 2)
        rem = s.get("edges_remaining")
        if rem is None:
            rem = max(1, pads - 1 - edges)
        reason = s.get("reason") or "unroutable"
        expanded = int(s.get("expanded") or 0)
        rem = int(rem)
        out.append({"net": name, "reason": reason, "expanded": expanded,
                    "edges_remaining": rem,
                    "diagnosis": _diagnose_route_failure(reason, expanded, rem)})
    return out


def _build_router(data, opts):
    from array import array
    import heapq

    step = opts.get("grid", GRID)
    clear = opts.get("clearance", CLEAR)
    sens_clear = opts.get("sensitive_clearance", SENS_CLEAR)
    skip = set(opts.get("skip_nets", ("GND",)))
    only = opts.get("nets")
    only_set = {str(n) for n in only if str(n).strip()} if only else None
    keep_existing = bool(opts.get("keep_existing", True))
    allow_vias = bool(opts.get("allow_vias", True))
    net_order_override = [str(n) for n in (opts.get("net_order") or []) if str(n).strip()]
    node_budget, net_budget = _router_limits(opts)

    deadline_mono = None
    deadline_at = opts.get("deadline_at")
    if deadline_at:
        try:
            deadline_mono = time.monotonic() + max(0.0, float(deadline_at) - time.time())
        except (TypeError, ValueError):
            deadline_mono = None

    def _deadline_passed():
        return deadline_mono is not None and time.monotonic() >= deadline_mono

    progress_cb = opts.get("progress") or None

    def _progress(phase, message, current=None, total=None, force=False, **detail):
        if not progress_cb:
            return
        ev = {"phase": phase, "message": message, "current": current,
              "total": total, "detail": detail}
        if force:
            ev["force"] = True
        try:
            progress_cb(ev)
        except Exception:  # noqa: BLE001 - 进度回调不能拖垮布线
            pass

    pads = []
    obstacle_seq = 0
    all_pads = []
    for comp in data["components"]:
        for raw_p in comp["pads"]:
            w, h = _shape_wh(raw_p)
            p = dict(raw_p)
            if not p.get("net"):
                obstacle_seq += 1
                p["net"] = f"__NC_{comp['designator']}_{p.get('number') or p.get('id') or obstacle_seq}"
                p["_obstacle_only"] = True
            p.update({"w": w, "h": h, "th": p.get("layer") == 12,
                      "designator": comp["designator"],
                      "_rect": {"minX": p["x"] - w / 2.0, "minY": p["y"] - h / 2.0,
                                "maxX": p["x"] + w / 2.0, "maxY": p["y"] + h / 2.0}})
            pads.append(p)
            all_pads.append(p)
    for hole in data.get("holes") or []:
        bb = hole.get("bbox")
        if not isinstance(bb, dict):
            continue
        try:
            hw = float(bb["maxX"]) - float(bb["minX"])
            hh = float(bb["maxY"]) - float(bb["minY"])
            all_pads.append({"x": float(hole["x"]), "y": float(hole["y"]),
                             "w": max(hw, 1.0), "h": max(hh, 1.0)})
        except (KeyError, TypeError, ValueError):
            continue

    box = opts.get("box")
    if not box:
        xs = [p["x"] for p in pads] + [p["bbox"]["minX"] for p in data["components"]] + [p["bbox"]["maxX"] for p in data["components"]]
        ys = [p["y"] for p in pads] + [p["bbox"]["minY"] for p in data["components"]] + [p["bbox"]["maxY"] for p in data["components"]]
        m = opts.get("margin", 60.0)
        box = {"minX": math.floor((min(xs) - m) / 50) * 50, "minY": math.floor((min(ys) - m) / 50) * 50,
               "maxX": math.ceil((max(xs) + m) / 50) * 50, "maxY": math.ceil((max(ys) + m) / 50) * 50}

    g = Grid(box, step)
    nx, ny = g.nx, g.ny
    n_cells = nx * ny

    # 网络名 -> 整数 id（0 表示空；-1 表示混合/板边界障碍，对任何网络都算异网）
    net_ids = {}

    def _nid(name):
        v = net_ids.get(name)
        if v is None:
            v = len(net_ids) + 1
            net_ids[name] = v
        return v

    # 平坦数组按 row-major (j * nx + i) 索引；比 dict 查表快一个量级
    exact = [array("i", bytes(4 * n_cells)) for _ in range(2)]
    block = [array("i", bytes(4 * n_cells)) for _ in range(2)]
    occ = [array("i", bytes(4 * n_cells)) for _ in range(2)]
    vocc = [array("i", bytes(4 * n_cells)) for _ in range(2)]
    via_block_cells = bytearray(n_cells)
    via_pad_block_cells = bytearray(n_cells)

    silk_boxes = opts.get("silk_boxes") or []
    for sb in silk_boxes:
        x0, y0, x1, y1 = sb["minX"] - 12, sb["minY"] - 12, sb["maxX"] + 12, sb["maxY"] + 12
        for ii in range(g.ci(x0), g.ci(x1) + 1):
            if ii < 0 or ii >= nx:
                continue
            for jj in range(g.cj(y0), g.cj(y1) + 1):
                if 0 <= jj < ny:
                    via_block_cells[jj * nx + ii] = 1

    nets = defaultdict(list)
    for p in pads:
        if p.get("_obstacle_only"):
            continue
        nets[p["net"]].append(p)

    via_r = float(opts.get("via_diameter", 24.0)) / 2.0
    via_clear = float(opts.get("via_clearance", clear))
    for p in all_pads:
        x0 = p["x"] - p["w"] / 2.0 - via_r - via_clear
        x1 = p["x"] + p["w"] / 2.0 + via_r + via_clear
        y0 = p["y"] - p["h"] / 2.0 - via_r - via_clear
        y1 = p["y"] + p["h"] / 2.0 + via_r + via_clear
        for ii in range(g.ci(x0), g.ci(x1) + 1):
            if ii < 0 or ii >= nx:
                continue
            px = g.x(ii)
            if not (x0 - 0.01 <= px <= x1 + 0.01):
                continue
            for jj in range(g.cj(y0), g.cj(y1) + 1):
                if 0 <= jj < ny:
                    py = g.y(jj)
                    if y0 - 0.01 <= py <= y1 + 0.01:
                        via_pad_block_cells[jj * nx + ii] = 1

    def mark(li, i, j, nid):
        if 0 <= i < nx and 0 <= j < ny:
            idx = j * nx + i
            arr = occ[li]
            cur = arr[idx]
            if cur == 0 or cur == nid:
                arr[idx] = nid

    def mark_via(li, i, j, nid):
        if 0 <= i < nx and 0 <= j < ny:
            idx = j * nx + i
            arr = vocc[li]
            cur = arr[idx]
            if cur == 0 or cur == nid:
                arr[idx] = nid

    grid_margin = step * 0.75
    existing_lines = []
    existing_vias = []
    if keep_existing:
        for ln in data.get("lines") or []:
            try:
                layer = int(ln.get("layer") or 1)
                li = layer - LAYER_TOP
                a = ln.get("a") or [0, 0]
                b = ln.get("b") or [0, 0]
                x0, y0 = float(a[0]), float(a[1])
                x1, y1 = float(b[0]), float(b[1])
                lw = float(ln.get("w") or TRACK)
            except (TypeError, ValueError, IndexError):
                continue
            lnet = str(ln.get("net") or "")
            rec = {"net": lnet, "layer": layer, "a": [x0, y0], "b": [x1, y1], "w": lw, "_li": li}
            existing_lines.append(rec)
            if li not in (0, 1):
                continue
            copper_nid = _nid(lnet or "__NO_NET__")
            rad = lw / 2.0 + clear + TRACK / 2.0 + grid_margin
            k0 = int(math.ceil(rad / step))
            dx, dy = x1 - x0, y1 - y0
            L2 = dx * dx + dy * dy
            for ci in range(g.ci(min(x0, x1)) - k0, g.ci(max(x0, x1)) + k0 + 1):
                for cj in range(g.cj(min(y0, y1)) - k0, g.cj(max(y0, y1)) + k0 + 1):
                    if not g.inside(ci, cj):
                        continue
                    px, py = g.x(ci), g.y(cj)
                    t = 0.0 if L2 <= 1e-9 else max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
                    if math.hypot(px - (x0 + t * dx), py - (y0 + t * dy)) <= rad:
                        mark(li, ci, cj, copper_nid)
        for vv in data.get("vias") or []:
            try:
                vx, vy = float(vv["x"]), float(vv["y"])
                vdia = float(vv.get("dia") or 24.0)
            except (KeyError, TypeError, ValueError):
                continue
            vnet = str(vv.get("net") or "")
            existing_vias.append({"net": vnet, "x": vx, "y": vy, "dia": vdia,
                                  "hole": vv.get("hole") or 12})
            copper_nid = _nid(vnet or "__NO_NET__")
            rad = vdia / 2.0 + clear + TRACK / 2.0 + grid_margin
            k0 = int(math.ceil(rad / step))
            ci0, cj0 = g.ci(vx), g.cj(vy)
            for di in range(-k0, k0 + 1):
                for dj in range(-k0, k0 + 1):
                    if math.hypot(di * step, dj * step) <= rad:
                        mark(0, ci0 + di, cj0 + dj, copper_nid)
                        mark(1, ci0 + di, cj0 + dj, copper_nid)

    def _existing_groups(name):
        """同网既有铜皮已经连在一起的焊盘分组；没接上的焊盘各自成组。"""
        ps = nets.get(name) or []
        if len(ps) < 2 or not (existing_lines or existing_vias):
            return None
        lines = [r for r in existing_lines if r["net"] == name and r["_li"] in (0, 1)]
        vias = [r for r in existing_vias if r["net"] == name]
        if not lines and not vias:
            return None
        nodes = []
        for p in ps:
            w, h = p["w"], p["h"]
            rect = {"minX": p["x"] - w / 2.0, "minY": p["y"] - h / 2.0,
                    "maxX": p["x"] + w / 2.0, "maxY": p["y"] + h / 2.0}
            try:
                pl = int(p.get("layer") or 1) - LAYER_TOP
            except (TypeError, ValueError):
                pl = -1
            layers = {0, 1} if p["th"] else ({pl} & {0, 1})
            nodes.append({"kind": "pad", "layers": layers, "rect": rect, "pt": (p["x"], p["y"])})
        for r in lines:
            nodes.append({"kind": "line", "layers": {r["_li"]},
                          "seg": (tuple(r["a"]), tuple(r["b"])), "w": r["w"]})
        for r in vias:
            nodes.append({"kind": "via", "layers": {0, 1}, "pt": (r["x"], r["y"]), "r": r["dia"] / 2.0})
        n = len(nodes)
        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        def touch(a, b):
            if not (a["layers"] & b["layers"]):
                return False
            ka, kb = a["kind"], b["kind"]
            if ka == "pad" and kb == "pad":
                return _rect_overlap(a["rect"], b["rect"], tol=1.0)
            if ka == "line" and kb == "line":
                return _seg_seg_dist(a["seg"][0], a["seg"][1], b["seg"][0], b["seg"][1]) <= (a["w"] + b["w"]) / 2.0 + 1.0
            if ka == "pad" and kb == "line":
                return _seg_rect_dist(b["seg"][0], b["seg"][1], a["rect"]) <= b["w"] / 2.0 + 1.0
            if ka == "line" and kb == "pad":
                return _seg_rect_dist(a["seg"][0], a["seg"][1], b["rect"]) <= a["w"] / 2.0 + 1.0
            if ka == "pad" and kb == "via":
                return _point_rect_dist(b["pt"], a["rect"]) <= b["r"] + 1.0
            if ka == "via" and kb == "pad":
                return _point_rect_dist(a["pt"], b["rect"]) <= a["r"] + 1.0
            if ka == "line" and kb == "via":
                return _point_seg_dist(b["pt"][0], b["pt"][1], a["seg"][0], a["seg"][1]) <= a["w"] / 2.0 + b["r"] + 1.0
            if ka == "via" and kb == "line":
                return _point_seg_dist(a["pt"][0], a["pt"][1], b["seg"][0], b["seg"][1]) <= b["w"] / 2.0 + a["r"] + 1.0
            if ka == "via" and kb == "via":
                return _dist(a["pt"], b["pt"]) <= a["r"] + b["r"] + 1.0
            return False

        for i in range(n):
            for j in range(i + 1, n):
                if touch(nodes[i], nodes[j]):
                    union(i, j)
        groups = defaultdict(list)
        for k, p in enumerate(ps):
            groups[find(k)].append(p)
        return list(groups.values())

    # ---- 焊盘烘焙进位图数组 ----
    for p in pads:
        net = p["net"]
        nid = _nid(net)
        hw, hh = p["w"] / 2.0, p["h"] / 2.0
        li_list = [0, 1] if p["th"] else [p["layer"] - LAYER_TOP]
        li_list = [x for x in li_list if x in (0, 1)]
        i0, j0 = g.ci(p["x"]), g.cj(p["y"])
        blk_x, blk_y = hw + clear + TRACK / 2 + grid_margin, hh + clear + TRACK / 2 + grid_margin
        ex_lim = int(math.ceil(hw / step))
        ey_lim = int(math.ceil(hh / step))
        bx_lim = int(math.ceil(blk_x / step))
        by_lim = int(math.ceil(blk_y / step))
        vhw, vhh = hw + 12.0 + clear + grid_margin, hh + 12.0 + clear + grid_margin
        vx_lim = int(math.ceil(vhw / step))
        vy_lim = int(math.ceil(vhh / step))
        for li in li_list:
            ex_arr = exact[li]
            for di in range(-ex_lim, ex_lim + 1):
                if abs(di) * step > hw + 0.01:
                    continue
                ii = i0 + di
                if ii < 0 or ii >= nx:
                    continue
                for dj in range(-ey_lim, ey_lim + 1):
                    if abs(dj) * step > hh + 0.01:
                        continue
                    jj = j0 + dj
                    if 0 <= jj < ny:
                        ex_arr[jj * nx + ii] = nid
            blk_arr = block[li]
            for di in range(-bx_lim, bx_lim + 1):
                if abs(di) * step > blk_x + 0.01:
                    continue
                ii = i0 + di
                if ii < 0 or ii >= nx:
                    continue
                for dj in range(-by_lim, by_lim + 1):
                    if abs(dj) * step > blk_y + 0.01:
                        continue
                    jj = j0 + dj
                    if 0 <= jj < ny:
                        idx = jj * nx + ii
                        cur = blk_arr[idx]
                        if cur == 0:
                            blk_arr[idx] = nid
                        elif cur != nid:
                            blk_arr[idx] = -1
            v_arr = vocc[li]
            for di in range(-vx_lim, vx_lim + 1):
                if abs(di) * step > vhw + 0.01:
                    continue
                ii = i0 + di
                if ii < 0 or ii >= nx:
                    continue
                for dj in range(-vy_lim, vy_lim + 1):
                    if abs(dj) * step > vhh + 0.01:
                        continue
                    jj = j0 + dj
                    if 0 <= jj < ny:
                        idx = jj * nx + ii
                        cur = v_arr[idx]
                        if cur == 0 or cur == nid:
                            v_arr[idx] = nid

    # 板边禁布（按列/按行批量写，等价于逐格判断）
    edge = opts.get("edge_clearance", 30.0)
    box_w = box["maxX"] - box["minX"]
    box_h = box["maxY"] - box["minY"]
    edge_is = [i for i in range(nx) if i * step < edge or (box_w - i * step) < edge]
    edge_js = [j for j in range(ny) if j * step < edge or (box_h - j * step) < edge]
    minus_ones = array("i", [-1]) * nx
    for li in (0, 1):
        arr = block[li]
        for i in edge_is:
            for j in range(ny):
                arr[j * nx + i] = -1
        for j in edge_js:
            off = j * nx
            arr[off:off + nx] = minus_ones

    # 禁布区：晶振（仅信号）/ 电感、挖槽、安装孔（所有网络）
    keep = bytearray(n_cells)
    keep_all = bytearray(n_cells)
    keep_idx = []
    keep_all_idx = []
    for ko in opts.get("keepouts", []):
        x0, y0, x1, y1 = ko["box"]
        target = keep_all if ko.get("all_nets") else keep
        tlist = keep_all_idx if ko.get("all_nets") else keep_idx
        for i in range(g.ci(x0), g.ci(x1) + 1):
            if i < 0 or i >= nx:
                continue
            for j in range(g.cj(y0), g.cj(y1) + 1):
                if 0 <= j < ny:
                    idx = j * nx + i
                    if not target[idx]:
                        target[idx] = 1
                        tlist.append(idx)

    # ---- 位图缓存：每网络按实际线宽烘出每层阻塞图 + 可打孔图 ----
    map_cache = {}

    def _net_map(name, width):
        key = (name, width)
        mp = map_cache.get(key)
        if mp is not None:
            return mp
        _abort_check()
        nid = _nid(name)
        extra = int(math.ceil(max(0.0, (width - TRACK) / 2) / step))
        P = max(1, extra)
        W = nx + 2 * P
        H = ny + 2 * P
        N = W * H
        allow_keep = name in ("GND", "OSC_IN", "OSC_OUT")
        layer_maps = []
        for li in (0, 1):
            ex = exact[li]
            blk = block[li]
            oc = occ[li]
            base = bytearray(N)
            hit = []
            for j in range(ny):
                if (j & 31) == 0:
                    _abort_check()
                src = j * nx
                dst = (j + P) * W + P
                for i in range(nx):
                    c = src + i
                    if ex[c] == nid:
                        continue
                    b = blk[c]
                    if b != 0 and b != nid:
                        base[dst + i] = 1
                        hit.append(dst + i)
                        continue
                    o = oc[c]
                    if o != 0 and o != nid:
                        base[dst + i] = 1
                        hit.append(dst + i)
            if extra:
                out = bytearray(N)
                span = 2 * extra + 1
                ones = b"\x01" * span
                for pidx in hit:
                    for dj in range(-extra, extra + 1):
                        q = pidx + dj * W - extra
                        out[q:q + span] = ones
                # 外圈 padding 设为阻塞，A* 邻居检查不需要边界判断
                row_ones = b"\x01" * W
                border_rows = P * W
                out[:border_rows] = row_ones * P
                out[N - border_rows:] = row_ones * P
                pad_ones = b"\x01" * P
                for j in range(H):
                    off = j * W
                    out[off:off + P] = pad_ones
                    out[off + W - P:off + W] = pad_ones
                bm = out
            else:
                bm = base
                row_ones = b"\x01" * W
                border_rows = P * W
                bm[:border_rows] = row_ones * P
                bm[N - border_rows:] = row_ones * P
                pad_ones = b"\x01" * P
                for j in range(H):
                    off = j * W
                    bm[off:off + P] = pad_ones
                    bm[off + W - P:off + W] = pad_ones
            # 禁布区只查中心格（与原 is_blocked 一致，不随线宽外扩）
            if not allow_keep:
                for idx in keep_idx:
                    i = idx % nx
                    j = idx // nx
                    bm[(j + P) * W + (i + P)] = 1
            for idx in keep_all_idx:
                i = idx % nx
                j = idx // nx
                bm[(j + P) * W + (i + P)] = 1
            layer_maps.append(bm)

        # 可打孔位：via_ok 的条件 + 既有异网铜皮的过孔间距
        via_map = bytearray(N)
        xm = exact
        for j in range(ny):
            if (j & 31) == 0:
                _abort_check()
            src = j * nx
            dst = (j + P) * W + P
            for i in range(nx):
                c = src + i
                if via_block_cells[c] or via_pad_block_cells[c] or keep_all[c]:
                    continue
                if not allow_keep and keep[c]:
                    continue
                ok = True
                for li2 in (0, 1):
                    b = block[li2][c]
                    if b != 0 and b != nid:
                        ok = False
                        break
                    # 过孔落点还要避开别网已在板上的铜皮（走线/过孔/焊盘）。
                    # 原来只查 block/vocc，不查 occ，会让新过孔落到已布走线上，报 Track-to-Via。
                    o2 = occ[li2][c]
                    if o2 != 0 and o2 != nid:
                        ok = False
                        break
                    t = vocc[li2][c]
                    if t != 0 and t != nid:
                        ok = False
                        break
                    if xm[li2][c] == nid:
                        ok = False
                        break
                if ok:
                    via_map[dst + i] = 1
        if keep_existing:
            vr = 12.0
            for r in existing_lines:
                if r["net"] == name or r["_li"] not in (0, 1):
                    continue
                rad = vr + r["w"] / 2.0 + clear
                x0, y0 = r["a"]
                x1, y1 = r["b"]
                dx, dy = x1 - x0, y1 - y0
                L2 = dx * dx + dy * dy
                ci0 = max(0, g.ci(min(x0, x1) - rad))
                ci1 = min(nx - 1, g.ci(max(x0, x1) + rad))
                cj0 = max(0, g.cj(min(y0, y1) - rad))
                cj1 = min(ny - 1, g.cj(max(y0, y1) + rad))
                for ci in range(ci0, ci1 + 1):
                    px = g.x(ci)
                    for cj in range(cj0, cj1 + 1):
                        pidx = (cj + P) * W + (ci + P)
                        if not via_map[pidx]:
                            continue
                        py = g.y(cj)
                        t = 0.0 if L2 <= 1e-9 else max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
                        if math.hypot(px - (x0 + t * dx), py - (y0 + t * dy)) < rad:
                            via_map[pidx] = 0
            for r in existing_vias:
                if r["net"] == name:
                    continue
                rad = vr + r["dia"] / 2.0 + clear
                vx, vy = r["x"], r["y"]
                ci0 = max(0, g.ci(vx - rad))
                ci1 = min(nx - 1, g.ci(vx + rad))
                cj0 = max(0, g.cj(vy - rad))
                cj1 = min(ny - 1, g.cj(vy + rad))
                for ci in range(ci0, ci1 + 1):
                    px = g.x(ci)
                    for cj in range(cj0, cj1 + 1):
                        pidx = (cj + P) * W + (ci + P)
                        if not via_map[pidx]:
                            continue
                        if math.hypot(px - vx, g.y(cj) - vy) < rad:
                            via_map[pidx] = 0
        mp = {"W": W, "H": H, "P": P, "N": N, "b": (layer_maps[0], layer_maps[1]), "via": via_map}
        map_cache[key] = mp
        return mp

    def astar(net, start, goal, start_layers, goal_layers, width, pop_limit,
              on_progress=None):
        """位图 A*。返回 (path|None, reason, pops)；reason ∈ ok/unroutable/budget/deadline/aborted。"""
        if not start_layers or not goal_layers:
            return None, "unroutable", 0
        if _deadline_passed():
            return None, "deadline", 0
        if pop_limit is not None and pop_limit <= 0:
            return None, "budget", 0
        mp = _net_map(net, width)
        W, H, P, N = mp["W"], mp["H"], mp["P"], mp["N"]
        b0, b1 = mp["b"]
        via_map = mp["via"]
        si, sj = start
        gi, gj = goal
        sidx = (sj + P) * W + (si + P)
        gidx = (gj + P) * W + (gi + P)
        gr, gc = divmod(gidx, W)
        is_pwr = bool(net and _is_power_net(net) and not _is_ground_net(net))
        via_cost = 24.0 if is_pwr else 8.0
        lay_pen = 1.0 + (2.0 if is_pwr else 0.25)
        INF = float("inf")
        dist = [INF] * (2 * N)
        prev = [-1] * (2 * N)
        pq = []
        dx0 = si - gi
        if dx0 < 0:
            dx0 = -dx0
        dy0 = sj - gj
        if dy0 < 0:
            dy0 = -dy0
        h0 = (dx0 if dx0 > dy0 else dy0) + 0.4142 * (dy0 if dx0 > dy0 else dx0)
        goals = set()
        for li in start_layers:
            st = li * N + sidx
            if dist[st] > 0.0:
                dist[st] = 0.0
                heapq.heappush(pq, (h0, 0.0, st))
        for li in goal_layers:
            goals.add(li * N + gidx)
        if not pq or not goals:
            return None, "unroutable", 0
        # (off, cost, straight_off1, straight_off2)
        DIRS = ((1, 1.0, 0, 0), (-1, 1.0, 0, 0), (W, 1.0, 0, 0), (-W, 1.0, 0, 0),
                (W + 1, 1.4142, 1, W), (W - 1, 1.4142, -1, W),
                (-W + 1, 1.4142, 1, -W), (-W - 1, 1.4142, -1, -W))
        best = -1
        pops = 0
        last_prog_t = time.monotonic()
        last_prog_p = 0
        while pq:
            pops += 1
            if pop_limit is not None and pops > pop_limit:
                return None, "budget", pops - 1
            if (pops & 63) == 0:
                _abort_check()
                now = time.monotonic()
                if deadline_mono is not None and now >= deadline_mono:
                    return None, "deadline", pops
                if on_progress is not None and (pops - last_prog_p >= 5000 or now - last_prog_t >= 1.0):
                    last_prog_t = now
                    last_prog_p = pops
                    on_progress(pops)
            f, d, st = heapq.heappop(pq)
            if d > dist[st] + 1e-9:
                continue
            if st in goals:
                best = st
                break
            if st < N:
                li = 0
                pidx = st
                bm = b0
                ob = b1
                base = 0
                wmul = 1.0
            else:
                li = 1
                pidx = st - N
                bm = b1
                ob = b0
                base = N
                wmul = lay_pen
            if allow_vias and via_map[pidx] and not ob[pidx]:
                nst = (N + pidx) if li == 0 else pidx
                nd = d + via_cost
                if nd < dist[nst]:
                    dist[nst] = nd
                    prev[nst] = st
                    r, c = divmod(pidx, W)
                    dx = c - gc
                    if dx < 0:
                        dx = -dx
                    dy = r - gr
                    if dy < 0:
                        dy = -dy
                    hh = (dx if dx > dy else dy) + 0.4142 * (dy if dx > dy else dx)
                    heapq.heappush(pq, (nd + hh, nd, nst))
            for off, cost, s1, s2 in DIRS:
                if s1 and (bm[pidx + s1] or bm[pidx + s2]):
                    continue
                np_ = pidx + off
                if bm[np_]:
                    continue
                nst = base + np_
                nd = d + cost * wmul
                if nd < dist[nst]:
                    dist[nst] = nd
                    prev[nst] = st
                    r, c = divmod(np_, W)
                    dx = c - gc
                    if dx < 0:
                        dx = -dx
                    dy = r - gr
                    if dy < 0:
                        dy = -dy
                    hh = (dx if dx > dy else dy) + 0.4142 * (dy if dx > dy else dx)
                    heapq.heappush(pq, (nd + hh, nd, nst))
        if best == -1:
            return None, "unroutable", pops
        path = []
        cur = best
        while True:
            if cur < N:
                li2 = 0
                pidx = cur
            else:
                li2 = 1
                pidx = cur - N
            r, c = divmod(pidx, W)
            path.append((c - P, r - P, li2))
            pv = prev[cur]
            if pv == -1:
                break
            cur = pv
        path.reverse()
        return path, "ok", pops

    net_width = {}
    _cur_net = {"name": "", "index": 0, "total": 0}

    def _search_progress(expanded):
        c = _cur_net
        _progress("route", f"布线 {c['name']} 已搜索 {expanded} 节点",
                  c["index"], c["total"], net=c["name"], net_index=c["index"],
                  net_total=c["total"], expanded=expanded, budget=node_budget)

    def route_net(name, clr_override=None, width_override=None):
        ps = nets[name]
        if len(ps) < 2:
            return True, [], {"expanded": 0, "reason": "", "failures": [],
                              "edges_remaining": 0, "width": 0.0}
        width = width_override if width_override is not None else _net_width(name, opts)
        net_width[name] = width
        clr = clr_override if clr_override is not None else (sens_clear if name in SENSITIVE else clear)
        groups = _existing_groups(name) if keep_existing else None
        if groups:
            seed = max(groups, key=len)
            seed_ids = {id(p) for p in seed}
            connected = list(seed)
            remaining = [p for p in ps if id(p) not in seed_ids]
        else:
            mx = sum(p["x"] for p in ps) / len(ps)
            my = sum(p["y"] for p in ps) / len(ps)
            remaining = sorted(ps, key=lambda p: (p["x"] - mx) ** 2 + (p["y"] - my) ** 2)
            connected = [remaining.pop(0)]
        routes = []
        fail = 0
        expanded = 0
        failures = []
        stop_reason = ""
        while remaining:
            _abort_check()
            if _deadline_passed():
                stop_reason = "deadline"
                n_rem = len(remaining)
                fail += n_rem
                failures.append({"net": name, "reason": "deadline",
                                 "expanded": 0, "edges_remaining": n_rem})
                remaining = []
                break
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
            rem_budget = net_budget - expanded
            if rem_budget <= 0:
                path, reason, pops = None, "budget", 0
            else:
                limit = min(node_budget, rem_budget)
                path, reason, pops = astar(
                    name, (g.ci(a["x"]), g.cj(a["y"])), (g.ci(b["x"]), g.cj(b["y"])),
                    al, bl, width, limit,
                    on_progress=lambda p: _search_progress(expanded + p))
            expanded += pops
            if path is None:
                fail += 1
                failures.append({"net": name, "reason": reason, "expanded": pops,
                                 "edges_remaining": len(remaining)})
                remaining.remove(b)
                if reason in ("budget", "deadline"):
                    stop_reason = reason
                    if remaining:
                        n_rem = len(remaining)
                        fail += n_rem
                        failures.append({"net": name, "reason": reason,
                                         "expanded": 0, "edges_remaining": n_rem})
                        remaining = []
                    break
                continue
            routes.append((a, b, path))
            rad = width / 2 + clr + TRACK / 2 + grid_margin
            k0 = int(math.ceil(rad / step))
            rad_v = 12.0 + clr + width / 2 + grid_margin
            kv = int(math.ceil(rad_v / step))
            rad_vv = 12.0 + clr + 12.0 + grid_margin
            kvv = int(math.ceil(rad_vv / step))
            nid = _nid(name)
            for k in range(1, len(path)):
                i1, j1, l1 = path[k - 1]
                i2, j2, l2 = path[k]
                if l1 != l2:
                    for li2 in (l1, l2):
                        for di in range(-kv, kv + 1):
                            for dj in range(-kv, kv + 1):
                                if di * di + dj * dj <= kv * kv + 0.25:
                                    mark(li2, i2 + di, j2 + dj, nid)
                        for di in range(-kvv, kvv + 1):
                            for dj in range(-kvv, kvv + 1):
                                if di * di + dj * dj <= kvv * kvv + 0.25:
                                    mark_via(li2, i2 + di, j2 + dj, nid)
                    continue
                x0, y0 = g.x(i1), g.y(j1)
                x1, y1 = g.x(i2), g.y(j2)
                dx, dy = x1 - x0, y1 - y0
                L2 = dx * dx + dy * dy
                for ci in range(min(i1, i2) - k0, max(i1, i2) + k0 + 1):
                    if ci < 0 or ci >= nx:
                        continue
                    px = g.x(ci)
                    for cj in range(min(j1, j2) - k0, max(j1, j2) + k0 + 1):
                        if cj < 0 or cj >= ny:
                            continue
                        py = g.y(cj)
                        if L2 <= 1e-9:
                            t = 0.0
                        else:
                            t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
                        if math.hypot(px - (x0 + t * dx), py - (y0 + t * dy)) <= rad:
                            mark(l1, ci, cj, nid)
                for ci in range(min(i1, i2) - kv, max(i1, i2) + kv + 1):
                    if ci < 0 or ci >= nx:
                        continue
                    px = g.x(ci)
                    for cj in range(min(j1, j2) - kv, max(j1, j2) + kv + 1):
                        if cj < 0 or cj >= ny:
                            continue
                        py = g.y(cj)
                        if L2 <= 1e-9:
                            t = 0.0
                        else:
                            t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
                        if math.hypot(px - (x0 + t * dx), py - (y0 + t * dy)) <= rad_v:
                            mark_via(l1, ci, cj, nid)
            connected.append(b)
            remaining.remove(b)
        if not stop_reason and fail:
            stop_reason = "unroutable"
        edges_remaining = 0
        if fail:
            if failures:
                edges_remaining = max(int(f.get("edges_remaining") or 0) for f in failures)
            else:
                edges_remaining = max(1, len(ps) - 1 - len(routes))
        info = {"expanded": expanded, "reason": stop_reason if fail else "",
                "failures": failures, "edges_remaining": edges_remaining, "width": width}
        return fail == 0, routes, info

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

    def chamfer_safe(pts, name, width, clr, li):
        """切角后的斜线不能切进异网焊盘/禁布区；不安全就退回直角折线。"""
        tol = width / 2.0 + clr + 0.3
        for p in pads:
            if p["net"] == name:
                continue
            if not p["th"] and p["layer"] != LAYER_TOP + li:
                continue
            for k in range(1, len(pts)):
                if _seg_hits_rect(pts[k - 1], pts[k], p["_rect"], tol=tol):
                    return False
        for ko in opts.get("keepouts") or []:
            if not ko.get("all_nets") and name in ("GND", "OSC_IN", "OSC_OUT"):
                continue
            x0, y0, x1, y1 = ko["box"]
            r = {"minX": x0, "minY": y0, "maxX": x1, "maxY": y1}
            for k in range(1, len(pts)):
                if _seg_hits_rect(pts[k - 1], pts[k], r, tol=width / 2.0 + 0.1):
                    return False
        return True

    notes = []
    cand_nets = [n for n in nets if n not in skip]
    if only_set is not None:
        cand_nets = [n for n in cand_nets if n in only_set]
    if net_order_override:
        guided = [n for n in net_order_override if n in cand_nets]
        rest = [n for n in cand_nets if n not in guided]
        rest.sort(key=lambda n: (0 if (_is_power_net(n) and not _is_ground_net(n)) else 1, span(n)))
        order = guided + rest
    else:
        order = sorted(cand_nets,
                       key=lambda n: (0 if (_is_power_net(n) and not _is_ground_net(n)) else 1, span(n)))
    route_map = {}
    stats = {}
    net_fail_info = {}
    total_nets = len(order)
    deadline_hit = False
    for net_index, name in enumerate(order, 1):
        _abort_check()
        if _deadline_passed():
            deadline_hit = True
            for nm in order[net_index - 1:]:
                pads_n = len(nets[nm])
                stats[nm] = {"pads": pads_n, "edges": 0, "ok": False,
                             "reason": "deadline", "expanded": 0,
                             "edges_remaining": max(1, pads_n - 1)}
                net_fail_info[nm] = {"failures": [{"net": nm, "reason": "deadline",
                                                   "expanded": 0, "edges_remaining": max(1, pads_n - 1)}]}
                route_map[nm] = []
            break
        _cur_net.update({"name": name, "index": net_index, "total": total_nets})
        _progress("route", f"开始布线 {name} ({net_index}/{total_nets})",
                  net_index, total_nets, force=True, net=name, net_index=net_index,
                  net_total=total_nets, expanded=0, budget=node_budget)
        ok, routes, info = route_net(name)
        stats[name] = {"pads": len(nets[name]), "edges": len(routes), "ok": ok,
                       "reason": info.get("reason") or "",
                       "expanded": info.get("expanded", 0),
                       "edges_remaining": info.get("edges_remaining", 0)}
        net_fail_info[name] = info
        route_map[name] = routes
        _progress("route", f"完成 {name}: {'已连通' if ok else '未布通(' + (info.get('reason') or 'unroutable') + ')'} "
                           f"{len(routes)} 段 / 搜索 {info.get('expanded', 0)} 节点",
                  net_index, total_nets, force=True, net=name, net_index=net_index,
                  net_total=total_nets, expanded=info.get("expanded", 0),
                  budget=node_budget, ok=ok, reason=info.get("reason") or "")

    # 二次布线：只有真正搜完无路（unroutable）才换更小间距/线宽再挤一次；
    # budget / deadline 已经判负，重试只会翻倍耗时。
    if not deadline_hit:
        for name in [n for n in order if not stats[n]["ok"]]:
            _abort_check()
            if _deadline_passed():
                break
            if stats[name].get("reason") in ("budget", "deadline"):
                continue
            wide = net_width.get(name) or _net_width(name, opts)
            if _is_power_net(name) and not _is_ground_net(name):
                w2 = max(20.0, wide * 0.6)
            else:
                w2 = max(5.0, TRACK - 2)
            old_edges = stats[name]["edges"]
            old_expanded = stats[name].get("expanded", 0)
            idx_retry = order.index(name) + 1
            _cur_net.update({"name": name, "index": idx_retry, "total": total_nets})
            _progress("route", f"重试布线 {name}（缩小线宽 {w2:g}mil）",
                      idx_retry, total_nets, force=True, net=name, net_index=idx_retry,
                      net_total=total_nets, expanded=old_expanded, budget=node_budget)
            ok2, routes2, info2 = route_net(name, clr_override=max(2.5, clear - 1.5),
                                            width_override=w2)
            if len(routes2) > old_edges:
                route_map[name] = routes2
                net_fail_info[name] = info2
            _progress("route", f"完成 {name}（重试）: {'已连通' if ok2 else '未布通(' + (info2.get('reason') or 'unroutable') + ')'} "
                               f"{len(routes2)} 段 / 搜索 {old_expanded + info2.get('expanded', 0)} 节点",
                      idx_retry, total_nets, force=True, net=name, net_index=idx_retry,
                      net_total=total_nets, expanded=old_expanded + info2.get("expanded", 0),
                      budget=node_budget, ok=ok2, reason=info2.get("reason") or "")
            stats[name] = {"pads": len(nets[name]), "edges": len(routes2), "ok": ok2,
                           "reason": info2.get("reason") or "",
                           "expanded": old_expanded + info2.get("expanded", 0),
                           "edges_remaining": info2.get("edges_remaining", 0)}
            if len(routes2) > old_edges:
                net_fail_info[name] = info2

    failures = []
    for name in order:
        if not stats[name]["ok"]:
            info = net_fail_info.get(name) or {}
            fs = info.get("failures") or []
            if fs:
                failures.extend(fs)
            else:
                failures.append({"net": name,
                                 "reason": stats[name].get("reason") or "unroutable",
                                 "expanded": stats[name].get("expanded", 0),
                                 "edges_remaining": max(1, stats[name]["edges_remaining"])})

    segs = []
    vias = []
    for name in order:
        width = net_width.get(name) or _net_width(name, opts)
        seg_clr = sens_clear if name in SENSITIVE else clear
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
            for li, raw_pts in runs:
                base = _simplify_pts(raw_pts)
                pts = chamfer(base)
                if not chamfer_safe(pts, name, width, seg_clr, li):
                    pts = chamfer(base, c=10.0)
                    if not chamfer_safe(pts, name, width, seg_clr, li):
                        pts = base
                for k in range(1, len(pts)):
                    x1, y1 = pts[k - 1]
                    x2, y2 = pts[k]
                    if math.hypot(x2 - x1, y2 - y1) > 0.5:
                        segs.append({"net": name, "layer": LAYER_TOP + li,
                                     "a": [round(x1, 3), round(y1, 3)],
                                     "b": [round(x2, 3), round(y2, 3)], "w": width})
    notes.append({"net_order": order, "stats": stats})
    # failures 存进 stats 之外的旁路：保持 5 元组兼容，route_board 从 stats 组装
    for name, s in stats.items():
        if not s.get("ok"):
            info = net_fail_info.get(name) or {}
            s["edges_remaining"] = s.get("edges_remaining", 0)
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

_CLEAR_NETS = r"""
const nets = new Set(%s);
const lids = (await eda.pcb_PrimitiveLine.getAll()).filter(l => nets.has(String(l.getState_Net() || ''))).map(l => l.getState_PrimitiveId());
if (lids.length) await eda.pcb_PrimitiveLine.delete(lids);
const vids = (await eda.pcb_PrimitiveVia.getAll()).filter(v => nets.has(String(v.getState_Net() || ''))).map(v => v.getState_PrimitiveId());
if (vids.length) await eda.pcb_PrimitiveVia.delete(vids);
await eda.pcb_Document.save();
return { lines: lids.length, vias: vids.length };
"""


def _rebuild(session_id):
    return _invoke(session_id, _REBUILD, 240000)


_MOVE = r"""
const moves = %s;
const comps = await eda.pcb_PrimitiveComponent.getAll();
const attrs = [];
for (const ly of [3, 4]) {
  try { for (const a of (await eda.pcb_PrimitiveAttribute.getAll(undefined, ly)) || []) attrs.push(a); } catch (e) {}
}
const out = [];
for (const m of moves) {
  const c = comps.find(x => x.getState_Designator() === m.designator);
  if (!c) { out.push({ designator: m.designator, ok: false, error: '找不到器件' }); continue; }
  const id = c.getState_PrimitiveId();
  const oldX = Number(c.getState_X()), oldY = Number(c.getState_Y());
  const prop = {};
  if (m.x !== undefined && m.x !== null) prop.x = m.x;
  if (m.y !== undefined && m.y !== null) prop.y = m.y;
  if (m.rotation !== undefined && m.rotation !== null) prop.rotation = m.rotation;
  try {
    await eda.pcb_PrimitiveComponent.modify(id, prop);
    const r = await eda.pcb_PrimitiveComponent.get(id);
    const dx = Number(r.getState_X()) - oldX;
    const dy = Number(r.getState_Y()) - oldY;
    let textMoved = false;
    if (Math.abs(dx) > 1e-6 || Math.abs(dy) > 1e-6) {
      for (const a of attrs) {
        let key = '', par = '', val = '';
        try { key = a.getState_Key(); } catch (e) {}
        try { par = a.getState_ParentPrimitiveId(); } catch (e) {}
        try { val = a.getState_Value(); } catch (e) {}
        if (key !== 'Designator' || val !== m.designator) continue;
        if (par && par !== id) continue;
        try {
          const aid = a.getState_PrimitiveId();
          const oldTx = Number(a.getState_X()), oldTy = Number(a.getState_Y());
          // 重新读一次：有的版本挪器件时编辑器会自动带着属性平移，避免叠加位移
          let curTx = oldTx, curTy = oldTy;
          const fresh = await eda.pcb_PrimitiveAttribute.get(aid);
          curTx = Number(fresh.getState_X()); curTy = Number(fresh.getState_Y());
          const autoShifted = Math.abs((curTx - oldTx) - dx) < 0.5 && Math.abs((curTy - oldTy) - dy) < 0.5;
          if (!autoShifted) {
            await eda.pcb_PrimitiveAttribute.modify(aid, { x: curTx + dx, y: curTy + dy });
          }
          textMoved = true;
        } catch (e) {}
      }
    }
    out.push({ designator: m.designator, ok: true,
               x: r.getState_X(), y: r.getState_Y(), rotation: r.getState_Rotation(),
               designator_text_moved: textMoved });
  } catch (e) {
    out.push({ designator: m.designator, ok: false, error: String(e && e.message || e) });
  }
}
await eda.pcb_Document.save();
return out;
"""


def layout_map(session_id: str) -> dict:
    """板子布局一览：板框 + 每个器件的位置/占位/焊盘 + 丝印文字和位号字的位置。

    挪器件、挪位号字前用它拿坐标，不要去读 pad 属性（`c.pads` 是空属性，坐标会全是 0）。
    texts 里 kind=attr 是位号/属性字（key=Designator 是位号），kind=text 是丝印文字；
    x/y 是文字锚点（旋转后的文字框一角），bbox 是画布上的实际外框，挪位号字用 pcb_move_text。
    """
    data = snapshot(session_id)
    comps = []
    for c in data["components"]:
        bb = c["bbox"]
        pads = []
        for p in c.get("pads", []):
            pr = _pad_rect(p)
            pads.append({"id": p.get("id"), "number": p.get("number"), "net": p.get("net"),
                         "layer": p.get("layer"), "pad": p.get("pad"), "hole": p.get("hole"),
                         "x": round(float(p["x"]), 1), "y": round(float(p["y"]), 1),
                         "bbox": {k: round(float(v), 1) for k, v in pr.items()}})
        comps.append({
            "designator": c["designator"], "x": round(c["x"], 1), "y": round(c["y"], 1),
            "rotation": c["rotation"], "layer": c["layer"],
            "minX": round(bb["minX"], 1), "minY": round(bb["minY"], 1),
            "maxX": round(bb["maxX"], 1), "maxY": round(bb["maxY"], 1),
            "w": round(bb["maxX"] - bb["minX"], 1), "h": round(bb["maxY"] - bb["minY"], 1),
            "pads": pads,
        })
    texts = []
    for s in data.get("silk") or []:
        if s.get("kind") not in ("text", "attr"):
            continue
        rec = _silk_info(s)
        if s.get("parent"):
            rec["parent"] = s["parent"]
        texts.append(rec)
    cutouts = [{"id": c.get("id"), "bbox": _bbox_out(c.get("bbox"))}
               for c in (data.get("cutouts") or []) if c.get("bbox")]
    holes = [{"id": h.get("id"), "x": _r1(h.get("x")), "y": _r1(h.get("y")),
              "hole": h.get("hole"), "bbox": _bbox_out(h.get("bbox"))}
             for h in (data.get("holes") or [])]
    return {"board": board_box(session_id),
            "components": sorted(comps, key=lambda c: c["designator"]),
            "texts": sorted(texts, key=lambda t: (str(t.get("kind")), str(t.get("text")), str(t.get("id")))),
            "cutouts": cutouts, "holes": holes}


_MOVE_TEXT = r"""
const items = %s;
const catalog = [];
for (const ly of [3, 4]) {
  try {
    for (const a of (await eda.pcb_PrimitiveAttribute.getAll(undefined, ly)) || []) {
      let val = ''; try { val = a.getState_Value(); } catch (e) {}
      let key = ''; try { key = a.getState_Key(); } catch (e) {}
      let vis = true; try { vis = a.getState_ValueVisible(); } catch (e) {}
      let parent = ''; try { parent = a.getState_ParentPrimitiveId(); } catch (e) {}
      catalog.push({ id: a.getState_PrimitiveId(), kind: 'attr', layer: ly,
                     key: key || '', text: val || '', parent: parent || '', visible: vis !== false });
    }
  } catch (e) {}
  try {
    for (const s of (await eda.pcb_PrimitiveString.getAll(ly)) || []) {
      let txt = ''; try { txt = s.getState_Text(); } catch (e) {}
      catalog.push({ id: s.getState_PrimitiveId(), kind: 'text', layer: ly,
                     key: '', text: txt || '', parent: '', visible: true });
    }
  } catch (e) {}
}
function pick(it) {
  if (it.id) {
    return catalog.find(c => c.id === it.id) || null;
  }
  if (it.designator) {
    const want = String(it.designator);
    const hits = catalog.filter(c => c.kind === 'attr' && c.key === 'Designator' && c.text === want);
    if (hits.length) return hits.find(c => c.visible) || hits[0];
    return catalog.find(c => c.kind === 'attr' && c.key === 'Designator' && c.text.toLowerCase() === want.toLowerCase()) || null;
  }
  if (it.text) {
    const want = String(it.text);
    let hits = catalog.filter(c => c.text === want && (!it.kind || c.kind === it.kind));
    if (!hits.length) hits = catalog.filter(c => c.text === want);
    if (hits.length > 1) return { ambiguous: hits.map(c => c.id) };
    return hits[0] || null;
  }
  return null;
}
const out = [];
for (const it of items) {
  const label = it.designator || it.text || it.id || '';
  let cur = null;
  try { cur = pick(it); } catch (e) { out.push({ target: label, ok: false, error: String(e && e.message || e) }); continue; }
  if (cur && cur.ambiguous) { out.push({ target: label, ok: false, error: '匹配到多个文字，请改用 id: ' + cur.ambiguous.join(',') }); continue; }
  if (!cur) { out.push({ target: label, ok: false, error: '找不到对应的文字/位号' }); continue; }
  try {
    const s = cur.kind === 'attr' ? await eda.pcb_PrimitiveAttribute.get(cur.id)
                                  : await eda.pcb_PrimitiveString.get(cur.id);
    let x = s.getState_X(), y = s.getState_Y();
    let bb = null;
    try { bb = await eda.pcb_Primitive.getPrimitivesBBox([cur.id]); } catch (e) {}
    if (bb && (it.cx !== undefined && it.cx !== null || it.cy !== undefined && it.cy !== null)) {
      const bcx = (bb.minX + bb.maxX) / 2, bcy = (bb.minY + bb.maxY) / 2;
      if (it.cx !== undefined && it.cx !== null) x = x + (it.cx - bcx);
      if (it.cy !== undefined && it.cy !== null) y = y + (it.cy - bcy);
    }
    if (it.x !== undefined && it.x !== null) x = it.x;
    if (it.y !== undefined && it.y !== null) y = it.y;
    const prop = { x: x, y: y };
    if (it.rotation !== undefined && it.rotation !== null) prop.rotation = it.rotation;
    if (cur.kind === 'attr') { await eda.pcb_PrimitiveAttribute.modify(cur.id, prop); }
    else { await eda.pcb_PrimitiveString.modify(cur.id, prop); }
    const r = cur.kind === 'attr' ? await eda.pcb_PrimitiveAttribute.get(cur.id)
                                  : await eda.pcb_PrimitiveString.get(cur.id);
    let nb = null;
    try { nb = await eda.pcb_Primitive.getPrimitivesBBox([cur.id]); } catch (e) {}
    out.push({ target: label, ok: true, id: cur.id, kind: cur.kind, text: cur.text, key: cur.key,
               layer: cur.layer,
               x: r.getState_X(), y: r.getState_Y(), rotation: r.getState_Rotation(),
               bbox: nb ? { minX: nb.minX, minY: nb.minY, maxX: nb.maxX, maxY: nb.maxY } : null });
  } catch (e) {
    out.push({ target: label, ok: false, error: String(e && e.message || e) });
  }
}
await eda.pcb_Document.save();
return out;
"""


def move_text(session_id: str, items: list[dict]) -> dict:
    """移动/旋转 PCB 丝印文字和位号字（属性文字），一次可挪多个。

    items: [{designator? | id? | text?, x?, y?, cx?, cy?, rotation?}]
      designator  按位号找该器件的 Designator 属性字（如 "C1"）
      id          直接给文字图元 id（pcb_layout 的 texts[].id / pcb_audit items 里拿）
      text        按文字内容找（重名时改用 id）
      x / y       新的锚点坐标 mil（锚点是文字框一角：rot 0 框=[x,x+fs]×[y,y+fs]，
                  rot 90 框=[x-fs,x]×[y,y+fs]，fs 是字号）
      cx / cy     想把文字框中心挪到的位置 mil（按当前外框中心换算锚点）
      rotation    新旋转角（可选）
    改完 get() 回读并重新取 bbox，最后保存。
    """
    cleaned = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        item = {}
        for k in ("id", "designator", "text", "kind"):
            if it.get(k) is not None and str(it.get(k)).strip():
                item[k] = str(it[k]).strip()
        if not any(k in item for k in ("id", "designator", "text")):
            continue
        for k in ("x", "y", "cx", "cy", "rotation"):
            if it.get(k) is not None and it.get(k) != "":
                item[k] = float(it[k])
        cleaned.append(item)
    if not cleaned:
        raise RuntimeError("items 为空：每项至少给 designator / id / text 之一")
    result = _invoke(session_id, _MOVE_TEXT % json.dumps(cleaned, ensure_ascii=False), 240000)
    moved = [r for r in result if r.get("ok")]
    failed = [r for r in result if not r.get("ok")]
    return {"moved": moved, "failed": failed, "count": len(moved)}


_NORMALIZE_TEXT = r"""
const catalog = [];
for (const ly of [3, 4]) {
  try {
    for (const a of (await eda.pcb_PrimitiveAttribute.getAll(undefined, ly)) || []) {
      let val = ''; try { val = a.getState_Value(); } catch (e) {}
      let key = ''; try { key = a.getState_Key(); } catch (e) {}
      let vis = true; try { vis = a.getState_ValueVisible(); } catch (e) {}
      if (vis !== false) catalog.push({ id: a.getState_PrimitiveId(), kind: 'attr', layer: ly, key: key || '', text: val || '' });
    }
  } catch (e) {}
  try {
    for (const s of (await eda.pcb_PrimitiveString.getAll(ly)) || []) {
      let txt = ''; try { txt = s.getState_Text(); } catch (e) {}
      catalog.push({ id: s.getState_PrimitiveId(), kind: 'text', layer: ly, key: '', text: txt || '' });
    }
  } catch (e) {}
}
function canon(a) {
  let r = ((Number(a) % 360) + 360) % 360;
  const q = (Math.round(r / 90) * 90) % 180;
  return q === 90 ? 90 : 0;
}
async function getObj(c) {
  return c.kind === 'attr' ? await eda.pcb_PrimitiveAttribute.get(c.id) : await eda.pcb_PrimitiveString.get(c.id);
}
async function modifyObj(c, prop) {
  return c.kind === 'attr' ? await eda.pcb_PrimitiveAttribute.modify(c.id, prop) : await eda.pcb_PrimitiveString.modify(c.id, prop);
}
const out = [];
for (const c of catalog) {
  let cur = 0;
  try {
    const s = await getObj(c);
    cur = Number(s.getState_Rotation() || 0);
  } catch (e) { continue; }
  const want = canon(cur);
  const norm = ((cur % 360) + 360) % 360;
  if (Math.abs(norm - want) <= 0.01) continue;
  let bb0 = null;
  try { bb0 = await eda.pcb_Primitive.getPrimitivesBBox([c.id]); } catch (e) {}
  const c0 = bb0 ? { x: (bb0.minX + bb0.maxX) / 2, y: (bb0.minY + bb0.maxY) / 2 } : null;
  try {
    await modifyObj(c, { rotation: want });
    let r = await getObj(c);
    let x = r.getState_X(), y = r.getState_Y();
    let bb1 = null;
    try { bb1 = await eda.pcb_Primitive.getPrimitivesBBox([c.id]); } catch (e) {}
    if (c0 && bb1) {
      const dx = c0.x - (bb1.minX + bb1.maxX) / 2;
      const dy = c0.y - (bb1.minY + bb1.maxY) / 2;
      if (Math.abs(dx) > 0.01 || Math.abs(dy) > 0.01) {
        await modifyObj(c, { x: x + dx, y: y + dy });
        r = await getObj(c);
        try { bb1 = await eda.pcb_Primitive.getPrimitivesBBox([c.id]); } catch (e) {}
      }
    }
    out.push({ id: c.id, kind: c.kind, layer: c.layer, text: c.text, key: c.key,
               from: cur, to: r.getState_Rotation(), x: r.getState_X(), y: r.getState_Y(),
               bbox: bb1 ? { minX: bb1.minX, minY: bb1.minY, maxX: bb1.maxX, maxY: bb1.maxY } : null });
  } catch (e) {}
}
if (out.length) await eda.pcb_Document.save();
return out;
"""


def normalize_text(session_id: str, data: dict | None = None) -> dict:
    """把丝印文字/属性文字旋转角统一到 0°（横）和 90°（竖）两个标准方向。

    180° 归到 0°、270° 归到 90°，其它角度取最近的 0/90；旋转后按文字框中心
    保持不变回挪锚点，避免文字跑位。改完保存，返回实际改动的条目。
    """
    res = _invoke(session_id, _NORMALIZE_TEXT, 240000) or []
    changed = [r for r in res if isinstance(r, dict) and r.get("id")]
    return {"count": len(changed), "changed": changed}


def move_components(session_id: str, moves: list[dict], post_text: bool = True,
                    task_id: str | None = None) -> dict:
    """按位号移动/旋转器件。moves: [{designator, x?, y?, rotation?}]。

    modify 之后必须 get() 才能读到画布上的新值，这里已经带上了。
    挪完位置要重新布线，旧走线不会跟着动。
    """
    if task_id is not None:
        with _task_scope(task_id):
            return move_components(session_id, moves, post_text=post_text, task_id=None)
    _abort_check()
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
    text_fix = None
    if moved and post_text:
        try:
            text_fix = place_designators(session_id)
        except Exception as exc:  # noqa: BLE001 - 位号整理失败不阻断挪器件
            text_fix = {"error": str(exc)}
    return {"moved": moved, "failed": failed, "count": len(moved),
            "designators": text_fix}


def _as_net_list(v) -> list[str]:
    if not v:
        return []
    if isinstance(v, str):
        v = v.replace("，", ",").split(",")
    out = []
    for n in v:
        s = str(n or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def clear_routing(session_id: str, nets: list[str] | None = None, task_id: str | None = None) -> dict:
    """只清走线和过孔（保留器件、板框、铺铜），不布线。

    nets 给定时只清这些网络的走线/过孔（增量返工用），其它网络与区域保持原样。
    """
    if task_id is not None:
        with _task_scope(task_id):
            return clear_routing(session_id, nets=nets, task_id=None)
    _abort_check()
    names = _as_net_list(nets)
    if names:
        res = _invoke(session_id, _CLEAR_NETS % json.dumps(names, ensure_ascii=False), 600000) or {}
    else:
        res = _invoke(session_id, _CLEAR, 600000) or {}
    out = {
        "cleared": True,
        "lines_removed": int(res.get("lines") or 0),
        "vias_removed": int(res.get("vias") or 0),
    }
    if names:
        out["nets"] = names
    return out


def _emit(session_id, segs, vias, chunk=1200):
    total = {"created": 0, "failed": 0, "errors": []}
    items = [("s", s) for s in segs] + [("v", v) for v in vias]
    for start in range(0, len(items), chunk):
        _abort_check()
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


_POUR_HELPERS = r"""
function _polyBounds(src) {
  const xs = [], ys = [];
  function one(a) {
    if (!Array.isArray(a) || !a.length) return;
    if (Array.isArray(a[0])) { for (const sub of a) one(sub); return; }
    if (typeof a[0] === 'string') {
      if (a[0] === 'R' && typeof a[1] === 'number') {
        const x = a[1], y = a[2], w = a[3], h = a[4];
        // 'R' 的 (x, y) 是左上角、Y 向上为正，矩形范围是 y-h..y（不是 y..y+h）
        xs.push(x, x + w); ys.push(y - h, y); return;
      }
      if (a[0] === 'CIRCLE' && typeof a[1] === 'number') {
        const cx = a[1], cy = a[2], r = a[3];
        xs.push(cx - r, cx + r); ys.push(cy - r, cy + r); return;
      }
    }
    let i = 0;
    while (i < a.length) {
      if (typeof a[i] === 'number' && typeof a[i + 1] === 'number') {
        xs.push(a[i]); ys.push(a[i + 1]); i += 2;
      } else i++;
    }
  }
  one(src);
  if (!xs.length) return null;
  return { minX: Math.min(...xs), minY: Math.min(...ys), maxX: Math.max(...xs), maxY: Math.max(...ys) };
}
function _pourBox(p) {
  let poly = null;
  try { poly = p.getState_ComplexPolygon(); } catch (e) {}
  if (!poly) return null;
  try { if (poly.getSource) return _polyBounds(poly.getSource()); } catch (e) {}
  return null;
}
function _pourMatches(p, wb) {
  const bb = _pourBox(p);
  if (!bb) return false;
  return Math.abs(bb.minX - wb.minX) <= 2 && Math.abs(bb.minY - wb.minY) <= 2 &&
         Math.abs(bb.maxX - wb.maxX) <= 2 && Math.abs(bb.maxY - wb.maxY) <= 2;
}
"""


_SURFACE_POURS = _POUR_HELPERS + r"""
const pours = await eda.pcb_PrimitivePour.getAll();
const B = %s;
// 铺铜严格贴板框线（B 已是板框中心线），不再内缩
const WB = { minX: B.minX, minY: B.minY, maxX: B.maxX, maxY: B.maxY };
async function make(net, layer, name) {
  const same = pours.filter(p => p.getState_Layer() === layer && p.getState_Net() === net);
  const keep = same.find(p => _pourMatches(p, WB));
  const stale = same.filter(p => p !== keep);
  if (stale.length) await eda.pcb_PrimitivePour.delete(stale.map(p => p.getState_PrimitiveId()));
  if (keep) return keep.getState_PrimitiveId();
  const poly = eda.pcb_MathPolygon.createPolygon([WB.minX, WB.minY, 'L', WB.maxX, WB.minY, WB.maxX, WB.maxY, WB.minX, WB.maxY, WB.minX, WB.minY]);
  const pl = await eda.pcb_PrimitivePolyline.create(net, layer, poly, 10, false);
  const pour = await pl.convertToPour();
  if (pour.setState_PourName) pour.setState_PourName(name);
  await pour.rebuildCopperRegion();
  return pour.getState_PrimitiveId();
}
const out = {};
out.top = await make('GND', 1, 'GND_TOP');
out.bottom = await make('GND', 2, 'GND_BOTTOM');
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


def _stitch_vias(box, pads, segs, spacing=500.0, margin=120.0, keepouts=(), vias=(), silk_boxes=(), net="GND"):
    """在板面按 ~13mm 间距布 GND 缝合过孔，避开焊盘、走线、过孔、禁布区和丝印。"""
    out = []
    x = box["minX"] + margin
    while x <= box["maxX"] - margin:
        _abort_check()
        y = box["minY"] + margin
        while y <= box["maxY"] - margin:
            ok = True
            for ko in keepouts:
                x0, y0, x1, y1 = ko
                if x0 <= x <= x1 and y0 <= y <= y1:
                    ok = False
                    break
            if not ok:
                y += spacing
                continue
            for p in pads:
                # 按焊盘矩形外扩 过孔半径+间距 判定，避免过孔铜皮压到焊盘角
                if (abs(p["x"] - x) <= p["w"] / 2 + 18 and
                        abs(p["y"] - y) <= p["h"] / 2 + 18):
                    ok = False
                    break
            if ok:
                for s in segs:
                    if _seg_dist(x, y, s["a"], s["b"]) < 16 + s.get("w", 8) / 2:
                        ok = False
                        break
            if ok:
                for v in vias:
                    if v.get("net") != net and math.hypot(v["x"] - x, v["y"] - y) < 16 + 12 + CLEAR:
                        ok = False
                        break
            if ok:
                # 过孔不打在丝印上（含位号/值/轮廓）
                for sb in silk_boxes:
                    if (sb["minX"] - 16 <= x <= sb["maxX"] + 16 and
                            sb["minY"] - 16 <= y <= sb["maxY"] + 16):
                        ok = False
                        break
            if ok:
                out.append({"net": net, "x": round(x, 1), "y": round(y, 1), "hole": 12, "dia": 24})
            y += spacing
        x += spacing
    return out


_PLANES = _POUR_HELPERS + r"""
const pours = await eda.pcb_PrimitivePour.getAll();
const B = %s;
const PNET = %s;
// 内层平面同样严格贴板框线
const WB = { minX: B.minX, minY: B.minY, maxX: B.maxX, maxY: B.maxY };
async function make(net, layer, name) {
  // 同层其它网络的旧平面（例如换过电源网名）一并清掉，避免死铜
  const onLayer = pours.filter(p => p.getState_Layer() === layer);
  const same = onLayer.filter(p => p.getState_Net() === net);
  const keep = same.find(p => _pourMatches(p, WB));
  const stale = onLayer.filter(p => p !== keep);
  if (stale.length) await eda.pcb_PrimitivePour.delete(stale.map(p => p.getState_PrimitiveId()));
  if (keep) return keep.getState_PrimitiveId();
  const poly = eda.pcb_MathPolygon.createPolygon([WB.minX, WB.minY, 'L', WB.maxX, WB.minY, WB.maxX, WB.maxY, WB.minX, WB.maxY, WB.minX, WB.minY]);
  const pl = await eda.pcb_PrimitivePolyline.create(net, layer, poly, 10, false);
  const pour = await pl.convertToPour();
  if (pour.setState_PourName) pour.setState_PourName(name);
  await pour.rebuildCopperRegion();
  return pour.getState_PrimitiveId();
}
const out = {};
out.gnd = await make('GND', 15, 'GND_PLANE');
if (PNET) out.power = await make(PNET, 16, 'POWER_PLANE');
else {
  const stale = pours.filter(p => p.getState_Layer() === 16);
  if (stale.length) await eda.pcb_PrimitivePour.delete(stale.map(p => p.getState_PrimitiveId()));
}
await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
await eda.pcb_Document.save();
return out;
"""


def _pick_power_plane_net(data) -> str | None:
    """选内层电源平面接哪个网：板上有 3V3/VCC3V3/VDD 这类主电源网就优先它，
    否则取焊盘最多的非地电源网；没有就返回 None（只铺 GND 平面）。"""
    counts = defaultdict(int)
    for comp in data.get("components", []):
        for p in comp.get("pads", []):
            net = p.get("net")
            if not net or p.get("layer") == MULTI_LAYER:
                continue
            if _is_ground_net(net):
                continue
            counts[net] += 1
    cands = [n for n in counts if _is_power_net(n)]
    if not cands:
        return None
    preferred = ("VCC3V3", "3V3", "VDD", "VCC", "3.3V", "+3V3")
    for name in preferred:
        if name in counts:
            return name
    return max(cands, key=lambda n: (counts[n], n))


class CopperLayerBlocked(RuntimeError):
    """EDA 拒绝改铜层数（内层已有图元或盲埋孔规则），不能强行升四层。"""


def _copper_layer_ids(session_id: str) -> list:
    return _invoke(
        session_id,
        "return (await eda.pcb_Layer.getAllLayers())"
        ".filter(l=>l.type==='SIGNAL'&&l.layerStatus!==0).map(l=>l.id);") or []


def ensure_copper_layers(session_id: str, count: int) -> bool:
    """按需设置铜层数（2 或 4）；已经是目标层数就不动。返回是否真的改了。

    升四层前会校验是否真的变成四层；EDA 因内层已有图元/盲埋孔规则拒绝时抛
    CopperLayerBlocked，让调用方退回两层方案，而不是继续在内层画平面（那样只会触发
    同一个警告弹窗并卡住）。
    """
    count = int(count)
    layers = _copper_layer_ids(session_id)
    has_4 = 15 in layers and 16 in layers
    if count >= 4 and has_4:
        return False
    if count <= 2 and not has_4:
        return False
    _invoke(session_id, f"await eda.pcb_Layer.setTheNumberOfCopperLayers({count}); await eda.pcb_Document.save(); return true;")
    if count >= 4 and not (15 in _copper_layer_ids(session_id)
                           and 16 in _copper_layer_ids(session_id)):
        raise CopperLayerBlocked(
            "EDA 拒绝升四层：内层1/内层2 已有图元或盲埋孔设计规则。"
            "先清理内层对象/规则，或改用两层方案（保持连通、铺铜贴框、靠走线收间距）。")
    return True


def ensure_planes(session_id: str, box, power_net: str | None = "VCC3V3") -> dict:
    ensure_copper_layers(session_id, 4)
    return _invoke(session_id, _PLANES % (json.dumps(box), json.dumps(power_net or "")), 240000)


_KEEPOUT_REGIONS = r"""
const want = %s;
const regions = (await eda.pcb_PrimitiveRegion.getAll()) || [];
const created = [];
for (const w of want) {
  const [x0, y0, x1, y1] = w.box;
  let have = false;
  for (const r of regions) {
    let layer = null, rt = [], bb = null;
    try { layer = r.getState_Layer(); } catch (e) {}
    if (Number(layer) !== 12) continue;
    try { rt = (r.getState_RuleType() || []).map(Number); } catch (e) {}
    if (!rt.includes(5) || !rt.includes(7)) continue;
    try { bb = await eda.pcb_Primitive.getPrimitivesBBox([r.getState_PrimitiveId()]); } catch (e) {}
    if (bb && bb.minX <= x0 + 1 && bb.minY <= y0 + 1 && bb.maxX >= x1 - 1 && bb.maxY >= y1 - 1) {
      have = true; break;
    }
  }
  if (have) continue;
  const poly = eda.pcb_MathPolygon.createPolygon([x0, y0, 'L', x1, y0, x1, y1, x0, y1, x0, y0]);
  const region = await eda.pcb_PrimitiveRegion.create(12, poly, [5, 6, 7], w.name, 10, false);
  if (region) created.push(region.getState_PrimitiveId());
}
await eda.pcb_Document.save();
return { created };
"""


def ensure_keepout_regions(session_id: str, boxes: list[dict]) -> dict:
    """在有磁性的器件（电感/磁珠）下方建禁止区域：禁止走线/填充/铺铜。"""
    if not boxes:
        return {"created": []}
    return _invoke(session_id, _KEEPOUT_REGIONS % json.dumps(boxes), 240000)


def _power_stubs(pads, opts, avoid_segs=(), avoid_vias=(), all_pads=None):
    """给 SMD 的电源/地焊盘加短线和过孔，连到内层平面。

    候选过孔必须在板框内（留出过孔半径+间距），避开禁布区、所有焊盘（含同网络）、
    已布的异网走线和过孔。找不到合法落点时跳过该焊盘（不硬塞）。

    pads 只包含要补 stub 的目标焊盘（可由调用方过滤成平面网 SMD 焊盘）；
    all_pads 用于避让——必须传全板焊盘，否则增量模式会漏掉非平面网焊盘，
    把过孔塞到别的网络焊盘上（历史 bug：stub 过孔压到 5V 电容焊盘）。
    """
    stubs, vias = [], []
    plane_nets = set(opts.get("plane_nets", ("GND", "VCC3V3")))
    keepouts = opts.get("keepouts") or []
    silk_boxes = opts.get("silk_boxes") or []
    box = opts.get("box")
    avoid_pads = all_pads if all_pads is not None else pads
    via_r, hole = 12.0, 12.0
    stub_w = 20.0
    inset = via_r + CLEAR
    seg_clear = stub_w / 2 + CLEAR
    placed_vias = list(avoid_vias or [])
    for p in pads:
        _abort_check()
        if p["net"] not in plane_nets or p["th"]:
            continue
        w, h = p["w"], p["h"]
        # 过孔不能压任何焊盘：同网络相邻焊盘（连接器一排焊盘）也要避开
        others = [o for o in avoid_pads if o is not p]
        dist = opts.get("stub_distance", max(h, w) / 2 + 24)
        cands = [(p["x"] + dx * dist, p["y"] + dy * dist)
                 for dx, dy in ((0, 1), (1, 0), (0, -1), (-1, 0), (1, 1), (1, -1), (-1, 1), (-1, -1))]

        def _site_ok(cx, cy):
            if box and not (box["minX"] + inset <= cx <= box["maxX"] - inset and
                            box["minY"] + inset <= cy <= box["maxY"] - inset):
                return False
            for ko in keepouts:
                x0, y0, x1, y1 = ko["box"]
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    return False
            # 过孔落点避开丝印（位号/值/轮廓），避免过孔打在字上
            for sb in silk_boxes:
                if (sb["minX"] - inset <= cx <= sb["maxX"] + inset and
                        sb["minY"] - inset <= cy <= sb["maxY"] + inset):
                    return False
            for o in others:
                if abs(o["x"] - cx) < o["w"] / 2 + via_r + CLEAR and abs(o["y"] - cy) < o["h"] / 2 + via_r + CLEAR:
                    return False
                # 短线从焊盘中心拉到过孔，途经区域不能压到异网焊盘
                if o is not p:
                    sx0, sx1 = sorted((p["x"], cx))
                    sy0, sy1 = sorted((p["y"], cy))
                    if (sx1 + seg_clear > o["x"] - o["w"] / 2 and sx0 - seg_clear < o["x"] + o["w"] / 2 and
                            sy1 + seg_clear > o["y"] - o["h"] / 2 and sy0 - seg_clear < o["y"] + o["h"] / 2):
                        return False
            for s in avoid_segs:
                if s.get("net") == p["net"]:
                    continue
                if _seg_dist(cx, cy, s["a"], s["b"]) < via_r + s.get("w", TRACK) / 2 + CLEAR:
                    return False
                if _seg_seg_dist((p["x"], p["y"]), (cx, cy), tuple(s["a"]), tuple(s["b"])) < seg_clear + s.get("w", TRACK) / 2:
                    return False
            for v in placed_vias:
                vr_other = float(v.get("dia") or 24.0) / 2.0
                gap = math.hypot(v["x"] - cx, v["y"] - cy)
                if v.get("net") == p["net"]:
                    # 同网两过孔孔壁重叠（Hole to Hole 0mil）也要拒绝：按孔壁间距判
                    if gap < hole / 2.0 + float(v.get("hole") or 12) / 2.0 + 4.0:
                        return False
                else:
                    if gap < via_r + vr_other + CLEAR:
                        return False
                    # 短线线段途经处也不能压到异网过孔（原来只查焊盘和落脚点，漏了线段穿过过孔）
                    if _seg_dist(v["x"], v["y"], (p["x"], p["y"]), (cx, cy)) < via_r + vr_other + CLEAR:
                        return False
            return True

        chosen = None
        for cx, cy in cands:
            if _site_ok(cx, cy):
                chosen = (cx, cy)
                break
        if not chosen:
            # 固定 8 方向都被挡时，沿环形搜索更远的落点（角度 15°、半径 dist..dist+120）
            for _rad in range(int(dist), int(dist) + 121, 5):
                for _adeg in range(0, 360, 15):
                    cx = p["x"] + math.cos(math.radians(_adeg)) * _rad
                    cy = p["y"] + math.sin(math.radians(_adeg)) * _rad
                    if _site_ok(cx, cy):
                        chosen = (cx, cy)
                        break
                if chosen:
                    break
        if chosen:
            v = {"net": p["net"], "x": round(chosen[0], 1), "y": round(chosen[1], 1), "hole": hole, "dia": via_r * 2}
            vias.append(v)
            placed_vias.append(v)
            stubs.append({"net": p["net"], "layer": p["layer"] if p["layer"] in (1, 2) else LAYER_TOP,
                          "a": [round(p["x"], 3), round(p["y"], 3)],
                          "b": [round(chosen[0], 3), round(chosen[1], 3)],
                          "w": stub_w})
    return stubs, vias


def _dedupe_vias(vias, existing_keys=None):
    """合并同网络、同坐标的重复过孔。

    布线器在多轮/多段落到同一格点时会产生叠在一起的过孔（DRC 会报
    Hole to Hole 间距不足）。这里按 (net, 四舍五入坐标) 去重，保留第一个；
    existing_keys 是板上已有过孔的键，落到同一位置的也要丢掉，避免和旧过孔叠孔。
    """
    seen = set(existing_keys or ())
    out = []
    kept = []  # (net, x, y, hole) 已保留的过孔，用于同网近邻去重
    for v in vias or []:
        try:
            net = str(v.get("net") or "")
            x = round(float(v.get("x")), 1)
            y = round(float(v.get("y")), 1)
            hole = float(v.get("hole") or 12.0)
        except (TypeError, ValueError):
            out.append(v)
            continue
        key = (net, x, y)
        if key in seen:
            continue
        # 同网两过孔孔心过近（孔壁会重叠，DRC 报 Hole to Hole 0mil）也合并掉
        dup = False
        for knet, kx, ky, khole in kept:
            if knet == net and math.hypot(x - kx, y - ky) < (hole + khole) / 2.0 + 4.0:
                dup = True
                break
        if dup:
            continue
        seen.add(key)
        kept.append((net, x, y, hole))
        out.append(v)
    return out


# ---------------------------------------------------------------- 密脚扇出：via-in-pad

def _fnum(v, default=0.0) -> float:
    try:
        f = float(v)
        return f if f == f else default  # 过滤 NaN
    except (TypeError, ValueError):
        return default


def _net_norm(net) -> str:
    return re.sub(r"[^0-9A-Z]", "", str(net or "").upper())


def _net_sig(net) -> tuple:
    """网络名指纹：数字多重集 + 字母集合，用来把 3.3V / 3V3 / 33V 这类写法归一。"""
    s = str(net or "").upper()
    digits = "".join(sorted(ch for ch in s if ch.isdigit()))
    letters = "".join(sorted(set(ch for ch in s if "A" <= ch <= "Z")))
    return (digits, letters)


def _net_match(net, wanted) -> bool:
    """网络名宽松匹配：GND/3V3/3.3V/VCC3V3 这类写法差异都认。"""
    if not wanted:
        return False
    n = _net_norm(net)
    if not n:
        return False
    nsig = _net_sig(net)
    for w in wanted:
        wn = _net_norm(w)
        if not wn:
            continue
        if n == wn or n in wn or wn in n or nsig == _net_sig(w):
            return True
    return False


def _seg_hits(cx, cy, a, b, radius):
    """圆（via 铜盘）到线段的最短距离是否小于 radius。"""
    return _point_seg_dist(cx, cy, a, b) < radius


def via_in_pad(session_id: str, designators=None, nets=None, pads=None,
               via_hole: float = 12.0, via_diameter=None, min_diameter: float = 16.0,
               copper_clearance: float = 4.0, hole_gap: float = 8.0,
               dry_run: bool = False, rebuild: bool = True, data: dict | None = None) -> dict:
    """给密脚 IC 的电源/地焊盘确定性落 via-in-pad（过孔打在焊盘上，连到内层平面）。

    为什么不用编辑器自带扇出：v4.1.128 上 eda.pcb_Document.fanout(fanoutType=ViaInPad)
    对 LQFP48 返回 accepted=true 但一个孔都不落（实测过孔数不变），不可靠。这里用几何
    确定性落孔：先用请求直径，冲突就沿焊盘长边错位，再不行逐级缩径到 min_diameter。
    相邻异网焊盘（如 GND/3V3 紧挨）会自动朝相反偏移方向让开，避免短路。

    参数：
      designators  只处理这些器件位号，如 ["U1"]；None 表示全部
      nets         只处理这些网络的焊盘（宽松匹配），如 ["GND","3V3"]；None 时取板上平面网
      pads         精确指定 [[位号, 焊盘号], ...]；给了就优先于 designators/nets
      其它         via_hole 默认 12、via_diameter 默认从 24 起、min_diameter 16、
                   copper_clearance 4、hole_gap 8（同网过孔孔壁间距）
    返回 placed/skipped/counts；dry_run 只算不落；rebuild 落孔后重建铺铜。
    """
    data = data or snapshot(session_id)
    if "components" not in (data or {}):
        return {"ok": False, "error": "读板快照失败: " + str((data or {}).get("error") or data)}

    comps = data.get("components") or []
    lines = data.get("lines") or []
    vias = data.get("vias") or []

    # 全板焊盘表（含每个焊盘的矩形与所属位号）
    all_pads = []
    for comp in comps:
        desig = str(comp.get("designator") or "")
        for p in comp.get("pads") or []:
            rect = _pad_rect(p)
            w = rect["maxX"] - rect["minX"]
            h = rect["maxY"] - rect["minY"]
            all_pads.append({
                "designator": desig, "number": str(p.get("number") or ""),
                "net": p.get("net"), "x": _fnum(p.get("x")), "y": _fnum(p.get("y")),
                "rect": rect, "w": w, "h": h, "hole": _fnum(p.get("hole")),
            })

    # 目标焊盘
    if nets:
        want_nets = list(nets)
    else:
        try:
            want_nets = list(_plane_nets_for(data) or [])
        except Exception:  # noqa: BLE001
            want_nets = []
    desig_set = {str(d).upper() for d in (designators or [])}
    pinpoint = None
    if pads:
        pinpoint = {(str(a).upper(), str(b)) for a, b in pads}

    targets = []
    for ap in all_pads:
        if pinpoint is not None:
            if (ap["designator"].upper(), ap["number"]) not in pinpoint:
                continue
        else:
            if desig_set and ap["designator"].upper() not in desig_set:
                continue
            if not ap["net"]:
                continue
            if want_nets and not _net_match(ap["net"], want_nets):
                continue
        targets.append(ap)

    if not targets:
        return {"ok": True, "placed": [], "skipped": [], "counts": {"target": 0},
                "note": "没有命中目标焊盘（检查 designators/nets/pads）"}

    # 直径候选（从请求值逐级缩到 min）
    start = _fnum(via_diameter, 24.0) if via_diameter else 24.0
    min_d = _fnum(min_diameter, 16.0)
    cand_d = []
    d = start
    while d >= min_d - 1e-6:
        cand_d.append(round(d, 2))
        d -= 2.0
    if not cand_d:
        cand_d = [round(min_d, 2)]
    cand_d = sorted(set(cand_d), reverse=True)

    # 已存在过孔作为避让对象
    seen_vias = [{"net": v.get("net"), "x": _fnum(v.get("x")), "y": _fnum(v.get("y")),
                  "dia": _fnum(v.get("dia"), 24.0), "hole": _fnum(v.get("hole"), 12.0)}
                 for v in vias]

    def same_net(a, b):
        return bool(a) and bool(b) and str(a) == str(b)

    def cand_clear(cx, cy, net, dia, hole):
        r = dia / 2.0
        # 异网焊盘：圆盘到焊盘矩形 >= r + 间距
        for ap in all_pads:
            if ap["net"] and same_net(ap["net"], net):
                continue  # 同网焊盘允许相邻/重叠
            if _point_rect_dist((cx, cy), ap["rect"]) < r + copper_clearance - 1e-6:
                return False
        # 已有/已落过孔
        for sv in seen_vias:
            dist = math.hypot(cx - sv["x"], cy - sv["y"])
            if sv["net"] and same_net(sv["net"], net):
                if dist < (hole + sv["hole"]) / 2.0 + hole_gap - 1e-6:
                    return False
            else:
                if dist < r + sv["dia"] / 2.0 + copper_clearance - 1e-6:
                    return False
        # 异网走线（过孔贯穿所有铜层，逐层避让）
        for ln in lines:
            if ln.get("net") and same_net(ln.get("net"), net):
                continue
            a = ln.get("a") or [0, 0]
            b = ln.get("b") or [0, 0]
            w = _fnum(ln.get("w"), 8.0)
            if _point_seg_dist(cx, cy, (_fnum(a[0]), _fnum(a[1])), (_fnum(b[0]), _fnum(b[1]))) < r + w / 2.0 + copper_clearance - 1e-6:
                return False
        return True

    placed, skipped = [], []
    for tp in targets:
        net = tp["net"]
        if tp["hole"] > 0:
            skipped.append({"designator": tp["designator"], "number": tp["number"],
                            "net": net, "reason": "已是通孔焊盘，无需 via-in-pad"})
            continue
        # 焊盘长轴：竖直焊盘沿 Y 偏移，水平焊盘沿 X 偏移
        if tp["h"] >= tp["w"]:
            axis, long_half = "y", tp["h"] / 2.0
        else:
            axis, long_half = "x", tp["w"] / 2.0
        # 已有同网过孔落在焊盘范围（含偏移的 via-in-pad）-> 跳过
        had = False
        grown = _grow(tp["rect"], 2.0)
        for sv in seen_vias:
            if sv["net"] and same_net(sv["net"], net) and _point_rect_dist((sv["x"], sv["y"]), grown) <= 1e-9:
                had = True
                break
        if had:
            skipped.append({"designator": tp["designator"], "number": tp["number"],
                            "net": net, "reason": "焊盘上已有同网过孔"})
            continue

        chosen = None
        for dia in cand_d:
            step = dia / 2.0 + copper_clearance + 2.0
            max_off = max(0.0, long_half - dia / 2.0 - 1.0)
            offs = [0.0]
            k = 1
            while k * step <= max_off + 1e-6 and k <= 8:
                offs.append(k * step)
                offs.append(-k * step)
                k += 1
            for off in offs:
                cx = tp["x"] + (off if axis == "x" else 0.0)
                cy = tp["y"] + (off if axis == "y" else 0.0)
                if cand_clear(cx, cy, net, dia, via_hole):
                    chosen = (round(cx, 3), round(cy, 3), dia, round(off, 3))
                    break
            if chosen:
                break

        if not chosen:
            skipped.append({"designator": tp["designator"], "number": tp["number"], "net": net,
                            "reason": "焊盘太小或相邻异网铜过近，缩到最小直径仍无位置"})
            continue

        cx, cy, dia, off = chosen
        placed.append({"designator": tp["designator"], "number": tp["number"], "net": net,
                       "x": cx, "y": cy, "dia": dia, "hole": via_hole, "offset": off})
        seen_vias.append({"net": net, "x": cx, "y": cy, "dia": dia, "hole": via_hole})

    result = {
        "ok": True,
        "designators": sorted({p["designator"] for p in placed}),
        "placed": placed,
        "skipped": skipped,
        "counts": {"target": len(targets), "placed": len(placed), "skipped": len(skipped)},
        "nets": want_nets,
        "dry_run": bool(dry_run),
    }
    if dry_run or not placed:
        return result

    payload = [{"net": p["net"], "x": p["x"], "y": p["y"], "hole": p["hole"], "dia": p["dia"]}
               for p in placed]
    emit = _invoke(session_id, _EMIT % json.dumps({"segs": [], "vias": payload}, ensure_ascii=False), 120000)
    result["emit"] = emit
    v = emit if isinstance(emit, dict) else {}
    result["created"] = v.get("created")
    result["emit_failed"] = v.get("failed")
    if rebuild:
        try:
            _rebuild(session_id)
            result["rebuilt"] = True
        except Exception as exc:  # noqa: BLE001
            result["rebuilt"] = False
            result["rebuild_error"] = f"{type(exc).__name__}: {exc}"
    return result


# ---------------------------------------------------------------- 丝印文字 / 位号 / 挖槽

_CREATE_TEXTS = r"""
const items = %s;
const out = [];
for (const it of items) {
  try {
    const s = await eda.pcb_PrimitiveString.create(
      it.layer, it.x, it.y, it.text, it.font || 'default',
      it.font_size, it.line_width, it.align_mode, it.rotation,
      false, 0, false, false);
    const id = s.getState_PrimitiveId();
    let r = await eda.pcb_PrimitiveString.get(id);
    let bb = null;
    try { bb = await eda.pcb_Primitive.getPrimitivesBBox([id]); } catch (e) {}
    if (bb && it.cx !== undefined && it.cx !== null && it.cy !== undefined && it.cy !== null) {
      const dx = it.cx - (bb.minX + bb.maxX) / 2;
      const dy = it.cy - (bb.minY + bb.maxY) / 2;
      if (Math.abs(dx) > 0.01 || Math.abs(dy) > 0.01) {
        await eda.pcb_PrimitiveString.modify(id, {
          x: Number(r.getState_X()) + dx, y: Number(r.getState_Y()) + dy });
        r = await eda.pcb_PrimitiveString.get(id);
        try { bb = await eda.pcb_Primitive.getPrimitivesBBox([id]); } catch (e) {}
      }
    }
    out.push({ ok: true, id: id, text: it.text, layer: it.layer,
               x: r.getState_X(), y: r.getState_Y(), rotation: r.getState_Rotation(),
               bbox: bb ? { minX: bb.minX, minY: bb.minY, maxX: bb.maxX, maxY: bb.maxY } : null });
  } catch (e) {
    out.push({ ok: false, text: it.text, error: String(e && e.message || e) });
  }
}
if (out.some(o => o.ok)) await eda.pcb_Document.save();
return out;
"""

_PLACE_TEXT_JS = r"""
const items = %s;
const all = new Map();
for (const ly of [3, 4]) {
  try {
    for (const a of (await eda.pcb_PrimitiveAttribute.getAll(undefined, ly)) || []) {
      all.set(a.getState_PrimitiveId(), { kind: 'attr', o: a });
    }
  } catch (e) {}
  try {
    for (const s of (await eda.pcb_PrimitiveString.getAll(ly)) || []) {
      all.set(s.getState_PrimitiveId(), { kind: 'text', o: s });
    }
  } catch (e) {}
}
async function getObj(rec, id) {
  return rec.kind === 'attr' ? await eda.pcb_PrimitiveAttribute.get(id)
                             : await eda.pcb_PrimitiveString.get(id);
}
async function modifyObj(rec, id, prop) {
  return rec.kind === 'attr' ? await eda.pcb_PrimitiveAttribute.modify(id, prop)
                             : await eda.pcb_PrimitiveString.modify(id, prop);
}
const out = [];
for (const it of items) {
  const rec = all.get(it.id);
  if (!rec) { out.push({ id: it.id, ok: false, error: '找不到文字' }); continue; }
  try {
    const prop = {};
    if (it.rotation !== undefined && it.rotation !== null) {
      const cur = Number(rec.o.getState_Rotation() || 0);
      const curN = ((cur %% 360) + 360) %% 360;
      const wantN = ((it.rotation %% 360) + 360) %% 360;
      if (Math.abs(curN - wantN) > 0.5) prop.rotation = it.rotation;
    }
    if (it.font_size !== undefined && it.font_size !== null) prop.fontSize = it.font_size;
    if (it.line_width !== undefined && it.line_width !== null) prop.lineWidth = it.line_width;
    if (Object.keys(prop).length) await modifyObj(rec, it.id, prop);
    let r = await getObj(rec, it.id);
    let bb = null;
    try { bb = await eda.pcb_Primitive.getPrimitivesBBox([it.id]); } catch (e) {}
    if (bb && it.cx !== undefined && it.cx !== null && it.cy !== undefined && it.cy !== null) {
      const dx = it.cx - (bb.minX + bb.maxX) / 2;
      const dy = it.cy - (bb.minY + bb.maxY) / 2;
      if (Math.abs(dx) > 0.01 || Math.abs(dy) > 0.01) {
        await modifyObj(rec, it.id, { x: Number(r.getState_X()) + dx, y: Number(r.getState_Y()) + dy });
        r = await getObj(rec, it.id);
        try { bb = await eda.pcb_Primitive.getPrimitivesBBox([it.id]); } catch (e) {}
      }
    }
    let outFs = null;
    try { outFs = r.getState_FontSize ? Number(r.getState_FontSize()) : null; } catch (e) {}
    out.push({ id: it.id, ok: true, designator: it.designator || null,
               font_size: outFs,
               x: r.getState_X(), y: r.getState_Y(), rotation: r.getState_Rotation(),
               bbox: bb ? { minX: bb.minX, minY: bb.minY, maxX: bb.maxX, maxY: bb.maxY } : null });
  } catch (e) {
    out.push({ id: it.id, ok: false, error: String(e && e.message || e) });
  }
}
if (out.some(o => o.ok)) await eda.pcb_Document.save();
return out;
"""

_CUTOUT_JS = r"""
const items = %s;
const out = [];
for (const it of items) {
  try {
    const poly = eda.pcb_MathPolygon.createPolygon(it.path);
    const pl = await eda.pcb_PrimitivePolyline.create('', 11, poly, it.width || 10, false);
    out.push({ ok: true, id: pl.getState_PrimitiveId() });
  } catch (e) {
    out.push({ ok: false, error: String(e && e.message || e) });
  }
}
if (out.some(o => o.ok)) await eda.pcb_Document.save();
return out;
"""

_HOLES_JS = r"""
const items = %s;
const out = [];
for (const it of items) {
  try {
    const pd = await eda.pcb_PrimitivePad.create(12, '', it.x, it.y, 0,
      ['ELLIPSE', it.pad_dia, it.pad_dia], '', ['ROUND', it.hole_dia],
      0, 0, 0, !!it.plated, 0);
    out.push({ ok: true, id: pd.getState_PrimitiveId(), x: it.x, y: it.y });
  } catch (e) {
    out.push({ ok: false, x: it.x, y: it.y, error: String(e && e.message || e) });
  }
}
if (out.some(o => o.ok)) await eda.pcb_Document.save();
return out;
"""


def _pad_rect_util(p: dict) -> dict:
    w, h = _shape_wh(p)
    return {"minX": p["x"] - w / 2.0, "minY": p["y"] - h / 2.0,
            "maxX": p["x"] + w / 2.0, "maxY": p["y"] + h / 2.0}


def _grow(r: dict, m: float) -> dict:
    return {"minX": r["minX"] - m, "minY": r["minY"] - m,
            "maxX": r["maxX"] + m, "maxY": r["maxY"] + m}


def _rect_at(cx: float, cy: float, w: float, h: float) -> dict:
    return {"minX": cx - w / 2.0, "minY": cy - h / 2.0,
            "maxX": cx + w / 2.0, "maxY": cy + h / 2.0}


def _hits_any(rect: dict, obstacles: list, tol: float = 0.0) -> bool:
    for o in obstacles:
        if _rect_overlap(rect, o, tol=tol):
            return True
    return False


def _inside_box(rect: dict, box: dict | None, margin: float) -> bool:
    if not box:
        return True
    return (rect["minX"] >= box["minX"] + margin and rect["minY"] >= box["minY"] + margin
            and rect["maxX"] <= box["maxX"] - margin and rect["maxY"] <= box["maxY"] - margin)


def _fixed_obstacles(data: dict, grow: float = 4.0) -> list[dict]:
    """文字摆放要避开的固定障碍：过孔、挖槽、安装孔/通孔（挪不动的图元）。"""
    out = []
    for v in data.get("vias") or []:
        try:
            vr = float(v.get("dia") or 24.0) / 2.0
            out.append(_grow(_rect_at(float(v["x"]), float(v["y"]), vr * 2, vr * 2), grow))
        except (KeyError, TypeError, ValueError):
            continue
    for fe in (data.get("cutouts") or []) + (data.get("holes") or []):
        bb = fe.get("bbox")
        if bb:
            try:
                out.append(_grow({k: float(bb[k]) for k in ("minX", "minY", "maxX", "maxY")}, grow))
            except (KeyError, TypeError, ValueError):
                pass
    return out


def _text_size(s: dict) -> tuple[float, float]:
    """文字在 rotation=0 时的宽高（由当前 bbox 还原，rot 90 时宽高互换）。"""
    bb = s.get("bbox")
    if not bb:
        return 45.0, 45.0
    w = float(bb["maxX"]) - float(bb["minX"])
    h = float(bb["maxY"]) - float(bb["minY"])
    try:
        rot = float(s.get("rotation") or 0) % 180.0
    except (TypeError, ValueError):
        rot = 0.0
    if 45.0 <= rot <= 135.0:
        return h, w
    return w, h


def add_texts(session_id: str, texts: list[dict]) -> dict:
    """在 PCB 丝印层创建文字（默认顶层丝印层 3），可指定中心 cx/cy/旋转/字号。"""
    cleaned = []
    for it in texts or []:
        if not isinstance(it, dict):
            continue
        txt = str(it.get("text") or "").strip()
        if not txt:
            continue
        try:
            rec = {"text": txt, "x": float(it.get("x") or 0.0), "y": float(it.get("y") or 0.0)}
        except (TypeError, ValueError):
            continue
        try:
            layer = int(it.get("layer") or SILK_TOP)
        except (TypeError, ValueError):
            layer = SILK_TOP
        rec["layer"] = layer if layer in (SILK_TOP, SILK_BOTTOM) else SILK_TOP
        rec["font"] = str(it.get("font") or "default")
        try:
            fs = float(it.get("font_size") or 45.0)
        except (TypeError, ValueError):
            fs = 45.0
        rec["font_size"] = fs
        try:
            rec["line_width"] = float(it.get("line_width") or max(3.0, fs * 0.14))
        except (TypeError, ValueError):
            rec["line_width"] = max(3.0, fs * 0.14)
        try:
            rec["align_mode"] = int(it.get("align_mode") or 3)
        except (TypeError, ValueError):
            rec["align_mode"] = 3
        try:
            rec["rotation"] = float(it.get("rotation") or 0.0)
        except (TypeError, ValueError):
            rec["rotation"] = 0.0
        for key in ("cx", "cy"):
            if it.get(key) is not None and it.get(key) != "":
                try:
                    rec[key] = float(it[key])
                except (TypeError, ValueError):
                    pass
        cleaned.append(rec)
    if not cleaned:
        raise RuntimeError("texts 为空")
    res = _invoke(session_id, _CREATE_TEXTS % json.dumps(cleaned, ensure_ascii=False), 240000) or []
    created = [r for r in res if isinstance(r, dict) and r.get("ok")]
    failed = [r for r in res if isinstance(r, dict) and not r.get("ok")]
    return {"created": created, "failed": failed, "count": len(created)}


_RESIZE_PADS_JS = r"""
const items = %s;
async function getPad(id) {
  try { return await eda.pcb_PrimitivePad.get(id); } catch (e) {
    const all = await eda.pcb_PrimitivePad.getAll();
    return (all || []).find(x => x.getState_PrimitiveId() === id) || null;
  }
}
const out = [];
for (const it of items) {
  try {
    const p = await getPad(it.id);
    if (!p) throw new Error('找不到焊盘 ' + it.id);
    const old = p.getState_Pad();
    if (!Array.isArray(old) || old.length < 3) throw new Error('焊盘形状为空或格式不支持');
    const kind = String(old[0]);
    let neu;
    if (kind === 'RECT') {
      neu = [kind, it.w, it.h, Math.min(Number(old[3] || 0), Math.min(it.w, it.h) / 2)];
    } else if (kind === 'ELLIPSE' || kind === 'OBLONG' || kind === 'REGULAR_POLYGON') {
      neu = [kind, it.w, it.h].concat(old.slice(3));
    } else {
      throw new Error('不支持的焊盘形状: ' + kind);
    }
    await eda.pcb_PrimitivePad.modify(it.id, { pad: neu });
    const r = await getPad(it.id);
    out.push({ ok: true, id: it.id, designator: it.designator || '', number: it.number,
               old: old, pad: r ? r.getState_Pad() : neu });
  } catch (e) {
    out.push({ ok: false, id: it.id, designator: it.designator || '', number: it.number,
               error: String(e && e.message || e) });
  }
}
if (out.some(o => o.ok)) await eda.pcb_Document.save();
return out;
"""

_DELETE_STRINGS_JS = r"""
const ids = %s;
const out = { removed: [], failed: [] };
for (const id of ids) {
  try {
    const ok = await eda.pcb_PrimitiveString.delete([id]);
    if (ok === false) out.failed.push({ id: id, error: 'delete 返回 false' });
    else out.removed.push(id);
  } catch (e) {
    out.failed.push({ id: id, error: String(e && e.message || e) });
  }
}
if (out.removed.length) await eda.pcb_Document.save();
return out;
"""

_DELETE_VIAS_JS = r"""
const ids = %s;
const out = { removed: [], failed: [] };
for (const id of ids) {
  try {
    const ok = await eda.pcb_PrimitiveVia.delete([id]);
    if (ok === false) out.failed.push({ id: id, error: 'delete 返回 false' });
    else out.removed.push(id);
  } catch (e) {
    out.failed.push({ id: id, error: String(e && e.message || e) });
  }
}
if (out.removed.length) await eda.pcb_Document.save();
return out;
"""


_AUTOROUTE_START_JS = r"""
const A = %s;
const job = await eda.pcb_Document.startAutoRouting({
  RoutingNets: A.nets,
  existingPrimitiveMode: A.remove ? EPCB_AutoRoutingExistingPrimitiveMode.REMOVE : EPCB_AutoRoutingExistingPrimitiveMode.KEEP,
  optimization: (A.opt === 'COMPLETION') ? EPCB_AutoRoutingOptimization.COMPLETION : ((A.opt === 'FASTER') ? EPCB_AutoRoutingOptimization.FASTER : EPCB_AutoRoutingOptimization.ULTRA_FAST),
  cornerStyle: EPCB_AutoRoutingCornerStyle.DEGREE_45,
  layers: A.layers,
  engineConfig: { rounds: A.rounds, pfPasses: A.pf, keepExisting: !A.remove }
});
return job;
"""
_AUTOROUTE_STATUS_JS = r"return await eda.pcb_Document.getAutoJobStatus(%s);"
_AUTOROUTE_LOG_JS = r"return await eda.pcb_Document.getAutoJobLog(%s);"


def autoroute(session_id: str, nets=None, existing: str = "keep", optimization: str = "ULTRA_FAST",
              rounds: int = 1, pf_passes: int = 4, layers=(1, 2), timeout_s: float = 1500,
              poll_s: float = 3) -> dict:
    """封装嘉立创 EDA 内置自动布线器（startAutoRouting 任务模型，只在任务 completed 时写回几何）。

    existing='keep' 保留既有走线只补布；'remove' 先拆 RoutingNets 旧走线再重布（仅任务成功才提交，
    失败/超时不改动板子）。optimization 取 ULTRA_FAST / COMPLETION / FASTER。注意：内置布线器会在
    焊盘上生成泪滴（teardrop），REMOVE 全板重布常和既有泪滴产生 TearDrop-to-Track 间距告警，
    KEEP 增量补布更稳。返回 job 状态、进度与日志。
    """
    nets = [str(n) for n in (nets or [])]
    spec = {"nets": nets, "remove": str(existing).lower() == "remove",
            "opt": str(optimization or "ULTRA_FAST").upper(), "rounds": int(rounds),
            "pf": int(pf_passes), "layers": list(layers)}
    st = _invoke(session_id, _AUTOROUTE_START_JS % json.dumps(spec, ensure_ascii=False), 120000) or {}
    job = st.get("jobId") or (st.get("job") or {}).get("jobId")
    out = {"job_id": job, "state": None, "completed": False, "progress": None,
           "logs": [], "start": st, "requested_nets": nets, "existing": spec["remove"] and "remove" or "keep"}
    if not job:
        out["error"] = "未拿到 jobId"
        return out
    t0 = time.time()
    while time.time() - t0 < float(timeout_s):
        _abort_check()
        s = _invoke(session_id, _AUTOROUTE_STATUS_JS % json.dumps(job), 30000) or {}
        state = str(s.get("state") or "").lower()
        out["state"] = state
        out["progress"] = s.get("progress")
        if state and state not in ("running", "pending", "queued", "in_progress", "busy"):
            break
        time.sleep(poll_s)
    try:
        lg = _invoke(session_id, _AUTOROUTE_LOG_JS % json.dumps(job), 60000) or {}
        out["logs"] = [e.get("message") for e in (lg.get("logs") or [])]
    except Exception as exc:  # noqa: BLE001 - 日志取不到不影响结果
        out["log_error"] = str(exc)
    out["completed"] = out.get("state") == "completed"
    return out


def label_connector_pins(session_id: str, data: dict | None = None, apply: bool = True) -> dict:
    """给连接器（J/CN/P/USB/CON/HDR/XH 前缀）的所有网络焊盘加网络名丝印。

    包括电源/地焊盘（VCC/VDD/VBUS/VBAT/GND 等）：排针的 GND 脚也要标出来，
    使用者才能一眼看出这个排针每个脚是电源、地还是信号、排针整体怎么接。
    已有同名、同层、靠近该焊盘或落在连接器外框内的文字不重复加。新文字选在焊盘
    或连接器外框旁的空位（不压焊盘/丝印线/已有文字、不出板框），默认字号 25。
    """
    data = data or snapshot(session_id)
    if not isinstance(data, dict) or not data.get("components"):
        return {"planned": [], "existing": 0, "created": 0, "items": [], "failed": []}
    try:
        box = board_box(session_id)
    except Exception:
        box = None
    comps = data.get("components") or []
    silk = data.get("silk") or []
    pads = [(p, c["designator"]) for c in comps for p in c.get("pads", []) if p.get("net")]
    pad_rects = [_pad_rect_util(p) for p, _ in pads]
    fixed_rects = _fixed_obstacles(data, 6.0)
    line_rects, text_items = [], []
    for s in silk:
        bb = s.get("bbox")
        if not bb:
            continue
        if s.get("kind") in ("text", "attr"):
            text_items.append(s)
        else:
            line_rects.append(bb)
    comp_rects = [c["bbox"] for c in comps if c.get("bbox")]
    placed_rects: list[dict] = []
    plans = []
    existing = 0
    fs = float(PIN_LABEL_FONT)
    lw = max(3.0, round(fs * 0.16, 1))
    for c in sorted(comps, key=lambda x: str(x.get("designator"))):
        _abort_check()
        des = str(c.get("designator") or "")
        if _designator_prefix(des) not in PIN_LABEL_PREFIXES:
            continue
        cbox = c.get("bbox")
        if not cbox:
            continue
        for p in [q for q in c.get("pads", []) if q.get("net")]:
            net = str(p["net"])
            pra = _pad_rect_util(p)
            try:
                pl = int(p.get("layer") or 1)
            except (TypeError, ValueError):
                pl = 1
            layer = SILK_BOTTOM if pl == 2 else SILK_TOP
            have = False
            for s in text_items:
                if str(s.get("text") or "").strip().lower() != net.strip().lower():
                    continue
                if int(s.get("layer") or SILK_TOP) != layer:
                    continue
                sbb = s.get("bbox")
                if not sbb:
                    continue
                if _rect_gap(sbb, pra) <= PIN_LABEL_MAX_DIST + 0.01:
                    have = True
                    break
            if have:
                existing += 1
                continue
            tw = max(fs * 0.75, len(net) * fs * 0.68)
            th = fs
            obs_pads = [_grow(r, 6.0) for r in pad_rects]
            obs_silk = [_grow(r, 3.0) for r in line_rects]
            obs_text = [_grow(s["bbox"], 3.0) for s in text_items if s.get("bbox")]
            obs_comp = [_grow(r, 2.0) for r in comp_rects]
            best = None
            for rot, (w, h) in ((0.0, (tw, th)), (90.0, (th, tw))):
                for gap in (8.0, 16.0, 26.0, 40.0):
                    cands = [
                        (p["x"], cbox["minY"] - gap - h / 2.0),
                        (p["x"], cbox["maxY"] + gap + h / 2.0),
                        (cbox["minX"] - gap - w / 2.0, p["y"]),
                        (cbox["maxX"] + gap + w / 2.0, p["y"]),
                        (p["x"], pra["minY"] - gap - h / 2.0),
                        (p["x"], pra["maxY"] + gap + h / 2.0),
                        (pra["minX"] - gap - w / 2.0, p["y"]),
                        (pra["maxX"] + gap + w / 2.0, p["y"]),
                    ]
                    for cx, cy in cands:
                        rect = _rect_at(cx, cy, w, h)
                        if not _inside_box(rect, box, 6.0):
                            continue
                        if _hits_any(rect, obs_pads) or _hits_any(rect, obs_silk) \
                                or _hits_any(rect, obs_text) or _hits_any(rect, obs_comp) \
                                or _hits_any(rect, fixed_rects) \
                                or _hits_any(rect, placed_rects):
                            continue
                        near = _rect_gap(rect, pra) <= PIN_LABEL_MAX_DIST
                        if not near:
                            continue
                        score = math.hypot(cx - p["x"], cy - p["y"]) + gap * 1.5 + (80.0 if rot else 0.0)
                        if best is None or score < best[0]:
                            best = (score, cx, cy, rot, rect)
            if best is None:
                continue
            _, cx, cy, rot, rect = best
            placed_rects.append(_grow(rect, 2.0))
            plans.append({"designator": des, "pad": p.get("number"), "net": net,
                          "layer": layer, "rotation": rot, "cx": round(cx, 2), "cy": round(cy, 2),
                          "bbox": _bbox_out(rect)})
    result = {"planned": plans, "existing": existing, "created": 0, "items": [], "failed": []}
    if plans and apply:
        payload = []
        for it in plans:
            w, h = ((it["bbox"]["maxX"] - it["bbox"]["minX"]), (it["bbox"]["maxY"] - it["bbox"]["minY"]))
            payload.append({
                "text": it["net"], "layer": it["layer"], "font": "default",
                "font_size": fs, "line_width": lw, "align_mode": 3,
                "rotation": it["rotation"],
                "x": round(it["cx"] - w / 2.0, 2), "y": round(it["cy"] - h / 2.0, 2),
                "cx": it["cx"], "cy": it["cy"],
            })
        res = add_texts(session_id, payload)
        result["created"] = res.get("count", 0)
        result["items"] = res.get("created", [])
        result["failed"] = res.get("failed", [])
    return result


def _designator_cands(comp: dict, w: float, h: float):
    bb = comp["bbox"]
    cx = (bb["minX"] + bb["maxX"]) / 2.0
    cy = (bb["minY"] + bb["maxY"]) / 2.0
    out = []
    for gap in (6.0, 12.0, 20.0, 32.0, 48.0):
        ys_b = bb["minY"] - gap - h / 2.0
        ys_t = bb["maxY"] + gap + h / 2.0
        xs_l = bb["minX"] - gap - w / 2.0
        xs_r = bb["maxX"] + gap + w / 2.0
        xs = [bb["minX"] + w / 2.0, cx, bb["maxX"] - w / 2.0]
        ys = [bb["minY"] + h / 2.0, cy, bb["maxY"] - h / 2.0]
        for x in xs:
            out.append((x, ys_b, gap))
            out.append((x, ys_t, gap))
        for y in ys:
            out.append((xs_l, y, gap))
            out.append((xs_r, y, gap))
    return out


def place_designators(session_id: str, data: dict | None = None, apply: bool = True,
                      task_id: str | None = None) -> dict:
    """把位号文字摆到所属器件外框旁边（不压焊盘/丝印线/别的文字、不出板框、距离 ≤ 上限）。

    只处理 Designator 属性字；已经干净且贴在本器件旁的保持不动。挪动时优先 rot=0，
    放不下再试 rot=90；空间放不下时自动逐级缩小字号（较大字号优先），返回 moved / unresolved。
    """
    if task_id is not None:
        with _task_scope(task_id):
            return place_designators(session_id, data=data, apply=apply, task_id=None)
    _abort_check()
    data = data or snapshot(session_id)
    if not isinstance(data, dict) or not data.get("components"):
        return {"count": 0, "moved": [], "planned": [], "skipped": 0, "unresolved": []}
    try:
        box = board_box(session_id)
    except Exception:
        box = None
    comps = data.get("components") or []
    silk = data.get("silk") or []
    comp_by_des = {str(c.get("designator")): c for c in comps}
    pad_rects = [_pad_rect_util(p) for c in comps for p in c.get("pads", [])]
    fixed_rects = _fixed_obstacles(data, 4.0)
    line_rects, text_items = [], []
    for s in silk:
        bb = s.get("bbox")
        if not bb:
            continue
        if s.get("kind") in ("text", "attr"):
            text_items.append(s)
        else:
            line_rects.append(bb)
    des_items = []
    for s in silk:
        if s.get("kind") != "attr" or s.get("key") != "Designator":
            continue
        txt = str(s.get("text") or "").strip()
        owner = None
        for c in comps:
            if s.get("parent") and c.get("id") == s["parent"]:
                owner = str(c.get("designator"))
                break
        if owner is None and txt in comp_by_des:
            owner = txt
        if owner and owner in comp_by_des and s.get("bbox"):
            des_items.append((owner, s))

    moved, skipped, unresolved = [], 0, []
    payload = []
    # 逐条处理；已移动/保留的文字外框实时更新到占用表
    cur_text_rects = {s.get("id"): dict(s["bbox"]) for s in text_items if s.get("id")}
    for owner, s in des_items:
        _abort_check()
        comp = comp_by_des[owner]
        sid_ = s.get("id")
        bb = dict(s["bbox"])
        tw, th = _text_size(s)
        try:
            rot = float(s.get("rotation") or 0) % 360.0
        except (TypeError, ValueError):
            rot = 0.0
        rot_bad = not (rot <= 0.5 or abs(rot - 90.0) <= 0.5)
        outside = (not _inside_box(bb, box, 2.0))
        gap_own = _rect_gap(bb, comp["bbox"])
        collides = False
        if _hits_any(bb, pad_rects, tol=0.5) or _hits_any(bb, line_rects, tol=0.5):
            collides = True
        if not collides:
            for o in text_items:
                if o.get("id") == sid_:
                    continue
                orb = cur_text_rects.get(o.get("id")) or o.get("bbox")
                if orb and _rect_overlap(bb, orb, tol=1.0):
                    collides = True
                    break
        if not collides:
            for c in comps:
                if c.get("designator") == owner:
                    continue
                if c.get("bbox") and _rect_overlap(bb, c["bbox"], tol=1.0):
                    collides = True
                    break
        need = (rot_bad or outside or gap_own > DESIGNATOR_MAX_GAP + 0.01 or collides)
        if not need:
            skipped += 1
            continue
        obs_pads = [_grow(r, 3.0) for r in pad_rects]
        obs_lines = [_grow(r, 2.0) for r in line_rects]
        obs_text = [_grow(cur_text_rects.get(o.get("id")) or o["bbox"], 2.0)
                    for o in text_items if o.get("id") != sid_ and (cur_text_rects.get(o.get("id")) or o.get("bbox"))]
        obs_comp = [_grow(c["bbox"], 2.0) for c in comps
                    if c.get("designator") != owner and c.get("bbox")]
        try:
            cur_fs = float(s.get("font_size") or 45.0)
        except (TypeError, ValueError):
            cur_fs = 45.0
        if not math.isfinite(cur_fs) or cur_fs <= 0:
            cur_fs = 45.0
        try:
            cur_lw = float(s.get("line_width") or max(3.0, cur_fs * 0.14))
        except (TypeError, ValueError):
            cur_lw = max(3.0, cur_fs * 0.14)
        if not math.isfinite(cur_lw) or cur_lw <= 0:
            cur_lw = max(3.0, cur_fs * 0.14)
        best = None
        chosen_fs = cur_fs
        # 字号从当前值逐级缩小，取能放下的最大字号（大字号优先可读性）
        for scale_idx, scale in enumerate(DESIGNATOR_FONT_SCALES):
            fs = cur_fs * scale
            if scale_idx > 0 and fs < DESIGNATOR_MIN_FONT - 1e-6:
                continue
            w0, h0 = tw * scale, th * scale
            for rtry, (w, h) in ((0.0, (w0, h0)), (90.0, (h0, w0))):
                for cx, cy, gap in _designator_cands(comp, w, h):
                    rect = _rect_at(cx, cy, w, h)
                    if not _inside_box(rect, box, 6.0):
                        continue
                    if _hits_any(rect, obs_pads) or _hits_any(rect, obs_lines) \
                            or _hits_any(rect, obs_text) or _hits_any(rect, obs_comp) \
                            or _hits_any(rect, fixed_rects):
                        continue
                    if _rect_gap(rect, comp["bbox"]) > DESIGNATOR_MAX_GAP:
                        continue
                    ccx = (comp["bbox"]["minX"] + comp["bbox"]["maxX"]) / 2.0
                    ccy = (comp["bbox"]["minY"] + comp["bbox"]["maxY"]) / 2.0
                    score = math.hypot(cx - ccx, cy - ccy) + gap * 1.2 + (60.0 if rtry else 0.0)
                    if best is None or score < best[0]:
                        best = (score, cx, cy, rtry, rect)
            if best is not None:
                chosen_fs = fs
                break
        if best is None:
            unresolved.append({"designator": owner, "id": sid_,
                               "gap_mil": round(gap_own, 1)})
            continue
        _, cx, cy, rtry, rect = best
        cur_text_rects[sid_] = rect
        lw = max(2.0, cur_lw * chosen_fs / cur_fs)
        moved.append({"designator": owner, "id": sid_, "rotation": rtry,
                      "font_size": round(chosen_fs, 1), "line_width": round(lw, 2),
                      "cx": round(cx, 2), "cy": round(cy, 2), "bbox": _bbox_out(rect)})
        payload.append({"id": sid_, "designator": owner, "cx": round(cx, 2),
                        "cy": round(cy, 2), "rotation": rtry,
                        "font_size": round(chosen_fs, 2), "line_width": round(lw, 2)})
    applied = []
    if payload and apply:
        res = _invoke(session_id, _PLACE_TEXT_JS % json.dumps(payload, ensure_ascii=False), 240000) or []
        applied = [r for r in res if isinstance(r, dict) and r.get("ok")]
    return {"count": len(applied) if apply else len(payload), "moved": applied if apply else moved,
            "planned": moved, "skipped": skipped, "unresolved": unresolved}


def add_cutout(session_id: str, rect: dict | None = None, outline: list | None = None,
               width: float = 10.0) -> dict:
    """在板框层(11)画内部闭合轮廓，作为挖槽（板内开孔）。rect={x,y,w,h} 或 outline=[[x,y],...]。"""
    if rect:
        try:
            x, y = float(rect["x"]), float(rect["y"])
            w, h = float(rect["w"]), float(rect["h"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"rect 需要 x/y/w/h: {exc}")
        if w <= 0 or h <= 0:
            raise RuntimeError("rect 的 w/h 必须大于 0")
        path = [x, y, "L", x + w, y, x + w, y + h, x, y + h, x, y]
    elif outline:
        pts = []
        for pt in outline:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                try:
                    pts.append([float(pt[0]), float(pt[1])])
                except (TypeError, ValueError):
                    continue
        if len(pts) < 3:
            raise RuntimeError("outline 至少需要 3 个点")
        if pts[0] != pts[-1]:
            pts.append(pts[0])
        path = [pts[0][0], pts[0][1], "L"]
        for pt in pts[1:]:
            path += [pt[0], pt[1]]
    else:
        raise RuntimeError("rect 和 outline 至少给一个")
    res = _invoke(session_id, _CUTOUT_JS % json.dumps(
        [{"path": path, "width": float(width)}], ensure_ascii=False), 120000) or []
    created = [r for r in res if isinstance(r, dict) and r.get("ok")]
    failed = [r for r in res if isinstance(r, dict) and not r.get("ok")]
    return {"created": created, "failed": failed, "count": len(created)}


def add_holes(session_id: str, holes: list[dict]) -> dict:
    """在板内加安装孔/定位孔（多层 12 的非网络焊盘圆孔）。"""
    cleaned = []
    for it in holes or []:
        if not isinstance(it, dict):
            continue
        try:
            x, y = float(it.get("x")), float(it.get("y"))
        except (TypeError, ValueError):
            continue
        try:
            hole_dia = float(it.get("hole_diameter") or it.get("hole") or 126.0)
        except (TypeError, ValueError):
            hole_dia = 126.0
        if hole_dia <= 0:
            continue
        plated = bool(it.get("plated", False))
        try:
            pad_dia = float(it.get("pad_diameter") or (hole_dia + (60.0 if plated else 0.0)))
        except (TypeError, ValueError):
            pad_dia = hole_dia + (60.0 if plated else 0.0)
        pad_dia = max(pad_dia, hole_dia)
        cleaned.append({"x": x, "y": y, "hole_dia": hole_dia, "pad_dia": pad_dia, "plated": plated})
    if not cleaned:
        raise RuntimeError("holes 为空")
    res = _invoke(session_id, _HOLES_JS % json.dumps(cleaned, ensure_ascii=False), 180000) or []
    created = [r for r in res if isinstance(r, dict) and r.get("ok")]
    failed = [r for r in res if isinstance(r, dict) and not r.get("ok")]
    return {"created": created, "failed": failed, "count": len(created)}


def _pad_touches_net_copper(pad, lines, vias, tol=1.0):
    """增量用：焊盘是否已经和同网既有走线/过孔接触（接触就不再补 stub）。"""
    w, h = _shape_wh(pad)
    rect = {"minX": pad["x"] - w / 2.0, "minY": pad["y"] - h / 2.0,
            "maxX": pad["x"] + w / 2.0, "maxY": pad["y"] + h / 2.0}
    try:
        pl = int(pad.get("layer") or 1)
    except (TypeError, ValueError):
        pl = 1
    net = pad.get("net")
    for ln in lines or []:
        if ln.get("net") != net:
            continue
        try:
            if int(ln.get("layer") or 0) != pl:
                continue
            a, b = ln["a"], ln["b"]
        except (KeyError, TypeError, ValueError):
            continue
        if _seg_rect_dist(a, b, rect) <= float(ln.get("w") or TRACK) / 2.0 + tol:
            return True
    for v in vias or []:
        if v.get("net") != net:
            continue
        try:
            pt = (float(v["x"]), float(v["y"]))
        except (KeyError, TypeError, ValueError):
            continue
        if _point_rect_dist(pt, rect) <= float(v.get("dia") or 24.0) / 2.0 + tol:
            return True
    return False


def route_board(session_id: str, task_id: str | None = None, **opts) -> dict:
    """给当前 PCB 布线：默认只走两层；不再「布不通就自动升四层」。

    升四层会改内层平面、影响整板，只有显式 layers=4（且调用方须先征得用户同意）才走四层。
    两层模式：地网靠表层 GND 铺铜 + 地过孔连通；VCC3V3/VDD 等电源网在表层用
    20~40mil 线宽直接连线（不打过孔绕底层/内层，避免破坏地平面），不打孔走平面。
    四层模式（显式 layers=4 时）：内层铺 GND 平面 + 主电源平面，电源/地 SMD 焊盘
    打短线+过孔接平面。收尾统一文字方向、给连接器焊盘加网络名丝印、把位号贴到器件旁。
    布不通时默认自动小幅调整相关器件位置（auto_adjust_layout=false 可关）；支持任务中止。
    增量模式：`nets=[...]` 只布这些网络；`ripup_nets=[...]` 只拆这些网络的旧走线/过孔；
    其它网络既有走线/过孔当作障碍避让（同网可接续），不自动升层、不改顶层铺铜/缝合过孔/
    丝印文字/位号，只补被拆网络与新布局涉及的电源地短线。
    """
    if task_id is not None:
        with _task_scope(task_id):
            return route_board(session_id, task_id=None, **opts)
    _abort_check()
    only_nets = _as_net_list(opts.get("nets"))
    ripup_nets = _as_net_list(opts.get("ripup_nets"))
    if not only_nets and ripup_nets:
        only_nets = list(ripup_nets)
    incremental = bool(only_nets or ripup_nets or opts.get("incremental"))
    finish = opts.get("finish")
    if finish is None:
        finish = not incremental
    keep_existing = opts.get("keep_existing")
    if keep_existing is None:
        keep_existing = not bool(opts.get("clear_existing"))
    cleared = None
    ripped = None
    pre_clear_nets: set[str] = set()
    if opts.get("clear_existing"):
        # 清板前先记下原本有走线/过孔的网络，事后核对哪些被清掉却没重布（3V3/5V 踩过这个坑）
        try:
            pre = snapshot(session_id)
            for l in pre.get("lines") or []:
                n = str(l.get("net") or "")
                if n:
                    pre_clear_nets.add(n)
            for v in pre.get("vias") or []:
                n = str(v.get("net") or "")
                if n:
                    pre_clear_nets.add(n)
        except Exception:  # noqa: BLE001
            pass
        cleared = _invoke(session_id, _CLEAR, 600000)
    board = board_box(session_id)
    if not board:
        raise RuntimeError("PCB 没有板框（BOARD_OUTLINE 层 11 的 Polyline），先画板框再布线")
    if opts.get("adjust_drc_rules", not incremental):
        set_drc_clearance(session_id, float(opts.get("clearance", CLEAR)))
    opts.setdefault("box", board)
    data = snapshot(session_id)

    def _collect_keepouts(cur_data):
        kos = []
        kboxes = []
        # 晶振下方禁布：按 X1 的包围盒外扩
        for comp in cur_data["components"]:
            if opts.get("crystal_designator", "X1") == comp["designator"]:
                bb = comp["bbox"]
                kos.append({"box": [bb["minX"] - 40, bb["minY"] - 40, bb["maxX"] + 40, bb["maxY"] + 40]})
        # 电感/磁珠下方禁止区域：不走线、不过孔、铺铜避开
        for comp in cur_data["components"]:
            if _is_inductor(comp["designator"]):
                body = _inductor_body_rect(comp)
                ko_box = [body["minX"], body["minY"], body["maxX"], body["maxY"]]
                kos.append({"box": ko_box, "all_nets": True})
                kboxes.append({"name": "KEEPOUT_" + comp["designator"], "box": ko_box})
        # 板内挖槽和安装孔/通孔下方同样禁止走线过孔
        for fe in (cur_data.get("cutouts") or []) + (cur_data.get("holes") or []):
            bb = fe.get("bbox")
            if not bb:
                continue
            kos.append({"box": [bb["minX"], bb["minY"], bb["maxX"], bb["maxY"]], "all_nets": True})
        return kos, kboxes

    keepouts, keepout_boxes = _collect_keepouts(data)
    nets_in_board = {p.get("net") for c in data["components"] for p in c["pads"] if p.get("net")}
    gnd_nets = tuple(sorted(n for n in nets_in_board if _is_ground_net(n))) or ("GND",)
    # 已有内层平面（层 15/16）的网络：增量时默认不拆、不拉表层走线，
    # 否则会把整板电源/地短线全扒了重铺，违背「未涉及区域保持原样」
    inner_plane_nets = set()
    for p in data.get("pours") or []:
        try:
            pl = int(p.get("layer") or 0)
        except (TypeError, ValueError):
            continue
        if pl in (LAYER_GND, LAYER_VCC) and p.get("net"):
            inner_plane_nets.add(str(p["net"]))
    protected_nets = set(gnd_nets) | inner_plane_nets
    # clear_existing 把整板走线清空后，只布 nets 子集会把没列进 nets 的网络留成断连。
    # 这里把「原本有走线、但不在本次 nets、也不是 GND/平面」的网络挑出来警告。
    dropped_nets: list[str] = []
    if cleared and only_nets:
        req = set(only_nets)
        dropped_nets = sorted(n for n in pre_clear_nets
                              if n and n not in req and n not in protected_nets)
    if not cleared and ripup_nets:
        rip_names = [n for n in ripup_nets if n not in protected_nets]
        if rip_names:
            ripped = _invoke(session_id, _CLEAR_NETS % json.dumps(rip_names, ensure_ascii=False), 600000)
            rs = set(rip_names)
            data["lines"] = [l for l in (data.get("lines") or []) if str(l.get("net") or "") not in rs]
            data["vias"] = [v for v in (data.get("vias") or []) if str(v.get("net") or "") not in rs]
    existing_segs = list(data.get("lines") or [])
    existing_vias = list(data.get("vias") or [])
    ensure_keepout_regions(session_id, keepout_boxes)
    opts = dict(opts)
    opts.setdefault("keepouts", keepouts)
    opts.setdefault("silk_boxes", [s["bbox"] for s in (data.get("silk") or []) if s.get("bbox")])
    opts["nets"] = only_nets or None
    opts["keep_existing"] = keep_existing

    want_layers = int(opts.get("layers") or 0)
    use_4 = want_layers == 4
    power_plane = None
    upgraded = False
    upgrade_blocked = None
    power_net_opt = str(opts.get("power_net") or "").strip()

    def _configure(use_four: bool):
        nonlocal power_plane, upgrade_blocked
        if use_four:
            try:
                ensure_copper_layers(session_id, 4)
            except CopperLayerBlocked as exc:
                # 内层已占用，EDA 不允许升四层：退回两层，继续按连通优先布线
                upgrade_blocked = str(exc)
                power_plane = None
                plane_nets = gnd_nets
                opts["plane_nets"] = plane_nets
                opts["skip_nets"] = plane_nets
                return plane_nets
            power_plane = power_net_opt or _pick_power_plane_net(data)
            ensure_planes(session_id, board, power_net=power_plane)
            plane_nets = tuple(sorted(set(gnd_nets) | ({power_plane} if power_plane else set())))
        else:
            # 默认两层模式不主动降层（避免把用户已有的四层板改回两层）；显式 layers=2 才降
            if want_layers == 2:
                ensure_copper_layers(session_id, 2)
            if incremental and inner_plane_nets:
                plane_nets = tuple(sorted(set(gnd_nets) | inner_plane_nets))
                power_plane = next((n for n in sorted(inner_plane_nets) if not _is_ground_net(n)), None)
            else:
                power_plane = None
                plane_nets = gnd_nets
        opts["plane_nets"] = plane_nets
        opts["skip_nets"] = plane_nets
        return plane_nets

    _configure(use_4)
    if use_4 and upgrade_blocked:
        use_4 = False
    # 允许把某些平面网（GND/3V3）当普通信号网布线：从 skip_nets 里挪出来，
    # 让 A* 把没连上的焊盘接到最近的同网铜皮。用于铺铜没能把焊盘接上、
    # 又找不到干净 stub 落点的稠密区。
    route_plane_as_signal = set(_as_net_list(opts.get("route_plane_as_signal")))
    if route_plane_as_signal:
        remain = tuple(n for n in opts["plane_nets"] if n not in route_plane_as_signal)
        opts["plane_nets"] = remain
        opts["skip_nets"] = remain
    segs, vias, stats, pads, box = _build_router(data, opts)
    failed_nets = [n for n, s in stats.items() if not s["ok"]]
    failures = _failures_from_stats(stats)
    layout_rounds = []
    # 布局是 AI 的职责：默认不自动挪器件。需要让执行器兜底挪位时，调用方显式传 auto_adjust_layout=True。
    max_layout_rounds = 0 if (incremental or opts.get("auto_adjust_layout", False) is False) else int(opts.get("layout_rounds", 2))
    layout_fixed = set(opts.get("layout_fixed") or [])
    crystal_des = opts.get("crystal_designator", "X1")

    def _try_layout_adjust(round_no: int) -> bool:
        nonlocal data, segs, vias, stats, pads, box, failed_nets, failures
        _abort_check()
        before = list(failed_nets)
        old_by_des = {c["designator"]: (float(c["x"]), float(c["y"])) for c in data["components"]}
        moves, new_data = _nudge_layout_for_routing(
            session_id, data, board, before, grid_step=float(opts.get("layout_step", 25.0)),
            protected={crystal_des} | layout_fixed)
        if not moves:
            return False
        data = new_data
        opts["keepouts"], _ = _collect_keepouts(data)
        opts["silk_boxes"] = [s["bbox"] for s in (data.get("silk") or []) if s.get("bbox")]
        csegs, cvias, cstats, cpads, cbox = _build_router(data, opts)
        new_failed = [n for n, s in cstats.items() if not s["ok"]]
        entry = {"round": round_no, "moved": [m["designator"] for m in moves],
                 "failed_before": before, "failed_after": new_failed, "kept": False}
        if len(new_failed) < len(before):
            segs, vias, stats, pads, box = csegs, cvias, cstats, cpads, cbox
            failed_nets = new_failed
            failures = _failures_from_stats(stats)
            entry["kept"] = True
            layout_rounds.append(entry)
            return True
        # 没改善就退回原位，避免把布局改坏
        revert = []
        for m in moves:
            d = m["designator"]
            if d in old_by_des:
                revert.append({"designator": d, "x": old_by_des[d][0], "y": old_by_des[d][1]})
        if revert:
            try:
                move_components(session_id, revert, post_text=False)
            except Exception:  # noqa: BLE001
                pass
        data = snapshot(session_id)
        opts["keepouts"], _ = _collect_keepouts(data)
        opts["silk_boxes"] = [s["bbox"] for s in (data.get("silk") or []) if s.get("bbox")]
        layout_rounds.append(entry)
        return False

    rounds_done = 0
    while failed_nets and rounds_done < max_layout_rounds:
        rounds_done += 1
        if not _try_layout_adjust(rounds_done):
            break
    # 默认只走两层。不再「两层布不通就自动升四层」——升四层会改内层平面、影响整板，
    # 必须由用户确认。要四层只能显式传 layers=4（调用方应先征得用户同意再传）。
    upgrade_hint = ""
    if failed_nets and not use_4:
        upgrade_hint = (
            "两层布不通。升级四层会改内层平面（增删铜层/平面），影响整板，"
            "必须先征得用户同意；用户同意后传 layers=4 重跑。不要在未询问用户时自行升层。")

    if incremental:
        # 增量只给新布局/未连上同网铜皮的电源地焊盘补 stub，已接好的一律不动
        plane_now = set(opts.get("plane_nets") or ())
        stub_pads = [p for p in pads
                     if p["net"] in plane_now and not p["th"]
                     and not _pad_touches_net_copper(p, existing_segs + segs, existing_vias + vias)]
        stubs, pvias = _power_stubs(stub_pads, opts,
                                    avoid_segs=existing_segs + segs,
                                    avoid_vias=existing_vias + vias,
                                    all_pads=pads)
    else:
        # 整板（非增量）布线时，板上可能已有 via-in-pad / 旧走线；stub 也必须避让它们，
        # 否则 GND/电源短引线会从别网过孔或走线身上穿过，报 Track-to-Via 0mil。
        stubs, pvias = _power_stubs(pads, opts,
                                    avoid_segs=existing_segs + segs,
                                    avoid_vias=existing_vias + vias,
                                    all_pads=pads)
    segs.extend(stubs)
    vias.extend(pvias)
    try:
        _old_vkeys = set() if cleared else {
            (str(v.get("net") or ""), round(float(v.get("x")), 1), round(float(v.get("y")), 1))
            for v in (existing_vias or [])}
    except (TypeError, ValueError):
        _old_vkeys = set()
    vias = _dedupe_vias(vias, _old_vkeys)
    emitted = _emit(session_id, segs, vias, opts.get("chunk", 1200))
    stitches = []
    stitch_res = {"created": 0}
    if finish:
        pours = ensure_surface_pours(session_id, board)
        stitches = _stitch_vias(box, pads, segs,
                                keepouts=[ko["box"] for ko in (opts.get("keepouts") or [])],
                                vias=vias, silk_boxes=opts.get("silk_boxes") or (),
                                net=gnd_nets[0])
        stitch_res = _emit(session_id, [], stitches, opts.get("chunk", 1200)) if stitches else {"created": 0}
    else:
        pours = {"skipped": True}
    _rebuild(session_id)
    text_norm = {"count": 0}
    pin_labels = {"created": 0, "existing": 0}
    designators = {"count": 0, "skipped": 0, "unresolved": []}
    if finish:
        try:
            text_norm = normalize_text(session_id, data=data)
        except Exception as exc:  # noqa: BLE001 - 文字规范化失败不阻断布线
            text_norm = {"count": 0, "error": str(exc)}
        try:
            res_lbl = label_connector_pins(session_id)
            pin_labels = {"created": res_lbl.get("created", 0), "existing": res_lbl.get("existing", 0)}
            if res_lbl.get("planned"):
                pin_labels["planned_nets"] = [f"{x['designator']}.{x['pad']}={x['net']}"
                                              for x in res_lbl["planned"][:20]]
        except Exception as exc:  # noqa: BLE001
            pin_labels = {"created": 0, "error": str(exc)}
        try:
            res_des = place_designators(session_id)
            designators = {"count": res_des.get("count", 0), "skipped": res_des.get("skipped", 0),
                           "unresolved": [x.get("designator") for x in res_des.get("unresolved") or []]}
        except Exception as exc:  # noqa: BLE001
            designators = {"count": 0, "error": str(exc)}
    kinds: dict[str, int] = {}
    next_actions: list[str] = []
    _seen_advice = set()
    for f in failures:
        dg = f.get("diagnosis") or {}
        k = dg.get("kind") or "unroutable"
        kinds[k] = kinds.get(k, 0) + 1
        adv = dg.get("advice")
        if adv and adv not in _seen_advice:
            _seen_advice.add(adv)
            next_actions.append(adv)
    if dropped_nets:
        next_actions.insert(0, "clear_existing 清掉了这些原本有走线的网络但没重布：" + ",".join(dropped_nets)
                               + "；把它们加入 nets 一起布（3V3/5V 单独布过是成功的）")
    failure_summary = {"total": len(failures), "by_kind": kinds, "next_actions": next_actions}
    return {"nets": len(stats), "routed_nets": list(stats.keys()),
            "segments": len(segs), "vias": len(vias) + len(stitches),
            "failed_nets": failed_nets, "failures": failures, "emitted": emitted,
            "failure_summary": failure_summary, "dropped_nets": dropped_nets,
            "layers": 4 if use_4 else 2, "upgraded_to_4": upgraded,
            "upgrade_blocked": upgrade_blocked,
            "upgrade_requires_approval": bool(failed_nets and not use_4),
            "upgrade_hint": upgrade_hint,
            "plane_nets": list(opts["plane_nets"]), "power_stubs": len(stubs),
            "power_plane": power_plane,
            "surface_pours": pours, "stitching_vias": stitch_res.get("created", 0), "box": box,
            "drc_clearance_mil": opts.get("clearance", CLEAR),
            "normalized_texts": text_norm.get("count", 0),
            "pin_labels": pin_labels, "placed_designators": designators,
            "layout_adjustment": {
                "enabled": max_layout_rounds > 0,
                "rounds": layout_rounds,
                "moved": sorted({d for r in layout_rounds if r.get("kept") for d in r.get("moved") or []}),
            },
            "cleared": cleared,
            "ripped": ripped, "incremental": incremental, "finished": finish,
            "nets_requested": only_nets}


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


def _plane_nets_for(data) -> tuple:
    """板上实际走平面的网：所有地网 + `_pick_power_plane_net` 选出的电源平面网。"""
    nets = set()
    for comp in data.get("components", []):
        for p in comp.get("pads", []):
            net = p.get("net")
            if net and _is_ground_net(net):
                nets.add(net)
    if not nets:
        nets.add("GND")
    power = _pick_power_plane_net(data)
    if power:
        nets.add(power)
    return tuple(sorted(nets))


def _point_rect_dist(pt, rect):
    dx = max(rect["minX"] - pt[0], 0.0, pt[0] - rect["maxX"])
    dy = max(rect["minY"] - pt[1], 0.0, pt[1] - rect["maxY"])
    return math.hypot(dx, dy)


def _seg_rect_dist(a, b, rect):
    if _seg_hits_rect(a, b, rect):
        return 0.0
    corners = [(rect["minX"], rect["minY"]), (rect["maxX"], rect["minY"]),
               (rect["maxX"], rect["maxY"]), (rect["minX"], rect["maxY"])]
    edges = list(zip(corners, corners[1:] + corners[:1]))
    return min(_seg_seg_dist(a, b, c, d) for c, d in edges)


def _rect_gap(a, b):
    """两个矩形之间的最小间隙（重叠时为 0）。"""
    dx = max(a["minX"] - b["maxX"], b["minX"] - a["maxX"], 0.0)
    dy = max(a["minY"] - b["maxY"], b["minY"] - a["maxY"], 0.0)
    return math.hypot(dx, dy)


def _rect_overlap_area(a, b):
    ox = min(a["maxX"], b["maxX"]) - max(a["minX"], b["minX"])
    oy = min(a["maxY"], b["maxY"]) - max(a["minY"], b["minY"])
    return ox * oy if ox > 0 and oy > 0 else 0.0


def _net_islands(data, skip=None):
    """按同网铜皮的几何接触算连通岛。返回 {net: 岛数}（仅统计有 >=2 个焊盘的网）。

    覆盖底层/内层走线、过孔（连通所有铜层）以及表层/内层铺铜；电源网和地网
    也参与统计（不再整网跳过），这样打过孔却不连通的走线会被真实报出来。
    """
    skip = set(skip or ())
    pours = [p for p in (data.get("pours") or [])
             if p.get("net") and p.get("net") not in skip and (p.get("outline") or p.get("bbox"))]
    layers_all = {1, 2}
    for p in pours:
        try:
            layers_all.add(int(p.get("layer")))
        except (TypeError, ValueError):
            pass
    via_layers = set(layers_all) | {15, 16}
    items_by_net = defaultdict(list)
    for comp in data.get("components", []):
        for p in comp.get("pads", []):
            net = p.get("net")
            if not net or net in skip:
                continue
            w, h = _shape_wh(p)
            layers = set(via_layers) if p.get("hole") else {int(p.get("layer") or 1)}
            items_by_net[net].append({"kind": "pad", "layers": layers, "pt": (p["x"], p["y"]),
                                      "r": max(w, h) / 2.0, "designator": comp["designator"]})
    for l in data.get("lines") or []:
        net = l.get("net")
        if not net or net in skip:
            continue
        items_by_net[net].append({"kind": "line", "layers": {int(l["layer"])},
                                  "seg": (tuple(l["a"]), tuple(l["b"])),
                                  "r": (l.get("w") or 8) / 2.0})
    for v in data.get("vias") or []:
        net = v.get("net")
        if not net or net in skip:
            continue
        try:
            vr = float(v.get("dia") or 24.0) / 2.0
        except (TypeError, ValueError):
            vr = 12.0
        items_by_net[net].append({"kind": "via", "layers": set(via_layers),
                                  "pt": (v["x"], v["y"]), "r": vr})
    for p in pours:
        try:
            pl = int(p.get("layer"))
        except (TypeError, ValueError):
            continue
        rect = p.get("outline") or p.get("bbox")
        items_by_net[p["net"]].append({"kind": "pour", "layers": {pl}, "rect": rect, "r": 0.0})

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
            if a["kind"] == "pour" and b["kind"] == "pour":
                return 0.0 if _rect_overlap(a["rect"], b["rect"], tol=0.0) else 1e9
            if a["kind"] == "pour" or b["kind"] == "pour":
                pr = a if a["kind"] == "pour" else b
                other = b if pr is a else a
                if other["kind"] == "line":
                    return _seg_rect_dist(other["seg"][0], other["seg"][1], pr["rect"]) - other["r"]
                return _point_rect_dist(other["pt"], pr["rect"]) - other["r"]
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


# 早期这里内置了某块板子的位号（U1/J1/C9…）和挪动上限，属于把设计写死在代码里。
# 现在改为由调用方决定锁定哪些器件（fixed 参数），执行器只做通用几何消解，不再绑定具体板子。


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
                     max_radius: float = 400.0, apply: bool = True,
                     fixed: list[str] | None = None) -> dict:
    """消解器件重叠的通用几何兜底：小件优先，沿最短方向挪到最近无冲突空位。

    哪些器件锁定不动由调用方通过 fixed 决定（AI 说了算），代码不再内置某块板的
    位号或挪动上限。晶振 X1（若存在）周围外扩 60mil 作为禁区。只算位置不改板，
    apply=True 时一次性挪完并保存。这是可选的兜底工具，布局主决策仍由 AI 完成。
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

    fixed_set = set(fixed or [])
    movable = [d for d in designators if d not in fixed_set]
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
        limit = max_radius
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
CA_EDGE = 30.0
CA_GAP = 10.0
CA_W_WIRE = 1.0
CA_W_GROUP = 0.45
CA_W_RELATION = 0.35
CA_W_BOARD = 0.25
_CA_CTX: dict | None = None  # ca_place 期间传入板框，供 _ca_energy 算整板居中/留白
CONNECTOR_PREFIXES = ("J", "CN", "P", "USB", "CON", "HDR", "XH", "SW")
_POWER_NET_RE = re.compile(
    r"^(?:VCC|VDD|VBUS|VIN|VOUT|PWR|VBAT|BATT?|VREF|VPP|VSS|3V3|5V|12V|24V|\+?\d+(?:\.\d+)?V)", re.I)
_GROUND_NET_RE = re.compile(r"^(?:(?:A|D|P)?GND|VSS|EARTH)(?:[\-_]?\w+)?$", re.I)


def _is_power_net(net: str | None) -> bool:
    return bool(net and _POWER_NET_RE.match(net))


def _is_ground_net(net: str | None) -> bool:
    return bool(net and _GROUND_NET_RE.match(net))


def _is_power_or_ground_net(net: str | None) -> bool:
    return _is_power_net(net) or _is_ground_net(net)


def _designator_prefix(designator: str) -> str:
    m = re.match(r"^[A-Za-z]+", designator or "")
    return m.group(0).upper() if m else ""


def _is_inductor(designator: str) -> bool:
    return _designator_prefix(designator) in INDUCTOR_PREFIXES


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


def _ca_is_connector(designator: str) -> bool:
    return _designator_prefix(str(designator or "")) in CONNECTOR_PREFIXES


def _ca_connector_open_dir(comp: dict) -> tuple[float, float] | None:
    """连接器插口朝向：焊盘一般在尾部，插口朝向「焊盘重心 -> 外框中心」方向。"""
    pads = [p for p in comp.get("pads", []) if p.get("x") is not None and p.get("y") is not None]
    if not pads:
        return None
    bb = comp["bbox"]
    cx, cy = (bb["minX"] + bb["maxX"]) / 2.0, (bb["minY"] + bb["maxY"]) / 2.0
    px = sum(float(p["x"]) for p in pads) / len(pads)
    py = sum(float(p["y"]) for p in pads) / len(pads)
    dx, dy = cx - px, cy - py
    if max(abs(dx), abs(dy)) < 1.0:
        return None
    if abs(dx) >= abs(dy):
        return (1.0 if dx > 0 else -1.0, 0.0)
    return (0.0, 1.0 if dy > 0 else -1.0)


def _ca_connector_edge_ok(comp: dict, box: dict, tol: float = 1.0) -> bool:
    """连接器必须在外框内且贴板边（按插口朝外的边判定）。"""
    if not _ca_inside(comp, box, 0.0):
        return False
    bb = comp["bbox"]
    dists = {"left": bb["minX"] - box["minX"], "right": box["maxX"] - bb["maxX"],
             "top": bb["minY"] - box["minY"], "bottom": box["maxY"] - bb["maxY"]}
    d = _ca_connector_open_dir(comp)
    if d is None:
        return min(dists.values()) <= tol + 1e-6
    if d[0] > 0:
        edge = "right"
    elif d[0] < 0:
        edge = "left"
    elif d[1] > 0:
        edge = "bottom"
    else:
        edge = "top"
    return dists[edge] <= tol + 1e-6


def _ca_connector_translations(comp: dict, box: dict, step: float) -> list[tuple[float, float]]:
    """连接器候选平移：只能贴板边滑动，插口方向决定可贴哪条边。"""
    bb = comp["bbox"]
    x_lo = box["minX"] - bb["minX"]
    x_hi = box["maxX"] - bb["maxX"]
    y_lo = box["minY"] - bb["minY"]
    y_hi = box["maxY"] - bb["maxY"]
    out: list[tuple[float, float]] = []
    seen = set()

    def add(dx: float, dy: float) -> None:
        key = (round(dx, 3), round(dy, 3))
        if key not in seen:
            seen.add(key)
            out.append((dx, dy))

    if _ca_connector_edge_ok(comp, box):
        add(0.0, 0.0)
    d = _ca_connector_open_dir(comp)
    if d is None:
        edges = ["right", "left", "bottom", "top"]
    elif d[0] > 0:
        edges = ["right"]
    elif d[0] < 0:
        edges = ["left"]
    elif d[1] > 0:
        edges = ["bottom"]
    else:
        edges = ["top"]
    for edge in edges:
        if edge in ("left", "right"):
            dx = x_lo if edge == "left" else x_hi
            if y_hi >= y_lo - 1e-6:
                for dy in _ca_lattice(y_lo, y_hi, step):
                    add(dx, dy)
            else:
                add(dx, (y_lo + y_hi) / 2.0)
        else:
            dy = y_lo if edge == "top" else y_hi
            if x_hi >= x_lo - 1e-6:
                for dx in _ca_lattice(x_lo, x_hi, step):
                    add(dx, dy)
            else:
                add((x_lo + x_hi) / 2.0, dy)
    return out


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


def _ca_feasible(members: list[dict], states: dict, exclude: set[str],
                 box: dict) -> bool:
    for m in members:
        is_conn = _ca_is_connector(m["designator"])
        if not _ca_inside(m, box, 0.0 if is_conn else CA_EDGE):
            return False
        if is_conn and not _ca_connector_edge_ok(m, box):
            return False
        for d, other in states.items():
            if d in exclude:
                continue
            if _ca_overlap(m, other, CA_GAP) > 0:
                return False
    return True


def _ca_group_map(groups: list[dict] | None, designators: list[str]) -> tuple[dict[str, str], list[dict]]:
    known = set(designators)
    membership = {}
    normalized = []
    for i, group in enumerate(groups or []):
        name = str(group.get("name") or f"zone_{i + 1}").strip()
        members = []
        for raw in group.get("members") or []:
            d = str(raw).strip()
            if d in known and d not in membership:
                membership[d] = name
                members.append(d)
        if members:
            normalized.append({"name": name, "members": members})
    return membership, normalized


def _ca_group_centers(states: dict, group_map: dict[str, str], replacing: dict[str, dict] | None = None,
                      exclude: set[str] | None = None) -> dict[str, tuple[float, float]]:
    replacing = replacing or {}
    exclude = exclude or set()
    points = defaultdict(list)
    for d, comp in states.items():
        group = group_map.get(d)
        if group and d not in exclude and d not in replacing:
            points[group].append(_ca_center(comp))
    for d, comp in replacing.items():
        group = group_map.get(d)
        if group:
            points[group].append(_ca_center(comp))
    return {name: (sum(p[0] for p in xy) / len(xy), sum(p[1] for p in xy) / len(xy))
            for name, xy in points.items() if xy}


def _ca_group_cost(members: list[dict], states: dict, exclude: set[str],
                   group_map: dict[str, str], relations: list[dict]) -> tuple[float, float]:
    replacing = {m["designator"]: m for m in members}
    centers = _ca_group_centers(states, group_map, replacing, exclude)
    points = defaultdict(list)
    for d, comp in states.items():
        name = group_map.get(d)
        if name and d not in exclude and d not in replacing:
            points[name].append(_ca_center(comp))
    for d, comp in replacing.items():
        name = group_map.get(d)
        if name:
            points[name].append(_ca_center(comp))
    compact = 0.0
    for items in points.values():
        pairs = [math.hypot(items[i][0] - items[j][0], items[i][1] - items[j][1])
                 for i in range(len(items)) for j in range(i + 1, len(items))]
        if pairs:
            compact += sum(pairs) / len(pairs)

    relation_cost = 0.0
    for rel in relations:
        a, b = str(rel.get("a") or ""), str(rel.get("b") or "")
        if a not in centers or b not in centers:
            continue
        ax, ay = centers[a]
        bx, by = centers[b]
        kind = rel.get("relation")
        if kind == "near":
            relation_cost += math.hypot(ax - bx, ay - by)
        elif kind == "left_of":
            relation_cost += max(0.0, ax - bx)
        elif kind == "right_of":
            relation_cost += max(0.0, bx - ax)
        elif kind == "above":
            relation_cost += max(0.0, by - ay)
        elif kind == "below":
            relation_cost += max(0.0, ay - by)
    return compact, relation_cost


def _ca_board_cost(members: list[dict], states: dict, exclude: set[str],
                   box: dict | None) -> float:
    """整板填充/居中：器件包络四边到板框的留白差 + 包络中心偏离板中心。

    原势能只有连线长度和分组紧密度，所有器件都往连接器/主控附近挤，板子一角会留下
    大片空白。这里不硬拉散器件，只惩罚包络偏到一边：左边/上边留白远大于右边/下边
    时持续产生势能，把布局往板中心拉平。
    """
    if not box:
        return 0.0
    comps = [c for d, c in states.items() if d not in exclude] + list(members)
    if not comps:
        return 0.0
    min_x = min(c["bbox"]["minX"] for c in comps)
    max_x = max(c["bbox"]["maxX"] for c in comps)
    min_y = min(c["bbox"]["minY"] for c in comps)
    max_y = max(c["bbox"]["maxY"] for c in comps)
    left = max(0.0, min_x - box["minX"])
    right = max(0.0, box["maxX"] - max_x)
    top = max(0.0, min_y - box["minY"])
    bottom = max(0.0, box["maxY"] - max_y)
    imbalance = abs(left - right) + abs(top - bottom)
    bcx = (box["minX"] + box["maxX"]) / 2.0
    bcy = (box["minY"] + box["maxY"]) / 2.0
    center_off = math.hypot((min_x + max_x) / 2.0 - bcx, (min_y + max_y) / 2.0 - bcy)
    return imbalance * 0.6 + center_off


def _ca_energy(members: list[dict], other_points: dict, states: dict, exclude: set[str],
               group_map: dict[str, str], relations: list[dict]) -> tuple[float, dict]:
    wire = _ca_wire_cost(members, other_points)
    group, relation = _ca_group_cost(members, states, exclude, group_map, relations)
    board = _ca_board_cost(members, states, exclude, (_CA_CTX or {}).get("box"))
    return (wire * CA_W_WIRE + group * CA_W_GROUP + relation * CA_W_RELATION
            + board * CA_W_BOARD), {
        "wire_length": wire, "group_compactness": group, "zone_relations": relation,
        "board_balance": board,
    }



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


def _ca_lattice(lo: float, hi: float, step: float) -> list[float]:
    out = []
    v = lo
    while v <= hi + 1e-6:
        out.append(round(v, 3))
        v += step
    return out


def _ca_translations(unit: dict, comps: dict, box: dict, step: float) -> list[tuple[float, float]]:
    members = [comps[d] for d in unit["members"]]
    connectors = [m for m in members if _ca_is_connector(m["designator"])]
    if connectors:
        return _ca_connector_translations(connectors[0], box, step)
    cx, cy = _ca_center(members[0])
    x_lo, x_hi = box["minX"] + CA_EDGE, box["maxX"] - CA_EDGE
    y_lo, y_hi = box["minY"] + CA_EDGE, box["maxY"] - CA_EDGE
    return [(tx - cx, ty - cy) for tx in _ca_lattice(x_lo, x_hi, step)
            for ty in _ca_lattice(y_lo, y_hi, step)]


def _ca_geometry_checks(states: dict) -> dict:
    """只算几何类基本规则（器件重叠/异网焊盘短路），供重排前后对比。"""
    comps = list(states.values())
    rules = {}

    def put(name, ok, detail, value):
        rules[name] = {"ok": bool(ok), "detail": detail, "value": value}

    overlaps = _component_overlaps({"components": comps})
    put("component_overlap", not overlaps,
        "无重叠" if not overlaps else f"{len(overlaps)} 对重叠：{overlaps[:6]}", len(overlaps))
    shorts = _pad_conflicts({"components": comps})
    put("pad_short", not shorts,
        "无异网焊盘短路" if not shorts else f"{len(shorts)} 对短路", len(shorts))
    passed = sum(1 for r in rules.values() if r["ok"])
    return {"passed": passed, "total": len(rules), "rules": rules}


def _ca_layout_violations(states: dict, box: dict, fixed: set[str] | None = None) -> list[dict]:
    """列出候选布局的硬规则违规（越界 / 重叠），每条带位号和原因。

    fixed 集合里的器件不参与判定：它们是锁定的原始位置（可能本来就出板框或
    贴着别的器件），若拿来拦截，apply 会永远被挡死。只拦优化器自己挪动后
    才出现的违规。
    """
    fixed = fixed or set()
    comps = list(states.values())
    out: list[dict] = []
    for comp in comps:
        if comp["designator"] in fixed:
            continue
        is_conn = _ca_is_connector(comp["designator"])
        margin = 0.0 if is_conn else CA_EDGE
        if not _ca_inside(comp, box, margin):
            bb = comp["bbox"]
            out.append({
                "designator": comp["designator"],
                "reason": "outside_board",
                "detail": (f"越出板框安全边距 {margin:g}：bbox "
                           f"({bb['minX']:.1f},{bb['minY']:.1f})-({bb['maxX']:.1f},{bb['maxY']:.1f})，"
                           f"板框 ({box['minX']:.1f},{box['minY']:.1f})-({box['maxX']:.1f},{box['maxY']:.1f})"),
            })
        elif is_conn and not _ca_connector_edge_ok(comp, box):
            out.append({
                "designator": comp["designator"],
                "reason": "connector_not_at_edge",
                "detail": "连接器没有贴到板边外沿，或插口朝向没有朝板外",
            })
    for i, comp in enumerate(comps):
        for other in comps[i + 1:]:
            if comp["designator"] in fixed and other["designator"] in fixed:
                continue
            area = _ca_overlap(comp, other, CA_GAP)
            if area > 0:
                out.append({
                    "designator": comp["designator"],
                    "reason": "overlap",
                    "other": other["designator"],
                    "detail": f"与 {other['designator']} 间距不足 {CA_GAP:g}（外框重叠面积 {area:.1f}）",
                })
    return out


def _ca_states_feasible(states: dict, box: dict, fixed: set[str] | None = None) -> bool:
    """候选布局是否满足硬规则（fixed 锁定器件不参与）。"""
    return not _ca_layout_violations(states, box, fixed)


def ca_place(session_id: str, grid_step: float = CA_GRID, iterations: int = CA_ITERS,
             stride: float = CA_STRIDE, apply: bool = False,
             groups: list[dict] | None = None, relations: list[dict] | None = None,
             fixed: list[str] | None = None, task_id: str | None = None,
             progress=None, deadline_at: float | None = None) -> dict:
    """【可选·冷启动建议，不是默认布局路径】用网长+软区域偏好做确定性坐标优化。

    布局主决策应由 AI 完成：读 pcb_layout 的器件/焊盘数据 → AI 推理每颗器件该放哪
    （去耦电容贴 VDD 脚、晶振靠 MCU、连接器靠板边等）→ pcb_move 分批落位 → pcb_review
    /pcb_audit 回读校验。本函数只作为"AI 想要一个初始排布建议"时的冷启动工具，输出
    候选坐标供 AI 决策，apply=False 预览。硬约束仅板框与器件间距；groups/relations 只影响
    打分。不要把它当作默认设计大脑。
    """
    if task_id is not None:
        with _task_scope(task_id):
            return ca_place(session_id, grid_step=grid_step, iterations=iterations,
                            stride=stride, apply=apply, groups=groups, relations=relations,
                            fixed=fixed, task_id=None, progress=progress,
                            deadline_at=deadline_at)
    _abort_check()
    _ca_started = time.monotonic()
    _ca_last_prog = [0.0]

    def _ca_progress(phase, message, current=None, total=None):
        if not callable(progress):
            return
        now = time.monotonic()
        if phase != "layout" or now - _ca_last_prog[0] >= 0.5:
            _ca_last_prog[0] = now
            try:
                progress(phase, message, current=current, total=total)
            except Exception:  # noqa: BLE001
                pass

    def _ca_tick(phase, message, current=None, total=None):
        _abort_check()
        if deadline_at is not None and time.time() > float(deadline_at):
            raise TimeoutError("pcb_ca_place 超过 deadline")
        _ca_progress(phase, message, current, total)

    _ca_progress("layout", "读取 PCB 器件与板框")
    data = snapshot(session_id)
    box = board_box(session_id)
    if not box:
        raise RuntimeError("PCB 没有板框")
    comps = {c["designator"]: c for c in data["components"]}
    designators = sorted(comps)
    fixed_set = set(fixed or []) & set(designators)
    movable = [d for d in designators if d not in fixed_set]
    group_map, normalized_groups = _ca_group_map(groups, designators)
    valid_groups = {g["name"] for g in normalized_groups}
    valid_relations = [r for r in (relations or [])
                       if isinstance(r, dict) and r.get("a") in valid_groups and r.get("b") in valid_groups
                       and r.get("relation") in {"near", "left_of", "right_of", "above", "below"}]
    original = {d: _ca_shift_comp(comps[d], 0.0, 0.0) for d in designators}
    states = {d: _ca_shift_comp(comps[d], 0.0, 0.0) for d in designators}
    units = [{"members": [d]} for d in movable]

    global _CA_CTX
    prev_ctx = _CA_CTX
    _CA_CTX = {"box": box}
    placements = []
    history = []
    payload = []
    try:
        for pass_idx in range(CA_PASSES):
            _ca_tick("layout", f"粗排第 {pass_idx + 1}/{CA_PASSES} 轮", pass_idx, CA_PASSES)
            step = stride if pass_idx == 0 else grid_step
            for unit in units:
                _ca_tick("layout", f"粗排 {pass_idx + 1}/{CA_PASSES}：{unit['members'][0]}",
                         pass_idx, CA_PASSES)
                ds = set(unit["members"])
                current = [states[d] for d in ds]
                other_points = _ca_other_points(states, ds)
                ref = unit["members"][0]
                best_dxy = (states[ref]["x"] - comps[ref]["x"], states[ref]["y"] - comps[ref]["y"])
                best_e, _ = _ca_energy(current, other_points, states, ds, group_map, valid_relations) \
                    if _ca_feasible(current, states, ds, box) else (float("inf"), {})
                for cand_idx, (dx, dy) in enumerate(_ca_translations(unit, comps, box, step)):
                    if (cand_idx & 31) == 0:
                        _ca_tick("layout", f"粗排 {pass_idx + 1}/{CA_PASSES}：{unit['members'][0]}",
                                 pass_idx, CA_PASSES)
                    members = [_ca_shift_comp(comps[d], dx, dy) for d in ds]
                    if not _ca_feasible(members, states, ds, box):
                        continue
                    e, _ = _ca_energy(members, other_points, states, ds, group_map, valid_relations)
                    if e < best_e - 1e-9:
                        best_e = e
                        best_dxy = (dx, dy)
                for d in ds:
                    states[d] = _ca_shift_comp(comps[d], best_dxy[0], best_dxy[1])

        for unit in units:
            ref = unit["members"][0]
            placements.append({"members": sorted(unit["members"]),
                               "group": group_map.get(ref),
                               "dx": round(states[ref]["x"] - comps[ref]["x"], 1),
                               "dy": round(states[ref]["y"] - comps[ref]["y"], 1)})

        for it in range(iterations):
            _ca_tick("layout", f"微调第 {it + 1}/{iterations} 轮", it, iterations)
            moved = 0
            for unit in units:
                _ca_tick("layout", f"微调 {it + 1}/{iterations}：{unit['members'][0]}",
                         it, iterations)
                ds = set(unit["members"])
                current = [states[d] for d in ds]
                if not _ca_feasible(current, states, ds, box):
                    continue
                other_points = _ca_other_points(states, ds)
                cur_e, _ = _ca_energy(current, other_points, states, ds, group_map, valid_relations)
                ref = unit["members"][0]
                base_dx = states[ref]["x"] - comps[ref]["x"]
                base_dy = states[ref]["y"] - comps[ref]["y"]
                best = None
                for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    dx = base_dx + di * grid_step
                    dy = base_dy + dj * grid_step
                    members = [_ca_shift_comp(comps[d], dx, dy) for d in ds]
                    if not _ca_feasible(members, states, ds, box):
                        continue
                    e, _ = _ca_energy(members, other_points, states, ds, group_map, valid_relations)
                    if e < cur_e - 1e-9 and (best is None or e < best[0]):
                        best = (e, dx, dy)
                if best:
                    for d in ds:
                        states[d] = _ca_shift_comp(comps[d], best[1], best[2])
                    moved += 1
            history.append({"iter": it, "moved": moved})
            if moved == 0:
                break

        for d in designators:
            st = states[d]
            if abs(st["x"] - comps[d]["x"]) > 0.5 or abs(st["y"] - comps[d]["y"]) > 0.5:
                payload.append({"designator": d, "x": round(st["x"], 1), "y": round(st["y"], 1)})

        _, baseline_score = _ca_energy(list(original.values()), {}, original, set(), group_map, valid_relations)
        _, planned_score = _ca_energy(list(states.values()), {}, states, set(), group_map, valid_relations)
    finally:
        _CA_CTX = prev_ctx
    result = {
        "planned": payload,
        "units": placements,
        "groups": normalized_groups,
        "relations": valid_relations,
        "fixed": sorted(fixed_set),
        "iterations": len(history),
        "history": history[-5:],
        "grid_step": grid_step,
        "score": {"baseline": baseline_score, "planned": planned_score},
        "checks": {
            "baseline": _ca_geometry_checks(original),
            "planned": _ca_geometry_checks(states),
        },
    }
    violations = _ca_layout_violations(states, box, fixed_set)
    # 锁定件自身的问题（原本就出板框 / 互相重叠）：只是提示，不参与拦截
    fixed_states = {d: states[d] for d in fixed_set}
    fixed_violations = _ca_layout_violations(fixed_states, box) if fixed_states else []
    candidate_feasible = not violations
    result["candidate_feasible"] = candidate_feasible
    result["violations"] = violations
    result["fixed_violations"] = fixed_violations
    if fixed_violations:
        result["fixed_hint"] = ("锁定件(fixed)自身越界或重叠，已跳过校验；"
                                "需要调整时先移开/取消 fixed，再跑布局")
    did_apply = bool(payload and apply and candidate_feasible)
    if did_apply:
        result["applied"] = move_components(session_id, payload)
    elif payload and apply:
        result["apply_blocked"] = {
            "reason": "candidate layout violates board bounds or component clearance",
            "violations": violations,
        }

    # Preview counters must describe the proposed layout, not the untouched live board.
    after = snapshot(session_id) if did_apply else {"components": list(states.values())}
    result["remaining_shorts"] = len(_pad_conflicts(after))
    result["remaining_overlaps"] = len(_component_overlaps(after))
    result["conflicts_before"] = {"shorts": len(_pad_conflicts(data)),
                                  "overlaps": len(_component_overlaps(data))}
    _ca_progress("done", f"候选布局完成（迭代 {len(history)} 轮）", len(history),
                 max(1, iterations))
    return result


def _nudge_layout_for_routing(session_id: str, data: dict, box: dict, failed_nets: list[str],
                              grid_step: float = 25.0,
                              protected: set[str] | None = None) -> tuple[list[dict], dict]:
    """布线失败后的局部布局调整：只小幅平移牵涉失败网络的非连接器器件，

    让失败网络的预计走线变短；不改善由调用方决定保留或回退。返回 (moves, 新快照)。
    """
    protected = set(protected or [])
    failed = set(failed_nets or [])
    comps = {c["designator"]: c for c in (data.get("components") or []) if c.get("designator")}
    if not failed or not comps:
        return [], data
    involved = set()
    for d, c in comps.items():
        for p in c.get("pads", []):
            if p.get("net") in failed:
                involved.add(d)
                break
    movable = sorted(d for d in involved
                     if d not in protected and not _ca_is_connector(d) and not _is_inductor(d))
    if not movable:
        return [], data
    states = {d: _ca_shift_comp(c, 0.0, 0.0) for d, c in comps.items()}

    def _route_energy(st: dict) -> float:
        by_net = defaultdict(list)
        for c in st.values():
            for p in c.get("pads", []):
                net = p.get("net")
                if net:
                    by_net[net].append((p["x"], p["y"]))
        total = 0.0
        for net, pts in by_net.items():
            if len(pts) < 2:
                continue
            base_w = _ca_net_weight(net)
            if base_w > 0:
                w = base_w * (4.0 if net in failed else 1.0)
            else:
                w = 4.0 if net in failed else 0.0
            if w > 0:
                total += w * _ca_span(pts)
        return total

    def _feasible(st: dict, d: str, cand: dict) -> bool:
        if not _ca_inside(cand, box, CA_EDGE):
            return False
        for od, oc in st.items():
            if od == d:
                continue
            if _ca_overlap(cand, oc, CA_GAP) > 0:
                return False
        return True

    dirs = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
    for _ in range(3):
        changed = False
        for d in movable:
            _abort_check()
            base = states[d]
            cur_e = _route_energy(states)
            comp = comps[d]
            off_x = base["x"] - comp["x"]
            off_y = base["y"] - comp["y"]
            vx = vy = 0.0
            cnt = 0
            for p in base.get("pads", []):
                net = p.get("net")
                if net not in failed:
                    continue
                other_pts = [(q["x"], q["y"]) for od, oc in states.items() if od != d
                             for q in oc.get("pads", []) if q.get("net") == net]
                if not other_pts:
                    continue
                ox = sum(t[0] for t in other_pts) / len(other_pts)
                oy = sum(t[1] for t in other_pts) / len(other_pts)
                vx += ox - p["x"]
                vy += oy - p["y"]
                cnt += 1
            deltas = []
            for dxm, dym in dirs:
                deltas.append((dxm * grid_step, dym * grid_step))
                deltas.append((dxm * grid_step * 2.0, dym * grid_step * 2.0))
            if cnt and (abs(vx) > 1e-6 or abs(vy) > 1e-6):
                L = math.hypot(vx, vy)
                ux, uy = vx / L, vy / L
                snap = min(dirs, key=lambda v: -(v[0] * ux + v[1] * uy))
                for mult in (1, 2, 3):
                    deltas.append((snap[0] * grid_step * mult, snap[1] * grid_step * mult))
            seen = set()
            best = None
            for dx, dy in deltas:
                key = (round(dx, 3), round(dy, 3))
                if key in seen:
                    continue
                seen.add(key)
                cand = _ca_shift_comp(comp, off_x + dx, off_y + dy)
                if not _feasible(states, d, cand):
                    continue
                trial = dict(states)
                trial[d] = cand
                e = _route_energy(trial)
                if e < cur_e - 1e-6 and (best is None or e < best[0] - 1e-9):
                    best = (e, cand)
            if best is not None:
                states[d] = best[1]
                changed = True
        if not changed:
            break
    moves = []
    for d in movable:
        s = states[d]
        c = comps[d]
        if abs(s["x"] - c["x"]) > 0.5 or abs(s["y"] - c["y"]) > 0.5:
            moves.append({"designator": d, "x": round(s["x"], 1), "y": round(s["y"], 1)})
    if not moves:
        return [], data
    result = move_components(session_id, moves, post_text=False)
    moved_ok = {r.get("designator") for r in (result.get("moved") or []) if r.get("designator")}
    if moved_ok:
        moves = [m for m in moves if m["designator"] in moved_ok]
    if not moves:
        return [], snapshot(session_id)
    return moves, snapshot(session_id)


def _pad_rect(p: dict) -> dict:
    w, h = _shape_wh(p)
    return {"minX": p["x"] - w / 2.0, "minY": p["y"] - h / 2.0,
            "maxX": p["x"] + w / 2.0, "maxY": p["y"] + h / 2.0}


def _rect_overlap(a: dict, b: dict, tol: float = 0.0) -> bool:
    return (min(a["maxX"], b["maxX"]) - max(a["minX"], b["minX"]) > tol and
            min(a["maxY"], b["maxY"]) - max(a["minY"], b["minY"]) > tol)


def _seg_hits_rect(a, b, rect: dict, tol: float = 0.0) -> bool:
    x0, y0 = rect["minX"] - tol, rect["minY"] - tol
    x1, y1 = rect["maxX"] + tol, rect["maxY"] + tol

    def inside(pt):
        return x0 <= pt[0] <= x1 and y0 <= pt[1] <= y1

    if inside(a) or inside(b):
        return True
    edges = [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)),
             ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]
    return any(_seg_seg_dist(a, b, c, d) <= 1e-6 for c, d in edges)


def _silk_label(s: dict) -> str:
    txt = (s.get("text") or "").strip()
    kind = s.get("kind") or "silk"
    return f"{kind}:{txt}" if txt else f"{kind}@{str(s.get('id') or '')[-6:]}"


def _r1(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return v


def _bbox_out(bb):
    if not isinstance(bb, dict):
        return None
    try:
        return {k: _r1(bb[k]) for k in ("minX", "minY", "maxX", "maxY")}
    except KeyError:
        return None


def _silk_info(s: dict) -> dict:
    """丝印条目给模型看的字段：id、类别、文字、层、外框，文字/位号另带锚点。"""
    rec = {"id": s.get("id"), "kind": s.get("kind"), "text": s.get("text") or "",
           "layer": s.get("layer"), "bbox": _bbox_out(s.get("bbox"))}
    for k in ("x", "y", "rotation", "font_size", "line_width"):
        if s.get(k) is not None:
            rec[k] = _r1(s[k])
    if s.get("key"):
        rec["key"] = s["key"]
    return rec


def _pad_info(p: dict, d: str) -> dict:
    return {"designator": d, "number": p.get("number"), "net": p.get("net"),
            "x": _r1(p.get("x")), "y": _r1(p.get("y")), "bbox": _bbox_out(_pad_rect(p))}


def _is_copper_layer(layer) -> bool:
    try:
        n = int(layer)
    except (TypeError, ValueError):
        return False
    return n in (1, 2) or 15 <= n <= 46


def _inductor_body_rect(comp: dict) -> dict:
    """电感本体区域：两焊盘之间那块，不把焊盘本身算进去（引脚引出线不算过线）。"""
    bb = comp["bbox"]
    rects = [_pad_rect(p) for p in comp.get("pads", []) if p.get("net")]
    if len(rects) < 2:
        return bb
    cx = (bb["minX"] + bb["maxX"]) / 2.0
    cy = (bb["minY"] + bb["maxY"]) / 2.0
    xs = [(r["minX"] + r["maxX"]) / 2.0 for r in rects]
    ys = [(r["minY"] + r["maxY"]) / 2.0 for r in rects]
    if (max(xs) - min(xs)) >= (max(ys) - min(ys)):
        left = [r["maxX"] for r in rects if (r["minX"] + r["maxX"]) / 2.0 < cx]
        right = [r["minX"] for r in rects if (r["minX"] + r["maxX"]) / 2.0 > cx]
        if left and right and min(right) - max(left) > 1:
            return {"minX": max(left), "minY": bb["minY"], "maxX": min(right), "maxY": bb["maxY"]}
    else:
        bottom = [r["maxY"] for r in rects if (r["minY"] + r["maxY"]) / 2.0 < cy]
        top = [r["minY"] for r in rects if (r["minY"] + r["maxY"]) / 2.0 > cy]
        if bottom and top and min(top) - max(bottom) > 1:
            return {"minX": bb["minX"], "minY": max(bottom), "maxX": bb["maxX"], "maxY": min(top)}
    return bb


def audit_board(session_id: str) -> dict:
    """基本规则审计：丝印、过孔压盘、电感禁布区、器件重叠、焊盘短路、信号连通。

    只查能客观判定的硬约束；分区、旋转、走线连贯/拐弯、工序顺序属于模型判断，不在这里打分。
    """
    data = snapshot(session_id)
    try:
        box = board_box(session_id)
    except Exception:
        box = None
    comps = data.get("components") or []
    pads = [(p, c["designator"]) for c in comps for p in c.get("pads", [])]
    silk = data.get("silk") or []
    vias = data.get("vias") or []
    lines = [l for l in (data.get("lines") or []) if _is_copper_layer(l.get("layer"))]
    pours = data.get("pours") or []
    regions = data.get("regions") or []

    results = []

    def add(rule, ok, detail, value=None, items=None):
        rec = {"rule": rule, "ok": bool(ok), "detail": detail, "value": value}
        if items:
            rec["items"] = items
        results.append(rec)

    # 1 丝印不出板框（板框按包围盒判定）
    if box:
        outside = []
        outside_items = []
        for s in silk:
            bb = s["bbox"]
            if (bb["minX"] < box["minX"] - 1 or bb["minY"] < box["minY"] - 1 or
                    bb["maxX"] > box["maxX"] + 1 or bb["maxY"] > box["maxY"] + 1):
                outside.append(_silk_label(s))
                outside_items.append(_silk_info(s))
        add("silkscreen_outside_board", not outside,
            "丝印都在板框内" if not outside else
            f"{len(outside)} 处丝印超出板框：{'，'.join(outside[:6])}", len(outside),
            outside_items)
    else:
        add("silkscreen_outside_board", True, "没有板框，跳过")

    # 2 丝印不压焊盘
    on_pad = []
    on_pad_items = []
    for s in silk:
        for p, d in pads:
            try:
                pl = int(p.get("layer") or 1)
            except (TypeError, ValueError):
                pl = 1
            if pl == MULTI_LAYER:
                hit_layer = s["layer"] in (SILK_TOP, SILK_BOTTOM)
            else:
                hit_layer = ((s["layer"] == SILK_TOP and pl == 1) or
                             (s["layer"] == SILK_BOTTOM and pl == 2))
            if hit_layer and _rect_overlap(s["bbox"], _pad_rect(p)):
                on_pad.append(f"{_silk_label(s)}×{d}.{p.get('number')}")
                on_pad_items.append({"silk": _silk_info(s), "pad": _pad_info(p, d)})
                break
    add("silkscreen_on_pad", not on_pad,
        "丝印没有压焊盘" if not on_pad else
        f"{len(on_pad)} 处丝印压焊盘：{'，'.join(on_pad[:6])}", len(on_pad),
        on_pad_items)

    # 3 丝印之间不重叠：文字/位号相互之间，以及不同器件的外框轮廓之间；
    #   同一器件自身的轮廓线/文字不算冲突（同封装拐角、位号落在本体框内属正常）
    def _silk_owner(s):
        parent = s.get("parent")
        if parent:
            for c in comps:
                if c.get("id") == parent:
                    return c.get("designator")
        bb = s.get("bbox") or {}
        try:
            cx = (bb["minX"] + bb["maxX"]) / 2.0
            cy = (bb["minY"] + bb["maxY"]) / 2.0
        except KeyError:
            return None
        cands = []
        for c in comps:
            cb = c.get("bbox") or {}
            try:
                inside = (cb["minX"] <= cx <= cb["maxX"] and cb["minY"] <= cy <= cb["maxY"])
                ccx = (cb["minX"] + cb["maxX"]) / 2.0
                ccy = (cb["minY"] + cb["maxY"]) / 2.0
            except KeyError:
                continue
            if inside:
                # 互相压住的轮廓（如 J2/C2 边框）按离哪个器件中心更近来归属
                cands.append((math.hypot(cx - ccx, cy - ccy), c.get("designator")))
        if not cands:
            return None
        cands.sort(key=lambda t: t[0])
        return cands[0][1]

    overlap = []
    overlap_items = []
    for layer in (SILK_TOP, SILK_BOTTOM):
        items = [s for s in silk if s["layer"] == layer]
        text_idx = {i for i, s in enumerate(items) if s.get("kind") in ("text", "attr")}
        owners = [_silk_owner(s) for s in items]
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                ti, tj = i in text_idx, j in text_idx
                oi, oj = owners[i], owners[j]
                # 同一器件自身的外框线之间（封装拐角/自绘线相交）不算冲突；
                # 位号/文字压到自身外框或压到自身别的文字仍要报（J2 位号压 J2 边框）
                if not ti and not tj and oi and oj and oi == oj:
                    continue
                if not ti and not tj and oi is None and oj is None:
                    continue
                if _rect_overlap(items[i]["bbox"], items[j]["bbox"], tol=0.5):
                    label = f"{_silk_label(items[i])}×{_silk_label(items[j])}"
                    if not ti and not tj and oi and oj and oi != oj:
                        label = f"{oi}轮廓×{oj}轮廓"
                    overlap.append(label)
                    rec = {"a": _silk_info(items[i]), "b": _silk_info(items[j])}
                    if oi: rec["owner_a"] = oi
                    if oj: rec["owner_b"] = oj
                    overlap_items.append(rec)
    add("silkscreen_overlap", not overlap,
        "丝印之间没有重叠" if not overlap else
        f"{len(overlap)} 处丝印重叠：{'，'.join(overlap[:6])}", len(overlap),
        overlap_items)

    # 3b 位号文字要贴在本器件旁（不能远离所属器件）
    comp_by_des = {c["designator"]: c for c in comps}
    des_attrs = {}
    for s in silk:
        if s.get("kind") != "attr" or s.get("key") != "Designator":
            continue
        txt = str(s.get("text") or "").strip()
        parent = s.get("parent")
        owner = None
        for c in comps:
            if parent and c.get("id") == parent:
                owner = c["designator"]
                break
        if owner is None and txt in comp_by_des:
            owner = txt
        if owner and owner in comp_by_des:
            des_attrs.setdefault(owner, []).append(s)
    far_des = []
    for des, attrs in des_attrs.items():
        c = comp_by_des[des]
        best = None
        for s in attrs:
            if not s.get("bbox"):
                continue
            g = _rect_gap(s["bbox"], c["bbox"])
            if best is None or g < best[0]:
                best = (g, s)
        if best and best[0] > DESIGNATOR_MAX_GAP + 0.01:
            far_des.append({"designator": des, "gap_mil": round(best[0], 1),
                            "max_mil": DESIGNATOR_MAX_GAP,
                            "silk": _silk_info(best[1]),
                            "component_bbox": _bbox_out(c["bbox"])})
    add("designator_near_component", not far_des,
        (f"{len(des_attrs)} 个位号贴在所属器件旁（≤{DESIGNATOR_MAX_GAP:g}mil）"
         if not far_des else
         f"{len(far_des)} 个位号离所属器件超过 {DESIGNATOR_MAX_GAP:g}mil："
         + "，".join(f"{it['designator']} 距 {it['gap_mil']}mil" for it in far_des[:6])),
        len(far_des), far_des)

    # 3c 连接器焊盘要有网络名丝印（VIN_IN/GND/3V3 等），方便打板后辨认针脚
    label_texts = [s for s in silk if s.get("kind") == "text" and (s.get("text") or "").strip()]
    pin_missing = []
    conn_checked = 0
    for c in comps:
        des = c["designator"]
        if _designator_prefix(des) not in PIN_LABEL_PREFIXES:
            continue
        net_pads = [p for p in c.get("pads", []) if p.get("net")]
        if not net_pads:
            continue
        conn_checked += 1
        for p in net_pads:
            net = str(p["net"])
            want = net.strip().lower()
            try:
                pl = int(p.get("layer") or 1)
            except (TypeError, ValueError):
                pl = 1
            want_layer = SILK_BOTTOM if pl == 2 else SILK_TOP
            hit = None
            for t in label_texts:
                if int(t.get("layer") or SILK_TOP) != want_layer:
                    continue
                if str(t.get("text") or "").strip().lower() != want:
                    continue
                g = _rect_gap(t["bbox"], _pad_rect(p))
                if g <= PIN_LABEL_MAX_DIST + 0.01 and (hit is None or g < hit):
                    hit = g
            if hit is None:
                pin_missing.append({"designator": des, "pad": _pad_info(p, des), "net": net,
                                    "expect_text": net})
    add("connector_pin_labels", not pin_missing,
        (("连接器所有网络焊盘（含电源/地）都有网络名丝印" if conn_checked else "板上没有连接器")
         if not pin_missing else
         f"{len(pin_missing)} 个连接器焊盘缺少网络名丝印（含 GND/VCC 等电源地脚）："
         + "，".join(f"{it['designator']}.{it['pad']['number']}={it['net']}"
                     for it in pin_missing[:6])),
        len(pin_missing), pin_missing)

    # 4 文字方向统一：丝印文字/位号只允许 0°（横）和 90°（竖）两个标准方向
    bad_orient = []
    bad_orient_items = []
    for s in silk:
        if s.get("kind") not in ("text", "attr"):
            continue
        rot = s.get("rotation")
        if rot is None:
            continue
        try:
            r = float(rot) % 360.0
        except (TypeError, ValueError):
            continue
        if r <= 0.5 or abs(r - 90.0) <= 0.5:
            continue
        bad_orient.append(f"{_silk_label(s)}@{round(r, 1)}°")
        bad_orient_items.append(_silk_info(s))
    add("text_orientation_uniform", not bad_orient,
        "文字方向统一（仅 0°/90°）" if not bad_orient else
        f"{len(bad_orient)} 处文字方向未统一（180°→0°、270°→90°）：{'，'.join(bad_orient[:6])}",
        len(bad_orient), bad_orient_items)

    # 4 过孔压在异网焊盘上才算违规（真短路）；同网焊盘内的过孔是 via-in-pad（成熟工艺），放行并统计
    via_hits = []
    via_hit_items = []
    via_in_pad = 0
    for v in vias:
        try:
            vr = float(v.get("dia") or 24.0) / 2.0
        except (TypeError, ValueError):
            vr = 12.0
        vnet = str(v.get("net") or "")
        hit_diff = None
        hit_same = False
        for p, d in pads:
            r = _pad_rect(p)
            if _point_rect_dist((float(v["x"]), float(v["y"])), r) <= vr + 0.01:
                pnet = str(p.get("net") or "")
                if vnet and pnet and pnet == vnet:
                    hit_same = True
                    continue
                hit_diff = (p, d)
                break
        if hit_diff is not None:
            p, d = hit_diff
            via_hits.append(f"{d}.{p.get('number')}@{round(v['x'], 1)},{round(v['y'], 1)}")
            via_hit_items.append({"via": {"id": v.get("id"), "net": v.get("net"),
                                          "x": _r1(v["x"]), "y": _r1(v["y"]),
                                          "dia": _r1(vr * 2)},
                                  "pad": _pad_info(p, d)})
        elif hit_same:
            via_in_pad += 1
    _vop_detail = ("过孔没有压在异网焊盘上" if not via_hits else
                   f"{len(via_hits)} 个过孔压在异网焊盘上（短路风险）：{'，'.join(via_hits[:6])}")
    if via_in_pad:
        _vop_detail += f"；{via_in_pad} 个同网 via-in-pad（过孔在自身网络焊盘内，正常工艺，放行）"
    add("via_on_pad", not via_hits, _vop_detail, len(via_hits), via_hit_items)

    # 5 过孔不打在丝印上（过孔直径覆盖到的丝印框）
    vs_hits = []
    vs_items = []
    for v in vias:
        try:
            vr = float(v.get("dia") or 24.0) / 2.0
        except (TypeError, ValueError):
            vr = 12.0
        vb = {"minX": v["x"] - vr, "minY": v["y"] - vr, "maxX": v["x"] + vr, "maxY": v["y"] + vr}
        for s in silk:
            if not _rect_overlap(vb, s.get("bbox") or {}, tol=0.5):
                continue
            vs_hits.append(f"via({round(v['x'], 1)},{round(v['y'], 1)})×{_silk_label(s)}")
            vs_items.append({"via": {"id": v.get("id"), "net": v.get("net"),
                                     "x": _r1(v["x"]), "y": _r1(v["y"]), "dia": _r1(vr * 2)},
                             "silk": _silk_info(s)})
            break
    add("via_on_silkscreen", not vs_hits,
        "过孔没有压在丝印上" if not vs_hits else
        f"{len(vs_hits)} 个过孔压在丝印上：{'，'.join(vs_hits[:6])}", len(vs_hits),
        vs_items)

    # 5 电感/磁珠下方禁止区域：不走线、不过孔、不铺铜
    keepout_problems = []
    keepout_items = []
    for c in comps:
        d = c["designator"]
        if not _is_inductor(d):
            continue
        body = _inductor_body_rect(c)
        hit_lines = [l for l in lines if _seg_hits_rect(tuple(l["a"]), tuple(l["b"]), body)]
        hit_nets = sorted({(l.get("net") or "?") for l in hit_lines})
        if hit_nets:
            keepout_problems.append(f"{d} 下方走线 {hit_nets[:4]}")
            keepout_items.append({"designator": d, "problem": "lines", "nets": hit_nets[:4],
                                  "line_ids": [l.get("id") for l in hit_lines[:12]],
                                  "bbox": _bbox_out(body)})
        under_vias = [v for v in vias
                      if body["minX"] <= v["x"] <= body["maxX"]
                      and body["minY"] <= v["y"] <= body["maxY"]]
        if under_vias:
            keepout_problems.append(f"{d} 下方过孔 {len(under_vias)} 个")
            keepout_items.append({"designator": d, "problem": "vias",
                                  "via_ids": [v.get("id") for v in under_vias[:12]],
                                  "bbox": _bbox_out(body)})
        covered = False
        for r in regions:
            rbox = r.get("bbox")
            try:
                rlayer = int(r.get("layer"))
            except (TypeError, ValueError):
                rlayer = None
            if not rbox or rlayer != MULTI_LAYER:
                continue
            try:
                rt = [int(x) for x in (r.get("rule_type") or [])]
            except (TypeError, ValueError):
                rt = []
            if KEEPOUT_NO_WIRES in rt and KEEPOUT_NO_POURS in rt:
                if (rbox["minX"] <= body["minX"] + 1 and rbox["minY"] <= body["minY"] + 1 and
                        rbox["maxX"] >= body["maxX"] - 1 and rbox["maxY"] >= body["maxY"] - 1):
                    covered = True
                    break
        if not covered and pours:
            keepout_problems.append(f"{d} 下方没有禁布区，铺铜会盖到")
            keepout_items.append({"designator": d, "problem": "no_keepout",
                                  "bbox": _bbox_out(body)})
    if not any(_is_inductor(c["designator"]) for c in comps):
        add("inductor_keepout", True, "板上没有电感/磁珠")
    else:
        add("inductor_keepout", not keepout_problems,
            "电感下方禁布区完整（无走线/过孔，铺铜已避让）" if not keepout_problems
            else "；".join(keepout_problems[:6]), len(keepout_problems),
            keepout_items)

    # 7 铺铜贴板框：所有铜层铺铜外沿必须贴到板框线，不能内缩留边
    if box:
        pour_bad = []
        pour_items = []
        for p in pours:
            try:
                pl = int(p.get("layer"))
            except (TypeError, ValueError):
                continue
            if not _is_copper_layer(pl):
                continue
            out = p.get("outline") or p.get("bbox")
            if not out:
                continue
            # 轮廓多边形精确；只有填充 bbox 时可能被铺铜安全间距内缩几 mil
            tol = 2.0 if p.get("outline") else 8.0
            gaps = {
                "left": round(out["minX"] - box["minX"], 2),
                "right": round(box["maxX"] - out["maxX"], 2),
                "bottom": round(out["minY"] - box["minY"], 2),
                "top": round(box["maxY"] - out["maxY"], 2),
            }
            if max(abs(v) for v in gaps.values()) > tol:
                basis_note = "" if p.get("outline") else "（未读到轮廓多边形，按填充范围量，会被安全间距内缩）"
                pour_bad.append(f"{p.get('net')}@L{pl} 距板框 {gaps}{basis_note}")
                pour_items.append({"id": p.get("id"), "net": p.get("net"), "layer": pl,
                                   "outline": _bbox_out(out), "gaps_mil": gaps,
                                   "basis": "outline" if p.get("outline") else "fill_bbox"})
        add("pour_board_outline", not pour_bad,
            ("铺铜均贴到板框线" if pours else "没有铺铜") if not pour_bad else
            f"{len(pour_bad)} 块铺铜没有贴到板框线：{'；'.join(pour_bad[:4])}",
            len(pour_bad), pour_items)
    else:
        add("pour_board_outline", True, "没有板框，跳过")

    # 8 过孔在铜区里：与铺铜同网的过孔必须落在该网每个铜层铺铜区内
    vp_bad = []
    vp_items = []
    for v in vias:
        net = v.get("net")
        same = []
        for p in pours:
            try:
                pl = int(p.get("layer"))
            except (TypeError, ValueError):
                continue
            if _is_copper_layer(pl) and p.get("net") == net:
                out = p.get("outline") or p.get("bbox")
                if out:
                    same.append((pl, p, out))
        if not same:
            continue
        outside = []
        for pl, p, out in same:
            inside = (out["minX"] - 0.5 <= v["x"] <= out["maxX"] + 0.5 and
                      out["minY"] - 0.5 <= v["y"] <= out["maxY"] + 0.5)
            if not inside:
                outside.append(pl)
        if outside:
            vp_bad.append(f"{net} via@({round(v['x'], 1)},{round(v['y'], 1)}) 在 L{outside} 铺铜外")
            vp_items.append({"via": {"id": v.get("id"), "net": net,
                                     "x": _r1(v["x"]), "y": _r1(v["y"])},
                             "outside_layers": outside})
    add("via_in_pour", not vp_bad,
        "同网过孔都在铺铜铜区内" if not vp_bad else
        f"{len(vp_bad)} 个过孔落在同网铺铜外：{'；'.join(vp_bad[:6])}", len(vp_bad),
        vp_items)

    # 9 布线完整性：同网焊盘必须连到同一个铜岛（电源网走平面，跳过）
    islands = _net_islands(data)
    if islands:
        listed = sorted(islands.items())
        head = "，".join(f"{n}（{k} 岛）" for n, k in listed[:8])
        more = f" 等 {len(listed)} 个" if len(listed) > 8 else ""
        add("routing_complete", False, f"未布通：{head}{more}", len(listed),
            [{"net": n, "islands": k} for n, k in listed])
    else:
        add("routing_complete", True, "所有网络已连通（含电源/地及底层/内层铜皮）")

    # 7 异网焊盘短路（摆放错了，不是布线问题）
    shorts = _pad_conflicts(data)
    if shorts:
        head = "，".join(f"{a}.{na}×{b}.{nb}" for a, na, b, nb, _ in shorts[:6])
        add("pad_short", False, f"{len(shorts)} 处异网焊盘重叠：{head}", len(shorts),
            [{"a": a, "net_a": na, "b": b, "net_b": nb, "area": area}
             for a, na, b, nb, area in shorts])
    else:
        add("pad_short", True, "没有异网焊盘重叠")

    # 8 器件干涉（同层外框重叠）
    overlaps = _component_overlaps(data)
    if overlaps:
        head = "，".join(f"{a}/{b} {ox:.0f}×{oy:.0f}mil" for a, b, ox, oy in overlaps[:6])
        by_des = {c["designator"]: c for c in comps}
        add("component_overlap", False, f"{len(overlaps)} 对器件外框重叠：{head}", len(overlaps),
            [{"a": a, "b": b, "overlap_x": ox, "overlap_y": oy,
              "a_bbox": _bbox_out(by_des[a]["bbox"]), "b_bbox": _bbox_out(by_des[b]["bbox"])}
             for a, b, ox, oy in overlaps])
    else:
        add("component_overlap", True, "器件外框没有重叠")

    passed = sum(1 for r in results if r["ok"])
    return {"passed": passed, "total": len(results), "rules": results}


# ---------------------------------------------------------------- 布局度量与三阶段检查

_MIL_TO_MM = 0.0254

_DRC_JS = r"""
const res = await eda.pcb_Drc.check(true, false, true);
const items = [];
function objType(n, key) {
  const o = n[key];
  if (o && typeof o === 'object' && o.typeName) return String(o.typeName);
  const ed = n.explanation && n.explanation.errData;
  if (ed && ed[key + 'Type']) return String(ed[key + 'Type']);
  return '';
}
function objSuffix(n, key) {
  const o = n[key];
  if (o && typeof o === 'object' && o.suffix) return String(o.suffix);
  const ed = n.explanation && n.explanation.errData;
  if (ed && ed[key + 'Suffix']) return String(ed[key + 'Suffix']);
  return '';
}
function objLabel(n, key) {
  return (objType(n, key) + ' ' + objSuffix(n, key)).trim();
}
function fill(str, params) {
  return String(str || '').replace(/\{(\w+)\}/g, function (m, k) {
    const v = params[k];
    return (v !== undefined && v !== null) ? String(v) : m;
  });
}
function walk(nodes, group) {
  for (const n of (nodes || [])) {
    if (Array.isArray(n.list) && n.list.length) { walk(n.list, n.name || group); continue; }
    const exp = n.explanation;
    const isObj = exp && typeof exp === 'object';
    const params = isObj && exp.param ? Object.assign({}, exp.param) : {};
    // param 里的 {obj1}/{obj2} 只是占位文案（Object 1 / object 2），换成真实对象类型 + (网络): 编号
    if (n.obj1) params.obj1 = objLabel(n, 'obj1');
    if (n.obj2) params.obj2 = objLabel(n, 'obj2');
    const errData = isObj ? (exp.errData || {}) : {};
    const tmpl = exp ? (typeof exp === 'string' ? exp : (exp.str || '')) : (n.name || '');
    const msg = fill(tmpl, params);
    if (!n.name && !msg && !n.ruleName) continue;
    const pos = n.pos || errData.position || null;
    items.push({
      rule: n.ruleName || n.errorType || n.name || '',
      type: n.errorType || '',
      group: group || '',
      object: n.errorObjType || '',
      net: n.net || errData.net || '',
      layer: n.layer || '',
      message: msg,
      pos_mil: pos ? { x: Math.round(pos.x * 10), y: Math.round(pos.y * 10) } : null
    });
  }
}
walk(Array.isArray(res) ? res : [], '');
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


_PRE_ROUTE_SKIP = ("routing_complete", "inductor_keepout", "via_on_silkscreen",
                   "pour_board_outline", "via_in_pour", "connector_pin_labels")


def review_board(session_id: str, stage: str = "during") -> dict:
    """布局前/中/后检查材料：几何度量 + 基本规则审计 + 阶段说明。

    只给数字和失败项，不替模型下结论。stage:
      before  = 原理图同步后、摆放前：看板框/器件/连接器度量，定分区与板框
      during  = 摆放后、布线前：看重叠、丝印、器件外框
      after   = 布线后、投板前：加上走线/过孔/电感禁布/连通 + 详细 DRC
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
    return out
