"""Real PostgreSQL queue claims, recovery and cancellation; no production DB."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from database.connection import get_connection
from server.task_runtime.store import TaskStore


def test_claim_race_recovery_cancel_and_fencing(isolated_postgres_schema):
    store = TaskStore()
    ids = ["split_" + uuid4().hex for _ in range(3)]
    try:
        for task_id, service, kind in zip(ids, ("agent", "agent", "research"),
                                         ("agent.run", "agent.resume", "backtest.run")):
            store.create(task_id=task_id, task_type=kind, request={}, owner_id="split_test",
                         execution_service=service)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda token: store.claim_queued("research", token), ("one", "two")))
        assert claims.count(ids[2]) == 1 and claims.count(None) == 1
        store.add_event(ids[0], 'node', {'node_id': 'model-one', 'status': 'running'})
        store.add_event(ids[0], 'node', {'node_id': 'model-one', 'status': 'succeeded'})
        assert [event['data']['status'] for event in store.get(ids[0])['node_events']] == ['running', 'succeeded']
        token = ("one", "two")[claims.index(ids[2])]
        assert store.owns_claim(ids[2], token)
        assert "claim_token" not in store.get(ids[2])
        claimed = store.claim_queued("agent", "agent_claim")
        assert claimed in ids[:2]
        queued = next(task_id for task_id in ids[:2] if task_id != claimed)
        store.recover_interrupted(execution_service="api")
        assert store.get(claimed)["status"] == "running"
        assert store.get(ids[2])["status"] == "running"
        assert store.recover_interrupted(execution_service="agent", preserve_queued=True) == [claimed]
        assert store.get(claimed)["status"] == "interrupted"
        assert store.get(queued)["status"] == "queued"
        with pytest.raises(RuntimeError, match="claim_lost"):
            store.update(claimed, _claim_token="agent_claim", status="succeeded")
        assert store.request_cancel(queued)["status"] == "cancelled"
        assert store.claim_queued("agent", "unused") is None
        assert store.request_cancel(ids[2])["status"] == "cancelling"
        store.update(ids[2], _claim_token=token, status="cancelled")
        assert store.get(ids[2])["status"] == "cancelled"
    finally:
        with get_connection(runtime=True) as conn:
            conn.execute("DELETE FROM task_events WHERE task_id=ANY(%s)", (ids,))
            conn.execute("DELETE FROM task_runs WHERE task_id=ANY(%s)", (ids,))
            conn.commit()
