# Crash test

A refund agent is killed at one point, restarted, and left to finish. This is repeated
for every point before and after a write or an outside call. Correct is one refund and
one email.

| Strategy | Crash points | Double refund | Double email | Approval asked again | Settled by a person |
|---|---|---|---|---|---|
| Restart from the top | 13 | 7 | 3 | 10 | 0 |
| Checkpoint after each step | 13 | 2 | 2 | 1 | 0 |
| durable-agent, API accepts keys | 33 | 0 | 0 | 1 | 0 |
| durable-agent, API can be queried | 33 | 0 | 0 | 1 | 0 |
| durable-agent, API offers neither | 33 | 0 | 0 | 1 | 8 |

Crash points that led to a second refund:

- Restart from the top: after refund, before checkpoint refund, after checkpoint refund, before email, after email, before checkpoint email, after checkpoint email
- Checkpoint after each step: after refund, before checkpoint refund
