"""Reflect — memory-backed reasoning with citations.

``reflect`` answers a question by running the hybrid retriever and then
synthesizing a concise answer over the retrieved memories. Unlike
``search_memories`` (which returns a raw slice) or ``inject_context``
(which returns context to inject), reflect returns a *conclusion* with
receipts: every claim is anchored to the memory IDs it was drawn from.

Synthesis prefers the configured LLM provider (``FORESIGHT_LLM_*`` env)
and degrades to a deterministic extractive summary when no provider is
configured or the call fails — reflect never hard-fails on LLM outage.

This module also owns the derived-layer stores introduced by later
phases: mental models (cached reflections, ``mental_models`` table) and
evidence-linked observations (``observations`` table). All SQL uses the
portable ``?`` placeholder style translated by the Postgres backend.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from . import llm_client
from .config import DB_PATH
from .connection_pool import get_db_connection, get_pool
from .encryption import decrypt_if_encrypted
from .hybrid_retriever import HybridSearchOptions, get_hybrid_retriever
from .reranker import get_reranker
from .sql_helpers import join_sql_parts, placeholders

logger = logging.getLogger("foresight_reflect")

DEFAULT_MENTAL_MODEL_TTL_DAYS = 30
MENTAL_MODEL_TTL_ENV = "FORESIGHT_MENTAL_MODEL_TTL"

MAX_CITATION_EXCERPT_CHARS = 280
MAX_ANSWER_PROMPT_MEMORIES = 8


# ---------------------------------------------------------------------------
# Connection helper (same fallback shape as ContextBlockAgent._connect)
# ---------------------------------------------------------------------------


def _connect():
    try:
        return get_db_connection()
    except Exception:
        return get_pool(DB_PATH).acquire()


def _fetch_all(sql: str, params: tuple | list = ()) -> list[dict]:
    conn = _connect()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _fetch_one(sql: str, params: tuple | list = ()) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _execute(sql: str, params: tuple | list = ()) -> None:
    conn = _connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Question normalization (shared by reflect + mental models)
# ---------------------------------------------------------------------------

_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")


def question_key(question: str) -> str:
    """Normalize a question into a stable cache key.

    Lowercase, strip punctuation, collapse whitespace — the same
    normalization family ``query_rewrite`` uses for retrieval variants,
    kept dependency-free so it works identically on every backend.
    """
    text = _PUNCT_RE.sub(" ", question.strip().lower())
    return _WS_RE.sub(" ", text).strip()


def mental_model_ttl_days() -> float:
    """``FORESIGHT_MENTAL_MODEL_TTL`` in days (default 30)."""
    raw = os.environ.get(MENTAL_MODEL_TTL_ENV, "").strip()
    if not raw:
        return float(DEFAULT_MENTAL_MODEL_TTL_DAYS)
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %sd", MENTAL_MODEL_TTL_ENV, raw, DEFAULT_MENTAL_MODEL_TTL_DAYS)
        return float(DEFAULT_MENTAL_MODEL_TTL_DAYS)
    return value if value > 0 else float(DEFAULT_MENTAL_MODEL_TTL_DAYS)


# ---------------------------------------------------------------------------
# Reflect core
# ---------------------------------------------------------------------------


def _memory_rows_for_ids(memory_ids: list[str], uid: str, tenant_id: str) -> dict[str, dict]:
    """Fetch liveness metadata for citation validation."""
    if not memory_ids:
        return {}
    id_slots = placeholders(len(memory_ids))
    rows = _fetch_all(
        join_sql_parts(
            "SELECT id, is_ghost, expires_at, is_latest FROM memories WHERE id IN (",
            id_slots,
            ") AND user_id = ? AND tenant_id = ?",
        ),
        (*memory_ids, uid, tenant_id),
    )
    return {row["id"]: row for row in rows}


def _is_live(row: dict | None, now_iso: str, include_archived: bool) -> bool:
    if row is None:
        return False
    if not include_archived and row.get("is_ghost"):
        return False
    expires_at = row.get("expires_at")
    return not (expires_at and str(expires_at) < now_iso)


def _build_citations(results: list[Any], live_ids: set[str]) -> list[dict]:
    citations: list[dict] = []
    for r in results:
        if r.memory_id not in live_ids:
            continue
        excerpt = (r.content or "").strip()
        if len(excerpt) > MAX_CITATION_EXCERPT_CHARS:
            excerpt = excerpt[:MAX_CITATION_EXCERPT_CHARS].rsplit(" ", 1)[0] + "…"
        why = ", ".join(r.source_signals) if r.source_signals else (r.category or "memory")
        citations.append(
            {
                "memory_id": r.memory_id,
                "content_excerpt": excerpt,
                "score": round(float(r.combined_score), 4),
                "why_relevant": why,
            }
        )
    return citations


def _extractive_answer(citations: list[dict]) -> str:
    """Deterministic fallback synthesis — never fails, no LLM required."""
    if not citations:
        return "No relevant memories found to answer this question."
    lines = [f"Based on {len(citations)} memor{'y' if len(citations) == 1 else 'ies'}:"]
    for c in citations[:5]:
        lines.append(f"- [{c['memory_id']}] {c['content_excerpt']}")
    return "\n".join(lines)


def _llm_answer(question: str, citations: list[dict], uid: str, tenant_id: str) -> str | None:
    """Best-effort LLM synthesis. Returns None when unavailable/failing."""
    excerpts = "\n".join(f"[{c['memory_id']}] {c['content_excerpt']}" for c in citations[:MAX_ANSWER_PROMPT_MEMORIES])
    prompt = (
        "Answer the question using ONLY the memories below. Cite each fact "
        "with its [memory_id]. If the memories do not answer the question, "
        "say so plainly. Be concise.\n\n"
        f"Question: {question}\n\nMemories:\n{excerpts}"
    )
    try:
        answer = llm_client.default_llm_call(prompt, tenant_id, uid)
    except Exception as exc:
        logger.info("reflect LLM synthesis unavailable, using extractive fallback: %s", exc)
        return None
    cleaned = str(answer).strip()
    return cleaned or None


@dataclass(frozen=True)
class UserScope:
    """Whose memories are being read, and from which namespace lane.

    ``user_id``/``tenant_id`` are the isolation pair every memory query needs;
    ``agent_id``/``project`` optionally narrow the read to one lane. They are
    always supplied together, so they travel as one value.
    """

    user_id: str
    tenant_id: str
    agent_id: str | None = None
    project: str | None = None


def reflect(
    question: str,
    scope: UserScope,
    *,
    max_memories: int = 8,
    include_archived: bool = False,
) -> dict[str, Any]:
    """Answer ``question`` from the user's memories with citations.

    Returns a dict with ``answer``, ``citations``, ``memories_considered``,
    ``tokens_used``, ``cached`` and ``synthesized_by`` keys. Never raises
    for retrieval or synthesis failures — degradation is reported in-band.
    """
    user_id = scope.user_id
    tenant_id = scope.tenant_id
    agent_id = scope.agent_id
    project = scope.project
    t0 = time.perf_counter()
    retriever = get_hybrid_retriever()
    search_options: dict[str, Any] = {}
    if agent_id is not None or project is not None:
        search_options["agent_id"] = agent_id
        search_options["project"] = project
    result = retriever.search(
        question,
        user_id,
        options=HybridSearchOptions(
            tenant_id=tenant_id,
            limit=max(1, int(max_memories)),
            min_importance=0.0,
            use_graph=True,
            use_temporal=True,
            **search_options,
        ),
    )

    now_iso = datetime.now(UTC).isoformat()
    candidates = result.results[: max(1, int(max_memories))]
    rows = _memory_rows_for_ids([r.memory_id for r in candidates], user_id, tenant_id)
    live_ids = {mid for mid, row in rows.items() if _is_live(row, now_iso, include_archived)}
    citations = _build_citations(candidates, live_ids)

    answer: str | None = None
    synthesized_by = "extractive"
    if citations:
        answer = _llm_answer(question, citations, user_id, tenant_id)
        if answer is not None:
            synthesized_by = "llm"
    if answer is None:
        answer = _extractive_answer(citations)

    tokens_used = max(1, (len(question) + len(answer) + sum(len(c["content_excerpt"]) for c in citations)) // 4)
    latency_ms = (time.perf_counter() - t0) * 1000

    is_degraded = synthesized_by == "extractive"
    result_payload: dict[str, Any] = {
        "answer": answer,
        "citations": citations,
        "memories_considered": len(candidates),
        "memories_used": len(citations),
        "tokens_used": tokens_used,
        "cached": False,
        "synthesized_by": synthesized_by,
        "latency_ms": round(latency_ms, 2),
        "degraded": is_degraded,
    }
    if is_degraded:
        result_payload["degraded_reason"] = "extractive reflect fallback (LLM synthesis unavailable or unconfigured)"

    return result_payload


# ---------------------------------------------------------------------------
# Mental models (cached reflections)
# ---------------------------------------------------------------------------


def _mental_model_row(row: dict) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "user_id": row["user_id"],
        "namespace_agent_id": row.get("namespace_agent_id"),
        "question_key": row["question_key"],
        "question_text": row["question_text"],
        "answer": row["answer"],
        "citations": json.loads(row["citations_json"] or "[]"),
        "hit_count": row["hit_count"],
        "last_hit_at": row["last_hit_at"],
        "created_at": row["created_at"],
        "expires_at": row.get("expires_at"),
        "stale": bool(row.get("stale", 0)),
        "degraded": bool(row.get("degraded", 0)),
        "synthesized_by": row.get("synthesized_by"),
        "pinned": bool(row.get("pinned", 0)),
        "refresh_watermark": row.get("refresh_watermark"),
    }


def lookup_mental_model(
    qkey: str,
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
) -> dict | None:
    """Fetch a non-expired mental model for (tenant, user, question_key, agent lane)."""
    now_iso = datetime.now(UTC).isoformat()
    if agent_id is None:
        row = _fetch_one(
            "SELECT * FROM mental_models WHERE tenant_id = ? AND user_id = ? AND question_key = ? "
            "AND namespace_agent_id IS NULL AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY last_hit_at DESC LIMIT 1",
            (tenant_id, user_id, qkey, now_iso),
        )
    else:
        row = _fetch_one(
            "SELECT * FROM mental_models WHERE tenant_id = ? AND user_id = ? AND question_key = ? "
            "AND namespace_agent_id = ? AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY last_hit_at DESC LIMIT 1",
            (tenant_id, user_id, qkey, agent_id, now_iso),
        )
    return _mental_model_row(row) if row else None


def touch_mental_model(model_id: str) -> None:
    now_iso = datetime.now(UTC).isoformat()
    _execute(
        "UPDATE mental_models SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
        (now_iso, model_id),
    )


def store_mental_model(
    question: str,
    result: dict[str, Any],
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
) -> str:
    """Upsert a mental model for a reflect result. Returns the model id.

    Pinned models (standing questions) never expire: an existing ``pinned``
    row keeps ``expires_at = NULL`` across reflect-driven upserts. Use
    :func:`pin_question` to set the flag.
    """
    qkey = question_key(question)
    now = datetime.now(UTC)
    now_iso = now.isoformat()
    expires_at: str | None = (now + timedelta(days=mental_model_ttl_days())).isoformat()
    citations_json = json.dumps(result.get("citations", []))
    # namespace_agent_id is nullable and NULLs never satisfy a UNIQUE/ON
    # CONFLICT match, so upsert is done as lookup-then-update-or-insert.
    if agent_id is None:
        existing = _fetch_one(
            "SELECT id, pinned FROM mental_models WHERE tenant_id = ? AND user_id = ? AND question_key = ? "
            "AND namespace_agent_id IS NULL",
            (tenant_id, user_id, qkey),
        )
    else:
        existing = _fetch_one(
            "SELECT id, pinned FROM mental_models WHERE tenant_id = ? AND user_id = ? AND question_key = ? "
            "AND namespace_agent_id = ?",
            (tenant_id, user_id, qkey, agent_id),
        )
    was_pinned = bool(existing and existing.get("pinned"))
    if was_pinned:
        expires_at = None
    degraded = 1 if result.get("degraded") else 0
    synthesized_by = result.get("synthesized_by")
    if existing:
        _execute(
            "UPDATE mental_models SET question_text = ?, answer = ?, citations_json = ?, "
            "expires_at = ?, stale = 0, last_hit_at = ?, degraded = ?, synthesized_by = ?, "
            "refresh_watermark = ? WHERE id = ?",
            (
                question,
                result.get("answer", ""),
                citations_json,
                expires_at,
                now_iso,
                degraded,
                synthesized_by,
                now_iso,
                existing["id"],
            ),
        )
        return existing["id"]
    model_id = hashlib.sha256(f"{tenant_id}:{user_id}:{agent_id or ''}:{qkey}".encode()).hexdigest()[:16]
    _execute(
        """INSERT INTO mental_models
        (id, tenant_id, user_id, namespace_agent_id, question_key, question_text,
         answer, citations_json, hit_count, last_hit_at, created_at, expires_at, stale,
         degraded, synthesized_by, refresh_watermark)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 0, ?, ?, ?)""",
        (
            model_id,
            tenant_id,
            user_id,
            agent_id,
            qkey,
            question,
            result.get("answer", ""),
            citations_json,
            now_iso,
            now_iso,
            expires_at,
            degraded,
            synthesized_by,
            now_iso,
        ),
    )
    return model_id


def mental_model_citations_valid(model: dict, *, user_id: str, tenant_id: str, include_archived: bool = False) -> bool:
    """True when every cited memory still exists, is in-scope, and is live."""
    citations = model.get("citations") or []
    if not citations:
        return True
    # memory_id is a UUID string in storage; str() pins that for the checker
    # (the raw values are untyped dict entries).
    ids: list[str] = [str(c["memory_id"]) for c in citations if isinstance(c, dict) and c.get("memory_id")]
    if not ids:
        return True
    rows = _memory_rows_for_ids(ids, user_id, tenant_id)
    now_iso = datetime.now(UTC).isoformat()
    for mid in ids:
        if not _is_live(rows.get(mid), now_iso, include_archived):
            return False
        if rows[mid].get("is_latest") == 0:
            return False
    return True


def mark_mental_models_stale(memory_ids: list[str], *, user_id: str, tenant_id: str) -> int:
    """Flag mental models citing any of ``memory_ids`` as stale.

    Called when a memory is superseded or archived so the next reflect hit
    recomputes lazily instead of serving receipts that no longer resolve.
    """
    if not memory_ids:
        return 0
    # citations_json is a JSON array of objects; match on the memory_id text.
    like_clauses = " OR ".join(["citations_json LIKE ?" for _ in memory_ids])
    params: list[Any] = [f'%"memory_id": "{mid}"%' for mid in memory_ids]
    # Some rows serialize without the space after the colon — cover both.
    like_clauses2 = " OR ".join(["citations_json LIKE ?" for _ in memory_ids])
    params2: list[Any] = [f'%"memory_id":"{mid}"%' for mid in memory_ids]
    sql = join_sql_parts(
        "UPDATE mental_models SET stale = 1 WHERE tenant_id = ? AND user_id = ? ",
        "AND stale = 0 AND ((",
        like_clauses,
        ") OR (",
        like_clauses2,
        "))",
    )
    conn = _connect()
    try:
        cur = conn.execute(sql, (tenant_id, user_id, *params, *params2))
        conn.commit()
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    finally:
        conn.close()


def list_mental_models(
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
    limit: int = 50,
    pinned: bool | None = None,
) -> list[dict]:
    """List cached models, optionally narrowed to standing questions.

    ``pinned=None`` keeps every model; ``pinned=True`` returns only standing
    questions (including stale ones, so callers can see what needs a refresh).
    """
    pinned_frag = ""
    pinned_params: list[Any] = []
    if pinned is not None:
        pinned_frag = "AND pinned = ? "
        pinned_params = [1 if pinned else 0]
    if agent_id is None:
        rows = _fetch_all(
            join_sql_parts(
                "SELECT * FROM mental_models WHERE tenant_id = ? AND user_id = ? AND namespace_agent_id IS NULL ",
                pinned_frag,
                "ORDER BY last_hit_at DESC LIMIT ?",
            ),
            (tenant_id, user_id, *pinned_params, limit),
        )
    else:
        rows = _fetch_all(
            join_sql_parts(
                "SELECT * FROM mental_models WHERE tenant_id = ? AND user_id = ? AND namespace_agent_id = ? ",
                pinned_frag,
                "ORDER BY last_hit_at DESC LIMIT ?",
            ),
            (tenant_id, user_id, agent_id, *pinned_params, limit),
        )
    return [_mental_model_row(r) for r in rows]


def get_mental_model(model_id: str, *, user_id: str, tenant_id: str) -> dict | None:
    """Fetch one mental model by id, scoped to its owner."""
    row = _fetch_one(
        "SELECT * FROM mental_models WHERE id = ? AND tenant_id = ? AND user_id = ?",
        (model_id, tenant_id, user_id),
    )
    return _mental_model_row(row) if row else None


def refresh_mental_model(model_id: str, *, user_id: str, tenant_id: str) -> dict | None:
    """Recompute a mental model from its stored question. Returns updated row."""
    row = _fetch_one(
        "SELECT * FROM mental_models WHERE id = ? AND tenant_id = ? AND user_id = ?",
        (model_id, tenant_id, user_id),
    )
    if not row:
        return None
    model = _mental_model_row(row)
    result = reflect(
        model["question_text"],
        UserScope(user_id=user_id, tenant_id=tenant_id, agent_id=model.get("namespace_agent_id")),
    )
    store_mental_model(
        model["question_text"],
        result,
        user_id=user_id,
        tenant_id=tenant_id,
        agent_id=model.get("namespace_agent_id"),
    )
    return lookup_mental_model(
        model["question_key"],
        user_id=user_id,
        tenant_id=tenant_id,
        agent_id=model.get("namespace_agent_id"),
    )


def delete_mental_model(model_id: str, *, user_id: str, tenant_id: str) -> bool:
    conn = _connect()
    try:
        cur = conn.execute(
            "DELETE FROM mental_models WHERE id = ? AND tenant_id = ? AND user_id = ?",
            (model_id, tenant_id, user_id),
        )
        conn.commit()
        return bool(cur.rowcount)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Standing questions (pinned mental models, FOR-47 / PIX-5043)
# ---------------------------------------------------------------------------

PINNED_REFRESH_MAX_CANDIDATES = 50
PINNED_REFRESH_TOP_K = 5
PINNED_ANSWER_UPDATE_HEADER = "Update"
PINNED_ANSWER_MAX_UPDATES = 5


def _pinned_lane_clause(agent_id: str | None, alias: str = "") -> tuple[str, list]:
    """Lane predicate for pinned models: the caller's lane plus the shared lanes.

    A caller with no agent lane sees only the shared lanes — never another
    agent's standing questions — mirroring ``lookup_mental_model``.
    """
    prefix = f"{alias}." if alias else ""
    shared = f"({prefix}namespace_agent_id IS NULL OR {prefix}namespace_agent_id = 'default')"
    if agent_id is None or agent_id == "default":
        return f"AND {shared}", []
    return (
        f"AND ({prefix}namespace_agent_id = ? OR {shared})",
        [agent_id],
    )


def pin_question(
    question: str,
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Create (or re-pin) a standing question and compute its first answer.

    The model is a normal reflect cache entry with ``pinned=1``: it never
    expires, is served in the static injection lane, and is kept current by
    the delta refresh pass instead of the reflective TTL.
    """
    result = reflect(
        question,
        UserScope(user_id=user_id, tenant_id=tenant_id, agent_id=agent_id),
    )
    model_id = store_mental_model(question, result, user_id=user_id, tenant_id=tenant_id, agent_id=agent_id)
    now_iso = datetime.now(UTC).isoformat()
    _execute(
        "UPDATE mental_models SET pinned = 1, expires_at = NULL, "
        "refresh_watermark = COALESCE(refresh_watermark, ?) WHERE id = ?",
        (now_iso, model_id),
    )
    row = _fetch_one(
        "SELECT * FROM mental_models WHERE id = ? AND tenant_id = ? AND user_id = ?",
        (model_id, tenant_id, user_id),
    )
    return _mental_model_row(row) if row else {"id": model_id}


def unpin_mental_model(model_id: str, *, user_id: str, tenant_id: str) -> bool:
    """Remove the pinned flag; the model rejoins the normal reflective TTL."""
    now = datetime.now(UTC)
    expires_at = (now + timedelta(days=mental_model_ttl_days())).isoformat()
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE mental_models SET pinned = 0, expires_at = ?, refresh_watermark = NULL "
            "WHERE id = ? AND tenant_id = ? AND user_id = ? AND pinned = 1",
            (expires_at, model_id, tenant_id, user_id),
        )
        conn.commit()
        return bool(cur.rowcount)
    finally:
        conn.close()


def list_pinned_mental_models(
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Fresh (non-stale) pinned models for static-lane injection."""
    frag, params = _pinned_lane_clause(agent_id)
    rows = _fetch_all(
        join_sql_parts(
            "SELECT * FROM mental_models WHERE tenant_id = ? AND user_id = ? AND pinned = 1 AND stale = 0 ",
            frag,
            " ORDER BY question_text LIMIT ?",
        ),
        (tenant_id, user_id, *params, limit),
    )
    return [_mental_model_row(r) for r in rows]


def _delta_candidates(*, user_id: str, tenant_id: str, watermark: str, agent_id: str | None) -> list[dict]:
    # mental_models rows do not carry project scoping in the reflect path;
    # memories do, so the delta scan applies the memory namespace clause.
    ns_frag, ns_params = "", []
    if agent_id is not None:
        ns_frag = "AND (m.agent_id = ? OR m.agent_id IS NULL OR m.agent_id = 'default')"
        ns_params = [agent_id]
    rows = _fetch_all(
        join_sql_parts(
            "SELECT m.id, m.content, m.importance, m.created_at FROM memories m "
            "WHERE m.tenant_id = ? AND m.user_id = ? AND m.is_ghost = 0 "
            "AND m.expired_at IS NULL AND m.created_at > ? ",
            ns_frag,
            " ORDER BY m.created_at DESC LIMIT ?",
        ),
        (tenant_id, user_id, watermark, *ns_params, PINNED_REFRESH_MAX_CANDIDATES),
    )
    # Delta excerpts reach rerankers, prompts, and stored citations, so the scan
    # decrypts like every other memory read instead of carrying ciphertext.
    return [
        {**row, "content": decrypt_if_encrypted(row.get("content"), tenant_id=tenant_id, user_id=user_id)}
        for row in rows
    ]


def _gate_delta_memories(
    question: str,
    candidates: list[dict],
) -> list[tuple[dict, float]]:
    """Score delta candidates against the pinned question.

    The cross-encoder reranker is the gate when enabled; without it the
    deterministic fallback keeps the most important recent memories.
    """
    if not candidates:
        return []
    reranker = get_reranker()
    if reranker is not None:
        try:
            scores = reranker.rerank(question, [str(c.get("content") or "") for c in candidates])
            scored = [(c, float(s)) for c, s in zip(candidates, scores, strict=False) if float(s) > 0.0]
            scored.sort(key=lambda pair: pair[1], reverse=True)
            return scored[:PINNED_REFRESH_TOP_K]
        except Exception:
            logger.debug("pinned refresh rerank failed; using deterministic fallback", exc_info=True)
    ranked = sorted(candidates, key=lambda c: float(c.get("importance") or 0.0), reverse=True)
    return [(c, float(c.get("importance") or 0.0)) for c in ranked[:PINNED_REFRESH_TOP_K]]


def _merge_citations(existing: list[dict], gated: list[tuple[dict, float]]) -> list[dict]:
    merged = [c for c in existing if isinstance(c, dict) and c.get("memory_id")]
    seen = {str(c["memory_id"]) for c in merged}
    for mem, score in gated:
        mid = str(mem.get("id") or "")
        if not mid or mid in seen:
            continue
        excerpt = str(mem.get("content") or "").strip()
        if len(excerpt) > MAX_CITATION_EXCERPT_CHARS:
            excerpt = excerpt[:MAX_CITATION_EXCERPT_CHARS].rsplit(" ", 1)[0] + "…"
        merged.append(
            {
                "memory_id": mid,
                "content_excerpt": excerpt,
                "score": round(score, 4),
                "why_relevant": "delta refresh",
            }
        )
        seen.add(mid)
    return merged[-50:]


def _split_answer_updates(answer: str) -> tuple[str, list[str]]:
    """Split a pinned answer into its base text and its update segments."""
    marker = f"\n\n{PINNED_ANSWER_UPDATE_HEADER} ("
    base, *segments = answer.split(marker)
    return base, [f"{PINNED_ANSWER_UPDATE_HEADER} ({segment}" for segment in segments]


def _append_answer_update(prior: str, delta_answer: str, today: str) -> str:
    """Append a delta update, keeping the base answer and the newest updates.

    A pinned answer rides in every session's context block, so its history stays
    bounded: the base answer plus the newest PINNED_ANSWER_MAX_UPDATES segments.
    """
    base, updates = _split_answer_updates(prior)
    updates.append(f"{PINNED_ANSWER_UPDATE_HEADER} ({today}): {delta_answer}")
    kept = updates[-PINNED_ANSWER_MAX_UPDATES:]
    return "\n\n".join(([base] if base else []) + kept)


def refresh_pinned_mental_models(
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
) -> dict[str, int]:
    """Delta-refresh pinned mental models from memories newer than their watermark.

    Stale pinned models get a full recompute (superseded evidence triggers
    refresh); fresh ones only consider memories created after
    ``refresh_watermark``, gated by the cross-encoder reranker when active.
    """
    frag, params = _pinned_lane_clause(agent_id)
    rows = _fetch_all(
        join_sql_parts(
            "SELECT * FROM mental_models WHERE tenant_id = ? AND user_id = ? AND pinned = 1 ",
            frag,
            " ORDER BY question_key",
        ),
        (tenant_id, user_id, *params),
    )
    stats = {"checked": 0, "refreshed": 0, "watermark_only": 0, "recomputed": 0}
    now_iso = datetime.now(UTC).isoformat()
    today = now_iso[:10]
    for row in rows:
        stats["checked"] += 1
        model = _mental_model_row(row)
        model_id = model["id"]
        lane_agent = model.get("namespace_agent_id")
        if model.get("stale"):
            result = reflect(
                model["question_text"],
                UserScope(user_id=user_id, tenant_id=tenant_id, agent_id=lane_agent),
            )
            store_mental_model(
                model["question_text"],
                result,
                user_id=user_id,
                tenant_id=tenant_id,
                agent_id=lane_agent,
            )
            stats["recomputed"] += 1
            continue

        watermark = str(model.get("refresh_watermark") or model.get("created_at") or "1970-01-01T00:00:00+00:00")
        candidates = _delta_candidates(user_id=user_id, tenant_id=tenant_id, watermark=watermark, agent_id=lane_agent)
        gated = _gate_delta_memories(model["question_text"], candidates)
        if not gated:
            _execute(
                "UPDATE mental_models SET refresh_watermark = ? WHERE id = ? AND tenant_id = ? AND user_id = ?",
                (now_iso, model_id, tenant_id, user_id),
            )
            stats["watermark_only"] += 1
            continue

        citations = _merge_citations(model.get("citations") or [], gated)
        citation_dicts = [
            {
                "memory_id": c["memory_id"],
                "content_excerpt": c.get("content_excerpt", ""),
                "score": c.get("score", 0.0),
                "why_relevant": c.get("why_relevant", ""),
            }
            for c in citations
        ]
        delta_answer = _llm_answer(model["question_text"], citation_dicts[-PINNED_REFRESH_TOP_K:], user_id, tenant_id)
        if delta_answer is None:
            delta_answer = _extractive_answer(citation_dicts[-PINNED_REFRESH_TOP_K:])
        prior = str(model.get("answer") or "").strip()
        answer = _append_answer_update(prior, delta_answer, today)
        _execute(
            "UPDATE mental_models SET answer = ?, citations_json = ?, refresh_watermark = ?, "
            "last_hit_at = ?, stale = 0 WHERE id = ? AND tenant_id = ? AND user_id = ?",
            (answer, json.dumps(citations), now_iso, now_iso, model_id, tenant_id, user_id),
        )
        stats["refreshed"] += 1
    return stats
