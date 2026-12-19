"""cortexia_workflows — 可复用的桌面操作说明

工作流不是死步骤，是"这件事该怎么做"的说明书。执行时模型读说明，
现场看界面、自己规划每一步。界面改版了也能跑，因为说明写的是意图
（"在搜索框输入关键词"），不是坐标（"点 (500,300)"）。

存储：workflows/<name>.json
结构：
    {
      "name": "open-browser-search",
      "description": "打开 Edge 搜索关键词",
      "params": ["keyword"],
      "instructions": "1. 把 Edge 切到前台，没有就启动\\n2. 找到地址栏\\n3. 输入 {{keyword}} 回车\\n4. 等结果出来"
    }

params 里的名字用 {{name}} 在 instructions 中引用，执行时替换成实际值。
instructions 是给模型看的操作说明，写法越具体越好：说什么窗口、点什么、
等什么出现、失败了怎么办。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from cortexia_workspace import VAULT_DIR

WORKFLOW_DIR = VAULT_DIR / "workflows"
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


class WorkflowError(ValueError):
    """工作流定义不合法。"""


@dataclass
class Workflow:
    name: str
    description: str
    instructions: str
    params: list[str] = field(default_factory=list)
    path: Path | None = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "params": self.params,
            "instructions": self.instructions,
        }


def _validate(raw: object, path: Path) -> Workflow:
    if not isinstance(raw, dict):
        raise WorkflowError(f"{path}: 顶层必须是对象")
    name = str(raw.get("name") or "").strip()
    if not _NAME_RE.match(name):
        raise WorkflowError(f"{path}: name 不合法 '{name}'（kebab-case）")
    description = str(raw.get("description") or "").strip()
    if not description:
        raise WorkflowError(f"{path}: 缺少 description")
    instructions = str(raw.get("instructions") or "").strip()
    if not instructions:
        raise WorkflowError(f"{path}: 缺少 instructions（操作说明）")

    params_raw = raw.get("params") or []
    if isinstance(params_raw, str):
        params_raw = [p.strip() for p in params_raw.split(",") if p.strip()]
    params = [str(p).strip() for p in params_raw if str(p).strip()]

    return Workflow(
        name=name, description=description, instructions=instructions,
        params=params, path=path,
    )


def list_workflows() -> dict[str, Workflow]:
    """扫描 workflows/ 目录。"""
    found: dict[str, Workflow] = {}
    if not WORKFLOW_DIR.is_dir():
        return found
    for entry in sorted(WORKFLOW_DIR.glob("*.json")):
        try:
            raw = json.loads(entry.read_text(encoding="utf-8"))
            wf = _validate(raw, entry)
            found[wf.name] = wf
        except (OSError, ValueError):
            continue
    return found


def get_workflow(name: str) -> Workflow | None:
    return list_workflows().get(name.strip())


def save_workflow(raw: dict) -> Workflow:
    """保存工作流。会校验并写入 workflows/<name>.json。"""
    WORKFLOW_DIR.mkdir(parents=True, exist_ok=True)
    name = str(raw.get("name") or "").strip()
    target = WORKFLOW_DIR / f"{name}.json"
    wf = _validate(raw, target)
    target.write_text(
        json.dumps(wf.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return wf


def delete_workflow(name: str) -> bool:
    wf = get_workflow(name)
    if wf is None or wf.path is None:
        return False
    try:
        wf.path.unlink()
        return True
    except OSError:
        return False


def render_instructions(wf: Workflow, params: dict[str, str]) -> str:
    """把 {{占位符}} 替换成实际参数值。"""
    return _PLACEHOLDER_RE.sub(
        lambda m: str(params.get(m.group(1), m.group(0))), wf.instructions
    )


def catalog_prompt(workflows: dict[str, Workflow] | None = None) -> str:
    """生成注入系统提示的工作流清单。没有工作流时返回空串。"""
    workflows = workflows if workflows is not None else list_workflows()
    if not workflows:
        return ""
    lines = ["已保存的桌面操作流程（用户说要做这些事时，先读说明再现场执行）："]
    for name in sorted(workflows):
        wf = workflows[name]
        param_note = f"（参数：{', '.join(wf.params)}）" if wf.params else ""
        lines.append(f"- {name}: {wf.description}{param_note}")
    return "\n".join(lines)
