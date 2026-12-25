"""hardware 插件入口：管理本机硬件设备的交互通道。

设备清单是数据，放在 .cortexia/hardware.json；工具本身不写死任何设备。
当前只支持 MQTT 设备（ESP8266/ESP32 一类），协议要点：
  发指令 → <ns>/cmd，载荷是固件认的裸字符串（lamp_on / brightness 60）
  读状态 ← <ns>/state，retained JSON
  在线判断 ← <ns>/avail，遗嘱 online / offline

权限由框架层按 plugin.json 的 risk 声明统一执行，这里不调 permission.check。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

_ROOT = Path(os.environ.get("CORTEXIA_HOME") or Path(__file__).resolve().parents[2])
CONFIG_PATH = _ROOT / ".cortexia" / "hardware.json"

DEFAULT_CONFIG = {
    "broker": {"host": "broker.emqx.io", "port": 1883,
               "username": "", "password": ""},
    "devices": [
        {
            "name": "desk_lamp",
            "label": "桌面台灯（ESP8266，雷达感应）",
            "type": "mqtt",
            "cmd_topic": "desk-a9f3/cmd",
            "state_topic": "desk-a9f3/state",
            "avail_topic": "desk-a9f3/avail",
            "commands": {
                "on": "lamp_on",
                "off": "lamp_off",
                "brightness": "brightness {value}",
                "dim": "dim_desk_lamp {value}",
                "bright": "up_desk_lamp {value}",
            },
        }
    ],
}

# retained 状态到达很快，连上后等这么久就够；发指令后最多等这么久看变化
STATE_WAIT_SECONDS = 1.5
CHANGE_WAIT_SECONDS = 2.5
POLL_INTERVAL = 0.05

_links: dict[tuple, "_Link"] = {}
_links_lock = threading.Lock()
_call_lock = threading.Lock()


def _ok(**payload) -> dict:
    return {"ok": True, **payload}


def _fail(message: str) -> dict:
    return {"ok": False, "error": message}


def load_config() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("devices"), list):
            return data
    except Exception:
        pass
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
    except Exception:
        pass
    return DEFAULT_CONFIG


class _Link:
    """一个 broker 连接，跨调用复用；订阅全部设备的状态主题。"""

    def __init__(self, broker: dict, devices: list[dict]):
        import paho.mqtt.client as mqtt

        self.state: dict[str, str] = {}
        self.avail: dict[str, str] = {}
        self.updated = threading.Event()
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"cortexia-hw-{uuid.uuid4().hex[:8]}")
        if broker.get("username"):
            self.client.username_pw_set(broker["username"],
                                        broker.get("password", ""))
        self._topics = [(d.get("state_topic"), "state") for d in devices]
        self._topics += [(d.get("avail_topic"), "avail") for d in devices]
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        host = broker.get("host") or "broker.emqx.io"
        port = int(broker.get("port") or 1883)
        self.client.connect(host, port, 20)
        self.client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code,
                    properties=None) -> None:
        topics = [(t, 0) for t, _ in self._topics if t]
        if topics:
            client.subscribe(topics)

    def _on_message(self, client, userdata, msg) -> None:
        payload = msg.payload.decode("utf-8", "replace")
        for topic, kind in self._topics:
            if topic != msg.topic:
                continue
            if kind == "state":
                self.state[topic] = payload
            else:
                self.avail[topic] = payload
        self.updated.set()

    def wait_for(self, store: dict, topic: str, timeout: float) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if topic in store:
                return store[topic]
            self.updated.wait(POLL_INTERVAL)
        return store.get(topic)

    def wait_change(self, topic: str, before: str | None,
                    timeout: float) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            current = self.state.get(topic)
            if current is not None and current != before:
                return current
            self.updated.wait(POLL_INTERVAL)
        return self.state.get(topic)

    def close(self) -> None:
        try:
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:
            pass


def _get_link(cfg: dict, devices: list[dict]) -> _Link:
    broker = cfg.get("broker") or {}
    key = (broker.get("host"), int(broker.get("port") or 1883),
           broker.get("username") or "")
    link = _links.get(key)
    # 睡眠唤醒后旧 socket 可能已死但 paho 还没发现，状态读不到就重建连接
    if link is not None and not link.client.is_connected():
        link.close()
        link = None
    if link is None:
        link = _Link(broker, devices)
        _links[key] = link
    return link


def _find_device(cfg: dict, name: str) -> dict | None:
    wanted = (name or "").strip()
    for device in cfg.get("devices") or []:
        if device.get("name") == wanted:
            return device
    return None


def _parse_state(raw: str | None) -> dict | str | None:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return raw


def hw_devices(args: dict, ctx) -> dict:
    cfg = load_config()
    devices = []
    for device in cfg.get("devices") or []:
        devices.append({
            "name": device.get("name"),
            "label": device.get("label") or device.get("name"),
            "type": device.get("type") or "mqtt",
            "commands": sorted((device.get("commands") or {}).keys()),
        })
    return _ok(devices=devices, config_path=str(CONFIG_PATH))


def hw_status(args: dict, ctx) -> dict:
    try:
        import paho.mqtt.client  # noqa: F401
    except ImportError:
        return _fail("缺少 paho-mqtt，先 pip install paho-mqtt")

    cfg = load_config()
    devices = cfg.get("devices") or []
    name = (args.get("device") or "").strip()
    if name:
        device = _find_device(cfg, name)
        if device is None:
            return _fail(f"没有这个设备：{name}。可用：{[d.get('name') for d in devices]}")
        targets = [device]
    else:
        targets = devices

    with _call_lock:
        try:
            link = _get_link(cfg, devices)
        except Exception as exc:  # noqa: BLE001 - broker 不通要如实说
            return _fail(f"连接 broker 失败：{type(exc).__name__}: {exc}")
        result = []
        for device in targets:
            state_topic = device.get("state_topic")
            avail_topic = device.get("avail_topic")
            raw = link.wait_for(link.state, state_topic, STATE_WAIT_SECONDS)
            avail = link.wait_for(link.avail, avail_topic, STATE_WAIT_SECONDS) \
                if avail_topic else None
            result.append({
                "device": device.get("name"),
                "label": device.get("label") or device.get("name"),
                "online": (avail or "").strip() or None,
                "state": _parse_state(raw),
                "raw": raw,
            })
    if not name:
        return _ok(devices=result)
    return _ok(**result[0])


def _render_command(device: dict, command: str, value) -> tuple[str | None, str]:
    commands = device.get("commands") or {}
    template = commands.get((command or "").strip())
    if not template:
        return None, f"设备 {device.get('name')} 没有指令 {command}，可用：{sorted(commands)}"
    if "{value}" in template:
        if value is None:
            return None, f"指令 {command} 需要 value（数字）"
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None, f"value 必须是整数，收到 {value!r}"
        return template.replace("{value}", str(number)), ""
    return template, ""


def hw_command(args: dict, ctx) -> dict:
    try:
        import paho.mqtt.client  # noqa: F401
    except ImportError:
        return _fail("缺少 paho-mqtt，先 pip install paho-mqtt")

    cfg = load_config()
    device = _find_device(cfg, args.get("device") or "")
    if device is None:
        return _fail(
            f"没有这个设备：{args.get('device')}。可用："
            f"{[d.get('name') for d in cfg.get('devices') or []]}")

    payload, error = _render_command(device, args.get("command") or "",
                                     args.get("value"))
    if error:
        return _fail(error)

    state_topic = device.get("state_topic")
    avail_topic = device.get("avail_topic")

    with _call_lock:
        try:
            link = _get_link(cfg, cfg.get("devices") or [])
        except Exception as exc:  # noqa: BLE001
            return _fail(f"连接 broker 失败：{type(exc).__name__}: {exc}")

        before_raw = link.wait_for(link.state, state_topic, STATE_WAIT_SECONDS)
        avail = link.wait_for(link.avail, avail_topic, STATE_WAIT_SECONDS) \
            if avail_topic else None
        if (avail or "").strip() == "offline":
            return _ok(
                device=device.get("name"), sent=payload, online="offline",
                state_before=_parse_state(before_raw), changed=False,
                note="板子当前离线，指令已进 broker，等它上线才会执行")

        info = link.client.publish(device.get("cmd_topic"), payload, qos=1)
        try:
            info.wait_for_publish(timeout=5)
        except Exception:
            pass
        if info.rc != 0:
            return _fail(f"发布失败 rc={info.rc}，检查 cmd_topic 和 broker 连接")

        after_raw = link.wait_change(state_topic, before_raw,
                                     CHANGE_WAIT_SECONDS)

    changed = after_raw is not None and after_raw != before_raw
    return _ok(
        device=device.get("name"),
        sent=payload,
        online=(avail or "").strip() or None,
        state_before=_parse_state(before_raw),
        state_after=_parse_state(after_raw),
        changed=changed,
        note="状态已变化，指令生效" if changed
        else "状态没变化：可能板子没收到，或指令没有改变当前状态",
    )


def _with_meta(tool_name: str, result: dict) -> dict:
    import cortexia_tool_runtime as tool_runtime

    if not isinstance(result, dict):
        return {"ok": False, "error": f"{tool_name} 返回格式异常", "error_code": "INTERNAL"}
    if result.get("ok"):
        evidence: list[dict] = []
        if tool_name == "hw_command":
            changed = bool(result.get("changed"))
            online = result.get("online")
            evidence.append({
                "kind": "readback", "ok": changed or online == "offline",
                "changed": changed, "online": online,
                "state_before": result.get("state_before"),
                "state_after": result.get("state_after"),
            })
        else:
            evidence.append({"kind": "self", "ok": True, "tool": tool_name})
        result[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status="success", summary=result.get("note") or f"{tool_name} 完成",
            evidence=evidence)
    else:
        msg = str(result.get("error") or f"{tool_name} 失败")
        code = str(result.get("error_code") or "") or tool_runtime.infer_error_code(msg) or "INTERNAL"
        result["error_code"] = code
        result[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status="timeout" if code == "TIMEOUT" else "failed", summary=msg[:200],
            evidence=[{"kind": "self", "ok": False, "tool": tool_name, "error_code": code}],
            error={"category": tool_runtime.error_info(code)["category"],
                   "retryable": tool_runtime.error_info(code)["retryable"],
                   "reason": msg[:500]})
    return result


def execute(tool_name: str, args: dict, ctx) -> dict:
    handlers = {
        "hw_devices": hw_devices,
        "hw_status": hw_status,
        "hw_command": hw_command,
    }
    handler = handlers.get(tool_name)
    if handler is None:
        return _fail(f"未知工具：{tool_name}")
    try:
        result = handler(args or {}, ctx)
    except Exception as exc:  # noqa: BLE001 - 插件错误要让模型看见原因
        result = _fail(f"{type(exc).__name__}: {exc}")
    return _with_meta(tool_name, result)
