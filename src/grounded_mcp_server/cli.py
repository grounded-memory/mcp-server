"""Command-line entry point for the MCP server and local store check."""

import argparse
import json
import os
from pathlib import Path

from .backends import RdflibBackend, TrustGraphBackend
from .models import is_procedural
from .server import create_mcp_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="grounded-mcp-server")
    parser.add_argument("--backend", choices=("rdflib", "trustgraph"), default="rdflib")
    parser.add_argument("--rdf-dir", type=Path, help="Directory of Turtle files for the rdflib backend")
    parser.add_argument("--trustgraph-url", default=os.getenv("TRUSTGRAPH_URL", "http://localhost:8888"))
    parser.add_argument("--trustgraph-collection", default=os.getenv("TRUSTGRAPH_COLLECTION", "default"))
    parser.add_argument("--trustgraph-mode", choices=("http", "cli"), default="http")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--check-only", action="store_true",
                        help="Print local operator diagnostics without starting an MCP listener")
    args = parser.parse_args(argv)

    if args.backend == "rdflib":
        paths = None
        if args.rdf_dir is not None:
            paths = sorted(args.rdf_dir.glob("*.ttl"))
            if not paths:
                parser.error("--rdf-dir must contain at least one .ttl file")
        backend = RdflibBackend(paths)
    else:
        if args.rdf_dir is not None:
            parser.error("--rdf-dir is only supported with the rdflib backend")
        backend = TrustGraphBackend(args.trustgraph_url, args.trustgraph_collection,
                                    token=os.getenv("TRUSTGRAPH_TOKEN"), mode=args.trustgraph_mode)

    if args.check_only:
        records, claims = backend.list_engrams(), backend.list_rejected_claims()
        evidence = [e for record in records for e in record["evidence"]]
        print(json.dumps({
            "backend": backend.backend_name, "engrams": len(records), "rejectedClaims": len(claims),
            "tenants": sorted({x["tenantId"] for x in records + claims if x["tenantId"]}),
            "proceduralMemories": sum(map(is_procedural, records)), "evidenceSegments": len(evidence),
            "evidencePassed": sum(e["evidenceCheck"]["passed"] for e in evidence),
            "previousVersions": sum(len(x["previousVersions"]) for x in records),
        }, sort_keys=True))
    else:
        create_mcp_server(backend, allow_default_token=args.transport == "stdio").run(transport=args.transport)
    return 0
