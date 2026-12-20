"""Tests for the low-signal capture gate (PIX: transcript junk in the brain).

The extractor matches modal verbs anywhere in a message, so without a gate every
sentence of advice the assistant writes is stored as a pending item, and every
quoted compaction header is re-captured as a memory.
"""

import pytest

from foresight.capture import (
    MemoryExtractor,
    filter_block_content,
    low_signal_reason,
    normalize_candidate,
)

JUNK = [
    # (role, content, category, expected reason substring)
    (
        "assistant",
        "[pending_items] - [2026-12-20 05:12] ) Topic overlap with the summary does NOT mean "
        "you should resume its task.",
        "pending_item",
        "transcript artifact",
    ),
    (
        "assistant",
        "love and you should get the one-time PIN prompt (session: local-abc123)",
        "pending_item",
        "second-person advice",
    ),
    (
        "assistant",
        "[session_patterns] [2026-12-20 05:50] (session: local-abc123) Hot files: .pem (4x)",
        "pattern",
        "transcript artifact",
    ),
    (
        "assistant",
        "You should verify the tunnel before exposing it to the internet.",
        "pending_item",
        "second-person advice",
    ),
    (
        "assistant",
        "You're right, and I am not going to argue the precedent.",
        "pending_item",
        "conversational filler",
    ),
    ("user", "Should we switch the whole account to that token?", "pending_item", "question"),
    ("user", "Should we?", "pending_item", "too short"),
    ("user", "go", "pending_item", "too short"),
    (
        "assistant",
        "[CONTEXT COMPACTION \u2014 REFERENCE ONLY] Earlier turns were compacted into the summary below.",
        "pending_item",
        "transcript artifact",
    ),
    ("assistant", "Hot files: .pem (4x), .service (2x)", "pattern", "transcript artifact"),
    (
        "assistant",
        "-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html",
        "tool_recipe",
        "tool output",
    ),
    (
        "assistant",
        "/home/chad/pixelated/foresight/tests/test_tenant_middleware.py:78: DeprecationWarning",
        "tool_recipe",
        "tool output",
    ),
    ("assistant", "The one real failure in my area is fixed.", "decision", "narration without an identifier"),
    (
        "assistant",
        "Baseline settles it: **10 failed / 1298 passed** on the clean worktree.",
        "tool_recipe",
        "session progress report",
    ),
    (
        "assistant",
        "Full suite is running against a throwaway Postgres 17 container.",
        "decision",
        "session progress report",
    ),
]

KEEP = [
    (
        "user",
        "Use `hermes config set memory.provider foresight` for every profile, then restart the gateway.",
        "tool_recipe",
    ),
    (
        "user",
        "CSCC grading: Blackboard Learn gradebook v1 column dueDate is UTC; convert to America/New_York.",
        "pattern",
    ),
    ("assistant", "I need to fix the socat forwarder before the connector comes up.", "pending_item"),
    ("user", "Let's use @cf/deepseek-ai/deepseek-v4.1-flash-1214 for all four profiles.", "decision"),
    ("user", "The foresight service runs as a systemd user unit on port 8764, not a system unit.", "pattern"),
]


@pytest.mark.parametrize(("role", "content", "category", "reason"), JUNK)
def test_low_signal_rejected(role: str, content: str, category: str, reason: str) -> None:
    assert reason in low_signal_reason(content, role=role, category=category)


@pytest.mark.parametrize(("role", "content", "category"), KEEP)
def test_signal_kept(role: str, content: str, category: str) -> None:
    assert low_signal_reason(content, role=role, category=category) == ""


def test_normalize_strips_session_and_timestamp() -> None:
    line = "- [2026-12-20 07:06] I need to fix the forwarder (session: local-abc123)"
    assert normalize_candidate(line) == "I need to fix the forwarder"


def test_normalize_strips_nested_capture_prefix() -> None:
    line = "[pending_items] - [2026-12-20 05:46] You're right (session: local-abc)"
    assert normalize_candidate(line) == "You're right"


def test_extractor_drops_junk_keeps_decision() -> None:
    messages = [{"role": "assistant", "content": content} for _, content, _, _ in JUNK]
    messages += [{"role": "user", "content": content} for _, content, _ in KEEP if content.startswith("Let's use")]
    kept = MemoryExtractor.extract(messages)
    assert [c.category for c in kept] == ["decision"]


def test_filter_block_content_drops_junk_keeps_headings() -> None:
    content = "\n".join(
        [
            "## Active work",
            "- [2026-12-20 05:12] You're right, and I'm not going to argue the precedent (session: local-abc)",
            "- [2026-12-20 05:47] need to find where model defaults live",
            "- [2026-12-20 06:32] love and you should get the one-time PIN prompt",
        ]
    )
    filtered = filter_block_content(content, "pending_items")
    assert "## Active work" in filtered
    assert "need to find where model defaults live" in filtered
    assert "You're right" not in filtered
    assert "one-time PIN" not in filtered


def test_filter_block_content_leaves_curated_blocks_alone() -> None:
    content = "You should always check the tunnel first.\nHot files: .pem (4x)"
    assert filter_block_content(content, "guidance") == content


def test_first_person_decision_is_not_narration() -> None:
    assert (
        low_signal_reason("We decided to use `PostgreSQL` for durable storage.", role="assistant", category="decision")
        == ""
    )


def test_rejected_occurrence_does_not_hide_a_later_candidate() -> None:
    content = "Fixed the temporary failure.\nFixed `auth.py` to enforce tenant isolation."
    kept = MemoryExtractor.extract([{"role": "assistant", "content": content}])
    decisions = [c.content for c in kept if c.category == "decision"]
    assert decisions == ["Fixed `auth.py` to enforce tenant isolation."]


def test_okay_opener_is_filler() -> None:
    assert "conversational filler" in low_signal_reason(
        "Okay, thanks.", role="assistant", category="pending_item", check_length=False
    )


def test_nested_capture_output_is_rejected_before_normalization() -> None:
    reason = low_signal_reason(
        "[auto-captured/decision] Use `PostgreSQL` for durable storage",
        role="assistant",
        category="decision",
    )
    assert "transcript artifact" in reason


def test_date_only_and_label_brackets_survive_normalization() -> None:
    assert normalize_candidate("- [2026-12-20] shipped the fix") == "[2026-12-20] shipped the fix"
    assert normalize_candidate("- [UI] Use tabs") == "[UI] Use tabs"


def test_short_command_is_a_recipe() -> None:
    assert low_signal_reason("git status", role="assistant", category="tool_recipe") == ""


def test_short_preference_survives_without_the_prose_floor() -> None:
    assert low_signal_reason("Use tabs", role="assistant", category="preference") == "too short"
    assert low_signal_reason("Use tabs", role="assistant", category="preference", check_length=False) == ""


def test_filter_block_content_applies_pending_item_rules() -> None:
    content = "## Active work\n- Should we rewrite the parser for speed?\n- need to fix the forwarder"
    filtered = filter_block_content(content, "pending_items")
    assert "Should we" not in filtered
    assert "need to fix the forwarder" in filtered


def test_filter_block_content_keeps_short_preferences() -> None:
    content = "## Preferences\n- Use tabs"
    assert filter_block_content(content, "user_preferences") == content


def test_follow_up_task_is_a_pending_item() -> None:
    assert low_signal_reason("Follow up with Alice about the release.", role="assistant", category="pending_item") == ""


def test_filter_block_content_keeps_continuation_lines() -> None:
    content = (
        "- Deploy the new authentication service\n"
        "  only after the security approval; never before.\n"
        "- Should we rewrite the parser?"
    )
    filtered = filter_block_content(content, "pending_items")
    assert "only after the security approval" in filtered
    assert "Should we" not in filtered


def test_filter_block_content_applies_pattern_rules() -> None:
    content = (
        "Full suite is running against a throwaway Postgres 17 container.\n"
        "Repeated edits to `auth.py` leave the cache cold."
    )
    filtered = filter_block_content(content, "session_patterns")
    assert "Full suite" not in filtered
    assert "Repeated edits" in filtered


def test_opening_fence_supplies_the_command() -> None:
    content = "```bash\ngit status\n```"
    kept = MemoryExtractor.extract([{"role": "assistant", "content": content}])
    assert [c.content for c in kept if c.category == "tool_recipe"] == ["git status"]


def test_closing_fence_does_not_supply_prose() -> None:
    content = "```bash\nls\n```\nThis is just a discussion of the result."
    kept = MemoryExtractor.extract([{"role": "assistant", "content": content}])
    assert all("discussion" not in candidate.content for candidate in kept)


def test_empty_fence_is_not_a_recipe() -> None:
    content = "```bash\n```"
    kept = MemoryExtractor.extract([{"role": "assistant", "content": content}])
    assert [c for c in kept if c.category == "tool_recipe"] == []


def test_filter_block_content_gates_indented_bullets() -> None:
    content = "- Deploy the service\n  - Should we rewrite the parser?"
    filtered = filter_block_content(content, "pending_items")
    assert "Should we" not in filtered


def test_filter_block_content_drops_indented_tool_output() -> None:
    content = "- Deploy the service\n  Traceback (most recent call last):\n  only after approval."
    filtered = filter_block_content(content, "pending_items")
    assert "Traceback" not in filtered
    assert "only after approval" in filtered
