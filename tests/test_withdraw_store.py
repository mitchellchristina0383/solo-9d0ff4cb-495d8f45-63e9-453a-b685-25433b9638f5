"""Store tests for withdrawing a wrongly-reported completion.

Covers: structured finish records, immediate restore, waiting when the
safety rule is not met, the one-deep wait limit, idempotent repeat
submissions, auto-restore after another build finishes, reset cancellation,
stale-record rejection, restart persistence and resource-accounting.
"""

from __future__ import annotations

import threading
import time

import pytest

from build_pool.app import create_app
from build_pool.store import PoolError, Store


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "pool.sqlite3")


def running(state):
    return [b for b in state["builds"] if b["status"] == "running"]


def by_name(state, name):
    return next(b for b in state["builds"] if b["name"] == name)


def record_for(state, build_name):
    return next(
        r for r in state["finish_records"] if r["build_name"] == build_name
    )


# ------------------------------------------------------------- basic record


def test_finish_creates_structured_record(store):
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    state = store.finish(dsp["id"])
    records = state["finish_records"]
    assert len(records) == 1
    rec = records[0]
    assert rec["build_id"] == dsp["id"]
    assert rec["build_name"] == "fpga-dsp-core"
    assert (rec["peak_slots"], rec["peak_licenses"]) == (4, 3)
    # The record stores exactly what the completion returned.
    assert (rec["returned_slots"], rec["returned_licenses"]) == (2, 1)
    assert rec["status"] == "open"
    assert rec["request_status"] is None
    assert state["waiting"] is None
    # The audit message mentions the record id.
    assert state["history"][0]["kind"] == "finish"
    assert f"记录 #{rec['id']}" in state["history"][0]["message"]


def test_second_finish_of_restored_build_is_a_new_record(store):
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    store.finish(dsp["id"])
    first = record_for(store.snapshot(), "fpga-dsp-core")
    store.withdraw_finish(first["id"])
    # The build is running again; finishing it again opens a new record.
    state = store.finish(dsp["id"])
    ids = [r["id"] for r in state["finish_records"] if r["build_id"] == dsp["id"]]
    assert ids == [first["id"], first["id"] + 1]
    assert state["finish_records"][-1]["status"] == "open"


# ------------------------------------------------------------- immediate


def test_withdraw_immediately_restores_when_feasible(store):
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    before = store.snapshot()
    store.finish(dsp["id"])
    rec = record_for(store.snapshot(), "fpga-dsp-core")

    snap, result = store.withdraw_finish(rec["id"])
    assert result["outcome"] == "restored"
    assert result["duplicate"] is not True
    restored = by_name(snap, "fpga-dsp-core")
    assert restored["status"] == "running"
    # Original amounts back on the original build.
    assert (restored["alloc_slots"], restored["alloc_licenses"]) == (2, 1)
    # Other builds keep exactly what they held.
    for name in ("fpga-video-pipe", "fpga-crypto-accel"):
        now_b = by_name(snap, name)
        old_b = by_name(before, name)
        assert (now_b["alloc_slots"], now_b["alloc_licenses"]) == (
            old_b["alloc_slots"],
            old_b["alloc_licenses"],
        )
    assert snap["safe"] is True
    rec_after = record_for(snap, "fpga-dsp-core")
    assert rec_after["status"] == "restored"
    assert rec_after["request_status"] == "restored"
    assert snap["waiting"] is None
    kinds = [h["kind"] for h in snap["history"]]
    assert "restore" in kinds


def test_withdraw_unknown_record_rejected(store):
    store.seed_sample()
    before = store.snapshot()
    with pytest.raises(PoolError) as exc:
        store.withdraw_finish(4242)
    assert "完工记录不存在" in exc.value.message
    assert store.snapshot()["builds"] == before["builds"]


# ------------------------------------------------------------- waiting


def _make_unfeasible_wait(store):
    """Finish dsp, then let another build consume the freed units.

    After dsp finishes (returned 2 slots / 1 licence) a new build ``hog``
    with peak 5/2 acquires 4/2: it still needs 1 slot, and free capacity is
    2/1.  Restoring dsp (2/1) leaves 0/0 free, where neither hog (needs 1
    slot) nor any other build can take its remaining units — no completion
    order exists, so the withdraw waits.  Once hog gets one more slot and
    finishes, the condition clears and dsp is restored.
    """
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    store.finish(dsp["id"])
    state = store.start_build("hog", 5, 2)
    hog = by_name(state, "hog")
    store.acquire(hog["id"], 4, 2)
    return record_for(store.snapshot(), "fpga-dsp-core")


def test_withdraw_waits_when_restore_breaks_safety(store):
    rec = _make_unfeasible_wait(store)
    snap, result = store.withdraw_finish(rec["id"])
    assert result["outcome"] == "waiting"
    assert result["reason"]
    assert "完成顺序" in result["reason"] or "不足" in result["reason"]
    # Waiting holds no resources: build stays finished with zero allocations.
    dsp = by_name(snap, "fpga-dsp-core")
    assert dsp["status"] == "finished"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (0, 0)
    assert snap["waiting"] is not None
    assert snap["waiting"]["record_id"] == rec["id"]
    assert snap["safe"] is True
    rec_after = record_for(snap, "fpga-dsp-core")
    assert rec_after["request_status"] == "waiting"


def test_waiting_holds_no_resources_while_others_operate(store):
    rec = _make_unfeasible_wait(store)
    store.withdraw_finish(rec["id"])
    mid = store.snapshot()
    # Other builds can still acquire and finish normally while one waits.
    video = by_name(mid, "fpga-video-pipe")
    snap = store.acquire(video["id"], 1, 0)
    video = by_name(snap, "fpga-video-pipe")
    assert video["alloc_slots"] == 2
    assert snap["waiting"] is not None  # still waiting, still no holdings


def test_only_one_waiting_request_allowed(store):
    rec = _make_unfeasible_wait(store)
    _, result = store.withdraw_finish(rec["id"])
    assert result["outcome"] == "waiting"
    # Build a second blocked completion without any resource-freeing event:
    # hog2 consumes the remaining 2 slots / 1 licence so free stays 0/0.
    state = store.start_build("hog2", 2, 1)
    hog2 = by_name(state, "hog2")
    store.acquire(hog2["id"], 2, 1)
    # The dsp wait is still blocked (hog2 still needs its peak).
    assert store.process_waiting()["restored"] is False
    crypto = by_name(store.snapshot(), "fpga-crypto-accel")
    store.finish(crypto["id"])
    second = record_for(store.snapshot(), "fpga-crypto-accel")
    with pytest.raises(PoolError) as exc:
        store.withdraw_finish(second["id"])
    assert "最多" in exc.value.message
    # Nothing changed: first request still waiting, second record untouched.
    snap = store.snapshot()
    assert snap["waiting"]["record_id"] == rec["id"]
    assert record_for(snap, "fpga-crypto-accel")["request_status"] is None


def test_repeat_submission_returns_existing_waiting_state(store):
    rec = _make_unfeasible_wait(store)
    _, first = store.withdraw_finish(rec["id"])
    snap, second = store.withdraw_finish(rec["id"])
    assert second["duplicate"] is True
    assert second["outcome"] == "waiting"
    assert second["reason"] == first["reason"]
    # Only one withdraw request row exists.
    assert snap["waiting"]["request_id"] == snap["waiting"]["request_id"]
    requests = [
        r for r in snap["finish_records"] if r["request_status"] is not None
    ]
    assert len(requests) == 1


def test_repeat_submission_after_restore_reports_restored(store):
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    store.finish(dsp["id"])
    rec = record_for(store.snapshot(), "fpga-dsp-core")
    store.withdraw_finish(rec["id"])
    # Any number of repeat submissions return the known state, never restore
    # a second time and never raise.
    for _ in range(3):
        snap, again = store.withdraw_finish(rec["id"])
        assert again["duplicate"] is True
        assert again["outcome"] == "restored"
    dsp = by_name(snap, "fpga-dsp-core")
    assert dsp["status"] == "running"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)
    # Exactly one restore audit row.
    restores = [h for h in snap["history"] if h["kind"] == "restore"]
    assert len(restores) == 1


# ------------------------------------------------------------- auto restore


def test_auto_restore_when_another_build_finishes_frees_resources(store):
    rec = _make_unfeasible_wait(store)
    snap, result = store.withdraw_finish(rec["id"])
    assert result["outcome"] == "waiting"

    # Finishing another build frees enough for the safety check to pass;
    # the post-mutation pump restores the waiting build automatically.
    video = by_name(snap, "fpga-video-pipe")
    snap = store.finish(video["id"])
    dsp = by_name(snap, "fpga-dsp-core")
    assert dsp["status"] == "running"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)
    assert snap["waiting"] is None
    assert record_for(snap, "fpga-dsp-core")["status"] == "restored"
    # The restored state itself is safe.
    assert snap["safe"] is True


def test_manual_process_waiting_is_a_noop_without_request(store):
    store.seed_sample()
    assert store.process_waiting() is None


def test_process_waiting_reports_reason_while_blocked(store):
    rec = _make_unfeasible_wait(store)
    store.withdraw_finish(rec["id"])
    outcome = store.process_waiting()
    assert outcome is not None
    assert outcome["restored"] is False
    assert outcome["record_id"] == rec["id"]
    assert outcome["reason"]


def test_background_worker_restores_without_any_client(store):
    rec = _make_unfeasible_wait(store)
    store.withdraw_finish(rec["id"])
    thread = store.start_background_worker(interval=0.05)
    assert thread.is_alive() and thread.daemon is True
    # No client interaction: another build finishing frees the resources.
    video = by_name(store.snapshot(), "fpga-video-pipe")
    store.finish(video["id"])
    deadline = time.time() + 5
    while time.time() < deadline:
        if store.snapshot()["waiting"] is None:
            break
        time.sleep(0.05)
    snap = store.snapshot()
    assert snap["waiting"] is None
    dsp = by_name(snap, "fpga-dsp-core")
    assert dsp["status"] == "running"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)


def test_wait_survives_store_reopen_and_then_restores(tmp_path):
    db = tmp_path / "persist.sqlite3"
    store = Store(db)
    rec = _make_unfeasible_wait(store)
    store.withdraw_finish(rec["id"])
    # Simulate a service restart: a brand-new Store over the same file,
    # with its own background worker, must resume the pending wait.
    store2 = Store(db)
    store2.start_background_worker(interval=0.05)
    snap = store2.snapshot()
    assert snap["waiting"]["record_id"] == rec["id"]
    video = by_name(snap, "fpga-video-pipe")
    store2.finish(video["id"])
    deadline = time.time() + 5
    while time.time() < deadline:
        if store2.snapshot()["waiting"] is None:
            break
        time.sleep(0.05)
    snap = store2.snapshot()
    assert snap["waiting"] is None
    dsp = by_name(snap, "fpga-dsp-core")
    assert dsp["status"] == "running"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)


# ------------------------------------------------------------- reset rules


def test_reset_cancels_wait_and_invalidates_old_records(store):
    rec = _make_unfeasible_wait(store)
    store.withdraw_finish(rec["id"])
    old_build_id = rec["build_id"]
    state = store.seed_sample()
    assert state["finish_records"] == []
    assert state["waiting"] is None
    # The same-numbered build exists again, but the old record id is gone.
    same_number = next(b for b in state["builds"] if b["id"] == old_build_id)
    assert same_number["name"] == "fpga-dsp-core"
    with pytest.raises(PoolError) as exc:
        store.withdraw_finish(rec["id"])
    assert "旧记录已失效" in exc.value.message


def test_reset_then_new_finish_gets_fresh_record_ids(store):
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    store.finish(dsp["id"])
    old = record_for(store.snapshot(), "fpga-dsp-core")
    store.seed_sample()
    dsp = by_name(store.snapshot(), "fpga-dsp-core")
    state = store.finish(dsp["id"])
    new = record_for(state, "fpga-dsp-core")
    assert new["id"] == old["id"]  # sequence restarts at 1
    assert new["status"] == "open"
    snap, result = store.withdraw_finish(new["id"])
    assert result["outcome"] == "restored"


# ------------------------------------------------------------- accounting


def test_waiting_request_blocks_when_free_amounts_insufficient(store):
    # No shrink: instead a new build fills the free slots so the withdrawn
    # build's original two slots do not fit numerically.
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    store.finish(dsp["id"])  # frees 2/1; free is now 6/3
    state = store.start_build("hog", 6, 3)
    hog = by_name(state, "hog")
    store.acquire(hog["id"], 5, 0)  # free slots drop to 1, still safe
    rec = record_for(store.snapshot(), "fpga-dsp-core")
    snap, result = store.withdraw_finish(rec["id"])
    assert result["outcome"] == "waiting"
    assert "空闲执行槽不足" in result["reason"]
    # The hog finishing gives the slots back; the pump restores dsp.
    snap = store.finish(hog["id"])
    assert snap["waiting"] is None
    dsp = by_name(snap, "fpga-dsp-core")
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)
    assert snap["safe"] is True


def test_other_builds_unchanged_after_waiting_restore(store):
    rec = _make_unfeasible_wait(store)
    store.withdraw_finish(rec["id"])
    before = store.snapshot()
    video_before = by_name(before, "fpga-video-pipe")
    crypto_before = by_name(before, "fpga-crypto-accel")
    store.finish(video_before["id"])
    snap = store.snapshot()
    crypto_after = by_name(snap, "fpga-crypto-accel")
    assert (crypto_after["alloc_slots"], crypto_after["alloc_licenses"]) == (
        crypto_before["alloc_slots"],
        crypto_before["alloc_licenses"],
    )
    dsp = by_name(snap, "fpga-dsp-core")
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)


# ------------------------------------------------------------- concurrency


def test_concurrent_withdraw_and_finish_serialise_cleanly(tmp_path):
    db = str(tmp_path / "c.sqlite3")
    store = Store(db)
    state = store.seed_sample()
    dsp = by_name(state, "fpga-dsp-core")
    video = by_name(state, "fpga-video-pipe")
    store.finish(dsp["id"])
    rec = record_for(store.snapshot(), "fpga-dsp-core")

    errors = []

    def withdraw():
        try:
            Store(db).withdraw_finish(rec["id"])
        except PoolError as exc:
            errors.append(exc)

    def finish_video():
        try:
            Store(db).finish(video["id"])
        except PoolError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=withdraw), threading.Thread(target=finish_video)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    snap = Store(db).snapshot()
    assert snap["safe"] is True
    dsp = by_name(snap, "fpga-dsp-core")
    assert dsp["status"] == "running"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)


def test_app_worker_uses_same_database_and_restores(tmp_path):
    db = str(tmp_path / "app.sqlite3")
    app = create_app(
        {"DATABASE": db, "TESTING": True, "RESTORE_INTERVAL": 0.05}
    )
    store = app.extensions["pool_store"]
    rec = _make_unfeasible_wait(store)
    store.withdraw_finish(rec["id"])
    video = by_name(store.snapshot(), "fpga-video-pipe")
    store.finish(video["id"])
    deadline = time.time() + 5
    while time.time() < deadline:
        if store.snapshot()["waiting"] is None:
            break
        time.sleep(0.05)
    snap = store.snapshot()
    assert snap["waiting"] is None
    assert by_name(snap, "fpga-dsp-core")["status"] == "running"
