# API & CLI Reference

This reference documents the MCP tool contract, the 1:1 parity JSON REST API, CLI flags and exit codes, and the stdio proxy's timeout/startup semantics.

Back to [Documentation Hub](../README.md) | [GitHub README](https://github.com/GooDongWoo/obsidian-knowledge-mcp#readme)

---

## 1. Endpoints & Transport Overview

The single shared HTTP daemon (default `http://127.0.0.1:28765`) serves every interface from one FastMCP 4 process:

| Endpoint | Method | Purpose | Auth Required? |
| :--- | :--- | :--- | :--- |
| `/mcp` | `POST` | Streamable HTTP MCP transport (JSON or request-scoped SSE; supports MCP `2026-07-28` and legacy `initialize` clients) | When non-loopback or auth enabled |
| `/api/find` | `POST` | Hybrid semantic + BM25 search with optional cross-encoder re-ranking | When non-loopback or auth enabled |
| `/api/status` | `GET` | Index health, point counts, loaded model device/dtype, `config_source`, progress, and errors | When non-loopback or auth enabled |
| `/api/sync` | `POST` | Trigger on-demand incremental sync (or full rebuild) | When non-loopback or auth enabled |
| `/health` | `GET` | Lightweight liveness & readiness probe (`starting`, `indexing`, `ready`, `error`) | No (safe metadata only) |
| `/dashboard` | `GET` | Built-in web dashboard for status, manual sync, device token revocation, and opt-in log toggles | Session login |

> [!NOTE]
> Streamable HTTP uses a single `/mcp` endpoint with `POST` requests and JSON or request-scoped SSE responses—distinct from the retired persistent `/sse` transport. Both direct HTTP clients and `knowledge-mcp serve` (stdio proxy) mirror the client's protocol era automatically.

---

## 2. MCP Tools & Parity REST API

### 2.1 `qdrant-find` / `POST /api/find`

Hybrid dense semantic + sparse BM25 search with Reciprocal Rank Fusion (RRF) and optional second-stage Cross-Encoder re-ranking.

| Parameter | Type | Default | Constraints & Notes |
| :--- | :--- | :--- | :--- |
| `query` | `string` | *(required)* | Must contain non-whitespace text |
| `limit` | `int` | `retrieval.default_limit` (`8`) | `1 <= limit <= retrieval.max_limit` (default max `20`) |
| `rerank` | `bool` | `true` | `true`: Cross-Encoder relevance score; `false`: RRF fusion score (does not load reranker) |
| `document_type` | `list[str] \| null` | `null` | Filters against `metadata.document_type` (explicit frontmatter/sidecar or `.knowledge.yaml` `types.rules`) |
| `file_type` | `list[str] \| null` | `null` | Subset of `["md", "txt", "pdf"]` |
| `created_from` / `created_to` | `string \| null` | `null` | `YYYY-MM-DD` inclusive calendar-day bounds in configured `metadata.timezone` |
| `modified_from` / `modified_to` | `string \| null` | `null` | `YYYY-MM-DD` inclusive calendar-day bounds in configured `metadata.timezone` |
| `include_private` | `bool` | `false` | Includes `security: private` documents only when explicitly `true` |
| `embedding_model` | `string \| null` | `null` | Defaults to the daemon's configured `KNOWLEDGE_DENSE_MODEL` |

#### Response Envelope & `SearchResult` Fields

Both `POST /api/find` and `qdrant-find`'s `structured_content` return `{"result": [ ... ]}` (omitting internal `embedding_text`):

```json
{
  "result": [
    {
      "point_id": "...",
      "document": "Matched chunk body text",
      "source_path": "Projects/architecture/overview.md",
      "document_type": "project",
      "file_type": "md",
      "security_level": "public",
      "created_at": "2026-10-01T10:00:00+00:00",
      "modified_at": "2026-10-20T12:00:00+00:00",
      "heading_path": ["Architecture", "Daemon"],
      "start_line": 15,
      "end_line": 32,
      "page": null,
      "paragraph_index": null,
      "code_blocks": ["L88-L111 (python)"],
      "related_links_lines": "L185-L194",
      "score": 0.9421,
      "rerank_requested": true,
      "rerank_applied": true,
      "rerank_error": null
    }
  ]
}
```

- `code_blocks` and `related_links_lines` point to omitted fenced code blocks or trailing related-links sections under `documents-v2` so agents and users can read exact line ranges on demand.
- `score` is a raw Cross-Encoder relevance score only when `rerank_applied` is `true`; otherwise it is the RRF fusion score.
- `rerank_error` is `null` or one of the stable codes: `reranker_init_failed`, `reranker_inference_failed`, `reranker_invalid_scores`.

---

### 2.2 `knowledge-index-status` / `GET /api/status`

Returns a JSON dictionary containing daemon lifecycle state, per-model index outcomes, loaded model device/precision facts, active `config_source` (`"defaults"`, `"file"`, or `"custom_file"`), live progress counters, and reranker state.

- Remains responsive while the daemon is `starting` or `indexing` without blocking on Qdrant or triggering lazy model loads.
- Live precision fields include `embedding_precision_policy`, `embedding_effective_dtype`, `embedding_device`, and under `reranker`: `model`, `loaded`, `device`, `last_fallback`, `precision_policy`, `effective_dtype`.

---

### 2.3 `knowledge-index-sync` / `POST /api/sync`

Triggers an incremental sync (or full rebuild) on the daemon's serialized writer queue.

| Parameter | Type | Default | Notes |
| :--- | :--- | :--- | :--- |
| `rebuild` | `bool` | `false` | Deletes and reconstructs the collection from scratch. Requires explicit user confirmation in agent workflows. |
| `force_full_hash` | `bool` | `false` | Re-hashes all files instead of relying on `mtime`/`size` fast-path checks. |

Returns the per-model `IndexRunSummary` dictionary (`added`, `changed`, `deleted`, `unchanged`, `skipped`, `failed`, `status`, `error_codes`).

---

## 3. Security & Error Envelope Parity

`/mcp` and `/api/*` share identical security and error guarantees:

- **Host & Origin Guard**: `HostOriginGuardMiddleware` rejects untrusted `Host` headers with `421 Misdirected Request` and foreign `Origin` headers with `403 Forbidden`.
- **Fail-Closed Auth**: Non-loopback daemon binds require password auth or `KNOWLEDGE_API_TOKEN`; unauthenticated requests return `401 Unauthorized`.
- **Zero-Leak Error Envelope**: All 4xx/5xx REST errors return a stable JSON envelope without leaking raw queries, file paths, document bodies, or exception tracebacks:

```json
{"code": "<stable_code>", "error": "<safe_message>"}
```

| HTTP Status | Stable `code` | Meaning |
| :--- | :--- | :--- |
| `400` | `invalid_request` | Malformed JSON or unsupported request payload |
| `401` | `unauthorized` | Missing, invalid, or revoked Bearer token / session |
| `422` | `validation_error` | Schema or parameter validation failed (e.g., `limit` out of bounds, reversed date range) |
| `503` | `daemon_starting` / `daemon_indexing` / `daemon_unavailable` | Daemon is booting, actively indexing, or failed initialization |
| `500` | `search_failed` / `sync_failed` | Internal retrieval or indexing failure (check `knowledge-index-status` / `daemon.log`) |

---

## 4. Direct CLI Reference (`knowledge-mcp`)

All CLI subcommands accept the global `--env-file <path>` flag (or `KNOWLEDGE_ENV_FILE`) before the subcommand name.

### 4.1 Subcommands & Key Flags

| Subcommand | Purpose | Key Flags |
| :--- | :--- | :--- |
| `find <query...>` | Search the Vault via the running daemon | `-n/--limit`, `-t/--document-type`, `-f/--file-type` (repeatable or CSV), `--created-from/to`, `--modified-from/to`, `--include-private`, `--no-rerank`, `--embedding-model`, `--timeout` (default `30`s), `--wait-timeout` (default `120`s), `--no-auto-start`, `--no-wait`, `--client`, `--host`, `--port`, `--text` |
| `status` | Inspect daemon and index health (never auto-starts a stopped daemon) | `--timeout` (default `5`s), `--host`, `--port`, `--text` |
| `sync` | Trigger incremental sync or rebuild | `--rebuild`, `--force-full-hash`, `--timeout` (default `300`s), `--wait-timeout` (default `120`s), `--no-auto-start`, `--no-wait`, `--client`, `--host`, `--port`, `--text` |
| `daemon start\|stop\|status\|run\|install\|uninstall` | Manage background daemon and per-user OS service | `install [--on-demand \| --on-logon]`, `--host`, `--port` |
| `serve` | Run the lightweight MCP stdio proxy | `--client {codex,claude-code,antigravity}`, `--host`, `--port` |
| `index` / `rebuild` | Offline direct indexing (main node) | `--client`, `--force-full-hash` |
| `auth set-password\|tokens\|revoke\|revoke-all` | Manage dashboard password & device Bearer tokens (main node) | `revoke <token_id>` |
| `login [url]` / `logout [url]` | Authenticate a Sub client against a remote Main daemon | `--label <device-name>` |
| `backfill-embedding-text` | Payload-only backfill for legacy collections (main node) | `--client`, `--apply` |

### 4.2 Stream Separation & Exit Codes

- `stdout` emits only UTF-8 JSON (`ensure_ascii=False, indent=2`) or a compact summary with `--text`.
- `stderr` receives daemon startup/readiness progress messages and errors.
- Once a local daemon is running on `127.0.0.1:28765`, `find`, `status`, and `sync` work from any shell without exporting `KNOWLEDGE_VAULT_ROOT`.

| Exit Code | Meaning |
| :---: | :--- |
| `0` | Success (`sync` completed with `failed == 0` across all models) |
| `1` | General, validation, or execution error, or partial `sync` failure |
| `2` | Daemon is not running (`status` or `--no-auto-start`, or unreachable remote daemon) |
| `3` | Daemon is not ready (`--no-wait` while `starting`/`indexing`, or `503 daemon_unavailable`) |
| `4` | Readiness wait timeout (`--wait-timeout`) or HTTP request timeout (`--timeout`) |
| `5` | Authentication failed (`401 Unauthorized`; run `knowledge-mcp login` or check `KNOWLEDGE_API_TOKEN`) |

---

## 5. Async Startup, Proxy Timeouts & Cancellation

- **Non-blocking startup**: The HTTP listener opens *before* Qdrant setup, model loading, initial incremental sync, and reranker warmup. `/health` returns HTTP `200` as soon as the listener is bound, reporting `{"status": "starting" | "indexing" | "ready" | "error"}`. HTTP `200` on `/health` does **not** imply search readiness—check `status == "ready"`.
- **Concurrent startup lock**: Multiple MCP clients share a startup lock so only one daemon process is spawned. If startup times out (`KNOWLEDGE_DAEMON_START_TIMEOUT`, default `900` seconds), the unready owned process tree is terminated cleanly before releasing the lock.
- **Stdio proxy tool-call timeout**: Defaults to `15` seconds (`KNOWLEDGE_PROXY_TIMEOUT` overrides it). The proxy **never** automatically retries tool calls.
- **Sync cancellation safety**: A client timeout does not prove whether sync finished. Interrupted syncs record `partial` with `sync_cancelled`, and the next ordinary incremental sync reconciles manifests and vector generations cleanly. **Never automatically resend `sync` or `--rebuild` after a timeout**—inspect `knowledge-mcp status` or `knowledge-index-status` first.
- **Graceful shutdown**: Cancels managed tasks, finishes any in-flight file/SQLite/model thread operation, records interrupted sync state, and closes Qdrant clients on their owning event loop.
