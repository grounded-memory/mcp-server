import asyncio
from hashlib import sha256
import json
import sys

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from rdflib import Graph
from starlette.testclient import TestClient

from grounded_mcp_server.auth import AuthenticationError, AuthorizationError, AuthRegistry
from grounded_mcp_server.backends import RdflibBackend
from grounded_mcp_server.mcp_tools import RecallMemoryToolService, SQLiteRecallBackend, register_recall_tools
from grounded_mcp_server.models import data_dir
from grounded_mcp_server.server import create_mcp_server

A, B = "tenant-a", "tenant-b"
ORIGINAL = "Refunds take 30 days. Support is open on weekdays."
REVISED = "Refunds take 30 days. Support is open every day."
TOOLS = {"recall_source", "recall_status", "reverify", "evidence_for"}
CALLS = {
    "recall_source": {"source_id": "policy", "revision_hash": "r2"},
    "recall_status": {},
    "reverify": {"engram_id": "direct"},
    "evidence_for": {"engram_id": "direct"},
}


def policy(bot, tenants, trust=("operatorData", "reviewedData"), **extra):
    return {"bot_id": bot, "allowed_tenants": list(tenants), "allowed_trust_levels": list(trust), **extra}


@pytest.fixture
def registry():
    return AuthRegistry({"GROUNDED_MCP_BOT_TOKENS_JSON": json.dumps({
        "test:a": policy("bot-a", [A]),
        "test:b": policy("bot-b", [B]),
        "test:both": policy("bot-both", [A, B]),
        "test:all": policy("bot-all", ["*"], ["operatorData", "reviewedData", "untrustedData"]),
        "test:no-tools": policy("bot-none", [A], allowed_tools=["search_memories"]),
    })})


def seed(backend):
    """Source -> direct -> derived (one hop) -> leaf (two hops); leaf also cites a line that changes."""
    backend.put_source(A, "policy", ORIGINAL)
    backend.add_engram(A, "direct", "Refund window", evidence=[("policy", "Refunds take 30 days.")])
    backend.add_engram(A, "derived", "Refund summary", derived_from=["direct"])
    backend.add_engram(A, "leaf", "Support summary", derived_from=["derived"],
                       evidence=[("policy", "open on weekdays")])
    backend.put_source(A, "other", "Unrelated fact.")
    backend.add_engram(A, "unrelated", "Unrelated", evidence=[("other", "Unrelated fact.")])
    return backend


@pytest.fixture
def backend():
    backend = seed(SQLiteRecallBackend())
    yield backend
    backend.close()


@pytest.fixture
def service(backend, registry):
    return RecallMemoryToolService(backend, registry)


def snapshot(backend):
    return list(backend._db.iterdump())


@pytest.mark.parametrize("tool", CALLS)
@pytest.mark.parametrize("token", [None, "", "invalid"])
def test_missing_or_invalid_token(service, tool, token):
    with pytest.raises(AuthenticationError, match="token"):
        getattr(service, tool)(**CALLS[tool], token=token)


@pytest.mark.parametrize("tool", CALLS)
def test_tool_scope(service, backend, tool):
    before = snapshot(backend)
    with pytest.raises(AuthorizationError, match="Tool"):
        getattr(service, tool)(**CALLS[tool], tenant=A, token="test:no-tools")
    assert snapshot(backend) == before


@pytest.mark.parametrize("tool", CALLS)
def test_cross_tenant_calls_are_rejected(service, backend, tool):
    before = snapshot(backend)
    with pytest.raises(AuthorizationError, match="tenant"):
        getattr(service, tool)(**CALLS[tool], tenant=A, token="test:b")
    if "engram_id" in CALLS[tool]:  # The engram's own tenant is checked when tenant is omitted.
        with pytest.raises(AuthorizationError, match="tenant"):
            getattr(service, tool)(**CALLS[tool], token="test:b")
        assert getattr(service, tool)(**CALLS[tool], tenant=B, token="test:b")["error"] == "not_found"
    assert snapshot(backend) == before


def test_recall_requires_one_concrete_tenant(service):
    for token in ("test:both", "test:all"):
        with pytest.raises(AuthorizationError, match="explicit tenant"):
            service.recall_source("policy", "r2", token=token)
    for tenant in ("*", "", " "):
        with pytest.raises(AuthorizationError, match="concrete tenant"):
            service.recall_source("policy", "r2", tenant=tenant, token="test:all")
    assert service.recall_source("policy", "r2", token="test:a")["tenant"] == A
    assert service.recall_source("missing", "r2", token="test:a") == {"error": "not_found", "source_id": "missing"}


def test_same_ids_in_two_tenants_stay_isolated(service, backend):
    backend.put_source(B, "policy", ORIGINAL)
    backend.add_engram(B, "direct", "Tenant B", evidence=[("policy", "30 days")])
    service.recall_source("policy", "r2", token="test:a")
    assert service.evidence_for("direct", token="test:b")["status"] == "active"
    assert service.recall_status(token="test:b")["events"] == []
    with pytest.raises(ValueError, match="specify tenant"):
        service.evidence_for("direct", token="test:both")
    assert service.evidence_for("direct", tenant=A, token="test:both")["status"] == "recalled"
    assert service.recall_status(token="test:both")["tenants"] == [A, B]


def test_record_trust_is_enforced_before_any_change(service, backend):
    backend.add_engram(A, "private", "Private", derived_from=["direct"], trust_level="untrustedData")
    backend.add_engram(A, "tainted", "Tainted", derived_from=["private"])
    before = snapshot(backend)
    for call in (lambda: service.recall_source("policy", "r2", token="test:a"),
                 lambda: service.reverify("tainted", token="test:a"),
                 lambda: service.evidence_for("tainted", token="test:a")):
        with pytest.raises(AuthorizationError, match="trust"):
            call()
    assert snapshot(backend) == before
    service.recall_source("policy", "r2", tenant=A, token="test:all")
    status = service.recall_status(token="test:a")
    assert status["events"][0]["affectedEngramIds"] == ["direct", "leaf", "derived"]
    assert {e["id"] for e in status["recalledEngrams"]} == {"direct", "derived", "leaf"}
    assert status["pendingReverificationCount"] == 3


def run_lifecycle(call, backend):
    before = call("evidence_for", engram_id="leaf")
    assert before["status"] == "active"
    assert before["evidence"][0]["evidenceCheck"] == {
        "passed": True, "matchStatus": "verbatim", "sourceChanged": False,
        "checkedAgainstHash": sha256(ORIGINAL.encode()).hexdigest()}
    assert [(a["id"], a["depth"]) for a in before["ancestors"]] == [("derived", 1), ("direct", 2)]
    assert "ancestors" not in call("evidence_for", engram_id="leaf", include_ancestors=False)

    report = call("recall_source", source_id="policy", revision_hash="r2", new_text=REVISED, reason="revised")
    assert report["idempotentReplay"] is False and report["rejectedClaimCount"] == 0
    assert set(report["affectedEngramIds"]) == {"direct", "derived", "leaf"}
    assert report["queuedReverificationIds"] == report["affectedEngramIds"]
    assert (report["bot"], report["tenant"]) == ("bot-a", A)

    status = call("recall_status", recall_id=report["recallId"])
    assert status["count"] == 1 and status["events"][0]["recallId"] == report["recallId"]
    assert {e["id"] for e in status["recalledEngrams"]} == {"direct", "derived", "leaf"}
    assert status["pendingReverificationCount"] == 3
    assert call("recall_status", source_id="other")["pendingReverificationCount"] == 0

    direct = call("reverify", engram_id="direct")
    assert direct["status"] == "active" and direct["revision"] == 2 and len(direct["conceptMigrationIds"]) == 1
    assert call("reverify", engram_id="derived")["status"] == "active"
    leaf = call("reverify", engram_id="leaf")
    assert leaf["status"] == "rejected" and leaf["rejectionReason"] == "evidenceNotFound"

    after = call("evidence_for", engram_id="leaf")
    assert after["status"] == "rejected"
    assert after["evidence"][0]["evidenceCheck"]["passed"] is False
    assert after["evidence"][0]["evidenceCheck"]["checkedAgainstHash"] == sha256(REVISED.encode()).hexdigest()
    assert call("evidence_for", engram_id="direct")["evidence"][0]["evidenceCheck"]["passed"] is True
    assert call("recall_status")["pendingReverificationCount"] == 0
    assert call("evidence_for", engram_id="unrelated")["revision"] == 1

    claims, migrations = backend.list_rejected_claims(A), backend.list_concept_migrations(A)
    assert [(c["engram_id"], c["quote"]) for c in claims] == [("leaf", "open on weekdays")]
    assert [(m["engram_id"], m["from_revision"], m["to_revision"]) for m in migrations] == [("direct", 1, 2)]


def test_lifecycle_via_service(service, backend):
    run_lifecycle(lambda tool, **kwargs: getattr(service, tool)(**kwargs, token="test:a"), backend)


def decoded(result):
    return result[1] if isinstance(result, tuple) else json.loads(result[0].text)


def test_lifecycle_via_fastmcp(service, backend):
    mcp = FastMCP("recall-test")
    register_recall_tools(mcp, service)
    run_lifecycle(lambda tool, **kwargs: decoded(asyncio.run(mcp.call_tool(tool, {**kwargs, "token": "test:a"}))),
                  backend)
    with pytest.raises(ToolError, match="scope"):
        asyncio.run(mcp.call_tool("evidence_for", {"engram_id": "direct", "token": "test:b"}))


def test_server_registration_is_optional(backend, registry):
    async def tools(**kwargs):
        return {t.name: t.annotations for t in
                await create_mcp_server(RdflibBackend(Graph()), registry, **kwargs).list_tools()}

    plain, recall = asyncio.run(tools()), asyncio.run(tools(recall_backend=backend))
    assert not TOOLS & plain.keys()
    assert recall.keys() == plain.keys() | TOOLS
    assert {name for name in TOOLS if recall[name].readOnlyHint} == {"recall_status", "evidence_for"}


def test_default_token_is_never_used_over_http(backend):
    registry = AuthRegistry({"GROUNDED_MCP_BOT_TOKENS_JSON": json.dumps({"test:a": policy("bot-a", [A])}),
                             "GROUNDED_MCP_DEFAULT_TOKEN": "test:a"})
    mcp = create_mcp_server(RdflibBackend(Graph()), registry, recall_backend=backend)
    assert decoded(asyncio.run(mcp.call_tool("recall_status", {})))["bot"] == "bot-a"
    headers = {"Accept": "application/json, text/event-stream"}
    with TestClient(mcp.streamable_http_app(), base_url="http://localhost:8000") as http:
        initial = http.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "0"}}})
        headers["Mcp-Session-Id"] = initial.headers["Mcp-Session-Id"]
        http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        for args, is_error in (({}, True), ({"token": "test:a"}, False)):
            response = http.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "recall_source", "arguments": {**CALLS["recall_source"], **args}}})
            message = next(json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: "))
            assert message["result"]["isError"] is is_error


def test_recall_is_idempotent_per_revision(service, backend):
    first = service.recall_source("policy", "r2", new_text=REVISED, token="test:a")
    service.reverify("direct", token="test:a")
    before = snapshot(backend)
    replay = service.recall_source("policy", "r2", new_text=REVISED, token="test:a")
    assert replay == {**first, "idempotentReplay": True, "contentMatchesOriginal": True}
    changed = service.recall_source("policy", "r2", token="test:a")
    assert changed["idempotentReplay"] is True and changed["contentMatchesOriginal"] is False
    assert snapshot(backend) == before
    second = service.recall_source("policy", "r3", new_text=ORIGINAL, token="test:a")
    assert second["recallId"] != first["recallId"]
    assert service.recall_status(token="test:a")["pendingReverificationCount"] == 3


def test_retraction_records_each_rejected_claim_once(service, backend):
    report = service.recall_source("policy", "gone", reason="withdrawn", token="test:a")
    assert report["rejectedClaimCount"] == 3 and report["retracted"] is True
    check = service.evidence_for("direct", token="test:a")
    assert check["status"] == "recalled"
    assert check["evidence"][0]["evidenceCheck"]["matchStatus"] == "sourceUnavailable"
    assert check["evidence"][0]["evidenceCheck"]["checkedAgainstHash"] is None
    for node in ("direct", "derived", "leaf"):
        assert service.reverify(node, token="test:a")["status"] == "rejected"
    claims = backend.list_rejected_claims(A)
    assert {(c["engram_id"], c["rejection_reason"]) for c in claims} == {
        ("direct", "sourceMissing"), ("derived", "unresolvedReference"), ("leaf", "sourceMissing")}
    assert len(claims) == 3 and {c["detail"] for c in claims} == {"withdrawn"}


def test_live_check_detects_drift_before_recall(service, backend):
    backend.put_source(A, "policy", "Refunds take 14 days.")
    result = service.evidence_for("direct", token="test:a")
    assert result["status"] == "active"
    check = result["evidence"][0]["evidenceCheck"]
    assert (check["passed"], check["matchStatus"], check["sourceChanged"]) == (False, "notFound", True)
    assert check["checkedAgainstHash"] == sha256(b"Refunds take 14 days.").hexdigest()
    # Rejecting an active parent recalls what depends on it.
    rejected = service.reverify("direct", token="test:a")
    assert rejected["recalledDescendantIds"] == ["derived", "leaf"]
    assert service.evidence_for("leaf", token="test:a")["status"] == "recalled"


def test_child_checked_before_its_parent_can_be_restored_later(service):
    service.recall_source("policy", "r2", new_text=REVISED, token="test:a")
    child = service.reverify("derived", token="test:a")
    assert (child["status"], child["rejectionReason"]) == ("rejected", "unresolvedReference")
    assert child["inactiveParentIds"] == ["direct"]
    service.reverify("direct", token="test:a")
    assert service.reverify("derived", token="test:a")["status"] == "active"


def test_supplied_text_becomes_the_current_source(service, backend):
    service.recall_source("policy", "gone", token="test:a")
    result = service.reverify("direct", new_source_text="REFUNDS  take 30 days.", token="test:a")
    assert result["status"] == "active" and result["sourceUpdated"] is True
    check = service.evidence_for("direct", token="test:a")["evidence"][0]["evidenceCheck"]
    assert (check["passed"], check["matchStatus"]) == (True, "normalizedMatch")
    with pytest.raises(ValueError, match="exactly one source"):
        service.reverify("derived", new_source_text="text", token="test:a")


def test_derivation_cycle_terminates(service, backend):
    backend.add_derivation(A, "direct", "leaf")
    assert {a["id"] for a in service.evidence_for("direct", token="test:a")["ancestors"]} == {"derived", "leaf"}
    report = service.recall_source("policy", "r2", token="test:a")
    assert sorted(report["affectedEngramIds"]) == ["derived", "direct", "leaf"]


def test_file_store_uses_wal_and_persists(tmp_path):
    path = tmp_path / "recall.db"
    first = seed(SQLiteRecallBackend(path))
    assert first._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    first.recall_source(A, "policy", "r2", new_text=None, reason="x", authorize=lambda record: None)
    first.close()
    second = SQLiteRecallBackend(path)
    assert second.recall_source(A, "policy", "r2", new_text=None, reason="x",
                                authorize=lambda record: None)["idempotentReplay"] is True
    second.close()


@pytest.mark.parametrize("installed", [True, False])
def test_memory_store_bridge(monkeypatch, registry, installed):
    if installed:
        pytest.importorskip("grounded_memory_store.queries")
    else:
        monkeypatch.setitem(sys.modules, "grounded_memory_store", None)
        monkeypatch.delitem(sys.modules, "grounded_memory_store.queries", raising=False)
    path = data_dir("_examples_rdf", "examples/rdf") / "sample-contracts.ttl"
    expected = RdflibBackend([path]).list_engrams()
    backend = SQLiteRecallBackend.from_memory_store([path])
    service = RecallMemoryToolService(backend, registry)
    assert expected
    for record in expected:
        result = service.evidence_for(record["id"], token="test:all")
        assert (result["status"], result["trustLevel"]) == (record["status"], record["trustLevel"])
        assert [e["evidenceCheck"]["passed"] for e in result["evidence"]] == [
            e["evidenceCheck"]["passed"] for e in record["evidence"]]
    source, text = expected[0]["sourceEvents"][0], expected[0]["evidence"][0]["sourceText"]
    report = service.recall_source(source, "r2", new_text=text + " ", tenant="mvp-samples", token="test:all")
    assert expected[0]["id"] in report["affectedEngramIds"]
    # Re-verification restores the imported status and does not promote a candidate.
    assert service.reverify(expected[0]["id"], token="test:all")["status"] == expected[0]["status"]
    backend.close()
