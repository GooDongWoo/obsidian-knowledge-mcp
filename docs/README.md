# Obsidian Knowledge MCP

**Obsidian Knowledge MCP** is a **100% local, privacy-preserving RAG and hybrid retrieval Model Context Protocol (MCP) server** for Obsidian Vaults—purpose-built for high-precision **semantic + BM25 search with Cross-Encoder re-ranking** across `.md`, `.txt`, and text-extractable `.pdf` files, **not** a basic Markdown file CRUD wrapper.

A single shared local HTTP daemon (`:28765`) serves **Claude Code**, **Claude Desktop**, **OpenAI Codex**, **Cursor**, **Antigravity**, and direct CLI shells simultaneously through lightweight `~15 MB` stdio proxies—loading PyTorch ML models **once** instead of duplicating gigabytes of RAM/VRAM per client.

- **GitHub Repository:** [GooDongWoo/obsidian-knowledge-mcp](https://github.com/GooDongWoo/obsidian-knowledge-mcp)
- **PyPI Package:** [`obsidian-knowledge-mcp`](https://pypi.org/project/obsidian-knowledge-mcp/)
- **Glama MCP Directory:** [Obsidian Knowledge MCP on Glama](https://glama.ai/mcp/servers/GooDongWoo/obsidian-knowledge-mcp)
- **LLM Context Files:** [`llms.txt`](https://goodongwoo.github.io/obsidian-knowledge-mcp/llms.txt) · [`llms-full.txt`](https://goodongwoo.github.io/obsidian-knowledge-mcp/llms-full.txt)

---

## Core Differentiation

| Capability | Basic Obsidian CRUD MCP | Naive Per-Client Stdio RAG MCP | Cloud RAG / Hosted Vector DB | **Obsidian Knowledge MCP** |
| :--- | :--- | :--- | :--- | :--- |
| **Primary Role** | Create/edit/move notes & tags | Single-agent local search | Hosted semantic search | **Dedicated local hybrid RAG & retrieval** |
| **Data Privacy** | Local file access | Often relies on cloud embeddings | Notes & queries leave your machine | **100% on-device**, zero telemetry, payload-free metrics |
| **Multi-Agent RAM / VRAM** | Low (no ML models) | Spawns N copies of ML models (OS freezes) | Cloud-billed per token/request | **1 shared daemon** + `~15 MB` stdio proxy + 5-layer guardrails |
| **Retrieval Quality** | Filename / substring / grep | Often dense-only or keyword-only | Vendor-locked models & chunkers | **Dense + BM25 + RRF + Cross-Encoder** + line-level pointers |
| **Model Flexibility** | N/A | Often hardcoded to 1 model / dim | Tied to provider APIs | **Any Hugging Face model** via `.env` with auto dimension detection |
| **Multi-Device & CLI** | Local stdio only | Local single-client stdio only | Requires hosted auth & sync | **Built-in `main`/`sub` remote sharing**, Bearer auth, `/dashboard`, **direct CLI** |

---

## Measured Benchmarks (Historical Engineering Records)

| Benchmark Area | Baseline | After Optimization | Scope & Source |
| :--- | :--- | :--- | :--- |
| **3 Concurrent AI Clients RAM/VRAM** | `13.5 GB+` (3 model copies) | **`~4.6 GB`** (`~15 MB` per proxy) | [2026-09-20 Architecture Analysis](history/2026-09-20-daemon-architecture-and-resource-limits.md) |
| **Unchanged Incremental Sync** | `0.325 s` (`40` Qdrant `count` calls) | **`0.043 s` (`~7.5x`, `0` calls)** | [2026-10-03 Hardening Summary](history/2026-10-03-qdrant-daemon-hardening-summary.md) |
| **Daemon Cold Startup Readiness** | Blocked seconds–minutes on sync | **`< 50 ms`** (`/health` & `tools/list`) | [2026-10-03 Hardening Summary](history/2026-10-03-qdrant-daemon-hardening-summary.md) |
| **FP32 → Auto BF16 (CUDA VRAM & Latency)** | `4.57 GB` CUDA / `1,047 ms` p95 | **`2.30 GB` (`−49.7%`) / `309 ms` (`−70.5%`)** | [2026-10-21 Synthetic Benchmark](history/2026-10-21-bf16-inference-results-and-runbook.md) (12 GB CUDA GPU, v1 Korean BGE models; host RSS rose `2.10 → 3.38 GiB`) |

---

## Quick Start

### Install from PyPI (`pip` / `uv`)

```bash
python -m venv ~/.obsidian-knowledge-mcp/.venv
source ~/.obsidian-knowledge-mcp/.venv/bin/activate  # Windows: .venv\Scripts\Activate.ps1

# Choose PyTorch wheel: CUDA 12.8 or CPU
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install obsidian-knowledge-mcp

# Configure ~/.obsidian-knowledge-mcp/.env with KNOWLEDGE_VAULT_ROOT, then:
knowledge-mcp index
knowledge-mcp daemon start
knowledge-mcp status --text
```

### Install with Your AI Coding Assistant

Paste this prompt into **Claude Code**, **OpenAI Codex**, **Cursor**, or **Antigravity**:

```text
Install and configure obsidian-knowledge-mcp for my local Obsidian Vault at <PATH_TO_YOUR_VAULT>.
Use https://goodongwoo.github.io/obsidian-knowledge-mcp/llms.txt as reference:
1. Verify Python 3.11+, check for NVIDIA CUDA GPU vs CPU, and check whether native `qdrant` is installed.
2. Create an isolated venv, install the matching PyTorch wheel, and install `obsidian-knowledge-mcp`.
3. Create `.env` with KNOWLEDGE_VAULT_ROOT and KNOWLEDGE_QDRANT_EXECUTABLE (if needed).
4. Run `knowledge-mcp index`, start `knowledge-mcp daemon start`, and verify `knowledge-mcp status --text`.
5. Register `knowledge-mcp serve` in my MCP client configuration.
```

---

## Documentation Hub — Where Should I Start?

| If you want to... | Read |
| :--- | :--- |
| Compare with CRUD MCPs, check hardware sizing, or browse common Q&As | [FAQ & Comparisons](faq.md) |
| Install, index, run the background daemon, and customize models | [User & Operations Guide](guides/user-guide.md) |
| Customize `.knowledge.yaml`, frontmatter, chunking, and privacy filters | [Metadata & Configuration Guide](guides/metadata-and-configuration.md) |
| Share one Main host across multiple devices over Mesh VPN or LAN | [Remote Access, Firewall & Security Guide](guides/remote-access-and-security.md) |
| Inspect Qdrant collections, run snapshots, or debug unindexed files | [Qdrant Status & Diagnostics Guide](guides/qdrant-status-and-diagnostics.md) |
| Integrate MCP tools, HTTP REST endpoints, or CLI flags/exit codes | [API & CLI Reference](reference/api-and-cli.md) |
| Tune CPU/GPU resource limits, BF16 precision, or log retention | [Runtime, Precision & Privacy Reference](reference/runtime-and-privacy.md) |
| Understand *why* the architecture works the way it does | [Architecture Decision Records (ADRs)](history/architecture-decisions.md) |

---

## 1. Guides (`docs/guides/`)

- **[User & Operations Guide](guides/user-guide.md)**: Full cross-platform manual (Windows PowerShell + Linux/macOS bash) covering PyPI & source installation, custom Hugging Face models, initial & incremental indexing, daemon lifecycle, per-user OS services (`Task Scheduler` / `systemd --user` / `launchd`), CLI usage, and troubleshooting.
- **[Metadata & Configuration Guide](guides/metadata-and-configuration.md)**: YAML frontmatter, `.meta.yaml` sidecars for `.txt`/`.pdf`, `.knowledgeignore`, the 6-section `.knowledge.yaml` schema, fail-fast validation, and `public`/`private` security filtering.
- **[Remote Access, Firewall & Security Guide](guides/remote-access-and-security.md)**: Multi-device `main`/`sub` deployment over Mesh VPN (WireGuard/Tailscale/ZeroTier) or Private LAN, `.env.remote-*.example` profiles, Windows Firewall & Linux `ufw` rules, fail-closed Bearer auth, built-in `/dashboard`, and opt-in redacted logging.
- **[Qdrant Status & Diagnostics Guide](guides/qdrant-status-and-diagnostics.md)**: Native Qdrant setup and snapshot backup/restore, status & error codes (`completed`, `partial`, `parse_failed`), Qdrant REST APIs, `state.sqlite3` schema, and unindexed-file diagnostic scripts.
- **[FAQ & Comparisons](faq.md)**: Direct answers to common questions on multi-agent VRAM usage, CRUD vs RAG MCP differences, PyPI runtime paths, CPU/GPU sizing, and multi-device sharing.

---

## 2. Reference (`docs/reference/`)

- **[API & CLI Reference](reference/api-and-cli.md)**: Full MCP tool schemas (`qdrant-find`, `knowledge-index-status`, `knowledge-index-sync`), parity HTTP REST API (`/api/find`, `/api/status`, `/api/sync`, `/health`), stable error envelopes, `SearchResult` schema, CLI flags, exit codes (`0`–`5`), and proxy timeout/cancellation behavior.
- **[Runtime, Precision & Privacy Reference](reference/runtime-and-privacy.md)**: Resource guardrails (CPU threads, batch sizes, CUDA allocator budget, upsert batching, file size ceiling), `KNOWLEDGE_INFERENCE_PRECISION` (`auto` / `float32`) cutover rules, reranker fallback semantics, `state.sqlite3`/`daemon.log` retention, and legacy upgrade procedures.

---

## 3. Architecture History & Benchmarks (`docs/history/`)

- **[Architecture Decision Records (ADRs)](history/architecture-decisions.md)**: Concise summaries (ADR-001 through ADR-008) of every major architectural decision, context, and trade-off.
- **[2026-09-20 — Daemon Architecture & Resource Limits](history/2026-09-20-daemon-architecture-and-resource-limits.md)**: Root-cause analysis of multi-client RAM/VRAM contention and the single shared daemon architecture.
- **[2026-09-29 — FastMCP 4 & MCP Protocol Migration](history/2026-09-29-fastmcp4-migration-results.md)**: Migration from legacy HTTP+SSE to Streamable HTTP (`/mcp`) and MCP `2026-07-28` era mirroring.
- **[2026-10-01 — Qdrant & Daemon Hardening Measurements](history/2026-10-01-qdrant-hardening-results.md)**: Empirical CUDA batch-size measurements (batch 8 vs 32), unchanged sync optimization, native Qdrant benchmarks, and cross-platform locking.
- **[2026-10-03 — Qdrant & Daemon Hardening Summary](history/2026-10-03-qdrant-daemon-hardening-summary.md)**: End-to-end summary of the hardening milestones across privacy, responsiveness, and Linux compatibility.
- **[2026-10-21 — BF16 Inference Results & Cutover Runbook](history/2026-10-21-bf16-inference-results-and-runbook.md)**: Historical synthetic BF16 vs FP32 benchmark results, memory/latency trade-offs, and safe collection cutover/rollback procedures.
