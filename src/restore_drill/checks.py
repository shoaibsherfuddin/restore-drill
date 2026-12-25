"""The file that says what a usable backup must look like."""

import tomllib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path


class CheckError(Exception):
    pass


@dataclass(frozen=True)
class Check:
    name: str
    sql: str  # Returns the rows that are wrong.


@dataclass(frozen=True)
class Checks:
    newest_record: str
    quiet: timedelta
    checks: tuple[Check, ...]


def load_checks(path: Path) -> Checks:
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise CheckError(f"cannot read {path}: {error}") from error
    newest, quiet, rows = (
        data.get("newest_record"),
        data.get("quiet_minutes", 60),
        data.get("check"),
    )
    if not isinstance(newest, str):
        raise CheckError(f'{path} needs "newest_record", a query for the time of the newest record')
    if type(quiet) is not int or quiet < 0:
        raise CheckError(f'"quiet_minutes" in {path} must be a whole number')
    if not isinstance(rows, list) or not rows:
        raise CheckError(f"{path} has no [[check]], so every backup that opens would look usable")
    checks = []
    for row in rows:
        name, sql = (row.get("name"), row.get("sql")) if isinstance(row, dict) else (None, None)
        if not isinstance(name, str) or not isinstance(sql, str):
            raise CheckError(f'each [[check]] in {path} needs a "name" and "sql"')
        checks.append(Check(name, sql))
    return Checks(newest, timedelta(minutes=quiet), tuple(checks))
