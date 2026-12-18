# Qdrant & Daemon Hardening Summary (2026-10-03)

> [!NOTE]
> **Historical Record:** This summary consolidates Units 0–8 of the October 2026 Qdrant and daemon hardening campaign. Subsequent updates removed Docker Compose completely (2026-10-04), retired FastEmbed/ONNX in favor of a single PyTorch path, externalized Vault rules to `.knowledge.yaml`, and added remote sharing + model-agnostic defaults (`BAAI/bge-m3`). See [Architecture Decisions (ADRs)](architecture-decisions.md) for current design.

---

## 1. Overview & Motivation

This campaign strengthened reliability, search latency, local privacy, and cross-platform (Windows/Linux) compatibility across `obsidian-knowledge-mcp`. Prior to this work, the system relied on WSL2/Docker Qdrant (consuming ~4 GB of WSL virtual memory), blocked daemon startup on synchronous indexing, persisted plaintext search queries in SQLite, and imported Windows-only `msvcrt` unconditionally.

---

## 2. Summary of Units 0–8

### Unit 0: Baseline & Benchmark Harness
- **Commit:** `fd03ff3`
- Established a 147-test baseline and a 20-document synthetic storage benchmark harness.

### Unit 1: Privacy-Hardened SQLite & Rotating Daemon Logs
- **Commit:** `679f557`
- Eliminated plaintext search query, filter, and path storage in `state.sqlite3`; retained only timestamps, latency, result count, rerank status, and stable error codes.
- Added 30-day / 10,000-row query retention, 30-day / 1,000-row index run retention, automatic `VACUUM`, and 1 MiB × 3 in-process rotation for `daemon.log`.

### Unit 2: Async Initial Sync & FastMCP Lifespan Separation
- **Commits:** `412b6c6`, `4af0ce6`
- Moved initial incremental indexing into FastMCP's managed background lifespan so `/health`, `server/discover`, and `tools/list` respond immediately (`< 50 ms`).
- Returned an explicit non-blocking retryable error if `qdrant-find` is called while indexing is active.

### Unit 3: Proxy Fault Guard & Self-Healing
- **Commit:** `8f4e3b5`
- Added shared restart and retry guards for post-health `503` responses and unexpected session disconnects, preventing client hangs across Codex, Claude Code, and Antigravity.

### Unit 4: Unchanged-Sync Stat Caching & Collection Inventory Scroll
- **Commit:** `97410c2`
- Replaced unconditional full-file SHA-256 hashing and per-file Qdrant `count`/`scroll` checks with `mtime_ns` + file size + metadata signature caching paired with a single collection-level inventory scroll.
- **Measured Result:** Unchanged sync dropped from **0.325s to 0.043s (~7.5x faster)** and per-file Qdrant `count` calls dropped from **40 to 0**.

### Unit 5: Default Reranking & Multi-Layer Fallback
- **Commit:** `77e5867`
- Made `rerank=true` the default in `qdrant-find`, added a single CPU CrossEncoder retry on CUDA init failure, and preserved RRF scores/order on reranker failure while reporting `rerank_requested`, `rerank_applied`, and `rerank_error`.

### Unit 6: PyTorch / CUDA Inference Resource Limits
- **Commits:** `2199a97`, `5c707f3`
- Lowered default `LocalSentenceTransformerProvider` batch size to 8, capped CPU threads at 4, and normalized optional PyTorch CUDA allocator fractions (`KNOWLEDGE_CUDA_MEMORY_FRACTION`).

### Unit 7: Native Qdrant Process Manager & Lossless API Replication
- **Commits:** `e02cc0f`, `3f67210`
- Implemented `ensure_qdrant()` native binary startup with isolated owned storage (`.knowledge-native-owner.json`).
- Bypassed an upstream Qdrant snapshot WAL defect ([qdrant#7956](https://github.com/qdrant/qdrant/issues/7956)) using read-only API scroll/upsert to verify 100% lossless replication of 1,607 points.

### Unit 8: Stdlib Cross-Platform Locking & Linux/CI Support
- **Commits:** `8f750be`, `799f327`, `5cf1492`, `24e9191`, `eed4e20`, `443980c`
- Implemented stdlib-only file locking (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) and POSIX daemon signal handling (`start_new_session=True`, `SIGTERM`).
- Added GitHub Actions CI matrix (`.github/workflows/ci.yml`) covering Windows and Ubuntu on Python 3.11 and 3.12.

---

## 3. Quantitative Before / After Summary

| Metric / Area | Before (Baseline) | After (Hardened) | Impact |
| :--- | :--- | :--- | :--- |
| **Unchanged Sync Duration** | 0.325s | 0.043s | **~7.5x faster** |
| **Per-File Qdrant `count` Calls** | 40 | 0 | **Eliminated redundant network I/O** |
| **Query Privacy (`state.sqlite3`)** | Plaintext queries & paths stored | Metrics only (zero plaintext) | **Strict local privacy** |
| **Log / History Retention** | Unbounded growth | 30d / 10k rows; 1 MiB × 3 log rotation | **Bounded disk usage** |
| **Daemon Startup Blocking** | Blocked seconds to minutes on sync | Instant response (`< 50 ms`), async sync | **Eliminated startup timeouts** |
| **Reranking Policy** | Off by default / CUDA-only | Default on (`rerank=true`) + CPU/RRF fallback | **Higher quality & resilience** |
| **Qdrant Runtime** | Docker Compose / WSL2 | Native local binary (Windows/Linux/macOS) | **No WSL2 memory overhead** |
| **Platform Support** | Windows-only (`msvcrt` crash on Linux) | Cross-platform Windows + POSIX | **CI-verified portability** |

---

## 4. Test Gate Verification (2026-10-03)

- **Windows 11 (Python 3.13.5):** `277 passed` (100% pass).
- **Linux WSL Ubuntu (Python 3.12 CPU venv):** `276 passed, 1 skipped` (only the live Docker Compose test skipped).
- **CI Pipeline:** Automated unit test matrix passing on `windows-latest` and `ubuntu-latest`.

---

## 5. Follow-Up Operational Notes

- Native Qdrant is now the sole supported local backend (`KNOWLEDGE_QDRANT_EXECUTABLE` and `KNOWLEDGE_QDRANT_NATIVE_STORAGE`); Docker Compose rollback paths were subsequently retired on 2026-10-04.
- Continue monitoring long-running native Qdrant RSS and incremental sync latency as Vault collections grow to tens of thousands of points.
