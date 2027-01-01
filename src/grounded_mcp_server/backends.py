"""Read-only SPARQL adapters with shared provenance assembly."""

from abc import ABC, abstractmethod
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pyparsing import ParseBaseException, ParseResults
from rdflib import Graph, URIRef
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.parserutils import CompValue

from .evidence import verify_evidence_quote
from .models import ENG, MINER, OA, PROV, RDF_TYPE, RDFS, Rows, data_dir, short_name


@lru_cache(maxsize=16)
def _bundled_query(name: str) -> str:
    return (data_dir("_queries", "queries") / f"{name}.rq").read_text(encoding="utf-8")


def _walk(node):
    if isinstance(node, CompValue):
        yield node.name
        children = node.values()
    elif isinstance(node, (list, tuple, ParseResults)):
        children = node
    else:
        return
    for child in children:
        yield from _walk(child)


def _parse_select(sparql: str):
    try:
        parsed = parseQuery(sparql)
    except ParseBaseException as exc:
        raise ValueError("Only valid read-only SELECT SPARQL queries are supported") from exc
    if parsed[1].name != "SelectQuery":
        raise ValueError("Only read-only SELECT SPARQL queries are supported")
    if {"ServiceGraphPattern", "DatasetClause"}.intersection(_walk(parsed)):
        raise ValueError("External SPARQL SERVICE and FROM clauses are not supported")
    return parsed


def _number(value, cast):
    try:
        return cast(value) if value is not None else None
    except ValueError:
        return None


def _version_order(version: dict) -> tuple:
    try:
        timestamp = datetime.fromisoformat(version["generatedAtTime"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
    except (AttributeError, ValueError):
        timestamp = datetime.max.replace(tzinfo=timezone.utc)
    return timestamp, version["versionId"]


class _Provenance:
    def __init__(self, entities: Rows, segments: Rows, selectors: Rows, sources: Rows):
        self.properties = defaultdict(lambda: defaultdict(set))
        self.sources = defaultdict(set)
        self.feedback = defaultdict(set)
        self.versions = defaultdict(list)
        self.document_versions = {}
        self.types = defaultdict(set)
        for rows in (entities, segments, selectors):
            for row in rows:
                node, predicate, value = (row.get(key) for key in ("id", "predicate", "value"))
                if node and predicate and value is not None:
                    self.properties[node][predicate].add(value)
                    if predicate == RDF_TYPE:
                        self.types[value].add(node)
        for row in sources:
            if row.get("segment") and row.get("source"):
                self.sources[row["segment"]].add(row["source"])
        for node in self.nodes("Feedback"):
            for target in self.values(node, ENG + "feedbackAbout"):
                self.feedback[target].add(node)
        for node in self.nodes("EngramVersion"):
            for target in self.values(node, ENG + "versionOf"):
                self.versions[target].append(node)

    def nodes(self, kind: str) -> list[str]:
        return sorted(self.types[ENG + kind])

    def values(self, node: str | None, predicate: str) -> set[str]:
        return self.properties.get(node, {}).get(predicate, set())

    def first(self, node: str | None, predicate: str) -> str | None:
        return min(self.values(node, predicate), default=None)

    def segment(self, segment: str | None) -> dict:
        source_ids = self.sources.get(segment, set())
        # Do not certify ambiguous evidence against an arbitrarily chosen source or quote.
        source = next(iter(source_ids)) if len(source_ids) == 1 else None
        texts = self.values(source, ENG + "summary") or self.values(source, ENG + "content")
        text = next(iter(texts)) if len(texts) == 1 and source in self.types[ENG + "RawEvent"] else None
        quotes = {
            quote for selector in self.values(segment, OA + "hasSelector")
            for quote in self.values(selector, OA + "exact")
        }
        quote = next(iter(quotes)) if len(quotes) == 1 else None
        status = short_name(self.first(segment, ENG + "verificationStatus"))
        comments = sorted(self.values(segment, RDFS + "comment"))
        paragraph = self.first(segment, ENG + "paragraph") or next(
            (comment for comment in comments if re.match(r"\s*paragraph\b", comment, re.I)), None
        )
        return {
            "segmentId": segment, "quote": quote, "sourceEvent": source, "sourceText": text,
            "page": _number(self.first(segment, ENG + "page"), int),
            "line": _number(self.first(segment, ENG + "line"), int),
            "paragraph": paragraph, "verificationStatus": status,
            "evidenceCheck": verify_evidence_quote(text, quote, status),
        }

    def derived_sources(self, node: str, segments: list[str]) -> set[str]:
        return self.values(node, PROV + "wasDerivedFrom") | {
            source for segment in segments for source in self.sources.get(segment, ())
        }

    def record_fields(self, node: str, dependencies: set[str], *, reviewed: bool) -> dict:
        tenant = self.first(node, ENG + "tenant")
        all_nodes = {node} | dependencies | self.feedback[node]
        levels = {short_name(level) for source in all_nodes for level in self.values(source, ENG + "trustLevel")}
        explicit = short_name(self.first(node, ENG + "trustLevel"))
        # Untrusted provenance taints the record even when the record is explicitly trusted.
        if levels - {"operatorData", "reviewedData"}:
            trust = "untrustedData"
        elif explicit:
            trust = explicit
        elif "reviewedData" in levels:
            trust = "reviewedData"
        elif "operatorData" in levels:
            trust = "operatorData"
        else:
            trust = "reviewedData" if reviewed else "untrustedData"
        tenants = {value for source in {node} | dependencies for value in self.values(source, ENG + "tenant")}
        for feedback in self.feedback[node] - dependencies:
            origins = self.values(feedback, ENG + "tenant")
            # Independent exports can reuse a feedback URI. Its content is never returned.
            if tenant not in origins:
                tenants.update(origins)
        return {
            "id": node, "content": self.first(node, ENG + "content"),
            "tenant": tenant, "tenantId": short_name(tenant), "trustLevel": trust,
            # Scope checks must cover full text and versions, not just the parent record.
            **({"_provenanceTenants": sorted(tenants - {tenant})} if tenants - {tenant} else {}),
        }

    def states(self, node: str) -> dict:
        return {
            "status": short_name(self.first(node, ENG + "status")),
            "strength": _number(self.first(node, ENG + "strength"), float),
        }

    def version(self, parent: str, node: str) -> dict:
        local = self.document_versions.get((parent, node), {})

        def value(predicate):
            merged = self.values(node, predicate)
            if len(merged) == 1:
                return next(iter(merged))
            saved = local.get(predicate, set()) & merged
            # A flat remote union cannot resolve conflicting historical values.
            return next(iter(saved)) if len(saved) == 1 else None

        return {"versionId": node, "content": value(ENG + "content"),
                "generatedAtTime": value(PROV + "generatedAtTime"),
                "status": short_name(value(ENG + "status")),
                "strength": _number(value(ENG + "strength"), float)}

    def engram(self, node: str) -> dict:
        segments = sorted(self.values(node, ENG + "hasEvidenceSegment"))
        evidence = [self.segment(segment) for segment in segments]
        sources = self.derived_sources(node, segments)
        raw_events = sorted(sources & self.types[ENG + "RawEvent"])
        previous = [self.version(node, version) for version in self.versions[node]]
        return {
            **self.record_fields(node, sources | set(segments) | set(self.versions[node]),
                                 reviewed=bool(evidence) and all(e["evidenceCheck"]["passed"] for e in evidence)),
            **self.states(node),
            "candidateKind": short_name(self.first(node, MINER + "candidateKind")),
            "activityTypes": sorted({short_name(value) for event in raw_events
                                     for value in self.values(event, ENG + "activityType")}),
            "sourceEvents": raw_events, "evidence": evidence,
            "previousVersions": sorted(previous, key=_version_order),
        }

    def rejected_claim(self, node: str) -> dict:
        segments = sorted(self.values(node, ENG + "citedSegment"))
        cited = segments[0] if segments else None
        evidence = self.segment(cited)
        evidence.pop("segmentId")
        return {
            **self.record_fields(node, self.derived_sources(node, segments) | set(segments),
                                 # A reviewed rejection can intentionally cite a bad quote.
                                 reviewed=bool(evidence["sourceText"])),
            **evidence, "citedSegment": cited,
            "rejectionReason": short_name(self.first(node, ENG + "rejectionReason")),
        }


class MemoryBackend(ABC):
    backend_name: str

    @abstractmethod
    def query_sparql(self, sparql: str) -> Rows:
        """Run a read-only SELECT against the configured store."""

    def _provenance(self) -> _Provenance:
        return _Provenance(*(self.query_sparql(_bundled_query(name)) for name in (
            "entities", "evidence-segments", "evidence-selectors", "evidence-sources"
        )))

    def list_engrams(self) -> list[dict]:
        graph = self._provenance()
        return [graph.engram(node) for node in graph.nodes("Engram")]

    def get_engram(self, engram_id: str) -> dict | None:
        graph = self._provenance()
        ids = graph.nodes("Engram")
        if engram_id in ids:
            return graph.engram(engram_id)
        suffix = engram_id.lstrip("/#:")
        matches = [node for node in ids if suffix and node.endswith(tuple(d + suffix for d in "/#:"))]
        if len(matches) > 1:
            raise ValueError("Ambiguous engram ID; use the full URI")
        return graph.engram(matches[0]) if matches else None

    def list_rejected_claims(self) -> list[dict]:
        graph = self._provenance()
        return [graph.rejected_claim(node) for node in graph.nodes("RejectedClaim")]


class RdflibBackend(MemoryBackend):
    backend_name = "rdflib"

    def __init__(self, rdf_paths: list[Path] | Graph | None = None, *, graph: Graph | None = None):
        if graph is not None and rdf_paths is not None:
            raise ValueError("Supply RDF paths or a graph, not both")
        if isinstance(rdf_paths, Graph):
            graph, rdf_paths = rdf_paths, None
        self.graph = graph if graph is not None else Graph()
        self._document_versions = defaultdict(lambda: defaultdict(set))
        if graph is None:
            paths = rdf_paths if rdf_paths is not None else sorted(data_dir("_examples_rdf", "examples/rdf").glob("*.ttl"))
            if rdf_paths is None and not paths:
                raise FileNotFoundError("Bundled RDF samples not found")
            for path in paths:
                document = Graph().parse(path, format="turtle")
                self.graph += document
                for prefix, namespace in document.namespaces():
                    self.graph.bind(prefix, namespace, override=False)
                # The process-miner exports reuse three version URIs across tenants.
                # Keep the file-level association without rewriting the RDF or its IDs.
                for version, parent in document.subject_objects(URIRef(ENG + "versionOf")):
                    props = self._document_versions[(str(parent), str(version))]
                    for predicate, value in document.predicate_objects(version):
                        props[str(predicate)].add(str(value))

    def _provenance(self) -> _Provenance:
        provenance = super()._provenance()
        provenance.document_versions = self._document_versions
        return provenance

    def query_sparql(self, sparql: str) -> Rows:
        result = self.graph.query(translateQuery(_parse_select(sparql), initNs=dict(self.graph.namespaces())))
        return [{str(name): str(row[name]) if row.get(name) is not None else None
                 for name in result.vars} for row in result.bindings]


def _cell(term) -> str | None:
    if term is None:
        return None
    if isinstance(term, dict):
        if "value" in term:  # W3C SPARQL results JSON
            return str(term["value"])
        if term.get("t") == "i":
            return str(term["i"])
        if term.get("t") == "l":
            return str(term["v"])
        if term.get("t") in ("b", "bnode"):
            return str(term.get("v", term.get("i")))
        raise ValueError("Unsupported TrustGraph SPARQL term")
    return str(term)


def _bindings(payload) -> Rows:
    if isinstance(payload, list):  # TrustGraph 3.2.5 CLI flattens unbound cells to empty strings.
        return [{k: _cell(v) if v != "" else None for k, v in row.items()} for row in payload]
    if not isinstance(payload, dict) or payload.get("error"):
        raise RuntimeError("TrustGraph SPARQL query failed")
    if "results" in payload:
        names = payload.get("head", {}).get("vars", [])
        return [{name: _cell(row.get(name)) for name in names or row} for row in payload["results"]["bindings"]]
    if payload.get("query-type", "select") != "select" or "bindings" not in payload:
        raise ValueError("Unexpected TrustGraph SELECT response")
    names = payload["variables"]
    return [{name: _cell(value) for name, value in zip(names, row["values"], strict=True)}
            for row in payload["bindings"]]


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Do not forward a bearer token to another origin.


class TrustGraphBackend(MemoryBackend):
    backend_name = "trustgraph"
    _row_limit = 10_000

    def __init__(self, url: str, collection: str, token: str | None = None, timeout: float = 30.0,
                 cli_binary: str | None = None, *, mode: str | None = None):
        self.url = url.rstrip("/")
        if not self.url.startswith(("http://", "https://")):
            raise ValueError("TrustGraph URL must use HTTP or HTTPS")
        self.collection = collection
        self.token = token
        self.timeout = timeout
        self.cli_binary = cli_binary or "tg-invoke-sparql-query"
        self.mode = ("cli" if cli_binary else "http") if mode is None else mode
        if self.mode not in ("http", "cli"):
            raise ValueError("TrustGraph mode must be http or cli")

    def _http(self, sparql: str):
        api = self.url if self.url.endswith("/api/v1") else self.url + "/api/v1"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(api + "/flow/default/service/sparql", headers=headers, method="POST", data=json.dumps({
            "query": sparql, "collection": self.collection, "limit": self._row_limit,
        }).encode("utf-8"))
        with build_opener(_NoRedirects()).open(request, timeout=self.timeout) as response:
            return json.load(response)

    def _cli(self, sparql: str):
        env = dict(os.environ)
        if self.token is not None:
            env["TRUSTGRAPH_TOKEN"] = self.token
        try:
            result = subprocess.run([
                self.cli_binary, "--url", self.url, "--flow-id", "default", "--collection", self.collection,
                "--format", "json", "--limit", str(self._row_limit), "--input", "-",
            ], input=sparql, env=env, timeout=self.timeout, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"TrustGraph SPARQL CLI failed (exit {exc.returncode})") from None
        output = result.stdout.strip()
        return [] if output == "No results." else json.loads(output)

    def query_sparql(self, sparql: str) -> Rows:
        _parse_select(sparql)
        rows = _bindings(self._cli(sparql) if self.mode == "cli" else self._http(sparql))
        if len(rows) >= self._row_limit:
            raise RuntimeError("TrustGraph SELECT reached its row cap; provenance may be incomplete")
        return rows
