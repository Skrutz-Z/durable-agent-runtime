# Contributing

Bug reports, new crash scenarios are welcome.

## Setup

```bash
pip install -e ".[dev]"
ruff check . && ruff format . && pytest -q
```

## Changing the runtime

Every write must go through `Runtime._write`, which gives the crash test a point before and after it. Run `durable-agent crash-test` after any change to `runtime.py`. It must show zero repeated effects.

## Commit messages

Use the imperative mood and keep the summary short, for example "Fence off workers after a human decision".
