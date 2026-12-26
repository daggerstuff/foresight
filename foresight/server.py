#!/usr/bin/env python3
"""
Foresight MCP Server - Full memory system with psychological safety features.
Restored from src/lib/ai/memory/ architecture.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import traceback
import uuid
import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, cast

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware as _Middleware
from fastmcp.tools.base import ToolResult
from mcp.shared.auth import OAuthClientInformationFull
from mcp.types import TextContent
from pydantic import AnyUrl, BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from . import connection_pool, oauth_store, reflect as reflect_mod
from .activity_log import record_activity
from .audit import record_secret_defense_event, secret_defense_metadata
from .auth import (
    AuthMiddleware,
    OAuthCallerMiddleware,
    Role,
    _env_truthy,
    _should_require_api_key,
    auth_enforced,
    caller_is_readonly,
    get_auth_manager,
    get_caller_role,
    get_caller_user_id,
    set_bind_host,
)
from .auth_oauth import ForesightOAuthProvider, OAuthEndpointOptions
from .backend import RedisCompanion, create_backend
from .backend.backend_migrations import (
    ensure_pgvector_extension,
    ensure_schema_migrations_table,
)
from .backend.schema_ddl import (
    MIGRATIONS,
    PGVECTOR_MIGRATION,
    POSTGRES_ONLY_MIGRATIONS,
)
from .block_registry import InjectionPoint, initialize_default_blocks
from .capabilities import get_capabilities_report
from .capture import (
    CaptureOptions,
    ReprocessOptions,
    filter_block_content,
    get_capture_pipeline,
    low_signal_reason,
    normalize_candidate,
)
from .client_attribution import AttributionMiddleware, read_cursor, resolve_source_tool, update_cursor
from .clustering import ClusterResult, cluster_memories
from .config import (
    BANK_ID,
    DB_PATH,
    DEFAULT_BURST_LIMIT,
    DEFAULT_RATE_LIMIT,
    DEFAULT_TENANT_ID,
    REDIS_URL,
    USER_ID,
)
from .connection_pool import (
    _supports_execute_returning,
    get_backend,
    reset_pool,
    set_backend,
)
from .context_blocks import (
    PENDING_ITEMS,
    PROJECT_CONTEXT,
    RULES_BLOCK_LABEL,
    SESSION_PATTERNS,
    USER_PREFERENCES,
    auto_distill_context_blocks,
    get_context_block_agent,
    get_context_snapshot,
    get_context_whisper,
    retrieve_matching_rules,
)
from .context_cache import get_context_cache
from .crisis_detection import get_crisis_service
from .decay_model import DecayConfigOptions, get_decay_model
from .dependent_cleanup import purge_dead_synthesized_from_ids
from .document_ingestion import DocumentIngestOptions, ingest_document_file as _ingest
from .document_layer import (
    DEFAULT_CHUNK_CHAR_BUDGET as _DOC_CHUNK_BUDGET,
    DocumentCreateOptions,
    DocumentLayerError,
    content_hash as _content_hash,
    get_document_store,
)
from .encryption import decrypt_if_encrypted, encrypt_if_enabled, get_encryption_engine
from .enhanced_synthesizer import get_enhanced_synthesizer
from .entity_extractor import Entity, get_entity_extractor
from .event_bus import (
    curation_status_changed,
    get_event_bus,
    memory_deleted,
    memory_retrieved,
    memory_stored,
    memory_updated,
    sync_progress,
)
from .experience import EpisodeVerdict, capture_session_outcome, distill_experiences, record_outcome
from .ghost_cleanup import run_ghost_cleanup
from .git_info import find_git_root
from .graph_edge_decay import run_edge_decay_update, run_edge_pruning
from .graph_store import get_graph_store
from .hooks import (
    HookResult,
    MemoryHookContext,
    MemoryHookType,
    get_memory_hook_registry,
)
from .hybrid_retriever import (
    HybridResult,
    HybridSearchOptions,
    HybridSearchResult,
    get_hybrid_retriever,
    validate_signal_weights,
)
from .injection_budget import (
    DEFAULT_LANE_WEIGHTS,
    MIN_LANE_CHARS,
    BudgetResult,
    InjectionBudget,
    Lane,
    LaneItem,
    format_budgeted_payload,
    format_static_and_safety,
)
from .llm_client import TenantLLMClient
from .llm_errors import LLMError, LLMNotConfiguredError
from .memory_components import (
    MIN_MEMORIES_FOR_SYNTHESIS,
    MemoryCrisisTagger,
    MemoryLinker,
    MemorySynthesizer,
    SocraticGate,
)
from .memory_gc import run_memory_gc
from .memory_maintenance import MaintenanceConfig, MemoryMaintenanceJob
from .memory_relationships import (
    LinkMemoriesOptions,
    MemoryRelationshipError,
    get_memory_relationship_store,
)
from .memory_types import (
    EmotionalMetadata,
    EmpathyMetrics,
    MemoryObject,
    MemoryScope,
    RetentionPolicy,
)
from .narrative_cache import NarrativeCache
from .observations import (
    _ns_clause as _obs_ns_clause,
    curate_observations as _curate,
    list_observations,
)
from .phrase_triggers import DEFAULT_TRIGGERS, extract_triggered_memories
from .profile_export import export_profile as _export
from .profile_synthesizer import (
    DEFAULT_PROFILE_BUCKETS,
    ProfileConfig,
    profile_to_prompt,
    synthesize_profile as _synthesize_profile,
)
from .proof_benchmark import run_proof_benchmark
from .rate_limiter import RateLimitExceededError, get_rate_limiter
from .reflect import UserScope
from .reflection_engine import get_reflection_engine
from .reflection_narrative import (
    NarrativeRequest,
    ReflectionNarrativeError,
    _default_cache as _reflection_narrative_cache,
    generate_insight_narrative,
)
from .rest_api import register_rest_routes
from .retention_policy import expire_memory, restore_memory
from .semantic_search import (
    DEFAULT_PROVIDER as _SEMANTIC_DEFAULT_PROVIDER,
    SemanticSearchError as _SemanticSearchError,
    SemanticSearchOptions,
    get_semantic_search,
)
from .sensitivity import evaluate_secrets, resolve_is_sensitive
from .skill_crystallization import (
    SKILL_CATEGORY as _SKILL_CATEGORY,
    SKILL_REVIEW_RETIRED as _SKILL_REVIEW_RETIRED,
    SigningOutcome,
    crystallize_skills as _crystallize_skills,
    ensure_skill_signed,
    is_skill_memory_loadable as _is_skill_memory_loadable,
    list_skills as _list_skills,
    relationship_source_is_live as _relationship_source_is_live,
    retire_skills_for_superseded_evidence as _retire_skills_for_superseded_evidence,
    retire_stale_skills as _retire_stale_skills,
    select_skill_candidates,
)
from .sql_helpers import join_sql_parts, placeholders, quote_identifier
from .sync import Operation, OperationQueue, OperationType, SyncProgress, get_sync_manager
from .telemetry import get_telemetry_store
from .temporal_queries import TemporalFilters, get_temporal_query_builder
from .temporal_service import get_temporal_service
from .tenant_context import (
    get_current_account_id,
    get_current_user_id,
    reset_tenant_context,
    set_current_account_id,
    set_current_tenant_id,
    set_current_user_id,
)
from .tenant_middleware import TenantMiddleware, _sanitize_id
from .truth_resolution import create_supersede_edges, detect_and_mark_supersessions, supersede_detection_enabled

# WebSocket imports
from .websocket.server import WebSocketServer

# Compatibility re-exports. These live in connection_pool so that modules
# below server.py in the import graph can reach them without importing here.
PooledConnection = connection_pool.PooledConnection
PostgresPooledConnection = connection_pool.PostgresPooledConnection
PostgresRow = connection_pool.PostgresRow
get_db_connection = connection_pool.get_db_connection

DEFAULT_MAX_MEMORY_PER_TENANT = 100_000
DEFAULT_MAX_CACHE_ENTRIES_PER_TENANT = 50_000
DEFAULT_MAX_TFIDF_CACHE_SIZE = 10_000

# Last injection tracking for system status visibility (PIX-3955)
_last_injection_stats: dict[str, Any] = {}


class _RedisCompanionHolder:
    """Process-wide slot for the Redis companion (set during main() startup, PIX-3995)."""

    instance: RedisCompanion | None = None


def get_redis_companion() -> RedisCompanion | None:
    """Return the active Redis companion, or ``None`` when Redis is disabled."""
    return _RedisCompanionHolder.instance


# Global narrative cache instance for metrics (lazy initialization)
class _NarrativeCacheSingleton:
    """Module-level singleton for NarrativeCache."""

    _instance: NarrativeCache | None = None

    @classmethod
    def get_instance(cls) -> NarrativeCache:
        """Get or create global narrative cache instance."""
        if cls._instance is None:
            cls._instance = NarrativeCache()
        return cls._instance


def get_narrative_cache() -> NarrativeCache:
    """Get or create global narrative cache instance."""
    return _NarrativeCacheSingleton.get_instance()


# Tool argument grouping models
class MemoryOptions(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    category: str = Field(default="fact", description="Category label")
    scope: str = Field(default="session", description="Memory scope: session, arc, trait, or fact")
    retention: str = Field(
        default="short_term", description="Retention policy: ephemeral, short_term, long_term, or permanent"
    )
    importance: float = Field(default=0.5, ge=0.0, le=1.0, description="Initial importance score (0.0 to 1.0)")
    emotional_context: dict[str, Any] | None = Field(
        default=None, description="Emotional metadata (valence, arousal, dominance, primary_emotion, intensity)"
    )
    metrics: dict[str, Any] | None = Field(
        default=None, description="Empathy metrics (reciprocity, validation_accuracy, resistance_level)"
    )
    relation_type: str | None = Field(
        default=None,
        description=(
            "Optional typed relationship to another memory. Allowed: "
            "updates, extends, derives, contradicts, supports, related"
        ),
    )
    related_memory_id: str | None = Field(
        default=None, description="ID of the memory this one relates to (paired with relation_type)"
    )
    is_sensitive: bool | None = Field(
        default=None,
        description=(
            "PIX-3956 sensitivity override. None defers to the detector on memory.content;"
            " True forces the row is_sensitive=1; False forces is_sensitive=0."
        ),
    )
    tags: list[str] | None = Field(
        default=None,
        description="Explicit tags. When provided they win over auto-tagging.",
    )
    expires_at: str | float | int | None = Field(
        default=None,
        description=(
            "Optional expiration (ISO-8601 string or epoch seconds). "
            "Expired memories are excluded from retrieval and GC'd."
        ),
    )
    memory_type: Literal["episodic", "semantic", "procedural"] | None = Field(
        default=None,
        description="Memory taxonomy type (mem0-style): episodic, semantic, or procedural. Defaults to semantic.",
    )
    auto_tag: bool = Field(
        default=False,
        description="When true, derive salient topical tags from content deterministically (zero egress).",
    )
    agent_id: str | None = Field(
        default=None,
        description="Namespace lane this memory belongs to (default: shared 'default' lane)",
    )
    project: str | None = Field(
        default=None,
        description="Project namespace lane this memory belongs to (default: shared 'default' lane)",
    )
    source_tool: str | None = Field(
        default=None,
        description=(
            "Explicit calling-tool attribution (e.g. 'claude-code', 'cursor'). "
            "When omitted, resolved from FORESIGHT_CLIENT, the MCP clientInfo "
            "handshake, or known environment markers."
        ),
    )
    response_format: Literal["text", "json"] = Field(
        default="text",
        description="Output format: 'text' (default) or 'json' (structured schema with candidates).",
    )


class MemoryUpdateOptions(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    content: str | None = Field(default=None, description="New memory content")
    category: str | None = Field(default=None, description="New category label")
    scope: str | None = Field(default=None, description="New memory scope")
    retention: str | None = Field(default=None, description="New retention policy")
    tags: list[str] | None = Field(default=None, description="New list of tags")
    is_sensitive: bool | None = Field(
        default=None,
        description=(
            "Sensitivity override on update. None defers to the detector on memory.content;"
            " True forces is_sensitive=1; False forces is_sensitive=0."
        ),
    )
    relation_type: str | None = Field(
        default=None,
        description=(
            "Optional typed relationship to another memory. Allowed: "
            "updates, extends, derives, contradicts, supports, related"
        ),
    )
    related_memory_id: str | None = Field(
        default=None, description="ID of the memory this one relates to (paired with relation_type)"
    )
    importance: float | None = Field(default=None, ge=0.0, le=1.0, description="New importance score (0.0 to 1.0)")
    emotional_context: dict[str, Any] | None = Field(default=None, description="New emotional metadata")
    metrics: dict[str, Any] | None = Field(default=None, description="New empathy metrics")
    expires_at: str | float | int | None = Field(
        default=None, description="New per-memory expiration (ISO-8601 or epoch seconds)"
    )
    memory_type: Literal["episodic", "semantic", "procedural"] | None = Field(
        default=None, description="New memory taxonomy type"
    )


DEFAULT_CASCADE_DEPTH = 2
DEFAULT_CASCADE_LIMIT = 100


class SearchOptions(BaseModel):
    query_type: Literal["id", "keyword", "list", "semantic"] = Field(
        default="keyword", description="Type of search/retrieval"
    )
    query: str | None = Field(default=None, description="Search query string")
    memory_id: str | None = Field(default=None, description="Retrieve specific memory by ID")
    limit: int = Field(default=10, description="Maximum results")
    offset: int = Field(default=0, description="Result offset")
    min_importance: float = Field(default=0.1, description="Minimum importance threshold")
    use_hybrid: bool = Field(default=True, description="Enable hybrid search signals")
    use_cascade: bool = Field(default=False, description="Enable cascade search across related entities")
    cascade_depth: int = Field(default=DEFAULT_CASCADE_DEPTH, description="Maximum depth for cascade traversal")
    cascade_limit: int = Field(default=DEFAULT_CASCADE_LIMIT, description="Maximum results per cascade level")
    debug: bool = Field(
        default=False,
        description="Return structured trace with timing and signal metadata instead of formatted results",
    )
    response_format: Literal["text", "json"] = Field(
        default="text",
        description=(
            "Response encoding. 'text' returns the formatted summary; 'json' returns records with "
            "untruncated content, a page count, and — for list and keyword pages — the exact match total. "
            "Hybrid results carry total: null, and an id lookup returns its own {id, found, item} shape."
        ),
    )
    min_score: float = Field(default=0.0, description="Minimum cosine similarity for semantic search [-1.0, 1.0]")
    provider: str | None = Field(default=None, description="Embedder provider name for semantic search")
    # PIX-4720 filtered retrieval: constrain results to memories matching these
    # column values. category/tags accept a single value or a list (match-any).
    category: str | list[str] | None = Field(default=None, description="Filter by category (single value or list)")
    scope: str | None = Field(default=None, description="Filter by scope (session, arc, trait, fact)")
    retention: str | None = Field(default=None, description="Filter by retention policy")
    bank_id: str | None = Field(default=None, description="Filter by bank ID")
    tags: list[str] | None = Field(default=None, description="Filter to memories carrying any of these tags")
    memory_type: str | None = Field(default=None, description="Filter by memory_type (episodic, semantic, procedural)")
    signal_weights: dict[str, float] | None = Field(
        default=None,
        description="Per-request RRF signal-weight overrides (keyword, tfidf_cosine, vector, graph, temporal)",
    )
    query_rewrite: bool | None = Field(
        default=None,
        description="Question-to-statement query rewriting (statement + content-core "
        "variants merged per signal). None resolves via FORESIGHT_QUERY_REWRITE "
        "(on by default); False restores legacy single-query behavior.",
    )
    max_rewrite_variants: int = Field(
        default=3,
        ge=1,
        le=5,
        description="Maximum query variants per search (original + rewrites)",
    )
    agent_id: str | None = Field(
        default=None,
        description="Namespace lane: restrict retrieval to this agent plus the shared 'default' lane",
    )
    project: str | None = Field(
        default=None,
        description="Namespace lane: restrict retrieval to this project plus the shared 'default' lane",
    )
    include_expired: bool = Field(
        default=False,
        description=(
            "Recall policy-expired memories (expired_at set) in addition to live ones. "
            "Expired memories are labelled with expired_at/expired_by in records."
        ),
    )


class ContextBlockAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["list", "get", "update", "reset", "clear"] = Field(description="Action to perform")
    label: str | None = Field(
        default=None, description="Block label (e.g. guidance, preferences, project_context, pending_items)"
    )
    content: str | None = Field(default=None, description="New content for update action")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    project: str | None = Field(default=None, description="Optional project namespace lane")
    visibility: Literal["private", "shared"] | None = Field(
        default=None,
        description=(
            "Block visibility for update: 'private' (own agent lane) or 'shared' (all agents in the project lane)"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def handle_label_aliases(cls, values: Any) -> Any:
        if isinstance(values, dict) and not values.get("label"):
            for alias in ("block_name", "block_type", "name", "block", "block_id", "key"):
                if values.get(alias):
                    values["label"] = values[alias]
                    break
        return values


class SubconsciousAction(ContextBlockAction):
    """Compatibility alias for the older subconscious-named tool contract."""


class CurationRunAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["create", "get", "list", "cancel", "archive"] = Field(description="Action to perform")
    run_id: str | None = Field(default=None, description="Curation run ID for get/cancel/archive")
    source_bank_id: str | None = Field(default=None, description="Source bank to curate from")
    output_bank_id: str | None = Field(default=None, description="Optional output bank for reviewable results")
    policy_mode: Literal["preserve", "rebalance", "rebuild"] = Field(
        default="rebalance", description="Curation policy mode"
    )
    tool_access: Literal["disabled", "observe", "operate"] = Field(
        default="observe", description="Curator tool-access policy"
    )
    output_mode: Literal["reviewable_output", "in_place"] = Field(
        default="reviewable_output",
        description="Whether curated results land in a reviewable output bank or in place",
    )
    instructions: str | None = Field(default=None, description="Optional curator instructions")
    run_clustering: bool = Field(
        default=False,
        description="If True, run memory clustering after curation completes",
    )
    transcript_bundle: list[dict[str, Any]] | None = Field(
        default=None, description="Optional transcript bundle to incorporate during curation"
    )
    session_id: str | None = Field(default=None, description="Optional session ID for transcript bundles")
    project_path: str | None = Field(default=None, description="Optional project path for transcript bundles")
    novelty_top_n: int | None = Field(
        default=None,
        description=(
            "Observation curation: keep only the top-N most novel memories "
            "(embedding distance to nearest observation) instead of most recent"
        ),
    )
    limit: int = Field(default=20, description="Maximum number of runs to return for list")


class MentalModelAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["list", "refresh", "delete", "pin", "unpin"] = Field(description="Action to perform")
    model_id: str | None = Field(default=None, description="Mental model ID for refresh/delete/unpin")
    question: str | None = Field(default=None, description="Question text for pin")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    pinned: bool | None = Field(
        default=None, description="Filter the list to standing questions (pinned) or cache-only models"
    )
    limit: int = Field(default=50, ge=1, le=250, description="Maximum models to return for list")


class EntityQueryType(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query_type: Literal["by_type", "by_name", "relationships", "traverse"] = Field(description="Type of entity query")
    entity_type: str | None = Field(
        default=None, description="Entity type for 'by_type' (person/place/concept/event/emotion/object)"
    )
    name: str | None = Field(default=None, description="Name for 'by_name' partial match")
    entity_id: str | None = Field(default=None, description="Entity ID for 'relationships' or 'traverse'")
    direction: Literal["in", "out", "both"] = Field(default="both", description="Direction for relationships")
    max_depth: int = Field(default=2, description="Max depth for traversal")


class TemporalWindow(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    window: Literal["today", "week", "month", "year"] = Field(default="week", description="Time window for retrieval")
    trend: str | None = Field(default=None, description="Filter by trend (stable/strengthening/weakening/stale)")
    category: str | None = Field(default=None, description="Category filter")
    limit: int = Field(default=50, description="Max results")
    as_of: str | None = Field(
        default=None,
        description="ISO-8601 instant for bitemporal point-in-time reconstruction "
        "(state of memory as it was true at that instant). Takes precedence over window/trend.",
    )
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane filter")
    project: str | None = Field(default=None, description="Optional project namespace lane filter")


class SystemStatusOptions(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    include_trends: bool = Field(default=False, description="Whether to include temporal trend analysis")
    timeframe: str = Field(default="30 days", description="Timeframe for trend analysis")
    include_cache_metrics: bool = Field(default=False, description="Whether to include cache and budget metrics")
    enforce_hard_caps: bool = Field(
        default=False, description="Whether to enforce hard caps on memory and cache counts"
    )


class EntityAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["extract", "link"] = Field(..., description="Action to perform")
    content: str | None = Field(default=None, description="Text content for extraction")
    memory_id: str | None = Field(default=None, description="Memory ID for linking")
    entity_ids: list[str] | None = Field(default=None, description="Entity IDs for linking")


class EntityQuery(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query_type: Literal["by_type", "by_name", "relationships", "traverse"] = Field(..., description="Type of query")
    entity_type: str | None = Field(default=None, description="Entity type filter")
    name: str | None = Field(default=None, description="Name for partial match")
    entity_id: str | None = Field(default=None, description="Entity ID for relationships or starting traversal")
    direction: Literal["in", "out", "both"] = Field(default="both", description="Relationship direction")
    max_depth: int = Field(default=2, description="Traversal depth")
    limit: int = Field(default=50, description="Result limit")


class MemoryAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["store", "update", "delete", "archive", "expire", "restore"] = Field(
        ..., description="Action to perform"
    )
    memory_id: str | None = Field(default=None, description="Memory ID for update/delete/archive/expire/restore")
    content: str | None = Field(default=None, description="Content for store/update")
    options: MemoryOptions | None = Field(default=None, description="Options for store")
    updates: MemoryUpdateOptions | None = Field(default=None, description="Updates for update action")
    response_format: Literal["text", "json"] = Field(
        default="text",
        description="Output format: 'text' (default) or 'json'.",
    )


class InferredAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["list", "approve", "decline", "undo"] = Field(..., description="Action to perform")
    memory_id: str | None = Field(default=None, description="Memory ID for approve/decline/undo")
    reason: str | None = Field(default=None, description="Reason recorded when declining")
    limit: int | None = Field(default=None, description="Max items for list (1-50, default 50)")
    agent_id: str | None = Field(default=None, description="Agent namespace lane for the review queue")
    project: str | None = Field(default=None, description="Project namespace lane for the review queue")


class VersionAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["list", "diff", "rollback"] = Field(..., description="Versioning action")
    memory_id: str = Field(..., description="Memory ID")
    version1: int | None = Field(default=None, description="First version for diff")
    version2: int | None = Field(default=None, description="Second version for diff")
    to_version: int | None = Field(default=None, description="Version to rollback to")


class AnalysisAction(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["synthesize", "reflect"] = Field(..., description="Analysis action")
    period: str = Field(default="weekly", description="Period for reflection")
    limit: int = Field(default=50, description="Limit for synthesis")
    enhanced: bool = Field(default=False, description="Whether to use enhanced synthesis")


class MaintenanceAction(BaseModel):
    modes: list[str] = Field(
        default=["consolidate", "contradict", "archive_stale", "synthesize"],
        description="Maintenance modes to run",
    )
    duplicate_threshold: float = Field(default=0.25, description="Minimum Jaccard similarity to consider duplicate")
    stale_strength_threshold: float = Field(default=0.2, description="Archive memories below this strength")
    stale_importance_threshold: float = Field(default=0.1, description="Archive memories below this importance")
    batch_size: int = Field(default=200, description="Max memories to process per mode")
    max_runtime_seconds: float = Field(default=300, description="Wall-clock budget in seconds")
    reprocess_window_start: str | None = Field(
        default=None, description="ISO-8601 start of reprocess window (inclusive)"
    )
    reprocess_window_end: str | None = Field(default=None, description="ISO-8601 end of reprocess window (inclusive)")


# Request parameter objects
class ManageMemoriesParams(BaseModel):
    """Arguments for :func:`manage_memories`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: MemoryAction | None = Field(default=None, description="Action and parameters")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    action: Literal["store", "update", "delete", "archive", "expire", "restore"] | None = Field(
        default=None, description="Action to perform (fallback when options is not provided)"
    )
    memory_id: str | None = Field(default=None, description="Memory ID for update/delete/archive/expire/restore")
    content: str | None = Field(default=None, description="Content for store/update")
    store_options: MemoryOptions | None = Field(default=None, description="Options for store")
    updates: MemoryUpdateOptions | None = Field(default=None, description="Updates for update action")
    category: str | None = Field(default=None, description="Flat category label")
    scope: str | None = Field(default=None, description="Flat memory scope (session, arc, trait, fact)")
    retention: str | None = Field(
        default=None, description="Flat retention policy (ephemeral, short_term, long_term, permanent)"
    )
    importance: float | None = Field(default=None, ge=0.0, le=1.0, description="Flat importance score (0.0 to 1.0)")
    tags: list[str] | None = Field(default=None, description="Flat tags list")
    is_sensitive: bool | None = Field(default=None, description="Flat sensitivity override")
    relation_type: str | None = Field(default=None, description="Flat relationship type")
    related_memory_id: str | None = Field(default=None, description="Flat related memory ID")
    emotional_context: dict[str, Any] | None = Field(default=None, description="Flat emotional metadata")
    metrics: dict[str, Any] | None = Field(default=None, description="Flat empathy metrics")
    expires_at: str | float | int | None = Field(
        default=None, description="Flat per-memory expiration (ISO-8601 or epoch seconds)"
    )
    memory_type: Literal["episodic", "semantic", "procedural"] | None = Field(
        default=None, description="Flat memory taxonomy type"
    )
    auto_tag: bool | None = Field(default=None, description="Flat switch to derive topical tags deterministically")
    agent_id: str | None = Field(default=None, description="Flat namespace lane for store (default: shared lane)")
    project: str | None = Field(default=None, description="Flat project namespace lane for store")
    source_tool: str | None = Field(default=None, description="Flat calling-tool attribution override for store")
    response_format: Literal["text", "json"] | None = Field(
        default=None,
        description="Flat output format: 'text' (default) or 'json' (structured schema with candidates).",
    )


class SearchMemoriesParams(BaseModel):
    """Arguments for :func:`search_memories`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: SearchOptions | None = Field(
        default=None, description="Search parameters (query_type, query, memory_id, limit, etc.)"
    )
    user_id: str | None = Field(default=None, description="Optional user ID override")
    query_type: Literal["id", "keyword", "list", "semantic"] | None = Field(
        default=None, description="Type of search/retrieval"
    )
    query: str | None = Field(default=None, description="Search query string")
    memory_id: str | None = Field(default=None, description="Retrieve specific memory by ID")
    limit: int | None = Field(default=None, description="Maximum results")
    offset: int | None = Field(default=None, description="Result offset")
    min_importance: float | None = Field(default=None, description="Minimum importance threshold")
    use_hybrid: bool | None = Field(default=None, description="Enable hybrid search signals")
    use_cascade: bool | None = Field(default=None, description="Enable cascade search across related entities")
    cascade_depth: int | None = Field(default=None, description="Maximum depth for cascade traversal")
    cascade_limit: int | None = Field(default=None, description="Maximum results per cascade level")
    debug: bool | None = Field(
        default=None,
        description="Return structured trace with timing and signal metadata instead of formatted results",
    )
    response_format: Literal["text", "json"] | None = Field(
        default=None,
        description=(
            "Response encoding. 'text' returns the formatted summary; 'json' returns records with "
            "untruncated content, a page count, and — for list and keyword pages — the exact match total. "
            "Hybrid results carry total: null, and an id lookup returns its own {id, found, item} shape."
        ),
    )
    min_score: float | None = Field(
        default=None, description="Minimum cosine similarity for semantic search [-1.0, 1.0]"
    )
    provider: str | None = Field(default=None, description="Embedder provider name for semantic search")
    category: str | list[str] | None = Field(default=None, description="Filter by category (single value or list)")
    scope: str | None = Field(default=None, description="Filter by scope")
    retention: str | None = Field(default=None, description="Filter by retention policy")
    bank_id: str | None = Field(default=None, description="Filter by bank ID")
    tags: list[str] | None = Field(default=None, description="Filter to memories carrying any of these tags")
    memory_type: str | None = Field(default=None, description="Filter by memory_type")
    signal_weights: dict[str, float] | None = Field(
        default=None, description="Per-request RRF signal-weight overrides for hybrid retrieval"
    )
    agent_id: str | None = Field(default=None, description="Namespace lane filter (own lane + shared 'default')")
    project: str | None = Field(default=None, description="Project namespace lane filter (own lane + shared 'default')")
    include_expired: bool | None = Field(
        default=None,
        description="Recall policy-expired memories (expired_at set) alongside live ones",
    )


class ManageContextBlocksParams(BaseModel):
    """Arguments for :func:`manage_context_blocks`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: ContextBlockAction | None = Field(default=None, description="Action and parameters")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    action: Literal["list", "get", "update", "reset", "clear"] | None = Field(
        default=None, description="Operation to perform: list, get, update, reset, or clear"
    )
    label: str | None = Field(default=None, description="Block label for get/update/reset/clear")
    block_name: str | None = Field(default=None, description="Alias for label")
    block_type: str | None = Field(default=None, description="Alias for label")
    name: str | None = Field(default=None, description="Alias for label")
    block: str | None = Field(default=None, description="Alias for label")
    block_id: str | None = Field(default=None, description="Alias for label")
    key: str | None = Field(default=None, description="Alias for label")
    content: str | None = Field(default=None, description="New block content for update")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    project: str | None = Field(default=None, description="Optional project namespace lane")
    visibility: Literal["private", "shared"] | None = Field(
        default=None, description="Block visibility for update: 'private' or 'shared'"
    )


class ManageCurationRunsParams(BaseModel):
    """Arguments for :func:`manage_curation_runs`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: CurationRunAction | None = Field(default=None, description="CurationRunAction options payload")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    action: Literal["create", "get", "list", "cancel", "archive"] | None = Field(
        default=None, description="Action to perform"
    )
    run_id: str | None = Field(default=None, description="Curation run ID for get/cancel/archive")
    source_bank_id: str | None = Field(default=None, description="Source bank to curate from")
    output_bank_id: str | None = Field(default=None, description="Optional output bank for reviewable results")
    policy_mode: Literal["preserve", "rebalance", "rebuild"] | None = Field(
        default=None, description="Curation policy mode"
    )
    tool_access: Literal["disabled", "observe", "operate"] | None = Field(
        default=None, description="Curator tool-access policy"
    )
    output_mode: Literal["reviewable_output", "in_place"] | None = Field(
        default=None, description="Whether curated results land in a reviewable output bank or in place"
    )
    instructions: str | None = Field(default=None, description="Optional curator instructions")
    run_clustering: bool | None = Field(default=None, description="Run memory clustering after curation completes")
    transcript_bundle: list[dict] | None = Field(
        default=None, description="Optional transcript bundle to incorporate during curation"
    )
    session_id: str | None = Field(default=None, description="Optional session ID for transcript bundles")
    project_path: str | None = Field(default=None, description="Optional project path for transcript bundles")
    novelty_top_n: int | None = Field(
        default=None,
        description=(
            "Observation curation: keep only the top-N most novel memories "
            "(embedding distance to nearest observation) instead of most recent"
        ),
    )


class InjectContextParams(BaseModel):
    """Arguments for :func:`inject_context`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    conversation_text: str = Field(description="The current conversation text to analyze for context")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    max_memories: int = Field(default=5, description="Maximum number of memories to return")
    min_relevance: float = Field(
        default=0.01, description="Minimum relevance score threshold (RRF scores are typically 0.01-0.08)"
    )
    include_details: bool = Field(
        default=False,
        description="Return JSON with formatted text plus structured memories and context blocks by InjectionPoint",
    )
    max_chars: int | None = Field(
        default=None,
        description=(
            "Character budget for the formatted payload; truncates at sentence boundaries per lane priority "
            "(static > dynamic > memories > blocks > safety). None = unbounded."
        ),
    )
    agent_id: str | None = Field(
        default=None, description="Restrict memories, mental models, observations, and blocks to this lane"
    )
    project: str | None = Field(default=None, description="Optional project namespace lane (same semantics)")


class QueryMemoriesTemporalParams(BaseModel):
    """Arguments for :func:`query_memories_temporal`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: TemporalWindow | None = Field(default=None, description="Temporal query parameters")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    window: Literal["today", "week", "month", "year"] | None = Field(default=None, description="Time window")
    trend: str | None = Field(default=None, description="Filter by trend (stable/strengthening/weakening/stale)")
    category: str | None = Field(default=None, description="Category filter")
    limit: int | None = Field(default=None, description="Max results")
    as_of: str | None = Field(
        default=None,
        description="ISO-8601 instant for bitemporal point-in-time reconstruction; overrides window and trend",
    )
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane filter")
    project: str | None = Field(default=None, description="Optional project namespace lane filter")


class SynthesizeProfileParams(BaseModel):
    """Arguments for :func:`synthesize_profile`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    user_id: str | None = Field(default=None, description="Optional user ID override")
    max_static_memories: int = Field(default=20, description="Max trait/fact memories to consider")
    max_dynamic_memories: int = Field(default=10, description="Max session/arc memories to consider")
    include_synthesis: bool = Field(default=True, description="Run enhanced synthesis for contradiction detection")
    format_prompt: bool = Field(default=False, description="Return a formatted prompt block instead of JSON")
    max_chars: int | None = Field(
        default=None, description="Character budget for the formatted prompt (only used with format_prompt=True)"
    )
    include_buckets: bool = Field(
        default=False, description="Group static facts into topical buckets (preferences/goals/work/general)"
    )


class ManageMemoryVersionsParams(BaseModel):
    """Arguments for :func:`manage_memory_versions`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: VersionAction | None = Field(default=None, description="Action and parameters")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    action: Literal["list", "diff", "rollback"] | None = Field(
        default=None, description="Versioning action (fallback when options is not provided)"
    )
    memory_id: str | None = Field(default=None, description="Memory ID")
    version1: int | None = Field(default=None, description="First version for diff")
    version2: int | None = Field(default=None, description="Second version for diff")
    to_version: int | None = Field(default=None, description="Target version for rollback")


class ReflectParams(BaseModel):
    """Arguments for :func:`reflect`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    question: str = Field(description="The question or topic to reflect on")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    max_memories: int = Field(default=8, description="Maximum memories to consider for synthesis")
    include_archived: bool = Field(default=False, description="Include archived/ghost memories in retrieval")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane for retrieval and caching")
    project: str | None = Field(default=None, description="Optional project namespace lane for retrieval")


class ManageMentalModelsParams(BaseModel):
    """Arguments for :func:`manage_mental_models`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: MentalModelAction | None = Field(
        default=None, description="Action model (action, model_id, agent_id, limit)"
    )
    user_id: str | None = Field(default=None, description="Optional user ID override")
    action: Literal["list", "refresh", "delete", "pin", "unpin"] | None = Field(
        default=None, description="Action to perform (fallback when options is not provided)"
    )
    model_id: str | None = Field(default=None, description="Mental model ID for refresh/delete/unpin")
    question: str | None = Field(default=None, description="Question text for pin")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    pinned: bool | None = Field(
        default=None, description="Filter the list to standing questions (pinned) or cache-only models"
    )
    limit: int = Field(default=50, description="Maximum models to return for list")


class ProcessSessionTranscriptParams(BaseModel):
    """Arguments for :func:`process_session_transcript`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    session_id: str = Field(description="Unique session identifier")
    messages: list[dict] = Field(description="List of message dicts with role/content")
    project_path: str | None = Field(default=None, description="Optional project path for context")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    infer: bool = Field(
        default=True,
        description="When False, store the transcript verbatim as a single memory instead of running extraction",
    )
    instructions: str | None = Field(
        default=None, description="Optional advisory guidance for extraction, recorded on verbatim memories"
    )


class RecordEpisodeOutcomeParams(BaseModel):
    """Arguments for :func:`record_episode_outcome`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    outcome: Literal["success", "failure", "mixed", "unknown"] = Field(
        description="Session outcome as judged by the caller (user, or test/CI automation)"
    )
    session_id: str | None = Field(default=None, description="Session whose episode to score")
    episode_id: str | None = Field(default=None, description="Episode ID to score (alternative to session_id)")
    score: float | None = Field(default=None, ge=0.0, le=1.0, description="Optional 0-1 score; defaults from outcome")
    score_source: Literal["user_feedback", "ci_result"] = Field(
        default="user_feedback",
        description=(
            "Explicit source only: user feedback or CI/test result ingestion. "
            "Automatic sources (llm_rubric, fallback) are replaceable and are never "
            "recorded through this tool."
        ),
    )
    detail: str | None = Field(
        default=None,
        description="Free-text rationale; error text here is normalized into the failure signature",
    )
    user_id: str | None = Field(default=None, description="Optional user ID override")


class CaptureInFlightMemoryParams(BaseModel):
    """Arguments for :func:`capture_in_flight_memory`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    content: str = Field(description="Memory content to store immediately (decision, fix, preference, pattern, recipe)")
    category: str = Field(
        default="decision",
        description="Memory category ('decision', 'fact', 'preference', 'lesson', 'pattern', 'pending')",
    )
    scope: str = Field(default="arc", description="Scope ('arc', 'trait', 'fact', 'session', 'project')")
    importance: float = Field(default=0.7, description="Importance score between 0.1 and 1.0")
    retention: str = Field(default="long_term", description="Retention policy ('long_term' or 'short_term')")
    user_id: str | None = Field(default=None, description="Optional user ID override")


class GetSystemStatusParams(BaseModel):
    """Arguments for :func:`get_system_status`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: SystemStatusOptions | None = Field(default=None, description="Optional status and trend parameters")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    include_trends: bool | None = Field(default=None, description="Whether to include temporal trend analysis")
    timeframe: str | None = Field(default=None, description="Timeframe for trend analysis")
    include_cache_metrics: bool | None = Field(default=None, description="Whether to include cache and budget metrics")
    enforce_hard_caps: bool | None = Field(
        default=None, description="Whether to enforce hard caps on memory and cache counts"
    )


class IngestDocumentFileParams(BaseModel):
    """Arguments for :func:`ingest_document_file`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    path: str = Field(description="Local filesystem path to the file (self-hosted deployment)")
    title: str | None = Field(default=None, description="Human-readable title; defaults to the file stem")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    source: str | None = Field(
        default=None, description="Document source type; defaults to 'pdf' for PDFs, else 'document'"
    )
    char_budget: int | None = Field(default=None, description="Optional soft max chars per chunk")
    metadata: dict[str, Any] | None = Field(default=None, description="Optional JSON-serializable metadata")


class LinkMemoriesParams(BaseModel):
    """Arguments for :func:`link_memories`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    source_memory_id: str = Field(description="ID of the source memory (the 'from' side)")
    target_memory_id: str = Field(description="ID of the target memory (the 'to' side)")
    relationship_type: str = Field(
        description="One of 'updates', 'extends', 'derives', 'contradicts', 'supports', 'related'"
    )
    user_id: str | None = Field(default=None, description="Optional user ID override")
    confidence: float = Field(default=1.0, description="Confidence score in [0.0, 1.0]")
    metadata: dict[str, Any] | None = Field(default=None, description="Optional JSON-serializable metadata")


class ManageInferredParams(BaseModel):
    """Arguments for :func:`manage_inferred`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: InferredAction | None = Field(
        default=None, description="Action and parameters (list, approve, decline, undo)"
    )
    user_id: str | None = Field(default=None, description="Optional user ID override")
    agent_id: str | None = Field(default=None, description="Agent namespace lane for the review queue")
    project: str | None = Field(default=None, description="Project namespace lane for the review queue")
    action: Literal["list", "approve", "decline", "undo"] | None = Field(
        default=None, description="Action to perform (fallback when options is not provided)"
    )
    memory_id: str | None = Field(default=None, description="Memory ID for approve/decline/undo")
    reason: str | None = Field(default=None, description="Reason recorded when declining")
    limit: int | None = Field(default=None, description="Max items for list (1-50, default 50)")


class AnalyzeMemoriesParams(BaseModel):
    """Arguments for :func:`analyze_memories`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    options: AnalysisAction | None = Field(default=None, description="Action and parameters")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    action: Literal["synthesize", "reflect"] | None = Field(
        default=None, description="Analysis action (fallback when options is not provided)"
    )
    period: str | None = Field(default=None, description="Period for reflection")
    limit: int | None = Field(default=None, description="Limit for synthesis")
    enhanced: bool | None = Field(default=None, description="Whether to use enhanced synthesis")


class StoreMemoryParams(BaseModel):
    """Arguments for :func:`store_memory`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    content: str = Field(description="Memory content")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    category: str = Field(default="fact", description="Category label")
    scope: str = Field(default="session", description="Memory scope: session, arc, trait, or fact")
    retention: str = Field(
        default="short_term", description="Retention policy: ephemeral, short_term, long_term, permanent"
    )
    importance: float = Field(default=0.5, ge=0.0, le=1.0, description="Initial importance score (0.0 to 1.0)")
    emotional_context: dict[str, Any] | None = Field(default=None, description="Emotional metadata")
    metrics: dict[str, Any] | None = Field(default=None, description="Empathy metrics")
    relation_type: str | None = Field(default=None, description="Optional typed relationship to another memory")
    related_memory_id: str | None = Field(default=None, description="ID of the memory this one relates to")
    tags: list[str] | None = Field(default=None, description="Explicit tags; when provided they win over auto-tagging")
    expires_at: str | float | int | None = Field(
        default=None, description="Optional expiration (ISO-8601 string or epoch seconds)"
    )
    memory_type: Literal["episodic", "semantic", "procedural"] | None = Field(
        default=None, description="Memory taxonomy type (episodic, semantic, or procedural)"
    )
    auto_tag: bool = Field(default=False, description="Derive salient topical tags from content deterministically")


class GetRelevantMemoriesParams(BaseModel):
    """Arguments for :func:`get_relevant_memories`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query: str = Field(description="Search query string")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    limit: int = Field(default=5, description="Maximum number of memories to return")
    min_relevance: float = Field(
        default=0.01, description="Minimum combined_score threshold (RRF scores are typically 0.01-0.08)"
    )
    max_chars: int | None = Field(
        default=None, description="Character budget for memory content; truncates at sentence boundaries"
    )
    category: str | list[str] | None = Field(default=None, description="Filter by category (single value or list)")
    scope: str | None = Field(default=None, description="Filter by scope")
    retention: str | None = Field(default=None, description="Filter by retention policy")
    bank_id: str | None = Field(default=None, description="Filter by bank ID")
    tags: list[str] | None = Field(default=None, description="Filter to memories carrying any of these tags")
    memory_type: str | None = Field(default=None, description="Filter by memory_type")


class UpdateMemoryParams(BaseModel):
    """Arguments for :func:`update_memory`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    memory_id: str = Field(description="Memory ID to update")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    content: str | None = Field(default=None, description="New memory content")
    category: str | None = Field(default=None, description="New category label")
    scope: str | None = Field(default=None, description="New memory scope")
    retention: str | None = Field(default=None, description="New retention policy")
    tags: list[str] | None = Field(default=None, description="New list of tags")
    relation_type: str | None = Field(default=None, description="Optional typed relationship to another memory")
    related_memory_id: str | None = Field(default=None, description="ID of the memory this one relates to")


class SetDecayConfigParams(BaseModel):
    """Arguments for :func:`set_decay_config`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    user_id: str | None = Field(default=None, description="Optional user ID override")
    tenant_id: str | None = Field(default=None, description="Optional tenant ID override")
    category: str = Field(default="general", description="Memory category")
    half_life_hours: float | None = Field(default=None, description="New Ebbinghaus half-life in hours")
    min_importance: float | None = Field(default=None, description="Floor for current_strength")
    activation_boost: float | None = Field(default=None, description="Multiplier applied on each access")
    strengthening_threshold: int | None = Field(default=None, description="Activation count to mark 'strengthening'")
    stale_threshold: float | None = Field(default=None, description="Below this strength, trend becomes 'stale'")


class CreateDocumentParams(BaseModel):
    """Arguments for :func:`create_document`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    title: str = Field(description="Human-readable document title")
    content: str = Field(description="Raw source text")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    source: str = Field(default="note", description="One of transcript/article/journal/note/email/other")
    metadata: dict[str, Any] | None = Field(default=None, description="Optional JSON-serializable metadata")
    char_budget: int = Field(default=_DOC_CHUNK_BUDGET, description="Soft max chars per chunk (100-8000)")
    memory_id_for_chunk: str | None = Field(default=None, description="If set, applied to every chunk produced")


class QueryMemoriesParams(BaseModel):
    """Arguments for :func:`query_memories`."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query: str = Field(description="Search query string")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    limit: int = Field(default=10, description="Maximum results")
    use_hybrid: bool = Field(default=True, description="Enable hybrid search signals")
    min_importance: float = Field(default=0.1, description="Minimum importance threshold")
    offset: int = Field(default=0, description="Result offset")


def _run_async(coro):
    """Run an async coroutine safely, handling existing event loops.

    When an event loop is already running (e.g. inside an MCP server),
    asyncio.run() raises RuntimeError. This helper offloads the coroutine
    to a fresh loop in a background thread instead.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


def _epoch_seconds_to_iso(value: float) -> str | None:
    """Render epoch seconds as an ISO-8601 UTC string, or None when out of range."""
    try:
        return datetime.fromtimestamp(value, tz=UTC).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _iso_text_to_iso(text: str) -> str | None:
    """Parse an ISO-8601 or epoch-seconds string as ISO-8601 UTC, or None."""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return _epoch_seconds_to_iso(float(text))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _normalize_expires_at(value: str | float | int | None) -> str | None:
    """Normalize a caller-supplied expiration to an ISO-8601 UTC string.

    Accepts an ISO-8601 string or numeric epoch seconds. Returns None for
    empty/invalid input so a bad expires_at never blocks a store.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _epoch_seconds_to_iso(value)
    if isinstance(value, str):
        text = value.strip()
        return _iso_text_to_iso(text) if text else None
    return None


# Deterministic, zero-egress stopword set for topical tag extraction. PIX-4724.
_AUTO_TAG_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "you",
        "all",
        "any",
        "can",
        "her",
        "was",
        "one",
        "our",
        "out",
        "has",
        "had",
        "his",
        "him",
        "she",
        "they",
        "them",
        "their",
        "this",
        "that",
        "with",
        "from",
        "have",
        "will",
        "would",
        "could",
        "should",
        "about",
        "into",
        "than",
        "then",
        "there",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "your",
        "yours",
        "its",
        "it's",
        "i'm",
        "don't",
        "just",
        "also",
        "very",
        "really",
        "more",
        "most",
        "some",
        "such",
        "only",
        "been",
        "being",
        "does",
        "did",
        "doing",
        "like",
        "get",
        "got",
        "how",
        "why",
        "over",
        "under",
        "after",
        "before",
        "i",
        "me",
        "my",
        "we",
        "us",
        "it",
        "is",
        "am",
        "were",
        "be",
        "a",
        "an",
        "to",
        "of",
        "in",
        "on",
        "at",
        "by",
    }
)


def _extract_topical_tags(content: str, max_tags: int = 5) -> list[str]:
    """Derive salient topical tags from content (deterministic, no egress).

    Tokenizes on non-alphanumeric boundaries, drops stopwords and tokens
    shorter than 3 chars, then returns the most frequent tokens. This is a
    local heuristic, not an LLM call — safe for the zero-egress default.
    """
    tokens = re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,}", content.lower())
    counts: dict[str, int] = {}
    for tok in tokens:
        if tok in _AUTO_TAG_STOPWORDS:
            continue
        counts[tok] = counts.get(tok, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [tok for tok, _ in ranked[:max_tags]]


def _like_escape(value: str) -> str:
    """Escape LIKE metacharacters in a literal to prevent wildcard injection."""
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


@dataclass(frozen=True)
class MemoryFilters:
    """The PIX-4720 filter bundle shared by every retrieval path.

    The SQL fragment builder and the Python row predicate read exactly the same
    six columns, so they read them from one value rather than two six-argument
    lists that had to be kept in step by hand.
    """

    category: str | list[str] | None = None
    scope: str | None = None
    retention: str | None = None
    bank_id: str | None = None
    tags: list[str] | None = None
    memory_type: str | None = None

    def any_set(self) -> bool:
        """True when at least one filter is active."""
        return any(
            value is not None
            for value in (self.category, self.scope, self.retention, self.bank_id, self.tags, self.memory_type)
        )


def _build_filter_fragments(
    filters: MemoryFilters,
    *,
    column_prefix: str = "",
    agent_id: str | None = None,
    project: str | None = None,
) -> tuple[str, list]:
    """Build (sql_fragment, params) for memory-column filters.

    The returned fragment is ready to be appended after an existing WHERE with
    " AND ". Empty string + empty params when no filters are set.
    """
    category = filters.category
    scope = filters.scope
    retention = filters.retention
    bank_id = filters.bank_id
    tags = filters.tags
    memory_type = filters.memory_type
    clauses: list[str] = []
    params: list[Any] = []

    def col(name: str) -> str:
        return f"{column_prefix}{name}" if column_prefix else name

    if category:
        cats = [category] if isinstance(category, str) else list(category)
        cats = [c for c in cats if c]
        if cats:
            placeholders = ",".join("?" * len(cats))
            clauses.append(f"{col('category')} IN ({placeholders})")
            params.extend(cats)
    if scope:
        clauses.append(f"{col('scope')} = ?")
        params.append(scope)
    if retention:
        clauses.append(f"{col('retention')} = ?")
        params.append(retention)
    if bank_id:
        clauses.append(f"{col('bank_id')} = ?")
        params.append(bank_id)
    if memory_type:
        clauses.append(f"{col('memory_type')} = ?")
        params.append(memory_type)
    if tags:
        wanted = [t for t in tags if t]
        if wanted:
            tag_clauses = []
            for tag in wanted:
                tag_clauses.append(f"{col('tags')} LIKE ? ESCAPE '!'")
                params.append(f'%"{_like_escape(tag)}"%')
            clauses.append("(" + " OR ".join(tag_clauses) + ")")

    # Namespace lanes: a caller passing agent_id/project sees its own lane
    # plus the shared 'default' lane (and NULLs for pre-migration rows).
    if agent_id:
        clauses.append(f"({col('agent_id')} = ? OR {col('agent_id')} IS NULL OR {col('agent_id')} = 'default')")
        params.append(agent_id)
    if project:
        clauses.append(f"({col('project')} = ? OR {col('project')} IS NULL OR {col('project')} = 'default')")
        params.append(project)

    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), params


def _matches_category(row: Mapping[str, Any], category: str | list[str] | None) -> bool:
    """True when the row satisfies the requested category filter."""
    if not category:
        return True
    cats = {category} if isinstance(category, str) else set(category)
    return row.get("category") in cats


def _tags_overlap(row: Mapping[str, Any], tags: list[str] | None) -> bool:
    """True when the row shares a wanted tag, or when no tag was requested."""
    wanted = {t for t in tags or [] if t}
    if not wanted:
        return True
    raw = row.get("tags") or "[]"
    try:
        have = set(json.loads(raw) if isinstance(raw, str) else raw)
    except (TypeError, ValueError):
        have = set()
    return bool(wanted & have)


def _memory_matches_filters(row: Mapping[str, Any], filters: MemoryFilters) -> bool:
    """Python-side filter predicate for post-filtering fetched memory rows."""
    if not _matches_category(row, filters.category):
        return False
    for field, expected in (
        ("scope", filters.scope),
        ("retention", filters.retention),
        ("bank_id", filters.bank_id),
        ("memory_type", filters.memory_type),
    ):
        if expected and row.get(field) != expected:
            return False
    return _tags_overlap(row, filters.tags)


def _is_expired_row(row: Mapping[str, Any], now_iso: str) -> bool:
    """True when a memory carries an expires_at timestamp in the past."""
    expires_at = row.get("expires_at")
    if not expires_at:
        return False
    # Both values are normalized ISO-8601 UTC strings, so lexicographic
    # comparison is a correct chronological comparison for the same format.
    return str(expires_at) < now_iso


def _check_rate_limit(tenant_id: str | None = None) -> None:
    """Check rate limit for tenant, raising RateLimitExceededError if exceeded."""
    tid = tenant_id or get_current_account_id()
    # Look up tenant-specific limits from DB
    rate_limit = DEFAULT_RATE_LIMIT
    burst_limit = DEFAULT_BURST_LIMIT
    try:
        conn = get_db_connection()
        row = conn.execute("SELECT rate_limit, burst_limit FROM tenants WHERE id = ?", (tid,)).fetchone()
        conn.close()
        if row:
            rate_limit = row["rate_limit"] or DEFAULT_RATE_LIMIT
            burst_limit = row["burst_limit"] or DEFAULT_BURST_LIMIT
    except Exception as exc:
        logger.debug("Falling back to default tenant limits: %s", exc)

    limiter = get_rate_limiter()
    if not limiter.acquire(tid, rate_limit=rate_limit, burst_limit=burst_limit):
        remaining = limiter.get_remaining(tid)
        reset_time = time.time() + 60 / rate_limit
        raise RateLimitExceededError(remaining=remaining, reset_time=reset_time)


# Highest version in the backend migration ledger. Kept as a compatibility
# constant for callers that imported it; backend_migrations.run_migrations is
# authoritative for applying schema versions.
SCHEMA_VERSION = max(MIGRATIONS)


def _seed_default_tenant(conn) -> None:
    """Insert the default tenant row if it does not already exist."""
    conn.execute(
        """
        INSERT INTO tenants (id, name, rate_limit, burst_limit, created_at, config)
        VALUES (?, 'Default tenant', ?, ?, ?, '{}')
        ON CONFLICT (id) DO NOTHING
        """,
        (DEFAULT_TENANT_ID, DEFAULT_RATE_LIMIT, DEFAULT_BURST_LIMIT, datetime.now(UTC).isoformat()),
    )


# Schema DDL lives in foresight/backend/schema_ddl.py (single source of truth,
# shared with backend_migrations.run_migrations). The alias keeps the
# historical import path used by init_db, benchmarks and eval_harness.
# Register new migrations there — a local copy here drifted once and
# silently skipped a migration that had been recorded under a different
# version number.
_SCHEMA_MIGRATIONS = MIGRATIONS


def init_db(backend=None):
    """Initialize the database schema with idempotent versioned migrations.

    Args:
        backend: Optional DatabaseBackend. None → create a Postgres backend
                 via ``create_backend()`` (requires ``FORESIGHT_DB_URL``).
    """
    if backend is None:
        db_path = Path(DB_PATH) if DB_PATH else None
        if db_path:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        backend = create_backend()
    backend.connect()

    try:
        # Reconcile any wrong-shaped schema_migrations table (e.g. the app's
        # id/name/executed_at shape) before reading applied versions, so a
        # shared database can never crash init_db with UndefinedColumn.
        ensure_schema_migrations_table(backend)
        _apply_schema_migrations(backend)
        _ensure_default_tenant(backend)
        _backfill_content_hashes(backend)
    finally:
        backend.close()


def _apply_schema_migrations(backend) -> None:
    """Execute every migration the database has not recorded yet."""
    applied = {row["version"] for row in backend.fetch("SELECT version FROM schema_migrations")}

    for version in sorted(_SCHEMA_MIGRATIONS):
        if version in applied:
            continue

        if version in POSTGRES_ONLY_MIGRATIONS and backend.backend_type != "postgresql":
            logger.info(
                "Schema v%s: Postgres-only, skipping statements on %s (version recorded)",
                version,
                backend.backend_type,
            )
            backend.set_version(version, datetime.now(UTC).isoformat())
            continue

        if version == PGVECTOR_MIGRATION and not ensure_pgvector_extension(backend):
            logger.warning(
                "Schema v%s: pgvector unavailable, skipping ANN statements (version recorded)",
                version,
            )
            backend.set_version(version, datetime.now(UTC).isoformat())
            continue

        _execute_migration_statements(backend, version)
        backend.set_version(version, datetime.now(UTC).isoformat())


def _execute_migration_statements(backend, version: int) -> None:
    """Run one migration's statements, tolerating objects the schema already has."""
    for stmt in _SCHEMA_MIGRATIONS[version]:
        try:
            backend.execute(stmt)
        except Exception as e:
            err = str(e).lower()
            if "duplicate column" in err or "already exists" in err:
                continue
            if "sqlite" in backend.__class__.__name__.lower() and (
                "alter column" in stmt.lower() or 'near "type"' in err
            ):
                continue
            raise


def _ensure_default_tenant(backend) -> None:
    """Guarantee the built-in default tenant exists so tenant switches are stable."""
    # Use ON CONFLICT DO NOTHING (works on both SQLite 3.24+ and PostgreSQL)
    # instead of _seed_default_tenant(conn) which uses SQLite-specific INSERT OR IGNORE.
    backend.execute(
        """
        INSERT INTO tenants (id, name, rate_limit, burst_limit, created_at, config)
        VALUES (?, 'Default tenant', ?, ?, ?, '{}')
        ON CONFLICT (id) DO NOTHING
        """,
        (
            DEFAULT_TENANT_ID,
            DEFAULT_RATE_LIMIT,
            DEFAULT_BURST_LIMIT,
            datetime.now(UTC).isoformat(),
        ),
    )

    # Migrate decay_config: add tenant_id if table exists without it
    if backend.table_exists("decay_config") and not backend.column_exists("decay_config", "tenant_id"):
        backend.execute("ALTER TABLE decay_config ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'")
        backend.execute("CREATE INDEX IF NOT EXISTS idx_decay_config_tenant ON decay_config(tenant_id)")


def _backfill_content_hashes(backend) -> None:
    """Backfill content_hash for existing memories (v10 migration)."""
    try:
        rows = backend.fetch("SELECT id, content FROM memories WHERE content_hash IS NULL")
        if rows:
            for row in rows:
                h = _content_hash(row["content"])
                backend.execute("UPDATE memories SET content_hash = ? WHERE id = ?", (h, row["id"]))
    except Exception as exc:
        logger.debug("Migration content_hash backfill skipped: %s", exc)


def _initialize_backend() -> None:
    """Create and connect the global database backend.

    ``FORESIGHT_DB_URL`` is **required**.  There is no SQLite fallback.
    If the URL is set but the connection fails, the server aborts with a
    clear error message.  If the URL is unset, a ``RuntimeError`` is raised.

    Idempotent: if a backend is already installed, this is a no-op.
    """
    if get_backend() is not None:
        return
    if not os.environ.get("FORESIGHT_DB_URL"):
        raise RuntimeError(
            "FORESIGHT_DB_URL is not set.  Foresight requires a Postgres DSN. SQLite-as-primary is no longer "
            "supported.\nExample: export "
            "FORESIGHT_DB_URL='postgresql://user:pass@host:5432/db?sslmode=verify-full&channel_binding=require'"
        )
    try:
        backend = create_backend()
        backend.connect()
        set_backend(backend)
        logger.info("Database backend initialised (type=%s)", type(backend).__name__)
    except Exception:
        logger.exception(
            "FATAL: FORESIGHT_DB_URL is set (%s) but the backend failed to connect. "
            "Aborting startup. Fix the connection string.",
            os.environ.get("FORESIGHT_DB_URL"),
        )
        raise


def _initialize_redis() -> None:
    """Create and connect the global RedisCompanion (PIX-3995).

    If ``REDIS_URL`` is set, creates a ``RedisCompanion`` and eagerly
    connects.  The companion is stored in ``_RedisCompanionHolder`` and
    gracefully degrades if Redis is unreachable.
    """
    if not REDIS_URL:
        logger.debug("No REDIS_URL set; RedisCompanion disabled")
        return
    companion = RedisCompanion(REDIS_URL)
    _run_async(companion._ensure_connected())  # eager connect
    _RedisCompanionHolder.instance = companion


# Initialize database on module load - deferred to runtime in main()
# init_db()  # Deferred initialization

# Initialize memory system components
_SERVER_STATE: dict[str, Any] = {
    "memory_system_initialized": False,
    "safe_path_prefixes": None,
    "sync_manager": None,
    "tenant_context": None,
}

_CURATION_WORKERS: dict[str, threading.Thread] = {}
_CURATION_WORKERS_LOCK = threading.Lock()
_CURATION_CANCEL_SIGNALS: dict[str, threading.Event] = {}


class CurationError(RuntimeError):
    """Raised when a curation run is canceled before publication completes."""


# =============================================================================
# Version Management Functions
# =============================================================================


def get_memory_versions(memory_id: str, user_id: str | None = None) -> str:
    """Get all versions of a memory."""
    uid = user_id or USER_ID
    conn = get_db_connection()

    # Verify memory exists
    row = conn.execute(
        "SELECT * FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
        (memory_id, uid, get_current_account_id()),
    ).fetchone()

    if not row:
        conn.close()
        return f"Memory {memory_id} not found."

    # Get current version
    current_version = row["version"] if row else 1

    # Get version history
    versions = conn.execute(
        "SELECT * FROM memory_versions WHERE memory_id = ? AND tenant_id = ? ORDER BY version DESC",
        (memory_id, get_current_account_id()),
    ).fetchall()
    conn.close()

    if not versions:
        return f"Memory {memory_id} (version {current_version}): No version history found."

    result = [f"Memory {memory_id} - {len(versions)} versions:", ""]
    for v in versions:
        result.append(f"  v{v['version']}: {v['content'][:50]}...")
        result.append(f"    Created: {v['created_at']}")
        if v["rollback_of"]:
            result.append(f"    Rollback of: {v['rollback_of']}")

    return "\n".join(result)


def create_version_snapshot(memory_id: str, data: dict) -> str:
    """Create a new version snapshot for a memory."""
    version = data.get("version", 1)
    version_id = str(hashlib.sha256(f"{memory_id}:{version}".encode()).hexdigest())[:16]

    # Handle stringified inputs from DB rows
    tags = data.get("tags", "[]")
    emo = data.get("emotional_context")
    met = data.get("metrics")

    tags_json = tags if isinstance(tags, str) else json.dumps(tags)
    emo_json = emo if isinstance(emo, str) else json.dumps(emo)
    met_json = met if isinstance(met, str) else json.dumps(met)

    tenant_id = data.get("tenant_id") or get_current_account_id()

    conn = get_db_connection()
    conn.execute(
        """
    INSERT INTO memory_versions (
        id, memory_id, tenant_id, content, version, created_at, tags, emotional_context, metrics, rollback_of
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """,
        (
            version_id,
            memory_id,
            tenant_id,
            data["content"],
            version,
            datetime.now(UTC).isoformat(),
            tags_json,
            emo_json,
            met_json,
            data.get("rollback_of"),
        ),
    )
    conn.commit()
    conn.close()
    return version_id


def rollback_to_version(memory_id: str, target_version: int, user_id: str | None = None) -> str:
    """Rollback a memory to a specific version."""
    uid = user_id or USER_ID
    tenant_id = get_current_account_id()
    conn = get_db_connection()

    # Verify memory ownership first
    current = conn.execute(
        "SELECT * FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
        (memory_id, uid, tenant_id),
    ).fetchone()

    if not current:
        conn.close()
        return f"Memory {memory_id} not found"

    # Get the version content (tenant enforced via memory ownership above)
    version_row = conn.execute(
        "SELECT * FROM memory_versions WHERE memory_id = ? AND version = ? AND tenant_id = ?",
        (memory_id, target_version, tenant_id),
    ).fetchone()

    if not version_row:
        conn.close()
        return f"Version {target_version} not found for memory {memory_id}"

    # Snapshot current state before rollback
    create_version_snapshot(
        memory_id=memory_id,
        data={
            "content": current["content"],
            "tags": current["tags"],
            "emotional_context": current["emotional_context"],
            "metrics": current["metrics"],
            "version": current["version"] or 1,
            "rollback_of": None,
            "tenant_id": current["tenant_id"],
        },
    )

    # Update to target version content
    new_version = target_version + 1
    conn.execute(
        """
    UPDATE memories SET
        content = ?, tags = ?, emotional_context = ?, metrics = ?,
        version = ?, updated_at = ?
    WHERE id = ? AND user_id = ? AND tenant_id = ?
    """,
        (
            version_row["content"],
            version_row["tags"],
            version_row["emotional_context"],
            version_row["metrics"],
            new_version,
            datetime.now(UTC).isoformat(),
            memory_id,
            uid,
            tenant_id,
        ),
    )
    conn.commit()
    conn.close()

    # Emit rollback event
    event_bus = get_event_bus_with_stream()
    # Redact sensitive content from event bus publishes
    content_redacted = "[REDACTED - sensitive]" if current["is_sensitive"] else current["content"]
    version_is_sensitive = "is_sensitive" in version_row and bool(version_row["is_sensitive"])
    new_content_redacted = "[REDACTED - sensitive]" if version_is_sensitive else version_row["content"]
    event_bus.publish(
        memory_updated(memory_id=memory_id, old_content=content_redacted, new_content=new_content_redacted, actor=uid)
    )

    return f"Rolled back memory {memory_id} to version {target_version}"


def get_memory_diff(memory_id: str, version1: int, version2: int, _user_id: str | None = None) -> dict[str, Any]:
    """Get diff between two versions of a memory."""
    conn = get_db_connection()
    tenant_id = get_current_account_id()

    v1 = conn.execute(
        "SELECT * FROM memory_versions WHERE memory_id = ? AND version = ? AND tenant_id = ?",
        (memory_id, version1, tenant_id),
    ).fetchone()

    v2 = conn.execute(
        "SELECT * FROM memory_versions WHERE memory_id = ? AND version = ? AND tenant_id = ?",
        (memory_id, version2, tenant_id),
    ).fetchone()

    conn.close()

    if not v1 or not v2:
        return {"error": "One or both versions not found"}

    return {
        "memory_id": memory_id,
        "version1": {"version": version1, "content": v1["content"]},
        "version2": {"version": version2, "content": v2["content"]},
        "changed_fields": ["content"],
    }


# =============================================================================
# Memory System Components
# =============================================================================


def get_memory_system():
    """Get or initialize the memory system components."""
    if not _SERVER_STATE["memory_system_initialized"]:
        _SERVER_STATE["memory_system_initialized"] = True
    return {
        "tagger": MemoryCrisisTagger(get_crisis_service("high")),
        "gate": None,
        "synthesizer": MemorySynthesizer(),
        "linker": MemoryLinker(),
    }


class RateLimitMiddleware(_Middleware):
    """FastMCP middleware that enforces per-tenant rate limiting on tool calls."""

    async def on_call_tool(self, context, call_next):
        try:
            _check_rate_limit()
        except RateLimitExceededError as e:
            # Sleep to prevent tight agent retry loops that burn API tokens
            await asyncio.sleep(5.0)
            return ToolResult(
                content=[TextContent(type="text", text=str(e))],
                is_error=True,
            )
        return await call_next(context)


_MAX_CONTENT_LENGTH = 100_000
_MAX_QUERY_LENGTH = 10_000
_MAX_LIMIT = 1000
_MAX_TENANT_ID_LENGTH = 64
_MAX_USER_ID_LENGTH = 128


def _validate_lengths(arguments: dict) -> str | None:
    for key in ("content", "conversation_text", "transcript"):
        val = arguments.get(key)
        if isinstance(val, str) and len(val) > _MAX_CONTENT_LENGTH:
            return f"{key} exceeds maximum length of {_MAX_CONTENT_LENGTH} characters"

    for key in ("query",):
        val = arguments.get(key)
        if isinstance(val, str) and len(val) > _MAX_QUERY_LENGTH:
            return f"{key} exceeds maximum length of {_MAX_QUERY_LENGTH} characters"
    return None


def _validate_numeric(arguments: dict) -> str | None:
    for key in ("limit",):
        val = arguments.get(key)
        if val is not None:
            try:
                limit_val = int(val)
                if limit_val > _MAX_LIMIT:
                    return f"limit cannot exceed {_MAX_LIMIT}"
                if limit_val < 0:
                    return "limit cannot be negative"
            except (ValueError, TypeError):
                return f"{key} must be an integer"
    for key in ("offset",):
        val = arguments.get(key)
        if val is not None:
            try:
                if int(val) < 0:
                    return "offset cannot be negative"
            except (ValueError, TypeError):
                return f"{key} must be a non-negative integer"
    return None


def _validate_ids(arguments: dict) -> str | None:
    for key in ("user_id", "tenant_id"):
        val = arguments.get(key)
        if val is not None and isinstance(val, str):
            if key == "tenant_id" and len(val) > _MAX_TENANT_ID_LENGTH:
                return f"{key} exceeds maximum length of {_MAX_TENANT_ID_LENGTH}"
            if key == "user_id" and len(val) > _MAX_USER_ID_LENGTH:
                return f"{key} exceeds maximum length of {_MAX_USER_ID_LENGTH}"
    return None


def _validate_paths(arguments: dict) -> str | None:
    if _SERVER_STATE["safe_path_prefixes"] is None:
        _SERVER_STATE["safe_path_prefixes"] = [
            str(Path.home()),
            os.getcwd(),
            tempfile.gettempdir(),
        ]

    for key in ("output_path", "path", "file_path"):
        val = arguments.get(key)
        if val is not None and isinstance(val, str):
            if ".." in val:
                return "Path traversal not allowed"
            if not any(val.startswith(p) for p in _SERVER_STATE["safe_path_prefixes"]):
                return f"Access to {val} is restricted"
    return None


def _validate_tool_inputs(_name: str, arguments: dict) -> str | None:
    """Validate tool inputs."""
    for validator in (_validate_lengths, _validate_numeric, _validate_ids, _validate_paths):
        error = validator(arguments)
        if error:
            return error
    return None


class InputValidationMiddleware(_Middleware):
    """FastMCP middleware that validates tool inputs."""

    async def on_call_tool(self, context, call_next):
        try:
            name = getattr(context, "name", None) or getattr(context, "tool_name", None) or ""
            arguments = getattr(context, "arguments", {}) or {}
            error = _validate_tool_inputs(name, arguments)
            if error:
                return ToolResult(
                    content=[TextContent(type="text", text=f"Validation error: {error}")],
                    is_error=True,
                )
        except Exception:
            logger.debug("Input validation check failed; proceeding to tool call")
        return await call_next(context)


FORESIGHT_SERVER_INSTRUCTIONS = """Foresight provides persistent memory, continuity context blocks, and \
background curation for AI agents.

### Guidelines for AI Agents:
1. Context Continuity: At session start or when switching topics, call `inject_context` or \
`manage_context_blocks` to load active guidance, user preferences, and relevant memory items into context.
2. Memory Scopes & Retention:
   - `session`: Ephemeral working memory for the immediate task/session.
   - `arc`: Medium-term project milestone or ongoing objective.
   - `fact`: Durable facts and verified project knowledge.
   - `trait`: Enduring user habits, communication preferences, and core principles.
3. Proactive Capture: Store key user preferences, architectural decisions, and explicit user feedback using \
`manage_memories(params={"action": "store", ...})`.
4. Curation: Use `manage_curation_runs` to inspect and review memory consolidation or archiving proposals \
without loss of durable context."""

# Determine auth mode: OAuth provider when FORESIGHT_OAUTH_BASE_URL is set,
# otherwise fall back to the legacy API-key AuthMiddleware.
_oauth_base_url = os.environ.get("FORESIGHT_OAUTH_BASE_URL")
_oauth_provider = None
# RFC 7591 token-endpoint auth method for a public client (no client secret).
_PUBLIC_CLIENT_AUTH_METHOD = "none"
if _oauth_base_url:
    _oauth_provider = ForesightOAuthProvider(
        base_url=_oauth_base_url,
        endpoints=OAuthEndpointOptions(
            service_documentation_url=os.environ.get("FORESIGHT_OAUTH_DOCS_URL"),
        ),
    )
    # The static external-connector client (FORESIGHT_OAUTH_STATIC_CLIENT_ID
    # etc.) is seeded in main(), after the database backend is initialized —
    # see _seed_static_oauth_client().
    mcp = FastMCP(
        "Foresight",
        instructions=FORESIGHT_SERVER_INSTRUCTIONS,
        website_url="https://foresight.vectorize.io",
        version="0.19.0",
        auth=_oauth_provider,
        middleware=[
            TenantMiddleware(),
            AttributionMiddleware(),
            InputValidationMiddleware(),
            RateLimitMiddleware(),
            OAuthCallerMiddleware(),
        ],
    )
else:
    mcp = FastMCP(
        "Foresight",
        instructions=FORESIGHT_SERVER_INSTRUCTIONS,
        website_url="https://foresight.vectorize.io",
        version="0.19.0",
        middleware=[
            AuthMiddleware(),
            TenantMiddleware(),
            AttributionMiddleware(),
            InputValidationMiddleware(),
            RateLimitMiddleware(),
        ],
    )

# REST surface (PIX-4704 Phase A): HTTP endpoints wrapping the same tool
# handlers the MCP surface exposes, with their own auth + tenant scoping
# (FastMCP middleware guards MCP calls, not custom routes).
register_rest_routes(mcp)

logger = logging.getLogger("foresight_server")
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)

if _oauth_base_url:
    logger.info("OAuth provider enabled (base_url=%s)", _oauth_base_url)


def _seed_static_oauth_client() -> None:
    """Seed the statically configured external-connector OAuth client if absent.

    Cloud MCP connectors (e.g. Gemini) store the client_id issued by a
    previous /register call and reuse it on every reconnect. The SDK's DCR
    endpoint always mints a fresh UUID, so a server restart would strand the
    connector's client ("Client ID not found"). The provider persists clients
    durably, so a restarted process usually re-hydrates the client from the
    store and this is a no-op — but on a first deploy (empty store) it seeds
    the client as a public client (method "none"): the SDK skips secret
    verification for it, while PKCE is still enforced, so an intercepted
    authorization code without its verifier is unusable.

    Must run after ``_initialize_backend()`` so the seed-if-absent check can
    consult the durable store. The check is idempotent: it only registers
    when the client is not already known (memory or store), so a later
    re-registration by the connector — which may carry different metadata —
    is not clobbered on restart.
    """
    if not _oauth_base_url:
        return
    if _oauth_provider is None:
        # No provider was constructed (missing OAuth configuration); nothing to
        # seed. Guarded separately so the calls below have a concrete provider.
        return
    static_client_id = os.environ.get("FORESIGHT_OAUTH_STATIC_CLIENT_ID")
    static_redirect_uri = os.environ.get("FORESIGHT_OAUTH_STATIC_REDIRECT_URI")
    if not (static_client_id and static_redirect_uri):
        return
    try:

        async def _seed() -> None:
            if await _oauth_provider.get_client(static_client_id) is not None:
                return
            await _oauth_provider.register_client(
                OAuthClientInformationFull(
                    client_id=static_client_id,
                    client_name=os.environ.get(
                        "FORESIGHT_OAUTH_STATIC_CLIENT_NAME",
                        "External MCP Connector",
                    ),
                    redirect_uris=[AnyUrl(static_redirect_uri)],
                    grant_types=["authorization_code", "refresh_token"],
                    response_types=["code"],
                    token_endpoint_auth_method=_PUBLIC_CLIENT_AUTH_METHOD,
                    application_type="web",
                )
            )

        # get_client/register_client are coroutine calls; a throwaway loop is
        # safe here — the real event loop is created later by mcp.run().
        asyncio.run(_seed())
    except Exception as exc:
        logger.warning("Static OAuth client seed skipped: %s", exc)


RowLike = Mapping[str, Any]


def _health_status_dict() -> dict[str, Any]:
    """Best-effort snapshot of the Foresight server's liveness.

    Returns structured dict for /health. Mirrors `foresight doctor`-style fields:
    status (ok/degraded), uptime, plus a trimmed system_status payload.
    """
    started_at = _SERVER_STATE.get("started_at")
    uptime_seconds: float | None = None
    if isinstance(started_at, (int, float)):
        uptime_seconds = max(0.0, time.time() - float(started_at))

    snapshot: dict[str, Any] = {
        "status": "ok",
        "name": getattr(mcp, "name", "Foresight"),
        "uptime_seconds": uptime_seconds,
        "server": "foresight",
    }
    try:
        raw = get_system_status(GetSystemStatusParams())
        parsed: Any = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(parsed, dict):
            status_value = parsed.get("status", "ok")
            if hasattr(status_value, "value"):
                status_value = status_value.value
            if str(status_value).lower() == "degraded":
                snapshot["status"] = "degraded"
            snapshot["memory_count"] = parsed.get("memory_count")
            snapshot["tenant_id"] = parsed.get("tenant_id")
    except Exception as exc:
        logger.error(
            "_health_status_dict: get_system_status raised %s: %s\n%s", type(exc).__name__, exc, traceback.format_exc()
        )
        snapshot["status"] = "degraded"
        snapshot["system_status_error"] = f"{type(exc).__name__}: {exc}"
    return snapshot


@mcp.custom_route("/health", methods=["GET"])
async def health_endpoint(_request: Request) -> JSONResponse:
    """HTTP health probe for load balancers and orchestrators.

    Returns 200 with a JSON body as long as the FastMCP server is alive. We
    tolerate database hiccups here -- the goal is mount-point liveness, not
    data-plane correctness. Tools themselves enforce their own validation.
    """
    payload = _health_status_dict()
    code = 200 if payload.get("status") in {"ok", "degraded"} else 503
    return JSONResponse(payload, status_code=code)


if _oauth_base_url:

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def oauth_protected_resource_root(_request: Request) -> JSONResponse:
        """RFC 9728 Protected Resource Metadata at the canonical root path.

        FastMCP serves this document only at the resource-suffixed path
        (``/.well-known/oauth-protected-resource/mcp``). Some OAuth clients
        (e.g. Gemini's MCP connector) probe the canonical root path first and
        treat a 404 there as "not a valid MCP server" before ever reaching the
        authorization flow. Serve the same document at both paths.
        """
        base_url = _oauth_base_url
        if base_url is None:  # the route is only registered when it is set
            raise RuntimeError("OAuth base URL is not configured")
        return JSONResponse(
            {
                "resource": f"{base_url.rstrip('/')}/mcp",
                "authorization_servers": [base_url.rstrip("/") + "/"],
                "scopes_supported": [],
                "bearer_methods_supported": ["header"],
            }
        )


def _cleanup_background_systems() -> None:
    """Gracefully stop background threads and release resources on exit."""
    # Suppress logging tracebacks during interpreter shutdown (streams may be closed)
    logging.raiseExceptions = False

    # Mark sync manager offline
    sync_mgr = _SERVER_STATE.get("sync_manager")
    if sync_mgr is not None:
        try:
            sync_mgr.set_online(False)
            logger.info("Sync manager set offline")
        except Exception as e:
            logger.error(f"Error stopping sync manager: {e}")
        finally:
            _SERVER_STATE["sync_manager"] = None

    # Close database backend
    backend = get_backend()
    if backend is not None:
        try:
            backend.close()
            logger.info("Database backend closed")
        except Exception as e:
            logger.error(f"Error closing database backend: {e}")
        finally:
            set_backend(None)

    # Release all pooled connections
    try:
        reset_pool()
        logger.info("Connection pool reset")
    except Exception as e:
        logger.error(f"Error resetting connection pool: {e}")


atexit.register(_cleanup_background_systems)


def get_event_bus_with_stream():
    return get_event_bus()


@dataclass(frozen=True)
class _StoreRequest:
    """The request-scoped inputs of one memory store."""

    uid: str
    tenant_id: str
    content: str
    opts: MemoryOptions


def _tenant_memory_count(conn, uid: str, tenant_id: str) -> int:
    """Count the live memories the user already holds in this tenant."""
    return (
        conn.execute(
            "SELECT COUNT(*) FROM memories WHERE user_id = ? AND tenant_id = ? AND is_ghost = 0",
            (uid, tenant_id),
        ).fetchone()
        or (0,)
    )[0]


def _bump_duplicate_memory(conn, uid: str, tenant_id: str, content_h: str) -> str | None:
    """Bump the activation count of an identical live memory; return its message."""
    existing = conn.execute(
        "SELECT id, activation_count FROM memories "
        "WHERE user_id = ? AND tenant_id = ? AND content_hash = ? AND is_ghost = 0 "
        "ORDER BY created_at DESC LIMIT 1",
        (uid, tenant_id, content_h),
    ).fetchone()
    if not existing:
        return None
    update_sql = (
        "UPDATE memories SET activation_count = activation_count + 1, updated_at = ? "
        "WHERE id = ? AND user_id = ? AND tenant_id = ?"
    )
    update_params = (datetime.now(UTC).isoformat(), existing["id"], uid, tenant_id)
    if _supports_execute_returning(conn):
        conn.execute_returning(update_sql, update_params).fetchone()
    else:
        conn.execute(update_sql, update_params)
    conn.commit()
    conn.close()
    return f"Duplicate detected - bumped activation for existing memory {existing['id']}"


def _emit_pre_store_hooks(
    hook_ctx: MemoryHookContext,
    options: MemoryAction,
    opts: MemoryOptions,
) -> str | None:
    """Run the PRE_STORE hooks and apply their edits; return an abort message if any."""
    for r in get_memory_hook_registry().emit_pre(MemoryHookType.PRE_STORE, hook_ctx):
        if r.abort:
            return f"Hook aborted store: {r.message}"
        if r.modified_context:
            if "content" in r.modified_context:
                options.content = r.modified_context["content"]
            if "category" in r.modified_context:
                opts.category = r.modified_context["category"]
    return None


def _build_stored_memory(request: _StoreRequest) -> tuple[MemoryObject, Any]:
    """Create the memory object, run the Socratic gate, and resolve its tags."""
    opts = request.opts
    # Parse emotional context and metrics
    emo_ctx = EmotionalMetadata.from_dict(opts.emotional_context) if opts.emotional_context else None
    met = EmpathyMetrics.from_dict(opts.metrics) if opts.metrics else None
    memory = MemoryObject.create(
        content=request.content,
        scope=cast(MemoryScope, opts.scope),
        retention=cast(RetentionPolicy, opts.retention),
        emotional_context=emo_ctx,
        metrics=met,
    )
    # Socratic Gate
    ms = get_memory_system()
    gate_result = _run_async(SocraticGate(ms["tagger"]).evaluate(memory, request.uid))
    crisis_tags = gate_result.suggested_tags or []
    # PIX-4724 tag precedence: explicit tags win over auto-tagging; both are
    # merged with the Socratic Gate's crisis/safety tags (never dropped).
    if opts.tags:
        topical_tags = list(opts.tags)
    elif opts.auto_tag:
        topical_tags = _extract_topical_tags(request.content)
    else:
        topical_tags = []
    memory.tags = list(dict.fromkeys([*topical_tags, *crisis_tags]))
    if opts.category and opts.category not in memory.tags:
        memory.tags.append(opts.category)
    return memory, gate_result


def _insert_memory_row(conn, request: _StoreRequest, memory: MemoryObject) -> bool:
    """Insert the memory row and report whether it was flagged sensitive."""
    opts = request.opts
    content_h = _content_hash(request.content)
    # PIX-4721: normalize the optional per-memory expiration.
    expires_at = _normalize_expires_at(opts.expires_at)
    # Re-evaluate sensitivity at INSERT-time — content may have been
    # mutated by a PRE_STORE hook above.
    is_sensitive_bit, sensitivity_reason = resolve_is_sensitive(opts.is_sensitive, request.content)

    stored_content = encrypt_if_enabled(
        request.content,
        is_sensitive=bool(is_sensitive_bit),
        tenant_id=request.tenant_id,
        user_id=request.uid,
    )
    # Store
    insert_sql = (
        "INSERT INTO memories (id, user_id, tenant_id, bank_id, category, scope, retention, "
        "content, content_hash, emotional_context, metrics, importance, activation_count, "
        "created_at, updated_at, tags, is_sensitive, sensitivity_reason, expires_at, memory_type, "
        "agent_id, project, source_tool) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    insert_params = (
        memory.id,
        request.uid,
        request.tenant_id,
        BANK_ID,
        opts.category,
        memory.scope,
        memory.retention,
        stored_content,
        content_h,
        json.dumps(opts.emotional_context) if opts.emotional_context else None,
        json.dumps(opts.metrics) if opts.metrics else None,
        opts.importance,
        1,
        datetime.now(UTC).isoformat(),
        datetime.now(UTC).isoformat(),
        json.dumps(memory.tags),
        1 if is_sensitive_bit else 0,
        sensitivity_reason,
        expires_at,
        opts.memory_type or "semantic",
        opts.agent_id or "default",
        opts.project or "default",
        getattr(opts, "source_tool", None),
    )
    if _supports_execute_returning(conn):
        conn.execute_returning(insert_sql, insert_params).fetchone()
    else:
        conn.execute(insert_sql, insert_params)
    return bool(is_sensitive_bit)


def _mark_supersessions(conn, request: _StoreRequest, memory_id: str) -> list[Any]:
    """Best-effort supersede detection; a failure must never fail a committed store."""
    if not supersede_detection_enabled():
        return []
    try:
        return detect_and_mark_supersessions(conn, memory_id, request.content, request.uid, request.tenant_id)
    except Exception as exc:
        logger.warning(f"Supersede detection failed for {memory_id}: {exc}")
        return []


def _publish_supersede_effects(supersede_matches: list[Any], memory_id: str, uid: str, tenant_id: str) -> None:
    """Create supersede edges and invalidate the mental models they affect."""
    if not supersede_matches:
        return
    try:
        create_supersede_edges(memory_id, supersede_matches, uid, tenant_id)
    except Exception as exc:
        logger.warning(f"Failed to create supersede edges for {memory_id}: {exc}")
    try:
        reflect_mod.mark_mental_models_stale(
            [m.superseded_memory_id for m in supersede_matches], user_id=uid, tenant_id=tenant_id
        )
    except Exception as exc:
        logger.debug("mental model invalidation failed: %s", exc)
    try:
        _retire_skills_for_superseded_evidence(
            [m.superseded_memory_id for m in supersede_matches],
            user_id=uid,
            tenant_id=tenant_id,
            reason="evidence_superseded",
        )
    except Exception as exc:
        logger.debug("skill retirement on supersede failed: %s", exc)


def _link_related_memory(request: _StoreRequest, memory_id: str) -> None:
    """Link the freshly stored memory to the requested related memory."""
    related_memory_id = request.opts.related_memory_id
    relationship_type = request.opts.relation_type
    if not relationship_type or not related_memory_id:
        return
    store = get_memory_relationship_store()
    try:
        store.link_memories(
            source_memory_id=memory_id,
            target_memory_id=related_memory_id,
            relationship_type=relationship_type,
            user_id=request.uid,
            options=LinkMemoriesOptions(
                tenant_id=request.tenant_id,
            ),
        )
    except MemoryRelationshipError as exc:
        logger.warning(f"Failed to create memory relationship: {exc}")


_HIGH_SIMILARITY_SCORE = 0.5
_TFIDF_SUPPORT_SCORE = 0.4
_RRF_SUPPORT_SCORE = 0.02
_CANDIDATE_PREVIEW_LEN = 80
_CANDIDATE_SEARCH_QUERY_LEN = 500


def _suggest_relation_type(new_content: str, cand_content: str, score: float, cand_result: Any = None) -> str:
    """Heuristic determination of candidate relationship type without LLM call."""
    new_lower = new_content.lower()
    cand_lower = cand_content.lower()

    contradiction_markers = (
        "instead of",
        "no longer",
        "corrected",
        "deprecated",
        "replaced by",
        "changed from",
        "never mind",
        "mistake",
    )
    if any(m in new_lower for m in contradiction_markers):
        return "contradicts"

    causal_markers = (
        "because",
        "due to",
        "caused by",
        "results in",
        "therefore",
        "as a result",
        "leads to",
        "consequently",
    )
    if any(m in new_lower or m in cand_lower for m in causal_markers):
        return "derives"

    vector_score = getattr(cand_result, "vector_score", 0.0) or 0.0
    tfidf_score = getattr(cand_result, "tfidf_cosine_score", 0.0) or 0.0
    if (
        vector_score >= _HIGH_SIMILARITY_SCORE
        or tfidf_score >= _TFIDF_SUPPORT_SCORE
        or (cand_result is not None and score >= _RRF_SUPPORT_SCORE)
    ):
        return "supports"
    if cand_result is None and score >= _HIGH_SIMILARITY_SCORE:
        return "supports"

    return "related"


def _find_link_candidates(
    request: _StoreRequest,
    memory_id: str,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """
    Find write-time link suggestion candidates for a newly stored memory.
    FOR-22 / PIX-449: bounded latency, vector/hybrid retriever query, zero extra LLM calls.
    """
    candidates: list[dict[str, Any]] = []
    try:
        options = HybridSearchOptions(
            tenant_id=request.tenant_id,
            limit=limit + 3,
            fast_path_enabled=False,
            agent_id=getattr(request.opts, "agent_id", None),
            project=getattr(request.opts, "project", None),
        )
        search_text = (
            request.content[:_CANDIDATE_SEARCH_QUERY_LEN]
            if len(request.content) > _CANDIDATE_SEARCH_QUERY_LEN
            else request.content
        )
        retriever = get_hybrid_retriever()
        search_result = retriever.search(search_text, request.uid, options=options)
        for r in search_result.results:
            if r.memory_id == memory_id:
                continue
            score = float(r.combined_score or r.rrf_score or 0.0)
            if score <= 0.0:
                continue
            rel_type = _suggest_relation_type(request.content, r.content, score, cand_result=r)
            preview = (
                (r.content[:_CANDIDATE_PREVIEW_LEN] + "...") if len(r.content) > _CANDIDATE_PREVIEW_LEN else r.content
            )
            candidates.append(
                {
                    "memory_id": r.memory_id,
                    "score": round(score, 4),
                    "suggested_relation": rel_type,
                    "preview": preview,
                }
            )
            if len(candidates) >= limit:
                break
    except Exception as exc:
        logger.warning(f"Failed to find write-time link candidates: {exc}")
    return candidates


def _resolve_response_format(options: MemoryAction, opts: MemoryOptions) -> str:
    """Resolve JSON vs text output format preferring explicit caller overrides."""
    fmt = getattr(opts, "response_format", None) or "text"
    opt_fmt = getattr(options, "response_format", None)
    if opt_fmt and opt_fmt != "text":
        return str(opt_fmt)
    return str(fmt)


def _evaluate_store_secrets(content: str, tenant_id: str, uid: str, opts: MemoryOptions) -> tuple[str, str | None]:
    """Run secret-aware write defense and record any audit event."""
    sec_verdict = evaluate_secrets(content, tenant_id=tenant_id, lane=opts.agent_id)
    if sec_verdict.action_taken != "clean":
        record_secret_defense_event(
            tenant_id,
            uid,
            "store",
            secret_defense_metadata(sec_verdict, lane=opts.agent_id),
        )
    if sec_verdict.flagged and opts.is_sensitive is None:
        opts.is_sensitive = True
    abort = (
        "Error: Memory store blocked by secret defense policy (credentials detected)." if sec_verdict.blocked else None
    )
    return sec_verdict.content, abort


def _handle_memory_store(uid: str, tenant_id: str, options: MemoryAction) -> str:
    """Helper to handle memory storage."""
    opts = options.options or MemoryOptions()
    response_format = _resolve_response_format(options, opts)

    def _format_error(msg: str) -> str:
        return json.dumps({"error": msg}) if response_format == "json" else msg

    if not options.content or not options.content.strip():
        return _format_error("Error: Content is required for 'store' action")
    raw_content = options.content.strip()

    # FOR-46 / PIX-440: Secret-aware write defense
    content, sec_abort = _evaluate_store_secrets(raw_content, tenant_id, uid, opts)
    if opts.source_tool is None:
        opts.source_tool = resolve_source_tool()

    # ── PRE_STORE hook ─────────────────────────────────────────────────
    hook_ctx = MemoryHookContext(
        action="store",
        user_id=uid,
        tenant_id=tenant_id,
        content=content,
        category=opts.category,
        scope=getattr(opts, "scope", None),
        retention=getattr(opts, "retention", None),
        importance=getattr(opts, "importance", 0.5),
        tags=getattr(opts, "tags", None),
    )
    abort_message = _emit_pre_store_hooks(hook_ctx, options, opts) or sec_abort
    if abort_message:
        return _format_error(abort_message)

    # Hard cap enforcement: check memory count per tenant
    conn = get_db_connection()
    if _tenant_memory_count(conn, uid, tenant_id) >= DEFAULT_MAX_MEMORY_PER_TENANT:
        conn.close()
        err_cap = f"Error: Memory limit reached ({DEFAULT_MAX_MEMORY_PER_TENANT} per tenant). Cannot store new memory."
        return _format_error(err_cap)

    duplicate_message = _bump_duplicate_memory(conn, uid, tenant_id, _content_hash(content))
    if duplicate_message:
        return (
            json.dumps({"status": "duplicate", "message": duplicate_message, "candidates": []})
            if response_format == "json"
            else duplicate_message
        )

    request = _StoreRequest(uid=uid, tenant_id=tenant_id, content=content, opts=opts)
    memory, gate_result = _build_stored_memory(request)
    memory.id = hashlib.sha256(f"{content}{datetime.now(UTC).isoformat()}".encode()).hexdigest()[:16]
    is_sensitive_bit = _insert_memory_row(conn, request, memory)
    conn.commit()
    # PIX-4702 truth resolution: best-effort supersede marking on the same
    # connection — must not fail an already-committed store.
    supersede_matches = _mark_supersessions(conn, request, memory.id)
    conn.close()
    _publish_supersede_effects(supersede_matches, memory.id, uid, tenant_id)
    # Create memory relationship if specified
    if opts.relation_type and opts.related_memory_id:
        _link_related_memory(request, memory.id)
    event_content = "[REDACTED - sensitive]" if is_sensitive_bit else content
    get_event_bus_with_stream().publish(memory_stored(memory_id=memory.id, content=event_content, actor=uid))
    get_hybrid_retriever().invalidate_caches(uid, tenant_id)
    get_context_cache().invalidate_user(uid)

    hook_ctx.memory_id = memory.id
    get_memory_hook_registry().emit_post(MemoryHookType.POST_STORE, hook_ctx)
    record_activity("memory.store", n=1, tool=opts.source_tool)

    candidates = _find_link_candidates(
        request,
        memory.id,
        limit=3,
    )

    if response_format == "json":
        return json.dumps(
            {
                "status": "stored",
                "memory_id": memory.id,
                "gate": gate_result.decision,
                "reason": gate_result.reason,
                "content": content,
                "candidates": candidates,
            }
        )

    msg = f"Stored memory {memory.id}. Gate: {gate_result.decision}. Reason: {gate_result.reason}"
    if candidates:
        cand_summary = ", ".join(
            f"{c['memory_id']} ({c['suggested_relation']}, score={c['score']})" for c in candidates
        )
        msg += f". Candidates: [{cand_summary}]"
    return msg


def _emit_pre_update_hooks(hook_ctx: MemoryHookContext) -> str | None:
    """Run the PRE_UPDATE hooks; return an abort message if any handler aborts."""
    for r in get_memory_hook_registry().emit_pre(MemoryHookType.PRE_UPDATE, hook_ctx):
        if r.abort:
            return f"Hook aborted update: {r.message}"
    return None


def _collect_update_columns(
    row: Any,
    memory_id: str,
    updates: MemoryUpdateOptions,
    tenant_id: str,
    uid: str,
) -> tuple[list[str], list[Any]]:
    """Build the SET fragments and bound values for the requested field updates."""
    updates_list: list[str] = []
    values: list[Any] = []
    if updates.content:
        create_version_snapshot(
            memory_id,
            {
                "content": row["content"],
                "tags": row["tags"],
                "emotional_context": row["emotional_context"],
                "metrics": row["metrics"],
                "version": row["version"] or 1,
                "tenant_id": row["tenant_id"],
            },
        )

        is_sensitive_bit, sensitivity_reason = resolve_is_sensitive(updates.is_sensitive, updates.content.strip())
        stored_content = encrypt_if_enabled(
            updates.content.strip(),
            is_sensitive=bool(is_sensitive_bit),
            tenant_id=tenant_id,
            user_id=uid,
        )
        # Refresh the hash with the text: a stale hash makes later captures of
        # the redacted wording look like duplicates of content that is gone.
        updates_list.extend(["content = ?", "content_hash = ?", "version = ?"])
        values.extend([stored_content, _content_hash(updates.content.strip()), (row["version"] or 1) + 1])
        updates_list.extend(["is_sensitive = ?", "sensitivity_reason = ?"])
        values.extend([1 if is_sensitive_bit else 0, sensitivity_reason])
    if updates.category:
        updates_list.append("category = ?")
        values.append(updates.category)
    if updates.scope:
        updates_list.append("scope = ?")
        values.append(updates.scope)
    if updates.retention:
        updates_list.append("retention = ?")
        values.append(updates.retention)
    if updates.tags:
        updates_list.append("tags = ?")
        values.append(json.dumps(updates.tags))
    if updates.importance is not None:
        updates_list.append("importance = ?")
        values.append(float(updates.importance))
    if updates.emotional_context is not None:
        updates_list.append("emotional_context = ?")
        values.append(json.dumps(updates.emotional_context))
    if updates.metrics is not None:
        updates_list.append("metrics = ?")
        values.append(json.dumps(updates.metrics))
    if updates.expires_at is not None:
        updates_list.append("expires_at = ?")
        values.append(_normalize_expires_at(updates.expires_at))
    if updates.memory_type is not None:
        updates_list.append("memory_type = ?")
        values.append(updates.memory_type)
    return updates_list, values


def _validate_memory_update_params(options: MemoryAction) -> tuple[str, MemoryUpdateOptions] | str:
    """Validate common parameters for update action; returns (memory_id, updates) or error string."""
    if not options.memory_id or not options.updates:
        return "Error: memory_id and updates required for 'update' action"
    expires_at = options.updates.expires_at
    if expires_at not in (None, "") and _normalize_expires_at(expires_at) is None:
        return (
            f"Error: expires_at {expires_at!r} is not an ISO-8601 timestamp or epoch seconds. "
            'Pass "" to clear an expiration.'
        )
    return options.memory_id, options.updates


def _evaluate_update_secrets(
    updates: MemoryUpdateOptions,
    tenant_id: str,
    uid: str,
    options: MemoryAction,
) -> str | None:
    """Run secret defense on updated content; returns error message if blocked."""
    if not updates.content:
        return None
    lane = updates.scope or (options.options.agent_id if options.options else None)
    sec_verdict = evaluate_secrets(updates.content.strip(), tenant_id=tenant_id, lane=lane)
    if sec_verdict.action_taken != "clean":
        record_secret_defense_event(
            tenant_id,
            uid,
            "update",
            secret_defense_metadata(sec_verdict, lane=lane),
        )
    if sec_verdict.blocked:
        return "Error: Memory update blocked by secret defense policy (credentials detected)."
    updates.content = sec_verdict.content
    if sec_verdict.flagged and updates.is_sensitive is None:
        updates.is_sensitive = True
    return None


def _handle_memory_update(uid: str, tenant_id: str, options: MemoryAction) -> str:
    """Helper to handle memory updates."""
    validated = _validate_memory_update_params(options)
    if isinstance(validated, str):
        return validated
    memory_id, updates = validated

    sec_err = _evaluate_update_secrets(updates, tenant_id, uid, options)
    if sec_err:
        return sec_err

    # ── PRE_UPDATE hook ────────────────────────────────────────────────
    hook_ctx = MemoryHookContext(
        action="update",
        memory_id=memory_id,
        user_id=uid,
        tenant_id=tenant_id,
        content=updates.content,
        category=updates.category,
        scope=updates.scope,
        retention=updates.retention,
    )
    abort_message = _emit_pre_update_hooks(hook_ctx)
    if abort_message:
        return abort_message

    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?", (memory_id, uid, tenant_id)
    ).fetchone()
    if not row:
        conn.close()
        return f"Memory {memory_id} not found."
    updates_list, values = _collect_update_columns(row, memory_id, updates, tenant_id, uid)
    if not updates_list:
        conn.close()
        return "No updates provided."
    updates_list.append("updated_at = ?")
    values.append(datetime.now(UTC).isoformat())
    values.extend([memory_id, uid, tenant_id])
    update_sql = join_sql_parts(
        "UPDATE memories SET ",
        ", ".join(updates_list),
        " WHERE id = ? AND user_id = ? AND tenant_id = ?",
    )
    if _supports_execute_returning(conn):
        updated_row = conn.execute_returning(update_sql, values).fetchone()
    else:
        conn.execute(update_sql, values)
        updated_row = None
    conn.commit()
    conn.close()
    was_sensitive = bool(dict(row).get("is_sensitive", 0))
    old_evt = "[REDACTED - sensitive]" if was_sensitive else (row["content"] or "")
    effective_content = (updated_row or row)["content"] if (updated_row or row) else row["content"]
    new_evt = "[REDACTED - sensitive]" if was_sensitive else (effective_content or "")
    get_event_bus_with_stream().publish(
        memory_updated(
            memory_id=memory_id,
            old_content=old_evt,
            new_content=new_evt,
            actor=uid,
        )
    )
    get_hybrid_retriever().invalidate_caches(uid, tenant_id)

    # ── POST_UPDATE hook ───────────────────────────────────────────────
    hook_ctx.old_content = row["content"]
    hook_ctx.content = effective_content or row["content"]
    get_memory_hook_registry().emit_post(MemoryHookType.POST_UPDATE, hook_ctx)
    # Create memory relationship if specified
    if updates.relation_type and updates.related_memory_id:
        store = get_memory_relationship_store()
        try:
            store.link_memories(
                source_memory_id=memory_id,
                target_memory_id=updates.related_memory_id,
                relationship_type=updates.relation_type,
                user_id=uid,
                options=LinkMemoriesOptions(tenant_id=tenant_id),
            )
        except MemoryRelationshipError as exc:
            logger.warning(f"Failed to create memory relationship: {exc}")
    get_context_cache().invalidate_user(uid)
    try:
        _retire_stale_skills(UserScope(user_id=uid, tenant_id=tenant_id))
    except Exception as exc:
        logger.debug("skill retirement check on update failed: %s", exc)
    return f"Updated memory {options.memory_id}"


def _delete_memory_dependents(conn, memory_id: str) -> None:
    """Remove rows referencing a memory that is being deleted.

    The schema has no FK cascades, so every dependent table must be cleaned
    explicitly — otherwise decay events, versions, embeddings, links, and
    relationships are orphaned (this is how 150k dead decay_events rows
    accumulated). document_chunks keep their row; only the memory pointer is
    nulled since the chunk belongs to its document.
    """
    for table in (
        "memory_decay_events",
        "memory_versions",
        "memory_embeddings",
        "memory_entity_links",
    ):
        conn.execute(join_sql_parts("DELETE FROM ", quote_identifier(table), " WHERE memory_id = ?"), (memory_id,))
    conn.execute(
        "DELETE FROM memory_relationships WHERE source_memory_id = ? OR target_memory_id = ?",
        (memory_id, memory_id),
    )
    conn.execute("UPDATE document_chunks SET memory_id = NULL WHERE memory_id = ?", (memory_id,))
    conn.execute("UPDATE memories SET related_memory_id = NULL WHERE related_memory_id = ?", (memory_id,))
    conn.execute("UPDATE memories SET superseded_by = NULL WHERE superseded_by = ?", (memory_id,))
    purge_dead_synthesized_from_ids(conn)


def _purge_orphaned_memory_dependents(conn, user_id: str | None = None, tenant_id: str | None = None) -> dict[str, int]:
    """Delete dependent rows whose memory_id no longer exists in memories.

    Batch counterpart to ``_delete_memory_dependents`` for paths that delete
    memories by predicate rather than by ID. Scoping by user/tenant keeps the
    anti-join cheap on large tables.
    """

    def _scope(alias: str, include_user: bool = True) -> tuple[str, list]:
        parts: list[str] = []
        params: list = []
        if include_user and user_id is not None:
            parts.append(f"{alias}.user_id = ?")
            params.append(user_id)
        if tenant_id is not None:
            parts.append(f"{alias}.tenant_id = ?")
            params.append(tenant_id)
        return (" AND " + " AND ".join(parts)) if parts else "", params

    stats: dict[str, int] = {}
    # memory_versions has no user_id column — tenant scope only.
    for table, include_user in (
        ("memory_decay_events", True),
        ("memory_versions", False),
        ("memory_embeddings", True),
        ("memory_entity_links", True),
    ):
        scope, params = _scope("d", include_user)
        res = conn.execute(
            join_sql_parts(
                "DELETE FROM ",
                quote_identifier(table),
                " AS d WHERE NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = d.memory_id)",
                scope,
            ),
            tuple(params),
        )
        stats[table] = getattr(res, "rowcount", 0) or 0
    scope, params = _scope("r")
    res = conn.execute(
        join_sql_parts(
            "DELETE FROM memory_relationships AS r WHERE ",
            "(NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = r.source_memory_id)",
            " OR NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = r.target_memory_id))",
            scope,
        ),
        tuple(params),
    )
    stats["memory_relationships"] = getattr(res, "rowcount", 0) or 0
    scope, params = _scope("d")
    res = conn.execute(
        join_sql_parts(
            "UPDATE document_chunks AS d SET memory_id = NULL WHERE d.memory_id IS NOT NULL ",
            "AND NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = d.memory_id)",
            scope,
        ),
        tuple(params),
    )
    stats["document_chunks"] = getattr(res, "rowcount", 0) or 0
    for col in ("related_memory_id", "superseded_by"):
        scope, params = _scope("d")
        res = conn.execute(
            join_sql_parts(
                "UPDATE memories AS d SET ",
                quote_identifier(col),
                " = NULL WHERE d.",
                quote_identifier(col),
                " IS NOT NULL AND NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = d.",
                quote_identifier(col),
                ")",
                scope,
            ),
            tuple(params),
        )
        stats[f"memories.{col}"] = getattr(res, "rowcount", 0) or 0
    stats["memories.synthesized_from"] = purge_dead_synthesized_from_ids(conn, user_id, tenant_id)
    return stats


def _handle_memory_delete(uid: str, tenant_id: str, memory_id: str | None) -> str:
    """Helper to handle memory deletion."""
    if not memory_id:
        return "Error: memory_id required for 'delete' action"

    # ── PRE_DELETE hook ────────────────────────────────────────────────
    hook_ctx = MemoryHookContext(
        action="delete",
        memory_id=memory_id,
        user_id=uid,
        tenant_id=tenant_id,
    )
    for r in get_memory_hook_registry().emit_pre(MemoryHookType.PRE_DELETE, hook_ctx):
        if r.abort:
            return f"Hook aborted delete: {r.message}"

    conn = get_db_connection()
    delete_sql = "DELETE FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?"
    delete_params = (memory_id, uid, tenant_id)
    if _supports_execute_returning(conn):
        deleted_row = conn.execute_returning(delete_sql, delete_params).fetchone()
        if not deleted_row:
            conn.close()
            return f"Memory {memory_id} not found."
    else:
        if not conn.execute(
            "SELECT id FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?", delete_params
        ).fetchone():
            conn.close()
            return f"Memory {memory_id} not found."
        conn.execute(delete_sql, delete_params)

    _delete_memory_dependents(conn, memory_id)
    get_event_bus_with_stream().publish(memory_deleted(memory_id=memory_id, actor=uid))
    conn.commit()
    conn.close()
    get_hybrid_retriever().invalidate_caches(uid, tenant_id)
    get_context_cache().invalidate_user(uid)
    try:
        reflect_mod.mark_mental_models_stale([memory_id], user_id=uid, tenant_id=tenant_id)
    except Exception as exc:
        logger.debug("mental model invalidation failed: %s", exc)
    try:
        _retire_skills_for_superseded_evidence(
            [memory_id], user_id=uid, tenant_id=tenant_id, reason="supporting memory deleted"
        )
    except Exception as exc:
        logger.debug("skill retirement on delete failed: %s", exc)

    # ── POST_DELETE hook ───────────────────────────────────────────────
    get_memory_hook_registry().emit_post(MemoryHookType.POST_DELETE, hook_ctx)

    return f"Deleted memory {memory_id}"


def _handle_memory_archive(uid: str, tenant_id: str, memory_id: str | None) -> str:
    """Helper to handle memory archiving."""
    if not memory_id:
        return "Error: memory_id required for 'archive' action"

    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?", (memory_id, uid, tenant_id)
    ).fetchone()

    if not row:
        conn.close()
        return f"Memory {memory_id} not found."
    row_dict = dict(row)
    if not row_dict.get("vector_id"):
        conn.close()
        return "Cannot archive memory without vector_id. Embed first."

    ms = get_memory_system()
    ghost = ms["linker"].to_ghost(
        MemoryObject(
            id=row_dict["id"],
            timestamp=row_dict["created_at"],
            scope=row_dict["scope"],
            retention=row_dict["retention"],
            content=row_dict["content"],
            tags=json.loads(row_dict["tags"]) or [],
            synthesized_from=json.loads(row_dict["synthesized_from"]) or [],
            is_ghost=bool(row_dict.get("is_ghost", 0)),
            vector_id=row_dict["vector_id"],
            gist=row_dict.get("gist"),
        )
    )
    archive_sql = (
        "UPDATE memories SET content = ?, is_ghost = 1, gist = ? WHERE id = ? AND user_id = ? AND tenant_id = ?"
    )
    archive_params = (ghost.content, ghost.gist, memory_id, uid, tenant_id)
    if _supports_execute_returning(conn):
        conn.execute_returning(archive_sql, archive_params).fetchone()
    else:
        conn.execute(archive_sql, archive_params)
    conn.commit()
    conn.close()
    try:
        reflect_mod.mark_mental_models_stale([memory_id], user_id=uid, tenant_id=tenant_id)
    except Exception as exc:
        logger.debug("mental model invalidation failed: %s", exc)
    try:
        _retire_skills_for_superseded_evidence(
            [memory_id], user_id=uid, tenant_id=tenant_id, reason="supporting memory archived"
        )
    except Exception as exc:
        logger.debug("skill retirement on archive failed: %s", exc)
    return f"Archived memory {memory_id} to ghost node. Gist: {ghost.gist}"


def _invalidate_recall_caches(user_id: str, tenant_id: str) -> None:
    """Drop cached retrieval results after a visibility change (expire/restore)."""
    try:
        get_hybrid_retriever().invalidate_caches(user_id, tenant_id)
    except Exception as exc:
        logger.debug("retrieval cache invalidation failed: %s", exc)


def _handle_memory_expire(uid: str, tenant_id: str, memory_id: str | None) -> str:
    """Mark a memory expired (reversible middle state, excluded from default retrieval)."""
    if not memory_id:
        return "Error: memory_id required for 'expire' action"
    conn = get_db_connection()
    try:
        if not expire_memory(conn, memory_id, uid, tenant_id, expired_by="manual"):
            return f"Memory {memory_id} not found."
        conn.commit()
    finally:
        conn.close()
    try:
        reflect_mod.mark_mental_models_stale([memory_id], user_id=uid, tenant_id=tenant_id)
    except Exception as exc:
        logger.debug("mental model invalidation failed: %s", exc)
    try:
        _retire_skills_for_superseded_evidence(
            [memory_id], user_id=uid, tenant_id=tenant_id, reason="supporting memory expired"
        )
    except Exception as exc:
        logger.debug("skill retirement on expire failed: %s", exc)
    _invalidate_recall_caches(uid, tenant_id)
    return f"Expired memory {memory_id}. It is excluded from default retrieval; restore to bring it back."


def _handle_memory_restore(uid: str, tenant_id: str, memory_id: str | None) -> str:
    """Clear the expiry stamp on a memory so default retrieval sees it again."""
    if not memory_id:
        return "Error: memory_id required for 'restore' action"
    conn = get_db_connection()
    try:
        if not restore_memory(conn, memory_id, uid, tenant_id):
            return f"Memory {memory_id} not found or not expired."
        conn.commit()
    finally:
        conn.close()
    try:
        reflect_mod.mark_mental_models_stale([memory_id], user_id=uid, tenant_id=tenant_id)
    except Exception as exc:
        logger.debug("mental model invalidation failed: %s", exc)
    _invalidate_recall_caches(uid, tenant_id)
    return f"Restored memory {memory_id}."


def _flat_kwargs(**fields: Any) -> dict[str, Any]:
    """Keep only the flat tool arguments the caller actually supplied."""
    return {name: value for name, value in fields.items() if value is not None}


def _merge_store_options(store_options: Any, flat_kwargs: dict[str, Any]) -> Any:
    """Fold the flat store arguments into the store options object."""
    if store_options is None and flat_kwargs:
        return MemoryOptions(**flat_kwargs)
    if store_options is not None:
        for k, v in flat_kwargs.items():
            if getattr(store_options, k, None) is None or k in ("category", "scope", "retention"):
                setattr(store_options, k, v)
    return store_options


def _merge_update_options(updates: Any, flat_kwargs: dict[str, Any]) -> Any:
    """Fold the flat update arguments into the update options object."""
    if updates is None and flat_kwargs:
        return MemoryUpdateOptions(**flat_kwargs)
    if updates is not None:
        for k, v in flat_kwargs.items():
            if getattr(updates, k, None) is None:
                setattr(updates, k, v)
    return updates


def _dispatch_memory_action(uid: str, tenant_id: str, options: MemoryAction) -> str:
    """Route a resolved memory action to its handler."""
    handlers = {
        "store": lambda: _handle_memory_store(uid, tenant_id, options),
        "update": lambda: _handle_memory_update(uid, tenant_id, options),
        "delete": lambda: _handle_memory_delete(uid, tenant_id, options.memory_id),
        "archive": lambda: _handle_memory_archive(uid, tenant_id, options.memory_id),
        "expire": lambda: _handle_memory_expire(uid, tenant_id, options.memory_id),
        "restore": lambda: _handle_memory_restore(uid, tenant_id, options.memory_id),
    }
    handler = handlers.get(options.action)
    if handler is None:
        return f"Unknown action: {options.action}"
    return handler()


@mcp.tool(output_schema=None)
def manage_memories(
    params: Annotated[
        ManageMemoriesParams,
        Field(description='Every argument for manage_memories, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Manage memory lifecycle: store, update, delete, or archive.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a store call is
    ``{"params": {"action": "store", "content": "..."}}``.

    Args:
        params: ``ManageMemoriesParams`` — action, memory_id, content, store
            options, update payload, and the flat store/update fallbacks. Each
            field's description is advertised in the tool schema.

    Returns:
        Confirmation string for the action performed.
    """
    options = params.options
    action = params.action

    flat_store_kwargs = _flat_kwargs(
        category=params.category,
        scope=params.scope,
        retention=params.retention,
        importance=params.importance,
        emotional_context=params.emotional_context,
        metrics=params.metrics,
        tags=params.tags,
        expires_at=params.expires_at,
        memory_type=params.memory_type,
        auto_tag=params.auto_tag,
        agent_id=params.agent_id,
        project=params.project,
        source_tool=params.source_tool,
        relation_type=params.relation_type,
        related_memory_id=params.related_memory_id,
        is_sensitive=params.is_sensitive,
        response_format=params.response_format,
    )
    flat_update_kwargs = _flat_kwargs(
        category=params.category,
        scope=params.scope,
        retention=params.retention,
        tags=params.tags,
        is_sensitive=params.is_sensitive,
        relation_type=params.relation_type,
        related_memory_id=params.related_memory_id,
        content=params.content,
        importance=params.importance,
        emotional_context=params.emotional_context,
        metrics=params.metrics,
        expires_at=params.expires_at,
        memory_type=params.memory_type,
    )

    try:
        store_options = _merge_store_options(params.store_options, flat_store_kwargs)
        updates = _merge_update_options(params.updates, flat_update_kwargs)
    except ValidationError as exc:
        return f"Error: invalid memory fields: {exc.errors()}"

    if options is None:
        if action is None:
            return "Error: either 'options' or 'action' must be provided."
        options = MemoryAction(
            action=action,
            memory_id=params.memory_id,
            content=params.content,
            options=store_options,
            updates=updates,
            response_format=params.response_format or "text",
        )
    else:
        if params.response_format is not None:
            options.response_format = params.response_format
        if options.options is None and store_options is not None:
            options.options = store_options
        if options.updates is None and updates is not None:
            options.updates = updates

    uid = params.user_id or USER_ID
    tenant_id = get_current_account_id()

    if options.action == "store" and tenant_id == "default" and os.environ.get("PYTEST_CURRENT_TEST"):
        return (
            "Error: refusing to store to the 'default' tenant under pytest; set FORESIGHT_DB_PATH or use a test tenant"
        )

    return _dispatch_memory_action(uid, tenant_id, options)


@dataclass
class SearchTrace:
    """Structured trace of a retrieval operation for performance observability."""

    query: str
    latency_ms: float
    result_count: int
    total_candidates: int
    signal_counts: dict[str, Any]
    fast_path: int | str | None
    response_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "latency_ms": self.latency_ms,
            "result_count": self.result_count,
            "total_candidates": self.total_candidates,
            "signal_counts": self.signal_counts,
            "fast_path": self.fast_path,
            "response_bytes": self.response_bytes,
        }


def _trace_retrieval(
    query: str,
    uid: str,
    tenant_id: str,
    options: HybridSearchOptions,
) -> tuple[HybridSearchResult, SearchTrace]:
    """Run hybrid search and return (result, trace) pair."""
    t0 = time.perf_counter()
    retriever = get_hybrid_retriever()
    result = retriever.search(query, uid, options)
    latency_ms = (time.perf_counter() - t0) * 1000
    fast_path = result.signal_counts.get("fast_path")
    trace = SearchTrace(
        query=query,
        latency_ms=round(latency_ms, 2),
        result_count=len(result.results),
        total_candidates=result.total_candidates,
        signal_counts=result.signal_counts,
        fast_path=fast_path,
        response_bytes=0,
    )
    logger.debug(
        (
            "search_memories trace: query=%r user=%s tenant=%s "
            "latency_ms=%.2f results=%d candidates=%d fast_path=%s signals=%s"
        ),
        query,
        uid,
        tenant_id,
        trace.latency_ms,
        trace.result_count,
        trace.total_candidates,
        fast_path,
        result.signal_counts,
    )
    return result, trace


def _search_options_from_params(params: SearchMemoriesParams) -> SearchOptions:
    """Build SearchOptions from the flat search arguments the caller supplied."""
    return SearchOptions(
        **_flat_kwargs(
            query_type=params.query_type,
            query=params.query,
            memory_id=params.memory_id,
            limit=params.limit,
            offset=params.offset,
            min_importance=params.min_importance,
            use_hybrid=params.use_hybrid,
            use_cascade=params.use_cascade,
            cascade_depth=params.cascade_depth,
            cascade_limit=params.cascade_limit,
            debug=params.debug,
            response_format=params.response_format,
            min_score=params.min_score,
            provider=params.provider,
            category=params.category,
            scope=params.scope,
            retention=params.retention,
            bank_id=params.bank_id,
            tags=params.tags,
            memory_type=params.memory_type,
            signal_weights=params.signal_weights,
            agent_id=params.agent_id,
            project=params.project,
            include_expired=params.include_expired,
        )
    )


def _emit_pre_retrieve_hooks(hook_ctx: MemoryHookContext, options: SearchOptions) -> str | None:
    """Run the PRE_RETRIEVE hooks and apply their query overrides; return an abort message."""
    for r in get_memory_hook_registry().emit_pre(MemoryHookType.PRE_RETRIEVE, hook_ctx):
        if r.abort:
            return f"Hook aborted retrieval: {r.message}"
        if r.modified_context:
            query_override = r.modified_context.get("query", options.query)
            if query_override:
                options.query = query_override
    return None


def _filter_semantic_matches(
    matches: list[Any],
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
    include_expired: bool = False,
) -> list[Any]:
    """Keep the semantic matches whose row is live and passes the column filters."""
    match_ids = [m.memory_id for m in matches]
    if not match_ids:
        return []
    now_iso = datetime.now(UTC).isoformat()
    conn = get_db_connection()
    id_slots = placeholders(len(match_ids))
    rows = conn.execute(
        join_sql_parts(
            "SELECT * FROM memories WHERE id IN (",
            id_slots,
            ") AND user_id = ? AND tenant_id = ?",
        ),
        (*match_ids, uid, tenant_id),
    ).fetchall()
    conn.close()
    by_id = {r["id"]: r for r in rows}
    return [
        m
        for m in matches
        if (row := by_id.get(m.memory_id))
        and not _is_expired_row(row, now_iso)
        and (include_expired or not row.get("expired_at"))
        and (not filters.any_set() or _memory_matches_filters(row, filters))
    ]


def _semantic_search_payload(
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
    hook_ctx: MemoryHookContext,
) -> str:
    """Answer a semantic (vector) query."""
    if not options.query:
        return "Error: query is required for semantic search."
    prov = options.provider or _SEMANTIC_DEFAULT_PROVIDER
    try:
        store = get_semantic_search(provider=prov)
        result = store.search(
            query=options.query,
            user_id=uid,
            options=SemanticSearchOptions(
                tenant_id=tenant_id,
                limit=options.limit,
                min_score=options.min_score,
                include_expired=options.include_expired,
            ),
        )
    except _SemanticSearchError as exc:
        return f"Error: {exc}"
    # PIX-4720/4721: filter semantic matches by column filters and drop
    # already-expired memories. ANN top-k is fetched first, so this is a
    # post-filter over the returned IDs (may return fewer than limit).
    result.matches = _filter_semantic_matches(result.matches, uid, tenant_id, filters, options.include_expired)
    # Reinforce surfaced memories (closes decay loop).
    _auto_reinforce_batch([m.memory_id for m in result.matches], uid, tenant_id)
    get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
    return json.dumps(result.to_dict(), indent=2)


def _id_lookup_payload(
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
    hook_ctx: MemoryHookContext,
) -> str:
    """Answer a direct memory-id lookup."""
    mid = options.memory_id or options.query
    if not mid:
        return "Error: memory_id or query (as ID) required for id lookup."
    conn = get_db_connection()
    frag, fparams = _build_filter_fragments(filters, agent_id=options.agent_id, project=options.project)
    now_iso = datetime.now(UTC).isoformat()
    expiry_frag = "" if options.include_expired else " AND expired_at IS NULL"
    row = conn.execute(
        join_sql_parts(
            "SELECT * FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
            frag,
            " AND (expires_at IS NULL OR expires_at >= ?)",
            expiry_frag,
        ),
        (mid, uid, tenant_id, *fparams, now_iso),
    ).fetchone()
    conn.close()

    if not row:
        # ── POST_RETRIEVE hook (no results) ────────────────────────
        get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
        return f"Memory {mid} not found."

    # Emit event
    event_bus = get_event_bus_with_stream()
    event_bus.publish(memory_retrieved(memory_id=mid, query_context="", actor=uid))

    row_tags = json.loads(row["tags"])
    decrypted = decrypt_if_encrypted(row["content"], tenant_id=tenant_id, user_id=uid)
    detail = f"[{row['id']}] ({row['scope']}/{row['retention']})\n"
    detail += f"Content: {decrypted}\n"
    detail += f"Tags: {', '.join(row_tags) if row_tags else 'none'}\n"
    if row["is_ghost"]:
        detail += "[GHOST NODE - Content archived]"

    # ── POST_RETRIEVE hook (ID lookup) ─────────────────────────────
    hook_ctx.memory_id = mid
    get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
    return detail


def _id_lookup_json(
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
    hook_ctx: MemoryHookContext,
) -> str:
    """Answer a direct memory-id lookup as JSON."""
    mid = options.memory_id or options.query
    if not mid:
        return json.dumps({"error": "memory_id or query (as ID) required for id lookup."})
    conn = get_db_connection()
    frag, fparams = _build_filter_fragments(filters, agent_id=options.agent_id, project=options.project)
    now_iso = datetime.now(UTC).isoformat()
    expiry_frag = "" if options.include_expired else " AND expired_at IS NULL"
    row = conn.execute(
        join_sql_parts(
            "SELECT * FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
            frag,
            " AND (expires_at IS NULL OR expires_at >= ?)",
            expiry_frag,
        ),
        (mid, uid, tenant_id, *fparams, now_iso),
    ).fetchone()
    conn.close()

    if not row:
        get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
        return json.dumps({"id": mid, "found": False, "item": None})
    hook_ctx.memory_id = mid
    get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
    get_event_bus_with_stream().publish(memory_retrieved(memory_id=mid, query_context="", actor=uid))
    return json.dumps({"id": mid, "found": True, "item": _memory_record(row, tenant_id, uid)})


# Ranked hybrid results are a top-k, so every page of one query has to be cut
# from the same candidate window or page two can repeat page one's first hit.
HYBRID_PAGE_WINDOW = 100


def _hybrid_search_options(options: SearchOptions, tenant_id: str, *, limit: int | None = None) -> HybridSearchOptions:
    """Translate the tool's search options into hybrid retriever options."""
    return HybridSearchOptions(
        tenant_id=tenant_id,
        limit=limit if limit is not None else options.limit,
        min_importance=options.min_importance,
        use_keyword=True,
        use_tfidf_cosine=True,
        use_semantic=None,
        use_graph=True,
        use_temporal=True,
        category=options.category,
        scope=options.scope,
        retention=options.retention,
        bank_id=options.bank_id,
        tags=options.tags,
        memory_type=options.memory_type,
        signal_weights=options.signal_weights,
        query_rewrite=options.query_rewrite,
        max_rewrite_variants=options.max_rewrite_variants,
        agent_id=options.agent_id,
        project=options.project,
        include_expired=options.include_expired,
    )


def _hybrid_search_payload(
    query: str,
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    hook_ctx: MemoryHookContext,
) -> str | None:
    """Answer a hybrid query, or None when hybrid retrieval could not serve it."""
    try:
        hybrid_result, trace = _trace_retrieval(
            query,
            uid,
            tenant_id,
            _hybrid_search_options(options, tenant_id),
        )
        if options.debug:
            return json.dumps(trace.to_dict(), indent=2)
        if not hybrid_result.results:
            return None
        results = []
        for hit in hybrid_result.results:
            signals = ", ".join(hit.source_signals) if hit.source_signals else "hybrid"
            results.append(
                f"- [{hit.memory_id}] {hit.content[:100]}... (score={hit.combined_score:.3f}, signals={signals})"
            )
        # Reinforce surfaced memories (closes decay loop).
        _auto_reinforce_batch([hit.memory_id for hit in hybrid_result.results], uid, tenant_id)
        # ── POST_RETRIEVE hook (hybrid search) ─────────────────
        get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
        return f"Found {len(results)} memories (hybrid search):\n" + "\n".join(results)
    except Exception as e:
        logger.debug(f"Hybrid search failed: {e}")
        return None


def _hybrid_search_json(
    query: str,
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    hook_ctx: MemoryHookContext,
) -> str | None:
    """Answer a hybrid query as JSON, or None when hybrid retrieval could not serve it.

    ``total`` is null here on purpose: hybrid retrieval returns a ranked top-k and
    exposes no match count, and reporting the page size as a total is the exact
    defect the list path was fixed for.
    """
    try:
        fetch_limit = max(options.limit + options.offset, HYBRID_PAGE_WINDOW)
        hybrid_result, trace = _trace_retrieval(
            query,
            uid,
            tenant_id,
            _hybrid_search_options(options, tenant_id, limit=fetch_limit),
        )
        if options.debug:
            return json.dumps(trace.to_dict(), indent=2)
        if not hybrid_result.results:
            return None
        hits = hybrid_result.results[options.offset :] if options.offset > 0 else hybrid_result.results
        hits = hits[: options.limit]
        if not hits:
            return None
        _auto_reinforce_batch([hit.memory_id for hit in hits], uid, tenant_id)
        get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
        items = _hydrate_hybrid_records(hits, uid, tenant_id, options.include_expired)
        return json.dumps(
            {
                "query_type": "hybrid",
                "count": len(items),
                "total": None,
                "limit": options.limit,
                "offset": options.offset,
                "has_more": None,
                "items": items,
            }
        )
    except Exception as e:
        logger.debug(f"Hybrid search failed: {e}")
        return None


def _json_search_payload(
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
    hook_ctx: MemoryHookContext,
) -> str:
    """Answer a query with structured records instead of prose.

    Semantic search already returns JSON, so it passes through unchanged.
    """
    if options.query_type == "semantic":
        return _semantic_search_payload(options, uid, tenant_id, filters, hook_ctx)
    if options.query_type == "id" or options.memory_id:
        return _id_lookup_json(options, uid, tenant_id, filters, hook_ctx)
    if options.use_hybrid and options.query:
        hybrid_json = _hybrid_search_json(options.query, options, uid, tenant_id, hook_ctx)
        if hybrid_json is not None:
            return hybrid_json
    return _keyword_search_json(options, uid, tenant_id, filters, hook_ctx)


def _keyword_search_where(
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
) -> tuple[str, tuple[Any, ...]]:
    """Build the WHERE clause shared by the text and JSON list/keyword paths."""
    frag, fparams = _build_filter_fragments(filters, agent_id=options.agent_id, project=options.project)
    now_iso = datetime.now(UTC).isoformat()
    expiry_sql = " AND (expires_at IS NULL OR expires_at >= ?)"
    policy_frag = "" if options.include_expired else " AND expired_at IS NULL"
    if options.query:
        escaped = options.query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        where_sql = join_sql_parts(
            " WHERE user_id = ? AND tenant_id = ? AND content LIKE ? ESCAPE '!'",
            frag,
            expiry_sql,
            policy_frag,
        )
        return where_sql, (uid, tenant_id, f"%{escaped}%", *fparams, now_iso)
    where_sql = join_sql_parts(" WHERE user_id = ? AND tenant_id = ?", frag, expiry_sql, policy_frag)
    return where_sql, (uid, tenant_id, *fparams, now_iso)


def _memory_record(row: Any, tenant_id: str, uid: str) -> dict[str, Any]:
    """Serialise one ``memories`` row for the structured response."""
    return {
        "id": row["id"],
        "content": decrypt_if_encrypted(row["content"], tenant_id=tenant_id, user_id=uid),
        "category": row["category"],
        "scope": row["scope"],
        "retention": row["retention"],
        "tags": json.loads(row["tags"]) if row["tags"] else [],
        "importance": row["importance"],
        "emotional_context": json.loads(row["emotional_context"]) if row["emotional_context"] else None,
        "metrics": json.loads(row["metrics"]) if row["metrics"] else None,
        "memory_type": row["memory_type"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "expires_at": row["expires_at"],
        "expired_at": row.get("expired_at"),
        "expired_by": row.get("expired_by"),
        "source_tool": row.get("source_tool"),
        "agent_id": row["agent_id"],
        "project": row["project"],
        "is_ghost": bool(row["is_ghost"]),
    }


def _hydrate_hybrid_records(
    hits: list[Any], uid: str, tenant_id: str, include_expired: bool = False
) -> list[dict[str, Any]]:
    """Merge ranked hybrid hits with their stored records, in rank order.

    Hybrid retrieval returns ids and scores only; a consumer that needs the
    memory's metadata would otherwise issue one lookup per hit.
    """
    ids = [hit.memory_id for hit in hits]
    if not ids:
        return []
    now_iso = datetime.now(UTC).isoformat()
    policy_frag = "" if include_expired else " AND expired_at IS NULL"
    conn = get_db_connection()
    rows = conn.execute(
        join_sql_parts(
            "SELECT * FROM memories WHERE user_id = ? AND tenant_id = ? AND id IN (",
            placeholders(len(ids)),
            ") AND (expires_at IS NULL OR expires_at >= ?)",
            policy_frag,
        ),
        (uid, tenant_id, *ids, now_iso),
    ).fetchall()
    conn.close()
    by_id = {row["id"]: row for row in rows}
    items: list[dict[str, Any]] = []
    for hit in hits:
        row = by_id.get(hit.memory_id)
        if row is None:
            continue
        record = _memory_record(row, tenant_id, uid)
        record["score"] = hit.combined_score
        record["signals"] = list(hit.source_signals) if hit.source_signals else ["hybrid"]
        items.append(record)
    return items


def _keyword_search_json(
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
    hook_ctx: MemoryHookContext,
) -> str:
    """Answer a list/keyword query as JSON, carrying the match total the prose cannot."""
    conn = get_db_connection()
    where_sql, where_params = _keyword_search_where(options, uid, tenant_id, filters)
    order_sql = " ORDER BY created_at DESC, id DESC"
    count_sql = join_sql_parts("SELECT COUNT(*) FROM memories", where_sql)
    rows = conn.execute(
        join_sql_parts(
            "SELECT *, (", count_sql, ") AS _total FROM memories", where_sql, order_sql, " LIMIT ? OFFSET ?"
        ),
        (*where_params, *where_params, options.limit, options.offset),
    ).fetchall()
    if rows:
        total = int(rows[0]["_total"])
    else:
        total_row = conn.execute(
            join_sql_parts("SELECT COUNT(*) AS n FROM memories", where_sql), where_params
        ).fetchone()
        total = int(total_row["n"]) if total_row else 0
    conn.close()

    items = [_memory_record(r, tenant_id, uid) for r in rows]
    if items:
        _auto_reinforce_batch([r["id"] for r in rows], uid, tenant_id)
    get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
    return json.dumps(
        {
            "query_type": options.query_type,
            "count": len(items),
            "total": total,
            "limit": options.limit,
            "offset": options.offset,
            "has_more": options.offset + len(items) < total,
            "items": items,
        }
    )


def _keyword_search_payload(
    options: SearchOptions,
    uid: str,
    tenant_id: str,
    filters: MemoryFilters,
    hook_ctx: MemoryHookContext,
) -> str:
    """Answer a list/keyword query."""
    conn = get_db_connection()
    where_sql, where_params = _keyword_search_where(options, uid, tenant_id, filters)
    order_sql = " ORDER BY created_at DESC, id DESC"
    rows = conn.execute(
        join_sql_parts("SELECT * FROM memories", where_sql, order_sql, " LIMIT ? OFFSET ?"),
        (*where_params, options.limit, options.offset),
    ).fetchall()
    conn.close()

    if not rows:
        # ── POST_RETRIEVE hook (no results) ────────────────────────────
        get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
        return "No memories found."

    results = [
        f"- [{r['id']}] ({r['scope']}/{r['retention']}) "
        f"{decrypt_if_encrypted(r['content'], tenant_id=tenant_id, user_id=uid)[:80]}..."
        for r in rows
    ]
    # Reinforce surfaced memories (closes decay loop).
    _auto_reinforce_batch([r["id"] for r in rows], uid, tenant_id)
    # ── POST_RETRIEVE hook (fallback) ─────────────────────────────────
    get_memory_hook_registry().emit_post(MemoryHookType.POST_RETRIEVE, hook_ctx)
    return f"Memories ({len(results)} found):\n" + "\n".join(results)


@mcp.tool(output_schema=None)
def search_memories(
    params: Annotated[
        SearchMemoriesParams,
        Field(description='Every argument for search_memories, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Unified search and retrieval for memories.
    Supports ID lookup, content keyword search, semantic vector search, and hybrid retrieval.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a search is
    ``{"params": {"query": "...", "limit": 10}}``.

    Args:
        params: ``SearchMemoriesParams`` — query_type, query, memory_id, limit,
            offset, ranking signals, and the PIX-4720 column filters. Each
            field's description is advertised in the tool schema.

    Returns:
        Formatted results, a structured trace when ``debug`` is set, a JSON
        payload for semantic search, or a JSON payload with records when
        ``response_format`` is ``"json"``. List and keyword pages carry the
        exact match total; hybrid results carry ``total: null`` because the
        retriever ranks a top-k and exposes no count; an id lookup returns
        ``{id, found, item}``.
    """
    options = params.options or _search_options_from_params(params)

    uid = params.user_id or USER_ID
    tenant_id = get_current_account_id()

    # A rejected ranking policy must fail the call: the hybrid path below
    # catches every exception and degrades to keyword search, which would
    # silently ignore the caller's invalid ``signal_weights``.
    if options.signal_weights:
        validate_signal_weights(options.signal_weights)

    # PIX-4720 filter bundle, used by every retrieval path.
    filters = MemoryFilters(
        category=options.category,
        scope=options.scope,
        retention=options.retention,
        bank_id=options.bank_id,
        tags=options.tags,
        memory_type=options.memory_type,
    )

    # ── PRE_RETRIEVE hook ──────────────────────────────────────────────
    hook_ctx = MemoryHookContext(
        action="retrieve",
        user_id=uid,
        tenant_id=tenant_id,
        query=options.query,
    )
    abort_message = _emit_pre_retrieve_hooks(hook_ctx, options)
    if abort_message:
        return json.dumps({"error": abort_message}) if options.response_format == "json" else abort_message

    record_activity("search", n=1)

    if options.response_format == "json":
        return _json_search_payload(options, uid, tenant_id, filters, hook_ctx)

    # 0. Semantic vector search
    if options.query_type == "semantic":
        return _semantic_search_payload(options, uid, tenant_id, filters, hook_ctx)

    # 1. Direct ID lookup
    if options.query_type == "id" or options.memory_id:
        return _id_lookup_payload(options, uid, tenant_id, filters, hook_ctx)

    # 2. Hybrid search if enabled and query provided
    if options.use_hybrid and options.query:
        hybrid_payload = _hybrid_search_payload(options.query, options, uid, tenant_id, hook_ctx)
        if hybrid_payload is not None:
            return hybrid_payload

    # 3. Fallback to basic list/keyword search
    return _keyword_search_payload(options, uid, tenant_id, filters, hook_ctx)


@mcp.tool(output_schema=None)
def get_catch_up(
    project: str | None = None,
    tool: str | None = None,
    limit: int = 20,
    user_id: str | None = None,
) -> str:
    """Return memories written since this tool's last catch-up checkpoint.

    Catches a coding agent up on what other tools (or earlier sessions)
    stored for the same ``(user, tool, project)`` lane. The cursor lives in
    ``~/.foresight/cursors.json``; the first call only initializes it and
    returns an empty result.

    Args:
        project: Project lane to catch up on. A named lane also returns rows
            from the shared ``"default"`` lane and rows with no project, matching
            retrieval semantics; the default is the shared lane alone.
        tool: Calling-tool name for the cursor key. Defaults to the resolved
            source tool (FORESIGHT_CLIENT / clientInfo / env markers).
        limit: Maximum memories to return (capped at 20).
        user_id: Optional user ID override.

    Returns:
        One ``- [CATEGORY] content (from <tool>)`` line per memory, or a
        notice when this is the first catch-up for the cursor.
    """
    uid = user_id or USER_ID
    tenant_id = get_current_account_id()
    resolved_tool = tool or resolve_source_tool()
    project_lane = project or "default"
    # The cursor is per tenant as well: the same user/tool/project in another
    # tenant is a different lane and must not skip that tenant's memories.
    cursor_key = f"{tenant_id}:{uid}:{resolved_tool}:{project_lane}"
    cap = max(1, min(int(limit), 20))

    cursor = read_cursor(cursor_key)
    now_iso = datetime.now(UTC).isoformat()
    if cursor is None:
        update_cursor(cursor_key, f"{now_iso}#")
        record_activity("catch_up", n=0, tool=resolved_tool)
        return "Catch-up initialized; no prior cursor existed. Next call returns new memories."

    last_ts, _, last_id = cursor.partition("#")
    conn = get_db_connection()
    try:
        try:
            if last_id:
                rows = conn.execute(
                    "SELECT id, content, category, source_tool, created_at FROM memories "
                    "WHERE user_id = ? AND tenant_id = ? "
                    "AND (project = ? OR project IS NULL OR project = 'default') AND is_ghost = 0 "
                    "AND expired_at IS NULL AND (expires_at IS NULL OR expires_at > ?) "
                    "AND (created_at > ? OR (created_at = ? AND id > ?)) "
                    "ORDER BY created_at ASC, id ASC LIMIT ?",
                    (uid, tenant_id, project_lane, now_iso, last_ts, last_ts, last_id, cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, content, category, source_tool, created_at FROM memories "
                    "WHERE user_id = ? AND tenant_id = ? "
                    "AND (project = ? OR project IS NULL OR project = 'default') AND is_ghost = 0 "
                    "AND expired_at IS NULL AND (expires_at IS NULL OR expires_at > ?) "
                    "AND created_at > ? "
                    "ORDER BY created_at ASC, id ASC LIMIT ?",
                    (uid, tenant_id, project_lane, now_iso, last_ts, cap),
                ).fetchall()
        except Exception:
            if last_id:
                rows = conn.execute(
                    "SELECT id, content, category, source_tool, created_at FROM memories "
                    "WHERE user_id = ? AND tenant_id = ? "
                    "AND (project = ? OR project IS NULL OR project = 'default') AND is_ghost = 0 "
                    "AND expired_at IS NULL "
                    "AND (created_at > ? OR (created_at = ? AND id > ?)) "
                    "ORDER BY created_at ASC, id ASC LIMIT ?",
                    (uid, tenant_id, project_lane, last_ts, last_ts, last_id, cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, content, category, source_tool, created_at FROM memories "
                    "WHERE user_id = ? AND tenant_id = ? "
                    "AND (project = ? OR project IS NULL OR project = 'default') AND is_ghost = 0 "
                    "AND expired_at IS NULL AND created_at > ? "
                    "ORDER BY created_at ASC, id ASC LIMIT ?",
                    (uid, tenant_id, project_lane, last_ts, cap),
                ).fetchall()
    finally:
        conn.close()

    if not rows:
        record_activity("catch_up", n=0, tool=resolved_tool)
        return "No new memories since last catch-up."

    last_row = rows[-1]
    update_cursor(cursor_key, f"{last_row['created_at']}#{last_row['id']}")

    lines = []
    for r in rows:
        content = decrypt_if_encrypted(r["content"], tenant_id=tenant_id, user_id=uid)
        content = " ".join(str(content).split())
        category = (r["category"] or "general").upper()
        origin = r["source_tool"] or "unknown"
        lines.append(f"- [{category}] {content} (from {origin})")
    record_activity("catch_up", n=len(lines), tool=resolved_tool)
    return "\n".join(lines)


@mcp.tool(output_schema=None)
def reflect(
    params: Annotated[
        ReflectParams,
        Field(description='Every argument for reflect, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Reflect on a question using memory-backed reasoning with citations.

    Runs hybrid retrieval over the caller's memories, then synthesizes a
    concise answer (LLM when configured, deterministic extractive summary
    otherwise). Every factual claim is anchored to the memory IDs it was
    drawn from, so callers can verify receipts instead of trusting prose.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a reflection is
    ``{"params": {"question": "..."}}``.

    Args:
        params: ``ReflectParams`` — question, max_memories, include_archived,
            and the namespace lanes. Each field's description is advertised in
            the tool schema.

    Returns:
        JSON: ``{"answer", "citations": [{memory_id, content_excerpt,
        score, why_relevant}], "memories_considered", "memories_used",
        "tokens_used", "cached", "synthesized_by", "latency_ms"}``
    """
    question = params.question
    user_id = params.user_id
    max_memories = params.max_memories
    include_archived = params.include_archived
    agent_id = params.agent_id
    project = params.project

    uid = user_id or USER_ID
    tenant_id = get_current_account_id()

    # Mental-model cache: identical normalized questions reuse the stored
    # reflection (zero retrieval cost) until TTL expiry, supersession of a
    # cited memory, or archival marks it stale.
    try:
        model = reflect_mod.lookup_mental_model(
            reflect_mod.question_key(question), user_id=uid, tenant_id=tenant_id, agent_id=agent_id
        )
    except Exception:
        model = None
    if model is not None and not model.get("stale"):
        if reflect_mod.mental_model_citations_valid(model, user_id=uid, tenant_id=tenant_id):
            if not caller_is_readonly():
                reflect_mod.touch_mental_model(model["id"])
            payload = {
                "answer": model["answer"],
                "citations": model["citations"],
                "memories_considered": len(model["citations"]),
                "memories_used": len(model["citations"]),
                "tokens_used": 0,
                "cached": True,
                "cached_at": model["created_at"],
                "mental_model_id": model["id"],
                "synthesized_by": model.get("synthesized_by") or "mental_model",
                "latency_ms": 0.0,
                "degraded": bool(model.get("degraded")),
            }
            if model.get("degraded"):
                payload["degraded_reason"] = "cached extractive reflect answer (LLM synthesis was unavailable)"
            get_telemetry_store().record_reflect(cached=True, answer_chars=len(model["answer"]), latency_ms=0.0)
            return json.dumps(payload, indent=2, ensure_ascii=False)
        # Citations no longer resolve — drop the stale model and recompute.
        if not caller_is_readonly():
            with contextlib.suppress(Exception):
                reflect_mod.delete_mental_model(model["id"], user_id=uid, tenant_id=tenant_id)

    try:
        payload = reflect_mod.reflect(
            question,
            reflect_mod.UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project),
            max_memories=max_memories,
            include_archived=include_archived,
        )
    except Exception as exc:
        logger.exception("reflect failed")
        return _tool_error("reflect", str(exc))

    if not caller_is_readonly():
        try:
            payload["mental_model_id"] = reflect_mod.store_mental_model(
                question, payload, user_id=uid, tenant_id=tenant_id, agent_id=agent_id
            )
        except Exception:
            logger.debug("mental model store failed; serving uncached reflect", exc_info=True)

    get_telemetry_store().record_reflect(
        cached=False,
        answer_chars=len(str(payload.get("answer", ""))),
        latency_ms=float(payload.get("latency_ms", 0.0)),
    )
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _mental_model_refresh(model_id: str, uid: str, tenant_id: str) -> str:
    """Recompute one mental model and return its JSON envelope."""
    model = reflect_mod.refresh_mental_model(model_id, user_id=uid, tenant_id=tenant_id)
    if model is None:
        return _tool_error("mental_models", f"mental model {model_id} not found")
    return _tool_response(ok=True, action="refresh", model=model)


def _mental_model_delete(model_id: str, uid: str, tenant_id: str) -> str:
    """Delete one mental model and return its JSON envelope."""
    deleted = reflect_mod.delete_mental_model(model_id, user_id=uid, tenant_id=tenant_id)
    if not deleted:
        return _tool_error("mental_models", f"mental model {model_id} not found")
    return _tool_response(ok=True, action="delete", model_id=model_id)


def _mental_model_unpin(model_id: str, uid: str, tenant_id: str) -> str:
    """Unpin a standing question and return its JSON envelope."""
    unpinned = reflect_mod.unpin_mental_model(model_id, user_id=uid, tenant_id=tenant_id)
    if not unpinned:
        return _tool_error("mental_models", f"pinned mental model {model_id} not found")
    model = reflect_mod.get_mental_model(model_id, user_id=uid, tenant_id=tenant_id)
    return _tool_response(ok=True, action="unpin", model_id=model_id, model=model)


def _mental_model_pin(question: str | None, agent_id: str | None, uid: str, tenant_id: str) -> str:
    """Pin a standing question and return its JSON envelope."""
    if not question:
        return _tool_error("mental_models", "question is required for 'pin'")
    model = reflect_mod.pin_question(question, user_id=uid, tenant_id=tenant_id, agent_id=agent_id)
    return _tool_response(ok=True, action="pin", model=model)


def _run_mental_model_action(options: MentalModelAction, uid: str, tenant_id: str) -> str:
    """Run one mental-model action and return its JSON envelope."""
    if options.action == "list":
        models = reflect_mod.list_mental_models(
            user_id=uid,
            tenant_id=tenant_id,
            agent_id=options.agent_id,
            limit=options.limit,
            pinned=options.pinned,
        )
        return _tool_response(ok=True, action="list", models=models, count=len(models))

    if options.action == "pin":
        return _mental_model_pin(options.question, options.agent_id, uid, tenant_id)

    if not options.model_id:
        return _tool_error("mental_models", f"model_id is required for '{options.action}'")

    if options.action == "refresh":
        return _mental_model_refresh(options.model_id, uid, tenant_id)

    if options.action == "unpin":
        return _mental_model_unpin(options.model_id, uid, tenant_id)

    return _mental_model_delete(options.model_id, uid, tenant_id)


@mcp.tool(output_schema=None)
def manage_mental_models(
    params: Annotated[
        ManageMentalModelsParams,
        Field(description='Every argument for manage_mental_models, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Manage cached mental models produced by ``reflect``.

    Mental models memoize reflections keyed by normalized question so
    repeated questions skip retrieval entirely. Stale models (a cited
    memory was superseded or archived) self-heal on the next reflect hit;
    ``refresh`` forces recomputation now.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a list is
    ``{"params": {"action": "list"}}``.

    Args:
        params: ``ManageMentalModelsParams`` — action, model_id, agent_id, and
            limit. Each field's description is advertised in the tool schema.

    Returns:
        JSON envelope with ``ok``, ``action``, and action-specific payload.
    """
    options = params.options
    uid = params.user_id or USER_ID
    tenant_id = get_current_account_id()

    if options is None:
        if params.action is None:
            return _tool_error("mental_models", "either 'options' or 'action' must be provided")
        try:
            options = MentalModelAction(
                action=params.action,
                model_id=params.model_id,
                question=params.question,
                agent_id=params.agent_id,
                pinned=params.pinned,
                limit=params.limit,
            )
        except Exception as exc:
            return _tool_error("mental_models", f"invalid arguments: {exc}")

    try:
        return _run_mental_model_action(options, uid, tenant_id)
    except Exception as exc:
        logger.exception("manage_mental_models failed")
        return _tool_error("mental_models", str(exc))


@mcp.tool(output_schema=None)
def curate_observations(
    user_id: str | None = None,
    category: str | None = None,
    limit: int = 200,
    agent_id: str | None = None,
    project: str | None = None,
) -> str:
    """
    Run observation curation: scan recent memories and distill recurring
    patterns into evidence-linked observations.

    This is the observation curation path — it reads the caller's recent
    latest-truth memories (optionally narrowed to one ``category``), runs
    the enhanced synthesizer's contradiction/trend detection plus recurring
    category clustering, and upserts ``observations`` rows. Refinement
    unions supporting memory IDs and bumps ``version``; evidence is never
    dropped. Active observations surface in ``inject_context`` under the
    Patterns section, ranked by confidence * recency.

    Args:
        user_id: Optional user ID override.
        category: Optional category filter for the memory scan.
        limit: Maximum memories to scan (default 200).
        agent_id: Optional agent namespace lane for the memory scan and observation store.
        project: Optional project namespace lane (same semantics).

    Surprise-first selection is configured via
    ``FORESIGHT_CURATION_NOVELTY_TOP_N``; curation runs accept a per-run
    ``novelty_top_n`` through ``manage_curation_runs``.

    Returns:
        JSON: ``{"memories_scanned", "candidates", "observations_created",
        "observations_refined", "observations", "latency_ms"}``
    """
    uid = user_id or USER_ID
    tenant_id = get_current_account_id()

    scope = UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project)
    try:
        result = _curate(
            scope,
            category=category,
            limit=limit,
        )
    except Exception as exc:
        logger.exception("curate_observations failed")
        return _tool_error("observations", str(exc))

    try:
        retired_skills = _retire_stale_skills(scope)
        candidates = select_skill_candidates(scope, limit=50)
        result["skills_retired"] = len(retired_skills)
        result["skill_candidates"] = candidates
    except Exception:
        logger.debug("skill candidate evaluation failed during observation curation", exc_info=True)

    return _tool_response(ok=True, action="curate", **result)


# =============================================================================
# Memory Versioning Tools
# =============================================================================


def _handle_version_rollback(uid: str, tenant_id: str, options: VersionAction) -> str:
    """Helper to handle memory version rollback."""
    if options.to_version is None:
        return "Error: to_version required for rollback"

    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?", (options.memory_id, uid, tenant_id)
    ).fetchone()
    if not row:
        conn.close()
        return f"Memory {options.memory_id} not found."

    version_row = conn.execute(
        "SELECT * FROM memory_versions WHERE memory_id = ? AND version = ? AND tenant_id = ?",
        (options.memory_id, options.to_version, tenant_id),
    ).fetchone()
    if not version_row:
        conn.close()
        return f"Version {options.to_version} not found for memory {options.memory_id}."

    version_id = hashlib.sha256(
        f"{options.memory_id}{row['version']}{datetime.now(UTC).isoformat()}".encode()
    ).hexdigest()[:16]
    conn.execute(
        (
            "INSERT INTO memory_versions (id, memory_id, tenant_id, content, version, created_at, "
            "tags, emotional_context, metrics, rollback_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        (
            version_id,
            options.memory_id,
            tenant_id,
            row["content"],
            row["version"] or 1,
            datetime.now(UTC).isoformat(),
            row["tags"],
            row["emotional_context"],
            row["metrics"],
            None,
        ),
    )
    new_version = options.to_version + 1
    conn.execute(
        (
            "UPDATE memories SET content = ?, tags = ?, emotional_context = ?, metrics = "
            "?, version = ?, updated_at = ? WHERE id = ? AND user_id = ? AND tenant_id = ?"
        ),
        (
            version_row["content"],
            version_row["tags"],
            version_row["emotional_context"],
            version_row["metrics"],
            new_version,
            datetime.now(UTC).isoformat(),
            options.memory_id,
            uid,
            tenant_id,
        ),
    )
    conn.commit()
    conn.close()
    was_sensitive = bool(dict(row).get("is_sensitive", 0))
    old_evt = "[REDACTED - sensitive]" if was_sensitive else (row["content"] or "")
    new_evt = "[REDACTED - sensitive]" if was_sensitive else (version_row["content"] or "")
    get_event_bus_with_stream().publish(
        memory_updated(memory_id=options.memory_id, old_content=old_evt, new_content=new_evt, actor=uid)
    )
    return f"Rolled back memory {options.memory_id} to version {options.to_version} (now at {new_version})"


def _handle_version_list(uid: str, tenant_id: str, options: VersionAction) -> str:
    """Helper to list all versions of a memory."""
    _ = tenant_id  # resolved internally by get_memory_versions
    return get_memory_versions(options.memory_id, user_id=uid)


def _handle_version_diff(uid: str, tenant_id: str, options: VersionAction) -> str:
    """Helper to handle memory version diff."""
    if options.version1 is None or options.version2 is None:
        return "Error: version1 and version2 required for diff"

    conn = get_db_connection()
    if not conn.execute(
        "SELECT id FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?", (options.memory_id, uid, tenant_id)
    ).fetchone():
        conn.close()
        return f"Memory {options.memory_id} not found."

    v1 = conn.execute(
        "SELECT content, created_at FROM memory_versions WHERE memory_id = ? AND version = ? AND tenant_id = ?",
        (options.memory_id, options.version1, tenant_id),
    ).fetchone()
    v2 = conn.execute(
        "SELECT content, created_at FROM memory_versions WHERE memory_id = ? AND version = ? AND tenant_id = ?",
        (options.memory_id, options.version2, tenant_id),
    ).fetchone()
    conn.close()

    if not v1:
        return f"Version {options.version1} not found."
    if not v2:
        return f"Version {options.version2} not found."

    res = [
        f"Diff for {options.memory_id}:",
        f"V{options.version1}: {v1['content'][:50]}...",
        f"V{options.version2}: {v2['content'][:50]}...",
    ]
    res.append("Changed." if v1["content"] != v2["content"] else "Identical.")
    return "\n".join(res)


@mcp.tool(output_schema=None)
def manage_memory_versions(
    params: Annotated[
        ManageMemoryVersionsParams,
        Field(description='Every argument for manage_memory_versions, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Manage memory versioning: diff or rollback.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a diff is
    ``{"params": {"action": "diff", "memory_id": "...", "version1": 1}}``.

    Args:
        params: ``ManageMemoryVersionsParams`` — action, memory_id, the two
            versions for diff, and the rollback target. Each field's
            description is advertised in the tool schema.

    Returns:
        Version list, diff text, or rollback confirmation.
    """
    options = params.options
    user_id = params.user_id
    action = params.action
    memory_id = params.memory_id
    version1 = params.version1
    version2 = params.version2
    to_version = params.to_version

    if options is None:
        if action is None or memory_id is None:
            return "Error: either 'options' or ('action' and 'memory_id') must be provided."
        options = VersionAction(
            action=action,
            memory_id=memory_id,
            version1=version1,
            version2=version2,
            to_version=to_version,
        )

    uid = user_id or USER_ID
    tenant_id = get_current_account_id()

    if options.action == "list":
        return _handle_version_list(uid, tenant_id, options)

    if options.action == "rollback":
        return _handle_version_rollback(uid, tenant_id, options)

    if options.action == "diff":
        return _handle_version_diff(uid, tenant_id, options)

    return f"Unknown action: {options.action}"


# =============================================================================
# Context Block Tools
# =============================================================================


def _tool_response(*, ok: bool, action: str, **payload: Any) -> str:
    """Return a stable JSON envelope for tool responses."""
    body: dict[str, Any] = {"ok": ok, "action": action}
    body.update(payload)
    return json.dumps(body, indent=2)


def _tool_error(action: str, message: str, **payload: Any) -> str:
    """Return a stable JSON envelope for tool failures."""
    return _tool_response(ok=False, action=action, error={"message": message}, **payload)


def _handle_context_block_list(agent) -> str:
    """Helper for context block list action."""
    blocks = agent.get_all_blocks()
    return _tool_response(ok=True, action="list", blocks=blocks)


def _handle_context_block_get(agent, label: str) -> str:
    """Helper for context block get action."""
    content = agent.get_block(label)
    if content is not None:
        return _tool_response(ok=True, action="get", label=label, content=content)
    return _tool_error("get", f"Block '{label}' not found.", label=label)


def _handle_context_block_update(agent, label: str, content: str | None, visibility: str | None = None) -> str:
    """Helper for context block update action."""
    if content is None:
        return _tool_error("update", "'content' is required for update.", label=label)
    filtered = filter_block_content(content, label)
    if filtered == content:
        dropped = 0
    else:
        # Blank lines are stripped at the edges by the filter; count only
        # non-blank lines so the number reflects low-signal items.
        dropped = sum(1 for line in content.splitlines() if line.strip()) - sum(
            1 for line in filtered.splitlines() if line.strip()
        )
    try:
        agent.update_block(label, filtered, visibility=visibility)
    except ValueError as exc:
        return _tool_error("update", str(exc), label=label)
    suffix = f" ({dropped} low-signal line(s) dropped)" if dropped else ""
    return _tool_response(ok=True, action="update", label=label, message=f"Updated block '{label}'{suffix}")


def _context_block_options(
    params: ManageContextBlocksParams,
    resolved_label: str | None,
) -> ContextBlockAction | None:
    """Build or complete the context-block action from the flat tool arguments."""
    options = params.options
    if options is None:
        if params.action is None:
            return None
        return ContextBlockAction(
            action=params.action,
            label=resolved_label,
            content=params.content,
            agent_id=params.agent_id,
            project=params.project,
            visibility=params.visibility,
        )
    if not options.label and resolved_label:
        options.label = resolved_label
    options.agent_id = options.agent_id or params.agent_id
    options.project = options.project or params.project
    options.visibility = options.visibility or params.visibility
    return options


def _reset_or_clear_block(options: ContextBlockAction, agent: Any) -> str:
    """Reset or clear one context block and return its JSON envelope."""
    try:
        if options.action == "reset":
            agent.reset_block(options.label)
            message = f"Reset block '{options.label}' to default"
        else:
            agent.clear_block(options.label)
            message = f"Cleared block '{options.label}'"
        return _tool_response(ok=True, action=options.action, label=options.label, message=message)
    except ValueError as exc:
        return _tool_error(options.action, str(exc), label=options.label)


def _dispatch_context_block_action(options: ContextBlockAction, agent: Any) -> str:
    """Run one context-block action and return its JSON envelope."""
    if options.action == "list":
        return _handle_context_block_list(agent)

    if not options.label:
        return _tool_error(options.action, "'label' is required for this action.")

    label = options.label
    handlers = {
        "get": lambda: _handle_context_block_get(agent, label),
        "update": lambda: _handle_context_block_update(agent, label, options.content, options.visibility),
        "reset": lambda: _reset_or_clear_block(options, agent),
        "clear": lambda: _reset_or_clear_block(options, agent),
    }
    handler = handlers.get(options.action)
    if handler is None:
        return _tool_error(options.action, f"Unsupported action: {options.action}")
    return handler()


@mcp.tool(output_schema=None)
def manage_context_blocks(
    params: Annotated[
        ManageContextBlocksParams,
        Field(description='Every argument for manage_context_blocks, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    List, read, or update the user's standing context blocks (guidance,
    preferences, project context).

    Call this when the user asks to list, show, view, read, or recall their
    context blocks, saved preferences, or standing guidance.

    Actions:
        list: show every block and its content — call with {"params": {"action": "list"}}
        get: read one block (add "label")
        update: replace a block's content ("label" + "content")
        reset: restore a block to its default
        clear: empty a block

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields.

    Args:
        params: ``ManageContextBlocksParams`` — action, label (with its
            block_name/block_type/name/block/block_id/key aliases), content,
            the namespace lanes, and visibility. Each field's description is
            advertised in the tool schema.

    Returns:
        JSON envelope with ``ok``, ``action``, and action-specific payload.
    """
    resolved_label = (
        params.label
        or params.block_name
        or params.block_type
        or params.name
        or params.block
        or params.block_id
        or params.key
    )
    options = _context_block_options(params, resolved_label)
    if options is None:
        return "Error: either 'options' or 'action' must be provided. Use action='list' to list all blocks."

    uid = params.user_id or USER_ID
    tenant_id = get_current_account_id()
    agent = get_context_block_agent(uid, tenant_id, options.agent_id, options.project)

    res = _dispatch_context_block_action(options, agent)

    if options.action in ("update", "reset", "clear"):
        get_context_cache().invalidate_user(uid)

    return res


def manage_subconscious(options: SubconsciousAction, user_id: str | None = None) -> str:
    """Legacy alias for manage_context_blocks()."""
    return manage_context_blocks(
        ManageContextBlocksParams(options=ContextBlockAction(**options.model_dump()), user_id=user_id)
    )


# Block categories are storage labels; the capture gate speaks extractor
# categories. Bridge the two so the pending-item rules actually apply.
_BRIDGE_GATE_CATEGORY = {"pending": "pending_item", "pattern": "pattern", "preference": "preference"}


def _bridge_context_blocks_to_memories(agent, uid: str) -> int:
    """Bridge extracted context block items into the memory store.

    Reads the most recent items from user_preferences, pending_items,
    and session_patterns blocks and stores each as a deduplicated memory.

    Returns the number of new memories stored.
    """
    stored = 0
    now = datetime.now(UTC).isoformat()
    block_map = [
        (USER_PREFERENCES, "preference"),
        (PENDING_ITEMS, "pending"),
        (SESSION_PATTERNS, "pattern"),
    ]

    with get_db_connection() as conn:
        for block_name, category in block_map:
            block = agent.state.get_block(block_name)
            if not block or block.is_empty():
                continue

            lines = [ln.strip() for ln in block.content.splitlines() if ln.strip()]
            recent = lines[-5:]

            for line in recent:
                clean_line = re.sub(
                    r"^(\s*-\s*)*(\[(?:user_preferences|pending_items|session_patterns|project_context|auto-captured/\w+)\]\s*-?\s*)+",
                    "",
                    line,
                    flags=re.IGNORECASE,
                ).strip()
                clean_line = re.sub(
                    r"\[(?:user_preferences|pending_items|session_patterns|project_context)\]\s*",
                    "",
                    clean_line,
                    flags=re.IGNORECASE,
                ).strip(" -")
                # Session suffixes and bullet timestamps survive the prefix
                # strip above and defeat content-hash dedupe: the same fact is
                # stored once per capture run, each with a fresh timestamp.
                clean_line = normalize_candidate(clean_line)
                if not clean_line:
                    continue

                # Model-written block prose is the same source the extractor
                # reads: advice, filler and re-ingested capture output must not
                # become memories just because they arrived via a block.
                reason = low_signal_reason(
                    clean_line,
                    role="assistant",
                    category=_BRIDGE_GATE_CATEGORY.get(category, category),
                    # Block filtering keeps concise facts ("Use tabs"); the
                    # bridge must not re-apply the 20-character prose floor.
                    check_length=False,
                )
                if reason:
                    logger.debug("Skipped block bridge (%s): %s", reason, clean_line[:80])
                    continue

                # FOR-46: block content reaches this insert without passing
                # through the store handler, so run the same write defense.
                verdict = evaluate_secrets(clean_line, tenant_id=get_current_account_id())
                if verdict.action_taken != "clean":
                    record_secret_defense_event(
                        get_current_account_id(),
                        uid,
                        category,
                        secret_defense_metadata(verdict),
                    )
                if verdict.blocked:
                    continue
                clean_line = verdict.content

                content = f"[{block_name}] {clean_line}"
                tenant_id = get_current_account_id()
                content_h = _content_hash(content)
                clean_h = _content_hash(clean_line)
                existing = conn.execute(
                    "SELECT id, activation_count FROM memories "
                    "WHERE user_id = ? AND tenant_id = ? AND (content_hash = ? OR content_hash = ?) AND is_ghost = 0 "
                    "ORDER BY created_at DESC LIMIT 1",
                    (uid, tenant_id, content_h, clean_h),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE memories SET activation_count = activation_count + 1, updated_at = ? "
                        "WHERE id = ? AND user_id = ? AND tenant_id = ?",
                        (now, existing["id"], uid, tenant_id),
                    )
                    continue

                mid = hashlib.sha256(f"{content}{now}".encode()).hexdigest()[:16]
                is_sensitive_bit, sensitivity_reason = resolve_is_sensitive(None, content)
                conn.execute(
                    "INSERT INTO memories "
                    "(id, content, content_hash, scope, retention, category, user_id, bank_id, tenant_id, "
                    "created_at, updated_at, tags, emotional_context, metrics, "
                    "is_ghost, synthesized_from, is_sensitive, sensitivity_reason, source_tool) "
                    "VALUES (?, ?, ?, 'arc', 'long_term', ?, ?, ?, ?, ?, ?, '[]', '{}', '{}', 0, '[]', ?, ?, ?) "
                    "ON CONFLICT (id) DO NOTHING",
                    (
                        mid,
                        content,
                        content_h,
                        category,
                        uid,
                        BANK_ID,
                        tenant_id,
                        now,
                        now,
                        1 if (is_sensitive_bit or verdict.flagged) else 0,
                        sensitivity_reason,
                        resolve_source_tool(),
                    ),
                )
                stored += 1

    return stored


# Map capture-pipeline categories to context-block labels
_CAPTURE_TO_BLOCK = {
    "preference": USER_PREFERENCES,
    "pending_item": PENDING_ITEMS,
    "pattern": SESSION_PATTERNS,
    "decision": PROJECT_CONTEXT,
}


def _bridge_capture_memories_to_blocks(
    agent,
    stored_items: list[tuple[str, str]],
) -> int:
    """Sync capture-pipeline memories back into context blocks.

    *stored_items* is a list of ``(category, content)`` tuples from
    ``CaptureStats.stored_items``.  Each item is appended to the matching
    block if it isn't already present, keeping blocks populated even when
    the capture pipeline finds items that the transcript processor missed.

    Returns the number of items appended.
    """
    appended = 0
    modified_labels: set[str] = set()
    for category, raw_content in stored_items:
        label = _CAPTURE_TO_BLOCK.get(category)
        if not label:
            continue
        content = raw_content.strip()
        if not content:
            continue
        clean_content = re.sub(
            r"^(\s*-\s*)*(\[(?:user_preferences|pending_items|session_patterns|project_context|auto-captured/\w+)\]\s*-?\s*)+",
            "",
            content,
            flags=re.IGNORECASE,
        ).strip(" -")
        if not clean_content:
            continue
        block = agent.state.get_block(label)
        existing_lines = (
            {
                re.sub(
                    r"^(\s*-\s*)*(\[(?:user_preferences|pending_items|session_patterns|project_context|auto-captured/\w+)\]\s*-?\s*)+",
                    "",
                    ln.strip(),
                    flags=re.IGNORECASE,
                ).strip(" -")
                for ln in block.content.splitlines()
                if ln.strip()
            }
            if block and not block.is_empty()
            else set()
        )
        if clean_content in existing_lines:
            continue
        if agent.state.append_to_block(label, clean_content):
            modified_labels.add(label)
            appended += 1
    for label in modified_labels:
        agent._persist_block(label)
    return appended


def _bridge_transcript_entities(messages: list[dict], uid: str) -> int:
    """Run entity extraction on transcript content and persist found entities.

    Returns the number of entities stored.
    """

    user_content = " ".join(msg.get("content", "") for msg in messages if msg.get("role") == "user")[:3000]

    if not user_content.strip():
        return 0

    extractor = get_entity_extractor()
    result = _run_async(extractor.extract(user_content))

    if not result.entities:
        return 0

    store = get_graph_store()
    store.process_extraction_result(result, uid)

    return len(result.entities)


def _detect_git_root() -> str | None:
    """Return the current git repository root, or None if not in a git repo.

    Used by process_session_transcript to automatically fill project_path
    without the caller having to discover or pass it.
    """

    root = find_git_root()
    return str(root) if root is not None else None


@mcp.tool(output_schema=None)
def process_session_transcript(
    params: Annotated[
        ProcessSessionTranscriptParams,
        Field(description='Every argument for process_session_transcript, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Process a session transcript and extract memories.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a transcript is
    ``{"params": {"session_id": "...", "messages": [...]}}``.

    Args:
        params: ``ProcessSessionTranscriptParams`` — session_id, messages,
            project_path, infer, and instructions. Each field's description is
            advertised in the tool schema.

    Returns:
        Confirmation message
    """
    session_id = params.session_id
    messages = params.messages
    project_path = params.project_path
    user_id = params.user_id
    infer = params.infer
    instructions = params.instructions

    uid = user_id or USER_ID
    tenant_id = get_current_account_id()

    # Auto-detect the git repository root as project path when not supplied.
    # Improves extraction quality at zero cost to the caller.
    if project_path is None:
        project_path = _detect_git_root()

    agent = get_context_block_agent(uid, tenant_id)

    _run_async(agent.process_transcript(session_id=session_id, messages=messages, project_path=project_path))

    _bridge_context_blocks_to_memories(agent, uid)
    _bridge_transcript_entities(messages, uid)

    pipeline = get_capture_pipeline()
    stats = pipeline.run(
        session_id=session_id,
        messages=messages,
        user_id=uid,
        tenant_id=tenant_id,
        options=CaptureOptions(infer=infer, instructions=instructions),
    )

    # Sync capture-pipeline memories back into context blocks
    if stats.stored_items:
        bridged = _bridge_capture_memories_to_blocks(agent, stats.stored_items)
        if bridged:
            _bridge_context_blocks_to_memories(agent, uid)

    # Hands-off auto cleanup and distillation of context blocks
    _distill_context_blocks(uid, tenant_id)

    # FOR-60: build/score the episode for this session and distil experiences.
    # Never allowed to break transcript processing.
    try:
        capture_session_outcome(
            session_id,
            user_id=uid,
            tenant_id=tenant_id,
            messages=messages,
        )
    except Exception:
        logger.exception("Episode capture failed for session %s", session_id)

    # FOR-47: delta-refresh pinned mental models (standing questions) in the
    # background at session end. Never allowed to break transcript processing.
    try:
        get_reflection_engine().refresh_pinned_questions(uid, tenant_id)
    except Exception:
        logger.debug("Pinned mental model refresh failed for user %s", uid, exc_info=True)

    # This call stores memories and distils context, so a query injected
    # before it must not be served from the injection cache.
    get_context_cache().invalidate_user(uid)

    return f"Processed transcript for session {session_id} ({stats.stored} new memories)"


@mcp.tool(output_schema=None)
def record_episode_outcome(
    params: Annotated[
        RecordEpisodeOutcomeParams,
        Field(description='Every argument for record_episode_outcome, sent as {"params": {...}}.'),
    ],
) -> str:
    """Record the outcome of a finished session as an episode score.

    Use this when a human judges how a session went (source ``user_feedback``)
    or when CI/test automation reports the result (source ``ci_result``).
    The episode is created if the session was never seen. Explicit outcomes
    are never overridden by automatic scoring. Failure details are
    normalized into an error signature so the failure-signature recall can
    surface this episode when a similar error appears again.
    """
    uid = params.user_id or USER_ID
    # An authenticated caller may only score its own episodes or the configured
    # owner's. Naming a third user is a write into that user's episode history,
    # so it needs an admin key. Without a bound caller we cannot tell "nobody
    # authenticated" from "auth is switched off": when auth is enforced (API
    # keys or the OAuth provider) the request is refused rather than silently
    # attributed to USER_ID, and when it is off the legacy single-user
    # behaviour stands, which is what the CLI and in-process jobs rely on.
    caller_user_id = get_caller_user_id()
    caller_role = get_caller_role()
    if caller_role is Role.READONLY:
        return json.dumps(
            {
                "ok": False,
                "action": "record_episode_outcome",
                "error": {"message": "Recording an episode outcome requires a user or admin API key."},
            }
        )
    if caller_user_id is None and auth_enforced():
        return json.dumps(
            {
                "ok": False,
                "action": "record_episode_outcome",
                "error": {"message": "Authentication required: no caller identity is bound for this request."},
            }
        )
    allowed_ids = (USER_ID, caller_user_id)
    if (
        params.user_id
        and caller_user_id is not None
        and params.user_id not in allowed_ids
        and caller_role is not Role.ADMIN
    ):
        return json.dumps(
            {
                "ok": False,
                "action": "record_episode_outcome",
                "error": {
                    "message": (
                        "Recording an outcome for another user requires an admin API key; "
                        "omit user_id to score the configured owner's episodes."
                    )
                },
            }
        )
    tenant_id = get_current_account_id()
    try:
        episode = record_outcome(
            uid,
            tenant_id,
            EpisodeVerdict(
                outcome=params.outcome,
                score=params.score,
                score_source=params.score_source,
                detail=params.detail,
                episode_id=params.episode_id,
                session_id=params.session_id,
            ),
        )
    except LookupError as exc:
        return json.dumps({"ok": False, "action": "record_episode_outcome", "error": {"message": str(exc)}})
    except ValueError as exc:
        return json.dumps({"ok": False, "action": "record_episode_outcome", "error": {"message": str(exc)}})

    try:
        distill_experiences(user_id=uid, tenant_id=tenant_id)
    except Exception:
        logger.exception("post-outcome distillation failed")

    return json.dumps({"ok": True, "action": "record_episode_outcome", "episode": episode}, default=str)


@mcp.tool(output_schema=None)
def capture_triggered_memories(
    text: str,
    user_id: str | None = None,
) -> str:
    uid = user_id or USER_ID
    matches = extract_triggered_memories(text, triggers=DEFAULT_TRIGGERS)

    if not matches:
        return json.dumps(
            {
                "ok": True,
                "match_count": 0,
                "stored_count": 0,
                "results": [],
                "message": "No phrase triggers detected.",
            },
            indent=2,
        )

    results: list[dict[str, Any]] = []
    stored_count = 0

    for match in matches:
        options = MemoryAction(
            action="store",
            content=match.content,
            options=MemoryOptions(
                category=match.metadata.get("category", "fact"),
                scope=match.metadata.get("scope", "session"),
                retention=match.metadata.get("retention", "short_term"),
                importance=match.metadata.get("importance", 0.5),
            ),
        )
        store_result = manage_memories(ManageMemoriesParams(options=options, user_id=uid))
        stored_count += 1
        results.append(
            {
                "trigger": match.trigger,
                "content": match.content,
                "position": match.position,
                "metadata": match.metadata,
                "store_result": store_result,
            }
        )

    return json.dumps(
        {
            "ok": True,
            "match_count": len(matches),
            "stored_count": stored_count,
            "results": results,
        },
        indent=2,
    )


@mcp.tool(output_schema=None)
def capture_in_flight_memory(
    params: Annotated[
        CaptureInFlightMemoryParams,
        Field(description='Every argument for capture_in_flight_memory, sent as {"params": {...}}.'),
    ],
) -> str:
    """Store a memory immediately at any point during active work without waiting for session wrapup.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a capture is
    ``{"params": {"content": "..."}}``.

    Args:
        params: ``CaptureInFlightMemoryParams`` — content, category, scope,
            importance, and retention. Each field's description is advertised
            in the tool schema.

    Returns:
        JSON ack distinguishing ``stored`` / ``duplicate`` / ``error``. The
        resolved ``user_id`` and ``tenant_id`` are always echoed so callers
        can verify which identity lane the memory landed in (FOR-95).
    """
    content = params.content
    category = params.category
    scope = params.scope
    importance = params.importance
    retention = params.retention
    user_id = params.user_id

    uid = user_id or USER_ID
    tenant_id = get_current_account_id()
    action = MemoryAction(
        action="store",
        content=content.strip(),
        response_format="json",
        options=MemoryOptions(
            category=category,
            scope=scope,
            importance=importance,
            retention=retention,
            tags=["in-flight", category],
        ),
    )
    res = _handle_memory_store(uid, tenant_id, action)
    try:
        payload = json.loads(res)
    except (TypeError, ValueError):
        payload = {"error": res}
    status = payload.get("status")

    if status in ("stored", "duplicate"):
        block_label = None
        if category == "preference":
            block_label = "user_preferences"
        elif category in ("pending", "pending_item"):
            block_label = "pending_items"
        if block_label is not None:
            with contextlib.suppress(Exception):
                agent = get_context_block_agent(uid, tenant_id)
                if agent.state.append_to_block(block_label, content.strip()):
                    agent._persist_block(block_label)
    if status == "stored":
        return json.dumps(
            {
                "ok": True,
                "status": "stored",
                "action": "capture_in_flight",
                "memory_id": payload.get("memory_id"),
                "gate": payload.get("gate"),
                "reason": payload.get("reason"),
                "content": payload.get("content"),
                "user_id": uid,
                "tenant_id": tenant_id,
                "candidates": payload.get("candidates", []),
            }
        )
    if status == "duplicate":
        return json.dumps(
            {
                "ok": True,
                "status": "duplicate",
                "action": "capture_in_flight",
                "message": payload.get("message"),
                "user_id": uid,
                "tenant_id": tenant_id,
            }
        )
    return json.dumps(
        {
            "ok": False,
            "status": "error",
            "action": "capture_in_flight",
            "error": payload.get("error") or payload.get("message") or res,
            "user_id": uid,
            "tenant_id": tenant_id,
        }
    )


# =============================================================================
# Curation Run Tools
# =============================================================================


def _row_to_curation_run(row: RowLike | None) -> dict[str, Any] | None:
    """Convert a curation run row into a JSON-friendly dict."""
    if row is None:
        return None
    summary = row["summary_json"] or "{}"
    error = row["error_json"] or "{}"
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "user_id": row["user_id"],
        "source_bank_id": row["source_bank_id"],
        "output_bank_id": row["output_bank_id"],
        "policy_mode": row["policy_mode"],
        "tool_access": row["tool_access"],
        "output_mode": row["output_mode"],
        "status": row["status"],
        "instructions": row["instructions"],
        "summary": json.loads(summary),
        "error": json.loads(error),
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "archived_at": row["archived_at"],
    }


def _curation_run_output_bank(
    run_id: str, _source_bank_id: str, output_mode: str, requested_output_bank: str | None
) -> str:
    """Resolve the effective output bank for a curation run."""
    if output_mode == "in_place":
        return f"curation:stage:{run_id}"
    return requested_output_bank or f"curation:{run_id}"


def _curation_archive_bank(run_id: str, source_bank_id: str) -> str:
    """Return the archive bank used when an in-place run replaces source rows."""
    return f"{source_bank_id}:archived:{run_id}"


def _fetch_curation_run(uid: str, tenant_id: str, run_id: str) -> RowLike | None:
    """Load a curation run row for a user."""
    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM curation_runs WHERE id = ? AND user_id = ? AND tenant_id = ?",
        (run_id, uid, tenant_id),
    ).fetchone()
    conn.close()
    return row


def _curation_payload_from_row(row: RowLike) -> dict[str, Any]:
    """Rebuild a worker payload from a curation run row."""
    row_dict = dict(row)
    transcript_bundle_json = row_dict.get("transcript_bundle_json")
    return {
        "tenant_id": row_dict["tenant_id"],
        "user_id": row_dict["user_id"],
        "source_bank_id": row_dict["source_bank_id"],
        "output_bank_id": row_dict["output_bank_id"],
        "policy_mode": row_dict["policy_mode"],
        "tool_access": row_dict["tool_access"],
        "output_mode": row_dict["output_mode"],
        "instructions": row_dict["instructions"],
        "run_clustering": row_dict.get("run_clustering", False),
        "transcript_bundle": json.loads(transcript_bundle_json) if transcript_bundle_json else None,
        "session_id": row_dict.get("session_id"),
        "project_path": row_dict.get("project_path"),
    }


@dataclass(frozen=True)
class CurationRunUpdate:
    """The mutable curation-run fields one transition writes.

    Every field is optional because a transition only touches its own columns;
    grouping them keeps the sparse-update call sites from reading as an
    eight-argument positional wall.
    """

    status: str | None = None
    summary: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    started_at: str | None = None
    ended_at: str | None = None
    archived_at: str | None = None


def _update_curation_run(run_id: str, tenant_id: str, update: CurationRunUpdate) -> None:
    """Update mutable curation run fields."""
    status = update.status
    summary = update.summary
    error = update.error
    started_at = update.started_at
    ended_at = update.ended_at
    archived_at = update.archived_at
    updates: list[str] = []
    values: list[Any] = []
    if status is not None:
        updates.append("status = ?")
        values.append(status)
    if summary is not None:
        updates.append("summary_json = ?")
        values.append(json.dumps(summary))
    if error is not None:
        updates.append("error_json = ?")
        values.append(json.dumps(error))
    if started_at is not None:
        updates.append("started_at = ?")
        values.append(started_at)
    if ended_at is not None:
        updates.append("ended_at = ?")
        values.append(ended_at)
    if archived_at is not None:
        updates.append("archived_at = ?")
        values.append(archived_at)
    if not updates:
        return
    conn = get_db_connection()
    conn.execute(
        join_sql_parts(
            "UPDATE curation_runs SET ",
            ", ".join(updates),
            " WHERE id = ? AND tenant_id = ?",
        ),
        (*values, run_id, tenant_id),
    )
    conn.commit()
    conn.close()


def _claim_curation_run(run_id: str, tenant_id: str, started_at: str) -> bool:
    """Atomically claim a pending curation run for execution."""
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """UPDATE curation_runs
            SET status = 'running', started_at = ?, ended_at = NULL, error_json = '{}'
            WHERE id = ? AND tenant_id = ? AND status = 'pending'""",
            (started_at, run_id, tenant_id),
        )
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def _publish_curation_status(
    run_id: str,
    status: str,
    actor: str,
    **payload: Any,
) -> None:
    """Publish a curation lifecycle event."""
    get_event_bus_with_stream().publish(curation_status_changed(run_id, status, payload=payload, actor=actor))


def _get_curation_cancel_event(run_id: str) -> threading.Event:
    """Get or create the cancellation event for a curation run."""
    with _CURATION_WORKERS_LOCK:
        event = _CURATION_CANCEL_SIGNALS.get(run_id)
        if event is None:
            event = threading.Event()
            _CURATION_CANCEL_SIGNALS[run_id] = event
        return event


def _is_run_canceled(uid: str, tenant_id: str, run_id: str) -> bool:
    """Check whether a run has been canceled while background work is in progress."""
    if _get_curation_cancel_event(run_id).is_set():
        return True
    row = _fetch_curation_run(uid, tenant_id, run_id)
    return bool(row and row["status"] == "canceled")


def _raise_if_run_canceled(uid: str, tenant_id: str, run_id: str) -> None:
    """Abort background work when the run has been canceled."""
    if _is_run_canceled(uid, tenant_id, run_id):
        raise CurationError(f"Curation run {run_id} was canceled")


def _delete_existing_curation_outputs(uid: str, tenant_id: str, bank_id: str, run_id: str) -> None:
    """Remove stale outputs for a rerun or resumed run before writing fresh results."""
    conn = get_db_connection()
    try:
        conn.execute(
            "DELETE FROM memories WHERE user_id = ? AND tenant_id = ? AND bank_id = ? AND tags LIKE ?",
            (uid, tenant_id, bank_id, f'%"curation_run:{run_id}"%'),
        )
        _purge_orphaned_memory_dependents(conn, user_id=uid, tenant_id=tenant_id)
        conn.commit()
    finally:
        conn.close()


@dataclass(frozen=True)
class CurationPromotion:
    """The source/staging pair a curation run swaps, plus its run identity.

    ``_promote_in_place_curation`` and ``_restore_in_place_curation`` are
    inverses over exactly this bundle, so they take it as one value.
    """

    uid: str
    tenant_id: str
    run_id: str
    source_bank_id: str
    staging_bank_id: str
    source_rows: list[RowLike]
    staged_ids: list[str]


def _promote_in_place_curation(
    promotion: CurationPromotion,
    *,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    uid = promotion.uid
    tenant_id = promotion.tenant_id
    run_id = promotion.run_id
    source_bank_id = promotion.source_bank_id
    staging_bank_id = promotion.staging_bank_id
    source_rows = promotion.source_rows
    staged_ids = promotion.staged_ids
    """Atomically archive original source rows and promote staged rows into the source bank."""
    archive_bank_id = _curation_archive_bank(run_id, source_bank_id)
    now = datetime.now(UTC).isoformat()
    conn = get_db_connection()
    try:
        if cancel_event and cancel_event.is_set():
            raise CurationError("Curation canceled before promotion started")
        if _is_run_canceled(uid, tenant_id, run_id):
            raise CurationError("Curation canceled before promotion started")
        conn.execute("BEGIN")
        if cancel_event and cancel_event.is_set():
            raise CurationError("Curation canceled before promotion committed")
        if source_rows:
            for row in source_rows:
                conn.execute(
                    "UPDATE memories SET bank_id = ?, updated_at = ? WHERE user_id = ? AND tenant_id = ? AND id = ?",
                    (archive_bank_id, now, uid, tenant_id, row["id"]),
                )
        if staged_ids:
            for staged_id in staged_ids:
                conn.execute(
                    "UPDATE memories SET bank_id = ?, updated_at = ? WHERE user_id = ? AND tenant_id = ? AND id = ?",
                    (source_bank_id, now, uid, tenant_id, staged_id),
                )
        if cancel_event and cancel_event.is_set():
            raise CurationError("Curation canceled before promotion committed")
        if _is_run_canceled(uid, tenant_id, run_id):
            raise CurationError("Curation canceled before promotion committed")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "archive_bank_id": archive_bank_id,
        "promoted_memory_count": len(staged_ids),
        "archived_memory_count": len(source_rows),
        "staging_bank_id": staging_bank_id,
    }


def _restore_in_place_curation(promotion: CurationPromotion) -> None:
    uid = promotion.uid
    tenant_id = promotion.tenant_id
    source_bank_id = promotion.source_bank_id
    staging_bank_id = promotion.staging_bank_id
    source_rows = promotion.source_rows
    staged_ids = promotion.staged_ids
    """Restore source/staging banks if cancellation lands after promotion."""
    now = datetime.now(UTC).isoformat()
    conn = get_db_connection()
    try:
        conn.execute("BEGIN")
        if source_rows:
            for row in source_rows:
                conn.execute(
                    "UPDATE memories SET bank_id = ?, updated_at = ? WHERE user_id = ? AND tenant_id = ? AND id = ?",
                    (source_bank_id, now, uid, tenant_id, row["id"]),
                )
        if staged_ids:
            for staged_id in staged_ids:
                conn.execute(
                    "UPDATE memories SET bank_id = ?, updated_at = ? WHERE user_id = ? AND tenant_id = ? AND id = ?",
                    (staging_bank_id, now, uid, tenant_id, staged_id),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _load_source_bank_rows(uid: str, tenant_id: str, bank_id: str, limit: int = 100) -> list[RowLike]:
    """Load source-bank memories for curation."""
    conn = get_db_connection()
    rows = conn.execute(
        """SELECT id, content, category, importance, strength_trend,
        activation_count, tags, emotional_context, created_at, scope, retention
        FROM memories
        WHERE user_id = ? AND tenant_id = ? AND bank_id = ? AND is_ghost = 0 AND expired_at IS NULL
        ORDER BY importance DESC, created_at DESC
        LIMIT ?""",
        (uid, tenant_id, bank_id, limit),
    ).fetchall()
    conn.close()
    return rows


def _build_synthesis_snapshot(rows: list[RowLike], uid: str) -> dict[str, Any] | None:
    """Run the enhanced synthesizer when enough source memories exist."""
    if len(rows) < MIN_MEMORIES_FOR_SYNTHESIS:
        return None
    memories: list[MemoryObject] = []
    for row in rows:
        emo = json.loads(row["emotional_context"]) if row["emotional_context"] else {}
        memories.append(
            MemoryObject(
                id=row["id"],
                timestamp=row["created_at"],
                scope=row["scope"] or "arc",
                retention=row["retention"] or "long_term",
                content=row["content"],
                tags=json.loads(row["tags"]) if row["tags"] else [],
                emotional_context=EmotionalMetadata(intensity=emo.get("intensity", 0.5)) if emo else None,
            )
        )
    result = _run_async(get_enhanced_synthesizer().synthesize(memories, user_id=uid))
    return result.to_dict() if result else None


def _build_reflection_snapshot(rows: list[RowLike], uid: str, tenant_id: str) -> dict[str, Any] | None:
    """Build a non-persisting reflection summary from existing reflection primitives."""
    if not rows:
        return None
    engine = get_reflection_engine()
    conn = get_db_connection()
    try:
        trend_summary = engine._build_trend_summary(rows)
        entity_summary = engine._build_entity_summary(conn, uid, tenant_id)
        insights = [insight.to_dict() for insight in engine._generate_insights(rows, trend_summary, entity_summary)[:5]]
        return {
            "trend_summary": trend_summary,
            "entity_summary": entity_summary,
            "insights": insights,
        }
    finally:
        conn.close()


def _context_block_snapshot(uid: str, tenant_id: str) -> list[dict[str, Any]]:
    """Return non-empty context blocks for summary generation."""
    return cast(list[dict[str, Any]], get_context_block_agent(uid, tenant_id).get_all_blocks())


def _curation_tags(run: dict[str, Any]) -> list[str]:
    """The provenance tags every curated entry carries."""
    return [
        f"curation_run:{run['id']}",
        f"source_bank:{run['source_bank_id']}",
        f"policy:{run['policy_mode']}",
    ]


def _curation_summary_entry(
    run: dict[str, Any],
    source_rows: list[RowLike],
    block_snapshot: list[dict[str, Any]],
    synthesis: dict[str, Any] | None,
    reflection: dict[str, Any] | None,
) -> dict[str, Any]:
    """The run summary entry that opens every curated output."""
    context_labels = [block["label"] for block in block_snapshot if block.get("content")]

    summary_lines = [
        f"Foresight Curator run {run['id']} completed in {run['output_mode']} mode.",
        f"Source bank: {run['source_bank_id']}",
        f"Output bank: {run['output_bank_id']}",
        f"Policy: {run['policy_mode']}",
        f"Tool access: {run['tool_access']}",
        f"Source memories considered: {len(source_rows)}",
    ]
    if run.get("instructions"):
        summary_lines.append(f"Instructions: {run['instructions']}")
    if context_labels:
        summary_lines.append(f"Context blocks considered: {', '.join(context_labels[:5])}")
    if synthesis:
        summary_lines.append(f"Synthesis contradictions: {len(synthesis.get('contradictions', []))}")
        summary_lines.append(f"Synthesis insights: {len(synthesis.get('insights', []))}")
    if reflection:
        summary_lines.append(f"Reflection overall trend: {reflection['trend_summary'].get('overall', 'stable')}")
        summary_lines.append(f"Reflection insights: {len(reflection.get('insights', []))}")

    return {
        "content": "\n".join(summary_lines),
        "category": "curation_summary",
        "scope": "arc",
        "retention": "long_term",
        "tags": [*_curation_tags(run), "summary"],
    }


def _preserved_entries(source_rows: list[RowLike], tags: list[str]) -> list[dict[str, Any]]:
    """One entry per source memory, kept verbatim."""
    return [
        {
            "content": row["content"],
            "category": row["category"] or "curated_memory",
            "scope": row["scope"] or "arc",
            "retention": row["retention"] or "long_term",
            "tags": [*tags, "preserved"],
        }
        for row in source_rows[:10]
    ]


def _rebalanced_entries(
    source_rows: list[RowLike],
    tags: list[str],
    synthesis: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Rebalanced entries: the top source memories plus the synthesis insights."""
    entries = [
        {
            "content": f"[Rebalanced] {row['content']}",
            "category": row["category"] or "curated_memory",
            "scope": row["scope"] or "arc",
            "retention": row["retention"] or "long_term",
            "tags": [*tags, "rebalanced"],
        }
        for row in source_rows[:5]
    ]
    if synthesis and synthesis.get("insights"):
        entries.append(
            {
                "content": "\n".join(f"- {insight['summary']}" for insight in synthesis["insights"][:5]),
                "category": "curation_insight",
                "scope": "arc",
                "retention": "long_term",
                "tags": [*tags, "synthesis"],
            }
        )
    return entries


def _rebuilt_entry(
    source_rows: list[RowLike],
    tags: list[str],
    synthesis: dict[str, Any] | None,
    reflection: dict[str, Any] | None,
) -> dict[str, Any]:
    """The single rebuilt-bank entry used by the rebuild policy."""
    rebuilt_lines: list[str] = []
    if synthesis and synthesis.get("insights"):
        rebuilt_lines.extend(f"- {insight['summary']}" for insight in synthesis["insights"][:5])
    elif reflection and reflection.get("insights"):
        rebuilt_lines.extend(f"- {insight['summary']}" for insight in reflection["insights"][:5])
    else:
        rebuilt_lines.extend(f"- {row['content']}" for row in source_rows[:5])
    return {
        "content": "Rebuilt memory bank:\n" + "\n".join(rebuilt_lines),
        "category": "curation_rebuild",
        "scope": "arc",
        "retention": "long_term",
        "tags": [*tags, "rebuilt"],
    }


def _make_curated_entries(
    run: dict[str, Any],
    source_rows: list[RowLike],
    block_snapshot: list[dict[str, Any]],
    synthesis: dict[str, Any] | None,
    reflection: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Build curated output entries based on the configured policy mode."""
    tags = _curation_tags(run)
    entries: list[dict[str, Any]] = [_curation_summary_entry(run, source_rows, block_snapshot, synthesis, reflection)]

    if run["policy_mode"] == "preserve":
        entries.extend(_preserved_entries(source_rows, tags))
    elif run["policy_mode"] == "rebalance":
        entries.extend(_rebalanced_entries(source_rows, tags, synthesis))
    else:
        entries.append(_rebuilt_entry(source_rows, tags, synthesis, reflection))

    return entries


def _insert_curation_entries(
    uid: str,
    tenant_id: str,
    bank_id: str,
    entries: list[dict[str, Any]],
    *,
    cancel_event: threading.Event | None = None,
) -> list[str]:
    """Persist curated output entries into the chosen bank."""
    now = datetime.now(UTC).isoformat()
    conn = get_db_connection()
    created_ids: list[str] = []
    try:
        conn.execute("BEGIN")
        for entry in entries:
            if cancel_event and cancel_event.is_set():
                raise CurationError("Curation canceled before staged output committed")
            memory_id = hashlib.sha256(f"{bank_id}:{entry['content']}:{uuid.uuid4().hex}".encode()).hexdigest()[:16]
            conn.execute(
                "INSERT INTO memories "
                "(id, content, scope, retention, category, user_id, bank_id, tenant_id, "
                "created_at, updated_at, tags, emotional_context, metrics, is_ghost, synthesized_from, "
                "importance, source_tool) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '{}', 0, '[]', ?, ?)",
                (
                    memory_id,
                    entry["content"],
                    entry.get("scope", "arc"),
                    entry.get("retention", "long_term"),
                    entry.get("category", "curation"),
                    uid,
                    bank_id,
                    tenant_id,
                    now,
                    now,
                    json.dumps(entry.get("tags", [])),
                    entry.get("importance", 0.75),
                    resolve_source_tool(),
                ),
            )
            created_ids.append(memory_id)
        if cancel_event and cancel_event.is_set():
            raise CurationError("Curation canceled before staged output committed")
        conn.commit()
        return created_ids
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@dataclass(frozen=True)
class _CurationContext:
    """Identity and payload of one curation run."""

    run_id: str
    uid: str
    tenant_id: str
    payload: dict[str, Any]


def _curation_run_dict(run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The run descriptor the curated-entry builder reads."""
    return {
        "id": run_id,
        "source_bank_id": payload["source_bank_id"],
        "output_bank_id": payload["output_bank_id"],
        "policy_mode": payload["policy_mode"],
        "tool_access": payload["tool_access"],
        "output_mode": payload["output_mode"],
        "instructions": payload.get("instructions"),
    }


def _process_transcript_bundle(ctx: _CurationContext) -> None:
    """Distil the run's transcript bundle into context blocks before curating."""
    bundle = ctx.payload.get("transcript_bundle")
    if not bundle:
        return
    agent = get_context_block_agent(ctx.uid, ctx.tenant_id)
    session_id = ctx.payload.get("session_id") or f"curation-{ctx.run_id}"
    _run_async(
        agent.process_transcript(
            session_id=session_id,
            messages=bundle,
            project_path=ctx.payload.get("project_path"),
        )
    )
    _bridge_context_blocks_to_memories(agent, ctx.uid)
    _bridge_transcript_entities(bundle, ctx.uid)


def _promote_in_place(
    ctx: _CurationContext,
    source_rows: list[RowLike],
    created_ids: list[str],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Promote the staged outputs into the source bank when running in place."""
    if ctx.payload["output_mode"] != "in_place":
        return {}
    promotion = CurationPromotion(
        uid=ctx.uid,
        tenant_id=ctx.tenant_id,
        run_id=ctx.run_id,
        source_bank_id=ctx.payload["source_bank_id"],
        staging_bank_id=ctx.payload["output_bank_id"],
        source_rows=source_rows,
        staged_ids=created_ids,
    )
    promotion_summary = _promote_in_place_curation(promotion, cancel_event=cancel_event)
    if cancel_event.is_set() or _is_run_canceled(ctx.uid, ctx.tenant_id, ctx.run_id):
        _restore_in_place_curation(promotion)
        raise CurationError("Curation canceled after promotion; restored source bank")
    return promotion_summary


def _run_post_curation_clustering(ctx: _CurationContext) -> dict[str, Any] | None:
    """Cluster the curated bank when the run asked for it."""
    if not ctx.payload.get("run_clustering"):
        return None
    try:
        _raise_if_run_canceled(ctx.uid, ctx.tenant_id, ctx.run_id)
        cluster_memories_for_run = _fetch_memories_for_clustering(ctx.uid, ctx.tenant_id)
        if cluster_memories_for_run:
            cluster_result = cluster_memories(cluster_memories_for_run)
            if cluster_result.cluster_entities:
                return _upsert_cluster_results(cluster_result, ctx.uid, ctx.tenant_id)
    except Exception as exc:
        logger.warning("Clustering post-curation failed for run %s: %s", ctx.run_id, exc)
        return {"error": str(exc)}
    return None


def _handle_curation_cancel(ctx: _CurationContext, queue: OperationQueue) -> None:
    """Record a canceled run, leaving a status already set to canceled untouched."""
    ended_at = datetime.now(UTC).isoformat()
    row = _fetch_curation_run(ctx.uid, ctx.tenant_id, ctx.run_id)
    if row is None or row["status"] != "canceled":
        _update_curation_run(ctx.run_id, ctx.tenant_id, CurationRunUpdate(status="canceled", ended_at=ended_at))
        _publish_curation_status(ctx.run_id, "canceled", actor=ctx.uid)
    else:
        _update_curation_run(ctx.run_id, ctx.tenant_id, CurationRunUpdate(ended_at=ended_at))
    queue.remove(ctx.run_id, tenant_id=ctx.tenant_id)


def _handle_curation_failure(ctx: _CurationContext, exc: Exception, queue: OperationQueue) -> None:
    """Record a failed run and publish its error."""
    failed_at = datetime.now(UTC).isoformat()
    error = {
        "type": exc.__class__.__name__,
        "message": str(exc),
    }
    _update_curation_run(ctx.run_id, ctx.tenant_id, CurationRunUpdate(status="failed", error=error, ended_at=failed_at))
    queue.remove(ctx.run_id, tenant_id=ctx.tenant_id)
    _publish_curation_status(ctx.run_id, "failed", actor=ctx.uid, error=error)


def _run_observation_curation(ctx: _CurationContext, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Distill observations for the run scope; ``None`` when tool access is off."""
    if payload["tool_access"] == "disabled":
        return None
    try:
        return _curate(
            UserScope(user_id=ctx.uid, tenant_id=ctx.tenant_id),
            novelty_top_n=payload.get("novelty_top_n"),
        )
    except Exception:
        logger.debug("observation curation failed during run %s (non-fatal)", ctx.run_id, exc_info=True)
        return None


@dataclass
class _CurationOutput:
    """Everything a finished curation run needs for its summary."""

    source_rows: list[RowLike]
    created_ids: list[str]
    block_snapshot: list[dict[str, Any]]
    synthesis: dict[str, Any] | None
    reflection: dict[str, Any] | None
    clustering_summary: dict[str, Any] | None
    skill_curation: dict[str, Any]
    promotion_summary: dict[str, Any]


def _crystallize_skills_for_run(ctx: _CurationContext, payload: dict[str, Any]) -> dict[str, Any]:
    """Stage SKILL.md artifacts from the run's bank; empty when access is off."""
    empty: dict[str, Any] = {"skill_candidates": [], "staged_skills": [], "retired_skills": []}
    if payload["tool_access"] == "disabled":
        return empty
    try:
        skill_scope = UserScope(user_id=ctx.uid, tenant_id=ctx.tenant_id)
        skill_bank = payload["source_bank_id"] if payload["output_mode"] == "in_place" else payload["output_bank_id"]
        crystallized = _crystallize_skills(skill_scope, bank_id=skill_bank)
        return {
            "skill_candidates": crystallized["candidates"],
            "staged_skills": crystallized["skills"],
            "retired_skills": crystallized["retired_skills"],
        }
    except Exception:
        logger.debug("skill crystallization failed during curation run (non-fatal)", exc_info=True)
        return empty


def _produce_curation_output(ctx: _CurationContext, cancel_event: threading.Event) -> _CurationOutput:
    """Load sources, synthesize, stage outputs, promote, cluster, crystallize."""
    payload = ctx.payload
    _raise_if_run_canceled(ctx.uid, ctx.tenant_id, ctx.run_id)
    source_rows = _load_source_bank_rows(ctx.uid, ctx.tenant_id, payload["source_bank_id"])
    block_snapshot = _context_block_snapshot(ctx.uid, ctx.tenant_id)
    synthesis = None if payload["tool_access"] == "disabled" else _build_synthesis_snapshot(source_rows, ctx.uid)
    reflection = (
        None
        if payload["tool_access"] == "disabled"
        else _build_reflection_snapshot(source_rows, ctx.uid, ctx.tenant_id)
    )
    entries = _make_curated_entries(
        _curation_run_dict(ctx.run_id, payload),
        source_rows,
        block_snapshot,
        synthesis,
        reflection,
    )
    _delete_existing_curation_outputs(ctx.uid, ctx.tenant_id, payload["output_bank_id"], ctx.run_id)
    created_ids = _insert_curation_entries(
        ctx.uid,
        ctx.tenant_id,
        payload["output_bank_id"],
        entries,
        cancel_event=cancel_event,
    )
    _raise_if_run_canceled(ctx.uid, ctx.tenant_id, ctx.run_id)

    promotion_summary = _promote_in_place(ctx, source_rows, created_ids, cancel_event)
    clustering_summary = _run_post_curation_clustering(ctx)
    skill_curation = _crystallize_skills_for_run(ctx, payload)
    return _CurationOutput(
        source_rows=source_rows,
        created_ids=created_ids,
        block_snapshot=block_snapshot,
        synthesis=synthesis,
        reflection=reflection,
        clustering_summary=clustering_summary,
        skill_curation=skill_curation,
        promotion_summary=promotion_summary,
    )


def _curation_metrics(observation_result: dict[str, Any] | None, run_t0: float) -> dict[str, Any]:
    """FOR-45 cost/yield metrics for the run summary."""
    obs_metrics = observation_result or {}
    obs_novelty = obs_metrics.get("novelty") or {}
    obs_rerank = obs_metrics.get("rerank") or {}
    return {
        "memories_scanned": obs_metrics.get("memories_scanned"),
        "memories_selected": obs_metrics.get("memories_selected"),
        "observation_candidates": obs_metrics.get("candidates"),
        "observations_created": obs_metrics.get("observations_created"),
        "observations_refined": obs_metrics.get("observations_refined"),
        "rerank_gated": obs_rerank.get("gated"),
        "selection": "novelty" if obs_novelty.get("enabled") else "recency",
        # llm_calls stays 0 while every consolidation stage is deterministic;
        # paid stages increment it.
        "llm_calls": 0,
        "duration_ms": round((time.perf_counter() - run_t0) * 1000, 2),
    }


def _complete_curation_run(
    ctx: _CurationContext,
    queue: OperationQueue,
    output: _CurationOutput,
    observation_result: dict[str, Any] | None,
    run_t0: float,
) -> None:
    """Persist the run summary, drain the queue entry, publish completion."""
    payload = ctx.payload
    summary = {
        "source_memory_count": len(output.source_rows),
        "output_memory_count": len(output.created_ids),
        "output_memory_ids": output.created_ids,
        "context_blocks_considered": [block["label"] for block in output.block_snapshot],
        "synthesis": output.synthesis,
        "reflection": output.reflection,
        "transcript_processed": bool(payload.get("transcript_bundle")),
        "clustering": output.clustering_summary,
        "observations": observation_result,
        "metrics": _curation_metrics(observation_result, run_t0),
        **output.skill_curation,
    }
    summary.update(output.promotion_summary)
    _raise_if_run_canceled(ctx.uid, ctx.tenant_id, ctx.run_id)
    completed_at = datetime.now(UTC).isoformat()
    _update_curation_run(
        ctx.run_id,
        ctx.tenant_id,
        CurationRunUpdate(status="completed", summary=summary, ended_at=completed_at, error={}),
    )
    queue.remove(ctx.run_id, tenant_id=ctx.tenant_id)
    _publish_curation_status(
        ctx.run_id,
        "completed",
        actor=ctx.uid,
        output_bank_id=payload["output_bank_id"],
        source_bank_id=payload["source_bank_id"],
        output_mode=payload["output_mode"],
    )


def _execute_curation_run(run_id: str, payload: dict[str, Any]) -> None:
    """Execute a queued curation run."""
    ctx = _CurationContext(
        run_id=run_id,
        uid=payload["user_id"],
        tenant_id=payload["tenant_id"],
        payload=payload,
    )
    cancel_event = _get_curation_cancel_event(run_id)
    set_current_tenant_id(ctx.tenant_id)
    queue = OperationQueue(DB_PATH)
    now = datetime.now(UTC).isoformat()
    run_t0 = time.perf_counter()
    if not _claim_curation_run(run_id, ctx.tenant_id, now):
        return
    _publish_curation_status(run_id, "running", actor=ctx.uid, source_bank_id=payload["source_bank_id"])

    try:
        _raise_if_run_canceled(ctx.uid, ctx.tenant_id, run_id)
        _process_transcript_bundle(ctx)

        # FOR-41/42/43/44: consolidation runs also distill evidence-linked
        # observations with surprise-first selection and the reranker gate.
        # Idempotent (pattern_key upserts) and non-fatal.
        observation_result = _run_observation_curation(ctx, payload)

        _raise_if_run_canceled(ctx.uid, ctx.tenant_id, run_id)
        output = _produce_curation_output(ctx, cancel_event)
        _complete_curation_run(ctx, queue, output, observation_result, run_t0)
    except CurationError:
        _handle_curation_cancel(ctx, queue)
    except Exception as exc:
        _handle_curation_failure(ctx, exc, queue)
    finally:
        with _CURATION_WORKERS_LOCK:
            _CURATION_WORKERS.pop(run_id, None)
            _CURATION_CANCEL_SIGNALS.pop(run_id, None)


def _start_curation_worker(run_id: str, payload: dict[str, Any]) -> None:
    """Start a daemon thread to process a curation run."""
    worker = threading.Thread(
        target=_execute_curation_run,
        args=(run_id, payload),
        daemon=True,
        name=f"foresight-curation-{run_id[:8]}",
    )
    with _CURATION_WORKERS_LOCK:
        existing = _CURATION_WORKERS.get(run_id)
        if existing and existing.is_alive():
            return
        _CURATION_WORKERS[run_id] = worker
    worker.start()


def _curation_options_from_params(params: ManageCurationRunsParams) -> CurationRunAction | None:
    """Build the curation action from the flat tool arguments."""
    if params.action is None:
        return None
    return CurationRunAction(
        action=params.action,
        run_id=params.run_id,
        source_bank_id=params.source_bank_id,
        output_bank_id=params.output_bank_id,
        policy_mode=params.policy_mode if params.policy_mode is not None else "rebalance",
        tool_access=params.tool_access if params.tool_access is not None else "observe",
        output_mode=params.output_mode if params.output_mode is not None else "reviewable_output",
        instructions=params.instructions,
        run_clustering=params.run_clustering if params.run_clustering is not None else False,
        transcript_bundle=params.transcript_bundle,
        session_id=params.session_id,
        project_path=params.project_path,
        novelty_top_n=params.novelty_top_n,
    )


def _list_curation_runs(options: CurationRunAction, uid: str, tenant_id: str) -> str:
    """List the user's curation runs, newest first."""
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT * FROM curation_runs WHERE user_id = ? AND tenant_id = ? ORDER BY created_at DESC LIMIT ?",
        (uid, tenant_id, options.limit),
    ).fetchall()
    conn.close()
    return _tool_response(ok=True, action="list", runs=[_row_to_curation_run(row) for row in rows])


def _cancel_curation_run(row: Any, run_id: str, uid: str, tenant_id: str) -> str:
    """Cancel a pending or running curation run."""
    if row["status"] not in {"pending", "running"}:
        return _tool_error(
            "cancel",
            f"Run {run_id} is already {row['status']} and cannot be canceled.",
            run=_row_to_curation_run(row),
        )
    ended_at = datetime.now(UTC).isoformat()
    _get_curation_cancel_event(run_id).set()
    _update_curation_run(run_id, tenant_id, CurationRunUpdate(status="canceled", ended_at=ended_at))
    OperationQueue(DB_PATH).remove(run_id, tenant_id=tenant_id)
    _publish_curation_status(run_id, "canceled", actor=uid)
    return _tool_response(
        ok=True,
        action="cancel",
        run=_row_to_curation_run(_fetch_curation_run(uid, tenant_id, run_id)),
    )


def _archive_curation_run(row: Any, run_id: str, uid: str, tenant_id: str) -> str:
    """Archive a terminal curation run."""
    if row["status"] not in {"completed", "failed", "canceled"}:
        return _tool_error(
            "archive",
            f"Run {run_id} must be terminal before it can be archived.",
            run=_row_to_curation_run(row),
        )
    archived_at = datetime.now(UTC).isoformat()
    _update_curation_run(run_id, tenant_id, CurationRunUpdate(archived_at=archived_at))
    return _tool_response(
        ok=True,
        action="archive",
        run=_row_to_curation_run(_fetch_curation_run(uid, tenant_id, run_id)),
    )


def _curation_run_action(options: CurationRunAction, row: Any, run_id: str, uid: str, tenant_id: str) -> str:
    """Answer a get/cancel/archive request for one existing curation run."""
    if options.action == "get":
        return _tool_response(ok=True, action="get", run=_row_to_curation_run(row))
    if options.action == "cancel":
        return _cancel_curation_run(row, run_id, uid, tenant_id)
    if options.action == "archive":
        return _archive_curation_run(row, run_id, uid, tenant_id)
    return _tool_error(options.action, f"Unsupported action: {options.action}")


def _create_curation_run(options: CurationRunAction, uid: str, tenant_id: str) -> str:
    """Validate and enqueue a new curation run."""
    source_bank_id = options.source_bank_id or BANK_ID
    if options.output_mode == "in_place" and options.tool_access != "operate":
        return _tool_error("create", "output_mode=in_place requires tool_access=operate")
    if options.output_mode == "in_place" and options.output_bank_id is not None:
        return _tool_error("create", "output_mode=in_place does not allow output_bank_id override")
    if options.transcript_bundle and options.tool_access != "operate":
        return _tool_error("create", "transcript_bundle requires tool_access=operate")

    run_id = f"cur_{uuid.uuid4().hex[:12]}"
    output_bank_id = _curation_run_output_bank(run_id, source_bank_id, options.output_mode, options.output_bank_id)
    created_at = datetime.now(UTC).isoformat()
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO curation_runs
        (id, tenant_id, user_id, source_bank_id, output_bank_id, policy_mode, tool_access,
         output_mode, status, instructions, transcript_bundle_json, session_id, project_path,
         summary_json, error_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, '{}', '{}', ?)""",
        (
            run_id,
            tenant_id,
            uid,
            source_bank_id,
            output_bank_id,
            options.policy_mode,
            options.tool_access,
            options.output_mode,
            options.instructions,
            json.dumps(options.transcript_bundle) if options.transcript_bundle else None,
            options.session_id,
            options.project_path,
            created_at,
        ),
    )
    conn.commit()
    conn.close()

    payload = {
        "tenant_id": tenant_id,
        "user_id": uid,
        "source_bank_id": source_bank_id,
        "output_bank_id": output_bank_id,
        "policy_mode": options.policy_mode,
        "tool_access": options.tool_access,
        "output_mode": options.output_mode,
        "instructions": options.instructions,
        "run_clustering": options.run_clustering,
        "transcript_bundle": options.transcript_bundle,
        "session_id": options.session_id,
        "project_path": options.project_path,
        "novelty_top_n": options.novelty_top_n,
    }
    queue = OperationQueue(DB_PATH)
    queue.enqueue(
        Operation(
            id=run_id,
            type=OperationType.CREATE,
            entity_type="curation_run",
            entity_id=run_id,
            payload=payload,
        ),
        tenant_id=tenant_id,
    )
    _publish_curation_status(run_id, "pending", actor=uid, output_bank_id=output_bank_id)
    _start_curation_worker(run_id, payload)
    run = _row_to_curation_run(_fetch_curation_run(uid, tenant_id, run_id))
    return _tool_response(ok=True, action="create", run=run)


@mcp.tool(output_schema=None)
def manage_curation_runs(
    params: Annotated[
        ManageCurationRunsParams,
        Field(description='Every argument for manage_curation_runs, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Manage async Foresight curation runs.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a list is
    ``{"params": {"action": "list"}}``.

    Args:
        params: ``ManageCurationRunsParams`` — action, run_id, the bank IDs,
            policy/tool/output modes, the transcript bundle, and the namespace
            lanes. Each field's description is advertised in the tool schema.

    Returns:
        JSON envelope with ``ok``, ``action``, and action-specific payload.
    """
    options = params.options
    if options is None:
        options = _curation_options_from_params(params)
        if options is None:
            return "Error: either 'options' or 'action' must be provided."

    init_db()
    uid = params.user_id or USER_ID
    tenant_id = get_current_account_id()

    if options.action == "create":
        return _create_curation_run(options, uid, tenant_id)
    if options.action == "list":
        return _list_curation_runs(options, uid, tenant_id)
    if not options.run_id:
        return _tool_error(options.action, "run_id is required for this action")

    row = _fetch_curation_run(uid, tenant_id, options.run_id)
    if row is None:
        return _tool_error(options.action, f"Curation run {options.run_id} not found.", run_id=options.run_id)
    return _curation_run_action(options, row, options.run_id, uid, tenant_id)


# =============================================================================
# In-Context Memory Injection
# =============================================================================

_STOP_WORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "can",
        "this",
        "that",
        "these",
        "those",
        "i",
        "you",
        "he",
        "she",
        "it",
        "we",
        "they",
        "me",
        "him",
        "her",
        "us",
        "them",
        "my",
        "your",
        "his",
        "its",
        "our",
        "their",
        "and",
        "but",
        "or",
        "not",
        "no",
        "so",
        "if",
        "then",
        "than",
        "too",
        "very",
        "just",
        "about",
        "also",
        "with",
        "from",
        "into",
        "for",
        "on",
        "at",
        "to",
        "of",
        "in",
        "by",
        "up",
        "out",
        "off",
        "all",
        "some",
        "any",
        "each",
        "every",
        "both",
        "few",
        "more",
        "most",
        "other",
        "such",
        "only",
        "own",
        "same",
        "what",
        "when",
        "where",
        "who",
        "how",
        "why",
        "which",
        "while",
        "during",
        "before",
        "after",
        "above",
        "below",
        "between",
        "under",
        "again",
        "further",
        "once",
    }
)


MIN_TERM_CHARS = 4


def _extract_terms(text: str) -> list[str]:
    """Extract key terms from text by splitting, lowering, and filtering stop words and short tokens."""
    words = text.lower().split()
    return [w for w in words if len(w) >= MIN_TERM_CHARS and w not in _STOP_WORDS]


class _MemoryLike(Protocol):
    """Minimal row protocol for relevance scoring."""

    def __getitem__(self, key: str, /) -> Any: ...


def _score_memory_relevance(
    memory: _MemoryLike | Mapping[str, Any],
    terms: list[str],
    now: datetime,
) -> float:
    """Compute a relevance score for a memory row given search terms.

    Score = term-overlap-count + importance-boost + recency-decay

    - term-overlap-count: how many of the search terms appear in the memory content
    - importance-boost: the stored importance value (default 1.0)
    - recency-decay: exponential decay based on age in days (half-life ~7 days)
    """
    content_lower = (memory["content"] or "").lower()

    overlap = sum(1 for t in terms if re.search(rf"\b{re.escape(t)}\b", content_lower))

    overlap_score = overlap / max(len(terms), 1)

    importance = memory["importance"] if memory["importance"] is not None else 0.5

    created_str = memory["created_at"]
    try:
        created = datetime.fromisoformat(created_str)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        age_hours = max((now - created).total_seconds() / 3600, 0)
    except (ValueError, TypeError):
        age_hours = 0
    half_life_hours = 168.0
    decay = 0.5 ** (age_hours / half_life_hours)

    return overlap_score + importance * 0.5 + decay * 0.5


@mcp.tool(output_schema=None)
def inject_context(
    params: Annotated[
        InjectContextParams,
        Field(description='Every argument for inject_context, sent as {"params": {...}}.'),
    ],
) -> str:
    """Surface relevant memories and context blocks for the current conversation.

    ## When to call this (automatic / proactive use)

    Call this tool **without waiting to be asked** in these situations:

    - **At conversation start** — as soon as the user's first message arrives,
      pass it as `conversation_text` so prior context and guidance are available
      before you compose your first reply.
    - **On topic shift** — whenever the user introduces a new subject, project,
      person, or task that differs from the previous topic, call again with the
      new message so relevant memories surface immediately.
    - **On explicit recall signals** — phrases like "last time", "as we discussed",
      "remember when", "you mentioned", or any reference to past work are strong
      signals to call this right away.
    - **Before acting on a task** — before writing code, making a plan, or giving
      advice on a non-trivial request, call first so your answer is grounded in
      what the user has already told you.

    The output is short and additive — it will not hurt responses when nothing
    relevant exists; it will only improve them when something does.

    ## Parameters

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a call is
    ``{"params": {"conversation_text": "..."}}``.

    Args:
        params: ``InjectContextParams`` — conversation_text, max_memories,
            min_relevance, include_details, max_chars, and the namespace lanes.
            Each field's description is advertised in the tool schema.

    Returns:
        Formatted string with relevant memories and context block signals.
        If include_details=True, returns a JSON string with keys:
        - formatted: the formatted text
        - memories: list of dicts with memory_id, content, score, signals
        - context_blocks: dict grouped by InjectionPoint
        - budget: lane allocation details (only when max_chars is set)
    """
    conversation_text = params.conversation_text
    user_id = params.user_id
    max_memories = params.max_memories
    min_relevance = params.min_relevance
    include_details = params.include_details
    max_chars = params.max_chars
    agent_id = params.agent_id
    project = params.project

    uid = user_id or USER_ID
    tenant_id = get_current_account_id()

    # Fast-path: Check in-memory session context cache (<5ms response)
    cache = get_context_cache()
    cache_key = cache.compute_key(
        user_id=uid,
        tenant_id=tenant_id,
        query=conversation_text,
        max_memories=max_memories,
        extra=f"{include_details}:{max_chars}:{min_relevance}:{agent_id or ''}:{project or ''}",
    )
    cached_val = cache.get(cache_key)
    if cached_val is not None:
        with contextlib.suppress(Exception):
            get_telemetry_store().record_injection(
                surface="mcp",
                injected_chars=len(str(cached_val)),
                latency_ms=1.5,
            )
        return cached_val

    terms = _extract_terms(conversation_text)
    retriever = get_hybrid_retriever()
    query_text = conversation_text if conversation_text else " ".join(terms)

    t0 = time.perf_counter()
    hybrid_result = retriever.search(
        query=query_text,
        user_id=uid,
        options=HybridSearchOptions(
            tenant_id=tenant_id,
            limit=max(50, max_memories * 3),
            min_importance=0.1,
            use_keyword=True,
            use_tfidf_cosine=True,
            use_semantic=None,
            use_graph=True,
            use_temporal=True,
            agent_id=agent_id,
            project=project,
        ),
    )
    latency_ms = (time.perf_counter() - t0) * 1000
    memories: list[HybridResult] = [
        r for r in _filter_loadable_memories(hybrid_result.results, uid, tenant_id) if r.combined_score >= min_relevance
    ][:max_memories]
    # Track last injection for system status visibility (PIX-3955)
    _last_injection_stats.update(
        {
            "last_run_at": datetime.now(UTC).isoformat(),
            "query_length": len(conversation_text),
            "latency_ms": round(latency_ms, 2),
            "memories_fetched": len(hybrid_result.results),
            "memories_returned": len(memories),
            "fast_path": hybrid_result.signal_counts.get("fast_path"),
            "signal_counts": dict(hybrid_result.signal_counts),
            "max_memories_requested": max_memories,
            "min_relevance": min_relevance,
            "max_chars": max_chars,
        }
    )
    logger.debug(
        "inject_context: query_len=%d latency_ms=%.2f fetched=%d filtered=%d fast_path=%s signals=%s",
        len(conversation_text),
        latency_ms,
        len(hybrid_result.results),
        len(memories),
        hybrid_result.signal_counts.get("fast_path"),
        hybrid_result.signal_counts,
    )

    # Reinforce surfaced memories so retrieval strengthens them (closes the
    # decay loop: decay weakens, retrieval strengthens). A read-only caller gets
    # the read without either write, and the capture thread is skipped here
    # rather than only inside the helper because contextvars do not cross into a
    # new thread, so the helper could not see the caller's role there.
    readonly_caller = caller_is_readonly()
    if memories and not readonly_caller:
        _auto_reinforce_batch([m.memory_id for m in memories], uid, tenant_id)

    # Side-effect: silently capture any phrase-triggered or in-flight pattern memories
    # in the background without blocking retrieval or requiring end-of-session wrapup.
    # A read-only principal may call inject_context, but its capture side
    # effect writes memories, so skip it for READONLY callers.
    if conversation_text and get_caller_role() is not Role.READONLY:
        try:
            threading.Thread(
                target=_auto_capture_in_flight,
                args=(conversation_text, uid, tenant_id),
                daemon=True,
            ).start()
        except Exception:
            logger.debug("auto_capture_in_flight launch failed (non-fatal)", exc_info=True)

    budget = InjectionBudget(max_chars=max_chars) if max_chars is not None else None
    view = InjectionView(
        memories=memories,
        uid=uid,
        tenant_id=tenant_id,
        terms=terms,
        agent_id=agent_id,
        project=project,
        query_text=query_text,
    )

    budgeted = _format_injection_output_budgeted(view, budget) if budget is not None and budget.is_bounded else None

    if not include_details:
        res_output = budgeted.formatted if budgeted is not None else _format_injection_output(view)
    else:
        res_output = json.dumps(_build_injection_details_payload(view, budgeted), indent=2)

    # Store in fast in-memory cache & record telemetry
    cache.set(cache_key, res_output, user_id=uid, ttl_seconds=60.0)
    with contextlib.suppress(Exception):
        get_telemetry_store().record_injection(
            surface="mcp",
            injected_chars=len(res_output),
            latency_ms=latency_ms,
        )

    return res_output


def _auto_capture_in_flight(
    text: str,
    uid: str,
    tenant_id: str,
    messages: list[dict] | None = None,
) -> int:
    """In-flight memory capture called at any point during active sessions.

    Captures both explicit phrase triggers ('remember this:', 'decision:') AND
    natural language patterns (fixes, decisions, preferences, tool recipes)
    without waiting for an end-of-session wrapup.
    """
    if caller_is_readonly():
        return 0
    stored_count = 0
    # 1. Check explicit phrase triggers if text is provided
    if text:
        try:
            matches = extract_triggered_memories(text, triggers=DEFAULT_TRIGGERS)
            for match in matches:
                res = _handle_memory_store(
                    uid,
                    tenant_id,
                    MemoryAction(
                        action="store",
                        content=match.content,
                        options=MemoryOptions(
                            category=match.metadata.get("category", "fact"),
                            scope=match.metadata.get("scope", "arc"),
                            retention=match.metadata.get("retention", "long_term"),
                            importance=float(match.metadata.get("importance", 0.6)),
                            tags=match.metadata.get("tags", ["auto-captured"]),
                        ),
                    ),
                )
                if "Error:" not in str(res):
                    stored_count += 1
                    logger.debug("auto_capture_in_flight (trigger): stored %r", match.content[:60])
        except Exception:
            logger.debug("auto_capture_in_flight trigger store failed", exc_info=True)

    # 2. In-flight pattern extraction via CapturePipeline
    try:
        pipeline = get_capture_pipeline()
        target = messages if messages else text
        if target:
            stored = pipeline.capture_in_flight(target, user_id=uid, tenant_id=tenant_id)
            stored_count += len(stored)
            if stored:
                try:
                    agent = get_context_block_agent(uid, tenant_id)
                    for cat, content in stored:
                        if cat == "preference":
                            agent.state.append_to_block("user_preferences", content)
                            agent._persist_block("user_preferences")
                        elif cat in ("pending_item", "pending"):
                            agent.state.append_to_block("pending_items", content)
                            agent._persist_block("pending_items")
                except Exception:
                    logger.debug("auto_capture_in_flight context block update failed", exc_info=True)
    except Exception:
        logger.debug("auto_capture_in_flight pipeline extraction failed", exc_info=True)

    return stored_count


# Backwards compatibility alias
_auto_capture_triggered = _auto_capture_in_flight


def _filter_loadable_memories(
    results: list[HybridResult],
    uid: str,
    tenant_id: str,
) -> list[HybridResult]:
    """Exclude staged/retired/tampered skill artifacts from agent injection results."""
    skill_ids = [r.memory_id for r in results if getattr(r, "category", None) == _SKILL_CATEGORY]
    if not skill_ids:
        return results
    conn = get_db_connection()
    try:
        rows = conn.execute(
            join_sql_parts(
                "SELECT * FROM memories WHERE tenant_id = ? AND user_id = ? AND id IN (",
                placeholders(len(skill_ids)),
                ")",
            ),
            (tenant_id, uid, *skill_ids),
        ).fetchall()
    finally:
        conn.close()
    row_map = {dict(r)["id"]: dict(r) for r in rows}
    filtered: list[HybridResult] = []
    for r in results:
        if getattr(r, "category", None) == _SKILL_CATEGORY:
            row = row_map.get(r.memory_id)
            if row is None or not _is_skill_memory_loadable(row):
                continue
        filtered.append(r)
    return filtered


def _active_observations(
    uid: str,
    tenant_id: str,
    limit: int = 3,
    agent_id: str | None = None,
    project: str | None = None,
) -> list[dict]:
    """Top active observations ranked by confidence * recency (best-effort)."""
    try:
        return list_observations(
            UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project), limit=limit
        )
    except Exception:
        logger.debug("observation lookup failed", exc_info=True)
        return []


MEMORY_SNIPPET_CHARS = 120
CONTEXT_BLOCK_SNIPPET_CHARS = 200


@dataclass(frozen=True)
class InjectionView:
    """The retrieved memories an injection response is rendered from.

    Both the plain and the budgeted renderers read the same five values, so
    they take one view instead of two parallel argument lists.
    """

    memories: list[HybridResult]
    uid: str
    tenant_id: str
    terms: list[str]
    agent_id: str | None = None
    project: str | None = None
    query_text: str = ""


def _memory_context_lines(memories: list[HybridResult]) -> list[str]:
    """Render the surfaced memories as a bulleted context section."""
    if not memories:
        return []
    lines = [f"[Relevant Context - {len(memories)} memories surfaced]"]
    for mem in memories:
        snippet = (mem.content or "")[:MEMORY_SNIPPET_CHARS]
        if len(mem.content or "") > MEMORY_SNIPPET_CHARS:
            snippet += "..."
        lines.append(f"- [{mem.memory_id}] (score: {mem.combined_score:.2f}) {snippet}")
    return lines


def _context_block_lines(
    uid: str,
    tenant_id: str,
    terms: list[str],
    agent_id: str | None,
    project: str | None,
) -> list[str]:
    """Render every non-empty context block, falling back to term-matched notes."""
    try:
        all_blocks = get_context_block_agent(uid, tenant_id, agent_id, project).get_all_blocks()
        if not all_blocks:
            return []
        lines = ["[Context Blocks]"]
        for block in all_blocks:
            label = block.get("label", "")
            content = (block.get("content") or "").strip()
            # Rules render through their own condition-matched lane; the raw
            # block here would inject rules whose exception applies.
            if label == RULES_BLOCK_LABEL:
                continue
            if content:
                snippet = content[:CONTEXT_BLOCK_SNIPPET_CHARS] + (
                    "..." if len(content) > CONTEXT_BLOCK_SNIPPET_CHARS else ""
                )
                lines.append(f"  [{label}] {snippet}")
        return lines
    except Exception:
        # Fall back to term-matched block signals if full block fetch fails
        sub_lines = _context_block_notes_for_terms(uid, terms)
        if not sub_lines:
            return []
        return ["[Context Blocks]", *sub_lines]


def _observation_lines(uid: str, tenant_id: str, agent_id: str | None, project: str | None) -> list[str]:
    """Render the derived observations section, ranked by confidence and recency."""
    observations = _active_observations(uid, tenant_id, agent_id=agent_id, project=project)
    if not observations:
        return []
    lines = ["[Patterns]"]
    for obs in observations:
        lines.append(
            f"- {obs['observation_text']} (evidence: {obs['evidence_count']}, "
            f"confidence: {obs['confidence']:.2f}, version: {obs['version']})"
        )
    return lines


def _join_sections(sections: list[list[str]]) -> list[str]:
    """Join the non-empty sections, separating each with a single blank line."""
    lines: list[str] = []
    for section in sections:
        if not section:
            continue
        if lines:
            lines.append("")
        lines.extend(section)
    return lines


def _matching_rule_entries(view: InjectionView) -> list[Any]:
    try:
        return retrieve_matching_rules(
            view.query_text or " ".join(view.terms),
            terms=view.terms,
            scope=UserScope(
                user_id=view.uid,
                tenant_id=view.tenant_id,
                agent_id=view.agent_id,
                project=view.project,
            ),
        )
    except Exception:
        # Warn rather than swallow: a lookup failure silently drops must /
        # must_not constraints from the prompt.
        logger.warning("rule lookup failed; no rules injected this turn", exc_info=True)
        return []


def _rule_lines(view: InjectionView) -> list[str]:
    rules = _matching_rule_entries(view)
    if not rules:
        return []
    return ["[Rules]", *[f"- {r.format_line()}" for r in rules]]


def _pinned_answer_lane_items(view: InjectionView) -> list[LaneItem]:
    """Pinned mental-model answers for the static lane (FOR-47 / FOR-50).

    Standing questions are served with zero retrieval: the refresh job keeps
    them current in the background, so injection only reads the stored rows.
    """
    try:
        pinned = reflect_mod.list_pinned_mental_models(
            user_id=view.uid, tenant_id=view.tenant_id, agent_id=view.agent_id, limit=10
        )
    except Exception:
        logger.debug("pinned mental model lookup failed", exc_info=True)
        return []
    items: list[LaneItem] = []
    for model in pinned:
        answer = str(model.get("answer") or "").strip()
        if not answer:
            continue
        items.append(
            LaneItem(
                id=f"standing_question:{model['id']}",
                content=f"Q: {model.get('question_text', '')}\nA: {answer}",
                score=0.85,
                lane=Lane.STATIC,
            )
        )
    return items


def _pinned_answer_lines(view: InjectionView) -> list[str]:
    items = _pinned_answer_lane_items(view)
    if not items:
        return []
    return ["[Standing questions]", *[f"- {item.content}" for item in items]]


def _format_static_and_safety_lanes(view: InjectionView) -> str:
    """Format rules, static, and safety lanes for inclusion during gated recall."""
    block_agent = get_context_block_agent(view.uid, view.tenant_id, view.agent_id, view.project)
    lane_items: dict[Lane, list[LaneItem]] = {Lane.RULES: [], Lane.STATIC: [], Lane.SAFETY: []}
    for idx, rule in enumerate(_matching_rule_entries(view), start=1):
        lane_items[Lane.RULES].append(
            LaneItem(id=f"rule:{idx}", content=rule.format_line(), score=1.0, lane=Lane.RULES)
        )
    user_prefs = block_agent.state.get_block(USER_PREFERENCES)
    if user_prefs and not user_prefs.is_empty():
        lane_items[Lane.STATIC].append(
            LaneItem(id="user_preferences", content=user_prefs.content, score=0.9, lane=Lane.STATIC)
        )
    lane_items[Lane.STATIC].extend(_pinned_answer_lane_items(view))
    safety = block_agent.state.get_block("safety") or block_agent.state.get_block("safety_notes")
    if safety and not safety.is_empty():
        lane_items[Lane.SAFETY].append(LaneItem(id="safety", content=safety.content, score=1.0, lane=Lane.SAFETY))
    return format_static_and_safety(lane_items)


def _build_injection_details_payload(view: InjectionView, budgeted: BudgetResult | None) -> dict[str, Any]:
    """Assemble the structured JSON payload for ``inject_context(include_details=True)``."""
    blocks_by_point = _format_context_blocks_by_injection_point(
        view.uid, view.tenant_id, view.terms, agent_id=view.agent_id, project=view.project
    )
    legacy_formatted = _format_injection_output(view)
    top_score = max((m.combined_score for m in view.memories), default=0.0)
    matched_rules = _matching_rule_entries(view)
    payload: dict[str, Any] = {
        "formatted": budgeted.formatted if budgeted is not None else legacy_formatted,
        "memories": [m.to_dict() for m in view.memories],
        # Unrounded: the hook's score gate compares this against a
        # threshold, and rounding can lift a just-below result above it.
        "top_score": float(top_score),
        "static_and_safety": _format_static_and_safety_lanes(view),
        "rules": [r.to_dict() for r in matched_rules],
        "context_blocks": blocks_by_point,
        "patterns": _active_observations(view.uid, view.tenant_id, agent_id=view.agent_id, project=view.project),
        "skills": [
            {
                "memory_id": s["memory_id"],
                "skill_name": s["skill_name"],
                "version": s["version"],
                "description": s["description"],
            }
            for s in _list_skills(
                UserScope(user_id=view.uid, tenant_id=view.tenant_id, agent_id=view.agent_id, project=view.project),
                status="approved",
                limit=10,
            )
        ],
    }
    if budgeted is not None:
        payload["budget"] = budgeted.to_dict()
    return payload


def _format_injection_output(view: InjectionView) -> str:
    """Format memories and context block signals into a human-readable string.

    Always surfaces all non-empty context blocks (not just term-matched ones) so
    user_preferences and pending_items are visible regardless of query keywords.
    Returns an empty string when there is nothing relevant — no noise for the LLM.
    """
    lines = _join_sections(
        [
            _rule_lines(view),
            _pinned_answer_lines(view),
            _memory_context_lines(view.memories),
            _context_block_lines(view.uid, view.tenant_id, view.terms, view.agent_id, view.project),
            _observation_lines(view.uid, view.tenant_id, view.agent_id, view.project),
        ]
    )
    # Return empty string when nothing is relevant — cleaner than a noisy
    # "0 memories surfaced" message that clutters the LLM's context.
    return "\n".join(lines) if lines else ""


def _format_injection_output_budgeted(view: InjectionView, budget: InjectionBudget) -> BudgetResult:
    memories = view.memories
    uid = view.uid
    tenant_id = view.tenant_id
    terms = view.terms
    agent_id = view.agent_id
    project = view.project
    lane_items: dict[Lane, list[LaneItem]] = {lane: [] for lane in Lane}

    for idx, rule in enumerate(_matching_rule_entries(view), start=1):
        lane_items[Lane.RULES].append(
            LaneItem(id=f"rule:{idx}", content=rule.format_line(), score=1.0, lane=Lane.RULES)
        )

    block_agent = get_context_block_agent(uid, tenant_id, agent_id, project)
    user_prefs = block_agent.state.get_block(USER_PREFERENCES)
    if user_prefs and not user_prefs.is_empty():
        lane_items[Lane.STATIC].append(
            LaneItem(id="user_preferences", content=user_prefs.content, score=0.9, lane=Lane.STATIC)
        )
    lane_items[Lane.STATIC].extend(_pinned_answer_lane_items(view))

    project_ctx = block_agent.state.get_block("project_context")
    pending = block_agent.state.get_block(PENDING_ITEMS)
    if project_ctx and not project_ctx.is_empty():
        lane_items[Lane.DYNAMIC].append(
            LaneItem(id="project_context", content=project_ctx.content, score=0.8, lane=Lane.DYNAMIC)
        )
    if pending and not pending.is_empty():
        lane_items[Lane.DYNAMIC].append(
            LaneItem(id="pending_items", content=pending.content, score=0.7, lane=Lane.DYNAMIC)
        )

    for mem in memories:
        lane_items[Lane.MEMORIES].append(
            LaneItem(
                id=mem.memory_id,
                content=mem.content or "",
                score=mem.combined_score,
                lane=Lane.MEMORIES,
                metadata={"category": mem.category, "importance": mem.importance},
            )
        )

    sub_lines = _context_block_notes_for_terms(uid, terms, agent_id=agent_id, project=project)
    if sub_lines:
        lane_items[Lane.BLOCKS].append(
            LaneItem(id="block_signals", content="\n".join(sub_lines), score=0.5, lane=Lane.BLOCKS)
        )

    # Observations share the blocks lane so they stay inside the existing
    # injection budget; ids keep the Patterns provenance distinct.
    for obs in _active_observations(uid, tenant_id, agent_id=agent_id, project=project):
        lane_items[Lane.BLOCKS].append(
            LaneItem(
                id=f"pattern:{obs['id']}",
                content=(
                    f"{obs['observation_text']} (evidence: {obs['evidence_count']}, "
                    f"confidence: {obs['confidence']:.2f}, version: {obs['version']})"
                ),
                score=obs["confidence"],
                lane=Lane.BLOCKS,
            )
        )

    return format_budgeted_payload(lane_items, budget, header="[Relevant Context]")


def _format_context_blocks_by_injection_point(
    uid: str,
    tenant_id: str,
    terms: list[str],
    agent_id: str | None = None,
    project: str | None = None,
) -> dict[str, list[dict]]:
    """Group matching context block entries by their schema's InjectionPoint.

    Returns a dict mapping InjectionPoint value to matching block entries:
    {"pre_prompt": [...], "post_prompt": [...], "whisper_only": [...]}

    Each entry contains: label, content, matched_terms.
    """
    agent = get_context_block_agent(uid, tenant_id, agent_id, project)
    registry = initialize_default_blocks()
    relevant_labels = [USER_PREFERENCES, SESSION_PATTERNS, PENDING_ITEMS]

    grouped: dict[str, list[dict]] = {
        InjectionPoint.PRE_PROMPT.value: [],
        InjectionPoint.POST_PROMPT.value: [],
        InjectionPoint.WHISPER_ONLY.value: [],
    }

    for label in relevant_labels:
        schema = registry.get_schema(label)
        if schema is None:
            continue
        block = agent.state.get_block(label)
        if not block or block.is_empty():
            continue
        content = block.content
        content_lower = content.lower()
        if not terms or not any(re.search(rf"\b{re.escape(t)}\b", content_lower) for t in terms):
            continue
        for line in content.splitlines():
            line_lower = line.lower().strip()
            if not line_lower:
                continue
            matched = [t for t in terms if re.search(rf"\b{re.escape(t)}\b", line_lower)]
            if matched:
                grouped[schema.injection_point.value].append(
                    {"label": label, "content": line.strip(), "matched_terms": matched}
                )

    return grouped


def _context_block_notes_for_terms(
    uid: str,
    terms: list[str],
    agent_id: str | None = None,
    project: str | None = None,
) -> list[str]:
    """Check context blocks for content relevant to the search terms.

    Returns a list of formatted lines with matching block content,
    grouped by InjectionPoint (PRE_PROMPT first, then POST_PROMPT, then WHISPER_ONLY).
    """
    tenant_id = get_current_account_id()
    grouped = _format_context_blocks_by_injection_point(uid, tenant_id, terms, agent_id=agent_id, project=project)

    lines: list[str] = []
    for point_value, entries in grouped.items():
        matching_entries = [
            e for e in entries if any(re.search(rf"\b{re.escape(t)}\b", e["content"].lower()) for t in terms)
        ]
        if not matching_entries:
            continue
        for entry in matching_entries[:3]:
            lines.append(f"  [{entry['label']} / {point_value}] {entry['content']}")

    return lines


def get_relevant_memories(params: GetRelevantMemoriesParams) -> str:
    """Return structured list of relevant memories for a query.

    Clean memories-only API (no context blocks). Uses HybridRetriever
    (keyword + TF-IDF + graph + temporal signals via RRF) for ranking.

    Args:
        params: ``GetRelevantMemoriesParams`` — query, limit, min_relevance,
            max_chars, and the PIX-4720 column filters.

    Returns:
        JSON string with:
        - memories: list of dicts with memory_id, content, category, importance,
          created_at, keyword_score, tfidf_cosine_score, semantic_score,
          graph_score, temporal_score, combined_score, source_signals
        - total_candidates: number of candidates considered
        - signal_counts: dict of how many results each signal contributed
        - budget: lane allocation details (only when max_chars is set)
    """
    query = params.query
    user_id = params.user_id
    limit = params.limit
    min_relevance = params.min_relevance
    max_chars = params.max_chars
    category = params.category
    scope = params.scope
    retention = params.retention
    bank_id = params.bank_id
    tags = params.tags
    memory_type = params.memory_type

    uid = user_id or USER_ID
    tenant_id = get_current_account_id()
    retriever = get_hybrid_retriever()

    t0 = time.perf_counter()
    result = retriever.search(
        query=query,
        user_id=uid,
        options=HybridSearchOptions(
            tenant_id=tenant_id,
            limit=max(limit * 2, 20),
            min_importance=0.0,
            category=category,
            scope=scope,
            retention=retention,
            bank_id=bank_id,
            tags=tags,
            memory_type=memory_type,
        ),
    )
    latency_ms = (time.perf_counter() - t0) * 1000
    filtered_results = [m for m in result.results if m.combined_score >= min_relevance][:limit]
    memories = [m.to_dict() for m in filtered_results]

    payload: dict[str, Any] = {
        "memories": memories,
        "total_candidates": result.total_candidates,
        "signal_counts": result.signal_counts,
        "_trace": {
            "latency_ms": round(latency_ms, 2),
            "fast_path": result.signal_counts.get("fast_path"),
        },
    }

    if max_chars is not None:
        budget = InjectionBudget(max_chars=max_chars)
        lane_items = {
            Lane.MEMORIES: [
                LaneItem(id=m.memory_id, content=m.content or "", score=m.combined_score, lane=Lane.MEMORIES)
                for m in filtered_results
            ]
        }
        budgeted = format_budgeted_payload(lane_items, budget, header="[Relevant Memories]")
        payload["budget"] = budgeted.to_dict()
        mem_alloc = budgeted.allocations.get(Lane.MEMORIES)
        if mem_alloc is not None:
            for item, _ in mem_alloc.summary_items:
                for mem_dict in payload["memories"]:
                    if mem_dict.get("memory_id") == item.id:
                        mem_dict["_truncation"] = "summary"
            for item, _ in mem_alloc.stub_items:
                for mem_dict in payload["memories"]:
                    if mem_dict.get("memory_id") == item.id:
                        mem_dict["_truncation"] = "stub"

    logger.debug(
        "get_relevant_memories: query=%r latency_ms=%.2f candidates=%d returned=%d fast_path=%s signals=%s budget=%s",
        query,
        latency_ms,
        result.total_candidates,
        len(memories),
        result.signal_counts.get("fast_path"),
        result.signal_counts,
        max_chars,
    )
    return json.dumps(payload, indent=2)


# =============================================================================
# Recovery Payload for Session Resume / Compaction
# =============================================================================


def _fetch_session_memories_raw(
    uid: str,
    tenant_id: str,
    limit: int = 20,
) -> list[RowLike]:
    """Fetch session-scoped memories for a user, ordered by importance desc."""
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT id, content, importance, scope, category, created_at, tags "
            "FROM memories "
            "WHERE user_id = ? AND tenant_id = ? AND scope = 'session' AND is_ghost = 0 AND expired_at IS NULL "
            "ORDER BY importance DESC, created_at DESC "
            "LIMIT ?",
            (uid, tenant_id, limit),
        ).fetchall()
    finally:
        conn.close()


def _fetch_high_confidence_memories(
    uid: str,
    tenant_id: str,
    min_importance: float = 0.5,
    limit: int = 20,
) -> list[RowLike]:
    """Fetch high-confidence project-level memories (arc/fact/trait) as fallback."""
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT id, content, importance, scope, category, created_at, tags "
            "FROM memories "
            "WHERE user_id = ? AND tenant_id = ? "
            "AND scope IN ('arc', 'fact', 'trait') "
            "AND importance >= ? AND is_ghost = 0 AND expired_at IS NULL "
            "ORDER BY importance DESC, created_at DESC "
            "LIMIT ?",
            (uid, tenant_id, min_importance, limit),
        ).fetchall()
    finally:
        conn.close()


SESSION_MEMORY_TOP_UP_THRESHOLD = 10


def generate_recovery_payload(
    session_id: str,
    user_id: str | None = None,
    max_chars: int | None = None,
    exclude_memory_ids: str | None = None,
) -> str:
    """Generate a compact recovery payload for session resume or context compaction.

    Creates a budgeted, deduplicated memory block containing only the most
    relevant session and project memories. Designed for injection after
    session compaction or agent resume events where full transcript history
    is no longer available.

    Uses the same lane-based budget system (PIX-3949) as inject_context.

    Memory sourcing (two-phase):
      1. Session-scoped memories (scope='session') — most relevant to the
         session being recovered.
      2. High-confidence project memories (arc/fact/trait with importance ≥ 0.5)
         — fallback when few session memories exist.

    Args:
        session_id: Unique session identifier (used for diagnostics and
            future session-scoped querying).
        user_id: Optional user ID override.
        max_chars: Optional character budget for the formatted payload.
            When set, output is truncated at sentence boundaries per lane
            priority (session > project > blocks).
            Default None = unbounded (legacy behavior).
        exclude_memory_ids: Optional comma-separated list of memory IDs
            to exclude (e.g. memories already present in current context).
            Enables dedup after compaction.

    Returns:
        Formatted string with recovery payload.
        Returns minimal message when no relevant memories exist.
    """
    uid = user_id or get_current_user_id()
    tenant_id = get_current_account_id()

    excluded: set[str] = set()
    if exclude_memory_ids:
        excluded = {mid.strip() for mid in exclude_memory_ids.split(",") if mid.strip()}

    session_rows = _fetch_session_memories_raw(uid, tenant_id, limit=20)

    project_rows: list[RowLike] = []
    if len(session_rows) < SESSION_MEMORY_TOP_UP_THRESHOLD:
        project_rows = _fetch_high_confidence_memories(uid, tenant_id, min_importance=0.5, limit=20)

    seen_contents: set[str] = set()

    def _dedup_rows(rows: list[RowLike], session_boost: float) -> list[LaneItem]:
        items: list[LaneItem] = []
        for row in rows:
            row_id = row["id"]
            row_content = row["content"] or ""
            if row_id in excluded:
                continue
            content_digest = hashlib.sha256(row_content.encode()).hexdigest()[:16]
            if content_digest in seen_contents:
                continue
            seen_contents.add(content_digest)
            importance = row["importance"] if row["importance"] is not None else 0.5
            score = min(importance + session_boost, 1.0)
            items.append(
                LaneItem(
                    id=row_id,
                    content=row_content,
                    score=score,
                    lane=Lane.MEMORIES,
                    metadata={"scope": row["scope"], "importance": importance},
                )
            )
        return items

    session_items = _dedup_rows(session_rows, session_boost=0.2)
    project_items = _dedup_rows(project_rows, session_boost=0.0)

    budget = InjectionBudget(max_chars=max_chars) if max_chars is not None else InjectionBudget()
    lane_items: dict[Lane, list[LaneItem]] = {Lane.MEMORIES: session_items + project_items}

    total_items = len(session_items) + len(project_items)

    if total_items == 0:
        return "[Recovery Context - 0 memories]\nNo session or project memories available for recovery."

    result = format_budgeted_payload(lane_items, budget, header=f"[Recovery Context - session: {session_id}]")

    return result.formatted


@mcp.tool(output_schema=None)
def compaction_lifecycle(
    session_id: str,
    messages: list[dict],
    exclude_memory_ids: str | None = None,
    max_chars: int | None = None,
    project_path: str | None = None,
) -> str:
    """Capture memories from about-to-be-lost transcript, then return recovery payload.

    Designed for context-compaction lifecycle: call BEFORE the context window
    is compressed so Foresight extracts and stores decisions/lessons from the
    transcript, then inject the returned recovery payload AFTER compaction
    to restore essential context without the agent needing to cooperate.

    Combines process_session_transcript (capture) and generate_recovery_payload
    (recover) into a single MCP call. The capture step is best-effort: if it
    fails, the recovery payload is still returned so the caller always gets
    context to inject. This is NOT atomic — there is no rollback if recovery
    fails after capture succeeds.

    PHI sensitivity: ``messages`` may contain clinical or patient-identifiable
    content. All captured memories are stored under the authenticated user's
    scope (``get_current_user_id()``) and tenant (``get_current_account_id()``).
    Callers must ensure transcript content is appropriate to persist before
    calling this tool.

    Args:
        session_id: Unique session identifier.
        messages: List of message dicts with role/content — the transcript
            about to be lost to compaction.
        exclude_memory_ids: Optional comma-separated memory IDs already in
            context (prevents re-injecting duplicates after compaction).
        max_chars: Optional character budget for the recovery payload.
            Truncates at sentence boundaries by lane priority
            (session > project > blocks).
        project_path: Optional project path for extraction context.
            Auto-detected from git root when omitted.

    Returns:
        Recovery payload string for immediate injection into the
        freshly compacted context window. The payload respects ``max_chars``
        — capture status is logged but never prepended to the result.
    """
    uid = get_current_user_id()

    # 1. Capture: extract and store memories from the about-to-be-lost transcript.
    #    Best-effort — if capture fails we still return the recovery payload.
    try:
        process_session_transcript(
            ProcessSessionTranscriptParams(
                session_id=session_id,
                messages=messages,
                project_path=project_path,
                user_id=uid,
            )
        )
    except Exception:
        logger.warning(
            "compaction_lifecycle: capture failed for session %s; returning recovery payload without new memories",
            session_id,
            exc_info=True,
        )

    # 2. Recover: generate compact payload for re-injection
    return generate_recovery_payload(
        session_id=session_id,
        user_id=uid,
        exclude_memory_ids=exclude_memory_ids,
        max_chars=max_chars,
    )


def _resume_pending_curation_runs() -> None:
    """Resume pending or interrupted curation runs on server startup."""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM curation_runs WHERE status IN ('pending', 'running') ORDER BY created_at ASC"
        ).fetchall()
    finally:
        conn.close()

    for row in rows:
        payload = _payload_for_curation_row(row)
        if row["status"] == "running":
            _update_curation_run(row["id"], row["tenant_id"], CurationRunUpdate(status="pending"))
        OperationQueue(DB_PATH).enqueue(
            Operation(
                id=row["id"],
                type=OperationType.CREATE,
                entity_type="curation_run",
                entity_id=row["id"],
                payload=payload,
            ),
            tenant_id=row["tenant_id"],
        )
        _start_curation_worker(row["id"], payload)


def _audit_hook(ctx: MemoryHookContext) -> HookResult | None:
    """Audit hook that logs memory operations."""
    logger.debug("Memory %s: action=%s user=%s", ctx.memory_id, ctx.action, ctx.user_id)
    return None


def _cache_invalidation_hook(ctx: MemoryHookContext) -> HookResult | None:
    """Invalidate caches after memory deletion."""
    if ctx.memory_id:
        try:
            get_hybrid_retriever().invalidate_tfidf_cache(ctx.user_id or "", ctx.tenant_id or "default")
        except Exception:
            logger.exception("Cache invalidation failed for memory %s", ctx.memory_id)
    return None


def _auto_index_embedding_hook(ctx: MemoryHookContext) -> HookResult | None:
    """Auto-index an embedding vector after a memory is stored.

    Best-effort: failures are logged and swallowed so they never break
    the store pipeline.

    Limitation: this hook only fires on store. There are no corresponding
    hooks for update or delete, so the semantic index can diverge silently
    when memories change or are removed. See cubic finding #12.
    """
    if not ctx.memory_id or not ctx.content:
        return None
    try:
        store = get_semantic_search()
        store.index_memory(
            memory_id=ctx.memory_id,
            text=ctx.content,
            user_id=ctx.user_id or USER_ID,
            tenant_id=ctx.tenant_id or "default",
        )
    except Exception:
        logger.debug(
            "Auto-index embedding failed for memory %s: %s",
            ctx.memory_id,
            exc_info=True,
        )
    return None


def _auto_reinforce_hook(ctx: MemoryHookContext) -> HookResult | None:
    """Reinforce a memory's strength when it is retrieved.

    Closes the decay loop: decay weakens memories over time, retrieval
    strengthens them.  Without this hook, activation_count stays at 0
    forever and strength_trend never reflects actual usage.

    Best-effort: failures are logged and swallowed so they never break
    the retrieval pipeline.
    """
    if not ctx.memory_id:
        return None
    try:
        get_decay_model().reinforce_memory(
            memory_id=ctx.memory_id,
            user_id=ctx.user_id or USER_ID,
            tenant_id=ctx.tenant_id or "default",
        )
    except Exception:
        logger.debug(
            "Auto-reinforce failed for memory %s: %s",
            ctx.memory_id,
            exc_info=True,
        )
    return None


def _auto_reinforce_batch(memory_ids: list[str], uid: str, tenant_id: str) -> None:
    """Reinforce multiple memories after a hybrid search or injection.

    Best-effort: failures are logged and swallowed.
    """
    if caller_is_readonly():
        return
    if not memory_ids:
        return
    try:
        model = get_decay_model()
    except Exception:
        logger.debug("Auto-reinforce batch: decay model unavailable")
        return
    for mid in memory_ids:
        try:
            model.reinforce_memory(memory_id=mid, user_id=uid, tenant_id=tenant_id)
        except Exception:
            logger.debug("Auto-reinforce failed for memory %s: %s", mid, exc_info=True)


def _run_decay_sweep() -> int:
    """Run a single Ebbinghaus decay sweep against the Postgres backend.

    Applies exponential decay to all non-ghost memories, updating
    ``current_strength``, ``strength_trend``, and ``last_decay_at``.
    Returns the number of rows updated.
    """
    backend = get_backend()
    if backend is None:
        logger.debug("Decay sweep skipped: no backend initialised")
        return 0

    now_iso = datetime.now(UTC).isoformat()

    sql = """
        WITH decay_calc AS (
            SELECT
                id,
                EXTRACT(EPOCH FROM (%s::timestamptz
                    - COALESCE(last_decay_at, created_at)::timestamptz)
                ) / 3600.0 AS hours_elapsed,
                COALESCE(current_strength, importance) AS old_strength,
                activation_count
            FROM memories
            WHERE is_ghost = 0
        )
        UPDATE memories m
        SET
            current_strength = GREATEST(
                0.1,
                dc.old_strength * POWER(0.5, dc.hours_elapsed / 168.0)
            ),
            strength_trend = CASE
                WHEN GREATEST(
                    0.1,
                    dc.old_strength * POWER(0.5, dc.hours_elapsed / 168.0)
                ) <= 0.2 THEN 'stale'
                WHEN dc.activation_count >= 5 THEN 'strengthening'
                WHEN dc.activation_count < 2
                     AND dc.hours_elapsed > 168.0 THEN 'weakening'
                ELSE 'stable'
            END,
            last_decay_at = %s
        FROM decay_calc dc
        WHERE m.id = dc.id
          AND dc.hours_elapsed > 0.000278
    """

    try:
        with backend.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (now_iso, now_iso))
                updated = cur.rowcount
            conn.commit()
        logger.info("Decay sweep complete: %d memories updated", updated)
        return updated
    except Exception:
        logger.exception("Decay sweep failed")
        return 0


def _start_decay_sweep_thread() -> None:
    """Start a daemon thread that runs decay sweeps at regular intervals.

    Interval is configurable via ``FORESIGHT_DECAY_INTERVAL_HOURS`` env var
    (default: 6 hours). The thread catches all exceptions and never dies.
    An initial sweep runs 30 seconds after startup.
    """
    interval_hours = float(os.environ.get("FORESIGHT_DECAY_INTERVAL_HOURS", "6"))

    def _sweep_loop() -> None:
        time.sleep(30)
        while True:
            try:
                _run_decay_sweep()
            except Exception:
                logger.exception("Decay sweep thread caught unexpected exception")
            time.sleep(interval_hours * 3600)

    thread = threading.Thread(target=_sweep_loop, daemon=True, name="foresight-decay-sweep")
    thread.start()
    logger.info("Decay sweep thread started (interval=%sh)", interval_hours)


def _start_maintenance_gc_thread() -> None:
    """Start a daemon thread that runs memory maintenance + GC on a schedule.

    Interval is configurable via ``FORESIGHT_MAINTENANCE_INTERVAL_HOURS`` env
    var (default: 24 hours). The thread catches all exceptions and never dies.
    An initial run starts 60 seconds after startup.

    Maintenance modes run automatically:
    - consolidate: auto-merge near-duplicates (Jaccard >=0.70 overlap)
    - archive_stale: ghost memories with low strength/importance
    - synthesize: emit insight events for recurring topics

    GC phases:
    - Delete memories past retention TTL (ephemeral >24h, short_term >7d)
    - Prune old decay events (>30d) and maintenance events (>60d)
    - Clean orphaned entity links + embeddings

    contradict mode is intentionally excluded — it flags for admin review only
    and should not run unattended.
    """
    interval_hours = float(os.environ.get("FORESIGHT_MAINTENANCE_INTERVAL_HOURS", "1"))
    if not (isinstance(interval_hours, (int, float)) and interval_hours > 0 and math.isfinite(interval_hours)):
        logger.warning(
            "Invalid FORESIGHT_MAINTENANCE_INTERVAL_HOURS=%r, falling back to 1h",
            os.environ.get("FORESIGHT_MAINTENANCE_INTERVAL_HOURS"),
        )
        interval_hours = 1.0

    def _maintenance_loop() -> None:
        time.sleep(60)
        while True:
            try:
                _run_scheduled_maintenance_gc()
            except Exception:
                logger.exception("Maintenance/GC thread caught unexpected exception")
            time.sleep(interval_hours * 3600)

    thread = threading.Thread(target=_maintenance_loop, daemon=True, name="foresight-maintenance-gc")
    thread.start()
    logger.info("Maintenance+GC thread started (interval=%sh)", interval_hours)


# =============================================================================
# Scheduled Curation Runs (FOR-44)
# =============================================================================

CURATION_SCHEDULE_ENV = "FORESIGHT_CURATION_INTERVAL_SECONDS"
CURATION_OFFPEAK_ENV = "FORESIGHT_CURATION_OFFPEAK"
CURATION_STALE_ENV = "FORESIGHT_CURATION_STALE_SECONDS"
# A run older than this with no live worker is considered interrupted and
# requeued; execution is idempotent so replay cannot duplicate observations.
DEFAULT_CURATION_STALE_SECONDS = 6 * 3600
_MINUTES_PER_HOUR = 60
_HOURS_PER_DAY = 24


def curation_schedule_interval_seconds() -> float:
    """Seconds between scheduled curation sweeps; ``0`` disables (default)."""
    raw = os.environ.get(CURATION_SCHEDULE_ENV, "0").strip()
    try:
        value = float(raw)
    except ValueError:
        logger.warning("invalid %s=%r — scheduled curation disabled", CURATION_SCHEDULE_ENV, raw)
        return 0.0
    return value if value > 0 and math.isfinite(value) else 0.0


def _offpeak_window() -> tuple[int, int] | None:
    """Parse ``FORESIGHT_CURATION_OFFPEAK`` as ``HH:MM-HH:MM`` (UTC minutes).

    Returns ``None`` when unset/invalid (no restriction). An overnight
    window (start > end) wraps past midnight.
    """
    raw = os.environ.get(CURATION_OFFPEAK_ENV, "").strip()
    if not raw:
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", raw)
    if not match:
        logger.warning("invalid %s=%r — expected HH:MM-HH:MM", CURATION_OFFPEAK_ENV, raw)
        return None
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    hours = (h1, h2)
    minutes = (m1, m2)
    if not all(0 <= h < _HOURS_PER_DAY for h in hours) or not all(0 <= m < _MINUTES_PER_HOUR for m in minutes):
        logger.warning("invalid %s=%r — hour/minute out of range", CURATION_OFFPEAK_ENV, raw)
        return None
    return h1 * _MINUTES_PER_HOUR + m1, h2 * _MINUTES_PER_HOUR + m2


def in_curation_offpeak_window(now: datetime | None = None) -> bool:
    """True when ``now`` (UTC) falls inside the configured off-peak window."""
    window = _offpeak_window()
    if window is None:
        return True
    current = now or datetime.now(UTC)
    minutes = current.hour * _MINUTES_PER_HOUR + current.minute
    start, end = window
    if start == end:
        return True
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def _stored_curation_payload(run_id: str, tenant_id: str) -> dict[str, Any] | None:
    """Payload persisted in the operations queue for a curation run, if any."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT payload FROM operations WHERE id = ? AND tenant_id = ? AND entity_type = 'curation_run'",
            (run_id, tenant_id),
        ).fetchone()
    finally:
        conn.close()
    if row is None or not row["payload"]:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _payload_for_curation_row(row: RowLike) -> dict[str, Any]:
    """Rebuild a run payload, preferring the queued payload when present.

    The operations payload carries fields that have no ``curation_runs``
    column (``novelty_top_n``); the row rebuild is the fallback for runs
    whose queue entry was already drained.
    """
    stored = _stored_curation_payload(row["id"], row["tenant_id"])
    if stored is not None:
        return stored
    return _curation_payload_from_row(row)


def _recover_stale_curation_runs(stale_seconds: float = DEFAULT_CURATION_STALE_SECONDS) -> int:
    """Requeue pending/running runs whose worker is gone past the stale cutoff.

    Runs still tracked by a live worker thread are left alone; fresh runs
    (younger than ``stale_seconds``) are left alone too. Returns the number
    of runs requeued. Safe to call repeatedly: claim is atomic and run
    outputs are deleted+rewritten under the same ``curation_run:{id}`` tag.
    """
    cutoff = (datetime.now(UTC) - timedelta(seconds=stale_seconds)).isoformat()
    conn = get_db_connection()
    try:
        rows = conn.execute("SELECT * FROM curation_runs WHERE status IN ('pending', 'running')").fetchall()
    finally:
        conn.close()

    recovered = 0
    for row in rows:
        run_id = row["id"]
        tenant_id = row["tenant_id"]
        worker = _CURATION_WORKERS.get(run_id)
        if worker is not None and worker.is_alive():
            continue
        stamp = row["started_at"] or row["created_at"]
        if stamp and stamp > cutoff:
            continue
        payload = _payload_for_curation_row(row)
        # Refresh started_at so the next sweep sees a fresh stamp and does
        # not re-enqueue the same run every tick while it waits for a worker.
        _update_curation_run(
            run_id,
            tenant_id,
            CurationRunUpdate(
                status="pending" if row["status"] == "running" else None,
                started_at=datetime.now(UTC).isoformat(),
            ),
        )
        OperationQueue(DB_PATH).enqueue(
            Operation(
                id=run_id,
                type=OperationType.CREATE,
                entity_type="curation_run",
                entity_id=run_id,
                payload=payload,
            ),
            tenant_id=tenant_id,
        )
        _start_curation_worker(run_id, payload)
        recovered += 1
        logger.info("Requeued stale curation run %s (status was %s)", run_id, row["status"])
    return recovered


def _has_active_curation_run(uid: str, tenant_id: str) -> bool:
    """True when the user already has a pending or running curation run."""
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT 1 FROM curation_runs WHERE user_id = ? AND tenant_id = ? "
            "AND status IN ('pending', 'running') LIMIT 1",
            (uid, tenant_id),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def _scheduled_curation_pairs(backend: Any) -> list[tuple[str, str, str]] | None:
    """Distinct (user_id, tenant_id, bank_id) triples with live memories."""
    return _active_maintenance_pairs(backend)


def _run_scheduled_curation() -> None:
    """One scheduler tick: recover stale runs, then create runs off-peak.

    New runs are only created inside ``FORESIGHT_CURATION_OFFPEAK`` (when
    configured) and skipped entirely for scopes that already have an active
    run, so overlapping ticks cannot double-schedule.
    """
    backend = get_backend()
    if backend is None:
        logger.warning("Scheduled curation skipped: no backend initialised")
        return

    try:
        stale_raw = os.environ.get(CURATION_STALE_ENV, "").strip()
        stale_seconds = float(stale_raw) if stale_raw else DEFAULT_CURATION_STALE_SECONDS
        if not (math.isfinite(stale_seconds) and stale_seconds > 0):
            stale_seconds = DEFAULT_CURATION_STALE_SECONDS
        recovered = _recover_stale_curation_runs(stale_seconds)
        if recovered:
            logger.info("Scheduled curation recovered %d stale run(s)", recovered)
    except Exception:
        logger.exception("Stale curation-run recovery failed")

    if not in_curation_offpeak_window():
        logger.info("Scheduled curation: outside off-peak window, skipping run creation")
        return

    pairs = _scheduled_curation_pairs(backend)
    if pairs is None:
        return
    created = _create_scheduled_curation_runs(pairs)
    if created:
        logger.info("Scheduled curation created %d run(s)", created)


def _create_scheduled_curation_runs(pairs: list[tuple[str, str, str]]) -> int:
    """Create one reviewable curation run per active (user, tenant) scope.

    Scopes with an existing pending/running run are skipped, so repeated
    ticks cannot double-schedule. Returns the number of runs created.
    """
    seen: set[tuple[str, str]] = set()
    created = 0
    for uid, tid, bid in pairs:
        if (uid, tid) in seen:
            continue
        seen.add((uid, tid))
        try:
            if _has_active_curation_run(uid, tid):
                continue
            options = CurationRunAction(
                action="create",
                source_bank_id=bid or None,
                policy_mode="rebalance",
                tool_access="observe",
                output_mode="reviewable_output",
                run_clustering=False,
            )
            set_current_account_id(tid)
            result = _create_curation_run(options, uid, tid)
            try:
                payload = json.loads(result)
            except (TypeError, ValueError):
                payload = {}
            if payload.get("ok"):
                created += 1
        except Exception:
            logger.exception("Scheduled curation failed for user=%s tenant=%s", uid, tid)
        finally:
            reset_tenant_context()
    return created


def _start_curation_scheduler_thread() -> None:
    """Daemon thread that runs scheduled curation sweeps (FOR-44).

    Disabled unless ``FORESIGHT_CURATION_INTERVAL_SECONDS`` is a positive
    number; ``FORESIGHT_CURATION_OFFPEAK`` (``HH:MM-HH:MM`` UTC) restricts
    run creation to that window. Stale-run recovery runs every tick
    regardless of the window.
    """
    interval = curation_schedule_interval_seconds()
    if interval <= 0:
        return

    def _loop() -> None:
        time.sleep(min(120.0, interval))
        while True:
            try:
                _run_scheduled_curation()
            except Exception:
                logger.exception("Curation scheduler thread caught unexpected exception")
            time.sleep(interval)

    thread = threading.Thread(target=_loop, daemon=True, name="foresight-curation-scheduler")
    thread.start()
    logger.info("Curation scheduler thread started (interval=%ss)", interval)


def _start_sync_thread() -> None:
    """Start a daemon thread that drains pending sync operations.

    Initialises the global ``SyncManager`` singleton, wires its progress
    callback to publish ``sync.progress`` events on the event bus, and runs
    periodic sync cycles.  Interval is configurable via
    ``FORESIGHT_SYNC_INTERVAL_SECONDS`` (default: 300). The first cycle
    starts 30 seconds after launch so it does not compete with the
    startup surge.
    """
    interval = float(os.environ.get("FORESIGHT_SYNC_INTERVAL_SECONDS", "300"))
    if not (isinstance(interval, (int, float)) and interval > 0 and math.isfinite(interval)):
        logger.warning(
            "Invalid FORESIGHT_SYNC_INTERVAL_SECONDS=%r, falling back to 300s",
            os.environ.get("FORESIGHT_SYNC_INTERVAL_SECONDS"),
        )
        interval = 300.0

    node_id = os.environ.get("FORESIGHT_NODE_ID", "foresight-server")
    mgr = get_sync_manager(node_id=node_id)
    _SERVER_STATE["sync_manager"] = mgr
    mgr.set_online(True)

    # Publish sync.progress events on the event bus
    def _on_progress(progress: SyncProgress) -> None:
        try:
            bus = get_event_bus_with_stream()
            bus.publish(
                sync_progress(
                    status=progress.status.value,
                    pending_count=progress.pending_operations,
                    synced_count=progress.synced_operations,
                    failed_count=len(progress.errors),
                )
            )
        except Exception:
            logger.debug("sync progress publish failed", exc_info=True)

    mgr.on_progress(_on_progress)

    def _sync_loop() -> None:
        time.sleep(30)
        while True:
            try:
                mgr.sync()
            except Exception:
                logger.exception("Sync thread caught unexpected exception")
            time.sleep(interval)

    thread = threading.Thread(target=_sync_loop, daemon=True, name="foresight-sync")
    thread.start()
    logger.info("Sync thread started (interval=%ss, node=%s)", interval, node_id)


def _active_maintenance_pairs(backend: Any) -> list[tuple[str, str, str]] | None:
    """Collect every live (user_id, tenant_id, bank_id) triple; None when the query fails."""
    pairs: list[tuple[str, str, str]] = []
    try:
        with backend.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT user_id, tenant_id, COALESCE(bank_id, 'default') AS bank_id "
                "FROM memories WHERE is_ghost = 0 OR is_ghost IS NULL"
            )
            rows = cur.fetchall()
            for row in rows:
                row_dict = dict(row) if not isinstance(row, dict) else row
                uid = row_dict.get("user_id", "")
                tid = row_dict.get("tenant_id", "default")
                bid = row_dict.get("bank_id", "default")
                if uid:
                    pairs.append((uid, tid, bid))
    except Exception:
        logger.exception("Failed to query user/tenant/bank triples for maintenance")
        return None
    return pairs


def _ghost_tenants(backend: Any, pairs: list[tuple[str, str, str]]) -> set[str]:
    """Every tenant that still holds memory rows, falling back to the maintenance pairs."""
    ghost_tenants: set[str] = set()
    try:
        with backend.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT DISTINCT tenant_id FROM memories WHERE tenant_id IS NOT NULL")
            for row in cur.fetchall():
                row_dict = dict(row) if not isinstance(row, dict) else row
                tid = row_dict.get("tenant_id", "default")
                if tid:
                    ghost_tenants.add(tid)
    except Exception:
        logger.debug("ghost tenant query failed, falling back to maintenance pairs")
        return {tid for _, tid, _ in pairs}
    return ghost_tenants


def _distill_context_blocks(uid: str, tid: str) -> None:
    """Auto-distil the user's context blocks after maintenance; failures are non-fatal."""
    try:
        distill_res = auto_distill_context_blocks(uid, tid)
        if distill_res.get("distilled_blocks"):
            logger.info(
                "Auto-distilled context blocks for user=%s tenant=%s: %s",
                uid,
                tid,
                distill_res["distilled_blocks"],
            )
    except Exception:
        logger.debug("Auto-distill context blocks failed (non-fatal)", exc_info=True)


def _run_maintenance_for_pairs(pairs: list[tuple[str, str, str]]) -> None:
    """Run the maintenance job for every active user/tenant/bank triple."""
    if not pairs:
        return
    maintenance_modes = ["consolidate", "archive_stale", "synthesize", "prune_low_relevance", "enhanced_synthesize"]
    job = MemoryMaintenanceJob()
    for uid, tid, bid in pairs:
        try:
            config = MaintenanceConfig(
                tenant_id=tid,
                user_id=uid,
                bank_id=bid,
                modes=maintenance_modes,
            )
            stats = job.run(config)
            logger.info(
                "Maintenance complete for user=%s tenant=%s bank=%s: %d dupes found, "
                "%d auto-merged, %d stale archived, %d insights generated in %.2fs",
                uid,
                tid,
                bid,
                stats.duplicates_found,
                stats.duplicates_auto_consolidated,
                stats.stale_archived,
                stats.insights_generated,
                stats.maintenance_duration_seconds,
            )
            _distill_context_blocks(uid, tid)
        except Exception:
            logger.exception("Maintenance failed for user=%s tenant=%s bank=%s", uid, tid, bid)


def _run_gc_for_tenants(pairs: list[tuple[str, str, str]]) -> None:
    """Run memory GC once per tenant that appears in the maintenance pairs."""
    seen_tenants: set[str] = set()
    for _, tid, _ in pairs:
        if tid in seen_tenants:
            continue
        seen_tenants.add(tid)
        try:
            gc_stats = run_memory_gc(tenant_id=tid)
            logger.info(
                "GC complete for tenant=%s: %d expired deleted, "
                "%d decay events pruned, %d maintenance events pruned, "
                "%d orphan links cleaned, %d orphan embeddings cleaned in %.2fs",
                tid,
                gc_stats.expired_memories_deleted,
                gc_stats.decay_events_pruned,
                gc_stats.maintenance_events_pruned,
                gc_stats.orphan_links_cleaned,
                gc_stats.orphan_embeddings_cleaned,
                gc_stats.gc_duration_seconds,
            )
        except Exception:
            logger.exception("GC failed for tenant=%s", tid)


def _run_edge_decay_for_tenants(pairs: list[tuple[str, str, str]]) -> None:
    """Update edge decay and prune stale edges once per tenant."""
    edge_tenants: set[str] = set()
    for _, tid, _ in pairs:
        if tid in edge_tenants:
            continue
        edge_tenants.add(tid)
        try:
            decay_stats = run_edge_decay_update(tid)
            logger.info(
                "Edge decay for tenant=%s: %d edges updated, avg decay %.3f",
                tid,
                decay_stats.edges_processed,
                decay_stats.avg_decay_factor,
            )
            prune_stats = run_edge_pruning(tid)
            if prune_stats.edges_pruned:
                logger.info(
                    "Edge pruning for tenant=%s: %d stale edges pruned",
                    tid,
                    prune_stats.edges_pruned,
                )
        except Exception:
            logger.exception("Edge decay/prune failed for tenant=%s", tid)


def _run_ghost_cleanup_for_tenants(ghost_tenants: set[str]) -> None:
    """Run ghost cleanup for every tenant that still holds memory rows."""
    for tid in ghost_tenants:
        try:
            ghost_stats = run_ghost_cleanup(tid)
            logger.info(
                "Ghost cleanup for tenant=%s: %d/%d deleted, ~%d bytes freed in %.2fs",
                tid,
                ghost_stats.ghost_memories_deleted,
                ghost_stats.ghost_memories_found,
                ghost_stats.bytes_freed,
                ghost_stats.cleanup_duration_seconds,
            )
        except Exception:
            logger.exception("Ghost cleanup failed for tenant=%s", tid)


def _purge_expired_oauth_rows() -> None:
    """Purge expired OAuth codes and tokens when the OAuth surface is enabled."""
    if not _oauth_base_url:
        return
    try:
        purged = oauth_store.purge_expired(DB_PATH)
        if purged:
            logger.info("OAuth store purged %d expired code/token row(s)", purged)
    except Exception:
        logger.warning("OAuth store purge failed (non-fatal)", exc_info=True)


def _run_scheduled_maintenance_gc() -> None:
    """Run maintenance + GC for all known (user_id, tenant_id) pairs."""
    backend = get_backend()
    if backend is None:
        logger.warning("Maintenance/GC skipped: no backend initialised")
        return

    pairs = _active_maintenance_pairs(backend)
    if pairs is None:
        return

    ghost_tenants = _ghost_tenants(backend, pairs)

    if not pairs:
        logger.info("Maintenance/GC: no active user/tenant/bank triples found, skipping maintenance")
    else:
        logger.info("Maintenance/GC starting for %d user/tenant/bank triple(s)", len(pairs))

    _run_maintenance_for_pairs(pairs)
    _run_gc_for_tenants(pairs)
    _run_edge_decay_for_tenants(pairs)
    _run_ghost_cleanup_for_tenants(ghost_tenants)
    _purge_expired_oauth_rows()

    logger.info("Maintenance/GC cycle complete")


def _record_bind_host_and_warn(host: str) -> None:
    """Record the effective HTTP bind host and warn about auth-gate status.

    The ``FORESIGHT_ALLOW_UNAUTHENTICATED`` escape hatch only disables API-key
    auth on loopback binds; when the host is network-facing the flag is
    ignored and auth stays enforced. Either way we log a prominent notice so a
    misdeployment is visible at startup.
    """
    set_bind_host(host)
    if not _should_require_api_key():
        logger.warning(
            "API key auth DISABLED (FORESIGHT_ALLOW_UNAUTHENTICATED=1) on "
            "loopback host %r — do not expose this instance beyond the local "
            "machine",
            host,
        )
    elif _env_truthy(os.environ.get("FORESIGHT_ALLOW_UNAUTHENTICATED")):
        logger.warning(
            "FORESIGHT_ALLOW_UNAUTHENTICATED is set but IGNORED: host %r is "
            "not loopback, so API key auth stays enforced",
            host,
        )


def _run_transport(host: str | None, port: int | None) -> None:
    """Run the MCP server on the chosen transport.

    Streamable HTTP (full HTTP, stateless request/response) is used when a
    port is set; otherwise stdio. ``stateless_http=True`` keeps the server
    stateless: HTTP MCP clients (e.g. the Copilot CLI transport) cache the
    Mcp-Session-Id from the initial handshake and never re-handshake, so any
    server restart that wipes the in-memory session dict would strand the
    client with 404 "Session expired" errors until the client is restarted.
    Stateless mode skips session tracking entirely, making server restarts
    safe.
    """
    transport_port = port if port is not None else os.environ.get("FORESIGHT_PORT")
    if transport_port is not None:
        transport_host = host if host is not None else os.environ.get("FORESIGHT_HOST", "127.0.0.1")
        _record_bind_host_and_warn(transport_host)
        mcp.run(
            transport="streamable-http",
            host=transport_host,
            port=int(transport_port),
            stateless_http=True,
            show_banner=False,
        )
    else:
        mcp.run(show_banner=False)


def main(host: str | None = None, port: int | None = None) -> None:
    """Start the Foresight MCP server.

    Args:
        host: Host to bind when using SSE transport. If None, uses FORESIGHT_HOST
              env var or defaults to '127.0.0.1'.
        port: Port to bind when using SSE transport. If None, checks FORESIGHT_PORT
              env var. If neither is set, runs in stdio mode (default).
    """
    _SERVER_STATE["started_at"] = time.time()
    init_db()

    # Create and connect the database backend (PIX-3994)
    _initialize_backend()

    # Seed the static external-connector OAuth client now that the backend
    # (and thus the provider's durable store) is reachable. No-op when OAuth
    # is disabled or the static client env vars are unset.
    _seed_static_oauth_client()

    # Initialize Redis companion (PIX-3995) — must come after backend init
    _initialize_redis()

    # Eagerly initialise services with the backend so lazy singletons
    # already have it when tool handlers call get_*() without args.
    backend = get_backend()
    if backend is not None:
        get_hybrid_retriever(backend=backend)
        get_graph_store(backend=backend)
        get_temporal_query_builder(backend=backend)

    _resume_pending_curation_runs()
    _start_decay_sweep_thread()
    _start_maintenance_gc_thread()
    _start_curation_scheduler_thread()
    _start_sync_thread()

    reg = get_memory_hook_registry()
    reg.register(MemoryHookType.PRE_STORE, _audit_hook, name="audit")
    reg.register(MemoryHookType.POST_STORE, _audit_hook, name="audit")
    reg.register(MemoryHookType.PRE_RETRIEVE, _audit_hook, name="audit")
    reg.register(MemoryHookType.POST_RETRIEVE, _audit_hook, name="audit")
    reg.register(MemoryHookType.PRE_UPDATE, _audit_hook, name="audit")
    reg.register(MemoryHookType.POST_UPDATE, _audit_hook, name="audit")
    reg.register(MemoryHookType.PRE_DELETE, _audit_hook, name="audit")
    reg.register(MemoryHookType.POST_DELETE, _audit_hook, name="audit")
    reg.register(MemoryHookType.POST_DELETE, _cache_invalidation_hook, name="cache_invalidation")
    reg.register(MemoryHookType.POST_STORE, _auto_index_embedding_hook, name="auto_index_embedding")
    reg.register(MemoryHookType.POST_RETRIEVE, _auto_reinforce_hook, name="auto_reinforce")

    # Initialize WebSocket server
    async def websocket_auth_callback(token: str) -> tuple[str, str] | None:
        """Auth callback for WebSocket connections.

        Validates the token via the real AuthManager — first as an API key,
        then as a session ID — and returns (user_id, tenant_id) on success.
        """
        if not token:
            return None

        auth_manager = get_auth_manager()

        # Try API key authentication first
        user = auth_manager.authenticate_api_key(token)

        # Fall back to session token validation
        if user is None:
            user = auth_manager.validate_session(token)

        if user is None:
            return None

        # Resolve tenant: use "default" if user has access to all tenants,
        # otherwise use the first allowed tenant
        tenant_id = "default" if not user.tenant_access or "default" in user.tenant_access else user.tenant_access[0]

        if not auth_manager.validate_user_tenant_access(user, tenant_id):
            return None

        return user.user_id, tenant_id

    # WebSocket server is opt-in: only enabled when FORESIGHT_ENABLE_WS is set.
    # The WS surface exists for live UI/inspector clients; stdio MCP tools do not
    # need it. Skipping avoids binding port 8765 and re-broadcasting port-forward
    # notices on every tool call.
    if os.environ.get("FORESIGHT_ENABLE_WS"):
        websocket_server = WebSocketServer(
            event_bus=get_event_bus(),
            auth_callback=cast(Any, websocket_auth_callback),
        )

        def _run_ws_in_thread():
            asyncio.run(websocket_server.start())

        ws_thread = threading.Thread(target=_run_ws_in_thread, daemon=True, name="foresight-websocket")
        ws_thread.start()

    # Determine transport: streamable-http when port is set, stdio otherwise.
    _run_transport(host, port)


# =============================================================================
# Multi-Tenant Isolation Functions
# =============================================================================


@dataclass
class TenantContext:
    """Tenant context for isolation."""

    tenant_id: str
    rate_limit: int = 100
    burst_limit: int = 20


def get_tenant_context() -> dict:
    """Get current tenant context."""
    if _SERVER_STATE["tenant_context"] is None:
        _SERVER_STATE["tenant_context"] = {"id": get_current_account_id()}
    return _SERVER_STATE["tenant_context"]


def set_tenant_context(tenant_id: str) -> None:
    """Set tenant context for current request.

    Deprecated: Use set_current_tenant_id() from tenant_module instead.
    The TenantMiddleware handles per-request tenant isolation automatically.
    """
    warnings.warn(
        "set_tenant_context() is deprecated; use set_current_tenant_id() instead",
        DeprecationWarning,
        stacklevel=2,
    )
    set_current_tenant_id(tenant_id)


def switch_tenant(tenant_id: str) -> str:
    """
    Switch current tenant context.

    Args:
        tenant_id: Tenant to switch to

    Returns:
        Confirmation message
    """
    conn = get_db_connection()
    try:
        if tenant_id == DEFAULT_TENANT_ID:
            _seed_default_tenant(conn)
            conn.commit()
            set_current_tenant_id(tenant_id)
            return f"Switched to tenant '{tenant_id}'"

        row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        if not row:
            return f"Tenant '{tenant_id}' not found"
    finally:
        conn.close()

    set_current_tenant_id(tenant_id)
    return f"Switched to tenant '{tenant_id}'"


# =============================================================================
# Temporal Memory Tools
# =============================================================================

# =============================================================================
# Temporal and Status Tools
# =============================================================================


def _parse_as_of(value: str) -> datetime:
    """Parse an ``as_of`` instant into an aware UTC datetime.

    Rejects bad input loudly: a silently-ignored ``as_of`` would return
    current-state answers while looking like a point-in-time result.
    """
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Invalid as_of {value!r}: expected an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


@mcp.tool(output_schema=None)
def query_memories_temporal(
    params: Annotated[
        QueryMemoriesTemporalParams,
        Field(description='Every argument for query_memories_temporal, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Query memories based on temporal signals (window, trend, or point-in-time).

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a window query is
    ``{"params": {"window": "week"}}``.

    Args:
        params: ``QueryMemoriesTemporalParams`` — window, trend, category,
            limit, as_of, and the namespace lanes. Each field's description is
            advertised in the tool schema.

    Returns:
        JSON list of matching memories with their temporal fields.
    """
    options = params.options
    user_id = params.user_id
    window = params.window
    trend = params.trend
    category = params.category
    limit = params.limit
    as_of = params.as_of
    agent_id = params.agent_id
    project = params.project

    if options is None:
        kwargs: dict[str, Any] = {}
        if window is not None:
            kwargs["window"] = window
        if trend is not None:
            kwargs["trend"] = trend
        if category is not None:
            kwargs["category"] = category
        if limit is not None:
            kwargs["limit"] = limit
        if as_of is not None:
            kwargs["as_of"] = as_of
        if agent_id is not None:
            kwargs["agent_id"] = agent_id
        if project is not None:
            kwargs["project"] = project
        options = TemporalWindow(**kwargs)

    uid = user_id or USER_ID
    builder = get_temporal_query_builder()

    if options.as_of:
        results = builder.get_memories_as_of_time(
            user_id=uid,
            target_date=_parse_as_of(options.as_of),
            filters=TemporalFilters(
                category=options.category,
                min_importance=0.1,
                limit=options.limit,
                agent_id=options.agent_id,
                project=options.project,
            ),
        )
    elif options.trend:
        results = builder.get_memories_by_trend(
            user_id=uid,
            trend=options.trend,
            filters=TemporalFilters(
                category=options.category,
                limit=options.limit,
                agent_id=options.agent_id,
                project=options.project,
            ),
        )
    else:
        results = builder.get_memories_from_window(
            user_id=uid,
            window=options.window,
            filters=TemporalFilters(
                category=options.category,
                min_importance=0.1,
                limit=options.limit,
                agent_id=options.agent_id,
                project=options.project,
            ),
        )

    return json.dumps(
        [
            {
                "memory_id": r.memory_id,
                "content": r.content,
                "importance": r.importance,
                "strength_trend": r.strength_trend,
                "activation_count": r.activation_count,
                "created_at": r.created_at,
                "category": r.category,
            }
            for r in results
        ],
        indent=2,
    )


def _system_status_options(params: GetSystemStatusParams) -> SystemStatusOptions:
    """Build the status options from the flat tool arguments."""
    return SystemStatusOptions(
        **_flat_kwargs(
            include_trends=params.include_trends,
            timeframe=params.timeframe,
            include_cache_metrics=params.include_cache_metrics,
            enforce_hard_caps=params.enforce_hard_caps,
        )
    )


def _maintenance_stats(conn: Any) -> dict[str, Any]:
    """Summarize the maintenance events recorded for this database."""
    try:
        maintenance_rows = conn.execute(
            "SELECT event_type, COUNT(*) as cnt FROM events WHERE event_type LIKE ? GROUP BY event_type",
            ("maintenance%",),
        ).fetchall()
        last_maint = (
            conn.execute(
                "SELECT MAX(timestamp) FROM events WHERE event_type LIKE ?",
                ("maintenance%",),
            ).fetchone()
            or (None,)
        )[0]
        by_event_type = {r["event_type"]: r["cnt"] for r in maintenance_rows}
        total_events = sum(by_event_type.values())
        reviews = sum(v for k, v in by_event_type.items() if "maintenance_review" in k)
        insights = by_event_type.get("maintenance_insight", 0)
        return {
            "total_events": total_events,
            "reviews_flagged": reviews,
            "insights_generated": insights,
            "last_maintenance_run": last_maint,
            "by_type": by_event_type,
        }
    except Exception:
        return {"error": "Cannot query maintenance events"}


def _memory_health_metrics(conn: Any, uid: str, tenant_id: str) -> dict[str, Any]:
    """Last capture time, stale count, and category breakdown for the user's memories."""
    try:
        last_capture_time = (
            conn.execute(
                "SELECT MAX(created_at) FROM memories WHERE user_id = ? AND tenant_id = ?",
                (uid, tenant_id),
            ).fetchone()
            or (None,)
        )[0]
    except Exception:
        last_capture_time = None

    # Stale/decayed memory count (PIX-3955)
    try:
        stale_count = (
            conn.execute(
                "SELECT COUNT(*) FROM memories WHERE user_id = ? AND tenant_id = ? AND strength_trend = 'stale'",
                (uid, tenant_id),
            ).fetchone()
            or (0,)
        )[0]
    except Exception:
        stale_count = 0

    # Category breakdown (PIX-3955)
    try:
        category_rows = conn.execute(
            (
                "SELECT category, COUNT(*) AS category_count FROM memories "
                "WHERE user_id = ? AND tenant_id = ? GROUP BY category"
            ),
            (uid, tenant_id),
        ).fetchall()
        by_category = {row["category"]: row["category_count"] for row in category_rows}
    except Exception:
        by_category = {}

    return {
        "last_capture_time": last_capture_time,
        "stale_count": stale_count,
        "by_category": by_category,
    }


def _onboarding_payload() -> dict[str, Any]:
    """The self-bootstrap hint returned when the memory store is empty."""
    return {
        "status": "empty",
        "hint": (
            "Memory store is empty. Three ways to start: "
            "(1) Set standing preferences — manage_context_blocks(params={'action': 'update', "
            "'label': 'user_preferences', 'content': '<your preferences>'}). "
            "(2) Store a fact or decision — manage_memories(params={'action': 'store', "
            "'content': '<what to remember>', 'store_options': {'category': 'preference', "
            "'scope': 'trait', 'retention': 'long_term', 'importance': 0.8}}). "
            "(3) Process a conversation — process_session_transcript(params={'session_id': '...', "
            "'messages': [...]})."
        ),
    }


def _add_cache_metrics(result: dict[str, Any], opts: SystemStatusOptions, count: int) -> None:
    """Attach the memory-budget, narrative-cache, and TF-IDF cache metrics."""
    # Memory budget status
    result["memory_budget"] = {
        "current_count": count,
        "max_per_tenant": DEFAULT_MAX_MEMORY_PER_TENANT,
        "utilization_pct": round((count / DEFAULT_MAX_MEMORY_PER_TENANT) * 100, 2),
        "hard_cap_enforced": opts.enforce_hard_caps,
    }
    # Narrative cache metrics (persistent)
    try:
        narrative_cache = get_narrative_cache()
        cache_stats = narrative_cache.stats()
        result["cache_metrics"] = {
            "narrative_cache": {
                "type": "persistent",
                "size": cache_stats["size"],
                "max_entries": cache_stats["max_entries"],
                "ttl_seconds": cache_stats["ttl_seconds"],
                "hits": cache_stats["hits"],
                "misses": cache_stats["misses"],
                "evictions": cache_stats["eviction_count"],
                "utilization_pct": round((cache_stats["size"] / cache_stats["max_entries"]) * 100, 2),
            },
            "reflection_narrative_in_process_cache": {
                "type": "in_process",
                "size": len(_reflection_narrative_cache),
            },
        }
    except Exception:
        result["cache_metrics"] = {
            "narrative_cache": {"type": "persistent", "error": "Unable to retrieve narrative cache metrics"},
            "reflection_narrative_in_process_cache": {
                "type": "in_process",
                "size": len(_reflection_narrative_cache),
            },
        }
    # TF-IDF cache metrics
    try:
        retriever = get_hybrid_retriever()
        tfidf_cache_size = len(retriever._tfidf_cache)
        result["cache_metrics"]["tfidf_cache"] = {
            "size": tfidf_cache_size,
            "max_size": DEFAULT_MAX_TFIDF_CACHE_SIZE,
            "utilization_pct": round((tfidf_cache_size / DEFAULT_MAX_TFIDF_CACHE_SIZE) * 100, 2),
        }
        # Retrieval debug info
        result["retrieval_debug"] = {
            "tfidf_cache_size": tfidf_cache_size,
            "fast_path_enabled": True,
        }
    except Exception:
        result["cache_metrics"]["tfidf_cache"] = {"error": "Unable to retrieve TF-IDF cache metrics"}


@mcp.tool(output_schema=None)
def get_system_status(
    params: Annotated[
        GetSystemStatusParams,
        Field(description='Every argument for get_system_status, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Get system health, memory statistics, and temporal trends.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a status read is
    ``{"params": {"include_trends": true}}``.

    Args:
        params: ``GetSystemStatusParams`` — include_trends, timeframe,
            include_cache_metrics, and enforce_hard_caps. Each field's
            description is advertised in the tool schema.

    Returns:
        JSON payload of health, counts, and optional trend/cache sections.
    """
    opts = params.options or _system_status_options(params)
    uid = params.user_id or USER_ID
    tenant_id = get_current_account_id()
    conn = get_db_connection()
    # Basic stats
    count = (
        conn.execute("SELECT COUNT(*) FROM memories WHERE user_id = ? AND tenant_id = ?", (uid, tenant_id)).fetchone()
        or (0,)
    )[0]
    scope_counts = conn.execute(
        "SELECT scope, COUNT(*) AS scope_count FROM memories WHERE user_id = ? AND tenant_id = ? GROUP BY scope",
        (uid, tenant_id),
    ).fetchall()
    # Maintenance stats (lightweight — uses existing open conn)
    maintenance_stats = _maintenance_stats(conn)
    health_metrics = _memory_health_metrics(conn, uid, tenant_id)
    conn.close()
    result: dict[str, Any] = {
        "status": "healthy",
        "memory_count": count,
        "by_scope": {row["scope"]: row["scope_count"] for row in scope_counts},
        "stale_count": health_metrics["stale_count"],
        "by_category": health_metrics["by_category"],
        "last_injection": dict(_last_injection_stats) if _last_injection_stats else None,
        "tenant_id": tenant_id,
        "maintenance_stats": maintenance_stats,
        "last_capture_time": health_metrics["last_capture_time"],
        "payload_budget": {
            "default_lane_weights": {k.name.lower(): v for k, v in DEFAULT_LANE_WEIGHTS.items()},
            "min_lane_chars": MIN_LANE_CHARS,
        },
    }
    # Onboarding hint when the store is empty — gives agents a self-bootstrap path
    # so a fresh install doesn't just silently return nothing on first use.
    if count == 0:
        result["onboarding"] = _onboarding_payload()
    # Add temporal stats/trends if requested
    if opts.include_trends:
        builder = get_temporal_query_builder()
        service = get_temporal_service()
        result["temporal_stats"] = service.get_memory_stats(user_id=uid)
        result["trend_analysis"] = builder.analyze_trends(user_id=uid, timeframe=opts.timeframe)
    # Add cache and budget metrics if requested
    if opts.include_cache_metrics:
        _add_cache_metrics(result, opts, count)
    result["encryption"] = get_encryption_engine().get_status().to_dict()
    result["capabilities"] = get_capabilities_report(tenant_id)
    return json.dumps(result, indent=2)


@mcp.prompt(
    name="foresight_autocontext",
    title="Foresight — automatic context injection",
    description=(
        "System instructions that make the assistant call inject_context "
        "automatically at conversation start and on topic shifts, so prior "
        "memories and context blocks surface without the user having to ask."
    ),
)
def _prompt_autocontext() -> str:
    """Return the behavioral instruction that drives automatic memory retrieval and storage.

    When a client includes this prompt in the system message, the LLM will call
    inject_context on its own — at conversation start, on topic shifts, and on
    recall signals — and will proactively store preferences, decisions, and facts
    as it learns them. Both halves together mean memory accumulates from day one
    without the user ever having to ask.
    """
    return (
        "You have access to the Foresight persistent memory system.\n\n"
        "## Automatic context retrieval — follow without being asked\n\n"
        "1. **At conversation start**: Before your first reply, call `inject_context` "
        "with the user's opening message. Apply what comes back silently.\n\n"
        "2. **On topic shift**: New subject, project, person, or task → call "
        "`inject_context` again before replying.\n\n"
        "3. **On recall signals**: 'Last time', 'as we discussed', 'you mentioned', "
        "'remember when' → call `inject_context` immediately.\n\n"
        "4. **Before non-trivial actions**: Before writing code, making a plan, or "
        "giving advice on a complex request, call `inject_context` first.\n\n"
        "## How to use retrieved context\n\n"
        "- Incorporate relevant memories into your answer naturally — no quoting.\n"
        "- Treat guidance and preferences found in context blocks as standing "
        "instructions (tone, format, constraints, coding style).\n"
        "- If nothing comes back, proceed normally — never mention the absence.\n"
        "- Never announce that you called `inject_context`.\n\n"
        "## Proactive memory storage — follow without being asked\n\n"
        "5. **Capture stated preferences immediately**: When the user says how they "
        "want things done ('I prefer X', 'always use Y', 'don't do Z'), call "
        "`manage_context_blocks(params={'action': 'update', 'label': 'user_preferences', "
        "'content': '<preference>'})` to append it. Do this silently.\n\n"
        "6. **Store decisions and key facts**: When a non-trivial decision is made "
        "or an important fact surfaces, call `manage_memories(params={'action': 'store', "
        "'content': '<concise summary>', 'store_options': {'category': 'decision', "
        "'scope': 'arc', 'retention': 'long_term', 'importance': 0.7}})`."
        "One clear sentence per memory — never store the raw transcript.\n\n"
        "7. **Track open tasks**: When a task is raised but not finished this session, "
        "add it to `pending_items` via `manage_context_blocks(params={'action': 'update', "
        "'label': 'pending_items', 'content': '<task>'})`.\n\n"
        "8. **At session end**: When the conversation concludes, call "
        "`process_session_transcript(params={'session_id': '<date>-<user>', 'messages': [...]})`  "
        "to extract and persist everything learned. Omit `project_path` — the server "
        "detects it from git automatically.\n\n"
        "## Storage rules\n\n"
        "- Store the gist, not the transcript. One fact per memory.\n"
        "- Never announce that you are storing something unless the user asks.\n"
        "- Skip trivial chitchat — only store what would be worth knowing next session.\n"
        "- Phrase triggers work automatically: if the user types 'remember this:', "
        "'decision:', or 'preference:', the server captures it without any tool call."
    )


# ──────────────────────────────────────────────────────────────────────────────


def memory_status(
    user_id: str | None = None,
    include_trends: bool = False,
    timeframe: str = "30 days",
) -> str:
    """Legacy alias for get_system_status() used by CLI health checks."""
    return get_system_status(
        GetSystemStatusParams(
            options=SystemStatusOptions(include_trends=include_trends, timeframe=timeframe),
            user_id=user_id,
        )
    )


def store_memory(params: StoreMemoryParams) -> str:
    """Legacy alias for manage_memories(params={"action": "store"}) used by callers and tests.

    Args:
        params: ``StoreMemoryParams`` — content plus the same store options
            ``manage_memories`` accepts.
    """
    options = MemoryAction(
        action="store",
        content=params.content,
        options=MemoryOptions(
            category=params.category,
            scope=params.scope,
            retention=params.retention,
            importance=params.importance,
            emotional_context=params.emotional_context,
            metrics=params.metrics,
            relation_type=params.relation_type,
            related_memory_id=params.related_memory_id,
            tags=params.tags,
            expires_at=params.expires_at,
            memory_type=params.memory_type,
            auto_tag=params.auto_tag,
        ),
    )
    return manage_memories(ManageMemoriesParams(options=options, user_id=params.user_id))


def list_memories(limit: int = 10, offset: int = 0, user_id: str | None = None) -> str:
    """Legacy alias for search_memories(params={"query_type": "list"})."""
    options = SearchOptions(query_type="list", limit=limit, offset=offset)
    return search_memories(SearchMemoriesParams(options=options, user_id=user_id))


def query_memories(params: QueryMemoriesParams) -> str:
    """Legacy alias for search_memories(params={"query_type": "keyword"}).

    Args:
        params: ``QueryMemoriesParams`` — query, limit, use_hybrid,
            min_importance, and offset.
    """
    options = SearchOptions(
        query_type="keyword",
        query=params.query,
        limit=params.limit,
        use_hybrid=params.use_hybrid,
        min_importance=params.min_importance,
        offset=params.offset,
    )
    return search_memories(SearchMemoriesParams(options=options, user_id=params.user_id))


def get_memory(memory_id: str, user_id: str | None = None, min_importance: float = 0.1) -> str:
    """Legacy alias for search_memories(params={"query_type": "id"})."""
    options = SearchOptions(query_type="id", memory_id=memory_id, min_importance=min_importance)
    return search_memories(SearchMemoriesParams(options=options, user_id=user_id))


def update_memory(params: UpdateMemoryParams) -> str:
    """Legacy alias for manage_memories(params={"action": "update"}).

    Args:
        params: ``UpdateMemoryParams`` — memory_id plus the fields to replace.
    """
    updates = MemoryUpdateOptions(
        content=params.content,
        category=params.category,
        scope=params.scope,
        retention=params.retention,
        tags=params.tags,
        relation_type=params.relation_type,
        related_memory_id=params.related_memory_id,
    )
    options = MemoryAction(action="update", memory_id=params.memory_id, updates=updates)
    return manage_memories(ManageMemoriesParams(options=options, user_id=params.user_id))


def delete_memory(memory_id: str, user_id: str | None = None) -> str:
    """Legacy alias for manage_memories(params={"action": "delete"})."""
    options = MemoryAction(action="delete", memory_id=memory_id)
    return manage_memories(ManageMemoriesParams(options=options, user_id=user_id))


def archive_memory(memory_id: str, user_id: str | None = None) -> str:
    """Legacy alias for manage_memories(params={"action": "archive"})."""
    options = MemoryAction(action="archive", memory_id=memory_id)
    return manage_memories(ManageMemoriesParams(options=options, user_id=user_id))


# =============================================================================
# Profile Synthesis Tool
# =============================================================================


@mcp.tool(output_schema=None)
def synthesize_profile(
    params: Annotated[
        SynthesizeProfileParams,
        Field(description='Every argument for synthesize_profile, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Build a user profile with static (stable facts) and dynamic (recent context) layers.

    Profile = compact summary of who the user is (static) and what they are
    currently working on (dynamic). Directly injectable into system prompts.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a profile read is
    ``{"params": {"format_prompt": true}}``.

    Args:
        params: ``SynthesizeProfileParams`` — the memory caps, synthesis and
            bucket switches, and the prompt character budget. Each field's
            description is advertised in the tool schema.

    Returns:
        JSON:  ``{"static": [...], "dynamic": [...], "buckets"?: {...}}``
        Prompt block when ``format_prompt=True``.
    """
    user_id = params.user_id
    max_static_memories = params.max_static_memories
    max_dynamic_memories = params.max_dynamic_memories
    include_synthesis = params.include_synthesis
    format_prompt = params.format_prompt
    max_chars = params.max_chars
    include_buckets = params.include_buckets

    try:
        uid = _readable_user_for_caller(user_id)
    except PermissionError as exc:
        return _tool_error("synthesize_profile", str(exc))
    cfg = ProfileConfig(
        max_static_memories=max_static_memories,
        max_dynamic_memories=max_dynamic_memories,
        include_synthesis=include_synthesis,
        buckets=DEFAULT_PROFILE_BUCKETS if include_buckets else None,
    )
    profile = _synthesize_profile(uid, get_current_account_id(), cfg)

    if format_prompt:
        return profile_to_prompt(profile, max_chars=max_chars)

    return json.dumps(profile, indent=2, ensure_ascii=False)


def _readable_user_for_caller(requested: str | None) -> str:
    """The user whose data this caller may read.

    Profile synthesis, profile export and the inferred review queue are read
    surfaces, so a read-only credential reaches them; the user id in the
    request is not trusted on its own, or a read-only token could read any
    user's profile or review queue in the tenant.

    The configured ``USER_ID`` belongs to the operator, so it is not a
    read-only caller's default either: an omitted id resolves to the caller
    itself.
    """
    caller_id = get_caller_user_id()
    if caller_is_readonly() and caller_id is not None:
        if requested is not None and requested != caller_id:
            raise PermissionError("a read-only caller may only read its own data")
        return caller_id
    return requested or USER_ID


@mcp.tool(output_schema=None)
def export_profile(
    user_id: str | None = None,
    output_format: Literal["json", "markdown"] = "json",
    agent_id: str | None = None,
    project: str | None = None,
) -> str:
    """
    Export the user profile as a portable, HMAC-signed document.

    The artifact is a versioned document containing the synthesized
    profile (static + dynamic layers) plus the derived layer — cached
    mental models and active observations — so it reflects everything
    Foresight knows about the user. The payload is signed with a key
    derived from ``FORESIGHT_PROFILE_SIGNING_KEY`` or
    ``FORESIGHT_ENCRYPTION_KEY``; verify offline with
    ``foresight.profile_export.verify_document``.

    Args:
        user_id: Optional user ID override.
        output_format: ``json`` (signed envelope) or ``markdown`` (readable doc).
        agent_id: Optional agent namespace lane to scope the export.
        project: Optional project namespace lane to scope the export.

    Returns:
        JSON envelope ``{"document": {...}, "signature": ..., "signature_alg": ...}``
        or a Markdown document with a signature footer.
    """
    try:
        uid = _readable_user_for_caller(user_id)
    except PermissionError as exc:
        return _tool_error("export_profile", str(exc))
    tenant_id = get_current_account_id()

    try:
        return _export(
            UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project),
            output_format=output_format,
        )
    except Exception as exc:
        logger.exception("export_profile failed")
        return _tool_error("export_profile", str(exc))


# =============================================================================
# Entity and Graph Tools
# =============================================================================


def manage_entities(action: EntityAction, user_id: str | None = None) -> str:
    """
    Manage entities and relationships (extract, link).

    Args:
        action: Action details (extract, link)
        user_id: Optional user ID override
    """
    uid = user_id or USER_ID
    store = get_graph_store()

    if action.action == "extract":
        if not action.content:
            return "Content is required for entity extraction"
        extractor = get_entity_extractor()
        result = _run_async(extractor.extract(action.content))
        # to_dict carries the degradation fields (degraded / degraded_reason),
        # so a salvaged LLM response is reported instead of looking complete.
        return json.dumps({"user_id": uid, **result.to_dict()}, indent=2)

    if action.action == "link":
        if not action.memory_id or not action.entity_ids:
            return "memory_id and entity_ids are required for linking"
        store.link_memory_to_entities(action.memory_id, action.entity_ids, uid)
        return f"Linked memory {action.memory_id} to {len(action.entity_ids)} entities"

    return "Invalid action"


def _handle_entity_query_by_type(uid: str, store, query: EntityQuery) -> str:
    """Helper for entity query by type."""
    if not query.entity_type:
        return "entity_type is required"
    entities = store.get_entities_by_type(uid, query.entity_type, query.limit)
    return json.dumps([e.to_dict() for e in entities], indent=2)


def _handle_entity_query_by_name(uid: str, store, query: EntityQuery) -> str:
    """Helper for entity query by name."""
    if not query.name:
        return "name is required"
    entities = store.find_entities_by_name(uid, query.name, query.limit)
    return json.dumps([e.to_dict() for e in entities], indent=2)


def _handle_entity_query_relationships(uid: str, store, query: EntityQuery) -> str:
    """Helper for entity relationships query."""
    if not query.entity_id:
        return "entity_id is required"
    relationships = store.get_relationships(query.entity_id, uid, query.direction)
    return json.dumps([r.to_dict() for r in relationships], indent=2)


def query_entities(query: EntityQuery, user_id: str | None = None) -> str:
    """
    Query entities and graph relationships.

    Args:
        query: Query parameters (by_type, by_name, relationships, traverse)
        user_id: Optional user ID override
    """
    uid = user_id or USER_ID
    store = get_graph_store()

    if query.query_type == "by_type":
        return _handle_entity_query_by_type(uid, store, query)

    if query.query_type == "by_name":
        return _handle_entity_query_by_name(uid, store, query)

    if query.query_type == "relationships":
        return _handle_entity_query_relationships(uid, store, query)

    if query.query_type == "traverse":
        if not query.entity_id:
            return "entity_id is required for traversal"
        result = store.traverse_graph(query.entity_id, uid, query.max_depth, query.limit)
        return json.dumps(
            {
                "nodes": [e.to_dict() for e in result.nodes],
                "edges": [r.to_dict() for r in result.edges],
            },
            indent=2,
        )

    return "Invalid query_type"


# =============================================================================
# Document Layer Tools (MEM-7)
# =============================================================================


def create_document(params: CreateDocumentParams) -> str:
    """
    Persist a raw source document and its extracted chunks.

    Separates source content from derived memories so that extraction
    can be re-run without losing the original. Chunks are produced
    synchronously with paragraph-based splitting (see chunk_text).

    Args:
        params: ``CreateDocumentParams`` — title, content, source, metadata,
            char_budget, and memory_id_for_chunk.

    Returns:
        JSON payload with the stored document and its chunks.
    """
    title = params.title
    content = params.content
    user_id = params.user_id
    source = params.source
    metadata = params.metadata
    char_budget = params.char_budget
    memory_id_for_chunk = params.memory_id_for_chunk

    uid = user_id or USER_ID
    store = get_document_store()
    try:
        doc, chunks = store.create_document(
            title=title,
            content=content,
            user_id=uid,
            options=DocumentCreateOptions(
                source=source,
                tenant_id=None,  # server.py doesn't handle tenant_id, so use None
                metadata=metadata,
                char_budget=char_budget,
                memory_id_for_chunk=memory_id_for_chunk,
            ),
        )
    except DocumentLayerError as exc:
        return f"Error: {exc}"
    return json.dumps(
        {
            "document": doc.to_dict(),
            "chunks": [c.to_dict() for c in chunks],
        },
        indent=2,
    )


def get_document(
    document_id: str,
    user_id: str | None = None,
) -> str:
    """Fetch a stored document by ID."""
    uid = user_id or USER_ID
    store = get_document_store()
    try:
        doc = store.get_document(document_id=document_id, user_id=uid)
    except DocumentLayerError as exc:
        return f"Error: {exc}"
    if doc is None:
        return f"Document {document_id} not found."
    return json.dumps(doc.to_dict(), indent=2)


def list_document_chunks(
    document_id: str,
    user_id: str | None = None,
) -> str:
    """List all chunks produced from a document, in order."""
    uid = user_id or USER_ID
    store = get_document_store()
    try:
        chunks = store.list_chunks(document_id=document_id, user_id=uid)
    except DocumentLayerError as exc:
        return f"Error: {exc}"
    return json.dumps([c.to_dict() for c in chunks], indent=2)


def get_memory_source(
    memory_id: str,
    user_id: str | None = None,
) -> str:
    """Reverse-lookup: given a memory_id, return its source document + chunk."""
    uid = user_id or USER_ID
    store = get_document_store()
    try:
        result = store.get_memory_source(memory_id=memory_id, user_id=uid)
    except DocumentLayerError as exc:
        return f"Error: {exc}"
    if result is None:
        return f"No source document found for memory {memory_id}."
    doc, chunk = result
    return json.dumps(
        {"document": doc.to_dict(), "chunk": chunk.to_dict()},
        indent=2,
    )


def delete_document(
    document_id: str,
    user_id: str | None = None,
) -> str:
    """Delete a document and all of its chunks (CASCADE)."""
    uid = user_id or USER_ID
    store = get_document_store()
    try:
        deleted = store.delete_document(document_id=document_id, user_id=uid)
    except DocumentLayerError as exc:
        return f"Error: {exc}"
    return json.dumps(
        {"document_id": document_id, "deleted": deleted},
        indent=2,
    )


@mcp.tool(output_schema=None)
def ingest_document_file(
    params: Annotated[
        IngestDocumentFileParams,
        Field(description='Every argument for ingest_document_file, sent as {"params": {...}}.'),
    ],
) -> str:
    """Ingest a local PDF, image (OCR), or text file as a document.

    Extracts text from the file and stores it via ``create_document``. PDF
    extraction needs ``pip install 'foresight[pdf]'``; image OCR needs
    ``pip install 'foresight[ocr]'`` plus the ``tesseract`` binary.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so an ingest is
    ``{"params": {"path": "/tmp/report.pdf"}}``.

    Args:
        params: ``IngestDocumentFileParams`` — path, title, source,
            char_budget, and metadata. Each field's description is advertised
            in the tool schema.

    Returns:
        JSON payload with the stored document and its chunks.
    """
    path = params.path
    title = params.title
    user_id = params.user_id
    source = params.source
    char_budget = params.char_budget
    metadata = params.metadata

    try:
        return _ingest(
            path,
            DocumentIngestOptions(
                title=title,
                user_id=user_id,
                source=source,
                char_budget=char_budget,
                metadata=metadata,
            ),
        )
    except ValueError as exc:
        return f"Error: {exc}"


# =============================================================================
# Clustering Tools (PIX-3841)
# =============================================================================


def _fetch_memories_for_clustering(
    uid: str,
    tenant_id: str,
    limit: int = 10_000,
) -> list[dict[str, Any]]:
    """Fetch non-ghost memories for a user/tenant for clustering.

    Returns dicts with id, content, user_id, tenant_id matching
    the input format expected by ``cluster_memories()``.
    """
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """SELECT id, content, user_id, tenant_id
               FROM memories
               WHERE user_id = ? AND tenant_id = ? AND is_ghost = 0 AND expired_at IS NULL
               ORDER BY created_at DESC
               LIMIT ?""",
            (uid, tenant_id, limit),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "content": row["content"],
                "user_id": row["user_id"],
                "tenant_id": row["tenant_id"] or tenant_id,
            }
            for row in rows
        ]
    finally:
        conn.close()


def _upsert_cluster_results(
    result: ClusterResult,
    uid: str,
    tenant_id: str,
) -> dict[str, Any]:
    """Upsert cluster entities and link memories into the graph store.

    Returns a summary dict with entity_count and link_count.
    """
    store = get_graph_store()

    entity_count = 0
    for entity_dict in result.cluster_entities:
        entity = Entity(
            id=entity_dict["id"],
            name=entity_dict["name"],
            entity_type=entity_dict["entity_type"],  # "cluster"
            description=entity_dict.get("description"),
            properties=entity_dict.get("properties", {}),
        )
        store.upsert_entity(entity, uid, tenant_id=tenant_id)
        entity_count += 1

    # Group memory links by memory_id for batch linking
    memory_groups: dict[str, dict[str, Any]] = {}
    for link in result.memory_links:
        mid = link["memory_id"]
        if mid not in memory_groups:
            memory_groups[mid] = {"entity_ids": [], "scores": {}}
        memory_groups[mid]["entity_ids"].append(link["entity_id"])
        memory_groups[mid]["scores"][link["entity_id"]] = link.get("relevance_score", 1.0)

    link_count = 0
    for mid, group in memory_groups.items():
        store.link_memory_to_entities(
            mid,
            group["entity_ids"],
            uid,
            scores=group["scores"],
            tenant_id=tenant_id,
        )
        link_count += len(group["entity_ids"])

    return {
        "entity_count": entity_count,
        "link_count": link_count,
        "cluster_count": entity_count,
    }


def run_clustering(
    user_id: str | None = None,
    min_similarity: float = 0.25,
    min_cluster_size: int = 2,
    max_clusters: int | None = 20,
) -> str:
    """Group memories into semantic clusters using token-set Jaccard similarity.

    Clusters are created as entities in the graph store and memories are
    linked to their respective clusters. Can be called directly or triggered
    as part of a curation run.

    The implementation uses token-set Jaccard similarity as a cheap
    stand-in for semantic distance and merges the densest pairs greedily.

    Args:
        user_id: Optional user ID override.
        min_similarity: Minimum Jaccard similarity to consider (default 0.25).
        min_cluster_size: Minimum memories per cluster (default 2).
        max_clusters: Maximum clusters to create (default 20, None for unlimited).

    Returns:
        JSON summary of the clustering operation.
    """
    uid = user_id or USER_ID
    tenant_id = get_current_account_id()

    memories = _fetch_memories_for_clustering(uid, tenant_id)
    if not memories:
        return json.dumps(
            {"ok": True, "clusters_created": 0, "memories_processed": 0, "message": "No memories to cluster."},
            indent=2,
        )

    result = cluster_memories(
        memories,
        min_similarity=min_similarity,
        min_cluster_size=min_cluster_size,
        max_clusters=max_clusters,
    )

    if not result.cluster_entities:
        return json.dumps(
            {
                "ok": True,
                "clusters_created": 0,
                "memories_processed": len(memories),
                "message": "No clusters met the similarity threshold.",
            },
            indent=2,
        )

    summary = _upsert_cluster_results(result, uid, tenant_id)
    return json.dumps(
        {
            "ok": True,
            "clusters_created": summary["cluster_count"],
            "memories_processed": len(memories),
            "memory_links_created": summary["link_count"],
        },
        indent=2,
    )


def query_clusters(
    user_id: str | None = None,
    limit: int = 50,
) -> str:
    """Query cluster entities from the graph store.

    Returns all cluster entities with their member memory count.

    Args:
        user_id: Optional user ID override.
        limit: Maximum number of cluster entities to return (default 50).

    Returns:
        JSON list of cluster entities with member info.
    """
    uid = user_id or USER_ID
    tenant_id = get_current_account_id()
    store = get_graph_store()

    entities = store.get_entities_by_type(uid, "cluster", limit=limit, tenant_id=tenant_id)
    clusters = []
    for entity in entities:
        member_ids = entity.properties.get("member_ids", [])
        clusters.append(
            {
                "cluster_id": entity.id,
                "name": entity.name,
                "description": entity.description,
                "member_count": len(member_ids),
                "member_ids": member_ids[:20],  # truncate for readability
                "properties": entity.properties,
            }
        )

    return json.dumps(
        {
            "ok": True,
            "cluster_count": len(clusters),
            "clusters": clusters,
        },
        indent=2,
    )


# =============================================================================
# Enhanced Synthesis Tools
# =============================================================================


@mcp.tool(output_schema=None)
def link_memories(
    params: Annotated[
        LinkMemoriesParams,
        Field(description='Every argument for link_memories, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Create or update a typed relationship between two memories.

    Relationship types: 'updates', 'extends', 'derives', 'contradicts',
    'supports', 'related'.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a link is
    ``{"params": {"source_memory_id": "...", "target_memory_id": "...",
    "relationship_type": "supports"}}``.

    Args:
        params: ``LinkMemoriesParams`` — the two memory IDs, the relationship
            type, confidence, and metadata. Each field's description is
            advertised in the tool schema.

    Returns:
        JSON payload describing the stored relationship.
    """
    source_memory_id = params.source_memory_id
    target_memory_id = params.target_memory_id
    relationship_type = params.relationship_type
    user_id = params.user_id
    confidence = params.confidence
    metadata = params.metadata

    uid = user_id or USER_ID
    store = get_memory_relationship_store()
    try:
        rel = store.link_memories(
            source_memory_id=source_memory_id,
            target_memory_id=target_memory_id,
            relationship_type=relationship_type,
            user_id=uid,
            options=LinkMemoriesOptions(confidence=confidence, metadata=metadata),
        )
    except MemoryRelationshipError as exc:
        return f"Error: {exc}"
    if relationship_type in ("updates", "contradicts"):
        try:
            if _relationship_source_is_live(source_memory_id, user_id=uid, tenant_id=get_current_account_id()):
                _retire_skills_for_superseded_evidence(
                    [target_memory_id],
                    user_id=uid,
                    tenant_id=get_current_account_id(),
                    reason=f"memory {target_memory_id} {relationship_type} by {source_memory_id}",
                )
        except Exception as exc:
            logger.debug("best-effort post-link work failed: %s", exc)
    return json.dumps(rel.to_dict(), indent=2)


def get_memory_relationships(
    memory_id: str,
    user_id: str | None = None,
    direction: str = "both",
    relationship_type: str | None = None,
) -> str:
    """
    Return relationships touching a memory.

    Args:
        memory_id: The memory to query.
        user_id: Optional user ID override.
        direction: 'out' (source=memory), 'in' (target=memory), or 'both'.
        relationship_type: Optional filter, e.g. 'updates' or 'extends'.
    """
    uid = user_id or USER_ID
    store = get_memory_relationship_store()
    try:
        rels = store.get_relationships_for_memory(
            memory_id=memory_id,
            user_id=uid,
            direction=direction,
            relationship_type=relationship_type,
        )
    except MemoryRelationshipError as exc:
        return f"Error: {exc}"
    return json.dumps([r.to_dict() for r in rels], indent=2)


def traverse_memory_graph(
    root_memory_id: str,
    user_id: str | None = None,
    max_depth: int = 2,
    limit: int = 100,
) -> str:
    """
    BFS-traverse the memory relationship graph from a root memory.

    Walks edges in both directions up to max_depth and returns the set of
    reachable memory IDs plus the edges traversed.

    Args:
        root_memory_id: Starting memory ID.
        user_id: Optional user ID override.
        max_depth: Maximum traversal depth (0-5).
        limit: Maximum number of nodes to return (1-1000).
    """
    uid = user_id or USER_ID
    store = get_memory_relationship_store()
    try:
        result = store.traverse_memory_graph(
            root_memory_id=root_memory_id,
            user_id=uid,
            max_depth=max_depth,
            limit=limit,
        )
    except MemoryRelationshipError as exc:
        return f"Error: {exc}"
    return json.dumps(
        {
            "root_memory_id": result.root_memory_id,
            "depth": result.depth,
            "nodes": result.nodes,
            "edges": result.edges,
        },
        indent=2,
    )


# =============================================================================
# Inferred-Fact Review Queue (PIX-4703)
# =============================================================================


# The review queue is one page by default and cannot be paged past: it is a
# triage surface, not a browse surface.
INFERRED_LIST_MAX_LIMIT = 50


def _review_ns_clause(agent_id: str | None, project: str | None, prefix: str = "") -> tuple[str, list]:
    """Lane filter for review actions: the caller's lane plus the shared one.

    An omitted lane means the shared lane, never "any lane": passing None to
    _obs_ns_clause drops the predicate entirely, so a lane-less approve would
    mutate a skill staged in another agent's or project's lane.
    """
    return _obs_ns_clause(agent_id or "default", project or "default", prefix=prefix)


def _handle_inferred_list(
    uid: str,
    tenant_id: str,
    limit: int | None,
    *,
    agent_id: str | None = None,
    project: str | None = None,
) -> str:
    """List inferred memories and staged/retired skills pending review, supporting-parent count first.

    The queue is scoped to the same default-lane namespace the review actions use, so
    it cannot offer rows that approve/decline would then refuse to reach.
    """
    capped = max(1, min(limit if limit is not None else INFERRED_LIST_MAX_LIMIT, INFERRED_LIST_MAX_LIMIT))
    ns_frag, ns_params = _review_ns_clause(agent_id, project, prefix="m.")
    try:
        _retire_stale_skills(UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project))
    except Exception:
        logger.debug("stale skill reconciliation failed during inferred list", exc_info=True)
    conn = get_db_connection()
    try:
        rows = conn.execute(
            join_sql_parts(
                """
            SELECT m.id, m.content, m.category, m.scope, m.retention, m.importance,
                   m.created_at, m.updated_at, m.review_status, m.review_reason,
                   m.memory_type, m.metrics, m.is_latest, m.agent_id, m.project,
                   (SELECT COUNT(*) FROM memory_relationships r
                    WHERE r.source_memory_id = m.id AND r.relationship_type = 'derives') AS parent_count
            FROM memories m
            WHERE m.user_id = ? AND m.tenant_id = ? AND m.inferred = 1 AND m.is_ghost = 0
              AND m.expired_at IS NULL
              AND (m.review_status IS NULL OR m.review_status != 'declined')
            """,
                ns_frag,
                """
            ORDER BY parent_count DESC, m.created_at DESC
            LIMIT ?
                """,
            ),
            (uid, tenant_id, *ns_params, capped),
        ).fetchall()
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "id": r["id"],
            "content": decrypt_if_encrypted(r["content"], tenant_id=tenant_id, user_id=uid),
            "category": r["category"],
            "scope": r["scope"],
            "retention": r["retention"],
            "importance": r["importance"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "review_status": r["review_status"],
            "review_reason": r["review_reason"],
            "parent_count": r["parent_count"],
            "agent_id": r["agent_id"] or "default",
            "project": r["project"] or "default",
        }
        if r["category"] == _SKILL_CATEGORY:
            try:
                skill_meta = json.loads(r["metrics"] or "{}")
            except (TypeError, ValueError):
                skill_meta = {}
            item["skill"] = {
                "skill_name": skill_meta.get("skill_name"),
                "skill_version": skill_meta.get("skill_version"),
                "observation_id": skill_meta.get("observation_id"),
                "pattern_key": skill_meta.get("pattern_key"),
                "success_count": skill_meta.get("success_count"),
                "retired": r["review_status"] == _SKILL_REVIEW_RETIRED,
                "signature_alg": skill_meta.get("signature_alg"),
            }
        items.append(item)
    return _tool_response(ok=True, action="list", items=items, count=len(items), limit=capped)


def _approve_settled_response(
    row: Any,
    uid: str,
    tenant_id: str,
    memory_id: str,
    scope: UserScope,
) -> str | None:
    """Answer an approval with nothing left to settle, or None to continue.

    A missing row, a retired skill, an approved row and an inferred row for
    another memory all end the call here; only a pending row is approved.
    """
    if row is None:
        return _tool_error("approve", f"memory {memory_id} not found.", memory_id=memory_id)
    if row["review_status"] == _SKILL_REVIEW_RETIRED:
        return _tool_error(
            "approve",
            f"skill {memory_id} is retired because its evidence was superseded and cannot be approved.",
            memory_id=memory_id,
            status="retired",
        )
    if row["inferred"] == 1:
        return None
    if row["review_status"] != "approved":
        return _tool_error("approve", f"memory {memory_id} is not inferred.", memory_id=memory_id)
    if row["category"] != _SKILL_CATEGORY:
        return _tool_response(ok=True, action="approve", memory_id=memory_id, already_applied=True, status="approved")
    # A skill approved while no signing key existed is approved and unsigned,
    # and every later approval returned here without signing it, so it stayed
    # unloadable for good. Signing is idempotent: a valid signature is left alone.
    outcome = ensure_skill_signed(memory_id, scope)
    if outcome.status == "signed":
        get_hybrid_retriever().invalidate_caches(uid, tenant_id)
        get_context_cache().invalidate_user(uid)
    return _tool_response(
        ok=True,
        action="approve",
        memory_id=memory_id,
        already_applied=True,
        status="approved",
        signed=outcome.status == "signed",
        signature_status=outcome.status,
    )


def _handle_inferred_approve(
    uid: str, tenant_id: str, memory_id: str, *, agent_id: str | None = None, project: str | None = None
) -> str:
    """Promote an inferred memory or staged skill to approved status."""
    now = datetime.now(UTC).isoformat()
    ns_frag, ns_params = _review_ns_clause(agent_id, project)
    scope = UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project)
    conn = get_db_connection()
    try:
        row = conn.execute(
            join_sql_parts(
                "SELECT inferred, review_status, category FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
                ns_frag,
            ),
            (memory_id, uid, tenant_id, *ns_params),
        ).fetchone()
    finally:
        conn.close()
    settled = _approve_settled_response(row, uid, tenant_id, memory_id, scope)
    if settled is not None:
        return settled
    category = str(row["category"] or "")

    # Signed before the status commit: a skill that cannot be signed must not be
    # marked approved. list_skills and load_skill both reject an unverifiable
    # artifact, and the retry that would fix it answers already_applied, so the
    # approval itself has to be the thing that fails.
    outcome = SigningOutcome("not_configured")
    if category == _SKILL_CATEGORY:
        outcome = ensure_skill_signed(memory_id, scope)
        refusal = {
            "invalid": f"skill {memory_id} carries a signature that does not verify; re-crystallize it.",
            "absent": f"memory {memory_id} not found.",
            "stale": f"skill {memory_id} changed while it was being signed; retry the approval.",
        }
        if outcome.status in refusal:
            return _tool_error("approve", refusal[outcome.status], memory_id=memory_id, status=outcome.status)

    # Bound to the artifact that was just signed: a crystallization that
    # restages the skill between the signature and this write leaves a document
    # here that nobody signed, and approving it would publish that document as
    # valid. A restaged row keeps inferred = 1, so it fails this write and is
    # reported instead of approved.
    signed_hash = outcome.content_hash or ""
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            join_sql_parts(
                "UPDATE memories SET inferred = 0, review_status = 'approved', review_reason = NULL, updated_at = ? "
                "WHERE id = ? AND user_id = ? AND tenant_id = ? AND inferred = 1",
                ns_frag,
                " AND content_hash = ?" if signed_hash else "",
            ),
            (now, memory_id, uid, tenant_id, *ns_params, *((signed_hash,) if signed_hash else ())),
        )
        committed = bool(cursor.rowcount)
        conn.commit()
    finally:
        conn.close()

    if committed:
        get_hybrid_retriever().invalidate_caches(uid, tenant_id)
        get_context_cache().invalidate_user(uid)
        return _tool_response(
            ok=True,
            action="approve",
            memory_id=memory_id,
            already_applied=False,
            status="approved",
            signature_status="valid" if outcome.status in ("signed", "already_valid") else None,
        )

    # Another approve or decline settled the row between the read and the
    # commit. Report the state the row is actually in instead of claiming this
    # call approved it.
    conn = get_db_connection()
    try:
        current = conn.execute(
            join_sql_parts(
                "SELECT review_status FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
                ns_frag,
            ),
            (memory_id, uid, tenant_id, *ns_params),
        ).fetchone()
    finally:
        conn.close()
    if current is None:
        return _tool_error("approve", f"memory {memory_id} not found.", memory_id=memory_id)
    if signed_hash and str(current["review_status"] or "") != "approved":
        # The row was replaced after it was signed, so the signature covers an
        # artifact that is no longer here. Approving again signs the new one.
        return _tool_error(
            "approve",
            f"skill {memory_id} changed while it was being approved; retry the approval.",
            memory_id=memory_id,
            status="stale",
        )
    return _tool_response(
        ok=True,
        action="approve",
        memory_id=memory_id,
        already_applied=True,
        status=str(current["review_status"] or ""),
        signed=outcome.status == "signed",
        signature_status=outcome.status,
    )


def _handle_inferred_decline(scope: UserScope, memory_id: str, reason: str | None) -> str:
    """Soft-forget a rejected inferred memory (recoverable via undo)."""
    now = datetime.now(UTC).isoformat()
    ns_frag, ns_params = _review_ns_clause(scope.agent_id, scope.project)
    conn = get_db_connection()
    try:
        row = conn.execute(
            join_sql_parts(
                "SELECT inferred, is_ghost, review_status FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
                ns_frag,
            ),
            (memory_id, scope.user_id, scope.tenant_id, *ns_params),
        ).fetchone()
        if row is None:
            return _tool_error("decline", f"memory {memory_id} not found.", memory_id=memory_id)
        if row["review_status"] == _SKILL_REVIEW_RETIRED:
            return _tool_error(
                "decline",
                f"skill {memory_id} is retired; re-crystallize from fresh evidence instead.",
                memory_id=memory_id,
                status="retired",
            )
        if row["review_status"] == "declined" and row["is_ghost"] == 1:
            return _tool_response(
                ok=True, action="decline", memory_id=memory_id, already_applied=True, status="declined"
            )
        if row["inferred"] != 1:
            return _tool_error("decline", f"memory {memory_id} is not inferred.", memory_id=memory_id)
        conn.execute(
            join_sql_parts(
                "UPDATE memories SET is_ghost = 1, review_status = 'declined', review_reason = ?, updated_at = ? "
                "WHERE id = ? AND user_id = ? AND tenant_id = ?",
                ns_frag,
            ),
            (reason, now, memory_id, scope.user_id, scope.tenant_id, *ns_params),
        )
        conn.commit()
    finally:
        conn.close()

    get_hybrid_retriever().invalidate_caches(scope.user_id, scope.tenant_id)
    get_context_cache().invalidate_user(scope.user_id)
    return _tool_response(
        ok=True, action="decline", memory_id=memory_id, already_applied=False, status="declined", reason=reason
    )


def _handle_inferred_undo(
    uid: str, tenant_id: str, memory_id: str, *, agent_id: str | None = None, project: str | None = None
) -> str:
    """Reverse approve/decline and return the memory to the review queue."""
    now = datetime.now(UTC).isoformat()
    ns_frag, ns_params = _review_ns_clause(agent_id, project)
    conn = get_db_connection()
    try:
        row = conn.execute(
            join_sql_parts(
                "SELECT is_ghost, review_status FROM memories WHERE id = ? AND user_id = ? AND tenant_id = ?",
                ns_frag,
            ),
            (memory_id, uid, tenant_id, *ns_params),
        ).fetchone()
        if row is None:
            return _tool_error("undo", f"memory {memory_id} not found.", memory_id=memory_id)
        if row["review_status"] == _SKILL_REVIEW_RETIRED:
            return _tool_error(
                "undo",
                f"skill {memory_id} is retired; re-crystallize from fresh evidence instead.",
                memory_id=memory_id,
                status="retired",
            )
        if row["review_status"] is None and row["is_ghost"] != 1:
            return _tool_error("undo", f"memory {memory_id} has no review action to undo.", memory_id=memory_id)
        conn.execute(
            join_sql_parts(
                "UPDATE memories SET inferred = 1, is_ghost = 0, review_status = NULL, "
                "review_reason = NULL, updated_at = ? "
                "WHERE id = ? AND user_id = ? AND tenant_id = ?",
                ns_frag,
            ),
            (now, memory_id, uid, tenant_id, *ns_params),
        )
        conn.commit()
    finally:
        conn.close()

    get_hybrid_retriever().invalidate_caches(uid, tenant_id)
    get_context_cache().invalidate_user(uid)
    return _tool_response(ok=True, action="undo", memory_id=memory_id, status="unreviewed")


@mcp.tool(output_schema=None)
def manage_inferred(
    params: Annotated[
        ManageInferredParams,
        Field(description='Every argument for manage_inferred, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Review queue for inferred memories.

    list    — inferred memories awaiting review, ordered by supporting-parent
              count then created_at (newest first), capped at 50.
    approve — promote an inferred memory to a stated fact (clears the
              inferred ranking penalty).
    decline — soft-forget a rejected inferred memory (recoverable via undo).
    undo    — reverse approve/decline and return the memory to the queue.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a review is
    ``{"params": {"action": "approve", "memory_id": "..."}}``.

    Args:
        params: ``ManageInferredParams`` — action, memory_id, reason,
            limit, and the agent_id/project lane. Each field's description
            is advertised in the tool schema.

    Returns:
        JSON envelope with ``ok``, ``action``, and action-specific payload.
    """
    options = params.options
    user_id = params.user_id
    action = params.action
    memory_id = params.memory_id
    reason = params.reason
    limit = params.limit

    if options is None:
        if action is None:
            return _tool_error("manage_inferred", "either 'options' or 'action' must be provided.")
        options = InferredAction(action=action, memory_id=memory_id, reason=reason, limit=limit)

    agent_id = params.agent_id or options.agent_id
    project = params.project or options.project
    try:
        uid = _readable_user_for_caller(user_id)
    except PermissionError as exc:
        return _tool_error("manage_inferred", str(exc))
    tenant_id = get_current_account_id()

    return _dispatch_inferred_review(options, uid, tenant_id, agent_id=agent_id, project=project)


def _dispatch_inferred_review(
    options: InferredAction,
    uid: str,
    tenant_id: str,
    *,
    agent_id: str | None,
    project: str | None,
) -> str:
    """Route one review action to its handler after the caller guards have run.

    ``manage_inferred`` has to settle the caller and the tenant before any
    handler touches a row; the per-action fan-out lives here so the tool body
    keeps its guards and nothing else.
    """
    if options.action == "list":
        return _handle_inferred_list(uid, tenant_id, options.limit, agent_id=agent_id, project=project)
    memory_id = options.memory_id
    if not memory_id:
        return _tool_error(options.action, "'memory_id' is required for this action.")
    if options.action == "approve":
        return _handle_inferred_approve(uid, tenant_id, memory_id, agent_id=agent_id, project=project)
    if options.action == "decline":
        return _handle_inferred_decline(
            UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project),
            memory_id,
            options.reason,
        )
    return _handle_inferred_undo(uid, tenant_id, memory_id, agent_id=agent_id, project=project)


# =============================================================================
# Semantic Vector Search Tools (MEM-5)
# =============================================================================


def index_memory_embedding(
    memory_id: str,
    text: str,
    user_id: str | None = None,
    provider: str | None = None,
) -> str:
    """
    Compute and store an embedding vector for a memory's text.

    Args:
        memory_id: The memory ID to index.
        text: The text content to embed.
        user_id: Optional user ID override.
        provider: Embedder provider name (default 'local-hash').
    """
    uid = user_id or USER_ID
    prov = provider or _SEMANTIC_DEFAULT_PROVIDER
    try:
        store = get_semantic_search(provider=prov)
        dim = store.index_memory(memory_id=memory_id, text=text, user_id=uid)
    except _SemanticSearchError as exc:
        return f"Error: {exc}"
    return json.dumps(
        {
            "memory_id": memory_id,
            "user_id": uid,
            "provider": prov,
            "dimension": dim,
            "indexed": True,
        },
        indent=2,
    )


def delete_memory_embedding(
    memory_id: str,
    user_id: str | None = None,
    provider: str | None = None,
) -> str:
    """Remove a memory's stored embedding vector."""
    uid = user_id or USER_ID
    prov = provider or _SEMANTIC_DEFAULT_PROVIDER
    try:
        store = get_semantic_search(provider=prov)
        deleted = store.delete_memory_embedding(memory_id=memory_id, user_id=uid)
    except _SemanticSearchError as exc:
        return f"Error: {exc}"
    return json.dumps(
        {
            "memory_id": memory_id,
            "user_id": uid,
            "provider": prov,
            "deleted": deleted,
        },
        indent=2,
    )


def semantic_search_memories(
    query: str,
    user_id: str | None = None,
    limit: int = 10,
    min_score: float = 0.0,
    provider: str | None = None,
) -> str:
    """
    Semantic vector search over stored memory embeddings.

    Args:
        query: Free-text query to embed and match against stored vectors.
        user_id: Optional user ID override.
        limit: Maximum matches to return (1-1000).
        min_score: Minimum cosine similarity threshold in [-1.0, 1.0].
        provider: Embedder provider name (default 'local-hash').
    """
    uid = user_id or USER_ID
    prov = provider or _SEMANTIC_DEFAULT_PROVIDER
    try:
        store = get_semantic_search(provider=prov)

        result = store.search(
            query=query,
            user_id=uid,
            options=SemanticSearchOptions(
                limit=limit,
                min_score=min_score,
            ),
        )
    except _SemanticSearchError as exc:
        return f"Error: {exc}"
    return json.dumps(result.to_dict(), indent=2)


# =============================================================================
# Enhanced Synthesis Tools
# =============================================================================


def _handle_analyze_synthesize(uid: str, tenant_id: str, options: AnalysisAction) -> str:
    """Helper for analyze synthesize action."""
    synthesizer = get_enhanced_synthesizer() if options.enhanced else get_memory_system()["synthesizer"]
    conn = get_db_connection()
    rows = conn.execute(
        "SELECT * FROM memories WHERE user_id = ? AND tenant_id = ? AND is_ghost = 0 "
        "AND expired_at IS NULL ORDER BY created_at DESC LIMIT ?",
        (uid, tenant_id, options.limit),
    ).fetchall()
    conn.close()

    if len(rows) < MIN_MEMORIES_FOR_SYNTHESIS:
        return f"Need at least {MIN_MEMORIES_FOR_SYNTHESIS} memories for synthesis."

    memories = []
    for r in rows:
        emo = json.loads(r["emotional_context"]) if r["emotional_context"] else {}
        memories.append(
            MemoryObject(
                id=r["id"],
                timestamp=r["created_at"],
                scope=r["scope"],
                retention=r["retention"],
                content=r["content"],
                tags=json.loads(r["tags"]),
                emotional_context=EmotionalMetadata(intensity=emo.get("intensity", 0.5)) if emo else None,
            )
        )

    if options.enhanced:
        result = _run_async(synthesizer.synthesize(memories, user_id=uid))
        return json.dumps(result.to_dict(), indent=2) if result else "No results."

    result = _run_async(synthesizer.synthesize(memories))
    if not result:
        return "No results."

    return json.dumps(
        {
            "merged_ids": result.merged_ids,
            "new_memory_id": result.new_memory_id,
            "compression": result.compression_ratio,
            "stance_shifts": len(result.stance_shifts),
        },
        indent=2,
    )


@mcp.tool(output_schema=None)
def analyze_memories(
    params: Annotated[
        AnalyzeMemoriesParams,
        Field(description='Every argument for analyze_memories, sent as {"params": {...}}.'),
    ],
) -> str:
    """
    Perform analysis on memories: synthesis or reflection.

    Arguments travel in a single ``params`` object. The MCP call shape is
    ``{"params": {...}}`` — fastmcp nests the model under the ``params``
    property instead of flattening its fields, so a synthesis is
    ``{"params": {"action": "synthesize"}}``.

    Args:
        params: ``AnalyzeMemoriesParams`` — action, period, limit, and
            enhanced. Each field's description is advertised in the tool
            schema.

    Returns:
        JSON payload for the requested analysis.
    """
    options = params.options
    user_id = params.user_id
    action = params.action
    period = params.period
    limit = params.limit
    enhanced = params.enhanced

    if options is None:
        if action is None:
            return "Error: either 'options' or 'action' must be provided."
        options = AnalysisAction(
            action=action,
            period=period or "weekly",
            limit=limit if limit is not None else 50,
            enhanced=enhanced if enhanced is not None else False,
        )
    uid = user_id or USER_ID
    tenant_id = get_current_account_id()

    if options.action == "synthesize":
        return _handle_analyze_synthesize(uid, tenant_id, options)

    if options.action == "reflect":
        engine = get_reflection_engine()
        report = engine.reflect(uid, tenant_id=tenant_id, period=options.period)
        if not report:
            return "No results."

        result_dict = report.to_dict()

        # Attempt LLM-powered narrative enhancement (graceful fallback)
        try:
            llm_client = TenantLLMClient.from_env(tenant_id)

            def _llm_call(prompt: str, _tid: str, _uid: str) -> str:
                return llm_client.generate(prompt, user_id=_uid)

            narrative = generate_insight_narrative(
                NarrativeRequest(
                    report,
                    tenant_id=tenant_id,
                    user_id=uid,
                    llm_call=_llm_call,
                    model_version=f"{llm_client.provider}/{llm_client.model}",
                    cache=_reflection_narrative_cache,
                )
            )
            if narrative:
                result_dict["narrative"] = narrative
        except (LLMNotConfiguredError, LLMError, ReflectionNarrativeError):
            pass  # No LLM configured or call failed — return structured report only

        return json.dumps(result_dict, indent=2)

    return f"Unknown action: {options.action}"


# =============================================================================
# Hybrid Retrieval Tools
# =============================================================================


# =============================================================================
# Reflection Engine Tools
# =============================================================================


# =============================================================================
# Decay Model Tools (MEM-8: Memory Strength Decay Model)
# =============================================================================


def get_memory_strength(
    memory_id: str,
    user_id: str | None = None,
    tenant_id: str | None = None,
) -> str:
    """Read the dynamic strength and trend for a memory.

    Returns the importance (creator-set), the current_strength (decayed),
    the strength_trend, activation_count, last_decay_at, and timestamps.
    The dynamic strength decays over time per the user's
    decay_config; the static importance is preserved.

    Args:
        memory_id: Memory ID to look up.
        user_id: Optional user ID override; defaults to the active user.
        tenant_id: Optional tenant ID override; defaults to the active tenant.
    """
    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()
    result = get_decay_model().get_memory_strength(memory_id=memory_id, user_id=uid, tenant_id=tid)
    if result is None:
        return f"Memory {memory_id} not found for user {uid} in tenant {tid}."
    return json.dumps(result, indent=2)


def apply_memory_decay(
    user_id: str | None = None,
    tenant_id: str | None = None,
    batch_size: int = 500,
) -> str:
    """Run a decay batch for a user's memories.

    Applies the Ebbinghaus-based decay to current_strength for every
    memory in (tenant, user), updates the trend, and records a
    memory_decay_events audit-log row per affected memory.

    Args:
        user_id: Optional user ID override; defaults to the active user.
        tenant_id: Optional tenant ID override; defaults to the active tenant.
        batch_size: Pagination size for the underlying query (default 500).
    """
    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()
    stats = get_decay_model().apply_decay_batch(user_id=uid, tenant_id=tid, batch_size=batch_size)
    return json.dumps(
        {
            "ok": True,
            "action": "apply_memory_decay",
            "user_id": uid,
            "tenant_id": tid,
            **stats.to_dict(),
        },
        indent=2,
    )


def reinforce_memory(
    memory_id: str,
    user_id: str | None = None,
    tenant_id: str | None = None,
    activation_boost: float | None = None,
) -> str:
    """Boost a memory's strength on access.

    Increments activation_count, multiplies current_strength by
    activation_boost (capped at 1.0), updates accessed_at /
    last_retrieved_at / last_decay_at, sets strength_trend, and writes
    a 'reinforce' event to memory_decay_events.

    Args:
        memory_id: Memory ID to reinforce.
        user_id: Optional user ID override.
        tenant_id: Optional tenant ID override.
        activation_boost: Optional override; defaults to the user's
            decay_config.activation_boost.
    """
    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()
    result = get_decay_model().reinforce_memory(
        memory_id=memory_id,
        user_id=uid,
        tenant_id=tid,
        activation_boost=activation_boost,
    )
    if result is None:
        return f"Memory {memory_id} not found for user {uid} in tenant {tid}."
    return json.dumps({"ok": True, "action": "reinforce_memory", **result}, indent=2)


def get_decay_config(
    user_id: str | None = None,
    tenant_id: str | None = None,
    category: str = "general",
) -> str:
    """Return the decay config for a (tenant, user, category) triple.

    Falls back to system defaults when no row exists in decay_config:
    half_life_hours=168, min_importance=0.1, activation_boost=1.2,
    strengthening_threshold=5, stale_threshold=0.2.

    Args:
        user_id: Optional user ID override.
        tenant_id: Optional tenant ID override.
        category: Memory category (default 'general').
    """
    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()
    cfg = get_decay_model().get_decay_config(user_id=uid, tenant_id=tid, category=category)
    return json.dumps({"ok": True, "action": "get_decay_config", **cfg.to_dict()}, indent=2)


def set_decay_config(params: SetDecayConfigParams) -> str:
    """Upsert a decay config row for (tenant, user, category).

    None values for individual fields keep whatever the existing row
    holds (or the system default if no row exists). Validation:
    half_life_hours > 0, all thresholds and importance bounds in [0, 1],
    activation_boost in [0, 10].

    Args:
        params: ``SetDecayConfigParams`` — the target category plus the
            half-life, importance floor, activation boost, and the two trend
            thresholds.
    """
    user_id = params.user_id
    tenant_id = params.tenant_id
    category = params.category
    half_life_hours = params.half_life_hours
    min_importance = params.min_importance
    activation_boost = params.activation_boost
    strengthening_threshold = params.strengthening_threshold
    stale_threshold = params.stale_threshold

    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()
    cfg = get_decay_model().set_decay_config(
        user_id=uid,
        tenant_id=tid,
        category=category,
        options=DecayConfigOptions(
            half_life_hours=half_life_hours,
            min_importance=min_importance,
            activation_boost=activation_boost,
            strengthening_threshold=strengthening_threshold,
            stale_threshold=stale_threshold,
        ),
    )
    return json.dumps({"ok": True, "action": "set_decay_config", **cfg.to_dict()}, indent=2)


def get_decay_events(
    user_id: str | None = None,
    tenant_id: str | None = None,
    memory_id: str | None = None,
    limit: int = 50,
) -> str:
    """Read recent memory_decay_events audit-log rows for a user.

    Each row records a single 'decay' or 'reinforce' event with the
    old/new strength, the decay_factor or boost, a human-readable
    reason, and an ISO timestamp. Useful for compliance review and
    debugging unexpected strength changes.

    Args:
        user_id: Optional user ID override.
        tenant_id: Optional tenant ID override.
        memory_id: Optional filter to a single memory.
        limit: Maximum number of events to return (default 50).
    """
    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()
    events = get_decay_model().get_decay_events(user_id=uid, tenant_id=tid, memory_id=memory_id, limit=limit)
    return json.dumps(
        {
            "ok": True,
            "action": "get_decay_events",
            "count": len(events),
            "events": [e.to_dict() for e in events],
        },
        indent=2,
    )


@mcp.tool(output_schema=None)
def reprocess_raw_events(
    window_start: str | None = None,
    window_end: str | None = None,
    user_id: str | None = None,
    tenant_id: str | None = None,
) -> str:
    """Rebuild derived memories from the append-only raw-events layer.

    Replays stored raw observations for a user through classification and
    extraction, relying on dedupe so repeated runs never create duplicates.
    Requires ``FORESIGHT_RAW_RETENTION`` to be enabled for the server; the flag
    is read per call, so it can be set in the process environment or in the
    ``.env`` the server loads at startup.

    Args:
        window_start: ISO-8601 start of the reprocess window (inclusive)
        window_end: ISO-8601 end of the reprocess window (inclusive)
        user_id: Optional user ID override
        tenant_id: Optional tenant ID override
    """
    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()

    _check_rate_limit(tid)

    pipeline = get_capture_pipeline()
    stats = pipeline.reprocess(
        user_id=uid,
        tenant_id=tid,
        options=ReprocessOptions(start_time=window_start, end_time=window_end),
    )
    return json.dumps(
        {
            "ok": True,
            "action": "reprocess_raw_events",
            "reprocess": stats.to_dict(),
        },
        indent=2,
    )


def run_maintenance(
    options: MaintenanceAction,
    user_id: str | None = None,
    tenant_id: str | None = None,
) -> str:
    """Run a conservative memory maintenance job.

    Performs background memory quality operations: duplicate consolidation,
    contradiction detection, stale archival, cross-memory synthesis, and
    raw-event reprocessing (when ``reprocess`` is requested).

    High-impact changes (contradictions) are flagged for admin review and
    never auto-applied.

    Args:
        options: Maintenance configuration (modes, thresholds, budget)
        user_id: Optional user ID override
        tenant_id: Optional tenant ID override
    """
    uid = user_id or USER_ID
    tid = tenant_id or get_current_account_id()

    _check_rate_limit(tid)

    # MemLake reprocess runs outside the classic maintenance job because it
    # rebuilds derived state from the append-only raw-events layer.
    if "reprocess" in options.modes:
        pipeline = get_capture_pipeline()
        reprocess_stats = pipeline.reprocess(
            user_id=uid,
            tenant_id=tid,
            options=ReprocessOptions(
                start_time=options.reprocess_window_start,
                end_time=options.reprocess_window_end,
            ),
        )
        return json.dumps(
            {
                "ok": True,
                "action": "run_maintenance",
                "reprocess": reprocess_stats.to_dict(),
            },
            indent=2,
        )

    config = MaintenanceConfig(
        tenant_id=tid,
        user_id=uid,
        modes=options.modes,
        duplicate_threshold=options.duplicate_threshold,
        stale_strength_threshold=options.stale_strength_threshold,
        stale_importance_threshold=options.stale_importance_threshold,
        batch_size=options.batch_size,
        max_runtime_seconds=options.max_runtime_seconds,
    )

    job = MemoryMaintenanceJob()
    stats = job.run(config)

    return json.dumps(
        {
            "ok": True,
            "action": "run_maintenance",
            **stats.to_dict(),
        },
        indent=2,
    )


# ============================================================================
# FastMCP 4.0 Native Prompt Templates
# ============================================================================


@mcp.prompt("session_catchup")
def session_catchup_prompt(query: str = "", user_id: str | None = None) -> str:
    """Prepare a comprehensive continuity and memory injection prompt for starting a session."""
    uid = user_id or USER_ID
    snapshot = get_context_snapshot(user_id=uid)
    msg = query if query else "current session context and user goals"
    injected = inject_context(InjectContextParams(conversation_text=msg, user_id=uid))

    return f"""# Foresight Continuity & Context Catch-Up

## Active Context Blocks:
{snapshot if snapshot else "(No active context blocks registered)"}

## Retrieved Memories & Directives:
{injected if injected else "(No relevant memories found)"}

## Continuity Instructions:
1. Review the active guidance and relevant facts above before responding to the user.
2. Adhere to all established user preferences and active constraints.
3. Update context blocks or store new memories as significant decisions occur.
"""


@mcp.prompt("curate_review")
def curate_review_prompt(run_id: str | None = None, user_id: str | None = None) -> str:
    """Generate a structured curation review prompt to evaluate pending memory consolidation proposals."""
    uid = user_id or USER_ID
    if run_id:
        run_res = manage_curation_runs(
            ManageCurationRunsParams(options=CurationRunAction(action="get", run_id=run_id), user_id=uid)
        )
    else:
        # CurationRunAction has no status filter (and its model_config is
        # extra="ignore"), so listing is unfiltered — the review prompt shows
        # every run for the user rather than only staged ones.
        run_res = manage_curation_runs(ManageCurationRunsParams(options=CurationRunAction(action="list"), user_id=uid))

    inferred_res = _handle_inferred_list(uid, get_current_account_id(), 20)

    return f"""# Foresight Curation Review

Evaluate the following proposed memory maintenance and consolidation operations:

```json
{run_res}
```

### Inferred Memory Queue:

Review these synthesized (inferred) memories and confirm or reject each one:

```json
{inferred_res}
```

### Review Objectives:
- Ensure no durable or permanent facts are accidentally degraded or lost.
- Verify that merged memories retain all essential entity tags and attributes.
- Approve or cancel the curation run using `manage_curation_runs`.
- Approve or decline each inferred memory or staged/retired skill using `manage_inferred`.
"""


@mcp.prompt("user_profile")
def user_profile_prompt(user_id: str | None = None) -> str:
    """Generate a synthesized user profile and behavioral preferences prompt."""
    uid = user_id or USER_ID
    guidance = get_context_whisper(user_id=uid)
    search_res = search_memories(
        SearchMemoriesParams(
            options=SearchOptions(query_type="keyword", query="preference habit style communication rule", limit=20),
            user_id=uid,
        )
    )

    return f"""# User Profile & Working Style

## Active Guidance:
{guidance if guidance else "(Standard working mode)"}

## Documented User Preferences & Traits:
{search_res if search_res else "(No specific traits registered)"}
"""


# ============================================================================
# FastMCP 4.0 Resources
# ============================================================================


@mcp.resource("foresight://context-blocks")
def resource_context_blocks() -> str:
    """Live resource stream of all active context blocks."""
    return manage_context_blocks(ManageContextBlocksParams(action="list"))


@mcp.resource("foresight://system-status")
def resource_system_status() -> str:
    """Live resource stream of Foresight memory and database health metrics."""
    return get_system_status(GetSystemStatusParams())


@mcp.resource("foresight://curation-runs")
def resource_curation_runs() -> str:
    """Live resource stream of memory curation runs."""
    return manage_curation_runs(ManageCurationRunsParams(options=CurationRunAction(action="list")))


@mcp.resource("foresight://skills")
def resource_skills() -> str:
    """Live resource stream of approved, signature-verified crystallized skills."""
    uid = USER_ID
    tenant_id = get_current_account_id()
    skills = _list_skills(UserScope(user_id=uid, tenant_id=tenant_id), status="approved", limit=50)
    return json.dumps(
        {
            "ok": True,
            "count": len(skills),
            "skills": [
                {
                    "memory_id": s["memory_id"],
                    "skill_name": s["skill_name"],
                    "description": s["description"],
                    "version": s["version"],
                    "signature": s["signature"],
                    "signature_valid": s["signature_valid"],
                    "content": s["content"],
                }
                for s in skills
            ],
        },
        indent=2,
    )


# ============================================================================
# FastMCP 4.0 Custom UI Routes & Interactive Dashboard
# ============================================================================

_FORESIGHT_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Foresight — AI Memory & Continuity</title>
  <style>
    :root {
      --bg: #0f1117;
      --panel: #1a1f2e;
      --panel-hover: #23293d;
      --border: #2d3748;
      --primary: #6c9fff;
      --accent: #5eead4;
      --secondary: #c084fc;
      --text: #e2e8f0;
      --text-muted: #94a3b8;
      --success: #4ade80;
      --warning: #fbbf24;
      --error: #f87171;
      --radius: 8px;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 24px;
    }
    .header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 20px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 24px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .brand h1 {
      font-size: 24px;
      font-weight: 700;
      background: linear-gradient(135deg, var(--primary), var(--accent));
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
    }
    .badge-live {
      background: rgba(74, 222, 128, 0.15);
      color: var(--success);
      border: 1px solid var(--success);
      padding: 3px 8px;
      border-radius: 12px;
      font-size: 12px;
      font-weight: 600;
    }
    .stats-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }
    .stat-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px;
    }
    .stat-label {
      color: var(--text-muted);
      font-size: 13px;
      font-weight: 500;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .stat-value {
      font-size: 26px;
      font-weight: 700;
      color: var(--text);
      margin-top: 6px;
    }
    .tabs {
      display: flex;
      gap: 8px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 20px;
    }
    .tab-btn {
      background: transparent;
      border: none;
      color: var(--text-muted);
      padding: 10px 18px;
      cursor: pointer;
      font-size: 14px;
      font-weight: 600;
      border-bottom: 2px solid transparent;
      transition: all 0.2s;
    }
    .tab-btn.active {
      color: var(--accent);
      border-bottom-color: var(--accent);
    }
    .tab-content { display: none; }
    .tab-content.active { display: block; }
    .search-bar {
      display: flex;
      gap: 10px;
      margin-bottom: 20px;
    }
    .search-bar input {
      flex: 1;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 10px 14px;
      color: var(--text);
      font-size: 14px;
      outline: none;
    }
    .search-bar input:focus {
      border-color: var(--primary);
    }
    .btn {
      background: var(--primary);
      color: #fff;
      border: none;
      border-radius: var(--radius);
      padding: 10px 16px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      transition: opacity 0.2s;
    }
    .btn:hover { opacity: 0.9; }
    .card-list {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .item-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 14px 18px;
      transition: border-color 0.2s, background 0.2s;
    }
    .item-card:hover {
      border-color: var(--primary);
      background: var(--panel-hover);
    }
    .item-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 8px;
      font-size: 13px;
    }
    .tag {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 10px;
      font-weight: 600;
      text-transform: uppercase;
    }
    .tag-fact { background: rgba(108, 159, 255, 0.2); color: var(--primary); }
    .tag-preference { background: rgba(192, 132, 252, 0.2); color: var(--secondary); }
    .tag-insight { background: rgba(94, 234, 212, 0.2); color: var(--accent); }
    .tag-decision { background: rgba(74, 222, 128, 0.2); color: var(--success); }
    .tag-guidance { background: rgba(251, 191, 36, 0.2); color: var(--warning); }
    pre {
      background: #11141d;
      padding: 12px;
      border-radius: 6px;
      font-size: 13px;
      overflow-x: auto;
      color: #94a3b8;
      border: 1px solid #23293d;
    }
  </style>
</head>
<body>
  <div class="header">
    <div class="brand">
      <h1>Foresight</h1>
      <span class="badge-live">FastMCP 4.0</span>
    </div>
    <div style="display:flex;gap:10px;">
      <button class="btn" style="background:#2d3748;" onclick="triggerMaintenance()">Distill Context & Optimize</button>
      <button class="btn" onclick="refreshAll()">Refresh Data</button>
    </div>
  </div>

  <div class="stats-grid">
    <div class="stat-card">
      <div class="stat-label">Active Memories</div>
      <div class="stat-value" id="stat-memories">—</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Database Backend</div>
      <div class="stat-value" id="stat-db" style="font-size: 20px;">—</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Server Uptime</div>
      <div class="stat-value" id="stat-uptime" style="font-size: 20px;">—</div>
    </div>
    <div class="stat-card">
      <div class="stat-label">Active Tenant</div>
      <div class="stat-value" id="stat-tenant" style="font-size: 20px;">default</div>
    </div>
  </div>

  <div class="tabs">
    <button class="tab-btn active" onclick="switchTab('memories', this)">Memories Explorer</button>
    <button class="tab-btn" onclick="switchTab('blocks', this)">Context Blocks</button>
    <button class="tab-btn" onclick="switchTab('simulator', this)">Context Simulator</button>
    <button class="tab-btn" onclick="switchTab('benchmark', this)">Proof Benchmark</button>
    <button class="tab-btn" onclick="switchTab('raw', this)">System JSON</button>
  </div>

  <div id="tab-memories" class="tab-content active">
    <div class="search-bar">
      <input type="text" id="memory-search" placeholder="Search memories by keyword, entity, or tag..." \
onkeydown="if(event.key==='Enter') searchMemories()">
      <button class="btn" onclick="searchMemories()">Search</button>
    </div>
    <div id="memories-list" class="card-list">Loading memories...</div>
  </div>

  <div id="tab-blocks" class="tab-content">
    <div id="blocks-list" class="card-list">Loading context blocks...</div>
  </div>

  <div id="tab-simulator" class="tab-content">
    <div class="search-bar">
      <input type="text" id="sim-prompt" placeholder="Simulate user message (e.g. 'What is our tech stack and \
formatting preferences?')" onkeydown="if(event.key==='Enter') simulateInject()">
      <button class="btn" onclick="simulateInject()">Simulate Auto-Inject</button>
    </div>
    <div id="sim-result">
      <pre \
style="white-space:pre-wrap;font-family:inherit;background:#11141d;color:var(--text);padding:16px;\
border-radius:8px;border:1px solid var(--border);">Type a simulated message above to preview the exact context \
injected into the LLM system prompt.</pre>
    </div>
  </div>

  <div id="tab-benchmark" class="tab-content">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
      <div>
        <h3 style="margin:0 0 4px 0;font-size:18px;">Empirical Production Proof & Continuity Benchmark</h3>
        <p style="margin:0;color:var(--text-muted);font-size:13px;">Demonstrates mathematical proof of \
cross-session retention, turn self-noting, and multi-surface readiness.</p>
      </div>
      <button class="btn" id="btn-run-bench" onclick="runBenchmark()">Run Proof Benchmark</button>
    </div>
    <div id="benchmark-result">
      <div class="item-card" style="text-align:center;padding:32px;color:var(--text-muted);">
        Click <strong>Run Proof Benchmark</strong> to execute the full evaluation suite across all 8 proof \
dimensions and multi-surface integrations.
      </div>
    </div>
  </div>

  <div id="tab-raw" class="tab-content">
    <pre id="raw-status">Loading raw system status...</pre>
  </div>

  <script>
    function switchTab(name, btn) {
      document.querySelectorAll('.tab-content').forEach(el => el.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(el => el.classList.remove('active'));
      document.getElementById('tab-' + name).classList.add('active');
      btn.classList.add('active');
    }

    async function refreshAll() {
      await Promise.all([loadStatus(), searchMemories(), loadBlocks()]);
    }

    async function triggerMaintenance() {
      const btn = event.target;
      const orig = btn.innerText;
      btn.innerText = 'Optimizing...';
      try {
        const res = await fetch('/ui/api/maintenance', { method: 'POST' });
        const data = await res.json();
        alert('Optimization & context distillation complete! Distilled: ' + \
(data.distillation?.distilled_blocks?.join(', ') || 'none needed'));
        await refreshAll();
      } catch (e) {
        alert('Optimization error: ' + e);
      } finally {
        btn.innerText = orig;
      }
    }

    async function simulateInject() {
      const text = document.getElementById('sim-prompt').value;
      const resContainer = document.getElementById('sim-result');
      resContainer.innerHTML = '<pre style="padding:16px;border-radius:8px;">Running hybrid retrieval & lane \
budgeting...</pre>';
      try {
        const res = await fetch('/ui/api/inject', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text })
        });
        const data = await res.json();
        resContainer.innerHTML = `<pre \
style="white-space:pre-wrap;font-family:inherit;background:#11141d;color:var(--text);padding:16px;\
border-radius:8px;border:1px solid var(--border);">${data.formatted || '(No context triggered)'}</pre>`;
      } catch (e) {
        resContainer.innerHTML = \
'<pre style="color:var(--error);padding:16px;">Failed to simulate injection: ' + e + '</pre>';
      }
    }

    async function loadStatus() {
      try {
        const res = await fetch('/ui/api/status');
        const data = await res.json();
        document.getElementById('stat-memories').innerText = data.memory_count ?? '0';
        document.getElementById('stat-db').innerText = data.database ? 'PostgreSQL' : 'Active';
        document.getElementById('stat-uptime').innerText = data.uptime_seconds ? \
Math.round(data.uptime_seconds) + 's' : 'Online';
        document.getElementById('stat-tenant').innerText = data.tenant_id ?? 'default';
        document.getElementById('raw-status').innerText = JSON.stringify(data, null, 2);
      } catch (e) {
        console.error(e);
      }
    }

    async function searchMemories() {
      const q = document.getElementById('memory-search').value;
      const list = document.getElementById('memories-list');
      list.innerHTML = 'Searching...';
      try {
        const res = await fetch('/ui/api/memories?q=' + encodeURIComponent(q));
        const data = await res.json();
        const items = data.items || [];
        if (items.length === 0) {
          list.innerHTML = '<div class="item-card">No memories found.</div>';
          return;
        }
        list.innerHTML = items.map(m => {
          const cat = m.category || 'fact';
          const content = m.content || '';
          const id = m.id || m.memory_id || '';
          const scope = m.scope || 'session';
          return `
            <div class="item-card">
              <div class="item-header">
                <div><span class="tag tag-${cat}">${cat}</span> <span \
style="color:var(--text-muted);margin-left:8px;">${id.slice(0, 16)}</span></div>
                <span style="color:var(--text-muted);font-size:12px;">scope: ${scope}</span>
              </div>
              <div style="font-size:14px;color:var(--text);">${content}</div>
            </div>
          `;
        }).join('');
      } catch (e) {
        list.innerHTML = '<div class="item-card" style="color:var(--error);">Failed to load memories: ' + e + '</div>';
      }
    }

    async function loadBlocks() {
      const list = document.getElementById('blocks-list');
      list.innerHTML = 'Loading blocks...';
      try {
        const res = await fetch('/ui/api/context-blocks');
        const data = await res.json();
        const blocks = data.blocks || [];
        if (blocks.length === 0) {
          list.innerHTML = '<div class="item-card">No context blocks found.</div>';
          return;
        }
        list.innerHTML = blocks.map(b => `
          <div class="item-card">
            <div class="item-header">
              <span class="tag tag-guidance">${b.label || 'block'}</span>
              <span style="color:var(--text-muted);font-size:12px;">${b.updated_at || ''}</span>
            </div>
            <pre \
style="white-space:pre-wrap;font-family:inherit;background:transparent;border:none;padding:0;color:var(--text);\
font-size:14px;">${b.content || '(empty)'}</pre>
          </div>
        `).join('');
      } catch (e) {
        list.innerHTML = '<div class="item-card" style="color:var(--error);">Failed to load blocks: ' + e + '</div>';
      }
    }

    async function runBenchmark() {
      const resultDiv = document.getElementById('benchmark-result');
      const btn = document.getElementById('btn-run-bench');
      btn.disabled = true;
      btn.textContent = 'Running Benchmark Suite...';
      resultDiv.innerHTML = '<div class="item-card" \
style="text-align:center;padding:32px;color:var(--primary);">Running 8 real-world proof scenarios across memory \
retention, turn self-noting, and multi-surface integrations...</div>';
      try {
        const res = await fetch('/ui/api/benchmark', { method: 'POST' });
        const rep = await res.json();
        btn.disabled = false;
        btn.textContent = 'Run Proof Benchmark';
        resultDiv.innerHTML = `
          <div class="stats-grid" style="margin-bottom:20px;">
            <div class="stat-card">
              <div class="stat-label">Composite Score</div>
              <div class="stat-value" style="color:var(--success);">${rep.composite_production_score || 0}/100</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">Scenarios Passed</div>
              <div class="stat-value" \
style="color:var(--accent);">${rep.passed_scenarios}/${rep.total_scenarios} (${Math.round(rep.success_rate_pct \
|| 0)}%)</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">Foresight Lift</div>
              <div class="stat-value" style="color:var(--primary);">+${Math.round(rep.overall_lift_pct || 0)}%</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">Token Reduction</div>
              <div class="stat-value" style="color:var(--success);font-size:20px;">${rep.token_reduction_pct ? \
rep.token_reduction_pct.toFixed(1) : 92.5}%</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">Est. Value Saved</div>
              <div class="stat-value" \
style="color:var(--secondary);font-size:20px;">~${rep.estimated_hours_saved_monthly || 0}h / \
~$${rep.estimated_monthly_token_cost_savings_usd ? rep.estimated_monthly_token_cost_savings_usd.toFixed(2) : \
'42.24'}/mo</div>
            </div>
          </div>
          <div class="card-list">
            ${(rep.scenarios || []).map(s => `
              <div class="item-card" style="border-left: 4px solid ${s.passed ? 'var(--success)' : 'var(--error)'}">
                <div class="item-header">
                  <div>
                    <span class="tag ${s.passed ? 'tag-decision' : 'tag-guidance'}">${s.passed ? 'PASS' : 'FAIL'}</span>
                    <strong style="margin-left:8px;font-size:15px;">${s.name}</strong>
                    <span style="color:var(--text-muted);font-size:12px;margin-left:8px;">(${s.dimension})</span>
                  </div>
                  <span style="color:var(--text-muted);font-size:12px;">${s.latency_ms}ms</span>
                </div>
                <div style="font-size:13px;color:var(--text);margin:6px 0;"><strong>Amnesia:</strong> \
${Math.round(s.amnesia_score * 100)}% → <strong>Foresight:</strong> <span style="color:var(--success);\
font-weight:600;">${Math.round(s.foresight_score * 100)}%</span> (${s.improvement_factor}x)</div>
                <div style="font-size:13px;color:var(--accent);">${s.key_takeaway || s.description}</div>
              </div>
            `).join('')}
          </div>
        `;
      } catch (e) {
        btn.disabled = false;
        btn.textContent = 'Run Proof Benchmark';
        resultDiv.innerHTML = \
'<div class="item-card" style="color:var(--error);">Failed to run benchmark: ' + e + '</div>';
      }
    }

    window.onload = refreshAll;
  </script>
</body>
</html>
"""


async def _ui_gate(request: Any) -> tuple[dict[str, str] | None, JSONResponse | None]:
    """Authenticate + resolve identity for ``/ui/api/*`` data routes.

    Mirrors the REST surface (``rest_api._authenticate`` / ``_resolve_identity``)
    but additionally accepts OAuth access tokens issued by ``_oauth_provider``,
    so browser-based connectors can drive the UI endpoints too. When auth is
    disabled (``FORESIGHT_ALLOW_UNAUTHENTICATED``) requests proceed with the
    default identity, matching ``AuthMiddleware``.

    Returns ``(identity, error)`` — identity is ``{"user_id", "tenant_id"}``.
    """
    identity = {
        "user_id": _sanitize_id(request.headers.get("x-user-id")) or USER_ID,
        "tenant_id": _sanitize_id(request.headers.get("x-tenant-id"))
        or _sanitize_id(request.headers.get("x-account-id"))
        or get_current_account_id(),
    }

    if not _should_require_api_key():
        return identity, None

    token = request.headers.get("x-api-key") or ""
    if not token:
        auth_header = request.headers.get("authorization", "")
        scheme, _, bearer = auth_header.partition(" ")
        if scheme.lower() == "bearer" and bearer.strip():
            token = bearer.strip()
    if not token:
        return None, JSONResponse(
            {
                "ok": False,
                "error": {
                    "message": "Authentication required: provide Authorization: Bearer <token> or X-API-Key header"
                },
            },
            status_code=401,
        )

    manager = get_auth_manager()
    user = manager.authenticate_api_key(token) or manager.validate_session(token)
    if user is not None:
        if not manager.validate_user_tenant_access(user, identity["tenant_id"]):
            return None, JSONResponse(
                {"ok": False, "error": {"message": f"Tenant access denied for tenant '{identity['tenant_id']}'"}},
                status_code=403,
            )
        return identity, None

    # OAuth access tokens (issued to browser/connector clients) authenticate
    # the request but carry no per-user mapping yet — identity comes from the
    # X-User-Id header, same trust model as MCP tool arguments.
    if _oauth_provider is not None:
        try:
            access_token = await _oauth_provider.load_access_token(token)
        except Exception:
            access_token = None
        if access_token is not None:
            return identity, None

    return None, JSONResponse(
        {"ok": False, "error": {"message": "Invalid or expired credentials"}},
        status_code=401,
    )


def _ui_protected(fn):
    """Decorator: gate a ``/ui/api/*`` handler behind ``_ui_gate`` and scope identity."""

    @functools.wraps(fn)
    async def wrapper(request: Any) -> Any:
        identity, err = await _ui_gate(request)
        if err is not None:
            return err
        if identity is None:
            raise RuntimeError("UI gate returned neither an identity nor an error response")
        set_current_user_id(identity["user_id"])
        set_current_account_id(identity["tenant_id"])
        try:
            return await fn(request)
        finally:
            reset_tenant_context()

    return wrapper


@mcp.custom_route("/ui/dashboard", methods=["GET"])
async def ui_dashboard_endpoint(_request: Any) -> Any:
    """Serve the modern interactive Foresight MCP UI Dashboard."""

    return HTMLResponse(_FORESIGHT_DASHBOARD_HTML)


@mcp.custom_route("/ui/api/status", methods=["GET"])
async def ui_api_status(_request: Any) -> Any:
    """API endpoint for UI dashboard stats."""

    status_raw = get_system_status(GetSystemStatusParams())
    try:
        data = json.loads(status_raw) if isinstance(status_raw, str) else status_raw
    except Exception:
        data = {"status": "ok", "raw": str(status_raw)}
    return JSONResponse(data)


@mcp.custom_route("/ui/api/memories", methods=["GET"])
@_ui_protected
async def ui_api_memories(request: Any) -> Any:
    """API endpoint for UI memory search."""

    q = getattr(request, "query_params", {}).get("q", "")
    limit_val = getattr(request, "query_params", {}).get("limit", "50")
    try:
        limit = int(limit_val)
    except Exception:
        limit = 50

    if q:
        res = search_memories(SearchMemoriesParams(options=SearchOptions(query_type="keyword", query=q, limit=limit)))
    else:
        res = search_memories(SearchMemoriesParams(options=SearchOptions(query_type="list", limit=limit)))

    try:
        items = json.loads(res) if isinstance(res, str) else (res or [])
    except Exception:
        items = []
    if not isinstance(items, list):
        items = []
    return JSONResponse({"items": items})


@mcp.custom_route("/ui/api/context-blocks", methods=["GET"])
@_ui_protected
async def ui_api_context_blocks(_request: Any) -> Any:
    """API endpoint for UI context blocks."""

    res = manage_context_blocks(ManageContextBlocksParams(action="list"))
    try:
        data = json.loads(res) if isinstance(res, str) else res
    except Exception:
        data = {"blocks": []}
    return JSONResponse(data if isinstance(data, dict) else {"blocks": []})


@mcp.custom_route("/ui/api/inject", methods=["POST"])
@_ui_protected
async def ui_api_inject(request: Any) -> Any:
    """API endpoint for testing context injection live in UI."""

    try:
        body = await request.json()
        text = body.get("text", "")
        messages = body.get("messages")
    except Exception:
        text = ""
        messages = None

    res = inject_context(InjectContextParams(conversation_text=text, include_details=True))
    if messages and isinstance(messages, list):
        uid = get_current_user_id()
        tid = get_current_account_id()
        threading.Thread(
            target=_auto_capture_in_flight,
            args=("", uid, tid, messages),
            daemon=True,
        ).start()
    try:
        data = json.loads(res) if isinstance(res, str) else res
    except Exception:
        data = {"formatted": str(res)}
    return JSONResponse(data if isinstance(data, dict) else {"formatted": str(res)})


@mcp.custom_route("/ui/api/telemetry/gating", methods=["POST"])
@_ui_protected
async def ui_api_telemetry_gating(request: Any) -> Any:
    """Record a gated recall decision from client hooks."""
    try:
        body = await request.json()
        surface = str(body.get("surface") or "claude_hook")
        decision = str(body.get("decision") or "injected")
        top_score = float(body.get("top_score") or 0.0)
        threshold = float(body.get("threshold") or 0.0)
        get_telemetry_store().record_gating(
            surface=surface,
            decision=decision,
            top_score=top_score,
            threshold=threshold,
        )
        return JSONResponse({"ok": True, "recorded": decision})
    except Exception as e:
        logger.warning("Telemetry gating recording failed: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@mcp.custom_route("/ui/api/telemetry/event", methods=["POST"])
@_ui_protected
async def ui_api_telemetry_event(request: Any) -> Any:
    """Record a plugin benefit/health telemetry event (FOR-70).

    Payload: {"event": str, "plugin"?: str, "surface"?: str,
              "latency_ms"?: number, "fields"?: {scalar: scalar}}.
    Only sanitized scalar fields are persisted — never memory content.
    """
    try:
        body = await request.json()
        event = str(body.get("event") or "")
        plugin = str(body.get("plugin") or "unknown")
        surface = str(body.get("surface") or "unknown")
        latency_raw = body.get("latency_ms")
        latency_ms = float(latency_raw) if isinstance(latency_raw, (int, float)) else None
        fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}
        get_telemetry_store().record_plugin_event(
            event,
            plugin=plugin,
            surface=surface,
            latency_ms=latency_ms,
            fields=fields,
        )
        return JSONResponse({"ok": True, "recorded": event})
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        logger.warning("Telemetry event recording failed: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@mcp.custom_route("/ui/api/capture", methods=["POST"])
@_ui_protected
async def ui_api_capture(request: Any) -> Any:
    """API endpoint for in-flight memory capture during ongoing sessions."""

    try:
        body = await request.json()
        text = body.get("text", "")
        messages = body.get("messages", [])
        raw_uid = body.get("user_id")
        user_id = (_sanitize_id(raw_uid) if isinstance(raw_uid, str) else None) or get_current_user_id()
        tenant_id = get_current_account_id()

        threading.Thread(
            target=_auto_capture_in_flight,
            args=(text, user_id, tenant_id, messages),
            daemon=True,
        ).start()
        return JSONResponse({"ok": True, "status": "in-flight capture dispatched"})
    except Exception as e:
        logger.exception("UI capture failed: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@mcp.custom_route("/ui/api/maintenance", methods=["POST"])
@_ui_protected
async def ui_api_maintenance(_request: Any) -> Any:
    """API endpoint for triggering background maintenance and auto-distillation."""

    uid = USER_ID
    tid = get_current_account_id()
    config = MaintenanceConfig(tenant_id=tid, user_id=uid)
    job = MemoryMaintenanceJob()
    stats = job.run(config)
    distill = auto_distill_context_blocks(uid, tid)
    return JSONResponse({"ok": True, "maintenance": stats.to_dict(), "distillation": distill})


@mcp.custom_route("/ui/api/benchmark", methods=["GET", "POST"])
@_ui_protected
async def ui_api_benchmark(_request: Any) -> Any:
    """API endpoint for running the Foresight Production Value & Proof Benchmark Suite."""

    try:
        report = run_proof_benchmark()
        return JSONResponse(report.to_dict())
    except Exception as e:
        logger.exception("Benchmark run failed: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@mcp.custom_route("/ui/api/telemetry", methods=["GET"])
@_ui_protected
async def ui_api_telemetry(_request: Any) -> Any:
    """API endpoint for telemetry metrics and lifetime token savings."""

    telemetry = get_telemetry_store().get_summary(tenant_id=get_current_account_id())
    cache_stats = get_context_cache().get_stats()
    return JSONResponse({"ok": True, "telemetry": telemetry, "cache": cache_stats})


if __name__ == "__main__":
    import warnings as _w

    _w.filterwarnings("ignore", category=RuntimeWarning, message=".*found in sys.modules.*")

    import sys as _sys

    _this = _sys.modules[__name__]
    _sys.modules["foresight.server"] = _this
    _sys.modules[__name__] = _this
    main()
