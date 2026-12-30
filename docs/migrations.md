# 버전별 마이그레이션 절차

이 문서는 패키지 버전과 저장소 배치의 대응, 버전 규칙, 배치를 바꾸는 이관 절차의 색인이다. 이관 절차는 모두 같은 틀(사전 조건, 정지 범위, 명령, 검증, 롤백)로 적는다. 값(건수, 크기, 소요 시간)은 적지 않는다. 값은 읽는 사람이 각 명령으로 지금 얻는다.

## 목차

1. [버전 규칙](#1-버전-규칙)
2. [버전과 저장소 배치](#2-버전과-저장소-배치)
3. [이관 절차 색인](#3-이관-절차-색인)
4. [0.1.0에서 1.0.0으로 올리기](#4-010에서-100으로-올리기)
5. [다섯 파일에서 단일 파일로](#5-다섯-파일에서-단일-파일로)
6. [Chroma에서 sqlite-vec로](#6-chroma에서-sqlite-vec로)
7. [SQLite에서 PostgreSQL로](#7-sqlite에서-postgresql로)
8. [지운 백엔드에서 SQLite로](#8-지운-백엔드에서-sqlite로)
9. [그 밖의 일회성 스크립트](#9-그-밖의-일회성-스크립트)
10. [배포 절차와 editable 설치](#10-배포-절차와-editable-설치)
11. [판본 쓰기 켜기](#11-판본-쓰기-켜기)
12. [PostgreSQL 판본 설치와 복원](#12-postgresql-판본-설치와-복원)
13. [엣지 팩 색인과 옛 코드로 되돌리기](#13-엣지-팩-색인과-옛-코드로-되돌리기)
14. [1.4.0에서 2.0.0으로 올리기](#14-140에서-200으로-올리기)
15. [원문 변경 기록과 옛 코드로 되돌리기](#15-원문-변경-기록과-옛-코드로-되돌리기)
16. [문서 저장소의 선택 색인](#16-문서-저장소의-선택-색인)
17. [팩 주입 시각 열과 옛 코드로 되돌리기](#17-팩-주입-시각-열과-옛-코드로-되돌리기)
18. [들어오는 엣지 색인](#18-들어오는-엣지-색인)
19. [덜 갖춰진 데이터 폴더의 거부](#19-덜-갖춰진-데이터-폴더의-거부)
20. [스키마 팩의 설치 자리](#20-스키마-팩의-설치-자리)
21. [REST 앱이 읽는 설정 파일](#21-rest-앱이-읽는-설정-파일)
22. [개념으로 저장된 TextUnit 근거](#22-개념으로-저장된-textunit-근거)
23. [새 설치의 단일 파일](#23-새-설치의-단일-파일)
24. [원문과 노드가 같은 id를 쓰는 벡터](#24-원문과-노드가-같은-id를-쓰는-벡터)
25. [있는 폴더를 그 자리에서 단일 파일로](#25-있는-폴더를-그-자리에서-단일-파일로)
26. [옛 감사 행의 정리](#26-옛-감사-행의-정리)
27. [`auto_pack`의 뜻과 기본값](#27-auto_pack의-뜻과-기본값)
28. [벡터 파일의 쪽 지도](#28-벡터-파일의-쪽-지도)
29. [임베딩 모델의 검사](#29-임베딩-모델의-검사)
30. [이름과 본문이 빠진 벡터](#30-이름과-본문이-빠진-벡터)
31. [`%XX`나 `?`가 있는 데이터 폴더](#31-xx나-가-있는-데이터-폴더)
32. [노드 BM25 지연 기록](#32-노드-bm25-지연-기록)
33. [긴 속성이 잘린 노드](#33-긴-속성이-잘린-노드)
34. [U+318D로 이은 낱말의 원문 색인](#34-u318d로-이은-낱말의-원문-색인)

## 1. 버전 규칙

이 저장소의 버전은 [Semantic Versioning 2.0.0](https://semver.org/)을 따른다. 버전은 `MAJOR.MINOR.PATCH`다.

공개 API는 아래 다섯이다. 여기에 속하지 않는 내부 함수와 모듈 구조는 공개 API가 아니므로 버전을 올리지 않고 바꾼다.

| 범위 | 공개 API에 속하는 것 |
|---|---|
| MCP 도구 | 도구 이름, 인자 이름과 형태, 반환 필드, 오류 형태 |
| REST 경로 | 경로, 메서드, 요청과 응답 필드, 인증 규칙 |
| CLI 명령 | `opencrab` 명령과 하위 명령, 옵션 이름, 종료 코드 계약 |
| 설정 키 | 환경변수 이름과 의미, 기본값 |
| 저장소 배치 | 데이터 디렉터리와 PostgreSQL의 파일, 표, 열 구성과 그 의미(2절의 대응표) |

| 올리는 자리 | 기준 |
|---|---|
| MAJOR | 공개 API를 호환되지 않게 바꾼다. 이관 없이는 읽을 수 없게 저장소 배치를 바꾼다 |
| MINOR | 호환되는 기능을 더한다. 기본이 꺼진 새 배치를 더하는 것도 여기에 든다 |
| PATCH | 호환되는 결함 수정만 한다 |

1.0.0은 위 다섯 범위를 공개 API로 선언한 첫 버전이다(SemVer 5항). 이후 공개 API를 지우거나 호환되지 않게 바꾸는 변경은 MAJOR다. 지우기 전에는 MINOR에서 폐기를 예고하고 다음 MAJOR에서 지운다(SemVer 7항). 2.0.0의 저장소 백엔드 제거(#773), `ontology_manifest`의 `rebac` 제거(#1083), `ontology_lever_simulate`의 `confidence` 제거(#1072)는 이 예고를 거치지 않은 예외다. 옛 데이터가 있는 설정은 시작할 때 거부하고 [8절](#8-지운-백엔드에서-sqlite로)로 안내한다.

버전을 정하는 변경은 아래 위치를 한 번에 맞춘다. 맞는지는 이 명령으로 센다.

```bash
grep -rnI --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=tests -e '"version"' -e '^version' -e '__version__' -e 'version=' -e 'mcp_server_version' pyproject.toml opencrab/__init__.py opencrab/config.py apps/api/main.py packaging/agent-plugin/src/plugin.json
```

위 다섯 파일의 값이 모두 같아야 한다. `scripts/localcrab`과 `scripts/localcrab-harness`의 `MCP_SERVER_VERSION` 기본값(`<버전>-localcrab`)도 같은 버전으로 맞춘다. `uv.lock`의 `opencrab` 항목, `.env.example`과 `opencrab/cli.py`의 `MCP_SERVER_VERSION` 예시도 같은 값으로 맞춘다. 별도 패키지(`crabharness/pyproject.toml`, `crabharness/package.json`, `crabharness/worker_runtime/package.json`, `apps/web/package.json`)는 자기 버전을 따로 갖는다. 태그는 `v<버전>` 형식(예: `v1.0.0`)으로 릴리스할 커밋에 붙인다(`docs/agent-plugin-release-policy.md`의 수동 릴리스 절차가 태그를 릴리스할 커밋에 붙이라고 정한다).

## 2. 버전과 저장소 배치

| 패키지 버전 | 저장소 배치 | 선택 설정 |
|---|---|---|
| 0.1.0 | 다섯 파일 배치(`STORAGE_MODE=local`): `graph.db`, `doc_store.db`, `vectors.db`, `opencrab.db`, `billing.db`와 `write.lock`. 벡터가 Chroma이면 `chroma/` 디렉터리가 `vectors.db`를 대신한다. PostgreSQL 통합(`STORAGE_MODE=pg`)과 docker 혼합(`STORAGE_MODE=docker`)도 같은 버전의 배치다 | `VECTOR_BACKEND`, `STORAGE_MODE` |
| 1.0.0 | 위 배치 전부와 단일 파일 배치. 단일 파일 배치는 root 디렉터리 하나에 `single.db`와 `billing.db`가 있다. 기본은 꺼짐이다 | `SINGLE_SQLITE_FILE`(root 안 `single.db`의 절대 경로) |
| 1.4.0 | 위 배치 전부와 판본 배치. 단일 SQLite 파일이나 PostgreSQL에 선택 설치하는 판본 표와 보호 트리거, 판본 읽기와 쓰기 도구, `opencrab versions` 명령, 시점 검색 인자(#839~#882). `opencrab versions install` 계획의 `schema_state`로 판정한다. 구조는 [ARCHITECTURE 14절](./ARCHITECTURE.md#14-판본-저장-구조와-켜짐-판정-839882) | 기본은 꺼짐이다. [11절](#11-판본-쓰기-켜기)과 [12절](#12-postgresql-판본-설치와-복원) 참고 |
| 2.0.0 | `STORAGE_MODE`는 `sqlite`(다섯 파일이나 단일 파일. 2.0.0 앞의 이름은 `local`)와 `pg`(PostgreSQL)뿐이다. `docker`(Neo4j, MongoDB, Chroma HTTP, PostgreSQL)와 `kuzu` 배치, 벡터가 Chroma인 배치(`chroma/`)를 지웠다. 남은 두 배치의 파일과 표는 1.4.0과 같고 `packs`에 열 `ingested_at`이 더 있다([17절](#17-팩-주입-시각-열과-옛-코드로-되돌리기)). 스키마 팩을 설치하면 모든 배치의 데이터 폴더에 `schemas/types/`가 생긴다([20절](#20-스키마-팩의-설치-자리)) | 지운 값은 시작할 때 거부한다. [14절](#14-140에서-200으로-올리기) |

0.1.0 표기 아래에는 여러 커밋이 있었다. 이 표는 배치의 종류만 가른다. 같은 0.1.0 안의 개별 변경(예: 등록부 복구, 백필)은 각 이슈 문서가 다룬다.

### 단일 root와 다섯 파일 디렉터리를 가르는 법

패키지 버전은 어느 데이터 파일에도 기록되지 않는다. `manifest.json`의 `version` 필드는 단일 root 형식의 버전이고 패키지 버전이 아니다. 그래서 데이터 디렉터리가 어느 배치인지는 파일 이름으로 가른다.

| 디렉터리에 있는 것 | 배치 |
|---|---|
| `ledger.json`, `manifest.json`, `marker.json`, `single.db` 넷 | 단일 root. `ledger.json`의 `state`가 `authorized`일 때만 쓰기를 열 수 있다 |
| `graph.db`, `doc_store.db`, `opencrab.db`가 있고 위 넷이 없음 | 다섯 파일 배치 |
| `chroma/` 디렉터리 | 벡터가 Chroma인 다섯 파일 배치. 2.0.0부터 읽지 못한다([6절](#6-chroma에서-sqlite-vec로)). sqlite-vec로 옮긴 뒤 남겨 둔 폴더일 수도 있다 |

2.0.0 뒤의 코드는 `SINGLE_SQLITE_FILE`이 비어 있으면 위 표로 배치를 정한다(#973). 새 설치는 단일 root로 시작한다([23절](#23-새-설치의-단일-파일)). 단일 root로 보는 조건은 `single.db`와 `state`가 `authorized`인 `ledger.json`이 있고 `graph.db`, `doc_store.db`, `opencrab.db`가 없는 것이다. 2.0.0까지의 코드와, 이 조건에 맞지 않는데 `ledger.json`이나 `single.db`가 있는 폴더는 root를 바꾸기 전에 거부된다(`docs/issue-671-single-db-conversion.md` 7.2의 7번). `STORAGE_MODE=pg`의 `claim-data-dir --apply`는 예외다. root에 `write.lock`과 식별자 파일을 만든다. 반대로 다섯 파일 디렉터리에 `SINGLE_SQLITE_FILE`을 설정하면 결속 검증에서 거부된다.

### 3.0.0에서 지원이 끝나는 배치

2.1.0은 서버 시작과 `opencrab status`에서 해당 배치를 한 문장으로 예고한다. 다섯 파일로 시작한 `opencrab init`도 배치를 알린다. stdio와 CLI는 표준 오류를 쓰고 HTTP와 REST는 경고를 기록한다. 예고는 시작을 막지 않는다. 자료를 자동으로 옮기거나 지우지 않는다.

3.0.0에서는 단일 SQLite와 PostgreSQL 통합 구성을 지원한다. 다섯 파일 폴더를 서비스에서 열 수 없어도 `opencrab storage import`와 옛 백업 세트 검증은 남는다. 저장소와 관계없이 Windows 직접 실행 지원이 끝난다. WSL의 Linux 등 다른 OS에서 실행한다.

먼저 서비스를 멈춘다. 원본과 설정을 모두 백업한다. 두 저장소를 섞어 쓰면 양쪽을 같은 시점에 백업한다. 되돌릴 때는 2.x를 쓴다. 원본에 없는 이관 뒤의 쓰기는 따로 보존한다.

| 현재 배치 | 옮기는 방법 | 되돌리는 방법 |
|---|---|---|
| 다섯 파일과 sqlite-vec | 하드 링크를 지원하는 파일 시스템에서 [25절](#25-있는-폴더를-그-자리에서-단일-파일로)의 `opencrab storage import`로 확인하고 `opencrab storage import --apply`로 합친다. 하드 링크를 쓸 수 없으면 먼저 지원하는 곳에 백업을 복원한다 | `opencrab storage import --undo`로 확인하고 `opencrab storage import --undo --apply`로 옛 파일을 되돌린다 |
| `STORAGE_MODE=sqlite`, `VECTOR_BACKEND=pgvector` | 새 PostgreSQL을 가리키도록 `POSTGRES_URL`을 바꾼다. `python scripts/migrate_sqlite_to_pg.py --only sql --dry-run`으로 확인하고 `--dry-run`을 `--verify`로 바꿔 등록부를 복사한다. [7절](#그래프는-옮기지-않고-팩을-다시-적재한다)에 따라 팩 원본에서 그래프, 문서와 벡터를 다시 만든다. 원본이 없는 자료는 이 방법으로 옮길 수 없다 | 원래 `POSTGRES_URL`과 데이터 폴더를 복원하고 `STORAGE_MODE=sqlite VECTOR_BACKEND=pgvector opencrab status`로 확인한다 |
| `STORAGE_MODE=pg`, `VECTOR_BACKEND=sqlite-vec` | `LOCAL_DATA_DIR`에 `VECTOR_DB_FILE`이 있으면 아래 명령으로 벡터만 복사한다. 다른 DB 파일은 필요 없다. 벡터를 쓴 적이 없으면 `VECTOR_BACKEND=pgvector`로 바꾼다. 있던 파일이 없어졌으면 백업부터 확인한다 | 같은 폴더에서 `VECTOR_BACKEND=sqlite-vec`로 되돌리고 `opencrab status`로 확인한다 |
| 노드 키가 `(node_type, node_id)`인 SQLite 또는 PostgreSQL 그래프 | 3.0.0에서 읽기도 끝난다. 이미 단일 파일이면 [5절](#이미-합친-단일-파일에-복합-키-그래프가-있을-때)을 따른다. 그 밖에는 아래 그래프 이관을 다른 이관보다 먼저 한다. 이관 스크립트는 3.0.0에도 남는다 | 역변환 명령은 없다. 아래 절차로 백업을 복원한다 |

#### PostgreSQL에 벡터만 추가하기

기존 `POSTGRES_URL`과 `LOCAL_DATA_DIR`을 유지한다. pgvector 확장이 필요하다. 판본 표가 있는 대상은 이 도구가 거부한다. `EMBED_COLLECTION`은 새 표 이름을 쓴다. 기존 표와 원본의 행 수가 같고 0보다 크면 복사를 건너뛴다. 서비스 설정의 `EMBED_COLLECTION`에도 이관 명령과 같은 이름을 적는다. 셸에서만 바꾸면 서비스가 기본 이름의 빈 표를 열 수 있다.

```bash
python scripts/migrate_sqlite_to_pg.py --only vector --dry-run
python scripts/migrate_sqlite_to_pg.py --only vector --verify
```

행 수가 맞으면 서비스 설정을 `VECTOR_BACKEND=pgvector`로 바꾼다. `opencrab status`와 같은 질의의 검색 결과로 확인한 뒤 쓰기를 재개한다. 되돌릴 때는 기존 벡터 파일과 설정을 함께 쓴다.

#### 복합 키 그래프 이관

아래 예의 `backend`는 SQLite면 `sqlite`, PostgreSQL이면 `pg`다. PostgreSQL은 환경 변수 `POSTGRES_URL`을 설정한다. 먼저 계획을 만든다.

```bash
python scripts/migrate_graph_identity.py --backend "$backend" --plan-out graph.plan
```

`duplicate bare node id requires explicit mapping`으로 멈추면 표준 오류의 `# duplicate_node=` 뒤에 나온 JSON을 확인한다. 각 줄에 `source`의 `node_type`과 `node_id`, 그리고 `source_digest`가 있다. [매핑 형식](./ARCHITECTURE.md#41-전역-노드-id-이관)에 따라 같은 id를 쓰는 노드를 **모두** 매핑 파일에 적는다. `--mapping-file mapping.json`을 위 명령에 추가해 계획을 다시 만든다.

계획의 충돌과 손실을 확인한다. 계획에 나온 `source_fingerprint`를 `fingerprint`에 넣는다. 새 요청 이름을 `request_id`에 넣는다. 검증한 백업 파일 경로를 `backup`에, 그 파일의 SHA-256을 `digest`에 넣는다.

```bash
python scripts/migrate_graph_identity.py --backend "$backend" --apply \
  --request-id "$request_id" --source-fingerprint "$fingerprint" --plan-file graph.plan \
  --backup-path "$backup" --backup-sha256 "$digest"
opencrab status
```

영수증과 실제 노드 및 엣지를 계획과 대조한다. 복원할 때는 빈 대상에 되돌린 뒤 서비스 설정을 그쪽으로 바꾼다. SQLite는 `python -m opencrab.stores.backup --verify "$set_dir"`로 세트를 검증하고 [복원 절차](./live-backup.md#복원)를 따른다. PostgreSQL의 `pg_dump -Fc` 백업은 `pg_restore --exit-on-error --dbname="$empty_db" "$backup"`으로 복원한다.

## 3. 이관 절차 색인

| 절차 | 바꾸는 것 | 절 |
|---|---|---|
| 0.1.0에서 1.0.0 | 코드와 설치 메타데이터. 배치는 그대로 | 4 |
| 다섯 파일에서 단일 파일 | 데이터 디렉터리를 단일 root로. 25절은 같은 폴더에서 명령 하나로, 5절은 새 폴더에 게시하고 승인해서 바꾼다 | 25, 5 |
| Chroma에서 sqlite-vec | 벡터 저장소. 2.0.0 전의 코드로 옮긴다 | 6 |
| SQLite에서 PostgreSQL | 문서, SQL, 벡터 저장소(그래프는 팩을 다시 적재한다) | 7 |
| 지운 백엔드에서 SQLite | Neo4j, MongoDB, Chroma HTTP, Kuzu의 데이터를 로컬 SQLite로 | 8 |
| 판본 쓰기 켜기 | 단일 SQLite의 판본 표, 트리거, `packs.member_gen`과 적재 기록 표 | 11 |
| PostgreSQL 판본 설치와 복원 | 판본 표와 보호 트리거, 등록부 세대 열과 적재 기록 표 | 12 |
| 엣지 팩 색인과 옛 코드로 되돌리기 | SQLite 그래프 저장소의 선택 색인 하나. 명령 없이 첫 그래프 쓰기가 만든다 | 13 |
| 1.4.0에서 2.0.0 | 코드와 설정값. 남은 배치는 그대로 | 14 |
| 원문 변경 기록과 옛 코드로 되돌리기 | SQLite 문서 저장소의 표 하나와 트리거 셋. 명령 없이 첫 원문 저장이 만든다 | 15 |
| 문서 저장소의 선택 색인 | 팩과 사용자의 문서 조회에 쓰는 선택 색인 여섯. 운영자의 명령이 만들고 지운다 | 16 |
| 팩 주입 시각 열 | 팩 등록부의 열 하나. 명령 없이 새 코드가 저장소를 열 때 더한다 | 17 |
| 들어오는 엣지 색인 | 그래프 저장소의 선택 색인 하나. 운영자의 명령이 만들고 지운다 | 18 |
| 덜 갖춰진 데이터 폴더의 거부 | 없음. 다섯 파일 배치에서 사용자나 저장소 파일이 없는 폴더로 시작하지 않는다 | 19 |
| 스키마 팩의 설치 자리 | 설치한 유형의 YAML 파일. 데이터 폴더의 `schemas/types/`에 다시 설치한다 | 20 |
| 옛 감사 행의 정리 | 감사 기록의 행. 운영자의 명령이 지운다. 배치는 그대로다 | 26 |
| 벡터 파일의 쪽 지도 | 벡터 표가 든 SQLite 파일의 설정 하나. 하지 않아도 답은 같고 느릴 뿐이다 | 28 |

모든 절차는 이 틀을 따른다. 틀에 없는 항목은 각 절에서 따로 적는다.

- 사전 조건: 시작 전에 참이어야 하는 것.
- 정지 범위: 멈춰야 하는 프로세스. 멈추지 않아도 되는 것은 그렇게 적는다.
- 명령: 한 줄에 단순 명령 하나.
- 검증: 이관이 끝났다는 증거를 얻는 방법. 모든 절차의 읽기 검증은 `scripts/check_read_endpoints.py`를 같이 쓴다.
- 롤백: 되돌리는 방법과 되돌릴 수 없는 시점.

명령은 설정을 환경변수와 env 파일에서 읽는다. env 파일은 `LOCALCRAB_ENV_FILE`(기본 `~/.openclaw/localcrab-kure.env`)과 현재 디렉터리의 `.env`다. 환경변수가 env 파일보다 우선한다. 복원 사본, 시험 root, 복원한 PostgreSQL DB처럼 운영과 다른 대상에 명령을 쓸 때는 두 env 파일을 모두 막고 대상 설정을 모두 환경변수로 준다. `.env`가 없는 빈 디렉터리에서 실행한다. 막지 않으면 빠뜨린 설정(`SINGLE_SQLITE_FILE`, `POSTGRES_URL` 등)에 운영 값이 들어간다. 적용 명령 전에 대상 설정 값(`SINGLE_SQLITE_FILE`, `POSTGRES_URL`의 DB 이름)을 확인한다.

```bash
mkdir -p <빈 작업 디렉터리>
cd <빈 작업 디렉터리>
export LOCALCRAB_ENV_FILE=/dev/null
```

데이터를 쓰는 명령(판본 기록, 적재, 이관과 MCP 쓰기)은 쓰기 잠금 `write.lock`을 환경변수 `LOCAL_DATA_DIR`의 디렉터리에 둔다. 이 환경변수가 없으면 설정(env 파일 포함)의 `LOCAL_DATA_DIR`을 쓰고, 그것도 없으면 기본 경로(`~/.local/share/localcrab`)를 쓴다. 판본 적재와 이관(`versions load`, `versions migrate`)은 이 환경변수가 실재하는 디렉터리를 가리킬 때만 실행한다. env 파일의 값은 이 검사에 쓰이지 않는다. PostgreSQL 배치도 같다. 같은 저장소에 쓰는 서비스와 같은 디렉터리를 주어야 쓰기가 서로 직렬화된다. PostgreSQL의 `versions install`, `uninstall`, `rotate-epoch` 적용은 이 잠금 대신 DB의 세션 검사와 트랜잭션 잠금을 쓴다. 단일 SQLite의 같은 명령은 root의 수명 잠금과 쓰기 잠금을 쓴다.

이관 전 체크아웃에는 읽기 검증 도구가 없을 수 있다. 대상 커밋이 있는 체크아웃에서 표준 라이브러리만 쓰는 파일 하나를 꺼낸다. 아래 명령은 빈 작업 디렉터리에서 실행한다. 체크아웃의 작업 트리와 HEAD는 그대로 둔다.

```bash
git -C <체크아웃 경로> show <대상 커밋>:scripts/check_read_endpoints.py > check_read_endpoints.py
echo $?
```

출력이 0이 아니면 멈춘다. 실패해도 빈 파일이 남을 수 있다. 빈 파일을 Python으로 실행하면 검사 없이 종료 코드 0이 나온다.

이관 전에 팩 목록을 새 기준 파일에 저장한다. 토큰은 환경변수나 클라이언트 설정 파일에서만 읽고 출력하지 않는다. REST 앱은 두 명령에서 `mcp` 대신 `api`를 쓴다. 질의는 팩 데이터를 바꾸지 않지만 이벤트를 기록할 수 있다.

```bash
python check_read_endpoints.py <포트> mcp --token-env <토큰 변수> --save-expected <기준 파일>
```

종료 코드 0과 `RESULT: PASS`를 확인한 뒤 이관한다. 이관 뒤 같은 작업 디렉터리에서 새 인스턴스를 검사한다.

```bash
python check_read_endpoints.py <포트> mcp --token-env <토큰 변수> --expected <기준 파일>
```

종료 코드 0, `RESULT: PASS`와 `expected_minus_got: []`를 확인한다.

## 4. 0.1.0에서 1.0.0으로 올리기

저장소 배치가 바뀌지 않는 코드 상향이다. 단일 파일 배치는 기본이 꺼져 있으므로 `SINGLE_SQLITE_FILE`을 설정하지 않으면 동작이 이전과 같다.

- 사전 조건: 데이터 백업이 있다(`python -m opencrab.stores.backup --to <백업 경로>`와 `--verify`). 올릴 커밋(`v1.0.0` 태그)을 가져와 둔다.
- 정지 범위: 코드를 바꾸는 동안 서비스를 멈춘다. 서비스 매니저가 관리하는 프로세스는 매니저로 멈춘다.

```bash
git fetch origin --tags
git merge --ff-only v1.0.0
python -m pip install -e . --no-deps
cd <체크아웃 밖의 폴더>
python -m pip show opencrab
python -c "import opencrab; print(opencrab.__version__)"
opencrab --version
cd -
```

- 검증: `pip show`의 `Version`, `opencrab.__version__`, `opencrab --version` 셋이 모두 1.0.0이다. 서비스를 시작해 `opencrab status`가 모든 저장소 `OK`를 낸다. 읽기 검증 도구가 `RESULT: PASS`를 낸다. editable 설치를 쓰면 `pip install -e .`로 재설치하기 전까지 설치 메타데이터의 버전이 옛 값으로 남는다(10절).
- 롤백: 서비스를 멈추고 `git reset --keep <이전 커밋>`으로 코드를 되돌린 뒤 같은 재설치 명령을 다시 실행한다. 이 절차는 데이터를 바꾸지 않으므로 데이터 롤백은 없다.
- 이 상향 뒤에 단일 파일 배치로 옮기려면 5절을 따른다. 선택 사항이다.

## 5. 다섯 파일에서 단일 파일로

`scripts/merge_sqlite_stores.py`와 `opencrab storage import`는 합치기 전에 `graph.db`를 확인한다. 노드 키가 `(node_type, node_id)`이면 [복합 키 그래프 이관](#복합-키-그래프-이관)을 먼저 한다. 그래프 형식을 알 수 없으면 안내에 나온 표, 키나 색인을 백업과 대조하고 원본을 복구한다.

운영 데이터 디렉터리를 root 하나로 바꾼다. 멈춘 동안 같은 폴더에서 바꿔도 되면 [25절](#25-있는-폴더를-그-자리에서-단일-파일로)의 명령이 더 짧다. 실행표 전체는 `docs/issue-671-single-db-conversion.md` 8.9절에 있다. 아래는 이 색인의 틀에 맞춘 요약이다.

- 사전 조건: 서비스 매니저로 모든 쓰기 주체를 멈출 수 있다. 데이터 디렉터리와 그 부모가 같은 파일시스템이고 마운트 지점이 아니다. 디스크 여유가 다섯 DB 크기 합의 5.3배에 30 GiB를 더한 값 이상이다. 독립 검증 PASS와 사본 시험 PASS 두 파일이 있다(8.8절). 병합이 쓰는 임시 디렉터리가 tmpfs가 아니다. 전환 전에 운영 데이터의 일관된 사본으로 같은 표를 끝까지 한 번 돌려 사본 시험 PASS를 만든다.
- 정지 범위: 데이터 디렉터리를 여는 모든 서비스와 재인입 타이머. 정지부터 쓰기 개방까지다. 읽기 질의도 이 구간에는 받지 못한다.
- 명령: 8.9절의 0단계부터 9단계. 보조 도구는 `scripts/unpack_backup_set.py`(백업 세트에서 DB 다섯만 푼다), `scripts/make_publication_evidence.py`(게시 증거 파일), `scripts/check_read_endpoints.py`(읽기 검증)다. 병합과 게시는 `scripts/merge_sqlite_stores.py`, 쓰기 개방 전 승인은 같은 도구의 `authorize` 하위 명령이다.
- `scripts/merge_sqlite_stores.py`는 소유 팩 누락을 검사하지 않는다. 합치기 전에 `opencrab packs audit --all`의 `checks.rows_without_pack`을 확인한다.
- 검증: 3단계 `--verify` 출력의 행 수 일치와 FTS, 벡터 조회 일치, 4단계 `authorize applied` 줄의 해시가 PASS 해시와 같음, 6단계 임시 인스턴스의 `RESULT: PASS`, 9단계 개방 직후 `RESULT: PASS`.
- 원본 표: 옮길 DB에 원본 표가 없으면 단일 파일을 여는 코드가 표 이름을 알리고 거부한다(#954, `docs/issue-671-single-db-conversion.md` 7.1절). 게시 도구도 계획과 `--apply`에서 늘 있어야 하는 표를 확인하고, 빠졌으면 산출물을 만들기 전에 표 이름을 알리고 rc 2로 끝난다(#963). 원본을 고친 뒤 다시 게시한다.
- 롤백: 쓰기 개방 전에는 8.9절의 갈래 B로 이름을 되돌린다. 쓰기 개방 뒤에는 갈래 D로 롤백 지점 세트(`python -m opencrab.stores.single_restore`)나 다섯 파일 복귀를 고른다. 개방 뒤의 쓰기는 다섯 파일 복귀에서 사라진다.

### 이미 합친 단일 파일에 복합 키 그래프가 있을 때

2.1.0에서 서버를 시작하거나 `opencrab status`를 실행하면 복합 키 그래프의 지원 종료를 한 번 알린다. `scripts/migrate_graph_identity.py`는 단일 파일을 받지 않는다. 서비스를 멈추고 기존 폴더와 설정을 백업한다. `SINGLE_SQLITE_FILE`을 해제하고 하드 링크를 지원하는 파일 시스템에 새 폴더를 준비한다.

- 옛 다섯 파일이 있으면 같은 시점의 다섯 파일을 새 폴더에 복원한다. `LOCAL_DATA_DIR`을 새 폴더로 바꾼다. [2절](#복합-키-그래프-이관)에 따라 `python scripts/migrate_graph_identity.py --backend sqlite --plan-out graph.plan`으로 계획을 만든다. 계획을 확인하고 같은 절의 `--apply` 명령을 실행한다. [25절](#25-있는-폴더를-그-자리에서-단일-파일로)에 따라 `opencrab storage import`로 확인하고 `opencrab storage import --apply`로 다시 합친다. 옛 파일을 보관한 뒤에 쓴 내용은 따로 옮긴다.
- 옛 다섯 파일이 없으면 `LOCAL_DATA_DIR`을 빈 새 폴더로 바꾼다. [23절](#23-새-설치의-단일-파일)에 따라 임베딩을 준비하고 `opencrab init`을 실행한다. 처음 쓴 적재 방법으로 원본을 다시 넣는다. 예를 들어 글 파일은 `opencrab ingest note.txt`로 넣는다. 새 설치는 기존 사용자와 토큰을 복원하지 않는다. 원본이 없는 자료는 다시 만들 수 없다.

새 폴더에서 `opencrab status`로 연결 상태와 예고가 사라졌는지 확인한다. 노드, 엣지와 검색 결과를 대조한 뒤 서비스가 새 폴더를 쓰게 한다. 빠진 자료가 있으면 기존 폴더와 설정을 보존하고 2.x에서 확인한다.

## 6. Chroma에서 sqlite-vec로

2.0.0부터 Chroma 벡터 백엔드는 없다. `VECTOR_BACKEND=chroma`나 `EMBEDDING_BACKEND=local`로 시작하면 설정 오류로 거부된다. **설정값만 바꾸면 옛 벡터는 옮겨지지 않는다.** 이관 도구도 저장소에서 빠졌으므로 2.0.0으로 올리기 전의 코드로 옮긴다. 도구는 재임베딩하지 않고 저장된 벡터를 그대로 복사한다. Chroma 쪽은 읽기만 하고 `vectors.db`만 쓴다.

`EMBEDDING_BACKEND=local`로 만든 벡터는 384차원(minilm)이라 이 절차로 옮기지 못한다. 2.0.0으로 올린 뒤 원본 자료를 다시 적재해 새로 임베딩한다. 벡터 저장소가 비어 있는 동안 시작 검사가 거부하므로 `chroma`의 이름을 먼저 바꾼다.

- 사전 조건: 로컬 Chroma(`<LOCAL_DATA_DIR>/chroma`)가 있다. 백업이 있다. 대상 `vectors.db`가 없거나 비어 있다(비어 있지 않으면 `--force` 없이는 거부한다). 임베딩 차원이 `EMBED_DIM`과 같다.
- 정지 범위: 로컬 Chroma를 연 프로세스를 모두 멈춘다(MCP 서버, REST 앱, 벡터를 쓰는 CLI 명령). 스크립트는 `chroma.lock`을 쥔다.
- 명령: 아직 올리지 않은 배포는 지금 쓰는 체크아웃과 venv에서 스크립트를 돌린다. 이미 올렸으면 [8절](#8-지운-백엔드에서-sqlite로)의 처음 네 명령으로 옛 코드를 별도 체크아웃과 venv에 준비하고 그 자리에서 돌린다.

```bash
export LOCAL_DATA_DIR=<데이터 디렉터리>
export EMBEDDING_BACKEND=openai
python -m opencrab.stores.backup --to <백업 경로>
python scripts/migrate_chroma_to_sqlite_vec.py --dry-run
python scripts/migrate_chroma_to_sqlite_vec.py
```

- 옵션: `--batch <건수>`는 한 번에 복사하는 건수이고 `--force`는 기존 `vectors.db`를 덮는다. 컬렉션 이름은 `EMBED_COLLECTION` 설정을 따른다.
- 검증: 스크립트가 `RESULT: PASS`를 낸다. 출력의 `chroma vectors` 건수와 `vec0 count`가 같다. 설정에서 `VECTOR_BACKEND=chroma`를 지우고 2.0.0으로 서비스를 시작한다. 읽기 검증 도구가 `RESULT: PASS`를 낸다.
- 롤백: 옛 코드와 `VECTOR_BACKEND=chroma`로 되돌린다. Chroma 디렉터리는 바뀌지 않는다. 이관 뒤 sqlite-vec에만 쓴 데이터는 Chroma에 없다.
- 이관 뒤 정리: 롤백 기간이 끝나기 전에 `chroma/`를 지우지 않는다. 남아 있어도 서비스는 시작한다.

`LOCAL_DATA_DIR/chroma`에 벡터가 하나라도 있고 벡터 저장소가 비어 있으면 서비스는 시작을 거부한다. Chroma 카탈로그를 읽을 수 없는 경우도 벡터가 있는 것으로 본다. 빈 저장소로 시작하는 것이 의도이면 `chroma`의 이름을 먼저 바꾼다. 벡터 저장소에 행이 하나라도 있으면 거부하지 않으므로, 일부만 옮긴 상태는 위의 건수 대조로만 찾는다. Chroma를 HTTP 서버로 쓰던 배포는 데이터 폴더에 흔적이 없어 이 검사가 잡지 못한다. 그 배포는 설정값의 거부가 막는다.

## 7. SQLite에서 PostgreSQL로

`STORAGE_MODE=pg`로 가기 위해 로컬 SQLite의 데이터를 PostgreSQL로 복사한다. 스크립트는 원본 SQLite에 쓰는 문을 보내지 않는다. WAL 모드 파일에는 곁파일(`-wal`, `-shm`)이 생길 수 있다.

원본은 다섯 파일이나 단일 파일(`single.db`)이다(#973). 스크립트는 데이터 폴더(`--data-dir`나 설정의 `LOCAL_DATA_DIR`)에서 배치를 스스로 찾는다. `STORAGE_MODE`를 먼저 `pg`로 바꿨어도 원본은 그 폴더의 SQLite다. 옮기는 범위는 두 배치가 같다. 단일 파일에서는 아래가 더해진다.

- 읽는 동안 수명 잠금을 쥔다. 그동안 `storage import --undo`와 복원은 거부된다.
- 다음이면 대상에 접속하기 전에 종료 코드 2로 거부한다: 판본 표가 있다(`version_migration_unsupported`), 끝나지 않은 팩 삭제나 `delete-pack-journals/`의 저널이 있다(백업과 같은 조건이다), 결속이 어긋났거나 원본 표가 없다. `ledger.json`이 손상된 폴더도 같다. 판본 표는 [11절](#11-판본-쓰기-켜기)의 설치 명령이 만든다. 판본 이력을 PostgreSQL로 옮기는 방법은 없다. 끝나지 않은 팩 삭제는 같은 삭제를 다시 실행해 끝낸다.
- 백업 세트의 `single.db`는 받지 않는다. 새 폴더에 복원한 뒤 그 폴더를 준다.
- 벡터를 아직 쓰지 않아 벡터 표가 없으면 벡터를 건너뛴다. 다섯 파일에 `vectors.db`가 없을 때와 같다.
- `packs.incarnation`은 단일 파일의 쓰기 보호가 쓰는 값이라 복사하지 않는다.

따로 준 경로가 없거나 폴더에 원본이 하나도 없으면 종료 코드 2로 거부한다. `--only`의 모르는 이름도 거부한다. 전에는 아무것도 옮기지 않고 `RESULT: PASS`로 끝났다. 폴더에 있는 원본이 하나라도 있으면 없는 것은 건너뛰고 알린다. 벡터는 저장된 float32와 같은 값으로 옮긴다. 전에는 소수점 아래 여섯 자리로 반올림했다. 이미 옮긴 PostgreSQL의 벡터는 그대로 두어도 검색할 수 있다. 같은 값으로 다시 옮기려면 대상의 벡터 표를 비우고 `--only vector`를 실행한다. 행 수가 같으면 건너뛰기 때문이다.

두 배치 모두 사용량(`billing.db`)과 노드 별칭, 승인 대기, 실행 기록 표는 옮기지 않는다.

실제 복사에서는 대상 벡터 표의 행 수를 세기 전에 그 표의 정의를 확인한다.
`node_id` 하나가 기본 키여야 하고 `embedding`은 `EMBED_DIM` 차원의 `vector(n)`이어야 한다.
다르면 벡터를 한 건도 쓰지 않고 멈춘다. 앞서 복사한 문서와 SQL 행은 남는다.
`--dry-run`은 대상에 접속하지 않으므로 이 검사를 하지 않는다.

옮긴 뒤의 설정은 두 배치가 같다. `STORAGE_MODE=pg`와 `POSTGRES_URL`을 적는다. `SINGLE_SQLITE_FILE`과 `OPENCRAB_BOOTSTRAP_ON_EMPTY`는 지운다. 둘 다 SQLite에서만 쓴다. `VECTOR_BACKEND`는 지우거나 `pgvector`로 바꾼다. `sqlite-vec`이 남아 있으면 PostgreSQL이 아니라 원본의 벡터를 찾고, 단일 파일이면 거부한다. `LOCAL_DATA_DIR`은 그대로 쓸 수 있다. 그 폴더에 옛 Kuzu나 Chroma 데이터가 있으면 비어 있는 PostgreSQL 저장소로 시작하지 않는다([8절](#8-지운-백엔드에서-sqlite로)).

- 한계: 그래프 저장소(`graph.db`)는 이 스크립트로 옮기지 못한다. 그래프 적용은 거부되고(`graph apply is fixture-only`) `--dry-run`만 된다. 지원하는 범위는 `--only doc,sql,vector`다. 그래프가 필요한 운영은 [팩을 다시 적재한다](#그래프는-옮기지-않고-팩을-다시-적재한다).
- 사전 조건: 새 PostgreSQL 데이터베이스(pgvector 확장을 쓸 수 있다)와 그 접속 문자열을 담은 `POSTGRES_URL` 설정. `pip install ".[pg]"`. 백업이 있다. 대상에 소스가 모르는 `users`와 `api_tokens` 행이 있으면 거부된다(`--allow-target-only-auth`로 허용). 소스에 이 이관이 복사하지 않는 SQLStore 표가 있으면 거부된다(`--allow-unmigrated`로 허용하고 요약에 제외 목록이 나온다).
- 정지 범위: 이관 중 원본 SQLite에 쓰는 프로세스를 멈춘다. 복사 도중 원본이 바뀌면 사본이 일관되지 않으므로 쓰기 주체를 멈추는 것이 전제다.

```bash
pip install ".[pg]"
python scripts/migrate_sqlite_to_pg.py --only doc,sql,vector --dry-run
python scripts/migrate_sqlite_to_pg.py --only doc,sql,vector --verify
```

- 옵션: `--data-dir`와 `--graph-db`, `--doc-db`, `--sql-db`, `--vector-db`는 원본 경로를 바꾼다. `--pg-schema`는 그래프와 문서 대상 스키마다. 접속 문자열은 `POSTGRES_URL` 설정(환경변수나 환경 파일)에서 읽는다. `--pg-url`로 명령줄에 쓰면 프로세스 목록에 노출되므로 쓰지 않는다. 실행 머리의 `# pg-url` 줄은 방식, 사용자, 호스트, 포트, DB 이름만 보인다. 비밀번호는 `***`이고 질의 문자열은 싣지 않는다. 해석하지 못하는 접속 문자열은 전체를 가린다. 그런 문자열로 실제 실행(`--dry-run` 아님)을 하면 엔진을 만들기 전에 종료 코드 2로 끝난다. `--dry-run`은 대상에 접속하지 않으므로 그대로 진행한다(#713). `--vector-src-table`과 `--vector-dst-table`은 벡터 표 이름이다. `--batch`와 `--limit`은 복사 단위와 시험용 상한이다.
- 검증: `--verify`가 표마다 `source`와 `pg` 건수를 비교하고(자연 키가 있는 SQL 표는 `missing_keys`도 낸다) `RESULT: PASS`를 낸다. 다시 돌리는 동작은 표마다 다르다(스크립트 docstring의 IDEMPOTENCY 절이 정본이다). 자연 키가 있는 SQL 표는 건수가 같아도 건너뛰지 않고 매번 모든 행을 upsert한다. 그래서 서비스가 PostgreSQL에 쓴 뒤에 다시 돌리면 대상 행이 원본 값으로 덮인다. 서비스가 PostgreSQL을 쓰기 시작한 뒤에는 이 스크립트를 다시 돌리지 않는다. `doc_nodes`, `audit_log`, 벡터는 건수가 같고 0보다 크면 건너뛰고, `doc_sources`는 건너뛰지 않는다. 서비스를 `STORAGE_MODE=pg POSTGRES_URL=<접속 문자열>`로 시작하고 읽기 검증 도구가 `RESULT: PASS`를 낸다.
- 롤백: `STORAGE_MODE=sqlite`로 되돌리고, 위에서 바꾼 다른 설정도 되돌린 뒤 서비스를 다시 시작한다. 원본 SQLite 파일은 바뀌지 않았다. PostgreSQL에만 쓴 데이터는 SQLite에 없다. 대상 데이터베이스는 필요하면 통째로 지운다.

### 그래프는 옮기지 않고 팩을 다시 적재한다

SQLite의 그래프를 PostgreSQL로 옮기는 기능은 만들지 않는다(#712). 이관이 틀리면 노드와 엣지의 소유와 형이 어긋난다. 팩 원본을 새 PostgreSQL에 다시 적재하면 정상 쓰기 경로의 검사를 그대로 거친다. 그래프가 필요한 운영은 위의 `--only doc,sql,vector` 대신 이 절차를 쓴다.

- 옮겨지는 것: 사용자, 토큰, 팩 등록부는 `--only sql`이 복사한다. 노드, 엣지, 청크, 노드 문서와 벡터는 팩 원본에서 새로 만든다.
- 옮겨지지 않는 것: 원본 파일이 없는 데이터(MCP `pack_ingest`로만 넣은 노드와 원문 등)는 새 저장소에 없다. 그런 팩이 있으면 SQLite 파일을 지우지 않는다.
- 사전 조건: 팩마다 `nodes.jsonl`, `edges.jsonl`, `chunks.jsonl`(또는 그 분할 파일)이 든 폴더가 있다. `OPENAI_API_BASE`의 임베딩 서버가 응답한다. 응답하지 않으면 로컬 모델을 내려받아 CPU로 대신 계산하므로 시작 전에 확인한다. 벡터를 다시 계산하므로 팩 크기에 비례해 시간이 든다. 판본을 쓰는 팩의 판본 이력은 이 절차가 다루지 않는다.
- 소유자: 적재는 로컬 사용자로 쓴다. 로컬 사용자가 소유하지 않은 팩은 거부된다.
- 정지 범위: SQLite에 쓰는 프로세스를 멈춘다. 새 PostgreSQL을 쓰는 서비스는 적재와 검증이 끝난 뒤에 시작한다. 복사한 등록부의 팩은 이미 `ready`이므로, 먼저 시작하면 일부만 적재된 팩이 보인다.

1. 새 데이터베이스에 사용자와 팩 등록부를 복사한다. `POSTGRES_URL`과 `LOCAL_DATA_DIR`은 설정에서 읽는다.

   ```bash
   python scripts/migrate_sqlite_to_pg.py --only sql --dry-run
   python scripts/migrate_sqlite_to_pg.py --only sql --verify
   ```

2. 아래 내용을 `reload_pack.py`로 저장한다.

   ```python
   """팩 폴더 하나를 설정된 저장소에 적재한다. 사용법: reload_pack.py <pack_id> <팩 폴더>"""
   import sys
   from pathlib import Path

   from opencrab.auth import principal_scope, require_local_principal
   from opencrab.config import get_settings
   from opencrab.locking import write_lock
   from opencrab.ontology.builder import OntologyBuilder
   from opencrab.pack.load import load_chunks, load_edges, load_nodes, pack_live_counts
   from opencrab.stores.factory import make_doc_store, make_graph_store, make_sql_store, make_vector_store

   pack_id, folder = sys.argv[1], Path(sys.argv[2])
   principal = require_local_principal()
   cfg = get_settings()
   graph, docs, sql, vec = make_graph_store(cfg), make_doc_store(cfg), make_sql_store(cfg), make_vector_store(cfg)
   if not all(store.available for store in (graph, docs, sql, vec)):
       sys.exit("저장소를 열지 못했다")
   ids = {}
   with principal_scope(principal), write_lock():
       builder = OntologyBuilder(graph, docs, sql, vec=vec)
       nodes = load_nodes(pack_id, folder / "nodes.jsonl", builder, ids)
       edges = load_edges(pack_id, folder / "edges.jsonl", builder, ids)
       chunks = load_chunks(pack_id, folder / "chunks.jsonl", vec, docs, sql=sql)
   print("노드(ok, skip, err)", nodes, "엣지(ok, skip, err)", edges, "청크(ok, err)", chunks)
   print("저장된 수", pack_live_counts(pack_id, graph, docs, vec))
   sys.exit(1 if nodes[2] or edges[2] or chunks[1] else 0)
   ```

3. 팩마다 적재하고, 앵커 노드가 없는 팩을 채운다. 적재 함수는 환경변수 `LOCAL_DATA_DIR`이 있는 디렉터리를 가리켜야 실행된다. 설정에 `VECTOR_BACKEND`가 있으면 지우거나 `pgvector`로 바꾼다. 이 값이 `STORAGE_MODE`보다 우선하므로 `sqlite-vec`이 남아 있으면 벡터를 PostgreSQL이 아니라 원본 `vectors.db`에 쓴다. 앵커 보수는 먼저 계획을 읽고 `--apply`로 실행한다.

   ```bash
   STORAGE_MODE=pg python reload_pack.py <pack_id> <팩 폴더>
   STORAGE_MODE=pg opencrab packs repair-anchors
   STORAGE_MODE=pg opencrab packs repair-anchors --apply
   ```

4. 검증한다. 적재 명령의 종료 코드가 0이고 `skip`이 0이거나 그 사유가 이미 아는 것이다. `저장된 수`의 노드와 엣지가 원본의 수와 맞는다. `vectors`는 노드 벡터와 청크 벡터를 함께 세며, 노드와 id가 같은 청크는 하나로 센다. 앵커 보수가 만든 노드는 이 수에 따로 더해진다. 질의가 팩의 내용을 돌려준다. 실패하면 원인을 고치고 같은 명령을 다시 실행한다. 같은 원본을 다시 적재해도 수가 늘지 않는다.

   ```bash
   STORAGE_MODE=pg opencrab query "<팩에 있는 문장>"
   ```

5. 서비스를 `STORAGE_MODE=pg`로 시작한다. `VECTOR_BACKEND`는 3단계와 같게 둔다. 롤백은 위 절차와 같다.

서비스가 실행 중일 때 CLI 등 다른 프로세스로 팩을 적재했다면 적재가 끝난 뒤 서버를 다시 시작한다.
PostgreSQL의 노드 BM25 색인은 서버 메모리에 있다. 행 수와 최대 수정 시각이 그대로면 외부 수정을 놓칠 수 있다.
[메모리 색인의 변경 감지 한계](./ARCHITECTURE.md#2-localsqldocstore-선택-근거)를 참고한다.

## 8. 지운 백엔드에서 SQLite로

2.0.0부터 `STORAGE_MODE=docker`(Neo4j, MongoDB, Chroma HTTP, PostgreSQL)와 `STORAGE_MODE=kuzu`는 없다. 이 값으로 시작하면 이 절을 가리키는 설정 오류로 거부된다. **설정값만 바꾸면 옛 데이터는 옮겨지지 않는다.** 이관 도구도 저장소에서 빠졌으므로 2.0.0으로 올리기 전의 코드로 옮긴다.

### 옮길 수 있는 것과 없는 것

| 옛 저장소 | 옮기기 | 방법 |
|---|---|---|
| MongoDB 문서, PostgreSQL의 SQL 표 | 가능 | 옛 `migrate_to_local.py` |
| Chroma HTTP의 1024차원 벡터 | 가능 | 옛 `migrate_to_local.py`로 로컬 Chroma에 옮긴 뒤 [6절](#6-chroma에서-sqlite-vec로) |
| Chroma의 384차원 벡터(`EMBEDDING_BACKEND=local`) | 불가 | 원본 자료를 다시 적재해 새로 임베딩한다 |
| Neo4j 그래프 | 불가 | 옛 도구도 그래프 적용을 `graph apply is fixture-only`로 거부한다. 원본 자료를 다시 적재한다 |
| Kuzu 그래프(`graph.kuzu`) | 불가 | 원본 자료를 다시 적재한다. `kuzu` 모드의 문서와 SQL 표는 이미 로컬 SQLite에 있다. 벡터는 `VECTOR_BACKEND=chroma`나 `EMBEDDING_BACKEND=local`을 쓰지 않았으면 로컬 `vectors.db`에 있고, 썼으면 로컬 `chroma/`에 있다. 1024차원이면 [6절](#6-chroma에서-sqlite-vec로)로 옮기고 384차원이면 다시 임베딩한다 |

그래프를 원본 자료로 다시 만들 수 없는 배포는 2.0.0으로 올리지 않는다. 옛 버전에 머문다.

### 절차

이 절차는 `docker` 모드에서 옮기는 것이다. `kuzu` 모드는 위 표대로 벡터만 확인하고 그래프를 다시 적재한다. 다시 적재하기 전에 `graph.kuzu`의 이름을 바꾸고 빈 `graph.db`를 만든다.

이 절차는 외부 서비스를 모두 띄운 합성 데이터로 끝까지 돌리지 못했다. 명령과 인자는 옛 코드의 `--help`와 소스로 대조했다. 운영에 적용하기 전에 사본으로 한 번 돌린다.

- 사전 조건: 옛 서비스에 접속할 수 있다. `--dry-run`도 건수를 읽으려고 네 서비스에 접속한다. 옛 서비스의 백업이 있다. 대상 데이터 디렉터리는 비어 있다.
- 정지 범위: 옛 서비스에 쓰는 프로세스를 모두 멈춘다.
- 명령: 먼저 옛 코드를 별도 체크아웃과 별도 venv에 준비한다. 첫 명령의 출력이 백엔드를 지운 첫 병합이고, 그 바로 앞 커밋(`<첫 병합>^`)이 이관 도구가 있는 마지막 코드다.

```bash
git log --reverse --format=%H --grep='(#773)' origin/main | head -1
git worktree add <옛 코드 경로> <첫 병합>^
python3 -m venv <옛 venv>
<옛 venv>/bin/pip install -e "<옛 코드 경로>"
cd <옛 코드 경로>
export LOCALCRAB_ENV_FILE=/dev/null
export LOCAL_DATA_DIR=<새 데이터 디렉터리>
<옛 venv>/bin/python scripts/migrate_to_local.py --dry-run --chroma-collection opencrab_vectors_kure
<옛 venv>/bin/python scripts/migrate_to_local.py --skip-graph --chroma-collection opencrab_vectors_kure
<옛 venv>/bin/python scripts/migrate_chroma_to_sqlite_vec.py --dry-run
<옛 venv>/bin/python scripts/migrate_chroma_to_sqlite_vec.py
```

  - `<옛 코드 경로>`에 `.env`가 없는지 확인한다. 접속 인자는 `--mongo-uri`, `--mongo-db`, `--chroma-host`, `--chroma-port`, `--pg-url`, `--neo4j-uri`, `--neo4j-user`, `--neo4j-pass`다. 이 도구는 접속 정보를 설정에서 읽지 않으므로 비밀번호가 실행하는 동안 프로세스 목록에 보인다. 다른 사용자가 없는 장치에서만 돌린다.
  - `--chroma-collection`은 1024차원 컬렉션 이름이다. `EMBED_COLLECTION`을 바꿔 썼으면 그 이름을 주고 두 스크립트에 같은 `EMBED_COLLECTION`을 설정한다. 벡터가 384차원이면 `--skip-vectors`를 주고 벡터 스크립트는 돌리지 않는다.
  - 그래프는 2.0.0 코드로 새 데이터 디렉터리에 원본 자료를 다시 적재해 만든다. 그 전에 빈 `graph.db`를 만든다(`touch <새 데이터 디렉터리>/graph.db`). 등록부에 내용이 있는데 이 파일이 없으면 새 버전은 유실로 보고 저장소를 열지 않는다([19절](#19-덜-갖춰진-데이터-폴더의-거부)). 같은 적재가 문서와 벡터도 쓴다. 모든 자료를 다시 적재할 수 있으면 옛 도구를 쓰지 않고 적재만 해도 된다. 그때는 사용자와 토큰, 팩 등록부를 새로 만든다.
- 검증: `migrate_to_local.py`가 끝에 저장소별 원본과 대상 건수를 보인다. 문서, SQL, 벡터의 두 건수가 같아야 한다. 그래프는 다시 적재한 도구가 보고한 팩별 노드와 엣지 건수를 옛 저장소의 건수나 원본 자료의 건수와 대조한다. 읽기 검증 도구(`scripts/check_read_endpoints.py`)는 팩 id만 비교하고 그 목록은 등록부에서 나오므로, 팩 안의 노드나 엣지가 빠진 것은 찾지 못한다. **새 버전의 시작 검사는 새 저장소가 완전히 빈 경우만 잡는다. 일부만 옮긴 상태는 이 대조로만 찾는다.**
- 롤백: 원본 서비스의 데이터는 바뀌지 않는다. 옛 코드와 옛 설정으로 돌아간다.
- PostgreSQL로 가려면 이 절차로 SQLite 저장소를 만든 뒤 [7절](#7-sqlite에서-postgresql로)의 문서와 벡터 이관(`--only doc,vector`)을 돌리고 그래프는 `STORAGE_MODE=pg`에서 다시 적재한다. SQL 표는 옛 `docker` 모드가 이미 같은 PostgreSQL에 두었다. `kuzu` 모드의 SQL 표는 로컬 SQLite에 있으므로 7절에서 함께 옮긴다.

### 시작할 때 거부되는 경우

- `STORAGE_MODE=docker`와 `STORAGE_MODE=kuzu`는 설정 오류다. `docker compose`는 `COMPOSE_STORAGE_MODE`를 정하지 않으면 `docker`를 넘기므로 같은 오류로 멈춘다. 새 배포는 `.env`에 `COMPOSE_STORAGE_MODE=pg`를 적는다.
- `LOCAL_DATA_DIR`에 `graph.kuzu`가 있고 그래프 저장소가 비어 있으면 거부한다. 빈 저장소로 시작하는 것이 의도이면 `graph.kuzu`의 이름을 먼저 바꾼다. 다른 파일에 내용이 있으면 빈 `graph.db`도 만든다([19절](#19-덜-갖춰진-데이터-폴더의-거부)). 그래프에 노드가 하나라도 있으면 거부하지 않는다. `opencrab init`과 `OPENCRAB_BOOTSTRAP_ON_EMPTY=1`의 자동 생성도 사용자나 파일을 만들기 전에 같은 이유로 거부한다.
- `LOCAL_DATA_DIR/chroma`에 벡터가 있고 벡터 저장소가 비어 있는 경우는 [6절](#6-chroma에서-sqlite-vec로)에 있다.
- `LOCAL_DATA_DIR/docs/`에 옛 JSON 문서가 있고 문서 저장소가 비어 있으면 경고만 남긴다. 서비스는 이 파일을 전에도 읽지 않았다. 다른 파일에 내용이 있는데 `doc_store.db`가 아예 없으면 19절의 거부가 먼저다.

## 9. 그 밖의 일회성 스크립트

배치를 바꾸지 않는 데이터 보정 스크립트다. 모두 먼저 `--help`로 인자를 읽고 `--dry-run`이나 `--apply` 없는 기본 모드로 계획을 본다.

| 스크립트 | 용도 | 단일 파일 |
|---|---|---|
| `scripts/migrate_graph_identity.py` | SQL 그래프를 전역 노드 식별 방식으로 계획하고 적용한다. PostgreSQL에서는 서비스를 멈추고 적용한다 | 거부한다. 새 설치와 `storage import`는 새 형식의 그래프만 만든다. 옛 형식의 그래프는 병합하기 전에 다섯 파일에서 이관한다. 이미 합쳤으면 [5절](#이미-합친-단일-파일에-복합-키-그래프가-있을-때)을 따른다 |
| `scripts/migrate_add_binary_quantization.py` | 기존 vec0 표에 binary 양자화 벡터를 채운다 | 거부한다. [23절](#23-새-설치의-단일-파일)을 본다 |
| `scripts/backfill_space.py` | 벡터와 문서 소스 기록에 `space`를 채운다 | 거부한다. 옛 적재가 남긴 다섯 파일의 행만 고친다 |
| `scripts/reconcile_doc_graph_nodes.py` | 그래프와 문서 저장소의 노드 키 집합을 진단하고 보정한다. 적용(`--apply`)은 다섯 파일과 PostgreSQL 모두 서비스를 멈추고 한다. | 진단만 한다. `opencrab packs repair-rows --all`로 수리 계획을 확인한다. |

`reconcile_doc_graph_nodes.py`는 역채움과 승격 모두 쓰기 직전에 원본을 다시 읽는다.
재조회와 쓰기 사이에 다른 쓰기가 끼어들 수 있다. 다섯 파일에서도 서비스를 멈추고 다른 쓰기가 끝난 뒤 적용한다.

`migrate_graph_identity.py`는 `--db-path`가 없으면 설정의 `LOCAL_DATA_DIR`에서 `graph.db`를 찾는다. 전에는 환경 변수만 보고, 없으면 현재 폴더의 `opencrab_data`를 찾았다.

데이터 폴더를 읽는 다른 스크립트는 다음과 같다.

| 스크립트 | 받는 배치 |
|---|---|
| `import_obsidian_vault.py`, `seed_ontology.py`, `recover_source_vectors.py`, `migrate_sqlite_to_pg.py` | 둘 다 |
| `census_time_fields.py`, `find_truncated_vectors.py` | 폴더가 아니라 DB 파일 하나를 받는다. 뒤의 것은 백업 사본만 읽는다 |
| `query_eval.py` | 단일 파일의 백업 세트 |
| `unpack_backup_set.py`, `make_publication_evidence.py` | 다섯 파일의 백업 세트. 5절의 절차에서 쓴다 |
| `merge_sqlite_stores.py` | 다섯 파일. `authorize`는 게시한 단일 root를 받는다 |

### 팩 등록부가 없던 시기의 데이터

팩 등록부(#146) 전에 만든 저장소는 팩 id가 등록부에 없어 서비스가 시작을 거부한다. 데이터를 먼저 백업하고 아래 순서로 옮긴다.

1. 로컬 사용자를 만든다. 다섯 파일과 PostgreSQL은 `opencrab init`이다. `SINGLE_SQLITE_FILE`을 적은 배포는 `init`을 거부하므로 `opencrab user add NAME --local`이다.
2. 시작을 거부하는 문장에 나온 id를 **모두** 등록하거나 지운다. 하나라도 남으면 서비스가 뜨지 않는다. 문장은 id를 열 개까지만 보이므로, 더 있으면 처리한 뒤 다시 띄워 나머지를 본다.
   - 살릴 id는 `opencrab packs register PACK_ID --apply`로 하나씩 등록한다. 거부와 할 일은 [팩 계약 계층의 등록 절](pack-contract-layer.md#등록부-밖-팩-id의-등록-1044)에 있다.
   - 지울 id는 단일 SQLite에서 `opencrab packs delete PACK_ID --unregistered`로 계획을 보고, 같은 명령에 `--apply --plan-sha256 HEX --backup-to DIR`를 더해 지운다. `HEX`는 계획의 `plan_sha256`이다. 다른 배치에는 등록부 밖 id를 지우는 명령이 없다. 등록한 뒤 소유자로 `delete_pack`을 부른다.
   - 이 문장은 그래프의 id만 알린다. 문서나 벡터에만 남은 id는 서비스를 막지 않지만 그 팩은 보이지 않는다. SQLite 배치에서는 `opencrab packs audit --all`의 `pack_unregistered`로 찾는다.
3. 서비스를 띄운다.
4. `pack_id`가 없는 행은 서비스를 막지 않지만 아무에게도 보이지 않는다. `opencrab packs backfill-pack-id`로 먼저 계획을 본다. SQLite 배치만 받는다. 거부와 한계는 [팩 소속의 역보충](pack-contract-layer.md#팩-소속의-역보충-686)에 있다.
   - 경로에서 팩을 추론할 수 없는 노드는 건너뛴다. 계획의 `nodes_skipped`와 `edges_skipped`를 보고 건너뛴 행의 소유 팩을 확인한다.
   - 남은 행이 모두 한 팩의 것임을 확인했을 때만 `--assume-pack-id PACK_ID`를 붙여 계획을 다시 본다. 여러 팩이 섞였으면 빈 저장소에 원본을 다시 적재한다.
   - 계획을 확인한 뒤 같은 명령에 `--apply`를 붙여 그래프의 행에 팩을 준다.
   - 단일 SQLite는 등록부에 있는 팩만 받는다(`not_registered`). 그 id의 행이 아직 없으면 `packs register`도 `no_content`로 거부한다. MCP 도구 `pack_create`로 그 id의 팩을 먼저 만든다.
   - 다섯 파일은 등록 여부를 보지 않는다. 채운 뒤 새로 생긴 id를 서비스를 다시 띄우기 전에 2번처럼 등록한다.
   - 경로에서 추론한 이름이 [지금의 팩 id 형식](opencrab-pack-v1.md#팩-id)에 맞지 않으면 단일 SQLite에서는 이 길로 채울 수 없다. 그 팩을 만들 수 없기 때문이다. 빈 저장소에 모든 팩의 원본을 다시 적재한다.

`migrate_pack_ownership.py`는 문서와 벡터의 소유 팩도 채웠다. 지금의 `packs backfill-pack-id`는 그래프만 채운다.

- 다섯 파일에서 그래프의 팩이 빠졌으면 먼저 위 4번을 실행한다. 이 단계를 건너뛰면 다시 적재할 때 `node identity conflict`로 거부된다. 원래의 적재를 다시 실행해 문서, 원문, 벡터의 소유 팩을 채운 뒤 옮긴다.
- 이미 단일 파일로 옮겼으면 [25절](#25-있는-폴더를-그-자리에서-단일-파일로)에 따라 `opencrab storage import --undo`로 확인하고 `--undo --apply`로 돌아간다. 가져온 뒤에 쓴 내용은 다섯 파일로 돌아가지 않고 `single-root.undone-<시각>/`에만 남는다. 다섯 파일에서 고친 다음 다시 옮긴다. 옛 파일이 없거나 되돌릴 수 없으면 빈 저장소에 원본을 다시 적재한다.
- PostgreSQL에는 `pack_id`가 없는 행을 제자리에서 채우는 명령이 없다. 빈 데이터베이스에 모든 팩의 원본을 다시 적재한다.

## 10. 배포 절차와 editable 설치

editable 설치(`pip install -e .`)를 쓰는 환경에서는 코드가 체크아웃을 직접 가리킨다. 체크아웃을 새 커밋으로 옮기면 소스의 `opencrab.__version__`은 바로 바뀐다. 설치 메타데이터(`pip show opencrab`의 `Version`과 `opencrab --version`의 출력)는 재설치 전까지 옛 값으로 남는다. 서비스 단위나 모니터링이 이 값을 읽으면 어긋난다.

배포에 쓰는 가상환경에서 확인한다. 체크아웃 안에서는 남아 있는 `opencrab.egg-info`를 먼저 읽을 수 있다.
체크아웃 밖에서 아래 세 판 번호가 같은지 확인한다.

```bash
cd <체크아웃 밖의 폴더>
python -m pip show opencrab
python -c "import opencrab; print(opencrab.__version__)"
opencrab --version
```

같은 폴더에서 `pyproject.toml`의 기본 의존성과 설치 메타데이터의 `Requires-Dist`를 견준다.
선택 설치 항목은 뺀다. 이 명령에는 `packaging`이 필요하다.

```bash
python - <체크아웃 경로>/pyproject.toml <<'PY'
import importlib.metadata, sys, tomllib
from packaging.requirements import Requirement
with open(sys.argv[1], "rb") as source:
    want = {str(Requirement(x)) for x in tomllib.load(source)["project"]["dependencies"]}
have = {str(Requirement(x)) for x in importlib.metadata.requires("opencrab") if "extra ==" not in x}
print(sorted(want ^ have))
PY
```

차이가 있으면 서비스를 멈추고 재설치한다. 결과가 `[]`가 아니거나 배포에서 의존성이 바뀌었으면 `--no-deps` 없이 설치한다.

```bash
python -m pip install -e <체크아웃 경로>
```

의존성이 그대로이고 판 번호만 다르면 아래 명령으로 설치 메타데이터를 갱신한다.

```bash
python -m pip install -e <체크아웃 경로> --no-deps
```

재설치 뒤 판 번호 세 값이 같고 의존성 차이가 `[]`인지 다시 확인한다.

FastAPI의 하한은 0.128.1이고 Starlette의 하한은 0.38.3이다(#1311). 보통의 설치에서는 FastAPI가 Starlette 0.40.0 이상을 고른다. 두 하한보다 낮은 판에서는 토큰 앞뒤에 빈칸이 있으면 401로 답하고, 서버를 멈출 때 본문이 덜 온 요청에 503 대신 500으로 답한다. `--no-deps`로 설치하는 환경은 두 판을 먼저 확인한다.

## 11. 판본 쓰기 켜기

이 절은 단일 SQLite 저장소에만 적용한다. PostgreSQL 저장소는 [12절](#12-postgresql-판본-설치와-복원)의 설치가 판본 쓰기를 켠다.

1. 사전 조건: 판본을 지원하는 코드를 배포하고 인가된 단일 root를 지정한다. 먼저 읽기 전용 계획을 확인한다.

   ```bash
   opencrab versions install
   ```

   `schema_state`가 `absent`이면 새 설치다. `installed`이면 기존 설치다. `partial`이거나 `blocked`가 비어 있지 않으면 중단한다. `columns_to_add`와 `tables_to_add`를 확인한다. 적재 기록 표 `version_loader_builds`가 없어도 기존 설치는 `installed`다. 이때 by-pack 판본 적재기는 쓸 수 없다.

2. 정지 범위: 운영자의 별도 승인 후 해당 저장소의 읽기와 쓰기 서비스, 작업자와 타이머를 서비스 관리자로 멈춘다. 독립 CLI가 끝났는지 확인한다. 기존 설치를 보완할 때는 기록선의 `epoch`와 `last_seq`를 `opencrab versions verify`로 먼저 확인한다.
3. 명령: 설치 전 백업 세트를 만들고 검증한다. 백업 검증에 성공한 경우에만 적용한다.

   ```bash
   mkdir -p <백업 디렉터리>
   python -m opencrab.stores.backup --to <백업 디렉터리>
   python -m opencrab.stores.backup --verify <만들어진 세트 경로>
   opencrab versions install --apply
   ```

   수명 잠금이나 쓰기 잠금을 얻지 못하면 남은 연결을 확인한다. 새 설치는 `installed`를 낸다. 기존 설치에서 빠진 `packs.member_gen`이나 적재 기록 표를 더하면 `completed`를 낸다. `columns_added`와 `tables_added`로 추가 항목을 확인한다. 변경이 없으면 `already_installed`다. 같은 이름의 표 정의가 다르면 `unexpected_object`로 거부한다.

4. 검증: 설치 계획에서 `schema_state`가 `installed`이고 `blocked`, `columns_to_add`, `tables_to_add`가 비었는지 확인한다. 검증 결과의 `ok`가 참이어야 한다. 새 설치의 `record_line.last_seq`는 0이다. 기존 설치에서는 기록선의 순번과 `epoch`가 바뀌지 않아야 한다. 검증 뒤에만 새 코드로 서비스를 시작한다.

   ```bash
   opencrab versions install
   opencrab versions verify
   ```

5. 롤백: 검증에 실패하면 서비스를 계속 멈춰 둔다. 판본 객체를 임의로 삭제하지 않는다. 설치 전 백업으로 복원 계획을 확인하고 별도 승인 후 적용한다. 복원하면 백업 이후 쓰기가 사라진다. 기존 판본 저장소를 복원하면 `epoch`가 바뀐다. [시간 이관 설계](issue-811-time-migration.md) 8.1절과 11.2절에 따라 검증한 뒤 호환되는 코드로만 다시 시작한다. 앞선 복원이 남긴 보존 이름(`*.restore-saved-*`)이나 중단된 적용의 임시 이름(`*.restore-tmp-*`)이 root에 있으면 복원은 시작 전에 거부한다. 운영자가 내용을 확인한 뒤 root 밖으로 옮기고 다시 실행한다. 복원 뒤 설치 계획의 `schema_state`가 `absent`이면 설치 전 상태로 돌아간 것이다.

   ```bash
   python -m opencrab.stores.single_restore <세트 경로>
   python -m opencrab.stores.single_restore <세트 경로> --apply
   ```

### 판본 이관

단일 SQLite만 지원한다. 일반 `versions load`는 옛 원문을 전환하지 않는다. 이관 빌드의 `versions.jsonl`에는 같은 `build`의 `record` 항목과 개정본 본문, 청크를 넣는다. 같은 논리 대상의 여러 줄은 한 트랜잭션으로 묶는다. 근거 원문이나 내용 엣지가 다른 대상에 의존하면 그 대상을 먼저 기록한다. 순환 의존은 거부한다.

`nodes.jsonl`에는 기존 대상의 id와 유지할 속성만 남긴다. `chunks.jsonl`에 옛 원문 id를 다시 넣지 않는다. 시각 근거가 없으면 판본 항목을 만들지 않는다. 경계가 미상이면 `unknown`으로 명시한다. 나머지 일반 노드, 원문과 구조 엣지는 기존 행과 같게 낸다. 이관은 보존 행을 다시 쓰지 않는다. 일반 행의 추가, 변경과 삭제는 별도 적재로 분리한다.

1. `opencrab versions plan --pack PACK --input DIR > PLAN.json`으로 계획을 저장한다. 쓰기 잠금은 잡지 않는다. 설치 전에는 읽기 전용 연결의 임시 표로 미등록 상태를 판정한다.
2. `ok`, `classes`, `targets`, `preserved`, `delete_sources`, `attributes_lost`, `finalize`, `undecidable`을 검토한다. `targets`의 항목 번호와 판본별 `state`, `result`, `expected`를 입력과 대조한다. 정정이 필요하면 제안한 `expected`를 빌드에 명시하고 다시 계획한다. `not_preserved`는 대상 안의 미보존 행 번호다. 삭제한 일반 원문의 기존 locator는 더 이상 읽을 수 없다.
3. 계획 전체와 입력을 별도로 승인받는다. 정비 구간을 열고 백업한다. 위 절차에 따라 판본 쓰기를 설치한다. 이미 설치된 저장소에서는 빌드 기록 표도 확인한다.
4. `opencrab versions migrate --pack PACK --input DIR --plan PLAN.json --apply`를 실행한다. `ready` 팩의 소유자만 적용한다. 최초 설치로 생긴 빈 기록선 외에 계획이 달라지면 시작하지 않는다. `expected`는 자동으로 채우지 않는다. 전환은 옛 행의 소유, 지문과 본문 보존을 다시 확인한다. 모든 전환이 성공해야 마감한다. 이관의 마감 삭제 집합은 비어 있어야 한다.
5. 중단된 실행은 같은 명령에 `--restart`를 더한다. 이미 확정한 대상만 건너뛴다. 입력이나 보존 행이 바뀌었으면 원인을 확인하고 다시 계획과 승인을 받는다. `versions verify`와 시점 조회를 확인한 뒤 서비스를 시작한다. 되돌림은 [설계 7.6절](issue-811-time-migration.md#76-실패와-재시작)을 따른다.

**없어지는 속성** (#1120): 전환은 옛 원문 행과 벡터 행을 지운다. 본문은 개정본에 있지만 그 행의 속성은 개정본의 원문 행으로 옮기지 않는다. `attributes_lost`는 전환 뒤 어디에도 남지 않는 속성의 이름과 행의 수다. 대상마다 하나, 모두 합친 것 하나가 있다. 값은 내지 않고 이관을 막지도 않는다. 0이 아닌 이름은 옮길 것인지 정한 뒤 승인받는다.

- 출처는 개정본의 내용 속성 `content.properties.provenance`에 [출처 필드](pack-contract-layer.md#출처-필드-1092)의 모양으로 적는다. 옛 이름의 주소(`source_url`, `url`, `source_doc` 등)는 `source_ref`에, 위치(`article`, `section` 등)는 `location`의 같은 이름에 같은 값으로 적으면 남은 것으로 센다. 논문 번호(`doi`, `pmid`, `pmcid`)는 `source_ref`에 `doi:`처럼 이름을 앞에 붙여 적는다(#1156). `https://doi.org/`로 시작하는 원래 값을 그대로 적어도 된다. 모양이 틀린 번호는 옮겨도 남은 것으로 세지 않는다. 검색 결과와 `ontology_get_source_range`는 개정본 노드의 출처를 준다.
- 다른 속성은 내용 속성에 같은 이름과 같은 값으로 적는다. 내용 속성은 개정본 id를 정하므로 이관 전에 정한다. 남는 노드가 이미 같은 값을 가지면 그대로 센다. 노드에 없던 속성을 이관 입력의 `nodes.jsonl`에 더하면 `preserved_row_changed`로 거부하므로, 노드에 적으려면 먼저 일반 적재로 적는다.
- 같은 글을 담은 개정본이 여럿이면 모두에 적어야 남은 것으로 센다. id가 같은 원문 행과 벡터 행은 하나로 센다. 행의 `provenance` 객체는 필드마다 센다(`provenance.location` 등). 이름이 `provenance.`로 시작하는 보통 속성은 따옴표로 감싸 구별한다. 개정본 하나에는 위치를 하나만 적으므로 청크마다 다른 위치는 남은 건수로 나온다.
- 빈 값, 적재기와 쓰기 도구가 붙이는 이름(`pack_id`, `node_id`, `space`, `document_id`, `evidence_index`, `char_start`, `char_end`, `user_id`, `owner_id`), 행의 id를 적은 `source_id`, 팩 이름이나 쓰기 도구의 이름을 적은 `source`는 세지 않는다. `Pack.ev`가 적는 `source_package_title`은 팩이 값을 정할 수 있으므로 센다. 판본 항목의 시각이나 `source_dates`로 옮긴 날짜는 견주지 않으므로 이름이 나온다.
- 이 키가 없는 옛 계획은 `migration_plan_changed`로 거부한다. 다시 계획하고 승인받는다.

**계획의 한계**: `dry_run`은 키별 판정이다. 같은 출처와 적용 조건에서 확정 유효 기간이 겹치면 적용 중 `version_period_overlap`으로 그 대상만 되돌린다. 앞 대상은 이미 확정됐을 수 있다. 설치 전 여러 팩을 계획한 경우 첫 적용이 전역 순번을 바꾼다. 다음 팩은 새 계획을 승인받는다. `store_in_use`이면 정비 구간의 다른 작성자를 확인한다.

`nodes.jsonl`의 유지 속성에는 본문을 남기지 않는다. `text`, `body`, `content`에 값이 있으면 거부한다. 다른 속성에 본문이 남지 않는지도 직접 확인한다. `undecidable`은 시간 오류별 건수와 일반 입력의 미검증 날짜 키 수(`unverified_date`)다. 후자는 날짜를 추론하지 않고 검토용으로만 표시한다. `law_default_unchecked`는 해당 항목의 `basis_kind`에 표시한다.

## 12. PostgreSQL 판본 설치와 복원

이 절차는 `STORAGE_MODE=pg`와 `pgvector`를 함께 쓰는 배치 전용이다. 네 저장소와 설정한 벡터 표가 같은 DB의 `public` 스키마에 있어야 한다. 일반 이관 도구는 판본 표를 복사하지 않는다. 판본 표가 있는 PostgreSQL에서 실행하면 `version_migration_unsupported`로 거부한다. 단일 SQLite 설치는 [11절](#11-판본-쓰기-켜기)을 따른다.

1. 사전 조건: 판본을 지원하는 코드를 배포한다. 먼저 읽기 전용 계획으로 `schema_state`, 예약 행 id, 벡터 표 상태, `sessions`, `blocked`를 확인한다. 메타데이터의 예약 값만으로는 설치를 막지 않는다.

   ```bash
   opencrab versions install
   ```

   `schema_state`가 `absent`이면 새 설치다. `installed`이면 기존 설치다. `partial`이면 중단한다.

2. 정지 범위: 운영자의 별도 승인 후 정비 구간을 연다. 해당 DB를 쓰는 서비스, 작업자, 타이머는 서비스 관리자로 멈추고, 독립 CLI는 끝났는지 확인한다. 진행 중인 팩 삭제까지 끝났는지 확인한다. 세션 검사는 같은 DB의 다른 클라이언트 세션을 센다. 검사 뒤 새 접속은 막지 못한다.
3. 명령: 설치 전 DB를 덤프한다. 판본 표가 아직 없으므로 일반 덤프로 충분하다. 기존 설치를 보완할 때는 [docs/live-backup.md의 PostgreSQL 판본 저장소 절](./live-backup.md#postgresql-판본-저장소)대로 덤프한다. 계획을 다시 확인해 `sessions`가 비어 있고 `blocked`에 항목이 없을 때만 적용한다.

   ```bash
   pg_dump -Fc -f <설치 전 백업 파일> <DB 이름>
   opencrab versions install
   opencrab versions install --apply
   ```

   세션이 남으면 접속 이름에 따라 `old_sessions_present` 또는 `sessions_present`로 거부한다. `retry`는 잠금 시간 초과 또는 교착으로 전체 작업을 되돌렸다는 뜻이다. 남은 작업을 찾아 멈춘 뒤 다시 실행한다.

4. 검증: 결과의 `ok`가 `true`이고 `schema_state`가 `installed`여야 한다. `problems`에 `vector_table_unprotected`가 있으면 설정한 벡터 컬렉션에 보호 트리거가 없다는 뜻이다. 정비 구간에 설치를 다시 실행한다. 이 상태의 벡터 쓰기는 `version_vector_table_unprotected` 오류로 거부된다. 검증 뒤에만 새 코드로 서비스를 시작한다.

   ```bash
   opencrab versions verify
   ```

5. 롤백: 검증에 실패하면 서비스를 계속 멈춰 둔다. 판본 객체를 직접 지우지 않는다. 되돌리는 방법은 1번 계획의 `schema_state`에 따라 다르다.

   - 새 설치(`absent`에서 시작)이고 판본 행과 기록이 없으면 아래 **해제**로 되돌린다.

     ```bash
     opencrab versions uninstall
     opencrab versions uninstall --apply
     ```

   - 새 설치인데 해제가 거부되면(`version_rows_present`, `version_history_present`), 별도 승인 후 설치 전 덤프를 빈 DB에 복원한다. 판본 표가 없는 덤프이므로 복원한 DB의 설치 계획은 `absent`다. 서비스 설정을 그 DB로 바꾼 뒤에 서비스를 시작한다.

     ```bash
     createdb <빈 DB 이름>
     pg_restore -d <빈 DB 이름> <설치 전 백업 파일>
     opencrab versions install
     ```

   - 기존 설치(`installed`에서 시작)를 보완하다 실패했으면 해제하지 않는다. 해제는 원래 있던 판본 설치까지 지운다. 별도 승인 후 3번에서 만든 덤프를 [docs/live-backup.md의 PostgreSQL 판본 저장소 절](./live-backup.md#postgresql-판본-저장소) 3번 전체(빈 DB 복원, `rotate-epoch`, digest 대조, 서비스 설정 전환)로 복원한다.

   복원하면 백업 이후 쓰기가 사라진다. 복원 명령은 [3절](#3-이관-절차-색인)대로 운영 env 파일을 막고 복원 대상을 환경변수로 준다.

**설치 뒤의 동작**: MCP, REST, CLI, by-pack 적재기의 판본 쓰기가 PostgreSQL 판본을 기록한다. 판본 이관(`versions migrate`)은 단일 SQLite만 지원한다. PostgreSQL 설정에서 이 명령은 `unsupported_backend`로 끝난다. 그 전에 [3절](#3-이관-절차-색인)의 `LOCAL_DATA_DIR` 검사가 있어서, 이 값이 실재하는 디렉터리가 아니면 `version_write_unavailable`로 끝난다. 쓰기 함수에 이관 인자를 직접 주면 `version_write_unavailable`이다. 혼합 검색(`ontology_query`, `/api/query`, `opencrab query`)은 단일 SQLite와 같은 시점 판정으로 판본을 고른다. 벡터 레그는 수용 개정본 집합에서 정확 순위로 개정본 후보를 고르고, 일반 행은 HNSW 색인 후보를 쓴다. 일반 행 후보가 요청 수보다 적으면 정확 순위로 바꾼다. PostgreSQL 문서 저장소에는 노드 BM25 DB 색인이 없다. 그래서 판본 범위의 노드 BM25는 개정본 적중을 버리고 저하 경고 하나를 낸다. 판본 팩의 fork는 현재 판본을 복사한다. 검색과 fork는 판본 쓰기와 같은 배치 판정을 쓴다. 네 저장소가 한 스키마로 묶여야 하고, 등록부와 벡터 표가 그래프 스키마에서 보여야 하고, 설치와 벡터 보호 트리거가 완전해야 한다. 판정을 통과하지 못한 저장소에서 검색은 그 저장소들이 쓰는 스키마에 판본 행이 있으면 `version_read_unavailable`로 거부한다. 판본 행이 없으면 판본 없는 저장소와 같다. fork는 판본 표가 있는 저장소에서 판정을 통과하지 못하면 판본 표를 읽기 전, 대상 예약 전에 `version_fork_unsupported`로 거부한다. 판본 표를 설치하지 않은 저장소의 동작은 바뀌지 않는다. 그런 저장소에 판본을 쓰는 호출은 `version_write_unavailable`로 거부한다. 설치한 PostgreSQL의 팩 삭제는 예외다. 판본 표를 설치한 뒤에는 판본이 없는 팩도 삭제할 때 등록부와 구성 행을 한 트랜잭션에서 지운다. 설치 전과 달리 팩 등록부 행도 함께 지운다. 판본 보호를 설치한 모든 벡터 컬렉션에서 그 팩의 벡터를 지운다. 기존 삭제 저널이 있으면 새 삭제를 거부한다. 설치 전에 저널을 처리한다. 판본 표가 일부만 있거나 벡터 컬렉션에 보호 트리거가 없으면 삭제도 아무것도 지우지 않고 거부한다. 설치를 다시 실행한 뒤 삭제한다.

**이미 설치한 저장소의 갱신**: #881 코드로 판본 표를 설치한 PostgreSQL에서는 이 코드부터 판본 쓰기가 열린다. 옛 코드의 검색은 판본 조건을 모르므로 판본 행이 생기면 만료와 미래 판본을 낼 수 있다([#811 I-17](./issue-811-time-migration.md)). 서비스, 작업자와 독립 CLI를 모두 새 코드로 바꾼 뒤에 첫 판본을 쓴다.

**적재 기록 표**: `version_loader_builds`가 없어도 기존 설치는 `installed`다. 계획의 `tables_to_add`에 이 표가 있으면 정비 구간에 설치를 다시 실행해 추가한다.

**보호 범위**: 판본 이력이나 판본이 소유한 구성 행이 있는 표는 `TRUNCATE`로 비울 수 없다. 일반 이관 도구는 지정한 스키마뿐 아니라 검색 경로의 다른 스키마에 판본 표가 있어도 이관을 거부한다.

**해제**: 같은 정비 구간에 `opencrab versions uninstall`로 계획을 확인한다. 계획은 읽기 전용이며 판본 행이 있어도 정상 종료하고 `blocked`에 `version_rows_present`나 `version_history_present`를 낸다. 판본 행과 양의 순번 기록, `version_loader_builds`의 적재 기록이 모두 없을 때만 `opencrab versions uninstall --apply`를 실행한다. 행이나 기록이 남아 있으면 적용이 같은 이름의 오류로 거부한다. 적재 기록 표에 행 보안 정책이나 별도 트리거, 추가 색인이 있으면 `unexpected_object`로 거부한다. 재설치를 위해 `packs.incarnation`, `packs.member_gen`, `pack_incarnation_seq`를 남긴다. 판본 행이나 기록이 있으면 설치 전 백업을 복원한다.

**백업과 복원**: 판본 표가 있는 DB는 검증 명령이 내보낸 스냅숏으로 덤프하고, 복원한 DB는 서비스를 연결하기 전에 기록선 `epoch`를 바꾼다. 명령과 확인 순서는 [docs/live-backup.md의 PostgreSQL 판본 저장소 절](./live-backup.md#postgresql-판본-저장소)에 있다. 쓰기 가능한 사본도 같은 순서를 따른다.

## 13. 엣지 팩 색인과 옛 코드로 되돌리기

그래프 저장소의 색인 `idx_edges_pack`은 팩 하나의 엣지 조회가 표 전체를 훑지 않게 한다(#822). 이관 명령은 없다. 색인이 없는 SQLite 저장소에 처음으로 그래프를 쓰는 호출이 그 쓰기 트랜잭션 안에서 한 번 만든다. 그 호출은 엣지 수에 비례하는 시간만큼 늦어지고, 그동안 다른 쓰기는 기다린다. 저장소를 열거나 읽기만 하는 명령은 만들지 않는다. 색인이 없어도 조회 결과와 쓰기는 같다. PostgreSQL 저장소는 이 색인을 받아들이지만 만들지 않는다. PostgreSQL에서는 이 색인이 있으면 엣지 속성을 갱신할 때 정렬 없는 읽기(`export_edges`)의 순서가 바뀐다. 이웃 조회(`find_neighbors`)는 스스로 순서를 정하므로 바뀌지 않는다(#937).

- 만들지 못하면 `edge pack index not built` 경고를 남긴다. 손상 JSON 엣지 행이 있거나 SQLite의 임시 폴더(`SQLITE_TMPDIR`, `TMPDIR`, `/var/tmp`, `/tmp`)에 쓸 수 없는 경우다. 원래 쓰기는 이어지고, 같은 저장소 객체는 다시 시도하지 않는다. 입출력 오류처럼 SQLite가 트랜잭션 전체를 되돌리는 실패에서는 그 쓰기도 실패로 보고된다. 다음 쓰기는 색인 없이 이어진다.
- 손상 JSON 엣지 행이 있으면 색인은 그 행을 고칠 때까지 생기지 않는다. 그래프 저장소 객체마다 첫 그래프 쓰기에서 한 번 시도하고, 시도마다 엣지 표를 최대 한 번 읽으며 경고를 하나 남긴다. 그동안 쓰기 잠금을 쥔다. 조회, 쓰기, 삭제와 이동은 색인이 없던 때와 같다. 아래 문장으로 그런 행을 찾는다. SQLite 3.42 이상에서는 색인을 막지 않는 JSON5 행도 함께 나온다. SQL로 고치거나 지운 뒤 저장소를 여는 프로세스를 다시 시작하면 다음 쓰기가 색인을 만든다.
- 색인이 생긴 뒤에는 SQLite가 손상 JSON 엣지 행의 삽입과 수정을 거부한다.
- 팩 삭제, 팩 이동과 이관 적용은 그래프를 직접 바꾸며 색인을 만들지 않는다. 그 뒤의 노드나 엣지 쓰기가 만든다.
- 팩 삭제는 색인이 있어도 엣지 표 전체를 읽는다. 중복 키 검사와 독립 대조가 전량을 보기 때문이다.

```sql
SELECT from_id, relation, to_id FROM graph_edges WHERE NOT json_valid(properties);
```

큰 단일 SQLite 저장소에서는 배포 뒤 첫 적재가 쓰기 잠금을 오래 쥔다. 색인 생성에 더해 FTS rowid 보호의 인증(#918)도 한 번 다시 만들기 때문이다. 색인을 만들면 `schema_version`이 바뀌어 인증이 무효가 된다. 다음 노드 쓰기는 노드 FTS 색인 전체를, 다음 원문 쓰기는 원문 FTS 색인 전체를 읽는다. 한 적재가 노드와 원문을 함께 쓰면 셋이 이어진다. 그 뒤의 적재에는 이 비용이 없다.

- 시점: 쓰기가 한가한 때 배포한다. 따로 할 일은 없다. 뒤이은 적재가 색인과 인증을 만든다. 그동안 다른 쓰기는 `WRITE_LOCK_TIMEOUT`까지 기다린다. `write.lock` 없이 DB에 직접 쓰는 도구는 SQLite의 잠금 대기 상한에서 실패하므로 그때 돌리지 않는다.
- 규모 재기: 저장소 사본에서 잰다. 운영 저장소에서 재면 그 쓰기가 비용을 치른다. [백업](./live-backup.md)을 새 폴더에 복원하고 새 코드로 작은 팩을 두 번 적재한다. 첫 적재와 둘째 적재의 시간 차이가 이 비용이다.

색인을 받아들이는 판정이 색인을 만드는 코드보다 먼저 들어갔다. 코드에 색인 이름이 있는지로 가른다.

| 코드 | 확인 | 색인이 있는 저장소 |
|---|---|---|
| 만드는 코드 | `def _ensure_edge_pack_index`가 있다 | 쓴다. SQLite에 없으면 첫 그래프 쓰기가 만든다 |
| 받아들이는 코드 | `EDGE_PACK_INDEX = `만 있다 | 쓴다. 만들지 않는다 |
| 옛 코드 | 둘 다 없다 | 새로 열면 읽기만 하고 그래프 쓰기를 거부한다 |

```bash
grep -rn "def _ensure_edge_pack_index\|^EDGE_PACK_INDEX = " <체크아웃 경로>/opencrab/stores
```

- 사전 조건: 만드는 코드를 배포하기 전에 저장소를 여는 서비스, 작업자, 타이머와 CLI가 모두 받아들이는 코드 이상이어야 한다.
- 받아들이는 코드로 되돌리기: 할 일이 없다. 색인을 지우지 않고 프로세스도 한꺼번에 멈출 필요가 없다.
- 옛 코드로 되돌리기: 저장소를 여는 프로세스를 모두 멈추고, 옛 코드를 시작하기 전에 이 색인만 지운다. 만드는 코드가 하나라도 남아 있으면 다음 그래프 쓰기가 색인을 다시 만든다. 색인이 든 백업을 복원해 옛 코드로 여는 경우도 같다. 먼저 표와 정의를 확인한다. 표가 `graph_edges`이고 식이 `pack_id`인 색인만 지운다.

단일 SQLite는 `SINGLE_SQLITE_FILE`, 다섯 파일 배치는 데이터 디렉터리의 `graph.db`에서 실행한다.

```sql
SELECT tbl_name, sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_edges_pack';
DROP INDEX IF EXISTS idx_edges_pack;
```

PostgreSQL에 이 색인을 직접 만들었다면 그래프 저장소의 스키마 이름(기본 `public`)을 붙여 지운다.

```sql
SELECT schemaname, tablename, indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = 'idx_edges_pack';
DROP INDEX IF EXISTS public.idx_edges_pack;
```

검증: 옛 코드로 서비스를 시작한 뒤 그래프 쓰기가 성공하는지 확인한다. 재현 명령: `pytest tests/test_issue822_edge_pack_index_build.py tests/test_versions_admin.py -k "822 or old_code"`.

## 14. 1.4.0에서 2.0.0으로 올리기

저장소 백엔드를 SQLite와 PostgreSQL 둘로 줄인 버전이다(#773). `STORAGE_MODE=local`이나 `pg`를 쓰고 벡터가 sqlite-vec이나 pgvector인 배포는 설정과 데이터를 바꾸지 않고 그대로 올린다. `local`의 이름은 `sqlite`로 바뀌었다. 옛 이름은 계속 받으며 프로세스마다 경고를 한 번 남긴다. 설정 이름은 새 버전이 안정된 뒤에 바꾼다. 이전 버전은 `sqlite`를 모르므로 이름을 바꾼 배포가 되돌아갈 때는 `local`로 먼저 고친다.

지운 것은 다음과 같다.

| 범위 | 지운 것 | 대신 쓸 것 |
|---|---|---|
| 설정값 | `STORAGE_MODE=docker`, `STORAGE_MODE=kuzu` | `sqlite`나 `pg`. 데이터는 [8절](#8-지운-백엔드에서-sqlite로) |
| 설정값 | `VECTOR_BACKEND=chroma` | 비워 두거나 `sqlite-vec`, `pgvector`. 벡터는 [6절](#6-chroma에서-sqlite-vec로) |
| 설정값 | `EMBEDDING_BACKEND=local`(minilm 384차원) | `openai`. 차원이 달라 원본 자료를 다시 적재한다 |
| 설정 키 | `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`, `NEO4J_DATABASE`, `MONGODB_URI`, `MONGODB_DB`, `CHROMA_HOST`, `CHROMA_PORT`, `CHROMA_COLLECTION`, `CHROMA_LOCK_TIMEOUT` | 없음. 남아 있어도 무시한다 |
| 설정 파일 | REST 앱이 저장소 루트의 `.env`와 `apps/.env`를 환경변수로 올리던 것(#88) | 현재 디렉터리의 `.env`나 표준 환경 파일. [21절](#21-rest-앱이-읽는-설정-파일) |
| 스크립트 | `migrate_to_local.py`, `migrate_graph_to_ladybug.py`, `bench_graph_backends.py`, `export_pack_graph_from_neo4j.py`, `import_pack_graph_to_neo4j.py`, `backfill_owner_id.py`, `migrate_chroma_to_sqlite_vec.py` | 팩 내보내기는 `opencrab export-neo4j-pack`(이름은 Pack v1 형식에서 온다) |
| 스크립트 | `migrate_pack_ownership.py` | `opencrab packs register`와 `opencrab packs backfill-pack-id`(#1044). 순서는 [9절](#팩-등록부가-없던-시기의-데이터) |
| 스크립트 인자 | `import_obsidian_vault.py`의 `--neo4j-*` | 설정이 고른 저장소에 쓴다. 문서도 이제 `docs/` JSON이 아니라 서비스가 읽는 문서 저장소에 쓴다 |
| 스크립트 인자 | `scripts/qa/bench_vector_backend.py`의 `--mode chroma-parity` | 없음. `--mode`가 필수가 되었다 |
| compose | `neo4j`, `mongodb`, `chromadb` 서비스 | `postgres` 하나와 `COMPOSE_STORAGE_MODE=pg` |
| 응답 키 | 원문 적재 응답(`pack_create`와 `pack_ingest`의 `text_as_node=false`, `POST /api/ingest`)의 `stores.chromadb` | `stores.vector`. 값의 뜻은 같다. 이 키를 읽는 호출자는 함께 고친다 |
| 응답 값 | `GET /api/status`의 `storage_mode`가 내던 `local` | `sqlite`. 설정에 옛 이름을 적어도 `sqlite`를 낸다. 이 값을 비교하는 호출자는 함께 고친다 |
| 파이썬 설정 값 | `get_settings().storage_mode`의 `local` | `sqlite`. `settings.is_local`은 그대로다 |
| 파이썬 인자 | `OntologyBuilder(neo4j=, mongo=)`, `HybridQuery(chroma=, neo4j=)`, `ImpactEngine(neo4j=)` | `graph=`, `docs=`, `vector=`. 위치 인자의 순서는 같다 |
| 파이썬 인자와 함수 | `ImpactEngine(sql=)`, `SQLStore`의 `save_impact`, `get_impacts`, `save_simulation` | `ImpactEngine(graph)`. 분석은 저장하지 않는다(#1072) |
| 응답 값 | 노드, 엣지와 원문을 쓴 답의 `stores.sql`이 내던 `ok`와 실패 상태 | `skipped (registry not written)` 하나. 노드와 엣지가 저장됐는지는 `stores.graph`로, 원문은 `stores.documents`로 본다. 노드와 엣지의 등록부에 쓰지 않는다([까닭](./pack-contract-layer.md#노드와-엣지의-등록부에는-쓰지-않는다-635)). 표와 이미 있는 행은 지우지 않는다 |
| 기록 | 단일 SQLite 증분 마감에서 노드와 함께 지운 엣지의 건별 경고 | `confirmed_node_cascade`는 묶음별로 확인한 합계를 정보 한 줄로 남긴다(#1347). `missing_or_owner_conflict`는 건마다 경고한다 |
| 응답 키 | `packs audit`의 `registry_missing`, `registry_type_differs` | 없음. 등록부를 보지 않는다(#635) |
| 응답 값 | `packs audit`의 `not_checked`에 있던 `vector_presence` | 없음. 검사 `vector_missing`과 `nodes_without_vector`의 수가 대신한다(#1129) |
| 응답 키 | `ontology_lever_simulate`의 `confidence` | 없음. 준 크기만으로 만든 수였고 근거가 없었다(#1072) |
| 응답 키 | `ontology_manifest`, `GET /api/manifest`, `opencrab manifest --json-output`의 `rebac`. `opencrab manifest`가 그리던 ReBAC 칸 | 없음. 이 설정을 적용하던 입구가 없었다(#1083). 읽을 수 있는 팩은 준비가 끝난(`ready`) 팩 가운데 자기 것과 공개된 것이다 |
| 파이썬 모듈 | `opencrab.ontology`의 `rebac`, `identity`, `canonicalize`. `opencrab.execution`의 `approvals`, `workflow`, `action_registry`. `opencrab.grammar.glossary`. `SQLStore`의 정책 함수와 `HybridQuery.query(subject_id=)` | 없음. 제품이 부르지 않던 코드다(#1083). 이미 있는 표와 행은 지우지 않는다. `rebac_policies` 표는 새 저장소에도 계속 만든다 |

- 사전 조건: 데이터 백업이 있다. `STORAGE_MODE`가 `docker`나 `kuzu`이면 8절을, 벡터가 Chroma이면 6절을 먼저 끝낸다.
- PostgreSQL에 팩을 쓰는 배포: 이 버전부터 한 데이터베이스에 쓰는 `LOCAL_DATA_DIR`은 하나다(#947). 처음 쓴 디렉터리가 주인이 되고 다른 디렉터리의 쓰기는 거부된다. 그 디렉터리의 `data-dir-id` 파일을 보존한다. 컨테이너에서는 `LOCAL_DATA_DIR`을 볼륨에 둔다. 옮기는 방법은 [팩 계약 문서 8절](./pack-contract-layer.md#8-한-postgresql의-팩에-쓰는-데이터-디렉터리는-하나다-947)에 있다.
- 정지 범위: 코드를 바꾸는 동안 서비스를 멈춘다.
- 명령: 코드를 옮긴 뒤 의존성까지 다시 설치한다. 의존 목록이 바뀌었으므로 `--no-deps`를 쓰지 않는다. PostgreSQL을 쓰면 `".[pg]"`를 설치한다. `crabharness`를 설치했으면 같은 커밋의 것으로 함께 올린다. 하나만 올리면 승격은 저장되지만 과금 기록이 실패한다(#115).

```bash
python -m pip install -e .
cd <체크아웃 밖의 폴더>
python -c "import opencrab; print(opencrab.__version__)"
opencrab --version
cd -
opencrab status
```

- 검증: 두 버전 출력이 모두 2.0.0이다. `opencrab status`가 모든 저장소 `OK`를 낸다. 읽기 검증 도구가 `RESULT: PASS`를 낸다.
- 롤백: `STORAGE_MODE`를 `sqlite`로 바꿨으면 `local`로 되돌린다. 서비스를 멈추고 이전 커밋으로 되돌린 뒤 다시 설치한다. SQLite 배치는 옛 코드를 시작하기 전에 [17절](#17-팩-주입-시각-열과-옛-코드로-되돌리기)의 열을 지운다. 그 밖의 데이터는 되돌릴 것이 없다.

### REST 호출자가 확인할 것

예전에 200이던 요청 가운데 아래 요청은 이제 실패로 답한다. 저장된 쓰기의 응답은 그대로다. 상태 코드의 전체 표는 [ARCHITECTURE 15절](./ARCHITECTURE.md#15-rest-쓰기의-상태-코드-927-948-952), 입력 규칙은 [ARCHITECTURE 16절](./ARCHITECTURE.md#16-rest-요청-본문의-입력-오류-644-678-1010)에 있다.

| 요청 | 이제 받는 답 | 호출자가 할 일 |
|---|---|---|
| 모델에 없는 필드가 있다 | 422. `loc`이 필드 이름을 담는다 | 그 필드를 뺀다. 예전에는 조용히 버렸으므로 결과는 같다 |
| 본문의 키나 값에 고립 서러게이트가 있다 | 422. 예전에는 자리에 따라 저장되거나 500이었다 | 짝이 없는 서러게이트를 빼거나 U+FFFD로 바꾼다 |
| `POST /api/ingest`의 `metadata`에 `NaN`이나 `Infinity`가 있다 | 422 | 그 값을 빼거나 `null`이나 문자열로 바꾼다 |
| 본문이 100단계보다 깊이 중첩됐다 | 422. JSON 해석기가 읽지 못할 만큼 깊으면 400이다. 예전에는 원문과 엣지가 950단계 근처까지 200이었다. 노드는 250단계 근처까지 200이었고, 그보다 깊으면 저장한 뒤 500이었다 | 속성을 얕게 바꾸거나 깊은 값을 JSON 문자열로 넣는다 |
| 그래프, 문서, 벡터 중 하나라도 PostgreSQL이고 `POST /api/ingest`의 `text`나 `metadata`(제목 포함)에 NUL(U+0000)이 있다 | 422 | NUL을 뺀다 |
| 노드를 만들거나 고칠 때 속성에 NUL이 있다. 그래프, 문서, 벡터 중 하나라도 PostgreSQL이면 거부한다. 엣지는 그래프가 PostgreSQL일 때만 거부한다 | 422 | NUL을 뺀다 |
| `POST /api/nodes`의 `properties.space`가 노드의 `space`와 다르다(#1169). `null`과 빈 글도 다른 값이다 | 422. `detail`이 이름을 알린다. 예전에는 그래프가 노드의 공간으로 덮고 문서와 벡터의 글에는 보낸 값이 남았다 | 그 속성을 빼거나 다른 이름으로 적는다 |
| `POST /api/ingest`의 `metadata.source_id`가 원문의 id와 다르거나 `metadata.space`가 공간의 이름이 아니다(#1169) | 422. 사용량 한도에 닿았어도 429가 아니라 422다 | 출처는 `metadata.provenance.source_ref`에 적는다. 공간은 이름을 고치거나 뺀다. 규칙은 [MCP 문서](./mcp-protocol-compat.md#그래프가-쓰는-속성-이름-1169)에 있다 |
| `POST /api/edges`에 적은 공간이 끝점 노드의 실제 공간과 다르다(#1103) | 422. `detail`이 노드의 실제 공간을 알린다. 두 id가 바뀐 것 같으면 그것도 알린다 | 실제 공간으로 고쳐 보낸다. 전에 저장된 틀린 엣지를 같은 내용으로 다시 보내도 422다. 저장된 틀린 엣지는 `opencrab packs audit`의 `edge_not_in_grammar`로 찾는다 |
| `POST /api/edges`의 엣지가 유형 스키마의 최대 개수를 넘고 선언이 `reject`다(#1093) | 422. `detail`이 요구와 지금 개수를 알린다 | 옛 엣지를 정리하거나 선언을 고친다. 배포하는 스키마에는 최대 개수가 없다 |
| 본문이 32MiB보다 크다(#1285). `/mcp`도 같다 | 413. 아무것도 쓰지 않는다 | 노드와 엣지의 묶음은 나눠 보낸다. 원문 하나가 넘으면 글을 나누고 `source_id`를 따로 준다. 같은 id로 다시 보내면 앞의 글이 바뀐다. `Connection: close`를 보내고 본문을 다 보낸 뒤에야 답을 읽는 클라이언트(Python `urllib` 등)는 413 대신 연결 끊김을 볼 수 있다. 큰 본문의 401도 같다 |
| 그래프가 노드나 엣지 쓰기를, 또는 어느 저장소도 원문을 확인하지 않았다 | 409, 500이나 503. `detail`은 `error`와 `stores`가 있는 객체다 | 2xx만 저장으로 본다. `stores`를 읽던 코드는 실패일 때 `detail.stores`를 읽는다 |

아래 거부는 예전에도 저장하지 않았고 이제 상태 코드와 본문이 다르다.

| 거부 | 1.4.0의 답 | 이제 받는 답 |
|---|---|---|
| 삭제 대기이거나 쓰는 동안 새 세대로 바뀐 팩의 쓰기 | 200과 영수증. 저장소 상태만 실패를 알렸다. 기본 팩이 삭제 대기인 원문은 500 | 409. `detail`은 `error`와 `stores`가 있는 객체다 |
| 삭제 대기인 팩의 공개 범위 변경 | 500. 본문이 없다 | 409. `detail`은 `error`와 `stores`가 있는 객체다 |
| 소유자를 읽을 수 없는 id의 쓰기 | 422. `detail`은 문자열이다 | 503. `detail`은 `error`와 `stores`가 있는 객체다 |
| 토큰이 없거나 틀리고 본문도 JSON이 아닌 요청(#1285) | 422나 400 | 401. 토큰을 본문보다 먼저 확인한다 |
| `write.lock`을 얻지 못해 시작하지 못한 쓰기(#1054) | 500 | 503과 `Retry-After`. `detail.error`가 다시 보내라고 알린다. `/api/versions`는 `detail.detail`이 알린다 |

첫째 거부를 200으로 받던 호출자는 그 쓰기가 저장되지 않았으므로 다시 보낸다. 소유자를 읽을 수 없는 거부의 `detail`을 문자열로 읽던 호출자는 `detail.error`를 읽는다. `Retry-After`가 있는 503은 그 시간 뒤에 같은 요청을 다시 보내면 된다.

`POST /api/impact`의 응답은 아래 `ontology_impact`와 같이 바뀐다. 계산하는 동안 읽을 수 있는 팩이 계속 줄면 503이고 `detail.error`가 `read_scope_changed`다. `GET /api/nodes`와 `GET /api/edges`도 같다(#1316).

`POST /api/query`는 실행한 검색이 모두 실패하면 503이고 `detail.error`가 `search_failed`다(#1128). 예전에는 200과 빈 결과였다. 일부만 실패하면 200이고 `warnings`에 실패한 단계의 줄이 있다.

`POST /api/query`의 공백뿐인 `question`과 `POST /api/impact`의 표에 없는 `change_type`은 422다(#1148). 예전에는 관련 없는 결과나 기본 분류로 200이었다. `spaces`에 문법에 없는 이름이 있거나 `offset`이 `limit` 이상이면 `warnings`가 알린다.

### MCP 호출자가 확인할 것

- 인자의 값도 도구의 `inputSchema`와 대조한다(#1148). 글자 자리의 수, 참거짓 자리의 0과 1이나 `"true"`, 목록 자리의 글자, 허용 값에 없는 공간 이름과 `change_type`은 실행하기 전에 오류다. 예전에는 글자로 바꿔 쓰거나 0건, 다른 답을 주었다. 5.0 같은 정수는 그대로 받는다. 규칙은 [MCP 문서](./mcp-protocol-compat.md#toolscall-인자-검증-627-1148)에 있다.
- 공백뿐인 `question`은 오류다. `offset`이 `limit` 이상이거나 80보다 큰 `limit`으로 재순위의 상한 80건이 차면 `ontology_query`의 `warnings`가 알린다. `ontology_list_nodes`와 `ontology_list_edges`에 쓸 수 없는 `pack_id`를 주면 `warnings`가 있다(#1148).
- `ontology_list_edges`에 `pack_id`나 `pack_family`를 주면 전보다 엣지가 더 나올 수 있다(#1297). 고른 팩에 속한 엣지 가운데 읽을 수 있는 다른 팩의 노드로 이은 것이 더해진다. 전에는 두 끝이 모두 고른 팩이어야 했고, 빠진 것을 알리지 않았다. 두 끝이 모두 고른 팩이라고 믿던 코드는 `source_props`와 `target_props`의 `pack_id`를 각각 고른 팩과 견준다. 두 끝끼리 견주면 모자란다. 이 팩의 엣지가 다른 팩의 노드 둘을 이을 수도 있다. 전에 나오던 엣지와 차례는 그대로이므로 `limit`에서 잘리는 자리만 앞당겨질 수 있다.
- `ontology_list_edges`가 `node_id`와 `offset`을 받는다(#1340). `node_id`를 준 답은 두 끝의 속성을 `id`, `name`, `space`, `pack_id`만 싣는다. 주지 않은 답은 그대로다. 그래프 저장소를 직접 만들어 쓰는 코드는 `export_edges_scoped`에 두 인자를 더해야 한다.
- `ontology_list_nodes`, `ontology_list_edges`, `content_pack_list`의 음수 `limit`은 오류다(#1299). 전에는 앞의 둘이 빈 쪽을, `content_pack_list`가 전부를 주었다. 전부가 필요하면 `query` 없이 `limit`을 빼고 부른다. `ontology_query`의 최상위 `warnings`에 팩 고르기의 경고가 더 있다. 전에는 `pack_filter.warnings`에만 있었다. `ontology_manifest`의 모르는 이름 오류의 글에 한 문장이 더 있다. `allowed`는 그대로다.
- `content_pack_list`의 `query`가 전보다 팩을 더 찾는다(#1298). 띄어쓰기가 다른 이름, 설명에서 조사와 붙은 긴 이름, 한 글자 이름이다. `score`에 소수가 있을 수 있다.
- 선택 인자의 `null`은 생략과 같다(#1177). `ontology_query`의 `use_bm25`, `use_fts`, `use_rerank`, `include_pack_provenance`, `include_canonical_ids`와 `pack_create`, `pack_ingest`의 `text_as_node`는 기본값이 참인데 예전에는 `null`을 거짓으로 읽었다. 끄려면 `false`를 보낸다. `limit`과 `offset`의 `null`은 오류였고 이제 기본값이다.
- `pack_ingest`와 `pack_create`는 `nodes`와 `edges`의 항목에서 모르는 키, 빠진 키, 글자가 아닌 id, 유한하지 않은 수, 짝이 없는 서로게이트를 거부하고 자리와 까닭을 알린다(#1166). 예전에는 `properties` 밖의 속성을 버리고 성공으로 답했고, `null`인 id를 `None`으로, 서로게이트를 물음표로 바꿔 저장했다. `pack_ingest`는 나머지 항목을 저장하고 `reject_codes`에 `invalid_item`을 준다. `ontology_add_node`, `ontology_add_edge`, `harness_promotion_apply`, `crabharness promotion-apply`도 같다. 규칙은 [MCP 문서](./mcp-protocol-compat.md#항목의-모양-1166)에 있다.
- `harness_promotion_apply`는 모양이 틀린 항목이 있어도 묶음 전체를 거부하지 않는다(#1464). 그 항목만 `errors`에 자리와 까닭으로 알리고 나머지를 쓴다. 예전에는 필수 키가 빠졌거나 `properties`가 객체가 아닌 항목 하나로 아무것도 쓰지 않았다. `error`가 있으면 저장이 없다고 보던 코드는 `summary`를 본다.
- 노드의 `properties.space`가 노드의 `space`와 다르면 거부한다(#1169). 예약된 이름을 거부하는 문장이 바뀌었다. `reserved graph property`와 정확히 같은지 보던 코드는 앞부분만 본다. 뒤에 이름과 할 일이 붙는다. `packs audit`에 경고 `property_space_differs`가 더 있다. 규칙은 [MCP 문서](./mcp-protocol-compat.md#그래프가-쓰는-속성-이름-1169)에 있다.
- `pack_ingest`에서 엣지 식별 충돌(`edge_identity_conflict`), 다른 팩의 노드에 닿은 엣지(`foreign_pack_identity`, #1158), 다른 유형의 노드가 쓰는 id의 `text_as_node: false` 본문(`node_identity_conflict`)은 이제 `retryable: false`다(#1166). 예전에는 다시 보내라고 답했다.
- `pack_ingest`에서 문법이 거부한 노드와 id가 같은 본문은 그 id 대신 `<id>#text`에 저장된다(#1184). 본문의 id는 `evidence_node`로 읽는다. `text_as_node: false`면 저장하지 않고 다른 `source_id`로 보내라고 답한다. 그 id에 이미 노드가 있거나 id가 길어 노드를 만들지 않으면 둘 다 전과 같다. 예전에는 본문이 그 id를 차지해 고친 노드를 저장할 수 없었다. 이미 그렇게 저장된 본문은 그대로다. 그 노드는 다른 id로 보낸다. 규칙은 [MCP 문서](./mcp-protocol-compat.md#거부된-노드와-같은-id의-본문-1184)에 있다.
- `pack_fork`의 `title`, `description`, `new_pack_id`에 짝이 없는 서로게이트가 있으면 거부한다(#1184). 예전에는 물음표로 바꿔 저장했다.
- `pack_fork`는 `source_id` 없이 온 글의 id(`<팩 id>:doc:<지문>`)를 사본에서 새 팩 id로 시작하게 하고, `pack_create`의 글에 있던 원본의 제목을 사본의 제목으로 바꾼다(#1232). 판본의 논리 대상인 글은 바꾸지 않는다. 이미 만든 사본은 그대로다. 옛 코드의 `packs audit`는 새 사본의 벡터를 `vector_text_differs`로 센다. 그 벡터는 옳으므로 옛 코드로 되돌린 동안에는 `packs repair-rows`로 고치지 않는다. 규칙은 [팩 계약](./pack-contract-layer.md#포크가-남기는-것-1171)에 있다.
- #657보다 앞의 판에서 원격 임베딩이 멈춘 동안 쓴 긴 글의 벡터는 앞부분만 담고 있을 수 있다. `scripts/find_truncated_vectors.py`로 찾고 단일 SQLite에서는 `packs repair-rows --all --rebuild-vectors`로 고친다([절차](issue-967-truncated-vectors.md#고치기)).
- 도구 인자를 100단계보다 깊이 중첩하면 저장하지 않고 이유가 있는 오류를 돌려준다(#1010). 예전에는 950단계 근처까지 저장했다.
- `pack_ingest`와 `pack_create`의 `text_ingested`는 이제 저장소가 본문을 확인했을 때만 true다(#1011). 1.4.0은 저장을 시도하기만 해도 true였다. 새로 false가 되는 결과는 모두 전에도 `status: "partial"`이었다. 뜻은 [MCP 문서](./mcp-protocol-compat.md#pack_ingest의-text_ingested와-refused)에 있다.
- `pack_ingest`의 partial 결과에 `refused`가 더 있을 수 있다. `retryable`과 `reject_codes`는 그대로다.
- `ontology_add_edge`, `pack_ingest`, `harness_promotion_apply`는 엣지에 적은 공간이 끝점 노드의 실제 공간과 다르면 저장하지 않고 실제 공간을 알린다(#1103). 예전에는 문법에 없는 방향으로 저장하고 성공으로 답했다. `pack_ingest`에서는 다시 보내지 않을 거부(`grammar_rejected`)다.
- `ontology_add_edge`와 `pack_ingest`의 엣지 식별 충돌은 예외 형 이름 대신 `edge identity conflict: (<출발 id>, <관계>, <도착 id>)`를 담아 알린다(#993). 형 이름으로 충돌을 가리던 코드는 이 문구를 본다.
- 다른 팩의 노드에 닿은 엣지를 거부하는 문장은 엣지가 아니라 그 끝 노드를 가리키고 해소 방법을 담는다(#353). `pack_ingest`의 `edge_errors`는 이 거부를 예외 형 이름 대신 같은 문장으로 알린다. `already attributed to a different pack`은 두 문장에 그대로 있다.
- `tools/list`와 `include_schema` 없는 `tool_search`의 `description`은 짧은 글이다(#531). 전체 글은 `tool_search(query="<도구 이름>", include_schema=true, limit=1)`이 같은 키로 돌려준다. 도구, 인자, 응답의 키는 그대로다. [도구 카탈로그 문서](mcp-tool-catalog.md#짧은-목록과-상세-조회-531)에 있다.
- `ontology_impact`와 `ontology_lever_simulate`는 읽기만 한다(#1072). 부를 때마다 행 하나를 저장하던 것을 없앴고, 서버가 저장소를 연 뒤에는 `write.lock`을 기다리지 않는다. 저장소를 여는 첫 호출은 다른 읽기 도구와 같이 기다릴 수 있다. 응답에 `found`가 더 있다. 읽을 수 있는 팩에 노드가 없으면 `false`이고 영향 분류와 예측이 비어 있다. 1.4.0은 없는 노드에도 분류를 채워 답했다. 응답 키의 뜻은 [도구 카탈로그 문서](mcp-tool-catalog.md#분석-도구의-답-1072)에 있다.
- `ontology_query`는 같은 세션의 판을 한 결과로 접는다(#1152). 다른 판은 `metadata.folded_duplicates.versions`에 `node_id`와 `score`로 있다. `count`를 `members`의 길이로 쓰던 코드는 `members`를 센다. REST와 CLI도 같다.
- `ontology_query`의 노드 결과에서 날짜와 시각인 속성은 `text`의 `이름: 값` 줄이 아니라 `metadata`에 같은 이름으로 있다(#1295). 글에서 그 줄을 읽던 코드는 `metadata`를 읽는다. 문서에 적힌 시각은 `canonical.document_dates`에 있다.
- `ontology_query`는 글자까지 같은 글을 담은 결과를 다른 팩의 것이어도 한 결과로 접는다(#1303). 원문 행 없이 노드의 `text`로만 저장된 글도 같다(#1301). 나머지는 `metadata.folded_duplicates.members`에 자기 `metadata.pack_id`와 함께 있다. 팩마다 결과가 하나씩 있다고 보던 코드는 `members`도 읽는다.
- `ontology_query`의 `metadata.folded_duplicates.members` 항목에서 글이 대표의 `text`에 그대로 있으면 `text` 키가 없다(#1323). `members[].text`를 읽던 코드는 키가 없으면 대표의 `text`를 읽는다. 그 항목의 `truncation`에도 글의 자리와 위치자가 없다. REST와 CLI도 같다.
- `ontology_query`는 본문이 `text`가 아닌 속성(`Claim`의 `statement`, 개념의 `description` 등)에 있는 노드도 보이는 글이 글자까지 같으면 한 결과로 접는다(#1325). 나머지는 `members`에 있다.
- `ontology_query`는 본문 없는 세션 기록(LogEntry) 자리에 그 세션의 본문 노드를 보인다(#1217). 자리와 점수는 그대로이고 `node_id`, `text`, `metadata`가 본문 노드의 것이다. 기록의 id는 `metadata.folded_duplicates.versions`에 있다. 결과에서 LogEntry의 id나 속성(끝난 때 등)을 읽던 코드는 그 id로 `ontology_get_node`를 부른다. 기록만 차례로 읽는 일은 `ontology_list_nodes`가 한다. REST와 CLI도 같다. 본문이 실리므로 응답이 커진다. 상한을 넘으면 MCP, REST와 `--json-envelope`은 이어받기로 나뉘고, 목록만 내는 `query --json-output`은 `response_too_large`이므로 `--limit`을 줄이거나 `--json-envelope`을 쓴다.
- `pack_ingest`에 같은 본문을 제목만 바꿔 다시 보내면 사본을 만들지 않고 `warnings`로 알린다(#1152). `#text` 자리까지 다른 제목이 있던 요청은 전에 `derived_id_conflict`였고 이제 성공이다.
- `pack_ingest`에 `source_id` 없이 `text_as_node: false`로 보낸 글이 자동 id에 있는 글과 다르면 다른 id에 저장하고 `warnings`로 알린다(#1461). 본문이 같으면 저장된 제목과 노드 속성, 원문 메타데이터를 지킨다(#1472). 원문을 고치려면 `source_id`를 적는다([규칙](./mcp-protocol-compat.md#자동-id의-글을-고친-뒤-1461)).
- 읽기 응답의 노드 속성에 값이 0인 `degree`가 없다(#1155). 생산자가 값을 주지 않은 노드이고, 이웃이 없다는 뜻이 아니었다. 이 이름을 늘 읽던 코드는 없는 경우를 다룬다.
- `write.lock`을 얻지 못한 쓰기 도구의 오류는 `WriteLockBusyError`이고 `the write did not start; send it again`을 담는다(#1054). 예전에는 `TimeoutError`였다. 이 형 이름으로 가리던 코드는 새 이름을 본다.
- `ontology_get_node`의 응답에 `node`가 없다(#1068). 같은 내용인 `properties`를 읽는다.
- 팩을 정하지 않은 `ontology_query`의 `pack_filter.pack_ids`는 `null`이고 `pack_count`와 `scope: "all_readable"`이 있다(#1068). 목록이 필요하면 `content_pack_list`를 부른다. 팩을 정한 질의, REST와 CLI는 그대로다.
- 읽기 응답의 노드, 엣지, 결과의 `metadata`에 `owner_id`와 `user_id`가 없다(#1068). REST의 `/api/query`, `/api/nodes`, `/api/impact`도 같다. 소유 여부는 `content_pack_list`의 `is_owner`로 본다.
- REST `/api/ingest`가 `source_id` 없는 요청에 만드는 id는 `src-`로 시작하고 사용자 id를 담지 않는다(#1068). id에서 사용자를 읽던 코드는 응답의 `source_id`를 자기 기록에 남겨 쓴다. 전에 만든 id는 그대로다.
- 노드가 맞은 질의 결과의 `text`는 색인용 글이 아니라 본문 속성과 나머지 속성을 줄바꿈으로 이은 글이다(#1068). 이 글에서 속성을 가려내던 코드는 `ontology_get_node`의 `properties`를 읽는다. 노드 형과 공간은 적지 않으므로 MCP에서는 `canonical`로, REST와 CLI에서는 노드를 읽어 안다. 규칙은 [ARCHITECTURE 11절](ARCHITECTURE.md#11-질의-응답-크기-처리-511)에 있다. 이 글이 잘리면 `truncation.full_text_tool`이 `ontology_get_node`다. 전에는 `full_text_unavailable`이었다.
- 문법이 1.3.0이다. `evidence`에서 `resource`로 가는 `cites`와 `evidence`에서 `subject`로 가는 `mentions`를 받아들인다(#788). 전에는 쓰기가 거부됐고, 팩 적재는 이런 `CITES`, `MENTIONS`, `HAS_TOKEN_CATEGORY` 엣지와 `subject`에서 `evidence`로 가는 `SHOWN_IN` 엣지를 건너뛰었다. 건너뛴 엣지를 넣으려면 그 팩을 다시 적재한다. `ontology_manifest`, `GET /api/manifest`, `opencrab manifest`는 `space`와 `relation`을 받고, 인자가 없으면 전과 같은 키로 답한다(#1089).
- 문법에 `claim`에서 `concept`으로 가는 `describes`, `community`에서 `resource`로 가는 `clusters`와 `summarizes`, `lever`에서 `outcome`으로 가는 `affects`가 더 있다(#1114). `ontology_lever_simulate`의 응답에 `affected_outcomes`가 더 있다. `affects`로 이은 결과이고 방향을 모르므로 예측 수치가 없다. `affected_concepts`에는 결과 노드가 들지 않는다.
- 문법이 1.4.0이 되면서 인과를 뜻하는 관계에 `causal` 표시가 있다(#1091). 이런 엣지에 `method`와 `evidence_ids`가 없으면 쓰기의 답에 `warnings`가, `ontology_list_edges`와 `ontology_lever_simulate`의 항목에 `basis_missing`이 있다. 저장과 건수는 그대로다. 기존 팩은 `packs audit`에서 경고가 는다. `ontology_update_edge`나 `PATCH /api/edges`로 두 속성을 채울 수 있다. 파일이 원본이면 다음 증분 적재가 파일의 값으로 되돌리므로 파일도 고친다. `opencrab extract`가 `method`를 적으므로, 앞 판의 `extract`가 저장한 인과 엣지를 같은 글에서 다시 뽑으면 그 엣지는 식별 충돌로 거부되고 종료 코드가 0이 아니다(#1179). 저장된 엣지는 그대로다. 규칙은 [팩 계약 문서](pack-contract-layer.md#인과-관계의-방법과-근거-1091)에 있다.
- 검색 결과의 `metadata`와 `ontology_get_source_range`의 응답에 `provenance`가 있을 수 있다(#1092). 옛 이름의 값은 그대로 있다.
- `ontology_get_source_range`는 글자 중간에 걸린 시작과 끝을 거부하지 않고 그 글자의 첫 바이트로 내려 답한다(#1274). 그래서 답의 `offset_bytes`가 요청보다 앞일 수 있다. 이어 읽을 때는 답의 `next_offset_bytes`에서 시작한다. 요청한 시작에 답의 `length_bytes`를 더하면 글자가 빠질 수 있다.
- `ontology_get_node`의 응답에 `source`가 있을 수 있다(#1296). 같은 id의 원문의 앞부분과 `ontology_get_source_range`에 넘길 `source_locator`다. 노드가 없고 원문만 있는 id는 `found: false`에 `source`가 함께 온다(#1312). 원문을 읽지 못했으면 `warnings`가 있다. 부르는 도중에 팩이 거듭 읽기 범위에서 빠지면 `read_scope_changed` 오류다([모양](mcp-tool-catalog.md#ontology_query-결과의-글과-팩-범위-1068)). `ontology_list_nodes`와 `ontology_list_edges`도 이 오류를 낸다(#1316).
- `ontology_query`는 실행한 검색이 모두 실패하면 빈 결과 대신 `{"error": "search_failed", ...}`로 답한다(#1128). 일부만 실패하면 `warnings`에 실패한 단계의 줄이 있다. CLI `query`는 모두 실패하면 종료 코드가 1이고, 일부만 실패하면 표준 오류에 `warning:` 줄을 쓴다. 줄의 뜻은 [ARCHITECTURE 20절](ARCHITECTURE.md#20-검색-단계의-실패-1128)에 있다.
- `ontology_query`의 결과가 자료가 아닌 노드이면 `relations`가 있을 수 있다(#1151). 더 있으면 `more_relations`가 `true`다. 그만큼 응답이 길어진다. REST와 CLI도 같다.
- 노드가 맞은 질의 결과의 `text`에 지문(16진수 32자 이상)인 속성을 적지 않는다. MCP가 `canonical`을 붙이는 질의에서는 `document_id`도 적지 않는다(#1116). 값은 `ontology_get_node`에 있고, 그 id의 노드가 있으면 `canonical`에도 있다.
- `canonical.document_id`는 읽을 수 있는 노드가 있는 값만 준다(#1150). 전에는 노드에 적힌 `source_id`를 확인 없이 주었다. 노드가 없으면 `null`이고 `unresolved_fields`에 적는다.
- 제목만 맞은 근거의 `text`가 저장된 본문으로 시작하고, `metadata`에 그 본문의 `provenance`와 `document_id`가 있다(#1149). 본문이 항목 상한보다 길면 제목은 `text`에 없다. 본문만 맞은 근거에도 같은 id의 노드에 적힌 출처가 있다.
- `provenance.source_ref`에 `doi:`, `pmid:`, `pmcid:`로 시작하는 값이 있을 수 있다(#1156).
- 이 팩에 이미 있는 노드를 다른 내용으로 쓴 요청의 거부 문장이 바뀌었다(#1170). `<노드 id>: this pack already has this node; ...`로 시작하고 다른 속성의 이름과, 공간이나 유형이 다르면 저장된 것을 적는다. MCP, REST, `pack_ingest`, 승격이 같은 문장을 쓴다. `node identity conflict`나 `node id already names a different node`를 찾던 코드는 `reject_codes`의 `node_identity_conflict`나 이 문장을 본다. 거부 문장은 속성 변경 도구 [`ontology_update_node`](mcp-tool-catalog.md#노드의-속성-변경-1200)를 안내한다(#1200). REST는 `PATCH /api/nodes`다. 다른 팩의 노드와 `pack_id`가 없는 노드의 문장은 그대로다.
- 판본 쓰기의 응답에 `warnings`가 있을 수 있다. 저장된 논리 대상의 속성이 보낸 `target.properties`와 다르거나(#1170) 인과 엣지에 유효한 방법(`method`)이나 근거(`evidence_ids`)가 없을 때다(#1186).
- 공간을 지정한 질의의 `warnings`에 백필을 기다리라는 두 줄이 없다(#1191). 원문을 적재할 때 공간을 적지 않으면 `evidence`로 저장한다. 공간이 없는 행은 전처럼 공간을 지정한 질의에 나오지 않는다. 공간 이름이 틀렸다는 줄은 그대로다.
- `pack_fork`의 `unverified_refs`가 세는 것이 바뀌었다(#1171). 복사한 노드와 엣지의 속성에 남은 원본의 옛 id만 센다. 도구가 적은 `source`, 팩 밖의 참조와 섞인 글은 세지 않고, `parent_id`처럼 다른 이름의 속성과 목록이나 객체의 안은 센다. 속성 이름마다의 수인 `unverified_refs_by_property`가 더 있다. 거부의 오류에는 빠지는 것의 앞 셋과 까닭이 붙는다.
- 포크한 팩의 앵커 노드에 `forked_from`이 없다(#1171). 이미 저장된 것도 읽기 응답에서 빠진다. 소유자는 `content_pack_list`, `GET /api/packs`와 `packs list`의 `forked_from`을 읽는다. 저장된 행과 색인은 고치지 않으므로 할 일이 없다. 사본에 원본의 이름이 남을 수 있는 자리는 [계약 문서](pack-contract-layer.md#포크가-남기는-것-1171)에 있다.
- `canonical`이 `metadata`와 되풀이하는 값과, `warnings`에 이미 있는 줄의 목록인 `spaces_filter_warnings`는 남겨 두었다. 다음 주 버전에서 정한다.

### 팩을 다시 적재하면 바뀌는 것

이런 행을 한꺼번에 고치는 도구는 없다. 아래 변화는 그 팩을 증분 적재할 때 한 번 반영되고 두 번째 적재에서는 없다. 엣지는 `load_edges(..., replace_changed=True)`로 적재한다. 이 인자가 없으면 값이 달라진 엣지가 바뀌지 않고 신원 충돌로 요약에 나온다. 이미 있는 팩을 지우지 않고 전체 적재하면 값이 달라진 행이 신원 충돌로 거부된다. 판본으로 옮길 팩은 먼저 증분 적재를 한다. 그러지 않으면 계획이 `preserved_row_changed`, `preserved_edge_changed`, `preserved_edge_missing`이나 `ordinary_addition`을 낸다.

- 노드의 속성 `space`가 노드의 공간과 다르면 그 값을 저장하지 않고 요약이 건수를 알린다(#1169). 전에 문서와 벡터에 남은 값은 같은 파일의 증분 적재로 바뀌지 않는다. `packs audit`의 `property_space_differs`로 찾고, 그 노드의 다른 속성을 바꿔 증분 적재한다. 전량 적재는 그래프의 값이 같은 노드의 문서와 벡터를 다시 쓰므로 같은 파일로도 바뀐다.
- 엣지 속성의 목록이 목록으로 저장된다(#1108). 전에는 파이썬 표기의 글(`"['a', 'b']"`)이었다. `null`은 노드와 같이 빈 글이다. 전에는 `"None"`이었다. PostgreSQL에서도 큰 실수와 `-0.0`을 그대로 보낼 수 있다.
- 적재기가 속성을 바꾼 뒤에도 U+0000이 남아 있고 받을 저장소 중 하나라도 PostgreSQL이면 그 행을 `skip`으로 센다. 노드는 그래프, 문서, 벡터를 보고 엣지는 그래프만 본다. 객체를 JSON 글로 바꾸면 그 안의 U+0000은 `\u0000`으로 저장된다.
- 노드와 엣지 속성의 객체와 객체가 든 목록은 JSON 글로 저장된다(#1108). 전에는 파이썬 표기의 글이라 JSON으로 읽을 수 없었다. 이런 값이 있는 노드는 다시 임베딩한다.
- 전에 건너뛰던 엣지가 저장된다(#1114). `evidence`에서 `resource`로 가는 `LINKS_TO`와 `HAS_ATTACHMENT`는 `cites`이고 속성 `kind`가 `link`나 `attachment`다. 같은 두 노드에 두 라벨이 있으면 둘째 행은 신원 충돌로 요약에 나온다. `opencrab.pack.build`의 빌더는 같은 엣지의 둘째 호출을 알리지 않고 뺀다. 둘 다 남기려면 `CITES` 한 행에 `kind`를 `["attachment", "link"]`로 적는다. `policy`에서 `evidence`로 가는 `SUPPORTED_BY`는 `supports`, `claim`에서 `concept`으로 가는 `ABOUT`은 `describes`, `lever`에서 `outcome`으로 가는 `INFLUENCES`는 `affects`다. `community`에서 `resource`로 가는 `HAS_SESSION`은 `clusters`, `SUMMARIZES`는 `summarizes`다.
- 세 라벨은 저장되는 관계 이름이 바뀐다(#1114). `concept` 사이의 `DEPENDS_ON`은 `related_to`에서 `depends_on`으로, `policy`에서 `evidence`로 가는 `SUPPORTS`는 `cites`에서 `supports`로, `lever`에서 `outcome`으로 가는 `AFFECTS`는 `optimizes`에서 `affects`로 바뀐다. 옛 이름의 엣지는 증분 적재의 마감이 그래프에서 지운다. 엣지 등록부(`ontology_edges`)의 옛 행은 지금까지처럼 남는다. 마감하지 않으면 두 이름이 함께 남는다. 이 라벨의 행이 저장되지 않으면 옛 엣지가 남고, 그 행은 요약에 나온다. 속성에 옛 관계 이름을 `relation`으로 적은 행과, 같은 두 노드에 `SUPPORTED_BY`나 `INFLUENCES`가 먼저 저장된 행이 그렇다. 앞의 것은 파일에서 그 속성을 지우고, 뒤의 것은 두 행을 하나로 합친 뒤 다시 적재한다.
- 빌더의 `Pack.ev()`는 청크의 `metadata`에 자기 길이인 `char_start`와 `char_end`를 더 적지 않는다(#1092). 새 빌더로 다시 만든 팩은 청크의 속성이 한 번 다시 쓰인다. 본문이 같으면 다시 임베딩하지 않는다.
- `opencrab.pack.build`의 빌더로 만든 팩 파일은 재적재만으로 바뀌지 않는다(#1114). 빌더는 이미 바꾼 관계를 `label`에 적고, 문법에 없던 엣지는 파일에 넣지 않는다. 이런 팩은 원본에서 다시 빌드한 뒤 증분 적재한다. 엣지의 `label`이 소문자 관계이고 `properties.source_label`이 `AFFECTS`, `DEPENDS_ON`, `SUPPORTS` 같은 원래 라벨이면 이 경우다.
- 빌더가 `contradicts`를 저장한다(#1167). `claim`에서 `evidence`나 근거가 있는 `resource`로 적은 `contradicts`는 `evidence`에서 `claim`으로 가는 `contradicts`가 된다. 전에는 `EVIDENCED_BY`였다. 반박이 근거로 저장된 팩은 원본에서 다시 빌드한 뒤 증분 적재하고 마감한다.
- 정책에서 근거나 근거가 있는 자료로 적은 `contradicts`도 빌더가 저장한다(#1192). 근거에서 정책으로 가는 관계다. `grade_pack`은 이 엣지를 세지만 반박은 정책의 기본 근거 요구를 채우지 않는다. 첫 행이 거부된 노드 id의 뒤 행도 근거로 세지 않으므로 추적성 점수가 내려갈 수 있다. 전에 빠진 반박을 복구하려면 원본에서 팩을 다시 빌드하고 증분 적재한다.
- `predict_grammar_fit`의 답에 `skipped_nodes`(#1137)와 `skipped_edges`(#1353)가 있다. 답의 키 목록을 검사하는 코드는 두 키를 추가한다. 건너뛴 행만으로는 `pass`가 바뀌지 않는다. 끝점 id가 없거나 문자열이 아니면 전처럼 `missing_endpoint`로 세고 `pass`는 거짓이다. `properties`만 틀린 행도 문법을 검사한다.
- 노드와 엣지의 `properties`, 청크의 `metadata`에 빈 목록, 빈 문자열, `0`, `false`를 쓰면 전처럼 빈 객체로 읽는다.
- 전량과 증분 적재는 행의 모양이 틀리면 그 파일을 쓰기 전에 `PackSchemaError`를 낸다. [파일 검사](pack-contract-layer.md#쓰기-전-파일-검사-1353)에 나온 위치를 고쳐 다시 적재한다. 예외가 나면 마감을 하지 않는다. 전에는 id가 빈 글자인 노드는 그 행만 건너뛰었고, id가 빈 글자인 청크는 빈 id로 저장했다. 지금은 둘 다 파일을 거부한다. 벡터 저장소가 없어 청크를 건너뛸 때도 파일의 배치와 행을 본다.
- 빌더가 만드는 파일이 `edge()`와 `ev()`의 호출 순서에 달리지 않는다(#1167). `edge()`의 두 끝은 먼저 등록한다. 단, 주장이나 정책에서 `contradicts`로 가리킨 근거는 뒤에 `ev()`나 `node()`로 등록해도 된다. `validate()`와 `save()`가 엣지의 대상을 정한다. 근거를 뒤에 더한 `resource`를 가리킨 근거 추적 엣지도 그 `resource`의 첫 근거로 간다. `evidence`와는 문법에 맞지 않고 `resource`와는 맞는 라벨은 `resource`로 가는 엣지로 남는다. 전에는 빠졌다.
- 빌더의 `validate()`와 `save()`가 `뜻이 바뀐 라벨`을 라벨마다 센다(#1167). 근거를 뜻하지 않는 라벨이 `EVIDENCED_BY`로 저장되거나, 근거를 뜻하는 라벨이 근거가 없는 `resource`를 가리켜 다른 관계로 저장되는 경우다. 결과는 전과 같다. 다른 라벨을 쓰거나 `ev()`로 근거를 더한다.
- 같은 파일에 id가 같고 내용이 다른 노드 행이 있으면 첫 행만 저장한다(#1168). 전에는 증분 적재를 돌릴 때마다 저장된 값이 두 행 사이를 오갔다. 이런 노드 행과 청크 행은 적재할 때마다 `err`로 세고 요약에 id를 적는다. 게이트 `dangling`은 엣지와 청크 행의 최상위 필드 가운데 저장되지 않는 것이 있으면 위반으로 답한다. 요약의 줄은 [팩 계약 6-3절](pack-contract-layer.md#요약이-알리는-것-1168)에 있다.

### 저장된 분석 기록

`impact_records`와 `lever_simulations` 표와 이미 있는 행은 그대로 둔다. 이 행을 읽는 제품 코드는 없다. `impact_records`의 행에는 분석할 때 본 이웃 노드 속성의 사본이 있으므로, 그 노드를 지워도 사본은 남는다. 남기지 않으려면 백업한 뒤 서비스를 멈추고 다음 SQL을 실행한다. 표는 지우지 않는다.

```sql
DELETE FROM impact_records; DELETE FROM lever_simulations;
```

## 15. 원문 변경 기록과 옛 코드로 되돌리기

문서 저장소의 표 `doc_source_changes`와 트리거 셋은 저장이 끼어도 다음 검색이 원문 FTS 행 지도를 전부 다시 만들지 않게 한다(#955). 동작은 [원문 FTS 문서 3절](issue-814-fts-scope-stats.md#3-흐름-opencrabstores_source_fts_rankpy)에 있다. 이관 명령은 없다. 기록이 없는 SQLite 저장소에 처음으로 원문을 저장하는 호출이 그 쓰기 트랜잭션 안에서 만든다. 옛 행을 채우지 않으므로 만드는 시간은 저장소 크기와 무관하다. 저장소를 열거나 읽기만 하는 명령은 만들지 않는다. 기록이 없어도 검색 결과는 같고 느릴 뿐이다. PostgreSQL 저장소는 바뀌지 않는다.

- 만들지 못하면 `source change log not built` 경고를 남긴다. 원래 저장은 이어지고, 같은 저장소 객체는 다시 시도하지 않는다. 입출력 오류처럼 SQLite가 트랜잭션 전체를 되돌리는 실패에서는 그 저장도 실패로 보고된다.
- 트리거는 `doc_sources`에만 있다. FTS5의 그림자 표에 트리거가 있으면 방어 모드의 연결이 DB 전체를 읽지 못한다. `sqlite3` 명령줄 도구는 방어 모드가 기본이다.
- FTS5의 `rebuild` 명령은 기록의 표지를 지운다. 다음 원문 저장이 기록을 다시 만들고, 그때까지는 커밋마다 지도를 새로 만든다.
- 표는 최근 16384행만 남긴다. 파일 크기는 더 늘지 않는다.
- 표를 만들면 `schema_version`이 바뀌지만, 그때 유효한 FTS rowid 보호의 인증(#918)은 같은 트랜잭션에서 이어 적는다. 그래서 배포 뒤 첫 쓰기가 FTS 색인 전체를 다시 읽지 않는다. 아래 문장으로 기록을 지우는 일은 인증을 무효로 만든다. 그 뒤의 첫 노드 쓰기와 첫 원문 쓰기는 한 번씩 색인 전체를 읽는다. 시점과 규모를 재는 방법은 [13절](#13-엣지-팩-색인과-옛-코드로-되돌리기)과 같다.
- 표만 지우면 트리거가 남아 원문의 삭제, 팩 이동과 직접 수정이 `no such table`로 실패한다. 다음 원문 저장이 표와 트리거를 다시 만들면 풀린다. 지울 때는 아래 문장을 모두 쓴다.

단일 SQLite의 쓰기 검사는 모르는 트리거가 있는 저장소의 쓰기를 거부한다. 그래서 기록을 받아들이는 판정이 만드는 코드보다 먼저 들어갔다.

| 코드 | 확인 | 기록이 있는 단일 SQLite |
|---|---|---|
| 만드는 코드 | `def _ensure_source_change_log`가 있다 | 쓴다. 없으면 첫 원문 저장이 만든다 |
| 받아들이는 코드 | `_source_change_log.py`만 있다 | 쓴다. 만들지 않는다 |
| 옛 코드 | 둘 다 없다 | 읽기만 하고 쓰기를 거부한다 |

```bash
ls <체크아웃 경로>/opencrab/stores/_source_change_log.py
grep -n "def _ensure_source_change_log" <체크아웃 경로>/opencrab/stores/local_sql_doc_store.py
```

- 사전 조건: 만드는 코드를 배포하기 전에 단일 SQLite를 여는 서비스, 작업자, 타이머와 CLI가 모두 받아들이는 코드 이상이어야 한다.
- 받아들이는 코드로 되돌리기: 할 일이 없다. 트리거가 계속 적으므로 다시 올려도 이어진다.
- 옛 코드로 되돌리기: 저장소를 여는 프로세스를 모두 멈추고, 옛 코드를 시작하기 전에 기록을 지운다. 만드는 코드가 하나라도 남아 있으면 다음 원문 저장이 다시 만든다. 기록이 든 백업을 복원해 옛 코드로 여는 경우도 같다. 다섯 파일 배치는 지우지 않아도 옛 코드가 쓴다.

단일 SQLite는 `SINGLE_SQLITE_FILE`, 다섯 파일 배치는 데이터 디렉터리의 `doc_store.db`에서 실행한다. 표보다 트리거를 먼저 지운다. 원문과 색인은 바뀌지 않는다. `doc_sources_fts_data`에 남는 빈 표지 행 하나는 FTS5와 옛 코드가 읽지 않는다.

```sql
BEGIN IMMEDIATE;
DROP TRIGGER IF EXISTS doc_source_changes_ai;
DROP TRIGGER IF EXISTS doc_source_changes_au;
DROP TRIGGER IF EXISTS doc_source_changes_ad;
DROP TABLE IF EXISTS doc_source_changes;
COMMIT;
```

검증: 아래 문장의 결과가 0이고, 옛 코드로 서비스를 시작한 뒤 원문 저장이 성공하는지 확인한다. 재현 명령: `pytest tests/test_issue955_fts_row_map.py tests/test_issue955_source_change_log.py -k "creat or drop or guarded or old or removal"`, 실제 옛 코드는 `pytest tests/test_versions_admin.py -k old_code`.

```sql
SELECT count(*) FROM sqlite_master WHERE name LIKE 'doc_source_changes%';
```

## 16. 문서 저장소의 선택 색인

문서 저장소는 팩이나 사용자 하나의 행을 찾을 때 색인이 없으면 표 전체를 읽는다. 원문 표의 메타데이터는 본문 뒤에 있어 본문까지 지나간다. 아래 색인이 이 조회의 시간을 다른 팩과 사용자의 양에서 떼어 놓는다(#975, #1056). 색인이 없어도 결과와 쓰기는 같고 느릴 뿐이다. 새 SQLite 저장소는 처음부터 색인을 가진다. 있는 저장소를 열거나 쓰는 일은 색인을 만들지 않는다. 운영자가 때를 골라 만든다.

| 색인 | 표를 읽지 않게 되는 일 |
|---|---|
| `idx_doc_nodes_pack` | 팩 하나의 노드 문서 수, 적재의 노드 비교, 새 팩 id에 남은 내용이 있는지의 확인(#920), 팩 진단 |
| `idx_doc_sources_pack`, `idx_doc_sources_source` | 팩 하나의 원문 목록과 수, 같은 확인과 진단. `source`는 팩 태그가 없는 원문의 소속이다. 원문의 목록과 수는 둘이 모두 있어야 빨라진다 |
| `idx_doc_nodes_owner`, `idx_doc_sources_user` | `GET /api/usage`의 노드와 원문 수. 무료 등급의 원문 수 제한은 `write.lock` 안에서도 센다 |
| `idx_audit_subject` | `GET /api/usage`의 질의 수와 최근 활동 |

```bash
opencrab packs document-indexes                              # 여섯 색인의 유무. DB의 내용을 바꾸지 않는다
opencrab packs document-indexes --apply                      # 없는 것을 모두 만든다
opencrab packs document-indexes idx_doc_nodes_pack --apply   # 적은 것만 만든다. 여럿을 적을 수 있다
opencrab packs document-indexes idx_audit_subject --drop --apply   # 적은 것만 지운다. 이름이 없으면 모두 지운다
```

서비스와 같은 환경 변수로 실행한다. 단일 파일과 다섯 파일 배치에서 같다. 이미 그 상태인 색인은 그대로 둔다. 이름이나 띄어쓰기가 달라도 정의가 같은 색인이 있으면 있는 것으로 보고, 지울 때 함께 지운다. `--apply` 없는 실행의 `names`가 그런 색인의 이름을 모두 내고, `--apply`의 `changed`가 실제로 만들거나 지운 이름을 낸다. 정한 이름을 다른 정의가 쓰고 있으면 아무것도 바꾸지 않고 종료 코드 1로 끝난다.

- 정지 범위: 다섯 파일 배치에서는 서비스를 멈추고 실행한다. REST의 감사와 사용량 기록은 이 배치에서 `write.lock` 없이 `doc_store.db`에 쓴다. 만드는 시간이 SQLite의 잠금 대기 상한(5초)을 넘으면 그 기록을 잃는다. 단일 파일에서는 이 기록도 `write.lock`을 기다리므로 멈추지 않아도 된다.
- 백업: 만들기 전에 [백업](./live-backup.md)을 만든다. 도중에 끊기면 색인은 앞 상태로 돌아간다. 한 번의 실행이 한 트랜잭션이다. 다섯 파일 배치의 명령은 그 앞에 서비스와 같은 방법으로 저장소를 열므로, 빠진 검색 색인을 채우는 일은 따로 확정될 수 있다. 새 저장소를 처음 만들다가 끊기면 이 색인들이 빠질 수 있다. 그때도 이 명령으로 만든다.
- 잠금: 걸리는 시간은 세 표의 행 수와 원문 본문의 크기에 비례한다. 그동안 `write.lock`을 쥔다. 서비스와 CLI의 쓰기는 `WRITE_LOCK_TIMEOUT`까지 기다리고, 이미 연 저장소의 읽기는 이어진다. 잠금 시간을 나누려면 색인을 나눠 만든다. 규모는 저장소 사본에서 잰다. 출력의 `seconds`는 잠금을 기다린 시간을 포함한다.
- 크기: 색인은 행마다 태그 값과 행 번호를 담는다. `idx_audit_subject`는 시각과 종류도 담고 행이 가장 많은 표에 있어 보통 가장 크다. REST 사용량을 쓰지 않으면 이 색인과 사용자 색인 둘을 만들지 않아도 된다. 만드는 동안 WAL과 임시 폴더에도 색인의 크기만큼 더 쓴다. 지워도 파일은 줄지 않고 빈 페이지를 다시 쓴다.
- 쓰기: 노드 문서, 원문과 감사 기록의 쓰기가 색인의 항목도 고친다.
- 손상 JSON: 고른 색인의 표에 SQLite가 JSON으로 읽지 못하는 행(1000단계를 넘게 중첩된 값도 든다)이 있으면 표 이름을 내고 실패하며 색인은 생기지 않는다. 그 행은 `SELECT rowid FROM doc_nodes WHERE NOT json_valid(properties)`로 찾는다(원문은 `doc_sources`와 `metadata`). 고치거나 지운 뒤 다시 만든다. 색인이 생긴 뒤에는 SQLite가 그런 행의 삽입과 수정을 거부한다. 감사 기록의 색인은 JSON을 읽지 않는다.
- 통계: 표에 `ANALYZE`의 통계가 있으면 명령이 그 표의 통계를 다시 만들고, 이 색인들의 통계는 값 하나에 열 행이라고 적는다. `ANALYZE`는 값 하나의 평균 행 수만 적는다. 팩이나 사용자가 적거나 `source`가 없는 원문이 많으면 평균이 커져 SQLite가 색인 대신 표를 훑는다. 통계가 없는 저장소에는 만들지 않는다. 명령 뒤에 `ANALYZE`를 직접 실행하면 평균으로 돌아간다. 그때는 이 색인들을 지우고 다시 만든다. 제품은 `ANALYZE`를 스스로 실행하지 않는다.
- 캐시: 단일 파일에서는 `schema_version`이 바뀌어 원문 FTS의 행 지도와 벡터 검색의 행 파일(`*.anncache`)을 [18절](#18-들어오는-엣지-색인)과 같이 한 번 다시 만든다. 두 절의 명령을 이어서 실행하고 그 사이에 질의나 HTTP 서버의 뒤 작업(#1253)이 없으면 다시 만드는 일도 한 번이다. 유효한 FTS rowid 보호의 인증(#918)은 명령이 이어 적는다.
- 옛 코드: 이 색인을 모르는 코드도 저장소를 그대로 읽고 쓴다. 되돌리기 전에 지우지 않아도 된다.
- 남는 훑기: 색인은 태그 값을 그대로 담는다. 팩 id가 소수나 지수 모양이거나, 63비트를 넘는 수이거나, `Inf`이면 남은 내용의 확인과 노드 문서 수는 숫자로 저장된 태그를 찾느라 표를 읽는다. PostgreSQL에서는 정수 모양의 id와 `True`도 그렇다. 여러 팩의 노드 문서 목록은 최신순 색인으로 읽고, 여러 팩의 수를 한 번에 세는 조회는 표를 읽는다.

새 팩 id에 남은 내용이 있으면 서버 기록에 `has rows with this tag` 경고가 남고, 어느 저장소인지 적혀 있다. 벡터 표이면 지금 설정한 표만이 아니라 같은 데이터베이스의 옛 컬렉션 표도 본다. 옛 표를 더 쓰지 않으면 백업한 뒤 `DROP TABLE`로 지운다.

명령을 쓸 수 없으면 서비스를 멈추고 아래 문장을 실행한다(다섯 파일이면 `doc_store.db`, 단일 파일이면 그 파일). 이때는 FTS 인증이 무효가 되어 다음 쓰기가 [13절](#13-엣지-팩-색인과-옛-코드로-되돌리기)의 비용을 한 번 치른다. `DROP INDEX IF EXISTS`로 되돌린다.

```sql
CREATE INDEX IF NOT EXISTS idx_doc_nodes_pack ON doc_nodes(json_extract(properties, '$.pack_id'));
CREATE INDEX IF NOT EXISTS idx_doc_sources_pack ON doc_sources(json_extract(metadata, '$.pack_id'));
CREATE INDEX IF NOT EXISTS idx_doc_sources_source ON doc_sources(json_extract(metadata, '$.source'));
CREATE INDEX IF NOT EXISTS idx_doc_nodes_owner ON doc_nodes(json_extract(properties, '$.owner_id'), json_type(properties, '$.owner_id'));
CREATE INDEX IF NOT EXISTS idx_doc_sources_user ON doc_sources(json_extract(metadata, '$.user_id'), json_type(metadata, '$.user_id'));
CREATE INDEX IF NOT EXISTS idx_audit_subject ON audit_log(subject_id, timestamp DESC, event_type);
```

PostgreSQL 저장소에서 명령은 `unsupported_backend`로 끝난다. 아래 문장으로 만든다. 문서 저장소의 스키마에서 실행한다. `CONCURRENTLY`는 트랜잭션 밖에서 실행하고 쓰기를 막지 않는다. 도중에 실패하면 쓰이지 않는 색인이 남으므로 지우고 다시 만든다. 만든 뒤 세 표를 `ANALYZE`한다.

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_doc_nodes_pack ON doc_nodes ((properties->>'pack_id'));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_doc_sources_pack ON doc_sources ((metadata->>'pack_id'));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_doc_sources_source ON doc_sources ((metadata->>'source'));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_doc_nodes_owner ON doc_nodes ((properties->>'owner_id'));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_doc_sources_user ON doc_sources ((metadata->>'user_id'));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_audit_subject ON audit_log (subject_id, "timestamp" DESC, event_type);
```

PostgreSQL의 B-tree 색인은 한 항목의 크기를 약 2700바이트로 제한한다. 색인이 있으면 그보다 긴 `source`나 태그를 가진 행의 저장이 오류로 끝난다. 긴 값을 넣는 저장소에는 그 색인을 만들지 않는다.

검증: `pytest tests/test_document_indexes.py`가 색인이 있을 때와 없을 때의 답, 실행 계획과 명령을 확인하고 위 문장을 실행한다. 실제 옛 코드는 `pytest tests/test_versions_admin.py -k old_code`다.

## 17. 팩 주입 시각 열과 옛 코드로 되돌리기

팩 등록부 `packs`에 null을 받는 열 `ingested_at`을 더한다(#504). 이관 명령은 없다. 새 코드가 저장소를 처음 열 때 열이 없으면 `ALTER TABLE ... ADD COLUMN`을 한 번 실행한다. 팩 행의 값을 다시 계산하지 않는다. 있던 팩의 값은 비어 있고, 그 팩에 다음에 내용을 넣을 때 채워진다. 값의 뜻은 [팩 계약 문서](./pack-contract-layer.md#팩의-소유-여부와-세-시각-504)에 있다.

- 사전 조건: 데이터 백업이 있다. 다섯 파일 배치는 `opencrab.db`, 단일 파일 배치는 `single.db`, PostgreSQL은 등록부가 있는 DB다.
- 정지 범위: 저장소를 여는 서비스, 작업자, 타이머와 CLI를 모두 새 코드로 바꾼다. 열이 생긴 뒤에 옛 코드가 남아 있으면 단일 SQLite의 적재와 판본 쓰기가 `unsupported single SQLite object: packs`로 거부된다. 읽기와 단건 쓰기는 그대로 된다.
- 명령: 서비스를 새 코드로 다시 시작한다.
- 검증: 아래 문장이 `ingested_at`을 낸다. 팩에 노드 하나를 쓴 뒤 `content_pack_list`에서 그 팩의 `ingested_at`이 지금으로 바뀐다.

```sql
SELECT name FROM pragma_table_info('packs') WHERE name = 'ingested_at';
```

- 롤백: 저장소를 여는 프로세스를 모두 멈추고, 옛 코드를 시작하기 전에 열을 지운다. 지운 주입 시각은 되살릴 수 없다. 새 코드가 하나라도 남아 있으면 다음에 저장소를 열 때 열을 다시 만든다. 열이 든 백업을 복원해 옛 코드로 여는 경우도 같다. PostgreSQL은 옛 코드도 이 열을 무시하므로 지우지 않아도 된다.

```sql
ALTER TABLE packs DROP COLUMN ingested_at;
```

재현 명령: `pytest tests/test_pack_dates.py -k "column or layout" -q`.

## 18. 들어오는 엣지 색인

그래프 저장소의 색인 `idx_edges_in`은 들어오는 엣지가 많은 노드의 이웃 조회(`find_neighbors`)가 엣지마다 표의 행을 읽지 않게 한다(#1033). 영향 분석과 질의의 그래프 문맥이 이 조회를 쓴다. 색인이 없어도 결과와 쓰기는 같고 느릴 뿐이다. 새 SQLite 저장소는 처음부터 이 색인을 가진다. 있는 저장소를 열거나 쓰는 일은 색인을 만들지 않는다. 운영자가 때를 골라 만든다.

```bash
opencrab packs incoming-edge-index                  # 색인의 유무와 엣지 수. DB의 내용을 바꾸지 않는다
opencrab packs incoming-edge-index --apply          # 만든다
opencrab packs incoming-edge-index --drop --apply   # 지운다
```

서비스와 같은 환경 변수로 실행한다. 단일 파일과 다섯 파일 배치에서 같다. 이미 그 상태면 아무것도 바꾸지 않고 종료 코드 0으로 끝난다.

- 걸리는 시간은 엣지 수에 비례한다. 그동안 `write.lock`을 쥔다. 서비스와 CLI의 쓰기는 `WRITE_LOCK_TIMEOUT`까지 기다리고, 이미 연 저장소의 읽기는 이어진다. 다섯 파일 배치에서는 저장소를 새로 여는 일도 같은 잠금을 기다린다. `write.lock` 없이 DB에 직접 쓰는 도구는 SQLite의 잠금 대기 상한에서 실패하므로 그때 돌리지 않는다.
- 파일은 엣지 표의 기본 키 색인(`sqlite_autoindex_graph_edges_1`)만큼 는다. 만드는 동안 WAL과 임시 폴더에도 그만큼 더 쓴다. 지워도 파일은 줄지 않고 빈 페이지를 다시 쓴다.
- 엣지를 넣고 지우는 쓰기가 조금 느려진다. 엣지 속성만 바꾸는 쓰기는 같다.
- 한 트랜잭션이므로 도중에 끊기면 앞 상태로 돌아간다. 다시 실행한다.
- `graph_edges`에 `ANALYZE`의 통계가 있으면 명령이 색인을 만든 뒤 `ANALYZE graph_edges`로 표의 통계를 모두 다시 만든다. 다른 색인의 통계가 묵은 채로 남으면 SQLite가 새 색인을 고르지 않을 수 있다. 엣지를 읽는 다른 질의의 실행 계획도 지금 자료에 맞게 바뀔 수 있다. 색인을 지울 때는 통계를 옛 값으로 되돌리지 않는다. 통계가 없는 저장소에는 만들지 않는다. 손으로 분석할 때도 색인 하나가 아니라 표 전체를 분석한다.
- 색인이 쓰이는지는 아래 문장으로 확인한다. 답에 `USING COVERING INDEX idx_edges_in`이 있어야 한다. 옛 색인 `idx_edges_to`가 나오면 `ANALYZE graph_edges`를 실행한다.

  ```sql
  EXPLAIN QUERY PLAN SELECT to_id, relation, from_id FROM graph_edges WHERE to_id = 'any';
  ```

- 단일 파일에서는 `schema_version`이 바뀌어 다른 캐시가 무효가 된다. 원문 FTS의 행 지도는 다음 키워드 질의나 그보다 먼저 온 HTTP 서버의 뒤 작업(#1253)이, 벡터 검색의 행 파일(`*.anncache`)은 다음에 시작한 프로세스의 첫 벡터 질의가 한 번 다시 만든다. 결과는 같고, 질의가 만들면 그 질의가 늦다. 이미 열린 프로세스는 메모리의 벡터 캐시를 계속 쓴다. 유효한 FTS rowid 보호의 인증(#918)은 명령이 이어 적는다. 다섯 파일 배치의 문서와 벡터 DB는 바뀌지 않는다.
- 규모는 저장소 사본에서 잰다. [백업](./live-backup.md)을 새 폴더에 복원하고 명령을 실행하면 출력의 `seconds`가 잠금을 기다린 시간을 포함한 값이다.

이 색인을 모르는 코드는 색인이 있는 저장소를 읽기만 하고 그래프 쓰기를 거부한다. 단일 파일에서는 이미 열어 둔 프로세스의 다음 노드 쓰기와 적재도 거부된다. 코드에 색인 이름이 있는지로 가른다.

```bash
grep -rn "^EDGE_IN_INDEX = " <체크아웃 경로>/opencrab/stores
```

- 사전 조건: 색인을 만들기 전에 저장소를 여는 서비스, 작업자, 타이머와 CLI가 모두 이 색인을 아는 코드여야 한다.
- 옛 코드로 되돌리기: 저장소를 여는 프로세스를 모두 멈추고, 옛 코드를 시작하기 전에 `--drop --apply`로 지운다. 새 코드로 처음 만든 저장소와 색인이 든 백업을 복원한 저장소도 같다. 새 코드가 없으면 `write.lock`을 쥔 프로세스가 없을 때 아래 문장으로 지운다. 이때는 FTS 인증이 무효가 되어 다음 쓰기가 색인을 한 번 읽는다.

```sql
DROP INDEX IF EXISTS idx_edges_in;
```

PostgreSQL 저장소는 이 색인을 받아들이지만 만들지 않고, 명령도 `unsupported_backend`로 끝난다. 아래 문장으로 만든다. 그래프 저장소의 스키마 이름(기본 `public`)을 붙인다. `CREATE INDEX CONCURRENTLY`는 트랜잭션 밖에서 실행하고 쓰기를 막지 않는다. 도중에 실패하면 쓰이지 않는 색인이 남으므로 지우고 다시 만든다.

```sql
CREATE INDEX CONCURRENTLY idx_edges_in ON public.graph_edges (to_id, relation, from_id);
VACUUM (ANALYZE) public.graph_edges;
SELECT indisvalid FROM pg_index WHERE indexrelid = 'public.idx_edges_in'::regclass;
DROP INDEX CONCURRENTLY IF EXISTS public.idx_edges_in;  -- 되돌릴 때
```

PostgreSQL은 `VACUUM`이 지나간 페이지만 색인만으로 읽는다. 엣지를 많이 고친 뒤 `VACUUM` 전에는 표의 행도 읽으므로 이득이 줄어든다.

검증: 재현 명령은 `pytest tests/test_issue1033_incoming_edge_index.py`, 실제 옛 코드는 `pytest tests/test_versions_admin.py -k old_code`다.

## 19. 덜 갖춰진 데이터 폴더의 거부

다섯 파일 배치는 저장소를 여는 것만으로 빈 파일을 만든다. 그래서 전에는 없어진 파일이 0건인 정상 저장소로 보였고, 사용자가 없는 HTTP 서버와 REST 앱이 떴다. 이제 아래 상태에서는 저장소를 열기 전에 이유를 알리고 끝낸다(#973, #1006, #693). 데이터 형식은 바뀌지 않는다. 단일 파일 배치와 PostgreSQL의 등록부, 그래프, 문서는 대상이 아니다.

| 폴더의 상태 | 할 일 |
|---|---|
| 사용자가 없다 | 같은 `LOCAL_DATA_DIR`로 `opencrab init`을 실행한다. 초기화한 폴더가 따로 있으면 경로를 고친다 |
| 남은 파일에 내용이나 그 등록이 있는데 `graph.db`나 `doc_store.db`가 없다 | 백업에서 되살린다. 그 내용 없이 계속하려면 그 이름의 빈 파일을 직접 만들고 서비스를 한 번 시작한다. 표는 그때 생긴다 |
| `graph.db`나 `doc_store.db`가 있는데 `opencrab.db`가 없다 | 백업에서 되살린다. 원래 등록부가 없던 옛 설치이면 `opencrab init`을 실행한다. `OPENCRAB_BOOTSTRAP_ON_EMPTY=1`은 이 폴더에 사용자를 만들지 않는다. 폴더의 이름에 `%XX`가 있으면 [31절](#31-xx나-가-있는-데이터-폴더)을 먼저 본다 |
| 벡터 표의 이름이 `VECTOR_COLLECTION`과 다르거나, 벡터가 든 표의 차원이 `EMBED_DIM`과 다르다 | 설정을 DB에 맞춘다. 다른 컬렉션을 새로 만들려면 `VECTOR_DB_FILE`로 다른 파일을 고른다. 옛 `chroma/`가 남아 있으면 [6절](#6-chroma에서-sqlite-vec로)의 거부가 먼저다 |
| `LOCAL_DATA_DIR`에 심볼릭 링크와 그 뒤의 `..`가 있어 두 폴더로 읽힌다(#702). 살펴볼 권한이 없는 폴더 뒤에 `..`가 있는 값도 같다 | 전에는 `opencrab.db`, `billing.db`, `write.lock`, `delete-pack-journals/`가 `..`를 글자로 접은 폴더에, 나머지가 링크를 푼 폴더에 생겼다. 서비스를 멈추고 두 폴더를 각각 `LOCAL_DATA_DIR`에 절대 경로로 적어 백업한다. DB는 곁파일(`-wal`, `-journal`)까지, `delete-pack-journals/`는 통째로 한 폴더에 모으고 그 절대 경로를 `LOCAL_DATA_DIR`에 적는다. 양쪽에 같은 이름의 파일이 있으면 어느 것이 쓰던 것인지 확인하기 전에는 덮어쓰지 않는다 |
| 폴더를 살펴볼 수 없다(#700) | 문장 끝의 괄호가 이유다. 권한이면 프로세스의 사용자가 그 폴더를 읽고 상위 폴더를 지날 수 있게 한다. 순환하는 링크이면 링크를 고친다 |

- 앞의 셋과 뒤의 둘은 시작할 때 본다. 저장소를 여는 `opencrab` 명령과 `crabharness promotion-apply`도 같은 검사를 먼저 하되, 첫째 상태(사용자가 없음)는 사용자가 필요한 명령만 거부한다. 저장소를 하나씩 여는 스크립트는 `opencrab.db`의 기록만 근거로 둘째 상태를 본다. 벡터 표는 벡터 저장소를 처음 열 때 나온다. REST는 시작할 때, MCP 서버는 저장소가 필요한 첫 도구 호출에서 벡터 저장소를 연다. 벡터 표 검사는 `STORAGE_MODE=pg`에 `VECTOR_BACKEND=sqlite-vec`를 쓰는 구성에도 적용된다.
- `opencrab status`는 둘째와 셋째 상태에서 이유를 보이고 1로 끝난다. 전에는 빈 파일을 만들고 `OK`로 보였다.
- 한계: `vectors.db`가 없는 것은 거부하지 않는다. 벡터를 쓰지 않는 적재 경로가 있어 유실과 구별되지 않는다. 파일은 있는데 비어 있는 것도 거부하지 않는다. `packs backfill-pack-id`, `packs source-fts-orphans`, `packs document-indexes`, `packs incoming-edge-index`는 파일 하나만 읽으므로 다른 파일이 없어져도 계획을 낸다. `--apply`도 없는 DB 파일을 만들지 않는다. `packs backfill-pack-id --apply`는 등록부가 있으면 팩의 기록 시각도 적는다.
- 새 폴더에서 `packs bm25-index`처럼 등록부를 열지 않는 명령을 먼저 실행하면 `opencrab init`을 안내하고 끝난다. 전에는 `doc_store.db`만 만들어 다음 시작이 셋째 상태로 거부됐다.
- `LOCAL_DATA_DIR`은 설정을 읽을 때 절대 경로로 고정된다. 상대 경로는 그때의 작업 폴더를 기준으로 한다. 링크의 이름은 그대로 남는다. 백업의 `--data-dir`과 `scripts/import_obsidian_vault.py`의 `--local-data-dir`도 같은 규칙으로 고정하고, 두 폴더로 읽히는 값을 거부한다.
- 롤백: 옛 코드로 돌아가면 검사가 없어진다. 되돌릴 데이터 변경은 없다.

재현 명령: `pytest tests/test_issue973_first_start.py tests/test_issue973_every_command.py -q`.

## 20. 스키마 팩의 설치 자리

스키마 팩은 이제 `LOCAL_DATA_DIR/schemas/types/`에 설치한다(#1088). 전에는 패키지 폴더의 `opencrab/schemas/types/`에 썼고, 설치한 유형으로 노드를 쓸 수 없었다.

- 전에 설치한 팩은 `schema_pack_install`로 다시 설치한다. `LOCAL_DATA_DIR`이 다른 폴더로 바뀌는 이관과 복원 뒤에도 다시 설치한다. 패키지 폴더에 남은 파일로는 유형을 받아들이지 않는다. 손댄 내용이 있으면 새 파일에 옮긴다. 옛 파일은 지워도 된다.
- 이미 적재한 팩에 설치한 유형이 있으면 같은 원본을 **증분으로** 적재한다. 기본 유형으로 바뀌어 있던 노드가 원래 유형이 된다. 바뀌지 않는 노드는 [적재 계약](./pack-contract-layer.md)의 "유형을 바꾼 노드"에 적었다.
- 도구의 답이 바뀐다. 설치의 `total_types`, `skipped`, `migrated`, `preserved_extra_fields`, `revived_manifest_fields`가 없어지고 `updated`, `unchanged`, `kept`가 생긴다. 제거의 `kept_user_customised`는 `kept`가 되고, 목록이 아니라 유형마다 경로를 담는다. 뜻은 [도구 카탈로그](./mcp-tool-catalog.md#스키마-팩-1088)에 있다.
- 매니페스트(`opencrab/schemas/packs/*.yaml`)는 유형마다 `type_specs`에 공간을 선언한다. 선언이 없으면 설치하지 않는다. 한 유형을 두 번 적은 매니페스트의 정본은 처음 나온 순서로 한 번씩 적은 목록이다. 유형 하나가 파일 하나이므로 실제로 설치되는 것과 같기 때문이다(#345). `spaces` 목록은 읽지 않는다.
- `type_specs`에 모르는 키나 `types`에 없는 유형이 있는 매니페스트는 이제 설치하지 않는다(#1093). 목록에서도 빠지고 제거도 거부하므로 매니페스트를 먼저 고친다. 전에는 조용히 버렸다. 배포하는 세 팩에는 그런 항목이 없다.
- 롤백: 옛 코드로 돌아가면 설치한 유형의 노드를 읽을 수 있고 쓸 수 없다. 옛 코드로 팩을 증분 적재하면 그 노드는 기본 유형으로 돌아간다. 새 자리의 파일은 옛 코드가 읽지 않는다.

## 21. REST 앱이 읽는 설정 파일

REST 앱(`apps/api`)은 이제 CLI와 같은 곳에서 설정을 읽는다(#88). 순서는 환경변수, 현재 디렉터리의 `.env`, 표준 환경 파일(`LOCALCRAB_ENV_FILE`)이다. 전에는 저장소 루트의 `.env`와 `apps/.env`를 환경변수로 올려, 같은 서버가 CLI와 다른 값으로 뜰 수 있었다. 데이터 형식은 바뀌지 않는다.

| 지금의 사용 | 할 일 |
|---|---|
| 저장소 루트를 작업 폴더로 띄우고 그 폴더의 `.env`를 쓴다 | 없다. 단, 아래의 두 줄에 해당하는 값이 있는지 본다 |
| 다른 폴더에서 띄우면서 저장소 루트의 `.env`에 기댄다 | 그 파일의 경로를 `LOCALCRAB_ENV_FILE`에 적거나, 값을 표준 환경 파일이나 서비스의 환경변수로 옮긴다 |
| `apps/.env`를 쓴다 | 값을 위의 세 곳 가운데 하나로 옮긴다. 이 파일은 더는 읽지 않는다 |
| `.env`에 `EMBED_WINDOW_CHARS`, `OPENCRAB_BM25_*`, `OPENCRAB_BACKUP_LOCK_TIMEOUT`처럼 코드가 환경변수로만 읽는 값을 적었다 | 서비스의 환경변수로 옮긴다. `.env`에 적으면 CLI처럼 듣지 않고, 경고 없이 기본값을 쓴다 |

- `LOG_LEVEL`, `OPENCRAB_TIER`, `OPENCRAB_CORS_ORIGINS`, `PORT`는 이름과 기본값이 그대로다. 이제 표준 환경 파일에 적어도 REST 앱에 듣는다. 전에 그 파일에 적어 두고 듣지 않던 값이 있으면 시작하기 전에 확인한다.
- 폐지한 공유 비밀(`OPENCRAB_API_KEY`, `LOCALCRAB_MCP_TOKEN`, `LOCALCRAB_MCP_TOKEN_FILE`)이 `.env`에만 남아 있으면 REST 앱도 이제 시작한다. 이 값은 어디에도 쓰이지 않으므로 지운다. 환경변수에 있으면 지금처럼 시작을 거부한다.
- uvicorn CLI로 직접 띄우는 REST 앱에는 `--ws none`을 준다. 없으면 DEBUG 로그에 WebSocket 요청의 `Authorization` 헤더가 남는다(#609).
- 롤백: 옛 코드로 돌아가면 두 `.env`를 다시 읽는다. 되돌릴 데이터 변경은 없다.

재현 명령: `pytest tests/test_issue88_one_settings_source.py -q`.

## 22. 개념으로 저장된 TextUnit 근거

팩 파일의 `evidence`/`TextUnit` 노드를 전에는 적재기가 `concept`/`Topic`으로 저장하고 그 노드의 근거 엣지를 버렸다(#1140). 이제 근거로 저장한다. MCP나 REST로 쓴 노드는 처음부터 근거였으므로 할 일이 없다.

- 대상은 파일에 그런 노드가 있는 팩이다. 저장된 노드는 유형이 `Topic`이고 `original_type`이 `TextUnit`이다. 파일에 `concept`/`TextUnit`이라고 적은 노드도 이렇게 남으며 그 노드는 바뀌지 않는다.
- 같은 원본을 **증분으로** 적재한다. 노드의 유형과 공간, 노드 문서와 벡터가 함께 바뀌고 버려졌던 엣지가 저장된다. 옛 공간의 노드 문서와 등록부 행은 지운다. 전량 적재는 저장된 노드의 유형을 바꾸지 못한다.
- 파일에 그 노드가 더는 없으면 다시 적재해도 바뀌지 않는다. 증분 적재의 마감은 파일에 없는 노드를 지울 후보로 본다. `packs audit`은 이런 노드를 알리지 않는다. 저장된 유형과 공간이 서로 맞기 때문이다. `original_type`으로 찾는다.
- 노드가 개념일 때만 문법에 맞던 엣지는 이제 저장되지 않고 요약에 문법 위반으로 나온다. 문서에서 이 노드로 가는 `ABOUT`이나 이 노드에서 개념으로 가는 `RELATED_TO`가 그렇다. 전에 저장된 엣지는, 라벨이 다른 관계 이름으로 풀리게 되면(`ABOUT`, `DESCRIBES`, `PART_OF`, `DEPENDS_ON`, `DEFINES`, `TARGETS` 등) 마감이 지우고, 이름이 그대로이면(`RELATED_TO`, 문서의 `MENTIONS`) 문법에 맞지 않은 채 남아 `packs audit`의 `edge_not_in_grammar`에 나온다. 적재 전에 `predict_grammar_fit`이 이런 행을 센다. 근거에 맞는 라벨로 파일을 고치고 적재한다.
- 노드와 id가 같은 청크가 있으면 노드의 벡터 대신 그 청크의 벡터를 쓴다. 청크의 `metadata.space`가 파일이나 저장소에 `concept`으로 적혀 있으면 청크는 그대로 남는다. `scripts/backfill_space.py`가 옛 청크에 적은 값이 그럴 수 있다. 파일에서 그 청크의 `metadata.space`를 `evidence`로 적고 증분 적재한다.
- 개정본의 엣지가 가리키는 노드는 바뀌지 않고 `err`로 센다. 다른 팩의 엣지가 닿은 노드의 유형이나 공간을 바꾸려 해도 `err`로 센다. 세 배치 모두 노드와 엣지를 그대로 둔다.
- 롤백: 옛 코드로 같은 팩을 증분 적재하면 그 노드는 `Topic`으로 돌아간다. 주장의 `EVIDENCED_BY`로 저장한 `supports`처럼 관계 이름이 달라지는 엣지는 빠지고, 나머지 근거 엣지는 문법에 맞지 않은 채 남는다. 새 코드로 다시 적재하면 돌아온다. 적재하지 않으면 근거로 남는다.

## 23. 새 설치의 단일 파일

2.0.0 뒤의 `opencrab init`과 `OPENCRAB_BOOTSTRAP_ON_EMPTY=1`의 첫 시작은 단일 파일로 시작한다(#973). 전에는 `opencrab.db`를 만들고 나머지 파일은 처음 쓸 때 만들었다. **이미 있는 데이터 폴더는 바뀌지 않는다.** 그 폴더를 바꾸는 명령은 [25절](#25-있는-폴더를-그-자리에서-단일-파일로)에 있다.

| 데이터 폴더와 설정 | 결과 |
|---|---|
| 이 제품의 DB 파일이 없다. `.env`나 `packs/` 같은 다른 파일은 있어도 된다 | `single.db`, `billing.db`, `ledger.json`, `manifest.json`, `marker.json`, `single.db.lifetime.lock`과 로컬 사용자를 만든다 |
| `graph.db`, `doc_store.db`, `opencrab.db` 가운데 하나라도 있다 | 전처럼 다섯 파일을 쓴다 |
| 그 셋은 없고 `billing.db`, `VECTOR_DB_FILE`의 파일, `manifest.json`, `marker.json`, DB의 곁파일, `delete-pack-journals/`의 저널 가운데 하나라도 있다 | 유실로 보고 거부한다. 백업에서 되돌리거나, 내용이 필요 없으면 그 파일을 치운 뒤 다시 한다 |
| `VECTOR_BACKEND=pgvector`, `STORAGE_MODE=pg`, Windows, 하드 링크가 없는 파일 시스템 | 전과 같다 |
| 앞의 `init`이나 복원이 파일을 놓다 끊겼다 | 남은 파일을 마저 놓는다. 다른 파일이 끼어들었거나 내용이 바뀌었으면 거부한다 |

- **`init` 전의 다른 명령은 새 폴더에 파일을 만들지 않는다.** `status`, `user add`, `user list`, `token list`, `packs repair-registry`, `packs repair-anchors`, `extract --dry-run`은 전에 빈 DB를 만들었다. 이제 `extract --dry-run`은 저장소를 열지 않고 미리보기를 하고, 나머지는 종료 코드 1로 끝난다. `packs repair-registry`와 `packs repair-anchors`의 미리보기는 있는 폴더의 표, 열과 색인도 더하지 않는다. 옛 판의 등록부이면 `opencrab status`로 한 번 갱신하라고 알리고 1로 끝난다(#1455). 위 표에서 전과 같은 설정은 그대로다.
- 단일 파일은 노드와 원문을 벡터까지 한 번에 저장한다. 임베딩 서버도 `gguf`도 없으면 쓰기를 거부한다. 다섯 파일은 벡터 없이 저장했다. `scripts/import_obsidian_vault.py`는 임베딩 없이도 저장한다(#1212의 줄). 로컬 모델만 쓰는 설정에서는 그 모델을 쓸 수 없으면 가져오기를 시작하지 않는다(#1477).
- 단일 파일로 시작한 뒤에는 `VECTOR_BACKEND=pgvector`를 켤 수 없다. 저장소 전체를 PostgreSQL로 옮기는 절차는 [7절](#7-sqlite에서-postgresql로)에 있고 단일 파일도 받는다. 벡터만 PostgreSQL에 두는 구성은 [3.0.0에서 지원이 끝난다](#300에서-지원이-끝나는-배치).
- 벡터 표는 벡터 저장소를 처음 열 때 만든다. `opencrab status`나 질의도 연다. `packs repair-registry`, `packs repair-anchors`, `packs move-nodes`의 미리보기는 만들지 않고 빈 표로 읽는다(#1455). `VECTOR_COLLECTION`은 그 뒤에 바꾸면 거부한다. 아직 쓴 것이 없으면 위 표의 여섯 파일을 치우고 `opencrab init`을 다시 실행한다. `EMBED_DIM`은 벡터가 하나도 없는 동안 바꿀 수 있다. 첫 벡터를 쓸 때 표를 그 차원으로 다시 만든다(#1494, [벡터 저장소 문서](./vector-backends.md)의 "표의 차원"). 벡터가 있으면 거부한다. `VECTOR_ANN=binary`가 쓰는 열은 표를 만들 때만 생긴다. 나중에 더하는 스크립트는 단일 파일을 거부한다. 빈 표 `vector_table_pending`이 아직 만들지 않았다는 표식이다. 이 표식도 벡터 표도 없으면 유실로 보고 열지 않는다.
- `opencrab init`이 토큰을 보이기 전에 끊겼으면 다시 실행한 뒤 `opencrab user list`로 사용자를 찾아 `opencrab token issue <사용자 id>`로 새 토큰을 만든다. 강제로 종료했으면 데이터 폴더에 `single-root.work-`로 시작하는 폴더가 남을 수 있다. 지워도 된다.
- `scripts/import_obsidian_vault.py`는 `--local-data-dir`로 받은 폴더의 사용자로 쓴다. 전에는 설정의 폴더에서 사용자를 찾아, 두 폴더의 사용자가 다르면 실패했다.
- `scripts/import_obsidian_vault.py`는 위키링크 엣지를 노트를 모두 쓴 뒤에 쓴다(#1159). 전에는 뒤에 처리하는 노트로 가는 링크를 첫 가져오기에서 저장하지 못했다. 한 번만 가져온 vault는 다시 가져오면 빠진 링크가 채워진다.
- `scripts/import_obsidian_vault.py`가 노트의 글과 노드에 벡터를 만든다(#1212). 전에 가져온 노트는 의미 검색에 나오지 않는다. 같은 vault를 다시 가져오면 빠진 벡터를 채운다. 글과 제목과 태그가 그대로면 있는 벡터를 다시 만들지 않는다. 노트의 글은 `pack_ingest`와 같은 길로 저장하므로 노트의 절대 경로를 id로 하는 `TextUnit` 노드가 하나씩 더 생긴다. 경로가 243자를 넘으면 노드 없이 원문만 저장한다. 임베딩이 실패한 노트와 노드도 저장하고, 그 수(`notes_without_vector`, `nodes_without_vector`)를 알리며 종료 코드 3으로 끝난다. 임베딩 서버가 답할 때 다시 가져온다.
- `scripts/import_obsidian_vault.py`는 50건씩 나누어 임베딩하고, 저장할 때만 `write.lock`을 잡는다(#1212). 전에는 가져오는 내내 잡았다. 도중에 멈추면 앞의 묶음은 저장돼 있다. 다시 가져오면 이어진다. 그 사이 팩을 지우고 다시 만들었으면 멈추고, 다른 쓰기가 노트의 글을 바꿨으면 그 노트만 거부한다.
- 같은 vault를 다시 가져오면 앞서 가져온 노드를 새 내용으로 바꾼다(#1212). 전에는 노트를 고치거나 파일의 수정 시각만 바뀌어도 신원 충돌로 실패해 새 글이 저장되지 않았다. [관계와 삭제 처리](#obsidian-vault-다시-가져오기)는 아래를 참고한다. 고친 글의 임베딩이 실패하면 벡터 없는 것으로 세고, 다시 가져올 때까지 앞 글의 벡터가 남는다.
- `scripts/import_obsidian_vault.py`는 대소문자만 다른 꼬리표(`#Tag`, `#tag`)와 없는 노트의 링크를 주제 하나로 저장한다(#1212). 전에는 둘째 이름이 신원 충돌로 실패했다.
- 데이터 폴더에서 `opencrab.db`를 찾던 확인 스크립트는 `single.db`를 보게 고친다.
- 롤백: 새로 만든 root를 옛 코드로 열려면 `SINGLE_SQLITE_FILE`에 `single.db`의 절대 경로를 적는다. 다섯 파일로 시작하려면 데이터가 없는 폴더에서 옛 코드의 `opencrab init`을 실행한다. 단일 파일을 다섯 파일로 나누는 도구는 없다. `opencrab storage import --undo`는 가져오기 전의 옛 파일을 되돌릴 뿐이다.

재현 명령: `pytest tests/test_issue973_new_install.py -q`.

### Obsidian vault 다시 가져오기

1. 먼저 저장소를 백업한다. 기본 실행도 가져온 노드의 속성을 파일에서 읽은 값으로 모두 바꾼다. 사람이 더한 속성도 사라진다.
2. 같은 폴더와 팩으로 `scripts/import_obsidian_vault.py`를 `--prune` 없이 실행한다(#1237).
   `notes_missing`은 사라진 노트 경로 수다. 옮기거나 이름을 바꾼 노트의 옛 경로도 센다.
   `topics_unused`는 이번에 쓰지 않은 폴더, 태그와 미해결 링크 주제의 수다.
3. 전체 vault가 보이는지 확인한다. 사라진 노트와 쓰지 않는 주제도 지우려면 같은 명령에 `--prune`을 붙인다.

다른 노트가 실패해도 쓰기를 마친 노트에서 빠진 태그와 링크의 엣지는 기본으로 지운다.
단, 노트나 폴더를 읽지 못한 실행에서는 기존 위키링크 엣지를 모두 남긴다.
본문을 비우면 원문 벡터만 지운다.
`--prune`을 붙여도 노트를 하나 이상 가져오고 실패가 한 건도 없을 때만 추가로 지운다.
이때 사라진 노트의 노드, 원문, 벡터와 엣지를 지운다. 쓰지 않는 주제와 그 벡터도 지운다.

본문을 비운 문서와 글 노드는 옛 본문을 빼고 다시 임베딩한다.
처음부터 본문이 빈 노트도 두 노드의 벡터에 제목이 들어간다.
앞머리의 제목이나 태그만 바뀌어도 원문을 다시 임베딩한다.

루트 폴더를 열 수 없으면 가져오기를 시작하지 않고 종료 코드 1을 낸다.
노트나 하위 폴더를 읽지 못하면 그 항목만 건너뛰고 나머지를 가져온 뒤 종료 코드 3을 낸다.
`failed_notes`에 `note:<상대 경로>` 또는 `folder:<상대 경로>`를 남긴다.
읽지 못한 노트와 폴더 아래의 노트는 사라진 것으로 세지 않는다.
하위 폴더가 심볼릭 링크면 그 안의 노트는 읽지 않는다. 파일이 남아 있으면 전에 저장한 노트도 그대로 둔다.
읽지 못한 폴더가 있으면 경로가 정확히 맞는 링크만 저장한다.
대상을 찾지 못한 링크는 임시 주제를 만들지 않고 `skipped_links`에 센다.

`cleanup_skipped`가 참이면 추가 삭제를 보류했다. 노트가 없거나 읽기나 쓰기에 실패했거나 벡터 저장소를 열 수 없을 때다.
임베딩에 실패해 노트나 노드를 벡터 없이 저장한 경우도 같다.
실패가 있으면 읽지 못한 노트만 쓰는 주제도 `topics_unused`에 들어갈 수 있다. 이때는 주제를 지우지 않는다.
도중에 멈추면 원인을 고친 뒤 같은 명령을 다시 실행한다. 다섯 파일에서는 중간 결과가 남을 수 있다.
두 실행이 겹치면 나중에 쓴 글이 남을 수 있으므로 다시 가져와서 맞춘다.

팩과 vault가 같고 출처 표지와 경로 또는 이름으로 id를 확인할 수 있는 자료만 지운다.
다른 도구가 넣은 엣지와 그 끝점은 남긴다. `nodes_blocked`는 엣지나 판본 때문에 지우지 못한 노드 수다.
원문을 지우지 못하면 다음 실행에서 다시 찾도록 문서 노드도 남긴다.
`unverified_items`는 정리 중 출처나 id를 확인할 수 없어 남긴 항목 수다.
`nodes_deleted`, `sources_deleted`, `edges_deleted`는 실제로 지운 노드, 원문과 엣지 수다.
`edges_deleted`에는 기본 실행에서 지운 관계도 들어간다.

`opencrab ingest`로 폴더를 먼저 넣었으면 같은 경로에 원문이 있는 노트는 가져오기를 거부한다.
다른 팩으로 가져오거나 먼저 넣은 원문을 지운 뒤 다시 가져온다.
vault 폴더를 옮기거나 이름을 바꾸면 새 id로 한 벌이 더 생긴다. 이 명령은 옛 자료를 세거나 지우지 못한다.
노트를 모두 지운 vault도 `--prune`으로 비울 수 없다.
두 경우 모두 팩 전체를 지워도 되는지 확인하고 팩을 지운 뒤 다시 가져온다.
단일 SQLite에서는 [팩 삭제 절차](pack-contract-layer.md#팩-삭제-명령-178-179)에 따라 `opencrab packs delete`를 쓴다.

## 24. 원문과 노드가 같은 id를 쓰는 벡터

벡터의 칸은 id마다 하나다. 전에는 같은 id의 노드를 MCP나 REST로 쓰거나 전량 적재하면 원문의 벡터가 노드의 글로 바뀌었고, 파일에서 청크를 빼면 그 글이 의미 검색에 남았다(#1165). 이제 두 일은 일어나지 않는다. 이미 어긋난 칸은 저절로 고쳐지지 않는다.

- `opencrab packs audit --all`의 `vector_text_differs`가 그런 id를 센다. 0이면 할 일이 없다. 원문이 없는 노드는 벡터의 글이 id로 시작하는지로 판정하므로, 지운 글이 우연히 id의 낱말로 시작하면 세지 않는다.
- 단일 SQLite에서는 `opencrab packs repair-rows`로 고친다([절차](pack-contract-layer.md#어긋난-행의-수리-951-305)). 임베딩 서버가 있어야 한다. 다섯 파일과 PostgreSQL에서는 그 팩의 파일을 `load_nodes`와 `load_chunks`로 전량 적재한다. PostgreSQL에는 이런 id를 세는 명령이 없다.
- 노드를 쓰는 도구의 응답에서 `stores.vector`가 `skipped (the source with this id owns the vector)`일 수 있다. 실패가 아니다. `pack_ingest`의 글이 그렇게 저장되면 `warnings`에 나온다. 의미 검색은 이미 있던 원문의 글을 찾으므로, 다른 글이면 다른 `source_id`로 보낸다.
- 롤백: 데이터 형식은 바뀌지 않는다. 옛 코드로 노드를 쓰면 칸이 다시 바뀐다.

## 25. 있는 폴더를 그 자리에서 단일 파일로

`opencrab storage import`는 다섯 파일 폴더를 같은 자리에서 단일 파일로 바꾼다(#973). 설정은 바꾸지 않는다. 새 폴더에 게시하고 증거 파일로 승인하는 절차가 필요하면 [5절](#5-다섯-파일에서-단일-파일로)을 쓴다.

- 사전 조건: 백업이 있다. `STORAGE_MODE=sqlite`와 sqlite-vec이다. 데이터 폴더의 파일 시스템에 원본 DB 크기 합의 두 배와 64 MiB가 비어 있고 하드 링크를 만들 수 있다. Windows에서는 쓸 수 없다. 먼저 데이터 폴더를 WSL의 Linux 등 다른 OS로 옮기고 거기서 실행한다. 단일 파일은 임베딩하지 못한 노드와 원문의 쓰기를 거부하므로 임베딩을 준비한다([23절](#23-새-설치의-단일-파일)).
- 정지 범위: 데이터 폴더를 쓰는 모든 서비스, 타이머, 명령. 명령은 `graph.db`, `doc_store.db`, 벡터 DB를 연 프로세스를 찾으면 거부한다. **`opencrab.db`만 연 채 쉬는 2.0.0 이하의 프로세스는 찾지 못한다.** 그런 프로세스가 남아 있으면 그 뒤의 쓰기가 실패하고, 새 연결이 빈 `opencrab.db`를 만들어 폴더 전체가 거부된다. 그때는 그 프로세스를 끝내고 빈 파일을 치운다.
- 명령: 첫 줄은 옮길 DB를 확인하고 출력한다. 서비스가 쓰는 `VECTOR_DB_FILE`과 같은 값으로 실행한다. 벡터 DB가 없으면 그 경로를 알린다. 권한이나 입출력 오류로 파일이 있는지 볼 수 없으면 없다고 보지 않고, 옮기기 전에 종료 코드 1로 끝난다.
- 확인은 DB를 읽기 전용으로 연다. 강제로 끝난 프로세스의 `-wal`이 남아 있으면 SQLite가 곁파일 `-shm`을 만들거나 다시 만들 수 있다. DB와 `-wal`의 내용은 바뀌지 않는다.
- 두 방향 모두 옮기기 전에 원본 표의 유실을 본다. 함께 생긴 표나 나중에 생긴 표(`doc_source_integrity` 등)가 남았는데 필수 표가 없으면 그 표의 이름을 알리고 종료 코드 1로 끝난다. 빈 표로 채우지 않는다. 그 파일을 백업에서 되돌린다. 한 저장소의 표가 모두 없으면 쓰지 않은 저장소와 구별하지 못한다.
- 되돌리기는 보존한 DB의 본체만 옮긴다. 그 옆에 내용이 있는 `-wal`이나 `-journal`이 있으면 거부한다. `sqlite3 five-files.before-import/<파일> 'PRAGMA quick_check'`를 실행하면 WAL은 본체에 합쳐지고 끊긴 쓰기의 저널은 되돌려진다. 열고 닫기만 하거나 `select 1`만 실행하면 곁파일이 남는다. 되돌리기가 끊긴 사이에 생긴 변경이면 아래의 손으로 돌리는 절차를 쓴다.
- 되돌릴 저널 때문에 소유 팩을 세거나 원본 표와 그래프 형식을 확인하지 못하면 파일 이름을 알린다. `--apply`는 옮기기 전에 저널을 되돌리고 다시 검사한다.

```bash
opencrab storage import
opencrab storage import --apply
```

문서(`doc_nodes`), 원문(`doc_sources`), 설정한 벡터 표(`vectors`)에서 소유 팩이 빠진 행이 있으면 `Rows without an owner pack`에 표별 수를 알린다. 소유 팩은 비어 있지 않은 문자열 `pack_id`로 정한다. 벡터는 파티션을 본다. 팩을 지정하지 않은 쓰기도 기본 팩을 받으므로 정상 행에는 팩이 있다. 그래프에만 팩이 빠진 경우는 이관을 막지 않는다.

옛 원문에 `pack_id`가 없거나 값이 `null`, 빈 문자열, `0`, `false`이면 `source`를 본다. 여기에 등록된 팩 이름이 문자열로 적혀 있으면 소유 누락으로 세지 않는다. `pack_id`가 배열이나 객체이면 `source`로 메우지 않는다.

소유 팩이 빠졌거나 벡터 표의 구조를 몰라 소유 팩을 세지 못하면 확인은 종료 코드 0으로 끝나고 `--apply`는 옮기기 전에 종료 코드 1로 멈춘다. [9절](#팩-등록부가-없던-시기의-데이터)에 따라 고친 뒤 다시 확인한다. 그대로 옮기려면 `opencrab storage import --apply --accept-unowned`를 쓴다. `--accept-unowned`와 `--undo`는 함께 쓸 수 없다. 단일 파일에서는 그 행을 다시 쓰지 못할 수 있다. 이관 뒤 `opencrab packs audit --all`의 `checks.rows_without_pack.tables`에서 수를 대조한다. 이 집계에는 `source`로 소유를 확인한 원문도 들어간다.

- 검증: `opencrab status`의 저장소가 모두 연결되고, `opencrab user list`와 질의가 전과 같은 결과를 낸다. 확인 단계에서도 그래프의 형식을 검사한다. `--apply`는 옮기기 전에 잠근 원본의 사본에서 그래프 형식을 다시 검사하고 벡터 표의 차원과 원본 표의 유무를 확인한다. 명령은 옮기기 전에 표마다 행 수, 무결성, 벡터 표본을 원본의 사본과 대조하고, 옮긴 뒤 새 DB를 한 번 연다.
- 롤백: 서비스를 멈추고 아래 명령을 실행한다. 가져온 뒤에 쓴 내용은 다섯 파일로 돌아가지 않는다. `single-root.undone-<시각>/`의 `single.db`에만 남는다. 사용량(`billing.db`)은 두 방향 모두 제자리에 있으므로 이어진다. 옆의 `billing.db-wal` 등에는 커밋한 사용량이 있을 수 있으므로 지우지 않는다. 남아 있어도 끊긴 명령을 이어 갈 수 있다.

```bash
opencrab storage import --undo
opencrab storage import --undo --apply
```

`--apply`는 기본으로 표준 오류에 [실행 기록](./observability-rules.md#저장소-가져오기의-경계)을 남긴다. 같은 `run_id`에서 마지막으로 끝난 단계를 찾는다. 끊긴 이동을 마저 할 때도 새 식별자를 쓴다.

| 종료 코드 | 뜻 |
|---|---|
| 0 | 끝났다. `--apply`가 없으면 확인만 끝났다. 경고가 있는지 본다. |
| 1 | 거부했다. DB 파일을 옮기지 않았다. `--apply` 없이 실행했으면 도중에 끊긴 폴더라는 뜻일 수도 있다. 이유를 출력한다 |
| 2 | 사용법 오류이면 선택지를 고친다. 옮기는 도중에 멈췄거나 새 DB를 열지 못했으면 원인을 없애고 같은 명령을 다시 실행한다. |

- **옛 파일은 `five-files.before-import/`에 남는다.** 내용을 확인한 뒤 직접 지운다. 지우면 `--undo`를 쓸 수 없다. 남겨 두면 디스크를 원본만큼 더 쓴다. 백업에는 들지 않는다. 다시 가져오기 전에는 이 폴더를 다른 곳으로 옮긴다.
- 끊겼으면(전원 손실, 강제 종료) 같은 명령을 다시 실행한다. 첫 파일을 옮기기 전이면 처음부터 하고, 그 뒤이면 남은 파일을 마저 옮긴다. 그동안 다른 명령은 이 폴더를 열지 않고 실행할 명령을 알린다. 강제로 종료했으면 `single-root.work-`로 시작하는 폴더가 남을 수 있다. 지워도 된다.
- 이어 갈 때 돌아올 DB나 옮길 DB의 자리(가져오기에서 이미 옮긴 DB의 옛 자리도 같다)에 `-wal`, `-shm`, `-journal`이 있으면 이름을 알리고 종료 코드 2로 끝난다. 그 파일을 지우지 말고 데이터 폴더 밖으로 옮긴 뒤 같은 명령을 다시 실행한다.
- 제자리에 두는 `billing.db`가 사라졌으면 되돌리기와 이어 가기가 멈춘다. 백업에서 그 파일을 되돌린 뒤 같은 명령을 다시 실행한다.
- 끊긴 사이에 옮길 파일이 바뀌었으면 다시 실행해도 옮기지 않고 종료 코드 2로 끝난다. 그때는 서비스를 멈춘 채 손으로 다섯 파일로 돌린다. `single.db`는 `single-root.undone-<시각>/`이나 `single-root.new/`에만 있어야 한다. 보존 폴더의 파일과 같은 이름이 제자리에도 있으면 링크가 둘인 같은 파일이다. 그때는 보존 폴더의 것을 지운다.
  - 가져오기: `five-files.before-import/`의 파일을 제자리로 옮긴다. 그다음 `manifest.json`, `marker.json`, `single.db.lifetime.lock`, `single-root.new/`, `ledger.json`을 지운다. 새 DB는 아직 아무도 쓰지 않았다.
  - 되돌리기: `five-files.before-import/`에 남은 파일을 제자리로 옮긴다. 그다음 `single-root.new/`를 지우고 `ledger.json`을 `single-root.undone-<시각>/`으로 옮긴다.
- 거부하는 폴더: 이미 단일 파일이다, `SINGLE_SQLITE_FILE`을 적었다, DB 파일이 없어졌거나 사용자가 없다([19절](#19-덜-갖춰진-데이터-폴더의-거부)), DB 파일이 링크이거나 링크 수가 둘 이상이다, `delete-pack-journals/`에 저널이 있다, 두 DB에 이름이 같은 객체가 있다, 벡터 표의 이름이 `VECTOR_COLLECTION`과 다르거나 벡터가 든 표의 차원이 `EMBED_DIM`과 다르다, 그래프가 옛 형식이다(`scripts/migrate_graph_identity.py`를 먼저 실행한다), 그래프가 알 수 없는 형식이다(출력한 이유의 표, 색인, 뷰를 본다), 원본 표가 없다, 소유 팩이 빠진 행이 있거나 벡터 소유를 셀 수 없다(`--accept-unowned`를 주지 않았을 때), 보존 폴더에 파일이나 링크가 있거나 그 목록을 읽지 못한다, 단일 파일 배치의 이름(`manifest.json` 등)이나 설정이 쓰지 않는 `vectors.db`가 있다, 폴더 안의 벡터 DB가 다른 파일 시스템에 있다.
- 새 파일의 권한은 소유자만 읽고 쓰는 0600이다. 다른 사용자가 폴더를 함께 쓰고 있었으면 가져온 뒤 권한을 맞춘다.
- `VECTOR_DB_FILE`이 데이터 폴더 밖이면 내용만 복사하고 그 파일은 제자리에 둔다. 가져온 뒤의 코드는 그 파일을 읽지 않는다. 되돌리면 다시 읽는다.
- 되돌리기는 이 명령이 만든 단일 파일과 보존 폴더의 옛 파일이 모두 있을 때만 된다. `opencrab init`이나 `scripts/merge_sqlite_stores.py`가 만든 root는 거부한다.
- 다른 폴더나 옛 백업 세트를 가져오려면 그 다섯 파일을 새 폴더에 되돌리고 `LOCAL_DATA_DIR`로 그 폴더를 가리킨 뒤 실행한다.
- 다섯 파일을 연 프로세스가 돌고 있을 때 가져오기가 끝나면, 2.0.0 뒤의 코드는 다음 연결에서 거부한다. 그 프로세스를 다시 시작한다.

재현 명령: `pytest tests/test_issue973_import.py -q`.

## 26. 옛 감사 행의 정리

#1197 앞의 적재는 노드와 엣지마다 감사 행(`node_upsert`, `edge_upsert`)을 남겼다. 지금 적재는 [호출마다 두 줄](./pack-contract-layer.md#적재의-감사-기록-1197)만 남기지만 옛 행은 그대로 있다. 이 명령은 그 두 종류의 행만 시각으로 골라 지운다. 도구와 REST가 노드와 엣지마다 남긴 행도 같은 종류이므로 함께 지운다.

```bash
opencrab packs prune-audit --before 2026-12-01           # 지울 수와 비게 될 크기. 아무것도 바꾸지 않는다
opencrab packs prune-audit --before 2026-12-01 --apply   # 지운다
```

`--apply`의 결과 JSON에는 `run_id`가 있다. 표준 오류의 [실행 기록](./observability-rules.md#감사-행-정리의-경계)에서 이 값으로 시작과 끝을 찾는다. 끝에는 지운 행 수와 묶음 수가 있다.

서비스와 같은 환경 변수로 실행한다. 다섯 파일, 단일 파일, PostgreSQL에서 같다. `--before`는 ISO 8601 날짜나 시각이고 시간대가 없으면 UTC다. 그 시각의 행과 그 뒤의 행은 남는다. 미래의 시각은 거부한다. 도는 동안 더 앞선 시각으로 들어온 행은 남을 수 있다. 다시 실행하면 지운다. SQLite에서는 제품이 쓰는 UTC 표기(`2026-12-01T00:00:00+00:00`)의 행만 고른다. 다른 도구가 넣은 다른 표기의 행은 수에도 들지 않고 남는다.

- **지운 행은 되돌릴 수 없다.** `--apply` 전에 [백업](./live-backup.md)을 만든다. 되돌리는 길은 그 백업의 복원뿐이고, 복원하면 백업 뒤의 다른 쓰기도 사라진다.
- 지우지 않는 것: `query`, `api_meter`, `ingest`, `pack_load_start`, `pack_load_end`, `pack_load_blocked`와 그 밖의 모든 이벤트. 이 명령으로 고를 수도 없다. 그래서 `GET /api/usage`의 `queries`와 사용량은 그대로다. `recent_activity`는 최신 여덟 건이므로 지운 행이 그 안에 있었으면 더 앞선 다른 기록이 올라온다. `collection_stats`의 `audit_log`는 준다.
- 정지 범위: 없다. 서비스가 돌고 있어도 된다. 1,000행마다 커밋하고, SQLite에서는 `write.lock`을 그동안만 쥐었다가 0.15초를 쉰다. 지울 행을 찾는 읽기는 잠금 밖에서 한다. PostgreSQL에는 이 잠금이 없고 묶음마다 트랜잭션 하나다. [백업](./live-backup.md)이나 적재처럼 `write.lock`을 오래 쥐는 작업이 있으면 `WRITE_LOCK_TIMEOUT`까지 기다리고, 넘으면 종료 코드 1로 끝난다.
- 끊겼을 때: 커밋한 묶음까지 지워져 있다. 같은 명령을 다시 실행하면 남은 행부터 지운다. 오류나 Ctrl-C로 끝나면 그때까지 지운 수를 `deleted`에 낸다. 커밋과 셈 사이에 끊긴 한 묶음은 빠질 수 있다. 정확한 수나 강제로 종료한 뒤의 상태는 `--apply` 없이 실행한 결과의 남은 수로 본다.
- 크기: `approx_bytes`는 행과 색인(`event_id`의 키, `idx_audit_ts`, 있으면 `idx_audit_subject`)의 항목으로 어림한 값이다. SQLite에서는 묶음마다 지운 쪽이 WAL에도 쓰인다. 옛 키는 무작위라서 한 묶음이 키 색인의 여러 쪽을 고친다. 그래서 지우는 동안 쓰는 양은 비는 크기의 여러 배이고, 행이 많을수록 배수가 커진다. WAL은 체크포인트가 다시 쓰지만, 다른 연결이 읽기를 오래 열어 두면 그동안 계속 커진다.
- 계획은 감사 기록을 한 번 훑는다. 행이 많으면 오래 걸리고, 이 읽기도 그동안 WAL을 비우지 못하게 한다. DB의 내용은 바꾸지 않지만 SQLite의 `-wal`과 `-shm` 파일은 생길 수 있다.
- 명령은 감사 표만 연다. 없는 표나 색인을 만들지 않는다. 감사 표에 트리거가 있으면 다른 행을 함께 지울 수 있으므로 거부한다. 제품은 그런 트리거를 만들지 않는다.

| 종료 코드 | 뜻 |
|---|---|
| 0 | 끝났다. `--apply`가 없으면 계획을 냈다는 뜻이다 |
| 1 | 저장소가 없거나 단일 파일의 결속이 어긋났다. 감사 표에 트리거가 있다. 도중에 실패했다. 출력의 `error`가 까닭이다 |
| 2 | `--before`를 읽을 수 없다. 감사 표가 없다. 단일 파일이나 `POSTGRES_URL`의 설정이 배치와 맞지 않는다 |

### 파일은 줄지 않는다

지운 자리는 빈 쪽으로 남고 다음 쓰기가 다시 쓴다. 그래서 파일은 그대로이고 한동안 더 커지지 않는다. 대부분은 이것으로 충분하다. 명령은 `VACUUM`을 실행하지 않는다. 파일을 줄이려면 직접 한다.

- 사전 조건: 백업이 있다. 그 파일의 크기의 두 배까지 디스크가 더 든다. 새 사본을 임시 폴더에 만들고 WAL에 다시 쓰기 때문이다.
- 정지 범위: 저장소를 여는 서비스, 작업자, 타이머와 CLI를 모두 멈춘다.
- 명령: 다섯 파일이면 `doc_store.db`, 단일 파일이면 `single.db`다.

```bash
sqlite3 <데이터 폴더>/doc_store.db 'VACUUM;'
```

- 검증: `PRAGMA integrity_check`가 `ok`이고, 서비스를 시작한 뒤 `opencrab packs audit --all`의 판정과 벡터 질의의 결과가 앞과 같다. 단일 파일에는 벡터 표가 함께 있다. sqlite-vec은 청크 표의 행 번호에 기대고, SQLite의 문서는 `INTEGER PRIMARY KEY`가 없는 표의 행 번호가 `VACUUM` 뒤에도 같다고 약속하지 않는다. SQLite 3.53.1과 sqlite-vec 0.1.9에서는 번호와 검색 결과가 같았다. 다르면 백업을 복원한다.
- 단일 파일에서는 `schema_version`이 바뀌어 [16절](#16-문서-저장소의-선택-색인)의 캐시를 다시 만들고 FTS 인증이 무효가 된다.
- 벡터 표가 든 파일(단일 파일)이면 [28절](#28-벡터-파일의-쪽-지도)의 명령으로 한다. `VACUUM`을 한 번만 하고 벡터 검색도 빨라진다.
- PostgreSQL은 autovacuum이 지운 자리를 다시 쓸 수 있게 한다. 파일을 줄이는 `VACUUM FULL audit_log`는 끝날 때까지 그 표의 읽기와 쓰기를 막는다.

재현 명령: `pytest tests/test_issue1197_prune_audit.py -q`.

## 27. `auto_pack`의 뜻과 기본값

**팩을 정하지 않은 질의는 이제 `auto_pack`이 켜진다.** MCP, REST, CLI에서 같다. 결과의 순서가 달라지고, 한 번 더 찾으므로 더 걸린다. 앞의 결과를 원하면 `auto_pack=false`나 `--no-auto-pack`으로 끈다. `pack_ids`나 `pack_family`를 준 질의는 그대로다.

`auto_pack`(CLI는 `--auto-pack`)은 고른 팩 하나에서만 찾았다. 틀리게 고르면 다른 팩에 있는 답이 나오지 않았다. 이제 읽을 수 있는 모든 팩에서 찾고, 첫 결과들이 몰린 팩에서 한 번 더 찾아 두 순위를 번갈아 싣는다([앞세운 팩](./ARCHITECTURE.md), #1205). 저장된 자료와 스키마는 그대로다. 되돌리려면 앞의 코드로 돌아간다. `auto_pack`을 끈 질의의 결과는 달라지지 않는다.

| 달라진 것 | 할 일 |
|---|---|
| 결과에 다른 팩의 글도 있다 | 한 팩의 글만 원하면 `pack_ids`를 준다 |
| 팩을 골랐을 때 `pack_filter.pack_ids`가 팩의 목록이 아니라 `null`이다. 팩을 정하지 않은 REST와 CLI의 질의도 그렇다. `pack_count`, `scope: "all_readable"`, `preferred_pack`이 함께 있다 | 고른 팩은 `preferred_pack`이나 `selected_packs`에서 읽는다 |
| `selected_packs[i].matched`가 없고, `score`는 고른 팩이 얻은 표의 몫(0에서 1)이다 | 낱말 점수에 기대던 문턱을 없앤다 |
| `auto_pack could not select a pack ...`, `auto_pack content probe ...` 경고가 없다 | 없다. 결과가 있으면 늘 팩을 고른다 |
| `OPENCRAB_AUTO_PACK_MIN_SCORE`를 읽지 않는다 | 서비스의 환경 변수에서 지운다. 남겨 두어도 해가 없다 |
| 찾는 일이 두 번이다. 임베딩은 한 번이다 | 시간이 중요하면 끈다 |

재현 명령: `pytest tests/test_issue1205_preferred_pack.py tests/test_issue1205_query_entries.py -q`.

## 28. 벡터 파일의 쪽 지도

**하지 않아도 된다.** 답과 거리는 같고 벡터 검색이 느릴 뿐이다. 이 변경(#1231) 뒤에 만든 단일 파일과 다섯 파일의 `vectors.db`는 처음부터 이 설정이다. 앞에 만든 파일은 저절로 바뀌지 않는다. 운영자가 한 번 `VACUUM`으로 바꾼다.

sqlite-vec은 벡터 1024개를 값 하나(1024차원이면 4MB)로 저장한다. SQLite는 큰 값의 뒤쪽을 읽을 때 쪽의 사슬을 앞에서부터 따라가고, 다음 쪽의 번호는 앞 쪽 안에 있다. 그래서 벡터 하나(4KB)를 읽거나 쓰려고 많게는 4MB를 읽는다. `auto_vacuum=INCREMENTAL`인 파일에는 쪽마다 부모를 적은 지도가 있어, 이어져 놓인 사슬을 쪽을 읽지 않고 지나간다. 이득은 `VECTOR_ANN=binary`의 마지막 단계와 벡터의 쓰기에서 크다.

단일 파일이면 `single.db`, 다섯 파일이면 `vectors.db`(또는 `VECTOR_DB_FILE`의 파일)에 한다. 아래 명령의 `<벡터 파일>`이 그 경로다. 다른 파일에는 벡터 표가 없으므로 하지 않는다. 먼저 지금의 설정을 본다. 서비스를 멈추지 않아도 된다. `2`이면 할 일이 없다. `0`이면 아래를 한다. `-readonly`를 빼면 경로가 틀렸을 때 빈 파일이 생기고, 빈 `single.db`가 생긴 다섯 파일 폴더는 열리지 않는다.

```bash
sqlite3 -readonly <벡터 파일> 'PRAGMA auto_vacuum;'
```

- 사전 조건: [백업](./live-backup.md)이 있다. 그 파일의 크기의 두 배까지 디스크가 더 든다. 새 사본을 임시 폴더에 만들고 WAL에 다시 쓰기 때문이다. 임시 폴더가 메모리에 있으면 `SQLITE_TMPDIR`로 디스크의 폴더를 준다.
- 정지 범위: 저장소를 여는 서비스, 작업자, 타이머와 CLI를 모두 멈춘다. 파일을 통째로 다시 쓰므로 걸리는 시간은 크기에 비례한다. 작은 ARM 장치에서 수 GB에 몇 분쯤이다.
- 명령: 두 문장을 한 연결에서 실행한다. 설정만 하고 `VACUUM`을 하지 않으면 바뀌지 않는다.

```bash
sqlite3 <벡터 파일> 'PRAGMA auto_vacuum=INCREMENTAL; VACUUM;'
sqlite3 -readonly <벡터 파일> 'PRAGMA auto_vacuum; PRAGMA integrity_check;'
```

- 검증: 둘째 명령이 `2`와 `ok`를 낸다. 서비스를 시작한 뒤 벡터 질의의 답이 앞과 같다. 바꾸기 전에 질의 몇 개의 답을 적어 두고 견준다. 견주는 까닭은 [26절](#파일은-줄지-않는다)의 `VACUUM` 검증에 있다.
- 단일 파일에서는 `schema_version`이 바뀌어 [16절](#16-문서-저장소의-선택-색인)의 캐시를 다시 만들고 FTS 인증이 무효가 된다. 벡터 검색의 행 파일(`*.anncache`)도 첫 질의가 다시 만든다. 그래서 첫 질의는 느리다.
- 백업과 복원은 쪽을 그대로 옮기므로 설정이 따라간다. 바꾸기 전의 백업을 복원하면 다시 `0`이다.
- `INCREMENTAL`은 저절로 파일을 줄이지 않는다. 빈 쪽은 전처럼 다음 쓰기가 다시 쓴다.
- 한계: 이득은 이어져 놓인 쪽에서만 난다. 많이 지운 뒤 흩어진 빈 쪽에 새로 놓인 묶음은 앞처럼 많이 읽는다. 설정이 없을 때보다 나빠지지는 않는다. `VACUUM`을 다시 하면 이어진다.
- 한계: `VECTOR_DB_FILE`이 `graph.db`나 `doc_store.db`를 가리키면 다른 저장소가 그 파일을 먼저 만들 수 있고, 그러면 새 파일도 `0`이다. 이 절의 명령으로 바꾼다.
- 롤백: 백업을 복원한다. 옛 코드도 이 파일을 그대로 읽고 쓰므로, 코드를 되돌리려고 설정을 되돌릴 필요는 없다.

재현 명령: `pytest tests/test_issue1231_auto_vacuum.py -q`.

## 29. 임베딩 모델의 검사

### 임베딩 서버가 다른 모델로 답할 때

서버의 목록이나 KURE의 판으로 다른 모델인 것이 드러난 벡터와, `EMBED_DIM`과 다른 차원의 벡터를 쓰지 않는다(#1233). 전에는 차원이 같으면 조용히 저장했다. 다른 모델인지 알 수 없으면 경고하고 쓴다. 규칙은 [임베딩 백엔드](./ARCHITECTURE.md#8-임베딩-백엔드-embedding_backend)에 있다.

| 로그 | 할 일 |
|---|---|
| `EmbeddingAnswerError: ... answered with model A, not B` | 서버에 B가 올라와 있는지 본다. 같은 모델의 두 이름이면 `OPENAI_EMBED_MODEL`을 A로 바꾼다 |
| `EmbeddingAnswerError: ... returned N dimensions, but EMBED_DIM is M` | 모델과 `EMBED_DIM`을 맞춘다. 저장된 벡터와 같은 모델이어야 한다 |
| `임베딩 서버가 다른 이름으로 답했다. 벡터는 쓴다` | 별칭이면 할 일이 없다. 모르는 이름이면 서버의 모델을 확인한다 |

이름이 모델 파일의 경로이면 로그에는 마지막 조각만 나온다. `OPENAI_EMBED_MODEL`에 적을 전체 이름은 서버의 `/models` 목록에서 본다.

이미 저장된 벡터가 어느 모델의 것인지는 저장된 자료로 알 수 없다. 다른 모델로 답하던 기간에 쓴 것이 있으면 그 자료를 다시 적재한다.

재현 명령: `pytest tests/test_issue1233_answered_model.py -q`.

### KURE-v1이 아닌 모델의 로컬 폴백

`OPENAI_EMBED_MODEL`이 KURE-v1이 아니고 `LOCAL_GGUF_PATH`가 비어 있으면 로컬 폴백이 꺼진다(#1241). 전에는 원격이 모두 실패하면 설정과 상관없이 KURE-v1이 임베딩했다. 차원이 같으면 다른 모델의 벡터가 조용히 섞였다. 기본 설정은 그대로다.

마지막 이름에 `kure`가 있고 판이 1이거나 없으면 KURE-v1으로 본다(`text-embedding-kure-v1`, `nlpai-lab/KURE-v1`, `kure`). 마지막 이름에 판이 없으면 판이 적힌 가장 가까운 폴더를 따른다(`KURE-v1/model.gguf`). 전에는 조직의 이름도 읽어 `kure-lab/KURE-3`을 KURE-v1으로 보았다(#1439). 마지막 이름이 `kure`도 모델 파일도 아닌 `kure-v1-lab/bge-m3`과 `hub/models--kure-lab--bge-m3`도 전에는 KURE-v1으로 보았다(#1476). 폴더에 판 없이 `kure`만 있거나(`kure/model.gguf`) 서로 다른 판이 함께 적힌 이름은 이제 폴백이 꺼지므로 아래 표의 첫 줄을 따른다. 폴백이 꺼지는 설정이면 서버를 시작할 때 표준 오류나 로그에 `임베딩 폴백이 꺼져 있다`로 시작하는 한 줄이 나온다.

| 설치 | 할 일 |
|---|---|
| KURE-v1을 다른 이름으로 띄웠다 | 서버의 이름을 위의 꼴로 바꾸거나, 내려받은 파일의 경로를 `LOCAL_GGUF_PATH`에 적는다. 기본 자리는 `~/.cache/localcrab/models/KURE-v1-Q8_0.gguf`다 |
| 다른 모델을 쓰고 같은 모델의 GGUF가 있다 | `LOCAL_GGUF_PATH`에 그 파일을 적는다. 파일이 없으면 켜지지 않는다 |
| 다른 모델을 쓰고 GGUF가 없다 | 원격이 모두 실패하면 임베딩도 실패한다. `OPENAI_API_BASE`에 서버를 하나 더 적을 수 있다 |

다른 1024차원 모델을 쓰면서(`kure-lab/KURE-3`이나 `kure-v1-lab/bge-m3`처럼 읽힌 이름도 같다) 원격이 멈추거나 쓸 수 없는 벡터를 준 동안 저장한 글이 있으면 그 벡터는 KURE-v1의 것일 수 있다. 저장된 자료로는 가릴 수 없으므로 그 기간의 자료를 다시 적재한다.

재현 명령: `pytest tests/test_issue1241_other_model_fallback.py -q`.

## 30. 이름과 본문이 빠진 벡터

`opencrab packs audit`가 `vector_text_incomplete`를 더 센다(#1268). 노드의 벡터에 저장된 글에 그 노드의 이름이나 본문이 없는 것이다. 이름을 나중에 채우고 벡터를 다시 쓰지 않은 옛 도구의 자료에 있을 수 있다. 그런 노드는 뜻으로 찾는 검색에 나오지 않는다. 판정은 경고이고 종료 코드는 바뀌지 않는다.

- `fields`에 빠진 속성의 이름과 노드 수가 있다. 0이면 할 일이 없다.
- 단일 SQLite에서는 `opencrab packs repair-rows`로 고친다([절차](pack-contract-layer.md#어긋난-행의-수리-951-305)). 벡터만 다시 쓴다. 임베딩 서버를 다른 일과 같이 쓰면 `--pause`로 묶음 사이를 쉰다. 다섯 파일에서는 그 팩의 파일을 `load_nodes`로 전량 적재한다. 증분 적재로는 낫지 않는다. PostgreSQL에는 이런 노드를 세는 명령이 없다.
- 롤백: 데이터 형식은 바뀌지 않는다. 고친 벡터는 옛 코드도 그대로 읽는다.

재현 명령: `pytest tests/test_pack_audit.py tests/test_pack_repair_rows.py -q`.

## 31. `%XX`나 `?`가 있는 데이터 폴더

SQL 저장소가 `LOCAL_DATA_DIR`을 문자열 주소로 바꾸지 않고 그대로 연다(#1279). 경로에 `%`와 16진수 두 글자(`a%20b`)도 `?`도 없으면 바뀌는 것이 없다.

- 전에는 SQLAlchemy 2.1에서 `a%20b`의 `opencrab.db`와 `billing.db`를 `a b`에서 열었다. `a b`가 없으면 시작하지 못했고, 있으면 그 폴더에 만들었다. `graph.db`, `doc_store.db`, `vectors.db`는 `a%20b`에 있다. SQLAlchemy 2.0은 해당하지 않는다.
- 그렇게 갈린 폴더는 `graph.db`나 `doc_store.db`가 있는데 `opencrab.db`가 없으므로 [19절](#19-덜-갖춰진-데이터-폴더의-거부)의 셋째 상태로 거부된다. 서비스를 멈추고 두 폴더를 백업한 뒤, 푼 이름의 폴더에서 `opencrab.db`와 `billing.db`를 곁파일(`-wal`, `-journal`)까지 `LOCAL_DATA_DIR`로 옮긴다. `LOCAL_DATA_DIR`에 같은 이름의 파일이 이미 있으면 덮어쓰지 않는다. 2.0에서 쓰다가 2.1로 올린 설치가 그렇다. 이때는 시작이 거부되지 않고 옛 등록부가 열리므로, `opencrab user list`와 `packs list`를 두 폴더에서 견주어 쓰던 것을 고른다. 푼 이름의 폴더를 다른 설치가 쓰고 있으면 두 설치가 등록부 하나를 함께 쓴 것이므로 옮기지 말고 복사한다.
- 경로에 `?`가 있는 폴더도 쓸 수 있다. 전에는 `init`과 첫 시작, `storage import`, 새 폴더로 하는 복원이 거부했다.
- `Settings.sqlite_url`은 문자열이 아니라 SQLAlchemy의 `URL`이다. `SQLStore`와 `create_engine`에는 그대로 넘긴다. 파일 경로는 `.database`로 읽는다. `SQLStore`에 직접 적어 넘기는 문자열 주소는 전처럼 SQLAlchemy의 규칙을 따르므로, 경로로 주소를 만들 때는 `opencrab.stores.sql_store.sqlite_file_url`을 쓴다.
- `POSTGRES_URL`의 데이터베이스 이름도 SQLAlchemy 2.1에서는 `%XX`가 풀린다. 2.1을 쓰고 이름에 `%`가 있으면 `%25`로 적는다.
- 롤백: 데이터 형식은 바뀌지 않는다. 옛 코드로 돌아가면 이 이름의 폴더를 다시 잘못 연다. 먼저 폴더의 이름을 바꾼다. 단일 파일 폴더의 이름을 바꾸려면 백업에서 새 폴더로 복원한다.

재현 명령: `pytest tests/test_issue1279_path_url.py -q`.

## 32. 노드 BM25 지연 기록

#1318부터 MCP, REST, CLI 응답에는 노드 BM25의 지연 경고가 없다. 이 경고로 느린 질의를 세던 곳은 서버 기록의 도구 호출 줄에서 `phases`의 `query.bm25`를 읽는다. 한 호출에서 여러 번 검색하면 시간의 합과 횟수가 나온다.
SQLite 검색이 예산을 넘으면 기존 INFO 기록에 걸린 시간과 예산이 남는다. 저장소 이관은 필요 없다.

## 33. 긴 속성이 잘린 노드

`_TEXT_FIELDS` 밖의 문자열은 1,200자 뒤도 65,536자까지 색인한다(#1172).
배포해도 색인 형식과 저장된 게시물, 벡터는 그대로다. SQLite에서 새 낱말이 빠진 옛 게시물이 남아 있으면
`opencrab packs bm25-index verify`의 `ok`가 거짓인 것이 정상이다.
질의는 저장된 게시물 기준으로 답과 순위가 맞는다. 빠진 낱말은 다시 써야 찾는다.
이동은 `bm25_mapping_content`로 거부될 수 있다.

### 대상 찾기

백업 사본에서 `statement`, `body` 등 지정 이름 밖에 1,200자를 넘는 문자열이 있는 노드를 찾는다.
아래 예는 새 코드로 별도 Python 프로세스에서 실행한다. 단일 SQLite는 `single.db`, 다섯 파일은
`doc_store.db`를 연다. 같은 문서에서 두 상한으로 만든 글을 견주므로 목록과 깊이 제한 밖의 값은 빠진다.

```python
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from opencrab.ontology import bm25

uri = Path("single.db").resolve().as_uri() + "?mode=ro"
sql = "SELECT space, node_id, properties FROM doc_nodes WHERE length(properties) > 1200"
with closing(sqlite3.connect(uri, uri=True)) as db:
    for space, key, raw in db.execute(sql):
        props = json.loads(raw)
        node = {"properties": props}
        with patch.object(bm25, "_MAX_PROPERTY_TEXT", 1200):
            old = bm25._node_text(node)
        if old != bm25._node_text(node):
            print(json.dumps([props.get("pack_id"), space, key]))
```

출력은 팩 id, 공간, 노드 id 순이다. 이미 다시 쓴 노드도 나온다.
배포 전 백업에서 대상을 고른다. 배포 후라면 쓰기 기록과 노드 벡터의 `document`도 확인한다.
PostgreSQL은 사본의 `doc_nodes.properties`를 JSONB 객체로 읽어 같은 비교를 한다.
메모리 BM25는 새로 만들 때 새 글을 쓰지만 저장된 벡터는 그대로다.

`packs audit`의 `vector_text_incomplete`는 지정 속성만 검사한다.
`packs repair-rows`는 노드 BM25가 문서와 다르면 `bm25_stale`로 건너뛴다.

### 대상만 다시 쓰기

1. 백업을 확인하고 대상 팩의 다른 쓰기를 멈춘다. 새 코드로 서버를 실행한다.
2. 팩 소유자가 MCP `ontology_add_node`에 `pack_id`와 현재 문서의 `space`, `node_type`, `node_id`를 보낸다.
   현재 저장된 `properties`에서 `owner_id`만 빼고 함께 보낸다. 여러 건이면 `pack_ingest`에 `pack_id`와 대상 `nodes`만 보낸다.
   포크도 해당 팩에서 따로 쓴다. 같은 팩의 원문과 id를 공유하면 벡터는 원문 것으로 남는다([24절](#24-원문과-노드가-같은-id를-쓰는-벡터)).
3. 파일의 속성을 그대로 보내면 적재기가 더한 `label`이나 JSON 글로 바꾼 객체 때문에 충돌할 수 있다.
   파일이 원본이면 `load_nodes`로 전량 적재해도 된다. 증분 적재(`incremental`)는 같은 행을 건너뛰므로 쓰지 않는다.
   속성에 `created_by`, `user_id`, `tenant_id`, `subject_id`가 있는 노드는 두 도구가 거부한다. 원본 파일로 전량 적재한다.
   원본 파일이 없는 포크는 [노드 색인을 다시 만들면](issue-541-db-bm25.md) 낱말 검색이 찾는다. 벡터는 옛 글로 남는다.
4. `stores.docs`와 노드 소유의 `stores.vector`가 `ok`로 시작하는지 본다. `pack_ingest`는 `status`가 `ok`이고
   `node_errors`가 비었는지 본다. 벡터의 `document`와 검색을 확인한다. SQLite는 위 검사에서 `pending`이 0이고 `ok`가 참이어야 한다.

롤백은 코드만 되돌린다. 저장된 게시물 기준으로 질의와 순위는 맞는다. 백업을 복원하면 배포 뒤의 쓰기를 잃는다.

## 34. U+318D로 이은 낱말의 원문 색인

SQLite 저장소를 새 코드로 올리거나 옛 백업을 복원한 뒤 아래 명령으로 확인한다(#1367).
다섯 파일과 단일 파일에서 절차가 같다. 새로 쓰는 글은 바로 낱말이 나뉜다.
옛 색인을 그대로 두면 U+318D로 이은 두 낱말이 한 단어로 남아 각각의 낱말로는 그 자리를 찾지 못한다.
글에 적힌 대로 이어서 물어도 갱신하기 전까지는 찾지 못한다. 앞 코드는 이렇게 물으면 찾았다. 그래서 배포한 직후에 실행하기를 권한다.

1. `opencrab packs source-fts-refresh`를 실행한다. 쓰기 잠금을 잡지 않고 JSON의 `pending`에 고칠 행 수를 낸다.
2. `pending`이 0보다 크면 `opencrab packs source-fts-refresh --apply`를 실행한다.
   저장한 원문에서 색인만 다시 만든다. 원문과 벡터는 바뀌지 않는다.
3. `refreshed`는 고친 행 수다. `pending`이 0이고 종료 코드가 0인지 확인한다.
   중단되면 같은 명령을 다시 실행한다. 커밋한 묶음은 남는다.

서비스가 실행 중이어도 된다. 500행씩 커밋하고 `write.lock`을 그동안만 쥐었다가 0.15초를 쉰다. 고칠 행을 찾는 읽기는 잠금 밖에서 한다.
시간은 색인의 글 길이와 고칠 행 수에 따라 달라진다. 기본 명령은 색인을 한 번 읽고, 적용은 마지막 검사 때 한 번 더 읽는다.
단일 파일에 유효한 인증이 없으면 첫 묶음에서 색인 전체를 읽어 인증을 만든다.
작업 시간을 가늠하려면 백업을 복원한 사본에서 `time opencrab packs source-fts-refresh --apply`로 잰다.
쓰기 대기가 길어지면 한가한 시간에 이어서 실행한다. 변경 기록이 없거나 바뀐 행이 많으면 다음 검색이 행 지도를 다시 만든다.

종료 코드 1은 실행 거부나 쓰기 실패다. 도중에 실패하거나 Ctrl-C로 끝나면 그때까지 고친 수를 `refreshed`에 낸다. 커밋과 셈 사이에 끊긴 한 묶음은 빠질 수 있다.
3은 색인을 쓸 수 없거나 마지막 검사가 실패했거나 불일치가 남았다는 뜻이다.
조회 색인이 없는 오래된 백업에서는 `--apply`가 3으로 끝난다. 새 코드의 서비스로 저장소를 한 번 열면 색인이 생기므로 그 뒤에 다시 실행한다.
원문 없는 행은 `pending`에서 빼고 그대로 둔다. `after.orphan_rows`가 0보다 크면 `opencrab packs source-fts-orphans`로 확인한다.

옛 코드는 새 색인을 그대로 읽는다. 옛 코드가 다시 쓴 행만 예전 모양으로 돌아간다.
