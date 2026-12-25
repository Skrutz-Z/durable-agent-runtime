from pathlib import Path

import pytest

from durable_agent.cli import main
from durable_agent.crashtest import STRATEGIES, World, crash_once, session
from durable_agent.runtime import NotDone, Rejected, RunError, Runtime, StepFailed


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def make(tmp_path):
    opened = []

    def build(workflow, **options):
        runtime = Runtime(tmp_path / "runs.db", {"w": workflow}, **options)
        opened.append(runtime)
        return runtime

    yield build
    for runtime in opened:
        runtime.close()


def test_result_is_kept_and_finished_runs_do_not_run_again(make):
    calls = []
    runtime = make(lambda ctx, n: ctx.step("double", lambda: calls.append(1) or n * 2))
    run = runtime.start("w", 21)
    assert runtime.run(run) == "done" and runtime.run(run) == "done"
    assert runtime.result(run) == 42 and calls == [1]


def test_start_is_idempotent_but_not_for_other_input(make):
    runtime = make(lambda ctx, n: n)
    assert runtime.start("w", 1, "a") == runtime.start("w", 1, "a")
    with pytest.raises(RunError):
        runtime.start("w", 2, "a")


def test_approval_survives_a_restart_and_covers_exact_arguments(make):
    paid = []

    def workflow(ctx, amount):
        return ctx.effect(
            "pay",
            lambda key, amount: paid.append(amount),
            {"amount": amount},
            idempotent=True,
            approval=True,
        )

    run = make(workflow).start("w", 5)
    assert make(workflow).run(run) == "waiting"
    runtime = make(workflow)
    [question] = runtime.questions()
    assert question["args"] == {"amount": 5} and paid == []
    runtime.approve(run, question["seq"], by="sam")
    assert make(workflow).run(run) == "done" and paid == [5]
    with pytest.raises(RunError):
        runtime.approve(run, question["seq"], by="sam")


def test_rejection_can_be_handled_by_the_workflow(make):
    def workflow(ctx, _):
        try:
            ctx.effect("pay", lambda key: 1, {}, approval=True)
        except Rejected as exc:
            return str(exc)

    runtime = make(workflow)
    run = runtime.start("w", None)
    runtime.run(run)
    runtime.reject(run, 0, by="sam")
    assert runtime.run(run) == "done"
    assert runtime.result(run) == "pay was rejected by sam"


def test_a_decision_needs_a_name(make):
    runtime = make(lambda ctx, _: ctx.effect("pay", lambda key: 1, {}, approval=True))
    run = runtime.start("w", None)
    runtime.run(run)
    with pytest.raises(RunError):
        runtime.approve(run, 0, by=" ")


def test_timeout_is_retried_with_the_same_key(make):
    keys = []

    def flaky(key):
        keys.append(key)
        if len(keys) < 3:
            raise TimeoutError("slow")
        return "ok"

    runtime = make(lambda ctx, _: ctx.effect("pay", flaky, {}, idempotent=True))
    run = runtime.start("w", None)
    assert runtime.run(run) == "done"
    assert len(keys) == 3 and len(set(keys)) == 1


def test_outage_pauses_the_run_and_it_recovers_later(make):
    down = [True]

    def act(key):
        if down[0]:
            raise ConnectionError("down")
        return "ok"

    runtime = make(lambda ctx, _: ctx.effect("pay", act, {}, idempotent=True))
    run = runtime.start("w", None)
    assert runtime.run(run) == "paused"
    down[0] = False
    assert runtime.run_all() == {run: "done"}


def test_check_is_used_before_repeating(make):
    done = {}

    def act(key):
        done[key] = "receipt"
        raise TimeoutError("the answer got lost")

    runtime = make(lambda ctx, _: ctx.effect("pay", act, {}, check=done.get))
    run = runtime.start("w", None)
    assert runtime.run(run) == "done"
    assert runtime.result(run) == "receipt" and len(done) == 1


def test_without_key_or_check_a_timeout_goes_to_a_person(make):
    calls = []

    def act(key):
        calls.append(key)
        if len(calls) == 1:
            raise TimeoutError("slow")
        return "second"

    runtime = make(lambda ctx, _: ctx.effect("fax", act, {}))
    run = runtime.start("w", None)
    assert runtime.run(run) == "uncertain" and runtime.run(run) == "uncertain"
    assert len(calls) == 1
    runtime.resolve(run, 0, happened=False, by="sam")
    assert runtime.run(run) == "done" and runtime.result(run) == "second"


def test_a_definite_refusal_is_not_retried(make):
    calls = []

    def act(key):
        calls.append(key)
        raise NotDone("card expired")

    runtime = make(lambda ctx, _: ctx.effect("pay", act, {}, idempotent=True))
    run = runtime.start("w", None)
    assert runtime.run(run) == "failed" and len(calls) == 1
    assert "card expired" in runtime.run_info(run)["detail"]


def test_a_caught_failure_replays_the_same_way(make):
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("bad")
        return "fine"

    def workflow(ctx, _):
        try:
            first = ctx.step("try", flaky)
        except StepFailed:
            first = "fallback"
        ctx.effect("pay", lambda key, plan: 1, {"plan": first}, approval=True)
        return first

    runtime = make(workflow)
    run = runtime.start("w", None)
    runtime.run(run)
    runtime.approve(run, 1, by="sam")
    assert runtime.run(run) == "done"
    assert runtime.result(run) == "fallback" and len(attempts) == 1


def test_failed_run_can_be_retried(make):
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError("bad")
        return "fine"

    runtime = make(lambda ctx, _: ctx.step("try", flaky))
    run = runtime.start("w", None)
    assert runtime.run(run) == "failed"
    runtime.retry(run)
    assert runtime.run(run) == "done" and runtime.result(run) == "fine"


def test_workflow_cannot_swallow_a_pause(make):
    def workflow(ctx, _):
        try:
            ctx.effect("pay", lambda key: 1, {}, approval=True)
        except Exception:
            return "skipped approval"

    runtime = make(workflow)
    assert runtime.run(runtime.start("w", None)) == "waiting"


@pytest.mark.parametrize("second", ["renamed", "fewer"])
def test_changed_code_is_detected_instead_of_replayed_wrongly(make, second):
    def old(ctx, _):
        ctx.step("a", lambda: 1)
        ctx.step("b", lambda: 2)
        ctx.effect("pay", lambda key: 1, {}, approval=True)

    def new(ctx, _):
        ctx.step("renamed" if second == "renamed" else "a", lambda: 1)

    run = make(old).start("w", None)
    make(old).run(run)
    runtime = make(new)
    runtime.approve(run, 2, by="sam")
    assert runtime.run(run) == "failed"
    assert "journal mismatch" in runtime.run_info(run)["detail"]


def test_second_worker_waits_for_the_lease_then_fences_off_the_first(make):
    clock = Clock()
    log = []

    def workflow(ctx, _):
        def work():
            if not log:
                log.append("slow worker")
                other = make(workflow, clock=clock)
                assert other.run(run) == "running"  # the lease is still valid
                clock.now += 120
                assert other.run(run) == "done"
            else:
                log.append("takeover")
            return log[-1]

        first = ctx.step("work", work)
        ctx.effect("pay", lambda key: log.append(f"paid by {first}"), {}, idempotent=True)
        return first

    runtime = make(workflow, clock=clock)
    run = runtime.start("w", None)
    assert runtime.run(run) == "done"
    assert runtime.result(run) == "takeover"
    assert log == ["slow worker", "takeover", "paid by takeover"]


class Killed(BaseException):
    pass


@pytest.mark.parametrize("strategy", STRATEGIES[2:], ids=lambda s: s.support)
def test_two_crashes_in_a_row_never_repeat_an_effect(tmp_path, strategy):
    """A third of all pairs of crash points, covering each point in both places.

    An exception stands in for the dead process here, to keep it fast.
    """

    def attempt(folder, crash_at):
        passed = [0]

        def hook(point):
            passed[0] += 1
            if passed[0] == crash_at:
                raise Killed(point)

        try:
            session(folder, strategy, hook, flush=False)
            return False
        except Killed:
            return True

    pairs = first = 0
    while True:
        first += 1
        second = first % 3 - 2
        while True:
            second += 3
            folder = tmp_path / f"{first}-{second}"
            folder.mkdir()
            if not attempt(folder, first):
                assert pairs > 100
                return
            crashed_again = attempt(folder, second)
            assert session(folder, strategy, lambda point: None, flush=False)
            world = World(folder / "world.db", strategy.support, lambda point: None)
            assert (world.count("refund"), world.count("email")) == (1, 1), (first, second)
            world.db.close()
            pairs += 1
            if not crashed_again:
                break


def test_a_real_crash_after_paying_does_not_pay_again():
    for strategy, refunds in ((STRATEGIES[1], 2), (STRATEGIES[2], 1)):
        for point in range(1, 40):
            outcome = crash_once(strategy, point)
            if outcome.crash_point == "after refund":
                assert outcome.refunds == refunds
                break
        else:
            pytest.fail("never reached the refund")


def test_cli_answers_questions(tmp_path, capsys):
    db = tmp_path / "runs.db"
    runtime = Runtime(db, {"w": lambda ctx, _: ctx.effect("pay", lambda key: 1, {}, approval=True)})
    run = runtime.start("w", None, "r1")
    runtime.run(run)
    assert main(["questions", "--db", str(db)]) == 0
    assert "approve?" in capsys.readouterr().out
    assert main(["decide", "r1", "0", "approve", "--by", "sam", "--db", str(db)]) == 0
    assert runtime.run(run) == "done"
    assert main(["decide", "r1", "0", "approve", "--by", "sam", "--db", str(db)]) == 2
    assert main(["runs", "--db", str(Path(tmp_path / "none.db"))]) == 2
