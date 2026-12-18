# Qdrant & MCP Daemon Hardening Verification Record

- **Dates:** 2026-10-01 to 2026-10-03
- **Historical Branch:** `codex/qdrant-hardening` (base commit `3a5846c`, fast-forward merged to `main`)

> [!NOTE]
> **Historical Record:** Measurements below reflect the 2026-10-01 through 2026-10-03 hardening campaign (Units 0–8), performed on a consumer 12 GB CUDA GPU using the original Korean BGE v1 models (`dragonkue/BGE-m3-ko` / `dragonkue/bge-reranker-v2-m3-ko`). Docker Compose and FastEmbed/ONNX references reflect states prior to their subsequent retirement; see [Architecture Decisions (ADRs)](architecture-decisions.md) for current architecture.

---

## 1. Baseline Measurements (2026-10-01)

- Test environment: FastMCP `4.0.10` / MCP `2.2.0` / Python `3.13.5` on Windows 11 with a consumer 12 GB CUDA GPU (`12,282 MiB` VRAM).
- Full baseline suite: **`147 passed, 1 failed` in 292.00s** (the single failure was a Windows Docker bind-mount `Permission denied` error deleting a temporary Qdrant collection; re-running the two parameterized cases passed `2 passed` in 17.67s).
- Live Qdrant v1.19.1 baseline: `5,290 points`, `status=green`, daemon `/health` HTTP `200`.
- Snapshot resource observation (shared host metrics—not attributed solely to this project): WSL working set ~1,231 MB, daemon working set ~356 MB, total system GPU usage 8,627 MiB / 12,282 MiB.
- Single live HTTP call observation (non-statistical spot check): discovery `0.664s`, `tools/list` `0.003s`, `rerank=false` search `0.169s`, `rerank=true` search `0.830s` (8 results each).

---

## 2. Synthetic Storage Comparison: Docker vs Windows Native Qdrant

Measured with deterministic 1024-dim synthetic vectors and 20 synthetic documents (excluding ML inference cost; isolated test collection):

| Backend | Initial Index | Unchanged Sync | `count` Calls | `scroll` Calls | Points |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Historical Docker Qdrant | 30.888s | 0.325s | 40 | 41 | 20 |
| Windows Native Qdrant | 25.752s | 0.343s | 40 | 41 | 20 |

- Both environments achieved `added=20`, then `unchanged=20`, `failed=0`, 8 search results.
- Official Windows binary `qdrant-x86_64-pc-windows-msvc.zip` (v1.19.1) matched SHA-256 `9b6f69bd85f6abed4bc13f943099f55c6ffd55f5dd90388635320d8fbb569eb0`.
- When Windows `LongPathsEnabled=0`, placing native storage under a deep workspace path triggered Gridstore long-path failures; using a short directory under the user's home folder succeeded for collection creation, all 7 payload indexes, and multilingual BM25.

---

## 3. Unit-by-Unit Implementation & Verification

### Unit 1 — Local Privacy & Bounded Retention
- Removed plaintext queries, filters, client names, and file paths from `state.sqlite3`, keeping only timestamps, latency, result count, requested/applied reranking, and stable error codes. Added one-time consistent backup (`state.pre-privacy.sqlite3`) and `VACUUM` migration for legacy databases.
- Enforced default retention: 30 days / 10,000 rows for query metrics; 30 days / 1,000 rows for index run history (always preserving the newest status per collection and durable manifests). Added 1 MiB × 3 in-process rotation with fixed event codes for `daemon.log`.
- Focused suite: **`80 passed`**.

### PyTorch / CUDA Batch Size Baseline (Synthetic)
Measured in isolated processes (40 synthetic documents, 4 CPU threads, `KNOWLEDGE_CUDA_MEMORY_FRACTION=0.24`, 1 warmup call, cached models loaded one at a time):

| Model (Historical v1) | Batch | Elapsed | CUDA Peak Allocated | Peak Reserved | Post-Inference RSS |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `BGE-m3-ko` | 32 | 0.3844s | 2,550.57 MiB | 2,782 MiB | 1,497 MiB |
| `BGE-m3-ko` | 8 | 0.3937s | 2,277.54 MiB | 2,356 MiB | 1,500 MiB |
| `BGE-m3-ko` | 4 | 0.4234s | 2,229.11 MiB | 2,262 MiB | 1,500 MiB |
| `bge-reranker-v2-m3-ko` | 32 | 0.3874s | 2,556.08 MiB | 2,784 MiB | 1,400 MiB |
| `bge-reranker-v2-m3-ko` | 8 | 0.3849s | 2,270.36 MiB | 2,316 MiB | 1,402 MiB |
| `bge-reranker-v2-m3-ko` | 4 | 0.4139s | 2,224.09 MiB | 2,260 MiB | 1,403 MiB |

- Compared with batch 32, batch 8 reduced peak allocated CUDA memory by **~273 MiB** (embedding) and **~286 MiB** (reranker) at nearly identical elapsed time, with max absolute embedding diff `8.95e-7` and reranker score diff `2.02e-9`. Idle RSS after model load was ~1,114 MiB per process.

### Unit 2 — Async Initial Sync & FastMCP Lifespan Separation
- Opened HTTP/MCP routes first while delegating Qdrant setup, model loading, initial sync, warmup, and teardown to FastMCP's lifespan. Exposed `starting` / `indexing` / `ready` / `error`, progress counters, and last results while keeping `discovery`, `tools/list`, and `status` responsive during indexing.
- Moved disk/SQLite/model work off the event loop and drained in-flight native operations before releasing locks/clients on cancellation.
- Focused suite: **`90 passed`** (plus **`24 passed`** verifying duplicate-model-load and early-cancel-cleanup fixes).

### Unit 3 — Proxy Discovery & List Connection Guard (2026-10-02)
- Shared a single daemon restart guard across `tools/list`, `discovery`, and `tools/call`; detected post-health `503` failures per request and refused to mask connection failures as empty tool lists.
- Focused proxy/wire suite: **`40 passed`** (final proxy: **`22 passed`**, modern/legacy fault→recovery on one stdio session: **`2 passed`**).
- Documented SDK 2.2.0 edge case: if a brand-new `auto` connection starts at the exact instant the daemon disconnects, SDK stream handling may convert the discovery recovery error into a legacy `initialize` protocol error; standard CLI startup checks/starts the daemon before attaching the proxy.

### Unit 4 — Unchanged Sync Optimization (2026-10-02)
Measured on the same 20 synthetic documents and deterministic vectors as the baseline:

| Backend | Unchanged Sync (Before → After) | `count` Calls | `scroll` Calls |
| :--- | ---: | ---: | ---: |
| Historical Docker | 0.325s → **0.047s** | 40 → **0** | 41 → **1** |
| Windows Native | 0.343s → **0.043s** | 40 → **0** | 41 → **1** |

- Both maintained `unchanged=20`, `failed=0`, `points=20`, 8 search results, and 1 `collection_exists` + 1 `get_collection` call. External edits preserving both size and `mtime_ns` require `--force-full-hash`.
- Focused gate: **`110 passed`** (plus `1 passed` on Docker delete retry and `7 passed` on integer-ID/recovery regressions).

### Unit 5 — Default Reranking & Multi-Layer Fallback
- Promoted `rerank=true` as the default across search and MCP schema; added single CPU CrossEncoder retry on CUDA init failure and RRF fallback on init/inference/score-validation failure, exposing `rerank_requested`, `rerank_applied`, and `rerank_error`.
- Focused suite: **`104 passed`**.

### Unit 6 — Provider Resource Controls Verification
Measured in a separate process using `LocalSentenceTransformerProvider` (CUDA, batch 8, 4 PyTorch threads, allocator fraction `0.24`, 40 synthetic documents):

| Phase | Elapsed | RSS | CUDA Peak Allocated |
| :--- | ---: | ---: | ---: |
| Model load | 18.907s | 1,139.97 MiB | 2,165.94 MiB |
| Idle | 0.200s | 1,139.99 MiB | 2,165.94 MiB |
| Query embedding | 0.204s | 1,564.73 MiB | 2,175.24 MiB |
| Document embedding (40 docs) | 0.417s | 1,568.67 MiB | 2,277.54 MiB |

- Focused resource/embedding/search gate: **`71 passed`**. Also fixed integer `1` allocator fraction normalization to `float` (`RED 2 → GREEN 20`).

### Unit 7 — Native Qdrant Process Launcher & Migration Rehearsal (2026-10-03)
- Implemented health-first native Qdrant launch with explicit storage ownership (`.knowledge-native-owner.json`) isolated from historical Docker storage.
- Captured a collection snapshot (`1,015,198,208` bytes, SHA-256 `cb3f4c537ea69a8e3453767efa9a264b55e9e24ece82cc60dfae4a58bfe9a6a6`) and consistent read-only SQLite backup under `index_lock`.
- **Snapshot Restore Failure Observed:** Native v1.19.1 rejected the snapshot because `0/wal/first-index` contained 18 NUL bytes (matching upstream [qdrant#7956](https://github.com/qdrant/qdrant/issues/7956)).
- **Verified API Scroll/Upsert Fallback:** Exported and imported all `1,607` points into a clean native storage directory with exact parity on IDs, generations, payloads, dense/sparse vectors (`0.0` max absolute dense error), collection config, and all 7 payload indexes. Three live CUDA test queries matched top-20 dense/BM25 and top-8 reranked order identically (`rerank_applied=true`).
- Replicated native Qdrant restart: `5.074s`, RSS ~174 MiB ready / ~205 MiB post-search.
- 20-document lifecycle rehearsal: Docker vs Native initial (`29.621s` vs `23.898s`), unchanged (`0.035s` vs `0.031s`), mixed add/change/delete (`1.901s` vs `1.818s`), all `failed=0`.
- Focused gate: **`74 passed`**. Local rehearsal backups remained in an untracked local directory outside the repository.

### Unit 8 — Cross-Platform Locking & Linux/CI Compatibility (2026-10-03)
- Replaced unconditional `msvcrt` imports in `state.py` with stdlib platform branching (`msvcrt.locking` on Windows, `fcntl.flock(LOCK_EX | LOCK_NB)` on POSIX).
- Normalized POSIX daemon lifecycle (`start_new_session=True`, `SIGTERM`) alongside Windows process-group handling.
- Added GitHub Actions CI matrix (`.github/workflows/ci.yml`) across `windows-latest` and `ubuntu-latest` for Python 3.11 and 3.12.

---

## 4. Final Campaign Verification Results

All units (0–8) completed and fast-forward merged to `main`:
- **Windows (Python 3.13.5, pytest 9.1.1):** **`277 passed`** (0 failed).
- **Linux WSL (Python 3.12 CPU venv):** **`276 passed, 1 skipped`** (the 1 skip was the live Docker Compose test).
- **Unchanged Sync Speedup:** `0.325s` (40 Qdrant `count` calls) → `0.043s` (0 per-file `count` calls), ~7.5x faster.
- **Privacy & Stability:** Zero plaintext query persistence in `state.sqlite3`, bounded 30-day / 10,000-row retention, and non-blocking async startup indexing.
