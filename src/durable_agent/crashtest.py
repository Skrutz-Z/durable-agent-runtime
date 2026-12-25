"""Kill a refund agent at every possible moment, restart it, and count what happened outside.

The outside world is a second SQLite database that plays a payment provider and a mail service.
Each crash is a real `os._exit` in a real process.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .runtime import Runtime, exit_now

Hook = Callable[[str], None]
MAX_RESTARTS = 10


class World:
    """Counts real effects. `support` is what its API offers: keys, lookup or nothing."""

    def __init__(self, path: Path, support: str, hook: Hook) -> None:
        self.support, self.hook = support, hook
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("CREATE TABLE IF NOT EXISTS log (kind TEXT, key TEXT, detail TEXT)")

    def _log(self, kind: str, key: str, detail: str) -> None:
        self.db.execute("INSERT INTO log VALUES (?, ?, ?)", (kind, key, detail))

    def count(self, kind: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM log WHERE kind = ?", (kind,)).fetchone()[0]

    def find(self, kind: str, key: str) -> str | None:
        row = self.db.execute("SELECT detail FROM log WHERE kind = ? AND key = ?", (kind, key))
        found = row.fetchone()
        return found[0] if found else None

    def act(self, kind: str, key: str, detail: str) -> str:
        self.hook(f"before {kind}")
        if self.support != "keys" or self.find(kind, key) is None:
            self._log(kind, key, detail)
        self.hook(f"after {kind}")  # it happened, but nobody has written that down yet
        return detail

    def ask_model(self) -> int:
        """A model does not give the same answer twice: 40 the first time, then 41, 42..."""
        self.hook("before model call")
        amount = 40 + self.count("model call")
        self._log("model call", "", str(amount))
        return amount


def refund_agent(world: World) -> Callable[[Any, Any], str]:
    """Decide on an amount, refund it after approval, tell the customer."""

    def options(kind: str) -> dict[str, Any]:
        if world.support == "keys":
            return {"idempotent": True}
        if world.support == "lookup":
            return {"check": lambda key: world.find(kind, key)}
        return {}

    def workflow(ctx: Any, order: str) -> str:
        amount = ctx.step("decide amount", world.ask_model)
        detail = f"{amount} for {order}"
        ctx.effect(
            "refund",
            lambda key, detail: world.act("refund", key, detail),
            {"detail": detail},
            approval=True,
            **options("refund"),
        )
        ctx.effect(
            "email",
            lambda key, detail: world.act("email", key, detail),
            {"detail": detail},
            **options("email"),
        )
        return detail

    return workflow


class Simple:
    """The two common ways to run such an agent, with the same interface as Context.

    Without checkpoints a restart begins at the top. With them, finished actions are skipped, but
    an action that was cut off is simply done again.
    """

    def __init__(self, path: Path, world: World, checkpoints: bool, hook: Hook) -> None:
        self.world, self.checkpoints, self.hook = world, checkpoints, hook
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("CREATE TABLE IF NOT EXISTS done (name TEXT PRIMARY KEY, result)")

    def _once(self, name: str, work: Callable[[], Any]) -> Any:
        if self.checkpoints:
            row = self.db.execute("SELECT result FROM done WHERE name = ?", (name,)).fetchone()
            if row:
                return row[0]
        result = work()
        self.hook(f"before checkpoint {name}")
        self.db.execute("INSERT OR REPLACE INTO done VALUES (?, ?)", (name, result))
        self.hook(f"after checkpoint {name}")
        return result

    def step(self, name: str, work: Callable[[], Any]) -> Any:
        return self._once(name, work)

    def effect(
        self, name: str, act: Callable[..., Any], args: Any, approval: bool = False, **_: Any
    ) -> Any:
        if approval:
            self._once(f"approve {name}", lambda: self.world._log("approval", "", str(args)))
        # A key made up on the spot is new after every restart, so the provider cannot help.
        return self._once(name, lambda: act(uuid.uuid4().hex, **args))


@dataclass(frozen=True)
class Strategy:
    label: str
    kind: str
    support: str


STRATEGIES = [
    Strategy("Restart from the top", "restart", "keys"),
    Strategy("Checkpoint after each step", "checkpoint", "keys"),
    Strategy("durable-agent, API accepts keys", "durable", "keys"),
    Strategy("durable-agent, API can be queried", "durable", "lookup"),
    Strategy("durable-agent, API offers neither", "durable", "nothing"),
]


def session(folder: Path, strategy: Strategy, hook: Hook, flush: bool = True) -> bool:
    """One process lifetime, with a person who answers questions at once. True when finished.

    Without flush, writes are not forced to disk. That only matters for power cuts.
    """
    world = World(folder / "world.db", strategy.support, hook)
    agent = refund_agent(world)
    if strategy.kind != "durable":
        agent(Simple(folder / "run.db", world, strategy.kind == "checkpoint", hook), "order-1")
        return True
    runtime = Runtime(folder / "run.db", {"refund": agent}, lease_seconds=0, hook=hook)
    if not flush:
        for db in (world.db, runtime.db):
            db.execute("PRAGMA synchronous = OFF")
    runtime.start("refund", "order-1", run_id="r1")
    while runtime.run("r1") in ("waiting", "uncertain"):
        for question in runtime.questions():
            run_id, seq, args = question["run_id"], question["seq"], question["args"]
            if question["status"] == "waiting":
                world._log("approval", "", str(args))
                runtime.approve(run_id, seq, by="tester")
            else:
                # The person opens the provider's dashboard and looks for this refund.
                world._log("manual check", "", str(args))
                happened = world.count(question["name"]) > 0
                runtime.resolve(run_id, seq, happened, by="tester", result=args["detail"])
    return runtime.run_info("r1")["status"] == "done"


def worker(folder: Path, strategy: Strategy, crash_at: int) -> None:
    """Entry point of the child process. Dies at the given crash point, counted from 1."""
    passed = 0

    def hook(point: str) -> None:
        nonlocal passed
        passed += 1
        if passed == crash_at:
            (folder / "crashed").write_text(point)
            exit_now()

    if not session(folder, strategy, hook):
        sys.exit(1)


@dataclass
class Outcome:
    crash_point: str
    refunds: int
    emails: int
    approvals: int
    manual_checks: int
    model_calls: int


def crash_once(strategy: Strategy, crash_at: int) -> Outcome | None:
    """Crash at one point, then restart without crashing. None if the run ended before it."""
    index = STRATEGIES.index(strategy)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        folder = Path(name)
        command = [sys.executable, "-m", "durable_agent.crashtest", name, str(index)]
        subprocess.run([*command, str(crash_at)])
        marker = folder / "crashed"
        if not marker.exists():
            return None
        subprocess.run([*command, "0"], check=True)
        world = World(folder / "world.db", strategy.support, lambda point: None)
        counts = [world.count(k) for k in ("refund", "email", "approval", "manual check")]
        outcome = Outcome(marker.read_text(), *counts, world.count("model call"))
        world.db.close()
        return outcome


def crash_everywhere(strategy: Strategy) -> list[Outcome]:
    outcomes = []
    while (outcome := crash_once(strategy, len(outcomes) + 1)) is not None:
        outcomes.append(outcome)
    return outcomes


def report() -> tuple[str, bool]:
    lines = [
        "# Crash test",
        "",
        "A refund agent is killed at one point, restarted, and left to finish. This is repeated",
        "for every point before and after a write or an outside call. Correct is one refund and",
        "one email.",
        "",
        "| Strategy | Crash points | Double refund | Double email | Approval asked again "
        "| Settled by a person |",
        "|---|---|---|---|---|---|",
    ]
    details = []
    ok = True
    for strategy in STRATEGIES:
        outcomes = crash_everywhere(strategy)
        n = len(outcomes)
        refunds = sum(o.refunds != 1 for o in outcomes)
        emails = sum(o.emails != 1 for o in outcomes)
        again = sum(o.approvals > 1 for o in outcomes)
        manual = sum(o.manual_checks > 0 for o in outcomes)
        cells = [strategy.label, n, refunds, emails, again, manual]
        lines.append("| " + " | ".join(map(str, cells)) + " |")
        if strategy.kind == "durable":
            ok = ok and n > 0 and not refunds and not emails
        bad = [o.crash_point for o in outcomes if o.refunds != 1]
        if bad:
            details.append(f"- {strategy.label}: {', '.join(bad)}")
    lines += ["", "Crash points that led to a second refund:", "", *details]
    return "\n".join(lines), ok


if __name__ == "__main__":
    worker(Path(sys.argv[1]), STRATEGIES[int(sys.argv[2])], int(sys.argv[3]))
