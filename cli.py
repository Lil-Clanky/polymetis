"""``hermes polymetis``: the report on what Polymetis decided and what the models used."""

import argparse
import json
import sys

from . import hooks, log, report


def days(text: str) -> int:  # named for argparse's message: "invalid days value"
    value = int(text)
    if not 1 <= value <= 36500:
        raise argparse.ArgumentTypeError("expected 1 to 36500 days")
    return value


def setup_parser(parser: argparse.ArgumentParser) -> None:
    # The dest must differ from Hermes's own `command`, which names `polymetis` itself.
    sub = parser.add_subparsers(dest="polymetis_command", required=True, metavar="<command>")
    p = sub.add_parser("report", help="show what Polymetis decided and which skills the models used")
    p.add_argument("--days", type=days, default=30, help="look at the last N days, 1 to 36500 (default 30)")
    p.add_argument("--json", action="store_true", help="print the numbers as JSON, for scripts and panels")


def handle(args: argparse.Namespace, out=None) -> int:
    out = out or sys.stdout
    if args.polymetis_command == "report":
        path = hooks.log_path()
        try:
            records = log.read(path)
        except OSError as e:
            problem = f"Polymetis cannot read its log ({type(e).__name__})"
            out.write((json.dumps({"error": problem, "log": str(path)}) if args.json else f"{problem}: {path}") + "\n")
            return 1
        summary = report.summary(records, days=args.days, catalogs=hooks.catalogs())
        if args.json:
            out.write(json.dumps({**summary, "log": str(path)}, indent=2) + "\n")
        else:
            out.write(report.as_text(summary) + "\n")
            out.write(f"Log: {path}\n")
    return 0
