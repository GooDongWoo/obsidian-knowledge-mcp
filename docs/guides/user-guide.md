# Obsidian Knowledge MCP User & Operations Guide

This guide covers installation, model selection, indexing, background daemon management, per-user OS services, direct CLI queries, remote sharing, backup/restore, and troubleshooting for `obsidian-knowledge-mcp` on **Windows**, **Linux**, and **macOS**.

---

## 1. System Architecture Overview

```text
[ Obsidian Vault Source Files ] (.md, .txt, .pdf)
         │
         ▼
┌──────────────────────────────────────────────────────────────────────────────────────┐
│ [ MCP Clients ] (Codex, Claude Code, Antigravity)      [ CLI / AI Agent Shell ]      │
│          │  (stdio)                                            │  (direct CLI)       │
│          ▼                                                     ▼                     │
│ [ Stdio Protocol Proxy ]                               knowledge-mcp find|status|sync│
│  (knowledge-mcp serve)                                         │ (stdlib urllib)     │
│          │  (Streamable HTTP: /mcp)                            │ (JSON REST: /api/*) │
└──────────┼─────────────────────────────────────────────────────┼─────────────────────┘
           │                                                     │
           └──────────────────────────┬──────────────────────────┘
                                      ▼
[ Single HTTP Daemon (127.0.0.1:28765, /health, /dashboard) ]
   ├── HostOriginGuardMiddleware (Host 421 / foreign Origin 403 — /mcp and /api/*)
   ├── Optional Fail-Closed Bearer / Session Auth (required for non-loopback binds)
   ├── PyTorch Embedding Model (default: BAAI/bge-m3, GPU or CPU)
   ├── PyTorch Cross-Encoder Reranker (default: BAAI/bge-reranker-v2-m3, GPU or CPU)
   └── Shared Domain Core (/mcp tools & REST /api/find, /api/status, /api/sync)
         │
         ├──> [ Local Native Qdrant 1.19.1 ] (default: 127.0.0.1:26333, gRPC 26334)
         │       └── Dense vectors, BM25 sparse index, text chunks & metadata payloads
         │
         └──> [ SQLite State ] (<project_root>/.knowledge/state.sqlite3)
                 └── File manifests, index run logs, payload-free query metrics
```

- **Local Qdrant**: Uses the official native Qdrant 1.19.1 binary (Windows, Linux, or macOS) or automatically reuses any healthy Qdrant instance already running on the configured loopback URL (`KNOWLEDGE_QDRANT_URL`, default `http://127.0.0.1:26333`, any loopback port `1..65535`).
- **Single HTTP Daemon**: Built on FastMCP `4.0.10` and MCP Python SDK `2.2.0`, loading only one shared copy of the PyTorch embedding and reranker models into memory. Serves `/mcp` Streamable HTTP, `/api/*` JSON REST endpoints, `/dashboard`, and `/health`.
- **Lightweight Stdio Proxy & Direct CLI**: Both `knowledge-mcp serve` and `knowledge-mcp find|status|sync` avoid importing PyTorch or ML libraries, keeping cold startup minimal. The official FastMCP proxy mirrors each client's protocol era (`2026-07-28` modern or legacy `initialize` negotiation).
- **Local-First Privacy**: No cloud vector DBs, no external embedding APIs, and no telemetry.

---

## 2. Installation & Initial Configuration

Python `3.11` or higher is required.

> [!NOTE]
> **Runtime Directory Defaults (`KNOWLEDGE_PROJECT_ROOT`):**
> - **PyPI / `uvx` wheel install:** defaults to `~/.obsidian-knowledge-mcp` (storing `.knowledge/state.sqlite3`, daemon logs, and optional `.env` / `.knowledge.yaml`).
> - **Source checkout (`git clone` + `pip install -e .`):** defaults to the cloned repository root.
> - Setting `KNOWLEDGE_PROJECT_ROOT` explicitly overrides the default in either mode.

### 2.1 Virtual Environment & Dependencies

Install the PyTorch wheel for your hardware first, then install either **`obsidian-knowledge-mcp` from PyPI** (`pip install obsidian-knowledge-mcp`) or an editable source checkout (`pip install -e .`).

#### Windows (PowerShell — CUDA GPU or CPU)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip

# Option A: CUDA 12.8 GPU (recommended if you have an NVIDIA GPU)
python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128

# Option B: CPU-only build (if no NVIDIA GPU is available)
# python -m pip install torch --index-url https://download.pytorch.org/whl/cpu

# Install from PyPI (recommended) or from a cloned source checkout (-e .)
python -m pip install obsidian-knowledge-mcp
# python -m pip install -e .
python -m pip check
```

To reproduce the pinned Windows Python 3.13 CUDA environment:
```powershell
python -m pip install -c constraints/fastmcp4-windows-py313.txt -e '.[dev]'
```

#### Linux / WSL (bash — CUDA GPU or CPU)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip

# Option A: CPU-only PyTorch (avoids downloading multi-GB CUDA wheels)
pip install torch --index-url https://download.pytorch.org/whl/cpu

# Option B: CUDA 12.8 GPU
# pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128

# Install from PyPI (recommended) or from a cloned source checkout (-e .)
pip install obsidian-knowledge-mcp
# pip install -e .
pip check
```

#### macOS (bash / zsh)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install torch
# Install from PyPI (recommended) or from a cloned source checkout (-e .)
pip install obsidian-knowledge-mcp
# pip install -e .
pip check
```

Verify your detected PyTorch device:
```bash
python -c "import torch; print('PyTorch device:', 'cuda' if torch.cuda.is_available() else 'cpu')"
```

### 2.2 Environment Variables & `.env`

Copy `.env.example` to `.env` in your project root (git-ignored) and edit the paths, or set variables directly in your shell:

- **Windows (PowerShell)**:
  ```powershell
  Copy-Item .env.example .env
  $env:KNOWLEDGE_VAULT_ROOT = "C:/Path/To/Your/Obsidian"
  $env:KNOWLEDGE_PROJECT_ROOT = "C:/Path/To/obsidian-knowledge-mcp"
  $mcp = Join-Path $env:KNOWLEDGE_PROJECT_ROOT '.venv\Scripts\knowledge-mcp.exe'
  ```
- **Linux / macOS (bash)**:
  ```bash
  cp .env.example .env
  export KNOWLEDGE_VAULT_ROOT="/path/to/your/obsidian-vault"
  export KNOWLEDGE_PROJECT_ROOT="/path/to/obsidian-knowledge-mcp"
  export MCP="$KNOWLEDGE_PROJECT_ROOT/.venv/bin/knowledge-mcp"
  ```

`.env` is loaded before FastMCP imports and inherited by background daemon child processes. Keep these defaults from `.env.example`:
```dotenv
FASTMCP_CHECK_FOR_UPDATES=off
FASTMCP_TELEMETRY_MODE=off
FASTMCP_SHOW_SERVER_BANNER=false
FASTMCP_DEPRECATION_WARNINGS=true
```

### 2.3 Selecting Custom Hugging Face Models

By default, `obsidian-knowledge-mcp` uses:
- `KNOWLEDGE_DENSE_MODEL="BAAI/bge-m3"` (multilingual, 1024 dimensions)
- `KNOWLEDGE_RERANKER_MODEL="BAAI/bge-reranker-v2-m3"`
- `KNOWLEDGE_COLLECTION="obsidian_knowledge_v1"`

Any Hugging Face `sentence-transformers` embedding model and `CrossEncoder` reranker model can be configured—vector dimensions are detected dynamically at model load time:
```dotenv
# Example: lightweight English-only models
KNOWLEDGE_DENSE_MODEL="BAAI/bge-small-en-v1.5"
KNOWLEDGE_RERANKER_MODEL="BAAI/bge-reranker-base"
KNOWLEDGE_COLLECTION="obsidian_knowledge_en_small_v1"

# Example: multilingual alternative
# KNOWLEDGE_DENSE_MODEL="intfloat/multilingual-e5-base"
```

> [!IMPORTANT]
> Always use a distinct `KNOWLEDGE_COLLECTION` name when switching `KNOWLEDGE_DENSE_MODEL` or changing vector dimensions so you do not mix incompatible vectors in the same Qdrant collection. Stop and restart the daemon after changing model settings.

### 2.4 Customizing Vault Behavior (`.knowledge.yaml`)

Copy `.knowledge.yaml.example` to `.knowledge.yaml` (git-ignored) or set `KNOWLEDGE_CONFIG_PATH` in `.env` to customize:
1. `discovery` (extensions, max file size)
2. `types` (ordered `gitwildmatch` rules for `document_type`)
3. `markdown` (fenced code-block mode, related-section heading exclusions)
4. `metadata` (sidecar suffix, field aliases, security values, timezone, date source priority)
5. `chunking` (`max_tokens`, `overlap_tokens`, `merge_same_heading`, `embedding_prefix`)
6. `retrieval` (`prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `default_limit`, `max_limit`, `bm25`)

When `.knowledge.yaml` is omitted, neutral built-in defaults apply (`config_source: "defaults"` in `status`). Configuration is strictly validated on startup (fail-fast) and requires a daemon stop/start to reload. See the [Metadata & Configuration Guide](metadata-and-configuration.md) for the complete schema.

### 2.5 PyTorch Inference Precision (`KNOWLEDGE_INFERENCE_PRECISION`)

`KNOWLEDGE_INFERENCE_PRECISION` accepts `auto` (default) or `float32` (case-sensitive):
- **`auto`**: Uses `bfloat16` on CUDA GPUs with verified native BF16 support; uses `float32` on CPU. If CUDA is present without verifiable native BF16 support, embedding initialization fails fast (set `float32` explicitly). The reranker falls back once to CPU `float32` if CUDA initialization fails.
- **`float32`**: Forces FP32 for both embedding and reranker models on CUDA and CPU.

Because the effective embedding dtype is part of the index identity signature, changing dtype triggers a full reindex on the next sync. Preserve your existing collection and SQLite manifest and cut over to a new `KNOWLEDGE_COLLECTION`. Stop and restart the daemon to apply precision changes (`daemon start` on a running daemon does not reload settings). See the [BF16 Results & Cutover Runbook](../history/2026-10-21-bf16-inference-results-and-runbook.md) before switching an existing production index.

---

## 3. Native Qdrant Setup & Indexing

### 3.1 Configuring Native Qdrant

Download the official Qdrant 1.19.1 binary for your OS from [Qdrant GitHub Releases](https://github.com/qdrant/qdrant/releases/tag/v1.19.1) and set `KNOWLEDGE_QDRANT_EXECUTABLE` (absolute path recommended for unattended services), or place `qdrant` on `PATH`:

- **Windows (PowerShell)**:
  ```powershell
  $env:KNOWLEDGE_QDRANT_EXECUTABLE = "C:/Tools/qdrant-1.19.1/qdrant.exe"
  # Optional short storage path (defaults to %USERPROFILE%/.knowledge-qdrant/<project-hash>)
  $env:KNOWLEDGE_QDRANT_NATIVE_STORAGE = "C:/Users/YourName/qdrant-native"
  ```
- **Linux / macOS (bash)**:
  ```bash
  export KNOWLEDGE_QDRANT_EXECUTABLE="/usr/local/bin/qdrant"
  # Optional storage path (defaults to ~/.knowledge-qdrant/<project-hash>)
  export KNOWLEDGE_QDRANT_NATIVE_STORAGE="$HOME/.knowledge-qdrant/storage"
  ```

- `KNOWLEDGE_QDRANT_URL` defaults to `http://127.0.0.1:26333` and accepts any loopback HTTP port (`1..65535`) on `127.0.0.1`, `localhost`, or `::1`.
- If a healthy Qdrant instance already responds at `KNOWLEDGE_QDRANT_URL/healthz`, it is reused. Otherwise `knowledge-mcp` starts the local native binary bound strictly to loopback with telemetry disabled.
- Native storage directories must be empty on first initialization so `knowledge-mcp` can write its `.knowledge-native-owner.json` marker. Unmanaged nonempty directories are refused.

### 3.2 Incremental Indexing (`index`) and Full Rebuild (`rebuild`)

- **Windows (PowerShell)**:
  ```powershell
  # Incremental sync (adds/updates/deletes only changed files)
  & $mcp index --client codex

  # Full rebuild (drops collection and manifest, reindexes everything)
  & $mcp rebuild --client codex
  ```
- **Linux / macOS (bash)**:
  ```bash
  # Incremental sync (adds/updates/deletes only changed files)
  "$MCP" index --client codex

  # Full rebuild (drops collection and manifest, reindexes everything)
  "$MCP" rebuild --client codex
  ```

`index` prints a summary (`added`, `changed`, `deleted`, `unchanged`, `skipped`, `failed`, `error_codes`) to `stderr`. If any file fails, the exit code is `1` and a subsequent run retries only the failed files.

> [!WARNING]
> During `rebuild`, search is unavailable until indexing completes. Stop the running daemon before running an offline `rebuild`, or trigger an online rebuild via `knowledge-mcp sync --rebuild`. Query metrics in `state.sqlite3` are preserved.

---

## 4. Background Daemon & Per-User OS Services

### 4.1 Daemon Subcommands

- **Windows (PowerShell)**:
  ```powershell
  & $mcp daemon start                  # Start in background
  & $mcp daemon status                 # Show running status, PID, and OS service state
  & $mcp daemon stop                   # Gracefully stop and release RAM/VRAM
  & $mcp daemon run --port 28765       # Foreground mode for live console logs
  ```
- **Linux / macOS (bash)**:
  ```bash
  "$MCP" daemon start                  # Start in background
  "$MCP" daemon status                 # Show running status, PID, and OS service state
  "$MCP" daemon stop                   # Gracefully stop and release RAM/VRAM
  "$MCP" daemon run --port 28765       # Foreground mode for live console logs
  ```

### 4.2 Per-User OS Service (`daemon install` / `daemon uninstall`)

Registering a per-user OS service requires **no admin or root privileges**:

| OS | Service Backend | Service Identifier / Path |
| :--- | :--- | :--- |
| **Windows** | Task Scheduler (`schtasks`) | `ObsidianKnowledgeDaemon` (non-default port: `ObsidianKnowledgeDaemon-<port>`) |
| **Linux** | `systemd --user` | `~/.config/systemd/user/obsidian-knowledge-daemon.service` |
| **macOS** | `launchd` LaunchAgent | `~/Library/LaunchAgents/com.obsidian-knowledge.daemon.plist` |

```bash
# On-demand (default): 0 MB at login; OS service manager launches daemon on first CLI/MCP call
knowledge-mcp daemon install

# On-logon: starts automatically when you sign in
knowledge-mcp daemon install --on-logon

# Remove OS user service
knowledge-mcp daemon uninstall
```

Why `--on-demand` helps with AI coding agents: single-shot agent shells (especially under Windows Job Objects or container cgroups) often terminate child processes when the command exits. With `daemon install`, the OS service manager starts the daemon outside the caller's Job Object / cgroup so it stays resident across commands.

### 4.3 Idle Auto-Shutdown

Set `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES=60` (default `0`, disabled) in `.env` to gracefully shut down the daemon and release RAM/VRAM after 60 minutes without search or sync activity. Active searches, syncs, and startup bootstrap prevent shutdown, and `/health` pings do not reset the idle timer. Because the OS service uses `Restart=no` / `KeepAlive=False`, the daemon stays stopped until the next on-demand request.

---

## 5. Direct CLI Queries (`find`, `status`, `sync`)

When MCP registration is unavailable or when working directly in a terminal or shell script, use `knowledge-mcp find`, `status`, and `sync`. These commands call `http://127.0.0.1:28765/api/*` using Python's standard library (`urllib`) with zero ML imports and share 1:1 filtering, reranking, and privacy parity with the MCP tools.

- **Windows (PowerShell)**:
  ```powershell
  # Hybrid search (default stdout: MCP-parity JSON {"result": [...]})
  .\.venv\Scripts\knowledge-mcp.exe find "CUDA optimization" -n 5 -t diary,project

  # Human-readable summary with filters
  .\.venv\Scripts\knowledge-mcp.exe find "memory bottleneck" --text -t project -f md --created-from 2026-01-01 --no-rerank

  # Inspect daemon & index status (never auto-starts a stopped daemon)
  .\.venv\Scripts\knowledge-mcp.exe status --text

  # Trigger incremental sync or full rebuild
  .\.venv\Scripts\knowledge-mcp.exe sync
  .\.venv\Scripts\knowledge-mcp.exe sync --rebuild --force-full-hash --text
  ```
- **Linux / macOS (bash)**:
  ```bash
  ./.venv/bin/knowledge-mcp find "CUDA optimization" -n 5 -t diary,project
  ./.venv/bin/knowledge-mcp find "memory bottleneck" --text -t project -f md --created-from 2026-01-01 --no-rerank
  ./.venv/bin/knowledge-mcp status --text
  ./.venv/bin/knowledge-mcp sync
  ./.venv/bin/knowledge-mcp sync --rebuild --force-full-hash --text
  ```

### Key CLI Flags
- `find`:
  - `-n`, `--limit <1..retrieval.max_limit>` (default `retrieval.default_limit` = `8`, default max `20`)
  - `-t`, `--document-type <value>`: repeatable (`-t diary -t project`) or comma-separated (`-t diary,project`)
  - `-f`, `--file-type <value>`: `md`, `txt`, `pdf` (repeatable or comma-separated)
  - `--created-from` / `--created-to`, `--modified-from` / `--modified-to` (`YYYY-MM-DD`)
  - `--include-private`, `--no-rerank`, `--embedding-model <model_id>`
- `sync`: `--rebuild`, `--force-full-hash`
- Connection & readiness flags:
  - `--host` (default `127.0.0.1`), `--port` (default `28765`), `--client` (`codex|claude-code|antigravity`)
  - `--timeout` (seconds; default `30` for `find`, `5` for `status`, `300` for `sync`)
  - `--wait-timeout` (seconds; default `120` for `find` and `sync`)
  - `--no-auto-start` (fail fast with exit `2` if daemon is stopped)
  - `--no-wait` (fail fast with exit `3` if daemon is `starting`/`indexing`)
  - `--text` (compact human-readable output instead of JSON)

### Exit Codes

| Exit Code | Meaning |
| :---: | :--- |
| `0` | Success (`sync` completed with `failed == 0` across all models) |
| `1` | General error, validation error (`400`/`422`), runtime failure (`500`), or partial `sync` failure |
| `2` | Daemon is not running (`status` or `--no-auto-start`) |
| `3` | Daemon is not ready (`--no-wait` during `starting`/`indexing`, or `503 daemon_unavailable`) |
| `4` | Readiness wait timeout (`--wait-timeout`) or HTTP request timeout (`--timeout`) — do not auto-retry `sync`; inspect `status` first |
| `5` | Authentication failed (`401 Unauthorized`; run `knowledge-mcp login` or check `KNOWLEDGE_API_TOKEN`) |

---

## 6. MCP Client Registration & Tools

### 6.1 `serve` (Stdio Protocol Proxy)
```bash
knowledge-mcp serve --client codex
```
Checks whether the daemon is running, starts it automatically if needed (in `main` mode), and bridges `stdio` ↔ Streamable HTTP `/mcp`.

### 6.2 Client Snippets
See [MCP Client Configuration in README.md](https://github.com/GooDongWoo/obsidian-knowledge-mcp#mcp-client-configuration) for copy-pasteable Windows and Linux/macOS snippets for **OpenAI Codex** (`~/.codex/config.toml`), **Claude Code / Claude Desktop** (`claude_desktop_config.json`), **Cursor**, and **Antigravity**.

### 6.3 MCP Tools Reference

#### `qdrant-find`
Hybrid dense + BM25 search with Reciprocal Rank Fusion and optional CrossEncoder re-ranking.

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `query` | `string` | *(required)* | Search query or keywords |
| `document_type` | `list[str]` | `None` | Filter by document types (e.g., `["diary", "project", "reference"]`) |
| `file_type` | `list[str]` | `None` | Filter by file extensions (`["md", "txt", "pdf"]`) |
| `created_from` / `created_to` | `string` | `None` | Creation date bounds (`YYYY-MM-DD`) |
| `modified_from` / `modified_to` | `string` | `None` | Modification date bounds (`YYYY-MM-DD`) |
| `include_private` | `bool` | `false` | Include `security: private` documents when `true` |
| `limit` | `int` | `8` (`retrieval.default_limit`) | Number of chunks returned (`1..retrieval.max_limit`, default max `20`) |
| `embedding_model` | `string \| null` | configured default | Target embedding model index |
| `rerank` | `bool` | `true` | Apply CrossEncoder re-ranking |

- **Rerank Resilience**: Explicit `rerank=false` preserves RRF order without loading the reranker. If CUDA initialization fails, the reranker retries once on CPU (`rerank_applied=true` on success). If initialization, inference, or score validation fails, original RRF order and scores are returned with `rerank_requested=true`, `rerank_applied=false`, and `rerank_error` set to `reranker_init_failed`, `reranker_inference_failed`, or `reranker_invalid_scores`.
- **Code & Related-Section Pointers**: Omitted fenced code blocks and excluded related-links sections are returned in `code_blocks` (e.g., `["L88-L111 (python)"]`) and `related_links_lines` (e.g., `"L185-L194"`) so agents can read exact line ranges on demand.

#### `knowledge-index-status`
Returns per-collection sync state (`completed`, `partial`, `failed`), `point_count`, `config_source` (`"defaults"` | `"file"` | `"custom_file"`), model precision/device/dtype facts (`embedding_precision_policy`, `embedding_effective_dtype`, `embedding_device`, and `reranker` status), and recent run counts without triggering model loads or heavy Qdrant scans.

#### `knowledge-index-sync`
Triggers an on-demand incremental sync (`rebuild=false`) or full rebuild (`rebuild=true`), with optional `force_full_hash=true` to re-hash files even when `mtime` and file size are unchanged.

---

## 7. Remote Sharing Overview

To share one Main host across laptops or workstations over a **Mesh VPN** (WireGuard, Tailscale, ZeroTier) or a **Private LAN**:
1. Copy `.env.remote-vpn.example` or `.env.remote-lan.example` on the Main host and set a password with `knowledge-mcp --env-file <profile> auth set-password`.
2. Start the Main daemon (`knowledge-mcp --env-file <profile> daemon start`) and configure host firewall rules for TCP `28765`.
3. On each Sub client, copy `.env.sub.example` to `.env.sub` (`KNOWLEDGE_NODE_ROLE=sub`, `KNOWLEDGE_REMOTE_DAEMON_URL=http://<main-ip>:28765`) and log in once via `knowledge-mcp --env-file .env.sub login --label my-laptop`.
4. Manage device tokens, trigger syncs, and toggle opt-in logs at `http://<main-ip>:28765/dashboard`.

See the **[Remote Access, Firewall & Security Guide](remote-access-and-security.md)** for full instructions.

---

## 8. Backup, Restore & Troubleshooting

### 8.1 Consistent Backups
Always take Qdrant collection snapshots and read-only SQLite backups (`state.sqlite3`) together while no writer is active (or under `index_lock`). Never copy raw Qdrant storage files while Qdrant is running, and never mix `state.sqlite3` and Qdrant snapshots from different timestamps. See [Qdrant Status & Diagnostics Guide](qdrant-status-and-diagnostics.md) for runnable backup/restore scripts.

### 8.2 Common Issues
- **`daemon start` did not apply `.env` or `.knowledge.yaml` changes**: `daemon start` is a no-op if a daemon is already running. Run `knowledge-mcp daemon stop` followed by `knowledge-mcp daemon start`.
- **Startup fails with `ValueError` on `.knowledge.yaml`**: Configuration validation is fail-fast. Check the error message for typos, unknown keys, invalid ranges, or invalid IANA timezone names.
- **Repeated `parse_failed` files**: Inspect unindexed files using the diagnostic script in [Qdrant Status & Diagnostics Guide](qdrant-status-and-diagnostics.md#43-track-unindexed-pending--failed-files). Common causes are encrypted/corrupt PDFs or malformed YAML frontmatter; fix the file or add it to `.knowledgeignore`.
- **Stale `.knowledge/index.lock` file**: `index.lock` is an OS advisory lock anchor (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX). The OS releases the lock automatically when a process exits; the file remaining on disk does not mean the lock is held.
- **Local privacy & retention**: `state.sqlite3` never stores plaintext queries, filters, or paths (default retention: 30 days / 10,000 query rows, 30 days / 1,000 index run rows). `daemon.log` rotates at 1 MiB × 3 backups with event codes only. Opt-in redacted logs (`query.jsonl`, `error-trace.log`) are disabled by default.

---

## 9. Related Documentation

- **[Documentation Hub](../README.md)**: Complete documentation index across Guides, Reference, and History.
- **[API & CLI Reference](../reference/api-and-cli.md)**: Full MCP tool schemas, REST endpoints, error envelopes, CLI flags, and exit codes.
- **[Runtime, Precision & Privacy Reference](../reference/runtime-and-privacy.md)**: Resource guardrails, BF16 precision policy, reranker fallbacks, retention, and legacy upgrades.
- **[Architecture Decisions (ADRs)](../history/architecture-decisions.md)**: Concise record of architectural choices and trade-offs.
- **[Remote Access, Firewall & Security Guide](remote-access-and-security.md)**: Mesh VPN and Private LAN sharing, `.env.*.example` profiles, firewall rules, Bearer auth, `/dashboard`, and opt-in logging.
- **[Qdrant Status & Diagnostics Guide](qdrant-status-and-diagnostics.md)**: Native Qdrant setup, snapshot/API restore, REST & SQLite diagnostics, and error codes.
- **[Metadata & Configuration Guide](metadata-and-configuration.md)**: Frontmatter, sidecar YAML, `.knowledgeignore`, and the 6-section `.knowledge.yaml` schema.
- **[Daemon Architecture & Resource Limits (2026-09-20)](../history/2026-09-20-daemon-architecture-and-resource-limits.md)**: Root-cause analysis of multi-client memory contention.
