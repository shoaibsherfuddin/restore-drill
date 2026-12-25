"""An invented shop, its backups of one morning, and what can go wrong with them."""

import gzip
import random
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

CHECKS = Path(__file__).with_name("shop-checks.toml")
START = datetime(2026, 3, 2, 5, 0)
INCIDENT = datetime(2026, 3, 2, 12, 0)
MARK = "made-by-drill"  # Only a folder with this file is ever removed.

SCHEMA = """
CREATE TABLE products (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, cents INTEGER NOT NULL,
    delivered INTEGER NOT NULL, stock INTEGER NOT NULL
);
CREATE TABLE orders (id INTEGER PRIMARY KEY, at TEXT NOT NULL, cents INTEGER NOT NULL);
CREATE TABLE order_lines (
    id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders (id),
    product_id INTEGER NOT NULL REFERENCES products (id),
    quantity INTEGER NOT NULL, cents INTEGER NOT NULL
);
CREATE TABLE payments (
    id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders (id), cents INTEGER NOT NULL
);
CREATE INDEX lines_by_order ON order_lines (order_id);
CREATE INDEX lines_by_product ON order_lines (product_id);
CREATE INDEX payments_by_order ON payments (order_id);
"""


class DemoError(Exception):
    pass


class Shop:
    """Sells two things a minute or so. Every order is one transaction."""

    def __init__(self, path: Path, orders: int, seed: int = 1) -> None:
        self.random = random.Random(seed)
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.prices = [self.random.randint(100, 5000) for _ in range(200)]
        self.db.executemany(
            "INSERT INTO products VALUES (?, ?, ?, 1000000, 1000000)",
            [(i + 1, f"product {i + 1}", cents) for i, cents in enumerate(self.prices)],
        )
        step = timedelta(seconds=30)
        self.now = START - orders * step
        for _ in range(orders):
            self.now += step
            self._sell()
        self.db.commit()

    def _sell(self) -> None:
        r = self.random
        lines = [(r.randint(1, len(self.prices)), r.randint(1, 3)) for _ in range(r.randint(1, 4))]
        total = sum(self.prices[product - 1] * quantity for product, quantity in lines)
        order = self.db.execute(
            "INSERT INTO orders (at, cents) VALUES (?, ?)", (self.now.isoformat(), total)
        ).lastrowid
        for product, quantity in lines:
            self.db.execute(
                "INSERT INTO order_lines (order_id, product_id, quantity, cents) "
                "VALUES (?, ?, ?, ?)",
                (order, product, quantity, self.prices[product - 1]),
            )
            self.db.execute(
                "UPDATE products SET stock = stock - ? WHERE id = ?", (quantity, product)
            )
        self.db.execute("INSERT INTO payments (order_id, cents) VALUES (?, ?)", (order, total))

    def work(self, minutes: int) -> None:
        end = self.now + timedelta(minutes=minutes)
        while (at := self.now + timedelta(seconds=self.random.randint(10, 50))) < end:
            self.now = at
            with self.db:
                self._sell()
        self.now = end

    def close(self) -> None:
        self.db.close()


def dump(db: sqlite3.Connection) -> str:
    """The right way: everything is read at one moment."""
    return "\n".join(db.iterdump())


def copy_table_by_table(shop: Shop, minutes: int) -> str:
    """The wrong way: the shop goes on selling between one table and the next."""
    with closing(sqlite3.connect(":memory:")) as copy:
        copy.executescript(SCHEMA)
        tables = ("order_lines", "payments", "orders", "products")
        for i, table in enumerate(tables):
            if i:
                shop.work(minutes // (len(tables) - 1))
            rows = shop.db.execute(f"SELECT * FROM {table}").fetchall()
            places = ", ".join("?" * len(rows[0]))
            copy.executemany(f"INSERT INTO {table} VALUES ({places})", rows)
        copy.commit()
        return dump(copy)


@dataclass(frozen=True)
class Demo:
    source: Path
    backups: Path


def build(folder: Path, orders: int) -> Demo:
    """The source database at the moment of the incident, and six backups of that morning."""
    if folder.exists():
        if not (folder / MARK).is_file():
            raise DemoError(f"{folder} exists and was not made by this demo")
        shutil.rmtree(folder)
    demo = Demo(folder / "source.db", folder / "backups")
    demo.backups.mkdir(parents=True)
    (folder / MARK).touch()

    def save(script: str, cut: bool = False) -> None:
        data = gzip.compress(script.encode(), 6, mtime=0)
        path = demo.backups / f"shop-{shop.now:%Y-%m-%dT%H-%M}.sql.gz"
        path.write_bytes(data[: len(data) * 2 // 3] if cut else data)

    shop = Shop(demo.source, orders)
    with closing(shop):
        stuck = dump(shop.db)
        for _ in range(3):  # 06:00, 07:00 and 08:00
            shop.work(60)
            save(dump(shop.db))
        shop.work(60)
        save(stuck)  # 09:00, but made from a replica that stopped at 05:00.
        shop.work(45)
        save(copy_table_by_table(shop, 15))  # 10:00
        shop.work(60)
        save(dump(shop.db), cut=True)  # 11:00, when the disk was full.
        shop.work(60)
    return demo


def orders_after(source: Path, moment: datetime) -> int:
    with closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as db:
        query = "SELECT count(*) FROM orders WHERE at > ?"
        return int(db.execute(query, (moment.isoformat(),)).fetchone()[0])
