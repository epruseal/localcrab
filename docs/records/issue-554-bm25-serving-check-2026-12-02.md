# #554 노드 BM25 색인의 검색 시 정합 점검: 검증 기록 (2026-12-02)

설계는 `docs/issue-554-bm25-serving-check.md`다. 이 기록은 설계가 인용하는 측정과 판정을 날짜와 함께 남긴다. 수치는 그날의 관측이며 기준으로 쓰지 않는다. 라이브 데이터는 읽지 않았다. 모든 값은 합성 코퍼스에서 나왔다. 측정 장치는 aarch64 4코어, SQLite 3.46.1, Python 3.13.5다. 무거운 실행은 저장소 공유 래퍼(주소공간 2GiB 상한)로 하나씩 돌렸다.

## 1. 결론

- 이슈의 두 경우가 수정 뒤 명시 오류로 바뀌었다. 장애 주입 하네스 S1에서 E2a와 E3i는 base에서 `silent_partial`, head에서 `explicit_error`다(3절).
- 40만 노드 합성 색인에서 점검을 켠 BM25 레그의 warm p95는 레그 요구치 500ms보다 한참 아래다(4절). 점검 단독 비용은 p95 수십 ms다.
- 킬 스위치를 켜면 측정 스크립트가 DB 경로가 꺼졌다는 메시지와 종료 코드 1로 멈춘다(4.3절).

## 2. 시험

- 수정 전 코드(구현 전 worktree)에서 `test_damaged_ready_index_reports_unavailable`의 여섯 매개변수가 모두 실행 중 저장소의 첫 단일 검색 단언에서 실패했다. 실패 원문은 경고 없이 정답 `gold`를 포함한 결과가 돌아온 모습이다. 대조군 `test_serving_check_stays_quiet_across_normal_index_states`는 수정 전에도 통과했다.
- 수정 뒤 노드 BM25 색인, 캐시, 가지치기, 단일 파일 저장소 계열의 관련 시험 파일 열 개가 실패 0으로 통과했다.
- 역변이: 아래 열 변이를 폐기용 사본에서 하나씩 넣고 해당 시험을 돌렸다. 열 개 모두 시험이 실패했다(생존 0). 복구 뒤 같은 시험은 다시 통과했다.
  - 조건 다섯을 하나씩 끈 변이(stats 행, docs 행 수, docsize 행 수, 어휘 비어 있음, `doc_nodes` 행 수)
  - pending 여부를 무시하고 `doc_nodes` 행 수를 늘 비교하는 변이(대조군이 실패)
  - 점검 결과를 무시하는 변이
  - 통과 표지가 새 DB 버전까지 살아남는 변이
  - 통과 표지를 재사용하지 않는 변이(#667 warm 질의 음성 대조가 실패)
  - #567 가지치기 시험의 채움 행을 뺀 변이

## 3. 장애 주입 하네스 (S1, 시드 542, 노드 20150, 질의 48)

명령: `scripts/search_faults.py run --corpus <S1 코퍼스> --work <작업 폴더> --run-root <실행 폴더> --out <보고서> --scenarios <E2a 또는 E3>`. base는 같은 날의 `main`, head는 이 변경이다. 두 보고서 모두 `verdict: COMPLETE`였다.

| 단계 | base | head |
|---|---|---|
| E2a 구조 레코드 손상 | `silent_partial` | `explicit_error`. 질의 45개 모두 `BM25 coverage unavailable`. 로그는 "FTS vocabulary empty while stats total_len is ..."를 남겼다. |
| E3i 정답의 색인 항목 삭제 | `silent_partial`. `exact-recent-0`의 BM25가 `pass`에서 `partial_silent`로 바뀌고 경고가 없었다. | `explicit_error`. 로그는 "index rows ... differ from stats doc_count ..."를 남겼다. |
| E3ii 금지 문서의 색인 `pack_id` 변경 | `silent_partial`. 누출은 없었지만 흔한 용어 질의 둘의 경고 없는 결과가 오라클과 달랐다. | 값 없음. 아래 참고. |
| 복구(`drop --yes`, `status`, `backfill`, `verify`) | 성립 | 성립. 복구 뒤 DB 결과가 오라클과 같았다. |

- 두 쪽 모두 verify CLI가 종료 코드 1로 손상을 보고했다(E2a: `mismatched_terms`, E3: `missing`, `mismatched_meta`, `stats_ok` false).
- 하네스의 E3는 E3i와 E3ii를 같은 사본에 차례로 넣는다. head에서는 E3i가 남긴 행 수 불일치 때문에 E3ii 단계의 질의도 모두 unavailable 경고를 냈다. 그래서 head의 E3ii 결과는 이 점검이 E3ii를 잡았다는 증거가 아니다. E3ii처럼 행 수를 바꾸지 않는 제자리 변경은 이 점검의 범위 밖이다(설계 8절). 그 후속은 #754가 다룬다.
- 하네스 프로세스의 표본 peak RSS는 head 실행에서 약 249MiB였다.

## 4. 비용 (합성 40만 노드)

명령: `scripts/bm25_serving_check_cost.py --db <사본> --build 400000`으로 한 번 만든 뒤 `--db <사본>`으로 잰다(반복 20). 레그는 `HybridQuery._bm25_search_with_warnings`이고 BM25 limit는 60이다(요청 limit 10의 질의 프로필).

### 4.1 점검 단독

| 연결 | 표본 | p50 | p95 | max |
|---|---|---|---|---|
| 같은 연결, 반복 | 100 | 30.3ms | 36.7ms | 291.9ms |
| 새 연결 | 20 | 29.9ms | 39.2ms | 41.2ms |

### 4.2 BM25 레그 warm 지연 (켠 모드와 끈 모드를 번갈아 잼)

| 모드 | 표본 | p50 | p95 | max |
|---|---|---|---|---|
| 점검 켬 | 200 | 46.2ms | 114.2ms | 152.6ms |
| 점검을 빈 함수로 바꿈 | 200 | 44.9ms | 120.9ms | 133.3ms |

- 측정 중에는 쓰기가 없어 켠 모드는 대부분 세대의 통과 표지로 점검을 건너뛴다. 쓰기가 잦아 검색마다 점검하는 최악의 경우는 레그 p95에 점검 단독 p95를 더한 약 158ms로 본다. 이 값도 레그 요구치 500ms 아래다.
- 질의별 p95가 가장 큰 질의는 세 용어 질의(`w1 건축 w2`)로 켠 모드 138.5ms, 끈 모드 130.5ms였다.

### 4.3 킬 스위치

`OPENCRAB_BM25_DB_INDEX=0`으로 같은 명령을 돌리면 스크립트가 "the DB index path is off for 'w17' (kill switch or not ready)"를 내고 종료 코드 1로 멈췄다. 메모리 경로의 지연을 DB 경로의 값으로 기록하지 않는다.
