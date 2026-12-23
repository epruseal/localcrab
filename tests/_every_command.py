"""Run every CLI command, each in its own data folder, and print what it did as one JSON object.

``python -m tests._every_command BASE STATE``. BASE/template is the folder that each command starts from. Without it
the state is ``absent`` (no folder) or ``empty``. The list comes from Click, so a new command is covered at once.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import click
from click.testing import CliRunner

from opencrab.cli import main
from opencrab.config import get_settings
from opencrab.stores.factory import refuse_unready_folder

DATABASES = ("opencrab.db", "graph.db", "doc_store.db")


def commands(group: click.Group, prefix: tuple[str, ...] = ()):
    for name, command in sorted(group.commands.items()):
        if isinstance(command, click.Group):
            yield from commands(command, (*prefix, name))
        elif name != "serve":  # The server commands have their own tests.
            yield (*prefix, name), command


def arguments(command: click.Command, work: Path) -> list[str]:
    """Give each required parameter a value. The values are valid enough to pass the checks of Click."""
    values = []
    for param in command.params:
        if not param.required:
            continue
        value = "2001-01-01" if param.name == "before_text" else "x"
        if isinstance(param.type, click.Path):
            path = work / f"in-{param.name}"
            if param.type.exists or param.name == "path":
                path.mkdir() if not param.type.file_okay else path.write_text("words", encoding="utf-8")
            value = str(path)
        elif isinstance(param.type, click.Choice):
            value = str(param.type.choices[0])
        values += [value] if isinstance(param, click.Argument) else (
            [param.opts[0]] if getattr(param, "is_flag", False) else [param.opts[0], value])
    return values


def run(base: Path, state: str) -> dict[str, dict]:
    report = {}
    for number, (name, command) in enumerate(commands(main)):
        switches = [o for p in command.params for o in p.opts if o in ("--apply", "--yes") and not p.required]
        for flags in ([], switches) if switches else ([],):
            work = base / f"{number}-{len(flags)}"
            data = work / "data"
            work.mkdir()
            if state == "template":
                shutil.copytree(base / "template", data)
            elif state == "empty":
                data.mkdir()
            before = {n for n in DATABASES if (data / n).exists()}
            os.environ["LOCAL_DATA_DIR"] = str(data)
            os.chdir(work)
            get_settings.cache_clear()
            got = CliRunner().invoke(main, [*name, *arguments(command, work), *flags])
            crash = got.exception if got.exception and not isinstance(got.exception, SystemExit) else None
            get_settings.cache_clear()
            try:
                refuse_unready_folder(get_settings(), need_user=False)
                refusal = ""
            except RuntimeError as exc:
                refusal = str(exc)
            report[" ".join([*name, *flags])] = {
                "code": got.exit_code, "made": sorted({n for n in DATABASES if (data / n).exists()} - before),
                "output": " ".join(got.output.split()), "crash": f"{type(crash).__name__}: {crash}" if crash else "",
                "refusal": refusal,
            }
    return report


if __name__ == "__main__":
    result = json.dumps(run(Path(sys.argv[1]), sys.argv[2]))
    Path(sys.argv[1], "report.json").write_text(result, encoding="utf-8")
