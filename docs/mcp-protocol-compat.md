# MCP 프로토콜 호환성 — 2026-07-28 dual-era 경계 (#136)

LocalCrab MCP 서버가 어떤 프로토콜 세대를 어떻게 서빙하는지, 기존 클라이언트가 무엇을 기대할 수 있는지를 기록한다. 정본 스펙: <https://modelcontextprotocol.io/specification/2026-07-28>.

## 세대(era) 모델

| 세대 | 정의 | 판정 규칙 (요청 단위) |
|---|---|---|
| **modern** | 2026-07-28 이후. 요청마다 `params._meta` 에 버전·capability 를 싣는 stateless 계약 | `method == "server/discover"` 이거나, `params._meta` 가 present 이고 **비-dict**(malformed 표식이므로 modern 으로 보내 거부)이거나, `params._meta`(dict)에 `io.modelcontextprotocol/protocolVersion` 키가 있음 |
| **legacy** | 2025-11-25 이하. `initialize` handshake 로 세션 의미를 협상 | 위에 해당하지 않는 모든 요청 |

era 의 단일 출처는 **요청 바디**다. HTTP 헤더는 era 판정에 쓰지 않는다 — 2025-06-18 legacy 클라이언트도 `MCP-Protocol-Version` 헤더를 보내기 때문이다. 예외 하나: modern 버전 값(`2026-07-28`)의 헤더가 legacy 바디에 붙으면 스펙 위반 조합으로 400(-32020)에 거부된다.

지원 버전 집합(빌드 내장): modern `2026-07-28`, legacy `2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05`. 현재 값의 기계 확인: `server/discover` 호출(supportedVersions 는 modern 만 나열 — `_meta` 에 legacy 버전을 싣는 것 자체가 모순이므로), 또는 아래 재현 명령.

## modern 경로 계약

- `server/discover`: resultType/supportedVersions/capabilities/instructions/ttlMs/`cacheScope: "public"` + `_meta.serverInfo`.
- `tools/list`: resultType, ttlMs, **`cacheScope: "private"`** (#150 — 목록이 principal 별로 달라 공유 캐시 금지), 결정적 순서(레지스트리 `order=` 고정), 단일 페이지(`nextCursor` 없음, 임의 cursor 제시는 -32602).
- `tools/call`: resultType, `isError` (도구가 예외를 던진 경우와 예외 없이 최상위 `{"error": ...}` 를 반환한 경우, 또는 `pack_ingest`가 `status: "partial"`을 반환한 경우 true). `ontology_add_node`와 `ontology_add_edge`는 그래프 저장소가 쓰기를 확인하지 않으면(`stores.graph`가 `ok`나 `ok (...)`가 아니면) 영수증에 고정 문구의 최상위 `error`를 더해 돌려준다(#925). 그래서 이 규칙으로 실패가 된다. 영수증의 다른 필드는 그대로다. 필수 저장소는 그래프 하나다. 선택 저장소(docs, vector)만 실패하고 그래프에 남은 쓰기는 성공이며 `stores`가 그 상태를 알린다. 단일 SQLite 파일과 PostgreSQL 작업 단위에서는 노드의 docs, vector 실패가 그래프 쓰기까지 되돌리므로 실패다. 팩이 삭제 대기이거나 새 세대로 바뀌어 거부한 쓰기의 영수증에는 `refused: "pack_changed"`가 더 있다(#952). `pack_id`를 생략했고 기본 팩이 삭제 대기이면 쓰기를 시작하기 전에 거부하므로 영수증이 없다. 그때는 `error`에 예외 형 이름 `PackStateChangedError`가 있다. `pack_publish`가 같은 이유로 거부되면 그 오류에도 `refused: "pack_changed"`가 있다(#1009). `ontology_add_edge`는 같은 엣지가 다른 속성으로 이미 있으면 영수증 없이 `error: "edge identity conflict: (<출발 id>, <관계>, <도착 id>)"`를 돌려준다(#993). 저장된 엣지는 그대로다. 재현: `pytest tests/test_issue925_graph_write_is_error.py tests/test_issue948_rest_source_write_status.py tests/test_issue1011_mcp_write_results.py`. `pack_create`는 요청한 노드, 엣지, 원문 중 저장되지 않은 것이 있으면 최상위 `error`와 `registry_status: "ready"`를 더해 돌려주므로 두 세대 모두 실패가 된다(#928). 자세한 규칙은 아래 "pack_create의 일부 저장과 끊긴 생성"에 있다. `harness_promotion_apply`는 `dry_run`이 아닌 적용에서 저장되지 않은 노드나 엣지가 하나라도 있으면 최상위 `error`를 더해 돌려주므로 실패가 된다(#613). 자세한 규칙은 아래 "harness_promotion_apply의 일부 저장"에 있다. 인자의 객체와 목록이 100단계보다 깊으면 도구를 부르지 않고 `error: "tool '<이름>': arguments must not be nested deeper than 100 levels"`를 돌려준다(#1010). JSON 해석기가 읽지 못할 만큼 깊은 요청은 -32700이고 stdio 서버는 다음 줄을 계속 읽는다. 미지 도구는 **-32602** (legacy 는 종전대로 -32601).
- `ping`·`initialize` 는 modern 에서 제거된 메서드 → -32601.
- 오류: 미지원 버전 → **-32022** + `data.supported/requested`, `_meta` 필수 필드 누락·malformed → -32602.
- 모든 modern result 에 `_meta.io.modelcontextprotocol/serverInfo` 를 싣는다(오류 응답에는 싣지 않음).

### Streamable HTTP 전송 (modern 단일 요청)

- 표준 헤더 필수: `MCP-Protocol-Version`(바디 `_meta` 값과 일치), `Mcp-Method`(바디 method 와 일치), `tools/call` 은 `Mcp-Name`(바디 `params.name` 과 일치, `=?base64?…?=` sentinel 디코딩 지원). 위반 → 400 + **-32020**. **헤더 검증이 바디 검증보다 먼저다**: `_meta` 없는 `server/discover` 는 HTTP 에서 -32020, stdio(헤더 계층 없음)에서 -32602.
- 상태 매핑: 미지 메서드 -32601 → **404**, 검증 계열(-32700/-32600/-32602/-32020/-32021/-32022) → **400**, 그 외(-32603 포함)는 종전대로 200 (스펙 무규정 — 최소 이탈). **legacy 비활성(modern-only) 구성에서는 이 매핑이 모든 단일 요청에 적용된다(#250)**: legacy 형상 요청의 거부도 400 이고, 오류 봉투는 이 status 정합 수정 전후로 불변이다(같은 구성에서 HTTP status 만 바뀐다). 같은 구성에서 배열 바디(빈 배열 포함)는 400 + -32600 단일 오류 객체로, legacy 형상 알림은 400 빈 바디로 거부된다. 객체도 배열도 아닌 바디는 모든 구성에서 400 + -32600이다(#1051. 전에는 legacy를 켠 구성이 500을 냈다).
- JSON-RPC **배치 배열은 legacy 전용 LocalCrab 확장**이다 (2026-07-28 은 POST 당 요청 1건). modern 표식(원소의 modern `_meta`·`server/discover`·비-dict `_meta`, 또는 modern 버전 헤더)이 있는 배열은 400 + -32600. 받아들인 배열 안에 객체가 아닌 원소가 있으면 그 원소에만 `id`가 `null`인 -32600을 넣고 나머지는 처리한다(#1051).
- `GET /mcp`·`DELETE /mcp` → **405** (`Allow: POST`). 2026-07-28 규정이며 legacy Streamable HTTP 도 세션 미발급 서버의 405 를 허용한다. (변경 전 DELETE 는 200 ack 였다.)
- **Origin 검증**(모든 `/mcp` 요청, 라우팅·인증보다 앞): Origin 헤더 부재 → 통과(비브라우저 클라이언트). loopback(`localhost`/`127.0.0.1`/`[::1]`, 임의 포트) → 통과. `MCP_ALLOWED_ORIGINS` 정확 일치 → 통과. 그 외 → **403**(no-store). DNS rebinding 방어의 스펙 MUST.

두 세대 모두 서버가 도구 워커의 스레드를 시작하지 못하면 503과 `Retry-After`를 받는다. 서버는 그 요청을 실행하지 않으므로 배치도 통째로 다시 보낼 수 있다(#1452).

### stdio 전송

한 줄이 요청 하나다. 객체가 아닌 JSON 값은 배열까지 모두 `id`가 `null`인 -32600으로 답하고 다음 줄을 읽는다(#1051). stdio는 배치를 받지 않는다. 읽지 못한 줄은 -32700이다. 재현: `pytest tests/test_issue1051_stdio_non_object_lines.py`.

## 사용자가 정해지기 전에 답하는 요청 (#169)

서버는 아래 표의 메서드에만 사용자 없이 결과를 준다. 결과에 담을 수 있는 것은 서버의 이름과 판, 지원하는 규약의 판, 고정된 설명 글이다. 등록된 도구의 목록, 팩, 사용자 정보는 담지 않고 저장소도 열지 않는다. HTTP의 `/mcp`는 토큰을 먼저 확인하므로 이 규칙은 처리기 자체의 두 번째 경계다.

| 메서드 | 결과에 담는 것 | 사용자 없이 답해도 되는 까닭 |
|---|---|---|
| `initialize` | 고른 규약의 판, 도구 기능이 있다는 표시, 서버의 이름과 판, 설명 글 | 클라이언트가 규약을 정하는 첫 요청이다. 답은 설정과 상수뿐이다 |
| `ping` | `status`와 서버의 이름 | 연결 확인이다 |
| `notifications/`로 시작하는 이름에 `id`를 붙인 legacy 요청 | `null` | 규약에 없는 형태다. 받았다는 것만 알린다. modern은 답하지 않는다 |
| `server/discover` | 지원하는 modern 판, 도구 기능이 있다는 표시, 설명 글, 캐시 힌트, 서버의 이름과 판 | `initialize`와 같은 정보의 modern 형태다. 모든 호출자에게 같다 |

- 설명 글은 `opencrab/mcp/server.py`의 상수 `INSTRUCTIONS`다. 사용법에 도구 이름 둘을 적지만, 등록된 목록이나 호출자에 따라 달라지지 않는다.
- 결과가 아닌 답은 둘이다. 형상이 틀린 요청과 모르는 메서드에는 요청이 보낸 값과 지원하는 판만 담은 JSON-RPC 오류로 답한다. 알림(`id`가 없는 요청)에는 답하지 않는다.
- `tools/list`와 `tools/call`은 사용자가 있어야 한다. 없으면 있는 도구와 없는 도구에 같은 -32603으로 답한다.
- 새 메서드나 이름의 접두사를 더하거나 설명 글에 도구 이름을 더하면 시험이 실패한다. 사용자 없이 답해야 하는 메서드면 이 표에 까닭과 함께 적고, 아니면 시험의 `_NEEDS_USER`에 넣는다.

재현: `pytest tests/test_issue169_answers_without_a_user.py`.

## legacy 경로 계약 (호환 계층)

`initialize`/`notifications/initialized` handshake, `ping`, modern 표식이 없는 `tools/list`, `tools/call`, JSON-RPC 배치 전부 종전 그대로 동작한다. 응답 봉투도 바이트 호환이다(modern 필드를 섞지 않는다). 예외는 `tools/call`의 실패 결과다. 도구가 예외를 던지거나 최상위 `{"error": ...}`를 반환하면, 또는 `pack_ingest`가 최상위 `status: "partial"`을 반환하면 legacy 결과에도 `isError: true`를 더한다(#694, partial은 #446). 일부만 저장한 `pack_create`(#928)와 `harness_promotion_apply`(#613)는 최상위 `error`를 싣는다. 판정은 modern과 같은 함수 하나(`opencrab/mcp/server.py`의 `_tool_result_is_error`)가 한다. 서버는 도구가 돌려준 content를 그대로 두고 이 필드 하나만 더한다. 성공 결과에는 `isError` 키를 넣지 않는다. 활성 legacy 네 버전(2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25)의 공식 스키마는 모두 `CallToolResult`에 선택 필드 `isError`를 두고, 키가 없으면 false로 읽는다. 재현: `pytest tests/test_issue694_tools_call_is_error.py`. partial 결과의 `retryable`과 `reject_codes` 규칙은 아래 "pack_ingest partial 결과의 retryable 표"가 정한다. #136 의 변경은 정확히 하나였다: **initialize 가 미지 버전을 무검증 echo 하지 않는다.** 지원 legacy 버전은 그대로 echo, 버전 부재는 종전 fallback `2024-11-05`, 미지 및 modern 전용 버전은 서버가 서빙하는 최신 legacy(`2025-11-25`)를 제시하고 클라이언트가 진행 여부를 판단한다(legacy 협상 규칙).

**`tools/call` 형상 검증(#251)**: legacy 도 modern 과 **같은** 공유 검증기(`validate_tools_call_params`)를 dispatch 이전에 통과한다 — 비문자열 `name`, truthy 비객체 `arguments`, 비객체 `params` 는 -32602 다. 전에는 이 형상들이 dispatch 안에서 터져 내부 TypeError 가 JSON-RPC **성공 봉투**에 실려 나가거나(-32601 로 갈리거나) -32603 이 됐다. 도구를 실행시키던 입력은 하나도 바뀌지 않았다. 남은 era 차이는 정확히 하나: legacy 는 present + **falsy** 비객체 `arguments`(`null`/`[]`/`0`/`0.0`/`false`/`""`)를 종전대로 `{}` 로 정규화해 **도구를 실행한다**(modern 은 -32602). 그 형상은 오늘 성공하는 호출이므로 legacy 경로와 함께 유지한다(`docs/mcp-legacy-transition.md` §3).

## tools/call 인자 검증 (#627, #1148)

두 세대 모두 `dispatch_tool`이 도구 함수를 부르기 전에 인자의 이름과 값을 그 도구의 `inputSchema`와 대조한다. 이 대조는 권한 확인과 `tenant_id`/`subject_id` 거부 뒤, write.lock 획득 앞에서 한다. `properties`에 없는 이름이나 `required`에 있는데 빠진 이름이 있거나, 값이 아래 규칙에 어긋나면 도구 함수를 부르지 않는다.

`id`가 있는 요청의 응답은 거부된 이름과 어긴 규칙을 담은 최상위 `{"error": ...}` 도구 결과다. 스키마 밖 이름이 있으면 그 도구가 받는 이름도 함께 담는다. JSON-RPC 오류가 아니며, 두 세대 모두 위 규칙대로 `isError`가 true다. 거부 기록은 WARNING 수준이고 호출자가 보낸 키 이름과 값을 싣지 않으며 ERROR와 Traceback을 남기지 않는다.

값은 최상위 인자와 목록 원소의 `type`, `enum`, `minimum`, `maximum`을 대조한다. 객체 안은 대조하지 않는다.

- 글자 자리의 수, 참거짓 자리의 0과 1, 목록 자리의 글자를 바꿔 주지 않는다. 참거짓은 정수나 수가 아니다. 5.0은 정수이고 도구는 5로 받는다.
- 선택 인자의 `null`은 모든 도구에서 생략과 같다(#1177). 도구에 넘기기 전에 빼므로 그 인자의 기본값이 쓰인다. 필수 인자의 `null`은 오류다.
- `enum`이 있는 선택 인자의 빈 글자는 도구에 그대로 넘긴다. `ontology_list_nodes`의 빈 `space`는 거르지 않는다는 뜻이고 `ontology_impact`의 빈 `change_type`은 기본값이다. 그 밖의 도구는 빈 글자를 오류로 답한다.
- 공간, `change_type`, 레버의 `direction`과 `tool_search`의 `access`에 적힌 허용 값은 코드의 표에서 만든다.

도구 본문이 던진 예외는 종전대로 ERROR와 Traceback으로 기록한다. 대조의 전제인 스키마와 함수 시그니처의 일치는 레지스트리 계약 시험이 고정한다.

재현: `pytest tests/test_issue627_tool_argument_validation.py tests/test_issue1148_argument_values.py tests/test_tool_registry_contract.py::TestInputSchemaMatchesHandlerSignature`.

## harness_promotion_apply의 일부 저장 (#613)

- `summary.nodes_written`과 `edges_written`은 그래프가 확인한 쓰기만 센다. 과금은 같은 노드 수를 쓰고, 같은 기록의 `metadata.edge_count`에 엣지 수를 남긴다. 엣지만 저장된 승격은 `count`가 0인 기록이 된다(#115).
- 저장이 확인되지 않은 항목은 모두 `errors`에 있다. 그래프가 커밋한 뒤 예외를 낸 쓰기도 여기에 들며, 같은 내용으로 다시 적용해도 된다. 노드는 `node_id`로, 엣지는 `edge`(`<from>-[<relation>]-><to>`)로 가리킨다. `index`는 `package.nodes`나 `package.edges` 안의 위치(0부터)다. 같은 식별자가 두 번 든 패키지에서 어느 항목이 실패했는지 가린다. 그래프가 확인하지 않은 쓰기는 고정 문구의 `error`와 그 쓰기의 `stores`를 싣는다. 이유는 `stores.graph`에 있다. 문법, 속성 스키마나 신원 충돌로 거부된 항목은 `error`가 그 이유를 적는다. 속성 스키마 거부는 첫 속성의 이름과 규칙만 적는다. 어느 거부에도 속성 값은 적지 않는다.
- `node_receipts`와 `edge_receipts`는 쓰기 호출의 기록이다. 그래프가 확인하지 않은 쓰기의 영수증도 남는다. 저장 여부는 목록 길이가 아니라 `summary`와 `errors`로 판단한다.
- 선택 저장소(docs, vector)만 실패한 쓰기는 저장된 것으로 세고 `stores`가 그 상태를 알린다(#925와 같다).
- 실패한 항목만 고쳐 그 항목만 든 패키지로 다시 적용한다.
- `dry_run`은 쓰지 않는다. 무효한 항목이 있어도 검사 결과인 `errors`로만 알리고 최상위 `error`는 없다. 모양이 틀린 항목에는 실제 쓰기처럼 `index`가 있고, 문법에 어긋난 항목에는 없다.
- 항목의 `properties: null`은 생략과 같다. `properties`가 객체가 아니거나 필수 키가 없는 항목은 그 항목만 거부한다(#1464). `nodes`나 `edges`가 배열이 아니거나 묶음의 필수 키가 없으면 묶음 전체를 거부한다.

`crabharness promotion-apply`도 같은 규칙으로 `summary`와 `errors`를 낸다. 엣지는 `<from> -[<relation>]-> <to>`로 적고, 로컬 명령이므로 거부 이유는 예외 문장 그대로다. `errors`가 비어 있지 않으면 종료 코드 1로 끝난다. `--dry-run`도 엣지의 문법을 검사한다(#612).

재현: `pytest tests/test_issue613_promotion_failures.py`.

## pack_create의 일부 저장과 끊긴 생성 (#928, #939)

**일부 저장.** 초기 적재에서 노드, 엣지, 원문 중 하나라도 저장되지 않으면 `status`가 `partial`이고 최상위 `error`가 있다. 종전 필드(`pack_id`, `node_errors`, `edge_errors`, `anchor_errors`, `stores`)는 그대로다. 팩은 `ready`이므로 `pack_create`를 다시 부르지 않는다. 실패한 항목만 고쳐 `pack_ingest`로 보낸다. 앵커의 선택 저장소만 실패한 결과(`anchor_errors`만 있는 `partial`)에는 `error`가 없고 성공으로 나간다(legacy는 `isError` 키가 없고 modern은 false다). 요청한 내용이 모두 저장됐기 때문이다(#584).

**끊긴 생성.** 팩은 내용 적재가 끝난 뒤에 `ready`가 된다. 그 전에 프로세스가 끝나면 팩은 등록부에 `creating`으로 남고 어떤 읽기에도 나오지 않는다. 응답을 받지 못한 클라이언트는 첫 호출이 더 돌 수 없을 때까지 기다린 뒤 `content_pack_list`를 부른다. 적재 중인 팩도 목록에 없기 때문이다. 첫 호출이 도는 동안 `pack_create`를 다시 보내면, 그 요청은 첫 호출이 끝난 뒤 실행되어 다른 id의 새 팩을 만든다. 그 팩의 노드는 첫 팩의 노드와 식별 충돌이 나고 응답은 실패다. 이때는 첫 팩을 쓰고 새 팩을 지운다. 팩이 목록에 있으면 적재가 끝난 것이다. 이때 저장되지 않은 항목이 있었는지는 `ontology_list_nodes`와 `ontology_list_edges`로 확인하고, 빠진 것만 `pack_ingest`로 보낸다. 없으면 같은 요청을 다시 보낸다. 서버는 아래를 모두 만족하는 팩을 이어서 끝내고 응답에 `resumed: true`를 더한다.

- 등록부가 SQLite다(단일 파일, 다섯 파일). PostgreSQL에서는 끊긴 팩을 잇지 않는다. 운영자가 그 팩을 지운 뒤에 `pack_create`로 다시 보낸다. 지우기 전에 보내면 앞 팩에 저장된 노드와 식별 충돌이 난다. 생성이 오류 응답으로 멈추면 그 응답이 이 순서를 알린다.
- 호출자가 소유한 `creating` 팩이고 `pack_fork`가 만든 것이 아니다.
- `pack_create`이면 제목과 설명이 같고, `pack_id`가 요청한 값이거나 그 값에 충돌 접미사가 붙은 것이다. `pack_ingest(create_if_missing=true)`이면 `pack_id`가 같다. 제목과 설명은 기존 팩의 값을 유지한다. 이전 판에서 조합형 한글 제목으로 만들다 끊긴 팩은 원래 제목과, 당시의 `pack_id`에서 충돌 접미사를 뺀 값을 함께 보낸다.
- 이미 저장된 노드와 엣지의 id가 모두 새 요청에 있고, 저장된 원문은 새 요청의 원문과 내용이 같다. 하나라도 어긋나면 다른 생성으로 본다.
- 그 팩의 삭제가 시작되지 않았다.

조건을 만족하지 않으면 `pack_create`는 다른 id로 새 팩을 만들고, `pack_ingest`는 팩이 없을 때와 같은 응답을 준다. 확인하지 못한 경우도 같다. 이어 가는 요청은 내용을 처음부터 다시 쓰므로 과금 이벤트(`on_ingest`)가 한 번 더 기록될 수 있다. 지우는 방법과 운영 제약은 `docs/pack-contract-layer.md`의 "끊긴 팩 생성" 절에 있다.

**앵커를 쓰지 못한 생성.** 내용을 쓰기 전에 실패한다. 응답은 `error`, `pack_id`, `registry_status`만 싣고 `status`는 없다. 등록부는 `partial`로 남고, 이 팩은 읽히지도 이어지지도 않는다. 저장된 내용이 없으므로 `pack_create`로 다시 보내면 다른 id의 새 팩이 된다. 단일 SQLite 파일은 노드 하나의 모든 저장소 쓰기를 한 트랜잭션으로 묶는다. 그래서 앵커를 쓸 때 문서 저장소가 실패한 경우도 여기에 해당하고, `anchor_errors`만 있는 결과는 나오지 않는다.

**등록하지 못한 생성.** 서버는 id를 예약하기 전에 그 id의 내용이 남아 있는지 모든 저장소에서 확인한다(#920). 저장소를 읽지 못하면 등록부에 행을 만들지 않고 `pack registration failed (<형 이름>)`만 담은 오류로 끝난다. 같은 요청을 그대로 다시 보내면 된다.

재현: `pytest tests/test_issue939_pack_create_incomplete.py tests/test_issue920_leftover_pack_id.py`.

## 쓰는 동안 바뀐 팩 (#331)

쓰기 도구는 임베딩을 끝낸 뒤 `write.lock`을 잡는다. 임베딩하는 동안 대상 팩을 지우고 같은 id로 다시 만들었으면 요청 전체를 거부하고 아무것도 쓰지 않는다. 응답은 최상위 `error: "pack_write_rejected"`이고 두 세대 모두 실패다. partial 결과가 아니므로 `refused`는 없다. 지워지기만 했으면 `pack not found; use pack_create first`다. `pack_ingest(create_if_missing=true)`와 끊긴 생성을 잇는 요청은 이때도 `pack_write_rejected`다. 팩을 다시 읽고 필요하면 요청을 다시 보낸다. 단일 SQLite 파일과 판본을 설치한 PostgreSQL의 판본 쓰기에만 있다. 재현: `pytest tests/test_embed_outside_write_lock.py tests/test_embed_outside_write_lock_packs.py -k "recreated or deleted"`.

## pack_ingest의 text_ingested와 refused

`text_ingested`는 본문이 저장됐음을 저장소 상태가 확인했을 때만 true다(#1011). 그래프 노드, 노드 문서, 원문 문서와 벡터는 본문을 담으므로 그 `ok` 하나면 충분하다. 거부된 본문, 저장 전에 실패한 본문, 되돌린 본문은 false다. 1.4.0까지는 저장을 시도하기만 해도 true였다.

- partial 결과에서도 true일 수 있다. 본문은 저장됐고 다른 저장소나 다른 항목이 실패한 경우다. 전부 저장됐는지는 `status`로 판단한다.
- 그래프가 커밋한 뒤 예외를 내면 나머지 저장소의 확인으로 true가 된다. 나머지가 모두 실패했거나 그래프를 다시 읽지 못했으면 확인한 상태가 없으므로, 그래프에 본문이 남았어도 false다. 다시 보내면 같은 노드로 확인된다.

`refused`는 partial 결과에만 있고, 쓰기를 거부한 이유가 영수증에 있을 때 그 값을 그대로 싣는다(#952). 값은 `pack_changed`(팩이 삭제 대기이거나 새 세대로 바뀜)와 `graph_unavailable`(그래프가 모든 쓰기를 거부함. `text_as_node` false인 본문에서만 나온다)이다. 한 요청에 이유가 여럿이면 노드, 엣지, 본문 순서에서 처음 만난 값이다. `refused`는 `retryable`을 바꾸지 않는다. 삭제 대기는 입력을 고치지 않아도 끝나므로 재시도 대상이다. `pack_create` 응답에는 이 필드가 없다.

재현: `pytest tests/test_issue1011_mcp_write_results.py`.

## pack_ingest partial 결과의 retryable 표

`pack_ingest`의 partial 결과는 content에 `retryable`(불리언)을 싣는다. `isError`는 이 규칙과 무관하게 모든 partial에서 true다. 이 표가 `retryable`과 `reject_codes`를 정하는 유일한 문서이며, 다른 문서와 코드 주석은 이 표를 가리킨다.

규칙: 모든 오류가 아래 "최종" 행에 속하고 저장 실패가 없으면 `retryable`은 false다. 하나라도 "재시도" 행의 오류가 있으면 true다. `retryable`이 false일 때만 `reject_codes`가 있고, 최종 행의 코드를 정렬해 중복 없이 담는다. `ok` 결과에는 두 필드가 없다. `pack_create` 응답에도 두 필드가 없다.

`create_if_missing=true`로 팩을 만든 `pack_ingest` 호출도 같은 적재 경로를 거치므로 이 표를 그대로 따른다(#584). 그 호출이 싣는 `anchor_errors`는 앵커의 선택 저장소 실패를 알릴 뿐이며 `status`, `retryable`, `reject_codes`를 바꾸지 않는다.

U+0000은 그 항목의 임베딩과 쓰기 전에 거부한다. 다른 항목은 저장한다. 원문만 거부하면 `partial`과 `retryable: false`로 답한다. 새 팩의 등록과 앵커도 남는다.

| 경로 | 오류 | 분류 | 코드 |
|---|---|---|---|
| 노드 루프, 엣지 루프, 텍스트(두 분기) | 저장소를 읽지 않는 모양 검사가 거부했거나 그래프가 스스로 쓰는 속성 이름을 적음(아래 "항목의 모양") | 최종 | `invalid_item` |
| 노드와 엣지, 텍스트를 노드로 쓰는 경로 | 받을 저장소 중 하나라도 PostgreSQL이고 `properties`, `text`, `metadata`(제목 포함)에 U+0000이 있다. 노드와 원문은 그래프, 문서, 벡터를 보고 엣지는 그래프만 본다. 오류가 인자를 알린다 | 최종 | `invalid_item` |
| 노드 루프 | 노드 id가 판본 예약 접두사(`vrev:`, `evt:`, `ver:`)를 씀(#808 W-07) | 최종 | `reserved_id` |
| 노드 루프 | 소유권 probe가 타 팩 귀속을 확인 | 최종 | `foreign_pack_identity` |
| 노드 루프 | 그래프가 노드 식별 충돌로 거부. 이 팩의 노드면 `ontology_add_node`와 같은 문장이 다른 속성의 이름을 알린다(#1170) | 최종 | `node_identity_conflict` |
| 노드 루프 | 문법 거부(노드 유형 확인, 또는 속성 검증: 필수 속성, null 허용, enum, 타입, 또는 `promoted`인 새 `Claim`(#1090)) | 최종 | `grammar_rejected` |
| 노드 루프 | `promoted`인 `Claim`이 이 팩에 있는지 읽지 못함(#1184) | 재시도 | |
| 노드 루프 | probe 확인 불능, 저장 실패, 문법 검증을 실행하지 못한 예외, 그 밖의 예외 | 재시도 | |
| 엣지 루프 | 출발 id가 판본 예약 접두사를 씀. 도착 쪽 예약 id는 막지 않는다 | 최종 | `reserved_id` |
| 엣지 루프 | 소유권 probe가 같은 엣지의 타 팩 귀속을 확인 | 최종 | `foreign_pack_identity` |
| 엣지 루프 | 문법 거부(관계 확인, 적은 공간이 끝점 노드의 실제 공간과 다름, 또는 유형 스키마가 `reject`로 선언한 최대 개수를 넘음(#1093)) | 최종 | `grammar_rejected` |
| 엣지 루프 | 끝점 노드가 타 팩의 것(#1158). `ontology_add_edge`와 같은 문장이 온다 | 최종 | `foreign_pack_identity` |
| 엣지 루프 | 같은 엣지가 다른 속성으로 이미 있음. 두 끝점 뒤에 `ontology_add_edge`와 같은 문장이 온다 | 최종 | `edge_identity_conflict` |
| 엣지 루프 | 끝점 노드가 없고, 같은 요청에 있는 그 노드가 모양이나 문법 때문에 최종 거부됨. 코드는 그 노드의 것이다 | 최종 | `invalid_item` |
| 엣지 루프 | 그 밖에 끝점 노드가 없음. 노드가 뒤에 생길 수 있다. `no match (missing node: <공간>/<id>)`가 없는 노드를 모두 알린다 | 재시도 | |
| 엣지 루프 | probe나 끝점의 소유를 확인하지 못함, 저장 실패, 그 밖의 예외 | 재시도 | |
| 텍스트(두 분기) | `source_id`가 판본 예약 접두사를 씀. 본문을 쓰지 않는다 | 최종 | `reserved_id` |
| 텍스트(`text_as_node` true) | 소유권 probe가 타 팩 귀속을 확인 | 최종 | `foreign_pack_identity` |
| 텍스트 | 노드 식별 충돌이고 대상이 같은 팩의 evidence LogEntry나 TextUnit이 아님이 확정, 또는 첫 파생 id(`#text`)를 만들 수 없음 | 최종 | `node_identity_conflict` |
| 텍스트(직접, 파생, legacy) | 문법 거부 | 최종 | `grammar_rejected` |
| 텍스트 | 노드 식별 충돌이고 대상 노드를 읽을 수 없음 | 재시도 | |
| 텍스트 | 소유권 probe 확인 불능, 저장 실패, 그 밖의 예외 | 재시도 | |
| 파생 TextUnit | 파생 id의 소유권 probe가 타 팩 귀속을 확인, 또는 마지막으로 시도한 파생 id가 식별 충돌. `#text`가 소유권 probe를 통과한 다른 노드나 다른 본문을 담고 있으면 마지막 파생 id는 본문 digest id다. 단, digest id가 id 길이 예산을 넘으면 digest id는 시도하지 않고 `#text` 충돌을 이 코드로 보고한다(아래 "이어진 세션의 본문" 절) | 최종 | `derived_id_conflict` |
| 파생 TextUnit | probe 확인 불능, 저장 실패, 그 밖의 예외 | 재시도 | |
| legacy 텍스트(`text_as_node` false) | 소스 probe나 노드 쓰기가 타 팩 귀속을 확인 | 최종 | `foreign_pack_identity` |
| legacy 텍스트 | 입력 검사에서 `metadata`를 거부한다. 그래프, 문서, 벡터 중 하나라도 PostgreSQL이면 `text`와 `metadata`(제목 포함)의 U+0000도 거부한다 | 최종 | `invalid_source_input` |
| legacy 텍스트 | 어느 저장소에도 원문이 저장되지 않음(#928. `source_id`가 길어 노드를 만들지 않고 문서와 벡터 저장소도 없음) | 재시도 | |
| legacy 텍스트 | 노드 식별 충돌이고 그 id에 TextUnit이 아닌 노드가 있음 | 최종 | `node_identity_conflict` |
| legacy 텍스트 | 그 밖의 노드 식별 충돌(원문의 TextUnit을 바꾸는 동안의 경쟁이거나 노드를 읽지 못함), 입력 확인 뒤의 `ValueError`, 그래프 쓰기 불가, 스키마 이전 필요, probe 확인 불능, 저장 실패 | 재시도 | |
| 텍스트(두 분기) | 같은 요청의 `source_id`와 같은 id 노드가 노드 루프의 재시도 오류로 그래프에 쓰이지 않아 본문을 보류(#484, 규칙의 정본은 `_ingest_into_pack` docstring) | 재시도 | |
| 텍스트(두 분기) | 같은 요청의 `source_id`와 같은 id 노드를 모양 검사가 거부해 본문을 보류. 노드를 고쳐 둘을 함께 다시 보낸다 | 최종 | `invalid_item` |
| 텍스트(`text_as_node` true) | 파생 id 가운데 쓸 것이 없음. 문법이 거부한 같은 요청의 노드가 그 id를 쓰려고 했거나, 그런 노드가 `source_id`를 쓰려고 했는데 파생 id를 만들 수 없는 길이임(#1184. 아래 "거부된 노드와 같은 id의 본문"). 코드는 그 노드의 것이다 | 최종 | `grammar_rejected` |
| legacy 텍스트 | 문법이 거부한 같은 요청의 노드가 `source_id`를 쓰려고 했고, 그 id에 노드가 없음(#1184) | 최종 | `grammar_rejected` |
| 텍스트(두 분기) | 위의 두 행에서 그 id에 노드가 있는지 읽지 못함 | 재시도 | |

표에 없는 예외(예: legacy 텍스트 경로에서 위 예외 밖의 예외)는 `pack_ingest` 도구 오류로 전파되어 partial 결과를 만들지 않는다.

최종 거부의 의미: 외부에서 데이터를 고치지 않는 한 같은 입력을 다시 보내도 성공할 수 없다. 클라이언트는 `retryable: false`를 읽어 재시도를 멈출 수 있다(#480).

예외가 하나 있다(#1184). 원문이 저장된 id의 TextUnit을 `nodes`로 새 글과 함께 보내면서 `text_as_node: false`로 같은 글을 그 id의 원문으로도 보내면, 노드는 `node_identity_conflict`로 거부되고 뒤이은 원문 쓰기가 그 TextUnit을 새 글로 바꾼다. 원문이 쓴 노드가 보낸 노드와 속성까지 같으면 같은 요청을 다시 보냈을 때 `ok`다. 저장된 결과는 처음부터 옳으므로 다시 보내지 않아도 된다. 원문만 보내면 이 오류가 없다.

### 제목과 본문의 자동 id (#1344)

`pack_create`와 `pack_ingest`는 `source_id`가 없으면 제목과 본문을 구분해 `<팩 id>:doc:<지문>`을 만든다.
제목이 없으면 이전과 같은 id를 쓴다. 제목이 있으면 같은 팩의 옛 id나 그 파생 id(`#text`)에 제목과 본문이 모두 같은 글이 있을 때만 그 id를 다시 쓴다.
중단된 생성의 재시도에도 이 규칙을 쓴다.
옛 id를 읽지 못하면 새 id로 쓴다. 같은 글이 두 벌이 될 수는 있어도 다른 글을 덮지 않고, 함께 보낸 노드와 엣지도 잃지 않는다.

같은 요청에서 본문의 id에 노드를 저장하면 `text_as_node: false`도 기본 경로로 본문을 쓴다.
이때 별도 원문 행을 쓰지 않는다. TextUnit의 글이 다르면 `<id>#text` 등 파생 id에 본문을 저장한다.
글이 같으면 노드의 다른 속성을 지킨다. 저장된 제목이나 출처를 그대로 둔 경우에는 그 차이를 경고한다.
`evidence_node`는 본문을 담은 노드의 id다.

#### 자동 id의 글을 고친 뒤 (#1461)

원문을 고치려면 그 id를 `source_id`에 적고 `text_as_node: false`로 보낸다. 자동 id로 온 글은 저장된 다른 글을 바꾸지 않는다. 그래서 글을 고친 뒤에 처음 요청이 다시 와도 고친 글이 남는다. `text_as_node: false`일 때 자동 id에 저장된 것에 따라 이렇게 한다.

| 자동 id에 저장된 것 | 저장 | 응답 |
|---|---|---|
| 없음, 또는 제목과 본문이 같은 글 | 그 id에 쓴다. 다시 보내도 행이 늘지 않는다 | 알림 없음 |
| 본문이 다른 글 | 그 글은 그대로 두고, 보낸 글은 다른 자동 id에 쓴다. 같은 요청을 되풀이해도 그 id는 하나다 | `warnings`가 두 id를 알린다. `evidence_node`는 보낸 글의 id다 |
| 본문은 같고 제목이 다른 글 | 저장된 제목으로 다시 쓴다 | `warnings`가 제목을 바꾸지 않았다고 알린다 |
| 읽지 못함 | 본문을 쓰지 않는다. 함께 보낸 노드와 엣지는 쓴다 | `partial`이고 `retryable`은 true다 |

- 본문이 다르면 두 글이 함께 남는다. 필요 없는 쪽을 고치거나 지우는 것은 호출자가 정한다.
- 자동 id에 다른 팩의 노드나 TextUnit이 아닌 노드가 있으면 다른 id로 옮기지 않고 [위의 표](#pack_ingest-partial-결과의-retryable-표)대로 거부한다.
- 다른 자동 id는 `[제목, 본문]`의 지문이다. 그 자리의 글도 달라졌으면 지문을 만들 때 앞에 `0xff`를 하나 더 붙인다.
- 원문의 행과 같은 id의 TextUnit을 모두 본다. 어느 하나라도 본문이 다르면 다른 글이다. 제목은 먼저 쓰이는 TextUnit의 것을 따른다.
- 본문이 같으면 노드에 더한 속성과 원문의 메타데이터를 그대로 둔다(#1472). `source_id`를 적은 요청은 본문이 같아도 요청에 없는 속성과 출처를 지운다.
- 옛 규칙의 id에 있던 제목 있는 글을 고쳤으면, 처음 요청은 위 첫 단락대로 새 id에 저장되고 알림이 없다.
- `text_as_node: true`(기본)는 본문이 다르면 파생 id에 쓴다([아래](#이어진-세션의-본문과-격리-payload-재적재-483-488)).

재현: `pytest tests/test_issue1461_text.py tests/test_issue1472_retry.py`.

### 거부된 노드와 같은 id의 본문 (#1184)

문법이 거부한 노드(노드 유형, 필수 속성 같은 속성 검증, `promoted`인 새 `Claim`)와 id가 같은 본문은 그 id를 쓰지 않는다. 본문이 그 id의 TextUnit이 되면 노드를 고쳐 다시 보내도 식별 충돌로 거부되기 때문이다. 그 id에 이미 노드가 있으면 이 규칙을 쓰지 않는다.

- `text_as_node`가 true(기본)면 본문은 [아래](#이어진-세션의-본문과-격리-payload-재적재-483-488)의 파생 id(`<id>#text`)에 저장되고 `evidence_node`가 그 id를 알린다. 본문의 오류는 없다. 같은 요청을 다시 보내도 노드가 늘지 않는다. 고친 노드를 같은 본문과 함께 보내면 노드가 그 id에 저장되고, 본문은 이미 저장된 것으로 답한다. 고친 노드의 유형은 가리지 않는다.
- 노드를 고치기 전에 노드 없이 본문만 보내면 본문은 비어 있는 `source_id`를 쓴다. 그 뒤에는 고친 노드를 그 id로 저장할 수 없다.
- 파생 id를 같은 요청의 저장되지 못한 다른 노드가 쓰려고 했으면 그 자리는 비워 두고 다음 자리를 쓴다. 쓸 자리가 없거나 파생 id를 다른 팩이나 다른 글이 쓰고 있으면 본문을 저장하지 않고, 노드가 쓰지 않는 `source_id`로 보내라고 답한다.
- 팩을 포크하면 본문의 `source_id` 속성도 사본의 id로 바뀐다. 사본에서 고친 노드는 그 id로 보낸다.
- `text_as_node`가 false면 원문의 행과 노드가 모두 `source_id`를 쓰므로 저장하지 않고 같은 안내를 준다. 이미 노드가 있는 id의 원문과, id가 길어 노드를 만들지 않는 원문은 전과 같이 저장한다.

재현: `pytest tests/test_issue1184_refused_node_text.py`.

### 항목의 모양 (#1166)

`nodes`와 `edges`의 항목은 쓰기 전에 모양을 본다. 이 검사는 저장소를 읽지 않고 값을 고치지 않는다. 틀린 항목은 쓰지 않고, `node_errors`나 `edge_errors`가 `nodes[1]: ...`처럼 자리(0부터)와 틀린 키와 규칙을 알린다. 값은 싣지 않는다. 나머지 항목과 본문은 계속 처리한다. 다만 `source_id`와 같은 id의 노드가 모양 때문에 거부되면 본문도 쓰지 않는다. 본문이 그 id를 차지하면 노드를 고쳐 다시 보내도 식별 충돌로 거부되기 때문이다.

- 노드의 키는 `space`, `node_type`, `node_id`, `properties`다. 엣지의 키는 `from_space`, `from_id`, `relation`, `to_space`, `to_id`, `properties`이고, `id`는 받지만 저장하지 않는다. 다른 키가 있으면 거부한다. 이름이나 설명 같은 속성은 `properties` 안에 적는다.
- `properties`와 엣지의 `id`를 뺀 키는 모두 필수이고 비지 않은 글자다. 수나 `null`을 글자로 바꾸지 않는다.
- `properties`는 객체이고 `null`은 생략과 같다. 안의 값은 유한한 JSON이다. 그래프가 스스로 쓰는 이름은 [아래](#그래프가-쓰는-속성-이름-1169)의 규칙을 따른다.
- 짝이 없는 서로게이트가 든 글자는 물음표로 바꾸지 않고 거부한다. `text`, `source_id`, `title`도 같고, 그때는 본문만 쓰지 않는다.

모두 쓰거나 아무것도 쓰지 않는 요청(`pack_create`, 없는 팩을 만드는 `pack_ingest(create_if_missing=true)`)은 틀린 항목이 하나라도 있으면 팩을 만들지 않는다. 응답의 `node_errors`와 `edge_errors`가 틀린 곳을 모두 알린다. `create_if_missing`의 응답은 팩이 없을 때의 오류에 이 두 목록을 더한 것이고, 다른 사용자의 비공개 팩이 있을 때도 같다. 다른 사용자의 공개 ready 팩이면 `PACK_NOT_WRITABLE`이다.

`ontology_add_node`와 `ontology_add_edge`도 같은 규칙으로 거부하고 `valid: false`와 `error`를 준다. `harness_promotion_apply`와 `crabharness promotion-apply`는 `package.nodes`와 `package.edges`의 틀린 항목을 자리(`index`)와 함께 `errors`에 싣는다. 노드나 엣지를 `node`, `relations`처럼 다른 이름 아래에 적은 묶음은 아무것도 쓰지 않고 그 이름을 알린다. 묶음의 다른 여분 키는 받는다.

재현: `pytest tests/test_issue1166_item_shapes.py`.

### 그래프가 쓰는 속성 이름 (#1169)

아래 이름은 그래프가 쓴다. 모든 쓰기 도구와 REST `/api/nodes`, `/api/edges`가 같은 규칙으로 거부하고, 오류가 그 이름과 "put your value under another name"을 적는다. 값은 싣지 않는다. 거부한 항목은 어느 저장소에도 쓰지 않는다.

| 항목 | 항목의 값과 같을 때만 받는다 | 언제나 거부한다 |
|---|---|---|
| 노드 | `id`, `node_id`, `space` | `node_type`, `space_id`, `node_digest`, `property_decode_error` |
| 엣지 | `from_id`, `relation`, `to_id` | `edge_key`, `from_type`, `to_type`, `edge_digest`, `property_decode_error` |

- `ontology_update_node`와 `PATCH /api/nodes`는 값이 같아도 `id`, `space`, `node_type`, `pack_id`, `pack`과 `property_decode_error`를 거부한다.
- `ontology_update_edge`와 `PATCH /api/edges`는 항목의 값과 같아도 표의 엣지 속성 이름과 `pack_id`, `pack`을 거부한다.
  조회한 속성을 돌려보낼 때는 이 이름들을 `set`과 `unset`에서 뺀다.
- 속성 `space`는 `null`과 빈 글도 거부한다. 전에는 그래프가 노드의 공간으로 덮고, 문서와 벡터의 글에는 받은 값이 남았다.
- `ontology_get_node`가 준 `properties`에는 `node_type`이 있다. `ontology_add_node`로 다시 보낼 때는 그 이름을 뺀다. `ontology_update_node`에는 바꿀 속성만 보낸다.
- 팩 파일의 노드는 속성 `space`가 다른 글이나 `null`이어도 거부하지 않는다. 적재기가 그 값을 빼고 요약이 건수를 알린다([규칙](pack-contract-layer.md#요약이-알리는-것-1168)). 객체와 객체가 든 목록은 적재기가 JSON 글로 바꾸므로 글처럼 뺀다. 숫자, 참거짓, 원시값의 목록인 `space`와 다른 이름은 파일에서도 거부한다.
- 모양, 문법 또는 저장소가 받지 못하는 U+0000 때문에 거부되는 노드와 엣지는 기본 팩을 만들지 않는다. `ontology_add_node`, `ontology_add_edge`, `/api/nodes`, `/api/edges`와, 모든 항목이 그렇게 거부된 `harness_promotion_apply`와 `crabharness promotion-apply`가 그렇다. 저장소를 읽어야 아는 거부(없는 끝점 등)는 전처럼 기본 팩을 만든 뒤에 난다.

REST `/api/ingest`의 `metadata`에는 이름 둘의 규칙이 있다. 어긋나면 422이고 아무것도 쓰지 않는다. 사용량 한도보다 먼저 본다.

- `source_id`는 요청의 `source_id`와 같아야 한다. `null`과 빈 글은 생략과 같다. 글의 출처는 `metadata.provenance.source_ref`에 적는다.
- `space`는 공간의 이름이어야 한다. 생략하거나 `null`이면 `evidence`다. 공간의 이름이 아니면 공간으로 거른 질의에 나오지 않기 때문이다.

재현: `pytest tests/test_issue1169_reserved_names.py`.

## 이어진 세션의 본문과 격리 payload 재적재 (#483, #488)

같은 세션을 다른 LogEntry 속성(예: 더 늦은 `ended_at`)으로 다시 보내면 LogEntry 쓰기는 계속 `node_identity_conflict`로 거부된다. 본문은 파생 TextUnit 두 슬롯에 차례로 저장을 시도한다. Claude 세션은 LogEntry 없이 첫 본문을 `source_id` 자체에 TextUnit으로 저장한다. 그 TextUnit과 다른 본문이 오면 본문은 같은 두 슬롯에 저장을 시도한다(#488). 슬롯 규칙의 정본은 `_ingest_into_pack` docstring이다.

- 슬롯 1은 `derive_text_id(source_id)`, 곧 `<id>#text`다. 슬롯 1이 비어 있으면 본문은 여기에 저장을 시도한다. 슬롯 1 id가 id 길이 예산을 넘어 만들어지지 않으면 본문은 `node_identity_conflict`로 거부된다.
- 슬롯 1에 다른 노드나 다른 본문이 있고 소유권 probe가 통과하면 슬롯 2 `derive_text_id(source_id, digest)`에 저장을 시도한다. `digest`는 본문의 UTF-8 바이트 sha256 앞 16 hex다. 슬롯 1을 타 팩 노드가 점유하면 본문은 `derived_id_conflict`로 거부되고 슬롯 2는 시도하지 않는다. 슬롯 2 id가 id 길이 예산을 넘어 만들어지지 않을 때도 슬롯 2는 시도하지 않고 본문은 `derived_id_conflict`로 거부된다. 경계는 docstring이 정한다.
- 같은 본문을 제목이나 출처(`source`)만 바꿔 다시 보내면 새 노드를 만들지 않는다(#1152). `source_id`의 노드나 두 슬롯 가운데 같은 본문을 담은 노드가 있으면 `evidence_node`가 그 id이고, `text_ingested`는 true, `added_nodes`에는 더하지 않는다. `warnings`가 저장된 제목과 출처를 바꾸지 않았다고 알린다. 그 노드는 저장된 속성 그대로 다시 쓴다. 앞의 저장이 빠뜨린 벡터나 문서가 이때 채워진다. 이 쓰기는 과금하지 않는다. 본문이 있을 수 있는 노드를 읽지 못하면 새 노드를 만들지 않고 `node_identity_conflict`로 거부한다. 이때 `retryable`은 true다. 이미 저장된 사본은 지우지 않는다. `text_as_node`가 false이고 `source_id`를 적은 요청은 그 id의 행을 고친다.
- 같은 본문을 같은 메타데이터로 다시 보내면 같은 노드를 찾고 새 행을 만들지 않는다. 파생 슬롯의 본문은 `source_id` 속성으로 출처를 가리킨다. `source_id` 자체에 저장된 첫 본문은 그 속성이 없고 노드 id가 곧 출처다.

훅의 재전송처럼 요청에 LogEntry 재기록이 들어 있다고 하자. 본문이 슬롯 1이나 슬롯 2에 저장되고 다른 오류가 없으면 결과는 partial이고 오류는 LogEntry 거부 하나다. 이때 `retryable`은 false이고 `reject_codes`는 `["node_identity_conflict"]`다. 본문이 거부되거나 다른 오류가 있으면 위 retryable 표가 각 오류의 코드를 정한다.

Claude 훅이 이어진 세션을 보내면 세션 Document와 Claim의 속성이 바뀐다. 일부 턴 Evidence도 바뀔 수 있다. 그 노드들의 식별 충돌도 최종 거부다. 클라이언트 훅은 `retryable: false` 영수증을 영구 거부로 보고 `localcrab-outbox/quarantine/`에 격리한다. 본문이 저장됐어도 격리한다.

### 이 변경 전에 격리된 payload의 재적재

격리되었다고 해서 본문을 잃은 것은 아니다. 같은 본문에 `ended_at`만 늦은 재전송도 격리된다. 이 변경 전에는 새 본문을 담은 재전송이 그 본문을 잃었다. `.reason` 파일에는 일반 영구 거부 표지만 있으므로 재전송이 필요한지는 서버 상태로 판정한다. 라이브 재적재는 리드가 수행한다.

1. 전제: 이 변경을 담은 서버를 배포했다. 훅은 `retryable: false` 영수증을 `localcrab-outbox/quarantine/`에 격리하는 판이다.
2. 대상: 세션 payload만 다룬다. `pack_ingest` 인자에 비어 있지 않은 `text`와 `source_id`가 있고 엣지가 없다. Codex 세션 payload는 노드가 하나다. 그 노드는 `node_id`가 `source_id`와 같은 evidence/LogEntry다. Claude 세션 payload는 `source_id`가 `claude/`로 시작한다. 그 노드는 resource/Document, claim/Claim, evidence/Evidence뿐이다. 그 밖의 격리 파일은 모두 그대로 둔다. 이 절차는 본문 저장만 판정하고 다른 거부 항목(예: 낡은 훅 형식의 문법 거부)은 판정하지 않는다.
3. 저장 확인(재전송 전후에 쓴다): 두 슬롯 id를 서버 함수 `derive_text_id(source_id)`와 `derive_text_id(source_id, digest)`로 계산한다. `digest`는 본문의 UTF-8 바이트 sha256 앞 16 hex다. fork salt가 id 끝에 남으므로 문자열 연결로 id를 만들지 않는다. 후보 id는 이 두 슬롯 id와 `source_id` 자체다. 후보 가운데 하나가 일치하는 노드를 담으면 본문은 저장된 것이다. 일치하는 노드는 evidence/TextUnit이다. 그 `pack_id`는 payload의 팩과 같다. 그 `text`는 payload의 본문과 같다. 슬롯 id의 노드는 `source_id` 속성이 payload의 `source_id`와 같아야 한다. `source_id` 자체의 노드는 id 일치로 출처를 확인한다.
4. 절차(운영자, 대상 하나씩, 클라이언트 훅 운영 절차를 따른다):
   1. 저장 확인을 한다. 참이면 본문을 잃지 않았다. 6단계로 간다.
   2. 파일을 outbox에 `reingest483-<원래 이름>`으로 복사한다. 접두는 사본과 그 재격리본을 찾기 쉽게 한다. 원본은 격리에 둔다.
   3. 전량 flush가 사본을 보내게 한다. flush는 `LC_FLUSH_MIN_AGE`보다 새 파일을 건너뛴다.
   4. flush 뒤 사본의 위치는 영수증이 정한다. 어느 경우도 flush의 실패가 아니다.
      - `ok`: flush가 사본을 지운다.
      - `partial`이고 `retryable: false`: flush가 사본을 다시 격리한다. 이름은 `<줄기>.<epoch>.<pid>.json`이 될 수 있다. 어떤 오류가 `retryable: false`를 만드는지는 위 retryable 표가 정한다. 예를 들어 본문 밖의 거부(Codex LogEntry, Claude Document, Claim, 턴 Evidence의 식별 충돌이나 문법 거부)도, 본문 자체의 거부(슬롯 id 길이 경계, 슬롯을 점유한 타 팩 노드)도 이 영수증을 만든다. 본문 자체가 거부되면 5단계의 저장 확인이 거짓이 되고 운영자는 멈춘다.
      - `partial`이고 `retryable: true`(예: 저장 실패): 사본이 outbox에 남는다. 5번 재개 절차대로 다음 flush를 기다린다.
   5. 저장 확인을 다시 한다. 거짓이면 모든 파일을 보존하고 멈춘다. 서버가 본문을 거부한 것이다(예: 타 팩, 슬롯 id를 점유한 노드).
   6. 저장 확인이 참이고 outbox에 사본이 없다. 격리에 재격리된 사본이 있으면 그 사본과 `.reason`을 정확한 이름으로 지운다. 그다음 원본과 그 `.reason`을 정확한 이름으로 지운다.
5. 재개: 어느 단계에서 멈췄든 먼저 outbox에서 `reingest483-` 사본을 찾는다.
   - outbox에 사본이 있으면 flush가 아직 그 항목을 맡고 있다. 저장 확인 결과와 관계없이 다음 flush를 기다린다(3단계). 파일을 지우지 않는다. 재시도 대상 영수증(예: 그래프 쓰기 뒤 문서 저장 실패)을 받은 사본도 outbox에 남는다.
   - outbox에 사본이 없으면 저장 확인을 한다.
     - 참이면 6단계로 간다.
     - 거짓이고 격리에 사본이 있으면 5단계의 결과다. 모든 파일을 보존하고 멈춘다.
     - 거짓이고 사본이 어디에도 없으면 2단계로 간다.
   같은 파일을 다시 보내도 같은 노드를 찾고 새 행을 만들지 않는다.

서버 쪽 동작의 재현 명령: `pytest tests/test_issue74_ingest_graph_parity.py -k "483 or 488"`.

## 클라이언트 호환성 매트릭스

| 소비자 | 방식 | #136 이후 |
|---|---|---|
| claude.ai 커넥터 (cloudflared 경유) | legacy initialize handshake (2025-03-26/06-18) + 쿼리 토큰 | 무변경 (지원 legacy 버전 echo 유지) |
| Claude Code / Claude Desktop / Cursor | legacy handshake, 일부 `MCP-Protocol-Version` legacy 헤더 동반 | 무변경 (legacy 헤더는 검증 대상 아님) |
| 대화 reingest hook `lc_call` (hooks bundle) | initialize 없이 legacy `tools/call` POST, `_meta`·MCP 헤더 없음 | 무변경 |
| 로더 계획(ingestion-via-mcp-plan)의 JSON-RPC 배치 | legacy 배치 배열 | 무변경 (legacy 전용 확장으로 유지) |
| modern (2026-07-28) 클라이언트 | 요청별 `_meta` + 표준 헤더, 필요 시 `server/discover` probe | 신규 지원 |
| 브라우저 직접 호출 (Origin 헤더 동반) | — | loopback 외에는 `MCP_ALLOWED_ORIGINS` 등록 필요, 미등록 403 |

## 설정

| env | 의미 | 오류 시 |
|---|---|---|
| `MCP_PROTOCOL_VERSIONS` | 쉼표 구분 부분집합으로 지원 버전 제한 (미설정 = 전체). legacy 전부 제외 = handshake 비활성(이 modern-only 구성의 transport 오류 status 는 위 "상태 매핑" 참조), modern 전부 제외 = legacy 고정 | 빌드가 모르는 버전이 있으면 **기동 거부** |
| `MCP_ALLOWED_ORIGINS` | 쉼표 구분 Origin allowlist. `http(s)://host[:port]` 형태만, 브라우저가 보내는 형태 그대로(기본 포트 생략) | 경로·쿼리·userinfo 포함, `null`, 비-http 스킴이면 **기동 거부** |

두 설정 모두 standalone(`opencrab serve`)과 apps/api 양쪽에서 서빙 시작 전에 검증된다. 두 설정 모두 **완전히 빈 값(미설정·빈 문자열)은 기본값**이지만, **구분자·빈 항목만 있는 값(예: `,`, `a,,b`)은 malformed 로 기동 거부**된다 — 오타로 항목이 사라진 채 조용히 뜨는 것을 막는다.

**프로덕션 재기동 주의**: 알려진 소비자는 전부 Origin 헤더를 보내지 않아 기본값으로 안전하다. Origin 을 싣는 새 소비자가 403 을 받으면 코드 원복 없이 `MCP_ALLOWED_ORIGINS` 에 그 Origin 을 추가하고 재기동하면 된다.

## 범위 밖 (후속)

- **`subscriptions/listen` / `listChanged`**: 만들지 않는다(#255). 도구 목록은 프로세스를 시작할 때 정해지고 실행 중에 바뀌지 않으므로 알릴 변경이 없다. modern 응답은 이 capability 를 선언하지 않고 legacy `initialize` 응답은 `listChanged: false` 로 선언한다. 배포로 목록이 바뀐 것은 `tool_search` 의 `catalog_version` 으로 확인한다(docs/mcp-tool-catalog.md).
- **MRTR / tasks extension**: 서버발 요청(roots/sampling/elicitation)이 코드베이스에 없어 적용 대상이 없다.
- **structuredContent**: 소비자가 생기면 추가한다.
- **legacy 경로 제거(#136 D절, ping과 legacy handshake 삭제)**: 하지 않는다(#251). 위 매트릭스의 소비자가 legacy 경로를 쓴다. 결정, 소비자별 근거와 modern-only 설정은 **`docs/mcp-legacy-transition.md`** 가 정본이다.
- **HTTP+SSE (2024-11-05 구 전송)**: 종전부터 미구현이며 새로 추가하지 않는다.

## 재현 명령 (살아 있는 상태 확인)

```bash
# 계약 테스트 전체 (modern-only·dual·legacy-only 구성 분리 계약과 legacy 형상 계약 포함)
.venv/bin/pytest tests/test_mcp_protocol_2026.py tests/test_http_app_modern.py \
    tests/test_http_app_modern_only.py tests/test_mcp_legacy_call_shape.py -q

# discover 를 stdio 계층에서 직접 확인 (테스트 서버 불필요)
.venv/bin/python - <<'EOF'
from unittest.mock import MagicMock, patch
with patch("opencrab.mcp.server.get_settings") as cfg:
    cfg.return_value = MagicMock(mcp_server_name="x", mcp_server_version="0", mcp_protocol_versions=None)
    from opencrab.mcp.server import MCPServer
    print(MCPServer().handle_request({"jsonrpc": "2.0", "id": 1, "method": "server/discover",
        "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                              "io.modelcontextprotocol/clientCapabilities": {}}}}))
EOF
```
