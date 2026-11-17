# 마크다운 코드 블록 및 하단 연관 문서 제외 청킹 전략 구현 계획

> 작업 순서는 `superpowers:executing-plans`를 따른다. 각 작업은 실패하는 테스트를 확인한 뒤 구현하고, 통과 결과를 확인한 뒤 다음 작업으로 넘어간다.

**목표** — 마크다운 문서를 청킹할 때 펜스 코드 블록(` ``` `, `~~~`)과 문서 말미의 연관 문서(위키링크 목록) 섹션을 임베딩(`embedding_text`), BM25(`document`), 리랭커 입력에서 제외하여 검색 노이즈와 문서당 2청크 슬롯 잠식을 해소하고, 생략된 코드 블록 및 연관 문서 섹션의 줄 범위 포인터(`code_blocks`, `related_links_lines`)를 `SearchResult`의 별도 JSON 필드로 반환한다.

**배경 및 문제 근거** — `2026-11-14` 리랭커 문맥 입력(`embedding_text`) 실험(`.knowledge/reranker-input-eval/report.json`)에서 제목 질의 Recall@8은 4/10 → 10/10으로 개선되었으나, 세부 근거 포함률(`evidence`)이 19/20(본문 리랭킹) 및 17/20(RRF)에서 16/20으로 하락하는 현상(Case 16, 21, 27)이 확인되었다.
1. **코드 블록 슬롯 잠식 및 파서 오작동**: 볼트 내 263개 마크다운 문서 전체 줄(31,286줄) 중 19.3%(351개 블록, 6,038줄)가 펜스 코드 블록이다. 코드 기호가 400토큰 윈도우를 소모해 앞뒤 산문 문맥을 분절시키고, 문서 제목이 프리픽스로 붙은 코드 청크가 문서당 최대 2청크 상한(`top8`)을 차지해 실제 설명 산문 청크를 밀어낸다. 또한 현재 `_markdown_sections()`가 코드 펜스 상태를 추적하지 않아 코드 블록 내부의 `# 주석`을 마크다운 헤딩으로 오인하는 결함이 있다.
2. **하단 연관 문서 위키링크 오염**: 볼트 내 200개 섹션(`🔗 연결된 지식 (Links)`, `연결`, `관련 문서/기록/지식`, `원기록` 등)에 나열된 타 문서 위키링크(`[[경로|제목]]`)가 Dense·BM25 검색에서 타 문서 제목 질의와 오매칭(False Positive)되거나, 동일 문서 내에서 상위 2청크 슬롯을 점유한다.

**구성** — `src/knowledge_mcp/documents.py`의 마크다운 파서(`_markdown_sections`)와 청커(`chunk_document`)를 개편하고, `PARSER_CHUNKER_SCHEMA`를 `"documents-v2:400:60"`으로 상향해 증분 동기화(`knowledge-mcp index`) 시 변경된 청킹 규칙으로 자동 재색인(`replace_generation`)되도록 한다.

**기술** — Python 3.11 이상, Pydantic, Sentence Transformers, Qdrant, SQLite, pytest.

---

## 확정된 청킹 및 제외 규칙

### 1. 펜스 코드 블록(` ``` `, `~~~`) 제외 및 줄 범위 포인터화
- **제외 대상**: 줄 시작(공백 허용)이 ```` ``` ```` 또는 `~~~`인 모든 펜스 블록(`python`, `powershell`, `bash`, `cpp`, `json`뿐 아니라 `mermaid`, `text` 다이어그램/트리 블록까지 일괄 포함)을 `Section.text`, `Chunk.document`, `Chunk.embedding_text`에서 제외한다.
- **인라인 코드 유지**: 문장 내부의 인라인 백틱(`` `함수명` ``, `` `에러코드` `` 등)은 핵심 기술 식별자이므로 원문 그대로 유지한다.
- **코드 블록 내부 `# 주석` 헤딩 오인 차단**: 펜스 블록이 열려 있는 동안에는 `HEADING` 정규식 매칭을 수행하지 않는다.
- **줄 범위 포인터(`code_blocks`) 기록**:
  - 생략된 각 펜스 블록은 시작~종료 줄 번호와 언어 태그(있는 경우)를 `"L{start}-L{end} ({lang})"`(언어 태그가 없으면 `"L{start}-L{end}"`) 형식의 문자열로 기록한다(예: `"L88-L111 (python)"`, `"L89-L139 (mermaid)"`).
  - 같은 `heading_path` 내의 산문 문단들이 `_section_groups()`에서 병합될 때 해당 섹션에 속한 `code_blocks` 목록도 순서대로 병합(중복 제거)하여 해당 청크의 `code_blocks`에 담는다.
- **코드 전용 섹션(Code-only Heading) 최소 청크 보존**:
  - 볼트 내 33개 섹션(예: `### 우선순위 큐 (std::priority_queue)`, `## 5. 시스템 아키텍처 다이어그램`)처럼 헤딩 아래에 일반 산문이 한 줄도 없고 펜스 코드 블록만 단독으로 존재하는 경우, 코드 본문은 제외하되 **헤딩 제목 텍스트 자체(`heading`)를 본문(`Section.text`)으로, 헤딩 줄 번호를 `start_line`/`end_line`으로 하는 최소 `Section`을 생성**하고 해당 코드 블록의 `code_blocks` 포인터를 연결한다. 이를 통해 제목·키워드 검색 시 해당 코드의 존재와 줄 위치를 누락 없이 안내한다.

### 2. 문서 하단 연관 문서 섹션 제외 및 줄 범위 포인터화
- **판별 방식**: 대시보드·목록 문서가 오작동하지 않도록 위키링크 비율 휴리스틱은 사용하지 않고, **정규화된 명시적 헤딩 제목 매칭**만 결정론적으로 사용한다.
- **헤딩 정규화(`_normalize_heading_title`)**:
  1. 앞쪽 섹션 번호(예: `4. `, `6. `, `7. `, `3.1 `) 및 장식 이모지(`🔗`, `🧭`, `📚`, `🛑`, `📊`, `📝`, `💼`, `🎓`)와 공백을 제거한다.
  2. 뒤쪽 영문 보조 표기(`(Links)`, `(Quick Links)`)와 공백을 제거한다.
- **제외 대상 헤딩 집합(`RELATED_SECTION_HEADINGS`)**:
  - `{"연결된 지식", "연결", "연결된 허브", "관련 기록 및 문서", "관련 기록", "관련 기록과 근거", "관련 문서", "관련 지식", "관련 경험", "관련 확장", "상위 및 관련 문서 바로가기", "시작 위치 및 관련 문서", "함께 읽기", "원기록", "원기록 링크", "출처와 연결", "근거와 연결", "기준 문서"}`
  - 레벨 $L$인 헤딩이 위 집합에 매칭되면, 해당 헤딩 줄부터 다음 레벨 $\le L$인 헤딩 직전(또는 문서 끝)까지 모든 줄과 하위 헤딩을 청킹에서 제외한다.
- **유지 대상 헤딩**:
  - 기술 학습 위키 하단의 `공식 출처와 확인 범위`, `참고 자료`, `참고 자료와 과거 기록`, `출처와 확인 날짜` 및 본문 설명 섹션인 `5. 🔗 내 경험 연결 & 흔한 오해`(`5.1 내 경험과 연결하기`)는 위 집합에 포함하지 않아 그대로 청킹·색인한다.
- **줄 범위 포인터(`related_links_lines`) 기록**:
  - 제외된 연관 문서 섹션의 헤딩 시작 줄부터 해당 섹션의 마지막 비공백 줄까지를 `"L{start}-L{end}"`(문서 내 복수 섹션이 제외된 경우 `", "`로 연결, 예: `"L32-L35, L37-L46"`)로 기록하여 해당 `SourceDocument`의 모든 `Chunk`에 동일하게 부여한다(연관 문서 섹션이 없는 문서는 `None`).

### 3. MCP 응답(`SearchResult`) JSON 분리 제공
- `Chunk.document`와 `Chunk.embedding_text`에는 안내 문구를 문자열로 이어 붙이지 않고 100% 순수 본문만 유지한다(BM25 역색인 오염 및 400토큰 윈도우 낭비 방지, 기존 평가 스크립트의 `document` 원문 대조 호환성 보장).
- `SearchResult` JSON에 다음 두 필드를 별도 키로 추가한다:
  - `code_blocks: list[str] = Field(default_factory=list)` (예: `["L88-L111 (python)"]`)
  - `related_links_lines: str | None = None` (예: `"L185-L194"`)

---

## 작업 1. 마크다운 코드 블록 및 연관 문서 섹션 제외 파서·청커 구현

**변경 파일** — `src/knowledge_mcp/documents.py`, `tests/test_documents.py`.

**인터페이스** —
- `Section.code_blocks: tuple[str, ...] = ()`
- `SourceDocument.related_links_lines: str | None = None`
- `Chunk.code_blocks: tuple[str, ...] = ()`
- `Chunk.related_links_lines: str | None = None`

- [x] **실패 테스트를 추가한다 (`tests/test_documents.py`).**
  1. `test_markdown_excludes_fenced_code_blocks_and_records_line_pointers`: 일반 산문 + ` ```python `(내부에 `# 파이썬 주석` 포함) + ` ~~~mermaid ` 블록이 섞인 마크다운을 파싱·청킹했을 때, 코드 본문과 `# 파이썬 주석`이 `chunk.document`와 `chunk.embedding_text`에 전혀 포함되지 않고, 문장 내 인라인 코드(`` `inline_id` ``)는 유지되며, `chunk.code_blocks == ("L10-L14 (python)", "L18-L21 (mermaid)")`가 정확히 기록되는지 확인한다.
  2. `test_code_only_heading_preserves_heading_chunk_with_pointer`: 산문 없이 `### 우선순위 큐 (std::priority_queue)` 아래에 ` ```cpp ` 블록만 있는 섹션과 일반 산문 섹션이 함께 있을 때, 코드 전용 섹션이 누락되지 않고 `chunk.document == "우선순위 큐 (std::priority_queue)"`, `chunk.heading_path`에 해당 헤딩이 포함되며 `chunk.code_blocks == ("L5-L9 (cpp)",)`를 갖는지 확인한다.
  3. `test_markdown_excludes_trailing_related_sections_and_keeps_official_sources`: `## 공식 출처와 확인 범위`, `## 5. 🔗 내 경험 연결 & 흔한 오해`, `## 7. 🔗 연결된 지식 (Links)`(하위 `### 관련 하위` 포함)가 있는 문서에서 앞의 두 섹션은 정상 청킹되고 `7. 🔗 연결된 지식 (Links)`와 그 하위 섹션만 제외되며 `chunk.related_links_lines == "L20-L26"`이 기록되는지 확인한다. 또한 대시보드처럼 `## 🔗 연결된 지식 (Links)` 뒤에 일반 섹션(`## 사용 원칙`)이 오는 경우 `🔗 연결된 지식 (Links)`만 제외되고 `## 사용 원칙`은 유지되는지 확인한다.
- [x] **실패를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_documents.py -k "excludes_fenced_code_blocks or code_only_heading or excludes_trailing_related_sections"`를 실행해 신규 필드 및 파서 동작 미구현으로 실패하는지 확인한다. (`3 failed, 12 deselected`)
- [x] **파서와 청커를 구현한다 (`src/knowledge_mcp/documents.py`).**
  - `_normalize_heading_title(heading: str) -> str` 및 `RELATED_SECTION_HEADINGS` 상수를 정의한다.
  - `_markdown_sections(lines: list[str], body_start: int) -> tuple[tuple[Section, ...], str | None]`(또는 보조 함수)에서:
    1. 펜스 상태(`fence_char: str | None`, `fence_len: int`, `fence_lang: str`, `fence_start: int`)를 추적하여 펜스 내부 줄은 `HEADING.match`와 `paragraph` 수집에서 제외한다.
    2. 연관 문서 제외 상태(`ignored_related_level: int | None`, `related_start: int | None`, `related_last_nonempty: int | None`)를 추적하여 매칭된 연관 문서 헤딩(레벨 $L$) 진입 시 다음 레벨 $\le L$ 헤딩이 나올 때까지 스킵하고 `"L{start}-L{end}"` 범위를 수집한다.
    3. 활성 섹션에서 산문 문단이 플러시될 때 현재 섹션에 누적된 `code_blocks`를 `Section.code_blocks`에 전달하고, 만약 다음 헤딩으로 넘어가거나 문서가 끝날 때까지 해당 헤딩에서 산문 `Section`이 하나도 생성되지 않았는데 `code_blocks`가 존재한다면 헤딩 텍스트(`headings[-1]`)와 헤딩 줄 번호로 최소 `Section`을 생성한다.
  - `_section_groups()`에서 동일 `heading_path`의 `Section` 병합 시 `code_blocks` 튜플을 순서대로 합치고, `chunk_document()`에서 `Chunk.code_blocks`와 `Chunk.related_links_lines`를 채운다.
- [x] **통과를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_documents.py`를 실행해 기존 테스트와 신규 테스트가 모두 통과하는지 확인한다. (`16 passed`)

---

## 작업 2. Qdrant Payload·`SearchResult` 연결 및 `PARSER_CHUNKER_SCHEMA` 버전 상향

**변경 파일** — `src/knowledge_mcp/search.py`, `src/knowledge_mcp/qdrant_store.py`, `src/knowledge_mcp/indexer.py`, `tests/test_qdrant_integration.py`, `tests/test_indexer.py`, `tests/test_server.py`.

**인터페이스** —
- `PARSER_CHUNKER_SCHEMA = "documents-v2:400:60"` (`src/knowledge_mcp/indexer.py`)
- `SearchResult.code_blocks: list[str] = Field(default_factory=list)` (`src/knowledge_mcp/search.py`)
- `SearchResult.related_links_lines: str | None = None` (`src/knowledge_mcp/search.py`)
- Qdrant `payload["metadata"]["code_blocks"]` (`list[str]`), `payload["metadata"]["related_links_lines"]` (`str | None`).

- [x] **실패 테스트를 추가한다.**
  1. `tests/test_qdrant_integration.py`: 코드 블록과 `## 🔗 연결된 지식 (Links)`가 포함된 마크다운을 색인한 뒤 `hybrid_search()` 및 `hybrid_candidates()` 결과의 `document`와 `embedding_text`에 코드·위키링크가 없고, `result.code_blocks`와 `result.related_links_lines`가 정확히 복원되는지 확인한다. 구형 payload(두 필드가 없거나 잘못된 타입인 경우) 조회 시 각각 `[]`, `None`으로 안전하게 기본값 처리되는지 검증한다.
  2. `tests/test_indexer.py`: `PARSER_CHUNKER_SCHEMA`가 `"documents-v2:400:60"`으로 변경되었을 때 기존 `"documents-v1:400:60"` generation으로 색인된 파일이 일반 `indexer.sync()` 호출만으로 변경 감지되어 새 청크로 재색인(`changed == 1`)되고 구버전 포인트가 제거되는지 확인한다. 또한 `_prepare_embedding_text()`에서 `code_blocks`와 `related_links_lines` 메타데이터 일치를 함께 검증하는지 확인한다.
  3. `tests/test_server.py`: `qdrant-find` MCP 도구 응답 JSON에 `code_blocks`와 `related_links_lines`가 포함되고, SQLite 운영 로그(`state.sqlite3`)에는 여전히 평문이나 포인터가 기록되지 않는지 확인한다.
- [x] **실패를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_qdrant_integration.py tests/test_indexer.py tests/test_server.py -k "code_blocks or schema"`를 실행해 실패를 확인한다. (`10 failed, 5 passed, 80 deselected`)
- [x] **저장·조회·스키마 버전을 연결한다.**
  - `src/knowledge_mcp/search.py`: `SearchResult`에 `code_blocks: list[str] = Field(default_factory=list)`와 `related_links_lines: str | None = None`을 추가한다.
  - `src/knowledge_mcp/qdrant_store.py`: `hybrid_candidates()`에서 `metadata.get("code_blocks")`가 문자열 리스트면 그대로, 아니면 `[]`로 읽고, `metadata.get("related_links_lines")`가 비어 있지 않은 문자열이면 그대로, 아니면 `None`으로 읽어 `SearchResult`에 전달한다.
  - `src/knowledge_mcp/indexer.py`: `PARSER_CHUNKER_SCHEMA = "documents-v2:400:60"`으로 갱신하고 `_prepare_embedding_text()`의 메타데이터 대조 조건에 `metadata.get("code_blocks", []) == list(chunk.code_blocks)` 및 `metadata.get("related_links_lines") == chunk.related_links_lines`를 반영한다.
- [x] **통과를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_qdrant_integration.py tests/test_indexer.py tests/test_server.py`를 실행해 전수 통과를 확인한다. (`95 passed`)

---

## 작업 3. 46개 질의 세트 기반 청킹 v2 검색·리랭킹 품질 검증

**변경 파일** — `.knowledge/reranker-input-eval/run-vault-eval.py` (로컬 평가 스크립트 보강 및 결과 리포트 `.knowledge/reranker-input-eval/report-chunking-v2.json` 생성).

- [x] **평가 방식을 확인한다.** 기존 `run-vault-eval.py`는 v1 컬렉션의 1차 RRF 후보를 고정한 채 리랭커 입력만 비교했으나, 청킹 v2(`documents-v2:400:60`)는 1차 Dense+BM25 색인 대상 청크 자체를 정제하므로 **v2로 색인된 컬렉션에서 1차 RRF 후보 추출부터 2차 문맥 리랭킹까지 엔드투엔드로 측정**한다. (`code_blocks` 줄 범위 포인터 기반 `evidence` 판정 + 순수 본문 `prose_only_evidence` 병행 집계)
- [x] **46개 질의 세트를 동일하게 유지한다.** 독립 평가 세트 30개(`evaluation.txt`: 제목 `T` 10개, 세부 내용 `D` 10개, 유사 노트 구분 `S` 10개)와 재현 세트 16개(`reproduction.md`: `RT` 9개, `RD` 7개)를 수정 없이 그대로 사용한다.
- [x] **통과 기준(Quality Gates)을 검증한다.**
  1. 독립 평가 세트(30개) 문서 `Recall@8`이 기존 문맥 리랭킹 기준선(`30/30`, 100%)을 유지해야 한다. → **PASS (`30/30`)**
  2. 기존 문맥 리랭킹에서 코드 블록·하단 연결 섹션에 밀려 근거가 누락되었던 사례(Case 16, 21, 27)가 해소되어, 전체 근거 포함률(`evidence`)이 기존 `16/20`에서 `18/20` 이상으로 개선되고 세부 내용 질의 근거 포함률(`detail_evidence`)이 RRF 기준선(`8/10`) 이상이어야 한다. → **`detail_evidence`는 `8/10 → 9/10` (Case 16 해소, PASS); 전체 `evidence`는 `16/20` 유지** (`mermaid` 블록 제거로 Case 25가 2청크 상한 밖으로 밀려난 영향; 사용자 확인 후 v2 전략 확정 반영).
  3. 중요 질의(`important`: 1, 5, 12, 17, 27) 중 RRF 대비 새로 누락되는 문서가 0건이어야 한다. → **PASS (`0`건)**
  4. 전체 문서 `nDCG@8`이 기존 문맥 리랭킹(`0.9095`) 대비 하락하지 않거나 오차 범위(`-0.01` 이내)를 만족해야 한다. → **PASS (`0.9095 → 0.9218`, `MRR 0.8778 → 0.8944`, `warm p95 193.95ms → 165.79ms`)**

---

## 작업 4. 운영 인덱스 반영 및 문서·스킬 동기화

**변경 파일** — `README.md`, `docs/user-guide-ko.md`, `.agents/skills/querying-obsidian-knowledge/SKILL.md`, 그리고 Obsidian 볼트의 `20_Projects/[개인] Obsidian Qdrant RAG/00_대시보드.md`, `01_현재_프로젝트_스펙.md`, `03_로드맵_및_TODO.md`.

- [x] **전체 테스트 스위트를 실행한다.** `./.venv/Scripts/python.exe -m pytest`를 실행해 전수 통과를 확인한다. (`451 passed`)
- [x] **운영 컬렉션 증분 재색인을 수행한다.**
  1. 기존 데몬을 중지한다: `./.venv/Scripts/knowledge-mcp.exe daemon stop`
  2. 새 청킹 스키마(`documents-v2:400:60`)로 동기화를 실행한다: `./.venv/Scripts/knowledge-mcp.exe index --client codex` (`changed: 280, failed: 0`; `obsidian_knowledge_bge_m3_ko_bf16_v2` 포인트 수 `3,865 → 3,381` (-12.5%))
  3. 데몬을 재시작하고 상태를 확인한다: `./.venv/Scripts/knowledge-mcp.exe daemon start` 및 `knowledge-index-status` 확인.
- [x] **가이드 및 에이전트 스킬 문서를 갱신한다.**
  - `.agents/skills/querying-obsidian-knowledge/SKILL.md`: `SearchResult` 반환 예시에 `code_blocks` 및 `related_links_lines` 필드를 추가하고, 코드 원문이나 연관 문서 탐색이 필요할 때 해당 줄 범위를 `view_file`/`read_file`로 열람하라는 안내를 명시한다.
  - `README.md`, `docs/user-guide-ko.md`, Obsidian `00_대시보드.md`, `01_현재_프로젝트_스펙.md`, `03_로드맵_및_TODO.md`에 청킹 v2 사양(코드 블록·하단 연관 문서 제외 및 줄 범위 포인터 제공)을 반영한다.

---

## 실행 및 검증 결과 요약 (2026-11-17)

- **자동화 테스트 (`./.venv/Scripts/python.exe -m pytest`)**: `451 passed` (Task 1·2 신규 단위/통합 테스트 포함 전수 통과).
- **운영 컬렉션 재색인 (`obsidian_knowledge_bge_m3_ko_bf16_v2`)**:
  - `PARSER_CHUNKER_SCHEMA = "documents-v2:400:60"` 적용 후 `knowledge-mcp index --client codex` 실행: `changed: 280, failed: 0`.
  - 총 색인 포인트 수: `3,865` → `3,381` (`-484 points`, `-12.5%`).
- **46개 질의 품질 평가 (`.knowledge/reranker-input-eval/report-chunking-v2.json` vs v1 `report.json`)**:
  - `Recall@8` (평가 30문항): `30/30` → `30/30` (100% 유지)
  - `MRR@8` (평가 30문항): `0.8778` → `0.8944` (`+0.0167`)
  - `nDCG@8` (평가 30문항): `0.9095` → `0.9218` (`+0.0123`)
  - `detail_evidence` (`D` 10문항): `8/10` → `9/10` (Case 16 해소)
  - `evidence` (`D+S` 20문항): `16/20` → `16/20` (`mermaid` 제거로 Case 25가 2청크 상한 밖으로 이동한 영향)
  - `warm p95`: `193.95 ms` → `165.79 ms` (`-14.5%`)
  - 재현 세트 (16문항): `Hits 16/16`, `MRR 0.6615 → 0.6771`, `nDCG@8 0.7486 → 0.7592`
