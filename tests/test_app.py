"""HTTP-level and concurrency tests for the Flask app."""

from __future__ import annotations

import threading

import pytest

from build_pool.app import create_app
from build_pool.store import Store


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {"DATABASE": str(tmp_path / "app.sqlite3"), "TESTING": True}
    )
    return application


@pytest.fixture()
def client(app):
    return app.test_client()


def json_state(response):
    body = response.get_json()
    assert body is not None
    return body


def test_index_renders(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "构建池演练" in response.get_data(as_text=True)


def test_state_endpoint_is_safe_sample(client):
    body = json_state(client.get("/api/state"))
    assert body["ok"] is True
    assert body["state"]["safe"] is True
    assert len(body["state"]["order"]) == 3


def test_start_build_via_http(client):
    response = client.post(
        "/api/builds",
        json={"name": "fpga-http", "peak_slots": 2, "peak_licenses": 1},
    )
    assert response.status_code == 201
    body = json_state(response)
    assert body["ok"] is True
    assert any(b["name"] == "fpga-http" for b in body["state"]["builds"])


def test_rejected_start_http_409_and_unchanged(client):
    before = json_state(client.get("/api/state"))["state"]
    response = client.post(
        "/api/builds",
        json={"name": "greedy", "peak_slots": 0, "peak_licenses": 7},
    )
    assert response.status_code == 409
    body = json_state(response)
    assert body["ok"] is False
    assert "拒绝" in body["error"]
    after = json_state(client.get("/api/state"))["state"]
    assert after["capacity"] == before["capacity"]
    assert after["builds"] == before["builds"]


def test_form_encoded_start(client):
    response = client.post(
        "/api/builds",
        data={"name": "fpga-form", "peak_slots": "1", "peak_licenses": "1"},
    )
    assert response.status_code == 201


def test_non_integer_fields_rejected(client):
    response = client.post(
        "/api/builds",
        json={"name": "x", "peak_slots": "many", "peak_licenses": 1},
    )
    assert response.status_code == 409
    assert json_state(response)["ok"] is False


def test_acquire_and_finish_http(client):
    state = json_state(client.get("/api/state"))["state"]
    bid = state["builds"][0]["id"]
    response = client.post(
        f"/api/builds/{bid}/acquire", json={"slots": 1, "licenses": 0}
    )
    assert response.status_code == 200
    response = client.post(f"/api/builds/{bid}/finish", json={})
    body = json_state(response)
    assert body["ok"] is True
    assert any(b["id"] == bid and b["status"] == "finished" for b in body["state"]["builds"])


def test_shrink_http_rejected_keeps_old_capacity(client):
    before = json_state(client.get("/api/state"))["state"]
    response = client.post("/api/shrink", json={"slots": 2, "licenses": 2})
    assert response.status_code == 409
    after = json_state(client.get("/api/state"))["state"]
    assert after["capacity"] == before["capacity"]


def test_reset_endpoint(client):
    client.post("/api/builds", json={"name": "noise", "peak_slots": 1, "peak_licenses": 0})
    body = json_state(client.post("/api/demo/reset"))
    assert body["ok"] is True
    assert [b["name"] for b in body["state"]["builds"]] == [
        "fpga-dsp-core",
        "fpga-video-pipe",
        "fpga-crypto-accel",
    ]


def test_healthz(client):
    assert json_state(client.get("/healthz")) == {"ok": True}


# ---------------------------------------------------------------- concurrency


def test_concurrent_shrink_and_acquire_preserves_order(tmp_path):
    """Two app instances over one DB, racing a shrink against an acquire.

    Whichever wins, the loser must be rejected if it would break the order,
    and the final state must be unchanged for the rejected side.
    """
    db = str(tmp_path / "race.sqlite3")
    app_a = create_app({"DATABASE": db, "TESTING": True})
    app_b = create_app({"DATABASE": db, "TESTING": True})
    store = Store(db)
    state = store.seed_sample()
    victim = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")

    results = {}

    def do_shrink():
        with app_a.test_client() as c:
            r = c.post("/api/shrink", json={"slots": 5, "licenses": 5})
            results["shrink"] = (r.status_code, r.get_json())

    def do_acquire():
        with app_b.test_client() as c:
            r = c.post(
                f"/api/builds/{victim['id']}/acquire",
                json={"slots": 1, "licenses": 1},
            )
            results["acquire"] = (r.status_code, r.get_json())

    threads = [threading.Thread(target=do_shrink), threading.Thread(target=do_acquire)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Sanity: both handlers returned.
    assert set(results) == {"shrink", "acquire"}
    final = store.snapshot()
    # The invariant must hold no matter the interleaving.
    assert final["safe"] is True
    assert final["order"] is not None
    # Usage never exceeds the (possibly shrunk) capacity.
    assert final["used"]["slots"] <= final["capacity"]["slots"]
    assert final["used"]["licenses"] <= final["capacity"]["licenses"]
    # Every rejection left its side untouched, so a 200 means applied.
    for status, body in results.values():
        assert status in (200, 409)
        if status == 409:
            assert body["ok"] is False


def test_sequential_conflict_is_rejected_not_partial(tmp_path):
    db = str(tmp_path / "seq.sqlite3")
    store = Store(db)
    state = store.seed_sample()
    # Shrink to a tight but safe capacity.
    state = store.shrink(6, 5)
    assert state["safe"] is True
    victim = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")
    before = store.snapshot()
    # The extra allocation now has no feasible completion order -> reject,
    # and crucially must not persist the partial allocation.
    with pytest.raises(Exception):
        store.acquire(victim["id"], 1, 1)
    after = store.snapshot()
    assert after["builds"] == before["builds"]
    assert after["capacity"] == before["capacity"]
