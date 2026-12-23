# #705 묶음 설계: 범위 질의의 ANN 후보 단계와 캐시 신선도

대상 이슈는 #705이고 #706, #707, #708을 흡수한다. 고치는 제품 코드는 `opencrab/stores/sqlite_vec_store.py`의 binary ANN 경로 하나다. 시험, 문서, 측정 스크립트는 2.3절과 8절에 따로 적는다. 다섯 파일 모드와 단일 파일 모드가 이 경로를 함께 쓴다(#671 설계 9.2의 I2). 측정 수치는 `docs/records/issue-705-ann-scope-2026-12-01.md`에 날짜와 함께 남긴다. 이 문서는 결정, 받아들임 기준, 재현 명령만 적는다.

## 1. 근본원인

### 1.1 #705: 조건 판정보다 먼저 후보 풀을 자른다

읽을 수 있는 팩이 `_PACK_KNN_MAX`보다 많으면 `query()`는 `pack_scope`를 세운다. `_select_query_mode`는 비팩 잔여 조건(예: `space`)이 있어도 이 질의를 ANN 경로로 보낸다. `_knn_bit_rerank`는 아래 순서로 후보를 줄인다.

1. 전역 hamming 상위 `coarse_k`개를 고른다. 큰 범위 질의의 `coarse_k`는 `max(ann_coarse_k, _VEC0_K_MAX)`다.
2. `_filter_candidates_by_pack`이 팩 범위 밖 후보를 뺀다.
3. `_ann_rerank_candidates`가 int8 cosine 상위 R개만 남긴다. R은 `max(3n, n+20)`이다.
4. 정밀 재계산 뒤 `query()`의 최종 후필터가 `space` 조건을 적용한다.

3번은 `space` 조건을 보지 않는다. 질의에 가까운 다른 공간의 행이 R개를 채우면 조건에 맞는 행은 4번에 닿지 못한다. 결과는 경고 없이 0건이거나 적다. 1번도 같은 성질이다. 조건에 맞는 행이 전역 hamming 상위 `coarse_k`개 밖에 있으면 후보에 들지 못한다. 팩만 거르는 범위 질의도 범위가 코퍼스의 작은 부분이면 1번에서 같은 손실을 입는다.

재현(구현이 더할 스크립트, 8절): `python scripts/qa/bench_ann_scope.py build <db> 180000` 뒤 `python scripts/qa/bench_ann_scope.py measure <db> <label> <out.json> --reference`.

### 1.2 #706: 신선도가 사실상 `max(rowid)` 하나로 판정된다

`_ann_cache_fresh`는 연결의 `PRAGMA data_version`이 `_conn_dv`의 기록값과 다르면 거짓을 낸다. `_get_ann_cache`는 거짓을 받으면 락 안에서 한 번 더 부른다. 두 호출 사이에 다른 연결의 commit이 없으면 두 번째 호출은 방금 갱신한 기록값과 같은 값을 읽고 `max(rowid)`만 비교한다. `id(conn)`에 기록이 없는 첫 호출도 `max(rowid)`만 본다. 그래서 이 저장소 객체의 무효화를 거치지 않은 삭제가 가장 큰 rowid를 남기면 감지되지 않는다. 다른 프로세스의 팩 삭제와 오프라인 정리 스크립트의 삭제가 여기 든다. 같은 연결을 쓰는 다른 저장소 객체의 쓰기도 이 객체의 무효화를 부르지 않는다.

재현: `git show origin/main:opencrab/stores/sqlite_vec_store.py | grep -n -A24 'def _ann_cache_fresh'`와 `grep -n -A30 'def _get_ann_cache'`.

### 1.3 #707: 락을 기다린 질의가 낡은 연결 기록으로 재빌드한다

캐시가 비어 있을 때 락을 기다린 질의는 락 안에서 신선도를 처음 판정한다. 그 연결의 `data_version` 기록이 이전 질의의 값이면 다른 연결의 commit 하나로 거짓이 난다. `epoch`가 그대로이므로 그 질의는 앞 스레드가 방금 설치한 캐시를 버리고 다시 빌드한다. 단일 파일 모드는 그래프와 문서 쓰기도 같은 파일에 commit한다. 그래서 다른 연결의 비벡터 commit도 이 경로를 연다.

### 1.4 #708: 무효화 순서를 고정하는 시험이 없다

#708 본문은 `upsert_texts`, `upsert_precomputed`, `import_vectors`, `reset_collection`의 무효화 호출을 지우거나 commit 앞으로 옮기는 변이가 시험을 통과한다고 보고한다. 댓글은 팩 삭제 sql 분기의 헬퍼 호출을 commit 앞으로 옮기는 변이와 `_drop_ann_cache`의 `epoch` 락을 빼는 변이를 더한다. 이 설계는 `add_texts`를 더한 각 변이를 현재 HEAD에서 다시 실행해 판정한다(AC8).

## 2. 설계 결정

### 2.1 A: 범위 질의의 후보 단계(#705)

`pack_scope`가 있는 ANN 질의의 후보 단계를 새 도우미 하나로 바꾼다. 팩만 거르는 범위 질의와 다른 조건이 있는 범위 질의가 같은 도우미를 탄다. 1.1의 원인이 둘에 같기 때문이다. `pack_scope`가 없는 전역 질의의 후보 단계는 바꾸지 않는다.

- A1. 캐시는 행마다 `{table}_rowids`의 rowid와 팩(벡터 표 `pack_id` partition key의 값)을 더 담는다. 저장소 코드와 스크립트에는 vec0 표의 partition 열을 바꾸는 문장이 없다(B9의 검색). vec0 0.1.9도 partition key 열의 UPDATE를 거부한다. 그래서 한 rowid의 팩 값은 그 행이 사는 동안 바뀌지 않는다. B의 stamp가 같으면 캐시의 팩 값도 현재와 같다.
- A2. 범위 행은 캐시의 팩 값이 `pack_scope`에 드는 행이다. 후보 예산 T는 종전 coarse 인자 `max(ann_coarse_k, fetch_k)`다. 큰 범위 질의에서 T는 4096 이상이다. 범위 행 판정(A3의 판정 포함)은 partition 값을 쓰고 최종 후필터는 메타데이터 `pack_id`를 쓴다. 두 값이 다른 행에서는 후보 판정이 최종 후필터와 다를 수 있고 영향은 재현율이다(A6). 쓰기 경로는 partition 값으로 `slot_owner(meta)`를 저장하며 이 함수는 없음, None, 0, False를 빈 값으로 접는다. 쓰기 경로 밖에서 생긴 기존 행에는 이 일치가 보장되지 않는다.
- A3. 팩만 거르는 범위 질의는 `where`가 팩 절만으로 이루어지고 그 절에서 팩 값을 추출할 수 있는 질의다(`query()`가 큰 범위 분기 전에 정한 `pack_only`). 이 질의에서는 범위 행을 한 번 더 좁힌다. 캐시의 팩 값 v마다 `_build_predicate(where)`를 `{"pack_id": v}`에 적용해 참인 행만 남긴다. 팩만 거르는 `where`는 `pack_id` 하나만 읽으므로 같은 `pack_id` 조건의 다른 연산(`$ne` 등)과 둘째 팩 절도 이 판정에 든다. 후보는 좁힌 범위 행 가운데 hamming 상위 T개다. 이 후보 단계는 DB를 읽지 않는다.
- A4. 그 밖의 범위 질의는 범위 행을 hamming 순서의 블록으로 처리한다. 첫 블록은 범위 행의 hamming 상위 T개다. 다음 블록은 남은 범위 행을 hamming 순서로 정렬해 직전 블록의 두 배 크기로 자른다. 블록 크기에는 메모리를 묶는 상한을 둔다. 블록마다 그 행들의 메타데이터를 rowid로 읽는다(SQL 문 하나의 읽기 상한은 9.3절). 각 행에는 최종 후필터와 같은 전체 조건(`_build_predicate(where)`)을 적용한다. 맞은 행 수가 T 이상이거나 범위 행이 떨어지면 멈춘다. 처리한 블록에서 맞은 행이 모두 후보다. 팩 절을 떼어 낸 잔여 조건을 따로 만들지 않는다. 그래서 같은 `pack_id` 조건 안의 다른 연산과 다른 필드 조건이 모두 후보 판정에 든다.
- A5. A3과 A4의 귀결: 후보는 후보 조건(A3은 partition 판정, A4는 범위 행과 메타데이터의 전체 조건)에 맞는 행을 hamming 순서의 블록 단위로 모은 것이다. 처리한 블록의 맞은 행을 모두 남기므로 후보 수는 T 이상이거나 후보 조건에 맞는 행 전부다. 종전 전역 ANN의 coarse 규칙을 후보 조건에 맞는 부분 코퍼스에 적용하되 마지막 블록의 맞은 행을 자르지 않는 규칙이다. 팩만 거르는 질의의 새 후보는 경계 거리의 동점 행을 빼면 종전 후보(전역 hamming 상위 T개 가운데 범위 행) 가운데 A3의 판정을 통과한 행을 포함한다.
- A6. rerank, 정밀 재계산, `query()`의 최종 후필터는 바꾸지 않는다. 접근 판정은 종전처럼 최종 후필터가 한다(#671 I4). 후보 단계의 판정은 회수율과 속도의 장치다. 후보를 늘린 뒤에도 int8 rerank는 상위 R개만 정밀 재계산에 넘긴다. 그래서 int8 양자화 오차가 정답 순위를 뒤집는 데이터에서는 결과가 정확 KNN과 다를 수 있다.
- A7. 실패 경계: 정의문에서 partition 열과 메타데이터 보조 열의 위치를 정하지 못하면 캐시는 팩 값 없이 빌드된다. 그때 범위 질의는 후보 단계에서 예외를 낸다. 후보 단계의 SQL이 실패해도 예외를 낸다. `_knn_bit_rerank`는 이 예외를 경고 로그로 남기고 None을 낸다. 후보 단계의 예외는 캐시를 비우지 않는다. 캐시를 비우는 기존 실패 처리는 캐시 조회와 빌드의 예외에만 걸린다. 그러면 질의는 종전 정확 경로(`pack=None` 전역 float KNN k=`_VEC0_K_MAX` 뒤 후필터)로 간다. 이 경로는 #147 3.4(c)의 문서화된 근사이며 정확한 범위 결과를 보장하지 않는다.(#739 뒤에는 잘린 결과를 정확한 대체 질의로 보충한다. `docs/vector-backends.md` 4.1.) 전역 질의는 팩 값 없는 캐시로 종전처럼 돈다.
- A8. 단일 파일 모드에서 A4의 읽기는 질의 스냅숏 안에서 돈다(#671 I1). 다섯 파일 모드에서 캐시 빌드 뒤 지워진 행은 rowid 조회에서 빠지므로 후보에서 빠진다. 같은 `node_id`를 지우고 다시 넣은 행은 새 rowid를 받으므로 옛 캐시 위치는 후보에서 빠진다. 새 행은 B가 다음 질의에서 재빌드를 부른 뒤 후보가 된다.

### 2.2 B: 캐시 신선도(#706, #707)

- B1. 캐시는 빌드 때 읽은 `{table}_rowids` 행 목록에서 stamp `(max(rowid), 행 수)`를 기록한다. 캐시마다 프로세스 안에서 유일한 일련번호를 붙인다.
- B2. 신선도 판정은 두 단계다. 먼저 연결의 `PRAGMA data_version`과 연결의 변경 누계(`total_changes`)를 읽는다. 이 스레드의 기록이 같은 연결 객체에서 같은 `data_version`, 같은 변경 누계, 같은 일련번호를 가리키면 참이다. 그렇지 않으면 `SELECT max(rowid), count(*) FROM {table}_rowids`를 읽어 캐시의 stamp와 비교한다. 같으면 기록을 (연결 객체, `data_version`, 변경 누계, 일련번호)로 바꾸고 참을 낸다. 다르면 거짓이다.
- B3. 첫 단계의 근거: `data_version`은 다른 연결이 commit하면 바뀐다. 변경 누계는 이 연결로 실행한 INSERT, UPDATE, DELETE가 행을 바꾸면 늘어난다. 행을 바꾸지 않은 문장은 누계를 늘리지 않지만 행 집합도 바꾸지 않는다. 같은 연결을 쓰는 다른 저장소 객체의 쓰기와 vec0가 shadow 표에 쓰는 행도 여기 든다. rollback한 변경도 누계에 남으므로 판정은 보수 쪽으로만 틀린다. 그래서 벡터 표의 현재 행 집합이 바뀌면 둘 가운데 하나가 바뀐다.
- B4. stamp의 근거: vec0의 `{table}_rowids`는 `INTEGER PRIMARY KEY AUTOINCREMENT`다. 같은 표 세대의 두 commit 상태에서 stamp가 같으면 현재 행 집합이 같다. 빌드 뒤 삽입되어 commit된 행은 빌드 때의 `max(rowid)`보다 큰 rowid를 받는다. 그런 행이 남아 있으면 `max(rowid)`가 커진다. 그래서 `max(rowid)`가 같으면 현재 행은 모두 빌드 때의 행이고, 행 수까지 같으면 두 집합이 같다. 이 명제는 그 사이에 삽입했다가 지운 행이 없었다는 뜻이 아니다. 표를 지우고 다시 만든 경우(`scripts/migrate_add_binary_quantization.py`)에도 성립하지 않는다. 그 스크립트는 서비스 정지를 요구하므로 가동 중인 캐시가 재생성을 가로지르는 경로는 지원 범위 밖이다. 재현(구현이 더할 스크립트, 8절): `python scripts/qa/bench_ann_scope.py schema`.
- B5. 비벡터 commit은 stamp를 바꾸지 않으므로 재빌드를 부르지 않는다. 락을 기다린 질의는 앞 스레드가 설치한 캐시를 stamp로 검증하고 그대로 쓴다(#707).
- B6. 비용: 같은 스레드, 같은 연결, 같은 캐시에서 `data_version`과 변경 누계가 그대로이면 신선도 판정의 DB 읽기는 `PRAGMA data_version` 하나다. 그 밖의 경우 stamp 읽기가 하나 더 든다. 락 안의 재검사도 같은 규칙으로 읽는다. 캐시가 없으면 신선도 판정 없이 빌드로 간다.
- B7. 기록은 저장소 객체가 따로 가진 스레드별 저장소에 둔다. 단일 모드에서 연결을 담는 스레드별 저장소(`self._local`)는 같은 파일의 저장소들이 나눠 쓰므로 기록을 거기에 두지 않는다. 기록은 연결 객체를 함께 담고 같은 객체일 때만 첫 단계를 믿는다. 스레드가 끝나면 기록도 사라진다. 연결을 폐기하고 새로 만들면 새 연결의 첫 판정은 stamp를 읽는다. 숫자 `id(conn)`를 열쇠로 쓰는 사전은 없앤다.
- B8. 락과 순서: #671 설계 9.3 E의 규칙은 그대로다. `_get_ann_cache`는 첫 줄에서 `epoch`를 읽는다. 그 뒤 첫 DB 읽기는 신선도 판정의 `PRAGMA data_version`이거나 빌드다. 설치 때의 `epoch` 비교도 그대로다. 규칙 하나를 더한다. 저장소는 캐시 설치 횟수를 센다. 설치는 빌드 락과 `epoch` 락 안에서 일어나고 그때 횟수가 하나 오른다. 질의는 첫 줄에서 `epoch`와 함께 설치 횟수를 읽는다(DB 읽기가 아니다). 빌드 락 안에서 신선한 캐시가 없고 `epoch`가 그대로이며 설치 횟수가 바뀌었으면, 이 질의는 빌드하지 않고 A7의 정확 경로로 간다. 설치 뒤 캐시가 다시 비워진 경우(락 없는 실패 처리 포함)도 여기에 든다. 그래서 다른 질의가 캐시를 설치한 뒤에는 그보다 앞서 기다리기 시작한 질의가 자기 스냅숏의 캐시를 게시하지 않는다. 설치 횟수가 그대로이면 종전처럼 빌드한다. 이 규칙은 기다리는 동안 설치가 일어난 경합에만 걸린다. 그래서 #671 설계 9.3 D가 거부한 일반 가드(최상위 rowid 삭제 뒤 모든 질의를 정확 경로로 보내는 가드)와 다르다.
- B9. 바뀌지 않는 가정: SQLite vec0 표의 임베딩을 제자리에서 바꾸는 문장은 stamp를 바꾸지 않는다. 저장소 코드와 스크립트에는 vec0 표에 그런 문장이 없다. 이 저장소에서 가동 중인 서비스 DB의 vec0 표를 바꾸는 쓰기와 B의 대응은 아래와 같다. 가동 중인 DB를 쓰지 않는 쓰기는 제외한다. `scripts/qa/bench_vector_backend.py`는 벤치용 표에 쓰고 `scripts/merge_sqlite_stores.py`는 게시 전 출력 DB에 쓴다.
  - `SqliteVecStore`의 삽입, upsert, 삭제, reset: commit 뒤 즉시 무효화(종전)와 stamp. `scripts/migrate_pack_ownership.py`도 이 upsert를 거친다.
  - `opencrab/pack/load.py`의 직접 DELETE 두 곳(팩 삭제와 단일 파일 모드의 행 삭제)과 `scripts/cleanup_openclaw_heartbeat_493.py`의 DELETE: stamp(행 수).
  - `scripts/migrate_chroma_to_sqlite_vec.py`의 직접 INSERT: stamp(`max(rowid)`).
  - `opencrab/pack/load.py`의 `_vec_meta_update`와 `scripts/backfill_space.py`의 메타데이터 UPDATE: 캐시가 메타데이터를 담지 않는다. A4는 메타데이터를 질의 때 읽는다. partition 값은 바뀌지 않는다.
  - `scripts/migrate_add_binary_quantization.py`의 표 재생성: B4의 지원 범위 밖(서비스 정지 요구).

### 2.3 C: 시험(#708과 각 이슈의 회귀 시험)

시험은 새 파일 `tests/test_vector_ann_scope_freshness.py`에 둔다. 두 모드를 모두 도는 시험은 다섯 파일 모드(`shared=None`)와 단일 파일 모드(`SharedSqliteFile`)로 매개변수화한다.

- `test_scoped_space_filter_matches_exact_reference`: 팩을 `_PACK_KNN_MAX`보다 많이 실제로 만든다. 질의와 가까운 다른 공간의 범위 안 행이 R개보다 많고 요청 공간의 행은 그보다 멀다. 요청 공간의 행은 T개보다 적고 서로의 거리 차가 int8 오차보다 크다. 결과 id 목록이 팩별 정확 KNN에 같은 조건을 적용한 정답과 같다. base에서 실패한다.
- `test_scoped_candidates_widen_past_the_first_block`: T를 작게 만든다(작은 `ann_coarse_k`와 `_VEC0_K_MAX` 패치). 조건에 맞는 행이 첫 블록 밖에 있는 질의와, 범위 행이 전역 hamming 상위 T개 밖에 있는 팩만 거르는 질의에서 결과가 정답과 같다.
- `test_extra_pack_operators_stay_in_the_candidate_filter`: 팩만 거르는 질의 두 개를 쓴다. 하나는 한 `pack_id` 조건에 33개 팩의 `$in`과 가장 가까운 팩의 `$ne`를 함께 둔다. 다른 하나는 `$and`에 33개 이상 팩의 `$in` 절과 그 가운데 먼 팩 몇 개의 `$in` 절을 함께 둔다. 두 질의 모두 결과가 조건을 만족하고 결과 수가 n이다. 다른 조건이 있는 질의에서 같은 `pack_id` 조건에 `$ne`를 둔 경우도 같다.
- `test_pack_only_scope_reads_no_metadata`: 팩만 거르는 범위 질의는 후보 단계에서 SQL을 실행하지 않는다.
- `test_missing_partition_layout_falls_back_to_exact_path`: 캐시에 팩 값이 없으면 범위 질의가 경고를 남기고 정확 경로의 결과와 같은 결과를 낸다. 그 뒤에도 캐시는 남아 있고 전역 질의는 재빌드 없이 ANN으로 답한다.
- `test_other_process_pack_delete_is_not_a_candidate`: 하위 프로세스가 가장 큰 rowid를 갖지 않은 팩의 행을 지운다. 같은 스레드의 다음 질의와 새 스레드의 첫 질의에서 전역 질의와 범위 질의 모두 지운 id를 정밀 재계산 단계에 넘기지 않는다. base에서 실패한다.
- `test_other_process_non_max_row_delete_is_not_a_candidate`: 하위 프로세스가 가장 큰 rowid가 아닌 행 하나를 지운다. 같은 단언이다. base에서 실패한다.
- `test_same_connection_write_by_another_store_is_seen`: 단일 파일 모드에서 같은 연결을 쓰는 두 저장소 객체 가운데 B가 가장 큰 rowid가 아닌 행을 지운다. A의 다음 질의가 지운 id를 정밀 재계산에 넘기지 않는다. base에서 실패한다. B가 행을 넣은 경우에는 A의 다음 질의가 새 id를 후보로 쓴다.
- `test_waiting_queries_after_non_vector_commit_build_at_most_once`: 질의 스레드 네 개가 각자 한 번 질의해 기록을 남긴다. 캐시를 비우고 다른 연결이 비벡터 commit을 한다. 네 스레드가 동시에 질의하고 첫 빌드가 끝날 때까지 나머지가 락에서 기다린다. 빌드 호출이 1회 이하이고 네 질의 모두 정확 경로를 타지 않는다. base에서 실패한다.
- `test_non_vector_commit_keeps_a_warm_cache`: 따뜻한 캐시에서 다른 연결의 비벡터 commit을 여러 번 끼운 질의가 재빌드하지 않는다.
- `test_older_snapshot_does_not_replace_a_newer_cache`: 단일 파일 모드에서 질의 X가 스냅숏을 고정하고 빌드 락 앞에서 멈춘다. 다른 프로세스가 벡터를 바꾸고 질의 Y가 새 캐시를 설치한다. X가 이어 가면 X는 빌드하지 않고 설치된 캐시는 Y의 것이다. base에서 실패한다.
- `test_insert_paths_invalidate_after_commit`: `add_texts`, `upsert_texts`, `upsert_precomputed`, `import_vectors`마다 쓰기 본문이 끝나고 commit하기 전에는 캐시와 `epoch`가 그대로이고 commit 뒤에는 캐시가 비고 `epoch`가 하나 오른다. 단일 파일 모드는 쓰기 구간 안에서 구간 commit 전까지 유지한다. 호출을 지우거나 commit 앞으로 옮긴 변이에서 실패한다.
- `test_reset_collection_invalidates_after_commit`: 다섯 파일 모드에서 같은 단언이다. 전환 스키마(`pack_delete_operations` 표)가 있는 단일 모드는 `reset_collection`을 거부하므로 시험하지 않는다.
- `test_pack_delete_sql_branch_invalidates_after_commit`: 다섯 파일 모드의 `_delete_pack_vectors`에서 연결의 commit 시점에 캐시가 그대로다. 헬퍼 호출을 commit 앞으로 옮긴 변이에서 실패한다.
- `test_drop_waits_for_the_epoch_lock`: 다른 스레드가 `_ann_epoch_lock`을 쥔 동안 `_drop_ann_cache`는 캐시와 `epoch`를 바꾸지 않는다. 락을 뺀 변이에서 실패한다.

기존 시험 `tests/test_single_file_vector_ann.py`의 세 대역(`_ann_cache_fresh` 바꿔 끼우기, `_conn_dv`의 `get` 가로채기, `_filter_candidates_by_pack` 항등 대역)은 새 내부 이름으로 옮긴다. 각 시험의 목적은 그대로 둔다. 항등 대역 시험의 목적은 후보 판정이 없어도 최종 후필터가 접근을 정한다는 것이다.

## 3. 호출자와 형제 경로

- 바뀌는 메서드의 제품 코드 호출자(시험 제외): `_ann_cache_fresh`와 `_build_ann_cache`는 `_get_ann_cache`만 부른다. 새 후보 도우미는 `_knn_bit_rerank`만 부른다. `_knn_bit_rerank`는 `_select_query_mode`만 부르고, `_select_query_mode`는 `query()`만 부른다. 재현: `grep -rn -E '_ann_cache_fresh|_build_ann_cache|_filter_candidates_by_pack|_knn_bit_rerank|_select_query_mode|_conn_dv' opencrab scripts tests`.
- 형제 경로: 제품 코드에서 ANN 캐시를 소유하는 클래스는 `SqliteVecStore`뿐이다. `opencrab/pack/load.py`의 헬퍼는 그 객체의 무효화 훅만 부른다. `ChromaStore`와 `PgVectorStore`에는 이 경로가 없다. 재현: `grep -rln '_ann_cache' opencrab`.
- 가동 중인 서비스 DB의 vec0 표를 바꾸는 저장소 밖 쓰기는 B9의 목록이 전부다. 제외한 두 스크립트도 B9에 적었다. 재현: `grep -rnE '(DELETE FROM|INSERT INTO|INSERT OR [A-Z]+ INTO|UPDATE) *(\{[^}]*(table|collection|_table)[^}]*\}|vectors_kure)' opencrab scripts apps`, `grep -rn -E '(INSERT INTO|DELETE FROM|UPDATE) \{tbl\}' scripts`(앞 패턴이 놓치는 `migrate_chroma_to_sqlite_vec.py`의 형식), `grep -rn 'DROP TABLE' scripts opencrab`. 이 검색에 걸린 다른 쓰기는 PostgreSQL 표, 문서와 그래프 표(원장 표와 공용 INSERT 생성기의 호출 포함), BM25 FTS 표, `scripts/migrate_to_local.py`가 옮기는 SQL 저장소 표를 대상으로 한다.

## 4. SOLID 판정

1. 단일 책임: 새 후보 도우미의 호출자는 `_knn_bit_rerank` 하나다. 나눌 근거가 없다.
2. 개방 폐쇄: 팩만 거르는 범위와 다른 조건이 있는 범위가 한 도우미를 쓴다. 두 경우의 차이는 메타데이터를 읽을지 하나다. 베낀 분기를 만들지 않는다.
3. 리스코프 치환: 새 도우미는 `_filter_candidates_by_pack`처럼 캐시 행 번호 배열을 돌려준다. 그 이름을 바꿔 끼우던 시험은 2.3의 마지막 문단대로 옮긴다.
4. 인터페이스 분리: 도우미는 캐시, hamming 거리, 팩 범위, 후보 조건(없으면 None), 후보 예산을 받고 모두 읽는다.
5. 의존 역전: 바꿔 끼울 구현이 없다. 해당 없음.

## 5. 받아들임 기준

- AC1(#705): 두 모드, `ann="binary"`, 팩 수가 `_PACK_KNN_MAX`보다 많은 데이터에서 다른 조건이 있는 범위 질의의 결과가 팩별 정확 KNN 정답과 같다. 이 기준은 2.3 첫 시험의 데이터(맞는 행이 T개보다 적고 거리 차가 int8 오차보다 큰 데이터)에 한정한다. base 코드에서 그 시험이 실패한다.
- AC2(#705): 맞는 행이 첫 블록 밖에 있어도 후보 단계가 찾는다. 팩만 거르는 범위 질의도 같다. 팩만 거르는 질의와 다른 조건이 있는 질의 모두에서 한 `pack_id` 조건의 다른 연산과 둘째 팩 절도 후보 판정에 든다. 후보 단계의 실패는 캐시를 비우지 않는다.
- AC3(#705): 결과에 범위 밖 팩이나 조건에 맞지 않는 행이 없다. 기존 범위 시험이 그대로 통과한다. 팩만 거르는 범위 질의의 후보 단계는 SQL을 실행하지 않는다.
- AC4(#706): 다른 프로세스가 팩을 지운 뒤 다음 질의(같은 스레드와 새 스레드, 전역과 범위)가 지운 id를 정밀 재계산에 넘기지 않는다. 가장 큰 rowid가 아닌 행 하나를 지운 경우도 같다. 두 모드에서 base 코드의 그 시험이 실패한다.
- AC5(#706): 같은 연결을 쓰는 다른 저장소 객체의 삭제와 삽입을 다음 질의가 반영한다. 가장 큰 rowid가 아닌 행의 삭제에서 base 코드의 그 시험이 실패한다.
- AC6(#707): 비벡터 commit 직후 질의 스레드 네 개가 동시에 질의하면 빌드 호출이 1회 이하이고 네 질의 모두 ANN 경로로 답한다. 두 모드에서 base 코드의 그 시험이 실패한다. 따뜻한 캐시는 비벡터 commit으로 재빌드하지 않는다.
- AC7(#707): 더 오래된 스냅숏의 질의가 더 새 캐시를 덮어쓰지 않는다. base 코드에서 그 시험이 실패한다.
- AC8(#708): 2.3의 무효화 순서 시험이 base 코드에서 통과하고, 대응하는 변이를 넣으면 실패한다. 변이는 `docs/gate-recipes.md` 6절 역변이 소절대로 폐기용 checkout에서 현재 HEAD 기준으로 넣는다.
- AC9(지연과 회수율): 측정 기록의 같은 합성 DB와 같은 heavy-run 틀에서 수정 전후를 잰다.
  - `scope`와 `scope_common`의 중앙값은 base보다 크지 않다.
  - 범위 항목마다 `recall_vs_exact`가 base보다 낮지 않다.
  - `scope`, `scope_common`, `scope_rare`, `scope_absent`의 `recall_vs_exact`는 0.95 이상이다.
  - `scope_offcluster`의 `recall_vs_exact`는 같은 후보 규칙을 시뮬레이션한 값과 함께 기록한다.
  - 희소 조건과 없는 조건의 최악 지연, 코퍼스 일부(팩 33개)만 덮는 범위 질의의 지연, 신선도 첫 단계와 stamp 읽기의 비용, 전역 질의 중앙값, 캐시 빌드 시간을 기록한다.
- AC10(회귀): 전체 시험 묶음을 base와 시험 id별로 대사해 새 실패가 0이다(`docs/gate-recipes.md` 6절).

## 6. 범위 밖

- `ann=""`의 큰 범위 경로(전역 정확 KNN k=`_VEC0_K_MAX`와 후필터, #147 3.4(c)의 문서화된 근사)는 바꾸지 않는다. 후속 이슈로 올린다.
- 팩 조건 없이 다른 조건만 있는 질의(정확 경로)는 바꾸지 않는다. 후속 이슈로 올린다.
- 다섯 파일 모드의 캐시 빌드를 한 읽기 트랜잭션으로 묶는 일은 하지 않는다.
- 빌드가 첫 벡터 열을 `embedding`으로 보고 `{table}_vector_chunks00`을 읽는 기존 가정은 바꾸지 않는다.
- `opencrab/pack/load.py`는 수정하지 않는다. 시험만 그 경로를 부른다.

## 7. 위험과 되돌리기

- 희소하거나 없는 조건은 후보 단계가 범위 행 전체의 메타데이터를 읽게 만든다. 결과는 정답에 가까워지지만 그 질의는 느려진다. 최악 지연은 측정 기록에 남긴다.
- 조건에 맞는 행이 모두 질의와 먼 데이터에서는 hamming 순서가 정답 순서와 덜 맞는다. 그런 질의의 회수율은 같은 규칙의 시뮬레이션 값과 함께 측정 기록에 남긴다. `VECTOR_ANN_COARSE_K`를 4096보다 크게 하면 후보 예산이 커진다. 후보 순서를 int8 점수로 정하는 대안은 질의마다 전체 캐시를 채점하는 비용 때문에 택하지 않는다.
- 다른 연결의 commit이나 같은 연결의 쓰기가 잦으면 질의마다 stamp 읽기(`count(*)`)가 든다. 비용은 측정 기록에 남긴다.
- B8의 경합에서 질의 하나가 A7의 정확 경로로 간다. 그 질의의 범위 결과는 #147 3.4(c)의 근사다. 이 근사는 #739가 해소했다. 지금의 규칙과 갈래별 기록(#742)은 `docs/vector-backends.md` 4.1에 있다.
- shadow 표 직접 읽기는 vec0 내부 형식에 기댄다. 빌드가 이미 같은 형식(`_rowids`, `_vector_chunks00`)에 기대고 있다. 형식이 다르면 A7대로 간다.
- 되돌리기: 코드 변경이므로 `git revert`로 종전 동작에 돌아간다. 데이터 형식과 스키마는 바꾸지 않는다.

## 8. 문서 반영 계획

- `README.md`의 `VECTOR_ANN`, `VECTOR_ANN_COARSE_K` 행: 큰 범위 질의도 binary 경로를 타고, 그때 후보 예산이 `max(VECTOR_ANN_COARSE_K, 4096)`개의 조건에 맞는 행이라는 의미를 적는다.
- `docs/vector-backends.md` 4.1: 신선도 문단, "pack-scoped 검색과 잔여 필터 쿼리는 ANN을 타지 않는다" 문단, 환경변수 표의 `VECTOR_ANN_COARSE_K` 행을 A와 B에 맞춘다.
- `opencrab/stores/sqlite_vec_store.py`의 모듈 docstring, `query()`의 큰 범위 주석, `_select_query_mode`, `_knn_bit_rerank`, `_ann_cache_fresh`, `_AnnCache`의 docstring을 A와 B에 맞춘다. `__init__` docstring의 `ann_coarse_k` 설명과 `opencrab/config.py`의 `vector_ann_coarse_k` 주석은 코드에 없는 4096 클램프를 적고 있으므로 실제 의미(전역 질의의 coarse 후보 수, 큰 범위 질의의 후보 예산 하한 4096)로 고친다.
- `docs/issue-671-single-db-conversion.md` 9.3 D와 9.7의 알려진 한계(#706, #707)와 9.4, 9.3 F의 #705 언급에 이 설계로 해소했다는 연결을 단다. 9.3 E의 대기 규칙에는 B8의 규칙을 잇고, 같은 절의 "#707이 추적한다"에도 해소 연결을 단다.
- 이 저장소에는 저장소 전체의 변경 기록 규약 파일이 없다.
- 버전 체계는 `docs/migrations.md` 1절이다. 이 변경은 공개 API와 저장소 배치를 바꾸지 않는 결함 수정이라 PATCH 범주다. 설정 키는 그대로이고 범위 질의에서의 의미만 위 문서에 적는다. 1.0.0 이후의 결함 수정 PR(#730, #731, #738)은 버전을 올리지 않았다. 그래서 이 PR은 버전을 올리지 않는다.
- 측정 기록 `docs/records/issue-705-ann-scope-2026-12-01.md`와 재현 스크립트 `scripts/qa/bench_ann_scope.py`(하위 명령 `schema`, `build`, `measure`. `measure --reference`는 정답 대조와 A4와 같은 블록 규칙의 시뮬레이션 값을 함께 낸다)를 구현 단계에서 더한다. 설계 시점의 측정은 작업용 스크립트로 했다. 그 시뮬레이션은 후보를 정확히 T개로 자른 참고 규칙이며 A4의 블록 규칙과 다르다.

## 9. 구현 후 검증 1회차 지적의 수정

구현 후 검증 1회차에서 필수 채널이 차단 4건을 냈다. 아래는 그 수정의 동작 요구, 받아들임 기준, 시험이다. 2절에서 5절의 다른 요구는 그대로다.

### 9.1 열린 트랜잭션 안의 질의 (차단 1)

- 결함: 다섯 파일 모드는 연결에 쓰기 트랜잭션이 열려 있어도 ANN을 탄다. 그 안의 질의는 미커밋 상태로 캐시를 빌드하고 B2의 기록을 남길 수 있다. 롤백은 행을 되돌리지만 `total_changes`를 되돌리지 않는다. 그래서 롤백 뒤 질의가 빠른 경로로 미커밋 상태의 캐시를 쓴다. base는 질의마다 `max(rowid)`를 비교해 이 경우를 잡았다.
- C1: 다섯 파일 모드에서 질의하는 연결에 트랜잭션이 열려 있으면(`in_transaction`) 그 질의는 ANN을 타지 않고 정확 경로로 간다. 단일 파일 모드가 이미 따르는 규칙(#671, 열린 트랜잭션 안에서는 ANN 없음)과 같다. 그래서 캐시의 빌드, 신선도 판정, B2 기록은 미커밋 쓰기가 없는 연결에서만 일어난다. 단일 파일 모드의 ANN은 질의 자신의 읽기 스냅숏 안에서만 돌고 그 스냅숏은 쓰지 않는다.
- 범위: 다섯 파일 모드에서 열린 트랜잭션 안의 질의만 바뀐다. 그 질의는 ANN 없이 자기 트랜잭션의 미커밋 쓰기를 본다. 팩 값을 밀어 넣을 수 있는 질의(`pack_id`가 값 하나이거나 `$in` 목록)는 팩이 32개 이하이면 팩별 정확 KNN을 쓴다. 팩 값을 뽑지 못하는 질의(팩 조건 없음, `$eq` 같은 다른 연산자)는 전역 정확 KNN 뒤에 조건을 적용한다. 팩 값이 32개보다 많은 범위 질의는 전역 KNN 상위 `_VEC0_K_MAX`개를 거르는 #147 3.4(c)의 근사 경로를 쓴다(#739와 같은 경로). 어느 경우든 팩 아닌 잔여 조건은 KNN 뒤에 거르므로 그 결과의 완전성은 이 절이 바꾸지 않는다.

### 9.2 표 이름의 대소문자 (차단 2)

- 결함: `_ann_layout`은 `sqlite_master`에서 표 정의를 이름의 정확한 일치로 찾는다. SQLite 식별자는 ASCII 대소문자를 구별하지 않고 저장소는 대소문자만 다른 설정 이름을 같은 표로 받는다(`tests/test_single_vector_table_guard.py`의 T7). 대소문자가 다른 이름으로 연 저장소는 배치를 찾지 못해 A7의 정확 경로로 간다. base의 큰 범위 질의는 ANN을 탔다.
- C2: 표 정의 조회는 SQLite의 식별자 비교 규칙대로 ASCII 대소문자를 구별하지 않는다.

### 9.3 메타데이터 읽기 단위 (차단 3)

- 결함: A4의 첫 블록은 `budget`개이고 블록 상한 `_ANN_BLOCK_MAX`는 둘째 블록부터 걸린다. `VECTOR_ANN_COARSE_K`를 상한보다 크게 잡으면 한 SQL 문이 상한보다 많은 행의 메타데이터를 한 번에 읽는다.
- C3: 메타데이터를 읽는 SQL 문 하나는 `_ANN_BLOCK_MAX`개 이하의 행만 읽는다. A4의 논리 블록(크기, 순서, 멈춤 조건)과 후보 집합은 그대로다. 블록이 상한보다 크면 같은 블록을 상한 단위로 나눠 읽는다.
- C3a: 한 논리 블록의 조각들은 같은 커밋 상태를 읽는다. 단일 파일 모드의 ANN 질의는 이미 자기 읽기 스냅숏 안에 있다. 다섯 파일 모드의 질의는 스냅숏을 열지 않으므로, 블록을 둘 이상의 조각으로 읽을 때는 그 조각들을 읽기 트랜잭션 하나로 묶고 끝나면 닫는다. C1에 따라 다섯 파일 모드의 ANN 질의는 열린 트랜잭션이 없는 연결에서만 돌므로 이 읽기 트랜잭션은 쓰기와 겹치지 않는다. 블록 하나를 한 문장으로 읽는 경우와 블록 사이의 읽기는 지금과 같다.

### 9.4 AC5 시험의 base 도달 (차단 4)

- 결함: 강화한 AC5 시험은 예열 성공 조건으로 base에 없는 내부 필드를 읽는다. base에서 그 시험은 삭제 동작에 닿기 전에 속성 오류로 끝난다. AC5는 삭제 뒤 후보에서 base가 실패할 것을 요구한다.
- C4: AC5 시험은 두 번의 예열 질의를 유지하고 base에 없는 내부 필드를 성공 조건에서 뺀다. 연결 폐기 시험(2.3의 빠른 경로 기록 시험)도 옛 연결의 `data_version`과 `total_changes`를 연결에서 직접 읽어 base에서 동작 단언까지 간다.

### 9.5 받아들임 기준과 시험

- AC11(C1): 다섯 파일 모드에서 열린 트랜잭션 안에서 행을 지우고 두 번 질의한 뒤 롤백하면, 다음 질의의 결과와 후보에 그 행이 있다. 트랜잭션 안의 두 질의는 캐시를 빌드하지 않는다. 수정 전 코드에서 이 시험이 실패한다.
- AC12(C2): 소문자 이름으로 만든 표를 대문자 이름으로 연 저장소에서 표 배치를 찾고, 큰 범위 공간 조건 질의가 정확 경로로 가지 않고 ANN 경로(정밀 재계산)로 답한다. 수정 전 코드에서 이 시험이 실패한다. 두 모드에서 돈다.
- AC13(C3): 블록 상한을 줄이고 후보 예산을 그보다 크게 둔 질의에서, 메타데이터를 읽는 SQL 문마다 읽는 행 수가 상한 이하이고 결과는 정확 정답과 같다. 수정 전 코드에서 이 시험이 실패한다.
- AC14(C3a): 다섯 파일 모드에서 한 블록을 두 조각으로 읽는 사이에 다른 연결이 두 조각에 하나씩 든 두 행을 한 트랜잭션으로 지우고 commit하면, 그 블록의 후보에는 두 행이 모두 있거나 모두 없다. 조각 읽기를 읽기 트랜잭션으로 묶지 않은 변이에서 이 시험이 실패한다.
- AC5의 시험(C4)은 base에서 삭제한 행이 후보에 남아 실패한다.
- AC1과 블록 확장 시험은 ANN 경로가 답했다는 것을 정밀 재계산 호출로 확인한다. 후보 단계가 실패해 정확 경로로 답한 경우와 구별하기 위해서다.
- 역변이: 9.1에서 9.3의 수정을 하나씩 되돌리면 대응 시험이 실패한다.

### 9.6 블록이 연 읽기 트랜잭션의 시작 예외 (구현 후 검증 2회차 차단 1)

- 결함: C3a의 읽기 트랜잭션을 여는 `BEGIN`이 예외 처리 구간 밖에 있다. SQLite는 트랜잭션을 연 뒤에도 그 문장에서 예외를 낼 수 있다(실행 중단 등). 그때 트랜잭션이 열린 채 남는다. 질의는 A7의 정확 경로(전역 KNN 뒤 후필터)로 답하므로 결과에는 드러나지 않는다. 그러나 그 스레드의 연결은 트랜잭션 안에 머문다. 다음 질의는 C1에 따라 ANN을 타지 못하고, 명시적으로 쓰기 트랜잭션을 여는 문장(`BEGIN IMMEDIATE`)은 실패한다. 저장소의 쓰기는 남은 트랜잭션 안에서 돌고 그 commit이 트랜잭션을 닫는다.
- C5: 블록이 여는 읽기 트랜잭션은 시작 문장부터 같은 예외 처리 구간 안에 둔다. 시작 문장이나 조각 읽기에서 예외가 나면 블록이 연 트랜잭션을 닫고 예외를 호출자에게 넘긴다. 블록이 열지 않은 트랜잭션(호출자가 이미 연 트랜잭션, 단일 파일 모드의 질의 스냅숏)은 닫지 않는다. 단일 파일 모드 `query()`의 스냅숏 열기와 같은 형태다.
- AC15(C5): 다섯 파일 모드에서 둘 이상의 조각을 읽는 블록에 두 가지 예외를 주입한다. 하나는 트랜잭션을 연 뒤 시작 문장이 내는 예외이고, 다른 하나는 둘째 조각 읽기의 예외다. 두 경우 모두 예외가 호출자에게 전해지고, 그 뒤 연결에 열린 트랜잭션이 없으며, 같은 연결의 다음 쓰기가 성공한다. 시작 문장을 예외 처리 구간 밖으로 옮긴 변이와 닫기를 지운 변이에서 이 시험이 실패한다.
