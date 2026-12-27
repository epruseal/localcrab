# #932 HTTP 서버의 종료 순서 (#590, #933, #943 포함)

이 문서는 살아 있는 문서이므로 관측 수치를 적지 않는다. 라이브 기록과 재현 결과는 이슈 #932, #933, #943에 있다.

## 1. 문제

`write.lock`을 쥔 프로세스가 서버의 종료를 기다리면 교착한다. 예는 잠금을 쥔 채 서비스를 정지하는 배포 스크립트다. MCP 쓰기 도구는 `write.lock`을 `WRITE_LOCK_TIMEOUT`까지 기다린다. uvicorn은 처리 중인 요청을 시한 없이 기다렸다. 서비스 관리자의 정지 시한이 먼저 끝나 서버가 SIGKILL로 끊겼다.

MCP의 정상 종료 경로에는 저장소와 BM25 워커의 정리도 없었다(#590).

REST 서버는 실행 중인 REST 요청을 시한 없이 기다렸다(#933). 기동 중의 `single.db.lifetime.lock` 대기는 정지 신호로 끝나지 않았다(#943).

## 2. 종료 순서

`/mcp` 라우터를 싣는 두 앱(`create_app`, `apps/api`)의 lifespan이 `mcp_shutdown_scope`(`opencrab/mcp/http_app.py`)를 쓴다. 이 범위는 기동 단계까지 감싼다. 저장소 부트스트랩도 `write.lock`을 기다릴 수 있기 때문이다.

1. SIGTERM이나 SIGINT가 오면 `_begin_shutdown`이 표시를 세우고, 본문을 기다리는 읽기에 시한을 걸도록 이벤트 루프를 깨우고, uvicorn의 처리기를 부른다. 신호 처리기 안에서는 잠금을 쓰지 않는다. 그래서 표시는 `threading.Event`가 아니라 속성이다. uvicorn은 요청이 끝난 뒤에야 lifespan 종료를 보낸다. 그래서 lifespan 종료에서 표시를 세우면 늦다. 범위에 들어가기 전에 온 신호는 uvicorn 서버의 `should_exit`로 알아내 표시를 세운다.
2. 다른 프로세스가 쥔 `write.lock`을 기다리던 쓰기는 다음 확인에서 `WriteLockWaitCancelledError`로 끝난다. 아무것도 쓰기 전이다. 도구 응답은 `isError: true`다. 쓰기의 임베딩은 이 대기 앞에서 돈다(#331). 기동 단계의 대기도 같은 방식으로 끝나고 기동은 실패한다. 단일 SQLite 파일의 수명 잠금 대기는 `LifetimeLockWaitCancelledError`로 끝난다(4절).
3. 풀의 대기열에 있던 단일 도구 호출은 실행하지 않는다. 503과 `Retry-After`로 답한다.
4. 일괄 요청은 항목 사이에서 멈춘다. 남은 항목은 실행하지 않았다는 JSON-RPC 오류를 받는다. `id`가 없는 항목은 응답 없이 버린다.
5. 본문이 아직 다 오지 않은 요청은 신호 뒤 `_BODY_GRACE_SECONDS`까지만 기다린다. 이 유예는 `MCP_HTTP_SHUTDOWN_TIMEOUT`의 4분의 1을 넘지 않는다. 그 안에 다 오지 않으면 읽기를 끝내고 503과 `Retry-After`로 답한다. REST의 처리기도 도구도 실행하기 전이다(`EndBodyReadAtStop`와 `BodyReadRules`, #1282). 토큰 확인이 유예 뒤에 끝나면(`/mcp`와 REST 모두, #1285) 서버가 이미 받아 둔 본문만 읽는다. 큰 본문은 503이 될 수 있다. uvicorn 0.43과 0.44는 스스로 읽기를 끝내므로 유예 없이 503이다. 실행 중인 호출과 REST 요청은 `MCP_HTTP_SHUTDOWN_TIMEOUT`까지 기다린다. 이 값은 uvicorn의 `timeout_graceful_shutdown`이다. `opencrab serve`와 `python -m apps.api.main`이 이 값을 준다.
6. 실행 중인 호출도 REST 요청도 없으면 BM25 워커를 멈추고, 워커가 끝난 뒤에 도구 저장소를 닫는다. REST 앱은 그 앞에서 자기 컨텍스트를 같은 순서로 닫는다. 하나라도 남았으면 두 컨텍스트를 모두 열어 둔다. 토큰 저장소는 닫지 않는다. 인증 워커(`mcp-auth`)가 읽기만 하고, 요청이 끝난 뒤에도 조회가 남을 수 있기 때문이다(#580). 서버가 정리를 기다리는 시간의 상한은 `_CLEANUP_SECONDS`다. 배경의 데우기(#959)도 실행 중인 호출로 센다. 5번은 그것을 기다리지 않으므로, 데우는 도중에 멈추면 저장소를 닫지 않고 `warm start`를 이름으로 남긴다. 그 스레드가 다음 확인까지 쉬는 동안(#1253)은 세지 않으므로 저장소를 닫는다.
7. uvicorn이 받은 신호를 다시 올려 프로세스가 끝난다.

5번의 시한과 `_CLEANUP_SECONDS`의 합을 서비스 관리자의 정지 시한(systemd `TimeoutStopSec`)보다 작게 둔다. 기본값의 합은 systemd 기본 시한보다 작다. 시한을 더 줄이면 끊기는 쓰기가 늘어난다(3절). 그래서 기본값을 정지 시한이 허용하는 만큼 길게 둔다.

uvicorn CLI로 띄운 REST 앱(`uvicorn apps.api.main:app`, `apps/api/Dockerfile`의 이미지)은 이 설정을 uvicorn에 주지 않는다. uvicorn의 기본값은 시한 없음이므로 직접 준다.

```sh
uvicorn apps.api.main:app --timeout-graceful-shutdown 70 --ws none
```

이 값은 정수다. 5번의 규칙은 같다. 앱은 이 값을 모르므로, 2초보다 짧게 주면 `MCP_HTTP_SHUTDOWN_TIMEOUT`도 같은 값으로 준다. 컨테이너의 정지 시한은 systemd와 다르고 기본값이 더 짧다(`docker stop --time`, compose의 `stop_grace_period`). 그 시한을 늘리거나 이 값을 줄인다.

| 상황 | 로그 |
|---|---|
| 도구 저장소를 모두 닫았다 | INFO `MCP shutdown: BM25 worker stopped and stores closed in ...` |
| 5번의 시한을 넘긴 호출이 있다 | WARNING `MCP shutdown: N call(s) still running after the graceful timeout: <풀>:<도구 이름> (<경과>)` |
| 5번의 시한을 넘긴 REST 요청이 있다 | 같은 줄에 `<메서드> <경로 틀> (<경과>)`. 예: `POST /api/packs/{pack_id}/visibility (70.3s)` |
| BM25 워커가 끝나지 않는다 | WARNING `MCP context cleanup: the BM25 rebuild worker still runs; stores stay open` |
| 컨텍스트 초기화가 끝나지 않는다 | WARNING `MCP context cleanup: the initialisation lock is busy; stores stay open` |
| 저장소 닫기가 실패했다 | WARNING `Failed to close <저장소 형> during context cleanup: <오류 형과 식별자>` |
| 정리가 상한을 넘겼다 | WARNING `MCP shutdown: store cleanup still running after ...` |

정리 완료 로그는 모든 저장소의 `close()`가 오류 없이 돌아왔을 때만 남는다. 저장소가 안에서 처리한 닫기 오류는 여기에 나타나지 않는다. 단일 SQLite 파일 배치에서는 토큰 저장소가 같은 파일을 함께 쓰므로 연결은 프로세스가 끝날 때 닫힌다. 닫기 실패의 오류는 `db_errors.safe_error_text`로 적는다. 이 값은 형 이름과, 드라이버가 주는 경우 SQLSTATE, 제약, 표, 열 이름이다. 일괄 요청은 실행 중인 항목의 도구 이름을 남긴다. 호출자가 쓸 수 없는 도구 이름은 외부 입력이므로 `unknown`으로 적는다. 도구 저장소를 열지 않은 서버는 닫을 것이 없으므로 정리 완료 로그를 남기지 않는다. 데우기(#959)를 껐거나 데우기가 저장소를 열지 못했고, 도구도 부르지 않은 경우다.

REST 요청은 `RunningRequests`(`opencrab/mcp/http_app.py`)가 시작부터 끝까지 센다. 핸들러와 의존성은 스레드에서 돌고, uvicorn이 시한에 요청을 취소해도 그 스레드는 이어진다. 앱의 `http` 미들웨어가 취소된 요청을 그 스레드가 끝날 때까지 붙들므로 표의 항목도 그동안 남는다. 정지 중에 취소로 끝난 요청은 시한을 넘긴 요청이다. 스레드가 이미 끝났더라도 로그에 적고 저장소를 닫지 않는다. 정지와 무관하게 취소되어 끝난 요청은 표에서 빠진다. 라우트가 정해지지 않은 요청은 `unrouted request`로 적는다. 실제 경로, 인자와 본문은 적지 않는다.

## 3. 저장소를 닫지 않는 경우와 끊긴 쓰기

실행 중인 호출이나 워커가 남으면 저장소를 닫지 않는다. 스레드는 밖에서 멈출 수 없고, 그 아래에서 저장소를 닫는 것은 안전하지 않다. 프로세스가 끝나면 운영체제가 잠금과 연결을 놓는다. SQLite는 커밋하지 않은 트랜잭션을 되돌린다.

시한을 넘기면 클라이언트는 응답 없이 연결이 끊긴다. 성공 응답은 가지 않는다. 처리됐는지는 알 수 없으므로 클라이언트는 같은 요청을 다시 보낸다. 끊긴 쓰기에 남는 것은 서비스 관리자가 SIGKILL로 끊을 때와 같고 배치마다 다르다.

단일 SQLite 파일 배치:

| 쓰기 | 한 트랜잭션의 단위 | 끊겼을 때 | 다시 보내면 |
|---|---|---|---|
| 노드, 엣지 | 항목 하나. 임베딩은 `write.lock` 앞에서 끝낸다. | 그 항목은 온전히 되돌려진다. | 같은 결과가 된다. |
| `pack_ingest` | 노드, 엣지, 원문(문서, 그래프, 벡터) 각각 하나 | 끊긴 항목은 되돌려진다. 앞 항목은 온전히 남고 뒤 항목은 없다. | 나머지가 저장된다. |
| `harness_promotion_apply` | 노드나 엣지 하나 | `pack_ingest`와 같다. | 나머지가 저장된다. |
| `ontology_set_claim_status` | 노드 하나 | 온전히 되돌려진다. | 저장됐으면 같은 상태로 다시 쓰고, 아니면 바꾼다. |
| `ontology_update_node`, `PATCH /api/nodes` | 노드 하나 | 커밋 전이면 되돌려진다. | 같은 요청을 다시 보내면 `unchanged`일 때도 문서와 색인을 다시 쓴다. |
| `ontology_update_edge`, `PATCH /api/edges` | 엣지 하나 | 커밋 전이면 되돌려진다. | 현재 값을 다시 확인한다. 같은 변경이 이미 반영됐으면 `unchanged`다. |
| `ontology_record_versions` | 묶음 전체 | 온전히 되돌려진다. | 저장된 항목은 `unchanged`다. |
| `pack_publish` | 등록부 갱신 하나 | 되돌려진다. | 같은 결과가 된다. |
| `pack_create` | 예약 행, 앵커, 내용 항목(`pack_ingest`와 같다), `ready` 전환 각각 | 팩이 `creating`으로 남는다. 앞 항목만 있어도 읽기에 보이지 않는다(#939). | 같은 요청이면 그 팩을 이어서 끝낸다. 내용이 다른 요청이거나 PostgreSQL이면 다른 id의 새 팩이 만들어진다. |
| `pack_ingest`의 `create_if_missing` | `pack_create`와 같다 | `pack_create`와 같다. | 같은 요청이면 그 팩을 이어서 끝낸다. 내용이 다르거나, 회수가 `partial`로 낮춘 뒤거나, PostgreSQL이면 없는 팩으로 거부된다. |
| `pack_fork` | 예약 행 뒤에 노드, 엣지, 원문, 벡터 단계별 | 복사하던 `creating` 팩이 남는다. 읽기에 보이지 않는다. | 이어지지 않고 새 팩을 만든다. 남은 행은 회수 경로가 `partial`로 낮춘다. |
| `schema_pack_install`, `schema_pack_uninstall` | 파일 하나씩, 원자적이지 않다 | 일부 유형만 처리될 수 있다. 파일은 통째로 바뀌어 잘리지 않는다. 쓰던 임시 파일(`.<유형>.*.tmp`)이 남을 수 있고 읽히지 않는다. | 나머지가 처리된다. 남은 임시 파일은 지워도 된다. |
| 검색 시 BM25 대기 키 소진 | 묶음 하나 | 되돌려지고 키는 대기 상태로 남는다. | 다음 검색이나 쓰기가 처리한다. |

항목이 여럿인 호출은 전체가 한 트랜잭션이 아니다. #932의 "부분 상태가 남지 않는다"는 그런 호출에서 충족되지 않는다. 되돌려지는 단위는 항목 하나다. 정지 시한뿐 아니라 프로세스가 죽는 모든 경우에 같다(#939).

`pack_create`의 응답을 받지 못했으면 다음과 같이 처리한다.

1. 확인: 첫 호출이 끝난 뒤(서버가 다시 떴거나 호출이 더 돌 수 없을 때) `content_pack_list`에서 보낸 제목의 팩을 찾는다. 적재 중인 팩은 목록에 없다. 없으면 같은 요청을 그대로 다시 보낸다. 서버가 끊긴 팩을 이어서 끝내고 `resumed: true`로 답한다. PostgreSQL은 잇지 않는다. 운영자가 끊긴 팩을 지운 뒤에 다시 보낸다. 조건은 `docs/mcp-protocol-compat.md`의 "pack_create의 일부 저장과 끊긴 생성"에 있다.
2. 팩이 있으면 적재는 끝났고 응답만 잃은 것이다. 저장되지 않은 항목이 있었는지 확인한다. `ontology_list_nodes`와 `ontology_list_edges`에 그 `pack_id`를 주고 보낸 노드, 엣지와 비교한다. 저장 순서는 노드, 엣지, 원문이다. 원문은 노드 목록에서 공간이 `evidence`이고 id가 `<pack_id>:doc:`으로 시작하는 노드로 확인한다.
3. 빠진 노드, 엣지, 원문이 있으면 그 `pack_id`로 `pack_ingest`에 보낸다. 이미 저장된 노드와 엣지는 내용이 같으면 그대로 남으므로 전부 다시 보내도 된다. 속성이 다르면 식별 충돌로 거부된다. 원문은 없을 때만 보낸다.
4. 팩이 있을 때는 `pack_create`를 다시 부르지 않는다. 같은 제목의 새 팩이 만들어진다.

#939 이전 코드가 남긴 팩은 `ready`여도 앞 항목만 있을 수 있다. 위 2와 3으로 확인하고 채운다.

사용량 기록(`billing.db`)은 쓰기나 검색 뒤에 남긴다. 그 사이에 끊기면 그 호출의 사용량이 빠진다. REST는 사용량(`api_meter`, 등급이 `api`일 때만)을 `billing.db`가 아니라 문서 저장소의 `audit_log`에 감사 기록과 함께 남긴다. 단일 SQLite 파일 배치에서 이 쓰기는 `write.lock`을 기다린다. 읽기 요청은 기록을 대기열에 넣고 바로 응답하므로 이 대기가 응답을 늦추지 않는다(#949). 정지 중에는 바쁜 `write.lock`의 대기가 취소되므로, 응답은 성공인데 감사 기록과 사용량 기록이 빠지는 REST 요청이 있을 수 있다. 정지하지 않아도 대기가 `WRITE_LOCK_TIMEOUT`을 넘으면 같다. 이때 200은 의도한 동작이다. 검색이나 쓰기는 이미 끝났고, 기록의 실패로 그 결과를 버리지 않는다(#945). 빠진 기록마다 WARNING `REST audit record lost: event=<종류> endpoint=<경로> error=<오류 식별자>`가 한 줄 남는다.

정지할 때 대기열의 스레드는 마지막 요청을 기다리는 동안에도 계속 쓴다. 2절 6번의 REST 정리는 BM25 워커 다음에 대기열이 비기를 기다리고 나서 저장소를 닫는다. 이 대기에는 따로 시한이 없고 `_CLEANUP_SECONDS`가 끝낸다. 다른 프로세스가 `write.lock`을 쥐고 있으면 남은 기록은 바로 실패하므로 정리가 늦어지지 않는다. 정리가 상한을 넘겼거나 요청이 남아 정리를 하지 않았으면, 서버는 끝나기 전에 남은 기록과 그 수를 WARNING으로 남긴다. 문장은 `docs/observability-rules.md`에 있다.

팩 이동과 판본 적재는 이 서버의 도구가 아니라 CLI 명령이므로 이 종료 경로와 관계없다.

다섯 파일 배치와 PostgreSQL은 노드, 엣지, 원문을 저장소마다 커밋한다. 임베딩은 첫 커밋 앞에서 끝난다(#934). 그래서 임베딩이 5번의 시한을 넘기면 어느 저장소에도 남지 않는다. 저장소의 커밋 사이에서 끊기면 앞 저장소에만 남는다. 이 구간에는 임베딩이 없어 짧지만, "부분 상태가 남지 않는다"는 기준은 이 배치에서 충족되지 않는다. 같은 id로 다시 보내면 맞춰진다. 저장소 사이의 원자성은 단일 SQLite 파일 배치가 해결한다(#671).

## 4. 잠금 대기 취소의 범위

`cancel_write_lock_waits`(`opencrab/locking.py`)는 두 조건이 모두 참인 대기만 끝낸다.

- 기다리는 잠금이 다른 프로세스가 쥔 `write.lock`이거나, `*.lifetime.lock`의 공유 획득이다. `write.lock`을 같은 프로세스의 다른 스레드가 쥔 경우에는 그 스레드가 끝나기를 전과 같이 기다린다. 수명 잠금은 쥔 쪽을 가리지 않는다. 서버 안에는 이 잠금을 배타로 쥐는 경로가 없다.
- 기다리는 스레드가 다른 이름 있는 잠금을 쥐지 않았다. 다른 잠금을 쥔 작업은 중간 단계일 수 있다.

비어 있는 잠금은 정지 중에도 얻는다. 표시는 프로세스 전체에 걸린다. 그래서 REST 쓰기 요청의 대기도 함께 끝나고 503과 `Retry-After`로 답한다(#1054). `WriteLockWaitCancelledError`는 `WriteLockBusyError`의 하위 형이고, 그 위는 `TimeoutError`다. 저장소 부트스트랩은 이 예외도 `StoreBootstrapLockTimeoutError`로 바꿔 올린다(#578).

수명 잠금의 공유 획득은 단일 SQLite 파일을 여는 자리 하나에 있다(`opencrab/stores/_single_file.py`). 서버는 기동할 때 이 잠금을 얻는다. `opencrab serve`는 기동 검사 뒤 저장소를 닫으므로 데우기(#959), 첫 토큰 조회, 첫 도구 호출 가운데 먼저 온 것이 다시 얻는다. 파일을 열기 전이고, `write.lock`이나 팩 삭제 잠금을 쥔 스레드는 이 파일을 새로 열지 못하므로(`assert_lifetime_lock_order`) 아무것도 쓰지 않았다. `LifetimeLockWaitCancelledError`도 `TimeoutError`의 하위 형이다. 토큰 조회는 바쁜 저장소와 같이 503으로 답한다. 복원과 색인 관리 명령의 배타 획득은 취소하지 않으며 잠금을 얻는 순서는 바뀌지 않는다.

## 5. BM25 워커 정지의 공유 계약 (#590)

계약의 자리는 `HybridQuery.stop_bm25_worker(timeout)`다. 정지 신호를 보내고 워커가 끝나길 기다린다. 워커가 남으면 `False`를 돌려준다.

- REST(`_stop_bm25_worker`)는 시한 없이 기다린다. `docs/issue-568-rest-doc-store.md` 3.3절의 계약 그대로다. 서버는 이 정리를 `_CLEANUP_SECONDS`까지만 기다리고 끝난다. 그때 저장소는 닫히지 않은 채로 남는다. 상한을 넘긴 정리는 `/mcp` 컨텍스트를 닫지 않는다. 같은 프로세스의 다음 서버가 그 컨텍스트를 쓸 수 있기 때문이다.
- MCP(`close_context`, `opencrab/mcp/tools/__init__.py`)는 `CONTEXT_CLOSE_SECONDS`까지 기다린다. `False`이면 저장소를 닫지 않는다.

`close_context`는 HTTP 서버, REST 앱의 `/mcp` 컨텍스트, stdio 서버의 종료(EOF)가 함께 쓴다.

## 6. 한계

- 두 번째 SIGINT는 uvicorn의 강제 종료다. 요청을 기다리지 않으며 정리의 실행을 보장하지 않는다.
- 시한을 넘긴 호출이나 REST 요청이 있는 상태에서 SIGINT로 멈추면 인터프리터가 그 스레드의 종료를 기다린다. SIGTERM에서는 신호가 프로세스를 바로 끝낸다.
- 컨테이너에서 서버가 PID 1이면 SIGTERM도 같다. 커널이 PID 1에는 기본 처리의 신호를 전달하지 않기 때문이다. 정리와 로그는 그대로 실행된다. 컨테이너를 `docker run --init`이나 compose의 `init: true`로 띄우면 서버가 PID 1이 아니다.
- 신호 처리기는 메인 스레드에서만 연결할 수 있다. 다른 스레드에서 도는 서버에는 2번부터 4번까지와 5번의 유예가 없다. 본문이 다 오지 않은 요청도 5번의 시한까지 기다린다. 정리(6번)는 그대로 실행한다.
- 4절에 없는 잠금의 대기는 취소하지 않는다. 실행 중인 호출의 `billing.db.lock`은 5번의 시한까지 기다린다.
- uvicorn은 0.29 이상이어야 한다. 0.28은 받은 신호를 다시 올리지 않아, 시한을 넘긴 호출이 있으면 인터프리터가 그 스레드를 기다린다.

## 7. 재현

`"<워크트리>/.venv/bin/python" -m pytest tests/test_issue932_http_shutdown.py tests/test_issue933_rest_shutdown.py tests/test_issue1282_body_read_stop.py -q`

세 파일의 앞부분은 실제 서버를 띄우고 SIGTERM을 보낸다.
