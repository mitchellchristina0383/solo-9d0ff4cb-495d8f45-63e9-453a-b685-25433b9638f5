"""Flask app factory and HTTP routes for the build-pool drill page."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

from .safety import find_completion_order
from .store import PoolError, Store


def _int_field(payload: dict, key: str, *, default: int | None = None) -> int:
    if key not in payload or payload[key] in (None, ""):
        if default is None:
            raise PoolError(f"缺少字段 {key}")
        return default
    try:
        value = int(payload[key])
    except (TypeError, ValueError):
        raise PoolError(f"字段 {key} 必须是整数")
    return value


def _payload() -> dict:
    if request.is_json:
        data = request.get_json(silent=True)
        if isinstance(data, dict):
            return data
        return {}
    return request.form.to_dict()


def create_app(config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    config = config or {}
    default_db = Path(app.instance_path) / "pool.sqlite3"
    db_path = config.get("DATABASE") or os.environ.get(
        "POOL_DATABASE", str(default_db)
    )
    app.config.update(config)
    app.config["DATABASE"] = str(db_path)
    store = Store(app.config["DATABASE"])
    app.extensions["pool_store"] = store

    if not config.get("SKIP_AUTO_SEED"):
        with app.app_context():
            store.seed_if_empty()

    # The pending wait is persisted in SQLite; this in-process worker makes
    # the restore happen even when no browser tab is open.  Restarting the
    # service starts a fresh worker that resumes processing the same row.
    if not config.get("DISABLE_BACKGROUND_WORKER"):
        store.start_background_worker(
            interval=float(config.get("RESTORE_INTERVAL", 1.0))
        )

    def ok(snapshot: dict, status: int = 200):
        return jsonify({"ok": True, "state": snapshot}), status

    def fail(exc: PoolError, status: int = 409):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": exc.message,
                    "detail": exc.detail,
                    "state": store.snapshot(),
                }
            ),
            status,
        )

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def state():
        return ok(store.snapshot())

    @app.post("/api/builds")
    def start_build():
        data = _payload()
        try:
            name = str(data.get("name") or "").strip()
            peak_slots = _int_field(data, "peak_slots")
            peak_licenses = _int_field(data, "peak_licenses")
            return ok(store.start_build(name, peak_slots, peak_licenses), 201)
        except PoolError as exc:
            return fail(exc)

    @app.post("/api/builds/<int:build_id>/acquire")
    def acquire(build_id: int):
        data = _payload()
        try:
            slots = _int_field(data, "slots", default=0)
            licenses = _int_field(data, "licenses", default=0)
            return ok(store.acquire(build_id, slots, licenses))
        except PoolError as exc:
            return fail(exc)

    @app.post("/api/builds/<int:build_id>/finish")
    def finish(build_id: int):
        try:
            return ok(store.finish(build_id))
        except PoolError as exc:
            return fail(exc)

    @app.post("/api/finish-records/<int:record_id>/withdraw")
    def withdraw(record_id: int):
        try:
            snapshot, result = store.withdraw_finish(record_id)
            return jsonify({"ok": True, "result": result, "state": snapshot})
        except PoolError as exc:
            return fail(exc)

    @app.post("/api/withdraw/process")
    def process_withdraw():
        """Manually re-check the pending wait (also re-checked automatically)."""
        return jsonify({"ok": True, "result": store.process_waiting()})

    @app.post("/api/shrink")
    def shrink():
        data = _payload()
        try:
            slots = _int_field(data, "slots")
            licenses = _int_field(data, "licenses")
            return ok(store.shrink(slots, licenses))
        except PoolError as exc:
            return fail(exc)

    @app.post("/api/check")
    def check():
        """Dry-run: report whether a prospective capacity is safe (no writes)."""
        from .safety import Build, Capacity

        data = _payload()
        try:
            slots = _int_field(data, "slots")
            licenses = _int_field(data, "licenses")
        except PoolError as exc:
            return fail(exc, 400)
        snapshot = store.snapshot()
        builds = [
            Build(
                id=b["id"],
                name=b["name"],
                max_slots=b["peak_slots"],
                max_licenses=b["peak_licenses"],
                alloc_slots=b["alloc_slots"],
                alloc_licenses=b["alloc_licenses"],
            )
            for b in snapshot["builds"]
            if b["status"] == "running"
        ]
        order = find_completion_order(
            Capacity(slots=slots, licenses=licenses), builds
        )
        return jsonify({"ok": order is not None, "order": order})

    @app.post("/api/demo/reset")
    def reset():
        return ok(store.seed_sample())

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    return app
