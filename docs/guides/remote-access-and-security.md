# Remote Daemon Sharing, Authentication, Firewall & Security Guide

This guide explains how to securely share a single `obsidian-knowledge-mcp` Main host across multiple client devices—either over an encrypted **Mesh VPN** (WireGuard, Tailscale, ZeroTier) or an isolated **Private LAN**—using the exact same binary.

---

## 1. Single-Binary Topology: Mesh VPN vs Private LAN

`obsidian-knowledge-mcp` has **zero VPN SDK or vendor-specific code dependencies**. A mesh VPN client simply provides an OS virtual network interface (NIC) IP (for example in `100.64.0.0/10` or a WireGuard subnet). Both Mesh VPN and Private LAN deployments use the identical `knowledge-mcp` binary and switch behavior solely through `.env.*` profiles.

```text
┌───────────────────────────────────────────────────────────────────────────┐
│ Main Host (KNOWLEDGE_NODE_ROLE=main)                                      │
│  ├─ Obsidian Vault (.md/.txt/.pdf) + Local Qdrant (127.0.0.1:26333)       │
│  ├─ PyTorch Embedding & Cross-Encoder Reranker (GPU or CPU)               │
│  └─ HTTP Daemon (TCP 28765)                                               │
│      ├─ HostOriginGuardMiddleware (Host 421 / foreign Origin 403)         │
│      ├─ _AuthMiddleware (Fail-Closed Bearer token / HttpOnly cookie)      │
│      └─ /mcp, /api/*, /dashboard, /health                                 │
└───────────────────────────────────▲───────────────────────────────────────┘
                                    │
           ┌────────────────────────┴────────────────────────┐
           │                                                 │
[Mesh VPN Virtual NIC]                            [Private / Intranet LAN]
 • Profile: .env.remote-vpn                        • Profile: .env.remote-lan
 • BIND_HOST = 100.64.0.10                         • BIND_HOST = 192.168.10.50
 • WireGuard / Tailscale / ZeroTier tunnel         • Isolated LAN subnet & firewall
 • No router port forwarding required              • No external network required
           ▲                                                 ▲
           └────────────────────────┬────────────────────────┘
                                    │
┌───────────────────────────────────┴───────────────────────────────────────┐
│ Sub Client (KNOWLEDGE_NODE_ROLE=sub)                                      │
│  ├─ No local Vault, Qdrant, GPU, or ML models required                    │
│  ├─ Stores revocable per-device Bearer token in .knowledge/client-auth.json│
│  └─ `find`, `status`, `sync`, `serve` proxy directly to Main (Fail-Fast)  │
└───────────────────────────────────────────────────────────────────────────┘
```

| Aspect | Mesh VPN (`.env.remote-vpn`) | Private LAN (`.env.remote-lan`) | Lightweight Sub Client (`.env.sub`) |
| :--- | :--- | :--- | :--- |
| **`KNOWLEDGE_NODE_ROLE`** | `main` | `main` | `sub` |
| **Network Path** | Mesh VPN virtual NIC (e.g., `100.64.0.0/10`) | Private LAN subnet (e.g., `192.168.10.0/24`) | HTTP/MCP requests to Main URL |
| **Router Port Forwarding** | Not required | Not required | N/A |
| **VPN Code Dependency** | None (standard OS NIC IP) | None | None |
| **Local Resources Needed** | Vault, Qdrant, Python + PyTorch (GPU/CPU) | Vault, Qdrant, Python + PyTorch (GPU/CPU) | `knowledge-mcp` CLI only (no Vault/Qdrant/GPU) |
| **Boot-Time NIC Bind Retry** | `60`s recommended (wait for VPN virtual NIC) | `30`s recommended | N/A |

---

## 2. Environment Profiles (`.env.*`) & OS Service Registration

Copy-ready templates live in the repository root. The active profile files (`.env.remote-vpn`, `.env.remote-lan`, `.env.sub`) are git-ignored so paths, IPs, and tokens are never committed:

- `.env.remote-vpn.example` → `.env.remote-vpn` (Main host over Mesh VPN)
- `.env.remote-lan.example` → `.env.remote-lan` (Main host on a Private LAN)
- `.env.sub.example` → `.env.sub` (Remote Sub client / laptop)

### 2.1 Selecting a Profile

1. **`--env-file` CLI flag (recommended)**:
   - **Windows (PowerShell)**:
     ```powershell
     .\.venv\Scripts\knowledge-mcp.exe --env-file .env.remote-vpn daemon start
     .\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub find "architecture review" --text
     ```
   - **Linux / macOS (bash)**:
     ```bash
     ./.venv/bin/knowledge-mcp --env-file .env.remote-vpn daemon start
     ./.venv/bin/knowledge-mcp --env-file .env.sub find "architecture review" --text
     ```
2. **`KNOWLEDGE_ENV_FILE` environment variable**:
   - **Windows (PowerShell)**:
     ```powershell
     $env:KNOWLEDGE_ENV_FILE = "C:\Path\To\obsidian-knowledge-mcp\.env.remote-vpn"
     .\.venv\Scripts\knowledge-mcp.exe daemon status
     ```
   - **Linux / macOS (bash)**:
     ```bash
     export KNOWLEDGE_ENV_FILE="/path/to/obsidian-knowledge-mcp/.env.remote-vpn"
     ./.venv/bin/knowledge-mcp daemon status
     ```

### 2.2 Preserving `--env-file` in Per-User OS Services

Passing `--env-file` to `daemon install` bakes the resolved absolute profile path into the registered **Windows Task Scheduler** task, **Linux `systemd --user`** unit, or **macOS `launchd`** LaunchAgent and forwards `KNOWLEDGE_ENV_FILE` to child processes:

```bash
# Auto-start the Main host at login using the Mesh VPN profile
knowledge-mcp --env-file .env.remote-vpn daemon install --on-logon

# Inspect or remove the service
knowledge-mcp --env-file .env.remote-vpn daemon status
knowledge-mcp --env-file .env.remote-vpn daemon uninstall
```

---

## 3. Boot-Time NIC Bind Retry (`KNOWLEDGE_BIND_RETRY_SECONDS`)

Virtual mesh VPN adapters and DHCP LAN interfaces often acquire their IP address several seconds after OS boot or user logon.

- When `KNOWLEDGE_DAEMON_BIND_HOST` is a specific non-loopback, non-wildcard IP (such as `100.64.0.10` or `192.168.10.50`), the daemon runs `wait_for_bind_address()` before starting the HTTP listener.
- **`EADDRNOTAVAIL` / Windows `WSAEADDRNOTAVAIL` (`10049`)**: Retries every `KNOWLEDGE_BIND_RETRY_INTERVAL` seconds (default `2.0`) up to `KNOWLEDGE_BIND_RETRY_SECONDS` (default `60`), emitting `daemon_bind_waiting` in `daemon.log`.
- **`EADDRINUSE` (port conflict)**: Fails immediately without retrying.

---

## 4. Host Firewall Configuration (Windows & Linux)

Binding directly to your VPN or private LAN IP (`100.64.0.10` or `192.168.10.50`) is your first layer of isolation. Always enforce host firewall rules as well—especially if you bind `0.0.0.0` or if your OS created broad application allow rules.

### 4.1 Windows Firewall (Administrator PowerShell)

> [!WARNING]
> **Audit auto-generated `python.exe` / `pythonw.exe` rules**
> Clicking "Allow access" on a Windows Defender Firewall prompt can create an inbound rule allowing `python.exe` on **all ports and all remote IPs**. Inspect and remove overly broad `Allow` rules before exposing the daemon on non-loopback interfaces.

```powershell
# 1) Inspect existing rules targeting TCP port 28765
Get-NetFirewallPortFilter | Where-Object { $_.LocalPort -eq '28765' } | Get-NetFirewallRule |
  Format-Table Name, DisplayName, Enabled, Direction, Action, Profile

# 2) Inspect inbound Allow rules for python.exe / pythonw.exe
Get-NetFirewallApplicationFilter | Where-Object { $_.Program -like '*python*' } | Get-NetFirewallRule |
  Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow' } |
  Format-Table Name, DisplayName, Enabled, Profile
```

- **Mesh VPN (example: CGNAT `100.64.0.0/10` range only, no router port forwarding)**:
  ```powershell
  New-NetFirewallRule `
    -DisplayName "Obsidian Knowledge MCP (Mesh VPN Only)" `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort 28765 `
    -RemoteAddress 100.64.0.0/10 `
    -Profile Any
  ```
- **Private LAN (example: `192.168.10.0/24` on `Private,Domain` profiles only)**:
  ```powershell
  New-NetFirewallRule `
    -DisplayName "Obsidian Knowledge MCP (Private LAN Only)" `
    -Direction Inbound `
    -Action Allow `
    -Protocol TCP `
    -LocalPort 28765 `
    -RemoteAddress 192.168.10.0/24 `
    -Profile Private,Domain
  ```

### 4.2 Linux Firewall (`ufw`)

Ensure TCP port `28765` is reachable only from your trusted VPN interface/CIDR or private LAN subnet (and keep Qdrant port `26333` loopback-only):

```bash
# Mesh VPN example (allow only WireGuard/Tailscale/ZeroTier subnet or interface)
sudo ufw allow from 100.64.0.0/10 to any port 28765 proto tcp comment "Obsidian Knowledge MCP (Mesh VPN)"
# Or restrict by VPN interface name (e.g., wg0 or tailscale0):
# sudo ufw allow in on wg0 to any port 28765 proto tcp comment "Obsidian Knowledge MCP (wg0)"

# Private LAN example (allow only your trusted LAN subnet)
sudo ufw allow from 192.168.10.0/24 to any port 28765 proto tcp comment "Obsidian Knowledge MCP (Private LAN)"

# Verify active rules
sudo ufw status numbered
```

---

## 5. Authentication & Built-In Web Dashboard (`/dashboard`)

### 5.1 Fail-Closed Authentication Policy
- When binding to any non-loopback address (`KNOWLEDGE_DAEMON_BIND_HOST` other than `127.0.0.1` / `localhost` / `::1`), the daemon **refuses to start** unless password auth (`knowledge-mcp auth set-password`), an active issued token, or `KNOWLEDGE_API_TOKEN` is configured.
- Every endpoint except `/health` (minimal status), `/dashboard` (login HTML shell), `/api/auth/login`, and `/api/auth/logout` requires authentication:
  - `/mcp` requires a valid **Bearer token** (or loopback with auth disabled).
  - `/api/*` accepts either a **Bearer token** or a signed `HttpOnly; SameSite=Strict` session cookie (`kmcp_session`).
  - Unauthenticated requests receive HTTP `401 Unauthorized` (`www-authenticate: Bearer`).
- `POST /api/auth/login` enforces per-IP rate limiting (5 consecutive failures → 60-second lockout, HTTP `429 rate_limited` with `Retry-After`).

### 5.2 Main Host Setup & Token Management

- **Windows (PowerShell)**:
  ```powershell
  # 1) Set admin password (stored as stdlib scrypt hash + issues local-main Bearer token)
  .\.venv\Scripts\knowledge-mcp.exe --env-file .env.remote-vpn auth set-password

  # 2) Start the background daemon
  .\.venv\Scripts\knowledge-mcp.exe --env-file .env.remote-vpn daemon start

  # 3) List or revoke issued per-device tokens
  .\.venv\Scripts\knowledge-mcp.exe --env-file .env.remote-vpn auth tokens
  .\.venv\Scripts\knowledge-mcp.exe --env-file .env.remote-vpn auth revoke <token_id>
  ```
- **Linux / macOS (bash)**:
  ```bash
  ./.venv/bin/knowledge-mcp --env-file .env.remote-vpn auth set-password
  ./.venv/bin/knowledge-mcp --env-file .env.remote-vpn daemon start
  ./.venv/bin/knowledge-mcp --env-file .env.remote-vpn auth tokens
  ./.venv/bin/knowledge-mcp --env-file .env.remote-vpn auth revoke <token_id>
  ```

### 5.3 Sub Client Login, CLI & MCP Usage

In `KNOWLEDGE_NODE_ROLE=sub` mode, no local Vault, Qdrant, GPU, or ML models are needed. Main-only commands (`daemon`, `index`, `rebuild`, `backfill-embedding-text`, `auth`) are blocked to prevent accidental local state creation.

```bash
# 1) One-time login (issues a unique 32-byte Bearer token saved in .knowledge/client-auth.json)
knowledge-mcp --env-file .env.sub login --label travel-laptop
# Or specify the Main URL directly:
# knowledge-mcp login http://100.64.0.10:28765 --label travel-laptop

# 2) Query, inspect, or sync the remote Main daemon
knowledge-mcp --env-file .env.sub find "deployment checklist" --text
knowledge-mcp --env-file .env.sub status --text
knowledge-mcp --env-file .env.sub sync

# 3) Log out (removes stored credential for that URL from .knowledge/client-auth.json)
knowledge-mcp --env-file .env.sub logout
```

To connect an MCP client (such as Codex or Claude Code) from a Sub client, pass `--env-file` to `serve`:

```toml
# ~/.codex/config.toml (POSIX example; on Windows use .venv\Scripts\knowledge-mcp.exe)
[mcp_servers.obsidian_knowledge]
command = "/path/to/obsidian-knowledge-mcp/.venv/bin/knowledge-mcp"
args = ["--env-file", "/path/to/obsidian-knowledge-mcp/.env.sub", "serve", "--client", "codex"]
startup_timeout_sec = 60
```

> [!TIP]
> For headless/CI scripts, you may set a static `KNOWLEDGE_API_TOKEN` in `.env.sub`. For interactive devices, prefer `knowledge-mcp login` so each device gets its own revocable token without storing plaintext secrets in `.env`.

### 5.4 Built-In Web Dashboard (`http://<main-ip>:28765/dashboard`)

Served directly by the FastMCP HTTP app with zero external frontend build or Node.js dependency:
- **Session Login**: Authenticates with the `auth set-password` password and issues a signed `HttpOnly; SameSite=Strict` session cookie.
- **Status & Sync**: Shows daemon state (`starting`/`indexing`/`ready`/`error`), `node_role`, `bind_host`, `allowed_hosts`, model precision/point counts, and a manual `Sync Now` trigger.
- **Per-Device Token Revocation**: Lists active client tokens (`label`, `created_at`, `last_used_at`) and lets you revoke individual lost or retired devices immediately.
- **Persistent Opt-In Log Toggles & Viewer**: Enables/disables Query Log (`query.jsonl`), Error Trace Log (`error-trace.log`), and Daemon Verbose Log (`daemon.log`) live (persisted atomically in `.knowledge/runtime-settings.json` across restarts) and displays recent entries across the **Query Log**, **Error Trace Log**, and **Daemon Log** viewer tabs in the browser.

---

## 6. Opt-In Diagnostic Logging & Privacy Invariants

By default (`false`), **no raw query text, arbitrary runtime messages, or Python tracebacks are written to disk**. Enable opt-in logs only when debugging or observing remote traffic.

| File | Default | Recorded Fields | Retention / Rotation |
| :--- | :--- | :--- | :--- |
| **`.knowledge/state.sqlite3`** | Always on | Query timestamp, latency, result count, rerank requested/applied, stable error code (never raw query, path, or body) | 30 days / 10,000 rows |
| **`.knowledge/daemon.log`** | Always on (`KNOWLEDGE_DAEMON_LOG_VERBOSE=false`) | **Default**: Timestamp, severity, event code, plus safe metadata (`logger`, `loc`, `exc`, `errno`) on `WARNING+` and lifecycle events (never raw queries, document content, paths, or tracebacks).<br>**Opt-in verbose (`true`)**: Adds secret-redacted runtime messages, tracebacks, and line-buffered `stdout`/`stderr` (process-wide lifecycle, Uvicorn/FastMCP server binding, third-party libraries). | `KNOWLEDGE_DAEMON_LOG_MAX_BYTES` (1 MiB) × 3 backups |
| **`.knowledge/query.jsonl`** | **Opt-In (`false`)** | Timestamp, `client_label`, `token_id`, `transport`, query & filters, result count, elapsed ms | `KNOWLEDGE_QUERY_LOG_MAX_BYTES` (5 MiB) × 3 backups |
| **`.knowledge/error-trace.log`** | **Opt-In (`false`)** | Timestamp, `operation`, `client_label`, `path`, structured per-operation application exception traceback (distinct from `daemon.log`'s process-wide/library/server/stream output) | `KNOWLEDGE_ERROR_TRACE_LOG_MAX_BYTES` (2 MiB) × 3 backups |

- **Automatic Secret Redaction**: Even when opt-in logging or `KNOWLEDGE_DAEMON_LOG_VERBOSE=true` is enabled, `Authorization:` headers, `Cookie:` / `Set-Cookie:` headers, `kmcp_session=` session cookies, `Bearer ...`, `kmcp_...` tokens, and JSON `"password"` fields are scrubbed to `[REDACTED]` before hitting disk.
- **Core Invariants Preserved**: Enabling opt-in logs never changes the payload-free guarantees of `state.sqlite3`, and leaving `KNOWLEDGE_DAEMON_LOG_VERBOSE=false` keeps `daemon.log` free of query text, document content, paths, and tracebacks.

---

## 7. 3-Minute Cross-Device Smoke Test Checklist

1. **Main Host — Password & Daemon Startup**:
   ```bash
   knowledge-mcp --env-file .env.remote-vpn auth set-password
   knowledge-mcp --env-file .env.remote-vpn daemon start
   knowledge-mcp --env-file .env.remote-vpn status --text
   ```
   Confirm `ready` state and expected Qdrant point count.
2. **Main Host — Firewall & Auth Check**:
   - `GET http://<main-ip>:28765/health` returns HTTP `200` with minimal JSON status.
   - Unauthenticated `GET http://<main-ip>:28765/api/status` returns HTTP `401`.
3. **Sub Client — Remote Login & Search**:
   ```bash
   knowledge-mcp --env-file .env.sub login --label smoke-test
   knowledge-mcp --env-file .env.sub find "smoke test" --text
   ```
   Confirm search results return cleanly.
4. **Browser — Dashboard & Revocation**:
   - Sign in at `http://<main-ip>:28765/dashboard`, confirm `smoke-test` appears under Tokens, revoke it, and verify the Sub client now receives exit code `5` (`401 Unauthorized`).
5. **Opt-In Logging Toggle (Optional)**:
   - Briefly enable Query Log in the dashboard, run one search from a logged-in Sub client, verify the entry appears in the viewer, and toggle Query Log back off.
