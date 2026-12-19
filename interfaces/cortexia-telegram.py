#!/usr/bin/env python3
"""cortexia-telegram — Telegram 机器人适配器

让用户通过 Telegram 与 Cortexia 交互。

用法:
    # 先启动 API 服务器
    python cortexia-api.py --port 8765

    # 再启动 Telegram 机器人
    export TELEGRAM_BOT_TOKEN="你的机器人Token"
    python cortexia-telegram.py --api-url http://127.0.0.1:8765

    # 或直接指定 token
    python cortexia-telegram.py --token "你的机器人Token"
"""

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# 依赖检查
# ---------------------------------------------------------------------------

try:
    import requests
except ImportError:
    print("需要安装 requests: pip install requests")
    sys.exit(1)

try:
    from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import (
        Application, CommandHandler, MessageHandler, filters,
        CallbackQueryHandler, ConversationHandler,
    )
except ImportError:
    print("需要安装 python-telegram-bot: pip install python-telegram-bot")
    sys.exit(1)

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("cortexia-telegram")

# 会话状态
USER_SESSIONS: dict[int, str] = {}  # chat_id -> session_id

# 等待中标记（防止处理中重复消息）
PROCESSING: set[int] = set()

# ---------------------------------------------------------------------------
# API 客户端
# ---------------------------------------------------------------------------

class CortexiaClient:
    """Cortexia REST API 的简单客户端。"""

    def __init__(self, api_url: str):
        self.api_url = api_url.rstrip("/")
        self.session = requests.Session()
        self.session.timeout = 120

    def health(self) -> bool:
        try:
            r = self.session.get(f"{self.api_url}/health", timeout=5)
            return r.status_code == 200
        except Exception:
            return False

    def chat(self, message: str, session_id: str = None) -> tuple[str, str]:
        """发送消息，返回 (response_text, session_id)。"""
        payload = {"message": message}
        if session_id:
            payload["session_id"] = session_id

        r = self.session.post(
            f"{self.api_url}/chat",
            json=payload,
            timeout=120,
        )
        r.raise_for_status()
        data = r.json()
        return data["response"], data["session_id"]

    def search_knowledge(self, query: str, max_results: int = 5) -> list[dict]:
        """搜索知识库。"""
        r = self.session.post(
            f"{self.api_url}/knowledge/search",
            json={"query": query, "max_results": max_results},
            timeout=15,
        )
        r.raise_for_status()
        return r.json().get("notes", [])


# ---------------------------------------------------------------------------
# Telegram 处理器
# ---------------------------------------------------------------------------

def format_response(text: str, max_length: int = 4000) -> list[str]:
    """将长响应分割为多个 Telegram 消息（支持 Markdown）。"""
    if len(text) <= max_length:
        return [text]

    parts = []
    while text:
        if len(text) <= max_length:
            parts.append(text)
            break
        # 在段落边界处分割
        split_at = text.rfind("\n\n", 0, max_length)
        if split_at == -1:
            split_at = text.rfind("\n", 0, max_length)
        if split_at == -1:
            split_at = max_length
        parts.append(text[:split_at])
        text = text[split_at:].strip()
    return parts


async def start(update: Update, context):
    """处理 /start 命令。"""
    await update.message.reply_text(
        "🤖 *Cortexia Telegram Bot*\n\n"
        "通过 Telegram 与你的个人知识管理系统对话。\n\n"
        "可用命令：\n"
        "/start — 显示此帮助\n"
        "/status — 查看系统状态\n"
        "/search <关键词> — 搜索知识库\n"
        "/new — 开始新会话\n"
        "/help — 显示帮助\n\n"
        "直接发送消息即可开始对话。",
        parse_mode="Markdown",
    )


async def help_cmd(update: Update, context):
    await start(update, context)


async def status(update: Update, context):
    """处理 /status 命令。"""
    client: CortexiaClient = context.bot_data.get("cortexia_client")
    if not client:
        await update.message.reply_text("❌ 未连接到 Cortexia API 服务器")
        return

    try:
        r = requests.get(f"{client.api_url}/status", timeout=5)
        if r.status_code == 200:
            s = r.json()
            msg = (
                f"📊 *Cortexia 状态*\n\n"
                f"云团数: {s.get('clouds', '?')}\n"
                f"知识笔记: {s.get('知识_count', 0)}\n"
                f"经验笔记: {s.get('经验_count', 0)}\n"
                f"活跃会话: {s.get('sessions_active', 0)}\n"
                f"API 版本: {s.get('version', '?')}"
            )
            await update.message.reply_text(msg, parse_mode="Markdown")
        else:
            await update.message.reply_text(f"❌ API 返回错误: {r.status_code}")
    except Exception as e:
        await update.message.reply_text(f"❌ 连接失败: {e}")


async def search(update: Update, context):
    """处理 /search 命令。"""
    query = " ".join(context.args)
    if not query:
        await update.message.reply_text("用法: /search <关键词>")
        return

    client: CortexiaClient = context.bot_data.get("cortexia_client")
    if not client:
        await update.message.reply_text("❌ 未连接到 Cortexia API 服务器")
        return

    await update.message.reply_text(f"🔍 正在搜索: `{query}`...", parse_mode="Markdown")

    try:
        notes = client.search_knowledge(query)
        if not notes:
            await update.message.reply_text("😕 没有找到相关笔记")
            return

        msg = f"📚 *搜索结果: {query}*\n\n"
        for n in notes[:5]:
            title = n.get("title", "?")
            score = n.get("score", 0)
            ntype = n.get("type", "?")
            msg += f"• `[{ntype}]` *{title}* (评分: {score:.2f})\n"

        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception as e:
        await update.message.reply_text(f"❌ 搜索失败: {e}")


async def new_session(update: Update, context):
    """开始新会话。"""
    chat_id = update.effective_chat.id
    if chat_id in USER_SESSIONS:
        old_id = USER_SESSIONS[chat_id]
        logger.info(f"Chat {chat_id}: 重置会话 {old_id}")
    USER_SESSIONS[chat_id] = ""
    await update.message.reply_text("🔄 已开始新会话！")


async def handle_message(update: Update, context):
    """处理普通消息。"""
    chat_id = update.effective_chat.id
    user_text = update.message.text.strip()

    if not user_text:
        return

    # 防止重复处理
    if chat_id in PROCESSING:
        await update.message.reply_text("⏳ 正在处理上一条消息，请稍候...")
        return

    client: CortexiaClient = context.bot_data.get("cortexia_client")
    if not client:
        await update.message.reply_text("❌ 未连接到 Cortexia API 服务器")
        return

    PROCESSING.add(chat_id)

    try:
        # 先发一个"正在思考"消息
        thinking_msg = await update.message.reply_text("⏳ 思考中...")

        # 调用 API
        session_id = USER_SESSIONS.get(chat_id, "")
        response_text, new_session_id = client.chat(user_text, session_id)

        # 保存会话
        USER_SESSIONS[chat_id] = new_session_id

        # 删除思考消息
        await thinking_msg.delete()

        # 分割长文本并发送
        parts = format_response(response_text)
        for i, part in enumerate(parts):
            if i == 0:
                await update.message.reply_text(part)
            else:
                await context.bot.send_message(chat_id=chat_id, text=part)

    except requests.exceptions.Timeout:
        await update.message.reply_text("⏰ 处理超时，请重试或简化问题。")
    except requests.exceptions.ConnectionError:
        await update.message.reply_text("🔌 无法连接到 Cortexia API 服务器。请确认服务器已启动。")
    except Exception as e:
        logger.error(f"Chat {chat_id} 错误: {e}")
        await update.message.reply_text(f"❌ 出错了: {str(e)[:200]}")
    finally:
        PROCESSING.discard(chat_id)


async def error_handler(update: Update, context):
    """全局错误处理。"""
    logger.error(f"更新 {update} 导致错误 {context.error}")


# ---------------------------------------------------------------------------
# 主函数
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Cortexia Telegram 机器人")
    parser.add_argument("--api-url", default="http://127.0.0.1:8765", help="Cortexia API 地址")
    parser.add_argument("--token", default="", help="Telegram Bot Token")
    parser.add_argument("--debug", action="store_true", help="调试模式")
    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    # 获取 Bot Token
    token = args.token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        print("错误：需要提供 Telegram Bot Token")
        print("  方式1: python cortexia-telegram.py --token '你的Token'")
        print("  方式2: export TELEGRAM_BOT_TOKEN='你的Token'")
        sys.exit(1)

    # 测试 API 连接
    client = CortexiaClient(args.api_url)
    if not client.health():
        print(f"⚠  警告: Cortexia API 服务器不可达 ({args.api_url})")
        print(f"  请先启动: python cortexia-api.py --port {args.api_url.split(':')[-1]}")
        print("  机器人仍会启动，但功能不可用\n")
    else:
        print(f"✓  Cortexia API 连接正常 ({args.api_url})")

    # 创建 Application
    app = Application.builder().token(token).build()

    # 保存 client 到 bot_data
    app.bot_data["cortexia_client"] = client

    # 注册处理器
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("search", search))
    app.add_handler(CommandHandler("new", new_session))

    # 消息处理器（最后注册，优先级最低）
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    # 错误处理器
    app.add_error_handler(error_handler)

    print(f"\n{'=' * 50}")
    print(f"  Cortexia Telegram Bot 已启动")
    print(f"  API 服务器: {args.api_url}")
    print(f"  按 Ctrl+C 停止")
    print(f"{'=' * 50}\n")

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
