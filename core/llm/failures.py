"""Public quota errors derived from provider responses; no network or billing changes."""
from __future__ import annotations


def quota_failure(exc: Exception) -> dict | None:
    text = str(exc).lower()
    status = getattr(exc, 'status_code', None)
    if status not in (None, 403, 429):
        return None
    if 'free quota exhausted' in text:
        return {
            'code': 'llm_free_quota_exhausted', 'retryable': False,
            'message': '模型服务的免费额度已用尽。请到你配置的模型服务平台查看额度和计费设置，'
                       '或在系统设置中更换有可用额度的模型/API 凭据。平台不会自动开启付费或再次提交任务。',
        }
    if 'insufficient_quota' in text:
        return {
            'code': 'llm_quota_exhausted', 'retryable': False,
            'message': '模型服务额度不足。请检查所配置模型服务的余额与额度，或更换有可用额度的模型/API 凭据。'
                       '请处理额度后再提交任务。',
        }
    return None
