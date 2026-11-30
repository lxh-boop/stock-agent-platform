"""Durable task events for completed model/tool nodes, without prompts or payloads."""
from __future__ import annotations

import os
import threading
from uuid import uuid4


class NodeEvents:
    def __init__(self, *, user_id: str, session_id: str, run_id: str):
        self.user_id, self.session_id, self.run_id = user_id, session_id, run_id
        self.task_id = os.getenv('STOCK_AGENT_TASK_ID', '')
        self.store = None
        self.lock = threading.RLock()

    def emit(self, node_id: str, *, kind: str, label: str, status: str,
             duration_ms: float | None = None, message: str = '') -> None:
        if not self.task_id:
            return
        try:
            with self.lock:
                if self.store is None:
                    from server.task_runtime.store import TaskStore
                    store = TaskStore()
                    task = store.get(self.task_id)
                    if (task.get('owner_id') != self.user_id or task.get('session_id') != self.session_id
                            or task.get('task_type') not in {'agent.run', 'agent.resume'}):
                        return
                    self.store = store
                self.store.add_event(self.task_id, 'node', {
                    'node_id': node_id, 'run_id': self.run_id, 'kind': kind,
                    'label': label[:120], 'status': status, 'message': message[:200],
                    'duration_ms': round(max(0, duration_ms), 1) if duration_ms is not None else None,
                })
        except Exception:
            # A telemetry outage must not repeat a model call or a write tool.
            from agent_graph.trace import trace_event
            trace_event('agent_graph.node_event_unavailable', {}, run_id=self.run_id)

    def start(self, kind: str, label: str) -> str:
        node_id = 'node_' + uuid4().hex
        self.emit(node_id, kind=kind, label=label, status='running')
        return node_id
