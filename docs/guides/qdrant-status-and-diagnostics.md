# Qdrant Status, Native Setup & Diagnostics Guide

This guide covers native local Qdrant setup across Windows, Linux, and macOS, snapshot and API backup/restore workflows, indexing status/error codes, direct Qdrant REST API inspection, and SQLite state diagnostics.

---

<a id="native-qdrant-migration"></a>
## 1. Local Native Qdrant Setup & Lifecycle

### 1.1 Binary & Storage Directory

Download the official Qdrant v1.19.1 binary for your operating system from [Qdrant GitHub Releases (v1.19.1)](https://github.com/qdrant/qdrant/releases/tag/v1.19.1):
- **Windows (x86_64)**: `qdrant-x86_64-pc-windows-msvc.zip` (verified archive SHA-256: `9b6f69bd85f6abed4bc13f943099f55c6ffd55f5dd90388635320d8fbb569eb0`)
- **Linux (x86_64 / aarch64)**: `qdrant-x86_64-unknown-linux-musl.tar.gz` or `qdrant-aarch64-unknown-linux-musl.tar.gz`
- **macOS (Apple Silicon / Intel)**: `qdrant-aarch64-apple-darwin.tar.gz` or `qdrant-x86_64-apple-darwin.tar.gz`

Configure the executable and optional storage directory in `.env` or your environment:
- **`KNOWLEDGE_QDRANT_EXECUTABLE`**: Absolute path to the `qdrant` binary (recommended for unattended services). If unset, `knowledge-mcp` falls back to `qdrant` on `PATH`.
- **`KNOWLEDGE_QDRANT_URL`**: Any local `http://` loopback URL with an explicit port (`1..65535`) on `127.0.0.1`, `localhost`, or `::1` (default: `http://127.0.0.1:26333`).
  - If a healthy Qdrant instance already responds at `<KNOWLEDGE_QDRANT_URL>/healthz`, `knowledge-mcp` reuses it automatically.
  - Otherwise, `knowledge-mcp` launches the local native binary bound strictly to loopback (`127.0.0.1` or `::1`), with gRPC port derived as `http_port + 1` (or `65534` when `http_port == 65535`), telemetry disabled, and log level `WARN`.
- **`KNOWLEDGE_QDRANT_NATIVE_STORAGE`**: Absolute path for Qdrant storage. Defaults to `~/.knowledge-qdrant/<12-char-project-path-sha256>`.
  - On Windows, keep this path short (e.g., `C:/Users/YourName/qdrant-native`) to avoid Gridstore long-path failures when `LongPathsEnabled=0`.
  - On first launch, `knowledge-mcp` initializes an empty directory with `.knowledge-native-owner.json` and verifies it on subsequent starts. Unmanaged nonempty directories without this marker are refused—never bypass this check by forging the marker file.
  - Launch logs are written to `<storage>/native.log` (with the prior run rotated to `native.previous.log` on startup).

### 1.2 Consistent Backup (Snapshot + SQLite)

To back up your collection and SQLite state consistently, run the Qdrant snapshot request and SQLite backup API under the same `index_lock` (or while the daemon and all writers are stopped). Restrict permissions on backups because they may contain private notes:

```python
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import httpx
from knowledge_mcp.state import index_lock

runtime_dir = Path("/path/to/obsidian-knowledge-mcp/.knowledge")
backup_dir = Path("/path/to/backups/qdrant-backup-2026-10-03")
backup_dir.mkdir(parents=True, exist_ok=False)
collection_name = "obsidian_knowledge_v1"
qdrant_url = "http://127.0.0.1:26333"

with index_lock(runtime_dir), httpx.Client(base_url=qdrant_url, timeout=600) as client:
    with closing(sqlite3.connect((runtime_dir / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(backup_dir / "state.sqlite3")) as dst:
            src.backup(dst)
            assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    aliases = client.get("/aliases")
    aliases.raise_for_status()
    (backup_dir / "aliases.json").write_text(json.dumps(aliases.json()), encoding="utf-8")

    resp = client.post(f"/collections/{collection_name}/snapshots")
    resp.raise_for_status()
    snapshot_name = resp.json()["result"]["name"]
    with client.stream("GET", f"/collections/{collection_name}/snapshots/{snapshot_name}") as stream:
        stream.raise_for_status()
        with (backup_dir / "collection.snapshot").open("xb") as out:
            for chunk in stream.iter_bytes():
                out.write(chunk)
```

- [Qdrant snapshot compatibility](https://qdrant.tech/documentation/operations/snapshots/) requires restoring into the same or next minor version (e.g., 1.19.1 → 1.19.1). Keep ~2x the collection size in free disk space during restore, and re-create any aliases from `aliases.json`.
- To restore a snapshot into a fresh native Qdrant instance (e.g., on an isolated staging port `16333`):

  ```bash
  curl --fail -X POST \
    "http://127.0.0.1:16333/collections/obsidian_knowledge_v1/snapshots/upload?priority=snapshot&wait=true" \
    -F "snapshot=@/path/to/backups/qdrant-backup-2026-10-03/collection.snapshot"
  ```

### 1.3 API Scroll/Upsert Fallback (If Snapshot Restore Fails)

If a Qdrant snapshot encounters a WAL issue (such as upstream [qdrant#7956](https://github.com/qdrant/qdrant/issues/7956) observed during the 2026-10-03 rehearsal), use the [official Qdrant stream/upsert migration path](https://qdrant.tech/documentation/migration-recovery-options/) instead of manually editing WAL files:
1. Under `index_lock`, read-only `scroll(limit=128, with_payload=True, with_vectors=True)` until `offset` is exhausted to export point IDs, payloads, and dense/sparse vectors.
2. Recreate the collection on the new native Qdrant instance using the source `get_collection().config` (converting HNSW/optimizer/WAL configs via `.model_dump(exclude_none=True)`) and recreate all 7 payload indexes.
3. Upsert points in batches of 64 (`wait=True`), then verify exact point counts, payload indexes, and sample search parity before cutting over.
4. Never mix a `state.sqlite3` backup from one timestamp with a Qdrant collection snapshot from a different timestamp.

### 1.4 Optional Always-On OS Service for Qdrant

Standard `knowledge-mcp` usage does **not** require installing Qdrant as a separate OS service because `ensure_qdrant()` launches and reuses the native binary automatically. If you prefer an always-on local Qdrant service:
- **Linux (`systemd --user`)**: Create `~/.config/systemd/user/knowledge-qdrant.service` executing `/usr/local/bin/qdrant --config-path ~/.config/knowledge-qdrant/qdrant.yaml` bound strictly to `127.0.0.1:26333` (`grpc_port: 26334`, `telemetry_disabled: true`).
- **Windows (WinSW 2.12.0)**: Wrap `qdrant.exe --config-path C:/Tools/qdrant-service/qdrant.yaml` under `NT AUTHORITY\LocalService` with size-based log rotation (`1024 KB × 3`) and least-privilege `icacls` grants (read/execute on binary/config, modify on storage/logs, no access to your Vault).

---

## 2. Indexing Status Keywords & Error Codes

Returned by `knowledge-mcp index`, `rebuild`, `sync`, `status`, and the MCP `knowledge-index-status` / `knowledge-index-sync` tools.

### 2.1 Run Status (`status`)

| Status | Meaning |
| :--- | :--- |
| `completed` | All discovered files were processed and committed cleanly to Qdrant and SQLite. |
| `partial` | Some files failed parsing or were interrupted (`sync_cancelled`), while all other valid files were indexed cleanly. Inspect the error code and unindexed files to resolve. |
| `failed` | A fatal error (such as Qdrant connectivity failure) aborted the indexing run. |

### 2.2 Error Codes & File Outcomes

| Code / Counter | Category | Description & Remediation |
| :--- | :--- | :--- |
| `parse_failed` | Error | Failed to parse a file (commonly corrupt/encrypted PDFs or malformed YAML frontmatter in `.md` files). Fix the file or add it to `.knowledgeignore`. |
| `sync_cancelled` | Partial | An in-progress sync was cancelled (e.g., daemon shutdown or client cancellation). Run a normal incremental `sync` to reconcile cleanly. |
| `skipped_no_text` | Skipped | PDF contains no extractable text layer (e.g., scanned image PDF without OCR). Skipped cleanly by design. |
| `skipped_large_file` | Skipped | File exceeds `discovery.max_file_size_mb` (default **30 MB**). Skipped before loading into memory. |
| `unchanged` | No-op | File stat/fingerprint matched the committed manifest; skipped without re-embedding. |
| `added` | Indexed | New file chunked, embedded, and upserted to Qdrant. |
| `changed` | Indexed | Modified file replaced atomically via generation swap. |
| `deleted` | Indexed | Deleted Vault file purged from Qdrant and SQLite manifest. |

> [!NOTE]
> `point_count` reports the number of indexed **chunks**, not source files. A long document produces multiple chunks.

---

## 3. Direct Qdrant REST API Diagnostics

By default, `obsidian-knowledge-mcp` targets `http://127.0.0.1:26333` (configurable via `KNOWLEDGE_QDRANT_URL`) and collection `obsidian_knowledge_v1` (configurable via `KNOWLEDGE_COLLECTION`). Replace the port or collection name below if you customized them.

### 3.1 Health Check & Collection Listing

- **Linux / macOS (bash)**:
  ```bash
  curl -s http://127.0.0.1:26333/healthz
  curl -s http://127.0.0.1:26333/collections | python3 -m json.tool
  ```
- **Windows (PowerShell)**:
  ```powershell
  Invoke-RestMethod 'http://127.0.0.1:26333/healthz'
  Invoke-RestMethod 'http://127.0.0.1:26333/collections'
  ```

### 3.2 Collection Details & Exact Point Count

- **Linux / macOS (bash)**:
  ```bash
  curl -s http://127.0.0.1:26333/collections/obsidian_knowledge_v1 | python3 -m json.tool

  curl -s -X POST http://127.0.0.1:26333/collections/obsidian_knowledge_v1/points/count \
    -H 'Content-Type: application/json' \
    -d '{"exact":true}'
  ```
- **Windows (PowerShell)**:
  ```powershell
  $info = Invoke-RestMethod 'http://127.0.0.1:26333/collections/obsidian_knowledge_v1'
  $info.result | Select-Object status, points_count, indexed_vectors_count

  $count = Invoke-RestMethod -Method Post `
    -Uri 'http://127.0.0.1:26333/collections/obsidian_knowledge_v1/points/count' `
    -ContentType 'application/json' `
    -Body '{"exact":true}'
  $count.result.count
  ```

`status=green` confirms Qdrant's collection engine is healthy (independent of whether individual files had `parse_failed`).

### 3.3 Inspect Stored Payloads (Scroll API)

- **Linux / macOS (bash)**:
  ```bash
  curl -s -X POST http://127.0.0.1:26333/collections/obsidian_knowledge_v1/points/scroll \
    -H 'Content-Type: application/json' \
    -d '{"filter":{"must":[{"key":"metadata.security_level","match":{"value":"public"}}]},"limit":2,"with_payload":true,"with_vector":false}' \
    | python3 -m json.tool
  ```
- **Windows (PowerShell)**:
  ```powershell
  $body = @'
  {
    "filter": {
      "must": [
        { "key": "metadata.security_level", "match": { "value": "public" } }
      ]
    },
    "limit": 2,
    "with_payload": true,
    "with_vector": false
  }
  '@
  $sample = Invoke-RestMethod -Method Post `
    -Uri 'http://127.0.0.1:26333/collections/obsidian_knowledge_v1/points/scroll' `
    -ContentType 'application/json' `
    -Body $body
  $sample.result.points | Select-Object id, payload
  ```

> [!CAUTION]
> Direct Qdrant HTTP/gRPC endpoints do not enforce the MCP-level `include_private=false` filter. Always keep Qdrant bound exclusively to loopback (`127.0.0.1` / `::1`) and never expose Qdrant ports to a network.

---

## 4. SQLite State Database (`state.sqlite3`) & Diagnostic Scripts

`<project_root>/.knowledge/state.sqlite3` tracks per-file manifests, index run history, and privacy-preserving query metrics.

### 4.1 Schema Overview

```text
┌──────────────────────────────────────────────────────────────────────┐
│ collection_files (durable file manifest)                             │
├──────────────────────┬───────────────────────────────────────────────┤
│ collection_name      │ Target Qdrant collection name                 │
│ path                 │ POSIX relative path inside the Vault          │
│ content_hash         │ SHA-256 content hash for incremental sync     │
│ generation           │ Active Qdrant generation UUID                 │
│ point_count          │ Number of chunks indexed for this file        │
│ point_ids            │ JSON array of committed Qdrant point IDs      │
│ completed_at         │ ISO-8601 UTC commit timestamp                 │
│ mtime_ns / size      │ Fast-path stat cache for unchanged sync       │
│ metadata_signature   │ Hash of sidecar + vault_config + model inputs │
│ indexing_version     │ Parser/chunker schema & precision version     │
└──────────────────────┴───────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────┐
│ index_runs (bounded: 30 days / 1,000 rows; latest per collection kept)│
├──────────────────────┬───────────────────────────────────────────────┤
│ id / started_at      │ Run identifier and start timestamp            │
│ collection_name      │ Target collection                             │
│ status               │ completed | partial | failed                  │
│ generation           │ Run generation identifier                     │
│ added / changed /    │ File counters for the run                     │
│ deleted              │                                               │
│ error_code           │ Stable lowercase error identifier (or NULL)   │
└──────────────────────┴───────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────┐
│ queries (payload-free metrics; bounded: 30 days / 10,000 rows)       │
├──────────────────────┬───────────────────────────────────────────────┤
│ id / queried_at      │ Metric ID and UTC timestamp                   │
│ elapsed_ms           │ End-to-end query latency (ms)                 │
│ result_count         │ Number of returned chunks                     │
│ rerank_requested     │ Whether caller requested reranking (0/1)      │
│ rerank_applied       │ Whether reranking actually applied (0/1/NULL) │
│ error_code           │ Stable error code (or NULL)                   │
└──────────────────────┴───────────────────────────────────────────────┘
```

No raw queries, filters, client names, file paths, or document excerpts are stored in `queries`.

### 4.2 Inspect Manifest Counts & Recent Runs

- **Linux / macOS (bash with `sqlite3`)**:
  ```bash
  sqlite3 -readonly .knowledge/state.sqlite3 \
    "SELECT collection_name, COUNT(*) AS files, COALESCE(SUM(point_count), 0) AS chunks FROM collection_files GROUP BY collection_name;"

  sqlite3 -readonly .knowledge/state.sqlite3 \
    "SELECT started_at, collection_name, status, added, changed, deleted, error_code FROM index_runs ORDER BY id DESC LIMIT 5;"
  ```
- **Windows (PowerShell with Python)**:
  ```powershell
  $python = Join-Path $env:KNOWLEDGE_PROJECT_ROOT '.venv\Scripts\python.exe'
  $db = Join-Path $env:KNOWLEDGE_PROJECT_ROOT '.knowledge\state.sqlite3'

  & $python -c @'
  import sqlite3, sys
  c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
  print("=== Indexed Files by Collection ===")
  for row in c.execute("SELECT collection_name, COUNT(*), COALESCE(SUM(point_count), 0) FROM collection_files GROUP BY collection_name"):
      print(f"Collection: {row[0]} | Files: {row[1]} | Chunks: {row[2]}")
  print("\n=== Recent 5 Index Runs ===")
  for row in c.execute("SELECT started_at, collection_name, status, added, changed, deleted, error_code FROM index_runs ORDER BY id DESC LIMIT 5"):
      print(f"{row[0]} | {row[1]} | {row[2]} | +{row[3]} ~{row[4]} -{row[5]} | err={row[6]}")
  '@ $db
  ```

### 4.3 Track Unindexed (Pending / Failed) Files

Identify exact Vault relative paths discovered by `discover_sources()` that are missing from `collection_files`:

- **Linux / macOS (bash)**:
  ```bash
  ./.venv/bin/python - "$KNOWLEDGE_VAULT_ROOT" "$KNOWLEDGE_PROJECT_ROOT" <<'EOF'
  import sqlite3, sys
  from pathlib import Path
  from knowledge_mcp.config import Settings
  from knowledge_mcp.documents import discover_sources

  vault, project = map(Path, sys.argv[1:3])
  settings = Settings.from_paths(vault_root=vault, project_root=project)
  sources = {p.relative_to(vault).as_posix() for p in discover_sources(settings)}

  db = sqlite3.connect(f'file:{settings.runtime_dir / "state.sqlite3"}?mode=ro', uri=True)
  collection = settings.collection_name
  completed = {row[0] for row in db.execute(
      "SELECT path FROM collection_files WHERE collection_name = ?", (collection,)
  )}
  missing = sorted(sources - completed)
  print(f"[{collection}] discovered={len(sources)} indexed={len(sources & completed)} missing={len(missing)}")
  for path in missing:
      print(f"  * {path}")
  EOF
  ```
- **Windows (PowerShell)**:
  ```powershell
  @'
  import sqlite3, sys
  from pathlib import Path
  from knowledge_mcp.config import Settings
  from knowledge_mcp.documents import discover_sources

  vault, project = map(Path, sys.argv[1:3])
  settings = Settings.from_paths(vault_root=vault, project_root=project)
  sources = {p.relative_to(vault).as_posix() for p in discover_sources(settings)}

  db = sqlite3.connect(f'file:{settings.runtime_dir / "state.sqlite3"}?mode=ro', uri=True)
  collection = settings.collection_name
  completed = {row[0] for row in db.execute(
      "SELECT path FROM collection_files WHERE collection_name = ?", (collection,)
  )}
  missing = sorted(sources - completed)
  print(f"[{collection}] discovered={len(sources)} indexed={len(sources & completed)} missing={len(missing)}")
  for path in missing:
      print(f"  * {path}")
  '@ | & $python - $env:KNOWLEDGE_VAULT_ROOT $env:KNOWLEDGE_PROJECT_ROOT
  ```

---

## 5. Troubleshooting & Recovery

### 5.1 Repeated `parse_failed` Errors
1. Run the unindexed-file script above to locate the offending file(s).
2. For PDFs, verify the file is not password-protected or corrupted, or add it to `.knowledgeignore`.
3. For Markdown files, verify opening and closing `---` YAML frontmatter delimiters and valid YAML syntax.
4. Re-run `knowledge-mcp index` (or `knowledge-mcp sync`) to retry only the failed files.

### 5.2 Do Not Manually Delete Qdrant Storage or `state.sqlite3`
Deleting either storage directory or `state.sqlite3` independently causes generation mismatches between Qdrant points and SQLite manifests. To start fresh safely, stop active writers and run `knowledge-mcp rebuild` (or `knowledge-mcp sync --rebuild`).

### 5.3 Leftover `.knowledge/index.lock` File
`.knowledge/index.lock` is an anchor file for OS-level advisory locks (`msvcrt.locking` on Windows, `fcntl.flock` on Linux/macOS). The operating system releases the lock automatically when the owning process exits—the presence of the file on disk does **not** mean the index is locked.
