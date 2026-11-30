"""Independent queue consumer: agent, research or market.

One supervisor per service role; a PostgreSQL session lock protects startup
recovery and selection. A task is never requeued after it is claimed. Worker
status updates are fenced by the task's claim token; this is not a guarantee of
exactly-once external side effects.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import threading
import time
from uuid import uuid4

from database.connection import get_connection
from server.task_runtime.manager import TaskManager
from server.task_runtime.routing import SERVICE_LOCKS, distributed, service_tasks
from server.task_runtime.store import TERMINAL_STATUSES, utc_now


def ready_path(role: str) -> Path:
    service_tasks(role)
    return Path("/tmp") / ("stock-executor-" + role + ".ready")


def healthy(role: str) -> bool:
    try:
        return 0 <= time.time() - ready_path(role).stat().st_mtime <= 20
    except OSError:
        return False


def run_service(role: str, *, max_workers: int = 1) -> int:
    service_tasks(role)
    if not distributed():
        raise ValueError("independent_service_requires_distributed_mode")
    max_workers = max(1, min(4, int(max_workers)))
    marker = ready_path(role)
    marker.unlink(missing_ok=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    manager = TaskManager()
    lock = get_connection(runtime=True)
    acquired = False
    active: dict[str, str] = {}
    try:
        lock.commit()
        lock.autocommit = True
        # Non-reentrant singleton guard; no recovery before ownership.
        result = lock.execute("SELECT pg_try_advisory_lock(%s) AS acquired",
                              (SERVICE_LOCKS[role],)).fetchone()
        acquired = bool(result["acquired"])
        if not acquired:
            raise RuntimeError("execution_service_already_running")
        manager.store.recover_interrupted(execution_service=role, preserve_queued=True)
        print(f"executor={role} status=ready workers={max_workers}", flush=True)
        while not stop.is_set():
            # If the singleton DB session is lost, stop all owned processes.
            lock.execute("SELECT 1")
            running = manager.active_processes()
            for task_id in list(active):
                if task_id not in running:
                    active.pop(task_id, None)
            if len(running) < max_workers:
                token = uuid4().hex
                task_id = manager.store.claim_queued(role, token)
                if task_id:
                    active[task_id] = token
                    manager.launch_claimed(task_id, role, token)
            marker.touch()
            stop.wait(1)
        return 0
    finally:
        marker.unlink(missing_ok=True)
        manager.stop_processes()
        if acquired:
            # Even on shutdown, only this service's owned claims can be ended.
            for task_id, token in active.items():
                try:
                    if manager.store.get(task_id)["status"] not in TERMINAL_STATUSES:
                        manager.store.update(task_id, _claim_token=token, status="interrupted",
                            finished_at=utc_now(), worker_pid=None, message="执行服务停止，未自动重放")
                except Exception:
                    pass
        lock.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=sorted(SERVICE_LOCKS), required=True)
    parser.add_argument("--workers", type=int, default=int(os.getenv("STOCK_EXECUTOR_WORKERS", "1")))
    parser.add_argument("--health", action="store_true")
    args = parser.parse_args()
    return int(not healthy(args.role)) if args.health else run_service(args.role, max_workers=args.workers)


if __name__ == "__main__":
    raise SystemExit(main())
