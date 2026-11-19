# 리랭커 문서 입력 통일 구현 계획

> 작업 순서는 `superpowers:executing-plans`를 따른다. 각 작업은 실패하는 테스트를 확인한 뒤 구현하고, 통과 결과를 확인한 뒤 다음 작업으로 넘어간다.

**목표** — 2차 CrossEncoder가 1차 Dense 색인에 사용한 문서 텍스트를 받아, 제목과 헤딩이 빠져 정답 문서가 밀리는 경우를 줄인다.

**구성** — 색인기가 만든 `Chunk.embedding_text`를 Qdrant에 저장한다. 검색 시 내부 후보 객체를 통해 CrossEncoder까지 전달한다. 기존 포인트는 색인 당시 입력을 재구성해 payload만 채운다.

**기술** — Python 3.11 이상, Pydantic, Sentence Transformers, Qdrant, SQLite, pytest.

**요구사항 근거** — 아래 [확정된 입력 범위](#확정된-입력-범위).

## 확정된 입력 범위

- 리랭커 입력은 `(검색 질의, Chunk.embedding_text)`다. 문서 문자열은 Dense 모델에 넘긴 값과 문자 단위로 같아야 한다. 현재 문자열은 frontmatter `title` 또는 파일명, 헤딩 경로, 청크 본문으로 이루어진다. 인덱서의 청킹 설정은 400토큰과 60토큰 겹침을 사용한다.
- Obsidian 날짜·태그 등 추가 속성은 이번 입력 범위에서 제외한다. SQLite manifest는 색인 generation과 포인트 ID를 검증하는 데 사용한다.
- Dense/BM25 후보 생성, RRF, 필터, 문서당 최대 2청크, `rerank=False`, 리랭커 실패 시 RRF 복귀를 보존한다. MCP 응답의 `document`는 인용용 청크 본문이다.
- 보강하지 않은 예전 포인트가 포함된 질의는 후보 전체를 기존 본문 포맷으로 리랭킹한다. 한 번의 순위 비교에서 입력 포맷이 섞이는 것을 피하기 위한 기본값이다.

## 적용 방식

| 방식 | 적용 범위 |
|---|---|
| **색인 입력 저장 + payload 보강** | 기존 벡터·포인트 ID·generation을 유지한다. 기존 포인트와 원본 파일을 대조할 수 있는 현재 Vault에 권장한다. |
| 새 컬렉션에 전체 색인 | 청킹 또는 임베딩 생성 방식까지 바꿀 때 적합하다. 전체 Dense/BM25 색인 비용과 전환 공간이 필요하다. |

파일명·헤딩으로 복원한 문자열은 기존 인덱스의 212개 청크에서 실제 입력과 달랐다. 일반 `index --force-full-hash`도 manifest와 generation이 일치하면 기존 포인트를 그대로 둔다. 이번 보강은 저장된 파일과 포인트를 대조한 뒤 `set_payload`를 사용한다.

## 검토할 경계 조건

- 파일명과 frontmatter 제목이 다르거나 입력이 토큰 경계에서 잘려도 Dense와 CrossEncoder에 동일한 문자열이 전달돼야 한다.
- 구형·신형 payload가 섞이거나 새 필드가 빈 문자열·잘못된 타입이어도 한 질의에는 단일 포맷을 사용한다.
- 본문 해시는 같아도 sidecar, 색인 설정, generation 또는 청크 경계가 다르면 보강을 중단한다.
- 보강 중 응답 실패나 프로세스 중단이 발생해도 같은 명령을 다시 실행해 누락분을 채울 수 있어야 한다.
- 내부 문자열이 MCP 응답이나 운영 로그에 노출되지 않아야 한다. 정밀도 비교 도구의 로컬 후보 파일에는 재실행에 필요한 입력을 기록한다.

## 작업 1. 색인 시 문자열 저장 및 검색 경로 연결

**변경 파일** — `src/knowledge_mcp/qdrant_store.py`, `src/knowledge_mcp/search.py`, `src/knowledge_mcp/reranker.py`, `tests/test_qdrant_integration.py`, `tests/test_retrieval.py`, `tests/test_server.py`.

**인터페이스** — Qdrant payload 최상위 `embedding_text: str`. 내부 `SearchResult.embedding_text: str | None = Field(default=None, exclude=True, repr=False)`. 기존 메서드 시그니처를 사용한다.

- [ ] **실패 테스트를 추가한다.** Qdrant 통합 테스트 `test_embedding_text_round_trip`에서 파일명과 다른 frontmatter 제목이 있고 400토큰 경계에 걸리는 Markdown을 청킹한다. 가짜 임베딩 공급자에 전달된 문자열, 저장된 payload, `hybrid_candidates()` 후보의 `embedding_text`가 모두 `chunk.embedding_text`와 같고 `document`는 `chunk.document`와 같은지 확인한다.
- [ ] **리랭커와 MCP 경계를 검증하는 테스트를 추가한다.** `test_reranker_document_format`은 가짜 `predict()`로 다음 쌍을 확인한다. Qdrant 읽기 테스트에 누락·빈 문자열·공백·숫자 타입을 넣어 모두 내부 `None`으로 처리되는지 검증한다. 기존 `test_find_tool_returns_source_location_and_logs_only_metrics`에서 후보에 내부 필드를 채운 후 MCP 결과와 SQLite 로그에 남지 않는지 확인한다.

  ```python
  # query == "q", candidate.document == "a" 또는 "b"
  assert new_pairs == [("q", "제목 A\n헤딩\na"), ("q", "제목 B\nb")]
  assert mixed_pairs == [("q", "a"), ("q", "b")]
  assert legacy_pairs == mixed_pairs
  assert "embedding_text" not in mcp_result
  assert mcp_result["document"] == "a"
  ```

- [ ] **실패를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_qdrant_integration.py tests/test_retrieval.py tests/test_server.py -k "embedding_text_round_trip or reranker_document_format or find_tool_returns_source_location"`를 실행한다. 새 필드 또는 CrossEncoder 입력 검증에서 실패해야 한다.
- [ ] **입력을 전달한다.** `KnowledgeStore.replace_generation()`에서 이미 계산한 문자열을 payload에 넣고 `hybrid_candidates()`에서 읽는다. 유효한 값은 공백 외 문자가 있는 문자열이다. 검사 후 원문을 유지한다. `LocalReranker._score()`에서 모든 후보의 값이 유효할 때 문맥 포맷을 사용하고, 그 외에는 후보 전체에 `document`를 사용한다.
- [ ] **통과를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_qdrant_integration.py tests/test_retrieval.py tests/test_server.py`에서 신규 테스트와 기존 private 필터·`rerank=False`·폴백 테스트가 모두 통과해야 한다. Qdrant 테스트는 고유한 테스트 컬렉션을 사용하며 운영 컬렉션은 테스트 대상에서 제외한다.

## 작업 2. 기존 포인트에 문자열 추가

**변경 파일** — `src/knowledge_mcp/indexer.py`, `src/knowledge_mcp/cli.py`, `tests/test_indexer.py`, `tests/test_cli_paths.py`, `README.md`.

**인터페이스** — `KnowledgeIndexer.backfill_embedding_text(*, apply: bool = False) -> EmbeddingTextBackfillSummary`는 비동기 메서드다. 결과 필드는 `checked_points`, `missing_points`, `updated_points`, `blocked_sources`이며 정수다. `knowledge-mcp backfill-embedding-text --client codex [--apply]`가 컬렉션명과 이 집계를 출력한다. 불일치 또는 쓰기 실패면 종료 코드 1을 반환한다. `missing_points`는 실행 후 값이 없는 대상 수다. 사전 점검은 예상 포인트 수와 `missing_points`를 모두 출력한다.

- [ ] **실패 테스트를 추가한다.** `test_embedding_text_backfill_preserves_index`는 정상 색인 뒤 테스트 포인트에서 새 필드만 제거해 구형 인덱스를 만든다. 사전 점검에서 누락 건수만 반환하고 payload를 바꾸지 않는지 확인한다. 적용 뒤 기존 벡터 전체, 포인트 ID, manifest와 기존 payload가 동일하고 새 필드만 정확히 복구됐는지 확인한다. 재실행에서 `updated_points == 0`이어야 한다.
- [ ] **불일치와 부분 적용 테스트를 추가한다.** `test_embedding_text_backfill_blocks_stale_generation`은 파일 수정, sidecar 변경, 잘못된 포인트 ID, 같은 본문에 다른 헤딩, 기존 필드에 다른 값이 있는 경우를 각각 재현한다. `blocked_sources > 0`, `updated_points == 0`, payload 불변을 확인한다. `test_embedding_text_backfill_resumes_after_interruption`은 일부 배치만 반영된 뒤 실패하도록 만들어 재실행이 누락분만 보강하는지 확인한다. CLI 테스트는 기본 호출에 `apply=False`가 전달되며 불일치 시 종료 코드 1인지 확인한다.
- [ ] **실패를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_indexer.py tests/test_cli_paths.py -k "embedding_text_backfill"`에서 새 인덱서 메서드 또는 CLI 명령 부재를 확인한다.
- [ ] **인덱서에서 사전 검증한다.** `async_index_lock`을 잡고 기존 `_sources()`, `_source_state()`, `_fingerprint()`, `manifest.completed_files()`, `collection_inventory()`를 재사용한다. 현재 대상 파일 집합·포인트 ID 집합과 manifest가 일치해야 한다. 파일별로 해시와 generation을 대조하고 기존 parser와 동일한 토크나이저 및 청킹 설정으로 재생성한다. 파싱 전후의 fingerprint와 stat이 모두 일치해야 한다. 포인트 집합·세대·파일 해시·고유한 청크 번호·본문·헤딩이 모두 맞는지 확인한다. 0포인트로 정상 기록된 빈 문서는 허용한다.
- [ ] **검증된 payload를 적용한다.** 모든 파일이 사전 검증을 통과한 경우에만 쓰기를 시작한다. 쓰기 직전 해당 파일의 fingerprint와 stat을 다시 확인한다. 포인트별로 `models.SetPayloadOperation(set_payload=models.SetPayload(payload={"embedding_text": text}, points=[point_id]))`를 만들고 최대 64개씩 `batch_update_points(..., wait=True)`로 적용한다. 응답의 적용 상태를 확인하고 재조회로 값이 일치하는지 검증한다. 같은 값은 건너뛴다. 다른 값이 이미 있으면 보강을 중단한다. put/upsert, 벡터 생성, manifest 갱신은 이 명령에서 호출하지 않는다.
- [ ] **CLI를 연결한다.** `--apply`가 있을 때만 쓰기를 허용한다. `_dependencies()`에서 선택된 대상과 토크나이저를 사용한다. 운영 보강은 색인에 쓰인 모델 리비전과 유효 정밀도를 확인한 환경에서 실행한다. `ensure_schema()`의 생성 경로를 타지 않고 기존 컬렉션의 Vault·모델 식별자를 검증한다. 종료 시 Qdrant 클라이언트를 닫는다. 사용법과 종료 코드를 `README.md`에 기록한다.
- [ ] **통과를 확인한다.** `./.venv/Scripts/python.exe -m pytest tests/test_indexer.py tests/test_cli_paths.py tests/test_qdrant_integration.py`를 실행한다. 중단 복구, 일반 증분 색인, 동일 generation 건너뛰기 테스트까지 확인한다.

## 작업 3. 고정 후보로 품질 검증

**변경 파일** — `scripts/validate_inference_precision.py`, `tests/test_precision_validation.py`. Vault 비교용 입력과 결과는 로컬 `.knowledge/reranker-input-eval/`에 보관한다.

- [ ] `test_frozen_qdrant_candidate_round_trips_embedding_text`와 `test_precision_identity_rejects_different_qdrant_rerank_input`을 추가한다. 내부 후보 JSON을 다시 `SearchResult.model_validate()`했을 때 입력이 같고, 다른 입력 포맷의 기존 정밀도 결과를 섞으면 `require_comparable()`이 거부하는지 검증한다.
- [ ] Qdrant 단계의 후보 고정과 재실행 경로에서 `model_dump()` 결과에 내부 필드를 명시적으로 넣는다. `prepare_identity()`의 `inference_contract`에 `qdrant_rerank_document_input = "indexed_embedding_text_v1"`을 기록한다. 기존 DB 없는 합성 입력 계약을 유지한다. `./.venv/Scripts/python.exe -m pytest tests/test_precision_validation.py`로 실패와 통과를 확인한다.
- [ ] 아래 재현 세트와 별도의 평가 세트를 고정한다. 별도 세트는 제목 10개, 내용 10개, 유사 노트 구분 10개를 사용한다. 첫 실행 전에 질의, 정답 경로, 중요 여부를 기록하고 내용·유사 노트 질의에는 원문 근거 구간을 표시한다. 앞선 재현 세트의 질의를 그대로 옮겨 쓰지 않는다.
- [ ] 운영 컬렉션을 읽기 전용으로 조회해 질의별 RRF 후보 목록과 점수를 한 번 고정한다. 검증한 `embedding_text`를 복원해 같은 모델·정밀도·배치 설정에서 RRF 순서, 본문만 리랭킹, 문맥 포함 리랭킹을 비교한다. 각 방식에 동일하게 문서당 2청크와 최종 8청크 제한을 적용한다.
- [ ] 문서 Recall@8·MRR@8·nDCG@8은 최종 8청크에서 정답 문서가 처음 나타난 청크의 순위를 사용한다. 같은 문서의 두 번째 청크는 추가 점수를 받지 않는다. 근거 포함률은 실제 반환된 청크의 본문에 주석한 근거가 포함되는지를 검사한다. 원문 줄 범위만으로 판정하지 않는다. 두 리랭킹 방식은 워밍업 5회 뒤 질의별 5회 측정하고 실행 순서를 번갈아 warm p95를 기록한다.
- [ ] 별도 평가 세트의 반영 기준을 확인한다. 본문 리랭킹 대비 제목 질의 Recall@8이 개선돼야 한다. 이미 100%라면 100%를 유지해야 한다. RRF 대비 새로 누락된 중요 질의는 0개여야 한다. 전체 문서 nDCG@8 하락은 0.01 이내, 내용 질의 근거 포함률 하락은 1%p 이내여야 한다. 본문 리랭킹 대비 warm 리랭커 p95 증가율은 20% 이내여야 한다.

## 작업 4. 운영 반영

- [ ] 검증 기준을 통과한 코드에서 `./.venv/Scripts/python.exe -m pytest`를 실행한다. Windows MCP/Qdrant 통합 실패가 있다면 실패 이름과 원인을 확인한 뒤 관련 테스트를 다시 실행한다. 검증을 마친 코드와 직전 운영 실행 경로를 기록한다.
- [ ] 운영에서 `./.venv/Scripts/knowledge-mcp.exe backfill-embedding-text --client codex`를 먼저 실행한다. 대상 Vault, 컬렉션, manifest, 예상 포인트 수 및 불일치 0을 확인한다. 원본 변경이 있는 경우 일반 증분 색인을 완료한 뒤 다시 점검한다.
- [ ] 기존 데몬을 중지하고 `./.venv/Scripts/knowledge-mcp.exe backfill-embedding-text --client codex --apply`를 실행한다. 이어서 `--apply` 없이 재조회해 누락 0 및 불일치 0을 확인한다. 기존 데몬이 쓰는 색인 경로가 전환 중 새 필드 없는 generation을 만들지 않도록 이 순서를 지킨다.
- [ ] 새 데몬을 시작하고 `knowledge-index-status`로 준비 상태를 확인한다. `qdrant-find`에서 재현 세트의 제목·내용 질의와 `rerank=False`를 직접 호출한다. `rerank_applied`, 필터와 출력 키, 정답 문서 및 근거 청크를 확인한다.
- [ ] 반영 중 보강이 중단되면 사전 점검 후 같은 명령을 재실행한다. 반영 후 검색 회귀가 발생하면 직전 실행 경로로 데몬을 복귀한다. 이전 리더는 추가 payload 필드를 무시한다. 다시 전환할 때 전체 적용률을 재확인한다.

## 재현 세트

앞선 실험은 운영 RRF 후보 552개를 재구성한 뒤 비교했다. 정답 문서 포함 건수는 RRF 16/16, 본문 리랭킹 12/16, 문맥 포함 리랭킹 16/16이었다. nDCG@8은 0.753, 0.479, 0.753이었다. 이 세트는 현상을 재현하는 용도다.

재현용 질의와 정답 노트 식별자는 로컬의 `.knowledge/reranker-input-eval/reproduction.md`에 있다.
