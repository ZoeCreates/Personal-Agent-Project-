"""MCP client with long-lived server sessions.

Each MCP server is started once and its ClientSession is kept open on a single
background event loop. Synchronous code (the runner, Flask, Telegram handlers)
hands calls to that loop with asyncio.run_coroutine_threadsafe, so it never
creates a loop of its own and never calls asyncio.run inside a running loop.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import threading
from concurrent.futures import TimeoutError as FutureTimeoutError

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from core.security.workspace_policy import WorkspacePolicy, get_workspace_policy


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


class _ServerConnection:
    """One MCP server process + session, owned by a single long-running task.

    stdio_client and ClientSession are context managers that must be entered and
    exited in the same task, so run() holds them open until close() is called
    and other tasks only use self.session.
    """

    def __init__(self, name: str, params: StdioServerParameters):
        self.name = name
        self.params = params
        self.session: ClientSession | None = None
        self.tools: list = []
        self.error: BaseException | None = None
        self._ready: asyncio.Event | None = None
        self._closing: asyncio.Event | None = None
        self._task: asyncio.Task | None = None

    @property
    def alive(self) -> bool:
        return self.session is not None and self._task is not None and not self._task.done()

    async def start(self) -> None:
        self.error = None
        self._ready = asyncio.Event()
        self._closing = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name=f"mcp-{self.name}")
        await self._ready.wait()
        if self.error is not None:
            raise self.error

    async def _run(self) -> None:
        try:
            async with stdio_client(self.params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self.tools = (await session.list_tools()).tools
                    self.session = session
                    self._ready.set()
                    await self._closing.wait()
        except BaseException as exc:  # noqa: BLE001 - reported through start()
            self.error = exc
        finally:
            self.session = None
            self._ready.set()

    async def close(self) -> None:
        if self._closing is not None:
            self._closing.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self.session = None


class MCPClient:
    def __init__(self, policy: WorkspacePolicy | None = None):
        self.tools = []
        self.tool_map = {}  # tool_name -> (server_name, original_name)
        self.policy = policy or get_workspace_policy()
        self._servers: dict[str, _ServerConnection] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._reconnect_locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # Background event loop
    # ------------------------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._start_lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=loop.run_forever, daemon=True, name="mcp-loop"
                )
                thread.start()
                self._loop, self._thread = loop, thread
                atexit.register(self.close)
        return self._loop

    def _run_sync(self, coro, timeout: float):
        future = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError:
            future.cancel()
            raise

    # ------------------------------------------------------------------
    # Connecting
    # ------------------------------------------------------------------

    def connect(
        self,
        server_name: str,
        command: str,
        args: list,
        env: dict | None = None,
        timeout: float | None = None,
    ) -> None:
        """Start the server once, keep its session open, and register its tools."""
        timeout = timeout or _env_float("MY_AGENT_MCP_CONNECT_TIMEOUT", 10)
        params = StdioServerParameters(command=command, args=args, env=env)
        conn = _ServerConnection(server_name, params)
        try:
            self._run_sync(conn.start(), timeout)
        except BaseException:
            self._run_sync(conn.close(), 10)
            raise

        self._servers[server_name] = conn
        for tool in conn.tools:
            tool_name = f"{server_name}__{tool.name}"
            self.tool_map[tool_name] = (server_name, tool.name)
            self.tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": tool.description or "",
                        "parameters": tool.inputSchema
                        or {"type": "object", "properties": {}},
                    },
                }
            )
        print(f"  [MCP] 连接 {server_name}，加载 {len(conn.tools)} 个工具（常驻连接）")

    async def _session_for(self, server_name: str) -> ClientSession:
        """Return a live session, restarting the server if its process died."""
        conn = self._servers[server_name]
        if conn.alive:
            return conn.session
        lock = self._reconnect_locks.setdefault(server_name, asyncio.Lock())
        async with lock:
            if not conn.alive:  # another call may have reconnected meanwhile
                print(f"  [MCP] {server_name} 连接已断开，重新连接")
                await conn.close()
                await conn.start()
        return conn.session

    # ------------------------------------------------------------------
    # Calling tools
    # ------------------------------------------------------------------

    async def call_tool(self, tool_name: str, args: dict) -> str:
        if tool_name not in self.tool_map:
            return f"未知工具: {tool_name}"
        decision = self.policy.check_mcp_tool(tool_name, args or {})
        if not decision.allowed:
            return f"工具被 workspace policy 拒绝: {decision.reason}"
        server_name, original_name = self.tool_map[tool_name]
        conn = self._servers[server_name]
        session = await self._session_for(server_name)
        try:
            result = await session.call_tool(original_name, args)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            # The server process is gone and the request was never sent,
            # so reconnecting and sending it once more is safe.
            await conn.close()
            session = await self._session_for(server_name)
            result = await session.call_tool(original_name, args)
        except Exception:
            # The request may have reached the server; don't resend it, but drop
            # the session so the next call starts a fresh one.
            await conn.close()
            raise
        return str(result.content[0].text if result.content else "无结果")

    def call_tool_sync(self, tool_name: str, args: dict) -> str:
        """Run a tool on the background loop. Safe to call from any thread,
        including code that is already inside another event loop (Telegram)."""
        timeout = _env_float("MY_AGENT_MCP_CALL_TIMEOUT", 60)
        try:
            return self._run_sync(self.call_tool(tool_name, args), timeout)
        except FutureTimeoutError:
            # The session may be wedged; drop it so the next call reconnects.
            server_name = self.tool_map.get(tool_name, (None,))[0]
            if server_name in self._servers:
                self._run_sync(self._servers[server_name].close(), 10)
            return f"工具执行超时（超过 {timeout:.0f} 秒）: {tool_name}"

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def close(self) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            return

        async def _close_all():
            await asyncio.gather(
                *(conn.close() for conn in self._servers.values()),
                return_exceptions=True,
            )

        try:
            self._run_sync(_close_all(), 10)
        except Exception:
            pass
        loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._loop, self._thread = None, None
