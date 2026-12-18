# Obsidian Knowledge MCP

[![Python Version](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![FastMCP](https://img.shields.io/badge/MCP-FastMCP%204.0.10-orange.svg)](https://github.com/PrefectHQ/fastmcp)
[![Qdrant](https://img.shields.io/badge/Vector%20Store-Qdrant%20Local-red.svg)](https://qdrant.tech/)

A **local-first, privacy-preserving Model Context Protocol (MCP) server** for Obsidian Vaults. It provides hybrid dense semantic + sparse BM25 retrieval with cross-encoder re-ranking across Markdown, TXT, and text-extractable PDFs without sending a single byte of your notes to third-party cloud APIs.

---

## 1. Why This Project?

### 1.1 Zero Cloud Leakage: Local-First Privacy
Personal and team Obsidian Vaults frequently contain private journals, architecture drafts, research notes, or sensitive operational records. Relying on hosted vector databases or third-party embedding APIs introduces avoidable data exposure.
- **100% On-Device**: Dense embeddings (default `BAAI/bge-m3`), cross-encoder re-ranking (default `BAAI/bge-reranker-v2-m3`), and vector/BM25 search (local native `Qdrant` or an existing loopback Qdrant service) execute entirely on your machine.
- **Model-Agnostic**: Any Hugging Face `sentence-transformers` embedding model and `CrossEncoder` reranker model can be configured via `KNOWLEDGE_DENSE_MODEL` and `KNOWLEDGE_RERANKER_MODEL` with automatic dynamic vector dimension detection.
- **No External Telemetry**: Update checks, telemetry, and external tracing exporters are disabled by default.

### 1.2 Solving Multi-Agent Resource Contention
In modern AI-assisted development, multiple MCP clients (such as **Codex**, **Claude Code**, and **Antigravity**) frequently run side by side. Under the naive per-client `stdio` model, each client spawns its own Python worker process:
- **Duplicate Model Loading**: Spawning 3 independent clients loaded 3 full copies of heavy neural models into RAM and VRAM.
- **VRAM Depletion & OS Freezing**: Exceeding the 12 GB VRAM budget on a consumer 12 GB GPU caused the OS display driver to page excess VRAM over PCIe into system RAM, saturating the bus and causing desktop freezes.
- **CPU Starvation**: Uncapped PyTorch threads saturated all logical CPU cores during tokenization and inference.

### 1.3 Architecture: Single HTTP Daemon + Lightweight Stdio Proxy & REST CLI
To eliminate duplicate model loading and resource spikes across Windows, Linux, and macOS:
1. **Single Shared HTTP Daemon**: One background server (`FastMCP 4.0.10`, MCP SDK `2.2.0`) hosts a single shared copy of the PyTorch embedding and re-ranking models. It exposes Streamable HTTP MCP at `http://127.0.0.1:28765/mcp`, parity JSON REST endpoints at `/api/*`, a built-in web dashboard at `/dashboard`, and process health at `/health`.
2. **Lightweight Stdio Protocol Proxy & Direct CLI**: AI clients launch `knowledge-mcp serve` (and shells invoke `knowledge-mcp find|status|sync`) without importing PyTorch or ML libraries. The official FastMCP proxy mirrors the client's protocol era (`2026-07-28` modern or legacy `initialize` negotiation) seamlessly.
3. **Resource Guardrails**:
   - **CPU Thread Clamping**: PyTorch inference defaults to 4 threads (`KNOWLEDGE_CPU_THREADS`), clamped to the host CPU count.
   - **Batched & Serialized Inference**: SentenceTransformer embedding and CrossEncoder reranking default to batch size 8 (`KNOWLEDGE_EMBEDDING_BATCH_SIZE`, `KNOWLEDGE_RERANKER_BATCH_SIZE`, range `1..256`), serialized across concurrent requests.
   - **Optional CUDA Allocator Budget**: `KNOWLEDGE_CUDA_MEMORY_FRACTION` (optional, `(0, 1]`) configures PyTorch's process CUDA allocator cap before model loading (unset preserves PyTorch's default). Note that this bounds allocator-managed memory, not total system VRAM.
   - **Chunked Qdrant Upserts**: Points are upserted in batches of 64 to keep per-request memory bounded.
   - **File Size Ceiling**: Files exceeding `discovery.max_file_size_mb` (default `30` MB in `.knowledge.yaml`) are skipped before loading into memory.

Batch size 8 was selected from isolated cached-model CUDA measurements using synthetic inputs: compared with batch 32, embedding peak allocated memory fell by ~273 MiB and reranking by ~286 MiB at nearly identical latency; see [the 2026-10-01 measurement record](docs/2026-10-01-qdrant-hardening-results.md). Changing resource settings preserves model precision, tokenization, and vector normalization and does not require reindexing; restart the daemon to apply them.

#### Device-Aware Inference Precision (`KNOWLEDGE_INFERENCE_PRECISION`)
`KNOWLEDGE_INFERENCE_PRECISION=auto` is the default PyTorch policy for both embedding and reranker models:
- **CUDA with verified native BF16 support**: runs in `bfloat16`.
- **CPU**: runs in `float32`.
- **Override**: set `KNOWLEDGE_INFERENCE_PRECISION=float32` to force FP32 on both models.
- If CUDA is present under `auto` without verifiable native BF16 support, embedding initialization fails fast (use `float32` instead). The reranker retains its single CPU FP32 retry on CUDA initialization failure.
- Effective embedding dtype is part of index identity: changing dtype triggers a full reindex on the next sync. Preserve your existing collection/manifest and use a new `KNOWLEDGE_COLLECTION` for cutover. Stop and restart the daemon to apply precision changes (`daemon start` on a running daemon does not reload settings).
- See the [2026-10-21 BF16 results and cutover runbook](docs/2026-10-21-bf16-inference-results-and-runbook.md) for historical synthetic benchmark trade-offs (steady CUDA allocation −49.7% and warm p95 −70.5%, with host RSS increasing from 2.10 to 3.38 GiB).

### 1.4 Hybrid Retrieval + Cross-Encoder Re-ranking
- **Dense Vector Search**: Default `BAAI/bge-m3` (multilingual, 1024 dimensions), or any Hugging Face `sentence-transformers` model configured via `KNOWLEDGE_DENSE_MODEL` with automatic vector dimension detection.
- **Sparse BM25 Index**: Built directly inside Qdrant to capture exact identifiers, code symbols, and technical terminology.
- **Reciprocal Rank Fusion (RRF)**: Merges dense and sparse candidates into a unified candidate list.
- **Cross-Encoder Re-ranking**: Enabled by default (`rerank=true`) via `BAAI/bge-reranker-v2-m3` (configurable via `KNOWLEDGE_RERANKER_MODEL`), using CUDA when available and gracefully falling back to CPU or RRF scores on failure while reporting `rerank_requested`, `rerank_applied`, and `rerank_error`.
- **Configurable Markdown Chunking (`documents-v2`)**: Controlled declaratively in `.knowledge.yaml` (`markdown` and `chunking` sections), with default `max_tokens: 400`, `overlap_tokens: 60`, `merge_same_heading: true`, and `embedding_prefix` enabled. Supports 4 fenced code-block modes (`exclude_all` by default, `include_all`, `exclude_languages`, `include_languages`), configurable trailing related-section exclusion (disabled by default until configured), inline backtick preservation, and heading-only fallback chunks. Omitted ranges are returned separately in `SearchResult.code_blocks` (e.g., `["L88-L111 (python)"]`) and `SearchResult.related_links_lines` (e.g., `"L185-L194"`) for on-demand source inspection.

---

## 2. Architecture

<p align="center">
  <a href="docs/obsidian-knowledge-architecture.html">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.png">
      <source media="(prefers-color-scheme: light)" srcset="docs/architecture-light.png">
      <img alt="Obsidian Knowledge MCP Architecture" src="docs/architecture-dark.png" width="100%">
    </picture>
  </a>
</p>

<p align="center">
  <em>Click the diagram above to open the <strong><a href="docs/obsidian-knowledge-architecture.html">Interactive Architecture Diagram (HTML)</a></strong> in your browser (zoom/pan, route inspection, and node search).</em>
</p>

<details>
<summary><b>View Text-Based ASCII Diagram</b></summary>

```text
[ Obsidian Vault Files ] (.md, .txt, .pdf)
         │
         ▼
┌───────────────────────────────────────────────────────────────────────────────┐
│  [ AI MCP Clients ] (Codex, Claude, Antigravity)   [ CLI / AI Agent Shell ]   │
│           │  (stdio)                                       │  (direct CLI)    │
│           ▼                                                ▼                  │
│  [ Stdio Protocol Proxy ]                         knowledge-mcp find|status|sync
│   (knowledge-mcp serve)                                    │                  │
│           │  (Streamable HTTP: /mcp)                       │  (JSON REST API) │
└───────────┼────────────────────────────────────────────────┼──────────────────┘
            │                                                │
            └──────────────────────┬─────────────────────────┘
                                   ▼
[ Single HTTP Daemon (127.0.0.1:28765, /health, /dashboard) ]
   ├── HostOriginGuardMiddleware (Host 421 / foreign Origin 403)
   ├── Optional Fail-Closed Bearer / Session Auth (required for non-loopback)
   ├── PyTorch Embedding Model (default: BAAI/bge-m3, GPU or CPU)
   ├── PyTorch Cross-Encoder Reranker (default: BAAI/bge-reranker-v2-m3)
   └── Shared Domain Core: /mcp & /api/find, /api/status, /api/sync
         │
         ├──> [ Local Native Qdrant 1.19.1 ] (default: 127.0.0.1:26333 / gRPC 26334)
         │       └── Dense vectors, BM25 index, text chunks & payloads
         │
         └──> [ SQLite State ] (<project_root>/.knowledge/state.sqlite3)
                 └── File sync manifests, index run logs, payload-free query metrics
```
</details>

Streamable HTTP serves `/mcp` via POST requests returning JSON or request-scoped SSE responses (distinct from the retired `/sse` persistent connection transport). Direct HTTP and the default stdio proxy support MCP `2026-07-28` as well as legacy `initialize`-based clients.

---

## 3. Installation & Prerequisites

### 3.1 Prerequisites
- **Python**: 3.11 or higher
- **Qdrant 1.19.1**: Official native binary for Windows, Linux, or macOS (available from [Qdrant GitHub Releases](https://github.com/qdrant/qdrant/releases/tag/v1.19.1)), or any existing healthy local Qdrant instance on loopback.
- **Hardware Acceleration**:
  - **CUDA GPU (Windows / Linux)**: Recommended for fast local embedding and cross-encoder re-ranking.
  - **CPU (Windows / Linux / macOS)**: Fully supported via a single unified PyTorch + `sentence-transformers` execution path.

### 3.2 Setup Steps

1. **Clone the repository**:
   ```bash
   git clone https://github.com/GooDongWoo/obsidian-knowledge-mcp.git
   cd obsidian-knowledge-mcp
   ```

2. **Create and activate a virtual environment**:
   - **Windows (PowerShell)**:
     ```powershell
     python -m venv .venv
     .\.venv\Scripts\Activate.ps1
     ```
   - **Linux / macOS (bash)**:
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     ```

3. **Install PyTorch** (pick the wheel matching your hardware):
   - **CUDA 12.8 GPU (Windows / Linux)**:
     ```bash
     python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128
     ```
   - **CPU-only (Linux / Windows)**:
     ```bash
     python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
     ```
   - **macOS (Apple Silicon / Intel)**:
     ```bash
     python -m pip install torch
     ```

4. **Install `obsidian-knowledge-mcp`**:
   ```bash
   python -m pip install -e .
   python -m pip check
   ```
   To reproduce the pinned Windows Python 3.13 CUDA environment, install the CUDA PyTorch build above first, then run:
   ```powershell
   python -m pip install -c constraints/fastmcp4-windows-py313.txt -e '.[dev]'
   ```
   FastMCP is pinned to `4.0.10` and the MCP Python SDK to `2.2.0`.

5. **Verify PyTorch runtime device**:
   ```bash
   python -c "import torch; print('PyTorch device:', 'cuda' if torch.cuda.is_available() else 'cpu')"
   ```

---

## 4. Quick Start

### 4.1 Configure Environment Variables
Copy `.env.example` to `.env` (git-ignored) and set your Vault and project paths, or export them in your shell:

- **Windows (PowerShell)**:
  ```powershell
  Copy-Item .env.example .env
  $env:KNOWLEDGE_VAULT_ROOT = "C:/Path/To/Your/Obsidian"
  $env:KNOWLEDGE_PROJECT_ROOT = "C:/Path/To/obsidian-knowledge-mcp"
  ```
- **Linux / macOS (bash)**:
  ```bash
  cp .env.example .env
  export KNOWLEDGE_VAULT_ROOT="/path/to/your/obsidian-vault"
  export KNOWLEDGE_PROJECT_ROOT="/path/to/obsidian-knowledge-mcp"
  ```

The project `.env` is loaded before FastMCP is imported. Keep these privacy defaults from `.env.example`:

```dotenv
FASTMCP_CHECK_FOR_UPDATES=off
FASTMCP_TELEMETRY_MODE=off
FASTMCP_SHOW_SERVER_BANNER=false
FASTMCP_DEPRECATION_WARNINGS=true
```

To use custom Hugging Face models, set `KNOWLEDGE_DENSE_MODEL` and/or `KNOWLEDGE_RERANKER_MODEL` in `.env` (and choose a matching `KNOWLEDGE_COLLECTION` name when changing embedding models):
```dotenv
KNOWLEDGE_DENSE_MODEL="BAAI/bge-m3"
KNOWLEDGE_RERANKER_MODEL="BAAI/bge-reranker-v2-m3"
KNOWLEDGE_COLLECTION="obsidian_knowledge_v1"
```

To customize Vault discovery, `document_type` rules, Markdown code-block/related-section filtering, metadata aliases/security/timezone, chunking, and retrieval/BM25 tuning, copy `.knowledge.yaml.example` to `.knowledge.yaml` (git-ignored) or point `KNOWLEDGE_CONFIG_PATH` to a custom YAML file. When absent, neutral built-in defaults apply (`config_source: "defaults"` in `status`). See the [Metadata & Configuration Guide](docs/metadata-and-configuration.md).

### 4.2 Initial Indexing
Configure the local native Qdrant executable (or ensure `qdrant` is on `PATH`, or start an existing localhost Qdrant service), then run the initial index:

- **Windows (PowerShell)**:
  ```powershell
  $env:KNOWLEDGE_QDRANT_EXECUTABLE = "C:/Tools/qdrant-1.19.1/qdrant.exe"
  .\.venv\Scripts\knowledge-mcp.exe index
  ```
- **Linux / macOS (bash)**:
  ```bash
  export KNOWLEDGE_QDRANT_EXECUTABLE="/usr/local/bin/qdrant"
  ./.venv/bin/knowledge-mcp index
  ```

- **Local Qdrant URL**: `KNOWLEDGE_QDRANT_URL` accepts any loopback HTTP port (`1..65535`) on `127.0.0.1`, `localhost`, or `::1` (default `http://127.0.0.1:26333`; auto-launched native Qdrant derives gRPC as `port + 1`, or `65534` when HTTP is `65535`). If a healthy Qdrant instance is already listening at `KNOWLEDGE_QDRANT_URL`, it is reused automatically.
- **Native Storage**: Defaults to `~/.knowledge-qdrant/<project-path-hash>`. Set `KNOWLEDGE_QDRANT_NATIVE_STORAGE` to a short absolute path if needed (recommended on Windows to avoid long-path errors). Unmanaged nonempty directories without the `.knowledge-native-owner.json` marker are refused.
- The first run downloads the configured Hugging Face models and builds the initial index; subsequent runs are incremental.

### 4.3 Background Daemon Management
Manage the shared background daemon with `knowledge-mcp daemon`:

- **Windows (PowerShell)**:
  ```powershell
  .\.venv\Scripts\knowledge-mcp.exe daemon start
  .\.venv\Scripts\knowledge-mcp.exe daemon status
  .\.venv\Scripts\knowledge-mcp.exe daemon stop

  # Register a per-user OS service (no admin required)
  .\.venv\Scripts\knowledge-mcp.exe daemon install              # default: --on-demand
  .\.venv\Scripts\knowledge-mcp.exe daemon install --on-logon   # auto-start at login
  .\.venv\Scripts\knowledge-mcp.exe daemon uninstall
  ```
- **Linux / macOS (bash)**:
  ```bash
  ./.venv/bin/knowledge-mcp daemon start
  ./.venv/bin/knowledge-mcp daemon status
  ./.venv/bin/knowledge-mcp daemon stop

  # Register a per-user OS service (no root required)
  ./.venv/bin/knowledge-mcp daemon install              # default: --on-demand
  ./.venv/bin/knowledge-mcp daemon install --on-logon   # auto-start at login
  ./.venv/bin/knowledge-mcp daemon uninstall
  ```

- **Per-User OS Service (`daemon install` / `daemon uninstall`)**: Registers a user-level service without admin/root privileges—**Windows Task Scheduler** (`ObsidianKnowledgeDaemon`), **Linux `systemd --user`** (`obsidian-knowledge-daemon.service`), or **macOS `launchd`** (`com.obsidian-knowledge.daemon.plist`).
  - `--on-demand` *(default)*: Uses 0 MB at OS login; on the first `daemon start`, `serve`, `find`, or `sync`, the OS service manager starts the daemon outside the caller's Job Object / cgroup so ephemeral agent shells cannot terminate it on exit.
  - `--on-logon`: Also starts the daemon automatically at user login.
- **Idle Auto-Shutdown (`KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`)**: Defaults to `0` (stays resident). Set a positive integer (e.g., `60`) to gracefully unload models and release RAM/VRAM after inactivity. Active searches, syncs, and bootstrap prevent shutdown, and `/health` pings do not reset the timer.

### 4.4 Direct CLI Queries (Without MCP Registration)
Humans and AI agents (including environments where MCP registration is unavailable) can query, inspect, and sync the running daemon directly via `knowledge-mcp`:

- **Windows (PowerShell)**:
  ```powershell
  .\.venv\Scripts\knowledge-mcp.exe find "vector indexing architecture" -n 5 -t project,note
  .\.venv\Scripts\knowledge-mcp.exe find "memory bottleneck" --text --no-rerank
  .\.venv\Scripts\knowledge-mcp.exe status --text
  .\.venv\Scripts\knowledge-mcp.exe sync
  .\.venv\Scripts\knowledge-mcp.exe sync --rebuild --force-full-hash
  ```
- **Linux / macOS (bash)**:
  ```bash
  ./.venv/bin/knowledge-mcp find "vector indexing architecture" -n 5 -t project,note
  ./.venv/bin/knowledge-mcp find "memory bottleneck" --text --no-rerank
  ./.venv/bin/knowledge-mcp status --text
  ./.venv/bin/knowledge-mcp sync
  ./.venv/bin/knowledge-mcp sync --rebuild --force-full-hash
  ```

- **No Env Required for a Running Daemon**: Once the daemon is running on `127.0.0.1:28765`, `find`, `status`, and `sync` work from any shell without re-exporting `KNOWLEDGE_VAULT_ROOT` (`KNOWLEDGE_VAULT_ROOT` is only needed to auto-start a stopped local daemon).
- **Stream Separation**: `stdout` emits UTF-8 JSON (`{"result": [...]}`) by default or a compact summary with `--text`; readiness progress and errors go to `stderr`.
- **Exit Codes**:
  - `0`: success (`sync` completed with `failed == 0` across all models)
  - `1`: general/validation/execution error or partial `sync` failure
  - `2`: daemon not running (`status` or `--no-auto-start`)
  - `3`: daemon not ready (`--no-wait` while `starting`/`indexing`, or `503 daemon_unavailable`)
  - `4`: readiness wait timeout (`--wait-timeout`) or HTTP request timeout (`--timeout`) — never automatically resend `sync`; check `knowledge-mcp status` first
  - `5`: authentication failed (`401 Unauthorized`; run `knowledge-mcp login` or check `KNOWLEDGE_API_TOKEN`)

### 4.5 Remote Daemon Sharing (`main` / `sub`), Auth & Dashboard
Share one Main host's Vault, Qdrant index, and GPU models across multiple Sub client devices over a **Mesh VPN** (WireGuard, Tailscale, ZeroTier) or a **Private LAN** using the same binary (zero VPN SDK dependency):
- **Environment Profiles (`--env-file` / `KNOWLEDGE_ENV_FILE`)**: Copy `.env.remote-vpn.example`, `.env.remote-lan.example`, or `.env.sub.example` to `.env.remote-vpn` / `.env.remote-lan` / `.env.sub` (git-ignored). Sub nodes (`KNOWLEDGE_NODE_ROLE=sub`) require no local Vault, Qdrant, or GPU and forward `find`/`status`/`sync`/`serve` directly to `KNOWLEDGE_REMOTE_DAEMON_URL`.
- **Fail-Closed Authentication**: Non-loopback bindings refuse to start unless authentication is configured (`knowledge-mcp auth set-password` or `KNOWLEDGE_API_TOKEN`). Sub clients authenticate once via `knowledge-mcp login http://<main-ip>:28765 --label <device>` to store a revocable per-device Bearer token in `.knowledge/client-auth.json`.
- **Built-in Web Dashboard & Opt-In Logging**: Visit `http://<main-ip>:28765/dashboard` for session-authenticated status, device token revocation, manual sync, and persistent opt-in toggles for redacted query/error-trace logs (`.knowledge/query.jsonl`, `.knowledge/error-trace.log`; default `false`).
- See the **[Remote Access, Firewall & Security Guide](docs/remote-access-and-security.md)** for Windows Firewall and Linux `ufw` rules, boot-time NIC bind retry, and the cross-device smoke test checklist.

### 4.6 Backfilling `embedding_text` in an Existing Collection
When upgrading a pre-`embedding_text` collection without re-embedding vectors, run a dry-run check first and apply only when `blocked_sources == 0` (with the daemon paused):

```bash
# Dry-run check (read-only)
knowledge-mcp backfill-embedding-text --client codex

# Apply payload-only backfill, then re-verify
knowledge-mcp backfill-embedding-text --client codex --apply
knowledge-mcp backfill-embedding-text --client codex
```

---

## 5. MCP Client Configuration

Register the server with your MCP-compatible AI assistants.

### 5.1 OpenAI Codex (`~/.codex/config.toml`)
- **Windows**:
  ```toml
  [mcp_servers.obsidian_knowledge]
  command = "C:\\Path\\To\\obsidian-knowledge-mcp\\.venv\\Scripts\\knowledge-mcp.exe"
  args = ["serve", "--client", "codex"]
  env = { KNOWLEDGE_VAULT_ROOT = "C:\\Path\\To\\Your\\Obsidian", KNOWLEDGE_PROJECT_ROOT = "C:\\Path\\To\\obsidian-knowledge-mcp" }
  startup_timeout_sec = 900
  ```
- **Linux / macOS**:
  ```toml
  [mcp_servers.obsidian_knowledge]
  command = "/path/to/obsidian-knowledge-mcp/.venv/bin/knowledge-mcp"
  args = ["serve", "--client", "codex"]
  env = { KNOWLEDGE_VAULT_ROOT = "/path/to/your/obsidian-vault", KNOWLEDGE_PROJECT_ROOT = "/path/to/obsidian-knowledge-mcp" }
  startup_timeout_sec = 900
  ```

### 5.2 Claude Code (`claude_desktop_config.json` / Claude Code MCP config)
- **Windows**:
  ```json
  {
    "mcpServers": {
      "obsidian_knowledge": {
        "command": "C:\\Path\\To\\obsidian-knowledge-mcp\\.venv\\Scripts\\knowledge-mcp.exe",
        "args": ["serve", "--client", "claude-code"],
        "env": {
          "KNOWLEDGE_VAULT_ROOT": "C:\\Path\\To\\Your\\Obsidian",
          "KNOWLEDGE_PROJECT_ROOT": "C:\\Path\\To\\obsidian-knowledge-mcp"
        }
      }
    }
  }
  ```
- **Linux / macOS**:
  ```json
  {
    "mcpServers": {
      "obsidian_knowledge": {
        "command": "/path/to/obsidian-knowledge-mcp/.venv/bin/knowledge-mcp",
        "args": ["serve", "--client", "claude-code"],
        "env": {
          "KNOWLEDGE_VAULT_ROOT": "/path/to/your/obsidian-vault",
          "KNOWLEDGE_PROJECT_ROOT": "/path/to/obsidian-knowledge-mcp"
        }
      }
    }
  }
  ```

### 5.3 Antigravity
Register in your workspace or `~/.gemini/antigravity/mcp_config.json` using `--client antigravity` with the same executable path and environment variables.

### 5.4 Direct Streamable HTTP Clients
Direct HTTP clients connect to `http://127.0.0.1:28765/mcp` using Streamable HTTP transport.

---

## 6. MCP Tools & HTTP REST API Reference

| Tool Name | HTTP REST Endpoint | Description | Key Parameters |
| :--- | :--- | :--- | :--- |
| `qdrant-find` | `POST /api/find` | Hybrid semantic + BM25 search across your Vault. | `query` (str, required)<br>`document_type` (list[str])<br>`file_type` (`["md", "txt", "pdf"]`)<br>`created_from`/`created_to` (`YYYY-MM-DD`)<br>`modified_from`/`modified_to` (`YYYY-MM-DD`)<br>`include_private` (bool, default: `false`)<br>`rerank` (bool, default: `true`)<br>`limit` (int, default: `retrieval.default_limit` = 8)<br>`embedding_model` (str \| null) |
| `knowledge-index-status` | `GET /api/status` | Inspect indexing health, point counts, model precision/device, `config_source`, and errors. | *None* |
| `knowledge-index-sync` | `POST /api/sync` | Trigger an on-demand incremental sync. | `rebuild` (bool, default: `false`)<br>`force_full_hash` (bool, default: `false`) |

The JSON REST endpoints (`/api/find`, `/api/status`, `/api/sync`) run on the same FastMCP HTTP app and share 1:1 domain parity with `/mcp`:
- **Security & Privacy Parity**: Protected by `HostOriginGuardMiddleware` (invalid `Host` → `421`, foreign `Origin` → `403`) and fail-closed Bearer/session auth when enabled. Raw queries, document bodies, paths, and exception tracebacks are never written to `state.sqlite3`, `daemon.log`, or HTTP error responses.
- **Stable Error Envelope**: All 4xx/5xx REST errors return `{"code": "<stable_code>", "error": "<safe_message>"}` (`400 invalid_request`, `401 unauthorized`, `422 validation_error`, `503 daemon_starting` / `daemon_indexing` / `daemon_unavailable`, `500 search_failed` / `sync_failed`).
- **Response Parity**: `POST /api/find` returns `{"result": [...]}` identical to `qdrant-find`'s `structured_content` (omitting `embedding_text`); `GET /api/status` returns the `knowledge-index-status` dictionary; `POST /api/sync` returns the per-model `IndexRunSummary` dictionary.
- **Async Startup & Readiness**: HTTP/MCP opens before Qdrant setup, model loading, initial sync, and warmup. `/health` returns HTTP 200 whenever the listener is up, with `status` set to `starting`, `indexing`, `ready`, or `error`. Discovery, the tool list, and status remain responsive during startup and indexing; `qdrant-find` returns an explicit retryable error while indexing is active.
- **Proxy Timeouts & Cancellation**: The stdio proxy defaults to a 15-second tool-call timeout (`KNOWLEDGE_PROXY_TIMEOUT`) and never automatically retries tool calls. Cancelled syncs record `partial` / `sync_cancelled` and reconcile cleanly on the next incremental sync. `KNOWLEDGE_DAEMON_START_TIMEOUT` (default `900` seconds) bounds waiting for the HTTP listener independently of tool timeouts.

---

## 7. Local Privacy, Retention & Documentation Index

### Local Privacy & Retention Defaults
- **`state.sqlite3`**: Stores query timestamps, latency, result count, requested/applied reranking, and stable error codes—never query text, filters, client names, paths, or excerpts. Query metrics expire after 30 days / 10,000 rows (`KNOWLEDGE_QUERY_RETENTION_DAYS`, `KNOWLEDGE_QUERY_MAX_ROWS`); historical index runs expire after 30 days / 1,000 rows (`KNOWLEDGE_INDEX_RETENTION_DAYS`, `KNOWLEDGE_INDEX_MAX_ROWS`), always retaining the newest run per collection. File manifests remain durable.
- **One-Time Privacy Migration**: When opening a legacy pre-privacy database, the first startup creates a consistent one-time backup at `<runtime_dir>/state.pre-privacy.sqlite3`, drops plaintext query/result data, scrubs legacy exception text, and runs `VACUUM`. Remove the backup manually once recovery is no longer needed.
- **`daemon.log`**: Rotates in-process at 1 MiB with 3 backups (`KNOWLEDGE_DAEMON_LOG_MAX_BYTES`, `KNOWLEDGE_DAEMON_LOG_BACKUP_COUNT`), recording only timestamps, severity, and stable event codes.

### Documentation Index
- **[User & Operations Guide](docs/user-guide.md)**: Full cross-platform operational guide (Windows PowerShell + Linux/macOS bash): installation, custom Hugging Face models, indexing, daemon & OS user services, direct CLI queries, remote sharing, and troubleshooting.
- **[Architecture Decisions (ADRs)](docs/architecture-decisions.md)**: Concise Architecture Decision Records (ADR-001 through ADR-008) capturing design rationale and trade-offs.
- **[Remote Access, Firewall & Security Guide](docs/remote-access-and-security.md)**: Multi-device `main`/`sub` setup over Mesh VPN or Private LAN, `.env.*.example` profiles, Windows Firewall & Linux `ufw` rules, Bearer auth, `/dashboard`, and opt-in logging.
- **[Qdrant Status & Diagnostics Guide](docs/qdrant-status-and-diagnostics.md)**: Native Qdrant setup, snapshot/API backup & restore, status/error keywords, REST API & SQLite diagnostic commands, and unindexed file tracking.
- **[Metadata & Configuration Guide](docs/metadata-and-configuration.md)**: YAML frontmatter, sidecar files, `.knowledgeignore`, the 6-section `.knowledge.yaml` schema, fail-fast validation, and `public`/`private` filtering.
- **[Daemon Architecture & Resource Limits (2026-09-20)](docs/2026-09-20-daemon-architecture-and-resource-limits.md)**: Historical root-cause analysis of multi-client RAM/VRAM contention and the single-daemon architecture.
- **[Qdrant & Daemon Hardening Measurements (2026-10-01)](docs/2026-10-01-qdrant-hardening-results.md)**: Benchmark measurements for batch sizing, unchanged sync optimization, native Qdrant migration, and cross-platform locking.
- **[BF16 Inference Results & Cutover Runbook (2026-10-21)](docs/2026-10-21-bf16-inference-results-and-runbook.md)**: Historical synthetic BF16 vs FP32 benchmark results, trade-offs, and safe collection cutover/rollback runbook.
- **[Interactive Architecture Diagram](docs/obsidian-knowledge-architecture.html)**: Standalone HTML architecture diagram with dark/light themes, guided views, and component inspection.
