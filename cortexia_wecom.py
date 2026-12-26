"""Cortexia 企业微信智能机器人网关（长连接模式）。

架构：
    企业微信 ──WS──> cortexia_wecom.py ──HTTP/SSE──> cortexia_api.py (/chat/stream)

- 长连接模式无需公网 IP / 证书 / 加解密
- 收到消息后调本地 API 的流式接口，把工具进度转成微信流式消息
- 只认白名单 userid

用法：
    python cortexia_wecom.py
    python cortexia_wecom.py --api http://127.0.0.1:8765 --allow user

配置优先级：命令行 > 环境变量 > .cortexia/wecom.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import websockets

WS_URL = "wss://openws.work.weixin.qq.com"
ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / ".cortexia" / "wecom.json"

# 流式消息刷新节流：企业微信限制 30 条/分钟/会话
MIN_PUSH_INTERVAL = 2.5
# 企微流式消息 10 分钟后无法再更新（errcode 846608）。留 1 分钟余量，
# 到点后不再写流，改用普通消息推送最终结果，保证长任务也能收到回复。
STREAM_SOFT_LIMIT = 540
# 微信 markdown 单条上限 20480 字节，留余量
MAX_CONTENT_BYTES = 18000
# 主动推送前确认连接仍在线：等 ping/pong 的超时秒数
PING_TIMEOUT = 5.0
# 企微回调里的图片是限时签名 URL（约 5 分钟），收到必须立刻落盘
INBOX_DIR = ROOT / ".cortexia" / "wecom_inbox"
MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MEDIA_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}


def _log(msg: str) -> None:
    print(f"[wecom] {msg}", flush=True)


def _rid() -> str:
    return uuid.uuid4().hex


async def _download_image(url: str, msgid: str, index: int = 0) -> tuple[Path | None, str]:
    """下载回调里的图片，返回 (路径, 错误说明)。"""
    import httpx

    if not url:
        return None, "缺少图片地址"
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    stem = "".join(c for c in (msgid or _rid()) if c.isalnum())[:64] or _rid()
    if index:
        stem = f"{stem}_{index}"
    size = 0
    dest = INBOX_DIR / f"{stem}.jpg"
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                dest = INBOX_DIR / f"{stem}{_MEDIA_EXT.get(ctype, '.jpg')}"
                with dest.open("wb") as f:
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_IMAGE_BYTES:
                            raise ValueError("图片超过 20MB")
                        f.write(chunk)
        if not size:
            dest.unlink(missing_ok=True)
            return None, "图片内容为空"
        return dest, ""
    except httpx.HTTPStatusError as exc:
        dest.unlink(missing_ok=True)
        return None, f"HTTP {exc.response.status_code}"
    except Exception as exc:  # noqa: BLE001 - 下载失败退回文本提示
        dest.unlink(missing_ok=True)
        return None, f"{type(exc).__name__}: {exc}"[:200]


# 远程急停指令：本机 Esc 在手机上手按不到，用一条独立消息代替。
_STOP_COMMANDS = {
    "停", "停下", "停一下", "停止", "停止操作", "别动", "别动了",
    "急停", "紧急停止", "取消操作", "中止", "stop", "halt", "abort",
}


def _is_stop_command(content: str) -> bool:
    text = content.strip().strip("!！。.~～，, ")
    return text.lower() in _STOP_COMMANDS


def _truncate(text: str, limit: int = MAX_CONTENT_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[: limit - 20].decode("utf-8", "ignore") + "\n\n...(已截断)"


CST = timezone(timedelta(hours=8))


def _session_day(now: datetime | None = None) -> str:
    """07:30 换日：07:30 之前算前一天，之后算今天。"""
    now = now or datetime.now(CST)
    if now.hour < 7 or (now.hour == 7 and now.minute < 30):
        now = now - timedelta(days=1)
    return now.strftime("%Y%m%d")


def _load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            _log(f"配置读取失败 {CONFIG_PATH}: {exc}")
    return {}


class WeComBot:
    def __init__(self, bot_id: str, secret: str, api_base: str, allow: set[str],
                 tool_mode: str = "ask"):
        self.bot_id = bot_id
        self.secret = secret
        self.api_base = api_base.rstrip("/")
        self.allow = allow
        self.tool_mode = tool_mode
        self.ws = None
        self._stop = False
        self._pending_approvals: dict[str, dict] = {}

    # ------------------------------------------------------------------ 连接

    async def run(self) -> None:
        # 主动推送：轮询统一出站队列，有就发
        outbox_task = asyncio.create_task(self._poll_outbox())
        backoff = 1
        while not self._stop:
            try:
                await self._connect_once()
                backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log(f"连接断开: {type(exc).__name__}: {exc}，{backoff}s 后重连")
            if self._stop:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
        outbox_task.cancel()

    async def _poll_outbox(self) -> None:
        """每 30 秒扫一次出站队列，把可投递的消息发给白名单用户。

        队列由 cortexia_proactive_daemon.py / cortexia_brief.py / cortexia_proactive.py
        写入，去重、静默时段、配额都在 cortexia_outbox 里统一处理。
        """
        import cortexia_outbox as outbox

        while not self._stop:
            await asyncio.sleep(30)
            if self.ws is None:
                continue
            targets = sorted(self.allow) or []
            if not targets:
                continue
            try:
                items = outbox.pending_for("wecom")
            except Exception as exc:  # noqa: BLE001
                _log(f"读取出站队列失败: {exc}")
                continue
            if items:
                await self._deliver_items(items, targets)
            await self._poll_legacy_briefs(targets)

    async def _deliver_items(self, items: list[dict], targets: list[str]) -> int:
        import cortexia_outbox as outbox

        grouped: dict[str, list[dict]] = {}
        for item in items:
            grouped.setdefault(item.get("kind", "notice"), []).append(item)
        delivered = 0
        for kind, group in grouped.items():
            content = _truncate("\n\n".join(i.get("body", "") for i in group))
            sent = True
            for uid in targets:
                if not await self._send_msg(uid, content):
                    sent = False
                    break
            if not sent:
                # 连接可能已断（如睡眠唤醒），留在队列等下一轮重发
                _log(f"推送 {kind} 失败，保留待重试")
                break
            for item in group:
                outbox.ack(item["id"], "wecom")
            delivered += len(group)
            _log(f"推送 {kind} {len(group)} 条 -> {targets}")
        return delivered

    async def _poll_legacy_briefs(self, targets: list[str]) -> None:
        """兼容旧的 .cortexia/briefs/pending-*.json。"""
        briefs_dir = ROOT / ".cortexia" / "briefs"
        if not briefs_dir.exists():
            return
        for f in sorted(briefs_dir.glob("pending-*.json")):
            try:
                brief = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            content = brief.get("markdown") or ""
            if not content:
                try:
                    from cortexia_brief import render_markdown
                    content = render_markdown(brief)
                except Exception:
                    content = ""
            if not content:
                f.unlink(missing_ok=True)
                continue
            sent = True
            for uid in targets:
                if not await self._send_msg(uid, content):
                    sent = False
                    break
            if not sent:
                _log(f"晨报推送失败，保留 {f.name} 待重试")
                continue
            _log(f"晨报已推送 {f.name} -> {targets}")
            f.unlink(missing_ok=True)

    async def _connect_once(self) -> None:
        _log(f"连接 {WS_URL}")
        async with websockets.connect(WS_URL, ping_interval=None) as ws:
            self.ws = ws
            await ws.send(json.dumps({
                "cmd": "aibot_subscribe",
                "headers": {"req_id": _rid()},
                "body": {"bot_id": self.bot_id, "secret": self.secret},
            }))
            hb = asyncio.create_task(self._heartbeat(ws))
            try:
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    await self._dispatch(msg)
            finally:
                hb.cancel()
                self.ws = None
                _log(f"连接关闭 code={ws.close_code}")

    async def _heartbeat(self, ws) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await ws.send(json.dumps({"cmd": "ping", "headers": {"req_id": _rid()}}))
            except Exception:
                return

    # ------------------------------------------------------------------ 分发

    async def _dispatch(self, msg: dict) -> None:
        cmd = msg.get("cmd")
        if cmd == "aibot_msg_callback":
            asyncio.create_task(self._handle_message(msg))
        elif cmd == "aibot_event_callback":
            event = msg.get("body", {}).get("event", {}).get("eventtype")
            _log(f"事件: {event}")
            if event == "disconnected_event":
                _log("被新连接踢下线")
        elif msg.get("errcode", 0) != 0:
            _log(f"错误响应: {json.dumps(msg, ensure_ascii=False)}")

    async def _handle_message(self, msg: dict) -> None:
        body = msg.get("body", {})
        req_id = msg.get("headers", {}).get("req_id", "")
        userid = body.get("from", {}).get("userid", "")
        msgtype = body.get("msgtype", "")

        if self.allow and userid not in self.allow:
            _log(f"拒绝非白名单用户: {userid}")
            await self._respond(req_id, "未授权。", _rid(), True)
            return

        content, files, note = await self._extract_payload(body, msgtype)
        if note:
            await self._respond(req_id, note, _rid(), True)
            return
        if not content and not files:
            return

        # 远程急停：在手机上手按不到 Esc，用一条消息代替
        if _is_stop_command(content):
            ok = await self._abort_current()
            await self._respond(
                req_id,
                "已发送中止信号。" if ok else "中止信号发送失败，请重试。",
                _rid(),
                True,
            )
            return

        # 审批回复：1 批准一次 / 2 拒绝 / 3 总是批准
        pending = self._pending_approvals.get(userid)
        if content in ("1", "2", "3") and pending:
            decision = {"1": "once", "2": "reject", "3": "always"}[content]
            await self._resolve_approval(userid, pending, decision)
            await self._respond(req_id, f"已{'批准' if decision != 'reject' else '拒绝'}。", _rid(), True)
            return

        _log(f"消息 from={userid}: {content[:60]}{' [图片 %d]' % len(files) if files else ''}")
        stream_id = _rid()
        session_id = f"wecom_{userid}_{_session_day()}"

        try:
            await self._run_chat(req_id, stream_id, session_id, content, userid, files=files)
        except Exception as exc:
            _log(f"处理失败: {type(exc).__name__}: {exc}")
            await self._respond(req_id, f"处理出错: {exc}", stream_id, True)
        finally:
            # API 已把附件复制到 附件/，收件箱里的临时文件可以删了
            for path in files:
                Path(path).unlink(missing_ok=True)

    async def _extract_payload(self, body: dict, msgtype: str) -> tuple[str, list[str], str]:
        """取出文本与图片，返回 (文本, 本地图片路径列表, 拒绝说明)。"""
        if msgtype == "text":
            return (body.get("text", {}).get("content") or "").strip(), [], ""
        if msgtype not in ("image", "mixed"):
            return "", [], f"暂只支持文本和图片消息（收到 {msgtype}）"

        items = [body] if msgtype == "image" else (body.get("mixed", {}).get("msg_item") or [])
        msgid = body.get("msgid", "")
        texts: list[str] = []
        errors: list[str] = []
        files: list[str] = []
        for item in items:
            kind = item.get("msgtype")
            if kind == "text":
                text = (item.get("text", {}).get("content") or "").strip()
                if text:
                    texts.append(text)
            elif kind == "image":
                url = (item.get("image", {}) or {}).get("url") or ""
                path, err = await _download_image(url, msgid, index=len(files) + len(texts))
                if path:
                    files.append(str(path))
                else:
                    _log(f"图片下载失败: {err}")
                    errors.append(err)
        if not files and not texts:
            return "", [], f"图片没取到：{errors[0] if errors else '没有内容'}，请再发一次。"
        if errors:
            texts.append(f"（有 {len(errors)} 张图片没下载成功）")
        return "\n".join(texts), files, ""

    # ------------------------------------------------------------------ 审批

    async def _abort_current(self) -> bool:
        """调用 API 置中断标志，让正在跑的工具循环停下来。"""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.post(f"{self.api_base}/abort")
                ok = resp.status_code == 200
        except Exception as exc:
            _log(f"中止请求失败: {exc}")
            return False
        _log("收到远程急停指令")
        return ok

    async def _resolve_approval(self, userid: str, req: dict, decision: str) -> None:
        import httpx

        self._pending_approvals.pop(userid, None)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(
                    f"{self.api_base}/permissions/{req['id']}",
                    json={"decision": decision},
                )
        except Exception as exc:
            _log(f"审批回复失败: {exc}")

    async def _poll_approvals(self, userid: str, session_id: str) -> None:
        """对话进行中轮询待审批请求，有新请求就主动推给用户。"""
        import httpx

        seen: set[str] = set()
        while True:
            await asyncio.sleep(2)
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    resp = await client.get(
                        f"{self.api_base}/permissions/pending",
                        params={"scope": session_id},
                    )
                    requests = resp.json().get("requests", [])
            except Exception:
                continue
            for req in requests:
                rid = req.get("id")
                if not rid or rid in seen:
                    continue
                seen.add(rid)
                self._pending_approvals[userid] = req
                risk = "【高风险】" if req.get("risk") == "high" else ""
                text = (
                    f"工具请求审批{risk}\n"
                    f"操作: {req.get('action')}\n"
                    f"资源: {req.get('resource')}\n\n"
                    f"回复 1 批准一次 / 2 拒绝 / 3 总是批准"
                )
                await self._send_msg(userid, text)

    async def _send_msg(self, userid: str, content: str) -> bool:
        """主动推送单聊消息（不依赖回调）。返回是否确实发出。

        睡眠唤醒后旧连接可能已死但本地 send 不报错，所以先等一次
        pong 确认真在线；确认不了就断开重连，调用方不要 ack。
        """
        ws = self.ws
        if ws is None:
            return False
        try:
            pong = await asyncio.wait_for(ws.ping(), timeout=PING_TIMEOUT)
            await asyncio.wait_for(pong, timeout=PING_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            _log(f"连接无响应，主动断开重连: {type(exc).__name__}: {exc}")
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
            return False
        payload = {
            "cmd": "aibot_send_msg",
            "headers": {"req_id": _rid()},
            "body": {
                "chatid": userid,
                "chat_type": 1,
                "msgtype": "markdown",
                "markdown": {"content": content},
            },
        }
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
            return True
        except Exception as exc:
            _log(f"主动推送失败: {exc}")
            return False

    # ------------------------------------------------------------------ 对话

    async def _run_chat(self, req_id: str, stream_id: str, session_id: str,
                        content: str, userid: str, files: list[str] | None = None) -> None:
        import httpx

        await self._respond(req_id, "思考中...", stream_id, False)

        started = time.monotonic()
        final_text = ""
        last_push = 0.0
        progress: list[str] = []

        payload = {
            "message": content or "看看这张图片",
            "session_id": session_id,
            "tool_mode": self.tool_mode,
            "log_session": True,
            "stream": True,
        }
        if files:
            payload["files"] = list(files)

        poller = asyncio.create_task(self._poll_approvals(userid, session_id))
        try:
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream(
                    "POST", f"{self.api_base}/chat/stream", json=payload
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        try:
                            event = json.loads(line[5:].strip())
                        except Exception:
                            continue
                        etype = event.get("type")

                        if etype == "tool_start":
                            progress.append(f"- 正在 {event.get('tool')}...")
                        elif etype == "tool_result":
                            ok = "✓" if event.get("ok") else "✗"
                            progress.append(f"- {ok} {event.get('tool')}")
                        elif etype == "task_report":
                            # 阶段成果：单独推一条普通消息，不覆盖主 stream、不打断任务
                            txt = str(event.get("text") or "").strip()
                            if txt:
                                await self._send_msg(userid, f"【阶段汇报】{txt}")
                                progress.append(f"- 阶段：{txt}")
                            continue
                        elif etype == "response":
                            final_text = event.get("response", "")
                        elif etype == "error":
                            final_text = f"出错: {event.get('error')}"
                        else:
                            continue

                        now = time.monotonic()
                        if (etype != "response" and now - last_push >= MIN_PUSH_INTERVAL
                                and now - started < STREAM_SOFT_LIMIT):
                            last_push = now
                            preview = "\n".join(progress[-6:]) or "处理中..."
                            await self._respond(req_id, preview, stream_id, False)
        finally:
            poller.cancel()
            self._pending_approvals.pop(userid, None)

        if not final_text:
            final_text = "（无回复）"
        if time.monotonic() - started >= STREAM_SOFT_LIMIT:
            # 流式窗口已过，更新必被拒；改用普通消息保证用户收到结果
            await self._send_msg(userid, _truncate(final_text))
            _log(f"回复完成 {len(final_text)} 字（流超时，已改普通消息推送）")
        else:
            await self._respond(req_id, _truncate(final_text), stream_id, True)
            _log(f"回复完成 {len(final_text)} 字")

    async def _respond(self, req_id: str, content: str, stream_id: str, finish: bool) -> None:
        if self.ws is None:
            return
        payload = {
            "cmd": "aibot_respond_msg",
            "headers": {"req_id": req_id},
            "body": {
                "msgtype": "stream",
                "stream": {"id": stream_id, "finish": finish, "content": content},
            },
        }
        try:
            await self.ws.send(json.dumps(payload, ensure_ascii=False))
        except Exception as exc:
            _log(f"发送失败: {exc}")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    # 单实例锁：同一 BotID 只能一个长连接，重复启动会互踢
    lock_path = ROOT / ".cortexia" / "wecom.lock"
    lock_path.parent.mkdir(exist_ok=True)
    try:
        import msvcrt
        lock_file = lock_path.open("w")
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    except (OSError, ImportError):
        _log("已有实例在运行，退出")
        sys.exit(0)

    cfg = _load_config()
    ap = argparse.ArgumentParser(description="Cortexia 企业微信网关")
    ap.add_argument("--bot-id", default=os.environ.get("WECOM_BOT_ID") or cfg.get("bot_id", ""))
    ap.add_argument("--secret", default=os.environ.get("WECOM_SECRET") or cfg.get("secret", ""))
    ap.add_argument("--api", default=os.environ.get("CORTEXIA_API") or cfg.get("api_base", "http://127.0.0.1:8765"))
    ap.add_argument("--allow", default=os.environ.get("WECOM_ALLOWED_USERS") or ",".join(cfg.get("allowed_users", [])))
    ap.add_argument("--tool-mode",
                    default=os.environ.get("WECOM_TOOL_MODE") or cfg.get("tool_mode", "ask"),
                    choices=["off", "readonly", "ask", "auto", "trust"])
    args = ap.parse_args()

    if not args.bot_id or not args.secret:
        print("缺少 bot_id / secret，请在 .cortexia/wecom.json 或环境变量中配置", file=sys.stderr)
        sys.exit(1)

    allow = {u.strip() for u in args.allow.split(",") if u.strip()}
    _log(f"启动 bot_id={args.bot_id} api={args.api} 白名单={sorted(allow) or '（无，全部放行）'} "
         f"工具模式={args.tool_mode}")

    bot = WeComBot(args.bot_id, args.secret, args.api, allow, tool_mode=args.tool_mode)
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        _log("已停止")


if __name__ == "__main__":
    main()
