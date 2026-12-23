# #585 팩 계열 지정(`pack_family`)과 팩 수에 따른 질의 지연

이 문서는 #585의 설계와 측정 방법이다. 살아 있는 문서이므로 관측 수치를 적지 않는다. 수치는 날짜를 박은 기록(`docs/records/issue-585-pack-family-2026-12-02.md`)에 둔다.

## 1. 결정

질의가 계열 이름 하나로 같은 계열의 팩 묶음을 지정한다. 묶음은 pack_id 접두 규칙으로 정한다. 계열 이름 `F`의 구성원은 호출자가 읽을 수 있는 팩 가운데 다음 하나를 만족하는 팩이다.

- pack_id가 `F`와 같다.
- pack_id가 `F`로 시작하고 바로 다음 글자가 `-`, `.`, `_` 가운데 하나다.

예를 들어 `conv`는 `conv`, `conv-a`, `conv.b`, `conv_c`를 묶고 `convx`, `conversation-a`는 묶지 않는다. 경계 글자를 두는 이유는 `proj`가 `project-x`를 잡는 오인을 막기 위해서다. 비교는 문자열 그대로 하므로 제목에서 자동 생성한 한글 id도 같은 규칙으로 묶인다. 유니코드 정규화 형태가 다른 이름(NFC와 NFD)은 서로 맞지 않는다. `pack_ids`의 비교도 같다.

메타데이터 태그 방식은 고르지 않았다. 등록부(`packs` 표)에 태그 열이 없고, 매니페스트 `tags`는 매니페스트가 있는 팩에만 있으며 질의 경로에서는 `auto_pack` 점수에만 쓰인다. 접두 규칙은 저장 변경과 쓰기 경로가 필요 없다.

## 2. 계약

- 진입점: MCP `ontology_query`의 `pack_family`, REST `POST /api/query`의 `pack_family`, CLI `opencrab query --pack-family`. 세 진입점은 공유 함수 `opencrab.services.pack_selection.resolve_packs`로 유효 팩 목록을 정한다.
- 권한(#147): 구성원은 호출자의 읽기 범위 집합 안에서만 계산한다. 범위 밖 팩은 같은 접두를 써도 구성원이 되지 않는다. 다른 사용자의 공개 팩은 범위 안에 있으므로 접두가 맞으면 구성원이다.
- 결과 동등: 구성원이 1개 이상인 계열 질의는 같은 구성원을 `pack_ids`로 나열한 질의와 `HybridQuery.query`에 같은 인자를 넘긴다. 그래서 검색 결과가 같다. 응답 크기 예산(#511)은 응답 전체 크기로 꼬리 결과를 덜거나 응답을 `response_too_large` 오류로 바꾼다. 예산 경계에서는 계열 응답에 더한 `pack_family` 키의 크기만큼 처리가 달라질 수 있다.
- `pack_ids`와 함께 주면 두 목록의 합집합을 검색한다. 범위 밖 `pack_ids` 값의 경고는 종전과 같다.
- 빈 계열: 구성원이 0개이면 경고(`pack_family matched no packs you can read`)를 붙인다. `pack_ids`도 없거나 범위 밖 값만 있으면 아무 팩도 검색하지 않는다. 이는 `pack_ids=[]`나 생략(읽기 범위 전체)과 다른 계약이다. 구성원이 0개이면 REST의 키워드 폴백(기본 결과가 비면 읽기 범위 전체를 키워드 검색)도 돌지 않는다. 읽을 수 있는 `pack_ids`를 함께 주어도 같다. 계열을 준 호출자는 검색을 좁히려 했기 때문이다. 구성원이 있으면 폴백은 같은 팩의 `pack_ids` 요청과 같이 돈다.
- 범위 밖 팩의 영향: 구성원과 선택 경고는 범위 안만 보고 정한다. 그래서 다른 사용자의 비공개 팩이 있든 없든 `pack_filter`와 결과 노드 집합이 같다. 결과 점수와 키워드 색인 상태 경고는 같은 팩의 `pack_ids` 질의와 같은 규칙을 쓴다. 노드 BM25 레그의 점수 통계와 pending 경고는 요청 팩 범위로 계산한다(#781, `docs/issue-781-bm25-scope-stats.md`). SQLite FTS 레그의 점수는 아직 표 전체 통계를 쓴다(#814).
- `auto_pack`: 계열을 주면 구성원이 0개여도 명시 지정으로 친다. `auto_pack`은 꺼지고 경고(`pack_family provided; ignoring auto_pack`)가 붙는다.
- 입력: 생략과 명시적 `null`은 같다. 그 밖의 값은 비어 있지 않은 문자열이어야 하고 끝 글자가 `-`, `.`, `_`가 아니어야 한다. 위반이면 검색하지 않는다. MCP는 `{"error": ...}`를 돌려주고 billing 기록을 남기지 않는다. REST는 422, CLI는 사용법 오류(종료 코드 2)다.
- 응답: 계열을 주지 않은 질의의 응답은 종전과 같다. 계열을 주면 `pack_filter`에 `pack_family` 키가 더해진다. MCP는 `include_pack_provenance=True`일 때만 `pack_filter`를 낸다. CLI는 `--json-envelope`의 `pack_filter`에 키를 더하고 경고는 표준 오류로 낸다.
- 목록 도구: `ontology_list_nodes`와 `ontology_list_edges`는 #779에서 같은 규칙의 `pack_family`를 받는다(`docs/mcp-tool-catalog.md`).
- 범위 밖: 다중 팩 실행 방식(팩별 KNN 병합, 상한, 병렬화)의 변경.

시험: `tests/test_pack_family_585.py`.

## 3. 측정 방법

스크립트는 `scripts/qa/bench_pack_family.py`다. 지정한 폴더 안에 실제 로컬 저장소(등록부, 그래프, 문서, sqlite-vec)를 만들고 그 폴더만 연다. 라이브 데이터는 쓰지 않는다.

- 데이터: 사용자 하나가 계열 `fam`의 팩 N개를 갖고 노드 수 고정 총량을 팩마다 고르게 나눈다. 그래서 팩 수와 팩당 크기가 함께 변한다. 대조군으로 다른 사용자가 같은 접두의 비공개 팩 `fam-ctrl`을 갖는다. 임베딩은 문장에서 정해지는 1024차원 의사 난수 벡터다.
- 형태: `ontology_query(pack_family="fam")`, `ontology_query(pack_ids=<구성원 전부>)`, `ontology_list_nodes()`(읽기 범위 전체). 질문 다섯 개마다 준비 실행 뒤 반복해 재고 중앙값과 최댓값을 낸다. 계열 질의와 `pack_ids` 질의는 번갈아 부른다.
- 함께 내는 판정: 두 질의의 `results`가 같은지, 결과가 비어 있지 않은지, 대조군 팩의 노드가 결과와 목록에 없는지, 대조군 팩이 소유자의 같은 계열 질의에는 들어가는지(양성 대조).

재현 명령(팩 수 `N`과 노드 총량 `M`):

```bash
python scripts/qa/bench_pack_family.py build <합성 DB 폴더> N M
python scripts/qa/bench_pack_family.py measure <합성 DB 폴더> <결과 JSON>
```

운영 장치에서는 무거운 작업 래퍼로 한 번에 하나씩 돌린다. 측정 조건과 결과 해석은 날짜 기록에 있다.
