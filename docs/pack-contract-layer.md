# 팩 계약 계층 (`opencrab/pack/`)

이 문서는 `opencrab/pack/` 아래에 있는 모듈들이 왜 한 패키지에 모여 있고 각자 무엇을 책임지는지 정리한다. 개별 모듈의 세부 동작은 각 파일의 docstring이 정본이다 — 이 문서는 지도(map) 역할만 한다.

## 왜 이 계층이 존재하는가

교환 포맷(`{nodes,edges,chunks}.jsonl` 3파일)은 팩을 **만드는 쪽**(생산자)과 그 팩을 **읽어 스토어에 반영하는 쪽**(적재기)이 공유하는 계약이다. 이 계층이 만들어지기 전에는 생산자와 소비자가 서로 다른 리포지토리에 있어 아무도 둘을 대조하지 못했고, 그 결과 실제로 두 번의 사고가 났다.

1. 많은 노드 커스텀 필드가 라이브에 도달하지 못했다 — 생산자는 필드를 노드 최상위에 펼쳤는데 소비자는 중첩 `properties`만 읽었다. 어느 게이트도 이 불일치를 잡지 못했다.
2. 엣지 방향 정규화 규칙이 생산 쪽에 없어서, 파일과 라이브의 엣지 수가 다를 때 그게 유실인지 정상인지 판정하려면 스토어 스키마를 역공학해야 했다.

계약(포맷 정의)·생산자(빌더)·정규화(해석)·소비자(적재기)를 한 패키지로 모으면 빌드부터 적재까지 하나의 스위트로 왕복 검증할 수 있다. 이것이 이 계층의 존재 이유다.

## 모듈 지도

| 모듈 | 책임 | 비고 |
|---|---|---|
| `schema.py` | 교환 포맷의 계약 정본 — 레코드 한 건의 모양(노드/엣지/청크 구조, 예약 키), grammar 편집표(`ALLOWED`/`FIX`/`KEEP`/`TRACE_SRC`), 로더 remap표(`NODE_TYPE_OVERRIDE`/`SPACE_DEFAULT_TYPE`) | `ALLOWED`는 `opencrab.grammar.manifest`에서 **유도**되므로 grammar 원본과의 드리프트가 구조적으로 불가능 |
| `jsonl_io.py` | 물리 레이아웃 — 단일 파일 vs 40MB 초과 시 자동 분할(shard) 읽기/쓰기 | 미개조 소비자가 분할 파일의 base만 읽고 일부만 얻는 silent partial read를 `FileNotFoundError`로 즉사시키는 loud-fail 설계 |
| `normalize.py` | 순수 정규화 함수 — 라벨·공간 해석(`resolve_node_space_type`, `resolve_edge`), grammar 판정(`fits`류) | 부작용 없음(스토어 쓰기·env·파일 I/O 없음). 적재 경로·grammar 게이트·리포트가 **같은 함수**를 호출해야 판정이 갈라지지 않는다 |
| `build.py` | 생산자 헬퍼 — `Pack(slug, title)` 클래스. uid 네임스페이싱, evidence/청크 생성, 빌드타임 검증 | `schema.py`/`jsonl_io.py` 계약대로 쓰는 쪽이며 집합·표를 재선언하지 않는다 |
| `load.py` | 적재기 — 3-jsonl을 그래프/문서/SQL/벡터 4스토어에 반영 | 쓰기 함수는 각자 `live_data.require_live_data()`를 호출한다(진입점 한 곳에서만 부르면 진입점을 우회하는 직접 호출 경로에서 가드가 빠진다) |
| `audit.py` | 팩 정합성 진단(#237). 그래프, 노드 문서, 원문, 벡터를 읽기 전용으로 대조한다 | 저장소 객체를 만들지 않고 SQLite 파일을 직접 연다. [팩 정합성 진단](#팩-정합성-진단-237) 절 참고 |
| `repair.py` | 어긋난 노드 행의 수리(#951, #305). 진단이 찾은 행을 근거가 있을 때만 고친다 | 저장소의 쓰기 함수로 id마다 한 트랜잭션에 쓴다. 있는 그래프 노드와 엣지는 바꾸지 않는다 |
| `delete_plan.py` | 팩 삭제 명령의 계획과 적용(#178, #179). 지울 행과 막는 상태를 읽고, 승인한 계획만 실행되게 한다 | 지우는 일은 `load.py`가 한다. [팩 삭제 명령](#팩-삭제-명령-178-179) 절 참조 |
| `delete_journal.py` | `delete_pack`의 크로스 스토어 부분 삭제 재개 저널(#327) — 저널 원자적 읽기/쓰기·예외 타입·축 이름(`JOURNAL_AXES`)·완료 판정(`is_complete`) 정본 | 정리 시점은 정하지 않는다. `delete_pack`이 정상 종료하며 모든 축을 `done`으로 둔 호출에서만 `clear_journal`을 부른다(#682) |
| `live_data.py` | 쓰기 경로 공통 가드 — 대상 데이터 디렉터리가 실재하는지 확인 | 값을 어떤 방식으로도 정규화(expanduser 등)하지 않는다 — 정규화는 항상 수용 집합을 넓히고, 넓어진 만큼이 엉뚱한 저장소로 잘못 쓸 위험이다 |
| `gates/` | 구조 품질 게이트 3종 — `dangling.py`(참조 무결성 + evidence/chunk 대사), `grammar_fit.py`(적재 시 grammar로 튕길 엣지 사전 예측), `score.py`(100점 루브릭 채점 `grade_pack`) | **판정만 하고 출력하지 않는다** — 형식·argv·종료코드는 호출자 CLI 몫. 팩 종류별 도메인 지식(어느 팩이 어떤 출처를 가져야 하는가 등)은 여기 두지 않는다 — 그러면 패키지가 특정 팩 컬렉션을 알게 되어 단방향 의존이 깨진다 |
| `cloud.py` | 3-jsonl → `opencrab-cloud-pack-v1` ZIP (OpenCrab Cloud 업로드용) | `assembler.py`와는 **다른 산출물** — 아래 참조 |
| `assembler.py` | 스테이징 디렉토리 → `opencrab-pack-v1` ZIP ([`opencrab-pack-v1.md`](./opencrab-pack-v1.md) 형식, 그래프 저장소 재적재와 외부 Neo4j 재현용) | `manifest.json`의 `format_version` 키(`cloud.py`는 `format` 키) |
| `neo4j_export.py` | 그래프 스냅샷 → Pack v1의 Neo4j ingest 아티팩트 | `assembler.py`가 소비 |

## JSONL writer newline contract

JSONL text writers open their output with `newline="\n"`. This preserves LF as the record boundary on every platform. The reader in `jsonl_io.py` uses the same boundary rule.

| Production path | JSONL output | Contract |
|---|---|---|
| `jsonl_io.py` `ShardedAppender` and `write_jsonl_sharded` | append and rewrite shards | `newline="\n"` |
| `build.py` `Pack.save` | nodes, edges, chunks | delegates to `write_jsonl_sharded` |
| `assembler.py` `_write_jsonl` | assembled Pack files | `Path.write_text(newline="\n")` |
| `neo4j_export.py` | Neo4j ingest file | `newline="\n"` |
| `cloud.py` `jsonl_bytes` | ZIP JSONL entries | `jsonl_bytes` encodes StringIO content as UTF-8 bytes; no file text translation applies |
| `reconcile_doc_graph_nodes.py` `RecordWriter` | reconciliation run record | `newline="\n"` |

This table excludes JSONL readers, test fixtures, logs, and writers for non-JSONL files.

`ShardedAppender` also closes an unterminated tail. When an existing non-empty shard does not end with LF, the first write adds one LF before the new record. Without it the new record joins the old partial line. The rule applies to the first open and to every rollover shard. A file that ends with LF gets no extra byte. The appender supports one writer per logical file.

## `cloud.py` vs `assembler.py` — 혼동 금지

이름이 비슷하고 둘 다 "3-jsonl 디렉토리를 ZIP으로 만든다"는 점에서 헷갈리기 쉽지만 소비자·manifest 키·산출물이 전혀 다르다.

| | `cloud.py` (`build_cloud_zip`) | `assembler.py` (`assemble_pack_v1`) |
|---|---|---|
| 소비자 | OpenCrab Cloud 업로드 파이프라인 | 그래프 저장소 재적재 / 팩을 Neo4j로 가져가는 외부 경로 |
| manifest 키 | `format` = `"opencrab-cloud-pack-v1"` | `format_version` = `"opencrab-pack-v1"` |
| 입력 | `nodes/edges/chunks.jsonl` 3파일 평면 디렉터리 | Neo4j ingest jsonl·evidence 인덱스를 갖춘 스테이징 디렉터리 |
| 산출물 | `graph/*.jsonl`(정규화 노드·엣지) + `cloud/*.jsonl`(documents·chunks) | Neo4j 아티팩트·해시·품질 리포트 포함 |

교차 참조는 0건이다 — 통합하지 않는다.

`cloud.build_zip`은 입력 엣지의 최상위 필드 중 버린 필드의 이름과 건수를 표준 출력에 적는다(#1192).
끝점이 없어 건너뛴 행도 검사한다. `from`, `source`, `to`, `target`은 선택한 끝점과 값이 다를 때만 알린다.
`confidence` 같은 속성을 남기려면 `properties`에 넣는다. 알림은 ZIP과 반환하는 manifest에 넣지 않는다.

## 패키지 경계

이 계층은 호출자(어느 리포에서 이 패키지를 쓰든)의 저장 디렉터리 레이아웃이나 보유한 팩 목록을 모른다. 파일 경로는 항상 호출자가 인자로 넘긴다. `opencrab/pack/__init__.py`는 이 원칙에 따라 가벼운 모듈(`assembler`, `cloud`, `neo4j_export`)만 재노출하고, 스토어·임베딩 의존이 무거운 `load`/`gates`는 최상위로 끌어오지 않는다 — 필요한 쪽이 하위 모듈을 직접 import한다.

## 호출자가 반드시 아는 계약 — `jsonl_io.py`

### `shard_paths`는 "모르는 shard 이름"을 조용히 무시하지 않는다

두 자리(`00`~`99`) zero-pad 밖의 숫자 꼬리(`.100`, 유니코드 숫자 등)나 `.gz` 인접 파일
(`{stem}{suffix}.gz`, `{stem}.NN{suffix}.gz`)을 만나면 `RuntimeError`로 죽는다. 이 스킴이
읽을 줄 모르는 형태의 파일이 조용히 "부재"로 읽히는 것을 막는 설계다 — base+shard 공존을
막는 기존 loud-fail(위 모듈 지도 참고)과 같은 이유다.

발견은 `scandir` + 정규식 한 벌로 한다(`glob`이 아니다) — `Path.glob`은 stem에 `[`·`*`
같은 메타문자가 있으면 실재하는 shard를 못 찾는다. 발견은 넓게(`\d+`, 유니코드 숫자
포함) 잡고 지원 판정은 좁게(ASCII `[0-9]{2}` fullmatch) 하므로, 두 자리 밖 숫자는
"발견됐지만 이 스킴은 지원 안 함"으로 갈린다 — 못 찾아서 안전한 것과 찾았는데 거부하는
것은 다른 안전성이다.

`_shard_path`의 shard 개수 상한 검사(`idx >= _MAX_SHARDS`)는 `assert`가 아니라
`raise RuntimeError`다 — `python -O`로 실행되는 프로세스에서도 사라지지 않는다.

재현:
```
PYTHONPATH=<이 리포> python -c "
from opencrab.pack.jsonl_io import shard_paths
from pathlib import Path
Path('/tmp/probe.100.jsonl').write_text('{}')
shard_paths(Path('/tmp/probe.jsonl'))"   # RuntimeError: 지원 밖 shard 이름 발견
```

pytest 대상: `tests/test_pack_jsonl_io.py`의 `TestShardPathsSingleScandirPass`·
`TestOptimizedModeDoesNotDisableTheGuard`.

### 전량 다시 쓰기는 다 쓴 뒤에 바꿔 넣는다 (#1022)

증분 마감은 입력에 없는 행을 지운다. 그래서 잘린 파일이 정상으로 읽히면 없어진 뒷부분의 행이 지워진다.
`write_jsonl_sharded`는 새 판본을 같은 폴더의 임시 폴더(`.jsonl-` 로 시작하는 이름)에 전량 쓴 뒤 이름을 바꾼다.

- 쓰는 도중에 실패하거나 멈추면 옛 판본이 그대로 남는다. 직렬화할 수 없는 레코드 하나가 앞부분만 담긴
  파일을 남기지 않는다.
- 바꿔 넣는 도중에 멈추면 읽히는 것은 옛 전량, 새 전량, `RuntimeError` 가운데 하나다. 원본에서 같은 쓰기를
  다시 하면 닫힌다. 남은 조각을 손으로 지우지 않는다. 옛 조각과 새 조각이 섞인 채 정상으로 읽힐 수 있다.
- 자기 파일을 읽어 고치는 쓰기(`write_jsonl_sharded(p, f(iter_jsonl(p)))`)는 다르다. 바꿔 넣는 도중에 멈추면
  다시 할 때 읽기부터 멈춘다. 파일이 여럿인 입력을 이렇게 고치려면 원본에서 다시 만들 수 있어야 한다.
- 강제 종료하면 임시 폴더가 남는다. 읽기에 걸리지 않고, 다음 쓰기가 지우지도 않는다. 원본에서 다시 쓴 뒤에
  지워도 된다.
- 이 스킴이 지원하지 않는 이름의 옆 파일(`.100.jsonl`, `.gz`)은 다시 쓰기가 지우지 않는다. 쓰기가 끝나도
  읽기는 계속 거부한다.
- 쓰는 동안 옛 판본과 새 판본이 함께 있으므로 디스크를 그만큼 더 쓴다. 폴더에 쓰기 권한이 있어야 한다.
- 심볼릭 링크는 따라가지 않고 그 자리를 새 파일로 바꾼다. 하드 링크의 다른 이름에는 옛 내용이 남는다. 옛
  판본의 권한 비트는 이어받고, 소유자와 ACL은 이어받지 않는다. 쓰기 권한이 없는 파일도 바뀐다.
- 보장은 프로세스의 중단까지다. 전원 상실 때 여러 이름 바꾸기의 순서까지 보장하지는 않는다. 쓰는 쪽은
  하나이고, 쓰기와 겹쳐 이미 진행 중인 읽기는 격리하지 않는다.

`ShardedAppender`의 이어 쓰기는 이 보장 밖이다. 도중에 멈추면 거기까지 쓴 줄이 남는다.

### 완결 표지: 만드는 쪽이 켜는 잘림 검사 (#1022)

마지막 조각이 없어지거나, 복사가 끊기거나, 다른 도구가 쓰다 멈춘 파일은 이름만으로 알 수 없다. 전량을 다 쓴
쪽이 `seal_jsonl(path)`를 부르면 `<이름>.jsonl.seal`에 물리 파일의 이름과 바이트 수가 남는다.

- `shard_paths`가 표지를 견준다. 다르거나, 읽을 수 없거나, 파일 없이 표지만 남으면 `RuntimeError`다. 읽기
  함수, 적재, 게이트, 판본 적재가 모두 이 함수를 지난다. 적재는 첫 데이터 행을 바꾸기 전에 멈춘다. 적재 함수가
  예외를 내면 그 팩의 `incremental_finalize`를 부르지 않는 것은 호출자의 몫이다.
- 표지가 없으면 견주지 않고 읽는다. 적재 함수는 `reason=input_unsealed`를 `INFO`로 남긴다.
- 표지가 있는 파일을 `write_jsonl_sharded`로 다시 쓰면 새 판본의 표지로 바뀐다. 바꿔 넣는 동안에는 어떤
  파일과도 맞지 않는 표지를 둔다. 표지가 없던 파일에는 만들지 않는다. `ShardedAppender`는 표지가 있는
  파일을 거부한다.
- 이 모듈을 거치지 않고 파일을 고치는 도구는 고친 뒤 `seal_jsonl`을 다시 불러야 한다. 부르지 않으면 다음
  읽기가 멈춘다. 그래서 기본으로 만들지 않는다.
- 다른 곳으로 복사할 때는 표지를 **먼저** 옮긴다. 그러면 나머지가 다 도착할 때까지 읽기가 멈춘다. 표지를
  나중에 옮기면 그 전에 끊긴 복사가 표지 없는 정상 입력으로 읽힌다.
- `RuntimeError`가 나면 원본을 되찾거나 다시 만든다. 전량인지 확인하지 않고 표지를 다시 만들면 손상을
  승인하게 된다.
- 크기만 본다. 크기가 같은 손상과 표지를 만들기 전의 잘림은 찾지 못한다.
- 표지는 파일마다 따로다. 노드 파일은 새 판본이고 엣지 파일은 옛 판본인 폴더는 찾지 못한다. 세 파일을 적재 전에
  모두 확인하려면 파일마다 `shard_paths`를 부른다.

pytest 대상: `tests/test_truncated_input.py`.

## 호출자가 반드시 아는 계약 — `load.py`

이 셋은 **틀리면 조용히 망가진다**. 예외도 안 나고 수치만 거짓이 된다.

### 1. 회수(reclaim)와 대사(reconcile)는 **일부러** 다른 술어를 쓴다

| | 어디 | 팩 소속 판정 키 |
|---|---|---|
| **회수** — 지운다 | `delete_pack` 의 graph_nodes·doc_nodes | `pack_id` |
| | `delete_pack` 의 doc_sources | `pack_id` \| `source` |
| | `delete_pack`·`live_pack_state` 의 벡터 | `pack_id` |
| **대사** — 센다·비교한다 | `COUNT_SQL` 노드·엣지 · `live_pack_state` 노드·엣지·`doc_node_spaces` | `pack_id` |
| | `COUNT_SQL["docs"]` · `live_pack_state` 청크 | `pack_id` \| `source` |
| | `pack_live_counts` **벡터축** | `pack_id` 컬럼 |

**두 축이 갈리는 자리는 청크축 하나뿐이다.** `doc_sources` 는 회수도 대사도 `pack_id | source`
를 본다 — `transform_chunk_meta` 가 `source = pack_name` 을 **강제**하고 원본 `source` 는
`source_doc` 으로 옮기므로, 청크에서 `source` 는 소유 태그가 맞다. 그 계약을 지키는 것이
청크를 쓰는 **모든** 경로가 `transform_chunk_meta` 를 통과한다는 조건이다.

단일 SQLite의 전체 및 증분 청크는 지원 삭제 저널과 공유 vec/docs/sql 구성, 원본 FTS 및 벡터
가용성을 첫 쓰기 전에 확인한다. 증분은 원본 상태 조회와 metadata 재작성 메서드도 요구한다.
callable 벡터 metadata 훅은 증분 진입에서 거부한다. 직접 청크는 미사용 노드 등록부, 노드 문서, 감사 표와 노드 BM25를 요구하지 않는다.
단위별 재인가와 시작 세대 검증은 배치, 개별 재시도와 metadata 단위에 모두 적용한다.
공유 배치의 준비 Exception은 해당 id 전부를 err로 세며 단건 준비로 재시도하지 않는다. 경고는 전체 id와 고정 사유 코드를 사용한다. 공유 일반 쓰기는 검증된 팩 집합 대신 현재 요청 팩과 입력 및 기존 소유를 직접 대조한다. 명시 요청이 없으면 검증된 단일 팩만 폴백으로 사용한다. 복수 팩의 모호한 요청은 단위 전체를 되돌린다.
비공유 및 PostgreSQL의 기존 배치 준비 재시도는 유지한다.

청크 metadata 의 `space` 는 두 청크 적재기가 `resolve_chunk_space` 로 정한다. 유효한 space 는
비어 있지 않은 문자열이다. 판정은 원본 row 의 값에 한다(변환 사본의 문자열화된 값은 참조하지
않는다).

- `load_chunks`(전량): 유효한 원본 space, 없으면 `evidence`. 라이브 metadata 를 읽지 않으므로
  기존 레코드 위의 전량 재적재는 라이브의 비기본 space 를 이 결과로 바꾼다.
- `load_chunks_incremental`(증분): 유효한 원본 space, 없으면 유효한 라이브 space, 없으면
  `evidence`.

이 두 적재기 밖의 쓰기 경로는 이 보장을 받지 않는다.

### 노드·엣지축에서 `source`·`source_id` 를 회수 키로 쓰지 마라

`transform_node` 는 `NODE_STRUCT_KEYS` 밖의 입력 키를 properties 에 **그대로 병합한다.**
입력 노드가 `source: "<다른 팩>"` 을 갖고 있으면 그 값이 살아남는다. 그것을 회수 키로 두면
`pack_id` 가 B 인 행이 `delete_pack("A")` 에 걸린다. **소유 태그가 아니다.**

    PYTHONPATH=<이 리포> python -c "from opencrab.pack.normalize import transform_node; \
      print(transform_node('owner', {'id':'n1','properties':{'source':'foreign'}})[3])"

### 단일 SQLite 운영자 팩 삭제

`delete_pack`은 지원 단일 구성에서 삭제 예약, 콘텐츠와 등록부 회수, 완료 증거 및 팩 세대 종료를 한 트랜잭션으로 처리한다. 실패하면 새 예약까지 롤백한다. 외부 저널을 만들지 않으며 `resume=True`는 새 삭제를 시작하지 않는다. 다시 만든 팩은 새 세대를 받는다.

현재 대상 노드의 엣지와 문서 트윈은 참조 검증 뒤 함께 회수한다. 직접 대상 소유인 엣지도 회수한다. 옛 세대 이력에만 있는 키를 다른 팩이 재사용하면 보존한다. 노드와 엣지 등록부는 현재 그래프가 증명한 공간의 키만 지운다. 같은 세대의 기존 삭제 이력은 귀속을 추정하지 않고 무변경 거부한다. 선택 밖 벡터 컬렉션의 대상 소유 행도 무변경 거부한다.

완료 이력은 보존한다. 삭제는 커밋 전에 외부 endpoint 공간을 같은 트랜잭션의 실제 그래프와 대조한다. 백업은 증거의 내부 관계를 검증한 원자 완료 이력을 허용하며 외부 저널과 미해결 작업은 거부한다. 백업은 현재 외부 노드를 과거 공간의 증명으로 사용하지 않는다. 함께 변조하고 재해시한 과거 외부 공간 기록을 전량 검출한다는 보장은 없다. 다섯 파일과 PG의 축별 삭제 및 외부 저널 재개 계약은 유지한다.

### `pack` 은 폐기됐다 (#159, #171)

`properties.pack` 은 `pack_id` 의 **사본**이었다. 생산자가 언제나 같은 값으로 썼고,
읽는 자리는 `ontology.builder.add_node` 가 노드 벡터 메타의 `source` 를 만들 때 하나뿐이었다.
그런데 `pack_id` 만 덮고 `pack` 은 보존하는 writer 들이 있어 한 행이 서로 다른 두 소유
태그를 갖는 상태가 생길 수 있었고, 그 행이 builder 를 지나면 벡터 `source` 가 **옛 이름**
으로 찍혔다. 축 자체를 없앴다.

- **벡터 `source` 는 `pack_id` 에서 나온다.** `pack_id` 가 없는 행은 빈 문자열이다 —
  그 행에 source 를 주던 유일한 근거가 그 별칭이었다.
- **소유 태그를 쓰는 자리는 `opencrab/common/pack_tags.py` 를 지난다.** 팩 권위 writer
  (`normalize`, `load_edges`, mcp 팩 스탬핑, provenance backfill, 이관 스크립트)는
  `apply_pack_tag` 로 정규화하고, 범용 진입점(`builder.add_node`/`add_edge`,
  `HybridQuery.ingest`)은 `canonicalize_pack_alias` 로 **불일치를 `ValueError` 로 거부**한다.
  한 행이 `pack` 과 truthy `pack_id` 를 동시에 갖고 값이 다를 수 없다는 것이 그 불변식이다.
- **`pack_fork`(#201)는 doc·엣지 축에서 복사 전에 폐기 별칭을 버린다.** 복사본은 새 팩
  소유이므로 fork 는 preflight 의 소스·엣지 루프에서 `canonicalize_pack_alias` **다음에**
  `strip_retired_keys` 를 부른다. 순서가 계약이다 — canonicalize 를 먼저 불러야
  "truthy `pack_id` + 다른 별칭" 이 지금처럼 Tier 1 데이터 결함으로 잡히고, strip 을 먼저
  하면 그 모순이 조용히 삼켜진다. 완화를 writer 쪽에 넣지 않는 이유도 같다: 범용 funnel 에서
  버리면 모든 호출자에 대해 fail-open 이 된다. 벡터 축의 `validate_import_records` 가 같은
  이유로 이미 같은 선택을 하고 있어, fork 는 그 선례를 doc·엣지 축에 맞춘 것이다. 자세한
  근거는 `opencrab/pack/fork.py` 모듈 docstring 의 "RETIRED ALIASES" 절에 있다.
- **`pack` 만 있고 `pack_id` 가 없는 행은 보존한다.** 모순이 아니고, 임의 속성을 그대로
  저장한다는 진입점 계약을 깰 이유가 없다. 읽는 코드가 0곳이라 무해하다.
- **증분 대조는 `pack` 을 무시한다.** 노드축은 `load.STORED_NODE_IGNORED_KEYS`(라이브 쪽)와
  `load.FILE_NODE_IGNORED_KEYS`(파일 쪽)로 뺀다. 두 상수 모두 `RETIRED_KEYS` 를 포함한다.
  청크축은 이 두 상수를 쓰지 않는다. `transform_chunk_meta` 가 파일 쪽 meta 를 만들 때
  `apply_pack_tag` 로 그 자리에서 별칭을 버리고, 비교 직전에는 `strip_retired_keys` 로
  라이브 쪽 meta 에서 뺀다. 빼지 않으면 그 키를 가진 라이브 행이 매 증분 전량 chg 로
  잡힌다.
- **노드축 증분 대조는 필터를 걸기 전에 `prepare_node` 로 원본 `props` 를 먼저
  검증한다(#379).** `STORED_NODE_IGNORED_KEYS`/`FILE_NODE_IGNORED_KEYS` 필터는 값을
  검증하지 않고 키만 뺀다. 어떤 필터 키 구성에서도 `prepare_node` 검증 단계 없이
  필터만으로 비교하면 불량 값(중첩 `properties.space` 타입 오류, 중첩
  `properties.id` 불일치 등)이 필터에 걸러진 뒤 같은 노드로 오인돼 `same` 으로
  통과할 수 있다(실제로 base 커밋의 필터 구성에서는 `id` 불일치가 우연한 키 집합
  불일치로 이미 chg 로 걸러졌으나, space 타입 오류는 실제로 통과했다: #379 재현).
  `add_node` 가 쓰는 정규화/검증 함수를 그대로 재사용해, 전체 적재라면 거부될 값이
  증분에서만 통과하는 부류를 필터 키 구성과 무관하게 막는다.
  `prepare_node` 검증에 실패하면 그 행은 `same` 후보에서 빠진다. 이 검증이 비교
  단계 이후 쓰기 시도가 어느 카운터(skip/chg/err)로 떨어지는지는 정하지 않는다.
  `prepare_node` 가 반환한 `props` 는 원본에 없어도 `id` 를 항상 채워 넣으므로,
  `FILE_NODE_IGNORED_KEYS` 도 #379 부터 `id` 를 포함한다(안 빼면 파일 쪽에만 이
  키가 구조적으로 남아 값이 같아도 매번 chg 로 어긋난다). `owner_id` 는
  `prepare_node` 가 값을 손대지 않으므로 대칭화 대상이 아니며, 기존 설계대로
  `STORED_NODE_IGNORED_KEYS`(라이브 쪽)에만 남는다: 파일이 owner_id 를 실으면
  값과 무관하게 항상 chg 로 재기록된다(#378).
- **`degree` 는 생산자가 준 값만 저장한다**(#1155). 뜻은 생산자가 적은 이웃 수이고 서버는 세지 않는다. 전에는 주지
  않은 값을 0으로 적었다. 저장된 값이 0이고 파일에 값이 없으면 증분은 같은 것으로 본다. 그 노드가 다른 까닭으로 바뀔
  때 함께 없어진다. 전량 적재(`load_nodes`)도 그것만 다른 행을 받는다. 판본 이관은 그 0을 남긴다.
- **properties 형상이 바뀌면 다음 증분 한 번은 전량 chg 다**(#279). 라이브 행의 properties 가
  파일 파생 properties 와 다르면 그 행은 chg 로 잡힌다. 그 런의 CAS 갱신이 properties 를
  전량 치환하므로 **그 다음 런은 same 으로 복귀한다.** 전량 chg 를 한 번 보는 것 자체는
  결함이 아니라 로더가 파일 상태로 되돌리는 중이라는 뜻이다. 결함은 그 다음 런도 전량
  chg 일 때다 — 증분 모드가 매 런 전량 재임베딩으로 퇴화한다. 확인 방법은 같은 입력으로
  증분을 한 번 더 돌려 same 이 복귀하는지 보는 것이다. 회귀 고정은
  `tests/test_pack_load.py` 의 `test_live_property_drift_converges_in_one_run` 이다.

  이 수렴 문장은 **그래프 노드 properties 축에만** 걸고 **그래프 CAS 쓰기와 doc 쓰기가
  성공했음을 전제**로 한다. doc 쓰기가 계속 실패하면 그래프 properties 가 수렴해도
  `doc_row_missing` 검사가 매 런 chg 를 만드는데, 그것은 doc 행 회수 축의 증상이지
  properties 드리프트의 재발이 아니다(그 축은 `test_pack_load_r12_selfheal_gates.py`).
  벡터 쓰기 실패도 같은 이유로 이 문장의 대상이 아니다. "전체 적재 상태가 한 런에
  수렴한다"로 읽으면 안 된다.

  그 재발은 관측 가능하다(#301). `load_nodes_incremental` 이 `doc_row_missing` 발동
  횟수를 지역 카운터로 세어, 그 값이 0 보다 크면 루프 종료 직후 집계 `log.warning`
  한 줄을 낸다. 이 값이 런마다 0 으로 안 떨어지면 doc 쓰기가 지속 실패 중이라는
  뜻이다. 이 신호는 `doc_row_missing` 판정 자체(이번 런 시작 시점에 doc 스토어를
  직접 읽은 사실)에서 나오고, `add_node` 가 반환하는 `res["stores"]["docs"]` 상태
  문자열에는 기대지 않는다. 그 문자열은 문서 upsert 성공 뒤 같은 try 블록의
  audit_log 실패(`log_event`)가 덮어써 오염될 수 있다(#375). 그래서 doc
  자체는 잘 써졌는데 audit_log 만 실패한 경우를 이 신호는 "doc 쓰기 실패"로
  오집계하지 않는다.

  **이 수렴은 CAS 갱신이 properties 를 전량 치환한다는 데 기댄다.** 두 백엔드 모두 properties
  열을 통째로 쓴다.
- **라이브 잔여분은 청소하지 않는다.** 읽는 코드가 없어 무해하다. 확인하고 싶으면
  실행 중인 백엔드에 대해 읽기 전용으로 센다(아래는 로컬 SQLite 예시 — 다른 백엔드·다른
  축은 같은 형태로 각자 질의해야 한다):

```sql
-- graph.db
SELECT COUNT(*) FROM graph_nodes WHERE json_extract(properties,'$.pack') IS NOT NULL;
SELECT COUNT(*) FROM graph_nodes
 WHERE json_extract(properties,'$.pack') IS NOT NULL
   AND json_extract(properties,'$.pack_id') IS NOT NULL
   AND json_extract(properties,'$.pack') <> json_extract(properties,'$.pack_id');
```

### 통일하려는 시도를 조심하라

과거에 둘을 맞추려는 시도가 반복해서 실패했다. 남아 있는 근거:

- **대사를 넓히면**: `load_edges` 가 팩 파일의 임의 속성을 엣지 props 에 병합하므로, 어떤 엣지가
  `source: "<다른 팩>"` 을 갖고 있으면 그 다른 팩의 증분이 그것을 `live_edges` 에 담고
  자기 `applied_edges` 에 없으니 stale 로 판정해 **타 팩 엣지를 지운다.**
  그리고 `graph_nodes` 는 `pack_id` 에만 인덱스가 있어 넓히면 커버링 인덱스를 잃는다.
- **doc 축만 넓히면**: `pack` 으로만 태그된 행의 doc 은 지워지는데 graph 는 `live_pack_state`
  에 안 잡혀 **영영 남는다.** 축 하나를 넓히면 그 축과 짝인 축도 같이 넓어져야 한다.
- **한쪽만 넓히면**: `incremental_finalize` 의 엣지 DELETE 는 팩 절이 좁다. 대사를 넓히고
  이 DELETE 를 안 넓히면 그 엣지가 **매 증분마다 stale 로 뽑혀 0행을 지운다** —
  조용한 과다계상이 조용한 영구 무동작이 된다. 두 술어는 **짝**이다.

### 2. `pack_live_counts()` 는 `int | None` 을 돌려준다

`None` 은 **"셀 방법이 없다"**(백엔드가 팩 단위 열거를 지원 안 함), `0` 은 **"세어 보니 없다"** 다.
다른 사실이라 섞으면 안 된다 — 종전에는 둘 다 `0` 이라 pgvector 에서 **항상 결손처럼
보였다**. 호출자는 **산술 전에 `None` 을 걸러라.** 그냥 빼면 `TypeError` 다.

벡터 단계(`available` 읽기, 모양 판별, 카운트 질의)가 예외를 내도 `vectors` 만 `None` 이고 예외 형 이름을
경고로 남긴다(#653, #749). 노드, 엣지, 문서 축은 그대로 센다. 그래프와 문서 카운트의 예외는 호출자에게
전파된다. 앞선 쓰기를 믿을 수 없게 되는 경우는 벡터 예외도 전파된다. 두 가지다. 호출자가 연 PostgreSQL 작업
단위 안이면 질의 하나의 실패가 그 트랜잭션 전체를 버리므로, 단위를 rollback 전용으로 표시하고 전파한다. 단일
SQLite 파일이나 그 수명 잠금이 바뀌었으면 동일성 검사의 예외를 전파한다.

### 3. `load_nodes_incremental(..., doc_node_spaces=)` 는 **필수**다

`live_pack_state` 가 돌려주는 `{node_id: {space, ...}}` 를 `doc_node_spaces` 로 그대로
넘겨라. 기본값을 두지 않은 것이 의도다 — 기본값이 있으면 안 넘긴 호출자에서 doc 잔재
정리가 **조용히 꺼지고** 그 사실이 어디에도 안 남는다.

이 인자가 닫는 것은 **타입 변경 잔재**다. 노드 타입이 바뀌면 새 타입 행이 저장된 뒤 구 행을
지우는데, graph 는 지워지고 doc 이 남으면 다음 실행의 `live` 조회가 새 타입만 보고 `same` 으로
끝나 **재시도조차 안 한다.** 그래서 `same` 경로에서도 이 정리가 돈다.

`incremental_finalize` 가 이 누락을 대신 잡지 못한다. 그쪽 doc 축 후보는
`set(doc_node_spaces) - bypack_node_ids` 라 **입력에 아직 있는** 노드는 후보가 아니다.
타입 변경 잔재는 정의상 입력에 있는 노드의 것이므로 이 자리에서만 걷힌다.

빈 dict 는 유효한 입력이다(대사할 doc 행이 없다는 사실). `None` 과 다르다.

`owner_id` 는 이 인자들의 대상이 아니다. 증분 대조에서 라이브 쪽에서만 빼는
`STORED_NODE_IGNORED_KEYS`(`opencrab/pack/load.py`) 의 원소이고, 어떤 노드 타입도
`owner_id` 를 스키마 필드로 선언하지 않는다(순수 시스템 스탬프 값, `write_gate.py` 의
`NODE_STAMPED`). `origin="server"` 는 인가된 `add_node` 쓰기가 실제로 실행될 때
현재 principal의 스탬프를 쓴다. `same` 행은 그 쓰기를 건너뛰므로 owner 스탬프를
자동으로 수렴시키지 않으며, 팩 소유권도 이전하지 않는다. 파일이 `owner_id` 를 실으면
파일 쪽 키가 비교에 남아 반복 `chg` 가 될 수 있다. graph 와 doc 쓰기는 원자적이지
않으므로 자동 owner 수렴은 별도 기능으로 설계해야 한다(#378).

### 3-0. 같은 id의 원문이 있으면 노드 쓰기는 벡터를 쓰지 않는다(#529, #1165)

벡터의 칸은 id마다 하나다. 노드와 원문이 같은 id를 쓰면 칸은 원문의 것이다. 노드 쓰기가 칸을 쓰면 원문의 글이
의미 검색에서 없어진다.

- `OntologyBuilder.add_node`는 임베딩하기 전에 `docs.get_source(node_id)`를 읽는다. 같은 팩의 원문이 있으면
  그래프와 노드 문서만 쓴다. 영수증의 `stores["vector"]`는
  `skipped (the source with this id owns the vector)`이고 실패가 아니다. MCP, REST, `pack_ingest`, 하네스 승격,
  주장의 상태 변경과 전량 적재가 모두 이 길을 쓴다. 노드의 이름과 속성은 키워드 검색이 찾는다.
- 이미 있는 노드를 다시 쓸 때 원문을 읽지 못하면 벡터만 쓰지 않고 `stores["vector"]`에 `error: <형 이름>`을 적는다.
  새 노드는 id의 소유 팩을 확인할 수 없으므로 어느 저장소에도 쓰지 않고 거부한다(#1401). 같은 노드를 다시 보내면 된다.
- `load_nodes_incremental`은 행을 쓰기 앞에서 스스로 확인하고 그 결과를 `add_node`에 준다. 원문을 읽지 못하면 아래처럼
  적재를 멈춘다.
- 같은 실행에서 처음 실을 원문은 빈 칸을 예약할 수 있다(#1252). 이때도 노드 영수증의 벡터 상태는
  `skipped (the source with this id owns the vector)`다. 노드의 그래프와 문서를 썼으면 노드 적재 성공이다.
  원문이 저장됐는지는 청크 적재 결과로 확인한다. 사용법과 중단 뒤 복구는 6-4절에 있다.
- 원문을 지우면 칸도 지우고, 노드가 남으면 노드의 글로 다시 쓴다([6-2절](#6-2-두-삭제-경로는-벡터를-소유-행보다-먼저-지운다640)).
- 포크의 노드 복사(`write_vector=False`)는 벡터의 칸을 확인하지 않는다. 새 노드의 소유 팩은 확인한다. 벡터를 원본에서 그대로 옮긴다.

소유 판정은 doc source의 기존 소유 술어와 같다. 비어 있지 않은 문자열 `pack_id`를
먼저 본다. 키 부재, null, false, 숫자 0, 빈 문자열에서만 문자열 `source`를 폴백으로
본다. 배열과 객체는 폴백하지 않는다. source reader가 없거나 읽기가 실패하거나 결과
형태가 손상되면 증분 적재는 해당 node write와 뒤 행의 node write 전에 멈춘다. 앞 행의
row-at-a-time 기록은 되돌리지 않는다. 단일 SQLite 모드는 일반 getter 오류를 전체 요청 키와
고정 사유 코드로 warning에 기록한 뒤 같은 예외 객체를 전파한다. 직접 JSON 디코더의 깊이 오류인
`PropertyDecodeDepthError`만 해당 노드의 err로 세고 다음 노드를 처리한다. 디코딩 뒤 검증의
`RecursionError`는 일반 getter 오류와 같은 중단 계약을 따른다. 공유 getter만 직접 디코더의
깊이 오류를 분류한다. 일반 parser는 원 `RecursionError`를 전파한다.
`decode_properties`를 거치는 판독은 디코더나 후속 검증의 재귀 오류를 기존 손상 표식으로 처리한다.
다섯 파일 `get_source`도 이 공유 계약을 따른다.
손상 JSON은 한 번만 디코딩하며 기존 손상 표식을 유지한다.

이 규칙은 새 덮어쓰기를 막는다. 앞 판이 이미 바꾼 칸은 증분 적재가 찾지 않는다. `packs audit`의
`vector_text_differs`가 세고 `packs repair-rows`(단일 SQLite)가 고친다. 다른 배치에서는 그 팩의 파일을 `load_nodes`와
`load_chunks`로 전량 적재하면 두 쪽의 칸이 모두 제 글로 돌아온다. node와 chunk phase는 현재 호출자의 순차 실행을
전제로 한다. 단일 SQLite 모드는 각 쓰기 단위에서 공통 writer lock을 잡지만 두 호출 전체를 묶지 않는다.
비공유 모드는 기존 잠금 동작을 유지한다.

**벡터의 글이 어긋난 행은 다시 적재해도 낫지 않는다(#1268).** 증분 적재는 그래프의 속성이 파일과 같은 노드를
"같음"으로 넘기고 벡터는 있는지만 본다. 저장된 글은 읽지 않는다. 노드마다 읽는 비용을 모든 적재가 내지 않게
하려는 것이다. 이름을 나중에 채우고 벡터를 다시 쓰지 않은 노드는 `packs audit`의 `vector_text_incomplete`가 세고
`packs repair-rows`가 고친다([절차](#어긋난-행의-수리-951-305)). 다른 배치에서는 위와 같이 전량 적재한다.

**쓰기에 실패하면 저장된 글과 맞지 않는 벡터를 남기지 않는다(#1358).** 저장소마다 따로 커밋하는 다섯 파일과
저장소별 PostgreSQL의 규칙이다. 단일 SQLite와 한 거래로 쓰는 PostgreSQL은 거래를 되돌린다.

- **노드와 `write_source`**는 글을 먼저 저장하고 벡터를 나중에 쓴다. 바뀐 글을 저장한 뒤 벡터 쓰기에 실패하면
  옛 벡터를 지운다. 저장된 노드의 내용이 바뀌지 않았거나 원문을 저장하지 못했으면 벡터를 남긴다.
- **청크**는 벡터를 먼저 쓰고 원문을 나중에 저장한다. 벡터를 쓰지 못하면 원문도 옛 글이므로 옛 벡터를 남긴다.
  벡터를 쓴 뒤 원문을 저장하지 못하면 저장된 원문에 맞춘다. 원문이 없으면 방금 쓴 벡터를 지운다.
  옛 원문이 있으면 그 글로 벡터를 다시 써서 의미 검색에 남긴다.
- **청크를 지워 노드에 돌려준 칸**은 노드의 글로 다시 쓴다. 개별 재시도까지 실패하면 남은 글을 지운다.
- 노드가 원문에 양보한 칸은 노드 쓰기가 건드리지 않는다. 다른 팩의 벡터도 건드리지 않는다.

적재 입력에 있는 노드와 원문의 빈 칸은 다음 증분 적재가 채운다. 도구로 쓴 노드와 원문은 입력에 없으므로 적재가
채우지 않는다. 같은 요청을 다시 보내면 채워진다. 채울 때까지는 낱말 검색으로만 찾을 수 있다.

노드와 벡터가 없는 원문도 그 팩의 것이다. 다른 팩이 그 id로 청크를 적재하거나 원문이나 새 노드를 쓰면 거부한다(#1401).
원문의 소유 팩은 `pack_id`이고, `pack_id`가 없으면 `source`다.
둘 다 없는 원문은 새 노드를 막지 않는다. 그 원문을 다시 쓰는 청크 적재와 원문 쓰기는 단일 SQLite에서만
어느 팩이든 거부한다.

읽기, 삭제나 되돌리기도 실패하면 맞지 않는 벡터가 남을 수 있다. 적재 결과의 `err`와 종료 감사 기록의 `failed`에는
처음 쓰기 실패만 센다. 청크는 같은 입력의 다음 증분 적재가 원문과 벡터를 함께 다시 쓴다. 입력을 옛 글로 되돌렸으면
전량 적재한다. 다섯 파일에서 `packs audit`는 노드의 새 본문 값이 빠지면 `vector_text_incomplete`로 경고한다.
칸의 글이 저장된 원문과 다르거나 노드 칸에 원문의 글이 남으면 `vector_text_differs`로 알린다.
새 값이 옛 글 안에 있거나 원문이 노드 id로 시작하면 놓칠 수 있다. PostgreSQL은 이 진단을 지원하지 않는다.
이때는 쓰기 경고와 영수증을 확인하고 해당 팩을 전량 적재한다. 도구로 쓴 행은 같은 요청을 다시 보낸다.

재현: `pytest tests/test_issue529_shared_vector_slot.py tests/test_issue1165_vector_slot.py tests/test_issue1358_vector_failure.py -q`.

### 3-1. `load_nodes_incremental(..., sql=)` 도 **필수**다(#424)

`sql` 은 팩 등록부 `SQLStore` 이고 `builder` 에 물린 것과 같은 인스턴스를 넘긴다. 이 함수는
진입부에서 `require_live_data`, principal 확인, `authorize(sql, principal, pack_name)` 순으로
**벡터 축 유무와 무관하게** 소유권을 확인한 뒤에야 어떤 스토어에든 닿는다. `vec=None` 이어도
마찬가지다.

이유는 `same` 판정 행이 `add_node`(행마다 인가하는 자리)를 부르지 않는데도 doc 공간 잔재 정리와
루프 뒤 구 타입 행 스윕이 삭제하기 때문이다. 인가가 벡터 접근에만 걸려 있던 때는 벡터 축이 없는
배포에서 소유하지 않은 principal 이 그 팩 노드의 doc 행을 지울 수 있었다. 인가를 분기마다 걸지
않고 진입의 한 지점에 둔 것이 의도다. 모든 분기가 그 지점을 지난다.

동작 변화: `sql` 을 생략하면(`None`) `ValueError` 이고, 소유하지 않은 principal 이면
`PackNotFoundError` 또는 `PackForbiddenError` 로 호출 전체가 스토어 접촉 전에 끝난다. 종전에는
소유하지 않은 행의 `add_node` 실패가 행 단위 `err` 로 세어지고 실행이 계속됐다. 형제 축
`load_chunks_incremental` 이 이미 이렇게 동작한다. 재현 명령:
`pytest tests/test_pack_load_r16_node_same_delete_gate.py`.

단일 SQLite 모드(#719)는 지원 삭제 저널, 그래프 쓰기 가드, BM25와 원본 FTS 및 벡터 가용성을
첫 쓰기 전에 확인한다. 각 직접 삭제 단위는 실제 연결에서 재인가하고 호출 시작 세대와 요청 팩을
검증한다. 빌더도 그 시작 세대와 로더 내부 표식을 받는다. 빌더는 임베딩 뒤 실제 단위에서
구성을 재검사하고 기존 재귀 인가를 실행한다. 기대 세대 인자만 받은 독립 빌더는 이 검사를 켜지 않는다.
활성 UOW나 원시 트랜잭션에서의 최외곽 호출은 거부한다.
비공유 모드의 진입 인가와 반환 형태는 유지한다. 호출 사이의 전체 적재 원자성은 보장하지 않는다.

같은 종류의 공백이던 `incremental_finalize` 와 `delete_pack` 은 #434 에서 닫혔다(아래 6절의 삭제 진입점 게이트).

### 3-2. `load_edges(..., replace_changed=True)` 는 같은 키, 다른 속성인 엣지를 CAS 로 교체한다(#523, #524)

종전에는 라이브에 이미 있는 엣지와 키 `(from_id, relation, to_id)` 가 같고 속성만 다른 행이
`upsert_edge` 의 `EdgeIdentityConflict` 로 err 에 셌고, 엣지 속성 수정은 증분 적재로 반영되지
않았다. 노드는 `_expected_current_digest` 로 CAS 교체되지만 엣지에는 그 경로가 없었다.

- **옵트인**: `replace_changed` 는 키워드 전용이고 기본값이 False 다. 기본값의 동작은 종전과 같다.
  증분 적재 호출자가 켠다.
- **경로**: 저장된 것과 다른 행마다 `builder.add_edge(..., replace_own=True)` 를 부른다. `add_edge` 는 평소처럼
  `current_principal()`, `authorize`, 스탬프, 끝점 소유 팩 확인, `edge_identity_conflict` 를 거친
  뒤 `upsert_edge` 를 먼저 시도한다. `EdgeIdentityConflict` 가 나면 그때서야 `get_edge_digest` 로
  현재 digest 를 읽고 `update_edge(expected_current_digest=..., owner_pack_id=팩)` 를 부른다.
  변경 없는 행은 `add_edge` 로 보내지 않는다(6-3절, #1078).
- **CAS 가 지키는 것**: `update_edge` 는 한 트랜잭션 안에서 끝점 타입, 저장된 엣지의 `pack_id` 가
  이 팩인지, 저장된 digest 가 읽은 값과 같은지를 다시 확인한다. 읽은 뒤 쓰기까지의 변경은
  잡지만 실행 시작 시점의 상태를 고정하지는 않는다.
- **거부**: 미바인딩 principal 은 `add_edge` 의 `current_principal()`(`LookupError`)이나 `load_edges`
  진입의 `RuntimeError` 로, 비소유 principal 은 `authorize` 로 거부된다. 둘 다 그래프 스토어
  호출 전에 끝난다. 단일 SQLite 에서는 `load_edges` 와 `load_nodes` 가 첫 행 전에 인가하므로 쓸 수 없는
  팩이면 행마다 err 를 세지 않고 `PackNotFoundError` 나 `PackForbiddenError` 로 끝난다(#732). 여러 팩을
  도는 호출자는 이 예외를 팩 단위로 받는다. 다른 팩 소유 엣지는 `edge_identity_conflict` 가 슬롯을 읽고 거부하므로 교체
  경로에 닿지 않는다. `pack_id` 없는 레거시 엣지, 읽은 뒤 digest 가 바뀐 엣지는
  `EdgeIdentityConflict` 로 남아 err 에 센다.
- **도중에 다시 만들어진 팩**: 단일 SQLite 에서 `load_edges` 와 `load_nodes` 는 시작할 때의 팩 세대에만
  쓴다(#732). 행 사이에 팩이 지워지고 같은 이름으로 다시 만들어지면 남은 행은 저장되지 않고 err 에 센다.
  `load_versions` 도 같다(#1001). 단일 SQLite 와 PostgreSQL 모두 그 줄에서 `pack_write_rejected` 로 멈춘다.
  지워지기만 했거나 줄 사이에 남의 팩이 됐으면 `not_found` 다.
  파일마다 `write.lock` 을 놓는 CLI `ingest` 와 `extract` 는 단일 SQLite 에서 팩을 처음 읽은 뒤에 다시
  만들어진 팩이면 남은 파일을 실패로 센다. 처음 읽을 때 거부된 팩에는 그 뒤의 파일도 쓰지 않는다. PostgreSQL 의 일반 쓰기에는 이 대조가 없다.
- **속성 전체 교체**: 교체는 저장된 속성을 파일 행의 속성으로 통째로 덮어쓴다. 파일 행에 없는
  라이브 전용 속성은 사라진다. 노드 교체와 같다.
- **같은 호출 안의 중복 키**: `normalize.REL_MAP` 이 여러 원라벨을 한 관계로 접으므로 한 파일에
  최종 키가 같은 행이 둘 이상 나올 수 있다. 첫 행만 교체 후보이고 뒤 행은 종전처럼 충돌을
  err 로 드러낸다. 그렇지 않으면 두 행이 실행마다 서로를 교체한다.
- **반환과 카운터**: 반환은 종전과 같은 `(ok, skip, err)` 세 값이다. 교체 행은 ok 에도 센다.
  `counters=Counter()` 를 넘기면 `counters["replaced"]` 에 교체 건수가 더해지고, 교체가 있으면
  요약 한 줄을 출력한다.
- **노드와 엣지의 순서**: 같은 실행에서 노드 적재를 먼저, 엣지 적재를 뒤에 둔다. `update_node` 와
  `reclassify_node` 는 인접 엣지의 타입 스냅샷을 같은 트랜잭션에서 다시 쓰므로, 뒤이은 엣지
  교체는 새 끝점 타입으로 digest 를 읽는다. `applied` 는 쓰기 전에 키를 담으므로 교체했든 실패했든
  `incremental_finalize` 가 그 엣지를 지우지 않는다.
- **#524, 갱신 메서드의 인가 계약**: `update_edge` 와 `update_edges_batch` 는 저장소 계층이라
  principal 이나 등록부를 읽지 않는다(`upsert_edge`, `delete_edge`, `update_node` 와 같다). 팩 쓰기가
  단건 `update_edge` 에 닿는 길은 `OntologyBuilder.add_edge(replace_own=True)` 하나이며, 호출 앞에
  최상위 `authorize` 문장이 있다. 팩 쓰기가 `update_edges_batch` 를 부르는 곳은 없다. 다른 호출자는
  `owner_pack_id` 에 대해 `write_gate.authorize` 를 먼저 불러야 한다. `tests/test_edge_update_gate_guard.py` 는 두 이름을 가리키는 프로덕션 참조가
  허용표 밖에 있거나 빌더 안의 참조가 `authorize` 뒤에 있지 않으면 실패한다. 한계가 둘 있다.
  실행 중에 조립한 이름은 정적 검사로 볼 수 없고, 패키지 밖 호출자는 이 문서 계약으로만
  묶인다.

재현 명령: `pytest tests/test_pack_load_r19_edge_replace.py tests/test_edge_update_gate_guard.py -q`.

### 3-3. 엣지와 양 끝 노드는 한 팩에 있다 (#148, #353, #696)

엣지는 자기 팩의 노드 둘만 잇는다. 끝 노드가 다른 팩의 것이면 쓰기를 거부한다. 조회는 양 끝을 모두 읽을 수 있는 엣지만 돌려주므로, 저장해도 그 팩만 읽을 수 있는 독자에게는 보이지 않는다.

- 거부 문장은 요청이 적은 끝 노드의 id와 해소 방법을 알린다. 이 팩의 노드를 쓰거나, 양 끝 노드가 모두 있는 팩에서 그 엣지를 쓴다. 같은 엣지를 다른 팩이 소유하면 그 팩만 다시 쓸 수 있다고 알린다. 다른 팩의 id는 적지 않는다(#143). 자기 팩이 여럿이면 `ontology_get_node`로 그 노드의 팩을 본다.
- 적재기는 이런 행을 건너뛰고 센다. 요약의 사유는 `신원 충돌`이다.
- 소유 팩이 없는 옛 노드는 끝점이 될 수 있다.
- 판정은 `OntologyBuilder.add_edge`가 한다. 단일 파일의 그래프 저장소는 쓰기 단위 안에서 한 번 더 보고, 어긋나면 그 단위를 되돌린다.
- 한 팩 안에서 노드를 먼저 적재하면 서로 다른 엣지의 순서는 상관없다. 출발, 관계, 도착이 같은 행은 첫 행이 남는다(3-2).
- `id_map`은 저장소에 없거나 저장된 공간으로 정하지 못하는 끝점의 공간을 풀 때만 쓴다([표](#엣지의-끝점은-저장소에서-먼저-찾는다-1048)). 여러 팩의 적재가 같은 `id_map`을 나눠 써도 소유는 바뀌지 않는다.
- #148 이전에 저장된 팩 사이의 엣지는 지우지 않는다. `packs audit`의 `edge_endpoint_owner_differs`가 센다. 다섯 파일의 `packs backfill-pack-id`는 노드와 엣지의 소유를 따로 채우므로 이런 엣지를 만들 수 있다. 단일 파일은 새로 생기면 적용을 거부한다.

재현: `pytest tests/test_edge_owner_696.py -q`.

### 4. 앵커 판정은 **한 곳에서만** 정의한다

Python 술어와 SQL 조각을 같은 정의에서 낸다. 두 벌로 두면 갈린다. 두 함정이 실측됐다.

- SQLite `LIKE` 는 ASCII 대소문자를 **무시**한다. `LIKE 'dataset:%'` 는 `DATASET:x` 를 앵커로
  보고 Python `startswith("dataset:")` 는 안 본다. 그러면 graph 는 삭제 후보인데 doc 은
  제외돼 두 축이 갈린다. **`GLOB 'dataset:*'` 을 써라.**
- `json_extract(...) <> 'title-backfill'` 은 키가 없을 때 NULL 비교라 **UNKNOWN** 이 되고
  그 행이 통째로 빠진다. 라이브 doc 노드에는 `created_by` 가 없으므로 이 형태를 쓰면
  후보가 전량 사라진다. **`COALESCE(..., '')` 로 감싸라.**

재현: 같은 node_id 격자(`dataset:` · `DATASET:` · `DaTaSeT:` · `created_by` 없음)를 두 구현에
태워 판정이 일치하는지 본다.

### 5. `_vec_meta_update`는 메타데이터를 **치환**한다

텍스트가 그대로인 청크는 임베딩을 두고 메타데이터 열만 통째로 바꾼다. 병합이 아니므로
청크 스키마가 줄어 없어진 옛 메타 키가 남지 않는다. 요청 팩이 소유한 행이 없으면 `False`를
돌려 호출자가 재임베딩으로 우회하게 한다.

재현: `tests/test_pack_load.py`의 `_vec_meta_update` 시험.

### 6. 다섯 파일과 PG의 `delete_pack`은 재개 저널로 부분 삭제 상태를 식별한다(#327)

이 절의 축별 재개와 파일 저널 설명은 다섯 파일과 판본 표가 없는 PostgreSQL 경로에 적용한다. 단일 공개 원자 삭제는 앞의 단일 SQLite 운영자 팩 삭제 절을 따른다. 비공개 단일 legacy 헬퍼는 기존 외부 저널을 유지한다.

판본을 설치한 PostgreSQL에서는 판본이 없는 팩도 팩 행을 `FOR UPDATE`로 잠근다. 삭제 표식은 현재 트랜잭션에서만 유효하다. 삭제는 재인가 전에 읽은 팩 세대만 지운다. 그 사이에 같은 이름으로 다시 만든 팩은 `PackNotFoundError`로 남긴다. 판본 이력과 적재 기록, 구성 행과 팩 등록부를 같은 연결에서 지운다. 벡터는 판본 보호를 설치한 모든 컬렉션에서 지운다. 지운 뒤 팩 소유 행, 노드 문서, 원문 무결성 행과 벡터가 남았는지 확인한다. 한 단계라도 실패하거나 행이 남으면 전부 되돌린다. 기록 시계와 `record_tx`는 보존한다. 외부 저널을 새로 만들지 않는다. 기존 저널과 재개 요청은 거부한다. 판본 표가 일부만 있으면 축별 삭제로 넘어가지 않고 거부한다. 설치와 복원은 [이관 안내 12절](migrations.md#12-postgresql-판본-설치와-복원)을 따른다.

다섯 파일과 PG의 `delete_pack`은 graph, doc, vector 스토어를 따로 커밋한다. 크로스 스토어 단일
트랜잭션이 없다. 중간에 죽으면 일부 축만 지워진 채 남는데, `opencrab/pack/delete_journal.py`
가 그 상태를 원자적 파일(임시파일 + fsync + `os.replace`)로 기록하고 다음 실행이 읽어 판단하게 한다.

**계약은 명시-확인 전용이다. 자동 재개는 없다.**

1. 재실행이 기존 저널을 보면 **기본은 탐지·보고뿐**이다 — 어느 스토어도 건드리지
   않고 `DeletePackJournalPending` 을 던진다. 예외 메시지에 축별 done/pending 상태,
   라이브 카운트, 창(window) 경고(저널 생성 이후 새 콘텐츠가 들어왔을 수 있고 재개는
   그것도 지운다)를 담는다.
2. 운영자가 그 보고를 보고 `resume=True` 를 명시해야만 완주한다.
3. `resume=True` 라도 팩 동일성 부정 신호(저널 생성 시점 스냅샷 대비 `created_at`
   불일치)가 있으면 `DeletePackJournalConflict` 로 거부한다. 일치는 증명이 아니므로
   통과 증거로 쓰지 않고, 불일치만 확실한 부정 신호로 차단에 쓴다. 레지스트리 행이
   사라진 팩은 이 검사에 닿기 전에 소유권 게이트(아래)가 `PackNotFoundError` 로
   거부한다(#434, 종전에는 이 자리가 `DeletePackJournalConflict`).
4. 저널이 찢어져 파싱할 수 없으면 "없음"으로 접지 않고 `DeletePackJournalCorrupt` 를
   던진다.

축 값의 재실행 여부는 **`done` 플래그로만** 판정한다 — `count`/`clean` 이 채워져
있어도 그것을 "이미 실행됨"의 근거로 쓰지 않는다. 그래프·doc 삭제 루프는 개별 노드
실패를 삼키고 계속 진행하는 축이라, 정상 종료해도 `count>0` 인 채로 일부만 지워졌을
수 있기 때문이다(`any_doc_failed`/`any_graph_failed` sticky 플래그가 그 실패를
`done=False` 로 승격한다).

벡터 축은 세 갈래로 갈린다 — `_delete_pack_vectors()` docstring 참고: 백엔드 모양
자체가 없으면(구조적 미지원) 즉시 `done=True`, 모양은 있는데 `available=False`면
(연결·초기화 실패) 재시도 대상으로 `done=False`, `available=True`면 기존 kind 기반
삭제를 실행하고 확인 결과로 `done` 을 정한다. 가용한데 코드가 모르는 모양이면 지우지 않고
미확인(`done=False`)으로 남긴다(#361).

축 실행 순서는 `node_twin_loop`, `vectors`, `doc_node_extra_and_sources`, `graph_nodes` 다(#640).
벡터를 그 소유 행(노드 벡터는 그래프 노드, 청크 벡터는 doc_sources 행)보다 먼저 지운다.
`vectors` 가 done 이 아니면 `doc_node_extra_and_sources` 축은 doc_nodes 만 지우고 doc_sources 는
남기며 done 이 되지 않는다. `graph_nodes` 축은 `node_twin_loop` 과 `vectors` 가 모두 done 일 때만
진입한다. 그래서 `vectors` done 은 이번 시도에서 확인하지 못한 것이 없고 확인된 생존 벡터도
없다는 뜻이다. 세부와 불가피 조건은 아래 6-2절에 있다.

**삭제 진입점의 소유권 게이트(#434).** `delete_pack` 과 `incremental_finalize` 는 키워드
전용 필수 `sql`(등록부 `SQLStore`)을 받고, 진입에서 `require_live_data`, 바인딩된
principal 확인, 소유권 검사 순으로 건 뒤에야 잠금 파일, 저널, 스토어에 닿는다.
`incremental_finalize` 는 쓰기 진입점과 같은 `write_gate.authorize`(ready 만)를 쓴다.
`delete_pack` 은 `write_gate.authorize_delete` 를 쓰고 잠금을 잡은 뒤 저널을 읽기 전에
한 번 더 부른다. 소유자는 팩 상태와 무관하게 지울 수 있다. `creating`/`partial` 팩의
잔재를 회수하는 운영자 경로이기 때문이다. 비소유자는 공개 여부와 무관하게 미완성 팩의
존재를 알 수 없고(`PackNotFoundError`) ready 팩도 지우지 못한다. 검사 뒤 소유권이
바뀌는 창은 청크 로더와 같은 의도한 모서리다. 재현: `pytest tests/test_pack_delete_gate.py -q`.

**완료 정리(#682).** 한 호출이 정상 종료하면서 네 축을 모두 `done` 으로 두면 `delete_pack` 은
반환 전에 `clear_journal()` 로 저널을 지운다. 새 삭제와 `resume=True` 재개 모두 같다. 그래서 "삭제
뒤 재적재" 로더는 같은 팩을 다시 `resume` 없이 지운다. 축 하나라도 `done` 이 아니면 저널을 남긴다.

- 판정은 `delete_journal.is_complete()` 하나로 한다. 축이 빠졌거나 `done` 이 정확히 `True` 가
  아니거나 `schema` 가 정수 1이 아니면 미완료다.
- 판정 대상은 이번 호출이 끝난 뒤의 저널이다. 모든 축이 `done` 인 저널로 진입해 재개해도
  이번 호출이 축 하나를 끝내지 못하면 저널을 남긴다.
- 진입에서 읽은 저널은 모든 축이 `done` 이어도 위 1~4를 따른다(기본 보고, 명시 재개). 재개
  도중 죽은 저널도 드리프트로 다시 들어간 축의 이전 `done` 이 남아 모든 축이 참일 수 있다.
  그래서 완료로 접지 않는다.
- 정리는 호출 전체를 감싸는 팩 삭제 잠금 안에서, 저널 잠금 아래 `unlink` 한 번으로 한다. 같은
  팩의 다른 삭제는 중간 상태를 보지 못한다. 다섯 파일 백업도 저널 디렉터리를 같은 저널 잠금
  아래에서 복사한다.
- 마지막 축 커밋과 `unlink` 사이에 죽으면 완료 저널이 남는다. 다음 호출은 그것을 보고하고
  `resume=True` 가 완주하며 정리한다. 재개할 축이 없으므로 재개 가능성을 잃지 않는다. 같은 이유로
  `unlink` 뒤 디렉터리 fsync 는 하지 않는다.
- 정리가 `OSError`(잠금 대기 초과 포함)로 실패하면 이미 커밋된 삭제 결과를 그대로 반환하고 경고를
  남긴다. 남은 완료 저널은 위와 같이 처리한다.
- 이 수정 이전에 남은 완료 저널도 같다. 그 팩의 다음 삭제는 Pending 을 보고하고 `resume=True` 한
  번이 정리한다. 다만 위 3번의 동일성 검사는 그대로라, 등록 행의 `created_at` 이 저널의 스냅샷과
  다르면 `resume=True` 도 `DeletePackJournalConflict` 로 거부한다. 다섯 파일 `delete_pack` 은 등록 행을
  지우지 않으므로 삭제 뒤 재적재만으로는 이 경우가 생기지 않는다. 삭제 잠금 파일
  (`delete-pack-<slug>.lock`)은 flock 대상이라 그대로 남는다(#639).

재현: `pytest tests/test_delete_pack_journal_clear.py -q`.

다섯 파일과 PG의 외부 저널 계약은 다른 쓰기 진입점의 저널 펜스와 동일 이름 재생성의 세대 구분을 다루지 않는다. 단일 공개 원자 삭제는 시작 세대를 검증하고 종료하며 재개 호출을 거부한다.

재현: `tests/test_delete_pack_journal.py` 전량 통과(크래시 시점 3종: doc 축 커밋 직후·
graph 축 커밋 직후·저널 쓰기 도중 SIGKILL) — `pytest tests/test_delete_pack_journal.py -q`.

### 6-1. `incremental_finalize` 는 doc 행을 먼저 지우고, doc 행을 다 지운 노드만 그래프에서 지운다(#636)

`incremental_finalize`는 문서 행(`doc_nodes`), 벡터, 그래프 노드, 청크 원문, 엣지 순으로 지운다.
문서 행 하나라도 끝내 지우지 못하면 그 노드를 이번 실행에서 그래프에 남긴다. 건너뛴
노드 수는 경고 한 줄로 남기고 반환 dict 의 `delete_deferred` 에 센다. `node_del` 은 실제로 지운
그래프 노드 수다. `delete_node_doc` 의 반환 False 는 지울 행이 없었다는 뜻이라 실패로 세지 않는다.

단일 SQLite는 문서 행, 그래프 노드, 엣지를 단계별로 묶어 지운다(#1347). 한 묶음은 최대 256건이다.
쓰기 잠금을 잡은 때부터 시간을 잰다. 저장소 구성과 팩 세대 검사, 인가 시간도 포함한다.
한 건을 처리할 때마다 0.5초가 지났는지 확인한다. 지났으면 묶음을 끝내고 쓰기 잠금을 놓는다.
한 건의 처리나 커밋에 걸리는 시간까지 제한하지는 않는다.
마감의 여러 쓰기 단위에서 잠금을 쥔 시간이 합쳐서 0.5초에 이르면 다음 단위 앞에서 0.12초 쉬어
다른 쓰기가 잠금을 잡을 기회를 준다. 호출자가 이미 쓰기 잠금을 쥐고 있으면 쉬지 않는다.
세 단계에서 처리한 건수를 합쳐 2,000건마다 `…삭제(증분) 2000`처럼 진행을 알린다.
재시도한 건은 한 번만 센다.
다섯 파일과 PostgreSQL에서는 이 세 단계의 삭제를 한 건씩 처리한다.

종전 순서(그래프 먼저)는 doc 삭제가 실패하거나 두 단계 사이에서 프로세스가 멈추면 그래프 노드 없이
doc 저장소에만 남은 행을 만들었다. 그 행은 노드 BM25 결과로 나오고, canonical 은 `node_not_found`
를, `ontology_get_node` 는 `found: false` 를 낸다. 지금 순서에서는 이 함수가 그런 행을 만들지 않는다.
범위는 `live_pack_state` 가 이 팩의 비앵커 doc 행으로 읽는 행이다. 이 팩 태그가 없는 doc 행과
doc 속성으로만 앵커인 doc 행은 종전처럼 이 단계가 보지 못한다. 그래프 행만 앵커이거나 그래프 행의
소유가 다른 팩인 노드의 doc 행은 doc 축 후보로 읽히지만 6-2절의 현재 상태 재판정이 보호해 지우지 않는다.

지금 순서에서 멈추면 doc 행이 없거나 일부만 남은 그래프 노드가 남을 수 있다. 그 노드는
`ontology_get_node` 로 찾히고 canonical 도 resolved 다. 같은 입력으로 다음 증분을 돌리면
`live_pack_state` 가 그래프 노드와 남은 doc 행을 다시 읽어 삭제 후보로 잡고 지운다. 그 노드가 입력에
다시 들어오면 `load_nodes_incremental` 의 doc 행 유실 회수가 doc 행을 다시 쓴다.

같은 입력에서 그래프 노드 삭제가 매번 거부되는 후보에는 이 회수가 듣지 않는다. 다음 실행도 같은
거부를 되풀이하므로, doc 행과 슬롯 없는 그래프 노드가 그대로 남는다. 마감은 이 경우에도 순서를 바꾸지
않는다. 그래프 먼저 순서는 위의 그래프 노드 없는 doc 행을 다시 만들기 때문이다. 대신 첫 삭제 전의 현재
상태 재판정(6-2절)이 그런 거부를 예측해 그 후보의 doc 행과 슬롯도 지우지 않는다. 그 예측에는 속성 중첩
깊이에 따른 거부가 들어 있다(#750). 빈 타입이나 빈 id 에 대한 그래프 삭제의 거부는 재판정이 예측하지
않는다. 지원하는 노드 쓰기가 모두 그런 행을 거부하기 때문이다(#752, `tests/test_finalize_result.py`). 원시 SQL
이나 옛 데이터로 이미 있는 그런 행은 doc 행과 슬롯만 지워질 수 있다. 그때 그래프 삭제의 거부는
`delete_failed` 로 나타난다.

doc 삭제가 실패해 그래프에 남긴 노드도 이번 실행의 벡터 단계와 엣지 정리는 받는다. 벡터 단계는 doc
축 다음, 그래프 노드 삭제 앞에 있다(6-2절). 그 단계의 벡터 고아 정리는 입력 노드와 입력 청크 어느 쪽
id 도 아닌 벡터를 지운다. 스냅샷 앵커와 재판정 시점의 남는 id(6-2절의 R)의 벡터는 뺀다. R 은 doc
삭제 전에 정하므로, doc 삭제만 실패한 일반 후보는 R 에 들지 않는다. 그 id 가 입력 청크 id 가 아니고
재판정이 남긴 같은 id 의 청크 원본 행도 없으면 고아 정리가 그 슬롯을 지운다. 입력 청크 id 이면
고아 후보가 아니므로 슬롯은 남은 청크 원본을 따라 남는다. 재판정이 남긴 청크 원본 행이 있으면 그 id 는
R 에 들므로(6-2절, #762) 슬롯이 그 원본을 따라 남는다. 어느 쪽이든 그래프 노드 삭제만 건너뛴다. 엣지 정리는 이 팩 소유이고 이번 적재가 반영하지 않은 엣지를 지운다. 반영
엣지가 0건이면 정리 전체를 건너뛴다.

BM25 쪽 제외 시점은 색인 경로마다 다르다. SQLite 노드 색인(#541)의 검색은 대기 키를 건너뛰고 doc 행이
실제로 있는지 확인하므로 커밋된 doc 삭제를 바로 반영한다. 그래서 그 경로에서는 BM25 쪽 제외가 그래프
노드 삭제보다 먼저 일어난다. 메모리 색인 경로의 검색은 재구성 전까지 기존 캐시를 쓴다. 그 경로에서는
지운 노드가 재구성 전까지 BM25 결과에 남을 수 있고, 그래프 노드까지 지운 뒤라면 canonical 이
`node_not_found` 를 낸다. 이 일시 창은 이 순서와 무관한 기존 동작이며 영속 잔재를 남기지 않는다.

이 경로에는 재개 저널이 없다. 다섯 파일과 PG의 `delete_pack` 저널은 지울 행 목록이 아니라 팩
동일성과 축 상태를 기록한다. 중단 뒤에는 운영자의 `resume=True`를 요구한다. 단일 공개 원자 삭제는 외부 저널 없이 커밋하거나 롤백한다. 증분 마감은 정기
재인입이 사람 없이 부르고, 삭제 후보를 매 실행 입력과 라이브 상태의 차이로 다시 정한다. 지난
실행이 지우려던 행이라도 이번 입력에 다시 들어왔으면 지우면 안 된다. 그래서 저장소에 남은 행 자체를
다음 실행이 다시 읽는다.

삭제 상한과 재실행(#1435, #1446): 노드, 청크, 비앵커 doc 행이 있는 노드 id 가운데 하나라도 30%를 넘게 지우게 되면
마감이 첫 삭제 앞에서 멈춘다. 라이브가 있는데 노드나 청크 입력이 0건이어도 멈춘다. 앞 단계가 저장한 새 행은 남는다.
증분 노드와 청크 단계는 첫 쓰기 앞에, 멈춘 마감은 멈출 때 그때의 분모를 감사 기록에 남긴다. 다음 적재는 남긴 수와 지금 수
가운데 작은 쪽을 쓴다. 그래서 적재가 어디서 끊기거나 멈춰도 같은 입력을 다시 돌리면 처음과 같은 비율로 판정한다. 한 적재의
모든 단계에는 같은 라이브 스냅숏을 준다(6-4절의 예).

- 운영자는 오류 문장의 후보 수와 분모를 보고 팩, 파일의 누락과 잘린 조각을 확인한다. 끝에 "분모는 앞서 끊기거나 멈춘
  적재의 수다"가 있으면 마감하지 못한 적재를 다시 돌린 것이다. 자동으로 다시 돌려도 풀리지 않는다.
- 입력을 고쳐 세 비율이 모두 30% 이하가 되면 그대로 다시 적재한다. 끊긴 적재의 잘못된 입력이 넣은 행도 지울 후보다. 그런
  행이 많으면 고친 입력도 멈춘다. 지울 범위가 맞을 때만 `--force-delete` 로 지운다.
- **마감하지 않는 적재**는 `load_nodes_incremental`과 `load_chunks_incremental`에 `append_only=True`를 준다. 분모를 남기지
  않는다. 빠뜨리면 뒤의 마감이 옛 분모로 세어 멈출 수 있다. 마감할 적재에 주면 끊겼을 때 보호가 없다. 라이브러리를 이
  인자가 없는 판으로 되돌릴 때는 이 인자를 주는 호출자를 먼저 되돌린다.
- 끝까지 간 마감이 `pack_load_end` 를 남기며 앞선 분모를 끝낸다. `force_delete=True` 도 같다. 지우다 끊긴 마감, 더하기 전용
  적재, 전량 적재와 판본 이관은 끝내지 않는다. 같은 이름으로 다시 만든 팩에는 옛 분모를 쓰지 않는다. 등록 시각의
  초까지 본다. 시계가 뒤로 가도 기록의 순서를 지킨다.
- 끊긴 뒤 다른 길로 늘린 행은 분모에 들지 않는다. 전량 적재로 채운 팩의 다음 증분 적재는 옛 분모로 세어 멈출 수
  있다. 마감의 `pack_load_end` 가 유실됐을 때(`적재 감사 기록 유실(...) step=finalize event=pack_load_end`)도 같다. 둘 다
  지우지 않는 쪽이다. 지울 범위를 확인하고 `--force-delete` 로 한 번 끝내면 풀린다.
- 이 보호는 감사 기록에 기댄다. 분모를 남기지 못하거나 앞선 기록을 읽지 못하면 그 단계는 첫 쓰기 앞에서 예외를 낸다. 앞
  단계 없이 마감만 부른 적재의 멈춤은 `pack_load_blocked` 한 줄에만 남는다. 그때 "멈춘 사실을 기록하지 못했다"가
  나오면 다음 마감이 지금 수로 세어 지울 수 있다. 자동 재실행을 멈추고 입력을 먼저 확인한다.
- 적재 도중에 있던 노드가 판본의 논리 대상이 되고 마감 전에 끊기면, 남긴 수에는 그 노드가 들어 있다. 다시 돌린 적재의
  비율이 그만큼 낮다.

재현: `pytest tests/test_incremental_retry.py -q`.

삭제 도중에 끊긴 재실행: 같은 입력과 같은 `force_delete` 로 다시 돌릴 때,
이 함수의 삭제 말고는 두 실행 사이에 이 팩의 라이브 행(앵커 포함)과 그 속성이 바뀌지 않으면 삭제 후보
비율은 첫 실행 이하다. 각 비율의 집계 집합(노드 id, 청크 id, 비앵커 doc 행이 있는 노드 id)에서는 삭제
후보 id 만 빠지기 때문이다. doc 행이 일부 공간에 남은 노드 id 는 doc 비율의 분자와 분모에 함께 남는다.
그 전제가 깨지면 재실행이 비율 핀에 걸려 삭제 전에 멈출 수 있다. 예를 들어 앞선 적재가 입력에 남은
노드를 앵커로 바꾸면 doc 비율의 분모가 줄고, 앵커가 사라지면 노드 비율의 분모가 준다. 그때 남는 것은
위의 그래프 노드 쪽 상태이며 doc 전용 행이 아니다. 회수는 운영자의 `--force-delete` 판단에 맡긴다.

벡터 축의 순서와 실패 처리는 6-2절이 정한다. 그래프 노드를 지운 뒤 벡터를 지우던 종전 창은 그 절의
순서로 닫혔다(#640).

재현: `pytest tests/test_pack_load_r20_finalize_doc_first.py -q`(doc 삭제 실패 주입, 저장소 변경
호출의 모든 지점에서 중단 주입과 재실행 회수, 대조군).

### 6-2. 두 삭제 경로는 벡터를 소유 행보다 먼저 지운다(#640)

벡터의 소유 행은 노드 벡터에는 그래프 노드이고 청크 벡터에는 doc_sources 행이다. 예전에는
`incremental_finalize` 와 `delete_pack` 이 소유 행을 먼저 지우고 벡터를 나중에 지웠다. 그래서 두 단계
사이에서 멈추거나 벡터 삭제가 실패하면 소유 행 없는 벡터가 남았다. 하이브리드 질의의 벡터 레그는 소유
행을 확인하지 않고 그 행을 내고, canonical 은 `node_not_found` 를, `ontology_get_node` 는
`found: false` 를 낸다.

**계약.** 두 함수는 어느 지점에서 멈추거나 벡터 삭제가 실패해도, 이 팩의 `pack_id` 로 태그된 벡터
가운데 id 가 그래프 노드 id 도 doc_sources id 도 아닌 행을 새로 만들지 않는다. 아래 "벗어나는 조건"은
예외다. 반대쪽 상태(벡터 없는 그래프 노드, 벡터 없는 doc_sources 행)는 허용한다. 그 행은 벡터 레그에
나오지 않고 다른 레그에서는 정상으로 해석되며 다음 실행이 다시 후보로 잡는다. 이 계약은 벡터 레그의
`node_not_found` 결과를 모두 없애지 않는다. 청크 벡터와 아래 공유 id 슬롯은 종전처럼 그래프 조회에서
`node_not_found` 를 낸다.

**백엔드 갈래.** `incremental_finalize`와 다섯 파일 및 PG의 `delete_pack`은 `_vec_mode()`로 벡터 백엔드를 가른다. 단일 공개 원자 삭제는 실제 SQLite 메타데이터와 공유 저장소 구성을 검증한다. `available` 이 참이면 `ready`,
가용하지 않고 모양(`_vec_shape`)이 없으면 `absent`(벡터 저장소 없음), 모양이 있으면 `unavailable`,
`available` 읽기가 예외면 `available-unknown`, 모양 판별이 예외면 `shape-unknown` 이다. 뒤의 세 갈래는
벡터 삭제를 확인할 수 없다는 뜻이다.

**`incremental_finalize`.** 순서는 안전핀, 현재 상태 재판정, doc 축(6-1절), 벡터 단계, 그래프 노드 삭제,
청크 원본 삭제, 지운 청크의 칸 다시 쓰기(#1165), 엣지 정리다.

**현재 상태 재판정(#724, #725, #728).** 후보는 `live_pack_state` 스냅샷으로 정한다. 안전핀 비율도 이
후보로 계산한다. 첫 데이터 삭제 전에 마감은 노드 후보, doc 축 후보, 청크 후보, 벡터 고아 후보(스냅샷
벡터 id 에서 입력 노드 id 와 입력 청크 id 를 뺀 것)의 현재 그래프 노드 행을 팩 술어 없이 한 번 읽는다.
입력 노드 보류 id 가 아닌 청크 후보의 현재 청크 원본 행과, 청크 후보가 아닌 벡터 고아 후보의 현재 청크
원본 행도 팩 술어 없이 읽는다(#762).

- 노드 후보는 아래 순서에서 처음 맞는 사유 하나를 받는다. 현재 행이 없으면 사유가 없다.
  `props_unreadable`(속성 해석 실패), `anchor`(현재 행이 앵커), `type_changed`(스냅샷 타입 행이 없다),
  `owner_conflict`(스냅샷 타입 행의 `pack_id` 가 요청 팩이 아니다), 그리고 단일 모드에서만 그래프
  저장소의 `node_delete_refusal()` 이 내는 `owner_conflict` 나 `owner_unreadable` 이다. 이 메서드는
  `delete_node` 가드와 같은 행과 같은 해석기로 판정하고 데이터를 쓰거나 rollback 상태를 바꾸지 않는다.
  쓰기 권한은 여전히 실제 삭제 단위의 세대 검증, 재인가, 가드가 정한다. 여기까지 사유가 없는 후보는
  인접 엣지(`from_id` 나 `to_id` 가 그 id) 가운데 속성을 해석하지 못하는 행이 있으면 `owner_unreadable`
  을 받는다. 다섯 파일과 PG 의 그래프 삭제도 그런 엣지가 있으면 노드 삭제를 거부한다. 단일 모드는
  가드가 같은 상태에 먼저 같은 사유를 낸다. 그래도 사유가 없고 입력 청크 id 인 후보는 현재 청크 원본
  행(id 기준, 팩 술어 없음)이 없으면 `input_chunk_missing` 을 받는다. 그 슬롯은 입력 청크 id 라서 두 벡터
  삭제에서 빠지므로, 그래프 노드를 지우면 소유 행 없이 남기 때문이다. 같은 입력의 다음 실행은 청크
  적재가 원본을 다시 쓴 뒤 그래프 노드를 지운다.
- 속성 해석은 실제 그래프 삭제와 같은 해석기(`decode_properties`)로 한다. 중복 키 문자열, 객체가 아닌
  값, 드라이버가 디코딩한 리스트는 해석 실패다. PG 드라이버가 `None`으로 읽는 JSONB `null`도 손상이다.
  쓰기 경로는 객체만 저장한다. 빈 객체로 읽으면 소유 정보가 사라진 사실을 숨긴다.
  범위 없는 관계 조회는 기준 노드 행이 없을 때만 그 노드의 속성 검사를 생략한다.
- 해석에 성공해도 값의 중첩 깊이와 판독 지점의 Python 스택 깊이와 고정 여유분의 합이 재귀 한도에
  닿으면 해석 실패로 본다. 노드 행이면 `props_unreadable`, 인접 엣지면 `owner_unreadable` 이다. 해석기는
  중첩 한 단마다 프레임 하나를 쓰고, 실제 그래프 삭제는 재판정보다 깊은 호출 지점에서 같은 해석기를
  부른다. 그래서 이 판정이 없으면 재귀 한도 근처의 깊이에서 재판정은 통과하고 삭제는 실패해, doc 행과
  슬롯 없는 그래프 노드가 남는다(#750). 중첩 깊이는 반복문으로 센다. 판정은 보존 쪽으로만 갈린다. PG
  드라이버가 디코딩한 값은 실제 삭제가 다시 해석하지 않으므로 이 판정은 과보호만 낳는다.
- 노드 후보가 아닌 doc 축 후보는 현재 그래프 행이 있을 때만 `props_unreadable`, `anchor`,
  `owner_conflict`, `added_after_snapshot` 순서로 사유를 받는다.
- 사유를 받은 id(보호 id)는 doc 축, 벡터 고아 정리, 그래프 노드 삭제에서 모두 빠진다. 보호 id 마다
  첫 데이터 삭제 전에 경고 한 줄(팩 이름, 노드 타입, 전체 id, `reason=` 사유 코드)을 남긴다. 같은 id 의
  청크 원본과 이 팩 엣지는 각자의 후보 규칙을 따른다.
- 남는 id 는 두 종류다. 하나는 현재 그래프 행이 있고 이번 실행의 그래프 삭제 대상이 아닌 id 다(보호 id
  포함). 그 슬롯은 남는 그래프 노드가 소유한다. 다른 하나는 이번 실행이 지우지 않는 현재 청크 원본 행의
  id 다. 아래 원본 보류 id 와, 청크 후보가 아닌 벡터 고아 후보 가운데 현재 원본 행이 있는 id 가 여기
  든다. 그 슬롯은 남는 원본이 소유한다. 벡터 고아 정리는 남는 id 를 모두 뺀다. 청크 벡터 삭제는 원본을 지울
  청크의 슬롯을 지우므로, 원본이 남는 id 만 뺀다(아래 "지운 청크의 칸"). 보호 id 와 원본 보류
  id 가 아닌 남는 id 는 공유 id 의 정상 경우라 경고하지 않는다. 아래 공유 슬롯 회수는 정상 다른 팩
  원본만으로 남는 id를 별도로 판정한다.
- 입력 노드 보류 id 는 입력 노드 id 인데 현재 그래프 행이 없는 청크 후보다. 그 슬롯은
  두 벡터 삭제에서 빠진다. 마감은 벡터 갈래와 무관하게 원본도 지우지 않고 첫 데이터 삭제 전에 경고 한 줄(팩 이름, `chunk`,
  전체 id, `reason=input_node_missing`)을 남긴다. 그 슬롯은 입력 노드가 다시 쓸 자리라서
  원본과 함께 지우지 않는다. 같은 입력의 다음 실행은 노드 적재가 그래프 행을 다시 쓴 뒤 원본을
  지우고 슬롯을 노드의 글로 다시 쓴다. 스냅샷 앵커 id 도 노드 입력에 남아 있으면 이 규칙을 따른다. 사라진 앵커의 원본과 슬롯을 함께
  지우는 것은 그 id 가 노드 입력에도 없을 때다.
- 원본 보류 id(#762)는 입력 노드 보류 id 가 아닌 청크 후보 가운데 현재 원본 행이 있고 그 소유를 요청
  팩으로 확정하지 못한 id 다. 마감은 두 판독기가 모두 요청 팩 소유로 읽는 원본만 지운다. 첫째 판독기는
  단일 모드 원본 가드와 같은 해석기(`decode_properties`)와 같은 소유 규칙을 쓴다. 비어 있지 않은 문자열
  `pack_id` 가 소유 팩이고, `pack_id` 가 없거나 null, false, 빈 문자열, 수 0 이면 문자열 `source` 가 소유
  팩이다. 둘째 판독기는 스냅샷이 쓴 SQL 소유 술어다. 해석 실패나 두 판독기의 불일치는
  `owner_unreadable`, 둘 다 요청 팩 소유가 아니라고 읽으면 `owner_conflict` 다. SQLite 에서 유효하지 않은
  JSON 원본은 술어가 거짓으로 읽으므로 마감이 오류로 멈추지 않고 `owner_unreadable` 로 남긴다.
- 원본 보류 id 는 원본 삭제와 두 벡터 삭제에서 빠진다. 마감은 첫 데이터 삭제 전에 경고 한 줄(팩 이름,
  `chunk`, 전체 id, `reason=` 사유 코드)을 남긴다. 아래 공유 슬롯 회수는 원본 삭제 보류와 별개로
  현재 슬롯 소유를 확인한다. 판정 규칙은 다섯 파일, 단일, PG 모드에서 같다. 같은
  저장값을 백엔드가 다르게 읽을 수는 있다. 예를 들어 `{"pack_id": 1e-400, "source": "<팩>"}` 은 SQLite
  에서 두 판독기가 모두 0 으로 읽어 `source` 를 소유 팩으로 보지만, PG 술어는 0 이 아닌 수로 읽으므로
  `owner_unreadable` 이 된다. 종전에는
  이 판정이 없었다. 스냅샷 뒤 다른 팩으로 옮겨간 원본을 다섯 파일 모드는 슬롯과 함께 지웠고, 단일
  모드는 슬롯만 지운 뒤 원본 가드가 원본 삭제를 거부했다. 원본 소유가 다시 요청 팩으로 돌아오면 다음
  실행이 원본과 슬롯을 지운다.
- 입력 노드 보류가 원본 보류보다 먼저다. 입력 노드 보류 id 는 원본 소유를 판정하지 않고 사유
  `input_node_missing` 하나만 받는다.
- 원본 판정은 위 그래프 판정의 깊이 여유를 쓰지 않는다. 깊이 여유를 쓰면 해석할 수 있는 깊은 원본이
  매 실행 보류로 남기 때문이다. 그래서 이 판정은 보존 쪽으로만 갈리지 않는다. 재귀 한도 근처 깊이의
  원본은 재판정이 지울 대상으로 읽고, 단일 모드 원본 가드는 더 깊은 호출 지점에서 해석에 실패해 삭제를
  거부할 수 있다. 그때는 종전처럼 슬롯이 먼저 지워지고 원본 삭제 실패가 남는다.
- 다음 실행은 남은 상태를 `live_pack_state` 로 다시 읽어 같은 판정을 한다. 그래프에서만 앵커가 되거나
  소유가 바뀐 노드는 노드 후보에서 빠지지만 doc 축 후보나 벡터 고아 후보로 들어와 다시 남는다.
- 전제: 이 보존과 아래 계약은 두 조건에서 성립한다. 첫째, 이번 실행 밖의 작성자는 재판정이 읽은 청크
  원본, 그래프 노드와 엣지를 소유 팩과 무관하게 재판정부터 마감 끝까지 바꾸지 않는다. 둘째, 벡터 쪽
  판정은 재판정이 아니라 스냅샷을 근거로 하므로 이번 실행 밖의 작성자는 이 팩 벡터 행을 스냅샷부터 마감
  끝까지 바꾸지 않는다. 이번 실행의 적재는 입력 id 에만 쓴다. 곧 모든 작성자가 운영 쓰기 잠금(데이터
  디렉터리 쓰기 잠금)을 지킨다는 전제다.
- 남는 위험: 잠금 밖 동시 작성자와의 경쟁은 보장 범위 밖이다. 그런 작성자가 재판정 뒤 상태를 바꾸면
  종전 동작(#725, #728 의 원래 형태)이나 소유 행 없는 슬롯이 생길 수 있고, 다음 실행이 다시 판정하거나
  고아 정리가 회수한다. 소유 행을 잃은 `dataset:` 접두 슬롯은 접두 앵커 규칙 때문에 고아 정리에서도
  빠지므로 자동 회수되지 않는다. 재판정 전에 사라진 그래프 행(입력 노드 보류)과 청크 원본
  (`input_chunk_missing`)은 이 실행이 감지해 보존한다.
- 공유 슬롯 회수(#744, #786): 입력 노드와 청크에 없는 후보는 남는 원본의 소유와 슬롯 소유를 따로 판정한다.
  정상 객체인 다른 팩 그래프나 원본만으로는 요청 팩 슬롯을 보호하지 않는다. 원본은 해석한 소유 팩을 기존
  SQL 소유 술어로도 확인한다. 무소유, 손상, 판독 불일치와 PG 문자열 스칼라는 보존한다. 현재 그래프 앵커,
  보호 id와 doc 축 뒤에도 남은 요청 팩 doc 행은 슬롯을 보호한다. doc 앵커도 그래프 유무와 무관하게 보호한다.
  회수는 현재 슬롯이 요청 팩 소유로 확인될 때만 수행한다. 실제 `pack_id` 열을 읽어
  판정한다. 다른 팩 슬롯은 보존한다. 조회나 삭제가
  실패한 id는 기존 벡터 실패 경로가 소유 행 삭제를 보류한다. 이 회수가 지운 수도 `vec_orphan_del`에 합산한다.
- 다른 팩의 슬롯(#307): 마감의 모든 벡터 삭제는 `delete(ids, pack_id=팩)`을 부른다. 후보 id 의 슬롯을 다른
  팩이 가지고 있으면 그 슬롯은 남는다. 실패나 보류로 세지 않고, 요청 팩의 청크 원본과 그래프 노드는 그대로
  지운다. 스냅샷 뒤에 주인이 바뀐 슬롯도 같다. 주인 없는 슬롯은 지운다. 남기면 소유 행 없는 벡터가 된다.
  위의 공유 슬롯 회수만은 주인 없는 슬롯을 남긴다. 먼저 읽은 소유가 요청 팩일 때만 지우기 때문이다.
  단일 모드의 쓰기 단위는 주인 없는 슬롯의 쓰기와 삭제를 모두 거부한다.

- 지운 청크의 칸(#1165): 청크를 지우는데 같은 id 의 그래프 노드가 남으면 칸에는 지운 청크의 글이 들어 있다. 마감은
  원본보다 먼저 그 벡터를 지우고, 원본을 지운 뒤 남은 그래프 노드의 글로 칸을 다시 쓴다. 노드의 속성은 그래프에
  저장된 값이다. 어디서 멈추거나 실패해도 지운 청크의 글은 의미 검색에 남지 않는다. 다시 쓰지 못한 칸은 비고
  `delete_failed` 에 들며 `reason=node_vector_write_failed` 경고가 남는다. 다음 증분 적재가 입력에 있는 노드의 빈 칸을
  유실된 벡터로 보고 채운다. 입력에 없는 노드(앵커와 보호 id)의 빈 칸은 채우지 못한다. 그 노드를 다시 쓰면 채워진다.
  묶음의 쓰기가 실패하면 id 별로 다시 쓴다. 남은 노드의 행을 읽지 못하거나 속성을 해석하지 못한 id 도 실패로 센다.
  칸의 새 글은 `prepared_load` 가 잠금 앞에서 임베딩한다. 보호 id 처럼 마감이 정하는 노드의 글은 잠금 안에서
  임베딩한다. PostgreSQL 은 속성의 순서를 바꿔 저장하므로 같은 실행에서 바뀐 노드의 글도 그럴 수 있다.
- `ready`: 벡터 고아 정리(대상은 고아 후보에서 스냅샷 앵커와 남는 id 를 뺀 것)와 청크 벡터 삭제(대상은
  `청크 후보 - 입력 노드 보류 id - 원본 보류 id - 공유 슬롯 회수가 다루는 id`)를 먼저 한다. 입력 노드 id 가 아니고 그래프 행이 없는 `dataset:`
  접두 청크는 원본과 슬롯을 함께 지운다. 예외로 끝난 id 는 그래프 노드 삭제와 청크 원본 삭제가 건너뛴다.
  고아 정리는 모든 모드에서 500개 배치로 지운다. 청크 벡터 삭제는 모드에 따라 다르다. 다섯 파일과 PG 는
  대상 전부를 한 번에 요청하고, 그 호출이 실패하면 대상 전부의 원본 삭제가 미뤄진다. 단일 모드는 500개
  배치로 지우고, 실패한 배치는 id 별로 다시 지워 끝내 실패한 id 의 원본만 미룬다. 단일 모드의 고아 정리도
  같은 방식으로 재시도한다.
- `absent`: 벡터를 부르지 않고 그래프 노드와 청크 원본을 종전대로 지운다.
- 확인할 수 없는 세 갈래: 벡터를 부르지 않고 그래프 노드 후보와 청크 후보를 하나도 지우지 않는다.
  doc 축은 종전대로 돈다.
- 모든 벡터 갈래에서 그래프 노드 삭제는 보호 id 를, 청크 원본 삭제는 입력 노드 보류 id 와 원본 보류
  id 를 뺀다.
- 벡터 미확인 보류(벡터 삭제를 확인하지 못해 남긴 소유 행)는 경고로 남기고(팩 이름과 건수, 사유만) 반환
  dict 의 `delete_deferred` 에 센다. 입력 노드 보류 id 와 원본 보류 id 는 `chunk_del` 과 이 건수에 들지
  않는다.
- 보호 사유가 되풀이되는 후보(손상된 속성, 재귀 한도 근처의 깊은 속성)는 매 실행 같은 경고를 받고 그래프 행,
  doc 행, 슬롯이 남는다. 자동으로 회수되지 않는다. 깊이 때문에 보호된 후보는 재귀 한도가 더 높은 프로세스에서
  마감을 다시 돌리면 지워진다. 손상된 속성은 다시 적재해도 고쳐지지 않는다. 그래프 쓰기가 손상된 행을 만나면
  거부하기 때문이다. 지금은 이런 행을 고치는 명령이 없다. 운영자가 백업한 뒤 그 행을 직접 고쳐야 한다(#758).
- 공유 id(노드 id 와 청크 id 가 같다): 노드만 빠지면 그 슬롯은 고아 정리에서 빠지고 그래프 노드는
  지운다(슬롯은 청크 원본이 소유한다). 청크만 빠지면 슬롯과 원본을 지우고 슬롯을 노드의 글로 다시
  쓴다. 노드가 빠지고 청크가 이 팩 입력에 없어도 같은 id 의 원본이 이번 실행 뒤
  남으면 그래프 노드는 지우고 슬롯은 원본 보호 판정을 따른다. 정상 다른 팩 원본만 남으면 위 공유 슬롯
  회수가 요청 팩 슬롯을 지운다. 둘 다 빠지면 벡터 삭제에 실패한 id의 두 소유 행을 모두 남긴다. 입력에서
  빠졌어도 이번 실행 뒤 그래프 노드가 남는 id(앵커, 보호 id)의 슬롯은 남는 노드를 따라 남는다. 그 id 의 청크를
  함께 지웠으면 슬롯을 그 노드의 글로 다시 쓴다.
  노드는 입력에 있는데 그래프 행이 없으면 입력 노드 보류 id 이므로 원본과 슬롯이 함께 남는다. 청크는
  입력에 있는데 원본 행이 없으면 `input_chunk_missing` 보호 id 이므로 그래프 노드와 슬롯이 함께 남는다.

단일 SQLite 마감(#719, #1347)은 삭제 묶음마다 쓰기 단위를 연다. 진입과 각 단위에서
실제 연결의 구성과 시작 세대 및 요청 팩을 검증하고 재인가한다. 본문 예외 뒤 롤백과 정상 정리를
확인하면 그 묶음 전체를 한 건씩 다시 시도한다. 아직 시도하지 않은 행도 포함한다.
지운 수와 연쇄 삭제한 엣지 키는 커밋 뒤에만 반영한다. 건별 재시도까지 실패하면 그 건만 경고하고
`delete_failed`에 센다. 문서 행이나 벡터를 지우지 못한 id의 소유 행은 앞서 설명한 대로 남긴다.
시작 실패, 결과 미확인, 정상 본문 뒤 rollback_only 및 잠금 정리 실패는 실행 전체를 중단한다.
확정 commit 뒤 실제 callback 또는 checkpoint 취소는 원 취소를 전파하며 커밋된 행을 재시도하지 않는다.
결과 미확인은 본문과 정리 오류보다 우선한다. 정상 본문 뒤 rollback_only는 정리 오류보다 우선한다.
정리에서만 발생한 취소는 `LoaderWriteCleanupError`로 분류한다. 각 공개 중단 예외는 원 본문,
rollback과 정리 원인을 별도로 보존한다. 단일 SQLite 로더가 시작한 쓰기 경로의 행별 경고는 전체 요청 키와
고정 사유 코드를 기록한다. 하위 체크포인트가 예외를 로그에 남길 때는 예외 원문 대신 고정 사유 코드를 기록한다. 이 경로는 예외 원문,
traceback과 영수증 실패 문자열을 기록하지 않는다.

단일 SQLite는 `delete_node=True`로 커밋한 노드의 인접 엣지 중 정리 대상인 키를 묶음마다 한 번에 조회한다.
확인과 삭제 사이에 다른 쓰기가 끼지 않도록 엣지 쓰기 단위 안에서 같은 공유 연결을 쓴다.
이미 없는 엣지는 다시 지우지 않고 합계를 정보 한 줄로 남긴다(`reason=confirmed_node_cascade`).
이 수는 `edge_del`에 넣지 않는다. 다시 생긴 엣지와 나머지 대상은 소유 팩을 지정해 한 건씩 지운다.
`delete_edge=False`이면 전체 키와 `reason=missing_or_owner_conflict`를 건마다 경고하고 다음 건을 처리한다.
남은 소유 충돌은 성공이 아니다. 재판정이 미리 찾은 소유 충돌 후보는 `reason=owner_conflict` 나
`reason=owner_unreadable` 로 경고하고 그 노드의 doc 행과 슬롯을 지우지 않는다. 같은 id 의 청크를 지우면 슬롯은
지우고 그 노드의 글로 다시 쓴다(6-2절의 "지운 청크의 칸"). 재판정 뒤 생긴 충돌은 위
전제 밖이다. 앞 판이 내용을 바꾼 공유 id 벡터는 마감이 고치지 않는다(3-0절).

**반환 dict (#161, #749).** 저장소 밖의 적재기는 반환값과 종료 코드만 본다. 그래서 끝나지 않은 정리는 경고뿐
아니라 반환값에도 나타난다.

- `node_del`, `chunk_del`, `edge_del`, `doc_orphan_del`: 실제로 지운 행 수다. 노드 삭제가 함께 지운 인접 엣지는
  `edge_del` 에 들지 않는다.
- `vec_orphan_del`: 성공한 고아 정리 호출에서 저장소의 `delete` 가 보고한 삭제 행 수의 합이다. 이미 없던 id 는
  세지 않는다. 행 수를 보고하지 않은 호출이 하나라도 있으면 `None`(미확인)이다. 산술 전에 `None` 을 거른다.
  예외로 끝난 고아 정리 뒤에 청크 벡터 삭제가 같은 id 를 지운 경우는 들지 않는다.
- `delete_failed`: 예외로 끝난 삭제의 수다. doc 행, 벡터 id, 그래프 노드, 청크 원본 id, 엣지를 하나씩 센다. 지운
  청크의 칸이나 청크 단계를 생략해 미룬 칸을 노드의 글로 채우지 못한 id도 하나로 센다(#1165, #1252). 같은
  벡터 id 가 두 번 실패해도 하나다. id 별 재시도가 성공한 것은 세지 않는다. 재시도가 없는 모드에서는 실패한
  배치가 요청한 id 를 모두 센다. 공유 id 의 소유를 읽지 못한 배치는 그 후보를 모두 센다. 단일 모드는 커밋 결과를 모르면 실행 전체를 중단한다. 다섯 파일과 PG 는 그 예외도
  여기에 센다. 이때 실제로는 지워졌을 수 있다. 그래서 지운 수는 확인한 최솟값이고, 다음 실행이 라이브를 다시
  읽어 후보를 다시 정한다.
- `delete_deferred`: 예외는 없지만 시도하지 않고 남긴 삭제의 수다. doc 행이나 벡터를 지우지 못해 남긴 그래프
  노드와 청크 원본, 벡터 백엔드를 확인하지 못해 남긴 벡터, 반영 엣지가 0건이라 정리를 건너뛴 엣지다.
  남긴 노드나 원본과 id 가 같은 벡터는 따로 세지 않는다.
  `live_pack_state` 가 벡터 id 를 열거하지 못했으면(`vec_ids_confirmed` 가 거짓) 남은 고아가 있는지 모르므로
  `None`(미확인)이다. 벡터 저장소가 아예 없는 구성은 미확인이 아니다.
- 위 두 키는 늘 있고, 둘 다 0이면 이 실행이 하려던 정리가 모두 끝났다. 지우면 안 되는 행을 남긴 보호와
  보류(보호 id, 입력 노드 보류 id, 원본 보류 id, 판본 소유 id)는 들지 않는다.
- 판본 소유 행이 있는 팩은 `version_owned`, `version_targets_absent`, `versions_absent` 를 더 받는다. 이 보고를
  읽지 못하면 셋 다 `None` 이다.
- 삭제를 끝낸 뒤의 대사와 판본 보고는 예외를 내도 반환 dict 를 잃게 하지 않는다. 읽지 못한 값을 미확인으로
  내고 `reason=live_count_failed` 나 `reason=version_report_failed` 경고를 남긴다. 앞선 삭제를 믿을 수 없게 되는
  예외는 전파한다(2절의 두 경우). 대사 카운트는 출력에만 있고 반환 dict 에는 원래 없다. 필요한 호출자는
  `pack_live_counts` 를 직접 부른다.

**다섯 파일과 PG의 `delete_pack`.** 축 순서와 게이트는 6절에 있다. `vectors` 가 done 이 아니고 지울 그래프 노드나
doc_sources 가 남아 있으면 경고 한 줄을 남긴다. 저널 스키마, 축 이름, 반환 튜플, 요약 형식은 바뀌지
않는다. 옛 순서 코드가 쓴 저널도 그대로 재개한다.

**중단 지점별 상태.** 증분 마감은 어디서 멈춰도 소유 행 없는 벡터를 남기지 않는다. 벡터 단계 뒤에
멈추면 벡터 없는 그래프 노드와 청크 원본이 남는다. 같은 입력의 다음 실행이 `live_pack_state` 로 다시
읽어 지운다. 안전핀 비율은 첫 실행 이하다(후보 c개 가운데 c'개가 남으면 다음 비율은 c'/(L-c+c')). 다섯 파일과 PG의 팩
삭제는 `vectors` 커밋 뒤에 멈추면 그래프 노드와 doc_sources가 벡터 없이 남는다. 남은 저널을
`resume=True`가 읽어 삭제를 끝낸다. 단일 공개 원자 삭제는 축별 부분 커밋을 남기지 않는다.

**벗어나는 조건과 회수 경로.**

1. 열거를 지원하지 않는 가용 백엔드(`available` 참, 모양 없음). 실 백엔드 두 종(sqlite-vec,
   pgvector)은 해당하지 않는다. 증분 마감은 노드 벡터를 찾지 못하고 그래프 노드를 지운다. 벡터
   저장소의 `delete(ids, pack_id=팩)` 이 소유를 지키는지 확인할 수 없으므로 노드 벡터를 id 로
   지우지 않는다. 회수: 운영자가 그 백엔드의 수단으로 지운다. 팩 삭제는 벡터 축을 미확인으로 남기고
   경고한다(#361). 그래프 노드와 doc_sources 도 남는다. 회수: `_vec_shape` 가 그 백엔드를 알아보게
   고친 뒤 `resume=True` 로 재실행한다.
2. 벡터 삭제를 계속 확인하지 못하는 백엔드. 팩 삭제는 벡터 축이 done 이 되지 못하면(rowcount
   미보고 드라이버, 벡터 삭제 호출의 계속되는 예외, 계속되는 미가용이나 판별 실패)
   `resume=True` 를 반복해도 그래프 노드와 doc_sources 를 남긴다. 증분 마감은 소유 행을 지워도 되는지를
   rowcount 로 정하지 않는다. `delete(ids, pack_id=팩)` 의 정상 반환을 요청 팩의 슬롯이 없음으로 받는다. rowcount 는 `vec_orphan_del` 에만 쓴다. 증분 마감에서 확인할 수 없는 세 갈래(계속되는 미가용,
   가용성 읽기 실패, 모양 판별 실패)는 모든 후보를 남긴다. `ready` 갈래에서도 벡터 삭제 호출이 계속
   예외로 끝나면 그 호출 대상 id 의 후보를 남긴다. 두 경우 모두 후보가 쌓여 비율 핀에 걸릴 수 있고,
   `--force-delete` 로 넘겨도 다시 보류한다. `make_vector_store` 는 일부 초기화 실패에서 미가용 스토어 객체를 돌려주므로 미가용은
   운영에서 생길 수 있다. 회수: 벡터 백엔드를 고친 뒤 증분을 다시 돌리거나 `resume=True` 로 재실행한다.
3. pack_id 태그가 없는 레거시 벡터. 두 함수 모두 pack_id 술어로만 벡터를 찾으므로 이 계약 밖이다.
4. 입력에 있지만 이번 적재가 쓰기에 실패한 행. 입력 id 는 저장 전에 보호 집합에 들어간다. 공유 id 에서
   노드만 빠지고 입력 청크의 doc_sources 쓰기가 실패해 원본 행이 없으면, 재판정이 그 노드를
   `input_chunk_missing` 으로 보호하므로 그래프 노드와 슬롯이 남는다. 같은 원리로 노드 쓰기가 실패해
   그래프 행이 없으면 입력 노드 보류가 원본과 슬롯을 남긴다. 원본이나 그래프 행이 이전 값으로 남은 채
   갱신만 실패한 경우는 이 계약이 판별하지 않는다. 다음 실행의 적재가 행을 다시 쓴다(#161 소관).
5. 인스턴스에만 연결 속성을 두고 그 읽기가 `AttributeError` 로 끝나는 백엔드. 모양 없음으로 분류된다. 실
   백엔드 두 종은 해당하지 않는다. 형에 선언된 연결 속성이 읽히지 않으면(예: `enable_load_extension` 없는
   sqlite3 빌드) 모양 판별 실패로 보고 후보를 남긴다.

재현: `pytest tests/test_pack_load_r21_vector_first.py -q`(벡터 삭제 실패 주입, 저장소 변경 호출과
저널 저장의 모든 지점에서 중단 주입과 재실행 회수, 확인할 수 없는 백엔드, 공유 id, 열거 불가 백엔드,
대조군). 현재 상태 재판정과 대사 가용성 읽기:
`pytest tests/test_pack_load_r22_finalize_protect.py -q`(앵커 슬롯, 스냅샷 뒤 앵커와 타입과 소유 변경,
사유 우선순위, 다음 실행 재인식, 사전 판정과 가드의 일치, 해석기와 손상 인접 엣지, 입력 노드 보류,
`input_chunk_missing`, 첫 삭제 전 경고 순서, 재귀 한도를 낮춘 환경의 속성 깊이 경계 전수 검사, 청크
원본 소유 변경과 해석 불가 원본의 보류, 옮겨간 공유 id 원본의 슬롯, 입력 노드 보류의 우선, 유효하지 않은
JSON 원본, 깊은 원본 메타데이터, 대조군). 실제 PostgreSQL 의 JSONB 판독 차이는 같은 파일의 PG 시험이
`OPENCRAB_PG_TEST_URL` 이 있을 때 확인한다.

### 6-3. 적재의 `ok`, `skip`, `err`가 뜻하는 것 (#1023)

`load_nodes`, `load_nodes_incremental`, `load_edges`는 빌더의 영수증을 `ontology.builder.load_write_failures()`로 읽는다.

- **`ok`**: 필요한 저장소가 모두 성공을 보고했다. 노드는 그래프와 문서, 엣지는 그래프다. 나머지 저장소는 구성하지 않았거나(`unavailable`) 일부러 건너뛴(`skipped`) 때도 통과한다. 적재는 행마다의 감사를 남기지 않으므로 노드의 `audit`와 엣지의 `docs`는 `skipped (pack load)`다(#1197). 저장된 것과 같은 엣지도 `ok`다.
- **`err`**: 저장되지 않았거나 확인하지 못했다. 아는 실패, 처음 보는 상태, 영수증에 빠진 저장소, 소유를 읽지 못한 행(`IdentityUnverifiableError`)이 들어간다. 문서 저장소가 `unavailable`인 노드도 `err`다. 이런 행은 다시 돌리면 낫거나, 손상된 저장 행을 고쳐야 낫는다. 아래 둘은 다시 돌려도 같다(#1168).
  - 앞에 나온 id를 되풀이했고 내용이 다른 노드나 청크 행. 한 번의 적재는 id마다 첫 행만 쓴다. 입력을 고친다.
  - 전량 적재에서 저장된 노드와 내용이 다른 노드. 전량 적재는 저장된 노드를 바꾸지 않는다. 증분으로 적재한다. 청크는 전량 적재도 바꾼다.
- **`skip`**: 이 입력으로는 쓰지 않는다. 문법 위반, 예약 id, 다른 팩의 신원, 그 밖의 값 검증 거부다.

문법 위반으로 건너뛴 노드가 저장소에도 없으면 그 노드를 끝점으로 하는 엣지는 `skip`이고, 요약에 `끝점 노드 건너뜀`과 건수가 따로 나온다. 엣지의 저장은 먼저 시도한다. 앞선 실행이 저장한 같은 id의 노드가 있으면 그 엣지는 저장되고 `ok`다. 모르는 상태가 함께 있으면 `err`다. 없는 끝점이 저장에 실패한 노드이거나, 값 검증에 걸린 노드이거나, 아직 쓰지 않은 개정본뿐이면 `err`다.

건너뛴 노드의 표시는 `id_map`의 값에 붙어 있다. 값은 보통의 `(space, node_type)`과 같게 비교되고, `id_map`을 그대로 넘기거나 `dict.update`로 합치면 남는다. 같은 id가 되풀이되면 첫 행의 값이 남는다. 값을 새 튜플로 만들거나 JSON으로 옮기면 표시를 잃고, 그 엣지는 `err`로 센다.

재현: `pytest tests/test_load_receipts.py -q`.

#### 쓰기 전 파일 검사 (#1353)

전량과 증분 적재기는 한 번에 한 파일의 모든 조각을 검사한다. 벡터 저장소가 없어 청크를 건너뛸 때도 먼저 검사한다.
파일을 거부하면 그 파일의 데이터와 감사 행을 쓰지 않는다.
`PackSchemaError`에 전체 오류 행 수와 처음 다섯 행의 위치와 사유를 담는다. JSON이 너무 깊게 겹쳐 읽을 수 없는 행도 여기에 센다.
예를 들어 `edges.01.jsonl:3 label이 문자열이 아니다`는 둘째 조각에서 빈 줄까지 센 셋째 줄을 가리킨다.
먼저 적재한 다른 파일의 쓰기는 남는다. 입력을 고쳐 다시 적재한다. 예외가 난 실행은 증분 마감을 하지 않는다.

- 각 줄은 JSON 객체다. 빈 줄은 건너뛴다. 노드와 청크의 `id`, 엣지의 두 끝점 id는 비어 있지 않은 문자열이다.
- 노드 `id`에 짝이 없는 서로게이트(`"\ud800"`)가 있으면 그 행만 `err`로 세고 뒤 행을 처리한다(#1418). 저장소에 있을 수 없는 id라
  같은 팩의 원문인지 묻지 않고 거부한다. PostgreSQL이 받지 않는 U+0000이 든 `id`는 그 행만 `skip`이다. 전량과 증분이 같다. 올바른 서로게이트 쌍은 저장한다.
- 노드의 공간과 유형은 적재기가 해석할 수 있어야 한다. 노드와 엣지의 `properties`, 청크의 `metadata`는 생략하거나 객체 또는 `null`로 쓴다.
  이 필드에 빈 목록, 빈 문자열, `0`, `false`를 쓰면 빈 객체로 읽는다.
- `Claim`, `CollectionCompleteness`, `Covariate`의 `statement`는 중첩, 최상위의 차례로 받는다. 비었으면 중첩한 `text`, 중첩한
  `description`, `label`로 짓는다. 최상위에 적은 `text`나 `description`은 문장이 되지 않는다(#1462). 중첩에 `statement` 키가 있으면
  비었어도 최상위 값을 쓰지 않는다. 최상위의 문장도 문자열이 아니면 중첩에 적은 것처럼 그 행을 건너뛴다.
- 노드 속성과 청크 메타데이터의 증분 비교는 저장한 값에서 `1`과 `1.0`을 같게, `1`과 `true`를 다르게 본다. 목록과 객체의 안도 같다.
- 엣지 라벨은 문자열로 쓴다. 끝점 id가 빠지면 마감이 기존 엣지를 지울 수 있어 파일을 거부한다.
  `label`이 `[]`, `{}`, `0`, `false`이면 비어 있지 않은 문자열 `relation`이 있어야 한다.
  두 라벨이 모두 없거나 `null` 또는 빈 문자열이면 그 행만 건너뛴다.
  두 id를 읽었지만 저장소와 노드 입력에 끝점이 없으면 그 엣지만 `skip`이다. 끝점을 정한 뒤 저장에 실패하면 마감이 그 키를 보존한다.
- 청크에 `text` 키가 없거나 `metadata`가 잘못되면 파일을 거부한다. `text` 값만 문자열이 아니면 그 행만 `err`로 세고 나머지를 임베딩한다.
  문서나 벡터 저장소가 PostgreSQL이면 `text`나 `metadata`(제목 포함)에 U+0000이 있는 청크도 `err`로 센다.
  `text`에 짝이 없는 서로게이트가 있는 청크도 같다.
  전량과 증분 모두 그 행은 임베딩하거나 쓰지 않고 `reason=invalid_text`를 남긴다. 메타데이터만 달라져도 같다.
  증분 마감은 그 id의 기존 원문을 남긴다.

`prepared_load`는 원문 id와 임베딩할 글을 읽을 때 함께 검사한다. 행 오류는 블록 안에서 해당 팩의 적재기가 낸다.
노드와 청크를 함께 준비하면 노드 적재기가 두 파일의 행을 쓰기 전에 확인한다. 청크만 준비하면 청크 적재기가 확인한다.
준비 용량과 관계없이 다른 팩을 먼저 적재할 수 있다. 적재기가 검사를 시작한 뒤에는 입력 파일을 바꾸지 않는다. 파일을 잠그지는 않는다.

`pytest tests/test_load_rows_1353.py tests/test_load_surrogates.py -q`로 확인한다.

#### 요약이 알리는 것 (#1168)

쓰지 않은 행과 필드가 있을 때만 줄이 나온다.

| 요약의 줄 | 뜻 |
|---|---|
| `엣지 행의 최상위 필드를 저장하지 않았다(properties에 넣는다): confidence x2` | 엣지는 `properties`, 청크는 `metadata`의 값만 저장한다. 노드는 최상위의 값도 저장한다. 정해진 이름이지만 저장하지 않는 청크의 `source`와 `source_type`은 적지 않는다. 수는 `load_edges`의 `counters["unread_fields"]`에도 있다 |
| `엣지 행의 다른 이름을 읽지 않았다: relation(label의 값과 다르다) x1` | `relation`, `from_id`, `to_id`는 `label`, `source_id`, `target_id`가 없을 때만 읽는다. 둘의 값이 다르면 하나만 남긴다 |
| ``노드 거부 1건: 예약된 속성 이름 `id` x1`` | 그 이름의 속성을 지우거나 바꾼다. 다른 팩의 노드 id면 `신원 충돌`이다. `skip`이다 |
| ``skip/err 사유: 예약된 속성 이름 `relation` CITES→cites ...`` | 엣지도 같다. `grammar 위반`은 관계가 두 공간에 맞지 않을 때만 나온다 |
| `id가 같고 내용이 다른 노드 행 1건을 쓰지 않았다(id마다 첫 행만 쓴다): a1` | 청크도 같다. 첫 행이 거부되어도 뒤 행을 대신 쓰지 않는다. id는 8개까지 적고 나머지는 로그에 있다. `err`다 |
| `앞 행과 같은 노드 행 1건을 넘어갔다` | 저장할 값이 같은 행이다. PostgreSQL은 수를 JSONB에서 다시 읽을 표기로 견준다. 서버가 채우는 `owner_id`와 저장하지 않는 `created_at`은 보지 않는다. 세 수에 들지 않는다 |
| ``노드 행 1건의 속성 `space`를 저장하지 않았다(노드의 공간과 다르다)`` | 노드의 속성 `space`는 노드의 공간이고 그래프가 적는다(#1169). 뜻이 있는 값이면 다른 이름의 속성으로 적는다. 되풀이된 행과, 증분 적재에서 예약된 id로 거부한 행은 세지 않는다. 그 밖의 까닭으로 거부한 행은 센다. 세 수는 바뀌지 않는다 |
| `청크 행의 metadata.space가 공간의 이름이 아니다: "Evidence" x2` | 값을 JSON으로 적는다. 글이면 그대로 저장하고, 그 청크는 `spaces`로 거른 질의에 나오지 않는다. 빈 글과 글이 아닌 값은 없는 것으로 읽는다. 전량 적재는 `evidence`로, 증분 적재는 저장된 공간이 있으면 그것으로 적는다. 파일을 고쳐 증분 적재한다(#1169) |
| `저장된 노드와 내용이 다르다 1건. ...` | 전량 적재에만 있다. `err`다. 소유 팩이 없는 옛 노드는 증분도 바꾸지 않는다 |

`load_nodes_incremental`의 결과에는 되풀이된 행의 수가 `repeated_same`과 `repeated_other`로도 있다.

재현: `pytest tests/test_load_report_1168.py -q`.

#### 유형을 바꾼 노드 (#1088)

그 공간의 유형이 아닌 노드는 그 공간의 기본 유형으로 저장한다. `NODE_TYPE_OVERRIDE`에 있는 유형은 그 표의 공간과 유형으로 저장한다. 다만 문법이 그 유형에 정한 공간을 적은 노드의 공간은 표가 바꾸지 않는다(#1140). `evidence`의 `TextUnit`이 그렇다. 설치한 스키마 팩의 유형은 팩이 선언한 공간에서 그대로 둔다. 설치한 이름이 `NODE_TYPE_OVERRIDE`에 있어도 같다. 유형을 바꾼 노드가 있으면 요약에 `node types changed (3): Contract -> Document x3`처럼 나온다. 유형은 40가지까지 적고 나머지는 합계로 적는다. 건너뛴 노드도 센다. 원래 유형은 노드의 `original_type`에 남는다.

스키마 팩을 설치한 뒤 같은 원본을 증분 적재하면 기본 유형이던 노드가 원래 유형이 된다. 전량 적재는 저장된 노드의 유형을 바꾸지 못한다. 스키마의 필수 속성이 없는 노드는 건너뛰고 옛 노드가 남는다. 개정본의 엣지가 가리키는 노드도 유형이 바뀌지 않고 `err`이며, 이유는 로그에 남는다. 다른 팩의 엣지가 닿은 노드의 유형이나 공간을 바꾸려 해도 `err`로 센다. 노드와 엣지는 그대로 남는다. 공간 열이 비면 속성 `space`를 본다. 둘 다 비면 유형이 달라질 때만 엣지를 확인한다. 속성만 바꾸는 갱신과 다른 노드의 적재는 계속한다.

재현: `pytest tests/test_schema_packs_1088.py tests/test_textunit_evidence_1140.py -q`.

#### 그대로인 엣지는 다시 쓰지 않는다 (#1078, #946)

`load_edges`는 입력을 `EDGE_BATCH`행씩 모아, `add_edge`와 같은 쓰기 단위 하나에서 그 키의 엣지와 끝점 노드를 읽는다. `add_edge`가 "같은 엣지가 이미 있다"로 끝낼 행은 보내지 않고 `ok`로 센다. 하나라도 다르거나 확인하지 못한 행은 `add_edge`로 보낸다. 판정은 `OntologyBuilder.unchanged_edges()`가 한다.

- 보내지 않은 행도 `applied`에 든다. 건수는 `counters["same"]`과 요약 한 줄에 나온다.
- 묶음의 읽기가 실패하면 그 묶음을 모두 `add_edge`로 보낸다. 호출자가 연 작업 단위 안이면 예외로 끝나고 그 단위는 커밋되지 않는다.
- 입력을 읽는 도중 예외로 끝나면 그 묶음에서 앞서 읽은 행도 저장되지 않는다.
- 묶음을 읽은 뒤 그 묶음을 쓰는 동안 팩이 지워지고 다시 만들어지면, 읽을 때 그대로이던 행은 `ok`로 남는다. 쓰려던 행은 새 팩에 들어가지 않고 `err`다. 다음 묶음은 모두 `err`다. 이 대조는 단일 SQLite에만 있다(#732).
- 묶음 읽기가 없는 그래프 저장소에는 모든 행을 보낸다.

도구와 REST가 쓴 엣지의 `edge_upsert` 감사 행은 그래프가 이번에 저장한 엣지에만 남는다. 남기지 않으면 `add_edge`의 `stores.docs`가 까닭을 적는다.

| 그래프 쓰기의 결과 | 감사 행 | `stores.docs` |
|---|---|---|
| 새로 만들었거나 교체했다 | 하나 | `audited` |
| 같은 엣지가 이미 있다 | 없다 | `skipped (edge unchanged)` |
| 적재기가 새로 만들었거나 교체했다 | 없다 | `skipped (pack load)` |
| 끝점 노드가 없다 | 없다 | `skipped (missing node)` |
| 실패했거나 확인하지 못했다 | 없다 | `skipped (graph write not confirmed)` |

- 만들었는지 이미 있었는지를 알려 주지 않는 그래프 저장소의 성공은 감사 행을 남긴다.
- 그래프가 저장한 뒤 예외를 내면 감사 행이 없다. 다시 보내도 이미 있는 엣지라 남지 않는다.
- 노드는 그래프 쓰기가 실패했지만 같은 노드가 있어 문서 쓰기를 이어 간 때에만 `node_upsert`를 남기지 않는다. `stores.audit`가 `skipped (graph write not confirmed)`다.

재현: `pytest tests/test_unchanged_edges.py -q`.

#### 적재의 감사 기록 (#1197)

적재는 노드와 엣지마다가 아니라 적재 함수의 호출마다 감사 행을 둘 남긴다. 안전핀이 멈춘 마감은 한 줄이다. 수는 팩의 크기와 무관하다. 도구와 REST가 쓴 노드와 엣지는 행마다 `node_upsert`와 `edge_upsert`를 남기고, `details`에 `pack_id`가 있다(#635).

| 이벤트 | 언제 | `details` |
|---|---|---|
| `pack_load_start` | 인가, 배치 확인과 입력 검사 뒤, 첫 쓰기 전 | `pack_id`, `step`, `load_id`. `append_only`가 아닌 증분 노드와 청크는 `pack_created_at`과 `bases`(앞선 단계에서 이어받은 것까지의 분모. 비어 있던 축은 없다)를 더한다 |
| `pack_load_end` | 함수가 답을 돌려주기 직전 | `pack_id`, `step`, `load_id`와 답의 수 |
| `pack_load_blocked` | 안전핀이 마감을 멈출 때([6-1절](#6-1-incremental_finalize-는-doc-행을-먼저-지우고-doc-행을-다-지운-노드만-그래프에서-지운다636)) | `pack_id`, `step`, `pack_created_at`(팩의 등록 시각), `bases`(분모 `nodes`, `chunks`, `docs`) |

| `step` | 함수 | 끝난 줄의 수 |
|---|---|---|
| `nodes` | `load_nodes` | `stored`, `skipped`, `failed` |
| `nodes` | `load_nodes_incremental` | `new`, `changed`, `same`, `skipped`, `failed` |
| `edges` | `load_edges` | `stored`(`ok`에서 `same`을 뺀 수), `replaced`(`stored`에 든다), `same`(묶음에서 가려내 보내지 않은 행), `skipped`, `failed` |
| `chunks` | `load_chunks` | `stored`, `failed` |
| `chunks` | `load_chunks_incremental` | `new`, `changed`(글), `metadata`(메타데이터만), `same`, `skipped`, `failed` |
| `finalize` | `incremental_finalize` | 반환의 지운 수와 `delete_failed`, `delete_deferred` |

- 팩 하나를 노드, 엣지, 청크, 마감으로 적재하면 여덟 줄이다. 적재 스크립트가 여러 팩을 단계별로 섞어 부르므로 팩 전체의 시작과 끝은 적재기가 알 수 없다. 한 번에 돌린 네 단계는 `pack_id`와 시각으로 묶는다.
- 시작과 끝은 `load_id`로 짝을 짓는다. **끝이 없는 시작은 지금 돌고 있거나, 예외나 강제 종료로 끊긴 호출이다.** 아래의 유실 경고가 있으면 끝까지 돌고 기록만 빠진 것이다. 끊기기 전에 커밋한 행은 저장소에 남아 있다.
- 벡터 저장소가 없어 건너뛴 청크와 판본 이관의 마감은 아무것도 쓰지 않으므로 줄이 없다. 쓸 수 없는 팩도 같다. 다만 다섯 파일과 PostgreSQL의 `load_nodes`와 `load_edges`는 팩을 행마다 거부하므로 두 줄이 남고 저장된 행은 없다.
- 감사 행을 쓰지 못해도 적재의 답은 바뀌지 않는다. `적재 감사 기록 유실(...) reason=audit_write_failed` 경고만 남는다. 분모가 든 시작 행만은 경고와 함께 예외를 낸다([6-1절](#6-1-incremental_finalize-는-doc-행을-먼저-지우고-doc-행을-다-지운-노드만-그래프에서-지운다636)). 앞서는 노드와 엣지의 감사 행이 실패하면 그 행이 저장됐어도 `err`로 셌다.
- 단일 파일의 감사 행은 `write.lock`을 기다린다. 적재 스크립트가 이미 쥐고 있으면 바로 쓴다. 호출자가 연 쓰기 단위 안에서는 그 단위와 함께 커밋되거나 사라진다.

앞서 행마다 남은 감사 행은 저절로 지워지지 않는다. 운영자가 [정리 명령](./migrations.md#26-옛-감사-행의-정리)으로 지운다.

재현: `pytest tests/test_issue1197_load_audit.py -q`.

#### 엣지의 끝점은 저장소에서 먼저 찾는다 (#1048)

관계 이름과 방향은 양 끝점의 공간으로 정해진다. `load_edges`는 끝점마다 아래 순서로 공간을 정한다.

| 그래프 저장소의 행 | `id_map` | 결과 |
|---|---|---|
| 하나이고 공간이 있다 | 관계없다 | 저장된 공간을 쓴다 |
| 없다 | 있다 | `id_map`의 값으로 저장을 시도한다. 빌더가 없는 끝점을 거부한다 |
| 없다 | 없다 | `skip`. 사유는 `endpoint 미존재`다 |
| 하나이고 공간이 비었으며 유형이 문법이나 설치한 스키마 팩에 있다 | 없거나, 문법에 없는 공간이거나, 유형의 공간과 같다 | 유형의 공간을 쓴다(#1103) |
| 하나이고 공간이 비었으며 유형이 문법이나 설치한 스키마 팩에 있다 | 문법에 있고 유형의 공간과 다르다 | `EdgeEndpointUnresolvedError`로 끝난다. 어느 쪽이 맞는지 알 수 없다(#1103) |
| 유형으로도 공간을 모르거나 행이 여럿이다 | 문법에 있는 공간이다 | `id_map`의 값을 쓴다 |
| 유형으로도 공간을 모르거나 행이 여럿이다 | 없거나 문법에 없는 공간이다 | `EdgeEndpointUnresolvedError`로 끝난다 |

- `applied`에 들지 않은 입력 엣지는 끝점 노드가 저장소에 없는 엣지뿐이다. 마감은 `applied`에 없는 라이브 엣지를 지우므로 이 성질이 필요하다.
- 끝점의 조회가 실패하거나 공간을 정하지 못하면 `load_edges`는 예외로 끝난다. `applied`가 온전하지 않으므로 **호출자는 그 팩의 `incremental_finalize`를 부르지 않는다.** 공간을 정하지 못한 노드는 노드 입력에 넣거나 저장된 공간을 고친 뒤 다시 적재한다. 호출자가 연 PostgreSQL 작업 단위는 호출자가 예외를 잡아도 커밋되지 않는다.
- 앞선 적재가 저장된 공간과 맞지 않는 관계로 쓴 엣지는 이번 적재가 맞는 관계로 쓰고 마감이 앞의 것을 지운다. 맞는 관계가 문법에 없으면 쓰지 않는다.
- 노드 입력에서 빠졌지만 아직 저장소에 있는 일반 노드로도 엣지를 쓴다. 이어지는 마감이 그 노드를 지우면 엣지도 함께 지워진다. 소유 표식이 없는 옛 노드로 가는 엣지도 저장된다. 다른 팩의 노드로 가는 엣지는 빌더가 거부한다.
- 입력 파일만 보는 `grammar_fit` 게이트는 노드 입력에 없는 끝점을 지금처럼 `missing_endpoint`로 센다.

재현: `pytest tests/test_load_edge_endpoints.py -q`.

### 6-4. 적재의 임베딩은 `write.lock`을 잡기 전에 끝낼 수 있다 (#1058)

적재기는 저장하는 자리에서 임베딩한다. 적재 스크립트가 실행 내내 `write.lock`을 쥐면 임베딩하는 시간만큼 다른 쓰기가 기다린다. `prepared_load`는 임베딩할 글을 먼저 정해 임베딩하고, 그다음에 잠금을 잡고 블록을 실행한다. 블록 안은 지금의 적재와 같다.

```python
# 1. 저장소를 연다. 아직 write.lock을 잡지 않는다.
graph, docs, vec, sql = (make(settings) for make in (
    make_graph_store, make_doc_store, make_vector_store, make_sql_store))
builder = OntologyBuilder(graph, docs, sql, vec=vec)

with principal_scope(principal):
    # 2. 없는 팩을 등록한다. 이 잠금은 바로 놓는다. id가 겹치면 create_pack은 접미사를 붙인 다른 id로 등록한다.
    with write_lock():
        for p in packs:
            if get_pack(sql, p.name) is None:
                p.name = create_pack(sql, principal.user_id, p.name)

    # 3. 임베딩할 글을 정해 임베딩한다(잠금 없음). 4. 잠금을 잡고 팩이 그대로인지 확인한 뒤 블록에 들어간다.
    inputs = [LoadInput(p.name, p.nodes, p.chunks) for p in packs]
    with prepared_load(inputs, builder=builder, lock=write_lock):
        for p in packs:
            # 5. 라이브 상태를 잠금 안에서 읽는다.
            live = live_pack_state(p.name, graph, docs, vec)
            # 6. 지금처럼 적재한다.
            id_map, applied = {}, set()
            nodes = load_nodes_incremental(p.name, p.nodes, builder, id_map, live["nodes"], graph, docs,
                                           live["doc_node_spaces"], vec=vec, sql=sql)
            load_edges(p.name, p.edges, builder, id_map, applied, replace_changed=True)
            chunks = load_chunks_incremental(p.name, p.chunks, vec, docs, live["chunks"], sql=sql)
            # 7. 팩의 전체 입력으로 한 번 마감한다.
            incremental_finalize(p.name, graph, docs, vec, live, nodes[5], chunks[5], applied, False,
                                 count_jsonl(p.nodes), count_jsonl(p.chunks), sql=sql)
```

모든 팩의 노드를 먼저 쓰고 그다음 엣지로 넘어가는 순서도 된다. `load_nodes`와 `load_chunks`로 처음 적재하는 팩은 `LoadInput(..., incremental=False)`로 적는다. 단일 SQLite 파일이나 임베딩 함수를 잠금 앞에서 여는 다른 절차가 이미 있으면 1을 그것으로 바꾼다.

#### 처음 실을 원문과 노드의 id가 같을 때 (#1252)

`prepared_load`에 두 파일을 함께 주면 팩마다 청크 파일을 한 번 더 읽어 id를 모은다.
같은 빌더, 팩, 노드 파일과 적재 방식으로 부르면 `upcoming_source_ids`를 따로 줘도 준비한 목록을 쓴다.
적재 방식(`incremental`)을 준비와 다르게 부르면 목록을 찾지 못해 그 노드의 글을 잠금 안에서 임베딩한다. 저장 결과는 같다.
id 집합은 `max_bytes`에 들지 않는다. 노드 적재기는 잠금 안에서 청크 조각의 상태를 준비 때와 견준다.
조각이 바뀌었거나 준비가 끝까지 읽지 못했으면 다시 검사하며 id를 모은다. 그대로면 검사 결과와 id를 재사용한다.
청크 행이 틀리면 노드 적재기가 노드와 감사 행을 쓰기 전에 `PackSchemaError`를 낸다.
완결 표지와 파일이 다른 경우처럼 읽기 자체를 끝내지 못하면 노드를 먼저 적재하고 청크 적재기가 읽기 오류를 낸다.

직접 부를 때는 `load_nodes`나 `load_nodes_incremental`에 `upcoming_source_ids={"c1", "c2"}`처럼
같은 팩에 곧 쓸 원문의 id 집합을 준다. 생략하면 이미 저장된 원문만 보호한다.
같은 쓰기 잠금 안에서 같은 저장소로 노드 파일과 청크 파일을 차례로 한 번씩 적재한다.
청크 입력이 비어도 청크 적재기를 부른다. 전량 적재에는 별도 마감이 없다.

준비와 쓰기 모두 이 팩의 벡터가 없는 것으로 확인한 칸만 미룬다.
노드의 글이 바뀌고 칸에 옛 글이 있으면 노드를 쓸 때 벡터도 갱신한다. 청크 앞에서 멈춰도 옛 글이 남지 않는다.
벡터 id를 열거하지 못하거나 입력의 `properties`에 `space`나 `id`가 있으면 노드 벡터를 미루지 않는다.
그래프에 저장한 뒤에는 두 속성이 원래 글에 있었는지 알 수 없기 때문이다.
이미 저장된 원문이 있으면 종전처럼 그 벡터를 보호한다.

노드 적재가 끝나면 미룬 목록을 넘긴다. 청크 적재기는 시작할 때 그 목록을 꺼낸다.
직접 부른 노드 적재는 늘 새 목록으로 시작한다. 두 단계 사이에서 멈춘 적재의 목록은 다음 노드 적재가 버린다.
팩을 지우고 다시 만들었으면 청크 적재기도 앞 팩의 목록을 버린다.
청크 적재가 끝날 때 미룬 id에 이 팩의 원문이 실제로 있는지 확인한다.
미룬 칸은 벡터를 먼저 쓰고 원문 저장만 실패한 경우에도 노드의 글로 다시 채운다.
빈 본문도 저장됐으면 원문의 칸이다. 중복 id는 첫 행만 쓴다.
벡터에 NaN이 있거나 모든 값이 0이면 그 글만 거부하고 묶음의 나머지는 받은 벡터로 쓴다(#1465). 거부된 원문의 미룬 칸은 노드 글로 채운다.
청크를 쓰기 전에 그래프와 모든 공간의 노드 문서에서 소유자를 확인한다.
다른 팩의 노드가 있으면 벡터를 아직 쓰지 않았어도 그 청크를 거부한다.

청크가 거부되면 노드 벡터를 채워도 청크 오류 수는 줄지 않는다. 복구도 실패하면 사유를 경고로 남긴다.
두 청크 적재기는 복구만 실패한 id도 `err`와 종료 감사 기록의 `failed`에 더한다.
첫 행과 복구가 모두 실패한 id는 한 번만 센다. 내용이 다른 뒤 행은 각각 오류로 센다.
원문을 다시 읽지 못하면 벡터를 덮지 않는다. 이미 처리한 행의 수는 유지하고 입력에 없던 칸만 오류에 더한다.
청크 단계를 생략하면 `incremental_finalize`가 미룬 칸을 채우고 실패 수를 `delete_failed`에 더한다.
두 단계를 모두 생략하면 `prepared_load`가 정상 종료할 때 채운다. 이때 실패하면 `RuntimeError`를 낸다.
미룬 벡터는 노드의 `skip`, 벡터 존재 미확인 수인 `vec_unrecovered`, 지운 청크의 칸을 다시 쓴 수에 더하지 않는다.
예외나 프로세스 종료로 중단하면 같은 팩을 다시 적재한다. 다음 증분은 빈 칸을 확인한 노드를 `chg`로 센다.
원문을 다시 실으면 그 글로 채우고, 원문이 없으면 노드의 글로 채운다.

#### 준비와 잠금의 조건

- **저장소는 앞에서 한 번만 연다.** 블록 안에서 다시 만들면 임베딩 함수 객체가 달라져 준비한 벡터를 모두 쓰지 못한다. 적재기에는 `builder`가 가진 저장소를 그대로 넘긴다. 단일 SQLite는 `write.lock`을 쥔 채 공유 파일을 처음 열 수 없으므로 이 순서가 필요하다.
- **팩은 앞에서 등록한다.** 등록되지 않았거나 쓸 수 없는 팩은 준비하지 않는다. 오류는 적재기가 낸다.
- **라이브 상태는 블록 안에서 읽는다.** 앞에서 읽은 `live_pack_state`를 넘기면 준비하는 동안 다른 쓰기가 바꾼 것을 놓친다.
- **`PackReplacedError`이면 처음부터 다시 한다.** 준비하는 동안 대상 팩의 등록이 지워졌거나, 생겼거나, 같은 id로 다시 만들어졌다. 어느 팩에도 쓰지 않았다. 등록을 남기고 내용만 지우는 삭제(다섯 파일, 판본을 설치하지 않은 PostgreSQL)는 여기에 들지 않고, 적재가 내용을 다시 넣는다. 다섯 파일의 등록 시각은 초 단위라, 만든 팩을 같은 초 안에 지우고 다시 만들면 구별하지 못한다.
- **잠금의 대기 시간을 넉넉히 준다.** 준비를 마친 뒤 잠금을 얻지 못하면 만든 벡터를 모두 버린다. 긴 적재에는 `lock=lambda: write_lock(timeout=초)`처럼 넘긴다. 열린 쓰기 단위 안에서는 부르지 않는다. 임베딩하는 동안 그 단위의 잠금을 쥐게 된다.
- **큰 적재는 팩을 나눠 부른다.** 글과 벡터를 블록이 끝날 때까지 메모리에 둔다. `max_bytes`(기본 256 MiB)를 넘으면 남은 글은 잠금 안에서 임베딩한다. 묶음을 넣은 뒤에 재므로 청크 한 묶음(256건)만큼 넘을 수 있고, 준비하는 동안 읽는 팩의 라이브 상태는 세지 않는다. 한 팩의 입력을 조각내면 안 된다. 조각마다 마감하면 다른 조각의 행이 지워진다.

잠금 안에서 임베딩하지 않는 것은 다음이 모두 맞을 때다. 준비한 뒤 저장소와 입력이 바뀌지 않았다. 적재 방식이 준비와 같다. 예정한 원문이 모두 저장됐다. 임베딩이 실패하지 않았다. 글과 벡터가 `max_bytes` 안에 든다. 벡터 저장소가 팩의 벡터 id를 열거할 수 있다. 하나라도 아니면 빠진 글만 잠금 안에서 임베딩한다. 정상 적재의 저장된 행, 벡터, 반환한 수는 준비하지 않은 적재와 같다. 요청이 실패한 글은 적재기가 잠금 안에서 다시 시도한다. 쓸 수 없는 벡터를 받은 글은 다시 묻지 않고 실패로 센다(#1465). 임베딩이 세 묶음 잇달아 실패하면 서버가 멈춘 것으로 보고 뒤의 팩까지 준비를 그만둔다. 때나 요청의 크기에 따라 실패하는 서버라면 준비한 적재가 더 많은 행을 저장할 수 있다.

임베딩할 글이 있던 실행마다 INFO `write embeddings: pack load texts= failed= seconds= under_lock= reasons=`가 한 줄 남는다. `under_lock`이 0이면 잠금 안에서 임베딩하지 않은 것이다. 이유의 뜻은 [구조 문서](ARCHITECTURE.md#쓰기는-임베딩한-뒤-writelock을-잡는다-331)에 있다.

재현: `pytest tests/test_prepared_load.py -q`.

### 왜 "세는 집합"과 "지키는 집합"이 다른가

`ok` 카운터는 *이번 실행이 실제로 저장한 수*이고, `applied_edges`·`bypack_ids` 는
*삭제 보호 집합*이다. **실패해도 보호 집합에는 넣는다** — 파일에 있는 한 고아가 아니다.

한 집합으로 겸용하면 "카운트를 정확하게 고치면 삭제가 바뀌는" 결합이 생긴다. 실측 반례:

    live_edges={('f','r','t')}   # 라이브에 이전 값이 있다
    applied_edges={('a','r','b')} # f의 저장이 실패해 빠졌다
    stale_delete_would_run=True  # 그래서 멀쩡한 이전 값이 지워진다

`add_node`/`add_edge` 는 스토어 실패를 **예외로 안 올리고 반환 dict 에 적는다**
(적재기는 `ontology.builder.load_write_failures()` 로 읽는다). 그 영수증을 봐야 `ok` 가 참이 된다.

**이 분리가 "저장 실패 시 정리 보류" 안전핀이 불필요한 이유다.** 네 삭제 축의 보호 집합이
전부 그 행을 저장하기 **전에** 만들어진다. 엣지 축은 끝점의 공간을 저장소에서 읽고(#1048), 나머지는 파일만 본다.

| 축 | 보호 집합이 채워지는 시점 |
|---|---|
| 노드 | `transform_node` 직후, `add_node` 전 |
| 청크 | 중복 제외 직후, 저장 전 |
| 엣지 | `resolve_edge` 직후, `add_edge` 전 |
| 벡터 고아 | 위 두 집합의 합에서 유도 |

관계 이름이 바뀐 라벨(`normalize.FORMER_RELATION`)은 새 이름의 키만으로는 옛 엣지를 지키지 못한다. 그래서 그런 라벨의 행이 저장되지 않으면 적재가 끝날 때 옛 이름의 키도 보호 집합에 넣는다. 다른 라벨의 행이 같은 새 엣지를 먼저 저장했어도 그렇다(#1114).

끝점의 공간이 바뀌어 같은 라벨이 다른 관계로 풀리는 행도 새 키만 지킨다. 새 엣지가 문법에 맞지 않아 저장되지 않아도 옛 엣지는 지운다. 옛 엣지도 새 공간의 문법에 맞지 않기 때문이다(#1140).

이 둘을 빼면 **저장에 실패한 행은 이미 삭제 후보가 아니다.** 그 위에 "실패가 있으면 팩 전체 정리를
건너뛴다"는 핀을 얹으면 보호가 늘지 않고 정상 정리만 막는다. 결정적 실패(문법위반 등)가 있는
팩은 그 정리가 **영구히** 꺼진다. 그래서 그 핀을 제거했다.

원본에 이미 있던 **0건 핀**(by-pack 이 비었는데 라이브에 데이터가 있으면 중단)과
**비율 핀**(삭제 후보 비율 초과 시 중단)은 성격이 다르다 — 그것들은 "입력 자체가 수상하다"를
보는 것이고 그대로 남아 있다. 멈춘 적재를 다시 돌릴 때는 6-1절을 따른다(#1435).

### 7. 끊긴 팩 생성은 이어서 끝내거나 지운다 (#939)

`pack_create`와 `pack_ingest(create_if_missing=true)`는 예약(`creating`), 앵커, 내용, `ready` 순서로 쓴다. 내용 쓰기의 인가는 `write_gate.authorize_create_load`가 한다. 이 통로는 소유자의 `creating` 행 가운데 `pack_fork`가 예약하지 않은 것만 연다. 내용 적재 중에 프로세스가 끝나면 앞 항목만 있는 팩이 `creating`으로 남는다. 읽기는 `ready`만 보므로 이 팩은 완성된 팩처럼 읽히지 않는다.

**이어서 끝내기.** 단일 SQLite 파일과 다섯 파일에서만 된다. 등록부가 `write.lock`과 같은 데이터 디렉터리에 있어, 잠금을 쥔 동안 도는 다른 생성이 없음을 알 수 있다. PostgreSQL에서는 잇지 않는다. 8절의 대조가 다른 데이터 디렉터리를 막지만, 디렉터리를 복사하면 식별자도 복사되어 두 사본이 모두 통과한다. 그때 잇기는 다른 프로세스가 아직 채우는 팩을 완성된 팩으로 공개할 수 있다(#947). 소유자가 같은 요청을 다시 보낸다. 조건과 응답은 `docs/mcp-protocol-compat.md`의 "pack_create의 일부 저장과 끊긴 생성"이 정한다. 저장된 노드와 엣지는 id로만 대조하고, 원문은 내용까지 대조한다. 같은 id의 노드나 엣지에 다른 속성을 보내면 저장된 값이 남고, 그 항목은 식별 충돌로 `node_errors`나 `edge_errors`에 나온다.

**지우기.** 단일 SQLite에서는 `opencrab packs delete`로 지운다([팩 삭제 명령](#팩-삭제-명령-178-179)). 다른 배치에서는 소유자로 바인딩한 운영자가 `delete_pack`을 부른다. 지원 단일 SQLite와 판본을 설치한 PostgreSQL은 등록 행까지 지운다. 다섯 파일과 판본 미설치 PostgreSQL은 내용만 지우고 `creating` 행을 남긴다. 다섯 파일에서는 그 뒤 같은 요청이 남은 행을 이어서 쓴다. PostgreSQL에서는 지운 뒤에 `pack_create`로 다시 보낸다. 행이 남은 id는 다시 쓰지 못하므로 다른 id의 새 팩이 된다. 지우기 전에 다시 보내면 앞 팩에 저장된 노드와 식별 충돌이 난다. 지울 팩은 `packs repair-registry`의 dry-run 결과에서 찾는다. 삭제가 도중에 멈춰 저널이나 pending 기록이 남은 팩은 이어지지 않는다. 먼저 6절대로 삭제를 끝낸다.

**회수.** `packs repair-registry --apply`는 오래된 `creating` 행을 `partial`로 내린다. `partial` 행은 이어지지 않는다. 지우거나, 운영자가 내용을 확인하고 `--promote`로 올린 뒤 소유자가 `pack_ingest`로 내용을 다시 보낸다.

- 같은 데이터 디렉터리의 생성은 배치 전체의 `write.lock`을 쥐므로 회수가 기다린다. 오래 걸리는 정상 생성을 강등하지 않는다.
- 삭제 저널은 삭제를 시작한 데이터 디렉터리에만 있다(판본 미설치 PostgreSQL). 다른 데이터 디렉터리의 회수와 쓰기는 8절의 대조가 거부한다.

**옛 코드로 되돌리기.** #939 이전 코드의 회수는 앵커만 보고 `creating` 행을 `ready`로 올린다. 되돌리기 전에 다음을 한다.

1. 팩 쓰기를 멈춘다.
2. 그래프 저장소가 열린 상태에서 `packs repair-registry --older-than 0 --apply`를 실행한다.
3. `SELECT count(*) FROM packs WHERE status = 'creating'`이 0인지 확인한다. 0이 아니면 되돌리지 않는다. 회수 결과의 `reason`이 남은 이유를 알린다(그래프 조회 불가, 해석할 수 없거나 미래인 시각).

재현: `pytest tests/test_issue939_pack_create_incomplete.py -q`.

### 8. 한 PostgreSQL의 팩에 쓰는 데이터 디렉터리는 하나다 (#947)

팩 쓰기는 데이터 디렉터리의 `write.lock`으로 서로를 배제한다. 판본 미설치 PostgreSQL의 멈춘 삭제 저널도 그 디렉터리에 있다. 데이터 디렉터리가 다른 두 프로세스가 한 PostgreSQL에 쓰면 두 장치가 모두 빠진다. 그래서 처음 쓴 디렉터리에 데이터베이스를 묶고, 다른 디렉터리의 쓰기를 거부한다.

- **식별자.** 디렉터리의 `data-dir-id` 파일과 PostgreSQL의 한 행짜리 표 `write_data_dir`에 같은 임의 값을 둔다. 첫 쓰기가 둘을 만든다. 읽기만 하는 프로세스는 만들지 않는다. 값에 경로나 호스트 이름은 없다. 표는 쓰는 행이 있는 스키마마다 둔다. 접속의 첫 스키마(등록부와 벡터)와 그래프와 문서 저장소의 스키마이고, 보통은 둘 다 `public`이다. 파일의 권한은 umask를 따른다. 디렉터리를 함께 쓰는 프로세스가 모두 읽을 수 있어야 한다.
- **거부하는 것.** 팩 내용과 등록 행을 바꾸는 트랜잭션이다. 저장소 메서드를 직접 부르는 스크립트도 걸린다. 오류는 `DataDirMismatchError`이고 원인과 명령을 적은 고정 문장을 응답에 싣는다. REST는 503과 같은 문장을 준다. 요청은 옳고, 운영자가 조치해야 끝나는 상태이기 때문이다. `data-dir-id` 파일이 없거나, 깨졌거나, 읽을 수 없어도 거부한다. 표가 없는 데이터베이스로 바뀌면 그때의 쓰기 하나를 거부하고 다음 쓰기가 다시 묶는다.
- **거부하지 않는 것.** 읽기, 판본 쓰기의 미리보기, 사용자와 토큰, 감사 기록, 과금, 기본 팩의 등록 행, 영향 분석과 레버 모의의 기록, 판본 설치다. 이것들은 `write.lock`으로 배제하지 않거나, 다른 세션이 없을 때만 돈다. 새 데이터베이스를 채우는 `migrate_sqlite_to_pg.py`는 묶지 않고 쓴다. 이미 다른 디렉터리에 묶인 데이터베이스면 시작할 때 거부한다.
- **견주는 디렉터리.** 쓰는 스레드가 쥔 `write.lock`의 디렉터리다. 쥔 잠금이 없으면 `LOCAL_DATA_DIR`이다. 팩 삭제의 잠금과 저널도 같은 디렉터리에 둔다.
- **새 코드에서.** PostgreSQL의 팩이나 등록 행을 바꾸는 트랜잭션은 `opencrab/stores/_pg_data_dir.py`의 `pack_write`로 연다. 표 이름에 스키마를 직접 적으면 `schema`로 넘긴다. 저장소의 쓰기 연결과 `PgUnitOfWork`는 이미 이 함수를 쓴다.

**디렉터리 옮기기.** 데이터 디렉터리째 옮기면 식별자도 함께 가므로 할 일이 없다. 새 디렉터리로 바꾸려면 다음을 한다.

1. 이전 디렉터리를 쓰는 프로세스를 모두 멈춘다.
2. 이전 디렉터리의 `delete-pack-journals`가 비었는지 확인한다. 저널이 있으면 6절대로 삭제를 먼저 끝낸다. 남겨 두면 나중에 `delete_pack(resume=True)`가 새 내용까지 지울 수 있다.
3. 새 디렉터리를 `LOCAL_DATA_DIR`로 두고 `opencrab claim-data-dir`로 지금 상태를 본다. 이 실행은 읽기만 한다.
4. `opencrab claim-data-dir --apply`를 실행한다. 이전 디렉터리의 다음 쓰기는 거부된다.

덤프를 복원한 데이터베이스는 원래 디렉터리에 묶여 있다. 다른 디렉터리로 쓰는 사본에서는 4번을 실행한다.

**한계.** 데이터 디렉터리를 복사해 두 곳에서 함께 쓰는 것은 알아내지 못한다. 대조한 뒤 확정하기 전에 다른 프로세스가 주인을 바꾸는 것도 막지 못하므로 1번을 지킨다.

재현: `pytest tests/test_issue947_pg_data_dir.py -q`(PostgreSQL이 필요하다).

## 팩의 소유 여부와 세 시각 (#504)

MCP `content_pack_list`, REST `GET /api/packs`와 CLI `packs list`가 팩마다 같은 네 값을 낸다. 값은 등록부 `packs` 행에서만 읽는다. 목록을 부를 때 내용을 훑지 않는다. 세 목록 모두 매니페스트 파일이 없는 팩도 낸다(#1057).

| 값 | 뜻 |
|---|---|
| `is_owner` | 부른 사용자가 소유자인지. 소유자의 식별자는 내지 않는다 |
| `created_at` | 팩을 만든 때 |
| `ingested_at` | 노드, 엣지, 원문이나 벡터를 마지막으로 넣은 때 |
| `updated_at` | 내용을 넣거나 지운 때, 상태, 공개 범위, 제목이나 설명을 바꾼 때 가운데 마지막 |
| `forked_from` | 원본의 팩 id. 부른 사용자가 소유한 포크에만 있다(#1171). 원본이 지워졌거나 비공개여도 이름은 준다 |

시각은 `YYYY-MM-DDTHH:MM:SSZ` 형식의 UTC다. 모르면 `null`이다. 열이 생기기 전에 만든 팩의 `ingested_at`은 다음에 내용을 넣을 때까지 `null`이다.

| 쓰기 | `ingested_at` | `updated_at` |
|---|---|---|
| 노드, 엣지, 원문, 청크와 판본 쓰기, 포크의 복사본, 이동의 도착 팩, `backfill-pack-id --apply`가 행을 준 팩 | 바뀜 | 바뀜 |
| 증분 적재의 정리와 마감 삭제, 이동의 출발 팩, 옛 원문만 지우는 판본 이관 | 그대로 | 바뀜 |
| 팩 앵커 노드 쓰기, 상태와 공개 범위 변경, 제목과 설명 변경(`packs set-title`) | 그대로 | 바뀜 |
| `repair-rows --apply`가 고친 행의 팩과 그 행을 잃은 팩 | 그대로 | 바뀜 |
| 다른 팩의 노드나 팩을 지울 때 함께 지워진 엣지와 문서의 소유 팩 | 그대로 | 바뀜 |
| 읽기, 거부되거나 되돌린 쓰기, dry-run, 입력이 저장된 값과 같은 증분 적재와 판본 쓰기, 그래프가 이미 같은 값으로 가진 엣지의 쓰기, 지울 것이 없는 삭제 | 그대로 | 그대로 |

노드와 원문의 단건 쓰기와 전량 적재는 값이 같아도 저장소에 다시 쓰므로 두 시각을 바꾼다.

앵커는 팩 자체의 기록이라 내용으로 세지 않는다. 그래서 막 만든 팩은 `node_count`가 1이고 `ingested_at`이 `null`일 수 있다.

- 단일 SQLite와 공유 작업 단위를 쓰는 PostgreSQL은 내용과 시각을 한 트랜잭션에 쓴다. 다섯 파일은 내용을 저장한 뒤 시각을 따로 쓴다. 이때 시각 쓰기가 실패하면 경고만 남고 내용은 남는다. 그사이 팩이 지워지고 같은 이름으로 다시 만들어졌으면 새 팩의 시각은 바꾸지 않는다. 구분은 `created_at`으로 한다. SQLite의 값은 초 단위라, 만든 팩을 같은 초 안에 지우고 다시 만들면 구분하지 못한다. 내용을 저장한 뒤 시각을 쓰기 전에 프로세스가 멈추면 시각이 빠진다. 다음 쓰기가 다시 채운다.
- 같은 초에 다시 쓰면 행을 바꾸지 않는다.
- PostgreSQL의 쓰기는 그래프 쓰기 잠금, 팩 행, 나머지 행의 순서로 잠근다. 새 쓰기 경로도 이 순서를 지킨다(`PgUnitOfWork.lock_pack`). 호출자가 연 작업 단위 안에서 부른 증분 노드 적재와 마감은 첫 쓰기 전에 두 잠금을 순서대로 잡는다. 그 단위가 앞서 원문만 써서 팩 행을 이미 잡았으면 순서를 지킬 수 없으므로, 한 단위에 원문 쓰기와 그래프 쓰기를 섞는 호출자는 `lock_pack`에 그래프를 주어 먼저 부른다.
- `packs repair-registry`는 `updated_at`으로 `creating` 행의 나이를 잰다. 내용을 쓰는 동안에는 나이가 다시 0이 된다.
- 저장소에 직접 쓰는 `scripts/`의 일회성 수리와 벤치 스크립트는 시각을 남기지 않는다. 새 내용 쓰기 경로를 만들면 저장이 성공한 자리에서 `ownership.record_pack_write`를 부르고 `tests/test_pack_dates.py`에 사례를 더한다.

열의 이관과 옛 코드로 되돌리는 절차는 [이관 안내 17절](migrations.md#17-팩-주입-시각-열과-옛-코드로-되돌리기)에 있다.

재현: `pytest tests/test_pack_dates.py -q`.

## 팩 정합성 진단 (#237)

`opencrab packs audit`은 저장소 사이가 어긋난 행을 찾는다. 읽기만 한다. 표나 색인을 만들지 않고 `write.lock`을 잡지 않는다.

```bash
opencrab packs audit PACK_ID              # 팩 하나
opencrab packs audit --all                # 전체. 팩별 결함 수와 소유 팩이 없는 행도 낸다
opencrab packs audit --all --json-values  # 저장된 JSON이 표준 JSON인지도 본다. 속성 본문을 모두 읽는다
opencrab packs audit PACK_ID --provenance # 출처 필드가 채워진 수도 센다. 판정하지 않는다
opencrab packs audit --all --file <백업 세트>/single.db
```

종료 코드 0은 통과나 경고, 1은 실패 판정, 2는 진단하지 못함이다. 잠기거나 깨진 파일과 옛 열 구성은 `store_unreadable`(종료 코드 2)이다. 결과는 JSON이다(`schema`는 `localcrab.pack-audit/v1`). `checks`는 전체 건수를 싣는다. 보통 id를 세고 엣지 검사는 엣지를 센다. `rows_without_pack`과 `json_not_standard`는 행 수, `vector_table_not_configured`는 표 수를 센다. 예시 id는 `--limit`개까지다. 본문과 속성 값은 싣지 않는다.

### 검사

실패는 읽는 사람이 틀리거나 빠진 결과를 보는 상태다. 경고는 읽기 결과를 바꾸지 않거나, 바꿔도 다른 검색으로 찾을 수 있거나, 계약이 남겨 두기로 한 상태다.

| 검사 | 뜻 | 판정 |
|---|---|---|
| `edge_endpoint_missing` | 엣지의 끝점이 그래프에 없다 | 실패 |
| `edge_endpoint_type_differs` | 엣지에 적힌 끝점의 형이 노드의 형과 다르다 | 실패 |
| `edge_endpoint_owner_differs` | 끝점의 소유 팩이 엣지의 팩과 다르다 | 경고 |
| `edge_not_in_grammar` | 관계가 두 끝점의 실제 공간 사이에 문법이 허용하지 않는 것이다. 예시는 `출발 id -[관계]-> 도착 id`다 | 경고 |
| `relation_requirement` | 유형 스키마가 요구하는 관계의 개수를 채우지 못하거나 넘은 노드다(#1093). 노드 하나가 요구 둘을 어겨도 `count`에는 한 번 센다. `requirements`에는 요구마다의 노드 수(`nodes`), 어긴 수(`unmet`)와 예시가 있다. 선언과 세는 규칙은 [관계의 요구](#관계의-요구-1093)에 있다 | 경고 |
| `claim_promoted_without_evidence` | 상태가 `promoted`인데 유형 스키마가 요구하는 근거가 없는 `Claim`이다(#1090). `relation_requirement`에도 센다. 근거가 나중에 지워졌거나 파일이 그렇게 적은 것이다. 근거를 잇거나 상태를 `rejected`로 바꾼다 | 경고 |
| `causal_basis_missing` | 인과를 뜻하는 관계의 엣지에 `method`나 `evidence_ids`가 없거나 값이 틀리다(#1091). `relations`에는 관계마다의 엣지 수(`edges`), 방법이 없는 수(`without_method`), 근거가 없는 수(`without_evidence_ids`)와 예 하나가 있다. 규칙은 [인과 관계의 방법과 근거](#인과-관계의-방법과-근거-1091)에 있다 | 경고 |
| `causal_evidence_missing` | 인과 엣지의 `evidence_ids`에 적힌 id가 그래프에 없거나 `evidence` 공간의 노드가 아니다. 엣지마다 한 번 세고 예시는 그 id다 | 경고 |
| `graph_missing` | 노드 문서만 있고 그래프 노드가 없다 | 실패 |
| `document_missing` | 그래프 노드의 문서가 없다 | 실패 |
| `document_type_differs` | 같은 공간의 문서와 그래프 노드의 형이 다르다 | 실패 |
| `document_space_differs` | 문서가 그래프 노드와 다른 공간에 있다 | 실패 |
| `property_space_differs` | 같은 공간의 문서에 적힌 속성 `space`가 그래프 노드의 공간과 다르다(#1169). 문서를 읽는 도구가 그 값을 보인다 | 경고 |
| `document_owner_differs` | 문서와 그래프 노드의 소유 팩이 다르다 | 실패 |
| `source_owner_differs` | 원문의 소유 팩이 그래프 노드(없으면 노드 문서)와 다르다 | 실패 |
| `vector_owner_differs` | 벡터의 소유 팩이 그래프 노드와 다르다. 그래프 노드가 없으면 노드 문서, 문서도 없으면 원문과 비교한다. 파티션과 메타데이터의 `pack_id`가 다른 벡터도 여기에 든다. 팩으로 한정한 검색에 나오지 않기 때문이다 | 실패 |
| `vector_orphan` | 벡터의 id가 그래프, 노드 문서, 원문에 없다 | 실패 |
| `vector_text_differs` | 벡터의 글이 그 id의 원문이나 노드의 글이 아니다(#1165). 의미 검색이 그 글로 찾고 그 글을 보인다 | 실패 |
| `vector_text_incomplete` | 노드의 벡터에 저장된 글에 그 노드의 본문 속성(이름, 라벨, 설명 등)의 값이 없다(#1268). 뜻으로 찾는 검색에 나오지 않고 낱말로만 찾을 수 있다. `fields`에 빠진 속성의 이름과 노드 수가 있다. `packs repair-rows`(단일 SQLite)가 고친다 | 경고 |
| `vector_missing` | 본문이 있는 원문에 벡터가 없다(#1129). 의미 검색에 나오지 않고 낱말로만 찾을 수 있다. 노드가 없는 원문도 센다. `packs repair-rows`(단일 SQLite)가 고친다 | 경고 |
| `source_node_missing` | 원문의 `metadata.node_id`가 가리키는 노드가 그래프에 없다. 노드가 없는 문서 이름도 여기에 든다. 값이 글이 아니거나 비었거나 원문의 id와 같으면 세지 않는다. | 경고 |
| `source_node_owner_differs` | 원문의 `metadata.node_id`가 다른 팩의 노드를 가리킨다. 원문 id와 다른 참조만 원문의 팩에서 행마다 한 번 센다. | 경고 |
| `node_type_unknown` | 문법에도 설치한 스키마 팩에도 없는 유형의 노드다. `types`에 유형 이름과 수가 있다(많은 순서로 40가지까지) | 경고 |
| `node_space_differs` | 유형은 알지만 노드가 그 유형의 공간에 있지 않다. `spaces`에 유형, 공간, 맞는 공간과 수가 있다. 문법에 없는 공간은 이름을 싣지 않고 `null`로 적는다 | 경고 |
| `pack_unregistered` | 행의 소유 팩이 팩 등록부에 없다 | 실패 |
| `pack_partial`, `pack_creating` | 팩의 상태가 `partial`, `creating`이다 | 실패, 경고 |
| `vector_table_not_configured` | 설정 밖의 벡터 표 중 행이 있는 표의 수를 센다. 팩 하나를 보더라도 표 이름과 전체 행 수만 알린다. 그 행의 소유와 내용은 검사하지 않는다. | 경고 |
| `rows_without_pack` | 소유 팩으로 쓸 `pack_id`가 없는 행 수를 센다. 벡터는 파티션 키에 팩이 빠진 행이 있을 때만 그 수를 싣는다. `source`나 `source_id` 태그만 있는 행은 `fallback_tagged`로 따로 센다(#325). `--all`에서만 본다. | 경고 |
| `json_not_standard` | 속성과 원문 및 벡터 메타데이터에 중복 키, `NaN`, `Infinity` 또는 깨진 JSON이 있는 행 수를 센다. `--json-values`에서만 본다. | 실패 |

`packs backfill-pack-id`의 소유 대조는 중복 키와 설정 밖의 벡터 표를 검사하지 않는다. 역보충 계획이 통과해도 이 두 문제로 삭제가 막힐 수 있다. 옛 저장소를 고치기 전에 `opencrab packs audit --all --json-values`로 확인한다.

`edge_endpoint_owner_differs`는 #148 이전의 엣지다. 새 쓰기는 거부하고 있는 엣지는 지우지 않는다(#696, [규칙](#3-3-엣지와-양-끝-노드는-한-팩에-있다-148-353-696)). 이 엣지는 두 팩을 모두 읽을 수 있는 사용자에게만 나온다. `ontology_list_edges`에 팩을 주면 엣지가 속한 팩의 목록에 나온다(#1297). 다른 조회는 한 팩으로 한정하면 뺀다.

`edge_not_in_grammar`는 #1103 이전에 두 id를 바꾸거나 공간을 틀리게 적어 저장된 엣지다. 문법이 바뀌어 지금은 맞지 않는 옛 엣지도 여기에 든다. 공간은 노드에 저장된 공간이고 없으면 유형의 공간이다. 끝점이 없거나 공간을 알 수 없는 엣지는 판정하지 않는다. 팩 파일에서 온 엣지는 파일을 고쳐 증분 적재하면 옛 엣지가 지워진다. 저장할 엣지가 하나도 없는 파일이면 마감이 엣지를 지우지 않는다. MCP나 REST로 쓴 엣지는 바른 엣지를 새로 쓴다. 틀린 엣지만 지우는 도구는 없다.

`vector_text_differs`는 원문과 노드가 칸 하나를 나눠 쓰는 id에서 앞 판이 남긴 것이다([규칙](#3-0-같은-id의-원문이-있으면-노드-쓰기는-벡터를-쓰지-않는다529-1165)). 두 가지가 있다. 원문이 있는데 칸에 노드의 글이 있으면 원문이 의미 검색에 나오지 않는다. 원문을 지웠는데 칸에 그 글이 남아 있으면 지운 글이 의미 검색에 나온다. 원문이 있으면 벡터의 소유 팩이 원문과 같을 때 원문의 글과 견준다. 원문이 없으면 노드의 글이 id로 시작하는지만 본다. 포크가 복사한 노드의 벡터에는 원본의 id가 있으므로 id 끝의 포크 표시(`~`와 16진수 12자)를 뗀 id도 받는다. 도구가 팩 id로 만든 id는 포크가 앞의 팩 id도 바꾸므로(#1232) 그것을 뺀 나머지만 견준다. 지운 글이 우연히 그 id의 낱말로 시작하는 것은 세지 않는다. `packs repair-rows`가 고친다.

`vector_text_incomplete`는 노드의 속성만 나중에 바뀌고 벡터는 다시 쓰지 않은 것이다(#1268). 단일 SQLite의 쓰기와 적재는 이런 행을 만들지 않는다. 다섯 파일에서는 노드를 바꿔 쓰다 임베딩과 옛 벡터 삭제가 모두 실패해도 남는다. 같은 노드를 다시 쓰거나 전량 적재하면 낫는다. 글 전체가 같은지는 보지 않는다. 값이 글 어디에든 있으면 맞다. 그래서 속성의 차례가 다른 글, `space`나 `id`가 더 든 글, 이름은 없지만 같은 값의 `statement`나 `title`이 든 글은 세지 않는다. 목록과 사전은 안의 값이 모두 있으면 된다. 키의 이름과 차례는 보지 않는다. 벡터가 없는 노드, 본문 속성이 없는 노드, 원문이 있는 id, 소유 팩이 그래프와 다른 벡터와 포크가 복사한 벡터는 보지 않는다. 다음도 세지 않는다. 짧은 값이 id나 다른 속성의 글 안에 우연히 있는 노드, 앞 65,536자가 같고 그 뒤만 다른 문자열, 본문이 아닌 속성만 바뀐 노드다. 이름이 빠진 벡터를 복사한 포크는 원본을 고쳐도 그대로다. 포크에서 그 노드를 다시 쓰면 채워진다. 판본이 소유한 id는 수리가 [건너뛰므로](#건너뛰는-이유) 경고가 남는다.

`vector_missing`은 적재나 쓰기 때 임베딩이 실패했거나, 벡터를 만들지 않는 도구가 원문을 쓴 것이다. 앞 판의 `scripts/import_obsidian_vault.py`가 그런 도구였다. 같은 vault를 다시 가져오면 채워진다(#1212). 이때도 원문이 의미 검색에 나오지 않으므로 센다. 파일로 적재한 팩은 같은 파일의 증분 적재로도 채워진다. 도구로 넣은 원문은 단일 SQLite에서는 `packs repair-rows`가 채우고, 다섯 파일에서는 같은 원문을 다시 보내면 채워진다. 판본이 소유한 원문과 `pack_id`가 없는 원문은 수리가 [건너뛴다](#건너뛰는-이유). 그런 원문의 경고는 수리 뒤에도 남는다.

`property_space_differs`는 #1169 이전에 속성 `space`를 다르게 적어 보낸 노드다. 그래프는 노드의 공간으로 바꿔 저장했고 문서와 벡터의 글에는 받은 값이 남았다. `null`과 글이 아닌 값도 센다. 지금은 도구와 REST가 거부하고 적재기가 그 값을 빼므로 새로 생기지 않는다. 증분 적재는 속성 `space`를 견주지 않으므로 같은 파일로는 고쳐지지 않는다. 파일에서 그 노드의 다른 속성을 하나라도 바꿔 증분 적재하면 문서와 벡터도 함께 맞는다. `packs repair-rows`의 대상이 아니다.

`source_node_owner_differs`가 나오면 원문의 팩에서 `chunks.jsonl`의 해당 행을 고친다.
`metadata.node_id`를 지우거나 같은 팩의 노드 id로 바꾸고 그 팩을 다시 적재한다.
`packs audit`으로 경고가 사라졌는지 확인한다. 다른 팩의 노드는 고칠 필요가 없다.

`node_type_unknown`과 `node_space_differs`는 옛 경로로 들어온 노드나, 스키마 팩을 지운 뒤 남은 노드다. 적재기의 변환표(`NODE_TYPE_OVERRIDE`)에 있는 이름도 문법에 없으면 모르는 유형이다. 적재기는 그 이름을 문법의 유형으로 바꿔 저장하므로 지금은 그런 노드가 생기지 않는다. 공간은 노드의 속성에 적힌 것을 먼저 보고, 없으면 열의 값을 본다. 공간이 없는 노드는 세지 않는다. 이 둘과 `source_node_missing`은 같은 원본을 증분 적재해 고친다. 열의 공간은 맞고 속성의 공간만 다른 노드는 증분 적재가 같은 노드로 보고 건너뛴다. 파일에서 그 노드의 속성을 하나라도 바꿔 적재하면 공간도 함께 맞는다. 원문이 가리키는 노드가 원본에도 없으면 원본을 고쳐 적재한다. 원본에 없는 행의 유형, 공간과 원문 참조를 복구하는 도구는 없다. 일반 속성은 `ontology_update_node`로 고친다.

어긋남 하나가 두 팩에 걸치면 두 팩의 진단에 모두 나온다. 단, `source_node_owner_differs`는 원문을 가진 팩에만 나온다.
전체 진단의 총 건수는 한 번만 센다. `packs_with_findings`의 팩별 건수는 그 팩만 진단한 결과와 같다.

### 결함으로 세지 않는 것

- 원문과 벡터만 있고 그래프 노드가 없는 id. fork의 원문 복사, 청크 적재, 노드 id로 쓸 수 없게 긴 원문 id가 이런 행을 만든다. 행 수는 `counts.sources_only`에 있다.
- 제목 백필이 만든 앵커(`dataset:<팩 id>`이고 `created_by`가 `title-backfill`인 `Dataset`)의 없는 문서. 행 수는 `counts.title_anchors`에 있다.
- 노드와 엣지의 등록부(`ontology_nodes`, `ontology_edges`)의 행. 있든 없든 보지 않는다. [아래](#노드와-엣지의-등록부에는-쓰지-않는다-635)에 까닭이 있다.
- 벡터도 원문도 없는 노드. 쓰기가 실패한 것과 도구가 일부러 비운 것을 저장소만 보고는 가릴 수 없다. 수는 `counts.nodes_without_vector`에, 유형별 수는 `nodes_without_vector`에 있다(40가지까지). 판본의 노드는 언제나 벡터 없이 쓰므로 이 수에 넣지 않는다. 팩의 앵커도 넣지 않는다. 앵커는 팩의 기록이고 내용이 아니다. 앵커가 벡터를 잃은 것은 이 진단에 나오지 않는다.
- fork가 만든 원문의 없는 벡터. fork는 원본에 벡터가 없으면 복사본에도 만들지 않는다. fork한 뒤에 잃은 것과 가릴 수 없다. 수는 `counts.forked_sources_without_vector`에 있다. fork의 원문은 id 끝의 fork 표시(`~`와 16진수 12자)로 안다. 직접 지은 id가 그렇게 끝나도 여기에 센다.
- 엣지가 없는 노드.
- 소유 팩이 없는 옛 노드로 가는 엣지. 그 노드는 `rows_without_pack`이 센다.

벡터를 읽지 못하는 배치에서는 벡터의 검사와 위의 두 수가 결과에서 빠진다. 보지 않은 것은 `not_checked`에 이유와 대신 쓸 명령을 적는다. 원문이 빠짐없이 적재됐는지는 알 수 없으므로 `coverage_mode`는 `best_effort`다.

### 노드와 엣지의 등록부에는 쓰지 않는다 (#635)

`ontology_nodes`와 `ontology_edges`는 노드와 엣지의 id를 그래프와 따로 적던 표다. 질의와 인가는 이 표를 읽지 않았고, 그래프와 어긋난 행은 진단과 수리의 대상이 되고 팩 삭제를 멈추게 했다. 이제 어떤 쓰기도 이 표에 행을 더하지 않는다. 팩의 등록 행(`packs`)은 그대로다.

- 표와 앞 판이 쓴 행은 남는다. 앞 판으로 되돌려도 동작한다. 그 사이에 쓴 노드는 앞 판의 진단에서 `registry_missing` 경고로 나온다.
- 단일 SQLite와 판본을 설치한 PostgreSQL의 팩 삭제는 그 팩의 남은 행을 함께 지운다. 형이 그래프와 달라도 지운다. 다섯 파일과 그 밖의 PostgreSQL에서는 전과 같이 남는다. 증분 적재는 노드가 떠난 공간의 행을 지운다.
- 진단의 `registry_missing`과 `registry_type_differs`는 없어졌다. `packs repair-rows`도 이 표를 보지 않고 쓰지 않는다.
- 쓰기의 답에 `stores.sql`이 있으면 값은 `skipped (registry not written)` 하나다. 실패가 아니다. 그래프 노드를 만들지 않은 원문의 답에는 전과 같이 이 키가 없다.
- PostgreSQL에서 256자를 넘는 id의 노드와 엣지도 저장에 성공한다. 전에는 이 표의 열 길이 때문에 실패로 답했다. fork가 만드는 id의 상한(256자)은 그대로다.

재현: `pytest tests/test_issue635_registry_not_written.py -q`.

### 소유 팩

행의 소유 팩은 비어 있지 않은 문자열 `pack_id`다. 이관한 이름은 `[`나 `{`로 시작해도 된다. 빈 값, `0`, `false`는 없는 것이다. 다른 숫자, 객체와 배열은 어느 팩의 조회에도 걸리지 않으므로 소유 팩이 없는 행(`rows_without_pack`)으로 센다. 원문에 `pack_id`가 없으면 `source`를 본다. `source`에는 파일 이름 같은 출처도 들어가므로 등록된 팩의 이름일 때만 소유 팩으로 읽는다. 벡터의 소유 팩은 `vec0` 표의 파티션 값이고, 메타데이터의 `pack_id`가 그것과 같아야 한다.

### 스냅숏과 비용

- 단일 SQLite 파일은 읽기 트랜잭션 하나에서 모든 표를 본다(`snapshot`이 `single`). 진단하는 동안 확정된 쓰기는 결과에 섞이지 않는다. 진단하는 동안 WAL 체크포인트는 그 스냅숏 뒤의 프레임을 되돌려 쓰지 못한다.
- 다섯 파일 배치는 파일 사이에 공통 스냅숏이 없다(`snapshot`이 `per_file`). 읽기 트랜잭션을 열지 않으므로 서비스의 쓰기를 막지 않는다. 진단하는 동안 어느 파일이든 커밋이 있으면 `store_changed`(종료 코드 2)로 끝난다. 쓰는 프로세스가 없을 때 다시 실행한다. 쓰는 프로세스가 파일 하나를 확정하고 다음 파일을 아직 확정하지 않은 사이에 진단이 시작하고 끝나면 이 검사로도 알 수 없다. 결함이 나오면 쓰기가 끝난 뒤 다시 확인한다.
- 팩 하나의 진단은 그 팩의 행과, 그 팩의 노드에 닿은 엣지만 읽는다. 같은 id를 다른 팩의 행이 쓰면 소유를 견주려고 그 행도 읽는다. 원문이 가리키는 노드와 다른 팩의 원문은 소유 팩만 읽고 본문은 읽지 않는다. 벡터는 청크마다 파티션 값 하나를 더 읽는다. 벡터와 원문의 글은 읽어 견주고 버린다. 팩 색인이 없는 표는 한 번 전체를 훑고 `full_scans`에 이름을 적는다. 메모리는 id 수가 아니라 묶음, 벡터 청크, 팩, 그리고 유형 이름의 수를 따른다. `relation_requirement`만 요구에 맞는 엣지가 있는 노드마다 수 하나를 쥐므로 그 노드의 수에 비례한다. 판정은 같다. 노드 문서와 원문의 팩 색인은 새 저장소에 처음부터 있고, 있는 저장소에는 `opencrab packs document-indexes --apply`가 만든다([절차](migrations.md#16-문서-저장소의-선택-색인)).
- 전체 진단은 모든 행을 읽는다. 서비스가 도는 저장소 대신 백업 세트를 `--file`로 볼 수 있다. 백업에는 설치한 스키마가 없으므로 `relation_requirement`, `node_type_unknown`, `node_space_differs`는 이때도 지금 프로세스의 선언을 쓴다. 그 백업의 스키마 팩을 설치하지 않은 데이터 폴더에서 보면 맞는 유형도 `node_type_unknown`으로 나온다.
- PostgreSQL 배치는 지원하지 않는다(종료 코드 2). pgvector를 쓰는 로컬 배치는 벡터 검사만 빠진다.

시험: `pytest tests/test_pack_audit.py -q`. 검사마다 양성 대조군이 있다.

## 관계의 요구 (#1093)

"주장에는 근거가 하나 이상 있어야 한다" 같은 요구는 유형 스키마(`opencrab/schemas/types/*.yaml`)의 `relations` 절에 적는다. 적재 전 검사, `packs audit`, 엣지 하나의 쓰기가 같은 선언을 읽는다.

```yaml
relations:
  - relation: [cites, supports]   # 이 가운데 아무 관계나 센다. 하나면 이름만 적는다
    direction: out                # 이 노드에서 나간다. in이면 들어온다
    space: evidence               # 상대 노드의 공간
    min: 1                        # min과 max 가운데 하나는 적는다
    severity: warn                # warn(기본)이나 reject. reject는 max를 넘는 단건 쓰기를 막는다
```

- 관계와 방향은 저장된 그래프의 것이다. 교환 파일의 라벨과 방향은 적재기의 함수로 풀어서 견준다.
- 절이 없는 유형은 그 공간의 기본 유형(`SPACE_DEFAULT_TYPE`)의 절을 쓴다. 스키마 팩이 설치한 유형도 같다. 요구를 없애려면 `relations: []`를 적는다.
- 지금 선언은 넷이다. `Claim`은 들어오는 `supports`, `Policy`는 나가는 `cites`나 `supports`, `Outcome`과 `Lever`는 나가는 `evidenced_by`가 `evidence`와 하나 이상 있어야 한다. 모두 경고다.

세는 규칙은 하나다(`opencrab.pack.gates.relations.RequirementCount`). 서로 다른 엣지를 세고, 엣지와 양 끝 노드가 같은 팩일 때만 센다. 개정본 노드(예약 id)와 앵커(id가 `dataset:`으로 시작하는 `Dataset`)는 세지 않고 판정하지도 않는다.

적재 전 관계 검사는 노드 id마다 첫 행만 본다(#1192). 첫 행이 거부되면 같은 id의 뒤 행과 그 id에 닿는 엣지도 세지 않는다.
`grade_pack`의 입력 행 수와 추적성 분모는 그대로다.

`Pack.edge`로 주장이나 정책에서 근거를 향해 `contradicts`를 적으면 빌더가 방향을 뒤집는다.
자료를 가리키면 그 자료의 첫 근거를 쓴다. 근거가 없으면 엣지를 빼고 `save()`가 알린다.
`ev()`를 나중에 불러도 `validate()`와 `save()`가 방향을 맞춘다. 직접 가리킨 근거는 `node()`로 등록해도 된다.
반박은 `Claim`과 `Policy`의 기본 근거 요구를 채우지 않는다.

| 읽는 곳 | 보는 것 |
|---|---|
| 적재 전 검사(`count_rows`, `grade_pack`의 `relations`) | 적재기가 저장할 노드와 엣지로 `min`과 `max`를 본다. 적재기가 거부할 행은 근거가 아니다 |
| `packs audit`의 `relation_requirement` | 저장된 그래프에서 `min`과 `max`를 본다 |
| 엣지 하나의 쓰기(MCP, REST, CLI 추출) | 양 끝 노드의 `max`를 본다. 넘으면 `reject`는 저장하지 않고 이유를 알리며, `warn`은 저장하고 답에 `warnings`를 싣는다. `min`은 노드를 엣지보다 먼저 쓰므로 알리지 않는다 |

적재 전 검사와 진단은 새 팩이나 전체 교체 적재가 실패와 건너뜀 없이 끝났을 때 같은 노드를 낸다. 한계는 이렇다.

- 증분 적재에 남은 옛 엣지는 진단만 본다. 판본 입력이 만든 논리 대상도 진단에만 나온다.
- 적재기와 복제의 쓰기(`origin="server"`)에서는 `max`를 보지 않는다. 증분 적재는 새 엣지를 쓴 뒤 옛 엣지를 지우므로, 거부하면 둘 다 없어진다.
- 단일 SQLite와, 저장소들이 작업 단위 하나를 함께 쓰는 PostgreSQL은 엣지를 쓰는 트랜잭션 안에서 센다. 다섯 파일과 작업 단위가 없는 PostgreSQL(지금의 기본 구성)은 세기와 저장이 따로다. 그래서 같은 `write.lock`을 잡는 공개 입구끼리만 동시 쓰기가 막히고, 잠금 없이 라이브러리로 직접 쓰면 둘이 함께 최대 개수를 넘을 수 있다. 넘은 노드는 `packs audit`이 알린다.
- `scripts/`의 적재 스크립트는 `warnings`를 출력하지 않는다. 팩을 만드는 도구(`opencrab.pack.build`)가 파일을 만들며 출력하는 "evidence_refs 없는" 안내는 이 선언을 읽지 않는 별도 안내다.

시험: `pytest tests/test_relation_requirements_1093.py -q`.

## 인과 관계의 방법과 근거 (#1091)

"레버를 올리면 성과가 오른다" 같은 관계는 어떻게 알았는지와 무엇이 근거인지를 엣지의 속성으로 적는다. 엣지에는 엣지를 이을 수 없으므로 근거도 속성이다.

| 속성 | 값 |
|---|---|
| `method` | `experiment`(바꿔 보고 확인했다), `data_analysis`(자료를 분석했다), `source_claim`(원문이 그렇게 말한다), `model_extraction`(모델이 글에서 뽑았다) 가운데 하나 |
| `evidence_ids` | 근거 노드(`evidence`)의 id 목록. 하나 이상이다 |

- 인과를 뜻하는 관계는 문법의 뜻 표(`opencrab/grammar/meanings.py`)에서 `causal`로 표시한 것이다. `ontology_manifest(relation="raises")`의 답에 표시와 두 속성의 뜻이 나온다. `predicts`는 "이른 신호이고 늘 원인은 아니다"라는 뜻이라 표시하지 않는다.
- 둘 다 선택이고 빠져도 저장한다. `method`가 네 값이 아니거나 `evidence_ids`가 글의 목록이 아니면 없는 것으로 본다. `confidence`는 방법이 아니다.
- 저장한 엣지에는 [속성 변경 도구](mcp-tool-catalog.md#엣지의-속성-변경-1179)나 `PATCH /api/edges`로 나중에 더할 수 있다.
  서버가 읽은 지문으로 `update_edge`만 부르므로 그사이 지워진 엣지가 되살아나지 않는다.
  옛 복합 키 저장소에서는 같은 출발 id, 관계, 도착 id로 여러 행이 가능하다. 일반 쓰기처럼 이관 전에는 조회 단계에서 거부한다.
- 파일이 원본이면 파일도 고친다. 다음 증분 적재(`load_edges(..., replace_changed=True)`)가 파일의 속성으로 되돌린다.
  교체를 끈 적재와 `ontology_add_edge`는 여전히 속성이 다르면 식별 충돌로 거부한다.

| 읽는 곳 | 하는 일 |
|---|---|
| 엣지의 쓰기(MCP, REST, CLI 추출) | 저장하고 답의 `warnings`에 빠진 것을 적는다. `pack_create`, `pack_ingest`, `opencrab extract`는 같은 문장을 한 번만 싣고 엣지 수를 붙인다. `opencrab extract`는 파일마다 따로 센다. |
| 판본 기록(MCP, REST, CLI) | 요청의 내용 엣지에서 빠진 것을 묶음마다 `warnings`에 적는다. 같은 경고는 첫 엣지와 함께 한 번만 적고 여러 건이면 수를 붙인다. 재전송과 미리 보기에도 알린다. 적재기는 생략한다. |
| 적재 전 검사(`grade_pack`의 `causal_edges`) | 적재기가 저장할 엣지를 관계별로 센다. `versions.jsonl`이 있으면 개정본의 내용 엣지도 센다. 감점하지 않는다. `nodes.jsonl`에 읽을 노드가 없어 채점하지 못하는 팩은 판본만 있어도 세지 않는다 |
| `packs audit` | 저장된 엣지를, 개정본에서 나가는 것까지 같은 규칙으로 세고(`causal_basis_missing`), 근거 노드가 있는지 본다(`causal_evidence_missing`) |
| `ontology_list_edges`, `ontology_lever_simulate`, `ontology_versions`의 `content_edges` | 빠진 엣지에 `basis_missing`을 싣는다 |

`opencrab extract`는 뽑은 인과 엣지의 `method`를 늘 `model_extraction`으로 적는다. 프롬프트에서는 이런 관계에 `(causal)`을 붙이고, 글이 그렇게 말할 때만 쓰라고 한다.

포크는 인과 엣지의 `evidence_ids`에서 사본에도 노드로 있는 id만 새 id로 바꾼다. id의 목록이 아닌 값(글이 아닌 항목이 섞인 목록도 그렇다), 노드 없이 원문만 있는 id와 팩 밖의 id는 그대로 둔다. 개정본의 엣지와, 노드와 다른 엣지에 있는 같은 이름의 속성도 바꾸지 않는다. 그대로 둔 것 가운데 원본의 옛 id는 [`unverified_refs`](#포크가-남기는-것-1171)가 센다.

적재 전 검사와 진단은 새 팩이나 전체 교체 적재가 실패와 건너뜀 없이 끝났을 때 같은 수를 낸다. 판본은 `versions load`가 모든 줄을 저장했을 때다. 적재 전 검사는 적재기가 거부하는 줄에서 세기를 멈춘다.

시험: `pytest tests/test_issue1091_causal_basis.py -q`.

## 포크가 남기는 것 (#1171)

**원본의 이름.** 비공개 팩을 포크해 사본만 공개할 수 있다. 그래서 사본의 앵커 노드에는 포크라는 표시(`created_by`)만 적고 원본의 팩 id는 등록부에만 적는다. 원본은 사본의 소유자에게만 팩 목록의 `forked_from`으로 알린다. 앞 판이 만든 앵커에는 `forked_from` 속성이 저장돼 있다. 읽기 응답, 목록의 `where`와 `order_by`, 결과의 글은 이 앵커의 그 속성을 없는 것으로 본다. 저장된 행과 노드 색인은 고치지 않는다. 노드 색인이 그 이름만으로 찾은 앵커는 질의의 결과에서 뺀다. 남은 앵커에는 드문 이름의 표시(#1218)를 하지 않는다. 표시가 원본의 이름에서 왔을 수 있고, 어느 낱말이 드문지는 이 자리에서 알 수 없다. 다른 노드의 `forked_from`은 사용자의 속성이라 그대로다.

아래 것에는 원본의 이름이 남을 수 있다. 감추려면 공개하기 전에 본다.

- `new_pack_id`를 주지 않은 새 팩의 id(`<원본>-fork`). 주지 않은 `title`과 `description`은 원본의 글이다.
- 사용자가 정한 id와 글에 있는 이름. 포크는 id의 뒤에 접미사만 붙인다.
- 도구가 id를 만든 글을 판본의 논리 대상으로 기록했으면 그 글과 파생 본문의 id(아래), 그리고 `pack_create`가 넣은 제목. 판본의 행은 원본의 이름을 지닌 채 복사한다. 감추려면 원본에 적재할 때 `source_id`를 준다.
- 이 판보다 먼저 만든 사본과, 그것을 다시 포크한 사본에 있는 도구의 id(아래). 첫 원본의 이름으로 시작한다.
- 도구가 만든 id의 지문. 제목과 본문의 해시라서, 본문을 읽을 수 있는 사람은 짐작한 원본의 제목이 맞는지 확인할 수 있다.
- 앞 판이 만든 앵커의 BM25 점수. 색인의 글에 원본의 이름이 있어, 이름을 짐작한 사람은 다른 낱말과 함께 물어 점수의 차이로 확인할 수 있다. 새 앵커에는 이름이 없다.
- 복사한 노드의 벡터와, 앞 판이 만든 앵커의 벡터. 벡터의 글에 원본의 팩 id가 있어 검색 점수에 영향을 준다. 그 글은 응답에 나오지 않는다.

**도구가 만든 글의 이름 (#1232).** `source_id` 없이 온 글의 id는 `<팩 id>:doc:<지문>`이다. 포크는 이 꼴의 id(뒤에 `#text`들이나 앞선 포크의 접미사가 붙은 것도)만 `<새 팩 id>:doc:<지문>~<접미사>`로 바꾼다. 모양으로 가리므로, `<팩 id>:doc:manual`처럼 다르면 사용자가 정한 id로 보고, 사용자가 정한 id라도 `TextUnit`이나 노드 없는 원문이고 모양이 같으면 바꾼다. 그 id의 노드가 다른 유형이면 그 노드와 파생 본문의 id를 그대로 둔다. `pack_create`의 `text`로 만든 글에는 팩의 제목이 `title`로 들어가므로 사본에서는 사본의 제목으로 바꾼다. 새 팩 id가 길어 이 노드의 id가 256자를 넘으면 포크를 거부하고 아무것도 남기지 않는다. `new_pack_id`를 주지 않아도 원본의 id가 아주 길면 그렇다. 더 짧은 `new_pack_id`를 준다. 원본에 새 팩 id로 시작하고 지문까지 같은 id가 이미 있어도 거부하고 다른 `new_pack_id`를 달라고 답한다.

**남은 옛 id.** 포크는 노드와 원문에 새 id를 주고, 맨 위의 `node_id`, `source_id`, `document_id`, `source`, `id`에 있는 옛 id를 바꾼다. 원본에 없던 `node_id` 속성은 만들지 않는다. 인과 엣지의 `evidence_ids`도 바꾼다. 다른 이름의 속성, 목록과 객체 안의 값은 무엇을 뜻하는지 알 수 없으므로 바꾸지 않는다. 응답의 `unverified_refs`는 복사한 노드와 엣지의 속성에 그대로 남은 옛 id의 수이고, `unverified_refs_by_property`는 맨 위 속성 이름마다의 수다. 이름은 많은 것부터 스무 개까지 준다.

- 값 전체가 원본 팩의 노드, 원문이나 판본의 옛 id와 같은 것만 센다. 목록과 객체의 안도 본다. `"node:a"`처럼 섞인 글, 팩 밖의 id, 객체의 키는 세지 않는다.
- 적재기가 이름 없는 노드에 대신 적은 자기 id(`name`, `title`, `statement`)와 저장소가 적는 `space`와 `pack_id`는 세지 않는다.
- 원문과 벡터의 메타데이터는 세지 않는다.
- 우연히 옛 id와 같은 낱말도 센다. 이름을 보고 고칠지 정한다.

**거부의 까닭.** 노드, 엣지, 원문이나 벡터 가운데 하나라도 10%를 넘게 빠지면 포크를 거부한다. 오류는 비율과 함께 빠지는 것의 앞 셋과 까닭을 말한다. 스키마 팩을 강제로 지운 뒤에 그 유형의 노드가 남은 팩이 그렇다. 다시 설치하면 포크할 수 있다. 판본 팩은 하나라도 맞지 않으면 `version_fork_invalid_node`로 거부하고 `detail`이 논리 대상의 id와 까닭을 말한다.

시험: `pytest tests/test_issue1171_fork.py tests/test_issue1232_fork_own_text.py tests/test_fork_remap.py -q`.

## 출처 필드 (#1092)

글이 어느 원본의 어디에서 왔는지는 `provenance` 객체 하나에 적는다. 청크는 `metadata.provenance`, 근거 노드는 `properties.provenance`다. 교환 파일의 최상위 키는 늘리지 않는다. 모양과 읽기 규칙의 정본은 `opencrab/common/provenance.py`다.

```json
{"source_ref": "https://example.org/manual.pdf",
 "location": {"page": 12, "section": "3.2 설치", "char_start": 480, "char_end": 612},
 "retrieved_at": "2026-12-01T09:00:00Z",
 "extracted_by": {"name": "example-ocr", "version": "1.4"},
 "source_version": {"id": "2판", "modified_at": "2026-11-20", "sha256": "..."}}
```

- 다섯 필드는 모두 선택이다. 뜻과 표준 용어는 `opencrab manifest --space evidence`가 보여 준다.
- `opencrab ingest`는 BOM을 빼고 줄바꿈을 바꾸기 전 파일의 SHA-256을 `metadata.provenance.source_version.sha256`에 적는다.
  같은 팩에 같은 경로의 파일을 다시 적재하면 기존 `source_id`의 원문이 바뀐다. 앞 판이 저장한 첫 BOM도 이때 빠진다.
  질의는 파일 지문이 달라도 저장한 본문이 같으면 한 결과로 접는다. 대표와 `metadata.folded_duplicates.members`의 각 항목에 자기 파일의 지문이 남는다.
- `location`은 정한 네 이름 밖의 것도 받는다. 법령의 조와 항, 표의 칸처럼 분야마다 다른 위치를 이름 그대로 적는다. `char_start`와 `char_end`는 원본의 글에서 센 유니코드 글자 자리이고 끝은 들지 않는다.
- `Pack.ev(..., provenance=...)`가 청크와 근거 노드에 같은 값을 적는다. 모양이 틀리면 `PackSchemaError`다. `metadata`의 `char_start: 0`과 `char_end`(청크 자신의 길이)는 더 적지 않는다. 그래서 새 함수로 다시 만든 팩은 다음 증분 적재에서 청크의 속성이 한 번 다시 쓰인다. 본문이 같으면 다시 임베딩하지 않는다.
- 적재기는 객체인 `provenance`를 그대로 저장한다. SQLite 벡터 저장소는 다른 중첩 값을 문자열로 바꾼다.
  변환 전에 원문과 같은 JSON 직렬화 규칙으로 중첩값을 검사한다. 별도 깊이 제한이나 잘라내기는 없다.
  비유한 수와 직렬화 뒤 겹치는 키는 거부한다.
- 객체가 아닌 `provenance`(글이나 수)는 이 자리가 생기기 전에 다른 뜻으로 쓴 속성이다. 저장, 색인, 비교는 전과 같고 출처로 읽지 않는다. 검색 결과의 `metadata`에는 나오지 않는다. 노드의 것은 결과의 `text`와 `ontology_get_node`에 있다.
- 검색 결과의 `metadata.provenance`와 `ontology_get_source_range`의 `provenance`는 원문 행과 `evidence` 공간의 노드에서, 저장된 객체에 없는 `source_ref`와 `location`을 옛 이름(`source_url`, `url`, `article`, `locator`, `section_title`, `page` 등)으로 채워 준다. 이름만 보고 값을 해석하지 않는다. 예외는 둘이다(#1156). `page`는 정수나 글자일 때만 옮긴다. 주소가 하나도 없으면 `doi`, `pmid`, `pmcid` 가운데 모양이 맞는 첫 값을 `source_ref`로 준다. DOI는 `10.`으로 시작하는 번호, PMID는 숫자, PMCID는 `PMC`와 숫자다. 번호만으로는 무엇의 번호인지 모르므로 `doi:10.1000/ab.1`처럼 이름을 앞에 붙인다. DOI 앞의 `https://doi.org/`는 떼고, 다른 웹 주소는 그대로 준다. 목록을 글로 바꿔 적은 값처럼 모양이 틀린 값은 주소로 읽지 않는다. 객체에 빈 값으로 적은 필드는 적지 않은 것으로 본다. `ontology_get_node`와 내보내기는 저장된 속성만 준다.
- 검색 결과의 출처는 결과의 `text`에 보이는 원문 행의 것이다. 원문 행이 여럿이면 모든 행에서 값이 같은 필드만 준다. `location`은 그 안의 이름마다 본다. 어느 행에도 주소(`source_ref`)가 없으면 행이 적지 않은 필드를 결과와 id와 팩이 같은 노드의 출처에서 채운다. 노드가 함께 맞지 않았으면 한 번 읽는다(#1149). 주소를 적은 행이 있으면 노드의 출처를 쓰지 않으므로 서로 다른 원본의 값이 섞이지 않는다. 노드로만 맞은 근거는 같은 id의 원문 행을 한 번 읽어 그 본문과 출처를 준다. 상한 뒤로 잘려 보이지 않는 글의 행은 세지 않는다. 출처는 글자 상한으로 자르지 않는다. 응답 전체의 예산은 그대로다. 벡터 행의 값이 저장된 원문 행과 다르면 저장된 원문 행의 것을 준다. `ontology_get_source_range`는 출처가 응답 예산을 넘기면 출처를 빼고 글을 준다.
- 판본의 개정본은 출처를 내용 속성의 `provenance`에 적는다. 개정본의 원문 행에는 출처가 없으므로 원문만 찾은 검색 결과, 접힌 결과와 `ontology_get_source_range`도 개정본 노드의 출처를 준다(#1120).
- 이 보충은 결과마다 원문 행 한 건과 노드 한 건을 넘게 읽지 않는다. 상한은 `offset`까지 포함한 결과 창과 그 안에 접힌 결과의 수다. 주소를 적은 원문 행만 맞은 결과는 노드의 시각을 얻으려고 노드 한 건을 읽는다(#1295). `ontology_get_source_range`도 같은 규칙으로, 그 행이 맞은 결과의 `node_id`인 노드에서 채운다.
- 팩 이름, 그 행의 id, 행의 `node_id`와 같은 값은 주소로 읽지 않는다. `source`에 적힌 LocalCrab 쓰기 도구의 이름(`pack_create`, `pack_ingest`, `obsidian`)도 같다.
- 단건 원문 쓰기는 `metadata.provenance`를 함께 만드는 `TextUnit` 노드에도 적는다.
- 색인용 글과 순위 계산에는 넣지 않는다.
- 이름이 비슷한 다른 것: 판본의 `source_key`는 출처 기관이나 자료의 열쇠이고, `truncation.source_locator`는 저장된 원문 행을 가리킨다. `metadata.source`는 팩 이름이다.

채워진 비율은 적재 전에는 `gates.score.grade_pack`의 `provenance`로, 적재한 뒤에는 `opencrab packs audit PACK_ID --provenance`로 본다. 필드마다 `stored`는 정한 자리에 적힌 수, `old_names`는 옛 이름에서 채운 수다. `invalid`는 객체의 모양이 틀린 행의 수다. 객체가 아닌 값은 세지 않는다. 둘 다 점수나 판정을 바꾸지 않는다.

한계:

- 주소를 문서 노드에만 적은 팩은 청크의 결과에 주소가 나오지 않는다.
- 이름만 보므로 `source_id`에 내부 id를 적은 팩은 그 id가 `source_ref`로 나온다.
- 포크와 팩 이동은 `source_doc`처럼 주소를 적는 이름의 값이 옛 팩 이름이면 새 이름으로 바꾼다. 이동은 행의 id를 바꾸지 않으므로 행을 가리킬 수 있는 `source_id`와 열쇠인 `source_key`, `sourceKey`는 그대로 둔다. 그 값이 옛 팩 이름이면 이동 뒤에 `source_ref`로 나올 수 있다. 이 규칙이 생기기 전에 포크하거나 옮긴 팩은 고치지 않으므로, 옛 팩 이름이 `source_ref`로 나올 수 있다.
- 증분 비교는 `1`과 `true`를 같은 값으로 본다.
- 같은 id의 원문이 없는 노드는 출처만 바뀌어도 다음 증분 적재에서 다시 임베딩한다. 다른 속성만 바뀐 때와 같다.
- REST의 키워드 대체 결과는 저장된 노드를 그대로 싣고, 그 안의 긴 글자열은 글자 상한으로 잘린다.
- 이 필드가 생기기 전에 `provenance` 객체를 단건으로 쓴 노드는 다음에 쓸 때까지 색인용 글에 그 값이 남는다.

시험: `pytest tests/test_issue1092_provenance.py -q`.

## 엣지 문법 예측 (#1137, #1353)

`gates.grammar_fit.predict_grammar_fit(nodes, edges)`는 읽을 수 없는 노드와 엣지의 수를 각각 `skipped_nodes`와 `skipped_edges`로 돌려준다.
노드의 id나 공간, 유형을 해석할 수 없으면 그 노드를 건너뛴다. 노드와 엣지의 `properties`만 틀렸으면 문법을 검사한다.
객체가 아닌 엣지와 두 끝점을 찾은 뒤에도 라벨을 문자열로 읽을 수 없는 엣지는 `skipped_edges`로 센다.
예측은 `0`과 빈 목록을 전처럼 빈 라벨로 판정한다. 적재기는 이 두 라벨을 쓰기 전에 거부한다.
`space`가 목록이나 객체여도 적재기가 `TextEvidence`를 `evidence`로 재분류하면 그 행을 쓴다.
`node_type`이 `null`이나 정수이면 공간의 기본 유형을 쓴다. `space`와 `node_type`의 기본값은 각각 `concept`과 `Concept`이다.

건너뛴 수가 0보다 클 때만 `detail`에 덧붙인다. 행을 건너뛴 것만으로는 `pass`가 바뀌지 않으므로 두 수도 확인한다.
끝점 id가 없거나 문자열이 아니거나 남은 노드에서 찾을 수 없으면 `missing_endpoint`로 센다. 라벨보다 끝점을 먼저 확인한다.
이 엣지는 `total_edges`에서 뺀다. 끝점 누락이나 문법 위반이 하나라도 있으면 `pass`는 거짓이다.

## 호출자가 반드시 아는 계약 — `gates/score.py`

### 청크 본문은 evidence와 claim 및 policy 노드에 붙인다

`gates.score`와 `gates.dangling`의 기본 경로는 청크마다 노드 결속을 검사한다(`gates.chunk_bindings`).
청크 id는 비어 있지 않은 문자열이고 팩 안에서 유일하며 같은 팩 입력의 노드 id다.
evidence 청크의 `metadata.node_id`가 자기 id와 다르면 같은 팩 입력의 노드 id여야 한다(#1343).
다른 팩의 노드와 노드가 없는 문서 이름은 모두 결속 위반으로 센다.
전량 적재기와 증분 적재기는 모든 공간의 노드 문서와 그래프에서 참조한 id의 소유 팩을 확인한다.
입력에서 다른 팩의 노드를 가리키는 청크 수를 `reason=chunk_names_foreign_node`로 알린다.
중복 행과 예약 id를 제외한 뒤 센다. 이후 쓰기에서 거부된 행도 포함한다.
노드가 없는 이름은 세지 않는다. 결속 게이트와 `packs audit`의 `source_node_missing`으로 확인한다.
참조 확인에 실패하면 `reason=chunk_node_read_failed`를 남긴다. 두 경고 모두 적재를 막지 않는다.

claim과 policy 노드도 같은 id의 본문 청크를 가질 수 있다.
이 청크는 metadata의 `space`가 노드 공간과 같아야 한다.
노드 타입의 실제 적재 공간도 같아야 하며 검색용 `metadata.node_id`가 다른 앵커를 가리키면 안 된다.
같은 id의 노드 행은 타입과 중첩 키 순서를 보존한 JSON 표현이 같을 때만 반복으로 허용한다.
그렇지 않은 id에 청크가 있으면 청크의 수와 관계없이 id마다 한 번 위반으로 센다.
판정은 같은 id의 노드 행 전부를 보므로 행 순서는 결과를 바꾸지 않는다.
잘못된 행과 참조는 예외가 아니라 위반으로 보고한다. 두 게이트의 기본 경로는 다음을 위반으로 센다.

- 객체가 아닌 노드 행, 엣지 행, 청크 행.
- id가 비어 있지 않은 문자열이 아닌 노드 행. 이 행은 참조 판정에서 빠지므로 이 행을 가리키는 참조도 위반이 된다.
  `gates.score`의 공간 커버리지, 균형, 규모, 기대 소스 수, 추적성 분모, `counts`, 보고서는 base처럼 입력 행을 센다.
  추적성은 연결 판정(분자)만 문자열 id를 요구하므로 id가 잘못된 추적 노드는 연결되지 않은 노드로 센다.
  기대 소스 수에서 id가 없거나 null이거나 해시할 수 없는 resource 행은 한 행씩 센다(`count_distinct_ids`).
  base는 null id를 하나로 셌고 id가 없는 행에서 예외를 냈다.
- `space`가 비어 있지 않은 문자열이 아닌 노드 행. 그 뒤의 판정과 집계는 이 행의 `space`를 빈 문자열로 본다.
- 엣지 `source_id`와 `target_id`의 값이 문자열 노드 id가 아닌 경우. JSON `true`와 `1`은 같은 id로 보지 않는다.
- 적재기가 처리하지 못하는 `node_type`(목록처럼 해시할 수 없는 값). 적재기처럼 null과 정수 같은 미등록 값은 공간 기본 타입으로 보고 위반으로 세지 않는다.
  id가 잘못된 행의 타입도 센다.

`gates.dangling`은 잘못된 엣지 행과 참조를 dangling으로 센다. 잘못된 노드 id와 `space`는 `ev_lt_ok` 모드에서도 위반이다.
`gates.dangling`의 반환 수치와 개수 판정은 잘못된 행을 빼지 않고 센다. 두 필드의 집계 단위는 다르다.

- `evidence`와 개수 판정은 id와 관계없이 `space`가 `evidence`인 객체 행마다 센다. base와 같다.
- `nodes`는 null이 아니고 해시할 수 있는 id를 중복 없이 세고, 나머지 행은 한 행씩 센다.
  그래서 id가 null인 행이 여럿이면 하나로 세던 base보다 값이 크다. id가 없는 행은 base에서 예외였다.

청크 `document_id`는 종전처럼 `gates.score`만 검사한다. 값이 문자열 resource id가 아니면 위반이다.
`gates.score`는 숫자가 아닌 `evidence_index`가 섞이면 불연속으로 센다. 목록 같은 문자열 아닌 `source`는 없는 값으로 본다.
`gates.dangling`은 적재기가 저장하지 않는 최상위 필드가 엣지나 청크 행에 있으면 `ev_lt_ok` 모드에서도 위반으로 답한다(#1168). 필드의 이름과 줄 수를 사유에 적는다.
두 게이트는 엣지에 `source_id`나 `target_id` 키가 없을 때만 각각 `from_id`나 `to_id`를 읽는다.
정본 키의 값이 빈 문자열이면 별명이 있어도 끝점 누락이다. 추측 키인 `source`와 `target`만 있어도 끝점 누락이다.
노드와 엣지의 `properties`, 엣지 라벨, 청크의 `metadata`와 `text` 오류에는 빈 줄을 뺀 행 번호를 적는다.
`gates.score`는 참조 무결성에서 감점한다. `ev_lt_ok=True`도 행의 모양은 검사한다.

evidence 노드 쪽 판정은 `gates.dangling` 기본 경로만 한다. 종전 개수 등식이 맡던 판정이기 때문이다.
evidence 노드는 같은 id의 청크를 가져야 하고, 같은 id의 evidence 행은 내용이 같아도 한 줄만 허용한다.
`gates.score` 참조 무결성은 이 evidence 노드 쪽 판정을 세지 않는다. 청크 쪽 결속과 위의 행과 참조 위반만 센다.
그래서 base에서 점수를 받던 팩의 점수는 청크 없는 evidence 때문에 바뀌지 않는다.

`gates.score`의 resource `document_id` 검사와 `evidence_index` 연속성 검사는 이 본문 청크에도 적용된다.
규칙 본문은 근거를 대체하지 않으므로 근거 추적성은 기존 evidence 연결로 판정한다.
근거 추적성의 분모는 유형 스키마가 `evidence`를 하나 이상 요구하는 노드이고, 분자는 그 요구를 채운 노드다([관계의 요구](#관계의-요구-1093)). 판정하지 않는 id(앵커, 개정본 노드)는 분모에도 없다. 적재기가 버릴 엣지는 근거가 아니다. 예를 들어 `policy`에서 `evidence`로 가는 `EVIDENCED_BY`는 문법에 없어 저장되지 않는다. 파일에 `concept`/`TextUnit`으로 적은 노드는 개념 공간의 `Topic`으로 저장되므로 세지 않는다. 파일에 `evidence`에서 `claim`으로 가는 `SUPPORTS`를 바로 적은 근거는 센다.
`gates.dangling(..., ev_lt_ok=True)`는 기존 evidence 수와 청크 수의 단방향 개수 판정을 유지한다.
이 레거시 완화 경로는 청크 결속을 검사하지 않는다.

재현: `python -m pytest tests/test_pack_gates_score.py tests/test_pack_gates_dangling.py`. 행 순서와 잘못된 id의 반례는 두 파일의 `TestBindingCounterexamples716`에 있다.

### 소스 커버리지(3번 항목)는 `document_id` 검증형 폴백을 쓴다

청크의 `source`가 결측(`None`)이거나 빈 문자열이면 **절대 그대로 계수하지 않는다.**
그 청크에 `document_id`가 있고 그 값이 실제 resource 노드 id 집합(`res_ids`)에 있을
때만 그 resource를 폴백으로 계수한다. `document_id`가 무관한(어느 resource도 아닌)
값이면 여전히 미계수다 — 검증 없는 폴백은 합성 반례(무관 `document_id`)에서 0점이어야
할 팩에 점수를 준다.

`source`가 있는 청크는(값이 무엇이든) 이 폴백과 무관하게 종전처럼 그대로 계수된다 —
폴백은 **source 결측(빈 문자열 포함)일 때만** 켜진다. `source` 문자열이 우연히
resource id와 같으면 같은 원소로 뭉쳐 dedup이 **과소** 방향으로만 틀어진다(과다
계수는 없다).

측정(2026-08-12, `by-pack`에서 채점할 수 있는 모든 팩을 다시 채점): 청크의 `source`가 결측이고 `document_id`가
resource를 가리키는 대화 기록 팩만 점수가 올랐다. 나머지 팩은 diff 0이다.

재현(이 커밋의 `score.py`와 임의 이전 커밋을 대조):
```
PYTHONPATH=<이 리포> python -c "
from pathlib import Path
from opencrab.pack.gates.score import grade_pack
root = Path('<by-pack 경로>')
for d in sorted(root.iterdir()):
    if d.is_dir():
        r = grade_pack(d)
        if r: print(d.name, r['total'])"
```
이전 버전과 대조하려면 `git show <이전 커밋>:opencrab/pack/gates/score.py`를 별도
모듈로 로드해 같은 순회를 두 번 돌리고 `total`을 비교한다.

pytest 대상: `tests/test_pack_gates_score.py`의 `TestSourceCoverageResourceFallback`.

### 채점하지 못하는 팩

팩 디렉터리에 `nodes.jsonl`도 그 분할 파일도 없거나 읽을 노드가 하나도 없으면 `grade_pack`은 `None`을 돌려준다
(`None`은 "검사 불가"이지 "0점"이 아니다, `TestMissingNodesFileIsNotAVerdict` 참고).
전수 채점의 팩 수를 셀 때는 이런 디렉터리를 빼고 센다.

## 검출력 측정 — 계약 테스트가 실제로 무엇을 잡는가

**"테스트를 늘렸다"는 검출력의 증거가 아니다.** 이 계층은 그것을 수치로 잰다.
`scripts/qa/mutate_module.py`가 모듈 소스에 기계적으로 변이를 심고, 계약 테스트가
그 변이를 죽이는지 센다. 살아남은 변이 하나하나가 **아직 아무도 안 보는 축**이다.

```bash
# 모듈 하나 (클론에서만 — 아래 주의 참조)
python scripts/qa/mutate_module.py <리포루트> \
    opencrab/pack/gates/score.py tests/test_pack_gates_score.py /tmp/sweep.json

# 전 모듈
python scripts/qa/mutate_module.py <리포루트> --all /tmp/sweep.json
```

판정은 넷으로 갈린다: `KILLED`(테스트가 잡음) · `SURVIVED`(못 잡음) ·
`BROKEN`(모듈이 뜨지도 못함 — 검출이지만 계약 검증은 아님) · `HUNG`(시간 초과).
셋을 뭉뚱그리면 "N종 KILLED"가 과대평가된다.

> **주의 — 이 도구는 클론을 스스로 만들지 않는다.** 넘긴 경로를 **제자리에서 변형**한다.
> 반드시 작업용 클론(`cp -Rc` 후 `.git` 제거)을 넘겨라. 실제 작업 트리를 넘기면
> 소스가 변이된 채로 남을 수 있다.

### 종료 조건 — 생존 0, 아니면 등가 증명

생존을 0으로 만들거나, 남는 변이마다 **왜 동작이 같은지**를 증명한다. 추론으로
"등가"라고 쓰지 않는다 — 입력 격자로 차분 0을 재거나 도달 불가를 보인다.
그리고 그 증명의 **전제 자체를 테스트로 건다**. 전제가 깨지면 거기서 빨간불이 나야
"등가였는데 이제 아니다"를 알 수 있다(`tests/test_pack_gates_score.py`의
`TestProvenEquivalences`, `tests/test_pack_cloud.py`의 `TestNodeIdFiltering`이 그 예다).

### 이 문서에 **생존자 수를 적지 않는다**

수치는 커밋마다 바뀐다. 문서에 박는 순간 썩기 시작하고, 다음 사람은 그것을 기준선으로
인용한다. 이 리포에서 실제로 네 번 났다 — `score.py` 격자 전을 58 로 적었으나 참값은 162,
전체 스위트를 3,078 로 인용했으나 3,092, `test_pack_load` 를 75 로 인용했으나 84,
라운드 커밋 수를 9 로 적었으나 10. 매번 **어느 시점엔 참이었던 값**이다.

한때 처방이 "표에 커밋 열을 둔다"였다. 그건 **스테일을 탐지 가능하게 만들 뿐 썩는 값을
그대로 둔다.** 그래서 기록 대상을 바꾼다 — **변경에 안정한 것만 적는다.**

| 적는다 | 안 적는다 |
|---|---|
| 모듈별 **상태**: `해소`(생존 0 또는 전량 등가 증명) / `미해소` | 생존자 **개수** |
| 등가 증명의 **내용**(무엇이 왜 등가인가) | 총 변이 수·KILLED 수 |
| **재현 명령** — 읽는 사람이 지금 값을 얻는다 | 측정 시점의 스냅샷 |

수치가 필요한 자리는 **커밋 메시지와 이슈**다. 둘 다 날짜가 박히고 나중에 고쳐지지 않으므로
"그때 그랬다"로 읽힌다. 살아 있는 문서에 두면 "지금 그렇다"로 읽혀서 위험하다.

| 모듈 | 상태 | 근거 |
|---|---|---|
| `gates/dangling.py` | **해소** | 생존 0 |
| `gates/score.py` | **해소** | 전량 등가 증명 — 엣지 label 미사용 · s6 하한 도달불가 · `most_common(1)` · `min(1.0)` |
| `gates/grammar_fit.py` | **해소** | 등가 증명 — `node_type` 기본값은 9-space 전수에서 도달 불가 |
| `cloud.py` | **해소** | 전량 등가 증명 — kwarg 상수 · dangling 선점검 흡수 |
| **`load.py`** | **미해소** | 아래 |

재측정(수치가 필요하면 **여기서 얻어라**, 문서에서 읽지 마라):

```
cd <클론>   # mutate_module.py 는 제자리 변형이다 — 워크트리에서 돌리지 마라
PYTHONPATH=. python scripts/qa/mutate_module.py . opencrab/pack/load.py \
    tests/test_pack_load.py /tmp/sweep.json
```

> **`load.py` 는 미해소다.** 전량 스윕을 재실행해 생존 0 또는 전량 등가 증명이 나오기
> 전에는 상태가 바뀌지 않는다. 이 모듈은 **유일하게 삭제 권한을 가진** 자리다.
>
> 원인의 상당수는 **음성 테스트만 있고 양성 테스트가 없는 것**이었다. `edge_del == 0` 만
> 확인하면 "아무것도 안 지운다"도 통과한다. 적대 검증 두 곳이 각각 재현했다(2026-08-11).
>
> 2026-08-12 수정 라운드가 닫은 클래스(각각 양성 테스트 + 변형 red 재측정으로 고정):
> 삭제 4축 양성 삭제(stale 엣지 루프 통삭제 포함) · 비율 핀 3축 격리와 경계 연산자 ·
> doc 축 분모와 앵커 술어 · FTS 그림자 경로별 삭제 · 같은-space 타입 변경 가드.
> 재현은 위 스윕 명령과 `tests/test_pack_load.py` 의 폐쇄 게이트 변형 목록으로 한다.
> **잔여 생존자는 #166 이 추적한다** — 수치는 그 이슈와 스윕 산출물에서 읽어라.
> 상태가 `해소` 로 바뀌기 전에는 이 표가 **초록이 아니다.**

### 새 모듈은 `PACK_SUITES`에 등록해야 한다

`--all`의 대상은 사람이 고르지 않는다. `mutate_module.py`의 `PACK_SUITES`가
모듈 → 그 모듈의 계약 테스트 대응표이고, `opencrab/pack/` **하위 전체**(`rglob`)에서
등록되지 않은 모듈이 발견되면 `--all`이 **죽는다**. 반대로 표에 있는데 파일이 없어도 죽는다.

이 양방향 검사가 실제 결함을 잡았다: 게이트가 `gates/` 하위 패키지로 들어왔을 때
탐색이 한 층(`glob`)만 봐서 세 모듈이 **조용히 스윕 밖에 있었다**(2026-08-10).
등록돼 있으므로 탐색을 한 층으로 되돌리면 이제 "파일이 없다"로 죽는다 —
**등록 그 자체가 실명 방지 장치다.**

대응이 맞는지도 부분적으로 강제된다(`_assert_tests_import_the_module`: 테스트가 그
모듈을 import하는가). 다만 그 검사는 import문 존재만 보므로 **실제로 검사하는가**는
보증하지 않는다 — 그래서 `sweep()`이 "KILLED 0이면 배선을 의심하라"는 경험적 게이트를
따로 둔다. 도구 docstring에 한계가 전부 적혀 있으니 수치를 인용하기 전에 읽어라.

**복합(두 위치 동시) 변이는 하지 않는다.** n²/2라 현실적이지 않다.
스윕 통과를 "전부 훑었다"로 읽지 마라 — 도구가 만드는 축 밖에는 여전히 열린 축이 있다.
**축 목록은 여기 다시 적지 않는다**: 한번 옮겨 적었더니 `kwarg` 교환·데코레이터 제거·
`raise` 변형·산술 연산자가 빠졌고, 정작 같은 문서의 생존자 표는 빠진 축(`kwarg`)을
인용하고 있었다(자기모순). 정본은 `scripts/qa/mutate_module.py` docstring 의
"변이 대상" 절이다 — 거기를 보라.
예로 `ZIP_DEFLATED`→`ZIP_STORED` 같은 **상수 교체**나 `writestr` **순서 재배열**은
그 축에 없어서 스윕이 초록인 채로 적대 검증이 손으로 뚫었고,
그래서 `tests/test_pack_cloud.py`에 물리 표현 계약을 따로 두었다.

## 전형적 사용 순서

호출자마다 구체적인 스크립트·CLI 이름은 다르지만, 이 계층을 쓰는 흐름은 공통적으로 아래를 따른다.

1. **빌드**: 호출자의 빌더가 `build.Pack`으로 `{nodes,edges,chunks}.jsonl` 3파일을 생성.
2. **게이트**: `gates.dangling` / `gates.grammar_fit` / `gates.score`로 구조를 검증(호출자가 이 판정 위에 CLI 출력·종료코드를 얹는다).
3. **적재**: `load`의 함수들로 4스토어에 반영. 재적재 대비 삭제(`delete_pack`), 증분 적재(`load_nodes_incremental`/`load_chunks_incremental`) 경로도 포함. 다른 쓰기를 오래 막지 않으려면 `prepared_load`로 감싼다(6-4절).

   **적재 호출자의 계약(#148, #205).** 적재는 인가를 지난다. 진입점에서 `principal_scope(...)`를 열어야 하고(로더는 principal을 스스로 고르지 않는다), 청크 로더 두 개는 등록부 스토어를 **키워드 전용 필수 인자 `sql`**로 받는다. 노드·엣지는 `OntologyBuilder` 안에서 인가되므로 별도 인자가 없다.

   `sql` 없이 부른 구 호출은 첫 호출에서 `TypeError`로 죽는다 — 아무것도 쓰기 전이다. 등록부를 들 수 없는 원격 도구의 경로는 서버측에서 인가가 도는 `pack_ingest_chunks` MCP 도구이며(`[[ingestion-via-mcp-plan]]`), 아직 구현되지 않았다.

   재현: `pytest tests/test_pack_load_chunk_authz.py`(비소유자 거부와 원본 팩 불변), `pytest tests/test_write_sink_inventory.py`(스토어 쓰기 지점 전량이 writer이거나 선언된 예외인지).
4. **배포(선택)**: 목적에 따라 `cloud.build_zip` 또는 `assembler.assemble_pack_v1`으로 ZIP 조립.

## 기존 레코드의 space 백필 (#110 단계 A)

청크 적재기는 새로 쓰는 레코드에 유효한 space를 남긴다. 그 이전에 저장된 벡터와 `doc_sources` 레코드는 `scripts/backfill_space.py`로 채운다. 이 도구는 `STORAGE_MODE=sqlite`와 sqlite-vec 벡터 파일만 다룬다.

- 기본은 읽기 전용 점검(dry-run)이다. 쓰기는 `--apply`와 `--backup-to`가 함께 있을 때만 일어난다.
- 판정 규칙과 보류 분류, 복원 절차(WAL과 SHM 파일 처리 포함), 쓰기 전에 멈출 작성자 목록은 스크립트 docstring이 정본이다.
- 값을 쓰는 단위는 배치별 트랜잭션이다. 쓴 뒤 같은 판정 함수로 전량을 다시 읽어 대사한다. 대사가 어긋나면 종료 코드 1을 낸다.
- 유효한 space가 이미 있는 레코드는 그래프 값과 달라도 덮어쓰지 않는다. 문자열 `"[]"` 같은 컨테이너형 문자열은 무효로 보고 교체한다.
- 재현: `pytest tests/test_backfill_space.py`.

## 팩 소속의 역보충 (#686)

`opencrab packs backfill-pack-id`는 `pack_id`가 없는 그래프 노드와 엣지에 팩을 준다. 팩은 행의 경로(`/packs/<팩>/`)에서 추론하고, 추론하지 못한 행은 `--assume-pack-id`의 팩을 받는다. 옛 별칭 `pack` 키는 지운다. 기본은 dry-run이다.

이 명령은 그래프만 쓴다. 같은 id의 문서와 벡터는 이어서 맞춘다.

다섯 파일의 `--apply`는 쓰기 잠금 안에서 바뀔 행의 대상 팩을 확인한다. 불러오기가 `creating`이나 `partial`로 남은 팩이 대상이면 `incomplete_import`로 계획 전체를 거부한다. 바뀌지 않는 행은 다른 팩의 보충을 막지 않는다. 등록부가 없는 옛 배치에서는 이전처럼 보충한다.

1. `opencrab packs backfill-pack-id`로 계획을 보고, `--apply`로 적용한다.
2. `opencrab packs audit --all`로 남은 불일치를 본다.
3. 다섯 파일에서는 그 행을 원래의 적재로 다시 쓴다. 단일 SQLite에서는 [`packs repair-rows`](#어긋난-행의-수리-951-305)로 고친다.

**단일 SQLite의 한계.** 팩을 받을 노드의 문서, 원문이나 벡터에 소유 팩이 없거나 다른 팩이 적혀 있으면 적용을 거부한다(`owner_conflicts`). 그래프만 팩을 얻으면 `packs audit`이 실패로 판정하고, 그 팩의 `packs delete`가 막힐 수 있기 때문이다. 문서에 적힌 팩이 맞고 `--assume-pack-id`로 준 팩이 틀렸으면 맞는 팩으로 다시 돌린다. 경로에서 추론한 팩은 이 선택지로 바뀌지 않는다. 그 밖에는 그런 행을 제자리에서 고치는 명령이 아직 없다. `repair-rows`는 소유 팩이 없는 문서와 원문을 `row_without_pack`과 `source_without_pack_id`로 건너뛰고, 적재는 소유 팩이 다른 행을 바꾸지 않는다. 그때 할 수 있는 일은 둘이다.

- 모든 팩의 입력이 있으면 빈 저장소에 전부 다시 적재한다.
- 전환 전의 다섯 파일을 계속 쓸 수 있으면, [이관 문서 9절](migrations.md#팩-등록부가-없던-시기의-데이터)의 순서로 역보충하고 다시 적재한 뒤 단일 파일로 옮긴다.

둘 다 안 되면 지금은 고칠 방법이 없다. 저장소를 그대로 둔다.

**단일 SQLite의 적용.** 계획, 확인, 그래프의 쓰기와 팩의 시각(#504)이 한 트랜잭션이다. 거부하거나 쓰기가 실패하면 행은 하나도 바뀌지 않고 종료 코드 1이다. 바뀔 엣지의 끝점 노드가 없어도 거부한다. 출력을 받지 못해 적용됐는지 모르면 dry-run을 다시 돌린다. 다시 적용해도 이미 바뀐 행은 바뀌지 않는다. 출력에 아래 항목이 더 있다.

| 항목 | 뜻 | `--apply` |
|---|---|---|
| `refused_packs` | 바뀌는 행의 팩 가운데 쓰기를 받지 않는 팩과 이유. `not_registered`(등록부에 없음. 그 id의 행이 이미 있으면 [`packs register`](#등록부-밖-팩-id의-등록-1044)로, 없으면 `pack_create`로 먼저 팩을 만든다), `not_ready`(생성이 끝나지 않음), `deletion_pending`(삭제 중), `incarnation_missing`(세대 없음) | 하나라도 있으면 거부 |
| `new_cross_pack_edges` | 적용하면 엣지와 끝점의 소유가 새로 갈리는 엣지. 이런 엣지는 두 팩을 모두 읽을 수 없는 사용자의 조회에 나오지 않는다. 이미 갈려 있던 엣지는 없다 | 하나라도 있으면 거부 |
| `owner_conflicts` | 팩을 받을 노드 가운데 문서, 원문이나 벡터의 소유 팩이 없거나 그 팩과 다른 것. [진단](#팩-정합성-진단-237)의 검사 이름(`document_owner_differs`, `source_owner_differs`, `vector_owner_differs`)마다 수(`count`)와 예시 id(`samples`)다. 이 표를 읽지 못하면 명령이 실패한다 | 하나라도 있으면 거부 |
| `version_owned_skipped` | 판본이 소유해서 건너뛴 행의 수. 논리 대상, 개정본과 개정본에서 나가는 엣지다 | 건너뜀 |

`receipt`에는 바뀐 행만 있고, 바뀔 행이 없으면 `null`이다. 다섯 파일의 `receipt`에는 이미 팩이 있던 행도 있다. 다섯 파일은 위의 거부를 하지 않는다.

적용하는 동안 다른 쓰기는 `write.lock`을 기다린다. 읽기는 계속된다. 기다리는 시간은 바뀌는 행이 아니라 그래프의 전체 행 수에 비례하므로, 적재가 없는 때에 적용한다.

## 어긋난 행의 수리 (#951, #305)

`opencrab packs repair-rows`는 `packs audit`이 찾은 노드 행을 고친다. 기본은 읽기 전용 계획이다. 단일 SQLite 배치만 받는다. id 하나의 그래프, 문서, 색인과 벡터를 한 트랜잭션에서 바꿀 수 있는 배치이기 때문이다. 다른 배치는 `unsupported_backend`(종료 코드 2)다.

```bash
opencrab packs repair-rows --all                                # 계획. 팩 하나는 PACK_ID를 준다
opencrab packs repair-rows --all --accept-graph-owner NODE_ID   # 공유 id의 소유를 확인한 계획
opencrab packs repair-rows --all --apply --plan-sha256 HEX --backup-to DIR
opencrab packs repair-rows --all --apply --plan-sha256 HEX --backup-to DIR --pause 5   # 임베딩 묶음 사이에 5초 쉰다
opencrab packs repair-rows --all --rebuild-vectors cut.jsonl    # 목록의 벡터를 원격으로 다시 만드는 계획(아래)
opencrab packs audit --all                                      # 수리 뒤 확인
```

운영 저장소에는 쓰는 서비스를 멈추고 적용한다. 계획의 `repairs`와 `skipped`를 읽고, 그 계획의 `plan_sha256`과 같은 범위와 `--accept-graph-owner`를 `--apply`에 준다. 그 사이 근거가 바뀌었으면 `plan_changed`로 거부한다. 적용은 먼저 `--backup-to`에 백업 세트를 만들고, 백업이 실패하면 아무 행도 바꾸지 않는다. 되돌리기는 그 세트의 복원이다.

종료 코드 0은 계획했거나 모두 고친 것이다. 1은 거부했거나 고치지 못한 id가 있는 것이고, `failed`에 이유가 있다. 적용은 끝에 같은 범위를 다시 계획한다. 고칠 id가 남으면 `remaining`에 싣고 1로 끝난다. 실패한 id에 준 `--accept-graph-owner`는 이 계획에도 그대로 쓴다. 다시 계획하지 못하면 `remaining`은 `null`이고 역시 1이다. 건너뛴 id는 실패가 아니다. 끝난 id는 다시 실행하면 계획에 나오지 않는다.

### 고치는 방향

- 그래프에 있는 노드와 엣지는 바꾸지 않는다. 문서와 벡터를 그래프에 맞춘다.
- 그래프에 없는 노드 문서는 지우지 않는다. 문서의 형, 공간과 속성으로 그래프에 되살린다. 그 문서 행은 바꾸지 않는다.
- 어긋난 표만 쓴다. 벡터는 소유 팩이나 공간이 다를 때, `vector_text_differs`나 `vector_text_incomplete`일 때, 그리고 문서를 새로 쓰면서 본문이 달라질 때 다시 만든다. 원문에 벡터가 없으면(`vector_missing`) 새로 만든다. 노드에만 벡터가 없는 것은 그 노드의 그래프나 문서를 쓸 때만 채운다. 원문이 있는 id의 벡터는 원문의 본문과 메타데이터로 만들고 소유 팩과 본문만 비교한다. #1169 이전에 REST가 받은 원문의 메타데이터에 다른 `source_id`가 적혀 있으면, 처음에는 벡터에 원문의 id가 적혔고 새 벡터에는 메타데이터의 값이 적힌다. 검색은 이 값으로 원문을 찾지 않고 결과의 메타데이터에 보이기만 한다. 벡터를 다시 만들려면 임베딩 서버가 있어야 한다.
- 임베딩은 32건씩 묶어 쓰기 잠금 밖에서 먼저 한다(#1268). `--pause SECONDS`는 묶음 사이에 쉰다. 묶음이 실패하면 짧은 글 하나로 서버가 답하는지 본다. 답하면 한 건씩 다시 하고 안 되는 id만 `failed`에 적는다. 앞 요청이 실패한 서버를 잠시 건너뛰는 규칙(`ResilientEmbeddingFunction`)은 이 명령의 요청에 걸리지 않는다. 답하지 않으면 더 요청하지 않고 남은 id를 `embedding_unavailable`로 적는다. 살아 있는 서버인데 이렇게 끝나면 32건을 시간 안에 답하지 못하는 것이다. `OPENAI_TIMEOUT`을 늘린다. 문서나 그래프의 수리도 그 id의 벡터를 함께 써야 하면 임베딩을 기다린다. 임베딩이 필요 없는 수리는 끝까지 한다. 실패한 id에는 옛 벡터가 남는다. 다시 계획하면 남은 id만 나온다. 받은 벡터가 유한하지 않거나 크기가 0이면 쓰지 않고 `unusable_vector`로 적는다. 묶음의 나머지는 받은 벡터를 쓰고 그 글을 다시 묻지 않는다(#1465).
- id마다 트랜잭션 하나다. 쓰기 잠금 안에서 그 id의 행과 팩의 상태를 다시 읽어 계획과 비교한다. 확정하기 전에 고치는 검사 0건, BM25 색인, 벡터의 본문과 소유, 그래프와 엣지와 원문이 그대로인지를 확인한다. 하나라도 어긋나면 그 id를 전부 되돌린다.

고치는 검사는 `graph_missing`, `document_missing`, `document_type_differs`, `document_space_differs`, `document_owner_differs`, `vector_owner_differs`, `vector_text_differs`, `vector_text_incomplete`, `vector_missing`이다. 나머지는 `not_repaired`에 건수만 적는다.

### 목록의 벡터를 다시 만들기 (#967)

`packs audit`은 글과 소유만 본다. 글은 맞는데 벡터가 글의 앞부분만 담은 행은 `scripts/find_truncated_vectors.py`가 찾는다([진단](issue-967-truncated-vectors.md)). `--rebuild-vectors`는 그 목록의 벡터를 다시 만든다. `--all`과 함께 준다. 목록은 할 일을 더할 뿐이고 좁히지 않는다. 목록에 없는 어긋난 행도 위의 규칙으로 함께 고친다.

- 목록은 JSON Lines다. 줄마다 `id`와 `vector_sha`(저장된 벡터 바이트의 SHA-256, 소문자 16진수)를 읽고 다른 칸은 보지 않는다. 한 줄이라도 틀리거나(같은 칸이 두 번 있는 줄과 `NaN`도 틀린 것이다), 같은 id에 지문이 둘이거나, 행이 없으면 저장소를 열기 전에 `invalid_rebuild_list`로 거부한다.
- 목록의 행은 저장된 벡터의 지문이 목록과 같을 때만 고친다. `classes`에 `vector_rebuild`가 붙는다. 다르거나 벡터가 없으면 다른 어긋남이 있어도 그 id를 `vector_changed`로 건너뛴다. 그 어긋남은 목록 없이 고친다. 그래서 중단한 뒤 같은 목록으로 다시 하면 남은 행만 만든다.
- 다른 어긋남이 없으면 벡터만 쓴다. 글과 메타데이터는 위의 규칙으로 지금 저장된 원문이나 노드에서 만든다.
- 로컬 폴백은 쓰지 않는다. 긴 글의 폴백 벡터는 창을 합친 근사이기 때문이다. 적용은 먼저 `OPENAI_API_BASE`의 원격마다 이 실행이 벡터를 만들 글(목록에 없는 행도 넣는다) 가운데 토큰이 가장 많은 창으로 끝까지 읽는지 본다. 방법과 기준은 진단과 같다. 토큰은 폴백 모델 파일(`LOCAL_GGUF_PATH`나 기본 위치)의 어휘로 센다. 하나라도 끝을 읽지 않거나 답하지 않으면 백업도 만들지 않고 `remote_not_verified`로 거부한다. 어휘를 읽지 못할 때와 8192토큰을 넘는 창이 있을 때도 같다. 멈춘 원격이 있으면 살리거나 `OPENAI_API_BASE`에서 빼고 다시 한다. 같은 글자가 되풀이되는 창은 끝까지 읽는 원격도 가리지 못할 수 있다. 오류에 나온 id를 목록에서 빼고 따로 본다. 목록에 없는 id이면 목록 없이 먼저 고친다. 7191토큰을 넘는 창은 그만큼의 앞부분으로 보므로, 한도가 7191과 8192 사이인 원격은 가리지 못한다.
- `plan_sha256`은 건너뛴 id까지 넣은 목록 전체를 함께 셈한다. 목록이 다르면 할 일이 같아도 승인을 다시 받는다.
- 새 벡터가 앞의 것과 바이트까지 같으면 `same_vectors`에 적는다. 지금의 원격이 만드는 벡터가 이미 저장돼 있었다는 뜻이다. 완료를 따로 기록하지 않으므로 같은 목록으로 다시 하면 이 행은 또 만든다.
- 원격이 셋 이상이고 앞의 둘이 시간 초과로 끝나면, 살아 있는 뒤의 원격을 묻기 전에 시도 예산이 끝나 남은 id가 `embedding_unavailable`이 될 수 있다. 바뀐 행은 온전하다. 같은 목록으로 다시 한다.

### 소유의 근거

문서나 벡터가 그래프와 다른 팩의 것이면 어느 팩의 노드인지 정해야 한다. 계획의 `basis`가 그 근거다. 행을 내주는 팩은 `replaces_owner`에 적는다. 문서를 그래프로 다시 쓰면서 없어지거나 바뀌는 문서 속성의 수는 `document_values_replaced`에 적는다. 다른 공간에 남은 문서는 지운다. 그 문서마다 수리 뒤에 남는 문서와 견줘, 없어지거나 값이 다른 속성의 수를 `other_space_values_lost`에 더한다(#1455). 값이 null인 속성이 없어지는 것은 `other_space_values_lost`만 센다. 이 칸이 있는 계획은 #1455 앞의 판에서 본 지문과 다르므로 다시 계획한다. 두 수에 든 옛 값은 수리 뒤의 문서에 없다. 백업 세트에서 찾는다. 계획에는 속성의 이름과 값을 싣지 않으므로, 필요한 값인지는 적용하기 앞에 그 id의 문서를 직접 보고 정한다. 0이면 칸을 내지 않는다.

| `basis` | 뜻 |
|---|---|
| `graph_and_document` | 그래프와 모든 문서의 팩이 같다. 문서의 형이나 공간, 또는 벡터가 어긋났다 |
| `graph` | 문서가 없고 벡터가 다른 팩을 가리키지 않는다 |
| `document` | 그래프에 없고, 원문과 벡터가 문서와 다른 팩을 가리키지 않는다 |
| `source` | 그래프와 문서가 없고 원문만 있다. 원문의 팩이 소유한다 |
| `graph_owner_edges` | 문서의 팩이 다르지만, 노드에 닿은 엣지가 모두 그래프 소유 팩의 것이다 |
| `accepted` | 운영자가 `--accept-graph-owner`로 확인했다 |

근거가 없으면 `no_owner_basis`로 건너뛰고 `evidence`에 표마다의 소유 팩과 팩별 엣지 수를 싣는다. `--accept-graph-owner`는 그래프의 소유를 맞는 것으로 확인할 뿐이다. 다른 팩에 주는 선택지는 없다. 소유가 다투는 id가 아니면 `accept_not_applicable`로 거부한다.

### 건너뛰는 이유

| 이유 | 뜻 |
|---|---|
| `no_owner_basis` | 소유 팩을 정할 근거가 없다 |
| `source_owner_differs` | 원문의 팩이 그래프와 다르다 |
| `source_without_pack_id` | 원문에 `pack_id`가 없다 |
| `row_without_pack` | 소유 팩이 없는 행이 있다 |
| `pack_not_writable` | 관련 팩이 이 사용자의 것이 아니거나 `ready`가 아니거나 삭제 중이다 |
| `version_owned` | 판본 쓰기가 소유한 id다 |
| `ambiguous_document` | 그래프에 없고 문서가 둘 이상의 공간에 있다 |
| `graph_without_space` | 그래프 노드에 공간이 없다 |
| `rejected` | 문서의 형, 공간이나 속성을 지금의 노드 쓰기가 받지 않는다 |
| `bm25_stale` | 문서와 BM25 색인이 이미 어긋났다. `packs bm25-index rebuild`를 먼저 실행한다 |
| `vector_changed` | 목록을 만든 뒤에 벡터가 바뀌었거나 없어졌다(`--rebuild-vectors`) |
| `vector_orphan` | 목록의 벡터에 그래프, 문서, 원문이 모두 없다. 만들 글이 없다 |
| `invalid_json` | 저장된 속성이나 메타데이터가 JSON 객체가 아니거나 같은 키가 둘이다 |

결과와 로그에는 id, 고정된 이유와 예외의 형 이름만 싣는다. 적용은 실행 식별자(`run_id`)를 두고 `pack_repair` 이벤트를 남긴다. 경계는 `docs/observability-rules.md`에 있다. 색인 확인은 용어와 용어 수까지다. 용어별 빈도는 `packs bm25-index verify`가 본다.

시험: `pytest tests/test_pack_repair_rows.py -q`.

## 팩 삭제 명령 (#178, #179)

`opencrab packs delete`는 팩 하나를 모든 저장소와 등록부에서 지운다. 기본은 읽기 전용 계획이다. 단일 SQLite 배치만 받는다. 모든 표를 한 트랜잭션에서 지울 수 있는 배치이기 때문이다. 다른 배치는 `unsupported_backend`(종료 코드 2)다.

```bash
opencrab packs delete PACK_ID                   # 계획. 지울 행의 수와 막는 상태를 낸다
opencrab packs delete PACK_ID --as USER_ID      # 다른 소유자의 팩. 운영자가 그 소유자로 인가한다
opencrab packs delete PACK_ID --unregistered    # 등록 행이 없는 팩 id에 남은 내용
opencrab packs delete PACK_ID --apply --plan-sha256 HEX --backup-to DIR
opencrab packs delete PACK_ID --apply --plan-sha256 HEX --use-backup SET   # 이미 만든 세트를 되돌릴 자리로 쓴다
```

쓰는 서비스를 멈추고 적용한다. 삭제 자체는 서비스가 열려 있어도 한 트랜잭션이고 읽기에서 바로 사라진다. 메모리 BM25는 팩 id를 다시 쓴 뒤 시작한 검색에 현재 행만 보인다(#1027). 색인을 갱신하기 전까지는 옛 글의 점수로 현재 글을 찾을 수 있다.

1. 계획의 `deletes`, `other_packs_edges`, `forks`, `blocked`를 읽는다.
2. 그 계획의 `plan_sha256`과 같은 선택지를 `--apply`에 준다. 지문은 지울 행의 키와 내용, 등록부의 노드와 엣지 행, 원문의 무결성 기록, 팩의 등록 행, fork 목록, 판본 행과 막는 상태를 담는다. 등록부 행의 값과 무결성 기록은 #1455부터 담는다. 그 앞의 판에서 본 계획은 `plan_changed`로 거부되므로 다시 계획한다.
3. 적용은 먼저 `--backup-to`에 백업 세트를 만든다. 백업이 실패하면 아무것도 지우지 않는다. `--use-backup`이면 만들지 않고 아래의 확인을 한다.
4. 삭제 트랜잭션은 첫 행을 지우기 앞에서 지문을 다시 만든다. 다르면 `plan_changed`로 끝내고 전부 되돌린다. 확정하기 앞에서는 그 id의 행이 어느 저장소에든 남는지 본다. 남으면 `rows_remain`으로 되돌린다.

되돌리기는 백업 세트의 복원뿐이다. 복원은 저장소 전체를 백업 때로 돌린다. 종료 코드 0은 계획했거나 지운 것이고, 1은 거부했거나 끝을 확인하지 못한 것이다. 이유는 `error`에 있다. 백업 뒤에 끝난 거부와 실패는 만든 세트를 `backup`에 적는다. `delete_failed`나 중단 뒤에는 다시 계획해 상태를 본다. 확정한 뒤의 정리에서 난 실패일 수도 있기 때문이다.

### 한 세트로 여러 팩을 지우기 (#1133)

서비스를 멈춘 동안 여러 팩을 이어서 지우면 첫 백업이 모든 삭제의 되돌릴 자리다. 첫 팩은 `--backup-to`로 지우고, 결과의 `backup`에 있는 세트를 다음 팩부터 `--use-backup`에 준다. 계획은 팩마다 지우기 바로 앞에서 다시 낸다. 앞 팩의 삭제가 뒤 팩의 계획을 바꿀 수 있기 때문이다.

`--use-backup`은 다음을 확인하고, 하나라도 어긋나면 `backup_refused`로 끝낸다. 이때 아무것도 지우지 않는다.

- 세트가 온전하고 이 저장소로 되돌릴 수 있다. `restore-single`의 사전 점검과 같은 검사로 세트의 온전함과 저장소의 짝을 본다. 판본 표가 일부만 있는 세트도 거부한다. 복원이 끝나지 않기 때문이다. 만들 때 무결성 검사를 통과했다는 기록이 있고 sha256이 맞으면 무결성 검사를 되풀이하지 않는다.
- 지울 행이 모두 지금의 내용 그대로 세트에 있다. 내용, 판본, 등록부의 행과 팩의 등록 행을 본다. 세트를 만든 뒤에 만들거나 고친 팩은 거부한다. 등록 행의 `updated_at`은 보지 않는다.
- 지우기 앞에서도 세트의 파일이 확인할 때와 같다.

다른 팩의 변화는 보지 않는다. 되돌리면 저장소 전체가 세트를 만든 때로 돌아간다. 그 뒤에 다른 쓰기가 있었으면 그 쓰기도 없어진다. 그래서 서비스를 멈춘 동안에만 쓴다. 결과의 `backup_created_at`은 세트의 매니페스트를 쓴 시각이다. 되돌리면 그보다 조금 앞, 사본을 뜬 때의 상태가 된다. 서비스를 멈추고 만든 세트면 차이가 없다. 매니페스트의 값이 시각이 아니면 `null`이다. 삭제가 모두 끝나고 결과를 확인할 때까지 그 세트를 지우지 않는다.

### 지우는 것과 남는 것

그 팩의 그래프 노드, 노드 문서, 원문, 벡터, 등록부의 노드와 엣지 행, 판본과 그 이력, 팩의 등록 행을 지운다. 엣지는 그 팩의 것과, 지울 노드에 닿은 다른 팩의 것을 지운다. 뒤의 것은 `other_packs_edges`에 팩마다 센다. 노드 문서에 팩 태그가 없으면 노드와 함께 지운다.

- fork한 팩은 자기 행을 따로 가진다. 원본을 지워도 내용과 판본이 온전하다. `forked_from`은 없어진 원본의 id를 그대로 가리킨다. 계획은 `forks`에 수만 싣는다. 이 id를 가리키는 팩의 수이므로, 같은 id로 다시 만든 팩이면 앞 팩의 fork도 센다.
- 삭제의 완료 이력(`pack_delete_operations`)은 남는다. 같은 id로 다시 만든 팩은 새 세대를 받는다.
- 등록부의 노드와 엣지 행은 [앞 판이 쓴 것](#노드와-엣지의-등록부에는-쓰지-않는다-635)이다. 공간과 id가 그래프에 있는 것과 맞으면 지운다. 그래프 행이 이미 없던 id의 등록부 행은 남는다. 진단이 결함으로 세지 않는 행이다.
- `<LOCAL_DATA_DIR>/packs/` 아래의 설치 파일과 설치한 스키마, 감사 기록(`audit_log`), 별칭과 영향 분석의 표는 지우지 않는다.

상태가 `creating`이나 `partial`인 팩, 빈 팩과 기본 팩도 지운다. 기본 팩은 다음에 필요할 때 새로 생긴다.

### 인가

등록된 팩은 소유자만 지운다. 없는 팩, 남의 private 팩과 남의 만들다 만 팩은 모두 `pack_not_found`다. 읽을 수 있는 남의 팩은 `pack_not_writable`이다. `--as`는 저장소 파일을 직접 다루는 운영자의 선택지다. 없는 사용자는 `user_not_found`다.

원격 호출자에게는 삭제를 내놓지 않는다. 되돌리는 방법이 저장소 전체의 복원뿐이어서, 도구 호출 한 번의 실수를 그 팩만 되돌릴 수 없다.

### 막는 상태

계획의 `blocked`가 비어 있지 않으면 적용은 `blocked`로 거부한다.

| 이유 | 뜻 | 할 일 |
|---|---|---|
| `shared_ids` | 지울 id에 다른 팩의 행이 있다. 설정 밖 벡터 표도 본다. 지우면 그 행이 없어지거나 짝을 잃는다 | `packs audit`으로 보고 `packs repair-rows`로 소유를 맞춘다 |
| `source_without_pack_id` | 원문에 `pack_id`가 없고 `source`만 이 팩이다. `source`에는 다른 뜻의 이름도 들어간다 | 원문을 확인하고 `--accept-untagged-sources`를 준다 |
| `unmatched_tag` | 읽기는 이 팩의 것으로 보지만 삭제가 고르지 못하는 행이다. 숫자로 저장된 태그가 그렇다 | 태그를 문자열로 고친다 |
| `registered_rows_affected` | 등록부 밖 id를 지우면 등록된 팩의 엣지가 함께 없어진다 | 그 엣지를 먼저 정리하거나 id를 등록한다 |
| `pending_deletion`, `external_journal` | 끝나지 않은 삭제가 있다 | 6절과 "단일 SQLite 운영자 팩 삭제" 절을 따른다 |
| `refused` | 삭제의 범위 검사가 거부했다. `detail`에 고정된 문장이 있다. 설정 밖 벡터 표에 이 팩의 행이 있는 경우와, 등록된 팩에 등록부 밖 id의 엣지가 닿은 경우(`delete reference pack incarnation is missing`)도 여기에 든다 | 문장이 가리키는 상태를 먼저 고친다. 등록부 밖 id는 먼저 회수하거나 등록한다 |

### 등록부 밖 id

`--unregistered`는 등록 행이 없는 팩 id에 남은 내용을 지운다. 등록 행이 있으면 상태와 무관하게 `registered`로 거부한다. 적용 트랜잭션도 등록 행이 없음을 다시 확인한다. 지운 뒤에는 그 id로 새 팩을 만들 수 있다.

남은 내용은 찌꺼기가 아니라 등록이 빠진 팩일 수도 있다. 지우기 전에 내용을 확인한다. 살릴 내용이면 [`packs register`](#등록부-밖-팩-id의-등록-1044)로 등록한다. 계획의 `register_instead`가 이 명령을 가리킨다.

대상은 `packs audit --all`의 `pack_unregistered`에서 찾는다. 이 검사는 내용 행의 팩을 본다. 판본 적재 기록(`version_loader_builds`)만 남은 id는 나오지 않는다. 그런 id도 알고 있으면 이 명령으로 지운다.

### 비용

계획은 그래프의 노드와 엣지, 노드 문서, 원문의 표를 한 번씩 통째로 읽어 그 팩의 것일 수 있는 행을 고른다. 그 뒤에는 고른 행과 그 팩의 행만 읽는다. 적용은 계획을 다시 내고, 백업이 끝난 뒤 `write.lock`을 잡고, 지문 확인과 삭제가 끝날 때까지 놓지 않는다. 이 동안에는 지우기 앞과 뒤에 한 번씩 표를 통째로 읽는다(#1133).

결과와 로그에는 id, 건수, 고정된 이유와 예외의 형 이름만 싣는다. 로그에는 팩 id도 싣지 않는다. 적용은 `pack_delete` 이벤트를 남긴다. 경계는 `docs/observability-rules.md`에 있다.

시험: `pytest tests/test_pack_delete_command.py tests/test_pack_delete_rows.py -q`.

## 등록부 밖 팩 id의 등록 (#1044)

`opencrab packs register`는 팩 등록부에 행이 없는 팩 id 하나를 로컬 사용자의 비공개 팩으로 등록한다. 단일 SQLite, 다섯 파일과 PostgreSQL에서 같다. 그래프에 그런 id가 있으면 서비스가 시작을 거부하고 그 id를 알린다.

```bash
opencrab packs register PACK_ID           # 계획. 내용이 있는 저장소를 낸다
opencrab packs register PACK_ID --apply   # 등록한다
```

등록 행 하나만 쓰고 내용 행은 바꾸지 않는다. 등록하면 소유자의 읽기와 쓰기에 바로 나온다. 도는 서비스를 다시 시작할 필요는 없다. id는 하나씩 등록한다. 살릴 팩과 지울 찌꺼기가 섞여 있을 수 있기 때문이다.

내용은 그래프의 노드와 엣지, 문서와 원문, 벡터에서 찾는다. 셋 가운데 하나에만 있어도 등록한다. id의 형식은 보지 않는다. 시작 거부 문장에 나온 글자 그대로 준다.

**등록은 내용을 고치지 않는다.** 내용이 온전한지도 판정하지 않는다. 어긋난 행은 `packs audit`(SQLite 배치)으로 보고 `packs repair-rows`(단일 SQLite)로 고친다. 숫자로 저장된 태그나 다른 팩과 겹치는 id처럼 `packs delete`를 막는 상태는 등록해도 남는다. 같은 id의 판본 이력과 적재 기록이 남아 있으면 등록한 팩이 이어받는다. 그래서 남은 기록보다 오래된 빌드의 적재는 거부된다.

계획은 등록부와 내용 행을 쓰지 않는다. 저장소는 다른 명령과 같은 방법으로 열고, 이때 없는 표나 색인이 생길 수 있다. 단일 SQLite의 문서 저장소만 만들지 않고 연다.

| `error` | 뜻 | 할 일 |
|---|---|---|
| `registered` | 이미 등록 행이 있다. `status`가 그 상태다 | `creating`이나 `partial`이면 `packs repair-registry`를 본다 |
| `deletion_pending` | 끝나지 않은 삭제가 이 id를 붙들고 있다 | 아래 "삭제 기록이 남은 id"를 본다 |
| `no_content` | 이 id의 내용이 없다. 판본 적재 기록만 남은 id도 그렇다 | 새 팩이면 `pack_create`로 만든다. 적재 기록만 남았으면 단일 SQLite에서는 `packs delete --unregistered`로 지운다. PostgreSQL에는 이 기록만 지우는 명령이 없으므로 다른 id로 만든다 |
| `id_too_long` | id가 등록부의 열(256자)보다 길다 | 등록할 수 없다. 빈 저장소에 짧은 id로 다시 적재한다. 지울 내용이면 단일 SQLite에서는 `packs delete --unregistered`로 지운다 |
| `store_in_use` | 제한 시간 안에 끝나지 않았다. 대개 다른 프로세스가 `write.lock`을 쥐고 있다 | 그 쓰기가 끝난 뒤 다시 한다 |
| `store_unavailable` | 저장소를 열거나 읽거나 쓰지 못했다 | `opencrab status`로 상태를 본다 |
| `local_principal_required` | 로컬 사용자가 없다 | `opencrab init`을 먼저 한다. 단일 SQLite에서는 `opencrab user add NAME --local`이다 |
| `local_principal_disabled` | 로컬 사용자가 비활성이다 | `opencrab user list`에서 id를 찾아 `opencrab user enable USER_ID`로 켠다 |

거부와 실패는 종료 코드 1이다. 거부는 등록 행과 내용 행을 쓰지 않는다. `store_unavailable`로 끝난 적용은 결과가 확정되지 않았을 수 있다. PostgreSQL이 커밋한 뒤 연결이 끊긴 경우가 그렇다. 계획을 다시 불러 `registered`가 나오면 등록된 것이다. 적용은 확인부터 등록까지 `write.lock`을 놓지 않는다. PostgreSQL이 다른 데이터 디렉터리에 묶여 있으면 적용을 거부한다([8절](#8-한-postgresql의-팩에-쓰는-데이터-디렉터리는-하나다-947)). 아직 어느 디렉터리에도 묶이지 않은 PostgreSQL은 거부된 적용으로도 지금의 디렉터리에 묶인다. 서비스와 같은 `LOCAL_DATA_DIR`로 실행한다.

**삭제 기록이 남은 id.** 등록 행이 없으면 `delete_pack(resume=True)`도 소유자를 확인하지 못해 거부한다. 이 상태를 푸는 명령은 없다. 내용은 지우다 만 것일 수 있다. 삭제를 시작하기 전의 백업이 있으면 그것을 복원한다. 백업이 없고 기록이 저널 파일이면, 남은 내용을 확인하고 그 파일을 다른 곳으로 옮긴 뒤 등록한다. 파일은 `<LOCAL_DATA_DIR>/delete-pack-journals/`에 있고 이름은 팩 id의 SHA-256 앞 32자에 `.json`을 붙인 것이다. 앞 32자는 `printf %s 'PACK_ID' | sha256sum | cut -c1-32`로 구한다. 지울 내용이면 그다음 소유자로 삭제를 처음부터 한다.

등록한 팩에는 앵커 노드가 없을 수 있다. `opencrab packs repair-anchors --pack-id PACK_ID --apply`로 만든다. 등록을 취소하는 명령은 없다. 찌꺼기를 잘못 등록했으면 단일 SQLite에서는 `packs delete`로 지운다. 다른 배치에서는 소유자로 `delete_pack`을 부른다. 이때 다섯 파일과 판본을 설치하지 않은 PostgreSQL에는 등록 행이 남는다.

시험: `pytest tests/test_pack_register_command.py -q`.

## 팩의 제목과 설명 (#1119)

**읽는 순서.** 제목은 등록부, `manifest.json`, 앵커 노드의 순서로 처음 있는 값을 쓴다. 어느 자리의 제목이든 비었거나 팩 id와 같으면 제목이 없는 것으로 본다(#1134). 모두 없으면 팩 id를 낸다. MCP `content_pack_list`, REST `/api/packs`, CLI `packs list`와 `packs show`가 이 순서를 함께 쓴다. 보이는 제목은 `pack_registry.candidate_titles`가 정한다. `packs list`의 표만 60자에서 자른다.

목록 검색(`content_pack_list`의 `query`)은 제목과 설명으로 점수를 매긴다. 사람이 쓰는 이름이 제목에 없으면 그 이름으로 물어도 팩을 찾지 못한다. 다른 언어의 이름이나 줄임말로도 찾게 하려면 그 낱말을 설명이나 매니페스트의 `keywords`, `tags`에 적는다. 팩 id를 제목으로 보이는 팩은 id의 낱말도 제목의 낱말로 센다. 등록부의 제목이 팩 id이거나, 등록부에 제목이 없고 매니페스트의 제목이 팩 id인 팩도 같다. 그런 팩은 매니페스트나 앵커의 제목으로도, id의 낱말 일부로도 찾는다. 다른 팩에서는 id에만 있는 두 글자 이상의 낱말에 설명의 낱말보다 작은 점수를 준다(#1153). 그래서 id의 낱말로 물으면 그 팩이 모두 나오고, 제목이나 설명에 그 낱말이 있는 팩이 앞이다.

한글 낱말은 조사를 뗀 꼴로도 찾는다(#1153). "농장을"로 물어도 "농장"이 든 팩이 나온다. 팩마다 적힌 꼴과 조사를 뗀 꼴의 점수 가운데 큰 쪽을 쓴다. 볼 수 있는 어느 팩의 id, 제목, 출처, `keywords`, `tags`에 적힌 꼴이 그대로 있으면 그 낱말은 조사를 떼지 않는다. 그래서 한계가 둘 있다.

- 제목이 "고양이 사전"인 팩이 있으면 "고양이"를 "고양"으로 읽지 않는다. "고양이"가 설명에만 있거나 어느 팩에도 없으면 "고양"이 든 팩도 나오고, 그 말이 제목이면 앞에 나온다.
- 다른 팩의 제목이나 id에 "농장을"이 그대로 있으면 "농장을"로는 "농장"만 든 팩을 찾지 못한다. 조사를 빼고 묻는다.

조사의 목록은 원문 검색의 것(#1063)이다.

석 자 이상의 낱말은 띄어쓰기가 달라도 찾는다(#1298). "별자리이야기"로 물으면 제목이 "별자리 이야기"인 팩이 나온다. 팩의 제목이나 설명에서 낱말 하나나 이어진 낱말 여럿이 물음의 낱말과 글자까지 같아야 하고, 마지막 낱말에는 조사가 하나나 둘 붙어도 된다. 그래서 설명에 "하늘길법과"나 "하늘길법에서만"으로 적힌 "하늘길법"도 찾는다. 조사가 아닌 끝("하늘길법이다")이 붙은 넉 자 이상의 낱말은 찾지 못한다. 낱말의 일부("서울시청"과 "서울시 청소년")와 문장부호로 나뉜 말은 맞지 않는다. 점수는 물음과 똑같이 적힌 낱말보다 조금 낮고, 한 낱말은 한 번만 센다. 조사를 떼지 않는 위의 규칙은 여기에도 쓴다.

한 글자 이름은 제목, `keywords`, `tags`에 따로 적혀 있을 때만, 그 팩에 맞은 긴 낱말이 없을 때 찾는다(#1298). 점수가 가장 낮아 긴 낱말로 맞은 팩의 뒤에 나온다. 흔한 조사와 대명사("는", "이", "그", "수", 영문 "a"와 "I"), 아포스트로피에 붙은 영문자, 숫자, 조사가 붙은 한 글자("흙을")는 찾지 않는다.

**포크.** `pack_fork`에 제목이나 설명을 주지 않으면 원본이 목록에서 보이는 글을 쓴다(#1134). 원본에 제목이 없으면 새 팩의 제목도 비운다. 새 팩은 자기 id로 보인다. 설명도 같다.

**바꾸는 명령.** `opencrab packs set-title`은 등록부 행의 제목과 설명을 바꾼다. 다른 표는 바꾸지 않는다. 단일 SQLite, 다섯 파일과 PostgreSQL에서 같다.

```bash
opencrab packs set-title PACK_ID --title "새 제목"            # 계획. 지금 값과 새 값을 낸다
opencrab packs set-title PACK_ID --title "새 제목" --apply    # 바꾼다
opencrab packs set-title PACK_ID --description "" --apply    # 설명을 지운다
```

`--title`과 `--description` 가운데 하나는 준다. 주지 않은 값은 그대로 둔다. `updated_at`은 바뀌고 `ingested_at`은 그대로다.

- **앵커 노드(`dataset:PACK_ID`)의 제목은 바꾸지 않는다.** 팩 파일의 앵커를 고쳐 다시 적재하면 바뀐다. 읽는 순서에서 등록부가 앞이므로 목록과 팩 선택은 바로 새 제목을 쓴다. 노드 검색은 앵커의 옛 글을 찾는다.
- 등록부의 설명을 지우면 매니페스트나 앵커의 설명을 쓴다.
- 새 제목을 팩 id와 같게 주면 제목이 없는 것과 같다. 매니페스트나 앵커의 제목이 보인다.

| `error` | 뜻 | 할 일 |
|---|---|---|
| `pack_not_found` | 로컬 사용자가 소유한 `ready` 팩이 아니다. 없는 팩과 남의 팩의 답이 같다 | id를 확인한다. `creating`이나 `partial`이면 `packs repair-registry`를 본다 |
| `nothing_to_change`, `empty_title`, `title_too_long` | 바꿀 값이 없거나, 제목이 비었거나, 등록부의 열(512자)보다 길다 | 값을 고친다 |

`store_in_use`, `store_unavailable`과 로컬 사용자 오류의 뜻은 [등록 절](#등록부-밖-팩-id의-등록-1044)과 같다. 거부와 실패는 종료 코드 1이다.

시험: `pytest tests/test_issue1119_pack_title.py tests/test_pack_registry.py -q`.
