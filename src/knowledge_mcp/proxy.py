"""Stdio protocol server bridging clients to the shared HTTP model daemon."""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
import asyncio
import logging
import math
import os
import socket
import ssl
from typing import Any
import urllib.parse
import urllib.request

import anyio
import httpx2
from fastmcp.server import create_proxy
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR

from .config import (
    DEFAULT_DAEMON_HOST,
    DEFAULT_DAEMON_PORT,
    DEFAULT_DAEMON_URL,
    normalize_daemon_base_url,
    resolve_local_connect_host,
)

logger = logging.getLogger(__name__)

DEFAULT_RESTART_MESSAGE = (
    "[Knowledge MCP] The local daemon was not running, so a restart has been triggered. "
    "Please retry in 10-20 seconds."
)
REMOTE_OFFLINE_MESSAGE = (
    "[Knowledge MCP] Unable to reach the remote daemon. "
    "Check host power/daemon status and network/VPN connectivity."
)
AUTH_FAILED_MESSAGE = (
    "[Knowledge MCP] Remote daemon authentication failed (401). "
    "Run 'knowledge-mcp login' or verify KNOWLEDGE_API_TOKEN."
)

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_STDLIB_URLOPEN = urllib.request.urlopen

# Backend clients run in child tasks. A mutable request-local signal lets their
# transport report failures even when FastMCP's metadata middleware catches them.
_backend_failures: ContextVar[list[BaseException] | None] = ContextVar(
    "knowledge_proxy_backend_failures", default=None,
)
_backend_auth_errors: ContextVar[list[BaseException] | None] = ContextVar(
    "knowledge_proxy_backend_auth_errors", default=None,
)


def _is_auth_error(error: BaseException, _seen: set[int] | None = None) -> bool:
    if _seen is None:
        _seen = set()
    obj_id = id(error)
    if obj_id in _seen:
        return False
    _seen.add(obj_id)
    if isinstance(error, httpx2.HTTPStatusError) and error.response is not None and error.response.status_code == 401:
        return True
    if isinstance(error, BaseExceptionGroup):
        return any(_is_auth_error(child, _seen) for child in error.exceptions)
    if error.__cause__ is not None and _is_auth_error(error.__cause__, _seen):
        return True
    if error.__context__ is not None and _is_auth_error(error.__context__, _seen):
        return True
    return False


def _transport_failed(error: BaseException) -> bool:
    if isinstance(error, (httpx2.HTTPError, anyio.ClosedResourceError,
                          anyio.BrokenResourceError, anyio.EndOfStream, OSError)):
        return True
    if isinstance(error, BaseExceptionGroup):
        return any(_transport_failed(child) for child in error.exceptions)
    if error.__cause__ is not None:
        return _transport_failed(error.__cause__)
    return False


class _ObservedHttpTransport(StreamableHttpTransport):
    """Observe failures while the official transport owns every session."""

    @asynccontextmanager
    async def connect_session(self, **kwargs):
        try:
            async with super().connect_session(**kwargs) as session:
                yield session
        except Exception as error:
            if _is_auth_error(error):
                auth_errors = _backend_auth_errors.get()
                if auth_errors is not None:
                    auth_errors.append(error)
            else:
                failures = _backend_failures.get()
                if failures is not None and _transport_failed(error):
                    failures.append(error)
            raise


def is_daemon_running(
    port: int = DEFAULT_DAEMON_PORT,
    host: str = DEFAULT_DAEMON_HOST,
    *,
    base_url: str | None = None,
    timeout: float | None = None,
) -> bool:
    """Check readiness without protocol sessions, ping, or event streams."""
    try:
        if base_url:
            resolved_base = normalize_daemon_base_url(base_url)
            parsed = urllib.parse.urlsplit(resolved_base)
            scheme = parsed.scheme.lower()
            connect_host = parsed.hostname
            if not connect_host:
                return False
            connect_port = parsed.port or (443 if scheme == "https" else 80)
            health_url = f"{resolved_base}/health"
        else:
            connect_host = resolve_local_connect_host(host)
            connect_port = port
            scheme = "http"
            health_url = f"http://{connect_host}:{connect_port}/health"

        tcp_timeout = 0.05 if timeout is None else timeout
        http_timeout = 0.2 if timeout is None else timeout
        use_custom_urlopen = urllib.request.urlopen is not _STDLIB_URLOPEN
        opener = urllib.request.urlopen if use_custom_urlopen else _LOCAL_OPENER.open

        if scheme == "http" and not use_custom_urlopen:
            tcp_host = connect_host[1:-1] if connect_host.startswith("[") and connect_host.endswith("]") else connect_host
            with socket.create_connection((tcp_host, connect_port), timeout=tcp_timeout):
                pass
        with opener(health_url, timeout=http_timeout) as response:
            return response.status == 200
    except Exception:
        return False


def start_daemon_process(settings: Any = None, port: int = DEFAULT_DAEMON_PORT,
                         host: str = DEFAULT_DAEMON_HOST, timeout: float | None = None) -> int:
    from .daemon import start_daemon_process as start

    return start(settings=settings, port=port, host=host, timeout=timeout)


class _DaemonGuard(Middleware):
    """Keep restart and timeout policy outside SDK protocol dispatch."""

    def __init__(
        self,
        host: str,
        port: int,
        settings: Any,
        timeout: float,
        *,
        base_url: str | None = None,
        remote_mode: bool = False,
    ):
        self.host, self.port, self.settings, self.timeout = host, port, settings, timeout
        self.base_url = normalize_daemon_base_url(base_url) if base_url else None
        self.remote_mode = bool(remote_mode)
        self.restart_task: asyncio.Task | None = None

    async def alive(self) -> bool:
        if self.remote_mode:
            return await anyio.to_thread.run_sync(
                lambda: is_daemon_running(
                    port=self.port,
                    host=self.host,
                    base_url=self.base_url,
                    timeout=1.5,
                )
            )
        if self.base_url is not None:
            return await anyio.to_thread.run_sync(
                lambda: is_daemon_running(
                    port=self.port,
                    host=self.host,
                    base_url=self.base_url,
                )
            )
        return await anyio.to_thread.run_sync(
            lambda: is_daemon_running(port=self.port, host=self.host)
        )

    def restart(self) -> None:
        if self.remote_mode:
            return
        if self.restart_task is not None and not self.restart_task.done():
            return

        async def start() -> None:
            try:
                await anyio.to_thread.run_sync(
                    lambda: start_daemon_process(self.settings, port=self.port, host=self.host),
                    abandon_on_cancel=True,
                )
            except Exception:
                logger.exception("Could not restart the knowledge daemon")
        self.restart_task = asyncio.create_task(start())

    async def close(self) -> None:
        if self.restart_task is not None:
            self.restart_task.cancel()
            await asyncio.gather(self.restart_task, return_exceptions=True)

    async def on_request(self, context, call_next):
        failures_token = _backend_failures.set([])
        auth_token = _backend_auth_errors.set([])
        try:
            return await call_next(context)
        finally:
            _backend_auth_errors.reset(auth_token)
            _backend_failures.reset(failures_token)

    def _offline_message(self) -> str:
        return REMOTE_OFFLINE_MESSAGE if self.remote_mode else DEFAULT_RESTART_MESSAGE

    def unavailable(self) -> MCPError:
        if not self.remote_mode:
            self.restart()
        return MCPError(code=INTERNAL_ERROR, message=self._offline_message())

    def auth_failed(self) -> MCPError:
        return MCPError(code=INTERNAL_ERROR, message=AUTH_FAILED_MESSAGE)

    async def on_list_tools(self, context, call_next):
        if not await self.alive():
            raise self.unavailable()
        try:
            result = await call_next(context)
        except Exception as error:
            if _backend_auth_errors.get() or _is_auth_error(error):
                raise self.auth_failed() from error
            if _backend_failures.get() or _transport_failed(error) or not await self.alive():
                raise self.unavailable() from error
            raise
        if _backend_auth_errors.get():
            raise self.auth_failed()
        if _backend_failures.get():
            raise self.unavailable()
        return result

    async def on_discover(self, context, call_next):
        result = await self.on_list_tools(context, call_next)
        # Metadata forwarding intentionally catches unreachable upstreams. The
        # transport signal also covers an HTTP error from a still-live listener.
        if _backend_auth_errors.get():
            raise self.auth_failed()
        if not await self.alive():
            raise self.unavailable()
        return result

    async def on_call_tool(self, context, call_next):
        if not await self.alive():
            if not self.remote_mode:
                self.restart()
            return ToolResult(content=self._offline_message(), is_error=True)
        try:
            with anyio.fail_after(self.timeout):
                result = await call_next(context)
            # FastMCP may turn an upstream exception into a tool error result
            # before middleware regains control; retain the same outage/auth message.
            if _backend_auth_errors.get():
                return ToolResult(content=AUTH_FAILED_MESSAGE, is_error=True)
            if _backend_failures.get():
                if not self.remote_mode:
                    self.restart()
                return ToolResult(content=self._offline_message(), is_error=True)
            return result
        except TimeoutError:
            if not self.remote_mode and not await self.alive():
                self.restart()
            return ToolResult(
                content=(
                    f"[Knowledge MCP] Request timed out after {self.timeout}s. "
                    "The daemon did not respond; check knowledge-index-status before retrying."
                ),
                is_error=True,
            )
        except Exception as error:
            if _backend_auth_errors.get() or _is_auth_error(error):
                return ToolResult(content=AUTH_FAILED_MESSAGE, is_error=True)
            if _backend_failures.get() or _transport_failed(error) or not await self.alive():
                if not self.remote_mode:
                    self.restart()
                return ToolResult(content=self._offline_message(), is_error=True)
            raise


def create_stdio_proxy(
    daemon_url: str = DEFAULT_DAEMON_URL,
    settings: Any = None,
    timeout: float | None = None,
    *,
    token: str | None = None,
    remote_mode: bool = False,
):
    parsed = urllib.parse.urlparse(daemon_url)
    base_url = normalize_daemon_base_url(daemon_url)
    if timeout is None:
        try:
            timeout = float(os.environ.get("KNOWLEDGE_PROXY_TIMEOUT", "15.0"))
        except ValueError:
            timeout = 15.0
        if not math.isfinite(timeout) or timeout <= 0:
            timeout = 15.0
    elif not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Proxy timeout must be finite and positive")

    scheme = parsed.scheme.lower()
    default_port = 443 if scheme == "https" else (80 if remote_mode else DEFAULT_DAEMON_PORT)
    guard = _DaemonGuard(
        parsed.hostname or DEFAULT_DAEMON_HOST,
        parsed.port or default_port,
        settings,
        timeout,
        base_url=base_url,
        remote_mode=remote_mode,
    )

    @asynccontextmanager
    async def lifespan(server):
        # FastMCP owns its lifespan stack; do not span its yield with an AnyIO
        # cancel scope, which conflicts with the SDK's nested shutdown scopes.
        try:
            yield
        finally:
            await guard.close()

    # The official factory keeps fresh backend sessions for era isolation.
    # Reuse only the certificate context: rebuilding the Windows trust store
    # for every local HTTP call otherwise adds hundreds of milliseconds.
    verify = ssl.create_default_context()
    clean_token = token.strip() if isinstance(token, str) else ""

    async def observe_response(response):
        if response.status_code == 401:
            auth_errors = _backend_auth_errors.get()
            if auth_errors is not None:
                auth_errors.append(httpx2.HTTPStatusError(
                    "Backend MCP authentication failed (401)",
                    request=response.request,
                    response=response,
                ))
            return
        failures = _backend_failures.get()
        if failures is not None and response.is_error:
            # Modern MCP returns argument/protocol errors as HTTP 4xx. A valid
            # tool error is a response from the backend, not a failed session.
            if (response.status_code < 500
                    and response.request.headers.get("mcp-method") == "tools/call"):
                await response.aread()
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if isinstance(body, dict) and body.get("jsonrpc") == "2.0" and isinstance(body.get("error"), dict):
                    return
            failures.append(httpx2.HTTPStatusError(
                "Backend MCP HTTP session failed", request=response.request, response=response,
            ))

    def http_client_factory(**kwargs):
        kwargs.setdefault("timeout", httpx2.Timeout(30.0, read=300.0))
        kwargs.setdefault("trust_env", False)
        headers = dict(kwargs.pop("headers", None) or {})
        if clean_token:
            headers["Authorization"] = f"Bearer {clean_token}"
        return httpx2.AsyncClient(
            **kwargs,
            headers=headers,
            verify=verify,
            event_hooks={"response": [observe_response]},
        )

    target = _ObservedHttpTransport(daemon_url, httpx_client_factory=http_client_factory)
    # A transport target (not a configured Client) retains SDK era mirroring.
    # Do not pin a mode or intercept server/discover here.
    return create_proxy(
        target, name="obsidian-knowledge-proxy", provider_error_strategy="raise",
        middleware=[guard], lifespan=lifespan,
    )


async def run_stdio_proxy(
    daemon_url: str = DEFAULT_DAEMON_URL,
    settings: Any = None,
    timeout: float | None = None,
    *,
    token: str | None = None,
    remote_mode: bool = False,
) -> None:
    await create_stdio_proxy(
        daemon_url,
        settings,
        timeout,
        token=token,
        remote_mode=remote_mode,
    ).run_async(
        transport="stdio", show_banner=False,
    )
