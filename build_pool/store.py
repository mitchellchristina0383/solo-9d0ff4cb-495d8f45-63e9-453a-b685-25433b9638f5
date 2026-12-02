"""SQLite-backed pool state.

All mutations run inside ``BEGIN IMMEDIATE`` transactions.  SQLite grants
the write lock to one connection at a time, so a shrink submitted from one
tab and an acquisition submitted from another are serialised: the second
one validates against the state committed by the first.  A request that
would break the completion order commits no state change at all (capacity
and allocations are untouched); only a rejected audit row is appended.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from typing import Callable, Iterator, Optional

from .safety import Build, Capacity, diagnose_unsafe, find_completion_order

DEFAULT_CAPACITY = Capacity(slots=8, licenses=6)

SAMPLE_BUILDS = [
    # name, peak_slots, peak_licenses, alloc_slots, alloc_licenses
    ("fpga-dsp-core", 4, 3, 2, 1),
    ("fpga-video-pipe", 3, 3, 1, 2),
    ("fpga-crypto-accel", 2, 2, 1, 1),
]


class PoolError(Exception):
    """A request that cannot be accepted."""

    def __init__(self, message: str, detail: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pool (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    slots INTEGER NOT NULL CHECK (slots >= 0),
                    licenses INTEGER NOT NULL CHECK (licenses >= 0)
                );
                CREATE TABLE IF NOT EXISTS builds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    peak_slots INTEGER NOT NULL CHECK (peak_slots >= 0),
                    peak_licenses INTEGER NOT NULL CHECK (peak_licenses >= 0),
                    alloc_slots INTEGER NOT NULL DEFAULT 0 CHECK (alloc_slots >= 0),
                    alloc_licenses INTEGER NOT NULL DEFAULT 0 CHECK (alloc_licenses >= 0),
                    status TEXT NOT NULL DEFAULT 'running',
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    message TEXT NOT NULL,
                    accepted INTEGER NOT NULL,
                    order_json TEXT
                );
                """
            )
            row = conn.execute("SELECT COUNT(*) AS n FROM pool").fetchone()
            if row["n"] == 0:
                conn.execute(
                    "INSERT INTO pool (id, slots, licenses) VALUES (1, ?, ?)",
                    (DEFAULT_CAPACITY.slots, DEFAULT_CAPACITY.licenses),
                )

    # ------------------------------------------------------------------ io

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """One serialised write transaction; commits unless an error escapes."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    # ------------------------------------------------------------- reading

    @staticmethod
    def _capacity(conn: sqlite3.Connection) -> Capacity:
        row = conn.execute("SELECT slots, licenses FROM pool WHERE id = 1").fetchone()
        return Capacity(slots=row["slots"], licenses=row["licenses"])

    @staticmethod
    def _builds(
        conn: sqlite3.Connection, status: Optional[str] = "running"
    ) -> list[Build]:
        sql = (
            "SELECT id, name, peak_slots, peak_licenses, alloc_slots, alloc_licenses "
            "FROM builds"
        )
        args: tuple = ()
        if status is not None:
            sql += " WHERE status = ?"
            args = (status,)
        sql += " ORDER BY id"
        rows = conn.execute(sql, args).fetchall()
        return [
            Build(
                id=r["id"],
                name=r["name"],
                max_slots=r["peak_slots"],
                max_licenses=r["peak_licenses"],
                alloc_slots=r["alloc_slots"],
                alloc_licenses=r["alloc_licenses"],
            )
            for r in rows
        ]

    @staticmethod
    def _used(conn: sqlite3.Connection) -> tuple[int, int]:
        row = conn.execute(
            "SELECT COALESCE(SUM(alloc_slots), 0) AS s, "
            "COALESCE(SUM(alloc_licenses), 0) AS l "
            "FROM builds WHERE status = 'running'"
        ).fetchone()
        return row["s"], row["l"]

    @staticmethod
    def _history(conn: sqlite3.Connection, limit: int = 14) -> list[dict]:
        rows = conn.execute(
            "SELECT at, kind, message, accepted, order_json FROM events "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "at": r["at"],
                "kind": r["kind"],
                "message": r["message"],
                "accepted": bool(r["accepted"]),
                "order": json.loads(r["order_json"]) if r["order_json"] else None,
            }
            for r in rows
        ]

    def snapshot(self) -> dict:
        with self._connect() as conn:
            capacity = self._capacity(conn)
            active = self._builds(conn)
            rows = conn.execute(
                "SELECT id, name, peak_slots, peak_licenses, alloc_slots, "
                "alloc_licenses, status FROM builds ORDER BY id"
            ).fetchall()
            order = find_completion_order(capacity, active)
            used_slots, used_licenses = self._used(conn)
            history = self._history(conn)
        return {
            "capacity": {"slots": capacity.slots, "licenses": capacity.licenses},
            "used": {"slots": used_slots, "licenses": used_licenses},
            "free": {
                "slots": capacity.slots - used_slots,
                "licenses": capacity.licenses - used_licenses,
            },
            "builds": [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "peak_slots": r["peak_slots"],
                    "peak_licenses": r["peak_licenses"],
                    "alloc_slots": r["alloc_slots"],
                    "alloc_licenses": r["alloc_licenses"],
                    "need_slots": r["peak_slots"] - r["alloc_slots"],
                    "need_licenses": r["peak_licenses"] - r["alloc_licenses"],
                    "status": r["status"],
                }
                for r in rows
            ],
            "order": order,
            "safe": order is not None,
            "history": history,
        }

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _record(
        conn: sqlite3.Connection,
        kind: str,
        message: str,
        accepted: bool,
        order: Optional[list[dict]],
    ) -> None:
        conn.execute(
            "INSERT INTO events (at, kind, message, accepted, order_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                _now(),
                kind,
                message,
                1 if accepted else 0,
                json.dumps(order, ensure_ascii=False) if order else None,
            ),
        )

    def _audit_rejection(self, kind: str, action: str, message: str) -> None:
        """Append a refused-attempt audit row, touching no pool state.

        A rejected request must still be visible to whoever audits the pool,
        but it must not move capacity or allocations by even one unit.
        """
        try:
            with self._transaction() as conn:
                self._record(conn, kind, f"{action}被拒绝：{message}", False, None)
        except sqlite3.Error:
            # Auditing must never mask the original rejection.
            pass

    @staticmethod
    def _check_peaks(peak_slots: int, peak_licenses: int) -> None:
        if peak_slots < 0 or peak_licenses < 0:
            raise PoolError("峰值不能为负数")
        if peak_slots + peak_licenses == 0:
            raise PoolError("峰值不能同时为 0")

    @staticmethod
    def _unsafe_error(capacity: Capacity, builds: list[Build]) -> PoolError:
        info = diagnose_unsafe(capacity, builds)
        stuck = "、".join(b["name"] for b in info["blocked"]) or "现有构建"
        return PoolError(
            f"无法为所有构建排出一条依次领足峰值、完工并归还资源的顺序"
            f"（卡住：{stuck}；空闲 {info['free_slots']} 槽 / "
            f"{info['free_licenses']} 许可证）。容量和占用保持不变。",
            {"diagnosis": info},
        )

    def _guard(self, *, kind: str, action: str | Callable[[], str]):
        """Run one write transaction, rolling back and auditing rejections.

        ``action`` may be a callable so a handler can refine the label once it
        has looked up the build (e.g. use its real name rather than its id).
        A :class:`PoolError` aborts the transaction, so neither capacity nor
        allocations change.  The rejection is then appended through a fresh
        short transaction purely as an audit trail.
        """
        store = self

        @contextmanager
        def scope():
            try:
                with store._transaction() as conn:
                    yield conn
            except PoolError as exc:
                label = action() if callable(action) else action
                store._audit_rejection(kind, label, exc.message)
                raise

        return scope()

    @staticmethod
    def _prefixed(action: str, exc: PoolError) -> PoolError:
        return PoolError(f"{action}被拒绝：{exc.message}", exc.detail)

    @staticmethod
    def _label(current: str | Callable[[], str]) -> str:
        return current() if callable(current) else current

    # ------------------------------------------------------------ mutation

    def start_build(self, name: str, peak_slots: int, peak_licenses: int) -> dict:
        name = (name or "").strip()
        label = f"启动构建 {name or '(未命名)'}"
        try:
            if not name:
                raise PoolError("构建名称不能为空")
            if len(name) > 80:
                raise PoolError("构建名称最长 80 个字符")
            self._check_peaks(peak_slots, peak_licenses)
            with self._guard(kind="start", action=label) as conn:
                capacity = self._capacity(conn)
                active = self._builds(conn)
                placeholder_id = max((b.id for b in active), default=0) + 1
                prospective = active + [
                    Build(
                        id=placeholder_id,
                        name=name,
                        max_slots=peak_slots,
                        max_licenses=peak_licenses,
                    )
                ]
                if find_completion_order(capacity, prospective) is None:
                    raise self._unsafe_error(capacity, prospective)
                conn.execute(
                    "INSERT INTO builds (name, peak_slots, peak_licenses, "
                    "alloc_slots, alloc_licenses, status, created_at) "
                    "VALUES (?, ?, ?, 0, 0, 'running', ?)",
                    (name, peak_slots, peak_licenses, _now()),
                )
                self._record(
                    conn,
                    "start",
                    f"启动构建 {name}（峰值 {peak_slots} 槽 / "
                    f"{peak_licenses} 许可证）",
                    True,
                    find_completion_order(capacity, self._builds(conn)),
                )
        except PoolError as exc:
            raise self._prefixed(label, exc) from exc
        return self.snapshot()

    def acquire(self, build_id: int, slots: int, licenses: int) -> dict:
        state = {"label": f"构建 #{build_id} 分次领取"}
        try:
            if slots < 0 or licenses < 0:
                raise PoolError("领取量不能为负数")
            if slots == 0 and licenses == 0:
                raise PoolError("本次领取量不能同时为 0")
            with self._guard(
                kind="acquire", action=lambda: state["label"]
            ) as conn:
                row = conn.execute(
                    "SELECT * FROM builds WHERE id = ?", (build_id,)
                ).fetchone()
                if row is None:
                    raise PoolError("构建不存在")
                if row["status"] != "running":
                    raise PoolError("构建已完工，不能继续领取")
                state["label"] = f"构建 {row['name']} 分次领取"
                new_slots = row["alloc_slots"] + slots
                new_licenses = row["alloc_licenses"] + licenses
                if new_slots > row["peak_slots"] or new_licenses > row["peak_licenses"]:
                    raise PoolError(
                        f"{row['name']} 峰值 {row['peak_slots']} 槽 / "
                        f"{row['peak_licenses']} 许可证，已占 {row['alloc_slots']} / "
                        f"{row['alloc_licenses']}，本次最多还能领 "
                        f"{row['peak_slots'] - row['alloc_slots']} / "
                        f"{row['peak_licenses'] - row['alloc_licenses']}"
                    )
                capacity = self._capacity(conn)
                used_slots, used_licenses = self._used(conn)
                if (
                    used_slots + slots > capacity.slots
                    or used_licenses + licenses > capacity.licenses
                ):
                    raise PoolError(
                        f"当前空闲不足：需要 {slots} 槽 / {licenses} 许可证，"
                        f"只剩 {capacity.slots - used_slots} / "
                        f"{capacity.licenses - used_licenses}"
                    )
                active = self._builds(conn)
                prospective = [
                    replace(b, alloc_slots=new_slots, alloc_licenses=new_licenses)
                    if b.id == build_id
                    else b
                    for b in active
                ]
                if find_completion_order(capacity, prospective) is None:
                    raise self._unsafe_error(capacity, prospective)
                conn.execute(
                    "UPDATE builds SET alloc_slots = ?, alloc_licenses = ? "
                    "WHERE id = ?",
                    (new_slots, new_licenses, build_id),
                )
                self._record(
                    conn,
                    "acquire",
                    f"{row['name']} 领取 {slots} 槽 / {licenses} 许可证",
                    True,
                    find_completion_order(capacity, self._builds(conn)),
                )
        except PoolError as exc:
            raise self._prefixed(self._label(state["label"]), exc) from exc
        return self.snapshot()

    def shrink(self, slots: int, licenses: int) -> dict:
        label = "缩容"
        message = f"缩容到 {slots} 槽 / {licenses} 许可证"
        try:
            if slots < 0 or licenses < 0:
                raise PoolError("容量不能为负数")
            with self._guard(kind="shrink", action=label) as conn:
                capacity = self._capacity(conn)
                used_slots, used_licenses = self._used(conn)
                if slots < used_slots or licenses < used_licenses:
                    raise PoolError(
                        f"缩容不能低于当前占用：占用 {used_slots} 槽 / "
                        f"{used_licenses} 许可证，目标 {slots} / {licenses}"
                    )
                if slots > capacity.slots or licenses > capacity.licenses:
                    raise PoolError("缩容目标不能大于当前容量")
                active = self._builds(conn)
                prospective_capacity = Capacity(slots=slots, licenses=licenses)
                if find_completion_order(prospective_capacity, active) is None:
                    raise self._unsafe_error(prospective_capacity, active)
                conn.execute(
                    "UPDATE pool SET slots = ?, licenses = ? WHERE id = 1",
                    (slots, licenses),
                )
                self._record(
                    conn,
                    "shrink",
                    message,
                    True,
                    find_completion_order(
                        prospective_capacity, self._builds(conn)
                    ),
                )
        except PoolError as exc:
            raise self._prefixed(label, exc) from exc
        return self.snapshot()

    def finish(self, build_id: int) -> dict:
        label = f"构建 #{build_id} 完工"
        try:
            with self._guard(kind="finish", action=label) as conn:
                row = conn.execute(
                    "SELECT * FROM builds WHERE id = ?", (build_id,)
                ).fetchone()
                if row is None:
                    raise PoolError("构建不存在")
                if row["status"] != "running":
                    raise PoolError("构建已经完工")
                conn.execute(
                    "UPDATE builds SET alloc_slots = 0, alloc_licenses = 0, "
                    "status = 'finished', finished_at = ? WHERE id = ?",
                    (_now(), build_id),
                )
                self._record(
                    conn,
                    "finish",
                    f"{row['name']} 完工，归还 {row['alloc_slots']} 槽 / "
                    f"{row['alloc_licenses']} 许可证",
                    True,
                    find_completion_order(
                        self._capacity(conn), self._builds(conn)
                    ),
                )
        except PoolError as exc:
            raise self._prefixed(label, exc) from exc
        return self.snapshot()


    # ---------------------------------------------------------------- demo

    def seed_if_empty(self) -> bool:
        """Seed the canned demo only when the pool has never been touched.

        The check and the write happen under one ``BEGIN IMMEDIATE`` lock, so
        two gunicorn workers starting together cannot both seed (which would
        duplicate the sample builds).
        """
        with self._transaction() as conn:
            touched = conn.execute(
                "SELECT (SELECT COUNT(*) FROM builds) + "
                "(SELECT COUNT(*) FROM events) AS n"
            ).fetchone()["n"]
            if touched:
                return False
            self._write_sample(conn)
        return True

    def seed_sample(self) -> dict:
        """Reset to the canned demo: safe state, three running builds."""
        with self._transaction() as conn:
            self._write_sample(conn)
        return self.snapshot()

    def _write_sample(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM builds")
        conn.execute("DELETE FROM events")
        # Restart build ids at 1 so the demo page is reproducible.
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name IN ('builds', 'events')"
        )
        conn.execute(
            "UPDATE pool SET slots = ?, licenses = ? WHERE id = 1",
            (DEFAULT_CAPACITY.slots, DEFAULT_CAPACITY.licenses),
        )
        for name, ps, pl, ass, asl in SAMPLE_BUILDS:
            conn.execute(
                "INSERT INTO builds (name, peak_slots, peak_licenses, "
                "alloc_slots, alloc_licenses, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'running', ?)",
                (name, ps, pl, ass, asl, _now()),
            )
        order = find_completion_order(self._capacity(conn), self._builds(conn))
        if order is None:
            raise RuntimeError("sample data must be safe")
        self._record(
            conn,
            "seed",
            "载入样例：3 个在跑构建，容量 8 槽 / 6 许可证",
            True,
            order,
        )
