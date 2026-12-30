# MCP 도구 카탈로그와 tool_search (#135)

연결 이후 클라이언트가 최신 도구 카탈로그를 발견하는 경로를 기록한다. 표준 경로는
언제나 `tools/list` 다(modern 경로는 ttlMs/cacheScope 신선도 계약 포함 — see
docs/mcp-protocol-compat.md). `tool_search` 는 그 위의 보조 discovery 표면이다.

## 짧은 목록과 상세 조회 (#531)

`tools/list`는 연결마다 모델의 컨텍스트에 실린다. 그래서 목록에는 짧은 글만 싣고 긴 계약은 `tool_search`로
조회한다. 허용된 도구와, 스키마에 선언한 인자의 이름, 형, 필수 여부, enum, 기본값은 모두 목록에 있다.

상세 조회는 `tool_search(query="<도구 이름>", include_schema=true, limit=1)`이다. 도구와 인자의 전체 글이 같은
`description` 키에 온다. 서버 안내(`instructions`)와 `tool_search`의 설명이 이 호출을 알린다. 전체 글이 따로 있는
도구의 짧은 글은 `Details: tool_search.`로 끝난다.

도구를 더하거나 고칠 때:

- 스키마의 `description`에는 무엇을 하는지와, 모르고 부르면 되돌리기 어렵거나 헛부르는 사실만 적는다.
- 나머지는 `@tool`의 `details`(도구)와 `argument_details`(최상위 인자)에 적는다.
- `tests/test_tool_details_531.py`가 도구와 인자의 글 길이, 목록 전체의 크기에 상한을 건다. 도구가 늘어 전체 상한에
  닿으면 먼저 기존 글을 줄인다.

지금 크기를 보는 명령:

```bash
python -c "import json; from opencrab.mcp.tools import TOOLS; print(len(json.dumps(TOOLS, ensure_ascii=False)))"
```

문법의 이름이 무슨 뜻인지는 `tool_search`가 아니라 `ontology_manifest`에 `space`나 `relation`을 주어 조회한다(#1089).

## 카탈로그 스냅샷

`opencrab.mcp.tools._registry.get_tool_catalog(principal)` 이 단일 출처다.

- **가시 범위**: `tools/list` 와 동일한 노출 필터(`_tool_allowed`)를 공유한다.
  principal 의 access tier 밖 도구는 스냅샷·fingerprint 어디에도 반영되지 않는다 —
  숨김 도구는 미등록 도구와 구별 불가라는 #150 불변식이 fingerprint 채널에서도 성립한다.
- **entry 필드**: `name`, `summary`(목록의 짧은 글), `description`과 `inputSchema`(전체 글),
  `access`(read/write/admin tier),
  `requires_write_lock`(교차 프로세스 write.lock 필요 여부 — access 분류와 다른 축이다.
  `ontology_query` 는 lock 불필요이지만 billing 부수효과 때문에 write tier 다).
- **결정성**: 배열 순서가 레지스트리 order 정렬 그대로다. 원시 order 값은 노출하지
  않는다(원격 뷰의 정수 갭이 숨김 슬롯을 시사하는 것을 막는다).
- **fingerprint**: 가시 도구의 `tools/list` 목록과 entry 배열의 canonical JSON sha256. 짧은 글이나 전체 글 하나만
  바뀌어도 바뀐다. 같은 프로세스·같은 가시 뷰에서는 상수다 — 레지스트리는 import 시점에 고정되기 때문이다. 레지스트리가
  런타임 가변이 되는 날, 이 값이 stale 응답 감지의 기반이 된다.
- 스냅샷은 매 호출 재계산되고 deepcopy 로 격리된다(반환값 변조가 레지스트리에
  닿지 않는다).

## tool_search 계약

항상 노출되는 bootstrap 표면이다(READ tier — 로컬·원격 모두 가시). 스토어를 만지지
않는 순수 레지스트리 조회라 billing 부수효과가 없다.

- 입력(전부 optional, **명시적 JSON null 은 생략과 동치**, 공개 inputSchema 도
  `["<type>","null"]` 로 이를 선언한다):
  - `query`: 이름과 전체 설명의 대소문자 무시 부분 문자열. 비면 가시 카탈로그 전체. 짧은 글은 찾지 않는다.
    여러 도구의 짧은 글에 `tool_search`가 있기 때문이다.
  - `access`: `read`/`write`/`admin` 필터.
  - `include_schema`: true 면 각 entry 에 inputSchema 를 더하고 전체 글을 싣는다. 아니면 `description`은 짧은 글이다.
  - `limit`: 정수 >= 1. 없으면 무제한.
- 출력: `catalog_version`(fingerprint), `generated_at`, `total_matched`, `returned`,
  `tools`(name-매치 그룹 우선, 그다음 description-만 매치 그룹, 각 그룹은 카탈로그
  순서), `note`.
- **검색 결과는 실행 권한을 부여하지 않는다.** 실행은 언제나 exact name 의
  `tools/call` 이며 `dispatch_tool` 의 독립 tier 게이트를 그대로 지난다.
- 검색 대상은 MCP 도구 카탈로그뿐이다. content/schema pack 의 탐색은 전용 도구
  (`content_pack_list`, `schema_pack_list`)가 담당한다.

## content_pack_list의 소유 여부와 시각 (#504)

팩마다 기존 세 키(`pack_id`, `node_count`, `title`) 뒤에 네 키를 더한다. 인자와 정렬은 그대로다.

- `is_owner`: 부른 사용자가 소유자인지. 소유자의 식별자는 내지 않는다.
- `created_at`, `ingested_at`, `updated_at`: `YYYY-MM-DDTHH:MM:SSZ` 형식의 UTC. 모르면 `null`이다.
- `forked_from`: 부른 사용자가 소유한 포크에만 있다. 원본의 팩 id다(#1171).

뜻과 기록 시점은 `docs/pack-contract-layer.md`의 "팩의 소유 여부와 세 시각"에 있다.
재현: `pytest tests/test_pack_dates.py tests/test_content_pack_list_query.py -q`.

## ontology_versions (#840, #809 R1)

판본 행을 시간 좌표로 읽는 READ 도구다. 계약은 `docs/issue-809-point-in-time-query.md`
5~13절이다. 계량 기록을 남기지 않는다. 판본 표가 있는 단일 SQLite 저장소와, 판본 표와
등록부가 같은 PostgreSQL DB에 있는 저장소에서 읽는다(#840). 그 밖의 저장소는
`version_read_unavailable`을 돌려준다. 판본 표가 없는 저장소에서 다른
도구의 동작은 바뀌지 않는다.

- 모드(`mode`, 커서가 없으면 필수):
  - `as_of`: 결과 단위(논리 대상, 관할)마다 좌표에서 고른 판본과 후보를 낸다.
    `valid_at`(날짜 또는 UTC 시각)과 `valid_window`(관할 시간대별 구간)는 함께 줄 수
    없다. 둘 다 없으면 지금 시각이다.
  - `history`: 판본마다 묶어 기록 상태와 그 근거 행을 낸다. 판본은 첫 기록 순번과 판본 id 순서, 한 판본
    안의 상태는 기록 순번 순서다(계약 8절). `direction`(`asc` 기본, `desc`)으로 뒤집는다.
  - `timeline`: `axis`(`event`, `valid_from`, `recorded`, 필수)의 시간 순서로 판본 상태를 낸다.
    `range`는 반열린 구간 `[from, to)`이다. 일부만 겹치는 항목은 `range_match: indeterminate`와
    `range_match_reason`(`coarse_value` 또는 `uncertain_boundary`)을 낸다. `direction`을 받는다.
- 공통 인자: `known_at` 또는 `known_seq`와 `epoch`(기록 시점, 앞 응답의 두 값을 함께 준다),
  `pack_ids`, `pack_family`, `source_keys`, `logical_ids`, `limit`(기본 100, 최대 1000), `cursor`.
  목록 인자는 집합이고 빈 목록과 NUL 문자는 `invalid_argument`다. 커서가 있으면 `limit` 말고 다른
  인자를 주지 않는다(`mode`도 생략한다). 모드에 없는 인자는 `argument_not_allowed_for_mode`다.
- `as_of`의 `expand`: `none`(기본) 또는 `content_edges`. 후보 판본의 내용 엣지를 엣지 행으로 더하고 도착
  대상을 같은 좌표로 판정한다.
- 요청 크기: 정규화한 요청의 UTF-8 바이트가 `REQUEST_CHAR_LIMIT`(131,072)를 넘으면 `request_too_large`다.
- 응답 공통 필드: `mode`, `epoch`, `known_seq`, `known_at`, `known_at_source`,
  `query_started_at`, `total`, `items`, `next_cursor`, `page_truncated`. `as_of`와 날짜
  좌표의 `timeline`은 `tzdata_version`을 더한다.
- 판정: 단위 상태(`selected`, `conflict`, `indeterminate`, `conditional`, `gap`,
  `not_yet_effective`, `ended`, `not_recorded`, 직접 지정의 `not_found`와
  `not_applicable`)는 "그 기간에 유효함"만 말한다. 법적 적용 가능성은 판정하지 않는다. 조건 근거가 있는 판본에만
  `legal_applicability`를 붙여 그 사실을 알린다.
- 커서: 첫 페이지의 기록 순번과 팩 범위 digest를 담는다. 이어 읽는 동안 새 기록이
  생겨도 순회 결과는 바뀌지 않는다. 복원으로 epoch가 바뀌면
  `cursor_stale`(`epoch_changed`), 읽을 수 있는 팩 범위가 바뀌면
  `cursor_stale`(`pack_changed`)이다.
- 오류 모양은 `{"error": 이름, "detail": 설명}`이다. 단, 스키마의 형, 허용 값, 최솟값에 어긋난 인자는 `tools/call`이
  먼저 거부하고 이름 대신 문장으로 답한다(#1148, docs/mcp-protocol-compat.md). 이름:
  - 인자: `invalid_argument`, `invalid_limit`, `mode_required`, `invalid_mode`,
    `argument_not_allowed_for_mode`, `conflicting_coordinates`, `axis_required`, `invalid_axis`,
    `invalid_range`, `request_too_large`.
  - 시간 값: `invalid_time_value`(달력 범위 밖 포함), `invalid_time_zone`, `time_zone_required`,
    `time_zone_ambiguous`, `time_nonexistent`, `valid_window_zone_missing`.
  - 기록 좌표: `known_at_in_future`, `known_seq_in_future`, `invalid_known_seq`, `epoch_mismatch`.
  - 커서: `invalid_cursor`(저장소를 열기 전에 거부), `cursor_with_arguments`, `cursor_stale`.
  - 그 밖: `response_too_large`, `version_read_unavailable`, `version_read_failed`.
- 크기: 필드 하나는 #511의 필드 상한으로 자르고 `truncation`(`{"limit_chars", "fields"}`, 기존 관례)에 적는다.
  페이지는 응답 예산에 맞게 줄이고 `page_truncated`로 알린다.

재현 명령은 아래 "재현 명령" 절의 판본 읽기 항목이다.

## 상한과 잘림 표시 (#994, #995)

아래 도구는 상한까지만 돌려준다. 상한 안의 행은 저장 순서가 아니라 정해진 순서로 고른다. 읽을 수 있는
범위에 행이 더 있으면 응답이 알린다. 표시 필드는 해당할 때만 생긴다.

| 도구 | 상한 | 순서 | 더 있을 때 |
|---|---|---|---|
| `ontology_list_nodes` | `limit`(기본 100) | 노드 id. `order_by`를 주면 아래 절의 순서 | `total`이 전체 수다 |
| `ontology_list_edges` | `limit`(기본 200) | 출발 id, 관계, 도착 id | `truncated: true`. `total`은 돌려준 수다. `offset`으로 이어 읽는다 |
| `content_pack_list` | `limit`(기본은 `query`를 주면 10, 아니면 없음) | `query`를 주면 점수, 아니면 노드 수. 같으면 팩 id | `truncated: true`. `total`은 돌려준 수다 |
| `ontology_query` | `limit`(기본 10). 재순위를 하면 80. 검색마다 읽는 행의 상한이 따로 있다 | 점수 | 더 큰 `limit`으로 80건이 차거나, 행의 상한에 닿아 결과가 `limit`보다 적으면 `warnings`가 알린다(#1148, #1365) |
| `ontology_impact` | `affected_nodes` 20개 | 두 방향과 여러 관계를 번갈아(#937) | `affected_nodes_truncated: true` |
| 같음 | `affected_spaces`와 영향 분류는 이웃 50개 | 같음 | `affected_spaces_truncated: true` |
| `ontology_lever_simulate` | 결과 관계 20개, 방향을 모르는 결과 20개, 개념 10개 | 관계, 노드 id | `predicted_outcome_changes_truncated: true`, `affected_outcomes_truncated: true`, `affected_concepts_truncated: true` |

- `ontology_list_nodes`와 `ontology_list_edges`의 `limit`이 0이면 빈 쪽이다. 이때는 `truncated`를 넣지 않는다. 두 도구와 `content_pack_list`는 음수를, `ontology_query`는 1보다 작은 값을 거부한다(#1299).
- `ontology_query`는 팩 고르기의 경고(읽을 수 없거나 없는 팩, 빈 계열 등)를 최상위 `warnings`에 싣는다(#1299). `include_pack_provenance`가 `false`여도 남는다. `pack_filter.warnings`에도 그대로 있다.
- `ontology_query`의 `offset`은 처음 `limit`개로 된 창 안의 위치다. `limit` 이상이면 맞는 결과가 더 있어도 0건이고 `warnings`가 알린다. `limit`을 키워야만 더 볼 수 있다. REST와 CLI도 같다(#1148).
- `ontology_query`는 재순위와 상관없이 검색마다 정해진 수의 행만 읽는다. `limit`이 40 이하이면 의미 검색 40행, 노드와 원문의 낱말 검색 60행씩이고(관계를 묻는 질문은 더 읽는다), 40을 넘으면 80행과 180행씩이다. 그래서 `limit`을 40까지 늘리면 같은 순위를 더 길게 받고, 40을 넘으면 첫 결과와 고른 팩도 바뀔 수 있다. 물은 조문의 자리 같은 예외는 `docs/ARCHITECTURE.md`의 "요청한 수와 순위"에 있다(#1485). 한 노드의 행은 결과 하나가 되므로, 맞는 조각이 많은 문서 하나가 행을 다 쓰면 다른 문서가 빠진다. 어느 검색이 그 수만큼 읽었는데 결과가 `limit`보다 적으면 `warnings`에 `limit: the search stopped before it had 10 results; ...`가 온다. 질문을 좁히거나 `limit`을 40보다 크게 한다. REST는 `limit`을 25까지만 받으므로 질문을 좁힌다. 이미 40을 넘었으면 질문을 좁히라고만 말한다. 상한에 닿았다는 뜻이므로 빠진 것이 없을 때도 붙을 수 있다. REST와 CLI도 같다. CLI는 stderr에 쓴다(#1365).
- `ontology_query`의 결과에서 `graph_context`가 `null`이면 이 질의의 다른 결과와 이어진 엣지를 찾지 못했다는 뜻이다. 관계가 없다는 뜻이 아니다. 엣지가 더 있으면 `more_edges`가 그 수다(#1151).
- `ontology_query`의 결과가 자료(`evidence`, `resource`)가 아닌 노드이면 `relations`에 그 노드의 직접 관계가 5개까지 있다. `name`은 상대의 이름이다. 같은 상대와 관계가 여럿이면 저마다 센다. `more_relations`가 `true`이면 더 있다. 모두 읽으려면 `ontology_list_edges`에 `node_id`를 준다(#1151, #1340).
- `ontology_query`의 `warnings`에 `question: no returned result contains 제99조의5`가 있으면 질문한 조문이나 별표가 돌려준 결과에 없다는 뜻이다. `온실관리법 제9조`처럼 법령 이름까지 적혀 있으면 그 번호가 다른 이름의 법령에만 있다는 뜻이다(줄인 이름으로 물었으면 정식 이름의 그 조문이 맞을 수 있으니 결과의 법령 이름을 확인한다). `QX1400R` 같은 품번이면 다른 품번의 값만 나온 것이다(#1302). 옆 조문이나 다른 품번을 근거로 답하지 말고 다시 찾거나 없다고 알린다(#664). `question: the search did not look for 제74조`이면 자리가 모자라 찾지 않은 것이므로 `limit`을 늘리거나 조문을 나누어 묻는다(#1458). 결과의 `relevance`는 재정렬 서버가 준 관련도이고 서버가 있을 때만 있다(#663, `docs/issue-663-rerank.md`).
- 질문은 같은 언어로 적힌 글을 가장 잘 찾는다. 서버는 질문을 번역하지 않고, 다른 언어의 글을 놓쳐도 경고가 없다. 답이 다른 언어의 글에 있을 수 있으면 `ontology_query`를 그 언어로 한 번 더 부른다(#1324).
- `ontology_query`에 `spaces`를 주면 관계 탐색도 그 공간 안에서만 한다(#52). 두 공간 사이의 관계가 필요하면 둘을 함께 준다.
- `ontology_list_nodes`와 `ontology_list_edges`에 준 `pack_id`를 쓸 수 없으면 `warnings`가 오고 그 팩의 것은 0건이다. `pack_family`를 함께 주었으면 계열의 것은 나온다. 없는 팩과 읽을 수 없는 팩은 같은 문장이다(#1148).
- 순서는 모두 코드 포인트 순서이고 SQLite와 PostgreSQL이 같다.
- `ontology_impact`의 `affected_spaces`에는 `affected_nodes`에 나오지 않은 이웃의 공간도 들 수 있다.
- `ontology_list_edges`에 팩을 주면 그 팩에 속한 엣지를 준다(#1297). 엣지는 자기 `pack_id`의 팩에 속하고, 없으면 출발
  노드의 팩에 속한다. 그래서 다른 팩의 노드로 가는 엣지도 나온다. 두 끝의 팩은 `source_props`와 `target_props`의
  `pack_id`로 안다. 다른 팩이 이 팩의 노드로 이은 엣지는 그 팩의 목록에 있다. 두 끝과 엣지의 팩 가운데 하나라도 읽을
  수 없으면 엣지는 나오지 않고, 그런 엣지가 있다는 것도 알리지 않는다. `pack_family`도 같다.
- `ontology_list_edges`에 `node_id`를 주면 그 노드에서 나가거나 들어오는 엣지를 모두 준다(#1340). 자기 자신으로 가는 엣지는
  한 번 나온다. 팩을 함께 주면 둘 다 맞는 것이다. 두 끝의 `source_props`와 `target_props`에는 `id`, `name`, `space`, `pack_id`만
  있다. 나머지 속성은 `ontology_get_node`로 읽는다. `name`은 이름이 없으면 `null`이다. 엣지의 속성은 모두 있다. 없는 노드, 읽을 수
  없는 노드, 관계가 없는 노드는 같은 빈 목록이다. 물은 id는 `node_id_filter`에 있다.
- `ontology_list_edges`를 이어 읽을 때는 `offset`에 `limit`을 더한다. `total`을 더하면 해독하지 못해 뺀 행만큼 겹친다. `offset`은
  조건에 맞는 행을 읽으며 세므로 뒤쪽일수록 느리다. `node_id`를 주면 쪽마다 그 노드의 엣지를 모두 읽으므로 비슷하다. 쪽 사이에 엣지를 쓰거나 지우면 겹치거나 빠질 수 있다.
- `ontology_list_edges`는 속성을 해독하지 못한 행을 빼기 전에 잘림을 정한다. 그래서 `total`이 `limit`보다 작아도
  `truncated`가 있을 수 있다. 뺀 수는 `property_decode_error_count`다.
- `ontology_impact`와 `ontology_lever_simulate`는 그래프를 읽지 못하면 `graph_error`를 넣는다. 이때 빈
  목록은 이웃이 없다는 뜻이 아니다. 없는 노드와 읽을 수 없는 노드는 같은 응답이고 `graph_error`가 없다.
  그 밖의 키는 아래 절에 있다.
- REST `POST /api/impact`의 응답은 `ontology_impact`와 같다. REST `GET /api/nodes`와 `GET /api/edges`도
  고정 상한에서 잘리면 `truncated: true`를 넣는다.

재현: `"<워크트리>/.venv/bin/python" -m pytest tests/test_capped_graph_reads.py -q`(PostgreSQL 시험은
`OPENCRAB_PG_TEST_URL`이 필요하다).

## 분석 도구의 답 (#1072)

서버가 저장소를 연 뒤에는 `ontology_impact`와 `ontology_lever_simulate`가 아무것도 저장하지 않으며 다른 프로세스의
쓰기를 기다리지 않는다. 저장소를 여는 첫 호출은 다른 읽기 도구와 같이 `write.lock`을 기다릴 수 있다(#684). 계산하는
동안 읽을 수 있는 팩이 줄면 다시 계산하고, 계속 줄면 `{"error": "read_scope_changed", ...}`로 답한다.

| 키 | 뜻 |
|---|---|
| `found` | `true`: 읽을 수 있는 팩에 노드가 있다. `false`: 없다. 영향 분류, 이웃, 예측이 비어 있다. `null`: 조회가 실패해 모른다. `graph_error`가 함께 있다 |
| `node_type` | 찾은 노드의 유형 |
| `is_lever`(레버) | `false`: 레버 공간의 노드가 아니다. 예측이 비어 있고 `note`가 유형을 알린다. `null`: 노드가 없거나 공간을 알 수 없다. 공간만 모르는 노드는 관계로 예측한다 |
| `name`(레버의 결과와 개념) | `name`, `title`, `label` 가운데 글이 있는 첫 값. id와 같은 값은 이름이 아니다. 없으면 `null` |
| `predicted_delta`(레버) | `magnitude`에 요청한 방향의 계수와 관계의 계수를 곱한 값(`raises` 1, `lowers` -1, `optimizes` 0.8, `stabilizes` 0). 소수 넷째 자리까지 적고, 그러면 0이 되는 작은 값은 유효 숫자 네 자리로 적는다(#1464). 방향과 상대 크기만 뜻하고 잰 값이 아니다 |
| `affected_outcomes`(레버) | `affects`로 이은 결과(#1114). 영향을 주지만 방향이 적혀 있지 않아 `predicted_delta`가 없다. `predicted_outcome_changes`에는 나오지 않는다 |

한계

- 스키마 팩이 더한 유형의 노드에 공간이 저장되어 있지 않으면 레버인지 알 수 없다. 이때 `is_lever`는 `null`이다.
- 노드와 이웃을 따로 읽는다. 그 사이에 다른 쓰기가 노드를 지우면 `found: true`와 빈 목록이 함께 나올 수 있다.

재현: `"<워크트리>/.venv/bin/python" -m pytest tests/test_analysis_reads_only.py tests/test_impact_graph_paths.py -q`.

## 노드 목록의 정렬, 조건, 계열 (#583, #779)

`ontology_list_nodes`는 속성 값으로 기록을 정확히 읽는다. 의미 검색을 쓰지 않는다. 인자를 생략한 호출의
결과와 응답 모양은 그대로다.

| 인자 | 뜻 |
|---|---|
| `where` | 속성 이름과 값의 객체. 모든 짝이 맞는 노드만 고른다. 20개까지다 |
| `order_by` | 정렬할 속성의 이름이나 `$updated_at` |
| `direction` | `order_by`의 방향. `desc`(기본)나 `asc` |
| `offset` | 건너뛸 행의 수. 기본 0 |
| `pack_family` | 팩 계열. 규칙은 `ontology_query`와 같다. `ontology_list_edges`에도 있다 |

예: 한 팩의 최근 기록 열 건.

```json
{"pack_id": "<팩>", "where": {"node_type": "LogEntry"}, "order_by": "ended_at", "limit": 10}
```

- 범위, 공간, 조건, 정렬을 모두 적용한 뒤 `offset`과 `limit`으로 자른다. `total`은 조건에 맞는 전체 수다.
- **순서.** 숫자, 문자열, 나머지의 차례다. 나머지는 속성이 없거나 null, 참거짓, 객체, 목록인 노드다. 이 차례는
  방향과 무관하므로 값이 없는 노드는 늘 맨 뒤다. 방향은 숫자끼리, 문자열끼리만 바꾼다. 동률은 노드 id의
  오름차순이다.
- **조건.** 형까지 같아야 한다. 1과 1.0은 같고, 1과 "1"과 참은 서로 다르다. 값은 문자열, 숫자, 참거짓이다.
- **숫자의 범위.** -2^63 이상 2^63 미만만 견준다. 범위 밖의 저장 값은 나머지로 보고, 범위 밖의 조건 값은 오류다.
- **이름.** `properties`에 저장된 이름을 쓴다. `node_type`은 노드의 유형이다. 공간은 `space` 인자로 고른다.
  큰따옴표, 역슬래시, 제어 문자가 있거나 `$`로 시작하는 이름은 받지 않는다.
- **`degree`.** 팩의 생산자가 적은 이웃 수다. 서버는 세지 않고, 엣지를 더하거나 지워도 고치지 않는다. 주지 않은
  팩의 노드에는 없다(#1155). 전에 적재한 노드에는 0이 저장되어 있을 수 있다. 이웃이 없다는 뜻이 아니므로 읽기
  응답은 0을 내지 않는다. `where`와 `order_by`는 저장된 값을 본다. 그래서 `{"degree": 0}`은 이런 노드를 고르고,
  정렬은 0의 자리에 놓는다. `ontology_query`는 그래프로 닿은 결과의 `metadata`에만 노드의 속성을 싣는다. 벡터나 색인이
  찾은 결과에는 이 값이 없다. 이웃을 보려면 `ontology_impact`나 `ontology_list_edges`(`node_id`)를 쓴다.
- **시각 속성.** 문자열로 견준다. 그래서 한 형식(예: UTC의 ISO 8601)으로 적힌 속성만 시간 순서가 된다.
  `2024. 3. 5.`처럼 자릿수를 채우지 않은 날짜는 시간 순서가 아니다.
- **`$updated_at`.** 이 저장소가 그 노드의 문서를 마지막으로 쓴 시각이다. 기록의 시각이 아니다. 노드를 다시 쓰면
  내용이 같아도 바뀐다. 전체 적재는 모든 노드를 다시 쓰고, 증분 적재는 달라진 노드만 다시 쓴다. 팩, 공간, 노드 id가
  모두 같은 문서가 없는 노드는 맨 뒤다. 읽는 동안 다른 쓰기가 끝나면 `total`과 행이 잠시 어긋날 수 있다.
- **비용과 상한.** `where`나 `order_by`가 있으면 범위의 노드를 모두 읽는다. 범위의 노드가 100,000개를 넘으면
  지금 범위의 노드 수를 담은 오류로 답한다. 팩, 계열, 공간으로 좁힌다.
- **계열.** `pack_id`와 함께 주면 합집합이다. 읽을 수 있는 구성원이 없으면 `warnings`가 붙고, `pack_id`도 없으면 빈
  목록이다. 읽기 범위 전체로 넓어지지 않는다. 계열을 준 응답에만 `pack_family_filter`가 있다. 엣지 목록은 구성원에 속한 엣지를 낸다. 규칙은 "상한과 잘림 표시" 절에 있다(#1297).
- 잘못된 인자는 저장소를 열기 전에 `{"error": ...}`로 답한다.

재현: `"<워크트리>/.venv/bin/python" -m pytest tests/test_node_listing_583.py -q`(PostgreSQL 시험은
`OPENCRAB_PG_TEST_URL`이 필요하다).

## 기존 읽기 도구와 판본 행 (#841, #809 R2)

판본 쓰기(#839)는 개정본 노드(`vrev:`)와 그 내용 엣지를 일반 그래프 행으로 쓴다.
기존 읽기 도구의 동작은 아래와 같다. 상세와 재현 명령은 `docs/ARCHITECTURE.md` 12절이다.

- `ontology_list_nodes`: 개정본 노드는 `nodes`와 `total`에서 빠진다. 그래서
  `content_pack_list`의 `node_count`가 더 클 수 있다.
- `ontology_list_edges`: 끝점 하나라도 개정본인 엣지는 빠진다.
- 이웃 확장, 관계 조회(`ontology_lever_simulate` 등), `ontology_impact`의 그래프 읽기도
  개정본을 내지 않는다.
- `ontology_get_node`: 개정본 id는 `version_ref`(판본 식별 키, `epoch`, `known_seq`,
  최근 기록 상태 `state`, `current_use`, `closed_by`)를 더한다. 논리 대상 id는
  `version_axis`(`valid` 또는 `event`)를 더한다. 두 필드는 판본 행이 있을 때만 생긴다.

## 엣지에 적는 공간 (#1103)

`ontology_add_edge`, `pack_ingest`, `harness_promotion_apply`는 엣지에 적은 공간이 끝점 노드의 실제 공간과 다르면 저장하지 않고 실제 공간을 알린다.

## 엣지의 최대 개수 (#1093)

유형 스키마가 어떤 관계의 최대 개수를 선언하고 새 엣지가 그것을 넘으면 선언의 `severity`를 따른다. 지금 배포하는 스키마에는 최대 개수가 없다.

| `severity` | 답 |
|---|---|
| `reject` | 저장하지 않는다. `ontology_add_edge`는 `error`, `pack_ingest`는 `edge_errors`(`reject_codes`는 `grammar_rejected`), `harness_promotion_apply`는 `errors`에 이유가 있다. REST는 422다 |
| `warn` | 저장하고 `warnings`에 이유를 싣는다. `harness_promotion_apply`는 그 엣지의 `edge_receipts`에 싣는다. 경고가 없으면 `warnings`도 없다 |

이미 있는 엣지를 다시 쓰는 것은 세지 않는다. 선언의 모양과 최소 개수는 [적재 계약](./pack-contract-layer.md#관계의-요구-1093)에 있다.

## 노드의 속성 변경 (#1200)

`ontology_update_node(node_id, set, unset)`와 REST `PATCH /api/nodes`는 같은 본문을 받는다.
엣지 변경 도구와 같은 부분은 요청의 `set`, `unset`과 응답의 `changed`다.
`ontology_add_node`에 같은 id로 다른 내용을 보내면 `this pack already has this node`로 거부한다.
거부 문장의 `these properties differ`에서 이름을 확인하고, 고칠 속성만 다음처럼 보낸다.

```json
{"node_id": "valve", "set": {"name": "급수 밸브", "description": "물을 차단한다."}, "unset": ["draft_note"]}
```

- 저장된 노드 하나를 고친다. 보내지 않은 속성과 엣지는 그대로다. `set`은 최상위 값을 통째로 바꾼다.
  `null`도 값이다. `unset`은 나열한 이름을 지운다. 이름을 하나 이상 적고 양쪽에 같은 이름을 쓰지 않는다.
  바꾼 결과가 유형의 필수 속성 등 처음 저장할 때의 검사를 통과해야 한다.
- `id`, `space`, `node_type`, `pack_id`, `pack`, 소유자와 작성자 정보, 해독 오류 표시는 바꿀 수 없다.
  `Claim`의 `status`는 `ontology_set_claim_status`로 바꾼다. 다른 속성을 고칠 때는 승격 근거를 다시 검사하지 않는다.
- 앵커는 고칠 수 없다. 등록부의 제목과 설명은 `opencrab packs set-title`로 바꾼다.
  앵커 노드의 글은 팩 파일을 고쳐 증분 적재한다. 판본의 논리 대상과 개정본도 고칠 수 없다.
  새 개정본은 `ontology_record_versions`로 기록한다.
- 같은 팩에서 id와 본문이 원문과 같은 `evidence` 공간의 `TextUnit`은 원문의 사본이다.
  `text`와 원문에서 가져온 `title`, `source`, `provenance`는 `pack_ingest`로 원문을 다시 보내 바꾼다. `source_id`와 `text_as_node: false`를 적는다.
  이때 사본에 따로 추가한 속성과 `provenance`는 사라진다. 새 `provenance`는 REST `/api/ingest`의 `metadata`로 적는다.
  `source_id` 없이 같은 본문을 다시 보내면 모두 그대로 남는다(#1472).
  청크와 id만 공유하는 노드는 이 속성들도 바꿀 수 있다. 두 경우 모두 원문의 벡터는 그대로다.
  원문이 있는지 확인할 수 없으면 쓰지 않는다.
- `changed`에는 실제 바뀐 이름과 이전 값이 있다. 새 이름의 이전 값은 `null`이다.
  변경할 때 옛 속성 `pack`과 `node_type`도 빼고 이전 값을 싣는다. 노드의 유형은 그대로다.
  옛 속성 `node_type`이 남은 행에 같은 값만 보내면 예약 속성을 다시 쓸 수 없어 422로 거부한다.
  감사에는 바뀐 이름만 남긴다.
  달라진 것이 없으면 `unchanged: true`와 `changed: {}`를 준다.
  변경이 없는 엣지는 쓰기를 생략하지만 노드는 문서와 검색 색인을 복구할 수 있도록 다시 쓴다.
- 단일 SQLite는 임베딩, 저장이나 감사 기록이 실패하면 변경을 남기지 않는다. 다섯 파일과 PostgreSQL의 기본 구성은 저장소마다 커밋한다.
  그래프만 바뀌고 문서나 벡터 쓰기가 실패하면 `partial`과 `retry`가 있다. 같은 요청을 다시 보낸다.
  감사만 실패하면 속성은 이미 저장됐다. 같은 요청을 다시 보내도 처음 바뀐 이름은 감사에 남지 않는다.
- REST는 없거나 읽을 수 없는 노드에 404, 읽기만 가능한 팩에 403(`PACK_NOT_WRITABLE`), 잘못된 요청에 422를 준다.
  읽은 뒤 노드가 바뀌거나 사라지면 409다. 같은 팩의 원문이 그 id에 생기거나 사라져도 409다. 노드를 다시 읽고 고칠 내용을 정한다.
  그래프나 문서 저장소를 쓸 수 없으면 503이다. 등록부나 단일 파일의 벡터 저장소를 쓸 수 없으면 500이다.
- 파일이 원본인 팩은 다음 증분 적재가 파일의 값으로 되돌린다. 변경을 유지하려면 파일도 고친다.
  전량 적재는 파일과 다른 노드를 오류로 세고 바꾼 값을 유지한다.

## 엣지의 속성 변경 (#1179)

`ontology_update_edge(from_id, relation, to_id, set, unset)`와 REST `PATCH /api/edges`는 같은 인자를 받는다.
다음 요청은 저장된 엣지에 방법과 근거를 적고 임시 메모를 지운다.

```json
{
  "from_id": "valve",
  "relation": "raises",
  "to_id": "flow",
  "set": {"method": "experiment", "evidence_ids": ["trial"]},
  "unset": ["draft_note"]
}
```

- 출발 id, 관계, 도착 id가 엣지 하나를 정한다. 공간과 팩은 저장된 행에서 읽는다. 없는 엣지를 만들지 않는다.
- `set`은 이름마다 값을 통째로 추가하거나 바꾼다. `null`도 값이다. `unset`은 나열한 이름을 지운다.
  둘 중 하나는 비어 있지 않아야 한다. 같은 이름을 양쪽에 적을 수 없다.
  `pack_id`, `pack`, 소유자와 작성자 정보, 엣지 키와 유형, 그래프 예약 속성은 두 인자에 적을 수 없다.
- 인과 관계가 아닌 엣지도 고칠 수 있다. 예를 들어 `confidence`나 `evidence_refs`만 채울 수 있다.
  인과 관계의 방법이나 근거가 여전히 빠져 있으면 `warnings`가 알린다.
- 영수증의 `changed`는 실제 바뀐 이름과 이전 값을 담는다. 새 이름의 이전 값은 `null`이다.
  속성이 바뀌면 옛 별명 `pack`도 함께 지우고 이전 값을 `changed`에 담는다. 소유 팩은 `pack_id`가 정한다.
  값이 같거나 지울 이름이 없어서 바뀐 것이 없으면 `unchanged`가 참이고 `changed`는 빈 객체다.
  이때는 저장, 감사, 과금을 생략한다.
- REST는 엣지나 어느 한 끝점이 없거나 읽히지 않으면 404, 읽기만 가능한 팩이면 403을 준다.
  입력이 잘못됐거나 처음부터 끝점이 엣지와 다른 팩에 속하면 422다.
  엣지에 적힌 유형이 끝점과 다르거나 공간을 정할 수 없거나 두 공간과 관계의 조합이 문법에 없어도 422다. `packs audit`으로 확인한다.
  서버가 읽은 뒤 엣지가 바뀌거나 사라지면 409다. 끝점의 팩이 바뀌거나 끝점이 사라져도 409다. 다시 읽고 변경할 내용을 정한다.
- 파일이 원본인 팩은 다음 증분 적재가 파일의 값으로 되돌린다. 변경을 유지하려면 파일도 고친다.

## 주장의 상태 (#1090)

`Claim` 노드의 `status`는 넷이다. 상태가 없으면 `candidate`다. 저장된 주장의 상태는 다음 입구로만 바꾼다. 셋이 같은
메서드(`OntologyBuilder.set_claim_status`)를 부르고, 규칙은 `opencrab/ontology/claim_status.py`에 있다.

- MCP `ontology_set_claim_status(node_id, status)`
- REST `POST /api/claims/status` 본문 `{"node_id": ..., "status": ...}`
- CLI `opencrab claim-status NODE_ID STATUS`

| 지금 | 갈 수 있는 상태 |
|---|---|
| `candidate` | `validated`, `rejected` |
| `validated` | `promoted`, `rejected` |
| `promoted` | `rejected` |
| `rejected` | `candidate` |

- `promoted`로 가려면 `Claim.yaml`의 `relations`가 선언한 근거가 있어야 한다. 지금 선언은 같은 팩의 `evidence`에서 오는
  `supports` 하나 이상이다. 저장된 엣지만 세고 `contradicts`는 세지 않는다.
- 다른 속성과 엣지는 그대로다. 팩은 노드에 저장된 팩이고 인자로 받지 않는다. 감사 기록에 앞뒤 상태가 남는다.
- 응답에는 앞 상태(`previous_status`), 새 상태(`status`)와 저장소마다의 결과(`stores`)가 있다. `partial`이 있으면 새
  상태가 없는 저장소가 있다는 뜻이다(쓸 수 없는 저장소도 센다). 같은 요청을 다시 보내면 그 저장소를 다시 쓴다. 같은 상태의 요청은 근거를 다시
  묻지 않는다.
- 거부하면 아무것도 쓰지 않는다. REST는 틀린 요청 422, 지금 상태나 근거가 허용하지 않는 변경 409, 없거나 읽을 수 없는
  팩의 노드 404, 읽을 수만 있는 팩 403이다. CLI의 종료 코드는 거부 1, `partial` 3이다.
- **새 주장은 `promoted`로 쓸 수 없다.** `ontology_add_node`, `pack_create`, `pack_ingest`, `harness_promotion_apply`,
  `ontology_record_versions`와 그에 해당하는 REST, CLI가 모두 같다. 근거를 같은 묶음에 넣어도 받지 않는다. 쓰고 나서
  근거를 잇고 상태를 바꾼다. 다른 세 상태는 받는다. 이미 저장된 `promoted` 주장을 똑같이 다시 보내면 앞처럼 성공한다.
  판본 기록도 새로 만드는 대상과 개정본만 본다.
- 팩 적재, 포크, 이동은 이 규칙을 보지 않는다. 파일이나 원본의 상태가 그대로 들어간다. **파일로 다시 적재하면 파일의
  상태가 이긴다.** 바꾼 상태를 남기려면 파일에도 적는다. 증분 적재가 그렇다. 지우지 않은 팩 위의 전량 적재는 앞처럼
  내용이 다른 노드를 신원 충돌로 거부한다.
- `ontology_query`의 결과는 `candidate`가 아닌 주장의 `metadata.status`에 상태를 싣는다. 순위는 바뀌지 않는다. 원문만
  맞았어도, 재정렬을 껐어도 같고, 원문이 적은 `status`보다 주장의 상태가 앞선다(#1463). 주장이 다른 팩이나 묻지 않은 공간에
  있거나 노드를 읽지 못했으면 원문의 `status`가 그대로 남는다. 그때는 `ontology_get_node`로 본다.
- 근거 없는 `promoted`는 적재 전 검사와 `packs audit`(`claim_promoted_without_evidence`)이 센다.

## 인과 관계의 방법과 근거 (#1091)

`raises`, `influences`처럼 하나가 다른 하나를 바꾼다는 뜻의 관계에는 엣지 속성 `method`와 `evidence_ids`를 적는다. 관계의 목록과
값의 뜻은 `ontology_manifest`에 관계 이름을 주면 나온다. 빠져도 저장하며, 쓰기의 답에 `warnings`가 온다.

- 처음에는 `ontology_add_edge`로 함께 적는다. 빠뜨렸으면 `ontology_update_edge`로 추가한다.
  `ontology_add_edge`로 같은 엣지에 다른 속성을 보내면 거부된다.
- `ontology_list_edges`는 빠진 엣지에 `basis_missing`(빠진 속성 이름의 목록)을 싣는다. 없으면 빠진 것이 없거나 인과를 뜻하지
  않는 관계다.
- `ontology_lever_simulate`의 항목에는 엣지가 적은 `method`와 `evidence_ids`가 있고, 빠졌으면 `basis_missing`이 있다. 빠진 예측이
  있으면 `note`가 그 수를 알린다. 예측의 값과 순서는 방법과 근거를 보지 않는다.
- `ontology_versions`의 `expand=content_edges`가 내는 엣지 행에도 `basis_missing`이 있다.

규칙은 [`pack-contract-layer.md`](pack-contract-layer.md)의 "인과 관계의 방법과 근거"에 있다.

## 스키마 팩 (#1088)

`schema_pack_install`로 설치한 팩의 노드 유형은 팩이 선언한 공간에서 문법의 유형처럼 쓴다. 설치한 유형이 있을 때만 `ontology_manifest`에
`installed_types`(유형마다 공간, 팩, 필수 속성)가 나온다. `opencrab extract`의 프롬프트는 문법 유형과 설치한 유형에 기본값이 없는 필수 속성을 표시한다. 허용 값이 정해지면 그 값을, 문자열 외의 형이면 형 이름을 함께 적는다. 설치한 유형에는 팩 이름도 붙인다. 도구 설명은 서버가 뜰 때 정해지므로 문법의 유형만 있고, 설치한 유형은 `ontology_manifest`에서 보라고 알린다. 설치와 제거는 떠 있는 다른 프로세스에도 바로 적용된다.

매니페스트의 `type_specs`에는 `space`, `required`, `optional`, `relations`(관계의 요구, #1093)만 적는다. 모르는 키, 문법에 없는 관계나 공간, `types`에 없는 유형이 있으면 아무것도 설치하지 않고 `error`에 이유를 싣는다. 이미 설치한 파일의 틀린 요구는 로그에 경고하고 그 요구만 건너뛴다.

| 결과의 자리 | 뜻 |
|---|---|
| 설치의 `created`, `updated`, `unchanged` | 새로 쓴 유형, 새 내용으로 고친 유형, 그대로인 유형 |
| 설치의 `kept` | 손댔거나 이 팩이 쓰지 않은 파일이라 두었다. 유형마다 `path`와 새 내용과의 `diff`가 있다. 읽거나 쓰지 못한 파일은 `diff` 대신 `reason`이 있고, 다른 유형은 그대로 처리한다. 새 내용을 받으려면 그 파일 하나를 지우고 다시 설치한다 |
| 제거의 `removed`, `kept` | 지운 유형, 두었던 유형과 그 `path`와 `reason`. `force=true`면 손댄 파일도 지운다. 다른 팩의 이름이 적힌 파일은 늘 둔다 |
| 제거의 `error`와 `nodes` | 그 유형으로 저장된 노드가 있어 아무것도 지우지 않았다. `force=true`면 지운다. 남은 노드는 읽을 수 있고 고칠 수 없다 |

## ontology_query 결과의 글과 팩 범위 (#1068)

- 원문이 읽을 수 있는 다른 팩의 노드를 가리키면 결과의 `node_id`는 원문 id다(#1343).
  `ontology_get_node`로 이어 읽을 때는 결과의 `node_id`를 쓴다. `metadata.node_id`에는 원래 참조가 남을 수 있다.
- 노드 결과의 `text`는 본문 속성, 그 뒤에 나머지 속성의 `이름: 값`이다. 근거 노드의 원문은 제목만 맞았어도 맨 앞에 저장된 그대로 나온다(#1149). 색인용 글과 노드 id
  조각은 나오지 않는다.
- 값 전체가 지문(16진수 32자 이상, 앞에 `sha256:` 같은 이름이 있어도 같다)인 속성과, `canonical`에 있는 `document_id`는 `text`에 붙이지
  않는다(#1116). 보일 것이 그것뿐인 노드에서는 붙인다. 값은 `ontology_get_node`에 있다.
- 원문이 보이면 `metadata`는 그 행의 값을 우선한다. 여러 행이 보이면 공통값만 남긴다. `metadata.parts`에는 앞의 다섯 행까지
  `source_id`와 서로 다른 값(글, 수, 참과 거짓, `provenance`)을 글의 차례로 싣는다. 더 있으면 `metadata.more_parts`가 참이다. 문서는 첫 행의 것부터 확인한다.
  재정렬을 끄면 노드가 먼저 맞아도 뒤에서 찾은 첫 원문을 붙인다.
- 원문 조각이 4,000자를 넘으면 원문 낱말 검색이 처음 찾은 조각부터 보인다. 잘리거나 빠진 조각의 증명이 있으면
  `truncation.source_locators`에 위치자를 다섯 개까지 싣는다. 더 있으면 `truncation.more_source_locators`가 참이다.
  각 위치자를 `ontology_get_source_range`의 `source_locator`로 쓴다.
- 노드의 글이 잘렸고 그 노드를 읽을 수 있으면 `truncation.full_text_tool`이 `ontology_get_node`다. 결과의 `node_id`를 넘기면 지금 저장된
  속성을 자르지 않고 준다. 원문이 잘렸고 증명이 있으면 `ontology_get_source_range`와 `source_locator`다. 둘 다 아니면
  `full_text_unavailable`이다.
- `ontology_get_source_range`는 시작이나 끝이 UTF-8 글자 중간에 걸리면 그 위치를 해당 글자의 첫 바이트로 내린다(#1274).
  응답의 `offset_bytes`와 `length_bytes`는 실제로 읽은 구간을 나타낸다. 이어 읽을 때는 `next_offset_bytes`에서 시작한다.
  맞춘 구간이 비면 `invalid_source_range`가 온다. 응답에 추천 구간이 있으면 그 구간으로 다시 요청한다.
- 본문이 글자까지 같은 결과(다른 팩의 것도, #1301, #1303. `statement`나 `description`에 본문이 있는 노드는 모든 속성이 같을 때, #1325)와 한 팩에서 같은 세션의 판(`<id>`, `<id>#text`, `<id>#text-<요약값>`)은 한 결과로 접는다. 나머지는
  `metadata.folded_duplicates`에 있다. `members`는 본문이 같은 결과이고 저마다 `metadata.pack_id`가 있다. 글이 대표의 `text`에 그대로 있는 구성원에는 `text`가 없다(#1323). `versions`는 같은 세션의 다른 판의 `node_id`와
  `score`다(#1152, [ARCHITECTURE 10절](ARCHITECTURE.md#10-질의-결과의-동일-본문-접기-482)). 다른 판의 글은 `ontology_get_node`로 읽는다.
- 본문 없는 세션 기록(LogEntry)이 찾아지면 그 자리에 같은 세션의 본문 노드가 나온다. `node_id`는 본문 노드이고 `score`는 기록의 것이다. 기록은
  `metadata.folded_duplicates.versions`에 있다(#1217, [규칙](ARCHITECTURE.md#본문-없는-세션-기록-1217)).
- 팩을 정하지 않은 질의의 `pack_filter`는 `pack_ids: null`, `pack_count`, `scope: "all_readable"`이다. 목록은
  `content_pack_list`가 준다. `auto_pack`은 팩을 정하지 않은 질의에서 기본으로 켜지고, 찾는 팩을 줄이지 않는다. 첫 결과들이 몰린 팩 하나에서 한 번 더 찾아 모든 팩의 결과와
  번갈아 싣고, 그 팩을 `preferred_pack`과 `selected_packs`에 적는다(#1205, [앞세운 팩](ARCHITECTURE.md)). 질문의 품번이나 함수 이름이 든 첫 결과가 있으면 그것들만 보고 고른다(#1424).
- 글이 어느 원본의 어디에서 왔는지는 결과의 `metadata.provenance`에 있다. `ontology_get_source_range`는 `provenance`로 준다. 팩이
  적지 않았으면 키가 없다(#1092, [출처 필드](pack-contract-layer.md#출처-필드-1092)). 같은 근거의 출처는 제목으로 물어도 본문 문장으로 물어도
  같다(#1149).
- `canonical.document_id`는 읽을 수 있는 노드가 있는 값만 준다. 없으면 `null`이고 `unresolved_fields`에 적는다(#1150).
- `canonical`과 `graph_context.edge`의 `reason`이 `lookup_failed`이면 읽지 못한 것이다. 그 노드는 있을 수 있으므로 다시 묻는다.
  `node_not_found`와 `endpoint_not_found`는 읽을 수 있는 팩에 그 노드가 없다는 뜻이다. 읽을 수 없는 팩의 노드도 이 답이다(#1372).
- 노드에 적힌 날짜와 시각은 `metadata`에 팩이 쓴 이름으로 있고, 그 문서에 적힌 것은 `canonical.document_dates`에 있다. 새 기록이라고 앞에 오지는 않는다(#1295).
- 읽기 도구의 응답에는 소유자의 id가 없다. `ontology_get_node`는 속성을 `properties` 하나로 준다.
- `ontology_get_node`는 노드와 id와 팩이 같은 원문이 저장돼 있으면 `source`를 더한다(#1296). 엣지로 만난 근거의 글은 이렇게 읽는다.
  `source.text`는 앞 4,000자, `total_chars`는 전체 글자 수다. `source_locator`를 `ontology_get_source_range`에 그대로 넘기면 원문을
  읽는다. 글이 잘렸으면 `next_offset_bytes`가 남은 글의 시작이다. 노드의 속성에 같은 글이 있으면 `text`를 되풀이하지 않는다. 원문이 없거나
  온전하지 않으면 `source`가 없고, 원문 저장소를 읽지 못했으면 `warnings`로 알린다. 노드가 없고 원문만 있는 id는 `found: false`와 `source`를 준다(#1312). `found`는 노드가 있는지만 말한다. `stale_source_locator`를 받으면 여기서 새 위치자를 얻는다.

규칙의 전체는 [ARCHITECTURE 11절](ARCHITECTURE.md#11-질의-응답-크기-처리-511)에 있다.

## ontology_query의 시점 좌표 (#842, #810 HS1)

혼합 검색은 판본 저장소(판본 스키마가 설치된 단일 SQLite, 또는 판본을 설치했고 네 저장소가
한 PostgreSQL 스키마인 배치, #882)에서 호출 하나의 좌표로 판본을 고른다. 계약은 `docs/issue-810-versioned-search.md`이고, 동작 요약과 재현 명령은
`docs/ARCHITECTURE.md` 13절이다.

- 새 인자 다섯: `valid_at`, `known_at`(시간 인자), `known_seq`와 `epoch`, `valid_window`(재현
  인자). 문법과 쌍 규칙은 `ontology_versions`의 `as_of`와 같다. 모두 생략하면 지금 시각이다.
- 새 응답 키: 응답의 `as_of`(해석한 좌표), 개정본 결과와 접힌 구성원의 `version` 블록,
  개정본 앵커가 닿은 노드의 `arrivals`. `as_of`는 인자를 주었거나, 범위에 판본이 있거나,
  `next_offset`이 있을 때 생긴다.
- 다음 창은 첫 응답 `as_of`의 `known_seq`, `epoch`, `valid_window`를 `valid_at`, `known_at`
  대신 넣어 부른다. 두 종류를 함께 주면 `conflicting_coordinates`다.
- 판본 저장소가 아니면 응답은 지금과 같고, 시간 인자나 재현 인자는
  `version_read_unavailable`이다. 인자 오류는 검색과 계량 기록 전에 돌려준다.
- 판본 저장소가 아닌데 저장소들이 쓰는 곳에 판본 행이 있으면, 시간 인자가 없어도
  `version_read_unavailable`이다. PostgreSQL은 설치나 벡터 보호가 불완전하거나 네 저장소가 한
  스키마로 묶이지 않은 경우다(#882). SQLite는 설치가 불완전하거나 네 저장소가 한 공유 파일로
  묶이지 않은 경우다(#893).
- REST `/api/query`는 같은 인자 다섯을 요청 본문의 선택 필드로, CLI `query`는 `--valid-at`,
  `--known-at`, `--known-seq`, `--epoch`, `--valid-window`로 받는다(시간 인자는 #868). 세 입구는
  같은 해석 함수를 불러 같은 좌표에서 같은 판본을 고른다. 오류는 같은 이름이다. 단, MCP에서 스키마의
  형이나 최솟값에 어긋난 값(음수 `known_seq` 등)은 `tools/call`이 먼저 문장으로 거부한다(#1148). REST는 400 응답의 `detail`에 싣는다.
  `read_scope_changed`와 `search_failed`는 503이다. 앞의 것은 질의가 도는 동안 읽을 수 있는 팩이 거듭 빠졌다는 뜻이고(#826),
  뒤의 것은 실행한 검색이 모두 실패했다는 뜻이다(#1128). 둘 다 나중에 다시 보내면 된다.
  CLI는 종료 코드 1로 끝난다. `--json-envelope`나 `--json-output`을 주면 오류를 표준 출력
  JSON으로 내고, 주지 않으면 오류 이름과 설명을 한 줄로 낸다. `--known-seq`가 정수가
  아니어도 사용법 오류가 아니라 `invalid_known_seq`다.

## ontology_record_versions와 판본 쓰기 입구 (#848, #808 U2)

판본과 사건을 유효 기간이나 사건 시각과 함께 쓰는 WRITE 도구다. 계약은
`docs/issue-808-write-contract.md`이고, 묶음 형식은 7절, 오류는 14절이다. 네 입구(MCP, REST, CLI,
by-pack 적재기)는 모두 `opencrab.versions.entry`를 거쳐 하나의 쓰기 함수(`record_versions`, W-01)를
부른다. 입구는 묶음 내용을 바꾸지 않고 자기 채널 값만 넘긴다. 그 값은 `record_tx.channel`에 남는다.
판본 스키마가 설치된 단일 SQLite 저장소와 PostgreSQL 저장소(#882)에서만 쓰고, 그 밖의 저장소는
`version_write_unavailable`이다.

- MCP `ontology_record_versions`: 인자는 묶음 객체 하나(`batch`)다. 묶음의 모든 키가 묶음 검증에 닿으므로
  기록 축 키(`recorded_at` 등)도 다른 입구와 같은 오류 이름을 받는다. 응답은 성공 응답 또는 14절 오류
  객체다. 입구 차이가 하나 있다. 묶음 안의 신원 키(`owner_id` 등)는 도구 디스패처가 먼저
  `ForbiddenArgumentError`로 거부한다. 다른 입구에서는 묶음 검증의 `invalid_request`다.
- REST `POST /api/versions`: 본문은 묶음 객체다. bearer 인증이 필요하다. 거부의 `detail`은 14절 오류
  객체다. 상태 코드는 입력 오류 400, 상태 충돌 409(`version_precondition_required`,
  `version_state_conflict`, `pack_write_rejected` 등), 쓰기 불가 503, 예상 밖
  실패 500이다. 팩 없음 404와 공개된 남의 팩 403의 `detail`은 `/api/nodes`와 같은 문장이다. 계량은 확정한
  묶음(`seq`가 있는 응답)만 남긴다. JSON 문법 오류가 있는 본문, 고립 서러게이트가 든 본문, 100단계보다 깊이 중첩한 본문은 묶음 검증
  전에 422로 끝나고 `detail`이 오류 목록이다(#678, `docs/ARCHITECTURE.md` 16절).
- CLI `opencrab versions record --input PATH|- [--dry-run]`: 결과를 JSON 한 줄로 낸다. 거부와 예상 밖
  실패는 종료 코드 1이다. `record`와 `load`는 로컬 사용자가 없거나 비활성이면 `principal_required`를 낸다.
  인증 저장소를 열거나 사용자 조회에 실패하면 `version_write_failed`를 낸다.
- CLI `opencrab versions load --pack PACK --input versions.jsonl [--fill-expected] [--dry-run]`: 팩 빌드가
  낸 판본 입력(샤드 포함)을 적재한다. 한 줄이 한 묶음이고 한 트랜잭션이다. 줄 키는 `build`(필수,
  `{id, built_at}`, `built_at`은 오프셋을 적은 일시), `sources`, `items`다. 모든 줄의 `build`가 같아야
  한다. 팩마다 마지막 적재 빌드를 기록하고 그보다 옛 빌드(같은 시각의 다른 빌드 포함)는
  `version_build_stale`로 거부한다(W-T05b). 기록 대조와 갱신은 각 줄의 쓰기 트랜잭션 안에서 한다.
  모든 줄은 호출이 시작할 때의 팩 세대에만 쓴다. 도중에 팩이 지워지고 다시 만들어지면 그 줄에서
  `pack_write_rejected`로 멈춘다(#1001). 지워지기만 했거나 줄 사이에 남의 팩이 됐으면 `not_found`다.
  첫 거부에서 멈추고 앞 줄의 확정은 남는다. 보고의 `version_ids`는 쓴 판본과 `unchanged` 판본의 id
  전부이고, 외부 오케스트레이터가 `incremental_finalize(version_input=...)`에 넘긴다.
  `--fill-expected`는 원자료를 권위로 삼는 전량 재적재용이다. `expected`가 없는 `record` 항목만 채우고
  철회 상태와 `retract` 항목은 채우지 않는다. `--dry-run`과 함께 쓰면 보충한 기대 상태로 예상 결과를 다시 판정한다.
  `LOCAL_DATA_DIR`가 없거나 디렉터리가 아니면 저장소를 열기 전에 `version_write_unavailable`로 거부한다.
  적재 기록 표(`version_loader_builds`)는 판본 스키마
  판정의 기대 목록 밖이다. 이 표가 없는 설치 파일에서는 적재기만 쓰기 불가이고
  [판본 쓰기 켜기](migrations.md#11-판본-쓰기-켜기) 절차의 `opencrab versions install --apply`가 표를 더한다.
- 예상 밖 실패는 응답과 기록에 예외 원문을 싣지 않는다. 응답은 `version_write_failed`와 형 이름이다.
  적재기는 실행마다 식별자를 두고 시작, 줄 확정, 멈춤, 실패, 완료를 고정 단계와 집계로 기록한다
  (`docs/observability-rules.md`).

## 변경 통지에 관한 상태

도구 목록은 프로세스를 시작할 때 정해지고 실행 중에 바뀌지 않는다. 그래서 목록이 바뀌었다는
통지(`listChanged`, `subscriptions/listen`)를 만들지 않는다(#255). modern 응답은 `listChanged`를
싣지 않고 legacy `initialize` 응답은 `false`로 싣는다. 서버를 새로 배포한 뒤 목록이 바뀌었는지는
클라이언트가 `tools/list`를 ttlMs에 따라 다시 읽거나 `catalog_version`을 비교해 안다.

## 재현 명령

```bash
# 카탈로그·검색 계약 전체
.venv/bin/pytest tests/test_tool_catalog_search.py tests/test_tool_details_531.py -q

# 골든 도구 목록(이름·순서·tier)
.venv/bin/pytest tests/test_tool_registry_contract.py -q

# 판본 읽기(ontology_versions). PostgreSQL 등가와 계획 시험은 OPENCRAB_PG_TEST_URL이 있을 때 돈다
.venv/bin/pytest tests/test_versions_judge.py tests/test_versions_read.py tests/test_versions_read_pages.py \
  tests/test_versions_read_args.py tests/test_versions_read_judge_sql.py tests/test_versions_read_pg.py \
  tests/test_versions_read_plan.py -q

# 판본 쓰기 입구(ontology_record_versions, REST, CLI, 적재기). 공통 사례는 입구마다 다시 돈다
.venv/bin/pytest tests/test_versions_write.py tests/test_versions_integration.py \
  tests/test_versions_entries.py tests/test_versions_load.py -q

# 혼합 검색의 시점 판본(ontology_query, REST, CLI)
.venv/bin/pytest tests/test_versioned_search_legs.py tests/test_versioned_search_response.py \
  tests/test_versioned_search_window.py tests/test_versioned_search_graph.py \
  tests/test_versioned_search_compat.py -q

# PostgreSQL 판본 검색, 쓰기와 fork. OPENCRAB_PG_TEST_URL이 있을 때 돈다
.venv/bin/pytest tests/test_versioned_search_pg.py tests/test_versions_write_pg.py \
  tests/test_versions_fork_pg.py -q
```
