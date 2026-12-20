"""Context estimation, compaction and the read-only text projection."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from ipc_sdk import Message, estimate_text_tokens

from backend.agent import context
from backend.agent.compaction import (
    deterministic_summary,
    empty_summary,
    fit_history,
    is_empty,
    normalize_summary,
    summarize,
)
from backend.agent.context import (
    calibrate,
    compacted_history,
    estimate_tokens,
    infer_context_limit,
    should_compact,
    summary_message,
)
from backend.text_sdk import legacy_text


def test_cjk_and_ascii_text_are_estimated_at_different_densities():
    """Equal byte counts are not equal token counts."""
    cjk = "这是一段中文测试文本" * 20
    ascii_text = "this is an english sentence" * 20
    assert estimate_text_tokens(cjk) > 0
    assert estimate_text_tokens(ascii_text) > 0
    assert (estimate_text_tokens(cjk) / len(cjk)) > (
        estimate_text_tokens(ascii_text) / len(ascii_text)
    )


def test_message_overhead_is_counted_so_many_small_turns_are_not_free():
    one = [{"role": "user", "content": "hi"}]
    many = [{"role": "user", "content": "hi"} for _ in range(50)]
    assert estimate_tokens(many) > estimate_tokens(one) * 40


def test_tool_calls_and_ids_are_included_in_the_estimate():
    plain = [{"role": "assistant", "content": "ok"}]
    with_calls = [
        {
            "role": "assistant",
            "content": "ok",
            "tool_calls": [
                {"id": "c1", "function": {"name": "task_sandbox_exec",
                                          "arguments": '{"command":"ls -la /workspace"}'}}
            ],
        }
    ]
    assert estimate_tokens(with_calls) > estimate_tokens(plain)


def test_content_blocks_raw_entries_and_bad_calibration_are_handled():
    baseline = estimate_tokens([{"role": "user", "content": "x"}])
    assert estimate_tokens(
        [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
    ) > 0
    assert estimate_tokens(["raw entry"]) > 0
    assert estimate_tokens([{"role": "user", "content": "x"}], calibration=None) == baseline
    assert estimate_tokens([{"role": "user", "content": "x"}], calibration=-2) == baseline
    assert estimate_tokens([{"role": "user", "content": "x"}], calibration="bad") == baseline


def test_calibration_converges_towards_the_reported_prompt_tokens():
    """Repeated real observations should pull the estimate onto the tokenizer."""
    ratio = 1.0
    for _ in range(25):
        ratio = calibrate(ratio, 1_000, 1_500)
    assert 1.4 <= ratio <= 1.5

    for _ in range(40):
        ratio = calibrate(ratio, 1_000, 800)
    assert 0.8 <= ratio <= 0.85


def test_calibration_ignores_missing_or_nonsense_usage():
    assert calibrate(1.2, 1_000, None) == 1.2
    assert calibrate(1.2, 1_000, 0) == 1.2
    assert calibrate(1.2, 0, 900) == 1.2


def test_calibration_is_clamped_against_a_single_anomalous_response():
    assert calibrate(1.0, 10, 10_000_000) <= 2.0
    assert calibrate(1.0, 10_000_000, 1) >= 0.5


def test_compaction_triggers_on_the_budget_ratio_not_at_the_hard_limit():
    messages = [{"role": "user", "content": "x" * 4_000}]
    estimate = estimate_tokens(messages)
    limit = int(estimate / 0.8)
    assert should_compact(messages, limit=limit, trigger_ratio=0.75) is True
    assert should_compact(messages, limit=estimate * 10, trigger_ratio=0.75) is False
    assert should_compact(messages, limit=0) is False


def test_calibration_shifts_the_compaction_decision():
    messages = [{"role": "user", "content": "x" * 4_000}]
    limit = int(estimate_tokens(messages) / 0.6)
    assert should_compact(messages, limit=limit, trigger_ratio=0.75) is False
    assert should_compact(
        messages, limit=limit, trigger_ratio=0.75, calibration=1.8
    ) is True


def test_unknown_model_infers_no_limit_rather_than_guessing_one():
    """A guessed-low window silently discards evidence; 0 just leaves it off."""
    assert infer_context_limit(None) == 0
    assert infer_context_limit({}) == 0
    assert infer_context_limit({"model": "some-internal-model-v3"}) == 0
    assert infer_context_limit("") == 0


def test_known_models_infer_a_window_minus_the_output_reserve():
    opus = infer_context_limit({"model": "claude-opus-4-8"})
    assert 150_000 < opus <= 180_000
    assert infer_context_limit(
        {"model": "claude-opus-4-8"}, max_output_tokens=32_768
    ) == opus - 32_768


def test_model_name_is_matched_through_gateway_prefixes_and_longest_marker():
    assert infer_context_limit({"model": "anthropic/claude-opus-5"}) == (
        infer_context_limit({"model": "claude-opus-5"})
    )
    assert infer_context_limit({"model": "claude-opus-5"}) > infer_context_limit(
        {"model": "claude-opus-4-8"}
    )
    class Config:
        model = "gpt-5.5"

    assert infer_context_limit(Config()) > 0


def test_an_output_budget_larger_than_the_window_does_not_produce_a_negative_limit():
    limit = infer_context_limit({"model": "gpt-4o"}, max_output_tokens=500_000)
    assert limit > 0


def test_structured_summary_is_normalized_and_junk_is_dropped():
    summary = normalize_summary(
        {
            "verified_facts": [{"claim": "/admin reachable", "evidence": "curl -i"}],
            "failed_paths": {"approach": "sqli", "do_not_retry": True},
            "nonsense": "ignored",
        }
    )
    assert summary["verified_facts"][0]["claim"] == "/admin reachable"
    assert summary["failed_paths"] == [{"approach": "sqli", "do_not_retry": True}]
    assert "nonsense" not in summary
    assert set(summary) == set(empty_summary())
    assert is_empty(empty_summary()) is True
    assert is_empty(summary) is False


def test_injected_summary_tells_the_model_not_to_retry_failed_paths():
    summary = {
        "verified_facts": [{"claim": "flag is not in /etc", "evidence": "grep -r"}],
        "failed_paths": [
            {"approach": "sql injection on /login", "why_failed": "prepared statements",
             "do_not_retry": True}
        ],
        "key_offsets": [{"file": "bin/chal", "offset": "0x401f20", "meaning": "win()"}],
    }
    message = summary_message(summary)
    assert message["role"] == "user"
    assert "do not redo the work" in message["content"]
    assert "do_not_retry" in message["content"]
    assert "0x401f20" in message["content"]

    projection = compacted_history(
        {"summary": summary, "messages": [{"role": "user", "content": "tail"}]}
    )
    assert projection[0] == message
    assert projection[1] == {"role": "user", "content": "tail"}


def test_summary_projection_accepts_structured_and_legacy_summaries():
    structured = summary_message({"failed_paths": [{"approach": "sqli", "do_not_retry": True}]})
    assert "do_not_retry" in structured["content"]
    assert summary_message("plain text")["content"].endswith("plain text")
    assert summary_message("") is None
    assert summary_message({}) is None
    assert compacted_history({"summary": "", "messages": [{"role": "user", "content": "t"}]}) == [
        {"role": "user", "content": "t"}
    ]


def test_semantic_summarize_uses_the_model_response_when_it_is_usable():
    messages = [{"role": "user", "content": "start"}]
    messages += [
        {"role": "assistant", "content": f"step {index}"} for index in range(30)
    ]
    expected = {
        "verified_facts": [{"claim": "port 8080 is a Flask app", "evidence": "curl -I"}],
        "failed_paths": [],
        "open_questions": ["is the upload path filtered?"],
        "artifacts": [],
        "key_offsets": [],
        "next_hypotheses": ["try SSTI on the name field"],
    }
    seen: dict = {}

    def request(prompt, dropped):
        seen["prompt"] = prompt
        seen["dropped"] = dropped
        return "Here you go:\n```json\n" + json.dumps(expected) + "\n```"

    summary, retained = summarize(messages, request=request, keep_recent=4)

    assert summary["verified_facts"] == expected["verified_facts"]
    assert summary["next_hypotheses"] == expected["next_hypotheses"]
    assert "do_not_retry" in seen["prompt"]
    assert len(retained) < len(messages)
    assert retained[0] == {"role": "user", "content": "start"}


def test_semantic_summarize_falls_back_when_the_model_call_fails():
    messages = [{"role": "user", "content": "start"}]
    messages += [
        {
            "role": "assistant",
            "content": "working",
            "tool_calls": [{"id": f"c{index}", "function": {"name": "member_action"}}],
        }
        for index in range(30)
    ]

    def failing(prompt, dropped):
        raise RuntimeError("summarizer endpoint is down")

    summary, retained = summarize(messages, request=failing, keep_recent=4)

    assert "member_action" in summary["verified_facts"][0]["claim"]
    assert retained[0] == {"role": "user", "content": "start"}


def test_semantic_summarize_falls_back_on_an_empty_or_unparseable_reply():
    messages = [{"role": "user", "content": "start"}]
    messages += [{"role": "assistant", "content": "step"} for _ in range(20)]

    for reply in ("", "I could not summarize that.", "{}"):
        summary, retained = summarize(
            messages, request=lambda *_args, reply=reply, **_kwargs: reply, keep_recent=4
        )
        assert summary["open_questions"], reply
        assert retained


def test_summarize_skips_the_model_without_dropped_messages_and_reports_degradation():
    calls = []
    _summary, retained = summarize(
        [{"role": "user", "content": "only"}],
        request=lambda *_args: calls.append(1),
        keep_recent=8,
    )
    assert calls == []
    assert retained == [{"role": "user", "content": "only"}]

    messages = [{"role": "user", "content": "start"}]
    messages += [{"role": "assistant", "content": f"step {index}"} for index in range(12)]
    degraded = []

    def failing(*_args):
        raise RuntimeError("summarizer down")

    summarize(messages, request=failing, keep_recent=4, on_degraded=degraded.append)
    assert degraded and "RuntimeError" in degraded[0]

    unusable = []
    summarize(
        messages, request=lambda *_args: "{}", keep_recent=4,
        on_degraded=unusable.append,
    )
    assert unusable == ["semantic summarizer returned no usable structured facts"]


def test_summarize_accepts_a_mapping_or_json_embedded_in_prose():
    messages = [{"role": "user", "content": "start"}]
    messages += [{"role": "assistant", "content": f"step {index}"} for index in range(12)]
    expected = {"verified_facts": [{"claim": "/admin is open", "evidence": "curl -i"}]}

    summary, _retained = summarize(
        messages, request=lambda *_args: expected, keep_recent=4
    )
    assert summary["verified_facts"] == expected["verified_facts"]

    prose = "Here is what I found:\n" + json.dumps(expected) + "\nThat is all."
    summary, _retained = summarize(
        messages, request=lambda *_args: prose, keep_recent=4
    )
    assert summary["verified_facts"] == expected["verified_facts"]


def test_deterministic_compaction_never_orphans_a_tool_result():
    """A tail starting with an unanswered tool result is rejected by providers."""
    messages = [{"role": "user", "content": "start"}]
    for index in range(20):
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": f"call-{index}", "function": {"name": "bash"}}],
            }
        )
        messages.append(
            {"role": "tool", "tool_call_id": f"call-{index}", "content": "output"}
        )
    _summary, retained = deterministic_summary(messages, keep_recent=5)
    tail = retained[1:]
    assert tail
    assert tail[0].get("role") != "tool"


def test_deterministic_compaction_handles_anthropic_tool_result_blocks():
    messages = [{"role": "user", "content": "start"}]
    for index in range(10):
        messages.append(
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": f"t{index}", "name": "bash",
                             "input": {}}],
            }
        )
        messages.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": f"t{index}",
                             "content": "out"}],
            }
        )
    _summary, retained = deterministic_summary(messages, keep_recent=3)
    tail = retained[1:]
    assert not any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in (tail[0].get("content") or [])
        if isinstance(tail[0].get("content"), list)
    )


def _responses_pairs(count: int, *, payload: str = "output") -> list[dict]:
    messages: list[dict] = []
    for index in range(count):
        messages.extend(
            [
                {
                    "type": "function_call",
                    "call_id": f"call-{index}",
                    "name": "bash",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": f"call-{index}",
                    "output": payload,
                },
            ]
        )
    return messages


def test_deterministic_compaction_does_not_start_responses_tail_with_orphan_output():
    messages = [{"role": "user", "content": "start"}, *_responses_pairs(20)]

    _summary, retained = deterministic_summary(messages, keep_recent=5)

    tail = retained[1:]
    assert [item["type"] for item in tail] == [
        "function_call", "function_call_output", "function_call", "function_call_output",
    ]
    assert [item["call_id"] for item in tail] == ["call-18", "call-18", "call-19", "call-19"]


def test_fit_history_cuts_responses_pairs_without_leaving_an_orphan():
    messages = [
        {"role": "user", "content": "start"},
        *_responses_pairs(8, payload="x" * 2000),
    ]

    fitted = fit_history(messages, max_bytes=16000)

    assert len(fitted) < len(messages)
    assert fitted[0] == messages[0]
    kinds = [item["type"] for item in fitted[1:]]
    assert kinds == ["function_call", "function_call_output"] * (len(kinds) // 2)
    assert kinds
    assert [item["call_id"] for item in fitted[1:3]] == ["call-1", "call-1"]



def test_deterministic_compaction_merges_prior_summaries_and_skips_junk():
    embedded = {
        "verified_facts": [{"claim": "port 22 is open", "evidence": "nmap"}],
        "open_questions": ["is 8080 filtered?"],
    }
    tool_output = {
        "process": {"artifacts": {"stdout": {"path": "/tmp/scan.txt", "sha256": "h1"}}},
        "verified_facts": [{"claim": "flag{from-artifact}", "evidence": "cat"}],
    }
    messages = [
        {"role": "user", "content": "start"},
        {"role": "user", "content": "[compacted context summary]\n" + json.dumps(embedded)},
        {"role": "assistant", "content": json.dumps(tool_output)},
        {"role": "assistant", "tool_calls": [
            3, {}, {"function": {}}, {"function": {"name": "bash"}},
        ]},
        7,
        {"role": "assistant", "content": "plain dropped text"},
        {"role": "user", "content": "recent tail"},
    ]

    summary, retained = deterministic_summary(messages, keep_recent=1)

    claims = [item["claim"] for item in summary["verified_facts"]]
    assert "port 22 is open" in claims
    assert "flag{from-artifact}" in claims
    assert any("bash" in claim for claim in claims)
    assert any(item["path"] == "/tmp/scan.txt" for item in summary["artifacts"])
    assert retained == [
        {"role": "user", "content": "start"},
        {"role": "user", "content": "recent tail"},
    ]


def test_deterministic_compaction_tolerates_a_non_message_tail_entry():
    summary, retained = deterministic_summary(["head", "junk"], keep_recent=1)
    assert retained == ["head", "junk"]
    assert is_empty(summary)


def test_empty_history_compacts_to_nothing_without_error():
    summary, retained = deterministic_summary([])
    assert retained == []
    assert is_empty(summary)


def test_fit_history_clips_fields_and_rejects_an_unshrinkable_projection():
    huge = "x" * 9_000
    messages = [
        {"role": "user", "content": huge},
        {"role": "assistant", "content": [
            {"type": "text", "text": huge}, "raw", {"type": "tool_use"},
        ]},
        {"role": "user", "content": "tail"},
    ]

    fitted = fit_history(messages, max_bytes=16_384)

    assert len(fitted) == 3
    assert len(fitted[0]["content"]) < len(huge)
    blocks = fitted[1]["content"]
    assert len(blocks[0]["text"]) < len(huge)
    assert blocks[1] == "raw"

    with pytest.raises(ValueError, match="opening context exceeds"):
        fit_history(
            [{"role": "user", "content": [
                {"type": "text", "text": "y" * 9_000} for _ in range(4)
            ]}],
            max_bytes=2_048,
        )


def test_native_estimator_is_the_only_implementation():
    assert context.estimate_text_tokens is estimate_text_tokens
    assert context.estimate_text_tokens("简体中文") == 2


def test_read_only_plain_text_projection():
    events = [
        {"kind": "user_message", "payload": {"role": "user", "content": "draft"}},
        {"kind": "provider_messages", "payload": {"messages": [
            {"role": "assistant", "content": "summary"},
            {"role": "system", "content": "unrelated"},
            {"role": "assistant", "content": [{"type": "image"}]},
        ]}},
        {"kind": "internal", "payload": {"messages": [{"role": "user", "content": "ignored"}]}},
        {"kind": "provider_messages", "payload": None},
    ]
    before = deepcopy(events)
    assert legacy_text(events) == (Message("user", "draft"), Message("assistant", "summary"))
    assert events == before


def test_sdk_source_does_not_import_application():
    sdk = Path(__file__).resolve().parents[2] / "sdk"
    roots = [sdk / "crates", sdk / "bindings" / "python" / "src", sdk / "bindings" / "python" / "python"]
    for root in roots:
        for source in root.rglob("*"):
            if source.suffix in {".rs", ".py", ".pyi", ".toml"}:
                assert "backend" not in source.read_text(encoding="utf-8"), source
