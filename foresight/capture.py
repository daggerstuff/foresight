"""
Lightweight session transcript capture pipeline for PIX-3954.

Provides add-only extraction with deterministic deduplication across five
memory categories: decision, preference, tool_recipe, pattern, pending_item.

The pipeline (CapturePipeline.run) is:
  1. SessionClassifier.should_skip — gate trivial or non-technical sessions
  2. MemoryExtractor.extract — scan user+assistant messages for category patterns
  3. DedupeEngine.check — exact content_hash match (bump) or Jaccard near-duplicate (link)
  4. Persist new UNIQUE memories; link NEAR_DUPLICATE via relationship store
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from .audit import record_secret_defense_event, secret_defense_metadata
from .client_attribution import resolve_source_tool
from .config import BANK_ID, raw_retention_enabled
from .connection_pool import get_pool
from .document_layer import content_hash as _content_hash
from .sensitivity import evaluate_secrets
from .sql_helpers import join_sql_parts, placeholders
from .tenant_context import get_current_account_id

logger = logging.getLogger("foresight_capture")

# Longest headline extracted from a transcript before it is cut short.
HEADLINE_MAX_CHARS = 240
ELLIPSIS = "..."

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class CapturedMemory:
    """A single extracted memory candidate before dedup."""

    content: str
    category: str  # decision | preference | tool_recipe | pattern | pending_item
    importance: float
    scope: str  # arc | trait | fact | session
    retention: str  # long_term | short_term
    tags: list[str] = field(default_factory=list)
    is_immutable: bool = False
    # Id of the raw_events row this candidate was derived from (MemLake provenance)
    raw_event_id: str | None = None


@dataclass
class DedupeResult:
    """Result of checking a candidate against existing memories."""

    status: str  # UNIQUE | DUPLICATE | NEAR_DUPLICATE
    existing_id: str | None = None
    similarity: float | None = None


@dataclass
class CaptureStats:
    """Summary of what the pipeline did."""

    skipped: bool = False
    skip_reason: str = ""
    candidates_found: int = 0
    stored: int = 0
    duplicates: int = 0
    near_duplicates: int = 0
    skipped_candidates: int = 0
    # (category, content) for each successfully stored candidate
    stored_items: list[tuple[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "candidates_found": self.candidates_found,
            "stored": self.stored,
            "duplicates": self.duplicates,
            "near_duplicates": self.near_duplicates,
            "skipped_candidates": self.skipped_candidates,
            "stored_items": self.stored_items,
        }


@dataclass
class ReprocessStats:
    """Summary of a raw-event reprocess run."""

    sessions_reprocessed: int = 0
    raw_events_replayed: int = 0
    memories_stored: int = 0
    duplicates: int = 0
    near_duplicates: int = 0
    skipped_sessions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessions_reprocessed": self.sessions_reprocessed,
            "raw_events_replayed": self.raw_events_replayed,
            "memories_stored": self.memories_stored,
            "duplicates": self.duplicates,
            "near_duplicates": self.near_duplicates,
            "skipped_sessions": self.skipped_sessions,
        }


@dataclass(frozen=True)
class TranscriptRef:
    """The identity of one transcript: which account, which user, which session.

    The three values are never meaningfully separate — every write in the
    capture pipeline is scoped by all of them — and they are all plain
    ``str``, so passing them as loose arguments invites a transposition that
    writes one user's memory into another user's lane.
    """

    tenant_id: str
    user_id: str
    session_id: str | None = None


@dataclass(frozen=True)
class CaptureOptions:
    """How to process a transcript, as opposed to what is being processed."""

    infer: bool = True
    instructions: str | None = None
    raw_event_ids: list[str | None] | None = None


@dataclass(frozen=True)
class ReprocessOptions:
    """The replay window and processing mode for a raw-event reprocess."""

    start_time: str | None = None
    end_time: str | None = None
    infer: bool = True
    instructions: str | None = None


# ---------------------------------------------------------------------------
# Category extraction patterns
# ---------------------------------------------------------------------------

# decision: architecture or tool choices that should be preserved as immutable arcs
_DECISION_PATTERNS = [
    re.compile(r"\blet'?s\s+use\b", re.IGNORECASE),
    re.compile(r"\bgoing\s+with\b", re.IGNORECASE),
    re.compile(r"\b(?:i'?ll|we'?ll)\s+go\s+with\b", re.IGNORECASE),
    re.compile(r"\b(?:i|we)\s+decided\s+to\b", re.IGNORECASE),
    re.compile(r"\bchose\b", re.IGNORECASE),
    re.compile(r"\bswitch\s+to\b", re.IGNORECASE),
    re.compile(r"\b(?:we|i)\s+(?:will\s+)?use\b", re.IGNORECASE),
    re.compile(r"\bmigrate\b", re.IGNORECASE),
    re.compile(r"\bmake\s+sure\b", re.IGNORECASE),
    re.compile(r"\bensure\b", re.IGNORECASE),
    re.compile(r"\bimplement(?:ed)?\b", re.IGNORECASE),
    re.compile(r"\b(?:fixed|fixing)\b", re.IGNORECASE),
    re.compile(r"\b(?:patched|patching)\b", re.IGNORECASE),
    re.compile(r"\b(?:resolved|resolving)\b", re.IGNORECASE),
    re.compile(r"\broot\s+cause\b", re.IGNORECASE),
    re.compile(r"\bconfigured\b", re.IGNORECASE),
    re.compile(r"\bupgraded\b", re.IGNORECASE),
]

# preference: user likes/dislikes that inform future interactions
_PREFERENCE_PATTERNS = [
    re.compile(r"\bi\s+(?:always|usually|generally)\s+", re.IGNORECASE),
    re.compile(r"\bi\s+prefer\b", re.IGNORECASE),
    re.compile(r"\bi\s+(?:like|love|enjoy)\b", re.IGNORECASE),
    re.compile(r"\bi\s+don'?t\s+(?:like|want|need)\b", re.IGNORECASE),
    re.compile(r"\bnever\s+use\b", re.IGNORECASE),
    re.compile(r"\balways\s+use\b", re.IGNORECASE),
    re.compile(r"\bi\s+hate\b", re.IGNORECASE),
]

# tool_recipe: commands, code blocks, problem-solution patterns
_TOOL_RECIPE_PATTERNS = [
    re.compile(r"```"),  # code blocks
    re.compile(r"\bsolved\s+it\b", re.IGNORECASE),
    re.compile(r"\bworked\s+for\s+me\b", re.IGNORECASE),
    re.compile(r"[`]\S+[`]"),  # inline code ticks
    re.compile(r"\w+\.\w+/"),  # file paths with extension
    re.compile(r"\w+:\d+:"),  # file:line references (nano style)
]

# pattern: structural similarities and reusable approaches
_PATTERN_PATTERNS = [
    re.compile(r"\bsame\s+pattern\s+as\b", re.IGNORECASE),
    re.compile(r"\bsimilar\s+approach\b", re.IGNORECASE),
    re.compile(r"\bsame\s+\w+\s+as\b", re.IGNORECASE),
    re.compile(r"\bconsistently\b", re.IGNORECASE),
    re.compile(r"\b(?:this|the\s+same)\s+pattern\b", re.IGNORECASE),
    re.compile(r"\breusable?\b", re.IGNORECASE),
]

# pending_item: follow-up tasks and action items
_PENDING_PATTERNS = [
    re.compile(r"\bTODO\b"),
    re.compile(r"\bNEED\s+TO\b"),
    re.compile(r"\bSHOULD\b"),
    re.compile(r"\bMUST\b"),
    re.compile(r"\bi\s+need\s+to\b", re.IGNORECASE),
    re.compile(r"\bwe\s+need\s+to\b", re.IGNORECASE),
    re.compile(r"\bfollow[\s-]+up\b", re.IGNORECASE),
    re.compile(r"\baction\s+item\b", re.IGNORECASE),
]

# Auto-captured decisions are the strongest signal the extractor emits.
DECISION_IMPORTANCE = 0.7

# Pattern sets for extraction (category → (patterns, extract_config))
_CATEGORY_PATTERNS: dict[str, tuple[list[re.Pattern], dict[str, Any]]] = {
    "decision": (
        _DECISION_PATTERNS,
        {
            "scope": "arc",
            "importance": DECISION_IMPORTANCE,
            "retention": "long_term",
            "tags": ["auto-captured", "decision"],
            "is_immutable": True,
        },
    ),
    "preference": (
        _PREFERENCE_PATTERNS,
        {"scope": "trait", "importance": 0.6, "retention": "long_term", "tags": ["auto-captured", "preference"]},
    ),
    "tool_recipe": (
        _TOOL_RECIPE_PATTERNS,
        {"scope": "fact", "importance": 0.5, "retention": "short_term", "tags": ["auto-captured", "tool_recipe"]},
    ),
    "pattern": (
        _PATTERN_PATTERNS,
        {"scope": "fact", "importance": 0.5, "retention": "short_term", "tags": ["auto-captured", "pattern"]},
    ),
    "pending_item": (
        _PENDING_PATTERNS,
        {"scope": "session", "importance": 0.7, "retention": "short_term", "tags": ["auto-captured", "pending"]},
    ),
}

# ---------------------------------------------------------------------------
# 1b. Low-signal gate
# ---------------------------------------------------------------------------

# Text that only exists because a transcript was quoted, compacted or already
# captured. Storing it turns the brain into a transcript archive: the extractor
# re-matches its own output and compaction boilerplate forever.
_LOW_SIGNAL_MARKERS = (
    "out-of-band user message",
    "topic overlap with the summary",
    "begin of context summary",
    "[auto-captured/",
    "[pending_items]",
    "[session_patterns]",
    "session: local-",
    "hot files:",
)

# Opening lines of chat, not statements about the work. They carry a modal verb
# often enough ("you're right, we should…") to be extracted as pending items.
_CONVERSATIONAL_FILLER = re.compile(
    r"^\s*[)\-*>\s]*(?:you'?re right|i'?m not going to|i am not going to|let me|"
    r"here'?s|sure thing|got it|okay|thanks|perfect|sounds good|will do)\b",
    re.IGNORECASE,
)

# The compaction header itself, which is quoted into the next turn's context and
# would otherwise be captured verbatim. Matched by regex because the dash between
# the two halves varies (em dash, en dash, hyphen) across compactions.
_LOW_SIGNAL_PATTERNS = (re.compile(r"context\s+compaction[^\n]{0,24}reference\s+only", re.IGNORECASE),)

# Second-person prose is the assistant talking *to* the user. It reads like a
# task ("you should get the PIN prompt") but it is advice, not a commitment.
_SECOND_PERSON_ADVICE = re.compile(
    r"\byou(?:'ll|\s+should|\s+need\s+to|\s+must|\s+can\s+now|\s+will\s+want|\s+might\s+want)\b",
    re.IGNORECASE,
)

_CODE_FENCE = re.compile(r"^[`~]{3,}[\w+.-]*$")

# Test runners, linters and tracebacks get quoted into the transcript verbatim.
# A path:line or a `-- Docs:` banner is output, not knowledge.
_TOOL_OUTPUT = re.compile(
    r"^\s*(?:--\s*Docs:|tput:|warnings\.warn|Traceback \(most recent|File \"|E\s{3}|"
    r"[\w./-]+\.py:\d+|[\w./-]+\.py::|={3,}\s|\.{5,}\s*\[\s*\d+%\])"
)

# An assistant message states durable facts about the *work*: it names a path, a
# config key, an identifier or a version. Without one of those it is narration
# about the current run ("Two runs going", "The one real failure is fixed").
_ASSISTANT_ANCHOR = re.compile(r"`|https?://|/[\w.-]+/|\bv?\d+\.\d+|\b\d{2,}\b")
# A recipe is a command, so a fenced `git status` has no identifier of its own;
# the recipe patterns already require code-shaped text. A recipe line can still
# be a progress report ("Baseline settles it: ..."), so narration applies.
_ANCHORED_CATEGORIES = frozenset({"decision", "pattern"})
_NARRATION_CATEGORIES = frozenset({"decision", "pattern", "tool_recipe"})

# Progress reports about the current run. They carry identifiers and numbers, so
# the anchor rule above lets them through, but they describe a moment that is
# already over by the time the memory is read. A first-person pronoun is not a
# progress report on its own: "We decided to use `PostgreSQL`" is a durable
# decision that happens to open with a pronoun.
_SESSION_NARRATION = re.compile(
    r"^\s*[-*\u2022]?\s*(?:two runs|three runs|full suite|"
    r"baseline|final confirmation|confirmed the run|the one real|still running|next up)\b",
    re.IGNORECASE,
)

# Below this, a candidate is a fragment ("Should we?", "go") rather than a fact.
MIN_CANDIDATE_CHARS = 20
# Recipes are commands, so the prose floor would reject `git status`.
MIN_RECIPE_CHARS = 5

# Block writers append the originating session id; keep the fact, drop the tag.
_SESSION_SUFFIX = re.compile(r"\s*\((?:session|sid)\s*:[^)]*\)\s*$", re.IGNORECASE)

# Nested capture output: a line that already carries a block label or an
# auto-captured prefix is a re-ingest of something the brain already holds.
_NESTED_BLOCK_PREFIX = re.compile(
    r"^\s*\[(?:pending_items|session_patterns|user_preferences|auto-captured/[^\]]+)\]\s*"
    r"(?:-\s*\[\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\]\s*)?",
    re.IGNORECASE,
)

# Block lines are markdown bullets stamped with the time they were written
# ("- [2026-12-20 07:06] fix the forwarder"). The stamp defeats content-hash
# dedupe, so the same fact gets stored once per capture run. Only a full
# date-and-time stamp is metadata: a bracketed label ("- [UI] ...") or a
# date-only note is content and survives; the bullet marker is formatting.
_BULLET_PREFIX = re.compile(r"^\s*[-*\u2022]\s+")
_BULLET_TIMESTAMP = re.compile(r"^\[\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\]\s*")

# A pending item has to name something to do. Without this, any sentence with a
# modal verb ("you're right, we should…") lands in the pending block.
_PENDING_ACTION = re.compile(
    r"\b(?:need|todo|fix|add|check|verify|implement|update|send|build|run|test|install|"
    r"follow[\s-]+up|migrate|review|clean|remove|delete|rename|write|draft|submit|finish|"
    r"wire|patch|deploy|configure|create|revert|commit|push|merge|investigate|waiting\s+on|"
    r"blocked\s+on|awaiting)\b",
    re.IGNORECASE,
)


def normalize_candidate(text: str) -> str:
    """Strip session suffixes and nested capture prefixes from a candidate line."""
    cleaned = _NESTED_BLOCK_PREFIX.sub("", (text or "").strip())
    cleaned = _BULLET_PREFIX.sub("", cleaned).strip()
    cleaned = _BULLET_TIMESTAMP.sub("", cleaned).strip()
    return _SESSION_SUFFIX.sub("", cleaned).strip()


def low_signal_reason(
    content: str,
    role: str = "user",
    category: str = "",
    check_length: bool = True,
    hard_only: bool = False,
) -> str:
    """Return why *content* must not become a memory, or ``""`` to keep it.

    The extractor matches modal verbs (``should``/``must``/``need to``) anywhere
    in a message, so without this gate every sentence of advice the assistant
    writes lands in the brain as a pending item.

    ``hard_only`` keeps only the checks that are junk in every context
    (transcript artifacts and tool output), which is what a continuation line
    of an accepted block item still has to pass.
    """
    raw = (content or "").strip()
    nested = _NESTED_BLOCK_PREFIX.match(raw)
    text = normalize_candidate(raw)
    lowered = text.lower()
    artifact = next((marker for marker in _LOW_SIGNAL_MARKERS if marker in lowered), "")
    pattern = next((p for p in _LOW_SIGNAL_PATTERNS if p.search(text)), None)
    min_chars = MIN_RECIPE_CHARS if category == "tool_recipe" else MIN_CANDIDATE_CHARS
    checks: list[tuple[bool, str, bool]] = [
        (check_length and len(text) < min_chars, "too short", False),
        (nested is not None, "transcript artifact (nested capture output)", True),
        (bool(artifact), f"transcript artifact ({artifact.strip()})", True),
        (pattern is not None, f"transcript artifact ({pattern.pattern[:24] if pattern else ''})", True),
        (bool(_TOOL_OUTPUT.match(text)), "tool output, not knowledge", True),
        (bool(_CONVERSATIONAL_FILLER.match(text)), "conversational filler", False),
        (
            role != "user" and category in _ANCHORED_CATEGORIES and not _ASSISTANT_ANCHOR.search(text),
            "assistant narration without an identifier",
            False,
        ),
        (
            role != "user" and category in _NARRATION_CATEGORIES and bool(_SESSION_NARRATION.match(text)),
            "session progress report",
            False,
        ),
        (role != "user" and bool(_SECOND_PERSON_ADVICE.search(text)), "second-person advice, not a commitment", False),
        (category == "pending_item" and text.endswith("?"), "question, not a commitment", False),
        (category == "pending_item" and not _PENDING_ACTION.search(text), "no action verb", False),
    ]
    return next((reason for hit, reason, hard in checks if hit and (hard or not hard_only)), "")


# Blocks the model writes prose into and that feed prompts + the memory bridge.
# Guidance and project context are excluded: they are curated, not accumulated.
_FILTERED_BLOCKS = frozenset({"pending_items", "session_patterns", "user_preferences"})

# Block labels are storage names; the capture gate speaks extractor categories,
# and the bridge uses the same mapping when it ingests these lines.
_BLOCK_GATE_CATEGORY = {
    "pending_items": "pending_item",
    "session_patterns": "pattern",
    "user_preferences": "preference",
}


def filter_block_content(content: str, label: str) -> str:
    """Drop low-signal lines from model-written block content.

    Returns *content* unchanged for blocks that are curated rather than
    accumulated. Blank lines and headings survive; junk lines do not.
    """
    if label not in _FILTERED_BLOCKS or not content:
        return content
    # Headings are block structure, not items, so they are kept without the
    # item rules.
    category = _BLOCK_GATE_CATEGORY[label]
    kept: list[str] = []
    keep_continuation = False
    for line in content.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            kept.append(line)
            keep_continuation = False
            continue
        continuation = line[:1].isspace() and keep_continuation and not _BULLET_PREFIX.match(line)
        if continuation:
            # An indented continuation belongs to the item above it: it keeps
            # the item-rule exemption, but still has to be free of transcript
            # artifacts and tool output. A dropped continuation leaves the
            # parent item open for the lines that follow it.
            reason = low_signal_reason(line, role="assistant", category=category, check_length=False, hard_only=True)
            if reason:
                logger.debug("Dropped block line from %s: %s", label, line.strip()[:80])
                continue
            kept.append(line)
            continue
        if low_signal_reason(line, role="assistant", category=category, check_length=False):
            logger.debug("Dropped block line from %s: %s", label, line.strip()[:80])
            keep_continuation = False
            continue
        kept.append(line)
        keep_continuation = True
    return "\n".join(kept).strip()


# ---------------------------------------------------------------------------
# 1. SessionClassifier
# ---------------------------------------------------------------------------


class SessionClassifier:
    """Determine whether a transcript should be skipped as trivial."""

    MIN_MESSAGES = 3
    MIN_AVG_CHARS = 40
    TECHNICAL_MARKERS = re.compile(
        r"[`{}()\[\]=><]|"
        r"/[\w.-]+/[\w.-]+|"
        r"\.\w{2,4}\b|"
        r"\b(?:install|build|test|deploy|config|api|url|http|git|npm|pip|"
        r"database|server|client|cache|query|async|await|handler|middleware|"
        r"postgres|mysql|mongodb|redis|sqlite|docker|kubernetes|ssl|tls|"
        r"class\b|def\b|function|import|export|const\b|let\b|var\b|"
        r"route|endpoint|refactor|debug|compile|migrate|"
        r"python|typescript|javascript|rust|golang|ruby)\b",
        re.IGNORECASE,
    )

    @classmethod
    def should_skip(cls, messages: list[dict]) -> tuple[bool, str]:
        """Return (skip, reason)."""
        if not messages:
            return True, "no messages"

        if len(messages) < cls.MIN_MESSAGES:
            return True, f"only {len(messages)} messages (min {cls.MIN_MESSAGES})"

        # Check for user messages
        user_msgs = [m for m in messages if m.get("role") == "user"]
        if not user_msgs:
            return True, "no user messages"

        # Average message length check
        all_text = " ".join(m.get("content", "") or "" for m in messages)
        avg_len = len(all_text.strip()) / len(messages)
        if avg_len < cls.MIN_AVG_CHARS:
            return True, f"avg message length {avg_len:.0f} chars (min {cls.MIN_AVG_CHARS})"

        # Technical marker check
        for msg in messages:
            content = msg.get("content", "") or ""
            if cls.TECHNICAL_MARKERS.search(content):
                return False, ""

        return True, "no technical content detected"


# ---------------------------------------------------------------------------
# 2. MemoryExtractor
# ---------------------------------------------------------------------------


class MemoryExtractor:
    """Extract categorized memory candidates from transcript messages."""

    @classmethod
    def extract(
        cls,
        messages: list[dict],
        instructions: str | None = None,
        raw_event_ids: list[str | None] | None = None,
    ) -> list[CapturedMemory]:
        """Scan messages and return potential memory candidates.

        ``instructions`` is accepted for API parity with the infer/instructions
        contract (PIX-4722). The current extractor is deterministic and
        regex-based, so instructions are advisory (reserved for a future
        LLM-guided extractor); they do not change extraction today.

        ``raw_event_ids`` is an optional list aligned with ``messages``; when a
        raw-events layer is being persisted, each candidate carries the id of
        the source observation so ``memory_provenance`` links can be written.
        """
        _ = instructions

        candidates: list[CapturedMemory] = []
        seen: set[str] = set()  # dedup within a single extraction pass

        for idx, msg in enumerate(messages):
            content = (msg.get("content", "") or "").strip()
            if not content:
                continue

            raw_event_id = raw_event_ids[idx] if raw_event_ids and idx < len(raw_event_ids) else None
            role = (msg.get("role") or "user").lower()
            spans = cls._line_spans(content)
            opening_fences = cls._opening_fences(content)

            for category, (patterns, config) in _CATEGORY_PATTERNS.items():
                matched = False
                for pattern in patterns:
                    # A rejected first occurrence must not hide a valid later one:
                    # "Fixed the temporary failure.\nFixed `auth.py` to enforce
                    # tenant isolation." keeps the second line.
                    for match in pattern.finditer(content):
                        # Use the matching line as candidate content (first sentence / line)
                        raw_line = cls._extract_line(content, match.start(), spans, opening_fences)
                        if not raw_line:
                            continue
                        if _NESTED_BLOCK_PREFIX.match(raw_line.strip()):
                            logger.debug(
                                "Skipped %s candidate (nested capture output): %s",
                                category,
                                raw_line[:80],
                            )
                            continue
                        line = normalize_candidate(raw_line)

                        # Drop fragments, quoted transcripts and advice aimed at the user.
                        reason = low_signal_reason(line, role=role, category=category)
                        if reason:
                            logger.debug("Skipped %s candidate (%s): %s", category, reason, line[:80])
                            continue

                        # Inline dedup for same-pass
                        dedup_key = f"{category}:{_content_hash(line)}"
                        if dedup_key in seen:
                            continue
                        seen.add(dedup_key)

                        candidates.append(
                            CapturedMemory(
                                content=line,
                                category=category,
                                importance=config["importance"],
                                scope=config["scope"],
                                retention=config["retention"],
                                tags=list(config["tags"]),
                                is_immutable=config.get("is_immutable", False),
                                raw_event_id=raw_event_id,
                            )
                        )
                        matched = True
                        break  # first accepted occurrence per category per message
                    if matched:
                        break  # first pattern match per category per message

        return candidates

    _LINE_DELIMITER = re.compile(r"(?:\.\s+|\n+)")
    _FENCE_LINE = re.compile(r"^[ \t]*([`~]{3,})[^\n]*$", re.MULTILINE)

    @classmethod
    def _line_spans(cls, text: str) -> list[tuple[int, int]]:
        """Split *text* into sentence/line spans once per message."""
        spans: list[tuple[int, int]] = []
        start = 0
        for match in cls._LINE_DELIMITER.finditer(text):
            spans.append((start, match.start()))
            start = match.end()
        spans.append((start, len(text)))
        return spans

    @classmethod
    def _opening_fences(cls, text: str) -> set[int]:
        """Positions of opening fence markers, alternating from the first."""
        positions = [match.start(1) for match in cls._FENCE_LINE.finditer(text)]
        return set(positions[::2])

    @classmethod
    def _extract_line(
        cls,
        text: str,
        pos: int,
        spans: list[tuple[int, int]] | None = None,
        opening_fences: set[int] | None = None,
    ) -> str:
        """Extract the line/sentence around position *pos*."""
        if spans is None:
            spans = cls._line_spans(text)
        index = bisect.bisect_right(spans, (pos, len(text) + 1)) - 1
        start, end = spans[max(index, 0)]

        if end < len(text) and text[end] == ".":
            end += 1

        line = text[start:end].strip()
        if _CODE_FENCE.match(line):
            if opening_fences is None:
                opening_fences = cls._opening_fences(text)
            if pos not in opening_fences:
                return ""
            cursor = end
            while cursor < len(text) and text[cursor] in "\n\r":
                cursor += 1
            newline = text.find("\n", cursor)
            following = text[cursor : newline if newline != -1 else len(text)].strip()
            if not following or _CODE_FENCE.match(following):
                return ""
            line = following
        if len(line) > HEADLINE_MAX_CHARS:
            line = line[: HEADLINE_MAX_CHARS - len(ELLIPSIS)] + ELLIPSIS
        return line


# ---------------------------------------------------------------------------
# 3. DedupeEngine
# ---------------------------------------------------------------------------


class DedupeEngine:
    """Check candidates against stored memories for exact or near duplicates."""

    JACCARD_THRESHOLD = 0.55
    RECENT_WINDOW_HOURS = 72  # check against last 72h of memories

    @classmethod
    def check(
        cls,
        candidate: CapturedMemory,
        user_id: str,
        tenant_id: str,
        db_path: str | None = None,
    ) -> DedupeResult:
        """Check candidate against existing memories.

        Phase 1: exact content_hash match → DUPLICATE (bump activation)
        Phase 2: Jaccard word overlap > threshold → NEAR_DUPLICATE
        Phase 3: no match → UNIQUE

        ``db_path`` is optional — omit for Postgres (production) or pass
        an explicit path for SQLite-backed testing.
        """
        pool = get_pool(db_path)
        conn = pool.acquire()
        try:
            stored_content = f"[auto-captured/{candidate.category}] {candidate.content}"
            h = _content_hash(stored_content)

            # Phase 1: exact hash match (check both stored_content with prefix and raw candidate content)
            raw_hash = _content_hash(candidate.content)
            row = conn.execute(
                """SELECT id, activation_count FROM memories
                   WHERE user_id = ? AND tenant_id = ? AND (content_hash = ? OR content_hash = ?) AND is_ghost = 0
                   ORDER BY created_at DESC LIMIT 1""",
                (user_id, tenant_id, h, raw_hash),
            ).fetchone()

            if row is not None:
                now = datetime.now(UTC).isoformat()
                conn.execute(
                    """UPDATE memories SET activation_count = activation_count + 1, updated_at = ?
                       WHERE id = ?""",
                    (now, row["id"]),
                )
                conn.commit()
                return DedupeResult(status="DUPLICATE", existing_id=row["id"], similarity=1.0)

            # Phase 2: Jaccard similarity with recent memories (same user/tenant)
            candidate_words = set(cls._tokenize(candidate.content))
            if not candidate_words:
                return DedupeResult(status="UNIQUE")

            # Fetch recent memories by this user (excluding ghost)
            recent = conn.execute(
                """SELECT id, content FROM memories
                   WHERE user_id = ? AND tenant_id = ? AND is_ghost = 0
                     AND category = ?
                   ORDER BY created_at DESC LIMIT 50""",
                (user_id, tenant_id, candidate.category),
            ).fetchall()

            prefix_pattern = re.compile(r"^\[auto-captured/[^\]]+\]\s*")
            for row in recent:
                clean_content = prefix_pattern.sub("", row["content"])
                existing_words = set(cls._tokenize(clean_content))
                union = candidate_words | existing_words
                if not union:
                    continue
                jaccard = len(candidate_words & existing_words) / len(union)
                # Word overlap alone never proves equivalence: a reversal ("not"),
                # a changed number, or reordered wording all keep most tokens.
                # Only an exact content hash (phase 1) is a duplicate; anything
                # else stays a near duplicate and is stored with a derives edge.
                if jaccard >= cls.JACCARD_THRESHOLD:
                    return DedupeResult(
                        status="NEAR_DUPLICATE",
                        existing_id=row["id"],
                        similarity=round(jaccard, 4),
                    )

            return DedupeResult(status="UNIQUE")

        finally:
            pool.release(conn)
            conn.close()

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        """Split text into lowercased word tokens."""
        return re.findall(r"\w+", text.lower())


# ---------------------------------------------------------------------------
# 4. CapturePipeline
# ---------------------------------------------------------------------------


def _raw_event_replay_sql(tid: str, user_id: str, opts: ReprocessOptions) -> tuple[str, list[Any]]:
    """SELECT over the raw layer for one account/user, bounded by the replay window."""
    sql = """SELECT id, session_id, role, content, position, captured_at
               FROM raw_events
              WHERE tenant_id = ? AND user_id = ? AND tombstone = 0"""
    params: list[Any] = [tid, user_id]
    if opts.start_time:
        sql += " AND captured_at >= ?"
        params.append(opts.start_time)
    if opts.end_time:
        sql += " AND captured_at <= ?"
        params.append(opts.end_time)
    return sql + " ORDER BY session_id, position, captured_at", params


@dataclass(frozen=True)
class _PersistContext:
    """The per-run identity and timestamp every persisted row is stamped with."""

    user_id: str
    tenant_id: str
    now: str


class CapturePipeline:
    """Orchestrate the add-only capture flow for a session transcript."""

    def __init__(self, db_path: str | None = None) -> None:
        self.classifier = SessionClassifier()
        self.extractor = MemoryExtractor()
        self.dedupe = DedupeEngine()
        self.db_path = db_path

    @staticmethod
    def _generate_raw_event_id(
        ref: TranscriptRef,
        index: int,
        role: str,
        content: str,
    ) -> str:
        """Deterministic 16-char id for an immutable raw observation row."""
        key = f"{ref.tenant_id}|{ref.user_id}|{ref.session_id or ''}|{index}|{role}|{content}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def _persist_raw_events(
        self,
        ref: TranscriptRef,
        messages: list[dict],
        source: str,
        now: str,
    ) -> list[str | None]:
        """Persist the raw transcript as append-only rows when retention is enabled.

        Returns a list aligned with ``messages`` containing either the raw event id
        or ``None`` for messages that had no content.  When retention is disabled,
        returns an empty list.
        """
        if not raw_retention_enabled():
            return []

        raw_event_ids: list[str | None] = []
        rows: list[tuple[str, str, str, str | None, str, str, int, str, str, str]] = []
        for idx, msg in enumerate(messages):
            role = msg.get("role", "unknown") or "unknown"
            content = (msg.get("content", "") or "").strip()
            if not content:
                raw_event_ids.append(None)
                continue
            sec_verdict = evaluate_secrets(content, tenant_id=ref.tenant_id)
            if sec_verdict.action_taken != "clean":
                record_secret_defense_event(
                    ref.tenant_id,
                    ref.user_id,
                    ref.session_id or f"raw_{idx}",
                    secret_defense_metadata(sec_verdict),
                )
            if sec_verdict.blocked:
                raw_event_ids.append(None)
                continue
            content = sec_verdict.content
            rid = self._generate_raw_event_id(ref, idx, role, content)
            raw_event_ids.append(rid)
            rows.append(
                (
                    rid,
                    ref.tenant_id,
                    ref.user_id,
                    ref.session_id,
                    role,
                    content,
                    idx,
                    now,
                    source,
                    json.dumps({"source": source}),
                )
            )

        if not rows:
            return raw_event_ids

        # Single multi-row INSERT reduces round trips and preserves the append-only
        # contract via ON CONFLICT.  Placeholders are SQLite-style; the Postgres
        # adapter translates them to %s automatically.
        cols = "id, tenant_id, user_id, session_id, role, content, position, captured_at, source, metadata, tombstone"
        row_slots = placeholders(len(rows[0]) + 1)
        values_sql = ", ".join(f"({row_slots})" for _ in rows)
        params: list[Any] = []
        for row in rows:
            params.extend(row)
            params.append(0)  # tombstone = 0
        sql = join_sql_parts("INSERT INTO raw_events (", cols, ") VALUES ", values_sql, " ON CONFLICT (id) DO NOTHING")

        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            conn.execute(sql, tuple(params))
            conn.commit()
        finally:
            pool.release(conn)
            conn.close()

        return raw_event_ids

    def _link_provenance(
        self,
        conn: Any,
        memory_id: str,
        raw_event_id: str | None,
        tenant_id: str,
        now: str,
    ) -> None:
        """Link a stored memory to the raw event it was derived from."""
        if not raw_event_id:
            return
        conn.execute(
            """INSERT INTO memory_provenance (memory_id, raw_event_id, tenant_id, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (memory_id, raw_event_id) DO NOTHING""",
            (memory_id, raw_event_id, tenant_id, now),
        )
        conn.commit()

    def run(
        self,
        session_id: str,
        messages: list[dict],
        user_id: str,
        tenant_id: str | None = None,
        options: CaptureOptions | None = None,
    ) -> CaptureStats:
        """Run the full capture pipeline.

        When ``options.infer`` is False (PIX-4722), skip classification/extraction
        and store the concatenated transcript verbatim as a single episodic memory
        — no rewriting, no dedupe. ``options.instructions`` is carried into that
        memory's metrics for traceability.

        If ``options.raw_event_ids`` is provided (e.g. during reprocess), raw
        events are assumed already persisted and are not written again; otherwise
        the append-only raw layer is populated from ``messages`` when retention is
        on.

        Returns CaptureStats summarizing what happened.
        """
        opts = options or CaptureOptions()
        stats = CaptureStats()
        tid = tenant_id or get_current_account_id()
        ref = TranscriptRef(tenant_id=tid, user_id=user_id, session_id=session_id)
        now = datetime.now(UTC).isoformat()

        # Phase 0: Persist raw observations before any derivation so the transcript
        # can be reprocessed later even if classification/extraction skips it.
        # During reprocess the IDs are supplied and must not be rewritten.
        if opts.raw_event_ids is None:
            opts = replace(opts, raw_event_ids=self._persist_raw_events(ref, messages, "capture:transcript", now))
        raw_event_ids = opts.raw_event_ids or []

        # PIX-4722: verbatim (no-inference) fast path.
        if opts.infer is False:
            return self._run_verbatim(ref, messages, now, opts)

        candidates = self._extract_candidates(session_id, messages, opts, raw_event_ids, stats)
        if not candidates:
            return stats

        candidate_map, duplicate_links = self._dedupe_candidates(candidates, user_id, tid, stats)
        self._persist_candidates(candidate_map, _PersistContext(user_id=user_id, tenant_id=tid, now=now), stats)
        self._link_duplicate_provenance(duplicate_links, tid, now)

        logger.info(
            "Session %s: %d candidates → %d stored, %d duplicates, %d near-dups",
            session_id,
            stats.candidates_found,
            stats.stored,
            stats.duplicates,
            stats.near_duplicates,
        )
        return stats

    def _extract_candidates(
        self,
        session_id: str,
        messages: list[dict],
        opts: CaptureOptions,
        raw_event_ids: list[str | None],
        stats: CaptureStats,
    ) -> list[CapturedMemory]:
        """Classify the transcript and extract memory candidates from it.

        Returns an empty list when the session is skipped or nothing is
        extractable, recording the reason on ``stats`` in both cases.
        """
        skip, reason = self.classifier.should_skip(messages)
        if skip:
            stats.skipped = True
            stats.skip_reason = reason
            logger.info("Session %s skipped: %s", session_id, reason)
            return []

        candidates = self.extractor.extract(messages, instructions=opts.instructions, raw_event_ids=raw_event_ids)
        stats.candidates_found = len(candidates)

        if not candidates:
            logger.info("Session %s: no candidates extracted", session_id)
            return []
        return candidates

    def _dedupe_candidates(
        self,
        candidates: list[CapturedMemory],
        user_id: str,
        tid: str,
        stats: CaptureStats,
    ) -> tuple[dict[str, list[tuple[CapturedMemory, DedupeResult]]], list[tuple[str, str]]]:
        """Group candidates by category, counting exact and near duplicates.

        Near duplicates are kept — they are stored as new memories and linked to
        their predecessor with a ``derives`` edge. Exact duplicates are dropped
        from storage but returned as ``(memory_id, raw_event_id)`` pairs so the
        observation still lands in ``memory_provenance``.
        """
        candidate_map: dict[str, list[tuple[CapturedMemory, DedupeResult]]] = {
            "decision": [],
            "preference": [],
            "tool_recipe": [],
            "pattern": [],
            "pending_item": [],
        }

        duplicate_links: list[tuple[str, str]] = []
        for candidate in candidates:
            dedupe = self.dedupe.check(candidate, user_id, tid, db_path=self.db_path)
            if dedupe.status == "DUPLICATE":
                stats.duplicates += 1
                if dedupe.existing_id and candidate.raw_event_id:
                    duplicate_links.append((dedupe.existing_id, candidate.raw_event_id))
                continue

            if dedupe.status == "NEAR_DUPLICATE":
                stats.near_duplicates += 1
                # Still store as new memory, but link via derives
                candidate_map[candidate.category].append((candidate, dedupe))
                continue

            candidate_map[candidate.category].append((candidate, dedupe))

        return candidate_map, duplicate_links

    @staticmethod
    def _duplicate_is_current(
        conn: Any,
        memory_id: str | None,
        candidate: CapturedMemory,
        user_id: str,
        tenant_id: str,
    ) -> bool:
        """True when the stored row still holds the text its hash was taken from.

        The read is scoped like the dedupe lookup. A memory saved by hand holds
        the plain text (no auto-capture prefix), so both forms count as the same
        content. Encrypted content we cannot read falls back to trusting the
        hash, so a normal duplicate is never stored twice just because the row
        is ciphered.
        """
        if not memory_id:
            return False
        row = conn.execute(
            "SELECT content FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
            (memory_id, user_id, tenant_id),
        ).fetchone()
        if row is None:
            return False
        stored = row["content"] if hasattr(row, "keys") else row[0]
        stored = "" if stored is None else str(stored)
        if stored.startswith("enc:"):
            return True
        expected = {
            _content_hash(candidate.content),
            _content_hash(f"[auto-captured/{candidate.category}] {candidate.content}"),
        }
        return _content_hash(stored) in expected

    def _link_duplicate_provenance(
        self,
        links: list[tuple[str, str]],
        tenant_id: str,
        now: str,
    ) -> None:
        """Record provenance for captures that only reinforced an existing row."""
        if not links:
            return
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            for memory_id, raw_event_id in links:
                self._link_provenance(conn, memory_id, raw_event_id, tenant_id, now)
        finally:
            pool.release(conn)
            conn.close()

    def _persist_candidates(
        self,
        candidate_map: dict[str, list[tuple[CapturedMemory, DedupeResult]]],
        ctx: _PersistContext,
        stats: CaptureStats,
    ) -> None:
        """Write every deduped candidate to the memories table on one connection."""
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            for _category, items in candidate_map.items():
                if not items:
                    continue
                for candidate, dedupe in items:
                    self._persist_candidate(conn, candidate, dedupe, ctx, stats)
        finally:
            pool.release(conn)
            conn.close()

    def _persist_candidate(
        self,
        conn: Any,
        candidate: CapturedMemory,
        dedupe: DedupeResult,
        ctx: _PersistContext,
        stats: CaptureStats,
    ) -> None:
        """Insert one candidate, link its provenance, and record any derives edge."""
        # FOR-46 / PIX-440: Secret-aware write defense
        sec_verdict = evaluate_secrets(candidate.content, tenant_id=ctx.tenant_id, lane=candidate.scope)
        if sec_verdict.action_taken != "clean":
            record_secret_defense_event(
                ctx.tenant_id,
                ctx.user_id,
                candidate.category,
                secret_defense_metadata(sec_verdict, lane=candidate.scope),
            )
        if sec_verdict.blocked:
            # One blocked candidate is not a session-level skip: the rest of
            # the candidates still get stored.
            stats.skipped_candidates += 1
            return
        candidate.content = sec_verdict.content

        clean_cand = re.sub(r"^\[auto-captured/[^\]]+\]\s*", "", candidate.content).strip()
        content = f"[auto-captured/{candidate.category}] {clean_cand}"
        h = _content_hash(content)

        existing = conn.execute(
            """SELECT id FROM memories
               WHERE user_id = ? AND tenant_id = ? AND content_hash = ?
                 AND (is_ghost = 0 OR is_ghost IS NULL) LIMIT 1""",
            (ctx.user_id, ctx.tenant_id, h),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE memories SET activation_count = activation_count + 1, updated_at = ? WHERE id = ?",
                (ctx.now, existing["id"]),
            )
            # The reused row still needs this observation as provenance.
            self._link_provenance(conn, existing["id"], candidate.raw_event_id, ctx.tenant_id, ctx.now)
            conn.commit()
            return

        mid = hashlib.sha256(f"{content}{ctx.now}".encode()).hexdigest()[:16]

        conn.execute(
            """INSERT INTO memories
               (id, content, content_hash, scope, retention, category, user_id, bank_id, tenant_id,
                created_at, updated_at, tags, emotional_context, metrics,
                is_ghost, synthesized_from, importance, source_tool, is_sensitive)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '{}', 0, '[]', ?, ?, ?)
               ON CONFLICT (id) DO NOTHING""",
            (
                mid,
                content,
                h,
                candidate.scope,
                candidate.retention,
                candidate.category,
                ctx.user_id,
                BANK_ID,
                ctx.tenant_id,
                ctx.now,
                ctx.now,
                json.dumps(candidate.tags),
                candidate.importance,
                resolve_source_tool(),
                1 if sec_verdict.flagged else 0,
            ),
        )
        conn.commit()

        self._link_provenance(conn, mid, candidate.raw_event_id, ctx.tenant_id, ctx.now)

        if dedupe.status == "NEAR_DUPLICATE" and dedupe.existing_id and dedupe.existing_id != mid:
            rel_id = hashlib.sha256(f"{mid}-derives-{dedupe.existing_id}".encode()).hexdigest()[:16]
            conn.execute(
                """INSERT INTO memory_relationships
                   (id, tenant_id, user_id, source_memory_id, target_memory_id,
                    relationship_type, confidence, metadata, created_at)
                   VALUES (?, ?, ?, ?, ?, 'derives', 1.0, '{}', ?)
                   ON CONFLICT (id) DO NOTHING""",
                (rel_id, ctx.tenant_id, ctx.user_id, mid, dedupe.existing_id, ctx.now),
            )
            conn.execute(
                "UPDATE memories SET inferred = 1, updated_at = ? WHERE id = ?",
                (ctx.now, mid),
            )
            conn.commit()

        if dedupe.status != "DUPLICATE":
            stats.stored += 1
            stats.stored_items.append((candidate.category, clean_cand))

    def reprocess(
        self,
        user_id: str,
        tenant_id: str | None = None,
        options: ReprocessOptions | None = None,
    ) -> ReprocessStats:
        """Rebuild derived memories from the immutable raw-events layer.

        Replays raw observations for a user, re-running classification and
        extraction. Dedupe prevents duplicates, so reprocess is idempotent by
        construction. If ``options.infer`` is False the verbatim transcript path
        is used instead.
        """
        opts = options or ReprocessOptions()
        tid = tenant_id or get_current_account_id()
        stats = ReprocessStats()

        if not raw_retention_enabled():
            logger.warning("reprocess skipped: FORESIGHT_RAW_RETENTION is not enabled")
            return stats

        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            sql, params = _raw_event_replay_sql(tid, user_id, opts)
            rows = conn.execute(sql, tuple(params)).fetchall()
        finally:
            pool.release(conn)
            conn.close()

        if not rows:
            logger.info("reprocess: no raw events for user %s in window", user_id)
            return stats

        current_session: str | None = None
        messages: list[dict] = []
        session_raw_ids: list[str | None] = []
        sessions_seen: set[str] = set()

        def _flush_session() -> None:
            nonlocal current_session, messages, session_raw_ids
            if current_session is None or not messages:
                return
            sessions_seen.add(current_session)
            run_stats = self.run(
                current_session,
                messages,
                user_id,
                tid,
                CaptureOptions(
                    infer=opts.infer,
                    instructions=opts.instructions,
                    raw_event_ids=session_raw_ids,
                ),
            )
            stats.sessions_reprocessed += 1
            stats.memories_stored += run_stats.stored
            stats.duplicates += run_stats.duplicates
            stats.near_duplicates += run_stats.near_duplicates
            stats.skipped_sessions += 1 if run_stats.skipped else 0
            current_session = None
            messages = []
            session_raw_ids = []

        for row in rows:
            sid = row["session_id"]
            if sid != current_session:
                _flush_session()
                current_session = sid
            messages.append({"role": row["role"], "content": row["content"]})
            session_raw_ids.append(row["id"])
            stats.raw_events_replayed += 1

        _flush_session()

        logger.info(
            "reprocess: %d sessions (%d raw events) → %d stored, %d duplicates",
            len(sessions_seen),
            stats.raw_events_replayed,
            stats.memories_stored,
            stats.duplicates,
        )
        return stats

    def _run_verbatim(
        self,
        ref: TranscriptRef,
        messages: list[dict],
        now: str,
        options: CaptureOptions,
    ) -> CaptureStats:
        """Handle the infer=False path, returning a fully-populated CaptureStats."""
        stats = CaptureStats()
        stored, content, _mid = self._store_verbatim(ref, messages, now, options)
        if stored:
            stats.candidates_found = 1
            stats.stored = 1
            stats.stored_items.append(("episodic", content))
            logger.info("Session %s: stored verbatim transcript (infer=False)", ref.session_id)
        else:
            stats.skipped = True
            stats.skip_reason = "empty transcript"
        return stats

    def _store_verbatim(
        self,
        ref: TranscriptRef,
        messages: list[dict],
        now: str,
        options: CaptureOptions,
    ) -> tuple[int, str, str | None]:
        """Store the concatenated transcript verbatim as one episodic memory.

        Returns (stored_count, content, memory_id). stored_count is 0 when the transcript
        is empty (nothing persisted).
        """
        transcript = "\n".join(f"{m.get('role', 'unknown')}: {m.get('content', '') or ''}" for m in messages).strip()
        if not transcript:
            return 0, "", None

        # FOR-46 / PIX-440: Secret-aware write defense
        sec_verdict = evaluate_secrets(transcript, tenant_id=ref.tenant_id)
        if sec_verdict.action_taken != "clean":
            record_secret_defense_event(
                ref.tenant_id,
                ref.user_id,
                ref.session_id or "verbatim",
                secret_defense_metadata(sec_verdict),
            )
        if sec_verdict.blocked:
            return 0, "", None
        transcript = sec_verdict.content

        mid = hashlib.sha256(f"{transcript}{now}".encode()).hexdigest()[:16]
        tags = ["verbatim"]
        metrics = {"capture_instructions": options.instructions} if options.instructions else {}
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            conn.execute(
                """INSERT INTO memories
                   (id, content, content_hash, scope, retention, category, user_id, bank_id, tenant_id,
                    created_at, updated_at, tags, emotional_context, metrics, is_ghost, synthesized_from,
                    importance, memory_type, source_tool, is_sensitive)
                   VALUES (?, ?, ?, 'session', 'short_term', 'episodic', ?, ?, ?, ?, ?, ?, '{}', ?, 0, '[]', \
?, 'episodic', ?, ?)
                   ON CONFLICT (id) DO NOTHING""",
                (
                    mid,
                    transcript,
                    _content_hash(transcript),
                    ref.user_id,
                    BANK_ID,
                    ref.tenant_id,
                    now,
                    now,
                    json.dumps(tags),
                    json.dumps(metrics),
                    1.0,
                    resolve_source_tool(),
                    1 if sec_verdict.flagged else 0,
                ),
            )
            conn.commit()
            # MemLake provenance: verbatim memory is derived from every raw event.
            if raw_retention_enabled():
                for rid in options.raw_event_ids or []:
                    self._link_provenance(conn, mid, rid, ref.tenant_id, now)
        finally:
            pool.release(conn)
            conn.close()
        return 1, transcript, mid

    def capture_in_flight(
        self,
        text_or_messages: str | list[dict],
        user_id: str,
        tenant_id: str | None = None,
    ) -> list[tuple[str, str]]:
        """Extract and persist memories immediately (in-flight) without requiring a full session transcript.

        Returns list of stored (category, content) tuples.
        """
        tid = tenant_id or get_current_account_id()
        if isinstance(text_or_messages, str):
            messages = [{"role": "user", "content": text_or_messages}]
        else:
            messages = text_or_messages

        now = datetime.now(UTC).isoformat()
        # In-flight messages are not a real session transcript, but a stable
        # synthetic session id lets them participate in the raw layer deterministically.
        synthetic_session_id = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()[:16]
        raw_event_ids = self._persist_raw_events(
            TranscriptRef(tenant_id=tid, user_id=user_id, session_id=synthetic_session_id),
            messages,
            "capture:in_flight",
            now,
        )

        candidates = self.extractor.extract(messages, raw_event_ids=raw_event_ids)
        if not candidates:
            return []

        stored_items: list[tuple[str, str]] = []
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        try:
            for candidate in candidates:
                # FOR-46 / PIX-440: in-flight writes go through the same
                # secret defense as transcript capture.
                sec_verdict = evaluate_secrets(candidate.content, tenant_id=tid, lane=candidate.scope)
                if sec_verdict.action_taken != "clean":
                    record_secret_defense_event(
                        tid,
                        user_id,
                        candidate.category,
                        secret_defense_metadata(sec_verdict, lane=candidate.scope),
                    )
                if sec_verdict.blocked:
                    continue
                candidate.content = sec_verdict.content

                dedupe = self.dedupe.check(candidate, user_id, tid, db_path=self.db_path)
                if sec_verdict.flagged and dedupe.status == "NEAR_DUPLICATE":
                    # Redaction placeholders inflate word overlap, so two
                    # different redacted captures must not be linked; an exact
                    # hash match still reinforces instead of duplicating.
                    dedupe = DedupeResult(status="UNIQUE")
                if dedupe.status == "DUPLICATE" and not self._duplicate_is_current(
                    conn, dedupe.existing_id, candidate, user_id, tid
                ):
                    # A stored hash can be stale: editing or redacting a memory
                    # does not refresh it, so only a live content match counts.
                    dedupe = DedupeResult(status="UNIQUE")
                if dedupe.status == "DUPLICATE":
                    if dedupe.existing_id:
                        self._link_provenance(conn, dedupe.existing_id, candidate.raw_event_id, tid, now)
                    continue

                mid = hashlib.sha256(f"{candidate.content}{now}".encode()).hexdigest()[:16]
                content = f"[auto-captured/{candidate.category}] {candidate.content}"
                h = _content_hash(content)
                conn.execute(
                    """INSERT INTO memories
                       (id, content, content_hash, scope, retention, category, user_id, bank_id, tenant_id,
                        created_at, updated_at, tags, emotional_context, metrics,
                        is_ghost, synthesized_from, importance, source_tool, is_sensitive)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '{}', 0, '[]', ?, ?, ?)
                       ON CONFLICT (id) DO NOTHING""",
                    (
                        mid,
                        content,
                        h,
                        candidate.scope,
                        candidate.retention,
                        candidate.category,
                        user_id,
                        BANK_ID,
                        tid,
                        now,
                        now,
                        json.dumps(candidate.tags),
                        candidate.importance,
                        resolve_source_tool(),
                        1 if sec_verdict.flagged else 0,
                    ),
                )
                conn.commit()
                self._link_provenance(conn, mid, candidate.raw_event_id, tid, now)

                if dedupe.status == "NEAR_DUPLICATE" and dedupe.existing_id and dedupe.existing_id != mid:
                    rel_id = hashlib.sha256(f"{mid}-derives-{dedupe.existing_id}".encode()).hexdigest()[:16]
                    conn.execute(
                        """INSERT INTO memory_relationships
                           (id, tenant_id, user_id, source_memory_id, target_memory_id,
                            relationship_type, confidence, metadata, created_at)
                           VALUES (?, ?, ?, ?, ?, 'derives', 1.0, '{}', ?)
                           ON CONFLICT (id) DO NOTHING""",
                        (rel_id, tid, user_id, mid, dedupe.existing_id, now),
                    )
                    # PIX-4702: a memory written with a derives edge was
                    # synthesized from the source memory, not stated —
                    # flag it inferred so the retriever can down-rank it.
                    conn.execute(
                        "UPDATE memories SET inferred = 1, updated_at = ? WHERE id = ?",
                        (now, mid),
                    )
                    conn.commit()

                stored_items.append((candidate.category, candidate.content))
        finally:
            pool.release(conn)
            conn.close()

        logger.info("capture_in_flight: %d candidates → %d stored", len(candidates), len(stored_items))
        return stored_items


# ---------------------------------------------------------------------------
# Convenience helpers
# ---------------------------------------------------------------------------


class _CapturePipelineSingleton:
    """Process-wide slot holding the single CapturePipeline instance."""

    instance: CapturePipeline | None = None

    @classmethod
    def get(cls) -> CapturePipeline:
        if cls.instance is None:
            cls.instance = CapturePipeline()
        return cls.instance

    @classmethod
    def reset(cls) -> None:
        cls.instance = None


def get_capture_pipeline() -> CapturePipeline:
    """Return the process-singleton CapturePipeline."""
    return _CapturePipelineSingleton.get()


def reset_capture_pipeline() -> None:
    """Reset singleton (test-only helper)."""
    _CapturePipelineSingleton.reset()
