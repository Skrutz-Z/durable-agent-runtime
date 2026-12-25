"""A refund agent you can stop with Ctrl+C at any time and start again.

    python examples/refund_agent.py              # stops and waits for approval
    durable-agent questions
    durable-agent decide order-1 1 approve --by you
    python examples/refund_agent.py              # continues where it stopped

Needs Ollama with phi4-mini for the decision. Without it, a fixed rule is used.
"""

import json
import urllib.request

from durable_agent.runtime import Runtime

COMPLAINT = "I was charged 80 euros twice for order-1."


def decide() -> int:
    schema = {
        "type": "object",
        "properties": {"refund_euros": {"type": "integer"}},
        "required": ["refund_euros"],
    }
    prompt = f"How much should we refund? One charge was correct. Complaint: {COMPLAINT}"
    body = {
        "model": "phi4-mini",
        "stream": False,
        "format": schema,
        "messages": [{"role": "user", "content": prompt}],
    }
    request = urllib.request.Request("http://localhost:11434/api/chat", json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(json.load(response)["message"]["content"])["refund_euros"]
    except OSError:
        return 80


def pay(key: str, amount: int) -> str:
    # A real provider takes the key as its idempotency key.
    print(f"  refunding {amount} euros, key {key[:8]}")
    return f"refund-{key[:8]}"


def workflow(ctx, order: str) -> str:
    amount = ctx.step("decide amount", decide)
    return ctx.effect("refund", pay, {"amount": amount}, idempotent=True, approval=True)


if __name__ == "__main__":
    runtime = Runtime("runs.db", {"refund": workflow}, lease_seconds=5)
    runtime.start("refund", "order-1", run_id="order-1")
    status = runtime.run("order-1")
    print("status:", status, runtime.run_info("order-1")["detail"])
