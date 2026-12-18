from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest


def test_load_missing_config_returns_neutral_defaults(tmp_path):
    from knowledge_mcp.vault_config import CONFIG_FILENAME, VaultConfig, load_vault_config

    assert CONFIG_FILENAME == ".knowledge.yaml"

    cfg = load_vault_config(tmp_path)

    assert cfg == VaultConfig.default()
    assert cfg.config_source == "defaults"
    assert cfg.discovery.extensions == (".md", ".txt", ".pdf")
    assert cfg.discovery.max_file_size_mb == 30.0
    assert cfg.discovery.max_file_size_bytes == 30 * 1024 * 1024
    assert cfg.types.default == "other"
    assert cfg.types.rules == ()
    assert cfg.markdown.code_blocks.mode == "exclude_all"
    assert cfg.markdown.code_blocks.languages == ()
    assert cfg.markdown.code_blocks.preserve_code_only_heading is True
    assert cfg.markdown.related_sections.headings == ()
    assert cfg.markdown.related_sections.strip_leading_numbers is True
    assert cfg.markdown.related_sections.strip_leading_prefixes == ()
    assert cfg.markdown.related_sections.strip_trailing_suffixes == ()
    assert cfg.markdown.related_sections.heading_patterns == ()
    assert cfg.metadata.sidecar_suffix == ".meta.yaml"
    assert cfg.metadata.fields.title == ("title",)
    assert cfg.metadata.fields.document_type == ("document_type",)
    assert cfg.metadata.fields.security == ("security",)
    assert cfg.metadata.fields.created_at == ("created_at",)
    assert cfg.metadata.fields.modified_at == ("modified_at",)
    assert cfg.metadata.security.default == "public"
    assert cfg.metadata.security.public_values == ("public",)
    assert cfg.metadata.security.private_values == ("private",)
    assert cfg.metadata.timezone == "local"
    assert cfg.metadata.date_sources == ("frontmatter", "git", "filesystem")
    assert cfg.chunking.max_tokens == 400
    assert cfg.chunking.overlap_tokens == 60
    assert cfg.chunking.merge_same_heading is True
    assert cfg.chunking.embedding_prefix.enabled is True
    assert cfg.chunking.embedding_prefix.include_title is True
    assert cfg.chunking.embedding_prefix.include_headings is True
    assert cfg.chunking.embedding_prefix.heading_separator == " > "
    assert cfg.retrieval.prefetch_limit == 20
    assert cfg.retrieval.rerank_candidates == 40
    assert cfg.retrieval.max_chunks_per_source == 2
    assert cfg.retrieval.default_limit == 8
    assert cfg.retrieval.max_limit == 20
    assert cfg.retrieval.bm25_options() == {"tokenizer": "multilingual", "language": "none"}


def test_empty_and_partial_yaml_merge_with_defaults(tmp_path):
    from knowledge_mcp.vault_config import load_vault_config

    config_file = tmp_path / ".knowledge.yaml"
    config_file.write_text("# empty comment only\n", encoding="utf-8")
    empty_cfg = load_vault_config(tmp_path)
    assert empty_cfg.config_source == "file"
    assert empty_cfg.chunking.max_tokens == 400

    config_file.write_text(
        "types:\n"
        "  rules:\n"
        "chunking:\n"
        "  max_tokens: 512\n"
        "  embedding_prefix:\n"
        "    heading_separator: ' / '\n",
        encoding="utf-8",
    )
    partial_cfg = load_vault_config(tmp_path)
    assert partial_cfg.config_source == "file"
    assert partial_cfg.types.rules == ()
    assert partial_cfg.chunking.max_tokens == 512
    assert partial_cfg.chunking.overlap_tokens == 60
    assert partial_cfg.chunking.embedding_prefix.heading_separator == " / "
    assert partial_cfg.chunking.embedding_prefix.include_title is True
    assert partial_cfg.discovery.extensions == (".md", ".txt", ".pdf")


def test_custom_config_path_resolution_and_missing_fail_fast(tmp_path):
    from knowledge_mcp.vault_config import load_vault_config

    custom_rel = tmp_path / "configs" / "vault.yaml"
    custom_rel.parent.mkdir()
    custom_rel.write_text("types:\n  default: note\n", encoding="utf-8")

    cfg_rel = load_vault_config(tmp_path, config_path=Path("configs/vault.yaml"))
    assert cfg_rel.config_source == "custom_file"
    assert cfg_rel.types.default == "note"

    cfg_abs = load_vault_config(tmp_path, config_path=custom_rel)
    assert cfg_abs.config_source == "custom_file"
    assert cfg_abs.types.default == "note"

    with pytest.raises(ValueError, match="not found|exist"):
        load_vault_config(tmp_path, config_path=Path("configs/missing.yaml"))

    dir_path = tmp_path / ".knowledge.yaml"
    dir_path.mkdir()
    with pytest.raises(ValueError):
        load_vault_config(tmp_path)


def test_config_dataclasses_are_frozen_with_slots():
    from knowledge_mcp.vault_config import TypeRule, VaultConfig

    cfg = VaultConfig.default()
    type_rule = TypeRule(name="diary", paths=("Daily/**",))
    for obj in (
        cfg,
        cfg.discovery,
        cfg.types,
        type_rule,
        cfg.markdown,
        cfg.markdown.code_blocks,
        cfg.markdown.related_sections,
        cfg.metadata,
        cfg.metadata.fields,
        cfg.metadata.security,
        cfg.chunking,
        cfg.chunking.embedding_prefix,
        cfg.retrieval,
        cfg.retrieval.bm25,
    ):
        assert not hasattr(obj, "__dict__")
    with pytest.raises(FrozenInstanceError):
        cfg.chunking.max_tokens = 100  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        cfg.config_source = "file"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        type_rule.name = "other"  # type: ignore[misc]


def test_discovery_validation_and_normalization(tmp_path):
    from knowledge_mcp.vault_config import DiscoveryConfig, load_vault_config

    (tmp_path / ".knowledge.yaml").write_text(
        "discovery:\n"
        "  extensions: ['.MD', 'pdf', '.md']\n"
        "  max_file_size_mb: 1.5\n",
        encoding="utf-8",
    )
    cfg = load_vault_config(tmp_path)
    assert cfg.discovery.extensions == (".md", ".pdf")
    assert cfg.discovery.max_file_size_mb == 1.5
    assert cfg.discovery.max_file_size_bytes == int(1.5 * 1024 * 1024)

    for bad_ext in ([], [".docx"], ".md", [""], [123]):
        with pytest.raises(ValueError):
            DiscoveryConfig(extensions=bad_ext)  # type: ignore[arg-type]

    for bad_size in (0, -1, True, False, "10", float("nan"), float("inf")):
        with pytest.raises(ValueError):
            DiscoveryConfig(max_file_size_mb=bad_size)  # type: ignore[arg-type]


def test_types_rules_order_gitwildmatch_and_validation(tmp_path):
    from knowledge_mcp.vault_config import TypeRule, TypesConfig, load_vault_config

    (tmp_path / ".knowledge.yaml").write_text(
        "types:\n"
        "  default: note\n"
        "  rules:\n"
        "    private_diary:\n"
        "      paths:\n"
        "        - 'Daily/private/**'\n"
        "    diary:\n"
        "      paths:\n"
        "        - 'Daily/**'\n"
        "        - '!Daily/templates/**'\n",
        encoding="utf-8",
    )
    cfg = load_vault_config(tmp_path)
    assert [r.name for r in cfg.types.rules] == ["private_diary", "diary"]
    assert cfg.types.classify("Daily/private/2026.md") == ("private_diary", "path_rule")
    assert cfg.types.classify("Daily/2026.md") == ("diary", "path_rule")
    assert cfg.types.classify("Daily/templates/t.md") == ("note", "fallback")
    assert cfg.types.classify("Resources/topic.md") == ("note", "fallback")

    for bad_yaml in (
        "types:\n  default: ''\n",
        "types:\n  rules:\n    diary:\n",
        "types:\n  rules:\n    diary: {}\n",
        "types:\n  rules:\n    diary:\n      paths: []\n",
        "types:\n  rules:\n    diary:\n      paths: 'Daily/**'\n",
        "types:\n  rules:\n    diary:\n      path:\n        - 'Daily/**'\n",
        "types:\n  rules:\n    '':\n      paths: ['*']\n",
        "types:\n  rules:\n    on:\n      paths: ['*']\n",
    ):
        (tmp_path / ".knowledge.yaml").write_text(bad_yaml, encoding="utf-8")
        with pytest.raises(ValueError):
            load_vault_config(tmp_path)

    with pytest.raises(ValueError):
        TypesConfig(rules=(TypeRule("dup", ("a/**",)), TypeRule("dup", ("b/**",))))


def test_code_blocks_modes_and_validation():
    from knowledge_mcp.vault_config import CodeBlocksConfig

    exclude_all = CodeBlocksConfig(mode="exclude_all")
    assert exclude_all.should_exclude("python") is True
    assert exclude_all.should_exclude("") is True

    include_all = CodeBlocksConfig(mode="include_all")
    assert include_all.should_exclude("python") is False
    assert include_all.should_exclude("") is False

    exclude_langs = CodeBlocksConfig(mode="exclude_languages", languages=(" Python ", "MERMAID"))
    assert exclude_langs.languages == ("python", "mermaid")
    assert exclude_langs.should_exclude("PYTHON") is True
    assert exclude_langs.should_exclude("mermaid") is True
    assert exclude_langs.should_exclude("cpp") is False
    assert exclude_langs.should_exclude("") is False

    include_langs = CodeBlocksConfig(mode="include_languages", languages=("python",))
    assert include_langs.should_exclude("Python") is False
    assert include_langs.should_exclude("bash") is True
    assert include_langs.should_exclude("") is True

    with pytest.raises(ValueError):
        CodeBlocksConfig(mode="invalid_mode")
    with pytest.raises(ValueError):
        CodeBlocksConfig(languages=("",))
    with pytest.raises(ValueError):
        CodeBlocksConfig(preserve_code_only_heading=1)  # type: ignore[arg-type]


def test_related_sections_normalization_variation_selector_and_patterns():
    from knowledge_mcp.vault_config import RelatedSectionsConfig

    neutral = RelatedSectionsConfig()
    assert neutral.is_related_heading("Related Links") is False
    assert neutral.is_related_heading("Links") is False

    cfg = RelatedSectionsConfig(
        headings=("Related Links", "Quick Start & Related Notes", "Related Notes"),
        strip_leading_numbers=True,
        strip_leading_prefixes=("🔗", "🧭", "📚", "🗓", "⚙️"),
        strip_trailing_suffixes=("(Links)", "(Quick Links)"),
        heading_patterns=(r"^See\s+Also$", r"^🔗"),
    )

    assert cfg.normalize_heading("7. 🔗 Related Links (Links)") == "Related Links"
    assert cfg.normalize_heading("🧭 Quick Start & Related Notes (Quick Links)") == "Quick Start & Related Notes"
    assert cfg.normalize_heading("3.1 📚 Related Notes") == "Related Notes"
    assert cfg.normalize_heading("1. 2. 🔗🧭 Related Links (LINKS) (Quick Links)") == "Related Links"
    assert cfg.normalize_heading("🗓\ufe0f Related Notes") == "Related Notes"
    assert cfg.normalize_heading("⚙ Related Notes") == "Related Notes"
    assert cfg.normalize_heading("Related Notes(links)") == "Related Notes"

    assert cfg.is_related_heading("7. 🔗 Related Links (Links)") is True
    assert cfg.is_related_heading("5. 🔗 Personal Experience & Common Pitfalls") is False
    assert cfg.is_related_heading("🔗 Any Heading") is True
    assert cfg.is_related_heading("See Also") is True

    cfg_no_raw_emoji_pattern = RelatedSectionsConfig(
        headings=("Related Links", "Related Notes"),
        strip_leading_numbers=True,
        strip_leading_prefixes=("🔗", "🗓️"),
        strip_trailing_suffixes=("(Links)",),
        heading_patterns=(r"^See\s+Also$",),
    )
    assert cfg_no_raw_emoji_pattern.normalize_heading("🗓 Related Notes") == "Related Notes"
    assert cfg_no_raw_emoji_pattern.is_related_heading("🗓 Related Notes") is True

    no_num_strip = RelatedSectionsConfig(headings=("Links",), strip_leading_numbers=False)
    assert no_num_strip.normalize_heading("1. Links") == "1. Links"
    assert no_num_strip.is_related_heading("1. Links") is False

    with pytest.raises(ValueError):
        RelatedSectionsConfig(heading_patterns=("[unclosed",))
    with pytest.raises(ValueError):
        RelatedSectionsConfig(strip_leading_numbers="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RelatedSectionsConfig(strip_leading_prefixes=("",))


def test_metadata_fields_security_timezone_and_date_sources():
    from knowledge_mcp.vault_config import (
        MetadataConfig,
        MetadataFieldsConfig,
        SecurityConfig,
    )

    fields = MetadataFieldsConfig(
        title="subject",  # type: ignore[arg-type]
        created_at=["created", "created_at", "date"],  # type: ignore[arg-type]
    )
    assert fields.title == ("subject",)
    assert fields.created_at == ("created", "created_at", "date")
    assert fields.first_value({"created": "", "created_at": None, "date": "2026-01-01"}, "created_at") == "2026-01-01"
    assert fields.first_value({"subject": 0}, "title") == 0
    assert fields.first_value({"other": "x"}, "title") is None
    with pytest.raises(ValueError):
        fields.first_value({}, "unknown")
    with pytest.raises(ValueError):
        MetadataFieldsConfig(title=[])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MetadataFieldsConfig(title="")  # type: ignore[arg-type]

    sec = SecurityConfig(
        default="private",
        public_values=("public", "open"),
        private_values=("private", "secret"),
    )
    assert sec.resolve("open") == "public"
    assert sec.resolve("secret") == "private"
    for bad_raw in ("internal", None, ["private"], 123, True):
        with pytest.raises(ValueError, match="security"):
            sec.resolve(bad_raw)

    with pytest.raises(ValueError):
        SecurityConfig(default="internal")
    with pytest.raises(ValueError):
        SecurityConfig(public_values=("shared",), private_values=("shared",))
    with pytest.raises(ValueError):
        SecurityConfig(public_values=())

    assert MetadataConfig(timezone="local").tzinfo == datetime.now().astimezone().tzinfo
    assert MetadataConfig(timezone="UTC").tzinfo == timezone.utc
    assert MetadataConfig(timezone="Z").tzinfo == timezone.utc
    assert MetadataConfig(timezone="+09:00").tzinfo == timezone(timedelta(hours=9))
    assert MetadataConfig(timezone="-05:30").tzinfo == timezone(timedelta(hours=-5, minutes=-30))
    assert MetadataConfig(timezone="Asia/Seoul").tzinfo == ZoneInfo("Asia/Seoul")

    for bad_tz in ("+24:00", "+09:60", "+9:00", "Invalid/Zone", "", 123):
        with pytest.raises(ValueError):
            MetadataConfig(timezone=bad_tz)  # type: ignore[arg-type]

    assert MetadataConfig(date_sources=("filesystem", "frontmatter")).date_sources == ("filesystem", "frontmatter")
    for bad_ds in ((), ("git", "git"), ("filename",), "git"):
        with pytest.raises(ValueError):
            MetadataConfig(date_sources=bad_ds)  # type: ignore[arg-type]

    for bad_suffix in ("meta.yaml", ".", "", "dir/.meta.yaml"):
        with pytest.raises(ValueError):
            MetadataConfig(sidecar_suffix=bad_suffix)


def test_chunking_and_retrieval_validation():
    from knowledge_mcp.vault_config import (
        Bm25Config,
        ChunkingConfig,
        EmbeddingPrefixConfig,
        RetrievalConfig,
    )

    ep = EmbeddingPrefixConfig(enabled=False, heading_separator="")
    assert ep.heading_separator == ""
    with pytest.raises(ValueError):
        EmbeddingPrefixConfig(enabled=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        EmbeddingPrefixConfig(heading_separator=None)  # type: ignore[arg-type]

    ChunkingConfig(max_tokens=1, overlap_tokens=0)
    for bad_kwargs in (
        {"max_tokens": 0},
        {"max_tokens": True},
        {"overlap_tokens": -1},
        {"overlap_tokens": False},
        {"max_tokens": 10, "overlap_tokens": 10},
        {"merge_same_heading": "true"},
    ):
        with pytest.raises(ValueError):
            ChunkingConfig(**bad_kwargs)

    ret = RetrievalConfig(default_limit=5, max_limit=5)
    assert ret.bm25_options() == {"tokenizer": "multilingual", "language": "none"}
    for bad_kwargs in (
        {"prefetch_limit": 0},
        {"rerank_candidates": True},
        {"max_chunks_per_source": -2},
        {"default_limit": 0},
        {"default_limit": 21, "max_limit": 20},
        {"max_limit": False},
    ):
        with pytest.raises(ValueError):
            RetrievalConfig(**bad_kwargs)

    with pytest.raises(ValueError):
        Bm25Config(tokenizer="")
    with pytest.raises(ValueError):
        Bm25Config(language=False)  # type: ignore[arg-type]


def test_strict_yaml_rejects_malformed_non_mapping_and_unknown_keys_at_every_level(tmp_path):
    from knowledge_mcp.vault_config import load_vault_config

    cfg_path = tmp_path / ".knowledge.yaml"

    for invalid_doc in ("discovery: [unclosed\n", "- list_root\n", "just_a_string\n", "42\n"):
        cfg_path.write_text(invalid_doc, encoding="utf-8")
        with pytest.raises(ValueError):
            load_vault_config(tmp_path)

    unknown_cases = [
        ("unknown_root", "unknown_root: 1\n"),
        ("extensons", "discovery:\n  extensons: ['.md']\n"),
        ("fallback", "types:\n  fallback: other\n"),
        ("path", "types:\n  rules:\n    diary:\n      path: ['a/**']\n"),
        ("headings", "markdown:\n  headings: []\n"),
        ("enabled", "markdown:\n  code_blocks:\n    enabled: true\n"),
        ("prefixes", "markdown:\n  related_sections:\n    prefixes: []\n"),
        ("tz", "metadata:\n  tz: UTC\n"),
        ("author", "metadata:\n  fields:\n    author: author\n"),
        ("allowed", "metadata:\n  security:\n    allowed: ['public']\n"),
        ("chunk_size", "chunking:\n  chunk_size: 400\n"),
        ("separator", "chunking:\n  embedding_prefix:\n    separator: ' > '\n"),
        ("top_k", "retrieval:\n  top_k: 10\n"),
        ("stemmer", "retrieval:\n  bm25:\n    stemmer: english\n"),
    ]
    for bad_key, yaml_text in unknown_cases:
        cfg_path.write_text(yaml_text, encoding="utf-8")
        with pytest.raises(ValueError, match=bad_key):
            load_vault_config(tmp_path)


def test_indexing_fingerprint_scope_and_stability(tmp_path):
    from knowledge_mcp.vault_config import VaultConfig, load_vault_config

    default_cfg = VaultConfig.default()
    base_fp = default_cfg.indexing_fingerprint()
    assert len(base_fp) == 64

    # Identical effective config with different config_source or int/float or retrieval changes keeps same fingerprint.
    (tmp_path / ".knowledge.yaml").write_text(
        "discovery:\n"
        "  max_file_size_mb: 30\n"
        "metadata:\n"
        "  fields:\n"
        "    title: title\n"
        "retrieval:\n"
        "  prefetch_limit: 99\n"
        "  rerank_candidates: 99\n"
        "  max_chunks_per_source: 5\n"
        "  default_limit: 15\n"
        "  max_limit: 50\n"
        "  bm25:\n"
        "    tokenizer: word\n"
        "    language: english\n",
        encoding="utf-8",
    )
    retrieval_changed_cfg = load_vault_config(tmp_path)
    assert retrieval_changed_cfg.config_source == "file"
    assert retrieval_changed_cfg.indexing_fingerprint() == base_fp

    # Changing any of the 5 indexing sections alters the fingerprint.
    indexing_mutations = [
        "discovery:\n  extensions: ['.md']\n",
        "types:\n  default: note\n",
        "markdown:\n  code_blocks:\n    mode: include_all\n",
        "markdown:\n  related_sections:\n    headings: ['Links']\n",
        "metadata:\n  timezone: Asia/Seoul\n",
        "chunking:\n  max_tokens: 500\n",
    ]
    for yaml_text in indexing_mutations:
        (tmp_path / ".knowledge.yaml").write_text(yaml_text, encoding="utf-8")
        mutated_cfg = load_vault_config(tmp_path)
        assert mutated_cfg.indexing_fingerprint() != base_fp


def test_knowledge_yaml_example_loads_cleanly_with_default_parity():
    from dataclasses import replace
    from knowledge_mcp.vault_config import VaultConfig, load_vault_config

    repo_root = Path(__file__).resolve().parents[1]
    example_path = repo_root / ".knowledge.yaml.example"
    assert example_path.is_file()

    cfg = load_vault_config(repo_root, config_path=example_path)
    default_cfg = VaultConfig.default()

    assert cfg.config_source == "custom_file"
    assert replace(cfg, config_source="defaults") == default_cfg
    assert cfg.indexing_fingerprint() == default_cfg.indexing_fingerprint()


def test_vault_config_import_keeps_heavy_dependencies_out():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, knowledge_mcp.vault_config; "
            "heavy = {'torch', 'onnxruntime', 'fastembed', 'sentence_transformers', "
            "'fastmcp', 'mcp', 'pydantic', 'starlette', 'httpx2'}; "
            "loaded = heavy & sys.modules.keys(); "
            "assert not loaded, f'Unexpected heavy imports: {sorted(loaded)}'",
        ],
        check=True,
        timeout=30,
    )
