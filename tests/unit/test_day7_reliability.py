from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from rag.decision_time import normalize_cutoff, published_before, normalize_query
from rag.metadata_filter import metadata_matches
from rag.schemas import RagChunk, RetrievalResult
from rag.reranker import Reranker
from server.task_runtime.store import TaskStore
from server.task_runtime.manager import TaskManager


def test_date_only_cutoff_and_unknown_publish_fail_closed():
    now = datetime(2026, 6, 12, 12)
    assert normalize_cutoff("2026-06-11", now=now) == "2026-06-11 23:59:59"
    assert normalize_cutoff("2026-06-13", now=now) == "2026-06-12 12:00:00"
    assert not published_before("", "2026-06-11 15:00:00")
    assert not published_before("2026-06-11", "2026-06-11 15:00:00")
    assert not metadata_matches(RagChunk("c","n",0,"未记录日期"), {"decision_time":"2026-06-11 15:00:00"})
    with pytest.raises(ValueError):
        normalize_cutoff("invalid", now=now)


def test_query_normalization_preserves_identity():
    assert normalize_query("  000001   业绩  \n  公告 ") == "000001 业绩 公告"


def test_reranker_error_uses_existing_hybrid_fallback():
    reranker = Reranker.__new__(Reranker)
    reranker.available = True
    reranker.model = Mock()
    reranker.model.predict.side_effect = RuntimeError("model unavailable")
    rows = [RetrievalResult(chunk_id="a",news_id="n1",chunk_text="a",hybrid_score=0.8),
            RetrievalResult(chunk_id="b",news_id="n2",chunk_text="b",hybrid_score=0.2)]
    assert reranker.rerank("a", rows)[0].chunk_id == "a"
    assert reranker.last_mode == "hybrid_score_fallback"


def test_task_admission_lock_precedes_quota_check_and_insert():
    store = TaskStore.__new__(TaskStore)
    conn = MagicMock()
    store._connect = Mock(return_value=conn)
    conn.__enter__.return_value = conn
    conn.execute.return_value.fetchone.return_value = {"n": 1}
    store.add_event = Mock()
    store.get = Mock(return_value={"task_id":"t"})
    store.create(task_id="t",task_type="agent.run",request={},max_active=2)
    queries = [str(c.args[0]) for c in conn.execute.call_args_list]
    assert "pg_advisory_xact_lock" in queries[0]
    assert "count(*)" in queries[1] and "INSERT INTO task_runs" in queries[2]
    conn.execute.reset_mock()
    conn.execute.return_value.fetchone.return_value = {"n": 2}
    with pytest.raises(RuntimeError, match="concurrency limit"):
        store.create(task_id="t2",task_type="agent.run",request={},max_active=2)
    assert len(conn.execute.call_args_list) == 2


def test_spawn_failure_is_terminal_and_releases_slot(tmp_path, monkeypatch):
    import threading
    import server.task_runtime.manager as module
    manager = TaskManager.__new__(TaskManager)
    manager.store = Mock()
    manager.store.get.return_value = {"task_id":"t","status":"failed"}
    manager._lock = threading.RLock()
    manager._processes = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module,"get_service_settings",lambda: SimpleNamespace(max_concurrent_tasks=2))
    monkeypatch.setattr(module.subprocess,"Popen",Mock(side_effect=OSError("spawn failed")))
    assert manager.submit(task_type="agent.run")["status"] == "failed"
    assert manager.store.create.call_args.kwargs["max_active"] == 2
    assert manager.store.update.call_args.kwargs["status"] == "failed"
    assert not manager._processes
