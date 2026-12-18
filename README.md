# Obsidian Knowledge MCP

[![Python Version](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![FastMCP](https://img.shields.io/badge/MCP-FastMCP%204.0.10-orange.svg)](https://github.com/PrefectHQ/fastmcp)
[![Qdrant](https://img.shields.io/badge/Vector%20Store-Qdrant%20Local-red.svg)](https://qdrant.tech/)

A **local-first, privacy-preserving Model Context Protocol (MCP) server** for Obsidian Vaults. It gives AI coding assistants and local shells hybrid semantic + BM25 search with cross-encoder re-ranking across Markdown, TXT, and text-extractable PDFs—without sending a single byte of your notes to third-party cloud APIs.

---

## Highlights

- **100% On-Device Privacy**: PyTorch embeddings, cross-encoder re-ranking, and local native Qdrant run entirely on your hardware. External telemetry is disabled and default metrics store zero query text, file paths, or document bodies.
- **One Shared Daemon for Multiple AI Agents**: A single background HTTP daemon (`:28765`) serves **Codex**, **Claude Code**, **Antigravity**, and direct CLI calls simultaneously via a lightweight stdio proxy—loading ML models **once** instead of duplicating gigabytes of RAM/VRAM per client.
- **Hybrid Retrieval + Smart Markdown Chunking**: Combines dense vectors (default `BAAI/bge-m3`), Qdrant native BM25, Reciprocal Rank Fusion (RRF), and Cross-Encoder re-ranking (default `BAAI/bge-reranker-v2-m3`). Any Hugging Face `sentence-transformers` / `CrossEncoder` model works out of the box with automatic vector dimension detection.
- **MCP, Direct CLI & Multi-Device Sharing**: Use Streamable HTTP `/mcp`, 1:1 parity `/api/*` JSON endpoints, or direct `knowledge-mcp find|status|sync` commands when MCP isn't available. Optionally share one Main host across laptops (`sub` nodes) over a Mesh VPN or Private LAN with fail-closed Bearer auth and a built-in `/dashboard`.
- **Declarative Vault Config & Per-User OS Services**: Configure document types, privacy levels (`public`/`private`), code-block/link exclusion, chunking, and BM25 in `.knowledge.yaml`, and register a rootless background service (`Task Scheduler`, `systemd --user`, or `launchd`).

---

## Why Obsidian Knowledge MCP?

| Capability | Naive Per-Client Stdio MCP | Cloud RAG / Hosted Vector DB | **Obsidian Knowledge MCP** |
| :--- | :--- | :--- | :--- |
| **Data Privacy** | Local, varies by embedding API | Notes & queries leave your machine | **100% on-device**, zero telemetry, payload-free metrics |
| **Multi-Agent RAM / VRAM** | Spawns N copies of ML models (OS freezes) | Cloud-billed per token/request | **1 shared daemon** + lightweight stdio proxy + resource guardrails |
| **Retrieval Quality** | Often dense-only or keyword-only | Vendor-locked models & chunkers | **Dense + BM25 + RRF + Cross-Encoder** + line-level source pointers |
| **Model Flexibility** | Often hardcoded to 1 model / dimension | Tied to provider APIs | **Any Hugging Face model** via `.env` with auto dimension detection |
| **Multi-Device & Non-MCP Access** | Local single-client stdio only | Requires hosted auth & sync | **Built-in `main`/`sub` remote sharing**, Bearer auth, `/dashboard`, and **direct CLI** |

---

## Architecture

```mermaid
flowchart LR
    subgraph Clients["Clients & Agents"]
        MCP["AI MCP Clients<br/>(Codex · Claude Code · Antigravity)"]
        CLI["Direct CLI / Agent Shell<br/>(knowledge-mcp find / status / sync)"]
        SUB["Remote Sub Devices<br/>(Mesh VPN or Private LAN)"]
    end

    PROXY["Lightweight Stdio Proxy<br/>(knowledge-mcp serve, zero ML imports)"]

    subgraph Daemon["Single Shared HTTP Daemon (FastMCP 4 · :28765)"]
        GUARD["Host/Origin Guard + Optional Fail-Closed Auth"]
        ROUTES["/mcp (Streamable HTTP) · /api/* · /dashboard · /health"]
        MODELS["PyTorch Shared Models (CUDA BF16 / CPU FP32)<br/>Dense Embedding + Cross-Encoder Reranker"]
    end

    subgraph Storage["Local Data & Storage"]
        VAULT["Obsidian Vault<br/>(.md · .txt · .pdf + .knowledge.yaml)"]
        QDRANT["Local Native Qdrant (:26333)<br/>Dense Vectors + Native BM25"]
        SQLITE["SQLite State (.knowledge/state.sqlite3)<br/>Manifests + Payload-Free Metrics"]
    end

    MCP -->|stdio| PROXY
    PROXY -->|Streamable HTTP| GUARD
    CLI -->|JSON REST| GUARD
    SUB -->|Bearer Auth| GUARD
    GUARD --> ROUTES
    ROUTES --> MODELS
    MODELS --> QDRANT
    ROUTES --> SQLITE
    VAULT -->|Incremental Indexer| MODELS
```

For full engineering rationale (why a shared daemon, Streamable HTTP, native Qdrant, chunking v2, and BF16 precision were chosen), see the [Architecture Decision Records](docs/history/architecture-decisions.md).

---

## Quick Start

### 1. Prerequisites
- **Python 3.11+**
- **Qdrant 1.19.1** native binary ([GitHub Releases](https://github.com/qdrant/qdrant/releases/tag/v1.19.1)) or any healthy local Qdrant instance on loopback
- **Hardware**: CUDA GPU (Windows/Linux) recommended for fast inference; CPU mode fully supported on Windows, Linux, and macOS

### 2. Install

```bash
git clone https://github.com/GooDongWoo/obsidian-knowledge-mcp.git
cd obsidian-knowledge-mcp
```

Create and activate a virtual environment, install the matching PyTorch wheel, then install the package:

<details open>
<summary><b>Windows (PowerShell)</b></summary>

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Choose GPU (CUDA 12.8) or CPU-only PyTorch:
python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128
# python -m pip install torch --index-url https://download.pytorch.org/whl/cpu

python -m pip install -e .
```
</details>

<details>
<summary><b>Linux / macOS (bash)</b></summary>

```bash
python3 -m venv .venv
source .venv/bin/activate

# Choose PyTorch wheel for your hardware:
python -m pip install torch --index-url https://download.pytorch.org/whl/cpu   # Linux CPU
# python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128  # Linux CUDA
# python -m pip install torch                                                  # macOS

python -m pip install -e .
```
</details>

### 3. Configure `.env`

Copy `.env.example` to `.env` (git-ignored) and set your Vault path and Qdrant binary (or put `qdrant` on `PATH`):

```dotenv
KNOWLEDGE_VAULT_ROOT="/path/to/your/obsidian-vault"
KNOWLEDGE_PROJECT_ROOT="/path/to/obsidian-knowledge-mcp"
# KNOWLEDGE_QDRANT_EXECUTABLE="/usr/local/bin/qdrant"   # or C:/Tools/qdrant-1.19.1/qdrant.exe

# Optional: use any Hugging Face sentence-transformers / CrossEncoder models
KNOWLEDGE_DENSE_MODEL="BAAI/bge-m3"
KNOWLEDGE_RERANKER_MODEL="BAAI/bge-reranker-v2-m3"
KNOWLEDGE_COLLECTION="obsidian_knowledge_v1"
```

> [!TIP]
> To customize document types, Markdown code-block/link exclusion, metadata aliases, chunking, or BM25 language settings, copy `.knowledge.yaml.example` to `.knowledge.yaml`. See the [Metadata & Configuration Guide](docs/guides/metadata-and-configuration.md).

### 4. Index & Start the Shared Daemon

```bash
# 1. Build the initial index (subsequent runs are incremental)
knowledge-mcp index

# 2. Start the shared background daemon
knowledge-mcp daemon start
knowledge-mcp status --text

# 3. (Recommended) Register a rootless per-user OS service (default: --on-demand)
knowledge-mcp daemon install
```

*(On Windows without an activated venv, invoke `.\.venv\Scripts\knowledge-mcp.exe`; on Linux/macOS, `./.venv/bin/knowledge-mcp`.)*

---

## MCP Client Configuration

Register the lightweight stdio proxy (`knowledge-mcp serve`) with your AI coding tools. Use `.venv\Scripts\knowledge-mcp.exe` on Windows or `.venv/bin/knowledge-mcp` on Linux/macOS.

### OpenAI Codex (`~/.codex/config.toml`)
```toml
[mcp_servers.obsidian_knowledge]
command = "/path/to/obsidian-knowledge-mcp/.venv/bin/knowledge-mcp"
args = ["serve", "--client", "codex"]
env = { KNOWLEDGE_VAULT_ROOT = "/path/to/your/obsidian-vault", KNOWLEDGE_PROJECT_ROOT = "/path/to/obsidian-knowledge-mcp" }
startup_timeout_sec = 900
```

### Claude Code / Claude Desktop (`claude_desktop_config.json`)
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

### Antigravity & Direct Streamable HTTP
- **Antigravity**: Register the same command with `args = ["serve", "--client", "antigravity"]` in your MCP config.
- **Direct HTTP**: Connect any Streamable HTTP MCP client directly to `http://127.0.0.1:28765/mcp`.

---

## MCP Tools, REST API & Direct CLI

All three operations share 1:1 domain, security, and response parity across MCP (`/mcp`), HTTP REST (`/api/*`), and the CLI (`knowledge-mcp`):

| MCP Tool | HTTP REST Endpoint | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `qdrant-find` | `POST /api/find` | `knowledge-mcp find <query>` | Hybrid dense + BM25 search with Cross-Encoder re-ranking (`rerank=true` default), date/type/file/privacy filters, and line pointers. |
| `knowledge-index-status` | `GET /api/status` | `knowledge-mcp status` | Inspect daemon state, collection point counts, loaded model device/precision (`bfloat16`/`float32`), `config_source`, and errors. |
| `knowledge-index-sync` | `POST /api/sync` | `knowledge-mcp sync` | Trigger an on-demand incremental sync (`--rebuild` or `--force-full-hash` optional). |

### Common CLI Queries & Remote Access

```bash
# Search (stdout: MCP-parity JSON {"result": [...]}; add --text for a compact summary)
knowledge-mcp find "vector indexing architecture" -n 5 -t project,note
knowledge-mcp find "memory bottleneck" --text --no-rerank

# Inspect status or trigger incremental sync
knowledge-mcp status --text
knowledge-mcp sync

# Remote multi-device sharing (Sub PC -> Main host over Mesh VPN or Private LAN)
knowledge-mcp --env-file .env.sub login http://<main-ip>:28765 --label laptop
```

See the **[API & CLI Reference](docs/reference/api-and-cli.md)** for full parameter schemas, error envelopes, exit codes (`0`–`5`), and proxy timeout rules.

---

## Documentation

Browse the **[Documentation Hub](docs/README.md)** or jump directly to the section you need:

### Guides
- **[User & Operations Guide](docs/guides/user-guide.md)** — Cross-platform installation, custom Hugging Face models, daemon & OS user services (`Task Scheduler` / `systemd --user` / `launchd`), and troubleshooting.
- **[Metadata & Configuration Guide](docs/guides/metadata-and-configuration.md)** — Frontmatter, `.meta.yaml` sidecars, `.knowledgeignore`, the 6-section `.knowledge.yaml` schema, and `public`/`private` security filtering.
- **[Remote Access, Firewall & Security Guide](docs/guides/remote-access-and-security.md)** — Multi-device `main`/`sub` setup over Mesh VPN or Private LAN, `.env.remote-*.example` profiles, Windows Firewall & Linux `ufw` rules, Bearer auth, `/dashboard`, and opt-in logging.
- **[Qdrant Status & Diagnostics Guide](docs/guides/qdrant-status-and-diagnostics.md)** — Native Qdrant setup, snapshot backup/restore, status keywords, REST/SQLite diagnostics, and unindexed-file checks.

### Reference
- **[API & CLI Reference](docs/reference/api-and-cli.md)** — Full MCP tool contracts, HTTP REST endpoints, `SearchResult` schema, error codes, CLI flags, exit codes, and async startup/proxy semantics.
- **[Runtime, Precision & Privacy Reference](docs/reference/runtime-and-privacy.md)** — 5-layer resource guardrails, `KNOWLEDGE_INFERENCE_PRECISION` (`auto` / `float32`) cutover rules, reranker fallbacks, `state.sqlite3`/`daemon.log` retention, and legacy upgrade procedures.

### Architecture History & Benchmarks
- **[Architecture Decision Records (ADRs)](docs/history/architecture-decisions.md)** — Concise rationale and trade-offs behind the system's design (ADR-001 through ADR-008).
- **Historical Measurement Records** — [Daemon Architecture & Resource Limits (2026-09-20)](docs/history/2026-09-20-daemon-architecture-and-resource-limits.md) · [FastMCP 4 Migration (2026-09-29)](docs/history/2026-09-29-fastmcp4-migration-results.md) · [Qdrant Hardening Benchmarks (2026-10-01)](docs/history/2026-10-01-qdrant-hardening-results.md) · [Hardening Summary (2026-10-03)](docs/history/2026-10-03-qdrant-daemon-hardening-summary.md) · [BF16 Results & Runbook (2026-10-21)](docs/history/2026-10-21-bf16-inference-results-and-runbook.md).

---

## Contributing & Security

- Contributions are welcome—see [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and offline test guidelines.
- To report a security issue privately, see [SECURITY.md](SECURITY.md).
- Released under the [MIT License](LICENSE).
