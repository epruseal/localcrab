# #416 판정 키 중복 행의 진단과 복구

## 무엇이 문제인가

JSON 속성 텍스트의 한 객체에 같은 키가 두 번 나오면 SQLite `json_extract`는 첫 값을, 파이썬
`json.loads`는 마지막 값을 읽는다. 엄격 디코드는 그 행을 손상으로 본다. 소유를 SQL로 고르고
파이썬으로 다시 판정하는 경로는 이런 행을 서로 다른 팩에 귀속할 수 있다.

- 쓰기 차단: `dump_props`(`opencrab/stores/_json.py`)는 직렬화 결과를 다시 디코드해, 한 객체에 같은
  키 이름이 두 번 나오면 `ValueError`를 낸다. 문서와 그래프 저장소의 쓰기는 모두 이 함수를 거친다.
- 남는 경로: 원시 SQL로 고친 행, 다른 DB에서 원문 열을 그대로 복사한 행, 이 차단 전에 쓴 행.
  이런 행은 아래 진단으로 찾는다.

## 진단

```bash
opencrab packs owner-key-audit            # 행 목록 전체
opencrab packs owner-key-audit --limit 20 # 표마다 20행까지, 건수는 전체
```

- 판정 키: `pack_id`, `source`, `source_id`, `space`, `created_by`. SQL이 팩 선별, 주소, 앵커 판정에
  읽는 최상위 키다. 중첩 객체의 중복과 다른 키의 중복은 세지 않는다.
- 대상 표: `graph_nodes.properties`, `graph_edges.properties`, `doc_nodes.properties`,
  `doc_sources.metadata`.
- 해당 행은 그 키를 SQL과 파이썬이 다르게 읽을 수 있는 행이다. 실제로 소유가 갈렸는지는 그 키를
  읽는 소비자에 달려 있다.
- 판정은 SQLite가 읽는 대로 한다. SQLite가 파싱하지 못하는 행은 `unreadable` 수로만 센다.
- 출력 JSON의 행마다 `rowid`, 표의 전체 키 열(`key`), 키별 출현 수(`counts`)가 있다.
- 종료 코드: 0 정상(또는 pg, docker 모드라 해당 없음), 3 해당 행 있음, 1 표 하나라도 실패하거나
  실행이 끊김(해당 행이 있어도 1).
- 행을 바꾸지 않는다. 서비스가 도는 중에도 실행할 수 있다.
  - 단일 파일 모드: 팩토리 그래프 스토어로 연다. 그래서 세대 결속 검사를 거친다. 서비스 시작과 같은
    스키마 초기화도 거치므로 그래프 표가 없는 DB에는 빈 그래프 표가 생긴다. 쓰기 작업이 부트스트랩
    잠금을 오래 쥐고 있으면 기다리다 실패할 수 있다(종료 1).
  - 다섯 파일 모드: `graph.db`와 `doc_store.db`를 `mode=ro`로 연다. WAL DB에는 `-wal`, `-shm` 곁파일이
    생길 수 있다.
- 스캔은 시점 일관 스냅샷이 아니다. 실행 중에 바뀐 행은 놓치거나 두 번 볼 수 있다.

## 복구

1. 쓰기 작성자를 모두 멈춘다(서비스 매니저로 정지).
2. 멈춘 상태에서 백업한다(`docs/live-backup.md`). 멈추기 전에 백업하면 그 사이의 쓰기를 복원에서 잃는다.
3. 진단을 실행해 종료 코드 3과 행 목록을 확인한다.
4. 행마다 판정 키별로 남길 값을 정한다. `space`는 같은 행의 주소 열(그래프 노드의 `space_id`, 문서
   노드의 `space`)과 같은 값을 고른다. 열과 다른 값을 남기면 열을 읽는 SQL과 속성을 읽는 SQL이 다시
   갈린다.
5. 행마다 SQL 한 문장을 실행한다. 판정 키를 출현 수만큼 지운 뒤 고른 값을 넣는다. `json_remove`는 첫
   출현만 지우므로 출현 수만큼 겹쳐 쓴다. 조건에는 `rowid`와 전체 키 열을 함께 써서 한 행만 고친다.
   아래는 `pack_id`가 두 번 나오는 그래프 노드의 예다.

   ```sql
   UPDATE graph_nodes
      SET properties = json_set(json_remove(json_remove(properties, '$.pack_id'), '$.pack_id'),
                                '$.pack_id', '<남길 값>')
    WHERE rowid = <rowid> AND node_type = '<node_type>' AND node_id = '<node_id>'
      AND json_valid(properties) = 1 AND instr(CAST(properties AS BLOB), x'00') = 0;
   ```

   표준 JSON 행에서 이 방식은 이스케이프로 쓴 키도 하나만 남기고 다른 키의 값을 보존한다. 키 순서는
   바뀐다. 마지막 줄의 조건은 JSON5 텍스트와 NUL 뒤에 꼬리가 있는 텍스트를 거른다. 이 SQL은 그런 행에서
   다른 값을 바꾸거나 꼬리를 버린다. 갱신 행 수가 0이면 그 행은 원문(`hex(properties)`)을 읽고 값
   전체를 표준 JSON으로 다시 써서 고친다.
6. 진단을 다시 실행해 종료 코드 0을 확인한다.
7. 고친 행에 고른 값이 남았는지, 다른 행이 그대로인지 확인한 뒤 서비스를 다시 시작한다.

## 한계

- SQLite 하한 버전(3.24.0)의 `json_each`는 키의 이스케이프 NUL에서 디코드를 멈춘다(소스 판독). 그런
  키는 앞부분이 같은 판정 키와 같게 세어질 수 있다.
- 같은 구버전의 JSON 경로(`$.pack_id`)는 키를 원문 그대로 비교한다(소스 판독). 그래서 이스케이프로 쓴
  키는 복구 SQL이 지우지 못하고 중복이 남을 수 있다. 복구 뒤 재진단(6단계)이 이 경우를 종료 코드 3으로
  알린다. 복구는 이 문서가 확인한 SQLite 3.46.1 이상에서 실행한다.
- 벡터 메타데이터는 대상이 아니다. SQLite 벡터 스토어의 소유는 전용 `pack_id` 열이 정한다.
