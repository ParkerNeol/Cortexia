#!/usr/bin/env python3
"""cortexia_pcb_connect.py — PCB 几何连通预检（自研，不靠 EDA DRC 事后判卷）

思路：用 cortexia_pcb_router.snapshot() 取到板上所有焊盘 / 走线 / 过孔的几何（mil），
在 Python 侧按网络建连通图（焊盘 ↔ 走线 ↔ 过孔，按所在铜层判断是否接触），
求出每个网络里焊盘被分成了几个连通块、块与块之间最近差多少 mil。

用途：布线反复“补桩 → DRC → 回滚”的根因是工具不告诉真实连通，只能靠 EDA DRC 事后反馈。
本工具在动手前后都能自查：哪些网还差几段、差多少 mil、断在哪颗焊盘附近。

边界（如实）：
- 只算 焊盘 / 走线 / 过孔 的连通；铺铜（pour）的实铜连通不计入（铺铜连通看 DRC / pcb_audit）。
  对有铺铜的网，结果标 pour_nets 提醒“仅供参考”。
- 间距是“两个连通块铜皮之间最近距离”的近似（线段/点/矩形解析距离），用于指引，不是 DRC 判据。
- 最终能不能投产仍以 EDA 官方 DRC 为准。

纯 Python，可离线用合成数据单测（见 tests/test_pcb_connect.py）。
"""

from __future__ import annotations

import math

_EPS_DEFAULT = 0.6  # mil，接触容差


# ------------------------------------------------------------------ 几何距离
def _pt_seg(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _pt_pt(px, py, qx, qy):
    return math.hypot(px - qx, py - qy)


def _pt_rect(px, py, x0, y0, x1, y1):
    dx = max(x0 - px, 0.0, px - x1)
    dy = max(y0 - py, 0.0, py - y1)
    return math.hypot(dx, dy)


def _seg_intersect(ax, ay, bx, by, cx, cy, dx, dy):
    def orient(px, py, qx, qy, rx, ry):
        v = (qx - px) * (ry - py) - (qy - py) * (rx - px)
        return 0 if abs(v) < 1e-9 else (1 if v > 0 else -1)

    def on_seg(px, py, qx, qy, rx, ry):
        return (min(px, qx) - 1e-9 <= rx <= max(px, qx) + 1e-9
                and min(py, qy) - 1e-9 <= ry <= max(py, qy) + 1e-9)

    o1 = orient(ax, ay, bx, by, cx, cy)
    o2 = orient(ax, ay, bx, by, dx, dy)
    o3 = orient(cx, cy, dx, dy, ax, ay)
    o4 = orient(cx, cy, dx, dy, bx, by)
    if o1 != o2 and o3 != o4:
        return True
    # 共线时只有真正落在对方线段范围内才算相交（避免共线但分离的边被当成 0 距离）
    if o1 == 0 and on_seg(ax, ay, bx, by, cx, cy):
        return True
    if o2 == 0 and on_seg(ax, ay, bx, by, dx, dy):
        return True
    if o3 == 0 and on_seg(cx, cy, dx, dy, ax, ay):
        return True
    if o4 == 0 and on_seg(cx, cy, dx, dy, bx, by):
        return True
    return False


def _seg_seg(ax, ay, bx, by, cx, cy, dx, dy):
    if _seg_intersect(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        _pt_seg(ax, ay, cx, cy, dx, dy),
        _pt_seg(bx, by, cx, cy, dx, dy),
        _pt_seg(cx, cy, ax, ay, bx, by),
        _pt_seg(dx, dy, ax, ay, bx, by),
    )


def _rect_edges(x0, y0, x1, y1):
    return [(x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0)]


def _pt_in_rect(px, py, x0, y0, x1, y1):
    return x0 <= px <= x1 and y0 <= py <= y1


def _seg_rect(ax, ay, bx, by, x0, y0, x1, y1):
    if _pt_in_rect(ax, ay, x0, y0, x1, y1) or _pt_in_rect(bx, by, x0, y0, x1, y1):
        return 0.0
    return min(_seg_seg(ax, ay, bx, by, *e) for e in _rect_edges(x0, y0, x1, y1))


def _rect_rect(a, b):
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    if (_pt_in_rect(ax0, ay0, bx0, by0, bx1, by1) or _pt_in_rect(ax1, ay1, bx0, by0, bx1, by1)
            or _pt_in_rect(bx0, by0, ax0, ay0, ax1, ay1)):
        return 0.0
    return min(_seg_seg(*ea, *eb) for ea in _rect_edges(*a) for eb in _rect_edges(*b))


def _shape_dist(sa, sb):
    """两个铜皮形状表面的最近距离（已扣掉线宽/过孔半径）。>=0。"""
    ta, tb = sa[0], sb[0]
    ra = sa[-1] if ta in ("pt", "seg") else 0.0
    rb = sb[-1] if tb in ("pt", "seg") else 0.0
    if ta == "pt" and tb == "pt":
        d = _pt_pt(sa[1], sa[2], sb[1], sb[2])
    elif ta == "pt" and tb == "seg":
        d = _pt_seg(sa[1], sa[2], sb[1], sb[2], sb[3], sb[4])
    elif ta == "seg" and tb == "pt":
        d = _pt_seg(sb[1], sb[2], sa[1], sa[2], sa[3], sa[4])
    elif ta == "seg" and tb == "seg":
        d = _seg_seg(sa[1], sa[2], sa[3], sa[4], sb[1], sb[2], sb[3], sb[4])
    elif ta == "pt" and tb == "rect":
        d = _pt_rect(sa[1], sa[2], sb[1], sb[2], sb[3], sb[4])
    elif ta == "rect" and tb == "pt":
        d = _pt_rect(sb[1], sb[2], sa[1], sa[2], sa[3], sa[4])
    elif ta == "seg" and tb == "rect":
        d = _seg_rect(sa[1], sa[2], sa[3], sa[4], sb[1], sb[2], sb[3], sb[4])
    elif ta == "rect" and tb == "seg":
        d = _seg_rect(sb[1], sb[2], sb[3], sb[4], sa[1], sa[2], sa[3], sa[4])
    elif ta == "rect" and tb == "rect":
        d = _rect_rect((sa[1], sa[2], sa[3], sa[4]), (sb[1], sb[2], sb[3], sb[4]))
    else:
        d = 0.0
    return max(0.0, d - ra - rb)


# ------------------------------------------------------------------ 图元建模
def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _pad_shape(p):
    """pad dict -> (shape, is_th) ；shape 用于距离计算。"""
    bb = p.get("bb")
    if isinstance(bb, dict):
        try:
            x0, y0 = _f(bb["minX"]), _f(bb["minY"])
            x1, y1 = _f(bb["maxX"]), _f(bb["maxY"])
            if x1 > x0 and y1 > y0:
                rect = ("rect", x0, y0, x1, y1)
                return rect, _is_th(p)
        except (KeyError, TypeError):
            pass
    # 退回 pad 原始尺寸，按器件旋转交换宽高
    x, y = _f(p.get("x")), _f(p.get("y"))
    w = h = 20.0
    sh = p.get("pad")
    if isinstance(sh, list) and len(sh) > 2:
        try:
            w, h = _f(sh[1], 20.0), _f(sh[2], 20.0)
            if int(round(_f(p.get("rot")))) % 180 == 90:
                w, h = h, w
        except (TypeError, ValueError):
            pass
    elif isinstance(sh, list) and sh and sh[0] == "POLYGON":
        nums = [v for v in sh[1] if isinstance(v, (int, float))]
        xs, ys = nums[0::2], nums[1::2]
        if xs and ys:
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            return ("rect", x, y, x, y), _is_th(p)
    return ("rect", x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0), _is_th(p)


def _is_th(p):
    hole = p.get("hole")
    if isinstance(hole, (list, tuple)):
        return len(hole) > 0 and bool(hole)
    try:
        return _f(hole) > 0
    except (TypeError, ValueError):
        return bool(hole)


# ------------------------------------------------------------------ 连通分析
class _UF:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def _layers_of(item):
    """None 表示贯通所有铜层（通孔焊盘 / 通孔过孔）。"""
    return item.get("layers")


def _compatible(a, b):
    la, lb = _layers_of(a), _layers_of(b)
    if la is None or lb is None:
        return True
    return bool(la & lb)


def analyze(data, args=None):
    """对 snapshot() 的几何做连通预检，返回报告 dict。"""
    args = args or {}
    eps = _f(args.get("eps"), _EPS_DEFAULT)

    # 收集焊盘（带位号），按网络分组
    pads_by_net: dict[str, list[dict]] = {}
    for c in (data.get("components") or []):
        des = str(c.get("designator") or c.get("id") or "")
        for p in (c.get("pads") or []):
            net = str(p.get("net") or "").strip()
            if not net:
                continue
            shape, is_th = _pad_shape(p)
            item = {
                "kind": "pad",
                "net": net,
                "shape": shape,
                "layers": None if is_th else {int(_f(p.get("layer"), -1))},
                "designator": des,
                "number": p.get("number"),
                "x": _f(p.get("x")),
                "y": _f(p.get("y")),
            }
            pads_by_net.setdefault(net, []).append(item)

    lines_by_net: dict[str, list[dict]] = {}
    for l in (data.get("lines") or []):
        net = str(l.get("net") or "").strip()
        if not net:
            continue
        a = l.get("a") or [0, 0]
        b = l.get("b") or [0, 0]
        w = _f(l.get("w"), 0.0)
        item = {
            "kind": "line",
            "net": net,
            "shape": ("seg", _f(a[0]), _f(a[1]), _f(b[0]), _f(b[1]), max(w / 2.0, 0.0)),
            "layers": {int(_f(l.get("layer"), -1))},
            "a": (_f(a[0]), _f(a[1])),
            "b": (_f(b[0]), _f(b[1])),
            "w": w,
        }
        lines_by_net.setdefault(net, []).append(item)

    vias_by_net: dict[str, list[dict]] = {}
    for v in (data.get("vias") or []):
        net = str(v.get("net") or "").strip()
        if not net:
            continue
        dia = _f(v.get("dia"), 24.0)
        item = {
            "kind": "via",
            "net": net,
            "shape": ("pt", _f(v.get("x")), _f(v.get("y")), max(dia / 2.0, 0.0)),
            "layers": None,  # 通孔过孔贯通所有层
            "x": _f(v.get("x")),
            "y": _f(v.get("y")),
        }
        vias_by_net.setdefault(net, []).append(item)

    pour_nets = {str(p.get("net") or "").strip() for p in (data.get("pours") or [])}
    pour_nets.discard("")

    all_nets = sorted(set(pads_by_net) | set(lines_by_net) | set(vias_by_net))

    reports = []
    disconnected = 0
    nets_with_pads = 0
    for net in all_nets:
        pads = pads_by_net.get(net, [])
        if len(pads) < 2:
            continue
        nets_with_pads += 1
        items = pads + lines_by_net.get(net, []) + vias_by_net.get(net, [])
        n = len(items)
        uf = _UF(n)
        for i in range(n):
            for j in range(i + 1, n):
                if not _compatible(items[i], items[j]):
                    continue
                if _shape_dist(items[i]["shape"], items[j]["shape"]) <= eps:
                    uf.union(i, j)
        # 按连通块分组焊盘
        groups: dict[int, list[int]] = {}
        for idx in range(len(pads)):
            groups.setdefault(uf.find(idx), []).append(idx)
        if len(groups) <= 1:
            continue
        disconnected += 1
        # 找出“主体”（焊盘最多的一块）与孤岛
        gid_list = sorted(groups.values(), key=len, reverse=True)
        main_idx = gid_list[0]
        islands = gid_list[1:]
        island_reports = []
        for isl in islands:
            # 该孤岛到其余所有块的最小间距 + 最近图元
            best = None
            best_pair = None
            other = [k for k in range(n) if uf.find(k) != uf.find(isl[0])]
            for ii in isl:
                for jj in other:
                    d = _shape_dist(items[ii]["shape"], items[jj]["shape"])
                    if best is None or d < best:
                        best = d
                        best_pair = (items[ii], items[jj])
            pads_info = [{
                "designator": pads[k]["designator"],
                "number": pads[k]["number"],
                "x": round(pads[k]["x"], 1),
                "y": round(pads[k]["y"], 1),
            } for k in isl]
            near = None
            if best_pair:
                near = {
                    "from": _item_desc(best_pair[0]),
                    "to": _item_desc(best_pair[1]),
                }
            island_reports.append({
                "pads": pads_info,
                "gap_mil": None if best is None else round(best, 1),
                "nearest": near,
            })
        reports.append({
            "net": net,
            "pad_count": len(pads),
            "components": len(groups),
            "main_pad_count": len(main_idx),
            "islands": island_reports,
            "has_pour": net in pour_nets,
        })

    reports.sort(key=lambda r: (-r["components"], r["net"]))
    summary = f"{nets_with_pads} 个有焊盘的网络，{disconnected} 个焊盘未全部连通"
    return {
        "nets_with_pads": nets_with_pads,
        "disconnected_nets": disconnected,
        "nets": reports,
        "pour_nets": sorted(pour_nets),
        "note": "只计焊盘/走线/过孔连通，铺铜连通未计入（见 pcb_audit/DRC）；间距为近似值。",
        "summary": summary,
    }


def _item_desc(item):
    k = item.get("kind")
    net = item.get("net", "")
    if k == "pad":
        return {"kind": "pad", "net": net, "designator": item.get("designator"),
                "number": item.get("number"), "x": round(item.get("x", 0), 1), "y": round(item.get("y", 0), 1)}
    if k == "line":
        a, b = item.get("a"), item.get("b")
        return {"kind": "line", "net": net, "width": item.get("w"),
                "a": [round(a[0], 1), round(a[1], 1)], "b": [round(b[0], 1), round(b[1], 1)]}
    return {"kind": "via", "net": net, "x": round(item.get("x", 0), 1), "y": round(item.get("y", 0), 1)}


def snapshot(session_id):
    """抓几何：复用布线器的 snapshot（返回 components/lines/vias/pours）。"""
    import cortexia_pcb_router as _router
    return _router.snapshot(session_id)


if __name__ == "__main__":
    import json
    import sys
    if len(sys.argv) >= 2:
        print(json.dumps(analyze(snapshot(sys.argv[1])), ensure_ascii=False, indent=2))
    else:
        print("用法: python cortexia_pcb_connect.py <session_id>")
