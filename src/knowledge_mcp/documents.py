"""Discovery, parsing, and chunking for local Vault sources."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pathspec
from pypdf import PdfReader
import yaml

from .config import Settings, _load_env_file
from .vault_config import (
    ChunkingConfig,
    EmbeddingPrefixConfig,
    MarkdownConfig,
    MetadataConfig,
    MetadataFieldsConfig,
    TypesConfig,
    VaultConfig,
)


# Retained temporarily until Task 5 updates search.py to use VaultConfig.metadata.tzinfo.
SEOUL = timezone(timedelta(hours=9))
SOURCE_SUFFIXES = {".md", ".txt", ".pdf"}
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
MAX_FILE_SIZE_BYTES = 30 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Section:
    text: str
    start_line: int | None = None
    end_line: int | None = None
    heading_path: tuple[str, ...] = ()
    page: int | None = None
    paragraph_index: int | None = None
    code_blocks: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SourceDocument:
    path: Path
    source_path: str
    title: str
    document_type: str
    document_type_source: str
    file_type: str
    security_level: str
    created_at: str
    modified_at: str
    sections: tuple[Section, ...]
    status: str = "ready"
    error: str | None = None
    related_links_lines: str | None = None


@dataclass(frozen=True, slots=True)
class Chunk:
    source_path: str
    document: str
    embedding_text: str
    chunk_index: int
    document_type: str
    document_type_source: str
    file_type: str
    security_level: str
    created_at: str
    modified_at: str
    heading_path: tuple[str, ...] = ()
    start_line: int | None = None
    end_line: int | None = None
    page: int | None = None
    paragraph_index: int | None = None
    code_blocks: tuple[str, ...] = ()
    related_links_lines: str | None = None


def discover_sources(settings: Settings) -> list[Path]:
    """Return readable, supported files inside the Vault and outside ignores."""
    vault_cfg = settings.vault_config or VaultConfig.default()
    discovery = vault_cfg.discovery
    root = settings.vault_root.resolve()
    spec = _ignore_spec(settings.project_root)
    sources: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in discovery.extensions:
            continue
        try:
            resolved = path.resolve(strict=True)
            if resolved.stat().st_size > discovery.max_file_size_bytes:
                continue
            relative = resolved.relative_to(root)
            with resolved.open("rb"):
                pass
        except (OSError, ValueError):
            continue
        if not spec.match_file(relative.as_posix()):
            sources.append(resolved)
    return sorted(sources, key=lambda item: item.as_posix())


def parse_source(path: Path, settings: Settings) -> SourceDocument:
    """Parse one supported source without allowing it to escape the Vault."""
    vault_cfg = settings.vault_config or VaultConfig.default()
    discovery = vault_cfg.discovery
    types_cfg = vault_cfg.types
    markdown_cfg = vault_cfg.markdown
    metadata_cfg = vault_cfg.metadata

    root = settings.vault_root.resolve()
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("source path must be inside the Vault") from exc
    if resolved.suffix.lower() not in discovery.extensions:
        raise ValueError(f"unsupported source type: {resolved.suffix}")

    file_type = resolved.suffix.lower().lstrip(".")
    if resolved.stat().st_size > discovery.max_file_size_bytes:
        document_type, document_type_source = types_cfg.classify(relative.as_posix())
        created_at, modified_at = _dates(resolved, {}, root, relative, metadata_cfg)
        return SourceDocument(
            path=resolved,
            source_path=relative.as_posix(),
            title=resolved.stem,
            document_type=document_type,
            document_type_source=document_type_source,
            file_type=file_type,
            security_level=metadata_cfg.security.default,
            created_at=created_at,
            modified_at=modified_at,
            sections=(),
            status="skipped_large_file",
            error=f"file size exceeds {discovery.max_file_size_mb:g}MB limit",
        )

    raw_text = ""
    metadata: dict[str, Any] = {}
    sections: tuple[Section, ...]
    related_links_lines: str | None = None
    status = "ready"
    error = None
    if file_type == "md":
        raw_text = resolved.read_text(encoding="utf-8")
        metadata, body_start = _frontmatter(raw_text)
        sections, related_links_lines = _markdown_sections(
            raw_text.splitlines(), body_start, markdown_cfg
        )
        metadata_source = "frontmatter"

    elif file_type == "txt":
        raw_text = resolved.read_text(encoding="utf-8")
        metadata = _sidecar_metadata(resolved, metadata_cfg.sidecar_suffix)
        sections = _text_sections(raw_text.splitlines())
        metadata_source = "sidecar"
    else:
        metadata = _sidecar_metadata(resolved, metadata_cfg.sidecar_suffix)
        metadata_source = "sidecar"
        try:
            sections = _pdf_sections(resolved)
        except Exception as exc:  # pypdf exposes several file-format exceptions.
            sections = ()
            status = "skipped_error"
            error = str(exc)
        if status == "ready" and not sections:
            status = "skipped_no_text"

    document_type, document_type_source = _document_type(
        metadata,
        metadata_source,
        relative.as_posix(),
        types_cfg,
        metadata_cfg.fields,
    )
    security_level = _security_level(metadata, metadata_cfg)
    created_at, modified_at = _dates(resolved, metadata, root, relative, metadata_cfg)
    raw_title = metadata_cfg.fields.first_value(metadata, "title")
    title = str(raw_title) if raw_title is not None else resolved.stem
    return SourceDocument(
        path=resolved,
        source_path=relative.as_posix(),
        title=title,
        document_type=document_type,
        document_type_source=document_type_source,
        file_type=file_type,
        security_level=security_level,
        created_at=created_at,
        modified_at=modified_at,
        sections=sections,
        status=status,
        error=error,
        related_links_lines=related_links_lines,
    )


def chunk_document(
    document: SourceDocument,
    tokenizer: Any,
    max_tokens: int | None = None,
    overlap_tokens: int | None = None,
    *,
    chunking_config: ChunkingConfig | None = None,
) -> list[Chunk]:
    """Split document text at section boundaries before token windows."""
    cfg = chunking_config or ChunkingConfig()
    eff_max = cfg.max_tokens if max_tokens is None else max_tokens
    eff_overlap = cfg.overlap_tokens if overlap_tokens is None else overlap_tokens
    if eff_max < 1 or eff_overlap < 0 or eff_overlap >= eff_max:
        raise ValueError("require max_tokens > overlap_tokens >= 0")
    chunks: list[Chunk] = []
    groups = _section_groups(
        document.sections,
        tokenizer,
        eff_max,
        document.file_type,
        merge_same_heading=cfg.merge_same_heading,
    )
    for group in groups:
        prefix, content_max_tokens = _embedding_prefix(
            tokenizer,
            document.title,
            group.heading_path,
            eff_max,
            prefix_config=cfg.embedding_prefix,
        )
        effective_overlap = min(eff_overlap, content_max_tokens - 1)
        tokens = list(tokenizer.encode(group.text))
        for start in range(0, len(tokens), content_max_tokens - effective_overlap):
            end = min(start + content_max_tokens, len(tokens))
            text = (
                group.text
                if start == 0 and end == len(tokens)
                else _decode(tokenizer, tokens[start:end])
            )
            chunks.append(
                Chunk(
                    source_path=document.source_path,
                    document=text,
                    embedding_text=_embedding_text(tokenizer, prefix, text, eff_max),
                    chunk_index=len(chunks),
                    document_type=document.document_type,
                    document_type_source=document.document_type_source,
                    file_type=document.file_type,
                    security_level=document.security_level,
                    created_at=document.created_at,
                    modified_at=document.modified_at,
                    heading_path=group.heading_path,
                    start_line=group.start_line,
                    end_line=group.end_line,
                    page=group.page,
                    paragraph_index=group.paragraph_index,
                    code_blocks=group.code_blocks,
                    related_links_lines=document.related_links_lines,
                )
            )
            if end == len(tokens):
                break
    return chunks


def _ignore_spec(root: Path) -> pathspec.PathSpec:
    _load_env_file(root)
    lines: list[str] = []
    # 1. Base project .knowledgeignore
    ignore_file = root / ".knowledgeignore"
    if ignore_file.is_file():
        lines.extend(ignore_file.read_text(encoding="utf-8").splitlines())

    # 2. Local ignore file if present
    local_ignore = root / ".knowledgeignore.local"
    if local_ignore.is_file():
        lines.extend(local_ignore.read_text(encoding="utf-8").splitlines())

    # 3. Environment / .env variable KNOWLEDGE_EXTRA_IGNORES
    extra_ignores = os.environ.get("KNOWLEDGE_EXTRA_IGNORES", "")
    if extra_ignores:
        delimiter = ";" if ";" in extra_ignores else ("\n" if "\n" in extra_ignores else ",")
        for pattern in extra_ignores.split(delimiter):
            pattern = pattern.strip()
            if pattern:
                lines.append(pattern)

    return pathspec.PathSpec.from_lines("gitwildmatch", lines)


def _frontmatter(text: str) -> tuple[dict[str, Any], int]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, 0
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            loaded = yaml.safe_load("\n".join(lines[1:index])) or {}
            if not isinstance(loaded, dict):
                raise ValueError("frontmatter must be a mapping")
            return loaded, index + 1
    return {}, 0


def _sidecar_metadata(path: Path, sidecar_suffix: str = ".meta.yaml") -> dict[str, Any]:
    sidecar = path.with_name(path.name + sidecar_suffix)
    if not sidecar.is_file():
        return {}
    loaded = yaml.safe_load(sidecar.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise ValueError("sidecar metadata must be a mapping")
    return loaded


def _markdown_sections(
    lines: list[str],
    body_start: int,
    markdown_cfg: MarkdownConfig | None = None,
) -> tuple[tuple[Section, ...], str | None]:
    cfg = markdown_cfg or MarkdownConfig()
    code_blocks_cfg = cfg.code_blocks
    related_cfg = cfg.related_sections

    headings: list[str] = []
    sections: list[Section] = []
    span_sections: list[Section] = []
    span_code_blocks: list[str] = []
    paragraph: list[str] = []
    start_line: int | None = None
    current_heading_line: int | None = None

    fence_char: str | None = None
    fence_len = 0
    fence_lang = ""
    fence_start = 0
    fence_excluded = True

    ignored_related_level: int | None = None
    related_start: int | None = None
    related_last_nonempty: int | None = None
    related_ranges: list[str] = []

    def flush_paragraph(end_line: int) -> None:
        nonlocal paragraph, start_line
        text = "\n".join(paragraph).strip()
        if text and start_line is not None:
            span_sections.append(Section(text, start_line, end_line, tuple(headings)))
        paragraph, start_line = [], None

    def flush_span(end_line: int) -> None:
        nonlocal span_sections, span_code_blocks
        flush_paragraph(end_line)
        blocks = tuple(span_code_blocks)
        if span_sections:
            sections.extend(
                replace(section, code_blocks=blocks) if blocks else section
                for section in span_sections
            )
        elif (
            code_blocks_cfg.preserve_code_only_heading
            and blocks
            and headings
            and current_heading_line is not None
        ):
            sections.append(
                Section(
                    headings[-1],
                    current_heading_line,
                    current_heading_line,
                    tuple(headings),
                    code_blocks=blocks,
                )
            )
        span_sections = []
        span_code_blocks = []

    def format_fence(end_line: int) -> str:
        pointer = f"L{fence_start}-L{end_line}"
        return f"{pointer} ({fence_lang})" if fence_lang else pointer

    def close_ignored_related() -> None:
        nonlocal ignored_related_level, related_start, related_last_nonempty
        if ignored_related_level is not None and related_start is not None and related_last_nonempty is not None:
            related_ranges.append(f"L{related_start}-L{related_last_nonempty}")
        ignored_related_level = None
        related_start = None
        related_last_nonempty = None

    for line_number, line in enumerate(lines, start=1):
        if line_number <= body_start:
            continue

        if fence_char is not None:
            if ignored_related_level is not None:
                if line.strip():
                    related_last_nonempty = line_number
            elif not fence_excluded:
                paragraph.append(line)
            if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
                if ignored_related_level is None and fence_excluded:
                    span_code_blocks.append(format_fence(line_number))
                fence_char = None
                fence_len = 0
                fence_lang = ""
                fence_start = 0
                fence_excluded = True
            continue

        fence_match = FENCE_OPEN.match(line)
        if fence_match:
            marker, rest = fence_match.group(1), fence_match.group(2)
            # Backtick fences cannot carry backticks in the info string per CommonMark.
            if marker[0] != "`" or "`" not in rest:
                fence_char = marker[0]
                fence_len = len(marker)
                tokens = rest.strip().split()
                fence_lang = tokens[0] if tokens else ""
                fence_start = line_number
                fence_excluded = code_blocks_cfg.should_exclude(fence_lang)
                if ignored_related_level is not None:
                    related_last_nonempty = line_number
                elif fence_excluded:
                    flush_paragraph(line_number - 1)
                else:
                    if start_line is None:
                        start_line = line_number
                    paragraph.append(line)
                continue

        match = HEADING.match(line)
        if ignored_related_level is not None:
            if match and len(match.group(1)) <= ignored_related_level:
                close_ignored_related()
            else:
                if line.strip():
                    related_last_nonempty = line_number
                continue

        if match:
            flush_span(line_number - 1)
            level, heading = len(match.group(1)), match.group(2).strip()
            if related_cfg.is_related_heading(heading):
                ignored_related_level = level
                related_start = line_number
                related_last_nonempty = line_number
                continue
            headings[level - 1 :] = [heading]
            current_heading_line = line_number
        elif line.strip():
            if start_line is None:
                start_line = line_number
            paragraph.append(line)
        else:
            flush_paragraph(line_number - 1)

    if fence_char is not None and ignored_related_level is None and fence_excluded:
        span_code_blocks.append(format_fence(len(lines)))
    if ignored_related_level is not None:
        close_ignored_related()
    else:
        flush_span(len(lines))

    related_links_lines = ", ".join(related_ranges) if related_ranges else None
    return tuple(sections), related_links_lines


def _text_sections(lines: list[str]) -> tuple[Section, ...]:
    sections: list[Section] = []
    paragraph: list[str] = []
    start_line: int | None = None

    def flush(end_line: int) -> None:
        nonlocal paragraph, start_line
        text = "\n".join(paragraph).strip()
        if text and start_line is not None:
            sections.append(Section(text, start_line, end_line))
        paragraph, start_line = [], None

    for line_number, line in enumerate(lines, start=1):
        if line.strip():
            if start_line is None:
                start_line = line_number
            paragraph.append(line)
        else:
            flush(line_number - 1)
    flush(len(lines))
    return tuple(sections)


def _pdf_sections(path: Path) -> tuple[Section, ...]:
    sections: list[Section] = []
    for page_number, page in enumerate(PdfReader(path).pages, start=1):
        text = page.extract_text() or ""
        for paragraph_index, paragraph in enumerate(re.split(r"\n\s*\n", text), start=1):
            stripped = paragraph.strip()
            if stripped:
                sections.append(Section(stripped, page=page_number, paragraph_index=paragraph_index))
    return tuple(sections)


def _document_type(
    metadata: dict[str, Any],
    metadata_source: str,
    relative_path: str,
    types_cfg: TypesConfig,
    fields_cfg: MetadataFieldsConfig,
) -> tuple[str, str]:
    explicit = fields_cfg.first_value(metadata, "document_type")
    if explicit is not None:
        return str(explicit), metadata_source
    return types_cfg.classify(relative_path)


def _security_level(metadata: dict[str, Any], metadata_cfg: MetadataConfig) -> str:
    # Check key presence and non-None explicitly so "" or invalid non-strings still hit resolve().
    for key in metadata_cfg.fields.security:
        if key in metadata and metadata[key] is not None:
            return metadata_cfg.security.resolve(metadata[key])
    return metadata_cfg.security.default


def _dates(
    path: Path,
    metadata: dict[str, Any],
    root: Path,
    relative: Path,
    metadata_cfg: MetadataConfig,
) -> tuple[str, str]:
    tz = metadata_cfg.tzinfo
    created: str | None = None
    modified: str | None = None

    def fill_from_filesystem() -> None:
        nonlocal created, modified
        stat = path.stat()
        if created is None:
            created = _normalise_date(datetime.fromtimestamp(stat.st_ctime, tz), tz)
        if modified is None:
            modified = _normalise_date(datetime.fromtimestamp(stat.st_mtime, tz), tz)

    for source in metadata_cfg.date_sources:
        if created is not None and modified is not None:
            break
        if source == "frontmatter":
            if created is None:
                created = _normalise_date(
                    metadata_cfg.fields.first_value(metadata, "created_at"), tz
                )
            if modified is None:
                modified = _normalise_date(
                    metadata_cfg.fields.first_value(metadata, "modified_at"), tz
                )
        elif source == "git":
            if created is None or modified is None:
                git_created, git_modified = _git_dates(root, relative, tz)
                if created is None:
                    created = git_created
                if modified is None:
                    modified = git_modified
        elif source == "filesystem":
            fill_from_filesystem()

    if created is None or modified is None:
        fill_from_filesystem()

    assert created is not None and modified is not None
    return created, modified


def _git_dates(root: Path, relative: Path, tz: tzinfo) -> tuple[str | None, str | None]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "log", "--follow", "--format=%aI", "--", relative.as_posix()],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creationflags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    dates = [_normalise_date(item, tz) for item in completed.stdout.splitlines() if item]
    return (dates[-1], dates[0]) if dates else (None, None)


def _normalise_date(value: Any, tz: tzinfo) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, datetime.min.time())
    else:
        raw = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class _SectionGroup:
    text: str
    start_line: int | None
    end_line: int | None
    heading_path: tuple[str, ...]
    page: int | None
    paragraph_index: int | None
    code_blocks: tuple[str, ...] = ()


def _section_groups(
    sections: tuple[Section, ...],
    tokenizer: Any,
    max_tokens: int,
    file_type: str,
    *,
    merge_same_heading: bool = True,
) -> list[_SectionGroup]:
    groups: list[_SectionGroup] = []
    for section in sections:
        if (
            merge_same_heading
            and groups
            and file_type != "pdf"
            and groups[-1].heading_path == section.heading_path
            and len(tokenizer.encode(groups[-1].text)) + len(tokenizer.encode(section.text)) <= max_tokens
        ):
            previous = groups.pop()
            groups.append(
                _SectionGroup(
                    previous.text + "\n\n" + section.text,
                    previous.start_line,
                    section.end_line,
                    previous.heading_path,
                    None,
                    None,
                    tuple(dict.fromkeys((*previous.code_blocks, *section.code_blocks))),
                )
            )
        else:
            groups.append(
                _SectionGroup(
                    section.text,
                    section.start_line,
                    section.end_line,
                    section.heading_path,
                    section.page,
                    section.paragraph_index,
                    section.code_blocks,
                )
            )
    return groups


def _decode(tokenizer: Any, tokens: list[Any]) -> str:
    return tokenizer.decode(tokens).strip()


def _embedding_prefix(
    tokenizer: Any,
    title: str,
    heading_path: tuple[str, ...],
    max_tokens: int,
    *,
    prefix_config: EmbeddingPrefixConfig | None = None,
) -> tuple[str, int]:
    cfg = prefix_config or EmbeddingPrefixConfig()
    if not cfg.enabled:
        return "", max_tokens
    parts: list[str] = []
    if cfg.include_title and title:
        parts.append(title)
    if cfg.include_headings and heading_path:
        parts.append(cfg.heading_separator.join(heading_path))
    prefix = "\n".join(parts)
    if not prefix:
        return "", max_tokens
    prefix_tokens = list(tokenizer.encode(prefix))
    reserved = min(len(prefix_tokens), max_tokens - 1)
    if reserved < len(prefix_tokens):
        prefix = _decode(tokenizer, prefix_tokens[:reserved])
    return prefix, max_tokens - reserved


def _embedding_text(tokenizer: Any, prefix: str, text: str, max_tokens: int) -> str:
    embedding = "\n".join(part for part in (prefix, text) if part)
    tokens = list(tokenizer.encode(embedding))
    return embedding if len(tokens) <= max_tokens else _decode(tokenizer, tokens[:max_tokens])
