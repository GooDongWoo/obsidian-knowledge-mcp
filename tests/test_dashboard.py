"""Real HTTP wire tests for the built-in web dashboard, auth login/logout, and admin API."""

from __future__ import annotations

import json
import os

import anyio
import httpx2
import pytest

from knowledge_mcp import cli, daemon
from knowledge_mcp.auth import SESSION_COOKIE_NAME
from knowledge_mcp.config import Settings
from knowledge_mcp.indexer import IndexRunSummary
from knowledge_mcp.state import OperationLog
from mcp_test_helpers import serve_http
from test_server import FakeStore


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _daemon_settings(tmp_path, *, collection_name: str = "dashboard_test") -> Settings:
    return Settings(
        tmp_path / "vault",
        tmp_path / "runtime",
        Settings.DEFAULT_QDRANT_URL,
        collection_name,
        Settings.DEFAULT_DENSE_MODEL,
        "test",
        project_root=tmp_path,
    )


def _api_base(mcp_url: str) -> str:
    return mcp_url.removesuffix("/mcp")


def _patch_fake_dependencies(monkeypatch, store_cls=FakeStore) -> None:
    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (store_cls(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )


async def _wait_for_ready(http: httpx2.AsyncClient, base: str) -> None:
    with anyio.fail_after(3):
        while True:
            resp = await http.get(f"{base}/health")
            assert resp.status_code == 200
            if resp.json()["status"] == "ready":
                return
            await anyio.sleep(0.01)


@pytest.mark.anyio
async def test_dashboard_unauthenticated_shell_and_admin_endpoints_401(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path, collection_name="secret_collection_xyz")
    _patch_fake_dependencies(monkeypatch)

    application = daemon.create_daemon_application(settings)
    application.auth_store.set_password("super-secret-pass-99")
    _, issued_token = application.auth_store.issue_token("secret-device-label")

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application),
    ) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            await _wait_for_ready(http, base)

            dash = await http.get(f"{base}/dashboard")
            assert dash.status_code == 200
            content_type = dash.headers.get("content-type", "").lower()
            assert "text/html" in content_type
            assert "utf-8" in content_type
            assert "no-store" in dash.headers.get("cache-control", "").lower()

            html = dash.text
            assert "<!doctype html>" in html.lower()
            assert "/api/auth/login" in html
            assert "/api/auth/logout" in html
            assert "/api/admin/overview" in html
            assert "/api/admin/settings" in html
            assert "/api/admin/tokens" in html
            assert "/api/admin/logs" in html
            assert "/api/sync" in html
            assert "toggle-daemon-verbose" in html
            assert "tab-daemon" in html

            # No secret, status, token, or external CDN leaks in the static HTML shell
            for forbidden in (
                "super-secret-pass-99",
                "secret-device-label",
                "secret_collection_xyz",
                issued_token,
                "kmcp_",
                "innerHTML",
                "outerHTML",
                "insertAdjacentHTML",
                "https://",
                "http://",
            ):
                assert forbidden not in html, f"Forbidden string {forbidden!r} found in /dashboard HTML"

            # All /api/admin/* routes require authentication
            for method, path, body in (
                ("GET", "/api/admin/overview", None),
                ("GET", "/api/admin/tokens", None),
                ("DELETE", "/api/admin/tokens/does-not-exist", None),
                ("GET", "/api/admin/settings", None),
                ("PATCH", "/api/admin/settings", {"query_log_enabled": True}),
                ("GET", "/api/admin/logs", None),
                ("GET", "/api/admin/logs?kind=error&tail=10", None),
                ("GET", "/api/admin/logs?kind=daemon&tail=10", None),
            ):
                kwargs = {"json": body} if body is not None else {}
                resp = await http.request(method, f"{base}{path}", **kwargs)
                assert resp.status_code == 401, f"Expected 401 for {method} {path}, got {resp.status_code}"
                assert resp.json()["code"] == "unauthorized"
                assert resp.headers.get("www-authenticate") == "Bearer"


@pytest.mark.anyio
async def test_multi_client_token_login_session_admin_workflow_and_selective_revocation(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    should_fail = False

    class ToggleableStore(FakeStore):
        async def hybrid_search(self, request):
            if should_fail:
                raise RuntimeError("boom with leaked kmcp_secretToken999")
            return await super().hybrid_search(request)

    _patch_fake_dependencies(monkeypatch, store_cls=ToggleableStore)

    application = daemon.create_daemon_application(settings)
    application.auth_store.set_password("admin-password-2026")

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application),
    ) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as anon_http, httpx2.AsyncClient() as browser_http:
            await _wait_for_ready(anon_http, base)

            # Two separate sub-clients obtain distinct bearer tokens via POST /api/auth/login
            home_login = await anon_http.post(
                f"{base}/api/auth/login",
                json={"password": "admin-password-2026", "mode": "token", "label": "home-laptop"},
            )
            assert home_login.status_code == 200
            home_body = home_login.json()
            assert home_body["token"].startswith("kmcp_")
            assert home_body["label"] == "home-laptop"
            assert home_body["token_id"]
            assert home_body["created_at"]

            work_login = await anon_http.post(
                f"{base}/api/auth/login",
                json={"password": "admin-password-2026", "mode": "token", "label": "work-pc"},
            )
            assert work_login.status_code == 200
            work_body = work_login.json()
            assert work_body["token"].startswith("kmcp_")
            assert work_body["label"] == "work-pc"
            assert work_body["token"] != home_body["token"]
            assert work_body["token_id"] != home_body["token_id"]

            # Both tokens authenticate /api/status and /api/admin/overview
            home_status = await anon_http.get(
                f"{base}/api/status",
                headers={"Authorization": f"Bearer {home_body['token']}"},
            )
            assert home_status.status_code == 200
            assert home_status.json()["state"] == "ready"

            work_status = await anon_http.get(
                f"{base}/api/status",
                headers={"Authorization": f"Bearer {work_body['token']}"},
            )
            assert work_status.status_code == 200
            assert work_status.json()["state"] == "ready"

            bearer_overview = await anon_http.get(
                f"{base}/api/admin/overview",
                headers={"Authorization": f"Bearer {work_body['token']}"},
            )
            assert bearer_overview.status_code == 200
            assert bearer_overview.json()["pid"] == os.getpid()

            # Browser session login sets HttpOnly + SameSite=Strict cookie
            session_login = await browser_http.post(
                f"{base}/api/auth/login",
                json={"password": "admin-password-2026", "mode": "session"},
            )
            assert session_login.status_code == 200
            assert session_login.json() == {"authenticated": True}
            set_cookie = session_login.headers.get("set-cookie", "")
            assert f"{SESSION_COOKIE_NAME}=" in set_cookie
            assert "httponly" in set_cookie.lower()
            assert "samesite=strict" in set_cookie.lower()
            assert "path=/" in set_cookie.lower()
            assert "max-age=604800" in set_cookie.lower()

            # Authenticated session reads /api/admin/overview
            overview_resp = await browser_http.get(f"{base}/api/admin/overview")
            assert overview_resp.status_code == 200
            overview = overview_resp.json()
            assert overview["status"]["state"] == "ready"
            assert overview["status"]["collection"] == "dashboard_test"
            assert overview["pid"] == os.getpid()
            assert overview["node_role"] == settings.node_role
            assert overview["bind_host"] == settings.daemon_bind_host
            assert overview["daemon_port"] == settings.daemon_port
            assert overview["allowed_hosts"] == settings.effective_allowed_hosts
            assert overview["runtime_settings"] == {
                "query_log_enabled": False,
                "error_trace_log_enabled": False,
                "daemon_log_verbose": False,
            }
            assert overview["auth"]["has_password"] is True
            assert overview["auth"]["active_token_count"] == 2
            assert overview["auth"]["configured"] is True

            # Toggle runtime settings via PATCH /api/admin/settings and verify disk persistence
            initial_settings = await browser_http.get(f"{base}/api/admin/settings")
            assert initial_settings.status_code == 200
            assert initial_settings.json() == {
                "query_log_enabled": False,
                "error_trace_log_enabled": False,
                "daemon_log_verbose": False,
            }

            patched = await browser_http.patch(
                f"{base}/api/admin/settings",
                json={
                    "query_log_enabled": True,
                    "error_trace_log_enabled": True,
                    "daemon_log_verbose": True,
                },
            )
            assert patched.status_code == 200
            assert patched.json() == {
                "query_log_enabled": True,
                "error_trace_log_enabled": True,
                "daemon_log_verbose": True,
            }

            persisted_path = settings.runtime_dir / "runtime-settings.json"
            assert persisted_path.is_file()
            persisted = json.loads(persisted_path.read_text(encoding="utf-8"))
            assert persisted == {
                "query_log_enabled": True,
                "error_trace_log_enabled": True,
                "daemon_log_verbose": True,
            }

            # Generate a query log entry and an error trace log entry
            find_ok = await anon_http.post(
                f"{base}/api/find",
                json={"query": "dashboard test query"},
                headers={"Authorization": f"Bearer {home_body['token']}"},
            )
            assert find_ok.status_code == 200

            should_fail = True
            find_err = await anon_http.post(
                f"{base}/api/find",
                json={"query": "error trigger query"},
                headers={"Authorization": f"Bearer {work_body['token']}"},
            )
            assert find_err.status_code == 500
            should_fail = False

            # Read both query and error logs via /api/admin/logs
            qlogs = await browser_http.get(f"{base}/api/admin/logs?kind=query&tail=10")
            assert qlogs.status_code == 200
            qlogs_body = qlogs.json()
            assert qlogs_body["kind"] == "query"
            assert len(qlogs_body["entries"]) == 2
            assert qlogs_body["entries"][0]["client_label"] == "home-laptop"
            assert qlogs_body["entries"][0]["query"] == "dashboard test query"
            assert qlogs_body["entries"][1]["client_label"] == "work-pc"
            assert qlogs_body["entries"][1]["error_code"] == "search_failed"

            elogs = await browser_http.get(f"{base}/api/admin/logs?kind=error&tail=50")
            assert elogs.status_code == 200
            elogs_body = elogs.json()
            assert elogs_body["kind"] == "error"
            joined_err = "\n".join(elogs_body["entries"])
            assert "RuntimeError: boom with leaked [REDACTED]" in joined_err
            assert "kmcp_secretToken999" not in joined_err

            # Read daemon log via /api/admin/logs?kind=daemon
            daemon_log_path = settings.runtime_dir / "daemon.log"
            daemon_log_path.write_text(
                "2026-12-28 12:00:00 INFO daemon started\n"
                "2026-12-28 12:00:01 DEBUG verbose detail\n",
                encoding="utf-8",
            )
            dlogs = await browser_http.get(f"{base}/api/admin/logs?kind=daemon&tail=10")
            assert dlogs.status_code == 200
            dlogs_body = dlogs.json()
            assert dlogs_body["kind"] == "daemon"
            assert dlogs_body["entries"] == [
                "2026-12-28 12:00:00 INFO daemon started",
                "2026-12-28 12:00:01 DEBUG verbose detail",
            ]

            # List tokens and verify no token_hash or plaintext token is exposed
            tokens_resp = await browser_http.get(f"{base}/api/admin/tokens")
            assert tokens_resp.status_code == 200
            tokens_data = tokens_resp.json()
            assert len(tokens_data["tokens"]) == 2
            for entry in tokens_data["tokens"]:
                assert "token_hash" not in entry
                assert set(entry.keys()) == {"id", "label", "created_at", "last_used_at", "revoked_at"}
            assert "token_hash" not in tokens_resp.text
            assert home_body["token"] not in tokens_resp.text
            assert work_body["token"] not in tokens_resp.text

            # Revoke home-laptop via DELETE /api/admin/tokens/{id}
            revoke_resp = await browser_http.delete(f"{base}/api/admin/tokens/{home_body['token_id']}")
            assert revoke_resp.status_code == 200
            assert revoke_resp.json() == {"revoked": True, "id": home_body["token_id"]}

            # Revoking an already revoked token returns 404
            revoke_again = await browser_http.delete(f"{base}/api/admin/tokens/{home_body['token_id']}")
            assert revoke_again.status_code == 404
            assert revoke_again.json()["code"] == "token_not_found"

            # Immediately after revocation: home-laptop gets 401, work-pc STILL gets 200
            revoked_check = await anon_http.get(
                f"{base}/api/status",
                headers={"Authorization": f"Bearer {home_body['token']}"},
            )
            assert revoked_check.status_code == 401

            still_valid = await anon_http.get(
                f"{base}/api/status",
                headers={"Authorization": f"Bearer {work_body['token']}"},
            )
            assert still_valid.status_code == 200

            # Manual sync works with the browser session cookie
            sync_resp = await browser_http.post(f"{base}/api/sync", json={})
            assert sync_resp.status_code == 200

            # POST /api/auth/logout clears session cookie and subsequent /api/admin/overview returns 401
            logout_resp = await browser_http.post(f"{base}/api/auth/logout")
            assert logout_resp.status_code == 200
            assert logout_resp.json() == {"authenticated": False}
            logout_cookie = logout_resp.headers.get("set-cookie", "")
            assert f"{SESSION_COOKIE_NAME}=" in logout_cookie
            assert "httponly" in logout_cookie.lower()
            assert "samesite=strict" in logout_cookie.lower()

            after_logout = await browser_http.get(f"{base}/api/admin/overview")
            assert after_logout.status_code == 401
            assert after_logout.json()["code"] == "unauthorized"


@pytest.mark.anyio
async def test_login_brute_force_rate_limiting(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    _patch_fake_dependencies(monkeypatch)

    application = daemon.create_daemon_application(settings)
    application.auth_store.set_password("correct-horse-battery")

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application),
    ) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            await _wait_for_ready(http, base)

            # 2 failures followed by a valid password succeeds and resets failure count
            for attempt in range(2):
                resp = await http.post(
                    f"{base}/api/auth/login",
                    json={"password": f"wrong-initial-{attempt}", "mode": "session"},
                )
                assert resp.status_code == 401
            ok = await http.post(
                f"{base}/api/auth/login",
                json={"password": "correct-horse-battery", "mode": "session"},
            )
            assert ok.status_code == 200

            for attempt in range(5):
                resp = await http.post(
                    f"{base}/api/auth/login",
                    json={"password": f"wrong-pass-{attempt}", "mode": "session"},
                )
                assert resp.status_code == 401
                assert resp.json()["code"] == "invalid_credentials"

            # 6th attempt is rate limited even with the valid password
            blocked = await http.post(
                f"{base}/api/auth/login",
                json={"password": "correct-horse-battery", "mode": "session"},
            )
            assert blocked.status_code == 429
            blocked_body = blocked.json()
            assert blocked_body["code"] == "rate_limited"
            assert isinstance(blocked_body["retry_after"], int)
            assert blocked_body["retry_after"] >= 1
            assert blocked.headers.get("retry-after") == str(blocked_body["retry_after"])


@pytest.mark.anyio
async def test_login_unconfigured_password_503_and_loopback_overview(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    _patch_fake_dependencies(monkeypatch)

    application = daemon.create_daemon_application(settings)

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application),
    ) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            await _wait_for_ready(http, base)

            login_resp = await http.post(
                f"{base}/api/auth/login",
                json={"password": "any-password", "mode": "session"},
            )
            assert login_resp.status_code == 503
            assert login_resp.json()["code"] == "auth_not_configured"

            # On loopback without configured auth, /api/admin/overview is directly readable
            overview = await http.get(f"{base}/api/admin/overview")
            assert overview.status_code == 200
            assert overview.json()["auth"]["configured"] is False


@pytest.mark.anyio
async def test_dashboard_and_admin_validation_errors(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    _patch_fake_dependencies(monkeypatch)

    application = daemon.create_daemon_application(settings)
    application.auth_store.set_password("valid-pass-1234")

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application),
    ) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            await _wait_for_ready(http, base)

            # Login validation errors -> 400
            bad_json = await http.post(
                f"{base}/api/auth/login",
                content=b"{not-json",
                headers={"content-type": "application/json"},
            )
            assert bad_json.status_code == 400

            for bad_payload in (
                ["list-not-dict"],
                {},
                {"password": ""},
                {"password": 12345},
                {"password": "valid-pass-1234", "unknown": True},
                {"password": "valid-pass-1234", "mode": "invalid"},
                {"password": "valid-pass-1234", "mode": 123},
                {"password": "valid-pass-1234", "mode": "token", "label": 42},
                {"password": "valid-pass-1234", "mode": "token", "label": "   "},
                {"password": "valid-pass-1234", "mode": "token", "label": "x" * 65},
            ):
                resp = await http.post(f"{base}/api/auth/login", json=bad_payload)
                assert resp.status_code == 400, f"Expected 400 for login payload {bad_payload!r}, got {resp.status_code}"

            # Default label ("client") in token mode works
            default_label_token = await http.post(
                f"{base}/api/auth/login",
                json={"password": "valid-pass-1234", "mode": "token"},
            )
            assert default_label_token.status_code == 200
            assert default_label_token.json()["label"] == "client"

            # Default mode ("session") works and sets session cookie
            default_session = await http.post(
                f"{base}/api/auth/login",
                json={"password": "valid-pass-1234"},
            )
            assert default_session.status_code == 200
            assert default_session.json() == {"authenticated": True}
            assert f"{SESSION_COOKIE_NAME}=" in default_session.headers.get("set-cookie", "")

            # PATCH /api/admin/settings validation errors -> 400
            bad_settings_json = await http.patch(
                f"{base}/api/admin/settings",
                content=b"{broken",
                headers={"content-type": "application/json"},
            )
            assert bad_settings_json.status_code == 400

            for bad_settings in (
                {},
                {"unknown_setting": True},
                {"self": True},
                {"query_log_enabled": "true"},
                {"query_log_enabled": 1},
                {"error_trace_log_enabled": None},
                {"daemon_log_verbose": "true"},
            ):
                resp = await http.patch(f"{base}/api/admin/settings", json=bad_settings)
                assert resp.status_code == 400, f"Expected 400 for settings payload {bad_settings!r}, got {resp.status_code}"

            # GET /api/admin/logs validation errors -> 400
            for bad_query in (
                "?kind=invalid",
                "?kind=query&tail=0",
                "?kind=query&tail=-1",
                "?kind=query&tail=501",
                "?kind=query&tail=abc",
                "?kind=query&tail=1.5",
                "?kind=query&tail=",
            ):
                resp = await http.get(f"{base}/api/admin/logs{bad_query}")
                assert resp.status_code == 400, f"Expected 400 for /api/admin/logs{bad_query}, got {resp.status_code}"

            # Default /api/admin/logs works
            default_logs = await http.get(f"{base}/api/admin/logs")
            assert default_logs.status_code == 200
            assert default_logs.json() == {"kind": "query", "entries": []}

            # DELETE /api/admin/tokens/{missing} -> 404
            missing_del = await http.delete(f"{base}/api/admin/tokens/nonexistent-token-id")
            assert missing_del.status_code == 404
            assert missing_del.json()["code"] == "token_not_found"
