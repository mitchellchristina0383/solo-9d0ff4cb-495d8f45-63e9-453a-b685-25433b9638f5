"""Deterministic interleaving and randomised invariant tests."""

from __future__ import annotations

import random

import pytest

from build_pool.safety import Build, Capacity, find_completion_order
from build_pool.store import PoolError, Store


def check_invariants(store: Store) -> None:
    state = store.snapshot()
    used_slots = sum(b["alloc_slots"] for b in state["builds"] if b["status"] == "running")
    used_l = sum(b["alloc_licenses"] for b in state["builds"] if b["status"] == "running")
    assert state["used"] == {"slots": used_slots, "licenses": used_l}
    assert used_slots <= state["capacity"]["slots"]
    assert used_l <= state["capacity"]["licenses"]
    assert state["safe"] is True
    # The reported order must actually be walkable.
    free_s = state["capacity"]["slots"] - used_slots
    free_l = state["capacity"]["licenses"] - used_l
    for step in state["order"]:
        assert step["need_slots"] <= free_s and step["need_licenses"] <= free_l
        free_s += step["frees_slots"]
        free_l += step["frees_licenses"]
    for b in state["builds"]:
        if b["status"] == "running":
            assert 0 <= b["alloc_slots"] <= b["peak_slots"]
            assert 0 <= b["alloc_licenses"] <= b["peak_licenses"]


def test_conflict_dsp_acquire_vs_shrink_both_orders(tmp_path):
    """The two alone-safe moves are mutually exclusive; each order rejects one."""
    for first in ("acquire", "shrink"):
        store = Store(tmp_path / f"{first}.sqlite3")
        state = store.seed_sample()
        dsp = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")
        if first == "acquire":
            store.acquire(dsp["id"], 0, 1)
            with pytest.raises(PoolError):
                store.shrink(8, 5)
        else:
            store.shrink(8, 5)
            with pytest.raises(PoolError):
                store.acquire(dsp["id"], 0, 1)
        check_invariants(store)


def test_random_sequences_never_break_safety(tmp_path):
    rng = random.Random(20261201)
    store = Store(tmp_path / "fuzz.sqlite3")
    store.seed_sample()
    for _ in range(400):
        state = store.snapshot()
        running = [b for b in state["builds"] if b["status"] == "running"]
        op = rng.choice(["start", "acquire", "shrink", "finish", "finish", "reset"])
        try:
            if op == "start":
                store.start_build(
                    f"b{rng.randint(0, 5)}", rng.randint(0, 6), rng.randint(0, 5)
                )
            elif op == "acquire" and running:
                b = rng.choice(running)
                store.acquire(
                    b["id"],
                    rng.randint(0, max(1, b["need_slots"])),
                    rng.randint(0, max(1, b["need_licenses"])),
                )
            elif op == "shrink":
                store.shrink(rng.randint(0, 10), rng.randint(0, 8))
            elif op == "finish" and running:
                store.finish(rng.choice(running)["id"])
            elif op == "reset":
                store.seed_sample()
        except PoolError:
            pass
        check_invariants(store)


def test_capacity_shrink_then_finish_releases(tmp_path):
    store = Store(tmp_path / "tight.sqlite3")
    store.seed_sample()
    # 4/4 (exactly the usage) is unsafe because nobody could take one more
    # unit; 6/5 leaves just enough slack for the first step of the order.
    with pytest.raises(PoolError):
        store.shrink(4, 4)
    store.shrink(6, 5)
    check_invariants(store)
    target = next(b for b in store.snapshot()["order"])
    store.acquire(target["id"], target["need_slots"], target["need_licenses"])
    check_invariants(store)
    state = store.finish(target["id"])
    assert state["safe"] is True
    check_invariants(store)
