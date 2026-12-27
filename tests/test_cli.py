"""Contract tests for opencrab.cli (Click command interface).

Scope (per test-plan Wave A / A2): init, status, ingest, query, manifest,
packs list/show/backfill-pack-id, extract.

Embeddings/network are mocked so these tests never touch LM Studio or
download/load a GGUF model:
  - ingest/query patch ``opencrab.stores.factory.make_vector_store`` to return
    a MockEF-backed sqlite-vec store (reusing tests/_vec_helpers.py, the same
    helper test_vector_store_parity.py/test_store_concurrency.py use).
  - extract patches ``opencrab.ontology.extractor.LLMExtractor`` so no
    Anthropic API call is made.

Each command group separates Normal / Error / Edge cases with a comment
banner, per the test-plan policy (contract-verifying only, no padding).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from _vec_helpers import build_vector_store
from click.testing import CliRunner

from opencrab.cli import main
from tests import _issue516_flow as _flow
from tests._data_folder import add_empty_content_files

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def cli_env(tmp_path, monkeypatch):
    """LOCAL_DATA_DIR/STORAGE_MODE fixed to an isolated tmp dir; settings cache
    cleared before/after so other test modules' env leakage can't bleed in."""
    add_empty_content_files(tmp_path)
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_MODE", "sqlite")
    from opencrab.config import get_settings

    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture()
def runner():
    return CliRunner()


@pytest.fixture()
def bootstrapped(cli_env):
    """``cli_env`` plus a bootstrapped local user.

    Store-writing CLI commands (`ingest`, `extract`) refuse to run without a
    local principal since #145 -- a write has to be attributable. Tests that
    exercise what those commands *do*, rather than the auth gate itself, need
    a user to exist first. Returns the local user_id.
    """
    from opencrab.auth import bootstrap_local_user
    from opencrab.config import get_settings
    from opencrab.stores.factory import make_sql_store

    user_id, _secret = bootstrap_local_user(make_sql_store(get_settings()))
    return user_id


@pytest.fixture()
def mock_vector_store(tmp_path):
    """Patch factory.make_vector_store so ingest/query never construct the
    real KURE embedding chain (OpenAI-compatible server + GGUF fallback) —
    confirmed by direct reproduction that the fallback loads a real local
    GGUF model. cli.py imports make_vector_store *inside* each command
    function, so patching the factory module attribute here is picked up by
    the next ``from opencrab.stores.factory import make_vector_store``."""
    store = build_vector_store("sqlite-vec", tmp_path, dim=32)
    # 명령은 끝날 때 저장소를 닫는다(#985). 시험이 명령 뒤에 이 저장소를 읽으므로 끝에서 닫는다.
    close, store.close = store.close, lambda: None
    with patch("opencrab.stores.factory.make_vector_store", return_value=store):
        yield store
    close()


def _parse_leading_json(output: str) -> dict:
    """Parse the first JSON object embedded in ``output``, ignoring any
    leading warning lines (e.g. the --apply/--dry-run reconciliation
    warnings) and trailing human-readable text (e.g. backfill-pack-id's
    dry-run hint line, printed directly after the JSON with no blank-line
    separator)."""
    brace = output.index("{")
    return json.JSONDecoder().raw_decode(output[brace:])[0]


def _write_pack_manifest(root: Path, pack_id: str, **fields) -> Path:
    stage = root / "packs" / pack_id / "stage"
    stage.mkdir(parents=True, exist_ok=True)
    manifest = {"pack_id": pack_id, **fields}
    path = stage / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


class TestInit:
    # init now also bootstraps a local user + token (#144), which touches the
    # SQL store at LOCAL_DATA_DIR -- these need cli_env (not just cwd
    # isolation) so they never reach the real default data dir.

    # --- Normal ---
    def test_fresh_dir_creates_env(self, cli_env, runner):
        with runner.isolated_filesystem():
            result = runner.invoke(main, ["init"])
            assert result.exit_code == 0
            assert Path(".env").exists()
            assert "Created" in result.output

    # --- Edge ---
    def test_existing_env_not_clobbered_without_force(self, cli_env, runner):
        with runner.isolated_filesystem():
            Path(".env").write_text("CUSTOM=1\n")
            result = runner.invoke(main, ["init"])
            assert result.exit_code == 0
            assert Path(".env").read_text() == "CUSTOM=1\n"
            assert "already exists" in result.output

    def test_force_overwrites_existing_env(self, cli_env, runner):
        with runner.isolated_filesystem():
            Path(".env").write_text("CUSTOM=1\n")
            result = runner.invoke(main, ["init", "--force"])
            assert result.exit_code == 0
            assert Path(".env").read_text() != "CUSTOM=1\n"
            assert "Created" in result.output


class TestInitBootstrap:
    """#144: 'opencrab init' bootstraps the local owner user + token once."""

    def test_bootstraps_local_user_and_prints_token_once(self, cli_env, runner):
        with runner.isolated_filesystem():
            result = runner.invoke(main, ["init"])
        assert result.exit_code == 0
        assert "Bootstrap token" in result.output
        assert "lc_" in result.output

        from opencrab.auth import list_users
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_sql_store

        sql = make_sql_store(get_settings())
        users = list_users(sql)
        assert len(users) == 1
        assert users[0]["is_local"] is True

    def test_second_run_is_idempotent(self, cli_env, runner):
        with runner.isolated_filesystem():
            first = runner.invoke(main, ["init"])
            assert first.exit_code == 0
            second = runner.invoke(main, ["init", "--force"])
        assert second.exit_code == 0
        assert "already bootstrapped" in second.output
        assert "Bootstrap token" not in second.output

        from opencrab.auth import list_users
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_sql_store

        sql = make_sql_store(get_settings())
        users = list_users(sql)
        assert len(users) == 1

    def test_init_fails_when_sql_store_unavailable(self, cli_env, runner):
        """3c: init must FAIL (non-zero) when the SQL store is unavailable,
        not silently skip the bootstrap and report success."""
        unavailable_sql = MagicMock()
        unavailable_sql.available = False

        with runner.isolated_filesystem():
            with patch(
                "opencrab.stores.factory.make_sql_store", return_value=unavailable_sql
            ):
                result = runner.invoke(main, ["init"])

        assert result.exit_code != 0
        assert "unavailable" in result.output.lower()

    def test_revoking_all_tokens_then_init_does_not_reissue(self, cli_env, runner):
        """Re-running init after revoking every token must not print a new
        token or create a second local user -- reissuing would silently
        undo an operator's deliberate revoke."""
        from opencrab.auth import list_tokens, list_users, revoke_token
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_sql_store

        with runner.isolated_filesystem():
            first = runner.invoke(main, ["init"])
            assert first.exit_code == 0

            sql = make_sql_store(get_settings())
            user_id = list_users(sql)[0]["user_id"]
            for t in list_tokens(sql, user_id):
                revoke_token(sql, t["token_id"])

            second = runner.invoke(main, ["init", "--force"])
            assert second.exit_code == 0
            assert "already bootstrapped" in second.output
            assert "Bootstrap token" not in second.output

            users = list_users(sql)
            assert len(users) == 1
            tokens_after = list_tokens(sql, user_id)
            assert len(tokens_after) == 1
            assert tokens_after[0]["revoked_at"] is not None

    def test_concurrent_init_race_lands_on_a_single_local_user(self, cli_env, runner):
        """3e: two concurrent inits both see "no local user" and both try
        to insert one. Simulated deterministically: seed a local user
        directly (the "winner"), then force this init's idempotency check
        to see None on its first read (as a real racer would) so it
        proceeds to insert and hits the real unique-index violation. cli.py
        must catch ONLY that violation and re-read (a fresh connection) to
        discover the winner's row -- not fail, not create a second one."""
        from opencrab.auth import bootstrap_local_user, get_local_user
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_sql_store

        with runner.isolated_filesystem():
            cfg = get_settings()
            sql = make_sql_store(cfg)
            winner_user_id, _ = bootstrap_local_user(sql)

            real_get_local_user = get_local_user
            calls = {"n": 0}

            def fake_get_local_user(s):
                calls["n"] += 1
                return None if calls["n"] == 1 else real_get_local_user(s)

            with patch("opencrab.auth.get_local_user", side_effect=fake_get_local_user):
                result = runner.invoke(main, ["init"])

        assert result.exit_code == 0
        assert "already bootstrapped" in result.output

        from opencrab.auth import list_users

        users = list_users(sql)
        assert len(users) == 1
        assert users[0]["user_id"] == winner_user_id


# ---------------------------------------------------------------------------
# user / token (#144)
# ---------------------------------------------------------------------------


class TestUserTokenCLI:
    # --- Normal ---
    def test_add_list_disable_user(self, cli_env, runner):
        add = runner.invoke(main, ["user", "add", "Alice"])
        assert add.exit_code == 0
        user_id = json.loads(add.output)["user_id"]

        listing = runner.invoke(main, ["user", "list"])
        assert listing.exit_code == 0
        assert user_id in listing.output

        disable = runner.invoke(main, ["user", "disable", user_id])
        assert disable.exit_code == 0
        assert "Disabled" in disable.output

    def test_issue_list_revoke_token(self, cli_env, runner):
        user_id = json.loads(runner.invoke(main, ["user", "add", "Bob"]).output)["user_id"]

        issued = runner.invoke(main, ["token", "issue", user_id, "--name", "cli-test"])
        assert issued.exit_code == 0
        assert "lc_" in issued.output

        listing = runner.invoke(main, ["token", "list", user_id])
        assert listing.exit_code == 0
        assert "cli-test" in listing.output
        assert "lc_" not in listing.output  # secret never listed

        from opencrab.auth import list_tokens
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_sql_store

        sql = make_sql_store(get_settings())
        token_id = list_tokens(sql, user_id)[0]["token_id"]

        revoked = runner.invoke(main, ["token", "revoke", token_id])
        assert revoked.exit_code == 0
        assert "Revoked" in revoked.output

    def test_user_disable_enable_round_trip(self, cli_env, runner):
        user_id = json.loads(runner.invoke(main, ["user", "add", "Carol"]).output)["user_id"]

        disable = runner.invoke(main, ["user", "disable", user_id])
        assert disable.exit_code == 0

        enable = runner.invoke(main, ["user", "enable", user_id])
        assert enable.exit_code == 0
        assert "Enabled" in enable.output

        # Both surfaces, because they can drift: the store says disabled is
        # False again, and `user list` -- the only way an operator actually
        # sees it -- reports the same.
        from opencrab.auth import list_users
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_sql_store

        sql = make_sql_store(get_settings())
        row = [u for u in list_users(sql) if u["user_id"] == user_id][0]
        assert row["disabled"] is False

        listing = runner.invoke(main, ["user", "list"])
        assert listing.exit_code == 0
        # `user list` renders a rich table (unlike `user add`, which emits
        # JSON), so assert on the row: this user is neither local nor
        # disabled, so its row must carry no "True" at all. Fails if either
        # flag column regresses.
        row_line = [ln for ln in listing.output.splitlines() if user_id in ln]
        assert len(row_line) == 1, listing.output
        assert "True" not in row_line[0], row_line[0]

    # --- Edge ---
    def test_disable_unknown_user_exits_nonzero(self, cli_env, runner):
        result = runner.invoke(main, ["user", "disable", "user_doesnotexist"])
        assert result.exit_code != 0
        assert "No such user" in result.output

    def test_enable_unknown_user_exits_nonzero(self, cli_env, runner):
        result = runner.invoke(main, ["user", "enable", "user_doesnotexist"])
        assert result.exit_code != 0
        assert "No such user" in result.output

    # --- Error: 3g CLI error surfacing for the new auth.py exceptions ---
    def test_token_issue_unknown_user_clear_error_no_traceback(self, cli_env, runner):
        result = runner.invoke(main, ["token", "issue", "user_doesnotexist"])
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert "Could not issue token" in result.output

    def test_token_issue_disabled_user_clear_error_no_traceback(self, cli_env, runner):
        user_id = json.loads(runner.invoke(main, ["user", "add", "Dana"]).output)["user_id"]
        runner.invoke(main, ["user", "disable", user_id])

        result = runner.invoke(main, ["token", "issue", user_id])
        assert result.exit_code != 0
        assert "Traceback" not in result.output
        assert "Could not issue token" in result.output


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _status_locations(output: str) -> dict[str, str]:
    """상태 표의 저장소 이름과 위치를 읽는다."""
    rows = [[cell.strip() for cell in line.split("│")] for line in output.splitlines()]
    return {cells[1]: cells[2] for cells in rows if len(cells) == 5}


class TestStatus:
    # --- Normal ---
    def test_fresh_local_dir_reports_ok_for_all_stores(self, cli_env, runner):
        """Fresh LOCAL_DATA_DIR: graph/vector/docs/sql/billing are all local-
        SQLite backed and self-create on first use, so all five must report
        OK. billing_events lives in its own file (billing.db, issue #105) so
        it gets its own row alongside the other four."""
        result = runner.invoke(main, ["status"])
        assert result.exit_code == 0
        assert "STORAGE_MODE=sqlite" in result.output
        assert "UNAVAILABLE" not in result.output
        assert "Billing" in result.output
        assert result.output.count("OK") == 5

    @pytest.mark.parametrize("outside", [False, True], ids=["default", "absolute_vector_file"])
    def test_each_row_shows_the_file_that_the_store_uses(self, cli_env, runner, monkeypatch, tmp_path, outside):
        """#773: VECTOR_DB_FILE이 절대 경로이면 데이터 폴더 밖의 그 파일을 쓴다. 표도 같은 자리를 보인다."""
        from opencrab.config import get_settings

        data = get_settings().local_data_dir
        vectors = f"{data}/vectors.db"
        if outside:
            vectors = str(tmp_path / "[elsewhere].db")
            monkeypatch.setenv("VECTOR_DB_FILE", vectors)
        monkeypatch.setenv("COLUMNS", "400")
        get_settings.cache_clear()
        result = runner.invoke(main, ["status"])
        get_settings.cache_clear()
        assert result.exit_code == 0, result.output
        assert _status_locations(result.output) == {
            "Graph (SQLite)": f"{data}/graph.db",
            "Vector (sqlite-vec)": vectors,
            "Docs (SQLite)": f"{data}/doc_store.db",
            "SQL (SQLite)": f"{data}/opencrab.db",
            "Billing (SQLite)": f"{data}/billing.db",
        }
        assert os.path.exists(vectors)

    def test_old_mode_name_local_starts_without_a_setting_change(self, cli_env, runner, monkeypatch):
        """#773: 옛 이름 local을 적은 배포가 설정을 고치지 않고 같은 저장소를 연다."""
        from opencrab.config import get_settings

        monkeypatch.setenv("STORAGE_MODE", "local")
        get_settings.cache_clear()
        result = runner.invoke(main, ["status"])
        assert result.exit_code == 0
        assert "STORAGE_MODE=sqlite" in result.output
        assert "UNAVAILABLE" not in result.output

    @pytest.mark.parametrize(
        ("url", "shown"),
        [
            ("postgresql://someone:hush@db.invalid:5432/crab", "postgresql://someone:***@db.invalid:5432/crab"),
            ("postgresql://someone:hu#sh@db.invalid:5432/crab", "[redacted URL]"),
        ],
        ids=["plain", "hidden_whole"],
    )
    def test_pg_mode_names_postgresql_and_hides_the_password(self, runner, monkeypatch, url, shown):
        """#773: 표가 실제 백엔드와 위치를 보인다. 전에는 pg 모드도 SQLite 파일 경로로 표시했다."""
        from opencrab.config import get_settings

        monkeypatch.setenv("STORAGE_MODE", "pg")
        monkeypatch.setenv("POSTGRES_URL", url)
        monkeypatch.setenv("COLUMNS", "300")
        get_settings.cache_clear()
        up = MagicMock(available=True)
        up.ping.return_value = True
        with (
            patch("opencrab.cli._make_stores", return_value=MagicMock(sql=up)),
            patch("opencrab.cli._optional_store", return_value=up),
        ):
            result = runner.invoke(main, ["status"])
        get_settings.cache_clear()
        assert result.exit_code == 0, result.output
        labels = ("Graph (PostgreSQL)", "Vector (pgvector)", "Docs (PostgreSQL)", "SQL (PostgreSQL)")
        assert _status_locations(result.output) == dict.fromkeys(labels, shown)
        assert f"storage at: {shown}" in result.output
        assert "hush" not in result.output and "hu#sh" not in result.output

    # --- Error ---
    def test_billing_store_unavailable_is_reported_not_swallowed(self, cli_env, runner):
        """issue #105 codex follow-up: billing.db can fail independently of
        the main SQL store now that it's a separate file (corrupt file, a
        permission problem specific to that one path). Before this fix,
        `status` never looked at the billing store at all, so it could
        report every configured store healthy while billing_events was
        completely dead. Pin that an unavailable billing store shows up."""
        from unittest.mock import MagicMock

        broken_billing_store = MagicMock()
        broken_billing_store.available = False

        with patch("opencrab.stores.factory.make_billing_sql_store", return_value=broken_billing_store):
            result = runner.invoke(main, ["status"])

        assert result.exit_code == 0
        assert "Billing" in result.output
        assert "UNAVAILABLE" in result.output

    def test_billing_table_creation_failure_is_reported(self, cli_env, runner):
        """Narrower than the connection-level case above: the billing store
        itself connects fine (available=True) but BillingHooks couldn't
        create billing_events (e.g. disk full, a permissions problem on
        CREATE TABLE specifically). This must be distinguishable from a
        healthy store, not silently reported as OK."""
        from unittest.mock import MagicMock

        store_that_connects_but_cant_create_tables = MagicMock()
        store_that_connects_but_cant_create_tables.available = True
        store_that_connects_but_cant_create_tables._engine.begin.side_effect = RuntimeError("disk full")

        with patch(
            "opencrab.stores.factory.make_billing_sql_store",
            return_value=store_that_connects_but_cant_create_tables,
        ):
            result = runner.invoke(main, ["status"])

        assert result.exit_code == 0
        # Rich wraps the status cell across lines at narrow widths and
        # re-draws box-border characters on the continuation line, so check
        # each word rather than one contiguous phrase.
        assert "Billing" in result.output
        assert "UNAVAILABLE" in result.output
        assert "table" in result.output
        assert "creation failed" in result.output


# ---------------------------------------------------------------------------
# ingest
# ---------------------------------------------------------------------------


class TestIngest:
    # --- Normal ---
    def test_ingest_directory_writes_vector_and_reports_count(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        (src_dir / "a.txt").write_text("hello world")
        (src_dir / "b.md").write_text("second doc")
        (src_dir / "skip.bin").write_text("ignored extension")

        result = runner.invoke(main, ["ingest", str(src_dir), "-e", ".txt,.md"])

        assert result.exit_code == 0
        assert "Ingested 2/2 files." in result.output
        # #194: first ingest into a ready pack without anchor (default pack)
        # auto-creates dataset:{pack_id} anchor, which is also vectorized
        assert mock_vector_store.count() == 3

    # --- Error ---
    def test_ingest_missing_path_exits_nonzero_no_traceback(self, cli_env, src_dir, runner):
        result = runner.invoke(main, ["ingest", str(src_dir / "does-not-exist")])
        assert result.exit_code != 0
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output

    # --- Edge ---
    def test_ingest_single_file_path_is_accepted(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        """A single file (not a directory) is a plausible PATH argument
        (click.Path(exists=True) allows file_okay+dir_okay by default) and
        must be ingested directly rather than crash trying to iterdir() a
        file — reproduced as NotADirectoryError before the fix."""
        f = src_dir / "solo.txt"
        f.write_text("single file content")

        result = runner.invoke(main, ["ingest", str(f)])

        assert result.exit_code == 0
        assert result.exception is None
        assert "Ingested 1/1 files." in result.output
        # #194: +1 for auto-created anchor on first ingest into default pack
        assert mock_vector_store.count() == 2

    def test_ingest_pack_id_inferred_from_path(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        from opencrab.config import get_settings
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.factory import make_sql_store

        create_pack(make_sql_store(get_settings()), bootstrapped, "demo-pack")

        pack_dir = src_dir / "packs" / "demo-pack" / "stage"
        pack_dir.mkdir(parents=True)
        (pack_dir / "doc.txt").write_text("packed content")

        result = runner.invoke(main, ["ingest", str(pack_dir)])

        assert result.exit_code == 0
        assert "pack=demo-pack" in result.output

    # --- Error (#189) ---
    def test_ingest_partial_failure_exits_nonzero_and_keeps_successful_file(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        """#189: one file failing to read must not leave the process exit
        code at 0 -- a caller checking only the exit code has no way to see
        that "Ingested 1/2 files." meant a real failure. The file that DID
        succeed must still land (a partial failure must not be treated as
        a reason to also discard what already worked)."""
        (src_dir / "ok.txt").write_text("good content")
        (src_dir / "bad.txt").write_text("unreadable content")

        real_read_bytes = Path.read_bytes

        def flaky_read_bytes(self, *args, **kwargs):
            if self.name == "bad.txt":
                raise OSError("simulated read failure")
            return real_read_bytes(self, *args, **kwargs)

        with patch.object(Path, "read_bytes", flaky_read_bytes):
            result = runner.invoke(main, ["ingest", str(src_dir), "-e", ".txt"])

        assert result.exit_code != 0
        assert "Ingested 1/2 files." in result.output
        assert "FAIL" in result.output
        # #194: +1 for auto-created anchor on first ingest into default pack
        assert mock_vector_store.count() == 2

    def test_ingest_write_source_failure_exits_nonzero(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        """#189 sibling path: write_source reporting a failed receipt (#158
        contract -- failures are reported, not raised) must also surface as
        a non-zero exit, the same as an exception raised directly in the
        loop."""
        (src_dir / "doc.txt").write_text("content")

        with patch(
            "opencrab.pack.source_writer.write_source",
            return_value={"stores": {"documents": "error: simulated", "vector": "ok"}},
        ):
            result = runner.invoke(main, ["ingest", str(src_dir), "-e", ".txt"])

        assert result.exit_code != 0
        assert "Ingested 0/1 files." in result.output

    # --- Edge (#189) ---
    def test_ingest_empty_files_only_still_exits_zero(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        """빈 파일은 건너뛴 까닭을 알리고 실패로 세지 않는다."""
        (src_dir / "empty.txt").write_text("")

        result = runner.invoke(main, ["ingest", str(src_dir), "-e", ".txt"])

        assert result.exit_code == 0
        assert "Ingested 0/1 files." in result.output
        assert "Skipped empty file: empty.txt" in result.output

    # --- Data directory guard (#520) ---
    def test_ingest_skips_files_under_data_dir(
        self, bootstrapped, cli_env, runner, mock_vector_store
    ):
        """#520: a pipeline stages its output under the data directory and
        calls `ingest -r` on the staging tree. The absolute path becomes the
        document id, so every output file turned into a document node. Files
        under the data directory are refused. The exit code stays 0 so a
        caller that checks it keeps running."""
        stage = cli_env / "pack-x" / "stage" / "run-1"
        stage.mkdir(parents=True)
        (stage / "records.jsonl").write_text('{"id": 1}')
        (stage / "README.md").write_text("pipeline output")

        result = runner.invoke(main, ["ingest", str(stage), "-r", "-e", ".md,.jsonl"])

        assert result.exit_code == 0
        assert "Skipped 2 file(s) under the data directory" in result.output
        assert "Ingested" not in result.output
        assert mock_vector_store.count() == 0
        from opencrab.config import get_settings
        from opencrab.stores.factory import make_doc_store

        assert make_doc_store(get_settings()).list_sources(limit=10) == []

    def test_ingest_data_dir_guard_keeps_outside_files(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        """The refusal is per file: a file outside the data directory in the
        same walk is still ingested. A symlink that points into the data
        directory is judged by its resolved path."""
        (src_dir / "ok.txt").write_text("outside content")
        inside = cli_env / "inside.txt"
        inside.write_text("store-side content")
        (src_dir / "link.txt").symlink_to(inside)

        result = runner.invoke(main, ["ingest", str(src_dir), "-e", ".txt"])

        assert result.exit_code == 0
        assert "Skipped 1 file(s) under the data directory" in result.output
        assert "Ingested 1/1 files." in result.output

    def test_ingest_single_file_under_data_dir_is_skipped(
        self, bootstrapped, cli_env, runner, mock_vector_store
    ):
        f = cli_env / "solo.txt"
        f.write_text("single file content")

        result = runner.invoke(main, ["ingest", str(f)])

        assert result.exit_code == 0
        assert "Skipped 1 file(s) under the data directory" in result.output
        assert mock_vector_store.count() == 0


# ---------------------------------------------------------------------------
# query
# ---------------------------------------------------------------------------


class TestQuery:
    # --- Normal ---
    def test_human_output_no_results_on_empty_store(
        self, bootstrapped, cli_env, runner, mock_vector_store
    ):
        result = runner.invoke(main, ["query", "anything at all"])
        assert result.exit_code == 0
        assert "No results found." in result.output

    def test_human_output_finds_ingested_result(
        self, bootstrapped, cli_env, src_dir, runner, mock_vector_store
    ):
        # #147: reads are scoped to packs the caller owns/may read (DESIGN.md
        # §3.2/§3.10, invariant 5) -- a pack-less ingest ("effective_pack"
        # None, per opencrab/cli.py::ingest) is now invisible to every read
        # scope, including the ingester's own, until #148 assigns write
        # ownership. To keep exercising "ingest then find it via query" (the
        # thing this test is actually about) rather than the now-orthogonal
        # "unpackaged data is invisible" behaviour, ingest into a pack the
        # bootstrapped principal owns.
        from opencrab.config import get_settings
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.factory import make_sql_store

        create_pack(make_sql_store(get_settings()), bootstrapped, "pack-a", title="Pack A")
        (src_dir / "doc.txt").write_text("the quick brown fox jumps")
        assert runner.invoke(
            main, ["ingest", str(src_dir / "doc.txt"), "--pack-id", "pack-a"]
        ).exit_code == 0

        result = runner.invoke(main, ["query", "the quick brown fox jumps"])
        assert result.exit_code == 0
        # #194: ingest auto-creates dataset:pack-a anchor, which is also
        # vectorized and may be returned as a second hit alongside the doc
        assert "Found " in result.output and "pack=pack-a" in result.output
        # At least the ingested doc must be found; anchor may be an extra hit
        assert "Found 1 result(s)" in result.output or "Found 2 result(s)" in result.output

    # --- Edge: three output formats / legacy shape contract ---
    def test_legacy_json_output_is_a_bare_list(
        self, bootstrapped, cli_env, runner, mock_vector_store
    ):
        """Contract per code comment (cli.py ~496): --json-output alone must
        stay a bare JSON list (legacy shape), never wrapped in an envelope."""
        result = runner.invoke(main, ["query", "zzz no match", "--json-output"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert isinstance(parsed, list)
        assert parsed == []

    def test_json_envelope_shape(self, bootstrapped, cli_env, runner, mock_vector_store):
        result = runner.invoke(main, ["query", "zzz no match", "--json-envelope"])
        assert result.exit_code == 0
        envelope = json.loads(result.output)
        assert set(envelope.keys()) == {
            "question",
            "spaces_filter",
            "pack_filter",
            "selected_packs",
            "total",
            "results",
        }
        assert envelope["total"] == 0

    @staticmethod
    def _run_flow_cell(bootstrapped, runner, mock_vector_store, monkeypatch, cell, flag):
        """Run the real CLI query over controlled storage legs for one cell."""
        from opencrab import cli as cli_module
        from opencrab.config import get_settings
        from opencrab.ontology.query import HybridQuery
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.factory import make_sql_store
        from tests import _issue516_flow as flow

        spec = flow.cell_spec(cell)
        create_pack(make_sql_store(get_settings()), bootstrapped, "pack-a", title="Pack A")
        stores = cli_module._make_stores(
            get_settings(), graph=True, vector=True, doc=True, sql=True
        )
        assert stores.doc.supports_keyword
        flow.seed_source_rows(stores.doc, "pack-a", ["fx:1"], spec["source"])
        flow.install_vector_leg(mock_vector_store, monkeypatch, "pack-a", ["fx:1"], spec["vector"], lost_row=spec["transformed"])

        recorded = []
        original = HybridQuery.query

        def recording_query(self, *args, **kwargs):
            outcome = original(self, *args, **kwargs)
            recorded.append(outcome)
            return outcome

        monkeypatch.setattr(HybridQuery, "query", recording_query)
        result = runner.invoke(main, ["query", flow.NEEDLE, "--pack-id", "pack-a", flag])
        assert result.exit_code == 0, result.output
        # The real rerank output is asserted before any surface is inspected.
        assert len(recorded) == 1
        flow.assert_pre_surface(recorded[0], cell, folded=False)
        return json.loads(result.stdout), len(result.stdout.encode("utf-8"))

    @pytest.mark.parametrize("cell", _flow.CELLS)
    def test_legacy_json_pre_cap_flow_no_private_fields(
        self, bootstrapped, cli_env, runner, mock_vector_store, monkeypatch, cell
    ):
        from opencrab.services import result_caps
        from tests import _issue516_flow as flow

        items, size = self._run_flow_cell(
            bootstrapped, runner, mock_vector_store, monkeypatch, cell, "--json-output"
        )
        assert isinstance(items, list) and len(items) == 1
        flow.assert_public_cell(items[0], cell)
        assert size <= result_caps.QUERY_RESPONSE_CHAR_BUDGET

    @pytest.mark.parametrize("cell", _flow.CELLS)
    def test_envelope_json_pre_cap_flow_no_private_fields(
        self, bootstrapped, cli_env, runner, mock_vector_store, monkeypatch, cell
    ):
        from opencrab.services import result_caps
        from tests import _issue516_flow as flow

        envelope, size = self._run_flow_cell(
            bootstrapped, runner, mock_vector_store, monkeypatch, cell, "--json-envelope"
        )
        assert envelope["total"] == 1 and len(envelope["results"]) == 1
        flow.assert_public_cell(envelope["results"][0], cell)
        assert flow.find_reserved(envelope) == []
        assert size <= result_caps.QUERY_RESPONSE_CHAR_BUDGET

    @pytest.mark.parametrize("limit", ["0", "-1", "1.0", "abc"])
    def test_invalid_limit_is_rejected_before_stores(
        self, bootstrapped, cli_env, runner, monkeypatch, limit
    ):
        from opencrab import cli

        stores = MagicMock()
        monkeypatch.setattr(cli, "_make_stores", stores)
        result = runner.invoke(main, ["query", "q", "--limit", limit])
        assert result.exit_code == 2
        assert "Invalid value for '--limit'" in result.output
        stores.assert_not_called()

    @pytest.mark.parametrize("limit", [1, 26])
    def test_positive_limit_reaches_hybrid(
        self, bootstrapped, cli_env, runner, mock_vector_store, monkeypatch, limit
    ):
        from opencrab.ontology.query import HybridQuery, QueryOutcome

        hybrid_query = MagicMock(return_value=QueryOutcome([], []))
        monkeypatch.setattr(HybridQuery, "query", hybrid_query)
        result = runner.invoke(main, ["query", "q", "--limit", str(limit)])
        assert result.exit_code == 0, result.output
        assert hybrid_query.call_args.kwargs["limit"] == limit

    def test_negative_offset_is_rejected(self, bootstrapped, cli_env, runner, mock_vector_store):
        result = runner.invoke(main, ["query", "zzz", "--offset", "-1"])
        assert result.exit_code == 2
        assert "Invalid value for '--offset'" in result.output

    def test_legacy_json_output_escapes_lone_surrogate(
        self, bootstrapped, cli_env, runner, mock_vector_store, monkeypatch
    ):
        from opencrab.ontology.query import HybridQuery, QueryOutcome, QueryResult

        monkeypatch.setattr(
            HybridQuery,
            "query",
            lambda _self, **_kwargs: QueryOutcome(
                [QueryResult("vector", "n1", 1.0, chr(0xD800), {"pack_id": "p"})], []
            ),
        )
        result = runner.invoke(main, ["query", "zzz", "--json-output"])
        assert result.exit_code == 0
        assert "\\ud800" in result.output
        assert json.loads(result.output)[0]["text"] == chr(0xD800)

    def test_json_envelope_takes_priority_over_json_output(
        self, bootstrapped, cli_env, runner, mock_vector_store
    ):
        """When both flags are given, --json-envelope wins (envelope dict,
        not a bare list) per the ``if json_output and not json_envelope``
        guard — documenting the precedence as intentional, not a bug."""
        result = runner.invoke(
            main, ["query", "zzz", "--json-output", "--json-envelope"]
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert isinstance(parsed, dict)
        assert "results" in parsed

    def test_json_output_stays_pure_even_when_a_coverage_warning_fires(
        self, bootstrapped, cli_env, runner, mock_vector_store, monkeypatch
    ):
        """A warning in outcome.warnings is a diagnostic for a human and is
        routed to stderr (cli.py's query command, err=True) so a machine
        parsing --json-output/--json-envelope's stdout never has to skip
        over it. This pins that routing under a warning guaranteed to fire,
        instead of relying on the coverage-warning's own trigger condition
        (#398 narrows that condition) to happen to stay silent."""
        from opencrab.ontology.query import HybridQuery, QueryOutcome

        original_query = HybridQuery.query

        def fake_query(self, *args, **kwargs):
            outcome = original_query(self, *args, **kwargs)
            return QueryOutcome(
                results=outcome.results,
                warnings=[*outcome.warnings, "BM25 coverage total unknown"],
            )

        monkeypatch.setattr(HybridQuery, "query", fake_query)

        result = runner.invoke(main, ["query", "zzz no match", "--json-envelope"])
        assert result.exit_code == 0
        assert "warning: BM25 coverage total unknown" in result.stderr
        envelope = json.loads(result.stdout)
        assert envelope["total"] == 0

    def test_legacy_json_output_stays_pure_even_when_a_coverage_warning_fires(
        self, bootstrapped, cli_env, runner, mock_vector_store, monkeypatch
    ):
        """Same property as the envelope-mode sibling above, for the legacy
        bare-list --json-output shape."""
        from opencrab.ontology.query import HybridQuery, QueryOutcome

        original_query = HybridQuery.query

        def fake_query(self, *args, **kwargs):
            outcome = original_query(self, *args, **kwargs)
            return QueryOutcome(
                results=outcome.results,
                warnings=[*outcome.warnings, "BM25 coverage total unknown"],
            )

        monkeypatch.setattr(HybridQuery, "query", fake_query)

        result = runner.invoke(main, ["query", "zzz no match", "--json-output"])
        assert result.exit_code == 0
        assert "warning: BM25 coverage total unknown" in result.stderr
        parsed = json.loads(result.stdout)
        assert parsed == []


# ---------------------------------------------------------------------------
# manifest
# ---------------------------------------------------------------------------


class TestManifest:
    # --- Normal ---
    def test_human_output_renders_panel(self, runner):
        result = runner.invoke(main, ["manifest"])
        assert result.exit_code == 0
        assert "MetaOntology OS Grammar" in result.output

    def test_json_output_has_grammar_keys(self, runner):
        result = runner.invoke(main, ["manifest", "--json-output"])
        assert result.exit_code == 0
        grammar = json.loads(result.output)
        assert {"spaces", "meta_edges", "impact_categories"} <= grammar.keys()
        assert "rebac" not in grammar


# ---------------------------------------------------------------------------
# packs list / show
# ---------------------------------------------------------------------------


class TestPacksListShow:
    # --- Normal ---
    def test_list_shows_registered_packs(self, bootstrapped, cli_env, runner):
        _write_pack_manifest(
            cli_env, "demo-pack", title="Demo Pack", version="1.0.0",
            counts={"nodes": 3, "edges": 2},
        )
        # #147: `packs list` now filters the on-disk manifest registry down
        # to the caller's readable scope, so writing the manifest alone is
        # no longer sufficient -- the bootstrapped principal must also own
        # this pack_id in the `packs` ownership registry, or it is filtered
        # out exactly like someone else's private pack would be.
        from opencrab.config import get_settings
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.factory import make_sql_store

        sql = make_sql_store(get_settings())
        create_pack(sql, bootstrapped, "demo-pack", title="Demo Pack")

        result = runner.invoke(main, ["packs", "list"])
        assert result.exit_code == 0
        assert "demo-pack" in result.output
        assert "Demo Pack" in result.output

    def test_show_prints_manifest_json(self, bootstrapped, cli_env, runner):
        _write_pack_manifest(
            cli_env, "demo-pack", title="Demo Pack", version="1.0.0",
        )
        # #147: `packs show` treats a pack outside the caller's scope the
        # same as a nonexistent one, so the bootstrapped principal must own
        # this pack_id for the show to succeed.
        from opencrab.config import get_settings
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.factory import make_sql_store

        sql = make_sql_store(get_settings())
        create_pack(sql, bootstrapped, "demo-pack", title="Demo Pack")

        result = runner.invoke(main, ["packs", "show", "demo-pack"])
        assert result.exit_code == 0
        info = json.loads(result.output)
        assert info["pack_id"] == "demo-pack"
        assert info["title"] == "Demo Pack"

    # --- Edge ---
    def test_list_shows_the_default_pack_without_a_manifest(self, bootstrapped, cli_env, runner):
        """#1057: 매니페스트가 하나도 없어도 등록부의 팩은 나온다."""
        result = runner.invoke(main, ["packs", "list"])
        assert result.exit_code == 0
        assert ": is_owner=true created_at=" in result.output

    # --- Error ---
    def test_show_unknown_pack_id_exits_nonzero(self, bootstrapped, cli_env, runner):
        result = runner.invoke(main, ["packs", "show", "nonexistent-pack"])
        assert result.exit_code != 0
        assert "not found" in result.output


# ---------------------------------------------------------------------------
# packs backfill-pack-id
# ---------------------------------------------------------------------------


def _seed_graph(db_path: Path) -> None:
    from opencrab.stores.local_graph_store import LocalGraphStore

    store = LocalGraphStore(db_path=str(db_path))
    # inferable from source_path
    store.upsert_node("Agent", "n-inferable", {"source_path": "/data/packs/pack-a/x.md"})
    # not inferable, no --assume-pack-id given -> skipped
    store.upsert_node("Agent", "n-unresolvable", {"note": "no path hint"})
    # already has a pack_id -> must be left untouched
    store.upsert_node("Agent", "n-already-set", {"pack_id": "existing-pack"})
    store.upsert_node("Project", "p-inferable", {"pack_id": "existing-pack"})
    store.upsert_edge(
        "Agent", "n-inferable", "owns", "Project", "p-inferable",
        {"source_path": "/data/packs/pack-a/y.md"},
    )
    store.close()


class TestPacksBackfillPackId:
    # --- Normal ---
    def test_dry_run_default_infers_but_does_not_write(self, cli_env, runner):
        db_path = cli_env / "graph.db"
        _seed_graph(db_path)

        result = runner.invoke(main, ["packs", "backfill-pack-id"])
        assert result.exit_code == 0
        summary = _parse_leading_json(result.output)
        assert summary["dry_run"] is True
        assert summary["nodes_inferred"] == 1
        assert summary["nodes_skipped"] == 1  # n-unresolvable, no assume flag
        assert summary["edges_inferred"] == 1

        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_id='n-inferable'"
        ).fetchone()
        assert "pack_id" not in json.loads(row[0])

    @pytest.mark.parametrize("registry", ["empty", "absent", "unreadable"])
    def test_apply_persists_inferred_pack_id(self, cli_env, runner, registry):
        db_path = cli_env / "graph.db"
        _seed_graph(db_path)
        path = cli_env / "opencrab.db"
        if registry == "absent":
            path.unlink()
        elif registry == "unreadable":
            path.write_bytes(b"not a database")

        result = runner.invoke(main, ["packs", "backfill-pack-id", "--apply"])
        if registry == "unreadable":
            assert result.exit_code == 1 and "등록부를 확인하지 못해" in result.output
            assert "pack_id" not in _node_props(db_path, "n-inferable")
            return
        if registry == "absent":
            assert not path.exists()
        assert result.exit_code == 0, result.output
        summary = json.loads(result.output.strip())
        assert summary["dry_run"] is False

        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_id='n-inferable'"
        ).fetchone()
        assert json.loads(row[0])["pack_id"] == "pack-a"
        already_set = conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_id='n-already-set'"
        ).fetchone()
        assert json.loads(already_set[0])["pack_id"] == "existing-pack"

    # --- Error ---
    def test_missing_graph_db_exits_nonzero(self, cli_env, runner):
        (cli_env / "graph.db").unlink()
        result = runner.invoke(main, ["packs", "backfill-pack-id"])
        assert result.exit_code != 0
        assert "not found" in result.output

    # --- Edge: idempotency ---
    def test_apply_is_idempotent_on_second_run(self, cli_env, runner):
        db_path = cli_env / "graph.db"
        _seed_graph(db_path)
        runner.invoke(main, ["packs", "backfill-pack-id", "--apply"])

        result = runner.invoke(main, ["packs", "backfill-pack-id", "--apply"])
        summary = json.loads(result.output.strip())
        # Second run: everything that could be inferred already has a
        # pack_id, so nothing is (re-)inferred/assumed; only the
        # never-inferable node is skipped again.
        assert summary["nodes_inferred"] == 0
        assert summary["edges_inferred"] == 0
        assert summary["nodes_skipped"] == 1

    # --- Edge: assume-pack-id escape hatch ---
    def test_assume_pack_id_fills_unresolvable_entries(self, cli_env, runner):
        db_path = cli_env / "graph.db"
        _seed_graph(db_path)

        result = runner.invoke(
            main,
            ["packs", "backfill-pack-id", "--apply", "--assume-pack-id", "fallback-pack"],
        )
        summary = json.loads(result.output.strip())
        assert summary["nodes_assumed"] == 1
        assert summary["nodes_skipped"] == 0

        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_id='n-unresolvable'"
        ).fetchone()
        assert json.loads(row[0])["pack_id"] == "fallback-pack"

    # --- Edge: three-way dry-run/apply reconciliation (bug found + fixed) ---
    @pytest.mark.parametrize(
        "cli_args,expected_dry_run",
        [
            ([], True),  # neither flag -> default dry-run
            (["--apply"], False),  # --apply alone -> real run
            (["--dry-run"], True),  # --dry-run alone -> stays dry-run
            (["--no-dry-run"], True),  # --no-dry-run w/o --apply -> refuse, stay dry-run (safety net)
            (["--apply", "--dry-run"], True),  # contradictory -> honour --dry-run
            (["--apply", "--no-dry-run"], False),  # both explicit "do it" -> real run
        ],
    )
    def test_dry_run_apply_three_way_reconciliation(
        self, cli_env, runner, cli_args, expected_dry_run
    ):
        """Every (--apply, --dry-run/--no-dry-run) combination must resolve to
        an unambiguous dry_run value. ``--apply --no-dry-run`` — the most
        explicit "really do it" combination a user can type — used to fall
        through all three elif branches untouched and silently stay in
        dry-run with no properties written and no warning printed at all.
        Fixed by adding an explicit ``apply_changes and dry_run is False``
        branch in cli.py's packs_backfill_pack_id."""
        db_path = cli_env / "graph.db"
        _seed_graph(db_path)

        result = runner.invoke(main, ["packs", "backfill-pack-id", *cli_args])
        assert result.exit_code == 0
        summary = _parse_leading_json(result.output)
        assert summary["dry_run"] is expected_dry_run

        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_id='n-inferable'"
        ).fetchone()
        wrote_pack_id = "pack_id" in json.loads(row[0])
        assert wrote_pack_id is (not expected_dry_run)


def _graph_snapshot(db_path: Path) -> list:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return [
            conn.execute("SELECT node_id, properties FROM graph_nodes ORDER BY node_id").fetchall(),
            conn.execute(
                "SELECT from_id, relation, to_id, properties FROM graph_edges "
                "ORDER BY from_id, relation, to_id"
            ).fetchall(),
        ]
    finally:
        conn.close()


def _node_props(db_path: Path, node_id: str) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT properties FROM graph_nodes WHERE node_id=?", (node_id,)
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0])


class TestPacksBackfillPackIdWriteLock:
    """#630: ``--apply`` holds write.lock from the plan through the write.

    The other holder is a thread of this process. ``file_lock`` blocks other
    threads of the same process, as in
    ``tests/test_store_bootstrap_lock_timeout_578.py``.
    """

    def test_apply_does_not_write_inside_another_holders_lock(
        self, cli_env, runner, monkeypatch
    ):
        """Once the command has its graph store, no other writer can take
        write.lock until the write is done."""
        import opencrab.stores.factory as factory
        from opencrab.locking import file_lock

        db_path = cli_env / "graph.db"
        _seed_graph(db_path)
        real_make = factory.make_graph_store
        decided = threading.Event()
        cli_done = threading.Event()
        seen: dict[str, object] = {}

        def contender() -> None:
            # timeout=0 tries once: a free lock is taken, a held lock is not.
            try:
                with file_lock("write.lock", str(cli_env), timeout=0):
                    seen["before"] = _graph_snapshot(db_path)
                    seen["first_try"] = "acquired"
                    decided.set()
                    cli_done.wait(timeout=30)
                    seen["after"] = _graph_snapshot(db_path)
            except TimeoutError:
                seen["first_try"] = "blocked"
                decided.set()

        thread = threading.Thread(target=contender, daemon=True)

        def make_then_contend(cfg):
            store = real_make(cfg)
            thread.start()
            assert decided.wait(timeout=10)
            return store

        monkeypatch.setattr(factory, "make_graph_store", make_then_contend)
        try:
            result = runner.invoke(main, ["packs", "backfill-pack-id", "--apply"])
        finally:
            cli_done.set()
            thread.join(timeout=30)

        assert result.exit_code == 0, result.output
        assert seen["first_try"] == "blocked", (
            "another writer took write.lock while the command held its graph store; "
            f"graph changed under that hold: {seen.get('before') != seen.get('after')}"
        )
        assert _node_props(db_path, "n-inferable")["pack_id"] == "pack-a"

    def test_apply_waits_and_plans_after_the_holder_releases(
        self, cli_env, runner, monkeypatch
    ):
        """A holder that changes the graph and then releases must not leave
        the command with a plan made before that change."""
        import opencrab.locking as locking
        import opencrab.ontology.pack_provenance as provenance
        from opencrab.locking import file_lock
        from opencrab.stores.local_graph_store import LocalGraphStore

        db_path = cli_env / "graph.db"
        _seed_graph(db_path)
        main_thread = threading.get_ident()
        order: list[str] = []
        moved = threading.Event()
        real_inspect = provenance.inspect_pack_ids
        real_write_lock = locking.write_lock

        def inspect_and_signal(*args, **kwargs):
            plan = real_inspect(*args, **kwargs)
            order.append("planned")
            moved.set()
            return plan

        def write_lock_and_signal(*args, **kwargs):
            # Only the command's thread. The holder's own store bootstrap
            # also calls write_lock.
            if threading.get_ident() == main_thread:
                order.append("lock")
                moved.set()
            return real_write_lock(*args, **kwargs)

        monkeypatch.setattr(provenance, "inspect_pack_ids", inspect_and_signal)
        monkeypatch.setattr(locking, "write_lock", write_lock_and_signal)
        holding = threading.Event()
        holder_saw_move: list[bool] = []

        def holder() -> None:
            with file_lock("write.lock", str(cli_env), timeout=30):
                holding.set()
                # Change the graph after the command's first step: a plan, or
                # a request for write.lock.
                holder_saw_move.append(moved.wait(timeout=30))
                store = LocalGraphStore(db_path=str(db_path))
                store.upsert_node("Agent", "n-late", {"source_path": "/data/packs/pack-b/z.md"})
                store.close()

        thread = threading.Thread(target=holder, daemon=True)
        thread.start()
        assert holding.wait(timeout=10)
        try:
            result = runner.invoke(main, ["packs", "backfill-pack-id", "--apply"])
        finally:
            thread.join(timeout=30)

        assert holder_saw_move == [True]
        assert order[0] == "lock", order
        assert result.exit_code == 0, result.output
        assert _node_props(db_path, "n-late")["pack_id"] == "pack-b"
        assert _node_props(db_path, "n-inferable")["pack_id"] == "pack-a"

    def test_apply_times_out_with_an_operator_message(self, cli_env, runner, monkeypatch):
        from opencrab.config import get_settings
        from tests.test_store_bootstrap_lock_timeout_578 import _Holder

        db_path = cli_env / "graph.db"
        _seed_graph(db_path)
        before = _graph_snapshot(db_path)
        monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.3")
        get_settings.cache_clear()

        with _Holder(str(cli_env)) as holder:
            result = runner.invoke(main, ["packs", "backfill-pack-id", "--apply"])
            holder_alive = holder.alive()

        assert holder_alive
        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        # Rich folds a long path across lines. Join the lines before matching.
        unfolded = result.output.replace("\n", "")
        assert "write.lock" in unfolded
        assert "timed out after" in " ".join(result.output.split())
        assert _graph_snapshot(db_path) == before

    def test_dry_run_does_not_wait_for_write_lock(self, cli_env, runner, monkeypatch):
        from opencrab.config import get_settings
        from tests.test_store_bootstrap_lock_timeout_578 import _Holder

        db_path = cli_env / "graph.db"
        _seed_graph(db_path)
        free = runner.invoke(main, ["packs", "backfill-pack-id"])
        assert free.exit_code == 0, free.output
        monkeypatch.setenv("WRITE_LOCK_TIMEOUT", "0.3")
        get_settings.cache_clear()

        with _Holder(str(cli_env)) as holder:
            held = runner.invoke(main, ["packs", "backfill-pack-id"])
            holder_alive = holder.alive()

        assert holder_alive
        assert held.exit_code == 0, held.output
        assert _parse_leading_json(held.output) == _parse_leading_json(free.output)


# ---------------------------------------------------------------------------
# extract
# ---------------------------------------------------------------------------


def _make_extraction_result(source_id: str):
    from opencrab.ontology.extractor import ExtractedEdge, ExtractedNode, ExtractionResult

    return ExtractionResult(
        source_id=source_id,
        nodes=[
            ExtractedNode(
                space="subject", node_type="Agent", node_id="alex_agent",
                properties={"name": "Alex"},
            ),
            # Both endpoints of the edge below must exist, or add_edge returns
            # "no match (missing node: demo_project)" and the edge is never
            # written. Before issue #158 the CLI did not read that receipt, so
            # this fixture reported "edges=1" for an edge that never landed.
            ExtractedNode(
                space="resource", node_type="Project", node_id="demo_project",
                properties={"name": "Demo Project"},
            ),
        ],
        edges=[
            ExtractedEdge(
                from_space="subject", from_id="alex_agent", relation="owns",
                to_space="resource", to_id="demo_project", properties={},
            ),
        ],
        errors=[],
    )


class TestExtract:
    # --- Normal ---
    def test_extract_writes_nodes_and_edges_and_reports_summary(
        self, bootstrapped, cli_env, src_dir, runner
    ):
        (src_dir / "doc.md").write_text("Alex owns the demo project.")

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.side_effect = (
            lambda path: _make_extraction_result(str(path))
        )
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ):
            result = runner.invoke(
                main, ["extract", str(src_dir), "--api-key", "test-key"]
            )

        assert result.exit_code == 0
        assert "nodes=2 edges=1 errors=0" in result.output
        assert "nodes=2 edges=1" in result.output.split("Done")[-1]
        # #158: the summary must not claim a write the receipts did not confirm.
        assert "not stored" not in result.output

        from opencrab.stores.local_graph_store import LocalGraphStore

        graph = LocalGraphStore(db_path=str(cli_env / "graph.db"))
        assert graph.get_node("Agent", "alex_agent") is not None
        graph.close()

    def test_extract_dry_run_does_not_write(self, cli_env, src_dir, runner):
        (src_dir / "doc.md").write_text("Alex owns the demo project.")

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.side_effect = (
            lambda path: _make_extraction_result(str(path))
        )
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ):
            result = runner.invoke(
                main,
                ["extract", str(src_dir), "--api-key", "test-key", "--dry-run"],
            )

        assert result.exit_code == 0
        assert "(dry-run)" in result.output

        from opencrab.stores.local_graph_store import LocalGraphStore

        graph = LocalGraphStore(db_path=str(cli_env / "graph.db"))
        assert graph.get_node("Agent", "alex_agent") is None
        graph.close()

    # --- Error ---
    def test_extract_no_api_key_clear_error_no_traceback(
        self, cli_env, src_dir, runner, monkeypatch
    ):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        (src_dir / "doc.md").write_text("content")

        result = runner.invoke(main, ["extract", str(src_dir)])

        assert result.exit_code != 0
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output
        assert "ANTHROPIC_API_KEY" in result.output

    def test_extract_per_file_exception_exits_nonzero_and_keeps_other_file(
        self, bootstrapped, cli_env, src_dir, runner
    ):
        """#189: extract_from_file raising for one file must not leave the
        process exit code at 0. The other file's extraction must still be
        written (a partial failure keeps the partial success)."""
        (src_dir / "ok.md").write_text("Alex owns the demo project.")
        (src_dir / "bad.md").write_text("unparseable content")

        fake_extractor = MagicMock()

        def flaky_extract(path):
            if Path(path).name == "bad.md":
                raise RuntimeError("simulated extraction failure")
            return _make_extraction_result(str(path))

        fake_extractor.extract_from_file.side_effect = flaky_extract
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ):
            result = runner.invoke(
                main, ["extract", str(src_dir), "--api-key", "test-key"]
            )

        assert result.exit_code != 0
        assert "FAIL: simulated extraction failure" in result.output

        from opencrab.stores.local_graph_store import LocalGraphStore

        graph = LocalGraphStore(db_path=str(cli_env / "graph.db"))
        assert graph.get_node("Agent", "alex_agent") is not None
        graph.close()

    def test_extract_result_errors_field_exits_nonzero_without_exception(
        self, bootstrapped, cli_env, src_dir, runner
    ):
        """#189: a result carrying ``errors`` (no exception raised -- the
        extractor's own partial-failure signal, distinct from the
        exception path above) must also flip the exit code."""
        (src_dir / "doc.md").write_text("content")

        fake_extractor = MagicMock()

        def result_with_errors(path):
            result = _make_extraction_result(str(path))
            result.errors.append("simulated extraction warning")
            return result

        fake_extractor.extract_from_file.side_effect = result_with_errors
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ):
            result = runner.invoke(
                main, ["extract", str(src_dir), "--api-key", "test-key"]
            )

        assert result.exit_code != 0
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "warn=1" in result.output

    def test_extract_dry_run_extraction_failure_exits_nonzero(
        self, cli_env, src_dir, runner
    ):
        """--dry-run writes nothing, so store-write failure counters stay at
        0, but an extraction failure alone must still flip the exit code."""
        (src_dir / "bad.md").write_text("unparseable content")

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.side_effect = RuntimeError("simulated")
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ):
            result = runner.invoke(
                main,
                ["extract", str(src_dir), "--api-key", "test-key", "--dry-run"],
            )

        assert result.exit_code != 0
        assert "(dry-run)" in result.output

    # --- Edge ---
    def test_extract_single_file_path_is_accepted(self, bootstrapped, cli_env, src_dir, runner):
        f = src_dir / "solo.md"
        f.write_text("Alex owns the demo project.")

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.side_effect = (
            lambda path: _make_extraction_result(str(path))
        )
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ):
            result = runner.invoke(main, ["extract", str(f), "--api-key", "k"])

        assert result.exit_code == 0
        assert result.exception is None
        assert "nodes=2 edges=1" in result.output

    def test_extract_skips_files_under_data_dir(self, bootstrapped, cli_env, runner):
        """#520: `extract` shares the file discovery of `ingest`, so it must
        refuse the same files and never hand them to the extractor."""
        stage = cli_env / "pack-x" / "stage"
        stage.mkdir(parents=True)
        (stage / "records.md").write_text("pipeline output")

        fake_extractor = MagicMock()
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ):
            result = runner.invoke(
                main, ["extract", str(stage), "-r", "--api-key", "k", "--dry-run"]
            )

        assert result.exit_code == 0
        assert "Skipped 1 file(s) under the data directory" in result.output
        fake_extractor.extract_from_file.assert_not_called()

    def test_extract_node_write_failure_exits_nonzero(
        self, bootstrapped, cli_env, src_dir, runner
    ):
        """#189 sibling-path guard: a node write failure (exception raised
        by `builder.add_node`, distinct from an edge write failure below)
        must flip the exit code on its own."""
        (src_dir / "doc.md").write_text("Alex owns the demo project.")

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.side_effect = (
            lambda path: _make_extraction_result(str(path))
        )
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ), patch(
            "opencrab.ontology.builder.OntologyBuilder.add_node",
            side_effect=RuntimeError("simulated node write failure"),
        ):
            result = runner.invoke(
                main, ["extract", str(src_dir), "--api-key", "test-key"]
            )

        assert result.exit_code != 0
        assert "not stored" in result.output or "simulated node write failure" in result.output

    def test_extract_edge_write_failure_exits_nonzero(
        self, bootstrapped, cli_env, src_dir, runner
    ):
        """#189 sibling-path guard: an edge write failure alone (nodes land
        fine) must also flip the exit code -- a mutation that wires only
        `total_node_write_failures` into the exit check would pass the node
        test above but miss this one."""
        (src_dir / "doc.md").write_text("Alex owns the demo project.")

        fake_extractor = MagicMock()
        fake_extractor.extract_from_file.side_effect = (
            lambda path: _make_extraction_result(str(path))
        )
        with patch(
            "opencrab.ontology.extractor.LLMExtractor", return_value=fake_extractor
        ), patch(
            "opencrab.ontology.builder.OntologyBuilder.add_edge",
            side_effect=RuntimeError("simulated edge write failure"),
        ):
            result = runner.invoke(
                main, ["extract", str(src_dir), "--api-key", "test-key"]
            )

        assert result.exit_code != 0

        from opencrab.stores.local_graph_store import LocalGraphStore

        graph = LocalGraphStore(db_path=str(cli_env / "graph.db"))
        # Nodes must still have landed -- only the edge write failed.
        assert graph.get_node("Agent", "alex_agent") is not None
        graph.close()


# ---------------------------------------------------------------------------
# export-neo4j-pack / assemble-pack-v1 — opencrab.pack 소비 배선
# ---------------------------------------------------------------------------


class TestPackCommandWiring:
    """CLI 가 `opencrab.pack` 을 **올바른 인자로** 부르는지.

    이 두 커맨드의 배선이 무검사였다.

    export 표면 자체(`from opencrab.pack import ...`)는 pack 테스트들이 덮는다. 여기서
    닫는 것은 **CLI 배선**이다 — 옵션이 어느 파라미터로 가는지, 기본값이 무엇인지.
    전체 스위트를 다 돌려도 이 줄들이 커버되지 않아 "다 통과했으니 안전하다"가
    거짓 안심이었다(2026-08-06 커버리지 실측: cli.py:710·736 미커버).
    """

    # --- Normal ---
    def test_export_neo4j_pack_passes_options_through(self, bootstrapped, cli_env, runner):
        with patch("opencrab.pack.export_neo4j_opencrab_ingest") as fake:
            fake.return_value = {"nodes": 0, "edges": 0}
            result = runner.invoke(main, [
                "export-neo4j-pack", "-o", str(cli_env / "out.jsonl"),
                "--pack-id", "p1", "--node-limit", "7", "--edge-limit", "9",
            ])

        assert result.exit_code == 0, result.output
        _store, output = fake.call_args.args
        assert output == str(cli_env / "out.jsonl")
        # #147: export-neo4j-pack now derives the bootstrapped principal's
        # readable scope and passes it through as a required `scope` kwarg.
        # #148: bootstrap_local_user always creates a default pack in the
        # same transaction as the user row, so this principal's scope is
        # never truly empty -- it owns no NAMED pack, but does own that one.
        from opencrab.config import get_settings
        from opencrab.pack.ownership import ensure_default_pack
        from opencrab.stores.factory import make_sql_store

        default_pack_id = ensure_default_pack(make_sql_store(get_settings()), bootstrapped)
        assert fake.call_args.kwargs == {
            "pack_id": "p1", "node_limit": 7, "edge_limit": 9,
            "scope": frozenset({default_pack_id})}

    def test_export_neo4j_pack_defaults(self, bootstrapped, cli_env, runner):
        """기본은 상한 없음이다(#1008). 조용히 상한이 생기면 산출물에서 행이 빠진다."""
        with patch("opencrab.pack.export_neo4j_opencrab_ingest") as fake:
            fake.return_value = {}
            result = runner.invoke(
                main, ["export-neo4j-pack", "-o", str(cli_env / "o.jsonl")])

        assert result.exit_code == 0, result.output
        from opencrab.config import get_settings
        from opencrab.pack.ownership import ensure_default_pack
        from opencrab.stores.factory import make_sql_store

        default_pack_id = ensure_default_pack(make_sql_store(get_settings()), bootstrapped)
        assert fake.call_args.kwargs == {
            "pack_id": None, "node_limit": None, "edge_limit": None,
            "scope": frozenset({default_pack_id})}

    def test_assemble_pack_v1_passes_options_through(self, cli_env, runner):
        src = cli_env / "staging"
        src.mkdir()
        with patch("opencrab.pack.assemble_pack_v1") as fake:
            fake.return_value = {"pack_id": "p1"}
            result = runner.invoke(main, [
                "assemble-pack-v1", str(src),
                "-o", str(cli_env / "p.zip"), "--pack-id", "p1", "--title", "제목",
            ])

        assert result.exit_code == 0, result.output
        source_dir, output = fake.call_args.args
        assert (source_dir, output) == (str(src), str(cli_env / "p.zip"))
        assert fake.call_args.kwargs == {"pack_id": "p1", "title": "제목"}

    def test_assemble_pack_v1_title_defaults_to_none(self, cli_env, runner):
        src = cli_env / "staging2"
        src.mkdir()
        with patch("opencrab.pack.assemble_pack_v1") as fake:
            fake.return_value = {}
            result = runner.invoke(main, [
                "assemble-pack-v1", str(src), "-o", str(cli_env / "q.zip"),
                "--pack-id", "p2"])

        assert result.exit_code == 0, result.output
        assert fake.call_args.kwargs == {"pack_id": "p2", "title": None}

    # --- Error ---
    def test_assemble_pack_v1_rejects_missing_source_dir(self, cli_env, runner):
        result = runner.invoke(main, [
            "assemble-pack-v1", str(cli_env / "없는디렉터리"),
            "-o", str(cli_env / "x.zip"), "--pack-id", "p"])
        assert result.exit_code != 0
        assert "Traceback" not in result.output


class TestPacksCommandsAreScoped:
    """#147: `packs list` / `packs show` read the on-disk manifest registry,
    which has no notion of ownership.

    Both were unprotected through four review rounds: the scope filter in
    `packs list` and the scope check in `packs show` could each be deleted
    with the whole suite green, printing another user's pack id, title,
    counts and path -- or its entire manifest -- to anyone. Nothing below
    these commands re-filters, because the manifest scan is the data source.
    """

    @staticmethod
    def _manifest(root, pack_id: str) -> None:
        import json

        d = root / "packs" / pack_id / "stage"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text(
            json.dumps({"pack_id": pack_id, "title": f"{pack_id} title", "version": "1"}),
            encoding="utf-8",
        )

    @pytest.fixture()
    def two_packs(self, cli_env, bootstrapped):
        """One pack the local user owns, one owned by somebody else."""
        from opencrab.config import get_settings
        from opencrab.pack.ownership import create_pack
        from opencrab.stores.factory import make_sql_store
        from tests._pack_fixtures import ensure_test_user

        sql = make_sql_store(get_settings())
        create_pack(sql, bootstrapped, "mine", title="mine")
        ensure_test_user(sql, "user_someone_else")
        create_pack(sql, "user_someone_else", "theirs", title="theirs")
        self._manifest(cli_env, "mine")
        self._manifest(cli_env, "theirs")
        return cli_env

    def test_packs_list_hides_another_users_pack(self, runner, two_packs):
        result = runner.invoke(main, ["packs", "list"])
        assert result.exit_code == 0
        # Both directions: mine is listed, theirs is not. Asserting only the
        # absence would pass on a build that listed nothing at all.
        assert "mine" in result.output
        assert "theirs" not in result.output

    def test_packs_show_treats_another_users_pack_as_nonexistent(
        self, runner, two_packs
    ):
        foreign = runner.invoke(main, ["packs", "show", "theirs"])
        absent = runner.invoke(main, ["packs", "show", "no-such-pack-at-all"])

        assert foreign.exit_code == absent.exit_code == 1
        # Same message shape, differing only by the id the caller supplied.
        assert foreign.output.replace("theirs", "<id>") == absent.output.replace(
            "no-such-pack-at-all", "<id>"
        )
        # Positive control: the owned pack really is showable.
        owned = runner.invoke(main, ["packs", "show", "mine"])
        assert owned.exit_code == 0
        assert "mine" in owned.output
