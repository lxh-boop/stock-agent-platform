import json
from copy import deepcopy

from agent_graph.runtime.context_builder import load_history


def cursor(row):
    return row["created_at"], row["message_id"]


class ConversationRepo:
    def __init__(self):
        self.conversations = {"one": {"user_id": "alice", "status": "active"}}
        self.rows = []
        self.summaries = {}

    def add(self, content, role=None, *, user="alice", session="one"):
        index = len(self.rows)
        row = {
            "message_id": f"m{index:04d}",
            "created_at": f"2026-12-04T00:{index // 60:02d}:{index % 60:02d}Z",
            "user_id": user,
            "conversation_id": session,
            "role": role or ("assistant" if index % 2 else "user"),
            "content": content,
        }
        self.rows.append(row)
        return row

    def get_conversation(self, session):
        return self.conversations.get(session)

    def _before(self, user, session, message_id):
        return next((cursor(row) for row in self.rows if row["user_id"] == user
                     and row["conversation_id"] == session and row["message_id"] == message_id), None)

    def list_history_messages(self, user_id, conversation_id, *, after=None, before_message_id=None):
        before = self._before(user_id, conversation_id, before_message_id)
        return deepcopy([row for row in self.rows
                         if (row["user_id"], row["conversation_id"]) == (user_id, conversation_id)
                         and row["role"] in {"user", "assistant"}
                         and (after is None or cursor(row) > after)
                         and (before_message_id is None or (before is not None and cursor(row) < before))])

    def get_history_summary(self, user_id, conversation_id, *, before_message_id=None):
        summary = self.summaries.get((user_id, conversation_id))
        if not summary:
            return None
        meta = summary["metadata_json"]
        through = meta["through_created_at"], meta["through_message_id"]
        before = self._before(user_id, conversation_id, before_message_id)
        if before_message_id is not None and (before is None or through >= before):
            return None
        return deepcopy(summary)

    def save_history_summary(self, user_id, conversation_id, *, summary_text, through,
                             covered_message_count, expected_after):
        previous = self.summaries.get((user_id, conversation_id))
        if previous:
            meta = previous["metadata_json"]
            if expected_after != (meta["through_created_at"], meta["through_message_id"]):
                return False
        elif expected_after is not None:
            return False
        self.summaries[user_id, conversation_id] = {
            "user_id": user_id, "conversation_id": conversation_id, "summary_text": summary_text,
            "covered_message_count": covered_message_count,
            "metadata_json": {"through_created_at": through[0], "through_message_id": through[1]},
        }
        return True


class Summarizer:
    def __init__(self):
        self.calls = []

    def __call__(self, previous_summary, messages):
        self.calls.append((previous_summary, [msg["content"] for msg in messages]))
        return f"第{len(self.calls)}次摘要，确认以收盘日为准。"


def load(repo, summarize, *, warnings=None, **kwargs):
    options = {"user_id": "alice", "session_id": "one", "query": "继续分析"}
    options.update(kwargs)
    text = load_history(repo, **options, summarize=summarize, warnings=[] if warnings is None else warnings)
    return json.loads(text) if text else {"summary": "", "messages": []}


def numbered_messages(repo, count, length):
    return [repo.add(f"第{len(repo.rows):02d}条".ljust(length, "甲")) for _ in range(count)]


def public_messages(rows):
    return [{"role": row["role"], "content": row["content"]} for row in rows]


def test_exactly_2000_characters_keeps_all_ten_messages_but_2001_triggers_one_summary():
    repo, summarize = ConversationRepo(), Summarizer()
    rows = numbered_messages(repo, 10, 200)
    assert load(repo, summarize) == {"summary": "", "messages": public_messages(rows)}
    assert not summarize.calls

    rows[-1]["content"] += "尾"
    raw = deepcopy(repo.rows)
    context = load(repo, summarize)
    assert summarize.calls == [("", [row["content"] for row in rows[:6]])]
    assert context["messages"] == public_messages(rows[6:])
    assert context["summary"] == repo.summaries["alice", "one"]["summary_text"]
    assert repo.rows == raw


def test_reuses_summary_until_next_threshold_and_only_folds_in_unsummarized_messages():
    repo, summarize = ConversationRepo(), Summarizer()
    rows = numbered_messages(repo, 12, 200)
    first = load(repo, summarize)
    assert len(summarize.calls) == 1
    assert load(repo, summarize) == first
    assert len(summarize.calls) == 1

    rows.extend(numbered_messages(repo, 5, 200))
    waiting = load(repo, summarize)
    assert len(summarize.calls) == 1
    assert waiting == {"summary": first["summary"], "messages": public_messages(rows[8:])}

    rows.extend(numbered_messages(repo, 1, 200))
    second = load(repo, summarize)
    assert summarize.calls[1:] == [(first["summary"], [row["content"] for row in rows[8:14]])]
    assert second["messages"] == public_messages(rows[14:])
    saved = repo.summaries["alice", "one"]
    assert saved["covered_message_count"] == 14
    assert saved["metadata_json"]["through_message_id"] == rows[13]["message_id"]


def test_recent_message_longer_than_target_is_kept_whole():
    repo, summarize = ConversationRepo(), Summarizer()
    early = repo.add("此账户只研究沪深股票。" * 30)
    latest = repo.add("完整消息开头" + "中" * 2050 + "完整消息结尾")
    context = load(repo, summarize)
    assert context["messages"] == public_messages([latest])
    assert summarize.calls == [("", [early["content"]])]


def test_a_single_long_message_has_no_earlier_history_to_summarize():
    repo, summarize = ConversationRepo(), Summarizer()
    only = repo.add("只" * 2100)
    assert load(repo, summarize) == {"summary": "", "messages": public_messages([only])}
    assert not summarize.calls


def test_caps_the_generated_summary_and_redacts_it_before_persisting():
    repo = ConversationRepo()
    numbered_messages(repo, 12, 200)

    def verbose_summary(previous, messages):
        return "用户关注宁德时代。token=private-value " + "历史约束。" * 180

    context = load(repo, verbose_summary)
    summary = context["summary"]
    assert 300 <= len(summary) <= 400
    assert "用户关注宁德时代" in summary and "private-value" not in summary
    assert summary == repo.summaries["alice", "one"]["summary_text"]


def test_failed_summary_keeps_last_checkpoint_and_complete_tail_for_retry():
    repo, summarize = ConversationRepo(), Summarizer()
    rows = numbered_messages(repo, 12, 200)
    first = load(repo, summarize)
    saved = deepcopy(repo.summaries)
    rows.extend(numbered_messages(repo, 6, 200))
    warnings = []

    def unavailable(previous, messages):
        raise RuntimeError("summary unavailable")

    failed = load(repo, unavailable, warnings=warnings)
    assert warnings
    assert failed["summary"] == first["summary"]
    assert failed["messages"][-4:] == public_messages(rows[-4:])
    assert saved == repo.summaries
    assert load(repo, summarize)["messages"] == public_messages(rows[-4:])
    assert summarize.calls[1:] == [(first["summary"], [row["content"] for row in rows[8:14]])]


def test_partial_catchup_never_advances_checkpoint_if_a_later_batch_fails():
    repo = ConversationRepo()
    early = repo.add("开头" + "旧" * 30000 + "结尾")
    recent = repo.add("完整最近回复" + "近" * 800)
    attempts = []

    def fail_after_first_batch(previous, messages):
        attempts.append([m["content"] for m in messages])
        if len(attempts) > 1:
            raise TimeoutError
        return "部分摘要"

    warnings = []
    context = load(repo, fail_after_first_batch, warnings=warnings)
    assert warnings and len(attempts) == 2
    assert context["summary"] == "" and not repo.summaries
    assert context["messages"] == public_messages([recent])

    summarize = Summarizer()
    retried = load(repo, summarize)
    assert "".join(content for _, batch in summarize.calls for content in batch) == early["content"]
    assert retried["messages"] == public_messages([recent])
    assert repo.summaries["alice", "one"]["covered_message_count"] == 1


def test_redaction_applies_to_summary_input_and_recent_context_without_editing_originals():
    repo, summarize = ConversationRepo(), Summarizer()
    repo.add("早期约束 api_key=early-secret " + "早" * 1100)
    repo.add("后续偏好 password=tail-secret " + "末" * 1000)
    repo.add("继续分析", "user")
    originals = deepcopy(repo.rows)
    context = load(repo, summarize)
    assert "early-secret" not in str(summarize.calls)
    assert "[REDACTED]" in str(summarize.calls)
    assert "tail-secret" not in str(context)
    assert "[REDACTED]" in context["messages"][-1]["content"]
    assert all(message["content"] != "继续分析" for message in context["messages"])
    assert repo.rows == originals


def test_scopes_history_to_owner_and_current_message_even_when_query_repeats():
    repo, summarize = ConversationRepo(), Summarizer()
    first = repo.add("继续分析", "user")
    reply = repo.add("上次的回答", "assistant")
    repo.add("其他会话", "user", session="other")
    repo.add("其他用户", "user", user="bob")
    current = repo.add("继续分析", "user")
    repo.add("之后的回复", "assistant")

    context = load(repo, summarize, before_message_id=current["message_id"])
    assert context["messages"] == public_messages([first, reply])
    assert load(repo, summarize, user_id="bob")["messages"] == []
    repo.conversations["one"]["status"] = "archived"
    assert load(repo, summarize)["messages"] == []
    assert not summarize.calls


def test_legacy_request_with_empty_message_id_can_read_previous_turn():
    repo, summarize = ConversationRepo(), Summarizer()
    old = repo.add("上一轮讨论的股票是宁德时代。", "assistant")
    repo.add("继续分析", "user")
    context = load(repo, summarize, before_message_id="")
    assert context == {"summary": "", "messages": public_messages([old])}


def test_service_sends_compressed_history_to_answer_model_and_traces_both_calls(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from agent_graph import graph, service
    from agent_graph.toolbox.registry import ToolRegistry

    requests = []

    class RecordingChatModel(GenericFakeChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, *args, **kwargs):
            requests.append(messages)
            return super()._generate(messages, *args, **kwargs)

    repo = ConversationRepo()
    rows = numbered_messages(repo, 12, 200)
    current = repo.add("请接着比较上面两只股票", "user")
    repo.add("提交后才出现的消息", "assistant")
    summary = "用户要求按同一交易日比较两只股票。"
    answer = "沿用上轮选定的交易日。"
    usage = {"input_tokens": 20, "output_tokens": 8, "total_tokens": 28}
    model = RecordingChatModel(messages=iter([
        AIMessage(content=[{"type": "text", "text": summary}], usage_metadata=usage),
        AIMessage(content=answer, usage_metadata=usage),
    ]))
    tracer = Mock(run_id="context_test_run")
    tracer.recorder.repo = repo
    resources = service.AgentResources(store=None, provider=None, impact_service=None,
                                       tool_registry=ToolRegistry([]), context={"user_id": "alice"})
    monkeypatch.setenv("STOCK_AGENT_DAY7_ENABLED", "1")
    monkeypatch.setattr(service, "_resolve_model", lambda *args: (None, model))
    monkeypatch.setattr(service, "GraphRunTracer", lambda **kwargs: tracer)
    monkeypatch.setattr(service.AgentResources, "build", lambda **kwargs: resources)
    monkeypatch.setattr(service, "open_checkpointer", lambda: nullcontext(InMemorySaver()))
    monkeypatch.setattr(graph, "build_research_docs_tools", lambda warnings: [])

    response = service.run_langgraph_agent_request(
        current["content"], user_id="alice", session_id="one", before_message_id=current["message_id"],
    )

    assert response["success"] and response["answer"] == answer
    assert len(requests) == 2
    assert json.loads(requests[0][-1].content) == {"previous_summary": "", "messages": public_messages(rows[:8])}
    seed = requests[1][-1].content
    history, _ = json.JSONDecoder().raw_decode(seed.split("\n", 1)[1])
    assert history == {"summary": summary, "messages": public_messages(rows[8:])}
    assert seed.count(current["content"]) == 1 and "提交后才出现的消息" not in seed
    calls = tracer.record_model_call.call_args_list
    assert len(calls) == 2 and calls[0].kwargs["offered"] == 0
    assert all(call.kwargs["success"] and call.kwargs["usage"] == usage for call in calls)
    assert [call.args[1] for call in tracer.nodes.start.call_args_list] == ["整理会话摘要", "模型分析"]
