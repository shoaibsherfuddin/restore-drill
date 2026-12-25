# restore-drill

**You have six backups. Which one can you really go back to?**

An invented shop loses its database at 12:00. It has a backup for every hour, and nobody has ever restored one:

```console
$ uv run restore-drill demo
2026-03-02 11:00  NOT USABLE
                  the file is damaged: Compressed file ended before the end-of-stream marker was reached
2026-03-02 10:00  NOT USABLE
                  It opens. The integrity and foreign key checks pass. But:
                  an order costs as much as its lines: 21 wrong
                  every order has exactly one payment, of the same amount: 11 wrong
                  stock is what was delivered minus what was sold: 59 wrong
2026-03-02 09:00  usable      records until 05:00
                  4 h 0 min older than its name says
2026-03-02 08:00  usable      records until 07:59
2026-03-02 07:00  usable      records until 06:59
2026-03-02 06:00  usable      records until 05:59

Newest usable: shop-2026-03-02T08-00.sql.gz, with records until 2026-03-02 07:59:42
Restore time, measured: 0.19 s, and 0.09 s to check
Data loss, simulated: 4 h 0 min, 484 orders

The source and all backups are unchanged (SHA-256). Look at them in ./demo
```

The three latest backups are all bad, each in its own way. **The one from 10:00 is the dangerous one**: it restores without an error and SQLite has no complaint. Whoever trusts it gets orders without lines and money that does not add up.

## Run it

You need [uv](https://docs.astral.sh/uv/). There are no other dependencies, and all data is invented.

```sh
git clone https://github.com/shoaibsherfuddin/restore-drill && cd restore-drill
uv run restore-drill demo     # about 5 seconds, writes only to ./demo
uv run pytest
```

For your own SQLite dumps (`sqlite3 shop.db .dump | gzip > shop-2026-03-02T08-00.sql.gz`):

```sh
uv run restore-drill verify BACKUPS --checks checks.toml --at 2026-03-02T12:00 --max-loss 60
```

**File names and records must use the same clock and time zone.** SQLite's `CURRENT_TIMESTAMP` is UTC, for example, so those backups need names from `date -u`. Times that carry a zone, like `08:00Z`, are refused. A name has no seconds, so it stands for its whole minute.

With `--at`, backups named after that moment are left out, because they may already hold the damage. The output says how many.

It exits with 0 if there is a usable backup within the allowed loss, 1 if not, and 2 if it cannot judge, for example because it may not read a file. So a scheduled job can run the drill long before anybody needs the answer.

## How the 10:00 backup went wrong

The script copied a live database one table at a time: first the order lines, then the payments, then the orders. The shop went on selling in between.

```
09:45  copies order_lines   sees orders 1 to 20,562
09:50  copies payments      sees orders 1 to 20,572
09:55  copies orders        sees orders 1 to 20,583, and 21 of them have no lines in this copy
```

Every line still finds its order, because the orders were copied last. So the foreign keys are fine. Only a rule of the business, "an order costs as much as its lines", shows that something is missing. The demo really makes the backup this way; nothing is deleted by hand afterwards.

## What it checks

1. **Restore**: unpack the dump and run it in a new temporary database.
2. **SQLite**: `integrity_check` and `foreign_key_check`.
3. **Your rules**: queries that return wrong rows, in [a small TOML file](src/restore_drill/shop-checks.toml). A rule that is only a comment is refused, because it would always pass.
4. **The newest record**, taken from the data. The 09:00 backup is complete and correct, but it was made from a replica that stopped at 05:00. The name says nothing about that.

`verify` starts with the latest file and stops when no older one can be better. That is not the first usable one: after 09:00 it still tries 08:00, which reaches three hours further.

## Two different numbers

| | What it means | Where it comes from |
| --- | --- | --- |
| **Restore time** | How long until the data is back | Measured on the machine that runs the drill |
| **Data loss** | How much work is gone for good | From the newest record to the loss. Simulated here |

They do not depend on each other. With ten times as many orders (`--orders 200000`), restoring took 2.0 s instead of 0.19 s on a MacBook Air M3, and the loss was still four hours.

## Safety

- The source and the backups are only read. Their SHA-256 and time of change are compared before and after.
- **A dump is a program.** Running one could also write to other files, for example with `ATTACH` or `VACUUM INTO`. The restore allows only tables, indexes, views, triggers and their rows, and the tests try the rest. A dump that would fill the disk or run an endless query is stopped.
- Your rules can only read.
- The demo removes an old `./demo` folder only if the demo made it.

## Limits

- **It is as good as your rules.** An error that no rule describes is not found. A lost order in the middle is seen because order numbers have no gaps; a changed product name would not be.
- If the latest records are missing completely, the backup looks like an older one. That is reported as data loss and not as an error.
- Only gzip-compressed SQL dumps of SQLite. The idea carries over to other databases, the code does not.
- The restore time covers unpacking and loading. In a real incident, noticing, deciding and fetching the backup usually take longer.
- Databases with virtual tables, such as FTS5 search, are always reported as not usable, because their dumps write to SQLite's own tables.
- A dump is loaded into memory. More than 2 GB of SQL or a restored database of more than 4 GB is refused. So is a backup with a query that is still running after ten minutes of restoring or of checking.

MIT license.
