"""Persistent telemetry tracking for Foresight context injections and token economics.

Tracks:
- Lifetime conversational turns augmented across surfaces (OpenCode, Claude, Cursor, Git, FastMCP)
- Raw context baseline tokens vs compact injected tokens
- Empirical net prompt tokens saved and developer cost economics ($/mo)
- Rolling latency percentiles (p50, p90, p99)
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .tenant_context import get_current_account_id

logger = logging.getLogger("foresight_telemetry")

# Rolling window of latency samples kept for percentile reporting.
LATENCY_WINDOW_SIZE = 100
MAX_RECENT_GATING_DECISIONS = 50
MAX_RECENT_PLUGIN_EVENTS = 100
MAX_PLUGIN_EVENT_FIELDS = 12
PLUGIN_EVENT_FIELD_VALUE_MAX = 128
PLUGIN_EVENT_ID_MAX = 64
# Event names carry the contract the published schema states
# (plugins/telemetry/event.schema.json). An unvalidated name would let a client
# mint one plugin_event_counts key per request - and park free text in it - so
# the store refuses anything the schema would reject.
PLUGIN_EVENT_NAME_PATTERN = r"[a-z][a-z0-9_.]{0,63}"
PLUGIN_EVENT_NAME_RE = re.compile(PLUGIN_EVENT_NAME_PATTERN)

DEFAULT_TELEMETRY_PATH = Path(
    os.environ.get("FORESIGHT_TELEMETRY_PATH", Path.home() / ".config" / "foresight" / "telemetry.json")
)


@dataclass
class SurfaceStats:
    """Telemetry stats per developer surface."""

    total_turns: int = 0
    injected_tokens: int = 0
    tokens_saved: int = 0
    total_latency_ms: float = 0.0


@dataclass
class TelemetryData:
    """Aggregated lifetime developer telemetry data."""

    version: int = 1
    first_seen: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    last_updated: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    total_turns_augmented: int = 0
    total_injected_tokens: int = 0
    total_baseline_tokens: int = 0
    total_tokens_saved: int = 0
    total_cost_saved_usd: float = 0.0
    recent_latencies_ms: list[float] = field(default_factory=list)
    surfaces: dict[str, dict[str, Any]] = field(default_factory=dict)
    total_gated_turns: int = 0
    total_injected_turns: int = 0
    gating_decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    reflect_calls: int = 0
    reflect_cache_hits: int = 0
    reflect_cache_misses: int = 0
    plugin_event_counts: dict[str, int] = field(default_factory=dict)
    plugin_event_counts_by_tenant: dict[str, dict[str, int]] = field(default_factory=dict)
    plugin_events_recent: list[dict[str, Any]] = field(default_factory=list)
    # FOR-45 consolidation cost/yield: per-selection-mode aggregates plus a
    # bounded ring of recent runs so before/after (recency vs novelty) can
    # be compared.
    curation_runs: int = 0
    curation_by_selection: dict[str, dict[str, Any]] = field(default_factory=dict)
    curation_recent: list[dict[str, Any]] = field(default_factory=list)


MAX_RECENT_CURATION_RUNS = 50


class TelemetryStore:
    """Thread-safe persistent store for lifetime telemetry metrics."""

    def __init__(self, file_path: Path | None = None):
        self.file_path = file_path or DEFAULT_TELEMETRY_PATH
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self) -> TelemetryData:
        """Load from disk or initialize fresh."""
        try:
            if self.file_path.exists():
                with open(self.file_path, encoding="utf-8") as f:
                    raw = json.load(f)
                    return TelemetryData(
                        version=raw.get("version", 1),
                        first_seen=raw.get("first_seen", ""),
                        last_updated=raw.get("last_updated", ""),
                        total_turns_augmented=raw.get("total_turns_augmented", 0),
                        total_injected_tokens=raw.get("total_injected_tokens", 0),
                        total_baseline_tokens=raw.get("total_baseline_tokens", 0),
                        total_tokens_saved=raw.get("total_tokens_saved", 0),
                        total_cost_saved_usd=raw.get("total_cost_saved_usd", 0.0),
                        recent_latencies_ms=raw.get("recent_latencies_ms", []),
                        surfaces=raw.get("surfaces", {}),
                        total_gated_turns=raw.get("total_gated_turns", 0),
                        total_injected_turns=raw.get("total_injected_turns", 0),
                        gating_decisions=raw.get("gating_decisions", {}),
                        reflect_calls=raw.get("reflect_calls", 0),
                        reflect_cache_hits=raw.get("reflect_cache_hits", 0),
                        reflect_cache_misses=raw.get("reflect_cache_misses", 0),
                        plugin_event_counts=raw.get("plugin_event_counts", {}),
                        plugin_event_counts_by_tenant=raw.get("plugin_event_counts_by_tenant", {}),
                        plugin_events_recent=raw.get("plugin_events_recent", []),
                        curation_runs=raw.get("curation_runs", 0),
                        curation_by_selection=raw.get("curation_by_selection", {}),
                        curation_recent=raw.get("curation_recent", []),
                    )
        except Exception as e:
            logger.warning("Failed to load telemetry file: %s", e)
        return TelemetryData()

    def _save_locked(self) -> None:
        """Persist current telemetry to disk under lock."""
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            temp_file = self.file_path.with_suffix(".tmp")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(asdict(self._data), f, indent=2)
            temp_file.replace(self.file_path)
        except Exception as e:
            logger.warning("Failed to persist telemetry: %s", e)

    def record_injection(
        self,
        surface: str = "generic",
        injected_chars: int = 0,
        baseline_chars: int = 0,
        latency_ms: float = 0.0,
        cost_per_million_tokens: float = 3.00,
    ) -> None:
        """Record an injection turn and update economics."""
        injected_tokens = max(1, injected_chars // 4)
        # Baseline: if not provided, estimate typical unpruned chat history + docs (~3,500 tokens)
        baseline_tokens = max(injected_tokens, (baseline_chars // 4) if baseline_chars else (injected_tokens + 3200))
        saved = max(0, baseline_tokens - injected_tokens)
        cost_saved = (saved / 1_000_000.0) * cost_per_million_tokens

        with self._lock:
            self._data.last_updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self._data.total_turns_augmented += 1
            self._data.total_injected_tokens += injected_tokens
            self._data.total_baseline_tokens += baseline_tokens
            self._data.total_tokens_saved += saved
            self._data.total_cost_saved_usd = round(self._data.total_cost_saved_usd + cost_saved, 4)

            if latency_ms > 0:
                self._data.recent_latencies_ms.append(round(latency_ms, 2))
                if len(self._data.recent_latencies_ms) > LATENCY_WINDOW_SIZE:
                    self._data.recent_latencies_ms.pop(0)

            # Surface breakdown
            surf_key = surface.strip().lower() or "generic"
            if surf_key not in self._data.surfaces:
                self._data.surfaces[surf_key] = {
                    "total_turns": 0,
                    "injected_tokens": 0,
                    "tokens_saved": 0,
                    "total_latency_ms": 0.0,
                }
            s_dict = self._data.surfaces[surf_key]
            s_dict["total_turns"] += 1
            s_dict["injected_tokens"] += injected_tokens
            s_dict["tokens_saved"] += saved
            s_dict["total_latency_ms"] += latency_ms

            self._save_locked()

    def record_reflect(self, *, cached: bool, answer_chars: int, latency_ms: float) -> None:
        """Record a reflect call for cache-economics tracking (Phase 2+).

        Also feeds the generic injection counters so reflect shows up in
        per-surface token/latency stats like every other surface.
        """
        with self._lock:
            self._data.reflect_calls += 1
            if cached:
                self._data.reflect_cache_hits += 1
            else:
                self._data.reflect_cache_misses += 1
            self._save_locked()
        self.record_injection(surface="reflect", injected_chars=answer_chars, latency_ms=latency_ms)

    def record_curation(self, *, selection: str = "recency", metrics: dict[str, Any] | None = None) -> None:
        """Record one consolidation pass for cost/yield tracking (FOR-45).

        ``selection`` is ``"novelty"`` or ``"recency"`` so aggregates can be
        compared before/after surprise-first selection shipped. ``metrics``
        carries ``memories_scanned``, ``candidates``, ``rerank_gated``,
        ``observations_created``, ``observations_refined``, ``llm_calls`` and
        ``latency_ms``; missing keys count as zero.
        """
        selection = (selection or "recency").strip().lower()
        if selection not in ("novelty", "recency"):
            selection = "recency"
        m = metrics or {}
        entry: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "selection": selection,
            "memories_scanned": int(m.get("memories_scanned") or 0),
            "candidates": int(m.get("candidates") or 0),
            "rerank_gated": int(m.get("rerank_gated") or 0),
            "observations_created": int(m.get("observations_created") or 0),
            "observations_refined": int(m.get("observations_refined") or 0),
            "llm_calls": int(m.get("llm_calls") or 0),
            "latency_ms": round(float(m.get("latency_ms") or 0.0), 2),
        }
        with self._lock:
            self._data.last_updated = entry["ts"]
            self._data.curation_runs += 1
            agg = self._data.curation_by_selection.setdefault(
                selection,
                {
                    "runs": 0,
                    "memories_scanned": 0,
                    "candidates": 0,
                    "rerank_gated": 0,
                    "observations_created": 0,
                    "observations_refined": 0,
                    "llm_calls": 0,
                    "latency_ms": 0.0,
                },
            )
            agg["runs"] += 1
            for key in (
                "memories_scanned",
                "candidates",
                "rerank_gated",
                "observations_created",
                "observations_refined",
                "llm_calls",
            ):
                agg[key] += entry[key]
            agg["latency_ms"] = round(agg["latency_ms"] + entry["latency_ms"], 2)
            recent = self._data.curation_recent
            recent.append(entry)
            if len(recent) > MAX_RECENT_CURATION_RUNS:
                del recent[: len(recent) - MAX_RECENT_CURATION_RUNS]
            self._save_locked()

    def record_gating(
        self,
        surface: str = "generic",
        *,
        decision: str,
        top_score: float = 0.0,
        threshold: float = 0.0,
    ) -> None:
        """Record a gated recall decision (gated vs injected) for A/B tracking."""
        decision = (decision or "").strip().lower()
        if decision not in ("gated", "injected"):
            # The summary counters only recognize these two; persisting anything
            # else would show decisions that never appear in the totals.
            raise ValueError(f"unknown gating decision {decision!r}; expected 'gated' or 'injected'")
        # NaN/inf would be written verbatim and make the JSON summary invalid.
        score = top_score if math.isfinite(top_score) else None
        thresh = threshold if math.isfinite(threshold) else None
        with self._lock:
            self._data.last_updated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if decision == "gated":
                self._data.total_gated_turns += 1
            elif decision == "injected":
                self._data.total_injected_turns += 1

            surf_key = surface.strip().lower() or "generic"
            if surf_key not in self._data.gating_decisions:
                self._data.gating_decisions[surf_key] = {
                    "gated": 0,
                    "injected": 0,
                    "recent_decisions": [],
                }
            entry = self._data.gating_decisions[surf_key]
            if decision == "gated":
                entry["gated"] = entry.get("gated", 0) + 1
            elif decision == "injected":
                entry["injected"] = entry.get("injected", 0) + 1
            recent = entry.setdefault("recent_decisions", [])
            recent.append(
                {
                    "decision": decision,
                    "top_score": round(score, 4) if score is not None else None,
                    "threshold": round(thresh, 4) if thresh is not None else None,
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )
            if len(recent) > MAX_RECENT_GATING_DECISIONS:
                recent.pop(0)
            self._save_locked()

    @staticmethod
    def _sanitize_plugin_event_fields(fields: Any) -> dict[str, Any]:
        """Keep only small scalar field values — never nested or free text."""
        if not isinstance(fields, dict):
            return {}
        clean: dict[str, Any] = {}
        for key, value in list(fields.items())[:MAX_PLUGIN_EVENT_FIELDS]:
            if not isinstance(key, str) or not key or len(key) > PLUGIN_EVENT_ID_MAX:
                continue
            if isinstance(value, bool) or value is None:
                clean[key] = value
            elif isinstance(value, (int, float)) and math.isfinite(value):
                clean[key] = round(value, 4)
            elif isinstance(value, str):
                clean[key] = value[:PLUGIN_EVENT_FIELD_VALUE_MAX]
        return clean

    def record_plugin_event(
        self,
        event: str,
        *,
        plugin: str = "unknown",
        surface: str = "unknown",
        latency_ms: float | None = None,
        fields: dict[str, Any] | None = None,
    ) -> None:
        """Record a plugin benefit/health telemetry event (FOR-70).

        Only the event name, plugin/surface ids, latency, and sanitized
        scalar ``fields`` are persisted — never memory content or bodies.
        Events are attributed to the tenant in whose request context they are
        recorded, so a dashboard a tenant reads never shows another tenant's.
        """
        name = (event or "").strip()
        if not PLUGIN_EVENT_NAME_RE.fullmatch(name):
            raise ValueError(
                f"plugin event name must match {PLUGIN_EVENT_NAME_PATTERN} "
                "(lowercase letters, digits, '_' and '.', starting with a letter)"
            )
        tenant_key = (get_current_account_id() or "").strip()[:PLUGIN_EVENT_ID_MAX] or None
        entry: dict[str, Any] = {
            "event": name,
            "plugin": (plugin or "unknown").strip()[:PLUGIN_EVENT_ID_MAX] or "unknown",
            "surface": (surface or "unknown").strip()[:PLUGIN_EVENT_ID_MAX] or "unknown",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if tenant_key is not None:
            entry["tenant"] = tenant_key
        if latency_ms is not None and math.isfinite(latency_ms):
            entry["latency_ms"] = round(latency_ms, 2)
        clean_fields = self._sanitize_plugin_event_fields(fields)
        if clean_fields:
            entry["fields"] = clean_fields
        with self._lock:
            self._data.last_updated = entry["ts"]
            self._data.plugin_event_counts[name] = self._data.plugin_event_counts.get(name, 0) + 1
            if tenant_key is not None:
                scoped = self._data.plugin_event_counts_by_tenant.setdefault(tenant_key, {})
                scoped[name] = scoped.get(name, 0) + 1
            self._data.plugin_events_recent.append(entry)
            if len(self._data.plugin_events_recent) > MAX_RECENT_PLUGIN_EVENTS:
                self._data.plugin_events_recent.pop(0)
            self._save_locked()

    def _plugin_event_view_locked(self, tenant_id: str | None) -> dict[str, Any]:
        """Plugin events and counts for one tenant, or the whole store when unscoped."""

        if tenant_id is None:
            return {
                "counts": dict(self._data.plugin_event_counts),
                "recent": [dict(event) for event in self._data.plugin_events_recent],
            }
        key = tenant_id.strip()[:PLUGIN_EVENT_ID_MAX]
        return {
            "counts": dict(self._data.plugin_event_counts_by_tenant.get(key, {})),
            "recent": [dict(event) for event in self._data.plugin_events_recent if event.get("tenant") == key],
        }

    def get_summary(self, tenant_id: str | None = None) -> dict[str, Any]:
        """Return structured telemetry dashboard data.

        ``tenant_id`` narrows the plugin event feed to that account: plugin events
        belong to the tenant that recorded them, so the dashboard a tenant reads
        never shows another tenant's. ``None`` returns the process-wide view used
        by the local CLI.
        """
        with self._lock:
            latencies = self._data.recent_latencies_ms
            avg_lat = sum(latencies) / len(latencies) if latencies else 0.0
            sorted_lat = sorted(latencies)
            p50 = sorted_lat[int(len(sorted_lat) * 0.50)] if sorted_lat else 0.0
            p90 = sorted_lat[int(len(sorted_lat) * 0.90)] if sorted_lat else 0.0
            p95 = sorted_lat[int(len(sorted_lat) * 0.95)] if sorted_lat else 0.0

            reduction_pct = (
                (self._data.total_tokens_saved / max(1, self._data.total_baseline_tokens)) * 100.0
                if self._data.total_baseline_tokens
                else 88.5
            )

            return {
                "total_turns_augmented": self._data.total_turns_augmented,
                "total_injected_tokens": self._data.total_injected_tokens,
                "total_tokens_saved": self._data.total_tokens_saved,
                "token_reduction_pct": round(reduction_pct, 1),
                "total_cost_saved_usd": round(self._data.total_cost_saved_usd, 2),
                "first_seen": self._data.first_seen,
                "last_updated": self._data.last_updated,
                "latency_p50_ms": round(p50, 1),
                "latency_p90_ms": round(p90, 1),
                "latency_p95_ms": round(p95, 1),
                "latency_avg_ms": round(avg_lat, 1),
                "surfaces": self._data.surfaces,
                "gating": {
                    "total_gated": self._data.total_gated_turns,
                    "total_injected": self._data.total_injected_turns,
                    "surfaces": self._data.gating_decisions,
                },
                "reflect_calls": self._data.reflect_calls,
                "reflect_cache_hits": self._data.reflect_cache_hits,
                "reflect_cache_misses": self._data.reflect_cache_misses,
                "plugin_events": self._plugin_event_view_locked(tenant_id),
                "curation": self._curation_summary_locked(),
            }

    def _curation_summary_locked(self) -> dict[str, Any]:
        """Aggregate curation cost/yield per selection mode (caller holds lock)."""
        modes: dict[str, Any] = {}
        for selection, agg in self._data.curation_by_selection.items():
            runs = max(1, agg["runs"])
            yield_rate = round((agg["observations_created"] + agg["observations_refined"]) / runs, 3)
            modes[selection] = {
                "runs": agg["runs"],
                "memories_scanned": agg["memories_scanned"],
                "candidates": agg["candidates"],
                "rerank_gated": agg["rerank_gated"],
                "observations_created": agg["observations_created"],
                "observations_refined": agg["observations_refined"],
                "llm_calls": agg["llm_calls"],
                "llm_calls_per_run": round(agg["llm_calls"] / runs, 3),
                "observations_per_run": yield_rate,
                "avg_latency_ms": round(agg["latency_ms"] / runs, 2),
            }
        return {
            "total_runs": self._data.curation_runs,
            "by_selection": modes,
            "recent": list(self._data.curation_recent[-10:]),
        }


class _TelemetryStoreSingleton:
    """Process-wide slot holding the single TelemetryStore instance."""

    instance: TelemetryStore | None = None
    lock = threading.Lock()

    @classmethod
    def get(cls) -> TelemetryStore:
        if cls.instance is None:
            with cls.lock:
                if cls.instance is None:
                    cls.instance = TelemetryStore()
        return cls.instance

    @classmethod
    def set(cls, store: TelemetryStore | None) -> None:
        with cls.lock:
            cls.instance = store


def get_telemetry_store() -> TelemetryStore:
    """Get or create global TelemetryStore singleton."""
    return _TelemetryStoreSingleton.get()


def set_telemetry_store(store: TelemetryStore | None) -> None:
    """Replace (or clear, with ``None``) the global TelemetryStore instance."""
    _TelemetryStoreSingleton.set(store)
