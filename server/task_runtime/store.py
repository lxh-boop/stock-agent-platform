from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any

from core.config.service_settings import get_service_settings
from database.connection import get_connection
from database.runtime_schema import ensure_runtime_schema
from server.api.serialization import decode_transport, encode_transport
from server.task_runtime.routing import SERVICE_TASKS, service_tasks

ACTIVE_STATUSES = {"queued", "running", "cancelling"}
TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "timed_out", "interrupted"}
ADMISSION_LOCK = 817513027
# Every accepted task reserves execution capacity except a distributed research
# task still waiting in the durable queue. API-local tasks spawn immediately.
RESERVED_SLOTS = """status IN ('running','cancelling') OR
                    (status='queued' AND execution_service<>'research')"""


class ResearchQueueFull(ValueError):
    """Admission was refused before a research task was created."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class TaskStore:
    """PostgreSQL-backed task runtime store."""

    def __init__(self, *_args, **_kwargs) -> None:
        self._lock = threading.RLock()
        ensure_runtime_schema()

    def _connect(self):
        return get_connection(runtime=True)

    @staticmethod
    def _dump(value: Any) -> str:
        return json.dumps(encode_transport(value), ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _load(value: str | None) -> Any:
        if not value:
            return None
        return decode_transport(json.loads(value))

    def create(self, *, task_id: str, task_type: str, request: dict[str, Any], owner_id: str = "", session_id: str = "", metadata: dict[str, Any] | None = None, timeout_seconds: int = 99600, max_retries: int = 0, max_active: int | None = None, execution_service: str = "api") -> dict[str, Any]:
        if execution_service != "api" and task_type not in service_tasks(execution_service):
            raise ValueError("task_service_mismatch")
        queued_message = "研究任务已排队，等待执行，可在开始前取消" if execution_service == "research" else ""
        with self._connect() as conn:
            if max_active is not None:
                # Serialize quota check and insert across API/worker processes.
                # The transaction-scoped lock is released by commit/rollback.
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADMISSION_LOCK,))
                if execution_service == "research":
                    limit = get_service_settings().max_queued_research_tasks
                    waiting = conn.execute("""SELECT count(*) AS n FROM task_runs
                        WHERE execution_service='research' AND status='queued'""").fetchone()["n"]
                    if waiting >= limit:
                        raise ResearchQueueFull(f"研究任务队列已满（等待 {waiting}/{limit}），请稍后重试")
                    queued_message = f"研究任务已排队，提交时已有 {waiting} 个任务在等待。轮到后自动执行，也可取消。"
                else:
                    active = conn.execute(f"SELECT count(*) AS n FROM task_runs WHERE {RESERVED_SLOTS}").fetchone()["n"]
                    if active >= max(1, int(max_active)):
                        raise RuntimeError(f"Task concurrency limit reached: {active}/{max_active}")
            now = utc_now()
            conn.execute(
                """INSERT INTO task_runs(
                       task_id,task_type,status,owner_id,session_id,request_json,metadata_json,
                       progress,message,created_at,updated_at,timeout_seconds,max_retries,
                       attempt,cancel_requested,execution_service
                   )
                   VALUES(%s,%s,'queued',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    task_id,
                    task_type,
                    owner_id,
                    session_id,
                    self._dump(request),
                    self._dump(metadata or {}),
                    0.0,
                    queued_message,
                    now,
                    now,
                    max(1, int(timeout_seconds)),
                    max(0, int(max_retries)),
                    0,
                    0,
                    execution_service,
                ),
            )
            conn.execute("INSERT INTO task_events(task_id,event_type,data_json,created_at) VALUES(%s,%s,%s,%s)",
                         (task_id, "queued", self._dump({"message": queued_message or "任务已进入队列", "progress": 0, "execution_service": execution_service}), now))
            conn.commit()
        return self.get(task_id)

    def get(self, task_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM task_runs WHERE task_id=%s", (str(task_id),)).fetchone()
            node_rows = conn.execute(
                """SELECT sequence,task_id,event_type,data_json,created_at FROM task_events
                   WHERE task_id=%s AND event_type='node' ORDER BY sequence DESC LIMIT 512""",
                (str(task_id),)).fetchall() if row and row['task_type'] in {'agent.run', 'agent.resume'} else []
        if row is None:
            raise KeyError(f"Unknown task: {task_id}")
        item = dict(row)
        item['node_events'] = [{
            'sequence': int(event['sequence']), 'task_id': str(event['task_id']), 'event_type': 'node',
            'data': self._load(event['data_json']) or {}, 'created_at': str(event['created_at']),
        } for event in reversed(node_rows)]
        item.pop("claim_token", None)  # internal fencing credential; never return to clients
        for key in ("request_json", "metadata_json", "result_json", "error_json"):
            item[key[:-5]] = self._load(item.pop(key, None))
        item["cancel_requested"] = bool(item.get("cancel_requested"))
        item["progress"] = float(item.get("progress") or 0)
        return item

    def list(self, *, owner_id: str = "", session_id: str = "", task_type: str = "", active_only: bool = False, unacknowledged_only: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if owner_id:
            clauses.append("owner_id=%s"); params.append(owner_id)
        if session_id:
            clauses.append("session_id=%s"); params.append(session_id)
        if task_type:
            clauses.append("task_type=%s"); params.append(task_type)
        if active_only:
            clauses.append("status IN ('queued','running','cancelling')")
        if unacknowledged_only:
            clauses.append("acknowledged_at IS NULL")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        with self._connect() as conn:
            rows = conn.execute(f"SELECT task_id FROM task_runs{where} ORDER BY created_at DESC LIMIT %s", params).fetchall()
        return [self.get(str(row["task_id"])) for row in rows]

    @staticmethod
    def _worker_claim(task_id: str) -> str:
        if str(task_id) == os.getenv("STOCK_AGENT_TASK_ID"):
            return os.getenv("STOCK_TASK_CLAIM_TOKEN", "")
        return ""

    def update(self, task_id: str, *, _claim_token: str = "", **fields: Any) -> dict[str, Any]:
        allowed = {"status", "progress", "message", "started_at", "finished_at", "updated_at", "timeout_seconds", "max_retries", "attempt", "cancel_requested", "worker_pid", "acknowledged_at"}
        values: dict[str, Any] = {key: value for key, value in fields.items() if key in allowed}
        if "result" in fields: values["result_json"] = self._dump(fields["result"])
        if "error" in fields: values["error_json"] = self._dump(fields["error"])
        if "metadata" in fields: values["metadata_json"] = self._dump(fields["metadata"])
        values["updated_at"] = fields.get("updated_at") or utc_now()
        assignments = ", ".join(f'"{key}"=%s' for key in values)
        token = _claim_token or self._worker_claim(task_id)
        where = "task_id=%s"
        params = tuple(values.values()) + (str(task_id),)
        if token:
            where += " AND claim_token=%s AND status IN ('running','cancelling')"
            params += (token,)
        with self._connect() as conn:
            cursor = conn.execute(f"UPDATE task_runs SET {assignments} WHERE {where}", params)
            if token and cursor.rowcount != 1:
                raise RuntimeError("task_execution_claim_lost")
            conn.commit()
        return self.get(task_id)

    def request_cancel(self, task_id: str) -> dict[str, Any]:
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute("""UPDATE task_runs SET cancel_requested=1,
                status=CASE WHEN status='queued' AND execution_service<>'api' THEN 'cancelled' ELSE 'cancelling' END,
                finished_at=CASE WHEN status='queued' AND execution_service<>'api' THEN %s ELSE finished_at END,
                progress=CASE WHEN status='queued' AND execution_service<>'api' THEN 1 ELSE progress END,
                message=CASE WHEN status='queued' AND execution_service<>'api' THEN '排队任务已取消' ELSE '正在取消任务' END,
                updated_at=%s
                WHERE task_id=%s AND status IN ('queued','running','cancelling') RETURNING status""",
                (now, now, str(task_id))).fetchone()
            if row:
                conn.execute("INSERT INTO task_events(task_id,event_type,data_json,created_at) VALUES(%s,%s,%s,%s)",
                             (str(task_id), "cancelled" if row["status"] == "cancelled" else "cancel_requested",
                              self._dump({"message": "已收到取消请求"}), now))
            conn.commit()
        return self.get(task_id)

    def acknowledge(self, task_id: str) -> dict[str, Any]:
        return self.update(task_id, acknowledged_at=utc_now())

    def add_event(self, task_id: str, event_type: str, data: dict[str, Any] | None = None, *, _claim_token: str = "") -> dict[str, Any]:
        now = utc_now()
        with self._connect() as conn:
            token = _claim_token or self._worker_claim(task_id)
            if token:
                row = conn.execute(
                    """INSERT INTO task_events(task_id,event_type,data_json,created_at)
                       SELECT task_id,%s,%s,%s FROM task_runs WHERE task_id=%s AND claim_token=%s
                       RETURNING sequence""",
                    (str(event_type), self._dump(data or {}), now, str(task_id), token)).fetchone()
                if row is None:
                    raise RuntimeError("task_execution_claim_lost")
            else:
                row = conn.execute(
                    "INSERT INTO task_events(task_id,event_type,data_json,created_at) VALUES(%s,%s,%s,%s) RETURNING sequence",
                    (str(task_id), str(event_type), self._dump(data or {}), now),
                ).fetchone()
            conn.commit()
        sequence = int(row["sequence"])
        return {"sequence": sequence, "task_id": str(task_id), "event_type": str(event_type), "data": data or {}, "created_at": now}

    def events(self, task_id: str, *, after_sequence: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT sequence,task_id,event_type,data_json,created_at FROM task_events
                   WHERE task_id=%s AND sequence>%s ORDER BY sequence ASC LIMIT %s""",
                (str(task_id), max(0, int(after_sequence)), max(1, min(int(limit), 1000))),
            ).fetchall()
        return [{"sequence": int(row["sequence"]), "task_id": str(row["task_id"]), "event_type": str(row["event_type"]), "data": self._load(row["data_json"]) or {}, "created_at": str(row["created_at"])} for row in rows]

    def claim_queued(self, service: str, claim_token: str) -> str | None:
        """Claim a durable command once. Never replay running work after a crash."""
        types = list(service_tasks(service))
        if not claim_token:
            raise ValueError("claim_token_required")
        now = utc_now()
        with self._connect() as conn:
            if service == "research":
                limit = get_service_settings().max_concurrent_tasks
                # Claiming a waiting research task acquires its first execution
                # slot. Serialize with admissions, including immediately spawned API work.
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADMISSION_LOCK,))
                usage = conn.execute(f"""SELECT count(*) AS total,
                    count(*) FILTER (WHERE execution_service='research') AS research
                    FROM task_runs WHERE {RESERVED_SLOTS}""").fetchone()
                if usage["total"] >= limit or usage["research"] >= max(1, limit - 1):
                    return None
            row = conn.execute("""WITH next_task AS (
                   SELECT task_id FROM task_runs
                   WHERE execution_service=%s AND task_type=ANY(%s)
                     AND status='queued' AND cancel_requested=0
                   ORDER BY created_at,task_id LIMIT 1 FOR UPDATE SKIP LOCKED)
                UPDATE task_runs t SET status='running',started_at=%s,updated_at=%s,
                    message='执行服务已领取任务',claim_token=%s
                FROM next_task WHERE t.task_id=next_task.task_id RETURNING t.task_id""",
                (service, types, now, now, claim_token)).fetchone()
            if row:
                conn.execute("INSERT INTO task_events(task_id,event_type,data_json,created_at) VALUES(%s,%s,%s,%s)",
                    (row["task_id"], "claimed", self._dump({"execution_service": service}), now))
            conn.commit()
        return str(row["task_id"]) if row else None

    def owns_claim(self, task_id: str, token: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM task_runs WHERE task_id=%s AND claim_token=%s",
                               (task_id, token)).fetchone()
        return bool(row)

    def recover_interrupted(self, *, execution_service: str = "api", preserve_queued: bool = False) -> list[str]:
        if execution_service != "api" and execution_service not in SERVICE_TASKS:
            raise ValueError("invalid_execution_service")
        now = utc_now()
        states = ["running", "cancelling"] if preserve_queued else ["queued", "running", "cancelling"]
        with self._connect() as conn:
            rows = conn.execute("""UPDATE task_runs SET status='interrupted',finished_at=%s,updated_at=%s,
                       message='执行服务重启，原任务状态需核实',worker_pid=NULL,claim_token=NULL
                       WHERE execution_service=%s AND status=ANY(%s) RETURNING task_id""",
                       (now, now, execution_service, states)).fetchall()
            ids = [str(row["task_id"]) for row in rows]
            for task_id in ids:
                conn.execute("INSERT INTO task_events(task_id,event_type,data_json,created_at) VALUES(%s,%s,%s,%s)",
                             (task_id, "interrupted", self._dump({"message": "执行服务重启，未自动重放已领取任务"}), now))
            conn.commit()
        return ids
