"""Safety-engine unit tests (no I/O)."""

from __future__ import annotations

import pytest

from build_pool.safety import (
    Build,
    Capacity,
    diagnose_unsafe,
    find_completion_order,
    is_safe,
)


def b(id, peak_s, peak_l, alloc_s=0, alloc_l=0, name=None) -> Build:
    return Build(
        id=id,
        name=name or f"build-{id}",
        max_slots=peak_s,
        max_licenses=peak_l,
        alloc_slots=alloc_s,
        alloc_licenses=alloc_l,
    )


def test_empty_pool_is_trivially_safe():
    assert find_completion_order(Capacity(8, 6), []) == []


def test_safe_state_returns_concrete_order():
    builds = [b(1, 4, 3, 2, 1), b(2, 3, 3, 1, 2), b(3, 2, 2, 1, 1)]
    order = find_completion_order(Capacity(8, 6), builds)
    assert order is not None
    assert [step["id"] for step in order] == [1, 2, 3]
    assert order[0]["need_slots"] == 2 and order[0]["need_licenses"] == 2
    assert order[0]["available_slots"] == 4
    # After build 1 finishes its 2 slabs / 1 licence come back.
    assert order[1]["available_slots"] == 6
    assert order[1]["available_licenses"] == 3


def test_order_respects_capacity_at_every_step():
    builds = [b(1, 5, 2, 2, 1), b(2, 4, 3, 1, 1)]
    cap = Capacity(6, 3)
    order = find_completion_order(cap, builds)
    assert order is not None
    free_s = cap.slots - sum(x.alloc_slots for x in builds)
    free_l = cap.licenses - sum(x.alloc_licenses for x in builds)
    assert (free_s, free_l) == (3, 1)
    for step in order:
        assert step["need_slots"] <= free_s
        assert step["need_licenses"] <= free_l
        free_s += step["frees_slots"]
        free_l += step["frees_licenses"]


def test_unsafe_when_nobody_fits():
    # Free capacity is 3 slots / 1 licence; a lone build whose peak exceeds
    # capacity can never reach its peak, so it can never finish.
    builds = [b(1, 9, 6)]
    assert find_completion_order(Capacity(8, 6), builds) is None
    info = diagnose_unsafe(Capacity(8, 6), builds)
    assert info["free_slots"] == 8
    assert [x["id"] for x in info["blocked"]] == [1]


def test_unsafe_when_needs_starve_each_other():
    # Capacity is exactly fully used, so neither build can take another unit
    # even though its own peak has not been reached: no completion order.
    builds = [b(1, 4, 4, 3, 4), b(2, 4, 4, 3, 2)]
    cap = Capacity(6, 6)
    assert find_completion_order(cap, builds) is None


def test_banker_rejects_even_when_capacity_fits():
    # Free capacity is 0/0, so no build can take the last unit it needs:
    # no completion order under 6/6, even though usage equals capacity.
    builds = [b(1, 4, 4, 3, 4), b(2, 4, 5, 3, 2)]
    assert find_completion_order(Capacity(6, 6), builds) is None
    # One extra free slot lets build 1 finish, releasing licences for build 2.
    assert find_completion_order(Capacity(7, 6), builds) is not None


def test_partial_greedy_still_safe():
    # A currently feasible build can always be scheduled first.
    builds = [
        b(1, 8, 1, 5, 0),  # need 3 slots / 1 licence
        b(2, 4, 4, 0, 3),  # need 4 slots / 1 licence
    ]
    cap = Capacity(8, 4)
    # used = 5 slots / 3 licences => free 3 / 1
    order = find_completion_order(cap, builds)
    assert order is not None
    assert [x["id"] for x in order] == [1, 2]


def test_identifier_order_is_deterministic():
    builds = [b(3, 2, 2), b(1, 2, 2), b(2, 2, 2)]
    order = find_completion_order(Capacity(10, 10), builds)
    assert [x["id"] for x in order] == [1, 2, 3]


def test_over_allocated_state_is_unsafe():
    builds = [b(1, 1, 1, 2, 0)]  # allocated above its own peak
    assert find_completion_order(Capacity(8, 6), builds) is None


def test_over_committed_capacity_is_unsafe():
    builds = [b(1, 8, 6, 4, 3), b(2, 8, 6, 4, 3)]
    assert find_completion_order(Capacity(8, 6), builds) is None


@pytest.mark.parametrize(
    "cap,builds,expected",
    [
        (Capacity(1, 1), [b(1, 1, 0)], True),
        (Capacity(1, 1), [b(1, 0, 1)], True),
        (Capacity(1, 1), [b(1, 1, 1)], True),
        (Capacity(1, 1), [b(1, 2, 0)], False),
        (Capacity(0, 0), [b(1, 0, 1)], False),
    ],
)
def test_is_safe_table(cap, builds, expected):
    assert is_safe(cap, builds) is expected
