# Engineering Session Record: Root-Cause Analysis of RAM/VRAM Spikes & Single-Daemon Resource Guardrails

- **Date:** 2026-09-20
- **Project:** `obsidian-knowledge-mcp`
- **Related Commit:** [`3ab2c77`](https://github.com/GooDongWoo/obsidian-knowledge-mcp/commit/3ab2c77) (`feat: implement single SSE daemon, stdio proxy, and resource limits`)

> [!NOTE]
> **Historical Record:** This document preserves the original 2026-09-20 engineering analysis and measurements. Several components described here have since been superseded: the `/sse` transport on port `8765` moved to FastMCP 4 Streamable HTTP `/mcp` on port `28765`, Docker Qdrant was replaced by local native Qdrant, `--standalone` mode and FastEmbed/ONNX were retired in favor of a single PyTorch path, and default models moved to `BAAI/bge-m3` / `BAAI/bge-reranker-v2-m3`. See [Architecture Decisions (ADRs)](architecture-decisions.md) for current architecture.

---

## 1. Background & Observed Symptoms

- **Reported Symptom:** Shortly after adding several notes to an Obsidian Vault, host RAM consumption spiked sharply and the Windows desktop froze temporarily.
- **Test Environment (at the time):**
  - OS: Windows 11
  - GPU: Consumer 12 GB CUDA GPU
  - RAM: 32 GB
  - Python: 3.13 (PyTorch `2.11.0+cu128`, historical ONNX Runtime GPU `1.26.0`)
  - Backend (at the time): Docker Desktop (WSL2, Qdrant v1.19.1)
  - MCP Clients: Multiple concurrent agents (Codex, Claude Code, Antigravity)

---

## 2. Root-Cause Analysis

Investigating the codebase and OS resource behavior revealed five compounding causes:

### 1. Duplicate Stdio MCP Processes & Multiplied Model Loading
- Under the standard MCP `stdio` model, each client (Codex, Claude Code, Antigravity) spawned its own independent `python.exe (knowledge-mcp)` subprocess.
- Each process loaded two large embedding models (`intfloat/multilingual-e5-large` ~2.2 GB and `dragonkue/BGE-m3-ko` ~2.2 GB), consuming **4.5 GB+ of RAM/VRAM per client process**.
- Running 3 clients simultaneously consumed **13.5 GB+** across Python workers alone.

### 2. VRAM Exhaustion & Windows Shared GPU Memory Paging (Desktop Freezes)
- Running large embedding batches while multiple model copies resided in memory exceeded the 12 GB VRAM limit of a consumer 12 GB GPU.
- Windows Display Driver Model (WDDM) paged overflow VRAM over PCIe into system RAM, saturating PCIe bandwidth and causing Desktop Window Manager (`dwm.exe`) stalls and mouse/keyboard lockups.

### 3. Uncapped CPU Thread Saturation
- Without a `torch.set_num_threads` ceiling, tokenization and inference grabbed 100% of all logical CPU cores (16–24 threads).

### 4. Unbounded Embedding Batches & Monolithic Qdrant Upserts
- **Historical FastEmbed path:** Used a default batch size of **256**, allocating large intermediate tensors.
- **Qdrant Upsert:** Sent every chunk of a document (text, 1024-dim dense vectors, BM25 text) in a **single unchunked HTTP request**, causing sharp WSL2 (`vmmemWSL`) memory expansion.

### 5. Missing File Size Ceiling
- Neither `discover_sources()` nor `parse_source()` enforced a file size ceiling, allowing multi-hundred-MB files to be loaded directly into memory.

---

## 3. Architecture Redesign & 5-Layer Guardrails

To solve these bottlenecks permanently, the server was refactored into a **single shared HTTP daemon + lightweight stdio proxy** with five resource guardrails:

```text
[ Before: Per-client Python process & duplicate model loading (13.5 GB+) ]
Codex --------> Python Process A (E5 2.2 GB + BGE 2.2 GB)
Claude Code --> Python Process B (E5 2.2 GB + BGE 2.2 GB)
Antigravity --> Python Process C (E5 2.2 GB + BGE 2.2 GB)

[ After (2026-09-20): Single background daemon + lightweight proxy (~4.6 GB fixed) ]
Codex --------> Stdio Proxy A (~15 MB) --\
Claude Code --> Stdio Proxy B (~15 MB) ----+--> [ Single HTTP Daemon (historical port 8765) ]
Antigravity --> Stdio Proxy C (~15 MB) --/       (1 shared copy of models: ~4.5 GB)
                                                       |
                                                       v
                                            Local Qdrant (historical 4G Docker limit)
```

---

## 4. Summary of Changes Made (2026-09-20)

### Daemon & Proxy Components

| File | Change | Key Details |
| :--- | :--- | :--- |
| `src/knowledge_mcp/daemon.py` | **[NEW]** | Single background FastMCP server (initially `transport="sse"`, port `8765`) managing daemon lifecycle (`run_daemon`, `start_daemon_process`, `stop_daemon_process`, `is_daemon_running`, `get_daemon_pid`), startup sync, `/health`, `daemon.pid`, and the `qdrant-find`, `knowledge-index-status`, and `knowledge-index-sync` tools. |
| `src/knowledge_mcp/proxy.py` | **[NEW]** | Lightweight stdio proxy (~15 MB RSS at the time) that avoided importing ML libraries (`torch`, etc.) and relayed JSON-RPC over HTTP to the shared daemon. |
| `src/knowledge_mcp/cli.py` | **[MODIFY]** | Added `knowledge-mcp daemon {start\|stop\|status\|run}` and switched `knowledge-mcp serve` to auto-start the daemon and attach via stdio proxy (with a historical `--standalone` flag later removed on 2026-10-08). |

### Resource Guardrails

| File | Change | Key Details |
| :--- | :--- | :--- |
| `src/knowledge_mcp/embeddings.py` | **[MODIFY]** | Reduced inference batch size from 256 to 32 (later tuned to 8 on 2026-10-01) and capped PyTorch CPU threads via `torch.set_num_threads(min(4, os.cpu_count() or 4))`. |
| `src/knowledge_mcp/qdrant_store.py` | **[MODIFY]** | Chunked `replace_generation()` upserts into batches of 64 points. |
| `src/knowledge_mcp/documents.py` | **[MODIFY]** | Added a 30 MB file size ceiling (`MAX_FILE_SIZE_BYTES`, later externalized to `.knowledge.yaml` as `discovery.max_file_size_mb`), skipping oversized files as `skipped_large_file`. |
| `src/knowledge_mcp/indexer.py` | **[MODIFY]** | Counted `skipped_large_file` cleanly under `summary.skipped`. |
| `docker-compose.yml` *(retired 2026-10-04)* | **[MODIFY]** | Set `deploy.resources.limits.memory: 4G` on the historical Qdrant container. |

---

## 5. Verification & Results

1. **Automated Test Suite:**
   - Added `tests/test_daemon.py`, `tests/test_proxy.py` (verifying lazy ML import isolation), and `tests/test_resource_limits.py` (30 MB skip, 64-point chunked upsert, PyTorch thread cap).
   - Full suite result at the time: **113 passed (100% pass)**.
2. **Resource Impact:**
   - **Multi-Client RAM (3 clients):** Reduced from **13.5 GB+ to ~4.6 GB**.
   - **Client Attachment Latency:** Eliminated per-client startup indexing delays.
   - **OS Stability:** Eliminated 100% CPU lockups and VRAM-paging desktop freezes when adding new notes.

---

## 6. Current Operational Commands

For current cross-platform daemon commands (port `28765`, per-user OS services, direct CLI `find`/`status`/`sync`, and native Qdrant), see the [User & Operations Guide](../guides/user-guide.md).
