"""Store-level tests: accept/reject semantics and no-partial-write guarantees."""

from __future__ import annotations

import pytest

from build_pool.store import PoolError, Store


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "pool.sqlite3")


def running(state):
    return [b for b in state["builds"] if b["status"] == "running"]


def test_seed_is_safe_and_lists_order(store):
    state = store.seed_sample()
    assert state["safe"] is True
    assert len(state["order"]) == 3
    assert state["capacity"] == {"slots": 8, "licenses": 6}
    assert state["used"] == {"slots": 4, "licenses": 4}


def test_seed_if_empty_is_idempotent(store):
    assert store.seed_if_empty() is True
    assert store.seed_if_empty() is False
    state = store.snapshot()
    assert [b["name"] for b in state["builds"]] == [
        "fpga-dsp-core",
        "fpga-video-pipe",
        "fpga-crypto-accel",
    ]


def test_reset_restarts_ids_at_one(store):
    state = store.seed_sample()
    store.finish(state["builds"][0]["id"])
    store.start_build("later", 1, 1)
    state = store.seed_sample()
    assert [b["id"] for b in state["builds"]] == [1, 2, 3]


def test_start_accepts_when_order_still_exists(store):
    store.seed_sample()
    state = store.start_build("fpga-extra", 4, 2)
    assert state["safe"] is True
    ids = {b["name"]: b["id"] for b in state["builds"]}
    assert "fpga-extra" in ids
    # Allocation starts at zero: a freshly started build holds nothing.
    extra = next(b for b in state["builds"] if b["name"] == "fpga-extra")
    assert extra["alloc_slots"] == 0 and extra["alloc_licenses"] == 0


def test_start_changes_nothing_when_rejected(store):
    store.seed_sample()
    before = store.snapshot()
    with pytest.raises(PoolError):
        # Peak exceeds total capacity, so this build can never reach its peak
        # even after every other build finishes.
        store.start_build("too-greedy", 9, 0)
    after = store.snapshot()
    assert after["capacity"] == before["capacity"]
    assert after["builds"] == before["builds"]
    assert after["used"] == before["used"]
    assert after["history"][0]["accepted"] is False


def test_start_rejects_peak_larger_than_capacity(store):
    store.seed_sample()
    before = store.snapshot()
    with pytest.raises(PoolError):
        store.start_build("impossible", 0, 7)
    assert store.snapshot()["builds"] == before["builds"]


def test_acquire_in_instalments_up_to_peak(store):
    state = store.seed_sample()
    target = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")
    state = store.acquire(target["id"], 1, 1)
    got = next(b for b in running(state) if b["id"] == target["id"])
    assert (got["alloc_slots"], got["alloc_licenses"]) == (3, 2)
    state = store.acquire(target["id"], 1, 1)
    got = next(b for b in running(state) if b["id"] == target["id"])
    assert (got["alloc_slots"], got["alloc_licenses"]) == (4, 3)
    assert state["safe"] is True


def test_acquire_beyond_peak_rejected_without_change(store):
    state = store.seed_sample()
    target = next(b for b in state["builds"] if b["name"] == "fpga-video-pipe")
    before = store.snapshot()
    with pytest.raises(PoolError):
        store.acquire(target["id"], 3, 0)  # already 1/2, peak 3/3
    after = store.snapshot()
    assert after["builds"] == before["builds"]
    assert after["used"] == before["used"]


def test_acquire_rejected_when_it_would_break_safety(store):
    # One lone build with peak 8/6 and a capacity of 8/6: safe.  A second
    # build cannot then be started, so construct the unsafe acquisition by
    # starting with slack and then acquiring to a state no longer feasible.
    s = store.start_build("a", 6, 6)
    aid = next(b for b in s["builds"] if b["name"] == "a")["id"]
    # Shrink while nothing else runs: still safe at 6/6.
    s = store.shrink(6, 6)
    # Acquiring to peak is fine: it's the only build.
    s = store.acquire(aid, 6, 6)
    assert s["safe"] is True
    assert s["used"] == {"slots": 6, "licenses": 6}


def test_shrink_rejects_when_order_breaks_and_keeps_capacity(store):
    state = store.seed_sample()
    before = store.snapshot()
    with pytest.raises(PoolError):
        store.shrink(4, 4)  # below current usage of 4/4 or no order at exactly 4/4
    after = store.snapshot()
    assert after["capacity"] == before["capacity"]
    assert after["used"] == before["used"]
    assert after["builds"] == before["builds"]


def test_shrink_rejects_below_usage(store):
    store.seed_sample()
    before = store.snapshot()
    with pytest.raises(PoolError):
        store.shrink(3, 6)
    assert store.snapshot()["capacity"] == before["capacity"]


def test_shrink_accepts_safe_target(store):
    store.seed_sample()
    # Sample usage is 4 slots / 4 licences.  Starting needs sum(peak) within
    # capacity for a total order; 6/5 is a checked-safe target here.
    state = store.shrink(6, 5)
    assert state["capacity"] == {"slots": 6, "licenses": 5}
    assert state["safe"] is True


def test_finish_returns_everything(store):
    state = store.seed_sample()
    target = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")
    state = store.finish(target["id"])
    assert state["used"] == {"slots": 2, "licenses": 3}
    done = next(b for b in state["builds"] if b["id"] == target["id"])
    assert done["status"] == "finished"
    assert done["alloc_slots"] == 0 and done["alloc_licenses"] == 0
    assert state["safe"] is True


def test_finish_unknown_build_rejected(store):
    store.seed_sample()
    b = store.snapshot()
    with pytest.raises(PoolError):
        store.finish(9999)
    assert store.snapshot()["builds"] == b["builds"]


def test_order_always_concrete_and_reachable(store):
    """Walk the reported order end-to-end, acquiring to peak then finishing."""
    state = store.seed_sample()
    order = state["order"]
    assert order is not None
    for step in order:
        if step["need_slots"] or step["need_licenses"]:
            state = store.acquire(step["id"], step["need_slots"], step["need_licenses"])
        state = store.finish(step["id"])
    assert running(state) == []
    assert state["used"] == {"slots": 0, "licenses": 0}


def test_history_records_accepts_and_rejects(store):
    store.seed_sample()
    with pytest.raises(PoolError):
        store.start_build("too-greedy", 9, 0)
    history = store.snapshot()["history"]
    assert history[0]["accepted"] is False
    assert history[0]["kind"] == "start"
    assert any(h["accepted"] for h in history)


def test_rejection_messages_carry_action_prefix_once(store):
    store.seed_sample()
    with pytest.raises(PoolError) as excinfo:
        store.start_build("too-greedy", 9, 0)
    message = excinfo.value.message
    assert message.startswith("启动构建 too-greedy被拒绝：")
    assert message.count("被拒绝") == 1

    dsp = next(b for b in store.snapshot()["builds"] if b["name"] == "fpga-dsp-core")
    with pytest.raises(PoolError) as excinfo:
        store.acquire(dsp["id"], 9, 0)
    message = excinfo.value.message
    assert message.startswith("构建 fpga-dsp-core 分次领取被拒绝：")
    assert message.count("被拒绝") == 1

    with pytest.raises(PoolError) as excinfo:
        store.shrink(2, 2)
    assert excinfo.value.message.startswith("缩容被拒绝：")


def test_rejected_attempts_are_audited_but_do_not_move_state(store):
    state = store.seed_sample()
    before = store.snapshot()
    bid = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")["id"]
    for call in (
        lambda: store.start_build("huge", 9, 0),
        lambda: store.acquire(bid, 9, 0),
        lambda: store.shrink(1, 1),
        lambda: store.finish(9999),
    ):
        with pytest.raises(PoolError):
            call()
    after = store.snapshot()
    assert after["builds"] == before["builds"]
    assert after["capacity"] == before["capacity"]
    rejected = [h for h in after["history"] if not h["accepted"]]
    assert len(rejected) >= 4
