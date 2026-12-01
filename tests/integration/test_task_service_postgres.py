"""Real PostgreSQL queue claims, recovery and cancellation; no production DB."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from database.connection import get_connection
from server.task_runtime.store import ResearchQueueFull, TaskStore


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


@pytest.fixture
def empty_research_queue(isolated_postgres_schema, monkeypatch):
    # Capacity is global across all users. Give this test its own runtime tables
    # so unrelated integration tests cannot occupy a slot or claim a fixture.
    from database import runtime_schema
    from psycopg import sql

    schema = "queue_test_" + uuid4().hex
    with get_connection(scoped=False) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setenv("STOCK_POSTGRES_RUNTIME_SCHEMA", schema)
    monkeypatch.setattr(runtime_schema, "_READY", False)
    try:
        yield
    finally:
        with get_connection(scoped=False) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_bounded_research_backlog_and_reserved_execution(empty_research_queue, monkeypatch):
    from application.backtest_service import BacktestService
    from core.user_scope import user_scope
    from server.api import tasks as api
    from server.task_runtime.manager import TaskManager

    monkeypatch.setenv("STOCK_TASK_EXECUTION_MODE", "distributed")
    monkeypatch.setenv("STOCK_AGENT_MAX_CONCURRENT_TASKS", "3")
    monkeypatch.setenv("STOCK_RESEARCH_QUEUE_LIMIT", "8")
    manager = TaskManager()
    monkeypatch.setattr(api, "task_manager", manager)
    store = manager.store
    owners = ["backlog_" + uuid4().hex[:12] for _ in range(9)]
    requests = {owner: str(uuid4()) for owner in owners}
    spec = {"start_date": "2026-01-05", "end_date": "2026-01-08", "factors": [{"field": "KMID"}]}

    def submit(owner):
        with user_scope(owner):
            try:
                return BacktestService.submit(spec, request_id=requests[owner])
            except ResearchQueueFull:
                return None

    with ThreadPoolExecutor(max_workers=9) as pool:
        submissions = dict(zip(owners, pool.map(submit, owners)))
    accepted = [t for t in submissions.values() if t]
    assert len(accepted) == 8 and all(t["status"] == "queued" for t in accepted)
    owner = accepted[0]["owner_id"]
    assert submit(owner)["task_id"] == accepted[0]["task_id"]
    with user_scope(owner), pytest.raises(ValueError, match="排队或运行中"):
        BacktestService.submit(spec, request_id=str(uuid4()))

    # A full backlog leaves admission capacity for both critical services.
    market = manager.submit(task_type="dashboard.rolling_update", owner_id=owner)
    agent = manager.submit(task_type="agent.resume", owner_id=owner)
    assert store.claim_queued("market", "m") == market["task_id"]
    assert store.claim_queued("agent", "a") == agent["task_id"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda n: store.claim_queued("research", str(n)), range(1, 5)))
    first = min(accepted, key=lambda task: (task["created_at"], task["task_id"]))
    assert [t for t in claims if t] == [first["task_id"]]
    assert store.request_cancel(first["task_id"])["status"] == "cancelling"
    assert store.claim_queued("research", "still-full") is None
    store.update(first["task_id"], status="cancelled")
    rejected = next(owner for owner, task in submissions.items() if task is None)
    assert submit(rejected)["status"] == "queued"
    store.update(market["task_id"], status="succeeded")
    store.update(agent["task_id"], status="succeeded")
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda n: store.claim_queued("research", str(n)), range(1, 5)))
    assert len({task for task in claims if task}) == 2  # one global slot remains for other services
    assert manager.submit(task_type="agent.resume", owner_id=owner)["status"] == "queued"
