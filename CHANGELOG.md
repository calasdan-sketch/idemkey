# Changelog

## 0.1.2 (unreleased)

- Fix: the wrapper's signature now includes the optional keyword-only key
  parameter (`idemkey`, or your `key_arg`), so MCP and LangChain tool schemas
  expose it and the agent can pass a key. Before, the schema hid it and every
  MCP call ran keyless (no dedup). A function that already has a parameter with
  that name is refused at wrap time.
- Fix: `async def` tools are refused at wrap time with `TypeError`. Before,
  the un-awaited coroutine was stored as a completed result.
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
