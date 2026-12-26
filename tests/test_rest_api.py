"""REST API tests for the PIX-4704 HTTP surface.

Every endpoint wraps the same tool handler the MCP surface exposes, so these
tests assert the HTTP mapping (auth, identity headers, status codes) around
return values produced by the real tool functions against the Postgres test
backend. Return-value shapes mirror the legacy tool contract: JSON tool
responses map to their explicit ok/error status, legacy plain-text returns
become ``{"ok": true, "result": ...}``, and a "not found" error message maps to 404.
"""

from __future__ import annotations

import json
import os
import re
from http import HTTPStatus
from typing import Any

import pytest
from starlette.testclient import TestClient

from foresight import server as server_module
from foresight.auth import Role, get_auth_manager
from foresight.rest_api import _tool_json
from foresight.server import mcp

TENANT = "_test_"
USER = "alice"


def _headers(api_key: str, user: str = USER, tenant: str = TENANT) -> dict[str, str]:
    return {"X-API-Key": api_key, "X-User-Id": user, "X-Tenant-Id": tenant}


def _bearer(token: str, user: str = USER, tenant: str = TENANT) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-User-Id": user, "X-Tenant-Id": tenant}


def _own_headers(api_key: str, tenant: str = TENANT) -> dict[str, str]:
    """Headers naming the api key's own user, for routes that refuse acting as another user."""
    owner = get_auth_manager().authenticate_api_key(api_key)
    assert owner is not None
    return _headers(api_key, user=owner.user_id, tenant=tenant)


def _memory_id_from_store(result: str) -> str:
    match = re.search(r"Stored memory (\S+)\.", result)
    assert match, result
    return match.group(1)


@pytest.fixture(scope="module")
def client():
    with TestClient(mcp.http_app()) as test_client:
        yield test_client


@pytest.fixture(scope="module", autouse=True)
def _enforce_auth_default():
    """Pin the documented default (auth required) so shell/CI ambient overrides
    (e.g. ``FORESIGHT_ALLOW_UNAUTHENTICATED``) cannot silently disable the
    security-contract tests that follow. Individual tests opt back into
    unauthenticated mode explicitly via ``monkeypatch``."""
    overrides = ("FORESIGHT_REQUIRE_API_KEY", "FORESIGHT_ALLOW_UNAUTHENTICATED")
    saved = {key: os.environ.get(key) for key in overrides}
    for key in overrides:
        os.environ.pop(key, None)
    yield
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture
def api_key() -> str:
    user = get_auth_manager().create_user("rest_user", "rest-user@test.local", "password-123")
    return user.api_key


def _store_memory(client: TestClient, api_key: str, content: str, **extra: Any) -> str:
    resp = client.post("/memories", json={"content": content, **extra}, headers=_headers(api_key))
    assert resp.status_code == HTTPStatus.CREATED, resp.text
    return _memory_id_from_store(resp.json()["result"])


def _set_vector_id(memory_id: str) -> None:
    """Archive requires vector_id; the embedding pipeline is out of scope for Phase A."""

    with server_module.get_backend().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE memories SET vector_id = %s WHERE id = %s", (f"vec_{memory_id}", memory_id))
        conn.commit()


class TestOpenApi:
    def test_spec_served_unauthenticated(self, client: TestClient) -> None:
        resp = client.get("/openapi.json")
        assert resp.status_code == HTTPStatus.OK
        spec = resp.json()
        assert spec["openapi"] == "3.1.0"
        assert spec["info"]["title"] == "Foresight REST API"

    def test_spec_documents_all_endpoints(self, client: TestClient) -> None:
        spec = client.get("/openapi.json").json()
        for path in (
            "/memories",
            "/memories/batch",
            "/memories/temporal",
            "/memories/{memory_id}",
            "/search",
            "/reflect",
            "/mental-models",
            "/observations/curate",
            "/inject",
            "/documents",
            "/documents/{document_id}",
            "/profile",
            "/admin/raw-events/reprocess",
        ):
            assert path in spec["paths"], path
        schemas = spec["components"]["schemas"]
        for model in (
            "StoreMemoryBody",
            "UpdateMemoryBody",
            "SearchBody",
            "ReflectBody",
            "MentalModelBody",
            "CurateObservationsBody",
            "InjectBody",
            "TemporalQueryBody",
            "ReprocessBody",
            "CreateDocumentBody",
            "BatchStoreBody",
        ):
            assert model in schemas, model


class TestAuth:
    def test_missing_credentials_rejected(self, client: TestClient) -> None:
        resp = client.post("/memories", json={"content": "no creds"}, headers={"X-Tenant-Id": TENANT})
        assert resp.status_code == HTTPStatus.UNAUTHORIZED
        assert resp.json()["ok"] is False
        assert "Authentication required" in resp.json()["error"]["message"]

    def test_invalid_credentials_rejected(self, client: TestClient, api_key: str) -> None:
        del api_key
        resp = client.post("/memories", json={"content": "bogus"}, headers=_headers("not-a-real-key"))
        assert resp.status_code == HTTPStatus.UNAUTHORIZED
        assert "Invalid or expired credentials" in resp.json()["error"]["message"]

    def test_api_key_via_x_api_key_header(self, client: TestClient, api_key: str) -> None:
        resp = client.post("/memories", json={"content": "key header auth"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.CREATED
        assert resp.json()["ok"] is True

    def test_api_key_via_bearer_header(self, client: TestClient, api_key: str) -> None:
        resp = client.post("/memories", json={"content": "bearer auth"}, headers=_bearer(api_key))
        assert resp.status_code == HTTPStatus.CREATED

    def test_session_token_via_bearer_header(self, client: TestClient) -> None:
        manager = get_auth_manager()
        user = manager.create_user("rest_session_user", "rest-session@test.local", "password-123")
        session_id = manager.create_session(user)
        resp = client.post("/memories", json={"content": "session auth"}, headers=_bearer(session_id))
        assert resp.status_code == HTTPStatus.CREATED

    def test_unauthenticated_mode_allows_anonymous(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FORESIGHT_ALLOW_UNAUTHENTICATED", "1")
        resp = client.post("/memories", json={"content": "open mode"}, headers={"X-Tenant-Id": TENANT})
        assert resp.status_code == HTTPStatus.CREATED


class TestIdentityAndScoping:
    def test_invalid_user_header_400(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/memories", headers=_headers(api_key, user="has space"))
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "Invalid X-User-Id" in resp.json()["error"]["message"]

    def test_invalid_tenant_header_400(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/memories", headers=_headers(api_key, tenant="bad tenant!"))
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "Invalid X-Tenant-Id" in resp.json()["error"]["message"]

    def test_tenant_access_denied_403(self, client: TestClient) -> None:
        user = get_auth_manager().create_user(
            "rest_scoped_user",
            "rest-scoped@test.local",
            "password-123",
            role=Role.USER,
            tenant_access=["_other_tenant_"],
        )
        resp = client.post("/memories", json={"content": "denied"}, headers=_headers(user.api_key))
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert "Tenant access denied" in resp.json()["error"]["message"]

    def test_user_scoping_isolates_memories(self, client: TestClient, api_key: str) -> None:
        _store_memory(client, api_key, "alice secret note")

        mine = client.get("/memories?q=alice", headers=_headers(api_key))
        assert mine.status_code == HTTPStatus.OK
        assert mine.json()["ok"] is True
        assert "alice secret note" in mine.json()["result"]

        theirs = client.get("/memories?q=alice", headers=_headers(api_key, user="bob"))
        assert theirs.status_code == HTTPStatus.OK
        assert theirs.json()["result"] == "No memories found."


class TestReviewDataPrivilege:
    def test_user_key_cannot_list_pending_skills(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/skills", params={"status": "pending"}, headers=_own_headers(api_key))
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert resp.json()["error"]["message"] == "Admin role required to access review data"

    def test_admin_key_can_list_pending_skills(self, client: TestClient) -> None:
        admin = get_auth_manager().create_user(
            "review_admin", "review-admin@test.local", "password-123", role=Role.ADMIN
        )
        resp = client.get("/skills", params={"status": "pending"}, headers=_headers(admin.api_key))
        assert resp.status_code == HTTPStatus.OK

    def test_approved_listing_serves_user_keys(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/skills", headers=_own_headers(api_key))
        assert resp.status_code == HTTPStatus.OK

    def test_user_key_cannot_crystallize_into_the_review_queue(self, client: TestClient, api_key: str) -> None:
        resp = client.post("/skills/crystallize", json={}, headers=_own_headers(api_key))
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert resp.json()["error"]["message"] == "Admin role required to access review data"


class TestSkillIdentity:
    def test_user_key_cannot_list_another_users_skills(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/skills", headers=_headers(api_key, user="bob"))
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert resp.json()["error"]["message"] == "Admin role required to read another user's skills"

    def test_user_key_cannot_read_another_users_skill(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/skills/deploy-checklist", headers=_headers(api_key, user="bob"))
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert resp.json()["error"]["message"] == "Admin role required to read another user's skills"

    def test_user_key_without_a_user_header_cannot_read_the_default_lane(
        self, client: TestClient, api_key: str
    ) -> None:
        """An omitted X-User-Id resolves to the default owner, so it needs the same check."""
        resp = client.get("/skills", headers={"X-API-Key": api_key, "X-Tenant-Id": TENANT})
        assert resp.status_code == HTTPStatus.FORBIDDEN
        assert resp.json()["error"]["message"] == "Admin role required to read another user's skills"

    def test_admin_key_can_read_another_users_skills(self, client: TestClient) -> None:
        admin = get_auth_manager().create_user("skill_admin", "skill-admin@test.local", "password-123", role=Role.ADMIN)
        resp = client.get("/skills", headers=_headers(admin.api_key, user="bob"))
        assert resp.status_code == HTTPStatus.OK


class TestMemoryLifecycle:
    def test_store_returns_201_with_memory_id(self, client: TestClient, api_key: str) -> None:
        resp = client.post(
            "/memories",
            json={"content": "rest store check", "category": "fact", "importance": 0.7},
            headers=_headers(api_key),
        )
        assert resp.status_code == HTTPStatus.CREATED
        body = resp.json()
        assert body["ok"] is True
        assert body["result"].startswith("Stored memory ")

    def test_id_lookup_after_store(self, client: TestClient, api_key: str) -> None:
        content = "parity lookup target"
        mid = _store_memory(client, api_key, content)
        resp = client.post("/search", json={"query_type": "id", "memory_id": mid}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        result = resp.json()["result"]
        assert f"[{mid}]" in result
        assert f"Content: {content}" in result

    def test_store_new_fields_roundtrip(self, client: TestClient, api_key: str) -> None:
        """PIX-4721/4723/4724: StoreMemoryBody accepts expires_at, memory_type, auto_tag."""
        resp = client.post(
            "/memories",
            json={
                "content": "rest new fields target",
                "memory_type": "procedural",
                "expires_at": "2027-01-01T00:00:00+00:00",
                "auto_tag": True,
            },
            headers=_headers(api_key),
        )
        assert resp.status_code == HTTPStatus.CREATED, resp.text
        assert resp.json()["result"].startswith("Stored memory ")

    def test_search_filters_via_body(self, client: TestClient, api_key: str) -> None:
        """PIX-4720: SearchBody forwards category/tags filters to the search layer."""
        _store_memory(client, api_key, "alpha category filter", category="preference")
        _store_memory(client, api_key, "beta category filter", category="fact")

        resp = client.post("/search", json={"query_type": "list", "category": "preference"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        result = resp.json()["result"]
        assert "alpha category filter" in result
        assert "beta category filter" not in result

    def test_patch_updates_content(self, client: TestClient, api_key: str) -> None:
        mid = _store_memory(client, api_key, "before patch")
        resp = client.patch(f"/memories/{mid}", json={"content": "after patch"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        assert resp.json()["result"] == f"Updated memory {mid}"

        lookup = client.post("/search", json={"query_type": "id", "memory_id": mid}, headers=_headers(api_key))
        assert "Content: after patch" in lookup.json()["result"]

    def test_patch_missing_memory_404(self, client: TestClient, api_key: str) -> None:
        resp = client.patch("/memories/no-such-id", json={"content": "x"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_delete_removes_memory(self, client: TestClient, api_key: str) -> None:
        mid = _store_memory(client, api_key, "doomed memory")
        resp = client.delete(f"/memories/{mid}", headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        assert resp.json()["result"] == f"Deleted memory {mid}"

        lookup = client.post("/search", json={"query_type": "id", "memory_id": mid}, headers=_headers(api_key))
        assert lookup.status_code == HTTPStatus.NOT_FOUND

    def test_delete_missing_memory_404(self, client: TestClient, api_key: str) -> None:
        resp = client.delete("/memories/no-such-id", headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_archive_with_vector_id(self, client: TestClient, api_key: str) -> None:
        mid = _store_memory(client, api_key, "archivable memory")
        _set_vector_id(mid)
        resp = client.delete(f"/memories/{mid}", params={"archive": "true"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        assert resp.json()["result"].startswith(f"Archived memory {mid} to ghost node")

    def test_id_lookup_missing_404(self, client: TestClient, api_key: str) -> None:
        resp = client.post("/search", json={"query_type": "id", "memory_id": "no-such-id"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.NOT_FOUND


class TestOtherEndpoints:
    def test_batch_store_multiple_items(self, client: TestClient, api_key: str) -> None:
        items = [{"content": "batch one"}, {"content": "batch two"}]
        resp = client.post(
            "/memories/batch",
            json={"items": items},
            headers=_headers(api_key),
        )
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["ok"] is True
        assert body["action"] == "batch_store"
        assert body["count"] == len(items)
        assert all(r["ok"] for r in body["results"])
        assert all(r["memory_id"] for r in body["results"])

    def test_batch_rejects_empty_items_422(self, client: TestClient, api_key: str) -> None:
        resp = client.post("/memories/batch", json={"items": []}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_reflect_returns_citations(self, client: TestClient, api_key: str) -> None:
        _store_memory(client, api_key, "The deploy window for payments is Tuesday nights")
        resp = client.post(
            "/reflect",
            json={"question": "When is the payments deploy window?"},
            headers=_headers(api_key),
        )
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["answer"]
        assert isinstance(body["citations"], list)
        assert body["cached"] is False
        assert body["tokens_used"] > 0

    def test_reflect_missing_question_422(self, client: TestClient, api_key: str) -> None:
        resp = client.post("/reflect", json={}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_reflect_requires_credentials(self, client: TestClient) -> None:
        resp = client.post("/reflect", json={"question": "anything"})
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_curate_observations_endpoint(self, client: TestClient, api_key: str) -> None:
        stored_ids = [
            _store_memory(client, api_key, "rest obs pattern one", category="restcat"),
            _store_memory(client, api_key, "rest obs pattern two", category="restcat"),
        ]
        resp = client.post("/observations/curate", json={"category": "restcat"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["ok"] is True
        assert body["action"] == "curate"
        assert body["observations_created"] >= 1
        assert body["observations"][0]["evidence_count"] >= len(stored_ids)

    def test_curate_observations_requires_credentials(self, client: TestClient) -> None:
        resp = client.post("/observations/curate", json={})
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_inject_returns_formatted(self, client: TestClient, api_key: str) -> None:
        resp = client.post(
            "/inject", json={"conversation_text": "we were talking about anxiety"}, headers=_headers(api_key)
        )
        assert resp.status_code == HTTPStatus.OK
        assert "formatted" in resp.json()

    def test_document_create_and_get(self, client: TestClient, api_key: str) -> None:
        resp = client.post(
            "/documents",
            json={"title": "Rest Doc", "content": "paragraph text\n\nsecond paragraph with more detail here"},
            headers=_headers(api_key),
        )
        assert resp.status_code == HTTPStatus.CREATED
        body = resp.json()
        doc_id = body["document"]["id"]
        assert doc_id
        assert isinstance(body["chunks"], list)
        assert body["chunks"]

        fetched = client.get(f"/documents/{doc_id}", headers=_headers(api_key))
        assert fetched.status_code == HTTPStatus.OK
        assert fetched.json()["id"] == doc_id
        assert fetched.json()["title"] == "Rest Doc"

    def test_get_missing_document_404(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/documents/no-such-doc", headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.NOT_FOUND

    def test_profile_layers(self, client: TestClient, api_key: str) -> None:
        resp = client.get("/profile", headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert "static" in body
        assert "dynamic" in body

    def test_store_missing_content_422(self, client: TestClient, api_key: str) -> None:
        resp = client.post("/memories", json={"category": "fact"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "Invalid request body" in resp.json()["error"]["message"]

    def test_invalid_json_body_400(self, client: TestClient, api_key: str) -> None:
        resp = client.post(
            "/memories",
            content=b"not json",
            headers={**_headers(api_key), "content-type": "application/json"},
        )
        assert resp.status_code == HTTPStatus.BAD_REQUEST
        assert "valid JSON" in resp.json()["error"]["message"]


def _user_memory_count(user: str = USER, tenant: str = TENANT) -> int:

    with server_module.get_backend().connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM memories WHERE tenant_id = %s AND user_id = %s",
            (tenant, user),
        )
        return int(cur.fetchone()["count"])


def _restricted_key(username: str, email: str) -> str:
    """An API key whose user may only reach a different tenant (403 on TENANT)."""
    user = get_auth_manager().create_user(
        username,
        email,
        "password-123",
        role=Role.USER,
        tenant_access=["_other_tenant_"],
    )
    return user.api_key


class TestTemporalAndReprocess:
    """REST mirrors of ``query_memories_temporal`` and ``reprocess_raw_events``.

    The bitemporal and dedupe semantics of the underlying tools are covered by
    ``test_raw_layer.py`` / ``test_memlake_invariants.py``; what is asserted here
    is the HTTP mapping around them.
    """

    def test_temporal_window_returns_recent_memory(self, client: TestClient, api_key: str) -> None:
        memory_id = _store_memory(client, api_key, "temporal window mirror note", importance=0.9)
        resp = client.post("/memories/temporal", json={"window": "week"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        assert memory_id in {m["memory_id"] for m in resp.json()}

    def test_temporal_as_of_reconstructs_point_in_time(self, client: TestClient, api_key: str) -> None:
        memory_id = _store_memory(client, api_key, "as of mirror note", importance=0.9)

        before = client.post("/memories/temporal", json={"as_of": "2000-01-01T00:00:00Z"}, headers=_headers(api_key))
        assert before.status_code == HTTPStatus.OK
        assert memory_id not in {m["memory_id"] for m in before.json()}

        after = client.post("/memories/temporal", json={"as_of": "2100-01-01T00:00:00Z"}, headers=_headers(api_key))
        assert after.status_code == HTTPStatus.OK
        assert memory_id in {m["memory_id"] for m in after.json()}

    def test_temporal_invalid_as_of_422(self, client: TestClient, api_key: str) -> None:
        """An unparseable instant must not be ignored — that would answer from the present."""
        resp = client.post("/memories/temporal", json={"as_of": "last tuesday"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "Invalid as_of" in resp.json()["error"]["message"]

    def test_temporal_post_not_answered_by_memory_id_route(self, client: TestClient, api_key: str) -> None:
        """/memories/{memory_id} matches this path shape but only serves PATCH/DELETE."""
        resp = client.post("/memories/temporal", json={}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK, resp.text
        assert isinstance(resp.json(), list)

    def test_listing_content_mentioning_not_found_stays_200(self, client: TestClient, api_key: str) -> None:
        """A *successful* result whose content contains "not found" is not an error.

        Regression: the response converter used to scan the serialized payload for
        that wording, so any listing that happened to include such a memory came
        back as an HTTP 404 with the whole payload as the error message.
        """
        memory_id = _store_memory(client, api_key, "root cause: the error was not found in any log", importance=0.9)
        resp = client.post("/memories/temporal", json={"window": "week"}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK, resp.text
        assert memory_id in {m["memory_id"] for m in resp.json()}

    def test_tool_json_wording_only_applies_to_plain_text(self) -> None:

        ok = _tool_json(json.dumps({"ok": True, "memories": [{"content": "not found"}]}))
        assert ok.status_code == HTTPStatus.OK

        legacy = _tool_json("Memory abc not found.")
        assert legacy.status_code == HTTPStatus.NOT_FOUND

        structured = _tool_json(json.dumps({"ok": False, "error": {"message": "Memory abc not found."}}))
        assert structured.status_code == HTTPStatus.NOT_FOUND

    def test_temporal_requires_credentials(self, client: TestClient) -> None:
        resp = client.post("/memories/temporal", json={}, headers={"X-Tenant-Id": TENANT})
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_temporal_denied_for_other_tenant(self, client: TestClient) -> None:
        key = _restricted_key("rest_temporal_gated", "rest-temporal-gated@test.local")
        resp = client.post("/memories/temporal", json={}, headers=_headers(key))
        assert resp.status_code == HTTPStatus.FORBIDDEN

    def test_reprocess_requires_credentials(self, client: TestClient) -> None:
        resp = client.post("/admin/raw-events/reprocess", json={}, headers={"X-Tenant-Id": TENANT})
        assert resp.status_code == HTTPStatus.UNAUTHORIZED

    def test_reprocess_denied_for_other_tenant(self, client: TestClient) -> None:
        key = _restricted_key("rest_reprocess_gated", "rest-reprocess-gated@test.local")
        resp = client.post("/admin/raw-events/reprocess", json={}, headers=_headers(key))
        assert resp.status_code == HTTPStatus.FORBIDDEN

    def test_reprocess_invalid_window_422(self, client: TestClient, api_key: str) -> None:
        resp = client.post(
            "/admin/raw-events/reprocess",
            json={"window_start": "yesterday"},
            headers=_headers(api_key),
        )
        assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_reprocess_names_the_retention_gate(
        self, client: TestClient, api_key: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Zero replayed work is ambiguous without the flag: report it explicitly."""
        monkeypatch.delenv("FORESIGHT_RAW_RETENTION", raising=False)
        resp = client.post("/admin/raw-events/reprocess", json={}, headers=_headers(api_key))
        assert resp.status_code == HTTPStatus.OK
        body = resp.json()
        assert body["ok"] is True
        assert body["action"] == "reprocess_raw_events"
        assert body["raw_retention_enabled"] is False
        assert body["reprocess"]["raw_events_replayed"] == 0

    def test_reprocess_is_idempotent(self, client: TestClient, api_key: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FORESIGHT_RAW_RETENTION", "1")
        before = _user_memory_count()

        first = client.post("/admin/raw-events/reprocess", json={}, headers=_headers(api_key))
        second = client.post(
            "/admin/raw-events/reprocess",
            json={"window_start": "2000-01-01T00:00:00Z", "window_end": "2100-01-01T00:00:00Z"},
            headers=_headers(api_key),
        )
        assert first.status_code == HTTPStatus.OK
        assert second.status_code == HTTPStatus.OK
        assert first.json()["raw_retention_enabled"] is True
        assert first.json()["reprocess"] == second.json()["reprocess"]
        assert _user_memory_count() == before
