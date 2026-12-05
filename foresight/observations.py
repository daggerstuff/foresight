"""Evidence-linked observations — recurring patterns distilled from memories.

Observations are the derived layer between raw memories and context blocks:
where a memory records *what happened*, an observation records *what keeps
happening* — a recurring pattern, trend, or contradiction — always anchored
to the memory IDs that support it.

``curate_observations`` scans recent memories for a (tenant, user, category)
scope, runs the enhanced synthesizer's contradiction/trend detection, and
upserts observations. Refinement never overwrites evidence: supporting
memory IDs are unioned, ``version`` increments, and ``last_refined_at``
advances, so the observation's provenance grows monotonically.

All SQL uses the portable ``?`` placeholder style translated by the
Postgres backend, and every read/write filters on ``tenant_id`` +
``user_id``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NamedTuple

from .enhanced_synthesizer import EnhancedMemorySynthesizer
from .memory_types import MemoryObject
from .reflect import UserScope, _connect, _fetch_all, _fetch_one
from .reranker import gate_min_score, rerank_scores
from .semantic_search import (
    cosine_similarity,
    deserialize_vector,
    get_embedder,
    resolve_provider,
    serialize_vector,
)
from .sql_helpers import join_sql_parts, placeholders
from .telemetry import get_telemetry_store

logger = logging.getLogger("foresight_observations")

MIN_CLUSTER_SIZE = 2
MAX_INJECTION_OBSERVATIONS = 3
_RECENCY_HALF_LIFE_DAYS = 30.0
_MAX_SUMMARY_CHARS = 200
_ARCHIVE_LISTENERS: list[Callable[[str, str, str], Any]] = []

# FOR-42 surprise-first consolidation: when set (arg or env), curation keeps
# only the top-N most novel memories instead of the most recent ``limit``.
NOVELTY_TOP_N_ENV = "FORESIGHT_CURATION_NOVELTY_TOP_N"
# Bound on lazy observation-embedding backfill per curation call.
_OBSERVATION_EMBEDDING_BACKFILL_CAP = 100
# Bound on memory ids per embedding lookup.
_MEMORY_EMBEDDING_LOOKUP_CAP = 500


def register_archive_listener(listener: Callable[[str, str, str], Any]) -> None:
    """Register a callback invoked as ``listener(observation_id, user_id, tenant_id)`` on archive."""
    if listener not in _ARCHIVE_LISTENERS:
        _ARCHIVE_LISTENERS.append(listener)


def _execute(sql: str, params: tuple | list = ()) -> None:
    conn = _connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def mark_steps_checked(
    pattern_key: str,
    checked_at: str,
    *,
    user_id: str = "default",
    tenant_id: str = "default",
) -> None:
    """Record that the stored steps were re-derived against the current transcripts.

    last_refined_at says when the observation text last changed, and the
    recency ordering and confidence decay read it that way, so verifying a
    recipe whose text and evidence are unchanged must not move it. This stamp
    is the separate fact the distillation scan compares against episode update
    times when it decides whether the stored steps still describe the sessions
    behind them.
    """
    if not pattern_key or not checked_at:
        return
    _execute(
        "UPDATE observations SET steps_checked_at = ? WHERE tenant_id = ? AND user_id = ? "
        "AND pattern_key = ? AND status <> 'archived' "
        "AND COALESCE(agent_id, 'default') = 'default' AND COALESCE(project, 'default') = 'default' "
        "AND (steps_checked_at IS NULL OR steps_checked_at < ?)",
        (checked_at, tenant_id, user_id, pattern_key, checked_at),
    )


def _observation_row(row: dict) -> dict[str, Any]:
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "user_id": row["user_id"],
        "pattern_key": row.get("pattern_key", ""),
        "observation_text": row["observation_text"],
        "category": row.get("category"),
        "confidence": float(row.get("confidence") or 0.5),
        "supporting_memory_ids": json.loads(row.get("supporting_memory_ids") or "[]"),
        "supporting_episode_ids": json.loads(row.get("supporting_episode_ids") or "[]"),
        "memory_type": row.get("memory_type") or "semantic",
        "evidence_count": int(row.get("evidence_count") or 0),
        "status": row.get("status", "active"),
        "first_seen_at": row["first_seen_at"],
        "last_refined_at": row.get("last_refined_at"),
        "steps_checked_at": row.get("steps_checked_at"),
        "version": int(row.get("version") or 1),
    }


def _memory_objects(rows: list[dict]) -> list[Any]:

    objects = []
    for row in rows:
        try:
            tags = json.loads(row.get("tags") or "[]")
        except (TypeError, ValueError):
            tags = []
        objects.append(
            MemoryObject(
                id=row["id"],
                timestamp=row.get("created_at") or _now_iso(),
                scope=row.get("scope") or "arc",
                retention=row.get("retention") or "long_term",
                content=row.get("content") or "",
                tags=tags if isinstance(tags, list) else [],
            )
        )
    return objects


def _slug(text: str, length: int = 48) -> str:

    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:length] or "pattern"


_PROCEDURAL_CATEGORIES = frozenset({"procedural", "procedure", "workflow", "recipe"})


def _parse_json_obj(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def _procedural_key(row: dict[str, Any]) -> str | None:
    """Derive a stable procedural pattern key for a procedural memory row."""
    if bool(row.get("is_sensitive")):
        return None
    cat = (row.get("category") or "").strip().lower()
    mtype = (row.get("memory_type") or "").strip().lower()
    if mtype != "procedural" and cat not in _PROCEDURAL_CATEGORIES:
        return None

    metrics = _parse_json_obj(row.get("metrics"), {})
    # exp_key is what experience distillation writes; without it every
    # lesson collapses into one shared "procedural:lesson" cluster.
    for key in ("exp_key", "procedure_key", "skill_name", "procedure"):
        val = metrics.get(key)
        if isinstance(val, str) and val.strip():
            return f"procedural:{_slug(val)}"

    tags = _parse_json_obj(row.get("tags"), [])
    for tag in tags:
        if not isinstance(tag, str):
            continue
        low = tag.strip().lower()
        for prefix in ("procedure:", "skill:", "workflow:"):
            if low.startswith(prefix) and len(low) > len(prefix):
                return f"procedural:{_slug(low[len(prefix) :])}"

    if cat and cat not in _PROCEDURAL_CATEGORIES and cat not in ("fact", "general"):
        return f"procedural:{_slug(cat)}"

    content = (row.get("content") or "").strip()
    head = content.splitlines()[0][:64] if content else "procedure"
    return f"procedural:{_slug(head)}"


def _detect_procedural_candidates(rows: list[dict]) -> list[dict[str, Any]]:
    """Cluster procedural memories/episodes into procedural observation candidates."""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        pkey = _procedural_key(row)
        if pkey is None:
            continue
        groups.setdefault(pkey, []).append(row)

    candidates: list[dict[str, Any]] = []
    for pkey, members in groups.items():
        ids = [m["id"] for m in members]
        if len(ids) < MIN_CLUSTER_SIZE:
            continue
        first_text = str(members[0].get("content") or "").strip()
        summary = first_text[:_MAX_SUMMARY_CHARS] + ("..." if len(first_text) > _MAX_SUMMARY_CHARS else "")
        candidates.append(
            {
                "pattern_key": pkey,
                "observation_text": f"Procedural pattern ({pkey.split(':', 1)[-1]}): {summary}",
                "category": "procedural",
                "confidence": min(0.95, 0.5 + 0.08 * len(ids)),
                "supporting_memory_ids": ids,
            }
        )
    return candidates


def _detect_candidates(rows: list[dict]) -> list[dict[str, Any]]:
    """Detect recurring patterns via the enhanced synthesizer.

    Returns candidate dicts: pattern_key, observation_text, category,
    confidence, supporting_memory_ids.
    """

    # The synthesizer embeds memory content in its insights, so sensitive rows
    # must never reach it. Category clusters only carry a count and a category
    # name, and procedural clusters already skip sensitive rows.
    objects = _memory_objects([row for row in rows if not bool(row.get("is_sensitive"))])

    synth = EnhancedMemorySynthesizer()
    candidates: list[dict[str, Any]] = []

    # Procedural pattern clusters (never distill is_sensitive rows).
    procedural_candidates = _detect_procedural_candidates(rows)
    candidates.extend(procedural_candidates)
    procedural_ids = {mid for c in procedural_candidates for mid in c["supporting_memory_ids"]}

    # Recurring category clusters — the base "keeps happening" signal.
    by_category: dict[str, list[dict]] = {}
    for row in rows:
        # Already carried by a procedural candidate (memory_type='procedural'
        # rows are often category='lesson'), so a second cluster would duplicate.
        if row["id"] in procedural_ids:
            continue
        cat = row.get("category") or "general"
        by_category.setdefault(cat, []).append(row)
    for cat, members in by_category.items():
        ids = [m["id"] for m in members]
        if len(ids) < MIN_CLUSTER_SIZE:
            continue
        candidates.append(
            {
                "pattern_key": f"recurring:{cat}",
                "observation_text": (
                    f"Recurring pattern: {len(ids)} memories share category '{cat}'. "
                    "This theme keeps recurring across sessions."
                ),
                "category": cat,
                "confidence": min(0.9, 0.45 + 0.05 * len(ids)),
                "supporting_memory_ids": ids,
            }
        )

    # Synthesizer-driven detection: contradictions and temporal trends,
    # promoted to evidence-linked observations via generated insights.
    if not objects:
        return candidates
    try:
        contradictions = synth._detect_contradictions(objects)
        trends = synth._analyze_temporal_trends(objects)
        insights = synth._generate_insights(objects, contradictions, trends)
    except Exception as exc:
        logger.debug("enhanced pattern detection unavailable: %s", exc)
        return candidates

    for insight in insights:
        if len(insight.evidence_ids) < MIN_CLUSTER_SIZE:
            continue
        candidates.append(
            {
                "pattern_key": f"{insight.insight_type}:{_slug(insight.statement)}",
                "observation_text": insight.statement,
                "category": insight.insight_type,
                "confidence": float(insight.confidence),
                "supporting_memory_ids": list(insight.evidence_ids),
            }
        )
    return candidates


def _embed_observation_text(text: str) -> tuple[str, int, bytes] | None:
    """Embed observation text with the resolved default provider.

    Returns ``(provider, dimension, packed_vector)`` or ``None`` when the
    embedder is unavailable — embedding is best-effort and never blocks
    curation.
    """
    try:
        provider = resolve_provider()
        embedder = get_embedder(provider)
        vec = embedder.embed(text)
        return provider, embedder.dimension, serialize_vector(vec)
    except Exception as exc:
        logger.debug("observation embedding failed: %s", exc)
        return None


def _store_observation_embedding(observation_id: str, *, user_id: str, tenant_id: str, text: str) -> None:
    """Persist the embedding for an observation's distilled text (best-effort)."""
    embedded = _embed_observation_text(text)
    if embedded is None:
        return
    provider, dimension, blob = embedded
    try:
        _execute(
            """UPDATE observations SET embedding = ?, embedding_provider = ?,
               embedding_dimension = ?
               WHERE id = ? AND tenant_id = ? AND user_id = ?""",
            (blob, provider, dimension, observation_id, tenant_id, user_id),
        )
    except Exception as exc:
        logger.debug("storing observation embedding failed: %s", exc)


def _observation_embedding_rows(scope: UserScope) -> list[dict]:
    """Active/refined observations for the scope with their embedding state."""
    frag, ns_params = _ns_clause(scope.agent_id, scope.project)
    return _fetch_all(
        join_sql_parts(
            "SELECT id, observation_text, embedding, embedding_provider, embedding_dimension "
            "FROM observations WHERE tenant_id = ? AND user_id = ? "
            "AND status IN ('active','refined') ",
            frag,
        ),
        (scope.tenant_id, scope.user_id, *ns_params),
    )


def _backfill_observation_embeddings(scope: UserScope, provider: str, dimension: int) -> int:
    """Embed observations missing a current-provider vector; returns count."""
    embedded_count = 0
    for row in _observation_embedding_rows(scope):
        if embedded_count >= _OBSERVATION_EMBEDDING_BACKFILL_CAP:
            break
        if (
            row.get("embedding") is not None
            and row.get("embedding_provider") == provider
            and int(row.get("embedding_dimension") or 0) == dimension
        ):
            continue
        result = _embed_observation_text(row["observation_text"])
        if result is None:
            continue
        prov, dim, blob = result
        try:
            _execute(
                """UPDATE observations SET embedding = ?, embedding_provider = ?,
                   embedding_dimension = ?
                   WHERE id = ? AND tenant_id = ? AND user_id = ?""",
                (blob, prov, dim, row["id"], scope.tenant_id, scope.user_id),
            )
            embedded_count += 1
        except Exception as exc:
            logger.debug("observation embedding backfill failed: %s", exc)
    return embedded_count


def _try_deserialize_vector(blob: Any, dimension: int) -> list[float] | None:
    """Deserialize a packed embedding; ``None`` on corrupt/foreign blobs."""
    try:
        return deserialize_vector(bytes(blob), dimension)
    except Exception:
        return None


def _observation_vectors(scope: UserScope) -> tuple[list[list[float]], str, int]:
    """Current-provider embedding vectors for the scope's active observations.

    Lazily backfills missing/stale embeddings (bounded per call). Returns
    ``(vectors, provider, dimension)``; vectors is empty when the embedder
    is unavailable or no observations exist.
    """
    try:
        provider = resolve_provider()
        embedder = get_embedder(provider)
    except Exception as exc:
        logger.debug("novelty scoring unavailable, embedder failed: %s", exc)
        return [], "", 0
    dimension = embedder.dimension
    _backfill_observation_embeddings(scope, provider, dimension)
    vectors: list[list[float]] = []
    for row in _observation_embedding_rows(scope):
        blob = row.get("embedding")
        if blob is None:
            continue
        if row.get("embedding_provider") != provider or int(row.get("embedding_dimension") or 0) != dimension:
            continue
        vec = _try_deserialize_vector(blob, dimension)
        if vec is not None:
            vectors.append(vec)
    return vectors, provider, dimension


def _memory_embedding_map(
    user_id: str,
    tenant_id: str,
    provider: str,
    dimension: int,
    memory_ids: list[str],
) -> dict[str, list[float]]:
    """Load stored embeddings for the given memory ids (provider + dim matched)."""
    ids = list(dict.fromkeys(memory_ids))[:_MEMORY_EMBEDDING_LOOKUP_CAP]
    if not ids:
        return {}
    rows = _fetch_all(
        join_sql_parts(
            "SELECT memory_id, vector, dimension FROM memory_embeddings "
            "WHERE tenant_id = ? AND user_id = ? AND provider = ? AND memory_id IN (",
            placeholders(len(ids)),
            ")",
        ),
        (tenant_id, user_id, provider, *ids),
    )
    vectors: dict[str, list[float]] = {}
    for row in rows:
        if int(row.get("dimension") or 0) != dimension:
            continue
        vec = _try_deserialize_vector(row["vector"], dimension)
        if vec is not None:
            vectors[row["memory_id"]] = vec
    return vectors


def _novelty_scores(
    rows: list[dict],
    obs_vectors: list[list[float]],
    mem_vectors: dict[str, list[float]],
) -> list[float | None]:
    """Distance-to-nearest-observation per memory row.

    Novelty is ``1 - max cosine similarity`` against every active
    observation embedding: 1.0 means nothing like it exists yet, 0.0 means
    it restates known observations. ``None`` marks memories with no stored
    embedding (unscored — they sort after scored rows).
    """
    scores: list[float | None] = []
    for row in rows:
        vec = mem_vectors.get(row["id"])
        if vec is None or not obs_vectors:
            scores.append(None if vec is None else 1.0)
            continue
        best = max((cosine_similarity(vec, obs) for obs in obs_vectors), default=0.0)
        scores.append(max(0.0, min(1.0, 1.0 - best)))
    return scores


def _resolve_novelty_top_n(novelty_top_n: int | None) -> int | None:
    """Top-N from the explicit arg, else ``FORESIGHT_CURATION_NOVELTY_TOP_N``."""
    if novelty_top_n is not None:
        return max(0, int(novelty_top_n)) or None
    raw = os.environ.get(NOVELTY_TOP_N_ENV, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        logger.warning("invalid %s=%r — novelty selection disabled", NOVELTY_TOP_N_ENV, raw)
        return None
    return value if value > 0 else None


def _apply_novelty_selection(
    scope: UserScope, rows: list[dict], novelty_top_n: int | None
) -> tuple[list[dict], dict[str, Any]]:
    """Keep the top-N most novel rows; returns (rows, stats)."""
    top_n = _resolve_novelty_top_n(novelty_top_n)
    stats: dict[str, Any] = {"enabled": top_n is not None, "top_n": top_n}
    if top_n is None or not rows:
        stats.update({"scored": 0, "unscored": len(rows), "observation_embeddings": 0})
        return rows, stats

    obs_vectors, provider, dimension = _observation_vectors(scope)
    stats["observation_embeddings"] = len(obs_vectors)
    if not obs_vectors:
        # No observations yet: everything is novel, recency order stands.
        stats.update({"scored": 0, "unscored": len(rows)})
        return rows[:top_n], stats

    mem_vectors = _memory_embedding_map(
        scope.user_id,
        scope.tenant_id,
        provider,
        dimension,
        [row["id"] for row in rows],
    )
    scores = _novelty_scores(rows, obs_vectors, mem_vectors)
    scored = sum(1 for s in scores if s is not None)
    stats.update({"scored": scored, "unscored": len(rows) - scored})

    # Stable descending-novelty sort: unscored rows (None) keep recency
    # order at the end rather than being treated as maximally novel.
    order = sorted(
        range(len(rows)),
        key=lambda i: (scores[i] is None, -(scores[i] or 0.0), i),
    )
    selected = [rows[i] for i in order[:top_n]]
    stats["selection"] = "novelty"
    return selected, stats


def _apply_rerank_gate(
    rows: list[dict], candidates: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Drop candidates the reranker scores below ``gate_min_score()``.

    Each candidate is scored by its ``observation_text`` against the
    contents of its supporting memories — the cheap gate that keeps
    low-evidence candidates out before downstream synthesis spends on them.
    No-op (returns everything) when the reranker stage is inactive.
    """
    stats: dict[str, Any] = {"active": False, "gated": 0}
    contents = {row["id"]: row.get("content") or "" for row in rows}
    kept: list[dict[str, Any]] = []
    gated = 0
    threshold = gate_min_score()
    for candidate in candidates:
        docs = [contents[mid] for mid in candidate.get("supporting_memory_ids") or [] if contents.get(mid)][:8]
        scores = rerank_scores(candidate["observation_text"], docs) if docs else None
        if scores is None:
            kept.append(candidate)
            continue
        stats["active"] = True
        best = max(scores)
        if best < threshold:
            gated += 1
            continue
        kept.append(candidate)
    stats["gated"] = gated
    return kept, stats


def _ns_clause(agent_id: str | None, project: str | None, prefix: str = "") -> tuple[str, list]:
    """Namespace filter: caller's lane plus the shared 'default' lane."""
    frag, params = "", []
    if agent_id:
        frag += f" AND ({prefix}agent_id = ? OR {prefix}agent_id IS NULL OR {prefix}agent_id = 'default')"
        params.append(agent_id)
    if project:
        frag += f" AND ({prefix}project = ? OR {prefix}project IS NULL OR {prefix}project = 'default')"
        params.append(project)
    return frag, params


_MAX_UPSERT_ATTEMPTS = 5


def _find_observation(
    pattern_key: str,
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
    project: str | None = None,
) -> dict | None:
    frag, params = _ns_clause(agent_id, project)
    row = _fetch_one(
        join_sql_parts(
            "SELECT * FROM observations WHERE tenant_id = ? AND user_id = ? AND pattern_key = ? ",
            "AND status != 'archived'",
            frag,
            " ORDER BY version DESC LIMIT 1",
        ),
        (tenant_id, user_id, pattern_key, *params),
    )
    return _observation_row(row) if row else None


def _insert_observation(
    candidate: dict[str, Any],
    *,
    scope: dict[str, Any],
    supporting_episode_ids: list[str],
    memory_type: str,
    now: str,
) -> tuple[dict[str, Any], bool]:
    """Insert a brand-new observation row and store its embedding."""
    user_id = scope["user_id"]
    tenant_id = scope["tenant_id"]
    agent_id = scope["agent_id"]
    project = scope["project"]
    obs_id = uuid.uuid4().hex[:16]
    supporting = list(dict.fromkeys(candidate["supporting_memory_ids"]))
    _execute(
        """INSERT INTO observations
        (id, tenant_id, user_id, agent_id, project, pattern_key, observation_text, category,
         confidence, supporting_memory_ids, supporting_episode_ids, memory_type, evidence_count, status,
         first_seen_at, last_refined_at, version)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, 1)""",
        (
            obs_id,
            tenant_id,
            user_id,
            agent_id or "default",
            project or "default",
            candidate["pattern_key"],
            candidate["observation_text"],
            candidate.get("category"),
            candidate["confidence"],
            json.dumps(supporting),
            json.dumps(supporting_episode_ids),
            memory_type,
            len(supporting) + len(supporting_episode_ids),
            now,
            now,
        ),
    )
    row = _fetch_one("SELECT * FROM observations WHERE id = ?", (obs_id,))
    obs = _observation_row(row) if row else {"id": obs_id, **candidate}
    _store_observation_embedding(obs_id, user_id=user_id, tenant_id=tenant_id, text=candidate["observation_text"])
    return obs, True


class _ScanBaseline(NamedTuple):
    """What the caller's verdict scan could see when it judged this row."""

    episodes: set[str]
    replaces: bool
    version_scanned: bool
    base_version: int
    refused: bool

    def outranked_by(self, row: dict[str, Any]) -> bool:
        """True when a newer replacement moved the row past this scan."""
        return self.replaces and self.version_scanned and int(row.get("version") or 0) > self.base_version


def _scan_baseline(candidate: dict[str, Any], *, current: dict[str, Any]) -> _ScanBaseline:
    """Read the caller's scan baseline and decide whether it may still write.

    None on both fields means the caller never scanned (a plain refinement,
    which merges). An explicit 0 with no episodes means the scan ran and found
    no row, so anything stored now arrived after the verdicts it judged: an
    older scan must never replace a newer writer's evidence just because its
    own baseline was empty.

    An episode baseline alone says which ids the scan saw, not when it saw
    them, so only a stated version orders the scan against the row: a
    replacement carrying just episode ids merges instead of being refused.
    """
    raw_base_version = candidate.get("scan_base_version")
    raw_base_episodes = candidate.get("scan_base_episode_ids")
    version_scanned = raw_base_version is not None
    base_version = int(raw_base_version or 0)
    replaces = bool(candidate.get("replace_episode_evidence"))
    refused = replaces and version_scanned and int(current.get("version") or 0) > base_version
    episodes = (
        set(raw_base_episodes) if raw_base_episodes is not None else set(current.get("supporting_episode_ids", []))
    )
    return _ScanBaseline(
        episodes=episodes,
        replaces=replaces,
        version_scanned=version_scanned,
        base_version=base_version,
        refused=refused,
    )


def _adds_nothing(
    candidate: dict[str, Any],
    *,
    current: dict[str, Any],
    merged: dict[str, Any],
) -> bool:
    """True when the candidate leaves the row byte-for-byte unchanged.

    A confidence-only improvement is still a refinement: without that case
    the row keeps its stale confidence, version, and last_refined_at.
    """
    return (
        candidate["observation_text"] == current.get("observation_text")
        and merged["category"] == current.get("category")
        and merged["confidence"] == float(current.get("confidence") or 0.0)
        and merged["supporting_memory_ids"] == current["supporting_memory_ids"]
        and merged["supporting_episode_ids"] == current.get("supporting_episode_ids", [])
        and merged["memory_type"] == (current.get("memory_type") or "semantic")
        and float(candidate["confidence"]) <= float(current["confidence"])
    )


def _merge_evidence(
    candidate: dict[str, Any],
    *,
    current: dict[str, Any],
    supporting_episode_ids: list[str],
    scan_base_episodes: set[str],
    memory_type: str,
) -> dict[str, Any] | None:
    """Compute the refined row, or None when the candidate adds nothing.

    A replacement keeps any episode the caller's scan never saw: those ids
    arrived after the verdicts being applied and were never judged.
    """
    prior_memory_type = current.get("memory_type") or "semantic"
    new_memory_type = memory_type if memory_type != "semantic" or prior_memory_type == "semantic" else prior_memory_type
    merged_ids = list(dict.fromkeys(current["supporting_memory_ids"] + candidate["supporting_memory_ids"]))
    if candidate.get("replace_episode_evidence"):
        unseen = [eid for eid in current.get("supporting_episode_ids", []) if eid not in scan_base_episodes]
        merged_episodes = list(dict.fromkeys(supporting_episode_ids + unseen))
    else:
        merged_episodes = list(dict.fromkeys(current.get("supporting_episode_ids", []) + supporting_episode_ids))
    merged = {
        "observation_text": candidate["observation_text"],
        "category": candidate.get("category") or current.get("category"),
        "confidence": max(float(current.get("confidence") or 0.0), float(candidate["confidence"])),
        "supporting_memory_ids": merged_ids,
        "supporting_episode_ids": merged_episodes,
        "memory_type": new_memory_type,
    }
    return None if _adds_nothing(candidate, current=current, merged=merged) else merged


def _reconcile_after_write(
    current: dict[str, Any],
    *,
    written: bool,
    scan: _ScanBaseline,
    candidate: dict[str, Any],
    scope: dict[str, str],
) -> tuple[dict[str, Any], bool, bool]:
    """Re-read the row after an attempted write.

    Returns (row, settled, wrote). settled=False means another writer got
    there first and the caller should retry against the row now in hand.
    """
    user_id = scope["user_id"]
    tenant_id = scope["tenant_id"]
    row = _fetch_one(
        "SELECT * FROM observations WHERE id = ? AND tenant_id = ? AND user_id = ?",
        (current["id"], tenant_id, user_id),
    )
    fresh = _observation_row(row) if row else None
    if written or fresh is None or fresh.get("status") == "archived":
        if written:
            _store_observation_embedding(
                current["id"], user_id=user_id, tenant_id=tenant_id, text=candidate["observation_text"]
            )
        return (fresh or current), True, written
    if scan.outranked_by(fresh):
        # A newer scan replaced this row between the version check and the
        # update. Retrying with the original candidate would restore the
        # evidence that scan deliberately dropped, so the replacement yields
        # to it instead of merging.
        return fresh, True, False
    # Another writer refined the same observation first: merge onto its
    # evidence instead of overwriting the ids it just added.
    return fresh, False, False


def _apply_refinement(
    merged: dict[str, Any],
    *,
    current: dict[str, Any],
    user_id: str,
    tenant_id: str,
) -> bool:
    """Write the refined row under a version guard; True if this call won."""
    now = _now_iso()
    merged_ids = merged["supporting_memory_ids"]
    merged_episodes = merged["supporting_episode_ids"]
    conn = _connect()
    try:
        cursor = conn.execute(
            """UPDATE observations SET observation_text = ?, category = ?, confidence = ?,
               supporting_memory_ids = ?, supporting_episode_ids = ?, memory_type = ?,
               evidence_count = ?, status = 'refined',
               last_refined_at = ?, version = ?
               WHERE id = ? AND tenant_id = ? AND user_id = ? AND version = ? AND status <> 'archived'""",
            (
                merged["observation_text"],
                merged["category"],
                merged["confidence"],
                json.dumps(merged_ids),
                json.dumps(merged_episodes),
                merged["memory_type"],
                len(merged_ids) + len(merged_episodes),
                now,
                int(current["version"]) + 1,
                current["id"],
                tenant_id,
                user_id,
                int(current["version"]),
            ),
        )
        written = cursor.rowcount == 1
        if written:
            conn.commit()
    finally:
        conn.close()
    return written


def _upsert_observation(
    candidate: dict[str, Any],
    *,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
    project: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Insert or refine an observation. Evidence is unioned, never dropped.

    Returns the stored row and whether this call is the one that wrote it. A
    caller whose verdict scan has been overtaken by another writer gets
    False: its candidate was not published, and counting it as an upsert hides
    a merge that never ran.
    """
    now = _now_iso()
    existing = _find_observation(
        candidate["pattern_key"], user_id=user_id, tenant_id=tenant_id, agent_id=agent_id, project=project
    )

    supporting_episode_ids = list(dict.fromkeys(candidate.get("supporting_episode_ids") or []))
    memory_type = candidate.get("memory_type") or "semantic"

    if existing is None:
        return _insert_observation(
            candidate,
            scope={"user_id": user_id, "tenant_id": tenant_id, "agent_id": agent_id, "project": project},
            supporting_episode_ids=supporting_episode_ids,
            memory_type=memory_type,
            now=now,
        )

    memory_type = candidate.get("memory_type") or "semantic"
    current = existing
    scan = _scan_baseline(candidate, current=current)
    if scan.refused:
        # The row appeared or moved after the caller's scan: the evidence a
        # replacement would drop was recorded later and was never part of the
        # verdicts it judged. A newer pass owns this row.
        return current, False
    scan_base_episodes = scan.episodes
    for _attempt in range(_MAX_UPSERT_ATTEMPTS):
        merged = _merge_evidence(
            candidate,
            current=current,
            supporting_episode_ids=supporting_episode_ids,
            scan_base_episodes=scan_base_episodes,
            memory_type=memory_type,
        )
        if merged is None:
            return current, False

        written = _apply_refinement(
            merged,
            current=current,
            user_id=user_id,
            tenant_id=tenant_id,
        )

        current, settled, winner = _reconcile_after_write(
            current,
            written=written,
            scan=scan,
            candidate=candidate,
            scope={"user_id": user_id, "tenant_id": tenant_id},
        )
        if settled:
            return current, winner
    return current, False


def curate_observations(
    scope: UserScope,
    *,
    category: str | None = None,
    limit: int = 200,
    novelty_top_n: int | None = None,
) -> dict[str, Any]:
    """Scan recent memories and upsert evidence-linked observations.

    This is the observation curation path: it reads the tenant/user's
    recent latest-truth memories (optionally narrowed to one category),
    detects recurring patterns, and refines existing observations rather
    than overwriting them.

    Surprise-first selection (FOR-42): when ``novelty_top_n`` is set — or
    ``FORESIGHT_CURATION_NOVELTY_TOP_N`` is configured — only the top-N
    memories by embedding distance to the nearest existing observation are
    scanned, instead of the most recent ``limit``. Candidates then pass a
    reranker gate (FOR-43) before upsert when ``FORESIGHT_RERANK_ENABLED``
    is on.
    """
    user_id = scope.user_id
    tenant_id = scope.tenant_id
    t0 = time.perf_counter()
    sql = (
        "SELECT id, content, category, scope, retention, created_at, tags, "
        "memory_type, metrics, is_sensitive, is_latest "
        "FROM memories WHERE user_id = ? AND tenant_id = ? AND is_ghost = 0 AND is_latest = 1"
    )
    params: list[Any] = [user_id, tenant_id]
    ns_frag, ns_params = _ns_clause(scope.agent_id, scope.project)
    sql += ns_frag
    params.extend(ns_params)
    if category:
        sql += " AND category = ?"
        params.append(category)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(max(1, int(limit)))

    scanned = _fetch_all(sql, params)
    try:
        rows, novelty_stats = _apply_novelty_selection(scope, scanned, novelty_top_n)
    except Exception:
        # Novelty scoring is best-effort: a missing embedding store or
        # unmigrated observations columns must never break curation.
        logger.debug("novelty selection failed; falling back to recency", exc_info=True)
        rows, novelty_stats = scanned, {"enabled": False, "top_n": None, "scored": 0, "unscored": len(scanned)}
    candidates = _detect_candidates(rows)
    try:
        candidates, rerank_stats = _apply_rerank_gate(rows, candidates)
    except Exception:
        logger.debug("rerank gate failed; keeping all candidates", exc_info=True)
        rerank_stats = {"active": False, "gated": 0}

    created = refined = skipped = 0
    observations: list[dict[str, Any]] = []
    for candidate in candidates:
        before = _find_observation(
            candidate["pattern_key"],
            user_id=user_id,
            tenant_id=tenant_id,
            agent_id=scope.agent_id,
            project=scope.project,
        )
        obs, applied = _upsert_observation(
            candidate, user_id=user_id, tenant_id=tenant_id, agent_id=scope.agent_id, project=scope.project
        )
        observations.append(obs)
        # A candidate another writer already overtook was not published by this
        # call, so counting it as a refinement would report a merge that never
        # ran.
        if not applied:
            skipped += 1
        elif before is None:
            created += 1
        else:
            refined += 1

    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    selection = "novelty" if novelty_stats.get("enabled") else "recency"
    _record_curation_telemetry(
        selection,
        {
            "memories_scanned": len(scanned),
            "candidates": len(candidates),
            "rerank_gated": rerank_stats["gated"],
            "observations_created": created,
            "observations_refined": refined,
            "latency_ms": latency_ms,
        },
    )

    return {
        "memories_scanned": len(scanned),
        "memories_selected": len(rows),
        "candidates": len(candidates),
        "observations_created": created,
        "observations_refined": refined,
        "observations_skipped": skipped,
        "observations": observations,
        "novelty": novelty_stats,
        "rerank": rerank_stats,
        "latency_ms": latency_ms,
    }


def _record_curation_telemetry(selection: str, metrics: dict[str, Any]) -> None:
    """Best-effort consolidation metrics (FOR-45); never breaks curation."""
    try:
        get_telemetry_store().record_curation(selection=selection, metrics=metrics)
    except Exception:
        logger.debug("curation telemetry record failed (non-fatal)", exc_info=True)


def _recency_factor(last_refined_at: str | None, now: datetime) -> float:
    if not last_refined_at:
        return 0.5
    try:
        refined = datetime.fromisoformat(str(last_refined_at).replace("Z", "+00:00"))
        if refined.tzinfo is None:
            refined = refined.replace(tzinfo=UTC)
        age_days = max((now - refined).total_seconds() / 86400.0, 0.0)
    except (ValueError, TypeError):
        return 0.5
    return 0.5 ** (age_days / _RECENCY_HALF_LIFE_DAYS)


def list_observations(
    scope: UserScope,
    *,
    status: str = "active",
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List observations for a scope, ranked by confidence * recency."""
    user_id = scope.user_id
    tenant_id = scope.tenant_id
    frag, ns_params = _ns_clause(scope.agent_id, scope.project)
    if status == "active":
        rows = _fetch_all(
            join_sql_parts(
                "SELECT * FROM observations WHERE tenant_id = ? AND user_id = ? AND status IN ('active','refined') ",
                frag,
                " ORDER BY confidence DESC, last_refined_at DESC LIMIT ?",
            ),
            (tenant_id, user_id, *ns_params, limit),
        )
    else:
        rows = _fetch_all(
            join_sql_parts(
                "SELECT * FROM observations WHERE tenant_id = ? AND user_id = ? AND status = ? ",
                frag,
                " ORDER BY confidence DESC, last_refined_at DESC LIMIT ?",
            ),
            (tenant_id, user_id, status, *ns_params, limit),
        )
    observations = [_observation_row(r) for r in rows]
    now = datetime.now(UTC)
    observations.sort(
        key=lambda o: o["confidence"] * _recency_factor(o.get("last_refined_at"), now),
        reverse=True,
    )
    return observations


def archive_observation(observation_id: str, *, user_id: str, tenant_id: str) -> bool:
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE observations SET status = 'archived' WHERE id = ? AND tenant_id = ? AND user_id = ?",
            (observation_id, tenant_id, user_id),
        )
        conn.commit()
        archived = bool(cur.rowcount)
    finally:
        conn.close()
    if archived:
        for listener in _ARCHIVE_LISTENERS:
            try:
                listener(observation_id, user_id, tenant_id)
            except Exception:
                logger.debug("archive listener failed (non-fatal)", exc_info=True)
    return archived


@dataclass(frozen=True)
class EpisodeObservationSpec:
    pattern_key: str
    observation_text: str
    category: str
    confidence: float
    episode_ids: list[str]
    memory_type: str = "procedural"
    # Distilled recipes and lessons are rebuilt from the current episode
    # verdicts, so their evidence is replaced rather than unioned; a corrected
    # verdict must drop the episode from the group it left.
    replace_episode_evidence: bool = False
    # What the caller's verdict scan actually saw. A replacement that ran
    # alongside another writer must not treat evidence recorded after the scan
    # as unseen, because that evidence was never judged. None means the caller
    # did not scan, so the write merges onto whatever row it finds.
    scan_base_episode_ids: tuple[str, ...] | None = None
    # The row version that scan read. Zero records that the scan found no row,
    # which is not the same as not having scanned: a row that exists now was
    # written after the scan and none of its evidence was judged.
    scan_base_version: int | None = None


def upsert_episode_observation(
    spec: EpisodeObservationSpec,
    *,
    user_id: str,
    tenant_id: str,
) -> tuple[dict[str, Any], bool]:
    """Upsert a procedural observation whose evidence is episode IDs.

    Used by the experience-memory distiller: success recipes and failure
    signatures become observations whose ``supporting_episode_ids`` point at
    the episodes that produced them. Evidence is unioned on refine. The
    flag reports whether the row carries the caller write; a write refused
    because another writer reached the row first returns False with the row
    as it stands, so the caller retries on its next pass.
    """
    candidate = {
        "pattern_key": spec.pattern_key,
        "observation_text": spec.observation_text,
        "category": spec.category,
        "confidence": spec.confidence,
        "supporting_memory_ids": [],
        "supporting_episode_ids": list(dict.fromkeys(spec.episode_ids)),
        "memory_type": spec.memory_type,
        "replace_episode_evidence": spec.replace_episode_evidence,
        "scan_base_episode_ids": (
            tuple(spec.scan_base_episode_ids) if spec.scan_base_episode_ids is not None else None
        ),
        "scan_base_version": None if spec.scan_base_version is None else int(spec.scan_base_version),
    }
    return _upsert_observation(candidate, user_id=user_id, tenant_id=tenant_id)
