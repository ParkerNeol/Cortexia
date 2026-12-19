"""cortexia_uia — Windows UI Automation 适配层

给桌面控制提供"结构化感知与动作"：枚举控件树、按名字/类型找控件、
调用 Invoke / SetValue / Toggle / Select / Expand 等语义动作。

依赖可选的 uiautomation 包。没装时 available() 返回 False，
调用方退回 OCR + 坐标路径，不影响其他功能。

节点标识 node_id 格式：uia:<窗口句柄>:<子节点索引路径>，例如 uia:197366:0/3/2。
每次动作都按路径重新解析，避免控件对象失效。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Optional

import cortexia_windows
from cortexia_localclaw.window_guard import blocked_reason

_INTERACTIVE_KINDS = {
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem",
    "MenuItem", "RadioButton", "Slider", "Spinner", "SplitButton",
    "TabItem", "TreeItem", "ScrollBar", "Thumb", "DataItem",
}

_KIND_ACTIONS = {
    "Button": ["invoke", "focus"],
    "CheckBox": ["toggle", "focus"],
    "RadioButton": ["select", "focus"],
    "ComboBox": ["expand", "focus"],
    "Edit": ["focus"],
    "Hyperlink": ["invoke", "focus"],
    "ListItem": ["select", "focus"],
    "MenuItem": ["invoke", "focus"],
    "TabItem": ["select", "focus"],
    "TreeItem": ["expand", "select", "focus"],
    "Slider": ["focus"],
}

_thread_state = threading.local()


class UiaError(RuntimeError):
    """UIA 操作失败。"""


def available() -> bool:
    try:
        import uiautomation  # noqa: F401
        return True
    except Exception:
        return False


def _uia():
    import uiautomation

    if not getattr(_thread_state, "initialized", False):
        try:
            uiautomation.InitializeUIAutomationInCurrentThread()
        except Exception:
            pass
        _thread_state.initialized = True
    return uiautomation


def _kind(control) -> str:
    raw = str(getattr(control, "ControlTypeName", "") or "")
    return raw[:-7] if raw.endswith("Control") else raw


def _rect(control) -> tuple[int, int, int, int]:
    try:
        rect = control.BoundingRectangle
        return int(rect.left), int(rect.top), int(rect.width()), int(rect.height())
    except Exception:
        return 0, 0, 0, 0


def _value(control) -> str:
    uia = _uia()
    try:
        pattern = control.GetPattern(uia.PatternId.ValuePattern)
        if pattern is not None:
            return str(pattern.Value or "")
    except Exception:
        pass
    try:
        pattern = control.GetPattern(uia.PatternId.RangeValuePattern)
        if pattern is not None:
            return str(pattern.Value)
    except Exception:
        pass
    # Word 正文、浏览器页面等用 TextPattern，没有 ValuePattern
    try:
        pattern = control.GetPattern(uia.PatternId.TextPattern)
        if pattern is not None:
            return str(pattern.DocumentRange.GetText(4000) or "")
    except Exception:
        pass
    return ""


def _state(control, kind: str) -> dict:
    uia = _uia()
    state: dict[str, Any] = {}
    try:
        state["enabled"] = bool(control.IsEnabled)
    except Exception:
        pass
    try:
        state["offscreen"] = bool(control.IsOffscreen)
    except Exception:
        pass
    try:
        state["focused"] = bool(control.HasKeyboardFocus)
    except Exception:
        pass
    if kind in ("CheckBox", "RadioButton"):
        try:
            pattern = control.GetPattern(uia.PatternId.TogglePattern)
            if pattern is not None:
                state["toggled"] = int(pattern.ToggleState)
        except Exception:
            pass
    if kind in ("ListItem", "TabItem", "TreeItem"):
        try:
            pattern = control.GetPattern(uia.PatternId.SelectionItemPattern)
            if pattern is not None:
                state["selected"] = bool(pattern.IsSelected)
        except Exception:
            pass
    if kind in ("Edit", "Document", "DataItem", "Text", "ComboBox") \
            and not _is_password(control):
        value = _value(control)
        if value:
            state["value"] = value
    return state


def _is_password(control) -> bool:
    try:
        return bool(control.IsPassword)
    except Exception:
        return False


def _actions(control, kind: str) -> list[str]:
    uia = _uia()
    actions: list[str] = list(_KIND_ACTIONS.get(kind, []))
    checks = (
        ("invoke", uia.PatternId.InvokePattern),
        ("set_value", uia.PatternId.ValuePattern),
        ("set_value", uia.PatternId.RangeValuePattern),
        ("toggle", uia.PatternId.TogglePattern),
        ("select", uia.PatternId.SelectionItemPattern),
        ("expand", uia.PatternId.ExpandCollapsePattern),
        ("scroll", uia.PatternId.ScrollPattern),
    )
    for name, pattern_id in checks:
        try:
            if control.GetPattern(pattern_id) is not None and name not in actions:
                actions.append(name)
        except Exception:
            continue
    if "focus" not in actions:
        actions.append("focus")
    return actions


def _window_by_handle(hwnd: int):
    for win in cortexia_windows.list_windows():
        if win.handle == hwnd:
            return win
    # 浏览器渲染控件等子窗口不在顶层列表里，上溯到顶层再判断黑名单
    return cortexia_windows.window_info(hwnd, root=True)


def _guard(hwnd: int) -> None:
    win = _window_by_handle(hwnd)
    if win is None:
        raise UiaError(f"窗口句柄已失效: {hwnd}")
    reason = blocked_reason(win.title, win.process)
    if reason:
        from cortexia_localclaw.window_guard import WindowBlocked

        raise WindowBlocked(f"窗口「{win.title}」在黑名单中（{reason}），已阻止操作")


def _root(window=None):
    """按窗口标题或句柄拿到 UIA 根控件。"""
    if window is None:
        win = cortexia_windows.active_window()
    elif isinstance(window, int):
        win = _window_by_handle(window)
    else:
        win = cortexia_windows.find_window(str(window))
    if win is None:
        return None, None
    uia = _uia()
    try:
        root = uia.ControlFromHandle(win.handle)
    except Exception:
        root = None
    return root, win


@dataclass
class _NodeRef:
    control: Any
    kind: str
    node_id: str
    path: tuple[int, ...] = field(default_factory=tuple)


def _walk(root, hwnd: int, interactive_only: bool, max_depth: int,
          max_nodes: int) -> list[dict]:
    nodes: list[dict] = []

    def visit(control, path: tuple[int, ...], depth: int) -> None:
        if len(nodes) >= max_nodes or depth > max_depth:
            return
        try:
            children = control.GetChildren()
        except Exception:
            children = []
        for index, child in enumerate(children):
            if len(nodes) >= max_nodes:
                return
            child_path = path + (index,)
            kind = _kind(child)
            try:
                name = str(child.Name or "")
            except Exception:
                name = ""
            interactive = kind in _INTERACTIVE_KINDS
            if interactive or not interactive_only:
                if name.strip() or interactive:
                    x, y, w, h = _rect(child)
                    node_id = f"uia:{hwnd}:" + "/".join(str(i) for i in child_path)
                    nodes.append({
                        "node_id": node_id,
                        "kind": kind,
                        "text": name,
                        "name": name,
                        "automation_id": _safe_attr(child, "AutomationId"),
                        "class_name": _safe_attr(child, "ClassName"),
                        "x": x, "y": y, "width": w, "height": h,
                        "state": _state(child, kind),
                        "actions": _actions(child, kind),
                        "source": "uia",
                        "depth": depth,
                    })
            visit(child, child_path, depth + 1)

    visit(root, (), 0)
    return nodes


def _safe_attr(control, name: str) -> str:
    try:
        return str(getattr(control, name) or "")
    except Exception:
        return ""


def refresh(window=None, interactive_only: bool = True,
            max_depth: int = 8, max_nodes: int = 300) -> dict:
    """枚举窗口控件树。返回 {window, nodes, count}。"""
    if not available():
        return {"available": False, "error": "uiautomation 未安装", "nodes": []}
    root, win = _root(window)
    if root is None or win is None:
        return {"available": True, "error": "找不到窗口", "nodes": []}
    try:
        nodes = _walk(root, win.handle, interactive_only, max_depth, max_nodes)
    except Exception as exc:
        return {"available": True, "error": f"枚举失败: {exc}", "nodes": []}
    return {
        "available": True,
        "window": win.to_dict(),
        "count": len(nodes),
        "nodes": nodes,
    }


def _resolve_node(node_id: str):
    """按 node_id 重新解析控件。返回 (control, hwnd)。"""
    if not isinstance(node_id, str) or not node_id.startswith("uia:"):
        raise UiaError(f"非法 node_id: {node_id}")
    parts = node_id.split(":")
    if len(parts) != 3 or not parts[2]:
        raise UiaError(f"非法 node_id: {node_id}")
    hwnd = int(parts[1])
    indices = [int(i) for i in parts[2].split("/") if i != ""]
    root, win = _root(hwnd)
    if root is None:
        raise UiaError(f"窗口已关闭: {hwnd}")
    control = root
    try:
        for index in indices:
            children = control.GetChildren()
            control = children[index]
    except Exception as exc:
        raise UiaError(f"控件路径失效（界面可能已变化）: {exc}") from exc
    return control, hwnd


def find(window=None, text: str = "", kind: str = "",
         automation_id: str = "", exact: bool = False,
         interactive_only: bool = True) -> dict:
    """按文字或类型找控件。返回 {found, node}。"""
    if not text and not kind and not automation_id:
        return {"found": False, "error": "text / kind / automation_id 至少给一个"}
    tree = refresh(window, interactive_only=interactive_only)
    if tree.get("error"):
        return {"found": False, "error": tree["error"]}
    needle = text.strip().lower()
    kind_needle = kind.strip().lower()

    def matches(node: dict) -> bool:
        if kind_needle and node.get("kind", "").lower() != kind_needle:
            return False
        if automation_id and node.get("automation_id", "") != automation_id:
            return False
        if needle:
            name = str(node.get("name") or "").lower()
            if exact:
                if name != needle:
                    return False
            elif needle not in name:
                return False
        return True

    for node in tree["nodes"]:
        if matches(node):
            return {"found": True, "node": node}
    return {"found": False, "count": tree.get("count", 0)}


def _guard_password(control, action: str, value: Any) -> None:
    if not _is_password(control):
        return
    if action in ("set_value", "invoke", "toggle"):
        return
    if action == "focus":
        return
    raise UiaError("目标控件是密码字段，拒绝读写内容")


def act(node_id: str, action: str, value: Any = None) -> dict:
    """对控件执行语义动作。

    action: invoke / set_value / toggle / select / expand / collapse /
            focus / scroll / click
    """
    if not available():
        return {"ok": False, "error": "uiautomation 未安装"}
    action = (action or "").strip().lower()
    try:
        control, hwnd = _resolve_node(node_id)
    except UiaError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        _guard(hwnd)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    try:
        _guard_password(control, action, value)
    except UiaError as exc:
        return {"ok": False, "error": str(exc)}

    uia = _uia()
    try:
        if action == "invoke":
            pattern = control.GetPattern(uia.PatternId.InvokePattern)
            if pattern is None:
                raise UiaError("控件不支持 invoke")
            ok = pattern.Invoke()
        elif action == "set_value":
            pattern = control.GetPattern(uia.PatternId.ValuePattern)
            if pattern is None:
                pattern = control.GetPattern(uia.PatternId.RangeValuePattern)
            if pattern is None:
                raise UiaError("控件不支持 set_value")
            ok = pattern.SetValue(str(value))
        elif action == "toggle":
            pattern = control.GetPattern(uia.PatternId.TogglePattern)
            if pattern is None:
                raise UiaError("控件不支持 toggle")
            ok = pattern.Toggle()
        elif action == "select":
            pattern = control.GetPattern(uia.PatternId.SelectionItemPattern)
            if pattern is None:
                raise UiaError("控件不支持 select")
            ok = pattern.Select()
        elif action in ("expand", "collapse"):
            pattern = control.GetPattern(uia.PatternId.ExpandCollapsePattern)
            if pattern is None:
                raise UiaError(f"控件不支持 {action}")
            ok = pattern.Expand() if action == "expand" else pattern.Collapse()
        elif action == "focus":
            ok = control.SetFocus()
        elif action == "scroll":
            pattern = control.GetPattern(uia.PatternId.ScrollPattern)
            if pattern is None:
                raise UiaError("控件不支持 scroll")
            direction = str(value or "down").lower()
            horizontal = getattr(uia.ScrollAmount, "NoAmount")
            vertical = getattr(uia.ScrollAmount, "NoAmount")
            if direction == "down":
                vertical = getattr(uia.ScrollAmount, "SmallIncrement")
            elif direction == "up":
                vertical = getattr(uia.ScrollAmount, "SmallDecrement")
            elif direction == "right":
                horizontal = getattr(uia.ScrollAmount, "SmallIncrement")
            elif direction == "left":
                horizontal = getattr(uia.ScrollAmount, "SmallDecrement")
            else:
                raise UiaError(f"不支持的滚动方向: {direction}")
            ok = pattern.Scroll(horizontal, vertical)
        elif action == "click":
            ok = control.Click()
        else:
            raise UiaError(f"不支持的动作: {action}")
    except UiaError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": f"{action} 失败: {exc}"}
    return {"ok": bool(ok), "node_id": node_id, "action": action}


def snapshot_state(node_id: str) -> dict:
    """读取控件当前状态，用于动作后验证。"""
    if not available():
        return {"error": "uiautomation 未安装"}
    try:
        control, _hwnd = _resolve_node(node_id)
    except UiaError as exc:
        return {"error": str(exc)}
    kind = _kind(control)
    return {
        "node_id": node_id,
        "kind": kind,
        "text": _safe_attr(control, "Name"),
        "state": _state(control, kind),
    }
