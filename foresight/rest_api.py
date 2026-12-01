"""HTTP REST API surface for Foresight.

Phase A of PIX-4704: REST endpoints that wrap the same pydantic-validated
tool handlers the MCP surface exposes. Parity holds by construction — every
route delegates to the module-level tool function that backs the equivalent
MCP tool.

Auth mirrors the MCP stack:

- API key auth required by default (``FORESIGHT_ALLOW_UNAUTHENTICATED``
  disables it, matching ``AuthMiddleware`` / ``_should_require_api_key``).
- Bearer tokens are tried as API keys, then auth sessions (same order as the
  websocket auth callback in server.py).
- Identity headers ``X-User-Id`` / ``X-Tenant-Id`` are resolved with the same
  allowlist sanitization as ``TenantMiddleware``, set as contextvars for the
  request, and validated against the authenticated user's ``tenant_access``
  list (403 on mismatch). Skill reads are stricter: a key may only name its
  own user, because a skill body is executable instruction material.
"""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import server
from .auth import Role, User, _should_require_api_key, get_auth_manager
from .config import DEFAULT_ACCOUNT_ID, DEFAULT_USER_ID, raw_retention_enabled
from .document_ingestion import DocumentIngestionError, DocumentIngestOptions, ingest_document_file
from .skill_crystallization import (
    crystallize_skills as _crystallize_skills,
    list_skills as _list_skills,
    load_skill as _load_skill,
)
from .tenant_context import (
    reset_tenant_context,
    set_current_account_id,
    set_current_user_id,
)
from .tenant_middleware import _sanitize_id

_MAX_BATCH_ITEMS = 100
_MAX_LIST_LIMIT = 250


# ---------------------------------------------------------------------------
# Request models (also drive the OpenAPI component schemas)
# ---------------------------------------------------------------------------


class StoreMemoryBody(BaseModel):
    """Body for ``POST /memories`` — mirrors the ``store`` action of ``manage_memories``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    content: str = Field(..., description="Memory content")
    category: str | None = Field(default=None, description="Category label")
    scope: str | None = Field(default=None, description="Memory scope (session, arc, trait, fact)")
    retention: str | None = Field(
        default=None,
        description="Retention policy (ephemeral, short_term, long_term, permanent)",
    )
    importance: float | None = Field(default=None, ge=0.0, le=1.0, description="Importance score (0.0 to 1.0)")
    tags: list[str] | None = Field(default=None, description="Tags list")
    is_sensitive: bool | None = Field(default=None, description="Sensitivity override")
    emotional_context: dict[str, Any] | None = Field(default=None, description="Emotional metadata")
    metrics: dict[str, Any] | None = Field(default=None, description="Empathy metrics")
    relation_type: str | None = Field(
        default=None,
        description="Typed relationship to another memory (updates, extends, derives, contradicts, supports, related)",
    )
    related_memory_id: str | None = Field(default=None, description="Target memory ID for relation_type")
    expires_at: str | float | int | None = Field(
        default=None, description="Optional expiration (ISO-8601 string or epoch seconds)"
    )
    memory_type: Literal["episodic", "semantic", "procedural"] | None = Field(
        default=None, description="Memory taxonomy type: episodic, semantic, or procedural"
    )
    auto_tag: bool = Field(default=False, description="When true, derive topical tags from content deterministically")
    agent_id: str | None = Field(default=None, description="Namespace lane for this memory")
    project: str | None = Field(default=None, description="Project namespace lane for this memory")


class UpdateMemoryBody(BaseModel):
    """Body for ``PATCH /memories/{id}`` — mirrors the ``update`` action."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    content: str | None = Field(default=None, description="Replacement content")
    category: str | None = Field(default=None, description="New category label")
    scope: str | None = Field(default=None, description="New scope")
    retention: str | None = Field(default=None, description="New retention policy")
    tags: list[str] | None = Field(default=None, description="Replacement tags list")
    is_sensitive: bool | None = Field(default=None, description="Sensitivity override")
    relation_type: str | None = Field(default=None, description="Relationship type")
    related_memory_id: str | None = Field(default=None, description="Related memory ID")
    importance: float | None = Field(default=None, ge=0.0, le=1.0, description="New importance score (0.0 to 1.0)")
    emotional_context: dict[str, object] | None = Field(default=None, description="New emotional metadata")
    metrics: dict[str, object] | None = Field(default=None, description="New empathy metrics")
    expires_at: str | float | int | None = Field(
        default=None, description="New expiration (ISO-8601 or epoch seconds); empty string clears it"
    )
    memory_type: Literal["episodic", "semantic", "procedural"] | None = Field(
        default=None, description="New memory type (episodic, semantic, procedural)"
    )


class SearchBody(BaseModel):
    """Body for ``POST /search`` — mirrors ``search_memories`` options."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    query_type: str = Field(
        default="keyword",
        description="Query type: id, keyword, list, or semantic",
    )
    query: str | None = Field(default=None, description="Search query string")
    memory_id: str | None = Field(default=None, description="Memory ID for id lookup")
    limit: int | None = Field(default=None, description="Maximum results")
    offset: int | None = Field(default=None, description="Result offset")
    min_importance: float | None = Field(default=None, description="Minimum importance threshold")
    use_hybrid: bool | None = Field(default=None, description="Enable hybrid search signals")
    use_cascade: bool | None = Field(default=None, description="Enable cascade search across related memories")
    cascade_depth: int | None = Field(default=None, description="Cascade depth")
    cascade_limit: int | None = Field(default=None, description="Cascade limit")
    min_score: float | None = Field(default=None, description="Minimum semantic similarity score")
    provider: str | None = Field(default=None, description="Embedder provider name for semantic search")
    category: str | list[str] | None = Field(default=None, description="Filter by category (single value or list)")
    scope: str | None = Field(default=None, description="Filter by scope")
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
        description="Question-to-statement query rewriting (statement + content-core variants merged per signal). "
        "None resolves via FORESIGHT_QUERY_REWRITE (on by default); False restores legacy behavior.",
    )
    max_rewrite_variants: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="Maximum query variants per search (original + rewrites)",
    )
    agent_id: str | None = Field(default=None, description="Namespace lane filter (own lane + shared 'default')")
    project: str | None = Field(default=None, description="Project namespace lane filter (own lane + shared 'default')")


class ReflectBody(BaseModel):
    """Body for ``POST /reflect`` — mirrors the ``reflect`` MCP tool."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    question: str = Field(..., description="Question or topic to reflect on")
    max_memories: int = Field(default=8, ge=1, le=50, description="Maximum memories to consider")
    include_archived: bool = Field(default=False, description="Include archived memories")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    project: str | None = Field(default=None, description="Optional project namespace lane")


class MentalModelBody(BaseModel):
    """Body for ``POST /mental-models`` — mirrors ``manage_mental_models``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    action: Literal["list", "refresh", "delete", "pin", "unpin"] = Field(description="Action to perform")
    model_id: str | None = Field(default=None, description="Mental model ID for refresh/delete/unpin")
    question: str | None = Field(default=None, description="Question text for pin")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    limit: int = Field(default=50, ge=1, le=250, description="Maximum models to return for list")


class CurateObservationsBody(BaseModel):
    """Body for ``POST /observations/curate`` — mirrors ``curate_observations``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    category: str | None = Field(default=None, description="Optional category filter for the memory scan")
    limit: int = Field(default=200, ge=1, le=1000, description="Maximum memories to scan")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    project: str | None = Field(default=None, description="Optional project namespace lane")


class CrystallizeSkillsBody(BaseModel):
    """Body for ``POST /skills/crystallize``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    min_successes: int | None = Field(default=None, ge=1, description="Minimum successful episodes threshold")
    limit: int = Field(default=50, ge=1, le=200, description="Maximum observations to inspect")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    project: str | None = Field(default=None, description="Optional project namespace lane")


class InjectBody(BaseModel):
    """Body for ``POST /inject`` — mirrors ``inject_context``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    conversation_text: str = Field(..., description="Current conversation text to analyze")
    max_memories: int = Field(default=5, description="Maximum memories to return")
    min_relevance: float = Field(default=0.01, description="Minimum relevance score threshold")
    include_details: bool = Field(default=False, description="Return structured details instead of text")
    max_chars: int | None = Field(default=None, description="Character budget for the payload")
    agent_id: str | None = Field(default=None, description="Optional agent namespace lane")
    project: str | None = Field(default=None, description="Optional project namespace lane")


class TemporalQueryBody(BaseModel):
    """Body for ``POST /memories/temporal`` — mirrors ``query_memories_temporal``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    window: Literal["today", "week", "month", "year"] | None = Field(
        default=None, description="Time window for retrieval"
    )
    trend: str | None = Field(default=None, description="Filter by trend (stable/strengthening/weakening/stale)")
    category: str | None = Field(default=None, description="Category filter")
    limit: int | None = Field(default=None, ge=1, le=_MAX_LIST_LIMIT, description="Max results")
    as_of: str | None = Field(
        default=None,
        description="ISO-8601 instant for bitemporal point-in-time reconstruction. "
        "Takes precedence over window and trend.",
    )

    @field_validator("as_of")
    @classmethod
    def _validate_as_of(cls, value: str | None) -> str | None:
        """Reject an unparseable instant as 422 instead of answering from the present."""
        if value is not None:
            server._parse_as_of(value)
        return value


class ReprocessBody(BaseModel):
    """Body for ``POST /admin/raw-events/reprocess`` — mirrors ``reprocess_raw_events``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    window_start: str | None = Field(default=None, description="ISO-8601 start of the reprocess window (inclusive)")
    window_end: str | None = Field(default=None, description="ISO-8601 end of the reprocess window (inclusive)")

    @field_validator("window_start", "window_end")
    @classmethod
    def _validate_window(cls, value: str | None) -> str | None:
        if value is not None:
            server._parse_as_of(value)
        return value


class CreateDocumentBody(BaseModel):
    """Body for ``POST /documents`` — mirrors ``create_document``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    title: str = Field(..., description="Human-readable document title")
    content: str = Field(..., description="Raw source text")
    source: str = Field(
        default="note",
        description="Source type: transcript/article/journal/note/email/other",
    )
    metadata: dict[str, Any] | None = Field(default=None, description="Optional JSON-serializable metadata")
    char_budget: int | None = Field(default=None, ge=100, le=8000, description="Soft max chars per chunk")


class IngestDocumentFileBody(BaseModel):
    """Body for ``POST /documents/ingest`` — file ingestion (PDF/OCR/text)."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    path: str = Field(..., description="Server-local filesystem path to the file")
    title: str | None = Field(default=None, description="Human-readable title; defaults to file stem")
    source: str | None = Field(default=None, description="Source type; defaults to pdf/document")
    char_budget: int | None = Field(default=None, ge=100, le=8000, description="Soft max chars per chunk")
    metadata: dict[str, Any] | None = Field(default=None, description="Optional JSON-serializable metadata")


class ProcessTranscriptBody(BaseModel):
    """Body for ``POST /session/transcript`` — mirrors ``process_session_transcript``."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    session_id: str = Field(..., description="Unique session identifier")
    messages: list[dict[str, Any]] = Field(..., description="Conversation messages [{role, content}]")
    project_path: str | None = Field(default=None, description="Optional project path for context")
    user_id: str | None = Field(default=None, description="Optional user ID override")
    infer: bool = Field(default=True, description="False stores the transcript verbatim")
    instructions: str | None = Field(default=None, description="Advisory extraction guidance")


class BatchStoreBody(BaseModel):
    """Body for ``POST /memories/batch`` — N independent stores."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    items: list[StoreMemoryBody] = Field(
        ...,
        min_length=1,
        max_length=_MAX_BATCH_ITEMS,
        description="Memories to store (1-100 items)",
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": {"message": message}}, status_code=status)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


def _authenticate(request: Request) -> tuple[User | None, JSONResponse | None]:
    """Authenticate the request the same way the MCP stack does.

    Returns ``(user, error_response)`` — exactly one is set. ``user`` is None
    when auth is disabled (unauthenticated requests proceed with the default
    identity, matching ``AuthMiddleware`` when its gate is off).
    """
    if not _should_require_api_key():
        return None, None

    token = request.headers.get("x-api-key") or _bearer_token(request)
    if not token:
        return None, _error(
            401,
            "Authentication required: provide Authorization: Bearer <token> or X-API-Key header",
        )

    manager = get_auth_manager()
    user = manager.authenticate_api_key(token) or manager.validate_session(token)
    if not user:
        return None, _error(401, "Invalid or expired credentials")
    return user, None


def _resolve_identity(request: Request) -> tuple[str | None, str, JSONResponse | None]:
    """Resolve user_id / tenant_id from headers with TenantMiddleware sanitization."""
    raw_user = request.headers.get("x-user-id")
    raw_tenant = request.headers.get("x-tenant-id")

    user_id = _sanitize_id(raw_user) if raw_user else None
    if raw_user and user_id is None:
        return None, "", _error(400, "Invalid X-User-Id: must be 1-64 alphanumeric/underscore/hyphen characters")

    if raw_tenant:
        tenant_id = _sanitize_id(raw_tenant)
        if tenant_id is None:
            return (
                None,
                "",
                _error(
                    400,
                    "Invalid X-Tenant-Id: must be 1-64 alphanumeric/underscore/hyphen characters",
                ),
            )
    else:
        tenant_id = DEFAULT_ACCOUNT_ID

    return user_id, tenant_id, None


def _authorize_tenant(user: User | None, tenant_id: str) -> JSONResponse | None:
    if user is not None and not get_auth_manager().validate_user_tenant_access(user, tenant_id):
        return _error(403, f"Tenant access denied for tenant '{tenant_id}'")
    return None


# Skill review statuses expose material a normal read never returns: staged
# skill bodies, retired or declined drafts, and their provenance.
_REVIEW_ONLY_STATUSES = frozenset({"pending", "retired", "declined", "all"})


def _require_review_privilege(user: User | None) -> JSONResponse | None:
    """Reject review-queue access from a non-admin principal.

    An API key grants a tenant and ``X-User-Id`` selects a user inside it, so
    the tenant check cannot separate a user's review queue from ordinary read
    traffic. Review data therefore needs a stronger principal than a plain
    user key. Local unauthenticated mode has no principals to separate and
    stays open, which is what the CLI and single-user deployments use.
    """
    if user is None or user.role is Role.ADMIN:
        return None
    return _error(403, "Admin role required to access review data")


def _authorize_skill_read(user: User | None, user_id: str | None, tenant_id: str) -> JSONResponse | None:
    """Check the tenant, then that a user key only reads its own skills.

    Skill bodies are instructions the caller's agent executes, so a
    caller-selected ``X-User-Id`` is a prompt-injection surface rather than
    just a namespace. Memory reads stay tenant-scoped by contract; skills need
    the caller's own id, an admin principal, or the unauthenticated
    single-user mode.
    """
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err
    # An omitted X-User-Id resolves to the default owner further down the
    # handler, so the id that gets authorised has to be the effective one.
    effective_user_id = user_id or DEFAULT_USER_ID
    if user is None or user.role is Role.ADMIN or effective_user_id == user.user_id:
        return None
    return _error(403, "Admin role required to read another user's skills")


async def _parse_json_body(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        body = json.loads(await request.body())
    except (UnicodeDecodeError, ValueError):
        return None, _error(400, "Request body must be valid JSON")
    if not isinstance(body, dict):
        return None, _error(400, "Request body must be a JSON object")
    return body, None


def _tool_json(result: str, *, success_status: int = 200) -> JSONResponse:
    """Convert a tool-function return value into an HTTP response.

    Tool handlers return JSON strings (``{"ok": true/false, ...}``) or legacy
    plain-text strings. ``ok: false`` maps to 400; a "not found" **error
    message** maps to 404.

    The wording is only ever tested against an error message or a plain-text
    result, never against a decoded payload: a successful listing whose memory
    content happens to contain "not found" is a 200, not a 404.
    """
    if not isinstance(result, str):
        return JSONResponse(result, status_code=success_status)

    try:
        data: Any = json.loads(result)
    except (TypeError, ValueError):
        data = None

    if not isinstance(data, (dict, list)):
        # Legacy plain-text return value — wording is the only signal available.
        lowered = result.lower()
        if result.startswith("Error") or "not found" in lowered:
            return _error(404 if "not found" in lowered else 400, result)
        return JSONResponse({"ok": True, "result": result}, status_code=success_status)

    if isinstance(data, dict) and data.get("ok") is False:
        error = data.get("error") or {}
        message = error.get("message", "request failed") if isinstance(error, dict) else str(error)
        return _error(404 if "not found" in message.lower() else 400, message)

    return JSONResponse(data, status_code=success_status)


async def _validated_body(request: Request, model: type[BaseModel]) -> tuple[Any, JSONResponse | None]:
    body, err = await _parse_json_body(request)
    if err is not None:
        return None, err
    if body is None:
        # Unreachable given _parse_json_body's contract, but it is what lets the
        # type checker see `body` as a mapping at the call below.
        return None, _error(400, "Request body must be a JSON object")
    try:
        return model(**body), None
    except Exception as exc:
        return None, _error(422, f"Invalid request body: {exc}")


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------


async def _handle_store_memory(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, StoreMemoryBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.manage_memories,
            server.ManageMemoriesParams(
                user_id=user_id,
                action="store",
                content=body.content,
                category=body.category,
                scope=body.scope,
                retention=body.retention,
                importance=body.importance,
                tags=body.tags,
                is_sensitive=body.is_sensitive,
                emotional_context=body.emotional_context,
                metrics=body.metrics,
                relation_type=body.relation_type,
                related_memory_id=body.related_memory_id,
                expires_at=body.expires_at,
                memory_type=body.memory_type,
                auto_tag=body.auto_tag,
                agent_id=body.agent_id,
                project=body.project,
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result, success_status=201)


def _store_one(user_id: str | None, tenant_id: str, body: StoreMemoryBody) -> str:

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        return server.manage_memories(
            server.ManageMemoriesParams(
                user_id=user_id,
                action="store",
                content=body.content,
                category=body.category,
                scope=body.scope,
                retention=body.retention,
                importance=body.importance,
                tags=body.tags,
                is_sensitive=body.is_sensitive,
                emotional_context=body.emotional_context,
                metrics=body.metrics,
                relation_type=body.relation_type,
                related_memory_id=body.related_memory_id,
                expires_at=body.expires_at,
                memory_type=body.memory_type,
                auto_tag=body.auto_tag,
                agent_id=body.agent_id,
                project=body.project,
            )
        )
    finally:
        reset_tenant_context()


async def _handle_batch_store(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, BatchStoreBody)
    if err:
        return err

    results = []
    for index, item in enumerate(body.items):
        try:
            result = await run_in_threadpool(_store_one, user_id, tenant_id, item)
            parsed: Any = None
            with contextlib.suppress(TypeError, ValueError):
                parsed = json.loads(result)
            if isinstance(parsed, dict) and parsed.get("ok") is False:
                message = (parsed.get("error") or {}).get("message", "store failed")
                results.append({"index": index, "ok": False, "error": message})
            elif isinstance(result, str) and result.startswith("Error"):
                results.append({"index": index, "ok": False, "error": result})
            else:
                memory_id = parsed.get("memory_id") if isinstance(parsed, dict) else None
                if memory_id is None and isinstance(result, str):
                    match = re.search(r"Stored memory\s+(\S+?)\.", result)
                    if match:
                        memory_id = match.group(1)
                results.append({"index": index, "ok": True, "memory_id": memory_id})
        except Exception as exc:
            # Batch isolation: one failing item must not abort the rest.
            results.append({"index": index, "ok": False, "error": str(exc)})

    all_ok = all(r["ok"] for r in results)
    return JSONResponse(
        {"ok": all_ok, "action": "batch_store", "count": len(results), "results": results},
        status_code=200,
    )


async def _handle_temporal_query(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, TemporalQueryBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.query_memories_temporal,
            server.QueryMemoriesTemporalParams(
                options=server.TemporalWindow(**body.model_dump(exclude_none=True)), user_id=user_id
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_list_memories(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    try:
        limit = min(max(int(request.query_params.get("limit", "50")), 1), _MAX_LIST_LIMIT)
        offset = max(int(request.query_params.get("offset", "0")), 0)
    except ValueError:
        return _error(400, "limit and offset must be integers")

    q = request.query_params.get("q", "")
    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        if q:
            result = await run_in_threadpool(
                server.search_memories,
                server.SearchMemoriesParams(user_id=user_id, query_type="keyword", query=q, limit=limit, offset=offset),
            )
        else:
            result = await run_in_threadpool(
                server.search_memories,
                server.SearchMemoriesParams(user_id=user_id, query_type="list", limit=limit, offset=offset),
            )
    finally:
        reset_tenant_context()

    try:
        items = json.loads(result) if isinstance(result, str) else result
    except (TypeError, ValueError):
        items = None
    if isinstance(items, list):
        return JSONResponse({"ok": True, "items": items, "count": len(items)})
    return _tool_json(result)


async def _handle_patch_memory(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, UpdateMemoryBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.manage_memories,
            server.ManageMemoriesParams(
                user_id=user_id,
                action="update",
                memory_id=request.path_params["memory_id"],
                content=body.content,
                category=body.category,
                scope=body.scope,
                retention=body.retention,
                tags=body.tags,
                is_sensitive=body.is_sensitive,
                relation_type=body.relation_type,
                related_memory_id=body.related_memory_id,
                importance=body.importance,
                emotional_context=body.emotional_context,
                metrics=body.metrics,
                expires_at=body.expires_at,
                memory_type=body.memory_type,
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_delete_memory(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    archive = request.query_params.get("archive", "").lower() in ("1", "true")

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.manage_memories,
            server.ManageMemoriesParams(
                user_id=user_id, action="archive" if archive else "delete", memory_id=request.path_params["memory_id"]
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_search(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, SearchBody)
    if err:
        return err

    options = server.SearchOptions(**body.model_dump(exclude_none=True))
    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.search_memories, server.SearchMemoriesParams(user_id=user_id, options=options)
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_reflect(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, ReflectBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.reflect,
            server.ReflectParams(
                question=body.question,
                user_id=user_id,
                max_memories=body.max_memories,
                include_archived=body.include_archived,
                agent_id=body.agent_id,
                project=body.project,
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_manage_mental_models(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, MentalModelBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.manage_mental_models,
            server.ManageMentalModelsParams(
                user_id=user_id,
                action=body.action,
                model_id=body.model_id,
                question=body.question,
                agent_id=body.agent_id,
                limit=body.limit,
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_curate_observations(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, CurateObservationsBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.curate_observations,
            user_id=user_id,
            category=body.category,
            limit=body.limit,
            agent_id=body.agent_id,
            project=body.project,
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


def _parse_skill_list_query(request: Request) -> tuple[str, int] | Response:
    """Return the validated ``status``/``limit`` filters, or the 400 response for a bad one."""
    status = request.query_params.get("status", "approved")
    if status not in ("approved", "pending", "retired", "declined", "all"):
        return _error(400, "status must be one of: approved, pending, retired, declined, all")
    limit = 50
    limit_raw = request.query_params.get("limit")
    if limit_raw is not None:
        try:
            limit = max(1, min(int(limit_raw), _MAX_LIST_LIMIT))
        except ValueError:
            return _error(400, "limit must be an integer")
    return status, limit


async def _handle_list_skills(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    scope_err = _authorize_skill_read(user, user_id, tenant_id)
    if scope_err:
        return scope_err

    parsed = _parse_skill_list_query(request)
    if isinstance(parsed, Response):
        return parsed
    status, limit = parsed
    if status in _REVIEW_ONLY_STATUSES:
        privilege_err = _require_review_privilege(user)
        if privilege_err:
            return privilege_err
    agent_id = request.query_params.get("agent_id") or None
    project = request.query_params.get("project") or None

    uid = user_id or DEFAULT_USER_ID
    set_current_user_id(uid)
    set_current_account_id(tenant_id)
    try:
        skills = await run_in_threadpool(
            _list_skills,
            server.UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project),
            status=status,
            limit=limit,
        )
    finally:
        reset_tenant_context()
    return JSONResponse({"ok": True, "status": status, "count": len(skills), "skills": skills})


async def _handle_get_skill(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    scope_err = _authorize_skill_read(user, user_id, tenant_id)
    if scope_err:
        return scope_err

    skill_name = request.path_params["skill_name"]
    agent_id = request.query_params.get("agent_id") or None
    project = request.query_params.get("project") or None
    uid = user_id or DEFAULT_USER_ID
    set_current_user_id(uid)
    set_current_account_id(tenant_id)
    try:
        skill = await run_in_threadpool(
            _load_skill,
            skill_name,
            server.UserScope(user_id=uid, tenant_id=tenant_id, agent_id=agent_id, project=project),
        )
    finally:
        reset_tenant_context()
    if skill is None:
        return _error(404, f"Approved skill {skill_name!r} not found")
    return JSONResponse({"ok": True, "skill": skill})


async def _handle_crystallize_skills(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    # Crystallization stages pending skills for the named user, and pending
    # skills are admin-readable review data (see _require_review_privilege);
    # the write side is gated the same way so a user key cannot fill a review
    # queue it cannot read.
    privilege_err = _require_review_privilege(user)
    if privilege_err:
        return privilege_err

    body, err = await _validated_body(request, CrystallizeSkillsBody)
    if err:
        return err

    uid = user_id or DEFAULT_USER_ID
    set_current_user_id(uid)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            _crystallize_skills,
            server.UserScope(user_id=uid, tenant_id=tenant_id, agent_id=body.agent_id, project=body.project),
            min_successes=body.min_successes,
            limit=body.limit,
        )
    finally:
        reset_tenant_context()
    return JSONResponse({"ok": True, **result})


async def _handle_inject(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, InjectBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.inject_context,
            server.InjectContextParams(
                user_id=user_id,
                conversation_text=body.conversation_text,
                max_memories=body.max_memories,
                min_relevance=body.min_relevance,
                include_details=body.include_details,
                max_chars=body.max_chars,
                agent_id=body.agent_id,
                project=body.project,
            ),
        )
    finally:
        reset_tenant_context()

    try:
        data = json.loads(result) if isinstance(result, str) else result
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        return JSONResponse(data)
    return JSONResponse({"formatted": str(result)})


async def _handle_session_transcript(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, ProcessTranscriptBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.process_session_transcript,
            server.ProcessSessionTranscriptParams(
                session_id=body.session_id,
                messages=body.messages,
                project_path=body.project_path,
                user_id=body.user_id or user_id,
                infer=body.infer,
                instructions=body.instructions,
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_create_document(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, CreateDocumentBody)
    if err:
        return err

    create_kwargs: dict[str, Any] = {
        "title": body.title,
        "content": body.content,
        "user_id": user_id,
        "source": body.source,
        "metadata": body.metadata,
    }
    if body.char_budget is not None:
        create_kwargs["char_budget"] = body.char_budget

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(server.create_document, server.CreateDocumentParams(**create_kwargs))
    finally:
        reset_tenant_context()
    return _tool_json(result, success_status=201)


async def _handle_ingest_document_file(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, IngestDocumentFileBody)
    if err:
        return err

    ingest_options = DocumentIngestOptions(
        title=body.title,
        user_id=user_id,
        source=body.source,
        char_budget=body.char_budget,
        metadata=body.metadata,
    )

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(ingest_document_file, body.path, ingest_options)
    except DocumentIngestionError as exc:
        return _error(422, str(exc))
    finally:
        reset_tenant_context()
    return _tool_json(result, success_status=201)


async def _handle_get_document(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.get_document,
            document_id=request.path_params["document_id"],
            user_id=user_id,
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_profile(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    try:
        max_static = int(request.query_params.get("max_static_memories", "20"))
        max_dynamic = int(request.query_params.get("max_dynamic_memories", "10"))
        format_prompt = request.query_params.get("format_prompt", "").lower() in ("1", "true")
    except ValueError:
        return _error(400, "max_static_memories and max_dynamic_memories must be integers")

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.synthesize_profile,
            server.SynthesizeProfileParams(
                user_id=user_id,
                max_static_memories=max_static,
                max_dynamic_memories=max_dynamic,
                format_prompt=format_prompt,
            ),
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_profile_export(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    raw_fmt = request.query_params.get("format", "json")
    if raw_fmt not in ("json", "markdown"):
        return _error(400, "format must be 'json' or 'markdown'")
    fmt: Literal["json", "markdown"] = "json" if raw_fmt == "json" else "markdown"
    agent_id = request.query_params.get("agent_id") or None
    project = request.query_params.get("project") or None

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.export_profile,
            user_id=user_id,
            output_format=fmt,
            agent_id=agent_id,
            project=project,
        )
    finally:
        reset_tenant_context()
    return _tool_json(result)


async def _handle_reprocess_raw_events(request: Request) -> Response:
    user, auth_err = _authenticate(request)
    if auth_err:
        return auth_err
    user_id, tenant_id, ident_err = _resolve_identity(request)
    if ident_err:
        return ident_err
    tenant_err = _authorize_tenant(user, tenant_id)
    if tenant_err:
        return tenant_err

    body, err = await _validated_body(request, ReprocessBody)
    if err:
        return err

    set_current_user_id(user_id or DEFAULT_USER_ID)
    set_current_account_id(tenant_id)
    try:
        result = await run_in_threadpool(
            server.reprocess_raw_events,
            user_id=user_id,
            tenant_id=tenant_id,
            window_start=body.window_start,
            window_end=body.window_end,
        )
    finally:
        reset_tenant_context()

    if isinstance(result, str):
        with contextlib.suppress(ValueError):
            payload = json.loads(result)
            if isinstance(payload, dict):
                # Zero replayed events is ambiguous: either the window is empty or
                # the raw layer was never written. Report which one the caller got.
                payload["raw_retention_enabled"] = raw_retention_enabled()
                result = json.dumps(payload)
    return _tool_json(result)


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------


def _openapi_spec() -> dict[str, Any]:
    """OpenAPI 3.1 spec generated from the REST request models."""
    schemas: dict[str, Any] = {}
    for model in (
        StoreMemoryBody,
        UpdateMemoryBody,
        SearchBody,
        InjectBody,
        ProcessTranscriptBody,
        ReflectBody,
        MentalModelBody,
        CurateObservationsBody,
        CrystallizeSkillsBody,
        TemporalQueryBody,
        ReprocessBody,
        CreateDocumentBody,
        IngestDocumentFileBody,
        BatchStoreBody,
    ):
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        defs = schema.pop("$defs", {})
        schemas[model.__name__] = schema
        schemas.update(defs)

    def _ref(name: str) -> dict[str, Any]:
        return {"$ref": f"#/components/schemas/{name}"}

    def _body(name: str) -> dict[str, Any]:
        return {
            "required": True,
            "content": {"application/json": {"schema": _ref(name)}},
        }

    def _json_response(description: str) -> dict[str, Any]:
        return {
            "description": description,
            "content": {"application/json": {}},
        }

    def _ok() -> dict[str, Any]:
        return {"200": _json_response("Success")}

    list_params = [
        {
            "name": "q",
            "in": "query",
            "required": False,
            "schema": {"type": "string"},
            "description": "Keyword query; omit for a list scan",
        },
        {
            "name": "limit",
            "in": "query",
            "required": False,
            "schema": {"type": "integer", "minimum": 1, "maximum": _MAX_LIST_LIMIT},
        },
        {"name": "offset", "in": "query", "required": False, "schema": {"type": "integer", "minimum": 0}},
    ]
    profile_params = [
        {"name": "max_static_memories", "in": "query", "required": False, "schema": {"type": "integer"}},
        {"name": "max_dynamic_memories", "in": "query", "required": False, "schema": {"type": "integer"}},
        {"name": "format_prompt", "in": "query", "required": False, "schema": {"type": "boolean"}},
    ]

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Foresight REST API",
            "version": "0.1.0",
            "description": (
                "HTTP REST surface over the Foresight memory server. Each endpoint "
                "wraps the same handler as the equivalent MCP tool, with identical "
                "tenant/user scoping and auth enforcement. Auth: Bearer API key or "
                "session token (Authorization header or X-API-Key). Identity: "
                "X-User-Id / X-Tenant-Id headers."
            ),
        },
        "security": [{"bearerAuth": []}],
        "paths": {
            "/memories": {
                "post": {
                    "summary": "Store a memory",
                    "operationId": "storeMemory",
                    "requestBody": _body("StoreMemoryBody"),
                    "responses": {"201": _json_response("Stored"), **_ok()},
                },
                "get": {
                    "summary": "List or keyword-search memories",
                    "operationId": "listMemories",
                    "parameters": list_params,
                    "responses": _ok(),
                },
            },
            "/memories/batch": {
                "post": {
                    "summary": "Store up to 100 memories",
                    "operationId": "batchStoreMemories",
                    "requestBody": _body("BatchStoreBody"),
                    "responses": _ok(),
                }
            },
            "/memories/temporal": {
                "post": {
                    "summary": "Temporal query, including bitemporal point-in-time reconstruction",
                    "operationId": "queryMemoriesTemporal",
                    "requestBody": _body("TemporalQueryBody"),
                    "responses": _ok(),
                }
            },
            "/memories/{memory_id}": {
                "patch": {
                    "summary": "Update a memory",
                    "operationId": "updateMemory",
                    "parameters": [{"name": "memory_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "requestBody": _body("UpdateMemoryBody"),
                    "responses": _ok(),
                },
                "delete": {
                    "summary": "Delete (or archive) a memory",
                    "operationId": "deleteMemory",
                    "parameters": [
                        {"name": "memory_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {
                            "name": "archive",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "boolean"},
                            "description": "Soft-archive instead of delete",
                        },
                    ],
                    "responses": _ok(),
                },
            },
            "/search": {
                "post": {
                    "summary": "Search memories",
                    "operationId": "searchMemories",
                    "requestBody": _body("SearchBody"),
                    "responses": _ok(),
                }
            },
            "/reflect": {
                "post": {
                    "summary": "Reflect on a question with memory-backed citations",
                    "operationId": "reflect",
                    "requestBody": _body("ReflectBody"),
                    "responses": _ok(),
                }
            },
            "/mental-models": {
                "post": {
                    "summary": "List, refresh, or delete cached mental models",
                    "operationId": "manageMentalModels",
                    "requestBody": _body("MentalModelBody"),
                    "responses": _ok(),
                }
            },
            "/observations/curate": {
                "post": {
                    "summary": "Curate evidence-linked observations from recent memories",
                    "operationId": "curateObservations",
                    "requestBody": _body("CurateObservationsBody"),
                    "responses": _ok(),
                }
            },
            "/skills": {
                "get": {
                    "summary": "List crystallized skills (defaults to approved, signature-verified skills)",
                    "operationId": "listSkills",
                    "parameters": [
                        {
                            "name": "status",
                            "in": "query",
                            "required": False,
                            "schema": {
                                "type": "string",
                                "enum": ["approved", "pending", "retired", "declined", "all"],
                                "default": "approved",
                            },
                        },
                        {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}},
                        {"name": "agent_id", "in": "query", "required": False, "schema": {"type": "string"}},
                        {"name": "project", "in": "query", "required": False, "schema": {"type": "string"}},
                    ],
                    "responses": _ok(),
                }
            },
            "/skills/{skill_name}": {
                "get": {
                    "summary": "Load one approved, signature-verified skill by name or ID",
                    "operationId": "getSkill",
                    "parameters": [
                        {"name": "skill_name", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "agent_id", "in": "query", "required": False, "schema": {"type": "string"}},
                        {"name": "project", "in": "query", "required": False, "schema": {"type": "string"}},
                    ],
                    "responses": _ok(),
                }
            },
            "/skills/crystallize": {
                "post": {
                    "summary": "Evaluate procedural observations and stage qualifying SKILL.md artifacts",
                    "operationId": "crystallizeSkills",
                    "requestBody": _body("CrystallizeSkillsBody"),
                    "responses": _ok(),
                }
            },
            "/inject": {
                "post": {
                    "summary": "Inject context for a conversation",
                    "operationId": "injectContext",
                    "requestBody": _body("InjectBody"),
                    "responses": _ok(),
                }
            },
            "/session/transcript": {
                "post": {
                    "summary": "Process a session transcript and extract memories",
                    "operationId": "processSessionTranscript",
                    "requestBody": _body("ProcessTranscriptBody"),
                    "responses": _ok(),
                }
            },
            "/documents": {
                "post": {
                    "summary": "Ingest a text document and chunk it",
                    "operationId": "createDocument",
                    "requestBody": _body("CreateDocumentBody"),
                    "responses": {"201": _json_response("Created"), **_ok()},
                }
            },
            "/documents/ingest": {
                "post": {
                    "summary": "Ingest a PDF, image (OCR), or text file as a document",
                    "operationId": "ingestDocumentFile",
                    "requestBody": _body("IngestDocumentFileBody"),
                    "responses": {"201": _json_response("Created"), **_ok()},
                }
            },
            "/documents/{document_id}": {
                "get": {
                    "summary": "Fetch a stored document",
                    "operationId": "getDocument",
                    "parameters": [
                        {"name": "document_id", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": _ok(),
                }
            },
            "/profile": {
                "get": {
                    "summary": "Build the user profile (static + dynamic layers)",
                    "operationId": "getProfile",
                    "parameters": profile_params,
                    "responses": _ok(),
                }
            },
            "/profile/export": {
                "get": {
                    "summary": "Export the user profile as a signed portable document",
                    "description": "Versioned document with the synthesized profile plus "
                    "mental models and active observations, HMAC-signed for offline "
                    "verification via foresight.profile_export.verify_document.",
                    "operationId": "exportProfile",
                    "parameters": [
                        {
                            "name": "format",
                            "in": "query",
                            "schema": {"type": "string", "enum": ["json", "markdown"], "default": "json"},
                        },
                        {"name": "agent_id", "in": "query", "schema": {"type": "string"}},
                        {"name": "project", "in": "query", "schema": {"type": "string"}},
                    ],
                    "responses": _ok(),
                }
            },
            "/admin/raw-events/reprocess": {
                "post": {
                    "summary": "Rebuild derived memories from the append-only raw-events layer",
                    "description": "Idempotent: replaying the same window relies on dedupe and "
                    "never creates duplicates. No-op unless the server runs with "
                    "``FORESIGHT_RAW_RETENTION`` enabled; the response reports "
                    "``raw_retention_enabled`` so a zero-work result is interpretable.",
                    "operationId": "reprocessRawEvents",
                    "requestBody": _body("ReprocessBody"),
                    "responses": _ok(),
                }
            },
        },
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
            },
            "schemas": schemas,
        },
    }


async def _handle_openapi(_request: Request) -> Response:
    return JSONResponse(_openapi_spec())


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

# Registration order matters: /memories/batch must precede /memories/{memory_id}.
_ROUTES: tuple[tuple[str, list[str], str, Any], ...] = (
    ("/openapi.json", ["GET"], "rest_openapi", _handle_openapi),
    ("/memories", ["POST"], "rest_store_memory", _handle_store_memory),
    ("/memories", ["GET"], "rest_list_memories", _handle_list_memories),
    ("/memories/batch", ["POST"], "rest_batch_store", _handle_batch_store),
    ("/memories/temporal", ["POST"], "rest_temporal_query", _handle_temporal_query),
    ("/memories/{memory_id}", ["PATCH"], "rest_patch_memory", _handle_patch_memory),
    ("/memories/{memory_id}", ["DELETE"], "rest_delete_memory", _handle_delete_memory),
    ("/search", ["POST"], "rest_search", _handle_search),
    ("/reflect", ["POST"], "rest_reflect", _handle_reflect),
    ("/mental-models", ["POST"], "rest_manage_mental_models", _handle_manage_mental_models),
    ("/observations/curate", ["POST"], "rest_curate_observations", _handle_curate_observations),
    ("/skills", ["GET"], "rest_list_skills", _handle_list_skills),
    ("/skills/crystallize", ["POST"], "rest_crystallize_skills", _handle_crystallize_skills),
    ("/skills/{skill_name}", ["GET"], "rest_get_skill", _handle_get_skill),
    ("/inject", ["POST"], "rest_inject", _handle_inject),
    ("/session/transcript", ["POST"], "rest_session_transcript", _handle_session_transcript),
    ("/documents", ["POST"], "rest_create_document", _handle_create_document),
    ("/documents/ingest", ["POST"], "rest_ingest_document_file", _handle_ingest_document_file),
    ("/documents/{document_id}", ["GET"], "rest_get_document", _handle_get_document),
    ("/profile", ["GET"], "rest_profile", _handle_profile),
    ("/profile/export", ["GET"], "rest_profile_export", _handle_profile_export),
    ("/admin/raw-events/reprocess", ["POST"], "rest_reprocess_raw_events", _handle_reprocess_raw_events),
)


def register_rest_routes(mcp: Any) -> None:
    """Mount the REST surface onto the FastMCP server's ASGI app."""
    for path, methods, name, handler in _ROUTES:
        mcp.custom_route(path, methods=methods, name=name, include_in_schema=False)(handler)
