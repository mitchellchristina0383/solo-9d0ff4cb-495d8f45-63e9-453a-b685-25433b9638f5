"""Pure resource-safety logic for the build pool.

Every active build declares a peak for two resource classes:
execution slots and simulation licences.  It may hold less than its peak
while it is running and asks for the rest in stages.  A pool state is
*safe* when there is an ordering of the active builds such that each build
can acquire its remaining peak, finish, and return everything, after which
the next build does the same.  This is the classical Banker's algorithm.

The functions here are deliberately free of Flask / SQLite so they can be
tested and reasoned about independently.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional


@dataclass(frozen=True)
class Build:
    id: int
    name: str
    max_slots: int
    max_licenses: int
    alloc_slots: int = 0
    alloc_licenses: int = 0

    @property
    def need_slots(self) -> int:
        return self.max_slots - self.alloc_slots

    @property
    def need_licenses(self) -> int:
        return self.max_licenses - self.alloc_licenses

    @property
    def peak_slots(self) -> int:
        return self.max_slots

    @property
    def peak_licenses(self) -> int:
        return self.max_licenses

    @property
    def frees_slots(self) -> int:
        return self.alloc_slots

    @property
    def frees_licenses(self) -> int:
        return self.alloc_licenses


@dataclass(frozen=True)
class Capacity:
    slots: int
    licenses: int


def _normalise(builds: Iterable[Build]) -> list[Build]:
    return sorted(builds, key=lambda b: (b.id, b.name))


def find_completion_order(
    capacity: Capacity, builds: Iterable[Build]
) -> Optional[list[dict]]:
    """Return one concrete feasible completion order, or ``None``.

    Each returned step contains the build identity, what it still needs to
    reach its peak, and what is returned when it finishes.  The order is
    produced by repeatedly picking the lowest-id build whose remaining peak
    fits in the currently free capacity; finishing it adds its holdings back
    to the free capacity.  If the state is safe this greedy pass is
    guaranteed to find an order (any currently possible first build can be
    moved to the front of some feasible schedule).
    """
    pending = _normalise(builds)

    capacity_slots = int(capacity.slots)
    capacity_licenses = int(capacity.licenses)
    used_slots = sum(b.alloc_slots for b in pending)
    used_licenses = sum(b.alloc_licenses for b in pending)

    free_slots = capacity_slots - used_slots
    free_licenses = capacity_licenses - used_licenses
    if free_slots < 0 or free_licenses < 0:
        return None

    for b in pending:
        if (
            b.alloc_slots < 0
            or b.alloc_licenses < 0
            or b.need_slots < 0
            or b.need_licenses < 0
        ):
            return None

    order: list[dict] = []
    while pending:
        chosen_index = None
        for index, b in enumerate(pending):
            if b.need_slots <= free_slots and b.need_licenses <= free_licenses:
                chosen_index = index
                break
        if chosen_index is None:
            return None

        b = pending.pop(chosen_index)
        order.append(
            {
                "step": len(order) + 1,
                "id": b.id,
                "name": b.name,
                "need_slots": b.need_slots,
                "need_licenses": b.need_licenses,
                "frees_slots": b.frees_slots,
                "frees_licenses": b.frees_licenses,
                "available_slots": free_slots,
                "available_licenses": free_licenses,
            }
        )
        free_slots += b.alloc_slots
        free_licenses += b.alloc_licenses

    return order


def diagnose_unsafe(
    capacity: Capacity, builds: Iterable[Build]
) -> dict:
    """Explain why no completion order exists (best effort, for messages)."""
    pending = _normalise(builds)
    used_slots = sum(b.alloc_slots for b in pending)
    used_licenses = sum(b.alloc_licenses for b in pending)
    free_slots = int(capacity.slots) - used_slots
    free_licenses = int(capacity.licenses) - used_licenses

    blocked: list[dict] = []
    if free_slots >= 0 and free_licenses >= 0:
        # Walk the same greedy pass to find the builds that remain stuck.
        remaining = list(pending)
        while remaining:
            index = next(
                (
                    i
                    for i, b in enumerate(remaining)
                    if b.need_slots <= free_slots
                    and b.need_licenses <= free_licenses
                ),
                None,
            )
            if index is None:
                break
            b = remaining.pop(index)
            free_slots += b.alloc_slots
            free_licenses += b.alloc_licenses
        blocked = [
            {
                "id": b.id,
                "name": b.name,
                "need_slots": b.need_slots,
                "need_licenses": b.need_licenses,
            }
            for b in remaining
        ]

    return {
        "free_slots": free_slots,
        "free_licenses": free_licenses,
        "blocked": blocked,
    }


def is_safe(capacity: Capacity, builds: Iterable[Build]) -> bool:
    return find_completion_order(capacity, builds) is not None


def total_used(builds: Iterable[Build]) -> tuple[int, int]:
    builds = list(builds)
    return (
        sum(b.alloc_slots for b in builds),
        sum(b.alloc_licenses for b in builds),
    )
