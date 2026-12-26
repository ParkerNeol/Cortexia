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

# 状态 JSON 里这些字段每次都变（心跳时间/运行时长/信号之类），不能拿来判断
# 指令是否生效，否则一条心跳就会让 changed 恒为真，误报"已生效"。
VOLATILE_STATE_KEYS = {
    "uptime", "ts", "timestamp", "time", "rssi", "heap", "free_heap",
    "ms", "millis", "seq",
}


def _strip_volatile(state) -> dict:
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if k not in VOLATILE_STATE_KEYS}


def _is_on(state) -> bool:
    if not isinstance(state, dict):
        return False
    value = state.get("on")
    if value is None:
        value = state.get("raw")
    return bool(value)


def _pct(state):
    if isinstance(state, dict):
        value = state.get("pct")
        if isinstance(value, (int, float)):
            return int(value)
    return None


def _describe(state) -> str:
    """把状态渲染成一句人话，用于回执摘要。"""
    if not isinstance(state, dict):
        return "无状态"
    if not _is_on(state) and not (state.get("pct") or 0):
        return "关灯"
    if not _is_on(state):
        return "关灯"
    pct = _pct(state)
    return f"亮度 {pct}%" if pct is not None else "开灯"


def _expect_met(command: str, value, before, after) -> bool:
    """按指令语义判断回读状态是否达到预期。语义不清楚时退回"有实质变化"。"""
    cmd = (command or "").strip()
    if cmd == "on":
        return _is_on(after)
    if cmd == "off":
        return isinstance(after, dict) and not _is_on(after)
    if cmd == "brightness":
        target = _pct(after)
        if target is None or value is None:
            return False
        try:
            return abs(target - int(value)) <= 2
        except (TypeError, ValueError):
            return False
    if cmd == "dim":
        b, a = _pct(before), _pct(after)
        if a is None:
            return False
        if b is None:
            return _strip_volatile(before) != _strip_volatile(after)
        return a < b or b <= 0  # 已在最低亮度也算到位
    if cmd == "bright":
        b, a = _pct(before), _pct(after)
        if a is None:
            return False
        if b is None:
            return _strip_volatile(before) != _strip_volatile(after)
        return a > b or b >= 100  # 已在最高亮度也算到位
    # 未知指令：只要有实质字段变化就算生效
    return _strip_volatile(before) != _strip_volatile(after)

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

    def wait_until(self, topic: str, predicate, timeout: float) -> str | None:
        """轮询到状态满足 predicate(parsed_state) 为止；超时返回最后一次状态。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            current = self.state.get(topic)
            if current is not None:
                try:
                    if predicate(_parse_state(current)):
                        return current
                except Exception:
                    pass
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
    devices = cfg.get("devices") or []
    for device in devices:
        if device.get("name") == wanted:
            return device
    if not wanted:
        return None
    # 模型常把中文别名（"台灯"）当 device 传进来，按 label 兜底匹配；
    # 只在一个设备命中时才认，避免多个硬件时误配。
    hits = [d for d in devices
            if wanted in (d.get("label") or "")
            or (d.get("label") or "") in wanted
            or wanted.lower() == (d.get("name") or "").lower()]
    if len(hits) == 1:
        return hits[0]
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
    command = (args.get("command") or "").strip()
    value = args.get("value")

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
                verified=False,
                note="板子当前离线，指令已进 broker，等它上线才会执行")

        info = link.client.publish(device.get("cmd_topic"), payload, qos=1)
        try:
            info.wait_for_publish(timeout=5)
        except Exception:
            pass
        if info.rc != 0:
            return _fail(f"发布失败 rc={info.rc}，检查 cmd_topic 和 broker 连接")

        before_state = _parse_state(before_raw)
        # 等到回读状态满足指令预期为止（不是等到"有任意变化"：心跳的 uptime
        # 每次都变，按原始字符串比较会恒为已生效，误报成功）。
        after_raw = link.wait_until(
            state_topic,
            lambda st: _expect_met(command, value, before_state, st),
            CHANGE_WAIT_SECONDS)

    before_state = _parse_state(before_raw)
    after_state = _parse_state(after_raw)
    verified = _expect_met(command, value, before_state, after_state)
    changed = _strip_volatile(before_state) != _strip_volatile(after_state)
    if verified:
        note = f"已生效：{_describe(before_state)} → {_describe(after_state)}"
    elif changed:
        note = (f"回读有变化但未达到预期指令效果："
                f"{_describe(before_state)} → {_describe(after_state)}，"
                f"板子可能没完全执行 {command}")
    else:
        note = (f"指令已发送但回读未确认生效（{_describe(after_state)}），"
                f"板子可能没收到或不支持该指令")
    return _ok(
        device=device.get("name"),
        sent=payload,
        online=(avail or "").strip() or None,
        state_before=before_state,
        state_after=after_state,
        changed=changed,
        verified=verified,
        note=note,
    )


def _with_meta(tool_name: str, result: dict) -> dict:
    import cortexia_tool_runtime as tool_runtime

    if not isinstance(result, dict):
        return {"ok": False, "error": f"{tool_name} 返回格式异常", "error_code": "INTERNAL"}
    if result.get("ok"):
        evidence: list[dict] = []
        status = "success"
        summary = result.get("note") or f"{tool_name} 完成"
        error = None
        if tool_name == "hw_command":
            changed = bool(result.get("changed"))
            online = result.get("online")
            # 旧调用方不带 verified 时退回 changed，保持向后兼容
            verified = bool(result.get("verified", changed))
            queued_offline = online == "offline"
            ok = queued_offline or verified
            if not ok:
                status = "partial"
                error = {"category": "verification", "retryable": True,
                         "reason": summary[:500]}
            evidence.append({
                "kind": "readback", "ok": ok,
                "changed": changed, "verified": verified, "online": online,
                "state_before": result.get("state_before"),
                "state_after": result.get("state_after"),
            })
        else:
            evidence.append({"kind": "self", "ok": True, "tool": tool_name})
        meta_kwargs = {"status": status, "summary": summary, "evidence": evidence}
        if error is not None:
            meta_kwargs["error"] = error
            if status == "partial" and not result.get("error_code"):
                result["error_code"] = "VERIFY_FAILED"
        result[tool_runtime.META_KEY] = tool_runtime.make_meta(**meta_kwargs)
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
