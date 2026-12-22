# LocalCrab Store Architecture

## 목차

1. [스토어 구조](#1-스토어-구조)
2. [LocalSQLDocStore 선택 근거](#2-localsqldocstore-선택-근거)
3. [DuckDB 검토 결과 — 기각](#3-duckdb-검토-결과--기각)
4. [Kuzu(ladybug) 그래프 스토어 — 현황](#4-kuzuladybug-그래프-스토어--현황)
5. [마이그레이션 절차](#5-마이그레이션-절차)
6. [BM25 커버리지 경고](#6-bm25-커버리지-경고)
7. [SQLite 버전 요구사항](#7-sqlite-버전-요구사항)
8. [임베딩 백엔드 (EMBEDDING_BACKEND)](#8-임베딩-백엔드-embedding_backend)
9. [그래프/문서 노드 키 집합 정합성 (#317)](#9-그래프문서-노드-키-집합-정합성-317)
10. [질의 결과의 동일 본문 접기 (#482)](#10-질의-결과의-동일-본문-접기-482)
11. [질의 응답 크기 처리 (#511)](#11-질의-응답-크기-처리-511)
12. [기존 읽기의 판본 행 제외 (#841)](#12-기존-읽기의-판본-행-제외-841)
13. [혼합 검색의 시점 판본 (#842)](#13-혼합-검색의-시점-판본-842)
14. [판본 저장 구조와 켜짐 판정 (#839~#882)](#14-판본-저장-구조와-켜짐-판정-839882)
15. [REST 노드와 엣지 쓰기의 상태 코드 (#927)](#15-rest-노드와-엣지-쓰기의-상태-코드-927)

---

## 1. 스토어 구조

LocalCrab은 `STORAGE_MODE` 환경변수로 네 가지 백엔드를 선택한다: `local`(기본),
`kuzu`(그래프 capability-negative, 나머지는 local과 동일), `docker`, `pg`(4스토어
전부 PostgreSQL 통합).

| 스토어 역할 | local 모드 | kuzu 모드 | pg 모드 | docker 모드 |
| --- | --- | --- | --- | --- |
| 그래프 | `LocalGraphStore` (`graph.db`, SQLite) | `KuzuUnavailableGraphStore` (파일 미생성) | `PGGraphStore` (공유 SQLAlchemy 엔진) | `Neo4jStore` (`bolt://localhost:7687`) |
| 문서 | `LocalSQLDocStore` (`doc_store.db`, SQLite) | `LocalSQLDocStore` (local과 동일) | `PgDocStore` (공유 엔진) | `MongoStore` (MongoDB) |
| 벡터 | `SqliteVecStore` (`vectors.db`, 기본) / `ChromaStore` (PersistentClient, `chroma/`, 옵션) | local과 동일 | `PgVectorStore` (공유 엔진, HNSW) | `ChromaStore` (HttpClient) |
| SQL | `SQLStore` (`opencrab.db`, SQLite) | `SQLStore` (local과 동일) | `SQLStore` (`POSTGRES_URL`, 공유 엔진) | `SQLStore` (PostgreSQL) |

`kuzu` 모드는 `is_local=True`이며 문서·벡터·SQL 스토어만 local과 동일하게 선택된다.
그래프는 `KuzuUnavailableGraphStore`를 반환한다. Ladybug의 트랜잭션 소유권과
원자적 CAS를 검증하기 전까지 production constructor는 optional 패키지를 import
하거나 경로를 만들지 않고 capability 예외를 낸다. qualification bundle은
`python3 -m tests.kuzu_qualification`으로 읽기 전용 검사한다.

`pg` 모드는 `is_local=False`(별도 분기 — `local`/`kuzu`의 SQLite 변형이 아니다).
네 저장소는 factory가 `POSTGRES_URL`별로 만든 SQLAlchemy 엔진과 연결 풀을 공유한다(`_get_pg_engine`). 설치는 `pip install ".[pg]"`로 한다. 벡터 구성은 [pgvector 절](./vector-backends.md)을 참조한다.

판본 표는 저장소를 열 때 만들지 않는다. [판본 설치](./migrations.md#12-postgresql-판본-설치와-복원)가 `public` 스키마에 기록선, 판본 표, 삭제 표식, 보호 트리거를 만든다. `record_clock` 한 행과 `record_tx` 순번 0 행이 있어야 한다. `versions verify`는 실제 표와 색인, 함수, 트리거를 기대 정의와 대조한다. 설치한 저장소에서는 공개 입구의 판본 쓰기, 판본 팩 fork, 시점 혼합 검색이 열린다(#882). 네 저장소가 같은 엔진과 스키마일 때만 판본 저장소로 본다. 두 백엔드의 판본 표 구성과 켜짐 판정은 [14절](#14-판본-저장-구조와-켜짐-판정-839882)에 모았다.

**운영 권장 구성**: 기본은 `local` — 4스토어(graph/doc/sql/vector)를 SQLite 단일
규율로 통일해 백업(디렉터리 1개 파일 복사)·정합성 관리 대상을 1개로 줄인다.
실시간 동시 write(MCP 서빙 중 백그라운드 로더)가 확정 요구이거나 벡터가 수백만
스케일이면 `docker` 4종 혼합이 아니라 **`pg` 모드(PostgreSQL 단일 통합)**로
이행하는 편이 낫다. MVCC로 리더가 라이터를 막지 않고 그래프, 벡터, 문서, 등록부가 단일
커넥션 풀을 공유한다. `docker` 모드는 Neo4j/MongoDB/PostgreSQL/Chroma 4종 외부
서비스를 각각 백업·버전관리·정합성 관리해야 하는데, SaaS 규모(다중 테넌트,
조직 단위 격리, 팀별 별도 인프라 요구)가 아니면 이 관리 비용이 Neo4j/Mongo
개별 이점을 상회한다.

벡터 백엔드는 `VECTOR_BACKEND`(미설정 시 `STORAGE_MODE`·`EMBEDDING_BACKEND` 조건부 결정)로 선택한다. 상세 규칙·매트릭스는 §8과 `docs/vector-backends.md` 참고.

### 팩토리 (`opencrab/stores/factory.py`)

```
_get_pg_engine(url)   # pg 모드에서 그래프, 벡터, 문서, 등록부가 URL별 엔진과 연결 풀을 공유한다.

make_graph_store(settings)
    STORAGE_MODE=pg   → PGGraphStore(_get_pg_engine(POSTGRES_URL))
    STORAGE_MODE=kuzu → KuzuUnavailableGraphStore()  # graph capability-negative
    is_local          → LocalGraphStore(db_path="<LOCAL_DATA_DIR>/graph.db")
    else              → Neo4jStore(uri=NEO4J_URI, ...)

make_doc_store(settings)
    is_local            → LocalSQLDocStore(db_path="<LOCAL_DATA_DIR>/doc_store.db")
    STORAGE_MODE=pg     → PgDocStore(_get_pg_engine(POSTGRES_URL))
    else                → MongoStore(uri=MONGODB_URI, db_name=MONGODB_DB)

make_vector_store(settings)
    VECTOR_BACKEND(명시 또는 조건부 기본, STORAGE_MODE=pg → "pgvector") 로 분기:
      "sqlite-vec" → SqliteVecStore(db_path="<LOCAL_DATA_DIR>/<VECTOR_DB_FILE>")  # EMBEDDING_BACKEND=local 조합 시 ValueError
      "pgvector"   → PgVectorStore(engine or POSTGRES_URL, dim=EMBED_DIM,        # EMBEDDING_BACKEND=local 조합 시 ValueError
                                    collection=EMBED_COLLECTION, ef_search=PG_EF_SEARCH)
                     # STORAGE_MODE=pg → 공유 엔진 주입, 그 외(VECTOR_BACKEND=pgvector 명시)는 자체 엔진
      "chroma"     → ChromaStore(local_mode=is_local, local_path="<LOCAL_DATA_DIR>/chroma")

make_sql_store(settings)
    STORAGE_MODE=pg      SQLStore(url=POSTGRES_URL, engine=_get_pg_engine(POSTGRES_URL))
    STORAGE_MODE=docker  SQLStore(url=POSTGRES_URL)  # 자체 엔진
    else                 SQLStore(url="sqlite:///<LOCAL_DATA_DIR>/opencrab.db")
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
프로세스를 재시작할 때까지 남는다. ChromaStore는 `chroma.lock` 시간 초과를
`ChromaLockTimeoutError`로 이미 전파한다. 방침은 같고 잠금 파일은 다르다.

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

MCP 쓰기 도구는 컨텍스트 초기화 잠금을 `write.lock`보다 먼저 얻는다(#684).
handler는 필요할 때만 컨텍스트를 만든다. 초기화가 끝난 읽기는 이 잠금을 거치지 않는다.
초기화 잠금 대기와 `write.lock` 대기는 `WRITE_LOCK_TIMEOUT`의 상한을 나눠 쓴다.
초기화 잠금에서 상한을 넘기면 호출은 `TimeoutError`로 끝나고 handler는 실행되지 않는다.
재현 명령: `pytest tests/test_mcp_context_lock_order_684.py`.

---

## 2. LocalSQLDocStore 선택 근거

### 문제: JSON 파일의 O(N) 전체 로드

`LocalDocStore`는 모든 읽기·쓰기에서 JSON 파일 전체를 메모리에 올린다.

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
- **쿼리 hot path는 경량 fingerprint만** 확인한다. `doc_store.bm25_fingerprint()`는
  전체 `doc_nodes`의 행 수와 최신 시각을 읽고 행 본문을 파싱하지 않는다. 별도
  프로세스가 `invalidate` 없이 doc_nodes에 쓴 out-of-band 변경도 이 probe가 잡아
  백그라운드 재빌드를 예약한다. 전체 행 수는 BM25 cap 밖 행이 있음을 판정한다.
  이 hot-path 재검출은 `mark_stale()`을 호출한다(#422) — dirty 표시와 워커
  wake만 하고 `_epoch`는 올리지 않는다. 같은 변경을 검색이 여러 번 재검출해도
  이미 예약된 빌드가 현재 내용을 그대로 관측하므로 epoch를 다시 올릴 근거가
  없다. `_epoch`를 올리는 쪽은 실제 store write 호출부의 `invalidate()`뿐이다
  — write만 "이미 시작한 빌드의 관측이 이 변경을 놓쳤을 수 있다"는 근거를
  갖기 때문이다. #422 이전에는 이 hot-path 호출도 `invalidate()`를 써서
  epoch를 올렸는데, 빌드 주기보다 검색이 빠르게 도착하면 발행 시점 epoch
  비교가 계속 불일치해 유효한 candidate를 무한히 버리는 livelock이 있었다
  (`docs/issue-398-bm25-coverage.md`의 "#422 후속" 절 참고).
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
  콘텐츠 폴백 탐침(팩마다 한 번)의 BM25 비용도 이 변경으로 인덱스 전체가 아니라
  그 팩의 문서 수에 비례한다.
- **콘텐츠 폴백은 지문 확인을 한 번만 낸다(#411).** `_bm25_search`를 팩마다 부르면
  호출마다 전 테이블 지문 확인이 돌아 비용이 스토어 행 수와 팩 수의 곱이 된다.
  폴백은 `HybridQuery._bm25_search_per_pack`을 먼저 쓴다. 이 메서드는
  `_bm25_acquire_state()`로 지문 확인을 한 번 하고, 지문이 캐시 상태와 다를 때만
  `mark_stale`을 최대 한 번 부른 뒤 상태 하나를 고정해 모든 팩을 그 상태에서 검색한다.
  지문 확인이 실패하거나 콜드 빌드인 경우에는 `mark_stale`을 부르지 않는다. 폴백 도중 새 상태가 발행돼도 남은 팩은
  고정한 상태를 쓴다(한 세대 일관). 인스턴스에 `_bm25_search` 대체물이 있거나 캐시
  획득과 검색이 실패하면 `None`을 돌려주고 호출자는 종전 팩별 루프로 돌아간다.
  지문 SQL 자체의 비용은 이 변경이 다루지 않는다.

```python
# opencrab/ontology/query.py
_BM25_NODE_LIMIT = int(os.getenv("OPENCRAB_BM25_NODE_LIMIT", "50000"))

# 쿼리 hot path: 경량 probe만 (불일치 시 백그라운드 재빌드 예약, stale 서빙)
fp = self._doc_store.bm25_fingerprint(limit=_BM25_NODE_LIMIT)
if fp != self._bm25_cache.fingerprint:
    self._bm25.mark_stale()  # → epoch는 그대로, 워커만 깨운다 (#422)

# 실제 write 핸들러 (graph.py, pack.py, ingest 경로)
ctx["hybrid"].invalidate_bm25_cache()  # → epoch를 올려 재빌드 후 atomic swap
```

검색 품질(relevance·토크나이저·스코어링·커버리지)은 무변경 — `BM25Index.build/search`
로직을 건드리지 않는다. freshness만 write-triggered(디바운스 창에서만 stale).

> **키워드 FTS 레그(2026-06):** BM25는 그래프 **노드 필드**를 색인하므로 청크 **본문**
> 속 약어·표준번호(JASO M345, FB/FC)는 놓칠 수 있다. 이를 보완해 `HybridQuery`는
> 벡터·BM25·그래프에 더해 **키워드 레그**(`_fts_search`)를 추가한다 — doc store가
> `supports_keyword` capability를 노출할 때만 `keyword_search(...)`를 호출(미지원 시 폴백).
> `LocalSQLDocStore`는 `doc_sources` 본문을 SQLite **FTS5**(`doc_sources_fts`,
> `unicode61` 한+영)로 색인한다. 원문을 다시 쓰거나 지울 때는 FTS5 content 표의 `source_id`
> 색인(`idx_doc_sources_fts_source_id`)으로 FTS 행을 찾아 rowid로 지운다. 원문이 없는 FTS 행은
> `opencrab packs source-fts-orphans`가 보고하고 `--apply`가 지운다(#642,
> `docs/issue-642-source-fts-lookup.md`). 순위는 FTS5 bm25 식을 요청 팩 범위의 통계로
> 계산하므로 범위 밖 원문이 점수와 순서를 바꾸지 않는다(#814,
> `docs/issue-814-fts-scope-stats.md`). 다른 백엔드(Mongo/pgvector)는 동일 capability로 구현.
> 구현은 `opencrab/stores/local_sql_doc_store.py`와 `opencrab/stores/pg_doc_store.py`를 참고한다.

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

| 연산 | JSON (`LocalDocStore`) | SQLite (`LocalSQLDocStore`) |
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

-- 감사 로그 (uuid4 PK, timestamp DESC 인덱스)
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

`LocalDocStore`의 JSON O(N) 문제를 해결할 대안으로 DuckDB를 검토했다.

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

## 4. Kuzu(ladybug) 그래프 스토어 - capability 상태

현재 `STORAGE_MODE=kuzu`는 operational backend가 아니다. `factory.py`는
`KuzuUnavailableGraphStore`를 반환하며 그래프 DB 경로, optional driver import,
DDL, DML을 건드리지 않는다. 그래프 mutation과 read query는 capability 예외를
낸다. Ladybug transaction owner와 node/edge 원자적 CAS를 검증한 qualification
증거를 추가하기 전까지 production constructor를 활성화하지 않는다.

qualification bundle은 `tests/fixtures/issue80/qualification/`에 있으며
`python3 -m tests.kuzu_qualification` 명령으로 패키지를 import하지 않고 무결성을
검사한다. raw graph fixture setup은 전용 marker가 있는 OS 임시 디렉터리에서만
`tests/helpers/issue80_graph_mutation.py`가 수행한다.

### 4.1 전역 노드 ID 이관

SQL graph의 정본 키는 `node_id` 하나다. 기존 `(node_type, node_id)` 스키마는
`inspect_graph_identity()`로 모든 typed node와 edge를 읽어 source fingerprint를
계산한다. `migrate_graph_identity()`의 기본 경로는 read-only dry-run이며
canonical plan bytes를 반환한다. 운영자가 `scripts/migrate_graph_identity.py
--apply`를 명시적으로 호출할 때만 저장된 plan bytes, plan SHA-256, backup SHA-256,
request ID를 함께 검증하고 SQLite는 `BEGIN EXCLUSIVE`, PostgreSQL은 advisory lock
안에서 staging과 cutover를 수행한다.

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
Neo4j와 Kuzu에는 이 SQL migration apply capability를 노출하지 않는다.

아래의 기존 Phase 2 기록은 현재 동작을 설명하지 않는 보존 문서다. 현재 지원하는
production 그래프 경로는 `local`, `pg`, `docker`이며 모두 global `node_id`,
canonical digest, edge key, writer transaction 규율을 따른다. Neo4j는 기동할 때
OpenCrabNode 관계의 endpoint/type, edge key, digest를 재검증하며 중복이나 불일치가
있으면 `partial_or_unknown` 상태로 쓰기를 차단한다.

> 다음 내용은 capability-negative 전환 전의 보존된 historical 기록이다. 현재
> `STORAGE_MODE=kuzu`는 그래프를 초기화하지 않으며 production 경로가 아니다.
> 아래의 구현 완료, 실행 가능, 동작한다는 표현은 당시 코드의 기록일 뿐 현재
> 지원 상태를 나타내지 않는다.

### Phase 전략 (현황 반영)

```
Phase 1 (완료): Neo4j → LocalGraphStore (SQLite BFS)
    목표: Docker 없이 로컬 실행 가능, 안정성 최우선
    결과: MCP 도구 전체 로컬 동작 확보

Phase 2 (보류, capability qualification 전): LocalGraphStore → KuzuGraphStore
    (런타임 패키지 ladybug>=0.18, STORAGE_MODE=kuzu)
    historical 결과: run_cypher()는 KuzuGraphStore에서 실동작(ladybug Database/
    Connection API 사용)하지만, 상위 코드(query.py/impact.py/neo4j_export.py/
    mcp/tools.py)는 여전히 `isinstance(x, (LocalGraphStore, KuzuGraphStore))`로
    두 스토어를 묶어 동일한 우회 메서드 경로(find_by_relations/list_packs/
    export_nodes·edges/get_node_by_id, Python BFS)를 탄다 — Cypher 가변 관계
    패턴(`-[*1..N]-`)으로의 전환이나 isinstance 분기 제거는 아직 이뤄지지
    않았다. KuzuGraphStore는 이 우회 메서드들을 자체적으로(내부적으로 Cypher를
    쓰기도 하지만) 재구현했을 뿐, 호출부는 LocalGraphStore와 동일하게 취급한다.
```

과거 RPi5 16KB 페이지 커널에서 구버전 kuzu(0.11.3)의 buffer manager가 4KB 단위
`madvise` 호출로 EINVAL이 발생해 죽던 문제(`LD_PRELOAD=madv_noop.so` 우회 필요,
`LadybugDB/ladybug#526`)는 `#527`("Handle larger OS page sizes in VM eviction")로
수정되어 **ladybug v0.18.0(2026-07-01)부터 우회 없이 동작**한다. 이 브랜치에서
`madv_noop.so`/`LD_PRELOAD` 워크어라운드는 factory.py/kuzu_graph_store.py/
migrate_graph_to_ladybug.py의 히스토리 주석으로만 남아 있고, 현재 빌드/실행
경로 어디에서도 요구되지 않는다. `scripts/madv_noop.c` 파일 자체는 저장소에
남아 있으나 Makefile 등 어떤 빌드 설정에서도 더 이상 참조되지 않는 죽은
코드다. 설치: `pip install ".[kuzu]"` (`ladybug>=0.18`). 기존 `graph.db`
(SQLite) → `.kuzu` 마이그레이션은 `scripts/migrate_graph_to_ladybug.py`.

### 보존 기록: 당시 LocalGraphStore의 한계

`LocalGraphStore.run_cypher()`는 영구 no-op이었다 (`local_graph_store.py:298`). 다음
내용은 capability-negative 전환 전의 우회 경로 기록이다:

```python
def run_cypher(self, cypher: str, params=None) -> list[dict]:
    """Not supported in local mode — returns empty list with a warning."""
    logger.warning("run_cypher() is not supported in local mode; returning [].")
    return []
```

이로 인해 다음 우회코드가 필요하다.

| 기능 | 우회 방법 |
| --- | --- |
| `content_pack_list` | `LocalGraphStore.list_packs()` — SQLite GROUP BY `json_extract` |
| `ontology_lever_simulate` | `LocalGraphStore.find_by_relations()` — 1-홉 relation 필터 |
| `export` | `LocalGraphStore.export_nodes()` / `export_edges()` |
| `analyse` | `LocalGraphStore.get_node_by_id()` |
| `ReBACEngine.check()` | `find_neighbors(depth=1,2)` — Python BFS direct/transitive |
| `keyword_search` | `export_nodes() + Python str.lower() 포함 검사` |
| 엣지 저장 시 노드 타입 조회 | `get_node_by_id()` |

(구 `ontology_rebac_check` MCP 툴은 실사용 이력 0으로 삭제됨(Stage 7) — 위 행은
`query.py`의 policy-aware 필터링이 여전히 호출하는 내부 엔진 `ReBACEngine.check()`
기준으로 갱신했다.)

`ReBACEngine.check()` 의 실패 계약(#78): SQL 스토어가 unavailable 을 보고하거나(시작 시
연결 실패), 정책 조회가 예외를 내거나, `bool | None` 밖 값을 돌려주면 그래프 탐색 없이
deny 를 돌려주고 예외를 전파하지 않는다. 조회가 성공하고 행이 없을 때(`None`)만 그래프로 간다. 읽지 못한
명시 DENY 행을 그래프 GRANT 가 덮어쓰지 않게 하기 위해서다. WARNING 은 예외 타입명과
식별자만 담고 원문은 DEBUG 에만 남긴다. 그래프 경로는 종전대로 예외를 삼키고 DEBUG 로
남긴다. 재현: `pytest tests/test_rebac_local.py -k TestSQLStoreFailure`.

당시 코드베이스 전반에는 `isinstance(graph, (LocalGraphStore, KuzuGraphStore))` 분기가
존재한다(`ontology/query.py`, `ontology/impact.py`, `pack/neo4j_export.py`,
`mcp/tools.py`) — `kuzu` 모드 도입 시 이 분기에서 `LocalGraphStore`를
`KuzuGraphStore`로 **교체**한 것이 아니라 **튜플에 추가**했다. 즉 `KuzuGraphStore`도
Neo4j 취급이 아니라 이 우회 경로를 그대로 탄다(위 표의 우회 메서드들을
`KuzuGraphStore`가 자체 구현). 또한
`find_neighbors()`는 Cypher 가변 관계 패턴(`*1..N`) 대신 Python BFS로 구현되어 있어,
허브 노드(차수 수백 이상)에서 성능 열화가 발생한다 (`bench_graph_backends.py`
실측, `LocalGraphStore` 기준: 43k 노드 / 최고 차수 615에서 d1 p50 = 11.86ms, 20k
대비 32× 급등). `KuzuGraphStore.find_neighbors()`도 depth=1은 전용 1-hop 쿼리,
depth>1은 동일한 Python BFS 큐 방식이라(`kuzu_graph_store.py`) Cypher 가변 길이
패턴으로의 교체는 `kuzu` 모드에서도 아직 이뤄지지 않았다.

> **SQL 백엔드의 이웃 선택(#937)**: `LocalGraphStore`와 `PGGraphStore`의 `find_neighbors()`는
> 깊이마다 앞선 노드 전체의 엣지 키만 방향별로 한 번에 읽는다. 키를 (앞선 노드, 방향, 관계)
> 묶음으로 나누고 묶음마다 이웃을 하나씩 돌아가며 고른다. 읽을 수 있는 이웃이 있는 묶음만
> 차례를 받는다. 속성은 상한에 남은 자리만큼씩 묶어서 읽고, 조건에서 탈락한 후보가 많으면
> 더 읽는다. 그래서 이웃이 상한보다 많은 허브도 두 방향과 드문 관계를 돌려주고, 결과가
> 저장 순서와 백엔드에 기대지 않는다. 대신 허브 하나의 비용에 그 허브의 엣지 키 전체를 읽는
> 시간이 들어간다. 순서 계약은 `opencrab/stores/_graph_protocol.py`의 `find_neighbors`에 있다.

### 보존 기록: ladybug(kuzu 모드) 도입 당시의 주장

다음 목록은 capability-negative 전환 전에 작성된 기록이다. 현재 production
경로에서 달성된 기능으로 해석하면 안 된다.

- `pip install ".[kuzu]"`로 설치 가능한 임베디드 컬럼형 그래프 DB(KùzuDB 리브랜딩,
  https://github.com/LadybugDB/ladybug). `Database`/`Connection` API는 kuzu와 동일.
- 당시 `KuzuGraphStore.run_cypher()`가 **실제로 Cypher를 실행**했다는 기록이 있다 —
  `local` 모드의 `LocalGraphStore.run_cypher()`는 여전히 영구 no-op.
- RPi5 16KB 페이지 커널 madvise 크래시가 업스트림에서 해결되어(`#527`)
  `LD_PRELOAD=madv_noop.so` 우회가 더 이상 필요 없다.
- 당시 `scripts/migrate_graph_to_ladybug.py`로 기존 `graph.db`(SQLite) →
  `graph.kuzu` 마이그레이션을 시도할 수 있었다는 기록이 있다. 현재 apply는
  fixture-only이다.

아직 실현되지 않은 것 (당초 "기대 효과"로 적혀 있었으나 현재도 유효한 갭):

- `list_packs`, `find_by_relations`, `export_nodes/edges`, `get_node_by_id`가
  Cypher로 통합 대체되지 않았다 — `KuzuGraphStore`가 동일한 이름의 메서드를
  자체적으로 다시 구현했을 뿐, 호출부(ontology/query.py 등)는 `run_cypher()`를
  직접 쓰지 않는다.
- `isinstance(graph, (LocalGraphStore, KuzuGraphStore))` 분기는 제거되지 않고
  오히려 튜플로 확장되었다.
- `find_neighbors()`의 Python BFS → Cypher 가변 관계 패턴(`-[*1..N]-`) 교체는
  `kuzu` 모드에서도 이뤄지지 않았다.
- `STORAGE_MODE` 기본값은 여전히 `local`이다 — `kuzu`는 opt-in이며 default
  승격 계획은 코드/설정 어디에도 명시돼 있지 않다.

### 검증 상태

- [x] ladybug의 `Database`/`Connection` API가 kuzu와 동일함을 확인(모듈
      docstring, `kuzu_graph_store.py` 헤더 주석) — 클래스명·`STORAGE_MODE="kuzu"`
      값은 하위호환을 위해 그대로 유지.
- [x] RPi5 16KB 페이지 커널 madvise 크래시 수정 확인(`LadybugDB/ladybug#526`→`#527`,
      v0.18.0에 포함) — 우회 불필요.
- [x] 당시 `graph.db`(SQLite) → ladybug 마이그레이션 스크립트가 작성됐다는 기록
      (`scripts/migrate_graph_to_ladybug.py`). 현재 apply는 fixture-only이다.
- [ ] `find_neighbors()` 결과 집합이 Neo4j 모드와 동등한지 검증 (Jaccard 유사도 기준) — 미확인.
- [ ] MCP 서버 멀티스레드 환경에서 임베디드 DB의 동시 접근 안전성 검증 — 미확인.
- [ ] 대규모 그래프(430k+ 노드)에서 ladybug 인덱스 빌드 시간 측정 — 미확인.
- [ ] `list_packs`, `export_nodes/edges`, `find_by_relations`를 Cypher 로직으로
      통합해 우회 메서드 중복을 제거할지 여부 — 설계 미착수.

---

## 5. 마이그레이션 절차

### Docker → local 전환 (자동)

`scripts/migrate_to_local.py`를 사용하면 Neo4j + MongoDB + HTTP Chroma + PostgreSQL의
데이터를 로컬 SQLite/Chroma로 원클릭 전환할 수 있다.

```bash
# Dry-run: 소스 서비스 연결 확인 + 데이터 규모 보고 (쓰기 없음)
uv run python scripts/migrate_to_local.py --dry-run

# 전체 마이그레이션 (기존 로컬 파일 자동 백업 후 진행)
uv run python scripts/migrate_to_local.py

# 특정 단계만 실행
uv run python scripts/migrate_to_local.py --skip-vectors --skip-sql
```

6단계 파이프라인:
1. Pre-flight: 소스 서비스 연결 + 데이터 규모 확인 (READ ONLY)
2. Backup: 기존 로컬 스토어를 `opencrab/stores/backup.py`의 백업 세트로 보존
   (`backup.{timestamp}.{hex}/`, 원본 파일명 그대로 담김, 단일 원자적 rename으로 발행)
3. Graph: Neo4j → LocalGraphStore (SKIP/LIMIT 페이징, `upsert_nodes_batch`)
4. Docs: MongoDB → LocalSQLDocStore (nodes / sources / audit_log)
5. Vectors: HTTP Chroma → PersistentClient (임베딩 재계산 없이 원본 복사)
6. SQL: PostgreSQL → SQLite (INSERT OR IGNORE, `result.rowcount` 기반 정확 카운트)

### 수동 전환

**1. 환경변수 전환**

```bash
export STORAGE_MODE=local
export LOCAL_DATA_DIR=/your/data/dir   # 기본: ~/.openclaw/workspace/data/localcrab
```

**2. 데이터 디렉토리 구조**

```
<LOCAL_DATA_DIR>/
  graph.db          # LocalGraphStore (SQLite)
  graph.db-wal      # WAL 파일 (온라인 백업 API가 이 파일을 통과해 읽으므로 별도 복사는 하지 않는다)
  graph.db-shm      # 공유 메모리 파일 (재구축 가능한 임시 파일이라 마찬가지로 복사하지 않는다)
  doc_store.db      # LocalSQLDocStore (SQLite)
  vectors.db        # SqliteVecStore 기본 벡터 스토어 (SQLite)
  chroma/           # ChromaStore PersistentClient 디렉터리 (옵션 벡터 백엔드)
  docs/             # LocalDocStore JSON 폴백 디렉터리
  opencrab.db       # SQLStore (SQLite) — ontology_nodes/edges, impact_records,
                     # lever_simulations, rebac_policies
  billing.db        # billing_events 전용 (issue #105부터 opencrab.db 분리 —
                     # write.lock 쓰기와 SQLite 파일 잠금이 경합하지 않도록)
  packs/            # 외부에서 채워 넣는 팩 스테이징 콘텐츠 (백업 대상에서 제외)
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

**3. 스토어 백업**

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
락 소유권 맵에도 issue #141이 지적한 구멍이 남아 있다.

배타 획득 직후에는 `write.lock` 파일 자체에 진단용 보유자 레코드
(pid, 획득 시각, 있으면 purpose)를 남긴다(issue #352). 이 레코드는 순수
진단용이라 flock 의미론을 바꾸지 않는다 — 읽기와 쓰기 어느 쪽이
실패해도 로그만 남기고 삼키며 획득과 해제를 막지 않는다. 공유 획득
(`chroma.lock`의 다중 리더)에는 남기지 않고, 해제 시에도 지우지 않는다
(다음 배타 보유자가 그대로 덮어쓴다). 대기가 타임아웃되면 이 레코드를
읽어 안내 메시지에 보유자 정보를 붙인다 — 레코드가 없거나 헐었으면
"보유자 불명"으로 안내한다.

`-wal`/`-shm` 사이드카 파일은 더 이상 함께 복사하지 않는다. 온라인 백업
API가 WAL을 통과해 읽어 사이드카 없이 독립적으로 열리는 파일을 만들어
내므로, 이제는 사이드카를 따로 복사하는 쪽이 잘못이다.

`chroma/`, `docs/`처럼 디렉터리로 존재하는 대상은 심볼릭 링크를 두 가지로
나누어 다룬다. 스토어 디렉터리 **안에서 발견된** 링크는 따라가지 않고 링크
그 자체로 보존하므로 그 링크가 가리키는 내용은 백업에 담기지 않는다. 반면
스토어 디렉터리 **자신이** 링크인 경우에는 따라가서 실제 내용을 담는다.
스토어를 다른 볼륨으로 옮겨 둔 배치에서 링크만 담은 백업은 쓸모가 없기
때문이다. 이 경우 링크를 따라갔다는 사실과 해석된 경로를 실행할 때 함께
보고한다.

`packs/`는 백업 대상에서 의도적으로 제외된다. 외부에서 채워 넣는 팩
스테이징 콘텐츠라 이 저장소의 어떤 코드도 쓰지 않고 마이그레이션도
덮어쓰지 않기 때문이다. 그 제외 사실은 실행할 때 화면에 안내되며 운영자가
별도로 보관해야 한다.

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

`status` 출력에서 `LocalGraphStore`, `LocalSQLDocStore`, `ChromaStore (local)` 가
표시되면 정상이다.

---

## 6. BM25 커버리지 경고

> **#541 이후:** SQLite 문서 저장소(local, kuzu)의 노드 BM25는 `doc_store.db` 안의 전량 색인을 쓴다. 아래 창과 경고는 PostgreSQL, MongoDB, 색인 `backfill` 상태, 킬 스위치(`OPENCRAB_BM25_DB_INDEX=0`)에서 쓰는 기존 메모리 경로의 설명이다. DB 색인 경로의 경고(`BM25 coverage pending changes`, `BM25 coverage unavailable`)와 운영 절차는 [issue-541-db-bm25.md](./issue-541-db-bm25.md)에 있다. #781 이후 두 경로 모두 점수 통계(N, avgdl, df)를 검색 호출이 요청한 팩 범위로 계산하고, pending 경고도 그 범위의 키만 센다. 남는 차이(SQLite FTS 레그, 메모리 창)는 [issue-781-bm25-scope-stats.md](./issue-781-bm25-scope-stats.md) 4절에 있다.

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

MCP 응답은 기존 `spaces_filter_warnings`와 같은 목록의 새 키 `warnings`에 이 경고를 담는다(#667). BM25 미커버 노드는
벡터 검색과 FTS에서 여전히 후보가 될 수 있다.

### 조정 방법

```bash
# 인덱스 한도를 100,000으로 올림 (메모리 및 빌드 시간 증가)
export OPENCRAB_BM25_NODE_LIMIT=100000
opencrab serve
```

### 색인 길이와 창의 크기 예산 (#506)

창은 최신순 상위 `_BM25_NODE_LIMIT`개 행이다. 누적 `properties` 저장 길이가
`OPENCRAB_BM25_CHAR_BUDGET`(기본 200_000_000) 이상이 되면 그 뒤 행을 담지 않는다.
알고리즘은 [issue-506-bm25-memory.md](./issue-506-bm25-memory.md)의 의사코드가
정본이다. 길이는 스토어가 저장한 `properties` 텍스트의 길이다.
`OPENCRAB_BM25_MAX_NODE_CHARS`(기본 65536)는 노드마다 `_node_text`의 앞 글자 수만
토큰화한다. 노드는 인덱스에서 빠지지 않는다. 평문이 그보다 긴 노드에서는 그 길이 뒤의
단어를 BM25로 찾지 못한다. 벡터 경로와 그래프 경로는 바뀌지 않는다. 두 값이 0
이하이면 해당 규칙을 끈다.

SQL 스토어는 이 선택을 `list_nodes_within_budget()` 한 질의로 수행한다. 이 질의는
윈도 함수를 쓰므로 SQLite 3.25 이상이 필요하다. 질의가 실패하거나 스토어가 이
메서드를 갖지 않으면 워커가 `list_nodes()` 결과에 `trim_to_budget()`을 적용한다.

한도를 올리기 전에 인덱스 빌드 시간을 측정해야 한다. `LocalSQLDocStore`로 전환하면
`list_nodes(limit=N)` 호출 자체의 지연은 N에 무관하게 유지되지만, BM25 인덱스
빌드(`BM25Index.build(nodes)`)는 여전히 노드 수에 비례한 CPU 비용이 발생한다.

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

3.24.0 미만이면 upsert가 문법 오류로 실패한다. JSON 함수가 없으면 로컬 모드 초기화 시
인덱스 생성이 실패하고 `LocalGraphStore`가 `available=False`로 설정된다.

`LocalSQLDocStore`도 두 요구를 모두 진다. JSON 컬럼 **전체를 왕복할 때는** Python
`json.loads()`로 파싱하지만, `keyword_search()`의 필터와 공유 베이스의 스코프 술어는
SQL에서 `json_extract()`를 쓴다. upsert 경로 역시 그대로 타므로 3.24.0 하한도
적용된다.

SQLite 3.45 이상에서 이 술어는 JSON5 텍스트도 통과시킨다. `json.loads()`는 그런 텍스트와
자릿수 한도를 넘는 정수를 읽지 못한다. `keyword_search()`와 `keyword_search_per_pack()`은
메타데이터를 읽지 못한 행만 결과에서 빼고, 뺀 건수를 경고 로그 한 줄로 남긴다(#763).
뺀 행도 건수 절단(`keyword_search()`의 `limit`, `keyword_search_per_pack()`의 팩별
절단)에 들어가므로 결과가 요청 건수보다 적을 수 있다. 팩 증분 적재의 라이브
상태 읽기(`live_pack_state`)는 그런 행을 만나면 지금처럼 예외로 멈춘다.

---

## 8. 임베딩 백엔드 (EMBEDDING_BACKEND)

`EMBEDDING_BACKEND` 환경변수로 전환:
- `openai` (기본): OpenAI 호환 `/v1/embeddings` API 백엔드(*모델*이 아니라 *전송 방식*). 실제 OpenAI 클라우드 모델(`text-embedding-3-*`)도, 자체호스팅 서버(LM Studio·Ollama·vLLM·HF TEI) 모델도 사용 가능. 모델은 `OPENAI_EMBED_MODEL`, 차원은 `EMBED_DIM`으로 지정. 한국어 추천 기본은 KURE-v1 (한국어 SOTA, 1024d). 컬렉션: `opencrab_vectors_kure`. primary(원격 서버) 실패 시 로컬 GGUF로 자동 폴백(KURE-v1-Q8_0, ~635MB, 자동 다운로드, `pip install "opencrab[gguf]"`로 `llama-cpp-python` 설치 필요; 저사양은 `LOCAL_GGUF_PATH`로 Q4_K_M 지정 가능) — 외부 서버 없이도 완전 로컬 동작 가능.
  - **경량 대안(CPU 부담 시)**: [`BM-K/KoSimCSE-roberta`](https://huggingface.co/BM-K/KoSimCSE-roberta) (RoBERTa-base, ~110M, 768d) — KURE보다 가볍지만 한국어 전용·품질 다소 낮음. OpenAI 호환 서버(HF TEI 등)에 서빙 + `EMBED_DIM=768` + 별도 `EMBED_COLLECTION`이면 코드 수정 없이 사용(전량 재색인). 로컬 GGUF 폴백은 GGUF 빌드 필요해 기본 미적용.
  - **한 컬렉션 = 한 모델**: 모델·차원을 바꾸면 새 `EMBED_COLLECTION` + 전량 재색인 필요. 서로 다른 모델 벡터를 한 컬렉션에 섞지 말 것. primary/fallback도 동일 모델·차원이어야 함.
- `local` (롤백 옵션): ChromaDB 기본 EF (all-MiniLM-L6-v2, ONNX, 384d). 컬렉션: `opencrab_vectors`. 설정 없이 바로 동작하지만 한국어 검색 품질이 낮다. `VECTOR_BACKEND=sqlite-vec`와는 조합 불가(기동 시 ValueError) — sqlite-vec를 쓰려면 `EMBEDDING_BACKEND=openai`가 필요.

**KURE 아키텍처**:
```
make_vector_store(settings)
  └─ EMBEDDING_BACKEND=openai
       └─ ChromaStore("opencrab_vectors_kure", ef=ResilientEmbeddingFunction)
            ├─ primary[0]: OpenAIEmbeddingFunction (GPU, http://embed-host-1:1234/v1)
            ├─ primary[1]: OpenAIEmbeddingFunction (GPU, http://embed-host-2:1234/v1)  ← 선택
            ├─ ...                                    (OPENAI_API_BASE 콤마 구분 순서)
            └─ fallback: LlamaCppEmbeddingFunction (RPi5 CPU, 로컬 GGUF Q8_0)
```

- **단일 컬렉션**: 적재·검색·폴백 모두 동일 KURE-v1 가중치(Q8_0) → 벡터 완전 호환.
- **다중 엔드포인트 순차 체인**: `OPENAI_API_BASE`에 콤마로 여러 URL을 지정하면 primary가
  리스트가 되어 순서대로 시도된다. 첫 원격이 죽어도 GGUF(CPU, 느림)로 내려가기 전에 다음
  원격을 우선 시도. 단일 URL이면 길이 1 체인으로 기존 동작과 100% 동일. 모든 엔드포인트는
  동일 모델(KURE-v1)을 서빙한다고 가정한다(`name()`은 첫 primary 기준 → 컬렉션 재사용 보장).
- **자동 폴백 + 엔드포인트별 독립 건너뜀**: 각 primary는 실패하면 개별적으로 건너뛴다(첫 실패는
  `health_ttl` 15초). 연속 실패하면 간격이 두 배씩 늘어 `max_backoff`(120초)에서 멈춘다. 성공하면
  연속 실패 횟수가 0으로 돌아간다. 죽어 있는 엔드포인트 하나가 다음 엔드포인트 시도까지 지연시키지
  않는다. 모든 primary가 실패/건너뜀이면 로컬 GGUF 폴백. 복구된 primary는 건너뜀이 끝난 뒤 다시
  쓰인다(`force_check()`로 즉시 해제 가능). 실패, 건너뜀, 헬스체크 로그는 엔드포인트를
  `primary[i]`(`OPENAI_API_BASE` 콤마 목록에서 빈 항목을 뺀 0부터 센 순서)로 가리킨다. 실패 로그는 예외 형
  이름과 HTTP 상태 코드(응답이 있을 때)만 싣는다. 엔드포인트 URL과 예외 문장은 싣지 않는다(#593).
  httpx가 요청마다 남기는 INFO 기록(`HTTP Request: ...`)은 `openai_embedding` import 때 거는
  filter가 URL 자리를 `<url redacted>`로 바꾼다. 이 filter는 프로세스 안의 다른 httpx 요청 기록에도
  적용된다. httpcore의 DEBUG 기록(호스트와 포트)과 서버가 정한 응답 사유 문구(reason phrase)는 대상이 아니다. 재현:
  `.venv/bin/pytest tests/test_issue593_embed_failure_log_redaction.py -q`.
- **폴백 질의 경고(#709)**: 로컬 GGUF 폴백의 벡터는 원격 서버의 벡터와 약간 다를 수 있다. 그래서
  폴백이 질의 문장을 임베딩하면 같은 데이터에서도 벡터 점수와 가까운 순위가 달라질 수 있다. 폴백은
  한 호출에서 성공한 primary가 없을 때 쓰인다. 이때 각 primary는 시도했다가 실패했거나, 건너뜀 기간
  중이었거나, 시도 예산에 밀려 시도되지 않았다. 벡터 레그가 결과를 내고 그 결과를 만든 질의 벡터가
  폴백에서 나왔으면 그 질의의 `warnings`에 `embedding:`으로 시작하는 경고 한 줄이 붙는다. 벡터 결과가
  없으면 경고도 없다. 경고에는 엔드포인트 주소와 오류 원문이 없다. `resilient_embedding.fallback_trace()`가
  구간 안의 마지막 성공 임베딩 호출의 백엔드를 호출 스레드 단위로 기록한다. 임베딩이나 장문 풀링이
  예외로 끝난 호출은 기록을 바꾸지 않는다. 그래서 벡터 레그의 재시도는 재시도의 백엔드를 따르고,
  동시에 도는 다른 질의의 기록과 섞이지 않는다. 재현:
  `.venv/bin/pytest tests/test_query_embedding_fallback_warning.py -q`.
- **호출당 실패 시도 시간 예산**: 팩토리가 `attempt_budget = 2 * OPENAI_TIMEOUT`을 넘긴다(`OPENAI_TIMEOUT`이 0 이하이면 예산 없음). 한 호출에서
  첫 시도 이후 경과 시간이 예산 이상이면 이미 실패한 적이 있는 primary(재시도 대상)를 더 시도하지
  않는다. 한 번도 실패하지 않은 primary는 예산과 무관하게 시도한다. 예산에 밀린 첫 재시도 대상은
  다음 호출의 첫 후보가 된다(굶김 방지). 설계와 보장 범위: `docs/issue-581-embed-backoff.md`.
- **GGUF 자동 다운로드**: `LOCAL_GGUF_PATH` 미설정·파일 없으면 HuggingFace에서 자동 다운로드.
- **컬렉션 분리**: minilm(384d)과 KURE(1024d)는 차원이 달라 별도 컬렉션 유지. 롤백 즉시 가능.

**벡터 스토어 백엔드 (`VECTOR_BACKEND`) — 임베딩과 독립 축**:
`make_vector_store` 는 먼저 `VECTOR_BACKEND` 로 분기한다(`EMBEDDING_BACKEND` 분기는 `chroma` 내부).
`VECTOR_BACKEND` 미설정 시 조건부 기본(`vector_backend_resolved`, 체크 순서 고정): ①
`STORAGE_MODE=pg` → `pgvector`; ② (아니고) `STORAGE_MODE=local/kuzu` + `EMBEDDING_BACKEND=openai`(기본) →
`sqlite-vec`; ③ 그 외(`STORAGE_MODE=docker` 이거나 `EMBEDDING_BACKEND=local`) → `chroma`. 명시 설정은 항상 우선.
- `sqlite-vec`(로컬 모드 기본): `SqliteVecStore`(vec0, `LOCAL_DATA_DIR/vectors.db`). 벡터를 graph/doc/sql 과 같은
  SQLite WAL 규율에 편입 → Chroma 다중프로세스 쓰기 제약/flock 층 제거. 임베딩은 KURE 공유 헬퍼
  `_make_kure_embedding_function` 로 앱측 계산 후 INSERT. `EMBEDDING_BACKEND=local`과 조합 시 ValueError.
  검색 경로는 이원화: 팩 32개 이하의 pack-scoped 는 partition key exact KNN(~8ms), 전역(pack 미지정)과
  팩 32개를 넘는 큰 범위는 기본 exact 브루트포스이며 `VECTOR_ANN=binary` 옵트인 시 **binary 2단계 ANN**(bit
  hamming coarse → float cosine rerank, 큰 범위는 조건에 맞는 범위 행만 후보)으로 가속(기본 off, 기존 경로 불변; 기존 DB 는
  `scripts/migrate_add_binary_quantization.py` 로 bit 컬럼 backfill).
  전환: `scripts/migrate_chroma_to_sqlite_vec.py`, 설계·성능(전역 브루트포스·binary 2단계):
  `docs/vector-backends.md` §4.1.
- `chroma`(docker 모드 기본 / local+minilm 조합 기본): `ChromaStore` (위 그림 그대로).
- `pgvector`(`STORAGE_MODE=pg` 기본): `PgVectorStore`(HNSW `m=16,ef_construction=64`,
  쿼리 세션 `hnsw.ef_search=PG_EF_SEARCH` 기본 500. `docs/vector-backends.md` §4.2 Phase 2 게이트 재측정으로
  150→500 상향). `EMBEDDING_BACKEND=local`과 조합 시 ValueError(sqlite-vec와 동일 가드).
  전역 검색도 HNSW로 179,784건 전량 실측 p95 24.61ms라 sqlite-vec의 binary 2단계 같은
  별도 가속 불필요. 설계와 실측: `docs/vector-backends.md` §4.2.

모드×옵션 전체 매트릭스는 `docs/vector-backends.md` 참고.

관련 파일:
- `opencrab/stores/openai_embedding.py` — OpenAI 호환 임베딩 EF
- `opencrab/stores/llamacpp_embedding.py` — 로컬 GGUF EF (자동 다운로드 포함)
- `opencrab/stores/resilient_embedding.py` — 다중 primary 순차 체인 + 폴백 자동 전환 래퍼
- `opencrab/stores/factory.py` — `make_vector_store` 백엔드 분기 (VECTOR_BACKEND × EMBEDDING_BACKEND)
- `opencrab/stores/sqlite_vec_store.py` — sqlite-vec(vec0) 벡터 스토어
- `opencrab/config.py` — `vector_backend`/`vector_db_file`/`vector_collection`, `embedding_backend`, `openai_*`, `local_gguf_path` 등

성능 비교 (실측):

| 모델 | top-1 | MRR | 정답-무관 마진 | 건당 속도 |
|------|-------|-----|----------------|-----------|
| minilm (기존, 384d ONNX) | 0/5 | 0.285 | -0.086 (무관↑) | 0.25s 로컬 |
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

**적용과 백업**: 실제 쓰기는 `--apply`가 있어야 한다. 로컬 모드는 그 전에
`--backup-to <경로>`로 `opencrab/stores/backup.py`의 온라인 백업(#128)을 거치거나
`--skip-backup`을 명시해야 한다. `pg` 모드는 이 백업이 실제 PostgreSQL 데이터를
보호하지 못하므로 `--backup-to`를 줘도 `--skip-backup`을 함께 명시해야 적용을
받는다. 적용 직전에 스키마 상태를 다시 읽어 `target`이 아니면 거부한다.

**실행 기록**: `--apply` 실행은 JSON Lines 실행 기록을 남긴다. 기록 파일 쓰기가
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
방지, 실제 페이지 단위 fetch 수행(단일 무제한 fetch로의 회귀 방지)을,
`tests/test_kuzu_graph_store.py`/`tests/test_neo4j_helpers.py`가 새 읽기
메서드 3종의 백엔드별 거부 동작을 `inspect_graph_identity()`와 동일하게
검증한다.

**유형 불일치와 문서 전용 행의 일회성 정리(#499)**: 그래프와 노드 문서 저장소의
유형이 어긋난 id와 그래프 노드 없는 문서 행의 기존분은
`scripts/repair_store_mismatch_499.py`가 정리한다. 이 도구는 서비스를 멈춘 상태에서만
쓰기를 한다. 기본 실행은 쓰기 없는 선택과 보고이고, 문서 전용 행은 승인 파일에 든
삭제만 처리한다. 분류, 상태 검사, 재개 규칙의 정본은 그 모듈의 docstring이다.

## 10. 질의 결과의 동일 본문 접기 (#482)

이 절은 `HybridQuery.query()`의 동일 본문 접기 계약의 정본이다. 코드의
docstring은 이 절을 가리킨다.

같은 짧은 본문이 서로 다른 노드로 여러 번 적재되면 그 결과들이 limit 슬롯을
채운다. 결과마다 본문이 같으므로 호출자는 정보를 더 얻지 못한다. #482에서는
대화 덤프가 시스템 폴링 턴을 노드마다 적재해 이 상태가 생겼다. 서버는 어느
반복이 잡음인지 판정할 수 없으므로 노드를 합치지 않는다. 대신 질의 결과에서
접는다.

### 규칙

- 접기 키는 결과가 모은 저장 본문의 집합과 그 결과의 pack_id(`scope_pack_id`)다.
  저장 본문은 스토어에 저장된 본문을 그대로 돌려주는 leg의 text다. 어느 leg가
  여기에 드는지는 `opencrab/ontology/query.py`에서 `_tag_fold_bodies`를 부르는
  자리가 정한다. 현재는 벡터 leg와 FTS leg다. BM25 leg와 그래프 leg의 text는
  검색용으로 합성한 문자열이라 키가 되지 않는다. 키는 병합이 끝난 결과가 모은 본문
  집합이다. 그래서 BM25나 그래프 leg에서 온 결과도 같은 node_id의 벡터나 FTS 결과와
  병합되면 그 본문 키를 받아 접힐 수 있다. 병합이 끝난 뒤 본문 키가 없는 결과는
  접히지 않는다.
- 한 노드가 병합 동안 저장 본문 여럿을 모으면 키는 그 집합 전체다. rerank 병합과
  flat 병합은 같은 node_id의 저장 본문을 합집합으로 합친다. 두 결과는 pack_id가
  같고 저장 본문 집합이 정확히 같을 때만 접힌다.
- 접기는 정책 필터 단계 뒤에 한 번 돈다. rerank 경로에서는 rerank 결과
  상한(`_profile_for_query`의 `rerank_limit`)을 접기 뒤에 적용한다. 그래서 상한은 접은
  뒤의 결과를 센다. 그다음 limit을 적용한다. 정책 필터는 `subject_id`가
  주어지고 ReBAC 엔진이 붙어 있을 때만 돈다. 그때 접힌 결과는 모두 정책 필터를 통과한
  결과다.
- 대표는 최종 점수 순서에서 그룹의 첫 결과다. 나머지는 대표의
  `metadata.folded_duplicates`에 남는다. 값은 `count`와 `members`다. `members`의
  각 항목은 그 결과가 접히지 않았다면 받았을 결과 항목(`QueryResult.to_dict()`의
  키와 값)이다.
- 대표 후보 metadata에 folded_duplicates가 이미 있는 그룹은 기존 값 보존을 위해
  접지 않는다.
- `QueryResult.folded_count`는 접힌 결과 수다. `to_dict()`에는 나가지 않는다.
  호출자는 이 값으로 접기 블록과 호출자가 쓴 같은 이름의 metadata 값을 구별한다.
- 효과의 범위: 접기는 후보를 더 조회하지 않는다. 결과는 각 leg가 가져온 후보에서만
  나온다. 같은 본문이 어느 leg의 후보 상한을 채우면 그 leg는 상한 밖의 다른 본문을
  가져오지 않는다. limit이 0 이상이면 결과 수는 limit을 넘지 않는다. rerank 경로의 결과 수는
  `rerank_limit`도 넘지 않는다. 어느 상한이 걸리는지는 `HybridQuery.query`와
  `_profile_for_query`가 정한다.

### 응답 호환성

| 응답 표면 | 바뀌는 것 | 그대로인 것 |
| --- | --- | --- |
| MCP `ontology_query` | 같은 pack, 같은 저장 본문의 결과가 한 건으로 줄어 `total`과 결과 수가 줄 수 있다. 대표 `metadata.folded_duplicates`가 생긴다. `include_canonical_ids`가 참이면 `members` 항목도 `canonical` 보강을 받는다. | 결과 항목의 최상위 키와 점수 규칙 |
| CLI `query --json-output` | 같다(결과 수, 대표 metadata). | 결과 항목의 최상위 키와 점수 규칙 |
| CLI `query --json-envelope` | 같다(결과 수, 대표 metadata). | 결과 항목의 최상위 키와 점수 규칙 |
| REST `/api/query` | 같다(결과 수, 대표 metadata). | 결과 항목의 최상위 키와 점수 규칙 |

예외: 대표 후보 metadata에 folded_duplicates가 이미 있는 그룹은 기존 값 보존을
위해 접지 않는다.

### 재현 명령

```bash
.venv/bin/pytest tests/test_query_duplicate_fold.py -q
```

### 결합 결과의 레그 상위 (#556, #571)

이 소절은 `HybridQuery.query()`가 접기 뒤에 레그 상위를 다루는 계약의 정본이다.
설계와 근거는 `docs/issue-556-fusion.md`와 `docs/issue-571-fusion-rank.md`에 있다.

- 이 단계는 접기 뒤, rerank 상한 자르기 앞에 한 번 돈다. rerank 경로와 평면 병합
  경로가 함께 거친다. `limit`이 1 이상일 때만 돈다.
- 반환 창의 크기는 rerank 경로에서 `min(limit, rerank_limit)`, 평면 병합에서
  `limit`이다.
- BM25 레그와 FTS 레그의 상위 2(`_LEXICAL_TOP_DEPTH`)는 반환 창 안에 둔다.
  넣는 순서는 BM25 1위, FTS 1위, BM25 2위, FTS 2위다. 보장하는 그룹은 창 크기의
  절반(내림)까지이고 이 순서대로 채운다. 그래서 창이 4칸 이상이면 두 1위가,
  8칸 이상이면 두 레그의 상위 2가 모두 창 안에 든다. 보장 대상이 접힌
  구성원이면 그 그룹의 대표가 창 안에 든다.
- 반환 창은 원래 점수 순서의 부분열이다. 결과는 계속 점수 내림차순이다. 이
  단계는 결과를 더하거나 빼지 않고 결과 객체를 고치지 않는다.
- vector 레그와 graph 레그의 1위는 옮기지 않는다.
- 새 창 밖에 남은 레그 상위(옮기지 못한 BM25와 FTS 상위 2, 창 밖의 vector와
  graph 1위)가 있으면 `warnings`에 `fusion: {n} leg top hit(s) fall outside the
  returned results`를 더한다. 정책 필터가 지운 결과는 세지 않는다.
- 어휘 레그 3위 이하와 vector, graph 레그 2위 이하는 이 단계가 다루지 않는다.
  RRF와 평면 병합의 순서가 정한다.

재현 명령:

```bash
.venv/bin/pytest tests/test_query_lexical_reservation.py -q
```

## 11. 질의 응답 크기 처리 (#511)

이 절은 MCP `ontology_query`, REST `/api/query`, CLI `query --json-envelope` 응답의 크기 처리 계약의 정본이다. 설계와 결정표는
`docs/issue-511-query-text-cap.md`에 있고 코드는 `opencrab/services/result_caps.py`다.
세 구조화 응답은 같은 항목 상한을 적용한다.

### 항목 상한

결과 항목의 `text`, `metadata`, `graph_context`에 든 문자열은 `QUERY_FIELD_CHAR_LIMIT`(글자 수)을 넘을 때만 `cap_query_item`이 앞부분만 싣는다. 접힌 결과의
`metadata.folded_duplicates.members`는 각각 결과 항목으로 처리한다.
`selected_packs[i]`의 문자열도 같은 상한을 받는다. 항목의 `truncation` 키는 문자열이 잘렸거나 `text`가 변형됐을 때만 붙는다.

```json
{"limit_chars": 4000,
 "fields": [{"path": ["text"], "original_chars": 380000}],
 "source_locator": {"version": "1", "source_id": "...", "pack_id": "...", "source_digest": "..."},
 "full_text_tool": "ontology_get_source_range"}
```

- 식별자 자리(`node_id`, `canonical`, `graph_context`의 `anchor_id`와
  `edge_endpoints`와 `edge`, `selected_packs[i].pack_id`)와 객체 키는 자르지 않는다.
- 항목의 `truncation`은 다음 네 모양 중 하나이거나 없다: 키 없음, `limit_chars`와 `fields`만 가진 모양, 그 모양에 `source_locator`와 `full_text_tool`을 더한 모양, 그 모양에 `full_text_unavailable`을 더한 모양.
- `source_locator`와 `full_text_tool`은 다음 조건을 모두 만족할 때만 붙는다. `text`가 잘렸다. `text`에 변형 표지가 없다. 증명 무효화 표지가 없다. 현재 정확한 source row가 존재하고, 실제 row의 string `metadata.pack_id`가 읽기 범위와 질의 팩 범위에 있으며, backend-owned complete state의 digest와 본문이 일치한다. 표시되는 `text`가 source 본문과 바이트 단위로 같거나 증명된 본문의 앞 4000자와 글자 단위로 같다.
- `full_text_unavailable`은 `text`가 잘렸거나 변형된 항목에서 locator가 붙지 않았을 때만 붙는다.
- 변형 표지는 병합이 대표 `text`를 바꾼 경우에만 선다.
- 병합 전 본문과 source 본문의 일치는 `validate_source_row_payload`가 판정하고, 앞 4000자와의 일치는 병합이 증명된 본문에서 값으로 계산한다. source row의 판정은 `opencrab/stores/_source_integrity.py`의 `validate_source_row_payload` 한 곳이 맡는다.
- `ontology_get_source_range(source_locator, offset_bytes, length_bytes)`는 다음 중 하나를 돌려준다: `source_id`, `offset_bytes`, `length_bytes`, `total_bytes`, `source_digest`, `text`를 가진 strict UTF-8 구간(남은 바이트가 있으면 `next_offset_bytes`도 가진다), 또는 `error`가 `invalid_source_locator`, `invalid_source_range`, `source_not_found`, `full_text_unavailable`, `stale_source_locator`, `response_too_large` 중 하나인 오류.
- 구간은 다음 조건을 모두 만족할 때만 돌려준다. locator의 모양이 유효하다. offset은 0 이상 정수이고 length는 양의 정수이다. 현재 source row가 `validate_source_row_payload`를 통과한다. locator의 digest가 현재 source digest와 같다. 시작점과 끝점이 UTF-8 코드포인트 경계이다. 구간 응답이 응답 예산 이하이다.
- 응답에는 private 증거(`_query_provenance` 계열 키, `source_integrity`, `_source_classification`)가 어느 깊이에도 실리지 않는다. 모든 공개 cap(결과 항목, 접힌 member, `selected_packs`, REST keyword fallback)은 같은 재귀 sanitizer를 거친다.
- 앞 4000자만 남은 경우의 `original_chars`(source 전체 길이)는 병합이 만든 값이며 cap은 그 값과 저장 원문의 관계를 따로 인증하지 않는다.
- `ontology_get_node(node_id)`의 graph-scoped 동작은 바뀌지 않는다. 이 도구는 locator의 원문 읽기 경로가 아니다.
- REST `/api/query` 응답도 같은 조건에서 `source_locator`와 `full_text_tool`을 싣는다(#568, #545). REST와 MCP의 질의 객체가 같은 문서 저장소를 연결하기 때문이다. REST에는 locator를 읽는 경로가 없다. 읽는 길은 MCP 도구 `ontology_get_source_range`뿐이고, 같은 원문 저장소에 접근할 수 있어야 하며 호출 주체가 해당 팩의 읽기 권한을 가져야 한다. 설계: `docs/issue-568-rest-doc-store.md`.

### 응답 예산

응답 길이가 `QUERY_RESPONSE_CHAR_BUDGET`을 넘으면 `results`의 뒤쪽 결과를 덜어 낸다.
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
scope에서 검색한다. fallback 문자열은 상한을 적용하되 node 식별자(`id`, `node_id`,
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
- `list_packs`의 `node_count`는 팩 크기이므로 모든 행을 센다. 대체 제목
  (`source_package_title`)은 개정본 노드에서 가져오지 않는다.
- 키워드 검색 `search_nodes`의 시간 조건은 13절이다.
- 그래프 저장소 함수의 분류 목록은 `tests/test_graph_read_inventory.py`가 소스에서
  수집해 대조한다. 수집 대상은 `graph_nodes`나 `graph_edges`를 `SELECT`하는
  함수와 그 함수를 `self`, `cls`, `super()`로 부르는 함수다. 쓰기 함수도 수집되며
  이름으로 `write`에 분류한다. 분류 없는 새 함수가 생기면 시험이 실패한다. 다른
  모듈의 함수를 거쳐 부르는 읽기는 수집하지 않는다.

### 직접 읽기의 판본 필드

`ontology_get_node`는 id를 직접 받으므로 개정본도 찾는다. 대신 판본 필드를 더해
호출자가 그 행이 판본의 일부임을 알게 한다(#809 설계 10.2절).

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
  배치이면 응답은 지금과 같다. 범위 밖 id는 지금처럼 `found: false`다.
- 판본 읽기를 할 수 있는 배치에서는 노드 본문, 범위 확인, 판본 필드를 판본 읽기
  트랜잭션 하나에서 읽는다. 본문 질의와 해석은 `get_node_by_id_scoped`와 같다
  (`scoped_node_query`, `scoped_node_props`). 그래서 호출 중에 팩 삭제가 끝나도
  응답은 삭제 전 상태나 삭제 뒤 상태 하나다. 판본 읽기를 할 수 없는 배치는 기존
  조회 하나만 한다.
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
  - 노드 BM25(DB 색인): 전체 계산과 가지치기의 후보 조건. 메모리 경로는 개정본 적중을
    자르기 전에 빼고, 범위에 판본이 있으면 레그 저하 경고를 하나 더한다. PostgreSQL 문서
    저장소에는 DB 노드 색인이 없으므로 늘 메모리 경로다.
  - 원문 FTS, 노드 키워드 검색(REST 대체 검색), 자동 팩 선택 탐침도 같은 조건을 쓴다.
- space: 개정본 행의 space는 개정본 노드의 `space_id`다. 원문 메타데이터의 `space`가 아니다.
- 그래프: 개정본 앵커는 내용 엣지를 한 단계 확장한다. 고정 참조 도착은 수용 조건을
  통과한 개정본만 결과다. 논리 대상 도착의 관할별 해석은 결합과 접기 뒤 결과의
  `arrivals`에 붙는다. 일반 앵커의 확장은 지금처럼 개정본에 닿지 않는다.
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
| 다섯 파일 SQLite, `docker`, `kuzu`, 섞인 배치 | 미지원 | 설치는 `unsupported_backend`로 거부, 판본 쓰기는 `version_write_unavailable` |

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

## 15. REST 노드와 엣지 쓰기의 상태 코드 (#927)

`POST /api/nodes`와 `POST /api/edges`는 그래프가 확인한 쓰기만 200으로 알리고 사용량으로
기록한다. 필수 저장소는 그래프 하나다(#163). 선택 저장소만 실패하고 그래프에 남은 쓰기는 200이며
`stores`가 그 상태를 알린다. 단일 SQLite 파일에서는 노드의 docs, sql, vector 실패와 엣지의 sql
실패가 그래프 쓰기까지 되돌리므로 실패다. SQLite가 트랜잭션 전체를 되돌린 감사 실패도 같다(#822).
다섯 파일 배치와 PostgreSQL의 REST는 저장소마다 커밋하므로 이 되돌림이 없다. MCP 도구의 판정과
같다(`docs/mcp-protocol-compat.md`, #925).

| `stores.graph` | 상태 코드 | 호출자가 할 일 |
|---|---|---|
| `ok`, `ok (...)` | 200 | 없음 |
| `no match`, `no match (missing node: ...)` | 409 | 끝점 노드가 있는지, 형이 저장 상태와 맞는지 보고 고친 뒤 다시 보낸다 |
| `unavailable`, `unavailable (...)` | 503 | 그래프 상태를 확인한 뒤 다시 보낸다 |
| `error: ...`와 그 밖의 값 | 500 | 저장 여부를 확인하거나 같은 요청을 다시 보낸다 |

- 실패 본문은 `{"detail": {"error": <고정 문구>, "stores": <저장소 상태>}}`다. 예외 문장은 싣지 않는다.
- 빌더가 영수증 없이 예외로 끝나도 본문 모양은 같다. 그래프가 쓰기를 거부한 예외
  (`GraphSchemaMigrationRequired`, `GraphWriteUnavailable`)는 503, 그 밖은 500이다. `write.lock`
  대기가 끝나 시작하지 못한 쓰기도 500이며 `error: <오류 형>`이다. 원인은 운영 기록에 있다.
- 500은 저장되지 않았다는 뜻이 아니라 확인되지 않았다는 뜻이다. 커밋 뒤에 예외가 나면 행이 남을 수
  있다(#495). 같은 내용으로 다시 보내면 같은 결과가 된다.
- 문법과 속성 오류, 이미 쓰인 id나 엣지에 다른 내용을 보낸 신원 충돌은 422다. 팩이 없으면 404, 남의
  팩이면 403이다. 이 응답의 `detail`은 문자열이다.
- `POST /api/ingest`는 아직 이 표를 따르지 않는다(#948).

### 재현 명령

```bash
.venv/bin/pytest tests/test_issue927_rest_write_status.py -q
```

## 16. REST 요청 본문의 입력 오류 (#644, #678)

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
- `POST /api/versions`의 본문은 모델이 아니라 묶음 객체다. 고립 서러게이트 검사만 같은 함수로 하고,
  모르는 키는 묶음 검증이 거부한다.
- 모델 검증 오류의 응답 `detail`은 오류 목록이다. 항목에 `input`이 없다. FastAPI의 기본 응답은 보낸
  값을 `input`에 되돌려 쓰는데, 그 값에 인증 정보가 있을 수 있고, 고립 서러게이트나 유한하지 않은 수가
  있으면 응답을 만들지 못해 500이 된다.
- 토큰 검사가 이 규칙보다 먼저다. JSON으로 해석하지 못한 본문만 토큰 검사 전에 거부된다. 문법 오류는
  422와 오류 목록이고, UTF-8이 아닌 본문은 400이며 `detail`이 문자열이다.
- GET 경로는 질의 매개변수를 받지 않는다. 모르는 매개변수는 무시한다.

```bash
.venv/bin/pytest tests/test_issue644_rest_request_input.py -q
```
