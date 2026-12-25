"""原理图功能分区布局引擎。

给 eda 插件和 chat 工具循环共用，解决「原理图器件乱摆、标签互相压住」的问题：

- 按功能给器件分区（电源 / 主控 / 时钟 / 复位 / 调试 / USB / LED / 接口）
- 每个分区单独排版，器件不重叠，标签文字朝外、互不重叠
- 分区用矩形框起并写功能名，框与框之间留间距
- 标签跟着器件走，并重新贴回引脚端点，保证网络不断

坐标单位是原理图单位（0.01 inch = 10 mil）。EDA 侧只通过 lceda-pro CLI 调用。
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import heapq
import json
import math
import subprocess
import time
from pathlib import Path

DEFAULT_EXE = r"D:\software\嘉立创EDA\lceda-pro\lceda-pro.exe"

# 原理图文字默认字号 8（标签 / 位号），分区标题 16
LABEL_SIZE = 8.0
LABEL_HEIGHT = 8.0
LABEL_STUB = 40.0
TITLE_SIZE = 16.0
TITLE_BAND = 34.0
ZONE_PAD = 26.0
ZONE_GAP = 140.0
ITEM_GAP = 46.0
TEXT_GAP = 8.0

ZONE_ORDER = ["电源", "主控", "时钟", "复位", "调试接口", "USB接口", "接口", "LED指示", "其他"]
ZONE_COLORS = {
    "电源": "#DC2626",
    "主控": "#2563EB",
    "时钟": "#7C3AED",
    "复位": "#D97706",
    "调试接口": "#059669",
    "USB接口": "#0891B2",
    "接口": "#4B5563",
    "LED指示": "#CA8A04",
    "其他": "#6B7280",
}

# 原理图图页尺寸（10mil），按嘉立创 EDA 实测
SHEET_SIZES = {
    "A4": (1170.0, 825.0),
    "A3": (1655.0, 1170.0),
    "A2": (2338.0, 1652.0),
    "A1": (3304.0, 2338.0),
}
SHEET_ORDER = ["A4", "A3", "A2", "A1"]
SHEET_MARGIN = 40.0
SHEET_BOTTOM_RESERVE = 150.0  # 标题栏占位，内容不要压到这里

_MCU_NAMES = ("STM32", "STM8", "STC", "ESP", "GD32", "CH32", "ATmega", "ATMEGA",
              "PIC", "NRF", "RP2040", "MSP430", "MK", "LPC", "TMS320", "CY8C")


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


# 工具运行时钩子（由 eda 插件在调用前设置）：允许进度上报 / 取消 / deadline
_RUNTIME: contextvars.ContextVar = contextvars.ContextVar("sch_layout_runtime", default=None)


@contextlib.contextmanager
def tool_scope(abort_check=None, progress=None, deadline_at=None):
    token = _RUNTIME.set({"abort": abort_check, "progress": progress,
                          "deadline_at": deadline_at})
    try:
        yield
    finally:
        _RUNTIME.reset(token)


def _hook_check() -> None:
    hooks = _RUNTIME.get() or {}
    abort = hooks.get("abort")
    if callable(abort):
        abort()
    deadline = hooks.get("deadline_at")
    if deadline is not None:
        try:
            if time.time() > float(deadline):
                raise TimeoutError("sch_layout 超过 deadline")
        except (TypeError, ValueError):
            pass


def _hook_progress(phase: str, message: str = "", current=None, total=None, **detail) -> None:
    hooks = _RUNTIME.get() or {}
    fn = hooks.get("progress")
    if callable(fn):
        try:
            fn(phase, message, current=current, total=total, **detail)
        except Exception:  # noqa: BLE001
            pass


def _invoke(session_id: str, code: str, args: dict | None = None,
            timeout_ms: int = 120000) -> dict:
    exe = _exe()
    if not Path(exe).is_file():
        raise RuntimeError(f"找不到 lceda-pro: {exe}")
    cmd = [exe, "invoke", "--session", session_id, "--code-file", "-",
           "--timeout", str(timeout_ms)]
    if args is not None:
        cmd += ["--args", json.dumps(args, ensure_ascii=False)]
    hooks = _RUNTIME.get() or {}
    if hooks.get("abort") or hooks.get("progress") or hooks.get("deadline_at") is not None:
        _hook_check()
        proc_obj = subprocess.Popen(cmd, stdin=subprocess.PIPE if code is not None else None,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        data = code.encode("utf-8")
        started = time.time()
        last_progress = 0.0
        limit = time.time() + timeout_ms / 1000.0 + 60
        try:
            while True:
                try:
                    out_b, err_b = proc_obj.communicate(input=data if data else None, timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    data = None
                    _hook_check()
                    now = time.time()
                    if now - last_progress >= 2.0:
                        last_progress = now
                        _hook_progress("waiting", f"等待 lceda-pro 响应（已等 {now - started:.0f}s）")
                    if now > limit:
                        proc_obj.kill()
                        try:
                            proc_obj.communicate(timeout=5)
                        except Exception:
                            pass
                        raise TimeoutError(f"lceda-pro 命令超时（{timeout_ms} ms）")
        except BaseException:
            try:
                proc_obj.kill()
            except OSError:
                pass
            try:
                proc_obj.communicate(timeout=5)
            except Exception:
                pass
            raise
        raw = out_b.decode("utf-8", "replace").strip()
        err_text = err_b.decode("utf-8", "replace").strip()
        returncode = proc_obj.returncode
    else:
        proc = subprocess.run(
            cmd, input=code.encode("utf-8"), capture_output=True,
            timeout=timeout_ms / 1000.0 + 60,
        )
        raw = proc.stdout.decode("utf-8", "replace").strip()
        err_text = proc.stderr.decode("utf-8", "replace").strip()
        returncode = proc.returncode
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
        raise RuntimeError(f"lceda-pro 返回非 JSON: {(raw or err_text)[:400]}")
    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        raise RuntimeError(f"{error.get('code')}: {error.get('message')}")
    return envelope.get("value")


# ------------------------------------------------------------------ 文本度量

def text_width(text: str, size: float = LABEL_SIZE) -> float:
    """按 EDA 默认字体估算文字宽度。CJK 约 1 字号宽，ASCII 约 0.53~0.6。"""
    total = 0.0
    for ch in str(text or ""):
        code = ord(ch)
        if code > 0x2E80:
            total += size
        elif ch in " .,:;|!'`":
            total += size * 0.38
        elif ch.isupper() or ch.isdigit():
            total += size * 0.60
        elif ch in "il":
            total += size * 0.35
        else:
            total += size * 0.52
    return max(size * 0.6, total)


def label_local_rect(net: str, rotation: float, stub: float = LABEL_STUB) -> list[float]:
    """网络标签相对引脚端点的包围盒（含引线）。

    网表标签的文字总是从锚点向右延伸（EDA 在引线上会忽略 rotation 的左右方向），
    所以左侧引脚要先把锚点左移一个文字宽度，文字才不会越回器件。
    """
    tw = text_width(net)
    h = LABEL_HEIGHT
    rot = int(round(rotation)) % 360
    if rot == 90:   # 顶部引脚：引线向上，文字水平
        return [0.0, 0.0, tw, stub + h]
    if rot == 270:  # 底部引脚：引线向下，文字水平
        return [0.0, -stub, tw, 0.0]
    if rot == 180:  # 左侧引脚：引线向左，文字在引线末端向右
        return [-stub - tw, 0.0, -stub, h]
    return [0.0, 0.0, stub + tw, h]


# ------------------------------------------------------------------ 几何工具

def _union(a: list[float], b: list[float]) -> list[float]:
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _overlap(a: list[float], b: list[float], margin: float = 0.0) -> bool:
    return (a[0] < b[2] - margin and a[2] > b[0] + margin
            and a[1] < b[3] - margin and a[3] > b[1] + margin)


def _area(rect: list[float]) -> float:
    return max(0.0, rect[2] - rect[0]) * max(0.0, rect[3] - rect[1])


# ------------------------------------------------------------------ 读取原理图

_READ_JS = r"""
const args = __ARGS__;
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const all = await eda.dmt_Schematic.getAllSchematicsInfo();

async function countParts(s) {
  const p = (s.page || [])[0];
  if (!p) return 0;
  const tab = await eda.dmt_EditorControl.openDocument(p.uuid);
  if (!tab) return 0;
  await eda.dmt_EditorControl.waitForDocumentReady(tab, 30000);
  await eda.sch_Document.waitForAllDocsConsistent();
  return (await eda.sch_PrimitiveComponent.getAll('part')).length;
}

let target = null;
if (args.schematic) target = all.find(s => s.name === args.schematic) || null;
if (!target) {
  const board = (info.data || []).find(b => b.schematic && b.schematic.page && b.schematic.page.length);
  if (board) target = all.find(s => s.name === board.schematic.name) || board.schematic;
}
if (!target) target = all[0];
if (!target) throw new Error('工程里没有原理图');
let page = args.page ? (target.page || []).find(p => p.name === args.page) : (target.page || [])[0];
if (!page) throw new Error('原理图里没有图页');

const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
await eda.sch_Document.waitForAllDocsConsistent();
let comps = await eda.sch_PrimitiveComponent.getAll('part');

if (!comps.length && !args.schematic) {
  for (const s of all) {
    if (s.name === target.name) continue;
    if (await countParts(s) > 0) {
      const p = (s.page || [])[0];
      const tab = await eda.dmt_EditorControl.openDocument(p.uuid);
      await eda.dmt_EditorControl.waitForDocumentReady(tab, 30000);
      await eda.sch_Document.waitForAllDocsConsistent();
      comps = await eda.sch_PrimitiveComponent.getAll('part');
      if (comps.length) { target = s; page = p; break; }
    }
  }
}

const ctx = { projectId: info.uuid, schematicName: target.name, pageName: page.name };

const result = { target: ctx, pageUuid: page.uuid, ready, components: [], labels: [], flags: [], texts: [], rectangles: [], wires: [] };
for (const c of comps) {
  const id = c.getState_PrimitiveId();
  let bb = null;
  try { bb = await eda.sch_Primitive.getPrimitivesBBox([id]); } catch (e) { bb = null; }
  const pins = (await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id)) || [];
  const attrs = (await eda.sch_PrimitiveAttribute.getAll(id)) || [];
  const pick = async (keys) => {
    const a = attrs.find(x => keys.includes(x.getState_Key()));
    if (!a) return null;
    let bb = null;
    try { bb = await eda.sch_Primitive.getPrimitivesBBox([a.getState_PrimitiveId()]); } catch (err) { bb = null; }
    return { id: a.getState_PrimitiveId(), key: a.getState_Key(), value: a.getState_Value(),
             x: a.getState_X(), y: a.getState_Y(), align: a.getState_AlignMode(), bbox: bb };
  };
  result.components.push({
    id, designator: c.getState_Designator(), name: c.getState_Name(),
    x: c.getState_X(), y: c.getState_Y(), rotation: c.getState_Rotation(),
    mirror: c.getState_Mirror(), bbox: bb,
    pins: pins.map(p => ({ x: p.x, y: p.y, number: p.pinNumber, name: p.pinName,
                           rotation: p.rotation, length: p.pinLength,
                           id: p.primitiveId || null,
                           noConnected: !!p.noConnected })),
    designatorAttr: await pick(['Designator']),
    valueAttr: await pick(['Value', 'Name']),
  });
}

// 页面元素：网络标签 + 导线（导线不支持重排，只做提示）
let minX = 0, minY = 0, maxX = 2000, maxY = 2000;
if (result.components.length) {
  minX = Math.min(...result.components.map(c => c.bbox ? c.bbox.minX : c.x));
  minY = Math.min(...result.components.map(c => c.bbox ? c.bbox.minY : c.y));
  maxX = Math.max(...result.components.map(c => c.bbox ? c.bbox.maxX : c.x));
  maxY = Math.max(...result.components.map(c => c.bbox ? c.bbox.maxY : c.y));
}
const region = { minX: minX - 4000, minY: minY - 4000, maxX: maxX + 4000, maxY: maxY + 4000 };
let els = { value: [] };
try {
  els = await eda.sch_Document.getElementsInRegion({ ...ctx, region, types: ['NetLabel', 'Wire'] });
} catch (e) { els = { value: [] }; }
for (const e of (els.value || [])) {
  if (e.type === 'Wire') {
    result.wires.push({ id: e.primitiveId, net: e.net || '', line: e.line || [] });
    continue;
  }
  let bb = null;
  try { bb = await eda.sch_Primitive.getPrimitivesBBox([e.primitiveId]); } catch (err) { bb = null; }
  result.labels.push({ id: e.primitiveId, net: e.net || '', text: e.text || e.net || '',
                       x: e.x, y: e.y, rotation: e.rotation, bbox: bb,
                       parentId: e.parentId || null });
}

try {
  const texts = await eda.sch_PrimitiveText.getAll();
  for (const t of (texts || [])) {
    const id = t.primitiveId || (typeof t.getState_PrimitiveId === 'function' ? t.getState_PrimitiveId() : null);
    if (!id) continue;
    result.texts.push({ id, text: t.content || '', x: t.x, y: t.y, rotation: t.rotation || 0 });
  }
} catch (e) { result.texts = []; }

try {
  const rects = await eda.sch_PrimitiveRectangle.getAll();
  for (const r of (rects || [])) {
    const id = r.primitiveId || (typeof r.getState_PrimitiveId === 'function' ? r.getState_PrimitiveId() : null);
    if (!id) continue;
    let bb = null;
    try { bb = await eda.sch_Primitive.getPrimitivesBBox([id]); } catch (e) { bb = null; }
    let color = '', sw = null;
    try { color = r.getState_Color ? (r.getState_Color() || '') : ''; } catch (e) {}
    try { sw = r.getState_LineWidth ? r.getState_LineWidth() : null; } catch (e) {}
    result.rectangles.push({
      id, x: r.getState_TopLeftX(), y: r.getState_TopLeftY(),
      w: r.getState_Width(), h: r.getState_Height(),
      color: color, stroke_width: sw,
      bbox: bb && bb.minX !== undefined ? {
        minX: bb.minX, minY: bb.minY, maxX: bb.maxX, maxY: bb.maxY,
      } : null,
    });
  }
} catch (e) { result.rectangles = []; }

try { result.overlaps = await eda.sch_Document.checkComponentOverlaps(); } catch (e) { result.overlaps = null; }
try {
  const flags = await eda.sch_PrimitiveComponent.getAll('netflag');
  for (const f of flags) {
    const id = f.getState_PrimitiveId();
    let bb = null;
    try { bb = await eda.sch_Primitive.getPrimitivesBBox([id]); } catch (e) { bb = null; }
    let frot = 0, fmir = false;
    try { frot = f.getState_Rotation(); } catch (e) { frot = 0; }
    try { fmir = !!f.getState_Mirror(); } catch (e) { fmir = false; }
    result.flags.push({ id, net: f.getState_Net(), x: f.getState_X(), y: f.getState_Y(),
                        rotation: frot, mirror: fmir, bbox: bb });
  }
} catch (e) { /* netflag 类型在旧版本可能不可用 */ }
try {
  const sheets = await eda.sch_PrimitiveComponent.getAll('sheet');
  result.sheet = sheets.length
    ? await eda.sch_Primitive.getPrimitivesBBox([sheets[0].getState_PrimitiveId()])
    : null;
} catch (e) { result.sheet = null; }
try {
  const pi = await eda.dmt_Schematic.getSchematicPageInfo(page.uuid);
  result.pageInfo = pi || null;
} catch (e) { result.pageInfo = null; }
return result;
"""


def read_schematic(session_id: str, schematic: str | None = None,
                   page: str | None = None) -> dict:
    args = {"schematic": schematic, "page": page}
    code = _READ_JS.replace("__ARGS__", json.dumps(args, ensure_ascii=False))
    data = _invoke(session_id, code, timeout_ms=180000)
    if not isinstance(data, dict):
        raise RuntimeError("读取原理图返回格式异常")
    return data


# ------------------------------------------------------------------ 分组

def _net_kind(net: str) -> str:
    n = str(net or "").upper()
    if "GND" in n or "VSS" in n or n in {"AGND", "PGND", "EARTH"}:
        return "gnd"
    if any(k in n for k in ("VCC", "VDD", "3V3", "5V", "VBUS", "VIN", "+5", "+3", "VBAT")):
        return "power"
    if any(k in n for k in ("USB", "DP", "DN", "D+", "D-", "CC1", "CC2", "SBU")):
        return "usb"
    if any(k in n for k in ("SWD", "SWCLK", "SWDIO", "JTAG", "TCK", "TMS", "TDO", "TDI")):
        return "debug"
    if any(k in n for k in ("OSC", "XTAL", "HSE", "LSE")):
        return "clock"
    if any(k in n for k in ("NRST", "RESET", "BOOT", "RST")):
        return "reset"
    if "LED" in n:
        return "led"
    if any(k in n for k in ("TX", "RX", "SDA", "SCL", "MOSI", "MISO", "SCK", "SPI",
                            "I2C", "CAN", "UART", "PWM", "ADC")):
        return "interface"
    return "signal"


def _designator_prefix(comp: dict) -> str:
    des = str(comp.get("designator") or "")
    letters = "".join(ch for ch in des if ch.isalpha()).upper()
    return letters


def _is_mcu(comp: dict) -> bool:
    name = str(comp.get("name") or "").upper()
    if any(k in name for k in _MCU_NAMES):
        return True
    return len(comp.get("pins") or []) >= 16 and _designator_prefix(comp) == "U"


def _component_nets(comp: dict) -> set[str]:
    nets = {str(n) for n in (comp.get("nets") or []) if n}
    nets.update(str(l.get("net") or "") for l in comp.get("attached", []) if l.get("net"))
    return nets


# ------------------------------------------------------------------ 连线规划（导线优先 / 电源地符号 / 非连接）

WIRE_STUB = 20.0
FLAG_STUB = 22.0
FLAG_STAGGER = 26.0
WIRE_MAX_SPAN = 700.0
ROUTE_CLEARANCE = 2.0
ROUTE_BEND_COST = 16.0
ROUTE_BOUNDS_PAD = 40.0


def pin_dir(rotation) -> tuple[float, float]:
    """引脚朝向：0 右 / 90 上 / 180 左 / 270 下（原理坐标 +y 向上）。"""
    try:
        rot = int(round(float(rotation or 0))) % 360
    except (TypeError, ValueError):
        rot = 0
    return {0: (1.0, 0.0), 90: (0.0, 1.0),
            180: (-1.0, 0.0), 270: (0.0, -1.0)}.get(rot, (1.0, 0.0))


def _points_from_line(line) -> list[tuple[float, float]]:
    if not line:
        return []
    if isinstance(line[0], (int, float)):
        pts = []
        for i in range(0, len(line) - 1, 2):
            pts.append((float(line[i]), float(line[i + 1])))
        return pts
    out = []
    for p in line:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            out.append((float(p[0]), float(p[1])))
    return out


def _same_pt(a, b, tol: float = 0.6) -> bool:
    return abs(float(a[0]) - float(b[0])) <= tol and abs(float(a[1]) - float(b[1])) <= tol


def _line_segments(line) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """把 EDA 导线 line 还原成真实几何线段。

    EDA 回读多段导线的 line 不是折线顶点序列，而是成对的线段端点：
    ``[p1, p0, p2, p1, p3, p2]`` 表示 p0-p1、p1-p2、p2-p3。若按折线顺序取
    相邻点会凭空多出 p0-p2、p1-p3 这类斜向假线段，审计会误报导线压器件。
    写入时我们仍传折线顶点，_apply_js 原样写入即可。这里两种格式都兼容。
    """
    pts = _points_from_line(line)
    if len(pts) < 2:
        return []
    if len(pts) == 2:
        return [(pts[0], pts[1])]
    n_pairs = len(pts) // 2
    if len(pts) % 2 == 0 and n_pairs > 1 and all(
            _same_pt(pts[2 * i + 1], pts[2 * i - 2]) for i in range(1, n_pairs)):
        return [(pts[2 * i], pts[2 * i + 1]) for i in range(n_pairs)]
    return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]


def _pt_on_segment(pt, a, b, tol: float = 0.6) -> bool:
    x, y = float(pt[0]), float(pt[1])
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    if abs(ax - bx) <= tol:
        if abs(x - ax) > tol:
            return False
        return min(ay, by) - tol <= y <= max(ay, by) + tol
    if abs(ay - by) <= tol:
        if abs(y - ay) > tol:
            return False
        return min(ax, bx) - tol <= x <= max(ax, bx) + tol
    return False


def _seg_intersects_rect(a, b, rect) -> bool:
    """轴对齐线段与矩形内部是否相交（边界不算）。"""
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    x0, y0, x1, y1 = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
    if x0 > x1:
        x0, x1 = x1, x0
    if y0 > y1:
        y0, y1 = y1, y0
    if abs(ax - bx) < 1e-6:
        if not (x0 < ax < x1):
            return False
        lo, hi = sorted((ay, by))
        return hi > y0 and lo < y1
    if abs(ay - by) < 1e-6:
        if not (y0 < ay < y1):
            return False
        lo, hi = sorted((ax, bx))
        return hi > x0 and lo < x1
    return False


def _dist_point_seg(pt, a, b) -> float:
    px, py = float(pt[0]), float(pt[1])
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    if abs(ax - bx) < 1e-6:
        if min(ay, by) - 1e-6 <= py <= max(ay, by) + 1e-6:
            return abs(px - ax)
        return math.hypot(px - ax, py - min((ay, by), key=lambda v: abs(v - py)))
    if abs(ay - by) < 1e-6:
        if min(ax, bx) - 1e-6 <= px <= max(ax, bx) + 1e-6:
            return abs(py - ay)
        return math.hypot(px - min((ax, bx), key=lambda v: abs(v - px)), py - ay)
    return 1e9


def _seg_intersect(a, b, c, d, tol: float = 0.4):
    """两条轴对齐线段的交点：None / 'overlap' / (x, y)。"""
    ah = abs(a[1] - b[1]) < 1e-6
    ch = abs(c[1] - d[1]) < 1e-6
    if ah and ch:
        if abs(a[1] - c[1]) > tol:
            return None
        a0, a1 = sorted((a[0], b[0]))
        c0, c1 = sorted((c[0], d[0]))
        lo = max(a0, c0); hi = min(a1, c1)
        if hi - lo > tol:
            return 'overlap'
        if hi - lo >= -tol:
            return (lo, a[1])
        return None
    if (not ah) and (not ch):
        if abs(a[0] - c[0]) > tol:
            return None
        a0, a1 = sorted((a[1], b[1]))
        c0, c1 = sorted((c[1], d[1]))
        lo = max(a0, c0); hi = min(a1, c1)
        if hi - lo > tol:
            return 'overlap'
        if hi - lo >= -tol:
            return (a[0], lo)
        return None
    if ah:
        a0, a1 = sorted((a[0], b[0]))
        c0, c1 = sorted((c[1], d[1]))
        x = c[0]; y = a[1]
        if a0 - tol <= x <= a1 + tol and c0 - tol <= y <= c1 + tol:
            return (x, y)
        return None
    c0, c1 = sorted((c[0], d[0]))
    a0, a1 = sorted((a[1], b[1]))
    x = a[0]; y = c[1]
    if c0 - tol <= x <= c1 + tol and a0 - tol <= y <= a1 + tol:
        return (x, y)
    return None


def _simplify_polyline(points) -> list[list[float]]:
    out: list[tuple[float, float]] = []
    for p in points or []:
        p = (round(float(p[0]), 3), round(float(p[1]), 3))
        if out and abs(out[-1][0] - p[0]) < 0.05 and abs(out[-1][1] - p[1]) < 0.05:
            continue
        out.append(p)
    if len(out) <= 2:
        return [[p[0], p[1]] for p in out]
    res = [out[0]]
    for i in range(1, len(out) - 1):
        a, b, c = res[-1], out[i], out[i + 1]
        if (abs(a[0] - b[0]) < 0.05 and abs(b[0] - c[0]) < 0.05) or \
           (abs(a[1] - b[1]) < 0.05 and abs(b[1] - c[1]) < 0.05):
            continue
        res.append(b)
    res.append(out[-1])
    return [[p[0], p[1]] for p in res]


class _UF:
    def __init__(self):
        self.p = {}

    def add(self, x):
        if x not in self.p:
            self.p[x] = x

    def find(self, x):
        self.add(x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def resolve_pin_nets(components, labels, wires, flags):
    """从标签、导线、网络符号还原每个引脚所属网络。

    返回 (pin_nets, nets, warnings)：
    - pin_nets: {(designator, pin_index): net_name}
    - nets: {net_name: [{designator, pin_index, number, name, x, y, rotation}]}
    """
    uf = _UF()
    pin_refs = []
    for comp in components or []:
        des = str(comp.get("designator") or "")
        for idx, pin in enumerate(comp.get("pins") or []):
            k = ("pin", des, int(idx))
            uf.add(k)
            pin_refs.append((k, des, int(idx), pin))

    def pins_at(px, py, tol=0.6):
        out = []
        for k, des, idx, pin in pin_refs:
            if abs(float(pin.get("x") or 0) - px) <= tol and \
               abs(float(pin.get("y") or 0) - py) <= tol:
                out.append(k)
        return out

    # 引脚重叠（直接接触）也算连通
    point_map = {}
    for k, des, idx, pin in pin_refs:
        key = (round(float(pin.get("x") or 0), 1), round(float(pin.get("y") or 0), 1))
        point_map.setdefault(key, []).append(k)
    for keys in point_map.values():
        for k in keys[1:]:
            uf.union(keys[0], k)

    # 导线按 id 合并
    wires_by_id = {}
    for w in wires or []:
        wid = str(w.get("id") or "")
        entry = wires_by_id.setdefault(wid, {"id": wid, "net": str(w.get("net") or "").strip(), "lines": []})
        if not entry["net"] and w.get("net"):
            entry["net"] = str(w.get("net")).strip()
        segs = _line_segments(w.get("line"))
        if segs:
            entry["lines"].append(segs)
    wire_nodes = []
    for wid, entry in wires_by_id.items():
        node = ("wire", wid)
        uf.add(node)
        wire_nodes.append((node, entry))
        allpts = [p for segs in entry["lines"] for seg in segs for p in seg]
        hit_pins = set()
        for px, py in allpts:
            for k in pins_at(px, py):
                uf.union(node, k)
                hit_pins.add(k)
        # 引脚落在导线线段中段（T 型连接）也算连上
        for k, _des, _idx, pin in pin_refs:
            if k in hit_pins:
                continue
            pt = (float(pin.get("x") or 0), float(pin.get("y") or 0))
            if any(_pt_on_segment(pt, a, b, 0.6)
                   for segs in entry["lines"] for a, b in segs):
                uf.union(node, k)
                hit_pins.add(k)

    # 导线-导线：一条导线的顶点落在另一条线段（含端点）上即连通
    for i in range(len(wire_nodes)):
        node_a, entry_a = wire_nodes[i]
        pts_a = [p for segs in entry_a["lines"] for seg in segs for p in seg]
        segs_a = [seg for segs in entry_a["lines"] for seg in segs]
        for j in range(i + 1, len(wire_nodes)):
            node_b, entry_b = wire_nodes[j]
            pts_b = [p for segs in entry_b["lines"] for seg in segs for p in seg]
            segs_b = [seg for segs in entry_b["lines"] for seg in segs]
            hit = any(_pt_on_segment(p, a, b, 0.6) for p in pts_a for a, b in segs_b)
            if not hit:
                hit = any(_pt_on_segment(p, a, b, 0.6) for p in pts_b for a, b in segs_a)
            if hit:
                uf.union(node_a, node_b)

    # 标签对象挂到的引脚（prepare_components 写入 attached；也按对象身份找）
    label_owner = {}
    for comp in components or []:
        des = str(comp.get("designator") or "")
        for lab in comp.get("attached") or []:
            idx = lab.get("pinIndex")
            if idx is not None:
                label_owner[id(lab)] = ("pin", des, int(idx))

    label_nodes = []
    for li, lab in enumerate(labels or []):
        node = ("label", li)
        uf.add(node)
        label_nodes.append((node, lab))
        owner = label_owner.get(id(lab))
        if owner is not None:
            uf.union(node, owner)
        pid = lab.get("parentId")
        if pid is not None and ("wire", str(pid)) in uf.p:
            uf.union(node, ("wire", str(pid)))
        lx, ly = float(lab.get("x") or 0), float(lab.get("y") or 0)
        for k in pins_at(lx, ly, 1.0):
            uf.union(node, k)

    flag_nodes = []
    for fi, fl in enumerate(flags or []):
        node = ("flag", fi)
        uf.add(node)
        flag_nodes.append((node, fl))
        fx, fy = float(fl.get("x") or 0), float(fl.get("y") or 0)
        for k in pins_at(fx, fy, 0.8):
            uf.union(node, k)
        for wn, entry in wire_nodes:
            if any(_pt_on_segment((fx, fy), a, b, 0.6)
                   for segs in entry["lines"] for a, b in segs):
                uf.union(node, wn)

    # 汇总名称候选：标签/网络符号优先于导线自动网络名
    root_names = {}

    def add_name(node, name, priority):
        name = str(name or "").strip()
        if not name:
            return
        root_names.setdefault(uf.find(node), []).append((priority, name))

    for node, entry in wire_nodes:
        add_name(node, entry["net"], 1)
    for node, lab in label_nodes:
        add_name(node, lab.get("net"), 0)
    for node, fl in flag_nodes:
        add_name(node, fl.get("net"), 0)

    root_pins = {}
    for k, des, idx, pin in pin_refs:
        root_pins.setdefault(uf.find(k), []).append((des, idx, pin))

    artifact_roots = set()
    for node in [n for n, _ in wire_nodes] + [n for n, _ in label_nodes] + [n for n, _ in flag_nodes]:
        artifact_roots.add(uf.find(node))

    warnings = []
    agg_pins = {}
    auto_n = 0

    def pick_name(cands):
        if not cands:
            return None, False
        non_auto = sorted([c for c in cands if not c[1].startswith("$")],
                          key=lambda t: (t[0], t[1]))
        pool = non_auto or sorted(cands, key=lambda t: (t[0], t[1]))
        return pool[0][1], bool(non_auto)

    for root, pins in root_pins.items():
        cands = root_names.get(root) or []
        name, has_real = pick_name(cands)
        if name:
            distinct = sorted({n for _, n in cands if n})
            if len(distinct) > 1:
                warnings.append(f"网络名冲突：{'/'.join(distinct)}，采用 {name}")
        else:
            if root in artifact_roots or len(pins) > 1:
                auto_n += 1
                name = f"NET_{auto_n}"
            else:
                continue
        agg_pins.setdefault(name, []).extend(pins)

    pin_nets = {}
    nets = {}
    for name, pins in agg_pins.items():
        entries = []
        for des, idx, pin in pins:
            pin_nets[(str(des), int(idx))] = name
            entries.append({
                "designator": str(des), "pin_index": int(idx),
                "number": pin.get("number"), "name": pin.get("name"),
                "x": float(pin.get("x") or 0), "y": float(pin.get("y") or 0),
                "rotation": pin.get("rotation"),
            })
        entries.sort(key=lambda e: (e["designator"], e["pin_index"]))
        nets[name] = entries
    return pin_nets, nets, warnings


def _final_components(components, moves) -> list[dict]:
    move_by_des = {}
    for m in moves or []:
        move_by_des[str(m.get("designator") or "")] = m
    out = []
    for comp in components:
        des = str(comp.get("designator") or "")
        m = move_by_des.get(des)
        if m is not None:
            nx, ny = float(m["x"]), float(m["y"])
        else:
            nx, ny = float(comp["x"]), float(comp["y"])
        dx, dy = nx - float(comp["x"]), ny - float(comp["y"])
        pins = []
        for idx, pin in enumerate(comp.get("pins") or []):
            p = dict(pin)
            p["x"] = float(pin["x"]) + dx
            p["y"] = float(pin["y"]) + dy
            p["designator"] = des
            p["pin_index"] = idx
            pins.append(p)
        nc = dict(comp)
        nc["x"], nc["y"] = nx, ny
        nc["pins"] = pins
        bb = comp.get("bbox")
        if isinstance(bb, dict):
            nc["bbox_abs"] = [float(bb["minX"]) + dx, float(bb["minY"]) + dy,
                              float(bb["maxX"]) + dx, float(bb["maxY"]) + dy]
        else:
            body = comp.get("body_rect") or [-10.0, -10.0, 10.0, 10.0]
            nc["bbox_abs"] = [nx + float(body[0]), ny + float(body[1]),
                              nx + float(body[2]), ny + float(body[3])]
        out.append(nc)
    return out


def _flag_rect(flag) -> list[float]:
    """网络符号的包围盒，跟 rotation 一致（实测：Power 0 朝上、90 朝左、180 朝下、270 朝右；
    Ground 0 朝下、90 朝右、180 朝上、270 朝左）。"""
    x, y = float(flag.get("x") or 0), float(flag.get("y") or 0)
    try:
        rot = int(round(float(flag.get("rotation") or 0))) % 360
    except (TypeError, ValueError):
        rot = 0
    if flag.get("type") == "Power":
        # Power 符号本体沿 rotation 方向伸出（0=上）
        if rot == 0:
            return [x - 7.0, y + 4.0, x + 7.0, y + 14.0]
        if rot == 90:
            return [x - 14.0, y - 7.0, x - 4.0, y + 7.0]
        if rot == 180:
            return [x - 7.0, y - 14.0, x + 7.0, y - 4.0]
        return [x + 4.0, y - 7.0, x + 14.0, y + 7.0]
    # Ground / AnalogGround / ProtectGround：0 朝下
    if rot == 0:
        return [x - 12.0, y - 20.0, x + 12.0, y - 7.0]
    if rot == 90:
        return [x + 7.0, y - 12.0, x + 20.0, y + 12.0]
    if rot == 180:
        return [x - 12.0, y + 7.0, x + 12.0, y + 20.0]
    return [x - 20.0, y - 12.0, x - 7.0, y + 12.0]


def _flag_rotation_for_pin(kind: str, pin_rotation) -> int:
    """让符号本体沿引脚朝外的方向伸出。

    实测 addNetFlag 的 rotation 与本体方向：Power 0 朝上、每 +90 逆时针转；
    Ground 0 朝下、每 +90 逆时针转。引脚 rotation 约定 0 右 / 90 上 / 180 左 / 270 下。
    """
    try:
        pro = int(round(float(pin_rotation or 0))) % 360
    except (TypeError, ValueError):
        pro = 0
    if kind == "power":
        return (pro - 90) % 360
    return (pro + 90) % 360


def _build_labels(reqs):
    """reqs: [(net, designator, pin_index, pin_dict)] -> (labels, obstacles)"""
    by_side = {}
    for net, des, idx, pin in reqs:
        rot = int(round(float(pin.get("rotation") or 0))) % 360
        by_side.setdefault((des, rot), []).append((net, des, idx, pin))
    labels = []
    obs = []
    for (des, rot), items in sorted(by_side.items()):
        if rot in (90, 270):
            items.sort(key=lambda t: float(t[3].get("x") or 0))
        for i, (net, des2, idx, pin) in enumerate(items):
            stub = LABEL_STUB + (i * 12.0 if rot in (90, 270) else 0.0)
            px, py = float(pin["x"]), float(pin["y"])
            tw = text_width(net)
            if rot == 0:
                lx, ly = px + stub, py
            elif rot == 180:
                lx, ly = px - stub - tw, py
            elif rot == 90:
                lx, ly = px, py + stub
            else:
                lx, ly = px, py - stub
            labels.append({
                "net": net, "pin": [round(px, 3), round(py, 3)],
                "x": round(lx, 3), "y": round(ly, 3),
                "rotation": 0, "mirror": False,
                "designator": str(des), "pin_index": int(idx),
            })
            lr = label_local_rect(net, rot, stub)
            obs.append([px + lr[0], py + lr[1], px + lr[2], py + lr[3]])
    return labels, obs


class _ZoneRouter:
    def __init__(self, bounds, obstacles, points):
        self.bounds = [float(v) for v in bounds]
        self.obstacles = [tuple(float(v) for v in r) for r in obstacles]
        self.points = [(float(p[0]), float(p[1]), str(p[2] or "")) for p in points]
        self.wires = []

    def add_wire(self, net, line):
        pts = [(round(float(p[0]), 3), round(float(p[1]), 3)) for p in _points_from_line(line)]
        for i in range(len(pts) - 1):
            self.wires.append((str(net or ""), pts[i], pts[i + 1]))

    def _build_grid(self, extra_xs, extra_ys):
        xs = set(extra_xs)
        ys = set(extra_ys)
        b = self.bounds
        xs.update([b[0], b[2]])
        ys.update([b[1], b[3]])
        for (x0, y0, x1, y1) in self.obstacles:
            xs.update([x0, x1, x0 - ROUTE_CLEARANCE, x1 + ROUTE_CLEARANCE])
            ys.update([y0, y1, y0 - ROUTE_CLEARANCE, y1 + ROUTE_CLEARANCE])
        for (x, y, _net) in self.points:
            xs.add(x); ys.add(y)
        for (_net, a, c) in self.wires:
            xs.add(a[0]); xs.add(c[0]); ys.add(a[1]); ys.add(c[1])

        def dedupe(vals, lo, hi):
            arr = sorted(v for v in vals if lo - 0.1 <= v <= hi + 0.1)
            out = []
            for v in arr:
                if not out or abs(v - out[-1]) > 0.05:
                    out.append(v)
            return out

        return dedupe(xs, b[0], b[2]), dedupe(ys, b[1], b[3])

    def _segment_ok(self, a, b, net, start, goal):
        ax, ay = a
        bx, by = b
        if abs(ax - bx) > 1e-6 and abs(ay - by) > 1e-6:
            return False
        for (x0, y0, x1, y1) in self.obstacles:
            if _seg_intersects_rect(a, b, (x0, y0, x1, y1)):
                return False
        for (px, py, _pnet) in self.points:
            if (abs(px - start[0]) <= 0.6 and abs(py - start[1]) <= 0.6) or \
               (abs(px - goal[0]) <= 0.6 and abs(py - goal[1]) <= 0.6):
                continue
            if _dist_point_seg((px, py), a, b) <= 2.0:
                return False
        for (wnet, wa, wb) in self.wires:
            inter = _seg_intersect(a, b, wa, wb, 0.4)
            if inter is None:
                continue
            if wnet == net and inter != 'overlap':
                # 同网络仅允许在本次路由起点/终点相接（分支/续接）
                if abs(inter[0] - start[0]) <= 0.7 and abs(inter[1] - start[1]) <= 0.7:
                    continue
                if abs(inter[0] - goal[0]) <= 0.7 and abs(inter[1] - goal[1]) <= 0.7:
                    continue
            return False
        return True

    def route(self, start, goal, net):
        start = (round(float(start[0]), 3), round(float(start[1]), 3))
        goal = (round(float(goal[0]), 3), round(float(goal[1]), 3))
        if start == goal:
            return [list(start)]
        xs, ys = self._build_grid([start[0], goal[0]], [start[1], goal[1]])
        import bisect

        def idx(arr, v):
            i = bisect.bisect_left(arr, v)
            if i < len(arr) and abs(arr[i] - v) < 0.25:
                return i
            if i > 0 and abs(arr[i - 1] - v) < 0.25:
                return i - 1
            return None

        sx, sy = idx(xs, start[0]), idx(ys, start[1])
        gx, gy = idx(xs, goal[0]), idx(ys, goal[1])
        if None in (sx, sy, gx, gy):
            return None
        edge_cache = {}

        def valid_move(ix, iy, jx, jy):
            key = (ix, iy, jx, jy)
            v = edge_cache.get(key)
            if v is None:
                if ix != jx:
                    a = (xs[min(ix, jx)], ys[iy])
                    b = (xs[max(ix, jx)], ys[iy])
                else:
                    a = (xs[ix], ys[min(iy, jy)])
                    b = (xs[ix], ys[max(iy, jy)])
                v = self._segment_ok(a, b, net, start, goal)
                edge_cache[key] = v
            return v

        import heapq
        dist = {(sx, sy, 0): 0.0}
        prev = {}
        h0 = abs(xs[sx] - xs[gx]) + abs(ys[sy] - ys[gy])
        pq = [(h0, 0.0, sx, sy, 0)]
        while pq:
            f, g, ix, iy, d = heapq.heappop(pq)
            st = (ix, iy, d)
            if g > dist.get(st, 1e18) + 1e-9:
                continue
            if ix == gx and iy == gy:
                path = []
                cur = st
                while cur in prev:
                    cx, cy, _cd = cur
                    path.append((xs[cx], ys[cy]))
                    cur = prev[cur]
                path.append(start)
                path.reverse()
                return _simplify_polyline(path)
            for nix, niy, nd in ((ix + 1, iy, 1), (ix - 1, iy, 1),
                                 (ix, iy + 1, 2), (ix, iy - 1, 2)):
                if not (0 <= nix < len(xs) and 0 <= niy < len(ys)):
                    continue
                if not valid_move(ix, iy, nix, niy):
                    continue
                seg_len = abs(xs[nix] - xs[ix]) + abs(ys[niy] - ys[iy])
                if seg_len <= 0.01:
                    continue
                ng = g + seg_len + (ROUTE_BEND_COST if d != 0 and d != nd else 0.0)
                nst = (nix, niy, nd)
                if ng + 1e-9 < dist.get(nst, 1e18):
                    dist[nst] = ng
                    prev[nst] = st
                    h = abs(xs[nix] - xs[gx]) + abs(ys[niy] - ys[gy])
                    heapq.heappush(pq, (ng + h, ng, nix, niy, nd))
        return None


def _route_net(router, net, pins):
    """多引脚网络按 MST 边逐条布线；失败回滚并返回 None。"""
    n = len(pins)
    if n < 2:
        return None
    pts = [(i, float(p["x"]), float(p["y"])) for i, p in enumerate(pins)]
    tree = {0}
    edges = []
    import heapq
    pq = []
    for i in range(1, n):
        d = abs(pts[i][1] - pts[0][1]) + abs(pts[i][2] - pts[0][2])
        heapq.heappush(pq, (d, 0, i))
    while pq and len(tree) < n:
        _d, u, v = heapq.heappop(pq)
        if v in tree:
            continue
        tree.add(v)
        edges.append((u, v))
        for w in range(n):
            if w not in tree:
                d = abs(pts[v][1] - pts[w][1]) + abs(pts[v][2] - pts[w][2])
                heapq.heappush(pq, (d, v, w))
    snap = len(router.wires)
    lines = []
    for u, v in edges:
        a = (pts[u][1], pts[u][2])
        b = (pts[v][1], pts[v][2])
        path = router.route(a, b, net)
        if not path:
            del router.wires[snap:]
            return None
        router.add_wire(net, path)
        lines.append(path)
    # MST 每条边一条折线：同网络边只在引脚端点相接，不会出现中段 T 型
    return [path for path in lines]


def plan_connections(components, moves, zones, pin_nets, nets,
                     wire_first: bool = True, auto_nc: bool = True):
    """在组件最终位置上规划全部连线：导线 / 电源地符号 / 网络标签 / 非连接。"""
    comps = _final_components(components, moves)
    by_des = {str(c.get("designator") or ""): c for c in comps}
    zone_by_des = {}
    zone_frames = {}
    for z in zones or []:
        zname = z.get("name")
        for des in z.get("members") or []:
            zone_by_des[str(des)] = zname
        if z.get("frame"):
            zone_frames[zname] = [float(v) for v in z["frame"]]

    warnings = []
    wires = []
    labels = []
    flags = []
    nc_plan = []
    connected_pins = set()

    net_names = sorted((nets or {}).keys())
    flag_jobs = []
    signal_jobs = []
    for net in net_names:
        entries = nets[net]
        if not entries:
            continue
        kind = _net_kind(net)
        if kind in ("power", "gnd"):
            for e in entries:
                flag_jobs.append((net, kind, e))
        else:
            signal_jobs.append((net, entries))

    # 电源 / 地：每个引脚一段短导线 + 竖直方向的电源/地符号
    groups = {}
    for net, kind, e in flag_jobs:
        des = str(e["designator"])
        idx = int(e["pin_index"])
        comp = by_des.get(des)
        if not comp or idx >= len(comp["pins"]):
            continue
        pin = comp["pins"][idx]
        rot = int(round(float(pin.get("rotation") or 0))) % 360
        groups.setdefault((des, rot), []).append((net, kind, e, pin))
    for (des, rot), items in sorted(groups.items()):
        if rot in (0, 180):
            items.sort(key=lambda t: float(t[3].get("y") or 0))
        else:
            items.sort(key=lambda t: float(t[3].get("x") or 0))
        dx, dy = pin_dir(rot)
        for i, (net, kind, e, pin) in enumerate(items):
            px, py = float(pin["x"]), float(pin["y"])
            stub = FLAG_STUB + i * FLAG_STAGGER
            ax = round(px + dx * stub, 3)
            ay = round(py + dy * stub, 3)
            ftype = "Power" if kind == "power" else (
                "AnalogGround" if "AGND" in net.upper() else "Ground")
            flags.append({
                "type": ftype, "net": net, "x": ax, "y": ay,
                "rotation": _flag_rotation_for_pin(kind, rot), "mirror": False,
                "designator": des, "pin_index": int(e["pin_index"]),
            })
            wires.append({"net": net, "line": [[round(px, 3), round(py, 3)], [ax, ay]],
                          "kind": "flag_stub", "emit_net": False})
            connected_pins.add((des, int(e["pin_index"])))

    # 信号网络：导线优先。单脚或只有同一器件的网络用标签，其余都先尝试正交布线；
    # 跨分区/较长网络也走导线（全局路由网格），只有真的绕不开才退回命名标签。
    label_reqs = []
    wire_candidates = []
    for net, entries in signal_jobs:
        pins = []
        places = set()
        for e in entries:
            des = str(e["designator"])
            idx = int(e["pin_index"])
            comp = by_des.get(des)
            if not comp or idx >= len(comp["pins"]):
                continue
            pin = comp["pins"][idx]
            pins.append((net, des, idx, pin))
            places.add(des)
        if not pins:
            continue
        if len(pins) == 1 or len(places) < 2:
            label_reqs.extend(pins)
            continue
        xs = [float(p[3]["x"]) for p in pins]
        ys = [float(p[3]["y"]) for p in pins]
        span = (max(xs) - min(xs)) + (max(ys) - min(ys))
        # 跨分区网络一律用命名网络标签：不同分区之间不拉长导线，版面更干净，
        # 每一端就近贴标签靠网络名连通（EDA 同名标签自动同网）。
        zset = {zone_by_des.get(str(des)) for _n, des, _i, _p in pins}
        cross_zone = len(zset) > 1
        if wire_first and not cross_zone:
            wire_candidates.append((span, net, pins))
        else:
            label_reqs.extend(pins)

    init_labels, label_obs = _build_labels(label_reqs)
    for lab in init_labels:
        connected_pins.add((str(lab["designator"]), int(lab["pin_index"])))
    labels.extend(init_labels)

    # 障碍与栅格点
    all_obs = []
    for comp in comps:
        bb = comp.get("bbox_abs")
        if bb:
            all_obs.append([bb[0] - ROUTE_CLEARANCE, bb[1] - ROUTE_CLEARANCE,
                            bb[2] + ROUTE_CLEARANCE, bb[3] + ROUTE_CLEARANCE])
        # 位号/值文字占位也当障碍，导线不能压着器件名字走
        base = comp.get("base_rect")
        if base:
            band = _text_band(base, comp.get("text_side") or "right",
                              float(comp.get("text_width") or 20.0))
            cx, cy = float(comp.get("x") or 0), float(comp.get("y") or 0)
            all_obs.append([cx + band[0] - ROUTE_CLEARANCE, cy + band[1] - ROUTE_CLEARANCE,
                            cx + band[2] + ROUTE_CLEARANCE, cy + band[3] + ROUTE_CLEARANCE])
    all_obs.extend(label_obs)
    for f in flags:
        all_obs.append(_flag_rect(f))
    points = []
    for comp in comps:
        des = str(comp.get("designator") or "")
        for idx, pin in enumerate(comp.get("pins") or []):
            points.append((float(pin["x"]), float(pin["y"]), pin_nets.get((des, idx), "")))
    for f in flags:
        points.append((float(f["x"]), float(f["y"]), f["net"]))
    for lab in init_labels:
        points.append((float(lab["x"]), float(lab["y"]), lab["net"]))

    # 全局路由网格：跨分区网络也能用导线连，所有网络共享已布导线避免交叉。
    frame_boxes = [f for f in zone_frames.values() if f]
    if frame_boxes:
        bounds = [min(b[0] for b in frame_boxes) - ROUTE_BOUNDS_PAD,
                  min(b[1] for b in frame_boxes) - ROUTE_BOUNDS_PAD,
                  max(b[2] for b in frame_boxes) + ROUTE_BOUNDS_PAD,
                  max(b[3] for b in frame_boxes) + ROUTE_BOUNDS_PAD]
    else:
        x0 = min((p[0] for p in points), default=0.0)
        y0 = min((p[1] for p in points), default=0.0)
        x1 = max((p[0] for p in points), default=1000.0)
        y1 = max((p[1] for p in points), default=800.0)
        bounds = [x0 - 100.0, y0 - 100.0, x1 + 100.0, y1 + 100.0]
    router = _ZoneRouter(bounds, all_obs, points)
    for w in wires:
        if w.get("kind") == "flag_stub":
            router.add_wire(w["net"], w["line"])
    for lab in init_labels:
        router.add_wire(lab["net"], [lab["pin"], [lab["x"], lab["y"]]])

    wire_candidates.sort(key=lambda t: (t[0], t[1]))
    wired_nets = 0
    fallback_reqs = []
    for span, net, pins in wire_candidates:
        pin_dicts = [p[3] for p in pins]
        segs = _route_net(router, net, pin_dicts)
        if not segs:
            warnings.append(f"网络 {net} 无法用导线连通，改用网络标签")
            fallback_reqs.extend(pins)
            continue
        for seg in segs:
            wires.append({"net": net, "line": seg, "kind": "route"})
        wired_nets += 1
        for _n, des, idx, _pin in pins:
            connected_pins.add((str(des), int(idx)))

    if fallback_reqs:
        fb_labels, _fb_obs = _build_labels(fallback_reqs)
        labels.extend(fb_labels)
        for lab in fb_labels:
            connected_pins.add((str(lab["designator"]), int(lab["pin_index"])))

    # 非连接标记：未连任何网络的脚打叉；已连接但之前被标 NC 的清除
    for comp in comps:
        des = str(comp.get("designator") or "")
        cid = comp.get("id")
        for idx, pin in enumerate(comp.get("pins") or []):
            cur = bool(pin.get("noConnected"))
            conn = (des, idx) in connected_pins
            desired = False if conn else (True if auto_nc else cur)
            if desired != cur:
                nc_plan.append({
                    "designator": des, "pin_index": int(idx),
                    "pin": pin.get("number"), "noConnect": desired,
                    "primitiveId": cid, "pinId": pin.get("id"),
                })

    label_nets = {lab["net"] for lab in labels}
    flag_nets = {f["net"] for f in flags}
    stats = {
        "nets": len(net_names),
        "wire_nets": wired_nets,
        "label_nets": len(label_nets),
        "flag_nets": len(flag_nets),
        "wires": len(wires),
        "labels": len(labels),
        "flags": len(flags),
        "no_connects": len(nc_plan),
    }
    return {
        "wires": wires,
        "labels": labels,
        "flags": flags,
        "no_connects": nc_plan,
        "warnings": warnings,
        "stats": stats,
    }


def _reserve_flag_space(components, pin_nets) -> None:
    """给电源/地符号预留布局占位：按引脚侧扩展器件 rect。"""
    for comp in components:
        des = str(comp.get("designator") or "")
        by_side = {}
        for idx, pin in enumerate(comp.get("pins") or []):
            net = pin_nets.get((des, idx))
            if not net:
                continue
            if _net_kind(net) not in ("power", "gnd"):
                continue
            rot = int(round(float(pin.get("rotation") or 0))) % 360
            by_side[rot] = by_side.get(rot, 0) + 1
        if not by_side:
            continue
        rect = list(comp.get("rect") or comp.get("base_rect") or [-10.0, -10.0, 10.0, 10.0])
        for rot, n in by_side.items():
            extent = FLAG_STUB + max(0, n - 1) * FLAG_STAGGER + 12.0
            if rot == 0:
                rect[2] += extent
            elif rot == 180:
                rect[0] -= extent
            elif rot == 90:
                rect[3] += extent
            else:
                rect[1] -= extent
        comp["rect"] = rect


def _zones_from_groups(components, groups) -> list[dict]:
    by_des = {str(c.get("designator") or ""): c for c in components}
    zones = []
    for g in groups or []:
        members = [str(d) for d in g.get("members") or [] if str(d) in by_des]
        if not members:
            continue
        box = [1e9, 1e9, -1e9, -1e9]
        for d in members:
            c = by_des[d]
            r = c.get("rect") or c.get("base_rect") or [-10.0, -10.0, 10.0, 10.0]
            cx, cy = float(c["x"]), float(c["y"])
            box = [min(box[0], cx + r[0]), min(box[1], cy + r[1]),
                   max(box[2], cx + r[2]), max(box[3], cy + r[3])]
        pad = ZONE_PAD
        zones.append({
            "name": g["name"], "members": members,
            "frame": [box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad + TITLE_BAND],
        })
    return zones


def auto_group(components: list[dict]) -> list[dict]:
    """按网络与位号前缀把器件分到功能区。"""
    mcu_ids = {c["id"] for c in components if _is_mcu(c)}
    net_to_comps: dict[str, set[str]] = {}
    for c in components:
        for net in _component_nets(c):
            net_to_comps.setdefault(net, set()).add(c["id"])

    members: dict[str, list[str]] = {name: [] for name in ZONE_ORDER}
    for c in components:
        nets = _component_nets(c)
        kinds = [_net_kind(n) for n in nets]
        votes = {
            "电源": 2.4 * kinds.count("power") + 1.0 * kinds.count("gnd"),
            "USB接口": 3.0 * kinds.count("usb"),
            "调试接口": 3.0 * kinds.count("debug"),
            "时钟": 3.0 * kinds.count("clock"),
            "复位": 2.2 * kinds.count("reset"),
            "LED指示": 3.0 * kinds.count("led"),
            "接口": 1.5 * kinds.count("interface"),
            "主控": 0.0,
        }
        # 与 MCU 共网的器件算主控周边；电源/GND 不算强关联
        shared_with_mcu = sum(
            1 for net in nets
            if net_to_comps.get(net, set()) & mcu_ids
            and net and _net_kind(net) not in {"gnd", "power"}
        )
        small = len(c.get("pins") or []) <= 3
        votes["主控"] += (0.9 if small else 1.8) * shared_with_mcu

        prefix = _designator_prefix(c)
        name_upper = str(c.get("name") or "").upper()
        if c["id"] in mcu_ids:
            zone = "主控"
        elif prefix in {"X", "Y"} or any(k in name_upper for k in ("CRYSTAL", "XTAL", "晶振")):
            zone = "时钟"
        elif small:
            # 小件优先按功能网络归类，否则才按与 MCU 的关联度
            if kinds.count("clock"):
                zone = "时钟"
            elif kinds.count("reset"):
                zone = "复位"
            elif kinds.count("led"):
                zone = "LED指示"
            elif kinds.count("usb"):
                zone = "USB接口"
            elif kinds.count("debug"):
                zone = "调试接口"
            elif kinds.count("interface"):
                zone = "接口"
            elif votes["电源"] > 0 and votes["电源"] >= votes["主控"]:
                zone = "电源"
            elif votes["主控"] > 0:
                zone = "主控"
            else:
                zone = "其他"
        elif prefix in {"J", "P", "CN"} or "CONN" in name_upper:
            best = max(("USB接口", "调试接口", "接口"), key=lambda z: votes.get(z, 0.0))
            zone = best if votes.get(best, 0.0) > 0 else "接口"
        else:
            zone = max(votes, key=lambda z: votes.get(z, 0.0))
            if votes.get(zone, 0.0) <= 0:
                zone = "其他"
        members[zone].append(c.get("designator") or c["id"])

    return [
        {"name": name, "members": members[name]}
        for name in ZONE_ORDER if members[name]
    ]


def merge_groups(components: list[dict], groups: list[dict] | None) -> tuple[list[dict], list[str]]:
    """把调用方的分区与自动分区合并。调用方没提到的器件自动归类。"""
    warnings: list[str] = []
    by_des = {str(c.get("designator") or ""): c for c in components}
    used: set[str] = set()
    result: list[dict] = []

    if groups:
        for g in groups:
            name = str(g.get("name") or "").strip() or "其他"
            raw = g.get("members") or []
            picked: list[str] = []
            for des in raw:
                des = str(des).strip()
                if des not in by_des:
                    warnings.append(f"分区「{name}」里的位号 {des} 不存在，已忽略")
                    continue
                if des in used:
                    warnings.append(f"位号 {des} 被分到多个区，只保留第一次出现的分区")
                    continue
                used.add(des)
                picked.append(des)
            if picked:
                result.append({"name": name, "members": picked})

    leftovers = [c for c in components if str(c.get("designator") or "") not in used]
    if leftovers:
        for g in auto_group(leftovers):
            existing = next((r for r in result if r["name"] == g["name"]), None)
            if existing:
                existing["members"].extend(g["members"])
            else:
                result.append(g)

    for r in result:
        r["members"] = list(dict.fromkeys(r["members"]))
    return result, warnings


# ------------------------------------------------------------------ 排版

def _wire_is_stub(wire: dict) -> bool:
    line = wire.get("line") or []
    if len(line) != 2:
        return False
    (x1, y1), (x2, y2) = line[0], line[1]
    return abs(x1 - x2) + abs(y1 - y2) <= 400.0


def _attach_labels(components: list[dict], labels: list[dict],
                   wires: list[dict] | None = None) -> None:
    """把网络标签贴到最近的引脚端点上。

    标签由「引线 + 文字」组成；引线靠引脚的一端才是电气连接点。
    只有短引线（stub）才属于标签本身，长导线不当成标签的一部分。
    """
    for comp in components:
        comp["attached"] = []
    wire_by_id = {w.get("id"): w for w in (wires or [])}
    pins = []
    for comp in components:
        for idx, pin in enumerate(comp.get("pins") or []):
            pins.append((comp, idx, float(pin["x"]), float(pin["y"])))
    for label in labels:
        wire = wire_by_id.get(label.get("parentId"))
        points = []
        if wire and _wire_is_stub(wire):
            points = list(wire.get("line") or [])
        if points:
            candidates = points
            label["leaderId"] = wire.get("id")
        else:
            candidates = [(float(label.get("x") or 0), float(label.get("y") or 0))]
            label["leaderId"] = None
        best = None
        best_d = 1e9
        for px, py in candidates:
            for comp, idx, x, y in pins:
                d = math.hypot(x - px, y - py)
                if d < best_d:
                    best_d = d
                    best = (comp, idx, px, py)
        if best and best_d <= 16.0:
            comp, idx, px, py = best
            pin = comp["pins"][idx]
            label["pinIndex"] = idx
            label["pinRotation"] = pin.get("rotation", 0)
            label["pinPoint"] = [px, py]
            comp["attached"].append(label)


def _body_pin_local_rect(comp: dict) -> list[float]:
    """器件本体 + 引脚端点，不含标签文字。用于审计标签是否压到器件。"""
    bb = comp.get("bbox")
    cx, cy = float(comp["x"]), float(comp["y"])
    if bb:
        rect = [float(bb["minX"]) - cx, float(bb["minY"]) - cy,
                float(bb["maxX"]) - cx, float(bb["maxY"]) - cy]
    else:
        rect = [-10.0, -10.0, 10.0, 10.0]
    for pin in comp.get("pins") or []:
        px, py = float(pin["x"]) - cx, float(pin["y"]) - cy
        rect = _union(rect, [px, py, px, py])
    return rect


def _assign_label_stubs(comp: dict) -> None:
    """给每个网络标签分配引线长度。

    左右引脚固定 40；上下引脚的标签文字是水平的，按引脚顺序错开高度，
    避免相邻引脚的标签叠在一起。
    """
    sides = {0: [], 90: [], 180: [], 270: []}
    for label in comp.get("attached") or []:
        idx = label.get("pinIndex")
        rot = int(round(float(comp["pins"][idx].get("rotation") or 0))) % 360
        sides.setdefault(rot, []).append(label)
    for rot in (0, 180):
        for label in sides.get(rot, []):
            label["stub"] = LABEL_STUB
            label["mirror"] = rot == 180
    for rot in (90, 270):
        items = sorted(sides.get(rot, []),
                       key=lambda l: float(comp["pins"][l["pinIndex"]]["x"]))
        for i, label in enumerate(items):
            label["stub"] = LABEL_STUB + i * 12.0
            label["mirror"] = False


def _base_local_rect(comp: dict) -> list[float]:
    """器件本体 + 引脚 + 标签文字相对锚点的包围盒。"""
    cx, cy = float(comp["x"]), float(comp["y"])
    rect = _body_pin_local_rect(comp)
    for label in comp.get("attached") or []:
        idx = label.get("pinIndex")
        pin = comp["pins"][idx]
        stub = float(label.get("stub") or LABEL_STUB)
        lr = label_local_rect(label.get("net") or "", pin.get("rotation", 0), stub)
        px, py = float(pin["x"]) - cx, float(pin["y"]) - cy
        rect = _union(rect, [px + lr[0], py + lr[1], px + lr[2], py + lr[3]])
    return rect


def _text_side(comp: dict) -> str:
    counts = {0: 0, 90: 0, 180: 0, 270: 0}
    for pin in comp.get("pins") or []:
        rot = int(round(float(pin.get("rotation") or 0))) % 360
        counts[rot] = counts.get(rot, 0) + 1
    candidates = [("right", counts.get(0, 0)), ("top", counts.get(90, 0)),
                  ("bottom", counts.get(270, 0)), ("left", counts.get(180, 0))]
    candidates.sort(key=lambda item: (item[1], {"right": 0, "top": 1, "bottom": 2, "left": 3}[item[0]]))
    return candidates[0][0]


def _text_band(base: list[float], side: str, width: float) -> list[float]:
    cy = (base[1] + base[3]) / 2.0
    if side == "left":
        x1 = base[0] - TEXT_GAP
        return [x1 - width, cy - 16.0, x1, cy + 16.0]
    if side == "top":
        cx = (base[0] + base[2]) / 2.0
        y0 = base[3] + TEXT_GAP
        return [cx - width / 2.0, y0, cx + width / 2.0, y0 + 30.0]
    if side == "bottom":
        cx = (base[0] + base[2]) / 2.0
        y1 = base[1] - TEXT_GAP
        return [cx - width / 2.0, y1 - 30.0, cx + width / 2.0, y1]
    x0 = base[2] + TEXT_GAP
    return [x0, cy - 16.0, x0 + width, cy + 16.0]


def prepare_components(data: dict) -> tuple[list[dict], list[dict]]:
    """整理阅读结果：贴标签、算占位、选文字方向。"""
    comps = data.get("components") or []
    labels = data.get("labels") or []
    _attach_labels(comps, labels, data.get("wires") or [])
    # 同一引脚挂多个标签时只保留一个；其余当悬空重复标签清理
    for comp in comps:
        seen = set()
        kept = []
        for label in comp.get("attached") or []:
            idx = label.get("pinIndex")
            if idx in seen:
                continue
            seen.add(idx)
            kept.append(label)
        comp["attached"] = kept

    out = []
    for comp in comps:
        _assign_label_stubs(comp)
        body = _body_pin_local_rect(comp)
        base = _base_local_rect(comp)
        des = str(comp.get("designator") or "")
        value = ""
        if comp.get("valueAttr"):
            value = str(comp["valueAttr"].get("value") or "")
        if value.startswith("={"):
            value = "M" * 10  # 动态值按最长 10 个字符估
        tw = min(90.0, max(text_width(des), text_width(value)))
        side = _text_side(comp)
        band = _text_band(base, side, tw)
        rect = _union(base, band)
        out.append({
            **comp,
            "body_rect": body,
            "base_rect": base,
            "rect": rect,
            "text_side": side,
            "text_width": tw,
        })
    return out, labels


def _order_members(items: list[dict]) -> list[dict]:
    if not items:
        return []
    nets = {it["designator"]: set(l.get("net") or "" for l in it.get("attached") or [])
            for it in items}
    remaining = list(items)
    anchor = max(remaining, key=lambda it: (len(it.get("pins") or []), _area(it["rect"])))
    remaining.remove(anchor)
    ordered = [anchor]
    placed_nets = set(nets[anchor["designator"]])
    while remaining:
        def score(it):
            return (len(nets[it["designator"]] & placed_nets),
                    _area(it["rect"]))
        nxt = max(remaining, key=score)
        remaining.remove(nxt)
        ordered.append(nxt)
        placed_nets |= nets[nxt["designator"]]
    return ordered


def layout_items(items: list[dict], max_width: float, gap: float = ITEM_GAP) -> tuple[dict, list[dict]]:
    """货架式排版，返回每个器件的锚点位置和分区内容包围盒。"""
    ordered = _order_members(items)
    if not ordered:
        return {"minX": 0.0, "minY": 0.0, "maxX": 0.0, "maxY": 0.0}, []
    total_area = sum(_area(it["rect"]) for it in ordered)
    if not max_width:
        max_width = max(600.0, min(2400.0, math.sqrt(max(total_area, 1.0) * 1.6)))

    rows: list[list[dict]] = []
    row_widths: list[float] = []
    row_heights: list[float] = []
    current: list[dict] = []
    current_w = 0.0
    current_h = 0.0
    for it in ordered:
        w = it["rect"][2] - it["rect"][0]
        h = it["rect"][3] - it["rect"][1]
        if current and current_w + w > max_width:
            rows.append(current)
            row_widths.append(current_w)
            row_heights.append(current_h)
            current, current_w, current_h = [], 0.0, 0.0
        if current:
            current_w += gap
        current.append(it)
        current_w += w
        current_h = max(current_h, h)
    if current:
        rows.append(current)
        row_widths.append(current_w)
        row_heights.append(current_h)

    placements = {}
    box = [1e9, 1e9, -1e9, -1e9]
    y_top = 0.0
    for row, row_w, row_h in zip(rows, row_widths, row_heights):
        x_left = 0.0
        row_center = y_top - row_h / 2.0
        for it in row:
            rx0, ry0, rx1, ry1 = it["rect"]
            w = rx1 - rx0
            h = ry1 - ry0
            anchor_x = x_left - rx0
            anchor_y = row_center - (ry0 + ry1) / 2.0
            placements[it["designator"]] = (anchor_x, anchor_y)
            box = _union(box, [x_left, row_center - h / 2.0,
                               x_left + w, row_center + h / 2.0])
            x_left += w + gap
        y_top -= row_h + gap
    return {"minX": box[0], "minY": box[1], "maxX": box[2], "maxY": box[3]}, [
        {"designator": it["designator"], "x": placements[it["designator"]][0],
         "y": placements[it["designator"]][1]} for it in ordered
    ]


def pack_zones(zones: list[dict], max_width: float) -> None:
    """把分区框按货架排开，保证互不重叠。就地写入 rect。

    max_width 是整张图允许的总宽度，放不下就换行（不能把所有分区横排成一行）。
    未显式给上限时按 A4 可用宽度兜底，避免默认生成几千单位宽的假单行。
    """
    if not max_width:
        max_width = SHEET_SIZES["A4"][0] - 2 * SHEET_MARGIN
    x_cursor = 0.0
    y_top = 0.0
    row_h = 0.0
    for zone in zones:
        rect = zone["frame_local"]
        w, h = rect[2] - rect[0], rect[3] - rect[1]
        if x_cursor > 0 and x_cursor + w > max_width:
            y_top -= row_h + ZONE_GAP
            x_cursor = 0.0
            row_h = 0.0
        zone["offset"] = (x_cursor - rect[0], y_top - rect[3])
        x_cursor += w + ZONE_GAP
        row_h = max(row_h, h)
    # 整体包围盒用于原点对齐
    box = [1e9, 1e9, -1e9, -1e9]
    for zone in zones:
        ox, oy = zone["offset"]
        rect = zone["frame_local"]
        box = _union(box, [rect[0] + ox, rect[1] + oy, rect[2] + ox, rect[3] + oy])
    for zone in zones:
        ox, oy = zone["offset"]
        zone["frame"] = [zone["frame_local"][0] + ox, zone["frame_local"][1] + oy,
                         zone["frame_local"][2] + ox, zone["frame_local"][3] + oy]
    return box


def plan_layout(components: list[dict], groups: list[dict], data: dict,
                sheet_width: float | None = None, zone_width: float | None = None,
                origin: tuple[float, float] | None = None) -> dict:
    by_des = {comp["designator"]: comp for comp in components}
    zones = []
    for group in groups:
        items = [by_des[des] for des in group["members"] if des in by_des]
        if not items:
            continue
        content, placements = layout_items(items, zone_width or 0.0)
        frame_local = [
            content["minX"] - ZONE_PAD,
            content["minY"] - ZONE_PAD,
            content["maxX"] + ZONE_PAD,
            content["maxY"] + ZONE_PAD + TITLE_BAND,
        ]
        zones.append({
            "name": group["name"],
            "members": [it["designator"] for it in items],
            "items": items,
            "placements": placements,
            "content": content,
            "frame_local": frame_local,
            "color": ZONE_COLORS.get(group["name"], "#6B7280"),
        })

    order = {name: i for i, name in enumerate(ZONE_ORDER)}
    zones.sort(key=lambda z: (order.get(z["name"], len(ZONE_ORDER)), z["name"]))
    box = pack_zones(zones, sheet_width or 0.0)

    if origin is None:
        origin = (float(box[0]), float(box[3]))
    ox, oy = float(origin[0]) - box[0], float(origin[1]) - box[3]
    for zone in zones:
        zone["frame"] = [zone["frame"][0] + ox, zone["frame"][1] + oy,
                         zone["frame"][2] + ox, zone["frame"][3] + oy]

    moves = []
    labels = []
    attrs = []
    for zone in zones:
        zone_members = set(zone["members"])
        for placement in zone["placements"]:
            comp = by_des[placement["designator"]]
            new_x = placement["x"] + zone["offset"][0] + ox
            new_y = placement["y"] + zone["offset"][1] + oy
            dx, dy = new_x - float(comp["x"]), new_y - float(comp["y"])
            moves.append({"id": comp["id"], "designator": comp["designator"],
                          "x": round(new_x, 3), "y": round(new_y, 3)})
            for label in comp.get("attached") or []:
                idx = label.get("pinIndex")
                pin = comp["pins"][idx]
                px, py = float(pin["x"]) + dx, float(pin["y"]) + dy
                rot = int(round(float(pin.get("rotation") or 0))) % 360
                stub = float(label.get("stub") or LABEL_STUB)
                tw = text_width(label.get("net") or "")
                lx, ly = px, py
                if rot == 0:
                    lx += stub
                elif rot == 180:
                    lx -= stub + tw
                elif rot == 90:
                    ly += stub
                else:
                    ly -= stub
                labels.append({
                    "id": label.get("id"), "net": label.get("net"),
                    "leaderId": label.get("leaderId"),
                    "pin": [round(px, 3), round(py, 3)],
                    "x": round(lx, 3), "y": round(ly, 3),
                    "rotation": 0, "mirror": False,
                })
            attrs.extend(_attribute_moves(comp, new_x, new_y))
        content = zone["content"]
        zone["item_bbox"] = [
            content["minX"] + zone["offset"][0] + ox,
            content["minY"] + zone["offset"][1] + oy,
            content["maxX"] + zone["offset"][0] + ox,
            content["maxY"] + zone["offset"][1] + oy,
        ]

    # 分区框互不重叠自检
    warnings = []
    for i in range(len(zones)):
        for j in range(i + 1, len(zones)):
            if _overlap(zones[i]["frame"], zones[j]["frame"]):
                warnings.append(f"分区框重叠：{zones[i]['name']} / {zones[j]['name']}")

    return {"zones": zones, "moves": moves, "labels": labels, "attrs": attrs,
            "warnings": warnings}


def _attribute_moves(comp: dict, new_x: float, new_y: float) -> list[dict]:
    base = comp["base_rect"]
    side = comp["text_side"]
    out = []
    des = comp.get("designatorAttr")
    val = comp.get("valueAttr")
    if side == "left":
        x = new_x + base[0] - TEXT_GAP
        cand = [(des, 9, new_y + 6.0), (val, 7, new_y - 6.0)]
        for attr, align, y in cand:
            if attr:
                out.append({"id": attr["id"], "x": round(x, 3), "y": round(y, 3), "align": align})
    elif side == "top":
        top = new_y + base[3] + TEXT_GAP
        cand = [(des, 6, top + 2.0), (val, 6, top + 14.0)]
        for attr, align, y in cand:
            if attr:
                out.append({"id": attr["id"], "x": round(new_x, 3), "y": round(y, 3), "align": align})
    elif side == "bottom":
        bottom = new_y + base[1] - TEXT_GAP
        cand = [(des, 4, bottom - 14.0), (val, 4, bottom - 2.0)]
        for attr, align, y in cand:
            if attr:
                out.append({"id": attr["id"], "x": round(new_x, 3), "y": round(y, 3), "align": align})
    else:
        x = new_x + base[2] + TEXT_GAP
        cand = [(des, 3, new_y + 6.0), (val, 1, new_y - 6.0)]
        for attr, align, y in cand:
            if attr:
                out.append({"id": attr["id"], "x": round(x, 3), "y": round(y, 3), "align": align})
    return out


def build_frames(plan: dict) -> tuple[list[dict], list[dict]]:
    frames = []
    titles = []
    for zone in plan["zones"]:
        x0, y0, x1, y1 = zone["frame"]
        frames.append({
            "x": round(x0, 3), "y": round(y1, 3),
            "w": round(x1 - x0, 3), "h": round(y1 - y0, 3),
            "color": zone["color"], "title": zone["name"],
            "members": zone["members"],
        })
        titles.append({
            "x": round(x0 + 12.0, 3), "y": round(y1 - 8.0, 3),
            "text": zone["name"], "color": zone["color"], "size": TITLE_SIZE,
        })
    return frames, titles


# ------------------------------------------------------------------ 分区框清理

def _rect_bbox(item: dict) -> list[float] | None:
    """原理图矩形/文字的包围盒（优先用 EDA 返回的 bbox）。"""
    bb = item.get("bbox")
    if isinstance(bb, dict):
        try:
            return [float(bb["minX"]), float(bb["minY"]),
                    float(bb["maxX"]), float(bb["maxY"])]
        except (KeyError, TypeError, ValueError):
            pass
    try:
        x, y = float(item.get("x") or 0), float(item.get("y") or 0)
        w, h = float(item.get("w") or 0), float(item.get("h") or 0)
    except (TypeError, ValueError):
        return None
    return [min(x, x + w), min(y, y + h), max(x, x + w), max(y, y + h)]


def rectangle_is_layout_frame(rect: dict) -> bool:
    """判断矩形是不是 sch_layout 画的功能分区框。

    自己画的框用固定分区色、线宽 6；用户手画的其他矩形不动。
    """
    color = str(rect.get("color") or "").strip().upper()
    colors = {str(c).upper() for c in ZONE_COLORS.values()}
    if color and color in colors:
        return True
    sw = rect.get("stroke_width", rect.get("line_width"))
    try:
        if sw is not None and abs(float(sw) - 6.0) <= 0.6:
            return True
    except (TypeError, ValueError):
        pass
    return False


def _layout_frame_ids(data: dict, state: dict, plan: dict | None = None) -> list[str]:
    """收集需要清掉的分区框：state 记录的 + 页面上所有旧功能分区框。"""
    ids: list[str] = []
    seen: set[str] = set()
    for f in state.get("frames") or []:
        fid = f.get("id")
        if fid and fid not in seen:
            seen.add(fid)
            ids.append(fid)
    for rect in data.get("rectangles") or []:
        rid = rect.get("id")
        if rid and rid not in seen and rectangle_is_layout_frame(rect):
            seen.add(rid)
            ids.append(rid)
    return ids


def _layout_title_ids(data: dict, state: dict, rect_ids: list[str],
                      plan: dict | None = None) -> list[str]:
    """收集跟着旧分区框一起清掉的标题文字：state 记录的 + 落在旧框里的分区名。"""
    ids: list[str] = []
    seen: set[str] = set()
    for t in state.get("titles") or []:
        tid = t.get("id")
        if tid and tid not in seen:
            seen.add(tid)
            ids.append(tid)
    zones = {z.get("name") for z in (plan or {}).get("zones") or [] if z.get("name")}
    names = set(ZONE_ORDER) | zones
    for t in state.get("titles") or []:
        if t.get("text"):
            names.add(str(t["text"]))
    if not rect_ids:
        return ids
    boxes = []
    rects_by_id = {r.get("id"): r for r in (data.get("rectangles") or [])}
    for rid in rect_ids:
        r = rects_by_id.get(rid)
        bb = _rect_bbox(r) if r else None
        if bb:
            boxes.append(bb)
    for t in data.get("texts") or []:
        tid = t.get("id")
        if not tid or tid in seen:
            continue
        txt = str(t.get("text") or "").strip()
        if txt not in names:
            continue
        tb = _rect_bbox({"x": t.get("x"), "y": t.get("y"), "w": 0, "h": 0})
        if not tb:
            continue
        px, py = tb[0], tb[1]
        inside = any(b[0] - 2 <= px <= b[2] + 2 and b[1] - 2 <= py <= b[3] + 2
                     for b in boxes)
        if inside:
            seen.add(tid)
            ids.append(tid)
    return ids


# ------------------------------------------------------------------ 状态文件

def _state_path() -> Path:
    return _root() / ".cortexia" / "sch_layout" / "state.json"


def _state_key(target: dict) -> str:
    raw = "|".join([str(target.get("projectId") or ""),
                    str(target.get("schematicName") or ""),
                    str(target.get("pageName") or "")])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _load_state(key: str) -> dict:
    path = _state_path()
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data.get(key) or {}
    except (OSError, ValueError):
        pass
    return {}


def _save_state(key: str, value: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        data = {}
    data[key] = value
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ 应用

_APPLY_JS = r"""
const plan = __PLAN__;
if (!plan) throw new Error('缺少 plan');
const t = plan.target;
const tabId = await eda.dmt_EditorControl.openDocument(plan.pageUuid);
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
await eda.sch_Document.waitForAllDocsConsistent();
const errors = [];
if (plan.pageSize) {
  try {
    await eda.dmt_Schematic.modifySchematicPageTitleBlock(undefined, {
      Size: { showTitle: false, showValue: false, value: plan.pageSize } });
    await eda.sch_Document.waitForAllDocsConsistent();
  } catch (e) { errors.push(['page_size', plan.pageSize, String(e)]); }
}

if ((plan.delete_rectangles || []).length) {
  try { await eda.sch_PrimitiveRectangle.delete(plan.delete_rectangles); }
  catch (e) { errors.push(['delete_rectangles', String(e)]); }
}
if ((plan.delete_texts || []).length) {
  try { await eda.sch_PrimitiveText.delete(plan.delete_texts); }
  catch (e) { errors.push(['delete_texts', String(e)]); }
}
for (const m of plan.moves || []) {
  try { await eda.sch_PrimitiveComponent.modify(m.id, { x: m.x, y: m.y }); }
  catch (e) { errors.push(['move', m.designator, String(e)]); }
}
for (const a of plan.attrs || []) {
  try { await eda.sch_PrimitiveAttribute.modify(a.id, { x: a.x, y: a.y, alignMode: a.align }); }
  catch (e) { errors.push(['attr', a.id, String(e)]); }
}

for (const l of plan.delete_labels || []) {
  if (!l.id) continue;
  try {
    const r = await eda.sch_SourcePrimitiveAttribute.removeNetLabel({ ...t, primitiveId: l.id });
    if (r && r.ok === false) errors.push(['remove_label', l.net, r.error]);
  } catch (e) { errors.push(['remove_label', l.net, String(e)]); }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
await eda.sch_Document.waitForAllDocsConsistent();
for (const id of plan.delete_wires || []) {
  try { await eda.sch_SourcePrimitiveWire.remove({ ...t, primitiveId: id }); }
  catch (e) { /* 导线组可能已随标签引线删除 */ }
}
for (const id of plan.delete_flags || []) {
  try { await eda.sch_SourcePrimitiveComponent.removeNetFlag({ ...t, primitiveId: id }); }
  catch (e) { /* 网络符号可能已不存在 */ }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
await eda.sch_Document.waitForAllDocsConsistent();

for (const w of plan.wires || []) {
  try {
    const payload = { ...t, line: w.line };
    if (w.emit_net !== false) payload.net = w.net;
    const r = await eda.sch_SourcePrimitiveWire.add(payload);
    if (r && r.ok === false) errors.push(['wire', w.net, r.error]);
  } catch (e) { errors.push(['wire', w.net, String(e)]); }
}
for (const f of plan.flags || []) {
  try {
    const r = await eda.sch_SourcePrimitiveComponent.addNetFlag({
      ...t, type: f.type, net: f.net, x: f.x, y: f.y,
      rotation: f.rotation || 0, mirror: !!f.mirror });
    if (r && r.ok === false) errors.push(['net_flag', f.net, r.error]);
  } catch (e) { errors.push(['net_flag', f.net, String(e)]); }
}
for (const l of plan.labels || []) {
  try {
    const w = await eda.sch_SourcePrimitiveWire.add({
      ...t, net: l.net, line: [l.pin, [l.x, l.y]] });
    if (w && w.ok === false) errors.push(['wire', l.net, w.error]);
    const r = await eda.sch_SourcePrimitiveAttribute.addNetLabel({
      ...t, net: l.net, x: l.x, y: l.y, rotation: l.rotation, mirror: !!l.mirror });
    if (r && r.ok === false) errors.push(['label', l.net, r.error]);
  } catch (e) { errors.push(['label', l.net, String(e)]); }
}
for (const nc of plan.no_connects || []) {
  if (!nc.primitiveId || !nc.pinId) continue;
  try {
    const r = await eda.sch_SourcePin.setNoConnect({
      ...t, primitiveId: nc.primitiveId, pinId: nc.pinId,
      noConnect: nc.noConnect !== false });
    if (r && r.ok === false) {
      errors.push(['no_connect', (nc.designator || '') + '.' + (nc.pin || ''), r.error]);
    }
  } catch (e) {
    errors.push(['no_connect', (nc.designator || '') + '.' + (nc.pin || ''), String(e)]);
  }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
await eda.sch_Document.waitForAllDocsConsistent();

const created = { frames: [], titles: [] };
for (const f of plan.frames || []) {
  try {
    const r = await eda.sch_PrimitiveRectangle.create(
      f.x, f.y, f.w, f.h, 6, 0, f.color, 'none', 2, null, null);
    created.frames.push({ id: r.getState_PrimitiveId(),
                          rect: [f.x, f.y, f.w, f.h], name: f.title, members: f.members });
  } catch (e) { errors.push(['frame', f.title, String(e)]); }
}
for (const tt of plan.titles || []) {
  try {
    const r = await eda.sch_PrimitiveText.create(
      tt.x, tt.y, tt.text, 0, tt.color, null, tt.size, true, false, false, 1);
    created.titles.push({ id: r.getState_PrimitiveId(), x: tt.x, y: tt.y, text: tt.text });
  } catch (e) { errors.push(['title', tt.text, String(e)]); }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
await eda.sch_Document.save();
await eda.sch_Document.waitForAllDocsConsistent();
return { created, errors, ready };
"""


def _plan_frame_bbox(plan: dict) -> list[float]:
    boxes = [z["frame"] for z in plan.get("zones") or []]
    if not boxes:
        return [0.0, 0.0, 0.0, 0.0]
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _fits_sheet(plan: dict, size: str) -> bool:
    w, h = SHEET_SIZES[size]
    box = _plan_frame_bbox(plan)
    return (box[0] >= SHEET_MARGIN - 1 and box[2] <= w - SHEET_MARGIN + 1
            and box[1] >= SHEET_BOTTOM_RESERVE and box[3] <= h - SHEET_MARGIN + 1)


def _old_artifact_ids(data: dict) -> tuple[list[dict], list[str], list[str]]:
    delete_labels = [{"id": l.get("id"), "net": l.get("net")}
                     for l in data.get("labels") or [] if l.get("id")]
    seen_w = set()
    delete_wires = []
    for w in data.get("wires") or []:
        wid = w.get("id")
        if wid and wid not in seen_w:
            seen_w.add(wid)
            delete_wires.append(wid)
    delete_flags = [f.get("id") for f in data.get("flags") or [] if f.get("id")]
    return delete_labels, delete_wires, delete_flags


def _apply_plan(session_id: str, payload: dict, state_key: str | None,
                timeout_ms: int = 300000) -> tuple[dict, list]:
    code = _APPLY_JS.replace("__PLAN__", json.dumps(payload, ensure_ascii=False))
    result = _invoke(session_id, code, timeout_ms=timeout_ms)
    errors = result.get("errors") or []
    if result.get("created") and state_key is not None:
        _save_state(state_key, result["created"])
    return result, errors


def _verify_summary(session_id: str, schematic: str | None, page: str | None,
                    summary: dict) -> None:
    if "warnings" not in summary:
        summary["warnings"] = []
    try:
        check = audit_schematic(session_id, schematic, page)
        summary["check"] = {
            "ok": check.get("ok"), "counts": check.get("counts"),
            "problems": check.get("problems", [])[:20],
            "stats": check.get("stats"),
        }
    except Exception as exc:  # noqa: BLE001
        summary["warnings"].append(f"验收审计失败：{exc}")


def layout_schematic(session_id: str, groups: list[dict] | None = None,
                     schematic: str | None = None, page: str | None = None,
                     apply: bool = True, sheet_width: float | None = None,
                     zone_width: float | None = None,
                     origin: tuple[float, float] | None = None,
                     page_size: str | None = None,
                     clean_orphans: bool = True,
                     draw_frames: bool = True, verify: bool = True,
                     wire_first: bool = True, auto_nc: bool = True,
                     timeout_ms: int = 300000) -> dict:
    _hook_check()
    _hook_progress("layout", "读取原理图并规划布局")
    data = read_schematic(session_id, schematic, page)
    components, labels = prepare_components(data)
    if not components:
        return {"ok": False, "error": "原理图中没有器件，先放置器件和网络标签"}

    pin_nets, nets, net_warnings = resolve_pin_nets(
        components, labels, data.get("wires") or [], data.get("flags") or [])
    for comp in components:
        des = str(comp.get("designator") or "")
        comp["nets"] = {pin_nets[(des, i)] for i in range(len(comp.get("pins") or []))
                        if (des, i) in pin_nets}
    _reserve_flag_space(components, pin_nets)
    groups, warnings = merge_groups(components, groups)
    warnings.extend(net_warnings)

    page_info = data.get("pageInfo") or {}
    current_size = str(((page_info.get("titleBlockData") or {}).get("Page Size") or {}).get("value") or "A4")
    if current_size not in SHEET_SIZES:
        current_size = "A4"

    chosen_size = current_size
    plan = None
    candidates = ([page_size] if page_size in SHEET_SIZES
                  else SHEET_ORDER[SHEET_ORDER.index(current_size):])
    for size in candidates:
        _hook_check()
        sw, sh = SHEET_SIZES[size]
        cap = max(400.0, sw - 2 * SHEET_MARGIN)
        usable_w = min(float(sheet_width), cap) if sheet_width else cap
        org = origin if origin is not None else (SHEET_MARGIN, sh - SHEET_MARGIN)
        candidate = plan_layout(components, groups, data, sheet_width=usable_w,
                                zone_width=zone_width, origin=org)
        plan = candidate
        chosen_size = size
        if _fits_sheet(candidate, size):
            break
    else:
        warnings.append(f"内容超出 {chosen_size} 图幅，可能需要拆页或继续缩小器件间距")

    if _fits_sheet(plan, chosen_size):
        warning_box = None
    else:
        warning_box = _plan_frame_bbox(plan)
        warnings.append(f"布局范围 {[round(v) for v in warning_box]} 超出 {chosen_size} 可用区域")
    warnings.extend(plan["warnings"])

    conn = plan_connections(components, plan["moves"], plan["zones"], pin_nets, nets,
                            wire_first=wire_first, auto_nc=auto_nc)
    warnings.extend(conn["warnings"])

    summary = {
        "target": data.get("target"),
        "page_size": chosen_size,
        "page_size_before": current_size,
        "frame_bbox": [round(v, 1) for v in _plan_frame_bbox(plan)],
        "zones": [{"name": z["name"], "members": z["members"],
                   "frame": z["frame"]} for z in plan["zones"]],
        "moves": len(plan["moves"]),
        "wires": len(conn["wires"]),
        "labels": len(conn["labels"]),
        "flags": len(conn["flags"]),
        "no_connects": len(conn["no_connects"]),
        "connection_stats": conn["stats"],
        "warnings": warnings,
    }

    if not apply:
        summary["ok"] = True
        summary["plan"] = plan
        summary["connections"] = conn
        return summary

    delete_labels, delete_wires, delete_flags = _old_artifact_ids(data)
    key = _state_key(data.get("target") or {})
    state = _load_state(key)
    frames, titles = build_frames(plan) if draw_frames else ([], [])
    # clean_orphans：不再只依赖 state 里记的 id，直接扫页面上所有功能分区框，
    # 这样 state 丢失/多图页状态错位时也不会留下第二套叠框。
    if clean_orphans:
        delete_rectangles = _layout_frame_ids(data, state, plan)
        delete_texts = _layout_title_ids(data, state, delete_rectangles, plan)
    else:
        delete_rectangles = [f["id"] for f in state.get("frames") or []]
        delete_texts = [t["id"] for t in state.get("titles") or []]
    payload = {
        "target": data.get("target"),
        "pageUuid": data.get("pageUuid"),
        "pageSize": chosen_size if chosen_size != current_size else None,
        "moves": plan["moves"],
        "labels": conn["labels"],
        "wires": conn["wires"],
        "flags": conn["flags"],
        "no_connects": conn["no_connects"],
        "delete_labels": delete_labels,
        "delete_wires": delete_wires,
        "delete_flags": delete_flags,
        "attrs": plan["attrs"],
        "frames": frames,
        "titles": titles,
        "delete_rectangles": delete_rectangles,
        "delete_texts": delete_texts,
    }
    _hook_progress("apply", "写入重布线结果")
    result, errors = _apply_plan(session_id, payload, key, timeout_ms)
    summary["ok"] = not errors
    summary["errors"] = errors
    summary["created"] = result.get("created")
    if errors:
        summary["warnings"].append(f"有 {len(errors)} 步执行失败，请看 errors")
    if verify and not errors:
        _hook_progress("verify", "验收审计原理图")
        _verify_summary(session_id, schematic, page, summary)
    return summary


def route_nets(session_id: str, schematic: str | None = None, page: str | None = None,
               apply: bool = True, wire_first: bool = True, auto_nc: bool = True,
               verify: bool = True, timeout_ms: int = 300000) -> dict:
    """不移动器件，只按现有网络重新生成导线 / 电源地符号 / 标签 / 非连接。"""
    _hook_check()
    _hook_progress("route", "读取原理图并规划网络连线")
    data = read_schematic(session_id, schematic, page)
    components, labels = prepare_components(data)
    if not components:
        return {"ok": False, "error": "原理图中没有器件"}
    pin_nets, nets, net_warnings = resolve_pin_nets(
        components, labels, data.get("wires") or [], data.get("flags") or [])
    for comp in components:
        des = str(comp.get("designator") or "")
        comp["nets"] = {pin_nets[(des, i)] for i in range(len(comp.get("pins") or []))
                        if (des, i) in pin_nets}
    _reserve_flag_space(components, pin_nets)
    groups, warnings = merge_groups(components, None)
    warnings.extend(net_warnings)
    zones = _zones_from_groups(components, groups)
    conn = plan_connections(components, [], zones, pin_nets, nets,
                            wire_first=wire_first, auto_nc=auto_nc)
    warnings.extend(conn["warnings"])
    summary = {
        "target": data.get("target"),
        "zones": [{"name": z["name"], "members": z["members"], "frame": z["frame"]}
                  for z in zones],
        "wires": len(conn["wires"]),
        "labels": len(conn["labels"]),
        "flags": len(conn["flags"]),
        "no_connects": len(conn["no_connects"]),
        "connection_stats": conn["stats"],
        "warnings": warnings,
    }
    if not apply:
        summary["ok"] = True
        summary["connections"] = conn
        return summary
    delete_labels, delete_wires, delete_flags = _old_artifact_ids(data)
    payload = {
        "target": data.get("target"),
        "pageUuid": data.get("pageUuid"),
        "pageSize": None,
        "moves": [],
        "labels": conn["labels"],
        "wires": conn["wires"],
        "flags": conn["flags"],
        "no_connects": conn["no_connects"],
        "delete_labels": delete_labels,
        "delete_wires": delete_wires,
        "delete_flags": delete_flags,
        "attrs": [],
        "frames": [],
        "titles": [],
        "delete_rectangles": [],
        "delete_texts": [],
    }
    _hook_progress("apply", "写入原理图布局与连线")
    result, errors = _apply_plan(session_id, payload, None, timeout_ms)
    summary["ok"] = not errors
    summary["errors"] = errors
    if errors:
        summary["warnings"].append(f"有 {len(errors)} 步执行失败，请看 errors")
    if verify and not errors:
        _hook_progress("verify", "验收审计原理图")
        _verify_summary(session_id, schematic, page, summary)
    return summary


# ------------------------------------------------------------------ 审计

def _audit_prepared(components: list[dict], labels: list[dict], data: dict) -> dict:
    problems = []
    warnings = []

    for comp in components:
        cx, cy = float(comp["x"]), float(comp["y"])
        rect = comp["rect"]
        body = comp["body_rect"]
        comp["rect_abs"] = [cx + rect[0], cy + rect[1], cx + rect[2], cy + rect[3]]
        comp["body_rect_abs"] = [cx + body[0], cy + body[1], cx + body[2], cy + body[3]]

    # 器件之间
    for i in range(len(components)):
        for j in range(i + 1, len(components)):
            a, b = components[i], components[j]
            if _overlap(a["rect_abs"], b["rect_abs"], margin=1.0):
                problems.append({"kind": "component_overlap",
                                 "a": a["designator"], "b": b["designator"]})

    # 标签之间、标签与器件图形
    for i in range(len(labels)):
        a = labels[i]
        abb = _label_bbox(a)
        if not abb:
            continue
        for j in range(i + 1, len(labels)):
            b = labels[j]
            bbb = _label_bbox(b)
            if bbb and _overlap(abb, bbb, margin=0.5):
                problems.append({"kind": "label_overlap", "a": a.get("net"),
                                 "b": b.get("net")})
        for comp in components:
            if _overlap(abb, comp["body_rect_abs"], margin=0.5):
                problems.append({"kind": "label_on_component",
                                 "a": a.get("net"), "b": comp["designator"]})

    # 位号 / 值文字
    texts = []
    for comp in components:
        for attr in (comp.get("designatorAttr"), comp.get("valueAttr")):
            if attr and attr.get("bbox"):
                bb = attr["bbox"]
                texts.append({"name": attr.get("value") or attr.get("id"),
                              "rect": [bb["minX"], bb["minY"], bb["maxX"], bb["maxY"]],
                              "owner": comp["designator"]})
    for i in range(len(texts)):
        for j in range(i + 1, len(texts)):
            if _overlap(texts[i]["rect"], texts[j]["rect"], margin=0.5):
                problems.append({"kind": "text_overlap", "a": texts[i]["name"],
                                 "b": texts[j]["name"]})
        for comp in components:
            if _overlap(texts[i]["rect"], comp["body_rect_abs"], margin=0.5):
                problems.append({"kind": "text_on_component", "a": texts[i]["name"],
                                 "b": comp["designator"]})

    # 未连接引脚（既没有网络也没有打 NC）
    wires = data.get("wires") or []
    flags = data.get("flags") or []
    pin_nets, _nets_info, _nw = resolve_pin_nets(components, labels, wires, flags)
    nc_pin_count = 0
    for comp in components:
        des = str(comp.get("designator") or "")
        for idx, pin in enumerate(comp.get("pins") or []):
            no_conn = bool(pin.get("noConnected"))
            if no_conn:
                nc_pin_count += 1
            if (des, idx) in pin_nets:
                continue
            if no_conn:
                continue
            problems.append({"kind": "unconnected_pin", "a": des,
                             "b": pin.get("number") or pin.get("name") or idx})

    # 导线：压器件 / 压网络标签 / 重复叠线
    leader_ids = {l.get("parentId") for l in labels if l.get("parentId")}
    wire_segs = []
    for w in wires:
        net = str(w.get("net") or "")
        wid = w.get("id")
        for seg in _wire_segments(w.get("line")):
            wire_segs.append((net, seg, wid))
            a, b = seg
            for comp in components:
                br = comp["body_rect_abs"]
                inner = [br[0] + 0.5, br[1] + 0.5, br[2] - 0.5, br[3] - 0.5]
                if inner[0] < inner[2] and inner[1] < inner[3] and \
                        _seg_intersects_rect(a, b, inner):
                    problems.append({"kind": "wire_overlap", "a": net,
                                     "b": comp["designator"]})
                    break
            if wid in leader_ids:
                continue
            for lab in labels:
                lbb = _label_bbox(lab)
                if not lbb:
                    continue
                inner = [lbb[0] + 0.5, lbb[1] + 0.5, lbb[2] - 0.5, lbb[3] - 0.5]
                if inner[0] < inner[2] and inner[1] < inner[3] and \
                        _seg_intersects_rect(a, b, inner):
                    problems.append({"kind": "wire_overlap", "a": net,
                                     "b": lab.get("net")})
    for i in range(len(wire_segs)):
        net_a, seg_a, _id_a = wire_segs[i]
        for j in range(i + 1, len(wire_segs)):
            net_b, seg_b, _id_b = wire_segs[j]
            inter = _seg_intersect(seg_a[0], seg_a[1], seg_b[0], seg_b[1], tol=0.4)
            if inter == "overlap":
                problems.append({"kind": "wire_overlap", "a": net_a, "b": net_b})

    # 位号/值文字不要碰导线或电源地符号
    flag_rects = []
    for fl in flags:
        bb = fl.get("bbox")
        if isinstance(bb, dict):
            try:
                flag_rects.append((str(fl.get("net") or fl.get("id") or ""),
                                   [float(bb["minX"]), float(bb["minY"]),
                                    float(bb["maxX"]), float(bb["maxY"])]))
            except (KeyError, TypeError, ValueError):
                pass
        else:
            flag_rects.append((str(fl.get("net") or fl.get("id") or ""), _flag_rect(fl)))
    for t in texts:
        trect = t["rect"]
        for net, seg, _wid in wire_segs:
            if _seg_intersects_rect(seg[0], seg[1], trect):
                problems.append({"kind": "text_on_wire", "a": t["name"], "b": net})
        for fnet, frect in flag_rects:
            if _overlap(trect, frect, margin=0.5):
                problems.append({"kind": "text_on_symbol", "a": t["name"], "b": fnet})

    # 导线优先原则：同分区多脚信号网用导线；跨分区网络用同名网络标签连接，
    # 不再拉跨区导线，所以跨分区网只贴标签不算问题。
    net_places = {}
    for (des, idx), net in pin_nets.items():
        if net:
            net_places.setdefault(str(net), set()).add(str(des))
    routed_wire_nets = {str(w.get("net") or "") for w in wires
                        if w.get("id") not in leader_ids and w.get("net")}
    comp_by_des = {str(c.get("designator") or ""): c for c in components}
    zone_frames = []
    for rect in data.get("rectangles") or []:
        if not rectangle_is_layout_frame(rect):
            continue
        bb = _rect_bbox(rect)
        if bb:
            zone_frames.append(bb)

    def _comp_zone(comp):
        if not zone_frames:
            return None
        x, y = float(comp.get("x") or 0), float(comp.get("y") or 0)
        for zi, bb in enumerate(zone_frames):
            if bb[0] - 2 <= x <= bb[2] + 2 and bb[1] - 2 <= y <= bb[3] + 2:
                return zi
        return None

    for net, places in sorted(net_places.items()):
        if len(places) < 2 or _net_kind(net) in ("power", "gnd"):
            continue
        if zone_frames:
            zs = {_comp_zone(comp_by_des[d]) for d in places if d in comp_by_des}
            known = {z for z in zs if z is not None}
            if len(known) > 1 or (known and None in zs):
                continue
        if net not in routed_wire_nets:
            problems.append({"kind": "label_only_signal", "a": net, "b": len(places)})
    power_nets = sorted({str(n) for n in pin_nets.values()
                         if n and _net_kind(str(n)) in ("power", "gnd")})
    flag_nets = {str(fl.get("net") or "") for fl in flags}
    for net in power_nets:
        if net not in flag_nets:
            problems.append({"kind": "power_ground_flags_missing", "a": net, "b": "flag"})

    # 电源/地符号方向：允许按所在引脚侧旋转（上/下/左/右都行），
    # 只要符号本体朝 rotation 指定的方向伸出、不反向压在引脚/导线上即可。
    _dir_table = {0: (0.0, 1.0), 90: (-1.0, 0.0), 180: (0.0, -1.0), 270: (1.0, 0.0)}
    for fl in flags:
        net = str(fl.get("net") or "")
        kind = _net_kind(net)
        if kind not in ("power", "gnd"):
            continue
        bad = False
        try:
            rot = int(round(float(fl.get("rotation") or 0))) % 360
        except (TypeError, ValueError):
            rot = 0
        if rot not in _dir_table:
            bad = True
        bb = fl.get("bbox")
        if not bad and bb:
            try:
                cx = (float(bb["minX"]) + float(bb["maxX"])) / 2.0
                cy = (float(bb["minY"]) + float(bb["maxY"])) / 2.0
                ax, ay = float(fl.get("x") or 0), float(fl.get("y") or 0)
                ex, ey = _dir_table[rot]
                if kind == "gnd":
                    ex, ey = -ex, -ey
                if (cx - ax) * ex + (cy - ay) * ey <= 0.0:
                    bad = True
            except (KeyError, TypeError, ValueError):
                pass
        if bad:
            problems.append({"kind": "power_ground_direction", "a": net,
                             "b": fl.get("id")})

    stats = {
        "components": len(components),
        "pins": sum(len(c.get("pins") or []) for c in components),
        "wires": len(wires),
        "labels": len(labels),
        "net_flags": len(flags),
        "no_connect_pins": nc_pin_count,
    }
    if len(labels) > len(wires) and len(labels) > 0:
        warnings.append(
            f"网络标签 {len(labels)} 个、导线 {len(wires)} 根，标签偏多；"
            "可用 sch_layout / sch_route_nets 改为导线优先")

    # 编辑器自带的重叠检测
    editor = data.get("overlaps") or {}
    if editor.get("uncheckedComponents"):
        warnings.append(f"编辑器未能检查 {len(editor['uncheckedComponents'])} 个器件")

    return {
        "components": len(components),
        "labels": len(labels),
        "problems": problems,
        "counts": {
            "component_overlap": sum(1 for p in problems if p["kind"] == "component_overlap"),
            "label_overlap": sum(1 for p in problems if p["kind"] == "label_overlap"),
            "label_on_component": sum(1 for p in problems if p["kind"] == "label_on_component"),
            "text_overlap": sum(1 for p in problems if p["kind"] == "text_overlap"),
            "text_on_component": sum(1 for p in problems if p["kind"] == "text_on_component"),
            "text_on_wire": sum(1 for p in problems if p["kind"] == "text_on_wire"),
            "text_on_symbol": sum(1 for p in problems if p["kind"] == "text_on_symbol"),
            "unconnected_pins": sum(1 for p in problems if p["kind"] == "unconnected_pin"),
            "wire_overlap": sum(1 for p in problems if p["kind"] == "wire_overlap"),
            "power_ground_direction": sum(1 for p in problems if p["kind"] == "power_ground_direction"),
            "label_only_signal": sum(1 for p in problems if p["kind"] == "label_only_signal"),
            "power_ground_flags_missing": sum(1 for p in problems if p["kind"] == "power_ground_flags_missing"),
        },
        "stats": stats,
        "editor_overlaps": editor,
        "warnings": warnings,
    }


def _wire_segments(line) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    return _line_segments(line)


def _label_bbox(label: dict) -> list[float] | None:
    bb = label.get("bbox")
    if bb:
        return [float(bb["minX"]), float(bb["minY"]), float(bb["maxX"]), float(bb["maxY"])]
    if label.get("x") is not None and label.get("y") is not None:
        lr = label_local_rect(label.get("net") or "", label.get("rotation") or 0)
        x, y = float(label["x"]), float(label["y"])
        return [x + lr[0], y + lr[1], x + lr[2], y + lr[3]]
    return None


def audit_schematic(session_id: str, schematic: str | None = None,
                    page: str | None = None) -> dict:
    data = read_schematic(session_id, schematic, page)
    comps, labels = prepare_components(data)
    out = _audit_prepared(comps, labels, data)
    out["target"] = data.get("target")
    editor_overlaps = (out.get("editor_overlaps") or {}).get("overlaps") or []
    out["ok"] = not out["problems"] and not editor_overlaps
    return out


_TARGET_JS_HEAD = r"""
const info = await eda.dmt_Project.getCurrentProjectInfo();
if (!info) throw new Error('当前没有打开的工程');
const all = await eda.dmt_Schematic.getAllSchematicsInfo();
let target = null;
if (args.schematic) target = all.find(s => s.name === args.schematic) || null;
if (!target) {
  const board = (info.data || []).find(b => b.schematic && b.schematic.page && b.schematic.page.length);
  if (board) target = all.find(s => s.name === board.schematic.name) || board.schematic;
}
if (!target) target = all[0];
if (!target) throw new Error('工程里没有原理图');
let page = args.page ? (target.page || []).find(p => p.name === args.page) : (target.page || [])[0];
if (!page) throw new Error('原理图里没有图页');
const t = { projectId: info.uuid, schematicName: target.name, pageName: page.name };
const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
await eda.sch_Document.waitForAllDocsConsistent();
"""

_SET_NC_JS = r"""
const args = __ARGS__;
""" + _TARGET_JS_HEAD + r"""
const out = { applied: [], failed: [], target: t };
for (const item of args.items || []) {
  try {
    let pid = item.primitiveId || null;
    if (!pid) {
      const des = String(item.designator || '');
      if (!des) throw new Error('缺少 designator');
      try {
        const g = await eda.sch_SourcePrimitiveComponent.get({ ...t, designator: des });
        if (g && g.ok !== false && g.value) {
          const v = g.value;
          pid = v.primitiveId || (Array.isArray(v) && v[0] ? v[0].primitiveId : null) || null;
        }
      } catch (e) { pid = null; }
      if (!pid) {
        const comps = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
        const c = comps.find(x => x.getState_Designator() === des);
        if (c) pid = c.getState_PrimitiveId();
      }
      if (!pid) throw new Error('找不到器件 ' + des);
    }
    const geo = await eda.sch_SourcePin.getGeometry({ ...t, primitiveId: pid });
    const list = (geo && geo.value) ? geo.value : [];
    const want = String(item.pin);
    const pin = list.find(p => String(p.pinNumber) === want) ||
                list.find(p => String(p.pinName) === want);
    if (!pin) throw new Error('找不到引脚 ' + (item.designator || pid) + '.' + want);
    const r = await eda.sch_SourcePin.setNoConnect({
      ...t, primitiveId: pid, pinId: pin.pinId, noConnect: item.noConnect !== false });
    if (r && r.ok === false) {
      throw new Error((r.error && r.error.message) || JSON.stringify(r.error || r));
    }
    out.applied.push({ designator: item.designator || null, pin: want,
                       pinId: pin.pinId, noConnect: item.noConnect !== false });
  } catch (e) {
    out.failed.push({ designator: item.designator || null, pin: item.pin || null,
                      error: String((e && e.message) || e) });
  }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
await eda.sch_Document.waitForAllDocsConsistent();
return out;
"""

_ADD_FLAG_JS = r"""
const args = __ARGS__;
""" + _TARGET_JS_HEAD + r"""
const out = { applied: [], failed: [], target: t };
for (const f of args.flags || []) {
  try {
    const r = await eda.sch_SourcePrimitiveComponent.addNetFlag({
      ...t, type: f.type, net: f.net, x: f.x, y: f.y,
      rotation: f.rotation || 0, mirror: !!f.mirror });
    if (r && r.ok === false) {
      throw new Error((r.error && r.error.message) || JSON.stringify(r.error || r));
    }
    const v = r && r.value;
    const pid = v && (v.primitiveId || (typeof v === 'string' ? v : null));
    out.applied.push({ type: f.type, net: f.net, x: f.x, y: f.y,
                       rotation: f.rotation || 0, primitiveId: pid || null });
  } catch (e) {
    out.failed.push({ net: f.net, x: f.x, y: f.y,
                      error: String((e && e.message) || e) });
  }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
await eda.sch_Document.waitForAllDocsConsistent();
return out;
"""


def _normalize_flag_type(flag: dict) -> str:
    raw = str(flag.get("type") or "").strip()
    low = raw.lower()
    if low in ("power", "vcc", "vdd", "v+"):
        return "Power"
    if low in ("analoggnd", "analog_ground", "agnd"):
        return "AnalogGround"
    if low in ("protectground", "protect_ground", "pgnd", "earth", "chassis"):
        return "ProtectGround"
    if low in ("ground", "gnd", "vss"):
        return "Ground"
    kind = _net_kind(str(flag.get("net") or ""))
    return "Power" if kind == "power" else "Ground"


def set_no_connect(session_id: str, items: list[dict],
                   schematic: str | None = None, page: str | None = None,
                   timeout_ms: int = 120000) -> dict:
    """批量设置引脚非连接（noConnect=True 打叉；False 取消打叉）。"""
    clean = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        pin = item.get("pin", item.get("number", item.get("pinNumber")))
        if pin is None:
            continue
        clean.append({
            "designator": item.get("designator"),
            "primitiveId": item.get("primitiveId"),
            "pin": str(pin),
            "noConnect": item.get("noConnect", True) is not False,
        })
    if not clean:
        return {"ok": False, "error": "缺少非空的 items（每项至少包含 designator + pin）"}
    args = {"schematic": schematic, "page": page, "items": clean}
    code = _SET_NC_JS.replace("__ARGS__", json.dumps(args, ensure_ascii=False))
    res = _invoke(session_id, code, timeout_ms=timeout_ms)
    if not isinstance(res, dict):
        return {"ok": False, "error": "设置非连接返回格式异常"}
    res["ok"] = not (res.get("failed") or [])
    return res


def add_net_flags(session_id: str, flags: list[dict],
                  schematic: str | None = None, page: str | None = None,
                  timeout_ms: int = 120000) -> dict:
    """批量放置电源/地网络符号（type: Power / Ground / AnalogGround / ProtectGround）。"""
    clean = []
    for f in flags or []:
        if not isinstance(f, dict):
            continue
        net = str(f.get("net") or "").strip()
        if not net or f.get("x") is None or f.get("y") is None:
            continue
        try:
            x, y = float(f["x"]), float(f["y"])
        except (TypeError, ValueError):
            continue
        clean.append({
            "type": _normalize_flag_type(f),
            "net": net, "x": x, "y": y,
            "rotation": float(f.get("rotation") or 0),
            "mirror": bool(f.get("mirror")),
        })
    if not clean:
        return {"ok": False, "error": "缺少非空的 flags（每项需要 net + x + y）"}
    args = {"schematic": schematic, "page": page, "flags": clean}
    code = _ADD_FLAG_JS.replace("__ARGS__", json.dumps(args, ensure_ascii=False))
    res = _invoke(session_id, code, timeout_ms=timeout_ms)
    if not isinstance(res, dict):
        return {"ok": False, "error": "放置网络符号返回格式异常"}
    res["ok"] = not (res.get("failed") or [])
    return res

_DELETE_RECTS_JS = r"""
const args = __ARGS__;
""" + _TARGET_JS_HEAD + r"""
const out = { removed_rectangles: [], removed_texts: [], failed: [], target: t };
if ((args.ids || []).length) {
  try {
    const ok = await eda.sch_PrimitiveRectangle.delete(args.ids);
    if (ok === false) out.failed.push({ kind: 'rectangle', ids: args.ids, error: 'delete 返回 false' });
    else out.removed_rectangles = args.ids;
  } catch (e) {
    out.failed.push({ kind: 'rectangle', ids: args.ids, error: String((e && e.message) || e) });
  }
}
if ((args.text_ids || []).length) {
  try {
    const ok = await eda.sch_PrimitiveText.delete(args.text_ids);
    if (ok === false) out.failed.push({ kind: 'text', ids: args.text_ids, error: 'delete 返回 false' });
    else out.removed_texts = args.text_ids;
  } catch (e) {
    out.failed.push({ kind: 'text', ids: args.text_ids, error: String((e && e.message) || e) });
  }
}
if (out.removed_rectangles.length || out.removed_texts.length) {
  try {
    await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
    await eda.sch_Document.waitForAllDocsConsistent();
    await eda.sch_Document.save();
  } catch (e) { out.failed.push({ kind: 'save', error: String((e && e.message) || e) }); }
}
return out;
"""


def list_rectangles(session_id: str, schematic: str | None = None,
                    page: str | None = None, layout_frames_only: bool = False) -> dict:
    """列出原理图上的矩形图元（id、坐标、尺寸、颜色、线宽、bbox）。"""
    data = read_schematic(session_id, schematic, page)
    rects = []
    for r in data.get("rectangles") or []:
        if layout_frames_only and not rectangle_is_layout_frame(r):
            continue
        rects.append({
            "id": r.get("id"), "x": r.get("x"), "y": r.get("y"),
            "w": r.get("w"), "h": r.get("h"),
            "color": r.get("color"), "stroke_width": r.get("stroke_width"),
            "bbox": r.get("bbox"),
            "is_layout_frame": rectangle_is_layout_frame(r),
        })
    return {"ok": True, "target": data.get("target"), "count": len(rects),
            "rectangles": rects}


def remove_rectangles(session_id: str, ids: list[str] | None = None,
                      layout_frames_only: bool = False,
                      remove_titles: bool = True,
                      schematic: str | None = None, page: str | None = None,
                      timeout_ms: int = 120000) -> dict:
    """删除原理图矩形（按 id，或 layout_frames_only 自动找全部分区框）。

    layout_frames_only=true 时会按固定分区色/线宽识别 sch_layout 画的功能分区框，
    不受 sch_layout state 记录影响，能清掉历史遗留的叠框。
    """
    data = read_schematic(session_id, schematic, page)
    clean_ids = [str(x).strip() for x in (ids or []) if str(x).strip()]
    if not clean_ids and layout_frames_only:
        clean_ids = _layout_frame_ids(data, {}, None)
    if not clean_ids:
        return {"ok": False, "error": "没有可删除的矩形：传 ids，或 layout_frames_only=true 自动识别分区框"}
    # 只把本次确实存在的 id 交给 EDA，避免一个失效 id 让整批 delete 返回 false
    existing = {r.get("id") for r in data.get("rectangles") or []}
    missing = [x for x in clean_ids if x not in existing]
    target_ids = [x for x in clean_ids if x in existing]
    if not target_ids:
        return {"ok": False, "error": "ids 在页面上都不存在", "missing": missing}
    text_ids = _layout_title_ids(data, {}, target_ids, None) if remove_titles else []
    args = {"schematic": schematic, "page": page,
            "ids": target_ids, "text_ids": text_ids}
    code = _DELETE_RECTS_JS.replace("__ARGS__", json.dumps(args, ensure_ascii=False))
    res = _invoke(session_id, code, timeout_ms=timeout_ms)
    if not isinstance(res, dict):
        return {"ok": False, "error": "删除矩形返回格式异常"}
    res["missing"] = missing
    res["ok"] = not (res.get("failed") or [])
    return res
