"""Markdown mirror of the derived layer — render, regen, proposals (FOR-51..FOR-54)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from foresight import llm_client, markdown_mirror as mm, reflect as reflect_mod
from foresight.reflect import UserScope
from foresight.server import (
    USER_ID,
    ManageMemoriesParams,
    manage_memories,
)
from foresight.tenant_context import (
    reset_tenant_context,
    set_current_account_id,
    set_current_user_id,
)

TENANT = "_test_"
SCOPE = UserScope(user_id=USER_ID, tenant_id=TENANT)


@pytest.fixture(autouse=True)
def setup_test_ctx():
    set_current_user_id("_test_user_")
    set_current_account_id(TENANT)
    yield
    reset_tenant_context()


@pytest.fixture(autouse=True)
def extractive_llm(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise llm_client.LLMError("no provider in tests")

    monkeypatch.setattr(llm_client, "default_llm_call", _boom)


def _store(content: str, **kwargs) -> str:
    result = manage_memories(ManageMemoriesParams(action="store", content=content, category="fact", **kwargs))
    match = re.search(r"Stored memory (\S+)\.", result)
    assert match, result
    return match.group(1)


def _store_static(content: str) -> str:
    """Store a long-term fact so it lands on ``profile/static.md``."""
    return _store(content, scope="trait", retention="long_term")


def _pin(question: str) -> dict:
    return reflect_mod.pin_question(question, user_id=USER_ID, tenant_id=TENANT)


def test_render_is_deterministic_and_lane_scoped():
    _store(f"the mirror test fact alpha ({datetime.now(UTC).isoformat()})")
    _pin("what is the mirror test fact?")

    first = mm.render_mirror(SCOPE)
    second = mm.render_mirror(SCOPE)

    assert [p.path for p in first] == [p.path for p in second]
    assert [p.content for p in first] == [p.content for p in second]

    paths = {p.path for p in first}
    assert "README.md" in paths
    profile = next(p for p in paths if p.endswith("profile/static.md"))
    assert profile.startswith("tenant-")
    assert "/user-" in profile
    assert "/project-" in profile
    assert "/agent-" in profile
    assert any(p.endswith("profile/derived/standing-questions.md") for p in paths)
    assert any(p.endswith("index.md") for p in paths)


def test_write_mirror_regenerates_byte_identically(tmp_path: Path):
    _store_static(f"the regen fact bravo ({datetime.now(UTC).isoformat()})")

    root = tmp_path / "mirror"
    mm.write_mirror(SCOPE, root)
    snapshot = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    # Delete the tree and regenerate: Postgres is the source of truth.
    for path in root.rglob("*"):
        if path.is_file():
            path.unlink()
    mm.write_mirror(SCOPE, root)
    regen = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    assert snapshot == regen


def test_second_sync_reports_unchanged_and_no_conflicts(tmp_path: Path):
    _store_static(f"the steady fact charlie ({datetime.now(UTC).isoformat()})")

    root = tmp_path / "mirror"
    mm.write_mirror(SCOPE, root)
    result = mm.write_mirror(SCOPE, root)

    assert result["conflicted"] == []
    assert result["proposals"] == []
    assert result["unchanged"]


def test_managed_block_edit_surfaces_as_proposal(tmp_path: Path):
    _store_static(f"the editable fact delta ({datetime.now(UTC).isoformat()})")

    root = tmp_path / "mirror"
    mm.write_mirror(SCOPE, root)

    page = next(p for p in root.rglob("*.md") if p.name == "static.md")
    text = page.read_text()
    edited = text.replace("- the editable fact", "- human note: the editable fact", 1)
    assert edited != text
    page.write_text(edited)

    proposals = mm.read_proposals(root)
    assert proposals
    assert any("human note" in p["after"] for p in proposals)

    # A sync must not clobber the edit; it reports the conflict instead.
    result = mm.write_mirror(SCOPE, root)
    assert "static.md" in result["conflicted"] or any("static.md" in c for c in result["conflicted"])
    assert "human note" in page.read_text()


def test_first_sync_keeps_reader_text_above_the_managed_block(tmp_path: Path):
    _store_static(f"the carried fact echo ({datetime.now(UTC).isoformat()})")

    root = tmp_path / "mirror"
    root.mkdir()
    readme = root / "README.md"
    readme.write_text("# my mirror notes\n\nkeep me\n")

    result = mm.write_mirror(SCOPE, root)

    text = readme.read_text()
    assert "keep me" in text
    assert mm.MANAGED_START in text
    assert "README.md" in result["written"]

    # A second sync leaves the reader's text alone and rewrites nothing.
    again = mm.write_mirror(SCOPE, root)
    assert again["unchanged"]
    assert readme.read_text() == text


def test_existing_blank_page_is_filled_on_first_sync(tmp_path: Path):
    _store_static(f"the blank fact golf ({datetime.now(UTC).isoformat()})")

    root = tmp_path / "mirror"
    root.mkdir()
    readme = root / "README.md"
    readme.write_text("")

    result = mm.write_mirror(SCOPE, root)

    assert "README.md" in result["written"]
    assert mm.MANAGED_START in readme.read_text()
    assert result["conflicted"] == []


def test_submit_mirror_proposals_files_pending_review_memory(tmp_path: Path):
    _store_static(f"the proposal fact echo ({datetime.now(UTC).isoformat()})")

    root = tmp_path / "mirror"
    mm.write_mirror(SCOPE, root)

    page = next(p for p in root.rglob("*.md") if p.name == "static.md")
    page.write_text(page.read_text().replace("- the proposal fact", "- reviewed tweak: the proposal fact", 1))
    mm.write_mirror(SCOPE, root)  # surfaces the conflict, keeps the edit

    dry = mm.submit_mirror_proposals(root, SCOPE, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["proposals_found"] >= 1

    result = mm.submit_mirror_proposals(root, SCOPE)
    assert result["submitted"]

    rows = reflect_mod._fetch_all(
        "SELECT content, review_status, inferred, category FROM memories "
        "WHERE tenant_id = ? AND user_id = ? AND category = ?",
        (TENANT, USER_ID, "mirror_proposal"),
    )
    assert rows
    assert all(r["review_status"] == "pending" for r in rows)
    assert all(r["inferred"] == 1 for r in rows)
    assert any("reviewed tweak" in r["content"] for r in rows)

    # Resubmitting the same edits dedupes instead of duplicating proposals.
    again = mm.submit_mirror_proposals(root, SCOPE)
    assert again["submitted"] == []
    assert again["skipped"]


def test_sensitive_memories_render_as_stubs(tmp_path: Path):
    manage_memories(
        ManageMemoriesParams(
            action="store",
            content="the vault combination is hunter2 and stays secret",
            category="fact",
            scope="trait",
            retention="long_term",
        )
    )
    # Flag the row sensitive directly so the mirror must stub it.
    reflect_mod._execute(
        "UPDATE memories SET is_sensitive = 1 WHERE tenant_id = ? AND user_id = ? AND content LIKE ?",
        (TENANT, USER_ID, "%hunter2%"),
    )

    root = tmp_path / "mirror"
    mm.write_mirror(SCOPE, root)

    static = next(p for p in root.rglob("static.md"))
    text = static.read_text()
    assert mm.SENSITIVE_STUB in text
    assert "hunter2" not in text
