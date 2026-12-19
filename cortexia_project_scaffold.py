#!/usr/bin/env python3
"""cortexia_project_scaffold — 项目脚手架 Skill

当用户描述完一个项目后，Cortexia 与之讨论完善，然后：

1. 生成最终讨论结果文档
2. 对有结构的项目生成目录树
3. 询问是否在项目文件夹中生成各结构部分
4. 直接生成可运行的结构框架（尽力而为，用户补全剩余）

用法:
    # 在 session 中
    /scaffold           启动脚手架对话
    /scaffold 项目名    直接指定项目名启动

    # 作为独立命令
    python cortexia-ai.py scaffold --name 我的项目 --desc "..."

    # Python API
    from cortexia_project_scaffold import run_scaffold_session
"""

import json
import os
import re
import sys
import yaml
from datetime import datetime
from pathlib import Path
from typing import Optional

CODE_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("CORTEXIA_HOME") or CODE_DIR).resolve()
sys.path.insert(0, str(CODE_DIR))

# ---------------------------------------------------------------------------
# 导入共享模块（cortexia-ai 含连字符，用 importlib）
# ---------------------------------------------------------------------------

try:
    import importlib.util
    _ai_path = CODE_DIR / "cortexia-ai.py"
    if _ai_path.exists():
        _spec = importlib.util.spec_from_file_location("cortexia_ai_mod", str(_ai_path))
        if _spec and _spec.loader:
            _ai_mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_ai_mod)
            get_config = _ai_mod.get_config
            _llm = _ai_mod.call_llm_with_failover
        else:
            get_config = lambda: {}
            _llm = None
    else:
        get_config = lambda: {}
        _llm = None
except Exception:
    get_config = lambda: {}
    _llm = None

try:
    from cortexia_session_extract import _slugify, run_session_extraction
except ImportError:
    _slugify = lambda s: re.sub(r'[^\w一-鿿-]', '-', s.strip())[:48]


def _call_llm(system: str, user: str, tier: str = "capable") -> str:
    """统一 LLM 调用。"""
    if _llm:
        try:
            cfg = get_config()
            return _llm(cfg, tier, system, user)
        except Exception as e:
            print(f"  [LLM error] {e}")
            return ""
    return ""


# ---------------------------------------------------------------------------
# 项目类型模板
# ---------------------------------------------------------------------------

# 常见项目结构模板
STRUCTURE_TEMPLATES = {
    "python-web": {
        "label": "Python Web (FastAPI/Flask/Django)",
        "files": {
            "README.md": lambda name, desc: f"# {name}\n\n{desc}\n\n## 安装\n\n```bash\npip install -r requirements.txt\n```\n\n## 运行\n\n```bash\npython main.py\n```\n",
            "requirements.txt": lambda name, desc: "fastapi>=0.104.0\nuvicorn>=0.24.0\npydantic>=2.5.0\n",
            "main.py": lambda name, desc: f'''"""\n{name} — {desc}\n"""\n\nfrom fastapi import FastAPI\n\napp = FastAPI(title="{name}")\n\n\n@app.get("/")\ndef root():\n    return {{"message": "Hello from {name}"}}\n\n\n@app.get("/health")\ndef health():\n    return {{"status": "ok"}}\n\n\nif __name__ == "__main__":\n    import uvicorn\n    uvicorn.run(app, host="0.0.0.0", port=8000)\n''',
            "config.py": lambda name, desc: '''"""应用配置。"""\n\nfrom pathlib import Path\n\nBASE_DIR = Path(__file__).resolve().parent\n\n# 可根据需要加 Pydantic Settings\nclass Settings:\n    APP_NAME: str = "{name}"\n    DEBUG: bool = True\n''',
            ".env.example": lambda name, desc: "DEBUG=true\nPORT=8000\n",
        },
        "dirs": ["app", "app/models", "app/routes", "app/services", "tests"],
    },
    "python-cli": {
        "label": "Python CLI 工具",
        "files": {
            "README.md": lambda name, desc: f"# {name}\n\n{desc}\n\n## 安装\n\n```bash\npip install -e .\n```\n\n## 使用\n\n```bash\n{name} --help\n```\n",
            "setup.py": lambda name, desc: f'''from setuptools import setup, find_packages\n\nsetup(\n    name="{name}",\n    version="0.1.0",\n    packages=find_packages(),\n    entry_points={{\\"console_scripts\\": [\\"{name}={name}.cli:main\\"]}},\n)\n''',
            "requirements.txt": lambda name, desc: "click>=8.1.0\n",
            "{name}/__init__.py": lambda name, desc: f'"""{name} — {desc}"""\n\n__version__ = "0.1.0"\n',
            "{name}/cli.py": lambda name, desc: f'''"""CLI 入口。"""\n\nimport click\n\n\n@click.group()\ndef cli():\n    """{name} — {desc}"""\n    pass\n\n\n@cli.command()\ndef hello():\n    """打招呼。"""\n    click.echo("Hello from {name}")\n\n\ndef main():\n    cli()\n\n\nif __name__ == "__main__":\n    main()\n''',
        },
        "dirs": ["{name}", "tests"],
    },
    "iot-esp32": {
        "label": "IoT / ESP32 嵌入式",
        "files": {
            "README.md": lambda name, desc: f"# {name}\n\n{desc}\n\n## 硬件\n\n- ESP32 开发板\n\n## 构建\n\n```bash\n# PlatformIO\npio run\npio run --target upload\n```\n\n## 依赖\n\n- ArduinoJson\n- PubSubClient (MQTT)\n",
            "platformio.ini": lambda name, desc: '''[env:esp32dev]
platform = espressif32
board = esp32dev
framework = arduino
monitor_speed = 115200
lib_deps =
    bblanchon/ArduinoJson @ ^7.0.0
    knolleary/PubSubClient @ ^2.8
''',
            "src/main.cpp": lambda name, desc: f'''/**
 * {name} — {desc}
 */

#include <Arduino.h>
#include <WiFi.h>
#include <PubSubClient.h>

// WiFi 配置
const char* ssid = "your-ssid";
const char* password = "your-password";

// MQTT 配置
const char* mqtt_server = "broker.example.com";
const int mqtt_port = 1883;

WiFiClient espClient;
PubSubClient client(espClient);

void setup_wifi() {{
    delay(10);
    Serial.println();
    Serial.print("Connecting to ");
    Serial.println(ssid);
    WiFi.begin(ssid, password);
    while (WiFi.status() != WL_CONNECTED) {{
        delay(500);
        Serial.print(".");
    }}
    Serial.println("\\\\nWiFi connected");
}}

void callback(char* topic, byte* payload, unsigned int length) {{
    Serial.print("Message arrived [");
    Serial.print(topic);
    Serial.print("] ");
    for (int i = 0; i < length; i++) {{
        Serial.print((char)payload[i]);
    }}
    Serial.println();
}}

void reconnect() {{
    while (!client.connected()) {{
        Serial.print("Attempting MQTT connection...");
        if (client.connect("{name}")) {{
            Serial.println("connected");
            client.subscribe("cmnd/{{name}}/#");
        }} else {{
            Serial.print("failed, rc=");
            Serial.print(client.state());
            Serial.println(" try again in 5s");
            delay(5000);
        }}
    }}
}}

void setup() {{
    Serial.begin(115200);
    setup_wifi();
    client.setServer(mqtt_server, mqtt_port);
    client.setCallback(callback);
}}

void loop() {{
    if (!client.connected()) {{
        reconnect();
    }}
    client.loop();
    // TODO: 主逻辑
    delay(100);
}}
''',
            "src/config.h": lambda name, desc: f'''#ifndef CONFIG_H
#define CONFIG_H

// 引脚定义
#define LED_PIN 2
#define RELAY_PIN 4
#define SENSOR_PIN 34

// MQTT 主题
#define MQTT_TOPIC_PREFIX "cmnd/{name}"

// 间隔（毫秒）
#define LOOP_DELAY 100

#endif
''',
        },
        "dirs": ["src", "lib", "test"],
    },
    "web-frontend": {
        "label": "Web 前端 (React/Vue)",
        "files": {
            "README.md": lambda name, desc: f"# {name}\n\n{desc}\n\n## 开发\n\n```bash\nnpm install\nnpm run dev\n```\n\n## 构建\n\n```bash\nnpm run build\n```\n",
            "package.json": lambda name, desc: f'''{{
  "name": "{name}",
  "private": true,
  "version": "0.1.0",
  "type": "module",
  "scripts": {{
    "dev": "vite",
    "build": "vite build",
    "preview": "vite preview"
  }},
  "dependencies": {{
    "react": "^18.2.0",
    "react-dom": "^18.2.0"
  }},
  "devDependencies": {{
    "@vitejs/plugin-react": "^4.2.0",
    "vite": "^5.0.0"
  }}
}}
''',
            "vite.config.js": lambda name, desc: '''import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
})
''',
            "index.html": lambda name, desc: f'''<!DOCTYPE html>
<html lang="zh-CN">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{name}</title>
  </head>
  <body>
    <div id="root"></div>
    <script type="module" src="/src/main.jsx"></script>
  </body>
</html>
''',
            "src/main.jsx": lambda name, desc: f'''import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './index.css'

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
''',
            "src/App.jsx": lambda name, desc: f'''function App() {{
  return (
    <div>
      <h1>{name}</h1>
      <p>{desc}</p>
    </div>
  )
}}

export default App
''',
            "src/index.css": lambda name, desc: '''* {
  margin: 0;
  padding: 0;
  box-sizing: border-box;
}

body {
  font-family: -apple-system, BlinkMacSystemFont, sans-serif;
}
''',
        },
        "dirs": ["src", "src/components", "public"],
    },
    "microservice": {
        "label": "微服务 / Go 服务",
        "files": {
            "README.md": lambda name, desc: f"# {name}\n\n{desc}\n\n## 构建\n\n```bash\ngo build -o bin/server ./cmd/server\n```\n\n## 运行\n\n```bash\n./bin/server\n```\n",
            "go.mod": lambda name, desc: f'module github.com/your-org/{name}\n\ngo 1.21\n',
            "cmd/server/main.go": lambda name, desc: f'''package main

import (
    "fmt"
    "log"
    "net/http"
    "os"
)

func main() {{
    port := os.Getenv("PORT")
    if port == "" {{
        port = "8080"
    }}

    http.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {{
        fmt.Fprintf(w, "{{"message": "Hello from {name}"}}")
    }})

    http.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {{
        fmt.Fprintf(w, "{{"status": "ok"}}")
    }})

    log.Printf("Listening on :%s", port)
    log.Fatal(http.ListenAndServe(":"+port, nil))
}}
''',
            "internal/handler/handler.go": lambda name, desc: '''package handler

import (
    "encoding/json"
    "net/http"
)

type Response struct {
    Message string `json:"message"`
}

func JSON(w http.ResponseWriter, status int, data interface{}) {
    w.Header().Set("Content-Type", "application/json")
    w.WriteHeader(status)
    json.NewEncoder(w).Encode(data)
}
''',
            "Dockerfile": lambda name, desc: f'''FROM golang:1.21-alpine AS builder
WORKDIR /app
COPY . .
RUN go build -o /server ./cmd/server

FROM alpine:3.18
COPY --from=builder /server /server
EXPOSE 8080
CMD ["/server"]
''',
        },
        "dirs": ["cmd/server", "internal/handler", "internal/model", "internal/service", "pkg", "config"],
    },
    "python-data": {
        "label": "Python 数据分析 / ML",
        "files": {
            "README.md": lambda name, desc: f"# {name}\n\n{desc}\n\n## 环境\n\n```bash\npip install -r requirements.txt\n```\n\n## 运行\n\n```bash\npython main.py\n```\n",
            "requirements.txt": lambda name, desc: "numpy>=1.24.0\npandas>=2.0.0\nmatplotlib>=3.8.0\nscikit-learn>=1.3.0\njupyter>=1.0.0\n",
            "main.py": lambda name, desc: f'''"""
{name} — {desc}
"""

def main():
    print("Hello from {name}")


if __name__ == "__main__":
    main()
''',
            "notebooks/01-exploration.ipynb": lambda name, desc: '',
            "data/README.md": lambda name, desc: "# 数据目录\n\n请将数据文件放在此目录。\n",
        },
        "dirs": ["notebooks", "data", "src", "src/features", "src/models", "outputs"],
    },
    "generic": {
        "label": "通用项目",
        "files": {
            "README.md": lambda name, desc: f"# {name}\n\n{desc}\n\n## 项目结构\n\n```\n├── README.md\n├── docs/\n├── src/\n└── tests/\n```\n\n## 开始\n\n（待补充）\n",
            ".gitignore": lambda name, desc: '''# Python
__pycache__/
*.pyc
.env
venv/

# Node
node_modules/
dist/

# IDE
.vscode/
.idea/

# OS
.DS_Store
Thumbs.db
''',
        },
        "dirs": ["src", "tests", "docs"],
    },
}

# 结构类型检测关键词
STRUCTURE_KEYWORDS = {
    "iot": "iot-esp32",
    "esp32": "iot-esp32",
    "嵌入式": "iot-esp32",
    "单片机": "iot-esp32",
    "arduino": "iot-esp32",
    "web": "python-web",
    "网站": "python-web",
    "api": "python-web",
    "fastapi": "python-web",
    "flask": "python-web",
    "django": "python-web",
    "后端": "python-web",
    "cli": "python-cli",
    "命令行": "python-cli",
    "前端": "web-frontend",
    "react": "web-frontend",
    "vue": "web-frontend",
    "微服务": "microservice",
    "go": "microservice",
    "docker": "microservice",
    "数据分析": "python-data",
    "机器学习": "python-data",
    "ml": "python-data",
    "数据": "python-data",
}


def detect_structure_type(description: str) -> str:
    """根据项目描述检测最适合的结构模板。"""
    desc_lower = description.lower()
    for kw, stype in STRUCTURE_KEYWORDS.items():
        if kw in desc_lower:
            return stype
    return "generic"


# ---------------------------------------------------------------------------
# 讨论阶段：用 LLM 生成讨论问题和分析
# ---------------------------------------------------------------------------

DISCUSSION_SYSTEM_PROMPT = """你是一个项目架构师。用户描述了一个项目想法，你的任务是：

1. **澄清** — 对不明确的地方提问（最多 3 个关键问题）
2. **分析** — 理解项目的技术栈、架构、核心功能
3. **完善** — 补充用户可能忽略的方面

保持对话自然。每轮只问 1-2 个问题，不要一次性全部抛出。
当信息足够时，输出最终结论。

当你认为信息已经足够完善时，在回答末尾加上一行：
---
[READY] 信息已完备，可以生成项目结论了。
"""


def generate_discussion_question(project_name: str, description: str,
                                  history: list = None, tier: str = "capable") -> str:
    """生成下一轮讨论问题或结论。"""
    conv = f"项目名称: {project_name}\n用户描述: {description}\n"
    if history:
        conv += "\n历史讨论:\n"
        for h in history[-6:]:
            role = "用户" if h["role"] == "user" else "架构师"
            conv += f"{role}: {h['content']}\n"

    result = _call_llm(
        DISCUSSION_SYSTEM_PROMPT,
        f"基于以下项目信息，给出回应或追问：\n\n{conv}",
        tier,
    )
    return result


FINAL_SUMMARY_SYSTEM = """你是一个项目文档专家。基于用户的项目描述和讨论历史，生成最终项目结论。

输出的 YAML 结构如下（不要 ```yaml 包裹）：

project_name: <项目名>
version: "0.1.0"
created_at: <当前时间>
status: planned

summary: <一句话总结>

tech_stack:
  languages: [<语言1>, <语言2>]
  frameworks: [<框架1>, <框架2>]
  databases: [<数据库>]
  protocols: [<协议>]

core_features:
  - name: <功能1>
    description: <描述>
  - name: <功能2>
    description: <描述>

architecture: <架构描述>

structure_type: <检测到的结构类型: python-web|python-cli|iot-esp32|web-frontend|microservice|python-data|generic>

directory_tree: |
  <项目目录树，用 ├── └── 等符号>

next_steps:
  - <下一步1>
  - <下一步2>
"""


def generate_final_summary(project_name: str, description: str,
                            history: list, tier: str = "capable") -> dict:
    """生成最终项目结论。"""
    conv_text = f"项目名称: {project_name}\n用户描述: {description}\n\n讨论记录:\n"
    for h in history:
        conv_text += f"{h['role']}: {h['content']}\n"

    stype = detect_structure_type(description)

    result = _call_llm(
        FINAL_SUMMARY_SYSTEM,
        f"生成以下项目的最终结论：\n\n{conv_text}\n\n结构类型检测结果: {stype}",
        tier,
    )

    # 尝试解析 YAML
    if result:
        try:
            # 去掉可能的 ```yaml 包裹
            clean = result.strip()
            if clean.startswith("```"):
                clean = clean.split("\n", 1)[1] if "\n" in clean else clean[3:]
                clean = clean.rsplit("```", 1)[0] if "```" in clean else clean
            data = yaml.safe_load(clean)
            if isinstance(data, dict):
                # 确保结构类型正确
                data.setdefault("structure_type", stype)
                return data
        except Exception:
            pass

    # 回退
    return {
        "project_name": project_name,
        "version": "0.1.0",
        "created_at": datetime.now().isoformat(),
        "status": "planned",
        "summary": description,
        "tech_stack": {},
        "core_features": [],
        "architecture": "",
        "structure_type": stype,
        "directory_tree": "",
        "next_steps": [],
    }


# ---------------------------------------------------------------------------
# 结构生成
# ---------------------------------------------------------------------------

def generate_directory_tree(structure_type: str, project_name: str) -> str:
    """根据结构类型生成目录树文本。"""
    tmpl = STRUCTURE_TEMPLATES.get(structure_type, STRUCTURE_TEMPLATES["generic"])
    safe_name = _slugify(project_name)

    lines = [f"{project_name}/"]
    sub = []
    for d in tmpl.get("dirs", []):
        d_name = d.replace("{name}", safe_name)
        sub.append(f"├── {d_name}/")
    for f_name in tmpl.get("files", {}):
        f_display = f_name.replace("{name}", safe_name)
        sub.append(f"├── {f_display}")
    if sub:
        # 最后一个替换为 └──
        if sub:
            sub[-1] = sub[-1].replace("├──", "└──")
        lines.extend(sub)

    if structure_type == "iot-esp32":
        lines.append("")
        lines.append("### 硬件连接")
        lines.append("- ESP32 开发板")
        lines.append("- USB 数据线")
        lines.append("- (可选) 传感器/执行器模块")

    return "\n".join(lines)


def get_template_files(structure_type: str, project_name: str, description: str) -> dict:
    """获取要生成的文件内容。"""
    tmpl = STRUCTURE_TEMPLATES.get(structure_type, STRUCTURE_TEMPLATES["generic"])
    safe_name = _slugify(project_name)
    files = {}

    for f_name, content_fn in tmpl.get("files", {}).items():
        real_name = f_name.replace("{name}", safe_name)
        try:
            content = content_fn(project_name, description)
            files[real_name] = content
        except Exception:
            files[real_name] = f"# {real_name}\n"

    return files


def get_template_dirs(structure_type: str, project_name: str) -> list[str]:
    """获取要创建的目录列表。"""
    tmpl = STRUCTURE_TEMPLATES.get(structure_type, STRUCTURE_TEMPLATES["generic"])
    safe_name = _slugify(project_name)
    return [d.replace("{name}", safe_name) for d in tmpl.get("dirs", [])]


# ---------------------------------------------------------------------------
# 文件生成
# ---------------------------------------------------------------------------

def create_project_skeleton(vault_dir: Path, project_name: str,
                             structure_type: str, description: str,
                             tier: str = "capable") -> tuple[bool, str]:
    """在 project/ 下创建项目骨架。

    返回:
        (success: bool, message: str)
    """
    safe_name = _slugify(project_name)
    proj_dir = vault_dir / "project" / safe_name
    proj_dir.mkdir(parents=True, exist_ok=True)

    files = get_template_files(structure_type, project_name, description)
    dirs = get_template_dirs(structure_type, project_name)

    created_dirs = 0
    created_files = 0
    skipped = []

    # 创建目录
    for d in dirs:
        p = proj_dir / d
        try:
            p.mkdir(parents=True, exist_ok=True)
            created_dirs += 1
        except Exception as e:
            skipped.append(f"  dir {d}: {e}")

    # 创建文件
    for f_name, content in files.items():
        fp = proj_dir / f_name
        if fp.exists():
            skipped.append(f"  file {f_name}: 已存在，跳过")
            continue
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
            created_files += 1
        except Exception as e:
            skipped.append(f"  file {f_name}: {e}")

    # 生成目录树
    tree = _generate_actual_tree(proj_dir)

    msg = (
        f"\n  ✅ 项目骨架已创建: {proj_dir}\n"
        f"  目录: {created_dirs} 个, 文件: {created_files} 个\n"
        f"\n{tree}\n"
    )
    if skipped:
        msg += f"\n  跳过 ({len(skipped)}):\n" + "\n".join(skipped) + "\n"
    msg += (
        f"\n  💡 提示: 有些文件需要你手动补全。"
        f"\n  运行以下命令启动开发:\n"
        f"    cd {proj_dir}\n"
        f"    # 根据项目类型安装依赖并运行\n"
    )

    return True, msg


def _generate_actual_tree(proj_dir: Path) -> str:
    """生成实际目录树（排除 .git 等）。"""
    lines = [f"{proj_dir.name}/"]
    paths = sorted(proj_dir.rglob("*"), key=lambda p: (str(p.parent).count(os.sep), p.name))

    # 过滤
    exclude = {".git", "__pycache__", ".DS_Store", "node_modules", ".pio"}
    paths = [p for p in paths if not any(e in p.parts for e in exclude)]

    # 按层级分组
    levels = {}
    for p in paths:
        rel = p.relative_to(proj_dir)
        depth = len(rel.parts)
        levels.setdefault(depth, []).append(rel)

    for depth in sorted(levels.keys()):
        items = sorted(levels[depth], key=lambda x: (not x.suffix, x.name))
        for i, rel in enumerate(items):
            is_last = (depth == max(levels.keys()) and i == len(items) - 1) or \
                      (depth < max(levels.keys()) and all(
                          not str(rel) + "/" in str(other)
                          for other in paths
                      ))
            prefix = "└── " if is_last else "├── "
            indent = "    " * (depth - 1) + prefix
            display = str(rel)
            if (proj_dir / rel).is_dir():
                display += "/"
            lines.append(indent + display)

    return "\n".join(lines[:60])  # 限制树长度


# ---------------------------------------------------------------------------
# 讨论会话管理
# ---------------------------------------------------------------------------

class ScaffoldSession:
    """脚手架讨论会话。"""

    def __init__(self, project_name: str = "", description: str = ""):
        self.project_name = project_name
        self.description = description
        self.history: list[dict] = []  # {"role": "user"/"architect", "content": ...}
        self.summary: dict = {}
        self.is_complete = False
        self.structure_type = "generic"

    def add_exchange(self, role: str, content: str):
        self.history.append({"role": role, "content": content})

    def is_ready(self, last_response: str) -> bool:
        """判断讨论是否已完备。"""
        return "[READY]" in last_response.upper() or "信息已完备" in last_response

    def finalize(self, tier: str = "capable") -> dict:
        """生成最终结论。"""
        self.summary = generate_final_summary(
            self.project_name, self.description, self.history, tier
        )
        self.structure_type = self.summary.get(
            "structure_type",
            detect_structure_type(self.description),
        )
        self.is_complete = True
        return self.summary


# ---------------------------------------------------------------------------
# 高层面接口
# ---------------------------------------------------------------------------

def run_scaffold_session(vault_dir: Path, project_name: str = "",
                          description: str = "", tier: str = "capable",
                          auto_create: bool = False) -> dict:
    """完整项目脚手架流程。

    参数:
        vault_dir: Cortexia 根目录
        project_name: 项目名（空则从讨论中确定）
        description: 项目描述（空则先提问）
        tier: LLM 层级
        auto_create: 是否自动创建骨架（不询问）

    返回:
        {"summary": dict, "created": bool, "message": str}
    """
    session = ScaffoldSession(project_name, description)
    result = {"summary": {}, "created": False, "message": ""}

    print(f"\n{'='*55}")
    print(f"  🏗️  项目脚手架 — {project_name or '新项目'}")
    print(f"{'='*55}\n")

    has_info = bool(project_name and description)

    if has_info:
        # 有足够信息直接进入结论
        print(f"  项目: {project_name}")
        print(f"  描述: {description[:80]}...\n")
        session.add_exchange("user", description)
        summary = session.finalize(tier)
        result["summary"] = summary
        print(f"  ✅ 讨论完成，生成了结论。")
    else:
        # 需要对话讨论
        if not project_name:
            print("  ! 请先提供项目名称和描述。")
            print("  用法: /scaffold 项目名 - 项目描述")
            return result

        print(f"  开始讨论项目: {project_name}\n")
        session.add_exchange("user", description)
        return result

    # 生成目录树
    stype = session.structure_type
    tree = generate_directory_tree(stype, project_name)
    result["tree"] = tree
    print(f"\n  结构类型: {STRUCTURE_TEMPLATES.get(stype, {}).get('label', '通用')}")
    print(f"\n  目录树:\n{tree}\n")

    # 是否创建骨架
    should_create = auto_create
    if not auto_create:
        print("\n  ─────────────────────────────────────────────")
        print(f"  ❓ 是否在 project/{_slugify(project_name)}/ 下生成骨架代码?")
        print(f"  （输入 y 确认，n 跳过，部分文件需要你补全）")
        print("  ─────────────────────────────────────────────")

    if should_create:
        ok, msg = create_project_skeleton(vault_dir, project_name, stype, description, tier)
        result["created"] = ok
        result["message"] = msg
        if ok:
            print(msg)
    else:
        print(f"\n  跳过骨架生成。需要时运行:")
        print(f"    python cortexia-ai.py scaffold --create --name \"{project_name}\"")

    return result


# ---------------------------------------------------------------------------
# CLI 命令
# ---------------------------------------------------------------------------

def cmd_scaffold(args, vault_dir: Path) -> None:
    """cortexia-ai scaffold 命令入口。"""
    name = args.name or ""
    desc = args.desc or ""
    tier = args.tier or "capable"
    auto = args.create

    if not name:
        name = input("项目名称: ").strip()
    if not desc:
        desc = input("项目描述: ").strip()

    if not name:
        print("项目名不能为空。")
        return

    result = run_scaffold_session(
        vault_dir, name, desc, tier, auto_create=auto,
    )

    # 将结论保存到项目目录
    if result.get("summary"):
        safe = _slugify(name)
        out_dir = vault_dir / "project" / safe
        out_dir.mkdir(parents=True, exist_ok=True)
        summary_file = out_dir / "scaffold-summary.yaml"
        with open(summary_file, "w", encoding="utf-8") as f:
            yaml.dump(result["summary"], f, allow_unicode=True,
                      default_flow_style=False, sort_keys=False, width=120)
        print(f"\n  结论已保存: {summary_file}")

    if result.get("message"):
        print(result["message"])


# ---------------------------------------------------------------------------
# 自测
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="项目脚手架工具")
    parser.add_argument("--name", "-n", default="", help="项目名称")
    parser.add_argument("--desc", "-d", default="", help="项目描述")
    parser.add_argument("--tier", default="capable", help="LLM 层级")
    parser.add_argument("--create", action="store_true", help="直接生成骨架")
    parser.add_argument("--list-types", action="store_true", help="列出支持的项目类型")
    args = parser.parse_args()

    if args.list_types:
        print("支持的项目类型:")
        for k, v in STRUCTURE_TEMPLATES.items():
            print(f"  {k:20s} {v['label']}")
        print()
        print("关键词自动检测结构类型（定义在 STRUCTURE_KEYWORDS）")
        sys.exit(0)

    cmd_scaffold(args, VAULT_DIR)
