# FastMCP 4 / MCP Protocol Migration Results

- **Date:** 2026-09-29
- **Environment:** Windows, Python 3.13.5
- **Historical Implementation Branch:** `codex/fastmcp4-protocol`

> [!NOTE]
> **Historical Record:** This document records the 2026-09-29 migration from FastMCP 2.7.0 (`/sse`) to FastMCP 4.0.10 Streamable HTTP (`/mcp`). References below to port `8765`, `--standalone`, and FastEmbed/ONNX reflect the codebase at that date; later updates moved the default daemon port to `28765`, retired `--standalone` and FastEmbed/ONNX, and generalized the default models to `BAAI/bge-m3` / `BAAI/bge-reranker-v2-m3`.

---

## 1. Summary of Changes Applied

- Upgraded FastMCP `2.7.0` → `4.0.10` and pinned the MCP Python SDK to `2.2.0`.
- Migrated the daemon transport to Streamable HTTP at `/mcp` (originally `http://127.0.0.1:8765/mcp`; now `28765`), keeping `/health` as a separate liveness/readiness endpoint.
- Removed the manual stdio↔SSE relay and forced `-32601` rejections on `server/discover`. Adopted the official FastMCP proxy to mirror frontend/backend protocol eras per request.
- Verified modern `auto` discovery using MCP `2026-07-28`, while legacy clients continued using standard `initialize` negotiation (`2025-11-25`) against the same `/mcp` endpoint.
- Fixed nested sync execution in the then-retained standalone path and preserved lazy import isolation so default CLI/proxy paths do not import `torch`, `sentence_transformers`, or historical ONNX packages.
- Preserved per-result `TextContent` JSON formatting, filters, defaults, line locations, and scores while adding structured tool output. Modern argument errors now return `-32602` protocol errors.
- Removed the conflicting `qdrant-mcp` extra (`mcp-server-qdrant==0.8.1` pinned FastMCP `2.7.0` and Pydantic `<2.12.0`) and added `constraints/fastmcp4-windows-py313.txt`.

---

## 2. Side Effects Discovered & Mitigations

1. **AnyIO cancel-scope ordering in lifespan:** Spanning an AnyIO task group across FastMCP's lifespan `yield` broke cancel-scope teardown. Moved background restart tasks to `asyncio` task management cleaned up on lifespan exit.
2. **Mid-sync cancellation semantics:** SDK cancellations can halt indexing partway through. Recorded `partial` / `sync_cancelled` and verified against live Qdrant that even cancellations after a generation swap reconcile cleanly on the next normal incremental sync. Automatic tool retries remain disabled.
3. **Concurrent proxy startup serialization:** Serialized multi-proxy daemon startup with an inter-process lock, terminating unready child processes on startup timeout before releasing the lock, and restricting PID file cleanup to the owning process.
4. **Non-blocking concurrent sync queuing:** Queued concurrent `sync` requests behind an `asyncio.Lock` before acquiring the filesystem writer lock so waiting callers do not block the event loop.
5. **Windows TLS trust-store overhead:** Creating a new HTTP client loaded the Windows trust store on each call (~403 ms). Caching the verified SSL context while keeping per-request SDK sessions cut warm live-model proxy latency from **~430 ms to ~67 ms**.
6. **Startup timeout separation:** Initial sync on a full Vault exceeded the previous 60-second startup cap. Separated `KNOWLEDGE_DAEMON_START_TIMEOUT` (default `900`s) from the 15-second per-tool proxy deadline.
7. **Test harness `sse-starlette` shutdown watcher:** Repeated Uvicorn servers in a single pytest process triggered `sse-starlette`'s global shutdown watcher on legacy SSE responses; adjusted automatic drain inside the test harness only without altering production SSE behavior.

---

## 3. Verification Evidence

- Pre-migration baseline suite: `122 passed` (1 Authlib deprecation warning).
- Post-migration full suite: **`148 passed` (286.19s)**; follow-up daemon/CLI/proxy focused suite after startup-deadline fix: `32 passed`.
- Verified HTTP JSON and request-scoped SSE, subprocess stdio proxy, and daemon entrypoint across both modern (`2026-07-28`) and legacy (`2025-11-25`) protocol eras.
- Verified header/body protocol agreement, `Mcp-Method` / `Mcp-Name`, sessionless modern requests, and rejection of missing/unsupported protocol versions and foreign `Origin` headers.
- Verified provider failures are not masked as empty tool lists, requests succeed after prior timeouts, concurrent cancellation does not trigger blind retries, and stdio exits cleanly.
- Verified exact `TextContent` parity against `FakeStore`, live-model end-to-end index → search/rerank → modified sync → unchanged sync → status against a temporary Vault and isolated collection, and fresh `constraints/fastmcp4-windows-py313.txt` installation with `pip check`.
- Passed protocol checks with `FASTMCP_MCP_CAMELCASE_COMPAT=false` and with update checks, telemetry, and server banners disabled.

---

## 4. Live-Vault Warm Latency Comparison (Single-Machine Sample)

Measured on the same machine against a live Vault (`limit=2`, default stdio proxy path, warm p50 across 7 calls after 1 warmup call; small sample, not a long-term SLA):

| Path | Protocol | Search p50 | Rerank p50 |
| :--- | :--- | ---: | ---: |
| Legacy environment (`auto`) | `2025-11-25` | 60.38 ms | 515.14 ms |
| Migrated environment (`auto`) | `2026-07-28` | 59.24 ms | 523.51 ms |
| Migrated environment (`legacy`) | `2025-11-25` | 60.63 ms | 531.57 ms |
| Rollback verification (`auto`) | `2025-11-25` | 61.57 ms | 528.53 ms |
| Final cutover (`auto`) | `2026-07-28` | 66.53 ms | 531.33 ms |
| Final cutover (`legacy`) | `2025-11-25` | 63.68 ms | 522.51 ms |

- After the SSL-context optimization, live-Vault modern search latency was −1.9% and rerank +1.6% vs baseline; after the rollback/cutover cycle, p50 was +10.2% (search) and +3.1% (rerank).
- Model CUDA allocated memory remained ~4,341 MiB in both old and new environments; daemon RSS was ~1,954 MiB (old) vs ~1,980 MiB (new).

---

## 5. Cutover & Rollback Rehearsal

- Installed the upgraded environment into a separate worktree `.venv` while preserving the original checkout and environment for rollback.
- Captured consistent SQLite backups, a Qdrant collection snapshot, and client config backups prior to cutover.
- Verified live cutover (`5,240` → `5,265` points after incremental sync: `added=3, changed=5, deleted=0, unchanged=355, skipped=2`, with 3 pre-existing `parse_failed` files preserving `status=partial`), executed a full rollback rehearsal confirming identical search and `5,265` preserved points without deleting data, and returned cleanly to `/mcp`.

---

## 6. References

- [FastMCP 4.0.10](https://pypi.org/project/fastmcp/4.0.10/)
- [FastMCP 4 Upgrade Guide](https://gofastmcp.com/getting-started/upgrading/from-fastmcp-3)
- [FastMCP Official Proxy](https://gofastmcp.com/servers/providers/proxy)
- [MCP 2026-07-28 Streamable HTTP Specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)
- [MCP Python SDK 2.2.0 Migration Notes](https://github.com/modelcontextprotocol/python-sdk/blob/v2.2.0/docs/migration.md)
