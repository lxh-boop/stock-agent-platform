"""Offline per-node feedback and task-owner binding; no provider calls."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from agent_graph.runtime.harness import HarnessMiddleware
from agent_graph.runtime.node_events import NodeEvents


@pytest.fixture
def node_sink(monkeypatch):
    import server.task_runtime.store as module
    monkeypatch.setenv('STOCK_AGENT_TASK_ID', 'offline-task')
    store = Mock()
    store.get.return_value = {'owner_id': 'alice', 'session_id': 'chat', 'task_type': 'agent.run'}
    monkeypatch.setattr(module, 'TaskStore', lambda: store)
    sink = NodeEvents(user_id='alice', session_id='chat', run_id='run')
    return sink, store


def test_node_events_bind_to_task_owner(node_sink):
    sink, store = node_sink
    store.get.return_value['owner_id'] = 'bob'
    sink.start('model', '模型分析')
    store.add_event.assert_not_called()


def test_model_completion_is_emitted_before_next_node(node_sink):
    sink, store = node_sink
    tracer = SimpleNamespace(nodes=sink, record_model_call=Mock())
    middleware = HarnessMiddleware({'_tracer': tracer}, telemetry_only=True, dynamic=False)
    request = SimpleNamespace(state={'messages': []}, tools=[], model=SimpleNamespace(model_name='offline'))
    request.override = lambda **_: request
    def handler(_):
        assert store.add_event.call_args.args[2]['status'] == 'running'
        return SimpleNamespace(result=[AIMessage(content='fixture, never sent to SSE')])
    middleware.wrap_model_call(request, handler)
    events = [call.args[2] for call in store.add_event.call_args_list]
    assert [event['status'] for event in events] == ['running', 'succeeded']
    assert events[0]['node_id'] == events[1]['node_id']
    assert 'fixture, never sent' not in repr(events)


def test_failed_tool_reports_end_without_arguments_or_content(node_sink):
    sink, store = node_sink
    tracer = SimpleNamespace(nodes=sink, record_live_tool=Mock())
    middleware = HarnessMiddleware({'_tracer': tracer, 'user_id': 'alice'})
    request = SimpleNamespace(tool_call={'id': 'call1', 'name': 'ranking_get_latest',
                                        'args': {'private': 'do-not-stream'}})
    message = ToolMessage(content='{"success":false,"errors":["private-error"]}', tool_call_id='call1')
    middleware.wrap_tool_call(request, lambda _: message)
    events = [call.args[2] for call in store.add_event.call_args_list]
    assert [event['status'] for event in events] == ['running', 'failed']
    assert all(value not in repr(events) for value in ('do-not-stream', 'private-error'))


def test_telemetry_failure_does_not_retry_tool(node_sink):
    sink, store = node_sink
    store.add_event.side_effect = RuntimeError('offline storage unavailable')
    handler = Mock(return_value=ToolMessage(content='{"success":true}', tool_call_id='call1'))
    middleware = HarnessMiddleware({'_tracer': SimpleNamespace(nodes=sink, record_live_tool=Mock()), 'user_id': 'alice'})
    middleware.wrap_tool_call(SimpleNamespace(tool_call={'id': 'call1', 'name': 'test_tool', 'args': {}}), handler)
    handler.assert_called_once()
