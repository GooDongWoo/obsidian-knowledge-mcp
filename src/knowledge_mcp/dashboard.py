"""Built-in lightweight web dashboard (/dashboard), auth login/logout, and admin API."""

from __future__ import annotations

import math
import os
from typing import Any

from starlette.responses import HTMLResponse, JSONResponse

from .auth import SESSION_COOKIE_NAME
from .daemon import read_daemon_log_tail
from .http_api import _error, _parse_json_object
from .state import run_blocking


_LOGIN_ALLOWED_KEYS = frozenset({"password", "mode", "label"})
_SETTINGS_ALLOWED_KEYS = frozenset({"query_log_enabled", "error_trace_log_enabled", "daemon_log_verbose"})
_LOG_KINDS = frozenset({"query", "error", "daemon"})
_SESSION_MAX_AGE_SECONDS = 604800
_MIN_LOG_TAIL = 1
_MAX_LOG_TAIL = 500
_DEFAULT_LOG_TAIL = 100


_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Knowledge MCP Dashboard</title>
<style>
  :root {
    --bg: #0f172a;
    --surface: #1e293b;
    --surface-alt: #0b1220;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-hover: #0ea5e9;
    --danger: #f87171;
    --danger-bg: #451a1a;
    --ok: #4ade80;
    --ok-bg: #143622;
    --warn: #fbbf24;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  [hidden] { display: none !important; }
  .container {
    max-width: 1120px;
    margin: 0 auto;
    padding: 24px 16px 48px;
  }
  .login-wrap {
    max-width: 400px;
    margin: 12vh auto 0;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 28px 24px;
  }
  .login-wrap h1 {
    margin: 0 0 8px;
    font-size: 1.35rem;
  }
  .login-wrap p {
    margin: 0 0 20px;
    color: var(--muted);
    font-size: 0.92rem;
  }
  label.field-label {
    display: block;
    font-size: 0.85rem;
    color: var(--muted);
    margin-bottom: 6px;
  }
  input[type="password"] {
    width: 100%;
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface-alt);
    color: var(--text);
    font-size: 0.95rem;
    margin-bottom: 14px;
  }
  button {
    cursor: pointer;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 14px;
    font-size: 0.9rem;
    font-weight: 600;
    background: var(--surface-alt);
    color: var(--text);
  }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { opacity: 0.55; cursor: not-allowed; }
  button.primary {
    background: var(--accent);
    color: #082f49;
    border-color: var(--accent);
  }
  button.primary:hover:not(:disabled) { background: var(--accent-hover); }
  button.danger {
    background: var(--danger-bg);
    color: var(--danger);
    border-color: #7f1d1d;
  }
  .error-text {
    color: var(--danger);
    font-size: 0.88rem;
    min-height: 1.2em;
    margin-top: 10px;
  }
  .topbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 20px;
  }
  .topbar h1 {
    margin: 0;
    font-size: 1.4rem;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .banner {
    padding: 10px 14px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface);
    margin-bottom: 16px;
    font-size: 0.9rem;
  }
  .banner.error {
    border-color: #7f1d1d;
    background: var(--danger-bg);
    color: var(--danger);
  }
  .section {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 18px 20px;
    margin-bottom: 20px;
  }
  .section h2 {
    margin: 0 0 14px;
    font-size: 1.05rem;
  }
  .cards {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
    gap: 12px;
  }
  .card {
    background: var(--surface-alt);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px;
  }
  .card-label {
    font-size: 0.78rem;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }
  .card-value {
    margin-top: 4px;
    font-size: 1rem;
    font-weight: 600;
    word-break: break-word;
  }
  .toggles {
    display: flex;
    flex-wrap: wrap;
    gap: 20px;
  }
  .toggle-item {
    display: flex;
    align-items: center;
    gap: 10px;
    cursor: pointer;
    font-size: 0.95rem;
  }
  .toggle-item input[type="checkbox"] {
    width: 18px;
    height: 18px;
    accent-color: var(--accent);
  }
  .table-wrap { overflow-x: auto; }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.88rem;
  }
  th, td {
    text-align: left;
    padding: 10px 8px;
    border-bottom: 1px solid var(--border);
  }
  th {
    color: var(--muted);
    font-weight: 600;
    font-size: 0.8rem;
    text-transform: uppercase;
  }
  .badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 600;
  }
  .badge.active {
    background: var(--ok-bg);
    color: var(--ok);
  }
  .badge.revoked {
    background: var(--danger-bg);
    color: var(--danger);
  }
  .tabs {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 12px;
  }
  .tab.selected {
    background: var(--accent);
    color: #082f49;
    border-color: var(--accent);
  }
  pre.log-box {
    margin: 0;
    padding: 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface-alt);
    color: var(--text);
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.82rem;
    max-height: 360px;
    overflow: auto;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .muted { color: var(--muted); }
</style>
</head>
<body>
<div class="container">
  <section id="login-view" class="login-wrap" hidden>
    <h1>Knowledge MCP</h1>
    <p>Sign in with the daemon password to manage settings, tokens, and logs.</p>
    <form id="login-form">
      <label class="field-label" for="password-input">Password</label>
      <input id="password-input" type="password" autocomplete="current-password" required>
      <button id="login-btn" class="primary" type="submit">Log In</button>
      <div id="login-error" class="error-text" role="alert"></div>
    </form>
  </section>

  <main id="app-view" hidden>
    <header class="topbar">
      <h1>Knowledge MCP Dashboard</h1>
      <div class="actions">
        <button id="refresh-btn" type="button">Refresh</button>
        <button id="sync-btn" class="primary" type="button">Manual Sync</button>
        <button id="logout-btn" type="button">Logout</button>
      </div>
    </header>

    <div id="action-banner" class="banner" hidden></div>

    <section class="section">
      <h2>System &amp; Index Status</h2>
      <div id="status-cards" class="cards"></div>
    </section>

    <section class="section">
      <h2>Runtime Logging</h2>
      <div class="toggles">
        <label class="toggle-item">
          <input id="toggle-query-log" type="checkbox">
          <span>Query Log (query.jsonl)</span>
        </label>
        <label class="toggle-item">
          <input id="toggle-error-log" type="checkbox">
          <span>Error Trace Log (error-trace.log)</span>
        </label>
        <label class="toggle-item">
          <input id="toggle-daemon-verbose" type="checkbox">
          <span>Daemon Verbose Log (daemon.log)</span>
        </label>
      </div>
    </section>

    <section class="section">
      <h2>Issued Client Tokens</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>ID</th>
              <th>Label</th>
              <th>Created At</th>
              <th>Last Used</th>
              <th>Status</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody id="tokens-body"></tbody>
        </table>
      </div>
    </section>

    <section class="section">
      <h2>Recent Logs</h2>
      <div class="tabs">
        <button id="tab-query" class="tab selected" type="button">Query Log</button>
        <button id="tab-error" class="tab" type="button">Error Trace Log</button>
        <button id="tab-daemon" class="tab" type="button">Daemon Log</button>
        <button id="refresh-logs-btn" type="button">Reload Logs</button>
      </div>
      <pre id="logs-viewer" class="log-box"></pre>
    </section>
  </main>
</div>

<script>
(function () {
  "use strict";

  const loginView = document.getElementById("login-view");
  const appView = document.getElementById("app-view");
  const loginForm = document.getElementById("login-form");
  const passwordInput = document.getElementById("password-input");
  const loginBtn = document.getElementById("login-btn");
  const loginError = document.getElementById("login-error");
  const actionBanner = document.getElementById("action-banner");
  const statusCards = document.getElementById("status-cards");
  const toggleQueryLog = document.getElementById("toggle-query-log");
  const toggleErrorLog = document.getElementById("toggle-error-log");
  const toggleDaemonVerbose = document.getElementById("toggle-daemon-verbose");
  const tokensBody = document.getElementById("tokens-body");
  const tabQuery = document.getElementById("tab-query");
  const tabError = document.getElementById("tab-error");
  const tabDaemon = document.getElementById("tab-daemon");
  const refreshLogsBtn = document.getElementById("refresh-logs-btn");
  const logsViewer = document.getElementById("logs-viewer");
  const refreshBtn = document.getElementById("refresh-btn");
  const syncBtn = document.getElementById("sync-btn");
  const logoutBtn = document.getElementById("logout-btn");

  let activeLogKind = "query";

  function showBanner(message, isError) {
    if (!message) {
      actionBanner.hidden = true;
      actionBanner.textContent = "";
      actionBanner.className = "banner";
      return;
    }
    actionBanner.hidden = false;
    actionBanner.textContent = message;
    actionBanner.className = isError ? "banner error" : "banner";
  }

  function showLogin(message) {
    appView.hidden = true;
    loginView.hidden = false;
    loginError.textContent = message || "";
    passwordInput.value = "";
    passwordInput.focus();
  }

  function showApp() {
    loginView.hidden = true;
    appView.hidden = false;
    loginError.textContent = "";
  }

  async function apiRequest(url, options) {
    const opts = Object.assign({ credentials: "same-origin" }, options || {});
    const resp = await fetch(url, opts);
    let data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }
    return { ok: resp.ok, status: resp.status, data: data };
  }

  function formatValue(value) {
    if (value === null || value === undefined || value === "") {
      return "-";
    }
    return String(value);
  }

  function renderStatus(overview) {
    const st = (overview && overview.status) || {};
    const fields = [
      ["State", st.state],
      ["Phase", st.phase],
      ["Collection", st.collection],
      ["Point Count", st.point_count],
      ["Node Role", overview.node_role],
      ["Bind Host", overview.bind_host],
      ["Daemon Port", overview.daemon_port],
      ["PID", overview.pid],
      ["Config Source", st.config_source]
    ];
    if (st.last_error) {
      fields.push(["Last Error", st.last_error]);
    }
    const nodes = fields.map(function (pair) {
      const card = document.createElement("div");
      card.className = "card";
      const label = document.createElement("div");
      label.className = "card-label";
      label.textContent = pair[0];
      const val = document.createElement("div");
      val.className = "card-value";
      val.textContent = formatValue(pair[1]);
      card.appendChild(label);
      card.appendChild(val);
      return card;
    });
    statusCards.replaceChildren.apply(statusCards, nodes);

    const rs = (overview && overview.runtime_settings) || {};
    toggleQueryLog.checked = Boolean(rs.query_log_enabled);
    toggleErrorLog.checked = Boolean(rs.error_trace_log_enabled);
    toggleDaemonVerbose.checked = Boolean(rs.daemon_log_verbose);
  }

  function renderTokens(tokens) {
    if (!tokens || tokens.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "muted";
      td.textContent = "No issued client tokens.";
      tr.appendChild(td);
      tokensBody.replaceChildren(tr);
      return;
    }

    const rows = tokens.map(function (tok) {
      const tr = document.createElement("tr");
      const isRevoked = Boolean(tok.revoked_at);

      [tok.id, tok.label, tok.created_at, tok.last_used_at].forEach(function (val) {
        const td = document.createElement("td");
        td.textContent = formatValue(val);
        tr.appendChild(td);
      });

      const statusTd = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = isRevoked ? "badge revoked" : "badge active";
      badge.textContent = isRevoked ? "revoked" : "active";
      statusTd.appendChild(badge);
      tr.appendChild(statusTd);

      const actionTd = document.createElement("td");
      if (!isRevoked) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "danger";
        btn.textContent = "Revoke";
        btn.addEventListener("click", function () {
          revokeToken(tok.id);
        });
        actionTd.appendChild(btn);
      } else {
        actionTd.textContent = "-";
      }
      tr.appendChild(actionTd);
      return tr;
    });
    tokensBody.replaceChildren.apply(tokensBody, rows);
  }

  function renderLogs(kind, entries) {
    if (!entries || entries.length === 0) {
      logsViewer.textContent = "(no entries)";
      return;
    }
    if (kind === "query") {
      logsViewer.textContent = entries.map(function (item) {
        return JSON.stringify(item);
      }).join("\n");
    } else {
      logsViewer.textContent = entries.map(function (line) {
        return String(line);
      }).join("\n");
    }
  }

  async function loadOverview() {
    const res = await apiRequest("/api/admin/overview");
    if (res.status === 401) {
      showLogin();
      return false;
    }
    if (!res.ok) {
      showBanner((res.data && res.data.error) || "Failed to load overview.", true);
      return false;
    }
    showApp();
    renderStatus(res.data);
    return true;
  }

  async function loadTokens() {
    const res = await apiRequest("/api/admin/tokens");
    if (res.status === 401) {
      showLogin();
      return;
    }
    if (!res.ok) {
      showBanner((res.data && res.data.error) || "Failed to load tokens.", true);
      return;
    }
    renderTokens(res.data && res.data.tokens);
  }

  async function loadLogs(kind) {
    activeLogKind = kind || activeLogKind;
    tabQuery.className = activeLogKind === "query" ? "tab selected" : "tab";
    tabError.className = activeLogKind === "error" ? "tab selected" : "tab";
    tabDaemon.className = activeLogKind === "daemon" ? "tab selected" : "tab";
    const res = await apiRequest("/api/admin/logs?kind=" + encodeURIComponent(activeLogKind) + "&tail=100");
    if (res.status === 401) {
      showLogin();
      return;
    }
    if (!res.ok) {
      showBanner((res.data && res.data.error) || "Failed to load logs.", true);
      return;
    }
    renderLogs(res.data.kind, res.data.entries);
  }

  async function refreshAll() {
    showBanner("", false);
    const ok = await loadOverview();
    if (!ok) {
      return;
    }
    await Promise.all([loadTokens(), loadLogs(activeLogKind)]);
  }

  async function updateSetting(patch) {
    showBanner("", false);
    const res = await apiRequest("/api/admin/settings", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch)
    });
    if (res.status === 401) {
      showLogin();
      return;
    }
    if (!res.ok) {
      showBanner((res.data && res.data.error) || "Failed to update settings.", true);
      await loadOverview();
      return;
    }
    toggleQueryLog.checked = Boolean(res.data.query_log_enabled);
    toggleErrorLog.checked = Boolean(res.data.error_trace_log_enabled);
    toggleDaemonVerbose.checked = Boolean(res.data.daemon_log_verbose);
    showBanner("Runtime logging settings updated.", false);
  }

  async function revokeToken(tokenId) {
    showBanner("", false);
    const res = await apiRequest("/api/admin/tokens/" + encodeURIComponent(tokenId), {
      method: "DELETE"
    });
    if (res.status === 401) {
      showLogin();
      return;
    }
    if (!res.ok) {
      showBanner((res.data && res.data.error) || "Failed to revoke token.", true);
      return;
    }
    showBanner("Token revoked: " + tokenId, false);
    await Promise.all([loadOverview(), loadTokens()]);
  }

  loginForm.addEventListener("submit", async function (evt) {
    evt.preventDefault();
    loginBtn.disabled = true;
    loginError.textContent = "";
    try {
      const res = await apiRequest("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "session", password: passwordInput.value })
      });
      if (!res.ok) {
        let msg = (res.data && res.data.error) || "Login failed.";
        if (res.status === 429 && res.data && res.data.retry_after) {
          msg = msg + " Retry after " + String(res.data.retry_after) + "s.";
        }
        loginError.textContent = msg;
        return;
      }
      passwordInput.value = "";
      await refreshAll();
    } finally {
      loginBtn.disabled = false;
    }
  });

  toggleQueryLog.addEventListener("change", function () {
    updateSetting({ query_log_enabled: toggleQueryLog.checked });
  });

  toggleErrorLog.addEventListener("change", function () {
    updateSetting({ error_trace_log_enabled: toggleErrorLog.checked });
  });

  toggleDaemonVerbose.addEventListener("change", function () {
    updateSetting({ daemon_log_verbose: toggleDaemonVerbose.checked });
  });

  tabQuery.addEventListener("click", function () {
    loadLogs("query");
  });

  tabError.addEventListener("click", function () {
    loadLogs("error");
  });

  tabDaemon.addEventListener("click", function () {
    loadLogs("daemon");
  });

  refreshLogsBtn.addEventListener("click", function () {
    loadLogs(activeLogKind);
  });

  refreshBtn.addEventListener("click", function () {
    refreshAll();
  });

  syncBtn.addEventListener("click", async function () {
    syncBtn.disabled = true;
    showBanner("Syncing index...", false);
    try {
      const res = await apiRequest("/api/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}"
      });
      if (res.status === 401) {
        showLogin();
        return;
      }
      if (!res.ok) {
        showBanner((res.data && res.data.error) || "Manual sync failed.", true);
        return;
      }
      showBanner("Manual sync completed.", false);
      await loadOverview();
    } finally {
      syncBtn.disabled = false;
    }
  });

  logoutBtn.addEventListener("click", async function () {
    await apiRequest("/api/auth/logout", { method: "POST" });
    showLogin("Signed out.");
  });

  refreshAll();
})();
</script>
</body>
</html>
"""


def register_dashboard_and_auth_routes(application: Any, runtime: Any) -> None:
    """Register /dashboard, /api/auth/login|logout, and /api/admin/* routes."""

    @application.mcp.custom_route("/dashboard", methods=["GET"])
    async def dashboard_page(request):
        return HTMLResponse(
            _DASHBOARD_HTML,
            headers={"Cache-Control": "no-store"},
        )

    @application.mcp.custom_route("/api/auth/login", methods=["POST"])
    async def api_auth_login(request):
        payload, err = await _parse_json_object(request, allow_empty=False)
        if err is not None:
            return err

        extra = set(payload) - _LOGIN_ALLOWED_KEYS
        if extra:
            return _error(
                "invalid_request",
                f"Unsupported login field(s): {', '.join(sorted(extra))}.",
                400,
            )

        password = payload.get("password")
        if not isinstance(password, str) or not password:
            return _error("invalid_request", "Field 'password' must be a non-empty string.", 400)

        mode = payload.get("mode", "session")
        if not isinstance(mode, str) or mode not in ("token", "session"):
            return _error("invalid_request", "Field 'mode' must be 'token' or 'session'.", 400)

        if "label" in payload:
            label = payload["label"]
            if not isinstance(label, str):
                return _error("invalid_request", "Field 'label' must be a string.", 400)
        else:
            label = "client"

        client_ip = request.client.host if request.client and request.client.host else "unknown"
        retry_after = application.login_rate_limiter.check(client_ip)
        if retry_after > 0:
            retry_seconds = max(1, int(math.ceil(retry_after)))
            return JSONResponse(
                {
                    "code": "rate_limited",
                    "error": "Too many failed login attempts. Retry later.",
                    "retry_after": retry_seconds,
                },
                status_code=429,
                headers={"Retry-After": str(retry_seconds)},
            )

        if not await run_blocking(application.auth_store.has_password):
            return _error(
                "auth_not_configured",
                "Password login is not configured on this daemon.",
                503,
            )

        verified = await run_blocking(application.auth_store.verify_password, password)
        if not verified:
            application.login_rate_limiter.record_failure(client_ip)
            return _error("invalid_credentials", "Invalid password.", 401)

        application.login_rate_limiter.record_success(client_ip)

        if mode == "token":
            try:
                meta, plaintext = await run_blocking(application.auth_store.issue_token, label)
            except ValueError as exc:
                return _error("invalid_request", str(exc), 400)
            return JSONResponse(
                {
                    "token": plaintext,
                    "token_id": meta["id"],
                    "label": meta["label"],
                    "created_at": meta["created_at"],
                }
            )

        session_cookie = await run_blocking(
            application.auth_store.create_session_cookie,
            ttl_seconds=_SESSION_MAX_AGE_SECONDS,
        )
        response = JSONResponse({"authenticated": True})
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_cookie,
            httponly=True,
            samesite="strict",
            path="/",
            max_age=_SESSION_MAX_AGE_SECONDS,
            secure=(request.url.scheme == "https"),
        )
        return response

    @application.mcp.custom_route("/api/auth/logout", methods=["POST"])
    async def api_auth_logout(request):
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="strict",
            secure=(request.url.scheme == "https"),
        )
        return response

    @application.mcp.custom_route("/api/admin/overview", methods=["GET"])
    async def api_admin_overview(request):
        status_payload = await application.status()
        auth_summary = await run_blocking(application.auth_store.summary)
        return JSONResponse(
            {
                "status": status_payload,
                "pid": os.getpid(),
                "node_role": application.settings.node_role,
                "bind_host": application.settings.daemon_bind_host,
                "daemon_port": application.settings.daemon_port,
                "allowed_hosts": application.settings.effective_allowed_hosts,
                "runtime_settings": application.runtime_settings_store.get().to_dict(),
                "auth": auth_summary,
            }
        )

    @application.mcp.custom_route("/api/admin/tokens", methods=["GET"])
    async def api_admin_tokens(request):
        tokens = await run_blocking(application.auth_store.list_tokens)
        return JSONResponse({"tokens": tokens})

    @application.mcp.custom_route("/api/admin/tokens/{token_id}", methods=["DELETE"])
    async def api_admin_revoke_token(request):
        token_id = request.path_params["token_id"]
        revoked = await run_blocking(application.auth_store.revoke_token, token_id)
        if not revoked:
            return _error("token_not_found", "Active token not found.", 404)
        return JSONResponse({"revoked": True, "id": token_id})

    @application.mcp.custom_route("/api/admin/settings", methods=["GET", "PATCH"])
    async def api_admin_settings(request):
        if request.method == "GET":
            return JSONResponse(application.runtime_settings_store.get().to_dict())

        payload, err = await _parse_json_object(request, allow_empty=False)
        if err is not None:
            return err
        if not payload:
            return _error("invalid_request", "At least one runtime setting must be provided.", 400)

        extra = set(payload) - _SETTINGS_ALLOWED_KEYS
        if extra:
            return _error(
                "invalid_request",
                f"Unsupported runtime setting(s): {', '.join(sorted(extra))}.",
                400,
            )
        for key, value in payload.items():
            if type(value) is not bool:
                return _error("invalid_request", f"Field '{key}' must be a boolean.", 400)

        try:
            updated = await run_blocking(lambda: application.runtime_settings_store.update(**payload))
        except ValueError as exc:
            return _error("invalid_request", str(exc), 400)
        return JSONResponse(updated.to_dict())

    @application.mcp.custom_route("/api/admin/logs", methods=["GET"])
    async def api_admin_logs(request):
        kind = request.query_params.get("kind", "query")
        if kind not in _LOG_KINDS:
            return _error("invalid_request", "Query parameter 'kind' must be 'query', 'error', or 'daemon'.", 400)

        raw_tail = request.query_params.get("tail", str(_DEFAULT_LOG_TAIL))
        if not (raw_tail.isascii() and raw_tail.isdigit()):
            return _error("invalid_request", "Query parameter 'tail' must be an integer between 1 and 500.", 400)
        tail = int(raw_tail)
        if tail < _MIN_LOG_TAIL or tail > _MAX_LOG_TAIL:
            return _error("invalid_request", "Query parameter 'tail' must be an integer between 1 and 500.", 400)

        if kind == "query":
            entries = await run_blocking(application.query_logger.tail, tail)
        elif kind == "daemon":
            entries = await run_blocking(read_daemon_log_tail, application.settings.runtime_dir, tail)
        else:
            entries = await run_blocking(application.error_logger.tail, tail)
        return JSONResponse({"kind": kind, "entries": entries})
