"""原理图功能分区布局引擎。

给 eda 插件和 chat 工具循环共用，解决「原理图器件乱摆、标签互相压住」的问题：

- 按功能给器件分区（电源 / 主控 / 时钟 / 复位 / 调试 / USB / LED / 接口）
- 每个分区单独排版，器件不重叠，标签文字朝外、互不重叠
- 分区用矩形框起并写功能名，框与框之间留间距
- 标签跟着器件走，并重新贴回引脚端点，保证网络不断

坐标单位是原理图单位（0.01 inch = 10 mil）。EDA 侧只通过 lceda-pro CLI 调用。
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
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


def _invoke(session_id: str, code: str, args: dict | None = None,
            timeout_ms: int = 120000) -> dict:
    exe = _exe()
    if not Path(exe).is_file():
        raise RuntimeError(f"找不到 lceda-pro: {exe}")
    cmd = [exe, "invoke", "--session", session_id, "--code-file", "-",
           "--timeout", str(timeout_ms)]
    if args is not None:
        cmd += ["--args", json.dumps(args, ensure_ascii=False)]
    proc = subprocess.run(
        cmd, input=code.encode("utf-8"), capture_output=True,
        timeout=timeout_ms / 1000.0 + 60,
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

const result = { target: ctx, pageUuid: page.uuid, ready, components: [], labels: [], flags: [], texts: [], wires: [] };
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
                           rotation: p.rotation, length: p.pinLength })),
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

try { result.overlaps = await eda.sch_Document.checkComponentOverlaps(); } catch (e) { result.overlaps = null; }
try {
  const flags = await eda.sch_PrimitiveComponent.getAll('netflag');
  for (const f of flags) {
    const id = f.getState_PrimitiveId();
    let bb = null;
    try { bb = await eda.sch_Primitive.getPrimitivesBBox([id]); } catch (e) { bb = null; }
    result.flags.push({ id, net: f.getState_Net(), x: f.getState_X(), y: f.getState_Y(), bbox: bb });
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
    return {str(l.get("net") or "") for l in comp.get("attached", []) if l.get("net")}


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
    """把分区框按货架排开，保证互不重叠。就地写入 rect。"""
    total = sum(_area(z["frame_local"]) for z in zones) or 1.0
    if not max_width:
        max_width = max(1200.0, min(4200.0, math.sqrt(total * 1.3)))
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
for (const l of [...(plan.labels || []), ...(plan.delete_labels || [])]) {
  try {
    const r = await eda.sch_SourcePrimitiveAttribute.removeNetLabel({ ...t, primitiveId: l.id });
    if (r && r.ok === false) errors.push(['remove_label', l.net, r.error]);
    if (l.leaderId) {
      try { await eda.sch_SourcePrimitiveWire.remove({ ...t, primitiveId: l.leaderId }); }
      catch (e) { /* 引线可能已经被别的操作删掉 */ }
    }
  } catch (e) { errors.push(['remove_label', l.net, String(e)]); }
}
await eda.sch_SourceDocument.waitForPersistReady({ projectId: t.projectId, timeoutMs: 60000 });
await eda.sch_Document.waitForAllDocsConsistent();
for (const id of plan.delete_wires || []) {
  try { await eda.sch_SourcePrimitiveWire.remove({ ...t, primitiveId: id }); }
  catch (e) { errors.push(['wire_cleanup', id, String(e)]); }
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


def layout_schematic(session_id: str, groups: list[dict] | None = None,
                     schematic: str | None = None, page: str | None = None,
                     apply: bool = True, sheet_width: float | None = None,
                     zone_width: float | None = None,
                     origin: tuple[float, float] | None = None,
                     page_size: str | None = None,
                     clean_orphans: bool = True,
                     draw_frames: bool = True, verify: bool = True,
                     timeout_ms: int = 300000) -> dict:
    data = read_schematic(session_id, schematic, page)
    components, labels = prepare_components(data)
    if not components:
        return {"ok": False, "error": "原理图中没有器件，先放置器件和网络标签"}
    groups, warnings = merge_groups(components, groups)

    page_info = data.get("pageInfo") or {}
    current_size = str(((page_info.get("titleBlockData") or {}).get("Page Size") or {}).get("value") or "A4")
    if current_size not in SHEET_SIZES:
        current_size = "A4"

    chosen_size = current_size
    plan = None
    if origin is not None:
        if page_size in SHEET_SIZES:
            chosen_size = page_size
        plan = plan_layout(components, groups, data, sheet_width=sheet_width,
                           zone_width=zone_width, origin=origin)
    else:
        candidates = ([page_size] if page_size in SHEET_SIZES
                      else SHEET_ORDER[SHEET_ORDER.index(current_size):])
        for size in candidates:
            sw, sh = SHEET_SIZES[size]
            usable_w = sheet_width or max(400.0, sw - 2 * SHEET_MARGIN)
            candidate = plan_layout(components, groups, data, sheet_width=usable_w,
                                    zone_width=zone_width,
                                    origin=(SHEET_MARGIN, sh - SHEET_MARGIN))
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

    pin_points = {(round(float(p["x"])), round(float(p["y"])))
                  for c in components for p in c.get("pins") or []}
    leader_ids = {l.get("parentId") for l in labels if l.get("parentId")}
    dangling_wires = []
    if clean_orphans:
        for w in data.get("wires") or []:
            if w.get("id") in leader_ids:
                continue
            net = str(w.get("net") or "")
            if net and not net.startswith("$1N"):
                continue
            line = w.get("line") or []
            if len(line) != 2:
                continue
            (x1, y1), (x2, y2) = line[0], line[1]
            if abs(x1 - x2) + abs(y1 - y2) > 400:
                continue
            ends = [(round(float(x1)), round(float(y1))),
                    (round(float(x2)), round(float(y2)))]
            if sum(1 for e in ends if e in pin_points) <= 1:
                dangling_wires.append(w.get("id"))
    if dangling_wires:
        warnings.append(f"清理了 {len(dangling_wires)} 根悬空/未命名短线")
    gone = set(dangling_wires)
    remaining_wires = [w for w in data.get("wires") or []
                       if w.get("id") not in leader_ids and w.get("id") not in gone]
    if remaining_wires:
        warnings.append(
            f"图页里还有 {len(remaining_wires)} 根独立导线；重排只处理网络标签，导线不会跟着器件走")

    attached_ids = {l.get("id") for c in components for l in c.get("attached") or []}
    attached_nets = {l.get("net") for c in components for l in c.get("attached") or []}
    wire_by_id = {w.get("id"): w for w in data.get("wires") or []}
    orphan_labels = [l for l in labels if l.get("id") not in attached_ids]
    delete_labels = []
    for l in orphan_labels:
        parent = wire_by_id.get(l.get("parentId"))
        if not (clean_orphans and l.get("net") in attached_nets):
            continue
        if l.get("parentId"):
            if not (parent and _wire_is_stub(parent)):
                continue
            leader = l.get("parentId")
        else:
            leader = None
        delete_labels.append({"id": l.get("id"), "net": l.get("net"),
                              "leaderId": leader})
    if delete_labels:
        nets = "、".join(sorted({d["net"] for d in delete_labels}))
        warnings.append(
            f"清理了 {len(delete_labels)} 个悬空重复网络标签（{nets}）；对应网络在其他引脚上仍有标签")
    delete_ids = {d["id"] for d in delete_labels}
    rest = [l for l in orphan_labels if l.get("id") not in delete_ids]
    if rest:
        names = "、".join(sorted({(l.get("net") or "?") + f"@{int(l.get('x') or 0)},{int(l.get('y') or 0)}"
                                 for l in rest})[:8])
        warnings.append(f"有 {len(rest)} 个网络标签没连到引脚，不会被重排：{names}")

    summary = {
        "target": data.get("target"),
        "page_size": chosen_size,
        "page_size_before": current_size,
        "frame_bbox": [round(v, 1) for v in _plan_frame_bbox(plan)],
        "zones": [{"name": z["name"], "members": z["members"],
                   "frame": z["frame"]} for z in plan["zones"]],
        "moves": len(plan["moves"]),
        "labels": len(plan["labels"]),
        "cleaned_orphans": len(delete_labels),
        "cleaned_wires": len(dangling_wires),
        "warnings": warnings,
    }

    if not apply:
        summary["ok"] = True
        summary["plan"] = plan
        return summary

    key = _state_key(data.get("target") or {})
    state = _load_state(key)
    frames, titles = build_frames(plan) if draw_frames else ([], [])
    payload = {
        "target": data.get("target"),
        "pageUuid": data.get("pageUuid"),
        "pageSize": chosen_size if chosen_size != current_size else None,
        "moves": plan["moves"],
        "labels": plan["labels"],
        "delete_labels": delete_labels,
        "delete_wires": dangling_wires,
        "attrs": plan["attrs"],
        "frames": frames,
        "titles": titles,
        "delete_rectangles": [f["id"] for f in state.get("frames") or []],
        "delete_texts": [t["id"] for t in state.get("titles") or []],
    }
    code = _APPLY_JS.replace("__PLAN__", json.dumps(payload, ensure_ascii=False))
    result = _invoke(session_id, code, timeout_ms=timeout_ms)
    errors = result.get("errors") or []
    if result.get("created"):
        _save_state(key, result["created"])
    summary["ok"] = not errors
    summary["errors"] = errors
    summary["created"] = result.get("created")
    if errors:
        summary["warnings"].append(f"有 {len(errors)} 步执行失败，请看 errors")
    if verify and not errors:
        try:
            check = audit_schematic(session_id, schematic, page)
            summary["check"] = {
                "ok": check.get("ok"), "counts": check.get("counts"),
                "problems": check.get("problems", [])[:20],
            }
        except Exception as exc:  # noqa: BLE001
            summary["warnings"].append(f"验收审计失败：{exc}")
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
        },
        "editor_overlaps": editor,
        "warnings": warnings,
    }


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