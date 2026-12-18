# Architecture Decision Records (ADRs)

This document distills the core engineering decisions that shaped `obsidian-knowledge-mcp`. Each record summarizes the **Context**, **Decision**, and **Trade-offs & Consequences** grounded in the repository's verified history and measurements.

---

## ADR-001: Single Shared HTTP Daemon + Lightweight Stdio Proxy & Resource Guardrails
- **Date:** 2026-09-20 (refined 2026-10-01 through 2026-10-08)
- **Status:** Accepted

### Context
Running multiple MCP clients concurrently (Codex, Claude Code, Antigravity) under the standard per-client `stdio` model spawned an independent Python worker per client. Each worker loaded its own copies of large embedding models (exceeding 13.5 GB+ RAM across 3 clients), exhausted a consumer 12 GB GPU's VRAM budget (triggering OS PCIe paging and desktop freezes), saturated all CPU cores via uncapped PyTorch threads, and sent unbounded Qdrant upsert payloads.

### Decision
- Replace per-client in-process ML workers with **one shared local HTTP daemon** hosting a single resident copy of the embedding and reranker models, fronted by a **lightweight stdio proxy** (`knowledge-mcp serve`) that imports zero ML libraries.
- Later retire the legacy `--standalone` mode (2026-10-08) so all MCP clients share a single lifecycle and locking path.
- Enforce multi-layer resource guardrails: CPU thread clamping (`KNOWLEDGE_CPU_THREADS`, default `4`), batched and serialized inference (`KNOWLEDGE_EMBEDDING_BATCH_SIZE=8`, `KNOWLEDGE_RERANKER_BATCH_SIZE=8`), optional process CUDA allocator budget (`KNOWLEDGE_CUDA_MEMORY_FRACTION`), 64-point chunked Qdrant upserts, and a configurable file size ceiling (`discovery.max_file_size_mb`, default `30` MB).
- Decouple HTTP startup from initial indexing (2026-10-01): open HTTP/MCP routes first so `/health`, discovery, `tools/list`, and `status` respond immediately while initial incremental sync and optional reranker warmup run asynchronously in FastMCP's lifespan.

### Trade-offs & Consequences
- **Pros:** Reduced multi-client memory footprint from 13.5 GB+ to a single shared model set, eliminated desktop freezes and client startup timeouts, and enabled instant proxy attachment.
- **Cons:** Introduces daemon lifecycle management (PID tracking, inter-process startup lock, graceful shutdown draining in-flight thread work) and requires a daemon stop/start to apply runtime configuration changes.

---

## ADR-002: FastMCP 4 + Streamable HTTP (`/mcp`) & Protocol Era Mirroring
- **Date:** 2026-09-29
- **Status:** Accepted

### Context
The original daemon relied on FastMCP 2.7.0 with the retired HTTP+SSE (`/sse`) transport and custom manual stdio↔SSE relaying, which returned forced `-32601` responses to modern `server/discover` requests and conflicted with newer MCP Python SDK versions (also pinned backward by the legacy `qdrant-mcp` extra).

### Decision
- Upgrade to **FastMCP `4.0.10`** and **MCP Python SDK `2.2.0`**, remove the conflicting `qdrant-mcp` extra, and move the daemon transport to **Streamable HTTP** on a single `/mcp` endpoint (POST returning JSON or request-scoped SSE) while retaining `/health`.
- Replace manual relaying with the official FastMCP proxy, mirroring each client's protocol era (`2026-07-28` modern discovery without forced legacy fallback, and `2025-11-25` legacy `initialize` negotiation on the same `/mcp` endpoint).
- Cache the verified SSL context in the proxy (cutting warm Windows proxy latency from ~430 ms to ~67 ms by avoiding repeated OS trust-store loads) while keeping independent per-request SDK sessions.
- Enforce `HostOriginGuardMiddleware` (`421` invalid `Host`, `403` foreign `Origin`) and disable FastMCP update checks and telemetry by default.

### Trade-offs & Consequences
- **Pros:** Full compatibility with both modern and legacy MCP clients, structured tool outputs alongside backward-compatible `TextContent` JSON, and cleaner cancellation/recovery semantics (`partial` / `sync_cancelled` with zero blind retries).
- **Cons:** Direct HTTP clients migrating from `/sse` must point to `/mcp`; pinning FastMCP `4.0.10` and MCP `2.2.0` requires deliberate testing when upgrading protocol dependencies.

---

## ADR-003: Native Local Qdrant & Privacy-Hardened Telemetry/Logging
- **Date:** 2026-10-01 to 2026-10-04
- **Status:** Accepted

### Context
Running Qdrant via Docker Desktop / WSL2 imposed gigabytes of `vmmemWSL` memory overhead, Windows bind-mount permission flakes on collection deletion, and extra operational prerequisites. Separately, early `state.sqlite3` schemas stored plaintext user search queries, filters, and result file paths without retention bounds, and `daemon.log` grew unbounded. Unchanged incremental syncs also re-hashed every file and made per-file `count`/`scroll` round-trips.

### Decision
- Standardize on **local native Qdrant 1.19.1** (reusing any healthy loopback instance first, or auto-launching the native binary bound strictly to loopback with telemetry disabled), isolate managed storage via `.knowledge-native-owner.json` ownership checks, and remove `docker-compose.yml` and legacy Docker rollback branches (2026-10-04).
- Combine fast-path `mtime_ns` + file size + metadata signature caching with a single collection-level inventory scroll per sync (reducing 20-doc unchanged sync from ~0.325s / 40 Qdrant counts to ~0.043s / 0 per-file counts), while keeping `--force-full-hash` for full verification.
- Harden local privacy: strip plaintext queries, filters, client names, and paths from `state.sqlite3` (with a one-time consistent `state.pre-privacy.sqlite3` backup on legacy DB migration), bound query metrics (30 days / 10,000 rows) and index runs (30 days / 1,000 rows, always preserving the latest per collection), and rotate `daemon.log` in-process (1 MiB × 3 backups, fixed event codes only).
- Replace Windows-only `msvcrt` imports with stdlib cross-platform file locks (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) and POSIX `SIGTERM`/`start_new_session=True` lifecycle control.

### Trade-offs & Consequences
- **Pros:** Eliminates Docker/WSL2 overhead, runs cleanly on Windows/Linux/macOS CI, prevents sensitive note metadata from accumulating in local SQLite/logs, and makes unchanged sync ~7x faster.
- **Cons:** External edits that artificially preserve both file size and `mtime_ns` require `--force-full-hash`; on Windows with `LongPathsEnabled=0`, native Qdrant storage should be placed at a short path to avoid Gridstore path-length errors.

---

## ADR-004: Unified Reranker Input (`embedding_text`) & Markdown Chunking Strategy (`documents-v2`)
- **Date:** 2026-11-14 to 2026-11-17
- **Status:** Accepted

### Context
Two retrieval quality regressions were identified during controlled evaluations:
1. First-stage dense embeddings included document titles and heading paths (`Chunk.embedding_text`), whereas the second-stage CrossEncoder reranker scored raw chunk body text alone—causing title-heavy or context-dependent notes to drop out of top results (title query Recall@8 was 4/10 before unification).
2. Large fenced code blocks (nearly 20% of lines in technical Markdown vaults) consumed 400-token chunk budgets, caused `# comments` inside code fences to be misparsed as Markdown headings, and occupied per-document chunk slots (`max_chunks_per_source=2`). Trailing related-links sections full of wiki-links also caused false positives on linked note titles.

### Decision
- Persist `Chunk.embedding_text` in the Qdrant payload and pass `(query, embedding_text)` to the CrossEncoder when all candidates in a query carry valid `embedding_text` (falling back uniformly to `document` for mixed/legacy collections to avoid incomparable scores). Keep `embedding_text` excluded from public MCP/REST outputs (`SearchResult.document` remains clean body text) and provide an idempotent, verified `knowledge-mcp backfill-embedding-text` command for existing collections.
- Upgrade the Markdown parser/chunker schema to `documents-v2`: track code fence state accurately so `# comments` are never parsed as headings; support configurable fenced code-block exclusion (default `exclude_all`) while preserving inline backticks and creating minimal 1-line heading chunks for code-only sections; support deterministic normalized-heading exclusion for related-links sections; and return omitted line pointers separately in `SearchResult.code_blocks` and `SearchResult.related_links_lines`.

### Trade-offs & Consequences
- **Pros:** Improved title query Recall@8 from 4/10 to 10/10 in evaluation, eliminated code-fence heading misparses and wiki-link slot pollution, and gave AI agents exact line pointers (`L88-L111 (python)`) for on-demand source reading without bloating embeddings.
- **Cons:** Stores an extra `embedding_text` string per Qdrant payload (modest disk growth) and requires a reindex (automatic via schema version bump) or payload backfill when upgrading legacy collections.

---

## ADR-005: Direct CLI Queries & Parity JSON REST API (`/api/find`, `/api/status`, `/api/sync`)
- **Date:** 2026-11-27
- **Status:** Accepted

### Context
In restricted environments where MCP server registration is disallowed or during interactive terminal workflows, users and shell-capable AI agents still needed fast access to the shared daemon without spinning up MCP sessions or paying Python ML import latency.

### Decision
- Register three JSON REST routes (`POST /api/find`, `GET /api/status`, `POST /api/sync`) directly on the existing FastMCP HTTP app (`src/knowledge_mcp/http_api.py`), delegating 1:1 to `KnowledgeApplication` and `_DaemonRuntime` so validation, reranking fallback, locking, `HostOriginGuardMiddleware`, and privacy guarantees remain identical to `/mcp`.
- Add `find`, `status`, and `sync` subcommands to the single `knowledge-mcp` CLI backed by a **stdlib-only** HTTP client (`src/knowledge_mcp/daemon_client.py` using `urllib.request`) with lazy import boundaries so `cli` / `daemon_client` never import `fastmcp`, `mcp`, `pydantic`, or `torch`.
- Standardize stream separation (UTF-8 JSON or `--text` summary on `stdout`, progress/errors on `stderr`), stable JSON error envelopes (`{"code", "error"}`), and deterministic exit codes (`0`–`5`).

### Trade-offs & Consequences
- **Pros:** Enables zero-MCP-config shell access for humans and agents, allows querying an already-running daemon from any shell without exporting `KNOWLEDGE_VAULT_ROOT`, and eliminates duplicate business logic between MCP and REST.
- **Cons:** Adds a thin HTTP adapter surface that must maintain strict error-envelope and response-schema parity with `/mcp` tools.

---

## ADR-006: Strict `.knowledge.yaml` Externalization & Per-User OS Services
- **Date:** 2026-12-02 to 2026-12-08
- **Status:** Accepted

### Context
Two blockers prevented sharing the repository cleanly across different users and OS setups:
1. Vault-specific rules (personal folder classifications, Korean related-section headings, fixed UTC+9 timezone, hardcoded chunking/retrieval constants) were embedded across Python modules, forcing forks or causing git conflicts.
2. Single-shot AI agent shells (notably Windows Job Objects with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) terminated auto-started daemon + Qdrant child processes immediately after a single CLI query finished.

### Decision
- Consolidate all Vault-specific configuration into a single git-ignored **`.knowledge.yaml`** (with `.knowledge.yaml.example` template and `KNOWLEDGE_CONFIG_PATH` override) spanning 6 sections (`discovery`, `types`, `markdown`, `metadata`, `chunking`, `retrieval`).
- Ship neutral zero-config built-in defaults when `.knowledge.yaml` is absent, expose `config_source` (`"defaults"` | `"file"` | `"custom_file"`) in `status`, validate strictly (fail-fast `ValueError` on typos/unknown keys/invalid ranges), load immutably once at startup (no hot-reload), and include indexing-affecting config fingerprints in incremental sync identity.
- Implement a two-layer cross-platform daemon lifecycle in stdlib-only `src/knowledge_mcp/service.py`:
  - **Layer 1:** Detached spawning (`CREATE_BREAKAWAY_FROM_JOB` with safe fallback on Windows; `start_new_session=True` on POSIX).
  - **Layer 2:** Privilege-free per-user OS services (`daemon install [--on-demand | --on-logon]` / `daemon uninstall`) across Windows Task Scheduler, Linux `systemd --user`, and macOS `launchd`, plus optional idle auto-shutdown (`KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`) that safely releases RAM/VRAM when idle.

### Trade-offs & Consequences
- **Pros:** Any user can clone and adapt the server to arbitrary Vault layouts and languages without editing code, and the daemon survives ephemeral agent shells across all three desktop OSes without admin/root rights.
- **Cons:** Editing `.knowledge.yaml` requires a daemon restart; changing `retrieval.bm25` requires a new collection or rebuild because BM25 options live in Qdrant's collection schema.

---

## ADR-007: Remote Daemon Sharing (`main`/`sub`), Fail-Closed Bearer Auth, Dashboard & Opt-In Logging
- **Date:** 2026-12-17
- **Status:** Accepted

### Context
Users operating multiple machines (e.g., a GPU workstation hosting the Vault and a lightweight laptop, or an intranet server shared with workstations) wanted remote access without duplicating the Vault, Qdrant storage, or GPU models—and without introducing vendor-specific VPN SDK dependencies or weakening local privacy guarantees.

### Decision
- Keep Qdrant strictly loopback-only on the **Main host** (`KNOWLEDGE_NODE_ROLE=main`) and share only the HTTP daemon (`:28765`, `/mcp`, `/api/*`, `/dashboard`) over any OS network interface (Mesh VPN virtual NIC such as WireGuard/Tailscale/ZeroTier, or a Private LAN) controlled purely by `.env.*` profiles (`--env-file` / `KNOWLEDGE_ENV_FILE`).
- Add a lightweight **Sub client** role (`KNOWLEDGE_NODE_ROLE=sub`) requiring no local Vault, Qdrant, or GPU, forwarding `find`/`status`/`sync`/`serve` directly to `KNOWLEDGE_REMOTE_DAEMON_URL` with fail-fast errors and blocking Main-only admin commands.
- Enforce **fail-closed authentication** on all non-loopback binds using stdlib primitives only: `hashlib.scrypt` password storage, per-device 32-byte random Bearer tokens (stored server-side as SHA-256 hashes only in `.knowledge/auth.json`, client-side in `.knowledge/client-auth.json`), optional static `KNOWLEDGE_API_TOKEN`, IP rate-limited `/api/auth/login`, and boot-time `EADDRNOTAVAIL` bind retries for delayed NICs.
- Serve a zero-build embedded HTML web dashboard (`/dashboard`, `HttpOnly; SameSite=Strict` session cookie) for status monitoring, manual sync, per-device token revocation, and persistent toggles for **opt-in** rotating logs (`.knowledge/query.jsonl`, `.knowledge/error-trace.log`; default `false`, automatic secret redaction) while preserving the payload-free invariant of `state.sqlite3` and `daemon.log`.

### Trade-offs & Consequences
- **Pros:** Zero external auth/VPN/frontend dependencies, single binary for both Mesh VPN and Private LAN deployments, individual device revocation without rotating a shared secret, and strict fail-closed network posture.
- **Cons:** HTTP transport security relies on the underlying encrypted Mesh VPN tunnel or isolated Private LAN (plus host firewall rules); exposing the daemon directly to the public internet without a TLS reverse proxy is explicitly unsupported.

---

## ADR-008: Device-Aware BF16 Precision Policy & Model-Agnostic Generalization (Single PyTorch Path)
- **Date:** 2026-10-21 (precision) & 2026-12-18 (global model & platform generalization)
- **Status:** Accepted

### Context
Originally, the codebase hardcoded Korean-specific BGE v1 models (`dragonkue/BGE-m3-ko`, `dragonkue/bge-reranker-v2-m3-ko`) with fixed 1024-dim assertions, carried a legacy unused `LocalFastEmbedProvider` + ONNX Runtime + NVIDIA CUDA wheel stack that complicated cross-platform packaging, forced `http://127.0.0.1:6333` rewrites, and ran FP32 inference that consumed ~4.57 GiB steady CUDA VRAM for two resident models.

### Decision
- Introduce `KNOWLEDGE_INFERENCE_PRECISION=auto|float32` (default `auto`): native-BF16-capable CUDA uses `bfloat16` (cutting steady CUDA allocation by ~49.7% and warm E2E p95 by ~70.5% in synthetic validation), CPU uses `float32`, and effective embedding dtype is embedded into index identity so precision changes trigger safe full reindexing.
- Generalize default models to multilingual **`BAAI/bge-m3`** + **`BAAI/bge-reranker-v2-m3`** and default collection to **`obsidian_knowledge_v1`**, while accepting **any Hugging Face `sentence-transformers` / `CrossEncoder` model ID** via `KNOWLEDGE_DENSE_MODEL` and `KNOWLEDGE_RERANKER_MODEL` with automatic dynamic vector dimension detection.
- Remove `LocalFastEmbedProvider`, `KNOWLEDGE_ONNX_*`, and all `fastembed` / `onnxruntime` / `nvidia-*-cu12` packaging branches to standardize on a single cross-platform **PyTorch + `sentence-transformers`** path across Windows, Linux, and macOS.
- Permit any loopback HTTP port (`1..65535`) in `KNOWLEDGE_QDRANT_URL` (removing the forced `6333 -> 26333` rewrite) and retire the one-off BF16 validation harness after stabilization.

### Trade-offs & Consequences
- **Pros:** Dramatic packaging simplification across Windows/Linux/macOS, drop-in support for English, multilingual, or domain-specific Hugging Face models of any dimension, flexible local Qdrant port selection, and ~50% CUDA VRAM savings on Ampere+ GPUs.
- **Cons:** BF16 inference can increase host process RSS compared with FP32 (observed 2.10 → 3.38 GiB in synthetic tests) and requires a full reindex when switching embedding precision or dense model; users migrating from legacy Korean v1 collections should keep their existing `KNOWLEDGE_DENSE_MODEL` / `KNOWLEDGE_COLLECTION` in `.env` or reindex into a new collection.
