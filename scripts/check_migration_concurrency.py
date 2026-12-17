#!/usr/bin/env python
"""Measure simultaneous fresh-file database startup using real spawned processes."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import multiprocessing
import queue
import sqlite3
import sys
import tempfile
from pathlib import Path

from memoratum import db


def _start(path, ready, results, worker):
    try:
        ready.wait(timeout=15)
        with contextlib.closing(db.connect(path)) as conn:
            versions = [
                row[0]
                for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")
            ]
            assert versions == list(range(1, len(db._MIGRATIONS) + 1))
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        results.put({"worker": worker, "ok": True})
    except (sqlite3.Error, RuntimeError, AssertionError) as error:
        results.put({"worker": worker, "ok": False, "error": f"{type(error).__name__}: {error}"})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    if args.runs < 1 or args.workers < 2:
        parser.error("runs must be positive and workers must be at least two")
    context = multiprocessing.get_context("spawn")
    trials = []
    with tempfile.TemporaryDirectory(prefix="memoratum-startup-") as directory:
        for run in range(args.runs):
            path = str(Path(directory) / f"fresh-{run}.db")
            ready = context.Barrier(args.workers)
            results = context.Queue()
            workers = [
                context.Process(target=_start, args=(path, ready, results, worker))
                for worker in range(args.workers)
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=30)
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
            rows = []
            for index in range(args.workers):
                try:
                    rows.append(results.get(timeout=1))
                except queue.Empty:
                    rows.append({"ok": False, "error": "worker exited without a result"})
            results.close()
            results.join_thread()
            trials.append({"run": run, "workers": rows})
    failed = sum(not all(worker["ok"] for worker in trial["workers"]) for trial in trials)
    print(
        json.dumps(
            {
                "python": sys.version,
                "sqlite": sqlite3.sqlite_version,
                "module": db.__file__,
                "module_sha256": hashlib.sha256(Path(db.__file__).read_bytes()).hexdigest(),
                "runs": args.runs,
                "workers_per_run": args.workers,
                "failed_runs": failed,
                "trials": trials,
            },
            indent=2,
        )
    )
    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
