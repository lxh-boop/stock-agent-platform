"""Server-owned task destinations for the independently deployed execution services."""
from __future__ import annotations

import os

SERVICE_TASKS = {
    "agent": frozenset({"agent.run", "agent.resume"}),
    "research": frozenset({"backtest.run"}),
    "market": frozenset({"dashboard.rolling_update", "paper-trading.update",
                         "paper-trading.backfill", "paper-profile.ai-news-adjustment",
                         "paper-profile.scheduler-manual"}),
}
DESTINATION = {task: service for service, tasks in SERVICE_TASKS.items() for task in tasks}
SERVICE_LOCKS = {"agent": 918241101, "research": 918241102, "market": 918241103}


def distributed() -> bool:
    mode = os.getenv("STOCK_TASK_EXECUTION_MODE", "local").strip().lower()
    if mode not in {"local", "distributed"}:
        raise ValueError("invalid_task_execution_mode")
    return mode == "distributed"


def execution_service_for(task_type: str) -> str:
    return DESTINATION.get(task_type, "api") if distributed() else "api"


def service_tasks(service: str) -> tuple[str, ...]:
    if service not in SERVICE_TASKS:
        raise ValueError("invalid_execution_service")
    return tuple(sorted(SERVICE_TASKS[service]))
