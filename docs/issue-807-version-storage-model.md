# #807 설계: 논리 대상과 판본 식별 및 이중 시간 저장 모델

대상 이슈는 #807이다. 우산 이슈 #805의 둘째 하위 설계다. 의미 계약은 [`docs/issue-806-time-semantics.md`](issue-806-time-semantics.md)(이하 #806 계약)이고, 이 문서는 그 규칙 번호(`T-`)와 예제 번호(`E-`)를 그대로 인용한다. 이 문서의 결정 번호는 `S-`다.

이 문서는 제품 코드를 바꾸지 않는다. 표와 열 이름은 구현 후보다. 구현 이슈가 이름을 바꿀 수 있으나 이 문서가 정한 식별, 불변 조건, 거부 지점은 바꾸지 않는다. 적재 API(#808), 조회 인자와 응답(#809), 검색 후보 단계(#810), 이관과 백업(#811)은 각 이슈가 정한다.

지원 백엔드는 단일 SQLite 파일(`STORAGE_MODE=local`과 단일 파일 배치)과 PostgreSQL(`STORAGE_MODE=pg`)이다. #773의 폐기 대상(Neo4j, Kuzu, Chroma, MongoDB)과 JSON 문서 저장소에는 이 모델을 넓히지 않는다.

## 1. 현행 저장 구조

아래는 이 문서를 쓴 시점의 `origin/main`에서 읽은 내용이다. 줄 번호는 바뀌므로 함수와 상수 이름으로 다시 찾는다.

| 위치 | 현행 동작 | 판본 모델에 주는 제약 |
|---|---|---|
| `opencrab/stores/_sql_graph_base.py`의 `GRAPH_STORE_SCHEMA` | `graph_nodes`의 기본 키는 `node_id` 하나다. 속성은 JSON 열 `properties` 하나다. digest 열은 없고 읽을 때 속성에서 계산한다. `graph_edges`의 기본 키는 `(from_id, relation, to_id)`다. 시간 열이 없다 | 한 `node_id`에 행이 하나뿐이다. 판본마다 다른 내용을 같은 `node_id`에 둘 수 없다 |
| 같은 파일의 노드 삭제 본문 | 노드를 지우면 그 노드를 출발이나 도착으로 하는 엣지를 함께 지운다 | 논리 대상 노드를 지우면 판본 내용의 엣지가 함께 지워질 수 있다 |
| `opencrab/common/graph_identity.py`의 `prepare_node`, `canonical_node_digest` | 노드 digest는 `node_type`, `space_id`, `properties` 전체(`id`와 `pack_id` 포함)의 정규 JSON에서 계산한다. 영역 구분 문자열은 `opencrab.issue80.node.v1`이다. 엣지 digest도 같은 방식이다(`canonical_edge_digest`) | 시간 메타데이터를 `properties`에 넣으면 시간 정정마다 digest가 바뀐다. 팩 이동도 `pack_id`를 바꾸므로 digest가 바뀐다 |
| `opencrab/stores/_sql_doc_base.py`의 `_source_upsert_sql`, `_source_write_params`, `upsert_node_doc` | `doc_sources`는 `source_id` 충돌 때 `text`, `metadata`, `ingested_at`을 덮어쓴다. `doc_source_integrity`가 본문 digest(`strict_utf8_digest`, UTF-8 바이트의 SHA-256)를 함께 쓴다. `doc_nodes`도 `(space, node_id)` 충돌 때 덮어쓴다 | 이전 본문과 이전 쓰기 시각이 남지 않는다 |
| `opencrab/pack/source_writer.py`의 `write_source`, `_source_node_props`, `_node_leg_skipped` | 원문 하나마다 `node_id = source_id`인 `TextUnit` 노드를 쓴다. 노드 속성에 `pack_id`와 `text`가 있다. 예외로 id가 노드 id 예산보다 길면 노드를 만들지 않고, fork의 원시 복사도 그래프 쓰기를 건너뛴다 | 원문 행과 그래프 노드가 같은 식별자를 쓰는 것이 기본이다 |
| `opencrab/pack/load.py`의 `load_chunks`, `opencrab/pack/normalize.py`의 `transform_chunk_meta` | 청크 id가 `doc_sources.source_id`이자 벡터 행의 `node_id`다. 메타데이터에 `pack_id`가 있고 입력에 `document_id`가 있으면 그것도 넣는다. 단일 파일과 공통 PG 작업 단위에서는 벡터와 원문을 한 트랜잭션에 쓴다 | 청크 id가 판본을 구분하지 않으면 판본의 청크와 벡터가 섞인다 |
| `opencrab/stores/sqlite_vec_store.py`의 `_create_table_sql`, `opencrab/stores/pg_vector_store.py`의 표 생성문 | 벡터 행의 키는 `node_id`다. SQLite는 `pack_id`를 partition key로, PG는 일반 열로 둔다. SQLite 벡터 표는 가상 표(`vec0`)다 | 벡터 행도 한 id에 하나다. 가상 표에는 외래 키와 트리거를 걸 수 없다 |
| `opencrab/stores/_source_fts_sqlite.py`, `opencrab/stores/_node_bm25_sqlite.py`, `opencrab/stores/pg_doc_store.py` | SQLite 원문 FTS는 `source_id`로, 노드 BM25 색인은 `(space, node_id)`로 묶인다. PostgreSQL 원문 검색은 `doc_sources.text`의 GIN 색인을 쓴다 | 파생 색인은 원천 행의 id를 그대로 따른다 |
| `opencrab/mcp/tools/query.py`의 `ontology_get_source_range`, `_valid_locator` | 원문 locator는 `{version, source_id, pack_id, source_digest}`다. 행의 `pack_id`가 다르면 `source_not_found`, 본문 digest가 다르면 `stale_source_locator`다 | 본문을 덮어쓰면 과거 응답의 근거를 다시 읽지 못한다 |
| `opencrab/pack/write_gate.py`의 `node_identity_conflict`, `source_identity_conflict`, `edge_identity_conflict` | 노드 쓰기는 그래프, 노드 문서, 벡터, id 축과 새 노드의 원문 행을(#1401), 원문 쓰기는 원문 행, 벡터와 모든 공간의 노드 문서를(#1345), 엣지 쓰기는 엣지 키를 다른 팩 소유인지 본다. 팩 등록부(`packs`)가 소유의 정본이다 | 논리 대상 id 하나는 팩 하나가 소유한다 |
| `opencrab/stores/_single_file.py`의 `validate_pack_writes`, `require_write_layout`, `_require_unshadowed_storage` | 단일 파일 쓰기는 팩 세대(`packs.incarnation`)와 삭제 예약을 같은 트랜잭션에서 확인한다. 필요한 표와 색인의 DDL을 엄격하게 대조한다. 보호 표에 예상 밖의 트리거나 연쇄 외래 키 동작이 있으면 쓰기를 거부한다 | 새 트리거와 표는 이 대조 목록에 들어가야 한다. 목록에 없는 옛 코드는 새 트리거가 있는 파일에 쓰지 않는다 |
| `opencrab/stores/sql_store.py`의 등록부 DDL과 `_configure_shared_connection` | 단일 파일의 공유 연결은 `PRAGMA foreign_keys=ON`을 켜고 확인한다. PostgreSQL `packs` 표에는 `incarnation` 열이 없다 | 단일 파일에서 외래 키를 거부 지점으로 쓸 수 있다. PostgreSQL에는 팩 세대 확인이 없다 |
| `opencrab/stores/pg_graph_store.py`의 `_run_graph_tx`, `_lock_graph_rows`, `opencrab/stores/_pg_uow.py` | PostgreSQL 그래프 쓰기는 트랜잭션 범위 advisory lock 하나로 직렬화하고, 노드 행과 엣지 행을 정해진 순서로 잠근다. 공통 작업 단위는 팩 세대를 검사하지 않는다 | PostgreSQL 판본 쓰기의 잠금 순서는 이 순서와 맞아야 한다 |
| `opencrab/pack/load.py`의 `incremental_finalize` | 라이브에 있고 이번 입력에 없는 노드, 청크, 노드 문서, 고아 벡터, 엣지를 삭제 후보로 둔다 | 입력에서 빠진 과거 판본이 지워질 수 있다(#808) |
| `opencrab/pack/move.py`, `opencrab/pack/fork_remap.py` | 이동은 단일 SQLite에서 고른 그래프 id를 기준으로 행을 모은다. fork는 기존 id에 접미사를 붙이고 정해진 참조 키(`REFERENCE_KEYS`)만 바꾼다 | 그래프 노드가 아닌 청크 id와 새 표의 참조는 지금의 이동과 fork가 따라가지 않는다 |
| `opencrab/stores/backup.py`, `opencrab/stores/single_restore.py` | SQLite 파일 단위로 백업하고 복원한다 | PostgreSQL의 일관 스냅숏과 복원은 #811이 정한다 |

결론: 지금 저장소에는 판본 식별자, 기록 이력, 유효 기간이 없다. 한 id에 행이 하나라서 과거 내용과 정정 전 인지 상태를 보존할 자리가 없다. 또 여러 쓰기와 삭제 경로가 같은 id의 행을 덮어쓰거나 지운다.

## 2. 결정 요약

- S-01. 기존 `node_id`는 바꾸지 않는다. 판본으로 관리하는 대상은 기존 id를 논리 대상 id(`logical_id`)로 쓴다. 기존 데이터에는 판본 행이 없으므로 모든 기존 행은 `not_applicable`이다(T-04, T-31).
- S-02. 식별은 네 층이다. 논리 대상, 판본, 내용 개정본, 기록 상태다(3절).
- S-03. 내용 개정본은 불변이다. 개정본 하나가 그래프 노드 하나, 본문 원문 행 하나, 청크 원문 행, 벡터 행, 그 노드에서 나가는 엣지를 소유한다. 개정본의 id가 이 행들의 id를 정하므로 판본끼리 섞이지 않는다. 개정본을 등록한 뒤에는 그 노드에서 나가는 엣지를 더하거나 바꾸거나 지울 수 없다(8절).
- S-04. 시간 메타데이터는 노드 속성에 넣지 않는다. 기록 상태 표에 둔다. 기존 노드와 엣지 digest의 정의는 바뀌지 않는다(12절).
- S-05. 기록 축은 저장소 공통의 단조 증가 순번(`seq`)으로 저장한다. 순번은 팩이 소유하지 않는다. 인지 시점 조회는 시각을 순번 경계로 바꾼 뒤 순번으로 거른다. `record_tx` 행은 COMMIT 직전에 최종 기록 시각으로 한 번만 넣고 바꾸지 않는다(5절).
- S-06. 기록 상태는 덮어쓰지 않는다. 정정은 현재 상태의 `recorded_to_seq`를 닫고 새 상태를 더한다. 같은 판본의 현재 상태는 하나다(7절).
- S-07. 같은 중첩 금지 단위의 확정 중첩은 트랜잭션을 확정하기 직전에 검사해 거부한다. 확정 중첩은 두 기간의 확정 포함 구간이 겹치는 경우다(4.3절, 9절).
- S-08. 판본은 논리 대상을 소유한 팩에만 쓴다. 판본 쓰기 트랜잭션 하나는 팩 하나만 쓴다(10절).
- S-09. 판본 쓰기는 공유 작업 단위(단일 SQLite 또는 공통 PG 작업 단위)에서만 허용한다. 저장소가 서로 다른 배치에서는 거부한다.
- S-10. 판본 쓰기 경로는 #809의 판본 선택과 #810의 후보 단계 시간 조건이 들어간 뒤에 연다. 그 전에 판본 행이 기존 검색에 섞여 나오면 T-32를 어긴다.
- S-11. 개정본이 소유한 행은 모든 쓰기 경로에서 바꾸거나 지울 수 없다. 표가 받는 곳은 트리거와 외래 키가 막는다. PostgreSQL 벡터 표도 일반 표이므로 트리거가 막는다. 트리거를 받지 않는 SQLite 가상 표(`vec0`)만 쓰기 함수와 검증 질의가 막는다(8.1절). 막는 동작의 예외는 팩 이동의 `pack_id` 변경(S-15)과 팩 삭제다.
- S-12. 판본 행이 있는 팩의 이동과 fork는 #808이 판본 구성 행을 따라가는 경로를 넣기 전까지 시작 전에 거부한다(10절). 오류는 `version_move_unsupported`, `version_fork_unsupported`다. 리드 재정으로 승인했다.
- S-13. PostgreSQL 판본 쓰기는 PostgreSQL에 팩 세대 확인이 들어간 뒤 연다(7.2절). 그 전에는 단일 SQLite만 판본 쓰기를 받는다. PostgreSQL 판본 쓰기는 시작에서 `version_write_unavailable`로 거부한다. 스키마와 판정식은 두 백엔드가 같다. 리드 재정으로 승인했다.
- S-12와 S-13은 결함을 열어 두지 않고 거부로 막는 단계 결정이다. 받아들임 기준을 낮추지 않는다. 해제 조건은 17절의 표에 있다.
- S-14. 논리 대상의 그래프 노드는 늘 있고, 그 노드의 `pack_id`는 `logical_targets.pack_id`와 같다. 외래 키와 트리거가 이를 강제한다. 그래서 다른 팩의 일반 노드 쓰기가 기존 노드 소유 검사에 걸린다(10.1절).
- S-15. 판본이 소유한 행(논리 대상 노드, 개정본 노드, 원문, 벡터, 내용 엣지)의 `pack_id`는 그 판본의 팩과 같은 값으로만 바꿀 수 있다. 그래서 이동은 논리 대상의 팩을 먼저 바꾼 뒤에만 구성 행을 옮긴다. 구성 행 하나만 옮기는 쓰기는 DB가 거부한다(8.1절, 10.2절).

## 3. 식별 계층

| 층 | 뜻 | 식별자 | 만드는 규칙 | 불변 여부 |
|---|---|---|---|---|
| 논리 대상 | 시간이 지나도 같은 것으로 보는 대상(예: 법 L의 제3조, 세션 사건 하나) | `logical_id` | 그래프 노드 id와 같다. 기존 노드면 그 `node_id`를 그대로 쓴다. 새 대상은 같은 트랜잭션에서 그래프 노드를 먼저 만든다(S-14). 새 대상의 id 규칙은 #808이 입력과 함께 정한다 | 바꾸지 않는다 |
| 판본 | 논리 대상의 한 내용 상태. 출처, 관할, 병행 판본 키에 속한다 | `version_id` | `"ver:"`와 SHA-256 앞 32자리 16진수. 입력은 아래 판본 키다 | 바꾸지 않는다 |
| 내용 개정본 | 판본 내용의 불변 스냅숏. 내용 오류 정정은 새 개정본이다 | `content_id` | `"vrev:"`와 SHA-256 앞 32자리 16진수. 입력은 `version_id`와 `content_digest`다 | 내용과 구성 행이 불변이다 |
| 기록 상태 | 판본의 한 기록 구간. 시간 메타데이터와 가리키는 내용 개정본을 담는다 | `(version_id, recorded_from_seq)` | 기록 순번이 정한다 | 닫는 것(`recorded_to_seq` 기록)만 허용한다 |

판본 키는 `(logical_id, jurisdiction, source_key, parallel_key, version_key)`다.

- `jurisdiction`은 관할이다. 유효 축이 없는 사건 기록은 빈 문자열이다.
- `source_key`는 출처다. 팩이 아니다. 한 팩에 출처가 여럿일 수 있다(E-08).
- `parallel_key`는 병행 판본 키다(#806 계약 2.2절). 적용 조건 객체를 `opencrab/common/graph_identity.py`의 `canonical_json_bytes`로 직렬화한 문자열이다. 병행 판본이 아니면 빈 문자열이다. 빈 문자열로 두어 동등 비교와 유일 제약에 NULL이 끼지 않게 한다.
- `version_key`는 같은 단위 안의 판본을 가르는 입력 이름(예: 개정 차수)이다. 수신 규칙은 #808이 정한다.

해시 입력은 노드 digest와 같은 방식으로 영역을 나눈다. 예를 들어 판본 id는 `sha256(b"opencrab.issue807.version.v1\0" + canonical_json_bytes(판본 키 객체))`의 앞 32자리다. 128비트를 쓰는 까닭은 모든 개정본 id가 한 그래프 키 공간을 나누기 때문이다. 같은 id에 다른 입력이 오면 `NodeIdentityConflict`와 같은 형태로 거부한다(`version_identity_conflict`).

`pack_id`는 id의 입력이 아니다. 그래서 팩 이동(#796)은 판본 id와 개정본 id를 바꾸지 않는다. fork는 논리 대상 id가 바뀌므로 판본 id와 개정본 id를 새 입력으로 다시 만든다(10.2절).

### 3.1 본문과 내용 digest

개정본은 정본 본문 하나를 가진다. 정본 본문은 청크로 나누기 전의 전체 원문 문자열이다. 본문은 `source_id = content_id`인 원문 행(역할 `body`)에 저장한다. 이것은 지금 `write_source`가 원문 하나에 `node_id = source_id`인 노드를 두는 모양과 같다. 청크는 역할 `chunk`인 원문 행이다.

- `body_digest`는 #806 계약 6절 `selected`의 내용 동일 판정 기준이다. 개정본 노드의 `node_type`, 내용 속성, 정본 본문의 바이트 digest(`strict_utf8_digest`)를 덮는다. 청크 분할은 덮지 않는다. 그래서 노드 속성이 같고 본문이 다른 두 출처는 다른 내용이고(`conflict`), 본문이 같고 청크 분할만 다른 두 출처는 같은 내용이다(`selected`).
- `content_digest`는 개정본의 정체다. `body_digest`의 입력에 더해 청크 본문 digest 목록(순서 포함)과 개정본 노드에서 나가는 엣지 집합을 덮는다. 엣지 집합은 `(relation, to_id, 엣지 내용 속성)`의 정렬 목록이다. 그래서 같은 본문을 다르게 나누거나 인용 대상만 바꾸어도 새 개정본이다. 개정본이 소유한 행은 만든 뒤에 바뀌지 않는다.
- 엣지 집합의 정본은 `graph_edges`의 실제 행이다. 별도 목록 표를 두지 않는다. 등록 뒤에는 트리거가 그 노드에서 나가는 엣지의 추가, 변경, 삭제를 막는다(8.1절).
- 식별 순서: `content_id`는 `content_digest`에서 나오지만 노드와 엣지는 그 id로 먼저 쓴다. 그래서 쓰기 함수는 입력에서 후보 `content_digest`와 후보 `content_id`를 계산하고 그 id로 행을 쓴다. 등록 직전에 같은 트랜잭션에서 저장된 노드 속성과 `from_id = content_id`인 실제 엣지 행을 다시 읽어 digest를 재계산한다. 후보와 다르면 트랜잭션을 되돌린다(`version_digest_mismatch`). 저장 과정이 숫자 표현이나 키를 바꾸는 경우도 이 재검증이 잡는다. 그래서 저장된 digest와 실제 행이 어긋나지 않는다.
- 내용 속성은 노드 속성에서 `id`, `node_id`, `pack_id`, `space`를 뺀 나머지다. 엣지 내용 속성은 엣지 속성에서 `from_id`, `relation`, `to_id`, `pack_id`를 뺀 나머지다. 빼는 값은 식별과 소유의 값이라서 출처나 팩마다 달라도 내용은 같다. 출처 이름은 판본 키에 있고 노드 속성에 넣지 않는다.
- 비교는 정규 JSON 바이트의 SHA-256 동등이다. 공백 정리, 유니코드 정규화, 대소문자 무시를 하지 않는다. 다르게 판정해 `conflict`를 내는 쪽이 같은 것으로 잘못 묶는 쪽보다 안전하다.

내용이 예전 개정본으로 돌아가면 같은 `content_digest`이므로 같은 `content_id`를 다시 가리킨다. 행을 새로 만들지 않는다.

## 4. 시간 값 저장

### 4.1 순간 값

- 비교 값은 UTC 마이크로초 정수(`*_us`)다. SQLite는 `INTEGER`, PostgreSQL은 `BIGINT`다. 두 백엔드의 비교가 같은 정수 비교다. 그래서 #806 계약 1절의 문자열 형식 혼재(`bind_value_for_timestamp`와 `datetime('now')`) 문제가 새 열에는 없다(T-10).
- 원래 표현은 `*_original` 열에 문자열로 그대로 둔다. 원래 오프셋, 날짜 표기, 원자료의 포함 종료 표기를 잃지 않는다(T-10, T-22).
- 정밀도는 `*_precision` 열에 `year`, `month`, `day`, `minute`, `second`, `microsecond` 가운데 하나로 둔다(T-14).
- 날짜 경계는 결과 단위의 관할 시간대(`result_units.time_zone`, IANA 이름)로 그 날짜 00:00의 UTC 순간을 계산해 `*_us`에 둔다(T-12, T-13, T-17). 월과 연 정밀도 경계는 그 단위의 첫 순간이다.
- `*_us`는 쓸 때 한 번 계산하고 그 자리에서 다시 계산하지 않는다. 쓸 때의 tzdata 판을 상태의 `attrs`에 남긴다. 이 판은 계산에 쓴 `tzdata` 패키지의 판이다(#982). tzdata가 과거 규칙을 고쳐 값이 달라지면 일반 시간 정정(7절)으로 새 기록 상태를 만든다. 그래서 저장된 경계는 tzdata 갱신으로 바뀌지 않는다. 재계산 대상을 찾는 명령은 #811이 정한다. 질의 쪽 날짜 값의 UTC 구간은 질의마다 계산하므로 tzdata 갱신으로 바뀔 수 있다. 그 재현은 5.4절이 정한다.
- 사건 시각은 정밀도 단위 전체의 구간이다(T-19). 그래서 `event_us`(단위의 시작)와 `event_end_us`(다음 단위의 시작)를 함께 둔다.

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
- `record_tx`: 확정된 기록 트랜잭션마다 행 하나. `seq`(기본 키)와 `recorded_us`(유일)다. 팩 열이 없다. 순번과 시각은 저장소 공통 이력이고 팩 삭제가 지우지 않는다. 행을 넣은 뒤에는 어떤 경로도 바꾸거나 지울 수 없다(8.1절).

기록 상태 행은 시각이 아니라 순번(`recorded_from_seq`, `recorded_to_seq`)을 가진다. 시각은 `record_tx`에서 얻는다. `record_tx(seq)`를 가리키는 모든 외래 키는 COMMIT 때 검사한다(`DEFERRABLE INITIALLY DEFERRED`, 두 백엔드 모두 지원).

### 5.2 순번과 시각의 배정

판본 쓰기 트랜잭션은 7.2절의 잠금 순서 안에서 아래 순서를 따른다.

1. 판본 표에 쓰기 전에 `record_clock` 행의 `last_seq`를 1 올려 다음 `seq`를 얻는다. PostgreSQL에서는 이 `UPDATE`의 행 잠금이 COMMIT까지 남는다. SQLite는 `BEGIN IMMEDIATE`가 이미 쓰기를 직렬화한다.
2. 판본 행을 쓴다. 이 행들은 아직 없는 `record_tx(seq)`를 가리킨다. 외래 키 검사가 COMMIT 때이므로 받아들여진다.
3. COMMIT 직전에 같은 시계 행에서 `recorded_us = GREATEST(이 순간의 서버 시각, last_recorded_us + 1)`을 계산해 `last_recorded_us`에 적는다. 그 `(seq, recorded_us)`로 `record_tx` 행을 한 번 넣는다. 잠금을 쥔 채 계산하므로 값은 엄격하게 증가한다. 서버 시계가 1번과 3번 사이에 뒤로 가도 앞선 기록보다 이른 값을 만들지 않는다(T-27).
4. COMMIT한다. 3번을 빠뜨린 트랜잭션은 지연 외래 키 검사가 거부한다.

이 순서의 성질은 아래와 같다.

- 같은 트랜잭션의 모든 변경은 같은 `seq`와 같은 기록 시각을 가진다(T-26).
- 순번 순서가 확정 순서다. PostgreSQL에서 다음 판본 쓰기는 앞 트랜잭션이 끝날 때까지 시계 행에서 기다린다. 그래서 어느 읽기 스냅숏에서도 보이는 순번은 처음부터 이어진 앞부분이다.
- 시각은 엄격하게 증가하므로 시각의 동률이 없다.
- 기록 시각은 서버가 붙인 값이다. 실제 COMMIT 순간과 같지 않다. 서버 시계가 뒤로 갔으면 서버 시각보다 늦을 수도 있다. 순서와 재현의 정본은 순번이다.
- 판본을 바꾸지 않는 트랜잭션은 시계 행을 잡지 않는다. 내용이 모두 멱등(T-42)이면 트랜잭션을 되돌리므로 순번을 쓰지 않는다.

### 5.3 인지 시점의 해석

- 현재 기록 경계 `H`는 읽기 스냅숏에서 보이는 가장 큰 `seq`다. 기록 축의 현재 순간 `now_r`은 `max(질의 시작 서버 시각, H의 recorded_us)`다. 서버 시계가 뒤로 가도 이미 확정된 기록이 현재 조회에서 빠지지 않는다.
- `known_at`을 생략하면 순번 경계는 `H`이고 응답의 `known_at`은 `now_r`이다.
- `known_at`을 주면 `known_at > now_r`일 때 `known_at_in_future`로 거부한다(T-33). 그렇지 않으면 순번 경계 `B = (recorded_us <= known_at인 가장 큰 seq)`다. 그런 행이 없으면 `B`는 0이고 어떤 기록 상태도 보이지 않는다.
- `B` 찾기는 `record_tx`에서 `recorded_us <= known_at`을 `recorded_us` 내림차순으로 하나만 읽는 질의다. 순번과 시각이 같은 순서이므로 그 행의 `seq`가 `B`다.

모드별 기록 축 거르기는 아래와 같다(#806 계약 5.1절).

| 모드 | 거르기 |
|---|---|
| 시점 조회, 현재 유효 조회 | `recorded_from_seq <= B AND (recorded_to_seq IS NULL OR recorded_to_seq > B)` |
| 시계열 조회 | 시점 조회와 같다. 판본이나 사건마다 상태 하나다 |
| 전체 이력 조회 | `recorded_from_seq <= B`인 모든 상태 |

기록 기간을 돌려주는 모든 모드에서 `recorded_to_seq > B`인 종료는 무한으로 보인다. 그래서 같은 `B`의 응답은 뒤의 정정으로 바뀌지 않는다. 예를 들어 E-03에서 t1의 B는 t2 정정 뒤에 같은 경계로 물어도 기록 기간 `[t1, 무한)`이다.

### 5.4 재현 보증

- 응답은 해석한 `known_at`과 함께 순번 경계 `B`와 `epoch`를 돌려준다(T-36에 덧붙임). 한 질의의 후속 페이지도 `B`를 고정해 쓴다(T-30에 덧붙임).
- 같은 `epoch`와 `B`로 다시 물으면, 지워지지 않은 팩의 대상은 같은 기록 상태를 본다. 팩 삭제는 그 팩의 판본 이력을 지우는 파괴 작업이라서 이 보증 밖이다. 지운 팩의 대상은 이후 질의에서 없다. 삭제 전에 받은 커서는 #809가 팩 세대로 무효화한다.
- 재현 보증은 순번 경계 기반이다. 시각만 다시 주는 질의는 보증하지 않는다. 결과가 다를 수 있는 경우는 둘이다. 하나는 앞 질의가 실행되는 동안 확정 직전이던 트랜잭션의 기록 시각이 `known_at` 이하인 경우다. 다른 하나는 앞 질의 뒤에 서버 시계가 뒤로 간 경우다. 예를 들어 마지막 기록이 10시이고 12시에 조회한 뒤 시계가 10시 30분으로 가면, 새 기록이 10시 30분을 받아 같은 `known_at = 12:00`에 새로 보인다. 기록 시각을 읽기마다 올리지 않는 한 이 경우를 막을 수 없다. 읽기가 시계 행에 쓰게 하는 비용이 크므로 막지 않는다. 재현이 필요한 호출자는 응답의 `B`를 쓴다.
- 날짜 `valid_at`의 UTC 구간은 질의 때 결과 단위의 관할 시간대 규칙으로 계산한다(T-13, T-34). 시간대 규칙이 과거 오프셋을 고치면 같은 날짜가 다른 UTC 구간이 되고, 예전 자정에 교체된 두 판본이 한 구간에 함께 들 수 있다. 그래서 응답은 결과 단위마다 해석한 UTC 구간 `[q0, q1)`과 tzdata 판을 돌려준다(T-36). 재현 보증은 `(epoch, B, 해석한 UTC 구간)`에 대한 것이다. 같은 날짜 문자열과 같은 `B`만 다시 주는 질의는 tzdata 판이 같을 때만 같은 결과를 낸다. 해석한 UTC 구간으로 다시 묻는 인자 형태는 #809가 정한다(커서에 담거나 별도 인자).
- 다른 `epoch`의 순번 경계는 거부한다. 복원 전 기록선의 순번은 복원 뒤 다른 트랜잭션을 가리킬 수 있다.

## 6. 스키마

아래는 두 백엔드에 공통인 열 구성이다. 정수는 SQLite `INTEGER`, PostgreSQL `BIGINT`다. JSON은 기존 `_sql_dialect.py`의 `json` 열 형식을 따른다(SQLite `TEXT`, PostgreSQL `JSONB`). 참과 거짓은 두 백엔드 모두 `0`과 `1`의 정수다. 같은 DDL이 두 백엔드에서 같은 거부를 내는지는 16절의 탐침으로 확인한다.

```sql
record_clock (id = 1 PRIMARY KEY, epoch TEXT NOT NULL, last_seq INT NOT NULL, last_recorded_us INT NOT NULL)

record_tx (seq INT PRIMARY KEY, recorded_us INT NOT NULL UNIQUE)

-- 아래에서 REFERENCES record_tx(seq)는 모두 DEFERRABLE INITIALLY DEFERRED다(5.1절).

logical_targets (
  logical_id TEXT PRIMARY KEY REFERENCES graph_nodes(node_id),    -- S-14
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
  content_digest TEXT NOT NULL, body_digest TEXT NOT NULL,
  first_recorded_seq INT NOT NULL REFERENCES record_tx(seq),
  UNIQUE (version_id, content_digest),
  UNIQUE (content_id, version_id))

content_sources (
  content_id TEXT NOT NULL REFERENCES content_revisions(content_id),
  ordinal INT NOT NULL CHECK (ordinal >= 0),
  role TEXT NOT NULL CHECK (role IN ('body', 'chunk')),
  source_id TEXT NOT NULL UNIQUE REFERENCES doc_sources(source_id),
  text_digest TEXT NOT NULL,                               -- 쓸 때의 본문 digest
  PRIMARY KEY (content_id, ordinal),
  CHECK ((role = 'body') = (ordinal = 0)))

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
  attrs JSON NOT NULL DEFAULT '{}',                         -- 원자료 날짜, 종료 사유 설명, tzdata 판
  PRIMARY KEY (version_id, recorded_from_seq),
  FOREIGN KEY (content_id, version_id) REFERENCES content_revisions(content_id, version_id),
  CHECK ...)                                                -- 아래 설명

state_evidence (
  version_id TEXT NOT NULL, recorded_from_seq INT NOT NULL,
  purpose TEXT NOT NULL CHECK (purpose IN ('valid_from', 'valid_to', 'end', 'basis', 'condition', 'event')),
  ordinal INT NOT NULL CHECK (ordinal >= 0),
  source_id TEXT NOT NULL REFERENCES content_sources(source_id),
  offset_bytes INT, length_bytes INT,
  PRIMARY KEY (version_id, recorded_from_seq, purpose, ordinal),
  FOREIGN KEY (version_id, recorded_from_seq) REFERENCES version_states(version_id, recorded_from_seq))

UNIQUE INDEX uq_version_states_current ON version_states(version_id) WHERE recorded_to_seq IS NULL
INDEX idx_version_states_content ON version_states(content_id)
INDEX idx_versions_pack ON versions(pack_id)
INDEX idx_state_evidence_source ON state_evidence(source_id)
```

`version_states`의 CHECK는 아래를 강제한다. 전체 문장은 탐침 스크립트(16절)의 `ddl`과 `_boundary_checks` 함수에 있다.

- `recorded_to_seq`는 NULL이거나 `recorded_from_seq`보다 크다.
- `never_effective`는 0이나 1이다. 1이면 유효 경계 둘이 NULL이고 `end_kind`가 `'never_effective'`이며 core가 없다. `end_kind`가 `'never_effective'`이면 `never_effective`가 1이다.
- core 두 열은 함께 NULL이거나 함께 값이고, 값이면 `core_from_us < core_to_us`다.
- `*_kind`가 `value`이면 `*_us`만 있다. `uncertain`이면 `*_us < *_hi_us`인 두 값이 있다. `unknown`과 `unbounded`이면 두 열이 NULL이다. `*_kind`가 NULL이면 `*_us`와 `*_hi_us`도 NULL이다.
- 사건 시각이 `value`이면 `event_us < event_end_us`인 두 값이 있다. `unknown`이나 NULL이면 두 열이 NULL이다.
- 두 유효 경계가 모두 `value`이면 시작이 종료보다 이르다(T-23, T-24).
- 필수 조건은 `IS NOT NULL`로 적는다. SQL CHECK는 결과가 NULL이면 통과시키기 때문이다.

표 밖의 검증은 쓰기 함수가 한다. 축 종류와 열의 대응(유효 축 대상의 상태에는 사건 열이 NULL, 사건 대상에는 유효 열이 NULL), 불확정과 미상 경계의 확정 역전(T-23, T-25), core 값 계산, `predecessor_version_id`가 같은 논리 대상의 판본인지다.

소속 조건은 두 가지로 나뉜다.

- 같은 논리 대상: 상태와 그 상태가 가리키는 개정본은 같은 판본에 속한다. 합성 외래 키 `(content_id, version_id)`가 강제한다. 판본은 논리 대상 하나에 속한다.
- 같은 팩: 근거(`state_evidence`)는 같은 팩의 어느 개정본 원문이든 가리킬 수 있다. 다른 논리 대상의 원문도 된다. 예를 들어 E-10에서 본문 조문의 상태는 같은 팩 부칙 조문의 원문을 근거로 가리킨다. 근거 원문의 판본 팩과 상태의 판본 팩이 같은지는 `state_evidence` INSERT 트리거가 검사한다(8.1절).

`state_evidence`는 시간 근거와 적용 조건 근거를 담는다(T-51, T-53, T-54, E-05, E-10). 근거는 판본 개정본이 소유한 원문 행만 가리킨다. 그래서 외래 키와 8.1절의 보호가 근거 원문의 삭제와 갱신을 막는다. 근거로 쓸 원자료(예: 부칙 조문)는 같은 팩의 판본 데이터로 먼저 적재한다. 근거가 논리 대상의 경계를 넘으므로 이동은 근거 참조의 닫힘을 검사한다(10.2절).

## 7. 쓰기 계약

### 7.1 작업별 저장 동작

| 작업 | 저장 동작 | 근거 |
|---|---|---|
| 새 판본 | `versions` 행, 필요하면 내용 개정본, 첫 상태 행을 더한다 | T-41 |
| 시간 정정 | 현재 상태를 닫고 같은 `content_id`를 가리키는 새 상태를 더한다. 원문과 벡터를 만들지 않는다 | T-26, T-41, E-03 |
| 내용 오류 정정 | 새 내용 개정본을 만들고, 현재 상태를 닫고 새 개정본을 가리키는 새 상태를 더한다. 이전 개정본의 행은 남는다 | T-41, E-12 |
| 같은 내용 재입력 | 새 상태의 `state_digest`가 현재 상태와 같으면 아무것도 쓰지 않는다 | T-42 |
| 판본 철회 | 현재 상태를 닫고 새 상태를 더하지 않는다. 닫은 순번 뒤의 인지 시점에서는 그 판본의 기록 상태가 없다 | T-41의 이력 보존 |
| 폐지와 만료 | 새 상태에 유효 종료, `end_kind`, 종료 근거(`state_evidence`)를 적는다 | T-53, E-05 |
| 시행 전 폐지 | 새 상태를 `never_effective`로 적는다. 근거 원자료를 `state_evidence`에, 그 날짜를 `attrs`에 둔다 | T-24, E-05 |
| 승계 | 새 판본 상태의 `predecessor_version_id`에 앞 판본을 적는다. 같은 논리 대상의 판본만 가리킨다 | 범위의 승계 표식 |
| 사건 추가 | 새 논리 대상(`axis_kind = 'event'`), 판본 하나, 내용 개정본 하나, 사건 시각이 있는 상태를 더한다 | T-40, E-12 |

- `state_digest`는 상태 행과 그 근거 행에서 기록 축 열(`recorded_from_seq`, `recorded_to_seq`)과 `state_digest` 자신을 뺀 나머지의 정규 JSON digest다. 정확한 멱등 키는 #808이 이 값을 바탕으로 정한다.
- 기록 상태 행에서 바꿀 수 있는 열은 `recorded_to_seq` 하나다. NULL에서 값으로 한 번만 바뀐다. 그 밖의 갱신과 삭제는 팩 삭제(10.3절)만 한다. 트리거가 이를 강제한다(8.1절).
- 판본 쓰기는 기존 원문, 노드 문서, 벡터, 그래프 행을 갱신하지 않는다. 새 id의 행만 만든다. 기존 행에서 바뀌는 것은 현재 상태의 `recorded_to_seq`와 `record_clock` 행뿐이다.

### 7.2 트랜잭션 순서와 잠금

판본 쓰기 단위 하나의 순서다.

1. 공유 작업 단위를 시작한다. SQLite는 `BEGIN IMMEDIATE`다.
2. 팩 세대를 확인한다. SQLite는 기존 `validate_pack_writes`다. PostgreSQL은 `packs` 행을 `FOR SHARE`로 잠그고 세대 값을 확인한다. 이 열은 지금 PostgreSQL에 없으므로 #808이 더한다(S-13).
3. PostgreSQL은 그래프 쓰기 advisory lock(`_run_graph_tx`와 같은 키)을 잡는다.
4. `record_clock` 행에서 순번을 얻는다(5.2절 1번).
5. 소유 검사(10.1절)를 한다. 새 논리 대상이면 그래프 노드를 먼저 쓰고 `logical_targets` 행을 쓴다(S-14).
6. 내용 개정본이 새로우면 아래 순서로 쓴다. 임베딩은 지금의 `load_chunks`처럼 트랜잭션 밖에서 미리 계산한다.
   1. 개정본 그래프 노드와 노드 문서.
   2. 그 노드에서 나가는 엣지. 개정본 등록 전이므로 엣지 INSERT 트리거가 받는다.
   3. 청크마다 벡터, 그다음 원문. 지금의 `load_chunks` 원자 단위와 같은 순서다.
   4. 저장된 노드와 실제 엣지 행으로 `content_digest`를 재계산해 후보와 대조하고(3.1절) `content_revisions`와 `content_sources`를 쓴다. 이 등록 뒤에는 위 행들이 보호된다. 등록 INSERT 트리거가 엣지 끝점과 개정본 노드의 팩을 검사한다(8.1절).
7. 현재 상태를 닫고 새 상태와 근거를 더한다.
8. 바뀐 결과 단위마다 중첩 검사를 한다(9절).
9. 기록 시각을 정하고 `record_tx`를 넣은 뒤(5.2절 3번) COMMIT한다.

잠금 순서는 `packs` 행, 그래프 advisory lock, 시계 행, 새 행이다. 새 행 안에서는 벡터, 원문 순서다. PostgreSQL 팩 삭제는 `packs` 행을 `FOR UPDATE`로 먼저 잡아야 이 순서와 대기 순환이 생기지 않는다. 기존 그래프 쓰기는 advisory lock을 먼저 잡고 시계 행을 잡지 않는다. 기존 청크 적재(`load_chunks`)는 advisory lock을 잡지 않고 벡터, 원문 순서로 쓴다.

판본 쓰기는 기존 행을 갱신하지 않는다. 그래도 기존 청크 적재와 같은 새 id를 동시에 쓰면 두 트랜잭션이 고유 키에서 서로를 기다릴 수 있다. 두 쓰기가 같은 id를 다른 순서로 쓰면 한쪽은 원문 키를, 다른 쪽은 벡터 키를 쥐고 서로 기다린다. 그래서 판본 쓰기는 기존 청크 적재와 같은 벡터, 원문 순서를 쓴다. 같은 순서이면 단일 id에서 뒤의 쓰기는 첫 행에서 기다리고 아무 행도 쥐지 않는다. 앞 쓰기가 확정된 뒤 뒤 쓰기의 결과는 쓰는 방식에 따라 다르다. 판본 쓰기의 INSERT는 고유 키 위반으로 끝나고, 쓰기 함수는 그 id를 다시 읽어 소유 검사(10.1절)를 다시 한다. 기존 적재의 upsert(`ON CONFLICT DO UPDATE`)는 갱신으로 바뀌고, 앞 쓰기가 개정본을 등록했으면 8.1절의 보호 트리거가 그 갱신을 거부한다. 판본 쓰기의 개정본 id는 내용에서 계산한 `vrev:` id이므로 정상 적재와 겹치는 경우는 소유 충돌로 거부한다. 탐침의 `[pg-lock]` 사례가 단일 id에서 같은 순서의 무순환과 반대 순서의 순환을 확인한다.

여러 청크를 한 트랜잭션에 쓰면 단일 id 순서만으로는 부족하다. 기존 적재는 배치의 벡터를 입력 순서로 모두 쓴 뒤 원문을 쓴다. 판본 쓰기가 X를, 기존 적재가 Y를 먼저 잡고 서로 나머지를 요구하면 대기 순환이 생긴다. 복수 id의 공통 잠금 순서(예: id 정렬 순서)나 경쟁 쓰기의 직렬화는 #808이 정한다. 역순 복수 id와 실제 upsert를 쓰는 대조 시험을 S-13 해제 시험에 포함한다(17절). 이 순환은 PostgreSQL이 교착으로 검출해 한쪽을 되돌리므로 잘못된 데이터를 확정하지 않는다.

## 8. 판본 하나에 묶이는 행

| 행 | 키 | 판본과 묶는 방법 |
|---|---|---|
| 개정본 그래프 노드 | `node_id = content_id` | `content_revisions.content_id`가 외래 키로 가리킨다 |
| 노드 문서와 노드 BM25 색인 | `(space, content_id)` | 노드 id를 따른다 |
| 본문 원문 | `source_id = content_id` | `content_sources`(역할 `body`, 순번 0) |
| 청크 원문 | `source_id = content_id + "#" + ordinal` | `content_sources`(역할 `chunk`). 청크 메타데이터에 `content_id`를 둔다 |
| 원문 FTS(SQLite), 원문 GIN 색인(PostgreSQL) | 원문 `source_id` | 원문 행을 따른다 |
| 벡터 | `node_id = 원문 source_id` | 원문 행과 같은 id다 |
| 내용에서 나온 엣지 | `from_id = content_id` | 등록 뒤 트리거가 이 출발 id의 엣지 집합을 고정한다. 도착은 같은 팩의 논리 대상 id다. 특정 판본을 가리켜야 하면 도착이 같은 팩의 `content_id`다 |
| 원문 locator(근거) | `source_id = 원문 id` | 원문이 개정본 하나에 속하고 본문이 불변이므로 locator가 `stale`이 되지 않는다 |
| 시간 근거와 적용 조건 | `state_evidence.source_id` | 외래 키가 개정본 원문을 가리킨다 |

- 논리 대상의 그래프 노드는 늘 있고(S-14) 판본과 무관한 속성만 둔다. 논리 대상 사이의 구조 엣지(예: 법과 조문)는 지금처럼 논리 대상 id끼리 잇는다. 이 엣지에는 유효 축이 없다(`not_applicable`).
- 엣지에는 독자적인 기록 상태 표를 두지 않는다. 내용에서 나온 엣지의 시간은 출발 개정본을 가리키는 상태의 시간이다. 독립된 시간을 가진 관계는 그 관계를 논리 대상으로 만든다.
- 원문 id는 `NODE_ID_COLUMN_LIMIT`(`opencrab/pack/fork_remap.py`) 안에 든다. 접두사와 32자리 16진수와 순번뿐이다. 그래서 `_node_leg_skipped`의 긴 id 예외에 걸리지 않는다.

### 8.1 개정본 행의 보호

S-11, S-14, S-15의 강제 방법이다. 보호 대상은 `content_revisions`의 개정본 노드, 그 노드에서 나가는 엣지, `content_sources`가 가리키는 원문과 같은 id의 벡터, `logical_targets`의 논리 대상 노드다. 표에서 "판본 팩"은 그 행을 소유한 판본의 `versions.pack_id`이고, 논리 대상 노드는 `logical_targets.pack_id`다.

| 대상 | 막는 것 | 허용하는 것 | 방법 |
|---|---|---|---|
| `doc_sources` | 보호 행의 `source_id`, `text` 변경, `metadata`의 `pack_id` 밖 키 변경(R12), 삭제. `pack_id`를 판본 팩이 아닌 값으로 바꾸기 | `pack_id`를 판본 팩으로 바꾸기(팩 이동) | 트리거. 삭제는 외래 키도 막는다 |
| `doc_source_integrity` | 보호 행의 변경, 삭제 | 없음 | 트리거 |
| `graph_nodes`(개정본 노드) | `node_id`, `node_type`, `space_id`, `pack_id` 밖 속성 변경, 삭제. `pack_id`를 판본 팩이 아닌 값으로 바꾸기 | `pack_id`를 판본 팩으로 바꾸기 | 트리거. 삭제는 외래 키도 막는다 |
| `graph_nodes`(논리 대상 노드) | `pack_id`를 `logical_targets.pack_id`가 아닌 값으로 바꾸기, 삭제 | 판본과 무관한 속성 변경 | 트리거. 삭제는 외래 키(`logical_targets.logical_id`)가 막는다 |
| `graph_edges` | 등록된 개정본 노드에서 나가는 엣지의 INSERT(단건과 일괄), 키 열과 끝점 유형 열과 `pack_id` 밖 속성 변경, 삭제, `pack_id`를 판본 팩이 아닌 값으로 바꾸기. 끝점 노드 삭제와 유형 변경의 연쇄 갱신과 삭제도 여기에 걸린다(R12) | `pack_id`를 판본 팩으로 바꾸기 | 트리거 |
| `content_revisions` INSERT | 개정본 노드의 팩이 판본 팩과 다름. 나가는 엣지의 도착 노드가 없거나 다른 팩이거나, 엣지의 팩이 판본 팩과 다름 | 같은 팩의 끝점 | 등록 트리거 |
| `logical_targets` INSERT | 같은 id 그래프 노드의 팩이 `pack_id`와 다름. 그래프 노드가 없음 | 같은 팩의 노드 | 트리거와 외래 키 |
| `state_evidence` INSERT | 근거 원문의 판본 팩이 상태의 판본 팩과 다름 | 같은 팩의 다른 논리 대상 원문 | 트리거 |
| `doc_nodes` | 보호 노드 문서의 `node_type`, `pack_id` 밖 속성 변경, 삭제. `pack_id`를 판본 팩이 아닌 값으로 바꾸기 | `pack_id`를 판본 팩으로 바꾸기 | 트리거 |
| `version_states` | `recorded_to_seq` 밖의 열 변경, 닫힌 값의 변경, 삭제 | NULL인 `recorded_to_seq`에 값 쓰기 | 트리거 |
| `content_revisions`, `content_sources`, `state_evidence` | 변경, 삭제 | 팩 삭제의 삭제 | 트리거 |
| `content_sources`, `state_evidence` INSERT | 앞 트랜잭션이 만든 개정본에 구성 원문 추가, 앞 트랜잭션이 만든 상태에 근거 추가 | 개정본이나 상태를 만든 트랜잭션 안의 추가 | 트리거. 개정본의 `first_recorded_seq`나 상태의 `recorded_from_seq`가 지금 쓰기의 순번(시계 행의 `last_seq`)과 같아야 한다 |
| `record_tx` | 변경, 삭제 | 없음. 팩 삭제도 지우지 않는다 | 트리거 |
| PostgreSQL 벡터 표 | 보호 원문 id 행의 임베딩, 문서, `pack_id` 밖 메타데이터 변경, 삭제(id 삭제, 컬렉션 전체 삭제 포함). `pack_id`를 판본 팩이 아닌 값으로 바꾸기 | `pack_id`를 판본 팩으로 바꾸기 | 트리거. 일반 표이므로 걸 수 있다 |
| SQLite 벡터(`vec0`) | PostgreSQL 벡터 표와 같다 | 같다 | 벡터 쓰기 함수와 직접 메타데이터 갱신 경로의 보호 id 검사. `vec0`에는 트리거를 걸 수 없다. 검증 질의가 벡터 문서와 원문 본문의 불일치를 센다 |
| 원문 FTS, 노드 BM25 색인 | 보호 원천과 다른 내용 | 재구축 | 파생 색인이다. 재구축은 보호 원천에서만 한다 |

- SQLite `vec0`에서 보호 id 검사를 거쳐야 하는 경로는 벡터 upsert와 삭제 함수(`sqlite_vec_store.py`), 고아 벡터 삭제(`incremental_finalize`), 그리고 `pack/load.py`의 `_vec_meta_update`가 벡터 메타데이터를 직접 갱신하는 경로다. 같은 증분 경로의 원문 메타데이터 재작성(`rewrite_source_metadata`)은 `doc_sources` 트리거가 막는다. 이 목록은 #808이 쓰기 경로 목록 시험(`tests/test_write_sink_inventory.py`와 같은 방식)으로 고정한다. 새 경로가 생기면 그 시험이 실패한다.
- 팩 삭제(10.3절)는 판본 표 행을 먼저 지운다. 그 뒤에는 원문과 노드가 더 이상 보호 대상이 아니므로 기존 삭제가 그대로 동작한다. 판본 표 행의 삭제를 허용하는 조건은 같은 트랜잭션의 팩 삭제 표식이다. SQLite는 기존 `pack_delete_operations`의 진행 중 행으로, PostgreSQL은 #808이 정하는 삭제 표식으로 판정한다.
- 트리거 문장은 방언마다 다르다. SQLite는 `RAISE(ABORT, ...)`와 `json_remove`를, PostgreSQL은 트리거 함수와 `(jsonb - 'pack_id')::text`를 쓴다. 판정 조건은 같다. 탐침은 두 방언의 트리거를 한 규칙 목록(`_rules`)에서 만든다.
- 보호 비교는 digest가 구별하는 차이를 모두 잡아야 한다. digest는 정규 JSON 바이트이므로 `1`과 `1.0`이 다르다. PostgreSQL JSONB의 `=`와 `IS DISTINCT FROM`은 두 숫자를 같게 본다. 그래서 PostgreSQL 트리거는 `pack_id`를 뺀 JSONB를 텍스트로 바꿔 바이트로 비교한다. JSONB 텍스트 표현은 숫자의 소수 자릿수를 보존하고 키를 정렬한다. SQLite의 `json_remove` 결과도 숫자의 원래 표기를 보존하는 텍스트다. 기존 그래프 갱신(`update_node`, `update_edge`)의 digest 검사를 통과한 `1`에서 `1.0`으로의 변경도 이 트리거가 거부한다. 트리거 안에서 digest를 다시 계산하는 방법은 방언마다 정규 JSON 구현이 필요해 택하지 않았다. 탐침의 B1 사례가 두 방언에서 노드와 엣지의 `1`에서 `1.0`으로의 변경 거부, 같은 표현 재기록의 수용, JSONB `=`의 누락을 확인한다.
- 판본 구성 행의 메타데이터와 속성에는 팩 이름 태그 `source`를 쓰지 않는다. 출처는 `versions.source_key`에 있다. 그래서 기존 이동의 `_retag`가 판본 구성 행에서 바꾸는 키는 `pack_id`뿐이고, `pack_id` 밖 변경 금지와 충돌하지 않는다. 판본 쓰기 경로는 `normalize.transform_chunk_meta`의 `source` 태그를 넣지 않는다(#808).
- S-15는 구성 행이 바뀔 때만 검사한다. `logical_targets.pack_id`만 바꾸고 확정하면 구성 행 트리거는 실행되지 않는다. 그래서 #808의 이동은 확정 직전에 구성 행과 근거의 팩 불일치가 0인지 검증 질의(16.2절)로 확인한다. 또 단일 파일의 `_require_unshadowed_storage`는 보호 표를 참조하는 CASCADE 동작을 거부하므로, `versions`의 `ON UPDATE CASCADE` 합성 외래 키를 그 허용 목록에 정확한 이름과 문장으로 넣는다.
- 팩 일치 트리거(S-15)는 행 하나의 `pack_id`를 판본 팩과 비교한다. 그래서 정상 이동은 `logical_targets.pack_id`를 먼저 바꾸고(`ON UPDATE CASCADE`가 `versions.pack_id`를 따라 바꾼다) 그다음 구성 행을 옮긴다. 이 순서를 어긴 이동과 구성 행 하나만 옮기는 쓰기는 거부된다.
- 단일 파일의 `_require_unshadowed_storage`는 보호 표의 트리거를 이름과 문장으로 대조한다. 새 트리거를 그 기대 목록에 넣는다. 이 목록을 모르는 옛 코드는 새 트리거가 있는 파일에 쓰기를 시작하지 않는다(12.1절).
- `incremental_finalize`의 노드, 청크, 노드 문서, 고아 벡터, 엣지 삭제 후보에서 보호 행을 빼는 것은 #808이다. 트리거는 빠뜨린 경로를 막는 마지막 지점이다.

## 9. 중첩 금지 단위와 결과 단위

- 중첩 금지 단위는 `(logical_id, jurisdiction, source_key, parallel_key)`다(#806 계약 2.2절). 결과 단위는 `(logical_id, jurisdiction)`이고 `result_units` 행 하나다.
- 경과조치는 병행 판본 키가 아니다. 적용 조건 근거다(T-54, E-10). 그래서 E-10의 A와 B는 같은 중첩 금지 단위다.
- 중첩 검사는 그 트랜잭션이 바꾼 결과 단위마다 확정 직전에 한 번 한다. 현재 상태(`recorded_to_seq IS NULL`)이고 core가 있는 행을 중첩 금지 단위별로 core 시작 순으로 놓는다. 앞 행들의 core 끝 최댓값이 다음 행의 core 시작보다 크면 확정 중첩이다. 이 질의는 창 함수 하나다(탐침의 `overlap`).
- 확정 직전에 검사하므로 한 트랜잭션 안에서 두 판본의 경계를 함께 옮기는 정정(E-03)은 중간에 생긴 겹침 때문에 거부되지 않는다.
- 과거 상태끼리는 검사하지 않는다. 과거 상태는 쓸 때 검사를 받았다. 그래도 읽기에서 같은 단위의 확정 후보가 둘 이상이면 #806 계약 6절대로 `conflict`와 무결성 경고를 낸다.
- 다른 출처나 다른 병행 판본 키의 판본은 겹쳐도 쓰기가 받는다(E-08, E-10b). 내용 비교는 읽기에서 `body_digest`로 한다.
- 결과 단위의 관할 시간대는 `result_units.time_zone` 하나다. 같은 결과 단위의 날짜 값은 모두 이 시간대로 해석한다(T-34).

## 10. 소유와 팩 경계

### 10.1 쓰기의 소유 검사

- 논리 대상은 팩 하나가 소유한다(`logical_targets.pack_id`). 같은 id의 그래프 노드가 늘 있고 그 `pack_id`가 같다(S-14). 두 쓰기 순서 모두 막힌다.
  - 논리 대상을 먼저 등록하면, 그 뒤 다른 팩의 일반 노드 쓰기는 기존 `node_identity_conflict`(그래프 축과 id 축)에서 거부된다. 쓰기 게이트를 거치지 않는 갱신도 8.1절의 논리 대상 노드 트리거가 거부한다.
  - 다른 팩의 노드가 먼저 있으면, `logical_targets` INSERT 트리거가 거부한다.
- 판본은 논리 대상의 팩에 속한다. 합성 외래 키 `(logical_id, pack_id)`가 이를 강제한다. 다른 팩이 남의 논리 대상에 판본을 쓰면 외래 키 위반으로 거부된다.
- 새 행의 자리마다 기존 검사를 쓴다. 개정본 노드와 논리 대상 노드는 `node_identity_conflict`, 본문과 청크 원문은 `source_identity_conflict`, 내용 엣지는 `edge_identity_conflict`다. 쓰기 게이트의 `stamp`가 `pack_id`를 넣는다.
- `edge_identity_conflict`는 기존 엣지 키만 본다. 그래서 내용 엣지에는 지금의 `OntologyBuilder`처럼 도착 끝점 검사(`resolved_endpoint`)도 쓴다. 도착 노드가 있어야 하고, 유형이 쓰기 함수가 해석한 유형과 같아야 하며, 팩이 판본 팩과 같아야 한다. 특정 판본을 가리키는 엣지의 도착은 같은 팩의 `content_id`여야 한다. DB는 등록 트리거로 존재와 팩을 다시 검사한다(8.1절). 유형 검사는 쓰기 함수만 한다.
- `predecessor_version_id`는 같은 논리 대상의 판본만 가리킨다. 쓰기 함수가 검사한다. `state_evidence`는 같은 팩의 개정본 원문을 가리킨다(6절). DB 트리거가 검사한다.
- 팩 하나가 소유한 같은 실제 대상을 다른 팩이 다루는 경우(팩 사이 판본 비교)는 이 단계의 범위 밖이다. 기존 별칭과 중복 후보(`opencrab/ontology/identity.py`) 위에서 따로 설계한다.
- 읽기 범위는 `versions.pack_id`와 기존 읽기 범위(`opencrab/pack/read_scope.py`)로 거른다.

### 10.2 이동과 fork

판본 행이 있는 팩의 이동과 fork는 #808이 아래 규칙을 구현하기 전까지 거부한다(`version_move_unsupported`, `version_fork_unsupported`). 판본 행이 없는 팩은 지금처럼 동작한다.

거부 지점은 셋이다. 시작 전 검사만으로는 이미 진행 중인 이동을 막지 못한다. `pack/move.py`는 배치마다 쓰기 잠금과 트랜잭션을 다시 잡고, 이동 원장은 파일이라서 판본 쓰기가 볼 수 없기 때문이다.

1. 시작 전 검사: 원본이나 대상 팩에 판본 행이 있으면 거부한다.
2. 배치 검사: 각 변경 배치의 잠금과 트랜잭션 안에서 그 배치가 고른 id가 판본 소유 행(`logical_targets`, `content_revisions`, `content_sources`)에 있는지 다시 본다. 있으면 그 배치를 되돌리고 `version_move_unsupported`로 멈춘다. 재개와 역방향 이동도 같은 배치 경로를 쓰므로 같은 검사를 거친다. 멈춘 이동은 판본 행이 생긴 대상을 건드리지 않은 상태로 남고 백업에서 복구할 수 있다.
3. DB: 배치 검사를 빠뜨려도 S-15의 팩 일치 트리거가 판본 소유 행만 옮기는 쓰기를 거부한다. 예를 들어 앞 배치가 고른 일반 노드 L에 판본이 등록된 뒤 다음 배치가 L의 그래프 노드만 옮기면, 논리 대상 노드 트리거가 거부한다.

단일 SQLite fork는 #844 전까지 전체를 거부했다("single SQLite fork is not yet supported"). #844가 이 제한을 풀었다. 판본 유무 검사와 원본 수집은 같은 읽기 트랜잭션(같은 스냅숏)에서 한다(`pack/fork.py`의 `_ReadSnapshot`, `versions/fork.py`).

PostgreSQL fork는 지금 동작한다. 원본의 그래프, 원문, 벡터를 수집해 새 id로 대상 팩에 쓴다. 원본 보호 행을 바꾸지 않으므로 8.1절의 트리거가 막지 못한다. 판본을 모르는 fork는 판본 표 행 없이 개정본 노드와 원문을 복사하고, 청크 메타데이터의 `content_id`는 `fork_remap.REFERENCE_KEYS`에 없어 원본 팩의 개정본 id로 남는다. 원본 팩을 지우면 그 참조가 끊어진다. 그래서 PostgreSQL에 판본 행이 생기는 시점, 즉 S-13 해제의 전제로 아래를 둔다.

- 판본을 모르는 옛 fork 코드의 진입을 막는다. 판본 표가 있는 저장소에서는 판본을 인식하는 버전의 fork만 실행한다. 배치 방법(버전 표식 확인이나 배치 순서)은 #811이 정한다.
- 판본을 인식하는 PostgreSQL fork도 S-12 fork 해제 전에는 판본 행이 있는 팩을 `version_fork_unsupported`로 거부한다. 판본 유무 검사와 수집은 같은 스냅숏에서 한다.
- S-12 fork 해제 때는 `fork_remap`이 청크 메타데이터의 `content_id`와 판본 참조 키를 대응표로 다시 쓴다.

해제 뒤의 규칙은 아래와 같다.

- 이동 대상은 논리 대상 단위다. 논리 대상 하나를 고르면 그 판본, 개정본, `content_sources`의 원문, 벡터, 개정본 노드에서 나가는 엣지, 개정본 노드의 노드 문서를 모두 함께 옮긴다. 일부만 옮기는 선택은 거부한다.
- 이동은 `logical_targets.pack_id`를 먼저 바꾸고 `ON UPDATE CASCADE`가 `versions.pack_id`를 따라 바꾼다. 그다음 논리 대상 노드, 원문, 벡터, 노드, 엣지의 `pack_id`를 기존 이동 경로가 바꾼다. 8.1절의 트리거는 판본 팩으로의 `pack_id` 변경만 허용한다.
- 근거 참조의 닫힘: 근거는 같은 팩의 다른 논리 대상 원문을 가리킬 수 있다(6절). 그래서 이동은 고른 논리 대상 집합의 경계를 넘는 근거를 과거 상태까지 포함해 양방향으로 센다. 고른 대상의 상태가 고르지 않은 대상의 원문을 가리키거나, 고르지 않은 대상의 상태가 고른 대상의 원문을 가리키면 그 대상을 함께 고르라는 오류로 거부한다(`version_move_evidence_crossing`). 같은 검사를 배치마다 한다. 탐침의 `crossing_evidence`가 이 질의다.
- 그래프 digest는 저장하지 않고 속성에서 계산하므로 이동 뒤 노드와 엣지 digest는 새 `pack_id`로 다시 계산된다. 개정본 표는 `pack_id`를 뺀 `content_digest`만 저장하므로 이동의 영향을 받지 않는다.
- 이동 전 locator는 `pack_id`가 다르므로 `source_not_found`가 된다. 이것은 지금의 이동과 같은 동작이다. #808은 이동 보고에 옛 locator가 무효가 된다는 사실을 적는다.
- `record_tx`는 팩 소유가 아니므로 이동이 건드리지 않는다. 한 순번을 공유한 두 대상 가운데 하나만 옮겨도 순번은 그대로다.
- fork는 원본 팩의 현재 상태만 새 팩의 새 기록으로 복사한다. 새 기록의 순번과 시각은 fork 트랜잭션의 것이다(T-02). 원본의 과거 기록 시각을 옮기지 않는다. 원본의 판본 id와 순번 경계는 새 판본 상태의 `attrs`에 출처로 남긴다.
- fork는 논리 대상 id의 대응표로 판본 키를 다시 만들고 판본 id, 개정본 id, 원문 id를 다시 계산한다. 개정본 노드에서 나가는 엣지의 도착 id와 `state_evidence`, `predecessor_version_id`도 같은 대응표로 바꾼다. 대응표에 없는 참조가 남으면 fork를 거부한다.

### 10.3 팩 삭제

- 팩 삭제는 그 팩의 판본 이력까지 지운다. 같은 트랜잭션에서 `state_evidence`, `version_states`, `content_sources`, `content_revisions`, `versions`, `result_units`, `logical_targets` 순서로 지운 뒤 기존 삭제(원문, 벡터, 개정본 노드와 그 엣지, 논리 대상 노드)를 한다. 외래 키가 이 순서를 강제한다.
- 같은 팩 조건(6절, 10.2절)이 지켜지면 다른 팩의 근거가 지우는 팩의 원문을 가리키지 않는다. 그래서 근거 외래 키가 팩 삭제를 막는 경우는 무결성 위반이 이미 있을 때뿐이다. 그때 삭제는 외래 키 오류로 되돌아간다.
- `record_tx`와 `record_clock`은 지우지 않는다. 그래서 순번이 이어지고 다른 팩의 기록은 그대로다.
- 지운 이력의 복구 경로는 백업이다(#811). 삭제가 재현 보증에 주는 영향은 5.4절에 있다.

## 11. 거부 지점

#807 받아들임 기준 4의 거부 지점이다. "DB"는 표의 제약이나 트리거가 거부한다는 뜻이고 두 백엔드가 같은 거부를 낸다.

| 잘못된 쓰기 | 거부 지점 | 오류 |
|---|---|---|
| 같은 중첩 금지 단위의 확정 중첩 | 확정 직전 중첩 검사 | `version_period_overlap` |
| 확정 역전 기간, 빈 기간 | 쓰기 함수, value끼리는 DB CHECK도 | `invalid_period_reversed`, `invalid_period_empty` |
| 판본 하나에 현재 상태가 둘 | DB 부분 유일 색인 | 무결성 오류 |
| 상태가 다른 판본의 개정본을 가리킴 | DB 합성 외래 키 `(content_id, version_id)` | 무결성 오류 |
| 없는 판본, 개정본, 순번, 원문을 가리킴 | DB 외래 키 | 무결성 오류 |
| 근거가 개정본 원문이 아닌 원문을 가리킴 | DB 외래 키 `state_evidence.source_id` | 무결성 오류 |
| 개정본 원문의 본문과 메타데이터 변경, 삭제(증분 마감, 재적재 포함) | DB 트리거와 외래 키 | `version_content_immutable` |
| 개정본 노드, 노드 문서, 내용 엣지의 변경과 삭제(끝점 노드 삭제와 유형 변경의 연쇄 포함) | DB 트리거 | `version_content_immutable` |
| 등록된 개정본 노드에서 나가는 새 엣지(단건, 일괄) | DB 트리거 | `version_content_immutable` |
| 보호 노드와 엣지 속성의 숫자 표현 변경(예: `1`에서 `1.0`) | DB 트리거(PostgreSQL은 텍스트 바이트 비교) | `version_content_immutable` |
| 저장된 행의 digest가 입력의 후보 digest와 다름 | 쓰기 함수의 등록 직전 재검증 | `version_digest_mismatch` |
| 앞 트랜잭션의 개정본에 원문 추가, 앞 트랜잭션의 상태에 근거 추가 | DB 트리거 | `version_content_immutable`, `version_history_immutable` |
| 판본을 모르는 옛 fork의 판본 팩 복사(PostgreSQL) | S-13 해제 전제: 옛 fork 진입 차단(10.2절) | 배치 조건(#811) |
| 개정본 원문의 벡터 변경과 삭제 | PostgreSQL은 DB 트리거, SQLite `vec0`는 벡터 쓰기 함수와 직접 갱신 경로 | `version_content_immutable` |
| 닫힌 기록 상태, 개정본 표, 근거 표의 변경과 삭제 | DB 트리거 | `version_history_immutable` |
| 확정된 `record_tx` 행의 변경과 삭제 | DB 트리거 | `version_history_immutable` |
| `record_tx` 행 없이 확정 | DB 지연 외래 키(COMMIT 때) | 무결성 오류 |
| 판본 팩이 논리 대상 팩과 다름 | DB 합성 외래 키 `(logical_id, pack_id)` | 무결성 오류 |
| 논리 대상 노드가 없거나 다른 팩임(등록 때) | DB 외래 키, `logical_targets` INSERT 트리거 | 무결성 오류, `version_owner_mismatch` |
| 등록 뒤 다른 팩이 논리 대상 노드를 씀, 논리 대상 노드 삭제 | 쓰기 게이트 `node_identity_conflict`, DB 트리거와 외래 키 | 기존 소유 충돌 오류, `version_owner_mismatch` |
| 판본 소유 행 하나만 다른 팩으로 옮김(이동 배치 사이의 판본 등록 포함) | DB 팩 일치 트리거(S-15) | `version_owner_mismatch` |
| 내용 엣지의 도착 노드가 없거나 다른 팩임 | 쓰기 함수 `resolved_endpoint`, DB 등록 트리거 | 기존 소유 충돌 오류, `version_edge_endpoint_mismatch` |
| 근거가 다른 팩의 원문을 가리킴 | DB `state_evidence` INSERT 트리거 | `version_owner_mismatch` |
| 이동 선택의 경계를 넘는 근거 | 이동의 시작과 배치 검사 | `version_move_evidence_crossing` |
| 이동이 한 팩에 원본 논리 대상과 그 fork 사본을 함께 둠 | 이동의 시작과 배치 검사(#808 계약 11.2절) | `version_move_fork_lineage_conflict` |
| 개정본 노드, 원문, 엣지를 남의 팩 자리에 씀 | 쓰기 게이트 `node_identity_conflict`, `source_identity_conflict`, `edge_identity_conflict` | 기존 소유 충돌 오류 |
| `recorded_to_seq`가 시작보다 이르거나 같음 | DB CHECK | 무결성 오류 |
| `never_effective`와 유효 기간, 종료 사유의 불일치 | DB CHECK | 무결성 오류 |
| 클라이언트가 기록 시각이나 순번을 보냄 | 쓰기 함수(입력에 그 필드가 없다) | `recorded_time_not_client_settable` |
| 같은 판본 id에 다른 판본 키 | 쓰기 함수 | `version_identity_conflict` |
| 저장소가 공유 작업 단위가 아님, PostgreSQL 팩 세대가 없음 | 쓰기 함수 시작 | `version_write_unavailable` |
| 판본 행이 있는 팩의 이동과 fork | 작업 시작 전 검사, 이동 배치 검사(10.2절) | `version_move_unsupported`, `version_fork_unsupported` |

새 오류 이름은 후보다. #808이 응답 형태와 함께 확정한다. 무결성 오류는 저장소 오류로 끝나고 트랜잭션 전체가 되돌아간다.

## 12. 호환성

### 12.1 스키마

| 항목 | 변경 전 | 변경 후 |
|---|---|---|
| 기존 표의 열과 색인 | 그대로 | 바꾸지 않는다. PostgreSQL `packs`의 세대 열은 #808이 더한다(S-13) |
| 기존 표의 트리거 | 단일 파일의 등록부 트리거, 노드 BM25 트리거 | `doc_sources`, `doc_source_integrity`, `graph_nodes`, `graph_edges`, `doc_nodes`, PostgreSQL 벡터 표에 보호 트리거를 더한다(8.1절) |
| 새 표 | 없음 | 6절의 열 표와 색인 |
| 단일 파일 쓰기 배치 대조(`require_write_layout`, `_require_unshadowed_storage`) | 기존 객체만 | 새 표와 새 트리거를 기대 목록에 더한다. 새 표가 없는 파일은 판본 쓰기만 거부하고 기존 쓰기는 지금처럼 받는다 |
| 백업과 복원(SQLite) | 파일 단위 | 새 표는 같은 파일에 있으므로 함께 복사된다. 복원은 `record_clock.epoch`를 새 값으로 바꾼다(#811) |
| 백업과 복원(PostgreSQL) | 이 저장소의 SQLite 도구 밖 | 새 표를 포함한 일관 스냅숏과 `epoch` 갱신을 #811이 정한다 |
| 저장소 배치 버전 | 1.0.0 | `docs/migrations.md` 1절에 따라 기본이 꺼진 새 배치이므로 MINOR다. 이관 절차는 #811이 그 문서의 틀로 적는다 |

옛 코드와 새 배치는 백엔드마다 다르다.

- 단일 SQLite: 옛 코드의 `_require_unshadowed_storage`는 보호 표의 모르는 트리거를 보고 쓰기를 시작하지 않는다. 그래서 새 트리거가 생긴 파일에는 옛 코드가 쓰지 못하고 읽기만 한다. `vec0`는 트리거를 받지 않지만 옛 코드는 파일 전체에 쓰지 못하므로 벡터에도 쓰지 못한다. 새 코드의 `vec0` 경로는 8.1절의 쓰기 함수 검사를 거친다.
- PostgreSQL: 쓰기 배치 대조가 없다. 그래서 거부 지점을 모두 DB 트리거에 둔다. 원문, 그래프, 노드 문서와 함께 벡터 표에도 트리거를 둔다(8.1절). 옛 코드의 같은 팩 벡터 덮어쓰기, id 삭제, 컬렉션 전체 삭제, 메타데이터 직접 갱신은 보호 행에서 트리거가 거부한다. 탐침의 R6 사례가 확인한다. 보호 행 밖의 옛 코드 쓰기는 지금처럼 동작한다.
- PostgreSQL 판본 쓰기의 활성화 전제(S-13 해제 조건)에 이 벡터 트리거를 넣는다. 활성화 전에는 판본 행이 없으므로 옛 코드가 깨뜨릴 보호 행도 없다. 옛 코드가 남은 상태에서 새 트리거를 설치하는 이관 순서와 롤백 절차는 #811이 정한다.

롤백은 판본 행이 없을 때 새 트리거와 새 표를 지우는 것이다. 판본 행이 있으면 #811의 백업에서 복원한다.

### 12.2 digest와 id

| 값 | 변경 |
|---|---|
| 노드 digest(`canonical_node_digest`), 엣지 digest(`canonical_edge_digest`) | 정의가 그대로다. 시간 메타데이터가 노드 속성에 없으므로 시간 정정이 digest를 바꾸지 않는다. 팩 이동은 지금처럼 `pack_id`를 바꾸어 digest를 바꾼다 |
| 원문 본문 digest(`strict_utf8_digest`)와 locator | 그대로다. 개정본 원문의 본문이 불변이므로 같은 팩 안에서 locator가 낡지 않는다 |
| `stable_id`(`opencrab/common/ids.py`) | 그대로다 |
| 기존 `node_id`, `source_id` | 바꾸지 않는다. 판본으로 관리할 때 기존 노드 id가 논리 대상 id가 된다 |
| 새 값 | `version_id`, `content_id`, `content_digest`, `body_digest`, `state_digest`. 영역 구분 문자열은 `opencrab.issue807.<이름>.v1`이다. 모두 `pack_id`를 입력에 넣지 않는다 |

기존 노드를 판본으로 옮기는 이관은 그 노드의 현재 내용을 첫 개정본으로 복사한다. 같은 본문의 벡터는 다시 임베딩하지 않고 복사한다. 이관 뒤 논리 대상 노드에서 내용 속성을 뺄지는 #811이 정한다.

## 13. 비용

성질만 적는다. 합성 측정값은 이슈 코멘트에 둔다. 재현 명령은 16절에 있다.

- 시간 정정은 바뀐 판본마다 상태 행 하나와 근거 행을 더하고 현재 상태 하나를 닫는다. 그래프 노드, 원문, 벡터, 임베딩을 만들지 않는다.
- 내용 정정은 개정본 노드, 본문과 청크 원문, 벡터를 새로 만든다. 비용은 지금 같은 크기의 새 노드와 청크를 적재하는 비용과 같다. 임베딩이 가장 크다.
- 판본 행이 없는 기존 데이터의 저장 비용은 바뀌지 않는다. 쓰기는 보호 트리거의 조회가 행마다 더해진다. 트리거 조회는 `content_sources.source_id` 유일 색인, `content_revisions` 기본 키, `logical_targets` 기본 키를 쓴다. 이 추가 비용은 #808이 기존 적재 기준선과 대조해 측정한다.
- 순번 경계 찾기는 `record_tx.recorded_us` 유일 색인을 내림차순으로 한 행 읽는다. 결과 단위의 상태 조회는 `versions`의 판본 키 유일 색인과 `version_states` 기본 키 `(version_id, recorded_from_seq)`로 찾는다. 탐침은 두 질의의 실행 계획을 두 백엔드에서 출력한다.
- 중첩 검사는 결과 단위 하나의 현재 상태를 중첩 금지 단위별 core 시작 순으로 정렬한다. 정렬하므로 현재 판본 수 n에 대해 `n log n`이다. 탐침은 이 질의의 실행 계획도 두 백엔드에서 출력한다. 합성 대역의 SQLite 계획은 판본 키 색인과 부분 유일 색인 `uq_version_states_current`로 현재 상태만 읽는다. 합성 대역의 PostgreSQL 계획은 같은 부분 색인을 쓰지만 판본 id를 색인 조건이 아닌 결합 필터로 쓴다. 통계가 없는 작은 표의 계획이므로 실제 규모의 계획은 아니다. 현재 판본 수와 누적 정정 수를 따로 늘린 계획과 시간은 열린 항목이다(18절).
- 과거 상태 행은 판본마다 정정 횟수만큼 쌓인다. 시점 조회는 기본 키 범위 탐색이라 과거 상태 수가 늘면 그 판본의 탐색 범위도 는다.
- PostgreSQL 판본 쓰기는 그래프 쓰기 잠금과 시계 행에서 직렬화된다. 운영 배치인 단일 SQLite는 원래 쓰기가 직렬이므로 추가 직렬화가 없다.
- 과거 개정본의 원문, 벡터, 노드 BM25 항목은 남는다. 기존 검색 색인의 크기는 개정본 수만큼 커진다. 후보 단계의 시간 조건은 #810이 정한다.

## 14. 받아들임 기준 대조

| #807 받아들임 기준 | 충족 위치 |
|---|---|
| 같은 논리 조문의 A/B 판본이 원문, 청크, 근거와 함께 독립 식별되며 과거 내용이 남는다 | 3절 식별 계층과 3.1절 본문, 8절과 8.1절 보호, 7절의 내용 정정. 탐침 E-03, 보호 사례, R3 엣지 고정 사례, R5 근거 사례 |
| 동일 출처의 정정과 다른 출처의 상충 판본을 구별한다 | 3절 판본 키의 `source_key`, 3.1절 `body_digest`, 7절 정정, 9절. 탐침 E-08 사례 |
| 기록 이력을 갱신한 뒤에도 정정 전 인지 시점 조회를 재현한다 | 5절. 탐침 E-03의 시점 조회와 전체 이력, R2 기록 기간 가림, R1 기록 시각 확정, 시계 후퇴, R7 재현 경계 사례 |
| 잘못된 중첩 기간, dangling 판본 참조와 팩 간 소유권 침범을 거부하는 지점을 명시한다 | 11절, 10절. 탐침의 거부 사례, R4 논리 대상과 끝점 사례, R8 이동 사례 |
| 변경 전후 스키마, digest와 ID 호환성 및 비용을 제시한다 | 6절, 12절, 13절 |

## 15. #806 계약 대조와 수정

리드 재정(#806 이슈 코멘트)에 따라 T-18, T-30, T-31, T-33, 6절 종료 비교 규칙을 저장 모델로 대조했다.

| 규칙 | 저장 모델로 구현 가능한가 | 조치 |
|---|---|---|
| T-18 불확정 경계 순서 | 가능하다. 단 "확정 경계로 먼저 판정"이 불확정 범위의 양 끝을 어떻게 쓰는지 정하지 않았다. 쓰기의 확정 중첩(T-28)과 읽기의 확정 포함이 서로 다른 식을 쓰면 쓰기가 받은 두 판본을 읽기가 같은 단위의 확정 후보 둘로 볼 수 있다 | T-18에 확정 포함과 확정 배제의 식을 더하고 T-28이 같은 식을 쓴다고 적었다(4.3절) |
| T-26, T-27 기록 시각 | 가능하다. 단 PostgreSQL의 일반 시퀀스는 확정 순서를 지키지 않는다. 기록 시각을 트랜잭션 시작에 정하면 확정 전에 시작한 읽기가 그 시각 이후를 보고도 그 기록을 놓친다 | T-27에 순번과 기록 시각 배정 규칙을 더했다(5.2절) |
| T-30 후속 페이지 고정 | 시각만 고정하면 5.4절의 창 때문에 페이지 사이에 기록이 끼어들 수 있다 | T-30에 순번 경계 고정을 더했다 |
| T-33 `known_at` 정밀도와 미래 거부 | 정밀도 규칙은 구현 가능하다. 단 서버 시계가 뒤로 가면 질의 시작 서버 시각이 마지막 기록 시각보다 이를 수 있다. 그러면 생략한 `known_at`이 확정된 기록을 놓치고, 마지막 기록 시각을 직접 주면 미래로 거부된다 | T-33의 미래 판정과 현재 인지의 기준을 기록 축의 현재 순간(5.3절)으로 바꾸었다 |
| T-36 응답 값 | 순번 경계를 돌려주지 않으면 재현 수단이 없다. 날짜 질의의 UTC 구간은 시간대 규칙 갱신으로 바뀐다 | T-36에 순번 경계와 `epoch`, 팩 삭제의 예외, 날짜 질의의 해석한 UTC 구간과 tzdata 판, 시각만과 날짜만 다시 준 질의의 비보증을 더했다(5.4절) |
| 5.1절 모드 표 | 시점 조회와 시계열 조회가 기록 기간을 그대로 돌려주면 뒤의 정정이 드러난다. 현재 유효 조회의 두 좌표 설명이 T-30과 다르다 | 기록 기간 가림을 모든 모드에 적용하고, 현재 유효 조회의 `known_at`을 기록 축의 현재 순간으로 고쳤다 |
| T-31 좌표 생략 | 가능하다. 판본 행이 없는 기존 데이터는 `not_applicable`이다. 판본 행이 기존 검색에 섞이지 않게 하는 조건은 S-10이다 | 수정 없음 |
| 6절 종료 비교 | 가능하다. 경계가 마이크로초 정수이므로 `t <= q`와 `f >= q1`이 정수 비교다 | 수정 없음. 결과 단위에 중첩 금지 단위가 여럿일 때 `ended`의 "마지막 판본"이 어느 판본인지는 #809가 정한다(17절 인계) |

## 16. 검증과 재현

### 16.1 합성 탐침

`scripts/probe_version_storage_model.py`는 6절의 표와 8.1절 보호 트리거의 대표를 새 임시 SQLite 파일에 만들고 거부 사례, 재현, 비용을 확인한다. `--pg-url`을 주면 PostgreSQL 시험 데이터베이스에 새 스키마를 만들어 같은 사례와 PostgreSQL 벡터 표 사례를 실행하고 지운다. 같은 인자로 시계 행 잠금 순서와 새 id 쓰기 순서도 확인한다. 제품 저장소를 열지 않는다. 각 사례는 기대값과 비교해 `ok` 또는 `MISMATCH`를 출력하고, `MISMATCH`가 하나라도 있으면 종료 코드가 1이다.

```bash
python3 scripts/probe_version_storage_model.py --sqlite-dir <존재하는 상위 디렉터리> --n 2000 \
  --pg-url <Makefile test-pg 타깃의 URL>
```

(#1096에서 이 스크립트를 지웠다. `git log --diff-filter=D -- scripts/probe_version_storage_model.py`로 지운 커밋을 찾고, `git worktree add --detach <새 폴더> <커밋>^`로 지우기 전의 저장소를 꺼내 거기서 실행한다.)

운영 장치에서는 `docs/gate-recipes.md`의 주소공간 상한 실행 형태로 감싼다. 탐침은 상위 디렉터리 아래에 새 임시 디렉터리를 만들어 쓰고 끝나면 지운다. PostgreSQL 스키마는 이번 실행이 만든 경우에만 지운다.

탐침은 모델의 성질을 확인하는 축소판이다. 그래프, 원문 표는 필요한 열만 둔 대역이다. 팩 삭제 표식은 `pack_delete_operations` 대신 대역 표를 쓴다. digest는 `graph_identity.canonical_json_bytes` 대신 같은 성질의 정렬 JSON을 쓴다. 트리거는 8.1절 표의 대표만 만든다. 실제 문장은 #808이 정한다.

탐침의 사례:

- E-03: 정정 트랜잭션 안에서 A를 먼저 늘려 실제로 생긴 중간 겹침을 확인하고, 확정 직전 겹침이 0인지 확인한다. `known=t1`과 생략한 `known_at`의 시점 조회, 두 경우의 전체 이력(항목 수와 종료 가림), 첫 기록 전 `known_at`의 경계 0을 확인한다.
- R2: 정정 전과 후에 같은 경계 `known=t1`로 조회한 기록 기간이 같은지 확인한다. 대조군으로 가림 없이 읽으면 뒤의 정정이 드러나는지 확인한다.
- E-08: 같은 출처의 확정 중첩 거부, 다른 출처의 수용, 노드 속성이 같고 본문이 다른 두 개정본의 `body_digest` 차이, 본문이 같고 청크 분할만 다른 두 개정본의 `body_digest` 동일과 `content_digest` 차이, 인용 엣지만 다른 두 개정본의 `content_digest` 차이, `pack_id`가 `body_digest`에 들지 않음.
- E-07 미상 시작, T-25 한 판본 안의 불확정 시작과 확정 종료의 수용(core 없음).
- 외래 키, 부분 유일 색인, CHECK의 거부(NULL로 CHECK를 피하는 사례 포함).
- 보호 트리거: 개정본 원문의 본문과 메타데이터 변경과 삭제, 개정본 노드 속성 변경, 내용 엣지 삭제, 닫힌 상태 변경, 팩 삭제 밖의 상태 삭제의 거부.
- R1: 확정된 `record_tx` 행 변경의 거부, `record_tx` 없이 확정하면 지연 외래 키가 거부, 순번 배정과 기록 시각 확정 사이에 서버 시계가 뒤로 가도 앞 기록보다 1 늦은 시각.
- R3: 등록된 개정본 노드에서 나가는 새 엣지의 단건과 일괄 INSERT 거부, 내용 엣지 관계 변경의 거부, 등록 전 같은 트랜잭션에서 쓴 엣지의 수용(T-25 사례), 논리 대상 사이 구조 엣지의 수용, 저장된 `content_digest`와 실제 엣지 행의 일치.
- R4: 다른 팩 노드에 논리 대상 등록 거부, 그래프 노드 없는 등록 거부, 등록 뒤 다른 팩의 논리 대상 노드 쓰기 거부, 논리 대상 노드 삭제 거부, 다른 팩 노드와 없는 노드를 가리키는 내용 엣지의 등록 거부. 대조군은 다른 팩의 정상 대상이다.
- R5: 같은 팩 다른 논리 대상 원문을 가리키는 근거의 수용(E-10), 다른 팩 원문을 가리키는 근거의 거부, 이동 선택 `{L-E5}`와 `{L-M5}`의 경계 넘는 근거 1건과 `{L-E5, L-M5}`의 0건.
- R6(PostgreSQL만): 보호 벡터의 같은 팩 재적재 덮어쓰기, 메타데이터 직접 갱신, id 삭제, 컬렉션 전체 삭제의 거부. 대조군은 판본이 소유하지 않은 벡터의 쓰기와 삭제다.
- R8: 개정본 원문이나 노드 하나만 다른 팩으로 옮기는 쓰기의 거부, 이동 배치 사이에 판본이 등록된 노드를 다음 배치가 옮기는 쓰기의 거부. 대조군은 논리 대상 단위 전체 이동의 수용과 그 뒤 원래 팩 삭제다.
- 부분 이동 뒤 원래 팩 삭제: 한 순번에 기록한 두 논리 대상 가운데 하나를 구성 행과 함께 다른 팩으로 옮기고 원래 팩을 지운 뒤, `record_tx`가 남고 옮긴 대상의 과거 시점 조회가 그대로이며 지운 대상은 조회되지 않는지 확인한다.
- 시계 후퇴: 서버 시계가 뒤로 간 직후의 현재 조회가 마지막 기록을 포함하고, 마지막 기록 시각을 준 `known_at`이 미래로 거부되지 않는지 확인한다.
- R7: 12시 조회 뒤 시계가 10시 30분으로 가서 새 기록이 생기면, `known_at = 12:00`만 다시 준 질의는 결과가 달라지고 응답의 경계로 다시 묻는 질의는 같은지 확인한다. 자정이 한 시간 앞당겨진 시간대 규칙에서 같은 날짜 질의는 `['TB']`가 `['TA', 'TB']`로 바뀌고, 응답의 UTC 구간으로 다시 물으면 `['TB']`인지 확인한다.
- R10: 경계 종류가 NULL인데 값 열이 남은 `never_effective` 상태의 거부와 모든 경계 열이 NULL인 대조군의 수용.
- 3회차 B1: 정수 속성을 가진 개정본 노드와 내용 엣지의 등록(저장 행으로 digest 재검증), 노드와 엣지의 `1`에서 `1.0` 변경 거부, 같은 표현 재기록의 수용, 저장 행에서 다시 계산한 digest와 등록 digest의 일치. PostgreSQL에서는 JSONB `=`가 두 값을 같게 보고 텍스트 비교는 다르게 보는 대조를 함께 출력한다.
- 3회차 N4: 앞 트랜잭션이 만든 개정본에 청크 원문 추가와 앞 트랜잭션이 만든 상태에 근거 추가의 거부. 같은 트랜잭션 안의 추가는 모든 정상 쓰기 사례가 대조군이다.
- 비용: 합성 대상의 일괄 적재, 시간 정정 트랜잭션, 순번 경계 찾기와 상태 조회, 중첩 검사의 시간과 객체 크기, 세 질의(경계, 시점, 중첩)의 실행 계획.
- `[pg-lock]`: A가 시계 행을 쥔 동안 읽기 스냅숏의 최대 순번이 A 이전 값이고, B는 기다리다 `lock_timeout`이 나며, A 확정 뒤 B가 다음 순번을 얻는지 확인한다. R8: 같은 새 id를 벡터, 원문 순서로 쓰는 두 쓰기에서 뒤 쓰기가 아무 행도 쥐지 않고 기다리다 앞 쓰기 확정 뒤 고유 키 위반으로 끝나는지 확인한다. 대조군으로 반대 순서에서 두 쓰기가 서로를 기다리는지 확인한다.

### 16.2 구현 이슈가 더할 시험

- #806 계약 E-01부터 E-12까지를 이 저장 모델 위의 시험 사례로 쓴다.
- 실제 저장소 클래스 위에서 판본 쓰기와 증분 마감, 같은 팩 재적재, 팩 삭제, 팩 이동, fork를 함께 돌려 8.1절과 11절의 거부가 동작하는지 본다. 노드 삭제의 연쇄 엣지 삭제, 고아 벡터 삭제, 노드 문서 삭제를 따로 시험한다.
- PostgreSQL에서 판본 쓰기와 기존 적재, 팩 삭제를 동시에 돌리는 잠금 대조 시험을 한다(7.2절).
- 원문 바이트와 locator 재조회: 정정 뒤에도 앞 개정본의 locator로 같은 바이트를 읽는지 본다.
- 보호 트리거의 추가 비용을 기존 적재 기준선과 대조한다.
- 전체 검증과 이동 확정 직전 검증이 같은 구성 행에서 같은 위반 수를 내는지 본다. 논리 대상의 노드 문서가 있으면 그 팩도 확인한다. 벡터는 `pack_id` 열과 메타데이터의 팩을 각각 확인한다.
- 검증 질의: 논리 대상 노드, 개정본 노드, 원문, 벡터, 엣지의 `pack_id`가 판본 팩과 같은지, 판본마다 현재 상태가 하나 이하인지, 판본마다 기록 상태의 순번 구간이 서로 겹치지 않는지, 개정본 원문마다 벡터가 있고 벡터 문서가 원문 본문과 같은지, `content_sources.text_digest`가 원문 본문 digest와 같은지, 근거 원문의 판본 팩이 상태의 판본 팩과 같은지, 상태(닫힌 기록 상태 포함)의 선행 판본이 같은 팩(`predecessor_pack`)과 같은 논리 대상(`predecessor_target`, 없는 판본 포함)의 판본인지, 한 팩에 논리 대상과 그 fork 사본이 함께 있지 않은지(`fork_copy_with_origin`, #808 계약 11.3절) 센다. 결과는 모두 0이어야 한다. 순번 구간은 이어짐을 요구하지 않는다. 철회(7.1절) 뒤 같은 판본을 다시 기록하면 빈 구간이 생기기 때문이다.
- PostgreSQL 판본 쓰기 해제 전: 판본 쓰기와 기존 청크 적재가 같은 새 id와 역순 복수 id를 동시에 쓰는 대조, 옛 코드의 보호 벡터 삭제와 같은 팩 재적재 거부, 옛 fork의 판본 팩 fork 거부(17절 S-13).
- 실제 저장소 위의 시험으로 미룬 항목: 실제 노드 삭제와 끝점 유형 변경의 연쇄 갱신, 과거 상태의 근거를 포함한 이동 닫힘, 내용 엣지와 외부 근거를 포함한 구성 행 전체 이동, 실제 벡터 표의 임베딩과 `pack_id` 열, 정상 사건 기록. 탐침은 이 항목을 대역으로만 다룬다.

## 17. 후속 이슈 인계와 영향

| 이슈 | 이 문서에서 받는 것 | 그 이슈가 정할 것 |
|---|---|---|
| #808 | 3절 식별, 7절 쓰기 계약과 잠금 순서, 8.1절 보호, 10절 이동, fork, 삭제 규칙, 11절 거부 지점, S-13, S-14, S-15 | 판본 키와 `version_key` 수신, 출처 시간대 선언, 포함 종료 변환, 멱등 키, 증분 마감 후보에서 보호 행 빼기, `vec0` 보호 경로 목록 시험, 판본 구성 행에 `source` 태그를 넣지 않는 쓰기, 복수 id의 공통 잠금 순서, 판본 구성 행을 따라가는 이동과 fork(확정 직전 팩 불일치 검증, CASCADE 허용 목록 포함), PostgreSQL 팩 세대 열과 삭제 표식, 오류 응답 형태 |
| #809 | 4.3절 확정 포함 판정, 5.3절 모드별 거르기와 기록 기간 가림, 5.4절 재현 보증, 6절 표와 색인, 9절 결과 단위 | 인자와 응답 필드 이름, 해석한 UTC 구간과 tzdata 판의 응답 필드와 그 구간으로 다시 묻는 인자, 시계열 정렬 키(`versions.first_recorded_seq`, `event_us`, `core_from_us`), 커서와 팩 세대에 따른 무효화, 결과 단위에 중첩 금지 단위가 여럿일 때 `ended`의 판정, 중첩 검사와 시점 조회의 실제 규모 실행 계획 |
| #810 | 8절 행 묶음, S-10, `body_digest` | 벡터, FTS, 노드 BM25 후보 단계에서 개정본을 시간 조건으로 거르는 방법. `_fold_identical_bodies`와 `body_digest`의 관계. 캐시 키에 순번 경계를 넣는지 |
| #811 | 12절 호환성, `epoch`, 4.1절 tzdata 판과 재계산 대상 찾기, 12.1절 PostgreSQL 옛 코드와 새 트리거 | 기존 노드를 판본으로 옮기는 이관, SQLite와 PostgreSQL 백업과 복원의 `epoch` 갱신, 저장소 배치 버전, 옛 코드가 남은 PostgreSQL에 보호 트리거(벡터 표 포함)를 설치하는 순서와 롤백, 이동 중 판본 등록으로 멈춘 이동의 복구 절차 |

S-12와 S-13의 거부는 아래 해제 조건을 #808이 채운 뒤에 푼다.

| 결정 | 거부 지점 | 오류 | 해제 조건(#808) |
|---|---|---|---|
| S-12 이동 | 판본 행이 있는 팩의 이동 시작 전 검사, 이동 배치 검사, DB 팩 일치 트리거 | `version_move_unsupported` | 구성 행 이동 경로: 논리 대상 단위로 판본, 개정본, `content_sources`의 원문, 벡터, 개정본 노드에서 나가는 엣지, 노드 문서를 함께 옮기고 일부 선택을 거부한다. `logical_targets`를 먼저 옮긴다. 근거 참조의 닫힘을 시작과 배치마다 검사한다(10.2절). 해제 시험: 이동 배치 사이의 판본 등록, 재개와 역방향 이동, 경계를 넘는 근거의 양방향, 과거 상태의 근거 |
| S-12 fork | 판본 행이 있는 팩의 fork 시작 전 검사(같은 스냅숏) | `version_fork_unsupported` | 구성 행 fork 경로: 판본 유무 검사와 원본 수집을 같은 스냅숏에서 하고, 대응표로 판본 키와 id를 다시 만들고 개정본 엣지, `state_evidence`, `predecessor_version_id`, 청크 메타데이터의 `content_id`를 바꾸며 남은 참조가 있으면 거부한다(10.2절). 해제 시험: 검사와 수집 사이의 판본 등록, 새 fork의 청크 `content_id` 재매핑, fork 뒤 원본 팩 삭제와 대상 팩의 참조 검사 |
| S-13 | PostgreSQL 판본 쓰기 시작 | `version_write_unavailable` | PG `packs` 세대 열: `packs`에 세대 열과 삭제 표식을 더하고 판본 쓰기가 `FOR SHARE`로 세대를 확인하며 팩 삭제가 `FOR UPDATE`로 먼저 잡는다(7.2절, 8.1절). PostgreSQL 벡터 표의 보호 트리거를 설치한다(12.1절). 판본을 모르는 옛 fork 코드의 진입을 막고 판본 인식 fork만 실행한다(10.2절). 해제 시험: 판본 쓰기와 기존 적재, 팩 삭제의 동시 잠금 대조, 같은 새 id를 두 쓰기가 각각 첫 행을 확보하려는 경쟁과 역순 복수 id의 실제 upsert 경쟁(7.2절), 옛 코드의 보호 벡터 삭제와 같은 팩 재적재 거부, 옛 fork의 판본 팩 fork 거부와 일반 팩 fork 수용 |

S-12와 S-13 해제에 필요한 이관 절차(옛 코드가 남은 PostgreSQL의 트리거 설치 순서, 옛 fork 진입 차단의 배치, 멈춘 이동의 복구)는 #811로 넘긴다. #811 이슈에 이 항목을 연결한다. 복수 id의 공통 잠금 순서는 #808로 넘긴다.

| 영역 | 영향 |
|---|---|
| 저장 | 6절의 새 표와 8.1절의 보호 트리거. 기존 표의 열 변경 없음 |
| 적재 | 판본 쓰기 경로 추가와 보호 행을 피하는 증분 마감(#808). 판본 행이 없는 팩의 기존 적재는 바뀌지 않는다 |
| 조회 | 판본 행이 있는 결과 단위에 시점, 전체 이력, 시계열 조회(#809) |
| 검색 | 개정본 행이 색인에 들어가므로 후보 단계 시간 조건이 필요하다(#810) |
| 캐시 | 판본 결과는 유효 시점과 순번 경계에 따라 다르다(#810) |
| 백업과 복원 | 새 표가 같은 파일에 있다. 복원 뒤 `epoch`를 바꾼다(#811) |
| 이관 | 기존 데이터는 이관하지 않아도 `not_applicable`로 동작한다(#811) |
| 이동과 fork | 판본 행이 있는 팩은 #808 전까지 거부한다 |
| API | 순번 경계와 `epoch` 응답 필드(#809, #810), 새 오류 이름(#808) |
| 문서 | `docs/migrations.md`의 배치 표와 절차, `docs/ARCHITECTURE.md`의 저장 구조(구현 이슈) |

## 18. 범위 밖과 위험

- 제품 코드 구현과 라이브 데이터 변경. 각각 별도 이슈와 승인을 받는다.
- 팩 사이의 같은 실제 대상 연결과 판본 비교.
- 엣지 단위의 독립 기록 상태.
- 위험: sqlite-vec `vec0` 표는 외래 키와 트리거를 받지 않는다. 벡터 보호는 쓰기 함수와 검증 질의에 기댄다. 후보 단계의 시간 조건을 벡터 검색 안에 넣는 방법은 #810이 sqlite-vec의 기능으로 확인한다.
- 위험: 과거 개정본이 쌓이면 검색 색인이 커진다. 보존 기간과 정리 정책은 이 설계가 정하지 않는다. 기록 이력을 지우는 정리는 T-41과 충돌하므로 별도 승인이 필요하다.
- 위험: 보호 트리거는 기존 쓰기에 행마다 조회를 더한다. 비용이 기준을 넘으면 #808이 보호 대상 표시 열 같은 대안을 측정으로 고른다.

열린 항목:

- 중첩 검사와 시점 조회의 실제 규모 실행 계획과 시간. 현재 판본 수와 누적 정정 수를 따로 늘려 두 백엔드에서 잰다. 합성 대역의 PostgreSQL 중첩 계획은 판본 id를 결합 필터로 쓴다(13절). #809가 실제 표와 통계로 확인한다.
- 시각만 다시 준 질의의 재현(5.4절). 이 설계는 보증하지 않고 순번 경계를 재현 수단으로 둔다.
