from dataclasses import replace
from datetime import datetime
from pathlib import Path
import shutil
import subprocess

import pytest

from knowledge_mcp.config import Settings
from knowledge_mcp.documents import chunk_document, discover_sources, parse_source
from knowledge_mcp.vault_config import (
    ChunkingConfig,
    EmbeddingPrefixConfig,
)


FIXTURES = Path(__file__).parent / "fixtures"


def _with_vault_yaml(settings: Settings, yaml_text: str) -> Settings:
    (settings.project_root / ".knowledge.yaml").write_text(yaml_text, encoding="utf-8")
    return replace(settings, vault_config=None)


class WhitespaceTokenizer:
    def encode(self, text):
        return text.split()

    def decode(self, tokens):
        return " ".join(tokens)


@pytest.fixture
def settings(tmp_path):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    fixtures = vault / "fixtures"
    fixtures.mkdir(parents=True)
    project.mkdir(parents=True)
    for source in FIXTURES.iterdir():
        shutil.copy(source, fixtures / source.name)
    return Settings(
        vault_root=vault,
        runtime_dir=vault / ".knowledge",
        qdrant_url="http://127.0.0.1:6333",
        collection_name="test",
        dense_model="dragonkue/BGE-m3-ko",
        client_name="pytest",
        project_root=project,
    )


def test_markdown_metadata_and_lines(settings):
    configured = _with_vault_yaml(settings, 'metadata:\n  timezone: "+09:00"\n')
    doc = parse_source(configured.vault_root / "fixtures/sample.md", configured)

    assert doc.document_type == "brainstorming"
    assert doc.document_type_source == "frontmatter"
    assert doc.security_level == "private"
    assert doc.created_at == "2025-03-01T00:00:00+09:00"
    assert doc.sections[0].start_line == 11
    assert doc.sections[0].heading_path == ("Product thinking",)


def test_unmarked_text_is_public(settings):
    doc = parse_source(settings.vault_root / "fixtures/sample.txt", settings)

    assert doc.security_level == "public"
    assert doc.document_type == "other"
    assert doc.document_type_source == "fallback"
    assert doc.sections[0].start_line == 1


def test_git_timestamp_failure_falls_back_to_filesystem_dates(settings, monkeypatch):
    configured = _with_vault_yaml(settings, 'metadata:\n  timezone: "+09:00"\n')
    source = configured.vault_root / "note.txt"
    source.write_text("Text", encoding="utf-8")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 5)

    monkeypatch.setattr("knowledge_mcp.documents.subprocess.run", timeout)

    doc = parse_source(source, configured)

    assert doc.created_at.endswith("+09:00")
    assert doc.modified_at.endswith("+09:00")


def test_sidecar_metadata_overrides_path_rule_and_unknown_security_rejects(settings):
    source = settings.vault_root / "Daily" / "entry.txt"
    source.parent.mkdir(parents=True)
    source.write_text("A public-looking entry.", encoding="utf-8")
    source.with_name("entry.txt.meta.yaml").write_text(
        "document_type: experience\nsecurity: private\n", encoding="utf-8"
    )

    doc = parse_source(source, settings)

    assert doc.document_type == "experience"
    assert doc.document_type_source == "sidecar"
    assert doc.security_level == "private"

    source.with_name("entry.txt.meta.yaml").write_text("security: internal\n", encoding="utf-8")
    with pytest.raises(ValueError, match="security"):
        parse_source(source, settings)


def test_non_string_security_metadata_is_rejected(settings):
    source = settings.vault_root / "note.txt"
    source.write_text("Text", encoding="utf-8")
    source.with_name("note.txt.meta.yaml").write_text("security:\n  - private\n", encoding="utf-8")

    with pytest.raises(ValueError, match="security"):
        parse_source(source, settings)


def test_discovery_applies_ignore_rules_and_does_not_escape_vault(settings):
    included = settings.vault_root / "notes.md"
    ignored = settings.vault_root / "private.txt"
    ignored_dir = settings.vault_root / ".obsidian" / "config.md"
    included.write_text("included", encoding="utf-8")
    ignored.write_text("ignored", encoding="utf-8")
    ignored_dir.parent.mkdir()
    ignored_dir.write_text("ignored", encoding="utf-8")
    (settings.project_root / ".knowledgeignore").write_text("private.txt\n.obsidian/\n", encoding="utf-8")

    sources = discover_sources(settings)
    assert included in sources
    assert ignored not in sources
    assert ignored_dir not in sources


def test_configured_path_rule_classifies_document_type(settings):
    source = settings.vault_root / "Daily" / "entry.txt"
    source.parent.mkdir(parents=True)
    source.write_text("Daily note", encoding="utf-8")
    configured = _with_vault_yaml(
        settings,
        "types:\n  rules:\n    diary:\n      paths:\n        - 'Daily/**'\n",
    )

    doc = parse_source(source, configured)

    assert doc.document_type == "diary"
    assert doc.document_type_source == "path_rule"


def test_legacy_knowledge_types_yaml_is_ignored(settings):
    source = settings.vault_root / "Daily" / "entry.txt"
    source.parent.mkdir(parents=True)
    source.write_text("Daily note", encoding="utf-8")
    (settings.project_root / ".knowledge-types.yaml").write_text(
        "types:\n  diary:\n    paths:\n      - 'Daily/**'\n", encoding="utf-8"
    )

    doc = parse_source(source, settings)

    assert doc.document_type == "other"
    assert doc.document_type_source == "fallback"


def test_unconfigured_filename_falls_back_to_other_without_hardcoded_inference(settings):
    for name in ("award-notes.txt", "experience-retro.txt", "idea-memo.txt", "brainstorming.txt"):
        source = settings.vault_root / name
        source.write_text("Unconfigured note", encoding="utf-8")

        doc = parse_source(source, settings)

        assert doc.document_type == "other"
        assert doc.document_type_source == "fallback"


def test_frontmatter_generic_type_key_does_not_override_document_type(settings):
    source = settings.vault_root / "dashboard.md"
    source.write_text("---\ntype: project\n---\n\n# Dashboard\n\nBody text.\n", encoding="utf-8")

    doc = parse_source(source, settings)

    assert doc.document_type == "other"
    assert doc.document_type_source == "fallback"


def test_chunks_keep_source_lines_and_prefix_only_embedding_text(settings):
    doc = parse_source(settings.vault_root / "fixtures/sample.md", settings)

    chunks = chunk_document(doc, WhitespaceTokenizer(), max_tokens=12, overlap_tokens=2)

    assert chunks[0].start_line == 11
    assert chunks[0].document.startswith("First paragraph")
    assert chunks[0].embedding_text.startswith("Source fixture\nProduct thinking\n")
    assert "Source fixture" not in chunks[0].document
    assert all(len(WhitespaceTokenizer().encode(chunk.document)) <= 12 for chunk in chunks)
    assert chunks[0].document.split()[-2:] == chunks[1].document.split()[:2]


def test_default_model_window_is_400_with_60_token_body_overlap(settings):
    tokenizer = WhitespaceTokenizer()
    source = settings.vault_root / "long.txt"
    source.write_text(" ".join(f"word{i}" for i in range(401)), encoding="utf-8")

    chunks = chunk_document(parse_source(source, settings), tokenizer)

    assert [len(tokenizer.encode(chunk.document)) for chunk in chunks] == [399, 62]
    assert chunks[0].document.split()[-60:] == chunks[1].document.split()[:60]
    assert all(len(tokenizer.encode(chunk.embedding_text)) <= 400 for chunk in chunks)


def test_embedding_text_including_long_title_and_heading_stays_within_limit(settings):
    tokenizer = WhitespaceTokenizer()
    source = settings.vault_root / "long-context.md"
    title = " ".join(f"title{i}" for i in range(180))
    heading = " ".join(f"heading{i}" for i in range(20))
    body = " ".join(f"body{i}" for i in range(250))
    source.write_text(f"---\ntitle: '{title}'\n---\n\n# {heading}\n\n{body}\n", encoding="utf-8")

    chunks = chunk_document(parse_source(source, settings), tokenizer)

    assert all(len(tokenizer.encode(chunk.embedding_text)) <= 400 for chunk in chunks)
    assert all(chunk.embedding_text.startswith(title) for chunk in chunks)


def test_empty_pdf_returns_a_skipped_no_text_document(settings):
    from pypdf import PdfWriter

    source = settings.vault_root / "empty.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with source.open("wb") as output:
        writer.write(output)

    document = parse_source(source, settings)

    assert document.status == "skipped_no_text"
    assert document.sections == ()


def test_markdown_excludes_fenced_code_blocks_and_records_line_pointers(settings):
    source = settings.vault_root / "code-blocks.md"
    source.write_text(
        "\n".join(
            [
                "---",
                "title: Code Block Test",
                "---",
                "",
                "# Overview",
                "",
                "The `inline_id` identifier stays in the sentence and the prose remains.",
                "",
                "## Implementation Details",
                "```python",
                "# Python comment",
                "def solve(x):",
                "    return x + 1",
                "```",
                "",
                "The middle explanation paragraph calls `inline_helper` to run.",
                "",
                "~~~mermaid",
                "graph TD",
                "    A --> B",
                "~~~",
                "",
                "Closing explanation paragraph.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, settings)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert doc.related_links_lines is None
    assert len(chunks) == 2
    assert chunks[0].code_blocks == ()
    assert "`inline_id`" in chunks[0].document
    assert chunks[1].heading_path == ("Overview", "Implementation Details")
    assert chunks[1].code_blocks == ("L10-L14 (python)", "L18-L21 (mermaid)")
    assert chunks[1].document == "The middle explanation paragraph calls `inline_helper` to run.\n\nClosing explanation paragraph."
    for chunk in chunks:
        assert "Python comment" not in chunk.document
        assert "Python comment" not in chunk.embedding_text
        assert "def solve" not in chunk.document
        assert "def solve" not in chunk.embedding_text
        assert "graph TD" not in chunk.document
        assert "graph TD" not in chunk.embedding_text
        assert all("Python comment" not in heading for heading in chunk.heading_path)


def test_code_only_heading_preserves_heading_chunk_with_pointer(settings):
    source = settings.vault_root / "code-only-heading.md"
    source.write_text(
        "\n".join(
            [
                "# Data Structures",
                "",
                "### Priority Queue (std::priority_queue)",
                "",
                "```cpp",
                "#include <queue>",
                "std::priority_queue<int> pq;",
                "pq.push(1);",
                "```",
                "",
                "### General Notes",
                "",
                "Maintains the heap property while popping the maximum element.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, settings)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert len(chunks) == 2
    assert chunks[0].document == "Priority Queue (std::priority_queue)"
    assert chunks[0].heading_path == ("Data Structures", "Priority Queue (std::priority_queue)")
    assert chunks[0].start_line == 3
    assert chunks[0].end_line == 3
    assert chunks[0].code_blocks == ("L5-L9 (cpp)",)
    assert "priority_queue<int> pq" not in chunks[0].embedding_text
    assert chunks[1].document == "Maintains the heap property while popping the maximum element."
    assert chunks[1].code_blocks == ()


def test_markdown_excludes_trailing_related_sections_and_keeps_official_sources(settings):
    configured = _with_vault_yaml(
        settings,
        "\n".join(
            [
                "markdown:",
                "  related_sections:",
                "    headings:",
                "      - 'Related Links'",
                "    strip_leading_numbers: true",
                "    strip_leading_prefixes: ['🔗', '🧭', '📚']",
                "    strip_trailing_suffixes: ['(Links)', '(Quick Links)']",
            ]
        )
        + "\n",
    )
    trailing_source = configured.vault_root / "trailing-links.md"
    trailing_source.write_text(
        "\n".join(
            [
                "---",
                "title: RAG Design Notes",
                "---",
                "",
                "# Core Concepts",
                "",
                "Combining retrieval and generation.",
                "",
                "## Official Sources and Scope",
                "",
                "Verified against official docs v1.2.",
                "",
                "## 5. 🔗 Personal Experience & Common Pitfalls",
                "",
                "### 5.1 Connecting to My Experience",
                "",
                "Adjusted the threshold directly in the project.",
                "",
                "",
                "## 7. 🔗 Related Links (Links)",
                "- [[Resources/other|Other Note]]",
                "",
                "### Related Sublinks",
                "- [[Daily/2026-11-16|Yesterday's Entry]]",
                "- [[Projects/alpha|Project Alpha]]",
                "- [[Areas/notes|Area Note]]",
                "",
            ]
        ),
        encoding="utf-8",
    )

    trailing_doc = parse_source(trailing_source, configured)
    trailing_chunks = chunk_document(trailing_doc, WhitespaceTokenizer())

    assert trailing_doc.related_links_lines == "L20-L26"
    assert len(trailing_chunks) == 3
    assert all(chunk.related_links_lines == "L20-L26" for chunk in trailing_chunks)
    combined = "\n".join(chunk.document for chunk in trailing_chunks)
    assert "Verified against official docs v1.2." in combined
    assert "Adjusted the threshold directly in the project." in combined
    for excluded in ("Resources/other", "Related Sublinks", "Projects/alpha"):
        assert all(excluded not in chunk.document and excluded not in chunk.embedding_text for chunk in trailing_chunks)

    dashboard_source = configured.vault_root / "dashboard.md"
    dashboard_source.write_text(
        "\n".join(
            [
                "# Vault Dashboard",
                "",
                "## 🔗 Related Links (Links)",
                "- [[hub/one|Hub 1]]",
                "- [[hub/two|Hub 2]]",
                "",
                "## Usage Principles",
                "",
                "Always record the source date.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    dashboard_doc = parse_source(dashboard_source, configured)
    dashboard_chunks = chunk_document(dashboard_doc, WhitespaceTokenizer())

    assert dashboard_doc.related_links_lines == "L3-L5"
    assert len(dashboard_chunks) == 1
    assert dashboard_chunks[0].heading_path == ("Vault Dashboard", "Usage Principles")
    assert dashboard_chunks[0].document == "Always record the source date."
    assert dashboard_chunks[0].related_links_lines == "L3-L5"
    assert "hub/one" not in dashboard_chunks[0].embedding_text


def test_markdown_fence_and_related_section_edge_cases(settings):
    configured = _with_vault_yaml(
        settings,
        "\n".join(
            [
                "markdown:",
                "  related_sections:",
                "    headings:",
                "      - 'Quick Start & Related Notes'",
                "      - 'Related Notes'",
                "    strip_leading_numbers: true",
                "    strip_leading_prefixes: ['🧭', '📚']",
                "    strip_trailing_suffixes: ['(Quick Links)']",
            ]
        )
        + "\n",
    )
    source = configured.vault_root / "edge-cases.md"
    source.write_text(
        "\n".join(
            [
                "# Document Title",                       # 1
                "````markdown",                           # 2
                "```",                                    # 3
                "# not a heading",                        # 4
                "```",                                    # 5
                "````",                                   # 6
                "",                                       # 7
                "## Unlabeled Fence",                     # 8
                "Body description.",                      # 9
                "```",                                    # 10
                "plain block",                            # 11
                "```",                                    # 12
                "",                                       # 13
                "## 🧭 Quick Start & Related Notes (Quick Links)",  # 14
                "```bash",                                # 15
                "# comment inside ignored section",       # 16
                "```",                                    # 17
                "- [[a|First Link]]",                     # 18
                "",                                       # 19
                "## 3.1 📚 Related Notes",                # 20
                "- [[b|Second Link]]",                    # 21
                "",                                       # 22
                "## Final Body",                          # 23
                "Closing paragraph.",                     # 24
                "~~~text",                                # 25 (unclosed fence at EOF)
                "unclosed line",                          # 26
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, configured)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert doc.related_links_lines == "L14-L18, L20-L21"
    assert [c.document for c in chunks] == ["Document Title", "Body description.", "Closing paragraph."]
    assert chunks[0].code_blocks == ("L2-L6 (markdown)",)
    assert chunks[1].code_blocks == ("L10-L12",)
    assert chunks[2].code_blocks == ("L25-L26 (text)",)
    assert all(c.related_links_lines == "L14-L18, L20-L21" for c in chunks)


def test_neutral_defaults_do_not_exclude_related_headings(settings):
    source = settings.vault_root / "related-links.md"
    source.write_text(
        "\n".join(
            [
                "# Note",
                "",
                "Body description.",
                "",
                "## 🔗 Related Links (Links)",
                "- [[Resources/other|Other Note]]",
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, settings)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert doc.related_links_lines is None
    assert len(chunks) == 2
    assert chunks[1].heading_path == ("Note", "🔗 Related Links (Links)")
    assert "Resources/other" in chunks[1].document


def test_related_sections_heading_patterns_and_strip_leading_numbers_false(settings):
    configured = _with_vault_yaml(
        settings,
        "\n".join(
            [
                "markdown:",
                "  related_sections:",
                "    headings: ['References']",
                "    strip_leading_numbers: false",
                "    heading_patterns:",
                "      - '^See\\s+Also$'",
                "      - '^Appendix\\s+[A-Z]$'",
            ]
        )
        + "\n",
    )
    source = configured.vault_root / "patterns.md"
    source.write_text(
        "\n".join(
            [
                "# Doc",            # 1
                "",                 # 2
                "## 1. References", # 3 - kept because strip_leading_numbers is false
                "Kept numbered.",   # 4
                "",                 # 5
                "## References",    # 6 - excluded by headings
                "- [[ref]]",        # 7
                "",                 # 8
                "## See Also",      # 9 - excluded by heading_patterns
                "- [[see]]",        # 10
                "",                 # 11
                "## Appendix B",    # 12 - excluded by heading_patterns
                "- [[app]]",        # 13
                "",                 # 14
                "## Conclusion",    # 15
                "Final text.",      # 16
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, configured)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert doc.related_links_lines == "L6-L7, L9-L10, L12-L13"
    assert [c.document for c in chunks] == ["Kept numbered.", "Final text."]
    assert chunks[0].heading_path == ("Doc", "1. References")


def test_code_blocks_include_all_keeps_code_and_ignores_hash_comments(settings):
    configured = _with_vault_yaml(
        settings,
        "\n".join(
            [
                "markdown:",
                "  code_blocks:",
                "    mode: include_all",
                "  related_sections:",
                "    headings: ['Links']",
            ]
        )
        + "\n",
    )
    source = configured.vault_root / "include-all.md"
    source.write_text(
        "\n".join(
            [
                "# Guide",                      # 1
                "",                             # 2
                "```python",                    # 3
                "# not a markdown heading",     # 4
                "",                             # 5
                "def greet():",                 # 6
                "    return 'hi'",              # 7
                "```",                          # 8
                "",                             # 9
                "## Links",                     # 10
                "```bash",                      # 11
                "# not a heading either",       # 12
                "```",                          # 13
                "- [[target]]",                 # 14
                "",                             # 15
                "## After",                     # 16
                "Closing note.",                # 17
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, configured)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert doc.related_links_lines == "L10-L14"
    assert len(chunks) == 2
    assert chunks[0].heading_path == ("Guide",)
    assert chunks[0].start_line == 3
    assert chunks[0].end_line == 8
    assert chunks[0].code_blocks == ()
    assert "# not a markdown heading" in chunks[0].document
    assert "def greet():" in chunks[0].document
    assert all("not a markdown heading" not in h for c in chunks for h in c.heading_path)
    assert chunks[1].heading_path == ("Guide", "After")
    assert chunks[1].document == "Closing note."


def test_code_blocks_language_filter_modes(settings):
    source = settings.vault_root / "lang-filter.md"
    source.write_text(
        "\n".join(
            [
                "## Impl",              # 1
                "",                     # 2
                "```python",            # 3
                "# python comment",     # 4
                "x = 1",                # 5
                "```",                  # 6
                "",                     # 7
                "```mermaid",           # 8
                "graph TD",             # 9
                "    A --> B",          # 10
                "```",                  # 11
                "",                     # 12
                "```",                  # 13
                "plain text block",     # 14
                "```",                  # 15
            ]
        ),
        encoding="utf-8",
    )

    excl_cfg = _with_vault_yaml(
        settings,
        "markdown:\n  code_blocks:\n    mode: exclude_languages\n    languages: ['MERMAID']\n",
    )
    excl_doc = parse_source(source, excl_cfg)
    assert len(excl_doc.sections) == 2
    assert "x = 1" in excl_doc.sections[0].text
    assert "# python comment" in excl_doc.sections[0].text
    assert "plain text block" in excl_doc.sections[1].text
    assert all(s.code_blocks == ("L8-L11 (mermaid)",) for s in excl_doc.sections)
    assert all("python comment" not in h for s in excl_doc.sections for h in s.heading_path)

    incl_cfg = _with_vault_yaml(
        settings,
        "markdown:\n  code_blocks:\n    mode: include_languages\n    languages: ['Python']\n",
    )
    incl_doc = parse_source(source, incl_cfg)
    assert len(incl_doc.sections) == 1
    assert "x = 1" in incl_doc.sections[0].text
    assert "graph TD" not in incl_doc.sections[0].text
    assert "plain text block" not in incl_doc.sections[0].text
    assert incl_doc.sections[0].code_blocks == ("L8-L11 (mermaid)", "L13-L15")


def test_code_only_heading_omitted_when_preserve_false(settings):
    configured = _with_vault_yaml(
        settings,
        "markdown:\n  code_blocks:\n    mode: exclude_all\n    preserve_code_only_heading: false\n",
    )
    source = configured.vault_root / "code-only.md"
    source.write_text(
        "\n".join(
            [
                "# Data Structures",
                "",
                "## Priority Queue",
                "",
                "```cpp",
                "#include <queue>",
                "```",
                "",
                "## Explanation",
                "",
                "Heap property.",
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, configured)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert len(chunks) == 1
    assert chunks[0].heading_path == ("Data Structures", "Explanation")
    assert chunks[0].document == "Heap property."


def test_metadata_aliases_custom_security_sidecar_and_empty_security_rejection(settings):
    configured = _with_vault_yaml(
        settings,
        "\n".join(
            [
                "types:",
                "  default: article",
                "metadata:",
                "  sidecar_suffix: '.custom.yaml'",
                "  fields:",
                "    title: ['subject', 'title']",
                "    document_type: ['kind', 'document_type']",
                "    security: ['visibility', 'security']",
                "    created_at: ['created', 'created_at']",
                "    modified_at: ['updated', 'modified_at']",
                "  security:",
                "    default: private",
                "    public_values: ['public', 'open']",
                "    private_values: ['private', 'confidential']",
                "  timezone: UTC",
                "  date_sources: ['frontmatter', 'filesystem']",
            ]
        )
        + "\n",
    )

    md = configured.vault_root / "aliased.md"
    md.write_text(
        "\n".join(
            [
                "---",
                "subject: Custom Title",
                "kind: memo",
                "visibility: confidential",
                "created: 2026-01-02",
                "updated: 2026-01-03T04:05:06Z",
                "---",
                "Body text.",
            ]
        ),
        encoding="utf-8",
    )
    doc = parse_source(md, configured)
    assert doc.title == "Custom Title"
    assert doc.document_type == "memo"
    assert doc.document_type_source == "frontmatter"
    assert doc.security_level == "private"
    assert doc.created_at == "2026-01-02T00:00:00+00:00"
    assert doc.modified_at == "2026-01-03T04:05:06+00:00"

    open_md = configured.vault_root / "open.md"
    open_md.write_text("---\nvisibility: open\n---\nOpen body.", encoding="utf-8")
    assert parse_source(open_md, configured).security_level == "public"

    default_md = configured.vault_root / "default.md"
    default_md.write_text("No frontmatter.", encoding="utf-8")
    default_doc = parse_source(default_md, configured)
    assert default_doc.security_level == "private"
    assert default_doc.document_type == "article"
    assert default_doc.document_type_source == "fallback"

    empty_sec = configured.vault_root / "empty-sec.md"
    empty_sec.write_text("---\nvisibility: ''\n---\nBody.", encoding="utf-8")
    with pytest.raises(ValueError, match="security"):
        parse_source(empty_sec, configured)

    list_sec = configured.vault_root / "list-sec.md"
    list_sec.write_text("---\nvisibility:\n  - private\n---\nBody.", encoding="utf-8")
    with pytest.raises(ValueError, match="security"):
        parse_source(list_sec, configured)

    txt = configured.vault_root / "note.txt"
    txt.write_text("Plain body", encoding="utf-8")
    txt.with_name("note.txt.meta.yaml").write_text("subject: Ignored\n", encoding="utf-8")
    txt.with_name("note.txt.custom.yaml").write_text(
        "subject: Sidecar Title\nvisibility: open\n", encoding="utf-8"
    )
    txt_doc = parse_source(txt, configured)
    assert txt_doc.title == "Sidecar Title"
    assert txt_doc.security_level == "public"


def test_date_sources_avoid_git_subprocess_and_guarantee_fallback(settings, monkeypatch):
    def forbid_git(*args, **kwargs):
        pytest.fail("git subprocess should not be spawned")

    monkeypatch.setattr("knowledge_mcp.documents.subprocess.run", forbid_git)

    no_git_cfg = _with_vault_yaml(
        settings,
        "metadata:\n  timezone: UTC\n  date_sources: ['frontmatter', 'filesystem']\n",
    )
    plain = no_git_cfg.vault_root / "plain.txt"
    plain.write_text("hello", encoding="utf-8")
    plain_doc = parse_source(plain, no_git_cfg)
    assert plain_doc.created_at.endswith("+00:00")
    assert plain_doc.modified_at.endswith("+00:00")

    fm_only_cfg = _with_vault_yaml(
        settings,
        "metadata:\n  timezone: UTC\n  date_sources: ['frontmatter']\n",
    )
    fm_missing_doc = parse_source(plain, fm_only_cfg)
    assert fm_missing_doc.created_at.endswith("+00:00")
    assert fm_missing_doc.modified_at.endswith("+00:00")

    default_with_both_fm = _with_vault_yaml(settings, "metadata:\n  timezone: UTC\n")
    fm_complete = default_with_both_fm.vault_root / "complete.md"
    fm_complete.write_text(
        "---\ncreated_at: 2026-02-01\nmodified_at: 2026-02-02\n---\nBody.",
        encoding="utf-8",
    )
    fm_doc = parse_source(fm_complete, default_with_both_fm)
    assert fm_doc.created_at == "2026-02-01T00:00:00+00:00"
    assert fm_doc.modified_at == "2026-02-02T00:00:00+00:00"


def test_timezone_local_utc_and_iana(settings):
    source = settings.vault_root / "tz.md"
    source.write_text("---\ncreated_at: 2026-06-15\n---\nBody.", encoding="utf-8")

    local_doc = parse_source(source, settings)
    expected_offset = datetime.now().astimezone().utcoffset()
    assert datetime.fromisoformat(local_doc.created_at).utcoffset() == expected_offset

    utc_cfg = _with_vault_yaml(settings, "metadata:\n  timezone: UTC\n")
    assert parse_source(source, utc_cfg).created_at == "2026-06-15T00:00:00+00:00"

    seoul_cfg = _with_vault_yaml(settings, "metadata:\n  timezone: Asia/Seoul\n")
    assert parse_source(source, seoul_cfg).created_at == "2026-06-15T00:00:00+09:00"


def test_discovery_and_parse_respect_extensions_and_max_file_size_mb(settings):
    configured = _with_vault_yaml(
        settings,
        "\n".join(
            [
                "discovery:",
                "  extensions: ['.md']",
                "  max_file_size_mb: 0.001",
                "types:",
                "  default: note",
                "metadata:",
                "  security:",
                "    default: private",
            ]
        )
        + "\n",
    )
    small = configured.vault_root / "small.md"
    small.write_text("ok", encoding="utf-8")
    big = configured.vault_root / "big.md"
    big.write_text("x" * 1500, encoding="utf-8")
    txt = configured.vault_root / "ignored.txt"
    txt.write_text("plain", encoding="utf-8")

    discovered = discover_sources(configured)
    assert small.resolve() in discovered
    assert big.resolve() not in discovered
    assert txt.resolve() not in discovered

    with pytest.raises(ValueError, match="unsupported source type"):
        parse_source(txt, configured)

    big_doc = parse_source(big, configured)
    assert big_doc.status == "skipped_large_file"
    assert big_doc.security_level == "private"
    assert big_doc.document_type == "note"
    assert big_doc.error == "file size exceeds 0.001MB limit"


def test_chunk_document_respects_chunking_config_options(settings):
    source = settings.vault_root / "chunking.md"
    source.write_text(
        "\n".join(
            [
                "---",
                "title: My Title",
                "---",
                "",
                "# Top",
                "",
                "## Sub",
                "",
                "First paragraph.",
                "",
                "Second paragraph.",
            ]
        ),
        encoding="utf-8",
    )
    doc = parse_source(source, settings)
    tokenizer = WhitespaceTokenizer()

    unmerged_cfg = ChunkingConfig(
        max_tokens=100,
        overlap_tokens=10,
        merge_same_heading=False,
        embedding_prefix=EmbeddingPrefixConfig(
            enabled=True,
            include_title=False,
            include_headings=True,
            heading_separator=" / ",
        ),
    )
    unmerged_chunks = chunk_document(doc, tokenizer, chunking_config=unmerged_cfg)
    assert [c.document for c in unmerged_chunks] == ["First paragraph.", "Second paragraph."]
    assert unmerged_chunks[0].embedding_text == "Top / Sub\nFirst paragraph."
    assert "My Title" not in unmerged_chunks[0].embedding_text

    no_prefix_cfg = ChunkingConfig(
        max_tokens=100,
        overlap_tokens=10,
        merge_same_heading=True,
        embedding_prefix=EmbeddingPrefixConfig(enabled=False),
    )
    no_prefix_chunks = chunk_document(doc, tokenizer, chunking_config=no_prefix_cfg)
    assert len(no_prefix_chunks) == 1
    assert no_prefix_chunks[0].document == "First paragraph.\n\nSecond paragraph."
    assert no_prefix_chunks[0].embedding_text == no_prefix_chunks[0].document

    title_only_cfg = ChunkingConfig(
        embedding_prefix=EmbeddingPrefixConfig(
            enabled=True,
            include_title=True,
            include_headings=False,
        )
    )
    title_only_chunks = chunk_document(doc, tokenizer, chunking_config=title_only_cfg)
    assert title_only_chunks[0].embedding_text == "My Title\nFirst paragraph.\n\nSecond paragraph."

    long_source = settings.vault_root / "chunking-window.txt"
    long_source.write_text(" ".join(f"w{i}" for i in range(15)), encoding="utf-8")
    long_doc = parse_source(long_source, settings)
    window_cfg = ChunkingConfig(
        max_tokens=10,
        overlap_tokens=2,
        embedding_prefix=EmbeddingPrefixConfig(enabled=False),
    )
    window_chunks = chunk_document(long_doc, tokenizer, chunking_config=window_cfg)
    assert [len(tokenizer.encode(c.document)) for c in window_chunks] == [10, 7]
    assert window_chunks[0].document.split()[-2:] == ["w8", "w9"]
    assert window_chunks[1].document.split()[:2] == ["w8", "w9"]
