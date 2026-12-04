from concurrent.futures import ThreadPoolExecutor

import pytest

from database.repositories.agent_repository import AgentRepository


def test_history_order_bounds_and_message_retries(isolated_postgres_schema):
    repo = AgentRepository()
    first = dict(user_id="alice", conversation_id="one", message_id="a",
                 created_at="2026-01-01", role="user", content="original")
    for ident, role, changes in (
        ("b", "assistant", {}), ("a", "user", {}), ("c", "system", {}),
        ("d", "user", {}), ("e", "assistant", {}), ("foreign", "user", {"user_id": "bob"}),
        ("other", "user", {"conversation_id": "two"}),
    ):
        repo.upsert_message({**first, "message_id": ident, "role": role, **changes})

    retried = repo.upsert_message({**first, "created_at": "2026-02-01", "metadata": {"retry": True}})
    assert retried["created_at"] == first["created_at"]
    with pytest.raises(ValueError, match="message_id_conflict"):
        repo.upsert_message({**first, "content": "overwritten"})
    with pytest.raises(ValueError, match="message_id_conflict"):
        repo.upsert_message({**first, "user_id": "bob"})
    rows = repo.list_history_messages("alice", "one", before_message_id="d")
    assert [(row["message_id"], row["content"]) for row in rows] == [("a", "original"), ("b", "original")]
    rows = repo.list_history_messages("alice", "one", after=(first["created_at"], "a"), before_message_id="d")
    assert [row["message_id"] for row in rows] == ["b"]
    for invalid in ("c", "e", "foreign", "other", "missing"):
        assert repo.list_history_messages("alice", "one", before_message_id=invalid) == []


def test_rolling_summary_compare_and_swap_and_boundary(isolated_postgres_schema):
    repo = AgentRepository()
    scope = ("alice", "rolling")
    for ident in ("m1", "m2", "m3", "m4", "m5"):
        repo.upsert_message(dict(user_id=scope[0], conversation_id=scope[1], message_id=ident,
                                 created_at="2026-01-01", role="user", content=ident))
    def save(index, prior):
        return repo.save_history_summary(
            *scope, summary_text=f"through m{index}", through=("2026-01-01", f"m{index}"),
            covered_message_count=index, expected_after=prior,
        )

    assert save(1, None)
    assert not save(2, None)
    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda i: save(i, ("2026-01-01", "m1")), [2, 3]))
    assert sorted(outcomes) == [False, True]
    winner = 2 if outcomes[0] else 3
    current = repo.get_history_summary(*scope, before_message_id="m5")
    assert current["covered_message_count"] == winner
    assert current["summary_text"] == f"through m{winner}"
    assert current["metadata_json"] == {"through_created_at": "2026-01-01", "through_message_id": f"m{winner}"}
    assert not save(1, ("2026-01-01", f"m{winner}"))
    assert repo.get_history_summary(*scope, before_message_id=f"m{winner}") is None
    assert repo.get_history_summary(*scope, before_message_id="m1") is None
    assert repo.get_history_summary(*scope, before_message_id="missing") is None
    assert repo.get_history_summary("bob", scope[1]) is None
    assert repo.get_history_summary(scope[0], "other") is None
    assert [r["content"] for r in repo.list_history_messages(*scope)] == ["m1", "m2", "m3", "m4", "m5"]
