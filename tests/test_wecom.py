#!/usr/bin/env python3
"""test_wecom.py — 企业微信主动推送单元测试

运行:
    python tests/test_wecom.py
"""

import asyncio
import json
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_outbox as ob
import cortexia_wecom as wecom


class FakeWS:
    """pong 会兑现的活连接；alive=False 时 pong 永远不来（模拟睡眠后的死连接）。"""

    def __init__(self, alive: bool = True):
        self.alive = alive
        self.sent: list[dict] = []
        self.closed = False

    async def ping(self, data=None):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        if self.alive:
            fut.set_result(0.0)
        return fut

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.closed = True


def _gateway(ws) -> wecom.WeComBot:
    gw = wecom.WeComBot(bot_id="b", secret="s", api_base="", allow={"alice"})
    gw.ws = ws
    return gw


def _item(item_id: str, kind: str = "brief") -> dict:
    return {"id": item_id, "kind": kind, "body": "测试正文", "channels": ["wecom"]}


def test_dead_connection_is_not_acked():
    old_timeout = wecom.PING_TIMEOUT
    wecom.PING_TIMEOUT = 0.05
    acked: list[str] = []
    old_ack = ob.ack
    ob.ack = lambda item_id, channel, **kw: acked.append(item_id) or True
    try:
        ws = FakeWS(alive=False)
        gw = _gateway(ws)
        delivered = asyncio.run(gw._deliver_items([_item("ntf_1")], ["alice"]))
    finally:
        ob.ack = old_ack
        wecom.PING_TIMEOUT = old_timeout

    assert delivered == 0, delivered
    assert acked == [], acked
    assert ws.closed, "死连接应被主动断开以触发重连"


def test_live_connection_sends_and_acks():
    acked: list[str] = []
    old_ack = ob.ack
    ob.ack = lambda item_id, channel, **kw: acked.append(item_id) or True
    try:
        ws = FakeWS()
        gw = _gateway(ws)
        delivered = asyncio.run(gw._deliver_items([_item("ntf_1"), _item("ntf_2")],
                                                  ["alice"]))
    finally:
        ob.ack = old_ack

    assert delivered == 2, delivered
    assert acked == ["ntf_1", "ntf_2"], acked
    assert len(ws.sent) == 1, ws.sent
    payload = ws.sent[0]
    assert payload["cmd"] == "aibot_send_msg"
    assert payload["body"]["chatid"] == "alice"
    assert "测试正文" in payload["body"]["markdown"]["content"]


if __name__ == "__main__":
    print("=" * 50)
    print("  企业微信推送 — 单元测试")
    print("=" * 50)
    print()

    test_dead_connection_is_not_acked()
    test_live_connection_sends_and_acks()

    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)