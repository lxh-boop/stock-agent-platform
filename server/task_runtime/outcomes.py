"""Keep Agent business failures distinct from successful worker execution."""
from __future__ import annotations


def agent_failure_details(task_type: str, result) -> dict | None:
    if task_type not in {'agent.run', 'agent.resume'} or not isinstance(result, dict):
        return None
    runtime = result.get('runtime') or {}
    detail = result.get('result') or {}
    if result.get('success') is not False or (
        runtime.get('status') != 'failed' and detail.get('status') != 'failed'
    ):
        return None
    from scheduler.runtime_scheduler import _safe_scheduler_error
    return {
        'code': str(detail.get('error_type') or 'agent_run_failure'),
        'message': _safe_scheduler_error(str(detail.get('message') or result.get('answer') or 'Agent 运行失败')),
        'retryable': False,
    }
