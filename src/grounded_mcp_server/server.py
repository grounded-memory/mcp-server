"""Authorized read-only tools and their official FastMCP bindings."""

from functools import wraps

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .auth import AuthRegistry
from .backends import MemoryBackend, RdflibBackend
from .models import is_procedural


def _public(record: dict) -> dict:
    return {key: value for key, value in record.items() if key != "_provenanceTenants"}


def _limit(limit: int) -> int:
    if limit < 0:
        raise ValueError("limit must be non-negative")
    return limit


def _evidence_counts(memories: list[dict]) -> dict:
    segments = [segment for record in memories for segment in record["evidence"]]
    passed = sum(segment["evidenceCheck"]["passed"] for segment in segments)
    return {"totalSegments": len(segments), "passed": passed, "failed": len(segments) - passed}


class GroundedMemoryService:
    def __init__(self, backend: MemoryBackend, auth_registry: AuthRegistry, *, allow_default_token: bool = True):
        self.backend = backend
        self.auth_registry = auth_registry
        self.allow_default_token = allow_default_token

    def _authorize(self, token, tool, tenant=None):
        identity = self.auth_registry.authenticate(token, allow_default=self.allow_default_token)
        self.auth_registry.authorize_tool(identity, tool)
        self.auth_registry.authorize_tenant(identity, tenant)
        return identity

    def _metadata(self, identity) -> dict:
        return {"bot": identity.bot_id, "backend": self.backend.backend_name}

    def _scoped(self, records, identity, tenant=None):
        return [_public(record) for record in records
                if self.auth_registry.can_access_record(identity, record)
                and (tenant is None or tenant in (record.get("tenantId"), record.get("tenant")))]

    def search_memories(self, query: str = "", token: str | None = None, tenant: str | None = None,
                        status: str | None = None, limit: int = 20) -> dict:
        """Search authorized memories by text, tenant and lifecycle status."""
        identity = self._authorize(token, "search_memories", tenant)
        limit = _limit(limit)
        needle = query.strip().casefold()
        memories = self._scoped(self.backend.list_engrams(), identity, tenant)
        matches = [record for record in memories
                   if (status is None or status == record["status"])
                   and (not needle or needle in (record["content"] or "").casefold())][:limit]
        results = []
        for record in matches:
            versions = record.pop("previousVersions")
            results.append({**record, "previousVersionCount": len(versions)})
        return {**self._metadata(identity), "count": len(results),
                "evidenceSummary": _evidence_counts(results), "memories": results}

    def get_memory(self, engram_id: str, token: str | None = None) -> dict:
        """Get one authorized memory, its source evidence and its previous versions."""
        identity = self._authorize(token, "get_memory")
        record = self.backend.get_engram(engram_id)
        if record is None:
            return {"error": "not_found", "engram_id": engram_id}
        self.auth_registry.authorize_record(identity, record)
        return {**_public(record), **self._metadata(identity)}

    def list_rejected_claims(self, token: str | None = None, tenant: str | None = None,
                             reason: str | None = None, limit: int = 50) -> dict:
        """List rejected claims with their rejection reason and cited evidence."""
        identity = self._authorize(token, "list_rejected_claims", tenant)
        limit = _limit(limit)
        claims = self._scoped(self.backend.list_rejected_claims(), identity, tenant)
        results = [claim for claim in claims if reason is None or reason == claim["rejectionReason"]][:limit]
        return {**self._metadata(identity), "count": len(results), "rejectedClaims": results}

    def get_procedural_memories(self, task_type: str = "", token: str | None = None,
                                tenant: str | None = None, include_errors: bool = True,
                                limit: int = 20) -> dict:
        """Retrieve procedures and recurring errors by task, activity or tenant."""
        identity = self._authorize(token, "get_procedural_memories", tenant)
        limit = _limit(limit)
        needle = task_type.strip().casefold()
        candidates = self._scoped(self.backend.list_engrams(), identity, tenant)
        matches = []
        for record in candidates:
            if not is_procedural(record) or (not include_errors and record["candidateKind"] == "error"):
                continue
            fields = [record["tenantId"], record["candidateKind"], record["content"], *record["activityTypes"]]
            if not needle or any(needle in field.casefold() for field in fields if field):
                matches.append(record)
        return {**self._metadata(identity), "count": min(len(matches), limit), "memories": matches[:limit]}

    def get_store_summary(self, token: str | None = None) -> dict:
        """Count authorized memories, evidence, procedures and rejected claims."""
        identity = self._authorize(token, "get_store_summary")
        memories = self._scoped(self.backend.list_engrams(), identity)
        claims = self._scoped(self.backend.list_rejected_claims(), identity)
        counts = _evidence_counts(memories)
        tenants = sorted({record["tenantId"] for record in memories + claims if record["tenantId"]})
        return {**self._metadata(identity), "tenants": tenants, "engrams": len(memories),
                "proceduralMemories": sum(map(is_procedural, memories)),
                "evidenceSegments": counts["totalSegments"], "evidencePassed": counts["passed"],
                "rejectedClaims": len(claims)}


def create_mcp_server(backend: MemoryBackend | None = None, auth_registry: AuthRegistry | None = None,
                      *, allow_default_token: bool = True) -> FastMCP:
    mcp = FastMCP("grounded-memory")
    backend = backend if backend is not None else RdflibBackend()
    registry = auth_registry if auth_registry is not None else AuthRegistry.from_env()
    stdio = GroundedMemoryService(backend, registry, allow_default_token=allow_default_token)
    explicit = GroundedMemoryService(backend, registry, allow_default_token=False)

    def bind(name):
        @wraps(getattr(stdio, name))
        def tool(*args, **kwargs):
            # FastMCP's HTTP transports include an ASGI request in the SDK context.
            try:
                http_request = getattr(mcp.get_context().request_context, "request", None)
            except ValueError:  # Direct FastMCP.call_tool, outside a protocol request.
                http_request = None
            return getattr(explicit if http_request is not None else stdio, name)(*args, **kwargs)
        return tool

    for name in ("search_memories", "get_memory", "list_rejected_claims",
                 "get_procedural_memories", "get_store_summary"):
        mcp.add_tool(bind(name), annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ))
    return mcp
