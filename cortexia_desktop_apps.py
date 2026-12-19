"""cortexia_desktop_apps — 常见桌面应用适配

不同应用暴露的 UIA 结构差别很大：
- 浏览器：工具栏可 UIA，页面正文通常不在 UIA 树里，需要 OCR / 视觉
- Word：正文是 Edit(automation_id=Body)，用 TextPattern 读，focus 后键盘输入
- Excel：单元格是 DataItem，ValuePattern 读写
- 记事本：Document 支持 ValuePattern

这里只做识别和取数，不把应用逻辑写死进通用动作层。
"""

from __future__ import annotations

from typing import Optional

import cortexia_uia
import cortexia_windows

BROWSERS = {
    "msedge.exe": "Edge",
    "chrome.exe": "Chrome",
    "firefox.exe": "Firefox",
    "brave.exe": "Brave",
    "vivaldi.exe": "Vivaldi",
    "opera.exe": "Opera",
}
OFFICE = {
    "winword.exe": "Word",
    "excel.exe": "Excel",
    "powerpnt.exe": "PowerPoint",
    "outlook.exe": "Outlook",
}
ADDRESS_BAR_NAMES = (
    "地址和搜索栏", "地址栏", "Address and search bar",
    "Search or enter web address", "Search or enter address",
    "地址", "Address",
)

_NOTES = {
    "browser": "页面正文通常不在 UIA 树里：地址栏可用 UIA set_value，页面元素用 OCR / claw_look / claw_ground。",
    "word": "正文是 Edit(automation_id=Body)：用 TextPattern 读内容，focus 后 type 追加；set_value 会整体替换正文。",
    "excel": "单元格是 DataItem：node_id 可直接 set_value，值从 state.value 读；表头 A/B/C 也是 DataItem。",
    "powerpoint": "UIA 支持有限：优先用快捷键和 OCR，正文按文本框定位。",
    "notepad": "Document 支持 ValuePattern，可直接 set_value 读写。",
    "explorer": "文件列表是 ListItem，可 select / invoke；地址栏是 Edit。",
    "vscode": "编辑区是 Document，命令面板和侧栏是 MenuItem / TreeItem。",
}


def _resolve(window=None):
    if window is None:
        return cortexia_windows.active_window()
    return cortexia_windows.find_window(window)


def profile(window=None) -> dict:
    """识别窗口属于哪类应用，返回 {kind, name, process, handle, title, notes}。"""
    win = _resolve(window)
    if win is None:
        return {"kind": "unknown", "notes": "找不到窗口"}
    process = (win.process or "").lower()
    title = win.title or ""
    kind = "unknown"
    name = process or "未知应用"
    if process in BROWSERS:
        kind, name = "browser", BROWSERS[process]
    elif process in OFFICE:
        kind = OFFICE[process].lower()
        name = OFFICE[process]
    elif process == "notepad.exe":
        kind, name = "notepad", "记事本"
    elif process == "explorer.exe":
        kind, name = "explorer", "资源管理器"
    elif process in ("code.exe", "code - insiders.exe"):
        kind, name = "vscode", "VS Code"
    elif "terminal" in process or process in ("cmd.exe", "powershell.exe", "windowsterminal.exe"):
        kind, name = "terminal", "终端"
    return {
        "kind": kind,
        "name": name,
        "process": process,
        "handle": win.handle,
        "title": title,
        "notes": _NOTES.get(kind, ""),
    }


def address_bar(window=None) -> Optional[dict]:
    """找浏览器地址栏控件。返回 UIA 节点 dict。"""
    if not cortexia_uia.available():
        return None
    win = _resolve(window)
    if win is None:
        return None
    for name in ADDRESS_BAR_NAMES:
        found = cortexia_uia.find(
            window=win.handle, text=name, kind="Edit", interactive_only=True,
        )
        if found.get("found"):
            return found["node"]
    return None


def navigate(window, target: str) -> dict:
    """在浏览器地址栏输入目标并回车。target 可以是 URL 或搜索词。"""
    target = (target or "").strip()
    if not target:
        return {"ok": False, "error": "target 不能为空"}
    win = _resolve(window)
    if win is None:
        return {"ok": False, "error": "找不到浏览器窗口"}
    bar = address_bar(win.handle)
    if bar is None:
        return {"ok": False, "error": "找不到浏览器地址栏"}
    result = cortexia_uia.act(bar["node_id"], "set_value", target)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "写地址栏失败"}
    cortexia_windows.activate_window(win.handle)
    try:
        from cortexia_localclaw.core import LocalClawCore
        from cortexia_workspace import VAULT_DIR

        LocalClawCore(VAULT_DIR).press("enter")
    except Exception as exc:
        return {"ok": False, "error": f"回车失败: {exc}"}
    return {"ok": True, "window": win.title, "target": target}


def render_widget(window=None) -> Optional[cortexia_windows.WindowInfo]:
    """找 Chromium 的页面渲染子窗口，用于判断页面区域或尝试页面 UIA。"""
    win = _resolve(window)
    if win is None:
        return None
    best = None
    for child in cortexia_windows.child_windows(win.handle):
        cls = cortexia_windows.class_name(child.handle)
        if "RenderWidgetHost" in cls or "WebView" in cls or "Blink" in cls:
            if best is None or child.width * child.height > best.width * best.height:
                best = child
    return best


def document(window=None) -> dict:
    """读取应用正文：Word 的 Body、记事本 / 浏览器的 Document。"""
    win = _resolve(window)
    if win is None:
        return {"error": "找不到窗口"}
    if not cortexia_uia.available():
        return {"error": "UIA 不可用"}
    # Word：正文 Edit 的 automation_id 固定为 Body
    body = cortexia_uia.find(
        window=win.handle, automation_id="Body", interactive_only=False,
    )
    if body.get("found"):
        node = body["node"]
        state = cortexia_uia.snapshot_state(node["node_id"])
        return {
            "document_app": "word",
            "node_id": node["node_id"],
            "text": (state.get("state") or {}).get("value", ""),
        }
    tree = cortexia_uia.refresh(win.handle, interactive_only=False, max_nodes=300)
    for node in tree.get("nodes") or []:
        if node["kind"] == "Document":
            state = cortexia_uia.snapshot_state(node["node_id"])
            return {
                "document_app": profile(win.handle)["kind"],
                "node_id": node["node_id"],
                "text": (state.get("state") or {}).get("value", ""),
            }
    return {"document_app": profile(win.handle)["kind"], "text": ""}


def grid(window=None, max_cells: int = 80) -> dict:
    """读取 Excel 网格：返回单元格地址和值。"""
    win = _resolve(window)
    if win is None:
        return {"error": "找不到窗口"}
    tree = cortexia_uia.refresh(win.handle, interactive_only=False, max_nodes=500)
    cells = []
    for node in tree.get("nodes") or []:
        if node["kind"] != "DataItem":
            continue
        value = (node.get("state") or {}).get("value", "")
        if not value:
            continue
        cells.append({"cell": node["text"], "value": value})
        if len(cells) >= max_cells:
            break
    return {"grid_app": "excel", "cells": cells, "count": len(cells)}


def read(window=None) -> dict:
    """按应用类型读取当前内容，给模型一个统一入口。"""
    info = profile(window)
    kind = info.get("kind")
    result = {"app": info}
    if kind == "excel":
        result.update(grid(info["handle"]))
    elif kind == "browser":
        # 页面正文不在 UIA 树里，用感知层 OCR 补上
        try:
            import cortexia_perception as perception

            observed = perception.observe(window=info["handle"], mode="ocr")
            texts = [
                str(el.get("text") or "")
                for el in observed.get("elements") or []
                if el.get("text")
            ]
            result["text"] = "\n".join(texts)
            result["source"] = "ocr"
        except Exception as exc:
            result["text"] = ""
            result["error"] = f"浏览器页面读取失败: {exc}"
    elif kind in ("word", "notepad", "vscode", "powerpoint"):
        result.update(document(info["handle"]))
    else:
        result["text"] = ""
    return result
