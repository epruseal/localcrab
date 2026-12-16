"""벡터 축 쓰기 경로 수집기(#808 계약 10.4절, W-T20).

세 가지를 모은다.

- 벡터 저장소의 쓰기와 삭제 메서드 호출. 속성 호출, 이름 호출, ``getattr`` 결과를 모두 본다.
- 쓰기 SQL 실행. 벡터 모듈 안의 모든 ``execute``와 ``executemany``, 그리고 어느 모듈이든 벡터 연결
  핸들에서 부르는 ``execute``와 ``executemany``다. 벡터 모듈은 벡터 저장소 파일과, 수집 범위의 어느
  모듈이든 벡터 표지(``vec0``, 벡터 표 설정 키와 기본 이름 등)를 가진 모듈이다. 핸들은 벡터 저장소의
  연결 식(문맥 매핑의 벡터 저장소 키 포함)과, 그 식을 대입이나 ``with``로 받은 이름이다. 표지는
  대소문자와 무관하게 찾는다. 주석을 뺀 첫 키워드가 ``SELECT``이고 쓰기
  키워드가 없는 문장만 읽기다. 정적으로 풀 수 없는 문장은 쓰기다.
- 벡터 메타데이터를 직접 바꾸는 함수의 호출.

위치 키는 (모듈, 둘러싼 함수, 종류)다. 값은 그 위치의 근거 목록(문장 원문이나 호출 식)이다. 지문은 그
목록의 해시라서 허용 함수 안에 문장 하나만 더해도 바뀐다.
"""

from __future__ import annotations

import ast
import hashlib
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parent.parent
SCANNED_ROOTS = ("opencrab", "apps", "scripts", "crabharness")

# 벡터 저장소 클래스(sqlite-vec, pgvector, chroma)의 쓰기와 삭제 메서드.
VECTOR_METHODS = frozenset({
    "add_texts", "upsert_texts", "upsert_precomputed", "import_vectors", "delete", "reset_collection",
})
# 벡터 메타데이터를 직접 바꾸는 함수.
VECTOR_META_FUNCS = frozenset({"_vec_meta_update"})
_VECTOR_STORE_FILES = frozenset({
    "opencrab/stores/sqlite_vec_store.py", "opencrab/stores/pg_vector_store.py",
    "opencrab/stores/chroma_store.py", "opencrab/stores/_vector_base.py",
})
# 벡터 표를 다루는 모듈을 고르는 표지. 벡터 표 이름은 설정 값이라 설정 키와 기본 이름도 표지로 본다.
# 이 표지는 모듈을 고르는 데만 쓴다. 고른 모듈 안의 SQL은 표 이름과 무관하게 모두 모은다.
_VECTOR_MARKERS = ("vec0", "embedding_bit", "vec_bit(", "vector_backend", "pgvector", "sqlite_vec",
                   "vector_collection", "embed_collection", "vectors_kure", "opencrab_vectors")
_WRITE_WORDS = ("INSERT", "UPDATE", "DELETE", "REPLACE", "UPSERT", "MERGE", "DROP", "CREATE", "ALTER",
                "TRUNCATE")
# 벡터 연결 핸들로 보는 수신 식. 벡터 저장소 객체(이름이나 매핑 키에 vec, vector, chroma가 든 식)의
# 연결과 `_conn`이다. 매핑 키는 ``ctx["chroma"]``처럼 도구 문맥이 벡터 저장소를 담는 형태다.
_VEC_HANDLE = re.compile(r"(?i)(^|[^a-z0-9])(vec|vector|chroma)[a-z0-9_]*(\.|\(|'|\"|\]|$)")


def is_vector_module(rel: str, text: str) -> bool:
    """벡터 저장소 파일, 또는 수집 범위의 어느 모듈이든 벡터 표지를 가진 모듈."""
    if rel in _VECTOR_STORE_FILES:
        return True
    # SQLite 표 이름은 대소문자를 구분하지 않으므로 표지도 대소문자와 무관하게 찾는다.
    lowered = text.lower()
    return any(marker in lowered for marker in _VECTOR_MARKERS)


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    return re.sub(r"--[^\n]*", " ", sql)


def classify_sql(fragments: list[str] | None) -> str:
    """``read`` 또는 ``write``. 정적으로 풀 수 없는 문장은 쓰기다."""
    if fragments is None:
        return "write"
    sql = _strip_comments(" ".join(fragments)).strip()
    if not sql:
        return "write"
    first = sql.split(None, 1)[0].upper().lstrip("(")
    if first != "SELECT":
        return "write"
    upper = sql.upper()
    if any(re.search(rf"\b{word}\b", upper) for word in _WRITE_WORDS):
        return "write"
    return "read"


def _fragments(node: ast.AST, assigned: dict[str, ast.AST], depth: int = 0) -> list[str] | None:
    """문자열 리터럴, f-string(``JoinedStr``), ``text(...)`` 감싸기, 이름 변수의 문자열 조각."""
    if depth > 4:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fragments(node.left, assigned, depth + 1)
        right = _fragments(node.right, assigned, depth + 1)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _fragments(node.left, assigned, depth + 1)
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name == "text" and node.args:
            return _fragments(node.args[0], assigned, depth + 1)
        if isinstance(func, ast.Attribute) and func.attr == "format":
            return _fragments(func.value, assigned, depth + 1)
        return None
    if isinstance(node, ast.Name) and node.id in assigned:
        return _fragments(assigned[node.id], assigned, depth + 1)
    return None


def _norm(text: str) -> str:
    return " ".join(text.split())


def scan_source(rel: str, text: str) -> dict[tuple[str, str, str], list[str]]:
    """한 모듈의 위치와 근거 목록."""
    tree = ast.parse(text)
    vector_module = is_vector_module(rel, text)
    sites: dict[tuple[str, str, str], list[str]] = {}
    enclosing: list[str] = []
    assigned: list[dict[str, ast.AST]] = [{}]
    # 벡터 연결 핸들을 받은 이름(``c = vec._conn``, ``cur = c.cursor()``, ``with vec._conn as c``).
    handles: list[set[str]] = [set()]

    def add(kind: str, detail: str) -> None:
        here = enclosing[-1] if enclosing else "<module>"
        sites.setdefault((rel, here, kind), []).append(detail)

    def is_handle(expr: ast.AST) -> bool:
        if _VEC_HANDLE.search(ast.unparse(expr)):
            return True
        root = expr
        while isinstance(root, (ast.Attribute, ast.Call, ast.Subscript)):
            root = root.func if isinstance(root, ast.Call) else root.value
        return isinstance(root, ast.Name) and any(root.id in scope for scope in handles)

    def bind(target: ast.AST, value: ast.AST) -> None:
        if isinstance(target, ast.Name) and is_handle(value):
            handles[-1].add(target.id)

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            enclosing.append(node.name)
            assigned.append({})
            handles.append(set())
            self.generic_visit(node)
            handles.pop()
            assigned.pop()
            enclosing.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

        def visit_Assign(self, node):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[-1][target.id] = node.value
                bind(target, node.value)
            self.generic_visit(node)

        def visit_AnnAssign(self, node):
            if node.value is not None:
                bind(node.target, node.value)
            self.generic_visit(node)

        def visit_NamedExpr(self, node):
            bind(node.target, node.value)
            self.generic_visit(node)

        def visit_With(self, node):
            for entry in node.items:
                if entry.optional_vars is not None:
                    bind(entry.optional_vars, entry.context_expr)
            self.generic_visit(node)

        visit_AsyncWith = visit_With  # noqa: N815

        def visit_Call(self, node):
            func = node.func
            here = enclosing[-1] if enclosing else "<module>"
            if isinstance(func, ast.Attribute) and func.attr in VECTOR_METHODS and here not in VECTOR_METHODS:
                add("vector_method", _norm(ast.unparse(func)))
            if isinstance(func, ast.Name) and func.id in VECTOR_METHODS:
                add("vector_method", func.id)
            if (isinstance(func, ast.Name) and func.id in VECTOR_META_FUNCS) or (
                    isinstance(func, ast.Attribute) and func.attr in VECTOR_META_FUNCS):
                add("vector_meta", _norm(ast.unparse(func)))
            if (isinstance(func, ast.Name) and func.id == "getattr" and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in VECTOR_METHODS | VECTOR_META_FUNCS):
                add("vector_getattr", _norm(ast.unparse(node)))
            if isinstance(func, ast.Attribute) and func.attr in ("execute", "executemany"):
                handle = is_handle(func.value)
                if vector_module or handle:
                    merged: dict[str, ast.AST] = {}
                    for scope in assigned:
                        merged.update(scope)
                    frags = _fragments(node.args[0], merged) if node.args else None
                    if classify_sql(frags) == "write":
                        detail = (_norm(_strip_comments(" ".join(frags))) if frags is not None
                                  else "<dynamic> " + _norm(ast.unparse(node.args[0]) if node.args else ""))
                        add("vector_sql" if vector_module else "vector_handle_sql", detail)
            self.generic_visit(node)

    Visitor().visit(tree)
    return sites


def fingerprint(details: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(details)).encode()).hexdigest()[:16]


def call_sites(extra: dict[str, str] | None = None) -> dict[tuple[str, str, str], list[str]]:
    """저장소 전체의 위치. ``extra``는 시험이 바꾸거나 더하는 모듈 원문(경로: 원문)이다."""
    sites: dict[tuple[str, str, str], list[str]] = {}
    overrides = dict(extra or {})
    seen: set[str] = set()
    for root in SCANNED_ROOTS:
        for path in sorted((REPO / root).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            seen.add(rel)
            text = overrides[rel] if rel in overrides else path.read_text(encoding="utf-8")
            try:
                found = scan_source(rel, text)
            except SyntaxError:  # pragma: no cover
                continue
            for key, value in found.items():
                sites.setdefault(key, []).extend(value)
    for rel, text in overrides.items():
        if rel not in seen:
            for key, value in scan_source(rel, text).items():
                sites.setdefault(key, []).extend(value)
    return sites
