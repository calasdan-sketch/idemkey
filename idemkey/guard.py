"""The ``guard`` wrapper: idempotent execution with safe retry.

Semantics (exactly what the panel approved):

* An explicit key (per-call kwarg, decorator-level, or derived) is required for
  any retry or dedup. A call with **no key executes exactly once, with no
  retry and no store interaction** — fail-loud instead of double-execute.
* Retries happen only on *exceptions* the caller classified as retryable
  (default: :class:`RetryableError` only). An in-wrapper retry calls the
  function again, so ``TimeoutError`` is opt-in: a timeout is often "ran but
  the response was lost", and re-calling would re-execute the write. A returned result is
  never retried: after a result comes back you cannot know whether the write
  landed, so the write is verified (``verify`` hook) and committed instead.
* Same key + different args -> :class:`FingerprintMismatchError` by default.
  This is the "two genuinely different calls sharing a key" bug, and it must
  be loud: silently replaying call A's result for call B is worse than crashing.
* Concurrent same-key races: the loser waits for the winner (bounded) and
  replays the winner's stored result. Stale claims (dead owner) are reclaimed
  via heartbeat TTL.

Honest framing: this is **at-least-once execution with exactly-once effect**
as observed through the store. Nothing can make a network call truly
exactly-once; the store is what turns the second execution into a replay.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import random
import socket
import threading
import time
import warnings
from typing import Optional

from .keys import derive_key, fingerprint
from .store import DedupStore

DEFAULT_STORE_ENV = "IDEMKEY_STORE"
DEFAULT_STORE_PATH = os.path.join(os.path.expanduser("~"), ".idemkey", "store.db")

_default_store = None


def get_default_store(path=None):
    """Process-wide default store (``IDEMKEY_STORE`` env or ``~/.idemkey/store.db``)."""
    global _default_store
    if path is not None:
        return DedupStore(path)
    if _default_store is None:
        _default_store = DedupStore(os.environ.get(DEFAULT_STORE_ENV, DEFAULT_STORE_PATH))
    return _default_store


# -- errors ---------------------------------------------------------------

class IdemKeyError(Exception):
    """Base for all idemkey errors."""


class RetryableError(IdemKeyError):
    """Raise (or subclass) to mark an exception as safe to retry.

    Retried automatically by default. Anything else propagates immediately
    with no retry and no second execution.
    """


class FingerprintMismatchError(IdemKeyError):
    """Same key reused with different call arguments.

    Either two different logical operations are sharing a key (bug), or the
    agent mutated arguments between retries (bug). Fix the key lifecycle;
    do not catch-and-ignore this.
    """


class VerificationError(IdemKeyError):
    """The ``verify`` hook reported the write did not land (or raised).

    Note: the write *may* have landed anyway (verify ran after it). Treat as
    "unknown outcome, investigated", not "definitely failed".
    """


class ResultNotReplayableError(IdemKeyError):
    """The original call completed but its result could not be stored
    (unserializable or over the size cap), so a duplicate cannot be replayed."""


class PreviousAttemptFailedError(IdemKeyError):
    """A concurrent execution of the same key failed; its error is attached."""


class InflightTimeoutError(IdemKeyError, TimeoutError):
    """Gave up waiting for a concurrent same-key execution to settle."""


# -- the wrapper ----------------------------------------------------------

def _canonical_call(fn, args, kwargs, exclude=(), only=None):
    """Normalise (args, kwargs) through the function signature.

    ``f(1)`` and ``f(1, b=2)`` (where ``b`` defaults to 2) are the same logical
    call and must share a fingerprint — otherwise a retry that merely spells
    the arguments differently trips a false FingerprintMismatchError.
    Falls back to the raw args when no signature is available.
    Names in ``exclude`` (e.g. the forwarded ``pass_key``) are left out;
    when ``only`` is given, every other name is left out too.
    """
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
    except (TypeError, ValueError):
        return tuple(args), {k: v for k, v in kwargs.items() if k not in exclude}
    bound.apply_defaults()
    for name in list(bound.arguments):
        if name in exclude or (only is not None and name not in only):
            del bound.arguments[name]
    return bound.args, bound.kwargs


def _backoff_delay(attempt, base, cap):
    # Full jitter: uniform(0, min(cap, base * 2**attempt))
    return random.uniform(0, min(cap, base * (2 ** attempt)))


def _encode_result(result, max_bytes, replay_repr=False):
    """Best-effort JSON encoding. Returns (payload_or_None, replayable_bool).

    A result that needed ``repr()`` for some value would replay as a different
    type (object -> str), so it is not replayable unless ``replay_repr``.
    """
    used_repr = []

    def _default(obj):
        used_repr.append(type(obj))
        return repr(obj)

    try:
        payload = json.dumps(result, default=_default)
    except (TypeError, ValueError):
        return None, False
    if len(payload.encode("utf-8")) > max_bytes:
        return None, False
    return payload, replay_repr or not used_repr


def _exposed_signature(fn, key_arg, pass_key, add_key):
    """``fn``'s signature as the agent should see it: an optional keyword-only
    ``key_arg`` added (when ``add_key``) and the forwarded ``pass_key`` removed.

    MCP / LangChain build the tool schema from ``inspect.signature``; without
    this the agent never sees the key parameter and every call runs keyless.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        if pass_key is not None:
            raise TypeError(f"pass_key={pass_key!r} needs an introspectable signature") from None
        return None
    if pass_key is not None and pass_key not in sig.parameters:
        raise TypeError(
            f"pass_key={pass_key!r} is not a parameter of {getattr(fn, '__name__', fn)!r}"
        )
    params = [p for p in sig.parameters.values() if p.name != pass_key]
    if not add_key:
        return sig.replace(parameters=params)
    if key_arg in (p.name for p in params):
        raise TypeError(
            f"{getattr(fn, '__name__', fn)!r} already has a parameter named "
            f"{key_arg!r}; idemkey consumes that kwarg as the key. Pick another key_arg."
        )
    new = inspect.Parameter(
        key_arg, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Optional[str]
    )
    # Keyword-only params must come before **kwargs.
    pos = len(params)
    if params and params[-1].kind is inspect.Parameter.VAR_KEYWORD:
        pos -= 1
    params.insert(pos, new)
    return sig.replace(parameters=params)


class _Guarded:
    def __init__(self, fn, **opts):
        self._fn = fn
        self._opts = opts
        functools.update_wrapper(self, fn)
        self.__signature__ = _exposed_signature(
            fn, opts["key_arg"], opts["pass_key"],
            add_key=opts["key"] is None and not opts["derive"],
        )
        fa = opts["fingerprint_args"]
        if fa is not None:
            names = set(inspect.signature(fn).parameters) - {opts["pass_key"]}
            unknown = [n for n in fa if n not in names]
            if isinstance(fa, str) or unknown:
                raise TypeError(
                    f"fingerprint_args must be a list of parameter names of "
                    f"{getattr(fn, '__name__', fn)!r}; unknown: {unknown or fa!r}"
                )
            self._opts = {**opts, "fingerprint_args": frozenset(fa)}

    # -- public ---------------------------------------------------------
    @property
    def idemkey_options(self):
        return dict(self._opts)

    def _prepare(self, args, kwargs):
        """Resolve (key, fingerprint, kwargs-for-fn). Shared by sync and async paths."""
        o = self._opts
        key_arg = o["key_arg"]

        # 1. Resolve the key. key_arg is popped BEFORE fingerprinting: the key
        #    identifies the logical operation, it is not part of the call args.
        call_kwargs = dict(kwargs)
        key = call_kwargs.pop(key_arg, None) or o["key"]
        pass_key = o["pass_key"]
        exclude = (pass_key,) if pass_key else ()
        tool = o["tool"] or getattr(self._fn, "__name__", "unknown")
        # Canonicalise BEFORE fingerprinting / deriving (see _canonical_call).
        cargs, ckwargs = _canonical_call(self._fn, args, call_kwargs, exclude)
        if o["fingerprint_args"] is None:
            fp = fingerprint(tool, cargs, ckwargs)
        else:
            fp = fingerprint(tool, *_canonical_call(
                self._fn, args, call_kwargs, exclude, only=o["fingerprint_args"]))
        if key is None and o["derive"]:
            key = derive_key(tool, cargs, ckwargs, scope=o["scope"])
        if pass_key:
            call_kwargs[pass_key] = key  # same key on every attempt
        return key, fp, call_kwargs

    def __call__(self, *args, **kwargs):
        o = self._opts
        key, fp, call_kwargs = self._prepare(args, kwargs)

        # 2. No key -> single attempt, no store, no retry. Fail loud.
        if key is None:
            return self._fn(*args, **call_kwargs)

        store = o["store"] or get_default_store()
        owner = f"{socket.gethostname()}:{os.getpid()}"
        tool = o["tool"] or getattr(self._fn, "__name__", "unknown")
        outcome, row = store.claim(key, tool, fp, o["scope"], owner, o["claim_ttl"])

        if outcome == "duplicate":
            return self._handle_duplicate(store, key, row, fp, owner, o, args, call_kwargs)
        if outcome == "inflight":
            return self._handle_inflight(store, key, fp, owner, o)
        # "claimed": we own it
        return self._execute(store, key, owner, o, args, call_kwargs)

    # -- duplicate / inflight paths --------------------------------------
    def _check_fingerprint(self, key, row, fp, policy):
        if row["fingerprint"] == fp:
            return
        msg = (
            f"idempotency key {key!r} was first used for a different call "
            f"(tool={row['tool']!r}, scope={row['scope']!r}). Refusing to replay "
            f"that result for these arguments."
        )
        if policy == "error":
            raise FingerprintMismatchError(msg)
        if policy == "warn":
            warnings.warn(msg, stacklevel=4)
        elif policy != "replay":
            raise IdemKeyError(f"unknown fingerprint_policy {policy!r}")

    def _replay(self, key, row):
        if not row["replayable"] or row["result_json"] is None:
            raise ResultNotReplayableError(
                f"key {key!r} completed but its result was not storable; "
                f"cannot replay for this duplicate call."
            )
        return json.loads(row["result_json"])

    def _handle_duplicate(self, store, key, row, fp, owner, o, args, kwargs):
        if row["status"] == "completed":
            self._check_fingerprint(key, row, fp, o["fingerprint_policy"])
            return self._replay(key, row)
        # status == "failed": a retry with the same key re-executes. The
        # fingerprint check guards against arg drift on the retry path too:
        # if the agent changed the args, that is not a retry, it is a new
        # operation wearing an old key.
        self._check_fingerprint(key, row, fp, o["fingerprint_policy"])
        if store.reclaim_failed(key, owner):
            return self._execute(store, key, owner, o, args, kwargs)
        # Lost the reclaim race: whoever won will settle the row; wait for them.
        return self._handle_inflight(store, key, fp, owner, o)

    def _handle_inflight(self, store, key, fp, owner, o):
        try:
            row = store.wait_until_settled(key, o["inflight_timeout"])
        except TimeoutError as exc:
            raise InflightTimeoutError(
                f"key {key!r} stayed pending for {o['inflight_timeout']}s; "
                f"the owner may be wedged. Investigate before retrying."
            ) from exc
        except KeyError as exc:
            # The row vanished mid-wait (e.g. purged). Nothing to replay and
            # nothing to wait for: loud, no silent re-execution.
            raise IdemKeyError(
                f"idempotency key {key!r} vanished while waiting for the "
                f"in-flight execution to settle."
            ) from exc
        if row["status"] == "completed":
            self._check_fingerprint(key, row, fp, o["fingerprint_policy"])
            return self._replay(key, row)
        raise PreviousAttemptFailedError(
            f"concurrent execution of key {key!r} failed: {row['error']}"
        )

    # -- owned execution --------------------------------------------------
    def _execute(self, store, key, owner, o, args, kwargs):
        # Heartbeat while we hold the claim so a long-running call is never
        # mistaken for a dead owner and stolen mid-execution (which would
        # double-execute the write). Daemon thread; stops on every exit path.
        stop = threading.Event()
        interval = min(max(o["claim_ttl"], 0.01) / 3.0, 60.0)

        def _beat():
            while not stop.wait(interval):
                try:
                    store.heartbeat(key, owner)
                except Exception:  # noqa: BLE001, S110
                    # Heartbeat failure must never kill the main path; the
                    # execution result (or its error) is the source of truth.
                    pass

        beater = threading.Thread(target=_beat, daemon=True)
        beater.start()
        try:
            return self._run_attempts(store, key, owner, o, args, kwargs)
        finally:
            stop.set()

    def _run_attempts(self, store, key, owner, o, args, kwargs):
        last_exc = None
        for attempt in range(o["max_retries"] + 1):
            try:
                result = self._fn(*args, **kwargs)
            except o["retry_on"] as exc:
                last_exc = exc
                store.heartbeat(key, owner)
                if attempt < o["max_retries"]:
                    o["sleep"](_backoff_delay(attempt, o["backoff_base"], o["backoff_cap"]))
                    continue
                break
            except Exception as exc:  # non-retryable: no second execution, ever
                store.fail(key, f"{type(exc).__name__}: {exc}")
                raise
            # Verify the write landed before reporting success.
            if o["verify"] is not None:
                try:
                    ok = o["verify"](result)
                except Exception as exc:
                    store.fail(key, f"verify raised {type(exc).__name__}: {exc}")
                    raise VerificationError(
                        f"verify hook raised for key {key!r}: {type(exc).__name__}: {exc}"
                    ) from exc
                if not ok:
                    store.fail(key, "verify hook returned False (write not confirmed)")
                    raise VerificationError(
                        f"verify hook reported the write did not land for key {key!r}. "
                        f"The write may still have landed; outcome is unknown."
                    )
            payload, replayable = _encode_result(result, o["result_max_bytes"], o["replay_repr"])
            store.complete(key, payload, replayable)
            return result
        store.fail(key, f"{type(last_exc).__name__}: {last_exc}")
        raise last_exc


class _AsyncGuarded(_Guarded):
    """Same semantics as _Guarded for ``async def`` tools.

    Store calls are short SQLite operations and run inline; the only blocking
    wait (a concurrent same-key call in flight) runs in a worker thread so the
    event loop keeps turning. The heartbeat thread is unchanged.
    """

    async def acall(self, *args, **kwargs):
        o = self._opts
        key, fp, call_kwargs = self._prepare(args, kwargs)
        if key is None:
            return await self._fn(*args, **call_kwargs)

        store = o["store"] or get_default_store()
        owner = f"{socket.gethostname()}:{os.getpid()}"
        tool = o["tool"] or getattr(self._fn, "__name__", "unknown")
        outcome, row = store.claim(key, tool, fp, o["scope"], owner, o["claim_ttl"])
        if outcome == "duplicate":
            if row["status"] == "completed":
                self._check_fingerprint(key, row, fp, o["fingerprint_policy"])
                return self._replay(key, row)
            self._check_fingerprint(key, row, fp, o["fingerprint_policy"])
            if store.reclaim_failed(key, owner):
                return await self._aexecute(store, key, owner, o, args, call_kwargs)
            return await self._ainflight(store, key, fp, owner, o)
        if outcome == "inflight":
            return await self._ainflight(store, key, fp, owner, o)
        return await self._aexecute(store, key, owner, o, args, call_kwargs)

    async def _ainflight(self, store, key, fp, owner, o):
        import asyncio

        # _handle_inflight blocks (polls the store); run it off the loop.
        return await asyncio.to_thread(self._handle_inflight, store, key, fp, owner, o)

    async def _aexecute(self, store, key, owner, o, args, kwargs):
        stop = threading.Event()
        interval = min(max(o["claim_ttl"], 0.01) / 3.0, 60.0)

        def _beat():
            while not stop.wait(interval):
                try:
                    store.heartbeat(key, owner)
                except Exception:  # noqa: BLE001, S110
                    pass

        threading.Thread(target=_beat, daemon=True).start()
        try:
            return await self._arun_attempts(store, key, owner, o, args, kwargs)
        finally:
            stop.set()

    async def _arun_attempts(self, store, key, owner, o, args, kwargs):
        import asyncio

        last_exc = None
        for attempt in range(o["max_retries"] + 1):
            try:
                result = await self._fn(*args, **kwargs)
            except o["retry_on"] as exc:
                last_exc = exc
                store.heartbeat(key, owner)
                if attempt < o["max_retries"]:
                    delay = _backoff_delay(attempt, o["backoff_base"], o["backoff_cap"])
                    if o["sleep"] is time.sleep:
                        await asyncio.sleep(delay)
                    else:
                        r = o["sleep"](delay)
                        if inspect.isawaitable(r):
                            await r
                    continue
                break
            except Exception as exc:  # non-retryable: no second execution, ever
                store.fail(key, f"{type(exc).__name__}: {exc}")
                raise
            if o["verify"] is not None:
                try:
                    ok = o["verify"](result)
                    if inspect.isawaitable(ok):
                        ok = await ok
                except Exception as exc:
                    store.fail(key, f"verify raised {type(exc).__name__}: {exc}")
                    raise VerificationError(
                        f"verify hook raised for key {key!r}: {type(exc).__name__}: {exc}"
                    ) from exc
                if not ok:
                    store.fail(key, "verify hook returned False (write not confirmed)")
                    raise VerificationError(
                        f"verify hook reported the write did not land for key {key!r}. "
                        f"The write may still have landed; outcome is unknown."
                    )
            payload, replayable = _encode_result(result, o["result_max_bytes"], o["replay_repr"])
            store.complete(key, payload, replayable)
            return result
        store.fail(key, f"{type(last_exc).__name__}: {last_exc}")
        raise last_exc


_DEFAULTS = {
    "key": None,
    "key_arg": "idemkey",
    "tool": None,
    "derive": False,
    "scope": "default",
    "store": None,
    "max_retries": 3,
    "backoff_base": 0.5,
    "backoff_cap": 30.0,
    "retry_on": (RetryableError,),
    "pass_key": None,
    "fingerprint_args": None,
    "replay_repr": False,
    "verify": None,
    "fingerprint_policy": "error",  # error | warn | replay
    "claim_ttl": 300.0,
    "inflight_timeout": 60.0,
    "result_max_bytes": 1_000_000,
    "sleep": time.sleep,
}


def guard(_fn=None, **opts):
    """Wrap ``fn`` with idempotency-key dedup + safe retry.

    Usable as ``guard(fn, ...)``, ``@guard(...)``, or bare ``@guard``.

    Key options: ``key`` (fixed key for every call — rarely what you want),
    ``key_arg`` (kwarg name the agent passes the key through, default
    ``"idemkey"``), ``derive=True`` (deterministic key from scope+tool+args;
    opt-in, only for by-construction-idempotent operations).

    Retry options: ``max_retries`` (default 3), ``backoff_base``/``backoff_cap``
    seconds with full jitter, ``retry_on`` (exception tuple; default
    ``(RetryableError,)``), ``sleep`` (injectable for tests), ``pass_key`` (name of a
    parameter of ``fn`` that receives the resolved key on every attempt, e.g.
    to send it as a downstream ``Idempotency-Key`` header; excluded from the
    fingerprint and hidden from the exposed signature).

    ``fingerprint_args`` (list of parameter names): fingerprint only these,
    for args an LLM may rephrase on retry. The other args are trusted to be
    semantically equal on retry. Default: all args. ``replay_repr=True``
    replays results that needed ``repr()`` to store as their repr string
    (default: such results are not replayable).

    Correctness options: ``verify`` (callable ``(result) -> bool`` confirming
    the write landed), ``fingerprint_policy`` (``"error"`` default), ``store``
    (a :class:`DedupStore`; defaults to ``~/.idemkey/store.db``),
    ``claim_ttl``, ``inflight_timeout``, ``result_max_bytes``.
    """
    unknown = set(opts) - set(_DEFAULTS)
    if unknown:
        raise TypeError(f"guard() got unknown option(s): {sorted(unknown)}")
    merged = {**_DEFAULTS, **opts}
    # Normalise retry_on to a tuple of exception classes.
    ro = merged["retry_on"]
    if isinstance(ro, type) and issubclass(ro, BaseException):
        ro = (ro,)
    merged["retry_on"] = tuple(ro)
    for e in merged["retry_on"]:
        if not (isinstance(e, type) and issubclass(e, BaseException)):
            raise TypeError(
                f"guard() retry_on must be exception classes, got {e!r} — "
                "a non-exception here would explode at except-time instead of "
                "failing fast at wrap-time"
            )

    def wrap(fn):
        if inspect.isasyncgenfunction(fn):
            raise TypeError(
                "guard() cannot wrap an async generator function: it yields many "
                "values, not one result to store and replay."
            )
        if inspect.iscoroutinefunction(fn):
            g = _AsyncGuarded(fn, **merged)

            # A real `async def` so frameworks that check iscoroutinefunction
            # (FastMCP, LangChain, FastAPI) treat the wrapper as async.
            @functools.wraps(fn)
            async def awrapper(*args, **kwargs):
                return await g.acall(*args, **kwargs)

            awrapper.__signature__ = g.__signature__
            awrapper.idemkey_options = g.idemkey_options
            return awrapper
        return _Guarded(fn, **merged)

    if _fn is not None:
        return wrap(_fn)
    return wrap


__all__ = ["guard"]
