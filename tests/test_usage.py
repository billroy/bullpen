"""Tests for usage accounting helpers."""

from server.usage import (
    ACTIVE_TASK_TIME_FIELD,
    DelegationCounter,
    TASK_TIME_FIELD,
    build_usage_entry,
    build_task_time_update,
    build_usage_update,
    elapsed_task_time_ms,
    extract_codex_usage_event,
    extract_opencode_usage_event,
    extract_stream_usage_event,
    normalize_usage,
    reported_task_time_ms_value,
    task_time_ms_value,
    usage_to_legacy_tokens,
)


def test_delegation_counter_deduplicates_confirmed_children():
    claude = DelegationCounter("claude")
    claude.observe({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Agent", "id": "call"},
    ]}})
    assert claude.count == 0
    claude.observe({"type": "system", "subtype": "task_started", "task_type": "local_agent", "tool_use_id": "call"})
    claude.observe({"type": "assistant", "parent_tool_use_id": "call"})
    assert claude.count == 1

    codex = DelegationCounter("codex")
    for event_type in ("item.started", "item.completed"):
        codex.observe({"type": event_type, "item": {
            "type": "collab_tool_call", "tool": "spawn_agent", "receiver_thread_ids": ["child"],
        }})
    assert codex.count == 1

    opencode = DelegationCounter("opencode")
    opencode.observe({"type": "tool_use", "part": {
        "tool": "subagent", "state": {"metadata": {"metadata": {"sessionID": "child"}}},
    }})
    opencode.observe({"type": "background_wait", "jobs": [{"kind": "subagent", "id": "child"}]})
    opencode.observe({"type": "tool_use", "part": {
        "tool": "task", "state": {"metadata": {"sessionId": "legacy-child"}},
    }})
    assert opencode.count == 2


def test_pass_without_tokens_distinguishes_zero_from_unavailable():
    counter = DelegationCounter("codex")
    counter.observe({"type": "thread.started"})
    assert counter.count is None
    counter.observe({"type": "turn.completed"})
    assert counter.count == 0

    task = {}
    for count in (0, None):
        entry = build_usage_entry("worker", "codex", outcome="failure", delegation_count=count)
        task = build_usage_update(task, entry)
        assert task["tokens"] == 0
        assert task["tokens_by_provider_model"] == []
    observed, unavailable = task["usage"]
    assert observed["delegation_count"] == 0
    assert "delegation_count" not in unavailable


def test_normalize_claude_shaped_usage_with_cache_fields():
    usage = {
        "input_tokens": 300,
        "output_tokens": 120,
        "cache_read_input_tokens": 25,
        "cache_creation_input_tokens": 5,
    }

    normalized = normalize_usage(usage)
    assert normalized["input_tokens"] == 300
    assert normalized["output_tokens"] == 120
    assert normalized["cached_input_tokens"] == 30
    assert usage_to_legacy_tokens(normalized) == 420


def test_extract_codex_token_count_event():
    event = {
        "type": "token_count",
        "input_tokens": 110,
        "cached_input_tokens": 40,
        "output_tokens": 55,
        "reasoning_output_tokens": 15,
        "total_tokens": 220,
    }

    normalized = extract_codex_usage_event(event)
    assert normalized["input_tokens"] == 110
    assert normalized["cached_input_tokens"] == 40
    assert normalized["output_tokens"] == 55
    assert normalized["reasoning_output_tokens"] == 15
    assert normalized["total_tokens"] == 220
    assert usage_to_legacy_tokens(normalized) == 220


def test_extract_codex_token_count_event_prefers_nested_totals_without_double_count():
    event = {
        "type": "token_count",
        "info": {
            "total_token_usage": {
                "input_tokens": 120,
                "cached_input_tokens": 30,
                "output_tokens": 45,
                "reasoning_output_tokens": 10,
                "total_tokens": 205,
            },
            # Smaller per-step snapshot should not be added to totals.
            "last_token_usage": {
                "input_tokens": 0,
                "output_tokens": 2,
                "total_tokens": 2,
            },
        },
    }

    normalized = extract_codex_usage_event(event)
    assert normalized["input_tokens"] == 120
    assert normalized["cached_input_tokens"] == 30
    assert normalized["output_tokens"] == 45
    assert normalized["reasoning_output_tokens"] == 10
    assert normalized["total_tokens"] == 205
    assert usage_to_legacy_tokens(normalized) == 205


def test_extract_opencode_step_finish_usage_event():
    event = {
        "type": "step_finish",
        "part": {
            "tokens": {
                "total": 7840,
                "input": 7754,
                "output": 1,
                "reasoning": 85,
                "cache": {"write": 0, "read": 12},
            }
        },
    }

    normalized = extract_opencode_usage_event(event)
    assert normalized["input_tokens"] == 7754
    assert normalized["output_tokens"] == 1
    assert normalized["reasoning_output_tokens"] == 85
    assert normalized["cached_input_tokens"] == 12
    assert normalized["total_tokens"] == 7840


def test_extract_stream_usage_opencode_step_finish_event():
    event = {
        "type": "step_finish",
        "part": {
            "tokens": {
                "total": 100,
                "input": 80,
                "output": 10,
                "reasoning": 10,
                "cache": {"read": 5},
            }
        },
    }

    usage = extract_stream_usage_event("opencode", event)
    assert usage["input_tokens"] == 80
    assert usage["output_tokens"] == 10
    assert usage["reasoning_output_tokens"] == 10
    assert usage["cached_input_tokens"] == 5
    assert usage["total_tokens"] == 100


def test_build_usage_update_appends_entry_and_increments_tokens():
    task = {"tokens": 7, "usage": [{"source": "worker", "provider": "claude", "input_tokens": 10, "output_tokens": 3}]}
    entry = build_usage_entry(
        source="worker",
        provider="codex",
        model="gpt-5.4",
        slot=2,
        usage={"input_tokens": 20, "output_tokens": 5, "cached_input_tokens": 4},
        occurred_at="2026-04-11T12:00:00Z",
    )

    update = build_usage_update(task, entry)
    assert update["tokens"] == 32
    assert len(update["usage"]) == 2
    assert update["usage"][1]["source"] == "worker"
    assert update["usage"][1]["provider"] == "codex"
    assert update["usage"][1]["model"] == "gpt-5.4"
    assert update["usage"][1]["slot"] == 2
    assert update["usage"][1]["input_tokens"] == 20
    assert update["usage"][1]["output_tokens"] == 5
    assert update["usage"][1]["cached_input_tokens"] == 4
    assert len(update["tokens_by_provider_model"]) == 2
    claude = update["tokens_by_provider_model"][0]
    codex = update["tokens_by_provider_model"][1]
    assert claude["provider"] == "claude"
    assert claude["tokens"] == 13
    assert codex["provider"] == "codex"
    assert codex["model"] == "gpt-5.4"
    assert codex["input_tokens"] == 20
    assert codex["output_tokens"] == 5
    assert codex["cached_input_tokens"] == 4
    assert codex["tokens"] == 25


def test_build_usage_entry_records_elapsed_ms_when_available():
    entry = build_usage_entry(
        source="worker",
        provider="codex",
        usage={"input_tokens": 12, "output_tokens": 3},
        elapsed_ms=2500,
    )

    assert entry["elapsed_ms"] == 2500


def test_build_usage_update_separates_provider_and_model_totals():
    task = {
        "tokens": 0,
        "usage": [
            {"source": "worker", "provider": "codex", "model": "gpt-5.4", "input_tokens": 40, "output_tokens": 10},
            {"source": "worker", "provider": "codex", "model": "gpt-5.4-mini", "input_tokens": 20, "output_tokens": 5},
            {"source": "chat", "provider": "claude", "model": "claude-sonnet-4-6", "total_tokens": 70},
        ],
    }
    entry = build_usage_entry(
        source="worker",
        provider="codex",
        model="gpt-5.4",
        usage={"input_tokens": 15, "output_tokens": 5},
    )
    update = build_usage_update(task, entry)

    assert len(update["tokens_by_provider_model"]) == 3
    assert update["tokens_by_provider_model"][0]["provider"] == "claude"
    assert update["tokens_by_provider_model"][0]["model"] == "claude-sonnet-4-6"
    assert update["tokens_by_provider_model"][0]["total_tokens"] == 70
    assert update["tokens_by_provider_model"][0]["tokens"] == 70
    assert update["tokens_by_provider_model"][1]["provider"] == "codex"
    assert update["tokens_by_provider_model"][1]["model"] == "gpt-5.4"
    assert update["tokens_by_provider_model"][1]["input_tokens"] == 55
    assert update["tokens_by_provider_model"][1]["output_tokens"] == 15
    assert update["tokens_by_provider_model"][1]["tokens"] == 70
    assert update["tokens_by_provider_model"][2]["provider"] == "codex"
    assert update["tokens_by_provider_model"][2]["model"] == "gpt-5.4-mini"
    assert update["tokens_by_provider_model"][2]["input_tokens"] == 20
    assert update["tokens_by_provider_model"][2]["output_tokens"] == 5
    assert update["tokens_by_provider_model"][2]["tokens"] == 25


def test_build_task_time_update_accumulates_elapsed_ms_and_clears_active_marker():
    task = {
        TASK_TIME_FIELD: 1250,
        ACTIVE_TASK_TIME_FIELD: "2026-04-24T12:00:00Z",
    }

    update = build_task_time_update(task, 2750, active_started_at="")

    assert update[TASK_TIME_FIELD] == 4000
    assert update[ACTIVE_TASK_TIME_FIELD] == ""


def test_elapsed_task_time_ms_returns_non_negative_delta():
    elapsed = elapsed_task_time_ms("2026-04-24T12:00:00Z", "2026-04-24T12:00:03Z")
    assert elapsed == 3000
    assert task_time_ms_value({TASK_TIME_FIELD: elapsed}) == 3000


def test_reported_task_time_uses_persisted_value_when_present():
    task = {
        TASK_TIME_FIELD: 4500,
        "usage": [
            {"timestamp": "2026-04-24T12:00:00Z"},
            {"timestamp": "2026-04-24T12:01:00Z"},
        ],
    }
    assert reported_task_time_ms_value(task) == 4500


def test_reported_task_time_falls_back_to_usage_timestamp_span():
    task = {
        "usage": [
            {"timestamp": "2026-04-24T12:00:00Z"},
            {"timestamp": "2026-04-24T12:00:03Z"},
        ],
    }
    assert reported_task_time_ms_value(task) == 3000


def test_reported_task_time_falls_back_to_history_timestamp_span():
    task = {
        "history": [
            {"timestamp": "2026-04-24T12:00:00Z", "event": "retry"},
            {"timestamp": "2026-04-24T12:00:02Z", "event": "retry"},
        ],
    }
    assert reported_task_time_ms_value(task) == 2000


def test_extract_codex_item_completed_with_item_usage():
    """item.completed events carry per-item usage for mid-execution updates."""
    event = {
        "type": "item.completed",
        "item": {
            "type": "command_execution",
            "command": "ls",
            "usage": {
                "input_tokens": 50,
                "output_tokens": 20,
                "total_tokens": 70,
            },
        },
    }
    usage = extract_codex_usage_event(event)
    assert usage["input_tokens"] == 50
    assert usage["output_tokens"] == 20
    assert usage_to_legacy_tokens(usage) == 70


def test_extract_codex_item_completed_with_top_level_usage():
    """item.completed may carry usage at the top level instead of item."""
    event = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": "done"},
        "usage": {
            "input_tokens": 100,
            "output_tokens": 30,
        },
    }
    usage = extract_codex_usage_event(event)
    assert usage["input_tokens"] == 100
    assert usage["output_tokens"] == 30
    assert usage_to_legacy_tokens(usage) == 130


def test_extract_codex_item_completed_no_usage():
    """item.completed without usage returns empty dict."""
    event = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": "hello"},
    }
    usage = extract_codex_usage_event(event)
    assert usage == {}


def test_extract_stream_usage_claude_assistant_event():
    """Claude assistant events include message.usage for live token updates."""
    event = {
        "type": "assistant",
        "message": {
            "content": [{"type": "text", "text": "Hello"}],
            "usage": {
                "input_tokens": 200,
                "output_tokens": 50,
            },
        },
    }
    usage = extract_stream_usage_event("claude", event)
    assert usage["input_tokens"] == 200
    assert usage["output_tokens"] == 50
    assert usage_to_legacy_tokens(usage) == 250


def test_extract_stream_usage_claude_result_event():
    """Claude result events still work as before."""
    event = {
        "type": "result",
        "usage": {
            "input_tokens": 500,
            "output_tokens": 100,
        },
    }
    usage = extract_stream_usage_event("claude", event)
    assert usage["input_tokens"] == 500
    assert usage["output_tokens"] == 100


def test_extract_stream_usage_claude_ignores_unknown_events():
    """Non-assistant, non-result Claude events return empty."""
    event = {"type": "system", "data": "something"}
    usage = extract_stream_usage_event("claude", event)
    assert usage == {}
