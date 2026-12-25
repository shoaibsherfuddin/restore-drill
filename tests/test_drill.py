"""What counts as a usable backup. All data comes from the invented shop."""

import gzip
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from restore_drill.checks import CheckError, load_checks
from restore_drill.demo import CHECKS, START, Shop, build, copy_table_by_table, dump
from restore_drill.drill import drill, examine, fingerprint, restore

RULES = load_checks(CHECKS)
HOUR = timedelta(hours=1)


@pytest.fixture
def shop(tmp_path):
    shop = Shop(tmp_path / "source.db", orders=300)
    yield shop
    shop.close()


def name(at: datetime) -> str:
    return f"shop-{at:%Y-%m-%dT%H-%M}.sql.gz"


def save(folder: Path, at: datetime, script: str) -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / name(at)
    path.write_bytes(gzip.compress(script.encode()))
    return path


def result_of(path: Path):
    return drill(path.parent, RULES).results[0]


def edited(shop, tmp_path, *statements):
    """A backup of the shop after somebody changed it without any rules."""
    with sqlite3.connect(":memory:") as copy:
        copy.executescript(dump(shop.db))
        for statement in statements:
            copy.execute(statement)
        copy.commit()
        script = "\n".join(copy.iterdump())
    copy.close()
    return save(tmp_path / "backups", shop.now, script)


def test_a_complete_backup_is_usable_up_to_its_newest_record(shop, tmp_path):
    result = result_of(save(tmp_path / "backups", shop.now, dump(shop.db)))
    assert result.usable, result.problems
    (newest,) = shop.db.execute("SELECT max(at) FROM orders").fetchone()
    assert result.newest_record == datetime.fromisoformat(newest)
    assert result.restore_seconds > 0
    assert result.check_seconds > 0


def test_a_copy_made_table_by_table_opens_and_is_refused(shop, tmp_path):
    script = copy_table_by_table(shop, minutes=20)
    path = save(tmp_path / "backups", shop.now, script)

    # What a simple test would look at is all right.
    with restore(path, tmp_path) as database:
        db = sqlite3.connect(database)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM orders").fetchone()[0] > 300
        db.close()

    result = result_of(path)
    assert result.sqlite_ok
    assert not result.usable
    assert any("an order costs as much as its lines" in p for p in result.problems)


@pytest.mark.parametrize(
    ("statement", "problem"),
    [
        ("DELETE FROM orders WHERE id = 7", "relationships"),
        ("DELETE FROM payments WHERE id = 7", "exactly one payment"),
        ("DELETE FROM payments", "exactly one payment"),
        (
            "INSERT INTO payments (order_id, cents) SELECT order_id, 0 FROM payments LIMIT 1",
            "exactly one",
        ),
        ("UPDATE products SET stock = stock + 1 WHERE id = 1", "stock"),
        ("DROP TABLE payments", "no such table"),
    ],
)
def test_what_is_missing_is_named(shop, tmp_path, statement, problem):
    result = result_of(edited(shop, tmp_path, statement))
    assert not result.usable
    assert any(problem in p for p in result.problems), result.problems


def test_an_order_that_vanished_completely_leaves_a_gap(shop, tmp_path):
    result = result_of(
        edited(
            shop,
            tmp_path,
            "UPDATE products SET stock = stock + (SELECT coalesce(sum(quantity), 0) "
            "FROM order_lines WHERE product_id = products.id AND order_id = 7)",
            "DELETE FROM order_lines WHERE order_id = 7",
            "DELETE FROM payments WHERE order_id = 7",
            "DELETE FROM orders WHERE id = 7",
        )
    )
    assert [p.split(":")[0] for p in result.problems] == ["order numbers have no gaps"]


def test_an_empty_database_is_not_a_backup(shop, tmp_path):
    empty = [f"DELETE FROM {t}" for t in ("payments", "order_lines", "orders", "products")]
    result = result_of(edited(shop, tmp_path, *empty))
    assert not result.usable
    assert result.problems == ["it holds no records"]


def test_damaged_files_are_refused(shop, tmp_path):
    script = dump(shop.db)
    packed = gzip.compress(script.encode())
    flipped = bytearray(packed)
    flipped[len(packed) // 2] ^= 1
    no_end = script[: script.rindex("COMMIT")]
    for data in (
        packed[: len(packed) // 2],
        bytes(flipped),
        b"",
        b"not a backup",
        gzip.compress(no_end.encode()),
        gzip.compress(script[: len(script) // 2].encode()),
        gzip.compress(b"\xff\xfe\x00"),
        gzip.compress(b""),
    ):
        path = save(tmp_path / "backups", shop.now, "")
        path.write_bytes(data)
        assert not result_of(path).usable
    path.write_bytes(gzip.compress(no_end.encode()))
    assert result_of(path).problems == ["the end is missing: nothing was committed"]


def test_a_file_that_unpacks_to_too_much_is_refused(shop, tmp_path, monkeypatch):
    path = save(tmp_path / "backups", shop.now, dump(shop.db))
    monkeypatch.setattr("restore_drill.drill.LARGEST", 1000)
    assert "unpacks to more" in result_of(path).problems[0]


def test_a_change_during_the_drill_is_noticed(shop, tmp_path, monkeypatch):
    path = save(tmp_path / "backups", shop.now, dump(shop.db))

    def examine_while_somebody_writes(*args):
        path.write_bytes(path.read_bytes() + b"x")
        return examine(*args)

    monkeypatch.setattr("restore_drill.drill.examine", examine_while_somebody_writes)
    assert not drill(path.parent, RULES).unchanged


@pytest.mark.parametrize(
    "statement",
    [
        "ATTACH DATABASE '{path}' AS other; CREATE TABLE other.x (y);",
        "VACUUM INTO '{path}';",
        "PRAGMA writable_schema = ON;",
        "SELECT load_extension('{path}');",
    ],
)
def test_a_backup_cannot_reach_outside_its_folder(shop, tmp_path, statement):
    outside = tmp_path / "outside.db"
    script = dump(shop.db) + "\n" + statement.format(path=outside)
    result = result_of(save(tmp_path / "backups", shop.now, script))
    assert not result.usable
    assert not outside.exists()


def test_the_newest_usable_backup_is_chosen_by_its_content(shop, tmp_path):
    folder = tmp_path / "backups"
    old = dump(shop.db)
    shop.work(60)
    good = save(folder, shop.now, dump(shop.db))
    shop.work(60)
    stuck = save(folder, shop.now, old)  # A later name, but older content.
    shop.work(60)
    save(folder, shop.now, "not SQL")
    report = drill(folder, RULES)
    assert report.best is not None
    assert report.best.path == good
    late = next(r for r in report.results if r.path == stuck)
    assert late.usable
    assert late.behind is not None and late.behind >= 2 * HOUR


def test_older_backups_are_skipped_only_when_they_cannot_win(shop, tmp_path):
    folder = tmp_path / "backups"
    old = dump(shop.db)
    paths = []
    for script in (None, None, old):
        shop.work(60)
        paths.append(save(folder, shop.now, script or dump(shop.db)))
    report = drill(folder, RULES, stop_early=True)
    # The last one is stuck, so the second must be tried. The first cannot be newer than that.
    assert [r.path for r in report.results] == [paths[2], paths[1]]
    assert report.best is not None and report.best.path == paths[1]
    assert drill(folder, RULES).best == report.best or len(drill(folder, RULES).results) == 3


def test_records_newer_than_the_backup_are_a_problem(shop, tmp_path):
    result = result_of(save(tmp_path / "backups", shop.now - 5 * HOUR, dump(shop.db)))
    assert not result.usable
    assert any("newer than the backup" in p for p in result.problems)


def test_nothing_is_changed_and_nothing_is_left_behind(tmp_path):
    demo = build(tmp_path / "demo", orders=300)
    before = fingerprint(tmp_path)
    report = drill(demo.backups, RULES)
    assert fingerprint(tmp_path) == before
    assert report.unchanged
    demo.source.write_bytes(demo.source.read_bytes() + b"x")
    assert fingerprint(tmp_path) != before


@pytest.mark.parametrize("sql", ["DELETE FROM orders", "ATTACH DATABASE ':memory:' AS other"])
def test_checks_can_only_read(shop, tmp_path, sql):
    path = tmp_path / "bad.toml"
    path.write_text(
        f'newest_record = "SELECT max(at) FROM orders"\n[[check]]\nname = "x"\nsql = "{sql}"\n'
    )
    backup = save(tmp_path / "backups", shop.now, dump(shop.db))
    result = drill(backup.parent, load_checks(path)).results[0]
    assert not result.usable


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[",
        "newest_record = 1",
        'newest_record = "x"',
        'newest_record = "x"\ncheck = []',
        'newest_record = "x"\n[[check]]\nname = "y"',
    ],
)
def test_a_file_of_checks_must_be_complete(tmp_path, text):
    path = tmp_path / "checks.toml"
    path.write_text(text)
    with pytest.raises(CheckError):
        load_checks(path)


def test_the_shop_is_repeatable(tmp_path):
    one = Shop(tmp_path / "1.db", orders=50)
    two = Shop(tmp_path / "2.db", orders=50)
    assert dump(one.db) == dump(two.db)
    assert one.now == START
    one.close()
    two.close()
