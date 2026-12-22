# Frequently Asked Questions (FAQ)

This page answers the most common architecture, privacy, hardware, and integration questions about **Obsidian Knowledge MCP** (`obsidian-knowledge-mcp`).

---

## Product Scope & Positioning

### What is Obsidian Knowledge MCP?
**Obsidian Knowledge MCP** is a 100% on-device, read-only **Model Context Protocol (MCP) server for hybrid RAG retrieval** over Obsidian Vaults (`.md`, `.txt`, and text-extractable `.pdf`). It combines dense semantic embeddings (`BAAI/bge-m3` by default), Qdrant native BM25 keyword search, Reciprocal Rank Fusion (RRF), and Cross-Encoder re-ranking (`BAAI/bge-reranker-v2-m3` by default) behind a single shared local HTTP daemon.

### How does it differ from basic Obsidian CRUD MCP servers?
Most Obsidian MCP servers focus on **vault file mutations** (creating/updating Markdown notes, renaming files, or managing frontmatter/tags) with simple filename or substring search. **Obsidian Knowledge MCP** is purpose-built for **high-recall, high-precision knowledge retrieval** across hundreds or thousands of notes, returning ranked chunks with exact line ranges (`start_line`–`end_line`). Because it is strictly read-only toward your Vault, you can run it side-by-side with any note-editing MCP server without write conflicts.

### Why use local hybrid search + Cross-Encoder re-ranking instead of dense-only embeddings?
Dense vectors capture conceptual similarity and cross-lingual queries (e.g., querying Korean notes in English or vice versa), while Qdrant native BM25 excels at exact identifiers, error codes, acronyms, and proper nouns. Combining both via **Reciprocal Rank Fusion (RRF)** and passing top candidates through a **Cross-Encoder reranker** dramatically reduces irrelevant matches compared to single-stage vector search.

---

## Multi-Agent Architecture & Performance

### Why did running Obsidian RAG MCP in multiple AI coding tools freeze my PC?
In a naive stdio MCP setup, every client (**Claude Code**, **OpenAI Codex**, **Cursor**, **Antigravity**) spawns its own Python server process and loads its own copy of PyTorch embedding and reranker models into RAM and GPU VRAM. Running three clients simultaneously can exceed `13.5 GB+` of memory and trigger OS desktop freezes from VRAM paging.

**Obsidian Knowledge MCP** solves this with a **single shared background HTTP daemon (`:28765`)**:
- ML models are loaded **once** in the daemon (`~4.6 GB` total in our [2026-09-20 multi-client measurement](history/2026-09-20-daemon-architecture-and-resource-limits.md)).
- Each MCP client connects through a lightweight stdio proxy (`knowledge-mcp serve`, `~15 MB` RSS, zero PyTorch imports).
- Five-layer resource guardrails cap CPU threads, inference batch sizes, Qdrant upsert batch sizes, CUDA memory fraction, and oversized files (`30 MB` default ceiling).

### Does daemon startup block my AI client while indexing?
No. Initial incremental sync runs asynchronously inside FastMCP's background lifespan, so `/health`, `server/discover`, and `tools/list` respond in `< 50 ms` (verified in our [2026-10-03 hardening summary](history/2026-10-03-qdrant-daemon-hardening-summary.md)). Unchanged incremental syncs use `mtime_ns` + file size + metadata caching and complete in `~0.043 s` (`~7.5x` faster than full hashing).

### Should I enable BF16 precision on CUDA GPUs?
`KNOWLEDGE_INFERENCE_PRECISION=auto` (default) automatically uses `bfloat16` on GPUs with verified native BF16 support and `float32` on CPU. In our [2026-10-21 synthetic benchmark](history/2026-10-21-bf16-inference-results-and-runbook.md) (12 GB CUDA GPU, 200 docs / 100 queries, v1 Korean BGE models), BF16 reduced steady CUDA allocated VRAM by **49.7%** (`4.57 → 2.30 GB`) and warm E2E p95 latency by **70.5%** (`1,047 → 309 ms`), while host process RSS increased (`2.10 → 3.38 GiB`). Always set `KNOWLEDGE_INFERENCE_PRECISION=float32` if your GPU lacks native BF16 or if you need exact FP32 parity with an existing collection.

---

## Privacy & Security

### Does any part of my Obsidian Vault leave my device?
No. All embedding generation, Cross-Encoder re-ranking, BM25 tokenization, and Qdrant vector storage execute locally on your hardware with **zero cloud API keys**. FastMCP telemetry and update checks are disabled, Qdrant telemetry is disabled (`QDRANT__TELEMETRY_DISABLED=true`), and default SQLite metrics store zero plaintext queries, file paths, or document bodies.

### Can I keep sensitive personal notes out of search results?
Yes, in two layers:
1. **Exclude from indexing**: Add glob patterns to `.knowledgeignore` (standard `.gitignore` syntax).
2. **Filter at query time**: Tag notes with `security: private` (or your custom aliases in `.knowledge.yaml`) and filter via `security_level="public"` in `qdrant-find` or CLI queries.

---

## Installation, Hardware & Multi-Device Sharing

### Do I need Docker to run Qdrant?
No. `obsidian-knowledge-mcp` uses the official **local native Qdrant 1.19.1 binary** (Windows, Linux, and macOS), eliminating WSL2/Docker virtual memory overhead. If you already run a healthy local Qdrant instance on loopback (`127.0.0.1` / `localhost` / `::1`), the daemon reuses it automatically.

### Where are `.knowledge/` runtime files stored when installed from PyPI?
- **PyPI / `uvx` installs** (without `KNOWLEDGE_PROJECT_ROOT` set): runtime state (`.knowledge/`), `.env`, and `.knowledge.yaml` default to **`~/.obsidian-knowledge-mcp`**.
- **Source checkouts** (`git clone` + `pip install -e .`): runtime state defaults to the cloned repository root.
- **Explicit override**: setting `KNOWLEDGE_PROJECT_ROOT` always takes precedence in both install modes.

### Can I run it on a laptop without a GPU or without duplicating the index?
Yes—you have two options:
1. **CPU-only local mode**: Install CPU PyTorch and optionally switch to lightweight Hugging Face models (for example, `BAAI/bge-small-en-v1.5` + `BAAI/bge-reranker-base`).
2. **Multi-device `main`/`sub` mode**: Run the daemon on a desktop (`KNOWLEDGE_NODE_ROLE=main`) over Tailscale/WireGuard or Private LAN with fail-closed Bearer auth, and authenticate your laptop (`KNOWLEDGE_NODE_ROLE=sub`) via `knowledge-mcp login`. See the [Remote Access, Firewall & Security Guide](guides/remote-access-and-security.md).

### What if my AI tool or shell script doesn't support MCP?
Use the built-in direct CLI (`knowledge-mcp find`, `knowledge-mcp status`, `knowledge-mcp sync`) or the parity HTTP REST API (`POST /api/find`, `GET /api/status`, `POST /api/sync`). All three interfaces share the same domain logic, filters, and security checks. See the [API & CLI Reference](reference/api-and-cli.md).
