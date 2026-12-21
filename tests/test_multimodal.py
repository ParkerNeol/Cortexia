#!/usr/bin/env python3
"""test_multimodal.py — 图片输入与后端视觉能力测试

覆盖：图片编码成 image part、OCR 回退、Anthropic 格式转换、
计量文本去 base64、视觉后端筛选与跨 tier 兜底。

运行:
    python tests/test_multimodal.py
"""

import importlib.util
import sys
import tempfile
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_files as cf
import cortexia_llm_content as lc

_MAIN = None


def _main():
    global _MAIN
    if _MAIN is None:
        spec = importlib.util.spec_from_file_location("_cx_main_mm", VAULT_DIR / "cortexia-ai.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MAIN = module
    return _MAIN


def _image(root: Path) -> Path:
    from PIL import Image, ImageDraw

    path = root / "a.png"
    image = Image.new("RGB", (320, 180), "white")
    ImageDraw.Draw(image).text((20, 20), "vision test", fill="black")
    image.save(path)
    return path


def test_image_part_when_vision_enabled():
    root = Path(tempfile.mkdtemp())
    path = _image(root)
    result = cf.build_attachment_parts([str(path)], allow_images=True)
    assert result["image_count"] == 1, result
    assert result["image_names"] == ["a.png"], result
    part = result["images"][0]
    assert part["type"] == "image_url", part
    assert part["image_url"]["url"].startswith("data:image/jpeg;base64,"), part
    assert "a.png" in result["text"], result["text"]


def test_vision_assist_tool_schema():
    import cortexia_api as api

    schema = api._vision_assist_tool_schema(["a.png", "b.png"])
    assert schema["name"] == "vision_assist", schema
    assert "第 1 张 a.png" in schema["description"], schema["description"]
    assert "第 2 张 b.png" in schema["description"], schema["description"]
    assert "地图" in schema["description"], schema["description"]
    assert schema["input_schema"]["properties"]["focus"]["type"] == "string", schema


def test_image_ocr_fallback():
    root = Path(tempfile.mkdtemp())
    path = _image(root)
    result = cf.build_attachment_parts([str(path)], allow_images=False)
    assert result["image_count"] == 0, result
    assert result["text"], result


def test_anthropic_conversion():
    part = {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64,AAAA"},
    }
    blocks = lc.to_anthropic_content([{"type": "text", "text": "看图"}, part])
    assert blocks[0] == {"type": "text", "text": "看图"}, blocks
    assert blocks[1]["type"] == "image", blocks
    assert blocks[1]["source"]["media_type"] == "image/jpeg", blocks
    assert blocks[1]["source"]["data"] == "AAAA", blocks
    # 字符串 content 不改变，旧调用兼容
    assert lc.to_anthropic_content("hello") == "hello"


def test_meter_text_strips_base64():
    part = {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64," + "A" * 5000},
    }
    content = [{"type": "text", "text": "描述这张图"}, part]
    text = lc.content_to_text(content)
    assert "描述这张图" in text, text
    assert "base64" not in text and "AAAA" not in text, text
    # 图片按固定估算计入，不按 base64 长度
    assert lc.content_chars(content) < 1000, lc.content_chars(content)
    assert lc.has_image(content) is True


def test_backend_vision_flag():
    assert lc.backend_supports_vision({"supports_vision": True}) is True
    assert lc.backend_supports_vision({"capabilities": ["vision"]}) is True
    assert lc.backend_supports_vision({"supports_vision": False}) is False
    assert lc.backend_supports_vision({}) is False


def test_vision_backend_selection_cross_tier():
    cx = _main()
    cfg = {
        "llm_backends": [
            {"name": "fast-text", "type": "openai_compat", "tier": "fast",
             "enabled": True, "priority": 1, "model": "t"},
            {"name": "capable-vision", "type": "openai_compat", "tier": "capable",
             "enabled": True, "priority": 1, "model": "v", "supports_vision": True},
        ]
    }
    assert cx.config_has_vision_backend(cfg, "fast") is True
    vision_names = [b["name"] for b in cx._select_call_backends(cfg, True)]
    assert vision_names == ["capable-vision"], vision_names
    text_names = [b["name"] for b in cx._select_call_backends(cfg, False)]
    assert text_names == ["fast-text", "capable-vision"], text_names


def test_no_vision_backend():
    cx = _main()
    cfg = {
        "llm_backends": [
            {"name": "text", "type": "openai_compat", "tier": "fast",
             "enabled": True, "priority": 1, "model": "t"},
        ]
    }
    assert cx.config_has_vision_backend(cfg, "fast") is False
    assert cx._select_call_backends(cfg, True) == []


def _serve(payload: dict):
    """起一个本地假后端，返回 (server, captured) 用于检查请求体。"""
    import http.server
    import json
    import threading

    captured: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server 接口
            length = int(self.headers.get("Content-Length") or 0)
            captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):  # noqa: D401 - 静默
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, captured


def test_openai_payload_keeps_image_part():
    cx = _main()
    server, captured = _serve({"choices": [{"message": {"content": "ok"}}], "usage": {}})
    try:
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
        prompt = [{"type": "text", "text": "看图"}, part]
        out = cx._call_openai_compat(
            f"http://127.0.0.1:{server.server_port}/v1", "m", "k", "sys", prompt,
        )
        assert out == "ok", out
        content = captured["body"]["messages"][-1]["content"]
        assert isinstance(content, list), content
        assert content[0] == {"type": "text", "text": "看图"}, content
        assert content[1]["type"] == "image_url", content
    finally:
        server.shutdown()
        server.server_close()


def test_anthropic_payload_converts_image():
    cx = _main()
    server, captured = _serve({"content": [{"type": "text", "text": "ok"}]})
    try:
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
        prompt = [{"type": "text", "text": "看图"}, part]
        out = cx._call_anthropic(
            "sys", prompt, "k",
            endpoint=f"http://127.0.0.1:{server.server_port}/v1",
            model="m",
            auth_header="Authorization",
            auth_prefix="Bearer ",
        )
        assert out == "ok", out
        content = captured["body"]["messages"][-1]["content"]
        assert content[0] == {"type": "text", "text": "看图"}, content
        assert content[1]["type"] == "image", content
        assert content[1]["source"]["data"] == "AAAA", content
    finally:
        server.shutdown()
        server.server_close()


def test_tool_message_conversion_keeps_image():
    cx = _main()
    part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
    messages = [{"role": "user", "content": [{"type": "text", "text": "看图"}, part]}]

    openai = cx._openai_messages("sys", messages)
    assert isinstance(openai[-1]["content"], list), openai
    assert openai[-1]["content"][1]["type"] == "image_url", openai

    anthropic = cx._anthropic_messages(messages)
    assert anthropic[-1]["content"][1]["type"] == "image", anthropic
    assert anthropic[-1]["content"][1]["source"]["data"] == "AAAA", anthropic

    # 上下文预算不按 base64 长度算
    assert cx._messages_chars(messages) < 1000, cx._messages_chars(messages)


def test_vision_operation_registered():
    import cortexia_llm_ops as ops

    op = ops._OP_BY_KEY.get("vision.recognize")
    assert op is not None, list(ops._OP_BY_KEY)
    assert op["group"] == "多模态", op
    assert "识别" in op["description"], op


def test_vision_operation_configuration():
    import cortexia_llm_ops as ops

    cfg = {"llm_operations": {"vision.recognize": {"backend": "b", "model": "m"}}}
    assert ops.operation_configured("vision.recognize", cfg) is True
    assert ops.operation_configured("vision.recognize", {}) is False


def test_operation_backend_accepts_content_parts():
    import cortexia_llm_ops as ops

    captured = {}

    class FakeMain:
        @staticmethod
        def call_llm(system, user, api_key, btype, extra, **kwargs):
            captured["user"] = user
            return "ok"

    original = ops._ai
    ops._ai = lambda: FakeMain
    try:
        content = [{"type": "text", "text": "看图"},
                   {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]
        result = ops._call_backend(
            {"name": "x", "type": "openai_compat", "endpoint": "http://example.invalid"},
            "m", "sys", content,
        )
    finally:
        ops._ai = original
    assert result == "ok", result
    assert isinstance(captured["user"], list), captured
    assert captured["user"][1]["type"] == "image_url", captured


def test_tool_image_triggers_vision_recognize():
    """工具返回 image_paths 时要真的调用 vision.recognize（流式可见），结果回给主模型。"""
    cx = _main()
    import cortexia_llm_ops as ops

    root = Path(tempfile.mkdtemp())
    img = _image(root)
    seen = {"ops": 0, "prompts": []}

    def fake_llm(cfg_, system_prompt, messages, tools, requires_vision=False, **kwargs):
        return "已看图。", [], ""

    queue = [
        ("", [{"id": "t1", "name": "pcb_visualize", "input": {}}], ""),
        ("看完了", [], ""),
    ]

    def fake_tools(cfg_, system_prompt, messages, tools, requires_vision=False, **kwargs):
        seen["prompts"].append(messages)
        return queue.pop(0)

    def fake_execute(name, tool_input):
        return {"ok": True, "image_paths": [str(img)], "problems": []}

    orig_tools = cx.call_llm_with_tools
    orig_enabled = ops.enabled
    orig_cfg = ops.operation_configured
    orig_call = ops.call_operation
    cx.call_llm_with_tools = fake_tools
    ops.enabled = lambda: True
    ops.operation_configured = lambda key, cfg=None: key == "vision.recognize"
    ops.call_operation = lambda key, system, user, requires_vision=False: (
        seen.__setitem__("ops", seen["ops"] + 1) or "识别到 PCB 标注：C2 与 J2 重叠")

    try:
        text, trace = cx.run_tool_loop(
            {}, "system", "看一下板图", [{"name": "pcb_visualize"}],
            fake_execute, max_steps=5,
        )
    finally:
        cx.call_llm_with_tools = orig_tools
        ops.enabled = orig_enabled
        ops.operation_configured = orig_cfg
        ops.call_operation = orig_call

    assert seen["ops"] == 1, seen
    assert len(seen["prompts"]) >= 2
    last_msgs = seen["prompts"][1]
    injected = [m for m in last_msgs if m.get("role") == "user" and "图片识别结果" in str(m.get("content"))]
    assert injected, last_msgs
    assert "C2 与 J2 重叠" in str(injected[0]["content"])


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
