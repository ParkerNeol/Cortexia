# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 规格：把 Cortexia Python 后端打成单文件 cortexia-backend.exe。

用法（在项目根目录）：
    python -m PyInstaller cortexia_backend.spec --noconfirm

产物：dist/cortexia-backend.exe，由 electron-builder 塞进 resources/backend/。

注意：
- 入口是 cortexia_desktop_entry.py，它用 runpy 跑 cortexia-ai.py / cortexia_api.py，
  所以这两个脚本必须以数据文件形式带上，不能只靠 import 分析。
- 数据根不打包，运行时由 Electron 传 CORTEXIA_HOME。
"""

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [
    ("cortexia-ai.py", "."),
    ("cortexia_api.py", "."),
    ("cortexia-session.py", "."),
    ("cortexia_chain.py", "."),
    ("cortexia_chain_migrate.py", "."),
    ("cortexia_note_import.py", "."),
    ("cortexia_session_extract.py", "."),
    ("cortexia_build_skill.py", "."),
    ("cortexia_project_scaffold.py", "."),
    ("cortexia_note_search.py", "."),
    ("cortexia_frontmatter.py", "."),
    ("cortexia_skills.py", "."),
    ("cortexia_skill_check.py", "."),
    ("cortexia_plugins.py", "."),
    ("cortexia_ocr.py", "."),
    ("cortexia_windows.py", "."),
    ("cortexia_vision.py", "."),
    ("cortexia_uia.py", "."),
    ("cortexia_perception.py", "."),
    ("cortexia_desktop_apps.py", "."),
    ("cortexia_desktop_mission.py", "."),
    ("cortexia_workflows.py", "."),
    ("cortexia_abort.py", "."),
    ("cortexia_workspace.py", "."),
    ("cortexia_workspace_tools.py", "."),
    ("cortexia_permissions.py", "."),
    ("cortexia_spill.py", "."),
    ("cortexia_mqtt.py", "."),
    ("cortexia_agent.py", "."),
    ("cortexia_tools.py", "."),
    ("cortexia_engine.py", "."),
    ("cortexia_executor.py", "."),
    ("cortexia_intent.py", "."),
    ("cortexia_ingest.py", "."),
    ("cortexia_academic.py", "."),
    ("cortexia_novelty.py", "."),
    ("cortexia_review.py", "."),
    ("cortexia_graph.py", "."),
    ("cortexia_health.py", "."),
    ("cortexia_portrait.py", "."),
    ("cortexia_llm_meter.py", "."),
    ("cortexia_llm_ops.py", "."),
    ("cortexia_interest.py", "."),
    ("cortexia_files.py", "."),
    ("cortexia_llm_content.py", "."),
    ("cortexia_project_probe.py", "."),
    ("cortexia_chain_repair.py", "."),
    ("cortexia_changelog.py", "."),
    ("cortexia_prefetch.py", "."),
    ("cortexia_subagent.py", "."),
    ("cortexia_knowledge_graph.py", "."),
    ("cortexia_mcp.py", "."),
    ("cortexia-claude-hooks.py", "."),
    ("cortexia_proactive_daemon.py", "."),
    ("cortexia_outbox.py", "."),
    ("cortexia_worker.py", "."),
    ("cortexia_websearch.py", "."),
    ("cortexia_host.py", "."),
    ("cortexia_privacy.py", "."),
    ("cortexia_experience.py", "."),
    ("cortexia_idea_review.py", "."),
    ("cortexia_memory_search.py", "."),
    ("cortexia_watch.py", "."),
    ("cortexia_brief.py", "."),
    ("cortexia_weather.py", "."),
    ("cortexia_component_hub.py", "."),
    ("cortexia_dream.py", "."),
    ("cortexia_session_closeout.py", "."),
    ("cortexia_session_discover.py", "."),
    ("cortexia_schedule.py", "."),
    ("cortexia_triggers.py", "."),
    ("cortexia_session_memory.py", "."),
    ("cortexia_skill_improve.py", "."),
    ("cortexia_hubs.py", "."),
    ("router.py", "."),
    ("skills", "skills"),
    ("plugins", "plugins"),
    ("cortexia_application", "cortexia_application"),
    ("cortexia_api_audit", "cortexia_api_audit"),
    ("cortexia_llm_verify", "cortexia_llm_verify"),
    ("cortexia_localclaw", "cortexia_localclaw"),
]

# 入口 cortexia_desktop_entry.py 用 runpy 执行 cortexia-ai.py / cortexia_api.py，
# 这两个脚本里的 import 不会被 PyInstaller 静态分析到。所以根目录所有 cortexia*.py
# 模块都必须以数据文件显式带上，漏一个打包版就会 ImportError（历史上漏过 drive、
# llm_config、spark 等）。这里按文件名自动补齐，新增根模块不用再手改上面的列表。
import glob as _glob
import os as _os

_included = {src for src, _ in datas}
for _p in sorted(_glob.glob(_os.path.join(SPECPATH, "cortexia*.py"))):
    _name = _os.path.basename(_p)
    if _name not in _included:
        datas.append((_name, "."))

hiddenimports = [
    "fastapi",
    "fastapi.middleware",
    "fastapi.middleware.cors",
    "fastapi.responses",
    "starlette",
    "starlette.middleware",
    "starlette.middleware.cors",
    "starlette.responses",
    "pydantic",
    "pydantic_core",
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "websockets.legacy",
    "websockets.legacy.server",
    "yaml",
    "fastapi",
    "pydantic",
    "httpx",
    "requests",
    "psutil",
    "paho.mqtt.client",
    "mcp",
    "winsdk",
    "uiautomation",
    "comtypes",
    "comtypes.client",
]
hiddenimports += collect_submodules("cortexia_application")
hiddenimports += collect_submodules("cortexia_api_audit")
hiddenimports += collect_submodules("cortexia_llm_verify")
hiddenimports += collect_submodules("cortexia_localclaw")
hiddenimports += collect_submodules("uiautomation")
hiddenimports += collect_submodules("comtypes")
# 对话附件解析：xlsx / docx / pdf / xls
hiddenimports += collect_submodules("openpyxl")
hiddenimports += collect_submodules("docx")
hiddenimports += collect_submodules("pypdf")
hiddenimports += ["xlrd"]
# 附件解析扩展：pptx / html / 扫描 PDF OCR（fitz）
hiddenimports += ["fitz", "pptx", "bs4"]
hiddenimports += collect_submodules("pptx")
hiddenimports += collect_submodules("bs4")
# PCB 板图渲染（cortexia_pcb_render）依赖 Pillow
hiddenimports += collect_submodules("PIL")
try:
    datas += collect_data_files("docx")
except Exception:
    pass

a = Analysis(
    ["cortexia_desktop_entry.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "torch",
        "pandas",
        "scipy",
        "IPython",
        "pytest",
        "PIL.ImageTk",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="cortexia-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
