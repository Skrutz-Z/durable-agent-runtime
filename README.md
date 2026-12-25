# durable-agent-runtime

[![CI](https://github.com/Skrutz-Z/durable-agent-runtime/actions/workflows/ci.yml/badge.svg)](https://github.com/Skrutz-Z/durable-agent-runtime/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

Run AI agents that survive a crash without paying twice, emailing twice or losing an approval.

Saving progress after each step is the usual answer to crashes. It leaves a gap: the process can die *after* the refund went out and *before* that was written down. On restart, the agent refunds again. This small runtime closes the gap for each action, and stops to ask a person when it cannot be closed.

```python
def refund_agent(ctx, order):
    # A step is safe to repeat. An effect is not.
    amount = ctx.step("decide amount", lambda: ask_model(order))
    return ctx.effect("refund", pay, {"amount": amount}, idempotent=True, approval=True)
```

```text
$ python examples/refund_agent.py
status: waiting refund needs approval
$ durable-agent questions
order-1 1  approve?  refund {"amount": 80}
$ durable-agent decide order-1 1 approve --by you
$ python examples/refund_agent.py
  refunding 80 euros, key 8634de59
status: done
```

It is one Python file on top of SQLite, with no dependencies and no server to run.

## Results

The crash test kills a real process at one point, restarts it, lets it finish, and counts what reached the outside world. It repeats this for every point before and after a write or an outside call.

| Strategy | Crash points | Double refund | Double email | Settled by a person |
|---|---|---|---|---|
| Restart from the top | 13 | 7 | 3 | 0 |
| Checkpoint after each step | 13 | 2 | 2 | 0 |
| **durable-agent**, API accepts keys | 33 | **0** | **0** | 0 |
| **durable-agent**, API can be queried | 33 | **0** | **0** | 0 |
| **durable-agent**, API offers neither | 33 | **0** | **0** | 8 |

- **Checkpoints alone still refund twice** when the crash lands between the payment and the checkpoint.
- **If the other system offers no help, nobody can know what happened.** In 8 of 33 cases the runtime asks a person instead of guessing.

A second test crashes the agent twice in a row, for a third of all pairs of crash points. No effect was repeated there either.

**Read the numbers with care.** The payment provider is simulated, and the two simpler strategies are my own minimal versions, not specific products. Mature systems such as Temporal solve the same problem at a larger scale. This project is meant to be small enough to read in one sitting.

## Quick start

```bash
git clone https://github.com/Skrutz-Z/durable-agent-runtime.git
cd durable-agent-runtime
pip install -e ".[dev]"

durable-agent crash-test             # about a minute
python examples/refund_agent.py      # uses a local model through Ollama if there is one
```

## Three ways to close the gap

| You pass | When it fits | After a crash in the middle |
|---|---|---|
| `idempotent=True` | The API accepts an idempotency key | Call again with the same key |
| `check=fn` | The API can look up an earlier call | Ask first, repeat only if it never happened |
| neither | Fax machines, some legacy systems | Stop and ask a person |

Timeouts are treated the same way as crashes, since a timeout does not say whether the action went through. Raise `NotDone` when you know that it did not.

## What else it does

- **Approvals cover exact arguments.** A person approves "refund 80 euros", not "refund". The arguments cannot change afterwards.
- **Model answers are kept.** A model may answer differently the second time, so the first recorded answer is replayed.
- **One worker at a time.** Workers hold a lease. One that was away too long can no longer write to the journal.
- **Changed code is noticed.** If the workflow no longer matches its journal, the run stops instead of replaying the wrong thing.

## Limitations

- **`check` depends on an up-to-date answer.** If the other system shows a new payment only after a few seconds, a check right after a crash can miss it.
- **Make the lease longer than your slowest call.** With `check`, a frozen worker that wakes up late could still complete its call after another worker took over.
- **Workflows must be deterministic** outside of `ctx`. Reading the clock or a random number directly will cause a mismatch on replay.
- **One machine.** SQLite coordinates workers on the same computer, not across several.
- **No async support yet.**

The design is described in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## License

[MIT](LICENSE)
