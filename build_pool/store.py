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
import threading
import time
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
                CREATE TABLE IF NOT EXISTS finish_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    build_id INTEGER NOT NULL,
                    build_name TEXT NOT NULL,
                    peak_slots INTEGER NOT NULL CHECK (peak_slots >= 0),
                    peak_licenses INTEGER NOT NULL CHECK (peak_licenses >= 0),
                    returned_slots INTEGER NOT NULL CHECK (returned_slots >= 0),
                    returned_licenses INTEGER NOT NULL CHECK (returned_licenses >= 0),
                    status TEXT NOT NULL DEFAULT 'open',
                    finished_at TEXT NOT NULL,
                    restored_at TEXT
                );
                CREATE TABLE IF NOT EXISTS withdraw_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id INTEGER NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK (status IN ('waiting', 'restored')),
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    restored_at TEXT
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
            records = self._finish_records(conn)
            waiting = self._waiting_request(conn)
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
            "finish_records": records,
            "waiting": waiting,
        }

    @staticmethod
    def _finish_records(conn: sqlite3.Connection) -> list[dict]:
        """Withdrawable finish records for the current pool generation.

        Only records created since the last sample reload are visible: the
        reload deletes every row, so an old record id can never be reused
        against a same-numbered new build.
        """
        rows = conn.execute(
            "SELECT r.id, r.build_id, r.build_name, r.peak_slots, "
            "r.peak_licenses, r.returned_slots, r.returned_licenses, "
            "r.status, r.finished_at, r.restored_at, w.id AS request_id, "
            "w.status AS request_status, w.reason AS waiting_reason "
            "FROM finish_records r LEFT JOIN withdraw_requests w "
            "ON w.record_id = r.id ORDER BY r.id"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "build_id": r["build_id"],
                "build_name": r["build_name"],
                "peak_slots": r["peak_slots"],
                "peak_licenses": r["peak_licenses"],
                "returned_slots": r["returned_slots"],
                "returned_licenses": r["returned_licenses"],
                "status": r["status"],
                "finished_at": r["finished_at"],
                "restored_at": r["restored_at"],
                "request_id": r["request_id"],
                "request_status": r["request_status"],
                "waiting_reason": r["waiting_reason"],
            }
            for r in rows
        ]

    @staticmethod
    def _waiting_request(conn: sqlite3.Connection) -> Optional[dict]:
        row = conn.execute(
            "SELECT w.id, w.record_id, w.reason, w.created_at, w.updated_at, "
            "r.build_id, r.build_name, r.returned_slots, r.returned_licenses "
            "FROM withdraw_requests w JOIN finish_records r "
            "ON r.id = w.record_id WHERE w.status = 'waiting' "
            "ORDER BY w.id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {
            "request_id": row["id"],
            "record_id": row["record_id"],
            "build_id": row["build_id"],
            "build_name": row["build_name"],
            "returned_slots": row["returned_slots"],
            "returned_licenses": row["returned_licenses"],
            "reason": row["reason"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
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
        self.pump_restores()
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
        self.pump_restores()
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
        self.pump_restores()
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
                now = _now()
                conn.execute(
                    "UPDATE builds SET alloc_slots = 0, alloc_licenses = 0, "
                    "status = 'finished', finished_at = ? WHERE id = ?",
                    (now, build_id),
                )
                # Structured record of what this completion returned, so a
                # later withdraw can restore exactly these two amounts.
                cur = conn.execute(
                    "INSERT INTO finish_records (build_id, build_name, "
                    "peak_slots, peak_licenses, returned_slots, "
                    "returned_licenses, status, finished_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
                    (
                        row["id"],
                        row["name"],
                        row["peak_slots"],
                        row["peak_licenses"],
                        row["alloc_slots"],
                        row["alloc_licenses"],
                        now,
                    ),
                )
                record_id = cur.lastrowid
                self._record(
                    conn,
                    "finish",
                    f"{row['name']} 完工（记录 #{record_id}），归还 "
                    f"{row['alloc_slots']} 槽 / {row['alloc_licenses']} 许可证",
                    True,
                    find_completion_order(
                        self._capacity(conn), self._builds(conn)
                    ),
                )
        except PoolError as exc:
            raise self._prefixed(label, exc) from exc
        self.pump_restores()
        return self.snapshot()

    # ------------------------------------------------------------- withdraw

    @staticmethod
    def _record_row(conn: sqlite3.Connection, record_id: int):
        return conn.execute(
            "SELECT * FROM finish_records WHERE id = ?", (record_id,)
        ).fetchone()

    @staticmethod
    def _waiting_row(conn: sqlite3.Connection):
        return conn.execute(
            "SELECT * FROM withdraw_requests WHERE status = 'waiting' "
            "ORDER BY id LIMIT 1"
        ).fetchone()

    @staticmethod
    def _restore_feasibility(
        conn: sqlite3.Connection, record: sqlite3.Row
    ) -> Optional[str]:
        """Return ``None`` when the record can be restored now, else a reason.

        Restoring puts the original two amounts back on the original build
        while every other build keeps its holdings.  The result must satisfy
        the same safety rule as any other mutation: a completion order must
        still exist for all running builds.
        """
        build = conn.execute(
            "SELECT * FROM builds WHERE id = ?", (record["build_id"],)
        ).fetchone()
        if build is None:
            return (
                f"原构建 #{record['build_id']}（{record['build_name']}）"
                f"已不存在，无法恢复"
            )
        capacity = Store._capacity(conn)
        used_slots, used_licenses = Store._used(conn)
        need_s = record["returned_slots"]
        need_l = record["returned_licenses"]
        if used_slots + need_s > capacity.slots:
            return (
                f"空闲执行槽不足：恢复需要 {need_s}，当前空闲 "
                f"{capacity.slots - used_slots}（容量 {capacity.slots}）"
            )
        if used_licenses + need_l > capacity.licenses:
            return (
                f"空闲仿真许可证不足：恢复需要 {need_l}，当前空闲 "
                f"{capacity.licenses - used_licenses}（容量 {capacity.licenses}）"
            )
        # The restored build is finished right now, so it is absent from the
        # running list; add it back with the original holdings and verify the
        # whole pool still admits a completion order.
        active = Store._builds(conn)
        prospective = [
            Build(
                id=build["id"],
                name=build["name"],
                max_slots=build["peak_slots"],
                max_licenses=build["peak_licenses"],
                alloc_slots=need_s,
                alloc_licenses=need_l,
            )
        ] + [b for b in active if b.id != record["build_id"]]
        if find_completion_order(capacity, prospective) is None:
            info = diagnose_unsafe(capacity, prospective)
            stuck = "、".join(x["name"] for x in info["blocked"]) or "现有构建"
            return (
                f"恢复后不存在可行完成顺序（卡住：{stuck}；恢复后空闲 "
                f"{info['free_slots']} 槽 / {info['free_licenses']} 许可证）"
            )
        return None

    def _attempt_restore(self, conn: sqlite3.Connection, record_id: int) -> bool:
        """Try to apply one pending restore inside the open transaction.

        Returns ``True`` when the build was brought back to running with its
        original holdings; ``False`` when the condition is not met yet.
        """
        record = self._record_row(conn, record_id)
        if record is None or record["status"] != "open":
            # Stale request (e.g. reset removed the record): drop it.
            conn.execute(
                "DELETE FROM withdraw_requests WHERE record_id = ?",
                (record_id,),
            )
            return False
        request = conn.execute(
            "SELECT * FROM withdraw_requests WHERE record_id = ?",
            (record_id,),
        ).fetchone()
        if request is None or request["status"] != "waiting":
            return False
        reason = self._restore_feasibility(conn, record)
        if reason is not None:
            conn.execute(
                "UPDATE withdraw_requests SET reason = ?, updated_at = ? "
                "WHERE id = ?",
                (reason, _now(), request["id"]),
            )
            return False
        build = conn.execute(
            "SELECT * FROM builds WHERE id = ?", (record["build_id"],)
        ).fetchone()
        now = _now()
        conn.execute(
            "UPDATE builds SET alloc_slots = ?, alloc_licenses = ?, "
            "status = 'running', finished_at = NULL WHERE id = ?",
            (
                record["returned_slots"],
                record["returned_licenses"],
                record["build_id"],
            ),
        )
        conn.execute(
            "UPDATE finish_records SET status = 'restored', restored_at = ? "
            "WHERE id = ?",
            (now, record_id),
        )
        conn.execute(
            "UPDATE withdraw_requests SET status = 'restored', reason = '', "
            "updated_at = ?, restored_at = ? WHERE id = ?",
            (now, now, request["id"]),
        )
        order = find_completion_order(self._capacity(conn), self._builds(conn))
        self._record(
            conn,
            "restore",
            f"{build['name']} 的完工撤回已自动恢复：重新占用 "
            f"{record['returned_slots']} 槽 / {record['returned_licenses']} "
            f"许可证（完工记录 #{record_id}），其他构建占用不变",
            True,
            order,
        )
        return True

    def withdraw_finish(self, record_id: int) -> tuple[dict, dict]:
        """Withdraw one recorded completion.

        Returns ``(snapshot, result)`` where ``result`` describes what
        happened: an immediate restore, a registered one-deep wait, or the
        already-known state of a repeat submission (idempotent).
        """
        label = f"撤回完工记录 #{record_id}"
        result: dict = {"record_id": record_id}
        try:
            with self._guard(kind="withdraw", action=label) as conn:
                record = self._record_row(conn, record_id)
                if record is None:
                    raise PoolError(
                        "完工记录不存在（重载样例后旧记录已失效，不能用于"
                        "恢复同号的新构建）"
                    )
                existing = conn.execute(
                    "SELECT * FROM withdraw_requests WHERE record_id = ?",
                    (record_id,),
                ).fetchone()
                if existing is not None:
                    # Same completion submitted again: return its known state,
                    # never create a second request.
                    result["outcome"] = existing["status"]
                    result["duplicate"] = True
                    result["message"] = (
                        f"完工记录 #{record_id} 的撤回此前已恢复，"
                        f"重复提交只返回已有状态"
                        if existing["status"] == "restored"
                        else f"完工记录 #{record_id} 已在等待队列，"
                        f"重复提交只返回已有状态"
                    )
                    result["reason"] = existing["reason"]
                else:
                    if record["status"] == "restored":
                        raise PoolError(
                            f"完工记录 #{record_id} 已恢复，不能再次撤回"
                        )
                    build = conn.execute(
                        "SELECT * FROM builds WHERE id = ?",
                        (record["build_id"],),
                    ).fetchone()
                    if build is None or build["status"] != "finished":
                        raise PoolError(
                            f"原构建 {record['build_name']} 当前不是完工状态，"
                            f"不能按该记录恢复"
                        )
                    # The wait queue is one deep: a second blocked withdraw is
                    # refused even when its own restore would also be infeasible.
                    other = self._waiting_row(conn)
                    if other is not None:
                        raise PoolError(
                            f"等待队列最多容纳一笔，已有完工记录 #"
                            f"{other['record_id']} 在等待恢复"
                        )
                    reason = self._restore_feasibility(conn, record)
                    now = _now()
                    conn.execute(
                        "INSERT INTO withdraw_requests (record_id, status, "
                        "reason, created_at, updated_at) "
                        "VALUES (?, 'waiting', ?, ?, ?)",
                        (record_id, reason or "", now, now),
                    )
                    if reason is None:
                        self._attempt_restore(conn, record_id)
                        result["outcome"] = "restored"
                        result["duplicate"] = False
                        result["message"] = (
                            f"{record['build_name']} 的完工已撤回并立即恢复："
                            f"重新占用 {record['returned_slots']} 槽 / "
                            f"{record['returned_licenses']} 许可证"
                        )
                    else:
                        self._record(
                            conn,
                            "withdraw",
                            f"{record['build_name']} 的完工撤回暂不能恢复，"
                            f"已登记等待（记录 #{record_id}）：{reason}",
                            True,
                            find_completion_order(
                                self._capacity(conn), self._builds(conn)
                            ),
                        )
                        result["outcome"] = "waiting"
                        result["duplicate"] = False
                        result["reason"] = reason
                        result["message"] = (
                            f"暂时不能恢复，已登记等待（最多一笔，等待期间不占"
                            f"资源）：{reason}"
                        )
        except PoolError as exc:
            raise self._prefixed(label, exc) from exc
        finally:
            # Covers the idempotent early-return path as well: a repeat
            # submission also re-checks whether the wait can now proceed.
            self.pump_restores()
        return self.snapshot(), result

    def process_waiting(self) -> Optional[dict]:
        """Re-check the single pending request; restore it when feasible.

        Safe to call from any worker/thread: all writes are serialised by
        ``BEGIN IMMEDIATE`` and the restore is re-validated inside the lock.
        """
        with self._transaction() as conn:
            request = self._waiting_row(conn)
            if request is None:
                return None
            record_id = request["record_id"]
            applied = self._attempt_restore(conn, record_id)
            if not applied:
                row = conn.execute(
                    "SELECT reason FROM withdraw_requests WHERE id = ?",
                    (request["id"],),
                ).fetchone()
                return {
                    "record_id": record_id,
                    "restored": False,
                    "reason": row["reason"] if row else request["reason"],
                }
            record = self._record_row(conn, record_id)
            return {
                "record_id": record_id,
                "restored": True,
                "build_name": record["build_name"] if record else None,
            }

    def pump_restores(self) -> None:
        """Best-effort immediate re-check after a mutation commits."""
        try:
            self.process_waiting()
        except sqlite3.Error:
            # The background tick will retry; a failed pump must not mask
            # the user's already-committed action.
            pass

    def start_background_worker(self, interval: float = 1.0) -> threading.Thread:
        """Keep processing the pending request across page closes/restarts.

        The wait itself lives in SQLite; this thread only re-validates the
        condition so the restore happens even with no browser connected and
        survives a service restart because the new process starts its own
        worker over the same database file.
        """
        store = self

        def loop() -> None:
            while True:
                time.sleep(interval)
                try:
                    store.process_waiting()
                except sqlite3.Error:
                    continue
                except Exception:
                    continue

        thread = threading.Thread(
            target=loop, name="pool-restore-worker", daemon=True
        )
        thread.start()
        return thread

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
        # Reload cancels any pending wait and invalidates every old finish
        # record, so an old record id can never restore a same-numbered new
        # build.
        conn.execute("DELETE FROM withdraw_requests")
        conn.execute("DELETE FROM finish_records")
        # Restart build ids at 1 so the demo page is reproducible.
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name IN "
            "('builds', 'events', 'finish_records', 'withdraw_requests')"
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
