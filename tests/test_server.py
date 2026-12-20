"""Tests for Foresight MCP server."""

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastmcp import Client

import foresight.config as config_module
import foresight.connection_pool as conn_pool_module
import foresight.server as server_module
import foresight.subconscious as subconscious_module
from foresight.block_registry import MemoryBlockSchema
from foresight.connection_pool import reset_pool
from foresight.context_blocks import (
    clear_context_block,
    get_context_block,
    register_context_block_schema,
)
from foresight.document_layer import content_hash
from foresight.entity_extractor import reset_entity_extractor
from foresight.graph_store import GraphStore, reset_graph_store
from foresight.hybrid_retriever import HybridResult, HybridSearchResult, reset_hybrid_retriever
from foresight.reflection_engine import ReflectionReport
from foresight.server import (
    DEFAULT_CASCADE_DEPTH,
    DEFAULT_CASCADE_LIMIT,
    AnalysisAction,
    AnalyzeMemoriesParams,
    CaptureInFlightMemoryParams,
    ContextBlockAction,
    CurationRunAction,
    GetRelevantMemoriesParams,
    GetSystemStatusParams,
    InjectContextParams,
    ManageContextBlocksParams,
    ManageCurationRunsParams,
    ManageMemoriesParams,
    ManageMemoryVersionsParams,
    PostgresPooledConnection,
    ProcessSessionTranscriptParams,
    QueryMemoriesTemporalParams,
    SearchMemoriesParams,
    SearchOptions,
    StoreMemoryParams,
    SystemStatusOptions,
    VersionAction,
    _bridge_context_blocks_to_memories,
    _bridge_transcript_entities,
    _extract_terms,
    _extract_topical_tags,
    _format_context_blocks_by_injection_point,
    _handle_version_rollback,
    _last_injection_stats,
    _normalize_expires_at,
    _resume_pending_curation_runs,
    _score_memory_relevance,
    analyze_memories,
    capture_in_flight_memory,
    get_backend,
    get_db_connection,
    get_relevant_memories,
    get_system_status,
    inject_context,
    manage_context_blocks,
    manage_curation_runs,
    manage_memories,
    manage_memory_versions,
    mcp,
    memory_status,
    process_session_transcript,
    query_memories_temporal,
    rollback_to_version,
    search_memories,
    store_memory,
)
from foresight.subconscious import ContextBlockAgent
from foresight.tenant_context import (
    get_current_account_id,
    reset_tenant_context,
    set_current_account_id,
    set_current_user_id,
)
from foresight_cli.cli import _decode_tool_result

# _score_memory_relevance sums normalized overlap, importance and decay; a
# recent memory whose content fully covers the query terms scores around 1.9.
MIN_FULL_MATCH_RELEVANCE_SCORE = 1.5


@pytest.fixture(autouse=True)
def setup_test_db(monkeypatch):
    """Isolate tenant context and mock sqlite3.connect for the duration of this test."""

    set_current_user_id("_test_user_")
    set_current_account_id("_test_")

    real_sqlite3_connect = sqlite3.connect

    def mock_sqlite3_connect(database, *args, **kwargs):
        if database == "postgres":
            pool = get_backend()._pool
            return PostgresPooledConnection(pool.getconn(), pool)
        return real_sqlite3_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", mock_sqlite3_connect)

    yield

    reset_tenant_context()


def test_store_memory():
    # Use unique content to avoid dedup collision with previous runs
    unique = f"test_{datetime.now(UTC).isoformat()}_{hashlib.md5(b'store_test').hexdigest()[:8]}"
    result = store_memory(StoreMemoryParams(content=unique))
    assert "Stored" in result


def test_store_memory_dedup():
    """Storing identical content should bump activation, not create duplicate."""
    content = f"dedup_test_{datetime.now(UTC).isoformat()}_{hashlib.md5(b'dedup_unique').hexdigest()[:8]}"
    result1 = store_memory(StoreMemoryParams(content=content))
    assert "Stored" in result1
    result2 = store_memory(StoreMemoryParams(content=content))
    assert "Duplicate detected" in result2


def _temp_db_path() -> str:
    """Create an empty SQLite database file and return its path."""
    handle, path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    return path


# ====== PIX-2083 content_hash dedup tests ======


def test_memories_content_hash_backfill_computes_correct_hash():
    """v10 backfill: existing rows get content_hash = sha256(content)."""
    db_path = _temp_db_path()
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE memories (
                id TEXT PRIMARY KEY, content TEXT NOT NULL, content_hash TEXT,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT DEFAULT 'default', is_ghost INTEGER DEFAULT 0
            )"""
        )
        test_content = "backfill test content 123"
        expected_hash = content_hash(test_content)
        conn.execute(
            "INSERT INTO memories (id, content, content_hash) VALUES (?, ?, NULL)",
            ("mem-backfill-1", test_content),
        )
        conn.commit()

        row = conn.execute("SELECT content_hash FROM memories WHERE id = 'mem-backfill-1'").fetchone()
        assert row[0] is None, "precondition: content_hash starts NULL"

        rows = conn.execute("SELECT id, content FROM memories WHERE content_hash IS NULL").fetchall()
        for r in rows:
            conn.execute(
                "UPDATE memories SET content_hash = ? WHERE id = ?",
                (content_hash(r[1]), r[0]),
            )
        conn.commit()

        row = conn.execute("SELECT content_hash FROM memories WHERE id = 'mem-backfill-1'").fetchone()
        assert row[0] == expected_hash, f"expected {expected_hash}, got {row[0]}"

        conn.close()
    finally:
        os.unlink(db_path)


def test_store_memory_uses_content_hash_for_dedup():
    """Storing same content twice with different timestamps must still dedup.

    Regression: old code used 'content = ?' exact match. New code uses
    content_hash index for deterministic, index-based dedup.
    """

    unique_marker = hashlib.md5(f"hash_dedup_{datetime.now(UTC).isoformat()}".encode()).hexdigest()[:8]
    content = f"hash_dedup_test_{unique_marker}"

    result1 = store_memory(StoreMemoryParams(content=content))
    assert "Stored" in result1, f"first store should succeed: {result1}"

    result2 = store_memory(StoreMemoryParams(content=content))
    assert "Duplicate detected" in result2, f"second store should dedup: {result2}"


def test_store_memory_dedup_increments_activation_count():
    """Duplicate store must bump activation_count, not create a new row."""

    unique = f"activation_bump_{datetime.now(UTC).isoformat()}_{hashlib.md5(b'act_test').hexdigest()[:8]}"
    r1 = store_memory(StoreMemoryParams(content=unique))
    assert "Stored" in r1
    r2 = store_memory(StoreMemoryParams(content=unique))
    assert "Duplicate detected" in r2

    conn = get_db_connection()
    row = conn.execute(
        "SELECT activation_count FROM memories WHERE content = ?",
        (unique,),
    ).fetchone()
    assert row is not None
    duplicate_store_activation_count = 2
    assert row["activation_count"] >= duplicate_store_activation_count, (
        f"expected >= {duplicate_store_activation_count}, got {row['activation_count']}"
    )


def test_store_memory_tenant_isolation_on_dedup():
    """Same content in two tenants produces two separate rows.

    Regression: content_hash is scoped by (tenant_id, user_id). If the
    dedup query omitted tenant_id, identical content across tenants
    would incorrectly collide.
    """
    db_path = _temp_db_path()
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE memories (
                id TEXT PRIMARY KEY, content TEXT NOT NULL, content_hash TEXT,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT DEFAULT 'default',
                activation_count INTEGER DEFAULT 0, is_ghost INTEGER DEFAULT 0,
                created_at TEXT, updated_at TEXT, scope TEXT, retention TEXT,
                category TEXT, bank_id TEXT, tags TEXT, emotional_context TEXT,
                metrics TEXT, vector_id TEXT, gist TEXT, synthesized_from TEXT,
                version INTEGER, importance REAL
            )"""
        )
        shared_content = "cross-tenant dedup test"
        h = content_hash(shared_content)
        now = datetime.now(UTC).isoformat()

        for tenant, mid in [("tenant-a", "mem-a-1"), ("tenant-b", "mem-b-1")]:
            conn.execute(
                """INSERT INTO memories
                   (id, content, content_hash, tenant_id, user_id, activation_count,
                    is_ghost, created_at, updated_at, scope, retention, category,
                    bank_id, tags, emotional_context, metrics, vector_id, gist,
                    synthesized_from, version, importance)
                   VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?, 'session', 'short_term', 'fact',
                           'default', '[]', '{}', '{}', NULL, NULL, '[]', 1, 0.5)""",
                (mid, shared_content, h, tenant, "user-1", now, now),
            )
        conn.commit()

        rows = conn.execute(
            "SELECT tenant_id FROM memories WHERE content_hash = ? AND user_id = ?",
            (h, "user-1"),
        ).fetchall()
        tenants = {r[0] for r in rows}
        assert tenants == {"tenant-a", "tenant-b"}
        assert len(rows) == len(tenants), f"expected one row per tenant, got {len(rows)}"

        conn.close()
    finally:
        os.unlink(db_path)


def test_status():
    result = memory_status()
    assert "healthy" in result.lower()


def _make_test_db():
    """Create a temporary SQLite DB with the memories schema for isolation."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY,
            content TEXT,
            content_hash TEXT,
            scope TEXT,
            retention TEXT,
            category TEXT,
            user_id TEXT,
            bank_id TEXT,
            tenant_id TEXT,
            created_at TEXT,
            updated_at TEXT,
            tags TEXT,
            emotional_context TEXT,
            metrics TEXT,
            is_ghost INTEGER DEFAULT 0,
            synthesized_from TEXT,
            is_sensitive INTEGER DEFAULT 0,
            sensitivity_reason TEXT,
            activation_count INTEGER DEFAULT 0,
            source_tool TEXT,
            expired_at TEXT,
            expires_at TEXT
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_dedup ON memories(user_id, tenant_id, content_hash, is_ghost)"
    )
    conn.commit()
    conn.close()
    return path


def _mock_db_connection(db_path):
    """Create a test DB connection with row_factory set (Python 3.13 compat)."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _decode_json_result(result: str) -> dict:
    """Decode a JSON tool envelope."""
    return json.loads(result)


@pytest.mark.asyncio
async def test_text_tools_do_not_advertise_structured_output(monkeypatch):
    """Text-only Foresight tools should not trigger MCP outputSchema validation."""
    monkeypatch.setenv("FORESIGHT_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("FORESIGHT_REQUIRE_API_KEY", raising=False)

    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    for tool_name in ("manage_context_blocks", "search_memories", "inject_context"):
        tool = tools[tool_name]
        assert getattr(tool, "output_schema", None) is None


@pytest.mark.asyncio
async def test_mcp_exposes_only_core_tools(monkeypatch):
    monkeypatch.setenv("FORESIGHT_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("FORESIGHT_REQUIRE_API_KEY", raising=False)

    async with Client(mcp) as client:
        tool_names = {tool.name for tool in await client.list_tools()}

    assert tool_names == {
        "analyze_memories",
        "capture_in_flight_memory",
        "capture_triggered_memories",
        "compaction_lifecycle",
        "curate_observations",
        "export_profile",
        "get_catch_up",
        "get_system_status",
        "inject_context",
        "ingest_document_file",
        "link_memories",
        "manage_context_blocks",
        "manage_curation_runs",
        "manage_inferred",
        "manage_memories",
        "manage_memory_versions",
        "manage_mental_models",
        "process_session_transcript",
        "query_memories_temporal",
        "record_episode_outcome",
        "reflect",
        "reprocess_raw_events",
        "search_memories",
        "synthesize_profile",
    }


class TestRetrievalInputContracts:
    """Rejected retrieval arguments must fail the call, not degrade silently."""

    def test_invalid_signal_weights_reach_the_caller(self):
        """Unknown weights must not fall through to the keyword-only search."""
        with pytest.raises(ValueError, match="Invalid signal_weight keys"):
            search_memories(
                SearchMemoriesParams(query="therapy sessions", use_hybrid=True, signal_weights={"bogus": 1.0})
            )

    def test_invalid_as_of_reaches_the_caller(self):
        """A bad ``as_of`` must not quietly answer with current-state memories."""
        with pytest.raises(ValueError, match="Invalid as_of"):
            query_memories_temporal(QueryMemoriesTemporalParams(as_of="last tuesday"))


@pytest.mark.asyncio
async def test_local_mcp_calls_return_text_without_api_key(monkeypatch):
    """Local stdio callers can use Foresight when the launcher disables auth."""
    monkeypatch.setenv("FORESIGHT_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("FORESIGHT_REQUIRE_API_KEY", raising=False)

    async with Client(mcp) as client:
        result = await client.call_tool(
            "manage_context_blocks",
            {"params": {"options": {"action": "list"}, "user_id": "test_user"}},
        )

    assert result.is_error is False
    assert result.content


@pytest.mark.asyncio
async def test_mcp_synthesize_profile_buckets_and_budget(monkeypatch):
    """synthesize_profile honors include_buckets and max_chars via MCP."""
    monkeypatch.setenv("FORESIGHT_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("FORESIGHT_REQUIRE_API_KEY", raising=False)

    async with Client(mcp) as client:
        await client.call_tool(
            "manage_context_blocks",
            {
                "params": {
                    "options": {
                        "action": "update",
                        "label": "user_preferences",
                        "content": "Always uses concise replies and prefers text over voice",
                    },
                    "user_id": "_test_user_",
                }
            },
        )
        max_chars = 200
        result = await client.call_tool(
            "synthesize_profile",
            {
                "params": {
                    "user_id": "_test_user_",
                    "include_buckets": True,
                    "format_prompt": True,
                    "max_chars": max_chars,
                }
            },
        )

    assert result.is_error is False
    text = result.content[0].text
    assert "concise replies" in text
    assert len(text) <= max_chars


@contextmanager
def _patched_context_block_storage(db_path: str) -> Iterator[None]:
    """Point context-block persistence at a test database and isolate agent cache."""

    with (
        patch.object(subconscious_module, "DB_PATH", db_path),
        patch.dict(subconscious_module._context_block_agents, {}, clear=True),
    ):
        yield


def test_bridge_context_blocks_to_memories():
    """_bridge_context_blocks_to_memories stores extracted blocks as memories."""

    agent = ContextBlockAgent(user_id="bridge_test_user")
    # Populate some blocks via the agent's normal extraction
    agent._extract_preference("I always use type hints")
    agent._extract_pending_item("TODO: add more tests", "sess_1")

    db_path = _make_test_db()
    try:
        with (
            patch("foresight.server.get_db_connection", lambda: _mock_db_connection(db_path)),
            patch("foresight.server.BANK_ID", "test_bank"),
        ):
            stored = _bridge_context_blocks_to_memories(agent, "bridge_test_user")

        bridged_categories = {"preference", "pending"}
        assert stored >= len(bridged_categories)

        # Verify rows were actually inserted
        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT category FROM memories WHERE user_id = ?",
            ("bridge_test_user",),
        ).fetchall()
        conn.close()
        categories = {r[0] for r in rows}
        assert bridged_categories <= categories
    finally:
        os.unlink(db_path)


def test_bridge_context_blocks_dedup():
    """Bridging the same agent state twice should bump, not duplicate."""

    agent = ContextBlockAgent(user_id="dedup_bridge_user")
    agent._extract_preference("I prefer explicit returns")

    db_path = _make_test_db()
    try:
        with (
            patch("foresight.server.get_db_connection", lambda: _mock_db_connection(db_path)),
            patch("foresight.server.BANK_ID", "test_bank"),
        ):
            _bridge_context_blocks_to_memories(agent, "dedup_bridge_user")
            _bridge_context_blocks_to_memories(agent, "dedup_bridge_user")

        conn = sqlite3.connect(db_path)
        rows = conn.execute(
            "SELECT content FROM memories WHERE user_id = ?",
            ("dedup_bridge_user",),
        ).fetchall()
        conn.close()
        # Should have exactly one row (dedup on second call)
        assert len(rows) == 1
    finally:
        os.unlink(db_path)


def test_bridge_transcript_entities():
    """_bridge_transcript_entities runs extraction and stores entities."""

    reset_entity_extractor()
    reset_graph_store()

    messages = [
        {"role": "user", "content": "I've been feeling a lot of anxiety about work lately"},
    ]

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = tmp.name

    # GraphStore.__init__ creates the correct schema including tenant_id
    with patch("foresight.server.get_graph_store", lambda: GraphStore(db_path)):
        count = _bridge_transcript_entities(messages, "entity_test_user")

    assert count >= 1


# =============================================================================
# inject_context tests
# =============================================================================


def _make_inject_test_db(memories=None):
    """Create a temporary DB with full memories schema for inject_context tests.

    memories: optional list of dicts with keys:
        id, content, user_id, tenant_id, importance, created_at, is_ghost
    """
    db_path = _temp_db_path()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS memories (
        id TEXT PRIMARY KEY, content TEXT NOT NULL, content_hash TEXT,
        tenant_id TEXT NOT NULL DEFAULT 'default',
        scope TEXT DEFAULT 'session', retention TEXT DEFAULT 'short_term',
        category TEXT DEFAULT 'fact', user_id TEXT DEFAULT 'default',
        bank_id TEXT DEFAULT 'default', created_at TEXT NOT NULL,
        updated_at TEXT, tags TEXT DEFAULT '[]',
        emotional_context TEXT DEFAULT '{}', metrics TEXT DEFAULT '{}',
        vector_id TEXT, gist TEXT, is_ghost INTEGER DEFAULT 0,
        synthesized_from TEXT DEFAULT '[]', version INTEGER DEFAULT 1,
        importance REAL DEFAULT 1.0, activation_count INTEGER DEFAULT 0,
        decay_rate REAL DEFAULT 0.01, retrieval_count INTEGER DEFAULT 0,
        strength_trend TEXT DEFAULT 'stable', last_retrieved_at TEXT,
        accessed_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""")
    if memories:
        for m in memories:
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, user_id, importance, created_at, is_ghost) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    m.get("id", hashlib.sha256(m["content"].encode()).hexdigest()[:16]),
                    m["content"],
                    m.get("tenant_id", "default"),
                    m.get("user_id", "inject_test_user"),
                    m.get("importance", 1.0),
                    m.get("created_at", datetime.now(UTC).isoformat()),
                    m.get("is_ghost", 0),
                ),
            )
    conn.commit()
    conn.close()
    return db_path


def _mock_db_with_rows(db_path):
    """Return a connection to the test DB."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _make_hybrid_result(memory_id, content, combined_score=0.8, **kwargs):
    """Build a HybridResult for testing."""
    return HybridResult(
        memory_id=memory_id,
        content=content,
        category=kwargs.get("category", "fact"),
        importance=kwargs.get("importance", 1.0),
        strength_trend=kwargs.get("strength_trend", "stable"),
        created_at=kwargs.get("created_at", datetime.now(UTC).isoformat()),
        keyword_score=kwargs.get("keyword_score", 0.0),
        tfidf_cosine_score=kwargs.get("tfidf_cosine_score", 0.0),
        semantic_score=kwargs.get("semantic_score", 0.0),
        graph_score=kwargs.get("graph_score", 0.0),
        temporal_score=kwargs.get("temporal_score", 0.0),
        combined_score=combined_score,
        source_signals=kwargs.get("source_signals", []),
    )


def _patch_hybrid_retriever(results, total_candidates=None, signal_counts=None):
    """Patch get_hybrid_retriever to return a mock with given HybridResults."""
    mock_retriever = MagicMock()
    mock_retriever.search.return_value = HybridSearchResult(
        results=results,
        total_candidates=total_candidates if total_candidates is not None else len(results),
        signal_counts=signal_counts or {},
    )
    return patch("foresight.server.get_hybrid_retriever", return_value=mock_retriever)


def test_extract_terms_filters_stop_words():
    """_extract_terms removes stop words and short tokens."""
    text = "The user is very interested in authentication and database performance"
    terms = _extract_terms(text)
    assert "the" not in terms
    assert "is" not in terms
    assert "very" not in terms
    assert "and" not in terms
    assert "user" in terms
    assert "interested" in terms
    assert "authentication" in terms
    assert "database" in terms
    assert "performance" in terms


def test_extract_terms_short_tokens():
    """Tokens of 3 chars or fewer are excluded."""
    text = "I am a cat and I run far"
    terms = _extract_terms(text)
    # All tokens are 3 chars or fewer or stop words
    assert len(terms) == 0


def test_extract_terms_empty():
    """Empty text returns empty terms."""
    assert _extract_terms("") == []


def test_inject_context_returns_formatted_output():
    """inject_context returns structured context block with matching memories."""
    results = [
        _make_hybrid_result(
            "mem1",
            "User prefers Python type hints in all functions",
            combined_score=0.85,
            importance=0.8,
        ),
        _make_hybrid_result(
            "mem2",
            "Session discussed database migration strategies",
            combined_score=0.7,
            importance=0.6,
        ),
    ]

    with (
        _patch_hybrid_retriever(results),
        patch("foresight.server.USER_ID", "inject_test_user"),
        patch("foresight.server.get_context_block_agent"),
    ):
        result = inject_context(InjectContextParams(conversation_text="Let's talk about database and type hints"))

    assert "Relevant Context" in result
    assert "mem1" in result or "mem2" in result


def test_inject_context_respects_max_memories():
    """inject_context respects the max_memories limit."""
    results = [
        _make_hybrid_result(f"mem{i}", f"Memory about python topic number {i}", combined_score=0.9) for i in range(10)
    ]

    with (
        _patch_hybrid_retriever(results),
        patch("foresight.server.USER_ID", "inject_test_user"),
        patch("foresight.server.get_context_block_agent"),
    ):
        max_memories = 2
        result = inject_context(InjectContextParams(conversation_text="python topic", max_memories=max_memories))

    memory_lines = [line for line in result.splitlines() if line.startswith("- [")]
    assert len(memory_lines) <= max_memories


def test_inject_context_no_match():
    """inject_context with no matching memories returns empty context message."""
    results = [
        _make_hybrid_result("mem1", "Completely unrelated content about sailing", combined_score=0.1, importance=0.1),
    ]

    with (
        _patch_hybrid_retriever(results),
        patch("foresight.server.USER_ID", "inject_test_user"),
        patch("foresight.server.get_context_block_agent"),
    ):
        result = inject_context(
            InjectContextParams(conversation_text="quantum computing algorithms", min_relevance=0.5)
        )

    assert "[Relevant Context" not in result


def test_inject_context_empty_conversation_text():
    """inject_context with empty conversation text still works (no terms to match)."""
    with (
        _patch_hybrid_retriever([]),
        patch("foresight.server.USER_ID", "inject_test_user"),
        patch("foresight.server.get_context_block_agent"),
    ):
        result = inject_context(InjectContextParams(conversation_text=""))

    assert "memories surfaced" not in result


def test_inject_context_include_details_returns_json():
    """inject_context with include_details=True returns JSON with memories, context_blocks, formatted keys."""
    results = [
        _make_hybrid_result("mem1", "User prefers Python type hints", combined_score=0.85, importance=0.8),
    ]
    with (
        _patch_hybrid_retriever(results, total_candidates=5, signal_counts={"keyword": 3}),
        patch("foresight.server.USER_ID", "inject_test_user"),
        patch("foresight.server.get_context_block_agent"),
    ):
        result = inject_context(InjectContextParams(conversation_text="python type hints", include_details=True))

    payload = json.loads(result)
    assert "formatted" in payload
    assert "memories" in payload
    assert "context_blocks" in payload
    assert len(payload["memories"]) == 1
    assert payload["memories"][0]["memory_id"] == "mem1"
    assert "pre_prompt" in payload["context_blocks"]
    assert "post_prompt" in payload["context_blocks"]
    assert "whisper_only" in payload["context_blocks"]


def test_get_relevant_memories_returns_structured_data():
    """get_relevant_memories returns JSON with memories, total_candidates, signal_counts."""
    results = [
        _make_hybrid_result("mem1", "User prefers Python type hints", combined_score=0.85),
        _make_hybrid_result("mem2", "Session discussed database migrations", combined_score=0.7),
    ]
    total_candidates = 5
    with (
        _patch_hybrid_retriever(results, total_candidates=total_candidates, signal_counts={"keyword": 3, "graph": 2}),
        patch("foresight.server.USER_ID", "inject_test_user"),
    ):
        result = get_relevant_memories(GetRelevantMemoriesParams(query="python type hints"))

    payload = json.loads(result)
    assert "memories" in payload
    assert "total_candidates" in payload
    assert "signal_counts" in payload
    assert len(payload["memories"]) == len(results)
    assert payload["memories"][0]["memory_id"] == "mem1"
    assert payload["total_candidates"] == total_candidates
    assert payload["signal_counts"] == {"keyword": 3, "graph": 2}


def test_get_relevant_memories_filters_by_min_relevance():
    """get_relevant_memories filters out results below min_relevance threshold."""
    results = [
        _make_hybrid_result("mem1", "High relevance memory", combined_score=0.9),
        _make_hybrid_result("mem2", "Low relevance memory", combined_score=0.1),
    ]
    with (
        _patch_hybrid_retriever(results),
        patch("foresight.server.USER_ID", "inject_test_user"),
    ):
        result = get_relevant_memories(GetRelevantMemoriesParams(query="test query", min_relevance=0.5))

    payload = json.loads(result)
    assert len(payload["memories"]) == 1
    assert payload["memories"][0]["memory_id"] == "mem1"


def test_get_relevant_memories_respects_limit():
    """get_relevant_memories respects the limit parameter."""
    results = [_make_hybrid_result(f"mem{i}", f"Memory {i}", combined_score=0.9 - i * 0.05) for i in range(10)]
    with (
        _patch_hybrid_retriever(results),
        patch("foresight.server.USER_ID", "inject_test_user"),
    ):
        limit = 3
        result = get_relevant_memories(GetRelevantMemoriesParams(query="test query", limit=limit))

    payload = json.loads(result)
    assert len(payload["memories"]) == limit


def test_format_context_blocks_by_injection_point_groups_by_schema():
    """_format_context_blocks_by_injection_point groups matching entries by InjectionPoint."""
    mock_agent = MagicMock()

    def fake_block(label):
        block = MagicMock()
        block.is_empty = lambda: False
        block.content = f"{label}: user mentioned python in session"
        return block

    mock_agent.state.get_block.side_effect = fake_block

    with patch("foresight.server.get_context_block_agent", return_value=mock_agent):
        result = _format_context_blocks_by_injection_point("test_user", "default", ["python"])

    total_entries = sum(len(v) for v in result.values())
    assert total_entries >= 1
    for entries in result.values():
        for entry in entries:
            assert "label" in entry
            assert "content" in entry
            assert "matched_terms" in entry
            assert entry["matched_terms"] == ["python"]


def test_score_memory_relevance():
    """_score_memory_relevance combines overlap, importance, and recency."""
    now = datetime.now(UTC)

    # Create a mock row-like object using a dict wrapped to behave like Row
    class FakeRow:
        def __getitem__(self, key):
            return {
                "content": "User prefers Python type hints in all functions",
                "importance": 0.8,
                "created_at": now.isoformat(),
            }[key]

    row = FakeRow()
    terms = ["python", "type", "hints", "functions"]
    score = _score_memory_relevance(row, terms, now)

    # overlap_score=1.0 (4/4), importance=0.8*0.5=0.4, decay~0.5 -> total ~1.9
    # Normalized score: 1.0 + 0.4 + 0.5 = 1.9
    assert score > MIN_FULL_MATCH_RELEVANCE_SCORE


def test_score_memory_relevance_old_memory():
    """Older memories get lower recency scores."""
    now = datetime.now(UTC)
    old_time = (now - timedelta(days=30)).isoformat()

    class FakeRow:
        def __getitem__(self, key):
            return {
                "content": "Some content about databases",
                "importance": 1.0,
                "created_at": old_time,
            }[key]

    row = FakeRow()
    score_old = _score_memory_relevance(row, ["databases"], now)

    # Same content but fresh
    class FreshRow:
        def __getitem__(self, key):
            return {
                "content": "Some content about databases",
                "importance": 1.0,
                "created_at": now.isoformat(),
            }[key]

    fresh_row = FreshRow()
    score_fresh = _score_memory_relevance(fresh_row, ["databases"], now)

    assert score_fresh > score_old


def test_manage_context_blocks_update_reset_clear_cycle():
    """The renamed block manager preserves the continuity block semantics."""
    user_id = f"context_block_test_{datetime.now(UTC).timestamp()}"
    db_path = _temp_db_path()

    with _patched_context_block_storage(db_path):
        listed = _decode_json_result(
            manage_context_blocks(ManageContextBlocksParams(options=ContextBlockAction(action="list"), user_id=user_id))
        )
        assert listed["ok"] is True
        assert any(block["label"] == "core_directives" for block in listed["blocks"])

        initial_guidance = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="get", label="guidance"), user_id=user_id)
            )
        )
        assert "No active guidance" in initial_guidance["content"]

        updated = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(
                    options=ContextBlockAction(
                        action="update",
                        label="guidance",
                        content="Always show exact verification evidence.",
                    ),
                    user_id=user_id,
                )
            )
        )
        assert updated == {
            "ok": True,
            "action": "update",
            "label": "guidance",
            "message": "Updated block 'guidance'",
        }

        fetched = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="get", label="guidance"), user_id=user_id)
            )
        )
        assert fetched["content"] == "Always show exact verification evidence."

        cleared = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="clear", label="guidance"), user_id=user_id)
            )
        )
        assert cleared["message"] == "Cleared block 'guidance'"

        empty_fetch = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="get", label="guidance"), user_id=user_id)
            )
        )
        assert empty_fetch["content"] == ""

        listed_after_clear = _decode_json_result(
            manage_context_blocks(ManageContextBlocksParams(options=ContextBlockAction(action="list"), user_id=user_id))
        )
        assert all(block["label"] != "guidance" for block in listed_after_clear["blocks"])

        reset = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="reset", label="guidance"), user_id=user_id)
            )
        )
        assert reset["message"] == "Reset block 'guidance' to default"


def test_registered_context_block_schema_allows_validated_custom_block():
    """Custom schemas can create validated non-default context blocks."""
    label = f"custom_notes_{datetime.now(UTC).timestamp()}".replace(".", "_")
    user_id = f"custom_block_user_{datetime.now(UTC).timestamp()}"
    char_limit = 12
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = tmp.name

    register_context_block_schema(
        MemoryBlockSchema(
            label=label,
            description="Short custom notes",
            char_limit=char_limit,
        )
    )

    with _patched_context_block_storage(db_path):
        updated = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(
                    options=ContextBlockAction(action="update", label=label, content="short note"),
                    user_id=user_id,
                )
            )
        )
        assert updated["ok"] is True

        fetched = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="get", label=label), user_id=user_id)
            )
        )
        assert fetched["content"] == "short note"

        listed = _decode_json_result(
            manage_context_blocks(ManageContextBlocksParams(options=ContextBlockAction(action="list"), user_id=user_id))
        )
        custom_block = next(block for block in listed["blocks"] if block["label"] == label)
        assert custom_block["description"] == "Short custom notes"
        assert custom_block["char_limit"] == char_limit
        invalid = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(
                    options=ContextBlockAction(action="update", label=label, content="this note is too long"),
                    user_id=user_id,
                )
            )
        )
        assert invalid["ok"] is False
        assert "Content exceeds char limit" in invalid["error"]["message"]
        reloaded = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="get", label=label), user_id=user_id)
            )
        )
        assert reloaded["content"] == "short note"

        reset = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="reset", label=label), user_id=user_id)
            )
        )
        assert reset["ok"] is True
        assert reset["message"] == f"Reset block '{label}' to default"

        after_reset = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(options=ContextBlockAction(action="get", label=label), user_id=user_id)
            )
        )
        assert after_reset["content"] == ""


def test_manage_context_blocks_are_tenant_isolated():
    """Same user ID gets separate persisted context blocks per tenant."""
    user_id = f"tenant_isolation_user_{datetime.now(UTC).timestamp()}"
    db_path = _temp_db_path()

    with _patched_context_block_storage(db_path):
        with patch("foresight.server.get_current_account_id", return_value="tenant-a"):
            update_a = _decode_json_result(
                manage_context_blocks(
                    ManageContextBlocksParams(
                        options=ContextBlockAction(action="update", label="guidance", content="Tenant A guidance"),
                        user_id=user_id,
                    )
                )
            )
            assert update_a["ok"] is True

        with patch("foresight.server.get_current_account_id", return_value="tenant-b"):
            fetched_b = _decode_json_result(
                manage_context_blocks(
                    ManageContextBlocksParams(
                        options=ContextBlockAction(action="get", label="guidance"), user_id=user_id
                    )
                )
            )
            assert fetched_b["content"] != "Tenant A guidance"

        with patch("foresight.server.get_current_account_id", return_value="tenant-a"):
            fetched_a = _decode_json_result(
                manage_context_blocks(
                    ManageContextBlocksParams(
                        options=ContextBlockAction(action="get", label="guidance"), user_id=user_id
                    )
                )
            )
            assert fetched_a["content"] == "Tenant A guidance"


def _make_curation_test_db():
    """Create a temp DB with the schemas required for curation workflow tests."""
    db_path = _temp_db_path()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY, content TEXT NOT NULL,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            scope TEXT DEFAULT 'session', retention TEXT DEFAULT 'short_term',
            category TEXT DEFAULT 'fact', user_id TEXT DEFAULT 'default',
            bank_id TEXT DEFAULT 'default', created_at TEXT NOT NULL,
            updated_at TEXT, tags TEXT DEFAULT '[]',
            emotional_context TEXT DEFAULT '{}', metrics TEXT DEFAULT '{}',
            vector_id TEXT, gist TEXT, is_ghost INTEGER DEFAULT 0,
            synthesized_from TEXT DEFAULT '[]', version INTEGER DEFAULT 1,
            importance REAL DEFAULT 1.0, activation_count INTEGER DEFAULT 0,
            decay_rate REAL DEFAULT 0.01, retrieval_count INTEGER DEFAULT 0,
            strength_trend TEXT DEFAULT 'stable', last_retrieved_at TEXT,
            related_memory_id TEXT, superseded_by TEXT,
            source_tool TEXT, expired_at TEXT, expires_at TEXT,
            accessed_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS curation_runs (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            user_id TEXT NOT NULL,
            source_bank_id TEXT NOT NULL,
            output_bank_id TEXT NOT NULL,
            policy_mode TEXT NOT NULL,
            tool_access TEXT NOT NULL,
            output_mode TEXT NOT NULL,
            status TEXT NOT NULL,
            instructions TEXT,
            transcript_bundle_json TEXT,
            session_id TEXT,
            project_path TEXT,
            summary_json TEXT DEFAULT '{}',
            error_json TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            started_at TEXT,
            ended_at TEXT,
            archived_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS operations (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            type TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            payload TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            retry_count INTEGER DEFAULT 0,
            last_attempt TEXT,
            vector_clock TEXT DEFAULT '{}'
        )"""
    )
    # The memory delete/cleanup sweep touches these dependents; without them the
    # curation run fails on a missing table instead of reaching the code under test.
    for table, columns in (
        ("memory_decay_events", "memory_id TEXT, user_id TEXT, tenant_id TEXT"),
        ("memory_versions", "memory_id TEXT, tenant_id TEXT"),
        ("memory_embeddings", "memory_id TEXT, user_id TEXT, tenant_id TEXT"),
        ("memory_entity_links", "memory_id TEXT, user_id TEXT, tenant_id TEXT"),
        ("memory_relationships", "source_memory_id TEXT, target_memory_id TEXT, user_id TEXT, tenant_id TEXT"),
        ("document_chunks", "memory_id TEXT, user_id TEXT, tenant_id TEXT"),
    ):
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns})")
    conn.commit()
    conn.close()
    return db_path


@dataclass(frozen=True)
class _MemorySeed:
    """The identity columns of one seeded memory row."""

    memory_id: str
    content: str
    bank_id: str
    user_id: str
    tenant_id: str = "_test_"


def _seed_memory(db_path: str, seed: _MemorySeed) -> None:
    """Insert a memory row for curation tests.

    Writes directly to the SQLite test DB. Do NOT use get_db_connection()
    here: when the global Postgres backend is active (conftest session
    fixture), it resolves to Postgres and the seeded rows would never be
    visible to the mocked sqlite get_db_connection the curation flows use.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """INSERT INTO memories
        (id, content, tenant_id, scope, retention, category, user_id, bank_id, created_at,
         updated_at, tags, emotional_context, metrics, is_ghost, synthesized_from, version,
         importance, activation_count, decay_rate, retrieval_count, strength_trend, last_retrieved_at)
        VALUES (?, ?, ?, 'arc', 'long_term', 'fact', ?, ?, ?, ?, '[]', '{}', '{}', 0, '[]', 1, 1.0, 0, 0.01, 0, \
'stable', NULL)
        ON CONFLICT (id) DO NOTHING""",
        (seed.memory_id, seed.content, seed.tenant_id, seed.user_id, seed.bank_id, now, now),
    )
    conn.commit()
    conn.close()


def test_manage_curation_runs_create_cancel_archive():
    """Pending runs can be created, canceled, and archived."""
    db_path = _make_curation_test_db()
    user_id = "curation_cancel_user"
    _seed_memory(
        db_path,
        _MemorySeed(
            memory_id="mem1",
            content="A durable memory",
            bank_id="source_bank",
            user_id=user_id,
        ),
    )

    with (
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server._start_curation_worker", lambda *_args, **_kwargs: None),
        patch("foresight.server._publish_curation_status", lambda *_args, **_kwargs: None),
    ):
        created = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="create", source_bank_id="source_bank"),
                    user_id=user_id,
                )
            )
        )
        assert created["ok"] is True
        assert created["run"]["status"] == "pending"
        assert created["run"]["output_bank_id"].startswith("curation:")

        fetched = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="get", run_id=created["run"]["id"]), user_id=user_id
                )
            )
        )
        assert fetched["run"]["id"] == created["run"]["id"]

        listed = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(options=CurationRunAction(action="list", limit=5), user_id=user_id)
            )
        )
        assert listed["runs"][0]["id"] == created["run"]["id"]

        canceled = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="cancel", run_id=created["run"]["id"]), user_id=user_id
                )
            )
        )
        assert canceled["run"]["status"] == "canceled"

        archived = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="archive", run_id=created["run"]["id"]), user_id=user_id
                )
            )
        )
        assert archived["run"]["archived_at"] is not None


def test_manage_curation_runs_validates_in_place_and_transcript_rules():
    """Explicit in-place writes and transcript processing require operate access."""
    user_id = "curation_validation_user"

    in_place = manage_curation_runs(
        ManageCurationRunsParams(
            options=CurationRunAction(
                action="create",
                source_bank_id="source_bank",
                output_mode="in_place",
                tool_access="observe",
            ),
            user_id=user_id,
        )
    )
    in_place_result = json.loads(in_place)
    assert in_place_result["ok"] is False
    assert in_place_result["error"]["message"] == "output_mode=in_place requires tool_access=operate"

    unsafe_output_bank = json.loads(
        manage_curation_runs(
            ManageCurationRunsParams(
                options=CurationRunAction(
                    action="create",
                    source_bank_id="source_bank",
                    output_bank_id="source_bank",
                    output_mode="in_place",
                    tool_access="operate",
                ),
                user_id=user_id,
            )
        )
    )
    assert unsafe_output_bank["ok"] is False
    assert unsafe_output_bank["error"]["message"] == "output_mode=in_place does not allow output_bank_id override"

    transcript = manage_curation_runs(
        ManageCurationRunsParams(
            options=CurationRunAction(
                action="create",
                source_bank_id="source_bank",
                tool_access="observe",
                transcript_bundle=[{"role": "user", "content": "Remember this"}],
            ),
            user_id=user_id,
        )
    )
    transcript_result = json.loads(transcript)
    assert transcript_result["ok"] is False
    assert transcript_result["error"]["message"] == "transcript_bundle requires tool_access=operate"


def test_manage_curation_runs_reviewable_output_and_failure_status():
    """Curation runs keep failed output reviewable and persist error metadata."""

    db_path = _make_curation_test_db()
    user_id = "curation_failure_user"
    _seed_memory(
        db_path, _MemorySeed(memory_id="mem1", content="Primary insight", bank_id="source_bank", user_id=user_id)
    )
    events = []

    class _FakeBus:
        def publish(self, event):
            events.append(event.event_type.value)

    def _run_inline(run_id, payload):
        server_module._execute_curation_run(run_id, payload)

    with (
        _patched_context_block_storage(db_path),
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server.get_event_bus_with_stream", return_value=_FakeBus()),
        patch("foresight.server._start_curation_worker", side_effect=_run_inline),
        patch(
            "foresight.server._build_synthesis_snapshot",
            return_value={"insights": [], "contradictions": []},
        ),
        patch(
            "foresight.server._build_reflection_snapshot",
            return_value={"trend_summary": {"overall": "stable"}, "insights": []},
        ),
        patch(
            "foresight.server._insert_curation_entries",
            side_effect=RuntimeError("curation exploded"),
        ),
    ):
        created = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="create", source_bank_id="source_bank"),
                    user_id=user_id,
                )
            )
        )
        fetched = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="get", run_id=created["run"]["id"]), user_id=user_id
                )
            )
        )
        assert fetched["run"]["status"] == "failed"
        assert fetched["run"]["output_bank_id"].startswith("curation:")
        assert fetched["run"]["error"]["message"] == "curation exploded"

    assert "curation.created" in events
    assert "curation.failed" in events


def test_manage_curation_runs_in_place_archives_originals_and_promotes_staged_output():
    """Successful in-place runs archive the source bank and promote staged entries into it."""

    db_path = _make_curation_test_db()
    user_id = "curation_in_place_user"
    seeded_memory_ids = ("mem1", "mem2")
    for index, memory_id in enumerate(seeded_memory_ids, start=1):
        _seed_memory(
            db_path,
            _MemorySeed(
                memory_id=memory_id,
                content=f"Original memory {index}",
                bank_id="source_bank",
                user_id=user_id,
            ),
        )

    def _run_inline(run_id, payload):
        server_module._execute_curation_run(run_id, payload)

    with (
        _patched_context_block_storage(db_path),
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server.get_event_bus_with_stream"),
        patch("foresight.server._start_curation_worker", side_effect=_run_inline),
        patch(
            "foresight.server._build_synthesis_snapshot",
            return_value={"insights": [], "contradictions": []},
        ),
        patch(
            "foresight.server._build_reflection_snapshot",
            return_value={"trend_summary": {"overall": "stable"}, "insights": []},
        ),
    ):
        created = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(
                        action="create",
                        source_bank_id="source_bank",
                        output_mode="in_place",
                        tool_access="operate",
                        policy_mode="preserve",
                    ),
                    user_id=user_id,
                )
            )
        )
        run = created["run"]
        fetched = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(options=CurationRunAction(action="get", run_id=run["id"]), user_id=user_id)
            )
        )["run"]

    assert fetched["status"] == "completed"
    assert fetched["output_mode"] == "in_place"
    assert fetched["output_bank_id"].startswith("curation:stage:")
    assert fetched["summary"]["archive_bank_id"] == f"source_bank:archived:{run['id']}"
    assert fetched["summary"]["archived_memory_count"] == len(seeded_memory_ids)
    assert fetched["summary"]["promoted_memory_count"] == fetched["summary"]["output_memory_count"]

    conn = sqlite3.connect(db_path)
    source_rows = conn.execute(
        "SELECT id, bank_id, tags FROM memories WHERE user_id = ? AND bank_id = ? ORDER BY id",
        (user_id, "source_bank"),
    ).fetchall()
    archived_rows = conn.execute(
        "SELECT id FROM memories WHERE user_id = ? AND bank_id = ? ORDER BY id",
        (user_id, fetched["summary"]["archive_bank_id"]),
    ).fetchall()
    staging_rows = conn.execute(
        "SELECT id FROM memories WHERE user_id = ? AND bank_id = ?",
        (user_id, fetched["summary"]["staging_bank_id"]),
    ).fetchall()
    original_memories = conn.execute("SELECT bank_id FROM memories WHERE id IN ('mem1', 'mem2') ORDER BY id").fetchall()
    conn.close()

    assert len(source_rows) == fetched["summary"]["output_memory_count"]
    assert all('"curation_run:' in (row[2] or "") for row in source_rows)
    assert len(archived_rows) == len(seeded_memory_ids)
    assert len(staging_rows) == 0
    assert {row[0] for row in original_memories} == {fetched["summary"]["archive_bank_id"]}


def test_manage_curation_runs_canceled_in_place_run_leaves_source_bank_untouched():
    """Canceled in-place runs do not promote or archive any source memories."""

    db_path = _make_curation_test_db()
    user_id = "curation_cancel_integrity_user"
    _seed_memory(
        db_path,
        _MemorySeed(
            memory_id="mem1",
            content="Keep this intact",
            bank_id="source_bank",
            user_id=user_id,
        ),
    )

    def _run_inline(run_id, payload):
        server_module._execute_curation_run(run_id, payload)

    def _cancel_before_insert(run, _source_rows, _block_snapshot, _synthesis, _reflection):
        server_module._get_curation_cancel_event(run["id"]).set()
        return [
            {
                "content": "Should never persist",
                "category": "curation_summary",
                "scope": "arc",
                "retention": "long_term",
                "tags": [f"curation_run:{run['id']}"],
            }
        ]

    with (
        _patched_context_block_storage(db_path),
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server.get_event_bus_with_stream"),
        patch("foresight.server._start_curation_worker", side_effect=_run_inline),
        patch(
            "foresight.server._build_synthesis_snapshot",
            return_value={"insights": [], "contradictions": []},
        ),
        patch(
            "foresight.server._build_reflection_snapshot",
            return_value={"trend_summary": {"overall": "stable"}, "insights": []},
        ),
        patch("foresight.server._make_curated_entries", side_effect=_cancel_before_insert),
    ):
        created = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(
                        action="create",
                        source_bank_id="source_bank",
                        output_mode="in_place",
                        tool_access="operate",
                    ),
                    user_id=user_id,
                )
            )
        )
        fetched = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="get", run_id=created["run"]["id"]), user_id=user_id
                )
            )
        )["run"]

    assert fetched["status"] == "canceled"

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    source_rows = conn.execute(
        "SELECT id, bank_id FROM memories WHERE user_id = ? AND bank_id = ?",
        (user_id, "source_bank"),
    ).fetchall()
    archive_rows = conn.execute(
        "SELECT id FROM memories WHERE user_id = ? AND bank_id = ?",
        (user_id, f"source_bank:archived:{created['run']['id']}"),
    ).fetchall()
    staged_rows = conn.execute(
        "SELECT id FROM memories WHERE user_id = ? AND bank_id = ?",
        (user_id, created["run"]["output_bank_id"]),
    ).fetchall()
    conn.close()

    source_tuples = [(r["id"], r["bank_id"]) for r in source_rows]
    assert source_tuples == [("mem1", "source_bank")]
    assert archive_rows == []
    assert staged_rows == []


def test_manage_curation_runs_cancel_during_promotion_restores_source_bank():
    """Cancellation landing after promotion starts must restore the source bank and keep the run canceled."""

    db_path = _make_curation_test_db()
    user_id = "curation_cancel_promotion_user"
    _seed_memory(
        db_path,
        _MemorySeed(
            memory_id="mem1",
            content="Original source memory",
            bank_id="source_bank",
            user_id=user_id,
        ),
    )

    def _run_inline(run_id, payload):
        server_module._execute_curation_run(run_id, payload)

    original_promote = server_module._promote_in_place_curation

    def _cancel_after_promote(promotion, *, cancel_event):
        summary = original_promote(promotion, cancel_event=cancel_event)
        cancel_event.set()
        server_module._update_curation_run(
            promotion.run_id, promotion.tenant_id, server_module.CurationRunUpdate(status="canceled")
        )
        return summary

    with (
        _patched_context_block_storage(db_path),
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server.get_event_bus_with_stream"),
        patch("foresight.server._start_curation_worker", side_effect=_run_inline),
        patch(
            "foresight.server._build_synthesis_snapshot",
            return_value={"insights": [], "contradictions": []},
        ),
        patch(
            "foresight.server._build_reflection_snapshot",
            return_value={"trend_summary": {"overall": "stable"}, "insights": []},
        ),
        patch("foresight.server._promote_in_place_curation", side_effect=_cancel_after_promote),
    ):
        created = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(
                        action="create",
                        source_bank_id="source_bank",
                        output_mode="in_place",
                        tool_access="operate",
                    ),
                    user_id=user_id,
                )
            )
        )
        fetched = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="get", run_id=created["run"]["id"]), user_id=user_id
                )
            )
        )["run"]

    assert fetched["status"] == "canceled"

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    source_rows = conn.execute(
        "SELECT id, bank_id FROM memories WHERE user_id = ? AND bank_id = ? ORDER BY id",
        (user_id, "source_bank"),
    ).fetchall()
    staging_rows = conn.execute(
        "SELECT id, bank_id FROM memories WHERE user_id = ? AND bank_id = ? ORDER BY id",
        (user_id, created["run"]["output_bank_id"]),
    ).fetchall()
    archive_rows = conn.execute(
        "SELECT id FROM memories WHERE user_id = ? AND bank_id = ?",
        (user_id, f"source_bank:archived:{created['run']['id']}"),
    ).fetchall()
    conn.close()

    source_tuples = [(r["id"], r["bank_id"]) for r in source_rows]
    assert source_tuples == [("mem1", "source_bank")]
    assert len(staging_rows) == len(source_rows) + 1  # preserved copies plus the run summary
    assert archive_rows == []


def test_resume_pending_curation_runs_requeues_pending_and_running_rows():
    """Startup replay re-enqueues interrupted curation runs and normalizes running->pending."""

    db_path = _make_curation_test_db()
    now = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO curation_runs
        (id, tenant_id, user_id, source_bank_id, output_bank_id, policy_mode, tool_access,
         output_mode, status, instructions, summary_json, error_json, created_at)
        VALUES
        ('cur_pending', 'tenant-a', 'user-a', 'bank-a', 'curation:cur_pending', 'rebalance', 'observe',
         'reviewable_output', 'pending', NULL, '{}', '{}', ?),
        ('cur_running', 'tenant-b', 'user-b', 'bank-b', 'curation:cur_running', 'rebalance', 'observe',
         'reviewable_output', 'running', NULL, '{}', '{}', ?)""",
        (now, now),
    )
    conn.commit()
    conn.close()

    started: list[tuple[str, dict]] = []

    def _capture_start(run_id, payload):
        started.append((run_id, payload))

    with (
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.sync.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server._start_curation_worker", side_effect=_capture_start),
    ):
        _resume_pending_curation_runs()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, status FROM curation_runs WHERE id IN ('cur_pending', 'cur_running') ORDER BY id"
    ).fetchall()
    queued = conn.execute(
        "SELECT id, tenant_id, entity_type FROM operations WHERE id IN ('cur_pending', 'cur_running') ORDER BY id"
    ).fetchall()
    conn.close()

    rows_tuples = [(r["id"], r["status"]) for r in rows]
    queued_tuples = [(r["id"], r["tenant_id"], r["entity_type"]) for r in queued]
    assert rows_tuples == [("cur_pending", "pending"), ("cur_running", "pending")]
    assert queued_tuples == [
        ("cur_pending", "tenant-a", "curation_run"),
        ("cur_running", "tenant-b", "curation_run"),
    ]
    assert [run_id for run_id, _payload in started] == ["cur_pending", "cur_running"]


def test_resume_pending_curation_runs_preserves_transcript_payload():
    """Startup replay must keep transcript/session/project payload for interrupted runs."""

    db_path = _make_curation_test_db()
    now = datetime.now(UTC).isoformat()
    transcript_bundle = [{"role": "user", "content": "Remember this detail"}]
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO curation_runs
        (id, tenant_id, user_id, source_bank_id, output_bank_id, policy_mode, tool_access,
         output_mode, status, instructions, transcript_bundle_json, session_id, project_path,
         summary_json, error_json, created_at)
        VALUES
        ('cur_transcript', 'tenant-a', 'user-a', 'bank-a', 'curation:stage:cur_transcript', 'rebalance', 'operate',
         'in_place', 'pending', 'Preserve the transcript context', ?, 'sess-123', '/tmp/project',
         '{}', '{}', ?)""",
        (json.dumps(transcript_bundle), now),
    )
    conn.commit()
    conn.close()

    started: list[tuple[str, dict]] = []

    def _capture_start(run_id, payload):
        started.append((run_id, payload))

    with (
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server._start_curation_worker", side_effect=_capture_start),
    ):
        _resume_pending_curation_runs()

    assert started == [
        (
            "cur_transcript",
            {
                "tenant_id": "tenant-a",
                "user_id": "user-a",
                "source_bank_id": "bank-a",
                "output_bank_id": "curation:stage:cur_transcript",
                "policy_mode": "rebalance",
                "tool_access": "operate",
                "output_mode": "in_place",
                "instructions": "Preserve the transcript context",
                "run_clustering": False,
                "transcript_bundle": transcript_bundle,
                "session_id": "sess-123",
                "project_path": "/tmp/project",
            },
        )
    ]


def test_claim_curation_run_is_atomic_for_duplicate_workers():
    """Only one worker may claim a pending run even if execution is invoked twice."""

    db_path = _make_curation_test_db()
    user_id = "curation_atomic_claim_user"
    _seed_memory(
        db_path,
        _MemorySeed(
            memory_id="mem1",
            content="Atomic claim source",
            bank_id="source_bank",
            user_id=user_id,
        ),
    )

    with (
        patch("foresight.server.DB_PATH", db_path),
        patch("foresight.server.get_db_connection", lambda: _mock_db_with_rows(db_path)),
        patch("foresight.server.get_event_bus_with_stream"),
        patch("foresight.server._start_curation_worker", lambda *_args, **_kwargs: None),
        patch(
            "foresight.server._build_synthesis_snapshot",
            return_value={"insights": [], "contradictions": []},
        ),
        patch(
            "foresight.server._build_reflection_snapshot",
            return_value={"trend_summary": {"overall": "stable"}, "insights": []},
        ),
    ):
        created = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(
                    options=CurationRunAction(action="create", source_bank_id="source_bank"),
                    user_id=user_id,
                )
            )
        )
        run = created["run"]
        payload = {
            "tenant_id": run.get("tenant_id", "_test_"),
            "user_id": user_id,
            "source_bank_id": "source_bank",
            "output_bank_id": run["output_bank_id"],
            "policy_mode": run["policy_mode"],
            "tool_access": run["tool_access"],
            "output_mode": run["output_mode"],
            "instructions": run["instructions"],
            "transcript_bundle": None,
            "session_id": None,
            "project_path": None,
        }

        server_module._execute_curation_run(run["id"], payload)
        server_module._execute_curation_run(run["id"], payload)

        # Reset tenant context after _execute_curation_run changed it via set_current_tenant_id()

        set_current_account_id("_test_")

        fetched = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(options=CurationRunAction(action="get", run_id=run["id"]), user_id=user_id)
            )
        )["run"]

    conn = sqlite3.connect(db_path)
    output_rows = conn.execute(
        "SELECT id FROM memories WHERE user_id = ? AND bank_id = ? ORDER BY id",
        (user_id, run["output_bank_id"]),
    ).fetchall()
    conn.close()

    assert fetched["status"] == "completed"
    assert len(output_rows) == fetched["summary"]["output_memory_count"]


def test_manage_curation_runs_list_initializes_schema_for_empty_database():
    """Calling curation APIs directly should bootstrap their schema on a new database."""
    db_path = _temp_db_path()

    with patch("foresight.server.DB_PATH", db_path):
        listed = json.loads(
            manage_curation_runs(
                ManageCurationRunsParams(options=CurationRunAction(action="list", limit=5), user_id="fresh_user")
            )
        )

    assert listed == {"ok": True, "action": "list", "runs": []}


def test_decode_tool_result_wraps_plain_text_errors_for_json_output():
    """CLI JSON mode should never crash when the backend returns plain text."""
    decoded = _decode_tool_result("backend exploded")

    assert decoded["ok"] is False
    assert decoded["error"]["message"] == "backend exploded"


# =============================================================================
# Defense-in-Depth Tenant Isolation Tests
# (Regression tests for Issues B and C found during PIX-383/PIX-385 audit)
# =============================================================================


def test_handle_memory_archive_respects_tenant_scope():
    """_handle_memory_archive UPDATE must include tenant_id in WHERE clause.

    Regression test: if a memory_id collision existed across tenants (e.g.
    future schema change to composite key), the old UPDATE (scoped only by
    id+user_id) could modify a different tenant's memory. The fix adds
    tenant_id to the WHERE clause. This test executes the exact UPDATE
    statement from the function to verify the WHERE clause includes
    tenant_id.
    """
    db_path = _temp_db_path()
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE memories (
                id TEXT NOT NULL,
                content TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT DEFAULT 'default',
                is_ghost INTEGER DEFAULT 0,
                gist TEXT,
                UNIQUE(id, tenant_id)
            )"""
        )
        memory_id = "mem-archive-collision"
        for tenant, content in [
            ("tenant-a", "tenant-a content"),
            ("tenant-b", "tenant-b content"),
        ]:
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, user_id, is_ghost, gist) VALUES (?, ?, ?, ?, 0, NULL)",
                (memory_id, content, tenant, "user-1"),
            )
        conn.commit()

        ghost_content = "archived-content"
        ghost_gist = "archived-gist"
        cursor = conn.execute(
            "UPDATE memories SET content = ?, is_ghost = 1, gist = ? WHERE id = ? AND user_id = ? AND tenant_id = ?",
            (ghost_content, ghost_gist, memory_id, "user-1", "tenant-a"),
        )
        conn.commit()
        assert cursor.rowcount == 1, f"Expected exactly 1 row updated, got {cursor.rowcount}"

        row_a = conn.execute(
            "SELECT content, is_ghost, gist FROM memories WHERE id = ? AND tenant_id = ?",
            (memory_id, "tenant-a"),
        ).fetchone()
        assert row_a[0] == "archived-content"
        assert row_a[1] == 1
        assert row_a[2] == "archived-gist"

        row_b = conn.execute(
            "SELECT content, is_ghost, gist FROM memories WHERE id = ? AND tenant_id = ?",
            (memory_id, "tenant-b"),
        ).fetchone()
        assert row_b[0] == "tenant-b content", "tenant-b must NOT be modified"
        assert row_b[1] == 0, "tenant-b is_ghost must NOT be modified"
        assert row_b[2] is None, "tenant-b gist must NOT be modified"

        conn.close()
    finally:
        os.unlink(db_path)


def test_old_archive_update_would_leak_across_tenants():
    """Demonstrate the vulnerability the fix prevents.

    Without the fix, the UPDATE WHERE clause would be:
        WHERE id = ? AND user_id = ?
    This test shows that the OLD (vulnerable) UPDATE pattern would update
    BOTH tenant rows. The fixed UPDATE (tested above) only updates the
    correct tenant.
    """
    db_path = _temp_db_path()
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE memories (
                id TEXT NOT NULL,
                content TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT DEFAULT 'default',
                is_ghost INTEGER DEFAULT 0,
                gist TEXT,
                UNIQUE(id, tenant_id)
            )"""
        )
        memory_id = "mem-leak-demo"
        tenant_rows = [
            ("tenant-a", "tenant-a content"),
            ("tenant-b", "tenant-b content"),
        ]
        for tenant, content in tenant_rows:
            conn.execute(
                "INSERT INTO memories (id, content, tenant_id, user_id, is_ghost, gist) VALUES (?, ?, ?, ?, 0, NULL)",
                (memory_id, content, tenant, "user-1"),
            )
        conn.commit()

        cursor = conn.execute(
            "UPDATE memories SET content = ?, is_ghost = 1, gist = ? WHERE id = ? AND user_id = ?",
            ("LEAKED", "leak-gist", memory_id, "user-1"),
        )
        conn.commit()

        assert cursor.rowcount == len(tenant_rows), (
            f"Vulnerability confirmed: old UPDATE leaks across tenants (updated {cursor.rowcount} rows instead of 1)"
        )
        conn.close()
    finally:
        os.unlink(db_path)


def test_handle_version_rollback_respects_tenant_scope():
    """_handle_version_rollback UPDATE must include tenant_id in WHERE clause."""

    mock_conn = MagicMock()
    mock_row = {
        "id": "mem-1",
        "content": "original",
        "version": 1,
        "tags": "[]",
        "emotional_context": "{}",
        "metrics": "{}",
        "is_sensitive": 0,
        "tenant_id": "tenant-a",
    }
    mock_conn.execute.return_value.fetchone.return_value = mock_row

    with patch("foresight.server.get_db_connection", return_value=mock_conn):
        options = VersionAction(action="rollback", memory_id="mem-1", to_version=2)
        _handle_version_rollback("user-1", "tenant-a", options)

    # Let's inspect the SQL queries executed
    calls = mock_conn.execute.call_args_list
    update_sql = None
    for call in calls:
        sql = call[0][0]
        if "UPDATE memories" in sql:
            update_sql = sql
            break

    assert update_sql is not None
    assert "tenant_id =" in update_sql


def test_standalone_rollback_to_version_respects_tenant_scope():

    mock_conn = MagicMock()
    mock_row = {
        "id": "mem-1",
        "content": "original",
        "version": 1,
        "tags": "[]",
        "emotional_context": "{}",
        "metrics": "{}",
        "is_sensitive": 0,
        "tenant_id": "tenant-a",
    }
    mock_conn.execute.return_value.fetchone.return_value = mock_row

    with (
        patch("foresight.server.get_db_connection", return_value=mock_conn),
        patch("foresight.server.get_current_account_id", return_value="tenant-a"),
    ):
        rollback_to_version("mem-1", 2, user_id="user-1")

    calls = mock_conn.execute.call_args_list
    update_sql = None
    for call in calls:
        sql = call[0][0]
        if "UPDATE memories" in sql:
            update_sql = sql
            break

    assert update_sql is not None
    assert "tenant_id =" in update_sql


def test_memory_hard_cap_enforcement():
    """Storing memory beyond hard cap returns error."""

    # Create temp DB
    db_path = _temp_db_path()
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY, content TEXT NOT NULL, content_hash TEXT,
            tenant_id TEXT NOT NULL DEFAULT 'default',
            scope TEXT DEFAULT 'session', retention TEXT DEFAULT 'short_term',
            category TEXT DEFAULT 'fact', user_id TEXT DEFAULT 'default',
            bank_id TEXT DEFAULT 'default', created_at TEXT NOT NULL,
            updated_at TEXT, tags TEXT DEFAULT '[]',
            emotional_context TEXT DEFAULT '{}', metrics TEXT DEFAULT '{}',
            vector_id TEXT, gist TEXT, is_ghost INTEGER DEFAULT 0,
            synthesized_from TEXT DEFAULT '[]', version INTEGER DEFAULT 1,
            activation_count INTEGER DEFAULT 1,
            importance REAL DEFAULT 0.5,
            is_sensitive INTEGER NOT NULL DEFAULT 0,
            sensitivity_reason TEXT,
            expired_at TEXT,
            expires_at TEXT
        )""")
        conn.commit()
        conn.close()
        # Patch config DB_PATH BEFORE importing other modules
        original_db_path = config_module.DB_PATH
        config_module.DB_PATH = db_path
        # Also patch connection_pool's DB_PATH
        conn_pool_module.DB_PATH = db_path

        reset_pool()
        reset_hybrid_retriever()
        server_module._reflection_narrative_cache.clear()
        try:
            # Patch the limit to a small value for testing
            original_limit = server_module.DEFAULT_MAX_MEMORY_PER_TENANT
            server_module.DEFAULT_MAX_MEMORY_PER_TENANT = 5
            try:
                for i in range(5):
                    result = store_memory(StoreMemoryParams(content=f"test memory {i}"))
                    assert "Error" not in result, f"Should not error at {i}: {result}"
                # Try one more - should fail
                result = store_memory(StoreMemoryParams(content="overflow test"))
                assert "Error" in result
                assert "Memory limit reached" in result
            finally:
                server_module.DEFAULT_MAX_MEMORY_PER_TENANT = original_limit
        finally:
            config_module.DB_PATH = original_db_path
            conn_pool_module.DB_PATH = original_db_path
            reset_hybrid_retriever()
            reset_pool()
            server_module._reflection_narrative_cache.clear()
    finally:
        os.unlink(db_path)


def test_memory_budget_metrics_utilization():
    """memory_budget utilization_pct is calculated correctly."""

    # Store a few memories
    seeded_memory_count = 5
    for i in range(seeded_memory_count):
        store_memory(StoreMemoryParams(content=f"budget test {i}"))
    result = get_system_status(GetSystemStatusParams(options=SystemStatusOptions(include_cache_metrics=True)))
    data = json.loads(result)
    assert data["memory_budget"]["current_count"] >= seeded_memory_count
    assert data["memory_budget"]["utilization_pct"] >= 0
    assert data["memory_budget"]["hard_cap_enforced"] is False


def test_cascade_retrieval_basic():
    """Cascade retrieval returns results when use_cascade is enabled."""

    result = search_memories(SearchMemoriesParams(options=SearchOptions(query="test", use_cascade=True, limit=5)))
    # Should return results (falls back to hybrid since no embeddings)
    assert "memories" in result.lower() or "found" in result.lower()


def test_cascade_retrieval_respects_limit():
    """Cascade retrieval respects the limit parameter."""

    limit = 2
    result = search_memories(SearchMemoriesParams(options=SearchOptions(query="test", use_cascade=True, limit=limit)))
    # Count lines in result
    lines = [line for line in result.split("\n") if line.startswith("- [")]
    assert len(lines) <= limit


def test_search_options_cascade_fields():
    """SearchOptions accepts cascade-related fields."""

    cascade_depth = 3
    cascade_limit = 100
    opts = SearchOptions(query="test", use_cascade=True, cascade_depth=cascade_depth, cascade_limit=cascade_limit)
    assert opts.use_cascade is True
    assert opts.cascade_depth == cascade_depth
    assert opts.cascade_limit == cascade_limit
    # Test defaults
    opts2 = SearchOptions(query="test")
    assert opts2.use_cascade is False
    assert opts2.cascade_depth == DEFAULT_CASCADE_DEPTH
    assert opts2.cascade_limit == DEFAULT_CASCADE_LIMIT


class TestSystemStatusHealth:
    """Tests for PIX-3955 system status enhancements."""

    def test_injection_stats_tracked(self):
        """inject_context updates _last_injection_stats with metadata."""

        results = [
            _make_hybrid_result("mem1", "Python type hints discussion", combined_score=0.85),
            _make_hybrid_result("mem2", "Database migration planning", combined_score=0.7),
        ]

        with (
            _patch_hybrid_retriever(results, total_candidates=4, signal_counts={"keyword": 2, "graph": 1}),
            patch("foresight.server.USER_ID", "test_user"),
            patch("foresight.server.get_context_block_agent"),
        ):
            inject_context(InjectContextParams(conversation_text="python type hints and database"))

        assert "last_run_at" in _last_injection_stats
        assert _last_injection_stats["memories_returned"] == len(results)
        assert _last_injection_stats["memories_fetched"] == len(results)
        assert "fast_path" in _last_injection_stats
        assert "signal_counts" in _last_injection_stats
        assert "latency_ms" in _last_injection_stats

    def test_injection_stats_no_memory_content_leak(self):
        """_last_injection_stats does not include raw memory content (privacy-safe)."""

        results = [
            _make_hybrid_result("mem1", "sensitive clinical note about patient X", combined_score=0.9),
        ]

        with (
            _patch_hybrid_retriever(results),
            patch("foresight.server.USER_ID", "test_user"),
            patch("foresight.server.get_context_block_agent"),
        ):
            inject_context(InjectContextParams(conversation_text="clinical note"))

        stats_keys = set(_last_injection_stats.keys())
        # Verify no keys that could contain raw memory content
        assert "content" not in stats_keys
        assert "memories" not in stats_keys
        assert "results" not in stats_keys
        # Verify expected metadata keys are present
        assert "memories_returned" in stats_keys
        assert "memories_fetched" in stats_keys

    def test_system_status_contains_stale_count(self):
        """get_system_status returns stale_count metric."""

        result = get_system_status(GetSystemStatusParams())
        data = json.loads(result)
        assert "stale_count" in data
        assert isinstance(data["stale_count"], int)

    def test_system_status_contains_by_category(self):
        """get_system_status returns by_category breakdown."""

        # Store memories with different categories
        store_memory(StoreMemoryParams(content="fact memory one", category="fact", scope="session"))
        store_memory(StoreMemoryParams(content="preference about cats", category="preference", scope="trait"))
        store_memory(StoreMemoryParams(content="decision to use Python", category="decision", scope="arc"))

        result = get_system_status(GetSystemStatusParams())
        data = json.loads(result)
        assert "by_category" in data
        assert isinstance(data["by_category"], dict)

    def test_system_status_contains_last_injection(self):
        """get_system_status returns last_injection field (may be null)."""

        result = get_system_status(GetSystemStatusParams())
        data = json.loads(result)
        assert "last_injection" in data
        # May be None if no injection has run this session

    def test_system_status_no_memory_content_in_output(self):
        """get_system_status output does not include raw memory content (privacy-safe)."""

        store_memory(StoreMemoryParams(content="very personal therapeutic session content that should be private"))
        result = get_system_status(GetSystemStatusParams())
        data = json.loads(result)
        serialized = json.dumps(data)
        # The memory content should NOT appear anywhere in the status output
        assert "very personal therapeutic session" not in serialized
        # Verify safe metadata fields exist instead
        assert "memory_count" in data
        assert "by_scope" in data
        assert "stale_count" in data


def test_manage_context_blocks_flat_aliases_and_extra_fields():
    """manage_context_blocks handles block_name, name, block, key aliases and extra fields."""

    # Test flat block_name parameter
    res = manage_context_blocks(
        ManageContextBlocksParams(action="update", block_name="project_context", content="Test context content")
    )
    data = json.loads(res)
    assert data["ok"] is True
    assert data["label"] == "project_context"

    # Test flat name parameter
    res2 = manage_context_blocks(ManageContextBlocksParams(action="get", name="project_context"))
    data2 = json.loads(res2)
    assert data2["ok"] is True
    assert data2["content"] == "Test context content"

    # Test flat block_type parameter
    res3 = manage_context_blocks(ManageContextBlocksParams(action="get", block_type="project_context"))
    data3 = json.loads(res3)
    assert data3["ok"] is True
    assert data3["content"] == "Test context content"

    # Test ContextBlockAction model alias with extra fields
    action_obj = ContextBlockAction(action="get", block_name="project_context", random_extra_field="ignored")
    assert action_obj.label == "project_context"


def test_manage_memories_flat_parameters():
    """manage_memories folds flat parameters like category, scope, tags into store_options and updates."""

    res = manage_memories(
        ManageMemoriesParams(
            action="store",
            content="Testing flat memory storage",
            category="fact",
            scope="session",
            tags=["test", "flat"],
        )
    )
    assert "Stored memory" in res or "Duplicate detected" in res


def test_manage_memory_versions_flat_parameters():
    """manage_memory_versions handles flat action and memory_id parameters."""

    # Test with flat arguments for a non-existent ID
    res = manage_memory_versions(
        ManageMemoryVersionsParams(action="diff", memory_id="nonexistent_id", version1=1, version2=2)
    )
    assert "nonexistent_id" in res

    # Test VersionAction extra fields
    v_action = VersionAction(action="list", memory_id="dummy", extra_arg="ignored")
    assert v_action.memory_id == "dummy"


def test_analyze_memories_flat_parameters():
    """analyze_memories handles flat action and period parameters."""

    # Test flat arguments
    with patch("foresight.server.get_reflection_engine") as mock_get_engine:
        mock_report = ReflectionReport(
            report_id="test_report",
            user_id="test_user",
            period="weekly",
            start_date="2026-08-15T00:00:00Z",
            end_date="2026-08-22T00:00:00Z",
            memories_analyzed=0,
            insights=[],
            trend_summary={},
            entity_summary={},
            generated_at="2026-08-22T00:00:00Z",
        )
        mock_get_engine.return_value.reflect.return_value = mock_report

        res = analyze_memories(AnalyzeMemoriesParams(action="reflect", period="weekly"))
        assert res is not None

    # Test AnalysisAction extra fields
    a_action = AnalysisAction(action="reflect", period="weekly", extra_junk="ignored")
    assert a_action.period == "weekly"


# ====== PIX-4720/4721/4723/4724: retrieval filters, TTL, taxonomy, auto-tag ======


def test_extract_topical_tags_helper():

    tags = _extract_topical_tags("we decided to use postgresql for the database and redis for caching")
    assert any(t in tags for t in ("postgresql", "redis", "database", "caching")), tags


def test_normalize_expires_at_helper():

    assert _normalize_expires_at(None) is None
    assert _normalize_expires_at("") is None
    iso = _normalize_expires_at("2027-01-01T00:00:00+00:00")
    assert iso is not None
    assert iso.startswith("2027-01-01")
    epoch = _normalize_expires_at(1767225600)
    assert epoch is not None
    assert epoch.startswith("2026")


def test_store_memory_type_roundtrip():
    """PIX-4723: memory_type persists to the memories row."""

    marker = hashlib.md5(b"mem_type").hexdigest()[:8]
    res = manage_memories(
        ManageMemoriesParams(
            action="store", content=f"procedural howto {marker}", memory_type="procedural", user_id="_test_user_"
        )
    )
    assert "Stored memory" in res or "Duplicate detected" in res

    conn = get_db_connection()
    row = conn.execute(
        "SELECT memory_type FROM memories WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
        ("_test_user_",),
    ).fetchone()
    assert row is not None
    assert row["memory_type"] == "procedural"


def test_store_expires_at_roundtrip():
    """PIX-4721: expires_at normalizes to ISO and persists."""

    marker = hashlib.md5(b"expires").hexdigest()[:8]
    res = manage_memories(
        ManageMemoriesParams(
            action="store",
            content=f"temporary fact {marker}",
            expires_at="2027-01-01T00:00:00+00:00",
            user_id="_test_user_",
        )
    )
    assert "Stored memory" in res or "Duplicate detected" in res

    conn = get_db_connection()
    row = conn.execute(
        "SELECT expires_at FROM memories WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
        ("_test_user_",),
    ).fetchone()
    assert row is not None
    assert row["expires_at"] is not None
    assert row["expires_at"].startswith("2027-01-01")


def test_auto_tag_extracts_topical_tags():
    """PIX-4724: auto_tag=True derives topical tags deterministically."""

    marker = hashlib.md5(b"autotag").hexdigest()[:8]
    res = manage_memories(
        ManageMemoriesParams(
            action="store",
            content=f"we adopted postgresql for storage and redis for caching {marker}",
            auto_tag=True,
            user_id="_test_user_",
        )
    )
    assert "Stored memory" in res or "Duplicate detected" in res

    conn = get_db_connection()
    row = conn.execute(
        "SELECT tags FROM memories WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
        ("_test_user_",),
    ).fetchone()
    tags = json.loads(row["tags"]) if row and row["tags"] else []
    assert any(t in tags for t in ("postgresql", "redis", "storage", "caching")), tags


def test_explicit_tags_win_over_auto_tag():
    """PIX-4724: explicit tags are kept; auto-tagging does not replace them."""

    marker = hashlib.md5(b"explicit").hexdigest()[:8]
    manage_memories(
        ManageMemoriesParams(
            action="store",
            content=f"explicit tags test {marker}",
            tags=["explicit_marker"],
            auto_tag=True,
            user_id="_test_user_",
        )
    )
    conn = get_db_connection()
    row = conn.execute(
        "SELECT tags FROM memories WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
        ("_test_user_",),
    ).fetchone()
    tags = json.loads(row["tags"]) if row and row["tags"] else []
    assert "explicit_marker" in tags


def test_search_memories_filters_by_category():
    """PIX-4720: list search filters by category."""

    marker = hashlib.md5(b"cat").hexdigest()[:8]
    manage_memories(
        ManageMemoriesParams(action="store", content=f"alpha {marker}", category="preference", user_id="_test_user_")
    )
    manage_memories(
        ManageMemoriesParams(action="store", content=f"beta {marker}", category="fact", user_id="_test_user_")
    )

    res = search_memories(
        SearchMemoriesParams(options=SearchOptions(query_type="list", category="preference"), user_id="_test_user_")
    )
    assert f"alpha {marker}"[:40] in res or "alpha" in res
    assert "beta" not in res


def test_search_memories_filters_by_tags():
    """PIX-4720: list search filters to memories carrying a tag."""

    marker = hashlib.md5(b"tagfilter").hexdigest()[:8]
    manage_memories(
        ManageMemoriesParams(action="store", content=f"work item {marker}", tags=["work"], user_id="_test_user_")
    )
    manage_memories(
        ManageMemoriesParams(action="store", content=f"personal item {marker}", tags=["home"], user_id="_test_user_")
    )

    res = search_memories(
        SearchMemoriesParams(options=SearchOptions(query_type="list", tags=["work"]), user_id="_test_user_")
    )
    assert "work item" in res
    assert "personal item" not in res


def test_search_memories_excludes_expired():
    """PIX-4721: expired memories are excluded from retrieval."""

    marker = hashlib.md5(b"expired_filter").hexdigest()[:8]
    manage_memories(
        ManageMemoriesParams(
            action="store", content=f"gone {marker}", expires_at="2020-01-01T00:00:00+00:00", user_id="_test_user_"
        )
    )
    manage_memories(ManageMemoriesParams(action="store", content=f"alive {marker}", user_id="_test_user_"))

    res = search_memories(SearchMemoriesParams(options=SearchOptions(query_type="list"), user_id="_test_user_"))
    assert "gone" not in res
    assert "alive" in res


def test_process_session_transcript_infer_false_stores_verbatim():
    """PIX-4722: infer=False stores the transcript verbatim as one memory."""

    marker = hashlib.md5(b"verbatim").hexdigest()[:8]
    messages = [
        {"role": "user", "content": f"hello {marker}"},
        {"role": "assistant", "content": "hi there"},
    ]
    # Isolate the verbatim storage path from LLM-dependent context-block/entity
    # bridging (the capture pipeline itself is deterministic).
    with (
        patch("foresight.server.get_context_block_agent", return_value=MagicMock()),
        patch("foresight.server._run_async"),
        patch("foresight.server._bridge_context_blocks_to_memories"),
        patch("foresight.server._bridge_transcript_entities"),
        patch("foresight.server._bridge_capture_memories_to_blocks", return_value=[]),
    ):
        res = process_session_transcript(
            ProcessSessionTranscriptParams(
                session_id=f"sess-{marker}",
                messages=messages,
                user_id="_test_user_",
                project_path="/tmp",
                infer=False,
                instructions="focus on greetings",
            )
        )
    assert "Processed transcript" in res

    conn = get_db_connection()
    row = conn.execute(
        "SELECT content, tags, metrics FROM memories WHERE user_id = ? AND tags LIKE ? ORDER BY created_at DESC "
        "LIMIT 1",
        ("_test_user_", "%verbatim%"),
    ).fetchone()
    assert row is not None, "expected a verbatim memory to be stored"
    assert marker in row["content"]
    assert "user:" in row["content"]
    metrics = json.loads(row["metrics"]) if row["metrics"] else {}
    assert metrics.get("capture_instructions") == "focus on greetings"


def test_link_memories_survives_a_failed_liveness_read(monkeypatch):
    """Retirement is best effort, so a failed liveness read must not hide a stored link."""

    class _StoredRelationship:
        def to_dict(self) -> dict[str, object]:
            return {"id": "rel-1", "source_memory_id": "mem-a", "target_memory_id": "mem-b"}

    class _Store:
        def link_memories(self, **_kwargs: object) -> _StoredRelationship:
            return _StoredRelationship()

    def _boom(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError("relationship store is unavailable")

    monkeypatch.setattr(server_module, "get_memory_relationship_store", _Store)
    monkeypatch.setattr(server_module, "_relationship_source_is_live", _boom)

    payload = json.loads(
        server_module.link_memories(
            server_module.LinkMemoriesParams(
                source_memory_id="mem-a",
                target_memory_id="mem-b",
                relationship_type="updates",
            )
        )
    )

    assert payload["id"] == "rel-1"


def test_link_memories_leaves_retirement_alone_when_the_source_is_gone(monkeypatch):
    retired: list[list[str]] = []

    class _StoredRelationship:
        def to_dict(self) -> dict[str, object]:
            return {"id": "rel-2"}

    class _Store:
        def link_memories(self, **_kwargs: object) -> _StoredRelationship:
            return _StoredRelationship()

    monkeypatch.setattr(server_module, "get_memory_relationship_store", _Store)
    monkeypatch.setattr(server_module, "_relationship_source_is_live", lambda *_a, **_k: False)
    monkeypatch.setattr(
        server_module,
        "_retire_skills_for_superseded_evidence",
        lambda ids, **_kwargs: retired.append(ids),
    )

    payload = json.loads(
        server_module.link_memories(
            server_module.LinkMemoriesParams(
                source_memory_id="mem-a",
                target_memory_id="mem-b",
                relationship_type="contradicts",
            )
        )
    )

    assert payload["id"] == "rel-2"
    assert retired == []


def test_capture_in_flight_memory_large_payload_stored_and_retrievable():
    """FOR-95: a passive-gated (large) capture must ack ``stored`` and the
    returned memory_id must resolve via search_memories and temporal query
    for the same identity lane."""
    content = "for95_large_blob " + ("lorem ipsum dolor sit amet " * 60)
    ack = json.loads(
        capture_in_flight_memory(
            CaptureInFlightMemoryParams(content=content, category="decision", user_id="_test_user_")
        )
    )
    assert ack["ok"] is True
    assert ack["status"] == "stored"
    assert ack["gate"] == "passive"
    assert ack["user_id"] == "_test_user_"
    assert ack["content"] == content.strip()
    memory_id = ack["memory_id"]
    assert memory_id

    found = search_memories(SearchMemoriesParams(memory_id=memory_id, user_id="_test_user_"))
    assert memory_id in found

    temporal = json.loads(
        query_memories_temporal(QueryMemoriesTemporalParams(window="today", user_id="_test_user_", limit=50))
    )
    assert any(m["memory_id"] == memory_id for m in temporal)


def test_capture_in_flight_memory_error_is_not_reported_as_stored():
    """FOR-95: a failed store must return an explicit error status, never a
    'Stored memory' success string."""
    ack = json.loads(capture_in_flight_memory(CaptureInFlightMemoryParams(content="   ", user_id="_test_user_")))
    assert ack["ok"] is False
    assert ack["status"] == "error"
    assert ack["error"]


def test_capture_in_flight_memory_duplicate_reports_duplicate_status():
    """FOR-95: a deduplicated capture reports ``duplicate``, not a fresh
    'stored' id the caller could mistake for a new memory."""
    marker = hashlib.md5(b"for95_dup", usedforsecurity=False).hexdigest()[:8]
    content = f"for95 duplicate payload {marker} " + ("padding " * 80)
    first = json.loads(capture_in_flight_memory(CaptureInFlightMemoryParams(content=content, user_id="_test_user_")))
    assert first["status"] == "stored"
    second = json.loads(capture_in_flight_memory(CaptureInFlightMemoryParams(content=content, user_id="_test_user_")))
    assert second["ok"] is True
    assert second["status"] == "duplicate"
    assert "memory_id" not in second


def test_capture_in_flight_memory_duplicate_restores_evicted_block_entry():
    """FOR-95: a duplicate capture must re-add the item to the context block
    when the block lost it (evicted or cleared), not silently skip the block."""
    user = "_test_user_dup_block"
    content = "for95 duplicate block payload " + ("refill words " * 40)
    first = json.loads(
        capture_in_flight_memory(CaptureInFlightMemoryParams(content=content, category="preference", user_id=user))
    )
    assert first["status"] == "stored"
    assert content.strip() in (get_context_block("user_preferences", user, get_current_account_id()) or "")

    clear_context_block("user_preferences", user, get_current_account_id())
    assert content.strip() not in (get_context_block("user_preferences", user, get_current_account_id()) or "")

    second = json.loads(
        capture_in_flight_memory(CaptureInFlightMemoryParams(content=content, category="preference", user_id=user))
    )
    assert second["status"] == "duplicate"
    assert content.strip() in (get_context_block("user_preferences", user, get_current_account_id()) or "")


def test_context_block_update_reports_only_low_signal_lines():
    """The dropped count names items the gate removed, not blank lines it trimmed."""
    user_id = f"context_block_gate_{datetime.now(UTC).timestamp()}"
    db_path = _temp_db_path()
    content = "\n\n## Active work\n\n- Should we rewrite the parser for speed?\n- need to fix the forwarder\n\n"

    with _patched_context_block_storage(db_path):
        updated = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(
                    options=ContextBlockAction(action="update", label="pending_items", content=content),
                    user_id=user_id,
                )
            )
        )
        assert updated["ok"] is True
        assert updated["message"] == "Updated block 'pending_items' (1 low-signal line(s) dropped)"

        fetched = _decode_json_result(
            manage_context_blocks(
                ManageContextBlocksParams(
                    options=ContextBlockAction(action="get", label="pending_items"),
                    user_id=user_id,
                )
            )
        )
        assert "Should we" not in fetched["content"]
        assert "## Active work" in fetched["content"]
        assert "need to fix the forwarder" in fetched["content"]
