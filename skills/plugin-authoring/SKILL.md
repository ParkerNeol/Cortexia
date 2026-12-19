---
name: plugin-authoring
description: 当用户要新增、修改或排查 Cortexia 插件（plugins/<name>/）时使用，说明 plugin.json 字段、入口模块契约、risk 分级与校验流程
---

# 写一个 Cortexia 插件

插件 = 能注册新工具的 Python 包。技能只给模型看说明书，插件能加工具函数。

## 目录结构

```
plugins/<name>/
├── plugin.json    # 元数据 + 工具声明
├── tools.py       # 入口模块
└── SKILL.md       # 可选
```

`name` 必须 kebab-case 且**与目录名一致**。

## plugin.json

```json
{
  "name": "my-plugin",
  "description": "一句话说明",
  "entry": "tools.py",
  "enabled": true,
  "tools": [
    {
      "name": "my_tool",
      "description": "模型看到的就是这句，写清什么时候该调",
      "input_schema": {"type": "object", "properties": {"arg": {"type": "string"}}, "required": ["arg"]},
      "risk": "normal"
    }
  ]
}
```

工具名：小写字母开头，只含 `a-z0-9_`，不能跟内置工具或别的插件重名。

## risk 分级

| risk | auto | ask | readonly |
|---|---|---|---|
| `readonly` | 放行 | 放行 | 放行 |
| `normal` | 放行 | 审批 | 拒绝 |
| `high` | 审批 | 审批 | 拒绝 |

只读信息用 `readonly`；有副作用可逆（写工作区文件）用 `normal`；
不可逆或影响系统外部（点击、发消息、删数据、执行脚本）用 `high`。

## 入口模块

只要求导出 `execute(tool_name: str, args: dict, ctx) -> dict`，必须返回 dict。
`ctx` 是 `WorkspaceToolContext`，可读 `ctx.vault_dir` / `ctx.workspace`。

**不要自己调 `ctx.permission.check`** —— 框架层已按 risk 调过，再调会重复审批。
出错返回 `{"ok": False, "error": "原因"}`。

## 可复用基础设施

- `cortexia_ocr` — Windows 自带 OCR。`available()` / `recognize(img)` / `find_text(img, "提交")`
  （中文多字词内部已按行合并）/ `dump_text(img)`。依赖 `winsdk`。
- `cortexia_windows` — `list_windows()` / `active_window()` / `find_window("Chrome")`。
- `cortexia_localclaw.core.LocalClawCore` — `screenshot()` / `click(x,y)` / `type()` /
  `press()` / `scroll()` / `find(template)` / `wait(s)`。

## 感知闭环（GUI 类插件必读）

模型看不见屏幕，只有动作没有感知就是盲操作。GUI 插件要提供三样：

1. **看**：动作后截屏，路径返回给模型
2. **找**：按文字/图片定位，别让模型猜坐标
3. **验**：等状态出现（`claw_wait_for`）确认成功

## 脚本模式

复杂多步操作用 `claw_script` 一次执行完。脚本里可用 `core` / `ocr` / `windows` / `time` /
`screenshot()`，结果放 `result`。risk 必须 `high`，审批弹窗展示脚本全文。

## 校验

```bash
python cortexia-ai.py plugin check     # 有问题退出码 1
python cortexia-ai.py plugin list      # 看工具清单和 risk
```

## 常见失败

- **改了 tools.py 不生效**：入口模块只加载一次，重启后端。改 `enabled` 热生效。
- **工具名撞了**：`plugin check` 报重名，换前缀（`claw_`、`pdf_`）。
- **模型不调**：`description` 没写清触发场景，写成「当<场景>时用，<做什么>」。
- **设置页看不到**：插件不在 `plugins/` 或 `.cortexia/plugins/`，或 manifest 解析失败。
- **打包版启停失败**：代码目录只读，`set_plugin_enabled` 会自动复制到 `CORTEXIA_HOME/plugins`。

最后校验: 2026-11-28
