# 제품 관측 기록 규칙

## 목적과 적용 범위

제품 코드를 추가하거나 변경할 때는 의미 있는 사용자 작업의 시작과 종료, 주요 내부 단계, 결과와 실패를 연결할 수 있는 관측 경계를 설계한다. 기록은 실제 사용자 경험과 내부 지연의 원인을 분리할 수 있어야 한다. 함수마다 로그를 추가하지 않는다. 제품 변경이 기존 경계를 그대로 쓰고 새로운 관측 요구가 없다면 그 이유를 변경 설명에 적는다.

검색 trace는 선택적 합성 baseline 실행에서 제품 검색 함수를 계측한다. 운영 서버는 같은 경계로 도구 호출마다 한 줄을 남긴다("도구 호출의 경계" 절). 두 경로 모두 사용자 수신 시간, 네트워크 및 SQLite native 내부를 관측하지 않는다. 아래 규칙은 앞으로 제품 코드를 설계할 때의 요구다. 현재 구현의 완성이나 운영 배포를 주장하지 않는다.

## 기록 경계와 내용

- 사용자 작업, 재시도와 주요 단계에 식별자를 둔다. 각 단계는 부모 작업 및 해당 요청과 연결한다. 병렬 단계와 스레드의 관계를 실제 호출 경계에 맞춰 기록한다.
- 단조 시계를 사용해 시작과 종료를 기록한다. 결과는 실제 반환과 대조한다. 실패와 취소는 정상 종료와 구분한다. 재시도와 표본의 채택 또는 제외 사유를 기록한다.
- 기록하지 않은 구간과 관측 단위의 한계를 명시한다. 측정하지 않은 시간을 특정 원인으로 단정하지 않는다. 시스템 집계 수치를 개별 요청 대기로 오인하지 않는다.
- 기록이 꺼진 상태에서 제품의 반환값, 순서, 경고, 예외와 취소 처리를 바꾸지 않는다. 관측 오류가 원래 작업의 예외를 대체하지 않도록 한다.

## CLI 실행 기록을 읽는 법

`packs export`, `packs import`, `packs move-nodes`, `packs repair-rows`, `packs delete`, `packs prune-audit`, `storage import`, `versions load`, `versions migrate`는 아래 경계에서 실행 기록을 표준 오류로 보낸다. 각 명령은 기록을 쓰는 모듈의 logger만 설정한다. 호출자가 이미 처리기를 두었으면 그 설정을 따른다.

기본 수준은 `INFO`다. `LOG_LEVEL`을 대소문자 구별 없이 읽고 모르는 값이면 `INFO`를 쓴다. `WARNING`으로 올리면 진행 기록은 빠지고 판본 적재와 이관의 경고는 남는다. 판본 기록의 `run`은 결과의 `run_id`다. 표준 오류가 끊기거나 그 파일의 디스크가 가득 차 기록을 쓰지 못하면, 그 뒤의 표준 오류를 버리고 명령은 계속한다. 그때는 끝 기록이 없어도 표준 출력과 종료 코드로 결과를 본다. 표준 오류를 읽지 않는 파이프가 가득 차면 다른 글처럼 기다린다. `versions load`는 입력을 모두 읽은 뒤에 시작을 적는다. 그 앞에서 끝나면 시작 없이 끝 기록만 있다. 이때 거부한 줄을 알면 `line`이 그 번호이고, 파일이 없거나 빈 경우와 그 밖의 실패, 취소는 `line=0`이다. 팩 이동은 `operation_id`를 쓴다. 원장 영수증, 화면의 진행 수와 오류 안내도 표준 오류에 나올 수 있다. 이들은 실행 기록과 별개다.

하위 프로세스에서 두 출력을 따로 확인하려면 `pytest tests/test_issue1262_cli_run_log.py tests/test_issue1197_prune_audit.py tests/test_issue973_import.py`를 실행한다.

## 팩 내보내기 CLI의 경계

`packs export`의 표준 오류에는 `event=pack_export`와 실행별 `run_id`를 쓴다.
`phase`는 시작(`started`), 읽기 시점 고정과 인가 완료(`snapshot`), 노드, 엣지, 원문 파일의 완료
(`nodes`, `edges`, `sources`), 성공(`completed`), 실패(`failed`) 또는 중단(`cancelled`)이다.
`elapsed`는 시작부터 단조 시계로 잰 초다. `rows`는 해당 행 파일에 쓴 수다. 다른 단계에서는 0이다.
마지막 구간에는 v1 호환 파일 생성, ZIP 해시 계산과 최종 이름 붙이기가 함께 들어간다. 개별 질의 시간은 재지 않는다.
기록에는 사용자, 팩과 행의 id, 본문, 경로, SQL과 예외 문장을 쓰지 않는다.
표준 출력의 성공 JSON에는 요청한 팩 이름과 실제 행 수, 생략과 주의 항목별 수를 쓴다.

## 팩 불러오기 CLI의 경계

`packs import`는 `event=pack_import`의 실행 기록을 진행 표시로 쓴다. `run_id`와 `elapsed`는 내보내기와 같다.
`phase`는 `started`로 시작하고 성공은 `completed`, 거부와 실패는 `failed`, 중단은 `cancelled`로 끝난다.
`rows`는 ZIP 확인 뒤(`staged`)에는 전체 행 수, 계획 확인 뒤(`checked`)와 대조 뒤(`verified`)에는 벡터 수다.
예약(`reserved`) 뒤에는 원문, 노드, 엣지(`sources`, `nodes`, `edges`)마다 묶음을 쓴 누계를 적는다.
임베딩 재시도(`embedding_retry`)에는 묶음의 글 수와 재시도 순번(`retry`)을 적는다. 해당하지 않는 수는 0이다.
개별 질의나 임베딩 대기 시간은 따로 재지 않는다. `event=pack_import`의 기록에는 팩 이름, 파일 경로, 사용자와 행의 id, 본문과 예외 문장을 적지 않는다.
저장소와 빌더가 내는 경고는 이 기록이 아니다. 그 글에는 행의 id나 팩 이름이 나올 수 있다.

## 팩 파일 적재의 경계

적재기가 파일을 거부하면 시작과 종료 감사 행을 남기지 않는다(#1353). `PackSchemaError`에는 파일 이름, 줄 번호와 고정 사유만 예시로 싣는다.
본문 형 오류로 건너뛴 청크는 `reason=invalid_text`와 id를 경고로 남기고 종료 감사 행의 `failed`에 센다.
감사 행의 필드와 확인 명령은 [팩 계약](pack-contract-layer.md#적재의-감사-기록-1197)에 있다.

## 팩 이동 CLI의 경계

`packs move-nodes`는 기존 Python logger를 사용한다. 적용과 재개 및 역방향의 실행마다 새 작업 식별자를 부여한다. 시작, 커밋한 배치, 완료, 실패와 취소는 같은 식별자와 단조 경과 시간을 기록한다. 배치 이벤트는 배치당 하나이며 노드별 이벤트를 만들지 않는다. 이벤트는 고정 단계와 실행 모드, 집계만 담는다. 원장 검증 전에 거부된 호출과 프로세스 강제 종료는 이 경계 밖이다.

성공 결과와 실행 중 실패 결과는 작업 식별자를 포함한다. 재개 시도는 이전 실행과 다른 식별자를 사용한다. 원장의 외부 SHA256은 원장 동일성을 확인하며 작업 로그의 완전성을 증명하지 않는다. 로그 실패는 제품 결과나 원래 예외 및 취소를 바꾸지 않는다. 이 경계는 별도 수집, 재생과 보존 체계를 추가하지 않는다.

## 어긋난 행의 수리의 경계

`packs repair-rows --apply`는 실행마다 새 식별자를 둔다. 시작, 끝난 묶음(`batch`, 32건), 완료, 실패와 취소를 같은 식별자와 단조 경과 시간으로 기록한다(`pack_repair`). 이벤트는 고정 단계와 계획한 수, 고친 수, 실패한 수만 담는다. id별 이벤트는 만들지 않는다. id별 결과는 같은 식별자를 담은 응답에 있다. 기록 실패는 수리 결과와 예외를 바꾸지 않는다. 계획만 내는 실행, 지문이 달라 거부한 호출과 프로세스 강제 종료는 이 경계 밖이다.

## 팩 삭제 명령의 경계

`packs delete --apply`는 실행마다 새 식별자를 둔다. 시작, 완료, 실패와 취소를 같은 식별자와 단조 경과 시간으로 기록한다(`pack_delete`). 이벤트는 고정 단계, 등록부 밖 id인지와 표마다 계획한 행 수만 담는다. 팩 id는 담지 않는다. 기록 실패는 삭제 결과와 예외를 바꾸지 않는다. 계획만 내는 실행, 지문이 다르거나 막는 상태가 있어 거부한 호출과 프로세스 강제 종료는 이 경계 밖이다.

## 감사 행 정리의 경계

`packs prune-audit --apply`는 시각과 설정을 읽은 뒤 실행마다 새 `run_id`를 만든다. 표준 출력의 성공과 실패 JSON에 같은 값을 싣는다. 다섯 파일, 단일 SQLite와 PostgreSQL에서 같다.

`audit_prune`은 시작(`start`)과 끝(`completed`, `failed`, `cancelled` 중 하나)에만 JSON 한 줄씩을 남긴다. `deleted`와 `batches`는 마지막으로 보고받은 묶음까지 지운 행 수와 묶음 수다. 커밋 직후에 끊기면 마지막 묶음이 빠질 수 있다.

## 저장소 가져오기의 경계

`storage import --apply`와 `--undo --apply`는 호출마다 새 `run_id`로 `storage_import`의 시작과 끝을 잇는다. 단계와 종료 상태는 `phase`에 적는다. 시작과 끝의 이름은 감사 행 정리와 같다. 실패와 취소에는 예외 형 이름(`error_type`)만 더한다. 표준 출력은 기존 안내 문장이다.

시작의 `mode`는 `import` 또는 `undo`다. 잠금 안에서 끊긴 이동을 마저 하기로 하면 그때부터 `resume`이다. 복사와 병합(`copy`), 파일 놓기(`place`), 새 DB 열기와 결속 확인(`check`)이 끝날 때마다 한 줄씩 남긴다. 재개하면 복사를 건너뛴다. 되돌리기에서는 파일 놓기만 기록한다.

두 명령의 JSON 기록은 `schema` 1을 쓴다. `event`는 작업 이름이고 `elapsed`는 시작부터 단조 시계로 잰 초다. 경로, 팩 이름, 질문, 본문과 예외 문장은 적지 않는다. 기록 실패는 결과와 예외, 취소를 바꾸지 않는다. 계획과 확인만 하는 실행은 기록하지 않는다. 강제 종료하면 끝 기록이 없을 수 있다.

## 판본 쓰기 입구의 경계

판본 쓰기 입구(#848: MCP `ontology_record_versions`, REST `POST /api/versions`, CLI `versions record`와 `versions load`)는 거부를 14절 오류 객체로 낸다. 예외는 REST에서 묶음 검증 전에 422로 끝나는 본문(JSON 문법 오류, 고립 서러게이트, 100단계보다 깊은 중첩)이다(#678, #1010). 도구 실행 잠금, REST 쓰기 잠금, CLI 사용자 조회와 저장소 초기화의 예상 밖 실패도 같은 경계에 포함한다. 응답과 기록에 예외 원문을 싣지 않는다. 응답은 `version_write_failed`와 예외 형 이름이고, 기록은 입구 채널과 형 이름 한 줄이다(`opencrab.versions.entry`).

by-pack 적재기(`opencrab.pack.load_versions`)는 실행마다 새 식별자를 둔다. 시작, 확정한 줄, 멈춤, 실패, 취소, 완료를 같은 식별자와 단조 경과 시간으로 기록한다. 줄 이벤트는 줄당 하나이며 항목별 이벤트를 만들지 않는다. 이벤트는 고정 단계, 실행 모드, 줄 번호, 순번, 결과별 집계와 오류 이름만 담는다. 입력 원문, 예외 원문, 팩 이름과 내용은 기록하지 않는다. 실행 보고는 같은 식별자를 담는다. 줄 검사와 빌드 검사의 거부는 쓰기 전 거부 이벤트(줄 번호와 오류 이름)로 남긴다. 가드와 principal의 거부, 프로세스 강제 종료는 이 경계 밖이다.

## 판본 이관의 경계

`versions plan`은 쓰기 잠금 없이 읽은 시점의 판정과 집계를 반환한다. 본문이나 일반 행 id 대신 항목 번호와 지문을 쓴다. `versions migrate`는 실행마다 새 식별자를 만든다. 기존 적재기 logger로 시작, 대상 확정, 완료, 실패와 취소를 연결한다. 대상 번호, 판본 순번, 확정 수, 오류 코드나 형 이름과 단조 경과 시간만 기록한다. 응답의 `run_id`로 성공한 실행을 찾는다. 기록 실패는 이관 결과와 예외를 바꾸지 않는다. 저장소 결속, 사용자 조회, 잠금 획득과 강제 종료는 이 경계 밖이다.

## 도구 호출의 경계

MCP의 도구 호출(`dispatch_tool`)과 REST의 `POST /api/query`는 끝날 때 INFO 한 줄을 남긴다(#573, `opencrab.observability.tool_calls`). 두 MCP 시대, HTTP와 stdio가 같은 자리를 지난다.

```text
tool_call id=12 at=2026-01-01T00:00:00Z tool=ontology_query seconds=1.234 status=ok results=10 warnings=1 phases=selection:0.020x1,query.vector:0.410x2,query.bm25:0.300x2,query:1.100x2
```

- `id`는 프로세스 안의 번호다. 서버를 다시 띄우면 1부터 센다. `at`은 호출이 시작한 UTC 시각이고 `seconds`는 단조 시계로 잰 시간이다.
- `tool`은 등록된 도구 이름이다. 등록되지 않은 이름은 외부 입력이므로 `unknown`으로 적는다. REST의 질의는 `rest.query`다.
- `status`는 다섯이다. `ok`, 도구가 `error`를 답한 `tool_error`, 도구 함수에 닿기 전에 거부한 `rejected`(모르는 도구, 인자 거부), 서버의 정지로 `write.lock`을 기다리다 그만둔 쓰기와 멈춤 신호인 `cancelled`, 그 밖의 예외인 `exception`이다. REST에서는 500 앞의 상태 코드가 `rejected`이고 그 뒤가 `tool_error`다. 일부만 저장한 적재는 `error`가 없으므로 `ok`다.
- `results`는 답의 `results`, `nodes`, `edges`, `packs` 가운데 처음 나온 목록의 길이다. 목록이 없으면 `-`다. `warnings`는 답의 `warnings` 목록의 길이다.
- `error=<이름> `은 도구가 코드가 정한 이름으로 오류를 답했을 때만 `tool_call` 앞에 붙는다(#1261). 예: `error=stale_source_locator tool_call id=13 ...`. 이름은 `ErrorName`(`opencrab/common/error_name.py`)으로 감싼 것만이다. 문장으로 된 오류는 값이 섞일 수 있어 적지 않고 `status=tool_error`만 남는다. 새 칸은 모두 줄의 맨 앞, `error=`보다 앞에 둔다. 앞 판의 읽는 도구는 `phases` 뒤에 칸이 더 있는 줄을 읽지 못하고, 앞에 있는 칸은 건너뛴다.
- `phases`는 검색 trace의 단계 이름마다 시간의 합과 횟수다. 바깥 단계는 안쪽 단계를 품으므로 합이 `seconds`보다 클 수 있다. `query.vector:0.410x2`는 벡터 검색이 두 번 돌아 모두 0.41초를 썼다는 뜻이다. 질문의 임베딩은 `query.bm25`와 `query.fts`가 도는 동안 다른 스레드에서 먼저 시작하므로(#1254), `query.vector`는 임베딩의 온 시간이 아니라 그 두 단계 뒤에 남은 기다림만 담는다. 단계가 없거나 하나라도 재지 못했으면 `-`다.

질의, 팩 이름, 노드 id, 사용자, 인자와 예외 문장은 적지 않는다. 기록 실패는 답과 예외, 취소를 바꾸지 않는다. 줄은 서버의 기존 기록에 섞이고 따로 모으거나 지우지 않는다.

이 경계 밖인 것은 다음과 같다. 서버의 줄에서 기다린 시간(HTTP는 풀의 줄을 지난 뒤부터 잰다), 응답의 마지막 직렬화와 전송(답의 크기를 재는 직렬화는 `seconds`에 든다), 화면과 네트워크 대기, SQLite 안의 시간, 임베딩 서버 안의 시간, `POST /api/query`가 아닌 REST 요청, REST의 인증과 본문 검증에서 끝난 요청, 도구 이름이 글자가 아니거나 인자가 객체가 아니어서 `dispatch_tool` 앞에서 거부된 요청, 프로세스 강제 종료다. 쓰기 도구의 `write.lock` 대기는 `seconds`에 들지만 단계로 나누지 않는다. HTTP의 클라이언트가 연결을 끊어도 도구는 끝까지 돌므로 그 줄은 도구의 실제 결과를 적는다. 하네스의 관측기가 이미 걸려 있으면 `phases`는 `-`다.

`LOG_LEVEL`이 INFO보다 높으면 줄이 없고 재지도 않는다. stdio 서버의 기록 수준은 WARNING이라 줄이 나오지 않는다.

`python scripts/tool_call_times.py <기록 파일> --since <시각>`은 도구마다 횟수, 중앙값, p95와 가장 오래 걸린 단계를 보인다. 거부된 호출은 횟수에만 센다. 이름이 있는 오류는 `<상태>(<이름>)`으로 나눠 센다. 예: `tool_error(stale_source_locator)=3`.

시험: `tests/test_issue573_tool_call_line.py`.

## 토큰 확인의 경계

HTTP의 MCP와 REST는 토큰 확인이 401이나 503으로 끝난 까닭을 한 줄로 남긴다(#1256, #580, #601, `opencrab.observability.auth_log`). 응답에는 까닭이 없다.

```text
MCP token refused (unknown_token); answering 401; 37 more since the last line
```

| 까닭 | 뜻 | 할 일 |
|---|---|---|
| `no_credential` | `Authorization` 헤더가 없다. 쿼리 토큰을 켠 서버이면 그것도 없다 | 클라이언트 설정에 헤더를 넣는다 |
| `empty_token` | 헤더가 비었거나 `Bearer`뿐이다. 쿼리 토큰이 빈 때도 같다 | 클라이언트가 토큰을 읽는 자리를 고친다 |
| `bad_header` | `Bearer`가 아닌 방식이다 | 헤더의 모양을 고친다 |
| `unknown_token` | 모르는 토큰, 거둬들인 토큰, 정지된 사용자의 토큰이다. 셋은 나누지 않는다 | `opencrab token list`로 토큰을 살피고 다시 발급한다 |
| `no_store` | 볼 인증 저장소가 없다(MCP만) | 서버의 자료 폴더와 설정을 본다 |
| `lookup_failed: <오류>` | 다시 해도 풀리지 않는 조회 실패다(MCP만). 오류는 `safe_error_text`의 글이고, 오류가 달라도 한 까닭으로 센다 | 서버를 고친다 |

- `no_store`와 `lookup_failed`는 WARNING이고 나머지는 INFO다. REST는 이 둘을 401로 답하지 않는다. 분류하지 않은 조회 오류는 500이다.
- 503은 `token check unavailable (<까닭>); answering 503`이고 WARNING이다. 까닭은 [issue-580-auth-unavailable.md](./issue-580-auth-unavailable.md)에 있다.
- 같은 까닭은 401이면 60초, 503이면 10초에 한 줄만 적고 그 사이의 횟수는 다음 줄에 붙인다. 뒤이은 요청이 없으면 마지막 횟수는 적히지 않는다. 요청마다의 줄은 접속 기록에 있다.
- 토큰, 그 일부와 해시, 헤더의 값, 주소는 적지 않는다. 기록 실패는 응답을 바꾸지 않는다.

시험: `tests/test_issue1256_failure_reasons.py`.

## MCP 쓰기의 잠금 대기의 경계

MCP 쓰기 도구가 `WRITE_LOCK_TIMEOUT` 안에 잠금을 얻지 못하면 WARNING 한 줄을 남긴다(#986). 도구 이름, 서버의 줄에서 기다린 시간, 잠금을 기다린 시간과 상한만 적는다. 도구 오류의 기록은 도구마다 달라서(판본 쓰기는 형 이름만 적는다) 이 줄은 잠금을 기다린 자리에서 따로 남긴다. 잠금을 얻은 쓰기와 서버의 정지로 끝난 대기는 이 경계 밖이다. 기록 실패는 원래 오류를 바꾸지 않는다.

## MCP 서버 종료의 경계

HTTP 서버의 종료(#932, #933)는 기존 Python logger를 사용한다. 정리 완료는 모든 저장소를 닫은 뒤에만 기록한다. 시한을 넘긴 호출은 풀과 도구 이름, 단조 경과 시간으로 기록한다. 시한을 넘긴 REST 요청은 메서드와 라우트의 경로 틀, 단조 경과 시간으로 기록하고 실제 경로는 적지 않는다. 호출자가 쓸 수 없는 도구 이름은 외부 입력이므로 `unknown`으로 적는다. 닫기 실패는 저장소와 오류의 형 이름만 적는다. 인자, 팩 이름과 예외 원문은 기록하지 않는다. 신호 처리기 안에서는 기록하지 않는다. 강제 종료(SIGKILL, 두 번째 SIGINT)는 이 경계 밖이다. 이벤트 목록은 `docs/issue-932-http-shutdown.md` 2절에 있다.

HTTP 서버의 데우기(#959)는 실행마다 INFO 한 줄을 남긴다. 끝났는지 멈췄는지, 단조 경과 시간, 단계(`open`, `sources`, `vectors`)마다의 결과와 시간만 적는다. 실패한 단계는 오류 식별자(`safe_error_text`)로 WARNING을 따로 남긴다. 건수, 경로와 예외 원문은 적지 않는다. 데우는 도중의 프로세스 종료는 이 줄을 남기지 않고, 종료 쪽의 WARNING이 `warm start`를 이름으로 남긴다. 시작한 뒤 원문의 행 지도를 뒤에서 다시 만들 때(#1253)도 실행마다 INFO 한 줄에 경과 시간과 까닭(`quiet`, `busy`)만 적고, 실패는 같은 방식의 WARNING이다. 만들지 않은 확인은 남기지 않는다.

## REST 감사와 사용량 기록의 경계

`ontology_update_node`와 `PATCH /api/nodes`는 `node_upsert`의 `details.changed`에 바뀐 이름만 정렬해 적는다(#1200).
이전 값은 응답에만 있다. 같은 요청으로 문서와 검색 색인을 복구하면 빈 목록을 적는다.
그래프가 쓰기를 확인하면 사용량을 기록한다. 재현 명령은 `pytest tests/test_issue1200_update_node.py`다.

`ontology_update_edge`와 `PATCH /api/edges`는 빌더의 기존 `edge_upsert` 감사 행에 `details.changed`를 더한다(#1179).
실제 바뀐 속성 이름만 정렬해 담는다. 이전 값은 호출자의 응답에만 있다. 거부하거나 달라진 것이 없으면 감사와 사용량을 기록하지 않는다.
저장 실패는 기존 영수증과 오류 응답 규칙을 따른다. 확인 명령은 `pytest tests/test_issue1179_update_edge.py`다.

REST 요청의 감사와 사용량 기록은 `apps/api/main.py`의 `_log_event`나 `ApiContext.records`의 대기열(#949)을 거친다(#945). 기록하지 못하면 WARNING을 기록 하나에 한 줄 남기고, 응답은 바꾸지 않는다. 줄에는 이벤트 종류, 사용량 기록의 고정 경로와 오류 식별자(`safe_error_text`)만 적는다. 식별자는 오류 형 이름이고, PostgreSQL 오류에는 SQLSTATE와 제약, 표, 열 이름이, SQLite 오류에는 종류의 이름(`SQLITE_BUSY` 등)이 붙는다. 오류 자리의 고정 값은 셋이다. `unavailable`은 문서 저장소가 사용 불가인 경우, `queue full`은 대기 중인 기록이 상한(`_RECORD_LIMIT`)에 이르러 새 기록을 버린 경우, `server stopped`는 서버가 끝날 때까지 쓰기를 시작하지 못한 경우다. 이때 이벤트와 경로가 같은 기록은 한 줄로 묶고 수를 `count=<수>`로 붙인다. 정리 상한 뒤에 적는 줄이므로 로그의 속도가 종료를 늦추지 않게 하기 위해서다. 질문, 사용자 id, 토큰과 예외 원문은 적지 않는다. 노드와 엣지 쓰기의 `node_upsert`, `edge_upsert` 감사는 빌더가 남긴다. 그 실패는 영수증의 `audit`나 `docs` 상태가 알리므로 이 경계 밖이다. 프로세스 강제 종료로 빠진 기록도 이 경계 밖이다. 이때 대기열에 있던 기록은 응답이 이미 나갔어도 경고 없이 빠진다. 수는 `_RECORD_LIMIT`까지다.

서버가 끝날 때 쓰는 중이던 기록은 저장됐는지 모른다. 이 기록은 `lost`가 아니라 WARNING `REST audit record not confirmed: event=<종류> endpoint=<경로>`로 한 줄 남기고, 그 뒤의 성공이나 실패는 적지 않는다.

시험: `tests/test_issue945_rest_record_loss.py`, `tests/test_issue949_rest_record_queue.py`.

## 임베딩 폴백 집계의 경계

임베딩 체인(`opencrab/stores/resilient_embedding.py`)은 원격과 로컬 폴백의 처리 수, 실패 수와 마지막 시각을 프로세스 단위로 센다(#89). HTTP 서버는 인증된 `GET /status`로, `opencrab ingest`는 끝 요약 한 줄로 보인다. 단위는 배치 하나를 엔드포인트에 맡긴 것이고 문장 수, 창 수나 HTTP 요청 수가 아니다. 응답에는 수와 시각만 싣는다. 주소, 모델 이름, 예외 원문과 토큰은 싣지 않는다. 원격이 없는 설정(#1443)에서는 로컬 모델의 호출을 원격의 자리에 세고 `primary_backend`에 `local`을 싣는다. `/status`는 메모리의 집계만 읽는다. 도구 컨텍스트와 벡터 저장소를 만들지 않으며, 토큰 확인만 DB를 읽는다.

한계: 프로세스를 다시 시작하면 0이 된다. 스스로 알리지 않으므로 운영자가 물어보아야 한다. `fallback_since`는 처리가 끝난 순서로 정한다. 느린 폴백 호출이 원격 복구 뒤에 끝나면 다음 원격 처리까지 값이 다시 생긴다. 집계를 보이는 곳은 위의 둘뿐이다. stdio 서버, 임베딩을 부르는 다른 CLI 명령(`versions record`, `versions load`, `versions migrate`, `packs repair-rows --apply` 등), 스크립트와 이 패키지를 라이브러리로 쓰는 적재 도구는 보이지 않으며 경고 로그만 남는다. 질의 하나의 폴백은 응답 경고(#709)가 알린다. 시험: `tests/test_issue89_embedding_usage.py`.

## 벡터 질의가 정확 경로로 간 까닭의 경계

`VECTOR_ANN=binary`의 질의가 캐시로 답하지 못해 정확 경로로 가면 기존 Python logger로 질의마다 한 줄을 남긴다(#742). 줄에는 고정 코드, 고정 사유와 예외 형 이름만 적는다. 팩 이름, 질의 원문과 예외 원문은 적지 않는다. 코드의 목록은 `docs/vector-backends.md` 4.1절에 있다. 캐시로 답한 질의, 후보 순회의 블록 수와 걸린 시간, 처음부터 정확 경로를 쓰는 질의(열린 트랜잭션 안, 작은 팩 범위)는 이 경계 밖이다. 기록은 답을 바꾸지 않는다.

## 정보 보호와 용량

- 입력 원문, 외부 예외 문장, 자격증명, 개인정보와 팩 내용을 기록하지 않는다. 필요한 구분은 정제된 식별자, 고정된 상태 코드와 집계값으로 한다. 식별자가 민감 정보를 복원하지 않는지도 확인한다.
- 제품과 스크립트가 만드는 SQLAlchemy 엔진은 방언과 무관하게 `hide_parameters=True`로 만든다(#888). 그러면 예외 문장과 엔진 INFO 기록에 바인드 매개변수가 실리지 않는다. `tests/test_issue888_engine_hide_parameters.py`가 생성 지점 전체를 구문 트리로 검사한다. 엔진 INFO 기록에는 자리표시자가 있는 SQL 문장이 남을 수 있다. 예외 기록에는 SQL 문장을 싣지 않는다. 값이 필요하면 DB 사본이나 시험 DB에서 같은 입력으로 재현한다. 엔진의 `echo`도 이 설정에서 매개변수를 숨기므로 우회 수단이 아니다. 다만 `sqlalchemy.engine` DEBUG 수준(`echo="debug"`)은 결과 행을 기록하므로 운영에서 켜지 않는다. DB 서버가 오류 문장에 싣는 값(`DETAIL`의 행 값, 형 변환 오류의 입력값, `LINE` 발췌)과 PostgreSQL 서버 로그는 이 설정으로 막히지 않는다. 아래 두 항목이 그 처리다(#892).
- 운영 기록의 예외(#909, #892). `opencrab`을 import하면 `opencrab/observability/db_errors.py`가 프로세스의 기록 factory를 감싼다. 모든 logger에 같은 규칙을 적용한다.
  - 예외는 메시지 객체, 서식 인자 또는 `exc_info`로 넘긴다. 미리 문자열로 바꾸지 않는다. factory는 형 이름과 진단 식별자로 연쇄를 요약한다.
  - 모든 고리가 다음 두 조건을 채울 때만 각 문장을 붙인다. 형은 정확히 `RuntimeError`이거나 `opencrab`에서 정의한 그 하위 형이어야 한다. 마지막 추적 프레임은 이 패키지 안이어야 한다. `ValueError`, `TypeError`, `LookupError` 계열은 제외한다.
  - 원인, `from None`으로 숨긴 문맥, `orig`와 묶음의 하위 예외까지 확인한다. 바깥 오류나 문장과 다른 사유를 붙인 고리가 섞이거나, 상한을 넘어 확인을 마치지 못하면 감싼 문장도 뺀다. 노드, 팩과 원문의 id, 표 이름, 개수, 차원, 적재 파일과 데이터 폴더의 경로는 운영 안내에 쓸 수 있다.
  - `OperatorActionError`의 고정 안내는 연쇄와 관계없이 기록, 응답과 영수증에 싣는다. 외부 경로, 호스트, 팩 이름, 설정값과 저장된 내용은 넣지 않는다. 데이터 폴더 안의 상대 파일 이름은 허용한다.
  - `with_log_reason`은 예외의 형을 유지한다. 사유를 생략하면 예외 문장을 사유로 쓴다. `log_reason`이 있으면 연쇄와 관계없이 그 사유를 문장 대신 쓴다. 외부 출력이나 저장된 값이 든 문장은 반드시 별도 사유로 대체한다. 기록에 붙이는 문장과 사유는 공백을 하나로 접고 2,000자를 넘으면 자르고 `...`을 붙인다. 문자열 변환이 실패하면 형 이름만 쓴다.
  - `exc_info`가 있으면 경로의 마지막 두 부분(`ontology/query.py` 등), 줄 번호와 함수 이름을 `exc_text`에 쓰고 `exc_info`를 비운다. 반복 프레임은 접는다. 소스 줄, 상위 경로, 지역 변수와 예외 메모는 뺀다. 마지막 줄에는 숨긴 고리도 요약한다.
  - psycopg2는 SQLSTATE, 제약, 표와 열 이름을 남긴다. SQLite는 `sqlite_errorname`을 남긴다. 내장 운영체제 오류는 `errno` 이름을, SSL 오류는 OpenSSL의 사유 이름을 남긴다. uvicorn 접속 기록은 기존 서식과 토큰 가림 규칙을 따른다.

    | 자리 | 기록에 남기는 사유 |
    | --- | --- |
    | 노드 BM25 가지치기 | 일관성 검사에서 어긋난 항목을 남긴다. 글이 색인과 다른 후보는 수만 남긴다. |
    | 관계 요구와 스키마 팩 검사 | 잘못된 규칙을 남긴다. 알 수 없는 키와 잘못된 이름의 값은 뺀다. |
    | 노드와 엣지 적재, 팩 복제 | 검증기의 속성 규칙과 형 또는 판본 오류 코드를 남긴다. 영수증의 `error: ` 상태는 보존한다. 끝점 유형 조회 실패의 상세 안내만 `endpoint_lookup_failed`로 바꾼다. |
    | 임베딩 재시도와 폴백 | `EmbeddingAnswerError`는 모델 이름을 가린 뒤 차원이나 모델 불일치에 관한 안내 전체를 `log_reason`으로 쓴다. `LocalModelUnavailableError`는 짧은 사유 코드만 쓴다. |
    | 청크와 vault 가져오기 | 다른 팩의 벡터 칸을 덮으려 한 경우와 소유 확인 뒤 소유자가 바뀐 경우를 구별한다. vault도 끝점 조회에는 적재기와 같은 코드를 쓴다. |
    | 설정과 파일 열기 | 쓸 수 있는 설정값, 경로 확인 방법과 파일 교체 여부를 알린다. 잘못 입력한 값은 빼고 없앤 값은 대안과 함께 남긴다. |
    | CLI 추출과 색인 | 하위 프로세스의 종료 코드, BM25의 기대 형식과 ANN 파일의 검사 사유를 남긴다. |
    | 적재 파일과 백업 검사 | 완결 표지 불일치와 복구 안내, 백업과 병합의 검사 단계를 남긴다. 표지 내용과 DB 검사 원문은 뺀다. |
    | 로컬 사용자와 기본 팩 | 계정 비활성화와 기본 팩 id 발급 실패를 알린다. 사용자 id는 뺀다. |
    | 쓰기 잠금의 시간 초과 | 기다린 시간과, 잠금을 쥔 프로세스의 pid, 시작 시각, 목적을 남긴다. 잠금 파일의 경로는 뺀다. |

  - 문자열을 미리 만들어야 하는 기록에는 `redacted_chain_text`를 쓴다. 적재기의 `_safe_str`와 과금 결과의 `error_summary`가 그 예다. 과금 결과의 `error`는 CLI용이다. 두 HTTP 앱의 `RequestContextApp`은 Starlette가 시작과 종료 실패에 붙인 추적 문자열을 서버에 보내기 전에 교체한다.
  - 잡히지 않은 예외의 세 hook(`sys.excepthook`, `threading.excepthook`, `sys.unraisablehook`)과 `log_safe_text`는 연쇄에 psycopg2 오류가 있거나 고리 수가 상한을 넘을 때 정제한다. 일반 예외의 콘솔 안내는 유지한다.
  - CLI 콘솔(#897)은 운영 기록과 별도다. 타이머와 파이프라인으로 돌릴 때는 콘솔 출력도 보호한다. `opencrab/cli.py`에서 넓게 잡은(`except Exception`) 예외를 콘솔에 쓰는 자리는 `_console_error_text`를 쓴다. 이 도우미는 `log_safe_text`로 만든 문자열을 rich `Text`로 돌려준다. 그래서 예외 문장의 대괄호와 emoji 코드가 표기로 읽히지 않는다. `Text`는 f-string 안에 넣지 않고 `console.print`의 별도 인자로 넘긴다. JSON으로 내는 자리(`packs bm25-index`의 명령들, `_node_index_errors`)와 CLI가 출력하는 결과의 문자열(`ensure_anchor`의 `reason`)은 `log_safe_text`를 쓴다. 좁게 잡은 자리(`RuntimeError`, `TimeoutError`, `ValueError`, `ReadError`, `AdminError`)는 이 저장소가 작성한 안내 문장을 그대로 쓴다. 자리 분류는 이슈 #897에 있다. 시험: `tests/test_issue897_cli_console_db_error_redaction.py`.
  - factory는 이미 만든 문자열이나 중첩 객체 안의 예외를 알아보지 못한다. `stack_info=True`가 싣는 소스 줄과 경로도 고치지 않는다. `extra`는 factory가 끝난 뒤 붙으므로 예외를 넣지 않는다. 외부 라이브러리가 미리 만든 문자열과 설치 뒤 다른 코드가 교체한 factory나 hook은 이 보호를 받지 않는다. 데이터에서 만든 제약 이름은 그대로 나온다.
  - 진단에는 실패 단계, 형 연쇄, 오류 코드와 프레임을 쓴다. 문장이 필요하면 DB 사본이나 시험 DB에서 같은 입력으로 재현한다.
  - `pytest tests/test_issue909_log_redaction.py tests/test_issue892_db_error_redaction.py -q`로 확인한다. PostgreSQL 시험에는 `OPENCRAB_PG_TEST_URL`이 필요하다.
- PostgreSQL 서버 로그(#892): 서버는 오류의 첫 줄(형 변환 오류는 입력값을 담는다), `DETAIL`(행 값과 키 값), `STATEMENT`(psycopg2가 값을 리터럴로 넣은 문장)를 서버 로그에 쓴다. 저장소의 `docker-compose.yml`은 postgres를 세 기동 인자로 띄운다.
  - `log_min_messages=log`: 문장 수준의 ERROR와 WARNING을 서버 로그에 쓰지 않는다. 기동, checkpoint 같은 LOG와 FATAL, PANIC은 남는다.
  - `log_min_error_statement=panic`: 남는 LOG와 FATAL 기록에 `STATEMENT`를 붙이지 않는다. 기본값(`error`)에서는 `RAISE LOG` 같은 LOG 기록에도 붙는다. PANIC 기록에는 붙을 수 있다.
  - `log_error_verbosity=terse`: 남는 기록에서 `DETAIL`, `HINT`, `QUERY`, `CONTEXT`를 뺀다. 첫 줄은 남는다.
  - 대가: 서버 로그만으로는 실패한 문장과 오류를 볼 수 없다. 제품 기록의 SQLSTATE, 제약 이름과 호출 위치로 진단한다.
  - 문장을 서버 로그에 다시 쓰는 설정은 운영에서 켜지 않는다. `log_statement`(`none` 밖의 값), `log_min_duration_statement`, `log_min_duration_sample`, `log_transaction_sample_rate`, `auto_explain`이 그 예다.
  - 진단에 서버 쪽 문장이 필요하면 DB 사본이나 시험 DB의 서버를 세 값의 기본값(`warning`, `error`, `default`)으로 띄우고 같은 입력으로 재현한다. 끝나면 그 서버와 로그를 지운다.
  - 라이브 서버의 설정 변경은 별도 승인 사안이다. 이 저장소의 변경은 compose 파일과 이 문서뿐이다.
  - 시험: compose 인자 고정 시험은 늘 돈다. 일회용 컨테이너로 서버 로그를 확인하는 시험은 docker가 필요하므로 `OPENCRAB_PG_SERVER_LOG_PROBE=1`로 켠다.
- 원격 호출자가 받는 응답(#168, #895): 넓은 catch가 잡은 예외는 응답에 고정 문구와 예외 형 이름만 싣는다. `opencrab/mcp/tools/_registry.py`의 `safe_tool_error`가 그 문구를 만들고 형 연쇄와 추적을 운영 기록에 남긴다. REST `GET /api/nodes`, `GET /api/edges`의 500 응답도 이 함수를 쓴다. 범위 조회 실패도 같다. REST `POST /api/nodes`, `POST /api/edges`, `POST /api/ingest`의 저장 실패 응답은 고정 문구와 저장소 상태만 싣는다(#927, #948). 원문 영수증의 그래프 거부 상태에는 이 패키지의 예외 문장이 들 수 있으므로 REST는 고정 문구로 바꿔 싣는다. 예외로 끝난 쓰기의 상태에는 형 이름만 적고, 이 함수가 운영 기록에 진단 요약을 남긴다. REST 요청 모델의 검증 오류 응답은 보낸 값(`input`)을 되돌려 쓰지 않는다(#678). REST 사용량 집계의 `detail`은 형 이름이고 원인은 경고 기록 한 줄이다. `GET /api/usage`와 `POST /api/ingest` 응답의 사용량 항목이 이 집계를 쓴다. `log_safe_text`와 기록용 연쇄 요약도 응답에 싣지 않는다. 전자는 일반 예외 문장을, 후자는 데이터에서 만든 제약 이름을 담을 수 있다.
  - `type_or_action`(`opencrab/observability/error_origin.py`)은 위 `OperatorActionError` 규칙을 적용한다. 다른 데이터 디렉터리의 PostgreSQL 쓰기 거부(#947)와 저장소 파일 유실이 여기에 속한다.
  - 시작하지 못한 쓰기(#1054): `NotStartedError`(같은 모듈)를 상속한 예외는 형 이름에 다시 보내라는 고정 문장을 붙인다. 예외 문장에는 잠금 파일의 경로가 있으므로 싣지 않는다. 요청 하나가 통째로 끝나는 MCP와 REST의 응답만 `request_error`로 붙인다. 줄마다 저장하는 CLI 적재는 앞줄이 이미 저장됐을 수 있으므로 형 이름만 낸다.
  - 좁은 catch(`ValueError` 계열, `NodeIdentityConflict`, `EdgeIdentityConflict`)의 422와 MCP 도구 오류: 형으로는 작성된 안내와 드라이버가 저장된 값을 읽다 올린 `ValueError`를 가를 수 없다. 그래서 `client_error_text`(같은 모듈)는 추적의 마지막 프레임이 `opencrab` 패키지 안일 때만 예외 문장을 돌려준다. 그 밖이면 `safe_tool_error`의 문구다. 판정은 `opencrab/observability/error_origin.py`에 있다. 파일 이름이 절대 경로가 아니거나(`<string>` 같은 의사 이름, 상대 경로) 추적이 없으면 밖으로 본다. 작업 폴더에 따라 판정이 바뀌지 않게 하려고 이런 이름은 경로로 풀지 않는다. 저장소에 닿는 좁은 catch는 이 함수를 쓴다(REST 422 전부, MCP `ontology_add_node`, `ontology_add_edge`, `harness_promotion_apply`, `pack_publish`, `pack_ingest`의 근거 노드와 원문 쓰기 오류와 엣지 식별 충돌과 끝점 노드의 소유 거부와 공간 불일치, `ontology_lever_simulate`). 순수 입력 검사만 감싸는 catch는 문장을 그대로 싣는다. `harness_promotion_apply`의 실제 적용은 속성 스키마 거부의 문장이 속성 값을 인용하므로, 검증기가 남긴 요약(속성 이름, 규칙, 형 이름)으로 문장을 만든다(#613). 로컬 명령인 `crabharness promotion-apply`는 이 절의 대상이 아니다. 거부한 예외의 문장을 그대로 출력한다.
  - 분석 도구의 그래프 읽기 실패(#994): `opencrab/ontology/impact.py`는 실패를 빈 목록으로 감추지 않는다. `ontology_impact`와 `ontology_lever_simulate`의 `graph_error`에는 고정 문구와 형 이름만 싣고, 예외는 객체로 경고 기록에 넘긴다. 읽을 수 없는 노드는 없는 노드와 같은 응답(`found: false`)이며 이 필드를 만들지 않는다. 시험: `tests/test_capped_graph_reads.py`.
  - 영수증과 항목 오류 목록: 저장소 예외 문장을 영수증(`stores`)이나 `edge_errors`에 옮기는 자리는 `receipt_text`(같은 판정 모듈)를 쓴다. 이 패키지가 올린 예외면 문장, 아니면 형 이름이다. 엣지 쓰기의 끝점 조회 실패(`opencrab/ontology/builder.py`, `pack_ingest`의 엣지 오류)와 원문 쓰기의 그래프 쓰기 불가(`opencrab/pack/source_writer.py`)가 그 자리다.
  - 작성된 문장의 규칙: 응답에 쓰는 예외 문장에는 호출자가 보낸 값과 고정 문구만 넣는다. 저장된 값은 넣지 않는다. 예: `lookup_node_type`은 잘못된 저장 `node_type`의 값 대신 그 형 이름을 싣는다. 이 문장은 엣지 쓰기 영수증으로 응답에 실린다. 예외: 같은 팩의 저장된 노드와 다른 내용을 쓴 거부는 다른 속성의 이름과 저장된 공간, 유형을 싣는다(#1170). 값은 싣지 않고, 이름표 모양이 아닌 공간과 유형은 `(unreadable)`이다. 다른 팩의 노드에는 고정 문장만 쓴다.
  - 한계: 이 저장소 코드가 저장된 값에 내장 함수(`int()` 등)를 직접 불러 난 예외는 마지막 프레임이 이 저장소라 문장이 나간다. 다른 경로에서 컴파일한 `.pyc`만 배포하면 모든 프레임이 밖으로 판정되어 안내 문장 대신 형 이름이 나간다. 이 경우 누출은 없다.
  - 시험: `tests/test_issue895_rest_error_redaction.py`.
- 연결 문자열과 연결 오류(#713): 데이터베이스 URL을 출력이나 기록에 실을 때는 `opencrab/observability/url_text.py`의 `redacted_url`을 쓴다. 방식, 사용자, 호스트, 포트, DB 이름만 남는다. 비밀번호는 `***`이고 질의 문자열은 값과 키를 싣지 않는다. 해석하지 못하거나 해석기가 비밀번호 일부를 다른 칸으로 읽을 수 있는 입력(인코딩하지 않은 `@`가 둘 이상, `@` 앞의 `?`, `#`, 해석되지 않은 사용자 칸)과 표시 문자열에 비밀번호가 들어가는 입력(사용자 이름이나 DB 이름이 비밀번호와 같은 URL)은 전체를 가린 고정 문구다. 쉼표로 적은 다중 호스트 URL도 해석되지 않아 가려진다. 호스트를 빠뜨린 입력의 한계는 모듈 docstring에 있다.
  - 해석 실패: SQLAlchemy `make_url`의 오류 문장은 입력 일부를 싣는다(호스트를 빠뜨린 URL은 비밀번호를 포트로 읽어 `int()` 오류에 싣는다). `opencrab/stores/_pg_url.py`의 `normalize_pg_url`과 `pg_connect_args`는 해석 실패, UTF-8로 바꿀 수 없는 문자열(UTF-8이 아닌 바이트의 surrogate escape), 재직렬화 실패를 값 없는 `UnparseableDatabaseURLError`(`ArgumentError`와 `ValueError`의 하위 형)로 바꾼다. 새 예외는 `except` 블록 밖에서 올려 원래 예외를 `__context__`에 남기지 않는다. `normalize_pg_url`은 psycopg2 URL 질의의 `dsn=` 값(중첩 연결 문자열)을 엔진이 생기기 전에 libpq로 미리 해석한다. libpq가 해석하지 못하는 값(잘못된 퍼센트 인코딩 등)도 같은 예외로 거부한다. 다른 질의 키는 연결 때 판정한다. libpq는 그 값을 연결 문자열로 해석하지 않고, 모르는 키의 오류는 키 이름만 싣는다. 그대로 두면 첫 연결의 SQLAlchemy 예외가 libpq가 인용한 비밀번호를 담고, `str(exc)`를 찍는 자리(#897)로 나간다.
  - 연결 오류: 드라이버 문장은 DSN의 일부를 옮긴다(libpq의 잘못된 퍼센트 인코딩 오류). 그래서 연결 실패의 문장은 싣지 않고 `db_errors.safe_error_text`(형 이름과 SQLSTATE 같은 식별자)와 `redacted_url`을 함께 싣는다. 비밀번호만 골라 지우는 방식은 쓰지 않는다. 드라이버가 값을 바꿔 적는 형식(repr 이스케이프, 부분 인용)을 다 알 수 없기 때문이다. SQLAlchemy 엔진이 연결하다 낸 예외 객체는 드라이버 문장을 그대로 담는다. 운영 기록은 드라이버의 예외 문장을 뺀다. 잡히지 않은 예외의 hook은 위 #892 조건을 따른다. 문장을 직접 출력하던 자리는 이 규칙으로 바꿨다.
  - 직접 연결: `scripts/`는 `psycopg2.connect`를 부르지 않는다. 그 오류 문장은 DSN의 일부를 옮긴다. 연결은 `normalize_pg_url`을 거친 `create_engine`으로 연다.
  - 적용 자리: `scripts/migrate_sqlite_to_pg.py`의 머리 줄과 엔진 생성 실패, `scripts/migrate_graph_identity.py`의 진단 줄, `SQLStore`의 연결 기록.
  - 범위 밖: `opencrab token issue`와 `opencrab init`이 새 토큰을 한 번 보여 주는 출력은 의도한 기능이다. 명령줄 인자로 준 비밀번호는 셸 기록과 프로세스 목록에 남는다. 접속 문자열은 환경 변수나 환경 파일로 준다.
  - 시험: `tests/test_issue713_url_redaction.py`. 합성 표식으로 비밀번호 있는 URL, 없는 URL, 키-값 DSN, 해석 실패 입력과 해석기 반례를 넣고 출력에 표식이 0번인지 본다. 같은 파일의 대조군이 옛 경로의 누출을 보인다. 잘못된 퍼센트 인코딩(질의의 `dsn=`에 넣은 중첩 DSN 포함)은 `migrate_sqlite_to_pg.py`의 실제 진입점(dry-run 포함), pg 모드 저장소 생성, `opencrab status`, 잡히지 않은 traceback까지 하위 프로세스로 돌려 stdout, stderr와 DEBUG 기록을 함께 검사한다.
- PostgreSQL 저장소 초기화 실패(#908). 그래프와 문서의 초기화, 벡터의 연결과 스키마 준비가 실패하면 기존 경고에 `safe_error_text`의 식별자만 적는다.
  그래프 카탈로그를 읽지 못하면 초기화 성공을 기록하지 않는다. 벡터 표의 기본 키나 차원이 다르면 경고로 처리하지 않고 생성자가 오류를 올린다(#232).
  `tests/test_pg_env.py`에서 연결 실패와 기록을 검사한다. `tests/test_pg_stores_direct.py`에서 실제 표를 검사한다.
- 임베딩 준비와 저장소 초기화 실패 경고(#906): 임베딩 백엔드와 저장소 클라이언트의 문장은 경로, 호스트, 요청 URL을 담을 수 있다. 이 경고는 백엔드의 원문과 추적을 싣지 않는다.
  - 임베딩 실패: 노드와 원문 쓰기의 임베딩 준비 실패, 공유 단위를 쓰지 않는 경로의 벡터 쓰기 실패(`opencrab/ontology/builder.py`, `opencrab/pack/source_writer.py`, `HybridQuery.ingest`), 로컬 GGUF의 유휴 해제 타이머와 `close()` 실패는 `db_errors.redacted_chain_text`(바깥부터 원인까지 예외 형과 위에서 허용한 진단 정보)를 싣는다. 감싼 예외가 많아 형 연쇄가 진단에 필요하다.
  - 초기화 실패: `SqliteVecStore`, 단일 SQLite 인증 저장소 열기의 경고는 #713과 같이 `db_errors.safe_error_text`를 싣는다.
  - 두 요약 함수는 예외를 올리지 않는다. 예외의 속성 읽기가 실패하면 형 이름만 돌려준다. 그래서 요약이 실패 영수증 반환과 예외 변환을 바꾸지 않는다.
  - GGUF 자동 다운로드 실패의 `RuntimeError`는 하위 예외의 형 이름과 수동 안내만 문장에 담는다. 원인은 `from exc` 연쇄로 남는다. 이 예외는 이 패키지가 올리므로 #895 판정이 문장을 응답에 실을 수 있다.
  - 진단: 고정 메시지가 실패 자리를, 형 연쇄가 원인 종류를 보인다. 프레임이 더 필요하면 같은 입력으로 재현한다. 단일 SQLite 인증 저장소 열기 실패는 HTTP 기록에 형 이름, SQLite 오류의 종류와 `reason`만 남는다. 작성된 안내(미승인, 결속 불일치)는 같은 설정으로 CLI를 실행해 본다. 올리는 `SingleFileUnavailableError`의 문장이 그 안내를 담는다.
  - 다른 저장소의 쓰기와 초기화 경고, 청크 적재와 검색 경고에도 위 #909 규칙을 적용한다.
  - 시험: `tests/test_issue906_prepare_warning_redaction.py`.
- fastapi의 자체 기록(#1280): fastapi 0.142부터는 프로세스에 OpenTelemetry 공급자가 있으면 요청마다 span을, 검증 실패와 처리하지 않은 예외마다 기록을 스스로 남긴다. span은 질의 문자열(`?token=`)을, 예외 기록은 정제하지 않은 문장과 추적을 담는다. 두 앱이 쓰는 `RequestContextApp`(`opencrab/request_context.py`)이 둘을 끈다. 측정값(metrics)은 메서드, 방식(scheme), HTTP 판, 라우트의 틀, 상태 코드와 예외의 형 이름만 담으므로 그대로 둔다. 운영자가 따로 거는 계측(Starlette나 `opentelemetry-instrumentation-fastapi`의 미들웨어)은 이 경계 밖이다. 새 HTTP 앱도 이 클래스로 만든다. 시험: `tests/test_issue1280_telemetry.py`.
- 이벤트와 표본의 용량을 제한한다. 초과나 누락이 발생하면 incomplete로 표시한다. 일부만 남은 기록을 완전한 기록으로 게시하거나 재생하지 않는다.
- 기록 게시, 정리 또는 무결성 검증에 실패하면 관측 결과를 성공으로 보고하지 않는다. 원래 제품 작업의 실패와 관측 게시 실패를 구분한다.
- 회전과 보존은 별도 승인된 정책을 따른다. 현재 합성 검색 trace 묶음에 logrotate 적용이 완료됐다고 가정하지 않는다.

## 스키마와 검증

- 기록 스키마에 버전, 소유 식별, 요청과 단계의 연결, 상태 및 불완전 여부를 정의한다. 생산자와 소비자가 기대하는 모드를 명시한다. 일반 기록을 더 엄격한 기록의 성공으로 대신하지 않는다.
- 검증기는 시작과 종료, 부모 범위, 요청과 시도의 연결, 표본의 중복과 누락, 시각 및 분류를 대조한다. 실제 호출이나 독립 관측과 원장을 대조한다. 원장 자신의 목록만으로 완전성을 증명하지 않는다.
- 검증된 기록만 재생한다. 손상, 누락, 게시 실패, 용량 초과와 모드 불일치의 대조군을 확인한다. 저장 무결성과 의미 검증은 각각 확인한다.
- 새 코드나 기존 코드의 관측 경계가 바뀌면 같은 변경에서 이 문서와 해당 스키마, 실행 레시피와 시험을 갱신한다. 변경이 필요 없는 항목은 기존 계약을 확인하고 변경 설명에 근거를 적는다.
