"""Standing questions — pinned mental models, delta refresh, static lane (FOR-47..FOR-50)."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from foresight import llm_client, reflect as reflect_mod
from foresight.encryption import ForesightEncryptionEngine
from foresight.server import (
    USER_ID,
    InjectionView,
    ManageMemoriesParams,
    ManageMentalModelsParams,
    ReflectParams,
    _format_injection_output,
    _format_static_and_safety_lanes,
    manage_memories,
    manage_mental_models,
    reflect,
)
from foresight.tenant_context import reset_tenant_context, set_current_account_id, set_current_user_id

TENANT = "_test_"


@pytest.fixture(autouse=True)
def setup_test_ctx():
    set_current_user_id("_test_user_")
    set_current_account_id(TENANT)
    yield
    reset_tenant_context()


@pytest.fixture(autouse=True)
def extractive_llm(monkeypatch):
    """Keep every assertion on the deterministic extractive path."""

    def _boom(*_args, **_kwargs):
        raise llm_client.LLMError("no provider in tests")

    monkeypatch.setattr(llm_client, "default_llm_call", _boom)


def _store(content: str, **kwargs) -> str:
    result = manage_memories(ManageMemoriesParams(action="store", content=content, category="fact", **kwargs))
    match = re.search(r"Stored memory (\S+)\.", result)
    assert match, result
    return match.group(1)


def _pin(question: str, **kwargs) -> dict:
    return reflect_mod.pin_question(question, user_id=USER_ID, tenant_id=TENANT, **kwargs)


def _model(model_id: str) -> dict | None:
    return reflect_mod._fetch_one(
        "SELECT * FROM mental_models WHERE id = ? AND tenant_id = ? AND user_id = ?",
        (model_id, TENANT, USER_ID),
    )


def test_pinned_model_never_expires():
    _store(f"the on-call rotation is weekly ({datetime.now(UTC).isoformat()})")

    model = _pin("what is the on-call rotation?")

    assert model["pinned"] is True
    assert model["expires_at"] is None
    assert model["refresh_watermark"]
    assert model["answer"]


def test_pinned_model_survives_reflect_upsert():
    _store(f"the release train leaves on tuesdays ({datetime.now(UTC).isoformat()})")
    model = _pin("when does the release train leave?")

    # A plain reflect on the same question upserts the cache row.
    reflect(ReflectParams(question="when does the release train leave?"))

    row = _model(model["id"])
    assert row["pinned"] == 1
    assert row["expires_at"] is None


def test_unpin_returns_model_to_reflective_ttl():
    _store(f"the budget review is quarterly ({datetime.now(UTC).isoformat()})")
    model = _pin("how often is the budget review?")

    assert reflect_mod.unpin_mental_model(model["id"], user_id=USER_ID, tenant_id=TENANT) is True

    row = _model(model["id"])
    assert row["pinned"] == 0
    assert row["refresh_watermark"] is None
    assert row["expires_at"] is not None
    assert row["expires_at"] > datetime.now(UTC).isoformat()

    # Unpinning twice is a no-op, not a second mutation.
    assert reflect_mod.unpin_mental_model(model["id"], user_id=USER_ID, tenant_id=TENANT) is False


def test_manage_mental_models_pin_and_unpin_actions():
    _store(f"the incident channel is #ops ({datetime.now(UTC).isoformat()})")

    pinned = json.loads(
        manage_mental_models(ManageMentalModelsParams(action="pin", question="which channel handles incidents?"))
    )
    assert pinned["ok"] is True
    assert pinned["model"]["pinned"] is True
    model_id = pinned["model"]["id"]

    listed = json.loads(manage_mental_models(ManageMentalModelsParams(action="list", pinned=True)))
    assert [m["id"] for m in listed["models"]] == [model_id]

    unpinned = json.loads(manage_mental_models(ManageMentalModelsParams(action="unpin", model_id=model_id)))
    assert unpinned["ok"] is True
    assert unpinned["model"]["pinned"] is False


def test_pin_requires_a_question():
    payload = json.loads(manage_mental_models(ManageMentalModelsParams(action="pin")))

    assert payload["ok"] is False
    assert payload["error"]["message"]


def test_pinned_answers_inject_without_retrieval():
    _store(f"the deploy freeze starts on fridays ({datetime.now(UTC).isoformat()})")
    model = _pin("when does the deploy freeze start?")

    view = InjectionView(memories=[], uid=USER_ID, tenant_id=TENANT, terms=[])

    rendered = _format_injection_output(view)
    assert "[Standing questions]" in rendered
    assert "when does the deploy freeze start?" in rendered

    lanes = _format_static_and_safety_lanes(view)
    assert "Q: when does the deploy freeze start?" in lanes

    # The stored row is what injection reads; nothing was retrieved.
    assert model["id"] in lanes


def test_delta_refresh_only_consumes_memories_after_the_watermark():
    _store(f"the primary region is eu-west-1 ({datetime.now(UTC).isoformat()})")
    model = _pin("which region is primary?")

    first = reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)
    assert first["checked"] >= 1
    assert first["watermark_only"] >= 1

    _store(f"the primary region moves to us-east-2 ({datetime.now(UTC).isoformat()})")

    second = reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)
    assert second["refreshed"] >= 1

    row = _model(model["id"])
    assert "us-east-2" in row["answer"]
    assert f"{reflect_mod.PINNED_ANSWER_UPDATE_HEADER} (" in row["answer"]
    assert row["refresh_watermark"] > model["refresh_watermark"]

    # The new watermark means the same memory is not re-consumed.
    third = reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)
    assert third["refreshed"] == 0
    assert third["watermark_only"] >= 1


def test_stale_pinned_model_recomputes_instead_of_delta_merging():
    memory_id = _store(f"the escalation path is via the on-call lead ({datetime.now(UTC).isoformat()})")
    model = _pin("what is the escalation path?")

    reflect_mod.mark_mental_models_stale([memory_id], user_id=USER_ID, tenant_id=TENANT)
    assert _model(model["id"])["stale"] == 1

    stats = reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)

    assert stats["recomputed"] >= 1
    row = _model(model["id"])
    assert row["stale"] == 0
    assert row["pinned"] == 1


def test_delta_refresh_merges_citations_without_duplicates(monkeypatch):
    class _Reranker:
        def rerank(self, _question, documents):
            return [1.0 if "incident" in doc else 0.0 for doc in documents]

    monkeypatch.setattr("foresight.reflect.get_reranker", _Reranker)

    _store(f"the status page is status.example.com ({datetime.now(UTC).isoformat()})")
    model = _pin("what is the status page?")

    _store(f"the incident review happens on monday ({datetime.now(UTC).isoformat()})")
    reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)
    reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)

    row = _model(model["id"])
    citations = json.loads(row["citations_json"])
    ids = [c["memory_id"] for c in citations]
    assert len(ids) == len(set(ids))
    assert any(c["why_relevant"] == "delta refresh" for c in citations)


def test_reranker_gate_drops_unrelated_delta_memories(monkeypatch):
    class _Reranker:
        def rerank(self, _question, documents):
            return [0.0 for _ in documents]

    monkeypatch.setattr("foresight.reflect.get_reranker", _Reranker)

    _store(f"the vendor contract renews in march ({datetime.now(UTC).isoformat()})")
    model = _pin("when does the vendor contract renew?")
    before = _model(model["id"])["citations_json"]

    _store(f"unrelated: the office plants were watered ({datetime.now(UTC).isoformat()})")
    stats = reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)

    assert stats["refreshed"] == 0
    assert _model(model["id"])["citations_json"] == before


def test_pinned_lane_includes_shared_and_own_agent_lanes():
    _store(f"the shared checklist lives in the wiki ({datetime.now(UTC).isoformat()})")

    shared = reflect_mod.pin_question("where is the shared checklist?", user_id=USER_ID, tenant_id=TENANT)
    own = reflect_mod.pin_question(
        "where is the shared checklist?", user_id=USER_ID, tenant_id=TENANT, agent_id="_test_agent_"
    )

    shared_ids = {
        m["id"]
        for m in reflect_mod.list_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT, agent_id="_test_agent_")
    }
    assert {shared["id"], own["id"]} <= shared_ids

    # An unpinned lane sees only the shared/default lane.
    unscoped = {m["id"] for m in reflect_mod.list_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)}
    assert shared["id"] in unscoped
    assert own["id"] not in unscoped


def test_pinned_models_are_tenant_scoped():
    _store(f"the runbook is in the repo ({datetime.now(UTC).isoformat()})")
    model = _pin("where is the runbook?")

    other = reflect_mod.list_pinned_mental_models(user_id="_other_user_", tenant_id=TENANT)
    assert model["id"] not in {m["id"] for m in other}


def test_watermark_falls_back_to_created_at_for_legacy_rows():
    _store(f"the audit log is append-only ({datetime.now(UTC).isoformat()})")
    model = _pin("what is the audit log shape?")

    legacy = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    reflect_mod._execute(
        "UPDATE mental_models SET refresh_watermark = NULL, created_at = ? WHERE id = ?",
        (legacy, model["id"]),
    )

    stats = reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)

    assert stats["checked"] >= 1
    row = _model(model["id"])
    assert row["refresh_watermark"] is not None


def test_answer_updates_stay_bounded():
    answer = "the deploy freeze starts on fridays"
    for day in range(reflect_mod.PINNED_ANSWER_MAX_UPDATES + 2):
        answer = reflect_mod._append_answer_update(answer, f"delta {day}", f"2026-01-{day + 1:02d}")

    base, updates = reflect_mod._split_answer_updates(answer)

    assert base == "the deploy freeze starts on fridays"
    assert len(updates) == reflect_mod.PINNED_ANSWER_MAX_UPDATES
    assert f"delta {reflect_mod.PINNED_ANSWER_MAX_UPDATES + 1}" in updates[-1]
    assert "delta 0 " not in answer


def test_refresh_upsert_advances_the_watermark_so_deltas_stay_consumed():
    _store(f"the vault rotates keys monthly ({datetime.now(UTC).isoformat()})")
    model = _pin("how often does the vault rotate keys?")
    before = _model(model["id"])["refresh_watermark"]

    _store(f"the vault rotates keys every week ({datetime.now(UTC).isoformat()})")
    # Serving a fresh answer refreshes through store_mental_model, which must move
    # the watermark forward so the delta pass does not replay what it just read.
    reflect_mod.refresh_mental_model(model["id"], user_id=USER_ID, tenant_id=TENANT)

    assert _model(model["id"])["refresh_watermark"] > before

    stats = reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)
    assert stats["refreshed"] == 0
    assert _model(model["id"])["refresh_watermark"] > before


def test_delta_refresh_cites_plaintext_for_encrypted_memories(monkeypatch):
    class _Reranker:
        def rerank(self, _question, documents):
            return [1.0 for _ in documents]

    monkeypatch.setattr("foresight.reflect.get_reranker", _Reranker)

    _store(f"the payroll vendor is acme-pay ({datetime.now(UTC).isoformat()})")
    model = _pin("who is the payroll vendor?")

    with patch.dict(os.environ, {"FORESIGHT_ENCRYPTION_KEY": "test-key-123"}, clear=True):
        engine = ForesightEncryptionEngine()
        monkeypatch.setattr("foresight.encryption.get_encryption_engine", lambda: engine)
        memory_id = _store(
            f"the payroll vendor moves to beta-pay ({datetime.now(UTC).isoformat()})",
            is_sensitive=True,
        )
        stored = reflect_mod._fetch_all(
            "SELECT content FROM memories WHERE id = ? AND tenant_id = ? AND user_id = ?",
            (memory_id, TENANT, USER_ID),
        )
        assert stored[0]["content"].startswith("enc:v1:")

        reflect_mod.refresh_pinned_mental_models(user_id=USER_ID, tenant_id=TENANT)

    row = _model(model["id"])
    citations = json.loads(row["citations_json"])
    assert any(c["memory_id"] == memory_id for c in citations)
    assert "beta-pay" in row["answer"]
    assert "enc:v1:" not in row["citations_json"]
    assert "enc:v1:" not in row["answer"]
