"""Offline regression from stored failure shape; never calls a model provider."""
from types import SimpleNamespace
from unittest.mock import Mock
import sys

import pytest

from core.llm.failures import quota_failure
from server.task_runtime.outcomes import agent_failure_details


def test_free_quota_response_has_safe_actionable_message():
    error = RuntimeError('Error code: 403 - Free quota exhausted. use free tier only sk-never-publish')
    failure = quota_failure(error)
    assert failure['code'] == 'llm_free_quota_exhausted'
    assert failure['retryable'] is False
    assert '免费额度已用尽' in failure['message']
    assert 'sk-never-publish' not in failure['message']
    assert quota_failure(RuntimeError('403 Forbidden: model not permitted')) is None
    assert quota_failure(RuntimeError('429 rate limit exceeded')) is None


@pytest.mark.parametrize('status,success,expected', [
    ('failed', False, 'failed'), ('completed', True, 'succeeded'),
    ('waiting_for_approval', False, 'succeeded'),
])
def test_worker_preserves_result_and_marks_business_failure_without_retry(monkeypatch, status, success, expected):
    import server.task_runtime.worker as worker
    from core.user_scope import user_scope
    result = {'success': success, 'run_id': 'saved-run', 'runtime': {'status': status},
              'result': {'status': status, 'message': '模型服务的免费额度已用尽',
                         'error_type': 'llm_free_quota_exhausted'}}
    task = {'task_id': 'offline-task', 'task_type': 'agent.run', 'owner_id': 'alice',
            'status': 'queued', 'request': {}, 'execution_service': 'api', 'max_retries': 3}
    store = Mock()
    store.get.side_effect = lambda *_: dict(task)
    store.update.side_effect = lambda _, **values: task.update(values)
    execute = Mock(return_value=result)
    monkeypatch.setattr(worker, 'TaskStore', lambda: store)
    monkeypatch.setattr(worker, 'execute_task', execute)
    monkeypatch.setattr(worker.threading, 'Thread', lambda **_: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(sys, 'argv', ['worker', '--task-id', 'offline-task'])
    monkeypatch.setenv('STOCK_TASK_EXECUTION_SERVICE', 'api')
    monkeypatch.setenv('STOCK_AGENT_TASK_ID', 'offline-task')
    monkeypatch.delenv('STOCK_TASK_SECRET_B64', raising=False)
    with user_scope('alice'):
        code = worker.main()
    assert code == (1 if expected == 'failed' else 0)
    assert task['status'] == expected
    assert task['result'] == result
    execute.assert_called_once()
    events = [call.args[1] for call in store.add_event.call_args_list]
    assert events[-1] == expected
    assert 'retry' not in events
    if expected == 'failed':
        assert 'succeeded' not in events
        assert task['error']['code'] == 'llm_free_quota_exhausted'


def test_non_agent_result_and_approval_are_not_business_failures():
    assert agent_failure_details('diagnostic.sleep', {'success': False, 'runtime': {'status': 'failed'}}) is None
    assert agent_failure_details('agent.run', {'success': False, 'result': {'status': 'waiting_for_approval'}}) is None


def test_agent_formats_stored_provider_error_without_network(monkeypatch):
    import agent_graph.service as service
    tracer = Mock(run_id='offline-run')
    resources = SimpleNamespace(context={}, close=Mock())
    monkeypatch.setenv('STOCK_AGENT_DAY7_ENABLED', '0')
    monkeypatch.setattr(service, '_resolve_model', lambda *_: (None, None))
    monkeypatch.setattr(service, 'GraphRunTracer', lambda **_: tracer)
    monkeypatch.setattr(service.AgentResources, 'build', lambda **_: resources)
    monkeypatch.setattr(service, '_invoke_with_persistence',
                        Mock(side_effect=RuntimeError('Error code: 403 - Free quota exhausted.')))
    result = service.run_langgraph_agent_request('offline fixture', user_id='alice')
    assert result['success'] is False
    assert result['result']['error_type'] == 'llm_free_quota_exhausted'
    assert '免费额度已用尽' in result['answer']
    assert result['runtime']['status'] == 'failed'
    resources.close.assert_called_once()
