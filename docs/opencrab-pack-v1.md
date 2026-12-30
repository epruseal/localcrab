# OpenCrab Pack v1 ZIP Format

OpenCrab Pack v1 is the delivery contract between LocalCrab and OpenCrab SaaS.

The ZIP must be useful in two places:

- Local reproducibility: a developer can inspect the evidence and replay the
  graph in Neo4j.
- Hosted ingestion: OpenCrab SaaS can read the normalized graph and evidence
  index without depending on private LocalCrab internals.

## 팩 id

첫 글자는 ASCII 영문자와 숫자, 완성형 한글 음절(U+AC00부터 U+D7A3까지) 가운데 하나다.
둘째 글자부터는 `.`, `_`, `-`도 쓴다. `..`은 쓸 수 없다.
`pack_create`, 새 이름을 준 `pack_fork`, `pack_ingest`의 `create_if_missing`, 조립과 불러오기가 이 규칙을 쓴다.
만들기, 복제와 `create_if_missing`은 239자까지, 조립과 불러오기는 256자까지 받는다.
`pack_create`에 id를 주지 않으면 제목의 한글 자모를 완성형으로 합쳐 id를 만든다. 제목은 받은 대로 저장한다.
예를 들어 조합형과 완성형으로 쓴 `여름 정원`은 모두 `여름-정원`을 먼저 시도한다. 제목에서 만든 id가 239자를 넘으면 자른다.

직접 준 id에 조합형(NFD) 한글이 있으면 거부한다. 완성형(NFC)으로 바꾼 이름은 다른 팩 id다.
규칙보다 먼저 만든 팩은 원래 id로 읽고, 내보내고, 지울 수 있다.
이름을 주지 않은 `pack_fork`는 그런 id에 `-fork`를 붙인다. 규칙에 맞지 않는 이름의 팩을 불러올 때는 `--pack-id`로 새 이름을 준다.

## LocalCrab에서 적재한 팩 내보내기

`opencrab packs export garden -o garden.zip`은 판본이 없는 팩을 한 시점에서 읽는다.
필수 파일에 원문 파일 `sources/index.jsonl`을 더한다. 원문이 없으면 빈 파일을 쓴다.
기존 그래프 판독기는 원문 파일과 manifest의 `transfer`를 건너뛸 수 있다.
내보내기는 문법 검사나 게시 승인을 뜻하지 않는다.

데이터 폴더에 잠금 파일을 쓸 수 있어야 한다.
다섯 파일에서는 그래프와 문서를 고정한 뒤 등록부가 달라졌으면 `snapshot_unavailable`로 끝낸다.
다섯 파일에서는 적재가 끝난 뒤에 내보낸다. 적재하는 동안에는 그래프와 문서의 시점이 갈릴 수 있다.
SQLite가 롤백 저널을 쓰면 내보내는 동안 다른 쓰기가 기다린다.
팩 색인을 쓰면 읽는 시간은 대체로 팩 크기를 따른다. 색인이 없으면 표 전체를 훑는다.
복합 키를 쓰는 옛 그래프(`legacy_graph_layout`)는 먼저 [이관 문서](./migrations.md) 2절대로 옮긴다. 단일 파일은 5절을 따른다.

출력 폴더에 `.opencrab-<임의의 글자>.tmp`를 소유자만 읽고 쓸 수 있게 만들어 쓴다.
ZIP을 닫고 해시를 낸 뒤에 최종 이름을 붙이므로, 쓰는 동안에는 최종 이름의 파일이 없다.
최종 이름의 파일이 이미 있거나 쓰는 동안 생기면 그 파일을 두고 `output_exists`로 끝낸다.
최종 이름은 하드 링크로 붙인다. 디스크 오류(`EIO` 등)가 나면 최종 이름에 손대지 않고 `io_error`로 끝낸다.
하드 링크를 지원하지 않거나 링크 수나 파일 시스템 경계 때문에 만들 수 없으면 빈 파일로 이름을 잡고 곧바로 임시 파일로 바꾼다.
이 두 단계 사이에 강제로 끝나면 빈 파일이 남는다. 그 사이에 다른 프로그램이 같은 이름으로 파일을 옮겨 놓으면 덮거나 지울 수 있다.
SIGINT나 SIGTERM으로 중단하면 임시 파일을 지우고 표준 출력에 JSON을 쓰지 않는다.
최종 이름을 붙인 뒤 결과를 출력하기 전에 중단하면 완성한 파일이 남는다.
SIGKILL이나 정리하는 동안 온 신호로 끝나면 임시 파일이 남을 수 있다.
신호는 주 스레드만 멈춘다. 작업 스레드의 내보내기는 프로세스가 끝나면 임시 파일을 남기고, 프로세스가 그 스레드를 기다리면 끝까지 쓰고 완성한 파일을 남긴다.
쓰는 내보내기가 없으면 남은 임시 파일을 지워도 된다.

```json
{"id":"seed","text":"","metadata":{"pack_id":"garden","user_id":null},"complete":true,"text_sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}
```

- 원문은 노드 유무와 관계없이 소유 팩으로 고른다. 옛 행은 `source`가 팩 이름일 수 있다.
  `text_sha256`은 빈 글을 포함해 저장된 본문의 UTF-8 바이트로 계산한다.
  `complete`는 온전함 표시와 해시가 맞으면 `true`, `unknown`이면 `false`, 그 밖에는 `null`이다.
  중복 키가 든 표시는 `unknown`으로 본다. 해시 불일치와 잘못된 표시는 `notes.source_integrity_differs`에 센다.
- 노드의 공간과 유형은 그래프 열을, 속성과 키 순서는 팩, 공간, id가 같은 문서를 따른다.
  문서가 없거나(`notes.nodes_without_document`) 읽지 못하면(`notes.documents_unreadable`)
  그래프 속성에서 `id`와 `space`를 뺀다. 표시용 필드는 속성에 합치지 않는다. 근거 참조는 목록일 때만 표시하고 센다.
- 엣지와 양쪽 노드가 모두 이 팩에 속해야 담는다. 기본 키인 `from_id`, `relation`, `to_id` 순으로 정렬한다.
  관계의 대소문자와 `from_type`, `to_type`을 보존한다.
  엣지의 `id`는 출발 id, 관계, 도착 id로 만들고, 속성의 `id`, `edge_id`, `uuid`는 속성에 그대로 둔다.
- 노드와 엣지 속성, 원문 metadata에 있는 `user_id`와 `owner_id`만 `null`로 바꾼다.
  옛 포크 앵커의 `forked_from`은 빼고 `pack_id`는 유지한다. 다른 값은 익명화하지 않는다.
  `notes.local_paths`는 id나 원문 metadata 값에 절대 경로가 보이는 행을 한 번씩 센다.
- `left_out`은 그래프에 없는 문서와 다른 팩에 걸친 엣지 등 빠진 행을 센다.
  이 팩의 노드, 엣지, 원문에 중복 키나 유한하지 않은 수가 있으면 행을 빼고 `left_out.rows_unreadable`에 센다.
  JSON이 깨졌거나 객체가 아니면 어느 팩의 행인지 알 수 없다. 이런 엣지가 이 팩의 노드에 닿으면 `left_out.rows_unreadable`에 센다.
  이런 노드는 다른 팩의 노드로, 이런 노드 문서는 없는 문서로 본다. 이런 원문은 세지 않는다.
  `opencrab packs audit --all`의 `rows_without_pack`이 이런 행을 알린다.
  짝 없는 서로게이트는 해당 행만 이스케이프해 담는다.
  끝 노드가 없거나 그 노드를 읽지 못하면 엣지를 `left_out.edges_without_node`에 센다. 고아 노드 수는 담은 엣지로 계산한다.
  벡터, 색인, 소유자와 공개 설정, 감사 기록, 저장 시각은 담지 않는다.

manifest의 `artifacts.sources`는 원문 파일 경로이고 `counts.chunks`는 원문 행 수다.
`description`과 `transfer.title`은 등록부의 `null`과 빈 글을 구별한다. 제목이 `null`이면 v1의 `title`에는 팩 id를 쓴다.

| transfer 필드 | 뜻 |
| --- | --- |
| `version` | 확장 판은 1이다. |
| `requires` | 필수 기능 목록은 `["sources"]`다. 모르는 필수 기능이 있으면 완전한 복원을 보장할 수 없다. |
| `embedding` | 설정의 `model`과 `dimension`이다. 경로나 주소로 보이는 이름은 `null`이다. |
| `files` | manifest를 제외한 파일 이름마다 압축 전 `bytes`와 `sha256`을 적는다. JSONL에는 `rows`도 적는다. |

ZIP은 DEFLATE와 ZIP64를 쓴다. JSONL 한 줄은 LF를 포함해 16 MiB까지다.
압축 전 한 파일은 8 GiB까지다. manifest를 포함한 전체는 16 GiB까지다.
`archive_limit`의 `detail`은 한도를 넘긴 ZIP 내부 파일 이름이다.
명령의 `bytes`와 `sha256`은 닫은 ZIP 전체를 가리킨다. 생성 시각에 따라 ZIP의 해시는 달라진다.

## LocalCrab에 새 팩으로 불러오기

`opencrab packs import garden.zip [--pack-id pond] [--new-ids] [--apply]`로 확인한다.
기본은 확인만 한다. `nodes`, `edges`, `sources`와 임베딩할 수인 `embed`를 보고한다.
확인만 하면 저장소의 행은 바뀌지 않는다. 닫힌 WAL 데이터베이스를 읽으면 SQLite가 `-wal`과 `-shm`을 남길 수 있다.
`blockers`에 충돌과 문법 오류를 모은다. 거부하면 종료 코드는 1이다.
문법 오류는 100가지까지 나눈다. 나머지는 `type`이 `null`이고 `reason`이 `more`인 항목 하나로 센다.
`notes.promoted_claims`는 승격된 주장 수다. `notes.leftover_ids`는 속성에 남은 옛 id 수다.
`init`만 한 새 설치에도 불러올 수 있다. 아직 만들지 않은 표는 빈 표로 본다.

- 항목은 64개까지다. 무압축과 DEFLATE만 받는다. 암호화는 받지 않는다.
  `manifest.json`은 1 MiB까지다. 이 파일과 `graph/nodes.jsonl`, `graph/edges.jsonl`,
  `sources/index.jsonl`만 각각 한 번 연다. 각 이름은 하나씩 있어야 한다.
  위 크기 한도를 적용하고 CRC와 JSONL의 크기, 행 수, SHA-256을 확인한다.
  해시는 보낸 사람의 신원을 보증하지 않는다.
- UTF-8 JSONL은 빈 줄 없이 LF로 끝낸다. 중복 키, 유한하지 않은 수와 단독 서로게이트를 거부한다.
  표시용 `label`, `quality`, `evidence_refs`, `confidence`는 쓰지 않는다. 속성 안의 값은 유지한다.
  엣지는 표시용 id 대신 출발 id, 관계, 도착 id로 구별한다. 옛 파일에서 표시용 id가 겹쳐도 된다.
  관리 키 `owner_id`와 `user_id`는 없거나 `null`이어야 한다. 받는 쪽의 로컬 사용자가 소유한다.
  원문의 `complete`가 `null`이거나 `false`이면 `unknown`으로 저장한다.
- 확인한 행과 id 매핑을 임시 SQLite 파일 하나에 둔다. `TMPDIR`이 없으면 데이터 폴더를 쓴다.
  소유자만 읽고 쓸 수 있게 만들고 열자마자 이름을 지운다. 열린 파일을 지울 수 없으면 닫은 뒤 지운다.
  `--pack-id`는 팩 이름과 앵커 참조를 바꾼다. 앵커 노드가 없는 팩의 앵커 참조도 바꾼다.
  ZIP에 없는 앵커를 참조해 `id_conflict`가 나면 `--pack-id`로 다른 이름을 준다.
  적용하는 사이에 다른 팩이 그 자리를 써서 `reservation_lost`가 나면, `retry`의 안내대로 지운 뒤 다른 `--pack-id`로 다시 불러온다.
  `--new-ids`는 팩 복제 규칙으로 id와 참조를 바꾼다.
  임의의 중첩 속성이나 본문을 찾아 바꾸지 않는다. 그래프 노드가 있는 id만 변경 전후 모두 256자 이내여야 한다.
  노드가 없는 원문의 id는 길이를 막지 않는다. `--pack-id`를 주면 원본 팩의 이름은 형식을 보지 않는다.
  옛 별칭 `pack`과 속성에 남은 신원 필드(`node_type`, `from_type` 등)는 팩 복제와 같이 뺀다.
- `--apply`는 확인을 다시 한다. 임베딩할 행이 있고 `OPENAI_API_BASE`가 비어 있으면 저장소를 쓰기 전에 로컬 모델을 확인한다.
  모델에 적힌 차원과 `EMBED_DIM`이 다르면 벡터 표와 팩을 만들지 않는다. `detail`이 `LocalModelNotReadyError`이면 모델과 설정을 확인하고 다시 실행한다.
  확인을 마치면 비공개 팩을 `creating`으로 예약한다.
  원문, 노드, 엣지 순으로 쓴다. 원문과 노드가 같은 id를 쓰면 원문만 임베딩한다.
  적재기와 같이 빈 원문도 임베딩한다. 노드의 검색 글에는 id와 유형, 받는 쪽 소유자의 id가 들어간다.
  그래서 같은 임베딩 모델을 써도 노드의 의미 검색 점수와 순위는 원본과 다를 수 있다.
  행 수와 지문, 소유자, 벡터에 저장한 글과 사용자 정보를 대조한 뒤 `ready`로 바꾼다.
  PostgreSQL은 등록부에 적재 시각이 남아 있으면 내용 표가 모두 없어도 새 설치로 보지 않는다.
  이때 확인과 적용은 모두 표를 만들기 전에 `store_table_missing`으로 거부한다.
  다섯 파일의 `packs backfill-pack-id --apply`는 미완료 불러오기의 행을 바꾸거나 그 팩에 행을 더하는 계획을 `incomplete_import`로 거부한다.
  `creating`과 `partial`은 읽기 범위에 들지 않는다. 수리로 불러오기를 승격할 수 없다.
  예약 뒤 SIGTERM을 받으면 `partial`로 바꾸고 표준 출력 없이 종료 코드 143으로 끝낸다.
  강제로 끝났거나 정리할 때 다른 작업이 잠금을 쥐고 있으면 `creating`으로 남는다. 답의 `retry`가 다음 할 일이다.
  `packs repair-registry --apply`는 기본으로 3,600초가 지난 예약만 `partial`로 바꾼다. `--older-than`으로 줄인다.

| 거부 이름 | 뜻 |
| --- | --- |
| `local_principal_required`, `local_principal_disabled` | 활성 로컬 사용자가 필요하다. |
| `unsupported_backend` | 같은 PostgreSQL 배치나 로컬 SQLite 벡터가 필요하다. |
| `legacy_graph_layout` | 먼저 [이관 문서](./migrations.md) 2절대로 옛 복합 키를 옮긴다. 단일 파일은 5절을 따른다. |
| `snapshot_unavailable` | 읽기 시점을 고정할 수 없거나 고정 중에 등록부가 바뀌었다. |
| `unsupported_format` | Pack v1과 transfer 1이 필요하다. 필수 기능은 sources만 지원한다. |
| `invalid_archive`, `archive_limit` | 파일이 손상됐거나 행 규칙 또는 한도를 어겼다. |
| `invalid_pack_id`, `pack_taken` | 유효한 새 이름을 `--pack-id`로 준다. `invalid_pack_id`의 `detail`에 규칙이 있다. 지우는 중이거나 판본 적재 기록이 남은 이름도 쓸 수 없다. |
| `unsupported_nul` | PostgreSQL은 U+0000을 저장하지 못한다. 해당 행 수를 센다. 제목과 설명은 합쳐서 한 행이다. |
| `title_too_long` | PostgreSQL의 제목은 512자까지다. 원본 팩의 제목을 `packs set-title`로 줄이고 다시 내보낸다. |
| `store_table_missing` | 내용이 있는 저장소에 표나 벡터 파일이 없다. 벡터 표의 이름 설정을 확인하거나 백업에서 되돌린다. |
| `invalid_id`, `duplicate_id` | 예약된 id이거나 길이 또는 유일성 규칙에 맞지 않는다. |
| `invalid_endpoint`, `invalid_anchor`, `ambiguous_id` | 끝점이나 앵커가 맞지 않거나, 원본이나 새 팩의 이름이 콘텐츠 id와 같다. |
| `id_conflict` | 노드, 문서, 원문 또는 벡터가 있는 id다. `detail`이 권하는 것을 준다. 다른 팩이 새 앵커의 id를 쓰고 있으면 `--pack-id`, 다른 id이면 `--new-ids`다. |
| `grammar_mismatch` | 공간이 `null`인 노드 등 받는 쪽의 문법과 설치한 스키마에 맞지 않는 행을 유형과 사유별로 센다. |
| `reservation_lost` | 예약이나 쓸 자리가 바뀌었다. |
| `embedding_failed` | 잠금 밖에서 두 번 더 시도해도 실패했다. `detail`에는 예외 형이나 운영체제 오류 이름만 쓴다. |
| `write_failed`, `verification_failed` | 저장 또는 대조를 끝내지 못했다. |
| `io_error` | 파일이나 저장소를 읽거나 열지 못했다. |

## Packaging Pipeline

```text
validate -> Neo4j import/check -> Neo4j graph export -> package
```

The ZIP is not just an archive. It is the promotion artifact.

The `neo4j` names in this format are part of the contract. LocalCrab 2.0.0
removed the Neo4j storage backend. Run the Neo4j import and check with your own
Neo4j server. `opencrab export-neo4j-pack` reads the configured SQLite or
PostgreSQL graph store.

## Required Layout

```text
manifest.json
graph/nodes.jsonl
graph/edges.jsonl
evidence/index.jsonl
quality/report.json
neo4j/import.cypher
neo4j/opencrab_ingest.jsonl
neo4j/export_status.json
README.md
sample_queries.json
community_reports.json
```

Optional but recommended:

```text
raw/
parsed/
ocr/
images/
clip/
neo4j/import_status.json
neo4j/export_status.json
```

## `manifest.json`

The manifest identifies the pack and tells OpenCrab SaaS how to handle it.

Required fields:

```json
{
  "format_version": "opencrab-pack-v1",
  "pack_id": "example_pack",
  "title": "Example Ontology Pack",
  "version": "1.0.0",
  "grammar_version": "1.4.0",
  "created_at": "2026-05-17T00:00:00Z",
  "created_by": "LocalCrab",
  "license": {
    "scope": "personal",
    "name": "MIT"
  },
  "source": {
    "mode": "crawl",
    "label": "Example source",
    "url": "https://example.com",
    "description": "What was collected or provided."
  },
  "counts": {
    "documents": 0,
    "chunks": 0,
    "images": 0,
    "evidence": 0,
    "nodes": 0,
    "edges": 0,
    "files": 0,
    "bytes": 0
  },
  "limits": {
    "split_recommended": false,
    "staged_ingest_recommended": false,
    "reason": null
  },
  "quality": {
    "parsing_completeness": 1.0,
    "ocr_completeness": null,
    "clip_coverage": null,
    "evidence_coverage": 1.0,
    "chunk_coverage": 1.0,
    "node_evidence_integrity": 1.0,
    "edge_evidence_integrity": 1.0,
    "relationship_evidence_coverage": 1.0,
    "multihop_path_coverage": 1.0,
    "graph_reference_integrity": 1.0,
    "promotion_status": "validated"
  },
  "retrieval_hints": {
    "relation_cues": ["reason", "revision", "not_applicable", "risk", "law"],
    "benchmark_focus": ["relationship_questions", "multi_hop", "hallucination_guard"]
  },
  "hashes": {
    "nodes_sha256": "...",
    "edges_sha256": "...",
    "evidence_sha256": "...",
    "pack_sha256": "..."
  },
  "artifacts": {
    "nodes": "graph/nodes.jsonl",
    "edges": "graph/edges.jsonl",
    "evidence_index": "evidence/index.jsonl",
    "quality_report": "quality/report.json",
    "neo4j_cypher": "neo4j/import.cypher",
    "opencrab_ingest": "neo4j/opencrab_ingest.jsonl",
    "neo4j_export_status": "neo4j/export_status.json"
  }
}
```

## `graph/nodes.jsonl`

One JSON object per line.

Required fields:

```json
{
  "id": "node:example",
  "label": "Example",
  "space": "concept",
  "node_type": "Entity",
  "properties": {},
  "evidence_refs": ["evidence:example:chunk:001"],
  "quality": {
    "confidence": 0.95,
    "parser": "native",
    "promotion_status": "validated"
  }
}
```

Rules:

- `space` must exist in the MetaOntology grammar.
- `node_type` must be valid for the selected space or accepted by an installed
  schema pack.
- `id` must be stable inside the pack.
- `evidence_refs` should not be empty for promoted nodes.
- `properties` must not contain secrets or private SaaS-only fields.
- Relationship-heavy nodes should expose searchable fields such as `reason`,
  `rationale`, `revision_reason`, `not_applicable_reason`, `risk`, `law`,
  `standard`, or equivalent nested properties when those facts exist.

## `graph/edges.jsonl`

One JSON object per line.

Required fields:

```json
{
  "id": "edge:example:mentions:target",
  "from_id": "node:example",
  "to_id": "node:target",
  "from_space": "evidence",
  "to_space": "concept",
  "relation": "mentions",
  "confidence": 0.92,
  "evidence_refs": ["evidence:example:chunk:001"],
  "properties": {}
}
```

Rules:

- `from_id` and `to_id` must exist in `graph/nodes.jsonl`.
- `(from_space, to_space, relation)` must validate against the grammar.
- `evidence_refs` should not be empty for promoted edges.
- Broken edges must fail validation.
- Edges that explain changes, restrictions, risk, law, defect chains, or
  material compatibility should preserve relation-specific evidence. These
  edges are critical for relationship and multi-hop RAG benchmarks.

## `evidence/index.jsonl`

The evidence index is the traceability layer. Every source artifact, parser
output, OCR output, CLIP output, chunk, and graph reference should be reachable
from here.

Example:

```json
{
  "evidence_id": "evidence:example:chunk:001",
  "kind": "text_chunk",
  "source": {
    "url": "https://example.com/page",
    "path": null,
    "title": "Example page"
  },
  "hash": "sha256:...",
  "collected_at": "2026-05-17T00:00:00Z",
  "parser": {
    "status": "ok",
    "method": "native_html",
    "warnings": []
  },
  "ocr": null,
  "clip": null,
  "location": {
    "document_id": "doc:example",
    "page": null,
    "section": "Introduction",
    "chunk_index": 1
  },
  "links": {
    "document_id": "doc:example",
    "chunk_ids": ["chunk:example:001"],
    "node_ids": ["node:example"],
    "edge_ids": ["edge:example:mentions:target"]
  }
}
```

For OCR evidence, include engine, confidence, page or region id, low-confidence
spans, and pass number. For CLIP evidence, include image hash, embedding id,
caption or tags, and related chunk ids.

## `quality/report.json`

The quality report records why the pack is safe, unsafe, or not yet ready to
promote.

Required top-level fields:

```json
{
  "status": "pass",
  "summary": {
    "parsing_completeness": 1.0,
    "ocr_completeness": null,
    "clip_coverage": null,
    "evidence_coverage": 1.0,
    "chunk_coverage": 1.0,
    "node_evidence_integrity": 1.0,
    "edge_evidence_integrity": 1.0,
    "relationship_evidence_coverage": 1.0,
    "multihop_path_coverage": 1.0,
    "graph_reference_integrity": 1.0
  },
  "checks": {
    "grammar": "pass",
    "schema": "pass",
    "evidence_refs": "pass",
    "orphan_nodes": "pass",
    "broken_edges": "pass",
    "neo4j_import": "pass"
  },
  "counts": {
    "missing_evidence_refs": 0,
    "broken_edges": 0,
    "orphan_nodes": 0,
    "parser_failures": 0,
    "ocr_low_confidence_spans": 0
  },
  "issues": []
}
```

Recommended defaults:

| Metric | Minimum |
| --- | --- |
| parsing completeness | 0.95 |
| OCR completeness for scanned/image docs | 0.90 |
| evidence coverage | 0.98 |
| chunk coverage | 0.95 |
| node evidence integrity | 1.00 |
| edge evidence integrity | 1.00 |
| relationship evidence coverage | 0.95 |
| multi-hop path coverage | 0.90 |
| graph reference integrity | 1.00 |

## `neo4j/import.cypher`

This file is for local reproducibility. It should be possible to load the pack
into Neo4j and verify graph counts and relationship integrity.

The Cypher import does not replace `graph/nodes.jsonl` and `graph/edges.jsonl`.
Those JSONL files are the canonical SaaS-ingestible graph.

## `neo4j/opencrab_ingest.jsonl`

This file is the normalized graph export extracted from Neo4j after
`neo4j/import.cypher` has been applied and checked.

`opencrab packs export`는 Neo4j를 거치지 않고 저장된 노드와 엣지를 같은 꼴로 쓴다.

It is not merely a copy of `graph/nodes.jsonl` and `graph/edges.jsonl`.
It records the graph state that actually passed Neo4j import/check, including
relationship types and properties as Neo4j loaded them.

Each line should be one of:

```json
{ "kind": "node", "payload": { "...": "..." } }
{ "kind": "edge", "payload": { "...": "..." } }
{ "kind": "evidence", "payload": { "...": "..." } }
```

The node and edge counts in `opencrab_ingest.jsonl` must match the canonical
graph files unless the quality report explicitly explains a filtered item.

Generate it with:

```bash
opencrab export-neo4j-pack \
  --pack-id my_pack_id \
  --output build/my_pack/neo4j/opencrab_ingest.jsonl
```

The command also writes `neo4j/export_status.json` with exported node and edge
counts, timestamp, pack filter, and output path.

노드와 엣지 속성에서 `owner_id`와 `user_id`를 뺀다. 옛 포크 앵커의 `forked_from`도 뺀다.
노드의 `degree`가 0이면 알 수 없는 값이므로 생략한다. 엣지의 0은 그대로 둔다.
저장된 id가 없으면 속성을 숨기기 전의 값으로 id를 만든다.

The export has all nodes and edges by default. `--node-limit` and `--edge-limit`
set a limit. When a limit leaves rows out, the status also has these keys, and
the exit code stays 0:

- `truncated`: `true`.
- `total_nodes`, `total_edges`: the counts without a limit.
- `edges_without_nodes`: the edges that are not in the file because the node
  limit left one of their nodes out.

## SaaS Limits and Splitting

`manifest.json` must record pack size and counts so OpenCrab SaaS can choose
normal ingest, staged ingest, or split-pack ingest.

Recommended warning thresholds:

| Dimension | Warning threshold |
| --- | --- |
| ZIP size | 100 MB |
| Nodes | 100,000 |
| Edges | 300,000 |
| Evidence rows | 500,000 |
| Files | 20,000 |

If a pack exceeds a threshold, set:

```json
{
  "limits": {
    "split_recommended": true,
    "staged_ingest_recommended": true,
    "reason": "Pack exceeds recommended SaaS ingest threshold for evidence rows."
  }
}
```

## Validation Failures

A pack must fail validation when:

- `manifest.json` is missing or has an unsupported `format_version`.
- Required graph or evidence files are missing.
- A node uses an invalid grammar space.
- An edge uses an invalid grammar relation.
- An edge references a missing node.
- A promoted node or edge has no evidence refs.
- Relationship claims do not preserve reason/revision/applicability evidence
  that exists in the source material.
- Multi-hop risk questions cannot traverse material, method, defect, standard,
  and law nodes where those source entities exist.
- `evidence/index.jsonl` references missing artifacts without explanation.
- The ZIP exceeds declared limits and does not request staged or split ingest.
- Neo4j import/check fails without an explicit failure reason.

## Marketplace Metadata

The pack should include human-facing metadata for opencrab.sh:

- `README.md`: public explanation, source, scope, quality status, and usage.
- `sample_queries.json`: starter questions for users and agents.
- `community_reports.json`: GraphRAG/community summaries when available.

These files help OpenCrab SaaS present the pack in marketplace and community
surfaces without exposing private SaaS implementation details.
