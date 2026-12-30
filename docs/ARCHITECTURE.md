# LocalCrab Store Architecture

## 목차

1. [스토어 구조](#1-스토어-구조)
2. [LocalSQLDocStore 선택 근거](#2-localsqldocstore-선택-근거)
3. [DuckDB 검토 결과 — 기각](#3-duckdb-검토-결과--기각)
4. [그래프 저장소](#4-그래프-저장소)
5. [마이그레이션 절차](#5-마이그레이션-절차)
6. [BM25 커버리지 경고](#6-bm25-커버리지-경고)
7. [SQLite 버전 요구사항](#7-sqlite-버전-요구사항)
8. [임베딩 백엔드 (EMBEDDING_BACKEND)](#8-임베딩-백엔드-embedding_backend)
9. [그래프/문서 노드 키 집합 정합성 (#317, #404)](#9-그래프문서-노드-키-집합-정합성-317-404)
10. [질의 결과의 동일 본문 접기 (#482)](#10-질의-결과의-동일-본문-접기-482)
11. [질의 응답 크기 처리 (#511)](#11-질의-응답-크기-처리-511)
12. [기존 읽기의 판본 행 제외 (#841)](#12-기존-읽기의-판본-행-제외-841)
13. [혼합 검색의 시점 판본 (#842)](#13-혼합-검색의-시점-판본-842)
14. [판본 저장 구조와 켜짐 판정 (#839~#882)](#14-판본-저장-구조와-켜짐-판정-839882)
15. [REST 쓰기의 상태 코드 (#927, #948, #952)](#15-rest-쓰기의-상태-코드-927-948-952)
16. [REST 요청 본문의 입력 오류 (#644, #678, #1010)](#16-rest-요청-본문의-입력-오류-644-678-1010)
17. [질의 도중 읽기 범위가 줄어드는 경우 (#826)](#17-질의-도중-읽기-범위가-줄어드는-경우-826)
18. [REST 사용량 집계 (#960)](#18-rest-사용량-집계-960)
19. [사용량을 나타내는 세 값의 역할 (#116, #949)](#19-사용량을-나타내는-세-값의-역할-116-949)
20. [검색 단계의 실패 (#1128)](#20-검색-단계의-실패-1128)

---

## 1. 스토어 구조

LocalCrab은 `STORAGE_MODE` 환경변수로 저장소 백엔드 둘 중 하나를 선택한다:
`sqlite`(기본)와 `pg`(4스토어 전부 PostgreSQL 통합). `sqlite`의 옛 이름 `local`도 받는다. 설정 검증이
`sqlite`로 바꾸고 프로세스마다 한 번 경고하므로 코드는 새 이름만 비교한다
(`opencrab/config.py`의 `canonical_storage_mode`).

새 설치의 `sqlite` 모드는 네 스토어가 `single.db` 하나를 함께 쓴다(#973). 표의 파일 이름은 전부터 쓰던 다섯 파일 배치의
것이다. 어느 배치인지는 데이터 폴더를 보고 정한다([이관 문서 2절](./migrations.md#2-버전과-저장소-배치)).

| 스토어 역할 | sqlite 모드 | pg 모드 |
| --- | --- | --- |
| 그래프 | `LocalGraphStore` (`graph.db`, SQLite) | `PGGraphStore` (공유 SQLAlchemy 엔진) |
| 문서 | `LocalSQLDocStore` (`doc_store.db`, SQLite) | `PgDocStore` (공유 엔진) |
| 벡터 | `SqliteVecStore` (`vectors.db`, SQLite) | `PgVectorStore` (공유 엔진, HNSW) |
| SQL | `SQLStore` (`opencrab.db`, SQLite) | `SQLStore` (`POSTGRES_URL`, 공유 엔진) |

2.0.0에서 `docker`(Neo4j, MongoDB, Chroma HTTP)와 `kuzu` 모드, `VECTOR_BACKEND=chroma`,
`EMBEDDING_BACKEND=local`을 지웠다(#773). 네 값은 설정 검증에서 이유와 대안을 담은 오류로
거부한다(`opencrab/config.py`의 `_REMOVED_VALUES`). 값만 바꾼 배포가 빈 저장소로 뜨지 않도록
`make_graph_store`는 `LOCAL_DATA_DIR`에 옛 데이터(`graph.kuzu`, 벡터가 든 `chroma/`)가 있고 그
자리를 이은 저장소가 비어 있으면 `UnmigratedDataError`로 시작을 막는다
(`opencrab/stores/_legacy_data.py`). 이관은 이관 문서의
[6절](./migrations.md#6-chroma에서-sqlite-vec로)과 [8절](./migrations.md#8-지운-백엔드에서-sqlite로)에 있다.

`pg` 모드는 `is_local=False`다.
네 저장소는 factory가 `POSTGRES_URL`별로 만든 SQLAlchemy 엔진과 연결 풀을 공유한다(`_get_pg_engine`). 설치는 `pip install ".[pg]"`로 한다. 벡터 구성은 [pgvector 절](./vector-backends.md)을 참조한다.

판본 표는 저장소를 열 때 만들지 않는다. [판본 설치](./migrations.md#12-postgresql-판본-설치와-복원)가 `public` 스키마에 기록선, 판본 표, 삭제 표식, 보호 트리거를 만든다. `record_clock` 한 행과 `record_tx` 순번 0 행이 있어야 한다. `versions verify`는 실제 표와 색인, 함수, 트리거를 기대 정의와 대조한다. 설치한 저장소에서는 공개 입구의 판본 쓰기, 판본 팩 fork, 시점 혼합 검색이 열린다(#882). 네 저장소가 같은 엔진과 스키마일 때만 판본 저장소로 본다. 두 백엔드의 판본 표 구성과 켜짐 판정은 [14절](#14-판본-저장-구조와-켜짐-판정-839882)에 모았다.

**운영 권장 구성**: 기본은 `sqlite` — 4스토어(graph/doc/sql/vector)를 SQLite 단일
규율로 통일해 백업(디렉터리 1개 파일 복사)·정합성 관리 대상을 1개로 줄인다.
실시간 동시 write(MCP 서빙 중 백그라운드 로더)가 확정 요구이거나 벡터가 수백만
스케일이면 **`pg` 모드(PostgreSQL 단일 통합)**로 이행한다. MVCC로 리더가 라이터를
막지 않고 그래프, 벡터, 문서, 등록부가 단일 커넥션 풀을 공유한다.

벡터 백엔드는 `VECTOR_BACKEND`(미설정 시 `STORAGE_MODE`를 따름)로 선택한다. 상세 규칙·매트릭스는 §8과 `docs/vector-backends.md` 참고.

### 팩토리 (`opencrab/stores/factory.py`)

```
_get_pg_engine(url)   # pg 모드에서 그래프, 벡터, 문서, 등록부가 URL별 엔진과 연결 풀을 공유한다.

make_graph_store(settings)
    STORAGE_MODE=pg   → PGGraphStore(_get_pg_engine(POSTGRES_URL))
    else              → LocalGraphStore(db_path="<LOCAL_DATA_DIR>/graph.db")
    # 지운 백엔드의 데이터만 남은 폴더이면 UnmigratedDataError

make_doc_store(settings)
    is_local            → LocalSQLDocStore(db_path="<LOCAL_DATA_DIR>/doc_store.db")
    else                → PgDocStore(_get_pg_engine(POSTGRES_URL))

make_vector_store(settings)
    VECTOR_BACKEND(명시. 없으면 STORAGE_MODE=pg는 "pgvector", sqlite는 "sqlite-vec") 로 분기:
      "sqlite-vec" → SqliteVecStore(db_path="<LOCAL_DATA_DIR>/<VECTOR_DB_FILE>")
      "pgvector"   → PgVectorStore(engine or POSTGRES_URL, dim=EMBED_DIM,
                                    collection=EMBED_COLLECTION, ef_search=PG_EF_SEARCH)
                     # STORAGE_MODE=pg → 공유 엔진 주입, 그 외(VECTOR_BACKEND=pgvector 명시)는 자체 엔진

make_sql_store(settings)
    STORAGE_MODE=pg      SQLStore(url=POSTGRES_URL, engine=_get_pg_engine(POSTGRES_URL))
    else                 SQLStore(url=sqlite_file_url("<LOCAL_DATA_DIR>/opencrab.db"))
```

`LOCAL_DATA_DIR` 기본값: `~/.local/share/localcrab` (실행 사용자의 HOME 에서
파생된다 — `config.py::_default_local_data_dir`, 회귀 방지는
`tests/test_config_defaults.py`).

### SQLite 스토어 생성자의 잠금 대기 계약 (#578)

`LocalGraphStore`, `LocalSQLDocStore`, `SqliteVecStore`와 SQLite `SQLStore`는
스키마 부트스트랩을 `write.lock` 안에서 한다. 이 획득이 `WRITE_LOCK_TIMEOUT`을
넘기면 생성자는 이미 연 자원을 닫고 `StoreBootstrapLockTimeoutError`
(`TimeoutError`의 하위 클래스, `opencrab/locking.py`)를 올린다. 스토어를
`available=False`로 남기지 않는다. 불가용 스토어로 이뤄진 MCP 컨텍스트가 게시되면
이후 모든 호출이 그 컨텍스트를 재사용한다. 그러면 검색 레그가 경고 없이 빠진 채
프로세스를 재시작할 때까지 남는다.

컨텍스트 빌드(`opencrab/mcp/tools/__init__.py`의 `_build_context`)는 예외가 나면
아무것도 게시하지 않고, 다음 호출이 처음부터 다시 만든다. 시작 가드(`serve`의
stdio 분기, `opencrab.mcp.server.main`, HTTP lifespan)는 이 예외로 기동을
중단한다.

`status`, `packs repair-registry`, `packs repair-anchors`는 SQL 스토어를 먼저 만든다.
그 생성자가 같은 데이터 디렉터리의 `write.lock` 때문에 이 예외를 올리면 세 명령은
종료 코드 1로 끝난다. 세 명령은 그래프, 벡터, 문서 스토어를 `_optional_store`로
만든다. `_optional_store`는 그 생성에서 난
이 예외를 잡아 `None`을 돌려주므로, SQL 스토어가 열린 뒤에는 명령이 계속된다
(예: 벡터 DB 파일이 하위 디렉터리에 있고 그 디렉터리의 잠금만 점유된 경우).
SQLite에서 `packs repair-registry`와 `packs repair-anchors`의 미리보기(`--apply` 없음)는
저장소에 쓰지 않으므로 이 잠금을 기다리지 않는다(#1455).

잠금과 무관한 초기화 실패(손상된 파일, 확장 로드 실패 등)는 종전대로
`available=False`로 남는다. 재현 명령:
`pytest tests/test_store_bootstrap_lock_timeout_578.py`.

단일 모드만 잠금 없는 부트스트랩을 쓴다(#691). 결속을 검증한 단일 파일에서 판정 전용 읽기
연결이 스키마가 최신(잠금 경로가 아무것도 바꾸지 않을 상태)이라고 판정하면, 네 생성자는
`write.lock` 없이 잠금 경로와 같은 플래그로 끝난다. 판정이 불확실하면 잠금 경로로 간다.
다섯 파일 모드는 유지보수 스크립트가 `write.lock`을 파일 교체 장벽으로 쓰므로 기존 동작을
유지한다. 재현 명령: `pytest tests/test_store_lock_free_bootstrap_691.py`.

그래프 스키마 판정은 필수 보조 색인 네 개에 엣지 팩 색인 `idx_edges_pack`이 더 있어도 최신으로
본다(#822). 이름과 정의가 정확히 같은 색인만 받고, 그 이름의 다른 정의나 모르는 색인이 있으면
쓰기를 거부한다. SQLite 저장소는 첫 그래프 변경이 자기 쓰기 트랜잭션 안에서 이 색인을 만든다.
생성자와 읽기는 만들지 않는다. PostgreSQL 저장소는 색인을 받기만 하고 만들지 않는다. 되돌리는
절차는 [이관 문서 13절](migrations.md#13-엣지-팩-색인과-옛-코드로-되돌리기)에 있다. 재현 명령:
`pytest tests/test_issue822_edge_pack_index.py tests/test_issue822_edge_pack_index_build.py`.

들어오는 엣지 색인 `idx_edges_in`도 같은 규칙의 선택 색인이다(#1033). 만드는 때만 다르다. 새 SQLite
저장소는 빈 표와 함께 만들고, 있는 저장소는 `opencrab packs incoming-edge-index --apply`만 만든다.
절차는 [이관 문서 18절](migrations.md#18-들어오는-엣지-색인)에 있다. 재현 명령:
`pytest tests/test_issue1033_incoming_edge_index.py`.

문서 저장소에는 선택 색인이 여섯 있다(#975, #1056). 팩 태그의 셋, 사용자의 둘과 감사 기록의 하나다. 새 SQLite
저장소는 빈 표와 함께 만들고, 있는 저장소는 `opencrab packs document-indexes --apply`만 만든다. 손상 JSON 행
하나가 저장소를 열지 못하게 하지 않도록 필수 스키마에 넣지 않는다. 조회는 색인의 식으로 먼저 묻고, SQLite가
손상 행 때문에 거부하면 그 행을 건너뛰는 식으로 다시 묻는다. 절차는
[이관 문서 16절](migrations.md#16-문서-저장소의-선택-색인)에 있다. 재현 명령:
`pytest tests/test_document_indexes.py`.

SQLite 문서 저장소는 첫 원문 저장이 원문 변경 기록 `doc_source_changes`와 트리거 셋을 만든다(#955).
키워드 검색은 이 기록으로 원문 FTS 행 지도의 바뀐 행만 고친다. 단일 SQLite의 쓰기 검사는 정의가
정확히 같은 트리거만 받는다. 동작은 [원문 FTS 문서](issue-814-fts-scope-stats.md), 되돌리는 절차는
[이관 문서 15절](migrations.md#15-원문-변경-기록과-옛-코드로-되돌리기)에 있다. 재현 명령:
`pytest tests/test_issue955_source_change_log.py tests/test_issue955_fts_row_map.py`.

MCP 쓰기 도구는 컨텍스트 초기화 잠금을 `write.lock`보다 먼저 얻는다(#684).
handler는 필요할 때만 컨텍스트를 만든다. 초기화가 끝난 읽기는 이 잠금을 거치지 않는다.
HTTP 서버의 줄에서 기다린 시간, 초기화 잠금 대기와 `write.lock` 대기는 `WRITE_LOCK_TIMEOUT`의 상한을 나눠 쓴다(#986).
쓰기 스레드가 하나라서, 줄에서 기다린 시간을 빼지 않으면 뒤에 선 요청일수록 상한의 몇 배를 기다린다. 묶음 요청의
뒤 항목에는 앞 항목을 기다린 시간도 줄에서 기다린 시간이다. 요청 자신의 임베딩 시간은 넣지 않는다. 남은 시간이
없어도 잠금이 비어 있으면 쓰기를 실행한다. 상한을 넘기면 호출은 `WriteLockBusyError`로 끝나고 handler는 실행되지
않는다. 그때 WARNING `write lock wait timed out: purpose= queued= locks= limit=`가 한 줄 남는다. `queued`는 줄에서,
`locks`는 두 잠금에서 기다린 시간이다. stdio, CLI, REST의 쓰기는 이 줄을 거치지 않는다.
재현 명령: `pytest tests/test_mcp_context_lock_order_684.py tests/test_issue986_queue_wait.py`.

### 쓰기는 임베딩한 뒤 `write.lock`을 잡는다 (#331)

임베딩은 저장소를 읽지 않으면서 쓰기 시간의 대부분을 쓴다. 그래서 MCP 쓰기 도구, REST 쓰기 요청, CLI의
`ingest`, `versions record`, `versions load`는 `opencrab/pack/prepared_write.py`의 `prepared_write`로 잠금을
잡는다. 순서는 다음과 같다.

1. 계획 함수가 쓸 글과 대상 팩의 세대를 읽는다. 아무것도 쓰지 않는다.
2. 글을 임베딩해 요청의 표(`opencrab/stores/_prepared_embeddings.py`)에 둔다. 이때 다른 프로세스는 `write.lock`을
   얻을 수 있다.
3. 잠금을 얻고 팩 세대를 다시 읽는다. 그 사이 팩을 지우고 같은 id로 다시 만들었으면 요청 전체를
   거부한다. MCP와 CLI 판본 명령은 `pack_write_rejected`, REST는 409다("노드, 엣지, 원문에 공통인 거부" 표). 있던 팩에 `create_if_missing=true`로 적재하거나 끊긴 생성을
   잇는 요청은 팩이 지워지기만 했어도 거부한다. 옛 요청이 지운 팩을 되살리지 않는다. 세대는 단일 SQLite 파일과 판본을 설치한 PostgreSQL에만 있다.
4. 쓰기 함수가 인가, 신원 확인과 저장을 한다. 벡터 저장소는 표에서 벡터를 꺼낸다.

계획은 추측이다. 계획이 실패하거나 빗나가도 쓰기를 거부하지 않는다. 표에 없는 글은 잠금 안에서 임베딩한다.
요청마다 INFO `write embeddings: <입구> texts= failed= seconds= under_lock= reasons=`가 한 줄 남는다. `under_lock`은
잠금 안에서 임베딩한 글 수다. 이유는 `no_default_pack`(사용자의 첫 기본 팩), `prepare_failed`(계획 함수의 오류),
`state_changed`(계획 뒤 다른 쓰기가 같은 id를 차지함), `mismatch`(그 밖)다. `mismatch`는 계획 함수가 실제 글과
어긋난 결함을 뜻한다.

`scripts/import_obsidian_vault.py`도 `prepared_write`를 쓴다(#1212). 다만 표에 없는 글은 잠금 안에서 임베딩하지 않고
벡터 없이 저장한 뒤 그 수를 알린다.

팩 적재 스크립트는 `opencrab.pack.load.prepared_load`로 같은 순서를 쓴다(#1058). 부르는 방법은
[팩 계약 계층 6-4절](pack-contract-layer.md#6-4-적재의-임베딩은-writelock을-잡기-전에-끝낼-수-있다-1058)에 있다. 이
입구의 표는 정상 벡터와, 쓸 수 없는 벡터를 받은 글만 갖고 잠금 안에서는 읽기만 한다. 적재는 그런 글을 잠금 안에서 다시
묻지 않고 실패로 센다(#1465). 그래서 이유의 뜻이 조금 다르다. `prepare_failed`는
준비할 때 임베딩이나 계획이 실패한 것까지, `mismatch`는 준비한 뒤 저장소나 입력이 바뀐 것까지 센다.
같은 id의 원문이 저장되지 않아 잠금 안에서 노드의 글을 임베딩한 경우도 다른 사유가 없으면 `mismatch`에 든다(#1252).
`over_limit`는 메모리 상한에서 준비를 멈춘 것이다.

임베딩하는 쓰기 도구를 더할 때는 `@tool(..., writes=True, plan=<계획 함수>)`로 등록한다. 계획 함수를 주지 않아도
저장 결과는 같지만 임베딩이 잠금 안에서 돈다. 질의를 임베딩하는 읽기 도구는 `@tool(..., embeds_query=True)`로
등록한다. 그러지 않으면 임베딩을 기다리는 동안 나머지 읽기의 작업자를 차지한다(#1451). 정비 구간에서 도는
`versions migrate`는 잠금 안에서 임베딩한다. 재현 명령: `pytest tests/test_embed_outside_write_lock.py`.

저장소마다 따로 커밋하는 배치(다섯 파일, 저장소 생성 함수가 만드는 PostgreSQL)도 첫 커밋 앞에서 임베딩한다(#934).
임베딩하는 동안 프로세스가 죽으면 어느 저장소에도 행이 남지 않는다. 다만 팩 적재에서 곧 쓸 원문에 빈 칸을 내준
노드는 그래프와 문서가 먼저 남는다. 원문을 쓰기 전에 멈추면 다음 증분 적재가 빈 칸을 채운다(#1252).
칸이 이미 찼거나 입력 속성에 `space`나 `id`가 있으면 노드 벡터를 미루지 않는다.
`versions load`는 줄마다 임베딩하고 줄마다
잠근다. 팩 세대는 줄마다 임베딩 앞뒤로 견주고, 적재를 시작할 때의 값과도 쓰기 트랜잭션 안에서 견준다(#1001). 중간 줄에서 잠금을 얻지 못하면 앞 줄은 남고 오류로 끝난다. 같은 파일을 다시 적재하면 앞 줄은
`unchanged`이고 나머지가 이어진다. 임베딩이 실패하면 결과는 배치마다 다르다.
모든 저장소를 한 트랜잭션으로 묶는 배치는 아무것도 쓰지 않고, 나머지는 벡터만 빼고 쓴 뒤 그 상태를 응답에 적는다.

---

## 2. LocalSQLDocStore 선택 근거

### 문제: JSON 파일의 O(N) 전체 로드

옛 JSON 문서 저장소(`LocalDocStore`, 2.0.0에서 제거)는 모든 읽기·쓰기에서 JSON 파일 전체를 메모리에 올렸다.

- `_load()`: 전체 파일 역직렬화 — O(N)
- `_save()`: 전체 dict 직렬화 후 atomic rename — O(N)
- `list_nodes(limit=50000)`: 전체 파일 로드 후 슬라이스 — O(N)

### 핫 패스: BM25 캐시 재구성 (2026-06 개선 — 백그라운드 재빌드 + 경량 fingerprint)

`BM25Index` 캐시는 원래 설계 의도("쓰기 시에만 재빌드, 쿼리마다 하지 않음", 커밋
`ab21c95`)대로 동작하도록 정리됐다. 과거 회귀로 (a) dirty면 다음 쿼리가 동기
재빌드를 떠안고 (b) not-dirty여도 매 쿼리 `list_nodes(50000)`+`json.loads`로
fingerprint를 확인하던 비용이 쿼리 hot path에 실려 있었다(코퍼스 ~16만 노드 기준
부하 큼). 현재는:

- **재빌드는 백그라운드 워커**가 수행한다. `invalidate_bm25_cache()`(쓰기 핸들러가
  호출)는 세대 카운터(`_epoch`)를 bump하고 워커를 깨운다(디바운스
  `OPENCRAB_BM25_DEBOUNCE`, 기본 1.5s — 연속 ingest를 1회로 합침). 완료되면 새
  인덱스를 **원자적 참조 교체**로 swap-in한다(단일 프로세스/GIL). 쿼리는 그동안
  기존(약간 stale) 인덱스를 즉시 서빙.
- **메모리 색인의 변경 감지(#552)**. 질의는 `doc_store.bm25_fingerprint()`로
  `doc_nodes` 전체의 행 수와 `MAX(updated_at)`를 읽는다. 둘 중 하나가 색인을 만들 때와 다르면
  `mark_stale()`이 워커를 깨운다. 같은 변경을 여러 번 감지해도 세대 번호(`_epoch`)를 올리지 않는다.
  검색이 잦을 때 워커가 새 색인을 게시하지 못하고 계속 버리던 문제를 막는다([#422](./issue-398-bm25-coverage.md)).
  같은 프로세스에서 메모리 색인을 명시적으로 무효화하면 지문이 같아도 다시 만든다.
  다른 프로세스에서 기존 행을 고쳐 두 값이 그대로면 수정을 감지하지 못한다.
  시계 차이나 늦은 커밋으로 수정 시각이 기존 최댓값보다 이르거나, SQL로 본문만 고치면 생길 수 있다.
  바뀌지 않은 경우와 구별할 수 없어 이때만 경고할 수 없다.
  BM25는 옛 낱말로 후보를 고르고 점수를 매겨 새 낱말을 놓칠 수 있다.
  후보의 소유 팩과 현재 본문은 저장소에서 다시 읽는다.
  PostgreSQL이나 메모리 색인을 쓰는 SQLite에서 다른 프로세스로 적재한 뒤에는 서버를 다시 시작한다.
- **재빌드는 쉬어 가며 한다(#506).** 워커는 한 번 관측하고 빌드한 뒤 그 작업에 걸린
  시간의 두 배가 지날 때까지 다음 빌드를 시작하지 않는다. 쓰기가 계속돼도 워커가
  쉬지 않고 전체 창을 다시 토큰화하는 일을 막는다. 회차가 끝나면 워커는 지난
  인덱스와 폐기된 후보에 대한 지역 참조를 비우고 해제된 메모리를 운영체제에
  돌려준다. 상세: [issue-506-bm25-memory.md](./issue-506-bm25-memory.md).
- 유일한 동기 빌드는 **콜드 스타트**(캐시 없음)뿐. 이 콜드 빌드는 질의 스레드의
  `_bm25_search()`와 백그라운드 워커의 `_rebuild_loop()` 첫 깨어남이라는 두
  호출부를 갖는데, 둘 다 `_Bm25CacheWorker.ensure_built()`를 거쳐 전용 락으로
  직렬화된다(#302) — 어느 한쪽만 실제로 빌드하고 나머지는 그 결과를 재사용한다.

- **팩 스코프 검색은 해당 팩의 문서만 훑는다(#411).** `BM25Index.build`가
  `scope_pack_id` 기준으로 팩별 문서 위치 목록을 함께 만들고, `search`는 요청한
  팩의 목록만 점수 계산한다. 전역 인덱스 전체를 돌며 문서마다 팩을 거르지 않는다.
  결과 집합과 순서는 종전과 같다. 목록은 빌드 시점 스냅샷이며 인덱스와 함께
  `Bm25CacheState`로 발행되므로 새 캐시, 락, epoch 경로가 없다. 후보마다 팩을 다시
  확인하므로 빌드 뒤에 스코프 밖으로 옮겨진 문서는 반환되지 않는다. 스코프 안으로
  옮겨진 문서는 다음 빌드 전까지 찾지 못한다(토큰 목록과 같은 스냅샷 계약).

색인을 다시 만드는 동안에는 이전 색인으로 검색한다. 지문이 그대로인 외부 수정은
다음 무효화나 지문 변경으로 색인을 다시 만들 때까지 반영되지 않을 수 있다.

> **키워드 FTS 레그(2026-06):** BM25는 그래프 **노드 필드**를 색인하므로 청크 **본문**
> 속 약어·표준번호(JASO M345, FB/FC)는 놓칠 수 있다. 이를 보완해 `HybridQuery`는
> 벡터·BM25·그래프에 더해 **키워드 레그**(`_fts_search`)를 추가한다 — doc store가
> `supports_keyword` capability를 노출할 때만 `keyword_search(...)`를 호출(미지원 시 폴백).
> `LocalSQLDocStore`는 `doc_sources` 본문을 SQLite **FTS5**(`doc_sources_fts`,
> `unicode61` 한+영)로 색인한다. SQLite 원문 색인에 넣는 글과 이 색인에 물을 질문에서만 U+318D를 공백 한 칸으로 바꾼다(#1367).
> 저장한 원문과 검색 결과의 글은 그대로이며, 옛 색인은 `opencrab packs source-fts-refresh --apply`로 고친다.
> 원문을 다시 쓰거나 지울 때는 FTS5 content 표의 `source_id`
> 색인(`idx_doc_sources_fts_source_id`)으로 FTS 행을 찾아 rowid로 지운다. 원문이 없는 FTS 행은
> `opencrab packs source-fts-orphans`가 보고하고 `--apply`가 지운다(#642,
> `docs/issue-642-source-fts-lookup.md`). 순위는 FTS5 bm25 식을 요청 팩 범위의 통계로
> 계산하므로 범위 밖 원문이 점수와 순서를 바꾸지 않는다(#814,
> `docs/issue-814-fts-scope-stats.md`). PostgreSQL 문서 저장소도 같은 capability로 구현했다.
> 구현은 `opencrab/stores/local_sql_doc_store.py`와 `opencrab/stores/pg_doc_store.py`를 참고한다.

> **조사가 붙은 이름(#1062):** `ZX90R에서`는 문서의 낱말 `zx90r`과 다른 낱말이 된다. 그래서 질의를 나눌
> 때는 조사를 뺀 이름을 센다. BM25와 재정렬, 원문 FTS, 팩 목록 검색이 `opencrab/ontology/text_cues.py`의
> 규칙 하나를 함께 쓴다. BM25는 이름의 다른 꼴(흔한 조사가 붙은 낱말과 두세 글자 조각)도 찾되 이름보다
> 가볍게 센다. 문서는 이름 하나에 한 몫만 받는다. 이름이 따로 적힌 몫과, 가장 큰 붙은 꼴에 조각을 더한 몫
> 가운데 큰 쪽이다(`bm25.add_up`). 그래서 이름을 여러 조사와 함께 적은 문서도 이름의 몫이 늘지 않는다. 이름이
> 붙은 꼴로만 적힌 노드의 몫은 이름을 따로 적은 노드와 다를 수 있어, 그런 노드의 순위는 조사를 뺀 질의와 같지 않다.
> 색인은 `tokenize`로 만든다. 그 결과를 바꾸면 노드 BM25 색인을 다시 만들어야 한다.

> **한글 낱말의 조각(#1154):** 노드 BM25는 세 글자 이상인 한글 낱말을 두 글자 조각으로도 찾는다. 띄어쓰기나 조사가
> 다른 낱말을 찾기 위해서다. 조각은 서로 독립이 아니므로 낱말처럼 하나씩 세지 않는다. 문서는 낱말 하나에 한 몫만 받는다. 온 낱말의
> 몫, 조사를 뗀 꼴의 몫(0.7), 맞은 조각의 몫을 더한 것 가운데 가장 큰 것이다. 조각 하나의 몫은 서로 다른 조각의 수에 1을
> 더한 수로 나눈 1이다. 보통은 낱말의 글자 수로 나눈 것과 같다. 색인은 숫자의 두 글자 조각을 두지 않으므로, 한글이 없는 세 글자
> 조각(`제123조`의 `123`)도 조각으로 센다. 그래서 조각이 모두 맞아도 온 낱말보다 가볍고, 긴 동사 하나가 짧은 이름보다 무거워지지 않는다. `건축허가기준`으로 물으면 `건축 허가 기준`으로
> 띄어 적은 노드는 반 몫을 받는다. 그 노드는 질의의 드문 다른 낱말이 맞은 노드보다 뒤에 올 수 있다. 한글과 붙은 영문(`LG전자`의
> `lg`)은 이름의 붙은 꼴처럼 0.7로 센다. 두 낱말에 함께 있는 부분(`LG전자 LG화학`의 `lg`)은 어느 낱말의 꼴도 아니며, 꼴의 무게로 따로
> 센다. 그러지 않으면 질의의 낱말 순서가 순위를 바꾼다. 색인은 바뀌지 않고, 찾는 노드도 같다. 재정렬의 낱말
> 점수도 #1305부터 같은 규칙이다([결합 점수](#결합-점수-1257-1258-1292-1305-1314-1322-1338-1373-1432)).

> **조사가 붙은 낱말(#1063):** 원문 FTS는 `해고`, `해고를`, `해고의`를 한 낱말로 센다. 닫힌 조사 목록(`text_cues.PARTICLES`)의
> 꼴만 묶으므로 `해고수당`은 섞이지 않는다. 확실한 식별자(#1322)는 뒤에 다른 말이 붙어도(`KT4417인데`) 따로 찾는다(#1335, SQLite만). 받침과 맞지 않는 조사(`상한가`의 `가`)는 떼지 않는다. 나눌 자리가 둘 이상이면(`어린이나`)
> 요청한 팩의 문서로 가린다. 한 글자 낱말과 숫자는 적힌 꼴로만 찾는다(코드의 끝인 숫자는 조사가 붙은 꼴도 찾는다). 요청한 팩에서 흔한 낱말도 적힌 꼴로만 찾는다.
> 영문이 든 이름과 값(`KT4425`, `250kg`)은 '이다'의 꼴이 붙은 글(`KT4425이다`, `250kg인`)도 찾는다(#1368). 노드 BM25는 조사가 붙은 꼴을 찾는 질의(아래)에서만 그렇게 한다. 한글로 끝나는 낱말과 숫자만 있는 낱말에는
> 붙이지 않는다. `피고인`은 `피고`가 아니고 `4인`은 네 사람이다. `용`도 붙이지 않는다. `KT4425용 필터`는 필터의 글이라, 그런 글이 많으면 `KT4425`를 설명한 글을 밀어낸다.
> 질문에서는 그런 이름과 값 뒤의 '이다'의 꼴, `일 때`, `용`, `짜리`를 떼고도 찾는다(#1379). `250kg이면`은 `250kg`과 적힌 꼴을 함께 찾는다. `A4면`처럼 붙은 말이
> 뜻이 있는 낱말일 수 있기 때문이다. 요청한 팩에 적힌 꼴이 든 글이 있으면 그 글이 앞서도록 이름의 몫을 낮춘다. 규칙은
> `docs/issue-814-fts-scope-stats.md` 3절에 있다. PostgreSQL의 원문 검색도 낱말과 꼴을 같은 규칙으로 나눈다(#1113, 아래). 노드 BM25는 한글을 조각과 조사를 뗀 꼴로 찾는다(#1154). 영문
> 이름은 질의에 한글이 있으면 흔한 조사가 붙은 꼴도 찾는다. 질의에 한글이 없으면 확실한 식별자(`text_cues.sure_names`)만 그렇게
> 찾는다(#1331). `KT4417 error`는 `KT4417은`만 적힌 노드를 찾고, `JSON error`는 `JSON을`만 적힌 노드를 찾지 못한다.

> **코드의 다른 꼴(#1332):** `KT-4417`, `KT 4417`, `KT4417`, `kt_4417`은 한 코드다. 색인은 이음표와 빈칸에서 낱말을 나누므로 꼴이 다르면 겹치는 낱말이 없다. 그래서 질문의 코드를 다른 꼴로 적은
> 글을 질의 때 구문으로 찾아, 질문의 꼴로 적은 것처럼 센다(`code_spell.codes`). 원문 FTS(SQLite), 노드 BM25, 재정렬의 낱말 점수가 함께 쓴다. 색인은 바뀌지 않고, 코드가 없는 질문의 답도 바뀌지 않는다.
> 코드는 영문 글자와 숫자가 모두 있고 붙여 써서 3에서 24글자인 이름이다. 숫자로 시작해 영문으로 끝나는 것(`220V`)은 단위가 붙은 값으로 본다. 영문 2에서 8글자와 숫자를 빈칸 하나로 나눈 것(`KT 4417`)도
> 코드다. 다만 빈칸은 아무 낱말과 숫자나 잇는다. 그래서 질문과 글 모두에서, 숫자에 세는 말이나 단위가 붙은 것(`CPU 90도`, `TV 100만`, `CPU 90%`, `SSD 512GB`), 앞이 영어의 짧은 기능어인 것(`in 2024`, `a 730`. 대문자로만 적은 `IS 300`은 코드다), 소문자 한 글자와 숫자뿐인 것(`m 100`), 소유격의 `s`인 것은 코드로 보지 않는다. 이음표, 밑줄, 빈칸 하나, 영문과 숫자의 경계는 이을 수도 나눌 수도 있다. 셋에서 다섯 글자인 영문은 끝의 한두 글자 앞에서도 나뉜다(`YZXR1`과 `YZX-R1`). 점과, 숫자와 숫자 사이는 늘 나눈다. 한 코드에 이음표와 밑줄을 섞은 글(`QX_7-R20`)도 찾는다(#1438). 노드 색인은 밑줄로 이은 것을 한 낱말로 보므로, 조각이 다섯 이상인 코드(`AB12CD34E`)는 섞은 꼴을 노드에서 찾지 못한다. 질문이 영문을 붙여 적으면 글이 영문 안쪽에서 나눈 섞은 꼴도 찾지 못한다(`DRZ400`과 `DR-Z_400`). 나눌 자리가 넷을 넘는 코드는 질문이 나눈 자리에서만 잇거나 나누고, 질문의 코드는 앞의 열여섯만 다른 꼴을 찾는다. 원문 검색은 밑줄을 쓴 질문도 글에서 코드가 나온 자리마다 확인한다(`KT, 4417`과 `No.47`은 코드가 아니다). 한 코드의 같은 꼴과 다른 꼴에서 여러 낱말로 맞은 행을 중복 없이 합친다. 300행까지는 각 행을 한 번 읽고, 300행을 넘으면 읽지 않고 모두 받는다. 다만 한 글자나 짧은 기능어에 숫자만 이어진 코드(`A100`, `TO220`)는 보통 말(`a 100 percent`)과 가를 수 없다. 그래서 이때는 붙여 적은 꼴만 받고, 확실한 식별자이면(`A-100`) 읽지 않은 행도 세어 흔한 이름으로 본다. 한 코드를 두 꼴로 적은
> 질문은 두 꼴을 이미 찾으므로 그대로 둔다. 코드 끝에 붙은 `과`, `도`, `만`은 수량과 구별하기 어렵다. 빈칸 뒤의 수가 네 자리 이상이고 1900년부터 2099년 사이의 연도가 아니면 조사로 본다(`KT 4417과`). 짧은 숫자에서는 수량으로 본다(`CPU 90도`, `TV 100만`). `만` 뒤에 원, 달러, 유로, 엔, 위안이 명시되면 긴 숫자도 수량이다(`TV 1000만 원`). 짧은 코드의 조사를 놓치거나 단위가 없는 긴 수량을 코드로 볼 수 있다. 한글이 바로 붙은 코드(`KT4417급`, `KT-4417급`)는 뗀 이름과 적힌 낱말을 함께 찾는다. 다른 꼴로 적은 노드는 본디의 점수와 질문의 꼴로 읽은
> 점수 가운데 큰 것을 받는다. 그런 노드가(확실한 식별자이면 질문의 꼴로 적은 노드도 세어) 읽는 팩에 300(`MOST_RESPELLED`)을 넘으면 노드 BM25는 그 질문에서 다른 꼴을 찾지 않고, 그 코드가 없다고 알리지 않는다. 구분자를 섞은 글(#1438)까지 세어 넘으면, 섞은 꼴만 빼고 한 번 더 찾는다. 질문의 코드가 하나이고 질문의 꼴로 적은 노드가 드문지 알 수 없으면(나눠 적은 코드) 흔한 이름으로 본다. 소문자를 빈칸으로 나눈 코드(`kt 4417`)는 확실한 식별자가 아니어서, `kt`와 `4417`이 떨어져 있는 글이 앞에 오거나 답이 뒤쪽일 수 있다. PostgreSQL의 원문 검색은 아직 다른 꼴을 찾지 않는다.
> 영문만으로 된 이름(`lantern_sync`와 `lanternSync`)의 꼴은 다루지 않는다. 전각 글자로 적은 코드는 보통 글자로 물으면 찾지 못한다. 긴 줄표(U+2014), 빼기 기호(U+2212), 전각 줄표(U+FF0D)로 이은 코드는 코드로 읽지 않는다. `KT4417`로는 찾지 못하고, `KT-4417`로는 `kt`와 `4417`의 두 낱말로 찾되 이름의 표시가 없다(#1438).
>
> **빈칸 뒤의 수가 금액, 시각, 단위인 것(#1437):** `TV 1000만 원짜리`, `LOG 17:35`, `RAM 16 GB는`, `CPU 90 ℃`, `USD 50-60`은 질문에서도 글에서도 코드가 아니다. 규격 번호와 품번의 뒤에도 닮은 것이 오므로 좁게 본다.
>
> - 시각은 한두 자리 수와 `:00`부터 `:59`까지다. `ISO 9001:2015`는 코드다.
> - 띄어 쓴 단위는 기호(`%`, `‰`, `℃`, `℉`, `°`), `MB`, `GB`, `TB`(`MiB` 등), `Hz`(`kHz` 등), `kg`뿐이다. 모델과 버전의 이름으로도 읽히는 것(`KT 4417 A`, `RTX 4090 FPS`, `CentOS 7 RPM`, `Windows 11 KB`)은 코드로 둔다. 단위 뒤에 조사, 어미나 `이하` 같은 말이 아닌 한글(`KT 4417 GB형`)이나 수와 다음 코드(`ISO 9001 GB/T 19001`)가 오면 코드다.
> - 범위는 USD, KRW, EUR, JPY, CNY 뒤에서만 본다. `KT 4417-2`는 품번이다.
>
> 그래서 `TV 1000 W`, `TV 1000 원`, `CAM 35 mm`, `RAM 16 GB 2개`, `CPU 50-60`은 아직 코드로 읽는다. 거꾸로 `KT 4417 GB`처럼 이 목록의 단위와 꼭 같은 낱말이 뒤에 온 품번은 코드로 읽지 않는다. 붙여 쓴 질문의 단위는 이름의 일부다. `LM358N`은 `LM 358N`을 찾는다.
>
> 노드 검색은 창 밖에서 글을 더 찾을 때도 숫자 사이의 구분자를 확인한다. `KT-44-17`로 물으면 `KT4417`만 적은 글은 더하지 않는다.

> **PostgreSQL의 원문 검색(#1113, #559):** 질문의 낱말이 하나라도 맞는 원문을 찾는다. 낱말의 길이는 규칙을 바꾸지 않는다. 순서는 맞은 낱말의 무게의 합이 정한다. 낱말의 무게는
> 요청한 팩의 원문만 세어 드물수록 크다. 그래서 모든 낱말이 맞는 원문이 일부만 맞는 원문보다 앞에 온다. 드문 군말 하나가 흔한 핵심 낱말 둘보다 무거울 수 있는 것은 SQLite와 같은 한계다. 합이 같으면 `ts_rank`, 짧은 글, id의 차례로 가른다.
> `ts_rank`는 본문을 다시 읽으므로 팩 전체의 줄에서 앞의 100건(`RANKED_ROWS`)에만 센다. 무게의 합이 같은 글이 100건을 넘으면 짧은 글부터 고른다. 공간과 판본 조건은 줄을 세운 뒤에 행을 뺄 뿐이라 차례를 바꾸지 않는다.
> 흔한 낱말 여럿을 물으면 맞는 행의 수만큼 느려진다. SQLite와 다른 점은 다음과 같다.
>
> - 흔한 낱말도 모든 꼴로 찾는다. 이름 뒤에 다른 말이 붙은 것을 더 찾거나(#1335) 질문의 이름 뒤의 말을 떼지(`KT4417용`, #1379) 않고, 조문과 별표의 번호(#1369)를 더하지 않는다. 드문 이름의 자리(#1218, #1322)도 없다.
> - PostgreSQL은 `AI/ML`, `file.txt`, `/usr/local/bin`, `-12.5`를 한 낱말로 색인한다. 그래서 `AI`로 물으면 `AI/ML`만 적힌 원문을 찾지 못한다. 적힌 그대로 물으면 찾는다. U+318D(아래아)로 이은 말도 한 낱말로
>   색인하므로 `해고`로 물으면 그렇게 이어 적은 `해고`만 있는 원문을 찾지 못한다.
> - 밑줄은 두 저장소에서 모두 낱말을 가른다. `a_b`로 물으면 `a b`도 찾고 `axb`는 찾지 않는다.
> - `pg_trgm` 확장과 색인 `idx_doc_sources_trgm`은 이제 읽는 곳이 없다. 없애려면 이관이 필요해 그대로 둔다.

> **조문과 별표의 번호(#1369):** `제38조제1항`은 낱말 하나라 `제38조`로 시작하는 글을 찾지 못한다. 그래서 질문의 조문(`제38조`, `제38조의2`)과 별표(`별표 13`, `별표13`)를 따로 떨어진 낱말로 더해 찾는다. 이미
> 있으면 더하지 않고, 번호 뒤에 조사만 붙은 낱말(`별표13의`)은 그 번호의 꼴로 읽는다. 번호는 `article_refs.index_words`가 읽는다. 원문 FTS(SQLite)와 노드 BM25가 함께 쓴다. 다만 띄어 쓴 구절 `별표 13`은 원문 FTS만 쓰고, 한 자리 별표(`별표1`)는 노드 BM25에 더하지 않는다. 노드 색인에는 `별표12`의 조각 `별표1`도 있어 다른 별표가 앞에 오기 때문이다. 별표의 번호는 뜻을 알고 읽으므로 숫자를 적힌 꼴로만 찾는 규칙의 예외다. 더한 낱말은
> 적힌 낱말과 따로 센다. 한 낱말로 세면 그 조문과 `제38조제1항`을 인용한 조문의 점수가 같아진다. 더한 낱말은 식별자가 아니므로 없는 이름의 경고와 드문 이름의 자리를 바꾸지 않는다. 글에 `제38조제1항`으로만 붙여 적힌 것은 `제38조`로 물어도
> 원문 FTS가 찾지 못한다. 인용한 조문이 많고 글이 원문에만 있으면 그 조문은 답에 들지만 뒤쪽일 수 있다. 노드 색인에는 `제8조제1항`의 조각 `제8조`도 있어, 번호가 한 자리인 조문은 인용한 조문보다 뒤에 올 수 있다. 별지의 번호와 `제`가 없는 `3조`는 읽지 않는다.

> **앞세운 팩(#1205):** `auto_pack`은 찾는 팩을 줄이지 않는다. 호출자가 팩을 정하지 않으면 켜지고(`AUTO_PACK_DEFAULT`), 읽을 수 있는 모든 팩에서 찾고, 그 결과의
> 앞 10개가 팩 하나를 고른다. 결과마다 `1/(60+순위)`를 그 팩에 더한다. 본문이 같아 접힌 결과는 구성원의 팩 모두에 더한다. 합이 가장
> 큰 팩을 고르고, 같으면 먼저 나온 팩을 고른다. 질문에 확실한 이름(`text_cues.sure_names`의 품번, 모델명, 함수 이름)이 있고 앞 10개 가운데 그 이름이 든 자리가 있으면, 그 자리들만 제 순위의 무게로 센다(#1424). 이름이 여럿이면 하나라도 든 자리를 센다. 그 팩에서만 한 번 더 찾아 두 순위를 번갈아 싣는다. 전체의 1위, 고른 팩의 1위, 전체의
> 2위, 고른 팩의 2위의 차례이고 이미 실은 결과와, 그것에 접히는 결과(#1303)는 건너뛴다. 그래서 첫 자리는 그대로이고 두 순위의 앞쪽 절반이 답에 있다(아래의 되살린 결과가 뒤쪽 자리를 쓰면 그만큼 줄어든다). 틀리게
> 골라도 다른 팩의 답이 사라지지 않는다. 결과가 없으면 고르지 않는다. 팩이 하나뿐이면 다시 찾지 않는다.
> 점수는 두 검색에서 받은 것 가운데 큰 값이고, 앞 결과보다 커지지 않게 자른다. `limit`이 40 이하이면 두 검색의 순위가 `limit`과 상관없이 같다. 그래서
> 고르는 팩도 첫 결과도 `limit`에 따라 달라지지 않는다. 예외와 40을 넘을 때는 "요청한 수와 순위"(#1485)에 있다. 질의의 임베딩은 한 번만 구하지만 찾는 일은 두 번이라
> 시간은 는다. 고르는 데 팩의 이름과 설명은 쓰지
> 않는다. 그 점수는 `content_pack_list`의 `query`만 쓴다. `selected_packs`의 `score`는 센 표 가운데 고른 팩의 몫(0에서 1)이다. 이름이 든 자리만 셌을 때는 그 안의 몫이라, 한 자리로 골라도 1이다. 팩이 맞을 확률이 아니다.
>
> **질문의 이름이 든 자리(#1424):** 이름은 결과의 글과 노드 id에서 찾고, 접힌 결과 하나에만 있어도 그 자리를 센다. 질문에 적힌 꼴은 앞뒤에 한글이 붙어도 찾는다. `AB125는`과 `신형AB125`에는 `AB125`가 있고 `AB1250`에는 없다. 코드의 다른 꼴(`AB-125`, `ab 125`)은 #1332의 규칙으로 찾으므로 `신형AB-125`와 `AB-125호`에는 `AB125`가 없다. 빈칸으로 나눈 코드(`AB 125`)는 질문에 적힌 꼴도 이 규칙으로 찾는다. 한 코드를 두 꼴로 적은 질문(`AB-125(AB 125)`)에는 그 코드의 이름이 없다.
> 노드 id의 밑줄은 이음표로 읽는다. 그래서 `notes_ver_2`에는 `Ver2`가 있다. 이름이 없는 질문과 이름이 든 자리가 없는 순위에서는 모든 자리를 센다. 여러 검색이 함께 찾은 결과의 글은 앞 4,000자만 남을 수 있어 그 뒤에만 있는 이름은 보지 못한다. 재정렬을 끄면 한 노드의 글 가운데 첫 검색이 찾은 것만 본다. 문서의 제목에만 있는 이름과, 그래프로만 찾은 노드에서 글에 싣지
> 않는 속성에만 있는 이름도 보지 못한다. 이음표로 이은 코드의 뒤쪽(`QX-G991N`의 `G991N`)도 이름이다. 글에는 그 부분만 적힐 때가 많아서인데, 다른 대상이 같은 이름을 쓰면 그 자리도 센다. 점이 있는 코드의 앞부분도 그렇다(`v2.1`의 `v2`는 `v2.3`에도 있다). 낱말 검색이 찾은 노드의 글에는 웹 주소 같은 속성도 있어 거기에만 있는 이름도 센다. 팩 id와 주인의 id는 빼고 본다. 차례와 단위가 붙은 수(`2nd`, `125cc`)는 이름이 아니다(#1433).

> **섞은 답의 레그 상위(#1218, #1238):** 두 번 찾는 질의에서는 두 검색이 저마다 BM25와 FTS 상위 2 가운데 **드문 식별자를 담은 것**만
> 창 안에 둔다. 그 앞에 드문 확실한 식별자(#1322)가 든 글을 둔다. 흔한 낱말로만 맞은 상위에 자리를 주면 더 맞는 글이 섞기 전에 창 밖으로 밀리기 때문이다. 고른 팩이 없거나 둘째
> 검색이 실패해 첫 검색만으로 답할 때도 같다. 지키는 차례와 상한은 표시가 붙은 자리로 정한다. 섞은 뒤에도 같은 것을 지킨다. 섞기는 전체 순위의 앞쪽 절반만 지킨다. 질문의 식별자(함수나 표의 이름, 오류 번호)는 드물고 나머지
> 낱말은 흔하면, 그 식별자를 담은 문서는 낱말 검색의 1위여도 전체 순위의 뒤쪽에 있어 답에서 빠질 수 있다. 그래서 두 순위를 끝까지 섞은
> 뒤, 전체 검색이 지킨 것만 "결합 결과의 레그 상위"와 같은 차례와 상한으로 앞 10개(`limit`이 더 작으면 그 안)에 되살리고
> `limit`에서 자른다. 결과의 차례는 바뀌지 않으므로 되살린 결과는 그 앞 10개의 끝자리에 오고, 그만큼 두 순위의 가운데 결과가 빠진다. 식별자는 질문에 적힌 두 글자 이상의
> 영문, 숫자, 밑줄 낱말이다(`text_cues.question_names`). 한글과 붙은 낱말을 나눈 조각과 단위가 붙은 숫자("2024년")는 식별자가 아니다. 찾는 팩의 문서 10개(`RARE_NAME_DOCS`) 이하에만 있으면 드물다. 두 낱말 검색이 이미 센 문서 수를 쓰고, 읽을 수
> 없는 팩의 수는 쓰지 않는다. 공간과 판본 조건은 문서 수에 넣지 않는다. 조사와 붙은 꼴은 질문에 적히지 않은 것도 같은 식별자로 센다. 노드 BM25는 꼴마다 센 수를 더하므로 한 문서가 여러 꼴을 담으면 실제보다
> 많게 세어 표시하지 않을 수 있다. 표시한 결과가 그래도 답에 없으면 `fusion:` 한 줄로 알린다. 식별자가 없거나 흔한 낱말뿐인 상위는 되살리지도
> 알리지도 않는다. 섞은 답에서 한 레그의 첫 결과가 빠지는 일은 흔하기 때문이다. PostgreSQL의 원문 검색은 이 수를 알려 주지 않아 표시하지 않는다. 그래서 두 번 찾는 질의에서 그 검색의
> 상위는 자리를 보장받지 않는다.

이 경로에서 JSON 파일 백엔드는 매 쿼리마다 `nodes.json` 전체를 파싱한다. 데이터가
늘어날수록 지연이 선형으로 증가한다.

### 성능 비교 (예측)

| 데이터 규모 | JSON `list_nodes` | SQLite `list_nodes` |
| --- | --- | --- |
| 43k 노드 (현재) | ~400ms (파일 전체 파싱) | ~일정 (LIMIT k 행만 읽음) |
| 430k 노드 (10x) | ~4s+ (선형 열화) | ~일정 (LIMIT k 행만 읽음) |

SQLite B-tree는 `SELECT ... LIMIT k`로 앞에서 k행만 읽으므로, 테이블 전체 크기에
무관하게 응답 시간이 일정하게 유지된다.

### upsert 복잡도 비교

| 연산 | 옛 JSON 저장소 | SQLite (`LocalSQLDocStore`) |
| --- | --- | --- |
| `upsert_node_doc` | O(N): 전체 재직렬화 | O(log N): `INSERT ... ON CONFLICT DO UPDATE` |
| `get_node_doc` | O(N): 전체 파싱 + dict.get | O(log N): PK lookup |
| `delete_node_doc` | O(N): 전체 로드 + 재저장 | O(log N): DELETE by PK |
| `collection_stats` | O(N): `len(json.load())` | O(1): `COUNT(*)` (B-tree 내부) |

### LocalSQLDocStore 스키마

```sql
-- 노드 문서 (space x node_id PK)
CREATE TABLE doc_nodes (
    space       TEXT NOT NULL,
    node_id     TEXT NOT NULL,
    node_type   TEXT NOT NULL DEFAULT '',
    properties  TEXT NOT NULL DEFAULT '{}',
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (space, node_id)
);
CREATE INDEX idx_doc_nodes_updated ON doc_nodes(updated_at);

-- 소스 레코드
CREATE TABLE doc_sources (
    source_id   TEXT PRIMARY KEY,
    text        TEXT NOT NULL DEFAULT '',
    metadata    TEXT NOT NULL DEFAULT '{}',
    ingested_at TEXT NOT NULL
);

-- 감사 로그 (UUIDv7 PK, timestamp DESC 인덱스). 키가 시각 순서라 새 행끼리 키 색인의 한곳에 모인다.
-- #1197 전에 쓴 행의 키는 uuid4다. 두 모양이 섞여 있어도 된다.
CREATE TABLE audit_log (
    event_id    TEXT PRIMARY KEY,
    event_type  TEXT NOT NULL,
    subject_id  TEXT,
    details     TEXT NOT NULL DEFAULT '{}',
    timestamp   TEXT NOT NULL
);
CREATE INDEX idx_audit_ts ON audit_log(timestamp DESC);
```

`properties` / `metadata` / `details`는 JSON TEXT로 저장한다. **컬럼 전체를 왕복할
때는** 파싱을 SQL이 아니라 Python `json.loads()`로 처리한다. 다만 한 키만 보는
필터·스코프 질의(`keyword_search()`의 space·pack 필터 등)는 SQL에서 `json_extract()`를
쓴다. 그 가용성은 버전이 아니라 빌드 옵션에 달려 있다(§7 참조).

---

## 3. DuckDB 검토 결과 — 기각

### 검토 배경

옛 JSON 저장소의 O(N) 문제를 해결할 대안으로 DuckDB를 검토했다.

### 기각 근거

| 항목 | 분석 |
| --- | --- |
| 워크로드 유형 | OLTP — upsert / PK lookup / LIMIT 조회 |
| DuckDB 강점 | OLAP — GROUP BY, 집계, 컬럼형 스캔 |
| 이 워크로드에서의 차이 | DuckDB vs SQLite 성능 차이 없음 |
| 추가 의존성 | `pip install duckdb` 필요 |
| 결론 | 추가 의존성 대비 실익 없음 — 기각 |

doc 스토어의 핵심 연산(`upsert_node_doc`, `get_node_doc`, `list_nodes LIMIT k`)은
행 단위 OLTP이다. DuckDB의 컬럼형 저장 구조는 이 패턴에서 SQLite 대비 유의미한
이점을 제공하지 않는다.

---

## 4. 그래프 저장소

그래프 저장소는 `LocalGraphStore`(SQLite)와 `PGGraphStore`(PostgreSQL) 둘이고 공통 구현은
`opencrab/stores/_sql_graph_base.py`에 있다. 호출부는 저장소 종류를 가르지 않고
`GraphStoreExtended`(`opencrab/stores/_graph_protocol.py`)의 메서드만 부른다. 질의 언어(Cypher)
통로는 없다.

### 4.1 전역 노드 ID 이관

SQL graph의 정본 키는 `node_id` 하나다. 기존 `(node_type, node_id)` 스키마는
`inspect_graph_identity()`로 모든 typed node와 edge를 읽어 source fingerprint를
계산한다. `migrate_graph_identity()`의 기본 경로는 read-only dry-run이며
canonical plan bytes를 반환한다. 운영자가 `scripts/migrate_graph_identity.py
--apply`를 명시적으로 호출할 때만 저장된 plan bytes, plan SHA-256, backup SHA-256,
request ID를 함께 검증하고 SQLite는 `BEGIN EXCLUSIVE`, PostgreSQL은 advisory lock
안에서 staging과 cutover를 수행한다. PostgreSQL에서는 서비스를 멈추고 실행한다.

dry-run 매핑 파일(`--mapping-file`)은 JSON 객체이며 `mappings`와
`property_resolutions` 두 리스트 멤버는 모두 선택이다. legacy 노드는 `node_type`과
`node_id`만 담은 중첩 `source` 객체로 지목한다. `mappings` 안에서는 그 노드의 digest를
형제 필드 `source_digest`로 함께 적어서, `rename` 항목은 `source`와 `source_digest`를
직접 갖고 `merge` 항목은 `sources` 리스트의 각 원소가 같은 두 필드를 갖는다.
`property_resolutions` 항목의 `source`는 같은 2키 객체지만 digest를 요구하지 않는다.
receipt가 `mapping_result`의 각 매핑 아래 보고하는 source는 세 필드를 평탄화한 별개
모양이므로 매핑 파일에 그대로 옮겨 쓸 수 없다. 형식 전문과 예시는 `scripts/migrate_graph_identity.py`의 모듈 docstring에 있다.

dry-run은 graph와 migration ledger를 변경하지 않는다. apply는 성공한 receipt를
ledger에 한 번만 기록하며 같은 request ID의 재실행은 저장된 receipt를 그대로
반환한다. 이미 target 스키마인 graph가 plan과 canonical digest까지 일치하면
table 교체 없이 receipt만 기록하고, 다른 상태는 target conflict로 중단한다.

### 4.2 이웃 탐색과 실패 계약

`find_neighbors()`는 Python BFS다. 허브 노드(차수 수백 이상)에서 응답이 느려진다.
양방향 관계 쌍이 같은 이웃에 닿으면 나가는 엣지를 먼저 보고한다(#92,
`tests/test_find_neighbors_contract.py`).

> **SQL 백엔드의 이웃 선택(#937)**: `LocalGraphStore`와 `PGGraphStore`의 `find_neighbors()`는
> 깊이마다 앞선 노드 전체의 엣지 키만 방향별로 한 번에 읽는다. 키를 (앞선 노드, 방향, 관계)
> 묶음으로 나누고 묶음마다 이웃을 하나씩 돌아가며 고른다. 읽을 수 있는 이웃이 있는 묶음만
> 차례를 받는다. 속성은 상한에 남은 자리만큼씩 묶어서 읽고, 조건에서 탈락한 후보가 많으면
> 더 읽는다. 그래서 이웃이 상한보다 많은 허브도 두 방향과 드문 관계를 돌려주고, 결과가
> 저장 순서와 백엔드에 기대지 않는다. 대신 허브 하나의 비용에 그 허브의 엣지 키 전체를 읽는
> 시간이 들어간다. 순서 계약은 `opencrab/stores/_graph_protocol.py`의 `find_neighbors`에 있다.

---

## 5. 마이그레이션 절차

이관 절차의 정본은 [이관 문서](./migrations.md)다. 지운 백엔드의 데이터는
[8절](./migrations.md#8-지운-백엔드에서-sqlite로)을 따른다.

### 데이터 디렉터리 구조

새 설치의 단일 파일 배치에는 `single.db`, `billing.db`, `ledger.json`, `manifest.json`, `marker.json`,
`single.db.lifetime.lock`이 있다. `opencrab storage import`로 바꾼 폴더에는 옛 파일을 보존한
`five-files.before-import/`가 더 있다([이관 문서 25절](./migrations.md#25-있는-폴더를-그-자리에서-단일-파일로)).
아래는 다섯 파일 배치다.

```
<LOCAL_DATA_DIR>/
  graph.db          # LocalGraphStore (SQLite)
  graph.db-wal      # WAL 파일 (온라인 백업 API가 이 파일을 통과해 읽으므로 별도 복사는 하지 않는다)
  graph.db-shm      # 공유 메모리 파일 (재구축 가능한 임시 파일이라 마찬가지로 복사하지 않는다)
  doc_store.db      # LocalSQLDocStore (SQLite)
  vectors.db        # SqliteVecStore 기본 벡터 스토어 (SQLite)
  *.anncache        # 벡터 DB에서 만든 ANN 행 파일 (#956. 지우면 다시 만든다. 백업 대상에서 제외)
  chroma/           # 2.0.0 전의 Chroma 벡터(있으면). 서비스는 읽지 않는다
  docs/             # 2.0.0 전의 JSON 문서 파일(있으면). 서비스는 읽지 않는다
  opencrab.db       # SQLStore (SQLite) — users, packs, ontology_nodes/edges, impact_records,
                     # lever_simulations, rebac_policies(ontology_nodes부터는 행을 쓰는
                     # 제품 코드가 없다. #635, #1072, #1083)
  billing.db        # billing_events 전용 (issue #105부터 opencrab.db 분리 —
                     # write.lock 쓰기와 SQLite 파일 잠금이 경합하지 않도록)
  packs/            # 외부에서 채워 넣는 팩 스테이징 콘텐츠 (백업 대상에서 제외)
  data-dir-id       # PostgreSQL에 팩을 쓰는 배치에만 있다. 그 DB에 쓰는 디렉터리의 식별자(#947)
```

> **issue #105 이전 설치라면 `opencrab.db`에도 `billing_events` 테이블이 남아
> 있을 수 있다.** 그 테이블은 의도적으로 손대지 않는다 — 이름도 안 바꾸고
> 복사도 하지 않는다(자동 마이그레이션을 시도했다가 코드 리뷰에서 원자성·
> 동시 기동·잠금 없는 스키마 쓰기 세 가지 결함이 나와 되돌렸다). 이 저장소
> 안에서 `BillingHooks.get_usage()`/`list_events()`를 부르는 코드가 없어
> (grep으로 확인, 테스트 제외 0건) 지금은 과거 이력이 두 파일에 나뉘어
> 있어도 실질적 영향이 없다. **나중에 이 데이터를 실제로 읽는 소비자가
> 생기면** 그때 `scripts/migrate_sqlite_to_pg.py`와 같은 형태의 1회성
> 스크립트를 작성해 `opencrab.db`의 구 `billing_events`를 `SELECT`로 읽어
> `billing.db`에 `INSERT OR IGNORE`하면 된다 — 사람이 직접 실행하는 단발성
> 작업이므로 기동 경로의 크래시 복구·동시성 설계가 필요 없다.

### 저장소 백업

살아 있는 SQLite 파일을 `shutil.copy2`로 그대로 복사하면 트랜잭션 중간의
상태가 찍혀 나올 수 있어 일관된 스냅샷이 아니다(issue #128). 대상 파일
목록도 여기 문서에 다시 나열하지 않는다. 코드의 목록과 문서의 목록이
따로 관리되다 어긋난 탓에 `vectors.db`가 백업에서 통째로 빠졌던 적이
있기 때문이다(issue #123). 그래서 백업은 `opencrab/stores/backup.py`가
가진 단일 정본 목록을 그대로 실행하는 CLI로 수행한다.

```bash
python -m opencrab.stores.backup --list                     # 정본 대상 목록 출력
python -m opencrab.stores.backup --to /backup/path          # 백업 세트 생성 (서비스는 계속 실행)
python -m opencrab.stores.backup --verify /backup/path/backup.<세트 식별자>  # 세트 검증 (쓰기 없음)
```

백업은 서비스를 멈추지 않고 돈다(issue #510). 이 도구의 `write.lock` 블록은 파일을
고정하는 구간에만 걸리고, WAL 모드 SQLite 파일의 복사는 그 블록이 끝난 뒤
진행한다. 호출자가 이미 쥔 잠금(`scripts/backfill_space.py`)은 블록이 끝나도
풀리지 않는다. WAL이
아닌 SQLite 파일과 디렉터리형 대상은 잠금 안에서 복사하므로 그 구간이 크기에
비례해 늘어난다. 다른 저장소가 쓸 수
있게 쓰는 법, 보장 범위, 복원 절차, 문제 해결을 [docs/live-backup.md](./live-backup.md)에
모았다. 이 절은 그 요약이다.

단일 SQLite 모드(`SINGLE_SQLITE_FILE`, #671)에서는 같은 CLI가 `backup_single_root`로
`single.db`와 `billing.db`만 담은 세트를 만들고, 복원은
`python -m opencrab.stores.single_restore`(기본 dry-run)가 한다. 위 목록과 `backup_data_dir`의
단일 모드 거부는 그대로다. 단일 모드 백업은 `write.lock`에 이어 `billing.db.lock`을 쥔 채 두 파일을
포착하므로 서비스가 도는 중에 만든 세트가 같은 커밋 시점의 상태를 담는다(#718, 범위와 한계는
[docs/live-backup.md](./live-backup.md)의 단일 SQLite 모드 절).

`--data-dir`를 생략하면 설정의 `LOCAL_DATA_DIR`을 쓴다. 다섯 파일 모드에서 `--to`를 생략하면
데이터 디렉터리 자신을 백업 목적지로 삼는다. 단일 모드 백업 생성에는 root 밖의 목적지를 `--to`로 지정해야 한다.
백업 결과는 원본 파일명을
그대로 담은 하나의 세트 디렉터리(`backup.{timestamp}.{hex}/`, 예:
`backup.20260902_101500.a1b2c3/graph.db`)로 발행된다. 발행은 단일 원자적
rename으로 끝나므로 세트는 완전히 있거나 아예 없는 두 상태만 가능하다.

SQLite 대상은 `sqlite3.Connection.backup()` 온라인 백업 API로 복사된다.
WAL 모드 파일은 `write.lock`을 쥔 채 읽기 트랜잭션으로 고정하고, 이 도구의
잠금 블록이 끝난 뒤 그 고정된 연결에서 복사한다. WAL이 아닌 파일과 디렉터리 대상은
잠금 안에서 복사한다. 인벤토리의 SQLite 대상 복사본은 다시 열어
`PRAGMA integrity_check`를 통과해야 성공으로 보고되고, 세트에는 크기와 sha256과 이 도구의 잠금 블록 길이를
적은 `MANIFEST.json`이 들어간다. 다섯 파일 모드의 이 보장은 **파일 하나 단위의 트랜잭션
일관성**이며 여러 파일이 같은 시점을 함께 가리킨다는 뜻은 아니다. 고정
구간의 `write.lock`이 그 어긋남의 폭을 줄여 주지만 이 락을 지키는 writer에
한해서다. 다섯 파일 모드에서 `billing.db`의 질의 이벤트는 issue #105에 따라 이 락 밖에서
커밋할 수 있다. 단일 모드는 백업이 `billing.db.lock`도 쥐므로 다르다.
두 배치에서 질의가 밀린 BM25 파생 색인을 갱신할 때는 `write.lock`을 잡지 않는다.
WAL 파일의 읽기 시점을 고정한 뒤에 커밋한 갱신은 세트에 들지 않는다.
락 소유권 맵에도 issue #141이 지적한 구멍이 남아 있다.

배타 획득 직후에는 `write.lock` 파일 자체에 진단용 보유자 레코드
(pid, 획득 시각, 있으면 purpose)를 남긴다(issue #352). 이 레코드는 순수
진단용이라 flock 의미론을 바꾸지 않는다 — 읽기와 쓰기 어느 쪽이
실패해도 로그만 남기고 삼키며 획득과 해제를 막지 않는다. 공유 획득에는
남기지 않고, 해제 시에도 지우지 않는다
(다음 배타 보유자가 그대로 덮어쓴다). 대기가 타임아웃되면 이 레코드를
읽어 안내 메시지에 보유자 정보를 붙인다 — 레코드가 없거나 헐었으면
"보유자 불명"으로 안내한다.

SQLite 대상의 `-wal`/`-shm` 사이드카 파일은 복사하지 않는다. 온라인 백업
API가 WAL을 통과해 읽어 사이드카 없이 독립적으로 열리는 파일을 만들어
내므로, 사이드카를 따로 복사하는 쪽이 잘못이다. 디렉터리로 복사하는 대상은
안에 있는 사이드카도 다른 파일과 같이 복사한다. `chroma/`의 카탈로그는 복사한
뒤 사본을 열어 검사한다. 이때 사이드카의 내용이 사본의 본 파일에 합쳐지므로
게시한 세트에는 보통 본 파일만 남는다.

`chroma/`, `docs/`처럼 디렉터리로 존재하는 대상은 심볼릭 링크를 두 가지로
나누어 다룬다. 스토어 디렉터리 **안에서 발견된** 링크는 따라가지 않고 링크
그 자체로 보존하므로 그 링크가 가리키는 내용은 백업에 담기지 않는다. 반면
스토어 디렉터리 **자신이** 링크인 경우에는 따라가서 실제 내용을 담는다.
스토어를 다른 볼륨으로 옮겨 둔 배치에서 링크만 담은 백업은 쓸모가 없기
때문이다. 이 경우 링크를 따라갔다는 사실과 해석된 경로를 실행할 때 함께
보고한다.

`packs/`는 백업 대상에서 의도적으로 제외된다. 외부에서 채워 넣는 팩
스테이징 콘텐츠라 이 저장소의 어떤 코드도 쓰지 않고 마이그레이션도
덮어쓰지 않기 때문이다. 내용은 운영자가 별도로 보관해야 한다. 다섯 파일 배치는
`packs/`가 있으면 실행할 때 제외한다고 화면에 안내하고, 없으면 안내 없이 매니페스트에
`skipped`로만 적는다. 단일 파일 배치는 화면에도 매니페스트에도 적지 않는다.

`--to`로 지정한 목적지는 운영자가 고른 위치로 취급한다. 목적지 자신이
심볼릭 링크면 거부하지만, 그 상위 경로가 링크인 경우는 따라간다. 백업
볼륨을 링크로 걸어 두는 배치가 정상이기 때문이다. 격납 검사는 목적지가
아니라 백업 세트 **안쪽**에 걸린다.

백업 목적지에 `.backup-staging.*`로 시작하는 디렉터리가 남아 있으면
이름만으로는 원인을 알 수 없다. 프로세스가 강제 종료되거나 전원이 끊긴
실행, 발행 `rename`이 실패해 보존한 스테이징, 보통의 오류 뒤 삭제가
실패한 스테이징, 같은 목적지를 쓰는 다른 백업이 지금 쓰는 스테이징이 모두
해당한다. 이름만으로 완료된 백업과 구분되므로 이 도구는 자동으로 지우지 않고
보고만 한다. 그 목적지를 쓰는 백업이 없음을 확인한 뒤 직접 지워야 한다.

복원할 때는 먼저 관련 프로세스를 멈춘 뒤 복원 위치에 남아 있는
`-wal`/`-shm` 파일을 지우고 나서 백업 파일을 그 자리에 놓아야 한다. 새
백업은 사이드카를 만들지 않으므로 지우지 않은 옛 사이드카가 새 `.db`
파일보다 우선 적용될 수 있다.

**4. 검증**

```bash
opencrab status
opencrab manifest
opencrab query "test"
```

`status` 출력에서 그래프, 문서, 벡터, SQL 저장소가 모두 `OK`이면 정상이다.

---

## 6. BM25 커버리지 경고

MCP, REST, CLI의 질의는 검색 직전에 나눠 적은 한글 자모를 완성형으로 합친다(#1173). REST의 그래프 보충 검색과 팩 목록 검색도 같다.
응답과 사용량 기록의 질문은 받은 표기를 유지한다. 저장한 글과 색인은 바꾸지 않는다.
따라서 자모를 나눠 적은 질문으로 완성형 낱말을 찾을 수 있다. 반대로 자모로만 저장한 한글은 같은 꼴로 물어도 낱말 검색에서 놓칠 수 있다.
한글 자모가 아닌 글자는 그대로 둔다. 글 전체를 NFC로 바꾸면 호환용 한자(U+F900대)와 단위 기호가 다른 글자가 되어, 같은 글자로 저장한 글을 찾지 못한다.

> **#541 이후** SQLite 문서 저장소의 노드 BM25는 기본적으로 전량 색인을 쓴다. 단일 파일은 `single.db`, 다섯 파일은 `doc_store.db`에 색인을 둔다. 아래 창과 경고는 PostgreSQL, 색인 `backfill` 상태, 킬 스위치(`OPENCRAB_BM25_DB_INDEX=0`)에서 쓰는 기존 메모리 경로의 설명이다. DB 색인 경로의 경고(`BM25 coverage pending changes`, `BM25 coverage unavailable`)와 운영 절차는 [issue-541-db-bm25.md](./issue-541-db-bm25.md)에 있다. #781 이후 두 경로 모두 점수 통계(N, avgdl, df)를 검색 호출이 요청한 팩 범위로 계산하고, pending 경고도 그 범위의 키만 센다. 남는 차이(SQLite FTS 레그, 메모리 창)는 [issue-781-bm25-scope-stats.md](./issue-781-bm25-scope-stats.md) 4절에 있다.
> 다른 프로세스의 수정을 놓치는 조건과 재시작 절차는 [2절](#2-localsqldocstore-선택-근거)에 있다(#552).

### 현재 설정

```python
# opencrab/ontology/query.py
_BM25_NODE_LIMIT = int(os.getenv("OPENCRAB_BM25_NODE_LIMIT", "50000"))
```

BM25 인덱스는 doc 스토어에서 최대 `_BM25_NODE_LIMIT`개 노드만 로드한다. 이 값은
인덱스 빌드 시간과 메모리 사용량을 제한하기 위한 상한이다.

### 대규모 데이터 환경에서의 영향

BM25 인덱스는 최근 노드만 전역 순서로 담는다. 오래된 팩의 노드가 상한 밖이면 해당
팩을 요청해도 BM25는 hit를 반환하지 않는다. `HybridQuery.query()`는 같은 cache
세대의 관측값으로 이 상태를 경고한다.

- 색인 스캔이 불완전할 때(전체 행 수를 모르거나 색인 행 수가 전체 행 수보다
  적을 때), 요청한 pack ID가 색인 세대에 없으면 `BM25 coverage missing
  requested pack ids`를 반환한다. 스캔이 완전하면(전체 행 수를 알고 색인
  행 수가 그 값 이상이면) 이 경고를 내지 않는다. 완전 스캔에서 요청한
  pack ID가 없다는 것은 그 pack이 실제로 행이 0개라는 사실이지 색인 누락이
  아니기 때문이다.
- 색인 행 수가 native store의 전체 행 수보다 작으면 `BM25 coverage partial rows`를
  반환한다.
- legacy store가 전체 행 수를 제공하지 않으면 `BM25 coverage total unknown`을
  반환한다.

MCP 응답은 기존 `spaces_filter_warnings`와 같은 목록의 새 키 `warnings`에 이 경고를 담는다(#667). 팩 고르기의 경고가 있으면 `warnings`에만 그 앞에 더한다(#1299). BM25 미커버 노드는
벡터 검색과 FTS에서 여전히 후보가 될 수 있다. 검색이 실패한 것은 [20절](#20-검색-단계의-실패-1128)의 줄로 알린다.

### 조정 방법

창이 잘리면 다른 팩의 최근 노드가 요청한 팩의 노드를 밀어낼 수 있다.
이를 피하려면 `OPENCRAB_BM25_NODE_LIMIT`를 `doc_nodes` 전체 행 수보다 크게 잡는다.
`OPENCRAB_BM25_CHAR_BUDGET`도 전체 `properties` 저장 길이의 합보다 크게 잡거나 0으로 끈다.
두 값은 서버 프로세스의 환경 변수로 준다. `.env`에 적은 값은 읽지 않는다. 값을 바꾼 뒤 서버를 다시 시작한다. 더 많은 노드를 담으면 메모리와 색인 생성 시간이 늘어난다.
[팩 범위와 경고의 한계](./issue-781-bm25-scope-stats.md#4-남는-차이)를 참고한다(#815).

### 색인 길이와 창의 크기 예산 (#506)

창은 최신순 상위 `_BM25_NODE_LIMIT`개 행이다. 누적 `properties` 저장 길이가
`OPENCRAB_BM25_CHAR_BUDGET`(기본 200_000_000) 이상이 되면 그 뒤 행을 담지 않는다.
알고리즘은 [issue-506-bm25-memory.md](./issue-506-bm25-memory.md)의 의사코드가
정본이다. 길이는 스토어가 저장한 `properties` 텍스트의 길이다.
`OPENCRAB_BM25_MAX_NODE_CHARS`(기본 65536)는 노드마다 `_node_text`의 앞 글자 수만
토큰화한다. 노드는 인덱스에서 빠지지 않는다. 평문이 그보다 긴 노드에서는 그 길이 뒤의
단어를 BM25로 찾지 못한다. 각 설정은 0 이하이면 해당 규칙을 끈다.

SQL 스토어는 이 선택을 `list_nodes_within_budget()` 한 질의로 수행한다. 이 질의는
윈도 함수를 쓰므로 SQLite 3.25 이상이 필요하다. 질의가 실패하거나 스토어가 이
메서드를 갖지 않으면 워커가 `list_nodes()` 결과에 `trim_to_budget()`을 적용한다.

한도를 올리기 전에 인덱스 빌드 시간을 측정해야 한다. `LocalSQLDocStore`로 전환하면
`list_nodes(limit=N)` 호출 자체의 지연은 N에 무관하게 유지되지만, BM25 인덱스
빌드(`BM25Index.build(nodes)`)는 여전히 노드 수에 비례한 CPU 비용이 발생한다.

노드 BM25와 임베딩은 `_node_text`로 글을 만든다(#1172). 노드 id와 유형, `_TEXT_FIELDS`의 값,
나머지 속성의 이름과 값을 차례로 잇는다. 객체인 `provenance`는 뺀다.
지정 속성 밖에서는 문자열마다 앞 65,536자, 목록 50개, 객체 80개, 깊이 2까지 읽는다(속성 값은 깊이 0).
파일로 적재한 중첩 객체는 JSON 글 하나로 저장하므로 문자열 상한을 따른다.

지정 속성 밖의 문자열은 앞 1,200자를 제자리에 둔다. 나머지는 노드 글 끝에 짧은 순으로 붙인다.
길이가 같으면 원래 순서를 지킨다. 경계에 걸친 낱말은 최대 64자 앞부터 다시 넣는다.
노드 상한(기본 65,536자)을 넘으면 뒤에 붙인 나머지부터 BM25 색인에서 빠진다.

임베딩은 BM25가 자르기 전의 글을 쓴다. SQLite와 PostgreSQL 모두 `EMBED_WINDOW_CHARS`
(기본 9,000자)로 나누고 끝 창이 1,500자 미만이면 앞 창에 합친다. 창별 벡터를 평균한 뒤 정규화한다.
기본 설정에서 한 창은 최대 10,499자다. 원격 모델의 토큰 한도를 넘으면 서버가 자르거나 거부할 수 있다.
로컬 GGUF 폴백은 각 창을 토큰 수에 맞춰 다시 나눈다.

---

## 7. SQLite 버전 요구사항

### 최소 버전: SQLite 3.24.0 + JSON 함수 활성화 빌드

요구사항은 두 갈래이며 성격이 다르다.

**버전 하한 3.24.0 (2018-06-04)** — SQLite의 UPSERT 절에서 온다.
`INSERT ... ON CONFLICT (...) DO UPDATE SET`와 `... DO NOTHING`은 둘 다 3.24.0부터
지원된다. 이 저장소는 두 형태를 모두 쓰며, `SqlDialect.upsert()` 헬퍼를 경유하는
경로와 헬퍼 없이 문을 직접 조립하는 경로가 함께 있다. **어느 쪽이든 하한은 같다** —
같은 문법이기 때문이다. 코어 문법이라 버전 숫자만으로 가용성이 보장된다.

**JSON 함수 활성화** — `json_extract()`는 버전으로 보장되지 않는다. JSON1과 함께
3.9.0(2015-10-14)에 도입됐지만 3.37.2까지는 빌드 옵션(`SQLITE_ENABLE_JSON1`)이었고,
3.38.0부터 기본 포함이지만 여전히 `SQLITE_OMIT_JSON`으로 제외할 수 있다. 따라서
버전이 아니라 함수 자체를 확인해야 한다. (3.38.0부터 추가된 `->` / `->>` **연산자**는
PostgreSQL 분기에서만 쓰이므로 SQLite 경로의 요구사항이 아니다.)

`json_extract()`는 **graph store와 doc store 양쪽**이 필터·스코프 질의에서 쓴다.
대표 예는 다음 둘이다(전수 목록이 아니다).

```python
# 그래프: pack_id 함수 인덱스 DDL과 list_packs() / export_nodes()
"CREATE INDEX IF NOT EXISTS idx_nodes_pack"
" ON graph_nodes(json_extract(properties, '$.pack_id'))"

# 문서: keyword_search() 의 space·pack 필터 (SqlDialect.json_get /
#       json_truthy_text 경유, 위치 플레이스홀더 바인딩)
"... AND json_extract(s.metadata, '$.space') IN (?, ...) ..."
```

지금 어디서 쓰는지는 코드에 물어본다. 아래는 **텍스트 후보 검색**이라 docstring·주석·
부정문("`OR REPLACE`를 쓰지 않는다" 같은 서술)까지 잡는다. 실행 사용처와 같지 않으니
결과를 걸러 읽어야 한다.

```bash
grep -rn "ON CONFLICT" --include="*.py" opencrab/ scripts/
grep -rn "json_get(\|json_truthy_text(" --include="*.py" opencrab/
```

### 확인

버전 출력만으로는 부족하므로 함수 실행까지 확인한다.

```bash
python3 -c "import sqlite3; print(sqlite3.sqlite_version)"
python3 -c 'import sqlite3; print(sqlite3.connect(":memory:").execute("SELECT json_extract(?, ?)", ("{\"pack_id\": \"p1\"}", "$.pack_id")).fetchone()[0])'   # p1 이 출력되면 JSON 함수가 있다
```

3.24.0 미만이면 upsert가 문법 오류로 실패한다. JSON 함수가 없으면 sqlite 모드 초기화 시
인덱스 생성이 실패하고 `LocalGraphStore`가 `available=False`로 설정된다.

`LocalSQLDocStore`도 두 요구를 모두 진다. JSON 컬럼 **전체를 왕복할 때는** Python
`json.loads()`로 파싱하지만, `keyword_search()`의 필터와 공유 베이스의 스코프 술어는
SQL에서 `json_extract()`를 쓴다. upsert 경로 역시 그대로 타므로 3.24.0 하한도
적용된다.

SQLite 3.45 이상에서 이 술어는 JSON5 텍스트도 통과시킨다. `json.loads()`는 그런 텍스트와
자릿수 한도를 넘는 정수를 읽지 못한다. `keyword_search()`는
메타데이터를 읽지 못한 행만 결과에서 빼고, 뺀 건수를 경고 로그 한 줄로 남긴다(#763).
뺀 행도 `limit`의 절단에 들어가므로 결과가 요청 건수보다 적을 수 있다. 팩 증분 적재의 라이브
상태 읽기(`live_pack_state`)는 그런 행을 만나면 지금처럼 예외로 멈춘다.

---

## 8. 임베딩 백엔드 (EMBEDDING_BACKEND)

값은 `openai` 하나다.
- `openai`: OpenAI 호환 `/v1/embeddings` API 백엔드(*모델*이 아니라 *전송 방식*). 실제 OpenAI 클라우드 모델(`text-embedding-3-*`)도, 자체호스팅 서버(LM Studio·Ollama·vLLM·HF TEI) 모델도 사용 가능. 모델은 `OPENAI_EMBED_MODEL`, 차원은 `EMBED_DIM`으로 지정. 한국어 추천 기본은 KURE-v1 (한국어 SOTA, 1024d). 컬렉션: `opencrab_vectors_kure`. primary(원격 서버) 실패 시 로컬 GGUF로 자동 폴백(KURE-v1-Q8_0, ~635MB, 자동 다운로드, `pip install "opencrab[gguf]"`로 `llama-cpp-python` 설치 필요; 저사양은 `LOCAL_GGUF_PATH`로 Q4_K_M 지정 가능) — 외부 서버 없이도 완전 로컬 동작 가능(`OPENAI_API_BASE`를 비운다, 아래 #1443 항목).
  - **경량 대안(CPU 부담 시)**: [`BM-K/KoSimCSE-roberta`](https://huggingface.co/BM-K/KoSimCSE-roberta) (RoBERTa-base, ~110M, 768d) — KURE보다 가볍지만 한국어 전용·품질 다소 낮음. OpenAI 호환 서버(HF TEI 등)에 서빙 + `EMBED_DIM=768` + 별도 `EMBED_COLLECTION`이면 코드 수정 없이 사용(전량 재색인). 로컬 폴백은 꺼진다. 그 모델의 GGUF를 `LOCAL_GGUF_PATH`에 적으면 켜진다.
  - **한 컬렉션 = 한 모델**: 모델·차원을 바꾸면 새 `EMBED_COLLECTION` + 전량 재색인 필요. 서로 다른 모델 벡터를 한 컬렉션에 섞지 말 것. primary/fallback도 동일 모델·차원이어야 함.

**KURE 아키텍처**:
```
make_vector_store(settings)
  └─ SqliteVecStore 또는 PgVectorStore
       └─ embedding_function=ResilientEmbeddingFunction
            ├─ primary[0]: OpenAIEmbeddingFunction (GPU, http://embed-host-1:1234/v1)
            ├─ primary[1]: OpenAIEmbeddingFunction (GPU, http://embed-host-2:1234/v1)  ← 선택
            ├─ ...                                    (OPENAI_API_BASE 콤마 구분 순서)
            └─ fallback: LlamaCppEmbeddingFunction (RPi5 CPU, 로컬 GGUF Q8_0)
```

- **단일 컬렉션**: 적재·검색·폴백 모두 동일 KURE-v1 가중치(Q8_0) → 벡터 완전 호환.
- **다중 엔드포인트 순차 체인**: `OPENAI_API_BASE`에 콤마로 여러 URL을 지정하면 primary가
  리스트가 되어 순서대로 시도된다. 첫 원격이 죽어도 GGUF(CPU, 느림)로 내려가기 전에 다음
  원격을 우선 시도한다. URL이 하나이면 해당 서버만 원격으로 쓴다. 모든 엔드포인트는
  동일 모델(KURE-v1)을 서빙한다고 가정한다.
- **자동 폴백 + 엔드포인트별 독립 건너뜀**: 각 primary는 실패하면 개별적으로 건너뛴다(첫 실패는
  `health_ttl` 15초). 연속 실패하면 간격이 두 배씩 늘어 `max_backoff`(120초)에서 멈춘다. 성공하면
  연속 실패 횟수가 0으로 돌아간다. 죽어 있는 엔드포인트 하나가 다음 엔드포인트 시도까지 지연시키지
  않는다. 모든 primary가 실패/건너뜀이면 로컬 GGUF 폴백. 복구된 primary는 건너뜀이 끝난 뒤 다시
  쓰인다(`force_check()`로 즉시 해제 가능). 실패, 건너뜀, 헬스체크 로그는 엔드포인트를
  `primary[i]`(`OPENAI_API_BASE` 콤마 목록에서 빈 항목을 뺀 0부터 센 순서)로 가리킨다. 실패 로그는 예외 형
  이름과 HTTP 상태 코드(응답이 있을 때)만 싣는다. 엔드포인트 URL과 예외 문장은 싣지 않는다(#593). 모델 이름과 차원만
  담는 `EmbeddingAnswerError`의 문장은 싣는다(#1233).
  httpx가 요청마다 남기는 INFO 기록(`HTTP Request: ...`)은 `openai_embedding` import 때 거는
  filter가 URL 자리를 `<url redacted>`로 바꾼다. 이 filter는 프로세스 안의 다른 httpx 요청 기록에도
  적용된다. httpcore의 DEBUG 기록(호스트와 포트)과 서버가 정한 응답 사유 문구(reason phrase)는 대상이 아니다. 재현:
  `.venv/bin/pytest tests/test_issue593_embed_failure_log_redaction.py -q`.
- **답이 늦으면 다음 엔드포인트에도 묻는다(#1254)**: 쉬는 동안 모델을 내려놓은 서버는 다음 요청을 받고 모델을 올린다. 그 몇 초
  동안 다음 서버는 바로 답할 수 있다. 그래서 질의의 질문은 0.3초(`_ASK_NEXT_AFTER`) 안에 답이 없으면 차례가 다음인
  엔드포인트에 같은 글을 보내고 먼저 온 성공을 쓴다. 고르는 규칙(건너뜀, 예산, 시작 위치)은 그대로다. 늦은 요청은 취소하지
  않고 답을 버린다. 늦은 성공은 그 엔드포인트의 실패 기록만 지우고 `/status`의 처리 수에 들지 않는다. 늦은 실패는 다른 실패와 같이 센다.
  로컬 GGUF는 보낸 요청이 모두 실패했거나, 아래처럼 최근에 실패한 엔드포인트의 답만 남았을 때 쓴다. 쓰기와 적재의 요청은 글이 하나여도 차례로만 보낸다. 질의가
  `resilient_embedding.question()`으로 질문임을 알린다. **대가:** 첫 엔드포인트가 늘 0.3초보다 느리면 질의마다 요청이 하나 더 간다. 재현:
  `.venv/bin/pytest tests/test_issue1254_slow_embedding_server.py -q`.
- **꺼진 서버를 기다리는 시간을 줄인다(#1428)**: 임베딩 요청의 개별 연결 제한은 `OPENAI_TIMEOUT`과 2초 중 작은 값이다. 쓰기와 적재도 같다.
  이름 조회, 여러 주소로의 연결 시도와 TLS 협상을 합치면 이보다 길어질 수 있다. 연결 뒤 읽기 제한은 `OPENAI_TIMEOUT`이다.
  질문 하나의 HTTP 서버들은 첫 묶음의 연결 예산 2초를 나눠 쓴다. 둘째 서버에 0.3초 뒤에 보내면 연결에 최대 1.7초를 쓴다.
  더 짧은 설정은 늘리지 않는다. 예산이 없어 보내지 않은 요청은 실패로 세지 않고 해당 서버의 과거 모델 거부도 보고하지 않는다.
  예산에 밀린 첫 서버를 다음 호출에서 먼저 시도한다. 뒷묶음, 적재와 수리는 이 예산을 쓰지 않는다.
  예산은 임베딩 호출마다 정한다. 저장소 오류로 검색을 다시 하면서 질문을 새로 임베딩하면 새 예산을 쓴다.
  건너뜀 기한 뒤 첫 질문은 최근에 실패한 서버의 복구를 확인한다. 서버마다 0.3초를 기다린 뒤 남은 요청이 모두 복구 확인이면
  로컬 GGUF를 호출한다. 서버가 하나여도 같다. 보낸 요청은 뒤에서 끝나며 성공이나 실패를 기록한다.
  첫 확인 중에 다시 물으면 둘째 질문은 자기 요청을 보내고 그 답을 기다린다. 다른 질문의 벡터를 쓰지 않는다.
  요청을 보낼 때 기다릴지 정하므로 그 뒤에 다른 요청이 성공하거나 실패해도 결정은 바뀌지 않는다.
  건너뜀 기간이 끝나고 600초 이상 시도하지 않은 엔드포인트는 상태를 모르므로 처음처럼 기다린다(#594).
  요청 스레드를 만들 수 없으면 호출한 스레드가 직접 묻는다. 이때는 원격 요청이 끝나야 폴백으로 갈 수 있다.
  0.3초는 요청을 보낸 때부터 잰다. 늦게 온 다른 요청의 오류는 이 시간을 늘리지 않는다(#1439).
  예산으로 줄인 제한 안에 연결하지 못한 것은 장애로 보지 않는다. `primary_failures`에는 세지만 그 서버를 건너뛰지 않는다.
  온전한 제한으로 물으면 답할 수 있기 때문이다. 대신 그 서버가 답할 때까지, 길게는 600초 동안 질문은 복구 확인처럼 짧게만 기다린다(#1439).
  로컬 GGUF를 쓸 수 없으면 남은 답을 기다린다. **대가:** 서버가 계속 꺼져 있어도 첫 폴백 직후에 다시 물으면 둘째 질문은
  연결 제한까지 기다릴 수 있다. 재현: `.venv/bin/pytest tests/test_issue1428_dead_embedding_server.py tests/test_issue1428_question_budget.py -q`.
- **쓸 수 없는 벡터(#1439)**: 서버가 답했지만 어느 글의 벡터가 영벡터이거나 유한하지 않으면 그 글만 다음 엔드포인트와 로컬 GGUF에
  차례로 다시 묻는다. 나머지 글의 벡터는 그대로 쓴다. 답한 서버이므로 건너뛰지 않는다. 쓸 수 있는 벡터가 하나도 없는 답만
  실패로 센다. 모든 서버와 로컬 GGUF가 쓸 수 없는 벡터를 준 글은 그 벡터를 돌려주어 저장소가 그 행만 거부한다(#1345).
  긴 글의 한 창이 그러면 창을 합치지 않는다. 합치면 나머지 창만 담은 벡터가 그 글을 대신한다.
  원격이 준 벡터가 `null`이거나, 비었거나, 수가 아닌 원소가 있거나, 옳은 길이의 벡터 사이에서 길이만 다르면 그 자리를 영벡터로 보고
  같은 길로 보낸다(#1476). 개수와 `index`가 맞는 답만 그렇다. 길이가 있는 벡터가 모두 `EMBED_DIM`과 다르면 다른 모델의 답이므로
  거부하고 그 서버를 쉬게 한다(#1233). 글 하나만 물은 요청도 같다.
  **대가:** 그런 글이 있는 묶음은 글이 남은 만큼 요청을 더 보낸다. 재현: `.venv/bin/pytest tests/test_issue1439_partial_answers.py -q`.
- **로컬 모델만 쓰는 설치(#1443)**: `OPENAI_API_BASE`에 주소가 하나도 없으면(빈 값, 공백, 쉼표만) primary 목록이 비고 로컬 GGUF가
  주된 길이 된다. 이 경로는 원격에 묻지 않고, 폴백 기록(#709)을 남기지 않고, 처리와 실패를 `primary_*`에 센다. 값을 적지 않은 때의
  기본 주소는 그대로다. 서버(stdio 둘, HTTP, REST)와 임베딩하는 쓰기 명령은 `factory.refuse_unready_local_model`로 라이브러리와 파일을
  먼저 보고, 쓸 수 없으면 `LocalModelNotReadyError`로 끝난다. 어휘만 열어 보므로 끝이 잘린 파일도 여기서 드러난다. 가중치는 올리지 않는다.
  조회 명령은 막지 않는다. 틀린 `EMBED_DIM`으로 연 빈 벡터 표는 첫 벡터를 쓸 때 맞는 차원으로 다시 만든다(#1494). `packs repair-rows`는 벡터 표가 없으면 스스로 멈추므로 보지 않는다.
  `packs repair-anchors`도 보지 않는다. 벡터 저장소를 열지 못해도 그래프의 앵커를 고치는 명령이다. 저장소는 열리고 임베딩만 실패하면 단일 파일은 그 팩을 되돌리고 `failed`로 알린다. 원격이 하나라도 있으면
  이 검사는 아무것도 하지 않는다. 파일을 받기 전에 라이브러리부터 불러 본다. 원격의 벡터가 있어야 하는 일(`remote_only()`)은 까닭을 알리고 거부한다.
  재현: `.venv/bin/pytest tests/test_issue1443_local_only.py -q`.
- **응답과 글의 짝(#1074)**: 원격 응답의 항목은 `index`로 제자리에 놓는다. 모든 항목의 `index`가 없거나
  `null`이면 배열 순서를 쓴다. 항목 수가 글 수와 다르거나, `index`가 일부에만 있거나, 겹치거나, 범위 밖이거나, 정수가 아니면 그
  엔드포인트의 실패로 센다. 그래서 다음 엔드포인트를 시도하고, 남은 것이 없으면 로컬 GGUF가 임베딩한다. 재현: `.venv/bin/pytest tests/test_issue1074_embedding_index.py -q`.
- **다른 모델의 답(#1233)**: 서버가 요청한 모델이 아닌 다른 모델로 답할 수 있다. 응답의 `model`이 요청한 이름과 다르고
  (대소문자는 가리지 않는다) 두 이름이 모두 서버의 `/models` 목록에 있으면 그 벡터를 쓰지 않는다. 그 엔드포인트의 실패로
  세므로 다음 엔드포인트나 로컬 GGUF가 임베딩한다. 두 항목의 `root`가 같으면 한 모델의 두 이름이므로 쓴다(vLLM). `root` 없이
  한 모델의 두 이름을 목록에 두는 서버에서 거부되면 `OPENAI_EMBED_MODEL`을 서버가 답하는 이름으로 바꾼다. 두 이름이 KURE의 다른 판이면
  (`kure-v1`과 `kure-v3`) 목록과 상관없이 쓰지 않는다. 그 밖에 두 이름 가운데 하나라도 목록에 없거나 목록을 읽은 적이 없으면
  벡터를 쓰고 이름마다 `WARNING`을 한 번 남긴다. 별칭이나 판 이름으로 답하는 정상 서버가 있기 때문이다. **한계:** 다른 모델인데 목록에 적지 않는 서버와 구별하지 못한다. 이 경고가 나오면 서버에 올린 모델을 확인한다. 목록은
  이름이 다를 때만 읽는다. 마지막으로 읽은 때(실패도)부터 10분이 지나야 다시 읽고, 읽지 못하면 앞서 읽은 목록을 쓴다. 벡터의 차원이
  `EMBED_DIM`과 다르면 원격과 로컬 모두 저장소로 보내지 않는다. 까닭(모델 이름이나 두 차원)은 실패 로그의 `EmbeddingAnswerError`
  뒤에 있다. 이름이 파일의 경로이면 마지막 조각만 적고 주소이면 적지 않는다. 로컬 모델도 쓸 수 없으면(설치되지 않음, 내려받기 실패, 아래의 #1241) 로컬의 오류 대신 이 오류가 올라온다. 재현:
  `.venv/bin/pytest tests/test_issue1233_answered_model.py -q`.
- **폴백 질의 경고(#709)**: 로컬 GGUF 폴백의 벡터는 원격 서버의 벡터와 약간 다를 수 있다. 그래서
  폴백이 질의 문장을 임베딩하면 같은 데이터에서도 벡터 점수와 가까운 순위가 달라질 수 있다. 폴백은
  원격 서버가 모두 실패하거나 건너뛴 경우와 최근 실패한 서버의 답을 기다리지 않는 경우에 쓴다.
  벡터 레그가 결과를 내고 그 결과를 만든 질의 벡터가
  폴백에서 나왔으면 그 질의의 `warnings`에 `embedding:`으로 시작하는 경고 한 줄이 붙는다. 벡터 결과가
  없으면 경고도 없다. 경고에는 엔드포인트 주소와 오류 원문이 없다. `resilient_embedding.fallback_trace()`가
  구간 안의 마지막 성공 임베딩 호출의 백엔드를 호출 스레드 단위로 기록한다. 먼저 부른 임베딩(#1254, 20절)은 다른 스레드에서
  돌므로, 질의의 스레드가 그 벡터를 받을 때 기록도 옮긴다. 임베딩이나 장문 풀링이
  예외로 끝난 호출은 기록을 바꾸지 않는다. 그래서 벡터 레그의 재시도는 재시도의 백엔드를 따르고,
  동시에 도는 다른 질의의 기록과 섞이지 않는다. 재현:
  `.venv/bin/pytest tests/test_query_embedding_fallback_warning.py -q`.
- **폴백의 긴 입력(#657)**: 로컬 GGUF는 한 번에 512토큰까지 읽는다. 넘는 입력은 자르지 않고 줄바꿈이나
  공백 근처에서 창으로 나눠 임베딩한 뒤 토큰 수로 가중 평균해 벡터 하나로 합친다. 512토큰 안의 입력은
  나누지 않는다. CPU 시간은 토큰 수에 비례해 늘고 상한은 없다. 쓰기 도구는 그동안 `write.lock`을 쥐지 않는다(#331).
  나눈 호출은 창 수와 경과 시간을 INFO로 남긴다. 이 변경 전에 폴백으로 쓴 긴 문서의 벡터는 앞부분만
  반영한 채 남아 있다. 설계: `docs/issue-657-fallback-long-input.md`. 재현:
  `.venv/bin/pytest tests/test_llamacpp_embedding_windows.py -q`.
- **호출당 실패 시도 시간 예산**: 팩토리가 `attempt_budget = 2 * OPENAI_TIMEOUT`을 넘긴다(`OPENAI_TIMEOUT`이 0 이하이면 예산 없음). 한 호출에서
  첫 시도 이후 경과 시간이 예산 이상이면 이미 실패한 적이 있는 primary(재시도 대상)를 더 시도하지
  않는다. 한 번도 실패하지 않은 primary와, 건너뜀 기한이 지난 뒤 600초 동안 시도되지 않은
  primary(#594)는 예산과 무관하게 시도한다. 예산에 밀린 첫 재시도 대상은
  다음 호출의 첫 후보가 된다(굶김 방지). 설계와 보장 범위: `docs/issue-581-embed-backoff.md`.
- **GGUF 자동 다운로드**: `LOCAL_GGUF_PATH` 미설정·파일 없으면 HuggingFace에서 KURE-v1을 자동 다운로드.
- **다른 모델이면 폴백을 끈다(#1241)**: `OPENAI_EMBED_MODEL`이 KURE-v1이 아니면 내려받지 않고, 이미 받아 둔 KURE-v1도 쓰지 않는다. 두 모델의 벡터는
  견줄 수 없는데 차원이 같으면 섞여도 드러나지 않기 때문이다. 이름에 `kure`가 있고(대소문자는 가리지 않는다) 판이 1이거나 없으면 KURE-v1으로
  본다. 판은 `kure` 바로 뒤의 번호(`KURE-3`)나 그 뒤의 `v`가 붙은 번호(`kure-v3`)이고 두 자리까지만 읽는다. 양자화, 차원과 날짜의 수는 판이 아니다.
  마지막 이름에 판이 없으면 판이 적힌 가장 가까운 폴더를 따른다(#1439). `kure-lab/KURE-3`은 3, `KURE-v1/model.gguf`는 1이다.
  판이 없는 폴더는 조직의 이름일 수 있어 `kure-lab/other`와 `kure/model.gguf`는 KURE가 아니다. 마지막 이름이 `kure`도 모델 파일(`.gguf`,
  `.safetensors`, `.onnx`, `.bin`)도 아니면 폴더에 판이 있어도 조직의 이름이다(`kure-v1-lab/bge-m3`). 캐시 폴더 `models--조직--이름`에서는
  이름만 읽는다(#1476). 서로 다른 판이 함께 적힌
  이름(`kure-v1-v2`)도 KURE-v1으로 보지 않는다. 다른 모델의 폴백은 `LOCAL_GGUF_PATH`에 같은 모델의 GGUF 파일을 적어 켠다. 그 파일이 설정한 모델인지는 제품이
  보지 않는다. 폴백이 꺼지는 설정이면 서버(MCP의 HTTP와 stdio, REST)가 시작할 때 한 줄로 알린다. 폴백이 꺼진 채로 원격이
  모두 실패하면 임베딩은 `LocalModelUnavailableError`이고 까닭은 `WARNING`으로 남는다. `opencrab serve`의 stdio는 `ERROR`만 기록하므로 시작할 때의 안내만 보인다. 재현:
  `.venv/bin/pytest tests/test_issue1241_other_model_fallback.py -q`.

**벡터 스토어 백엔드 (`VECTOR_BACKEND`)**:
`make_vector_store` 는 `VECTOR_BACKEND` 로 분기한다. 미설정이면(`vector_backend_resolved`)
`STORAGE_MODE=pg` 는 `pgvector`, `sqlite` 는 `sqlite-vec` 이다. 명시 설정은 항상 우선한다.
- `sqlite-vec`(`STORAGE_MODE=sqlite` 기본): `SqliteVecStore`(vec0, `LOCAL_DATA_DIR/vectors.db`). 벡터를 graph/doc/sql 과 같은
  SQLite WAL 규율로 저장한다. 임베딩은 KURE 공유 헬퍼 `_make_kure_embedding_function` 로 앱측 계산 후 INSERT.
  검색 경로는 이원화: 팩 32개 이하의 pack-scoped 는 partition key exact KNN, 전역(pack 미지정)과
  팩 32개를 넘는 큰 범위는 기본 exact 브루트포스이며 `VECTOR_ANN=binary` 옵트인 시 **binary 2단계 ANN**(bit
  hamming coarse → float cosine rerank, 큰 범위는 조건에 맞는 범위 행만 후보, 행이 많은 팩은 맞는 행을 모두 rerank)으로 가속(기본 off, 기존 경로 불변; 기존 DB 는
  `scripts/migrate_add_binary_quantization.py` 로 bit 컬럼 backfill).
  설계·성능(전역 브루트포스·binary 2단계): `docs/vector-backends.md` §4.1.
- `pgvector`(`STORAGE_MODE=pg` 기본): `PgVectorStore`(HNSW `m=16,ef_construction=64`,
  쿼리 세션 `hnsw.ef_search=PG_EF_SEARCH` 기본 500. `docs/vector-backends.md` §4.2 Phase 2 게이트 재측정으로
  150→500 상향).
  전역 검색도 HNSW로 약 18만 벡터 전량 실측 p95 24.61ms라 sqlite-vec의 binary 2단계 같은
  별도 가속 불필요. 설계와 실측: `docs/vector-backends.md` §4.2.

모드×옵션 전체 매트릭스는 `docs/vector-backends.md` 참고.

관련 파일:
- `opencrab/stores/openai_embedding.py` — OpenAI 호환 임베딩 EF
- `opencrab/stores/llamacpp_embedding.py` — 로컬 GGUF EF (자동 다운로드 포함)
- `opencrab/stores/resilient_embedding.py` — 다중 primary 순차 체인 + 폴백 자동 전환 래퍼
- `opencrab/stores/factory.py` — `make_vector_store` 백엔드 분기 (VECTOR_BACKEND)
- `opencrab/stores/sqlite_vec_store.py` — sqlite-vec(vec0) 벡터 스토어
- `opencrab/config.py` — `vector_backend`/`vector_db_file`/`vector_collection`, `embedding_backend`, `openai_*`, `local_gguf_path` 등

성능 비교 (실측):

| 모델 | top-1 | MRR | 정답-무관 마진 | 건당 속도 |
|------|-------|-----|----------------|-----------|
| KURE-v1 LM Studio (주력, 1024d) | 5/5 | 1.000 | +0.447 | 0.06s GPU |
| KURE-v1 로컬 GGUF (폴백, 1024d) | 5/5 | 1.000 | +0.446 | 1.07s CPU |

벡터 일치도(LM Studio↔로컬 GGUF): cosine 평균 0.999853 — 폴백 호환 입증.

---

## 9. 그래프/문서 노드 키 집합 정합성 (#317, #404)

#55(PR #316)는 `ontology_get_node`/`ontology_list_nodes` 읽기를 그래프 스토어
하나로 좁혔다. 그러나 두 스토어에 각각 쓰기가 걸리는 한 키 집합이 어긋날 여지는
남는다. 한쪽 스토어에만 있는 노드는 그 방향의 쓰기가 실패했거나 예전 경로가 남긴
잔여물이다. 어느 노드가 어느 스토어에만 있는지는 `scripts/reconcile_doc_graph_nodes.py`가
진단한다.

**진단(그래프 쪽 읽기 경로, #404)**: 그래프 쪽은 `inspect_graph_identity()`
(노드와 엣지 전량을 원시+정규화+지문 세 겹으로 한 번에 적재하는, 마이그레이션
계획용 전량 인벤토리)를 쓰지 않는다. 대신 `graph_schema_state()`로 스키마
상태만 얇게 확인하고, `iter_graph_node_identities()`로 `node_id` 키셋
페이지네이션을 통해 그래프 노드를 배치 단위로 스트리밍한다(`LegacyNodeRow`에서
분류에 안 쓰는 원시 속성, 정규화 속성, 지문은 즉시 벗겨낸다). 이 진단 도구는 엣지를
전혀 읽지 않고 노드도 분류용 경량 필드만 있으면 되므로, 그래프 노드 수와
무관하게 메모리 사용량이 배치 크기로 유계다(#404: 이전에는 실제 규모에서
전량 인벤토리 방식이 커널에 종료되는 OOM을 냈다).

**진단(분류)**: 두 스토어의 노드 키 집합을 대사해 그래프 전용, 문서 전용, 양쪽에
있으나 타입이 어긋난 정체성 충돌, 같은 노드가 여러 스페이스에 중복된 경우를
전부 분류해 보고한다. 기본은 dry-run이고 아무것도 쓰지 않는다. 그래프 전용
노드의 `properties` 컬럼 값 자체가 해석 불가능하면(`property_error`가
`None`이 아니면) 정규화 검사보다 먼저 검사해 치유 대상에서 제외하고
`property_error` 사유로 보고한다(`_classify_graph_only()`). PG JSONB
컬럼이 이미 디코드한 문자열 스칼라를 다시 파싱해 우연히 성공하는 값(예:
`'{}'`)도 이 검사로 걸러진다 -- 재파싱 성공이 그 컬럼이 실제로 객체를
담았다는 증거가 되지 않기 때문이다(#317, `opencrab/common/graph_identity.py`의
`decode_raw_properties()`).

**치유 방향**: 그래프 전용 노드는 문서 스토어로 역채움한다. 그래프가 정본이므로
문서가 그 뒤를 따른다. 문서 전용 노드는 `--promote-doc-only` 플래그를 줘야
그래프로 승격한다. 그래프가 정본인 이상 승격은 옵트인이다. 진단 시점에
`prepare_node()`로 승격 가능 여부를 미리 검증하고, 검증을 통과하지 못한 노드는
치유 대상에서 빼고 사유와 함께 보고한다. 적용 직전에는 문서 스토어의 현재
상태를 다시 조회해(`get_node_docs_by_id()`) 원본 소실(진단 이후 문서 삭제)과
신규 space 중복(진단 이후 다른 space에 같은 node_id 추가)을 감지한다 -- 이
재확인 없이 진단 시점 값을 그대로 신뢰하면 이미 삭제된 문서가 빈 속성 그래프
노드로 되살아날 수 있다. 재확인을 통과한 값에만 같은 검증(`prepare_node()`)을
다시 거친다. 진단과 적용 사이에 문서 속성이 바뀌어 이 재검증이 새로 실패해도
그 노드만 건너뛰고 사유를 남기며, 나머지 노드의 처리와 도구 종료에는 영향을
주지 않는다.

역채움 방향도 같은 이유로 적용 직전 재확인을 거친다(#404). #317 원 설계는
진단 시점 스냅샷을 그대로 썼지만, 진단이 스트리밍으로 바뀌면서 healable 행의
무거운 속성 사본을 적용 시점까지 붙들고 있을 근거가 사라졌다. 대신
`get_node_identity_by_id()`로 그래프 쪽을 단건 재조회해, 원본 소실(적용 전
그래프 노드 삭제), 재조회 자체의 거부(malformed `properties`, 정규화 이슈,
space 없음), 정체성 변경(적용 전 같은 `node_id`가 다른 space나 type으로
재생성)을 각각 감지하고 사유와 함께 건너뛴다.

승격 결과 `outcome == "healed"`가 보장하는 것은 "승격 경로가 예외 없이
끝났고, 그 시점에 해당 노드가 그래프 스토어에 존재한다"는 사실뿐이다.
실제로 행을 새로 썼는지, 그 행이 정상 형태로 저장돼 있는지, 기존 행이
있었다면 이번 실행이 그것을 갱신했는지는 보장하지 않는다 --
`upsert_node()`가 동일 digest의 기존 행을 발견하면 INSERT도 UPDATE도
실행하지 않고 idempotent로 반환할 수 있기 때문이다. 이 재해석 문제
자체(`upsert_node()`가 `_as_dict()`로 기존 행을 재해석해 충돌을 놓치는
경로)는 `#317`의 범위 밖이며 `#402`로 이관했다.

**적용과 백업**

단일 SQLite 파일에서는 진단만 한다. 백업 옵션을 갖춘 `--apply`도
저장소를 열기 전에 종료 코드 3으로 거부한다. `opencrab packs repair-rows --all`로 수리 계획을 확인한다.

다섯 파일과 PostgreSQL에서는 `--apply`를 줘야 고친다. 역채움과 승격 모두 재조회와 쓰기 사이에
다른 쓰기가 끼어들 수 있으므로 서비스를 멈추고 적용한다. 다섯 파일은 그 전에
`--backup-to <경로>`로 `opencrab/stores/backup.py`의 온라인 백업(#128)을 거치거나
`--skip-backup`을 명시해야 한다. `pg` 모드는 이 백업이 실제 PostgreSQL 데이터를
보호하지 못하므로 `--backup-to`를 줘도 `--skip-backup`을 함께 명시해야 적용을
받는다. 적용 직전에 스키마 상태를 다시 읽어 `target`이 아니면 거부한다.

**실행 기록**

적용을 시작하면 각 행의 결과를 JSON Lines 파일에 남긴다. 기록 파일 쓰기가
실패해도 이미 끝난 스토어 쓰기는 되돌리지 않는다. 그 실패는 표준 오류로 알리고
0이 아닌 종료 코드로 끝난다.

```bash
python scripts/reconcile_doc_graph_nodes.py                                     # 진단만 (dry-run)
python scripts/reconcile_doc_graph_nodes.py --apply --backup-to /path/to/backup # 치유 적용
```

`tests/test_reconcile_doc_graph_nodes.py`가 분류 전수성(대조군 무변경, 그래프
전용 전수 보고), `thaw_json()` 기반 속성 복원, 승격 거부 사유, 스키마 상태 거부,
백업 게이트, 실행 기록 크래시 안전성, 완전 치유 뒤 두 스토어 키 집합 동등,
그리고 진단과 apply 직전 재확인 둘 다가 전량 인벤토리 경로(`inspect_graph_identity()`)를
쓰지 않고 스트리밍 경로만 쓴다는 것을 검증한다(#404). `tests/test_sql_graph_base.py`가
`iter_graph_node_identities()`의 배치 경계 스트리밍, `node_id=""` 노드 누락
방지, 실제 페이지 단위 fetch 수행(단일 무제한 fetch로의 회귀 방지)을 검증한다.

단일 SQLite에서 어긋난 노드 행을 찾고 고치는 명령은 `opencrab packs audit`와 `opencrab packs repair-rows`다. 정본은
[pack-contract-layer.md](pack-contract-layer.md)에 있다.

## 10. 질의 결과의 동일 본문 접기 (#482)

이 절은 `HybridQuery.query()`의 접기 계약의 정본이다. 접는 경우는 둘이다. 저장
본문이 같은 결과와, 같은 세션의 다른 판인 결과(#1152)다. 코드의 docstring은 이
절을 가리킨다.

질의는 그래프를 확장하고 점수를 매기기 전에 원문과 벡터 적중의 결과 id를 정한다(#1343).
팩 하나만 검색해도 `metadata.node_id`가 가리키는 노드는 읽을 수 있는 팩 전체에서 찾는다.
읽기 범위를 따로 받지 않으면 검색하는 팩에서만 찾는다. 범위 밖의 노드는 없는 것으로 본다.
결과 본문에는 검색하는 팩의 노드 속성만 쓴다. 저장된 메타데이터는 바꾸지 않는다.

- 같은 팩의 노드를 가리키는 청크는 그 노드로 묶는다. 다른 팩의 노드를 가리키면 각 원문의 id를 쓴다.
  `metadata.node_id`가 비었거나 문자열이 아니어도 원문 id를 쓴다. 개정본의 병합 키는 판본 저장소가 정한다.
- 노드가 없는 문서 이름은 그대로 쓴다. 다만 여러 팩의 적중이 같은 이름을 가리키거나
  그 이름이 읽을 수 있는 다른 팩의 원문 id이면 팩마다 그 이름으로 먼저 맞은 원문 id로 묶는다.
  같은 팩의 원문 id인 이름은 유지한다. `auto_pack`의 둘째 검색에서 처음 이름이 겹쳐도 첫 검색의 id는 유지한다.

적중만으로 정할 수 없는 참조는 검색마다 한 번에 읽는다. 노드를 찾지 못하고 원문의 팩도 모르는 이름은
읽을 수 있는 팩 전체에서 원문을 한 번에 찾는다. 검색에 맞지 않은 원문도 본다.
원문 묶음 조회를 지원하지 않는 저장소에서는 맞은 행만 본다.
그래프 저장소가 없거나 꺼져 있으면 적중만으로 판단한다.
노드나 원문 조회가 실패하면 해당 이름을 가리키는 각 원문의 id를 쓰고 `warnings`에 한 줄을 남긴다.
같은 질의에서 실패한 이름은 다시 조회하지 않는다.

같은 짧은 본문이 서로 다른 노드로 여러 번 적재되면 그 결과들이 limit 슬롯을
채운다. 결과마다 본문이 같으므로 호출자는 정보를 더 얻지 못한다. #482에서는
대화 덤프가 시스템 폴링 턴을 노드마다 적재해 이 상태가 생겼다. 서버는 어느
반복이 잡음인지 판정할 수 없으므로 노드를 합치지 않는다. 대신 질의 결과에서
접는다.

### 규칙

- 접기 키는 결과가 모은 저장 본문의 집합이다. 저장 본문은 벡터 leg와 FTS leg가 찾은
  원문 행의 글이다(`_tag_fold_bodies`). BM25 leg와 그래프 leg의 text, 노드의 벡터 행의
  text는 검색용으로 합성한 문자열이라 저장 본문이 아니다.
- 원문 행으로 찾지 않은 결과의 키는 답이 그 노드의 본문으로 보이는 글이다(#1301,
  `_tag_shown_bodies`). 근거 노드와 개정본은 id가 같은 원문(#1149)이고, 원문이 없으면 노드의
  `text` 속성이다. 그래서 원문 행으로 찾은 사본과 노드로 찾은 사본도 접힌다. 원문은 문장
  하나로 읽는다(`get_sources_scoped_exact`). 노드의 속성은 BM25와 그래프 leg의 결과에
  있고, 속성 없이 찾은 노드는 문장 하나로 읽는다(`read_nodes_scoped`). 앞세운 팩을 다시
  찾으면 읽기도 한 번 더 한다. 노드가 없거나 속성이 깨졌으면 키가 없어 접히지 않는다. 읽기가 실패하면 접지 못한 채로
  답하고 `warnings`에 `fold:` 줄 하나를 남긴다(#1395, 20절).
- 원문도 `text`도 없는 노드는 속성 이름과 값으로 키를 만든다(#1325,
  `result_text.fold_key`). 주장은 `statement`에, 개념은 `description`에 본문을 적기 때문이다.
  답의 글에서 숨긴 쓰기 도구 이름과 팩 id도 `source` 값이면 키에 남는다(#1336).
  날짜와, 찾은 길에 따라 `metadata`로 가는 줄도 넣으므로 찾은 길과 속성의 순서는 키를 바꾸지
  않는다. 빈 값, 지문, 이름에 채운 id, `document_id`는 넣지 않는다. 속성 하나나 날짜, 주장의 상태가 다르면
  저마다 자리를 지킨다. 키는 `statement`,
  `description`, `summary`, `content`에 글이 있거나, 낱말이 둘 이상이고 40자 이상인 글이 다른
  속성에 있을 때만 준다(`source`와 `heading_path`는 세지 않는다). 이름과 짧은 값만 같은 노드는
  서로 다른 것일 수 있다. 본문 없는 세션 기록(LogEntry)에도 주지 않는다. 그 자리에는 세션의 본문이
  보이는데(#1217) 제목이 같은 두 세션의 본문은 다르기 때문이다.
- 팩은 보지 않는다(#1303). 두 팩이 같은 법령을 담거나 한 팩이 다른 팩의 포크이면 같은
  글이 팩마다 있다. 접힌 결과는 자기 `metadata.pack_id`를 가지므로 어느 팩들에 있는
  글인지 알 수 있다. 찾은 범위 안의 결과끼리만 접는다. 세션의 판은 한 팩 안에서만 접는다.
- 한 노드가 병합 동안 저장 본문 여럿을 모으면 키는 그 집합 전체다. rerank 병합과
  flat 병합은 같은 node_id의 저장 본문을 합집합으로 합친다. 두 결과는 저장 본문
  집합이 정확히 같을 때만 본문으로 접힌다. 비슷한 글은 접지 않는다.
- 앞세운 팩의 순위와 합칠 때(`_take_turns`)도 같은 규칙으로 접는다(`_Fold`). 이미 실은 결과와
  키가 같은 결과는 새 자리를 얻지 않고 그 결과의 `members`에 든다. 그것에 접혀 있던 다른 판은
  아래 "같은 세션의 판" 절과 같이 자기 자리를 갖는다. 두 순위를 끝까지 접은 뒤에 자르므로 한
  자리에 든 것은 `limit`에 따라 달라지지 않는다.
- `members`와 `versions`의 점수는 대표의 점수를 넘지 않게 적는다. 접은 뒤에 대표의 점수가
  내려갈 수 있다(#1205, #663).
- 첫 접기는 병합 뒤에 돈다. 본문 없는 세션 기록은 최종 창에서도 접는다. rerank 경로에서는 rerank 결과
  상한(`_profile_for_query`의 `rerank_limit`)을 접기 뒤에 적용한다. 그래서 상한은 접은
  뒤의 결과를 센다. 그다음 limit을 적용한다.
- 대표는 최종 점수 순서에서 그룹의 첫 결과다. 나머지는 대표의
  `metadata.folded_duplicates`에 남는다. 값은 `count`와 `members`다. `members`의
  각 항목은 그 결과가 접히지 않았다면 받았을 결과 항목(`QueryResult.to_dict()`의
  키와 값)이다. 다만 대표의 글에 그대로 있는 `text`는 싣지 않는다(아래 "구성원의 글" 절).
- 대표 후보 metadata에 folded_duplicates가 이미 있는 그룹은 기존 값 보존을 위해
  접지 않는다.
- 세션의 판은 아래 "같은 세션의 판" 절의 규칙으로 함께 접고 `versions`에 남긴다.
- `QueryResult.folded_count`는 접힌 결과 수다. `to_dict()`에는 나가지 않는다.
  호출자는 이 값으로 접기 블록과 호출자가 쓴 같은 이름의 metadata 값을 구별한다.
- 효과의 범위: 접기는 후보를 더 조회하지 않는다. 결과는 각 leg가 가져온 후보에서만
  나온다. 같은 본문이 어느 leg의 후보 상한을 채우면 그 leg는 상한 밖의 다른 본문을
  가져오지 않는다. limit이 0 이상이면 결과 수는 limit을 넘지 않는다. rerank 경로의 결과 수는
  `rerank_limit`도 넘지 않는다. 어느 상한이 걸리는지는 `HybridQuery.query`와
  `_profile_for_query`가 정한다.

### 구성원의 글 (#1323)

구성원의 글은 대개 대표의 글과 같다. 그대로 실으면 같은 글이 응답에 구성원마다 되풀이된다. 그래서 다음이 모두
맞으면 구성원의 항목에 `text` 키가 없다. 읽는 쪽은 대표의 `text`를 읽는다.

- 구성원의 글 전체가 대표의 글 안에 줄 단위로 있고, 그 자리가 응답에 보일 앞부분(`QUERY_FIELD_CHAR_LIMIT`)에 있다(`pressure: 10`은 `pressure: 100`에 있는 것이 아니다). 구성원에만 있는
  줄이 있으면 글을 모두 싣는다.
- 구성원의 글이 상한에서 잘리면, 대표의 `truncation`이 나머지를 읽는 길(원문 위치자나 `ontology_get_node`)을 준다.

글을 뺀 항목에는 글의 `truncation`과 위치자도 없다. `metadata`, `canonical`, 점수, 판본 블록은 그대로다. 노드를 읽지
못해 글이 빈 구성원은 `text`를 지킨다. 서버 안의 `QueryResult`는 글을 지니므로 조문 경고(#664)는 바뀌지 않는다.

### 같은 세션의 판 (#1152)

이어진 세션은 저장할 때마다 새 노드가 된다. 앞의 판을 덮으면 저장된 글을 잃기 때문이다(#483). 판은 앞부분이
같고 뒤만 길어지므로 저장 본문이 같지 않다. 응답은 글을 앞에서부터 자르므로 읽는 쪽에는 같은 글이 되풀이된다.

- 한 팩에서 `<id>`와, 그 본문을 담은 파생 노드(`<id>#text`, `<id>#text-<요약값>`)가 한 세션이다. id를 만드는
  규칙(`opencrab/pack/fork_remap.py`의 `derive_text_id`)의 역으로 `<id>`를 찾는다. 글이 비슷한지는 보지 않는다.
  id의 모양은 호출자가 다른 노드에도 쓸 수 있으므로 그 결과의 팩에서 노드를 읽어 저장할 때의 조건을 본다. 파생
  노드는 evidence의 TextUnit이고 `source_id` 속성이 `<id>`일 때만 판이다. `<id>`는 evidence의 LogEntry나 TextUnit일
  때만 그 세션이다. 읽지 못한 노드는 접지 않는다. `<id>`가 결과에 없어도 판끼리는 접힌다.
- 한 결과가 두 까닭에 모두 맞으면 세션을 먼저 본다. 세션의 대표와 저장 본문까지 같은 판은 `members`에, 나머지
  판은 `versions`에 남긴다. 다른 노드에 접힌 판은 세션을 대표하지 않는다. 그 세션의 다음 판이 자기 칸을 갖는다.
- `versions`의 항목은 `node_id`와 `score`다. 대부분 같은 글이라 본문을 다시 싣지 않는다. 글은
  `ontology_get_node`로 읽는다. `count`는 `members`와 `versions`를 더한 수다. 접힌 판이 없으면 `versions`가 없다.
- 대표는 점수가 가장 높은 판이고 가장 새 판이 아닐 수 있다. 저장된 판은 지우지 않고 표시도 쓰지 않는다. 대표가
  본문 없는 세션 기록이면 아래 "본문 없는 세션 기록" 절의 규칙으로 본문을 보인다.
- 접기는 결과의 창을 자르기 전에 한다. 접어서 생긴 칸은 다음 결과가 채운다. 한 세션의 판이 어느 leg의 후보
  상한을 모두 채우면 위 "효과의 범위"와 같이 그 leg는 다른 결과를 더 가져오지 않는다.

### 본문 없는 세션 기록 (#1217)

클라이언트는 세션을 `<id>`의 기록(evidence의 LogEntry. 제목, 프로젝트, 끝난 때)과 `<id>#text`의 본문으로 나눠 저장한다.
기록의 임베딩 글에는 프로젝트 이름이 있어 그 이름이 든 질의와 가장 가깝지만 답은 본문에 있다. 그래서 돌려줄 결과에
본문 없는 기록이 있으면 그 자리에 본문 노드를 보인다.

- 본문 없는 기록은 결과에 보일 자기 글이 없는 LogEntry다. `text` 속성이 없거나 빈 글이고, 같은 팩에 같은 id의 증명된
  원문도 없는 것이다. 질의가 `spaces`를 주면 그 밖의 공간의 원문은 결과에 보이지 않으므로 없는 것으로 본다(#1249). 자기 글이 있으면 그것을 보인다. 다른 원문이 `node_id`로 기록을 가리켜 찾아진 결과도 그 원문을 보인다.
- 보일 본문은 접힌 판 가운데 글이 있고 점수가 가장 높은 것이다. 그런 판이 없으면 `derive_text_id(<id>)`의 노드를 읽는다.
  위 절의 판과 같은 조건(같은 팩, evidence의 TextUnit, `source_id`가 `<id>`)을 보고, 저장된 글이 질의의 `spaces`에
  맞아야 한다. 다른 결과가 이미 보이는 노드는 되풀이하지 않고, 기록과 그 결과를 한 자리로 합친다(#1321).
- `node_id`, `text`, `metadata`, `canonical`은 본문 노드의 것이다. 자리, `score`, `raw_score`, `source`는 기록의 것이고
  순위를 다시 매기지 않는다. 기록은 `versions`에 있고 `count`에 든다. 기록의 자리를 본문이 받으면 첫 항목이고, 다른 자리의
  본문과 합치면(#1321) 그 자리에 있던 판의 뒤에 온다.
- `graph_context`와 `arrivals`는 그 결과를 찾은 까닭이므로 기록의 것을 지킨다. 이때 `edge_endpoints`는 기록을 가리킨다.
  결과 사이의 엣지(#1151)는 기록의 것과 본문 노드의 것을 모두 그 자리의 것으로 본다. 기록의 엣지가 먼저다. 그래서 다른
  결과의 `graph_context`가 `versions`에 있는 기록의 id를 가리킬 수 있다. 결과 하나는 엣지 하나를 보이므로, 기록과 본문에
  엣지가 하나씩 있으면 기록의 것만 보인다.
- 창을 자른 뒤, 응답을 만들기 전에 한다. 앞세운 팩의 결과를 합친 뒤이기도 하다. 후보를 더 찾지 않고 남은 자리의 차례를
  바꾸지 않으므로 기록을 프로젝트 이름이나 세션 id로 찾는 길은 그대로다. 합친 만큼 자리가 줄어 뒤의 결과가 앞으로 온다.
  읽지 못한 노드는 바꾸지 않는다.
- 최종 창에서 기록 대신 보이는 본문이 다른 결과의 본문과 글자까지 같으면 첫 자리에 합친다(#1321). 본문 노드는
  `members`에, 각 기록은 `versions`에 둔다. 이미 구성원인 본문에는 기록만 더한다. 구성원의 다른 줄은 남긴다.
  기록과 본문이 따로 순위에 들었으면(고른 팩을 한 번 더 찾은 때 등) 둘 가운데 앞자리에 둔다.
  자리의 점수는 앞자리의 것이다. 합치기는 자리의 수만 줄인다. 합친 결과는 모두 `members`나 `versions`에 남는다. 기록의
  엣지와 도착 경로는 그 본문에 붙고, 본문이 `versions`에 있어 id만 보이면 그 자리를 대표하는 판에 붙는다. 같은 자리의 다른
  결과는 제 것을 지킨다. 기록은 같은 팩의 본문하고만 합친다. 다른 팩의 원문이 같은 `node_id`를 가리켜도 합치지 않는다.
  앞에서 확인한 판과 원문을 다시 쓴다. 창 밖 후보를 더 읽지 않으므로 결과 수는 요청한 수보다 작을 수 있다.

### 응답 호환성

| 응답 표면 | 바뀌는 것 | 그대로인 것 |
| --- | --- | --- |
| MCP `ontology_query` | 저장 본문이 같거나 같은 세션의 판인 결과가 한 건으로 줄어 `total`과 결과 수가 줄 수 있다. 대표 `metadata.folded_duplicates`가 생긴다. 대표와 글이 같은 `members` 항목에는 `text`가 없다. `include_canonical_ids`가 참이면 `members` 항목도 `canonical` 보강을 받는다. | 결과 항목의 최상위 키와 점수 규칙 |
| CLI `query --json-output` | 같다(결과 수, 대표 metadata). | 결과 항목의 최상위 키와 점수 규칙 |
| CLI `query --json-envelope` | 같다(결과 수, 대표 metadata). | 결과 항목의 최상위 키와 점수 규칙 |
| REST `/api/query` | 같다(결과 수, 대표 metadata). | 결과 항목의 최상위 키와 점수 규칙 |

예외: 대표 후보 metadata에 folded_duplicates가 이미 있는 그룹은 기존 값 보존을
위해 접지 않는다.

### 재현 명령

```bash
.venv/bin/pytest tests/test_query_duplicate_fold.py tests/test_session_versions_1152.py tests/test_issue1217_session_text.py -q
```

### 결합 점수 (#1257, #1258, #1292, #1305, #1314, #1322, #1338, #1373, #1432)

재정렬을 켠 질의(`use_rerank=true`, 기본값)가 후보의 차례를 정하는 점수다. 접기 앞에서 정한다. 재정렬 서버(#663)와 다른 단계다.

1. 레그의 등수를 합친 값과 후보 글의 낱말 점수를 반씩 더하고 의도와 여러 레그의 가산을 준다(`Reranker.rerank`). 낱말 점수는 글의 앞
   4,000자(`_CROSS_CHARS`)만 토큰으로 나눈다. 글의 길이에 상한이 없어 다 나누면 이 단계만 몇 초가 걸린다. 의미 검색이 실패한 질의도 같다. 답의 글은 줄지
   않는다. 관계를 묻는 질의의 가산은 온 글에서 단서 낱말을 찾으므로 이 몫만 글의 길이를 따라 조금 는다. 질문이 관계를 묻는지, 결과에
   그 단서가 있는지, 후보의 상한과 그래프의 깊이를 늘릴지는 모두 `text_cues.found_cues`로 정한다(#1436). 한글 단서는 어디에 있어도 맞고,
   영문 단서는 낱말의 처음에서만 맞는다. 그래서 `openclaw`는 `law`를 묻는 말이 아니다. `change_log`, `riskScore` 같은 이름 안의 단서도
   보지 않는다. 우리말 질문에서 영어 글은 얻을 수 없는 낱말 점수의 일부를 따로 받는다(#1373, 아래).
2. 후보마다 질문과의 코사인 유사도를 구해 `(위의 점수 + 몫 x 유사도) / (1 + 몫)`으로 다시 매긴다(`mix_similarity`). 등수만으로는 의미 검색의 상위에서
   아깝게 빠진 글과 아주 먼 글이 같아서, 표현 하나만 겹친 먼 글이 이기기 때문이다. 유사도의 몫은 질문의 낱말이 글에 담긴 정도로 정한다(아래).
3. 질문에 한글이 없으면 한국어 글을 유사도로만 견주어 놓는다(`by_similarity`). 낱말 검색은 질문의 낱말이 그대로 든 글만 찾으므로, 언어가 다른
   글이 그 목록에 없다는 것은 관계가 없다는 근거가 아니기 때문이다.
4. 질문이 사실상 어떤 노드의 이름이면 그 노드에 `2 x (닮은 정도 - 0.5)`를 더한다(`raise_named`). 등수만으로는 BM25가 훨씬 높은 점수로 1위에
   둔 조각과 근소한 1위가 같고, 조각의 글에는 문서의 이름이 없어 다른 검색이 그 조각을 찾기 어렵기 때문이다.
5. 질문의 드문 확실한 식별자가 든 글에 0.3을 더한다(`raise_sure`). 그런 글은 낱말 검색이 더 찾아 둔다. 낱말 검색은 모든 낱말의 점수를 더하므로,
   질문에 다른 낱말이 여럿이면 식별자 하나만 맞은 글은 목록에도 들지 못하기 때문이다.

드문 식별자 가산을 받을 후보가 있거나, 질문의 조문이나 별표 번호를 온 낱말로 담은 후보가 있으면 유사도의 몫은 1이다. 그 밖의 검색은 `1 + 6 x (1 - 덮은 정도)`를 쓴다(#1338, #1432). 1번의 낱말 점수는 후보 가운데 가장 높은 글을 1로 나눈 값이다. 그래서 흔한 낱말 하나만 맞은
글도 다른 글이 하나도 맞지 않으면 1을 받고, 말로 묻는 질문에서 뜻이 맞는 글을 앞지른다.

- 덮은 정도(`Ranked.cover`)는 나누기 전의 가장 높은 낱말 점수를, 질문의 낱말을 반복 횟수까지 그대로 담은 평균 길이의 글이 받을 점수로 나눈 값이다. 1을 넘으면 1이다. 드문 낱말은 여기에서도 더 크게 세고, 이름이나 낱말이 다른 꼴로만
  든 글(`KT4417`을 물었는데 `KT4417은`)은 낱말 점수와 같이 덜 센다.
- 조문 번호(#1432): 유사도로는 제38조와 제138조, 제38조를 인용한 조문을 가르지 못한다. 몫을 키우면 낱말로 찾은 그 조문이 밀린다. `제38조제1항에 따른`처럼 다른 낱말에 붙은 번호만
  있으면 찾은 것이 아니다. 조문 번호와 말로 묻는 글이 섞인 질문도 그 조문을 찾으면 몫이 1이다.
- 가장 높은 낱말 점수가 기준 점수 이상이면 몫은 1이고 두 점수의 평균이다. 모든 낱말을 담아도 글이 길면 기준 점수에 못 미칠 수 있다.
- 낱말이 맞은 글이 없거나 질문에 낱말이 없으면 덮은 정도는 0이고 몫은 7이다.
- 코드(#1332)는 질문이 적은 꼴의 낱말로 센다. `KT-4417`은 두 낱말, `KT4417`은 한 낱말이다. 후보의 글은 그 꼴로 읽은 뒤에 세므로, 글이 코드를 어느 꼴로 적었든 덮은 정도와
  드문 식별자의 몫이 같다. 노드 BM25가 상한(`MOST_RESPELLED`)을 넘어 다른 꼴을 세지 않은 질문만 낱말의 드문 정도가 달라 덮은 정도가 조금 다를 수 있다.
- 한 질의의 후보는 모두 같은 몫을 쓴다. `auto_pack`의 두 검색은 저마다 정한다.

유사도는 다음과 같이 구한다.

- 의미 검색이 찾은 후보는 그 레그의 점수(`1 - 코사인 거리`, 0보다 작으면 0)를 그대로 쓴다. 나머지만 벡터 저장소의 `distances_of`가 읽는다. 읽는
  행은 그 노드의 id를 가진 행과 원문 검색이 찾은 행이다. 여럿이면 가장 가까운 값이다. 의미 검색이 찾은 후보의 다른 행은 읽지 않는다. 더
  가까운 행이 있으면 의미 검색이 먼저 찾으므로, 근사 색인이 그 행을 놓친 드문 경우만 값이 낮다.
- 의미 검색이 찾은 행이든 읽은 행이든 그 후보의 것만 쓴다. 병합 키가 그 노드이고, 팩이 후보의 팩이고, `spaces`를 주면 그 공간 안이어야 한다. 벡터의
  자리는 팩으로 갈리지 않아 같은 id를 다른 팩이나 다른 공간의 글이 가질 수 있다. 찾는 팩 밖의 행은 저장소가 읽지 않는다. 개정본은 후보가 될 때 이미 판정을
  받았으므로 그 원문 행을 다시 판정하지 않는다.
- 판본 저장소에서는 두 저장소 모두 읽는 스냅숏에서 기록선을 확인한다. 바뀌었으면 다른 레그처럼 질의가 끝난다.
- SQLite는 키로 하나씩 읽는다. id를 조건으로 준 KNN은 표의 벡터를 모두 훑어 훨씬 느리다. `auto_vacuum=INCREMENTAL`이 아닌 옛 파일에서는 더 걸린다
  ([migrations.md](migrations.md) 28절). PostgreSQL은 문장 하나로 읽는다.
- 쓸 수 있는 행이 없는 후보(그래프로만 온 노드 등)는 그 검색의 후보들의 가운데값으로 본다.
- 질문을 새로 임베딩하지 않는다. 의미 검색이 마지막으로 받은 벡터를 쓴다(`_prepared_embeddings.known`). 의미 검색의 재시도가 요청하는 때와 수도 그대로다.
  로컬 대체 모델이 만든 벡터이면, 의미 검색의 결과가 없어도 유사도를 쓴 답에 `embedding:` 경고가 붙는다(#709).
- 의미 검색이 실패했거나, 저장소에 `distances_of`가 없거나, 읽기가 실패하면 섞지 않고 1번의 점수로 4번과 5번을 한다. 읽기의 실패는 서버의 기록에
  예외의 종류만 남고 답의 `warnings`에는 나오지 않는다.
- `auto_pack`이 두 번 찾는 질의는 검색마다 따로 구해 섞는다. 두 순위의 점수가 같은 식에서 나오고, 팩을 고르는 첫 결과들도 섞은 순위다. 한
  검색만 유사도를 읽지 못하면 그 순위만 섞지 않은 점수로 남는다. 번갈아 싣는 규칙은 자리로 정하므로 차례가 섞이지 않고, 다른 검색이 얻은 값도 버리지 않는다.

낱말 점수는 다음과 같이 구한다(#1305).

- 노드 낱말 검색과 같은 함수(`query_terms`, `query_idf`, `bm25_score`)로 후보의 글을 재고, 후보 가운데 가장 큰 값으로 나눈다. 그래서 드문 이름 하나가
  흔한 말 여럿보다 무겁고, 한글 낱말은 조각이 몇 개 맞아도 한 몫이다. 글 길이의 평균은 그 검색의 후보들의 것이다.
- 문서 수와 문서 빈도는 그 검색의 노드 낱말 검색이 이미 센 것을 넘겨받는다(`WordHits.counts`). 다시 세지 않는다. 읽는 팩 범위에서 센 값이므로 범위
  밖의 팩은 점수에 들지 않는다(#781). `auto_pack`이 두 번 찾는 질의는 검색마다 자기 범위의 값을 쓴다. `spaces`는 빈도를 좁히지 않는다.
- 노드에 없고 원문에만 있는 낱말은 빈도가 0이다. 그런 낱말의 무게가 가장 크다.
- 빈도를 얻지 못한 질의(`use_bm25=false`, 노드 낱말 검색의 실패, 노드가 없는 범위)는 모든 낱말의 무게가 같다. 식은 같다. 메모리 색인이 상한 때문에
  저장소의 노드를 다 담지 못했을 때도 같다. 무엇이 색인에 남는지를 범위 밖의 팩이 바꾸므로 그 빈도를 점수에 쓰지 않는다.

한국어 글은 다음과 같이 놓는다(#1314).

- 한국어 글은 앞의 4,000자에 한글이 로마자보다 많은 글이다. 견주는 글은 재정렬이 보는 글이다.
- 한국어 글의 자리는, 유사도가 자기보다 크지 않은 나머지 글 가운데 가장 앞선 것의 바로 앞이다. 그 글의 점수를 받는다. 지금 자리가 더 앞이면 그대로 둔다.
  같은 자리에 온 한국어 글끼리는 유사도의 차례다. 나머지 글끼리의 차례와 점수는 그대로다.
- 유사도를 모르는 글은 옮기지도 견주지도 않는다. 유사도를 얻지 못한 질의는 바뀌지 않는다. 임베딩과 저장소를 더 읽지 않는다.
- 4번과 5번의 몫은 뒤에 더한다. 그래서 질문과 이름이 닮은 노드나 드문 확실한 식별자가 든 글은 그 몫만큼 앞에 선다. 그 밖의 낱말(`API`, 흔한 식별자)만 맞은 글은 한국어 글 뒤로 갈 수 있다.
- 질문에 한글이 있으면 하지 않는다. 같은 규칙을 우리말 질문의 영어 글에 쓰면 한국어 글이 정답인 질문이 더 많이 나빠진다. 그때는 아래의 보정을 쓴다.

우리말 질문의 영어 글은 다음과 같이 보정한다(#1373). 우리말 낱말은 영어 글에 있을 수 없어, 그 글이 낱말로 점수를 받지 못했다는 것은 관계가 없다는 근거가 아니다.

- 질문에 한글이 있고, 의미 검색이 찾은 후보이고, 영어 문장으로 된 글일 때만 한다. 영어 문장으로 된 글은 앞 4,000자에서 한글이 영문 글자의 10% 이하이고 `the`, `of`
  같은 기능어가 다섯 가지 이상인 글이다. 이름과 값의 나열이나 작업 기록은 영문 글자가 많아도 대개 들지 않는다. 기능어와 같은 낱말(`in`, `is`, `and`)이 여럿인 코드는 들 수 있다.
- 질문의 영문 낱말(두 글자 이상)과 코드(#1332)를 그 글이 모두 담아야 한다. 영문 이름은 영어 글에 있을 수 있으므로 없다는 것에 뜻이 있다. 코드는 어느 꼴로 적었든 번호까지 맞아야
  한다. 4,000자에 걸려 잘렸을 수 있는 끝의 낱말은 보지 않는다. 코드가 열여섯을 넘는 질문은 다 확인하지 않으므로 보정하지 않는다.
- 채우는 몫은 `min(0.5, 1 - 덮은 정도)`다. 덮은 정도는 위의 유사도의 몫에 쓰는 값이다. 질문의 낱말을 거의 다 담은 글이 있으면 메울 것이 거의 없으므로 덜 채운다. 그래서 상관없는 영어 글이 그 글을 앞지르기 어렵다.
- 결과가 있는 낱말 검색 가운데 그 글을 찾지 못한 것마다 `채우는 몫 / (60 + 의미 검색의 자리)`를 등수의 합에 더한다. 자리는 1부터 센다. 낱말 점수는 등수의 몫에 채우는 몫을 곱해 대신하고, 여러
  레그의 가산도 채우는 몫만큼 준다. 의도의 가산은 곱하지 않는다. 지금 점수가 더 크면 지금 점수를 쓴다.
- 보정한 등수의 몫은 1을 넘지 않는다. 검색마다 글의 첫 자리만 한 번 센다. 긴 글의 조각이 여럿 나왔다고 근거가 느는 것은 아니다. 나누는 값은 다른 후보의 점수와 같이 가장 큰 등수의 합이다. 그 값이 `(1 + 채우는 몫 x 결과가 있는 낱말 검색의 수) / 61`보다 작으면 이것으로 나눈다. 두 검색이 함께 찾은 글이
  없으면 가장 큰 합이 작아, 그대로 나누면 상관없는 영어 글이 질문의 낱말을 다 담은 글을 앞지른다.
- 보정한 점수는 의미 검색에서 그 글보다 앞선 다른 글의 점수를 넘지 못한다. 보정의 근거가 의미 검색의 자리뿐이기 때문이다. 그래서 더 가까운 우리말 답을 뒤의 영어 글이 앞지르지 않는다. 보정을
  받은 영어 글끼리는 서로 막지 않는다. 질문의 이름과 드문 식별자의 가산(4번과 5번)은 다른 근거이므로 이 뒤에 더한다.
- 보정하지 않은 후보의 점수는 바뀌지 않는다. 질문의 낱말이 어느 후보에도 없으면 메울 차이가 없으므로 하지 않는다.
- 남는 한계: 기능어가 다섯 가지보다 적은 한두 문장짜리 영어 글, 영어가 아닌 외국어 글, 질문의 영문 낱말을 다른 말로 적은 글은 보정하지 않는다. 숫자로 시작하는 이름(`2FA`, `7Zip`)은 단위가 붙은 수(`5kg`)와 가르지 못해, 그 이름이 없는 영어 글도 보정한다. 우리말로 물어 찾지 못하면
  부르는 쪽은 영어로 한 번 더 묻는다.
- 남는 한계: 의미 검색에서 더 가까운 우리말 글이 앞에 있으면, 답인 영어 글도 그 글을 넘지 못한다. 앞선 글이 질문의 낱말을 하나도 담지 못해 점수가 낮으면 영어 글의 점수도 거기까지만 오른다.
- 남는 한계: 덮은 정도는 글의 길이도 본다. 질문의 낱말을 다 담은 긴 글도 1보다 작다. 그 글을 낱말 검색 하나만 찾았고 의미 검색은 찾지 못했으면, 유사도가 높은 영어 글이 앞설 수 있다.
- 남는 한계: 질문의 낱말을 많이 담았지만 답이 아닌 우리말 글이 있으면 채우는 몫이 줄어, 답인 영어 글이 덜 오른다.
- 넣지 않은 식: 가두지 않으면 질문의 낱말이 하나도 없는 우리말 답을 바로 뒤의 상관없는 영어 글들이 앞지른다. 앞선 글의 점수를 뒤의 영어 글만큼 올리면, 질문의 낱말이 일부 맞은 답이 그 글들 뒤로
  밀린다.

이름은 다음과 같이 견준다(#1292).

- 닮은 정도는 질문과 이름을 빈칸과 부호를 뺀 소문자로 바꾸고 두 글자씩 자른 것의 Dice 계수다. 이름은 BM25 결과의 `name`과 `title`이고, 끝에
  괄호가 있으면(`제3조(목적)`) 뺀 꼴과 견주어 더 닮은 쪽을 쓴다. 둘 가운데 큰 값이 그 노드의 값이다. 이름은 BM25 결과에 실려 있어 DB를 더 읽지 않는다. BM25가 찾지
  못한 노드에는 더하지 않는다.
- 그 검색에서 값이 가장 큰 노드에만 더한다(같으면 모두). 0.5 이하면 아무것도 더하지 않는다. 번호만 다른 이웃 조문의 이름도 많이 닮아, 모두에
  더하면 함께 올라와 다른 정답을 밀어낸다.
- 한 팩에서 셋 이상의 노드가 함께 쓰는 이름은 뺀다. 그 노드들의 다른 이름은 그대로 센다. 세션 기록처럼 여러 기록이 프로젝트의 이름을 함께 쓰면, 그 이름에 낱말을 더해 물을 때
  상관없는 기록이 한꺼번에 올라온다. 셋은 그 검색의 BM25 결과 안에서 센다. `limit`이 40을 넘으면 BM25 결과도 많아져 셋이 될 수 있다.
- 유사도를 얻지 못한 질의에도 더한다. `auto_pack`이 두 번 찾는 질의는 검색마다 따로 셈한다. 판본 저장소에서는 그 시점에 맞는 개정본의 이름이다.
  메모리 BM25는 개정본을 찾지 않으므로, 그것을 쓰는 PostgreSQL과 노드 색인을 끈 SQLite에서는 개정본이 올라가지 않는다.
- 알려진 한계: 제목만 적은 목록 노드의 제목이 질문의 주제와 닮으면 그 노드가 앞에 온다.

확실한 식별자는 다음과 같이 다룬다(#1322).

- 확실한 식별자는 질문에 적힌 이름(`text_cues.question_names`) 가운데 영문 글자와 숫자가 섞였거나(`KT4417`), 가운데에 밑줄이 있거나(`lantern_sync`), 소문자 바로
  뒤에 대문자가 오는 것(`lanternSync`)이다(`text_cues.sure_names`). 두문자어, 보통 영문 낱말, 숫자, 단위가 붙은 숫자(`220V`, `10kg`, `125cc`, `64bit`)는 뺀다.
  영어 차례를 나타내는 숫자(`1st`, `2nd`, `3rd`, `4th`)도 뺀다(#1433). 차례는 드문 이름(#1218)도 아니다. `1000ST`는 차례의 꼴이 아니라 이름이고, `1001ST`는 차례로 읽는다. 대소문자를 가리지 않는다. `KT 125cc`도 한 코드로 읽지 않는다.
  목록에 없는 `7Zip`과 `2FA`는 이름이다. 나눠 적은 코드(#1332)는
  이음표로 이었거나(`KT-4417`) 대문자와 숫자를 빈칸으로 나눈 것(`KT 4417`)만 들고, 어느 꼴로 적은 글이든 그 이름이 든 글이다. 해로 끝나는 것(`ABS 2007`), 빈칸 뒤가 한 자리 숫자인 것(`PC 2`), 점이 있는 것, 세는 말이 붙은 것(`B-101호`)은 아니다.
- 코드(#1332)는 모든 꼴의 문서를 더해 센다. 더한 수가 10개를 넘어도 질문과 글자가 같은 꼴(대소문자는 무시)로 적은 문서가 하나 이상 10개 이하이면, 그 꼴로 적은 글만 드문 이름을 가진 글이다.
  그러지 않으면 다른 꼴의 글이 많다는 까닭으로, 질문이 적은 그대로의 글이 상관없는 글에 밀린다.
- 드문지는 #1218과 같이 찾는 팩의 문서 10개(`RARE_NAME_DOCS`) 이하로 정한다. 다만 노드 BM25와 원문 FTS **모두에서** 드물어야 한다. 한쪽에서만 드문 이름도 세면
  그쪽이 찾은 글만 몫을 받아 다른 쪽이 찾은 정답을 앞지른다. 흔한지는 `spaces`로 좁히지 않는다. 이름이 여럿이면 저마다 정한다.
  노드 BM25는 #1218과 같이 조사가 붙은 꼴마다 센 수를 더한다. 그래서 몇 글이 이름을 여러 꼴로 되풀이하면 흔한 이름으로 보고 아무것도 하지 않을 수 있다.
  조사가 아닌 말이 붙은 이름(`KT4417인데`)이 원문에서 흔한지는 그 이름만 따로 찾아 정한다(#1335).
  그 말이 뗄 수 있는 것(`용`, `이면`)이면 두 검색 모두 적힌 꼴(`KT4417용`)이 든 글도 그 이름이 든 글로 센다(#1379).
  `auto_pack`의 둘째 검색은 고른 팩 하나의 수로 정한다.
- 두 검색은 그런 이름이 든 결과에 이름을 적고(`SURE_NAMES`), 상한 밖에 있는 그런 글을 `WordHits.more`에, 드물지 않은 이름을 `WordHits.common_names`에 따로 싣는다.
  더 찾는 글은 이름마다 10개를 넘지 않고 팩, 공간, 판본, 색인을 기다리는 행의 조건을 본래의 검색과 같이 지킨다.
- 두 검색의 답을 함께 본 뒤(`_with_sure_names`), 검색마다 그런 글이 둘(`SURE_NAME_HITS`)이 안 되면 `more`의 앞에서 둘이 될 때까지 결과의 끝에 더한다. 검색마다 앞 둘만 0.3을 받는다.
  두 검색이 모두 찾은 글도 한 번만 받는다. 같은 식별자가 든 글 여럿이 앞자리를 다 차지하지 않게 하려는 것이다. 질문의 이름이 여럿이면 둘은
  모든 이름을 합한 수다. 한 노드의 원문 조각 둘이 앞에 오면 그 둘로 센다. 원문 FTS는 밑줄을 낱말의 경계로 보므로 `lantern sync`가 든 글도 `lantern_sync`의 글로 센다(#1218과 같다). 이 글들은 [창 안의 자리](#결합-결과의-레그-상위-556-571)도 먼저 받는다.
- 확실한 식별자가 없거나 모두 흔한 질문과 재정렬을 끈 질의는 바뀌지 않는다.
- 수를 알려 주지 못하는 검색(PostgreSQL의 원문 검색, 끄거나 실패한 검색, 상한에 잘린 메모리 색인)은 드물다고도 흔하다고도 말하지 않는다. 그때는 다른 쪽만 보고 정한다. 그래서
  PostgreSQL에서는 원문에 흔하고 노드에 드문 이름도 드문 이름이 된다.
- 유사도를 얻지 못한 질의는 1번의 점수 차이가 2번에서 줄지 않아 0.3으로 1위까지 오지 못할 수 있다. 그래도 창 안의 자리는 받는다.
- 드문 식별자 가산을 받을 후보가 있으면 그 검색의 모든 후보에 유사도 몫 1을 쓴다(#1338). 다른 낱말이 거의 겹치지 않아도 식별자가 강한 단서이기 때문이다. 흔하거나 찾지 못한 식별자는 예외가 아니다.

`score`는 한 질의 안의 차례를 말하는 값이다. 1을 넘을 수 있고, 다른 질의의 점수와 견줄 수 없다.

걸린 시간은 도구 호출의 한 줄(#573)에 `rerank`와 `query.similarity`로 나온다. 가중치와 글자 수는 비공개 평가셋(`docs/issue-663-query-eval.md`)으로
골랐고 설정으로 열지 않는다.

```bash
.venv/bin/pytest tests/test_issue1258_similarity.py tests/test_issue1292_named_node.py tests/test_issue1305_word_weights.py \
  tests/test_issue1314_language.py tests/test_issue1322_sure_names.py -q
```

### 요청한 수와 순위 (#1485)

`limit`이 40(`_SAME_SEARCH`) 이하이면 검색마다 `limit` 10과 같은 수의 행을 읽는다. 재정렬을 켠 질의는 찾은 것 모두의 순위를 매기고, 같은 글을 접은 뒤 40개까지 남긴다.
그래서 40까지는 `limit`이 한 순위를 자르기만 하고, 첫 결과와 앞세운 팩이 바뀌지 않는다. 팩을 직접 적은 질의도 같다.

| 읽는 행 | 뜻 검색 | 낱말 검색(노드와 원문이 저마다) | 그래프 | 재정렬 뒤에 남기는 결과 |
| --- | --- | --- | --- | --- |
| 40 이하, 보통 질문 | 40 | 60 | 60 | 40 |
| 40 이하, 관계를 묻는 질문 | 80 | 100 | 100 | 40 |
| 40을 넘음 | 80 | 180 | 220 | 80 |

- 40을 넘으면 모든 검색이 위 표의 상한까지 읽는다. 그 순위는 40 이하의 순위와 다를 수 있다. 첫 결과와 앞세운 팩도 그렇다.
- 40까지는 `limit`을 늘려도 더 찾지 않는다. 한 문서의 조각이나 같은 글이 행을 다 써서 결과가 모자라면 `limit:` 경고가 좁은 질문이나 40보다 큰 `limit`을 권한다(#1365). REST는 `limit`을 25까지만 받는다.
- 지킨 글(아래 절)은 점수가 더 높은 글보다 앞에 있을 수 있다. 그 뒤의 `score`는 앞 결과보다 크지 않게 적으므로 점수는 늘 내려간다.
- 40 이하에서도 다음은 `limit`을 따른다. 앞의 둘은 첫 결과를 바꾸지 않는다.
  - `limit`이 10보다 작으면 지키는 레그 상위(아래 절)가 그 `limit`의 끝자리에 온다. 10부터는 늘 앞 10개 안의 같은 자리다.
  - 질문이 조문이나 별표의 번호를 물으면 `limit`개의 창에 그 글이 있는지에 따라 자리와 점수가 다르다("물은 조문의 자리"). 창에 없으면 따로 찾아 뒤쪽 결과의 자리에 넣는다.
    여러 팩에서 법의 이름 없이 번호만 물으면 창에 있던 것만 둘째로 올라온다.
  - 세션 기록의 자리에는 그 본문이 보인다(#1217). 본문이 창 안에서 다른 노드에 접혀 있으면 같은 글을 가진 그 노드가 보이고, 창 밖이면 본문의 노드가 보인다. 글은 같고 id가 다르다.
  - 재정렬 서버(#663)를 쓰면 서버에 보내는 앞 20개의 차례가 다를 수 있어 첫 결과도 바뀔 수 있다. `limit`이 10보다 작아 지키는 자리가 다르거나, 세션의 기록과 본문을 합쳐 `limit`이 20을 넘을 때 그 뒤의 글이 20개에 드는 경우다.
- 물은 조문을 따로 찾는 검색(#1458)은 이 규칙을 따르지 않고 늘 `limit` 20의 행을 읽는다.

기본값 10의 폭에 맞춘 까닭은 넓게 찾아도 앞의 답이 나아지지 않고 기본 질의만 느려지기 때문이다. 잰 값은 이슈 #1485에 있다.

```bash
.venv/bin/pytest tests/test_issue1485_limit.py tests/test_issue1365_row_limit.py -q
```

### 결합 결과의 레그 상위 (#556, #571)

이 소절은 `HybridQuery.query()`가 접기 뒤에 레그 상위를 다루는 계약의 정본이다.
설계와 근거는 `docs/issue-556-fusion.md`와 `docs/issue-571-fusion-rank.md`에 있다.

- 이 단계는 접기 뒤, rerank 상한 자르기 앞에 한 번 돈다. rerank 경로와 평면 병합
  경로가 함께 거친다. `limit`이 1 이상일 때만 돈다.
- 창은 앞 10개(`_VOTERS`)다. `limit`이 더 작으면 `limit`개다. `limit`을 더 늘려도 지킨 결과의 자리는 바뀌지 않는다(#1485).
- BM25 레그와 FTS 레그의 상위 2(`_LEXICAL_TOP_DEPTH`)는 창 안에 둔다.
  넣는 순서는 BM25 1위, FTS 1위, BM25 2위, FTS 2위다. 보장하는 그룹은 창 크기의
  절반(내림)까지이고 이 순서대로 채운다. 그래서 창이 4칸 이상이면 두 1위가,
  8칸 이상이면 두 레그의 상위 2가 모두 창 안에 든다. 보장 대상이 접힌
  구성원이면 그 그룹의 대표가 창 안에 든다.
- 재정렬을 켠 질의에 드문 확실한 식별자가 있으면 그것이 든 글(검색마다 앞 둘)을 이 순서의 맨 앞에 둔다(#1322, "결합 점수"). 상한은 그대로 창의 절반이다. 그래서
  이 글들이 자리를 쓰고 두 레그의 1위가 창 밖에 남을 수 있다.
- 창은 원래 점수 순서의 부분열이다. 결과는 계속 점수 내림차순이다. 이
  단계는 결과를 더하거나 빼지 않고 결과 객체를 고치지 않는다.
- vector 레그와 graph 레그의 1위는 옮기지 않는다.
- BM25나 FTS의 **1위**가 돌려주는 `limit`개에 없으면 `warnings`에 `fusion: {n} top keyword hit(s) fall outside the
  returned results; a larger limit can show them`을 더한다. 창이 4칸 이상이면 두 1위가 늘 창 안이므로 이 줄은 `limit`이
  1에서 3이거나 위의 식별자(#1322)가 자리를 쓴 때만 붙는다. 어휘 레그 2위와 vector, graph의 1위는 세지 않는다. 그것이 창 밖에 남는 일은 흔하고, 부르는 쪽이 할
  일이 없는 줄이 늘 붙으면 다른 경고가 묻힌다(#1275).
- `auto_pack`이 두 번 찾는 질의에서는 드문 식별자를 담은 어휘 레그 상위만 지키고, 위의 `fusion:` 줄도 그 상위(2위까지)만 센다("앞세운
  팩" 아래의 "섞은 답의 레그 상위", #1218 #1238). 고른 팩이 같은 글의 다른 노드를 먼저 실었으면 상위는 그 자리의 구성원이므로 답에 있는 것으로 센다. `auto_pack`을 끈 답과 팩 하나에서 찾은 답은 이 절 그대로다.
- vector, BM25, FTS 레그 가운데 하나가 자기 상한만큼 행을 돌려줬고 돌려줄 결과가 `limit`보다 적으면 `limit: the search
  stopped before it had {limit} results; ...` 한 줄을 더한다(#1365). 접기와 앞세운 팩의 합치기가 모두 끝난 뒤에 한 번 센다.
  재정렬의 80건 줄이 있으면 더하지 않는다. 상한과 순위는 바꾸지 않는다.
- 어휘 레그 3위 이하와 vector, graph 레그 2위 이하는 이 단계가 다루지 않는다.
  결합 점수의 순서(위의 "결합 점수")와 평면 병합의 순서가 정한다.

재현 명령:

```bash
.venv/bin/pytest tests/test_query_lexical_reservation.py -q
```

### 재정렬 서버와 번호 경고 (#663, #664)

정본은 [`docs/issue-663-rerank.md`](issue-663-rerank.md)다.

- `RERANK_API_BASE`가 있으면 위의 단계와 앞세운 팩까지 끝난 순위의 앞 20개를 바깥의 교차 인코더 서버가 읽고, 지금 순위와
  모델 순위를 반씩 섞어 다시 놓는다. 실패하면 서버가 없을 때의 답에 `rerank:` 경고 한 줄을 더한다.
- 모델이 답했으면 위의 `fusion:` 줄은 모델이 읽지 못한 상위만 센다. 레그 상위의 자리 보장은 다시 걸지 않는다.
- 질문에 적힌 조문이나 별표의 번호, 법령 이름과 번호의 짝, 품번이 결과 어디에도 없으면 `question:` 경고 한 줄을 더한다(#664, #1302).
  이 줄은 결과를 바꾸지 않는다. 요청한 공간 밖의 원문에 있는 번호는 결과가 보이지 못하므로 세지 않는다(#1505). 품번은 노드 색인과 원문 FTS가 이미 센 문서 수(`WordHits.absent_names`)가 둘 다 0일 때만 본다.

### 물은 조문의 자리 (#1458, #1384, #1475)

질문에 조문을 여럿 적고 주제를 함께 쓰면, 주제의 낱말이 많은 글이 짧은 조문을 창 밖으로 밀어낸다. 그래서 창을 자른 뒤에(앞세운 팩과
모델의 순위까지 끝난 뒤) 물은 조문이나 별표 **자신**이 창에 있는지 보고, 없는 것만 `<법의 이름> 제72조`라는 짧은 질문으로 다시 찾는다.
모두 있으면 저장소에 더 묻지 않는다. 조문을 하나만 물었어도 그 조문이 창에 없으면 찾는다. 그다음 물은 조문 자신을 첫 결과 바로 뒤에
놓는다. 조문이나 별표를 적지 않은 질문은 결과, 차례, 점수가 그대로다.

- **조문 자신**은 번호로 시작하는 줄(`제72조(업무)`), 법의 이름 뒤에 번호와 제목이 오는 줄(`온실관리법 시행령 제72조(업무)`), `[별표 2]`처럼
  괄호로 적은 줄이 있는 글이다. 노드의 제목과 원문의 본문을 함께 본다. `제72조에 따라`나 `제72조의2(업무)`는 제72조가 아니다.
  번호와 제목 뒤의 글이 또 다른 조문의 제목뿐이면(`제73조(등록)`), 또는 뒤에 글이 없고 위에 그런 줄이 있으면 목록이나 목차이므로 조문 자신이
  아니다. `제72조(준용)` 다음 줄이 `제71조, 제73조의 규정은`처럼 이어지면 조문이다. 글이 제목 한 줄뿐이면(노드의 이름) 조문 자신이다.
  괄호 없이 제목을 적은 목록(`제8조 점검`)과, 뒤에 다른 글이 이어지는 목록의 마지막 줄은 가리지 못한다.
- **문장 속의 인용**은 조문 자신이 아니다. 번호나 그 앞의 법 이름 바로 앞의 말이 조사로 끝나거나(`담당자는 온실관리법 제72조(보관) 규정`),
  앞에 해나 날짜가 있거나(`2020년 제72조(기한) 신설`), 한 줄에 같은 번호가 `|`를 사이에 두고 두 번 나오는(신구 대조표) 글이다. 맨 앞 칸이 법의
  이름뿐이면 대조표로 보지 않는다. `이`, `가`, `과`, `로`, `도`는 명사의 끝일 수도 있어서(`인사평가`, `수수료 부과`), 같은 줄에 문장이 이어지고
  앞에 장, 절이나 `#`의 제목이 없을 때만 조사로 본다. 그래서 `인사평가 제72조(점검) 점검은 매년 한다.`처럼 제목과 본문이 한 줄이면 놓친다. 빈칸 뒤의 `과`, `와`, `에`는 다른 낱말의 첫 글자이면 조사로 읽지 않는다
  (`[별표 2] 과태료 부과 기준`). `개정 이력` 아래의 `제72조(보관) 삭제`는 삭제된 조문과 가를 수 없어 조문으로 본다.
- `제3조 조장`, `제3조 2교대`, `제3조직`은 근무조와 조직이므로 조문을 물은 것으로도, 조문을 적은 것으로도 보지 않는다.
  별표에는 이 규칙이 없다(`별표 2 2교대 근무 기준`).
- **찾는 법**은 `_search(words_only=True)`다. 낱말 검색 둘만 부르고 의미 검색, 임베딩, 그래프 확장은 하지 않는다. 팩, 공간, 시점, 접기와
  출처 확인은 다른 검색과 같은 코드다. 앞세운 팩을 먼저 보고, 물은 법의 것으로 적힌 조문이 거기 없으면 질문의 팩 전체를 본다.
  질문에 법의 이름이 없으면 번호 앞의 낱말 넷과 뒤의 낱말 여덟을 함께 묻고, 그래도 없으면 번호만으로 묻는다. 법이 여럿 든 팩에서 주제가
  맞는 `제60조`를 고르기 위해서다. 검색 하나가 실패하면 지금의 답을 그대로 둔다. 찾지 못했거나 끝말만 같은 다른 법만 찾았고 창에도
  받아들일 조문이 없으면, 법 이름 앞의 낱말을 빼고 `제 72 조`로 한 번 더 찾는다. 원문 검색은 이때만 번호를 차례가 있는 구절로도
  찾으므로 질문의 첫 결과가 바뀌지 않는다. 별표는 뺄 앞 낱말이 있을 때만 한 번 더 찾는다. 노드 색인은 낱말 셋으로만 찾으므로, 글이 노드에만 있고 번호를 띄어 쓴 조문이
  많으며 숫자가 흔하면 놓칠 수 있다.
- 한 번의 검색이 물은 조문을 여럿 가져오면 그 번호들은 다시 찾지 않는다.
- **법의 이름**은 번호 앞에 적힌 것이고 조사는 떼고 읽는다. 이름 없는 번호는 앞에 적은 이름을 쓰고, 앞에 없으면 뒤의 첫 이름을 쓴다.
  `온실관리법 제12조, 시행령 제71조`의 시행령은 온실관리법 시행령이다. `...진흥법`, `...규정`, `...에 관한 규칙`처럼 끝이 같은
  이름이 많은 것은 띄어 쓴 앞 낱말까지 견준다. `지방공무원 복무규정`은 `국가공무원 복무규정`이 아니다. 질문에 이름의 끝만 있으면(`시행령
  제71조`) 그렇게 끝나는 법이 모두 맞는다. 저장된 조문의 법은 번호 앞의 이름(`온실관리법 > 제4장 > 제72조(업무)`), 그 위의 가장 가까운 이름 줄, 제목이나 다른
  값의 차례로 읽는다. 다른 법의 것으로 적힌 조문은 넣지 않는다. 이름은 다음 번호가 시작하는 자리에서 끝나고(`온실관리법제72조`), 질문의 폭
  없는 공백은 지우고 읽는다.
- **끝말이 같은 두 법**: `푸른 새싹관리법`과 `붉은 새싹관리법`은 끝말 바로 앞의 낱말이 다르다. 함께 물으면 따로 찾는다. 그 낱말은 이름의 앞부분일
  수도 주제일 수도 있다(`보관 절차 새싹관리법 제72조`). 그래서 낱말이 양쪽에 있고 서로 다르면 확실하지 않은 조문으로 보고, 창에 있어도 더 나은
  것을 찾는다. 찾지 못하면 물은 다른 조문이 쓰고 남은 자리에만, 창의 셋째 자리부터 넣으며 앞으로 옮기지 않는다. 처음부터 창에
  있던 것은 제 차례에 남는다. 팩이 여럿이어도 같다. 그 조문이
  주제어를 앞에 둔 질문의 하나뿐인 답일 수 있기 때문이다. 이름의 끝만 적힌 조문(`새싹관리법 제72조`, `현행 새싹관리법 제72조`)은 받아들이되,
  물은 낱말까지 맞는 조문이 함께 있으면 그것이 앞선다. 창에 끝만 적힌 조문이 이미 있으면 더 찾지 않는다. `현행`, `개정`, `종전`, `관련` 같은 말과
  조사로 끝난 말은 이름의 앞부분으로 보지 않는다. 위의 경고(#1302)는 이 낱말을 보지 않는다. 주제어를 이름으로 읽으면 답에 있는 조문을 없다고
  알리기 때문이다.
- 어느 법인지 적혀 있지 않은 조문과 줄인 이름에 맞는 조문은 확실하지 않으므로 팩 하나를 찾을 때만 넣는다. 앞세운 팩도 팩 하나다. 아는
  줄임말은 둘이다. `산안법`처럼 글자를 하나씩 딴 세 글자와, `공공기관운영법`처럼 `...에 관한 법률`의 앞을 이어 적은 것이다. 글자의
  차례로만 견주므로 그 팩에 비슷한 이름의 다른 법이 있으면 잘못 고를 수 있다. 다른 줄임말(`안전보건규칙`)의 조문은 넣지 않는다.
- `감리기준 제3조`처럼 번호 바로 앞의 `기준`, `지침`, `고시`, `훈령`, `예규`, `요령`으로 끝나는 말은 이름일 수도 주제일 수도 있다. 그 이름의
  조문을 먼저 고르고, 없으면 앞에 적은 법의 조문을 넣는다. 번호에서 떨어진 것은 질문에 법의 이름이 하나도 없을 때만 본다. 창에 이미
  받아들일 조문이 있으면 그 이름의 조문만 더 넣는다. 어느 법인지 적혀 있지 않은 조문은 넣지 않는다.
- **창에 드는 글**: 첫 결과와 이미 창에 있는 물은 조문은 남긴다. 나머지 가운데 낮은 자리부터 비우고(번호는 같고 다른 법으로 보이는 것은
  나중에) 찾은 것을 넣는다. 위의 레그 상위도 밀릴 수 있다. 찾은 글이 창에 있는 노드의 다른 조각이면 그 결과에 조각을 더한다. 한 결과의
  글에는 상한이 있어, 조각이 길면 더한 조각이 잘려 보일 수 있다. 어느 법인지 확실하지 않은 조문은 같은 번호의 확실한 조문을 찾으면 그 자리를
  내준다. 찾지 못하면 그대로 남는다.
- **차례**: 첫 결과는 바뀌지 않는다. 그 뒤에 물은 조문을 물은 차례로 하나씩 놓는다. 같은 조문이 여럿이면 번호가 글의 첫 줄에 있는 것을 고른다.
  해설이 조문을 옮겨 적은 경우다. 해설만 창에 있으면 조문을 더 찾지 않는다. 어느 법의 것인지 확실하지 않은 조문은 옮기지 않는다. 법의 이름
  없이 팩을 여럿 찾은 질문에서는 따로 찾아 넣은 조문을 끝에 둔다.
- **점수**: 따로 찾은 것은 남은 결과의 가장 낮은 값을 받는다. 차례가 바뀌면 그 점수들을 높은 것부터 다시 나눈다.
- 질문 하나에서 조문 열까지, 창이 비울 수 있는 자리까지만 찾는다. 찾지 않은 번호는 `question: the search did not look for ...`로 알린다.

재현 명령:

```bash
.venv/bin/pytest tests/test_issue1458_asked_articles.py tests/test_issue1384_asked_first.py tests/test_issue1475_article_judge.py -q
```

### 함께 찾은 결과 사이의 관계 (#1151)

그래프 확장은 다른 레그가 이미 찾은 노드를 결과로 다시 만들지 않으므로 그 노드까지의 엣지도 버린다. 그래서 순위, 접기, 상한 자르기가 모두
끝난 뒤 돌려줄 결과끼리의 엣지를 그래프 저장소에서 읽어(`edges_among_scoped`) `graph_context`가 빈 결과에 싣는다.

- 접힌 구성원(`members`)도 결과로 본다. `versions`에 id만 남은 판과 개정본(`vrev:`)은 보지 않는다.
- 두 끝과 엣지가 팩 범위 안에 있고, `spaces`를 주면 두 끝이 그 공간 안에 있어야 한다. `find_neighbors`가 이웃 노드와 엣지에
  거는 검사(SQL 조건과 읽은 값의 검사)를 두 끝에 그대로 건다.
- 결과마다 엣지 하나다. 아직 다른 결과가 보여 주지 않은 엣지, 가중치가 큰 관계, 순위가 높은 상대의 차례로 고른다.
  가중치는 `query.py`의 `_EDGE_WEIGHTS`다. 그래프 확장이 이웃의 점수에도 쓰지만, 재정렬은 그 점수가 아니라 저장소가 준 차례를
  쓴다. 그래서 가중치가 이웃의 순위를 바꾸는 것은 재정렬을 끈(`use_rerank=false`) 질의뿐이다(#1221).
- 그 노드와 이 질의의 다른 결과를 잇는 엣지가 더 있으면 그 수를 `more_edges`에 적는다. 그래프 확장이 만든 `graph_context`에도 적는다. 그래서
  어느 결과도 보여 주지 않은 엣지가 있으면 두 끝의 결과가 모두 수로 알린다. 나머지는 `ontology_list_edges`에 `node_id`를 주어 읽는다(#1340).
- 칸은 그래프 확장의 것과 같다. `anchor_id`는 엣지의 다른 끝이고 `depth`는 1이다. 방향은 `edge_endpoints`에 있다.
- 이미 있는 `graph_context`의 값은 바꾸지 않는다. 순위와 점수도 바뀌지 않는다. 재순위가 `graph_context`의 글을 읽으므로 그 앞에서 붙이면 안 된다.
- `null`은 이 질의의 다른 결과와 이어진 엣지를 찾지 못했다는 뜻이다. 노드에 관계가 없다는 뜻이 아니다. 읽지 못했을 때는 `warnings`가 알린다.
- 응답의 크기 예산(11절)이 뒤쪽 결과를 뺄 때 엣지의 상대가 빠질 수 있다. 그 id는 `edge_endpoints`에 남는다.

### 결과 노드의 직접 관계 (#1151)

"무엇이 X를 높이나"처럼 관계로만 답하는 질문에서 X는 대개 결과에 있지만 X와 바로 이어진 상대는 순위에서 밀린다. 그래서 자료가 아닌 노드의 결과에
그 노드의 관계를 5개까지 싣는다(`_add_relations`).

```json
"relations": [{"relation": "raises", "from_id": "n1", "to_id": "n2", "name": "상대의 이름"}],
"more_relations": true
```

- 노드의 공간이 `evidence`나 `resource`이면 싣지 않는다. 저장된 공간이 없으면 노드 유형의 공간으로 본다. 원문만 있는 결과와 개정본(`vrev:`)에도 싣지
  않는다. 자료만 있는 답은 이 칸 때문에 길어지지 않는다. 같은 id의 노드가 결과의 글과 다른 팩에 있으면(옛 자료) 그 노드의 관계도 싣지 않는다.
- `name`은 두 끝 가운데 이 결과가 아닌 쪽의 이름이다. `ontology_impact`와 같은 규칙(`node_name`)이고, 이름이 없으면 `null`이다.
- 관계가 더 있으면 `more_relations`가 `true`다. 그 노드의 모든 관계는 `ontology_list_edges`에 `node_id`를 주어 읽는다(#1340).
  관계를 찾지 못했으면 두 칸이 모두 없다. 자기 자신으로 가는 엣지는 싣지도 세지도 않는다.
- 그래프 확장과 같은 `find_neighbors`(한 홉, 양쪽 방향)로 읽는다. 팩 범위와 `spaces`의 검사도, 관계와 방향의 갈래마다 하나씩 도는 차례도 같다.
  `spaces`를 주면 그 밖의 상대는 나오지 않고, `more_relations`도 세지 않는다.
- `find_neighbors`는 상대마다 엣지 하나만 준다. 그래서 상대가 5개 이하이면 같은 상대와의 다른 관계도 읽어(`edges_among_scoped`) 뒤에 잇는다.
  상대마다 하나씩 먼저 싣고, 남은 자리에 나머지를 싣는다.
- 순위와 재정렬 모델이 끝난 뒤에 읽는다. id, 차례, 점수, `graph_context`는 바뀌지 않는다. 접힌 구성원에는 싣지 않는다. 그 관계는 구성원의 id로 읽는다.
- 상대의 이름은 조문과 품번의 경고(#664, #1302)가 보지 않는다. 그 상대의 글이 답에 없기 때문이다.
- 노드 하나에 읽기가 두 번까지다. 읽지 못한 노드가 있으면 나머지로 답하고 `warnings`가 그 수를 알린다.

재현 명령:

```bash
.venv/bin/pytest tests/test_query_result_links_1151.py -q
```

## 11. 질의 응답 크기 처리 (#511)

이 절은 MCP `ontology_query`, REST `/api/query`, CLI `query --json-envelope` 응답의 크기 처리 계약의 정본이다. 설계와 결정표는
`docs/issue-511-query-text-cap.md`에 있고 코드는 `opencrab/services/result_caps.py`다.
세 구조화 응답은 같은 항목 상한을 적용한다.

### 결과의 글 (#1068)

순위와 원문 증명은 색인에 든 글로 계산한다. 접기는 읽을 본문을 본다(10절). 그 글에는 노드 id 조각, `pack id`, `owner id`처럼 읽는 쪽에 필요 없는
말이 있다. `HybridQuery.query`는 계산이 끝난 뒤 원문과 노드에서 결과의 `text`를 만든다
(`opencrab/ontology/result_text.py`). MCP, REST, CLI가 같은 글을 받는다.

- 순서는 원문의 글, 본문 속성(`_TEXT_FIELDS`)의 글, 나머지 속성의 `이름: 값`이고 줄바꿈으로 잇는다. 본문 속성의 값이 글이 아니면
  (숫자, 거짓, 목록) 나머지 속성처럼 적는다. 나머지 속성은 그 결과의 `metadata`에 같은 이름과 같은 값으로 있으면 적지 않는다. 다만 원문도
  본문 속성도 없으면 모두 적는다. BM25와 벡터가 찾은 결과의 `metadata`에는 노드의 속성 가운데 시각만 있다.
- 노드의 `source`가 쓰기 도구 이름(`pack_create`, `pack_ingest`, `obsidian`)이나 결과의 팩 id와 같으면 글에 덧붙이지 않는다(#1336).
  사람이 적은 다른 출처와 배열, 객체는 전처럼 표시한다. 저장한 속성, `ontology_get_node`의 답과 낱말 색인은 그대로다.
  남은 글이 검증한 원문 하나와 같으면 그 증명을 쓴다. 응답에서 그 글을 자르면 `source_locator`로 원문을 이어 읽을 수 있다.
- 노드의 시각은 `metadata`에 팩이 쓴 이름 그대로 있다(#1295). 본문이 길면 글의 끝이 잘려, 언제 것인지 알 수 없기 때문이다. 시각인지는 이름이 아니라
  값으로 정한다. 값 전체가 `YYYY-MM-DD`이거나 그 뒤에 `T`나 빈칸과 시각이 붙은 글이다. 본문 속성은 이름 없이 글에 보이므로 올리지 않는다(한계: 제목이
  날짜이고 본문이 길면 그 제목은 잘린다). `metadata`의 같은 이름에 이미 값이 있으면 그 값을 두고, 노드의 다른 값은 글에 적는다. 노드를 아직 읽지
  않은 결과는 키로 한 번 읽는다. 문서의 시각은 `canonical.document_dates`에 있다. 문서가 결과의 노드 자신이거나 시각을 적지 않았으면 키가 없다.
  원문 행과 팩이 다른 노드의 시각과 결과와 팩이 다른 문서의 시각은 이 자리에 싣지 않는다. 재정렬 서버(#663)에 보내는 글에는 시각의 줄이 그대로
  있어 순위가 바뀌지 않는다.
- 본문 속성의 값이 앞에 나온 글과 같으면 다시 적지 않는다. 40자 이상인 값은 다른 본문 속성이나 원문에 들어 있기만 해도 적지 않는다.
- 다른 원문 조각에 든 조각은 다시 보이지 않는다. 낱말이나 수가 조각의 끝을 넘어 이어지면 든 것이 아니다. 그래서 `최대 10`과
  `최대 100`은 둘 다 보인다(#1357).
- 원문 조각은 검색 갈래가 찾은 차례로 잇는다. 줄바꿈까지 합쳐 4,000자를 넘으면 원문 낱말 검색의 첫 조각만 맨 앞으로 옮긴다(#1363).
  다른 조각이 잘리기 전에 그 조각을 담고 있으면 그 가운데 가장 긴 것을 앞에 둔다.
  이때는 다른 조각이 잘리기 전에 보인 글만 되풀이로 본다. 긴 조각의 잘린 뒤쪽에만 든 짧은 조각은 따로 보인다.
  본문이 같은 행이 여럿이면 낱말 검색이 찾은 행의 값이 앞이다.
  그 검색에 맞은 조각이 없으면 차례를 유지한다. 순위, 점수와 재정렬 서버에 보내는 글은 그대로다.
  재정렬을 끄면(MCP `use_rerank=false`) 첫 적중의 점수를 두고 원문은 하나만 보인다.
  노드가 먼저 맞으면 뒤에서 찾은 첫 원문을 앞에 붙인다(#1364).
- `metadata`는 본문이 한 글자라도 보이는 행의 값을 우선한다(#1362). 행이 적지 않았거나 빈 값만 노드의 값으로 채운다.
  행이 `provenance`에 쪽이나 주소를 적었으면 노드가 옛 이름(`page`, `source_url` 등)으로 적은 다른 값으로 채우지 않는다.
  노드가 적은 다른 값은 위의 속성 표시 규칙을 따른다. `pack_id`와 `node_id`는 유지하고 `provenance`는 따로 계산한다.
  행이 여럿이면 모든 행이 같은 값으로 적은 이름만 남긴다. 서로 다른 값은 `metadata.parts`에 글의 차례로 싣는다(#1357).
  각 항목에는 `source_id`와 다른 값만 있다. 노드와 팩의 id, 공간, 목록과 객체는 싣지 않는다. 행이 적은 `provenance` 객체는
  서로 다르면 싣는다. 쪽 번호가 그 안에만 있을 수 있다. `source_id`는 행의 id이고, 행이 같은 이름으로 적은 값은 싣지 않는다.
  앞의 다섯 행까지 싣고 더 있으면 `metadata.more_parts: true`를 붙인다. 한 행만 보이면 두 키가 없다.
- 노드 id, 노드 형, 공간, 팩, `degree`, 소유자 id는 적지 않는다. 노드 형과 공간은 MCP의 `canonical`에 있다. 출처 객체
  `provenance`도 적지 않는다. 결과의 `metadata`에 있다.
- 값 전체가 16진수 32자 이상인 속성(제목 같은 본문 속성도, 앞에 `sha256:` 같은 이름이 붙은 것도 같다)은 읽는 쪽에 뜻이 없어 적지 않는다(#1116). MCP가
  `canonical`을 붙이는 질의에서는 `document_id`도 적지 않는다. 이 둘을 빼면 보일 글이 하나도 없을 때는 적는다. 뺀 값은
  `ontology_get_node`에 그대로 있다. 한계: 색인에는 있고 그래프에는 없는 노드는 `canonical`이 풀리지 않아 그 `document_id`가 결과에 없다.
- `canonical.document_id`는 처음 보이는 행의 `document_id`, 노드의 `document_id`, 결과의 `metadata.document_id`, 노드의 `source_id` 가운데 호출자가 읽을 수 있는 노드가 있는 첫 값이다(#1150, #1357).
  결과와 같은 id의 노드가 다른 팩에만 있으면 `canonical.resolved`는 거짓이다.
  옛 노드의 `source_id`에는 원본 자료의 열쇠가 들어 있을 수 있어 노드가 없는 값은 건너뛴다. 하나도 없으면 `null`이고 `unresolved_fields`에
  적는다. 이때 노드에 적힌 값은 `text`에도 나오지 않는다. `ontology_get_node`에는 있다.
- 근거의 본문과 출처는 어느 갈래로 맞았는지에 달리지 않는다(#1149). 노드로만 맞은 `evidence` 공간의 노드와 개정본은 같은 id, 같은 팩의 원문 행을
  기본 키로 한 번 읽고, 원문 검색과 같은 검증을 거친 본문을 맨 앞에 둔다. `source_locator`와 `truncation`, 행에만 있는 값도 함께 맞은
  결과와 같다. 원문 행이 없거나 검증을 통과하지 못하면 노드의 글만 준다. 원문으로만 맞았고 보이는 원문 행에 주소가 하나도 없으면 같은 id, 같은 팩의
  노드를 한 번 읽어 행이 적지 않은 출처의 필드를 채운다. 제목 같은 노드의 다른 속성은 붙이지 않는다(시각은 위의 규칙대로 `metadata`에 있다). `spaces`를 정한 질의에서는 원문 검색처럼 그 공간을
  적은 행만, 그 공간의 노드만 쓴다. 원문 저장소가 답하지 않아 원문을 증명하지 못한 결과에는 노드의 출처를 붙이지 않는다. `metadata.node_id`로만 노드를 가리키는 원문 행은 찾지 않는다.
  원문의 글이 앞에 오므로, 본문이 항목 상한보다 길면 제목으로 맞은 결과에도 노드의 글이 보이지 않는다. 응답 예산에 드는 결과의 수도 준다.
- 이 보충은 순위와 접기가 끝난 뒤에 돌려줄 결과와 접힌 구성원에만 한다. id, 순서, 점수는 그대로다. 접기는 보충할 본문을 미리
  보므로 그 본문이 같은 결과는 이미 접혀 있다(#1301).
- 원문이 항목 상한에 닿으면 노드의 글을 붙이지 않는다.
- 고쳐 쓰는 사이에 물어도 결과 하나가 한 때의 글과 값을 내게 한다(#1371). 검색 갈래는 저장소를 서로 다른 때에 읽는다. 찾은 원문은 지금
  저장된 행의 글과 값으로 보이고, 벡터만 옛 글로 남은 행(#1358)도 같다. 저장된 행의 공간이 `spaces`에 없으면 그 적중을 뺀다. 저장된 행이
  없으면 찾은 글을 증명 없이 그대로 둔다. 앞세운 팩을 다시 찾을 때(#1205)는 글이 앞에서 읽은 행과 다른 적중의 행만 한 번 더 읽는다.
  낱말 검색이 찾은 노드는 지금 저장된 속성으로 보인다. 관계를 붙일 때(#1151)와 같은 읽기를 쓰므로 읽는 수는 늘지 않는다. 노드의 `text`가 id가 같은
  원문과 본디 다르면 둘 다 보인다. 찾은 뒤에 바뀌었는데 원문과 다르거나, 원문과 다른데 다시 읽지 못하면 `text`만 뺀다. 시각을 정한 질의(`valid_at` 등)는
  찾은 글을 그대로 둔다. 결과 id는 그래프 확장과 다른 갈래가 이미 쓰므로 바꾸지 않는다. 한계: 순위, 드문 이름의 표시(#1302), 재정렬 서버에
  보내는 글과 접힌 구성원의 노드, 그래프로 찾은 이웃의 `metadata`는 찾을 때의 것이다. 원문 행을 읽은 뒤(앞세운 팩의 검색이나 재정렬 서버를 기다리는 사이)에 쓰면 노드에만 있는
  제목과 날짜가 원문보다 새것일 수 있다. 다섯 파일 저장소는 노드와 원문을 따로 커밋하므로 그 사이에 물으면 두 글이 함께 보일 수 있다.
- `spaces`를 정한 질의는 결과를 만들기 앞에서 다시 읽은 노드의 공간을 본다(#1486). 찾은 뒤에 그 밖으로 옮겨진 노드가 준 것은 결과와 접힌 구성원에서
  뺀다. id가 같은 원문 조각은 행의 공간이 `spaces`에 있으면 남고, 그때도 `canonical`은 지금의 노드를 가리킨다. 남는 것이 없으면 빠지고, 접힌 구성원이
  있으면 첫째가 그 자리에 선다. 빈자리는 채우지 않으므로 결과가 `limit`보다 적을 수 있지만, 그 까닭으로 `limit:` 경고를 붙이지는 않는다. 쓰기가 없어도
  검색 행의 공간과 노드의 공간이 다르면 노드의 공간을 따른다. 노드를 읽지 못하거나 공간을 알 수 없으면 찾은 대로 둔다. 시각을 정한 질의와 판본의 결과는
  거르지 않는다. 읽는 수를 늘리지 않으려고, 낱말 검색이나 그래프가 찾은 구성원은 대표 자리에 설 때만 노드를 읽는다. 한계: 그런 구성원의 글과 그래프 이웃의
  `graph_context`는 찾을 때의 것이다. 노드를 읽은 뒤에 끝난 쓰기는 보지 않는다(재정렬 서버에 보내거나 조문을 찾는 질의는 그 앞에서 읽기도 한다). 대표만 빠지고 구성원이 없으면
  다른 판(#1152)의 id도 함께 빠진다. 셋 모두 쓰기와 겹칠 때 생기고 다시 물으면 맞는다.
- 벡터 행이 노드의 색인용 글인지는 글이 아니라 메타데이터의 키로 가른다(`is_node_document`). 포크는 옛 id가 든 글을 그대로 복사하고,
  원문도 자기 id로 시작할 수 있기 때문이다. 한계: 팩 파일의 청크가 `document_id` 없이 `metadata`에 자기 id와 같은 `node_id`만 가지면
  키가 노드와 같다. 이런 청크는 벡터만 찾았고 원문의 증명도 읽지 못했을 때 노드로 보인다.
- 벡터만 찾은 노드는 질의한 팩 안에서 노드를 한 번 읽는다. 읽지 못하면 `text`를 비우고 `full_text_unavailable`을 붙인다.

읽기 응답에는 소유자의 id(`owner_id`, `user_id`)가 없다(`opencrab/pack/write_gate.py`의 `public_properties`). 질의 결과의
`metadata`, 노드와 엣지를 읽는 도구, `ontology_impact`, REST의 노드 목록, 영향 분석과 키워드 대체 결과가 이 규칙을 쓴다. 소유 여부는
`content_pack_list`의 `is_owner`로 안다. 저장된 값과 쓰기의 소유 확인은 그대로다. 최상위 속성만 뺀다. 두 이름은 서버의
예약어라서 팩 파일이 같은 이름으로 넣은 값도 나오지 않는다. 노드의 `degree`도 값이 0이면 내지 않는다(#1155,
[노드 목록](mcp-tool-catalog.md#노드-목록의-정렬-조건-계열-583-779)). 질의 결과의 `metadata`에서는 원문 청크가 가진 0도 내지 않는다. 다른 속성 안에 든 값은 호출자의 자료로 두고 그대로 낸다. REST `/api/ingest`가 만드는 원문 id에도 사용자 id를 넣지 않는다. 전에 만든 원문 id는 그대로다.

호출자가 팩을 정하지 않은 MCP 질의의 `pack_filter`는 팩 목록 대신 수를 낸다: `pack_ids: null`,
`pack_count`, `scope: "all_readable"`. REST와 CLI는 목록을 낸다. `auto_pack`이 팩을 고르면 세 입구 모두 앞의 모양으로 내고
`preferred_pack`에 그 팩을 적는다. 고른 팩은 거르는 조건이 아니기 때문이다(#1205).

### 항목 상한

결과 항목의 `text`, `metadata`, `graph_context`, `relations`에 든 문자열은 `QUERY_FIELD_CHAR_LIMIT`(글자 수)을 넘을 때만 `cap_query_item`이 앞부분만 싣는다. 접힌 결과의
`metadata.folded_duplicates.members`는 각각 결과 항목으로 처리한다.
`selected_packs[i]`의 문자열도 같은 상한을 받는다. 항목의 `truncation` 키는 문자열이 잘렸거나 노드를 읽지 못해 `text`를 비웠을 때만 붙는다. 원문과 노드의 글을 함께 실었다는 이유로는 붙지 않는다(#1068).

```json
{"limit_chars": 4000,
 "fields": [{"path": ["text"], "original_chars": 380000}],
 "source_locator": {"version": "1", "source_id": "...", "pack_id": "...", "source_digest": "..."},
 "full_text_tool": "ontology_get_source_range"}
```

- 출처(`metadata.provenance`)는 자르지 않는다(#1092). 잘린 주소는 아무것도 가리키지 않는다.
- 식별자 자리(`node_id`, `canonical`, `graph_context`의 `anchor_id`와
  `edge_endpoints`와 `edge`, `relations`의 `from_id`와 `to_id`, `selected_packs[i].pack_id`)와 객체 키는 자르지 않는다.
- `truncation`에는 `limit_chars`와 `fields`가 있다. 글을 자르면 아래 규칙에 따라 읽을 도구나 `full_text_unavailable`을 더한다.
- 여러 조각을 이은 글이 잘리면 일부만 보이거나 전혀 보이지 않는 조각 중 증명이 있는 것의 위치자를
  `source_locators`에 표시 순서대로 싣는다(#1363). 앞의 다섯 개까지 싣고 더 있으면 `more_source_locators: true`를 붙인다.
  목록이 있으면 `full_text_tool`은 `ontology_get_source_range`다. 각 항목을 그대로 `source_locator` 인자로 넘긴다.
  원문을 모두 보였으면 이어 붙였다는 이유로 잘림 표시를 하지 않는다.
- `full_text_tool: "ontology_get_node"`는 잘린 부분이 노드의 글이고 그 노드를 읽을 수 있을 때 붙는다(#1068). 항목의 `node_id`를 넘기면 지금 저장된 속성을 자르지 않고 돌려준다.
- `source_locator`와 `full_text_tool: "ontology_get_source_range"`는 다음 조건을 모두 만족할 때만 붙는다. `text`가 잘렸다. 현재 정확한 source row가 존재하고, 실제 row의 string `metadata.pack_id`가 읽기 범위와 질의 팩 범위에 있으며, backend-owned complete state의 digest와 본문이 일치한다. 자르기 전의 `text`가 그 source 본문 하나와 글자까지 같다.
- `full_text_unavailable`은 `text`가 잘렸거나 노드를 읽지 못한 항목에서 locator도 노드를 읽는 도구도 붙지 않았을 때만 붙는다.
- `opencrab/stores/_source_integrity.py`의 `validate_source_row_payload`가 병합 전의 글과 저장된 본문이 같은지 판정한다.
  표시할 글은 그 행들로 다시 만들고, 잘리는 위치는 줄바꿈을 포함해 센다.
- `ontology_get_source_range(source_locator, offset_bytes, length_bytes)`는 원문의 UTF-8 바이트 구간을 읽는다.
  `offset_bytes`는 0 이상인 정수이고 `length_bytes`는 양의 정수다. locator의 형식이 유효하고 digest가 현재 원문과 일치해야 한다.
  원문 행은 `validate_source_row_payload`를 통과해야 한다. 응답은 크기 예산을 지킨다.
- 시작은 `offset_bytes`, 구간에 포함하지 않는 끝은 `offset_bytes + length_bytes`다. 끝이 원문을 넘으면 원문 끝에서 자른다.
  시작이나 끝이 UTF-8 코드 포인트 중간에 있으면 그 위치를 해당 코드 포인트의 첫 바이트로 내린다(#1274).
  이어진 요청은 같은 위치에서 만나므로 글자가 겹치거나 빠지지 않는다. `opencrab versions verify`는 위치를 조정하지 않는다.
- 응답의 `offset_bytes`와 `length_bytes`는 실제 구간의 시작과 길이다. 시작을 내리면 요청보다 길어질 수 있다.
  `source_id`, `source_digest`, `total_bytes`와 `text`를 함께 준다. 남은 글이 있으면 `next_offset_bytes`에 다음 시작을 적는다.
  출처가 있으면 응답 예산 안에서 `provenance`로 준다.
- 오류의 `error`는 `invalid_source_locator`, `invalid_source_range`, `source_not_found`, `full_text_unavailable`,
  `stale_source_locator`, `response_too_large` 중 하나다. 맞춘 구간이 비거나 시작이 원문 끝 이상이면 `invalid_source_range`다.
  이때 `message`와 `total_bytes`를 주고, 원문이 비지 않았으면 가까운 구간의 `offset_bytes`와 `length_bytes`도 준다(#1148).
- 응답에는 private 증거(`_query_provenance` 계열 키, `source_integrity`, `_source_classification`)가 어느 깊이에도 실리지 않는다. 모든 공개 cap(결과 항목, 접힌 member, `selected_packs`, REST keyword fallback)은 같은 재귀 sanitizer를 거친다.
- `text`의 `original_chars`는 자르기 전 글의 길이다. 여러 조각을 이은 글이면 이은 전체의 길이다.
- `ontology_get_node(node_id)`는 노드와 id와 팩이 같은 원문 행이 `validate_source_row_payload`를 통과하면 `source`에 글의 앞 4000자, 전체 글자 수, `source_locator`를 싣는다(#1296). 원문은 그 노드의 팩 하나만 범위로 읽는다. 노드가 없으면 읽을 수 있는 팩 전체로 읽고, 온전한 원문이 있으면 `found: false`에 `source`를 더한다(#1312). 노드가 읽을 수 없는 팩에 있을 때와 어디에도 없을 때의 답이 같다. 개정본의 본문도 id가 같은 원문이라 같은 규칙이다. 빈 원문은 싣지 않고, 노드의 속성에 같은 글이 있으면 글을 빼고 글자 수와 locator만 싣는다. 노드의 속성은 자르지 않는다. 이 도구는 locator를 받지 않는다. 구간은 `ontology_get_source_range`가 읽는다.
- REST `/api/query` 응답도 같은 조건에서 `source_locator`와 `full_text_tool`을 싣는다(#568, #545). REST와 MCP의 질의 객체가 같은 문서 저장소를 연결하기 때문이다. REST에는 locator를 읽는 경로가 없다. 읽는 길은 MCP 도구 `ontology_get_source_range`뿐이고, 같은 원문 저장소에 접근할 수 있어야 하며 호출 주체가 해당 팩의 읽기 권한을 가져야 한다. 설계: `docs/issue-568-rest-doc-store.md`.

### 응답 예산

응답 길이가 `QUERY_RESPONSE_CHAR_BUDGET`을 넘으면 `results`의 뒤쪽 결과를 덜어 낸다.
원문 행에서 채운 값과 `metadata.parts`의 문자열도 항목 상한을 적용한 뒤 센다. 위치자 목록은 온전히 센다.
접힌 구성원의 값과 위치자도 예산에 든다.
길이의 단위는 표면마다 실제 직렬화 형식을 따른다.

- MCP는 도구 결과 문자열이 outer JSON string에서 차지하는 UTF-8 바이트 길이
  (`result_caps._wire_length`)를 쓴다. JSON-RPC frame, request ID와 batch frame은
  이 단위에 들지 않는다.
- REST는 `/api/query`의 기본 FastAPI/Pydantic 직렬화 경로와 같은 response-field 직렬화를 쓴다. FastAPI가 `dump_json` capability를 제공하면 그 byte 결과를 쓰고, 제공하지 않으면 route의 기본 response class body bytes를 쓴다.
- CLI `--json-envelope`은 들여쓴 UTF-8 JSON과 마지막 줄바꿈을 쓴다.
- CLI `--json-output`은 기존 ASCII escape JSON list와 마지막 줄바꿈을 쓴다.

| 조건 | 응답 |
| --- | --- |
| 길이가 예산 이하 | 변경 없음. 새 필드 없음 |
| 예산 초과, 결과를 하나 이상 담을 수 있음 | 앞쪽 결과를 가장 많이 담은 응답. `total`은 담은 결과 수, `results_truncated`는 `true`, `omitted_results`는 덜어 낸 결과 수 |
| 예산 초과, 결과 한 건도 담을 수 없음(결과 0건이거나 `results` 밖 필드만으로 초과하는 경우 포함) | `{"error": "response_too_large", "message": ...}` (고정 문구) |

`total`의 의미는 반환한 결과 수로 유지한다. 덜어 낸 결과는 응답에 싣지 않는다.
접힌 구성원은 대표 결과와 함께 덜어 낸다. 결과가 덜어졌으면 `next_offset`은
다음 결과의 시작 위치를 담는다. 호출자는 최초 호출과 같은 `limit` 및 동일한 질의
입력으로 이 값을 `offset`에 넣어 재개한다. `offset:limit` 페이지를 합치면 데이터,
읽기 범위, 선택 팩, 순위 구현이 바뀌지 않은 조건에서 최초 결과 창과 같은 순서가
된다. 이 계약은 snapshot 일관성을 제공하지 않는다.

REST의 `keyword_fallback`은 기존처럼 primary 결과가 없을 때 caller의 전체 readable
scope에서 검색한다. 그래프를 쓸 수 없거나 대체 조회가 실패하면 HTTP 200으로 답한다.
`keyword_fallback`은 비고 `warnings`와 `spaces_filter_warnings`에 같은 경고 한 줄이 붙는다.
fallback 문자열은 상한을 적용하되 node 식별자(`id`, `node_id`,
`pack_id`, `space`)와 label은 유지한다. fallback만으로 예산을 넘으면 재개 정보 없이
고정 오류를 반환한다.

CLI `--json-output`은 기존 list 형식을 예산 안에서 유지한다. list가 예산을 넘으면
고정 오류를 반환한다. 이어받기가 필요한 CLI 호출자는 `--json-envelope`를 사용한다.

### 알려진 한계

- 두 상수는 모듈 상수이고 설정으로 열지 않는다. 대상 클라이언트의 수용 한도는
  측정하지 못했다.
- 표면별 serializer가 바뀌면 byte budget 측정도 그 serializer에 맞춰 바뀌어야 한다.
- `next_offset` pagination은 같은 query input과 fixed `limit`으로 만든 static
  result window에만 적용한다. 데이터, readable scope, selected packs, 또는 ranking이
  바뀐 요청 사이에는 snapshot consistency를 보장하지 않는다.

### 재현 명령

```bash
.venv/bin/pytest tests/test_query_result_caps.py -q
```

## 12. 기존 읽기의 판본 행 제외 (#841)

판본 쓰기(#839)는 개정본 노드(`vrev:`)와 개정본의 내용 엣지를 일반
`graph_nodes`, `graph_edges` 행으로 쓴다. 시간 조건이 없는 기존 읽기는 이 행을
내지 않는다(#809 설계 10.1절). 시간 조건으로 판본을 고르는 읽기는 판본 읽기
도구(#840)의 몫이다.

- 판정은 id 접두사 `vrev:` 하나다. SQL 조건은
  `opencrab/versions/schema.py`의 `not_content_sql`이고, SQLite와 PostgreSQL에서
  같은 바이트 비교다. 판본 표를 조인하지 않으므로 판본 행이 없는 저장소의 열거
  결과는 바뀌지 않고, 열거 질의에 조인 비용이 더해지지 않는다. #821 색인 전용
  개수는 개정본 행의 색인 범위를 빼므로 그 비용이 개정본 수에 비례한다.
- 개정본을 빼는 읽기: 노드 목록과 개수(`export_nodes_scoped`,
  `count_exported_nodes_scoped`), 엣지 목록과 개수(`export_edges_scoped`,
  `count_exported_edges_scoped`), 이웃 확장(`find_neighbors`), 관계 조회
  (`find_by_relations_scoped`, `find_by_relations`), 경로(`find_path`). 조건은 범위
  조건과 같은 자리, 곧 `LIMIT`과 개수 세기 앞이다. 엣지는 끝점 하나라도 개정본이면
  빠진다. 개정본 앵커는 빈 결과다. 범위 목록을 쓰는 팩 내보내기와 REST 그래프
  보기도 개정본을 내지 않는다.
- 논리 대상 노드와 사건 대상(`evt:`)은 지금처럼 나온다.
- 잔여 진단(#407)의 그래프 축은 `include_revisions=True`로 팩의 모든 행을 센다.
- `list_packs`의 `node_count`는 팩 크기이므로 모든 행을 센다.
- 키워드 검색 `search_nodes`의 시간 조건은 13절이다.
- 그래프 저장소 함수의 분류 목록은 `tests/test_graph_read_inventory.py`가 소스에서
  수집해 대조한다. 수집 대상은 `graph_nodes`나 `graph_edges`를 `SELECT`하는
  함수와 그 함수를 `self`, `cls`, `super()`로 부르는 함수다. 쓰기 함수도 수집되며
  이름으로 `write`에 분류한다. 분류 없는 새 함수가 생기면 시험이 실패한다. 다른
  모듈의 함수를 거쳐 부르는 읽기는 수집하지 않는다.

### 직접 읽기의 판본 필드

`ontology_get_node`는 id를 직접 받으므로 개정본도 찾는다. 대신 판본 필드를 더해
호출자가 그 행이 판본의 일부임을 알게 한다(#809 설계 10.2절). 개정본의 조각(`개정본 id#번호`)은
노드가 없는 원문이라 판본 필드 없이 `source`만 온다(#1312). 판본은 `#` 앞의 id로 읽는다.

- 개정본 id는 `version_ref`를 더한다. 판본 식별 키(`version_id`, `logical_id`,
  `jurisdiction`, `source_key`, `parallel_key`, `version_key`), `epoch`,
  `known_seq`(지금 기록 경계 `B`), `state`, `current_use`, `closed_by`다.
- `state`는 이 개정본을 가리킨 기록 상태 가운데 `recorded_from_seq <= B`인 가장
  최근 상태 하나다. 모양은 `ontology_versions` 항목의 `state`와 같다. 그런 상태가
  없으면 `null`이다. 나머지 상태는 `ontology_versions`의 `history`로 읽는다.
- 그 상태가 `B`에 열려 있으면 `current_use`가 `true`다. 내용 정정이나 철회로
  닫혔으면 `false`이고 `closed_by`가 `correction` 또는 `retraction`이다. 되돌린
  내용이 같은 개정본을 다시 쓰면 최근 상태가 열려 있으므로 `true`다.
- 논리 대상 id는 `version_axis`(`valid` 또는 `event`)를 더한다.
- 두 필드는 판본 행이 있을 때만 생긴다. 판본 표가 없거나 판본 읽기를 할 수 없는
  배치이면 응답은 지금과 같다. 범위 밖 id는 지금처럼 `found: false`다. 이때도 읽을 수 있는 원문이 있으면 `source`가 온다(#1312).
- 판본 읽기를 할 수 있는 배치에서는 노드 본문, 범위 확인, 판본 필드를 판본 읽기
  트랜잭션 하나에서 읽는다. 본문 질의와 해석은 `get_node_by_id_scoped`와 같다
  (`scoped_node_query`, `scoped_node_props`). 그래서 호출 중에 팩 삭제가 끝나도
  응답은 삭제 전 상태나 삭제 뒤 상태 하나다. 판본 읽기를 할 수 없는 배치는 기존
  조회로 노드를 읽는다. 원문(`source`, #1296)은 그 뒤에 따로 읽고, 다 읽은 뒤 읽기 범위를
  다시 확인한다([17절](#17-질의-도중-읽기-범위가-줄어드는-경우-826)).
- 비용: 호출마다 읽기 전용 연결을 새로 열고 판본 스키마를 검사한다. 단일 SQLite에서
  판본 표가 없으면 검사가 빨리 끝난다. 스키마 검사는 DDL 토큰화 결과를 기억한다.
  재현은 아래 명령의 `node_snapshot` 반복 호출로 잰다.
- 판본 읽기의 다른 오류(작업 단위 안 호출, 파일 교체 감지 등)는 `get_node` 오류로
  올린다. 판본 필드 없이 본문만 내지 않는다.

### 재현 명령

```bash
.venv/bin/pytest tests/test_graph_read_inventory.py tests/test_versions_read_exclusion.py \
  tests/test_versions_read_exclusion_dialects.py tests/test_versions_get_node_fields.py -q
```

## 13. 혼합 검색의 시점 판본 (#842)

판본 쓰기(#839)가 쓴 개정본 행(`vrev:`)은 일반 검색 색인에도 들어간다. 혼합 검색
(`ontology_query`, REST `/api/query`, CLI `query`)은 호출 하나의 시간 좌표에서 수용된
개정본만 근거로 낸다. 계약은 `docs/issue-810-versioned-search.md`(HS1)다. 구현은
`opencrab/versions/search.py`다.

- 입구: 세 입구가 같은 인자 다섯(`valid_at`, `known_at`, `known_seq`, `epoch`,
  `valid_window`)을 받아 같은 `normalize_args`와 `resolve`를 부른다. REST는 요청 본문 필드,
  CLI는 `--valid-at`, `--known-at`, `--known-seq`, `--epoch`, `--valid-window`다(시간 인자는
  #868). 그래서 같은 좌표에서 같은 판본을 고르고 오류 이름도 같다.
- 판본 저장소: 판본 스키마 상태가 `installed`인 단일 SQLite 파일, 또는 판본을 설치했고
  네 저장소가 한 PostgreSQL 스키마인 배치다(#882). PostgreSQL 배치는 판본 쓰기와 같은
  배치 판정(`pg_write.layout_error`)을 통과해야 한다. 등록부와 벡터 표가 그래프 스키마에서
  보이고, 설치가 완전하고, 벡터 표의 보호 트리거가 기대와 같아야 한다. 그 밖의 배치는
  레그에 조건을 주지 않는다. 응답은 지금과 같고, 시간 인자와 재현 인자는
  `version_read_unavailable`이다. 판본 표가 없는 파일은 `sqlite_master` 한 건 조회로 끝난다.
- 판본 행 거부: 판본 저장소가 아닌데 저장소들이 쓰는 곳에 판본 행이 있으면 시간 인자가
  없어도 `version_read_unavailable`이다. 조건 없는 검색으로 돌아가면 만료와 미래 판본이
  나오기 때문이다. PostgreSQL은 저장소들이 쓰는 스키마를 본다(#882). SQLite는 단일 파일의
  설치가 `installed`가 아닐 때 그 파일을, 네 저장소가 한 공유 파일로 묶이지 않을 때 저장소들이
  쓰는 공유 파일을 본다(#893). 판본 행이 없으면 판본 저장소가 아니다(H-T11).
- 좌표 해석: 입구가 팩 선택과 레그 전에 읽기 트랜잭션 하나에서 한 번 해석한다
  (`resolve`). 결과는 기록선 `epoch`, 순번 경계 `B`, 시간대별 유효 구간, 범위의 판본
  존재 표식이다. 표식이 거짓이면 레그 조건은 접두사 조건(`vrev:` 행 제외)뿐이다. 벡터
  레그는 이때 판본 없는 호출과 같은 KNN 크기와 같은 읽기를 쓴다. 해석 뒤 생긴 개정본 행은
  잘림 검사와 정확 대체가 빼고 채운다.
- 수용 조건: 판정 모듈(`judge`)의 SQL 형태를 바인드 없는 리터럴 조각으로 바꿔 각 레그의
  `WHERE`, 곧 상위 `k` 앞에 넣는다. 그래서 만료와 미래 판본이 질의에 더 가까워도 현재
  판본을 잃지 않는다. 점수 통계는 수용 여부와 무관하다.
  - 벡터(SQLite): 잘린 KNN의 행 판정, 정확 대체(#739)와 ANN 범위 후보의 수용 원문 집합.
    판정은 레그 스냅숏 안에서 끝낸다. 재시도 경로도 같은 판정을 받는다. 판본 KNN 크기
    배수(M3)는 팩별 정확 경로에만 쓴다. 팩 수가 상한을 넘는 경로는 판본 없는 호출과 같은
    KNN 크기와 ANN 후보 예산을 쓴다. ANN 1단계가 놓친 행은 되찾지 못하는 근사(#705)는
    그대로다.
  - 벡터(PostgreSQL, #882): 두 후보를 한 읽기 스냅숏에서 만들어 거리로 합친다. 일반 행은
    HNSW 질의이고 pgvector 0.8 이상이면 반복 색인 탐색을 켠다. 결과가 `n`개보다 적으면 같은
    조건의 정확 순위로 바꾼다. 개정본은 수용 원문 집합으로 제한한 정확 순위다. 벡터 표는
    그래프 스키마로 한정한다.
  - 노드 BM25(DB 색인): 앞의 k개를 자르기 전의 조건. 메모리 경로는 개정본 적중을
    자르기 전에 빼고, 범위에 판본이 있으면 레그 저하 경고를 하나 더한다. PostgreSQL 문서
    저장소에는 DB 노드 색인이 없으므로 늘 메모리 경로다.
  - 원문 FTS와 노드 키워드 검색(REST 대체 검색)도 같은 조건을 쓴다.
- space: 개정본 행의 space는 개정본 노드의 `space_id`다. 원문 메타데이터의 `space`가 아니다.
- 그래프: 개정본 앵커는 내용 엣지를 한 단계 확장한다. 고정 참조 도착은 수용 조건을
  통과한 개정본만 결과다. 논리 대상 도착의 관할별 해석은 결합과 접기 뒤 결과의
  `arrivals`에 붙는다. `auto_pack`이 두 번 찾으면 두 검색의 해석을 합친다. 전체 검색의 것이 먼저이고 같은 해석은 한 번만 있다(#1249). 일반 앵커의 확장은 지금처럼 개정본에 닿지 않는다.
- 병합 키: 개정본 원문은 개정본 id다. 메타데이터 `node_id`가 `vrev:`나 `ver:`로 시작하는
  일반 행은 행 id다. 서로 다른 판본의 본문은 한 결과로 합쳐지지 않는다.
- 응답: 개정본 결과와 접힌 구성원마다 `version` 블록을 더한다. 응답 `as_of`는 인자를
  주었거나 표식이 참이거나 `next_offset`이 있을 때 생기고, 응답 예산에서 결과보다 먼저
  자리를 잡는다.
- 다음 창: `as_of`의 `known_seq`, `epoch`, `valid_window`로 부르면 첫 창과 같은 판본
  선택이다. 첫 창의 `valid_at`, `known_at`을 함께 남기면 `conflicting_coordinates`다.
- 기록선: 레그 스냅숏의 `epoch`가 해석 값과 다르면 호출 전체가 `epoch_mismatch`다.
- 캐시: 질의 경로의 프로세스 수명 상태는 `tests/test_versioned_search_compat.py`의 목록에
  "시간과 무관"한 이유와 함께 분류한다. 분류 없는 새 상태가 생기면 시험이 실패한다.

### 재현 명령

```bash
.venv/bin/pytest tests/test_versioned_search_legs.py tests/test_versioned_search_response.py \
  tests/test_versioned_search_window.py tests/test_versioned_search_graph.py \
  tests/test_versioned_search_compat.py tests/test_versioned_search_sqlite_incomplete.py \
  tests/test_versions_read_judge_sql.py -q

# PostgreSQL 배치(H-T15). OPENCRAB_PG_TEST_URL이 있을 때 돈다
.venv/bin/pytest tests/test_versioned_search_pg.py tests/test_versions_write_pg.py \
  tests/test_versions_fork_pg.py -q
```

## 14. 판본 저장 구조와 켜짐 판정 (#839~#882)

판본은 기본이 꺼진 선택 배치다(패키지 1.4.0). 판본 표가 없는 저장소의 동작은 판본 계열 전과 같다. 설계는 [#807 모델](./issue-807-version-storage-model.md), [#808 쓰기 계약](./issue-808-write-contract.md), [#809 읽기](./issue-809-point-in-time-query.md), [#810 검색](./issue-810-versioned-search.md), [#811 이관](./issue-811-time-migration.md)이 정본이다. 운영 절차는 [마이그레이션 11절과 12절](./migrations.md#11-판본-쓰기-켜기), 백업과 복원은 live-backup의 [단일 SQLite 모드](./live-backup.md#단일-sqlite-모드671)와 [PostgreSQL 판본 저장소](./live-backup.md#postgresql-판본-저장소) 절에 있다.

### 지원 배치

| 배치 | 판본 | 설치 명령 |
| --- | --- | --- |
| 단일 SQLite(`SINGLE_SQLITE_FILE`, 인가 root) | 지원 | `opencrab versions install --apply` |
| `STORAGE_MODE=pg` + pgvector, 네 저장소가 한 DB의 `public` 스키마 | 지원 | `opencrab versions install --apply` |
| 다섯 파일 SQLite, 섞인 배치 | 미지원 | 설치는 `unsupported_backend`로 거부, 판본 쓰기는 `version_write_unavailable` |

### 판본 표

두 백엔드는 같은 논리 표를 쓴다. 표 정의의 정본은 `opencrab/versions/schema.py`(SQLite)와 `opencrab/versions/pg_schema.py`(PostgreSQL)다.

- 기록선: `record_tx`(전역 기록 순번, 순번 0 행이 설치 표지)와 `record_clock`(한 행, `epoch`, `last_seq`).
- 판본 데이터: `logical_targets`, `result_units`, `versions`, `content_revisions`, `content_sources`, `version_states`, `state_evidence`.
- 적재 기록: `version_loader_builds`(by-pack 적재기의 팩별 빌드). 판본 데이터가 아니므로 없어도 `installed`다. 이 표가 없으면 일반 판본 기록은 되지만 by-pack 적재는 `version_write_unavailable`로 거부한다. 설치를 다시 실행하면 더한다.
- 등록부 열: `packs.member_gen`(팩 세대). 판본 행을 옮기는 팩 이동(#843, 단일 SQLite)이 원 팩과 도착 팩에서 1 올린다. 적재, 정정, 철회, 삭제는 올리지 않는다. 이 열이 없는 옛 설치는 `installed`여도 판본 행을 옮기는 이동을 `version_move_unsupported`로 거부한다. 설치를 다시 실행하면 열을 더한다. 삭제 뒤 재생성은 `packs.incarnation`이 가른다. 단일 SQLite는 이 열이 단일 파일 배치에 이미 있다. PostgreSQL은 설치가 `packs.incarnation`과 `pack_incarnation_seq`를 더한다.
- PostgreSQL 전용: 팩 삭제의 판본 표식 표 `pack_version_delete_marks`.
- 보호 트리거: 판본 표와 판본이 소유한 구성 행이 있는 표(그래프, 문서)에 건다. PostgreSQL은 판본 보호를 설치한 벡터 컬렉션에도 건다. 트리거 목록의 정본은 위 두 파일이다.

개정본 노드(`vrev:`)와 개정본 내용 엣지는 일반 `graph_nodes`, `graph_edges` 행이다. 시간 조건 없는 목록과 검색 읽기는 이 행을 내지 않는다. 개정본 id로 직접 조회하면 `ontology_get_node`가 그 개정본을 낸다([12절](#12-기존-읽기의-판본-행-제외-841)).

### 켜짐 판정

설치 상태는 `schema_state`가 정한다. 판본 객체가 하나도 없으면 `absent`다. 전부 기대 정의와 같고 `record_clock` 한 행과 `record_tx` 순번 0 행이 있으면 `installed`다. 그 밖은 `partial`이다. 두 백엔드가 같다. `opencrab versions install`의 계획과 `opencrab versions verify`가 이 값을 낸다.

경로마다 판정이 다르다.

| 경로 | 단일 SQLite | PostgreSQL |
| --- | --- | --- |
| 판본 쓰기(MCP, REST, CLI, 적재기) | 인가 root 결속과 `installed`. 적재기는 `version_loader_builds`도 요구 | 네 저장소가 한 엔진과 스키마이고 배치 검사(`pg_write.layout_error`: 가시성, 설치, 벡터 컬럼과 보호)를 통과 |
| 혼합 검색(`ontology_query`, `/api/query`, `opencrab query`) | 네 저장소가 한 공유 파일이고 `installed`이면 시점 판정. 그 밖에는 저장소들이 쓰는 공유 파일에 판본 행이 있으면 `version_read_unavailable`, 없으면 기존 검색(#893) | 쓰기와 같은 배치 검사를 통과하면 시점 판정. 통과하지 못하고 저장소들이 쓰는 스키마에 판본 행이 있으면 `version_read_unavailable`. 판본 행이 없으면 기존 검색 |
| 판본 읽기 도구(`ontology_versions`, `ontology_get_node`의 판본 필드) | `read_tx`의 가용성 검사: `installed` | `read_tx`의 가용성 검사: 판본 표, 등록부, `record_clock` 한 행, `record_tx` 순번 0 행 |
| 판본 팩 fork | 판본 표가 있으면 판본마다 현재 상태를 복사 | 판본 표가 있으면 쓰기와 같은 배치 검사. 통과하지 못하면 `version_fork_unsupported` |
| 판본 행을 옮기는 팩 이동 | `installed`와 `packs.member_gen`. 열이 없으면 `version_move_unsupported` | 해당 없음(팩 이동은 단일 SQLite 전용, 그 밖은 `single_sqlite_required`) |

혼합 검색은 시간 인자가 있는데 판본 저장소가 아니면 `version_read_unavailable`로 거부한다. 판본 행과 시간 인자가 모두 없으면 근거 선택은 기존 검색과 같다. 설치한 저장소에서 다음 창이 있는 응답에 붙는 `as_of` 블록은 [13절](#13-혼합-검색의-시점-판본-842)을 따른다.

### 이관 스위치

기존 일반 행을 판본으로 바꾸는 이관은 단일 SQLite 전용이다. `opencrab versions plan`이 읽기 전용 계획을 내고, 승인한 계획과 같은 입력에만 `opencrab versions migrate --apply`가 논리 대상별로 전환한다. 대상 하나의 전환은 한 트랜잭션이다. 중단 뒤에는 `--restart`로 확정한 대상만 건너뛴다. PostgreSQL에서 `versions migrate`는 `unsupported_backend`로 끝난다. 다만 그보다 먼저 환경변수 `LOCAL_DATA_DIR` 검사가 있어서, 이 값이 실재하는 디렉터리가 아니면 `version_write_unavailable`로 끝난다([마이그레이션 3절](./migrations.md#3-이관-절차-색인)). 절차는 [마이그레이션 11절의 판본 이관](./migrations.md#판본-이관)에 있다.

### 백업 경계

복원한 판본 저장소는 기록선 `epoch`를 새 값으로 바꾼다. 그래서 복원 전에 받은 시점 경계와 커서는 `epoch_mismatch`, `cursor_stale`로 거부된다. 단일 SQLite는 `single_restore`가 게시 전에 바꾸고, PostgreSQL은 운영자가 `rotate-epoch --apply`를 실행한다. 판본 내용의 같음은 백업 시점과 복원 뒤 `versions verify`의 `digest`로 대조한다.

## 15. REST 쓰기의 상태 코드 (#927, #948, #952)

`POST /api/nodes`, `PATCH /api/nodes`, `POST /api/edges`, `PATCH /api/edges`는 그래프가 확인한 쓰기를 200으로 알리고 사용량으로
기록한다. 바뀐 값이 없을 때 사용량을 기록하지 않는 경로는 `PATCH /api/edges`뿐이다.
필수 저장소는 그래프 하나다(#163). 선택 저장소만 실패하고 그래프에 남은 쓰기는 200이며
`stores`가 그 상태를 알린다. `stores.sql`의 값은 `skipped (registry not written)` 하나다(#635). 단일 SQLite 파일에서는 노드의 docs, vector
실패가 그래프 쓰기까지 되돌리므로 실패다. 노드 속성 변경은 감사 행만 실패해도 되돌린다.
다른 쓰기는 SQLite가 트랜잭션 전체를 되돌린 감사 실패에만 이 규칙을 적용한다(#822).
다섯 파일 배치와 PostgreSQL의 REST는 저장소마다 커밋하므로 이 되돌림이 없다. MCP 도구의 판정과
같다(`docs/mcp-protocol-compat.md`, #925).

### 노드와 엣지

| `stores.graph` | 상태 코드 | 호출자가 할 일 |
|---|---|---|
| `ok`, `ok (...)` | 200 | 없음 |
| `no match`, `no match (missing node: ...)` | 409 | 끝점 노드가 있는지, 형이 저장 상태와 맞는지 보고 고친 뒤 다시 보낸다 |
| `unavailable`, `unavailable (...)` | 503 | 그래프 상태를 확인한 뒤 다시 보낸다 |
| `error: ...`와 그 밖의 값 | 500 | 저장 여부를 확인하거나 같은 요청을 다시 보낸다 |

`PATCH /api/nodes`의 권한, 경합, 입력과 저장소별 오류는 [노드의 속성 변경](mcp-tool-catalog.md#노드의-속성-변경-1200)에 있다.

`PATCH /api/edges`는 엣지나 끝점이 없거나 읽을 수 없으면 404다.
처음부터 끝점이 다른 팩에 속하거나 두 공간과 관계의 조합이 문법에 없으면 바뀔 값이 없어도 422다.
읽은 뒤 엣지가 바뀌거나 사라지면 409다. 끝점의 팩이 바뀌거나 끝점이 사라져도 409다.

### 원문

`POST /api/ingest`는 원문을 가진 저장소가 있을 때만 200으로 알리고 감사 기록과 사용량을 남긴다.
문서 저장소가 원문을 확인했거나(`stores.documents`가 `ok`), 문서 저장소가 없는 배치에서 벡터
저장소가 확인했으면(`stores.vector`가 `ok`) 저장된 것이다. CLI `opencrab ingest`도 같은 함수
(`source_write_confirmed`)로 판정한다.

| 결과 | 상태 코드 | 호출자가 할 일 |
|---|---|---|
| 원문이 저장됨. 긴 id의 그래프 건너뜀과 벡터만의 실패(다섯 파일 배치) 포함 | 200 | `stores`에서 빠진 단계를 확인한다 |
| 그래프가 모든 쓰기를 거부함, 또는 `graph`나 `documents`가 `unavailable`이고 다른 저장소 오류가 없음 | 503 | 저장소 상태를 확인한 뒤 다시 보낸다 |
| 그 밖의 실패. 임베딩 실패로 되돌린 쓰기 포함 | 500 | 원인을 확인하고 같은 `source_id`로 다시 보낸다 |

- 다섯 파일 배치와 PostgreSQL의 REST에서는 실패한 원문의 그래프 노드가 남을 수 있다. `stores`가 남은
  자리를 알린다. 같은 `source_id`로 다시 보내면 나머지가 채워진다. `source_id`를 생략하면 요청마다 새
  id가 생기므로 채워지지 않는다.
- `metadata`에 JSON으로 저장할 수 없는 값(`NaN`, `Infinity`)이 있으면 422다. 첫 저장 전에 거부하므로 어느
  저장소의 행도 바뀌지 않는다.
- 원문을 받을 그래프, 문서, 벡터 저장소 중 하나라도 PostgreSQL이면 `text`와 `metadata`의 키와 값에 있는
  NUL(U+0000)을 임베딩과 첫 쓰기 전에 거부한다. 제목도 검사한다. 노드를 만들거나 고칠 때는 같은 세 저장소를
  기준으로 `properties` 전체를 검사한다. 엣지 속성은 그래프만 본다. REST는 422로 답한다.
  벡터만 PostgreSQL이어도 같다. 포크에서 벡터를 쓰지 않고 원문만 복사할 때는 벡터 저장소를 보지 않는다.
  SQLite만 쓰면 NUL을 저장한다.
- PostgreSQL에 쓸 개정본에 NUL이 있으면 `/api/versions`는 400과 `invalid_request`로 답한다.
  오류는 `content.body`, `content.chunks`, `content.properties`, `target.properties` 중 잘못된 인자를 알린다.
- PostgreSQL 그래프는 속성의 수를 JSONB가 돌려주는 표기로 쓴다. 절댓값이 `1e16` 이상인 실수는 JSON의
  십진 표기에서 구한 정수로, `-0.0`은 `0.0`으로 쓴다. 개정본의 본문과 내용 지문에도 같은 규칙을 쓴다.
  SQLite의 지문과 저장된 행은 바꾸지 않는다.

### 노드, 엣지, 원문에 공통인 거부

| 원인 | 상태 코드 | 호출자가 할 일 |
|---|---|---|
| 팩이 삭제 대기이거나 쓰는 동안 새 세대로 바뀜(단일 SQLite) | 409 | 팩을 다시 읽는다. 삭제가 끝나기 전에는 다시 보내도 실패한다 |
| 이미 있는 행의 소유자를 읽을 수 없음(손상된 행, 읽기 실패) | 503 | 저장소를 확인한다. 요청은 고칠 것이 없다 |
| 다른 팩이 소유한 id | 422 | 다른 id를 쓴다 |
| `write.lock`을 얻지 못해 시작하지 못함(#1054) | 503과 `Retry-After` | 그 시간 뒤에 같은 요청을 다시 보낸다 |

`POST /api/packs/{pack_id}/visibility`도 삭제 대기인 팩이면 같은 409다(#1009). 등록부의 행은 바뀌지 않는다.
성공하면 이 요청이 저장한 공개 범위를 돌려준다. 답을 보내기 전에 다른 요청이 다시 바꿔도 같다. MCP의 `pack_publish`도 같다.

시작하지 못한 쓰기는 요청한 내용을 하나도 저장하지 않았다. 팩을 지정하지 않은 첫 쓰기는 기본 팩 행을 먼저 만들 수
있고, 다시 보내면 그 팩을 쓴다. `POST /api/versions`와 단일 SQLite의 팩 공개 범위 변경도 같은 503이다. 잠금을 얻은
뒤의 시한 초과는 저장한 뒤일 수 있으므로 503이 아니라 500이다. 다른 이름 있는 잠금을 쥔 채 기다린 작업도 같다.

단일 SQLite의 노드 쓰기는 팩의 상태를 보기 전에 임베딩한다. 삭제 대기와 임베딩 실패가 겹치면 409가 아니라
500이다. 두 경우 모두 저장하지 않는다.

### 공통 규칙

- 거부 원인은 영수증의 `refused`(`pack_changed`, `graph_unavailable`)와 예외 형(`PackStateChangedError`,
  `IdentityUnverifiableError`)으로 가른다. 영수증이 나오기 전의 거부는 `stores`가 빈 객체다.
- 실패 본문은 `{"detail": {"error": <고정 문구>, "stores": <저장소 상태>}}`다. 예외 문장은 싣지 않는다.
- 빌더가 영수증 없이 예외로 끝나도 본문 모양은 같다. 그래프가 쓰기를 거부한 예외
  (`GraphSchemaMigrationRequired`, `GraphWriteUnavailable`)는 503, 그 밖은 500이다. 원인은 운영 기록에 있다.
- 500은 저장되지 않았다는 뜻이 아니라 확인되지 않았다는 뜻이다. 커밋 뒤에 예외가 나면 행이 남을 수
  있다(#495). 같은 내용으로 다시 보내면 같은 결과가 된다.
- 문법과 속성 오류, 이미 쓰인 id나 엣지에 다른 내용을 보낸 신원 충돌은 422다. 팩이 없으면 404, 남의
  팩이면 403이다. 이 응답의 `detail`은 문자열이다.

### 재현 명령

```bash
.venv/bin/pytest tests/test_issue927_rest_write_status.py tests/test_issue948_rest_source_write_status.py \
  tests/test_write_not_started.py -q
```

## 16. REST 요청 본문의 입력 오류 (#644, #678, #1010)

`/api/*`의 요청 모델은 모두 `apps/api/main.py`의 `ApiRequest`를 상속한다. 이 기반이 아래 규칙을 한
자리에서 정한다. 거부한 요청은 422이고 어느 저장소의 행도 바꾸지 않는다.

- 모델에 없는 필드가 있으면 거부한다. 오류 항목은 `type: extra_forbidden`이고 `loc`이 필드 이름을
  담는다. 예전에는 조용히 버렸으므로, 여분의 필드를 보내며 성공하던 호출은 그 필드를 빼야 한다.
- 해석한 본문의 키나 값에 고립 서러게이트(짝이 없는 UTF-16 서러게이트)가 있으면 거부한다. UTF-8로 쓸
  수 없는 값이고, 저장되면 그 행이 든 응답이 모두 실패한다. `metadata`와 `properties`의 중첩 값도 본다.
  짝이 맞는 서러게이트는 한 글자이므로 받는다. 같은 키가 두 번 오면 JSON 해석기가 마지막 값만
  남기므로, 버린 값은 보지 않는다.
- 필드 규칙을 먼저 적용한다. 필드 규칙의 오류는 `loc`이 그 필드를 가리킨다. 이름 자체에 고립
  서러게이트가 있는 필드는 그 글자를 `?`로 적는다. 필드 규칙이 보지 않는 자리의 서러게이트는 `loc`이
  `["body"]`이고 문장이 이유를 적는다.
- 객체와 목록을 합쳐 100단계보다 깊이 중첩한 본문은 거부한다. 가장 바깥 객체가 1단계다. MCP 도구의
  인자에도 같은 상한이 있다. 상한이 없으면 깊은 속성이 저장된 뒤 그 행이 든 응답을 만들지 못한다. 값은
  `opencrab/common/json_walk.py`의 `MAX_REQUEST_DEPTH`다. JSON 해석기가 읽지 못할 만큼 깊은 본문은 그 전에
  400으로 끝난다.
- 이 상한은 외부 요청에만 있다. 팩 적재기와 CLI가 쓴 더 깊은 행은 남을 수 있다. 저장된 속성을 돌려주는
  `GET /api/nodes`, `POST /api/query`, `POST /api/impact`는 pydantic의 한계에 가깝게 깊은 응답을 표준 JSON
  인코더로 만든다. 방금 저장한 속성을 돌려주는 `POST /api/nodes`도 같다. 내용과 형식은 같다.
- `POST /api/versions`의 본문은 모델이 아니라 묶음 객체다. 고립 서러게이트와 깊이 검사만 같은 함수로 하고,
  모르는 키는 묶음 검증이 거부한다.
- 모델 검증 오류의 응답 `detail`은 오류 목록이다. 항목에 `input`이 없다. FastAPI의 기본 응답은 보낸
  값을 `input`에 되돌려 쓰는데, 그 값에 인증 정보가 있을 수 있고, 고립 서러게이트나 유한하지 않은 수가
  있으면 응답을 만들지 못해 500이 된다.
- 토큰 검사가 본문 읽기보다 먼저다(#1285). `TokenFirstRoute`(`apps/api/main.py`)가 `require_auth`에 기대는
  경로에서 그 함수를 먼저 부르고, 경로의 `Depends(require_auth)`는 그 답을 쓴다. 그래서 토큰이 없거나 틀린
  요청은 본문이 무엇이든 401이고 서버는 본문을 읽지 않는다. 확인은 요청마다 한 번이므로, 본문을 보내는
  동안 폐기한 토큰은 다음 요청부터 거부된다.
- 본문은 32MiB까지다. `/mcp`도 같다. 값은 `opencrab/mcp/http_app.py`의 `MAX_BODY_BYTES`다. `Content-Length`가
  넘으면 읽기 전에, 길이를 알리지 않은 본문은 받은 바이트가 넘는 때에 413으로 끝난다.
- JSON 문법 오류는 422와 오류 목록이고, UTF-8이 아닌 본문은 400이며 `detail`이 문자열이다.
- 질의 매개변수를 받는 GET 경로는 `/api/manifest` 하나다. `space`나 `relation`에 문법에 없는 이름을 주면 422이고
  `detail`은 `error`(`unknown_grammar_name`), `detail`, `allowed`가 있는 객체다(#1089). 다른 GET 경로는 받지 않는다. 모르는
  매개변수는 무시한다.

```bash
.venv/bin/pytest tests/test_issue644_rest_request_input.py tests/test_issue1010_rest_refusals.py \
  tests/test_issue1285_auth_before_body.py -q
```

## 17. 질의 도중 읽기 범위가 줄어드는 경우 (#826)

질의는 호출자가 읽을 수 있는 팩의 집합을 한 번 구하고, 그 집합으로 팩을 고르고 레그를 차례로 돌린다. 그 사이에 팩이 비공개로 바뀌거나 삭제되면 앞서 구한 집합은 낡는다. MCP `ontology_query`, REST `/api/query`, CLI `query`와 영향 분석(`ontology_impact`, `ontology_lever_simulate`, REST `/api/impact`. #1072), 노드와 원문을 차례로 읽는 `ontology_get_node`(#1296)는 계산이 끝난 뒤 집합을 다시 구해 이 경우를 거른다. 코드는 `opencrab/services/settled_scope.py`의 `settle`이다.

노드와 엣지 목록도 같은 검사를 한다(#1316). MCP의 `ontology_list_nodes`, `ontology_list_edges`와 REST의 `GET /api/nodes`, `GET /api/edges`가 대상이다. 팩을 지정해도 전체 읽기 범위를 확인한다. 범위가 줄면 목록과 건수, 화면에 보이는 연결 수를 함께 다시 계산한다.

- 계산에 쓴 팩이 모두 남아 있으면 그 응답을 보낸다. 팩이 늘어난 것은 다시 계산할 이유가 아니다.
- 하나라도 빠졌으면 응답을 버리고 새 집합으로 처음부터 다시 계산한다. 후보, BM25 통계와 캐시 키, pending 경고, 앞세운 팩, 표준 식별자가 모두 새 집합만 쓴다. 요청 팩만이 아니라 읽기 범위 전체를 비교한다. 표준 식별자는 요청하지 않은 팩도 읽기 때문이다.
- 계산이 오류로 끝나도 같은 확인을 한다. 팩이 빠졌으면 그 오류를 버리고 다시 계산한다. `epoch_mismatch`도 같다. 새 계산은 좌표부터 다시 해석하므로 옛 기록선의 값과 섞이지 않는다.
- `MAX_COMPUTATIONS`번 계산하는 동안 매번 팩이 빠지면 `read_scope_changed` 오류를 낸다. REST는 상태 코드 503이다. 오류는 어느 팩이 빠졌는지 적지 않는다. 같은 질의를 다시 보내면 된다.
- 사용량 기록, 감사 로그, CLI 출력은 확정된 응답에 한 번만 남는다.

경쟁이 없는 질의가 더 하는 일은 팩 등록부 조회 한 번이다.

### 알려진 한계

- 마지막 확인 뒤에 비공개가 된 팩은 그 응답에 남는다.
- 계산하는 동안 비공개가 됐다가 다시 공개된 팩은 빠진 것으로 보이지 않는다. 그 사이에만 있던 행이 응답에 남을 수 있다.
- 다섯 파일 배치와 판본을 설치하지 않은 PostgreSQL의 팩 삭제는 내용만 지우고 등록부 행을 남긴다. 삭제 직전에 읽은 행이 그 응답에 남을 수 있다. 호출자가 읽을 수 있는 팩이므로 권한은 어기지 않는다.
- 다시 계산하면 노드 BM25의 검색 시 소진이 한 번 더 돈다. 남은 팩의 대기 키가 많으면 한 번만 계산한 질의보다 더 많은 행이 색인되어 결과에 들어올 수 있다. 첫 계산이 빠진 팩의 대기 키부터 소진했으면 그만큼 덜 색인된다. 어느 쪽이든 결과에는 남은 팩의 현재 행만 있고 pending 경고가 남은 양을 알린다.
- `OPENCRAB_BM25_DB_INDEX=0`의 메모리 색인은 팩이 삭제된 뒤에도 뒤에서 다시 만들 때까지 앞서 만든 창을 쓴다. 다시 계산한 질의도 그 창을 쓴다. 빠진 팩의 행은 나오지 않지만, 창에서 밀려난 남은 팩의 행은 새 색인이 나올 때까지 빠진다.
- 메모리 색인은 순위 밖의 이름 적중까지 공간과 노드 id로 묶어 한 문장으로 다시 읽는다(#1027). 지웠거나 지금 요청 범위 밖인 행은 뺀다. 소유 팩, 유형과 글은 현재 행을 쓴다. 점수와 순서, 낱말 통계는 색인을 다시 만들 때까지 옛 값이다. `list_nodes`만 있는 옛 저장소(#398)는 다시 읽을 길이 없어 색인의 행을 그대로 낸다.
- 질의 도중 같은 이름으로 삭제되고 다시 만들어진 팩은 빠진 것으로 보이지 않는다. 삭제 전에 읽은 행은 그 응답에 남을 수 있다.

### 재현 명령

```bash
.venv/bin/pytest tests/test_query_scope_withdrawal.py tests/test_issue1316_list_scope.py -q
```

## 18. REST 사용량 집계 (#960)

`GET /api/usage`, `POST /api/ingest` 응답의 `usage`와 무료 등급의 원문 수 제한은 문서 저장소에서 사용자의 행을
모두 센다. SQL이 사용자 조건으로 세므로 다른 사용자의 행 수와 무관하다.

| 값 | 세는 행 |
|---|---|
| `nodes` | `doc_nodes`에서 `properties.owner_id`가 사용자인 행 |
| `sources`, `vectors` | `doc_sources`에서 `metadata.user_id`가 사용자인 행 |
| `queries` | `audit_log`에서 `subject_id`가 사용자이고 `event_type`이 `query`인 행 |
| `recent_activity` | 같은 사용자의 감사 기록 가운데 최신 여덟 건. 팩 적재는 행마다가 아니라 적재 함수의 호출마다 `pack_load_start`와 `pack_load_end`를 남긴다([6-3절](pack-contract-layer.md)) |

- 소유자 값이 JSON 문자열로 저장된 행만 센다. 소유자가 없는 행(판본의 개정본 등)은 어느 사용자에게도
  속하지 않는다. 팩의 소유자로 추정하지 않는다.
- 저장소를 쓸 수 없거나 세지 못하면 값은 0이고 `status`가 이유를 알린다. 이때 무료 등급의 제한은 걸리지
  않는다.
- 사용자의 선택 색인(#1056)이 있으면 시간은 그 사용자의 행 수를 따른다. 없으면 표 전체를 읽고, SQLite의 원문
  행은 본문까지 지나가므로 시간이 전체 본문 크기에 비례한다. 무료 등급의 제한 확인은 `write.lock` 안에서 원문을
  세므로 그동안 다른 쓰기가 기다린다. 있는 저장소의 색인은 운영자가 만든다([절차](migrations.md#16-문서-저장소의-선택-색인)).
  임베딩하기 전에 잠금 밖에서도 한 번 세어, 제한을 넘은 요청은 임베딩하지 않는다(#331). 이 집계는 이벤트
  기록과 합치지 않고 남긴다(19절, #116).
- 최근 활동에서 시각이 같은 기록은 `event_id` 순서다. 상한에 걸린 행이 색인의 유무에 따라 달라지지 않는다.
- SQLite의 SQL은 저장소가 쓰지 않는 두 형태(같은 키가 두 번 있는 객체, 3.45 이상에서 JSON5)도 읽는다. 파일을
  밖에서 고친 행에만 생기고, 이 행도 센다. 팩 범위의 집계와 같다. 사용자의 노드와 원문 수는 3.42부터 3.44의
  JSON5와 3.45 이상의 JSONB BLOB도 센다. 색인만 읽으려고 JSON 검사 함수를 부르지 않기 때문이다. 같은 표에 JSON이
  아닌 행이 있으면 검사하는 식으로 다시 묻고, 그때는 이 두 형태를 세지 않는다.

```bash
.venv/bin/pytest tests/test_issue960_usage_counts.py tests/test_counters.py -q
```

## 19. 사용량을 나타내는 세 값의 역할 (#116, #949)

사용량을 나타내는 값은 셋이고 서로 다른 질문의 답이다. 합치지 않는다.

| 값 | 답하는 질문 | 무엇에서 나오는가 |
|---|---|---|
| `GET /api/usage`의 수 | 지금 저장소에 이 사용자의 것이 얼마나 있는가. 무료 등급 제한의 기준이다 | 저장된 행을 센다. `queries`만 `query` 감사 행의 수다(18절) |
| `billing_events` | MCP 도구와 `crabharness`의 성공한 쓰기와 검색이 언제 몇 번 있었는가. 추가만 한다 | `ontology_add_node`, `ontology_update_node`, `ontology_set_claim_status`, `ontology_add_edge`, 속성이 바뀐 `ontology_update_edge`, `pack_ingest`, 내용이 있는 `pack_create`, `harness_promotion_apply`, `ontology_query`와 `crabharness promotion-apply`. REST와 `opencrab` 명령은 쓰지 않는다 |
| `api_meter` 감사 행 | `api` 등급의 REST 호출이 언제 있었는가 | 등급이 `api`인 서버에서 성공한 요청. 저장되지 않은 쓰기와 `GET /api/nodes`, `GET /api/edges`, `GET /api/status`는 남기지 않는다. `/api/usage`의 수는 이 행을 세지 않고, `recent_activity`에는 이 행도 나온다 |

- 한 값으로 다른 값을 검산하지 않는다. 같은 일을 다르게 센다. 지우고 다시 쓴 노드는 `/api/usage`에서 하나이고
  `billing_events`에서는 쓰기마다 하나다.
- 지금은 어느 값으로도 요금을 청구하지 않는다. 청구를 시작할 때는 이벤트 쪽을 기준으로 다시 정한다.

### REST 읽기의 응답은 기록을 기다리지 않는다

단일 SQLite 파일 배치에서 감사 행의 쓰기는 `write.lock`을 기다린다. 읽기 요청이 이 기록을 기다리면 다른
프로세스의 큰 적재가 끝날 때까지 응답이 늦어진다. 그래서 `write.lock`을 쥐지 않은 요청(`/api/query`, `/api/impact`,
`/api/manifest`, `/api/usage`, `/api/packs`, 팩 공개 범위 변경, `/api/versions`)은 기록을 프로세스 안의 대기열에
넣고 바로 응답한다. 스레드 하나가 넣은 순서대로 쓴다. 응답은 기록 때문에 `write.lock`을 기다리지 않는다.
세 배치가 같다. `/api/ingest`, `/api/nodes`, `/api/edges`는 전과 같이 쓰기와 같은 잠금 안에서
기록하고 나서 응답한다.

- 행의 `timestamp`는 저장한 시각이 아니라 요청이 기록을 넘긴 시각이다.
- `/api/usage`의 `queries`와 `recent_activity`는 그 순간까지 저장된 기록만 보인다. 직전 검색이나 이 요청
  자신의 기록은 이미 저장됐으면 보이고, 아직 대기열에 있으면 저장된 뒤의 조회부터 보인다. 나머지 수는
  감사 행을 세지 않으므로 관계없다.
- 저장하지 못한 기록과 정지할 때의 처리는 [observability-rules.md](./observability-rules.md)의 "REST 감사와
  사용량 기록의 경계"에 있다.

```bash
.venv/bin/pytest tests/test_issue949_rest_record_queue.py tests/test_issue945_rest_record_loss.py -q
```

## 20. 검색 단계의 실패 (#1128)

질의는 벡터, 키워드(BM25), 원문(FTS)의 세 검색과 그 적중에서 시작하는 그래프 확장으로 이뤄진다. 질의는 먼저 다른
스레드에서 질문의 임베딩을 요청하고, 답을 기다리는 동안 키워드와 원문을 찾은 뒤 벡터를 찾는다(#1254, `_prepared_embeddings.start`).
그 스레드는 임베딩 함수만 부르고 저장소의 연결을 쓰지 않는다. 결과를 결합에 넣는 차례와 경고의 차례는 벡터, 키워드, 원문이다. 판본이 있는 범위에서 벡터 검색이 실패하면 기록선을 한 번 더 비교한다. 낱말 검색이 기다림보다 먼저 읽었기 때문이다. 한 단계가 실패하면
나머지 단계의 결과로 답하고 그 단계의 줄 하나를 알린다. MCP와 REST는 응답의 `warnings`에, CLI는 표준 오류의 `warning:`
줄에 쓴다. 줄이 없으면 실행한 단계가 모두 끝까지 찾은 것이다. 문구는 `opencrab/ontology/leg_failure.py`에 있고 예외의 문장, 질의, 저장된 값을 담지 않는다.

| 줄의 시작 | 뜻 |
|---|---|
| `vector: the search failed` | 벡터 저장소를 쓸 수 없거나 두 번째 조회까지 실패했다. 벡터 적중이 없다 |
| `vector: the initial search failed` | 첫 조회가 실패하고 조건을 줄인 두 번째 조회가 성공했다. 적중이 빠졌을 수 있다 |
| `BM25 coverage unavailable`, `bm25: the keyword search failed` | 앞의 것은 DB 색인, 뒤의 것은 메모리 색인의 실패다. 키워드 적중이 없다 |
| `fts: the source text search failed` | 문서 저장소를 쓸 수 없거나 조회가 실패했다. 원문 적중이 없다 |
| `graph: neighbour search failed for N of M anchors` | 앵커 M개 가운데 N개의 이웃을 읽지 못했다. 나머지 앵커의 이웃은 결과에 있다 |
| `graph: N revision nodes could not be read` | 원문으로만 맞은 개정본 N개의 노드를 읽지 못했다. 결과는 있고 `provenance`가 없다 |
| `graph: the relations between the results could not be read` | 결과는 모두 있고, 결과끼리의 엣지만 `graph_context`에 없다(#1151) |
| `graph: the relations of N of M results could not be read` | 결과는 모두 있고, 그 N개에 `relations`가 없다(#1151) |
| `lookup: the node or the source row of N ids could not be read` | 결과를 꾸미려고 읽은 노드나 원문 행 가운데 N개의 id를 읽지 못했다. 결과는 있고 날짜, 출처, 원문의 위치자, `canonical`이 빠졌을 수 있다. 개정본의 줄이 센 id는 세지 않는다(#1372) |
| `fold: the texts of some results could not be compared` | 접기에 쓸 노드나 원문 행을 읽지 못했다. 같은 글이 여러 자리를 차지할 수 있고, 그만큼 다른 결과가 `limit` 밖으로 밀릴 수 있다. 문서 저장소가 닫힌 것은 다른 줄이 알리므로 그때는 이 줄이 없다(#1395) |
| `graph: the store is not available` | 그래프 저장소를 쓸 수 없다. 이웃이 없고, 노드에서 읽는 글과 `canonical`도 빠진다 |
| `graph: the wider keyword search failed` | REST 대체 검색이 그래프를 쓰지 못했다. `keyword_fallback`에 나올 적중이 빠졌을 수 있다. |

- **`BM25 coverage unavailable`이 계속되면** `opencrab packs bm25-index verify`로 확인한다.
  색인이 어긋났으면 서비스를 멈춘다. 단일 SQLite에서는 `opencrab packs bm25-index rebuild --yes`를 실행한다.
  다섯 파일에서는 `opencrab packs bm25-index drop --yes` 뒤에 `opencrab packs bm25-index backfill`을 실행한다.
  다시 `verify`로 확인한다. [복구 절차](./issue-541-db-bm25.md#55-rollback)를 참고한다.
- 백업을 복원한 뒤, 색인 형식이나 낱말 분리 규칙을 바꾼 판으로 올린 뒤, 디스크 오류나 강제 종료 뒤에도 `verify`를 실행한다.
  전체 노드를 읽고 갱신 대기 중인 키를 제외한 색인 항목의 낱말을 다시 나누므로 큰 저장소에서는 오래 걸린다. 정기 실행은 필요 없다.
- **모두 실패하면 오류다.** 실행한 검색(벡터, 키워드, 원문)이 모두 실패하면 결과가 없다고 답하지 않고 `search_failed`
  오류를 낸다. MCP는 `{"error": "search_failed", "detail": ...}`, REST는 503과 같은 내용의 `detail`, CLI는 종료 코드
  1이다. REST는 이때 키워드 대체 검색을 하지 않고, 사용량도 기록하지 않는다. 그래프는 앞의 셋이 준 앵커에서 시작하므로
  세지 않는다.
- **실행하지 않은 것은 실패가 아니다.** 호출자가 끈 단계, 범위가 빈 질의, 저장소가 지원하지 않는 원문 검색에는 줄이 없다.
- **앞세운 팩.** `auto_pack`이 고른 팩에서 다시 찾은 검색(벡터, 키워드, 원문)이 모두 실패하면 모든 팩의 순위로 답하고
  `auto_pack: the search in the preferred pack failed` 줄 하나를 낸다. 둘째 검색에서만 나온 줄은 `in the preferred pack: `으로 시작한다(#1205).
- 판본의 `epoch_mismatch`는 단계의 실패가 아니다. 질의 전체를 끝낸다. 벡터와 원문 검색, 개정본의 그래프 확장, REST 대체 검색에서 난 메모리
  부족과 재귀 한도 초과도 같다.

한계는 다음과 같다.

- SQLite의 FTS5와 PostgreSQL의 검색 색인은 "지원하지 않음"과 "색인 준비가 실패함"을 같은 값으로 알린다. 둘째 경우에도
  원문 검색의 줄이 없다. 저장소를 열 때의 서버 기록에는 있다.
- CLI의 표준 오류에는 이 줄과 함께 서버 기록도 나온다. 기록 줄의 예외 문장은
  [observability-rules.md](./observability-rules.md)의 규칙을 따른다.

```bash
.venv/bin/pytest tests/test_issue1128_leg_failures.py -q
```
