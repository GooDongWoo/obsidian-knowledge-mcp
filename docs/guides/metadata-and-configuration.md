# Metadata & Configuration Guide

This guide explains how to configure document metadata (YAML frontmatter and sidecar YAML), security levels, ignore patterns (`.knowledgeignore`), and unified Vault configuration (`.knowledge.yaml`) in `obsidian-knowledge-mcp`.

---

## 1. Document Metadata

Setting document dates, types, and security levels enables precise filtering in `qdrant-find` and `knowledge-mcp find` (`document_type`, `created_from/to`, `modified_from/to`, `include_private`).

### 1.1 Markdown Documents (`.md`)
Add YAML frontmatter enclosed by `---` at the top of a Markdown file:

```markdown
---
title: Weekly Architecture Review
security: private
document_type: diary
created_at: 2026-01-15
tags:
  - personal
  - reflection
---

# Weekly Architecture Review

Body content goes here...
```

> [!NOTE]
> If your existing Vault uses different frontmatter keys (such as `type`, `category`, `visibility`, or `date`), map them in `.knowledge.yaml` under `metadata.fields` as ordered fallback lists.

### 1.2 TXT and PDF Documents (Sidecar YAML)
Because plain text and PDF files cannot easily embed YAML frontmatter, place a sidecar YAML file in the same directory using the exact filename plus the configured sidecar suffix (default `.meta.yaml`, customizable via `metadata.sidecar_suffix`):

- **Source file**: `2026-resume.pdf`
- **Sidecar file**: `2026-resume.pdf.meta.yaml`

```yaml
security: public
document_type: project
created_at: 2026-02-01
modified_at: 2026-03-10
```

- **Source file**: `quick-memo.txt`
- **Sidecar file**: `quick-memo.txt.meta.yaml`

```yaml
security: private
document_type: note
```

---

## 2. Security Levels & Privacy Filtering

### 2.1 `public` vs `private`
- **`public` (default)**: Documents omitting a security field inherit `metadata.security.default` (default `"public"`).
- **`private`**: Documents whose frontmatter or sidecar matches a private value (default `"private"`) are stored with canonical `security_level: "private"`.
- Custom values (such as `"open"`, `"shareable"`, `"confidential"`, `"internal"`) can be mapped to canonical `"public"` / `"private"` via `metadata.security.public_values` and `metadata.security.private_values` in `.knowledge.yaml`.

### 2.2 Search Filter Behavior (`include_private`)
- **`include_private=false` (default)**:
  - Prevents `private` chunks (personal journals, confidential drafts, sensitive notes) from entering an AI assistant's prompt context during routine coding or lookup tasks.
- **`include_private=true`**:
  - Includes `private` chunks only when the user or caller explicitly opts in.

> [!WARNING]
> `include_private` is a **client-side prompt context isolation filter**, not cryptographic access control or authentication. For network-level access control across multiple devices, see the [Remote Access, Firewall & Security Guide](remote-access-and-security.md).

---

## 3. Ignore Rules (`.knowledgeignore`)

Specify directories or file patterns inside your Vault that should never be indexed.

- **Location**: `.knowledgeignore` in the project root (plus optional git-ignored `.knowledgeignore.local`, and `KNOWLEDGE_EXTRA_IGNORES` in `.env`)
- **Syntax**: Standard `.gitignore` / `gitwildmatch` patterns via `pathspec`

```text
# Exclude templates and Obsidian internal directories
Templates/
.trash/
.obsidian/

# Exclude specific extensions or large artifacts
*.canvas
*.excalidraw.md
archive/**/*.pdf

# Exclude private folders completely
Private/Confidential/
```

---

## 4. Unified Vault Configuration (`.knowledge.yaml`)

`.knowledge.yaml` declaratively controls 6 Vault-specific domains in one place: discovery, document type rules, Markdown filtering, metadata mapping, chunking, and retrieval/BM25 tuning.

### 4.1 File Location, Neutral Defaults & `config_source`
- **Setup**: Copy `.knowledge.yaml.example` to `.knowledge.yaml` in the project root (git-ignored), or set `KNOWLEDGE_CONFIG_PATH` in `.env` to a custom YAML file (relative paths resolve against `KNOWLEDGE_PROJECT_ROOT`).
- **Zero-Config Neutral Defaults**: When neither `.knowledge.yaml` nor `KNOWLEDGE_CONFIG_PATH` is present, neutral language-agnostic defaults apply. Omitted sections or keys automatically inherit built-in defaults.
- **`config_source` Reporting**: `knowledge-index-status`, `GET /api/status`, and `knowledge-mcp status` report where active configuration came from without leaking local paths:
  - `"defaults"`: built-in neutral defaults active
  - `"file"`: loaded from `<project_root>/.knowledge.yaml`
  - `"custom_file"`: loaded from `KNOWLEDGE_CONFIG_PATH`

### 4.2 Strict Fail-Fast Validation
`.knowledge.yaml` is validated strictly at startup. Any of the following immediately raises `ValueError` rather than silently ignoring misconfigurations:
- Invalid YAML syntax or wrong root/section types
- Unknown keys (including typos) anywhere in the schema
- A `KNOWLEDGE_CONFIG_PATH` pointing to a nonexistent file
- Out-of-range values: unsupported `discovery.extensions`, `max_file_size_mb <= 0`, `chunking.max_tokens <= 0`, `overlap_tokens >= max_tokens`, `retrieval.default_limit > max_limit`, etc.
- Overlapping values between `metadata.security.public_values` and `private_values`
- Invalid Python regular expressions in `markdown.related_sections.heading_patterns`
- Invalid `metadata.timezone` or duplicate/unsupported `metadata.date_sources`

### 4.3 Reloading & Reindexing Behavior (No Hot-Reload)
- **Restart Required**: `.knowledge.yaml` is loaded once at startup into an immutable `VaultConfig`. Stop and restart the daemon after editing:
  - **Windows (PowerShell)**:
    ```powershell
    .\.venv\Scripts\knowledge-mcp.exe daemon stop
    .\.venv\Scripts\knowledge-mcp.exe daemon start
    ```
  - **Linux / macOS (bash)**:
    ```bash
    ./.venv/bin/knowledge-mcp daemon stop
    ./.venv/bin/knowledge-mcp daemon start
    ```
- **Automatic Reindexing**: Changes to `discovery`, `types`, `markdown`, `metadata`, or `chunking` change the normalized `vault_config` indexing fingerprint, so affected files are reindexed automatically on the next `sync` (including daemon startup sync).
- **Search-Only Tuning**: Changing `retrieval` fields other than `bm25` (`prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `default_limit`, `max_limit`) does **not** trigger reindexing.
- **Changing `retrieval.bm25`**: BM25 tokenizer/language options are stored in the Qdrant collection schema. After changing `bm25`, either point `KNOWLEDGE_COLLECTION` to a new collection name or run a full rebuild (`knowledge-mcp sync --rebuild` / `knowledge-mcp rebuild`) after restarting the daemon.

### 4.4 The 6-Section Schema

See [`.knowledge.yaml.example`](https://github.com/GooDongWoo/obsidian-knowledge-mcp/blob/main/.knowledge.yaml.example) for the full commented template.

#### 1) `discovery` (Source Extensions & File Size Limit)
```yaml
discovery:
  extensions: [".md", ".txt", ".pdf"]  # Non-empty subset of [".md", ".txt", ".pdf"]
  max_file_size_mb: 30                 # Positive number (MB)
```

#### 2) `types` (Path-Based `document_type` Classification)
```yaml
types:
  default: "other"                     # Fallback when no rule matches
  rules:                               # Ordered gitwildmatch rules relative to Vault root (first match wins)
    diary:
      paths:
        - "Daily/**"
        - "!Daily/templates/**"
    project:
      paths:
        - "Projects/**"
    reference:
      paths:
        - "Resources/**"
```
- Explicit `document_type` (or any alias in `metadata.fields.document_type`) in frontmatter or sidecar YAML always takes precedence over path rules.
- Quote YAML 1.1 boolean-like type names (such as `"on"`, `"no"`) if used.

#### 3) `markdown` (Fenced Code Blocks & Related-Links Sections)
```yaml
markdown:
  code_blocks:
    mode: "exclude_all"                # "exclude_all" | "include_all" | "exclude_languages" | "include_languages"
    languages: []                      # Case-insensitive fence tags for exclude_languages / include_languages
    preserve_code_only_heading: true   # Keep a minimal 1-line heading chunk when a section only contains stripped code
  related_sections:
    headings:                          # Exact normalized headings to exclude (built-in default: [] = disabled)
      - "Links"
      - "Related Notes"
      - "See Also"
    strip_leading_numbers: true        # Strip leading section numbers like "1. " or "3.2 " before matching
    strip_leading_prefixes: []         # Optional leading emoji/symbol prefixes to strip repeatedly
    strip_trailing_suffixes: ["(Links)"]  # Case-insensitive trailing suffixes to strip repeatedly
    heading_patterns: []               # Optional Python regexes matched with re.search
```
- `code_blocks.mode` options:
  - `"exclude_all"` *(default)*: Strips all fenced code blocks from chunk text/embeddings and stores line pointers in `SearchResult.code_blocks` (e.g., `["L88-L111 (python)"]`). Inline backticks remain intact.
  - `"include_all"`: Keeps all fenced code blocks in indexed text.
  - `"exclude_languages"`: Strips only code fences whose language tag is in `languages`.
  - `"include_languages"`: Keeps only code fences whose language tag is in `languages`.

#### 4) `metadata` (Sidecar, Field Aliases, Security, Timezone & Dates)
```yaml
metadata:
  sidecar_suffix: ".meta.yaml"         # Must start with "." and contain no path separators
  fields:                              # Single string or ordered fallback list
    title: ["title"]
    document_type: ["document_type"]
    security: ["security"]
    created_at: ["created_at"]
    modified_at: ["modified_at"]
  security:
    default: "public"                  # "public" | "private"
    public_values: ["public"]          # Disjoint non-empty lists
    private_values: ["private"]
  timezone: "local"                    # "local" | "UTC" | "Z" | "+HH:MM" | "-HH:MM" | IANA name (e.g., "UTC", "America/New_York")
  date_sources: ["frontmatter", "git", "filesystem"]  # Non-empty ordered subset without duplicates
```
- `metadata.timezone` is applied consistently both when interpreting naive frontmatter dates and when computing day boundaries (`00:00:00`–`23:59:59`) for search date filters (`created_from/to`, `modified_from/to`).

#### 5) `chunking` (Token Budget & Embedding Prefix)
```yaml
chunking:
  max_tokens: 400                      # Maximum tokens per chunk (>= 1)
  overlap_tokens: 60                   # Token overlap between adjacent chunks (0 <= overlap_tokens < max_tokens)
  merge_same_heading: true             # Merge adjacent paragraphs sharing heading_path up to max_tokens (ignored for PDF)
  embedding_prefix:
    enabled: true                      # Prepend title/heading context to embedding & reranker inputs
    include_title: true
    include_headings: true
    heading_separator: " > "           # Separator between title and headings ("" allowed)
```

#### 6) `retrieval` (Hybrid Fusion, Reranking & BM25)
```yaml
retrieval:
  prefetch_limit: 20                   # First-stage candidates per branch (Dense and BM25 each, >= 1)
  rerank_candidates: 40                # Max RRF-fused candidates passed to CrossEncoder (>= 1)
  max_chunks_per_source: 2             # Max chunks returned from the same document (>= 1)
  default_limit: 8                     # Default limit when omitted (1 <= default_limit <= max_limit)
  max_limit: 20                        # Hard upper bound on requested limit
  bm25:
    tokenizer: "multilingual"          # Qdrant built-in BM25 tokenizer (e.g., "multilingual" or "word")
    language: "none"                   # Optional language stemmer (e.g., "english" with tokenizer: "word")
```

---

## 5. File Size Ceiling Policy

- To protect host RAM and VRAM from oversized binary or log files, files exceeding `discovery.max_file_size_mb` (default **30 MB**) are excluded during `discover_sources()` before parsing.
- If a file exceeds the ceiling when passed directly to `parse_source()` or grows past the limit after discovery, it is recorded cleanly as `skipped_large_file` rather than failing the indexing run.
