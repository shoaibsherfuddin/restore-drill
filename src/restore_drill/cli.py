"""The command line."""

import argparse
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

import restore_drill
from restore_drill.checks import CheckError, load_checks
from restore_drill.demo import CHECKS, INCIDENT, DemoError, build, orders_after
from restore_drill.drill import DrillError, Report, drill, fingerprint


def words(time: timedelta) -> str:
    minutes = int(time.total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def show(report: Report) -> None:
    for r in report.results:
        status = "usable" if r.usable else "NOT USABLE"
        until = f"records until {r.newest_record:%H:%M}" if r.usable and r.newest_record else ""
        print(f"{r.taken:%Y-%m-%d %H:%M}  {status:<11} {until}")
        if r.usable and r.behind:
            print(f"{'':18}{words(r.behind)} older than its name says")
        if r.problems and r.sqlite_ok:
            print(f"{'':18}It opens. The integrity and foreign key checks pass. But:")
        for problem in r.problems:
            print(f"{'':18}{problem}")
    best = report.best
    if not best:
        print("\nNo usable backup.")
        return
    print(f"\nNewest usable: {best.path.name}, with records until {best.newest_record}")
    restore, check = best.restore_seconds, best.check_seconds
    print(f"Restore time, measured: {restore:.2f} s, and {check:.2f} s to check")


def verify(args: argparse.Namespace) -> int:
    if args.max_loss is not None and args.at is None:
        raise DrillError("--max-loss needs --at, the moment to count back from")
    try:
        at = datetime.fromisoformat(args.at) if args.at else None
    except ValueError as error:
        raise DrillError(f"{args.at} is not a time like 2026-03-02T12:00") from error
    if at and at.tzinfo:
        raise DrillError(f"--at {args.at} has a time zone, but the names of the backups have none")
    report = drill(args.folder, load_checks(args.checks), stop_early=not args.all, at=at)
    if report.left_out:
        print(f"Left out, named after {at}: {report.left_out}")
    show(report)
    if not report.unchanged:
        print("The backups changed during the drill. Something else is writing to them.")
        return 1
    best = report.best
    if not best or not best.newest_record:
        return 1
    if at:
        loss = at - best.newest_record
        print(f"Data loss at {at}: {words(loss)}")
        if args.max_loss is not None and loss > timedelta(minutes=args.max_loss):
            print(f"That is more than {args.max_loss} minutes.")
            return 1
    return 0


def demo(orders: int) -> int:
    folder = Path("demo")
    made = build(folder, orders)
    before = fingerprint(folder)
    print(f"An invented shop loses its database at {INCIDENT:%H:%M}. These are its backups.\n")
    report = drill(made.backups, load_checks(CHECKS))
    show(report)
    best = report.best
    if not best or not best.newest_record:
        return 1
    lost = orders_after(made.source, best.newest_record)
    print(f"Data loss, simulated: {words(INCIDENT - best.newest_record)}, {lost} orders")
    if fingerprint(folder) != before:
        print("The source or a backup changed!")
        return 1
    print(f"\nThe source and all backups are unchanged (SHA-256). Look at them in ./{folder}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="restore-drill", description=restore_drill.__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    show_demo = commands.add_parser("demo", help="six backups of an invented shop, in ./demo")
    show_demo.add_argument("--orders", type=int, default=20_000, help="orders before that day")
    check = commands.add_parser("verify", help="find the newest usable backup in a folder")
    check.add_argument("folder", type=Path)
    check.add_argument("--checks", type=Path, required=True, help="a TOML file with the rules")
    check.add_argument("--at", help="the moment of the loss, like 2026-03-02T12:00")
    check.add_argument("--max-loss", type=int, metavar="MINUTES", help="exit with 1 if it is more")
    check.add_argument("--all", action="store_true", help="also try backups that cannot be better")
    args = parser.parse_args(argv)
    try:
        return demo(args.orders) if args.command == "demo" else verify(args)
    except (CheckError, DemoError, DrillError, OSError) as error:
        print(f"restore-drill: {error}", file=sys.stderr)
        return 2
