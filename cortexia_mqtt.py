#!/usr/bin/env python3
"""cortexia_mqtt — MQTT 连接管理（Cortexia 的"手"伸向物理世界）。

一个进程内单例，持有到 broker 的长连接，维护订阅和消息环形缓冲。
前端通过 cortexia_api.py 的 /mqtt/* 端点操作它。

设计要点：
  - 连接生命周期独立于页面刷新：前端断开 SSE 不影响 MQTT 连接
  - 消息进环形缓冲，新订阅者能拿到最近的历史，不会只看到连接之后的
  - 所有回调在 paho 的网络线程里跑，共享状态加锁
"""

import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

try:
    import paho.mqtt.client as mqtt
    _HAS_PAHO = True
except ImportError:
    _HAS_PAHO = False

from cortexia_workspace import VAULT_DIR


def _config_file() -> Path:
    return VAULT_DIR / ".cortexia" / "mqtt.json"

# 消息缓冲上限：调试页看最近的足够，不无限增长吃内存
MESSAGE_BUFFER = 500


class MqttManager:
    """单例 MQTT 连接管理器。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._client: Optional["mqtt.Client"] = None
        self._connected = False
        self._error = ""
        self._config: dict = {}
        self._subscriptions: dict[str, int] = {}   # topic -> qos
        self._messages: deque = deque(maxlen=MESSAGE_BUFFER)
        self._msg_seq = 0
        self._listeners: list = []                 # SSE 回调

    # ── 配置持久化 ─────────────────────────────────────────────────────

    def load_config(self) -> dict:
        """读 .cortexia/mqtt.json，不存在时返回默认值。"""
        try:
            data = json.loads(_config_file().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        with self._lock:
            self._config = {
                "host": data.get("host", "localhost"),
                "port": int(data.get("port", 1883)),
                "username": data.get("username", ""),
                "password": data.get("password", ""),
                "client_id": data.get("client_id", ""),
                "keepalive": int(data.get("keepalive", 60)),
                "tls": bool(data.get("tls", False)),
                "presets": data.get("presets", []),
            }
            return dict(self._config)

    def save_config(self, config: dict) -> dict:
        """写 .cortexia/mqtt.json。密码明文存本机配置，和 LLM key 同等级。"""
        with self._lock:
            merged = dict(self._config)
            for key in ("host", "port", "username", "password",
                        "client_id", "keepalive", "tls", "presets"):
                if key in config:
                    merged[key] = config[key]
            self._config = merged
            cfg = _config_file()
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(
                json.dumps(merged, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return dict(merged)

    # ── 连接 ───────────────────────────────────────────────────────────

    def connect(self, config: dict | None = None) -> dict:
        """连到 broker。已连接时先断开再重连。"""
        if not _HAS_PAHO:
            return {"ok": False, "error": "paho-mqtt 未安装，请 pip install paho-mqtt"}

        if config:
            self.save_config(config)

        with self._lock:
            cfg = dict(self._config)
            self._disconnect_locked()

            client_id = cfg.get("client_id") or f"cortexia-{int(time.time())}"
            client = mqtt.Client(
                mqtt.CallbackAPIVersion.VERSION2,
                client_id=client_id,
            )
            if cfg.get("username"):
                client.username_pw_set(cfg["username"], cfg.get("password") or "")
            if cfg.get("tls"):
                client.tls_set()

            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message

            self._client = client
            self._error = ""
            try:
                client.connect(
                    cfg.get("host", "localhost"),
                    int(cfg.get("port", 1883)),
                    int(cfg.get("keepalive", 60)),
                )
                client.loop_start()
            except Exception as exc:
                self._client = None
                self._error = str(exc)
                return {"ok": False, "error": self._error}

            return {"ok": True, "client_id": client_id}

    def disconnect(self) -> dict:
        with self._lock:
            self._disconnect_locked()
            return {"ok": True}

    def _disconnect_locked(self):
        if self._client is not None:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self._connected = False

    # ── paho 回调 ──────────────────────────────────────────────────────

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        with self._lock:
            self._connected = reason_code == 0
            if not self._connected:
                self._error = f"连接被拒绝: {reason_code}"
                return
            self._error = ""
            # 重连后自动恢复订阅
            for topic, qos in self._subscriptions.items():
                try:
                    client.subscribe(topic, qos=qos)
                except Exception:
                    pass

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        with self._lock:
            self._connected = False
            if reason_code != 0:
                self._error = f"连接断开: {reason_code}"

    def _on_message(self, client, userdata, msg):
        try:
            payload = msg.payload.decode("utf-8", errors="replace")
        except Exception:
            payload = repr(msg.payload)
        with self._lock:
            self._msg_seq += 1
            entry = {
                "seq": self._msg_seq,
                "topic": msg.topic,
                "payload": payload,
                "qos": msg.qos,
                "retain": bool(msg.retain),
                "ts": time.time(),
                "direction": "in",
            }
            self._messages.append(entry)
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass

    # ── 订阅 / 发布 ────────────────────────────────────────────────────

    def subscribe(self, topic: str, qos: int = 0) -> dict:
        with self._lock:
            if self._client is None or not self._connected:
                return {"ok": False, "error": "未连接"}
            try:
                self._client.subscribe(topic, qos=qos)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            self._subscriptions[topic] = qos
            return {"ok": True, "topic": topic, "qos": qos}

    def unsubscribe(self, topic: str) -> dict:
        with self._lock:
            if self._client is None or not self._connected:
                return {"ok": False, "error": "未连接"}
            try:
                self._client.unsubscribe(topic)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            self._subscriptions.pop(topic, None)
            return {"ok": True, "topic": topic}

    def publish(self, topic: str, payload: str, qos: int = 0,
                retain: bool = False) -> dict:
        with self._lock:
            if self._client is None or not self._connected:
                return {"ok": False, "error": "未连接"}
            try:
                info = self._client.publish(topic, payload, qos=qos, retain=retain)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            self._msg_seq += 1
            entry = {
                "seq": self._msg_seq,
                "topic": topic,
                "payload": payload,
                "qos": qos,
                "retain": retain,
                "ts": time.time(),
                "direction": "out",
            }
            self._messages.append(entry)
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass
        return {"ok": True, "mid": info.mid}

    # ── 状态 / 消息流 ──────────────────────────────────────────────────

    def status(self) -> dict:
        with self._lock:
            return {
                "connected": self._connected,
                "error": self._error,
                "config": {k: v for k, v in self._config.items() if k != "password"},
                "has_password": bool(self._config.get("password")),
                "subscriptions": dict(self._subscriptions),
                "message_count": len(self._messages),
                "paho_available": _HAS_PAHO,
            }

    def messages(self, since: int = 0, limit: int = 200) -> list[dict]:
        """返回 seq > since 的消息，最多 limit 条。"""
        with self._lock:
            out = [m for m in self._messages if m["seq"] > since]
        return out[-limit:]

    def add_listener(self, cb) -> None:
        with self._lock:
            self._listeners.append(cb)

    def remove_listener(self, cb) -> None:
        with self._lock:
            try:
                self._listeners.remove(cb)
            except ValueError:
                pass


# 进程内单例
_manager: Optional[MqttManager] = None
_manager_lock = threading.Lock()


def get_manager() -> MqttManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = MqttManager()
            _manager.load_config()
        return _manager
