"""Small CLI helpers for local drills and self-checks.

Usage:
    python -m build_pool.cli demo     # print the seeded state + order
    python -m build_pool.cli walk     # walk the reported order to completion
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from .safety import Build, Capacity, find_completion_order
from .store import PoolError, Store


def _fmt_order(order: list[dict] | None) -> str:
    if order is None:
        return "  <无可行完成顺序>"
    if not order:
        return "  <无在跑构建>"
    lines = []
    for step in order:
        lines.append(
            f"  {step['step']}. {step['name']} 领 {(step['need_slots'], step['need_licenses'])}"
            f" 后完工归还 {(step['frees_slots'], step['frees_licenses'])}"
            f"（当时空闲 {step['available_slots']}/{step['available_licenses']}）"
        )
    return "\n".join(lines)


def cmd_demo(path: str) -> int:
    store = Store(path)
    state = store.seed_sample()
    print(f"容量 {state['capacity']}  占用 {state['used']}  安全={state['safe']}")
    print("完成顺序：")
    print(_fmt_order(state["order"]))
    return 0


def cmd_walk(path: str) -> int:
    store = Store(path)
    state = store.seed_sample()
    print("初始完成顺序：")
    print(_fmt_order(state["order"]))
    steps = list(state["order"] or [])
    for step in steps:
        if step["need_slots"] or step["need_licenses"]:
            store.acquire(step["id"], step["need_slots"], step["need_licenses"])
        state = store.finish(step["id"])
        print(
            f"完工 {step['name']} -> 占用 {state['used']} 安全={state['safe']}"
        )
    running = [b for b in state["builds"] if b["status"] == "running"]
    print(f"剩余在跑 {len(running)} 个；占用 {state['used']}")
    return 0 if not running and state["used"] == {"slots": 0, "licenses": 0} else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="build_pool.cli")
    parser.add_argument(
        "command", choices=["demo", "walk"], help="what to do"
    )
    parser.add_argument(
        "--db",
        default=None,
        help="sqlite path (default: a temporary file, so the drill leaves no trace)",
    )
    args = parser.parse_args(argv)

    if args.db:
        path = args.db
    else:
        tmpdir = tempfile.mkdtemp(prefix="build-pool-cli-")
        path = str(Path(tmpdir) / "pool.sqlite3")

    try:
        if args.command == "demo":
            return cmd_demo(path)
        return cmd_walk(path)
    except PoolError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
