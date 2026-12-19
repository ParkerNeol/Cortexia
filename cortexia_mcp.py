#!/usr/bin/env python3
"""cortexia-mcp — Cortexia MCP 客户端

连接 MCP（Model Context Protocol）服务器，获取工具并执行。

配置：.cortexia/mcp-servers.json
  {
    "servers": [
      {
        "name": "github",
        "transport": "sse",
        "url": "https://api.githubcopilot.com/mcp/"
      },
      {
        "name": "local-tool",
        "transport": "stdio",
        "command": "python",
        "args": ["-m", "my_mcp_server"]
      }
    ]
  }

用法:
    from cortexia_mcp import get_mcp_manager
    manager = get_mcp_manager(VAULT_DIR)
    tools = manager.list_all_tools()
    result = await manager.call_tool("github", "create_issue", {"title": "..."})
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("cortexia-mcp")

# ---------------------------------------------------------------------------
# MCP SDK 导入
# ---------------------------------------------------------------------------

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.sse import sse_client
except ImportError:
    logger.warning("MCP SDK not installed. Run: pip install mcp")
    ClientSession = None
    StdioServerParameters = None
    stdio_client = None
    sse_client = None

# ---------------------------------------------------------------------------
# MCP 服务器配置
# ---------------------------------------------------------------------------

@dataclass
class MCPServerConfig:
    """单个 MCP 服务器的配置。"""
    name: str
    transport: str  # "stdio" or "sse"
    command: str = ""       # for stdio
    args: list[str] = field(default_factory=list)  # for stdio
    url: str = ""           # for sse
    enabled: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> "MCPServerConfig":
        return cls(
            name=d.get("name", ""),
            transport=d.get("transport", "stdio"),
            command=d.get("command", ""),
            args=d.get("args", []),
            url=d.get("url", ""),
            enabled=d.get("enabled", True),
        )


# ---------------------------------------------------------------------------
# MCP 会话管理器
# ---------------------------------------------------------------------------

class MCPSession:
    """管理一个 MCP 服务器的连接和会话。"""

    def __init__(self, config: MCPServerConfig):
        self.config = config
        self.session: Optional[ClientSession] = None
        self._client = None  # context manager
        self._connected = False
        self._tools_cache: list[dict] = []
        self._read_transport = None
        self._write_transport = None

    async def connect(self, timeout: float = 10.0) -> bool:
        """连接到 MCP 服务器。"""
        if self._connected:
            return True

        if ClientSession is None:
            logger.error("MCP SDK not available")
            return False

        try:
            if self.config.transport == "stdio":
                if not self.config.command:
                    logger.error(f"Server '{self.config.name}': stdio transport requires 'command'")
                    return False

                params = StdioServerParameters(
                    command=self.config.command,
                    args=self.config.args,
                )
                self._client = stdio_client(params)
                self._read_transport, self._write_transport = await asyncio.wait_for(
                    self._client.__aenter__(), timeout=timeout
                )

            elif self.config.transport == "sse":
                if not self.config.url:
                    logger.error(f"Server '{self.config.name}': sse transport requires 'url'")
                    return False

                self._client = sse_client(url=self.config.url)
                self._read_transport, self._write_transport = await asyncio.wait_for(
                    self._client.__aenter__(), timeout=timeout
                )
            else:
                logger.error(f"Server '{self.config.name}': unknown transport '{self.config.transport}'")
                return False

            self.session = await ClientSession(
                self._read_transport, self._write_transport
            ).__aenter__()

            await self.session.initialize()
            self._connected = True
            logger.info(f"Connected to MCP server: {self.config.name}")
            return True

        except asyncio.TimeoutError:
            logger.error(f"Server '{self.config.name}': connection timed out after {timeout}s")
            return False
        except Exception as e:
            logger.error(f"Server '{self.config.name}': connection failed: {e}")
            return False

    async def disconnect(self):
        """断开连接。"""
        self._connected = False
        try:
            if self.session:
                await self.session.__aexit__(None, None, None)
            if self._client:
                await self._client.__aexit__(None, None, None)
        except Exception:
            pass
        self.session = None
        self._client = None
        self._tools_cache = []

    async def list_tools(self) -> list[dict]:
        """列出此服务器上的所有工具。"""
        if not self._connected or not self.session:
            return []

        if self._tools_cache:
            return self._tools_cache

        try:
            result = await self.session.list_tools()
            tools = []
            for tool in result.tools:
                tools.append({
                    "server": self.config.name,
                    "name": tool.name,
                    "description": tool.description or "",
                    "input_schema": tool.inputSchema if hasattr(tool, 'inputSchema') else {},
                })
            self._tools_cache = tools
            return tools
        except Exception as e:
            logger.error(f"Server '{self.config.name}': list_tools failed: {e}")
            return []

    async def call_tool(self, tool_name: str, arguments: dict) -> dict:
        """调用一个工具。"""
        if not self._connected or not self.session:
            return {"error": f"Server '{self.config.name}' not connected"}

        try:
            result = await self.session.call_tool(tool_name, arguments)
            # 格式化结果
            content_parts = []
            is_error = result.isError if hasattr(result, 'isError') else False
            for item in result.content:
                if hasattr(item, 'text'):
                    content_parts.append(item.text)
                elif hasattr(item, 'data'):
                    content_parts.append(str(item.data))
                else:
                    content_parts.append(str(item))

            return {
                "content": "\n".join(content_parts),
                "is_error": is_error,
                "server": self.config.name,
            }
        except Exception as e:
            return {"error": f"Tool '{tool_name}' call failed: {e}", "is_error": True}


# ---------------------------------------------------------------------------
# MCP 管理器（全局单例）
# ---------------------------------------------------------------------------

_CONFIG_FILE = "mcp-servers.json"


class MCPManager:
    """管理多个 MCP 服务器连接。"""

    def __init__(self, vault_dir: Path):
        self.vault_dir = vault_dir
        self.servers: dict[str, MCPSession] = {}
        self._config_loaded = False

    def load_config(self) -> list[MCPServerConfig]:
        """从配置文件加载 MCP 服务器配置。"""
        config_paths = [
            self.vault_dir / ".cortexia" / _CONFIG_FILE,
            self.vault_dir / _CONFIG_FILE,
            Path.home() / ".cortexia" / _CONFIG_FILE,
        ]

        for path in config_paths:
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    configs = []
                    for srv in data.get("servers", []):
                        config = MCPServerConfig.from_dict(srv)
                        if config.enabled:
                            configs.append(config)
                    self._config_loaded = True
                    return configs
                except Exception as e:
                    logger.warning(f"Failed to load MCP config from {path}: {e}")

        return []

    async def connect_all(self) -> int:
        """连接所有已配置的服务器。返回成功连接数。"""
        configs = self.load_config()
        if not configs:
            return 0

        tasks = []
        for config in configs:
            session = MCPSession(config)
            self.servers[config.name] = session
            tasks.append(session.connect())

        results = await asyncio.gather(*tasks, return_exceptions=True)
        success = sum(1 for r in results if r is True)
        return success

    async def disconnect_all(self):
        """断开所有连接。"""
        tasks = [s.disconnect() for s in self.servers.values()]
        await asyncio.gather(*tasks, return_exceptions=True)
        self.servers.clear()

    async def list_all_tools(self) -> list[dict]:
        """聚合所有服务器的工具列表。"""
        all_tools = []
        for name, session in self.servers.items():
            tools = await session.list_tools()
            all_tools.extend(tools)
        return all_tools

    async def call_tool(self, server_name: str, tool_name: str, arguments: dict) -> dict:
        """调用指定服务器上的工具。"""
        session = self.servers.get(server_name)
        if not session:
            return {"error": f"Server '{server_name}' not found"}
        return await session.call_tool(tool_name, arguments)

    async def find_and_call(self, tool_name: str, arguments: dict) -> dict:
        """在所有服务器中查找工具并调用（第一个匹配）。"""
        for name, session in self.servers.items():
            tools = await session.list_tools()
            for t in tools:
                if t["name"] == tool_name:
                    return await session.call_tool(tool_name, arguments)
        return {"error": f"Tool '{tool_name}' not found on any connected server"}

    def format_tool_descriptions(self) -> str:
        """生成 MCP 工具描述的文本（供 system prompt 注入）。"""
        if not self.servers:
            return ""

        lines = ["\n=== MCP 工具（外部服务）==="]
        # 注意：异步获取工具列表需要 event loop
        # 这里只输出服务器信息，工具列表需要异步调用
        for name in self.servers:
            lines.append(f"- {name}: MCP 服务器")
        return "\n".join(lines)

    def has_config(self) -> bool:
        """检查是否有 MCP 配置文件。"""
        if self._config_loaded:
            return bool(self.servers)
        configs = self.load_config()
        return bool(configs)


# ---------------------------------------------------------------------------
# 全局单例
# ---------------------------------------------------------------------------

_manager_instance: Optional[MCPManager] = None


def get_mcp_manager(vault_dir: Path) -> MCPManager:
    """获取全局 MCP 管理器单例。"""
    global _manager_instance
    if _manager_instance is None:
        _manager_instance = MCPManager(vault_dir)
    return _manager_instance


# ---------------------------------------------------------------------------
# CLI 测试
# ---------------------------------------------------------------------------

async def _list_tools(vault_dir: Path):
    manager = get_mcp_manager(vault_dir)
    count = await manager.connect_all()
    print(f"Connected to {count} server(s)")
    if count == 0:
        print("No MCP servers configured.")
        print(f"Create {vault_dir / '.cortexia' / _CONFIG_FILE} to add servers.")
        return

    all_tools = await manager.list_all_tools()
    print(f"\nTotal tools available: {len(all_tools)}")
    for t in all_tools:
        print(f"  [{t['server']}] {t['name']}: {t['description'][:80]}")

    await manager.disconnect_all()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Cortexia MCP 客户端")
    parser.add_argument("action", choices=["list", "call"], default="list", nargs="?")
    parser.add_argument("--server", help="目标 MCP 服务器")
    parser.add_argument("--tool", help="工具名")
    parser.add_argument("--args", help="工具参数 (JSON)")
    parser.add_argument("--vault", default=str(Path(__file__).resolve().parent), help="vault 目录")
    args = parser.parse_args()

    vault_dir = Path(args.vault)

    if args.action == "list":
        asyncio.run(_list_tools(vault_dir))
    elif args.action == "call":
        if not args.server or not args.tool:
            print("需要 --server 和 --tool 参数")
            return
        tool_args = json.loads(args.args) if args.args else {}
        async def _call():
            manager = get_mcp_manager(vault_dir)
            await manager.connect_all()
            result = await manager.call_tool(args.server, args.tool, tool_args)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            await manager.disconnect_all()
        asyncio.run(_call())


if __name__ == "__main__":
    main()
