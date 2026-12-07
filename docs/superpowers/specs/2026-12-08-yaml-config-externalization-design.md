# `.knowledge.yaml` 통합 설정 외부화 설계 스펙

**작성일:** 2026-12-08  
**대상 저장소:** `obsidian-knowledge-mcp`  
**배경:** 사내·타인 환경에서 이 프로젝트를 클론해 사용할 때 각 사용자의 Obsidian 볼트 구조, 문서 양식, 메타데이터 키, 청킹·검색 요구가 모두 다르지만, 현재 파이썬 코드 곳곳에 개인 볼트 전용 규칙과 파라미터가 하드코딩되어 있어 코드 수정 없이 커스터마이징할 수 없는 문제를 해결한다.

---

## 1. 현황 전수 조사 (`src/knowledge_mcp/` 20개 모듈)

전체 파이썬 모듈을 전수 조사해 확인한 하드코딩 지점은 4개 영역으로 분류된다.

| 영역 | 현재 위치 | 하드코딩 항목 |
| :--- | :--- | :--- |
| **문서 탐색 · 분류** | `documents.py:22, 51, 477-491`, `indexer.py:405` | `SOURCE_SUFFIXES = {".md", ".txt", ".pdf"}`, `MAX_FILE_SIZE_BYTES = 30MB`, `.knowledge-types.yaml` 분리 관리, 기본 `document_type = "other"` |
| **마크다운 파싱 · 제외** | `documents.py:25-50, 303-440` | 개인 볼트 한국어 연관 문서 헤딩 18개(`RELATED_SECTION_HEADINGS`), 앞쪽 번호·이모지 8종(`🔗🧭📚🛑📊📝💼🎓`), 뒤쪽 `(Links)`/`(Quick Links)` 접미사, 펜스 코드 블록 일괄 제외 및 코드 전용 헤딩 최소 청크 유지 정책 |
| **메타데이터 · 날짜 · 보안** | `documents.py:21, 149, 186-191, 293-300, 493-541`, `search.py:9, 70, 83-84`, `qdrant_store.py:107` | Frontmatter/Sidecar 키명(`title`, `document_type`, `security`, `created_at`, `modified_at`), Sidecar 접미사(`.meta.yaml`), 보안 등급 기본값(`public`) 및 허용값(`public`/`private`), 타임존 `SEOUL(UTC+9)` 고정, 날짜 소스 순서(`frontmatter → git → filesystem`) 고정 |
| **청킹 · 검색 · 리랭킹** | `documents.py:209-252, 554-610`, `indexer.py:20, 372-373`, `qdrant_store.py:18, 200-249`, `retrieval.py:21-38`, `search.py:25`, `server.py:40, 194`, `cli.py:93` | `max_tokens=400`, `overlap_tokens=60` (중복 하드코딩), 임베딩 프리픽스 형식(`title` + `" > "` + `heading_path`), 동일 헤딩 문단 병합(`merge_same_heading`), `PARSER_CHUNKER_SCHEMA`, `prefetch_limit=20`, `rerank_candidates=40`, `max_chunks_per_source=2` (중복 하드코딩), `default_limit=8`, `max_limit=20`, `BM25_OPTIONS` |

---

## 2. 확정된 설계 결정 (7대 원칙)

1. **단일 설정 파일 통합 (`.knowledge.yaml`)**
   - 프로젝트 루트의 `.knowledge.yaml`(git-ignored)로 기존 `.knowledge-types.yaml`을 **하위 호환 없이 완전 대체**한다.
   - 기존 `.knowledge-types.yaml.example`은 삭제하고, 주석형 사용 설명서와 기본값·예시를 담은 `.knowledge.yaml.example`을 git에 추적한다.
   - 관심사 분리 유지:
     - `.env`: 머신/인프라 설정(볼트·프로젝트 경로, Qdrant 바이너리·URL·스토리지, 모델명, CUDA/CPU 정밀도·배치, 데몬 타임아웃·로그 보존, 선택적 `KNOWLEDGE_CONFIG_PATH`)
     - `.knowledgeignore` (+ `.knowledgeignore.local`): gitwildmatch 기반 파일/폴더 제외 규칙
     - `.knowledge.yaml`: 볼트 문서 양식·파싱·메타데이터·청킹·검색 전략
2. **외부화 범위 (6개 최상위 섹션)**
   - `discovery`, `types`, `markdown`, `metadata`, `chunking`, `retrieval` 6개 영역을 `.knowledge.yaml`로 외부화한다.
   - 임베딩/리랭커 모델명과 벡터 차원(1024)은 하드웨어 및 컬렉션 스키마 정체성에 묶여 있으므로 `.env` 영역에 유지한다.
3. **중립 기본값 + 상태 표시 + Fail-Fast 검증**
   - `.knowledge.yaml`이 없을 때(그리고 `KNOWLEDGE_CONFIG_PATH`가 명시되지 않았을 때): 에러로 중단하지 않고 **완전 중립적인 코드 기본값**으로 정상 동작한다.
   - `knowledge-index-status` 및 `/api/status`, `knowledge-mcp status --text`에 `config_source` (`"defaults"` | `"file"` | `"custom_file"`)를 노출해 사용자가 현재 커스텀 설정 적용 여부를 즉시 확인할 수 있게 한다.
   - `.knowledge.yaml` 파일이 존재할 때:
     - 빈 파일이거나 일부 키만 작성된 경우: 작성된 항목만 덮어쓰고 나머지는 기본값을 사용한다.
     - YAML 문법 오류, **알 수 없는 키(오타)**, 잘못된 타입/범위, 잘못된 정규식·타임존 등이 있으면 **즉시 `ValueError`로 Fail-Fast**한다.
4. **데몬 기동 시 1회 불변 로드 (No Hot-Reload)**
   - `.knowledge.yaml`은 `Settings` 로딩 시점에 1회 읽어 불변(`frozen=True, slots=True`) `VaultConfig` 데이터클래스로 결합한다.
   - 설정 수정 시 `.env`와 동일하게 `knowledge-mcp daemon stop` → `start` 재기동으로 반영하며, 기동 중 파싱·색인·검색 간 설정 불일치를 원천 차단한다.
   - 색인 결과에 영향을 주는 정규화 설정 해시(`vault_config.indexing_fingerprint()`)를 `indexer.py`의 `_indexing_inputs()`에 포함해, 재기동 후 부트스트랩 `sync`(또는 `knowledge-mcp index`)에서 변경 사항이 자동 재색인되도록 한다.
5. **파일 경로 탐색 및 오버라이드**
   - 기본 경로: `settings.project_root / ".knowledge.yaml"`.
   - 환경변수 오버라이드: `.env`에 `KNOWLEDGE_CONFIG_PATH`가 설정되어 있으면 해당 경로를 사용한다(상대 경로는 `project_root` 기준으로 해석).
   - **명시 경로 Fail-Fast**: `KNOWLEDGE_CONFIG_PATH`가 지정되었는데 파일이 존재하지 않으면 즉시 `ValueError`를 발생시킨다.
   - 백그라운드 데몬 스폰 시(`daemon.py`) `KNOWLEDGE_CONFIG_PATH`가 설정된 경우 자식 환경변수로 전파한다.
6. **`markdown.related_sections` 선언형 스키마 + 선택적 정규식**
   - 일반 사용자가 정규식 없이 이모지·접두사·접미사를 관리할 수 있도록 선언형 필드(`headings`, `strip_leading_numbers`, `strip_leading_prefixes`, `strip_trailing_suffixes`)를 기본 제공하고, 특수 양식용 고급 필드 `heading_patterns`(정규식 리스트)를 선택 지원한다.
   - 코드 기본값에서는 개인 볼트 전용 한국어 18개 헤딩·이모지 8종·`(Links)` 접미사를 모두 제거하고 중립 상태(`headings: []`, `strip_leading_prefixes: []`, `strip_trailing_suffixes: []`, `strip_leading_numbers: true`)로 둔다.
7. **`metadata.date_sources` 단순화 (YAGNI)**
   - 기존 3단계 소스(`frontmatter`, `git`, `filesystem`)의 순서와 활성화 여부만 YAML에서 제어한다. 신규 `filename` 날짜 파서는 도입하지 않는다.

---

## 3. `.knowledge.yaml` 전체 스키마 및 중립 기본값

```yaml
discovery:
  # 색인 대상 확장자 (지원 파서 {.md, .txt, .pdf}의 비어 있지 않은 부분집합)
  extensions: [".md", ".txt", ".pdf"]
  # 단일 파일 최대 크기 (MB, > 0)
  max_file_size_mb: 30

types:
  # 어떤 규칙에도 매칭되지 않은 문서의 기본 document_type (비어 있지 않은 문자열)
  default: "other"
  # gitwildmatch 경로 규칙 (위에서 아래로 첫 매칭 적용, Frontmatter/Sidecar가 최우선)
  rules: {}
  # 예시:
  # rules:
  #   diary:
  #     paths:
  #       - "Daily/**"

markdown:
  code_blocks:
    # exclude_all | include_all | exclude_languages | include_languages
    mode: "exclude_all"
    # exclude_languages / include_languages 모드에서 매칭할 펜스 언어 태그 목록 (대소문자 무시)
    languages: []
    # 본문 산문 없이 코드 블록만 있는 섹션에서 헤딩 텍스트 1줄 최소 청크 보존 여부
    preserve_code_only_heading: true
  related_sections:
    # 제외할 정규화 헤딩 제목 목록 (정확 일치, 코드 기본값 비어 있음)
    headings: []
    # 정규화 시 앞쪽 섹션 번호(예: "1. ", "3.2 ") 반복 제거 여부
    strip_leading_numbers: true
    # 정규화 시 앞쪽 장식 기호·이모지 목록 (variation selector \ufe0f 및 공백 포함 반복 제거)
    strip_leading_prefixes: []
    # 정규화 시 뒤쪽 보조 표기 목록 (대소문자 무시 제거, 예: "(Links)")
    strip_trailing_suffixes: []
    # (고급) 정규화된 헤딩 또는 원문 헤딩과 매칭할 추가 정규식 목록 (re.search)
    heading_patterns: []

metadata:
  # TXT/PDF용 Sidecar YAML 접미사 (비어 있지 않은 문자열, '.'으로 시작)
  sidecar_suffix: ".meta.yaml"
  # Frontmatter/Sidecar에서 조회할 키 이름 (문자열 또는 우선순위 리스트)
  fields:
    title: ["title"]
    document_type: ["document_type"]
    security: ["security"]
    created_at: ["created_at"]
    modified_at: ["modified_at"]
  security:
    # security 필드가 없을 때 기본값 ("public" | "private")
    default: "public"
    # public / private로 인정할 Frontmatter 문자열 값 목록 (상호 배타적, 비어 있으면 안 됨)
    public_values: ["public"]
    private_values: ["private"]
  # 타임존: "local" | "UTC" | "Z" | "+HH:MM" | "-HH:MM" | IANA 이름(예: "Asia/Seoul")
  timezone: "local"
  # 날짜 추출 우선순위 ({"frontmatter", "git", "filesystem"}의 중복 없는 비어 있지 않은 부분순열)
  date_sources: ["frontmatter", "git", "filesystem"]

chunking:
  # 청크 최대 토큰 수 (>= 1)
  max_tokens: 400
  # 인접 청크 간 겹침 토큰 수 (0 <= overlap_tokens < max_tokens)
  overlap_tokens: 60
  # 동일 heading_path 내 인접 문단을 max_tokens 한도 내에서 "\n\n"으로 병합 (PDF 제외)
  merge_same_heading: true
  embedding_prefix:
    # 임베딩·리랭커 입력 상단에 제목/헤딩 경로 프리픽스 부착 여부
    enabled: true
    include_title: true
    include_headings: true
    heading_separator: " > "

retrieval:
  # Dense / BM25 각 브랜치별 1차 후보 추출 수 (>= 1)
  prefetch_limit: 20
  # RRF 융합 및 리랭커 입력 후보 상한 (>= 1)
  rerank_candidates: 40
  # 검색 결과에서 동일 문서(source_path)당 최대 반환 청크 수 (>= 1)
  max_chunks_per_source: 2
  # 검색 API/MCP/CLI에서 limit 미지정 시 기본 반환 개수 (1 <= default_limit <= max_limit)
  default_limit: 8
  # 검색 API/MCP/CLI에서 허용하는 최대 limit (>= default_limit)
  max_limit: 20
  # Qdrant 내장 BM25 옵션 (컬렉션 메타데이터에 기록되므로 변경 시 새 컬렉션 또는 --rebuild 필요)
  bm25:
    tokenizer: "multilingual"
    language: "none"
```

---

## 4. 핵심 동작 명세 및 엣지 케이스

### 4.1 코드 블록 필터링 (`markdown.code_blocks`)
- `mode == "exclude_all"`: 모든 펜스 코드 블록(```` ``` ````, `~~~`)을 본문에서 제외하고 `code_blocks` 포인터(`"L{start}-L{end} ({lang})"` 또는 `"L{start}-L{end}"`)로 기록한다. (기존 v2와 동일)
- `mode == "include_all"`: 펜스 코드 블록을 제외하지 않고 일반 본문 문단으로 유지한다. 단, 펜스 내부의 `# 주석`을 마크다운 헤딩으로 오인하지 않도록 펜스 상태 추적은 항상 유지한다.
- `mode == "exclude_languages"`: `fence_lang.lower()`가 `languages` 집합에 속할 때만 제외·포인터 기록하고, 나머지는 본문에 포함한다.
- `mode == "include_languages"`: `fence_lang.lower()`가 `languages` 집합에 속할 때만 본문에 포함하고, 나머지는 제외·포인터 기록한다.
- `preserve_code_only_heading`: 제외된 코드 블록만 있고 산문이 없는 헤딩 섹션에 대해 헤딩 텍스트 1줄 최소 `Section` 생성 여부를 제어한다.

### 4.2 연관 문서 섹션 정규화 (`markdown.related_sections`)
- `headings`와 `heading_patterns`가 모두 비어 있으면 연관 문서 제외는 비활성 상태가 된다.
- 헤딩 정규화 순서:
  1. 앞쪽 제거 루프: `strip_leading_numbers=True`이면 선행 번호 패턴(`^\d+(?:\.\d+)*\.?\s*`)을 제거하고, `strip_leading_prefixes`에 등록된 각 접두사(문자열의 이모지 variation selector `\ufe0f` 변형 포함)가 앞에 있으면 반복 제거한다.
  2. 뒤쪽 제거 루프: `strip_trailing_suffixes`의 각 항목(대소문자 무시, 앞 공백 포함)이 끝에 있으면 반복 제거한다.
  3. 매칭 판정: 정규화된 제목이 `headings` 집합에 정확 일치하거나, `heading_patterns` 중 하나가 정규화된 제목(또는 원문 제목)에 `re.search` 매칭되면 연관 문서 섹션으로 제외하고 `related_links_lines` 줄 범위를 기록한다.

### 4.3 타임존 해석 (`metadata.timezone`) — Windows/Linux 크로스 플랫폼 보장
- `"local"`: 실행 머신의 로컬 시스템 타임존(`datetime.now().astimezone().tzinfo`)을 사용한다.
- `"UTC"` / `"Z"`: `datetime.timezone.utc`.
- 고정 오프셋(`+HH:MM` / `-HH:MM`, 예: `"+09:00"`): `datetime.timezone(timedelta(...))`로 stdlib 직접 파싱한다.
- IANA 이름(예: `"Asia/Seoul"`): `zoneinfo.ZoneInfo(name)`으로 해석하며, Windows 환경에서도 IANA 이름이 바로 동작하도록 `pyproject.toml`에 `"tzdata>=2024.1; sys_platform == 'win32'"` 의존성을 추가한다. 해석 실패 시 즉시 `ValueError`로 Fail-Fast한다.
- 검색 필터(`search_filter`)의 `created_from`/`created_to`/`modified_from`/`modified_to` 날짜 경계 변환 역시 `SEOUL` 상수 대신 `vault_config.metadata.tzinfo`를 사용한다.

### 4.4 메타데이터 필드 별칭 및 보안 값 매핑 (`metadata.fields`, `metadata.security`)
- `fields.<name>`은 YAML에서 단일 문자열(`"created"`) 또는 우선순위 리스트(`["created_at", "created", "date"]`)를 모두 허용하고 내부적으로 `tuple[str, ...]`로 정규화한다.
- 문서 Frontmatter/Sidecar에서 리스트 순서대로 첫 번째 비어 있지 않은(`is not None` 및 빈 문자열 아님) 키 값을 채택한다.
- `security` 값이 `public_values`에 있으면 `"public"`, `private_values`에 있으면 `"private"`으로 정규화해 Qdrant에는 항상 표준값(`"public"` | `"private"`)만 저장한다. 둘 다 속하지 않으면 기존과 동일하게 `ValueError`를 발생시킨다.

### 4.5 증분 색인 무효화 · Qdrant 스키마 · `backfill-embedding-text`
- `VaultConfig.indexing_fingerprint()`는 색인 결과에 영향을 미치는 5개 영역(`discovery`, `types`, `markdown`, `metadata`, `chunking`)의 정규화 JSON 해시를 산출한다. (`retrieval`의 검색 전용 파라미터 `prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `default_limit`, `max_limit` 변경은 불필요한 재색인을 유발하지 않는다!)
- `indexer.py`:
  - `PARSER_CHUNKER_SCHEMA`는 파서 구현 세대 버전(`"documents-v3"` 또는 기존 호환 `"documents-v2"` + `vault_config` 해시)을 유지하며, `_indexing_inputs()`에 `"vault_config_hash": self.settings.vault_config.indexing_fingerprint()` 및 `"bm25_options": self.settings.vault_config.retrieval.bm25_options()`를 포함한다.
  - `_metadata_inputs()`는 이제 `.knowledge-types.yaml` 파일 해시 대신 `sidecar_hash`(설정된 `sidecar_suffix` 사용)만 추적한다. (`.knowledge.yaml` 전체 분류/파싱 변경은 불변 `vault_config_hash`로 일관되게 추적됨)
- `qdrant_store.py`:
  - `BM25_OPTIONS` 상수 대신 `self.settings.vault_config.retrieval.bm25_options()`를 컬렉션 생성·검증·upsert·query 전체에 일관되게 사용한다.
  - `hybrid_candidates()`는 `prefetch_limit`, `rerank_candidates`를, `hybrid_search()` 및 `retrieval.py`의 `MultiModelStore.hybrid_search()`는 `rerank_candidates`, `max_chunks_per_source`를 `settings.vault_config.retrieval`에서 읽는다.
- `search.py` / `server.py` / `cli.py`:
  - `SearchRequest.limit`은 `ge=1`만 정적 검증하고, 상한(`max_limit`)과 기본값(`default_limit`)은 `KnowledgeApplication.find()`에서 `settings.vault_config.retrieval` 기준으로 적용·검증한다.
  - `cli.py`의 `find -n/--limit`은 기본값 `None`으로 두어 미지정 시 데몬의 `default_limit`을 따른다.

### 4.6 개인 볼트 잔재 정리 & 로컬 마이그레이션
- `.gitignore`: `.knowledge-types.yaml` 대신 `.knowledge.yaml`을 추가한다(기존 로컬 `.knowledge-types.yaml` 정리는 마이그레이션 단계에서 안내).
- `src/knowledge_mcp/vault_config.py`는 stdlib + `PyYAML` + `pathspec`만 import하여 기존 경량 CLI import 격리 불변식(`torch`, `onnxruntime`, `fastembed`, `sentence_transformers`, `fastmcp`, `mcp`, `pydantic`, `starlette`, `httpx2` 미로드)을 100% 보존한다.
- 구현 완료 시 작성자 본인의 로컬 `.knowledge.yaml`(git-ignored)을 기존 `.knowledge-types.yaml` 4개 규칙 + 한국어 연관 문서 18개 헤딩 + 이모지 8종 + `(Links)`/`(Quick Links)` + `timezone: "Asia/Seoul"`으로 생성해 본인 볼트 동작 무회귀를 보장한다.

---

## 5. 글로벌 제약 조건

1. **경량 import 격리 유지**: `knowledge_mcp.cli`, `knowledge_mcp.daemon`, `knowledge_mcp.daemon_client`, `knowledge_mcp.service`, `knowledge_mcp.qdrant_process`, `knowledge_mcp.config`, `knowledge_mcp.vault_config` import 시 ML/MCP/HTTP 무거운 라이브러리가 로드되지 않아야 한다.
2. **프라이버시 유지**: `daemon.log`에는 `_EVENT_CODES`만 기록하며, `status` JSON의 `config_source` 역시 `"defaults"` | `"file"` | `"custom_file"` 식별자만 반환하고 로컬 절대 경로를 노출하지 않는다.
3. **크로스 플랫폼 CI 호환**: Windows(`windows-latest`) 및 Linux(`ubuntu-latest`, 시스템 타임존 UTC)에서 모든 기존·신규 테스트가 100% 통과해야 한다.
4. **기존 외부 인터페이스 보존**: `/mcp`, `/api/find`, `/api/status`, `/api/sync`, `/health`, CLI 명령어 및 종료 코드(`0`–`4`) 계약을 깨뜨리지 않는다.
