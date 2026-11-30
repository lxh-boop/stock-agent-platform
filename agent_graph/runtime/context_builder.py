"""Bounded, same-owner conversation context; no automatic long-term memory."""
from __future__ import annotations

import json
import re
from typing import Any

_SECRET = re.compile(r"(?i)(?:api[_ -]?key|password|authorization|secret|token|密码)\s*[:=：]\s*[^\s,;，；]+|(?:sk-[A-Za-z0-9_-]{10,})")
MAX_HISTORY_CHARS = 4800


def history_text(rows: list[dict], *, user_id: str, session_id: str, query: str) -> str:
    eligible = [r for r in rows if str(r.get("user_id")) == user_id
                and str(r.get("conversation_id")) == session_id
                and r.get("role") in {"user", "assistant"}]
    # React app persists the current user message before submitting agent.run.
    if eligible and eligible[-1].get("role") == "user" and str(eligible[-1].get("content") or "").strip() == query.strip():
        eligible.pop()
    result = []
    left = MAX_HISTORY_CHARS
    for r in reversed(eligible[-8:]):
        content = _SECRET.sub("[REDACTED]", str(r.get("content") or ""))[-min(left, 1000):]
        if not content or left <= 0:
            break
        result.append({"role": r["role"], "content": content})
        left -= len(content)
    return json.dumps(list(reversed(result)), ensure_ascii=False) if result else ""


def load_history(repo: Any, *, user_id: str, session_id: str, query: str) -> str:
    if not session_id or not user_id:
        return ""
    conversation = repo.get_conversation(session_id) or {}
    if str(conversation.get("user_id")) != user_id or conversation.get("status", "active") != "active":
        return ""
    rows = repo.list_recent_messages(session_id, user_id=user_id, limit=9)
    return history_text(rows, user_id=user_id, session_id=session_id, query=query)
