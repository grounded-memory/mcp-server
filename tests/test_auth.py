import json

import pytest
from rdflib import Graph

from grounded_mcp_server.auth import AuthenticationError, AuthorizationError, AuthRegistry, BotIdentity
from grounded_mcp_server.backends import RdflibBackend
from grounded_mcp_server.models import ENG, OA
from grounded_mcp_server.server import GroundedMemoryService


@pytest.fixture(scope="module")
def service():
    names = ("book-bot", "question-writing-bot", "review-bot", "dev-agent")
    env = {"GROUNDED_MCP_TOKEN_" + name.upper().replace("-", "_"): "test:" + name for name in names}
    return GroundedMemoryService(RdflibBackend(), AuthRegistry(env))


@pytest.mark.parametrize("token", [None, "", "invalid"])
def test_missing_or_invalid_token(service, token):
    with pytest.raises(AuthenticationError, match="token"):
        service.get_store_summary(token)


@pytest.mark.parametrize("bot,tenant", [
    ("book-bot", "tenant-question-review-syn"),
    ("question-writing-bot", "tenant-book-pipeline-syn"),
])
def test_cross_tenant_queries_are_rejected(service, bot, tenant):
    for tool in (service.search_memories, service.get_procedural_memories, service.list_rejected_claims):
        with pytest.raises(AuthorizationError, match="tenant"):
            tool(tenant=tenant, token="test:" + bot)


@pytest.mark.parametrize("bot", ["book-bot", "question-writing-bot", "review-bot"])
def test_untrusted_memories_hidden_and_detail_rejected(service, bot):
    token = "test:" + bot
    assert not any(row["trustLevel"] == "untrustedData"
                   for row in service.search_memories(token=token, limit=100)["memories"])
    with pytest.raises(AuthorizationError, match="scope"):
        service.get_memory("proc-book-pipeline-01", token)


def test_dev_can_access_untrusted_and_book_cannot_access_question(service):
    assert service.get_memory("proc-book-pipeline-01", "test:dev-agent")["trustLevel"] == "untrustedData"
    with pytest.raises(AuthorizationError):
        service.get_memory("err-question-review-01", "test:book-bot")


def test_environment_json_unicode_full_uri_tool_scope_default(monkeypatch):
    key, tenant = "fixture-κ", "https://example.test/tenants/team"
    monkeypatch.setenv("GROUNDED_MCP_BOT_TOKENS_JSON", json.dumps({key: {
        "bot_id": "restricted", "display_name": "Restricted bot", "allowed_tenants": [tenant],
        "allowed_trust_levels": ["operatorData"], "allowed_tools": ["get_store_summary"],
    }}))
    monkeypatch.setenv("GROUNDED_MCP_DEFAULT_TOKEN", key)
    registry = AuthRegistry.from_env()
    identity = registry.authenticate(None)
    assert identity == BotIdentity("restricted", "Restricted bot", frozenset({tenant}),
                                   frozenset({"operatorData"}), frozenset({"get_store_summary"}))
    assert registry.authenticate(key) == identity
    registry.authorize_tenant(identity, tenant)
    assert registry.can_access_record(identity, {"tenant": tenant, "tenantId": "team", "trustLevel": "operatorData"})
    assert not registry.can_access_record(identity, {"tenant": "https://other.test/team", "tenantId": "team",
                                                    "trustLevel": "operatorData"})
    with pytest.raises(AuthenticationError):
        registry.authenticate("")  # An explicitly empty value is not omission.
    with pytest.raises(AuthenticationError):
        AuthRegistry.from_env(allow_default_token=False).authenticate(None)
    with pytest.raises(AuthorizationError, match="Tool"):
        GroundedMemoryService(RdflibBackend(Graph()), registry).search_memories()


def test_scope_checks_the_tenant_on_the_source_not_only_the_record():
    graph = Graph().parse(data=f"""
        @prefix eng: <{ENG}> . @prefix oa: <{OA}> .
        <urn:memory> a eng:Engram ; eng:tenant <https://test/tenant-book-pipeline-syn> ;
            eng:hasEvidenceSegment <urn:segment> .
        <urn:segment> oa:hasSource <urn:source> ; oa:hasSelector <urn:quote> .
        <urn:quote> oa:exact "private provenance" .
        <urn:source> a eng:RawEvent ; eng:summary "private provenance" ;
            eng:tenant <https://test/tenant-question-review-syn> .
    """, format="turtle")
    store = GroundedMemoryService(RdflibBackend(graph), AuthRegistry({"GROUNDED_MCP_TOKEN_BOOK_BOT": "fixture"}))
    assert store.search_memories(token="fixture")["count"] == 0
    with pytest.raises(AuthorizationError):
        store.get_memory("urn:memory", "fixture")


@pytest.mark.parametrize("value", ["{", "[]", '{"fixture": {}}', '{"fixture": {"bot_id": "x", "allowed_trust_levels": ["*"]}}'])
def test_invalid_config_fails_closed(value):
    with pytest.raises(ValueError):
        AuthRegistry({"GROUNDED_MCP_BOT_TOKENS_JSON": value})
