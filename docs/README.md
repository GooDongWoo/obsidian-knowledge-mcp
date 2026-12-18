# Documentation Hub

Welcome to the `obsidian-knowledge-mcp` documentation. Start with the [README](../README.md) for a quick overview and 5-minute setup, then use the guides, references, and engineering history below for deeper topics.

## Where Should I Start?

| If you want to... | Read |
| :--- | :--- |
| Install, index, run the background daemon, and customize models | [User & Operations Guide](guides/user-guide.md) |
| Customize `.knowledge.yaml`, frontmatter, chunking, and privacy filters | [Metadata & Configuration Guide](guides/metadata-and-configuration.md) |
| Share one Main host across multiple devices over Mesh VPN or LAN | [Remote Access, Firewall & Security Guide](guides/remote-access-and-security.md) |
| Inspect Qdrant collections, run snapshots, or debug unindexed files | [Qdrant Status & Diagnostics Guide](guides/qdrant-status-and-diagnostics.md) |
| Integrate MCP tools, HTTP REST endpoints, or CLI flags/exit codes | [API & CLI Reference](reference/api-and-cli.md) |
| Tune CPU/GPU resource limits, BF16 precision, or log retention | [Runtime, Precision & Privacy Reference](reference/runtime-and-privacy.md) |
| Understand *why* the architecture works the way it does | [Architecture Decision Records (ADRs)](history/architecture-decisions.md) |

---

## 1. Guides (`docs/guides/`)

Task-oriented walkthroughs for day-to-day setup and operations.

- **[User & Operations Guide](guides/user-guide.md)**: Full cross-platform manual (Windows PowerShell + Linux/macOS bash) covering installation, custom Hugging Face models, initial & incremental indexing, daemon lifecycle, per-user OS services (`Task Scheduler` / `systemd --user` / `launchd`), CLI usage, and troubleshooting.
- **[Metadata & Configuration Guide](guides/metadata-and-configuration.md)**: YAML frontmatter, `.meta.yaml` sidecars for `.txt`/`.pdf`, `.knowledgeignore`, the 6-section `.knowledge.yaml` schema, fail-fast validation, and `public`/`private` security filtering.
- **[Remote Access, Firewall & Security Guide](guides/remote-access-and-security.md)**: Multi-device `main`/`sub` deployment over Mesh VPN (WireGuard/Tailscale/ZeroTier) or Private LAN, `.env.remote-*.example` profiles, Windows Firewall & Linux `ufw` rules, fail-closed Bearer auth, built-in `/dashboard`, and opt-in redacted logging.
- **[Qdrant Status & Diagnostics Guide](guides/qdrant-status-and-diagnostics.md)**: Native Qdrant setup and snapshot backup/restore, status & error codes (`completed`, `partial`, `parse_failed`), Qdrant REST APIs, `state.sqlite3` schema, and unindexed-file diagnostic scripts.

---

## 2. Reference (`docs/reference/`)

Detailed contracts, parameters, runtime guardrails, and upgrade procedures.

- **[API & CLI Reference](reference/api-and-cli.md)**: Full MCP tool schemas (`qdrant-find`, `knowledge-index-status`, `knowledge-index-sync`), parity HTTP REST API (`/api/find`, `/api/status`, `/api/sync`, `/health`), stable error envelopes, `SearchResult` schema, CLI flags, exit codes (`0`–`5`), and proxy timeout/cancellation behavior.
- **[Runtime, Precision & Privacy Reference](reference/runtime-and-privacy.md)**: Resource guardrails (CPU threads, batch sizes, CUDA allocator budget, upsert batching, file size ceiling), `KNOWLEDGE_INFERENCE_PRECISION` (`auto` / `float32`) cutover rules, reranker fallback semantics, `state.sqlite3`/`daemon.log` retention, and legacy upgrade procedures (`backfill-embedding-text`, `state.pre-privacy.sqlite3`).

---

## 3. Architecture History & Benchmarks (`docs/history/`)

Design rationale and historical empirical records explaining how the architecture evolved.

- **[Architecture Decision Records (ADRs)](history/architecture-decisions.md)**: Concise summaries (ADR-001 through ADR-008) of every major architectural decision, context, and trade-off.
- **[2026-09-20 — Daemon Architecture & Resource Limits](history/2026-09-20-daemon-architecture-and-resource-limits.md)**: Root-cause analysis of multi-client RAM/VRAM contention and the single shared daemon architecture.
- **[2026-09-29 — FastMCP 4 & MCP Protocol Migration](history/2026-09-29-fastmcp4-migration-results.md)**: Migration from legacy HTTP+SSE to Streamable HTTP (`/mcp`) and MCP `2026-07-28` era mirroring.
- **[2026-10-01 — Qdrant & Daemon Hardening Measurements](history/2026-10-01-qdrant-hardening-results.md)**: Empirical CUDA batch-size measurements (batch 8 vs 32), unchanged sync optimization, native Qdrant benchmarks, and cross-platform locking.
- **[2026-10-03 — Qdrant & Daemon Hardening Summary](history/2026-10-03-qdrant-daemon-hardening-summary.md)**: End-to-end summary of the hardening milestones across privacy, responsiveness, and Linux compatibility.
- **[2026-10-21 — BF16 Inference Results & Cutover Runbook](history/2026-10-21-bf16-inference-results-and-runbook.md)**: Historical synthetic BF16 vs FP32 benchmark results, memory/latency trade-offs, and safe collection cutover/rollback procedures.
