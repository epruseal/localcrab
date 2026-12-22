# MCP legacy 경로 유지 결정 (#136 D절, #251)

`docs/mcp-protocol-compat.md`는 서버가 지금 무엇을 서빙하는지 적는다. 이 문서는 legacy 세대를 왜 남기는지와 무엇이 남는지를 적는다.

**결정: legacy 경로를 유지한다(#251).** 지금 쓰는 소비자가 이 경로를 쓴다(2절). `tools/call`의 형상 검증은 두 세대가 이미 같은 검증기를 쓰므로 legacy를 남겨도 검증이 약해지지 않는다(3절). 제거하지 않으므로 제거 시점을 재는 계측도 만들지 않는다(#263). 제거가 필요해지면 새 이슈로 시작한다(5절).

## 1. legacy 표면

legacy 표면은 **era 판정 규칙**이 정한다. 아래 표는 그 규칙에 드는 표면을 이름으로 보인 것이다. 판정이 갈리는 지점은 **표식의 형태**이지 표면 이름이 아니다. 규칙의 정본은 `docs/mcp-protocol-compat.md`의 era 모델이다.

| 표면 | 내용 |
|---|---|
| `initialize` / `notifications/initialized` | handshake 로 세션 의미를 협상. 지원 legacy 버전은 echo, 부재는 `2024-11-05` fallback, 미지·modern 전용 버전은 최신 legacy 제시 |
| `ping` | modern 에서 제거된 메서드 |
| **modern 표식이 없는** `tools/list` / `tools/call` | `params._meta` 가 **아예 없는** 경우와 **dict 이지만 `io.modelcontextprotocol/protocolVersion` 키가 없는** 경우를 **모두** 포함한다. 반면 `_meta` 가 present 이고 **비-dict**(JSON `null` 포함)이면 **legacy 가 아니다** — malformed 한 modern 표식으로 보아 modern 경로에서 거부한다 |
| JSON-RPC 배치 배열 | legacy 전용 LocalCrab 확장 (2026-07-28 은 POST 당 요청 1건) |

## 2. 소비자

"근거"에는 이 저장소에서 확인할 수 있는 것만 적는다. 저장소 밖 소비자의 소스는 여기에 없으므로 **미관측**으로 적는다.

| 소비자 | 쓰는 legacy 표면 | 근거 |
|---|---|---|
| claude.ai 커넥터 | `initialize` handshake와 쿼리 토큰 | 미관측. `docs/mcp-protocol-compat.md`의 매트릭스에 관측 사실만 있다 |
| Claude Code / Claude Desktop / Cursor | `initialize` handshake, 일부는 legacy `MCP-Protocol-Version` 헤더 동반 | 미관측. 같은 매트릭스 |
| OpenClaw 호스트 (agent-plugin 번들) | `initialize` echo | `docs/agent-plugin-compatibility.md`의 호스트별 표가 정본이다 |
| 대화 reingest hook (`lc_call`) | `_meta`와 MCP 헤더가 없는 legacy `tools/call`. `initialize`를 먼저 보내는지는 확정하지 못했다 | 미관측. `docs/mcp-protocol-compat.md`는 보내지 않는다고 적고 `docs/ingestion-via-mcp-plan.md`는 handshake를 구현한다고 적는다. 서버는 두 형태를 모두 받는다 |
| 로더 계획의 JSON-RPC 배치 | 배치 배열 | `docs/ingestion-via-mcp-plan.md` (계획 단계, 구현 코드 없음) |
| 저장소 소유 CI 참조 클라이언트 | `initialize`, `tools/list`, `tools/call`, `_meta` 없음 | `packaging/agent-plugin/tools/refclient.py`. 런타임 wheel에는 들어가지 않는다 |
| 저장소 소유 e2e 사후 조회 | stdio의 `initialize`, `notifications/initialized`, `tools/call`, `_meta` 없음 | `packaging/agent-plugin/tools/openclaw_e2e.py` |
| 전환 뒤 읽기 검증 도구 | `_meta` 없는 HTTP `tools/call` | `scripts/check_read_endpoints.py` |
| 계약 테스트 | 전 표면 | `tests/`. legacy 계약을 고정하는 파일과 다른 관심사를 검사하며 legacy 형상을 쓰는 파일이 섞여 있다 |

`apps/api`는 같은 `mcp_router()`를 마운트하는 서버이고 `apps/web`에는 MCP JSON-RPC 호출자가 없다.

### 재현 (표를 다시 확인하는 방법)

```bash
# 저장소 안에서 JSON-RPC 요청을 조립해 보내는 코드 (서버 측 응답 조립과 구분된다)
grep -rn '"jsonrpc".*"method"' --include='*.py' opencrab apps scripts packaging
# initialize / ping 표면을 쓰는 테스트 파일
grep -rln '"method": "initialize"\|"method": "ping"' tests/
```

## 3. 두 세대의 남은 차이

legacy `tools/call`은 #251부터 modern과 같은 검증기(`opencrab/mcp/protocol.py`의 `validate_tools_call_params`)를 거친다. 비문자열 `name`, truthy 비객체 `arguments`, 비객체 `params`는 도구를 부르기 전에 -32602로 거부한다. 이 검증을 맞출 때 일부러 남긴 차이는 다음 둘이다.

| divergence | 왜 남겼는가 |
|---|---|
| `tools/call` 의 present + **falsy 비객체** `arguments`(`null`/`[]`/`0`/`0.0`/`false`/`""`)를 `{}` 로 정규화해 도구를 실행 | **오늘 도구가 실제로 실행되는 입력**이다. 선택적 필드를 JSON null 로 직렬화하는 클라이언트가 낼 수 있는 형상이고 현재 성공하므로, 거부하면 동작하던 호출이 깨진다. 정합의 안전 규칙("도구를 실행시키던 입력은 하나도 바꾸지 않는다")이 여기서 멈추게 한다 |
| `tools/list` 의 `cursor` 무시 (modern 은 -32602) | #251 이 지목한 name/arguments 축이 아니다 |

성공 결과의 응답 봉투(modern 필드 없음, `isError` 없음)는 #136 이 바이트 호환으로 고정했고 그대로다. 예외는 실패 결과다. 도구 예외, 최상위 `{"error": ...}` 반환(#694)과 `pack_ingest`의 최상위 `status: "partial"` 결과(#446)는 modern과 같은 판정으로 `isError: true`를 더한다. 일부만 저장한 `pack_create`(#928)와 `harness_promotion_apply`(#613)는 최상위 `error`를 실으므로 여기에 든다. 서버는 도구가 돌려준 content를 그대로 두고 이 필드 하나만 더한다. 규칙은 `docs/mcp-protocol-compat.md`의 "legacy 경로 계약"이 정한다. partial 결과의 `retryable`과 `reject_codes` 규칙은 `docs/mcp-protocol-compat.md`의 "pack_ingest partial 결과의 retryable 표"가 정한다.

### 재현

```bash
.venv/bin/pytest tests/test_mcp_legacy_call_shape.py tests/test_mcp_protocol_2026.py tests/test_issue694_tools_call_is_error.py -q
```

## 4. modern-only 설정과 되돌리기

`MCP_PROTOCOL_VERSIONS`에 modern 버전만 적으면 legacy 경로가 꺼진다. 값을 비우고 재기동하면 기본값(전체 버전)으로 돌아간다. 코드를 되돌릴 필요가 없다. 기본 배포는 이 값을 비워 둔다.

### 재현 (레버가 작동하는지 확인)

```bash
# modern-only 와 dual 구성의 계약 분리
.venv/bin/pytest tests/test_http_app_modern_only.py -q

# 구성 파싱 자체 (미지 버전과 구분자만 있는 값은 기동 거부)
.venv/bin/python -c "
from opencrab.mcp.protocol import parse_enabled_versions as p
print(p('2026-07-28'))          # modern-only
print(p(None))                  # 전체 (기본값)
"
```

## 5. 제거를 다시 검토할 때

새 이슈로 시작한다. 그때 필요한 사실은 다음과 같다.

- 서버는 legacy 사용을 세지 않는다. 요청별 era 로그도 계수도 없으므로 "아무도 legacy를 쓰지 않는다"를 서버 기록으로 말할 수 없다. 거부는 `handle_request` 앞의 HTTP 계층과 stdio 진입부에서도 일어나므로 게이트 한 곳만 세면 사용을 놓친다. 앞선 조사에서 찾은 거부 지점과 계수 규칙은 #263에 있다.
- 코드를 지우기 전에 4절의 설정으로 modern-only를 먼저 운영한다. 코드를 지우면 이 설정으로 되돌릴 수 없고 재배포가 필요하다.
- 3절의 차이 둘은 legacy 경로와 함께 없어진다. 첫째 차이는 지금 성공하는 호출이 실패로 바뀌는 변경이다.
