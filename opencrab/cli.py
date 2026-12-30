"""
OpenCrab CLI — Click command interface.

Commands:
  init      Create .env from template
  serve     Start the MCP server (stdio default, or --transport http)
  status    Check all store connections
  ingest    Ingest files from a path
  extract   LLM-extract nodes/edges from files into the graph
  query     Run a hybrid query
  manifest  Print the MetaOntology grammar
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from opencrab.observability.stderr import write_stderr

if TYPE_CHECKING:
    from opencrab.config import Settings

console = Console(emoji=False)  # A value can have a :name: code (#911).
# #245: stdout is the JSON-RPC channel for `serve --transport stdio`, so its
# startup rejection diagnostics (stale secret, --allow-query-token, missing
# principal, registry violation) must never share `console`'s stream -- a
# rejection message on stdout would corrupt the protocol a client is trying
# to read from the very same fd. These four rejection diagnostics go to
# `err_console` for *both* transports (the stale-secret and registry checks
# run before the stdio/http branch), since a `serve --transport http`
# process that fails to start is equally an operator-facing rejection, not
# JSON-RPC traffic; `serve`'s own normal (non-rejection) output and every
# other command keep using `console`.
err_console = Console(stderr=True, emoji=False)


class _RunHandler(logging.Handler):
    """Write each event to the current ``sys.stderr``. An event that fails does not change the command."""

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):
            write_stderr(self.format(record))


def _show_run_log(name: str) -> None:
    """Send one module's events to stderr until this command ends."""
    from opencrab.config import get_settings

    with contextlib.suppress(Exception):
        logger = logging.getLogger(name)
        if logger.hasHandlers():
            return
        level = logging.getLevelNamesMapping().get(get_settings().log_level.upper(), logging.INFO) or logging.DEBUG
        previous = logger.level
        handler = _RunHandler()

        def restore() -> None:
            with contextlib.suppress(Exception):
                logger.removeHandler(handler)
                logger.setLevel(previous)
                handler.close()

        click.get_current_context().call_on_close(restore)
        logger.addHandler(handler)
        logger.setLevel(level)


def _console_error_text(exc: BaseException, style: str = "") -> Text:
    """Text for an exception that a broad ``except`` writes to the console (#897).

    A PostgreSQL error carries row values, input values and ``LINE`` excerpts
    in its text. Timer and pipeline runs keep the console output in the
    operations log. ``log_safe_text`` (#892) gives the type names and the
    SQLSTATE for such an error, and ``str(exc)`` for all other errors.

    The result is a rich ``Text``, so rich does not read markup or emoji
    codes in the exception text. Give it to ``console.print`` as a separate
    argument, not inside an f-string.
    """
    from opencrab.observability.db_errors import log_safe_text

    return Text(log_safe_text(exc), style=style)


def _say(*parts: str | Text | tuple[str, str], to: Console | None = None) -> None:
    """Print one line. A string is literal text, also with brackets or ``:name:`` codes (#911).

    A ``(text, style)`` pair gives a style to literal text. Use this function for
    a line that has a value: a file name, an id, a title, a path or stored text.
    ``console.print`` reads markup in a value and removes it or raises an error.
    """
    (to or console).print(Text.assemble(*parts), soft_wrap=True)


class _PathArg(click.Path):
    """A path argument that expands a leading ``~``, which a shell does not always do (#349)."""

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        from opencrab.config import expand_user_path

        return super().convert(expand_user_path(value), param, ctx)


def _close_with_command(*stores: Any, opened: SimpleNamespace | None = None) -> Callable[[], None]:
    """Close these stores when the running command ends, also after an error (#985).

    A failed close is logged. It does not change the output or the exit code.
    Without a click context the caller owns the stores. The result closes them
    now, for a command that must close before it prints. A second call does nothing.

    ``opened.hybrid`` is the ``HybridQuery`` of the command. Without the database index of
    nodes it can have a thread that reads the stores, so that thread stops first (#534).
    The stores stay open when it does not stop.
    """
    from opencrab.locking import close_quietly

    left = list(stores)

    def close() -> None:
        hybrid = opened.hybrid if opened is not None else None
        if hybrid is not None and not hybrid.stop_bm25_worker(timeout=10):
            return
        while left:
            close_quietly(left.pop(), "command store")

    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        ctx.call_on_close(close)
    return close


def _keep_wal(cfg: Settings) -> None:
    """Keep the WAL that a stopped process left as it is while a preview runs (#1455).

    SQLite moves the WAL into the database when the last connection closes. A read-only connection
    cannot do that, so this one opens before the stores and closes after them.
    """
    from opencrab.stores._legacy_data import _connect_read_only, has_sqlite_journal

    stores = ("graph.db", "doc_store.db", "opencrab.db") if cfg.is_local else ()
    names = [cfg.single_sqlite_file] if cfg.single_sqlite_file else [
        os.path.join(cfg.local_data_dir, name) for name in (*stores, cfg.vector_db_file)]
    for path in names:
        if os.path.isfile(path) and has_sqlite_journal(os.path.realpath(path)):
            with contextlib.suppress(sqlite3.Error):  # The store that opens this file reports the error.
                conn = _connect_read_only(path)
                _close_with_command(conn)
                conn.execute("SELECT 1 FROM sqlite_master").fetchone()


# #189: `extract`/`ingest` each process a batch of files and previously
# reported per-file failures only in the summary line, never in the process
# exit code -- a caller checking only the exit code saw success even when
# every file failed. Click's own UsageError (missing argument, nonexistent
# path) already reserves exit code 2, so a partial-failure signal reuses
# that code and a caller could no longer tell "bad invocation" from "some
# files failed" -- this uses 3 instead, kept in one place so a new failure
# axis in either command only has to wire into this same check.
EXIT_PARTIAL_FAILURE = 3


def _exit_if_partial_failure(has_failures: bool) -> None:
    """Shared exit point for `extract`/`ingest`: raise once here rather than
    duplicating the SystemExit at the end of both commands."""
    if has_failures:
        raise SystemExit(EXIT_PARTIAL_FAILURE)


def _report_embedding_usage(before: dict[str, Any], after: dict[str, Any], *, local_only: bool = False) -> None:
    """Print how many embedding calls of this run the remote server and the local
    fallback served and failed (#89). Print nothing when the run embedded nothing.
    Without a remote server the primary counts are those of the local model (#1443)."""
    keys = ("primary_calls", "primary_failures", "fallback_calls", "fallback_failures")
    primary, primary_failed, fallback, fallback_failed = (after[k] - before[k] for k in keys)
    if not (primary or primary_failed or fallback or fallback_failed):
        return
    if local_only:
        style = "yellow" if primary_failed else "cyan"
        console.print(f"[{style}]Embedding calls: local model {primary} (failed {primary_failed})[/{style}]")
        return
    style = "yellow" if primary_failed or fallback or fallback_failed else "cyan"
    console.print(
        f"[{style}]Embedding calls: remote {primary} (failed {primary_failed}), "
        f"local fallback {fallback} (failed {fallback_failed})[/{style}]"
    )


def _discover_source_files(
    path: str, recursive: bool, extension: str, data_dir: str
) -> tuple[list[Path], list[Path]]:
    """Collect the files `ingest`/`extract` read, split by data-directory scope.

    Returns ``(allowed, refused)``. The function refuses a file when its
    resolved path is under the configured data directory (#520). That tree
    holds the stores and the pipeline staging output. `ingest` uses the
    absolute path as the document id. Thus an ingest of that tree turns
    pipeline output into document nodes. The check resolves both paths, so
    it also refuses a symlink that points into the data directory.
    """
    extensions = [e.strip() for e in extension.split(",")]
    root = Path(path)
    if root.is_dir():
        found = list(root.rglob("*")) if recursive else list(root.iterdir())
    else:
        found = [root]
    found = [f for f in found if f.is_file() and f.suffix in extensions]
    base = Path(data_dir).resolve()
    allowed: list[Path] = []
    refused: list[Path] = []
    for file in found:
        (refused if file.resolve().is_relative_to(base) else allowed).append(file)
    return allowed, refused


def _report_refused_sources(refused: list[Path], data_dir: str) -> None:
    """Print one line for the files `_discover_source_files` refused."""
    if refused:
        _say((f"Skipped {len(refused)} file(s) under the data directory "
              f"{data_dir}: files there are store or pipeline output and are not "
              "ingested as documents (#520).", "yellow"))


def _refuse_folder(cfg: Settings, *, need_registry: bool = False) -> None:
    """저장소를 열기 전에 덜 갖춰진 폴더를 거부한다. 새 폴더에 빈 파일을 만들면 ``init``이 단일 파일로 시작하지 못한다(#973)."""
    from opencrab.stores._data_folder import refuse_folder_without_registry
    from opencrab.stores.factory import refuse_unready_folder
    from opencrab.stores.single_create import starts_as_one_file

    refuse_unready_folder(cfg, need_user=False)
    if need_registry or starts_as_one_file(cfg):
        refuse_folder_without_registry(cfg)


def _make_stores(
    cfg: Settings,
    *,
    graph: bool = False,
    vector: bool = False,
    doc: bool = False,
    sql: bool = False,
    json_errors: bool = False,
    create_doc: bool = True,
    preview: bool = False,
    embeds: bool = False,
) -> SimpleNamespace:
    """Construct only the store backends a command actually needs.

    Each store carries its own setup cost (the vector store in particular
    loads the KURE embedding chain), so building all four unconditionally
    would e.g. load an embedding model for a command like
    ``export-neo4j-pack`` that never touches vectors. Callers request only
    the stores they use; unrequested attributes are ``None``.

    ``create_doc=False`` opens the document store of a single SQLite file
    without the creation of missing tables and indexes (``make_doc_store``).

    ``preview=True`` opens the SQLite stores without a write to their files (#1455). A missing
    file or table reads as an empty one.

    A folder that lost a store file is refused before the first store opens,
    because an open makes an empty file that hides the loss (#973).

    ``embeds=True`` also refuses a local model that cannot be used when no remote
    server is set (#1443). The vector table does not exist yet, so a wrong
    dimension is not fixed in it.

    The stores close when the command ends (``_close_with_command``). A command
    that must close them before it prints calls ``close`` of the result, so a
    blocked output pipe does not keep the single file in use. A command that
    makes a ``HybridQuery`` puts it in ``hybrid`` of the result.
    """
    from opencrab.stores._source_tables import SourceTablesMissingError
    from opencrab.stores.factory import (
        make_doc_store,
        make_graph_store,
        make_sql_store,
        make_vector_store,
        refuse_unready_local_model,
    )

    if cfg.is_local:  # PostgreSQL에는 없어질 파일이 없다. 연결하지 못한 저장소는 아래에서 비가용이 된다.
        _refuse_folder(cfg, need_registry=preview or not sql)
    if embeds:
        refuse_unready_local_model(cfg)
    # #140: construction is failure-atomic. A partly built namespace that
    # is abandoned mid-construction must not leave stores open. Build in order,
    # and close what exists if a later factory raises.
    built: list[Any] = []
    requested = (
        (graph, partial(make_graph_store, create=False) if preview else make_graph_store),
        (vector, partial(make_vector_store, create=False) if preview else make_vector_store),
        (doc, partial(make_doc_store, create=False) if preview or (cfg.single_sqlite_file and not create_doc)
         else make_doc_store),
        (sql, partial(make_sql_store, create=False) if preview else make_sql_store),
    )
    made: list[Any] = []
    try:
        for wanted, factory in requested:
            if not wanted:
                made.append(None)
                continue
            store = factory(cfg)
            built.append(store)
            made.append(store)
    except BaseException as exc:
        for store in reversed(built):
            close = getattr(store, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001, S110 - the original error wins
                    pass
        if isinstance(exc, SourceTablesMissingError) and not json_errors:
            # Same operator-facing shape the rest of this module uses for a
            # deployment problem: an actionable message and exit 1, not a
            # traceback. The vector-store call sits outside every command's
            # `except RuntimeError` block, so the translation belongs here --
            # one place that all vector-using commands pass through.
            _say((str(exc), "red"), to=err_console)
            raise SystemExit(1) from exc
        raise

    opened = SimpleNamespace(graph=made[0], vector=made[1], doc=made[2], sql=made[3], hybrid=None)
    opened.close = _close_with_command(*built, opened=opened)
    return opened


# ---------------------------------------------------------------------------
# Main group
# ---------------------------------------------------------------------------


class _MainGroup(click.Group):
    """Shows an error that names the operator's next step as a message, not as a traceback (#947)."""

    def invoke(self, ctx: click.Context) -> Any:
        from opencrab.observability.error_origin import OperatorActionError

        try:
            return super().invoke(ctx)
        except OperatorActionError as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_MainGroup)
@click.version_option(package_name="opencrab")
def main() -> None:
    """OpenCrab — MetaOntology MCP server. Carcinization is inevitable."""


@main.command("claim-data-dir")
@click.option("--apply", "apply_changes", is_flag=True, default=False,
              help="Bind the database to this data directory. Without this flag the command only reads.")
def claim_data_dir(apply_changes: bool) -> None:
    """Bind the PostgreSQL database to this data directory (default dry-run, #947).

    One data directory writes packs to a PostgreSQL database. The first writer
    binds it. Use this command when the writer moves to another directory.
    Before ``--apply``, stop every process that uses the earlier directory, and
    make sure that its ``delete-pack-journals`` directory is empty. A stopped
    deletion that you leave there can later delete new content.
    """
    from opencrab.config import get_settings
    from opencrab.locking import write_lock
    from opencrab.pack.delete_journal import journal_path
    from opencrab.stores import _pg_data_dir
    from opencrab.stores.factory import _get_pg_engine

    cfg = get_settings()
    if cfg.is_local and cfg.vector_backend_resolved != "pgvector":
        raise click.ClickException("this configuration writes no packs to PostgreSQL")
    data_dir = cfg.local_data_dir
    engine = _get_pg_engine(cfg.postgres_url)
    # The factory opens the PostgreSQL graph and document stores in this schema.
    schema = None if cfg.is_local else "public"
    try:
        before = _pg_data_dir.binding(engine, data_dir, schema)
        changed = apply_changes and before["bound_to"] != "this"
        if changed:
            if cfg.is_local:
                from opencrab.stores._single_file import reject_single_root

                reject_single_root(data_dir)  # 단일 root에 잠금과 식별자 파일을 만들지 않는다(#973).
            os.makedirs(data_dir, exist_ok=True)
            with write_lock(data_dir, purpose="claim-data-dir"):
                _pg_data_dir.claim(engine, data_dir, schema)
    except Exception as exc:
        console.print("[red]claim-data-dir failed:[/red]", _console_error_text(exc, "red"))
        raise SystemExit(1) from exc
    stopped = sum(1 for _ in journal_path(data_dir, "").parent.glob("*.json"))
    console.print_json(json.dumps({"before": before, "applied": changed, "stopped_deletions_here": stopped}))
    if before["bound_to"] == "other" and not changed:
        console.print(
            "[yellow]Another data directory writes to this database. Stop every process that uses it and "
            "check that its delete-pack-journals directory is empty. Then run this command with --apply.[/yellow]"
        )
    elif not apply_changes:
        console.print("[dim]Dry-run only. Re-run with --apply to bind the database to this directory.[/dim]")


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _single_mode_requested() -> bool:
    """True when the environment, the cwd .env or the standard env file sets SINGLE_SQLITE_FILE.

    A fresh Settings() is read on purpose. get_settings() is cached, and calling it before init creates the
    .env would freeze the settings at their pre-.env values. A broken setting raises here (fail-closed):
    reading the failure as "not single mode" would let init write the .env first.
    """
    from opencrab.config import Settings

    settings = Settings()
    return bool(settings.single_sqlite_file) and not settings.single_file_detected


_INIT_SINGLE_REFUSAL = (
    "init does not support SINGLE_SQLITE_FILE. A single root takes its users from the merge input."
)


@main.command()
@click.option(
    "--force", is_flag=True, default=False, help="Overwrite existing .env file."
)
def init(force: bool) -> None:
    """Create a .env file from .env.example and show startup instructions."""
    if _single_mode_requested():
        # init writes a .env into the cwd (the root itself when cwd is the root), then DDL under write.lock
        # and the user and token rows into the database. A single root takes its users from the merge
        # input (#671), so the refusal comes before the first write.
        err_console.print(f"[red]{_INIT_SINGLE_REFUSAL}[/red]")
        raise SystemExit(1)
    from opencrab.stores._single_layout import made_meanwhile
    from opencrab.stores.factory import warn_storage

    here = Path.cwd()
    src = here / ".env.example"
    dst = here / ".env"

    # Search for .env.example up from cwd (handles running from subdirs)
    if not src.exists():
        pkg_dir = Path(__file__).parent.parent
        src = pkg_dir / ".env.example"

    cfg = None
    try:
        cfg = _settings_after_init(dst, src, force)
        _refuse_init_settings(cfg)
    except RuntimeError as exc:
        # 끊긴 폴더와 그 사이에 다른 프로세스가 만든 root는 잠금 안에서 다시 본다.
        if cfg is None or not cfg.is_local or not made_meanwhile(cfg):
            _say((str(exc), "red"), to=err_console)
            raise SystemExit(1) from exc

    with _folder_for_setup(cfg):
        if dst.exists() and not force:
            console.print(
                "[yellow].env already exists. Use --force to overwrite.[/yellow]"
            )
        else:
            if src.exists():
                shutil.copy(src, dst)
                _say((f"Created {dst}", "green"))
            else:
                _write_default_env(dst)
                _say((f"Created default {dst}", "green"))

        console.print(
            Panel(
                "[bold]Next steps:[/bold]\n\n"
                "1. Optional: edit [cyan].env[/cyan] to change LOCAL_DATA_DIR.\n"
                "2. Prepare embeddings before you write content:\n"
                "   start the server at OPENAI_API_BASE, or set OPENAI_API_BASE to an empty value\n"
                "   and run [cyan]pip install 'opencrab\\[gguf]'[/cyan] to use only the local model\n"
                "3. Add to Claude Code MCP config:\n"
                "   [cyan]claude mcp add opencrab -- opencrab serve[/cyan]\n"
                "4. Seed example data:\n"
                "   [cyan]python scripts/seed_ontology.py[/cyan]",
                title="OpenCrab Setup",
                border_style="green",
            )
        )

        _bootstrap_local_user(cfg)
        if cfg.is_local and not cfg.single_sqlite_file:
            warn_storage(cfg, None)


@contextlib.contextmanager
def _folder_for_setup(cfg: Settings) -> Iterator[None]:
    """로컬 데이터 폴더를 만들고 그 ``bootstrap.lock``을 쥔다. ``init``은 이 안에서만 파일을 쓴다.

    같은 폴더에 root를 만드는 복원과 번갈아 돈다. ``.env``도 그 폴더에 생길 수 있다. 기다리는 동안 배치가 바뀌었을 수
    있으므로 잠금을 얻은 뒤 거부 검사를 다시 한다. root를 놓다 끊긴 폴더이면 먼저 마저 놓는다.
    """
    if not cfg.is_local:
        yield
        return
    from opencrab.locking import file_lock
    from opencrab.stores import _single_layout as layout

    # SQL 저장소는 읽기 명령도 열므로 폴더를 만들지 않는다(#990). 처음 쓰는 상태를 준비하는 init이 만든다.
    try:
        os.makedirs(cfg.local_data_dir, exist_ok=True)
    except OSError as exc:
        err_console.print(
            f"Cannot create the data folder {cfg.local_data_dir}: {exc.strerror or exc}. "
            "Set LOCAL_DATA_DIR to a folder that you can write, then run 'opencrab init' again.",
            style="red",
            markup=False,
            soft_wrap=True,
        )
        raise SystemExit(1) from exc
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(file_lock("bootstrap.lock", cfg.local_data_dir, timeout=30))
            root = Path(os.path.realpath(cfg.local_data_dir))
            if layout.unfinished(root):
                layout.finish_stopped(root)
                console.print(
                    "Finished the folder that a stopped command was making. If its token was not shown, "
                    "find the user with 'opencrab user list', then run 'opencrab token issue <user id>'."
                )
            cfg.detect_single_file()
            _refuse_init_settings(cfg)
        except (OSError, RuntimeError) as exc:
            _say((f"Cannot set up {cfg.local_data_dir}: {exc}", "red"), to=err_console)
            raise SystemExit(1) from exc
        yield


def _settings_after_init(dst: Path, src: Path, force: bool) -> Any:
    """init이 끝난 뒤의 설정을 .env를 쓰지 않고 구한다.

    init은 새 .env가 가리키는 폴더에 사용자를 만든다. 지금 설정으로 검사하면 그 폴더의 옛 데이터를 놓친다.
    캐시된 설정을 굳히지 않으려고 새로 읽는다(_single_mode_requested와 같은 이유).
    """
    from opencrab.config import Settings, _default_env_files

    if dst.exists() and not force:
        return Settings()
    with tempfile.TemporaryDirectory() as folder:
        planned = Path(folder, ".env")
        if src.exists():
            shutil.copy(src, planned)
        else:
            _write_default_env(planned)
        return Settings(_env_file=(*_default_env_files()[:-1], str(planned)))


def _refuse_init_settings(cfg: Settings) -> None:
    """init이 사용자를 만들 수 없는 설정을 첫 쓰기 전에 거부한다."""
    from opencrab.stores.factory import refuse_unmigrated_setup

    if cfg.single_sqlite_file and not cfg.single_file_detected:
        raise RuntimeError(_INIT_SINGLE_REFUSAL)
    if cfg.is_local:
        if not cfg.local_data_dir.strip():
            raise RuntimeError("LOCAL_DATA_DIR must be a folder path that is not blank.")
    refuse_unmigrated_setup(cfg)


def _bootstrap_local_user(cfg: Settings) -> None:
    """Create the bootstrap owner/local user + token once (#144), atomically
    (a crash between creating the user and issuing its token must not leave
    a tokenless local user -- see ``auth.bootstrap_local_user``). Idempotent:
    a second ``opencrab init`` finds the existing is_local user (enabled or
    disabled -- ``get_local_user`` doesn't filter on that) and does not
    recreate the user or reissue a token; reissuing would silently undo an
    operator's deliberate ``user disable``.

    Delegates the create-or-converge logic to ``auth.bootstrap_local_user_idempotent``
    (#245 §4) -- the same helper the stdio auto-bootstrap path uses under its
    own lock -- so the IntegrityError convergence rule has one implementation
    instead of two copies. This function keeps its own pre-check
    (``get_local_user`` before ever calling the helper) so the "already
    bootstrapped, no race" message stays distinguishable from "lost a
    concurrent init race", and keeps every existing console message string
    unchanged (tests/test_cli.py's TestInitBootstrap depends on them).

    ``cfg`` is the settings object that ``init`` checked. ``get_settings()`` can
    still hold the settings from before ``init`` wrote the .env file."""
    from opencrab.auth import bootstrap_local_user_idempotent, get_local_user
    from opencrab.stores.factory import make_sql_store
    from opencrab.stores.single_create import create_root, starts_as_one_file

    try:
        made = create_root(cfg, issue_token=True) if starts_as_one_file(cfg) else None  # 새 설치다(#973).
    except RuntimeError as exc:
        _say((f"Cannot set up {cfg.local_data_dir}: {exc}. Run 'opencrab init' again after you fix it.", "red"), to=err_console)
        raise SystemExit(1) from exc
    if made:
        _show_bootstrap_token(*made)
        return

    # init은 없는 등록부를 만드는 명령이다. _make_stores는 그 상태를 유실로 보고 거부한다(#973).
    sql = make_sql_store(cfg)
    if not sql.available:
        console.print("[red]SQL store unavailable -- skipping user bootstrap.[/red]")
        raise SystemExit(1)

    existing = get_local_user(sql)
    if existing is not None:
        _say((f"Local user already bootstrapped ({existing.user_id}).", "dim"))
        return

    try:
        user_id, secret, created = bootstrap_local_user_idempotent(sql)
    except RuntimeError:
        # bootstrap_local_user_idempotent raises this only when a concurrent
        # creator's IntegrityError converged to no local user at all --
        # something else is wrong, not a benign race.
        console.print(
            "[red]Local user bootstrap race detected, but no local user "
            "exists afterward -- something else is wrong.[/red]"
        )
        raise SystemExit(1) from None

    if not created:
        _say((f"Local user already bootstrapped ({user_id}) (lost a concurrent init race).", "dim"))
        return

    _show_bootstrap_token(user_id, secret)


def _show_bootstrap_token(user_id: str, secret: str | None) -> None:
    console.print(
        Panel(
            f"[bold]Local user created:[/bold] {user_id}\n\n"
            "[bold]Bootstrap token (shown once -- save it now):[/bold]\n"
            f"[cyan]{secret}[/cyan]\n\n"
            f"[dim]Lost it? Run: opencrab token issue {user_id}[/dim]",
            title="OpenCrab Auth Bootstrap",
            border_style="yellow",
        )
    )


def _write_default_env(path: Path) -> None:
    default_data_dir = Path.home() / ".local" / "share" / "localcrab"
    content = f"""\
LOCAL_DATA_DIR={default_data_dir}
MCP_SERVER_NAME=localcrab
MCP_SERVER_VERSION=2.0.0-localcrab
LOG_LEVEL=INFO
"""
    path.write_text(content)


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------


@main.command()
@click.option(
    "--transport",
    type=click.Choice(["stdio", "http"]),
    default="stdio",
    show_default=True,
    help="stdio: local Claude Code integration. http: Streamable HTTP MCP.",
)
@click.option("--host", default=None, help="HTTP bind host (http only). Defaults to config.")
@click.option("--port", default=None, type=int, help="HTTP bind port (http only). Defaults to config.")
@click.option(
    "--allow-query-token",
    is_flag=True,
    default=False,
    help=(
        "http only. Also accept the token as ?token= in the URL. OFF by default: "
        "a URL-borne credential leaks into access logs, proxy logs, browser "
        "history and Referer headers. Enable it only for clients that cannot "
        "set an Authorization header -- see docs/mcp-client-auth.md."
    ),
)
def serve(
    transport: str,
    host: str | None,
    port: int | None,
    allow_query_token: bool,
) -> None:
    """Start the OpenCrab MCP server (stdio by default, or Streamable HTTP)."""
    from opencrab.auth import refuse_stale_shared_secret_env

    # #145: a leftover pre-#145 shared-secret env var no longer protects
    # anything -- refuse both transports rather than let an operator believe
    # they're still gated. create_app() (http path) checks this too, but
    # stdio never calls create_app, so it must be checked here as well.
    try:
        refuse_stale_shared_secret_env()
    except RuntimeError as exc:
        _say((str(exc), "red"), to=err_console)
        raise SystemExit(1) from exc

    if transport == "stdio":
        if allow_query_token:
            # Rejected, not ignored: stdio carries no HTTP request, so the flag
            # can never take effect. Ignoring it would leave the operator
            # believing query-token auth is on.
            err_console.print(
                "[red]--allow-query-token applies to --transport http only "
                "(stdio has no HTTP request to carry a query parameter).[/red]"
            )
            raise SystemExit(1)
        # Suppress all non-error logging to keep the stdio JSON-RPC channel clean.
        logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
        from opencrab.auth import (
            maybe_bootstrap_on_empty,
            principal_scope,
            require_local_principal,
        )
        from opencrab.mcp.server import MCPServer

        try:
            # #245: opt-in auto-bootstrap (OPENCRAB_BOOTSTRAP_ON_EMPTY=1) runs
            # first and returns a Principal directly when it finds or creates
            # one; off (the default) or a delegate case returns None, falling
            # through to the unchanged require_local_principal() diagnostic.
            principal = maybe_bootstrap_on_empty() or require_local_principal()
        except RuntimeError as exc:
            _say((str(exc), "red"), to=err_console)
            raise SystemExit(1) from exc

        # #147 §3.11: this command instantiates MCPServer directly rather than
        # going through opencrab.mcp.server.main() (which has its own copy of
        # this check for the `python -m opencrab.mcp.server` entry point), so
        # it needs its own call -- otherwise `opencrab serve` would be the one
        # documented server entry point that skips the registry/graph
        # reconciliation guard. Built via the store factory directly (not
        # _get_context, which also loads the vector/doc/billing stores this
        # check does not need) and closed again immediately after.
        from opencrab.config import get_settings
        from opencrab.pack.read_scope import assert_registry_covers_graph
        from opencrab.stores.factory import (
            embedding_fallback_off,
            make_graph_store,
            make_sql_store,
            refuse_unready_folder,
            refuse_unready_local_model,
            warn_storage,
        )

        cfg = get_settings()
        if off := embedding_fallback_off(cfg):
            _say((off, "yellow"), to=err_console)  # 이 명령의 기록은 ERROR만 남는다.
        # Build both stores inside the try (#578). A constructor raises when
        # write.lock stays busy. The finally block then closes the store that
        # already exists.
        startup_sql = startup_graph = None
        try:
            refuse_unready_folder(cfg)  # 거부할 폴더에 SQL 파일을 만들지 않는다(#773).
            refuse_unready_local_model(cfg)
            startup_sql = make_sql_store(cfg)
            startup_graph = make_graph_store(cfg)
            assert_registry_covers_graph(startup_sql, startup_graph)
            warn_storage(cfg, startup_graph)
        except RuntimeError as exc:
            err_console.print(_console_error_text(exc, "red"), soft_wrap=True)
            raise SystemExit(1) from exc
        finally:
            for store in (startup_sql, startup_graph):
                close = getattr(store, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass

        # #145: stdio serves exactly one local principal for its whole
        # lifetime (there is no per-request identity over stdio) -- bind it
        # once around the entire blocking run loop so every tools/call
        # dispatched during it can read current_principal().
        with principal_scope(principal):
            MCPServer().run()
        return

    # transport == "http"
    from opencrab.config import get_settings
    from opencrab.mcp.http_app import create_app
    from opencrab.stores.factory import refuse_unready_folder, refuse_unready_local_model

    cfg = get_settings()
    # lifespan도 같은 검사를 한다. 여기서 먼저 하면 uvicorn의 traceback 없이 이유만 보인다(#1006).
    try:
        if cfg.is_local:
            refuse_unready_folder(cfg)
        refuse_unready_local_model(cfg)
    except RuntimeError as exc:
        err_console.print(str(exc), style="red", markup=False, highlight=False, soft_wrap=True)
        raise SystemExit(1) from exc
    bind_host = host or cfg.mcp_http_host
    bind_port = port or cfg.mcp_http_port

    # HTTP can log normally — stdout is not a protocol channel here.
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        stream=sys.stderr,
    )
    console.print(
        "[green]OpenCrab MCP (Streamable HTTP, per-user bearer token auth) → "
        f"http://{bind_host}:{bind_port}/mcp[/green]"
    )

    import uvicorn

    # Single worker: each worker would hold its own in-memory BM25 index and
    # embedding function, and write.lock already serialises cross-process
    # writes. Not a hard constraint.
    uvicorn.run(
        create_app(allow_query_token=allow_query_token),
        host=bind_host,
        port=bind_port,
        workers=1,
        log_level=cfg.log_level.lower(),
        # #427: MCP over HTTP never uses WebSocket, and uvicorn's WebSocket
        # handshake lines log the full URL (including ?token=) on uvicorn.error.
        ws="none",
        # #932: without a value uvicorn waits for running requests forever. A
        # call that outlives the value is named in the log by mcp_shutdown_scope.
        timeout_graceful_shutdown=cfg.mcp_http_shutdown_timeout,
    )


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@main.command()
def status() -> None:
    """Check connectivity to all configured data stores."""
    from opencrab.config import get_settings
    from opencrab.observability.error_origin import OperatorActionError
    from opencrab.observability.url_text import redacted_url
    from opencrab.stores.factory import warn_storage

    cfg = get_settings()
    try:
        # 저장소를 열면 빈 파일이 생긴다. 새 폴더, 옮기지 않은 옛 데이터, 없어진 파일은 열기 전에 끝낸다(#773, #973).
        _refuse_folder(cfg)
    except OperatorActionError:
        raise  # _MainGroup이 문장을 보인다.
    except Exception:  # noqa: BLE001, S110 - 연결 실패는 아래 표가 UNAVAILABLE로 보인다.
        pass  # 단일 root의 거부는 _make_stores가 다시 올린다.
    if cfg.is_local and not cfg.single_sqlite_file:
        # SQL 저장소만 폴더를 만들지 않는다(#990). 없는 폴더에서 등록부만 빠지면 다음 시작이 유실로 거부한다.
        with contextlib.suppress(OSError):
            os.makedirs(cfg.local_data_dir, exist_ok=True)
    pg_url = redacted_url(cfg.postgres_url)
    _say("\n", (f"STORAGE_MODE={cfg.storage_mode}", "bold cyan"),
         f" - storage at: {cfg.local_data_dir if cfg.is_local else pg_url}\n")

    # Use _optional_store for vector/docs so a single optional-store
    # construction failure (e.g., embedding backend mismatch) does not hide
    # the health of graph/sql (sibling to repair-anchors P2).
    sql = _make_stores(cfg, sql=True).sql
    graph = _optional_store(cfg, "graph")
    if graph is not None:
        warn_storage(cfg, graph)
    vector = _optional_store(cfg, "vector")
    docs = _optional_store(cfg, "doc")

    engine = "SQLite" if cfg.is_local else "PostgreSQL"

    def location(file_name: str, sqlite: bool = cfg.is_local) -> Text:
        # 경로와 URL의 대괄호는 서식이 아니다. 감싸지 않으면 "[redacted URL]"이 빈칸이 된다.
        if not sqlite:
            return Text(pg_url)
        # VECTOR_DB_FILE은 절대 경로일 수 있으므로 저장소 팩토리와 같은 규칙으로 잇는다.
        return Text(cfg.single_sqlite_file or os.path.join(cfg.local_data_dir, file_name))

    vector_backend = cfg.vector_backend_resolved
    store_rows: list[tuple[str, Text, Any]] = [
        (f"Graph ({engine})", location("graph.db"), graph),
        (f"Vector ({vector_backend})", location(cfg.vector_db_file, vector_backend == "sqlite-vec"), vector),
        (f"Docs ({engine})", location("doc_store.db"), docs),
        (f"SQL ({engine})", location("opencrab.db"), sql),
    ]

    table = Table(title="OpenCrab Store Status", show_header=True, header_style="bold cyan")
    table.add_column("Store", style="bold")
    table.add_column("Path / URL")
    table.add_column("Status")

    for name, url, store in store_rows:
        if store is not None and store.available:
            try:
                ok = store.ping()
                status_text = "[green]OK[/green]" if ok else "[yellow]CONNECTED (ping failed)[/yellow]"
            except Exception:
                status_text = "[yellow]CONNECTED[/yellow]"
        else:
            status_text = "[red]UNAVAILABLE[/red]"
        table.add_row(name, url, status_text)

    # issue #105 codex follow-up: billing_events now lives in its own file
    # in sqlite mode (make_billing_sql_store) and can fail independently
    # of `sql` -- a corrupt billing.db or a permission problem specific to
    # that one file. BillingHooks swallows a failed table-creation into a
    # WARNING log only (see its `tables_ready` attribute), so without this
    # row `status` could report every configured store OK while every
    # billing event is silently being dropped -- the same "failure is
    # swallowed and nobody notices" shape issue #105 itself was about, one
    # layer up from emit()'s own return value. pg mode shares `sql`
    # (make_billing_sql_store returns it unchanged there), so its health is
    # already covered by the "SQL" row above -- no separate row needed.
    from opencrab.billing.hooks import BillingHooks
    from opencrab.stores.factory import make_billing_sql_store

    billing_store = make_billing_sql_store(cfg, sql)
    if billing_store is not sql:
        _close_with_command(billing_store)
        billing_hooks = BillingHooks(billing_store)
        if not billing_store.available:
            billing_status = "[red]UNAVAILABLE[/red]"
        elif not billing_hooks.tables_ready:
            billing_status = "[red]UNAVAILABLE (table creation failed)[/red]"
        else:
            try:
                ok = billing_store.ping()
                billing_status = "[green]OK[/green]" if ok else "[yellow]CONNECTED (ping failed)[/yellow]"
            except Exception:
                billing_status = "[yellow]CONNECTED[/yellow]"
        table.add_row("Billing (SQLite)", Text(os.path.join(cfg.local_data_dir, "billing.db")), billing_status)

    console.print(table)


# ---------------------------------------------------------------------------
# ingest
# ---------------------------------------------------------------------------


def _require_same_pack(started: dict[str, Any], builder: Any, principal: Any, pack_id: str) -> None:
    """Stop a file whose pack was made again after this command first read it (#1001).

    ``ingest`` and ``extract`` release write.lock between two files. ``started`` keeps the first
    incarnation of each pack, or ``None`` when that read refused the pack. After a refusal no later
    file writes to the pack, because a pack with this name can be a new one. Call this under
    write.lock before the first write of a file. Only a single SQLite store has incarnations here.
    """
    from opencrab.pack.load import _start_incarnation

    try:
        now = _start_incarnation(builder, principal, pack_id)
    except Exception:
        started.setdefault(pack_id, None)
        raise
    first = started.setdefault(pack_id, now)
    if first is None:
        raise RuntimeError(f"pack {pack_id!r} was refused for an earlier file; run the command again")
    if first != now:
        raise RuntimeError(
            f"pack {pack_id!r} was deleted and made again while this command ran; "
            "run the command again for the rest of the files"
        )


@main.command()
@click.argument("path", type=_PathArg(exists=True))
@click.option("--recursive", "-r", is_flag=True, default=False)
@click.option("--extension", "-e", default=".txt,.md,.py", show_default=True)
@click.option(
    "--pack-id",
    "pack_id",
    default=None,
    help="Attach pack_id metadata to ingested docs. Inferred from path when omitted.",
)
def ingest(path: str, recursive: bool, extension: str, pack_id: str | None) -> None:
    """Ingest files from PATH into the ontology vector store."""
    from opencrab.auth import principal_scope, require_local_principal
    from opencrab.common import provenance
    from opencrab.common.text import read_text_file
    from opencrab.config import get_settings
    from opencrab.locking import write_lock
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.ontology.pack_provenance import infer_pack_id_from_path
    from opencrab.ontology.query import HybridQuery
    from opencrab.pack.lifecycle import ensure_anchor
    from opencrab.pack.ownership import resolve_write_pack
    from opencrab.pack.prepared_write import plan_source, prepared_write
    from opencrab.pack.source_writer import (
        preflight_source_write,
        source_write_confirmed,
        write_source,
    )
    from opencrab.stores._pg_data_dir import check_data_dir
    from opencrab.stores.resilient_embedding import PROCESS_USAGE

    # #145: a CLI write is attributed to the local user, and resolving the
    # principal happens BEFORE any store is opened or written -- a missing
    # local user must fail with an instruction, not a traceback halfway
    # through an ingest run. Admin commands (init/user/token/status) are
    # deliberately exempt: they are how a local user comes to exist.
    try:
        principal = require_local_principal()
    except RuntimeError as exc:
        _say((str(exc), "red"))
        raise SystemExit(1) from exc

    cfg = get_settings()
    stores = _make_stores(cfg, graph=True, vector=True, doc=True, sql=True, embeds=True)
    vector, graph, docs = stores.vector, stores.graph, stores.doc
    hybrid = stores.hybrid = HybridQuery(vector, graph, doc_store=docs)

    extensions = [e.strip() for e in extension.split(",")]
    files, refused = _discover_source_files(path, recursive, extension, cfg.local_data_dir)
    _report_refused_sources(refused, cfg.local_data_dir)

    if not files:
        if not refused:
            _say((f"No files with extensions {extensions} found in {path}", "yellow"))
        return

    # A refused data directory stops the run here. Later it would be one failure for each file (#947).
    check_data_dir(stores.sql, graph, docs, vector)
    console.print(f"[cyan]Ingesting {len(files)} file(s)...[/cyan]")
    usage_before = PROCESS_USAGE.snapshot()

    ok_count = 0
    fail_count = 0
    builder = OntologyBuilder(graph, docs, stores.sql, vec=vector)
    started: dict[str, Any] = {}
    for file in files:
        try:
            text, digest = read_text_file(file)
            if not text.strip():
                _say(("  Skipped empty file: ", "yellow"), file.name)
                continue
            source_id = str(file.resolve())
            meta = {
                "source_path": str(file),
                "extension": file.suffix,
                provenance.KEY: {"source_version": {"sha256": digest}},
            }

            # write_source requires a non-optional pack_id (#143 invariant 5:
            # "no pack" must not be expressible) -- prefer the path-inferred
            # pack like before, and fall back to the principal's default pack
            # instead of leaving a file unpacked.
            effective_pack = pack_id or infer_pack_id_from_path(file.resolve())
            # #661: this call creates the registry row of a principal with no
            # default pack. The check runs first, so a request that the check
            # rejects leaves no row. The docstring of preflight_source_write
            # lists the rejections that only the write finds. In the CLI, such a
            # rejection also leaves the anchor row. Other writers that take
            # write.lock cannot create that pack between the check and the insert.
            if effective_pack:
                target_pack_id = effective_pack
            else:
                with write_lock():
                    target_pack_id = resolve_write_pack(
                        stores.sql, principal, None,
                        admit=lambda new_pack_id: preflight_source_write(
                            docs, vector, graph,
                            text=text, source_id=source_id, metadata=meta,
                            principal=principal, pack_id=new_pack_id,
                        ),
                    )

            # The embeddings come before write.lock (#331), so the first read of the incarnation
            # comes before them. A later file must not reach a pack made again in that time.
            _require_same_pack(started, builder, principal, target_pack_id)
            plan = partial(
                plan_source, graph=graph, docs=docs, vector=vector, sql=stores.sql, principal=principal, pack_id=target_pack_id,
                text=text, source_id=source_id, metadata=meta, anchor_builder=builder,
            )
            with principal_scope(principal), prepared_write("cli: ingest", plan, write_lock):
                _require_same_pack(started, builder, principal, target_pack_id)
                # #194: ensure anchor for ready packs that have lost it (best-effort)
                try:
                    ensure_anchor(
                        stores.sql, builder, graph, docs, vector, target_pack_id, apply=True
                    )
                except Exception:
                    pass
                receipt = write_source(
                    stores.sql, hybrid, docs, vector,
                    graph=graph,
                    text=text, source_id=source_id,
                    metadata=meta, pack_id=target_pack_id,
                )
                # write_source reports per-store failures in the receipt
                # rather than raising (#158 contract), so the receipt has to be
                # read or a failure is counted as an "OK" file.
                #
                # write_source (#74) already makes the GRAPH leg the required
                # bridge: it refuses the doc row and the vector outright when
                # the graph node does not land, so a graph failure already
                # surfaces here as doc_status == "skipped (graph write
                # failed)" and is caught by the check below. Of the two legs
                # write_source still attempts, only the doc row is fatal at
                # this CLI layer; the vector leg is optional and fails on its
                # own in any deployment without an embedding backend. Treating
                # that as fatal aborted the whole file and skipped the audit
                # row below -- the ingest looked successful and left no actor
                # trail.
                doc_status = receipt["stores"].get("documents")
                # A doc-less deployment is a supported shape: `write_source`
                # deliberately keeps going and the vector leg carries the
                # ingest. Requiring the doc row there would report a file as
                # failed AFTER its vector was persisted, and skip the audit
                # row on the way out. Fatal only when nothing landed.
                if not source_write_confirmed(receipt["stores"]):
                    # The document status names only the skipped leg. The graph status has the cause.
                    graph_status = str(receipt["stores"].get("graph") or "")
                    cause = f" ({graph_status})" if graph_status.startswith("error") else ""
                    raise RuntimeError(f"source record failed: {doc_status}{cause}")
                vector_status = receipt["stores"].get("vector")
                if vector_status and str(vector_status).startswith("error"):
                    _say((f"  vector leg failed for {source_id}: {vector_status}", "yellow"))

                if docs.available:
                    # Audit row carries the same actor as the source metadata.
                    try:
                        docs.log_event(
                            "ingest",
                            subject_id=principal.user_id,
                            details={"source_id": source_id, "pack_id": target_pack_id},
                        )
                    except Exception as exc:  # noqa: BLE001
                        # Audit is best-effort by contract: a failed audit row
                        # must not lose an otherwise-good ingest. But it must
                        # not vanish either -- silently swallowing it lets an
                        # actor-less ingest report success.
                        _say((f"  audit record failed for {source_id}: ", "yellow"), _console_error_text(exc, "yellow"))

            ok_count += 1
            _say("  ", ("OK", "green"), f" {file.name} ({len(text)} chars) pack={target_pack_id}")
        except Exception as exc:
            fail_count += 1
            _say("  ", ("FAIL", "red"), f" {file.name}: ", _console_error_text(exc))

    console.print(f"\n[bold green]Ingested {ok_count}/{len(files)} files.[/bold green]")
    _report_embedding_usage(usage_before, PROCESS_USAGE.snapshot(), local_only=not cfg.openai_api_bases)
    # #189: an empty file is skipped above (neither ok_count nor fail_count),
    # not a failure -- only this except-branch counter may flip the exit code.
    _exit_if_partial_failure(fail_count > 0)


# ---------------------------------------------------------------------------
# claim-status
# ---------------------------------------------------------------------------


@main.command("claim-status")
@click.argument("node_id")
@click.argument("status", type=click.Choice(["candidate", "validated", "promoted", "rejected"]))
def claim_status(node_id: str, status: str) -> None:
    """Change the STATUS of the stored claim NODE_ID.

    candidate goes to validated, validated to promoted, any status to rejected, and rejected
    to candidate. promoted needs evidence with supports in the same pack. The result is one
    line of JSON. A refused change writes nothing and exits with 1. When a store does not
    have the new status yet, the command exits with 3: run it again.
    """
    from opencrab.auth import principal_scope, require_local_principal
    from opencrab.common.graph_identity import NodeIdentityConflict
    from opencrab.config import get_settings
    from opencrab.locking import write_lock
    from opencrab.ontology.builder import (
        GRAPH_WRITE_NOT_CONFIRMED,
        OntologyBuilder,
        graph_write_failed,
    )
    from opencrab.ontology.claim_status import STALE, ClaimStatusError
    from opencrab.pack.ownership import PackForbiddenError, PackNotFoundError
    from opencrab.pack.prepared_write import plan_claim_status, prepared_write
    from opencrab.stores._pg_data_dir import check_data_dir

    try:
        principal = require_local_principal()
    except RuntimeError as exc:
        _say((str(exc), "red"))
        raise SystemExit(1) from exc
    stores = _make_stores(get_settings(), graph=True, vector=True, doc=True, sql=True, embeds=True)
    try:
        check_data_dir(stores.sql, stores.graph, stores.doc, stores.vector)
        builder = OntologyBuilder(stores.graph, stores.doc, stores.sql, vec=stores.vector)
        plan = partial(plan_claim_status, builder, vector=stores.vector, sql=stores.sql, node_id=node_id, status=status)
        with principal_scope(principal), prepared_write("cli: claim-status", plan, write_lock):
            result = builder.set_claim_status(node_id, status)
        if graph_write_failed(result["stores"]):
            result = {"error": GRAPH_WRITE_NOT_CONFIRMED, **result}
    except NodeIdentityConflict:
        result = {"error": STALE, "node_id": node_id}
    except ClaimStatusError as exc:
        result = {"error": str(exc), "node_id": node_id}
    except (PackForbiddenError, PackNotFoundError):
        result = {"error": "PACK_NOT_WRITABLE: not the pack owner", "node_id": node_id}
    except Exception as exc:  # noqa: BLE001 -- the store text can hold values (#897)
        _say(("claim-status failed: ", "red"), _console_error_text(exc))
        raise SystemExit(1) from exc
    click.echo(json.dumps(result, ensure_ascii=False))
    if "error" in result:
        raise SystemExit(1)
    _exit_if_partial_failure("partial" in result)


# ---------------------------------------------------------------------------
# extract
# ---------------------------------------------------------------------------


@main.command()
@click.argument("path", type=_PathArg(exists=True))
@click.option("--recursive", "-r", is_flag=True, default=False)
@click.option("--extension", "-e", default=".md,.txt,.py", show_default=True)
@click.option("--model", default="claude-haiku-4-5-20251001", show_default=True, help="Claude model for extraction.")
@click.option("--dry-run", is_flag=True, default=False, help="Extract but do not write to stores.")
@click.option("--api-key", default=None, envvar="ANTHROPIC_API_KEY", help="Anthropic API key.")
@click.option(
    "--pack-id",
    "pack_id",
    default=None,
    help="Destination pack_id. Defaults to the caller's default pack.",
)
def extract(
    path: str,
    recursive: bool,
    extension: str,
    model: str,
    dry_run: bool,
    api_key: str | None,
    pack_id: str | None,
) -> None:
    """LLM-extract ontology nodes/edges from files and write to the graph."""
    from opencrab.auth import principal_scope, require_local_principal
    from opencrab.config import get_settings
    from opencrab.grammar.causal import fold_warnings
    from opencrab.locking import write_lock
    from opencrab.ontology.builder import (
        OntologyBuilder,
        store_write_failures,
        store_write_succeeded_for,
    )
    from opencrab.ontology.extractor import LLMExtractor
    from opencrab.pack.ownership import resolve_write_pack
    from opencrab.stores._pg_data_dir import check_data_dir

    if not api_key:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        console.print("[red]ANTHROPIC_API_KEY not set. Pass --api-key or set the env var.[/red]")
        raise SystemExit(1)

    # #145: only the writing path needs an actor. --dry-run writes nothing, so
    # requiring a bootstrapped local user there would break a command that
    # works today. Ordered AFTER the argument checks above and BEFORE any store
    # is opened: a missing API key is the more specific failure and should be
    # what the operator sees, but a missing local user must still stop the run
    # before anything is written rather than partway through extraction.
    principal = None
    if not dry_run:
        try:
            principal = require_local_principal()
        except RuntimeError as exc:
            _say((str(exc), "red"))
            raise SystemExit(1) from exc

    cfg = get_settings()
    builder = target_pack_id = None
    if not dry_run:  # 미리보기는 저장소를 쓰지 않는다. 새 폴더에 파일을 만들지 않게 열지도 않는다(#973).
        stores = _make_stores(cfg, graph=True, doc=True, sql=True)
        graph, doc, sql = stores.graph, stores.doc, stores.sql
        builder = OntologyBuilder(graph, doc, sql)
        target_pack_id = resolve_write_pack(sql, principal, pack_id)
    extractor = LLMExtractor(api_key=api_key, model=model)

    extensions = [e.strip() for e in extension.split(",")]
    files, refused = _discover_source_files(path, recursive, extension, cfg.local_data_dir)
    _report_refused_sources(refused, cfg.local_data_dir)

    if not files:
        if not refused:
            _say((f"No files with extensions {extensions} found.", "yellow"))
        return

    if not dry_run:
        # Before the paid extraction, not at its first write (#947).
        check_data_dir(sql, graph, doc)
    console.print(f"[cyan]Extracting ontology from {len(files)} file(s)...[/cyan]")

    total_nodes = 0
    total_edges = 0
    total_errors = 0
    total_node_write_failures = 0
    total_edge_write_failures = 0
    started: dict[str, Any] = {}

    for file in files:
        _say("\n", (file.name, "bold"))
        try:
            if not dry_run:
                # The extraction takes long, so the first read of the incarnation comes before it.
                _require_same_pack(started, builder, principal, target_pack_id)
            result = extractor.extract_from_file(file)
            if getattr(result, "skipped_empty", False):
                _say(("  Skipped empty file", "yellow"))
                continue
            console.print(f"  nodes={len(result.nodes)} edges={len(result.edges)}", end="")
            if result.errors:
                console.print(f" [yellow]warn={len(result.errors)}[/yellow]")
                total_errors += len(result.errors)
            else:
                console.print()

            if not dry_run:
                with principal_scope(principal), write_lock():
                    _require_same_pack(started, builder, principal, target_pack_id)
                    for node in result.nodes:
                        try:
                            res = builder.add_node(
                                space=node.space,
                                node_type=node.node_type,
                                node_id=node.node_id,
                                properties=node.properties,
                                pack_id=target_pack_id,
                            )
                            stores = res.get("stores") if isinstance(res, dict) else None
                            if not isinstance(stores, dict):
                                stores = {}
                            if not store_write_succeeded_for(stores, "node"):
                                detail = "; ".join(store_write_failures(stores)) or "no store confirmed the write"
                                _say((f"    node {node.node_id} not stored: {detail}", "red"))
                                total_node_write_failures += 1
                        except Exception as exc:
                            _say((f"    node {node.node_id}: ", "red"), _console_error_text(exc, "red"))
                            total_node_write_failures += 1

                    edge_warnings: list[tuple[str, str]] = []
                    for edge in result.edges:
                        try:
                            res = builder.add_edge(
                                from_space=edge.from_space,
                                from_id=edge.from_id,
                                relation=edge.relation,
                                to_space=edge.to_space,
                                to_id=edge.to_id,
                                properties=edge.properties,
                                pack_id=target_pack_id,
                            )
                            stores = res.get("stores") if isinstance(res, dict) else None
                            if not isinstance(stores, dict):
                                stores = {}
                            if not store_write_succeeded_for(stores, "edge"):
                                detail = "; ".join(store_write_failures(stores)) or "no store confirmed the write"
                                _say((f"    edge {edge.from_id}→{edge.to_id} not stored: {detail}", "red"))
                                total_edge_write_failures += 1
                            elif warnings := res.get("warnings"):
                                edge_warnings.extend((f"{edge.from_id}→{edge.to_id}", text) for text in warnings)
                        except Exception as exc:
                            _say((f"    edge {edge.from_id}→{edge.to_id}: ", "yellow"),
                                 _console_error_text(exc, "yellow"))
                            total_edge_write_failures += 1
                    for name, text in fold_warnings(edge_warnings):
                        _say((f"    edge {name}: {text}", "yellow"))

            total_nodes += len(result.nodes)
            total_edges += len(result.edges)
        except Exception as exc:
            console.print("  [red]FAIL:[/red]", _console_error_text(exc, "red"))
            total_errors += 1

    mode_label = "[dim](dry-run)[/dim]" if dry_run else ""
    if total_node_write_failures == 0 and total_edge_write_failures == 0:
        console.print(
            f"\n[bold green]Done {mode_label}[/bold green] — "
            f"nodes={total_nodes} edges={total_edges} errors={total_errors}",
            soft_wrap=True,
        )
    else:
        console.print(
            f"\n[bold red]Done with store failures {mode_label}[/bold red] — "
            f"nodes={total_nodes} attempted ({total_node_write_failures} not stored) "
            f"edges={total_edges} attempted ({total_edge_write_failures} not stored) "
            f"errors={total_errors}",
            soft_wrap=True,
        )

    # #189: extraction failures (exceptions and `ExtractionResult.errors`,
    # both folded into total_errors) and store-write failures each mean at
    # least one file did not fully make it into the graph -- any of them
    # must flip the exit code.
    _exit_if_partial_failure(
        bool(total_errors or total_node_write_failures or total_edge_write_failures)
    )


# ---------------------------------------------------------------------------
# query
# ---------------------------------------------------------------------------


@main.command()
@click.argument("question")
@click.option("--spaces", "-s", default=None, help="Comma-separated space IDs to filter.")
@click.option("--limit", "-n", type=click.IntRange(min=1), default=10, show_default=True)
@click.option(
    "--offset", type=click.IntRange(min=0), default=0, show_default=True,
    help="Position inside the window of the first --limit results. Keep the same --limit for the next page.",
)
@click.option("--json-output", is_flag=True, default=False, help="Output raw JSON (legacy list format).")
@click.option(
    "--pack-id",
    "pack_ids",
    multiple=True,
    help="Restrict the query to one or more pack IDs. May be repeated.",
)
@click.option(
    "--pack-family",
    default=None,
    help=(
        "Search a family of packs with one value. Members are the packs you can read "
        "whose ID equals this value or starts with it followed by '-', '.' or '_' "
        "('conv' takes 'conv-a', not 'convx'). Packs you cannot read never join. "
        "Joined with --pack-id (union). Wins over --auto-pack. A family with no "
        "readable pack returns empty results and a warning; it never widens to all "
        "your packs. Must not end with '-', '.' or '_'."
    ),
)
@click.option(
    "--auto-pack/--no-auto-pack",
    default=None,
    help="Also search in the one pack that best fits the question, and give its results in turn with the results of all packs. On by default when no pack is named; --no-auto-pack searches once and is faster.",
)
@click.option(
    "--include-unpackaged",
    is_flag=True,
    default=False,
    help=("Ignored (#147): reads are always scoped to the packs you can read. Passing it prints a warning instead of including unpackaged rows.")
)
@click.option(
    "--show-pack/--hide-pack",
    default=True,
    help="Show pack provenance in human output.",
)
@click.option(
    "--json-envelope",
    is_flag=True,
    default=False,
    help="Output an envelope JSON {question, selected_packs, pack_filter, results}.",
)
@click.option(
    "--valid-at",
    "valid_at",
    default=None,
    help=(
        "Validity time. A date-time needs an offset; a date uses the time zone of each "
        "result unit. Not with --valid-window. (#810, #868)"
    ),
)
@click.option(
    "--known-at",
    "known_at",
    default=None,
    help="Record time with an offset: what the store knew then. Not with --known-seq. (#810, #868)",
)
@click.option(
    "--known-seq",
    "known_seq",
    default=None,
    help="as_of.known_seq of an earlier --json-envelope response. Give it with --epoch. (#810)",
)
@click.option(
    "--epoch",
    "epoch",
    default=None,
    help="as_of.epoch of an earlier --json-envelope response. Give it with --known-seq. (#810)",
)
@click.option(
    "--valid-window",
    "valid_window",
    default=None,
    help=(
        "as_of.valid_window of an earlier --json-envelope response, as JSON. The legacy "
        "--json-output list has no as_of block. (#810)"
    ),
)
def query(
    question: str,
    spaces: str | None,
    limit: int,
    offset: int,
    json_output: bool,
    pack_ids: tuple[str, ...],
    pack_family: str | None,
    auto_pack: bool | None,
    include_unpackaged: bool,
    show_pack: bool,
    json_envelope: bool,
    valid_at: str | None = None,
    known_at: str | None = None,
    known_seq: str | None = None,
    epoch: str | None = None,
    valid_window: str | None = None,
) -> None:
    """Run a hybrid query and print results."""
    from opencrab.auth import require_local_principal
    from opencrab.config import get_settings
    from opencrab.ontology.query import HybridQuery, query_options
    from opencrab.ontology.result_text import dates
    from opencrab.pack.read_scope import assert_registry_covers_graph, read_scope
    from opencrab.services import result_caps
    from opencrab.services.pack_selection import (
        cli_warning_text,
        resolve_packs,
        validate_pack_family,
    )
    from opencrab.services.settled_scope import settle
    from opencrab.versions import search as vsearch
    from opencrab.versions.coords import ReadError

    if not question.strip():
        raise click.BadParameter("it must have text.", param_hint="QUESTION")
    # #585: a bad family name is a usage error, before any store is opened.
    try:
        pack_family = validate_pack_family(pack_family)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--pack-family") from exc

    def version_error(exc: ReadError) -> None:
        # #810 HS1 (design 13): the MCP error names, as JSON on stdout for the envelope.
        if json_envelope or json_output:
            click.echo(json.dumps(exc.payload(), ensure_ascii=False))
        else:
            _say((f"{exc.error}: {exc.detail}", "red"))
        raise SystemExit(1)

    # Text that is not JSON goes to the common check as the raw string. So the pair check
    # (conflicting_coordinates) comes first, as in MCP, and a lone bad value is still
    # invalid_time_value (#868).
    window_arg: Any = valid_window
    if valid_window is not None:
        try:
            window_arg = json.loads(valid_window)
        except ValueError:
            pass
    # The option is text, so a bad value reaches the common check (invalid_known_seq), like
    # the MCP and REST entries, and not a click usage error. Decimal digits become an int.
    seq_arg: Any = known_seq
    if known_seq is not None and known_seq.isascii() and known_seq.isdigit():
        seq_arg = int(known_seq)
    try:
        version_args = vsearch.normalize_args({
            "valid_at": valid_at, "known_at": known_at, "known_seq": seq_arg, "epoch": epoch,
            "valid_window": window_arg,
        })
    except ReadError as exc:
        version_error(exc)

    # #147: CLI query is a read entry point like the MCP/REST ones and must
    # derive its filter from the same readable-pack scope -- previously this
    # command bound no principal at all and had no filter to derive.
    try:
        principal = require_local_principal()
    except RuntimeError as exc:
        _say((str(exc), "red"))
        raise SystemExit(1) from exc

    cfg = get_settings()
    stores = _make_stores(cfg, graph=True, vector=True, doc=True, sql=True)
    vector, graph, docs, sql = stores.vector, stores.graph, stores.doc, stores.sql
    # #1128: also a document store that did not open, so the answer says which steps failed.
    hybrid = stores.hybrid = HybridQuery(vector, graph, doc_store=docs, **query_options(cfg))

    # #147 §3.11: every CLI command that reads data checks the registry/graph
    # reconciliation, not just the 4 server entry points -- this command
    # bypasses those entry points entirely and would otherwise silently
    # return 0 results for an unmigrated deployment instead of refusing.
    # Same operator-facing shape as `serve`: the refusal is a
    # deployment problem with an actionable message, so print it and
    # exit 1 rather than showing a traceback.
    try:
        assert_registry_covers_graph(sql, graph)
    except RuntimeError as exc:
        console.print(_console_error_text(exc, "red"), soft_wrap=True)
        raise SystemExit(1) from exc

    space_filter = [s.strip() for s in spaces.split(",")] if spaces else None

    def compute(scope: frozenset[str]) -> tuple[Any, Any, Any]:
        """The answer for one read scope. #826: it can run again, so it prints nothing."""
        # The store object goes in even when it is not available, as in the MCP and REST
        # entries: the shared file test reads it, and a None would drop the version scope.
        version = vsearch.resolve(graph=graph, docs=docs, vec=vector, sql=sql,
                                  full_scope=scope, args=version_args)
        vkw: dict[str, Any] = {"version": version} if version is not None else {}
        selection = resolve_packs(
            list(pack_ids) if pack_ids else None, auto_pack, include_unpackaged, scope=scope, pack_family=pack_family
        )
        outcome = hybrid.query(
            question=question,
            spaces=space_filter,
            limit=limit,
            pack_ids=selection.effective_pack_ids,
            prefer_pack=selection.auto_pack_active,
            full_scope=scope,
            **vkw,
        )
        return version, selection, outcome

    # #826: a pack that leaves the caller's scope during the search takes its rows with it.
    try:
        version, selection, outcome = settle(lambda: read_scope(sql, principal), compute)
    except ReadError as exc:
        version_error(exc)
    selected_packs = outcome.selected_packs
    auto_pack = selection.auto_pack_active
    for warning in selection.warnings:
        click.echo(cli_warning_text(warning), err=True)
    for sp in selected_packs:
        click.echo(
            f"info: auto-pack prefers '{sp['pack_id']}' (share of the votes={sp['score']:.2f})",
            err=True,
        )

    results = outcome.results[offset:limit]
    # 질의의 경고도 pack 경고와 같은 모양으로 쓴다(#51).
    for warning in (*outcome.warnings, *result_caps.window_warnings(offset, limit)):
        click.echo(f"warning: {warning}", err=True)

    result_dicts = [
        result_caps.cap_query_item(result.to_cap_item(), folded=bool(result.folded_count))
        for result in results
    ]
    selected_packs = [result_caps.cap_selected_pack(pack) for pack in selected_packs]

    # --- Legacy list JSON output (must remain unchanged in shape) ---
    if json_output and not json_envelope:
        legacy_json = json.dumps(result_dicts, indent=2, ensure_ascii=True, default=str)
        if len(legacy_json.encode("utf-8")) + 1 > result_caps.QUERY_RESPONSE_CHAR_BUDGET:
            click.echo(json.dumps(result_caps.response_too_large_error(), ensure_ascii=True))
        else:
            click.echo(legacy_json)
        return

    # --- New envelope output ---
    if json_envelope:
        envelope = {
            "question": question,
            "spaces_filter": space_filter,
            "pack_filter": {
                **selection.packs_searched(outcome.selected_packs, brief=False),
                "auto_pack": bool(auto_pack),
                "include_unpackaged": selection.include_unpackaged_effective,
            },
            "selected_packs": selected_packs,
            "total": len(results),
            "results": result_dicts,
        }
        if selection.pack_family is not None:
            envelope["pack_filter"]["pack_family"] = selection.pack_family
        envelope = result_caps.apply_response_budget(
            envelope,
            offset=offset,
            measure=lambda value: len(
                (json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n").encode("utf-8")
            ),
            # #810 HS1 (design 8.1): a version store reserves the as_of block first.
            **({"reserve": ("as_of", version.as_of(), version.always_as_of())} if version is not None else {}),
        )
        click.echo(json.dumps(envelope, indent=2, ensure_ascii=False, default=str))
        return

    if not results:
        console.print("[yellow]No results found.[/yellow]")
        return

    _say("\n", ("Query:", "bold"), f" {question}")
    if selected_packs:
        sp = selected_packs[0]
        _say((f"Auto-pack prefers pack={sp['pack_id']} score={sp['score']:.2f}", "dim"))
    console.print(f"[dim]Found {len(results)} result(s)[/dim]\n")

    for i, result in enumerate(results, 1):
        pack_label = ""
        if show_pack:
            pid = (result.metadata or {}).get("pack_id") or "?"
            pack_label = f"pack={pid} "
        claim_status = (result.metadata or {}).get("status")
        status_label = f" status={claim_status}" if isinstance(claim_status, str) else ""
        # #1295: the text does not have the dates of the node.
        dates_label = "".join(f" {name}={value}" for name, value in dates(result.metadata).items())
        _say(
            (f"{i}.", "bold cyan"),
            f" [{result.source}] {pack_label}node={result.node_id or '?'} score={result.score:.3f}{status_label}{dates_label}",
        )
        if result.text:
            preview = result.text[:200].replace("\n", " ")
            _say((f"   {preview}...", "dim"))
        console.print()


# ---------------------------------------------------------------------------
# manifest
# ---------------------------------------------------------------------------


def _print_meanings(meanings: dict[str, Any]) -> None:
    def line(name: str, entry: dict[str, Any]) -> None:
        standard = entry.get("standard", "")
        if isinstance(standard, list):
            standard = "; ".join(
                f"{case['term']} from {' or '.join(case['from_type'])} to {' or '.join(case['to_type'])}"
                for case in standard
            )
        click.echo(name + (f" ({standard})" if standard else ""))
        click.echo(f"    {entry['meaning']}")
        if "note" in entry:
            click.echo(f"    {entry['note']}")

    if "space" in meanings:
        line(meanings["space"]["name"], meanings["space"])
        for node_type in meanings["space"]["node_types"]:
            line(node_type["name"], node_type)
        for name, spec in meanings["space"].get("installed_types", {}).items():
            line(name, {"meaning": f"A type of the schema pack {spec['pack']}. Required: {', '.join(spec['required'])}."})
    for name, entry in meanings.get("provenance", {}).items():
        line(f"provenance.{name}", entry)
    for edge in meanings["relations"]:
        line(f"{edge['from_space']} {edge['relation']} {edge['to_space']}", edge)


@main.command()
@click.option("--space", default=None, help="Explain one space: its node types and its relations.")
@click.option("--relation", default=None, help="Explain one relation in every space pair that accepts it.")
@click.option("--json-output", is_flag=True, default=False)
def manifest(space: str | None, relation: str | None, json_output: bool) -> None:
    """Print the MetaOntology OS grammar, or the meaning of a space or a relation."""
    from opencrab.grammar.meanings import GrammarNameError
    from opencrab.grammar.validator import describe_grammar

    try:
        grammar = describe_grammar(space, relation)
    except GrammarNameError as exc:
        raise click.UsageError(str(exc)) from exc

    if json_output:
        click.echo(json.dumps(grammar, indent=2))
        return

    if space is not None or relation is not None:
        _print_meanings(grammar)
        return

    console.print(
        Panel(
            "[bold magenta]MetaOntology OS Grammar[/bold magenta]",
            subtitle="OpenCrab",
        )
    )

    # Spaces
    table = Table(title="Spaces", show_header=True)
    table.add_column("Space ID", style="cyan bold")
    table.add_column("Node Types", style="green")
    table.add_column("Description")
    for space_id, spec in grammar["spaces"].items():
        table.add_row(
            space_id,
            ", ".join(spec["node_types"]),
            spec["description"],
        )
    console.print(table)

    if installed := grammar.get("installed_types"):
        installed_table = Table(title="Installed Schema Packs", show_header=True)
        for column in ("Node Type", "Space ID", "Pack", "Required"):
            installed_table.add_column(column)
        for name, spec in installed.items():
            installed_table.add_row(name, spec["space"], str(spec["pack"]), ", ".join(spec["required"]))
        console.print(installed_table)

    # Meta-edges
    edge_table = Table(title="Meta-Edges", show_header=True)
    edge_table.add_column("From", style="cyan")
    edge_table.add_column("To", style="green")
    edge_table.add_column("Relations")
    for edge in grammar["meta_edges"]:
        edge_table.add_row(
            edge["from_space"],
            edge["to_space"],
            ", ".join(edge["relations"]),
        )
    console.print(edge_table)

    # Impact categories
    impact_table = Table(title="Impact Categories", show_header=True)
    impact_table.add_column("ID", style="yellow bold")
    impact_table.add_column("Name", style="cyan")
    impact_table.add_column("Question")
    for cat in grammar["impact_categories"]:
        impact_table.add_row(cat["id"], cat["name"], cat["question"])
    console.print(impact_table)


# ---------------------------------------------------------------------------
# media adapters
# ---------------------------------------------------------------------------


@main.command("ocr")
@click.argument("path", type=_PathArg(exists=True))
@click.option("--output", "output", "-o", default=None, type=_PathArg(), help="Optional evidence JSON output path.")
@click.option("--backend", default="auto", show_default=True, type=click.Choice(["auto", "easyocr", "tesseract", "metadata"]))
@click.option("--lang", default="eng+kor", show_default=True, help="OCR language list: EasyOCR accepts en/ko, Tesseract accepts eng/kor.")
def ocr_command(path: str, output: str | None, backend: str, lang: str) -> None:
    """Run LocalCrab OCR adapter for one image/document path."""
    from opencrab.media.ocr import run_ocr, write_ocr_evidence

    result = run_ocr(path, backend=backend, lang=lang)
    payload = result.to_evidence()
    if output:
        payload = write_ocr_evidence(result, output)
    console.print_json(json.dumps(payload, ensure_ascii=False, default=str))


@main.command("image-context")
@click.argument("path", type=_PathArg(exists=True))
@click.option("--output", "output", "-o", default=None, type=_PathArg(), help="Optional evidence JSON output path.")
@click.option("--backend", default="auto", show_default=True, type=click.Choice(["auto", "sentence-transformers", "fingerprint"]))
@click.option("--model-name", default="clip-ViT-B-32", show_default=True, help="sentence-transformers model name when available.")
def image_context_command(path: str, output: str | None, backend: str, model_name: str) -> None:
    """Build image context/CLIP-style evidence for one image path."""
    from opencrab.media.image_context import build_image_context, write_image_context

    result = build_image_context(path, backend=backend, model_name=model_name)
    payload = result.to_evidence()
    if output:
        payload = write_image_context(result, output)
    console.print_json(json.dumps(payload, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# export-neo4j-pack
# ---------------------------------------------------------------------------


@main.command("export-neo4j-pack")
@click.option(
    "--output",
    "-o",
    required=True,
    type=_PathArg(),
    help="Output JSONL path, usually neo4j/opencrab_ingest.jsonl.",
)
@click.option("--pack-id", default=None, help="Optional pack_id/source filter.")
@click.option("--node-limit", default=None, type=int, help="Export at most this many nodes. Default: all nodes.")
@click.option("--edge-limit", default=None, type=int, help="Export at most this many edges. Default: all edges.")
def export_neo4j_pack(
    output: str,
    pack_id: str | None,
    node_limit: int | None,
    edge_limit: int | None,
) -> None:
    """Export graph store snapshot to OpenCrab Pack v1 JSONL.

    Reads the SQLite or PostgreSQL graph that STORAGE_MODE selects. The
    ``neo4j`` in the command and path names is part of the Pack v1 format.

    When a limit leaves rows out, the output and ``export_status.json`` have
    ``truncated: true`` and the full counts, and the exit code stays 0. If the
    node limit leaves nodes out, the file has no edge to a node that is not in
    the file. ``edges_without_nodes`` counts those edges (#1008).

    The nodes, the edges and the counts come from separate reads. They can
    disagree when another process writes during the export.
    """
    from opencrab.auth import require_local_principal
    from opencrab.config import get_settings
    from opencrab.pack import export_neo4j_opencrab_ingest
    from opencrab.pack.read_scope import assert_registry_covers_graph, read_scope

    # #147: this command used to dump the whole graph store with no principal
    # bound and no scope applied at all -- #143 rules out an "admin bypass"
    # exemption for CLI tools, so it is scoped like every other read entry
    # point, not left as a bulk-export escape hatch.
    try:
        principal = require_local_principal()
    except RuntimeError as exc:
        _say((str(exc), "red"))
        raise SystemExit(1) from exc

    cfg = get_settings()
    stores = _make_stores(cfg, graph=True, sql=True)
    graph, sql = stores.graph, stores.sql
    # Same operator-facing shape as `serve`: the refusal is a
    # deployment problem with an actionable message, so print it and
    # exit 1 rather than showing a traceback.
    try:
        assert_registry_covers_graph(sql, graph)
    except RuntimeError as exc:
        console.print(_console_error_text(exc, "red"), soft_wrap=True)
        raise SystemExit(1) from exc
    scope = read_scope(sql, principal)
    status = export_neo4j_opencrab_ingest(
        graph,
        output,
        pack_id=pack_id,
        node_limit=node_limit,
        edge_limit=edge_limit,
        scope=scope,
    )
    console.print_json(json.dumps(status, ensure_ascii=False))


# ---------------------------------------------------------------------------
# assemble-pack-v1
# ---------------------------------------------------------------------------


@main.command("assemble-pack-v1")
@click.argument("source_dir", type=_PathArg(exists=True, file_okay=False, dir_okay=True))
@click.option("--output", "output", "-o", required=True, type=_PathArg(), help="Output ZIP path.")
@click.option("--pack-id", required=True, help="OpenCrab Pack id.")
@click.option("--title", default=None, help="Human-readable pack title.")
def assemble_pack_v1_command(source_dir: str, output: str, pack_id: str, title: str | None) -> None:
    """Assemble an OpenCrab Pack v1 ZIP from a staging directory."""
    from opencrab.pack import assemble_pack_v1

    status = assemble_pack_v1(source_dir, output, pack_id=pack_id, title=title)
    console.print_json(json.dumps(status, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# packs group
# ---------------------------------------------------------------------------


@main.group()
def packs() -> None:
    """Inspect and maintain local OpenCrab packs."""


@contextlib.contextmanager
def _pack_termination():
    """Let the first SIGTERM unwind the transfer. Ignore repeats during cleanup."""
    import signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def terminate(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(143)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@packs.command("import")
@click.argument("file", type=_PathArg(), metavar="FILE.zip")
@click.option("--pack-id", metavar="NAME", help="새 팩 이름을 지정한다.")
@click.option("--new-ids", is_flag=True, help="복제 규칙으로 콘텐츠 id를 바꾼다.")
@click.option("--apply", is_flag=True, help="확인을 마친 뒤 새 비공개 팩에 쓴다.")
def packs_import(file: str, pack_id: str | None, new_ids: bool, apply: bool) -> None:
    """내보낸 팩을 확인한다. 기본은 쓰지 않는다."""
    from opencrab.config import get_settings
    from opencrab.pack import export, importer
    from opencrab.versions.admin import AdminError

    _show_run_log(importer.__name__)
    try:
        with _pack_termination():
            result = importer.import_pack(get_settings(), Path(file), pack_id,
                                          new_ids=new_ids, apply=apply)
    except AdminError as exc:
        result = exc.payload()
    except Exception as exc:
        result = AdminError("io_error", export.error_detail(exc)).payload()
    click.echo(json.dumps(result, ensure_ascii=False))
    if "error" in result:
        raise SystemExit(1)


@packs.command("export")
@click.argument("pack")
@click.option("-o", "--output", required=True, type=_PathArg(), metavar="FILE.zip", help="새 ZIP 파일을 지정한다.")
def packs_export(pack: str, output: str) -> None:
    """읽을 수 있는 팩 하나의 그래프와 원문을 Pack v1 ZIP으로 내보낸다."""
    from opencrab.config import get_settings
    from opencrab.pack import export
    from opencrab.versions.admin import AdminError

    _show_run_log(export.__name__)
    try:
        with _pack_termination():
            result = export.export_pack(get_settings(), pack, Path(output))
    except AdminError as exc:
        result = exc.payload()
    except Exception as exc:
        result = AdminError(export.error_name(exc), export.error_detail(exc)).payload()
    click.echo(json.dumps(result, ensure_ascii=False))
    if "error" in result:
        raise SystemExit(1)


@packs.command("move-nodes")
@click.option("--from", "source", default=None, help="원 팩 id를 지정한다.")
@click.option("--to", "target", default=None, help="목적 팩 id를 지정한다.")
@click.option("--node-id", "node_ids", multiple=True, help="이동할 노드 id를 지정한다.")
@click.option("--node-ids-file", type=_PathArg(exists=True, dir_okay=False), default=None)
@click.option("--node-type", default=None)
@click.option("--space", default=None)
@click.option("--where", "conditions", multiple=True, help="최상위 속성 조건 KEY=VALUE를 지정한다.")
@click.option("--with-neighbors", is_flag=True)
@click.option("--batch-rows", type=click.IntRange(min=1), default=500, show_default=True)
@click.option("--apply", "apply_changes", is_flag=True)
@click.option("--manifest", type=_PathArg(dir_okay=False), default=None)
@click.option("--manifest-sha256", default=None, help="적용 결과의 외부 원장 SHA256을 지정한다.")
@click.option("--backup-to", type=_PathArg(), default=None)
@click.option("--resume", is_flag=True)
@click.option("--reverse", is_flag=True)
def packs_move_nodes(source, target, node_ids, node_ids_file, node_type, space, conditions,
                     with_neighbors, batch_rows, apply_changes, manifest, manifest_sha256, backup_to, resume, reverse):
    """노드 id를 보존해 팩 소속을 옮긴다. 기본 동작은 dry run이다."""
    import hashlib
    import sqlite3

    from opencrab.auth import require_local_principal
    from opencrab.config import get_settings
    from opencrab.pack.move import LOCATOR_NOTICE, MoveNodes, validate_selection

    replay = resume or reverse
    selection = (source is not None or target is not None or node_ids or node_ids_file is not None
                 or node_type is not None or space is not None or conditions or with_neighbors)
    from click.core import ParameterSource

    explicit_batch = click.get_current_context().get_parameter_source("batch_rows") == ParameterSource.COMMANDLINE
    if resume and reverse or replay and (apply_changes or selection or explicit_batch):
        raise click.UsageError("재개와 역방향은 선택 옵션 및 --apply와 함께 쓰지 않는다.")
    try:
        validate_selection(node_ids or node_ids_file, node_type, space, conditions)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    if replay and not manifest_sha256:
        raise click.UsageError("재개와 역방향에는 --manifest-sha256이 필요하다.")
    if manifest_sha256 and not replay:
        raise click.UsageError("--manifest-sha256은 재개와 역방향에만 쓴다.")
    if (apply_changes or replay) and not (manifest and backup_to):
        raise click.UsageError("쓰기에는 --manifest와 --backup-to가 필요하다.")
    if not replay and (not source or not target):
        raise click.UsageError("--from과 --to가 필요하다.")
    if not apply_changes and not replay and (manifest or backup_to):
        raise click.UsageError("dry run에는 원장과 백업 경로를 지정하지 않는다.")
    where = []
    for condition in conditions:
        key, separator, value = condition.partition("=")
        if not key or not separator:
            raise click.UsageError("--where는 KEY=VALUE 형식이다.")
        where.append((key, value))
    try:
        if replay and hashlib.sha256(Path(manifest).read_bytes()).hexdigest() != manifest_sha256:
            raise ValueError("manifest_digest_mismatch")
        cfg = get_settings()
        if not cfg.single_sqlite_file:
            raise RuntimeError("single_sqlite_required")
        preview = not (apply_changes or replay)
        if preview:
            _keep_wal(cfg)
        principal = require_local_principal()
        stores = _make_stores(cfg, graph=True, vector=True, doc=True, sql=True, preview=preview)
        mover = MoveNodes(stores.doc._shared, stores.graph, stores.doc, stores.vector, principal, settings=cfg)
        _show_run_log("opencrab.pack.move")
        if replay:
            result = mover.resume(manifest, manifest_sha256=manifest_sha256, backup_to=backup_to, reverse=reverse)
            result["mode"] = "reverse" if reverse else "resume"
        else:
            ids = list(node_ids)
            if node_ids_file:
                ids.extend(line for line in Path(node_ids_file).read_text().split("\n") if line)
            plan = mover.plan(source, target, node_ids=ids, node_type=node_type, space=space,
                              where=where, with_neighbors=with_neighbors, batch_rows=batch_rows)
            result = {"mode": "apply" if apply_changes else "dry_run", "from": source, "to": target,
                      "selected": plan["selected"], "expanded": plan["expanded"], "rows": len(plan["entries"]),
                      "logical_targets": plan["logical_targets"],
                      "locators_invalidated": plan["locators_invalidated"],
                      "blocked": [], "conflicts": [], "verified": False}
            if plan["locators_invalidated"]:
                result["locator_notice"] = LOCATOR_NOTICE
            if apply_changes:
                result.update(mover.apply(plan, manifest=manifest, backup_to=backup_to,
                                         on_manifest=lambda receipt: click.echo(json.dumps(receipt), err=True)))
        console.print_json(json.dumps(result, ensure_ascii=False))
    except (RuntimeError, ValueError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
        failure = {"verified": False, "conflicts": [str(exc)]}
        if getattr(exc, "operation_id", None):
            failure["operation_id"] = exc.operation_id
        if getattr(exc, "index_notice", None):
            failure["index_notice"] = exc.index_notice
        if getattr(exc, "manifest_sha256", None):
            failure.update(manifest=exc.manifest_path, manifest_sha256=exc.manifest_sha256)
        console.print_json(json.dumps(failure, ensure_ascii=False))
        raise SystemExit(1) from exc


@packs.command("list")
def packs_list() -> None:
    """List the packs that you can read.

    The pack registry gives the packs. The version, the counts and the path come
    from the manifest under <local_data_dir>/packs/ and stay empty without one (#1057).

    A line per pack follows the table: is_owner, created_at, ingested_at and
    updated_at from the pack registry (#504). The times are UTC. null is not known.
    """
    from opencrab.auth import require_local_principal
    from opencrab.config import get_settings
    from opencrab.ontology.pack_registry import candidate_titles, load_candidates
    from opencrab.pack.ownership import list_packs_for, origin_fields
    from opencrab.pack.read_scope import assert_registry_covers_graph

    # #147: the queries read the packs of the scope only. An unfiltered list here
    # would show someone else's private pack (invariant 7) with its title, counts
    # and path.
    try:
        principal = require_local_principal()
    except RuntimeError as exc:
        _say((str(exc), "red"))
        raise SystemExit(1) from exc

    cfg = get_settings()
    stores = _make_stores(cfg, graph=True, sql=True)
    graph, sql = stores.graph, stores.sql
    # #147 §3.11: this is a read entry point that bypasses the 4 server
    # entry points entirely -- without its own call here, an unmigrated
    # deployment would just silently list an empty/partial registry instead
    # of refusing to start.
    # Same operator-facing shape as `serve`: the refusal is a
    # deployment problem with an actionable message, so print it and
    # exit 1 rather than showing a traceback.
    try:
        assert_registry_covers_graph(sql, graph)
    except RuntimeError as exc:
        console.print(_console_error_text(exc, "red"), soft_wrap=True)
        raise SystemExit(1) from exc
    rows = {row["pack_id"]: row for row in list_packs_for(sql, principal)}
    if not rows:
        _say((f"No readable packs in the pack registry of {cfg.local_data_dir}", "yellow"))
        return
    readable = [rows[pack_id] for pack_id in sorted(rows)]
    registry = load_candidates(readable, cfg.local_data_dir, graph)
    titles = candidate_titles(readable, cfg.local_data_dir, graph, registry)

    table = Table(title="OpenCrab Packs", show_header=True, header_style="bold cyan")
    table.add_column("pack_id", style="bold")
    table.add_column("title")
    table.add_column("version")
    table.add_column("nodes", justify="right")
    table.add_column("edges", justify="right")
    table.add_column("path")

    for pack in registry:
        missing = "?" if pack.has_manifest else ""
        cells = (pack.pack_id, titles[pack.pack_id][:60], pack.version, pack.counts.get("nodes", missing),
                 pack.counts.get("edges", missing), pack.path if pack.has_manifest else "")
        table.add_row(*(Text(str(cell)) for cell in cells))
    console.print(table)
    # The table has no room for three timestamps on a narrow terminal.
    for pack in registry:
        fields = " ".join(
            f"{name}={json.dumps(value).strip(chr(34))}"
            for name, value in origin_fields(rows[pack.pack_id], principal.user_id).items()
        )
        console.print(f"{pack.pack_id}: {fields}", markup=False, highlight=False, soft_wrap=True)


@packs.command("show")
@click.argument("pack_id")
def packs_show(pack_id: str) -> None:
    """Show the registry texts and the manifest summary of one pack that you can read.

    A value that only the manifest has is null for a pack without one (#1057).
    """
    from opencrab.auth import require_local_principal
    from opencrab.config import get_settings
    from opencrab.ontology.pack_registry import candidate_titles, load_candidates
    from opencrab.pack.ownership import list_packs_for
    from opencrab.pack.read_scope import assert_registry_covers_graph

    try:
        principal = require_local_principal()
    except RuntimeError as exc:
        _say((str(exc), "red"))
        raise SystemExit(1) from exc

    cfg = get_settings()
    stores = _make_stores(cfg, graph=True, sql=True)
    graph, sql = stores.graph, stores.sql
    # Same operator-facing shape as `serve`: the refusal is a
    # deployment problem with an actionable message, so print it and
    # exit 1 rather than showing a traceback.
    try:
        assert_registry_covers_graph(sql, graph)
    except RuntimeError as exc:
        console.print(_console_error_text(exc, "red"), soft_wrap=True)
        raise SystemExit(1) from exc
    # #147: a pack outside the caller's scope must produce the SAME "not
    # found" message and exit code as a pack_id that does not exist at all
    # (#143 invariant 7) -- so only the readable rows are searched, and there
    # is no separate "forbidden" branch that would let the two cases be told
    # apart from the outside.
    row = next((row for row in list_packs_for(sql, principal) if row["pack_id"] == pack_id), None)
    if row is None:
        _say((f"Pack '{pack_id}' not found in the packs that you can read.", "red"))
        raise SystemExit(1)
    [pack] = load_candidates([row], cfg.local_data_dir, graph)

    info = {
        "pack_id": pack.pack_id,
        "title": candidate_titles([row], cfg.local_data_dir, graph, [pack])[pack_id],
        "version": pack.version if pack.has_manifest else None,
        "description": pack.description,
        "source": {
            "label": pack.source_label,
            "url": pack.source_url,
        },
        "counts": pack.counts if pack.has_manifest else None,
        "path": str(pack.path) if pack.has_manifest else None,
        "manifest_path": str(pack.manifest_path) if pack.has_manifest else None,
    }
    console.print_json(json.dumps(info, ensure_ascii=False, default=str))


@contextlib.contextmanager
def _pack_file(cfg: Any, legacy_name: str, purpose: str | None) -> Iterator[tuple[Path, Any]]:
    """Bind the SQLite file that a pack maintenance command reads (#686).

    Yields the legacy file and None, or with ``SINGLE_SQLITE_FILE`` the single
    file and its open shared object. Single mode does not read legacy files in
    the root. ``purpose`` also holds write.lock to the end of the block. A
    refused binding or root leaves no write.lock.
    """
    from opencrab.locking import write_lock
    from opencrab.stores._single_file import reject_single_root
    from opencrab.stores.factory import hold_single_file

    path = Path(cfg.local_data_dir) / legacy_name
    if not cfg.single_sqlite_file:
        reject_single_root(cfg.local_data_dir)
        if not path.exists():
            _say((f"{legacy_name} not found: {path}", "red"))
            raise SystemExit(1)
    with contextlib.ExitStack() as stack:
        try:
            # The single file opens before write.lock (assert_lifetime_lock_order).
            shared = stack.enter_context(hold_single_file(cfg))
            if purpose is not None:
                stack.enter_context(write_lock(cfg.local_data_dir, purpose=purpose))
            if shared is None:
                reject_single_root(cfg.local_data_dir)  # 잠금을 기다리는 동안 단일 파일이 되었을 수 있다(#973).
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            err_console.print(_console_error_text(exc, "red"))
            raise SystemExit(1) from exc
        if shared is None:
            yield path, None
            return
        try:
            yield Path(shared.db_path), shared
        except Exception as exc:  # noqa: BLE001 -- the unit of work rolled back; report and fail
            err_console.print("[red]The command failed:[/red]", _console_error_text(exc, "red"))
            raise SystemExit(1) from exc


@packs.command("backfill-pack-id")
@click.option(
    "--assume-pack-id",
    "assume_pack_id",
    default=None,
    help="Assign this pack_id to every node/edge without one (escape hatch).",
)
@click.option(
    "--dry-run/--no-dry-run",
    "dry_run",
    default=None,
    help="Explicit dry-run toggle. Defaults to true; --apply is required to mutate.",
)
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    default=False,
    help="Apply changes. Without this flag the command runs in dry-run mode.",
)
def packs_backfill_pack_id(
    assume_pack_id: str | None,
    dry_run: bool | None,
    apply_changes: bool,
) -> None:
    """Back-fill ``properties.pack_id`` on graph nodes/edges (default dry-run).

    Default mode infers pack_id from any ``/packs/<id>/`` path stored in
    ``properties.source_path`` / ``source_id`` / ``node_id`` / ``id``.
    ``--assume-pack-id X`` fills every still-empty entry with X.

    ``--apply`` holds write.lock from the plan to the end of the write (#630).
    It waits for another holder up to WRITE_LOCK_TIMEOUT and exits 1 with the
    holder message on timeout. Other writers wait for this command in turn.
    A dry run does not take write.lock.

    The command writes the graph only. In a five-file layout, --apply refuses
    changes to an incomplete import (``incomplete_import``).
    With ``SINGLE_SQLITE_FILE`` it writes
    nothing and exits 1 when a changed row belongs to a pack that cannot take
    writes (``refused_packs``), when the plan makes a cross-pack edge
    (``new_cross_pack_edges``), or when a document, source or vector of a node
    has no pack or another pack (``owner_conflicts``). It leaves version rows
    alone (#686).
    """
    from opencrab.config import get_settings
    from opencrab.ontology.pack_provenance import resolve_backfill_dry_run
    from opencrab.pack import provenance_backfill

    cfg = get_settings()
    effective_dry_run, warning = resolve_backfill_dry_run(apply_changes, dry_run)
    if warning:
        _say((str(warning), "yellow"))

    # #630: hold write.lock from the plan to the close of the store.
    # Another writer then cannot change the graph between the plan and
    # the write, and cannot see this write inside its own hold. The store
    # bootstrap takes the same lock file again on this thread, which
    # file_lock allows.
    refused = False
    with _pack_file(cfg, "graph.db", None if effective_dry_run else "packs backfill-pack-id") as (db_path, shared):
        if shared is not None:
            if effective_dry_run:
                with shared.read_transaction() as conn:
                    plan = provenance_backfill.plan_single(conn, assume_pack_id, cfg.vector_collection)
                summary = plan.summary
            else:
                plan, summary = provenance_backfill.apply_single(cfg, shared, assume_pack_id)
            refused = plan.refused
        elif effective_dry_run:
            summary = provenance_backfill.read_plan(db_path, assume_pack_id)
        else:
            summary = _backfill_five_files(cfg, provenance_backfill.read_plan(db_path, assume_pack_id))

    # The plan has one record for each owned row. Rich highlighting multiplies the memory of a large plan.
    click.echo(json.dumps(summary, ensure_ascii=False, indent=2))
    if refused:
        why = "see refused_packs, new_cross_pack_edges and owner_conflicts."
        if summary["owner_conflicts"]:
            counts = ", ".join(f"{name}={entry['count']}" for name, entry in summary["owner_conflicts"].items())
            why += (f" Nodes with a document, source or vector of no pack or of another pack: {counts}."
                    " If you gave --assume-pack-id and those rows have the correct pack, give that pack."
                    " The option does not change a pack that a path gives."
                    " This command cannot repair the other rows, because it writes the graph only."
                    " If you have the input of every pack, load all packs into a new empty store."
                    " If you do not, no command repairs these rows now, and the store stays as it is.")
        if not effective_dry_run:
            _say((f"Nothing was written: {why}", "red"), to=err_console)
            raise SystemExit(1)
        _say((f"Dry-run only. --apply refuses this plan: {why}", "yellow"))
    elif effective_dry_run:
        console.print(
            "[dim]Dry-run only. Re-run with --apply to persist these changes.[/dim]"
        )


def _backfill_five_files(cfg: Any, plan: dict[str, Any]) -> dict[str, Any]:
    """Write one ``backfill-pack-id`` plan to graph.db. The caller holds write.lock."""
    from dataclasses import asdict

    from opencrab.pack.provenance_backfill import touches_import
    from opencrab.stores.factory import make_graph_store

    registry = Path(cfg.local_data_dir) / "opencrab.db"
    try:
        if touches_import(registry, plan["records"]):
            raise click.ClickException("incomplete_import: 미완료 불러오기에 속한 행이 있어 아무것도 쓰지 않았습니다.")
    except (OSError, sqlite3.Error) as exc:
        raise click.ClickException("등록부를 확인하지 못해 아무것도 쓰지 않았습니다.") from exc
    graph = make_graph_store(cfg)
    try:
        if not graph.available:
            raise RuntimeError("target graph store is not available")
        receipt = asdict(graph.backfill_pack_provenance(plan["records"])) if plan["records"] else None
        # #504: the rows now belong to these packs. A missing registry file has no pack row.
        gained = {r["proposed_pack_id"] for r in plan["records"]
                  if "pack_id" in r["allowed_properties_delta"]["set"]}
        if gained and (Path(cfg.local_data_dir) / "opencrab.db").exists():
            from opencrab.pack.ownership import record_pack_write
            from opencrab.stores.factory import make_sql_store

            try:
                with contextlib.closing(make_sql_store(cfg)) as sql:
                    for pack_id in sorted(gained):
                        record_pack_write(sql, pack_id, ingested=True)
            except Exception as exc:  # noqa: BLE001 -- the rows are already stored
                err_console.print(
                    f"[yellow]Pack write times were not recorded: {type(exc).__name__}[/yellow]")
    finally:
        graph.close()
    return {**plan, "dry_run": False, "receipt": receipt}


def _optional_store(cfg: Any, kind: str, *, preview: bool = False) -> Any:
    """Build one content store for ``packs repair-registry``, or ``None``.

    Construction itself can raise (a vector backend whose embedding backend
    does not match it, a driver that is not installed). For this command that
    must not be fatal: every probe treats a missing store as "cannot tell",
    which the repair pass reports as a skip, so a store that will not open
    costs precision rather than the whole run. Returning ``None`` says exactly
    what happened -- there is no store to ask.
    """
    try:
        return getattr(_make_stores(cfg, **{kind: True}, preview=preview), kind)
    except Exception as exc:  # noqa: BLE001 -- a store we cannot build is one we cannot ask
        from opencrab.observability.error_origin import type_or_action
        from opencrab.stores.sqlite_vec_store import VectorTableMismatchError

        # 벡터 표 오류의 문장은 설정과 표의 이름이다. 운영자의 화면에만 싣는다(#693).
        why = f"{type(exc).__name__}: {exc}" if isinstance(exc, VectorTableMismatchError) else type_or_action(exc)
        _say((f"{kind} store unavailable ({why}); rows needing it will be reported as unverifiable.", "yellow"))
        return None


@packs.command("repair-registry")
@click.option(
    "--older-than",
    "older_than_seconds",
    # Non-negative only. A negative threshold is not a wider window, it is NO
    # window: every row that is not dated in the future compares as older, so
    # the pass would act on a `creating` row that a pack_create is holding
    # right now and demote a pack mid-creation. That threshold is the only
    # thing keeping this pass off in-flight rows, and a typed minus sign
    # should not be able to remove it.
    type=click.IntRange(min=0),
    default=3600,
    show_default=True,
    help=(
        "Only act on incomplete rows whose updated_at is at least this many "
        "seconds old. 0 removes the age limit, so the pass also acts on a row that "
        "a pack_create is holding right now -- use it only with pack writes "
        "stopped. A row with a future or unreadable updated_at stays as it is."
    ),
)
@click.option(
    "--promote",
    "promote_pack_id",
    default=None,
    help="Promote exactly this one partial pack to ready (requires a positive graph-anchor probe).",
)
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    default=False,
    help="Apply changes. Without this flag the command runs in dry-run mode.",
)
def packs_repair_registry(
    older_than_seconds: int,
    promote_pack_id: str | None,
    apply_changes: bool,
) -> None:
    """Repair stale ``creating``/``partial`` registry rows (default dry-run).

    Never deletes a registry row (#170). A stale
    ``creating`` row is demoted to ``partial``, or left alone when the graph
    store cannot be asked (a fork's row is demoted without that check). It is never promoted: its graph anchor does not
    prove that its content is complete (#939). Until then, in SQLite, its owner
    can continue it with the same ``pack_create`` or ``pack_ingest`` request.
    ``partial`` rows get no automatic action -- only ``--promote PACK_ID``
    can move one, exactly one at a time, and only when its graph anchor is
    confirmed present. See ``opencrab.pack.lifecycle.repair_incomplete_packs`` for the
    full policy and its rationale.
    """
    from opencrab.config import get_settings
    from opencrab.pack.lifecycle import repair_incomplete_packs

    cfg = get_settings()
    # The registry itself is this command's subject, so a store it cannot open
    # is a hard failure. The three content stores are not: they only feed
    # `probe_anchor`, which already answers `unknown` for a store it cannot
    # ask, and `repair_incomplete_packs` turns that into "skipped". Building
    # them eagerly would make the recovery command refuse to start in exactly
    # the degraded state it exists for -- a vector backend that raises on
    # construction (a mismatched embedding backend, an uninstalled driver)
    # would block a repair whose decision rests only on the graph probe.
    if not apply_changes:
        _keep_wal(cfg)
    sql = _make_stores(cfg, sql=True, preview=not apply_changes).sql
    if not sql.available:
        console.print("[red]SQL store unavailable.[/red]")
        raise SystemExit(1)
    graph = _optional_store(cfg, "graph", preview=not apply_changes)
    doc = _optional_store(cfg, "doc", preview=not apply_changes)
    vector = _optional_store(cfg, "vector", preview=not apply_changes)
    summary = repair_incomplete_packs(
        sql,
        graph,
        doc,
        vector,
        older_than_seconds=older_than_seconds,
        apply=apply_changes,
        promote=promote_pack_id,
    )

    console.print_json(json.dumps(summary, ensure_ascii=False, default=str))
    if not apply_changes:
        console.print(
            "[dim]Dry-run only. Re-run with --apply to persist these changes.[/dim]"
        )


@packs.command("repair-anchors")
@click.option(
    "--pack-id",
    default=None,
    help="Only repair this one pack_id (default: all ready packs).",
)
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    default=False,
    help="Apply changes. Without this flag the command runs in dry-run mode.",
)
def packs_repair_anchors(
    pack_id: str | None,
    apply_changes: bool,
) -> None:
    """Ensure ready packs have their graph anchor node (#194, default dry-run).

    For every ``ready`` pack whose ``dataset:{pack_id}`` anchor is missing
    from the graph (legacy migration packs, manual deletion, or dumps that
    never contained the anchor), create it from the registry's title/
    description. Idempotent: a present anchor is a no-op. Only ``ready``
    packs are considered; ``creating``/``partial`` are handled by
    ``packs repair-registry``.
    """
    if pack_id is not None:
        if not pack_id.strip():
            raise click.BadParameter(
                "must be non-empty when provided", param_hint="--pack-id"
            )
        pack_ids = [pack_id]
    else:
        pack_ids = None

    from opencrab.config import get_settings
    from opencrab.ontology.builder import OntologyBuilder
    from opencrab.pack.lifecycle import PROBE_UNKNOWN, repair_missing_anchors

    cfg = get_settings()
    if not apply_changes:
        _keep_wal(cfg)
    sql = _make_stores(cfg, sql=True, preview=not apply_changes).sql
    if not sql.available:
        console.print("[red]SQL store unavailable.[/red]")
        raise SystemExit(1)
    graph = _optional_store(cfg, "graph", preview=not apply_changes)
    doc = _optional_store(cfg, "doc", preview=not apply_changes)
    vector = _optional_store(cfg, "vector", preview=not apply_changes)

    # Built in BOTH modes, deliberately (#224). A dry run is supposed to
    # predict the apply, and `ensure_anchor` treats "no usable builder" as a
    # decisive verdict of its own -- so handing the builder to apply but not
    # to the plan made the two disagree whenever the graph store was down:
    # the plan said `would_create`, the apply said `skipped`. Construction
    # only binds the store handles, so doing it for a dry run writes nothing.
    #
    # Only graph and SQL are required for anchor creation; doc/vector are
    # optional fan-out. _optional_store already handles their init failures
    # as None, so don't let a doc/vector factory failure block the whole
    # repair when graph/SQL are healthy.
    builder = None
    # No `sql.available` arm here: the guard above already exits on that, and
    # `sql` is not rebound in between, so a second check could only ever be
    # dead code that reads like a live one.
    if graph is None or not getattr(graph, "available", False):
        console.print(
            "[yellow]Graph store unavailable, cannot build builder.[/yellow]"
        )
    else:
        try:
            builder = OntologyBuilder(graph, doc, sql, vec=vector)
        except Exception as exc:  # noqa: BLE001
            console.print("[yellow]Could not build builder:[/yellow]", _console_error_text(exc, "yellow"))
            builder = None

    summary = repair_missing_anchors(
        sql,
        graph,
        doc,
        vector,
        builder,
        apply=apply_changes,
        pack_ids=pack_ids,
    )

    console.print_json(json.dumps(summary, ensure_ascii=False, default=str))
    # `blocked` and `skipped` are verdicts, not failures (#1455). But a pack is not
    # checked at all when the graph does not answer, so that skip fails the apply.
    if apply_changes and (
        summary["counts"]["failed"]
        or any(row.get("probes", {}).get("graph") == PROBE_UNKNOWN for row in summary["rows"])
    ):
        raise SystemExit(1)
    if not apply_changes:
        console.print(
            "[dim]Dry-run only. Re-run with --apply to persist these changes.[/dim]"
        )


@packs.group("bm25-index")
def packs_bm25_index() -> None:
    """Manage the persisted node BM25 index (#541, docs/issue-541-db-bm25.md)."""


_SINGLE_INDEX_HINT = (
    "Stop the services, then run `opencrab packs bm25-index rebuild --yes` with the environment of the services."
)


@contextlib.contextmanager
def _node_index_errors():
    """색인 명령의 예외를 JSON 오류와 종료 코드 1로 바꾼다(#942)."""
    from opencrab.observability.db_errors import log_safe_text

    try:
        yield
    except Exception as exc:  # noqa: BLE001 -- report and fail
        console.print_json(json.dumps({"error": log_safe_text(exc)}, ensure_ascii=False))
        raise SystemExit(1) from exc


def _single_index_mode() -> bool:
    from opencrab.config import get_settings

    return bool(get_settings().single_sqlite_file)


def _refuse_on_single_index(command: str) -> None:
    """단일 DB는 작업 단위 밖의 쓰기를 거부하고, 이 명령들은 색인이 없는 중간 상태를 만든다."""
    if _single_index_mode():
        console.print_json(json.dumps({
            "error": f"`bm25-index {command}` does not support the single SQLite file.",
            "hint": _SINGLE_INDEX_HINT,
        }))
        raise SystemExit(1)


def _node_index_doc_store():
    from opencrab.config import get_settings
    from opencrab.stores.factory import make_doc_store

    if _single_index_mode():
        # 보통의 열기는 빠진 색인 객체를 만든다. 진단 명령은 DB를 바꾸지 않는다.
        docs = make_doc_store(get_settings(), create=False)
        _close_with_command(docs)
    else:
        docs = _make_stores(get_settings(), doc=True).doc
    if not getattr(docs, "available", False):
        console.print("[red]Doc store unavailable.[/red]")
        raise SystemExit(1)
    if getattr(docs, "supports_node_bm25", False) is not True:
        report = {"state": "unsupported"}
        if _single_index_mode():
            report["hint"] = _SINGLE_INDEX_HINT
        console.print_json(json.dumps(report))
        raise SystemExit(1)
    return docs


@packs_bm25_index.command("status")
@_node_index_errors()
def packs_bm25_index_status() -> None:
    """Print the index state, pending count, document count and cursor."""
    docs = _node_index_doc_store()
    console.print_json(json.dumps(docs.node_bm25_status(), ensure_ascii=False, default=str))


@packs_bm25_index.command("backfill")
@click.option("--batch", type=int, default=500, show_default=True, help="Rows per step.")
@click.option(
    "--max-seconds", type=float, default=None,
    help="Stop after this many seconds; run again to resume.",
)
@_node_index_errors()
def packs_bm25_index_backfill(batch: int, max_seconds: float | None) -> None:
    """Index existing rows step by step; resumable. Ends in state ready."""
    import time as _time

    _refuse_on_single_index("backfill")
    docs = _node_index_doc_store()
    started = _time.monotonic()
    processed = 0
    try:
        while True:
            step = docs.node_bm25_backfill_step(batch)
            processed += int(step.get("processed", 0))
            if step.get("state") == "ready":
                break
            if max_seconds is not None and _time.monotonic() - started >= max_seconds:
                break
        status = docs.node_bm25_status()
        if status.get("state") == "ready":
            remaining_budget = None
            if max_seconds is not None:
                remaining_budget = max(0.0, max_seconds - (_time.monotonic() - started))
            docs.node_bm25_sync_pending(max_seconds=remaining_budget)
            status = docs.node_bm25_status()
    except Exception as exc:  # noqa: BLE001 -- report and fail; the step rolled back
        from opencrab.observability.db_errors import log_safe_text

        console.print_json(json.dumps({"error": log_safe_text(exc), "processed": processed},
                                      ensure_ascii=False, default=str))
        raise SystemExit(1) from exc
    status["processed"] = processed
    console.print_json(json.dumps(status, ensure_ascii=False, default=str))


@packs_bm25_index.command("verify")
@_node_index_errors()
def packs_bm25_index_verify() -> None:
    """Compare the index with doc_nodes in one snapshot; non-zero exit on mismatch."""
    docs = _node_index_doc_store()
    report = docs.node_bm25_verify()
    console.print_json(json.dumps(report, ensure_ascii=False, default=str))
    if not report.get("ok"):
        raise SystemExit(1)


@packs_bm25_index.command("rebuild")
@click.option("--yes", is_flag=True, help="Confirm the rebuild.")
@_node_index_errors()
def packs_bm25_index_rebuild(yes: bool) -> None:
    """Drop and refill the index of the single SQLite file in one transaction.

    Stop the services first. An interruption before the commit keeps the old index.
    """
    from opencrab.config import get_settings
    from opencrab.stores.factory import make_doc_store

    if not yes:
        console.print("[red]Refusing to rebuild without --yes.[/red]")
        raise SystemExit(1)
    settings = get_settings()
    if not settings.single_sqlite_file:
        # 다른 배치의 저장소는 여는 것만으로 색인을 비울 수 있으므로 열지 않는다.
        console.print_json(json.dumps({
            "state": "unsupported",
            "hint": "With local SQLite files, run `bm25-index drop --yes` and then `bm25-index backfill`.",
        }))
        raise SystemExit(1)
    docs = make_doc_store(settings, create=False)
    try:
        status = docs.node_bm25_rebuild()
    finally:
        docs.close()
    console.print_json(json.dumps(status, ensure_ascii=False, default=str))


@packs_bm25_index.command("drop")
@click.option("--yes", is_flag=True, help="Confirm the removal.")
@_node_index_errors()
def packs_bm25_index_drop(yes: bool) -> None:
    """Remove the index triggers and objects. Stop the services first."""
    if not yes:
        console.print("[red]Refusing to drop without --yes.[/red]")
        raise SystemExit(1)
    _refuse_on_single_index("drop")
    docs = _node_index_doc_store()
    docs.node_bm25_drop()
    console.print_json(json.dumps({"dropped": True}))


@packs.command("source-fts-orphans")
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    default=False,
    help="Delete the orphan rows. Without this flag the command only reports.",
)
def packs_source_fts_orphans(apply_changes: bool) -> None:
    """Report or delete source FTS rows without a doc_sources row (#642).

    Without ``--apply`` the command opens the doc store file read-only, does
    not take write.lock and changes nothing. ``--apply`` holds write.lock from
    the first report to the last one, as ``backfill-pack-id`` does (#630). It
    also takes the single SQLite file (#686). It waits for another holder up to
    WRITE_LOCK_TIMEOUT and exits 1 on timeout. The JSON output holds flags,
    counts, rowid ranges and the plan of the delete statement. It holds no body
    text and no source_id values. A dry run prints one hint line after the
    JSON. Exit code 3 means that the store cannot use its FTS index, or that
    the final report failed or is not consistent after the delete. A refusal or
    a failed delete exits 1 and changes nothing. See docs/issue-642-source-fts-lookup.md.
    """
    from opencrab.config import get_settings
    from opencrab.stores import _source_fts_sqlite as sfts

    cfg = get_settings()
    if not cfg.is_local:
        console.print("[red]source-fts-orphans supports the local SQLite doc store only.[/red]")
        raise SystemExit(1)
    from opencrab.locking import close_quietly
    from opencrab.stores.factory import make_doc_store
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    # #630 pattern: --apply takes write.lock first. The store bootstrap takes
    # the same lock file again on this thread, which file_lock allows.
    with _pack_file(cfg, "doc_store.db", "packs source-fts-orphans" if apply_changes else None) as (db_path, shared):
        if not apply_changes:
            if shared is None:
                report = sfts.read_only_report(str(db_path))
            else:
                with shared.read_transaction() as conn:
                    report = sfts.report(conn)
            console.print_json(json.dumps({"dry_run": True, **report}))
            console.print("[dim]Dry-run only. Re-run with --apply to delete the orphan rows.[/dim]")
            return
        docs = LocalSQLDocStore(str(db_path)) if shared is None else make_doc_store(cfg, create=False)
        try:
            if not docs.supports_keyword:
                console.print_json(json.dumps(
                    {"dry_run": False, "error": "the source FTS index is not available"}
                ))
                raise SystemExit(3)
            before = docs.source_fts_report()
            deleted = docs.prune_orphan_source_fts()
            try:
                after = docs.source_fts_report()
            except Exception as exc:  # noqa: BLE001 -- the delete is committed; do not report a failed write
                err_console.print("[red]The delete is stored, but the final report failed:[/red]",
                                  _console_error_text(exc, "red"))
                after = {}
        finally:
            close_quietly(docs, "doc store")

    console.print_json(json.dumps(
        {"dry_run": False, "before": before, "deleted": deleted, "after": after}
    ))
    if not sfts.report_consistent(after):
        raise SystemExit(3)


@packs.command("source-fts-refresh")
@click.option("--apply", "apply_changes", is_flag=True, help="Refresh the source index in batches.")
def packs_source_fts_refresh(apply_changes: bool) -> None:
    """Count SQLite source index rows that still join words at U+318D.

    With --apply, release write.lock after each batch and rest, so other writers get it. Run again after an
    interruption. A failed run also gives the count of the refreshed rows.
    Exit 1 on refusal or write failure. Exit 3 for an unavailable index or a failed final check.
    """
    from opencrab.config import get_settings
    from opencrab.locking import close_quietly, write_lock
    from opencrab.observability.db_errors import log_safe_text
    from opencrab.pack.audit_prune import PAUSE
    from opencrab.stores import _source_fts_sqlite as sfts
    from opencrab.stores._single_file import reject_single_root
    from opencrab.stores.factory import make_doc_store
    from opencrab.stores.local_sql_doc_store import LocalSQLDocStore

    cfg = get_settings()
    if not cfg.is_local:
        raise click.ClickException("source-fts-refresh supports the local SQLite doc store only.")
    with _pack_file(cfg, "doc_store.db", None) as (path, shared), contextlib.ExitStack() as stack:
        def snapshot() -> contextlib.AbstractContextManager[sqlite3.Connection]:
            return shared.read_transaction() if shared is not None else sfts.read_only(str(path))

        refreshed = 0
        try:
            with snapshot() as conn:
                if not sfts.layout_ok(conn):
                    click.echo(json.dumps({"dry_run": not apply_changes, "error": "source FTS unavailable"}))
                    raise SystemExit(3)
                if not apply_changes:
                    click.echo(json.dumps({"dry_run": True, "pending": sfts.pending(conn)}))
                    return
            docs = None
            for ids in sfts.refresh_batches(snapshot, PAUSE):
                with write_lock(cfg.local_data_dir, purpose="packs source-fts-refresh"):
                    if shared is None:
                        reject_single_root(cfg.local_data_dir)
                    if docs is None:
                        docs = (LocalSQLDocStore(str(path), create=False) if shared is None
                                else make_doc_store(cfg, create=False))
                        stack.callback(close_quietly, docs, "doc store")
                        if not docs.supports_keyword:
                            click.echo(json.dumps({"dry_run": False, "error": "source FTS unavailable"}))
                            raise SystemExit(3)
                    refreshed += docs.refresh_source_fts(ids)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 -- the earlier batches are committed
            failure = {"error": log_safe_text(exc) or type(exc).__name__}
            click.echo(json.dumps({"dry_run": not apply_changes, **({"refreshed": refreshed} if apply_changes else {}), **failure}))
            raise SystemExit(1) from exc

        out: dict[str, Any] = {"dry_run": False, "refreshed": refreshed, "after": {}}
        try:
            with snapshot() as conn:
                out.update(pending=sfts.pending(conn), after=sfts.report(conn))
        except Exception as exc:
            err_console.print("The final source index check failed.", _console_error_text(exc, "red"))
        click.echo(json.dumps(out))
        if out.get("pending") != 0 or not sfts.report_consistent(out["after"]):
            raise SystemExit(3)


@packs.command("incoming-edge-index")
@click.option("--drop", is_flag=True, help="색인을 지운다. 없으면 만든다.")
@click.option("--apply", "apply_changes", is_flag=True, help="실행한다. 없으면 지금 상태만 낸다.")
def packs_incoming_edge_index(drop: bool, apply_changes: bool) -> None:
    """들어오는 엣지 색인을 만들거나 지운다(#1033). 기본은 읽기 전용이다. 로컬 SQLite 저장소만 받는다.

    만드는 동안 다른 쓰기는 기다린다. 이미 그 상태면 아무것도 바꾸지 않고 0으로 끝난다. 절차는
    docs/migrations.md의 "들어오는 엣지 색인" 절에 있다.
    """
    from opencrab.config import get_settings
    from opencrab.observability.db_errors import log_safe_text
    from opencrab.pack import incoming_edge_index
    from opencrab.versions.admin import AdminError

    cfg = get_settings()
    try:
        result = incoming_edge_index.change(cfg, present=not drop) if apply_changes else (
            incoming_edge_index.status(cfg))
    except AdminError as exc:
        click.echo(json.dumps(exc.payload(), ensure_ascii=False))
        raise SystemExit(exc.rc) from exc
    except Exception as exc:  # noqa: BLE001 -- 트랜잭션은 되돌려졌다. 원인을 내고 실패로 끝난다.
        click.echo(json.dumps({"error": log_safe_text(exc)}, ensure_ascii=False))
        raise SystemExit(1) from exc
    click.echo(json.dumps({"mode": "apply" if apply_changes else "plan", **result}, ensure_ascii=False))


@packs.command("document-indexes")
@click.argument("names", metavar="[INDEX]...", nargs=-1)
@click.option("--drop", is_flag=True, help="색인을 지운다. 없으면 만든다.")
@click.option("--apply", "apply_changes", is_flag=True, help="실행한다. 없으면 지금 상태만 낸다.")
def packs_document_indexes(names: tuple[str, ...], drop: bool, apply_changes: bool) -> None:
    """문서 저장소의 선택 색인을 만들거나 지운다(#975, #1056). 기본은 읽기 전용이다. 로컬 SQLite 저장소만 받는다.

    INDEX를 적으면 그 색인만 다룬다. 없으면 모두 다룬다. 만드는 동안 다른 쓰기는 기다린다. 이미 그 상태인
    색인은 그대로 둔다. 색인의 표와 절차는 docs/migrations.md의 "문서 저장소의 선택 색인" 절에 있다.
    """
    from opencrab.config import get_settings
    from opencrab.observability.db_errors import log_safe_text
    from opencrab.pack import document_indexes
    from opencrab.versions.admin import AdminError

    unknown = sorted(set(names) - set(document_indexes.NAMES))
    if unknown:
        raise click.BadParameter(f"{', '.join(unknown)}. 받는 이름: {', '.join(document_indexes.NAMES)}")
    chosen = names or document_indexes.NAMES
    cfg = get_settings()
    try:
        result = document_indexes.change(cfg, chosen, present=not drop) if apply_changes else (
            document_indexes.status(cfg, chosen))
    except AdminError as exc:
        click.echo(json.dumps(exc.payload(), ensure_ascii=False))
        raise SystemExit(exc.rc) from exc
    except Exception as exc:  # noqa: BLE001 -- 트랜잭션은 되돌려졌다. 원인을 내고 실패로 끝난다.
        click.echo(json.dumps({"error": log_safe_text(exc)}, ensure_ascii=False))
        raise SystemExit(1) from exc
    click.echo(json.dumps({"mode": "apply" if apply_changes else "plan", **result}, ensure_ascii=False))


@packs.command("prune-audit")
@click.option("--before", "before_text", required=True, metavar="TIME",
              help="이 시각보다 앞선 행을 고른다. ISO 8601 날짜나 시각이고 시간대가 없으면 UTC다.")
@click.option("--apply", "apply_changes", is_flag=True, help="지운다. 없으면 지울 수와 크기만 낸다.")
def packs_prune_audit(before_text: str, apply_changes: bool) -> None:
    """노드와 엣지마다 남은 옛 감사 행(node_upsert, edge_upsert)을 지운다(#1197). 기본은 읽기 전용이다.

    지운 행은 되돌릴 수 없으므로 먼저 백업을 만든다. 질의, 사용량, 원문 인입과 팩 적재의 기록은 지우지 않는다. 묶음마다
    쓰기 잠금을 잡았다 놓는다. 끊기면 같은 명령을 다시 실행한다. 파일은 줄지 않는다. 절차는 docs/migrations.md의
    "옛 감사 행의 정리" 절에 있다.
    """
    from opencrab.config import get_settings
    from opencrab.observability.db_errors import log_safe_text
    from opencrab.pack import audit_prune
    from opencrab.versions.admin import AdminError

    try:
        before = audit_prune.parse_before(before_text)
    except (ValueError, OverflowError) as exc:
        raise click.BadParameter(f"{before_text!r}: 지금보다 앞선 ISO 8601 시각을 적는다.", param_hint="--before") from exc
    cfg = get_settings()
    started, deleted, batches = time.monotonic(), 0, 0
    if apply_changes:
        _show_run_log(audit_prune.__name__)
        run_id = uuid.uuid4().hex
        audit_prune.event(run_id, "start", started, deleted, batches)
    try:
        if not apply_changes:
            result = {"mode": "plan", **audit_prune.plan(cfg, before)}
        else:
            for batches, deleted in enumerate(audit_prune.prune(cfg, before), 1):
                if batches % 100 == 0:
                    click.echo(f"지금까지 {deleted}행을 지웠다.", err=True)
            result = {"mode": "apply", "run_id": run_id, "before": before.isoformat(), "deleted": deleted,
                      "seconds": round(time.monotonic() - started, 2)}
            audit_prune.event(run_id, "completed", started, deleted, batches)
    except AdminError as exc:
        failure = exc.payload()
        if apply_changes:
            audit_prune.event(run_id, "failed", started, deleted, batches)
            failure["run_id"] = run_id
        click.echo(json.dumps(failure, ensure_ascii=False))
        raise SystemExit(exc.rc) from exc
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 -- 앞 묶음은 커밋됐다. 지운 수와 원인을 내고 실패로 끝난다.
        failure = {"error": log_safe_text(exc) or type(exc).__name__}
        if apply_changes:  # 커밋과 셈 사이에 끊길 수 있다.
            phase = "cancelled" if isinstance(exc, KeyboardInterrupt) else "failed"
            audit_prune.event(run_id, phase, started, deleted, batches)
            failure |= {"run_id": run_id, "deleted": deleted,
                        "next": "끊길 때의 한 묶음은 deleted에 빠졌을 수 있다. 같은 명령을 다시 실행하면 남은 행부터 지운다."}
        click.echo(json.dumps(failure, ensure_ascii=False))
        raise SystemExit(1) from exc
    click.echo(json.dumps({**result, "notes": audit_prune.NOTES}, ensure_ascii=False))


@packs.command("audit")
@click.argument("pack_id", required=False)
@click.option("--all", "whole", is_flag=True, help="모든 팩과 소유 팩이 없는 행을 진단한다.")
@click.option("--limit", type=click.IntRange(min=0), default=20, show_default=True,
              help="검사마다 싣는 예시 id의 수. 건수는 언제나 전량이다.")
@click.option("--json-values", is_flag=True, help="저장된 JSON이 표준 JSON인지도 본다. 속성 본문을 모두 읽는다.")
@click.option("--provenance", is_flag=True,
              help="근거 노드와 원문에 출처 필드가 채워진 수를 팩마다 센다. 판정하지 않는다. 속성 본문을 모두 읽는다.")
@click.option("--file", "file_path", type=_PathArg(dir_okay=False), default=None,
              help="백업 세트의 single.db를 불변 읽기로 진단한다.")
def packs_audit(pack_id: str | None, whole: bool, limit: int, json_values: bool, provenance: bool,
                file_path: str | None) -> None:
    """팩의 그래프, 노드 문서, 원문, 벡터가 서로 맞는지 읽기 전용으로 진단한다(#237).

    결과는 JSON이다. 종료 코드 0은 통과나 경고, 1은 실패 판정, 2는 진단하지 못함이다. 검사 표는
    docs/pack-contract-layer.md의 "팩 정합성 진단" 절에 있다.
    """
    if whole == (pack_id is not None):
        raise click.UsageError("PACK_ID와 --all 가운데 하나만 준다.")
    from opencrab.config import get_settings
    from opencrab.pack import audit
    from opencrab.versions.admin import AdminError

    try:
        result = audit.audit_packs(get_settings(), pack_id, file=file_path, limit=limit, json_values=json_values,
                                   provenance=provenance)
    except AdminError as exc:
        click.echo(json.dumps(exc.payload(), ensure_ascii=False, default=str))
        raise SystemExit(2) from exc
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result["gate"] == audit.FAIL:
        raise SystemExit(1)


@packs.command("repair-rows")
@click.argument("pack_id", required=False)
@click.option("--all", "whole", is_flag=True, help="모든 팩의 어긋난 행을 본다.")
@click.option("--accept-graph-owner", "accept", multiple=True, metavar="NODE_ID",
              help="공유 id의 그래프 소유 팩을 맞는 소유로 확인한다. 반복할 수 있다.")
@click.option("--apply", "apply_changes", is_flag=True, help="계획을 적용한다. 없으면 계획만 낸다.")
@click.option("--plan-sha256", default=None, help="승인한 계획의 plan_sha256이다.")
@click.option("--backup-to", type=_PathArg(file_okay=False), default=None, help="백업 세트를 만들 폴더다.")
@click.option("--pause", type=click.IntRange(min=0, max=3600), default=0, show_default=True, metavar="SECONDS",
              help="임베딩 묶음(32건) 사이에 쉴 초. 임베딩 서버를 다른 일과 같이 쓸 때 준다.")
@click.option("--rebuild-vectors", "rebuild_list", type=_PathArg(exists=True, dir_okay=False), default=None,
              metavar="JSONL", help="벡터를 원격 임베딩으로 다시 만들 행의 목록. 줄마다 id와 vector_sha를 읽는다. "
                                    "목록의 행은 벡터가 그대로일 때만 고친다. 목록에 없는 어긋난 행도 함께 고친다. "
                                    "--all과 함께 준다.")
def packs_repair_rows(pack_id: str | None, whole: bool, accept: tuple[str, ...], apply_changes: bool,
                      plan_sha256: str | None, backup_to: str | None, pause: int, rebuild_list: str | None) -> None:
    """어긋난 노드 행을 고친다(#951, #305). 기본은 읽기 전용 계획이다. 단일 SQLite 배치만 받는다.

    있는 그래프 노드와 엣지는 바꾸지 않는다. 절차는 docs/pack-contract-layer.md의 "어긋난 행의 수리"
    절에 있다.
    """
    if whole == (pack_id is not None):
        raise click.UsageError("PACK_ID와 --all 가운데 하나만 준다.")
    if apply_changes != bool(plan_sha256 and backup_to) or (not apply_changes and (plan_sha256 or backup_to)):
        raise click.UsageError("--apply, --plan-sha256, --backup-to는 함께 준다.")
    if rebuild_list and not whole:
        raise click.UsageError("--rebuild-vectors는 --all과 함께 준다.")
    from opencrab.auth import LocalPrincipalRequiredError, require_local_principal
    from opencrab.config import get_settings
    from opencrab.pack import repair
    from opencrab.versions.admin import AdminError

    cfg = get_settings()
    stores = None
    try:
        rebuild = repair.read_rebuild_list(rebuild_list) if rebuild_list else None
        if not apply_changes:
            _keep_wal(cfg)
        principal = require_local_principal()
        plan = repair.plan(cfg, principal, pack_id, accept=frozenset(accept), rebuild=rebuild)
        result = plan.public()
        if apply_changes:
            _show_run_log(repair.__name__)
            stores = _make_stores(cfg, graph=True, vector=True, doc=True, sql=True, json_errors=True)
            result = repair.apply(cfg, principal, stores, plan, plan_sha256=str(plan_sha256),
                                  backup_to=str(backup_to), pause=pause)
    except AdminError as exc:
        click.echo(json.dumps(exc.payload(), ensure_ascii=False, default=str))
        raise SystemExit(exc.rc) from exc
    except LocalPrincipalRequiredError as exc:
        click.echo(json.dumps({"error": "local_principal_required"}))
        raise SystemExit(1) from exc
    finally:
        if stores is not None:
            stores.close()
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("ok") is False:
        raise SystemExit(1)


def _owner_pack_command(action: Callable[..., dict[str, Any]], **content_stores: bool) -> None:
    """로컬 사용자의 팩 하나를 다루는 명령을 실행하고 JSON을 낸다. 거부와 실패는 종료 코드 1이다.

    ``action``은 연 저장소, 로컬 사용자와 데이터 디렉터리를 받는다. 등록부는 늘 열고, ``content_stores``는
    ``_make_stores``에 넘겨 내용 저장소를 연다.
    """
    from opencrab.auth import (
        LocalPrincipalDisabledError,
        LocalPrincipalRequiredError,
        require_local_principal,
    )
    from opencrab.config import get_settings
    from opencrab.observability.error_origin import OperatorActionError
    from opencrab.versions.admin import AdminError

    cfg = get_settings()
    stores = None
    failure: dict[str, Any] | None = None
    try:
        principal = require_local_principal()
        stores = _make_stores(cfg, sql=True, json_errors=True, **content_stores)
        result = action(stores, principal, data_dir=cfg.local_data_dir)
    except AdminError as exc:
        failure = exc.payload()
    except LocalPrincipalDisabledError:
        failure = {"error": "local_principal_disabled",
                   "detail": "find the user in 'opencrab user list', then run 'opencrab user enable USER_ID'"}
    except LocalPrincipalRequiredError:
        failure = {"error": "local_principal_required"}
    except TimeoutError:
        failure = {"error": "store_in_use", "detail": "timed out; usually another process holds write.lock"}
    except OperatorActionError:
        raise  # 할 일을 적은 고정 문장이다. _MainGroup이 보여 준다.
    except Exception as exc:  # noqa: BLE001 -- 예외의 문장에는 경로와 설정 값이 있다.
        failure = {"error": "store_unavailable", "detail": type(exc).__name__}
    finally:
        if stores is not None:
            stores.close()
    click.echo(json.dumps(failure or result, ensure_ascii=False, indent=2))
    if failure:
        raise SystemExit(1)


@packs.command("register")
@click.argument("pack_id")
@click.option("--apply", "apply_changes", is_flag=True, help="등록한다. 없으면 계획만 낸다.")
def packs_register(pack_id: str, apply_changes: bool) -> None:
    """등록부에 없는 팩 id 하나를 로컬 사용자의 비공개 팩으로 등록한다(#1044). 기본은 읽기 전용 계획이다.

    등록부 행만 쓴다. 내용 행은 바꾸지 않는다. 지울 내용이면 packs delete --unregistered를 쓴다.
    """
    from opencrab.pack.register import register

    _owner_pack_command(partial(register, pack_id=pack_id, apply=apply_changes),
                        graph=True, vector=True, doc=True, create_doc=False)


@packs.command("set-title")
@click.argument("pack_id")
@click.option("--title", default=None, help="새 제목. 빈 제목은 거부한다.")
@click.option("--description", default=None, help="새 설명. 빈 값은 설명을 지운다.")
@click.option("--apply", "apply_changes", is_flag=True, help="바꾼다. 없으면 지금 값과 새 값만 낸다.")
def packs_set_title(pack_id: str, title: str | None, description: str | None, apply_changes: bool) -> None:
    """등록된 팩의 제목과 설명을 등록부에서 바꾼다(#1119). 기본은 읽기 전용 계획이다. 로컬 사용자의 팩만 받는다.

    앵커 노드의 제목은 바꾸지 않는다. 팩 파일을 고쳐 다시 적재하면 바뀐다.
    """
    from opencrab.pack.register import set_title

    _owner_pack_command(partial(set_title, pack_id=pack_id, title=title, description=description, apply=apply_changes))


@packs.command("delete")
@click.argument("pack_id")
@click.option("--unregistered", is_flag=True, help="등록 행이 없는 팩 id에 남은 내용을 지운다(#179).")
@click.option("--as", "as_user", default=None, metavar="USER_ID", help="이 사용자의 팩으로 인가한다. 없으면 로컬 사용자다.")
@click.option("--accept-untagged-sources", "accept_untagged", is_flag=True,
              help="pack_id 없이 source만 이 팩인 원문도 이 팩의 것으로 확인한다.")
@click.option("--apply", "apply_changes", is_flag=True, help="계획을 적용한다. 없으면 계획만 낸다.")
@click.option("--plan-sha256", default=None, help="승인한 계획의 plan_sha256이다.")
@click.option("--backup-to", type=_PathArg(file_okay=False), default=None, help="백업 세트를 만들 폴더다.")
@click.option("--use-backup", type=_PathArg(file_okay=False), default=None, metavar="SET",
              help="새로 만들지 않고 되돌릴 자리로 쓸 백업 세트다. 이 저장소의 세트이고 지울 행이 그대로 있어야 한다.")
def packs_delete(pack_id: str, unregistered: bool, as_user: str | None, accept_untagged: bool, apply_changes: bool,
                 plan_sha256: str | None, backup_to: str | None, use_backup: str | None) -> None:
    """팩 하나를 모든 저장소와 등록부에서 지운다(#178). 기본은 읽기 전용 계획이다. 단일 SQLite 배치만 받는다.

    되돌리기는 백업 세트의 복원뿐이다. 쓰는 서비스를 멈추고 적용한다. 절차는 docs/pack-contract-layer.md의
    "팩 삭제 명령" 절에 있다.
    """
    if unregistered and as_user is not None:
        raise click.UsageError("--unregistered와 --as는 함께 쓰지 않는다.")
    given = (bool(plan_sha256), bool(backup_to) + bool(use_backup))
    if given != ((True, 1) if apply_changes else (False, 0)):
        raise click.UsageError("--apply, --plan-sha256과, --backup-to나 --use-backup 하나를 함께 준다.")
    from opencrab.auth import LocalPrincipalRequiredError, require_local_principal
    from opencrab.config import get_settings
    from opencrab.pack import delete_plan
    from opencrab.versions.admin import AdminError

    cfg = get_settings()
    stores = None
    try:
        if not apply_changes:
            _keep_wal(cfg)
        plan = delete_plan.plan(cfg, require_local_principal(), pack_id, unregistered=unregistered,
                                accept_untagged=accept_untagged, as_user=as_user)
        result = plan.public()
        if apply_changes:
            _show_run_log(delete_plan.__name__)
            stores = _make_stores(cfg, graph=True, vector=True, doc=True, sql=True, json_errors=True)
            result = delete_plan.apply(cfg, stores, plan, plan_sha256=str(plan_sha256),
                                       backup_to=str(backup_to) if backup_to else None,
                                       use_backup=str(use_backup) if use_backup else None)
    except AdminError as exc:
        click.echo(json.dumps(exc.payload(), ensure_ascii=False, default=str))
        raise SystemExit(exc.rc) from exc
    except LocalPrincipalRequiredError as exc:
        click.echo(json.dumps({"error": "local_principal_required"}))
        raise SystemExit(1) from exc
    except Exception as exc:  # noqa: BLE001 -- 저장소를 열지 못했다. 예외의 문장에는 경로와 설정 값이 있다.
        click.echo(json.dumps({"error": "store_unavailable", "detail": type(exc).__name__}))
        raise SystemExit(1) from exc
    finally:
        if stores is not None:
            stores.close()
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# versions group (#845, docs/issue-811-time-migration.md 6절, 8절)
# ---------------------------------------------------------------------------


@main.group()
def versions() -> None:
    """판본 쓰기 켜기, 해제, 검증(#811 V1, #881). 단일 SQLite와 PostgreSQL 배치를 받는다."""


def _versions_run(action) -> None:
    """명령 하나를 실행하고 JSON을 낸다. 거부는 그 종료 코드로 끝난다."""
    from opencrab.config import get_settings
    from opencrab.versions.admin import AdminError

    try:
        result = action(get_settings())
    except AdminError as exc:
        console.print_json(json.dumps(exc.payload(), ensure_ascii=False, default=str))
        raise SystemExit(exc.rc) from exc
    console.print_json(json.dumps(result, ensure_ascii=False, default=str))
    if result.get("ok") is False:
        raise SystemExit(1)


@versions.command("install")
@click.option("--apply", "apply_changes", is_flag=True, help="설치한다. 없으면 계획만 낸다.")
def versions_install(apply_changes: bool) -> None:
    """판본 표와 트리거를 설치한다(#811 6.2절, 6.3절). 기본은 읽기 전용 계획이다. 정비 구간에서만 --apply한다."""
    from opencrab.versions import admin

    _versions_run(admin.install_apply if apply_changes else admin.install_plan)


@versions.command("uninstall")
@click.option("--apply", "apply_changes", is_flag=True, help="해제한다. 없으면 계획만 낸다.")
def versions_uninstall(apply_changes: bool) -> None:
    """판본 객체를 지운다(#811 6.4절, PostgreSQL 전용). 판본 행과 기록 이력이 없을 때만 한다."""
    from opencrab.versions import admin

    _versions_run(admin.uninstall_apply if apply_changes else admin.uninstall_plan)


@versions.command("rotate-epoch")
@click.option("--apply", "apply_changes", is_flag=True, help="epoch를 바꾼다. 없으면 계획만 낸다.")
def versions_rotate_epoch(apply_changes: bool) -> None:
    """판본 기록선의 epoch를 새 값으로 바꾼다(#811 8절). 쓰기 가능한 사본을 서비스에 붙이기 전에 쓴다."""
    from opencrab.versions import admin

    _versions_run(admin.rotate_apply if apply_changes else admin.rotate_plan)


@versions.command("verify")
@click.option("--pack", "pack_id", default=None, help="판본 행과 구성 행을 이 팩으로 한정한다.")
@click.option("--file", "file_path", type=_PathArg(dir_okay=False), default=None,
              help="백업 세트의 single.db를 불변 읽기로 검증한다.")
@click.option("--as", "as_user", default=None, help="이 사용자의 읽기 범위로 결과 대조 digest를 낸다.")
@click.option("--export-snapshot", is_flag=True,
              help="PostgreSQL 전용이다. 결과 한 줄을 낸 뒤 표준 입력이 닫힐 때까지 스냅숏을 연다(#811 8.2절).")
def versions_verify(pack_id: str | None, file_path: str | None, as_user: str | None, export_snapshot: bool) -> None:
    """판본 무결성, 예약 접두사, digest, 기록선, tzdata 재계산 대상을 읽기 전용으로 낸다(#811 8.4절).

    ``--export-snapshot``은 검증 결과와 스냅숏 id를 JSON 한 줄로 내고 기다린다. 운영자는 그동안
    ``pg_dump --snapshot=<id>``로 같은 시점을 덤프하고, 끝나면 이 명령의 표준 입력을 닫는다.
    """
    from opencrab.versions import admin

    if not export_snapshot:
        _versions_run(lambda settings: admin.verify_store(settings, file=file_path, pack=pack_id, as_user=as_user))
        return

    def emit(result: dict) -> None:
        click.echo(json.dumps(result, ensure_ascii=False, default=str, separators=(",", ":")))
        sys.stdout.flush()
        # 표준 입력이 닫힐 때까지 읽기 트랜잭션과 스냅숏을 연다.
        for _line in sys.stdin:
            pass

    from opencrab.config import get_settings

    try:
        result = admin.verify_store(get_settings(), file=file_path, pack=pack_id, as_user=as_user, export=emit)
    except admin.AdminError as exc:
        click.echo(json.dumps(exc.payload(), ensure_ascii=False, default=str, separators=(",", ":")))
        raise SystemExit(exc.rc) from exc
    if result.get("ok") is False:
        raise SystemExit(1)


def _versions_emit(payload: dict[str, Any], *, failed: bool, rc: int = 1) -> None:
    """판본 쓰기 명령의 결과를 JSON 한 줄로 낸다. 거부와 실패는 종료 코드 1이다(#848). 다루지 못하는 저장소는 2다(#996)."""
    click.echo(json.dumps(payload, ensure_ascii=False, default=str))
    if failed:
        raise SystemExit(rc)


def _versions_principal():
    from opencrab.auth import LocalPrincipalRequiredError, require_local_principal

    try:
        return require_local_principal()
    except LocalPrincipalRequiredError:
        _versions_emit({"error": "principal_required", "item": None, "version_id": None,
                        "detail": "an enabled local user is required"},
                       failed=True)


def _versions_write_stores(*, embeds=True):
    from opencrab.config import get_settings
    # 한 번 실행하는 CLI에는 무효화할 검색 캐시가 없다.
    return _make_stores(get_settings(), graph=True, vector=True, doc=True, sql=True, json_errors=True, embeds=embeds)


def _migration_failure(exc: Exception) -> None:
    from opencrab.versions import admin, entry

    refusal = entry.refusal(exc)
    if isinstance(exc, admin.AdminError):
        error = exc.error
    elif refusal:
        error = refusal.payload["error"]
    elif isinstance(exc, TimeoutError):
        error = "store_in_use"
    elif isinstance(exc, (ValueError, KeyError, OSError, TypeError)):
        error = "invalid_request"
    else:
        error = entry.failure("cli", exc)["error"]
    _versions_emit({"ok": False, "error": error}, failed=True,
                   rc=exc.rc if isinstance(exc, admin.AdminError) else 1)


@versions.command("plan")
@click.option("--pack", "pack_id", required=True)
@click.option("--input", "folder", required=True, type=_PathArg(file_okay=False))
def versions_plan(pack_id: str, folder: str) -> None:
    """단일 SQLite의 판본 이관 계획을 읽기 전용으로 계산한다."""
    from opencrab.config import get_settings
    from opencrab.versions import entry

    try:
        report = entry.migration_plan(get_settings(), pack_id, folder)
    except Exception as exc:
        _migration_failure(exc)
        return
    _versions_emit(report, failed=not report["ok"])


@versions.command("migrate")
@click.option("--pack", "pack_id", required=True)
@click.option("--input", "folder", required=True, type=_PathArg(file_okay=False))
@click.option("--plan", "plan_path", required=True, type=_PathArg(dir_okay=False))
@click.option("--apply", "apply_changes", is_flag=True, required=True, help="승인한 계획을 정비 구간에서 적용한다.")
@click.option("--restart", is_flag=True, help="같은 승인 계획으로 중단된 실행을 재개한다.")
def versions_migrate(pack_id: str, folder: str, plan_path: str, apply_changes: bool, restart: bool) -> None:
    """승인한 계획과 입력을 대조하고 논리 대상별로 이관한다."""
    from opencrab.auth import principal_scope
    from opencrab.locking import write_lock
    from opencrab.pack.live_data import require_live_data
    from opencrab.versions import entry

    if not apply_changes:
        raise click.UsageError("--apply가 필요합니다.")
    try:
        require_live_data("versions migrate")
    except SystemExit:
        _versions_emit({"ok": False, "error": "version_write_unavailable"}, failed=True)
        return
    try:
        approved = json.loads(Path(plan_path).read_text(encoding="utf-8"))
        if not isinstance(approved, dict) or approved.get("ok") is not True:
            raise ValueError("invalid approval")
        from opencrab.config import get_settings
        from opencrab.versions import admin

        with admin.bound_store(get_settings()):
            principal = _versions_principal()
            stores = _versions_write_stores()
            _show_run_log("opencrab.pack.load_versions")
            with principal_scope(principal), write_lock():
                report = entry.migrate(pack_id, folder, approved, stores=stores, restart=restart)
    except Exception as exc:
        _migration_failure(exc)
        return
    _versions_emit(report, failed=False)


@versions.command("record")
@click.option("--input", "input_path", required=True, type=_PathArg(allow_dash=True, readable=False), help="판본 묶음 JSON 파일. -는 표준 입력이다.")
@click.option("--dry-run", is_flag=True, help="쓰지 않고 항목마다 저장 상태와 예상 결과를 낸다.")
def versions_record(input_path: str, dry_run: bool) -> None:
    """판본 묶음 하나를 쓴다(#808 U2, #848). 묶음 형식은 docs/issue-808-write-contract.md 7절이다.

    결과는 JSON 한 줄이다. 거부는 14절 오류 객체를 내고 종료 코드 1로 끝난다.
    """
    from opencrab.auth import principal_scope
    from opencrab.locking import write_lock
    from opencrab.pack.prepared_write import prepared_write
    from opencrab.versions import entry
    from opencrab.versions.entry import plan_versions

    try:
        text = sys.stdin.read() if input_path == "-" else Path(input_path).read_text(encoding="utf-8")
        batch: Any = json.loads(text)
    except (OSError, ValueError, UnicodeDecodeError):
        _versions_emit({"error": "invalid_request", "item": None, "version_id": None,
                        "detail": "the input is not a readable JSON document"}, failed=True)
        return
    if dry_run and isinstance(batch, dict):
        batch = {**batch, "dry_run": True}
    try:
        principal = _versions_principal()
        stores = _versions_write_stores(embeds=isinstance(batch, dict) and not batch.get("dry_run"))
        plan = partial(plan_versions, batch, graph=stores.graph, docs=stores.doc, vector=stores.vector,
                       sql=stores.sql, principal=principal)
        with principal_scope(principal), prepared_write("cli: versions record", plan, write_lock):
            result = entry.record(batch, graph=stores.graph, docs=stores.doc, vec=stores.vector, sql=stores.sql,
                                  principal=principal, channel="cli")
    except Exception as exc:  # noqa: BLE001 -- 예외 원문을 출력과 기록에 싣지 않는다(관측 규칙)
        refused = entry.refusal(exc)
        _versions_emit(refused.payload if refused is not None else entry.failure("cli", exc), failed=True)
        return
    _versions_emit(result, failed=False)


@versions.command("load")
@click.option("--pack", "pack_id", required=True, help="판본을 적재할 팩.")
@click.option("--input", "input_path", required=True, type=_PathArg(readable=False), help="팩 빌드의 versions.jsonl(샤드 포함).")
@click.option("--fill-expected", is_flag=True,
              help="쓰기 전에 dry_run으로 빠진 expected를 채운다. 원자료를 권위로 삼는 전량 재적재용이다.")
@click.option("--dry-run", is_flag=True, help="쓰지 않고 줄마다 저장 상태와 예상 결과를 낸다.")
def versions_load(pack_id: str, input_path: str, fill_expected: bool, dry_run: bool) -> None:
    """by-pack 판본 입력을 적재한다(#808 U2, #848). 한 줄이 한 묶음이다.

    옛 빌드는 version_build_stale로 거부한다. 첫 거부에서 멈추고 앞 줄의 확정은 남는다. 결과는 실행 보고
    JSON 한 줄이다. 멈춤과 거부는 종료 코드 1이다.
    """
    from opencrab.auth import principal_scope
    from opencrab.pack.live_data import require_live_data
    from opencrab.pack.load_versions import load_versions
    from opencrab.versions import entry

    # 저장소 생성과 잠금이 디렉터리를 만들기 전에 확인한다. 함수 자체도 같은 가드를 지킨다.
    try:
        require_live_data("load_versions")
    except SystemExit:
        _versions_emit({"error": "version_write_unavailable", "item": None, "version_id": None,
                        "detail": "the loader requires an existing data directory"}, failed=True)
        return
    try:
        principal = _versions_principal()
        stores = _versions_write_stores(embeds=not dry_run)
        _show_run_log("opencrab.pack.load_versions")
        with principal_scope(principal):
            report = load_versions(pack_id, input_path, graph=stores.graph, docs=stores.doc, vec=stores.vector,
                                   sql=stores.sql, fill_expected=fill_expected, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 -- 예외 원문을 출력과 기록에 싣지 않는다(관측 규칙)
        refused = entry.refusal(exc)
        _versions_emit(refused.payload if refused is not None else entry.failure("cli", exc), failed=True)
        return
    _versions_emit(report, failed=report["stopped"] is not None)


# ---------------------------------------------------------------------------
# user group (#144)
# ---------------------------------------------------------------------------


def _require_sql():
    """Shared helper: build the SQL store or exit(1) if unavailable."""
    from opencrab.config import get_settings

    sql = _make_stores(get_settings(), sql=True).sql
    if not sql.available:
        console.print("[red]SQL store unavailable.[/red]")
        raise SystemExit(1)
    return sql


@main.group()
def user() -> None:
    """Manage principal-store users."""


@user.command("add")
@click.argument("display_name")
@click.option(
    "--local",
    "is_local",
    is_flag=True,
    default=False,
    help="Bind as the stdio/CLI local principal (at most one; see 'opencrab init').",
)
def user_add(display_name: str, is_local: bool) -> None:
    """Create a new user."""
    from opencrab.auth import create_user

    sql = _require_sql()
    try:
        user_id = create_user(sql, display_name, is_local=is_local)
    except Exception as exc:
        console.print("[red]Could not create user:[/red]", _console_error_text(exc, "red"))
        raise SystemExit(1) from exc
    console.print_json(
        json.dumps(
            {"user_id": user_id, "display_name": display_name, "is_local": is_local},
            ensure_ascii=False,
        )
    )


@user.command("list")
def user_list() -> None:
    """List all users."""
    from opencrab.auth import list_users

    sql = _require_sql()
    users = list_users(sql)
    table = Table(title="OpenCrab Users", show_header=True, header_style="bold cyan")
    table.add_column("user_id", style="bold")
    table.add_column("display_name")
    table.add_column("local")
    table.add_column("disabled")
    table.add_column("created_at")
    for u in users:
        table.add_row(
            *(Text(str(u[name])) for name in ("user_id", "display_name", "is_local", "disabled", "created_at"))
        )
    console.print(table)


@user.command("disable")
@click.argument("user_id")
def user_disable(user_id: str) -> None:
    """Disable a user (their tokens stop verifying)."""
    from opencrab.auth import disable_user

    sql = _require_sql()
    try:
        disabled = disable_user(sql, user_id)
    except Exception as exc:
        console.print("[red]Could not disable user:[/red]", _console_error_text(exc, "red"))
        raise SystemExit(1) from exc
    if not disabled:
        _say((f"No such user: {user_id}", "red"))
        raise SystemExit(1)
    _say((f"Disabled {user_id}", "green"))


@user.command("enable")
@click.argument("user_id")
def user_enable(user_id: str) -> None:
    """Re-enable a disabled user (their tokens verify again). The recovery
    path that makes ``user disable`` (including on the local user) safe."""
    from opencrab.auth import enable_user

    sql = _require_sql()
    if not enable_user(sql, user_id):
        _say((f"No such user: {user_id}", "red"))
        raise SystemExit(1)
    _say((f"Enabled {user_id}", "green"))


# ---------------------------------------------------------------------------
# token group (#144)
# ---------------------------------------------------------------------------


@main.group()
def token() -> None:
    """Manage API tokens."""


@token.command("issue")
@click.argument("user_id")
@click.option("--name", default=None, help="Optional label for this token.")
def token_issue(user_id: str, name: str | None) -> None:
    """Issue a new token for a user. Prints the secret once."""
    from opencrab.auth import issue_token

    sql = _require_sql()
    try:
        token_id, secret = issue_token(sql, user_id, name=name)
    except ValueError as exc:
        _say((f"Could not issue token: {exc}", "red"))
        raise SystemExit(1) from exc
    console.print(
        Panel(
            f"[bold]token_id:[/bold] {token_id}\n\n"
            "[bold]Secret (shown once -- save it now):[/bold]\n"
            f"[cyan]{secret}[/cyan]",
            title="OpenCrab Token Issued",
            border_style="yellow",
        )
    )


@token.command("list")
@click.argument("user_id")
def token_list(user_id: str) -> None:
    """List a user's tokens (never shows hashes or secrets)."""
    from opencrab.auth import list_tokens

    sql = _require_sql()
    tokens = list_tokens(sql, user_id)
    table = Table(title=Text(f"Tokens for {user_id}"), show_header=True, header_style="bold cyan")
    table.add_column("token_id", style="bold")
    table.add_column("name")
    table.add_column("created_at")
    table.add_column("last_used_at")
    table.add_column("revoked_at")
    for t in tokens:
        table.add_row(
            *(Text(str(value)) for value in
              (t["token_id"], t["name"] or "", t["created_at"], t["last_used_at"], t["revoked_at"]))
        )
    console.print(table)


@token.command("revoke")
@click.argument("token_id")
def token_revoke(token_id: str) -> None:
    """Revoke a token."""
    from opencrab.auth import revoke_token

    if not revoke_token(_require_sql(), token_id):
        _say((f"No such token: {token_id}", "red"))
        raise SystemExit(1)
    _say((f"Revoked {token_id}", "green"))


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------


@main.group()
def storage() -> None:
    """Change how the data folder keeps its databases."""


@storage.command("import")
@click.option("--undo", is_flag=True, help="Move the separate files back. Content written after the import stays aside.")
@click.option("--apply", "apply_changes", is_flag=True, help="Change the folder. The default only checks it.")
@click.option("--accept-unowned", is_flag=True, help="Import rows with missing or unknown owners. Cannot be used with --undo.")
def storage_import(undo: bool, apply_changes: bool, accept_unowned: bool) -> None:
    """Move the separate database files of LOCAL_DATA_DIR into one file.

    Stop every service and command that uses the folder first. The default
    only checks the folder. The old files stay in the folder
    'five-files.before-import'. Exit code 1 means that nothing was moved. Exit
    code 2 signals a usage error or an interrupted move. For an interrupted
    move, correct the cause and run the same command again.
    """
    from opencrab.config import get_settings
    from opencrab.stores import _single_layout as layout
    from opencrab.stores import single_import

    if undo and accept_unowned:
        raise click.UsageError("--accept-unowned cannot be used with --undo.")
    cfg = get_settings()
    said: list[str] = []
    if apply_changes:
        _show_run_log(single_import.__name__)
    try:
        if apply_changes and undo:
            single_import.undo_import(cfg)
            said = ["The separate files are back. The single database is in a folder with the name single-root.undone-<time>."]
        elif apply_changes:
            done = single_import.import_folder(cfg, accept_unowned=_say if accept_unowned else None)
            said = [f"The folder uses one file now. The old files are in {layout.KEPT}. Start the services and check the content. "
                    "Then delete that folder, or go back with 'opencrab storage import --undo --apply'."]
            if done != layout.IMPORT:
                said = [f"Finished the folder that a stopped command was making ({done}). There were no separate files to import."]
        elif undo:
            names = single_import.check_undo(cfg)
            said = [f"These files go back: {', '.join(names)}.",
                    "Content that was written after the import stays only in the folder single-root.undone-<time>.",
                    "Nothing was changed. Stop the services, then add --apply."]
        else:
            sources = single_import.check_import(cfg, notices=said)
            said.extend(f"{item.path} ({item.size:,} bytes){'' if item.kept else ' stays where it is'}" for item in sources)
            vectors = single_import.missing_vectors(cfg)
            if vectors:
                said.append(f"There is no vector database at {vectors}. If the services use another VECTOR_DB_FILE, set it here too.")
            try:
                warning = single_import.owner_warning(cfg, sources)
            except single_import.RollbackNeeded as exc:
                warning = str(exc)
            if warning:
                said.append(warning)
                said.append("Nothing was changed.")
            else:
                said.append("Nothing was changed. Stop the services, then add --apply.")
    except (layout.LayoutError, KeyboardInterrupt) as exc:
        _say((f"Cannot change {cfg.local_data_dir}: {str(exc) or 'interrupted'}", "red"), to=err_console)
        midway = isinstance(exc, layout.StartedError)
        with contextlib.suppress(layout.UnreadableFolderError):  # 볼 수 없는 폴더에서는 위의 까닭만 알린다(#1478).
            midway = midway or layout.stopped_midway(cfg.local_data_dir)
        raise SystemExit(2 if midway and apply_changes else 1) from exc
    for line in said:
        _say(line)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    main()
