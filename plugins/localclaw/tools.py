"""localclaw 插件入口：把 LocalClawCore 的设备控制原语暴露成工具。

权限由框架层按 plugin.json 的 risk 声明统一执行，这里不调 permission.check。

动作类工具（click/type/press/scroll）默认在动作后截屏，把截图路径返回给模型，
让模型能"看到"操作结果，形成 看→动→看 的闭环。
"""

from __future__ import annotations

import io
import time
from contextlib import redirect_stdout
from pathlib import Path

_core = None


def _get_core(ctx):
    global _core
    if _core is None:
        from cortexia_localclaw.core import LocalClawCore

        _core = LocalClawCore(Path(ctx.vault_dir))
    return _core


def _check_abort() -> None:
    """动作执行前检查 Esc 中断。"""
    import cortexia_abort

    cortexia_abort.check()


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def _screenshot_after(ctx, core) -> dict:
    """动作后截屏，返回实际图片路径。截屏失败不影响动作结果。"""
    try:
        img = core.screenshot()
    except Exception:
        return {}
    if img is None:
        return {}
    path = core.last_screenshot_path
    return {
        "screenshot": str(path) if path else "",
        "screen_size": [img.width, img.height],
    }


def _screen_image(core):
    try:
        return core.screenshot()
    except Exception:
        return None


def _guard_window(window: str, for_read: bool) -> tuple:
    """解析窗口并检查黑名单。返回 (WindowInfo, 错误信息)。"""
    import cortexia_windows
    from cortexia_localclaw.window_guard import blocked_reason

    win = cortexia_windows.find_window(window)
    if win is None:
        return None, f"找不到窗口: {window}"
    reason = blocked_reason(win.title, win.process, for_read=for_read)
    if reason:
        action = "截取" if for_read else "操作"
        return None, f"窗口「{win.title}」在黑名单中（{reason}），拒绝{action}"
    return win, None


def _verify_after(args: dict, window: str = "") -> dict:
    """动作成功后按 expect 验证界面是否达成预期。"""
    expect = str(args.get("expect") or "").strip()
    if not expect:
        return {}
    import cortexia_perception as perception

    try:
        timeout = float(args.get("verify_timeout") or 3)
    except (TypeError, ValueError):
        timeout = 3.0
    try:
        result = perception.verify(
            expect, window=window or None, timeout=timeout,
            language=str(args.get("language") or ""),
            node_id=str(args.get("node_id") or ""),
            visual_only=bool(args.get("visual_only", False)),
        )
    except Exception as exc:
        return {"expect": expect, "verified": None, "verify_error": str(exc)}
    return {
        "expect": expect,
        "verified": result.get("achieved"),
        "verify_method": result.get("method"),
        "evidence": result.get("evidence"),
    }


# 会驱动桌面（移动鼠标/键盘/切窗口/跑脚本或 mission）的工具。执行期间标记为
# 桌面自动化，让 Esc 不受"前台必须是 Cortexia 窗口"的限制。
_AUTOMATION_TOOLS = {
    "claw_mission", "claw_mission_resume", "claw_script",
    "claw_browser_navigate", "claw_uia_action", "claw_click", "claw_double_click",
    "claw_type", "claw_press", "claw_scroll", "claw_hotkey", "claw_drag",
    "claw_paste", "claw_click_element", "claw_activate_window", "claw_launch",
}


def _attach_meta(result: dict, tool_name: str) -> dict:
    """统一 v2 封套：动作结果带 self verify 证据，截图进 artifacts，错误码补齐。"""
    import cortexia_tool_runtime as tool_runtime

    if not isinstance(result, dict):
        return {"ok": False, "error": f"{tool_name} 返回格式异常", "error_code": "INTERNAL"}
    if result.get("ok"):
        evidence: list[dict] = []
        artifacts: list[dict] = []
        shot = str(result.get("screenshot") or "").strip()
        if shot:
            artifacts.append({"kind": "image", "path": shot})
        if result.get("expect"):
            verified = result.get("verified")
            item = {
                "kind": "verify", "ok": bool(verified),
                "method": str(result.get("verify_method") or ""),
                "expect": str(result.get("expect") or ""),
            }
            if result.get("verify_error"):
                item["error"] = str(result["verify_error"])
            elif result.get("evidence"):
                item["detail"] = result.get("evidence")
            evidence.append(item)
            if verified:
                result[tool_runtime.META_KEY] = tool_runtime.make_meta(
                    status="success", summary=f"{tool_name} 完成并验证通过",
                    evidence=evidence, artifacts=artifacts)
            else:
                result["ok"] = False
                result["error_code"] = "VERIFY_FAILED"
                result["error"] = (
                    f"动作已执行，但未能验证预期「{result.get('expect')}」"
                    + (f"：{result.get('verify_error')}" if result.get("verify_error") else "")
                )
                result[tool_runtime.META_KEY] = tool_runtime.make_meta(
                    status="partial", summary=result["error"][:200],
                    evidence=evidence, artifacts=artifacts)
        else:
            evidence.append({
                "kind": "self", "ok": True, "tool": tool_name,
                "via": "screenshot" if shot else "self",
            })
            result[tool_runtime.META_KEY] = tool_runtime.make_meta(
                status="success", summary=f"{tool_name} 完成",
                evidence=evidence, artifacts=artifacts)
    else:
        code = str(result.get("error_code") or "").strip()
        if not code:
            code = tool_runtime.infer_error_code(result.get("error")) or "INTERNAL"
        result["error_code"] = code
        result[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status="timeout" if code == "TIMEOUT" else "failed",
            summary=str(result.get("error") or f"{tool_name} 失败")[:200],
            evidence=[{"kind": "self", "ok": False, "tool": tool_name,
                       "error_code": code}],
            error={"category": tool_runtime.error_info(code)["category"],
                   "retryable": tool_runtime.error_info(code)["retryable"],
                   "reason": str(result.get("error") or "")[:500]})
    return result


def execute(tool_name: str, args: dict, ctx) -> dict:
    from cortexia_localclaw.window_guard import WindowBlocked

    args = args or {}
    try:
        if tool_name in _AUTOMATION_TOOLS:
            import cortexia_abort

            with cortexia_abort.automation():
                result = _execute(tool_name, args, ctx)
        else:
            result = _execute(tool_name, args, ctx)
    except WindowBlocked as exc:
        return _attach_meta(
            {"ok": False, "error": str(exc), "error_code": "DENIED"}, tool_name)
    if isinstance(result, dict) and result.get("ok") and args.get("expect"):
        result.update(_verify_after(args, str(args.get("window") or "")))
    return _attach_meta(result, tool_name)


def _execute(tool_name: str, args: dict, ctx) -> dict:
    args = args or {}

    if tool_name == "claw_info":
        core = _get_core(ctx)
        try:
            import cortexia_ocr
            ocr_ok = cortexia_ocr.available()
        except Exception:
            ocr_ok = False
        try:
            import cortexia_uia
            uia_ok = cortexia_uia.available()
        except Exception:
            uia_ok = False
        return _ok(backend=core.backend, log_dir=str(core.log_dir),
                   ocr=ocr_ok, uia=uia_ok)

    if tool_name == "claw_mission":
        _check_abort()
        import cortexia_desktop_mission as mission

        goal = str(args.get("goal") or "").strip()
        if not goal:
            return _fail("goal 不能为空")
        try:
            max_steps = int(args.get("max_steps") or 12)
            max_seconds = float(args.get("max_seconds") or 120)
        except (TypeError, ValueError):
            max_steps, max_seconds = 12, 120.0
        result = mission.run(
            goal,
            success_criteria=str(args.get("success_criteria") or ""),
            window=str(args.get("window") or ""),
            max_steps=max_steps,
            max_seconds=max_seconds,
            allow_irreversible=bool(args.get("allow_irreversible", False)),
        )
        return _ok(**result)

    if tool_name == "claw_mission_resume":
        _check_abort()
        import cortexia_desktop_mission as mission

        mission_id = str(args.get("mission_id") or "").strip()
        if not mission_id:
            return _fail("mission_id 不能为空")
        try:
            extra_steps = int(args.get("extra_steps") or 6)
            extra_seconds = float(args.get("extra_seconds") or 60)
        except (TypeError, ValueError):
            extra_steps, extra_seconds = 6, 60.0
        return _ok(**mission.resume(mission_id, extra_steps, extra_seconds))

    if tool_name == "claw_mission_list":
        import cortexia_desktop_mission as mission

        try:
            limit = int(args.get("limit") or 10)
        except (TypeError, ValueError):
            limit = 10
        items = mission.list_missions(limit)
        return _ok(count=len(items), missions=items)

    if tool_name == "claw_ground":
        import cortexia_perception as perception

        if not perception.vision_available():
            return _fail("没有可用的视觉模型，先在设置页配置图片识别")
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return _fail("goal 不能为空")
        window = str(args.get("window") or "").strip()
        result = perception.ground(goal, window or None)
        if result.get("error"):
            return _fail(result["error"])
        return _ok(**result)

    if tool_name == "claw_verify":
        import cortexia_perception as perception

        expect = str(args.get("expect") or "").strip()
        if not expect:
            return _fail("expect 不能为空")
        window = str(args.get("window") or "").strip()
        try:
            timeout = float(args.get("timeout") or 3)
        except (TypeError, ValueError):
            timeout = 3.0
        result = perception.verify(
            expect, window=window or None, timeout=timeout,
            use_vlm=bool(args.get("use_vlm", True)),
            language=str(args.get("language") or ""),
            visual_only=bool(args.get("visual_only", False)),
        )
        return _ok(**result)

    if tool_name == "claw_look":
        import cortexia_perception as perception

        window = str(args.get("window") or "").strip()
        result = perception.look(
            window or None,
            question=str(args.get("question") or ""),
            deep=bool(args.get("deep", False)),
        )
        if result.get("error"):
            return _fail(result["error"])
        return _ok(**result)

    if tool_name == "claw_app_read":
        import cortexia_desktop_apps as apps

        window = str(args.get("window") or "").strip()
        result = apps.read(window or None)
        if result.get("error"):
            return _fail(result["error"])
        return _ok(**result)

    if tool_name == "claw_browser_navigate":
        _check_abort()
        import cortexia_desktop_apps as apps

        target = str(args.get("target") or "").strip()
        if not target:
            return _fail("target 不能为空")
        window = str(args.get("window") or "").strip()
        result = apps.navigate(window or None, target)
        if not result.get("ok"):
            return _fail(result.get("error") or "导航失败")
        return _ok(**result, **_screenshot_after(ctx, _get_core(ctx)))

    if tool_name == "claw_observe":
        import cortexia_perception as perception

        window = str(args.get("window") or "").strip()
        mode = str(args.get("mode") or "auto").strip().lower() or "auto"
        try:
            max_nodes = int(args.get("max_nodes") or 200)
        except (TypeError, ValueError):
            max_nodes = 200
        result = perception.observe(
            window=window or None,
            goal=str(args.get("goal") or ""),
            mode=mode,
            interactive_only=bool(args.get("interactive_only", True)),
            max_nodes=max_nodes,
            language=str(args.get("language") or ""),
        )
        if result.get("error"):
            return _fail(result["error"])
        return _ok(count=len(result.get("elements") or []), **result)

    if tool_name == "claw_uia_tree":
        import cortexia_uia

        if not cortexia_uia.available():
            return _fail("UIA 不可用，需要 pip install uiautomation")
        window = str(args.get("window") or "").strip()
        try:
            max_depth = int(args.get("max_depth") or 8)
            max_nodes = int(args.get("max_nodes") or 300)
        except (TypeError, ValueError):
            max_depth, max_nodes = 8, 300
        tree = cortexia_uia.refresh(
            window or None,
            interactive_only=bool(args.get("interactive_only", True)),
            max_depth=max_depth, max_nodes=max_nodes,
        )
        if tree.get("error"):
            return _fail(tree["error"])
        return _ok(**tree)

    if tool_name == "claw_uia_find":
        import cortexia_uia

        if not cortexia_uia.available():
            return _fail("UIA 不可用，需要 pip install uiautomation")
        window = str(args.get("window") or "").strip()
        result = cortexia_uia.find(
            window=window or None,
            text=str(args.get("text") or ""),
            kind=str(args.get("kind") or ""),
            automation_id=str(args.get("automation_id") or ""),
            exact=bool(args.get("exact", False)),
            interactive_only=bool(args.get("interactive_only", True)),
        )
        if result.get("error"):
            return _fail(result["error"])
        return _ok(**result)

    if tool_name == "claw_uia_action":
        _check_abort()
        import cortexia_uia

        if not cortexia_uia.available():
            return _fail("UIA 不可用，需要 pip install uiautomation")
        node_id = str(args.get("node_id") or "").strip()
        action = str(args.get("action") or "").strip().lower()
        if not node_id or not action:
            return _fail("node_id 和 action 不能为空")
        result = cortexia_uia.act(node_id, action, args.get("value"))
        if not result.get("ok"):
            return _fail(result.get("error") or f"{action} 失败")
        payload = _ok(**result)
        payload.update(_screenshot_after(ctx, _get_core(ctx)))
        return payload

    if tool_name == "claw_host_status":
        import cortexia_host

        return _ok(**cortexia_host.snapshot())

    if tool_name == "claw_screenshot":
        core = _get_core(ctx)
        img = core.screenshot()
        if img is None:
            return _fail("截屏失败，检查是否有可用的图形后端")
        path = core.last_screenshot_path
        return _ok(width=img.width, height=img.height,
                   path=str(path) if path else "",
                   log_dir=str(core.log_dir))

    if tool_name == "claw_click":
        _check_abort()
        core = _get_core(ctx)
        x, y = int(args.get("x", 0)), int(args.get("y", 0))
        button = str(args.get("button") or "left")
        if button not in ("left", "right", "middle"):
            return _fail(f"不支持的鼠标键: {button}")
        if not core.click(x, y, button=button):
            return _fail(f"点击 ({x}, {y}) 失败，后端 {core.backend}")
        return _ok(x=x, y=y, button=button, **_screenshot_after(ctx, core))

    if tool_name == "claw_double_click":
        _check_abort()
        core = _get_core(ctx)
        x, y = int(args.get("x", 0)), int(args.get("y", 0))
        if not core.double_click(x, y):
            return _fail(f"双击 ({x}, {y}) 失败，后端 {core.backend}")
        return _ok(x=x, y=y, **_screenshot_after(ctx, core))

    if tool_name == "claw_type":
        _check_abort()
        core = _get_core(ctx)
        text = str(args.get("text") or "")
        if not text:
            return _fail("text 不能为空")
        try:
            interval = float(args.get("interval", 0.01))
        except (TypeError, ValueError):
            interval = 0.01
        if not core.type(text, interval=interval):
            return _fail(f"键入失败，后端 {core.backend}")
        return _ok(length=len(text), **_screenshot_after(ctx, core))

    if tool_name == "claw_press":
        _check_abort()
        core = _get_core(ctx)
        key = str(args.get("key") or "").strip()
        if not key:
            return _fail("key 不能为空")
        if not core.press(key):
            return _fail(f"按键 '{key}' 失败，可能不支持或后端不可用")
        return _ok(key=key, **_screenshot_after(ctx, core))

    if tool_name == "claw_scroll":
        _check_abort()
        core = _get_core(ctx)
        direction = str(args.get("direction") or "down")
        if direction not in ("up", "down"):
            return _fail(f"不支持的滚动方向: {direction}")
        try:
            amount = int(args.get("amount", 3))
        except (TypeError, ValueError):
            amount = 3
        if not core.scroll(direction=direction, amount=amount):
            return _fail("滚动失败")
        return _ok(direction=direction, amount=amount, **_screenshot_after(ctx, core))

    if tool_name == "claw_hotkey":
        _check_abort()
        core = _get_core(ctx)
        keys = args.get("keys")
        if isinstance(keys, str):
            keys = [part for part in keys.replace("+", " ").split() if part]
        if not isinstance(keys, list) or not keys:
            return _fail("keys 必须是非空数组，如 [\"ctrl\", \"s\"]")
        if not core.hotkey([str(k) for k in keys]):
            return _fail(f"组合键发送失败: {keys}")
        return _ok(keys=keys, **_screenshot_after(ctx, core))

    if tool_name == "claw_drag":
        _check_abort()
        core = _get_core(ctx)
        try:
            x1, y1 = int(args.get("x1")), int(args.get("y1"))
            x2, y2 = int(args.get("x2")), int(args.get("y2"))
        except (TypeError, ValueError):
            return _fail("拖拽需要整数坐标 x1 / y1 / x2 / y2")
        try:
            duration = float(args.get("duration", 0.3))
        except (TypeError, ValueError):
            duration = 0.3
        button = str(args.get("button") or "left")
        if button not in ("left", "right", "middle"):
            return _fail(f"不支持的鼠标键: {button}")
        if not core.drag(x1, y1, x2, y2, duration=duration, button=button):
            return _fail(f"拖拽 ({x1}, {y1}) → ({x2}, {y2}) 失败")
        return _ok(x1=x1, y1=y1, x2=x2, y2=y2, **_screenshot_after(ctx, core))

    if tool_name == "claw_clipboard_get":
        from cortexia_localclaw.core import clipboard_get
        from cortexia_localclaw.window_guard import guard_foreground

        guard_foreground()
        text = clipboard_get()
        return _ok(text=text, length=len(text))

    if tool_name == "claw_clipboard_set":
        from cortexia_localclaw.core import clipboard_set

        text = str(args.get("text") or "")
        if not text:
            return _fail("text 不能为空")
        if not clipboard_set(text):
            return _fail("写剪贴板失败")
        return _ok(length=len(text))

    if tool_name == "claw_paste":
        _check_abort()
        core = _get_core(ctx)
        text = args.get("text")
        if text is None or str(text) == "":
            if not core.hotkey(["ctrl", "v"]):
                return _fail("粘贴失败")
            return _ok(pasted="clipboard", **_screenshot_after(ctx, core))
        text = str(text)
        if not core.paste_text(text):
            return _fail("粘贴失败")
        return _ok(pasted=text, length=len(text), **_screenshot_after(ctx, core))

    if tool_name == "claw_find":
        core = _get_core(ctx)
        template = str(args.get("template_path") or "").strip()
        if not template:
            return _fail("template_path 不能为空")
        try:
            confidence = float(args.get("confidence", 0.8))
        except (TypeError, ValueError):
            confidence = 0.8
        point = core.find(template, confidence=confidence)
        if point is None:
            return _ok(found=False, x=None, y=None)
        return _ok(found=True, x=point[0], y=point[1])

    if tool_name == "claw_find_text":
        import cortexia_ocr

        if not cortexia_ocr.available():
            return _fail("OCR 不可用，需要 pip install winsdk")
        core = _get_core(ctx)
        img = _screen_image(core)
        if img is None:
            return _fail("截屏失败，无法做 OCR")
        needle = str(args.get("text") or "").strip()
        if not needle:
            return _fail("text 不能为空")
        language = str(args.get("language") or "")
        word = cortexia_ocr.find_text(img, needle, language)
        if word is None:
            return _ok(found=False, text=needle)
        cx, cy = word.center
        return _ok(found=True, text=word.text, x=cx, y=cy,
                   box=[word.x, word.y, word.width, word.height])

    if tool_name == "claw_read_screen":
        import cortexia_ocr

        if not cortexia_ocr.available():
            return _fail("OCR 不可用，需要 pip install winsdk")
        core = _get_core(ctx)
        img = _screen_image(core)
        if img is None:
            return _fail("截屏失败，无法做 OCR")
        language = str(args.get("language") or "")
        text = cortexia_ocr.dump_text(img, language)
        return _ok(text=text, lines=len(text.splitlines()) if text else 0)

    if tool_name == "claw_see":
        import cortexia_perception as perception

        window = str(args.get("window") or "").strip()
        language = str(args.get("language") or "")
        source = str(args.get("source") or "auto").strip().lower() or "auto"
        result = perception.observe(
            window=window or None, mode=source,
            interactive_only=True, language=language,
        )
        if result.get("error"):
            return _fail(result["error"])
        return _ok(
            source=result.get("source"),
            count=len(result.get("elements") or []),
            elements=result.get("elements") or [],
            summary=result.get("summary"),
            screenshot=result.get("screenshot"),
            window=result.get("window"),
        )

    if tool_name == "claw_describe_window":
        import cortexia_ocr
        import cortexia_vision
        import cortexia_windows

        window = str(args.get("window") or "").strip()
        language = str(args.get("language") or "")

        if window:
            target, err = _guard_window(window, for_read=True)
            if err:
                return _fail(err)
        else:
            target = cortexia_windows.active_window()
            if target is None:
                return _fail("没有前台窗口")
            from cortexia_localclaw.window_guard import blocked_reason

            reason = blocked_reason(target.title, target.process, for_read=True)
            if reason:
                return _fail(f"前台窗口「{target.title}」在黑名单中（{reason}），拒绝截取")

        img, win = cortexia_windows.capture_window(target.title)
        if img is None:
            return _fail(f"找不到窗口或截图失败: {target.title}")

        ocr_ok = cortexia_ocr.available()
        elements = []
        summary = "OCR 不可用，只返回窗口信息"
        if ocr_ok:
            try:
                elements = cortexia_vision.analyze(img, language)
                summary = cortexia_vision.describe(img, language, elements)
            except Exception as exc:
                summary = f"界面识别失败: {type(exc).__name__}: {exc}"

        # 窗口内坐标转屏幕坐标，模型可以直接拿去点击
        for element in elements:
            element.x += win.x
            element.y += win.y

        core = _get_core(ctx)
        saved = ""
        try:
            path = Path(core.log_dir) / f"describe_{int(time.time())}.png"
            img.save(path)
            saved = str(path)
        except Exception:
            pass

        fg = cortexia_windows.active_window()
        return _ok(
            window={
                "title": win.title,
                "process": win.process,
                "x": win.x,
                "y": win.y,
                "width": win.width,
                "height": win.height,
                "foreground": bool(fg and fg.handle == win.handle),
            },
            elements=[e.to_dict() for e in elements],
            summary=summary,
            screenshot=saved,
            ocr=ocr_ok,
        )

    if tool_name == "claw_capture":
        import cortexia_windows

        window = str(args.get("window") or "").strip()
        if not window:
            return _fail("window 不能为空")
        win, err = _guard_window(window, for_read=True)
        if err:
            return _fail(err)
        img, win = cortexia_windows.capture_window(win.title)
        if img is None:
            return _fail(f"找不到窗口或截图失败: {window}")
        core = _get_core(ctx)
        try:
            from pathlib import Path as _P
            import time as _t

            name = f"capture_{int(_t.time())}.png"
            path = _P(core.log_dir) / name
            img.save(path)
            saved = str(path)
        except Exception:
            saved = ""
        return _ok(window=win.title, x=win.x, y=win.y,
                   width=img.width, height=img.height, path=saved)

    if tool_name == "claw_click_element":
        _check_abort()
        import cortexia_uia
        from cortexia_localclaw.window_guard import WindowBlocked

        text = str(args.get("text") or "").strip()
        if not text:
            return _fail("text 不能为空")
        kind = str(args.get("kind") or "").strip().lower()
        window = str(args.get("window") or "").strip()
        source = str(args.get("source") or "auto").strip().lower() or "auto"
        core = _get_core(ctx)

        if source in ("auto", "uia") and cortexia_uia.available():
            kind_map = {
                "button": "Button", "input": "Edit", "nav": "",
                "text": "Text", "title": "", "icon": "",
            }
            kind_uia = kind_map.get(kind, kind.title() if kind else "")
            found = cortexia_uia.find(
                window=window or None, text=text, kind=kind_uia,
                interactive_only=True,
            )
            if found.get("found"):
                node = found["node"]
                for action in ("invoke", "select", "toggle", "click"):
                    if action not in node.get("actions", []):
                        continue
                    try:
                        acted = cortexia_uia.act(node["node_id"], action)
                    except WindowBlocked as exc:
                        return _fail(str(exc))
                    if acted.get("ok"):
                        return _ok(
                            found=True, source="uia", action=action,
                            text=node.get("text"), kind=node.get("kind"),
                            node_id=node["node_id"],
                            x=node.get("x", 0) + node.get("width", 0) // 2,
                            y=node.get("y", 0) + node.get("height", 0) // 2,
                            **_screenshot_after(ctx, core),
                        )
                # 控件有名字但没有可执行 pattern，退回坐标点击
                tx = node.get("x", 0) + node.get("width", 0) // 2
                ty = node.get("y", 0) + node.get("height", 0) // 2
                if tx and ty and core.click(tx, ty):
                    return _ok(
                        found=True, source="uia", action="coordinate",
                        text=node.get("text"), kind=node.get("kind"),
                        x=tx, y=ty, **_screenshot_after(ctx, core),
                    )

        import cortexia_perception as perception

        observed = perception.observe(window=window or None, mode="ocr")
        if observed.get("error"):
            return _fail(observed["error"])
        needle = text.lower()
        candidates = [
            el for el in observed.get("elements", [])
            if kind in ("", el.get("kind", "")) and needle in str(el.get("text", "")).lower()
        ]
        if not candidates:
            return _ok(found=False, source="ocr", text=text)
        # 优先精确匹配，其次第一个包含匹配
        element = next(
            (el for el in candidates if str(el.get("text", "")).lower() == needle),
            candidates[0],
        )
        tx = element.get("center_x")
        ty = element.get("center_y")
        if tx is None or ty is None:
            tx = element["x"] + element.get("width", 0) // 2
            ty = element["y"] + element.get("height", 0) // 2
        if not core.click(int(tx), int(ty)):
            return _fail(f"点击 ({tx}, {ty}) 失败")
        return _ok(found=True, source="ocr", text=element.get("text"),
                   kind=element.get("kind"), x=int(tx), y=int(ty),
                   **_screenshot_after(ctx, core))

    if tool_name == "claw_window_list":
        import cortexia_windows
        from cortexia_localclaw.window_guard import filter_windows

        windows, hidden = filter_windows(cortexia_windows.list_windows())
        payload = _ok(count=len(windows),
                      windows=[w.to_dict() for w in windows])
        if hidden:
            payload["hidden_blacklisted"] = hidden
        return payload

    if tool_name == "claw_active_window":
        import cortexia_windows
        from cortexia_localclaw.window_guard import blocked_reason

        win = cortexia_windows.active_window()
        if win is None:
            return _ok(window=None)
        reason = blocked_reason(win.title, win.process, for_read=True)
        if reason:
            return _ok(window=None, blocked=reason)
        return _ok(window=win.to_dict())

    if tool_name == "claw_activate_window":
        _check_abort()
        import cortexia_windows

        title = str(args.get("title") or "").strip()
        if not title:
            return _fail("title 不能为空")
        win = cortexia_windows.activate_window(title)
        if win is None:
            return _ok(found=False, title=title)
        return _ok(found=True, title=win.title, x=win.x, y=win.y,
                   width=win.width, height=win.height)

    if tool_name == "claw_launch":
        _check_abort()
        import cortexia_windows

        target = str(args.get("target") or "").strip()
        if not target:
            return _fail("target 不能为空")
        if not cortexia_windows.launch_program(target):
            return _fail(f"启动失败: {target}")
        return _ok(target=target)

    if tool_name == "claw_wait_for":
        import cortexia_ocr

        if not cortexia_ocr.available():
            return _fail("OCR 不可用，需要 pip install winsdk")
        core = _get_core(ctx)
        needle = str(args.get("text") or "").strip()
        if not needle:
            return _fail("text 不能为空")
        try:
            timeout = max(0.5, float(args.get("timeout", 10)))
        except (TypeError, ValueError):
            timeout = 10.0
        try:
            interval = max(0.1, float(args.get("interval", 0.5)))
        except (TypeError, ValueError):
            interval = 0.5
        language = str(args.get("language") or "")

        deadline = time.time() + timeout
        attempts = 0
        while time.time() < deadline:
            attempts += 1
            img = _screen_image(core)
            if img is not None:
                word = cortexia_ocr.find_text(img, needle, language)
                if word is not None:
                    cx, cy = word.center
                    return _ok(found=True, text=word.text, x=cx, y=cy, attempts=attempts)
            time.sleep(interval)
        return _ok(found=False, text=needle, attempts=attempts)

    if tool_name == "claw_script":
        return _run_script(ctx, str(args.get("code") or ""))

    if tool_name == "claw_wait":
        core = _get_core(ctx)
        try:
            seconds = max(0.0, float(args.get("seconds", 0)))
        except (TypeError, ValueError):
            return _fail("seconds 必须是数字")
        core.wait(seconds)
        return _ok(seconds=seconds)

    if tool_name == "claw_workflow_list":
        import cortexia_workflows as wf

        items = wf.list_workflows()
        return _ok(count=len(items), workflows=[
            {"name": w.name, "description": w.description, "params": w.params}
            for w in items.values()
        ])

    if tool_name == "claw_workflow_get":
        import cortexia_workflows as wf

        name = str(args.get("name") or "").strip()
        if not name:
            return _fail("name 不能为空")
        workflow = wf.get_workflow(name)
        if workflow is None:
            return _fail(f"工作流不存在: {name}")
        params = args.get("params") or {}
        if not isinstance(params, dict):
            return _fail("params 必须是对象")
        rendered = wf.render_instructions(
            workflow, {str(k): str(v) for k, v in params.items()}
        )
        return _ok(
            name=workflow.name,
            description=workflow.description,
            instructions=rendered,
        )

    if tool_name == "claw_workflow_save":
        import cortexia_workflows as wf

        try:
            saved = wf.save_workflow({
                "name": args.get("name"),
                "description": args.get("description"),
                "params": args.get("params") or [],
                "instructions": args.get("instructions"),
            })
        except wf.WorkflowError as exc:
            return _fail(str(exc))
        return _ok(name=saved.name, path=str(saved.path))

    if tool_name == "claw_workflow_delete":
        import cortexia_workflows as wf

        name = str(args.get("name") or "").strip()
        if not name:
            return _fail("name 不能为空")
        if not wf.delete_workflow(name):
            return _fail(f"删除失败或不存在: {name}")
        return _ok(name=name)

    return _fail(f"localclaw 不认识工具: {tool_name}")


def _run_script(ctx, code: str) -> dict:
    """执行用户脚本。可用 core / ocr / time。捕获 stdout 和 result 变量。"""
    if not code.strip():
        return _fail("code 不能为空")

    session_id = str(getattr(ctx, "session_id", "") or "")
    if session_id.startswith("wecom_"):
        return _fail("远程会话不允许执行脚本（claw_script），请改用具体动作工具")

    import cortexia_abort
    import cortexia_ocr
    import cortexia_windows

    real_core = _get_core(ctx)

    class _AbortAwareCore:
        """每次调用前检查 Esc，脚本里的循环也能被中断。"""

        def __getattr__(self, name):
            attr = getattr(real_core, name)
            if not callable(attr):
                return attr

            def _wrapped(*a, **kw):
                cortexia_abort.check()
                return attr(*a, **kw)

            return _wrapped

    core = _AbortAwareCore()
    namespace = {
        "core": core,
        "ocr": cortexia_ocr,
        "windows": cortexia_windows,
        "time": time,
        "screenshot": lambda: _screen_image(real_core),
        "result": None,
    }

    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            exec(compile(code, "<claw_script>", "exec"), namespace)
    except cortexia_abort.Aborted as exc:
        return {"ok": False, "aborted": True, "error": str(exc), "output": buf.getvalue()[-2000:]}
    except Exception as exc:
        return _fail(f"脚本执行失败: {type(exc).__name__}: {exc}\n输出:\n{buf.getvalue()}")

    return {
        "ok": True,
        "result": namespace.get("result"),
        "output": buf.getvalue()[-4000:],
    }
