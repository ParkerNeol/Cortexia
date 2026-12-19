#!/usr/bin/env python3
"""test_files_parse.py — 附件解析扩展测试

覆盖：html / epub / rtf / pptx / pdf / 图片 OCR。缺可选依赖时对应用例跳过，
不因为本机没装库就红。

运行:
    python tests/test_files_parse.py
"""

import sys
import tempfile
import zipfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_files as cf


def _tmp() -> Path:
    return Path(tempfile.mkdtemp())


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_html_strips_script():
    root = _tmp()
    path = _write(root, "a.html",
                  "<html><head><style>.x{}</style><script>evil()</script></head>"
                  "<body><h1>标题</h1><p>正文内容</p></body></html>")
    result = cf.extract(str(path))
    assert result["ok"], result
    assert "正文内容" in result["text"], result
    assert "evil" not in result["text"], result
    assert "标题" in result["text"], result


def test_epub_spine_order():
    root = _tmp()
    path = root / "a.epub"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<package><manifest>'
            '<item id="c1" href="chapter1.xhtml"/>'
            '<item id="c2" href="chapter2.xhtml"/>'
            '</manifest><spine>'
            '<itemref idref="c2"/><itemref idref="c1"/>'
            '</spine></package>',
        )
        zf.writestr("OEBPS/chapter1.xhtml", "<html><body>第一章正文</body></html>")
        zf.writestr("OEBPS/chapter2.xhtml", "<html><body>第二章正文</body></html>")
    result = cf.extract(str(path))
    assert result["ok"], result
    text = result["text"]
    assert "第一章正文" in text and "第二章正文" in text, text
    # spine 顺序：第二章在前
    assert text.index("第二章正文") < text.index("第一章正文"), text


def test_rtf_basic():
    root = _tmp()
    raw = (r"{\rtf1\ansi\deff0 {\fonttbl{\f0 SimSun;}}"
           r"\f0 Hello \b bold\b0 \par second line \tab tabbed}")
    path = _write(root, "a.rtf", raw)
    result = cf.extract(str(path))
    assert result["ok"], result
    assert "Hello" in result["text"], result
    assert "second line" in result["text"], result
    assert "fonttbl" not in result["text"], result


def test_pptx_text():
    try:
        from pptx import Presentation
    except ImportError:
        print("    (跳过：python-pptx 未安装)")
        return
    root = _tmp()
    path = root / "a.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "测试幻灯片标题"
    prs.save(str(path))
    result = cf.extract(str(path))
    assert result["ok"], result
    assert "测试幻灯片标题" in result["text"], result


def test_pdf_text():
    try:
        import fitz
    except ImportError:
        print("    (跳过：pymupdf 未安装)")
        return
    root = _tmp()
    path = root / "a.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hello PDF probe")
    doc.save(str(path))
    doc.close()
    result = cf.extract(str(path))
    assert result["ok"], result
    assert "Hello PDF" in result["text"], result


def test_image_ocr():
    try:
        from PIL import Image, ImageDraw, ImageFont
        import cortexia_ocr
    except ImportError:
        print("    (跳过：pillow / winsdk 未安装)")
        return
    if not cortexia_ocr.available():
        print("    (跳过：winsdk 未安装)")
        return
    root = _tmp()
    path = root / "a.png"
    img = Image.new("RGB", (600, 200), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("msyh.ttc", 50)
    except Exception:
        font = ImageFont.load_default()
    draw.text((20, 20), "提交按钮", fill="black", font=font)
    img.save(path)
    result = cf.extract(str(path))
    assert result["ok"], result
    normalized = result["text"].replace(" ", "").replace("\n", "")
    assert "提交" in normalized, result["text"]


def test_unsupported_extension():
    root = _tmp()
    path = _write(root, "a.bin", "x")
    result = cf.extract(str(path))
    assert result["ok"] is False, result
    assert "不支持" in result["error"], result


def test_store_attachment_copies():
    root = _tmp()
    src = _write(root, "src/note.txt", "hello attachment")
    records = cf.store_attachments([str(src)], root)
    assert len(records) == 1, records
    record = records[0]
    assert record["stored"].startswith("附件/"), record
    stored = root / record["stored"]
    assert stored.is_file(), record
    assert stored.read_text(encoding="utf-8") == "hello attachment"
    assert src.is_file(), "原文件应保持不动"


def test_store_attachment_unique_name():
    root = _tmp()
    src = _write(root, "src/note.txt", "hello")
    first = cf.store_attachments([str(src)], root)[0]
    second = cf.store_attachments([str(src)], root)[0]
    assert first["stored"] != second["stored"], (first, second)
    assert "-1" in Path(second["stored"]).stem, second


def test_store_attachment_already_inside():
    root = _tmp()
    inside = _write(root, "附件/already.txt", "x")
    record = cf.store_attachments([str(inside)], root)[0]
    assert record["stored"] == "附件/already.txt", record
    assert not (root / "附件" / "already-1.txt").exists(), record


def test_store_attachment_missing():
    root = _tmp()
    missing = root / "nope.txt"
    record = cf.store_attachments([str(missing)], root)[0]
    assert record["error"] == "文件不存在", record
    assert record["absolute"] == str(missing), record


def test_format_attachment_notes():
    text = cf.format_attachment_notes([
        {"name": "a.txt", "stored": "附件/a.txt", "source": "C:/a.txt", "error": ""},
        {"name": "b.txt", "stored": "", "source": "C:/b.txt", "error": "存储失败: x"},
    ])
    assert "a.txt → 附件/a.txt" in text, text
    assert "b.txt" in text and "存储失败" in text, text


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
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
