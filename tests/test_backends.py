import io
import json
import subprocess

import pytest
from rdflib import Graph

from grounded_mcp_server.backends import RdflibBackend, TrustGraphBackend
from grounded_mcp_server.models import ENG, OA, PROV, data_dir, is_procedural


EXPECTED = {
    "book-pipeline.ttl": (16, 110, 0, 16, 3),
    "question-review.ttl": (8, 61, 0, 8, 3),
    "sample-contracts.ttl": (11, 11, 2, 0, 0),
    "sample-lecture.ttl": (10, 10, 2, 0, 0),
    "sample-noori.ttl": (10, 10, 2, 0, 0),
}
SELECT = "SELECT ?id ?label WHERE { ?id <urn:p> ?label }"


def metrics(backend):
    records = backend.list_engrams()
    return (len(records), sum(len(r["evidence"]) for r in records), len(backend.list_rejected_claims()),
            sum(map(is_procedural, records)), sum(len(r["previousVersions"]) for r in records))


@pytest.mark.parametrize("filename,expected", EXPECTED.items())
def test_exact_counts_by_input_file(filename, expected):
    root = data_dir("_examples_rdf", "examples/rdf")
    assert set(p.name for p in root.glob("*.ttl")) == set(EXPECTED)
    assert metrics(RdflibBackend([root / filename])) == expected


def test_bundled_totals_and_collision_safe_chronological_history():
    backend = RdflibBackend()
    assert backend.backend_name == "rdflib"
    assert metrics(backend) == (55, 202, 6, 24, 6)
    book = backend.get_engram("err-book-pipeline-01")
    question = backend.get_engram("err-question-review-01")
    assert backend.get_engram(book["id"]) == book
    assert backend.get_engram("#engram/err-book-pipeline-01") == book
    assert backend.get_engram("does-not-exist") is None
    assert {x["versionId"] for x in book["previousVersions"]} == {x["versionId"] for x in question["previousVersions"]}
    for record, expected in ((book, "answer_mismatch"), (question, "ambiguous_stem")):
        versions = record["previousVersions"]
        assert len(versions) == 2
        assert versions[0]["generatedAtTime"] < versions[1]["generatedAtTime"]
        assert all(expected in v["content"] and isinstance(v["strength"], float) for v in versions)


def test_merged_claims_locators_and_failed_rechecks():
    backend = RdflibBackend()
    claims = backend.list_rejected_claims()
    assert len(claims) == 6
    unsupported = [claim for claim in claims if claim["rejectionReason"] == "evidenceNotFound"]
    assert len(unsupported) == 3
    assert all(c["sourceEvent"] and c["sourceText"] and c["quote"] and c["citedSegment"] for c in claims)
    assert all(c["evidenceCheck"]["checkedStatus"] == "notFound" for c in unsupported)
    evidence = [e for r in backend.list_engrams() for e in r["evidence"]]
    assert any(e["paragraph"] == "paragraph 1" for e in evidence)
    assert any(isinstance(e["page"], int) for e in evidence)
    assert any(isinstance(e["line"], int) for e in evidence)


def test_custom_graph_supports_quoted_from_without_oa_source_and_summary_precedence():
    graph = Graph().parse(data=f"""
        @prefix eng: <{ENG}> . @prefix oa: <{OA}> . @prefix prov: <{PROV}> .
        <urn:m> a eng:Engram ; eng:content "Example" ; eng:hasEvidenceSegment <urn:s> .
        <urn:s> prov:wasQuotedFrom <urn:e> ; oa:hasSelector <urn:q> ; eng:paragraph "A-3" .
        <urn:q> oa:exact "quote" .
        <urn:e> a eng:RawEvent ; eng:summary "a quote" ; eng:content "use the summary" ; eng:activityType "build" ;
            eng:trustLevel eng:operatorData .
    """, format="turtle")
    backend = RdflibBackend(graph=graph)
    memory = backend.get_engram("m")
    assert memory["trustLevel"] == "operatorData"
    assert memory["activityTypes"] == ["build"]
    assert memory["evidence"][0]["paragraph"] == "A-3"
    assert memory["evidence"][0]["sourceText"] == "a quote"
    assert memory["evidence"][0]["sourceEvent"] == "urn:e"
    assert memory["evidence"][0]["evidenceCheck"]["passed"] is True
    assert backend.query_sparql(f"SELECT ?id ?label WHERE {{ ?id a <{ENG}Engram> OPTIONAL {{ ?id <urn:no> ?label }} }}") == [
        {"id": "urn:m", "label": None}]
    assert backend.query_sparql("SELECT ?unbound WHERE {}") == [{"unbound": None}]


@pytest.mark.parametrize("payload,expected", [
    ({"query-type": "select", "variables": ["id", "label"], "bindings": [
        {"values": [{"t": "i", "i": "urn:result"}, {"t": "l", "v": "é\nsecond line", "ln": "fr"}]},
        {"values": [{"t": "i", "i": "urn:other"}, None]},
    ]}, [{"id": "urn:result", "label": "é\nsecond line"}, {"id": "urn:other", "label": None}]),
    ({"head": {"vars": ["id", "label"]}, "results": {"bindings": [{"id": {"type": "uri", "value": "urn:result"}}]}},
     [{"id": "urn:result", "label": None}]),
    ({"query-type": "select", "variables": ["id", "label"], "bindings": []}, []),
])
def test_trustgraph_http_wire_bindings(monkeypatch, payload, expected):
    class Opener:
        def open(self, request, *, timeout):
            assert request.full_url == "https://example.test/api/v1/flow/default/service/sparql"
            assert request.get_method() == "POST"
            assert request.get_header("Authorization") == "Bearer fixture"
            assert timeout == 2.5
            assert json.loads(request.data) == {"query": SELECT, "collection": "sample", "limit": 10000}
            return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr("grounded_mcp_server.backends.build_opener", lambda *args: Opener())
    backend = TrustGraphBackend("https://example.test/", "sample", token="fixture", timeout=2.5)
    assert backend.backend_name == "trustgraph"
    assert backend.query_sparql(SELECT) == expected


@pytest.mark.parametrize("output,expected", [
    ('[{"id": "urn:record", "label": ""}]', [{"id": "urn:record", "label": None}]),
    ("No results.\n", []),
])
def test_trustgraph_cli_json(monkeypatch, output, expected):
    def run(args, **kwargs):
        assert args == ["custom-tg", "--url", "http://example.test", "--flow-id", "default", "--collection", "sample",
                        "--format", "json", "--limit", "10000", "--input", "-"]
        assert kwargs["input"] == SELECT and kwargs["check"]
        assert kwargs["env"]["TRUSTGRAPH_TOKEN"] == "fixture"
        return subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", run)
    assert TrustGraphBackend("http://example.test", "sample", "fixture", cli_binary="custom-tg").query_sparql(SELECT) == expected


@pytest.mark.parametrize("sparql", [
    "INSERT DATA { <urn:s> <urn:p> <urn:o> }", "DELETE WHERE { ?s ?p ?o }", "CLEAR ALL", "LOAD <urn:data>",
    "ASK { ?s ?p ?o }", "SELECT * WHERE {?s ?p ?o}; DELETE WHERE {?s ?p ?o}",
    "SELECT * FROM <https://example.test/data> WHERE {?s ?p ?o}",
    "SELECT * WHERE { OPTIONAL { SERVICE <https://example.test/query> { ?s ?p ?o } } }",
])
def test_non_select_or_external_access_rejected_before_io(monkeypatch, sparql):
    remote = TrustGraphBackend("https://example.test", "sample")
    monkeypatch.setattr(remote, "_http", lambda *_: pytest.fail("must not reach the remote backend"))
    for backend in (RdflibBackend(Graph()), remote):
        with pytest.raises(ValueError):
            backend.query_sparql(sparql)


def test_trustgraph_reuses_same_provenance_pipeline(monkeypatch):
    # Run every bundled query against a five-file graph, then encode the rows as the 3.2.5 HTTP wire format.
    local = RdflibBackend()
    remote = TrustGraphBackend("https://example.test", "sample")

    def query(sparql):
        assert "|" not in sparql
        rows = local.query_sparql(sparql)
        keys = list(rows[0])
        return {"query-type": "select", "variables": keys,
                "bindings": [{"values": [{"t": "l", "v": row[key]} for key in keys]} for row in rows]}

    monkeypatch.setattr(remote, "_http", query)
    assert metrics(remote) == (55, 202, 6, 24, 6)
    assert all(e["evidenceCheck"]["passed"] for m in remote.list_engrams() for e in m["evidence"])
    assert remote.get_engram("err-book-pipeline-01")["previousVersions"][0]["content"] is None
