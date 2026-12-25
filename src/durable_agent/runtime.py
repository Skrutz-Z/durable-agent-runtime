"""Crash-safe runs for agents that touch the real world.

A workflow is an ordinary function. Everything it does through the context is written to a journal
in SQLite, so a new process can replay the finished part and carry on. The hard part is a crash
between doing something and writing down that it was done. That gap is closed per effect: by a
stable key, by asking the other system, or by asking a person. It is never closed by guessing.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    workflow TEXT NOT NULL,
    input TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    detail TEXT NOT NULL DEFAULT '',
    result TEXT,
    epoch INTEGER NOT NULL DEFAULT 0,
    lease_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS journal (
    run_id TEXT NOT NULL REFERENCES runs (id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    args TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    decided_by TEXT,
    PRIMARY KEY (run_id, seq)
);
"""
RUNNABLE = ("pending", "running", "paused")


class NotDone(Exception):
    """Raise this from an effect when the action certainly did not happen, e.g. a 4xx answer."""


class StepFailed(Exception):
    """A step or effect failed. Replays raise it again, so workflows may catch it safely."""


class Rejected(StepFailed):
    """A person said no."""


class JournalMismatch(Exception):
    """The workflow did something else than last time, so the journal cannot be replayed."""


class LeaseLost(Exception):
    """Another worker has taken over this run."""


class RunError(ValueError):
    """The request does not fit the state of the run."""


class _Suspend(BaseException):
    """Stop here for now. Not an Exception, so `except Exception` in a workflow cannot eat it."""

    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


class Runtime:
    def __init__(
        self,
        path: str | Path,
        workflows: dict[str, Callable[[Context, Any], Any]] | None = None,
        *,
        lease_seconds: float = 60,
        clock: Callable[[], float] = time.time,
        hook: Callable[[str], None] = lambda point: None,
    ) -> None:
        self.workflows = workflows or {}
        self.lease_seconds = lease_seconds
        self.clock = clock
        self.hook = hook  # called around every write, so tests can stop the process there
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = FULL")  # a commit must survive a power cut
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def _write(self, point: str) -> Any:
        self.hook(f"before {point}")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")
        self.hook(f"after {point}")

    # starting and running

    def start(self, workflow: str, payload: Any, run_id: str | None = None) -> str:
        """Create a run. Repeating a call with the same run_id and input is harmless."""
        if workflow not in self.workflows:
            raise RunError(f"unknown workflow {workflow!r}")
        run_id = run_id or uuid.uuid4().hex[:12]
        with self._write("start"):
            self.db.execute(
                "INSERT OR IGNORE INTO runs (id, workflow, input) VALUES (?, ?, ?)",
                (run_id, workflow, _dump(payload)),
            )
            run = self.run_info(run_id)
            if (run["workflow"], run["input"]) != (workflow, _dump(payload)):
                raise RunError(f"run {run_id!r} already exists with other input")
        return run_id

    def run(self, run_id: str) -> str:
        """Advance a run as far as it can go now and return its status."""
        info = self.run_info(run_id)
        if info["status"] not in RUNNABLE:
            return info["status"]
        if info["workflow"] not in self.workflows:
            raise RunError(f"unknown workflow {info['workflow']!r}")
        with self._write("claim"):
            claimed = self.db.execute(
                "UPDATE runs SET status = 'running', detail = '', epoch = epoch + 1,"
                " lease_until = ? WHERE id = ? AND lease_until <= ?"
                " AND status IN ('pending', 'running', 'paused')",
                (self.clock() + self.lease_seconds, run_id, self.clock()),
            ).rowcount
        if not claimed:
            return self.run_info(run_id)["status"]  # someone else is on it
        epoch = self.run_info(run_id)["epoch"]
        context = Context(self, run_id, epoch)
        status, detail, result = "done", "", None
        try:
            result = self.workflows[info["workflow"]](context, json.loads(info["input"]))
            context.check_finished()
        except _Suspend as pause:
            status, detail = pause.status, pause.detail
        except JournalMismatch as exc:
            status, detail = "failed", f"journal mismatch: {exc}"
        except LeaseLost:
            return self.run_info(run_id)["status"]
        except Exception as exc:
            status, detail = "failed", f"{type(exc).__name__}: {exc}"
        try:
            with self._write("finish"):
                self._fence(run_id, epoch)
                self.db.execute(
                    "UPDATE runs SET status = ?, detail = ?, result = ?, lease_until = 0"
                    " WHERE id = ?",
                    (status, detail, _dump(result) if status == "done" else None, run_id),
                )
        except LeaseLost:
            return self.run_info(run_id)["status"]
        return status

    def run_all(self) -> dict[str, str]:
        """What a worker does after a restart: pick up every run that nobody is working on."""
        rows = self.db.execute(
            "SELECT id FROM runs WHERE status IN ('pending', 'running', 'paused')"
            " AND lease_until <= ? ORDER BY rowid",
            (self.clock(),),
        ).fetchall()
        return {row["id"]: self.run(row["id"]) for row in rows}

    # looking and deciding

    def run_info(self, run_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunError(f"there is no run {run_id!r}")
        return dict(row)

    def result(self, run_id: str) -> Any:
        info = self.run_info(run_id)
        if info["status"] != "done":
            raise RunError(f"run {run_id!r} is {info['status']}: {info['detail']}")
        return json.loads(info["result"])

    def questions(self) -> list[dict[str, Any]]:
        """Everything that is waiting for a person."""
        rows = self.db.execute(
            "SELECT run_id, seq, name, args, status FROM journal"
            " WHERE status IN ('waiting', 'uncertain') ORDER BY run_id, seq"
        )
        return [{**dict(row), "args": json.loads(row["args"])} for row in rows]

    def approve(self, run_id: str, seq: int, by: str) -> None:
        self._decide(run_id, seq, "waiting", "ready", by)

    def reject(self, run_id: str, seq: int, by: str) -> None:
        self._decide(run_id, seq, "waiting", "rejected", by)

    def resolve(self, run_id: str, seq: int, happened: bool, by: str, result: Any = None) -> None:
        """Settle an effect whose outcome was unknown, after a person has looked it up."""
        status = "done" if happened else "ready"
        self._decide(run_id, seq, "uncertain", status, by, _dump(result) if happened else None)

    def retry(self, run_id: str) -> None:
        """Let a failed run try its last failed step again."""
        with self._write("retry"):
            if self.run_info(run_id)["status"] != "failed":
                raise RunError("only failed runs can be retried")
            self.db.execute(
                "DELETE FROM journal WHERE run_id = ? AND status = 'failed'"
                " AND seq = (SELECT MAX(seq) FROM journal WHERE run_id = ?)",
                (run_id, run_id),
            )
            self.db.execute("UPDATE runs SET status = 'pending' WHERE id = ?", (run_id,))

    def _decide(
        self, run_id: str, seq: int, expected: str, status: str, by: str, result: str | None = None
    ) -> None:
        if not by.strip():
            raise RunError("say who decided")
        with self._write("decision"):
            changed = self.db.execute(
                "UPDATE journal SET status = ?, decided_by = ?, result = ?"
                " WHERE run_id = ? AND seq = ? AND status = ?",
                (status, by, result, run_id, seq, expected),
            ).rowcount
            if not changed:
                raise RunError(f"nothing to decide at {run_id}:{seq}")
            # The worker may still be saving its own status. Fencing it off makes ours win.
            self.db.execute(
                "UPDATE runs SET status = 'pending', epoch = epoch + 1, lease_until = 0"
                " WHERE id = ?",
                (run_id,),
            )

    def _fence(self, run_id: str, epoch: int) -> None:
        if self.run_info(run_id)["epoch"] != epoch:
            raise LeaseLost(run_id)


class Context:
    """What a workflow uses to act. Everything outside of it must be deterministic."""

    def __init__(self, runtime: Runtime, run_id: str, epoch: int) -> None:
        self.run_id = run_id
        self._runtime = runtime
        self._epoch = epoch
        self._seq = 0

    def step(self, name: str, work: Callable[[], Any]) -> Any:
        """Do something that is safe to repeat, such as a model call, and keep its result.

        After a crash it may run twice, but the workflow only ever sees one answer.
        """
        seq, entry = self._open("step", name, None, "ready")
        if entry["status"] == "done":
            return json.loads(entry["result"])
        if entry["status"] == "failed":
            raise StepFailed(entry["result"])
        try:
            result = _dump(work())
        except Exception as exc:
            self._save(seq, "failed", f"{name}: {type(exc).__name__}: {exc}")
            raise StepFailed(f"{name}: {type(exc).__name__}: {exc}") from exc
        self._save(seq, "done", result)
        return json.loads(result)

    def effect(
        self,
        name: str,
        act: Callable[..., Any],
        args: dict[str, Any],
        *,
        idempotent: bool = False,
        check: Callable[[str], Any] | None = None,
        approval: bool = False,
        attempts: int = 3,
    ) -> Any:
        """Change something outside, as `act(key, **args)`, without ever doing it twice.

        Say how a crash in the middle can be settled:
        - idempotent: the other system ignores a second call with the same key
        - check: `check(key)` returns the earlier result, or None if it never happened
        - neither: the run stops and a person decides
        With approval, a person first has to accept exactly these arguments.
        """
        seq, entry = self._open("effect", name, args, "waiting" if approval else "ready")
        key = hashlib.sha256(f"{self.run_id}:{seq}".encode()).hexdigest()[:32]
        status = entry["status"]
        if status == "done":
            return json.loads(entry["result"])
        if status == "failed":
            raise StepFailed(entry["result"])
        if status == "rejected":
            raise Rejected(f"{name} was rejected by {entry['decided_by']}")
        if status == "waiting":
            raise _Suspend("waiting", f"{name} needs approval")
        if status == "uncertain":
            raise _Suspend("uncertain", f"{name} may or may not have happened")

        problem = "the previous worker stopped"
        for _ in range(max(attempts, 1)):
            if status == "started":
                if check is not None:
                    try:
                        found = check(key)
                    except Exception as exc:
                        problem = f"{type(exc).__name__}: {exc}"
                        continue
                    if found is not None:
                        return self._finish(seq, found)
                elif not idempotent:
                    break
            else:
                self._save(seq, "started", None)
                status = "started"
            try:
                result = act(key, **json.loads(entry["args"]))
            except NotDone as exc:
                self._save(seq, "failed", f"{name}: {exc}")
                raise StepFailed(f"{name}: {exc}") from exc
            except Exception as exc:  # a timeout does not say whether it happened
                problem = f"{type(exc).__name__}: {exc}"
                continue
            return self._finish(seq, result)
        if check is None and not idempotent:
            self._save(seq, "uncertain", None)
            raise _Suspend("uncertain", f"{name} may or may not have happened ({problem})")
        raise _Suspend("paused", f"{name} is unavailable ({problem})")

    def _finish(self, seq: int, result: Any) -> Any:
        self._save(seq, "done", _dump(result))
        return result

    def _open(self, kind: str, name: str, args: Any, status: str) -> tuple[int, dict[str, Any]]:
        """Get the journal entry for the next action, creating it the first time."""
        runtime, seq = self._runtime, self._seq
        self._seq += 1
        query = "SELECT * FROM journal WHERE run_id = ? AND seq = ?"
        row = runtime.db.execute(query, (self.run_id, seq)).fetchone()
        if row is None:
            with runtime._write(f"open {name}"):
                runtime._fence(self.run_id, self._epoch)
                runtime.db.execute(
                    "INSERT INTO journal (run_id, seq, kind, name, args, status)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (self.run_id, seq, kind, name, _dump(args), status),
                )
            row = runtime.db.execute(query, (self.run_id, seq)).fetchone()
        if (row["kind"], row["name"], row["args"]) != (kind, name, _dump(args)):
            raise JournalMismatch(
                f"action {seq} was {row['kind']} {row['name']} {row['args']},"
                f" now it is {kind} {name} {_dump(args)}"
            )
        return seq, dict(row)

    def _save(self, seq: int, status: str, result: str | None) -> None:
        runtime = self._runtime
        with runtime._write(f"save {seq} {status}"):
            runtime._fence(self.run_id, self._epoch)
            runtime.db.execute(
                "UPDATE journal SET status = ?, result = ? WHERE run_id = ? AND seq = ?",
                (status, result, self.run_id, seq),
            )
            runtime.db.execute(
                "UPDATE runs SET lease_until = ? WHERE id = ?",
                (runtime.clock() + runtime.lease_seconds, self.run_id),
            )

    def check_finished(self) -> None:
        count = self._runtime.db.execute(
            "SELECT COUNT(*) FROM journal WHERE run_id = ?", (self.run_id,)
        ).fetchone()[0]
        if count > self._seq:
            raise JournalMismatch(f"the journal has {count} actions, the workflow did {self._seq}")


def exit_now(code: int = 137) -> None:
    """Die the way a killed process does: no cleanup, no flushing, no exception handlers."""
    os._exit(code)
