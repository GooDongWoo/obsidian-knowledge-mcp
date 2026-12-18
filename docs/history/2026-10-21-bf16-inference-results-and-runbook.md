# BF16 Inference Validation Results & Cutover Runbook (2026-10-21)

> [!NOTE]
> **Historical Benchmark Note:** The synthetic benchmark below was executed on 2026-10-21 on Windows with a **consumer 12 GB CUDA GPU** using the original Korean BGE v1 models (`dragonkue/BGE-m3-ko` and `dragonkue/bge-reranker-v2-m3-ko`). The one-off v1 validation harness (`scripts/validate_inference_precision.py` and `tests/fixtures/inference_precision.jsonl`) was retired after BF16 stabilization and global model generalization; the precision policy (`KNOWLEDGE_INFERENCE_PRECISION=auto|float32`) and safe collection cutover/rollback runbook in Sections 1, 4, and 5 remain active. Note that the current default daemon port is `28765` (the historical 2026-10-21 cutover commands used port `8765` and the default Qdrant port is `26333`, with any loopback port `1..65535` supported in `KNOWLEDGE_QDRANT_URL`).

---

## Executive Summary

The isolated Windows synthetic-corpus experiment passed all **16/16 joined gates (PASS)**, while production BF16 cutover, production-corpus quality validation, and long-term observation were kept at **HOLD** at the time of this report.

**Key Trade-Off Observed:** In an identical production-path comparison (FP32 → BF16), steady CUDA allocated memory fell **49.7%** and warm end-to-end p95 latency fell **70.5%**, **but end host process RSS increased from `2,259,804,160` to `3,625,791,488` bytes (~2.10 → 3.38 GiB)** and lifetime peak host RSS also increased (`3.57 → 4.16 GiB`). Do not equate VRAM reduction with total host RAM reduction. Mean retrieval quality deltas were positive, but 95% bootstrap confidence intervals included zero; critical-source omissions remained **1 → 1**, and adjacent exact score ties rose from **291 → 1,114**. These results satisfy relative regression gates rather than proving accuracy improvement or zero omissions.

| Scope | Status | Interpretation |
| :--- | :--- | :--- |
| Windows synthetic CUDA comparison, full index & E2E | **PASS** | Met all 16 joined quality and performance gates |
| CPU / cross-platform coverage | **PARTIAL** | Verified FP32 CPU smoke + 2 queries on Windows host; full Linux/CPU-only wheel workload not covered here |
| Production BF16 full reindex, cutover & long observation | **HOLD** | Synthetic PASS does not replace production cutover checks |

---

## 1. Active Runtime Precision Policy (`KNOWLEDGE_INFERENCE_PRECISION`)

| Setting / Environment | Embedding Model | Reranker Model | Operational Meaning |
| :--- | :--- | :--- | :--- |
| `auto`, native-BF16 CUDA | `bfloat16` | `bfloat16` | Default policy |
| `auto`, CPU | `float32` | `float32` | CPU document writes require a full FP32 reindex |
| `float32`, CUDA or CPU | `float32` | `float32` | Common override for both models |
| `auto`, CUDA without verifiable native BF16 | Init fails fast | 1 CPU retry (`float32`) | Inspect GPU capability or explicitly set `float32` |

- Allowed values are case-sensitive: `auto` or `float32`.
- Native CUDA BF16 support is verified via `torch.cuda.is_bf16_supported(including_emulation=False)` when supported by PyTorch (otherwise CUDA compute capability major ≥ 8 plus `is_bf16_supported()`).
- Successful CPU reranking reports `rerank_applied=true` (distinct from RRF fallback). Initialization, inference, or invalid-score failures continue to fall back safely to RRF scores and order.
- This policy applies to PyTorch embedding and reranker inference only; it does not alter BM25 or Qdrant vector storage dtype, nor does it guarantee that every single internal kernel executes in BF16.
- **Index Identity:** Effective embedding dtype is included in the indexing signature (`embedding_precision`). Changing dtype triggers a full reindex on the next sync. Legacy manifests lacking a precision key also require one full sync even under `float32`. Changing reranker dtype alone does not alter document embedding identity.
- **Live Status & Reload:** `knowledge-index-status` exposes `embedding_precision_policy`, `embedding_effective_dtype`, and `embedding_device` per model, plus `reranker.precision_policy`, `reranker.effective_dtype`, `reranker.device`, `loaded`, and `last_fallback` without loading models or querying Qdrant. Stop and restart the daemon to apply policy changes (`daemon start` on a running daemon is a no-op).

---

## 2. Historical Experiment Identity & Evidence Boundaries

| Item | Recorded Value |
| :--- | :--- |
| Environment | Windows, consumer 12 GB CUDA GPU, CUDA 12.8, Python 3.13.5 |
| Package Versions | `torch 2.11.0+cu128`; `sentence-transformers 5.7.0`; `transformers 5.17.0`; `qdrant-client/server 1.19.1` |
| Embedding Model (v1) | `dragonkue/BGE-m3-ko` rev `7074d66aa46562342193ca4feb3d89bf9dad71b4` |
| Reranker Model (v1) | `dragonkue/bge-reranker-v2-m3-ko` rev `2aca5884ecac490192af9ebd86836d9073d826cd` |
| Synthetic Dataset (retired) | Historical `tests/fixtures/inference_precision.jsonl` (200 docs / 100 queries / 50 correlated scenarios) |
| Dataset SHA-256 | `76ed0a935968daeeba703de722ac636ba8df49672b77f0755145d6d688694bfe` |
| Compare Artifact SHA-256 | `4ed42c8d3f4cdee82e78ded168f3e7e4d8e73a4d18c87114981010c301303992` |
| Qdrant Artifact SHA-256 | `0e74553aed72bff3d13fbc4dffbc59453883347f1dcec378b492b289b0498877` |
| Final Joined Artifact SHA-256 | `9d3bdcfefd4d4d942836629417ff38b2c22efa748c6973f6ea794ebda7276b84` |
| Historical Final Analysis SHA-256 | `497e6ef3c7d2e877c10dc856ec5b2e6853b106dc1209ad41eba131d828dfbe67` (commit `0ec810d`) |

Visible host physical memory was `32,629,664 KiB` (~31.1 GiB). Note that Windows/WDDM reporting `N/A` for per-process VRAM does not mean `0`.

---

## 3. Historical Benchmark Measurements (Three Distinct Comparisons)

1. **Legacy loader default vs legacy explicit FP32:** Max absolute diff `0.0` on document/query embeddings and `0.0` across 400 judged reranker scores, confirming prior defaults were FP32.
2. **Production FP32 override vs `auto` BF16 (DB-free, both models resident in fresh sequential workers):** Steady CUDA allocated **−49.8749%**, combined p95 **−68.0232%**, corpus embedding throughput **+46.0916%**.
3. **Full Index + End-to-End Qdrant Retrieval:** Full production pipeline (`dense 20 + BM25 20 → RRF 40 → reranker → source cap 2 / limit 8`), 1 full index per arm + 5 warmup queries + `100 queries × 5` warm E2E runs:

| Full-Index / E2E Metric | FP32 | Auto BF16 |
| :--- | ---: | ---: |
| Steady CUDA allocated bytes | 4,571,011,584 | 2,299,990,528 |
| Warm query window peak allocated bytes | 4,944,632,832 | 2,492,468,736 |
| Peak reserved bytes | 5,515,509,760 | 2,663,383,040 |
| **End host RSS bytes** | **2,259,804,160** | **3,625,791,488** |
| **Lifetime peak host RSS bytes** | **3,831,336,960** | **4,469,309,440** |
| Total GPU used incl. ambient (MiB) | 9,178 | 6,351 |
| Warm E2E p95 (ms) | 1,046.563020 | 309.164565 |
| Full index duration (s) | 180.159536 | 150.505367 |
| Full index throughput (points/s) | 1.254443730 | 1.501607586 |

- Gate checks passed: steady CUDA allocated **−49.6831%** (gate: ≥25% reduction), warm p95 **−70.4591%** (gate: ≤10% regression), full-index throughput **+19.7031%** (gate: ≤5% regression). Full-index wall time included ~0.9s/file Windows Git process spawn overhead, so timing gains cannot be attributed solely to dtype.
- Both arms indexed `added=200`, `changed/deleted/skipped/failed=0`, `points=226`, and repeated same-dtype sync returned `unchanged=200` with zero filter violations, zero unexpected fallbacks, zero OOMs, and aligned 1024-dim cosine similarity mean `0.999900470` (min `0.999319204`).

| Document-Level Quality Metric | FP32 | BF16 | Paired Scenario Bootstrap 95% CI (Delta) |
| :--- | ---: | ---: | :--- |
| Candidate Recall@20 | 0.875 | 0.875 | `[0, 0]` |
| `rerank=false` nDCG@8 | 0.778715477 | 0.779704163 | `[−0.008848876, 0.012074786]` |
| Same-candidate nDCG@8 | 0.807714406 | 0.825440872 | `[−0.003049386, 0.047757061]` |
| E2E served-result recall | 0.795 | 0.805 | `[−0.01, 0.03]` |
| E2E nDCG@8 | 0.807714406 | 0.824211450 | `[−0.002262870, 0.041675131]` |
| E2E MRR@8 | 0.883511905 | 0.904083333 | `[−0.001666667, 0.050817857]` |

- All quality metrics passed `delta ≥ −0.01` and 95% lower bound `≥ −0.02` (`2,000` resamples, `50` correlated scenarios). Top-8 document overlap was `0.947142857`, top-1 flip rate `0.06`, same-candidate score mean/max absolute diff `0.000281300` / `0.033335119`, critical omissions `1 → 1`, and adjacent exact ties `291 → 1,114` (gaps `≤ 0.001` remained `2,354` in both arms).
- CPU smoke and 2 CPU queries against the BF16 collection verified FP32 CPU parameter loading and reranking on the Windows host (forcing `torch.cuda.is_available() == False`).

---

## 4. Production Cutover Runbook (New Versioned Collection)

Never overwrite an existing working index in place with `rebuild`. Cut over to a new versioned collection while keeping consumers paused:

1. **Read Preflight:** Confirm your Vault path exists, is readable, and matches the `vault_id` stored in your existing collection's metadata (`uuid5(NAMESPACE_URL, str(Path(vault).resolve()).casefold())`). Confirm the target new collection does not yet exist.
2. **Stop Consumers & Daemon:** Stop clients, auto-start services, and the daemon (`knowledge-mcp daemon stop`). Verify no daemon or writer holds the port or `index.lock`.
3. **Consistent Backup:** With no active writers, take a Qdrant collection snapshot and a read-only SQLite backup (`state.sqlite3`) verified with `PRAGMA integrity_check == "ok"`. See [Qdrant Status & Diagnostics Guide](../guides/qdrant-status-and-diagnostics.md#native-qdrant-migration).
4. **Full Index into the New Collection:** Set `KNOWLEDGE_INFERENCE_PRECISION=auto` and a new `KNOWLEDGE_COLLECTION` (e.g., `obsidian_knowledge_bf16_v2`), run CLI indexing to completion, and start the daemon only **after** the CLI process exits so model loads never overlap:

   - **Windows (PowerShell)**:
     ```powershell
     $env:KNOWLEDGE_INFERENCE_PRECISION = 'auto'
     $env:KNOWLEDGE_COLLECTION = 'obsidian_knowledge_bf16_v2'
     .\.venv\Scripts\knowledge-mcp.exe index --client codex
     if ($LASTEXITCODE) { throw 'Index incomplete; keep consumers disconnected' }
     .\.venv\Scripts\knowledge-mcp.exe daemon start --client codex
     Invoke-RestMethod http://127.0.0.1:28765/health
     ```
   - **Linux / macOS (bash)**:
     ```bash
     export KNOWLEDGE_INFERENCE_PRECISION=auto
     export KNOWLEDGE_COLLECTION=obsidian_knowledge_bf16_v2
     ./.venv/bin/knowledge-mcp index --client codex
     ./.venv/bin/knowledge-mcp daemon start --client codex
     curl -s http://127.0.0.1:28765/health
     ```

5. **Reconnect Gate:** Verify CLI `failed == 0`, `/health` reports `ready` (not just HTTP 200), `knowledge-index-status` shows `completed`, both models report `cuda` + `bfloat16` with no unexpected fallback, startup sync reports `unchanged` for unmodified files, and sample queries pass before reconnecting clients.
6. **Observation Window:** Observe at least 100 queries or 2 working days before retiring old backups. Roll back immediately on OOM, unexpected CPU/RRF fallbacks, or critical retrieval misses.

CPU cutover follows the same pause → backup → new collection sequence; keep consumers paused while a CPU writer performs a full FP32 reindex.

---

## 5. Rollback Procedure

1. Stop all clients, auto-start services, and the new daemon.
2. Preserve current state, then choose one consistent rollback path:
   - **Fast baseline restore:** Restore the previous checkout/environment + previous `KNOWLEDGE_COLLECTION` + matching backed-up `state.sqlite3` together.
   - **Same-code FP32 rollback:** Set `KNOWLEDGE_INFERENCE_PRECISION=float32` and point to either the preserved collection (waiting for any one-time full FP32 sync if the manifest lacked a precision key) or a fresh FP32 collection.
3. Start the daemon, verify `/health` is `ready`, confirm both models report `float32`, verify sample queries, and reconnect clients. Do not delete preserved collections or snapshots until stability is confirmed.

---

## 6. Historical Regression Gate Record (2026-10-21)

At the close of the 2026-10-21 validation effort, the offline regression suite (ML opt-in disabled) achieved **`384 passed` in 164.69s**, and the isolated owned-Qdrant integration suite achieved **`18 passed` in 21.41s**.
