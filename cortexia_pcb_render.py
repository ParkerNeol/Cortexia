"""PCB 板图渲染：把 snapshot + 审计失败项 + DRC 条目画成带标注的 PNG。

给多模态工具循环做视觉反馈用：模型不用猜坐标，直接看图就能知道
问题出在板上哪个位置。数据全部来自 cortexia_pcb_router 的只读调用，
本模块不碰编辑器、不改板子。

用法：
    import cortexia_pcb_render as pcb_render
    res = pcb_render.render_board(session_id)          # -> {"image", "size", "problems", ...}
    res = pcb_render.render_board(session_id, out_path=".../board_check.png", scale=0.8)
"""
from __future__ import annotations

import time
from pathlib import Path

import cortexia_pcb_router as pcb

try:
    _LOADED_MTIME = Path(__file__).stat().st_mtime
except OSError:
    _LOADED_MTIME = None

# ---- 颜色 ----
BG = (255, 255, 255)
BOARD_FILL = (246, 248, 240)
BOARD_LINE = (30, 30, 30)
COMP_LINE = (90, 90, 90)
COMP_FILL = (225, 232, 240)
PAD_FILL = (230, 160, 60)
PAD_EDGE = (160, 100, 20)
TRACK_TOP = (220, 60, 60)
TRACK_BOT = (60, 90, 220)
VIA = (40, 140, 90)
SILK = (60, 60, 60)
ERR = (230, 30, 30)
ERR_FILL = (255, 210, 210)
DRC_COLOR = (200, 0, 160)
LAYER_COLORS = {1: (220, 70, 70), 2: (70, 100, 220), 15: (120, 170, 120), 16: (170, 140, 90)}

MAX_TOTAL_W = 1600  # 视觉编码长边上限
PANEL_MIN = 360
PANEL_MAX = 560
MARGIN = 40

_FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/arial.ttf",
]


def _font(size: int, bold: bool = False):
    from PIL import ImageFont

    for path in _FONT_CANDIDATES:
        if bold and "msyh.ttc" in path:
            path = "C:/Windows/Fonts/msyhbd.ttc"
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _default_out_path(session_id: str) -> Path:
    root = Path(__file__).resolve().parent
    sid = "".join(ch for ch in str(session_id or "default") if ch.isalnum() or ch in "-_")[:48] or "default"
    return root / "workspace" / ".spill" / sid / "board_check.png"


def _wrap(draw, text: str, font, max_px: float) -> list[str]:
    lines, cur = [], ""
    for ch in text:
        if draw.textlength(cur + ch, font=font) > max_px and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines or [""]


def render_board(session_id: str, out_path: str | None = None, scale: float | None = None) -> dict:
    """渲染当前 PCB 板图并标注失败位置。返回 dict（含 image 绝对路径）。"""
    from PIL import Image, ImageDraw

    t0 = time.time()
    data = pcb.snapshot(session_id)
    box = pcb.board_box(session_id) or {"minX": 0, "minY": 0, "maxX": 1000, "maxY": 700}
    audit = pcb.audit_board(session_id)
    drc = pcb._drc_summary(session_id)

    bw = max(box["maxX"] - box["minX"], 1)
    bh = max(box["maxY"] - box["minY"], 1)
    if scale is None:
        scale = min(1.0, (MAX_TOTAL_W - PANEL_MAX - MARGIN * 3) / bw)
        scale = max(scale, 0.35)
    board_px_w = int(bw * scale)
    board_px_h = int(bh * scale)
    panel_w = max(PANEL_MIN, min(PANEL_MAX, MAX_TOTAL_W - MARGIN * 3 - board_px_w))
    W = MARGIN + board_px_w + MARGIN + panel_w + MARGIN
    H = max(board_px_h + MARGIN * 2, 300)

    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    F_SMALL, F_NORM, F_BOLD = _font(11), _font(13), _font(15, bold=True)
    F_TITLE = _font(18, bold=True)

    def px(x, y):
        # 板坐标 y 向上 → 图片 y 向下
        return (MARGIN + (x - box["minX"]) * scale, MARGIN + (box["maxY"] - y) * scale)

    def rect(r):
        x0, y0 = px(r["minX"], r["maxY"])
        x1, y1 = px(r["maxX"], r["minY"])
        return [x0, y0, x1, y1]

    # 板框
    d.rectangle(rect(box), fill=BOARD_FILL, outline=BOARD_LINE, width=2)

    # 铺铜（只画顶层/底层外框，内层平面只做图例说明）
    for p in data.get("pours") or []:
        if p.get("layer") in (1, 2) and p.get("bbox"):
            d.rectangle(rect(p["bbox"]), outline=(150, 190, 150), width=1)

    # 器件外框（先画，走线叠在上面才看得见）
    for c in data.get("components") or []:
        d.rectangle(rect(c["bbox"]), fill=COMP_FILL, outline=COMP_LINE, width=1)

    # 走线
    for l in data.get("lines") or []:
        col = LAYER_COLORS.get(l.get("layer"), (120, 120, 120))
        w = max(1, int(round((l.get("w") or 8) * scale)))
        d.line([px(*l["a"]), px(*l["b"])], fill=col, width=w)

    # 焊盘
    for c in data.get("components") or []:
        for p in c.get("pads") or []:
            if p.get("bb"):
                d.rectangle(rect(p["bb"]), fill=PAD_FILL, outline=PAD_EDGE, width=1)
            else:
                x, y = px(p["x"], p["y"])
                d.ellipse([x - 3, y - 3, x + 3, y + 3], fill=PAD_FILL, outline=PAD_EDGE)

    # 过孔
    for v in data.get("vias") or []:
        x, y = px(v["x"], v["y"])
        rr = max(2.0, 12 * scale)
        d.ellipse([x - rr, y - rr, x + rr, y + rr], fill=VIA, outline=(20, 80, 50))

    # 丝印（文字/位号画框 + 文本；轮廓线画浅灰框）
    for s in data.get("silk") or []:
        if s.get("kind") in ("text", "attr"):
            r = rect(s["bbox"])
            d.rectangle(r, outline=SILK, width=1)
            if s.get("text"):
                d.text((r[0] + 1, r[1]), str(s["text"])[:6], font=F_SMALL, fill=SILK)
        elif s.get("kind") == "line":
            d.rectangle(rect(s["bbox"]), outline=(170, 170, 170), width=1)

    # ---- 失败标注 ----
    problems: list[dict] = []  # {"n", "kind", "text"}

    def add_problem(kind: str, text: str) -> int:
        n = len(problems) + 1
        problems.append({"n": n, "kind": kind, "text": text})
        return n

    placed_labels: list[list[float]] = []

    def _overlaps(a, b):
        return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])

    def label_box(x: float, y: float, text: str, color) -> list[float]:
        tw = d.textlength(text, font=F_BOLD)
        bx = max(2.0, min(x, W - tw - 14))
        by = max(2.0, y)
        b = [bx, by, bx + tw + 10, by + 18]
        for _ in range(16):
            if not any(_overlaps(b, o) for o in placed_labels):
                break
            b = [b[0], b[1] + 19, b[2], b[3] + 19]
        placed_labels.append(b)
        d.rectangle(b, fill=color)
        d.text((b[0] + 5, b[1] + 1), text, font=F_BOLD, fill=(255, 255, 255))
        return b

    def callout(r, n: int):
        cx = (r[0] + r[2]) / 2
        label_box(cx - 10, r[1] - 20, f"#{n}", ERR)

    rules = {r["rule"]: r for r in audit.get("rules", [])}

    # 1) 丝印压焊盘：高亮丝印框 + 焊盘框
    for s in data.get("silk") or []:
        if s.get("kind") not in ("text", "attr"):
            continue
        for c in data.get("components") or []:
            hit_pad = None
            for p in c.get("pads") or []:
                pl = int(p.get("layer") or 1)
                if pl == pcb.MULTI_LAYER:
                    hit = s["layer"] in (pcb.SILK_TOP, pcb.SILK_BOTTOM)
                else:
                    hit = ((s["layer"] == pcb.SILK_TOP and pl == 1) or
                           (s["layer"] == pcb.SILK_BOTTOM and pl == 2))
                if not hit or not p.get("bb"):
                    continue
                if pcb._rect_overlap(s["bbox"], pcb._pad_rect(p)):
                    hit_pad = p
                    break
            if hit_pad is not None:
                n = add_problem("silk_on_pad", f"丝印压焊盘：{pcb._silk_label(s)} × {c['designator']}.{hit_pad.get('number')}")
                sr = rect(s["bbox"])
                pr = rect(hit_pad["bb"])
                d.rectangle(sr, fill=ERR_FILL, outline=ERR, width=2)
                d.rectangle(pr, outline=ERR, width=2)
                callout(sr, n)
                break

    # 2) 丝印出板框
    for s in data.get("silk") or []:
        bb = s["bbox"]
        if (bb["minX"] < box["minX"] - 1 or bb["minY"] < box["minY"] - 1 or
                bb["maxX"] > box["maxX"] + 1 or bb["maxY"] > box["maxY"] + 1):
            n = add_problem("silk_outside_board", f"丝印超出板框：{pcb._silk_label(s)}")
            r = rect(bb)
            d.rectangle(r, outline=ERR, width=2)
            callout(r, n)

    # 3) 丝印重叠（文字/位号对文字或轮廓）
    for layer in (pcb.SILK_TOP, pcb.SILK_BOTTOM):
        items = [s for s in data.get("silk") or [] if s["layer"] == layer]
        text_idx = {i for i, s in enumerate(items) if s.get("kind") in ("text", "attr")}
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                if i not in text_idx and j not in text_idx:
                    continue
                if pcb._rect_overlap(items[i]["bbox"], items[j]["bbox"], tol=0.5):
                    n = add_problem("silk_overlap", f"丝印重叠：{pcb._silk_label(items[i])} × {pcb._silk_label(items[j])}")
                    r1, r2 = rect(items[i]["bbox"]), rect(items[j]["bbox"])
                    d.rectangle(r1, outline=ERR, width=2)
                    d.rectangle(r2, outline=ERR, width=2)
                    callout(r1, n)

    # 4) 器件重叠（外框）
    for a, b, ox, oy in pcb._component_overlaps(data):
        n = add_problem("component_overlap", f"器件重叠：{a} × {b} {ox:.0f}×{oy:.0f}mil")
        for c in data.get("components") or []:
            if c["designator"] in (a, b):
                r = rect(c["bbox"])
                d.rectangle(r, outline=ERR, width=2)
                callout(r, n)

    # 5) 异网焊盘重叠
    for a, na, b, nb, area in pcb._pad_conflicts(data):
        n = add_problem("pad_short", f"异网焊盘重叠：{a}.{na} × {b}.{nb} ({area} mil²)")
        for c in data.get("components") or []:
            if c["designator"] in (a, b):
                for p in c.get("pads") or []:
                    if p.get("number") == (na if c["designator"] == a else nb) and p.get("bb"):
                        r = rect(p["bb"])
                        d.rectangle(r, outline=ERR, width=2)
                        callout(r, n)

    # 6) 过孔压焊盘
    for v in data.get("vias") or []:
        for c in data.get("components") or []:
            for p in c.get("pads") or []:
                r = pcb._pad_rect(p)
                if r["minX"] <= v["x"] <= r["maxX"] and r["minY"] <= v["y"] <= r["maxY"]:
                    n = add_problem("via_on_pad", f"过孔压焊盘：{c['designator']}.{p.get('number')} @({v['x']:.0f},{v['y']:.0f})")
                    x, y = px(v["x"], v["y"])
                    d.ellipse([x - 9, y - 9, x + 9, y + 9], outline=ERR, width=2)
                    callout([x - 9, y - 9, x + 9, y + 9], n)

    # 6.5) 其余审计失败规则（新规则没单独画图时，至少列进编号问题清单）
    rule_kinds = {
        "silkscreen_outside_board": "silk_outside_board",
        "silkscreen_on_pad": "silk_on_pad",
        "silkscreen_overlap": "silk_overlap",
        "component_overlap": "component_overlap",
        "pad_short": "pad_short",
        "via_on_pad": "via_on_pad",
    }
    present_kinds = {pr["kind"] for pr in problems}
    for rule in audit.get("rules", []):
        if rule.get("ok"):
            continue
        kind = rule_kinds.get(rule.get("rule"), rule.get("rule"))
        if kind in present_kinds:
            continue
        add_problem(kind, f"{rule.get('rule')}：{rule.get('detail')}")

    # 7) DRC 条目：pos_mil 画紫叉 + 标注
    drc_items = (drc or {}).get("items") or []
    for it in drc_items:
        pos = it.get("pos_mil")
        if not pos:
            continue
        n = add_problem("drc", f"DRC：{it.get('message')}")
        x, y = px(pos["x"], pos["y"])
        k = 7
        d.line([x - k, y - k, x + k, y + k], fill=DRC_COLOR, width=2)
        d.line([x - k, y + k, x + k, y - k], fill=DRC_COLOR, width=2)
        label_box(x + 8, y - 9, f"#{n}", DRC_COLOR)

    # ---- 右侧面板 ----
    px0 = MARGIN + board_px_w + MARGIN
    y = MARGIN
    d.text((px0, y), "PCB 检查结果", font=F_TITLE, fill=(20, 20, 20))
    y += 30
    d.text((px0, y), f"审计 {audit.get('passed')}/{audit.get('total')} 通过 · DRC {len(drc_items)} 条",
           font=F_NORM, fill=(60, 60, 60))
    y += 24
    legend = [("走线 Top", TRACK_TOP), ("走线 Bottom", TRACK_BOT), ("过孔", VIA),
              ("焊盘", PAD_FILL), ("器件外框", COMP_LINE), ("丝印框", SILK), ("失败项", ERR)]
    lx = px0
    for name, col in legend:
        d.rectangle([lx, y + 2, lx + 12, y + 14], fill=col, outline=(80, 80, 80))
        d.text((lx + 16, y), name, font=F_SMALL, fill=(60, 60, 60))
        lx += d.textlength(name, font=F_SMALL) + 30
        if lx > px0 + panel_w - 80:
            lx = px0
            y += 18
    y += 26
    d.line([px0, y, px0 + panel_w, y], fill=(200, 200, 200), width=1)
    y += 10

    if not problems:
        d.text((px0, y), "没有失败项", font=F_NORM, fill=(30, 130, 60))
    truncated = 0
    for pr in problems:
        color = DRC_COLOR if pr["kind"] == "drc" else ERR
        if y > H - 26:
            truncated += 1
            continue
        d.text((px0, y), f"#{pr['n']}", font=F_BOLD, fill=color)
        for ln in _wrap(d, pr["text"], F_NORM, panel_w - 44):
            if y > H - 26:
                truncated += 1
                break
            d.text((px0 + 38, y), ln, font=F_NORM, fill=(30, 30, 30))
            y += 20
        y += 6
    if truncated:
        d.text((px0, y), f"… 另有 {truncated} 条未显示", font=F_SMALL, fill=(120, 120, 120))

    out = Path(out_path) if out_path else _default_out_path(session_id)
    out = out if out.is_absolute() else (Path(__file__).resolve().parent / out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, format="PNG", optimize=True)
    return {
        "image": str(out.resolve()),
        "image_paths": [str(out.resolve())],
        "size": list(img.size),
        "scale": round(scale, 3),
        "audit_passed": audit.get("passed"),
        "audit_total": audit.get("total"),
        "drc_count": len(drc_items),
        "problems": problems,
        "elapsed_s": round(time.time() - t0, 2),
    }


if __name__ == "__main__":
    import io
    import json
    import sys

    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sid = sys.argv[1] if len(sys.argv) > 1 else ""
    out = sys.argv[2] if len(sys.argv) > 2 else None
    print(json.dumps(render_board(sid, out), ensure_ascii=False, indent=2))
