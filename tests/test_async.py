"""async tools: same semantics as sync guard, without blocking the event loop."""

import asyncio
import inspect

import pytest

from idemkey import (
    DedupStore,
    FingerprintMismatchError,
    PreviousAttemptFailedError,
    RetryableError,
    VerificationError,
    guard,
)


@pytest.fixture
def store(tmp_path):
    s = DedupStore(str(tmp_path / "s.db"))
    yield s
    s.close()


def run(coro):
    return asyncio.run(coro)


def test_wrapper_is_a_coroutine_function_with_key_in_signature(store):
    @guard(store=store)
    async def capture(order_id: str) -> dict:
        return {"id": order_id}

    assert inspect.iscoroutinefunction(capture)
    assert "idemkey" in inspect.signature(capture).parameters
    assert capture.__name__ == "capture"


def test_executes_once_then_replays(store):
    calls = []

    async def capture(order_id):
        calls.append(order_id)
        return {"id": order_id}

    g = guard(capture, store=store)

    async def go():
        a = await g("o1", idemkey="k1")
        b = await g("o1", idemkey="k1")
        return a, b

    assert run(go()) == ({"id": "o1"}, {"id": "o1"})
    assert calls == ["o1"]


def test_no_key_runs_every_time_without_store(store):
    calls = []

    async def f():
        calls.append(1)
        return 1

    g = guard(f, store=store)
    run(g())
    run(g())
    assert len(calls) == 2 and store.list() == []


def test_concurrent_same_key_executes_once(store):
    calls = []

    async def slow(x):
        calls.append(x)
        await asyncio.sleep(0.2)
        return x * 2

    g = guard(slow, store=store)

    async def go():
        return await asyncio.gather(*[g(21, idemkey="same") for _ in range(4)])

    assert run(go()) == [42, 42, 42, 42]
    assert calls == [21]


def test_event_loop_not_blocked_while_waiting_on_inflight(store):
    ticks = []

    async def slow():
        await asyncio.sleep(0.3)
        return "done"

    g = guard(slow, store=store)

    async def ticker():
        for _ in range(5):
            ticks.append(1)
            await asyncio.sleep(0.04)

    async def go():
        await asyncio.gather(g(idemkey="k"), g(idemkey="k"), ticker())

    run(go())
    assert len(ticks) == 5


def test_retry_only_on_retryable_with_async_sleep(store):
    attempts = []

    async def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise RetryableError("try again")
        return "ok"

    g = guard(flaky, store=store, backoff_base=0.001, backoff_cap=0.002)
    assert run(g(idemkey="k")) == "ok"
    assert len(attempts) == 3


def test_non_retryable_failure_marks_failed_and_retry_reexecutes(store):
    n = []

    async def f():
        n.append(1)
        if len(n) == 1:
            raise ValueError("boom")
        return "second"

    g = guard(f, store=store)
    with pytest.raises(ValueError):
        run(g(idemkey="k"))
    assert run(g(idemkey="k")) == "second"
    assert len(n) == 2


def test_verify_sync_and_async(store):
    async def f():
        return 1

    async def averify(r):
        return False

    with pytest.raises(VerificationError):
        run(guard(f, store=store, verify=lambda r: False)(idemkey="a"))
    with pytest.raises(VerificationError):
        run(guard(f, store=store, verify=averify)(idemkey="b"))

    async def good(r):
        return True

    assert run(guard(f, store=store, verify=good)(idemkey="c")) == 1


def test_fingerprint_mismatch_is_loud(store):
    async def f(x):
        return x

    g = guard(f, store=store)
    run(g(1, idemkey="k"))
    with pytest.raises(FingerprintMismatchError):
        run(g(2, idemkey="k"))


def test_concurrent_duplicate_of_failed_run_raises(store):
    async def f():
        await asyncio.sleep(0.1)
        raise ValueError("nope")

    g = guard(f, store=store)

    async def go():
        return await asyncio.gather(g(idemkey="k"), g(idemkey="k"), return_exceptions=True)

    res = run(go())
    kinds = {type(r) for r in res}
    assert ValueError in kinds and PreviousAttemptFailedError in kinds


def test_pass_key_forwarded(store):
    seen = []

    async def charge(amount, idempotency_key=None):
        seen.append(idempotency_key)
        return amount

    g = guard(charge, store=store, pass_key="idempotency_key")
    run(g(5, idemkey="K"))
    assert seen == ["K"]
