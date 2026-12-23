# Obsidian Knowledge MCP

<!-- mcp-name: io.github.GooDongWoo/obsidian-knowledge-mcp -->

[![PyPI Version](https://img.shields.io/pypi/v/obsidian-knowledge-mcp.svg)](https://pypi.org/project/obsidian-knowledge-mcp/)
[![Python Version](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![FastMCP](https://img.shields.io/badge/MCP-FastMCP%204.0.10-orange.svg)](https://github.com/PrefectHQ/fastmcp)
[![Qdrant](https://img.shields.io/badge/Vector%20Store-Qdrant%20Local-red.svg)](https://qdrant.tech/)
[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages-0969da.svg)](https://goodongwoo.github.io/obsidian-knowledge-mcp/)
[![Glama MCP Server](https://glama.ai/mcp/servers/GooDongWoo/obsidian-knowledge-mcp/badges/score.svg)](https://glama.ai/mcp/servers/GooDongWoo/obsidian-knowledge-mcp)

**Obsidian Knowledge MCP** is a **100% local, privacy-preserving RAG and hybrid retrieval MCP server** for Obsidian Vaults—built for high-precision **semantic + BM25 search with Cross-Encoder re-ranking** across Markdown, TXT, and PDF files, **not** a basic Markdown file CRUD wrapper. A single shared HTTP daemon serves **Claude Code**, **Claude Desktop**, **OpenAI Codex**, **Cursor**, **Antigravity**, and direct CLI shells simultaneously without duplicating gigabytes of ML models per client or sending a single byte to third-party cloud APIs.

> **Docs, Directory & AI Context:** Browse the [Documentation Site](https://goodongwoo.github.io/obsidian-knowledge-mcp/), inspect tools & quality score on the [Glama MCP Server listing](https://glama.ai/mcp/servers/GooDongWoo/obsidian-knowledge-mcp), or feed [`llms.txt`](https://goodongwoo.github.io/obsidian-knowledge-mcp/llms.txt) directly to your AI assistant.

---

## Highlights

- **100% On-Device Privacy (No Cloud API Keys)**: PyTorch embeddings, Cross-Encoder re-ranking, and local native Qdrant run entirely on your own hardware. External telemetry is disabled and default SQLite metrics store zero query text, file paths, or document bodies.
- **One Shared Daemon for Multiple AI Agents**: A single background HTTP daemon (`:28765`) serves **Codex**, **Claude Code**, **Claude Desktop**, **Cursor**, **Antigravity**, and direct CLI calls simultaneously via a lightweight stdio proxy (`~15 MB`, zero PyTorch imports)—loading ML models **once** instead of duplicating gigabytes of RAM/VRAM per client.
- **Hybrid Retrieval + Cross-Encoder Re-Ranking**: Combines dense vectors (default `BAAI/bge-m3`), Qdrant native BM25, Reciprocal Rank Fusion (RRF), Cross-Encoder re-ranking (default `BAAI/bge-reranker-v2-m3`), and Markdown-aware chunking with line-level source pointers. Any Hugging Face `sentence-transformers` / `CrossEncoder` model works out of the box with automatic vector dimension detection.
- **MCP, HTTP REST, Direct CLI & Multi-Device Sharing**: Use Streamable HTTP `/mcp`, 1:1 parity `/api/*` JSON endpoints, or direct `knowledge-mcp find|status|sync` commands when MCP isn't available. Optionally share one Main host across laptops (`sub` nodes) over a Mesh VPN (Tailscale/WireGuard) or Private LAN with fail-closed Bearer auth and a built-in `/dashboard`.
- **Declarative Vault Config & Per-User OS Services**: Configure document types, privacy levels (`public`/`private`), code-block/link exclusion, chunking, and BM25 in `.knowledge.yaml`, and register a rootless background service (`Task Scheduler`, `systemd --user`, or `launchd`).

---

## Why Obsidian Knowledge MCP?

| Capability | Basic Obsidian CRUD MCP | Naive Per-Client Stdio RAG MCP | Cloud RAG / Hosted Vector DB | **Obsidian Knowledge MCP** |
| :--- | :--- | :--- | :--- | :--- |
| **Primary Role** | Read/write/move notes & tags | Local search (single agent) | Hosted semantic search | **Dedicated local hybrid RAG & retrieval** |
| **Data Privacy** | Local file access | Local, often relies on cloud embeddings | Notes & queries leave your machine | **100% on-device**, zero telemetry, payload-free metrics |
| **Multi-Agent RAM / VRAM** | Low (no ML models) | Spawns N copies of ML models (OS freezes) | Cloud-billed per token/request | **1 shared daemon** + `~15 MB` stdio proxy + 5-layer guardrails |
| **Retrieval Quality** | Filename / substring / grep | Often dense-only or keyword-only | Vendor-locked models & chunkers | **Dense + BM25 + RRF + Cross-Encoder** + line pointers |
| **Model Flexibility** | N/A | Often hardcoded to 1 model / dim | Tied to provider APIs | **Any Hugging Face model** via `.env` with auto dim detection |
| **Multi-Device & CLI** | Local stdio only | Local single-client stdio only | Requires hosted auth & sync | **Built-in `main`/`sub` remote sharing**, Bearer auth, `/dashboard`, **direct CLI** |

---

## Measured Performance & Resource Benchmarks

All numbers below come from recorded engineering evaluations in [`docs/history/`](docs/history/architecture-decisions.md), including explicit scope conditions and trade-offs:

| Benchmark Area | Baseline | After Optimization | Scope & Notes |
| :--- | :--- | :--- | :--- |
| **3 Concurrent AI Clients RAM/VRAM** | `13.5 GB+` (3 separate model loads) | **`~4.6 GB`** (`~15 MB` per proxy) | [2026-09-20 Architecture Analysis](docs/history/2026-09-20-daemon-architecture-and-resource-limits.md); eliminated WDDM VRAM-paging desktop freezes. |
| **Unchanged Incremental Sync** | `0.325 s` (`40` Qdrant `count` calls) | **`0.043 s` (`~7.5x` faster, `0` calls)** | [2026-10-03 Hardening Summary](docs/history/2026-10-03-qdrant-daemon-hardening-summary.md); `mtime_ns` + size + metadata cache. |
| **Daemon Cold Startup Readiness** | Blocked seconds–minutes on sync | **`< 50 ms`** (`/health` & `tools/list`) | [2026-10-03 Hardening Summary](docs/history/2026-10-03-qdrant-daemon-hardening-summary.md); async lifespan background sync. |
| **FP32 → Auto BF16 (CUDA VRAM & Latency)** | `4.57 GB` steady CUDA / `1,047 ms` warm p95 | **`2.30 GB` (`−49.7%`) / `309 ms` (`−70.5%`)** | [2026-10-21 Synthetic Benchmark](docs/history/2026-10-21-bf16-inference-results-and-runbook.md) (200 docs / 100 queries, 12 GB CUDA GPU, v1 Korean BGE models). *Trade-off:* host process RSS increased `2.10 → 3.38 GiB`. |

---

## Architecture

```mermaid
flowchart LR
    subgraph Clients["Clients & Agents"]
        MCP["AI MCP Clients<br/>(Claude Code · Codex · Cursor · Antigravity)"]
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

### Prerequisites
- **Python 3.11+**
- **Qdrant 1.19.1** native binary ([GitHub Releases](https://github.com/qdrant/qdrant/releases/tag/v1.19.1)) placed on `PATH` or pointed to via `KNOWLEDGE_QDRANT_EXECUTABLE` (or any already-running local Qdrant instance on loopback)
- **Hardware**: NVIDIA CUDA GPU (Windows/Linux) recommended for fast inference; CPU mode fully supported on Windows, Linux, and macOS

### Option A — Install with Your AI Coding Assistant (Fastest)

Paste this prompt into **Claude Code**, **OpenAI Codex**, **Cursor**, or **Antigravity**:

```text
Install and configure obsidian-knowledge-mcp for my local Obsidian Vault at <PATH_TO_YOUR_VAULT>.
Follow https://github.com/GooDongWoo/obsidian-knowledge-mcp (or https://goodongwoo.github.io/obsidian-knowledge-mcp/llms.txt):
1. Check Python 3.11+, whether an NVIDIA CUDA GPU is available, and whether `qdrant` is installed.
2. Create an isolated venv, install the matching PyTorch wheel (CUDA 12.8 or CPU), then install `obsidian-knowledge-mcp`.
3. Create `.env` (in `~/.obsidian-knowledge-mcp/.env` for PyPI installs or the repo root for source installs) with KNOWLEDGE_VAULT_ROOT and KNOWLEDGE_QDRANT_EXECUTABLE (if qdrant is not on PATH).
4. Run `knowledge-mcp index`, start the shared daemon (`knowledge-mcp daemon start`), and verify `knowledge-mcp status --text`.
5. Register `knowledge-mcp serve` in my MCP client configuration.
```

### Option B — Install from PyPI (`pip` / `uv`)

When installed as a package from PyPI without setting `KNOWLEDGE_PROJECT_ROOT`, `obsidian-knowledge-mcp` automatically stores runtime state (`.knowledge/` and optional `.env` / `.knowledge.yaml`) in `~/.obsidian-knowledge-mcp`.

<details open>
<summary><b>Windows (PowerShell)</b></summary>

```powershell
python -m venv "$HOME\.obsidian-knowledge-mcp\.venv"
& "$HOME\.obsidian-knowledge-mcp\.venv\Scripts\Activate.ps1"

# Choose GPU (CUDA 12.8) or CPU-only PyTorch:
python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128
# python -m pip install torch --index-url https://download.pytorch.org/whl/cpu

python -m pip install obsidian-knowledge-mcp
```
</details>

<details>
<summary><b>Linux / macOS (bash)</b></summary>

```bash
python3 -m venv "$HOME/.obsidian-knowledge-mcp/.venv"
source "$HOME/.obsidian-knowledge-mcp/.venv/bin/activate"

# Choose PyTorch wheel for your hardware:
python -m pip install torch --index-url https://download.pytorch.org/whl/cpu   # Linux CPU
# python -m pip install torch==2.11.0+cu128 --index-url https://download.pytorch.org/whl/cu128  # Linux CUDA
# python -m pip install torch                                                  # macOS

python -m pip install obsidian-knowledge-mcp
```
</details>

*(You can also run the proxy or CLI via `uvx --from obsidian-knowledge-mcp knowledge-mcp ...` on CPU/macOS environments.)*

### Option C — Install from Source (`git clone`)

```bash
git clone https://github.com/GooDongWoo/obsidian-knowledge-mcp.git
cd obsidian-knowledge-mcp
python -m venv .venv
# Activate .venv, install CUDA or CPU PyTorch wheel as shown above, then:
python -m pip install -e .
```

### Configure `.env`

Create `.env` in `~/.obsidian-knowledge-mcp/.env` (PyPI install) or your cloned repo root (from `.env.example`):

```dotenv
KNOWLEDGE_VAULT_ROOT="/path/to/your/obsidian-vault"
# KNOWLEDGE_PROJECT_ROOT="/path/to/obsidian-knowledge-mcp"  # Optional for PyPI installs (defaults to ~/.obsidian-knowledge-mcp)
# KNOWLEDGE_QDRANT_EXECUTABLE="/usr/local/bin/qdrant"       # Or C:/Tools/qdrant-1.19.1/qdrant.exe if not on PATH

# Optional: use any Hugging Face sentence-transformers / CrossEncoder models
KNOWLEDGE_DENSE_MODEL="BAAI/bge-m3"
KNOWLEDGE_RERANKER_MODEL="BAAI/bge-reranker-v2-m3"
KNOWLEDGE_COLLECTION="obsidian_knowledge_v1"
```

> [!TIP]
> To customize document types, Markdown code-block/link exclusion, metadata aliases, chunking, or BM25 language settings, copy `.knowledge.yaml.example` to `.knowledge.yaml`. See the [Metadata & Configuration Guide](docs/guides/metadata-and-configuration.md).

### Index & Start the Shared Daemon

```bash
# 1. Build the initial index (subsequent runs are incremental)
knowledge-mcp index

# 2. Start the shared background daemon
knowledge-mcp daemon start
knowledge-mcp status --text

# 3. (Recommended) Register a rootless per-user OS service (default: --on-demand)
knowledge-mcp daemon install
```

*(Without an activated venv, invoke `<venv>/Scripts/knowledge-mcp.exe` on Windows or `<venv>/bin/knowledge-mcp` on Linux/macOS.)*

---

## MCP Client Configuration

Register the lightweight stdio proxy (`knowledge-mcp serve`) with your AI coding tools. Point `command` to your venv's `knowledge-mcp` binary (or `uvx` with `--from obsidian-knowledge-mcp`).

### OpenAI Codex (`~/.codex/config.toml`)
```toml
[mcp_servers.obsidian_knowledge]
command = "/path/to/.venv/bin/knowledge-mcp"
args = ["serve", "--client", "codex"]
env = { KNOWLEDGE_VAULT_ROOT = "/path/to/your/obsidian-vault" }
startup_timeout_sec = 900
```

### Claude Code / Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "obsidian_knowledge": {
      "command": "/path/to/.venv/bin/knowledge-mcp",
      "args": ["serve", "--client", "claude-code"],
      "env": {
        "KNOWLEDGE_VAULT_ROOT": "/path/to/your/obsidian-vault"
      }
    }
  }
}
```

### Cursor, Antigravity & Direct Streamable HTTP
- **Cursor (`.cursor/mcp.json`)**: Use the same `mcpServers` JSON block as Claude above (`args: ["serve", "--client", "cursor"]`).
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

## Frequently Asked Questions (Problems Solved)

### Why does running local Obsidian RAG MCP across multiple AI agents freeze my PC?
Standard stdio MCP servers spawn one independent Python process per client. If you run **Claude Code**, **Codex**, and **Antigravity** at the same time, each client loads its own copy of the embedding and reranker models (`~4.5 GB` × 3 = `13.5 GB+`), exhausting GPU VRAM and causing OS paging freezes. **Obsidian Knowledge MCP** solves this by running **one shared HTTP daemon** (`:28765`) with lightweight `~15 MB` stdio proxies that import zero ML libraries.

### How is this different from basic Obsidian MCP servers?
Most Obsidian MCP servers are **file CRUD wrappers** (create/edit/delete notes, list tags, substring search). **Obsidian Knowledge MCP** is a **read-only semantic & hybrid retrieval engine**: it indexes Markdown, TXT, and PDF files into local Qdrant using dense embeddings + native BM25 + RRF + Cross-Encoder re-ranking and returns line-level source pointers. You can safely run it alongside a note-editing MCP server.

### Does any note content or query ever leave my machine?
No. Embeddings, re-ranking, and Qdrant vector storage run 100% locally with zero third-party cloud API keys. External telemetry is disabled, and default SQLite metrics store only timestamps, latency, result counts, and error codes—never plaintext queries, paths, or note text.

### Can I run it without an NVIDIA GPU or with lighter models?
Yes. CPU inference is fully supported on Windows, Linux, and macOS (`KNOWLEDGE_INFERENCE_PRECISION=auto` automatically selects `float32` on CPU and `bfloat16` on native-BF16 CUDA GPUs). You can swap `BAAI/bge-m3` / `BAAI/bge-reranker-v2-m3` for any smaller Hugging Face `sentence-transformers` and `CrossEncoder` models (such as `BAAI/bge-small-en-v1.5`) via `.env` with automatic vector dimension detection.

### Can I query my desktop's Obsidian index from a laptop?
Yes. Run your desktop as `KNOWLEDGE_NODE_ROLE=main` over Tailscale/WireGuard or a Private LAN with fail-closed Bearer auth, and connect your laptop as `KNOWLEDGE_NODE_ROLE=sub` using `knowledge-mcp login`. Your laptop needs zero local GPU, zero local models, and zero local Qdrant storage.

See the full **[FAQ & Comparisons](docs/faq.md)** for more details.

---

## Documentation

Browse the **[Documentation Site](https://goodongwoo.github.io/obsidian-knowledge-mcp/)**, the **[Documentation Hub](docs/README.md)**, or jump directly to the section you need:

### Guides
- **[User & Operations Guide](docs/guides/user-guide.md)** — PyPI & source installation, custom Hugging Face models, daemon & OS user services (`Task Scheduler` / `systemd --user` / `launchd`), and troubleshooting.
- **[Metadata & Configuration Guide](docs/guides/metadata-and-configuration.md)** — Frontmatter, `.meta.yaml` sidecars, `.knowledgeignore`, the 6-section `.knowledge.yaml` schema, and `public`/`private` security filtering.
- **[Remote Access, Firewall & Security Guide](docs/guides/remote-access-and-security.md)** — Multi-device `main`/`sub` setup over Mesh VPN or Private LAN, `.env.remote-*.example` profiles, Windows Firewall & Linux `ufw` rules, Bearer auth, `/dashboard`, and opt-in logging.
- **[Qdrant Status & Diagnostics Guide](docs/guides/qdrant-status-and-diagnostics.md)** — Native Qdrant setup, snapshot backup/restore, status keywords, REST/SQLite diagnostics, and unindexed-file checks.
- **[FAQ & Comparisons](docs/faq.md)** — Common questions on multi-agent memory usage, CRUD vs RAG MCPs, hardware sizing, and client integrations.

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
