"""Restores backups into a fresh database, one at a time, and checks what is inside."""

import gzip
import hashlib
import re
import sqlite3
import tempfile
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter

from restore_drill.checks import Checks

LARGEST = 2 * 1024**3  # Bytes of SQL. A small file can unpack to something enormous.
LARGEST_DATABASE = 4 * 1024**3  # Bytes on disk. A few words of SQL can fill it, too.
LONGEST = timedelta(minutes=10)  # To restore one backup, and again to check it.
MINUTE = timedelta(minutes=1)  # A file name has no seconds, so it stands for a whole minute.

# All that a dump needs to do. ATTACH and VACUUM INTO, for example, could write to other files.
_LOAD = {
    sqlite3.SQLITE_TRANSACTION,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER,
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_REINDEX,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_FUNCTION,
}
_LOOK = {
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}


class NotRestored(Exception):
    pass


class DrillError(Exception):
    pass


@dataclass(frozen=True)
class Result:
    path: Path
    taken: datetime  # From the file name.
    newest_record: datetime | None = None  # From the content.
    problems: list[str] = field(default_factory=list)
    restore_seconds: float = 0.0
    check_seconds: float = 0.0
    quiet: timedelta = timedelta(0)
    sqlite_ok: bool = False  # It opens, and the integrity and foreign key checks pass.

    @property
    def usable(self) -> bool:
        return not self.problems

    @property
    def behind(self) -> timedelta | None:
        """How much older the content is than the name says, if that is more than normal."""
        gap = self.taken - self.newest_record if self.newest_record else timedelta(0)
        return gap if gap > self.quiet else None


@dataclass(frozen=True)
class Report:
    results: list[Result]  # The latest name first.
    unchanged: bool
    left_out: int = 0  # Backups with a name from after the loss.

    @property
    def best(self) -> Result | None:
        usable = [r for r in self.results if r.usable]
        return max(usable, key=lambda r: (r.newest_record or datetime.min, r.taken), default=None)


def _only(db: sqlite3.Connection, allowed: set[int]) -> None:
    def decide(action: int, one: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_PRAGMA and allowed is _LOAD and one == "foreign_keys":
            return sqlite3.SQLITE_OK  # The first line of a dump from the sqlite3 program.
        return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY

    db.set_authorizer(decide)


def _limit(db: sqlite3.Connection) -> None:
    """Stops a statement that would fill the disk or never end."""
    (page,) = db.execute("PRAGMA page_size").fetchone()
    db.execute(f"PRAGMA max_page_count = {LARGEST_DATABASE // page}")
    end = perf_counter() + LONGEST.total_seconds()
    db.set_progress_handler(lambda: perf_counter() > end, 10_000)


def _reason(error: Exception) -> str:
    """What SQLite says, or something clearer where it says too little."""
    match getattr(error, "sqlite_errorcode", None):
        case sqlite3.SQLITE_INTERRUPT:
            return f"it takes longer than {LONGEST}"
        case sqlite3.SQLITE_FULL:
            return f"the disk is full, or the database is larger than {LARGEST_DATABASE:,} bytes"
    return str(error)


def _query(db: sqlite3.Connection, name: str, sql: str) -> sqlite3.Cursor:
    cursor = db.execute(sql)
    if cursor.description is None:  # Only a comment, for example. It would never find anything.
        raise DrillError(f'"{name}" returns no columns, so it is not a query')
    return cursor


@contextmanager
def restore(backup: Path, work: Path | None = None) -> Iterator[Path]:
    """A new database with the content of the backup. It is removed afterwards."""
    with tempfile.TemporaryDirectory(prefix="restore-drill-", dir=work) as folder:
        target = Path(folder) / "restored.db"
        try:
            with gzip.open(backup) as file:
                data = file.read(LARGEST + 1)
        except (OSError, EOFError, zlib.error) as error:
            raise NotRestored(f"the file is damaged: {error}") from error
        if len(data) > LARGEST:
            raise NotRestored("it unpacks to more than 2 GB")
        with closing(sqlite3.connect(target)) as db:
            _limit(db)
            _only(db, _LOAD)
            try:
                db.executescript(data.decode())
            except (sqlite3.Error, ValueError) as error:
                reason = _reason(error)
                if reason == "not authorized":
                    reason = (
                        "it needs more than tables, indexes, views and triggers, "
                        "for example virtual tables (such as FTS5) or other files"
                    )
                raise NotRestored(f"the restore stops: {reason}") from error
            if db.in_transaction:
                raise NotRestored("the end is missing: nothing was committed")
        yield target


def _look(
    database: Path, checks: Checks, taken: datetime, at: datetime | None
) -> tuple[datetime | None, list[str], bool]:
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        _limit(db)
        try:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                return None, ["the database file is damaged"], False
            orphans = db.execute("PRAGMA foreign_key_check").fetchall()
            _only(db, _LOOK)
            row = _query(db, "newest_record", checks.newest_record).fetchone()
            if row is None or row[0] is None:
                return None, ["it holds no records"], not orphans
            newest = datetime.fromisoformat(row[0])
        except (sqlite3.Error, TypeError, ValueError) as error:
            return None, [f"the newest record cannot be read: {_reason(error)}"], False
        if newest.tzinfo is not None:
            raise DrillError(
                f"the newest record has a time zone ({row[0]}), but the names of the backups "
                'have none: let "newest_record" return the time on their clock, without a zone'
            )
        problems = []
        if orphans:
            tables = ", ".join(sorted({str(o[0]) for o in orphans}))
            problems.append(f"relationships: {len(orphans)} rows point to nothing ({tables})")
        if newest - taken >= MINUTE:
            problems.append(f"it has records from {newest}, newer than the backup")
        elif at and newest > at:
            problems.append(f"it has records from {newest}, after the loss")
        for check in checks.checks:
            try:
                wrong = sum(1 for _ in _query(db, check.name, check.sql))
            except sqlite3.Error as error:
                problems.append(f"{check.name}: {_reason(error)}")
                continue
            if wrong:
                problems.append(f"{check.name}: {wrong} wrong")
        return newest, problems, not orphans


def examine(path: Path, taken: datetime, checks: Checks, at: datetime | None = None) -> Result:
    begin = perf_counter()
    try:
        with restore(path) as database:
            restored = perf_counter()
            newest, problems, sqlite_ok = _look(database, checks, taken, at)
            done = perf_counter()
    except NotRestored as error:
        return Result(path, taken, None, [str(error)], perf_counter() - begin)
    seconds = restored - begin, done - restored
    return Result(path, taken, newest, problems, *seconds, checks.quiet, sqlite_ok)


def fingerprint(folder: Path) -> dict[str, tuple[str, int]]:
    """The SHA-256 and time of change of every file in a folder."""
    found = {}
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        found[str(path.relative_to(folder))] = digest, path.stat().st_mtime_ns
    return found


def _backups(folder: Path) -> list[tuple[datetime, Path]]:
    found = []
    for path in folder.glob("*.sql.gz"):
        stamp = re.search(r"\d{4}-\d\d-\d\dT\d\d-\d\d", path.name)
        try:
            taken = datetime.strptime(stamp[0] if stamp else "", "%Y-%m-%dT%H-%M")
        except ValueError as error:
            raise DrillError(
                f"{path.name} has no time like 2026-03-02T08-00 in its name"
            ) from error
        found.append((taken, path))
    if not found:
        raise DrillError(f"there are no backups (*.sql.gz) in {folder}")
    return sorted(found, reverse=True)


def drill(
    folder: Path, checks: Checks, stop_early: bool = False, at: datetime | None = None
) -> Report:
    """Tries the backups, latest first. With `stop_early`, not those that cannot be better.

    With `at`, the moment of the loss, not those from after it: they may hold the damage.
    """
    found = _backups(folder)
    backups = [(taken, path) for taken, path in found if at is None or taken <= at]
    before = fingerprint(folder)
    report = Report([], True, len(found) - len(backups))
    for taken, path in backups:
        best = report.best
        # Newer records are refused, so the minute in the name is the most a backup can offer.
        if stop_early and best and best.newest_record and best.newest_record - taken >= MINUTE:
            break
        report.results.append(examine(path, taken, checks, at))
    return Report(report.results, fingerprint(folder) == before, report.left_out)
