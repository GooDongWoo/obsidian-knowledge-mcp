"""Immutable Vault configuration schema and strict YAML loader."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pathspec
import yaml


CONFIG_FILENAME = ".knowledge.yaml"
SUPPORTED_EXTENSIONS = frozenset({".md", ".txt", ".pdf"})
VALID_CODE_BLOCK_MODES = frozenset(
    {
        "exclude_all",
        "include_all",
        "exclude_languages",
        "include_languages",
    }
)
VALID_DATE_SOURCES = frozenset({"frontmatter", "git", "filesystem"})

_VALID_SECURITY_DEFAULTS = frozenset({"public", "private"})
_VALID_CONFIG_SOURCES = frozenset({"defaults", "file", "custom_file"})
_METADATA_FIELD_NAMES = frozenset(
    {"title", "document_type", "security", "created_at", "modified_at"}
)
_ROOT_KEYS = frozenset(
    {"discovery", "types", "markdown", "metadata", "chunking", "retrieval"}
)
_DISCOVERY_KEYS = frozenset({"extensions", "max_file_size_mb"})
_TYPES_KEYS = frozenset({"default", "rules"})
_TYPE_RULE_KEYS = frozenset({"paths"})
_MARKDOWN_KEYS = frozenset({"code_blocks", "related_sections"})
_CODE_BLOCKS_KEYS = frozenset({"mode", "languages", "preserve_code_only_heading"})
_RELATED_SECTIONS_KEYS = frozenset(
    {
        "headings",
        "strip_leading_numbers",
        "strip_leading_prefixes",
        "strip_trailing_suffixes",
        "heading_patterns",
    }
)
_METADATA_KEYS = frozenset(
    {"sidecar_suffix", "fields", "security", "timezone", "date_sources"}
)
_METADATA_SECURITY_KEYS = frozenset({"default", "public_values", "private_values"})
_CHUNKING_KEYS = frozenset(
    {"max_tokens", "overlap_tokens", "merge_same_heading", "embedding_prefix"}
)
_EMBEDDING_PREFIX_KEYS = frozenset(
    {"enabled", "include_title", "include_headings", "heading_separator"}
)
_RETRIEVAL_KEYS = frozenset(
    {
        "prefetch_limit",
        "rerank_candidates",
        "max_chunks_per_source",
        "default_limit",
        "max_limit",
        "bm25",
    }
)
_BM25_KEYS = frozenset({"tokenizer", "language"})

_FIXED_OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")
_LEADING_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s*")
_LEADING_WS_AND_VS_RE = re.compile(r"^[\s\ufe0f]+")


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _require_int(value: Any, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _require_non_empty_str(value: Any, name: str, *, strip: bool = True) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip() if strip else value


def _require_str_tuple(
    value: Any,
    name: str,
    *,
    strip: bool = True,
    lower: bool = False,
    non_empty_sequence: bool = False,
    deduplicate: bool = True,
) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)):
        raise ValueError(f"{name} must be a list of strings")
    items: list[str] = []
    for entry in value:
        text = _require_non_empty_str(entry, f"{name} entries", strip=strip)
        if lower:
            text = text.lower()
        items.append(text)
    if non_empty_sequence and not items:
        raise ValueError(f"{name} must not be empty")
    if deduplicate:
        return tuple(dict.fromkeys(items))
    return tuple(items)


def _normalize_field_aliases(value: Any, name: str) -> tuple[str, ...]:
    if isinstance(value, str):
        return (_require_non_empty_str(value, name),)
    return _require_str_tuple(value, name, non_empty_sequence=True)


def _resolve_timezone(value: str) -> tzinfo:
    if value == "local":
        local_tz = datetime.now().astimezone().tzinfo
        if local_tz is None:
            raise ValueError("unable to determine local timezone")
        return local_tz
    if value in ("UTC", "Z"):
        return timezone.utc
    offset_match = _FIXED_OFFSET_RE.match(value)
    if offset_match:
        sign, hh_str, mm_str = offset_match.groups()
        hours, minutes = int(hh_str), int(mm_str)
        if hours > 23 or minutes > 59:
            raise ValueError(f"invalid timezone offset: {value!r}")
        delta = timedelta(hours=hours, minutes=minutes)
        if sign == "-":
            delta = -delta
        return timezone(delta)
    if value.startswith(("+", "-")):
        raise ValueError(f"invalid timezone offset: {value!r}")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"invalid timezone: {value!r}") from exc


def _check_mapping(raw: Any, path: str, *, allow_none: bool = False) -> Mapping[str, Any]:
    if raw is None:
        if allow_none:
            return {}
        raise ValueError(f"{path} must be a mapping, got null")
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must be a mapping, got {type(raw).__name__}")
    non_str = [key for key in raw if not isinstance(key, str)]
    if non_str:
        raise ValueError(f"{path} keys must be strings, got {non_str!r}")
    return raw


def _reject_unknown_keys(
    mapping: Mapping[str, Any], allowed: frozenset[str], path: str
) -> None:
    unknown = sorted(set(mapping.keys()) - allowed)
    if unknown:
        formatted = ", ".join(repr(key) for key in unknown)
        raise ValueError(f"unknown key(s) in {path}: {formatted}")


@dataclass(frozen=True, slots=True)
class DiscoveryConfig:
    """Source file discovery filters and size limit."""

    extensions: tuple[str, ...] = (".md", ".txt", ".pdf")
    max_file_size_mb: float = 30.0

    def __post_init__(self) -> None:
        raw_exts = _require_str_tuple(
            self.extensions,
            "discovery.extensions",
            strip=True,
            lower=True,
            non_empty_sequence=True,
            deduplicate=False,
        )
        normalized_exts: list[str] = []
        for ext in raw_exts:
            normalized = ext if ext.startswith(".") else f".{ext}"
            if normalized not in SUPPORTED_EXTENSIONS:
                raise ValueError(
                    f"unsupported extension in discovery.extensions: {ext!r}; "
                    f"supported: {sorted(SUPPORTED_EXTENSIONS)}"
                )
            normalized_exts.append(normalized)
        object.__setattr__(self, "extensions", tuple(dict.fromkeys(normalized_exts)))

        if isinstance(self.max_file_size_mb, bool) or not isinstance(
            self.max_file_size_mb, (int, float)
        ):
            raise ValueError("discovery.max_file_size_mb must be a positive number")
        size_mb = float(self.max_file_size_mb)
        if not (0.0 < size_mb < float("inf")):
            raise ValueError("discovery.max_file_size_mb must be a positive finite number")
        object.__setattr__(self, "max_file_size_mb", size_mb)

    @property
    def max_file_size_bytes(self) -> int:
        return int(self.max_file_size_mb * 1024 * 1024)


@dataclass(frozen=True, slots=True)
class TypeRule:
    """Compiled gitwildmatch path rule for classifying a document_type."""

    name: str
    paths: tuple[str, ...]
    spec: pathspec.PathSpec | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        name = _require_non_empty_str(self.name, "types.rules name")
        object.__setattr__(self, "name", name)

        paths = _require_str_tuple(
            self.paths,
            f"types.rules.{name}.paths",
            strip=False,
            non_empty_sequence=True,
            deduplicate=False,
        )
        object.__setattr__(self, "paths", paths)

        if self.spec is None:
            try:
                compiled = pathspec.PathSpec.from_lines("gitwildmatch", paths)
            except Exception as exc:
                raise ValueError(
                    f"invalid gitwildmatch pattern in types.rules.{name}.paths: {exc}"
                ) from exc
            object.__setattr__(self, "spec", compiled)
        elif not isinstance(self.spec, pathspec.PathSpec):
            raise ValueError(f"types.rules.{name}.spec must be a PathSpec")


@dataclass(frozen=True, slots=True)
class TypesConfig:
    """Ordered path-based document_type classification configuration."""

    default: str = "other"
    rules: tuple[TypeRule, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "default", _require_non_empty_str(self.default, "types.default")
        )
        if not isinstance(self.rules, (tuple, list)):
            raise ValueError("types.rules must be a sequence of TypeRule")
        rules = tuple(self.rules)
        seen_names: set[str] = set()
        for rule in rules:
            if not isinstance(rule, TypeRule):
                raise ValueError("types.rules entries must be TypeRule instances")
            if rule.name in seen_names:
                raise ValueError(f"duplicate document type rule: {rule.name!r}")
            seen_names.add(rule.name)
        object.__setattr__(self, "rules", rules)

    def classify(self, relative_path: str) -> tuple[str, str]:
        normalized = relative_path.replace("\\", "/")
        for rule in self.rules:
            if rule.spec is not None and rule.spec.match_file(normalized):
                return rule.name, "path_rule"
        return self.default, "fallback"


@dataclass(frozen=True, slots=True)
class CodeBlocksConfig:
    """Fenced code-block inclusion/exclusion policy."""

    mode: str = "exclude_all"
    languages: tuple[str, ...] = ()
    preserve_code_only_heading: bool = True
    _languages_set: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str) or self.mode not in VALID_CODE_BLOCK_MODES:
            raise ValueError(
                f"markdown.code_blocks.mode must be one of {sorted(VALID_CODE_BLOCK_MODES)}"
            )
        languages = _require_str_tuple(
            self.languages,
            "markdown.code_blocks.languages",
            strip=True,
            lower=True,
        )
        object.__setattr__(self, "languages", languages)
        object.__setattr__(self, "_languages_set", frozenset(languages))
        _require_bool(
            self.preserve_code_only_heading,
            "markdown.code_blocks.preserve_code_only_heading",
        )

    def should_exclude(self, lang: str) -> bool:
        normalized = (lang or "").strip().lower()
        if self.mode == "exclude_all":
            return True
        if self.mode == "include_all":
            return False
        if self.mode == "exclude_languages":
            return normalized in self._languages_set
        return normalized not in self._languages_set


@dataclass(frozen=True, slots=True)
class RelatedSectionsConfig:
    """Heading normalization and related-section exclusion rules."""

    headings: tuple[str, ...] = ()
    strip_leading_numbers: bool = True
    strip_leading_prefixes: tuple[str, ...] = ()
    strip_trailing_suffixes: tuple[str, ...] = ()
    heading_patterns: tuple[str, ...] = ()
    _compiled_patterns: tuple[re.Pattern[str], ...] = field(
        default=(), repr=False, compare=False
    )
    _headings_set: frozenset[str] = field(init=False, repr=False, compare=False)
    _prefix_variants: tuple[str, ...] = field(init=False, repr=False, compare=False)
    _suffix_patterns: tuple[re.Pattern[str], ...] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        headings = _require_str_tuple(
            self.headings, "markdown.related_sections.headings", strip=True
        )
        object.__setattr__(self, "headings", headings)
        object.__setattr__(self, "_headings_set", frozenset(headings))

        _require_bool(
            self.strip_leading_numbers,
            "markdown.related_sections.strip_leading_numbers",
        )

        prefixes = _require_str_tuple(
            self.strip_leading_prefixes,
            "markdown.related_sections.strip_leading_prefixes",
            strip=False,
        )
        object.__setattr__(self, "strip_leading_prefixes", prefixes)

        variants: set[str] = set()
        for prefix in prefixes:
            variants.add(prefix)
            stripped_vs = prefix.replace("\ufe0f", "")
            if stripped_vs:
                variants.add(stripped_vs)
        object.__setattr__(
            self, "_prefix_variants", tuple(sorted(variants, key=len, reverse=True))
        )

        suffixes = _require_str_tuple(
            self.strip_trailing_suffixes,
            "markdown.related_sections.strip_trailing_suffixes",
            strip=False,
        )
        object.__setattr__(self, "strip_trailing_suffixes", suffixes)

        suffix_patterns = tuple(
            re.compile(rf"\s*{re.escape(suffix.strip())}\s*$", re.IGNORECASE)
            for suffix in sorted(suffixes, key=lambda item: len(item.strip()), reverse=True)
        )
        object.__setattr__(self, "_suffix_patterns", suffix_patterns)

        raw_patterns = _require_str_tuple(
            self.heading_patterns,
            "markdown.related_sections.heading_patterns",
            strip=False,
            deduplicate=False,
        )
        object.__setattr__(self, "heading_patterns", raw_patterns)

        compiled: list[re.Pattern[str]] = []
        for raw_pattern in raw_patterns:
            try:
                compiled.append(re.compile(raw_pattern))
            except re.error as exc:
                raise ValueError(
                    f"invalid regex in markdown.related_sections.heading_patterns: "
                    f"{raw_pattern!r}: {exc}"
                ) from exc
        object.__setattr__(self, "_compiled_patterns", tuple(compiled))

    def normalize_heading(self, heading: str) -> str:
        text = heading.strip()
        while text:
            updated = text
            if self.strip_leading_numbers:
                updated = _LEADING_NUMBER_RE.sub("", updated)
            for prefix in self._prefix_variants:
                if updated.startswith(prefix):
                    updated = updated[len(prefix) :]
                    break
            if updated == text:
                break
            text = _LEADING_WS_AND_VS_RE.sub("", updated)

        while text:
            updated = text
            for pattern in self._suffix_patterns:
                candidate = pattern.sub("", updated)
                if candidate != updated:
                    updated = candidate.rstrip()
                    break
            if updated == text:
                break
            text = updated

        return text.strip()

    def is_related_heading(self, heading: str) -> bool:
        if not self.headings and not self._compiled_patterns:
            return False
        normalized = self.normalize_heading(heading)
        if normalized in self._headings_set:
            return True
        raw_stripped = heading.strip()
        return any(
            pattern.search(normalized) is not None
            or pattern.search(raw_stripped) is not None
            for pattern in self._compiled_patterns
        )


@dataclass(frozen=True, slots=True)
class MarkdownConfig:
    """Markdown parsing configuration."""

    code_blocks: CodeBlocksConfig = field(default_factory=CodeBlocksConfig)
    related_sections: RelatedSectionsConfig = field(
        default_factory=RelatedSectionsConfig
    )

    def __post_init__(self) -> None:
        if not isinstance(self.code_blocks, CodeBlocksConfig):
            raise ValueError("markdown.code_blocks must be a CodeBlocksConfig")
        if not isinstance(self.related_sections, RelatedSectionsConfig):
            raise ValueError("markdown.related_sections must be a RelatedSectionsConfig")


@dataclass(frozen=True, slots=True)
class MetadataFieldsConfig:
    """Frontmatter/sidecar alias lookup order per canonical metadata field."""

    title: tuple[str, ...] = ("title",)
    document_type: tuple[str, ...] = ("document_type",)
    security: tuple[str, ...] = ("security",)
    created_at: tuple[str, ...] = ("created_at",)
    modified_at: tuple[str, ...] = ("modified_at",)

    def __post_init__(self) -> None:
        for field_name in _METADATA_FIELD_NAMES:
            normalized = _normalize_field_aliases(
                getattr(self, field_name), f"metadata.fields.{field_name}"
            )
            object.__setattr__(self, field_name, normalized)

    def first_value(self, metadata: Mapping[str, Any], field_name: str) -> Any:
        if field_name not in _METADATA_FIELD_NAMES:
            raise ValueError(f"unknown metadata field: {field_name!r}")
        for key in getattr(self, field_name):
            if key in metadata:
                value = metadata[key]
                if value is not None and value != "":
                    return value
        return None


@dataclass(frozen=True, slots=True)
class SecurityConfig:
    """Security classification mapping and default policy."""

    default: str = "public"
    public_values: tuple[str, ...] = ("public",)
    private_values: tuple[str, ...] = ("private",)
    _public_set: frozenset[str] = field(init=False, repr=False, compare=False)
    _private_set: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.default, str) or self.default not in _VALID_SECURITY_DEFAULTS:
            raise ValueError("metadata.security.default must be 'public' or 'private'")
        public_values = _require_str_tuple(
            self.public_values,
            "metadata.security.public_values",
            strip=True,
            non_empty_sequence=True,
        )
        private_values = _require_str_tuple(
            self.private_values,
            "metadata.security.private_values",
            strip=True,
            non_empty_sequence=True,
        )
        overlap = sorted(set(public_values) & set(private_values))
        if overlap:
            raise ValueError(
                f"metadata.security.public_values and private_values must be disjoint; overlap={overlap!r}"
            )
        object.__setattr__(self, "public_values", public_values)
        object.__setattr__(self, "private_values", private_values)
        object.__setattr__(self, "_public_set", frozenset(public_values))
        object.__setattr__(self, "_private_set", frozenset(private_values))

    def resolve(self, raw: Any) -> str:
        if not isinstance(raw, str):
            raise ValueError(f"unknown security level: {raw!r}")
        if raw in self._public_set:
            return "public"
        if raw in self._private_set:
            return "private"
        raise ValueError(f"unknown security level: {raw!r}")


@dataclass(frozen=True, slots=True)
class MetadataConfig:
    """Metadata extraction, security, timezone, and date-source settings."""

    sidecar_suffix: str = ".meta.yaml"
    fields: MetadataFieldsConfig = field(default_factory=MetadataFieldsConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    timezone: str = "local"
    date_sources: tuple[str, ...] = ("frontmatter", "git", "filesystem")

    def __post_init__(self) -> None:
        suffix = _require_non_empty_str(
            self.sidecar_suffix, "metadata.sidecar_suffix", strip=True
        )
        if not suffix.startswith(".") or not suffix[1:].strip() or "/" in suffix or "\\" in suffix:
            raise ValueError(
                "metadata.sidecar_suffix must be a non-empty suffix starting with '.' without path separators"
            )
        object.__setattr__(self, "sidecar_suffix", suffix)

        if not isinstance(self.fields, MetadataFieldsConfig):
            raise ValueError("metadata.fields must be a MetadataFieldsConfig")
        if not isinstance(self.security, SecurityConfig):
            raise ValueError("metadata.security must be a SecurityConfig")

        tz = _require_non_empty_str(self.timezone, "metadata.timezone", strip=True)
        _resolve_timezone(tz)
        object.__setattr__(self, "timezone", tz)

        sources = _require_str_tuple(
            self.date_sources,
            "metadata.date_sources",
            strip=True,
            non_empty_sequence=True,
            deduplicate=False,
        )
        invalid = [source for source in sources if source not in VALID_DATE_SOURCES]
        if invalid:
            raise ValueError(
                f"invalid date source(s) in metadata.date_sources: {invalid!r}; "
                f"valid: {sorted(VALID_DATE_SOURCES)}"
            )
        if len(set(sources)) != len(sources):
            raise ValueError("metadata.date_sources must not contain duplicate entries")
        object.__setattr__(self, "date_sources", sources)

    @property
    def tzinfo(self) -> tzinfo:
        return _resolve_timezone(self.timezone)


@dataclass(frozen=True, slots=True)
class EmbeddingPrefixConfig:
    """Prefix configuration prepended to embedding and reranker inputs."""

    enabled: bool = True
    include_title: bool = True
    include_headings: bool = True
    heading_separator: str = " > "

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "chunking.embedding_prefix.enabled")
        _require_bool(self.include_title, "chunking.embedding_prefix.include_title")
        _require_bool(
            self.include_headings, "chunking.embedding_prefix.include_headings"
        )
        if not isinstance(self.heading_separator, str):
            raise ValueError("chunking.embedding_prefix.heading_separator must be a string")


@dataclass(frozen=True, slots=True)
class ChunkingConfig:
    """Token windowing and section grouping settings."""

    max_tokens: int = 400
    overlap_tokens: int = 60
    merge_same_heading: bool = True
    embedding_prefix: EmbeddingPrefixConfig = field(
        default_factory=EmbeddingPrefixConfig
    )

    def __post_init__(self) -> None:
        max_tokens = _require_int(self.max_tokens, "chunking.max_tokens", minimum=1)
        overlap_tokens = _require_int(
            self.overlap_tokens, "chunking.overlap_tokens", minimum=0
        )
        if overlap_tokens >= max_tokens:
            raise ValueError(
                "chunking.overlap_tokens must be strictly less than chunking.max_tokens"
            )
        _require_bool(self.merge_same_heading, "chunking.merge_same_heading")
        if not isinstance(self.embedding_prefix, EmbeddingPrefixConfig):
            raise ValueError("chunking.embedding_prefix must be an EmbeddingPrefixConfig")


@dataclass(frozen=True, slots=True)
class Bm25Config:
    """Qdrant BM25 sparse tokenizer configuration."""

    tokenizer: str = "multilingual"
    language: str = "none"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "tokenizer",
            _require_non_empty_str(self.tokenizer, "retrieval.bm25.tokenizer"),
        )
        object.__setattr__(
            self,
            "language",
            _require_non_empty_str(self.language, "retrieval.bm25.language"),
        )

    def as_options(self) -> dict[str, str]:
        return {"tokenizer": self.tokenizer, "language": self.language}


@dataclass(frozen=True, slots=True)
class RetrievalConfig:
    """Search, fusion, reranking, and result limit tuning."""

    prefetch_limit: int = 20
    rerank_candidates: int = 40
    max_chunks_per_source: int = 2
    default_limit: int = 8
    max_limit: int = 20
    bm25: Bm25Config = field(default_factory=Bm25Config)

    def __post_init__(self) -> None:
        _require_int(self.prefetch_limit, "retrieval.prefetch_limit", minimum=1)
        _require_int(self.rerank_candidates, "retrieval.rerank_candidates", minimum=1)
        _require_int(
            self.max_chunks_per_source, "retrieval.max_chunks_per_source", minimum=1
        )
        default_limit = _require_int(
            self.default_limit, "retrieval.default_limit", minimum=1
        )
        max_limit = _require_int(self.max_limit, "retrieval.max_limit", minimum=1)
        if default_limit > max_limit:
            raise ValueError(
                "retrieval.default_limit must be less than or equal to retrieval.max_limit"
            )
        if not isinstance(self.bm25, Bm25Config):
            raise ValueError("retrieval.bm25 must be a Bm25Config")

    def bm25_options(self) -> dict[str, str]:
        return self.bm25.as_options()


@dataclass(frozen=True, slots=True)
class VaultConfig:
    """Root immutable configuration for Vault parsing, indexing, and retrieval."""

    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    types: TypesConfig = field(default_factory=TypesConfig)
    markdown: MarkdownConfig = field(default_factory=MarkdownConfig)
    metadata: MetadataConfig = field(default_factory=MetadataConfig)
    chunking: ChunkingConfig = field(default_factory=ChunkingConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    config_source: str = "defaults"

    def __post_init__(self) -> None:
        if not isinstance(self.discovery, DiscoveryConfig):
            raise ValueError("discovery must be a DiscoveryConfig")
        if not isinstance(self.types, TypesConfig):
            raise ValueError("types must be a TypesConfig")
        if not isinstance(self.markdown, MarkdownConfig):
            raise ValueError("markdown must be a MarkdownConfig")
        if not isinstance(self.metadata, MetadataConfig):
            raise ValueError("metadata must be a MetadataConfig")
        if not isinstance(self.chunking, ChunkingConfig):
            raise ValueError("chunking must be a ChunkingConfig")
        if not isinstance(self.retrieval, RetrievalConfig):
            raise ValueError("retrieval must be a RetrievalConfig")
        if self.config_source not in _VALID_CONFIG_SOURCES:
            raise ValueError(
                f"config_source must be one of {sorted(_VALID_CONFIG_SOURCES)}"
            )

    @classmethod
    def default(cls) -> VaultConfig:
        return cls()

    def indexing_fingerprint(self) -> str:
        """SHA-256 over canonical JSON of indexing-affecting config sections only."""
        payload = {
            "discovery": {
                "extensions": list(self.discovery.extensions),
                "max_file_size_mb": self.discovery.max_file_size_mb,
            },
            "types": {
                "default": self.types.default,
                "rules": [
                    {"name": rule.name, "paths": list(rule.paths)}
                    for rule in self.types.rules
                ],
            },
            "markdown": {
                "code_blocks": {
                    "mode": self.markdown.code_blocks.mode,
                    "languages": list(self.markdown.code_blocks.languages),
                    "preserve_code_only_heading": (
                        self.markdown.code_blocks.preserve_code_only_heading
                    ),
                },
                "related_sections": {
                    "headings": list(self.markdown.related_sections.headings),
                    "strip_leading_numbers": (
                        self.markdown.related_sections.strip_leading_numbers
                    ),
                    "strip_leading_prefixes": list(
                        self.markdown.related_sections.strip_leading_prefixes
                    ),
                    "strip_trailing_suffixes": list(
                        self.markdown.related_sections.strip_trailing_suffixes
                    ),
                    "heading_patterns": list(
                        self.markdown.related_sections.heading_patterns
                    ),
                },
            },
            "metadata": {
                "sidecar_suffix": self.metadata.sidecar_suffix,
                "fields": {
                    "title": list(self.metadata.fields.title),
                    "document_type": list(self.metadata.fields.document_type),
                    "security": list(self.metadata.fields.security),
                    "created_at": list(self.metadata.fields.created_at),
                    "modified_at": list(self.metadata.fields.modified_at),
                },
                "security": {
                    "default": self.metadata.security.default,
                    "public_values": list(self.metadata.security.public_values),
                    "private_values": list(self.metadata.security.private_values),
                },
                "timezone": self.metadata.timezone,
                "date_sources": list(self.metadata.date_sources),
            },
            "chunking": {
                "max_tokens": self.chunking.max_tokens,
                "overlap_tokens": self.chunking.overlap_tokens,
                "merge_same_heading": self.chunking.merge_same_heading,
                "embedding_prefix": {
                    "enabled": self.chunking.embedding_prefix.enabled,
                    "include_title": self.chunking.embedding_prefix.include_title,
                    "include_headings": self.chunking.embedding_prefix.include_headings,
                    "heading_separator": self.chunking.embedding_prefix.heading_separator,
                },
            },
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode("utf-8")).hexdigest()


def _parse_discovery(raw: Any) -> DiscoveryConfig:
    data = _check_mapping(raw, "discovery", allow_none=True)
    _reject_unknown_keys(data, _DISCOVERY_KEYS, "discovery")
    return DiscoveryConfig(**data)


def _parse_types(raw: Any) -> TypesConfig:
    data = _check_mapping(raw, "types", allow_none=True)
    _reject_unknown_keys(data, _TYPES_KEYS, "types")
    kwargs: dict[str, Any] = {}
    if "default" in data:
        kwargs["default"] = data["default"]
    if "rules" in data:
        raw_rules = _check_mapping(data["rules"], "types.rules", allow_none=True)
        parsed_rules: list[TypeRule] = []
        for rule_name, rule_body in raw_rules.items():
            rule_path = f"types.rules.{rule_name}"
            rule_map = _check_mapping(rule_body, rule_path, allow_none=False)
            _reject_unknown_keys(rule_map, _TYPE_RULE_KEYS, rule_path)
            if "paths" not in rule_map:
                raise ValueError(f"missing required key 'paths' in {rule_path}")
            parsed_rules.append(TypeRule(name=rule_name, paths=rule_map["paths"]))
        kwargs["rules"] = tuple(parsed_rules)
    return TypesConfig(**kwargs)


def _parse_markdown(raw: Any) -> MarkdownConfig:
    data = _check_mapping(raw, "markdown", allow_none=True)
    _reject_unknown_keys(data, _MARKDOWN_KEYS, "markdown")
    kwargs: dict[str, Any] = {}
    if "code_blocks" in data:
        cb = _check_mapping(data["code_blocks"], "markdown.code_blocks", allow_none=True)
        _reject_unknown_keys(cb, _CODE_BLOCKS_KEYS, "markdown.code_blocks")
        kwargs["code_blocks"] = CodeBlocksConfig(**cb)
    if "related_sections" in data:
        rs = _check_mapping(
            data["related_sections"], "markdown.related_sections", allow_none=True
        )
        _reject_unknown_keys(rs, _RELATED_SECTIONS_KEYS, "markdown.related_sections")
        kwargs["related_sections"] = RelatedSectionsConfig(**rs)
    return MarkdownConfig(**kwargs)


def _parse_metadata(raw: Any) -> MetadataConfig:
    data = _check_mapping(raw, "metadata", allow_none=True)
    _reject_unknown_keys(data, _METADATA_KEYS, "metadata")
    kwargs: dict[str, Any] = dict(data)
    if "fields" in data:
        fields_map = _check_mapping(data["fields"], "metadata.fields", allow_none=True)
        _reject_unknown_keys(fields_map, _METADATA_FIELD_NAMES, "metadata.fields")
        kwargs["fields"] = MetadataFieldsConfig(**fields_map)
    if "security" in data:
        sec_map = _check_mapping(data["security"], "metadata.security", allow_none=True)
        _reject_unknown_keys(sec_map, _METADATA_SECURITY_KEYS, "metadata.security")
        kwargs["security"] = SecurityConfig(**sec_map)
    return MetadataConfig(**kwargs)


def _parse_chunking(raw: Any) -> ChunkingConfig:
    data = _check_mapping(raw, "chunking", allow_none=True)
    _reject_unknown_keys(data, _CHUNKING_KEYS, "chunking")
    kwargs: dict[str, Any] = dict(data)
    if "embedding_prefix" in data:
        ep = _check_mapping(
            data["embedding_prefix"], "chunking.embedding_prefix", allow_none=True
        )
        _reject_unknown_keys(ep, _EMBEDDING_PREFIX_KEYS, "chunking.embedding_prefix")
        kwargs["embedding_prefix"] = EmbeddingPrefixConfig(**ep)
    return ChunkingConfig(**kwargs)


def _parse_retrieval(raw: Any) -> RetrievalConfig:
    data = _check_mapping(raw, "retrieval", allow_none=True)
    _reject_unknown_keys(data, _RETRIEVAL_KEYS, "retrieval")
    kwargs: dict[str, Any] = dict(data)
    if "bm25" in data:
        bm = _check_mapping(data["bm25"], "retrieval.bm25", allow_none=True)
        _reject_unknown_keys(bm, _BM25_KEYS, "retrieval.bm25")
        kwargs["bm25"] = Bm25Config(**bm)
    return RetrievalConfig(**kwargs)


def load_vault_config(
    project_root: Path, *, config_path: Path | None = None
) -> VaultConfig:
    """Load and validate `.knowledge.yaml`, or return neutral built-in defaults."""
    root = Path(project_root)
    if config_path is not None:
        candidate = Path(config_path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve()
        if not candidate.is_file():
            raise ValueError(f"vault config file not found: {candidate}")
        config_source = "custom_file"
    else:
        candidate = root / CONFIG_FILENAME
        if not candidate.exists():
            return VaultConfig.default()
        if not candidate.is_file():
            raise ValueError(f"vault config path is not a file: {candidate}")
        config_source = "file"

    try:
        raw_text = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"failed to read vault config {candidate}: {exc}") from exc

    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML in {candidate.name}: {exc}") from exc

    root_map = _check_mapping(parsed, "root", allow_none=True)
    _reject_unknown_keys(root_map, _ROOT_KEYS, "root")

    kwargs: dict[str, Any] = {"config_source": config_source}
    if "discovery" in root_map:
        kwargs["discovery"] = _parse_discovery(root_map["discovery"])
    if "types" in root_map:
        kwargs["types"] = _parse_types(root_map["types"])
    if "markdown" in root_map:
        kwargs["markdown"] = _parse_markdown(root_map["markdown"])
    if "metadata" in root_map:
        kwargs["metadata"] = _parse_metadata(root_map["metadata"])
    if "chunking" in root_map:
        kwargs["chunking"] = _parse_chunking(root_map["chunking"])
    if "retrieval" in root_map:
        kwargs["retrieval"] = _parse_retrieval(root_map["retrieval"])
    return VaultConfig(**kwargs)
