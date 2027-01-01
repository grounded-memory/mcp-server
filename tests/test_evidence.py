from collections import Counter

import pytest
from rdflib import Literal, URIRef

from grounded_mcp_server.backends import RdflibBackend
from grounded_mcp_server.evidence import match_status, normalize_text, verify_evidence_quote
from grounded_mcp_server.models import OA


@pytest.mark.parametrize("source,quote,recorded,expected", [
    ("The signed contract", "signed", "verbatim", ("verbatim", True, True)),
    ("  CAFE\u0301\n  Straße ", "café STRASSE", "normalizedMatch", ("normalizedMatch", True, True)),
    ("actual source", "unrelated", "notFound", ("notFound", False, True)),
    ("actual source", "unrelated", "verbatim", ("notFound", False, False)),
    ("actual source", "actual", None, ("verbatim", True, True)),
    (None, "quote", "verbatim", ("sourceUnavailable", False, False)),
    ("", "quote", None, ("sourceUnavailable", False, False)),
    (None, None, None, ("missingQuote", False, False)),
    ("source", "", "verbatim", ("missingQuote", False, False)),
])
def test_evidence_status(source, quote, recorded, expected):
    result = verify_evidence_quote(source, quote, recorded)
    assert tuple(result[key] for key in ("checkedStatus", "passed", "matchesRecorded")) == expected
    if source and quote:
        assert result["recordedStatus"] == recorded
    else:
        assert "recordedStatus" not in result


def test_whitespace_only_does_not_become_an_empty_normalized_match():
    assert normalize_text("  \t ") == ""
    assert match_status("alpha beta", "\t") == "notFound"


def test_all_202_quotes_pass_then_live_tamper_is_detected():
    backend = RdflibBackend()
    memories = backend.list_engrams()
    evidence = [segment for memory in memories for segment in memory["evidence"]]
    assert len(evidence) == len({x["segmentId"] for x in evidence}) == 202
    assert Counter(e["evidenceCheck"]["checkedStatus"] for e in evidence) == {"verbatim": 202}
    assert all(e["evidenceCheck"]["passed"] and e["evidenceCheck"]["matchesRecorded"] for e in evidence)
    memory = memories[0]
    segment = memory["evidence"][0]
    selector = next(node for node in backend.graph.objects(URIRef(segment["segmentId"]), URIRef(OA + "hasSelector"))
                    if backend.graph.value(node, URIRef(OA + "exact")) is not None)
    backend.graph.set((selector, URIRef(OA + "exact"), Literal("tampered quote not in any source •")))
    check = backend.get_engram(memory["id"])["evidence"][0]["evidenceCheck"]
    assert check == {"checkedStatus": "notFound", "recordedStatus": "verbatim", "passed": False,
                     "matchesRecorded": False}
