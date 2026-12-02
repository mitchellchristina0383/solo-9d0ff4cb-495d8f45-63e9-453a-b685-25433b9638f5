"""HTTP tests for completion withdrawal, waiting and auto-restore."""

from __future__ import annotations

import time

import pytest

from build_pool.app import create_app
from build_pool.store import Store


@pytest.fixture()
def app(tmp_path):
    # Deterministic: no background thread; the post-mutation pump and the
    # explicit process endpoint cover the restore paths in-process.
    return create_app(
        {
            "DATABASE": str(tmp_path / "app.sqlite3"),
            "TESTING": True,
            "DISABLE_BACKGROUND_WORKER": True,
        }
    )


@pytest.fixture()
def client(app):
    return app.test_client()


def state_of(client):
    return client.get("/api/state").get_json()["state"]


def make_blocked_wait(client):
    """Finish dsp, then hog the freed units so its restore is infeasible."""
    state = state_of(client)
    dsp_id = next(b["id"] for b in state["builds"] if b["name"] == "fpga-dsp-core")
    client.post(f"/api/builds/{dsp_id}/finish", json={})
    resp = client.post(
        "/api/builds", json={"name": "hog", "peak_slots": 5, "peak_licenses": 2}
    )
    hog_id = next(
        b["id"] for b in resp.get_json()["state"]["builds"] if b["name"] == "hog"
    )
    client.post(f"/api/builds/{hog_id}/acquire", json={"slots": 4, "licenses": 2})
    record = next(
        r
        for r in state_of(client)["finish_records"]
        if r["build_name"] == "fpga-dsp-core"
    )
    return dsp_id, hog_id, record["id"]


def test_state_exposes_finish_records_and_waiting(client):
    state = state_of(client)
    assert state["finish_records"] == []
    assert state["waiting"] is None
    dsp_id = state["builds"][0]["id"]
    client.post(f"/api/builds/{dsp_id}/finish", json={})
    state = state_of(client)
    assert len(state["finish_records"]) == 1
    rec = state["finish_records"][0]
    assert rec["returned_slots"] == 2 and rec["returned_licenses"] == 1
    assert rec["status"] == "open"


def test_withdraw_immediate_restore_http(client):
    state = state_of(client)
    dsp_id = next(b["id"] for b in state["builds"] if b["name"] == "fpga-dsp-core")
    client.post(f"/api/builds/{dsp_id}/finish", json={})
    record_id = state_of(client)["finish_records"][0]["id"]
    resp = client.post(f"/api/finish-records/{record_id}/withdraw", json={})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["result"]["outcome"] == "restored"
    dsp = next(b for b in body["state"]["builds"] if b["id"] == dsp_id)
    assert dsp["status"] == "running"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)


def test_withdraw_unknown_record_409(client):
    resp = client.post("/api/finish-records/999/withdraw", json={})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["ok"] is False
    assert "完工记录不存在" in body["error"]


def test_withdraw_waits_and_repeat_returns_same_state(client):
    dsp_id, hog_id, record_id = make_blocked_wait(client)
    resp = client.post(f"/api/finish-records/{record_id}/withdraw", json={})
    body = resp.get_json()
    assert body["result"]["outcome"] == "waiting"
    assert body["state"]["waiting"]["record_id"] == record_id
    # Idempotent repeat submission.
    again = client.post(f"/api/finish-records/{record_id}/withdraw", json={}).get_json()
    assert again["result"]["duplicate"] is True
    assert again["result"]["outcome"] == "waiting"
    assert len([r for r in again["state"]["finish_records"] if r["request_status"]]) == 1


def test_second_waiting_withdraw_refused_http(client):
    _, _, record_id = make_blocked_wait(client)
    client.post(f"/api/finish-records/{record_id}/withdraw", json={})
    state = state_of(client)
    client.post(
        "/api/builds", json={"name": "hog2", "peak_slots": 2, "peak_licenses": 1}
    )
    state = state_of(client)
    hog2 = next(b for b in state["builds"] if b["name"] == "hog2")
    client.post(f"/api/builds/{hog2['id']}/acquire", json={"slots": 2, "licenses": 1})
    crypto = next(b for b in state["builds"] if b["name"] == "fpga-crypto-accel")
    client.post(f"/api/builds/{crypto['id']}/finish", json={})
    second = next(
        r
        for r in state_of(client)["finish_records"]
        if r["build_name"] == "fpga-crypto-accel"
    )
    resp = client.post(f"/api/finish-records/{second['id']}/withdraw", json={})
    assert resp.status_code == 409
    assert "最多" in resp.get_json()["error"]


def test_process_endpoint_and_auto_restore_after_finish(client):
    dsp_id, hog_id, record_id = make_blocked_wait(client)
    client.post(f"/api/finish-records/{record_id}/withdraw", json={})
    # Manual re-check while still blocked.
    proc = client.post("/api/withdraw/process", json={}).get_json()
    assert proc["ok"] is True
    assert proc["result"]["restored"] is False
    # Give hog its last slot, then finish it; the pump restores dsp.
    client.post(f"/api/builds/{hog_id}/acquire", json={"slots": 1, "licenses": 0})
    client.post(f"/api/builds/{hog_id}/finish", json={})
    state = state_of(client)
    assert state["waiting"] is None
    dsp = next(b for b in state["builds"] if b["id"] == dsp_id)
    assert dsp["status"] == "running"
    assert (dsp["alloc_slots"], dsp["alloc_licenses"]) == (2, 1)
    rec = next(r for r in state["finish_records"] if r["id"] == record_id)
    assert rec["status"] == "restored"


def test_reset_cancels_wait_and_stale_record_is_rejected(client):
    _, _, record_id = make_blocked_wait(client)
    client.post(f"/api/finish-records/{record_id}/withdraw", json={})
    reset = client.post("/api/demo/reset", json={}).get_json()
    assert reset["state"]["finish_records"] == []
    assert reset["state"]["waiting"] is None
    resp = client.post(f"/api/finish-records/{record_id}/withdraw", json={})
    assert resp.status_code == 409
    assert "旧记录已失效" in resp.get_json()["error"]


def test_new_finish_after_reset_is_fresh_record(client):
    _, _, record_id = make_blocked_wait(client)
    client.post(f"/api/finish-records/{record_id}/withdraw", json={})
    client.post("/api/demo/reset", json={})
    dsp_id = state_of(client)["builds"][0]["id"]
    client.post(f"/api/builds/{dsp_id}/finish", json={})
    new_id = state_of(client)["finish_records"][0]["id"]
    assert new_id == record_id  # sequence restarts, but row is brand new
    body = client.post(f"/api/finish-records/{new_id}/withdraw", json={}).get_json()
    assert body["result"]["outcome"] == "restored"


def test_background_worker_restores_after_restart(tmp_path):
    db = str(tmp_path / "bg.sqlite3")
    store = Store(db)
    state = store.seed_sample()
    dsp = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")
    store.finish(dsp["id"])
    state = store.start_build("hog", 5, 2)
    hog = next(b for b in state["builds"] if b["name"] == "hog")
    store.acquire(hog["id"], 4, 2)
    record = next(r for r in store.snapshot()["finish_records"])
    store.withdraw_finish(record["id"])
    # Restart: a new app (new process equivalent) over the same DB file.
    app = create_app(
        {"DATABASE": db, "TESTING": True, "SKIP_AUTO_SEED": True,
         "RESTORE_INTERVAL": 0.05}
    )
    assert app.extensions["pool_store"].snapshot()["waiting"] is not None
    store2 = app.extensions["pool_store"]
    store2.acquire(hog["id"], 1, 0)
    store2.finish(hog["id"])
    deadline = time.time() + 5
    while time.time() < deadline:
        if store2.snapshot()["waiting"] is None:
            break
        time.sleep(0.05)
    snap = store2.snapshot()
    assert snap["waiting"] is None
    dsp_after = next(b for b in snap["builds"] if b["id"] == dsp["id"])
    assert dsp_after["status"] == "running"
    assert (dsp_after["alloc_slots"], dsp_after["alloc_licenses"]) == (2, 1)
