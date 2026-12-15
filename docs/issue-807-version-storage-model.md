# #807 설계: 논리 대상과 판본 식별 및 이중 시간 저장 모델

대상 이슈는 #807이다. 우산 이슈 #805의 둘째 하위 설계다. 의미 계약은 [`docs/issue-806-time-semantics.md`](issue-806-time-semantics.md)(이하 #806 계약)이고, 이 문서는 그 규칙 번호(`T-`)와 예제 번호(`E-`)를 그대로 인용한다. 이 문서의 결정 번호는 `S-`다.

이 문서는 제품 코드를 바꾸지 않는다. 표와 열 이름은 구현 후보다. 구현 이슈가 이름을 바꿀 수 있으나 이 문서가 정한 식별, 불변 조건, 거부 지점은 바꾸지 않는다. 적재 API(#808), 조회 인자와 응답(#809), 검색 후보 단계(#810), 이관과 백업(#811)은 각 이슈가 정한다.

지원 백엔드는 단일 SQLite 파일(`STORAGE_MODE=local`과 단일 파일 배치)과 PostgreSQL(`STORAGE_MODE=pg`)이다. #773의 폐기 대상(Neo4j, Kuzu, Chroma, MongoDB)과 JSON 문서 저장소에는 이 모델을 넓히지 않는다.

## 1. 현행 저장 구조

아래는 이 문서를 쓴 시점의 `origin/main`에서 읽은 내용이다. 줄 번호는 바뀌므로 함수와 상수 이름으로 다시 찾는다.

| 위치 | 현행 동작 | 판본 모델에 주는 제약 |
|---|---|---|
| `opencrab/stores/_sql_graph_base.py`의 `GRAPH_STORE_SCHEMA` | `graph_nodes`의 기본 키는 `node_id` 하나다. 속성은 JSON 열 `properties` 하나다. `graph_edges`의 기본 키는 `(from_id, relation, to_id)`다. 시간 열이 없다 | 한 `node_id`에 행이 하나뿐이다. 판본마다 다른 내용을 같은 `node_id`에 둘 수 없다 |
| `opencrab/common/graph_identity.py`의 `prepare_node`, `canonical_node_digest` | 노드 digest는 `node_type`, `space_id`, `properties` 전체(`id` 포함)의 정규 JSON에서 계산한다. 영역 구분 문자열은 `opencrab.issue80.node.v1`이다. 엣지 digest도 같은 방식이다(`canonical_edge_digest`) | 시간 메타데이터를 `properties`에 넣으면 시간 정정마다 digest가 바뀐다. `upsert_node`가 다른 digest를 `NodeIdentityConflict`로 거부한다 |
| `opencrab/stores/_sql_doc_base.py`의 `_source_upsert_sql`, `_source_write_params` | `doc_sources`는 `source_id` 충돌 때 `text`, `metadata`, `ingested_at`을 덮어쓴다. `doc_source_integrity`가 본문 digest(`strict_utf8_digest`, UTF-8 바이트의 SHA-256)를 함께 쓴다 | 이전 본문과 이전 쓰기 시각이 남지 않는다 |
| `opencrab/pack/source_writer.py`의 `write_source`, `_source_node_props` | 원문 하나마다 `node_id = source_id`인 `TextUnit` 노드를 쓴다. 노드 속성에 `pack_id`와 `text`가 있다 | 원문 행과 그래프 노드가 같은 식별자를 쓴다 |
| `opencrab/pack/load.py`의 `load_chunks`, `opencrab/pack/normalize.py`의 `transform_chunk_meta` | 청크 id가 `doc_sources.source_id`이자 벡터 행의 `node_id`다. 메타데이터에 `pack_id`와 `document_id`가 있다. 단일 파일과 공통 PG 작업 단위에서는 벡터와 원문을 한 트랜잭션에 쓴다 | 청크 id가 판본을 구분하지 않으면 판본의 청크와 벡터가 섞인다 |
| `opencrab/stores/sqlite_vec_store.py`의 `_create_table_sql`, `opencrab/stores/pg_vector_store.py`의 표 생성문 | 벡터 행의 키는 `node_id`다. SQLite는 `pack_id`를 partition key로, PG는 일반 열로 둔다 | 벡터 행도 한 id에 하나다 |
| `opencrab/stores/_source_fts_sqlite.py`, `opencrab/stores/_node_bm25_sqlite.py`, `opencrab/stores/pg_doc_store.py` | 원문 FTS는 `source_id`로, 노드 BM25 색인은 `(space, node_id)`로 묶인다 | 파생 색인은 원천 행의 id를 그대로 따른다 |
| `opencrab/mcp/tools/query.py`의 `ontology_get_source_range`, `_valid_locator` | 원문 locator는 `{version, source_id, pack_id, source_digest}`다. 저장 본문의 digest가 다르면 `stale_source_locator`다 | 본문을 덮어쓰면 과거 응답의 근거를 다시 읽지 못한다 |
| `opencrab/pack/write_gate.py`의 `node_identity_conflict`, `opencrab/pack/ownership.py` | 노드 쓰기는 그래프, 노드 문서, 벡터, id 축의 네 자리가 다른 팩 소유인지 본다. 팩 등록부(`packs`)가 소유의 정본이다 | 논리 대상 id 하나는 팩 하나가 소유한다 |
| `opencrab/stores/_single_file.py`의 `validate_pack_writes`, `require_write_layout` | 단일 파일 쓰기는 팩 세대(`incarnation`)와 삭제 예약을 같은 트랜잭션에서 확인한다. 쓰기 전에 필요한 표와 색인의 DDL을 엄격하게 대조한다 | 새 표는 이 대조 목록에 들어가야 쓰기 경로가 받는다 |
| `opencrab/stores/sql_store.py`의 `_configure_shared_connection` | 단일 파일의 공유 연결은 `PRAGMA foreign_keys=ON`을 켜고 확인한다 | 단일 파일에서 외래 키를 거부 지점으로 쓸 수 있다 |
| `opencrab/pack/load.py`의 `incremental_finalize` | 라이브에 있고 이번 입력에 없는 노드와 청크를 삭제 후보로 둔다 | 입력에서 빠진 과거 판본이 지워질 수 있다(#808) |

결론: 지금 저장소에는 판본 식별자, 기록 이력, 유효 기간이 없다. 한 id에 행이 하나라서 과거 내용과 정정 전 인지 상태를 보존할 자리가 없다.

## 2. 결정 요약

- S-01. 기존 `node_id`는 바꾸지 않는다. 판본으로 관리하는 대상은 기존 id를 논리 대상 id(`logical_id`)로 쓴다. 기존 데이터에는 판본 행이 없으므로 모든 기존 행은 `not_applicable`이다(T-04, T-31).
- S-02. 식별은 네 층이다. 논리 대상, 판본, 내용 개정본, 기록 상태다(3절).
- S-03. 내용 개정본은 불변이다. 개정본 하나가 그래프 노드 하나, 원문 청크 행, 벡터 행, 그 노드에서 나가는 엣지를 소유한다. 개정본의 id가 이 행들의 id를 정하므로 판본끼리 섞이지 않는다(8절).
- S-04. 시간 메타데이터는 노드 속성에 넣지 않는다. 기록 상태 표에 둔다. 그래서 기존 노드와 엣지 digest의 정의와 값이 바뀌지 않는다(12절).
- S-05. 기록 축은 저장소 하나의 단조 증가 순번(`seq`)으로 저장한다. 기록 시각은 순번에 붙은 값이다. 인지 시점 조회는 시각을 순번 경계로 바꾼 뒤 순번으로 거른다(5절).
- S-06. 기록 상태는 덮어쓰지 않는다. 정정은 현재 상태의 `recorded_to_seq`를 닫고 새 상태를 더한다. 같은 판본의 현재 상태는 하나다(7절).
- S-07. 같은 중첩 금지 단위의 확정 중첩은 트랜잭션을 확정하기 직전에 검사해 거부한다. 확정 중첩은 두 기간의 확정 포함 구간이 겹치는 경우다(4.3절, 9절).
- S-08. 판본은 논리 대상을 소유한 팩에만 쓴다. 판본 쓰기 트랜잭션 하나는 팩 하나만 쓴다(10절).
- S-09. 판본 쓰기는 공유 작업 단위(단일 SQLite 또는 공통 PG 작업 단위)에서만 허용한다. 저장소가 서로 다른 배치에서는 거부한다.
- S-10. 판본 쓰기 경로는 #809의 판본 선택과 #810의 후보 단계 시간 조건이 들어간 뒤에 연다. 그 전에 판본 행이 기존 검색에 섞여 나오면 T-32를 어긴다.

## 3. 식별 계층

| 층 | 뜻 | 식별자 | 만드는 규칙 | 불변 여부 |
|---|---|---|---|---|
| 논리 대상 | 시간이 지나도 같은 것으로 보는 대상(예: 법 L의 제3조, 세션 사건 하나) | `logical_id` | 기존 노드면 그 `node_id`를 그대로 쓴다. 새 대상의 id 규칙은 #808이 입력과 함께 정한다 | 바꾸지 않는다 |
| 판본 | 논리 대상의 한 내용 상태. 출처, 관할, 병행 판본 키에 속한다 | `version_id` | `"ver:"`와 SHA-256 앞 32자리 16진수. 입력은 아래 판본 키다 | 바꾸지 않는다 |
| 내용 개정본 | 판본 내용의 불변 스냅숏. 내용 오류 정정은 새 개정본이다 | `content_id` | `"vrev:"`와 SHA-256 앞 32자리 16진수. 입력은 `version_id`와 `content_digest`다 | 내용과 구성 행이 불변이다 |
| 기록 상태 | 판본의 한 기록 구간. 시간 메타데이터와 가리키는 내용 개정본을 담는다 | `(version_id, recorded_from_seq)` | 기록 순번이 정한다 | 닫는 것(`recorded_to_seq` 기록)만 허용한다 |

판본 키는 `(logical_id, jurisdiction, source_key, parallel_key, version_key)`다.

- `jurisdiction`은 관할이다. 유효 축이 없는 사건 기록은 빈 문자열이다.
- `source_key`는 출처다. 팩이 아니다. 한 팩에 출처가 여럿일 수 있다(E-08).
- `parallel_key`는 병행 판본 키다(#806 계약 2.2절). 적용 조건 객체를 `opencrab/common/graph_identity.py`의 `canonical_json_bytes`로 직렬화한 문자열이다. 병행 판본이 아니면 빈 문자열이다. 빈 문자열로 두어 동등 비교와 유일 제약에 NULL이 끼지 않게 한다.
- `version_key`는 같은 단위 안의 판본을 가르는 입력 이름(예: 개정 차수)이다. 수신 규칙은 #808이 정한다.

해시 입력은 노드 digest와 같은 방식으로 영역을 나눈다. 예를 들어 판본 id는 `sha256(b"opencrab.issue807.version.v1\0" + canonical_json_bytes(판본 키 객체))`의 앞 32자리다. 128비트를 쓰는 까닭은 모든 개정본 id가 한 그래프 키 공간을 나누기 때문이다. 같은 id에 다른 입력이 오면 `NodeIdentityConflict`와 같은 형태로 거부한다(`version_identity_conflict`).

`pack_id`는 id의 입력이 아니다. 팩 fork는 `opencrab/pack/fork_remap.py`가 논리 대상 id를 바꾸므로 판본 id와 개정본 id도 새 입력으로 다시 만든다. 팩 이동(#796)은 노드 id를 유지하므로 판본 id도 유지한다.

### 3.1 내용 digest 두 가지

- `content_digest`는 개정본의 정체다. 개정본 노드의 `node_type`, 내용 속성, 청크 본문 digest 목록(순서 포함)을 덮는다. 같은 본문을 다르게 나눈 청크는 다른 개정본이다. 그래서 개정본이 소유한 행은 만든 뒤에 바뀌지 않는다.
- `body_digest`는 #806 계약 6절 `selected`의 내용 동일 판정 기준이다. 개정본 노드의 `node_type`과 내용 속성만 덮는다. 청크 분할은 덮지 않는다.
- 내용 속성은 노드 속성에서 `id`, `node_id`, `pack_id`, `space`를 뺀 나머지다. 이 넷은 식별과 소유의 값이라서 출처마다 달라도 내용은 같다. 출처 이름은 판본 키에 있고 노드 속성에 넣지 않는다.
- 비교는 저장한 정규 JSON 바이트의 SHA-256 동등이다. 공백 정리, 유니코드 정규화, 대소문자 무시를 하지 않는다. 다르게 판정해 `conflict`를 내는 쪽이 같은 것으로 잘못 묶는 쪽보다 안전하다.

내용이 예전 개정본으로 돌아가면 같은 `content_digest`이므로 같은 `content_id`를 다시 가리킨다. 행을 새로 만들지 않는다.

## 4. 시간 값 저장

### 4.1 순간 값

- 비교 값은 UTC 마이크로초 정수(`*_us`)다. SQLite는 `INTEGER`, PostgreSQL은 `BIGINT`다. 두 백엔드의 비교가 같은 정수 비교다. 그래서 #806 계약 1절의 문자열 형식 혼재(`bind_value_for_timestamp`와 `datetime('now')`) 문제가 새 열에는 없다(T-10).
- 원래 표현은 `*_original` 열에 문자열로 그대로 둔다. 원래 오프셋, 날짜 표기, 원자료의 포함 종료 표기를 잃지 않는다(T-10, T-22).
- 정밀도는 `*_precision` 열에 `year`, `month`, `day`, `minute`, `second`, `microsecond` 가운데 하나로 둔다(T-14).
- 날짜 경계는 결과 단위의 관할 시간대(`result_units.time_zone`, IANA 이름)로 그 날짜 00:00의 UTC 순간을 계산해 `*_us`에 둔다(T-12, T-13, T-17). 월과 연 정밀도 경계는 그 단위의 첫 순간이다.
- `*_us`는 원래 표현, 관할 시간대, tzdata에서 다시 계산할 수 있는 파생 값이다. tzdata가 과거 규칙을 고치면 다시 계산한다. 재계산 검증 명령은 #811이 정한다.
- 사건 시각은 정밀도 단위 전체의 구간이다(T-19). 그래서 `event_us`(단위의 시작)와 `event_end_us`(다음 단위의 시작)를 함께 둔다. 월 길이와 시간대 때문에 끝을 매번 계산하지 않는다.

### 4.2 경계 상태

경계마다 `*_kind`가 상태를 정한다(T-21).

| `*_kind` | `*_us` | `*_hi_us` | 뜻 |
|---|---|---|---|
| `value` | 경계 순간 | NULL | 확정 경계 |
| `uncertain` | 가능한 가장 이른 값 `lo` | 가능한 가장 늦은 값의 상한 `hi`(제외) | 불확정 경계 `[lo, hi)`(T-18) |
| `unknown` | NULL | NULL | 미상 |
| `unbounded` | NULL | NULL | 무한. 시작 무한은 입력자가 명시할 때만 받는다 |

`never_effective` 판본(T-24)은 유효 기간 열을 모두 NULL로 두고 `never_effective = 1`, `end_kind = 'never_effective'`로 적는다.

### 4.3 확정 포함 구간

쓰기의 확정 중첩 판정(T-28)과 읽기의 확정 포함 판정(T-18)은 같은 구간을 쓴다. 이 구간을 확정 포함 구간(core)이라 하고 `core_from_us`, `core_to_us`에 저장한다.

| 경계 | 시작 쪽 core 값 | 종료 쪽 core 값 |
|---|---|---|
| `value` | 그 값 | 그 값 |
| `uncertain [lo, hi)` | `hi` | `lo` |
| `unbounded` | 정수 최솟값 | 정수 최댓값 |
| `unknown` | 없음 | 없음 |

- 어느 한쪽이 없거나 시작 core가 종료 core보다 늦거나 같으면 core는 없다. 두 열이 모두 NULL이다.
- `never_effective` 판본의 core는 없다.
- 읽기에서 순간 `q`는 `core_from_us <= q < core_to_us`이면 확정 포함이다. 시작이 `uncertain`이면 `q < lo`가 확정 배제이고, 종료가 `uncertain`이면 `q >= hi`가 확정 배제다. 그 사이는 `indeterminate`다(T-15). 이 판정식은 #806 계약 T-18에 덧붙였다(15절).
- 예: T-25의 기간(시작 불확정 `[03-01, 04-01)`, 종료 `03-15`)은 core가 없다. 그래서 어느 판본과도 확정 중첩이 아니고 쓰기가 받는다.

## 5. 기록 축 저장

### 5.1 표

- `record_clock`: 행 하나. `last_seq`, `last_recorded_us`, `epoch`를 둔다. `epoch`는 저장소 기록선의 식별자다. 백업 복원이 새 값을 쓴다(#811).
- `record_tx`: 확정된 기록 트랜잭션마다 행 하나. `seq`(기본 키), `recorded_us`(유일), `pack_id`다.

기록 상태 행은 시각이 아니라 순번(`recorded_from_seq`, `recorded_to_seq`)을 가진다. 시각은 `record_tx`에서 얻는다.

### 5.2 순번과 시각의 배정

판본 쓰기 트랜잭션은 아래 순서를 따른다.

1. 팩 세대를 확인한 직후, 판본 표에 쓰기 전에 `record_clock` 행을 갱신해 다음 `seq`를 얻는다. PostgreSQL에서는 이 `UPDATE`의 행 잠금이 COMMIT까지 남는다. SQLite는 `BEGIN IMMEDIATE`가 이미 쓰기를 직렬화한다.
2. 같은 트랜잭션에서 `record_tx`에 `(seq, 임시 시각, pack_id)`를 넣는다. 외래 키가 이 행을 가리키므로 먼저 만든다. 다른 트랜잭션은 COMMIT 전에 이 행을 보지 못한다.
3. 판본 행을 쓴다.
4. COMMIT 직전에 `recorded_us = GREATEST(서버 시각, 직전 recorded_us + 1)`로 확정 시각을 다시 적는다. 잠금을 쥔 채 적으므로 값은 엄격하게 증가한다. 서버 시계가 뒤로 가도 앞선 확정보다 이른 값을 만들지 않는다(T-27).
5. COMMIT한다.

이 순서의 성질은 아래와 같다.

- 같은 트랜잭션의 모든 변경은 같은 `seq`와 같은 기록 시각을 가진다(T-26).
- 순번 순서가 확정 순서다. PostgreSQL에서 다음 판본 쓰기는 앞 트랜잭션이 끝날 때까지 시계 행에서 기다린다. 그래서 어느 읽기 스냅숏에서도 보이는 순번은 1부터 이어진 앞부분이다.
- 시각은 엄격하게 증가하므로 시각의 동률이 없다. T-27의 동률 규칙은 순번이 대신한다.
- 판본을 바꾸지 않는 트랜잭션은 시계 행을 잡지 않는다. 내용이 모두 멱등(T-42)이면 트랜잭션을 되돌리므로 순번을 쓰지 않는다.

### 5.3 인지 시점의 해석과 재현

- 인지 시점 `known_at`은 순번 경계 `B = max(seq | recorded_us <= known_at)`으로 바꾼다. 기록 상태는 `recorded_from_seq <= B AND (recorded_to_seq IS NULL OR recorded_to_seq > B)`일 때 보인다(#806 계약 5.1절).
- 응답은 해석한 `known_at`과 함께 순번 경계 `B`와 `epoch`를 돌려준다(T-36에 덧붙임). 같은 `epoch`와 `B`로 다시 물으면 같은 기록 상태를 본다. 한 질의의 후속 페이지도 `B`를 고정해 쓴다(T-30에 덧붙임).
- 시각만 다시 주는 질의는 한 경우에만 결과가 다를 수 있다. 앞 질의가 실행되는 동안 확정 직전이던 트랜잭션이 있고 그 확정 시각이 `known_at` 이하인 경우다. 4번 단계가 확정 시각을 COMMIT 직전에 적으므로 이 창은 확정 처리 시간만큼이다. 재현이 필요한 호출자는 응답의 `B`를 쓴다.
- 다른 `epoch`의 순번 경계는 거부한다. 복원 전 기록선의 순번은 복원 뒤 다른 트랜잭션을 가리킬 수 있다.

## 6. 스키마

아래는 두 백엔드에 공통인 열 구성이다. 정수는 SQLite `INTEGER`, PostgreSQL `BIGINT`다. JSON은 기존 `_sql_dialect.py`의 `json` 열 형식을 따른다(SQLite `TEXT`, PostgreSQL `JSONB`). 참과 거짓은 두 백엔드 모두 `0`과 `1`의 정수다. 같은 DDL이 두 백엔드에서 같은 거부를 내는지는 16절의 탐침으로 확인한다.

```sql
record_clock (id = 1 PRIMARY KEY, epoch TEXT NOT NULL, last_seq INT NOT NULL, last_recorded_us INT NOT NULL)

record_tx (seq INT PRIMARY KEY, recorded_us INT NOT NULL UNIQUE, pack_id TEXT NOT NULL)

logical_targets (
  logical_id TEXT PRIMARY KEY,
  pack_id TEXT NOT NULL,
  axis_kind TEXT NOT NULL CHECK (axis_kind IN ('valid', 'event')),
  first_recorded_seq INT NOT NULL REFERENCES record_tx(seq),
  UNIQUE (logical_id, pack_id))

result_units (
  logical_id TEXT NOT NULL REFERENCES logical_targets(logical_id),
  jurisdiction TEXT NOT NULL,
  time_zone TEXT,                       -- IANA 이름. 날짜 값을 해석한다
  PRIMARY KEY (logical_id, jurisdiction))

versions (
  version_id TEXT PRIMARY KEY,
  logical_id TEXT NOT NULL, pack_id TEXT NOT NULL,
  jurisdiction TEXT NOT NULL, source_key TEXT NOT NULL,
  parallel_key TEXT NOT NULL, version_key TEXT NOT NULL,
  first_recorded_seq INT NOT NULL REFERENCES record_tx(seq),
  FOREIGN KEY (logical_id, pack_id) REFERENCES logical_targets(logical_id, pack_id) ON UPDATE CASCADE,
  FOREIGN KEY (logical_id, jurisdiction) REFERENCES result_units(logical_id, jurisdiction),
  UNIQUE (logical_id, jurisdiction, source_key, parallel_key, version_key))

content_revisions (
  content_id TEXT PRIMARY KEY REFERENCES graph_nodes(node_id),
  version_id TEXT NOT NULL REFERENCES versions(version_id),
  content_digest TEXT NOT NULL, body_digest TEXT NOT NULL, node_digest TEXT NOT NULL,
  first_recorded_seq INT NOT NULL REFERENCES record_tx(seq),
  UNIQUE (version_id, content_digest),
  UNIQUE (content_id, version_id))

content_sources (
  content_id TEXT NOT NULL REFERENCES content_revisions(content_id),
  ordinal INT NOT NULL CHECK (ordinal >= 0),
  source_id TEXT NOT NULL UNIQUE REFERENCES doc_sources(source_id),
  PRIMARY KEY (content_id, ordinal))

version_states (
  version_id TEXT NOT NULL REFERENCES versions(version_id),
  recorded_from_seq INT NOT NULL REFERENCES record_tx(seq),
  recorded_to_seq INT REFERENCES record_tx(seq),          -- NULL은 무한
  content_id TEXT NOT NULL,
  state_digest TEXT NOT NULL,                              -- 멱등 판정(T-42)
  never_effective INT NOT NULL DEFAULT 0,
  valid_from_kind, valid_from_us, valid_from_hi_us, valid_from_precision, valid_from_original,
  valid_to_kind,   valid_to_us,   valid_to_hi_us,   valid_to_precision,   valid_to_original,
  end_kind TEXT CHECK (end_kind IN ('repealed', 'expired', 'invalidated', 'never_effective')),
  basis_kind TEXT CHECK (basis_kind IN ('article_explicit', 'law_default_checked', 'law_default_unchecked')),
  event_kind TEXT CHECK (event_kind IN ('value', 'unknown')),
  event_us, event_end_us, event_precision, event_original,
  predecessor_version_id TEXT REFERENCES versions(version_id),
  core_from_us INT, core_to_us INT,
  attrs JSON NOT NULL DEFAULT '{}',                         -- 원자료 날짜, 종료 근거, 적용 조건, 시간 근거
  PRIMARY KEY (version_id, recorded_from_seq),
  FOREIGN KEY (content_id, version_id) REFERENCES content_revisions(content_id, version_id),
  CHECK (recorded_to_seq IS NULL OR recorded_to_seq > recorded_from_seq),
  CHECK (never_effective IN (0, 1)),
  CHECK (never_effective = 0 OR (valid_from_kind IS NULL AND valid_to_kind IS NULL
         AND end_kind = 'never_effective' AND core_from_us IS NULL)),
  CHECK ((core_from_us IS NULL) = (core_to_us IS NULL)),
  CHECK (core_from_us IS NULL OR core_from_us < core_to_us),
  -- *_kind별 열 채움, uncertain의 lo < hi, value와 value의 확정 역전과 빈 기간(T-23, T-24)
  ...)

UNIQUE INDEX uq_version_states_current ON version_states(version_id) WHERE recorded_to_seq IS NULL
INDEX idx_version_states_content ON version_states(content_id)
INDEX idx_versions_pack ON versions(pack_id)
```

`...`로 줄인 CHECK의 전체 문장은 탐침 스크립트(16절)의 `ddl`과 `_boundary_checks` 함수에 있다. 시간 열의 `*_kind`는 `value`, `uncertain`, `unknown`, `unbounded`만 받는다. `value`는 `*_us`만, `uncertain`은 `*_us < *_hi_us`인 두 값을, `unknown`과 `unbounded`는 두 열 모두 NULL을 요구한다. 사건 시각은 `value`이면 `event_us < event_end_us`, `unknown`이면 두 열이 NULL이다.

표 밖의 검증은 쓰기 함수가 한다. 축 종류와 열의 대응(유효 축 대상의 상태에는 사건 열이 NULL, 사건 대상에는 유효 열이 NULL), 불확정과 미상 경계의 확정 역전(T-23, T-25), core 값 계산, 판본과 상태가 같은 논리 대상에 속하는지다.

## 7. 쓰기 계약

| 작업 | 저장 동작 | 근거 |
|---|---|---|
| 새 판본 | `versions` 행, 필요하면 내용 개정본, 첫 상태 행을 더한다 | T-41 |
| 시간 정정 | 현재 상태를 닫고 같은 `content_id`를 가리키는 새 상태를 더한다. 청크와 벡터를 만들지 않는다 | T-26, T-41, E-03 |
| 내용 오류 정정 | 새 내용 개정본을 만들고, 현재 상태를 닫고 새 개정본을 가리키는 새 상태를 더한다. 이전 개정본의 행은 남는다 | T-41, E-12 |
| 같은 내용 재입력 | 새 상태의 `state_digest`가 현재 상태와 같으면 아무것도 쓰지 않는다 | T-42 |
| 판본 철회 | 현재 상태를 닫고 새 상태를 더하지 않는다. 닫은 순번 뒤의 인지 시점에서는 그 판본의 기록 상태가 없다 | T-41의 이력 보존 |
| 폐지와 만료 | 새 상태에 유효 종료, `end_kind`, 종료 근거(`attrs`)를 적는다 | T-53, E-05 |
| 시행 전 폐지 | 새 상태를 `never_effective`로 적는다. 근거 원자료와 그 날짜를 `attrs`에 둔다 | T-24, E-05 |
| 승계 | 새 판본 상태의 `predecessor_version_id`에 앞 판본을 적는다. 같은 논리 대상의 판본만 가리킨다 | 범위의 승계 표식 |
| 사건 추가 | 새 논리 대상(`axis_kind = 'event'`), 판본 하나, 내용 개정본 하나, 사건 시각이 있는 상태를 더한다 | T-40, E-12 |

- `state_digest`는 상태 행에서 기록 축 열을 뺀 나머지의 정규 JSON digest다. 정확한 멱등 키는 #808이 이 값을 바탕으로 정한다.
- 기록 상태 행에서 바꿀 수 있는 열은 `recorded_to_seq` 하나다. NULL에서 값으로 한 번만 바뀐다. 그 밖의 갱신과 삭제는 팩 삭제(10절)만 한다.
- 개정본 노드는 다시 쓰지 않는다. 그래프 쓰기 경로는 `content_revisions`에 있는 노드의 `update_node`를 거부한다. 같은 digest의 `upsert_node`는 지금처럼 아무것도 하지 않는다.
- 판본 쓰기 단위의 순서: 작업 단위 시작, 팩 세대 확인, 기록 시계 행 잡기(5.2절), 소유 검사, 내용 개정본의 그래프 노드와 노드 문서와 원문 청크와 벡터와 개정본 표, 상태 닫기와 추가, 중첩 검사, 확정 시각 적기, COMMIT이다.
- 임베딩은 지금의 `load_chunks`처럼 트랜잭션 밖에서 미리 계산한다. 시계 행을 잡은 시간이 임베딩 시간만큼 늘지 않게 한다.
- 잠금 순서: 판본 쓰기는 팩 세대 확인 다음, 첫 행 쓰기 전에 시계 행을 잡는다. 판본을 쓰지 않는 트랜잭션은 시계 행을 잡지 않는다. 그래서 시계 행을 기다리는 트랜잭션은 아직 아무 행도 쓰지 않았고 대기 순환이 생기지 않는다.

## 8. 판본 하나에 묶이는 행

| 행 | 키 | 판본과 묶는 방법 |
|---|---|---|
| 개정본 그래프 노드 | `node_id = content_id` | `content_revisions.content_id`가 외래 키로 가리킨다 |
| 노드 문서와 노드 BM25 색인 | `(space, content_id)` | 노드 id를 따른다 |
| 원문 청크 | `source_id = content_id + "#" + ordinal` | `content_sources`가 외래 키로 가리킨다. 청크 메타데이터에 `content_id`를 둔다 |
| 원문 FTS | 청크 `source_id` | 원문 행을 따른다 |
| 벡터 | `node_id = 청크 source_id` | 원문 행과 같은 id다 |
| 내용에서 나온 엣지 | `from_id = content_id` | 출발 노드가 개정본이다. 도착은 논리 대상 id다. 특정 판본을 가리켜야 하면 도착이 `content_id`다 |
| 원문 locator(근거) | `source_id = 청크 id` | 청크가 개정본 하나에 속하고 본문이 불변이므로 locator가 `stale`이 되지 않는다 |
| 시간 근거와 적용 조건 | `version_states.attrs`의 참조 | 참조 대상은 같은 팩의 판본, 개정본, 원문이어야 한다 |

- 논리 대상의 그래프 노드(있으면)는 판본과 무관한 속성만 둔다. 논리 대상 사이의 구조 엣지(예: 법과 조문)는 지금처럼 논리 대상 id끼리 잇는다. 이 엣지에는 유효 축이 없다(`not_applicable`).
- 엣지에는 독자적인 기록 상태 표를 두지 않는다. 내용에서 나온 엣지의 시간은 출발 개정본을 가리키는 상태의 시간이다. 독립된 시간을 가진 관계는 그 관계를 논리 대상으로 만든다. 이 단순화로 엣지 기본 키와 digest가 그대로다.
- 청크 id는 `NODE_ID_COLUMN_LIMIT`(`opencrab/pack/fork_remap.py`) 안에 든다. 접두사와 32자리 16진수와 순번뿐이다.

## 9. 중첩 금지 단위와 결과 단위

- 중첩 금지 단위는 `(logical_id, jurisdiction, source_key, parallel_key)`다(#806 계약 2.2절). 결과 단위는 `(logical_id, jurisdiction)`이고 `result_units` 행 하나다.
- 경과조치는 병행 판본 키가 아니다. `attrs`의 적용 조건이다(T-54, E-10). 그래서 E-10의 A와 B는 같은 중첩 금지 단위다.
- 중첩 검사는 그 트랜잭션이 바꾼 결과 단위마다 확정 직전에 한 번 한다. 현재 상태(`recorded_to_seq IS NULL`)이고 core가 있는 행을 중첩 금지 단위별로 core 시작 순으로 놓는다. 앞 행들의 core 끝 최댓값이 다음 행의 core 시작보다 크면 확정 중첩이다. 이 질의는 창 함수 하나다(탐침의 `overlap`).
- 확정 직전에 검사하므로 한 트랜잭션 안에서 두 판본의 경계를 함께 옮기는 정정(E-03)은 중간 상태 때문에 거부되지 않는다.
- 과거 상태끼리는 검사하지 않는다. 과거 상태는 쓸 때 검사를 받았다. 그래도 읽기에서 같은 단위의 확정 후보가 둘 이상이면 #806 계약 6절대로 `conflict`와 무결성 경고를 낸다.
- 다른 출처나 다른 병행 판본 키의 판본은 겹쳐도 쓰기가 받는다(E-08, E-10b). 내용 비교는 읽기에서 `body_digest`로 한다.
- 결과 단위의 관할 시간대는 `result_units.time_zone` 하나다. 같은 결과 단위의 날짜 값은 모두 이 시간대로 해석한다(T-34).

## 10. 소유와 팩 경계

- 논리 대상은 팩 하나가 소유한다(`logical_targets.pack_id`). 그래프에 같은 id의 노드가 있으면 그 노드의 `pack_id`와 같아야 한다. 검사는 기존 `write_gate.node_identity_conflict`를 쓴다.
- 판본은 논리 대상의 팩에 속한다. 합성 외래 키 `(logical_id, pack_id)`가 이를 강제한다. 다른 팩이 남의 논리 대상에 판본을 쓰면 외래 키 위반으로 거부된다.
- 개정본 노드, 노드 문서, 원문 청크, 벡터의 `pack_id`는 판본의 팩과 같다. 쓰기 게이트의 `stamp`가 값을 넣고 `node_identity_conflict`가 다른 팩의 자리를 막는다. 검증 질의(16절)가 불일치를 센다.
- `predecessor_version_id`와 `attrs`의 참조는 같은 팩의 대상만 가리킨다. 다른 팩의 원문을 근거로 쓰려면 그 팩을 가져와야 한다. 이 검사는 쓰기 함수가 한다.
- 팩 하나가 소유한 같은 실제 대상을 다른 팩이 다루는 경우(팩 사이 판본 비교)는 이 단계의 범위 밖이다. 기존 별칭과 중복 후보(`opencrab/ontology/identity.py`) 위에서 따로 설계한다.
- 읽기 범위는 `versions.pack_id`와 기존 읽기 범위(`opencrab/pack/read_scope.py`)로 거른다.
- 팩 이동은 `logical_targets.pack_id`를 바꾸고 `ON UPDATE CASCADE`가 `versions.pack_id`를 따라 바꾼다. 원문, 벡터, 노드의 `pack_id` 이동은 기존 이동 경로가 한다(#808).
- 팩 삭제는 판본 이력까지 지운다. 같은 트랜잭션에서 `version_states`, `content_sources`, `content_revisions`, `versions`, `result_units`, `logical_targets`, 그 팩의 `record_tx` 순서로 지운 뒤 기존 삭제를 한다. 외래 키가 이 순서를 강제한다. 지운 이력의 복구 경로는 백업이다(#811).

## 11. 거부 지점

#807 받아들임 기준 4의 거부 지점이다. "DB"는 표의 제약이 거부한다는 뜻이고 두 백엔드가 같은 거부를 낸다.

| 잘못된 쓰기 | 거부 지점 | 오류 |
|---|---|---|
| 같은 중첩 금지 단위의 확정 중첩 | 확정 직전 중첩 검사 | `version_period_overlap` |
| 확정 역전 기간, 빈 기간 | 쓰기 함수, value끼리는 DB CHECK도 | `invalid_period_reversed`, `invalid_period_empty` |
| 판본 하나에 현재 상태가 둘 | DB 부분 유일 색인 | 무결성 오류 |
| 상태가 다른 판본의 개정본을 가리킴 | DB 합성 외래 키 `(content_id, version_id)` | 무결성 오류 |
| 없는 판본, 개정본, 순번을 가리킴 | DB 외래 키 | 무결성 오류 |
| 개정본이 없는 원문 행을 구성으로 가리킴 | DB 외래 키 | 무결성 오류 |
| 개정본이 소유한 원문 행이나 노드를 지움(증분 마감 포함) | DB 외래 키 | 무결성 오류. #808은 삭제 후보에서 미리 뺀다 |
| 판본 팩이 논리 대상 팩과 다름 | DB 합성 외래 키 `(logical_id, pack_id)` | 무결성 오류 |
| 개정본 노드, 원문, 벡터를 남의 팩 자리에 씀 | 쓰기 게이트 `node_identity_conflict` | 기존 소유 충돌 오류 |
| `recorded_to_seq`가 시작보다 이르거나 같음 | DB CHECK | 무결성 오류 |
| `never_effective`인데 유효 기간이 있음 | DB CHECK | 무결성 오류 |
| 클라이언트가 기록 시각이나 순번을 보냄 | 쓰기 함수(입력에 그 필드가 없다) | `recorded_time_not_client_settable` |
| 개정본 노드의 제자리 갱신 | 그래프 쓰기 경로 | `version_content_immutable` |
| 같은 판본 id에 다른 판본 키 | 쓰기 함수 | `version_identity_conflict` |
| 저장소가 공유 작업 단위가 아님 | 쓰기 함수 시작 | `version_write_unavailable` |

새 오류 이름은 후보다. #808이 응답 형태와 함께 확정한다. 벡터 표는 가상 표(sqlite-vec `vec0`)라서 외래 키의 대상이 될 수 없다. 벡터와 원문의 짝은 지금처럼 같은 트랜잭션 쓰기와 검증 질의로 지킨다.

## 12. 호환성

### 12.1 스키마

| 항목 | 변경 전 | 변경 후 |
|---|---|---|
| 기존 표(`graph_nodes`, `graph_edges`, `doc_nodes`, `doc_sources`, `doc_source_integrity`, 벡터 표, FTS, 노드 BM25 표, 등록부) | 그대로 | 열과 색인을 바꾸지 않는다 |
| 새 표 | 없음 | 6절의 여덟 표와 색인 |
| 단일 파일 쓰기 배치 대조(`require_write_layout`) | 기존 객체만 | 새 표가 있는 파일에서는 새 표의 DDL도 대조한다. 새 표가 없는 파일은 판본 쓰기만 거부하고 기존 쓰기는 지금처럼 받는다 |
| 백업과 복원(`opencrab/stores/backup.py`, `opencrab/stores/single_restore.py`) | 파일 단위 | 새 표는 같은 파일에 있으므로 함께 복사된다. 복원은 `record_clock.epoch`를 새 값으로 바꾼다(#811) |
| 저장소 배치 버전 | 1.0.0 | `docs/migrations.md` 1절에 따라 기본이 꺼진 새 배치이므로 MINOR다. 이관 절차는 #811이 그 문서의 틀로 적는다 |

새 표가 생긴 뒤의 옛 코드는 새 표를 읽지 않는다. 옛 코드가 판본 구성 행을 지우려 하면 외래 키가 막는다. 잘못된 삭제가 조용히 성공하지 않는다. 롤백은 판본 행이 없을 때 새 표를 지우는 것이다. 판본 행이 있으면 #811의 백업에서 복원한다.

### 12.2 digest와 id

| 값 | 변경 |
|---|---|
| 노드 digest(`canonical_node_digest`), 엣지 digest(`canonical_edge_digest`) | 정의와 값이 그대로다. 시간 메타데이터가 노드 속성에 없다 |
| 원문 본문 digest(`strict_utf8_digest`)와 locator | 그대로다. 개정본 청크의 본문이 불변이므로 locator가 낡지 않는다 |
| `stable_id`(`opencrab/common/ids.py`) | 그대로다 |
| 기존 `node_id`, `source_id` | 바꾸지 않는다. 판본으로 관리할 때 기존 노드 id가 논리 대상 id가 된다 |
| 새 값 | `version_id`, `content_id`, `content_digest`, `body_digest`, `state_digest`. 영역 구분 문자열은 `opencrab.issue807.<이름>.v1`이다 |

기존 노드를 판본으로 옮기는 이관은 그 노드의 현재 내용을 첫 개정본으로 복사한다. 같은 본문의 벡터는 다시 임베딩하지 않고 복사한다. 이관 뒤 논리 대상 노드에서 내용 속성을 뺄지는 #811이 정한다.

## 13. 비용

성질만 적는다. 합성 측정값은 이슈 코멘트에 둔다. 재현 명령은 16절에 있다.

- 시간 정정은 바뀐 판본마다 상태 행 하나를 더하고 현재 상태 하나를 닫는다. 그래프 노드, 원문, 벡터, 임베딩을 만들지 않는다.
- 내용 정정은 개정본 노드, 청크 원문, 벡터를 새로 만든다. 비용은 지금 같은 크기의 새 노드와 청크를 적재하는 비용과 같다. 임베딩이 가장 크다.
- 판본 행이 없는 기존 데이터의 저장과 쓰기 비용은 바뀌지 않는다.
- 인지 시점 해석은 `record_tx.recorded_us` 유일 색인 탐색 한 번이다. 결과 단위의 상태 조회는 `versions`의 판본 키 유일 색인과 `version_states` 기본 키 `(version_id, recorded_from_seq)`로 찾는다. 두 백엔드 모두 전체 표를 훑지 않는다.
- 중첩 검사는 결과 단위 하나의 현재 상태만 읽는다. 결과 단위당 판본 수에 비례한다.
- PostgreSQL 판본 쓰기는 시계 행에서 직렬화된다. 운영 배치인 단일 SQLite는 원래 쓰기가 직렬이므로 추가 직렬화가 없다.
- 과거 개정본의 원문, 벡터, 노드 BM25 항목은 남는다. 기존 검색 색인의 크기는 개정본 수만큼 커진다. 후보 단계의 시간 조건은 #810이 정한다.

## 14. 받아들임 기준 대조

| #807 받아들임 기준 | 충족 위치 |
|---|---|
| 같은 논리 조문의 A/B 판본이 원문, 청크, 근거와 함께 독립 식별되며 과거 내용이 남는다 | 3절 식별 계층, 8절, 7절의 내용 정정. 탐침 E-03 |
| 동일 출처의 정정과 다른 출처의 상충 판본을 구별한다 | 3절 판본 키의 `source_key`, 7절 정정, 9절. 탐침 E-08 두 사례 |
| 기록 이력을 갱신한 뒤에도 정정 전 인지 시점 조회를 재현한다 | 5절. 탐침 E-03의 `known=t1`과 `known=t2` |
| 잘못된 중첩 기간, dangling 판본 참조와 팩 간 소유권 침범을 거부하는 지점을 명시한다 | 11절. 탐침의 거부 사례 |
| 변경 전후 스키마, digest와 ID 호환성 및 비용을 제시한다 | 6절, 12절, 13절 |

## 15. #806 계약 대조와 수정

리드 재정(#806 이슈 코멘트)에 따라 T-18, T-30, T-31, T-33, 6절 종료 비교 규칙을 저장 모델로 대조했다.

| 규칙 | 저장 모델로 구현 가능한가 | 조치 |
|---|---|---|
| T-18 불확정 경계 순서 | 가능하다. 단 "확정 경계로 먼저 판정"이 불확정 범위의 양 끝을 어떻게 쓰는지 정하지 않았다. 쓰기의 확정 중첩(T-28)과 읽기의 확정 포함이 서로 다른 식을 쓰면 쓰기가 받은 두 판본을 읽기가 같은 단위의 확정 후보 둘로 볼 수 있다 | T-18에 확정 포함과 확정 배제의 식을 더하고 T-28이 같은 식을 쓴다고 적었다(4.3절) |
| T-26, T-27 기록 시각 | 가능하다. 단 PostgreSQL의 일반 시퀀스는 확정 순서를 지키지 않는다. 기록 시각을 트랜잭션 시작에 정하면 확정 전에 시작한 읽기가 그 시각 이후를 보고도 그 기록을 놓친다 | T-27에 순번과 확정 시각 배정 규칙을 더했다(5.2절) |
| T-30 후속 페이지 고정 | 시각만 고정하면 5.3절의 창 때문에 페이지 사이에 기록이 끼어들 수 있다 | T-30에 순번 경계 고정을 더했다 |
| T-36 응답 값 | 순번 경계를 돌려주지 않으면 재현 수단이 없다 | T-36에 순번 경계와 `epoch`를 더했다 |
| T-31 좌표 생략 | 가능하다. 판본 행이 없는 기존 데이터는 `not_applicable`이다. 판본 행이 기존 검색에 섞이지 않게 하는 조건은 S-10이다 | 수정 없음 |
| T-33 `known_at` 정밀도 | 가능하다. 순간 하나를 순번 경계로 바꾼다 | 수정 없음 |
| 6절 종료 비교 | 가능하다. 경계가 마이크로초 정수이므로 `t <= q`와 `f >= q1`이 정수 비교다 | 수정 없음. 결과 단위에 중첩 금지 단위가 여럿일 때 `ended`의 "마지막 판본"이 어느 판본인지는 #809가 정한다(16절 인계) |

## 16. 검증과 재현

### 16.1 합성 탐침

`scripts/probe_version_storage_model.py`는 6절의 표를 새 SQLite 파일에 만들고 거부 사례와 비용을 확인한다. `--pg-url`을 주면 PostgreSQL 시험 데이터베이스에 새 스키마를 만들어 같은 사례를 실행하고 지운다. 같은 인자로 시계 행 잠금 순서도 확인한다. 제품 저장소를 열지 않는다.

```bash
python3 scripts/probe_version_storage_model.py --sqlite-dir <빈 임시 디렉터리> --n 2000 \
  --pg-url <Makefile test-pg 타깃의 URL>
```

운영 장치에서는 `docs/gate-recipes.md`의 주소공간 상한 실행 형태로 감싼다. 기대 결과는 아래와 같다.

- E-03: 정정 트랜잭션 중간과 확정 직전 중첩 0, `known=t1`에서 A의 종료가 7월 1일, `known=t2`에서 8월 1일.
- E-08 같은 출처 확정 중첩은 `rejected-by-check: version_period_overlap`, 다른 출처는 받는다.
- E-07 미상 시작과 T-25 불확정 시작은 받는다.
- 나머지 거부 사례(현재 상태 둘, 다른 판본의 개정본, 팩 불일치, 없는 원문, 구성 원문 삭제, 기록 구간 역전, 기간 있는 `never_effective`, 확정 역전, 상한 없는 불확정 경계)는 두 백엔드 모두 `rejected-by-db`다.
- 서버 시계가 뒤로 가도 새 기록 시각은 앞 기록 시각보다 1 크다.
- 논리 대상의 팩을 바꾸면 그 판본의 `pack_id`가 모두 새 팩으로 바뀐다.
- `[pg-lock]`: A가 시계 행을 쥔 동안 읽기 스냅숏의 최대 순번은 A 이전 값이고, B는 기다리다 `lock_timeout`이 나며, A 확정 뒤 B는 다음 순번을 얻는다.
- 두 스키마 모두 지운 뒤 남은 스키마 수는 0이다.

### 16.2 구현 이슈가 더할 시험

- #806 계약 E-01부터 E-12까지를 이 저장 모델 위의 시험 사례로 쓴다.
- 판본 쓰기와 증분 마감, 팩 삭제, 팩 이동, fork가 함께 있을 때 위 거부 지점이 동작하는지 본다.
- 검증 질의: 개정본 노드와 청크와 벡터의 `pack_id`가 판본 팩과 같은지, 판본마다 현재 상태가 하나 이하인지, 기록 상태의 순번 구간이 판본마다 이어지는지, 청크마다 벡터가 있는지 센다. 결과는 모두 0이어야 한다.

## 17. 후속 이슈 인계와 영향

| 이슈 | 이 문서에서 받는 것 | 그 이슈가 정할 것 |
|---|---|---|
| #808 | 3절 식별, 7절 쓰기 계약, 5.2절 순서, 11절 거부 지점, 10절 팩 이동과 삭제 순서 | 판본 키와 `version_key` 수신, 출처 시간대 선언, 포함 종료 변환, 멱등 키, 증분 마감이 개정본 구성 행을 삭제 후보에서 빼는 규칙, fork가 현재 상태만 새 기록으로 복사하는지 |
| #809 | 4.3절 확정 포함 판정, 5.3절 순번 경계, 6절 표와 색인, 9절 결과 단위 | 인자와 응답 필드 이름, 시계열 정렬 키(`versions.first_recorded_seq`, `event_us`, `core_from_us`), 커서, 결과 단위에 중첩 금지 단위가 여럿일 때 `ended`의 판정 |
| #810 | 8절 행 묶음, S-10, `body_digest` | 벡터, FTS, 노드 BM25 후보 단계에서 개정본을 시간 조건으로 거르는 방법. `_fold_identical_bodies`와 `body_digest`의 관계. 캐시 키에 순번 경계를 넣는지 |
| #811 | 12절 호환성, `epoch`, 4.1절 tzdata 재계산 | 기존 노드를 판본으로 옮기는 이관, 백업과 복원의 `epoch` 갱신, 저장소 배치 버전, 롤백 |

| 영역 | 영향 |
|---|---|
| 저장 | 6절의 새 표. 기존 표 변경 없음 |
| 적재 | 판본 쓰기 경로 추가(#808). 기존 적재는 바뀌지 않는다 |
| 조회 | 판본 행이 있는 결과 단위에 시점, 전체 이력, 시계열 조회(#809) |
| 검색 | 개정본 행이 색인에 들어가므로 후보 단계 시간 조건이 필요하다(#810) |
| 캐시 | 판본 결과는 유효 시점과 순번 경계에 따라 다르다(#810) |
| 백업과 복원 | 새 표가 같은 파일에 있다. 복원 뒤 `epoch`를 바꾼다(#811) |
| 이관 | 기존 데이터는 이관하지 않아도 `not_applicable`로 동작한다(#811) |
| API | 순번 경계와 `epoch` 응답 필드(#809, #810) |
| 문서 | `docs/migrations.md`의 배치 표와 절차, `docs/ARCHITECTURE.md`의 저장 구조(구현 이슈) |

## 18. 범위 밖과 위험

- 제품 코드 구현과 라이브 데이터 변경. 각각 별도 이슈와 승인을 받는다.
- 팩 사이의 같은 실제 대상 연결과 판본 비교.
- 엣지 단위의 독립 기록 상태.
- 위험: sqlite-vec `vec0` 표는 외래 키와 일반 색인을 받지 않는다. 후보 단계의 시간 조건을 벡터 검색 안에 넣는 방법은 #810이 sqlite-vec의 기능으로 확인한다.
- 위험: 과거 개정본이 쌓이면 검색 색인이 커진다. 보존 기간과 정리 정책은 이 설계가 정하지 않는다. 기록 이력을 지우는 정리는 T-41과 충돌하므로 별도 승인이 필요하다.
