# LocalCrab

LocalCrab은 **로컬에서 실행하는 온톨로지 지식 서비스**입니다. 문서와 데이터를 9-space MetaOntology 그래프로 적재하고, 벡터, BM25, 그래프를 결합한 하이브리드 검색을 MCP 인터페이스로 제공합니다. Docker 없이 SQLite(sqlite-vec 벡터 백엔드 포함)만으로 단일 머신에서 동작합니다.

[AlexAI-MCP/OpenCrab](https://github.com/AlexAI-MCP/OpenCrab)을 기반으로 한 로컬 배포판 fork입니다. 파이썬 패키지명과 엔트리포인트는 upstream 머지 충돌을 줄이기 위해 `opencrab`을 유지합니다.

호스팅 SaaS인 **[OpenCrab](https://opencrab.sh)**은 별도 서비스입니다. LocalCrab과의 관계는 [관계 문서](./docs/localcrab-opencrab-relationship.md)를 참고하세요.

---

## 핵심 기능

- **로컬 우선**: Docker가 필요 없다. SQLite 그래프, 문서, 벡터(sqlite-vec) 스토어를 쓴다.
- **9-space MetaOntology 그래프**: 문법 검증 기반 노드와 엣지 적재.
- **하이브리드 검색**: 벡터(semantic) + BM25(키워드) + 그래프 이웃 탐색을 RRF로 통합.
- **한국어 검색 품질**: OpenAI 호환 임베딩 서버(LM Studio 등) + 로컬 GGUF 폴백으로 KURE-v1 등 한국어 특화 모델 지원.
- **MCP 서버**: Claude Code, IDE, 원격 클라이언트에 stdio 또는 직접 Streamable HTTP(`serve --transport http`)로 연결.
- **팩 내보내기** (선택): 구축한 그래프를 OpenCrab Pack v1 ZIP으로 내보내기 가능.
- **단일 파일 배치**가 새 설치의 기본이다. 그래프, 문서, 벡터, SQL을 데이터 폴더의 `single.db` 하나에 둔다. 다섯 파일 배치는 3.0.0에서 지원이 끝난다. [이관 절차](./docs/migrations.md#25-있는-폴더를-그-자리에서-단일-파일로)를 따라 준비한다.

버전 2.0.0. 버전 규칙은 [Semantic Versioning 2.0.0](https://semver.org/)이고, 공개 API 범위와 버전별 저장소 배치는 [docs/migrations.md](./docs/migrations.md)에 있다.

---

## 빠른 시작

### 1. 설치

```bash
pip install -e ".[dev]"
# Python 3.11 이상 필요
```

### 2. 초기화

```bash
opencrab init
# 현재 디렉토리에 .env 생성(LOCAL_DATA_DIR 등 기본 설정 포함) + 데이터 폴더(sqlite 모드에서 없으면), 로컬 사용자와 첫 토큰 1회 생성
```

설정은 실제 환경변수, 현재 디렉터리의 `.env`, 표준 환경 파일(`~/.openclaw/localcrab-kure.env`, `LOCALCRAB_ENV_FILE`로 바꿀 수 있음) 순으로 읽는다. 앞의 것이 뒤의 것을 덮는다. `LOCAL_DATA_DIR`의 기본값은 `~/.local/share/localcrab`이다. `SINGLE_SQLITE_FILE`은 적지 않는다. 적었으면 `opencrab init`이 거부된다. 끊긴 `opencrab init`은 다시 실행하면 이어서 끝난다.

노드와 원문을 쓰기 전에 임베딩을 준비한다. 임베딩 서버(`OPENAI_API_BASE`)를 켜거나 로컬 모델을 쓰는 `gguf`를 함께 설치한다([임베딩 백엔드](#임베딩-백엔드)). 단일 파일은 임베딩하지 못한 노드와 원문을 저장하지 않고 쓰기를 거부한다. `VECTOR_COLLECTION`은 벡터 저장소를 처음 열 때 굳는다. `opencrab status`나 `query` 같은 읽기도 연다. `EMBED_DIM`은 첫 벡터를 쓸 때 굳는다. 둘 다 `opencrab init` 바로 뒤에, 다른 명령을 쓰기 전에 정한다. `init` 전의 다른 명령은 파일을 만들지 않고 끝난다.

### 3. 실행

```bash
opencrab serve
# STORAGE_MODE=sqlite (기본) SQLite(그래프, 문서, 벡터)
```

**SQLite 모드 스토어 구성:**

| 역할 | 백엔드 | 새 설치 (`LOCAL_DATA_DIR` 기준) | 다섯 파일 배치 |
|------|--------|------------------------------|------|
| 그래프 | `LocalGraphStore` (SQLite BFS) | `single.db` | `graph.db` |
| 문서 | `LocalSQLDocStore` (SQLite) | `single.db` | `doc_store.db` |
| 벡터 | `SqliteVecStore` | `single.db` | `vectors.db` |
| SQL | SQLStore (SQLite) | `single.db` | `opencrab.db` |
| 사용량 | SQLStore (SQLite) | `billing.db` | `billing.db` |

`STORAGE_MODE=sqlite`에서 `opencrab init`과 `OPENCRAB_BOOTSTRAP_ON_EMPTY=1`은 새 폴더에 단일 파일을 만든다. Windows, 하드 링크를 지원하지 않는 파일 시스템, `VECTOR_BACKEND=pgvector`에서는 다섯 파일로 시작한다. 단일 파일에서는 pgvector를 켤 수 없다.

**3.0.0에서 다섯 파일, 두 혼합 구성, 옛 복합 키 그래프 읽기와 Windows 직접 실행의 지원이 끝난다.** 2.1.0은 서버 시작과 `opencrab status`에서 한 번 예고한다. 다섯 파일로 시작한 `opencrab init`도 알린다. 예고 때문에 시작을 막거나 자료를 자동으로 옮기거나 지우지 않는다.

- 다섯 파일과 sqlite-vec을 쓰면 서비스를 멈추고 백업한다. `opencrab storage import`로 확인하고 `opencrab storage import --apply`로 합친다. `opencrab storage import --undo --apply`는 보존한 옛 파일을 되돌린다. 이관 뒤의 쓰기는 따라가지 않는다. 하드 링크가 가능한 파일 시스템이 필요하다. Windows 사용자는 저장소와 관계없이 WSL의 Linux 등 다른 OS에서 실행한다. 다섯 파일은 그쪽으로 옮긴 뒤 합친다.
- 벡터만 SQLite에 두었고 파일이 있다면 `python scripts/migrate_sqlite_to_pg.py --only vector --verify`로 복사한다. 반대 구성은 새 PostgreSQL에 등록부를 옮기고 팩을 다시 적재한다. 노드 키가 `(node_type, node_id)`이면 먼저 `python scripts/migrate_graph_identity.py --backend sqlite`로 계획을 확인한다. PostgreSQL에서는 `--backend pg`를 쓴다. [구성별 준비와 복구](./docs/migrations.md#300에서-지원이-끝나는-배치)를 먼저 읽는다.

**단일 파일 배치:** graph, doc, vector, sql 저장소가 한 SQLite 파일을 나눠 쓴다. `LOCAL_DATA_DIR`이 단일 root이면 스스로 알아보므로 `SINGLE_SQLITE_FILE`은 비워 두어도 된다. root에는 `single.db`, `billing.db`, `ledger.json`, `manifest.json`, `marker.json`, `single.db.lifetime.lock`이 있고 `STORAGE_MODE=sqlite`, sqlite-vec 벡터 백엔드, `LOCAL_DATA_DIR`=root가 전제다. 다섯 파일 디렉터리를 root로 바꾸는 절차와 도구는 [마이그레이션](#마이그레이션)을 본다. 지원 스키마의 단일 모드는 팩 증분 노드, 청크와 마감 삭제를 처리한다. 운영자 `delete_pack`은 콘텐츠와 등록부 및 팩 세대를 한 트랜잭션으로 삭제하며 외부 저널을 만들지 않는다. 명령은 `opencrab packs delete`이고 MCP와 REST 삭제 도구는 없다. 로더는 진입과 실제 쓰기 단위에서 필요한 구성을 확인한다. 노드 빌더는 임베딩 뒤 실제 단위에서 구성과 시작 세대 및 요청 팩을 재검증하고 재인가한다. 직접 청크는 미사용 노드 등록부와 BM25를 요구하지 않는다. 행별 소유 충돌은 해당 행을 보존하고 전체 요청 키와 고정 사유 코드로 경고한다. 설계와 지원하지 않는 기능은 [docs/issue-671-single-db-conversion.md](./docs/issue-671-single-db-conversion.md)에 있다.

> 벡터 백엔드는 정하지 않으면 `STORAGE_MODE`를 따릅니다. 상세: [벡터 스토어 백엔드 섹션](#벡터-스토어-백엔드-vector_backend), [벡터 백엔드 매트릭스](./docs/vector-backends.md).

`STORAGE_MODE=pg`로 실행하면 4스토어(graph/doc/sql/vector) 전부가 PostgreSQL 한
서버(`POSTGRES_URL`)로 통합됩니다. `PGGraphStore`/`PgDocStore`/`SQLStore(PG)`/
`PgVectorStore`(pgvector HNSW), SQLAlchemy 공유 엔진과 MVCC 다중 라이터. 설치:
`pip install ".[pg]"`. 상세: [벡터 스토어 백엔드 섹션](#벡터-스토어-백엔드-vector_backend).

시작할 때 PostgreSQL 연결이나 그래프 카탈로그 조회에 실패하면 서버는 시작을 거부하고 `opencrab status`는 그래프를 `UNAVAILABLE`로 표시합니다.
연결을 복구한 뒤 다시 시작합니다.

`docker compose up`으로 PostgreSQL과 REST 앱을 함께 띄울 때는 먼저 `.env`에 `COMPOSE_STORAGE_MODE=pg`를 적습니다.
정하지 않으면 REST 앱이 시작을 거부합니다. 옛 docker 모드의 데이터가 있으면 [마이그레이션 8절](./docs/migrations.md#8-지운-백엔드에서-sqlite로)을 먼저 따릅니다.

> **운영 권장**: 기본은 `STORAGE_MODE=sqlite`입니다. graph/doc/sql/vector(sqlite-vec)를
> 전부 SQLite 한 규율로 통일해 백업 디렉터리 1개와 정합성 관리 대상 1개로 운영합니다.
> 실시간 동시 write(MCP 서빙 중 백그라운드 로더)가 확정 요구이거나 벡터가 수백만
> 스케일로 커지면 `STORAGE_MODE=pg`(PostgreSQL 단일 통합, 4스토어 전부 PG, MVCC 다중
> 라이터, `pip install ".[pg]"`, [벡터 백엔드 매트릭스](./docs/vector-backends.md)의
> pgvector 절)로 이행하세요. 기존 SQLite에서 PG로 옮기는 데이터 이관(문서, SQL, 벡터는 1:1 복사이며 재임베딩이 없다.
> 그래프는 아직 이 스크립트로 옮기지 못한다)은 [마이그레이션](#마이그레이션)을 보세요.
> 저장소 모드는 이 둘뿐입니다. 2.0.0에서 `local`의 이름을 `sqlite`로 바꿨고(옛 이름도 계속 받습니다) `docker`(Neo4j, MongoDB, Chroma HTTP)와 `kuzu` 모드, Chroma 벡터 백엔드(`VECTOR_BACKEND=chroma`), minilm 임베딩(`EMBEDDING_BACKEND=local`)을 지웠습니다.
> 옛 모드의 데이터가 있으면 올리기 전에 [마이그레이션 8절](./docs/migrations.md#8-지운-백엔드에서-sqlite로)을 보세요.

아키텍처 상세는 [ARCHITECTURE.md](./docs/ARCHITECTURE.md) 참고.

### 4. 적재 & 질의

웹 대시보드에서는 그래프를 보고 질의하거나 내 팩의 공개 범위를 바꿀 수 있습니다.
글은 CLI의 `opencrab ingest`, MCP의 `pack_ingest` 또는 REST의 `POST /api/ingest`로 적재합니다.
REST 앱의 기본 등급 `free`는 원문 수에 상한이 있습니다(`OPENCRAB_TIER`).

왼쪽에 사용자 토큰을 입력하면 브라우저가 `oc_user_token`에 저장합니다.
대시보드를 열면 옛 키 `oc_api_key`는 읽지 않고 삭제를 시도합니다.
옛 키에만 토큰을 저장했다면 사용자 토큰을 다시 입력하세요.

```bash
# 파일 인제스트 (벡터 + 문서 스토어)
opencrab ingest ./docs --recursive --extension .md,.txt   # 파일을 UTF-8 텍스트로 읽는다. PDF 같은 이진 형식은 지원하지 않는다

# 하이브리드 검색
opencrab query "시스템 성능 지표 및 오류율"

# 모든 스토어 연결 상태 확인
opencrab status

# MetaOntology 전체 문법 출력
opencrab manifest
```

### 5. MCP 서버 연결

**stdio (Claude Code 등):**

```bash
claude mcp add localcrab -- opencrab serve
```

또는 설정 파일에 직접 추가:

```json
{
  "mcpServers": {
    "localcrab": {
      "command": "opencrab",
      "args": ["serve"]
    }
  }
}
```

**원격 접근 (직접 Streamable HTTP, Tailscale, cloudflared 등):**

`serve --transport http`가 `/mcp` 엔드포인트를 직접 노출한다(supergateway 불필요).

**프로토콜은 dual-era 다(#136).** 2026-07-28 modern 계약(요청별 `_meta`, `server/discover`, 표준 헤더 검증, Origin guard)과 legacy initialize handshake 를 같은 엔드포인트에서 함께 서빙한다. era 판정 규칙, 클라이언트 호환성 매트릭스, `MCP_PROTOCOL_VERSIONS`/`MCP_ALLOWED_ORIGINS` 설정은 [docs/mcp-protocol-compat.md](docs/mcp-protocol-compat.md) 를 본다.

**인증은 사용자별 토큰뿐이다(#145).** 무인증 모드와 공유 비밀(`--auth-token-file`, `LOCALCRAB_MCP_TOKEN`, `LOCALCRAB_MCP_TOKEN_FILE`, `OPENCRAB_API_KEY`)은 삭제됐다. 그 환경변수가 남아 있으면 **기동을 거부**한다(효력 없는 변수를 보고 보호받는다고 믿는 상태가 가장 위험하다).

```bash
# 1) 로컬 사용자 + 첫 토큰 생성 (1회)
opencrab init

# 2) 원격 클라이언트마다 사용자와 토큰 발급
opencrab user add "my-laptop"
opencrab token issue <user_id>          # 평문은 이때 한 번만 출력된다

# 3) 기동 (헤더 인증)
opencrab serve --transport http --host 127.0.0.1 --port <port>

# 4) 헤더를 못 보내는 클라이언트가 있을 때만
opencrab serve --transport http --host 127.0.0.1 --port <port> --allow-query-token
```

```json
{
  "mcpServers": {
    "localcrab": {
      "type": "http",
      "url": "http://<host>:<port>/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

> **`--allow-query-token` 은 기본 꺼짐이다.** 켜면 `"url": "http://<host>:<port>/mcp?token=<token>"` 형태가 통하지만, URL 자격증명은 프록시 로그, 브라우저 히스토리, Referer 헤더에 남는다. 서버 자신의 uvicorn 로그는 `token` 값을 가려 기록한다. 헤더 인증이 권장 경로다. 켠 배포는 토큰을 더 자주 회전하고 클라이언트마다 별도 토큰을 발급할 것.
>
> **어느 클라이언트가 어느 방식을 지원하는지는 [`docs/mcp-client-auth.md`](docs/mcp-client-auth.md) 를 본다.** 특히 **claude.ai 웹은 커스텀 헤더를 설정할 수 없어 쿼리 파라미터가 유일한 수단**이다. 인증 메커니즘을 제거하거나 기본값을 바꾸기 전에 그 표에서 사용 중인 클라이언트가 없는지 먼저 확인할 것.
>
> 헤더와 쿼리 토큰이 함께 오면 **헤더가 결정한다.** 헤더가 있는데 무효면 쿼리로 폴백하지 않고 401이다. 폴백하면 쓰레기 헤더를 붙여 `--allow-query-token` 제한을 우회할 수 있다.
>
> `/mcp`는 `Origin` 헤더가 있는 요청을 loopback 출처이거나 `MCP_ALLOWED_ORIGINS`에 적힌 출처일 때만 받는다. 브라우저에 직접 노출하는 배포는 `MCP_ALLOWED_ORIGINS`에 `http(s)://host[:port]` 형태 항목을 쉼표로 이어 **허용 목록을 명시**한다(경로, 쿼리, `null`, 빈 항목은 기동을 거부한다). 설정하지 않으면 loopback 출처만 통과한다. REST 앱(`apps/api`)의 CORS는 별개이며 `OPENCRAB_CORS_ORIGINS`로 정한다([기타 환경변수](#기타-환경변수)).

> **uvicorn 단일 워커**로 실행된다(serve가 강제). 저장소의 제약은 아니다. 프로세스마다 메모리에 두는 BM25 색인과 임베딩 모델을 하나로 유지하려고 1로 둔다. `/mcp` 의 POST, GET, DELETE 모두 인증을 요구한다(`/healthz` 는 예외).

---

## CLI 명령어

| 명령어 | 설명 |
|--------|------|
| `opencrab init` | `.env` 생성(`--force`로 덮어쓰기) + 데이터 폴더(sqlite 모드에서 없으면), 로컬 사용자와 첫 토큰 생성. 사용자가 있으면 그대로 둔다. `SINGLE_SQLITE_FILE`을 적었으면 거부 |
| `opencrab --version` | 설치 메타데이터의 패키지 버전 출력(editable 설치는 재설치 전까지 옛 값, [마이그레이션 10절](./docs/migrations.md#10-배포-절차와-editable-설치)) |
| `opencrab serve` | MCP 서버 시작 (stdio 기본; `--transport http` 로 Streamable HTTP). 인증은 사용자별 토큰 필수 |
| `opencrab user add\|list\|disable\|enable` | 사용자 관리 (`add --local`은 stdio/CLI 로컬 주체로 묶음) |
| `opencrab token issue\|list\|revoke` | 사용자별 토큰 관리 (`issue --name`으로 라벨, 평문은 발급 시 1회만 출력). 없는 id를 취소하면 종료 코드 1 |
| `opencrab status` | 모든 스토어 연결 상태 확인 |
| `opencrab storage import` | 다섯 파일 데이터 폴더를 그 자리에서 단일 파일로 바꾼다. 서비스를 먼저 멈춘다. 기본은 확인만 하고 `--apply`로 적용한다. `--undo`는 보존한 옛 파일을 되돌린다. 거부는 종료 코드 1, 도중에 멈춤은 2다([절차](./docs/migrations.md#25-있는-폴더를-그-자리에서-단일-파일로)) |
| `opencrab ingest <path>` | 파일을 벡터와 문서 스토어에 인제스트 (`--recursive`, `--extension`(기본 `.txt,.md,.py`), `--pack-id`). 파일 1건 이상 실패 시 종료 코드 3. `--pack-id`나 경로로 정한 팩이 도중에 지워지고 다시 만들어지면 남은 파일은 실패다(단일 SQLite, `extract`도 같다) |
| `opencrab extract <path>` | LLM으로 노드와 엣지를 추출해 그래프에 적재 (`--recursive`, `--extension`(기본 `.md,.txt,.py`), `--model`, `--dry-run`, `--api-key`, `--pack-id`). 파일 1건 이상 실패 시 종료 코드 3 |
| `opencrab query "<질문>"` | 하이브리드 검색 (`--spaces`, `--limit`, `--offset`, `--pack-id`, `--pack-family`(같은 계열 팩 묶음, #585), `--auto-pack`/`--no-auto-pack`(팩을 정하지 않으면 기본은 켬이다. 첫 결과들이 몰린 팩에서 한 번 더 찾아 모든 팩의 결과와 번갈아 싣는다. 질문의 품번이나 함수 이름이 든 첫 결과가 있으면 그것들만 본다, #1205, #1424), `--show-pack`/`--hide-pack`, `--include-unpackaged`(무시됨, #147), `--json-output`, `--json-envelope`, 시점 좌표 `--valid-at`, `--known-at`과 다음 창 재현 `--known-seq`, `--epoch`, `--valid-window`(#810, #868)) |
| `opencrab claim-status <node_id> <status>` | 저장된 주장의 상태만 바꾼다(`candidate`, `validated`, `promoted`, `rejected`). 결과는 JSON 한 줄이고, 거부는 종료 코드 1, 일부 저장소의 실패는 3이다([주장의 상태](docs/mcp-tool-catalog.md#주장의-상태-1090)) |
| `opencrab manifest` | MetaOntology 전체 문법 출력 (`--json-output`). `--space`나 `--relation`을 주면 그 이름의 뜻을 출력한다 |
| `opencrab ocr <path>` | 이미지/문서 OCR (easyocr/tesseract/metadata 백엔드, `--backend`, `--lang`, `-o/--output`)[^media] |
| `opencrab image-context <path>` | 이미지 CLIP 스타일 증거 컨텍스트 빌드 (`--backend`, `--model-name`, `-o/--output`)[^media] |
| `opencrab packs export PACK -o FILE.zip` | 읽을 수 있는 팩 하나의 그래프와 원문을 새 Pack v1 ZIP으로 저장한다. |
| `opencrab export-neo4j-pack` | 그래프 스냅샷을 OpenCrab Pack v1 JSONL로 내보내기 (`--output` 필수, `--pack-id`, `--node-limit`, `--edge-limit`). 상한을 주지 않으면 전부 내보낸다. 상한 때문에 빠진 행이 있으면 결과에 `truncated: true`와 전체 수가 있다 |
| `opencrab assemble-pack-v1 <dir>` | 스테이징 디렉토리에서 Pack v1 ZIP 조립 (`--output`과 `--pack-id` 필수, `--title`) |
| `opencrab claim-data-dir` | PostgreSQL에 팩을 쓰는 데이터 디렉터리를 지금 `LOCAL_DATA_DIR`로 바꾼다. 기본은 읽기 전용이고 `--apply`로 적용한다([절차](./docs/pack-contract-layer.md#8-한-postgresql의-팩에-쓰는-데이터-디렉터리는-하나다-947)) |
| `opencrab packs list` | 등록부에서 읽을 수 있는 팩 목록. 판, 노드와 엣지 수, 경로는 `<LOCAL_DATA_DIR>/packs/` 아래의 매니페스트에서 읽고 없으면 빈칸이다. 표 뒤에 팩마다 소유 여부와 만든 때, 마지막 주입, 마지막 변경 시각을 한 줄씩 낸다([뜻](./docs/pack-contract-layer.md#팩의-소유-여부와-세-시각-504)) |
| `opencrab packs show <pack_id>` | 읽을 수 있는 팩 하나의 제목, 설명과 매니페스트 값. 매니페스트가 없으면 그 값은 `null`이다 |
| `opencrab packs audit PACK_ID\|--all` | 팩의 그래프, 노드 문서, 원문, 벡터가 서로 맞는지 읽기 전용으로 진단한다(`--limit`, `--json-values`, `--file <세트>/single.db`, [검사 표](./docs/pack-contract-layer.md#팩-정합성-진단-237)) |
| `opencrab packs repair-rows PACK_ID\|--all` | 진단이 찾은 어긋난 노드 행을 고친다. 기본은 계획만 내고, `--apply --plan-sha256 HEX --backup-to DIR`로 적용한다. `--rebuild-vectors FILE`은 목록의 벡터를 다시 만든다(#967). 단일 SQLite 배치만 받는다 |
| `opencrab packs delete PACK_ID` | 팩 하나를 모든 저장소와 등록부에서 지운다. 기본은 계획만 내고, `--apply --plan-sha256 HEX --backup-to DIR`로 적용한다. 이미 만든 세트가 있으면 `--backup-to` 대신 `--use-backup SET`을 준다. `--unregistered`는 등록 행 없이 남은 내용을 지운다. 단일 SQLite 배치만 받는다([절차](./docs/pack-contract-layer.md#팩-삭제-명령-178-179)) |
| `opencrab packs register PACK_ID` | 등록부에 없는 팩 id 하나를 로컬 사용자의 비공개 팩으로 등록한다. 기본은 계획만 내고 `--apply`로 적용한다. 모든 배치가 받는다([절차와 거부](./docs/pack-contract-layer.md#등록부-밖-팩-id의-등록-1044)) |
| `opencrab packs set-title PACK_ID` | 팩의 제목(`--title`)과 설명(`--description`)을 등록부에서 바꾼다. 팩 목록이 이 제목을 보이고 목록 검색이 이 글로 점수를 매긴다. 기본은 계획만 내고 `--apply`로 적용한다. 모든 배치가 받는다([순서와 거부](./docs/pack-contract-layer.md#팩의-제목과-설명-1119)) |
| `opencrab packs backfill-pack-id` | 그래프의 노드와 엣지에 `pack_id` 역보충 (기본 dry-run, `--dry-run/--no-dry-run`, `--apply`로 적용, `--assume-pack-id`). 단일 SQLite도 받는다([절차와 거부](./docs/pack-contract-layer.md#팩-소속의-역보충-686)) |
| `opencrab packs move-nodes` | 단일 SQLite 모드에서 노드 id와 임베딩을 유지해 팩 소속을 이동한다. 기본 동작은 dry run이다. |
| `opencrab packs bm25-index status\|backfill\|verify\|rebuild\|drop` | 영속 노드 BM25 색인 관리. 단일 SQLite는 `rebuild`로, 다섯 파일은 `drop`과 `backfill`로 다시 만든다([issue-541](./docs/issue-541-db-bm25.md)) |
| `opencrab packs incoming-edge-index` | 들어오는 엣지가 많은 노드의 이웃 조회를 빠르게 하는 그래프 색인의 상태를 낸다. `--apply`로 만들고 `--drop --apply`로 지운다. 로컬 SQLite만 받는다([절차](./docs/migrations.md#18-들어오는-엣지-색인)) |
| `opencrab packs document-indexes [INDEX]...` | 팩 하나의 문서 조회와 사용자 하나의 사용량 집계를 빠르게 하는 문서 저장소 색인의 상태를 낸다. `--apply`로 만들고 `--drop --apply`로 지운다. 이름을 적으면 그 색인만 다룬다. 로컬 SQLite만 받는다([절차](./docs/migrations.md#16-문서-저장소의-선택-색인)) |
| `opencrab packs prune-audit --before TIME` | 노드와 엣지마다 남은 옛 감사 행을 지운다. 기본은 지울 수와 크기만 내고 `--apply`로 지운다. 질의와 사용량의 기록은 지우지 않는다. 모든 배치가 받는다([절차](./docs/migrations.md#26-옛-감사-행의-정리)) |
| `opencrab packs source-fts-orphans` | `doc_sources` 행이 없는 소스 FTS 행을 보고하고 `--apply`로 지움. 단일 SQLite도 받는다([issue-642](./docs/issue-642-source-fts-lookup.md)) |
| `opencrab packs source-fts-refresh` | 법령의 가운뎃점(U+318D)으로 이은 낱말이 나뉘지 않은 옛 원문 색인 행의 수를 낸다. `--apply`로 저장한 원문에서 색인만 다시 만든다. 로컬 SQLite만 받는다([절차](./docs/migrations.md#34-u318d로-이은-낱말의-원문-색인)) |
| `opencrab packs repair-registry` | 생성이 끝나지 않은 팩 등록부 행을 판정하고 해소 (`--older-than`, `--promote`, `--apply`)[^repair] |
| `opencrab packs repair-anchors` | `ready` 팩이 잃어버린 graph 앵커를 다시 만듦 (`--pack-id`, `--apply`)[^anchors] |
| `opencrab versions record --input PATH` | 단일 SQLite 또는 판본을 설치한 PostgreSQL 저장소에 판본 묶음 하나를 기록한다(#882). `-`는 표준 입력이다. `--dry-run`은 쓰지 않고 예상 결과를 낸다 |
| `opencrab versions load --pack PACK --input PATH` | 빌드가 만든 판본 입력을 단일 SQLite 또는 판본을 설치한 PostgreSQL 저장소에 줄마다 적재한다. [판본 쓰기 켜기](docs/migrations.md#11-판본-쓰기-켜기)에서 적재 기록 표를 확인한다 |
| `opencrab versions plan --pack PACK --input DIR` | 단일 SQLite에서 기존 일반 행과 판본 빌드를 대조한다. 설치 전에도 읽기 전용으로 실행한다 |
| `opencrab versions migrate --pack PACK --input DIR --plan FILE --apply` | 정비 구간에서 [승인한 계획](docs/migrations.md#판본-이관)과 같은 입력만 대상별로 전환한다. 중단 뒤에는 `--restart`를 더한다 |
| `opencrab versions install` | 단일 SQLite 파일이나 PostgreSQL에 판본 표와 트리거를 설치한다. 기본은 읽기 전용 계획이다. 서비스를 멈춘 정비 구간에만 `--apply`를 쓴다([SQLite](./docs/migrations.md#11-판본-쓰기-켜기), [PostgreSQL](./docs/migrations.md#12-postgresql-판본-설치와-복원)) |
| `opencrab versions uninstall` | PostgreSQL 전용이다. 판본 행, 양의 순번 기록과 적재 기록이 모두 없을 때만 `--apply`로 해제한다 |
| `opencrab versions verify` | 판본 무결성, 예약 접두사, digest, 기록선, tzdata 재계산 대상을 읽기 전용으로 낸다 (`--pack`, `--file <세트>/single.db`, `--as <사용자>`, PostgreSQL 전용 `--export-snapshot`, 어긋남은 종료 코드 1, 읽지 못한 저장소는 2, [#811 8.4절](./docs/issue-811-time-migration.md)) |
| `opencrab versions rotate-epoch` | 판본 기록선의 `epoch`를 새 값으로 바꾼다. 기본은 계획이고 `--apply`로 적용한다. 단일 root 복원은 게시 전에 같은 갱신을 한다([#811 8.1절](./docs/issue-811-time-migration.md)) |

`packs move-nodes`는 같은 로컬 소유자의 ready 팩 사이에서만 동작한다. `--from <원-팩> --to <목적-팩> --node-id <노드-id>`로 대상을 고른다. `--node-id`는 반복하거나 `--node-ids-file <파일>`로 줄마다 지정한다. 파일에서는 줄바꿈만 빼고 빈 줄을 건너뛴다. 앞뒤 공백과 공백만 있는 줄도 id에 포함한다. 조건 선택에는 `--node-type`, `--space`, `--where KEY=VALUE`를 쓴다. `--node-type`과 `--space`의 빈 문자열은 거부한다. 공백 문자열은 자르지 않고 실제 값과 비교한다.

명시 id와 조건 선택은 함께 지정하지 않는다. `--where`는 키가 존재하고 값의 문자열이 같을 때만 선택한다. 경계 간선이 있으면 거부하며 `--with-neighbors`는 원 팩의 이웃까지 선택을 확장한다.

노드 문서가 없어도 옮길 수 있다. 문서가 있는데 소유 팩이 빠졌으면 `node_doc_without_pack`으로 거부한다. 다른 팩이 적힌 경우는 `mixed_pack_or_alias`다. 소유 팩이 빠졌으면 [이관 절차](./docs/migrations.md#팩-등록부가-없던-시기의-데이터)에 따라 원본을 다시 적재한다.

판본 행이 있는 팩도 옮긴다([#808 설계](./docs/issue-808-write-contract.md) 11.2절). 선택 단위는 논리 대상이다. 논리 대상 하나를 고르면 그 판본, 과거 개정본을 포함한 모든 개정본 노드, 원문과 청크 원문, 벡터, 노드 문서, 개정본에서 나가는 간선이 한 배치 트랜잭션에서 함께 옮겨진다.

- 개정본 노드(`vrev:`)를 `--node-id`나 `--node-ids-file`로 직접 고르면 논리 대상을 함께 주어도 `version_move_partial_selection`으로 거부한다. 조건 선택은 그 개정본의 논리 대상도 조건이 고를 때만 받는다.
- 고른 논리 대상과 고르지 않은 논리 대상 사이에 근거 참조가 있으면(과거 상태 포함, 양방향) `version_move_evidence_crossing`으로 거부한다. 함께 고르면 받는다.
- 이동 뒤 도착 팩에 원본 논리 대상과 그 fork 사본(`forked_from_id`가 원본 id)이 함께 있게 되면 `version_move_fork_lineage_conflict`로 거부한다. 그 팩에서는 원본 대상이 새 판본을 받지 못하기 때문이다. 같은 검사를 배치마다 하므로 재개와 역방향도 같다.
- 계획 뒤 그 배치가 쓸 노드에 판본이 등록되거나 새 경계 근거가 생기면 그 배치에서 멈춘다. 끝난 배치는 대상 팩, 남은 배치는 원 팩에 그대로 있다. 확정 직전에 옮긴 묶음의 팩과 원문 벡터를 `versions verify`와 같은 기준으로 검사한다. 위반이 있으면 그 배치를 되돌린다(`version_move_pack_mismatch`).
- 판본 행을 옮긴 배치는 두 팩의 `packs.member_gen`을 1 올린다. 그래서 순회 중인 판본 읽기 커서는 `cursor_stale`(`pack_changed`)로 끝난다.
- 결과의 `logical_targets`는 옮긴 논리 대상 수다. 원문을 옮기면 `locators_invalidated`가 참이고, 이동 전에 받은 원문 locator는 `source_not_found`가 된다. 이때 dry-run과 적용 결과에 `locator_notice`가 함께 나온다.
- 원장 형식 판은 2다. 판 1 원장의 재개와 역방향은 `manifest_format`으로 거부한다. 판 1로 멈춘 이동은 남은 노드의 새 계획이나 그 실행의 백업으로 정리한다([#811 설계](./docs/issue-811-time-migration.md) 10절).

적용에는 `--apply --manifest <새-원장-파일> --backup-to <root-밖-기존-백업-디렉터리>`가 필요하다. 도구는 원장을 저장하고 백업한 뒤 배치별로 쓴다. `--batch-rows`는 쓰기 배치 크기를 정하며 연결성분의 노드와 간선은 나누지 않는다. 연결성분 하나가 크기를 넘으면 그 성분만 한 배치로 처리한다.

배치마다 잠금 안에서 이동 집합 전체의 행과 BM25 색인 내용, 외부 표시 참조를 다시 대조하므로 이 옵션은 읽기량이나 잠금 시간을 제한하지 않는다. 색인 대조는 옮길 문서를 하나씩 보는 쪽과 배치마다 색인 전체를 두 번 읽는 쪽 가운데 싼 쪽으로 한다([대조 방법과 예외](./docs/issue-541-db-bm25.md#421-단일-모드의-보호-rowid-판정777-729-918-924)). 첫 쓰기 전에 표준 오류로 출력한 원장 경로와 `manifest_sha256`을 원장과 분리해 보관한다. 정상 결과에도 같은 해시를 출력한다.

중단 뒤에는 `--resume --manifest <원장> --manifest-sha256 <저장한-해시> --backup-to <기존-백업-디렉터리>`로 남은 배치를 처리한다. `--reverse`에도 같은 해시가 필요하며 누락이나 불일치면 백업과 쓰기 전에 거부한다. `--reverse`는 같은 원장으로 이동 전 상태를 복원한다. 재개와 역방향에는 선택 옵션을 지정하지 않는다. BM25 색인 손상으로 거부되면 재개해도 끝나지 않는다. 서비스를 멈추고 `opencrab packs bm25-index rebuild --yes`로 색인을 고친 뒤 재개하거나 역방향으로 되돌린다([거부 뒤의 상태](./docs/issue-541-db-bm25.md#421-단일-모드의-보호-rowid-판정777-729-918-924)). 적용, 재개, 역방향은 마지막에 옮긴 문서의 색인과 문서가 없는 자리에 남은 게시물을 확인하고, 손상이 있으면 `bm25_mapping_content`로 거부한다. 이때 이동 내용은 이미 커밋되어 있고 되돌아가지 않는다. 실패 결과의 `index_notice`가 이 상태를 알린다.

재개와 역방향은 이미 완료한 노드를 다시 쓰지 않으며 원장과 해시를 바꾸지 않는다. 원장의 배치가 연결성분이나 판본 묶음을 나누면 그 구간을 한 트랜잭션으로 처리한다. 지금 판의 계획은 연결성분과 판본 묶음을 나누지 않는다.

원장과 현재 행이 다르면 충돌로 멈추며 이미 커밋한 배치는 유지한다. 원장에는 원문과 임베딩이 있으므로 비공개로 보관한다. 메모리 BM25 캐시의 즉시 갱신은 지원하지 않으며 범위 검색 확인에는 활성 DB BM25 경로를 쓴다.

적용과 재개 및 역방향의 각 실행은 새 `operation_id`로 구분한다. 기존 logger는 시작, 커밋한 배치, 완료, 실패와 취소를 단조 경과 시간 및 집계와 함께 기록한다. 실행 결과와 실행 중 실패 결과에도 같은 식별자를 넣는다. 원장 검증 전에 거부된 호출은 실행 기록을 만들지 않는다. 팩 이름, 노드 id, 경로와 예외 원문은 기록하지 않는다.

`ingest`, `extract`와 `scripts/import_obsidian_vault.py`는 UTF-8 파일을 읽고 맨 앞의 BOM 하나를 뺀다.
UTF-8로 풀 수 없거나 NUL이 있으면 그 파일을 실패로 세고 다음 파일을 읽는다.
오류에 나오는 바이트 위치는 BOM을 포함한 파일 처음부터 0으로 센다. 다른 인코딩의 파일은 먼저 UTF-8로 변환한다.
`ingest`와 `extract`는 빈 파일과 공백뿐인 파일을 건너뛰고 이유를 알린다. Obsidian은 빈 노트도 보존한다.
Obsidian은 읽은 노트의 경로가 링크와 일치하면 그 노트에 연결한다.
경로가 일치하지 않고 같은 이름의 노트나 하위 폴더를 하나라도 읽지 못했으면 그 링크를 건너뛴다.
다른 노트에 연결하거나 임시 노드를 만들지 않는다. 기존 엣지는 유지한다.
결과 JSON의 `skipped_links`는 이렇게 건너뛴 링크의 수다. 파일을 고친 뒤 다시 가져오면 링크를 다시 확인한다.

같은 vault를 다시 가져오면 노트에서 없어진 태그와 링크의 엣지를 기본으로 지운다.
사라진 노트와 쓰지 않는 주제는 수만 알린다. 함께 지우려면 `--prune`을 붙인다.
팩을 나누려면 먼저 MCP 도구 `pack_create`로 팩을 만들고 반환된 id를 `--pack-id`로 지정한다.
자세한 내용은 [이관 문서](docs/migrations.md#obsidian-vault-다시-가져오기)를 참고한다.

```bash
python scripts/import_obsidian_vault.py --vault-root ./notes
```

`ingest`는 원본 파일의 SHA-256을 [출처 필드](docs/pack-contract-layer.md#출처-필드-1092)에 적는다.
`extract`는 문단을 모아 조각마다 본문을 최대 3,000자까지 모델에 보낸다.
긴 문단은 상한 안의 마지막 문장 끝이나 줄 끝에서 나눈다.
`.`, `!`, `?` 뒤에 공백이나 글 끝이 오면 문장 끝으로 본다. 닫는 따옴표나 괄호가 이어지면 그 뒤를 본다.
전각 문장 부호는 뒤에 공백이 없어도 된다. 문장 끝의 공백은 앞 조각에 붙이고 줄바꿈 뒤의 들여쓰기는 다음 줄에 남긴다.
문장 끝이나 줄 끝이 없으면 마지막 공백 뒤에서 나눈다.
그런 자리도 없으면 결합 문자와 이모지를 보존하면서 글자 수로 나눈다. 공백뿐인 조각은 모델에 보내지 않는다.
전에는 조각마다 2,500자 뒤가 빠졌다. 긴 문단을 다시 추출하면 모델 호출이 늘 수 있다.

세 명령의 종료 코드 `0`은 실패한 파일이 없다는 뜻이다. 처리할 파일이 없어도 같다.
다섯 파일 배치에서 `ingest`는 벡터 저장만 실패하면 화면에 알리고 `0`으로 끝난다.
`3`이면 하나 이상 실패했다. 성공한 항목은 남는다. Obsidian에서 벡터 없이 저장한 항목이 있어도 `3`이다.
`1`은 API 키 누락 같은 사전 조건 실패나 예상 밖의 오류다.
Obsidian의 `--vault-root` 값이 비었거나 지정한 폴더를 열 수 없으면 이유를 알리고 `1`로 끝난다.
하위 폴더를 열 수 없으면 그 폴더만 건너뛰고 나머지를 가져온 뒤 `3`으로 끝난다.
`2`는 명령 인자가 잘못된 경우다.

`ingest`/`extract`는 해석한 경로가 데이터 디렉터리(`LOCAL_DATA_DIR`) 아래인 파일을 건너뛴다(#520). 그 아래는 스토어와 적재 파이프라인의 중간 산출물 자리이고, `ingest`는 파일의 절대경로를 문서 id로 쓰기 때문이다. 건너뛴 파일은 건수와 함께 한 줄로 알리며 처리 대상에서 빠진다. 건너뛴 파일만 있으면 종료 코드는 `0`이다. 적재할 원본은 데이터 디렉터리 밖에 둔다.

[^repair]: 등록부 행과 팩 콘텐츠는 한 트랜잭션이 아니라, 그 사이에서 프로세스가 죽으면 `ready` 에 도달하지 못한 행이 남습니다. 이 명령은 오래된 `creating` 행을 `partial` 로 강등하고, graph 스토어를 조회할 수 없으면 아무것도 하지 않습니다. 앵커가 있어도 `ready` 로 승격하지 않습니다. 생성은 앵커를 먼저 쓰고 내용을 나중에 쓰므로 앵커가 내용의 완전함을 증명하지 않기 때문입니다(#939). SQLite에서는 강등하기 전이면 소유자가 같은 생성 요청을 다시 보내 이어서 끝낼 수 있습니다. 이어 가기와 지우기는 `docs/pack-contract-layer.md` 의 "끊긴 팩 생성" 절에 있습니다. **어떤 경우에도 등록부 행을 지우지 않습니다.** 콘텐츠가 실제로 안착한 팩의 행을 지우면 `assert_registry_covers_graph` 가 다음 기동을 거부하기 때문입니다. `--apply` 없이는 계획만 출력합니다. `partial` 행은 자동으로 손대지 않고, 운영자가 `--promote <pack_id> --apply` 로 지목해야 승격하며 이때도 graph 앵커가 확인될 때만 승격합니다. 같은 실행에서 방금 강등한 행은 승격하지 않습니다. 승격한 팩은 내용이 빠졌을 수 있으므로 소유자가 `pack_ingest` 로 내용을 다시 보내야 합니다.

[^anchors]: `repair-registry` 의 형제 명령이되 대상이 반대입니다. 저쪽이 `creating`과 `partial` 행을 다루는 반면 이쪽은 이미 `ready` 인 팩에서 `dataset:{pack_id}` 앵커만 사라진 경우를 고칩니다(옛 마이그레이션 팩, 수동 삭제, 앵커가 애초에 없던 덤프). 등록부의 title과 description으로 앵커를 다시 만들며, fork 로 생긴 팩이면 그 출처 표식도 함께 되살립니다. 멱등이라 앵커가 이미 있으면 아무것도 하지 않고, **등록부 행의 상태는 어느 경우에도 바꾸지 않습니다.** `--apply` 없이는 계획만 출력하고, `--pack-id` 로 한 팩만 지목할 수 있습니다. **결과의 `blocked` 는 실패가 아닙니다.** 앵커 슬롯을 이 명령이 가져갈 수 없다는 종결 상태이고, 쓰기를 시도했다가 안 된 `failed` 와 다릅니다. dry-run 과 `--apply` 가 같은 판정을 내므로 계획에 `blocked` 로 나온 팩은 `--apply` 해도 그대로입니다. 이유는 `reason` 이 갈라 줍니다. `foreign` 은 그 슬롯을 다른 팩이 점유한 것이라 재시도해도 같고 팩 id 를 바꾸거나 점유자를 정리해야 합니다. `unverifiable` 은 스토어가 가용하다고 해 놓고 슬롯을 답하지 못한 것이라 스토어 상태 문제일 수 있고 재시도로 풀릴 수 있습니다. `--apply` 에서 `counts` 의 `failed` 가 하나라도 있거나, 그래프가 답하지 않아 확인하지 못한 팩(`probes` 의 `graph` 가 `unknown`)이 하나라도 있으면 JSON 을 모두 낸 뒤 종료 코드 `1` 로 끝납니다. 그 밖의 `skipped`(없는 팩, `ready` 가 아닌 팩)와 `blocked` 는 `0` 이므로 앵커가 다 있는지는 `counts` 로 확인합니다.

[^media]: easyocr/torch는 기본 pip extra에 포함되지 않습니다. 별도 설치 필요: `pip install -r requirements/localcrab-media.txt`.

### 라이브 백업 (서비스를 멈추지 않는 백업)

```bash
python -m opencrab.stores.backup --to <백업경로>             # 서비스 실행 중에 세트 생성
python -m opencrab.stores.backup --verify <백업경로>/backup.<세트 식별자>   # 쓰기 없이 검증
```

서비스 중지와 재기동이 필요 없다. 저장소 초기화 뒤 읽기는 `write.lock`을 기다리지 않는다. 질의는 사용자 데이터를 바꾸지 않지만 밀린 BM25 파생 색인을 `write.lock` 밖에서 갱신할 수 있다. 사용자 데이터 쓰기는 백업이 `write.lock`을 쥔 동안 기다린다. WAL 모드 파일은 그 구간에 고정만 하므로 짧고, WAL이 아닌 SQLite 파일과 디렉터리형 대상은 잠금 안에서 복사하므로 크기에 비례해 늘어난다. 이 명령을 부르는 스크립트가 이미 `write.lock`을 쥐고 있으면 그 스크립트가 풀 때까지 쓰기가 기다린다. 다른 저장소나 다른 장치의 작업이 도는 중에도 같은 명령을 쓴다. 파일 사이 정렬 보장의 범위(`write.lock`을 지키는 쓰기 주체에 한함), `--verify`의 한계, 복원 절차(복원은 서비스를 멈추고 한다), 부하 제한 예시는 [docs/live-backup.md](./docs/live-backup.md)에 있다. `SINGLE_SQLITE_FILE`을 쓰는 단일 root는 같은 명령이 `single.db`와 `billing.db`만 담은 세트를 만들고, 서비스가 도는 중에 만든 단일 root 세트는 `single.db`와 `billing.db`를 같은 커밋 시점의 상태로 담는다. 백업이 `billing.db.lock`을 쥐는 동안 질의의 이벤트 기록은 기다릴 수 있다(범위와 한계는 `docs/live-backup.md`). 복원은 `python -m opencrab.stores.single_restore <세트>`(기본 dry-run, `--apply`로 적용)다. `LOCAL_DATA_DIR`이 새 폴더이면 같은 명령이 그 폴더에 root를 만든다.

---

## MCP 툴

| 그룹 | 툴 | 설명 |
|------|----|------|
| **문법과 노드** | `ontology_manifest` | MetaOntology OS 전체 문법 반환. `space`나 `relation`을 주면 그 이름의 뜻과 방향, 표준 용어를 반환 |
| | `ontology_add_node` | 문법 검증 후 노드 추가. 같은 내용을 다시 보내면 성공이고, 저장된 노드의 속성은 바꾸지 않는다 |
| | `ontology_update_node` | [저장된 노드의 속성](docs/mcp-tool-catalog.md#노드의-속성-변경-1200)을 추가하거나 바꾸거나 지운다. REST는 `PATCH /api/nodes`다. 파일이 원본이면 다음 증분 적재가 파일의 값으로 되돌린다. |
| | `ontology_set_claim_status` | 저장된 주장(`Claim`)의 상태만 바꾼다. `promoted`에는 같은 팩의 근거가 있어야 한다([주장의 상태](docs/mcp-tool-catalog.md#주장의-상태-1090)) |
| | `ontology_add_edge` | 문법 검증 후 방향 엣지 추가. 적은 공간이 두 노드의 실제 공간과 다르면 저장하지 않음 |
| | `ontology_update_edge` | [저장된 엣지의 속성](docs/mcp-tool-catalog.md#엣지의-속성-변경-1179)을 추가하거나 바꾸거나 지운다. REST는 `PATCH /api/edges`다. |
| **조회** | `ontology_query` | 벡터+BM25+그래프 하이브리드 검색 (RRF 재랭킹, pack 필터). 결과 문자열 길이 상한과 응답 예산은 [ARCHITECTURE.md 11절](docs/ARCHITECTURE.md#11-질의-응답-크기-처리-511) |
| | `ontology_get_node` | node_id로 단일 노드 조회. 판본 개정본 id는 `version_ref`, 논리 대상 id는 `version_axis`를 더한다(#841). 같은 id의 원문이 있으면 그 글의 앞부분과 이어 읽을 위치자를 `source`로 준다(#1296) |
| | `ontology_list_nodes` | 노드 목록 (space, pack_id, pack_family 필터, 속성 조건 `where`, 정렬 `order_by`, `offset`). 판본 개정본 노드(`vrev:`)는 행과 `total`에서 빠진다(#841) |
| | `ontology_list_edges` | 엣지 목록 (pack_id, pack_family, node_id 필터, offset으로 이어 읽기). 끝점 하나라도 개정본인 엣지는 빠진다(#841). 상한에서 잘리면 `truncated`로 알린다 |
| | `ontology_get_source_range` | 정확한 소스 위치(locator)의 UTF-8 바이트 구간 읽기 |
| | `ontology_record_versions` | 판본과 사건을 묶음으로 기록하거나 철회한다. [입구와 적재기](docs/mcp-tool-catalog.md#ontology_record_versions와-판본-쓰기-입구-848-808-u2) |
| | `ontology_versions` | 판본 읽기: 시점 조회(`as_of`), 전체 이력(`history`), 시계열(`timeline`). "그 기간에 유효함"만 판정하고 법적 적용 가능성은 판정하지 않는다. 판본 표가 있는 단일 SQLite 저장소와 판본 표와 등록부가 같은 PostgreSQL DB에서 읽는다 ([도구 카탈로그](docs/mcp-tool-catalog.md#ontology_versions-840-809-r1), #840) |
| **분석** | `ontology_impact` | I1부터 I7까지 임팩트 분석. 저장하지 않는다. 영향받는 노드는 20개까지이고 더 있으면 알린다 |
| | `ontology_lever_simulate` | 레버 조정 시 하위 outcome 변화의 방향과 상대 크기. 저장하지 않는다 |
| **콘텐츠 팩** | `content_pack_list` | 적재된 팩 목록 (노드 수, 타이틀, 소유 여부, 만든 때와 마지막 주입, 변경 시각). `query`를 주면 팩의 id, 제목, 설명과 manifest의 낱말로 점수를 매겨 그 순서로 보인다 |
| | `pack_create` | 팩 신규 생성 + 노드, 엣지, 텍스트 인제스트. 내용 적재가 끝난 뒤에만 읽힌다. 도중에 끊기면 같은 요청으로 잇는다(PostgreSQL은 운영자가 지운 뒤 다시 만든다). 요청한 `pack_id`가 쓰이고 있거나 그 id의 내용이 어느 저장소에든 남아 있으면 임의 접미사를 붙인 id로 만든다. 저장소를 읽지 못해 이를 확인할 수 없으면 만들지 않는다 |
| | `pack_ingest` | 기존 팩에 노드, 엣지, 텍스트 추가. `create_if_missing=true`이면 없는 팩을 요청한 `pack_id` 그대로 비공개로 만들고 같은 호출에서 적재. 자기 ready 팩이 이미 있으면 그 팩에 적재하고, 내용 없이 부르면 `no content provided`. 다른 소유자의 팩(삭제 대기 포함), 미완성 팩(같은 요청으로 끊긴 자기 팩은 이어서 끝낸다. PostgreSQL 제외), 등록되지 않은 내용이 남은 id, 잘못된 id, 유효한 내용 없이 없는 팩을 요청한 호출에는 팩을 만들지 않고 아무것도 쓰지 않으며 플래그 없는 호출과 같은 오류(not-found, 다른 소유자의 공개 ready 팩은 `PACK_NOT_WRITABLE`)를 준다. 모양이 틀린 항목이 있으면 `node_errors`와 `edge_errors`가 더해진다 |
| | `pack_publish` | 팩 가시성 설정 (소유자 전용: private / public-read / public-fork) |
| | `pack_fork` | 공개-fork 팩의 노드, 엣지, 소스, 벡터를 재임베딩 없이 새 팩으로 복사. 단일 SQLite와 판본을 설치한 PostgreSQL(#882)의 판본 팩은 판본마다 현재 상태와 그 개정본, 원문, 벡터를 새 순번으로 복사하고 `copied.versions`로 센다. 과거 상태와 과거 개정본은 복사하지 않는다. 풀리지 않는 판본 참조는 쓰기 전에 `version_fork_unresolved_reference`로 거부한다 (#844) |
| | `pack_diagnose_residue` | 읽기 전용 진단: `content_pack_list`의 `node_count=0`이 데이터 유실 잔재인지 무해한 등록부 흔적인지 그래프, 문서, 벡터 5축을 세어 4분류로 판정 (#407) |
| **스키마 팩** | `schema_pack_list` | 사용 가능한 스키마 팩 목록 (설치 여부) |
| | `schema_pack_install` | 도메인 스키마 팩 설치. 그 팩의 노드 유형을 선언한 공간에 쓸 수 있게 된다 |
| | `schema_pack_uninstall` | 스키마 팩 제거. 그 유형의 노드가 저장돼 있으면 수를 알리고 멈춘다 |
| **하니스** | `harness_promotion_apply` | CrabHarness PromotionPackage 적용 (`dry_run` 지원) |
| **디스커버리** | `tool_search` | 도구 카탈로그 검색과 도구 하나의 전체 계약 조회. 도구 목록에는 짧은 설명만 있다 (#135, #531) |

> ReBAC/identity/promotion_promote/billing_get_usage 등 MCP 툴은 실사용 이력이 없어 죽은 코드로 삭제됐습니다(git history에 보존, 필요 시 복원). 그 뒤에 남아 있던 ReBAC, identity, 정규화, 승인, 워크플로 엔진도 지웠습니다(#1083). 읽을 수 있는 팩은 준비가 끝난(`ready`) 팩 가운데 자기 것과 공개된 것입니다. `opencrab/mcp/tools.py`는 더 이상 존재하지 않으며, 핸들러는 `opencrab/mcp/tools/`(graph.py/query.py/pack.py/schema.py/harness.py/catalog.py) 아래로 물리 분할됐습니다. 참고로 과금 자체(`opencrab.billing.hooks.BillingHooks`, `billing_events` 테이블)는 별개로 계속 살아 있고 `ontology_add_node`/`ontology_update_node`/`ontology_add_edge`/`ontology_update_edge`/`ontology_query`/`pack_create`/`pack_ingest`/`harness_promotion_apply`/`ontology_set_claim_status`에서 배선되어 있습니다. 삭제된 것은 `billing_get_usage` 같은 조회용 MCP 툴 노출뿐입니다.

> **사용자별 노출 (#150).** 위 표는 로컬 principal(stdio/CLI) 기준입니다. 원격(토큰 인증) principal은 `schema_pack_install` / `schema_pack_uninstall` / `harness_promotion_apply`(관리 등급, 호스트 파일시스템 또는 팩 경계 밖 쓰기) 3개가 `tools/list`에서 빠지고 `tools/call`로 직접 호출해도 거부됩니다. 등급은 `users.role` 컬럼이 아니라 `Principal.is_local`에서 유도합니다. 로컬 사용자는 어차피 그 파일들을 직접 편집할 수 있는 주체라 나눌 실익이 있는 경계가 로컬 대 원격이기 때문입니다. 원격 관리자가 둘 이상 필요해지면 그때 역할 컬럼을 도입합니다. 자세한 내용은 `opencrab/mcp/tools/_registry.py`의 `AccessTier`/`allowed_access_tiers`를 참고하세요.

---

## 임베딩 백엔드

**`openai`**(유일한 값): OpenAI 호환 임베딩 서버(LM Studio, Ollama 등)를 primary로, 로컬 GGUF를 fallback으로 쓰는 `ResilientEmbeddingFunction` 구조입니다. KURE-v1(한국어 특화, 1024d)이 기본 모델입니다. GGUF 폴백은 KURE-v1-Q8_0(약 635MB, 품질 우선)을 자동 다운로드하며, 외부 서버 없이도 완전 로컬로 동작할 수 있습니다(`pip install "opencrab[gguf]"`로 `llama-cpp-python` 설치 필요). 저사양 환경은 `LOCAL_GGUF_PATH`로 Q4_K_M(438MB) 등 다른 양자화를 지정할 수 있습니다. 폴백이 적재한 모델은 마지막 사용 뒤 일정 시간(`LOCAL_GGUF_IDLE_SECONDS`, 기본 120초)이 지나면 내려놓습니다(`Llama.close()` 뒤에 glibc에서는 `malloc_trim`으로 힙 반환을 시도합니다). 다음 폴백 호출이 모델을 다시 올립니다(설계: `docs/issue-508-gguf-fallback-release.md`). 폴백은 512토큰을 넘는 입력을 창으로 나눠 임베딩하고 벡터 하나로 합치므로 긴 문서는 길이에 비례해 오래 걸립니다(설계: `docs/issue-657-fallback-long-input.md`).

| 모델 | top-1 (5건) | MRR | 정답-무관 마진 | 건당 속도 |
|------|-------------|-----|----------------|-----------|
| KURE-v1 LM Studio (기본, 1024d) | **5/5** | **1.000** | **+0.447** | ~0.06s GPU |
| KURE-v1 로컬 GGUF (폴백, 1024d) | **5/5** | **1.000** | **+0.446** | ~1.07s CPU |

벡터 일치도(LM Studio와 로컬 GGUF): cosine 평균 0.999853. 폴백으로 전환해도 같은 컬렉션을 그대로 사용합니다.

> **참고**: `openai`는 *모델*이 아니라 *백엔드(전송 방식)* 입니다. OpenAI 호환 `/v1/embeddings`
> API면 무엇이든 쓸 수 있습니다. 실제 OpenAI 클라우드 모델(`text-embedding-3-small`/`-large`)도,
> 자체호스팅 서버(LM Studio, Ollama, vLLM, HF TEI)에 올린 모델도 가능. 모델은 `OPENAI_EMBED_MODEL`,
> 차원은 `EMBED_DIM`으로 맞춥니다. **한국어 검색에는 KURE-v1을 추천**합니다(번들 GGUF 폴백도 KURE라
> turnkey). 단 **한 컬렉션 = 한 모델** 원칙으로, 모델을 바꾸면 새 `EMBED_COLLECTION` + 전량 재색인이
> 필요합니다(서로 다른 모델 벡터를 한 컬렉션에 섞지 말 것).

**경량 대안 (CPU 부담 시)**: KURE-v1은 BGE-M3 기반(약 560M, 1024d)이라 CPU만으로는 무겁습니다.
CPU 자원이 부족하면 한국어 경량 임베딩 [`BM-K/KoSimCSE-roberta`](https://huggingface.co/BM-K/KoSimCSE-roberta)
(RoBERTa-base, 약 110M, 768d)를 추천합니다. KURE보다 가볍고 빠르지만 한국어 전용이며 검색 품질은
다소 낮을 수 있습니다. OpenAI 호환 서버(예: HF Text-Embeddings-Inference)에 KoSimCSE를 서빙하고
`OPENAI_EMBED_MODEL`, `EMBED_DIM=768`, 별도 `EMBED_COLLECTION`만 지정하면 코드 수정 없이 사용
가능합니다(전량 재색인 필요). 자동으로 내려받는 로컬 폴백은 KURE-v1이므로, `OPENAI_EMBED_MODEL`이 KURE-v1이 아니면
폴백이 꺼집니다(원격만 사용). 같은 모델의 GGUF 파일이 있으면 `LOCAL_GGUF_PATH`에 적어 켭니다.

### 설정

| 환경변수 | 기본값 | 설명 |
|----------|--------|------|
| `EMBEDDING_BACKEND` | `openai` | OpenAI 호환 서버(+GGUF 폴백). 다른 값은 없다 |
| `OPENAI_API_BASE` | `http://localhost:1234/v1` | OpenAI 호환 서버 주소. 콤마 구분으로 여러 URL 지정 시 순서대로 시도하는 체인(첫 서버 장애 시 다음 서버를 시도하고 모두 실패하면 GGUF로 폴백). 빈 값을 적으면 [로컬 모델만 쓴다](#로컬-모델만-쓰는-설치) |
| `OPENAI_EMBED_MODEL` | `text-embedding-kure-v1` | 서버에 로드된 모델 id |
| `OPENAI_API_KEY` | _(없음)_ | 임베딩 서버가 인증을 요구할 때의 Bearer 토큰 (아웃바운드 자격증명) |
| `EMBED_DIM` | `1024` | 임베딩 차원 (모델에 맞게 설정) |
| `LOCAL_GGUF_PATH` | _(자동 다운로드)_ | 로컬 폴백 GGUF 경로. `OPENAI_EMBED_MODEL`과 같은 모델이어야 한다. 비어 있으면 KURE-v1을 받고, 설정한 모델이 KURE-v1이 아니면 폴백을 쓰지 않는다 |
| `LOCAL_GGUF_IDLE_SECONDS` | `120`(로컬 모델만 쓰면 `1800`) | 로컬 모델을 마지막 사용 뒤 메모리에 두는 시간(초). `0`이면 내리지 않는다 |
| `EMBED_COLLECTION` | `opencrab_vectors_kure` | pgvector 벡터 표 이름. sqlite-vec은 `VECTOR_COLLECTION`을 쓴다 |
| `OPENAI_TIMEOUT` | `8.0` | 서버 응답 타임아웃(초). 연결은 이 값과 2초 가운데 작은 쪽까지만 기다린다 |

```bash
export EMBEDDING_BACKEND=openai
export OPENAI_API_BASE=http://<server-host>:1234/v1
export OPENAI_EMBED_MODEL=text-embedding-kure-v1
opencrab serve
```

### 로컬 모델만 쓰는 설치

임베딩 서버 없이 이 장치의 CPU로만 임베딩하려면 `OPENAI_API_BASE`를 빈 값으로 적는다. 적지 않은 것과 다르다. 적지 않으면 `http://localhost:1234/v1`에 먼저 묻는다.

```bash
pip install "opencrab[gguf]"
export OPENAI_API_BASE=
opencrab serve
```

- 원격에 묻지 않는다. 답에 폴백 경고가 붙지 않고, `GET /status`는 로컬 모델의 호출을 `primary_calls`와 `primary_failures`로 세며 `"primary_backend": "local"`을 더한다. `opencrab ingest`의 끝줄은 `local model`로 적는다.
- 서버와 `opencrab ingest`는 시작할 때 라이브러리와 모델 파일을 본다. 파일이 없으면 KURE-v1(약 635MB)을 받는다. MCP 클라이언트가 띄우는 stdio 서버는 받는 동안 시간 초과로 끊길 수 있으므로, 터미널에서 `opencrab serve`를 한 번 먼저 띄워 받아 둔다. 준비하지 못하면 할 일을 알리고 시작하지 않는다.
- `claim-status`와 판본 쓰기(`versions record`, `load`, `migrate`)도 로컬 모델을 확인한다. `packs import --apply`는 임베딩할 행이 있을 때만 확인한다. 볼트 가져오기, 예제 적재, 원문 벡터 복구 스크립트도 쓰기 전에 확인한다.
- `opencrab query`는 로컬 모델을 쓸 수 없어도 경고를 내고 낱말로 검색한 결과를 보여 준다.
- 다른 모델은 `OPENAI_EMBED_MODEL`에 이름을, `LOCAL_GGUF_PATH`에 파일을, `EMBED_DIM`에 차원을 적는다.
- 모델은 마지막 사용 뒤 1800초 동안 메모리에 둔다. 메모리가 모자라면 `LOCAL_GGUF_IDLE_SECONDS`를 줄이고, 첫 질문의 지연을 없애려면 `0`을 적는다.
- **원격으로 적재한 폴더에서 비우지 않는다.** 저장된 벡터와 질문의 벡터를 다른 실행기가 만들게 되는데 이 설정에서는 그 경고가 없다. 같은 KURE-v1이면 짧은 글의 차이는 작지만, 512토큰을 넘는 글은 로컬 모델이 창으로 나눠 합치므로 더 크다. 새 폴더에 다시 적재하는 편이 낫다.
- `packs repair-rows`의 벡터 다시 만들기(`--rebuild-vectors`)는 원격이 있어야 한다. 나머지 수리는 된다.

**재정렬 서버(선택)**: 교차 인코더 서버(TEI, vLLM, Infinity, llama.cpp)가 있으면 `RERANK_API_BASE`에 적는다. 질의가 앞의 결과 20개를 그 점수로 다시 매긴다. 비우면 쓰지 않는다. 질문과 검색된 글이 그 서버로 나간다. 띄우는 예와 나머지 설정(`RERANK_MODEL`, `RERANK_API_KEY`, `RERANK_TIMEOUT`, `RERANK_MIN_RELEVANCE`)은 [재정렬 서버](docs/issue-663-rerank.md)에 있다.

**다중 원격 엔드포인트(장애 대비)**: `OPENAI_API_BASE`에 콤마로 여러 URL을 나열하면
순서대로 시도된다. 첫 서버가 죽어도 GGUF(CPU) 폴백으로 내려가기 전에 다음 서버를
우선 시도한다. 질의의 질문은 첫 서버가 0.3초 안에 답하지 않으면(쉬는 동안 내려놓은 모델을 다시 올리는 때)
다음 서버에도 물어 먼저 온 답을 쓴다. 남은 요청이 모두 장애 후 첫 확인이면 폴백을 앞당긴다.
확인 중에 다시 물으면 새 질문의 원격 답을 기다린다. 첫 연결은 질문마다 2초의 예산을 나눠 쓴다. 쓰기와 적재는 차례로만 묻는다. 어느 글의 벡터만 `null`, 영벡터처럼 쓸 수 없으면 그 글만 다음 서버와 로컬 모델에 다시 묻는다. 각 엔드포인트는 독립적으로 헬스 TTL을 추적하므로, 죽어 있는 서버
하나가 매 요청마다 지연을 만들지 않는다. 모든 엔드포인트가 동일 모델(KURE-v1)을
서빙한다고 가정한다(컬렉션 재사용 보장).

```bash
export OPENAI_API_BASE="http://embed-host-1:1234/v1,http://embed-host-2:1234/v1"
```

**폴백 사용 확인**: 폴백이 임베딩한 질의 문장으로 찾은 결과에는 경고가 붙는다. 적재와 쓰기에는 그런 표시가 없으므로 얼마나 자주 폴백을 썼는지는 집계로 본다. HTTP로 실행한 서버(`opencrab serve --transport http`와 REST 앱)는 `GET /status`로 그 프로세스의 임베딩 호출 수를 보인다. 인증과 Origin 규칙은 `/mcp`와 같다.

```bash
curl -s -H "Authorization: Bearer <token>" http://<host>:<port>/status
```

| 값 | 뜻 |
|---|---|
| `primary_calls`, `primary_failures` | 원격이 처리한 호출과 실패한 호출. 건너뛴 원격은 세지 않는다. 원격이 없는 설정이면 로컬 모델의 호출이다 |
| `fallback_calls`, `fallback_failures` | 로컬 폴백이 처리한 호출과 실패한 호출 |
| `last_primary_at`, `last_primary_failure_at`, `last_fallback_at` | 마지막으로 처리하거나 실패한 시각(UTC). 없으면 `null` |
| `fallback_since` | 원격이 마지막으로 처리한 뒤 폴백이 처음 처리한 시각. 원격이 다시 처리하면 `null`이다. 원격 장애가 시작한 시각이 아니다 |
| `counting_since` | 세기 시작한 시각. 서버를 다시 시작하면 모든 수가 0이 된다 |
| `primary_backend` | 원격이 없는 설정에만 있고 값은 `local`이다 |

값은 모두 `embedding` 아래에 있다. 호출 하나는 배치 하나를 엔드포인트에 맡긴 것이며 문장 수나 HTTP 요청 수가 아니다. 서버 프로세스마다 따로 세므로 각각 물어본다. `opencrab ingest`는 끝에 그 실행의 수를 한 줄로 낸다. stdio 서버, 다른 CLI 명령과 스크립트는 이 집계를 보이지 않는다.

## 벡터 스토어 백엔드 (`VECTOR_BACKEND`)

벡터를 어디에 저장하고 검색할지 고릅니다. 명시하지 않으면 저장소 모드를 따릅니다.

- `STORAGE_MODE=sqlite`이면 **`sqlite-vec`**을 씁니다.
- `STORAGE_MODE=pg`이면 **`pgvector`**를 씁니다(4스토어 PG 통합의 벡터 축).
- `VECTOR_BACKEND`를 명시하면 항상 그 값이 우선합니다.

모드와 옵션의 조합 전체 매트릭스와 백엔드별 장단점 상세는 [벡터 스토어 백엔드 매트릭스](./docs/vector-backends.md) 참고.

**`sqlite-vec` (`STORAGE_MODE=sqlite` 기본)**: sqlite-vec(vec0). 벡터를 graph/doc/sql 과 **같은 SQLite WAL 규율**로
저장합니다. 앱이 직접 임베딩한 뒤 `vec0` 테이블에 INSERT합니다. 벡터는 단일 파일에서 `single.db`에, 다섯 파일 배치에서 `vectors.db`에 있습니다.
설계와 트레이드오프: `docs/vector-backends.md` sqlite-vec 절.

> 특성: pack-scoped 검색은 매우 빠르나(수 ms), 전역(pack 미지정) 검색은 기본 브루트포스라 대규모에서 느립니다.
> 전역 고속화는 `VECTOR_ANN=binary`(binary 2단계 양자화, 기본 off) 옵트인으로 제공합니다.
> 상세, 마이그레이션, 롤백은 [벡터 백엔드 매트릭스 4.1절](./docs/vector-backends.md) 참고. 기본 경로는 정확 검색(exact)입니다.

**`pgvector`** (`STORAGE_MODE=pg`에서 자동 선택): PostgreSQL 확장. HNSW 인덱스
(`m=16, ef_construction=64`, 쿼리 시 `hnsw.ef_search=PG_EF_SEARCH` 기본 500)로
전역 검색도 약 18만 벡터 전량 실측 p95 24.61ms(sqlite-vec의 binary 2단계 같은 별도 가속이 불필요).
`pip install ".[pg]"`가 필요합니다. 벡터만 PostgreSQL에 두는 구성은 2.x까지만 지원합니다.
[벡터 백엔드 조합](./docs/vector-backends.md#3-조합-매트릭스)을 참고하세요.

| 환경변수 | 기본값 | 설명 |
|----------|--------|------|
| `VECTOR_BACKEND` | _(미설정 = 저장소 모드를 따름)_ | `sqlite-vec` \| `pgvector` |
| `VECTOR_DB_FILE` | `vectors.db` | 다섯 파일 배치의 sqlite-vec 벡터 DB 파일명(`LOCAL_DATA_DIR` 하위). 단일 파일은 쓰지 않는다 |
| `VECTOR_COLLECTION` | `vectors_kure` | sqlite-vec vec0 테이블명. DB에 있는 vec0 표와 이름이 다르거나, 벡터가 든 표의 차원이 `EMBED_DIM`과 다르면 벡터 저장소 생성을 거부한다(`docs/vector-backends.md`) |
| `VECTOR_ANN` | _(미설정 = off)_ | `binary` = 전역 검색, 큰 팩 범위(팩 32개 초과) 검색, 행이 많은 팩 검색의 양자화 가속(sqlite-vec 전용) |
| `VECTOR_ANN_COARSE_K` | `512` | binary 2단계 coarse 후보 수(recall 튜닝). 큰 팩 범위 검색은 범위 안에서 조건에 맞는 행 `max(이 값, 4096)`개를 후보 예산으로 쓴다 |
| `PG_EF_SEARCH` | `500` | pgvector HNSW 쿼리 세션 파라미터(recall/속도 트레이드오프, pgvector 전용) |

Chroma 컬렉션을 쓰던 배포는 올리기 전에 옛 버전의 도구로 벡터를 옮긴다. 절차는 [마이그레이션 6절](./docs/migrations.md#6-chroma에서-sqlite-vec로)에 있다.

> **무중단 적재(sqlite-vec)**: **적재 시 게이트웨이/서비스를 중단할 필요가 없다.** 벡터를 포함한 4스토어가 모두 SQLite WAL이라 로더/reingest 쓰기와 serve 읽기가 동시 진행되고, 라이터는 `write.lock`/SQLite `busy_timeout(5s)`로 직렬화된다.

```bash
# STORAGE_MODE=pg (4스토어(graph/doc/sql/vector) 전부 PostgreSQL 한 서버로 통합)
pip install ".[pg]"
export STORAGE_MODE=pg
export POSTGRES_URL=postgresql://opencrab:opencrab@localhost:5432/opencrab
opencrab serve
```

기존 로컬 SQLite를 PG로 옮기는 절차는 [마이그레이션 7절](./docs/migrations.md#7-sqlite에서-postgresql로)에 있다. 문서, SQL, 벡터는 1:1 복사(재임베딩 없음)이고 그래프는 이 스크립트로 옮기지 못한다.

---

## 마이그레이션

패키지 버전, 저장소 배치, 이관 절차는 [docs/migrations.md](./docs/migrations.md)에 버전별로 모았다. 이 문서는 같은 틀(사전 조건, 정지 범위, 명령, 검증, 롤백)로 다음을 다룬다.

| 절차 | 문서 |
|------|------|
| 0.1.0에서 1.0.0으로 올리기 | [4절](./docs/migrations.md#4-010에서-100으로-올리기) |
| 다섯 파일에서 단일 파일로 | 같은 폴더에서 명령 하나로 바꾸면 [25절](./docs/migrations.md#25-있는-폴더를-그-자리에서-단일-파일로). 새 폴더에 게시하고 승인하면 [5절](./docs/migrations.md#5-다섯-파일에서-단일-파일로), 실행표는 [docs/issue-671-single-db-conversion.md 8.9절](./docs/issue-671-single-db-conversion.md#89-일반화-실행표) |
| Chroma에서 sqlite-vec로 | [6절](./docs/migrations.md#6-chroma에서-sqlite-vec로) |
| SQLite에서 PostgreSQL로 | [7절](./docs/migrations.md#7-sqlite에서-postgresql로) |
| 지운 저장소 모드(`docker`, `kuzu`)에서 SQLite로 | [8절](./docs/migrations.md#8-지운-백엔드에서-sqlite로) |
| 1.4.0에서 2.0.0으로 올리기 | [14절](./docs/migrations.md#14-140에서-200으로-올리기) |
| 판본 쓰기 켜기(단일 SQLite, 판본 이관 포함) | [11절](./docs/migrations.md#11-판본-쓰기-켜기) |
| 이미 있는 SQLite 파일의 벡터 검색을 빠르게(하면 좋은 절차) | [28절](./docs/migrations.md#28-벡터-파일의-쪽-지도) |
| PostgreSQL 판본 설치와 복원 | [12절](./docs/migrations.md#12-postgresql-판본-설치와-복원), 백업은 [docs/live-backup.md](./docs/live-backup.md#postgresql-판본-저장소) |

5절의 단일 파일 전환에 쓰는 보조 도구는 `scripts/`에 있다.

| 도구 | 용도 |
|------|------|
| `scripts/merge_sqlite_stores.py` | 다섯 파일을 단일 root로 병합해 게시하고(`--publication-root`), `authorize` 하위 명령으로 쓰기 개방을 승인한다 |
| `scripts/unpack_backup_set.py` | 백업 세트에서 DB 다섯만 sha256 대조해 새 디렉터리로 푼다 |
| `scripts/make_publication_evidence.py` | 병합 원본 세트의 게시 증거 파일을 만든다 |
| `scripts/check_read_endpoints.py` | 이관 뒤 MCP 또는 REST 인스턴스에 읽기 질의를 보내 팩 목록을 기대 집합과 대조한다(팩 데이터는 바꾸지 않고 `ontology_query`와 `POST /api/query`는 billing 행과 질의 이벤트를 쓴다) |

---

## 기타 환경변수

| 환경변수 | 기본값 | 설명 |
|----------|--------|------|
| `SINGLE_SQLITE_FILE` | _(비어 있음 = 데이터 폴더의 배치를 따름)_ | 단일 root 안 `single.db`의 절대 경로. 비워 두면 `LOCAL_DATA_DIR`이 단일 root인지 스스로 본다. 단일 root는 `STORAGE_MODE=sqlite`, sqlite-vec, `LOCAL_DATA_DIR`=root가 전제다. [마이그레이션](#마이그레이션) |
| `LOCAL_DATA_DIR` | `~/.local/share/localcrab` | 데이터 디렉터리. PostgreSQL 모드에서도 쓰기 잠금과 삭제 저널을 둔다. 한 PostgreSQL의 팩에 쓰는 프로세스는 모두 같은 디렉터리를 써야 하고, 다르면 쓰기를 거부한다(#947) |
| `STORAGE_MODE` | `sqlite` | `sqlite` \| `pg`(PostgreSQL). 옛 이름 `local`도 받아 `sqlite`로 바꾸고 경고를 한 번 남긴다 |
| `COMPOSE_STORAGE_MODE` | _(없음)_ | `docker compose`의 REST 앱이 쓰는 `STORAGE_MODE`. 새 배포는 `.env`에 `pg`를 적는다. 정하지 않으면 REST 앱이 시작을 거부한다 |
| `POSTGRES_URL` | `postgresql://opencrab:opencrab@localhost:5432/opencrab` | PostgreSQL 접속 문자열(`STORAGE_MODE=pg`) |
| `LOCALCRAB_ENV_FILE` | `~/.openclaw/localcrab-kure.env` | 표준 환경 파일 경로. 현재 디렉터리 `.env`가 이 파일을 덮는다 |
| `WRITE_LOCK_TIMEOUT` | `120.0` | 이름 있는 파일 잠금(`write.lock` 포함)을 얻으려고 기다리는 상한(초). 호출자가 대기 시간을 정하지 않을 때의 기본값이다. HTTP MCP 서버의 쓰기는 서버의 줄에서 기다린 시간도 여기서 뺀다 |
| `RERANK_API_BASE` | _(없음 = 끔)_ | 질의의 앞 결과를 다시 매길 교차 인코더 서버. 나머지 `RERANK_*`와 함께 [재정렬 서버](docs/issue-663-rerank.md)에 설명한다 |
| `QUERY_REFERENCE_WARNING` | `1` | 질문에 적힌 조문이나 별표의 번호, 또는 품번이 결과에 없으면 `warnings`로 알린다. `0`이면 끈다([설명](docs/issue-663-rerank.md)) |
| `LOG_LEVEL` | `INFO` | `opencrab serve --transport http`, REST 앱과 표준 오류에 쓰는 [CLI 실행 기록](./docs/observability-rules.md#cli-실행-기록을-읽는-법)의 로그 수준 |
| `MCP_HTTP_HOST` | `127.0.0.1` | `serve --transport http`의 기본 바인드 주소(`--host`가 덮는다) |
| `MCP_HTTP_PORT` | `8765` | `serve --transport http`의 기본 포트(`--port`가 덮는다) |
| `MCP_HTTP_SHUTDOWN_TIMEOUT` | `70.0` | `serve --transport http`와 `python -m apps.api.main`이 정지 신호 뒤 실행 중인 요청을 기다리는 상한(초). uvicorn CLI로 띄우면 `--timeout-graceful-shutdown`을 직접 준다. 그 뒤의 정리(최대 10초)와 더한 값을 서비스 관리자의 정지 시한보다 작게 둔다. [종료 순서](docs/issue-932-http-shutdown.md) |
| `OPENCRAB_WARM_START` | `1` | `serve --transport http`가 시작한 뒤 뒤에서 도구 저장소를 열고 검색 캐시를 만든다. 재시작 뒤 첫 질의가 이 일을 기다리지 않게 한다. 그 뒤에도 다른 프로세스가 원문을 많이 바꾸면 원문 검색의 캐시를 뒤에서 다시 만든다. `0`이면 첫 도구 호출이 열고 질의가 만든다. stdio 서버, CLI, REST 앱은 하지 않는다([issue-959](./docs/issue-959-warm-start.md)) |
| `MCP_SERVER_NAME` | `opencrab` | MCP `serverInfo`에 보이는 서버 이름 |
| `MCP_SERVER_VERSION` | `2.0.0` | MCP `serverInfo`에 보이는 서버 버전 |
| `MCP_PROTOCOL_VERSIONS` | _(비어 있음 = 내장 버전 전부)_ | `/mcp`(stdio 서버도 같다)가 받을 프로토콜 버전을 내장 집합의 부분집합으로 제한한다(쉼표 구분). 모르는 버전은 기동을 거부한다. [docs/mcp-protocol-compat.md](docs/mcp-protocol-compat.md) |
| `MCP_ALLOWED_ORIGINS` | _(비어 있음 = loopback 출처만)_ | `/mcp`와 `/status` Origin 검사의 허용 목록(`http(s)://host[:port]`, 쉼표 구분). 형식이 틀리면 기동을 거부한다 |
| `OPENCRAB_CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` | REST 앱(`apps/api`)의 CORS 허용 출처(쉼표 구분). 빈 값으로 두면 교차 출처 접근을 모두 막는다(wildcard로 열리지 않는다) |
| `OPENCRAB_BOOTSTRAP_ON_EMPTY` | _(꺼짐)_ | `1`이면 stdio MCP 서버가 로컬 사용자가 없을 때 시작하면서 자동으로 만든다. `STORAGE_MODE=sqlite`와 명시한 `LOCAL_DATA_DIR`가 필요하다. 저장소 파일이 일부만 있는 폴더에는 만들지 않고 이유를 알린다. 비어 있거나 `0`은 꺼짐이고 그 밖의 값은 기동을 거부한다. 새 폴더에는 단일 파일과 사용자를 함께 만든다. 이미 있는 단일 파일에는 사용자를 더하지 않는다 |
| `OPENCRAB_TIER` | `free` | REST 앱의 등급(`free` \| `pro` \| `api`, 그 밖의 값은 `free`). `free`는 벡터와 소스 수에 상한을 둔다 |
| `NEXT_PUBLIC_API_URL` | `http://localhost:8001` | 웹 앱(`apps/web`)이 호출하는 REST 앱의 주소다. 웹 이미지의 빌드 인자이므로 바꾸면 이미지를 다시 만든다. |
| `PORT` | `8001` | `python -m apps.api.main`으로 띄운 REST 앱의 포트(`0.0.0.0`에 바인드한다. 루프백만 열려면 `uvicorn apps.api.main:app --host 127.0.0.1 --ws none`을 쓴다. `--ws none`이 없으면 DEBUG 로그에 WebSocket 요청의 `Authorization` 헤더가 남는다) |
| `JSONL_SHARD_LIMIT` | `41943040` (40 MiB) | Pack JSONL 샤드 하나의 바이트 상한 |
| `EMBED_WINDOW_CHARS` | `9000` | 임베딩할 글을 이 길이로 나누고 창별 벡터를 평균한다. 마지막 창이 1,500자 미만이면 앞 창에 합친다. |
| `OPENCRAB_BM25_DB_INDEX` | `1` | `0`이면 영속 노드 BM25 색인을 쓰지 않는다([issue-541](./docs/issue-541-db-bm25.md)) |
| `OPENCRAB_BM25_CACHE` | `1` | `0`이면 BM25 posting 캐시를 만들지 않는다. 스토어를 만들 때 한 번 읽는다([issue-667](./docs/issue-667-bm25-posting-cache.md)) |
| `OPENCRAB_BACKUP_LOCK_TIMEOUT` | `60` | 백업이 `write.lock`을 기다리는 상한(초). `--lock-timeout`이 우선한다. 유한한 0 이상의 숫자가 아니면 거부한다 |
| `PACK_OUT_ROOT` | _(없음)_ | 팩 빌드 라이브러리(`opencrab.pack.build.Pack`)의 출력 루트. `out_root` 인자가 우선하고, 둘 다 없으면 호스트가 `DEFAULT_OUT_ROOT`를 주입하지 않은 한 `ValueError`로 거부한다 |
| `PACK_LIB_STRICT` | _(꺼짐)_ | `Pack.validate`의 `strict`가 `None`일 때 쓴다. `1`이면 문법 위반, 끊어진 참조, 적재할 때 `node_type` 때문에 공간이 바뀌는 노드를 `ValueError`로 거부한다. 그 밖의 값에서는 이 셋에 경고만 낸다. 노드 최상위의 비구조 키는 항상 `ValueError`로 거부한다. |
| `ANTHROPIC_API_KEY` | _(없음)_ | `opencrab extract`의 `--api-key` 미지정 시 폴백(Claude 모델 호출용) |
| `OPENCRAB_BM25_NODE_LIMIT` | `50000` | BM25 인덱스가 doc 스토어에서 로드하는 노드 상한(인덱스 빌드 시간과 메모리 제한). 상세: [ARCHITECTURE.md 6절](./docs/ARCHITECTURE.md) |
| `OPENCRAB_BM25_DEBOUNCE` | `1.5` | BM25 백그라운드 재빌드 디바운스(초). 연속 ingest를 1회 재빌드로 합친다. 상세: [ARCHITECTURE.md](./docs/ARCHITECTURE.md) |
| `OPENCRAB_BM25_MAX_NODE_CHARS` | `65536` | BM25가 노드마다 토큰화하는 평문(`_node_text`)의 앞 글자 수. 노드는 색인에서 빠지지 않고 뒷부분 단어만 BM25로 찾지 못한다(0 이하이면 자르지 않는다). 상세: [issue-506-bm25-memory.md](./docs/issue-506-bm25-memory.md) |
| `OPENCRAB_BM25_CHAR_BUDGET` | `200_000_000` | BM25 창을 최신 노드부터 채울 때, 담은 노드의 `properties` 저장 길이 합이 이 값 이상이 되면 멈춘다(0 이하이면 끈다). 상세: [issue-506-bm25-memory.md](./docs/issue-506-bm25-memory.md) |

노드 BM25와 임베딩은 지정 속성 밖의 문자열을 값마다 65,536자까지 쓴다.
앞 1,200자는 제자리에 두고 나머지는 글 끝에 짧은 순으로 붙인다. 노드 상한을 넘으면 나머지부터 BM25 색인에서 빠진다.
목록은 50개, 객체는 80개, 깊이는 2까지 읽는다. 파일로 적재한 중첩 객체는 JSON 글 하나라 문자열 상한을 따른다.
옛 색인은 [33절](./docs/migrations.md#33-긴-속성이-잘린-노드)을 따른다.

---

## MetaOntology OS

### 9 Spaces

| Space | 역할 |
|-------|------|
| `subject` | 주체(identity, agency, 역할, 권한을 가진 행위자) |
| `resource` | 자원(문서, 데이터셋, 도구, API, 파일, 프로젝트) |
| `evidence` | 증거(원시 관측, 로그, 텍스트 단위, OCR 출력, 실증 기록) |
| `concept` | 개념(엔티티, 주제, 클래스, 도메인 추상) |
| `claim` | 주장(증거에 근거한 파생 단언) |
| `community` | 커뮤니티(연관 개념 또는 행위자의 클러스터와 요약) |
| `outcome` | 결과(KPI, 리스크, 임팩트, 측정 가능한 결과) |
| `lever` | 레버(outcome과 concept에 영향을 주는 조정 가능한 제어값) |
| `policy` | 정책(접근, 민감도, 승인, 거버넌스 규칙) |

규칙과 제어값은 `claim`에서 `lever`로 가는 `parameterized_by`, `policy`에서 `lever`로 가는 `constrains`로 연결합니다. `parameterized_by`는 규칙이 Lever의 값을 판정이나 행동에 쓴다는 뜻입니다. `constrains`는 정책이 Lever의 허용 범위를 정한다는 뜻입니다. `evidence`에서 `policy`로 가는 `contradicts`는 정책을 반박하는 근거를 연결합니다.

팩 적재는 `lever`에서 `outcome`으로 가는 `stabilizes`와 `policy`에서 `lever`로 가는 `constrains`를 같은 관계로 보존합니다. 다른 공간쌍의 기존 정규화는 유지합니다. 기존 적재 데이터는 자동으로 바뀌지 않습니다.

### 이름의 뜻과 표준 용어

같은 관계 이름도 공간쌍마다 뜻이 다릅니다. 비슷한 관계 가운데 고를 때는 뜻을 먼저 조회합니다. 조회 방법은 MCP의 `ontology_manifest(space=..., relation=...)`, REST의 `GET /api/manifest?space=...&relation=...`, 아래 명령이고 세 답은 같습니다.

```bash
opencrab manifest --relation supports
opencrab manifest --space evidence --json-output
```

- 관계는 `from_space`에서 `to_space`로 잇습니다. 뜻의 문장은 두 끝을 공간 이름으로 부르며, `evidenced_by`와 `measured_by`처럼 주어가 도착 노드인 것도 있습니다. `note`에는 헷갈리기 쉬운 다른 관계가 있습니다.
- `standard`는 SKOS, PROV-O 등의 대응 용어이고 `prefixes`에 IRI가 있습니다. 뜻이 맞는 용어가 없으면 이 키가 없습니다. 노드 유형에 용어가 있으면 공간의 용어 대신 씁니다. 용어는 저장된 노드와 엣지에 적지 않습니다.
- `subclass_of`의 `standard`는 양 끝의 유형을 조건으로 단 목록입니다. 양 끝이 `Class`이면 `rdfs:subClassOf`이고 전이적입니다. 양 끝이 `Concept`이나 `Topic`이면 `skos:broader`입니다. 그 밖에는 대응이 없습니다.
- 없는 이름을 주면 오류 `unknown_grammar_name`과 쓸 수 있는 이름의 목록을 받습니다.

관찰이 자료나 행위자를 가리키면 `evidence`에서 `resource`로 `cites`, `evidence`에서 `subject`로 `mentions`를 씁니다. 링크인지 첨부인지는 `cites` 엣지의 속성 `kind`에 `link`나 `attachment`로 적고, 둘 다이면 목록으로 적습니다. 관찰이 자료의 일부이면 `resource`에서 `evidence`로 `contains`입니다. 팩 파일의 `TextUnit` 노드는 적재할 때 `concept`의 `Topic`이 되므로 이 두 관계를 쓸 수 없습니다. 팩 파일에서는 `Evidence`나 `LogEntry`를 씁니다. 팩 파일의 라벨 `LINKS_TO`와 `HAS_ATTACHMENT`는 적재할 때 `cites`가 되고 `kind`가 채워집니다. 팩이 `kind`를 적었으면 그 값을 둡니다. 링크이면서 첨부인 자료는 팩 파일에 `CITES` 한 행으로 적고 `kind`에 `["attachment", "link"]`를 적습니다. 두 라벨을 두 행으로 적으면 첫 행만 저장되고 둘째 행은 신원 충돌로 적재 요약에 나옵니다. 팩 빌더(`opencrab.pack.build`)는 둘째 호출을 알리지 않고 뺍니다.

### 문법 확장

노드 타입과 엣지 관계는 `opencrab/grammar/manifest.py`의 `SPACES`와 `META_EDGES`에 더합니다. 뜻은 `opencrab/grammar/meanings.py`에 함께 적습니다. 새 공간쌍이면 `opencrab/pack/schema.py`의 `FIX`에 대표 관계도 적습니다. 관계는 `opencrab/ontology/query.py`의 점수표(`_EDGE_WEIGHTS`)나 `tests/test_issue1221_edge_weights.py`의 기본 점수 목록 가운데 하나에도 적습니다. 빠뜨리면 시험이 실패합니다. 추출기가 모델에 주는 글은 이 표들과 설치한 스키마 팩의 유형에서 만들어집니다.

---

## SQLite 모드 요구사항과 제약

> **SQLite 버전 요구사항**: `STORAGE_MODE=sqlite`는 **SQLite 3.24.0 이상**이면서 **JSON 함수가 활성화된 빌드**가 필요합니다.
> 하한 3.24.0 은 공유 upsert 경로(`INSERT ... ON CONFLICT (...) DO UPDATE SET`)에서 온다. 이것은 코어 문법이라 버전만으로 보장된다.
> `json_extract()` 는 JSON1 과 함께 3.9.0 에 도입됐지만 버전만으로는 가용성이 보장되지 않는다. 3.37.2 까지는 빌드 옵션(`SQLITE_ENABLE_JSON1`)이었고 3.38.0 부터 기본 포함이지만 여전히 `SQLITE_OMIT_JSON` 으로 제외할 수 있다. 그래서 버전이 아니라 함수 자체를 확인한다.
>
> ```bash
> python3 -c "import sqlite3; print(sqlite3.sqlite_version)"
> python3 -c 'import sqlite3; print(sqlite3.connect(":memory:").execute("SELECT json_extract(?, ?)", ("{\"pack_id\": \"p1\"}", "$.pack_id")).fetchone()[0])'   # p1 이 출력되면 JSON 함수가 있다
> ```

---

## 팩 내보내기와 불러오기 (선택 기능)

로컬 사용자가 읽을 수 있는 팩 하나를 [OpenCrab Pack v1 ZIP](./docs/opencrab-pack-v1.md)으로 저장합니다.

```bash
opencrab packs export garden -o garden.zip
opencrab packs import garden.zip --apply
```

`left_out`은 담지 못한 행을 사유별로 셉니다.
`notes`는 담은 행에서 확인할 사항을 항목별로 셉니다.

받는 쪽에서 먼저 `--apply`를 빼고 실행하면 저장하거나 임베딩하지 않고 확인만 합니다.
공간이 없는 노드 등 문법에 맞지 않는 행은 유형과 사유별로 셉니다.
이름이 겹치면 `--pack-id pond`를, 콘텐츠 id가 겹치면 `--new-ids`를 붙입니다.
두 옵션을 함께 쓸 수 있습니다. 기존 팩에는 쓰지 않습니다.
불러온 팩은 로컬 사용자의 비공개 팩입니다. 사용자는 옮기지 않습니다.
벡터는 새로 만듭니다. 판본, 공개 범위와 다른 팩을 잇는 엣지는 옮기지 않습니다.
소유자 id가 같아도 점수가 비슷한 검색 결과의 순서가 바뀔 수 있습니다.
불러올 때 노드에 소유자 키를 넣고 옛 별칭 `pack`을 빼서 검색에 쓰는 글이 조금 달라지기 때문입니다.
글이 같은 원문이 둘 이상이면 답에 나오는 원문이 원본과 다를 수 있습니다.

중단된 팩은 검색에 나오지 않습니다. 예약 뒤 SIGTERM을 받으면 `partial`로 남깁니다.
강제로 끝났거나 정리할 때 다른 작업이 잠금을 쥐고 있으면 `creating`으로 남습니다.
단일 파일에서는 작업이 끝났는지 확인한 뒤 `opencrab packs repair-registry --apply`로 `partial`로 바꿉니다.
이 명령은 마지막 쓰기에서 3,600초가 지난 예약만 고칩니다. 기다리거나 `--older-than`으로 초를 줄입니다.
`partial`이면 [팩 삭제 절차](./docs/pack-contract-layer.md)에 따라 `opencrab packs delete`로
백업하고 지운 뒤 다시 불러옵니다. 다섯 파일과 PostgreSQL에서는
`--pack-id pond --new-ids`로 새 이름을 씁니다. 노드 id가 243자보다 길면 `--new-ids`를 쓸 수 없습니다.
그때는 [남은 내용을 지운 뒤](./docs/pack-contract-layer.md) `--pack-id pond`로 다시 넣습니다.

판본이 있는 팩은 내보낼 수 없습니다. 기존 파일은 덮어쓰지 않습니다.
`legacy_graph_layout`이면 먼저 [이관 문서](./docs/migrations.md) 2절대로 옛 그래프를 옮기세요. 단일 파일은 5절을 따르세요.
원문과 속성에 경로나 민감한 내용이 남을 수 있으니 공유 전에 확인하세요.

`opencrab/pack/`(팩 빌드, 검증, 적재, 내보내기 공용 라이브러리) 모듈 지도와 설계 원칙은 [팩 계약 계층](./docs/pack-contract-layer.md) 참고.

### CrabHarness

[`crabharness/`](./crabharness/)는 대규모 수집과 파싱 작업을 위한 미션 기반 증거 수집 제어판입니다. 크롤 대상, 범위, 성공 기준을 미션으로 동결하고, 증거 번들을 검증한 뒤 PromotionPackage를 생성합니다. 상세는 [CrabHarness README](./crabharness/README.md) 참고.

`harness_promotion_apply`를 사용하려면 OpenCrab과 같은 가상환경에서 저장소 루트의 `pip install -e crabharness/`를 실행해 CrabHarness를 별도로 설치합니다. 오프라인 환경에서는 설치 전에 CrabHarness의 의존성과 빌드 도구가 준비됐는지 확인합니다.

### Agent Plugin 패키징 (선택 기능)

LocalCrab을 Agent Plugins 1.0.0 표준 패키지로 빌드해 OpenClaw 같은 클라이언트가 discovery와 설정만으로 stdio MCP 서버를 찾게 할 수 있습니다. 빌드: `python scripts/build_agent_plugin.py`. 상세: [docs/agent-plugin-packaging.md](./docs/agent-plugin-packaging.md).

---

## 개발

```bash
make dev-install   # 의존성 설치 (개발 모드)
make seed          # 샘플 온톨로지 시드 데이터 로드 (일부만 저장되면 실패로 끝남)
make test          # 전체 테스트 실행
make status        # 스토어 연결 상태 확인
make manifest      # MetaOntology 문법 출력
make lint          # ruff 코드 검사
make format        # black + isort 포매팅
make coverage      # 커버리지 리포트
```

게이트를 실제로 재현하려면 위 `make` 축약이 아니라
[`docs/gate-recipes.md`](docs/gate-recipes.md)의 원시 명령을 쓴다. 설치 확인,
import 경로 확인, 린트 범위 차이, 필수 환경변수, 회귀 대사 판정 절차가 전부
그 문서에 있다.

### PG 파리티 테스트

`STORAGE_MODE=pg` (PGGraphStore/PgDocStore) 골든 파리티 테스트는 `OPENCRAB_PG_TEST_URL`
로 접속하는 전용 PostgreSQL 인스턴스가 필요하며, 미설정 시 자동으로
skip됩니다. 상세 설정과 tripwire 동작은
[`docs/gate-recipes.md`](docs/gate-recipes.md) 4번, 6번 절을 참고하세요.

---

## 프로젝트 구조

```text
opencrab/
  grammar/        MetaOntology 문법, 검증기
  schemas/        YAML 타입 스키마, 스키마 팩
  ontology/       빌더, 쿼리, 영향 분석
  execution/      과금, 인증, 팩 등록이 함께 쓰는 SQL 도우미
  stores/         SQLite와 PostgreSQL(pgvector) 스토어 + 임베딩 EF, 백업과 복원
  mcp/            MCP 서버 및 툴 레지스트리
  pack/           팩 빌드, 검증, 적재, 내보내기 공용 라이브러리
  billing/        과금 훅과 billing_events
  common/         공용 헬퍼(그래프 식별 등)
  media/          OCR, 이미지 컨텍스트
  observability/  검색 추적, 도구 호출의 시간 기록
  services/       팩 선택, 결과 크기 상한, 정규 id
apps/             REST 앱(`apps/api`)과 웹(`apps/web`)
scripts/          운영, 이관, 진단 스크립트(마이그레이션 도구 포함)
packaging/        Agent Plugin 패키징
requirements/     선택 기능 의존성(`localcrab-media.txt`)
server/           배포 진입점 어댑터(`server.api:app`이 `apps.api.main`의 `app`을 노출)
tests/            시험
crabharness/
  crabharness/    미션 플래너, 런타임, 검증, 프로모션 패키지 빌더
  codex_workers/  크롤러, 수집기 플러그인 워커
  configs/        정책과 소스 예제 설정(`policy.example.yaml`, `sources.example.yaml`)
  docs/           계획 문서(`plans/`)
  missions/       예제 미션
  schemas/        미션, 증거 번들, 위임 작업, 프로모션 패키지, 검증 보고서의 JSON 스키마
  worker_runtime/ 워커가 쓰는 Node 런타임(`package.json`, Playwright)
docs/             아키텍처, 팩 형식, 관계 문서, 마이그레이션
```

---

## 라이선스

MIT. [AlexAI-MCP/OpenCrab](https://github.com/AlexAI-MCP/OpenCrab) 기반 fork.
