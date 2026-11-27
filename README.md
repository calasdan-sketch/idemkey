<!-- Image URLs are absolute on purpose: GitHub resolves relative paths, PyPI does not. -->
![idemkey: Idempotency keys for AI agent tool calls.](https://raw.githubusercontent.com/calasdan-sketch/idemkey/master/docs/brand/idemkey-banner.png)

**Wrap an agent's tool once, and a retry with the same key replays the stored result instead of running the write twice.**

```bash
pip install idemkey && idemkey demo
```

Needs Python 3.9 or newer. No other dependencies. `idemkey demo` uses a temp store, never yours.

```text
idemkey demo: an agent retries a payment after a timeout (temp store, not yours).
  call 1 (key order-7f3a): {'charged': 50, 'to': 'alice'}
  call 2 (same key, a retry): {'charged': 50, 'to': 'alice'}
  charge_card ran 1 time for 2 calls: no double charge.
  call 3 (same key, different args): refused with FingerprintMismatchError
ok: a retry with the same key replayed the stored result.
Next: wrap your own tool with guard(fn), pass idemkey=... on each logical operation.
```

*Real output of `idemkey demo` (also in [docs/brand/demo-transcript.txt](https://github.com/calasdan-sketch/idemkey/blob/master/docs/brand/demo-transcript.txt)).*

- **Dedups retries.** The agent passes a stable key per logical operation; the same key returns the stored result, so the tool body runs once.
- **Retries safely.** Only exceptions you mark as retryable are retried, with backoff. A returned result is never retried.
- **Verifies partial success.** An optional `verify` check runs after the write and before success is reported. Zero dependencies, one SQLite file, async and MCP tools supported.

[![PyPI](https://img.shields.io/pypi/v/idemkey)](https://pypi.org/project/idemkey/)
![License](https://img.shields.io/badge/license-MIT-blue)
![Python](https://img.shields.io/pypi/pyversions/idemkey)

---

## Quickstart

**The problem:** many agent failures are idempotency problems: an
order-capture agent retried with a fresh UUID each attempt (duplicate
orders), a webhook retried (inventory decremented twice), a triage agent
filed duplicate tickets. An agent can't tell "the call never
ran" from "the call ran but the response was lost," so it re-executes a
non-idempotent write.

**The fix:** wrap the tool. The agent passes a stable key per logical
operation; retries reuse the key; the wrapper deduplicates and replays the
stored result instead of re-executing.

```python
from idemkey import guard, new_key

def capture_order(order_id: str) -> dict: ...   # your real tool

capture = guard(capture_order, verify=order_exists_in_db)

key = new_key()                      # or "order-7f3a" — the agent owns the key
capture("ord-123", idemkey=key)       # executes
capture("ord-123", idemkey=key)       # caller's retry after a timeout -> replays stored result
```


## Limits up front

- Execution is at-least-once; the *effect* is exactly-once only when the store commit lands. Design tools so re-running after a failed key is safe.
- The store is one local SQLite file: no cross-host dedup, and it holds results in plaintext. Treat it as sensitive.
- No key means no dedup and no retry, by design.

The full list is under [Limitations (honest)](#limitations-honest).

## Install

```bash
pip install idemkey
```

No dependencies. Python 3.9+.

## Usage

### The one rule

> **No key → no retry, no dedup.** A wrapped call without a key executes
> exactly once and is never retried. Retries and dedup happen only when a key
> is present. This is deliberate: silently retrying a keyless write is how
> duplicate orders happen.

Three ways to supply the key:

```python
# 1. Per-call kwarg (recommended — the agent owns the key lifecycle)
capture(order, idemkey="order-7f3a")

# 2. Fixed key at wrap time (rare; every call shares it)
guard(fn, key="singleton-op")

# 3. Derived key, opt-in (only for by-construction-idempotent operations
#    like ensure_webhook_registered — NEVER for transfer()-style calls an
#    agent may legitimately invoke twice with identical args)
guard(fn, derive=True, scope="webhooks")
```

The kwarg name defaults to `idemkey` and is popped before your function is
called (configurable via `key_arg=`).

### Safe retry

Only *exceptions* you classify as retryable are retried — default
`(RetryableError,)`, exponential backoff with full jitter, 3 retries.

**The wrapper's own retries call your function again.** Dedup protects
*caller* retries (a second call with the same key replays); it cannot protect
an in-wrapper retry, because the key is still in flight. So only classify an
exception as retryable if re-running cannot double the effect, or forward the
key to a downstream API that dedups on it. That is why `TimeoutError` is not
retried by default: a timeout is often "ran, but the response was lost".

`pass_key` forwards the resolved key into your function on every attempt, so
the downstream service (e.g. a Stripe-style `Idempotency-Key` header) dedups
the in-wrapper retries too. The named parameter is left out of the
fingerprint and hidden from the signature the agent sees:

```python
@guard(pass_key="idempotency_key", retry_on=(TimeoutError, RetryableError))
def charge(amount, idempotency_key=None):
    return stripe_charge(amount, headers={"Idempotency-Key": idempotency_key})
```

A returned result is **never** retried: after a result comes back
you can't know whether the write landed, so it's verified and committed
instead. Non-retryable exceptions propagate immediately with no second
execution, and the key is marked `failed` so a later retry with the same key
re-executes cleanly.

```python
from idemkey import RetryableError

@guard(max_retries=5, retry_on=(RetryableError,))
def flaky_tool(...): ...
```

### Partial-success verification

The `verify` hook runs after the write and before success is reported —
this catches "response lost but write landed":

```python
capture = guard(raw_capture, verify=lambda result: order_exists(result["id"]))
# verify returns False (or raises) -> VerificationError, key marked failed.
# NOTE: the write may still have landed; outcome is "unknown", not "failed".
```

### Same key, different args → loud error

The key locks to a fingerprint of (tool, args) on first use. Reusing a key
with different arguments raises `FingerprintMismatchError` — that's two
different operations sharing a key, or arg drift between retries, and
silently replaying call A's result for call B is worse than crashing.
Override with `fingerprint_policy="warn"` or `"replay"` if you mean it.

An LLM retrying a tool often rephrases free-text args (the email body comes
back worded differently). `fingerprint_args` limits the fingerprint to the
args that identify the operation; the rest are **trusted** to mean the same
thing on retry, and the first call's result is replayed:

```python
send = guard(send_email, fingerprint_args=["to", "template_id"])
```

### MCP adapter

MCP tools are plain functions, so `guard` already covers them — `mcp_tool`
just attaches the tool metadata in one step. The wrapper's signature gains an
optional keyword-only `idemkey` parameter (named by `key_arg`), so the tool
schema the agent sees includes it and the agent can pass a key. Verified with
`mcp==2.3.0` (`MCPServer`); on mcp 1.x use `from mcp.server.fastmcp import
FastMCP` instead.

```python
from mcp.server.mcpserver import MCPServer
from idemkey import mcp_tool

mcp = MCPServer("orders")

@mcp.tool()
@mcp_tool(verify=order_exists)
def capture_order(order_id: str) -> dict: ...

# LangChain / CrewAI: guard() returns a plain callable, so
# langchain_core.tools.tool(guard(fn, ...)) composes directly.
```

### CLI

```bash
idemkey log --status failed --limit 20   # recent entries
idemkey show order-7f3a                  # full row incl. replayed result
idemkey stats                            # counts by status
idemkey purge --older-than 24            # delete entries older than 24h (default TTL)
```

Store location: `--store PATH`, or `IDEMKEY_STORE` env, or
`~/.idemkey/store.db`. (`python -m idemkey` works too.)

### API reference

| Name | Kind |
|---|---|
| `guard(fn, **opts)` | decorator / wrapper factory (also `@guard`, `@guard(...)`) |
| `mcp_tool(fn, *, name, description, **guard_opts)` | MCP-tool wrapper |
| `new_key(prefix="idem_")` | random key |
| `derive_key(tool, args, kwargs, scope)` | deterministic key (opt-in) |
| `DedupStore(path)` | SQLite store (WAL, thread-safe) |
| Errors | `IdemKeyError`, `RetryableError`, `FingerprintMismatchError`, `VerificationError`, `ResultNotReplayableError`, `PreviousAttemptFailedError`, `InflightTimeoutError`, `StoreCorruptedError` |

Key `guard()` options: `key`, `key_arg="idemkey"`, `tool`, `derive=False`,
`scope="default"`, `store`, `max_retries=3`, `backoff_base=0.5`,
`backoff_cap=30.0`, `retry_on=(RetryableError,)`, `pass_key=None`, `fingerprint_args=None`, `replay_repr=False`,
`verify=None`, `fingerprint_policy="error"`, `claim_ttl=300.0`,
`inflight_timeout=60.0`, `result_max_bytes=1_000_000`.

## Limitations (honest)

- **At-least-once execution, exactly-once *effect*.** Nothing makes a network
  call truly exactly-once. The store turns the second execution into a replay;
  if the process dies between your write and the store commit, the next retry
  re-executes. Design your tools so re-execution after a *failed* key is safe.
- **Wall-clock TTL.** Stale-claim reclamation uses wall-clock heartbeats. An
  NTP jump forward can prematurely stale a live claim. Set `claim_ttl` above
  your max expected execution time; the wrapper heartbeats during execution to
  cover the normal case.
- **Single-file SQLite.** No cross-host dedup without a shared filesystem, and
  SQLite WAL on NFS is unsupported — keep the store on local disk.
- **`verify` can't un-land a write.** A false/lying verify hook reports
  success for a write that never landed. Make verify a real read-back check,
  keep it fast and bounded.
- **Replay returns the original result**, even if the world changed since
  (Stripe parity). Results go through a JSON round-trip: tuples come back as
  lists. A result containing a non-JSON object (dataclass, datetime, ...) is
  not replayable by default (`ResultNotReplayableError` on dup), because it
  would come back as a `repr()` string; `replay_repr=True` opts into that.
  Payloads over `result_max_bytes` aren't replayable either.
- **Derived keys dedup across processes** sharing a store when (scope, tool,
  args) collide — by design; scope accordingly, and never derive keys for
  intentionally-repeatable operations.
- **Keys are bearer tokens for replay.** Anyone who can guess a key gets the
  stored result. The store file holds results in plaintext — idemkey creates
  the file `0600` (and directories it creates `0700`) automatically on
  POSIX, but an operator can still loosen that afterwards, so treat the store
  as sensitive. On Windows those mode bits don't apply; the file inherits the
  ACL of its folder (by default `~/.idemkey` under your user profile).
- **Fork-safe (POSIX).** A `DedupStore` opened before `os.fork()` reconnects
  transparently in the child — SQLite connections are never shared across a
  fork. Threads share the one connection behind a lock, as before.
- **Async tools:** `guard` wraps `async def` tools too (returns an `async def`
  wrapper; concurrent same-key calls in one event loop run the tool once). The
  verify hook may be sync or async. Async generators are refused at wrap time.
  The in-flight wait uses a worker thread, so it does not block the loop.
- **Fingerprinting is of serialized arguments.** Objects with identical
  `repr()` share a fingerprint; keyword spelling is canonicalised via the
  function signature, but exotic callables without introspectable signatures
  fall back to raw args.
