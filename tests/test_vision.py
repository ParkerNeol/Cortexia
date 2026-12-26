#!/usr/bin/env python3
"""test_vision.py — 界面元素识别测试

覆盖：元素分类、按文字查找、窗口截图、颜色分析。

运行:
    python tests/test_vision.py
"""

import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from PIL import Image, ImageDraw, ImageFont

import cortexia_vision as v


def _make_ui() -> Image.Image:
    """画一个模拟界面：标题、导航列、按钮、输入框。

    注意：Windows OCR 在深色背景上识别率低，测试用 48px 大字保证能识别。
    """
    img = Image.new("RGB", (800, 600), (26, 29, 41))
    draw = ImageDraw.Draw(img)
    try:
        big = ImageFont.truetype("msyh.ttc", 48)
        mid = ImageFont.truetype("msyh.ttc", 48)
    except Exception:
        big = ImageFont.load_default()
        mid = big

    # 标题
    draw.text((40, 20), "设置", fill=(240, 240, 240), font=big)
    # 导航列（左侧竖排）
    for i, label in enumerate(["会话", "历史", "记忆", "知识", "设置"]):
        draw.text((40, 100 + i * 70), label, fill=(200, 200, 200), font=mid)
    # 按钮（有背景色块）
    draw.rectangle([300, 200, 460, 260], fill=(60, 120, 200))
    draw.text((320, 208), "保存", fill=(255, 255, 255), font=mid)
    # 输入框（浅色填充 + 边框）
    draw.rectangle([300, 320, 700, 380], fill=(240, 240, 240), outline=(100, 100, 100))
    return img


def test_analyze_returns_elements():
    img = _make_ui()
    elements = v.analyze(img)
    assert len(elements) > 0, "应该识别出元素"
    kinds = {e.kind for e in elements}
    assert "nav" in kinds or "text" in kinds, f"至少要有导航或文字，实际 {kinds}"


def test_find_element_by_text():
    img = _make_ui()
    el = v.find_element(img, "设置")
    assert el is not None, "应该找到'设置'"


def test_find_element_not_found():
    img = _make_ui()
    el = v.find_element(img, "完全不存在的东西xyz")
    assert el is None


def test_element_center():
    img = _make_ui()
    el = v.find_element(img, "设置")
    assert el is not None
    cx, cy = el.center
    assert el.x <= cx <= el.x + el.width
    assert el.y <= cy <= el.y + el.height


def test_describe_non_empty():
    img = _make_ui()
    text = v.describe(img)
    assert text and text != "界面上没有识别到文字元素。"


def test_empty_image():
    img = Image.new("RGB", (200, 200), (0, 0, 0))
    assert v.analyze(img) == []


def test_to_dict_fields():
    img = _make_ui()
    elements = v.analyze(img)
    if elements:
        d = elements[0].to_dict()
        for key in ("kind", "text", "x", "y", "width", "height", "center_x", "center_y"):
            assert key in d, f"缺少字段 {key}"


def test_ground_ocr_fallback():
    import cortexia_perception as p
    img = Image.new("RGB", (200, 100), (255, 255, 255))
    win = type("W", (), {"x": 100, "y": 50})()
    orig = (p._capture, p._ocr_elements, p._save_shot, p.vision_available)
    p._capture = lambda window=None: (img, win, "")
    p._ocr_elements = lambda image, language="": [
        {"text": "提交", "x": 10, "y": 20, "width": 40, "height": 20,
         "center_x": 30, "center_y": 30, "confidence": 0.9},
    ]
    p._save_shot = lambda image, tag="": "shot.png"
    p.vision_available = lambda: False
    try:
        r = p.ground("提交")
        assert r["found"] is True and r.get("source") == "ocr", r
        assert r["x"] == 130 and r["y"] == 80, r  # center + 窗口偏移(100,50)
        miss = p.ground("确认")
        assert miss["found"] is False, miss
    finally:
        p._capture, p._ocr_elements, p._save_shot, p.vision_available = orig
    print("  [OK] ground 无视觉模型时退回 OCR 文字定位")


def main() -> int:
    tests = [v_ for k, v_ in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
