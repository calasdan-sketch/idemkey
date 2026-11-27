# Changelog

## 0.2.2 - 2026-11-27

- `idemkey demo` crashed on Python 3.9 (it used a 3.10-only tempfile argument); now works on 3.9, the floor the package claims. Lint config added.

## 0.2.1 - 2026-11-27

- New: `idemkey --version`.

## 0.2.0 - 2026-11-27

- Feature: `guard` now wraps `async def` tools (same dedup, retry, verify and
  fingerprint semantics; concurrent same-key calls run the tool once).
  Async generator tools are still refused.
- `idemkey demo` shows dedup in one command using a temp store.
- The "no store" CLI message now says how to create one.

- Fix: the wrapper's signature now includes the optional keyword-only key
  parameter (`idemkey`, or your `key_arg`), so MCP and LangChain tool schemas
  expose it and the agent can pass a key. Before, the schema hid it and every
  MCP call ran keyless (no dedup). A function that already has a parameter with
  that name is refused at wrap time.
- Fix: `async def` tools were stored as an un-awaited coroutine; they are now
  awaited properly (see above).
- **BREAKING:** the default `retry_on` is now `(RetryableError,)`.
  `TimeoutError` is no longer retried inside the wrapper by default, because an
  in-wrapper retry calls your function again, and a timeout is often "ran, but
  the response was lost". Pass `retry_on=(TimeoutError, RetryableError)` to
  restore the old behaviour.
- `pass_key=` forwards the resolved key into the wrapped function on every
  attempt (for downstream `Idempotency-Key` headers). It is excluded from the
  fingerprint and hidden from the exposed signature.
- `fingerprint_args=[...]` limits the fingerprint to the named args, for args
  an LLM may rephrase on retry. Default (all args) is unchanged.
- **BREAKING:** a result that needed `repr()` to store (dataclass, datetime,
  any non-JSON object) is no longer replayed as a string by default; a
  duplicate raises `ResultNotReplayableError`. `replay_repr=True` restores the
  old behaviour.
