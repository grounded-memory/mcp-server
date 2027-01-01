#!/usr/bin/env python3
"""Compare read-only MCP tool results for TrustGraph and the same local RDF."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from grounded_mcp_server.server import GroundedMemoryService


def quote_checks(records: list[dict]) -> dict:
    passed = sum(record["evidenceCheck"]["passed"] is True for record in records)
    total = len(records)
    return {
        "total": total,
        "passed": passed,
        "passRate": passed / total if total else None,
    }


def snapshot(service: GroundedMemoryService, token: str) -> tuple[dict, list[str]]:
    summary = service.get_store_summary(token=token)
    summary = {
        key: summary[key]
        for key in ("engrams", "evidenceSegments", "evidencePassed", "rejectedClaims")
    }
    # Ask for one extra row so a summary that undercounts can't hide it by
    # truncating the corresponding list to the reported count.
    search = service.search_memories(query="", token=token, limit=summary["engrams"] + 1)
    claims = service.list_rejected_claims(token=token, limit=summary["rejectedClaims"] + 1)
    memories = search["memories"]
    rejected = claims["rejectedClaims"]
    memory_ids = sorted(memory["id"] for memory in memories)
    checks_by_id = {}
    evidence = []
    issues = []
    for engram_id in sorted(set(memory_ids)):
        detail = service.get_memory(engram_id=engram_id, token=token)
        if detail.get("id") != engram_id:
            issues.append(f"get_memory did not return {engram_id}")
            continue
        segments = detail["evidence"]
        evidence.extend(segments)
        checks_by_id[engram_id] = quote_checks(segments)

    search_checks = quote_checks([
        segment for memory in memories for segment in memory["evidence"]
    ])
    detail_checks = quote_checks(evidence)
    search_summary = search["evidenceSummary"]
    if search["count"] != len(memory_ids) or len(memory_ids) != summary["engrams"] or (
        len(set(memory_ids)) != len(memory_ids)
    ):
        issues.append("search_memories did not return every engram exactly once")
    if claims["count"] != len(rejected) or len(rejected) != summary["rejectedClaims"]:
        issues.append("list_rejected_claims did not return every rejected claim")
    if search_checks != detail_checks:
        issues.append("search_memories and get_memory disagree on quote checks")
    if (search_summary["totalSegments"], search_summary["passed"], search_summary["failed"]) != (
        search_checks["total"], search_checks["passed"],
        search_checks["total"] - search_checks["passed"],
    ):
        issues.append("search_memories evidence summary disagrees with returned quote checks")
    if (detail_checks["total"], detail_checks["passed"]) != (
        summary["evidenceSegments"], summary["evidencePassed"],
    ):
        issues.append("get_memory quote-check totals disagree with get_store_summary")

    return {
        "summary": summary,
        "matchedMemoryCount": len(memory_ids),
        "matchedMemoryIds": memory_ids,
        "rejectedClaimCount": len(rejected),
        "searchQuoteChecks": search_checks,
        "detailQuoteChecks": detail_checks,
        "detailQuoteChecksByMemory": checks_by_id,
        "rejectedClaimQuoteChecks": quote_checks(rejected),
    }, issues


def parity_report(args: argparse.Namespace) -> dict:
    from grounded_mcp_server.auth import AuthRegistry
    from grounded_mcp_server.backends import RdflibBackend, TrustGraphBackend
    from grounded_mcp_server.server import GroundedMemoryService

    # Use the same unrestricted, ephemeral identity for both tool services. The
    # local MCP token is never sent to TrustGraph or included in the report.
    token = secrets.token_urlsafe(32)
    auth = AuthRegistry({"GROUNDED_MCP_TOKEN_DEV_AGENT": token}, allow_default_token=False)
    report = {"match": False, "backends": {}, "differences": [], "errors": []}
    factories = {
        "rdflib": lambda: RdflibBackend(rdf_paths=args.rdf_files),
        "trustgraph": lambda: TrustGraphBackend(
            url=args.trustgraph_url,
            collection=args.collection,
            token=os.environ.get("TRUSTGRAPH_TOKEN"),
            cli_binary=args.cli_binary,
        ),
    }
    for name, create_backend in factories.items():
        try:
            result, issues = snapshot(GroundedMemoryService(create_backend(), auth), token)
        except Exception as exc:
            # Subprocess/HTTP errors can include commands, tokens or RDF data.
            report["errors"].append({"backend": name, "type": type(exc).__name__})
            continue
        report["backends"][name] = result
        report["errors"].extend({"backend": name, "message": issue} for issue in issues)

    if len(report["backends"]) == 2:
        offline, live = (report["backends"][name] for name in ("rdflib", "trustgraph"))
        report["differences"] = [key for key in offline if offline[key] != live[key]]
        report["match"] = not (report["differences"] or report["errors"])
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trustgraph-url", required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--rdf-files", nargs="+", type=Path, required=True, metavar="TTL")
    parser.add_argument("--cli-binary", default="tg-invoke-sparql-query")
    parser.add_argument("--out", type=Path, help="Also save the JSON report to this path")
    args = parser.parse_args(argv)
    for path in args.rdf_files:
        if not path.is_file():
            parser.error(f"RDF file not found: {path}")
        if args.out and (path.resolve() == args.out.resolve() or (
            args.out.exists() and path.samefile(args.out)
        )):
            parser.error("--out must not overwrite an input RDF file")

    try:
        report = parity_report(args)
    except Exception as exc:
        report = {"match": False, "errors": [{"stage": "setup", "type": type(exc).__name__}]}
    output = json.dumps(report, indent=2, sort_keys=True) + "\n"
    sys.stdout.write(output)
    if args.out:
        try:
            args.out.write_text(output, encoding="utf-8")
        except OSError as exc:
            print(f"Cannot write report to {args.out}: {exc.strerror}", file=sys.stderr)
            return 1
    return 0 if report["match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
