# Runtime, Precision & Privacy Reference

This reference documents resource guardrails, PyTorch inference precision policies, reranker fallback semantics, local privacy/retention defaults, and legacy upgrade procedures.

Back to [Documentation Hub](../README.md) | [GitHub README](https://github.com/GooDongWoo/obsidian-knowledge-mcp#readme)

---

## 1. Resource Guardrails

All heavy ML inference runs inside a single shared PyTorch daemon with 5 layers of built-in resource protection:

| Layer | Setting / Mechanism | Default | Behavior |
| :--- | :--- | :--- | :--- |
| **CPU Thread Clamping** | `KNOWLEDGE_CPU_THREADS` | `4` | Positive integer, clamped to host logical CPU count via `torch.set_num_threads`. Controls inference parallelism (CPU utilization can still burst during I/O/tokenization). |
| **Batched & Serialized Inference** | `KNOWLEDGE_EMBEDDING_BATCH_SIZE`<br>`KNOWLEDGE_RERANKER_BATCH_SIZE` | `8` / `8` | Valid range `1..256`. Native PyTorch inference is serialized via `_MODEL_INFERENCE_LOCK` so concurrent requests never stack VRAM spikes. |
| **Optional CUDA Allocator Budget** | `KNOWLEDGE_CUDA_MEMORY_FRACTION` | *(unset)* | Optional float in `(0, 1]`. Configures `torch.cuda.set_per_process_memory_fraction` before model loading. Covers PyTorch allocator-managed memory only—not CUDA context or other processes. |
| **Chunked Qdrant Upserts** | Built-in batching | `64` points | Bounds memory and HTTP payload size per Qdrant upsert request. |
| **File Size Ceiling** | `discovery.max_file_size_mb` (`.knowledge.yaml`) | `30` MB | Files above the limit are skipped before parsing and reported as `skipped_large_file`. |

> [!TIP]
> Changing CPU threads, batch sizes, or the CUDA allocator fraction preserves model precision, tokenization, and vector normalization and **does not require reindexing**. Stop and restart the daemon (`knowledge-mcp daemon stop` then `start`) to apply process-level resource settings.

Batch size `8` was chosen from isolated cached-model CUDA measurements comparing batch `32`, `8`, and `4`: compared with batch `32`, batch `8` reduced embedding peak allocated VRAM by ~273 MiB and reranker peak allocated VRAM by ~286 MiB at nearly identical latency; see the [2026-10-01 measurement record](../history/2026-10-01-qdrant-hardening-results.md).

---

## 2. Device-Aware Inference Precision (`KNOWLEDGE_INFERENCE_PRECISION`)

A single policy controls both the PyTorch embedding model and the Cross-Encoder reranker:

| Policy | CUDA (Native BF16 Verified) | CUDA (No Native BF16) | CPU |
| :--- | :--- | :--- | :--- |
| `auto` *(default)* | `bfloat16` | Embedding fails fast (use `float32`); reranker retries on CPU `float32` | `float32` |
| `float32` | `float32` | `float32` | `float32` |

### Key Rules
- **Index identity**: Effective embedding dtype (`bfloat16` vs `float32`) is included in the indexing generation fingerprint. Changing effective dtype triggers a full reindex on the next sync.
- **Safe cutover**: Preserve your existing collection and manifest by pointing `KNOWLEDGE_COLLECTION` to a new versioned collection name when switching precision. Pre-index offline with `knowledge-mcp index`, let it exit, then start the daemon.
- **No hot reload**: `knowledge-mcp daemon start` on an already-running daemon does not reload `.env`. Always stop and restart the daemon after changing `KNOWLEDGE_INFERENCE_PRECISION`.
- **Scope**: This policy controls PyTorch model weights/activations only; it does not alter BM25, Qdrant vector storage dtype, or guarantee BF16 for every individual kernel.
- **Benchmark context**: See [2026-10-21 BF16 Inference Results & Cutover Runbook](../history/2026-10-21-bf16-inference-results-and-runbook.md) for historical synthetic measurements (steady CUDA allocation −49.7%, warm E2E p95 −70.5%, host RSS 2.10 → 3.38 GiB).

---

## 3. Reranker Lifecycle & Fallback Semantics

- Search requests default to `rerank=true`. Passing `rerank=false` preserves RRF ranking and **never loads the reranker model**. Empty candidate lists also skip loading the reranker.
- **Device selection**: On first load, `LocalReranker` prefers CUDA (using the resolved precision policy). If CUDA is unavailable (`reranker_cuda_unavailable`) or CUDA initialization fails (`reranker_cuda_init_failed`), it retries once on CPU in `float32`. Successful CPU reranking still reports `rerank_applied=true`.
- **Failure fallback**: If initialization, inference, or score validation fails, search degrades gracefully and returns the original RRF order/scores with `rerank_requested=true`, `rerank_applied=false`, and `rerank_error` set to:
  - `reranker_init_failed` (cached for the daemon lifetime; restart the daemon to retry loading)
  - `reranker_inference_failed` (transient; subsequent queries can recover)
  - `reranker_invalid_scores` (non-finite or mismatched score count; transient)
- **Live status reporting**: `knowledge-index-status` / `GET /api/status` exposes `reranker.device`, `reranker.loaded`, `reranker.last_fallback`, `reranker.precision_policy`, and `reranker.effective_dtype` without loading models or querying Qdrant.

---

## 4. Local Privacy & Retention Defaults

### 4.1 `state.sqlite3` (Payload-Free Metrics)
- Stores query timestamps, latency, result count, requested/applied reranking flags, and stable failure codes.
- **Never stores** raw search text, filters, client names, result IDs, file paths, or excerpts.
- **Retention caps** (enforced at startup, writes, and status reads; invalid/zero values fall back to defaults):
  - Query metrics: 30 days / 10,000 rows (`KNOWLEDGE_QUERY_RETENTION_DAYS`, `KNOWLEDGE_QUERY_MAX_ROWS`)
  - Historical index runs: 30 days / 1,000 rows (`KNOWLEDGE_INDEX_RETENTION_DAYS`, `KNOWLEDGE_INDEX_MAX_ROWS`), always retaining the newest run per collection
  - File manifests remain durable and grow proportionally with your Vault.

### 4.2 `daemon.log` (Privacy-Preserving Metadata by Default; Opt-In Verbose Mode)
- Rotates in-process at `1 MiB` keeping `3` numbered backups (`KNOWLEDGE_DAEMON_LOG_MAX_BYTES`, `KNOWLEDGE_DAEMON_LOG_BACKUP_COUNT`).
- **Default mode (`KNOWLEDGE_DAEMON_LOG_VERBOSE=false`)**: Persisted records contain timestamp, severity, and stable event codes (`runtime_message`, `runtime_stdout`, `runtime_stderr`, `daemon_starting`, `daemon_bind_waiting`, `daemon_failed`, `daemon_idle_shutdown`). On `WARNING+` records and lifecycle events, safe sanitized metadata (`logger`, `loc`, `exc`, `errno` when available) is appended—never raw queries, document content, filesystem paths, arbitrary message bodies, or tracebacks.
- **Opt-in verbose mode (`KNOWLEDGE_DAEMON_LOG_VERBOSE=true`)**: Can be set in `.env` or toggled live in `/dashboard` (`Daemon Verbose Log (daemon.log)`, persisted atomically in `.knowledge/runtime-settings.json`). Writes secret-redacted runtime log messages, tracebacks, and line-buffered `stdout`/`stderr` directly into `.knowledge/daemon.log`.
- **Role boundary with `error-trace.log`**: `daemon.log` captures process-wide lifecycle, Uvicorn/FastMCP server binding, third-party library logs, and `stdout`/`stderr` streams, whereas `error-trace.log` records structured per-operation application tracebacks (`operation`, `client_label`, `path`).
- Foreground `daemon run` still prints console diagnostics.

### 4.3 Opt-In Diagnostic Logging (Disabled by Default)
- Disabled by default (`KNOWLEDGE_QUERY_LOG_ENABLED=false`, `KNOWLEDGE_ERROR_TRACE_LOG_ENABLED=false`, `KNOWLEDGE_DAEMON_LOG_VERBOSE=false`).
- Can be toggled persistently at runtime from `/dashboard` (via `.knowledge/runtime-settings.json`) or configured via `.env`. Query logs and per-operation tracebacks write secret-redacted entries to `.knowledge/query.jsonl` and `.knowledge/error-trace.log` with size rotation, while `Daemon Verbose Log` expands `.knowledge/daemon.log` with secret-redacted runtime logs, tracebacks, and `stdout`/`stderr`. The `/dashboard` `Recent Logs` viewer exposes `Query Log`, `Error Trace Log`, and `Daemon Log` tabs. See [Remote Access, Firewall & Security Guide](../guides/remote-access-and-security.md).

---

## 5. Legacy Upgrade Procedures

### 5.1 One-Time Pre-Privacy SQLite Migration
When initializing a legacy database created before payload-free metrics were introduced:
1. Startup creates a consistent one-time backup at `<runtime_dir>/state.pre-privacy.sqlite3`.
2. Migrates metrics, drops plaintext query/result data, scrubs legacy exception text, and runs `VACUUM`.
3. The backup file is **never** automatically deleted or overwritten because it retains legacy data. After verifying `knowledge-mcp status`, delete `state.pre-privacy.sqlite3` manually when recovery is no longer needed.
4. To restore: stop all daemons/indexers, copy the current DB aside, copy `state.pre-privacy.sqlite3` back to `state.sqlite3`, and launch the previous checkout.

### 5.2 Backfilling `embedding_text` in Pre-v2 Collections
When upgrading an older Qdrant collection that lacks the `embedding_text` payload field without re-embedding vectors:

1. Ensure Qdrant is running and use the exact same Vault, collection, embedding model, and effective dtype.
2. Run a read-only check and verify `blocked_sources == 0`:
   ```bash
   knowledge-mcp backfill-embedding-text --client codex
   ```
3. Stop the MCP daemon and pause any direct writers to the collection.
4. Apply payload-only writes and re-verify:
   ```bash
   knowledge-mcp backfill-embedding-text --client codex --apply
   knowledge-mcp backfill-embedding-text --client codex
   ```

`checked_points` reports the expected manifest point count, `missing_points` counts points lacking `embedding_text`, and `updated_points` counts writes confirmed by read-back. Exit code `0` means complete; exit code `1` means validation was blocked or a write failed. Vectors, point IDs, and manifests are preserved untouched.
