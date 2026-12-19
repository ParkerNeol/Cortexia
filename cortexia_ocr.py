"""cortexia_ocr — Windows 自带 OCR 封装

用 WinRT 的 Windows.Media.Ocr，离线、免费、中文支持好。
依赖 winsdk（pip install winsdk）。没装时所有函数返回 None，调用方自己降级。

坐标是屏幕绝对像素坐标（左上角原点），跟 LocalClawCore 的点击坐标一致。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Optional

_engine = None
_engine_lang = None


def available() -> bool:
    try:
        import winsdk  # noqa: F401
        return True
    except ImportError:
        return False


def _get_engine(language: str = ""):
    global _engine, _engine_lang
    if _engine is not None and _engine_lang == language:
        return _engine
    from winsdk.windows.media.ocr import OcrEngine
    from winsdk.windows.globalization import Language

    if language:
        engine = OcrEngine.try_create_from_language(Language(language))
    else:
        engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return None
    _engine = engine
    _engine_lang = language
    return engine


@dataclass
class OcrWord:
    text: str
    x: int
    y: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.width // 2, self.y + self.height // 2


def _pil_to_bytes(img) -> bytes:
    import io

    buf = io.BytesIO()
    img.convert("RGBA").save(buf, format="PNG")
    return buf.getvalue()


async def _recognize_async(img, engine):
    """整个 OCR 流程在同一个事件循环里跑。

    WinRT 的 async 对象绑定创建它的事件循环，拆成两次 asyncio.run 会失效，
    所以解码和识别必须串在同一个协程里。
    """
    from winsdk.windows.storage.streams import DataWriter, InMemoryRandomAccessStream
    from winsdk.windows.graphics.imaging import BitmapDecoder

    data = _pil_to_bytes(img)
    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream.get_output_stream_at(0))
    writer.write_bytes(data)
    await writer.store_async()
    await writer.flush_async()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    return await engine.recognize_async(bitmap)


def _ocr_result(img, language: str = ""):
    """跑一次 OCR，返回 WinRT 结果对象。失败返回 None。"""
    if not available():
        return None
    engine = _get_engine(language)
    if engine is None:
        return None
    try:
        return asyncio.run(_recognize_async(img, engine))
    except Exception:
        return None


def recognize(img, language: str = "") -> Optional[list[OcrWord]]:
    """对 PIL Image 做 OCR，返回词列表（带屏幕坐标）。失败返回 None。"""
    result = _ocr_result(img, language)
    if result is None:
        return None

    words: list[OcrWord] = []
    for line in result.lines:
        for word in line.words:
            rect = word.bounding_rect
            words.append(
                OcrWord(
                    text=word.text,
                    x=int(rect.x),
                    y=int(rect.y),
                    width=int(rect.width),
                    height=int(rect.height),
                )
            )
    return words


def _recognize_lines(img, language: str = "") -> Optional[list[list[OcrWord]]]:
    """按行返回词列表。中文每个字是独立 word，按行聚合才能匹配多字词。"""
    result = _ocr_result(img, language)
    if result is None:
        return None

    lines: list[list[OcrWord]] = []
    for line in result.lines:
        row: list[OcrWord] = []
        for word in line.words:
            rect = word.bounding_rect
            row.append(
                OcrWord(
                    text=word.text,
                    x=int(rect.x),
                    y=int(rect.y),
                    width=int(rect.width),
                    height=int(rect.height),
                )
            )
        if row:
            lines.append(row)
    return lines


def _merge_row(row: list[OcrWord]) -> OcrWord:
    """把一行里的词合成一个整体词，坐标取外接矩形。"""
    x0 = min(w.x for w in row)
    y0 = min(w.y for w in row)
    x1 = max(w.x + w.width for w in row)
    y1 = max(w.y + w.height for w in row)
    return OcrWord(
        text="".join(w.text for w in row),
        x=x0,
        y=y0,
        width=x1 - x0,
        height=y1 - y0,
    )


def find_text(img, needle: str, language: str = "") -> Optional[OcrWord]:
    """在图片里找 needle，返回命中区域（坐标是外接矩形中心）。

    先按单 word 匹配（英文），再按整行合并匹配（中文多字词）。
    只跑一次 OCR，避免连续 asyncio.run 让 WinRT 对象失效。
    """
    target = needle.strip().lower()
    if not target:
        return None

    lines = _recognize_lines(img, language)
    if not lines:
        return None

    # 单 word 精确/包含匹配（英文）
    for row in lines:
        for word in row:
            if word.text.strip().lower() == target:
                return word
    for row in lines:
        for word in row:
            if target in word.text.strip().lower():
                return word

    # 整行合并匹配（中文每个字是独立 word）
    for row in lines:
        merged = _merge_row(row)
        if target in merged.text.strip().lower():
            return merged
    return None


def dump_text(img, language: str = "") -> str:
    """把整张图的文字按行拼出来，用于给模型看屏幕内容。"""
    result = _ocr_result(img, language)
    if result is None:
        return ""
    return "\n".join(line.text for line in result.lines)
