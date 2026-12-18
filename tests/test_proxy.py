import subprocess
import asyncio
import sys
import threading

import anyio
import pytest
from fastmcp import Client, Context, FastMCP
from mcp.shared.exceptions import MCPError

from mcp_test_helpers import serve_http


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_proxy_does_not_import_heavy_libraries():
    subprocess.run(
        [sys.executable, "-c", "import sys, knowledge_mcp.proxy; "
         "assert not {'torch', 'onnxruntime', 'fastembed', 'sentence_transformers'} & sys.modules.keys()"],
        check=True, timeout=30,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mode,modern", [("auto", True), ("2026-07-28", True), ("legacy", False)])
async def test_proxy_mirrors_client_protocol_to_http_backend(mode, modern, monkeypatch):
    from knowledge_mcp.proxy import create_stdio_proxy

    backend = FastMCP("backend")

    @backend.tool
    async def echo(text: str, ctx: Context) -> dict:
        return {"text": text, "protocol": ctx.request_context.protocol_version}

    monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", lambda **_: True)
    async with serve_http(backend) as url:
        async with Client(create_stdio_proxy(url), mode=mode) as client:
            assert (client.protocol_version == "2026-07-28") is modern
            result = await client.call_tool("echo", {"text": "hello world"})
            assert result.data["text"] == "hello world"
            assert result.data["protocol"] == client.protocol_version


@pytest.mark.anyio
async def test_offline_daemon_returns_tool_error_and_starts_only_once(monkeypatch):
    from knowledge_mcp.proxy import create_stdio_proxy

    backend = FastMCP("backend")

    @backend.tool
    async def echo() -> str:
        return "success"

    calls = []

    def restart(*args, **kwargs):
        calls.append(kwargs)
        import time
        time.sleep(0.2)

    monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", lambda **_: True)
    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", restart)
    async with serve_http(backend) as url:
        proxy = create_stdio_proxy(url)
        async with Client(proxy) as client:
            await client.list_tools()
            monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", lambda **_: False)
            with anyio.fail_after(2):
                first = await client.call_tool("echo", {}, raise_on_error=False)
                second = await client.call_tool("echo", {}, raise_on_error=False)
                while not calls:
                    await anyio.sleep(0.01)
            assert first.is_error and second.is_error
            assert "restart has been triggered" in first.content[0].text
            assert len(calls) == 1


@pytest.mark.anyio
async def test_timeout_does_not_replay_call_or_poison_next_request(monkeypatch):
    from knowledge_mcp.proxy import create_stdio_proxy

    backend = FastMCP("backend")
    calls = []

    @backend.tool
    async def slow(delay: float) -> str:
        calls.append(delay)
        await anyio.sleep(delay)
        return "done"

    monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", lambda **_: True)
    async with serve_http(backend) as url:
        async with Client(create_stdio_proxy(url, timeout=2.0)) as client:
            expired = await client.call_tool("slow", {"delay": 4.0}, raise_on_error=False)
            assert expired.is_error
            assert "timed out" in expired.content[0].text
            assert "knowledge-index-status" in expired.content[0].text
            success = await client.call_tool("slow", {"delay": 0.0})
            assert success.data == "done"
            await anyio.sleep(4.05)
            assert calls == [4.0, 0.0]


@pytest.mark.anyio
async def test_unavailable_provider_is_an_error_instead_of_empty_tools(monkeypatch):
    from knowledge_mcp.proxy import create_stdio_proxy

    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", lambda *_, **__: None)
    async with Client(create_stdio_proxy("http://127.0.0.1:1/mcp", timeout=0.1), mode="2026-07-28") as client:
        with pytest.raises(Exception) as failure:
            with anyio.fail_after(5):
                await client.list_tools()
        assert not isinstance(failure.value, TimeoutError)


@pytest.mark.anyio
async def test_offline_list_discovery_and_call_share_restart_and_recover(monkeypatch):
    from knowledge_mcp.proxy import create_stdio_proxy

    backend = FastMCP("recovery")

    @backend.tool
    async def echo(text: str) -> str:
        return text

    alive = True
    started, release = threading.Event(), threading.Event()
    restarts = []

    def restart(*args, **kwargs):
        restarts.append(kwargs)
        started.set()
        assert release.wait(5)

    monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", lambda **_: alive)
    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", restart)
    try:
        async with serve_http(backend) as url:
            proxy = create_stdio_proxy(url)
            async with Client(proxy, mode="legacy") as legacy, Client(proxy) as modern:
                assert [tool.name for tool in await legacy.list_tools()] == ["echo"]
                assert [tool.name for tool in await modern.list_tools()] == ["echo"]
                alive = False
                with anyio.fail_after(3):
                    results = await asyncio.gather(
                        legacy.list_tools(), modern.session.send_discover("2026-07-28"),
                        modern.call_tool("echo", {"text": "offline"}, raise_on_error=False),
                        return_exceptions=True,
                    )
                    while not started.is_set():
                        await anyio.sleep(.01)
                for error in results[:2]:
                    assert isinstance(error, MCPError)
                    assert "restart" in str(error)
                assert results[2].is_error and "restart" in results[2].content[0].text
                assert len(restarts) == 1
                alive = True
                release.set()
                assert [tool.name for tool in await legacy.list_tools()] == ["echo"]
                assert [tool.name for tool in await modern.list_tools()] == ["echo"]
                assert "capabilities" in await modern.session.send_discover("2026-07-28")
                assert (await legacy.call_tool("echo", {"text": "recovered"})).data == "recovered"
                assert (await modern.call_tool("echo", {"text": "recovered"})).data == "recovered"
    finally:
        release.set()


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["list", "discover", "call"])
async def test_backend_disappearing_after_health_probe_uses_restart_message(monkeypatch, method):
    from knowledge_mcp.proxy import create_stdio_proxy

    probes, restarts = [], []

    def health(**kwargs):
        probes.append(kwargs)
        return len(probes) == 1

    monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", health)
    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", lambda *_, **kw: restarts.append(kw))
    proxy = create_stdio_proxy("http://127.0.0.1:1/mcp")
    async with Client(proxy, mode="2026-07-28") as client:
        with anyio.fail_after(5):
            if method == "call":
                result = await client.call_tool("echo", {}, raise_on_error=False)
                assert result.is_error and "restart" in result.content[0].text
            else:
                with pytest.raises(MCPError, match="restart"):
                    if method == "list":
                        await client.list_tools()
                    else:
                        await client.session.send_discover("2026-07-28")
            while not restarts:
                await anyio.sleep(.01)
        assert len(restarts) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["list", "discover", "call"])
async def test_healthy_listener_with_failed_backend_session_returns_restart_error(monkeypatch, method):
    from knowledge_mcp.proxy import create_stdio_proxy
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    class UnavailableSession:
        def http_app(self, **kwargs):
            async def health(request):
                return JSONResponse({"status": "starting"})

            async def unavailable(request):
                return JSONResponse({"error": "fixture session unavailable"}, status_code=503)

            return Starlette(routes=[Route("/health", health), Route("/mcp", unavailable, methods=["POST"])])

    restarts = []
    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", lambda *_, **kw: restarts.append(kw))
    async with serve_http(UnavailableSession()) as url:
        async with Client(create_stdio_proxy(url), mode="2026-07-28") as client:
            with anyio.fail_after(5):
                if method == "call":
                    result = await client.call_tool("echo", {}, raise_on_error=False)
                    assert result.is_error and "restart" in result.content[0].text
                else:
                    with pytest.raises(MCPError, match="restart"):
                        if method == "list":
                            await client.list_tools()
                        else:
                            await client.session.send_discover("2026-07-28")
                while not restarts:
                    await anyio.sleep(.01)
            assert len(restarts) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_healthy_backend_validation_and_tool_errors_do_not_restart(monkeypatch, mode):
    from knowledge_mcp.proxy import create_stdio_proxy
    from fastmcp.server.middleware import Middleware
    from starlette.responses import JSONResponse

    class BackendValidation(Middleware):
        async def on_call_tool(self, context, call_next):
            if context.message.arguments["number"] == 0:
                raise MCPError(code=-32602, message="fixture rejects zero")
            return await call_next(context)

    backend = FastMCP("errors", middleware=[BackendValidation()])

    @backend.custom_route("/health", methods=["GET"])
    async def health(request):
        return JSONResponse({"status": "indexing"})

    @backend.tool
    async def echo(number: int) -> str:
        raise ValueError("tool fixture failed")

    restarts = []
    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", lambda *_, **kw: restarts.append(kw))
    async with serve_http(backend) as url:
        async with Client(create_stdio_proxy(url), mode=mode) as client:
            await client.list_tools()
            invalid = await client.call_tool("echo", {"number": "bad"}, raise_on_error=False)
            assert invalid.is_error and "restart" not in invalid.content[0].text
            remote_invalid = await client.call_tool("echo", {"number": 0}, raise_on_error=False)
            assert remote_invalid.is_error and "restart" not in remote_invalid.content[0].text
            failure = await client.call_tool("echo", {"number": 1}, raise_on_error=False)
            assert failure.is_error and "restart" not in failure.content[0].text
            assert restarts == []


@pytest.mark.anyio
async def test_cancelling_one_call_keeps_concurrent_call_and_connection_usable(monkeypatch):
    from knowledge_mcp.proxy import create_stdio_proxy

    backend = FastMCP("cancellation")
    started = asyncio.Event()
    calls = []

    @backend.tool
    async def echo(delay: float) -> str:
        calls.append(delay)
        if delay:
            started.set()
            await anyio.sleep(delay)
        return "done"

    monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", lambda **_: True)
    async with serve_http(backend) as url:
        async with Client(create_stdio_proxy(url)) as client:
            await client.list_tools()
            slow = asyncio.create_task(client.call_tool("echo", {"delay": 5.0}))
            with anyio.fail_after(3):
                await started.wait()
                assert (await client.call_tool("echo", {"delay": 0.0})).data == "done"
            slow.cancel()
            with pytest.raises(asyncio.CancelledError):
                await slow
            assert (await client.call_tool("echo", {"delay": 0.0})).data == "done"
            assert calls == [5.0, 0.0, 0.0]


@pytest.mark.parametrize("value", ["invalid", "nan", "inf", "0", "-1"])
def test_invalid_environment_timeout_uses_bounded_default(value, monkeypatch):
    from knowledge_mcp.proxy import create_stdio_proxy

    monkeypatch.setenv("KNOWLEDGE_PROXY_TIMEOUT", value)
    proxy = create_stdio_proxy()
    guard = proxy.middleware[0]
    assert guard.timeout == 15.0


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["list", "discover", "call"])
async def test_remote_mode_unreachable_never_spawns_daemon_and_returns_offline_message(monkeypatch, method):
    from knowledge_mcp.proxy import REMOTE_OFFLINE_MESSAGE, create_stdio_proxy

    restarts = []
    probes = []

    def fake_health(**kwargs):
        probes.append(kwargs)
        return False

    monkeypatch.setattr("knowledge_mcp.proxy.is_daemon_running", fake_health)
    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", lambda *a, **kw: restarts.append((a, kw)))

    proxy = create_stdio_proxy("http://100.64.0.10:28765/mcp", remote_mode=True)
    async with Client(proxy, mode="2026-07-28") as client:
        if method == "call":
            result = await client.call_tool("echo", {}, raise_on_error=False)
            assert result.is_error
            assert result.content[0].text == REMOTE_OFFLINE_MESSAGE
        else:
            with pytest.raises(MCPError) as exc:
                if method == "list":
                    await client.list_tools()
                else:
                    await client.session.send_discover("2026-07-28")
            assert REMOTE_OFFLINE_MESSAGE in str(exc.value)

    assert "Unable to reach the remote daemon." in REMOTE_OFFLINE_MESSAGE
    assert "network/VPN connectivity" in REMOTE_OFFLINE_MESSAGE
    assert "Main PC" not in REMOTE_OFFLINE_MESSAGE
    assert restarts == []
    assert probes
    assert all(p.get("base_url") == "http://100.64.0.10:28765" and p.get("timeout") == 1.5 for p in probes)


def test_is_daemon_running_supports_base_url_https_wildcard_and_ignores_proxy(monkeypatch):
    from knowledge_mcp.proxy import is_daemon_running

    calls = []

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(url, timeout=None):
        calls.append((url, timeout))
        return FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert is_daemon_running(base_url="https://main.tailnet.ts.net/mcp/", timeout=1.5) is True
    assert is_daemon_running(host="0.0.0.0", port=28765, timeout=0.8) is True
    assert calls == [
        ("https://main.tailnet.ts.net/health", 1.5),
        ("http://127.0.0.1:28765/health", 0.8),
    ]


@pytest.mark.anyio
async def test_proxy_authenticated_wire_with_valid_missing_and_revoked_tokens(tmp_path, monkeypatch):
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.config import Settings
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.proxy import AUTH_FAILED_MESSAGE, create_stdio_proxy
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    settings = Settings(
        tmp_path / "vault",
        tmp_path / "runtime",
        Settings.DEFAULT_QDRANT_URL,
        "proxy_auth_wire",
        Settings.DEFAULT_DENSE_MODEL,
        "test",
        project_root=tmp_path,
    )

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    restarts = []
    monkeypatch.setattr("knowledge_mcp.proxy.start_daemon_process", lambda *a, **kw: restarts.append((a, kw)))

    application = daemon.create_daemon_application(settings)
    meta, valid_token = application.auth_store.issue_token("sub-pc-proxy")

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application, require_auth=True),
    ) as mcp_url:
        # Wait until bootstrap completes so knowledge-index-status returns ready
        with anyio.fail_after(3):
            while application.runtime_status["state"] in {"starting", "indexing"}:
                await anyio.sleep(0.01)

        # Even with a broken HTTP_PROXY env var, direct proxy traffic must succeed
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("NO_PROXY", "")

        # 1. Valid Bearer token succeeds on list_tools and call_tool
        authed_proxy = create_stdio_proxy(mcp_url, token=valid_token, remote_mode=True)
        async with Client(authed_proxy, mode="2026-07-28") as client:
            tools = await client.list_tools()
            assert "knowledge-index-status" in {tool.name for tool in tools}
            status_result = await client.call_tool("knowledge-index-status", {})
            assert not status_result.is_error
            assert status_result.data["collection"] == "proxy_auth_wire"

        # 2. Missing token returns AUTH_FAILED_MESSAGE and never restarts daemon
        unauthed_proxy = create_stdio_proxy(mcp_url, token=None, remote_mode=False)
        async with Client(unauthed_proxy, mode="2026-07-28") as client:
            with pytest.raises(MCPError) as list_exc:
                await client.list_tools()
            assert AUTH_FAILED_MESSAGE in str(list_exc.value)

            with pytest.raises(MCPError) as discover_exc:
                await client.session.send_discover("2026-07-28")
            assert AUTH_FAILED_MESSAGE in str(discover_exc.value)

            call_res = await client.call_tool("knowledge-index-status", {}, raise_on_error=False)
            assert call_res.is_error
            assert call_res.content[0].text == AUTH_FAILED_MESSAGE

        # 3. Revoked token returns AUTH_FAILED_MESSAGE and never restarts daemon
        assert application.auth_store.revoke_token(meta["id"]) is True
        revoked_proxy = create_stdio_proxy(mcp_url, token=valid_token, remote_mode=True)
        async with Client(revoked_proxy, mode="2026-07-28") as client:
            with pytest.raises(MCPError) as revoked_list_exc:
                await client.list_tools()
            assert AUTH_FAILED_MESSAGE in str(revoked_list_exc.value)

            revoked_call = await client.call_tool("knowledge-index-status", {}, raise_on_error=False)
            assert revoked_call.is_error
            assert revoked_call.content[0].text == AUTH_FAILED_MESSAGE

    assert "Remote daemon authentication failed (401)." in AUTH_FAILED_MESSAGE
    assert restarts == []
