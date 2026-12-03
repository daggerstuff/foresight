"""
Reflection Engine - Periodic Batch Synthesis and AI-Powered Insights.

Orchestrates weekly/monthly reflection by combining:
- Enhanced synthesis (contradiction detection, trend analysis)
- Temporal decay tracking (strengthening/weakening/stale patterns)
- Graph analysis (entity clusters, relationship evolution)

Produces structured reflection reports with actionable insights,
stored as memories themselves for continuity across sessions.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import DB_PATH, DB_URL
from .connection_pool import get_pool
from .reflect import refresh_pinned_mental_models
from .reranker import gate_min_score, rerank_scores

logger = logging.getLogger("foresight_reflection_engine")

# Share of memories whose trend must shift before the overall trajectory flips.
TREND_SHIFT_PCT = 30
STALE_SHARE_DECLINING = 0.4

# Insight thresholds. These are analysis heuristics, not protocol values: they
# decide when a trend is strong enough to be worth surfacing as an insight.
HUB_ENTITY_CONNECTIONS = 3
MAJOR_HUB_CONNECTIONS = 5
STALE_SHARE_WARNING = 0.5
CATEGORY_HEALTH_IMPROVING = 0.3
CATEGORY_HEALTH_DECLINING = -0.3
MIN_IMPROVING_CATEGORIES = 2
MIN_CATEGORY_ROWS = 2
MIN_CATEGORY_PATTERN_ROWS = 3
KEYSTONE_EARLY_SHARE = 0.7
RAPID_WEAKENING_SHARE = 0.5
URGENT_WEAKENING_SHARE = 0.7
CONCENTRATION_RISK_SHARE = 0.6
CONCENTRATION_MIN_MEMORIES = 5
SUSTAINED_STABLE_SHARE = 0.4


def _row_get(row: Any, key: str, index: int, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return default


def _memory_id(row: Any) -> str:
    return str(_row_get(row, "id", 0, ""))


def _memory_content(row: Any) -> str:
    return str(_row_get(row, "content", 1, "") or "")


def _memory_category(row: Any) -> str:
    return str(_row_get(row, "category", 2, "general") or "general")


def _memory_importance(row: Any) -> float:
    value = _row_get(row, "importance", 3, 0.5)
    try:
        return float(value if value is not None else 0.5)
    except (TypeError, ValueError):
        return 0.5


def _memory_trend(row: Any) -> str:
    return str(_row_get(row, "strength_trend", 4, "stable") or "stable")


def _memory_created_at(row: Any) -> str:
    value = _row_get(row, "created_at", 8, "")
    return str(value or "")


@dataclass
class ReflectionInsight:
    """A single insight from reflection analysis."""

    insight_type: str  # 'trend' | 'contradiction' | 'pattern' | 'breakthrough' | 'warning'
    summary: str
    confidence: float
    evidence_ids: list[str]
    recommended_action: str  # 'preserve' | 'review' | 'consolidate' | 'investigate'
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.confidence = max(0.0, min(1.0, self.confidence))

    def to_dict(self) -> dict:
        return {
            "insight_type": self.insight_type,
            "summary": self.summary,
            "confidence": self.confidence,
            "evidence_ids": self.evidence_ids,
            "recommended_action": self.recommended_action,
            "metadata": self.metadata,
        }


@dataclass
class ReflectionReport:
    """Complete reflection report from batch analysis."""

    report_id: str
    user_id: str
    period: str  # 'weekly' | 'monthly' | 'custom'
    start_date: str
    end_date: str
    memories_analyzed: int
    insights: list[ReflectionInsight]
    trend_summary: dict[str, Any]
    entity_summary: dict[str, Any]
    generated_at: str

    def to_dict(self) -> dict:
        return {
            "report_id": self.report_id,
            "user_id": self.user_id,
            "period": self.period,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "memories_analyzed": self.memories_analyzed,
            "insights": [i.to_dict() for i in self.insights],
            "trend_summary": self.trend_summary,
            "entity_summary": self.entity_summary,
            "generated_at": self.generated_at,
        }


class ReflectionEngine:
    """
    Periodic reflection engine for batch memory analysis.

    Runs synthesis over time-bounded memory sets, combining
    temporal trends, entity patterns, and contradiction detection
    into structured reflection reports.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path

    def _get_connection(self) -> Any:
        pool = get_pool(self.db_path)
        conn = pool.acquire()
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def reflect(
        self,
        user_id: str,
        tenant_id: str = "default",
        period: str = "weekly",
        min_memories: int = 5,
    ) -> ReflectionReport | None:
        """
        Run reflection analysis over a time period.

        Args:
            user_id: User ID
            tenant_id: Tenant ID for isolation
            period: Analysis period ('weekly' or 'monthly')
            min_memories: Minimum memories needed for meaningful analysis

        Returns:
            ReflectionReport or None if insufficient data
        """
        valid_periods = ("daily", "weekly", "monthly", "quarterly")
        if period not in valid_periods:
            raise ValueError(f"Invalid period '{period}'. Must be one of: {', '.join(valid_periods)}")

        hours = {"daily": 24, "weekly": 168, "monthly": 720, "quarterly": 2160}.get(period, 168)
        cutoff = datetime.now(UTC) - timedelta(hours=hours)
        now = datetime.now(UTC)

        conn = self._get_connection()
        try:
            # Fetch memories for the period - cap at 10x min_memories to avoid
            # loading unbounded result sets for users with large memory stores.
            fetch_limit = max(min_memories * 10, 200)
            rows = conn.execute(
                """SELECT id, content, category, importance, strength_trend,
                activation_count, tags, emotional_context, created_at
                FROM memories
                WHERE user_id = ? AND tenant_id = ?
                AND created_at >= ? AND is_ghost = 0
                ORDER BY created_at ASC
                LIMIT ?""",
                (user_id, tenant_id, cutoff.isoformat(), fetch_limit),
            ).fetchall()

            if len(rows) < min_memories:
                return None

            # Build trend summary
            trend_summary = self._build_trend_summary(rows)

            # Build entity summary — scoped to tenant
            entity_summary = self._build_entity_summary(conn, user_id, tenant_id)

            # Generate insights
            insights = self._generate_insights(rows, trend_summary, entity_summary)

            # Create report
            report = ReflectionReport(
                report_id=f"refl_{uuid.uuid4().hex[:12]}",
                user_id=user_id,
                period=period,
                start_date=cutoff.isoformat(),
                end_date=now.isoformat(),
                memories_analyzed=len(rows),
                insights=insights,
                trend_summary=trend_summary,
                entity_summary=entity_summary,
                generated_at=now.isoformat(),
            )

            # Store report as a memory for continuity
            self._store_reflection(conn, report, user_id, tenant_id)

            return report
        finally:
            get_pool(self.db_path).release(conn)

    def _build_trend_summary(self, rows: list) -> dict[str, Any]:
        """Build summary of temporal trends from memory rows."""
        trend_counts = {"strengthening": 0, "stable": 0, "weakening": 0, "stale": 0}
        category_importance: dict[str, list[float]] = {}

        for row in rows:
            category = _memory_category(row)
            importance = _memory_importance(row)
            trend = _memory_trend(row)
            if trend in trend_counts:
                trend_counts[trend] += 1

            if category not in category_importance:
                category_importance[category] = []
            category_importance[category].append(importance)

        avg_importance = {cat: sum(vals) / len(vals) for cat, vals in category_importance.items()}

        total = len(rows)
        strengthening_pct = (trend_counts["strengthening"] / total * 100) if total else 0
        weakening_pct = (trend_counts["weakening"] / total * 100) if total else 0

        overall = "stable"
        if strengthening_pct > TREND_SHIFT_PCT:
            overall = "improving"
        elif weakening_pct > TREND_SHIFT_PCT or trend_counts["stale"] / max(total, 1) > STALE_SHARE_DECLINING:
            overall = "declining"

        return {
            "overall": overall,
            "trend_counts": trend_counts,
            "avg_importance_by_category": avg_importance,
            "total_memories": total,
        }

    def _build_entity_summary(self, conn: Any, user_id: str, tenant_id: str = "default") -> dict[str, Any]:
        """Build summary of entity patterns from graph, scoped to tenant."""
        # Top entity types
        cursor = conn.execute(
            """SELECT entity_type, COUNT(*) as count
            FROM memory_entities
            WHERE user_id = ? AND tenant_id = ?
            GROUP BY entity_type
            ORDER BY count DESC
            LIMIT 10""",
            (user_id, tenant_id),
        )
        type_counts = {
            str(_row_get(row, "entity_type", 0, "unknown")): _row_get(row, "count", 1, 0) for row in cursor.fetchall()
        }

        # Most-connected entities
        cursor = conn.execute(
            """SELECT e.name, e.entity_type, COUNT(r.id) as rel_count
            FROM memory_entities e
            LEFT JOIN entity_relationships r
            ON (r.source_entity_id = e.id OR r.target_entity_id = e.id)
            AND r.tenant_id = ?
            WHERE e.user_id = ? AND e.tenant_id = ?
            GROUP BY e.id
            ORDER BY rel_count DESC
            LIMIT 10""",
            (tenant_id, user_id, tenant_id),
        )
        top_entities = [
            {
                "name": _row_get(row, "name", 0),
                "type": _row_get(row, "entity_type", 1),
                "connections": _row_get(row, "rel_count", 2, 0),
            }
            for row in cursor.fetchall()
        ]

        return {
            "entity_type_counts": type_counts,
            "top_connected_entities": top_entities,
        }

    def _generate_insights(
        self,
        rows: list,
        trend_summary: dict[str, Any],
        entity_summary: dict[str, Any],
    ) -> list[ReflectionInsight]:
        """
        Generate evidence-anchored insights from analysis.

        Upgraded to produce actionable recommendations based on:
        - Cross-category pattern detection
        - Causal relationship inference
        - Risk/opportunity flagging
        - Specific, concrete action items
        """
        insights: list[ReflectionInsight] = []
        counts = trend_summary.get("trend_counts", {})

        # Content-anchored insights from memories grouped by category/trend
        content_insights = self._extract_content_insights(rows)
        insights.extend(content_insights)

        # Cross-category pattern analysis - find correlations between life areas
        cross_category_insights = self._analyze_cross_category_patterns(rows)
        insights.extend(cross_category_insights)

        # Causal relationship detection - identify what's driving changes
        causal_insights = self._detect_causal_relationships(rows, trend_summary)
        insights.extend(causal_insights)

        # Entity hub insights - central themes
        top_entities = entity_summary.get("top_connected_entities", [])
        memory_ids = [_memory_id(row) for row in rows]
        for entity in top_entities[:3]:
            if entity["connections"] >= HUB_ENTITY_CONNECTIONS:
                # Generate specific action based on entity type
                action = self._recommend_action_for_entity(entity)
                insights.append(
                    ReflectionInsight(
                        insight_type="pattern",
                        summary=(
                            f"{entity['name']} ({entity['type']}) anchors "
                            f"{entity['connections']} areas - leverage as hub for change"
                        ),
                        confidence=0.75,
                        evidence_ids=memory_ids[:3],
                        recommended_action=action,
                        metadata={
                            "entity": entity["name"],
                            "connections": entity["connections"],
                            "leverage_point": True,
                        },
                    )
                )

        # Risk detection - flag potential problems before they escalate
        risk_insights = self._detect_risks(rows, trend_summary)
        insights.extend(risk_insights)

        # Opportunity detection - identify underutilized strengths
        opportunity_insights = self._detect_opportunities(rows, trend_summary)
        insights.extend(opportunity_insights)

        # Stale memory warning with specific recovery plan
        stale_count = counts.get("stale", 0)
        total = trend_summary.get("total_memories", 1)
        if stale_count / max(total, 1) > STALE_SHARE_WARNING:
            stale_rows = [r for r in rows if _memory_trend(r) == "stale"]
            stale_categories = {_memory_category(r) for r in stale_rows}
            insights.append(
                ReflectionInsight(
                    insight_type="warning",
                    summary=(
                        f"Half your memories ({stale_count}/{total}) are stale. Focus "
                        f"on {', '.join(list(stale_categories)[:3])} to re-engage."
                    ),
                    confidence=0.85,
                    evidence_ids=[_memory_id(r) for r in stale_rows[:5]],
                    recommended_action="review",
                    metadata={
                        "stale_ratio": stale_count / max(total, 1),
                        "affected_categories": list(stale_categories),
                        "recovery_priority": list(stale_categories)[:2],
                    },
                )
            )

        return self._apply_rerank_gate(insights, rows)

    def _apply_rerank_gate(
        self, insights: list[ReflectionInsight], rows: list
    ) -> list[ReflectionInsight]:
        """Cheap pre-synthesis gate (FOR-43): drop insights the reranker
        scores below ``FORESIGHT_RERANK_GATE_MIN_SCORE``.

        Each insight's summary is scored against the contents of its
        ``evidence_ids``; a strict no-op when the reranker stage is off.
        """
        contents = {_memory_id(row): _memory_content(row) for row in rows}
        threshold = gate_min_score()
        kept: list[ReflectionInsight] = []
        for insight in insights:
            docs = [contents[eid] for eid in insight.evidence_ids if contents.get(eid)][:8]
            scores = rerank_scores(insight.summary, docs) if docs else None
            if scores is None or max(scores) >= threshold:
                kept.append(insight)
        return kept

    def _analyze_cross_category_patterns(self, rows: list) -> list[ReflectionInsight]:
        """
        Detect patterns that span multiple life areas.

        Identifies:
        - Cascading effects (improvement in one area driving another)
        - Resource competition (one area draining another)
        - Synergistic relationships
        """
        insights: list[ReflectionInsight] = []

        # Group by category and calculate category health scores
        by_category: dict[str, list] = {}
        for row in rows:
            cat = _memory_category(row)
            if cat not in by_category:
                by_category[cat] = []
            by_category[cat].append(row)

        category_health: dict[str, dict] = {}
        for cat, cat_rows in by_category.items():
            strengthening = sum(1 for r in cat_rows if _memory_trend(r) == "strengthening")
            weakening = sum(1 for r in cat_rows if _memory_trend(r) == "weakening")
            stale = sum(1 for r in cat_rows if _memory_trend(r) == "stale")
            total = len(cat_rows)

            health_score = (strengthening * 1 + stale * (-0.5) - weakening * 1) / max(total, 1)

            category_health[cat] = {
                "score": health_score,
                "strengthening": strengthening,
                "weakening": weakening,
                "stale": stale,
                "total": total,
                "rows": cat_rows,
            }

        # Detect cascading improvements (multiple related areas improving)
        improving_cats = [c for c, d in category_health.items() if d["score"] > CATEGORY_HEALTH_IMPROVING]
        if len(improving_cats) >= MIN_IMPROVING_CATEGORIES:
            # Find common themes in improving categories
            improving_memories = []
            for cat in improving_cats:
                improving_memories.extend(category_health[cat]["rows"])

            insights.append(
                ReflectionInsight(
                    insight_type="breakthrough",
                    summary=(
                        f"Multiple areas improving simultaneously ({', '.join(improving_cats[:3])}). This "
                        f"momentum suggests foundational changes are taking hold - maintain current practices."
                    ),
                    confidence=0.8,
                    evidence_ids=[_memory_id(r) for r in improving_memories[:5]],
                    recommended_action="preserve",
                    metadata={
                        "improving_categories": improving_cats,
                        "momentum_score": len(improving_cats),
                        "actionable": "Continue current practices; consider documenting what is working",
                    },
                )
            )

        # Detect resource competition (one strong, one weak)
        for high_cat, high_data in category_health.items():
            for low_cat, low_data in category_health.items():
                if (
                    high_cat != low_cat
                    and high_data["score"] > CATEGORY_HEALTH_IMPROVING
                    and low_data["score"] < CATEGORY_HEALTH_DECLINING
                ):
                    insights.append(
                        ReflectionInsight(
                            insight_type="pattern",
                            summary=(
                                f"Energy imbalance: {high_cat} is thriving while {low_cat} "
                                f"struggles. Consider if time/energy allocation needs rebalancing."
                            ),
                            confidence=0.65,
                            evidence_ids=(
                                [_memory_id(r) for r in high_data["rows"][:2]]
                                + [_memory_id(r) for r in low_data["rows"][:2]]
                            ),
                            recommended_action="investigate",
                            metadata={
                                "high_category": high_cat,
                                "low_category": low_cat,
                                "imbalance_score": high_data["score"] - low_data["score"],
                                "actionable": f"Review time/energy spent on {low_cat} vs {high_cat}",
                            },
                        )
                    )

        return insights

    def _detect_causal_relationships(self, rows: list, _trend_summary: dict[str, Any]) -> list[ReflectionInsight]:
        """
        Infer potential causal relationships from temporal patterns.

        Looks for:
        - Early improvements that preceded later changes
        - Consistent co-occurrence patterns
        """
        insights: list[ReflectionInsight] = []

        # Sort all rows by timestamp
        sorted_rows = sorted(
            rows,
            key=_memory_created_at,
            reverse=True,
        )

        # Look for "keystone" categories - early improvements that correlate with overall improvement
        by_category: dict[str, list] = {}
        for row in sorted_rows:
            cat = _memory_category(row)
            if cat not in by_category:
                by_category[cat] = []
            by_category[cat].append(row)

        # Find categories with early strengthening
        for cat, cat_rows in by_category.items():
            if len(cat_rows) < MIN_CATEGORY_ROWS:
                continue

            # Check if this category strengthened early and others followed
            sorted_cat = sorted(
                cat_rows,
                key=_memory_created_at,
            )

            early_rows = sorted_cat[: max(1, len(sorted_cat) // 3)]
            strengthening_early = sum(1 for r in early_rows if _memory_trend(r) == "strengthening")

            if (
                strengthening_early >= len(early_rows) * KEYSTONE_EARLY_SHARE
                and len(cat_rows) >= MIN_CATEGORY_PATTERN_ROWS
            ):
                insights.append(
                    ReflectionInsight(
                        insight_type="breakthrough",
                        summary=(
                            f"{cat} appears to be a keystone area - early improvements here may "
                            f"have driven broader progress. Double down on what is working in {cat}."
                        ),
                        confidence=0.7,
                        evidence_ids=[_memory_id(r) for r in early_rows],
                        recommended_action="preserve",
                        metadata={
                            "keystone_category": cat,
                            "early_strengthening_ratio": strengthening_early / len(early_rows),
                            "actionable": f"Document and replicate {cat} strategies in other areas",
                        },
                    )
                )

        return insights

    def _detect_risks(self, rows: list, trend_summary: dict[str, Any]) -> list[ReflectionInsight]:
        """
        Flag potential risks before they escalate.

        Detects:
        - Rapidly weakening areas
        - Concentration risk (too much focus on one area)
        - Fragility indicators (high variance, low resilience)
        """
        insights: list[ReflectionInsight] = []
        trend_summary.get("trend_counts", {})

        # Group by category
        by_category: dict[str, list] = {}
        for row in rows:
            cat = _memory_category(row)
            if cat not in by_category:
                by_category[cat] = []
            by_category[cat].append(row)

        # Detect rapidly weakening categories
        for cat, cat_rows in by_category.items():
            weakening_count = sum(1 for r in cat_rows if _memory_trend(r) == "weakening")
            total = len(cat_rows)

            if weakening_count / max(total, 1) > RAPID_WEAKENING_SHARE and total >= MIN_CATEGORY_PATTERN_ROWS:
                recent_weakening = [r for r in cat_rows if _memory_trend(r) == "weakening"][:3]

                insights.append(
                    ReflectionInsight(
                        insight_type="warning",
                        summary=(
                            f"WARNING: {cat} showing consistent decline ({weakening_count}/{total} "
                            f"weakening). Address soon before pattern solidifies."
                        ),
                        confidence=0.8,
                        evidence_ids=[_memory_id(r) for r in recent_weakening],
                        recommended_action="review",
                        metadata={
                            "risk_category": cat,
                            "weakening_ratio": weakening_count / total,
                            "urgency": "high" if weakening_count / total > URGENT_WEAKENING_SHARE else "medium",
                            "actionable": f"Identify specific stressors in {cat}; consider intervention",
                        },
                    )
                )

        # Detect concentration risk
        total_memories = len(rows)
        if total_memories >= CONCENTRATION_MIN_MEMORIES:
            for cat, cat_rows in by_category.items():
                concentration = len(cat_rows) / total_memories
                if concentration > CONCENTRATION_RISK_SHARE:
                    insights.append(
                        ReflectionInsight(
                            insight_type="warning",
                            summary=(
                                f"Focus concentration risk: {cat} dominates your attention "
                                f"({concentration:.0%} of memories). Consider broadening scope."
                            ),
                            confidence=0.75,
                            evidence_ids=[_memory_id(r) for r in cat_rows[:5]],
                            recommended_action="investigate",
                            metadata={
                                "concentration_risk": concentration,
                                "dominant_category": cat,
                                "actionable": "Explore underrepresented life areas",
                            },
                        )
                    )

        return insights

    def _detect_opportunities(self, rows: list, _trend_summary: dict[str, Any]) -> list[ReflectionInsight]:
        """
        Identify underutilized strengths and opportunities.

        Detects:
        - High-performing areas that could be leveraged more
        - Stable areas ready for growth
        - Latent capacity indicators
        """
        insights: list[ReflectionInsight] = []

        # Group by category
        by_category: dict[str, list] = {}
        for row in rows:
            cat = _memory_category(row)
            if cat not in by_category:
                by_category[cat] = []
            by_category[cat].append(row)

        # Find stable areas with potential for growth
        for cat, cat_rows in by_category.items():
            stable_count = sum(1 for r in cat_rows if _memory_trend(r) == "stable")
            strengthening_count = sum(1 for r in cat_rows if _memory_trend(r) == "strengthening")
            total = len(cat_rows)

            # Stable areas with some strengthening momentum
            if (
                stable_count / max(total, 1) > SUSTAINED_STABLE_SHARE
                and strengthening_count >= 1
                and total >= MIN_CATEGORY_PATTERN_ROWS
            ):
                insights.append(
                    ReflectionInsight(
                        insight_type="breakthrough",
                        summary=(
                            f"{cat} is stable with emerging momentum - ripe for intentional "
                            f"growth. Small investments here could yield disproportionate returns."
                        ),
                        confidence=0.7,
                        evidence_ids=[_memory_id(r) for r in cat_rows[:4]],
                        recommended_action="preserve",
                        metadata={
                            "opportunity_category": cat,
                            "stable_ratio": stable_count / total,
                            "actionable": f"Add 1-2 deliberate practices to {cat} this week",
                        },
                    )
                )

        return insights

    def _recommend_action_for_entity(self, entity: dict[str, Any]) -> str:
        """
        Generate specific action recommendations based on entity type and connections.
        """
        entity_type = entity.get("type", "concept")
        connections = entity.get("connections", 0)

        if connections >= MAJOR_HUB_CONNECTIONS:
            return "leverage"  # Major hub - use as change agent
        if entity_type == "emotion":
            return "review"  # Emotional hub - check for regulation needs
        if entity_type == "concept":
            return "preserve"  # Conceptual hub - maintain and build on
        return "investigate"

    def _extract_content_insights(self, rows: list) -> list[ReflectionInsight]:
        """
        Extract content-anchored insights from memory rows.

        Groups memories by category, then picks the most recent
        strengthening and weakening memory per category to build
        evidence-anchored insight summaries.
        """
        insights: list[ReflectionInsight] = []

        # Group rows by category
        by_category: dict[str, list] = {}
        for row in rows:
            cat = _memory_category(row)
            if cat not in by_category:
                by_category[cat] = []
            by_category[cat].append(row)

        for cat, cat_rows in by_category.items():
            # Sort by created_at descending to find most recent
            sorted_rows = sorted(
                cat_rows,
                key=_memory_created_at,
                reverse=True,
            )

            strengthening_rows = [r for r in sorted_rows if _memory_trend(r) == "strengthening"]
            weakening_rows = [r for r in sorted_rows if _memory_trend(r) == "weakening"]

            if strengthening_rows:
                mem = strengthening_rows[0]
                excerpt = _memory_content(mem)[:80]
                insights.append(
                    ReflectionInsight(
                        insight_type="trend",
                        summary=f"Progress in {cat}: {excerpt}",
                        confidence=0.8,
                        evidence_ids=[_memory_id(mem)],
                        recommended_action="preserve",
                        metadata={"category": cat, "trend": "strengthening"},
                    )
                )

            if weakening_rows:
                mem = weakening_rows[0]
                excerpt = _memory_content(mem)[:80]
                insights.append(
                    ReflectionInsight(
                        insight_type="warning",
                        summary=f"Decline in {cat}: {excerpt}",
                        confidence=0.8,
                        evidence_ids=[_memory_id(mem)],
                        recommended_action="review",
                        metadata={"category": cat, "trend": "weakening"},
                    )
                )

        return insights

    def refresh_pinned_questions(
        self,
        user_id: str,
        tenant_id: str = "default",
        agent_id: str | None = None,
    ) -> dict[str, int]:
        """Delta-refresh pinned mental models (standing questions, FOR-47).

        Delegates to ``reflect.refresh_pinned_mental_models``: stale pinned
        answers are recomputed in full, fresh ones only consume memories
        created after their ``refresh_watermark``, gated by the cross-encoder
        reranker when it is enabled.
        """
        return refresh_pinned_mental_models(user_id=user_id, tenant_id=tenant_id, agent_id=agent_id)

    def _store_reflection(
        self,
        conn: Any,
        report: ReflectionReport,
        user_id: str,
        tenant_id: str,
    ) -> None:
        """Store reflection report as a memory for continuity."""
        try:
            now = datetime.now(UTC).isoformat()
            content = (
                f"[Reflection: {report.period}] {report.memories_analyzed} memories analyzed, {len(report.insights)} "
                f"insights found. Overall trend: {report.trend_summary.get('overall', 'unknown')}"
            )

            # Build gist from insight summaries for quick retrieval
            insight_summaries = [i.summary for i in report.insights]
            gist = "; ".join(insight_summaries) if insight_summaries else report.trend_summary.get("overall", "unknown")

            conn.execute(
                """INSERT OR REPLACE INTO memories
                (id, user_id, tenant_id, scope, retention, content,
                tags, emotional_context, metrics, gist,
                is_ghost, synthesized_from, created_at, updated_at,
                category, importance)
                VALUES (?, ?, ?, 'session', 'long_term', ?,
                ?, ?, ?, ?,
                0, ?, ?, ?,
                ?, ?)""",
                (
                    report.report_id,
                    user_id,
                    tenant_id,
                    content,
                    json.dumps([f"reflection:{report.period}"]),
                    json.dumps({}),
                    json.dumps({"insights": len(report.insights)}),
                    gist,
                    json.dumps([]),
                    now,
                    now,
                    "reflection",
                    0.9,  # Reflection memories are high importance
                ),
            )
            conn.commit()
        except Exception as e:
            logger.error(f"Failed to store reflection report {report.report_id}: {e}", exc_info=True)
            with contextlib.suppress(Exception):
                conn.rollback()


# Global instance management
class _ReflectionEngineSingleton:
    """Module-level singleton for ReflectionEngine."""

    _instance: ReflectionEngine | None = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(cls, db_path: str | None = None) -> ReflectionEngine:
        """Get or create global reflection engine instance (thread-safe)."""
        with cls._lock:
            if cls._instance is None:
                if db_path is None:
                    db_path = DB_PATH or DB_URL
                if db_path is None:
                    raise RuntimeError("DB_PATH or DB_URL must be configured")
                cls._instance = ReflectionEngine(db_path)
            return cls._instance

    @classmethod
    def reset(cls) -> None:
        """Reset global reflection engine (for testing)."""
        with cls._lock:
            cls._instance = None


def get_reflection_engine(db_path: str | None = None) -> ReflectionEngine:
    """Get or create global reflection engine instance (thread-safe)."""
    return _ReflectionEngineSingleton.get_instance(db_path)


def reset_reflection_engine() -> None:
    """Reset global reflection engine (for testing)."""
    _ReflectionEngineSingleton.reset()
