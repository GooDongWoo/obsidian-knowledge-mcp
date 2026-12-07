# `.knowledge.yaml` 통합 설정 외부화 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `src/knowledge_mcp/` 전반에 하드코딩된 볼트 문서 탐색·분류·마크다운 파싱(연관 문서 헤딩·접두/접미사·코드 블록)·메타데이터/타임존·청킹·검색/리랭킹 설정을 단일 불변 YAML 설정 파일(`.knowledge.yaml`, `.knowledge.yaml.example`)로 완전 외부화하여 코드 수정 없이 사용자별 볼트에 맞게 운용할 수 있도록 한다.

**Architecture:** 경량 데이터클래스 모듈 `src/knowledge_mcp/vault_config.py`(stdlib + PyYAML + pathspec 전용)를 신설해 `.knowledge.yaml` 로딩·엄격 검증(Fail-Fast)·중립 기본값·정규화 색인 지문(`indexing_fingerprint()`)을 전담한다. `Settings`가 기동 시 1회 `VaultConfig`를 로드해 불변 보유하고, `documents.py`, `indexer.py`, `search.py`, `qdrant_store.py`, `retrieval.py`, `server.py`, `daemon.py`, `cli.py`가 하드코딩 상수 대신 `settings.vault_config`를 소비하도록 연결한다. 기존 `.knowledge-types.yaml`은 하위 호환 없이 `.knowledge.yaml`로 완전 대체한다.

**Tech Stack:** Python 3.11+, dataclasses, zoneinfo (`tzdata` on Windows), PyYAML, pathspec, Pydantic, Qdrant, FastMCP 4, pytest.

**Spec:** [docs/superpowers/specs/2026-12-08-yaml-config-externalization-design.md](../specs/2026-12-08-yaml-config-externalization-design.md)

---

## Global Constraints

- `knowledge_mcp.cli`, `knowledge_mcp.daemon`, `knowledge_mcp.daemon_client`, `knowledge_mcp.service`, `knowledge_mcp.qdrant_process`, `knowledge_mcp.config`, `knowledge_mcp.vault_config` import 시 `torch`, `onnxruntime`, `fastembed`, `sentence_transformers`, `fastmcp`, `mcp`, `pydantic`, `starlette`, `httpx2`가 로드되지 않아야 한다.
- `.knowledge.yaml` 부재 시(단 `KNOWLEDGE_CONFIG_PATH` 미지정 시) 중립 기본값으로 정상 동작하며, 존재하는데 문법·알 수 없는 키·타입·범위·정규식·타임존 오류가 있으면 즉시 `ValueError`로 Fail-Fast한다.
- `KNOWLEDGE_CONFIG_PATH`가 명시되었는데 파일이 없으면 즉시 Fail-Fast한다.
- `status` 응답의 `config_source`는 `"defaults"` | `"file"` | `"custom_file"`만 반환하며 호스트 절대 경로를 노출하지 않는다.
- Windows(`windows-latest`)와 Linux(`ubuntu-latest`, UTC 타임존)에서 모든 테스트가 타임존 의존성 없이 100% 통과해야 한다.

---

## File Map

| 파일 | 작업 | 책임 |
| :--- | :--- | :--- |
| `pyproject.toml` | 수정 | Windows IANA 타임존 지원용 `"tzdata>=2024.1; sys_platform == 'win32'"` 추가 |
| `.gitignore` | 수정 | `.knowledge-types.yaml` → `.knowledge.yaml` 교체 |
| `.knowledge-types.yaml.example` | 삭제 | `.knowledge.yaml.example`로 완전 대체 |
| `.knowledge.yaml.example` | 신규 | 6개 섹션 전체 스키마, 중립 기본값, 상세 주석·사용 설명서, 한국어/영어 볼트 커스터마이징 예시 |
| `.env.example` | 수정 | `.knowledge.yaml.example` 복사 안내 및 선택적 `KNOWLEDGE_CONFIG_PATH` 주석 추가 |
| `src/knowledge_mcp/vault_config.py` | 신규 | 불변 `VaultConfig` 및 하위 6개 config 데이터클래스, YAML 로더, 엄격 스키마 검증(unknown key 거부), 타임존 파서, `indexing_fingerprint()` |
| `src/knowledge_mcp/config.py` | 수정 | `Settings`에 `config_path: Path | None = None`, `vault_config: VaultConfig` 로딩/보유, `KNOWLEDGE_CONFIG_PATH` 파싱, `from_paths()` 지원 |
| `src/knowledge_mcp/documents.py` | 수정 | 하드코딩 상수 제거(중립 기본 상수는 테스트 호환용 참조 유지 가능), `discover_sources`/`parse_source`/`chunk_document`가 `VaultConfig`를 사용해 탐색·분류·코드블록·연관섹션·메타데이터·날짜·청킹 수행 |
| `src/knowledge_mcp/indexer.py` | 수정 | `vault_config.chunking` 적용, `_metadata_inputs()`에서 `.knowledge-types.yaml` 제거 및 `sidecar_suffix` 적용, `_indexing_inputs()`에 `vault_config_hash`와 `bm25_options` 반영 |
| `src/knowledge_mcp/search.py` | 수정 | `SEOUL` 고정 제거 → `tzinfo` 파라미터 수용, `SearchRequest.limit` 정적 상한(`le=20`) 해제(런타임 `max_limit` 검증으로 이관) |
| `src/knowledge_mcp/qdrant_store.py` | 수정 | `bm25_options`, `prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `tzinfo`를 `settings.vault_config`에서 소비 |
| `src/knowledge_mcp/retrieval.py` | 수정 | `rerank_candidates`, `max_chunks_per_source`를 설정에서 소비 |
| `src/knowledge_mcp/server.py` | 수정 | `find()`에서 `default_limit`/`max_limit` 적용·검증, `status()`/`read_index_status()`에 `config_source` 노출 |
| `src/knowledge_mcp/daemon.py` | 수정 | 백그라운드 스폰 환경에 `KNOWLEDGE_CONFIG_PATH` 전파 |
| `src/knowledge_mcp/daemon_client.py` | 수정 | `format_status_text()`에 `config_source` 표시 |
| `src/knowledge_mcp/cli.py` | 수정 | `find -n/--limit` 기본값을 `None`으로 변경(미지정 시 데몬 `default_limit` 적용), `MultiModelStore`에 `settings` 전달 |
| `tests/test_vault_config.py` | 신규 | `VaultConfig` 기본값, 부분 오버라이드, 알 수 없는 키/범위/정규식/타임존 Fail-Fast, `indexing_fingerprint()` 불변성(retrieval 비감응 vs indexing 감응), 경량 import 검증 |
| `tests/test_config.py` | 수정 | `KNOWLEDGE_CONFIG_PATH`, `.knowledge.yaml` 로딩/부재/오류 Fail-Fast 검증 |
| `tests/test_inference_precision.py` | 수정 | `Settings` tail field assertion 갱신 |
| `tests/test_documents.py` | 수정 | `.knowledge-types.yaml` → `.knowledge.yaml` 전환, 중립 기본값 검증, 코드 블록 4모드, 연관 문서 선언형+정규식, 메타데이터 별칭/보안 매핑/타임존/date_sources, 커스텀 청킹/프리픽스 테스트 |
| `tests/test_indexer.py` | 수정 | `.knowledge.yaml` 변경 시 `vault_config_hash` 기반 증분 재색인, `retrieval` 변경 시 무재색인, 커스텀 `max_tokens`/`overlap`/`bm25` 및 `sidecar_suffix` 검증 |
| `tests/test_qdrant_integration.py` | 수정 | 커스텀 `bm25`, `prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `timezone` 검증 |
| `tests/test_retrieval.py` | 수정 | 커스텀 `rerank_candidates`, `max_chunks_per_source` 검증 |
| `tests/test_server.py` | 수정 | `default_limit`/`max_limit` 적용·검증 및 `status`의 `config_source` 노출 검증 |
| `tests/test_cli_paths.py` | 수정 | `find` 기본 `limit=None` 전달 및 `knowledge_mcp.vault_config` 경량 import 격리 검증 추가 |
| `docs/metadata-and-configuration.md` | 수정 | `.knowledge.yaml` 통합 설정 가이드 전면 갱신 |
| `README.md`, `docs/user-guide-ko.md`, `.agents/skills/querying-obsidian-knowledge/SKILL.md` | 수정 | `.knowledge-types.yaml` 참조를 `.knowledge.yaml`로 전면 갱신 |
| `.knowledge.yaml` (로컬, git-ignored) | 신규(로컬) | 작성자 본인 볼트용 설정 마이그레이션(기존 4개 `types` 규칙 + 한국어 18개 연관 헤딩 + 이모지 8종 + `(Links)` + `timezone: Asia/Seoul`) |

---

### Task 1: `src/knowledge_mcp/vault_config.py` 불변 설정 모델 및 엄격 YAML 로더 구현

**Files:**
- Modify: `pyproject.toml`
- Create: `src/knowledge_mcp/vault_config.py`
- Create: `tests/test_vault_config.py`

**Interfaces:**
- Produces:
  - `DiscoveryConfig`, `TypesConfig`, `CodeBlocksConfig`, `RelatedSectionsConfig`, `MarkdownConfig`, `MetadataFieldsConfig`, `SecurityConfig`, `MetadataConfig`, `EmbeddingPrefixConfig`, `ChunkingConfig`, `Bm25Config`, `RetrievalConfig`, `VaultConfig` (all `@dataclass(frozen=True, slots=True)`)
  - `load_vault_config(project_root: Path, *, config_path: Path | None = None) -> VaultConfig`
  - `VaultConfig.config_source: Literal["defaults", "file", "custom_file"]`
  - `VaultConfig.indexing_fingerprint() -> str` (SHA-256 of canonical JSON for `discovery`, `types`, `markdown`, `metadata`, `chunking`)
  - `RelatedSectionsConfig.normalize_heading(heading: str) -> str` & `is_related_heading(heading: str) -> bool`
  - `CodeBlocksConfig.should_exclude(lang: str) -> bool`
  - `TypesConfig.classify(relative_path: str) -> tuple[str, str]` (compiled `pathspec` rules)
  - `MetadataConfig.tzinfo` property (`tzinfo` resolution for `"local"`, `"UTC"`, `"Z"`, `±HH:MM`, IANA)

- [ ] **Step 1: `tests/test_vault_config.py`에 실패 테스트 작성**
  - 파일 미존재 시 중립 기본값(`config_source == "defaults"`, `related_sections.headings == ()`, `types.rules == ()`, `chunking.max_tokens == 400`, `retrieval.max_chunks_per_source == 2`, `metadata.timezone == "local"`) 확인
  - 빈 YAML 파일 / 부분 오버라이드 YAML 파일 병합 확인
  - 알 수 없는 최상위/중첩 키(오타) 시 즉시 `ValueError` 발생 확인
  - 잘못된 범위(`max_tokens <= 0`, `overlap_tokens >= max_tokens`, `default_limit > max_limit`, 지원 외 확장자 `.docx`, `security.public_values`와 `private_values` 교집합, 잘못된 정규식, 잘못된 타임존, 중복/미지원 `date_sources`) Fail-Fast 확인
  - `indexing_fingerprint()`가 `chunking`/`markdown`/`types`/`metadata`/`discovery` 변경 시 달라지고, `retrieval`의 검색 전용 필드(`max_chunks_per_source`, `prefetch_limit`, `default_limit`) 변경 시 동일하게 유지되는지 확인
  - 타임존 해석 테스트: `"local"`, `"UTC"`, `"+09:00"`, `"-05:30"`, `"Asia/Seoul"`
  - `config_path` 명시 지정 시 파일 부재 Fail-Fast 및 존재 시 `config_source == "custom_file"` 확인
- [ ] **Step 2: 실패 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_vault_config.py`)
- [ ] **Step 3: `pyproject.toml`에 Windows용 `tzdata` 추가 및 `src/knowledge_mcp/vault_config.py` 구현**
  - stdlib + `yaml` + `pathspec`만 import하여 경량 제약 준수
  - `TypesConfig` 및 `RelatedSectionsConfig`의 정규식·`pathspec`은 로드 시 1회 컴파일해 파싱 성능 확보
- [ ] **Step 4: 테스트 통과 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_vault_config.py`)

---

### Task 2: `Settings` 통합 및 `.env` / `.gitignore` / `.knowledge.yaml.example` 정비

**Files:**
- Modify: `src/knowledge_mcp/config.py`
- Modify: `src/knowledge_mcp/daemon.py`
- Modify: `.gitignore`
- Delete: `.knowledge-types.yaml.example`
- Create: `.knowledge.yaml.example`
- Modify: `.env.example`
- Modify: `tests/test_config.py`
- Modify: `tests/test_inference_precision.py`
- Modify: `tests/test_cli_paths.py`

**Interfaces:**
- Consumes: `load_vault_config()` from `vault_config.py`
- Produces:
  - `Settings.config_path: Path | None = None`
  - `Settings.vault_config: VaultConfig | None = None` (`__post_init__`에서 `None`이면 `load_vault_config(self.project_root, config_path=self.config_path)` 자동 로드)
  - `Settings.from_env()`에서 `KNOWLEDGE_CONFIG_PATH` 파싱(상대 경로는 `project_root` 기준 해석)
  - `daemon._start_daemon_locked()`에서 `KNOWLEDGE_CONFIG_PATH` 환경변수 전파

- [ ] **Step 1: `tests/test_config.py`, `tests/test_inference_precision.py`, `tests/test_cli_paths.py`에 실패 테스트 추가/갱신**
  - `Settings.from_env()` 및 `Settings.from_paths()`가 `project_root/.knowledge.yaml` 자동 로드 및 미존재 시 `defaults` 폴백 검증
  - `KNOWLEDGE_CONFIG_PATH` 상대/절대 경로 오버라이드 및 부재 시 Fail-Fast 검증
  - `test_inference_precision.py`의 `Settings` 마지막 필드 단언 갱신
  - `test_cli_paths.py` 경량 import 격리 테스트에 `knowledge_mcp.vault_config` 포함
- [ ] **Step 2: 실패 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_config.py tests/test_inference_precision.py tests/test_cli_paths.py`)
- [ ] **Step 3: `config.py`, `daemon.py`, `.gitignore`, `.env.example`, `.knowledge.yaml.example` 구현 및 `.knowledge-types.yaml.example` 삭제**
  - `.knowledge.yaml.example`에 6개 섹션 전체의 상세한 한국어/영문 주석 설명서, 기본값, 한국어/영어 볼트용 예시(연관 문서 헤딩·이모지·`(Links)`, Frontmatter 별칭 등) 수록
- [ ] **Step 4: 테스트 통과 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_config.py tests/test_inference_precision.py tests/test_cli_paths.py`)

---

### Task 3: `documents.py` 하드코딩 전면 제거 및 `VaultConfig` 연동

**Files:**
- Modify: `src/knowledge_mcp/documents.py`
- Modify: `tests/test_documents.py`
- Modify: `tests/test_resource_limits.py` (호환성 확인)

**Interfaces:**
- Consumes: `settings.vault_config` (`discovery`, `types`, `markdown`, `metadata`, `chunking`)
- Produces:
  - `discover_sources(settings)`: `discovery.extensions`, `discovery.max_file_size_bytes` 적용
  - `parse_source(path, settings)`:
    - `discovery.extensions` & `max_file_size_bytes` 검증
    - `metadata.sidecar_suffix`, `metadata.fields` 별칭 조회, `metadata.security` 값 매핑, `metadata.timezone`, `metadata.date_sources` 순서 적용
    - `types.classify(relative.as_posix())` 적용 (`.knowledge-types.yaml` 파일 직접 읽기 제거)
    - `_markdown_sections(lines, body_start, markdown_config)`: `code_blocks` 4모드(`exclude_all`, `include_all`, `exclude_languages`, `include_languages`), `preserve_code_only_heading`, `related_sections` 선언형+정규식 매칭 적용
  - `chunk_document(document, tokenizer, max_tokens=..., overlap_tokens=..., *, chunking_config=None)`:
    - `chunking_config` 전달 시 `max_tokens`, `overlap_tokens`, `merge_same_heading`, `embedding_prefix` 설정 사용 (기존 직접 호출 시그니처 하위 호환 유지)

- [ ] **Step 1: `tests/test_documents.py`에 실패 테스트 작성 및 기존 테스트 업데이트**
  - `.knowledge-types.yaml` 사용 테스트를 `.knowledge.yaml`의 `types.rules` 스키마로 전환
  - 타임존 의존 테스트(`+09:00`)는 테스트 픽스처/YAML에 `metadata.timezone: "+09:00"`(또는 `"Asia/Seoul"`)을 명시해 Windows/Linux CI 독립성 보장 + `"local"` / `"UTC"` 테스트 추가
  - 중립 기본값에서 한국어 헤딩(`## 🔗 연결된 지식 (Links)`)이 기본 제외되지 않음을 확인하고, `.knowledge.yaml`에 선언형 규칙(`headings`, `strip_leading_numbers`, `strip_leading_prefixes`, `strip_trailing_suffixes`)과 `heading_patterns`를 설정했을 때 정확히 제외·`related_links_lines` 기록됨을 검증
  - `code_blocks.mode` 4종(`exclude_all`, `include_all`, `exclude_languages`, `include_languages`) 및 `preserve_code_only_heading: false` 검증 (특히 `include_all`에서도 코드 블록 내 `# 주석`이 헤딩으로 오인되지 않음 확인)
  - `metadata.fields` 별칭(`created`, `date`, `type`, `visibility`), `security` 커스텀 값(`confidential` → `private`), `sidecar_suffix`, `date_sources: ["frontmatter", "filesystem"]`(git 미호출 검증) 테스트
  - `discovery.extensions` (예: `[".md"]`로 `.txt`/`.pdf` 제외), `max_file_size_mb` 커스텀 테스트
  - `chunking`: `merge_same_heading: false`, `embedding_prefix.enabled: false`, 커스텀 `heading_separator: " / "` 테스트
- [ ] **Step 2: 실패 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_documents.py`)
- [ ] **Step 3: `src/knowledge_mcp/documents.py` 리팩터링 구현**
  - 개인 볼트 전용 `RELATED_SECTION_HEADINGS`, `_LEADING_HEADING_DECORATION`, `_TRAILING_LINKS_SUFFIX`, `SEOUL` 하드코딩 제거
  - `MAX_FILE_SIZE_BYTES = 30 * 1024 * 1024` 등 기본 상수명은 `test_resource_limits.py` 등 호환성을 위해 중립 기본값 상수로 유지
- [ ] **Step 4: 테스트 통과 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_documents.py tests/test_resource_limits.py`)

---

### Task 4: `indexer.py` 청킹 설정·시그니처 해시·Sidecar·BM25 연동

**Files:**
- Modify: `src/knowledge_mcp/indexer.py`
- Modify: `tests/test_indexer.py`

**Interfaces:**
- Consumes: `self.settings.vault_config`
- Produces:
  - `_chunks(document)`가 `chunk_document(document, self.tokenizer, chunking_config=self.settings.vault_config.chunking)` 호출
  - `_metadata_paths(path)`가 설정된 `sidecar_suffix`만 반환 (`.knowledge-types.yaml` 경로 제거)
  - `_indexing_inputs()`에 `"vault_config_hash": self.settings.vault_config.indexing_fingerprint()`와 `"bm25_options": self.settings.vault_config.retrieval.bm25_options()` 포함
  - `backfill_embedding_text()` 컬렉션 메타데이터 비교 시 `self.settings.vault_config.retrieval.bm25_options()` 사용

- [ ] **Step 1: `tests/test_indexer.py`에 실패 테스트 추가 및 `.knowledge-types.yaml` 테스트 전환**
  - `.knowledge.yaml`의 `types`/`markdown`/`chunking`/`metadata` 수정 후 새 `Settings`로 `sync()` 실행 시 `vault_config_hash` 변화로 자동 재색인(`changed == 1`)됨을 검증
  - `.knowledge.yaml`의 `retrieval.max_chunks_per_source`만 수정 후 `sync()` 실행 시 `vault_config_hash`가 동일해 불필요한 재색인이 발생하지 않음(`unchanged == 1`)을 검증
  - 커스텀 `chunking.max_tokens`/`overlap_tokens`와 커스텀 `metadata.sidecar_suffix`가 실제 청킹과 증분 감지에 반영됨을 검증
- [ ] **Step 2: 실패 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_indexer.py`)
- [ ] **Step 3: `src/knowledge_mcp/indexer.py` 구현**
- [ ] **Step 4: 테스트 통과 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_indexer.py`)

---

### Task 5: 검색·리랭킹·MCP/HTTP/CLI 계층(`search.py`, `qdrant_store.py`, `retrieval.py`, `server.py`, `cli.py`, `daemon_client.py`) 연동

**Files:**
- Modify: `src/knowledge_mcp/search.py`
- Modify: `src/knowledge_mcp/qdrant_store.py`
- Modify: `src/knowledge_mcp/retrieval.py`
- Modify: `src/knowledge_mcp/server.py`
- Modify: `src/knowledge_mcp/cli.py`
- Modify: `src/knowledge_mcp/daemon_client.py`
- Modify: `tests/test_qdrant_integration.py`
- Modify: `tests/test_retrieval.py`
- Modify: `tests/test_server.py`
- Modify: `tests/test_http_api.py`
- Modify: `tests/test_cli_paths.py`

**Interfaces:**
- `search_filter(request: SearchRequest, *, tzinfo: tzinfo = ...) -> models.Filter`
- `SearchRequest.limit: int = Field(default=8, ge=1)` (상한은 `KnowledgeApplication.find()`에서 `vault_config.retrieval.max_limit` 검증)
- `KnowledgeStore`: `bm25_options`, `prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `tzinfo`를 `self.settings.vault_config`에서 사용
- `MultiModelStore(stores, reranker, *, retrieval_config=None)`: `rerank_candidates`, `max_chunks_per_source`를 `retrieval_config`에서 사용
- `KnowledgeApplication.find(limit: int | None = None, ...)`: `None`이면 `default_limit` 적용, `> max_limit`이면 `ValueError`/`ValidationError` 거부
- `KnowledgeApplication.status()` & `read_index_status()`: `"config_source": self.settings.vault_config.config_source` 포함
- `daemon_client.format_status_text()`: `config_source` 출력
- `cli.py`: `find -n/--limit` 기본값 `None`(지정 시에만 payload에 `limit` 포함), `_dependencies()`가 `MultiModelStore`에 `settings.vault_config.retrieval` 전달

- [ ] **Step 1: 실패 테스트 작성**
  - `tests/test_qdrant_integration.py`: 커스텀 `bm25`, `prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `timezone` 날짜 경계 필터 테스트
  - `tests/test_retrieval.py`: 커스텀 `rerank_candidates`와 `max_chunks_per_source` (예: 3개 허용 / 1개 제한) 테스트
  - `tests/test_server.py` & `tests/test_http_api.py`: `limit` 생략 시 `retrieval.default_limit` 적용, `retrieval.max_limit` 초과 시 거부(422/에러), `status`에 `config_source` 포함(경로 비노출) 확인
  - `tests/test_cli_paths.py`: `find`에서 `-n` 생략 시 `limit` 미포함 또는 데몬 기본값 위임, `format_status_text`에 `config_source` 출력 확인
- [ ] **Step 2: 실패 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_qdrant_integration.py tests/test_retrieval.py tests/test_server.py tests/test_http_api.py tests/test_cli_paths.py`)
- [ ] **Step 3: 6개 소스 파일 구현**
- [ ] **Step 4: 테스트 통과 확인** (`./.venv/Scripts/python.exe -m pytest tests/test_qdrant_integration.py tests/test_retrieval.py tests/test_server.py tests/test_http_api.py tests/test_cli_paths.py`)

---

### Task 6: 문서·스킬 동기화, 전체 테스트 검증 및 본인 로컬 `.knowledge.yaml` 마이그레이션

**Files:**
- Modify: `docs/metadata-and-configuration.md`
- Modify: `README.md`
- Modify: `docs/user-guide-ko.md`
- Modify: `.agents/skills/querying-obsidian-knowledge/SKILL.md`
- Create (local, git-ignored): `.knowledge.yaml`

- [ ] **Step 1: 문서 및 스킬 전면 업데이트**
  - `docs/metadata-and-configuration.md`: `.knowledge-types.yaml` 설명을 `.knowledge.yaml` 6개 섹션 전체 가이드로 개편(중립 기본값, Fail-Fast, 재기동 반영, `KNOWLEDGE_CONFIG_PATH`, `bm25` 변경 시 `--rebuild` 주의사항 포함)
  - `README.md`, `docs/user-guide-ko.md`, `.agents/skills/querying-obsidian-knowledge/SKILL.md`: `.knowledge-types.yaml` 참조를 모두 `.knowledge.yaml` / `.knowledge.yaml.example`로 일관 교체
- [ ] **Step 2: 전체 테스트 스위트 실행 및 무회귀 검증**
  - `./.venv/Scripts/python.exe -m pytest` 전수 통과 확인
  - `git grep -n "knowledge-types"` 실행해 문서·코드에 의도치 않은 구버전 잔재가 없는지 확인(과거 날짜 히스토리 스펙/플랜 문서는 보존)
- [ ] **Step 3: 작성자 본인 로컬 `.knowledge.yaml`(git-ignored) 생성 및 실전 동작 검증**
  - 기존 로컬 `.knowledge-types.yaml`의 4개 규칙(`diary`, `brainstorming`, `award`, `experience`) + 기존 한국어 연관 문서 18개 헤딩 + 이모지 8종 + `(Links)`/`(Quick Links)` + `timezone: "Asia/Seoul"`을 담은 로컬 `.knowledge.yaml` 작성
  - `git status`로 `.knowledge.yaml`이 git-ignored 상태임을 확인
  - (사용자 승인 시) 데몬 재기동(`daemon stop` → `daemon start`), `knowledge-mcp status --text`로 `config_source: file` 확인, 증분 색인(`knowledge-mcp index`) 및 샘플 검색 검증 수행
