"""명령행이 받는 경로의 ``~``는 홈으로 펼친다(#349, #67).

스크립트마다 실제 argparse 객체를 받아 글로 받는 인자를 모두 센다. 새 인자가 경로를 받으면서 펼치지 않으면,
경로가 아닌 인자의 목록에 없으므로 실패한다.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import inspect
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from opencrab import cli
from opencrab.config import user_path

REPO = Path(__file__).resolve().parents[1]
_LIFECYCLE = {"--lifecycle-run-id", "--lifecycle-nonce"}
# 스크립트와, 경로가 아닌 글을 받는 인자
NOT_PATHS: dict[str, set[str]] = {
    "scripts/backfill_space.py": set(),
    "scripts/build_agent_plugin.py": set(),
    "scripts/check_read_endpoints.py": {"--host", "--token-env", "--server"},
    "scripts/find_truncated_vectors.py": set(),
    "scripts/import_obsidian_vault.py": {"--pack-id"},
    "scripts/make_publication_evidence.py": {"--preparer-id", "--frozen-from", "--packs-checked-at", "--frozen-until"},
    "scripts/merge_sqlite_stores.py": {"--vector-file"},  # 원본 폴더 안의 파일 이름이다
    "scripts/merge_sqlite_stores.py authorize": {"--copy-test-run-id"},
    "scripts/migrate_add_binary_quantization.py": {"--table"},
    "scripts/migrate_graph_identity.py": {"--pg-url", "--pg-schema", "--source-fingerprint", "--request-id",
                                          "--plan-sha256", "--backup-sha256"},
    "scripts/migrate_sqlite_to_pg.py": {"--pg-url", "--pg-schema", "--vector-src-table", "--vector-dst-table",
                                        "--only"},
    "scripts/probe_single_db_crash.py": set(),
    "scripts/query_eval.py": set(),
    "scripts/reconcile_doc_graph_nodes.py": {"--pg-url"},
    "scripts/recover_source_vectors.py": set(),
    "scripts/search_baseline.py": _LIFECYCLE,
    "scripts/search_corpus.py": _LIFECYCLE,
    "scripts/search_faults.py": _LIFECYCLE | {"--scenarios", "--fail-key", "--write-id"},
    "scripts/tool_call_times.py": {"--since"},
    "scripts/unpack_backup_set.py": set(),
    "scripts/verify_openclaw_e2e.py": set(),
    "scripts/qa/bench_ann_cold_start.py": set(),
    "scripts/qa/bench_ann_scope.py": {"label", "--kinds"},
    "scripts/qa/bench_pack_family.py": set(),
    "scripts/qa/bench_vector_backend.py": {"--table", "--coarse-ks", "--pg-url"},
    "scripts/qa/bench_versioned_search.py": set(),
    "scripts/qa/search_trace.py": set(),
    "opencrab.stores.backup": {"--exclude"},
    "opencrab.stores.single_restore": set(),
}
# 명령행의 경로가 없거나 다른 시험이 보는 스크립트
OTHERS = {
    "scripts/_migration_tables.py": "명령이 아니다",
    "scripts/seed_ontology.py": "경로를 받지 않는다",
    "scripts/qa/check_no_machine_paths.py": "경로를 받지 않는다",
    "scripts/census_time_fields.py": "sys.argv를 바로 읽는다",
    "scripts/qa/mutate_module.py": "sys.argv를 바로 읽는다",
}


class _ParsedError(Exception):
    pass


def _load(name: str, monkeypatch) -> Any:
    if not name.endswith(".py"):
        return importlib.import_module(name)
    path = REPO / name
    for folder in (REPO, REPO / "scripts", path.parent):
        monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location(f"_paths349_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # dataclass가 제 모듈을 찾는다
    spec.loader.exec_module(module)
    return module


def _parser(name: str, monkeypatch) -> argparse.ArgumentParser:
    name, *argv = name.split()
    module = _load(name, monkeypatch)
    main = getattr(module, "main", None) or module._main

    def stop(self: argparse.ArgumentParser, *_args: Any, **_kwargs: Any) -> None:
        raise _ParsedError(self)

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", stop)
    monkeypatch.setattr(sys, "argv", [name, *argv])
    with pytest.raises(_ParsedError) as caught:
        main(argv) if inspect.signature(main).parameters else main()
    return caught.value.args[0]


def _text_arguments(parser: argparse.ArgumentParser) -> Iterator[tuple[str, Any]]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _text_arguments(child)
        elif action.nargs != 0 and action.choices is None and action.type not in (int, float):
            yield (action.option_strings or [action.dest])[-1], action.type


def test_every_script_is_in_one_of_the_lists():
    found = {str(path.relative_to(REPO)) for path in (REPO / "scripts").rglob("*.py")}
    listed = {name.split()[0] for name in NOT_PATHS if name.startswith("scripts/")}
    assert listed.isdisjoint(OTHERS)
    assert found == listed | set(OTHERS)


@pytest.mark.parametrize("name", NOT_PATHS)
def test_a_script_expands_every_path_argument(name, monkeypatch, tmp_path):
    parser = _parser(name, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    plain = set()
    for argument, convert in _text_arguments(parser):
        if convert is None:
            plain.add(argument)
        else:
            assert str(convert("~/a/b")) == str(tmp_path / "a" / "b"), argument
            assert str(convert("a/b")) == "a/b", argument
    assert plain == NOT_PATHS[name]


def test_scripts_without_argparse_expand_their_path(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen: list[str] = []

    def stop(path: Any, *_args: Any) -> None:
        seen.append(str(path))
        raise _ParsedError

    for name, first in (("scripts/census_time_fields.py", "tables"), ("scripts/qa/mutate_module.py", "_recover_backups")):
        module = _load(name, monkeypatch)
        monkeypatch.setattr(module, first, stop)
        if hasattr(module, "_install_signal_handlers"):
            monkeypatch.setattr(module, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(sys, "argv", [name, "~/x", "--all"] if "mutate" in name else [name, "~/x"])
        with pytest.raises(_ParsedError):
            module.main()
    assert seen == [str(tmp_path / "x")] * 2


@pytest.mark.parametrize("target", [("--all",), ("opencrab/a.py", "tests/test_a.py")])
def test_the_mutation_script_writes_its_result_under_the_home(monkeypatch, tmp_path, target):
    monkeypatch.setenv("HOME", str(tmp_path))
    name = "scripts/qa/mutate_module.py"
    module = _load(name, monkeypatch)
    row = {"module": "opencrab/a.py", "total": 0, "killed": 0, "broken": [], "hung": [], "survived": []}
    for attribute, value in (("_install_signal_handlers", lambda: None), ("_recover_backups", lambda _clone: []),
                             ("_all_targets", lambda _clone: [("opencrab/a.py", ("tests/test_a.py",))]),
                             ("sweep", lambda *_: row)):
        monkeypatch.setattr(module, attribute, value)
    monkeypatch.setattr(sys, "argv", [name, "~/x", *target, "~/out.json"])
    assert module.main() == 0
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8")) == [row]


def _commands(command: click.Command, name: str = "opencrab") -> Iterator[tuple[str, click.Command]]:
    yield name, command
    if isinstance(command, click.Group):
        for key, child in command.commands.items():
            yield from _commands(child, f"{name} {key}")


def test_every_cli_path_argument_uses_the_expanding_type():
    words = ("path", "file", "dir", "folder", "input", "output", "backup")
    not_paths = {("opencrab packs move-nodes", "manifest_sha256")}
    paths = 0
    for name, command in _commands(cli.main):
        for param in command.params:
            if isinstance(param.type, click.Path):
                paths += 1
                assert isinstance(param.type, cli._PathArg), (name, param.name)
            elif isinstance(param.type, click.types.StringParamType) and param.name:
                looks = any(word in param.name for word in words)
                assert not looks or (name, param.name) in not_paths, (name, param.name)
    assert paths


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    from opencrab.auth import bootstrap_local_user
    from opencrab.config import get_settings
    from opencrab.stores.factory import make_sql_store

    for name in ("home", "work", "data"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    monkeypatch.chdir(tmp_path / "work")
    get_settings.cache_clear()
    sql = make_sql_store(get_settings())
    bootstrap_local_user(sql)
    sql.close()
    yield tmp_path / "home"
    assert list((tmp_path / "work").iterdir()) == []  # 작업 폴더에 "~" 폴더가 생기지 않았다
    get_settings.cache_clear()


def test_the_cli_writes_and_reads_under_the_home(home):
    written = CliRunner().invoke(cli.main, ["export-neo4j-pack", "-o", "~/out/x.jsonl"])
    assert written.exit_code == 0, (written.output, repr(written.exception))
    assert (home / "out" / "x.jsonl").is_file()

    (home / "in").mkdir()
    read = CliRunner().invoke(cli.main, ["assemble-pack-v1", "~/in", "-o", "~/out/p.zip", "--pack-id", "p"])
    assert "does not exist" not in read.output
    absent = CliRunner().invoke(cli.main, ["ingest", "~/absent"])
    assert absent.exit_code == 2 and "does not exist" in absent.output


def test_versions_input_takes_a_home_path_and_standard_input(home):
    (home / "batch.json").write_text("{}", encoding="utf-8")
    absent, from_file, from_stdin = (
        json.loads(CliRunner().invoke(cli.main, ["versions", "record", "--input", value, "--dry-run"], input="{}").stdout)
        for value in ("~/absent.json", "~/batch.json", "-"))
    assert absent["detail"] == "the input is not a readable JSON document"
    assert from_file == from_stdin != absent


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads every file")
def test_versions_input_that_cannot_be_read_keeps_the_json_answer(home):
    """있지만 읽을 수 없는 파일은 사용법 오류(2)가 아니라 명령의 JSON과 종료 코드 1이다."""
    (home / "batch.json").write_text("{}", encoding="utf-8")
    (home / "batch.json").chmod(0)
    for args in (("record",), ("load", "--pack", "p")):
        result = CliRunner().invoke(cli.main, ["versions", *args, "--input", "~/batch.json", "--dry-run"])
        assert result.exit_code == 1, (args, result.output)
        assert json.loads(result.stdout)["error"], args


def test_an_empty_path_and_an_unknown_user_stay_as_they_are():
    assert user_path("") == Path("")
    assert user_path("~no-such-user-349/x") == Path("~no-such-user-349/x")
