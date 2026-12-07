# 문서 메타데이터 및 설정 가이드

이 문서는 `obsidian-knowledge-mcp`에서 문서 메타데이터(Frontmatter, Sidecar YAML), 보안 등급(Security Level), 무시 패턴(`.knowledgeignore`), 그리고 통합 Vault 설정(`.knowledge.yaml`)을 구성하는 방법을 안내합니다.

---

## 1. 문서 메타데이터 설정 방법

문서의 생성일, 문서 유형, 보안 등급을 지정하면 `qdrant-find` 도구에서 정밀한 필터링(`document_type`, `created_from/to`, `modified_from/to`, `include_private`)이 가능합니다.

### 1.1 Markdown 문서 (.md)
Markdown 파일의 최상단에 `---`로 감싸진 YAML Frontmatter를 작성합니다.

```markdown
---
security: private
document_type: diary
created_at: 2026-01-15
tags:
  - personal
  - reflection
---

# 오늘의 회고

본문 내용이 여기에 들어갑니다...
```

> [!NOTE]
> 기존 볼트에서 다른 키명(예: `type`, `category`, `visibility`, `date`)을 이미 사용하고 있다면 `.knowledge.yaml`의 `metadata.fields`에서 키 우선순위 별칭을 매핑할 수 있습니다.

### 1.2 TXT 및 PDF 문서 (Sidecar YAML)
텍스트 파일이나 PDF 파일은 본문 내에 메타데이터를 직접 삽입하기 어려우므로, 대상 파일과 같은 디렉터리에 **동일한 파일명 뒤에 Sidecar 접미사(기본값 `.meta.yaml`)를 붙인 Sidecar 파일**을 생성합니다. Sidecar 접미사는 `.knowledge.yaml`의 `metadata.sidecar_suffix`로 변경할 수 있습니다.

- **원본 파일**: `2026-resume.pdf`
- **Sidecar 파일**: `2026-resume.pdf.meta.yaml`

```yaml
security: public
document_type: experience
created_at: 2026-02-01
modified_at: 2026-03-10
```

- **원본 파일**: `quick-memo.txt`
- **Sidecar 파일**: `quick-memo.txt.meta.yaml`

```yaml
security: private
document_type: note
```

---

## 2. 보안 등급 및 프라이버시 모델

### 2.1 `public` vs `private`
- **`public` (기본값)**: `security` 필드가 생략된 문서는 기본적으로 `metadata.security.default`(기본 `"public"`)로 분류됩니다.
- **`private`**: 문서 Frontmatter 또는 Sidecar YAML에 비공개 값(기본 `"private"`)을 명시한 문서가 `private`으로 분류됩니다.
- 볼트에서 `"open"`, `"confidential"` 같은 커스텀 값을 쓰고 있다면 `.knowledge.yaml`의 `metadata.security.public_values` / `private_values`로 표준값(`"public"` / `"private"`)에 매핑할 수 있습니다.

### 2.2 검색 필터 동작 (`include_private`)
- **`include_private=false` (기본값)**:
  - AI 에이전트(Codex, Claude Code, Antigravity)가 일상적인 코딩이나 질의를 수행할 때 개인 일기, 민감한 금융/계정 메모 등 `private`으로 지정된 청크가 컨텍스트로 유출되지 않도록 차단합니다.
- **`include_private=true`**:
  - 사용자가 명시적으로 "내 비공개 문서도 포함해서 찾아줘"라고 요청한 경우에만 필터를 해제하여 검색 결과에 포함시킵니다.

> [!WARNING]
> 이 기능은 프롬프트 컨텍스트 격리를 위한 **클라이언트 검색 필터**이며, 암호화 기반의 접근 제어나 인증(Authentication) 시스템이 아닙니다.

---

## 3. 색인 제외 규칙 (`.knowledgeignore`)

Vault 내부에서 색인하지 않을 디렉터리나 파일 패턴을 지정합니다.

- **위치**: 프로젝트 루트 폴더의 `.knowledgeignore` (선택적으로 `.knowledgeignore.local`, `.env`의 `KNOWLEDGE_EXTRA_IGNORES` 추가 가능)
- **문법**: `.gitignore`와 동일한 pathspec(`gitwildmatch`) 문법 지원

```text
# 템플릿 및 임시 폴더 제외
Templates/
.trash/
.obsidian/

# 특정 확장자나 대용량 바이너리 제외
*.canvas
*.excalidraw.md
archive/**/*.pdf

# 특정 개인 폴더 제외
Private/Confidential/
```

---

## 4. 통합 Vault 설정 (`.knowledge.yaml`)

`.knowledge.yaml`은 문서 탐색, 유형 분류, 마크다운 파싱, 메타데이터 매핑, 청킹, 검색·BM25 파라미터까지 6개 영역을 한 곳에서 선언적으로 제어합니다.

### 4.1 파일 위치, 중립 기본값 및 `config_source`

- **설정 방법**: 프로젝트 루트의 `.knowledge.yaml.example`을 `.knowledge.yaml`(git 추적 제외)로 복사해 수정하거나, `.env` / 환경변수 `KNOWLEDGE_CONFIG_PATH`에 사용자 지정 YAML 파일 경로를 지정합니다(상대 경로는 `KNOWLEDGE_PROJECT_ROOT` 기준 해석).
- **중립 기본값 (Zero-Config)**: `.knowledge.yaml`이 없고 `KNOWLEDGE_CONFIG_PATH`도 비어 있으면 언어·볼트 중립적인 내장 기본값으로 정상 동작합니다. 생략한 섹션이나 키 역시 내장 기본값을 자동으로 상속합니다.
- **`status`의 `config_source` 노출**: `knowledge-index-status`, `GET /api/status`, `knowledge-mcp status` 응답은 실제 경로를 노출하지 않고 설정 출처를 `config_source` 필드로 보고합니다.
  - `"defaults"`: `.knowledge.yaml`과 `KNOWLEDGE_CONFIG_PATH`가 모두 없어 내장 기본값 사용 중
  - `"file"`: 프로젝트 루트의 `.knowledge.yaml` 로드
  - `"custom_file"`: `KNOWLEDGE_CONFIG_PATH`로 지정한 파일 로드

### 4.2 엄격 검증 (Fail-Fast)

설정 파일은 기동 시 엄격하게 검증되며, 다음 문제가 있으면 **기동 시 즉시 `ValueError`로 중단**됩니다(오타나 잘못된 설정이 조용히 무시되지 않음).

- YAML 문법 오류 또는 루트/섹션 타입 불일치
- 스키마에 없는 알 수 없는 키(오타 포함)
- `KNOWLEDGE_CONFIG_PATH`에 지정한 파일이 존재하지 않는 경우
- 잘못된 값 범위: 지원하지 않는 `discovery.extensions`, `max_file_size_mb <= 0`, `chunking.max_tokens <= 0`, `overlap_tokens >= max_tokens`, `retrieval.default_limit > max_limit` 등
- `metadata.security.public_values`와 `private_values` 간 값 중복
- `markdown.related_sections.heading_patterns`의 잘못된 정규식
- 유효하지 않은 `metadata.timezone` 또는 중복·미지원 `metadata.date_sources`

### 4.3 반영 방식 (데몬 재기동 필요, No Hot-Reload)

- **데몬 재기동 필수**: `.knowledge.yaml`은 **기동 시 1회 불변 로드**되며 실행 중 핫 리로드를 지원하지 않습니다. 파일을 수정한 뒤에는 반드시 데몬을 중지하고 재시작해야 합니다.
  ```powershell
  .\.venv\Scripts\knowledge-mcp.exe daemon stop
  .\.venv\Scripts\knowledge-mcp.exe daemon start
  ```
- **색인 영향 설정 자동 재색인**: `discovery`, `types`, `markdown`, `metadata`, `chunking` 섹션의 변경은 정규화 지문(`vault_config_hash`)에 반영되므로, 데몬 재기동 후 다음 `sync`(기동 시 초기 동기화 포함)에서 영향받은 문서가 자동으로 재색인됩니다.
- **검색 전용 튜닝 분리**: `retrieval` 섹션 중 `bm25`를 제외한 검색 파라미터(`prefetch_limit`, `rerank_candidates`, `max_chunks_per_source`, `default_limit`, `max_limit`)만 수정한 경우에는 불필요한 문서 재색인을 유발하지 않습니다.
- **`retrieval.bm25` 변경 시 주의**: `bm25`(`tokenizer`, `language`) 옵션은 Qdrant 컬렉션 스키마 메타데이터에 저장됩니다. 따라서 `bm25` 설정을 바꾼 뒤에는 데몬 재기동 후 `.env`의 `KNOWLEDGE_COLLECTION`을 새 컬렉션 이름으로 지정하거나, 전체 재색인(`knowledge-mcp sync --rebuild` 또는 `knowledge-mcp rebuild`)을 실행해야 합니다.

### 4.4 6개 설정 섹션 상세 스키마

전체 주석형 템플릿은 저장소 루트의 [`.knowledge.yaml.example`](../.knowledge.yaml.example)에서 확인할 수 있습니다.

#### 1) `discovery` (문서 탐색 및 크기 상한)
```yaml
discovery:
  extensions: [".md", ".txt", ".pdf"]  # [".md", ".txt", ".pdf"] 중 비어 있지 않은 부분집합
  max_file_size_mb: 30                 # 양수(MB). discover_sources()가 파싱 전 제외하며, 직접 parse_source() 등에서는 skipped_large_file로 스킵
```

#### 2) `types` (문서 유형 자동 분류)
```yaml
types:
  default: "other"                     # 매칭되는 규칙이 없을 때 기본 document_type
  rules:                               # 볼트 루트 기준 gitwildmatch 패턴 (위에서 아래로 첫 매칭 적용)
    diary:
      paths:
        - "Daily/**"
        - "!Daily/templates/**"
    project:
      paths:
        - "Projects/**"
```
- 파일의 Frontmatter 또는 Sidecar YAML에 명시된 `document_type`(또는 `metadata.fields.document_type` 별칭)이 항상 경로 규칙보다 우선합니다.
- YAML 1.1에서 불리언으로 해석될 수 있는 유형 이름(예: `"on"`, `"no"`)은 반드시 따옴표로 감싸세요.

#### 3) `markdown` (코드 블록 필터링 및 연관 문서 섹션 제외)
```yaml
markdown:
  code_blocks:
    mode: "exclude_all"                # "exclude_all" | "include_all" | "exclude_languages" | "include_languages"
    languages: []                      # exclude_languages / include_languages 대상 언어 태그 (대소문자 무시)
    preserve_code_only_heading: true   # 산문 없이 제외된 코드 블록만 있는 섹션에서 헤딩 1줄 청크 보존
  related_sections:
    headings: []                       # 정규화된 헤딩과 정확 일치 시 제외할 섹션 목록 (기본 빈 목록 = 비활성)
    strip_leading_numbers: true        # 정규화 시 앞쪽 번호("1. ", "3.2 " 등) 반복 제거
    strip_leading_prefixes: []         # 앞쪽 장식 이모지/기호 반복 제거 (\ufe0f 변형 선택자 자동 처리)
    strip_trailing_suffixes: []        # 뒤쪽 보조 접미사 대소문자 무시 반복 제거 (예: "(Links)")
    heading_patterns: []               # (고급) 정규화 또는 원문 헤딩에 re.search 매칭할 정규식 목록
```
- `code_blocks.mode` 4가지 동작:
  - `"exclude_all"` *(기본)*: 모든 펜스 코드 블록을 본문·임베딩에서 제외하고 줄 범위 포인터(`SearchResult.code_blocks`)만 유지합니다.
  - `"include_all"`: 모든 펜스 코드 블록을 본문에 포함합니다.
  - `"exclude_languages"`: `languages`에 지정한 언어 태그의 펜스만 제외하고 나머지는 포함합니다.
  - `"include_languages"`: `languages`에 지정한 언어 태그의 펜스만 유지하고 나머지는 제외합니다.

#### 4) `metadata` (Sidecar · 필드 별칭 · 보안 매핑 · 타임존 · 날짜 소스)
```yaml
metadata:
  sidecar_suffix: ".meta.yaml"         # "."으로 시작하고 경로 구분자(/, \)가 없는 접미사
  fields:                              # 단일 문자열 또는 우선순위 리스트
    title: ["title"]
    document_type: ["document_type"]
    security: ["security"]
    created_at: ["created_at"]
    modified_at: ["modified_at"]
  security:
    default: "public"                  # "public" | "private"
    public_values: ["public"]          # 서로 중복되지 않는 비어 있지 않은 리스트
    private_values: ["private"]
  timezone: "local"                    # "local" | "UTC" | "Z" | "+HH:MM" | "-HH:MM" | IANA 이름(예: "Asia/Seoul")
  date_sources: ["frontmatter", "git", "filesystem"]  # 중복 없는 비어 있지 않은 부분순열
```
- `metadata.timezone`은 타임존 정보가 없는 날짜(naive date)의 해석과 검색 날짜 필터(`created_from/to`, `modified_from/to`)의 일자 경계(`00:00:00`~`23:59:59`) 계산에 일관되게 적용됩니다.

#### 5) `chunking` (토큰 청킹 및 임베딩 프리픽스)
```yaml
chunking:
  max_tokens: 400                      # 청크 최대 토큰 수 (>= 1)
  overlap_tokens: 60                   # 인접 청크 겹침 토큰 수 (0 <= overlap_tokens < max_tokens)
  merge_same_heading: true             # 동일 heading_path 인접 문단을 max_tokens까지 병합 (PDF 제외)
  embedding_prefix:
    enabled: true                      # 임베딩 및 리랭커 입력 상단에 프리픽스 부착 여부
    include_title: true
    include_headings: true
    heading_separator: " > "           # 요소 간 구분자 (빈 문자열 "" 허용)
```

#### 6) `retrieval` (검색 · RRF 융합 · 리랭킹 · BM25)
```yaml
retrieval:
  prefetch_limit: 20                   # Dense / BM25 각 브랜치 1차 후보 수 (>= 1)
  rerank_candidates: 40                # RRF 융합 후 Cross-Encoder 리랭커 전달 상한 (>= 1)
  max_chunks_per_source: 2             # 동일 문서(source_path)당 최대 반환 청크 수 (>= 1)
  default_limit: 8                     # 검색 시 limit 미지정 기본값 (>= 1)
  max_limit: 20                        # 검색 요청 허용 최대 limit (>= default_limit)
  bm25:
    tokenizer: "multilingual"          # Qdrant 내장 BM25 토크나이저
    language: "none"
```

---

## 5. 파일 크기 상한 정책

- 시스템 안정성 및 VRAM/메모리 고갈 방지를 위해 `.knowledge.yaml`의 `discovery.max_file_size_mb`(기본 **30MB**)를 초과하는 파일은 `discover_sources()` 단계에서 파싱 전에 색인 대상에서 자동으로 제외됩니다.
- `parse_source()`를 직접 호출하거나 탐색 이후 파일 크기가 상한을 초과한 대용량 파일은 에러 대신 `skipped_large_file`로 기록되어 정상 스킵 처리됩니다.
