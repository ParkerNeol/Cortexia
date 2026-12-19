"""cortexia_vision — 界面元素识别

把 OCR 的文字结果 + 视觉特征组合成"可操作元素"列表，让模型知道
屏幕上哪些东西能点、哪些是输入框、哪些只是标题。

不依赖重型 CV 库，只用 PIL 做颜色/边缘分析。目标是够用，不是完美。

元素类型：
- button    按钮（文字短、有背景色块、通常圆角）
- input     输入框（矩形边框、内部空白或浅色）
- nav       导航项（左侧竖排、间距均匀）
- title     标题（字号大、单独一行）
- text      普通文字
- icon      图标（无文字或文字极短的小块）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from PIL import Image

import cortexia_ocr


@dataclass
class Element:
    kind: str
    text: str
    x: int
    y: int
    width: int
    height: int
    confidence: float = 0.5

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.width // 2, self.y + self.height // 2

    @property
    def area(self) -> int:
        return self.width * self.height

    def to_dict(self) -> dict:
        cx, cy = self.center
        return {
            "kind": self.kind,
            "text": self.text,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "center_x": cx,
            "center_y": cy,
        }


def _region_color(img: Image.Image, x: int, y: int, w: int, h: int) -> tuple[int, int, int]:
    """取区域平均色。"""
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(img.width, x + w), min(img.height, y + h)
    if x1 <= x0 or y1 <= y0:
        return (0, 0, 0)
    crop = img.crop((x0, y0, x1, y1)).convert("RGB")
    # 缩小后取平均，快
    small = crop.resize((max(1, min(8, crop.width)), max(1, min(8, crop.height))))
    pixels = list(small.getdata())
    n = len(pixels)
    return (
        sum(p[0] for p in pixels) // n,
        sum(p[1] for p in pixels) // n,
        sum(p[2] for p in pixels) // n,
    )


def _color_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])


def _background_color(img: Image.Image) -> tuple[int, int, int]:
    """估计背景色：取四角出现最多的颜色。"""
    corners = [
        _region_color(img, 0, 0, 20, 20),
        _region_color(img, img.width - 20, 0, 20, 20),
        _region_color(img, 0, img.height - 20, 20, 20),
        _region_color(img, img.width - 20, img.height - 20, 20, 20),
    ]
    # 取和其余三个最接近的那个（多数派）
    best = corners[0]
    best_score = -1
    for c in corners:
        score = sum(1 for other in corners if _color_distance(c, other) < 60)
        if score > best_score:
            best_score = score
            best = c
    return best


def _has_box_border(img: Image.Image, x: int, y: int, w: int, h: int,
                    bg: tuple[int, int, int]) -> bool:
    """检查区域是否是输入框：四周有边框，且内部比边框亮（输入框通常浅底）。

    只看"有边框"不够——卡片、面板也有边框。输入框的特征是内部填充色
    明显区别于页面背景，且边框把它圈起来。
    """
    pad = 2
    top = _region_color(img, x, y - pad, w, pad)
    bottom = _region_color(img, x, y + h, w, pad)
    left = _region_color(img, x - pad, y, pad, h)
    right = _region_color(img, x + w, y, pad, h)
    inner = _region_color(img, x + 2, y + 2, max(1, w - 4), max(1, h - 4))
    border_avg = tuple((a + b + c + d) // 4 for a, b, c, d in zip(top, bottom, left, right))

    has_border = _color_distance(border_avg, inner) > 40 and _color_distance(border_avg, bg) > 25
    if not has_border:
        return False
    # 输入框内部通常比背景亮（浅色填充），卡片描述文字所在区域和背景接近
    inner_brightness = sum(inner) / 3
    bg_brightness = sum(bg) / 3
    return inner_brightness > bg_brightness + 12


def _is_short_text(text: str) -> bool:
    return 0 < len(text.strip()) <= 8


def analyze(img: Image.Image, language: str = "") -> list[Element]:
    """识别界面元素。返回按阅读顺序（上到下、左到右）排列的元素列表。"""
    lines = cortexia_ocr._recognize_lines(img, language)
    if not lines:
        return []

    bg = _background_color(img)
    merged_rows = [cortexia_ocr._merge_row(row) for row in lines]

    # 先算所有行的基本信息，用于判断导航列
    left_column = [
        m for m in merged_rows if m.x < img.width * 0.25
    ]
    nav_xs = [m.x for m in left_column]
    is_nav_column = len(left_column) >= 3 and (max(nav_xs) - min(nav_xs)) < img.width * 0.08

    elements: list[Element] = []
    heights = [m.height for m in merged_rows if m.height > 0]
    median_h = sorted(heights)[len(heights) // 2] if heights else 16

    for m in merged_rows:
        text = m.text.strip()
        if not text:
            continue

        kind = "text"
        conf = 0.5

        # 导航项：在左侧列、高度接近中位数、文字短
        if is_nav_column and m.x < img.width * 0.25 and _is_short_text(text):
            kind = "nav"
            conf = 0.7
        # 标题：字高明显大于中位数
        elif m.height >= median_h * 1.4:
            kind = "title"
            conf = 0.65
        # 按钮候选：文字短 + 周围有背景色块
        elif _is_short_text(text):
            region = _region_color(img, m.x - 6, m.y - 4, m.width + 12, m.height + 8)
            if _color_distance(region, bg) > 30:
                kind = "button"
                conf = 0.6
        # 输入框：有边框
        if kind == "text" and _has_box_border(img, m.x, m.y, m.width, m.height, bg):
            kind = "input"
            conf = 0.55

        elements.append(Element(
            kind=kind, text=text,
            x=m.x, y=m.y, width=m.width, height=m.height,
            confidence=conf,
        ))

    # 按 y 再按 x 排序
    elements.sort(key=lambda e: (e.y // 10, e.x))
    return elements


def find_element(img: Image.Image, text: str, kind: Optional[str] = None,
                 language: str = "") -> Optional[Element]:
    """按文字找元素，可选按类型过滤。"""
    target = text.strip().lower()
    if not target:
        return None
    elements = analyze(img, language)
    candidates = [e for e in elements if kind is None or e.kind == kind]
    # 先精确匹配
    for e in candidates:
        if e.text.lower() == target:
            return e
    # 再包含匹配
    for e in candidates:
        if target in e.text.lower():
            return e
    return None


def describe(img: Image.Image, language: str = "",
             elements: Optional[list[Element]] = None) -> str:
    """生成给模型看的界面描述。elements 可传入已识别结果，避免重复 OCR。"""
    elements = analyze(img, language) if elements is None else elements
    if not elements:
        return "界面上没有识别到文字元素。"

    by_kind: dict[str, list[Element]] = {}
    for e in elements:
        by_kind.setdefault(e.kind, []).append(e)

    labels = {
        "nav": "导航",
        "button": "按钮",
        "input": "输入框",
        "title": "标题",
        "text": "文字",
        "icon": "图标",
    }
    lines = []
    for kind in ("title", "nav", "button", "input", "text", "icon"):
        items = by_kind.get(kind)
        if not items:
            continue
        lines.append(f"{labels[kind]}（{len(items)}）：")
        for e in items[:15]:
            cx, cy = e.center
            lines.append(f"  「{e.text}」@ ({cx}, {cy})")
    return "\n".join(lines)
