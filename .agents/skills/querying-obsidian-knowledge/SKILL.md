---
name: querying-obsidian-knowledge
description: Use when searching an Obsidian Vault semantically for past experiences, projects, decisions, related notes, or duplicate and connection candidates.
---

# Querying Obsidian Knowledge

Use when finding existing knowledge or experiences in the Vault, or determining candidates for deduplication and connection with new records. Searching is a read-only investigation; a search request alone does not grant authority to modify the Vault or synchronize the index.

## 1. Tool Invocation Architecture and Client-Specific Protocols

The invocation method for `obsidian_knowledge` tools depends on the AI client and environment:

- **Prefer MCP when `obsidian_knowledge` is registered**:
  - **Claude Code / OpenAI Codex (Native Bindings)**:
    - MCP tools are directly exposed in the callable function list (`qdrant-find`, `knowledge-index-status`, `knowledge-index-sync`).
    - Invoke them **directly as native functions** without meta-tools.
  - **Antigravity (Lazy Loading / Lazy MCP)**:
    - Tools are lazily loaded and not directly visible in the function declaration list to conserve tokens.
    - Invoke them via `call_mcp_tool(ServerName="obsidian_knowledge", ToolName="...", Arguments={...})`.
- **CLI Direct Mode (No-MCP / Corporate Policy Environments)**:
  - When `obsidian_knowledge` MCP is not registered or is restricted by corporate policy, invoke `knowledge-mcp find`, `knowledge-mcp status`, and `knowledge-mcp sync` directly via shell (`knowledge-mcp`, or your environment's binary path if not on `PATH`) instead of falling back to plain grep or shell keyword search.
  - Default `stdout` returns MCP-parity JSON (`{"result": [...]}` for `find`), while daemon startup/readiness progress and errors go to `stderr`. An already-running daemon (`127.0.0.1:28765`) requires no `KNOWLEDGE_VAULT_ROOT` env var in the caller shell.
  - If the daemon exits after single-shot agent shell commands (due to caller process-group, cgroup, or Windows Job Object termination), install the per-user OS service once (`knowledge-mcp daemon install`, default `--on-demand`) so the OS service manager launches the daemon outside the caller session.
  - Exit codes: `0` success, `1` general/validation/execution error or partial `sync` failure, `2` daemon not running, `3` daemon not ready (`--no-wait` or `503 daemon_unavailable`), `4` readiness wait (`--wait-timeout`) or HTTP request (`--timeout`) timeout, `5` authentication failure.
- ⚠️ **No Early Fallback**:
  - Do not mistakenly conclude "the tool does not exist" simply because it is not directly visible in the function list (such as in Antigravity environments) or because MCP is unregistered, and bypass it with shell/grep keyword search.
  - Fall back to keyword search only when both MCP and `knowledge-mcp` CLI return an actual unrecoverable execution error (e.g., exit code `2` with `--no-auto-start` or daemon startup failure).

---

## 2. Tool Invocation Specifications and Parameters

### A. Search: `qdrant-find`

#### Invocation Examples
- **Claude Code / Codex (Direct Invocation)**:
  ```json
  qdrant-find(
    query="<query for independent unit concept>",
    rerank=true,
    limit=8,
    include_private=false
  )
  ```
- **Antigravity (Meta-Tool Invocation)**:
  ```json
  call_mcp_tool(
    ServerName="obsidian_knowledge",
    ToolName="qdrant-find",
    Arguments={
      "query": "<query for independent unit concept>",
      "rerank": true,
      "limit": 8,
      "include_private": false
    }
  )
  ```
- **CLI Direct Mode (No-MCP / Shell Invocation)**:
  ```bash
  knowledge-mcp find "<query for independent unit concept>" --limit 8
  # Optional filters: -t diary,experience -f md --created-from YYYY-MM-DD --include-private --no-rerank --text
  ```
  - Default `stdout` is MCP-parity JSON (`{"result": [...]}`), sharing the exact same schema, `limit <= retrieval.max_limit` (default `20`), `retrieval.default_limit` (default `8`), and `include_private=false` constraints as `qdrant-find`. Exit codes: `0` success, `1` validation/execution error, `2` daemon not running (`--no-auto-start`), `3` daemon not ready (`--no-wait` or `503 daemon_unavailable`), `4` timeout, `5` authentication failure.

#### Parameter Constraints
- `query` (string, required): Search query string (minimum 1 character excluding whitespace).
- `limit` (integer, default: `retrieval.default_limit`, built-in default `8`): **Range of 1 to `retrieval.max_limit` required** (built-in default `20`; runtime validation rejects values exceeding configured `retrieval.max_limit`).
- `rerank` (boolean, default: `true`):
  - `false`: RRF (Dense + BM25) hybrid fusion score (0 to less than 1).
  - `true`: Second-stage score from the configured cross-encoder reranker (default: `BAAI/bge-reranker-v2-m3`). Recommended when semantic relevance is critical.
- `include_private` (boolean, default: `false`): Whether to include `security: private` documents. Set to `true` only when the user explicitly requests or approves including private documents.
- `document_type` (list[string] | null): Document type filter.
  - Matches explicit frontmatter/sidecar `document_type` (or configured `metadata.fields.document_type` aliases), user-defined path rules in `.knowledge.yaml` (`types.rules`, copied from `.knowledge.yaml.example` or configured via `KNOWLEDGE_CONFIG_PATH`), or `types.default` (`"other"` by default) when unmatched.
- `file_type` (list[string] | null): File extension filter (choose from `["md"]`, `["txt"]`, `["pdf"]`).
- `created_from` / `created_to` (string | null): Creation date range (`YYYY-MM-DD` format, 00:00:00 to 23:59:59 in configured `metadata.timezone`, default `"local"`, e.g., `"UTC"` or `"America/New_York"`).
- `modified_from` / `modified_to` (string | null): Modification date range (`YYYY-MM-DD` format, same configured `metadata.timezone`).

#### Returned Data (`SearchResult`) Structure and Source Verification
Search results are returned in the following structure:
```json
{
  "source_path": "Vault relative path (e.g., Projects/.../note.md)",
  "document": "Chunk body text (without fenced code blocks or trailing related-links sections)",
  "heading_path": ["Main Heading", "Subheading"],
  "start_line": 15,
  "end_line": 32,
  "page": null,
  "code_blocks": ["L88-L111 (python)"],
  "related_links_lines": "L185-L194",
  "score": 0.032,
  "document_type": "diary",
  "file_type": "md",
  "security_level": "public",
  "created_at": "...",
  "modified_at": "..."
}
```
- **Source Verification**: When checking the original text with `view_file` or `read_file`, refer to `source_path` along with `start_line`~`end_line` and `heading_path` to understand the exact context.
- **Code Blocks & Related Links Pointers**: Under chunking schema `documents-v2` (configured via `.knowledge.yaml` `markdown` and `chunking`, defaulting to `max_tokens: 400`, `overlap_tokens: 60`, `code_blocks.mode: "exclude_all"`, and neutral empty `related_sections`), excluded fenced code blocks (` ``` `, `~~~`) and any configured trailing related-document sections are omitted from `document` and `embedding_text` during indexing. When code details or linked notes are relevant to the task, inspect the line ranges reported in `code_blocks` (e.g., `L88-L111`) and `related_links_lines` (e.g., `L185-L194`) directly in `source_path`.

---

### B. Index Status Check: `knowledge-index-status`

Call to check index health before searching, or to verify reflection after synchronization.

- **Claude Code / Codex (Direct Invocation)**:
  ```json
  knowledge-index-status()
  ```
- **Antigravity (Meta-Tool Invocation)**:
  ```json
  call_mcp_tool(
    ServerName="obsidian_knowledge",
    ToolName="knowledge-index-status",
    Arguments={}
  )
  ```
- **CLI Direct Mode (No-MCP / Shell Invocation)**:
  ```bash
  knowledge-mcp status
  ```
  - Never auto-starts a stopped daemon (returns exit code `2` if stopped). Default `stdout` is the exact `knowledge-index-status` JSON payload (add `--text` for human-readable summary).

- Return Status:
  - `status`: `"completed"` (normal), `"partial"` (some documents failed parsing or were unextracted), `"failed"` (error).
  - `config_source`: Active `.knowledge.yaml` configuration source (`"defaults"`, `"file"`, or `"custom_file"` via `KNOWLEDGE_CONFIG_PATH`).
  - Even if the status is `partial`, search can proceed because most valid documents are indexed, but state in the response that results may be incomplete.

---

### C. Index Synchronization: `knowledge-index-sync`

Call when the user explicitly requests synchronization or when updating the index after writing new documents to the Vault.

- **Claude Code / Codex (Direct Invocation)**:
  ```json
  knowledge-index-sync(rebuild=false)
  ```
- **Antigravity (Meta-Tool Invocation)**:
  ```json
  call_mcp_tool(
    ServerName="obsidian_knowledge",
    ToolName="knowledge-index-sync",
    Arguments={
      "rebuild": false
    }
  )
  ```
- **CLI Direct Mode (No-MCP / Shell Invocation)**:
  ```bash
  knowledge-mcp sync
  # Add --force-full-hash if needed; never pass --rebuild without explicit user approval
  ```
  - Default `stdout` is the per-model `IndexRunSummary` JSON. Exit code `0` means all models completed with `failed == 0`; exit code `1` indicates error or partial sync failure; exit code `4` indicates timeout (`--timeout` default `300`s); exit code `5` indicates authentication failure.

- ⚠️ **Handling Proxy / CLI Timeouts (`no-retry-on-sync-timeout`)**:
  - The timeout for the FastMCP stdio proxy is 15 seconds (and `knowledge-mcp sync --timeout` defaults to 300s). If a timeout occurs, synchronization may still be progressing in the background daemon.
  - **Never automatically retry or resend `sync` / `knowledge-index-sync` after a timeout**; instead, **call `knowledge-index-status` or `knowledge-mcp status` to inspect actual progress**.
  - `rebuild: true` / `--rebuild` deletes the entire index and reconstructs it from scratch, so never execute it without explicit user approval.

---

## 3. Search Procedure and Query Decomposition

1. **Identify Search Scope and Independent Unit Concepts**:
   - Do not send a long, compound request as a single search query.
   - Decompose into independent unit knowledge—such as project names, problems/symptoms, technical elements, design decisions, and verification methods—and query each separately.
   - However, do not artificially over-fragment a single concept.
2. **Tool Invocation**:
   - Call `qdrant-find` via native function or `call_mcp_tool` when MCP is registered, or run `knowledge-mcp find "<query>" --limit 8` in CLI Direct Mode when MCP is unavailable/restricted.
   - Complement queries with keywords/synonyms if necessary.
3. **Source Cross-Verification**:
   - Run `view_file` based on the returned `source_path` and `start_line`~`end_line` to verify original context.
   - Do not answer the user or update notes based solely on search snippets without verification.

---

## 4. Example: Compound Query Decomposition

For a request such as "Check if my CUDA kernel optimization experience can be connected to the current project":

1. `CUDA kernel optimization performance bottleneck measurement experience`
2. `CUDA shared memory or memory coalescing adoption decision`
3. `Goals, results, and lessons learned from CUDA projects`

Verify the actual project name, user role, measurement evidence, and decision context from the source text for each result.

---

## 5. Common Misconceptions and Prevention Rules

- ❌ Misjudging "tool missing" because `qdrant-find` is not in the tool declaration list or MCP is unregistered, and immediately falling back to text grep search (-> **Invoke via `call_mcp_tool` or `knowledge-mcp find`**)
- ❌ Passing a value exceeding configured `retrieval.max_limit` (default `20`) to the `limit` / `--limit` parameter, causing a validation error (-> **Specify a value within `1..max_limit`**)
- ❌ Reading only the search chunk text and skipping verification of the source text (`source_path`)
- ❌ Blindly retrying `sync` or calling `rebuild: true` / `--rebuild` when a timeout occurs (-> **Check `knowledge-index-status` or `knowledge-mcp status` first**)
