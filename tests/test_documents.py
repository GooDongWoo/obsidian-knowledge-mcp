from pathlib import Path
import shutil
import subprocess

import pytest

from knowledge_mcp.config import Settings
from knowledge_mcp.documents import chunk_document, discover_sources, parse_source


FIXTURES = Path(__file__).parent / "fixtures"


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
    doc = parse_source(settings.vault_root / "fixtures/sample.md", settings)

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
    source = settings.vault_root / "note.txt"
    source.write_text("Text", encoding="utf-8")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 5)

    monkeypatch.setattr("knowledge_mcp.documents.subprocess.run", timeout)

    doc = parse_source(source, settings)

    assert doc.created_at.endswith("+09:00")
    assert doc.modified_at.endswith("+09:00")


def test_sidecar_metadata_overrides_path_rule_and_unknown_security_rejects(settings):
    source = settings.vault_root / "10_Daily" / "entry.txt"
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
    source = settings.vault_root / "10_Daily" / "entry.txt"
    source.parent.mkdir(parents=True)
    source.write_text("Daily note", encoding="utf-8")
    (settings.project_root / ".knowledge-types.yaml").write_text(
        "types:\n  diary:\n    paths:\n      - '10_Daily/**'\n", encoding="utf-8"
    )

    doc = parse_source(source, settings)

    assert doc.document_type == "diary"
    assert doc.document_type_source == "path_rule"


def test_unconfigured_korean_filename_falls_back_to_other_without_hardcoded_inference(settings):
    for name in ("수상-notes.txt", "경험-retro.txt", "아이디어-memo.txt", "브레인스토밍.txt"):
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
                "title: 코드 블록 테스트",
                "---",
                "",
                "# 개요",
                "",
                "문장 안의 `inline_id` 식별자는 유지되고 설명 산문도 남는다.",
                "",
                "## 구현 세부",
                "```python",
                "# 파이썬 주석",
                "def solve(x):",
                "    return x + 1",
                "```",
                "",
                "중간 설명 문단은 `inline_helper`를 호출해 동작한다.",
                "",
                "~~~mermaid",
                "graph TD",
                "    A --> B",
                "~~~",
                "",
                "마무리 설명 문단.",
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
    assert chunks[1].heading_path == ("개요", "구현 세부")
    assert chunks[1].code_blocks == ("L10-L14 (python)", "L18-L21 (mermaid)")
    assert chunks[1].document == "중간 설명 문단은 `inline_helper`를 호출해 동작한다.\n\n마무리 설명 문단."
    for chunk in chunks:
        assert "파이썬 주석" not in chunk.document
        assert "파이썬 주석" not in chunk.embedding_text
        assert "def solve" not in chunk.document
        assert "def solve" not in chunk.embedding_text
        assert "graph TD" not in chunk.document
        assert "graph TD" not in chunk.embedding_text
        assert all("파이썬 주석" not in heading for heading in chunk.heading_path)


def test_code_only_heading_preserves_heading_chunk_with_pointer(settings):
    source = settings.vault_root / "code-only-heading.md"
    source.write_text(
        "\n".join(
            [
                "# 자료구조",
                "",
                "### 우선순위 큐 (std::priority_queue)",
                "",
                "```cpp",
                "#include <queue>",
                "std::priority_queue<int> pq;",
                "pq.push(1);",
                "```",
                "",
                "### 일반 설명",
                "",
                "힙 속성을 유지하며 최댓값을 꺼낸다.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, settings)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert len(chunks) == 2
    assert chunks[0].document == "우선순위 큐 (std::priority_queue)"
    assert chunks[0].heading_path == ("자료구조", "우선순위 큐 (std::priority_queue)")
    assert chunks[0].start_line == 3
    assert chunks[0].end_line == 3
    assert chunks[0].code_blocks == ("L5-L9 (cpp)",)
    assert "priority_queue<int> pq" not in chunks[0].embedding_text
    assert chunks[1].document == "힙 속성을 유지하며 최댓값을 꺼낸다."
    assert chunks[1].code_blocks == ()


def test_markdown_excludes_trailing_related_sections_and_keeps_official_sources(settings):
    trailing_source = settings.vault_root / "trailing-links.md"
    trailing_source.write_text(
        "\n".join(
            [
                "---",
                "title: RAG 설계 노트",
                "---",
                "",
                "# 핵심 개념",
                "",
                "검색과 생성의 결합 원리.",
                "",
                "## 공식 출처와 확인 범위",
                "",
                "공식 문서 v1.2 기준 확인 완료.",
                "",
                "## 5. 🔗 내 경험 연결 & 흔한 오해",
                "",
                "### 5.1 내 경험과 연결하기",
                "",
                "프로젝트에서 임계값을 직접 조정했다.",
                "",
                "",
                "## 7. 🔗 연결된 지식 (Links)",
                "- [[40_Resources/other|다른 노트]]",
                "",
                "### 관련 하위",
                "- [[10_Daily/2026-11-16|어제 일기]]",
                "- [[20_Projects/alpha|알파 프로젝트]]",
                "- [[30_Areas/notes|영역 노트]]",
                "",
            ]
        ),
        encoding="utf-8",
    )

    trailing_doc = parse_source(trailing_source, settings)
    trailing_chunks = chunk_document(trailing_doc, WhitespaceTokenizer())

    assert trailing_doc.related_links_lines == "L20-L26"
    assert len(trailing_chunks) == 3
    assert all(chunk.related_links_lines == "L20-L26" for chunk in trailing_chunks)
    combined = "\n".join(chunk.document for chunk in trailing_chunks)
    assert "공식 문서 v1.2 기준 확인 완료." in combined
    assert "프로젝트에서 임계값을 직접 조정했다." in combined
    for excluded in ("40_Resources/other", "관련 하위", "20_Projects/alpha"):
        assert all(excluded not in chunk.document and excluded not in chunk.embedding_text for chunk in trailing_chunks)

    dashboard_source = settings.vault_root / "dashboard.md"
    dashboard_source.write_text(
        "\n".join(
            [
                "# 볼트 대시보드",
                "",
                "## 🔗 연결된 지식 (Links)",
                "- [[hub/one|허브 1]]",
                "- [[hub/two|허브 2]]",
                "",
                "## 사용 원칙",
                "",
                "출처 날짜를 항상 기록한다.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    dashboard_doc = parse_source(dashboard_source, settings)
    dashboard_chunks = chunk_document(dashboard_doc, WhitespaceTokenizer())

    assert dashboard_doc.related_links_lines == "L3-L5"
    assert len(dashboard_chunks) == 1
    assert dashboard_chunks[0].heading_path == ("볼트 대시보드", "사용 원칙")
    assert dashboard_chunks[0].document == "출처 날짜를 항상 기록한다."
    assert dashboard_chunks[0].related_links_lines == "L3-L5"
    assert "hub/one" not in dashboard_chunks[0].embedding_text


def test_markdown_fence_and_related_section_edge_cases(settings):
    source = settings.vault_root / "edge-cases.md"
    source.write_text(
        "\n".join(
            [
                "# 문서 제목",                          # 1
                "````markdown",                         # 2
                "```",                                  # 3
                "# not a heading",                      # 4
                "```",                                  # 5
                "````",                                 # 6
                "",                                     # 7
                "## 무언어 펜스",                        # 8
                "본문 설명.",                            # 9
                "```",                                  # 10
                "plain block",                          # 11
                "```",                                  # 12
                "",                                     # 13
                "## 🧭 시작 위치 및 관련 문서 (Quick Links)", # 14
                "```bash",                              # 15
                "# comment inside ignored section",     # 16
                "```",                                  # 17
                "- [[a|첫 링크]]",                       # 18
                "",                                     # 19
                "## 3.1 📚 관련 문서",                   # 20
                "- [[b|둘째 링크]]",                     # 21
                "",                                     # 22
                "## 마지막 본문",                        # 23
                "끝 단락.",                              # 24
                "~~~text",                              # 25 (unclosed fence at EOF)
                "unclosed line",                        # 26
            ]
        ),
        encoding="utf-8",
    )

    doc = parse_source(source, settings)
    chunks = chunk_document(doc, WhitespaceTokenizer())

    assert doc.related_links_lines == "L14-L18, L20-L21"
    assert [c.document for c in chunks] == ["문서 제목", "본문 설명.", "끝 단락."]
    assert chunks[0].code_blocks == ("L2-L6 (markdown)",)
    assert chunks[1].code_blocks == ("L10-L12",)
    assert chunks[2].code_blocks == ("L25-L26 (text)",)
    assert all(c.related_links_lines == "L14-L18, L20-L21" for c in chunks)
