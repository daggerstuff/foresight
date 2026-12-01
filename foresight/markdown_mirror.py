"""Deterministic Markdown mirror of the memory profile (FOR-51..FOR-54).

The mirror is a tree of Markdown files rendered from the store. It is a
projection, never a source of truth: every page carries its content inside a
managed block, and anything a human writes outside those markers survives
regeneration. An edit *inside* a managed block is never silently overwritten —
it is reported as a proposal so the change can be reviewed and applied to the
store first.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .connection_pool import get_db_connection
from .encryption import decrypt_if_encrypted
from .observations import list_observations
from .reflect import UserScope, list_pinned_mental_models
from .skill_crystallization import list_skills
from .sql_helpers import join_sql_parts, placeholders
from .subconscious import get_context_block_agent

logger = logging.getLogger("foresight_markdown_mirror")

MIRROR_VERSION = 1
MIRROR_DIRNAME = "foresight-memory"
MANIFEST_NAME = ".foresight-mirror.json"
MANAGED_START = "<!-- foresight:managed:start -->"
MANAGED_END = "<!-- foresight:managed:end -->"
INDEX_PREFIX = "<!-- foresight:index "
REGENERATE_COMMAND = "foresight export --markdown"
SENSITIVE_STUB = "_[redacted: this memory is marked sensitive]_"
UNREVIEWED_NOTE = "Unreviewed inferred memories are excluded until they are approved."

_STATIC_SCOPES = ("trait", "fact")
_STATIC_RETENTIONS = ("long_term", "permanent")
_DYNAMIC_SCOPES = ("session", "arc")
_INDEX_RE = re.compile(r"<!-- foresight:index (\{.*\}) -->")
_PROPOSAL_CATEGORY = "mirror_proposal"


@dataclass(frozen=True)
class MirrorConfig:
    """Tuning for one mirror render."""

    include_dynamic: bool = True
    include_observations: bool = True
    include_standing_questions: bool = True
    include_blocks: bool = True
    include_skills: bool = True
    redact_sensitive: bool = True
    max_memories: int = 200
    max_observations: int = 50
    max_questions: int = 50


@dataclass(frozen=True)
class MirrorFile:
    """One rendered page, addressed by its path under the mirror root."""

    path: str
    content: str

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "content": self.content}


@dataclass
class _Page:
    path: str
    title: str
    intro: str
    bullets: list[str] = field(default_factory=list)
    index: dict[str, str] = field(default_factory=dict)


def _slug(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return (slug or "item")[:max_len].strip("-") or "item"


def _lane_prefix(scope: UserScope) -> str:
    """Namespace-lane folder hierarchy: tenant / user / project / agent."""
    return (
        f"tenant-{_slug(scope.tenant_id, 32)}/"
        f"user-{_slug(scope.user_id, 32)}/"
        f"project-{_slug(scope.project or 'default', 32)}/"
        f"agent-{_slug(scope.agent_id or 'default', 32)}/"
    )


def _content_key(text: str) -> str:
    """Stable short hash used to map a rendered line back to its memory."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _one_line(text: str) -> str:
    """Collapse a memory body into a single list line."""
    return " ".join(str(text).split())


def _bullet(text: str) -> str:
    return f"- {_one_line(text)}"


def _source_hash(pages: list[MirrorFile]) -> str:
    """Digest of the rendered tree, for provenance only (never a timestamp)."""
    digest = hashlib.sha256()
    for page in sorted(pages, key=lambda p: p.path):
        digest.update(page.path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(page.content.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def _render_page(page: _Page, *, footer: str = "") -> MirrorFile:
    lines = [f"# {page.title}", "", page.intro, ""]
    lines.extend(page.bullets)
    if not page.bullets:
        lines.append("_Nothing recorded yet._")
    lines.append("")
    if page.index:
        index_json = json.dumps(page.index, sort_keys=True, separators=(",", ":"))
        lines.append(f"{INDEX_PREFIX}{index_json} -->")
    if footer:
        lines.append(footer)
    body = "\n".join(lines).rstrip("\n") + "\n"
    return MirrorFile(path=page.path, content=body)


def _lane_clause(scope: UserScope, *, alias: str = "") -> tuple[str, list[Any]]:
    """Lane predicate for memories: caller's lane plus the shared lane."""
    prefix = f"{alias}." if alias else ""
    frag = f" AND ({prefix}agent_id IS NULL OR {prefix}agent_id = 'default' OR {prefix}agent_id = ?)"
    params: list[Any] = [scope.agent_id or "default"]
    frag += f" AND ({prefix}project IS NULL OR {prefix}project = 'default' OR {prefix}project = ?)"
    params.append(scope.project or "default")
    return frag, params


def _query_memories(
    scope: UserScope,
    scopes: tuple[str, ...],
    *,
    retentions: tuple[str, ...] | None = None,
    limit: int,
) -> list[dict[str, Any]]:
    """Read published (reviewed, live) memories for one profile layer."""
    lane_frag, lane_params = _lane_clause(scope)
    retention_frag = ""
    params: list[Any] = [scope.user_id, scope.tenant_id, *scopes]
    if retentions:
        retention_frag = join_sql_parts(" AND retention IN (", placeholders(len(retentions)), ")")
        params.extend(retentions)
    params.extend(lane_params)
    conn = get_db_connection()
    try:
        rows = conn.execute(
            join_sql_parts(
                """
                SELECT id, content, category, scope, importance, retention, created_at, is_sensitive
                FROM memories
                WHERE user_id = ? AND tenant_id = ?
                  AND is_ghost = 0 AND is_latest = 1 AND inferred = 0
                  AND (expired_at IS NULL OR expired_at = '')
                  AND scope IN (""",
                placeholders(len(scopes)),
                ")",
                retention_frag,
                lane_frag,
                " ORDER BY importance DESC, created_at DESC, id LIMIT ?",
            ),
            (*params, limit),
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": row["id"],
            "content": decrypt_if_encrypted(
                str(row["content"] or ""), tenant_id=scope.tenant_id, user_id=scope.user_id
            ),
            "category": row["category"],
            "scope": row["scope"],
            "importance": row["importance"],
            "retention": row["retention"],
            "created_at": row["created_at"],
            "is_sensitive": int(row["is_sensitive"] or 0),
        }
        for row in rows
    ]


@dataclass(frozen=True)
class _MemoryLayer:
    """One profile page's memory selection."""

    path: str
    title: str
    intro: str
    scopes: tuple[str, ...]
    retentions: tuple[str, ...] | None
    limit: int


def _memory_page(scope: UserScope, layer: _MemoryLayer, config: MirrorConfig) -> _Page:
    page = _Page(path=layer.path, title=layer.title, intro=layer.intro)
    for memory in _query_memories(scope, layer.scopes, retentions=layer.retentions, limit=layer.limit):
        if memory["is_sensitive"] and config.redact_sensitive:
            page.bullets.append(f"- {SENSITIVE_STUB}")
            continue
        page.bullets.append(_bullet(memory["content"]))
        page.index[_content_key(_one_line(memory["content"]))] = memory["id"]
    return page


def _observations_page(scope: UserScope, config: MirrorConfig) -> _Page:
    page = _Page(
        path="profile/derived/observations.md",
        title="Observations",
        intro="Patterns distilled from recurring memories, ranked by confidence.",
    )
    for observation in list_observations(scope, limit=config.max_observations):
        text = str(observation.get("observation_text") or "")
        if not text:
            continue
        evidence = int(observation.get("evidence_count") or 0)
        confidence = float(observation.get("confidence") or 0.0)
        page.bullets.append(f"{_bullet(text)} _(confidence {confidence:.2f}, {evidence} evidence)_")
        page.index[_content_key(_one_line(text))] = str(observation.get("id") or "")
    return page


def _questions_page(scope: UserScope, config: MirrorConfig) -> _Page:
    page = _Page(
        path="profile/derived/standing-questions.md",
        title="Standing questions",
        intro="Pinned answers that are re-checked against new memories as they arrive.",
    )
    for model in list_pinned_mental_models(
        user_id=scope.user_id, tenant_id=scope.tenant_id, agent_id=scope.agent_id, limit=config.max_questions
    ):
        question = str(model.get("question_text") or "").strip()
        if not question:
            continue
        answer = _one_line(str(model.get("answer") or ""))
        page.bullets.extend([f"### {question}", "", answer, ""])
    return page


def _block_pages(scope: UserScope) -> list[MirrorFile]:
    agent = get_context_block_agent(scope.user_id, scope.tenant_id, scope.agent_id, scope.project)
    pages: list[MirrorFile] = []
    for block in agent.get_all_blocks():
        label = str(block.get("label") or "")
        content = str(block.get("content") or "").strip()
        if not label or not content:
            continue
        page = _Page(
            path=f"blocks/{label}.md",
            title=f"Context block: {label}",
            intro="Injected into every session at the label's place in the prompt.",
        )
        page.bullets = [content]
        pages.append(_render_page(page))
    return pages


def _skills_pages(scope: UserScope, config: MirrorConfig) -> list[MirrorFile]:
    """Approved SKILL.md packages, rendered verbatim (they are already Markdown)."""
    pages: list[MirrorFile] = []
    try:
        skills = list_skills(scope, status="approved", limit=None, verify_signatures=True, reconcile=False)
    except Exception:
        logger.debug("skill mirror failed (non-fatal)", exc_info=True)
        return pages
    for skill in sorted(skills, key=lambda s: str(s.get("skill_name") or s.get("memory_id") or "")):
        name = str(skill.get("skill_name") or skill.get("memory_id") or "skill")
        content = str(skill.get("content") or "").strip()
        if not content:
            continue
        pages.append(
            MirrorFile(
                path=f"skills/{_slug(name, 64)}.md",
                content=content if content.endswith("\n") else content + "\n",
            )
        )
    return pages[: config.max_memories]


def _index_pages(pages: list[MirrorFile]) -> list[MirrorFile]:
    """One ``index.md`` per folder, listing immediate children deterministically."""
    children: dict[str, set[str]] = {}
    for page in pages:
        parts = page.path.split("/")
        for depth in range(1, len(parts)):
            directory = "/".join(parts[:depth])
            child = parts[depth]
            children.setdefault(directory, set()).add(child + "/" if depth < len(parts) - 1 else child)
    indexes: list[MirrorFile] = []
    for directory in sorted(children):
        entries = sorted(children[directory])
        lines = [f"# Index — {directory}", ""]
        for entry in entries:
            if entry.endswith("/"):
                lines.append(f"- [{entry}]({entry})")
            else:
                lines.append(f"- [{entry}]({entry})")
        indexes.append(MirrorFile(path=f"{directory}/index.md", content="\n".join(lines) + "\n"))
    return indexes


def _readme(pages: list[MirrorFile]) -> MirrorFile:
    listing = "\n".join(f"- `{page.path}`" for page in sorted(pages, key=lambda p: p.path))
    body = "\n".join(
        [
            "# Foresight memory mirror",
            "",
            "This tree is a projection of the memory store, not the source of truth.",
            "",
            f"- mirror version: {MIRROR_VERSION}",
            f"- source digest: `{_source_hash(pages)}`",
            f"- regenerate: `{REGENERATE_COMMAND}`",
            "",
            "Edit inside the `foresight:managed` markers and the next sync reports the",
            "change as a proposal instead of overwriting it. Text outside the markers",
            "is yours and survives regeneration.",
            "",
            UNREVIEWED_NOTE,
            "",
            "## Pages",
            "",
            listing,
            "",
        ]
    )
    return MirrorFile(path="README.md", content=body)


def render_mirror(scope: UserScope, config: MirrorConfig | None = None) -> list[MirrorFile]:
    """Render every mirror page from the store. Pure: no writes, no clock."""
    cfg = config or MirrorConfig()
    layers = [
        _MemoryLayer(
            path="profile/static.md",
            title="Static profile",
            intro="Facts and traits that hold across sessions.",
            scopes=_STATIC_SCOPES,
            retentions=_STATIC_RETENTIONS,
            limit=cfg.max_memories,
        )
    ]
    if cfg.include_dynamic:
        layers.append(
            _MemoryLayer(
                path="profile/dynamic.md",
                title="Dynamic profile",
                intro="Recent session and arc context.",
                scopes=_DYNAMIC_SCOPES,
                retentions=None,
                limit=cfg.max_memories,
            )
        )
    pages: list[MirrorFile] = [_render_page(_memory_page(scope, layer, cfg)) for layer in layers]
    if cfg.include_observations:
        pages.append(_render_page(_observations_page(scope, cfg)))
    if cfg.include_standing_questions:
        pages.append(_render_page(_questions_page(scope, cfg)))
    if cfg.include_blocks:
        pages.extend(_block_pages(scope))
    if cfg.include_skills:
        pages.extend(_skills_pages(scope, cfg))

    prefix = _lane_prefix(scope)
    pages = [MirrorFile(path=f"{prefix}{page.path}", content=page.content) for page in pages]
    pages.extend(_index_pages(pages))
    pages.append(_readme(pages))
    return sorted(pages, key=lambda page: page.path)


# =============================================================================
# Regeneration, proposals, and the manifest
# =============================================================================


def split_managed(text: str) -> tuple[str, str]:
    """Split a page into (managed body, full text). Empty body when absent.

    The managed body is normalized to exactly one trailing newline so the
    value compared against the manifest baseline is stable regardless of
    the whitespace ``compose_page`` places around the markers.
    """
    if MANAGED_START not in text or MANAGED_END not in text:
        return "", text
    head, rest = text.split(MANAGED_START, 1)
    body, tail = rest.split(MANAGED_END, 1)
    normalized = body.strip("\n")
    return (normalized + "\n") if normalized else "", head + tail


def compose_page(existing: str | None, managed: str) -> str:
    """Put a managed body back between the markers, keeping outside text.

    Everything outside the markers belongs to the reader, so a page that already
    exists without markers keeps its own text above the managed block. Only an
    absent or blank page starts at the markers.
    """
    if existing and MANAGED_START in existing and MANAGED_END in existing:
        head, rest = existing.split(MANAGED_START, 1)
        _, tail = rest.split(MANAGED_END, 1)
        return f"{head}{MANAGED_START}\n{managed}{MANAGED_END}{tail}"
    head = f"{existing.rstrip()}\n\n" if existing and existing.strip() else ""
    return f"{head}{MANAGED_START}\n{managed}{MANAGED_END}\n"


def _page_index(managed: str) -> dict[str, str]:
    """Content-hash → memory-id map recorded by the page itself."""
    match = _INDEX_RE.search(managed)
    if not match:
        return {}
    try:
        parsed = json.loads(match.group(1))
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}


def diff_managed(baseline: str, current: str) -> list[dict[str, Any]]:
    """Line diff of two managed bodies, ordered and free of duplicates."""
    a = [line for line in baseline.splitlines() if line.strip()]
    b = [line for line in current.splitlines() if line.strip()]
    index = _page_index(baseline)
    proposals: list[dict[str, Any]] = []
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        before = "\n".join(a[i1:i2])
        after = "\n".join(b[j1:j2])
        kind = "removal" if not after else "addition" if not before else "replace"
        proposals.append(
            {
                "kind": kind,
                "before": before,
                "after": after,
                "memory_id": index.get(_content_key(_one_line(before.lstrip("- ")))) if before else None,
            }
        )
    return proposals


def _load_manifest(root: Path) -> dict[str, Any]:
    path = root / MANIFEST_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": MIRROR_VERSION, "files": {}}
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return {"version": MIRROR_VERSION, "files": {}}
    return data


def _save_manifest(root: Path, files: dict[str, Any]) -> None:
    path = root / MANIFEST_NAME
    payload = {"version": MIRROR_VERSION, "files": files}
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_mirror(scope: UserScope, root: Path | str, config: MirrorConfig | None = None) -> dict[str, Any]:
    """Write the mirror under *root* and report edits instead of clobbering them.

    Returns ``written``, ``unchanged``, ``removed``, ``conflicted`` (pages left
    untouched because a human edited the managed block) and ``proposals``.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    rendered = render_mirror(scope, config)
    manifest = _load_manifest(root)
    previous: dict[str, Any] = manifest.get("files") or {}

    written: list[str] = []
    unchanged: list[str] = []
    conflicted: list[str] = []
    proposals: list[dict[str, Any]] = []
    next_files: dict[str, Any] = {}

    for page in rendered:
        target = root / page.path
        existing = target.read_text(encoding="utf-8") if target.exists() else None
        baseline = (previous.get(page.path) or {}).get("managed")
        current_managed = "" if existing is None else split_managed(existing)[0]

        if existing is not None and baseline is not None and current_managed != baseline:
            edits = diff_managed(baseline, current_managed)
            for edit in edits:
                edit["page"] = page.path
                edit["proposal_id"] = _content_key(f"{page.path}\0{edit['kind']}\0{edit['before']}\0{edit['after']}")
                proposals.append(edit)
            conflicted.append(page.path)
            next_files[page.path] = {"managed": baseline}
            continue

        composed = compose_page(existing, page.content)
        if existing == composed:
            unchanged.append(page.path)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(composed, encoding="utf-8")
            written.append(page.path)
        next_files[page.path] = {"managed": page.content}

    removed: list[str] = []
    rendered_paths = {page.path for page in rendered}
    for stale in sorted(set(previous) - rendered_paths):
        target = root / stale
        baseline = (previous.get(stale) or {}).get("managed")
        if target.exists():
            current_managed = split_managed(target.read_text(encoding="utf-8"))[0]
            if baseline is not None and current_managed != baseline:
                # Someone edited a page the store no longer produces; keep it.
                next_files[stale] = {"managed": baseline}
                conflicted.append(stale)
                continue
            target.unlink()
        removed.append(stale)

    _save_manifest(root, next_files)
    return {
        "root": str(root),
        "written": sorted(written),
        "unchanged": sorted(unchanged),
        "removed": sorted(removed),
        "conflicted": sorted(conflicted),
        "proposals": proposals,
        "source_digest": _source_hash(rendered),
    }


def read_proposals(root: Path | str) -> list[dict[str, Any]]:
    """Report edits currently sitting inside managed blocks, without writing."""
    root = Path(root)
    manifest = _load_manifest(root)
    previous: dict[str, Any] = manifest.get("files") or {}
    proposals: list[dict[str, Any]] = []
    for path, record in sorted(previous.items()):
        target = root / path
        if not target.exists():
            continue
        baseline = (record or {}).get("managed")
        if baseline is None:
            continue
        current_managed = split_managed(target.read_text(encoding="utf-8"))[0]
        if current_managed == baseline:
            continue
        for edit in diff_managed(baseline, current_managed):
            edit["page"] = path
            edit["proposal_id"] = _content_key(f"{path}\0{edit['kind']}\0{edit['before']}\0{edit['after']}")
            proposals.append(edit)
    return proposals


def mirror_root(base: Path | str | None = None) -> Path:
    """Default mirror location: ``./foresight-memory`` under the project root."""
    return Path(base) if base is not None else Path.cwd() / MIRROR_DIRNAME


def submit_mirror_proposals(
    root: Path | str,
    scope: UserScope,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """File mirror edits as pending review-queue proposal memories (FOR-54).

    Reads the managed-block diffs currently sitting in the tree and stores
    each as a ``category='mirror_proposal'`` memory with
    ``review_status='pending'`` and ``inferred=1`` so it stays out of
    retrieval until a human reviews it. Identical proposals dedupe on
    ``content_hash``.
    """
    proposals = read_proposals(root)
    submitted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if not proposals:
        return {"ok": True, "proposals_found": 0, "submitted": [], "skipped": []}

    conn = get_db_connection()
    try:
        for prop in proposals:
            page = str(prop.get("page") or "")
            kind = str(prop.get("kind") or "")
            before = str(prop.get("before") or "")
            after = str(prop.get("after") or "")
            memory_id = prop.get("memory_id")
            proposal_id = str(prop.get("proposal_id") or "")
            content = (
                "Markdown mirror edit proposal\n\n"
                f"- Page: {page}\n"
                f"- Kind: {kind}\n"
                f"- Memory: {memory_id or 'n/a'}\n"
                f"- Proposal: {proposal_id}\n\n"
                f"Before:\n{before}\n\nAfter:\n{after}"
            )
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            existing = conn.execute(
                "SELECT id FROM memories WHERE tenant_id = ? AND user_id = ? AND content_hash = ? "
                "AND category = ? AND review_status = 'pending' LIMIT 1",
                (scope.tenant_id, scope.user_id, content_hash, _PROPOSAL_CATEGORY),
            ).fetchone()
            if existing:
                skipped.append({"page": page, "proposal_id": proposal_id, "reason": "duplicate_pending_proposal"})
                continue
            if dry_run:
                submitted.append({"page": page, "proposal_id": proposal_id, "dry_run": True})
                continue
            now = _utcnow_iso()
            metrics = json.dumps(
                {
                    "page": page,
                    "kind": kind,
                    "memory_id": memory_id,
                    "proposal_id": proposal_id,
                    "mirror_version": MIRROR_VERSION,
                },
                sort_keys=True,
            )
            conn.execute(
                """INSERT INTO memories
                   (id, content, content_hash, scope, retention, category, user_id, tenant_id,
                    created_at, updated_at, tags, emotional_context, metrics,
                    is_ghost, synthesized_from, importance, source_tool,
                    is_sensitive, inferred, review_status, review_reason, agent_id, project,
                    is_latest)
                   VALUES (?, ?, ?, 'session', 'short_term', ?, ?, ?, ?, ?, ?, '{}', ?,
                           0, '[]', 0.3, 'markdown_mirror', 0, 1, 'pending', NULL, ?, ?, 1)
                   ON CONFLICT (id) DO NOTHING""",
                (
                    _content_key(f"{scope.tenant_id}:{scope.user_id}:{proposal_id}"),
                    content,
                    content_hash,
                    _PROPOSAL_CATEGORY,
                    scope.user_id,
                    scope.tenant_id,
                    now,
                    now,
                    json.dumps(["markdown-mirror", "proposal"]),
                    metrics,
                    scope.agent_id or "default",
                    scope.project or "default",
                ),
            )
            conn.commit()
            submitted.append({"page": page, "proposal_id": proposal_id})
    finally:
        conn.close()
    return {
        "ok": True,
        "proposals_found": len(proposals),
        "submitted": submitted,
        "skipped": skipped,
        "dry_run": dry_run,
    }


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()
