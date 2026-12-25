# Architecture

```text
workflow(ctx) --> ctx.step / ctx.effect --> journal entry exists? --> yes: return the saved result
                                                                 --> no:  act, then save
```

Two tables hold everything. `runs` has one row per run, with its status and lease. `journal` has one row per action, numbered in the order the workflow performs them. After a restart the workflow function runs again from the first line, and finished actions return their saved result at once.

## The life of an effect

```text
waiting --approve--> ready --> started --> done
   |                              |
 reject                           +--> failed      the action certainly did not happen
   v                              +--> uncertain   nobody knows, so a person decides
rejected
```

`started` is saved *before* the outside call. Finding an entry in that state after a restart means the previous process died somewhere around the call. What happens next depends on what the other system offers: repeat with the same key, look it up, or ask a person.

The key is derived from the run id and the action number, so it is the same after every restart. A key created at random during the call, or by the model, would look like a new payment.

## Pausing cannot be swallowed

Workflows often contain `except Exception`. If a pause were an ordinary exception, such a block would catch "waiting for approval" and carry on. The internal signal derives from `BaseException` for this reason. Failures and rejections are ordinary exceptions, because a workflow may well want to handle them.

## Failures are recorded too

If a step fails and the workflow catches the error and takes another path, a replay has to take that path again. So failures are written to the journal and raised again on replay. `durable-agent retry` removes the last one to give a failed run another chance.

## Leases and fencing

A worker claims a run for a limited time and renews the claim with every write. Each claim raises the run's `epoch`, and every write first checks that the epoch is unchanged, in the same transaction. A worker that was frozen and wakes up after a takeover gets `LeaseLost` and stops.

A human decision raises the epoch as well. The worker that asked the question might still be saving its "waiting" status, which would otherwise overwrite the decision.

Fencing protects the journal. It cannot stop a call that is already on its way to another system. An idempotency key covers that case, and a lookup does not, which is why the lease should be longer than the slowest call.

## How the crash test works

`Runtime` calls a hook before and after every write, and the simulated world does the same around every outside action. A child process counts these points and ends itself with `os._exit` at the chosen one, so no cleanup code runs. A second process then finishes the run. The loop moves to the next point until a run finishes before reaching it, so new code paths are covered automatically.

The simulated model gives a different amount each time it is asked. A strategy that asks twice therefore shows up as two different refunds, as it would with a real model.
