"""경로에 ``%XX``나 ``?``가 있어도 모든 저장소가 같은 폴더의 파일을 연다(#1279)."""

from __future__ import annotations

import fcntl
import shutil
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from opencrab.observability.url_text import HIDDEN_URL, redacted_url
from opencrab.stores._pg_url import normalize_pg_url, pg_connect_args
from opencrab.stores.sql_store import SQLStore, sqlite_file_url, write_lock_for_store
from tests.test_factory_single_file import _fresh_single_registry as single_registry  # noqa: F401
from tests.test_factory_single_file import _point_at
from tests.test_issue973_import import OLD, check_content, command, fill, usage, use_it
from tests.test_issue973_import import names as names_in
from tests.test_issue973_new_install import first_start, init, users
from tests.test_issue973_new_install import new as new  # noqa: F401
from tests.test_issue973_new_root import ROOT_FILES, restore, settings_for

NAMES = ["a%20b", "x%41", "h?i", "a b", "50%", "n#1", "한글"]


@pytest.fixture(params=NAMES)
def odd(new, monkeypatch, request):  # noqa: F811
    """이름이 특별한 빈 폴더. 주소로 잘못 읽었을 때 닿는 폴더들도 비워 둔 채 함께 있다."""
    parent = new.parent / "odd"
    folder = parent / request.param
    wrong = {parent / unquote(request.param), parent / request.param.split("?")[0]} - {folder}
    for path in (folder, *wrong):
        path.mkdir(parents=True)
    _point_at(monkeypatch, folder)
    yield SimpleNamespace(folder=folder)
    assert {path.name for path in parent.iterdir()} == {folder.name, *(path.name for path in wrong)}
    assert [list(path.iterdir()) for path in wrong] == [[] for _ in wrong]


def test_every_store_uses_the_folder_in_both_layouts(odd) -> None:
    """다섯 파일로 채우고, 단일 파일로 바꾸고, 백업에서 새로 되살린다. 걸음마다 내용을 읽는다."""
    from opencrab.stores.backup import backup_single_root

    folder = odd.folder
    made = fill(folder)
    assert names_in(folder) == {*OLD, "billing.db"} and usage(folder) == 1
    check_content(made, single=False)

    code, said = command("--apply")
    assert code == 0, said
    check_content(made, single=True)
    use_it(folder)
    assert usage(folder) == 2

    backups = folder.parent.parent / "backups"
    backups.mkdir()
    saved = backup_single_root(folder, backups, settings=settings_for(folder)).set_dir
    shutil.rmtree(folder)
    code, said = restore(saved, settings_for(folder))
    assert code == 0 and names_in(folder) == ROOT_FILES, said
    check_content(made, single=True)
    assert usage(folder) == 2


@pytest.mark.parametrize("way", ["init", "first_start"])
def test_a_new_install_starts_in_the_folder(odd, monkeypatch, way) -> None:
    if way == "init":
        code, said = init()
        assert code == 0, said
    else:
        first_start(monkeypatch)
    assert names_in(odd.folder) == ROOT_FILES and len(users(odd.folder)) == 1


def test_the_write_lock_is_in_the_folder_of_the_database(odd) -> None:
    with closing(SQLStore(sqlite_file_url(odd.folder / "opencrab.db"), create_tables=False)) as sql:
        assert sql.available and names_in(odd.folder) == {"opencrab.db"}
        for own_file, lock in ((False, "write.lock"), (True, "opencrab.db.lock")):
            assert not (odd.folder / lock).exists()
            with write_lock_for_store(sql, own_file=own_file), (odd.folder / lock).open("rb") as other:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize("name", ["a%20b", "h?i"])
def test_the_scripts_read_the_file_that_they_wrote(tmp_path, name) -> None:
    from scripts import census_time_fields, search_baseline

    folder = tmp_path / name
    folder.mkdir()
    for store in search_baseline._open_stores(folder):
        store.close()
    for file, table in (("sql.db", "packs"), ("doc.db", "doc_sources")):
        with closing(search_baseline._ro(folder / file)) as conn:
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        assert table in census_time_fields.tables(str(folder / file))
    assert [path.name for path in tmp_path.iterdir()] == [name]


def test_a_shown_url_has_the_path_as_it_is() -> None:
    """2.1은 주소를 문자열로 바꿀 때 한글을 ``%XX``로 감싼다. 기록은 연 경로를 그대로 보인다."""
    for path in ("/data/한글 폴더/opencrab.db", "/data/a%20b?c#d@e/opencrab.db"):
        assert redacted_url(sqlite_file_url(Path(path))) == f"sqlite:///{path}"
    assert redacted_url(sqlite_file_url("/data/\udcff/opencrab.db")) == HIDDEN_URL


def test_a_parsed_postgres_url_is_handled_like_its_text() -> None:
    from sqlalchemy.engine import make_url

    text = "postgresql://user:first@second@host:5432/db"
    parsed = make_url(text)
    assert normalize_pg_url(parsed) == normalize_pg_url(text)
    assert pg_connect_args(parsed) == pg_connect_args(text) != {}
    # 해석한 뒤에는 비밀번호의 일부가 다른 칸에 있어도 알 수 없다.
    assert "second" in str(parsed.host) + str(parsed.password)
    assert redacted_url(parsed) == redacted_url(text) == HIDDEN_URL
