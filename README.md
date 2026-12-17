# Obsidian Knowledge MCP

[![Python Version](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![FastMCP](https://img.shields.io/badge/MCP-FastMCP%204.0.10-orange.svg)](https://github.com/PrefectHQ/fastmcp)
[![Qdrant](https://img.shields.io/badge/Vector%20Store-Qdrant%20Local-red.svg)](https://qdrant.tech/)

A **local-first, privacy-preserving Model Context Protocol (MCP) server** designed for personal Obsidian Vaults. It provides hybrid dense/sparse retrieval with Korean-optimized re-ranking across Markdown, TXT, and text-extractable PDFs without sending a single byte of your personal notes to third-party cloud APIs.

---

## 1. Why This Project? (Engineering Background & Design Decisions)

### 1.1 Zero Cloud Leakage: Absolute Local Privacy
Personal notes in Obsidian frequently contain private journals, research drafts, financial thoughts, or credentials. Relying on cloud-based vector databases or third-party embedding APIs introduces unavoidable privacy risks.
- **100% On-Device**: Embeddings (`BGE-m3-ko`), cross-encoder re-ranking, and vector search (native `Qdrant` or an existing local service) execute entirely on your local machine.
- **No External Telemetry**: No telemetry or query tracking leaves your computer.

### 1.2 Multi-Agent Resource Contention & System Freezing
In a modern development setup, multiple AI agents (e.g., **Codex**, **Claude Code**, and **Antigravity**) often run simultaneously. Under the standard MCP `stdio` model, each client launched its own Python worker process:
- **Duplicate Model Loading**: Each worker loaded both `multilingual-e5-large` (~2.2GB) and `BGE-m3-ko` (~2.2GB) into memory. Spawning 3 clients instantly consumed **over 13.5GB+ of RAM**.
- **VRAM Depletion & OS Freezing**: Running heavy neural models simultaneously exceeded the 12GB VRAM limit on consumer GPUs (such as the consumer 12 GB CUDA GPU). Windows Display Driver Model (WDDM) responded by paging excess VRAM over the PCIe bus into system RAM, saturating the bus and causing Desktop Window Manager (`dwm.exe`) freezes and mouse lockups.
- **CPU Starvation**: Uncapped PyTorch / ONNX threads commandeered 100% of all logical CPU cores during tokenization.

### 1.3 The Solution: Single HTTP Daemon + Lightweight Stdio Protocol Proxy
To permanently solve these resource bottlenecks, the architecture was restructured:
1. **Single HTTP Daemon**: A dedicated background service (`FastMCP 4.0.10`, MCP SDK `2.2.0`) hosts **one** shared copy of the embedding and re-ranking models. Actual memory depends on precision, inputs and allocator state. It serves Streamable HTTP at `http://127.0.0.1:28765/mcp` and process health at `/health`.
2. **Lightweight Stdio Protocol Proxy**: AI clients launch `knowledge-mcp serve` without importing heavy ML libraries. The official FastMCP proxy mirrors the client's protocol era: modern clients use MCP `2026-07-28` on both sides, while legacy clients retain normal initialize-based negotiation. Modern `server/discover` requests are supported without a forced legacy fallback.
3. **5-Layer Resource Guardrails**:
   - **CPU Thread Clamping**: PyTorch inference defaults to 4 threads, clamped to the available CPU count. This controls inference parallelism; CPU utilization can still spike.
   - **Batched Inferences**: SentenceTransformer embedding and cross-encoder reranking default to batch 8. Native model inference is serialized across providers, including the retained FastEmbed provider.
   - **Chunked Qdrant Upserts**: Points are upserted in batches of 64 to bound each Qdrant request.
   - **File Size Ceiling**: Files over the configured `discovery.max_file_size_mb` limit (default `30` MB in `.knowledge.yaml`) are automatically skipped to protect parser memory.
   - **Docker Rollback Limit**: The optional Docker container retains its 4GB Compose limit; this limit does not apply to native Qdrant.

The default BGE embedding and reranker use SentenceTransformer/PyTorch. Configure `KNOWLEDGE_EMBEDDING_BATCH_SIZE` and `KNOWLEDGE_RERANKER_BATCH_SIZE` (1–256), and `KNOWLEDGE_CPU_THREADS` (positive integer, clamped to the host CPU count). Batch 8 was selected from isolated cached-model CUDA measurements using synthetic inputs: compared with batch 32, embedding peak allocated memory fell by about 273 MiB and reranking by about 286 MiB, with nearly equal elapsed time for that sample. Batch 4 yielded smaller additional memory savings and slower processing. These measurements do not predict total system GPU memory or every workload's latency; see the [measurement record](docs/2026-10-01-qdrant-hardening-results.md).

`KNOWLEDGE_CUDA_MEMORY_FRACTION` is optional and must be greater than 0 and at most 1. It configures PyTorch's process CUDA allocator budget before model loading; unset preserves PyTorch's default. The fraction covers allocator-managed memory, not total VRAM: CUDA context, other allocations and other processes remain outside it. A budget too small for the models or a batch can cause an allocation failure. CPU threads and the GPU allocator budget are process settings. Restart the daemon after changing them. Resource settings preserve model precision, token length and vector normalization, and changing only these settings does not require reindexing.

The retained `LocalFastEmbedProvider` exposes separate ONNX controls: `KNOWLEDGE_ONNX_GPU_MEM_LIMIT` (positive bytes, optional), `KNOWLEDGE_ONNX_ARENA_EXTEND_STRATEGY` (`kSameAsRequested`, the default, or `kNextPowerOfTwo`), and `KNOWLEDGE_ONNX_INTRA_OP_NUM_THREADS` (positive integer, default 4, clamped to the host CPU count). They reach ONNX Runtime's actual session/provider creation. `gpu_mem_limit` limits only the CUDA execution provider's arena and cannot cap total GPU memory. FastEmbed falls back to the CPU provider when CUDA initialization fails. These options apply only when constructing the retained FastEmbed provider; the supported default BGE model and CLI use PyTorch, and no ONNX model is added to the supported model list.

`KNOWLEDGE_INFERENCE_PRECISION=auto` is the common PyTorch embedding/reranker default: CUDA uses `bfloat16`, CPU uses `float32`. Set `float32` to override both models. CUDA auto requires verified **native** BF16 support; unsupported or unprovable support fails embedding initialization. The reranker retains its existing CPU construction retry and uses FP32 on CPU. This policy does not alter FastEmbed/ONNX, BM25, Qdrant storage dtype, or guarantee BF16 for every kernel. Stop and restart the daemon after changing policy; `daemon start` on a running daemon does not reload settings.

Effective embedding dtype is included in index identity. A dtype change triggers a full rewrite at the next sync; preserve the old collection/manifest and select a new versioned collection for cutover. Pre-index with CLI, let it exit, then start the daemon: startup sync should be unchanged only when the new code's dtype signature and sources match. Old manifests without a precision key also require one full sync, even under `float32`. CPU queries against a BF16 corpus have bounded functional coverage; CPU document writes require a complete FP32 reindex with consumers paused.

The [2026-10-21 BF16 results and cutover runbook](docs/2026-10-21-bf16-inference-results-and-runbook.md) records a joined synthetic Windows gate PASS: steady CUDA allocation −49.7% and warm end-to-end p95 −70.5%, **but host end RSS increased from 2.10 to 3.38 GiB and peak RSS also increased**. Quality intervals include zero, critical omissions remain 1→1, and exact adjacent score ties increased 291→1114. These results establish relative gates, not accuracy improvement or production readiness. Production BF16 cutover and long observation remain pending.

### 1.4 Hybrid Retrieval + Cross-Encoder Re-ranking
- **Dense Vector Search**: Powered by `dragonkue/BGE-m3-ko` (1024 dimensions) for deep semantic matching.
- **Sparse BM25 Index**: Built directly inside Qdrant to capture exact technical terms, symbols, and code identifiers.
- **Reciprocal Rank Fusion (RRF)**: Merges dense and sparse candidates into a unified rank.
- **Cross-Encoder Re-ranking**: Second-stage re-ranking defaults to enabled via `dragonkue/bge-reranker-v2-m3-ko`, using CUDA when available and CPU when CUDA is unavailable or initialization fails.
- **Configurable Markdown Chunking (`.knowledge.yaml` `markdown` / `chunking`)**: Uses parser/chunker schema `documents-v2` with configurable `chunking.max_tokens` (default `400`), `chunking.overlap_tokens` (default `60`), `merge_same_heading`, and `embedding_prefix` settings. Supports 4 fenced code-block modes (`exclude_all` by default, `include_all`, `exclude_languages`, `include_languages`), configurable trailing related-section exclusion (neutral empty default unless configured in `.knowledge.yaml`), inline backtick preservation, and heading-only fallback chunks for code-only headings. Omitted line ranges are surfaced separately in `SearchResult.code_blocks` (e.g., `["L88-L111 (python)"]`) and `SearchResult.related_links_lines` (e.g., `"L185-L194"`) for on-demand source reading.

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
  <em>💡 Click the diagram above to open the <strong><a href="docs/obsidian-knowledge-architecture.html">Interactive Architecture Diagram (HTML)</a></strong> in your browser (supports zoom/pan, route inspection, and node search).</em>
</p>

<details>
<summary><b>View Text-based ASCII Diagram</b></summary>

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
[ Single HTTP Daemon (127.0.0.1:28765, /health) ]
   ├── HostOriginGuardMiddleware (Host 421 / foreign Origin 403)
   ├── BGE-m3-ko Embedding Model (GPU / CUDA)
   ├── bge-reranker-v2-m3-ko (CUDA/CPU Warmup)
   └── Shared Domain Core: /mcp & /api/find, /api/status, /api/sync
         │
         ├──> [ Local Qdrant 1.19.1 ] (Port 26333 / 26334)
         │       └── Dense vectors, BM25 index, text chunks & payloads
         │
         └──> [ SQLite State ] (Project/.knowledge/state.sqlite3)
                 └── File sync manifests, generation logs, bounded query metrics
```
</details>

Streamable HTTP uses one `/mcp` endpoint with POST requests and JSON or request-scoped SSE responses. Those SSE responses are distinct from the retired HTTP+SSE transport's persistent `/sse` connection and separate message endpoint. Modern requests use discovery and per-request protocol metadata without requiring `initialize`, a protocol session ID, or a separate GET stream. Direct HTTP and the default stdio proxy support MCP `2026-07-28`.

---

## 3. Installation & Prerequisites

### 3.1 Prerequisites
- **Python**: 3.11 or higher
- **Qdrant 1.19.1**: Official native executable (Windows/Linux); Docker Desktop is optional for rollback.
- **Hardware Acceleration**:
  - **Windows (GPU Recommended)**: CUDA 12.x compatible GPU for fast embedding inference (falls back to CPU if unavailable).
  - **Linux / WSL (CPU Mode Supported)**: Optimized CPU inference via PyTorch CPU and lightweight CPU FastEmbed/ONNX Runtime.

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
   - **Linux / WSL (bash)**:
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     ```

3. **Install PyTorch**:
   - **Windows (with CUDA 12.8 support)**:
     ```powershell
     python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128
     ```
   - **Linux / WSL (CPU mode)**:
     Install the lightweight CPU-only PyTorch build first to prevent pip from downloading multi-gigabyte CUDA runtime wheels:
     ```bash
     pip install torch --index-url https://download.pytorch.org/whl/cpu
     ```

4. **Install dependencies**:
   - **Windows**:
     ```powershell
     python -m pip install -e .
     python -m pip check
     ```
     To reproduce the Windows Python 3.13 CUDA environment, install the CUDA PyTorch build above first, then use `python -m pip install -c constraints/fastmcp4-windows-py313.txt -e '.[dev]'`. This constraints file describes that environment; it is not a cross-platform lockfile. FastMCP is pinned to `4.0.10` and the MCP SDK to `2.2.0`.
   - **Linux / WSL**:
     ```bash
     pip install -e .
     pip check
     ```
     > [!NOTE]
     > `pyproject.toml` uses PEP 508 platform markers (`sys_platform == 'win32'` vs `sys_platform != 'win32'`). On Windows, GPU wheels (`fastembed-gpu`, `onnxruntime-gpu`, `nvidia-*`) are selected. On Linux/macOS, standard CPU wheels (`fastembed`, `onnxruntime`) are installed automatically without heavyweight NVIDIA GPU runtime wheels.

5. **Verify runtime device**:
   - **Windows (GPU verification)**:
     ```powershell
     python -c "import torch; print('CUDA Available:', torch.cuda.is_available())"
     ```
   - **Linux / WSL (CPU verification)**:
     ```bash
     python -c "import torch; print('PyTorch device:', 'cuda' if torch.cuda.is_available() else 'cpu')"
     ```

The `qdrant-mcp` extra has been removed: its old `mcp-server-qdrant==0.8.1` dependency pins FastMCP `2.7.0` and Pydantic `<2.12.0`. If you need that separate server, keep it in a separate FastMCP 2 environment.

For an existing installation, create a fresh `.venv` in a separate checkout/worktree. Retain the original checkout, editable environment, and client settings for rollback; do not upgrade the original environment in place or copy a virtual environment. The transport/protocol migration alone requires no collection rebuild or SQLite/Qdrant format change. The separate inference precision migration above requires a full sync when embedding dtype or the legacy precision signature changes.

---

## 4. Quick Start

### 4.1 Set Environment Variables
Set the paths to your Obsidian Vault and this project repository:
```powershell
$env:KNOWLEDGE_VAULT_ROOT = "C:\Path\To\Your\Obsidian"
$env:KNOWLEDGE_PROJECT_ROOT = "C:\Path\To\obsidian-knowledge-mcp"
```

The project `.env` is loaded before FastMCP imports. Keep the daemon bound to localhost and use these defaults from `.env.example`:

```dotenv
FASTMCP_CHECK_FOR_UPDATES=off
FASTMCP_TELEMETRY_MODE=off
FASTMCP_SHOW_SERVER_BANNER=false
FASTMCP_DEPRECATION_WARNINGS=true
```

No global OpenTelemetry exporter is configured by this project. SDK tracing dependencies alone do not imply remote export; embedding and search remain local.

To customize Vault discovery, `document_type` classification rules, markdown parsing (`code_blocks`, `related_sections`), metadata aliases/security/timezone, chunking, and retrieval/BM25 tuning, copy `.knowledge.yaml.example` to `.knowledge.yaml` in the project root (git-ignored), or point `KNOWLEDGE_CONFIG_PATH` in `.env` to a custom YAML file. When absent, neutral built-in defaults apply (`config_source: "defaults"` in `status`, vs `"file"` or `"custom_file"`). Explicit frontmatter or sidecar YAML `document_type:` still takes precedence over `types.rules`, and unmatched files use `types.default` (`"other"`). Configuration is strictly validated on startup (Fail-Fast) and requires stopping and restarting the daemon (`knowledge-mcp daemon stop` then `start`) to apply; indexing-affecting changes auto-reindex on the next sync, while `retrieval.bm25` changes require a new `KNOWLEDGE_COLLECTION` or `--rebuild`. See the [Metadata & Configuration Guide](docs/metadata-and-configuration.md) for the full 6-section schema.

### 4.2 Initial Indexing
Configure the official Qdrant 1.19.1 executable, then execute the initial index:
```powershell
$env:KNOWLEDGE_QDRANT_EXECUTABLE = "C:/Tools/qdrant-1.19.1/qdrant.exe"
.\.venv\Scripts\knowledge-mcp.exe index
```
- A healthy localhost Qdrant at HTTP `127.0.0.1:26333` (gRPC `26334`) is reused. Legacy URL input `http://127.0.0.1:6333` is normalized to `26333`. Otherwise the launcher starts the configured native executable (or `qdrant` on PATH), bound to 127.0.0.1. Services should use the absolute executable path.
- Native data defaults to `%USERPROFILE%/.knowledge-qdrant/<project-path-hash>`; set `KNOWLEDGE_QDRANT_NATIVE_STORAGE` to a short absolute path if needed. Existing nonempty directories without the native ownership marker are refused.
- Existing Docker data remains under `KNOWLEDGE_QDRANT_STORAGE` (default `.knowledge/qdrant`). Select `KNOWLEDGE_QDRANT_BACKEND=docker` explicitly for rollback. An existing installation needs a snapshot restore into new native storage before cutover; see the [migration and optional Windows service procedure](docs/qdrant-status-and-diagnostics.md#native-qdrant-migration).
- The first run downloads the embedding model and builds the initial index. Subsequent runs are fully incremental.

### 4.3 Background Daemon Management
Manage the shared background daemon using the `daemon` subcommands:
```powershell
# Start the background daemon
.\.venv\Scripts\knowledge-mcp.exe daemon start

# Check status, PID, and OS user service state
.\.venv\Scripts\knowledge-mcp.exe daemon status

# Stop the daemon (unloads models from memory)
.\.venv\Scripts\knowledge-mcp.exe daemon stop

# Register a per-user OS service (no admin/root required)
.\.venv\Scripts\knowledge-mcp.exe daemon install              # default: --on-demand
.\.venv\Scripts\knowledge-mcp.exe daemon install --on-logon   # auto-start at user login

# Remove the installed OS user service
.\.venv\Scripts\knowledge-mcp.exe daemon uninstall
```

- **Per-User OS Service (`daemon install` / `daemon uninstall`)**: Registers a user-level service without admin/root privileges—**Windows Task Scheduler** (`ObsidianKnowledgeDaemon`), **Linux `systemd --user`** (`obsidian-knowledge-daemon.service`), or **macOS `launchd`** (`com.obsidian-knowledge.daemon.plist`).
  - `--on-demand` *(default)*: Consumes 0 MB at OS login; on the first `daemon start`, `serve`, `find`, or `sync`, the OS service manager launches the daemon outside the caller's Job Object / cgroup so single-shot AI agent shells cannot kill it on exit.
  - `--on-logon`: Also starts the daemon automatically when you log in.
- **Idle Auto-Shutdown (`KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`)**: Defaults to `0` (disabled; daemon stays resident). Setting a positive integer (e.g., `60`) gracefully shuts down the daemon after that many minutes of inactivity to release RAM/VRAM. Active searches, syncs, and startup bootstrap prevent shutdown, and `/health` pings do not reset the idle timer.

### 4.4 Direct CLI Queries (Without MCP Registration)
Both humans and AI agents (including environments where MCP registration is unavailable or restricted) can query, inspect, and sync the running daemon directly via `knowledge-mcp`:

```powershell
# Semantic + BM25 search (default stdout: MCP-parity JSON {"result": [...]})
.\.venv\Scripts\knowledge-mcp.exe find "CUDA optimization" -n 5 -t diary,experience

# Human-readable text summary
.\.venv\Scripts\knowledge-mcp.exe find "CUDA optimization" --text --no-rerank

# Inspect daemon and index status (never auto-starts a stopped daemon)
.\.venv\Scripts\knowledge-mcp.exe status --text

# Trigger incremental sync (or full rebuild)
.\.venv\Scripts\knowledge-mcp.exe sync
.\.venv\Scripts\knowledge-mcp.exe sync --rebuild --force-full-hash
```

- **No Env Required for Running Daemon**: Once the daemon is running on `127.0.0.1:28765`, `find`, `status`, and `sync` work from any new shell without re-exporting `KNOWLEDGE_VAULT_ROOT`. `KNOWLEDGE_VAULT_ROOT` (via environment or `.env`) is only needed if `find` or `sync` must auto-start a stopped daemon.
- **Stream Separation & Formats**: `stdout` emits UTF-8 JSON (`ensure_ascii=False, indent=2`) by default or a compact summary with `--text`; daemon startup/readiness progress and error messages go to `stderr`.
- **Key Flags**:
  - `find`: `-n/--limit` (1 to configured `retrieval.max_limit`, default `retrieval.default_limit` = `8`, default max `20`), `-t/--document-type` and `-f/--file-type` (repeatable or comma-separated), `--created-from/to`, `--modified-from/to` (`YYYY-MM-DD`), `--include-private`, `--no-rerank`, `--embedding-model`, `--timeout` (default `30`s), `--wait-timeout` (default `120`s), `--no-auto-start`, `--no-wait`, `--client`, `--host`, `--port`, `--text`.
  - `status`: `--timeout` (default `5`s), `--host`, `--port`, `--text`.
  - `sync`: `--rebuild`, `--force-full-hash`, `--timeout` (default `300`s), `--wait-timeout` (default `120`s), `--no-auto-start`, `--no-wait`, `--client`, `--host`, `--port`, `--text`.
- **Auto-Start, Readiness & Exit Codes**: By default, `find` and `sync` auto-start a stopped daemon and wait up to `--wait-timeout` for readiness (`starting`/`indexing` for `find`, `starting` for `sync`). Use `--no-auto-start` or `--no-wait` to fail fast. Never automatically resend `sync` after a timeout—inspect `knowledge-mcp status` instead.
  - `0`: success (`sync` completed with `failed == 0` across all models)
  - `1`: general/validation/execution error or partial `sync` failure
  - `2`: daemon not running (`status` or `--no-auto-start`)
  - `3`: daemon not ready (`--no-wait` while `starting`/`indexing`, or `503 daemon_unavailable`)
  - `4`: readiness wait timeout (`--wait-timeout`) or HTTP request timeout (`--timeout`)
  - `5`: authentication failed (`401 Unauthorized`; run `knowledge-mcp login` or check `KNOWLEDGE_API_TOKEN`)

### 4.5 Remote Daemon Sharing (`main` / `sub`), Auth & Dashboard
Share one Main PC's Vault, Qdrant index, and GPU models across multiple Sub PCs over a Tailscale virtual NIC (Home) or an isolated company LAN (Company) using the exact same binary (zero Tailscale code dependency):
- **Environment Profiles (`--env-file` / `KNOWLEDGE_ENV_FILE`)**: Copy `.env.home.example`, `.env.company.example`, or `.env.sub.example` to `.env.home` / `.env.company` / `.env.sub` (git-ignored). Sub nodes (`KNOWLEDGE_NODE_ROLE=sub`) require no local Vault, Qdrant, or GPU and forward `find`/`status`/`sync`/`serve` directly to `KNOWLEDGE_REMOTE_DAEMON_URL`.
- **Fail-Closed Authentication**: Non-loopback bindings require authentication configured first (`knowledge-mcp auth set-password` or `KNOWLEDGE_API_TOKEN`). Sub PCs authenticate once via `knowledge-mcp login http://<main-ip>:28765 --label <device>` to store a revocable per-device Bearer token.
- **Built-in Web Dashboard & Opt-In Logging**: Visit `http://<main-ip>:28765/dashboard` for session-authenticated status, device token revocation, manual sync, and persistent opt-in toggles for redacted query/error-trace logs (`.knowledge/query.jsonl`, `.knowledge/error-trace.log`; default `false`).
- See the **[Remote Access, Firewall & Security Guide](docs/remote-access-and-security.md)** for Windows Firewall rules, boot-time NIC bind retry, and the cross-PC smoke test checklist.

---

### Backfill reranker input in an existing collection

Run the command with the same Vault, collection, embedding model revision and effective dtype used to build the index. Qdrant must already be running. The first command checks the selected Vault, manifest and collection and prints aggregate counts.

```powershell
.\.venv\Scripts\knowledge-mcp.exe backfill-embedding-text --client codex
```

Check that the target is correct and `blocked_sources` is zero. Pause the old MCP daemon and any direct writers to the collection before applying the backfill. Check the counts again before starting the upgraded daemon.

```powershell
.\.venv\Scripts\knowledge-mcp.exe backfill-embedding-text --client codex --apply
.\.venv\Scripts\knowledge-mcp.exe backfill-embedding-text --client codex
```

`checked_points` is the expected point count from the manifest. `missing_points` counts points without the new field, and `updated_points` counts writes confirmed by a read-back. Exit code 0 means the check or apply completed. Exit code 1 means validation was blocked or an operation failed. If files or indexing inputs changed, complete the usual incremental sync before trying again. After an interrupted write, run the check again to confirm progress. Applying again fills the remaining eligible points. The backfill uses payload-only writes and preserves vectors, point IDs and the manifest.

## 5. MCP Client Configuration

Register the server with your favorite AI coding assistants.

### 5.1 OpenAI Codex (`~/.codex/config.toml`)
```toml
[mcp_servers.obsidian_knowledge]
command = "C:\\Path\\To\\obsidian-knowledge-mcp\\.venv\\Scripts\\knowledge-mcp.exe"
args = ["serve", "--client", "codex"]
env = { KNOWLEDGE_VAULT_ROOT = "C:\\Path\\To\\Your\\Obsidian", KNOWLEDGE_PROJECT_ROOT = "C:\\Path\\To\\obsidian-knowledge-mcp" }
startup_timeout_sec = 900
```

### 5.2 Claude Code (`claude_desktop_config.json`)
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

### 5.3 Antigravity
Register in your workspace MCP configuration with `--client antigravity` and the corresponding environment variables.

### 5.4 Existing Clients and Direct HTTP
For stdio clients, retain the `serve` command and point it to the new checkout's `.venv\Scripts\knowledge-mcp.exe`. For direct HTTP clients, change the URL from `/sse` to `http://127.0.0.1:28765/mcp` and select Streamable HTTP transport. Legacy client compatibility does not require the old `/sse` endpoint.

During cutover, close the old clients/proxies, stop the old daemon, and confirm its port/PID has been released before starting the new daemon. Check `/health`, discovery, the tool list, and a search, then reconnect clients. Do not run both daemons against the same runtime directory/port. To roll back, stop the new clients/daemon and restore the retained original checkout, environment, and client settings (including `/sse` for old direct HTTP configurations); do not delete the index.

---

## 6. MCP Tools & HTTP REST API Reference

| Tool Name | HTTP REST Endpoint | Description | Key Parameters |
| :--- | :--- | :--- | :--- |
| `qdrant-find` | `POST /api/find` | Hybrid semantic + BM25 search across your Vault. | `query` (str, required)<br>`document_type` (list[str])<br>`file_type` (`["md", "txt", "pdf"]`)<br>`created_from`/`created_to` (`YYYY-MM-DD`)<br>`modified_from`/`modified_to` (`YYYY-MM-DD`)<br>`include_private` (bool, default: `false`)<br>`rerank` (bool, default: `true`)<br>`limit` (int, default: `retrieval.default_limit` = 8)<br>`embedding_model` (str \| null) |
| `knowledge-index-status` | `GET /api/status` | Inspect indexing health, point counts, `config_source`, and errors. | *None* |
| `knowledge-index-sync` | `POST /api/sync` | Trigger an on-demand incremental sync. | `rebuild` (bool, default: `false`)<br>`force_full_hash` (bool, default: `false`) |

The JSON REST endpoints (`/api/find`, `/api/status`, `/api/sync`) run on the same FastMCP HTTP app and share 1:1 domain parity with `/mcp`:
- **Same Security & Privacy Guarantees**: Protected by `HostOriginGuardMiddleware` (invalid `Host` → `421`, foreign `Origin` → `403`) on `127.0.0.1`, and never write raw queries, document bodies, paths, or exception strings to `state.sqlite3`, `daemon.log`, or HTTP error responses.
- **Stable Error Envelope**: All 4xx/5xx REST errors return `{"code": "<stable_code>", "error": "<safe_message>"}` (`400 invalid_request`, `422 validation_error`, `503 daemon_starting` / `daemon_indexing` / `daemon_unavailable`, `500 search_failed` / `sync_failed`).
- **Response Parity**: `POST /api/find` returns `{"result": [...]}` identical to `qdrant-find`'s `structured_content` (omitting `embedding_text`); `GET /api/status` returns the `knowledge-index-status` dictionary; `POST /api/sync` returns the per-model `IndexRunSummary` dictionary.

The proxy's tool-call timeout defaults to 15 seconds (`KNOWLEDGE_PROXY_TIMEOUT` overrides it). A timeout or cancellation does not establish whether sync completed: cancellation can stop work after partial progress. An interrupted index run records `partial` with `sync_cancelled`; the next ordinary incremental sync reconciles its manifest and vector generations. The proxy does not automatically retry tool calls. Inspect `knowledge-index-status` and the daemon logs before deciding whether to retry an incremental sync; never automatically resend sync or rebuild after a timeout.

Concurrent clients share a process startup lock, and sync calls queue asynchronously before taking the filesystem writer lock. Startup timeout terminates the owned unready process tree before releasing the startup lock. The proxy reuses its verified SSL context while the SDK creates independent backend sessions, avoiding repeated Windows trust-store loading without sharing protocol sessions.

HTTP/MCP opens before Qdrant setup, model loading, initial incremental sync, and reranker warmup. `/health` returns HTTP 200 when the server is listening, with `status` set to `starting`, `indexing`, `ready`, or `error`; HTTP 200 does not imply search readiness. Discovery, the tool list, and `knowledge-index-status` remain available during startup and indexing. Status includes `state`, per-model `progress` counters, `last_completed`, and a stable `last_error`; model counts and index outcomes are snapshots refreshed after initialization/sync/warmup.

Search requests default to `rerank=true`; explicit `false` preserves RRF ranking and does not load the reranker during search. CUDA initialization failure triggers one CPU construction retry. Successful CPU reranking reports `rerank_applied=true`. If initialization, inference, or score validation fails, search returns the original RRF scores/order with `rerank_requested=true`, `rerank_applied=false`, and `rerank_error` set to `reranker_init_failed`, `reranker_inference_failed`, or `reranker_invalid_scores`. Initialization failure is cached for the reranker instance; restart the daemon to retry loading. Inference and score failures can recover on the next search. Each result carries these fields in both the per-result text output and structured `{"result": [...]}` envelope. Scores are raw cross-encoder relevance scores only when `rerank_applied=true`; source caps and the final limit are applied after ranking. Empty searches do not apply or load the reranker.

Status includes the actual reranker `device` (`cuda`, `cpu`, or `null` before successful initialization), `loaded`, and `last_fallback`. The fallback code distinguishes CPU selection (`reranker_cuda_unavailable` / `reranker_cuda_init_failed`) from an RRF fallback. A subsequent successful rerank resets the last inference/score failure to its device selection fallback, or `null` for CUDA. These lightweight fields refresh on each status request without querying Qdrant.

Live precision status adds `embedding_precision_policy`, `embedding_effective_dtype`, and `embedding_device` to each model entry under `models` (or the top level for a single store). `reranker` adds `precision_policy` and `effective_dtype`; unresolved values can be `null`. These fields report current loaded model facts without loading a model or refreshing Qdrant. Inspect both models, fallback codes, completed index status and actual searches before reconnecting consumers.

During active indexing, `qdrant-find` returns an explicit indexing/retry tool error. Before models exist it reports starting or initialization failure. Once indexing stops, searches can use a valid existing collection even if the latest sync was partial; Qdrant connection errors are reported as search errors. Optional warmup failure is reported as `warmup_error` and leaves base retrieval available. Initial and manual sync share one writer queue. Shutdown cancels managed work, finishes any already-running file/SQLite/model thread operation, records interrupted sync, and closes Qdrant clients on their owning event loop. A native model operation already in progress can delay graceful shutdown.

`KNOWLEDGE_DAEMON_START_TIMEOUT` (default 900 seconds) now bounds waiting for the HTTP listener, independently of model/index readiness. The proxy's normal tool-call deadline remains 15 seconds.

---

## 7. Documentation Index

### Local privacy and retention

`state.sqlite3` records query timestamps, latency, result count, requested/applied reranking, and stable failure codes. Search text, filters, client names, result identifiers, paths, and excerpts are discarded. Successful searches record actual `rerank_applied` from their own results; explicit `false` and empty results record false. General search failures retain an unknown (`NULL`) applied outcome. A requested rerank is not evidence of successful reranking. Query metrics expire after 30 days and are capped at 10,000 rows (`KNOWLEDGE_QUERY_RETENTION_DAYS`, `KNOWLEDGE_QUERY_MAX_ROWS`). Historical index runs expire after 30 days and are capped at 1,000 rows (`KNOWLEDGE_INDEX_RETENTION_DAYS`, `KNOWLEDGE_INDEX_MAX_ROWS`), with the newest status for each collection always retained in addition to that cap. Startup, operation writes, and status reads enforce retention. SQLite reuses freed pages and compacts substantial deletion backlogs. Manifest state remains durable and grows with the Vault.

The first initialization of an older database makes a consistent, one-time backup at `<runtime_dir>/state.pre-privacy.sqlite3`, migrates metrics, drops plaintext query/result data, scrubs legacy exception text, and runs `VACUUM`. Failed schema changes roll back and interrupted compaction is retried. The backup retains the old sensitive data and is never automatically deleted or overwritten. Its path is reported during migration; stop the daemon, verify index status, then manually remove the backup when recovery is no longer needed. To restore, stop every daemon/indexer, retain a copy of the current database, and copy the backup to `state.sqlite3` before running the previous checkout. Running this version on the restored database will migrate it again. External backups and filesystem recovery copies are outside this cleanup.

`daemon.log` rotates within the running process at 1 MiB, keeping three numbered backups (`KNOWLEDGE_DAEMON_LOG_MAX_BYTES`, `KNOWLEDGE_DAEMON_LOG_BACKUP_COUNT`). Persisted records contain timestamp, severity, and stable event codes; arbitrary library messages, stdout/stderr text, and tracebacks are discarded. Foreground daemon runs still display console diagnostics. Background startup uses the child's rotating event streams rather than a raw append handle. A failure before logging initializes may only appear as an exit code. Existing older log files may still contain prior data; inspect and remove them manually after stopping the daemon if required. Invalid or zero retention/log limits fall back to the bounded defaults.

For in-depth guides, operational scripts, and diagnostics:

- 📖 **[Korean User Guide (한국어 운영 가이드)](docs/user-guide-ko.md)**: Detailed PowerShell commands, manual rebuilds, step-by-step operations, and local setup scripts.
- 🔐 **[Remote Access, Firewall & Security Guide](docs/remote-access-and-security.md)**: Multi-PC `main`/`sub` architecture (Home Tailscale vs Company LAN), `.env.*.example` profiles, Windows Firewall rules, Bearer auth, `/dashboard`, and opt-in logging.
- 🔍 **[Qdrant Status & Diagnostics Guide](docs/qdrant-status-and-diagnostics.md)**: Explains status keywords (`completed`, `partial`, `parse_failed`), Qdrant REST APIs, SQLite schema, and unindexed file tracking scripts.
- 🏷️ **[Metadata & Configuration Guide](docs/metadata-and-configuration.md)**: Formatting YAML frontmatter, sidecar files, `.knowledgeignore`, `.knowledge.yaml` (6-section Vault configuration, Fail-Fast validation, `KNOWLEDGE_CONFIG_PATH`), and privacy levels (`public`/`private`).
- ⚡ **[Daemon Architecture & Resource Limits Session Log](docs/2026-09-20-daemon-architecture-and-resource-limits.md)**: Deep-dive root-cause analysis on RAM freezing and the 5-layer guardrail implementation.
- 📊 **[Interactive Architecture Diagram](docs/obsidian-knowledge-architecture.html)**: Standalone HTML architecture map with themes and component inspection.
