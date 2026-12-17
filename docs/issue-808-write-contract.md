# #808 설계: 시간과 판본을 보존하는 적재, 정정, 증분 마감 계약

대상 이슈는 #808이다. 우산 이슈 #805의 셋째 하위 설계다. 의미 계약은 [`docs/issue-806-time-semantics.md`](issue-806-time-semantics.md)(이하 #806 계약), 저장 모델은 [`docs/issue-807-version-storage-model.md`](issue-807-version-storage-model.md)(이하 #807 모델)다. 이 문서는 두 문서의 규칙 번호(`T-`, `E-`, `S-`)를 그대로 인용한다. 이 문서의 결정 번호는 `W-`다.

이 문서는 제품 코드를 바꾸지 않는다. 입력 필드, 오류 이름, 함수 이름은 구현 후보다. 구현 이슈가 이름을 바꿀 수 있으나 이 문서가 정한 동작, 거부 지점, 시험 사례는 바꾸지 않는다. 조회 인자와 응답(#809), 검색 후보 단계(#810), 이관과 백업(#811)은 각 이슈가 정한다.

## 1. 수정 이유와 목표

지금 쓰기 경로는 현재 상태만 다룬다. 같은 id에 다시 쓰면 행을 덮어쓰고, 증분 마감은 이번 입력에 없는 행을 지운다(#806 계약 1절, #807 모델 1절). 그래서 아래 일이 생긴다.

- 같은 조문의 새 판본을 적재하면 앞 판본의 본문과 근거가 사라진다.
- 세션 기록을 다시 적재하는 경로가 입력에서 빠진 앞 발언을 지울 수 있다.
- 시행일을 정정하면 정정 전에 시스템이 알던 상태를 복원할 수 없다.
- 클라이언트가 보낸 날짜와 서버가 쓴 시각이 같은 필드에 섞인다.

목표는 아래 네 가지다.

1. 판본과 기록 상태를 쓰는 입구를 하나로 정하고 입력 계약을 고정한다.
2. 누적 사건 추가, 새 판본, 내용 정정, 시간 정정, 철회를 입력에서 명시적으로 구분한다. 서버는 내용 비교로 작업 종류를 추측하지 않는다.
3. 증분 마감, 재적재, 삭제, 이동, fork, 백필과 복구 스크립트가 판본 이력을 어떻게 다루는지 정한다.
4. 실패, 재시도, 동시 쓰기에서 유효 기간 중복이나 원문과 벡터의 판본 혼합이 남지 않게 한다.

## 2. 이전 결정

| 출처 | 결정 | 이 문서의 처리 |
|---|---|---|
| #806 계약 | 세 시간 축, 기록 시간은 서버만 정함(T-02), 원자료 날짜는 시간 축이 아님(T-03), 시간대 규칙(T-11, T-12), 포함 종료 변환은 #808 소유(T-22), 기록 순서(T-26, T-27), 확정 중첩만 거부(T-28), 누적과 정정 구분(T-40~T-42), 법령 시간(T-50~T-53, T-56) | 7절 입력 계약과 8절 작업 구분 |
| #807 모델 | 식별 네 층(S-02), 개정본 불변(S-03, S-11), 순번 기록 축(S-05), 판본 쓰기는 공유 작업 단위만(S-09), 판본 쓰기 경로는 #809와 #810 뒤에 연다(S-10), 이동과 fork 거부(S-12), PostgreSQL 판본 쓰기 보류(S-13), 논리 대상 노드 소유(S-14, S-15) | 그대로 따른다. 해제 조건은 11절과 12절 |
| #807 3회차 판정 N2(#808 이슈 코멘트) | 복수 id의 공통 잠금 순서나 경쟁 쓰기의 직렬화를 정하고, 역순 복수 id와 실제 upsert를 S-13 해제 시험에 넣는다 | W-07, 9절, 13.3절 |
| #807 3회차 판정 N3(#808 이슈 코멘트) | 판본 구성 행에 팩 이름 태그 `source`를 쓰지 않는다. 이동 확정 직전 팩 불일치 0 검증, `_require_unshadowed_storage`의 CASCADE 허용 목록 | W-12, 11.2절 |
| #807 모델 17절 #808 행 | 판본 키와 `version_key` 수신, 출처 시간대 선언, 포함 종료 변환, 멱등 키, 증분 마감 후보에서 보호 행 빼기, `vec0` 보호 경로 목록 시험, 복수 id 잠금 순서, 이동과 fork 경로, PostgreSQL 팩 세대 열과 삭제 표식, 오류 응답 형태 | 아래 대응표(16절) |

#811로 넘긴 이관 절차(옛 코드가 남은 PostgreSQL의 트리거 설치 순서, 옛 fork 진입 차단의 배치, 멈춘 이동의 복구)는 이 문서의 범위 밖이다.

## 3. 현재 쓰기 경로

아래는 이 문서를 쓴 시점의 `origin/main`에서 읽은 경로다. 줄 번호는 바뀌므로 함수 이름으로 다시 찾는다. 쓰기 함수 목록의 정본은 `tests/test_write_sink_inventory.py`의 `ALLOWED` 표다.

| 경로 | 입구 | 저장소에 닿는 함수 | 판본 모델에서 생기는 위험 |
|---|---|---|---|
| MCP 노드와 엣지 | `opencrab/mcp/tools/graph.py`의 `ontology_add_node`, `ontology_add_edge` | `OntologyBuilder.add_node`, `add_edge`(쓰기 게이트) | 개정본 노드를 덮어쓰거나 개정본에서 나가는 엣지를 더함 |
| MCP 팩 적재 | `opencrab/mcp/tools/pack.py`의 `pack_ingest`와 `pack_create`의 초기 적재(둘 다 `_ingest_into_pack`) | 빌더, `pack/source_writer.py`의 `write_source` | 세션 본문을 같은 `source_id`에 다시 쓰면 원문을 덮어씀(지금은 다른 본문이면 파생 id로 피한다) |
| REST | `apps/api/main.py`의 `/api/ingest`, `/api/nodes`, `/api/edges` | `write_source`, 빌더 | MCP와 같다 |
| CLI 적재와 추출 | `opencrab/cli.py`의 `ingest`, `extract` | `write_source`, 빌더(LLM 추출 결과) | 추출 모델이 추정한 날짜가 사실 시각처럼 저장될 수 있음 |
| 승격 | `opencrab/mcp/tools/harness.py`의 `harness_promotion_apply` | 빌더 | 추출과 같다 |
| 팩 전량 적재 | `opencrab/pack/load.py`의 `load_nodes`, `load_edges`, `load_chunks` | 빌더, 청크 원문과 벡터 직접 쓰기 | 같은 id의 원문과 벡터를 upsert로 덮어씀 |
| 팩 증분 적재 | `load_nodes_incremental`, `load_chunks_incremental` | 같은 함수, 같음 판정, `_vec_meta_update`, `rewrite_source_metadata`, 구 타입 행 정리 | 같음 판정이 판본을 모름. 메타데이터 직접 갱신 |
| 증분 마감 | `incremental_finalize` | 노드, 노드 문서, 청크 원문, 고아 벡터, 엣지 삭제 | 입력에 없는 과거 판본을 지움 |
| 팩 삭제 | `delete_pack`(단일 파일 원자 경로와 저널 경로, 분리 저장소 경로) | 팩의 모든 행 삭제 | 판본 표 행의 삭제 순서와 허용 조건이 없음 |
| 팩 이동 | `opencrab/pack/move.py`의 `MoveNodes`, CLI `packs move-nodes` | 배치마다 행의 `pack_id` 변경 | 판본 단위 일부만 옮김 |
| fork | `opencrab/pack/fork.py`, MCP `pack_fork` | 새 id로 복사(PostgreSQL), 단일 파일은 거부(#844 전) | 판본 표 없이 개정본 노드와 원문만 복사 |
| 운영 CLI | `packs backfill-pack-id`, `repair-registry`, `repair-anchors`, `reindex-bm25`, `bm25-index backfill`과 `drop`, `source-fts-orphans` | 메타데이터 재작성, 색인 재구축 | 보호 행의 메타데이터 변경 |
| 운영 스크립트 | `scripts/`의 백필, 이관, 병합, 정리, 복구 도구(`ALLOWED` 표의 스크립트 항목, 삭제를 하는 `cleanup_*`, `repair_*`, `recover_*`) | 직접 쓰기와 삭제 | 보호 행 변경과 판본 표를 모르는 복사 |
| 저장소 밖 증분 적재 호출자 | 이 저장소의 `incremental_finalize`를 부르는 외부 적재기 | 위 증분 적재와 마감 | 전량 교체 방식이 입력에서 빠진 세션 기록을 지움 |

결론: 판본을 쓰는 경로는 아직 없다. 판본 쓰기 입구를 새로 하나 만들고, 기존 경로는 판본 행을 만들거나 바꾸지 못하게 막는다.

## 4. 결정 요약

- W-01. 판본 쓰기 입구는 하나다. 모든 판본 표 쓰기는 판본 쓰기 함수(가칭 `record_versions`)를 거친다. MCP, REST, CLI, 팩 적재기는 이 함수를 부르는 얇은 어댑터다(7절).
- W-02. 기존 쓰기 경로(빌더, `write_source`, 청크 적재기, 추출, 승격)는 판본 입력을 받지 않는다. 시간 인자를 기존 `ontology_add_node`나 `pack_ingest`에 더하지 않는다. 추출 모델이 낸 날짜는 판본 시간 축에 들어갈 길이 없다(7.6절).
- W-03. 판본 구분은 입력의 판본 키가 정한다. 같은 판본 키의 다른 내용은 그 판본의 내용 정정이고, 다른 `version_key`는 새 판본이다. 서버는 내용 비교로 새 판본인지 정정인지 추측하지 않는다(8절).
- W-04. 쓰기 단위는 판본 상태를 선언하는 항목의 묶음이다. 같은 상태 재입력은 아무것도 쓰지 않는다. 한 묶음에는 판본 키 하나에 항목 하나만 둔다. 같은 `epoch` 안에서 같은 digest의 재입력은 `expected` 형태와 무관하게 무쓰기 성공이다. 현재 상태나 철회 상태를 바꾸는 항목은 기대 상태(`expected`)를 함께 보낸다. 재시도는 처음 묶음을 그대로 다시 보낸다. 이것이 T-42의 멱등 키와 정정 충돌 검사다(8.2절).
- W-05. 철회는 명시적 항목으로만 한다. 이번 입력에 판본이 없다는 사실은 철회가 아니다. 증분 마감, 재적재, 정리 도구는 판본 이력을 닫거나 지우지 않는다(10절).
- W-06. 판본 쓰기 묶음 하나는 트랜잭션 하나다. 그래프 노드, 노드 문서, 엣지, 벡터, 원문, 판본 표, `record_tx`가 함께 확정되거나 함께 되돌아간다. 임베딩은 트랜잭션 전에 계산한다(9.1절).
- W-07. 판본이 소유하는 행의 id 접두사 `ver:`, `vrev:`, `evt:`는 예약한다. 예약 id의 행은 판본 쓰기 트랜잭션만 만든다. 판정은 같은 트랜잭션의 기록 표식(시계 행을 올렸고 `record_tx` 행을 아직 넣지 않음)으로 한다. 그래서 기존 적재기와 판본 쓰기는 같은 새 id를 두고 경쟁하지 않는다. 이것이 #807 N2의 복수 id 잠금 순서 문제의 답이다(9.3절).
- W-08. `record_clock.last_seq`는 `record_tx(seq)`를 지연 외래 키로 가리킨다. 시계 행을 올리고 `record_tx` 행 없이 확정하는 트랜잭션은 거부된다. 그래서 기록 표식이 열린 채로 남지 않는다(9.3절).
- W-09. 클라이언트는 기록 시각, 순번, 기록자를 보낼 수 없다. 기록자와 쓰기 경로는 서버가 `record_tx`에 적는다(7.5절).
- W-10. 사건 기록의 논리 대상 id는 출처 키와 사건 키에서 서버가 만든다. 내용이나 도착 순서는 id에 들지 않는다(7.2절).
- W-11. 시간 값은 형식으로 정밀도를 정하고, 포함 종료 표기는 적재기가 다음 단위의 시작으로 바꾼다. 원래 표기는 남긴다. 추정 시각은 받지 않으며 모든 시간 값은 출처 종류(`time_origin`)를 가진다. 시간대를 물려받은 현지 일시는 순간이 하나일 때만 받고, 물려받은 IANA 이름을 남긴다(7.3절, 7.4절).
- W-12. 판본 쓰기 경로는 팩 이름 태그 `source`를 쓰지 않는다. 판본 구성 행의 메타데이터와 속성에는 `pack_id`와 판본 참조 키만 있다(7.7절).
- W-13. 이동은 논리 대상과 그 근거 닫힘을 한 트랜잭션으로 옮기고, 확정 직전에 팩 불일치 0을 검증한다. `versions`의 `ON UPDATE CASCADE` 외래 키 하나만 CASCADE 허용 목록에 넣는다(11.2절).
- W-14. PostgreSQL `packs`에 서버 시퀀스가 발급하는 세대 열을 더한다. 판본 쓰기를 켠 저장소의 모든 팩 삭제는 공통 작업 단위 하나에서 하고, 트랜잭션 id에 묶인 삭제 표식으로 판본 표 삭제를 허용한다(12절).

## 5. 현재 흐름과 바뀐 흐름

### 5.1 법조문 판본

- 지금: 팩 빌드가 조문 노드와 청크를 만든다. 다음 빌드에서 같은 노드 id의 속성과 청크 본문을 덮어쓴다. 앞 판본의 본문과 시행일은 남지 않는다.
- 바뀐 뒤: 팩 빌드가 판본 입력 파일(가칭 by-pack `versions.jsonl`)을 더 만든다. 적재기는 노드, 엣지, 청크 적재 뒤에 판본 쓰기 함수를 부른다. 조문 노드는 논리 대상이 되고, 판본마다 개정본 노드와 원문이 생긴다. 다음 빌드가 같은 판본을 다시 내면 멱등으로 끝난다. 시행일을 고친 빌드는 기대 상태와 함께 시간 정정 항목을 낸다.

### 5.2 세션 누적 기록

- 지금: 세션 발화는 `pack_ingest`의 본문 노드나 외부 적재기의 청크로 들어간다. 외부 적재기의 전량 교체 방식은 입력에 없는 행을 증분 마감으로 지운다.
- 바뀐 뒤: 발화 하나가 사건 논리 대상 하나다(T-40). 출처 키와 사건 키(세션 id와 메시지 id 같은 원자료의 안정 식별자)로 id를 만든다(W-10). 같은 세션을 다시 적재하면 같은 사건은 멱등이고, 늦게 온 사건은 새 논리 대상이며, 원자료가 고친 발화는 기대 상태와 함께 내용 정정이다. 증분 마감은 사건 행을 후보로 보지 않는다(W-05).

## 6. 범위

| 이슈 범위 항목 | 이 문서의 위치 |
|---|---|
| 발행일, 사건 시각, 시행 기간의 수신과 누락, 오류 정책. 추정 시각 금지 | 7.3절, 7.4절, 7.6절 |
| 세션 누적 추가와 판본 정정의 구분 | 8절 |
| 동일 판본 재입력의 멱등성, 내용 변경, 시행일 정정, 소급 정정, 철회 | 8절 |
| 증분 마감의 이력 보존 경계 | 10절 |
| 새 판본, 기간 종료, 청크, 벡터, 색인의 원자 반영과 실패, 재시도, 동시 쓰기 | 9절 |
| 과거 판본의 참조와 provenance, 기록 시각 위조 방지 | 7.5절, 9.4절, 11절 |

## 7. 판본 쓰기 입력 계약

### 7.1 묶음과 항목

판본 쓰기 함수는 묶음 하나를 받는다.

| 필드 | 뜻 |
|---|---|
| `pack_id` | 쓰기 대상 팩 하나(S-08). 기존 `resolve_write_pack`과 `authorize`를 거친다 |
| `sources` | 출처 키별 선언. 지금은 `time_zone`(IANA 이름) 하나다(T-11) |
| `items` | 항목 목록. 순서는 결과 보고의 순서일 뿐 의미가 없다. 판본 키 하나에 항목 하나만 둔다(8.2절 1번) |
| `dry_run` | 참이면 쓰지 않고 항목마다 현재 상태와 예상 결과를 낸다(8.3절) |

항목 하나는 판본 하나의 목표 상태를 선언한다. 작업 종류는 `op`이고 `record`와 `retract` 둘이다.

| 필드 | `record` | `retract` | 뜻 |
|---|---|---|---|
| `target` | 필수 | 필수 | 논리 대상(7.2절) |
| `version` | 필수 | 필수 | 판본 키의 나머지 `jurisdiction`, `source_key`, `parallel_key`, `version_key` |
| `content` | 필수 | 없음 | 내용 개정본(7.7절) |
| `time` | 필수 | 없음 | 유효 기간 또는 사건 시각과 종료 표식(7.3절, 7.4절) |
| `source_dates` | 선택 | 없음 | 원자료 날짜(T-03). 시간 축으로 쓰지 않는다 |
| `evidence` | 선택 | 없음 | 시간 근거와 적용 조건 근거(#807 모델 6절 `state_evidence`) |
| `predecessor` | 선택 | 없음 | 같은 논리 대상의 앞 판본 키 |
| `expected` | 조건부 | 필수 | 기대 현재 상태(8.2절) |

`record` 항목은 현재 상태 전체를 다시 적는다. 일부 필드만 고치는 패치 형태는 두지 않는다. 그래서 멱등 판정이 항목 하나와 현재 상태 하나의 비교로 끝난다. 시간만 고칠 때 본문을 다시 보내지 않도록 `content`는 같은 판본의 기존 개정본 id 참조(`{"content_id": ...}`)를 받는다.

### 7.2 논리 대상과 판본 키

- 기존 노드를 논리 대상으로 쓸 때: `target.logical_id`에 기존 노드 id를 적는다. 그 노드가 같은 팩에 있어야 한다(S-14). `space`와 `node_type`을 함께 적고 저장된 값과 다르면 거부한다(`logical_target_mismatch`). 판본 쓰기는 논리 대상 노드의 속성을 바꾸지 않는다. 판본과 무관한 속성은 기존 `ontology_add_node`로 고친다.
- 새 판본 대상: `target.logical_id`, `space`, `node_type`, `properties`를 적는다. 노드가 없으면 같은 트랜잭션에서 만든다. id는 예약 접두사(W-07)를 쓰지 못한다. `properties`에는 팩 이름 태그 `source`와 정체 키(`id`, `node_id`, `pack_id`, `space`)를 적지 못한다(W-12, `invalid_request`). 같은 묶음의 여러 항목이 같은 새 대상을 선언하면 `space`, `node_type`과 `properties`의 정규 JSON 바이트가 모두 같아야 한다. 다르면 묶음 순서와 무관하게 거부한다(`logical_target_mismatch`).
- 새 사건 대상(W-10): `target.event_key`를 적고 `logical_id`는 적지 않는다. 서버가 `"evt:"`와 `sha256(b"opencrab.issue808.event.v1\0" + canonical_json_bytes({"source_key": ..., "event_key": ...}))`의 앞 32자리로 id를 만든다. `pack_id`는 입력에 넣지 않는다. 그래서 이동이 id를 바꾸지 않는다. 다른 팩이 같은 출처 키와 사건 키를 쓰면 같은 id가 나오므로 기존 소유 검사가 거부한다(#807 모델 10.1절). 사건 키가 없으면 거부한다(`event_key_required`). 내용 digest나 도착 순번으로 사건 키를 대신하지 않는다. 같은 사건의 본문 정정이 새 사건이 되기 때문이다.
- 축 종류: 첫 기록이 `target.axis_kind`(`valid` 또는 `event`)를 정한다. 뒤 항목의 값이 다르면 거부한다(`axis_kind_conflict`).
- 사건 대상의 판본은 하나다. 사건 항목의 `jurisdiction`, `parallel_key`, `version_key`는 빈 문자열이어야 한다. 값을 적으면 거부한다(`event_version_fields_forbidden`). `source_key`는 사건 id의 입력과 같아야 한다. 그래서 같은 사건에 둘째 판본이 생기지 않는다. 사건의 정정은 그 하나의 판본의 새 상태다.
- `version_key`: 유효 축 대상에서 필수이고 비어 있지 않은 문자열이다(`version_key_required`). 원자료가 판본을 가르는 이름(예: 개정 차수나 개정 공포 식별자)이다. 시행일이나 적재 시각으로 만들지 않는다. 시행일 정정이 새 판본이 되기 때문이다.
- `parallel_key`: 적용 조건 객체다. 서버가 `canonical_json_bytes`로 직렬화한다. 없으면 빈 문자열이다(#807 모델 3절).
- 판본 id와 개정본 id는 #807 모델 3절의 규칙으로 서버가 계산한다. 클라이언트가 보낸 `version_id`, `content_id` 값은 참조로만 쓰고 계산 값과 다르면 거부한다(`version_identity_conflict`).

### 7.3 시간 값 문법

값은 문자열이다. 형식이 정밀도를 정한다(T-14).

| 형식 | 정밀도 |
|---|---|
| `YYYY` | `year` |
| `YYYY-MM` | `month` |
| `YYYY-MM-DD` | `day` |
| `YYYY-MM-DDTHH:MM` + 오프셋 | `minute` |
| `YYYY-MM-DDTHH:MM:SS` + 오프셋 | `second` |
| `YYYY-MM-DDTHH:MM:SS.f`(소수 1~6자리) + 오프셋 | `microsecond` |

- 오프셋은 `Z` 또는 `+HH:MM`, `-HH:MM`이다. 오프셋 없는 일시는 그 항목 `source_key`의 `sources` 선언 시간대를 물려받는다. 둘 다 없으면 `time_zone_required`다(T-11).
- 날짜와 그보다 낮은 정밀도 값은 결과 단위의 관할 시간대로 해석한다(T-12, #807 모델 9절). 결과 단위의 첫 판본 항목이 `version.jurisdiction_time_zone`으로 그 값을 정한다. 유효 축 대상에서 필수다. 뒤 항목의 값이 저장된 값과 다르면 거부한다(`result_unit_time_zone_conflict`). 같은 묶음에서 새 결과 단위를 만들면 그 단위의 항목 가운데 시간대를 적은 항목의 값을 모든 항목에 쓴다. 한 항목에만 적어도 묶음 순서와 무관하게 같은 결과다. 묶음 안에서 값이 서로 다르면 거부한다. 바꾸는 절차는 이 설계의 범위 밖이다.
- 시간대 이름은 서버의 IANA 시간대 자료로 확인한다. 모르는 이름은 `invalid_time_zone`이다. 쓸 때 쓴 tzdata 판을 상태의 `attrs`에 남긴다(#807 모델 4.1절).
- 시만 있는 형식, 주 날짜, 서수 날짜, `24:00`, 초 `60`(T-16), 7자리 이상 소수는 `invalid_time_value`다.
- 시간대를 물려받은 현지 일시는 순간이 정확히 하나일 때만 받는다. 판정은 역변환이다. `fold=0`과 `fold=1`로 각각 UTC로 바꾸고, 그 UTC를 같은 시간대의 현지 일시로 되돌린다. 두 결과 순간이 다르고 둘 다 원래 현지 일시로 돌아오면 겹친 시각이므로 `time_zone_ambiguous`다. 어느 쪽도 원래 현지 일시로 돌아오지 않으면 건너뛴 시각이므로 `time_nonexistent`다. 둘이 같은 순간이면 받는다. 날짜 이하 정밀도의 경계(관할 시간대의 그날 자정)도 같은 판정을 받는다. 그날 자정이 없는 시간대면 `time_nonexistent`로 거부한다. 다음 단위의 시작(다음 날 자정 등)은 그 순간을 저장하는 곳에서만 같은 판정을 받는다. 포함 종료(7.4절)와 날짜 이하 정밀도 사건 시각의 끝(`event_end_us`)이다. 그래서 다음 자정이 없는 날짜도 시작 값과 배타 종료 값으로는 받고, 포함 종료와 사건 시각으로는 `time_nonexistent`로 거부한다. 달력 범위를 넘는 값(예: 연도 9999의 포함 종료)은 `invalid_time_value`다. 오류 응답은 오프셋을 적으라고 알린다. 오프셋을 적은 값은 이 판정을 받지 않는다.
- `*_original` 열에는 입력 문자열을 그대로 둔다. 물려받은 시간대는 `attrs`의 `time_zone_source`에 출처 종류(`source_declaration` 또는 `result_unit`)와 IANA 이름(예: `Asia/Seoul`)을 함께 남긴다. 오프셋을 적은 값은 `value`이고 이름이 없다. 이름을 남기므로 tzdata 판(위 항목)과 함께 같은 순간을 다시 계산할 수 있다.

### 7.4 유효 기간, 사건 시각, 종료

유효 축 항목의 `time`이다.

| 필드 | 형태 | 규칙 |
|---|---|---|
| `valid_from` | 경계 객체 | 필수. 생략하면 `time_boundary_required`. 빈 값을 시작 무한으로 해석하지 않는다(T-21) |
| `valid_to` | 경계 객체 | 필수. 무기한은 `{"kind": "unbounded"}`로 명시한다 |
| `end_kind` | `repealed`, `expired`, `invalidated` | 선택. `valid_to`가 `unbounded`이면 거부(`end_kind_requires_end`). 값을 적으면 `end` 목적 근거가 필요하다(`end_evidence_required`) |
| `never_effective` | 참 | 선택. 참이면 `valid_from`, `valid_to`, `end_kind`를 적지 않는다. `end` 목적 근거와 `source_dates`의 결정 날짜가 필요하다(T-24) |
| `basis_kind` | `article_explicit`, `law_default_checked`, `law_default_unchecked` | 선택(T-51). 법령 적재기는 조문 판본마다 적는다(13.1절의 법령 적재 시험) |
| `time_origin` | 경계별 출처 종류 | 필수(W-11) |

경계 객체는 아래 넷 가운데 하나다(T-21, #807 모델 4.2절).

- `{"kind": "value", "value": V}`. 종료 쪽만 `"inclusive": true`를 받는다.
- `{"kind": "uncertain", "lo": V1, "hi": V2}`. 가능한 범위 `[lo, hi)`다. `lo < hi`가 아니면 `invalid_time_value`다. `lo`와 `hi`는 같은 정밀도여야 한다. 상태의 정밀도 열이 값 하나이기 때문이다. 다르면 `invalid_time_value`다.
- `{"kind": "unknown"}`.
- `{"kind": "unbounded"}`. 시작 쪽은 입력자가 이 형태로 적을 때만 받는다.

포함 종료 변환(T-22)은 아래와 같다.

- `"inclusive": true`인 종료 값 D는 관할 달력에서 D의 정밀도 단위의 다음 단위 시작으로 저장한다. 날짜는 다음 날, 월은 다음 달 1일, 연은 다음 해 1월 1일이다. 정밀도는 원래 단위 그대로 둔다.
- 분 이상 정밀도의 포함 종료는 다음 순간이 정의되지 않으므로 거부한다(`inclusive_end_requires_date`). 시작 쪽과 `uncertain`, `unknown`, `unbounded`의 포함 표기도 거부한다.
- `valid_to_original`은 입력 문자열이고 `attrs.valid_to_inclusive`가 참이다. 이 둘이 원래 표현의 근거다.
- 변환 뒤에 T-23(`invalid_period_reversed`)과 T-24(`invalid_period_empty`)를 검사한다. 예를 들어 `[2026-07-01, 2026-06-30 포함]`은 저장 종료가 `2026-07-01`이므로 빈 기간으로 거부한다.

사건 축 항목의 `time`은 `event_at` 하나다. 값 문자열이거나 `{"kind": "unknown"}`이다. 생략하면 `time_boundary_required`다. 사건 시각은 원자료가 적은 값만 받는다. 적재 시각이나 수신 순서로 채우지 않는다. 원자료에 시각이 없으면 `unknown`으로 적는다.

`time_origin`(W-11)은 경계 이름(`valid_from`, `valid_to`, `event_at`)을 키로 하는 객체다. 값은 `{"kind": ..., "field": ...}`이고 `kind`는 아래 가운데 하나다. 상태의 `attrs`에 남고 `state_digest`에 든다.

- `source_text`: 원자료 본문이 정한 값이다. 그 목적의 근거(`valid_from`, `valid_to`, `event`)가 필요하다(`time_evidence_required`).
- `source_field`: 원자료의 구조 필드가 정한 값이다(예: 메시지의 작성 시각 필드). `field` 이름이 필요하다.
- `operator`: 입력자가 직접 정한 값이다. 기록자는 `record_tx`에 남는다.

추정, 추론, 기본값 출처는 목록에 없다. 그래서 그런 값을 보낼 형태가 없다. `unknown`과 `unbounded` 경계에는 `time_origin`이 필요 없다.

원자료 날짜(T-03, T-50)는 `source_dates`의 이름 있는 값(`promulgated`, `published`, `written`, `modified`, `decided`)이다. 상태의 `attrs`에 원래 문자열로 둔다. 판본 쓰기는 원자료 날짜를 유효 시작, 사건 시각, 기록 시각으로 옮기지 않는다. 공포일만 있고 시행일이 없는 조문은 `valid_from`을 `unknown`으로 적는다. 적재기가 공포일에 20일을 더하는 계산(헌법 제53조 제7항)은 법률 적용 판단이므로 하지 않는다(T-55). 원자료가 그 계산 결과를 시행일로 적었을 때만 그 값을 `source_text`로 받는다.

정정과 효력 상실(T-56)은 원자료가 정한 새 유효 종료와 `end_kind`를 담은 `record` 항목이다. 시스템은 소급 여부를 판정하지 않는다.

### 7.5 기록 시각과 기록자

- 묶음과 항목 어디에도 `recorded_from`, `recorded_to`, `recorded_at`, `recorded_us`, `seq`, `epoch`, `known_at`, `recorded_by` 키를 받지 않는다(`recorded_time_not_client_settable`, T-02). 판정은 기존 `write_gate.reject_boundary_identity`와 같은 위치, 즉 서버 기본값을 채우기 전 입구에서 한다.
- 예외는 `expected` 객체 하나다. 그 안의 `epoch`, `recorded_from_seq`, `retracted_seq`는 서버가 앞서 돌려준 값을 비교용으로 되돌려 보내는 것이다. 저장할 기록 축 값을 정하지 않는다. `expected` 밖의 같은 키와 `expected` 안의 다른 기록 축 키는 거부한다.
- 기록자와 쓰기 경로는 `record_tx` 행에 둔다. #807 모델 6절의 `record_tx`에 `recorded_by`(서버가 정한 principal id)와 `channel`(`mcp`, `rest`, `cli`, `loader`)을 더한다. 이 두 값은 `state_digest`에 들지 않는다. 그래서 다른 경로로 같은 상태를 다시 보내도 멱등이다.
- `record_tx`의 순번 0 행을 스키마 생성 때 하나 넣는다. 기록 시각은 정수 최솟값이고 기록자는 없다. W-08의 지연 외래 키가 가리킬 첫 행이다. #807 모델 5.3절의 "그런 행이 없으면 B는 0"은 이 행을 찾는 것과 결과가 같다.

### 7.6 추출과 승격

- `extract`, `harness_promotion_apply`, `pack_ingest`의 노드와 엣지 입력은 판본 쓰기 함수를 부르지 않는다(W-02). 이 경로의 속성에 날짜가 있어도 노드 속성일 뿐 시간 축이 아니다(T-01).
- 추출 결과를 판본으로 만들려면 별도 적재기가 원자료 근거(`source_text`와 근거 위치)를 붙여 판본 쓰기 함수를 부른다. 그 적재기는 이 설계의 범위 밖이다.

### 7.7 내용 개정본

- `content`는 `node_type`, `properties`, `body`, `chunks`, `edges`다. `chunks`는 원자료 순서의 문자열 목록이다. 서버는 청크를 나누지 않는다. 청크 분할이 `content_digest`의 입력이므로 같은 입력은 같은 개정본이어야 한다(#807 모델 3.1절).
- `chunks`가 비면 본문 행 하나만 만든다. 본문 행과 청크 행 모두 벡터를 가진다(#807 모델 16.2절의 검증 질의). 벡터 문서는 그 행의 본문이다.
- `edges`는 `(relation, to_id, properties)` 목록이다. 도착은 같은 팩의 논리 대상 id나 개정본 id다(#807 모델 8절, 10.1절). 같은 묶음이 등록할 논리 대상과 개정본도 도착이 된다. 판정은 계획 단계에서 하므로 항목 순서와 id 순서에 무관하다. 쓰기는 묶음의 모든 새 개정본 노드를 엣지보다 먼저 쓴다. 같은 팩의 일반 노드는 도착이 아니다(`version_edge_endpoint_mismatch`).
- 판본 구성 행의 메타데이터는 `pack_id`, `content_id`, `role`, `ordinal`이다. 팩 이름 태그 `source`를 넣지 않는다(W-12). 그래서 `normalize.transform_chunk_meta`를 쓰지 않는다. 그 함수는 `source`에 팩 이름을 넣기 때문이다. 기존 원문 소유 판정 `_doc_owner_pred`는 `pack_id`를 먼저 보므로 `source`가 없어도 소유를 읽는다. 구현은 이 판정을 시험으로 고정한다(13.1절 W-T18).

## 8. 작업 구분과 멱등

### 8.1 입력 상황과 저장 동작

| 입력 상황 | 항목 | 저장 동작(#807 모델 7.1절) | 응답 결과 |
|---|---|---|---|
| 처음 보는 판본 키 | `record` | 판본, 필요하면 개정본, 첫 상태 | `recorded` |
| 같은 판본 키, 현재 상태와 같은 `state_digest` | `record` | 쓰지 않음 | `unchanged` |
| 같은 판본 키, 같은 개정본, 다른 시간 값이나 근거 | `record` + `expected` | 시간 정정. 현재 상태를 닫고 새 상태 | `corrected` |
| 같은 판본 키, 다른 내용 | `record` + `expected` | 내용 정정. 새 개정본과 새 상태 | `corrected` |
| 다른 `version_key`(개정) | `record` | 새 판본. 앞 판본은 그대로 남는다. 앞 판본의 종료를 고치려면 같은 묶음에 앞 판본의 정정 항목을 넣는다(E-03) | `recorded` |
| 소급 입력(유효 시작이 기록 시각보다 이름) | `record` | 새 판본과 같다. 특별한 처리가 없다. 기록 축이 소급을 드러낸다(E-02) | `recorded` |
| 새 사건 키 | `record` | 새 사건 논리 대상, 판본, 개정본, 상태 | `recorded` |
| 같은 사건 키, 다른 본문 | `record` + `expected` | 사건의 내용 정정(E-12) | `corrected` |
| 판본 철회 | `retract` + `expected` | 현재 상태를 닫는다 | `retracted` |
| 철회된 판본 키에 다시 기록(복구) | `record` + `expected`(철회 순번) | 새 상태를 더한다. 순번 구간에 빈 곳이 생긴다(#807 모델 16.2절) | `recorded` |

`state_digest`는 #807 모델 7.1절의 정의를 따른다. 상태 행의 시간 열, `content_id`, `end_kind`, `basis_kind`, `never_effective`, `predecessor_version_id`, `attrs`(tzdata 판, 원자료 날짜, `time_origin`, 포함 종료 표식 포함)와 근거 행 목록이다. 기록 축 열, `record_tx`의 기록자, `attrs`의 tzdata 판은 빼고 계산한다. tzdata 판은 계산에 쓴 자료의 표시일 뿐 상태의 내용이 아니다. 그래서 tzdata가 바뀐 서버에서 같은 입력을 다시 보내도 다시 계산한 `*_us`가 같으면 `unchanged`다. `*_us`가 달라지면 digest가 달라지고, 그것은 #807 모델 4.1절의 시간 정정이므로 `expected`가 필요하다.

### 8.2 기대 상태와 재시도

판본의 저장 상태는 셋이다. `versions` 행이 없으면 미등록, 행과 현재 상태가 있으면 현재, 행은 있고 현재 상태가 없으면 철회다. `expected`의 형태도 셋이다.

- `"absent"`: 미등록을 기대한다.
- `{"epoch": E, "recorded_from_seq": N}`: 현재 상태 `N`을 기대한다.
- `{"epoch": E, "retracted_seq": R}`: 순번 `R`에 철회된 상태를 기대한다. `R`은 마지막 상태의 `recorded_to_seq`다.

판정은 쓰기 트랜잭션 안에서 잠금을 쥔 뒤에 한다(9.2절). 아래 두 표가 모든 조합이다. 표에 없는 조합은 없다.

판정 순서는 아래와 같다.

1. 묶음 검사: 서버가 계산한 판본 키(판본 id)가 묶음 안에서 둘 이상이면 상태를 읽기 전에 묶음 전체를 `version_duplicate_in_batch`로 거부한다. `op`와 내용이 같아도 같다. 그래서 같은 판본의 상충 항목(기록과 철회, 서로 다른 정정)이 항목 순서에 따라 다른 결과를 내지 않고, 재시도가 첫 실행과 다른 판정을 받지 않는다.
2. epoch 검사: 순번형 `expected`(`recorded_from_seq` 또는 `retracted_seq`)의 `epoch`가 저장소의 현재 기록선과 다르면 digest를 보기 전에 `version_state_conflict`다. 미등록 판본에 순번형 `expected`를 보낸 경우도 충돌이다.
3. 무쓰기 성공: `record` 항목은 현재 상태가 있고 후보 `state_digest`가 그 값과 같으면 `unchanged`다. 이때 `expected`는 없음, `"absent"`, 같은 `epoch`의 옛 순번 가운데 무엇이어도 된다. 쓸 것이 없으므로 덮어쓰기도 없다.
4. 그 밖의 경우는 아래 표다.

| `record`의 `expected` | 미등록 | 현재(다른 digest) | 철회 |
|---|---|---|---|
| 없음 | 기록 `recorded` | `version_precondition_required` | `version_precondition_required` |
| `"absent"` | 기록 `recorded` | `version_state_conflict` | `version_state_conflict` |
| `{epoch, recorded_from_seq: N}` | `version_state_conflict` | 현재가 `N`이면 정정 `corrected`, 아니면 `version_state_conflict` | `version_state_conflict` |
| `{epoch, retracted_seq: R}` | `version_state_conflict` | `version_state_conflict` | 마지막 철회 순번이 `R`이면 복구 `recorded`, 아니면 `version_state_conflict` |

`retract` 항목은 `{epoch, recorded_from_seq: N}` 형태의 `expected`만 받는다. 닫을 현재 상태를 지목해야 하기 때문이다.

| `retract`의 `expected` | 미등록 | 현재 | 철회 |
|---|---|---|---|
| 없음 | `version_precondition_required` | `version_precondition_required` | `version_precondition_required` |
| `"absent"` 또는 `retracted_seq` | `version_state_conflict` | `version_state_conflict` | `version_state_conflict` |
| `{epoch, recorded_from_seq: N}` | `version_state_conflict` | 현재가 `N`이면 철회 `retracted`, 아니면 `version_state_conflict` | 상태 `N`이 마지막 상태이고 철회로 닫혔으면 `unchanged`(같은 철회의 재시도), 아니면 `version_state_conflict` |

"철회로 닫힘"은 그 상태의 `recorded_to_seq` 순번에 같은 판본의 새 상태가 없다는 뜻이다. 정정으로 닫힌 상태는 같은 순번에 새 상태가 있으므로 구분된다. 두 표는 2번 epoch 검사를 통과한 항목에만 쓴다. `version_state_conflict`는 지금 저장 상태(미등록, 현재의 `epoch`와 `recorded_from_seq`와 `state_digest`, 철회의 `epoch`와 `retracted_seq`)를 알린다.

이 판정이 주는 성질은 아래와 같다.

- 같은 묶음의 재시도는 안전하다. 확정된 `record` 항목은 무쓰기 성공으로 `unchanged`, 확정된 `retract` 항목은 철회 칸의 `unchanged`다. 확정되지 않은 항목은 처음과 같은 판정을 받는다. 확정 결과를 모르는 연결 끊김 뒤에도 같다. `"absent"`를 적은 첫 기록의 응답을 잃어도 재시도는 `unchanged`다.
- 늦게 도착한 옛 요청이 뒤의 정정이나 철회를 덮어쓰지 않는다. 내용이 다른 옛 첫 기록 요청은 `version_precondition_required`나 `version_state_conflict`, 옛 정정 요청은 `version_state_conflict`다. 철회된 판본은 철회 순번을 적은 명시적 복구로만 다시 기록된다.
- 두 작성자가 같은 판본을 동시에 정정하면 뒤 작성자는 앞 작성자의 확정을 기다린 뒤 판정을 받는다. 두 내용이 같으면 뒤 작성자는 `unchanged`, 다르면 `version_state_conflict`다. 작성자는 다시 읽고 판단한다.
- 순번은 저장소 기록선 안에서만 뜻이 있으므로 `epoch`를 digest보다 먼저 비교한다. 복원 뒤의 옛 기대 상태는 내용이 같아도 거부되고, 그 항목이 든 묶음 전체가 되돌아간다(#807 모델 5.4절). 그래서 복원 전 요청의 묶음이 일부 항목만 통과하지 않는다.

재시도는 처음 보낸 묶음을 `expected`까지 그대로 다시 보내는 것이다. 적재기는 재시도 때 `dry_run`으로 `expected`를 새로 채우지 않는다. 새로 채우면 다른 작성자의 뒤 정정을 옛 내용으로 덮어쓰기 때문이다. 기대 상태를 새로 읽는 것은 새 원자료로 새 적재를 시작하는 새 결정일 때만이다(8.3절).

### 8.3 dry_run

`dry_run`은 쓰기 트랜잭션을 열지 않는 읽기다. 항목마다 계산한 `version_id`, `content_id`, 저장 상태(8.2절의 셋 가운데 하나와 그 값), 현재 상태의 `state_digest`, 그리고 8.2절 판정 순서와 두 표가 낼 예상 결과를 돌려준다. 판본 키가 중복된 묶음은 `dry_run`에서도 8.2절 1번대로 `version_duplicate_in_batch`로 거부한다. 인가, 소유 조회와 상태 조회는 한 읽기 스냅숏에서 한다. 상태는 이 팩 소유로 확인된 판본과 미등록 판본에만 낸다. 그래서 조회 사이에 다른 팩이 같은 판본을 등록해도 그 판본의 상태를 내지 않는다.

원자료를 권위로 삼는 전량 재적재 적재기(예: 새로 빌드한 법령 팩)는 실행을 시작할 때 한 번 `dry_run`으로 기대 상태를 읽어 묶음에 넣는다. 이것은 지금 증분 적재가 `live_pack_state` 스냅숏을 먼저 읽는 흐름과 같다. 그 실행 안의 재시도는 같은 묶음을 쓴다. `dry_run` 결과와 실제 쓰기 사이에 다른 작성자가 확정하면 8.2절의 표가 `version_state_conflict`로 거부하고, 적재기는 그 항목을 보고하고 멈춘다. 같은 원자료 빌드로 실행을 다시 시작하는 것은 운영자의 새 결정이며 그때 기대 상태를 다시 읽는다. 옛 빌드의 입력 파일을 다시 적재하면 뒤의 정정을 옛 값으로 되돌리는 정정이 된다. 그래서 적재기는 마지막으로 적재한 원자료 빌드 식별자를 자기 적재 기록에 두고 그보다 옛 빌드의 실행을 거부한다. 이 기록과 빌드 순서 규칙은 적재기의 것이다. 판본 상태와 `state_digest`에 넣지 않는다. 내용이 같은 새 빌드가 매번 정정을 만들지 않게 하기 위해서다.

## 9. 원자성, 실패, 동시 쓰기

### 9.1 트랜잭션 단위

- 묶음 하나가 트랜잭션 하나다(W-06). 한 항목이라도 거부되면 묶음 전체를 되돌린다. 응답은 첫 거부의 항목 번호와 오류를 낸다(14절). 모든 항목이 `unchanged`이면 트랜잭션을 되돌리고 순번을 쓰지 않는다(#807 모델 5.2절).
- 순서는 #807 모델 7.2절 그대로다. 임베딩은 트랜잭션 전에 계산한다. 임베딩 실패는 아무것도 쓰지 않고 끝난다. 한 트랜잭션 안의 쓰기 순서는 그래프 노드, 노드 문서, 엣지, 벡터, 원문, 개정본 등록, 상태와 근거, 중첩 검사, `record_tx`, COMMIT이다.
- 한 묶음 안에서 같은 종류의 새 행은 id의 UTF-8 바이트 순서로 쓴다. 지금 PostgreSQL 그래프 쓰기의 `_lock_graph_rows`가 `convert_to(node_id, 'UTF8')` 순서로 잠그는 것과 같다. 판본 쓰기끼리는 시계 행에서 이미 직렬이므로 이 순서는 결과를 결정적으로 만드는 용도다.
- 단일 SQLite에서는 `BEGIN IMMEDIATE`와 운영 쓰기 잠금(`write_lock`)이 쓰기를 직렬화한다. 벡터 `vec0` 행도 같은 파일의 같은 트랜잭션에 있으므로 원문과 벡터가 함께 확정된다.
- 파생 색인(SQLite): 지금 원문 FTS는 트리거가 아니라 저장 함수가 `_source_fts_sqlite.insert_protected`를 불러 쓴다. 노드 BM25 색인은 `doc_nodes` 트리거가 대기 키만 적고 저장 함수가 `_node_bm25_sqlite.reindex_key`로 재색인한다. 일반 노드 쓰기는 BM25 재색인 실패를 SAVEPOINT만 되돌리고 문서 쓰기를 유지한다(`local_sql_doc_store.py`의 노드 문서 쓰기). 판본 쓰기는 이 두 함수를 공유 트랜잭션 안에서 그대로 부르되, 색인 실패를 묶음 전체의 되돌림으로 전파한다. 그래서 확정된 개정본은 원문 FTS 항목과 노드 BM25 항목을 늘 함께 가지고, 대기 키가 남지 않는다. 일반 쓰기의 실패 처리는 바꾸지 않는다.
- 파생 색인(PostgreSQL): GIN 색인은 DB가 같은 트랜잭션에서 갱신한다.
- 확정 뒤에 기존 쓰기처럼 BM25 캐시를 무효화한다(`invalidate_bm25_cache`). 캐시 무효화 실패는 다음 질의의 재구축으로 회복된다.

### 9.2 동시 쓰기

| 경쟁 | 직렬화 지점 | 결과 |
|---|---|---|
| 판본 쓰기 둘 | SQLite `BEGIN IMMEDIATE`. PostgreSQL `packs` 행 `FOR SHARE`, 그래프 advisory lock, 시계 행 | 뒤 쓰기는 앞 확정 뒤의 상태로 8.2절 판정을 받는다. 중첩 검사는 확정된 상태를 본다 |
| 판본 쓰기와 일반 그래프 쓰기 | 같은 advisory lock(PostgreSQL), `BEGIN IMMEDIATE`(SQLite) | 논리 대상 노드의 등록과 일반 노드 쓰기가 섞이지 않는다 |
| 판본 쓰기와 청크 적재, `write_source` | 예약 id(W-07) | 둘이 같은 새 id를 쓰지 않는다. 청크 적재가 예약 id를 쓰면 첫 행에서 기다리지 않고 거부된다 |
| 판본 쓰기와 팩 삭제 | PostgreSQL `packs` 행 `FOR UPDATE`와 `FOR SHARE`(12절). 판본 쓰기를 켠 저장소는 판본 0건의 팩 삭제도 이 분기다. SQLite 팩 세대와 삭제 예약 확인(`validate_pack_writes`) | 삭제가 먼저면 판본 쓰기는 팩 없음으로 끝난다. 판본 쓰기가 먼저면 삭제는 확정을 기다린 뒤 판본 행까지 지운다. SQLite는 팩 세대를 인가 앞뒤에서 읽어 같을 때만 쓰고, 쓰기 트랜잭션 안에서 그 세대를 다시 확인한다. 그래서 인가 뒤의 삭제와 재생성은 소유자가 같아도 거부된다 |
| 판본 쓰기와 증분 마감 | 마감의 현재 상태 재판정(10.2절)과 DB 보호 | 스냅숏 뒤에 등록된 논리 대상을 마감이 지우지 않는다 |
| 판본 쓰기와 이동 | 이동 배치의 트랜잭션과 배치 검사(11.2절) | 배치 사이에 등록된 판본을 다음 배치가 반쪽만 옮기지 않는다 |

### 9.3 예약 id와 기록 표식(W-07, W-08)

#807 N2의 문제는 판본 쓰기와 기존 청크 적재가 같은 새 id 여러 개를 서로 다른 순서로 잡는 경우다. 공통 잠금 순서를 강제하려면 기존 적재기의 입력 순서 쓰기를 모두 바꿔야 한다. 직렬화하려면 기존 적재기가 advisory lock을 잡아야 한다. 이 설계는 둘 대신 경쟁 자체를 없앤다.

- 판본이 소유하는 행의 id는 모두 예약 접두사를 가진다. 개정본 노드와 본문 원문은 `vrev:`, 청크 원문과 벡터는 `vrev:...#n`, 사건 논리 대상은 `evt:`다. 판본 id `ver:`는 그래프 행이 아니지만 같은 규칙으로 예약한다.
- `graph_nodes`, `doc_sources`, `doc_nodes`, PostgreSQL 벡터 표의 BEFORE INSERT 트리거는 예약 id의 새 행을 기록 표식이 열린 트랜잭션에서만 받는다. 엣지는 `from_id`가 예약 id인 새 행에 같은 검사를 한다. 도착이 예약 id인 엣지는 막지 않는다. 남의 개정본을 가리키는 것은 그 개정본을 바꾸지 않기 때문이다.
- 기록 표식은 `record_clock.last_seq > max(record_tx.seq)`다. 판본 쓰기 트랜잭션만 시계 행을 올리고, `record_tx` 행은 COMMIT 직전에 넣는다(#807 모델 5.2절). 다른 PostgreSQL 트랜잭션은 확정되지 않은 시계 값을 보지 못하므로 표식이 닫혀 보인다. #807 모델 8.1절의 `content_sources` INSERT 트리거가 쓰는 "지금 쓰기의 순번" 조건과 같은 표식이다.
- W-08의 지연 외래 키가 표식이 열린 채로 확정되는 경우를 막는다. 판본 행 없이 시계만 올린 트랜잭션도 `record_tx` 행 없이는 확정되지 않는다.
- SQLite `vec0`는 트리거를 받지 않는다. 벡터 쓰기 함수(`sqlite_vec_store.py`의 upsert)가 같은 표식을 읽어 거부한다(#807 모델 8.1절의 쓰기 함수 검사와 같은 위치). SQLite는 원래 쓰기가 직렬이므로 이 검사는 교착이 아니라 무결성을 위한 것이다.
- BEFORE INSERT 트리거는 `INSERT ... ON CONFLICT DO UPDATE`에서도 충돌 확인과 고유 키 대기 전에 실행된다. 그래서 청크 적재기의 upsert는 판본 쓰기가 쥔 id에서 기다리지 않고 바로 거부된다. 축소 탐침이 이것을 확인했다(15절).
- 기존 데이터에 예약 접두사 id가 있으면 이 규칙이 그 행의 재적재를 막는다. 판본 쓰기를 켜기 전에 예약 접두사 id 수를 세어 0이 아니면 켜지 않는다. 세는 명령과 처리 절차는 #811 이관 점검에 넣는다.

### 9.4 실패와 재시도

| 실패 | 결과 | 복구 |
|---|---|---|
| 입력 검증 실패 | 트랜잭션 전 거부. 아무것도 쓰지 않음 | 입력 수정 |
| 임베딩 실패 | 트랜잭션 전 실패 | 같은 묶음 재시도 |
| 트랜잭션 안의 거부(중첩, 기대 상태, 소유, 보호 트리거) | 전체 되돌림 | 원인 처리 뒤 재시도 |
| 프로세스 중단, 전원 차단 | 확정 전이면 전체 사라짐(SQLite 저널, PostgreSQL) | 같은 묶음 재시도 |
| 확정 결과를 모르는 연결 끊김 | 확정되었거나 사라졌음 | 같은 묶음 재시도. 8.2절이 중복과 덮어쓰기를 막는다 |
| 확정 뒤 캐시 무효화 실패 | 데이터는 확정됨 | 다음 질의의 재구축 |

부분 확정이 없으므로 유효 기간 중복, 원문과 벡터의 다른 판본 조합, 등록되지 않은 개정본 행은 남지 않는다. 남는지 확인하는 검증 질의는 #807 모델 16.2절이다.

## 10. 증분 적재와 증분 마감

### 10.1 원칙

- W-05: 입력에 없다는 사실은 철회나 삭제가 아니다. 판본 이력은 `retract` 항목(닫기만 함)과 팩 삭제(지움)만 바꾼다.
- 판본 소유 행은 아래 다섯 가지다. 논리 대상 노드(`logical_targets`), 개정본 노드와 그 노드 문서, `content_sources`의 원문과 같은 id의 벡터, 개정본에서 나가는 엣지다. 논리 대상 사이의 구조 엣지와 논리 대상으로 들어오는 일반 엣지는 판본 소유가 아니다.
- 판본 소유 행을 지우는 실수는 DB가 거부한다(#807 모델 8.1절). 그러나 거부가 삭제 도중에 나면 마감 단위가 실패로 끝나고 소음이 생긴다. 그래서 마감은 판본 소유 행을 처음부터 후보에서 뺀다.

### 10.2 `live_pack_state`와 `incremental_finalize`

- `live_pack_state`는 같은 읽기에서 판본 소유 id 집합을 따로 낸다. 노드, 청크, 엣지, 벡터 id, 노드 문서 공간의 라이브 집합에서 그 id를 뺀다. 그래서 삭제 후보, 안전핀 0(입력 0건 대 라이브 존재), 안전핀 30%의 분자와 분모에 판본 소유 행이 들지 않는다. 예외는 논리 대상 노드다. 입력에 있는 논리 대상의 같음 판정을 `load_nodes_incremental`이 지금처럼 하도록 `nodes`와 노드 문서 공간에 남긴다. `incremental_finalize`는 진입에서 반환의 `version_owned` 집합을 라이브 집합에서 모두 뺀다. 결과는 같다.
- `incremental_finalize`의 현재 상태 재판정(`_finalize_protection`)에 사유 `version_owned`를 더한다. 재판정 시점에 판본 소유인 id는 doc 축, 두 벡터 삭제, 그래프 노드 삭제, 청크 원문 삭제에서 모두 빠진다. 스냅숏 뒤에 판본 쓰기가 기존 노드를 논리 대상으로 등록한 경우를 이 재판정이 잡는다.
- 고아 벡터 정리, 공유 슬롯 회수(`_finalize_shared_vector_ids`), 노드 문서의 이종 공간 정리(`_cleanup_stale_doc_spaces`), 구 타입 행 정리도 판본 소유 id를 건너뛴다.
- 마감 보고는 판본 소유로 건너뛴 수를 사유별로 센다. 이번 입력에 없는 판본의 목록은 보고만 하고 아무것도 하지 않는다. 적재기가 이번 실행에서 판본 쓰기 함수에 넘긴 판본 id(`version_input`)를 주면 팩의 판본 가운데 그 밖의 판본을 보고한다. 주지 않으면 노드 입력에 없는 논리 대상의 판본을 보고한다.
- 안전핀 0(입력 0건 대 라이브 존재)의 입력 쪽 집합도 판본 소유 id를 뺀 집합이다. 그래서 입력에 논리 대상만 남아도 일반 노드 입력 0건을 잡는다. 마감은 진입에서 스냅숏의 소유 집합에 지금 소유 집합을 더한다. 스냅숏 뒤 판본 쓰기가 등록한 논리 대상도 안전핀 입력과 라이브 집합에서 빠진다. 누락 보고도 보고 시점의 팩 전체 논리 대상과 판본으로 계산한다.

### 10.3 증분 적재

- `load_nodes_incremental`의 같음 판정은 판본을 모른다. 입력에 논리 대상 노드가 있으면 지금처럼 그 노드의 판본과 무관한 속성을 비교하고 쓴다. 입력에 예약 id가 있으면 쓰기 전에 거부하고 `reason=reserved_id`로 센다. 이 거부는 DB 트리거가 하기 전에 적재기가 먼저 한다.
- `load_chunks_incremental`의 청크 id가 예약 id이면 같은 방식으로 건너뛴다. `rewrite_source_metadata`와 `_vec_meta_update`는 판본 소유 id를 건너뛴다. `vec0`에서는 이 건너뛰기가 유일한 보호다(#807 모델 8.1절).
- 판본 입력은 같은 팩 적재 실행에서 노드, 엣지, 청크 적재 뒤, 마감 전에 판본 쓰기 함수로 쓴다. 판본 입력의 증분 판정은 8.2절의 `state_digest` 비교다. 판본 입력 파일이 없는 팩의 적재는 지금과 같다.
- 저장소 밖 증분 적재 호출자도 같은 함수를 부르므로 같은 보호를 받는다. 전량 교체 방식이 세션 사건을 지우는 일은 W-05와 10.2절로 막힌다. 그 호출자가 세션 기록을 판본으로 옮기는 일정은 그 저장소의 일이다.

### 10.4 운영 도구

- 벡터 쓰기 경로 목록 시험(#807 모델 8.1절): SQLite `vec0`에는 트리거가 없으므로 이 시험이 보호의 일부다. 지금 `tests/test_write_sink_inventory.py`는 속성 호출(`obj.method()`)만 모으고 (모듈, 함수) 단위로 허용한다. 그래서 아래 형태를 놓친다.
  - 일반 함수 호출: `load.py`의 `_vec_meta_update` 호출.
  - 간접 호출: `getattr`로 얻은 메타데이터 재작성 함수 호출.
  - 벡터 표에 대한 직접 SQL: `scripts/backfill_space.py`의 갱신, `opencrab/pack/move.py`의 벡터 삭제와 재삽입.
  - 컬렉션 초기화와 직접 삽입: `scripts/migrate_chroma_to_sqlite_vec.py`, 벡터 저장소의 `upsert_precomputed`, `import_vectors` 같은 일괄 경로.
- 벡터 저장소 자신도 표 이름을 f-string으로 만든다(`sqlite_vec_store.py`와 `pg_vector_store.py`의 `f"INSERT INTO {self._table} ..."`, `f"DELETE FROM {self._table} ..."` 형태). 그래서 표 이름 리터럴로 SQL을 고르면 이 위치를 놓친다.
- 그래서 벡터 축 시험은 세 가지를 함께 모은다.
  - 벡터 저장소 클래스의 쓰기와 삭제 메서드 호출(속성, 이름, `getattr` 결과).
  - 쓰기 SQL 실행 전부. 수집 범위는 벡터 모듈(`opencrab/stores/`의 벡터 저장소 파일과, 수집하는 어느 모듈이든 벡터 표지를 가진 모듈) 안의 모든 `execute`와 `executemany` 호출, 그리고 어느 모듈이든 벡터 연결 핸들(벡터 저장소의 연결이나 `_conn` 속성에서 얻은 객체와, 그 객체를 대입이나 `with`로 받은 이름)에서 부르는 `execute`와 `executemany`다. 벡터 표 이름은 설정 값이므로 표지에는 `vec0` 같은 구현 표지와 함께 벡터 표 설정 키와 기본 이름을 넣는다. 표지는 모듈을 고르는 데만 쓴다. 인자가 문자열 리터럴, f-string(`JoinedStr`), `text(...)` 감싸기, 이름 변수이면 그 문자열 조각을 모은다. 읽기로 보는 것은 주석을 뺀 첫 키워드가 `SELECT`이고 문장 어디에도 쓰기 키워드(`INSERT`, `UPDATE`, `DELETE`, `REPLACE`, `UPSERT`, `MERGE`, `DROP`, `CREATE`, `ALTER`, `TRUNCATE`)가 없는 문장뿐이다. 그 밖의 문장은 모두 쓰기로 보고 분류를 요구한다. `WITH ... UPDATE`, `WITH ... DELETE` 같은 `WITH` 문, `PRAGMA`, 문자열을 정적으로 풀 수 없는 호출도 쓰기다. 저장소에 이미 `WITH ... UPDATE` 형태의 벡터 표 갱신 스크립트가 있다. 표 이름 일치는 쓰지 않는다. 잘못 쓰기로 분류된 읽기는 "판본 행에 닿지 않음(이유)"으로 분류하면 된다.
  - 벡터 메타데이터를 직접 바꾸는 함수.
- 각 위치는 "판본 소유 id 검사를 거침" 또는 "판본 행에 닿지 않음(이유)"으로 분류한다. 가능한 직접 SQL 경로는 판본 소유 id 검사를 가진 벡터 저장소 함수로 모은다.
- 이 시험은 여섯 변이에서 실패해야 한다. 이미 허용된 함수 안에 검사 없는 직접 벡터 갱신을 더한 변이, 새 모듈에 벡터 표 직접 SQL을 더한 변이, 벡터 저장소에 f-string 동적 표 이름의 `DELETE`를 더한 변이, 벡터 연결 핸들로 임베딩 열을 바꾸는 `UPDATE`를 다른 모듈에 더한 변이, 임베딩만 바꾸는 `WITH ... UPDATE`를 더한 변이, `WITH ... DELETE`를 더한 변이다. 임베딩만 바꾸는 갱신은 #807 모델 16.2절의 문서와 원문 불일치 질의가 세지 못하므로 이 시험이 유일한 보호다. 문서를 바꾸는 경로가 정적 수집을 빠져나가면 #807 모델 16.2절의 검증 질의(벡터 문서와 원문 본문의 불일치)가 사후에 센다.
- 스키마 판정: 새 보호 트리거와 예약 id 트리거를 기대 목록에 넣는 곳은 `_require_unshadowed_storage`만이 아니다. `local_graph_store.py`와 `pg_graph_store.py`의 그래프 스키마 판정도 지금은 그래프 표의 트리거를 보면 배치를 `partial`로 분류한다. 두 판정에 같은 기대 목록을 넣는다. U1은 SQLite 판정만 바꾼다. `pg_graph_store.py`의 기대 목록은 PostgreSQL 트리거를 설치하는 U5(S-13 해제)에서 넣는다. 회귀 시험은 새 트리거가 있는 정상 배치의 쓰기 재개와 목록에 없는 트리거의 거부를 함께 고정한다.
- 같은 방식으로 원문, 그래프, 노드 문서의 삭제와 메타데이터 재작성 호출도 분류한다. 이 표들은 DB 트리거가 막으므로 이 분류는 거부 소음을 줄이는 용도다.
- 백필과 메타데이터 재작성(`packs backfill-pack-id`, `scripts/backfill_*`, `migrate_pack_ownership`)은 판본 소유 id를 건너뛰고 수를 보고한다. 보호 행의 `pack_id` 밖 키 변경은 트리거가 거부하기 때문이다.
- 정리와 복구 도구(`cleanup_*`, `repair_*`, `recover_*`, `source-fts-orphans`)는 판본 소유 행을 지우지 않는다. 사건 기록의 잡음을 치우려면 `retract`를 쓴다. 이력은 남는다.
- 색인 재구축(`reindex-bm25`, `bm25-index backfill`, `drop`)은 파생 색인이므로 보호 원천에서 다시 만든다(#807 모델 8.1절).
- 판본 표를 모르는 이관과 병합 도구(`merge_sqlite_stores`, `migrate_sqlite_to_pg`, `migrate_graph_identity`, `migrate_to_local`)는 판본 표가 있는 저장소에서 시작 전에 거부한다(`version_migration_unsupported`). 판본 표를 옮기는 방법은 #811이 정한다. 지금 이 네 도구는 단일 SQLite 파일을 열기 전에 거부한다(`reject_single_root`, `reject_unmanaged_single_file`, 병합 원본의 단일 스키마 거부, 공유 연결 없는 그래프 저장소의 비가용). 판본 표는 단일 SQLite에만 생기므로(S-09) 판본 표가 있는 저장소에는 닿지 않는다. 단일 SQLite를 받는 이관 도구를 더할 때 `version_migration_unsupported` 검사를 함께 넣는다.

## 11. 팩 삭제, 이동, fork

### 11.1 팩 삭제

- 팩 삭제는 그 팩의 판본 이력까지 지운다(#807 모델 10.3절). 단일 파일의 원자 경로와 저널 경로는 모두 `_apply_single_file_delete`의 한 트랜잭션에서 판본 표를 먼저 지운다. 순서는 `state_evidence`, `version_states`, `content_sources`, `content_revisions`, `versions`, `result_units`, `logical_targets`이고 그 뒤 기존 삭제다.
- 판본 표의 삭제 허용 조건은 같은 팩의 진행 중 삭제 작업이다. SQLite는 `pack_delete_operations`의 `pending` 행, PostgreSQL은 12절의 삭제 표식이다. 판본 쓰기를 켠 PostgreSQL 저장소의 모든 팩 삭제 경로는 12절이 정한다.
- `record_tx`와 `record_clock`은 지우지 않는다. 다른 팩의 기록과 순번은 그대로다.
- 분리 저장소 배치에는 판본 행이 없다(S-09). 그 경로는 바뀌지 않는다.

### 11.2 이동(S-12 이동 해제)

#807 모델 10.2절의 해제 뒤 규칙을 아래로 구현한다.

- 선택: 사용자가 고른 id와 조건에서 논리 대상을 찾는다. 논리 대상 하나는 그 판본, 개정본, 원문, 벡터, 개정본 노드 문서, 개정본에서 나가는 엣지를 모두 데려온다. 근거 닫힘(`version_move_evidence_crossing`)을 과거 상태까지 양방향으로 계산해 닫힌 묶음을 만든다. 개정본 노드(`vrev:`)를 직접 고르거나, 조건이 개정본 노드를 고르고 그 논리 대상은 고르지 않으면 거부한다(`version_move_partial_selection`). 사건 논리 대상(`evt:`)은 논리 대상이므로 고를 수 있다.
- 배치: 닫힌 묶음 하나는 배치 하나의 트랜잭션에 통째로 든다. 묶음을 배치 사이에서 나누지 않는다. 묶음이 배치 크기를 넘으면 그 묶음만으로 배치를 만든다. 원장은 묶음 단위로 진행을 적는다. 재개와 역방향 이동도 같은 단위다.
- 순서: 배치 트랜잭션 안에서 `logical_targets.pack_id`를 먼저 바꾼다. `ON UPDATE CASCADE`가 `versions.pack_id`를 따라 바꾼다. 그다음 기존 이동 경로가 논리 대상 노드, 개정본 노드, 노드 문서, 원문, 엣지의 `pack_id`를 바꾼다. 이 표들은 제자리 `UPDATE`이므로 예약 id의 INSERT 검사(9.3절)에 걸리지 않고, 8.1절 트리거는 판본 팩으로의 변경만 받는다. 벡터는 다르다. 지금 이동은 `vec0`의 partition key인 `pack_id`를 바꾸려고 벡터 행을 지우고 다시 넣는다. 판본 소유 벡터의 삭제와 예약 id 삽입은 벡터 쓰기 함수가 거부하므로, 이동은 전용 벡터 함수(가칭 `move_protected_vectors`)를 쓴다. 이 함수는 같은 트랜잭션에서 각 id의 판본 팩이 이미 대상 팩인지 확인하고, 같은 임베딩과 문서로 대상 팩 partition에 다시 넣는다. 다른 값의 재삽입은 거부한다.
- `_retag`: 판본 구성 행에는 `source` 키가 없으므로(W-12) `_retag`가 바꾸는 키는 `pack_id`뿐이다. 판본 구성 행에 `source` 키가 있으면 그것은 무결성 위반이다. 보호 트리거가 그 변경을 거부하고 배치가 되돌아간다.
- 확정 직전 검증(#807 N3): 배치가 옮긴 논리 대상마다 아래 불일치를 센다. 하나라도 0이 아니면 배치를 되돌리고 `version_move_pack_mismatch`로 멈춘다.
  - 논리 대상 노드와 `logical_targets`의 `pack_id`.
  - `versions.pack_id`와 `logical_targets.pack_id`.
  - 개정본 노드, 노드 문서, `content_sources`의 원문, 같은 id 벡터의 `pack_id`와 판본 팩.
  - 개정본에서 나가는 엣지의 `pack_id`와 도착 노드의 팩.
  - `state_evidence`의 근거 원문 판본 팩과 상태의 판본 팩.
- 이 검증이 필요한 이유는 S-15의 팩 일치 트리거가 구성 행이 바뀔 때만 돈다는 점이다. `logical_targets`만 바꾸고 확정하는 경로를 트리거가 잡지 못한다.
- CASCADE 허용 목록: `_require_unshadowed_storage`는 보호 표를 가리키는 CASCADE 동작을 거부한다. 허용 목록에 정확히 하나를 넣는다. 자식 표 `versions`, 열 `(logical_id, pack_id)`, 부모 `logical_targets(logical_id, pack_id)`, `ON UPDATE CASCADE`, `ON DELETE NO ACTION`이다. 표, 열, 부모, 두 동작이 모두 같을 때만 통과한다. 다른 CASCADE는 지금처럼 거부한다.
- 이동 보고는 옮긴 논리 대상 수와 함께, 이동 전에 받은 원문 locator가 `source_not_found`가 된다는 사실을 적는다(#807 모델 10.2절).
- fork 계보(#870): 이동 뒤 도착 팩에 논리 대상 E와 `forked_from_id = E`인 논리 대상이 함께 있게 되면 거부한다(`version_move_fork_lineage_conflict`). 원본을 사본이 있는 팩으로, 사본을 원본이 있는 팩으로, 원본과 사본을 함께 옮기는 세 경우다. 이 상태에서는 11.3절의 재입력 거부가 원본 대상의 새 기록을 막는다. 판정은 옮길 논리 대상이 낀 쌍만 본다. 도착 팩에 이미 있는 무관한 위반은 검증 질의가 센다. 그래서 그 팩에서 사본을 꺼내는 복구 이동은 받는다. 같은 원자료의 사본 둘은 id가 서로 달라 재입력 거부와 겹치지 않으므로 받는다. 시작 전 검사와 배치 검사가 같은 판정을 한다. 배치 검사의 도착 팩은 역방향을 반영한 실제 도착 팩이다.

### 11.3 fork(S-12 fork 해제)

- 단일 SQLite fork는 #844 전까지 판본과 무관하게 거부했다. #844가 그 제한을 풀고 이 절의 판본 인식 복사를 함께 열었다. 판본 유무 검사와 원본 수집은 같은 읽기 트랜잭션에서 한다(#807 모델 10.2절).
- 기존 fork의 작업 모델을 그대로 쓴다. fork 호출 하나는 새 `creating` 대상 팩 하나와 호출마다 새로 뽑는 salt 하나를 쓴다. 호출은 멱등이 아니다. 실패한 fork는 기존 동작대로 처리한다. 지금 `fork.py`의 실패 처리(`_demote`)는 대상 팩을 `partial`로 낮추고 이미 쓴 행을 남긴다. 예약만 하고 쓰기 전에 실패한 경우만 `_compensate_reservation`이 예약을 지운다. 이 설계는 이 격리를 그대로 쓴다. `partial` 팩은 읽기 범위에 없으므로 남은 판본 행이 질의에 보이지 않는다. 운영자는 명시적 `delete_pack`으로 그 팩을 지운다. 그 삭제는 11.1절대로 판본 행까지 지운다. 자동 정리를 더하지 않는다. 재시도는 새 대상 팩과 새 salt의 새 fork다. 그래서 같은 대상 팩에 이어 쓰는 재개 경로를 만들지 않는다.
- 원본 수집은 읽기 스냅숏 하나에서 한다. 그 스냅숏의 순번 경계 B와 `epoch`를 fork 시작에서 고정한다. 판본 유무 검사와 수집이 같은 스냅숏이므로 그 사이에 등록된 판본은 이번 fork에 들지 않는다. fork는 B의 현재 상태만 복사한다. 철회되어 현재 상태가 없는 판본, 과거 상태, 과거 개정본은 복사하지 않는다.
- 대상 팩 쓰기는 판본 쓰기 함수를 쓰되 인가는 기존 `write_gate.authorize_fork_copy`(`creating` 팩 허용)를 쓴다. 일반 `authorize`는 `creating` 팩을 받지 않기 때문이다.
- 쓰기 전에 대응표 전체를 만들고 모든 참조(개정본 엣지의 도착, `state_evidence`, `predecessor_version_id`, 청크 메타데이터의 `content_id`)가 대응표 안에서 풀리는지 검증한다. 하나라도 풀리지 않으면 아무것도 쓰지 않고 거부한다(`version_fork_unresolved_reference`). 그 뒤 논리 대상의 근거 닫힘 단위로 나눈 여러 판본 쓰기 묶음으로 쓴다. 근거가 묶음 사이를 넘지 않는다. 대상 팩은 `ready`가 되기 전까지 읽기 범위에 없으므로 묶음 사이의 중간 상태가 보이지 않는다.
- 새 기록의 순번, 기록 시각, 기록자는 fork 쓰기 트랜잭션의 것이고(T-02) 7절과 9절의 규칙을 그대로 받는다. 새 상태의 `attrs.forked_from`에 원본 `version_id`, `recorded_from_seq`, `epoch`, B를 남긴다.
- 대응표: 논리 대상 id를 기존 `fork_remap` 규칙(같은 salt)으로 바꾸고, 판본 키와 판본 id, 개정본 id, 원문 id를 다시 계산한다. 위 참조들을 같은 표로 바꾼다.
- 사건 논리 대상의 `evt:` id도 다른 논리 대상처럼 `fork_remap`의 접미사 규칙으로 바꾼다. 사건 키에서 다시 계산하지 않는다. fork는 복사한 모든 논리 대상의 `logical_targets.forked_from_id`에 최초 원자료 논리 대상 id를 적는다. 복사 원본의 `forked_from_id`가 있으면(원본도 fork 사본이면) 그 값을 물려받고, 없으면 복사 원본의 id를 적는다. 그래서 A의 E를 F로, F를 G로 거듭 fork해도 G 사본의 값은 E다. 직접 부모는 위 상태의 `attrs.forked_from`(직접 부모 판본의 `version_id`와 순번)에 따로 남는다. 이 열은 색인을 두고 쓴 뒤 바꾸지 않는다.
- fork로 복사한 대상의 원자료 재입력은 원본의 존재와 무관하게 거부한다(`fork_copy_reingest_forbidden`). 사건이 주된 경우다. 판본 쓰기가 새 논리 대상을 만들 때 같은 검사를 하므로 클라이언트가 원본 `logical_id`를 다시 보낸 유효 축 대상도 같다. 사건이면 판본 쓰기는 `source_key`와 `event_key`로 `evt:` id E를 계산한 뒤, E를 소유한 논리 대상이 있는지와 별도로 쓰기 대상 팩 안에 `forked_from_id = E`인 논리 대상이 있는지 본다. 있으면 거부한다. 이 검사는 소유 검사보다 먼저 한다. 그래서 원본 팩과 중간 fork 팩이 살아 있든 지워졌든 같은 오류가 나온다. 원본 팩 자신의 재적재는 그 팩에 사본이 없으므로 이 검사에 걸리지 않는다. 그래서 fork 팩 안에 E와 E의 fork 사본이 함께 생기는 일이 없다. 이동도 같은 상태를 만들지 않는다(11.2절의 fork 계보 거부). 이 검사는 같은 트랜잭션에서 E의 잠금(9.2절) 뒤에 한다. fork 사본의 사건은 fork 시점 B의 사본으로 남는다. 같은 원자료를 다시 받아야 하면 원본 팩이나 그 사본이 없는 다른 팩에 적재한다. 이 선택은 단순성을 위한 것이다. 사본 사건을 원자료와 다시 잇는 정정 경로는 필요가 생기면 후속 이슈로 정한다. 같은 원자료 사건을 두 팩이 각자 소유하는 일은 #807 모델 10.1절의 범위 밖(팩 사이 같은 실제 대상)이다.

## 12. PostgreSQL 팩 세대와 삭제 표식(S-13 해제)

- `packs`에 `incarnation BIGINT NOT NULL`을 더한다. 값은 서버 시퀀스(`pack_incarnation_seq`)가 등록 INSERT마다 새로 발급한다. 기본값 상수를 쓰지 않는다. 기본값 상수면 지금의 등록 INSERT가 세대를 적지 않으므로 같은 이름으로 다시 만든 팩이 옛 팩과 같은 세대를 갖는다. 시퀀스 값은 팩을 지워도 다시 쓰이지 않는다. 단일 파일의 `packs.incarnation`과 같은 뜻이다. 기존 행의 값은 이관(#811)이 발급한다.
- 판본 쓰기는 시작에서 읽은 세대를 기억하고, 트랜잭션 안에서 `packs` 행을 `FOR SHARE`로 읽어 같은 세대인지와 삭제 진행 여부를 확인한다(#807 모델 7.2절 2번). 다르면 팩 없음으로 끝난다. 그래서 삭제 전에 시작해 기다리던 쓰기가 삭제 뒤 같은 이름으로 다시 만든 팩에 쓰지 않는다.
- 지금 PostgreSQL `delete_pack`은 활성 공유 작업 단위 안의 실행을 거부하고 축별로 지우며 진행을 저널에 남긴다(완료한 호출은 반환 전에 저널을 지운다, #682). 그래서 판본 쓰기를 켠 PostgreSQL 저장소에서는 판본 행 유무와 무관하게 모든 팩 삭제를 별도 분기로 한다. 판본 행 유무로 경로를 고르면 판본 0건의 팩을 옛 경로로 지우는 동안 첫 판본 등록이 끼어들 수 있기 때문이다. 공통 작업 단위 하나 안에서 `packs` 행을 `FOR UPDATE`로 잡고, `pack_version_delete_marks(pack_id, xact_id)`에 `pg_current_xact_id()`로 표식 행을 넣고, 판본 표를 지우고, 기존 삭제 본문(원문, 벡터, 노드 문서, 그래프)을 같은 연결로 실행하고, 등록부 행과 표식 행을 지운 뒤 확정한다. 중간 실패는 전체 되돌림이다. 판본 쓰기의 `FOR SHARE`(위 항목)와 삭제의 `FOR UPDATE`가 같은 `packs` 행에서 만나므로 둘은 직렬화된다. 삭제가 먼저면 쓰기는 행이 없거나 세대가 달라 팩 없음으로 끝난다. 쓰기가 먼저면 삭제는 그 확정을 기다린 뒤 새 판본 행까지 지운다. 판본 쓰기를 켜지 않은 저장소는 지금 경로 그대로다. 판본 쓰기를 켜는 것은 저장소 단위 설정이고 켜는 절차는 #811이다.
- 한 트랜잭션으로 지우므로 큰 팩의 삭제가 오래 잠금을 쥔다. U5에서 실제 규모의 시간을 잰다.
- 판본 표의 삭제 트리거는 같은 `pack_id`와 현재 트랜잭션 id의 표식 행이 있을 때만 삭제를 받는다. 트랜잭션 id는 다시 쓰이지 않으므로 지우지 못한 표식 행이 남아도 다른 트랜잭션에 쓰이지 않는다.
- S-13 해제의 나머지 조건(PostgreSQL 벡터 표 보호 트리거, 옛 fork 진입 차단)은 #807 모델 17절 그대로다.

## 13. 시험 방법과 받아들임 기준

### 13.1 구현 이슈의 시험 사례

모든 사례는 실제 저장소 클래스 위에서 판본 쓰기 함수를 부른다. 합성 자료만 쓴다. 기대값은 위치와 상태로 적는다. 각 사례 뒤에 #807 모델 16.2절의 검증 질의 전부가 0인지 확인한다.

| 번호 | 사례 | 기대 |
|---|---|---|
| W-T01 | 판본 A 기록, 판본 B 기록, B 묶음 재시도, A 묶음 재시도 | A와 B가 현재 상태로 하나씩 있다. 재시도 둘은 `unchanged`이고 순번을 쓰지 않는다 |
| W-T02 | (가) B만 담은 묶음이 확정된 뒤 응답을 잃은 상황에서 재시도. (나) A와 B를 담은 묶음에서 B 항목이 거부됨 | (가) B가 하나다. 판본, 개정본, 원문, 벡터의 중복이 없다. (나) A도 쓰이지 않는다. 시계와 `record_tx`가 바뀌지 않는다 |
| W-T03 | E-03: A와 B를 한 묶음으로 정정(`expected` 포함) | E-03 표의 네 조회 결과(#809 전에는 저장 행으로 대조). 정정 전 상태의 `recorded_to_seq`가 정정 순번 |
| W-T04 | E-02: 유효 시작이 기록 시각보다 이른 첫 기록 | 소급 기록은 `recorded`이고 정정 항목이 아니다. W-T03과 저장 동작이 다르다 |
| W-T05 | 같은 digest의 재도착. `expected: "absent"`로 확정된 첫 기록의 응답을 잃고 재시도, `expected` 없는 같은 내용 재시도, 정정 뒤 정정 내용과 같은 옛 순번 요청 | 모두 `unchanged`. 쓰기가 없고 `record_tx`가 늘지 않는다 |
| W-T05a | 다른 digest의 재도착. 정정 뒤 옛 첫 기록 요청(`expected` 없음과 `"absent"`), 옛 정정 요청 | `version_precondition_required`, `version_state_conflict`, `version_state_conflict`. 현재 상태가 바뀌지 않는다 |
| W-T05b | 철회 확정 뒤 응답을 잃고 같은 `retract` 재시도, 철회 뒤 옛 첫 기록 요청, 철회 순번을 적은 명시적 복구, 옛 원자료 빌드의 전량 적재 재실행 | `unchanged`, `version_precondition_required`, `recorded`, 적재기의 빌드 거부. 복구 전에는 철회 상태가 유지된다. 적재기의 빌드 거부 가지는 U2에서 시험한다(18절) |
| W-T05e | 복원으로 `epoch`가 바뀐 뒤 옛 `epoch`의 `recorded_from_seq`와 `retracted_seq`에 현재와 같은 digest를 적은 `record`. 그 항목과 미등록 판본의 `record`를 함께 넣은 묶음 | 두 항목 모두 `version_state_conflict`. 혼합 묶음은 전체가 되돌아가 미등록 판본도 기록되지 않고 `record_tx`가 늘지 않는다 |
| W-T05f | 같은 판본 키의 항목 둘을 넣은 묶음. 기록과 철회, 서로 다른 정정 둘, 같은 기록 둘. 각각 두 순서로, `dry_run`과 실제 쓰기 모두 | 모두 `version_duplicate_in_batch`. 순서와 무관하다. 순번과 저장 행이 바뀌지 않는다 |
| W-T05d | `retract` 조합 전부(8.2절 둘째 표). 미등록 대상의 `retract`, 철회 상태에 `retracted_seq`나 `"absent"`를 적은 `retract`, 정정으로 닫힌 옛 순번의 `retract`, 다른 `epoch` | `version_precondition_required`나 `version_state_conflict`. 표의 각 칸과 같다. 쓰기가 없다 |
| W-T05c | `expected` 안의 `epoch`와 `recorded_from_seq`로 하는 정상 정정, `expected` 밖의 `epoch`, `expected` 안의 `recorded_to_seq` | 정상 정정은 `corrected`. 나머지 둘은 `recorded_time_not_client_settable` |
| W-T06 | 두 작성자가 같은 판본을 다른 내용으로 동시에 정정 | 하나만 `corrected`, 다른 하나는 `version_state_conflict` |
| W-T06b | 두 작성자가 같은 판본을 같은 내용으로 동시에 정정 | 하나는 `corrected`, 다른 하나는 `unchanged`. 상태는 하나만 늘어난다 |
| W-T07 | E-12: 사건 e1, e2 기록, 늦게 온 e0, e1 본문 정정, 새 사건 e3 | 네 사건 논리 대상이 있다. e1에 상태 둘, 개정본 둘. 다른 사건은 바뀌지 않는다 |
| W-T07b | 사건 시각 정정(e2의 사건 시각을 e0 앞으로), 사건 항목에 `parallel_key`나 `version_key`를 적음 | 정정 전 순번 경계의 상태는 옛 사건 시각, 정정 뒤 경계의 상태는 새 사건 시각을 가진다. `first_recorded_seq`는 그대로다. 둘째 항목은 `event_version_fields_forbidden` |
| W-T08 | 같은 세션의 사건 입력을 일부만 담은 증분 적재와 마감 | 입력에 없는 사건의 모든 행이 남는다. 마감 보고에 `version_owned` 수가 있다 |
| W-T09 | 판본 데이터가 있는 팩에서 판본 입력 일부를 뺀 전량 재적재와 마감, `--force-delete` 포함 | 판본 소유 행이 모두 남는다. 안전핀 비율에 판본 소유 행이 들지 않는다 |
| W-T10 | 마감 스냅숏 뒤에 일반 노드를 논리 대상으로 등록 | 재판정이 `version_owned`로 보호한다. DB 거부 오류가 나지 않는다 |
| W-T11 | 판본 쓰기 트랜잭션 중간 실패(중첩 거부, 보호 트리거 거부, 임베딩 실패, 프로세스 중단) | 묶음의 행이 하나도 남지 않는다. 시계 행과 `record_tx`가 바뀌지 않는다 |
| W-T11b | SQLite 원문 FTS 쓰기 실패와 노드 BM25 재색인 실패를 각각 주입 | 묶음 전체가 되돌아간다. 원천 행, FTS 항목, BM25 문서 행, 대기 키, 시계, `record_tx`에 남은 것이 없다. 성공한 묶음 뒤에는 개정본의 원문 FTS 검색과 노드 BM25 검색이 모두 그 개정본을 찾고 대기 키가 없다 |
| W-T12 | 같은 중첩 금지 단위의 확정 중첩 항목 | `version_period_overlap`. 다른 출처와 다른 병행 키는 받는다(E-08, E-10b) |
| W-T13 | 시간 값 문법과 오류 표 전부(7.3절, 7.4절, E-09의 적재 행). 일광 절약 시간대 선언에서 겹친 현지 시각, 건너뛴 현지 시각, 같은 날의 보통 시각, 같은 겹친 시각에 오프셋을 적은 값 | 각 오류 이름. 겹친 시각은 `time_zone_ambiguous`, 건너뛴 시각은 `time_nonexistent`, 보통 시각과 오프셋 값은 받는다. 물려받은 값의 `attrs`에 IANA 이름이 있다. 포함 종료 `2026-06-30`은 저장 종료 `2026-07-01`과 원래 표기 보존 |
| W-T14 | 원자료 날짜만 있는 조문(공포일만 있음) | `valid_from`이 `unknown`이고 공포일은 `attrs`에만 있다 |
| W-T15 | 기록 시각, 순번, 기록자 키를 묶음, 항목, 내용 속성에 넣음 | `recorded_time_not_client_settable`. 아무것도 쓰지 않는다 |
| W-T16 | 예약 id를 기존 경로로 씀(MCP 노드, `pack_ingest`, 청크 적재, 엣지 출발) | 쓰기 전 거부. 우회한 직접 쓰기는 DB 트리거나 `vec0` 쓰기 함수가 거부 |
| W-T17 | 확정 뒤 개정본 노드, 원문, 벡터, 엣지를 기존 경로로 바꾸거나 지움 | #807 모델 11절의 거부. 바뀐 행이 없다 |
| W-T18 | 판본 구성 행의 메타데이터 | `source` 키가 없다. `_doc_owner_pred`와 해석기가 팩 소유로 읽는다 |
| W-T19 | 팩 삭제의 원자 경로와, 내부 함수 수준에서 저널 경로를 중간 중단 뒤 재개 | 판본 표와 구성 행이 모두 없다. `record_tx`는 남는다. 다른 팩의 판본은 그대로다 |
| W-T19b | 단일 SQLite 공개 `delete_pack`에 `resume=True`를 보냄 | 지금처럼 거부한다. 판본 행이 있어도 같고 판본 행이 바뀌지 않는다. 저널 재개는 W-T19의 내부 경로만 맡는다 |
| W-T20 | 쓰기 경로 목록 시험(10.4절) | 수집한 모든 위치가 분류되어 있다. 10.4절의 여섯 변이(허용 함수 안의 검사 없는 벡터 갱신, 새 모듈의 벡터 표 직접 SQL, 동적 표 이름 `DELETE`, 벡터 연결 핸들의 임베딩 `UPDATE`, 임베딩만 바꾸는 `WITH ... UPDATE`, `WITH ... DELETE`)에서 각각 실패한다. 쓰기 키워드가 없는 `SELECT`만 읽기로 분류된다 |
| W-T21 | 운영 도구(백필, 정리, 재구축) | 판본 소유 행을 건너뛰고 수를 보고한다. 이관 도구는 판본 표가 있으면 시작 전에 거부한다 |
| W-T22 | 법령 적재기. U1은 쓰기 계약 수준으로 시험한다(`basis_kind` 저장, 상태 digest 포함, 허용 값 밖 거부). 적재기 사례는 U2에서 시험한다(18절) | 조문 판본마다 `basis_kind`가 있다. 법 전체 시행일을 쓴 판본은 `law_default_checked`나 `law_default_unchecked`다(T-51) |

### 13.2 이동과 fork 해제 시험

| 번호 | 사례 | 기대 |
|---|---|---|
| W-M01 | 유효 축 논리 대상 하나와 근거 닫힘의 이동, 사건 논리 대상 하나의 이동 | 모든 구성 행의 `pack_id`가 대상 팩이다. 벡터의 임베딩과 문서가 이동 전과 같다. 확정 직전 불일치 0 |
| W-M02 | 개정본 노드만 고르거나 조건이 개정본만 고름 | `version_move_partial_selection` |
| W-M03 | 경계를 넘는 근거(과거 상태 포함, 양방향) | `version_move_evidence_crossing`. 함께 고르면 수용 |
| W-M04 | 이동 배치 사이에 판본 등록 | 다음 배치가 그 논리 대상을 닫힌 묶음으로 옮기거나 거부한다. 반쪽 이동이 없다 |
| W-M05 | 확정 직전 검증을 끈 변이(폐기 checkout)에서 `logical_targets`만 바꿈 | 변이에서는 불일치가 확정되고, 원 코드에서는 `version_move_pack_mismatch` |
| W-M06 | 재개와 역방향 이동 | 원래 팩으로 돌아간 뒤 검증 질의 0, 과거 시점 조회 결과가 이동 전과 같다 |
| W-M07 | CASCADE 허용 목록 | 정해진 외래 키는 통과. 같은 표에 다른 CASCADE를 더하거나 `ON DELETE`를 CASCADE로 바꾸면 쓰기 시작 거부 |
| W-M08 | 이동 뒤 옛 locator | `source_not_found`. 이동 보고에 무효화가 적혀 있다 |
| W-M09 | 원본을 사본 팩으로(명시 id, 조건 선택), 사본을 원본 팩으로, 재fork 계보, 계획 뒤 도착 팩에 들어온 사본(적용, 재개, 역방향), 기존 위반 팩의 쌍 이동과 무관 이동과 사본 꺼내기 | 쌍을 만드는 이동은 `version_move_fork_lineage_conflict`이고 구성 행이 그대로다. 사본이 없는 팩으로의 이동, 같은 원자료의 사본 둘, 무관 이동, 사본 꺼내기는 받는다 |
| W-F01 | fork | 새 팩에 B의 현재 상태만 있다. 새 순번이다. `attrs.forked_from`이 원본을 가리킨다 |
| W-F02 | fork 수집 스냅숏을 잡은 뒤 원본 팩에 판본 등록 | 새 팩에 그 판본이 없다. 원본 팩에는 있다 |
| W-F03 | 대응표에 없는 참조 | `version_fork_unresolved_reference`. 대상 팩에 아무것도 쓰지 않는다 |
| W-F04 | fork 뒤 원본 팩 삭제. 그 뒤 fork 팩에 같은 원자료 사건과 원본 `logical_id`의 유효 축 대상을 다시 입력. 재fork(A에서 F, F에서 G) 뒤 원본 살아 있음, 중간 팩 F 삭제, 원본 A 삭제 각각에서 G에 같은 원자료 사건 재입력. 대조군으로 원본 팩 자신의 재적재와, 사본이 없는 다른 팩의 같은 사건 적재(원본 삭제 뒤) | 새 팩의 검증 질의 0. 청크 메타데이터의 `content_id`가 새 팩 개정본을 가리킨다. 모든 재입력은 `fork_copy_reingest_forbidden`이고 fork 팩의 논리 대상 수가 그대로다. G 사본의 `forked_from_id`는 최초 id, G 상태의 `attrs.forked_from`은 F 사본의 판본을 가리킨다. 원본 팩 재적재는 `unchanged`, 다른 팩 적재는 `recorded` |
| W-F05 | 여러 묶음 가운데 하나에서 실패, 응답 유실 뒤 fork 재호출, 그 뒤 운영자의 명시적 `delete_pack` | 실패한 대상 팩은 `partial`이고 남은 판본 행이 질의 결과에 없다. 재호출은 새 대상 팩과 새 salt의 새 fork다. 명시적 삭제 뒤 그 팩의 판본 표와 구성 행이 모두 없다 |

### 13.3 PostgreSQL 해제 시험(S-13)

#807 모델 17절의 S-13 해제 시험에 아래를 더한다.

- 판본 쓰기와 청크 적재 upsert가 예약 id 둘을 서로 반대 순서로 쓰는 경쟁. 청크 적재는 기다리지 않고 거부되고, 판본 쓰기는 확정된다. 대조군은 예약 트리거가 없는 같은 표에서 두 쓰기가 서로를 기다리는 것이다(#807 N2).
- 판본 쓰기와 팩 삭제의 경쟁. 각 순서에서 결과가 9.2절 표와 같다.
- 판본 0건의 팩에서 시작하는 양방향 경쟁. 삭제가 먼저 `FOR UPDATE`를 잡으면 첫 판본 등록은 팩 없음으로 끝나고 판본 행이 남지 않는다. 첫 판본 등록이 먼저 `FOR SHARE`를 잡으면 삭제는 그 확정을 기다린 뒤 새 판본 행까지 지운다. 두 순서 모두 끝난 뒤 그 팩의 판본 표, 구성 행, 등록부 행이 없다. 판본 행이 없는 팩의 삭제도 단일 작업 단위 분기를 거친 것을 함께 확인한다.
- 판본 팩 삭제 도중 실패 주입. 판본 표, 구성 행, 등록부 행이 모두 그대로다.
- 삭제 전에 세대를 읽고 기다리던 판본 쓰기가, 삭제와 같은 이름의 팩 재생성 뒤에 팩 없음으로 끝난다. 재생성한 팩의 세대는 옛 값과 다르다.
- 지운 표식 행이 남은 상태에서 다른 트랜잭션의 판본 표 삭제 거부.

### 13.4 받아들임 기준

| #808 받아들임 기준 | 충족 위치 |
|---|---|
| A를 적재한 뒤 B를 적재하고 재시도해도 A가 남고 B가 중복되지 않는다 | 8.2절, 10절, W-T01, W-T02, W-T05, W-T05a, W-T05b, W-T05d, W-T05e, W-T05f, W-T08 |
| 시행일을 정정한 전후 인지 조회와 소급 적재를 구분한다 | 8.1절, W-T03, W-T04 |
| 증분 마감, 삭제, fork, 이동 각각이 판본 이력을 어떻게 다루는지 계약과 시험 사례를 제시한다 | 10절, 11절, W-T08~W-T10, W-T19, W-T19b, W-M01~W-M08, W-F01~W-F05 |
| 중간 실패나 동시 적재가 유효 기간 중복 또는 원문과 벡터의 다른 판본 조합을 남기지 않는다 | 9절, W-T06, W-T06b, W-T11, W-T11b, W-T12, 13.3절 |

구현 완료 기준은 위 사례 전부의 통과, 각 사례 뒤 검증 질의 0, 그리고 판본 데이터가 없는 팩의 기존 적재와 마감 시험의 회귀 0이다.

## 14. 오류와 응답

오류 응답은 기존 MCP 쓰기 도구의 모양을 따른다.

```json
{"error": "<오류 이름>", "item": 3, "version_id": "ver:...", "detail": "<안전한 설명>"}
```

- `item`은 묶음 안의 항목 번호다. 묶음 수준 오류는 `null`이다.
- `detail`은 기존 `safe_tool_error`처럼 저장소 내부 문장과 경로를 담지 않는다.
- 소유 오류는 기존 `pack_ingest`와 같은 문장과 계약을 쓴다(팩 없음과 남의 비공개 팩을 구분하지 않음).
- `version_state_conflict`는 지금 저장 상태(8.2절의 미등록, 현재, 철회와 그 값)를 함께 낸다.

성공 응답은 아래 모양이다.

```json
{"epoch": "...", "seq": 42, "recorded_at": "2026-...Z",
 "items": [{"item": 0, "version_id": "ver:...", "content_id": "vrev:...", "result": "recorded"}]}
```

모든 항목이 `unchanged`이면 `seq`와 `recorded_at`은 `null`이다.

오류 이름은 아래로 확정한다. #807 모델 11절의 이름은 그대로 쓴다.

| 오류 | 지점 |
|---|---|
| `recorded_time_not_client_settable`, `time_zone_required`, `invalid_time_zone`, `time_zone_ambiguous`, `time_nonexistent`, `invalid_time_value`, `invalid_period_reversed`, `invalid_period_empty`, `time_boundary_required`, `inclusive_end_requires_date`, `end_kind_requires_end`, `end_evidence_required`, `time_evidence_required` | 입력 검증(7절) |
| `event_key_required`, `event_version_fields_forbidden`, `version_key_required`, `axis_kind_conflict`, `logical_target_mismatch`, `result_unit_time_zone_conflict`, `version_identity_conflict` | 입력 검증과 등록(7.2절) |
| `invalid_request`, `version_identifier_too_long` | 묶음과 항목의 모양, 문법 검증, 식별자 길이(7.1절, 7.2절) |
| `version_reference_invalid` | 없는 선행 판본, 근거 원문이나 내용 참조, 원문 범위 밖 위치(7.6절, 7.7절) |
| `version_duplicate_in_batch`, `version_precondition_required`, `version_state_conflict` | 묶음 검사와 기대 상태(8.2절) |
| `version_period_overlap`, `version_digest_mismatch`, `version_content_immutable`, `version_history_immutable`, `version_owner_mismatch`, `version_edge_endpoint_mismatch` | 트랜잭션 안(#807 모델 11절) |
| `reserved_id` | 예약 id 쓰기(9.3절). `pack_ingest`의 partial 결과에서는 재시도 불가 거부 코드다(`docs/mcp-protocol-compat.md`의 retryable 표) |
| `version_write_unavailable` | 공유 작업 단위가 아님, 판본 쓰기가 꺼짐(S-10), PostgreSQL 해제 전(S-13) |
| `version_move_unsupported`, `version_move_partial_selection`, `version_move_evidence_crossing`, `version_move_pack_mismatch`, `version_move_fork_lineage_conflict` | 이동(11.2절) |
| `version_fork_unsupported`, `version_fork_unresolved_reference`, `fork_copy_reingest_forbidden` | fork(11.3절) |
| `version_migration_unsupported` | 판본 표를 모르는 이관 도구(10.4절) |

## 15. 축소 탐침

`scripts/probe_version_write_contract.py`는 W-07과 W-08의 판정을 대역 표에서 확인한다. 그리고 8.2절 상태 판정, 11.3절 fork 사본 재입력 거부, 7.3절 현지 일시 판정의 참조 구현을 반례와 정상 대조군으로 확인한다. 제품 저장소를 열지 않는다. SQLite 사례는 새 임시 디렉터리에서, PostgreSQL 사례는 `--pg-url`의 시험 데이터베이스에 새 스키마를 만들어 실행하고 지운다. 각 사례는 `ok` 또는 `MISMATCH`를 출력하고, `MISMATCH`가 하나라도 있으면 종료 코드가 1이다.

```bash
python3 scripts/probe_version_write_contract.py --sqlite-dir <존재하는 상위 디렉터리> \
  --pg-url <Makefile test-pg 타깃의 URL>
```

운영 장치에서는 `docs/gate-recipes.md`의 주소공간 상한 실행 형태로 감싼다.

사례:

- SQLite: 표식 없는 쓰기의 `vrev:`, `evt:` id 거부와 일반 id 수용, 예약 id upsert 거부, 표식이 열린 트랜잭션의 수용, `record_tx` 행 뒤의 거부, 확정 뒤 다음 쓰기의 거부, 표식이 열린 채 `record_tx` 없이 확정하는 트랜잭션의 거부와 그 뒤 표식 닫힘.
- PostgreSQL: 대조군으로 트리거 없는 표에서 예약 id 둘을 반대 순서로 쓰는 판본 쓰기와 upsert 적재가 각 방향으로 상대를 기다림. 두 대기를 한 연결씩 차례로 확인하므로 동시 교착 검출 자체를 재현한 것은 아니다. 동시 교착은 13.3절의 해제 시험이 확인한다. 트리거가 있는 표에서 표식을 연 판본 쓰기는 두 id를 쓰고, 다른 트랜잭션의 upsert는 새 예약 id와 판본 쓰기가 쥔 예약 id 모두에서 기다리지 않고 거부됨. 일반 id는 영향 없음. `record_tx` 행 뒤의 거부, 확정된 예약 id의 upsert 거부, 표식이 열린 채 확정하는 트랜잭션의 거부.
- 상태 판정(8.2절): 판정 순서와 두 표의 대표 칸을 순수 함수로 확인한다. 전체 칸의 시험은 W-T05 계열이 맡는다. 반례는 같은 digest와 `"absent"`의 재시도가 충돌이 되는 것, 미등록이나 철회 상태의 `retract`가 통과하는 것, 다른 `epoch`의 같은 digest가 `unchanged`가 되는 것, 같은 판본 키의 두 항목(기록과 철회, 다른 정정 둘, 같은 기록 둘)이 순서에 따라 다른 결과를 내는 것이다. 혼합 묶음은 하나라도 거부되면 전체가 되돌아가는지 본다. 정상 대조군은 첫 기록, 정정, 철회, 철회 재시도의 `unchanged`, 복구, 같은 `epoch` 옛 순번의 같은 digest 재시도, 판본 키가 다른 두 항목의 묶음이다.
- fork 사본 재입력(11.3절): 두 DB의 대역 `logical_targets` 표에서 원본 팩, fork 팩, `forked_from_id`를 만든다. 원본 삭제 전과 뒤에 fork 팩으로의 같은 사건 재입력이 거부되고 논리 대상 수가 그대로인지 본다. 재fork(F에서 G)의 사본이 최초 id를 물려받는지, 원본 생존, 중간 팩 삭제, 원본 삭제 각각에서 G의 재입력이 같은 오류로 거부되는지도 본다. 대조군은 원본 팩 자신의 재적재 수용, 사본이 없는 다른 팩의 새 사건 수용과 원본 삭제 뒤 같은 사건 수용이다.
- 현지 일시(7.3절): 서버 tzdata로 일광 절약 시간대의 겹친 시각과 건너뛴 시각이 각각 `time_zone_ambiguous`, `time_nonexistent`가 되고, 같은 날 보통 시각, 오프셋을 적은 값, 일광 절약이 없는 시간대의 값은 받는지 본다.

실행 결과는 이슈 코멘트에 둔다. 이 탐침은 판정식의 성질만 확인한다. 실제 트리거 문장, 실제 벡터 표, 실제 적재기 경쟁은 13.3절의 해제 시험이 확인한다.

## 16. #807 인계 대응표

| #807 모델 17절의 #808 항목 | 이 문서 |
|---|---|
| 판본 키와 `version_key` 수신 | 7.2절 |
| 출처 시간대 선언 | 7.1절 `sources`, 7.3절 |
| 포함 종료 변환 | 7.4절, W-T13 |
| 멱등 키 | 8절, W-04 |
| 증분 마감 후보에서 보호 행 빼기 | 10.2절, W-T08~W-T10 |
| `vec0` 보호 경로 목록 시험 | 10.4절, W-T20 |
| 판본 구성 행에 `source` 태그를 넣지 않는 쓰기 | 7.7절, W-12, W-T18 |
| 복수 id의 공통 잠금 순서(N2) | 9.3절 W-07, W-08, 13.3절, 15절 |
| 이동(확정 직전 팩 불일치 검증, CASCADE 허용 목록 포함, N3) | 11.2절, W-M01~W-M08 |
| fork | 11.3절, W-F01~W-F05 |
| PostgreSQL 팩 세대 열과 삭제 표식 | 12절 |
| 오류 응답 형태 | 14절 |

#807 모델에 더하는 것은 넷이다. `record_tx`의 `recorded_by`와 `channel` 열, `record_tx`의 순번 0 행, `record_clock.last_seq`의 지연 외래 키, `logical_targets.forked_from_id` 열(11.3절)이다. 넷 다 기존 판정식과 재현 보증을 바꾸지 않는다.

## 17. #809와의 경계

#809가 읽는 상태에 대해 이 쓰기 계약이 보증하는 성질이다.

- 판본마다 `B`에서 고른 상태는 하나 이하다. 철회는 현재 상태의 기록 기간을 철회 순번에서 닫는다. 그래서 철회 순번보다 작은 `B`(철회 전의 `known_at`)에서는 철회 전 상태가 열린 상태로 보이고, 철회 순번 이상의 `B`에서는 그 판본의 상태가 없다. 다른 판본도 없으면 결과 단위는 `not_recorded`다.
- 같은 중첩 금지 단위의 현재 상태끼리 확정 중첩이 없다.
- 기록 축 정렬 키인 `versions.first_recorded_seq`와 `logical_targets.first_recorded_seq`는 첫 기록 뒤 바뀌지 않는다. 정정은 이 값을 바꾸지 않는다(T-44).
- 사건 시각(`event_us`)과 유효 경계(`valid_from_us`, `core_from_us`)는 상태의 값이다. 정정하면 새 상태가 새 값을 가진다(E-03). 그래서 사건 시각이나 유효 시작 순서의 시계열은 해석한 순번 경계에서 고른 상태의 값으로 정렬한다. 같은 순번 경계면 순서가 같다.
- 한 트랜잭션의 변경은 같은 순번이다. 그래서 E-03의 정정은 어느 순번 경계에서도 반쯤 보이지 않는다.

## 18. 구현 단위

| 단위 | 내용 | 사용자 가치 | 받아들임 |
|---|---|---|---|
| U1 SQLite 판본 쓰기 기반 | #807 스키마와 트리거, W-07, W-08, 판본 쓰기 함수와 입력 검증, 기대 상태, `dry_run`, 색인 실패 전파, 증분 적재와 마감의 판본 소유 제외, 팩 삭제, 운영 도구 건너뛰기, 쓰기 경로 목록 시험, 그래프 스키마 판정의 기대 트리거 목록. 외부 입구는 열지 않는다(S-10) | 판본을 저장할 수 있고 기존 경로가 이력을 지우지 못한다 | W-T01~W-T22(가지 번호 포함), 기존 적재와 마감 회귀 0. W-T22는 쓰기 계약 수준(`basis_kind` 저장, 상태 digest 포함, 허용 값 밖 거부)으로 확인한다. W-T05b의 적재기 빌드 거부 가지는 U2에서 확인한다 |
| U2 입구 | MCP 도구, REST, CLI, by-pack 판본 입력 적재. #809와 #810 뒤에 연다 | 사용자가 판본과 사건을 적재한다 | U1 사례를 각 입구로 다시 실행. W-T22의 법령 적재기 사례와 W-T05b의 옛 빌드 재실행 적재기 거부 |
| U3 이동 해제 | 11.2절 | 판본 팩의 이동 | W-M01~W-M08 |
| U4 fork 해제 | 11.3절. 단일 파일 fork 지원과 함께 연다(#844) | 판본 팩의 fork | W-F01~W-F05 |
| U5 PostgreSQL 해제 | 12절과 #807 모델 17절 S-13 | PostgreSQL 판본 쓰기 | 13.3절과 S-13 해제 시험 |

U3과 U4는 U1 뒤 어느 순서로도 할 수 있다. U5는 U1 뒤이고 U4의 PostgreSQL fork 부분을 포함한다.

## 19. 범위 밖과 위험

- 제품 코드 구현, 라이브 데이터 쓰기, 기존 이력 복원. 각각 별도 이슈와 승인을 받는다.
- 기존 노드와 세션 기록을 판본으로 옮기는 이관, 예약 접두사 id 점검의 배치, 백업과 복원(#811).
- 결과 단위의 관할 시간대 변경 절차.
- 추출 결과를 근거와 함께 판본으로 만드는 적재기.
- 위험: 근거 닫힘이 큰 묶음(예: 많은 조문이 같은 부칙을 근거로 가리킴)은 이동 배치 하나가 커진다. U3에서 실제 규모의 묶음 크기와 시간을 잰다. 너무 크면 근거를 판본 데이터 밖으로 빼는 대안을 별도로 설계한다.
- 위험: `time_origin`은 입력자의 선언이다. 서버는 거짓 선언을 찾지 못한다. 이 설계가 막는 것은 추정 값을 보낼 형태와 경로다. 선언과 기록자는 `attrs`와 `record_tx`에 남아 감사할 수 있다.
- 위험: 예약 접두사는 기존 데이터와 겹칠 수 있다. 9.3절의 점검이 0일 때만 판본 쓰기를 켠다.
