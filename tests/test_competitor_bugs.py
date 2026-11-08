"""Regression tests for bug classes reported against other idempotency libraries
(Powertools for AWS Lambda issues #8700, #8725, #8721)."""

import os
import subprocess
import sys

import pytest

from idemkey import DedupStore, ResultNotReplayableError, guard


@pytest.fixture()
def store(tmp_path):
    s = DedupStore(str(tmp_path / "t.db"))
    yield s
    s.close()


@pytest.mark.parametrize("value", [0, False, "", [], {}, None, 0.0])
def test_falsy_result_replays_identical_value(store, value):
    # Powertools #8700: falsy results replayed as None.
    calls = []

    def f():
        calls.append(1)
        return value

    g = guard(f, store=store)
    g(idemkey="k")
    replayed = g(idemkey="k")
    assert replayed == value and type(replayed) is type(value)
    assert calls == [1]


_FP_SCRIPT = (
    "from idemkey import fingerprint;"
    "print(fingerprint('t', ({'b', 'a', 'c'}, b'\\x00\\xff'), {'s': frozenset({3, 1, 2})}))"
)


def test_set_and_bytes_args_fingerprint_deterministically_across_runs():
    # Powertools #8725: set/bytes payloads could not be hashed.
    out = set()
    for seed in ("1", "2", "3"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        out.add(subprocess.check_output([sys.executable, "-c", _FP_SCRIPT], env=env).strip())
    assert len(out) == 1


def test_set_and_bytes_args_dedup(store):
    calls = []

    def f(tags, blob):
        calls.append(1)
        return "ok"

    g = guard(f, store=store)
    g({"a", "b"}, b"\x01", idemkey="k")
    assert g({"b", "a"}, b"\x01", idemkey="k") == "ok"
    assert calls == [1]


def test_unserializable_result_completes_not_stuck_pending(store):
    # Powertools #8721: non-JSON result left the key stuck INPROGRESS.
    calls = []

    def f():
        calls.append(1)
        loop = []
        loop.append(loop)  # circular: json.dumps raises ValueError
        return loop

    g = guard(f, store=store)
    g(idemkey="k")
    row = store.get("k")
    assert row["status"] == "completed" and row["replayable"] == 0
    with pytest.raises(ResultNotReplayableError):
        g(idemkey="k")
    assert calls == [1]
