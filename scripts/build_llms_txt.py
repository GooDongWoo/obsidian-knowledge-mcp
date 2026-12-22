"""Generate llms.txt, llms-full.txt, and robots.txt for the static docs site."""

from __future__ import annotations

import argparse
from pathlib import Path

SITE_URL = "https://goodongwoo.github.io/obsidian-knowledge-mcp"
REPO_URL = "https://github.com/GooDongWoo/obsidian-knowledge-mcp"
PYPI_URL = "https://pypi.org/project/obsidian-knowledge-mcp/"

DOC_SECTIONS: list[tuple[str, str, str]] = [
    ("README", "README.md", f"{SITE_URL}/"),
    ("FAQ & Comparisons", "docs/faq.md", f"{SITE_URL}/faq/"),
    ("User & Operations Guide", "docs/guides/user-guide.md", f"{SITE_URL}/guides/user-guide/"),
    (
        "Metadata & Configuration Guide",
        "docs/guides/metadata-and-configuration.md",
        f"{SITE_URL}/guides/metadata-and-configuration/",
    ),
    (
        "Remote Access, Firewall & Security Guide",
        "docs/guides/remote-access-and-security.md",
        f"{SITE_URL}/guides/remote-access-and-security/",
    ),
    (
        "Qdrant Status & Diagnostics Guide",
        "docs/guides/qdrant-status-and-diagnostics.md",
        f"{SITE_URL}/guides/qdrant-status-and-diagnostics/",
    ),
    ("API & CLI Reference", "docs/reference/api-and-cli.md", f"{SITE_URL}/reference/api-and-cli/"),
    (
        "Runtime, Precision & Privacy Reference",
        "docs/reference/runtime-and-privacy.md",
        f"{SITE_URL}/reference/runtime-and-privacy/",
    ),
    (
        "Architecture Decision Records (ADRs)",
        "docs/history/architecture-decisions.md",
        f"{SITE_URL}/history/architecture-decisions/",
    ),
]


def build_llms_txt() -> str:
    return f"""# Obsidian Knowledge MCP

> 100% local, privacy-preserving RAG and hybrid retrieval Model Context Protocol (MCP) server for Obsidian Vaults. Uses a single shared local HTTP daemon (:28765) behind lightweight ~15 MB stdio proxies so Claude Code, Claude Desktop, OpenAI Codex, Cursor, Antigravity, and direct CLI shells share one set of PyTorch embedding and Cross-Encoder reranker models over local native Qdrant (dense vectors + native BM25 + RRF + Cross-Encoder re-ranking) with zero cloud API keys and zero telemetry.

## Quick Facts
- Package (PyPI): `obsidian-knowledge-mcp` ({PYPI_URL})
- CLI entrypoint: `knowledge-mcp` (`serve`, `index`, `daemon`, `find`, `status`, `sync`, `login`)
- Official MCP Registry name: `io.github.GooDongWoo/obsidian-knowledge-mcp`
- Primary role: Read-only local hybrid RAG & semantic retrieval across `.md`, `.txt`, and text-extractable `.pdf` files (not a basic Markdown CRUD wrapper)
- Source code: {REPO_URL}
- Full concatenated documentation for LLMs: {SITE_URL}/llms-full.txt

## Documentation Index
- [Overview & Quick Start]({SITE_URL}/): Architecture, benchmarks, PyPI/source installation, AI-assisted install prompt, and MCP client configs.
- [FAQ & Comparisons]({SITE_URL}/faq/): Multi-agent VRAM contention solution, CRUD vs RAG MCP comparison, CPU/GPU sizing, privacy guarantees, and remote sharing.
- [User & Operations Guide]({SITE_URL}/guides/user-guide/): Cross-platform Windows/Linux/macOS install, custom Hugging Face models, daemon & per-user OS services.
- [Metadata & Configuration Guide]({SITE_URL}/guides/metadata-and-configuration/): `.knowledge.yaml` 6-section schema, frontmatter, `.meta.yaml` sidecars, `.knowledgeignore`, and `public`/`private` filtering.
- [Remote Access, Firewall & Security Guide]({SITE_URL}/guides/remote-access-and-security/): Multi-device `main`/`sub` setup over Tailscale/WireGuard or Private LAN, Bearer auth, and `/dashboard`.
- [Qdrant Status & Diagnostics Guide]({SITE_URL}/guides/qdrant-status-and-diagnostics/): Native Qdrant 1.19.1 setup, snapshots, diagnostics, and unindexed-file checks.
- [API & CLI Reference]({SITE_URL}/reference/api-and-cli/): MCP tools (`qdrant-find`, `knowledge-index-status`, `knowledge-index-sync`), REST `/api/*`, CLI flags, and exit codes.
- [Runtime, Precision & Privacy Reference]({SITE_URL}/reference/runtime-and-privacy/): 5-layer resource guardrails, `KNOWLEDGE_INFERENCE_PRECISION` (`auto`/`float32`), reranker fallbacks, and retention.
- [Architecture Decision Records (ADRs)]({SITE_URL}/history/architecture-decisions/): ADR-001 through ADR-008 engineering rationale and trade-offs.

## Optional Historical Benchmarks
- [2026-09-20 Daemon Architecture & Resource Limits]({SITE_URL}/history/2026-09-20-daemon-architecture-and-resource-limits/): 3-client RAM/VRAM reduction from 13.5 GB+ to ~4.6 GB.
- [2026-10-03 Qdrant & Daemon Hardening Summary]({SITE_URL}/history/2026-10-03-qdrant-daemon-hardening-summary/): Unchanged sync 0.325s -> 0.043s (~7.5x), <50ms async startup readiness, zero plaintext query logging.
- [2026-10-21 BF16 Inference Results & Cutover Runbook]({SITE_URL}/history/2026-10-21-bf16-inference-results-and-runbook/): Synthetic v1 benchmark (-49.7% steady CUDA VRAM, -70.5% warm p95 latency, host RSS trade-off).
"""


def build_llms_full_txt(repo_root: Path) -> str:
    parts: list[str] = [
        "# Obsidian Knowledge MCP — Complete Documentation Bundle",
        "",
        f"Canonical Site: {SITE_URL}/",
        f"Source Repository: {REPO_URL}",
        f"PyPI Package: {PYPI_URL}",
        "",
    ]
    for title, rel_path, url in DOC_SECTIONS:
        path = repo_root / rel_path
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8").strip()
        parts.extend(
            [
                "---",
                "",
                f"<!-- Source: {rel_path} | URL: {url} -->",
                f"# Section: {title}",
                "",
                content,
                "",
            ]
        )
    return "\n".join(parts).rstrip() + "\n"


def build_robots_txt() -> str:
    return f"""User-agent: *
Allow: /

User-agent: GPTBot
Allow: /

User-agent: OAI-SearchBot
Allow: /

User-agent: ClaudeBot
Allow: /

User-agent: PerplexityBot
Allow: /

User-agent: Google-Extended
Allow: /

Sitemap: {SITE_URL}/sitemap.xml
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--site-dir", type=Path, required=True)
    args = parser.parse_args()

    repo_root = args.repo_root.resolve()
    site_dir = args.site_dir.resolve()
    site_dir.mkdir(parents=True, exist_ok=True)

    (site_dir / "llms.txt").write_text(build_llms_txt(), encoding="utf-8")
    (site_dir / "llms-full.txt").write_text(build_llms_full_txt(repo_root), encoding="utf-8")
    (site_dir / "robots.txt").write_text(build_robots_txt(), encoding="utf-8")


if __name__ == "__main__":
    main()
