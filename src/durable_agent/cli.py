"""Inspect runs, answer their questions, and run the crash test."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .crashtest import report
from .runtime import RunError, Runtime


def _open(path: Path) -> Runtime:
    if not path.exists():
        raise RunError(f"{path} does not exist")
    return Runtime(path)


def cmd_runs(args: argparse.Namespace) -> int:
    for row in _open(args.db).db.execute("SELECT id, workflow, status, detail FROM runs"):
        print(f"{row['id']}  {row['workflow']}  {row['status']}  {row['detail']}".rstrip())
    return 0


def cmd_questions(args: argparse.Namespace) -> int:
    for item in _open(args.db).questions():
        ask = "approve?" if item["status"] == "waiting" else "did this happen?"
        arguments = json.dumps(item["args"])
        print(f"{item['run_id']} {item['seq']}  {ask}  {item['name']} {arguments}")
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    runtime = _open(args.db)
    if args.answer == "approve":
        runtime.approve(args.run, args.seq, args.by)
    elif args.answer == "reject":
        runtime.reject(args.run, args.seq, args.by)
    else:
        result = json.loads(args.result) if args.result else None
        runtime.resolve(args.run, args.seq, args.answer == "happened", args.by, result)
    print("Recorded. The run continues the next time a worker picks it up.")
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    _open(args.db).retry(args.run)
    return 0


def cmd_crash_test(args: argparse.Namespace) -> int:
    text, ok = report()
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8", newline="\n")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="durable-agent", description=__doc__)
    commands = parser.add_subparsers(required=True)
    subs = {
        "runs": (cmd_runs, "list runs"),
        "questions": (cmd_questions, "list what is waiting for a person"),
        "decide": (cmd_decide, "answer a question"),
        "retry": (cmd_retry, "retry the failed step of a run"),
    }
    for name, (handler, text) in subs.items():
        sub = commands.add_parser(name, help=text)
        sub.add_argument("--db", type=Path, default=Path("runs.db"))
        sub.set_defaults(handler=handler)
        if name in ("decide", "retry"):
            sub.add_argument("run")
        if name == "decide":
            sub.add_argument("seq", type=int)
            sub.add_argument("answer", choices=["approve", "reject", "happened", "did-not-happen"])
            sub.add_argument("--by", required=True, help="who decided")
            sub.add_argument("--result", help="JSON result, if it happened")
    sub = commands.add_parser("crash-test", help="kill an agent at every point and count effects")
    sub.add_argument("--out", type=Path)
    sub.set_defaults(handler=cmd_crash_test)
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (RunError, json.JSONDecodeError) as exc:
        print(f"durable-agent: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
