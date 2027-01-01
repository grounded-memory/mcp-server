import asyncio
import json
import subprocess
import sys

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from starlette.testclient import TestClient

from grounded_mcp_server.auth import AuthRegistry
from grounded_mcp_server.backends import RdflibBackend
from grounded_mcp_server.server import GroundedMemoryService, create_mcp_server


BOTS = {
    "book-bot": (46, 15, 117, {"mvp-samples", "tenant-book-pipeline-syn"}),
    "question-writing-bot": (38, 7, 77, {"mvp-samples", "tenant-question-review-syn"}),
    "review-bot": (53, 22, 163, {"mvp-samples", "tenant-book-pipeline-syn", "tenant-question-review-syn"}),
    "dev-agent": (55, 24, 202, {"mvp-samples", "tenant-book-pipeline-syn", "tenant-question-review-syn"}),
}
TOOLS = {"search_memories", "get_memory", "list_rejected_claims", "get_procedural_memories", "get_store_summary"}


@pytest.fixture(scope="module")
def store():
    env = {"GROUNDED_MCP_TOKEN_" + bot.upper().replace("-", "_"): "test:" + bot for bot in BOTS}
    backend = RdflibBackend()
    registry = AuthRegistry(env)
    return GroundedMemoryService(backend, registry), create_mcp_server(backend, registry)


def assert_provenance(memory, *, full):
    assert {"id", "content", "status", "strength", "tenantId", "trustLevel", "sourceEvents", "evidence"} <= memory.keys()
    assert memory["sourceEvents"] and memory["evidence"] and isinstance(memory["strength"], float)
    assert ("previousVersions" if full else "previousVersionCount") in memory
    assert "_provenanceTenants" not in memory
    for e in memory["evidence"]:
        assert {"segmentId", "page", "line", "paragraph", "sourceText", "verificationStatus"} <= e.keys()
        assert e["quote"] and e["sourceEvent"] in memory["sourceEvents"]
        assert e["quote"] in e["sourceText"]
        assert e["evidenceCheck"]["passed"] is True


def decoded(result):
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result[0].text)


@pytest.mark.parametrize("bot", BOTS)
def test_every_tool_direct_and_via_fastmcp_with_same_store(store, bot):
    service, mcp = store
    engrams, procedures, segments, tenants = BOTS[bot]
    token = "test:" + bot

    async def run():
        calls = [("search_memories", {"limit": 100}),
                 ("get_procedural_memories", {"limit": 100}),
                 ("get_memory", {"engram_id": "err-question-review-01" if bot == "question-writing-bot" else "err-book-pipeline-01"}),
                 ("list_rejected_claims", {}), ("get_store_summary", {})]
        results = {}
        for tool, kwargs in calls:
            params = {**kwargs, "token": token}
            direct = getattr(service, tool)(**params)
            actual = decoded(await mcp.call_tool(tool, params))
            assert actual == direct
            assert actual["bot"] == bot and actual["backend"] == "rdflib"
            results[tool] = actual
        return results

    results = asyncio.run(run())
    search, procedural = results["search_memories"], results["get_procedural_memories"]
    assert search["count"] == len(search["memories"]) == engrams
    assert search["evidenceSummary"] == {"totalSegments": segments, "passed": segments, "failed": 0}
    assert {m["tenantId"] for m in search["memories"]} == tenants
    assert sum(m["trustLevel"] == "untrustedData" for m in search["memories"]) == (2 if bot == "dev-agent" else 0)
    for memory in search["memories"]:
        assert_provenance(memory, full=False)
    assert procedural["count"] == len(procedural["memories"]) == procedures
    for memory in procedural["memories"]:
        assert_provenance(memory, full=True)
    detail = results["get_memory"]
    assert_provenance(detail, full=True)
    assert len(detail["previousVersions"]) == 2
    rejected = results["list_rejected_claims"]
    assert rejected["count"] == len(rejected["rejectedClaims"]) == 6
    for claim in rejected["rejectedClaims"]:
        assert claim["tenantId"] == "mvp-samples"
        assert claim["quote"] and claim["sourceEvent"] and claim["rejectionReason"] and claim["content"]
        assert claim["evidenceCheck"]["matchesRecorded"] is True
    assert results["get_store_summary"] == {"bot": bot, "backend": "rdflib", "engrams": engrams,
                                              "proceduralMemories": procedures, "evidenceSegments": segments,
                                              "evidencePassed": segments, "rejectedClaims": 6, "tenants": sorted(tenants)}


def test_filtering_and_detail_not_found(store):
    service, _ = store
    token = "test:dev-agent"
    search = service.search_memories(query="SUPPLIER", status="candidate", tenant="mvp-samples", limit=1, token=token)
    assert search["count"] == 1 and "supplier" in search["memories"][0]["content"].casefold()
    full_tenant = search["memories"][0]["tenant"]
    assert service.search_memories(tenant=full_tenant, limit=100, token=token)["count"] == 31
    for needle in ("book-pipeline", "blind_solve", "checks", "build", "procedure", "Observed"):
        result = service.get_procedural_memories(task_type=needle, token=token, include_errors=False)
        assert result["count"] > 0
        assert all(m["candidateKind"] != "error" for m in result["memories"])
    assert service.get_procedural_memories(task_type="error", include_errors=True, token=token)["count"] > 0
    assert service.get_procedural_memories(task_type="nonexistent", token=token)["count"] == 0
    assert service.list_rejected_claims(reason="evidenceNotFound", token=token)["count"] == 3
    assert service.search_memories(limit=0, token=token)["count"] == 0
    assert service.get_memory("missing", token=token) == {"error": "not_found", "engram_id": "missing"}
    with pytest.raises(ValueError, match="limit"):
        service.search_memories(limit=-1, token=token)


def test_official_mcp_listing_and_authorization_errors_on_wire(store):
    _, mcp = store

    async def run():
        tools = await mcp.list_tools()
        assert {t.name for t in tools} == TOOLS
        assert all(t.annotations.readOnlyHint and not t.annotations.destructiveHint for t in tools)
        async with create_connected_server_and_client_session(mcp) as client:
            assert {t.name for t in (await client.list_tools()).tools} == TOOLS
            for name, args in [
                ("get_store_summary", {}),
                ("search_memories", {"token": "wrong"}),
                ("get_memory", {"engram_id": "err-question-review-01", "token": "test:book-bot"}),
                ("get_memory", {"engram_id": "proc-book-pipeline-01", "token": "test:book-bot"}),
                ("search_memories", {"token": "test:book-bot", "tenant": "tenant-question-review-syn"}),
            ]:
                with pytest.raises(ToolError, match="[Tt]oken|scope"):
                    await mcp.call_tool(name, args)
                result = await client.call_tool(name, args)
                assert result.isError and result.content
                assert "test:book-bot" not in result.content[0].text
            result = await client.call_tool("get_store_summary", {"token": "test:dev-agent"})
            assert not result.isError
            assert json.loads(result.content[0].text)["evidencePassed"] == 202

    asyncio.run(run())


def test_stdio_default_is_never_used_over_http(store):
    service, _ = store
    registry = AuthRegistry({"GROUNDED_MCP_TOKEN_DEV_AGENT": "example", "GROUNDED_MCP_DEFAULT_TOKEN": "example"})
    mcp = create_mcp_server(service.backend, registry)
    assert decoded(asyncio.run(mcp.call_tool("get_store_summary", {})))["bot"] == "dev-agent"
    headers = {"Accept": "application/json, text/event-stream"}
    with TestClient(mcp.streamable_http_app(), base_url="http://localhost:8000") as http:
        initial = http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}}})
        assert initial.status_code == 200
        headers["Mcp-Session-Id"] = initial.headers["Mcp-Session-Id"]
        assert http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
        for args, is_error in (({}, True), ({"token": "example"}, False)):
            response = http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                 "params": {"name": "get_store_summary", "arguments": args}})
            assert response.status_code == 200
            message = next(json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: "))
            assert message["result"]["isError"] is is_error


def test_cli_check_only():
    proc = subprocess.run([sys.executable, "-m", "grounded_mcp_server", "--check-only"],
                          check=True, text=True, capture_output=True)
    report = json.loads(proc.stdout)
    assert (report["engrams"], report["evidencePassed"], report["evidenceSegments"], report["rejectedClaims"],
            report["proceduralMemories"], report["previousVersions"]) == (55, 202, 202, 6, 24, 6)
