# SPDX-License-Identifier: Apache-2.0
"""Recall Memory: source-level recall and live citation checks behind AuthRegistry."""

from collections import deque
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from hashlib import sha256
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Protocol
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from rdflib import Graph

from .auth import AuthorizationError, AuthRegistry, BotIdentity
from .backends import RdflibBackend
from .evidence import verify_evidence_quote
from .models import ENG, PROV, TRUST_LEVELS, short_name

# Called with every record an operation will touch, before it changes anything.
Authorize = Callable[[dict], None]

_INACTIVE = ("recalled", "rejected")
# Live check outcomes mapped to the eng:RejectionReason vocabulary.
_REJECTIONS = {"sourceUnavailable": "sourceMissing"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    tenant_id TEXT NOT NULL, source_id TEXT NOT NULL, text TEXT, revision_hash TEXT,
    trust_level TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, source_id));
CREATE TABLE IF NOT EXISTS engrams (
    tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL, content TEXT, status TEXT NOT NULL,
    restore_status TEXT NOT NULL, trust_level TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
    recall_id TEXT, recall_reason TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, engram_id));
CREATE TABLE IF NOT EXISTS evidence (
    tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL, position INTEGER NOT NULL,
    segment_id TEXT NOT NULL, source_id TEXT, quote TEXT, verified_hash TEXT,
    PRIMARY KEY (tenant_id, engram_id, position),
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams,
    FOREIGN KEY (tenant_id, source_id) REFERENCES sources);
CREATE INDEX IF NOT EXISTS evidence_by_source ON evidence (tenant_id, source_id);
CREATE TABLE IF NOT EXISTS derivations (
    tenant_id TEXT NOT NULL, child_id TEXT NOT NULL, parent_id TEXT NOT NULL,
    PRIMARY KEY (tenant_id, child_id, parent_id),
    FOREIGN KEY (tenant_id, child_id) REFERENCES engrams,
    FOREIGN KEY (tenant_id, parent_id) REFERENCES engrams);
CREATE INDEX IF NOT EXISTS derivations_by_parent ON derivations (tenant_id, parent_id);
CREATE TABLE IF NOT EXISTS recalls (
    tenant_id TEXT NOT NULL, recall_id TEXT NOT NULL, source_id TEXT NOT NULL, revision_hash TEXT NOT NULL,
    reason TEXT NOT NULL, text_hash TEXT, rejected_count INTEGER NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, recall_id), UNIQUE (tenant_id, source_id, revision_hash),
    FOREIGN KEY (tenant_id, source_id) REFERENCES sources);
CREATE TABLE IF NOT EXISTS recall_affected (
    tenant_id TEXT NOT NULL, recall_id TEXT NOT NULL, position INTEGER NOT NULL, engram_id TEXT NOT NULL,
    PRIMARY KEY (tenant_id, recall_id, position),
    FOREIGN KEY (tenant_id, recall_id) REFERENCES recalls,
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams);
CREATE TABLE IF NOT EXISTS reverification_queue (
    task_id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL,
    recall_id TEXT, state TEXT NOT NULL DEFAULT 'pending',
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_check
    ON reverification_queue (tenant_id, engram_id) WHERE state = 'pending';
CREATE TABLE IF NOT EXISTS rejected_claims (
    claim_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL, revision INTEGER NOT NULL,
    content TEXT, source_id TEXT, quote TEXT, rejection_reason TEXT NOT NULL, detail TEXT,
    recall_id TEXT, created_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams);
CREATE TABLE IF NOT EXISTS concept_migrations (
    migration_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, engram_id TEXT NOT NULL, source_id TEXT NOT NULL,
    from_revision INTEGER NOT NULL, to_revision INTEGER NOT NULL,
    from_hash TEXT, to_hash TEXT NOT NULL, created_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id, engram_id) REFERENCES engrams);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(text: str | None) -> str | None:
    return None if text is None else sha256(text.encode("utf-8")).hexdigest()


def _trust(level: str) -> str:
    if level not in TRUST_LEVELS:
        raise ValueError("Unknown trust level")
    return level


class RecallBackend(Protocol):
    """Tenant-scoped recall store. Lookups return None for an unknown source or engram."""

    backend_name: str

    def tenants(self) -> list[str]: ...

    def engram_tenants(self, engram_id: str) -> list[str]: ...

    def recall_source(self, tenant_id: str, source_id: str, revision_hash: str, *, new_text: str | None,
                      reason: str, authorize: Authorize) -> dict | None: ...

    def recall_status(self, tenant_id: str, *, source_id: str | None, recall_id: str | None,
                      can_access: Callable[[dict], bool]) -> dict: ...

    def reverify(self, tenant_id: str, engram_id: str, *, new_source_text: str | None,
                 authorize: Authorize) -> dict | None: ...

    def evidence_for(self, tenant_id: str, engram_id: str, *, include_ancestors: bool,
                     authorize: Authorize) -> dict | None: ...


class SQLiteRecallBackend:
    """Self-contained recall store. Every query is scoped by tenant_id and each call is one transaction."""

    backend_name = "sqlite-recall"

    def __init__(self, path: str | Path = ":memory:"):
        self._lock = RLock()
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self, *, write: bool = True):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def _rows(self, sql: str, *params) -> list[sqlite3.Row]:
        return self._db.execute(sql, params).fetchall()

    def _one(self, sql: str, *params) -> sqlite3.Row | None:
        return self._db.execute(sql, params).fetchone()

    # Seeding

    @classmethod
    def from_memory_store(cls, rdf_paths: Sequence[Path], path: str | Path = ":memory:") -> "SQLiteRecallBackend":
        """Copy Engram RDF into a recall store, loading it with grounded_memory_store when installed."""
        try:
            from grounded_memory_store.queries import load_graph
        except ModuleNotFoundError as exc:
            if (exc.name or "").partition(".")[0] != "grounded_memory_store":
                raise
            graph = Graph()
            for rdf_path in rdf_paths:
                graph.parse(rdf_path, format="turtle")
        else:
            graph = load_graph(rdf_paths)
        backend = cls(path)
        try:
            backend.import_graph(graph)
        except BaseException:
            backend.close()
            raise
        return backend

    def import_graph(self, graph: Graph) -> None:
        """Import engrams, cited sources and derivations. Lifecycle history is not imported."""
        provenance = RdflibBackend(graph)._provenance()
        nodes = provenance.nodes("Engram")
        with self._transaction():
            edges = []
            for node in nodes:
                record = provenance.engram(node)
                tenant = record["tenant"]
                if not tenant or record.get("_provenanceTenants"):
                    raise ValueError("Imported engrams must have a tenant and no cross-tenant provenance")
                evidence = [(item["segmentId"], item["sourceEvent"], item["quote"]) for item in record["evidence"]]
                texts = {item["sourceEvent"]: item["sourceText"] for item in record["evidence"]}
                # Keep uncited sources recallable. Without a quote they can never pass a check.
                evidence += [(f"{node}#uncited-{index}", source, None)
                             for index, source in enumerate(record["sourceEvents"]) if source not in texts]
                for source in sorted({source for _, source, _ in evidence if source}):
                    text = texts.get(source)
                    if text is None:
                        options = provenance.values(source, ENG + "summary") or provenance.values(source, ENG + "content")
                        text = next(iter(options)) if len(options) == 1 else None
                    level = short_name(provenance.first(source, ENG + "trustLevel")) or record["trustLevel"]
                    self._put_source(tenant, source, text, None, level)
                self._insert_engram(tenant, node, record["content"], evidence, record["trustLevel"],
                                    record["status"] or "candidate")
                edges += [(tenant, node, parent) for parent in
                          sorted(provenance.values(node, PROV + "wasDerivedFrom") & set(nodes))]
            for edge in edges:
                self._add_derivation(*edge)

    def put_source(self, tenant_id: str, source_id: str, text: str, *, revision_hash: str | None = None,
                   trust_level: str | None = None) -> None:
        """Store the current source text without recalling anything; live checks expose the drift.

        An omitted trust level keeps the stored one, or is reviewedData for a new source.
        """
        with self._transaction():
            if trust_level is None:
                stored = self._source(tenant_id, source_id)
                trust_level = stored["trust_level"] if stored else "reviewedData"
            self._put_source(tenant_id, source_id, text, revision_hash, trust_level)

    def add_engram(self, tenant_id: str, engram_id: str, content: str, *,
                   evidence: Iterable[tuple[str, str]] = (), derived_from: Iterable[str] = (),
                   trust_level: str = "reviewedData") -> None:
        """Add an active engram from (source_id, quote) pairs and prov:wasDerivedFrom parents."""
        citations, parents = list(evidence), list(dict.fromkeys(derived_from))
        if not citations and not parents:
            raise ValueError("An engram needs evidence or a parent")
        with self._transaction():
            if self._engram(tenant_id, engram_id) is not None:
                raise ValueError("Engram already exists")
            for source_id, quote in citations:
                source = self._source(tenant_id, source_id)
                if not verify_evidence_quote(source and source["text"], quote)["passed"]:
                    raise ValueError("Every quote must match its current source text")
            for parent in parents:
                row = self._engram(tenant_id, parent)
                if row is None or row["status"] in _INACTIVE:
                    raise ValueError("Every parent must be an existing engram that is not recalled or rejected")
            self._insert_engram(tenant_id, engram_id, content,
                                [(f"{engram_id}#segment-{index}", *item) for index, item in enumerate(citations)],
                                trust_level, "active")
            for parent in parents:
                self._add_derivation(tenant_id, engram_id, parent)

    def add_derivation(self, tenant_id: str, engram_id: str, parent_id: str) -> None:
        """Add a prov:wasDerivedFrom edge between two engrams of one tenant."""
        with self._transaction():
            if self._engram(tenant_id, engram_id) is None or self._engram(tenant_id, parent_id) is None:
                raise ValueError("Both engrams must exist in the tenant")
            self._add_derivation(tenant_id, engram_id, parent_id)

    def _put_source(self, tenant, source_id, text, revision_hash, trust_level) -> None:
        if not tenant or tenant == "*" or not source_id:
            raise ValueError("A concrete tenant and source ID are required")
        self._db.execute(
            "INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (tenant_id, source_id) DO UPDATE SET "
            "text = excluded.text, revision_hash = excluded.revision_hash, "
            "trust_level = excluded.trust_level, updated_at = excluded.updated_at",
            (tenant, source_id, text, revision_hash or _hash(text), _trust(trust_level), _now()))

    def _insert_engram(self, tenant, engram_id, content, evidence, trust_level, status) -> None:
        self._db.execute(
            "INSERT INTO engrams (tenant_id, engram_id, content, status, restore_status, trust_level, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tenant, engram_id, content, status, "active" if status in _INACTIVE else status,
             _trust(trust_level), _now()))
        for position, (segment_id, source_id, quote) in enumerate(evidence):
            source = self._source(tenant, source_id)
            self._db.execute("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (tenant, engram_id, position, segment_id, source_id, quote,
                              _hash(source["text"]) if source else None))

    def _add_derivation(self, tenant, child, parent) -> None:
        self._db.execute("INSERT OR IGNORE INTO derivations VALUES (?, ?, ?)", (tenant, child, parent))

    # Reads

    def _source(self, tenant, source_id):
        return self._one("SELECT * FROM sources WHERE tenant_id = ? AND source_id = ?", tenant, source_id)

    def _engram(self, tenant, engram_id):
        return self._one("SELECT * FROM engrams WHERE tenant_id = ? AND engram_id = ?", tenant, engram_id)

    def _walk(self, tenant: str, start: Iterable[str], *, ancestors: bool) -> dict[str, int]:
        """Breadth-first prov:wasDerivedFrom traversal returning {engram_id: depth}, including the start."""
        origin, target = ("child_id", "parent_id") if ancestors else ("parent_id", "child_id")
        depths = dict.fromkeys(start, 0)
        pending = deque(depths)
        while pending:
            node = pending.popleft()
            for row in self._rows(f"SELECT {target} AS id FROM derivations WHERE tenant_id = ? AND {origin} = ? "
                                  f"ORDER BY {target}", tenant, node):
                if row["id"] not in depths:
                    depths[row["id"]] = depths[node] + 1
                    pending.append(row["id"])
        return depths

    def _affected(self, tenant: str, source_id: str) -> list[str]:
        direct = [row["engram_id"] for row in self._rows(
            "SELECT DISTINCT engram_id FROM evidence WHERE tenant_id = ? AND source_id = ? ORDER BY engram_id",
            tenant, source_id)]
        return [node for node in self._walk(tenant, direct, ancestors=False)
                if self._engram(tenant, node)["status"] != "rejected"]

    @staticmethod
    def _source_record(row) -> dict:
        return {"id": row["source_id"], "tenant": row["tenant_id"], "tenantId": short_name(row["tenant_id"]),
                "trustLevel": row["trust_level"]}

    def _record(self, tenant: str, engram_id: str) -> dict:
        row = self._engram(tenant, engram_id)
        levels = {row["trust_level"]}
        for node in self._walk(tenant, [engram_id], ancestors=True):
            levels.add(self._engram(tenant, node)["trust_level"])
            levels.update(source["trust_level"] for source in self._rows(
                "SELECT s.trust_level FROM evidence e JOIN sources s USING (tenant_id, source_id) "
                "WHERE e.tenant_id = ? AND e.engram_id = ?", tenant, node))
        return {"id": engram_id, "tenant": tenant, "tenantId": short_name(tenant), "content": row["content"],
                "status": row["status"], "revision": row["revision"], "recallId": row["recall_id"],
                "recallReason": row["recall_reason"],
                # Untrusted provenance taints the record, as in the read-only backends.
                "trustLevel": "untrustedData" if "untrustedData" in levels else row["trust_level"]}

    def _evidence(self, tenant: str, engram_id: str) -> list[dict]:
        results = []
        for row in self._rows(
                "SELECT e.*, s.text FROM evidence e LEFT JOIN sources s USING (tenant_id, source_id) "
                "WHERE e.tenant_id = ? AND e.engram_id = ? ORDER BY e.position", tenant, engram_id):
            check = verify_evidence_quote(row["text"], row["quote"])
            results.append({
                "segmentId": row["segment_id"], "quote": row["quote"], "sourceEvent": row["source_id"],
                "sourceText": row["text"],
                "evidenceCheck": {"passed": check["passed"], "matchStatus": check["checkedStatus"],
                                  "checkedAgainstHash": _hash(row["text"]),
                                  "sourceChanged": _hash(row["text"]) != row["verified_hash"]},
            })
        return results

    def tenants(self) -> list[str]:
        with self._lock:
            return [row["tenant_id"] for row in self._rows(
                "SELECT tenant_id FROM sources UNION SELECT tenant_id FROM engrams ORDER BY tenant_id")]

    def engram_tenants(self, engram_id: str) -> list[str]:
        with self._lock:
            return [row["tenant_id"] for row in self._rows(
                "SELECT tenant_id FROM engrams WHERE engram_id = ? ORDER BY tenant_id", engram_id)]

    def list_rejected_claims(self, tenant_id: str) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._rows(
                "SELECT * FROM rejected_claims WHERE tenant_id = ? ORDER BY rowid", tenant_id)]

    def list_concept_migrations(self, tenant_id: str) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._rows(
                "SELECT * FROM concept_migrations WHERE tenant_id = ? ORDER BY rowid", tenant_id)]

    def evidence_for(self, tenant_id: str, engram_id: str, *, include_ancestors: bool,
                     authorize: Authorize) -> dict | None:
        with self._transaction(write=False):
            if self._engram(tenant_id, engram_id) is None:
                return None
            record = self._record(tenant_id, engram_id)
            authorize(record)
            result = {**record, "evidence": self._evidence(tenant_id, engram_id)}
            if include_ancestors:
                result["ancestors"] = []
                for node, depth in self._walk(tenant_id, [engram_id], ancestors=True).items():
                    if node != engram_id:
                        ancestor = self._record(tenant_id, node)
                        authorize(ancestor)
                        result["ancestors"].append(
                            {**ancestor, "depth": depth, "evidence": self._evidence(tenant_id, node)})
            return result

    def recall_status(self, tenant_id: str, *, source_id: str | None, recall_id: str | None,
                      can_access: Callable[[dict], bool]) -> dict:
        with self._transaction(write=False):
            visible = {row["engram_id"]: record for row in self._rows(
                "SELECT engram_id FROM engrams WHERE tenant_id = ? ORDER BY engram_id", tenant_id)
                if can_access(record := self._record(tenant_id, row["engram_id"]))}
            events = []
            for row in self._rows(
                    "SELECT * FROM recalls WHERE tenant_id = ? AND (? IS NULL OR source_id = ?) "
                    "AND (? IS NULL OR recall_id = ?) ORDER BY rowid",
                    tenant_id, source_id, source_id, recall_id, recall_id):
                if can_access(self._source_record(self._source(tenant_id, row["source_id"]))):
                    report = self._report(row)
                    for key in ("affectedEngramIds", "queuedReverificationIds"):
                        report[key] = [node for node in report[key] if node in visible]
                    events.append(report)
            filtered = source_id is not None or recall_id is not None
            scope = {node for event in events for node in event["affectedEngramIds"]} if filtered else set(visible)
            pending = {row["engram_id"] for row in self._rows(
                "SELECT engram_id FROM reverification_queue WHERE tenant_id = ? AND state = 'pending'", tenant_id)}
            return {"events": events,
                    "recalledEngrams": [record for node, record in visible.items()
                                        if node in scope and record["status"] == "recalled"],
                    "pendingReverificationCount": len(pending & scope)}

    # Lifecycle changes

    def _report(self, row) -> dict:
        affected = [item["engram_id"] for item in self._rows(
            "SELECT engram_id FROM recall_affected WHERE tenant_id = ? AND recall_id = ? ORDER BY position",
            row["tenant_id"], row["recall_id"])]
        # Every affected engram was queued by this recall.
        return {"recallId": row["recall_id"], "tenant": row["tenant_id"], "sourceId": row["source_id"],
                "revisionHash": row["revision_hash"], "reason": row["reason"], "createdAt": row["created_at"],
                "retracted": row["text_hash"] is None, "affectedEngramIds": affected,
                "queuedReverificationIds": list(affected), "rejectedClaimCount": row["rejected_count"]}

    def _mark_recalled(self, tenant, engram_id, recall_id, reason) -> None:
        self._db.execute("UPDATE engrams SET status = 'recalled', recall_id = ?, recall_reason = ?, updated_at = ? "
                         "WHERE tenant_id = ? AND engram_id = ?", (recall_id, reason, _now(), tenant, engram_id))
        self._finish_checks(tenant, engram_id, "superseded")
        self._db.execute("INSERT INTO reverification_queue (tenant_id, engram_id, recall_id) VALUES (?, ?, ?)",
                         (tenant, engram_id, recall_id))

    def _finish_checks(self, tenant, engram_id, state) -> None:
        self._db.execute("UPDATE reverification_queue SET state = ? "
                         "WHERE tenant_id = ? AND engram_id = ? AND state = 'pending'", (state, tenant, engram_id))

    def _reject_claim(self, tenant, engram_id, rejection, detail, recall_id, segment=None) -> str:
        row = self._engram(tenant, engram_id)
        # A retraction already records the claim that its later re-verification would repeat.
        known = self._one("SELECT claim_id FROM rejected_claims WHERE tenant_id = ? AND engram_id = ? "
                          "AND revision = ? AND recall_id IS ? AND rejection_reason = ?",
                          tenant, engram_id, row["revision"], recall_id, rejection)
        if known:
            return known["claim_id"]
        claim_id = f"rejected-{uuid4()}"
        segment = segment or {}
        self._db.execute("INSERT INTO rejected_claims VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (claim_id, tenant, engram_id, row["revision"], row["content"], segment.get("sourceEvent"),
                          segment.get("quote"), rejection, detail, recall_id, _now()))
        return claim_id

    def recall_source(self, tenant_id: str, source_id: str, revision_hash: str, *, new_text: str | None,
                      reason: str, authorize: Authorize) -> dict | None:
        with self._transaction():
            source = self._source(tenant_id, source_id)
            if source is None:
                return None
            authorize(self._source_record(source))
            key = (tenant_id, source_id, revision_hash)
            select = "SELECT * FROM recalls WHERE tenant_id = ? AND source_id = ? AND revision_hash = ?"
            recorded = self._one(select, *key)
            if recorded:
                report = self._report(recorded)
                for node in report["affectedEngramIds"]:
                    authorize(self._record(tenant_id, node))
                return {**report, "idempotentReplay": True,
                        "contentMatchesOriginal": recorded["text_hash"] == _hash(new_text)}

            affected = self._affected(tenant_id, source_id)
            for node in affected:
                authorize(self._record(tenant_id, node))
            self._put_source(tenant_id, source_id, new_text, revision_hash, source["trust_level"])
            recall_id = f"recall-{uuid4()}"
            self._db.execute("INSERT INTO recalls VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (tenant_id, recall_id, source_id, revision_hash, reason, _hash(new_text),
                              len(affected) if new_text is None else 0, _now()))
            for position, node in enumerate(affected):
                self._db.execute("INSERT INTO recall_affected VALUES (?, ?, ?, ?)",
                                 (tenant_id, recall_id, position, node))
                self._mark_recalled(tenant_id, node, recall_id, reason)
                if new_text is None:
                    cited = next((item for item in self._evidence(tenant_id, node)
                                  if item["sourceEvent"] == source_id), None)
                    self._reject_claim(tenant_id, node, "sourceMissing" if cited else "unresolvedReference",
                                       reason, recall_id, cited)
            return {**self._report(self._one(select, *key)), "idempotentReplay": False}

    def reverify(self, tenant_id: str, engram_id: str, *, new_source_text: str | None,
                 authorize: Authorize) -> dict | None:
        with self._transaction():
            row = self._engram(tenant_id, engram_id)
            if row is None:
                return None
            authorize(self._record(tenant_id, engram_id))
            source_updated = new_source_text is not None and self._supply_text(
                tenant_id, engram_id, new_source_text, authorize)

            evidence = self._evidence(tenant_id, engram_id)
            failed = next((item for item in evidence if not item["evidenceCheck"]["passed"]), None)
            parents = self._rows("SELECT p.engram_id, p.status FROM derivations d JOIN engrams p "
                                 "ON p.tenant_id = d.tenant_id AND p.engram_id = d.parent_id "
                                 "WHERE d.tenant_id = ? AND d.child_id = ? ORDER BY p.engram_id",
                                 tenant_id, engram_id)
            inactive = [parent["engram_id"] for parent in parents if parent["status"] in _INACTIVE]
            rejection = None
            if failed:
                rejection = _REJECTIONS.get(failed["evidenceCheck"]["matchStatus"], "evidenceNotFound")
            elif inactive:
                rejection = "unresolvedReference"
            elif not evidence and not parents:
                rejection = "evidenceNotFound"

            claim_id, migrations, descendants = None, [], []
            if rejection:
                claim_id = self._reject_claim(tenant_id, engram_id, rejection, row["recall_reason"],
                                              row["recall_id"], failed)
                self._db.execute("UPDATE engrams SET status = 'rejected', updated_at = ? "
                                 "WHERE tenant_id = ? AND engram_id = ?", (_now(), tenant_id, engram_id))
                self._finish_checks(tenant_id, engram_id, "rejected")
                # A failed check outside a recall must not leave descendants in use.
                for node in self._walk(tenant_id, [engram_id], ancestors=False):
                    if self._engram(tenant_id, node)["status"] not in _INACTIVE:
                        authorize(self._record(tenant_id, node))
                        self._mark_recalled(tenant_id, node, row["recall_id"], "parent rejected")
                        descendants.append(node)
            else:
                migrations = self._restore(tenant_id, row, evidence)
                self._finish_checks(tenant_id, engram_id, "restored")
            current = self._engram(tenant_id, engram_id)
            return {"engramId": engram_id, "tenant": tenant_id, "previousStatus": row["status"],
                    "status": current["status"], "revision": current["revision"], "passed": rejection is None,
                    "rejectionReason": rejection, "rejectedClaimId": claim_id, "inactiveParentIds": inactive,
                    "conceptMigrationIds": migrations, "recalledDescendantIds": descendants,
                    "sourceUpdated": source_updated, "evidence": evidence}

    def _supply_text(self, tenant, engram_id, text, authorize) -> bool:
        sources = {item["sourceEvent"] for item in self._evidence(tenant, engram_id)}
        if len(sources) != 1 or None in sources:
            raise ValueError("new_source_text requires an engram that cites exactly one source")
        source = self._source(tenant, sources.pop())
        authorize(self._source_record(source))
        if source["text"] == text:
            return False
        # Store it, so an engram is never active on text that later live checks cannot see.
        self._put_source(tenant, source["source_id"], text, None, source["trust_level"])
        return True

    def _restore(self, tenant, row, evidence) -> list[str]:
        revised = {item["sourceEvent"] for item in evidence if item["evidenceCheck"]["sourceChanged"]}
        revision = row["revision"] + (1 if revised or row["status"] in _INACTIVE else 0)
        migrations = []
        for source_id in sorted(revised):
            where = (tenant, row["engram_id"], source_id)
            old = self._one("SELECT verified_hash FROM evidence WHERE tenant_id = ? AND engram_id = ? "
                            "AND source_id = ?", *where)["verified_hash"]
            new = _hash(self._source(tenant, source_id)["text"])
            migrations.append(f"migration-{uuid4()}")
            self._db.execute("INSERT INTO concept_migrations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (migrations[-1], *where, row["revision"], revision, old, new, _now()))
            self._db.execute("UPDATE evidence SET verified_hash = ? WHERE tenant_id = ? AND engram_id = ? "
                             "AND source_id = ?", (new, *where))
        # Imported candidates return to candidate: a citation check is not a promotion.
        self._db.execute("UPDATE engrams SET status = ?, revision = ?, recall_id = NULL, recall_reason = NULL, "
                         "updated_at = ? WHERE tenant_id = ? AND engram_id = ?",
                         (row["restore_status"] if row["status"] in _INACTIVE else row["status"], revision, _now(),
                          tenant, row["engram_id"]))
        return migrations


class RecallMemoryToolService:
    def __init__(self, recall_backend: RecallBackend, auth_registry: AuthRegistry, *,
                 allow_default_token: bool = True):
        self.recall_backend = recall_backend
        self.auth_registry = auth_registry
        self.allow_default_token = allow_default_token

    def _authorize(self, token, tool, tenant=None) -> BotIdentity:
        identity = self.auth_registry.authenticate(token, allow_default=self.allow_default_token)
        self.auth_registry.authorize_tool(identity, tool)
        if tenant is not None and tenant.strip() in ("", "*"):
            raise AuthorizationError("A concrete tenant is required")
        self.auth_registry.authorize_tenant(identity, tenant)
        return identity

    def _metadata(self, identity) -> dict:
        return {"bot": identity.bot_id, "backend": self.recall_backend.backend_name}

    def _stored_tenant(self, identity, tenant: str) -> str:
        """Resolve a short tenant name to the stored tenant, which may be a full URI."""
        stored = self.recall_backend.tenants()
        if tenant in stored:
            return tenant
        matches = [value for value in stored if short_name(value) == tenant]
        if len(matches) > 1:
            raise ValueError("Ambiguous tenant; use the full URI")
        if matches:
            self.auth_registry.authorize_tenant(identity, matches[0])
            return matches[0]
        return tenant

    def _engram_tenant(self, identity, engram_id: str, tenant: str | None) -> str | None:
        if tenant is not None:
            return self._stored_tenant(identity, tenant)
        owners = self.recall_backend.engram_tenants(engram_id)
        allowed = []
        for owner in owners:
            try:
                self.auth_registry.authorize_tenant(identity, owner)
            except AuthorizationError:
                continue
            allowed.append(owner)
        if owners and not allowed:
            raise AuthorizationError("Record is outside the bot's tenant or trust scope")
        if len(allowed) > 1:
            raise ValueError("Engram ID exists in several tenants; specify tenant")
        return allowed[0] if allowed else None

    def _record_check(self, identity) -> Authorize:
        return lambda record: self.auth_registry.authorize_record(identity, record)

    def recall_source(self, source_id: str, revision_hash: str, new_text: str | None = None,
                      reason: str = "retracted", tenant: str | None = None, token: str | None = None) -> dict:
        """Recall every memory grounded in or derived from a source that was revised or retracted.

        Omit new_text to retract the source. Each revision_hash is applied once per source.
        """
        identity = self._authorize(token, "recall_source", tenant)
        if tenant is None:
            if len(identity.allowed_tenants) != 1 or "*" in identity.allowed_tenants:
                raise AuthorizationError("An explicit tenant is required for this bot")
            tenant = next(iter(identity.allowed_tenants))
        if not revision_hash.strip():
            raise ValueError("revision_hash must be non-empty")
        report = self.recall_backend.recall_source(
            self._stored_tenant(identity, tenant), source_id, revision_hash, new_text=new_text, reason=reason,
            authorize=self._record_check(identity))
        if report is None:
            return {"error": "not_found", "source_id": source_id}
        return {**report, **self._metadata(identity)}

    def recall_status(self, source_id: str | None = None, recall_id: str | None = None,
                      tenant: str | None = None, token: str | None = None) -> dict:
        """List authorized recall events, recalled memories and pending re-verification counts."""
        identity = self._authorize(token, "recall_status", tenant)
        if tenant is not None:
            tenants = [self._stored_tenant(identity, tenant)]
        else:
            tenants = []
            for value in self.recall_backend.tenants():
                try:
                    self.auth_registry.authorize_tenant(identity, value)
                except AuthorizationError:
                    continue
                tenants.append(value)
        parts = [self.recall_backend.recall_status(
            value, source_id=source_id, recall_id=recall_id,
            can_access=lambda record: self.auth_registry.can_access_record(identity, record)) for value in tenants]
        events = [event for part in parts for event in part["events"]]
        return {**self._metadata(identity), "tenants": tenants, "count": len(events), "events": events,
                "recalledEngrams": [record for part in parts for record in part["recalledEngrams"]],
                "pendingReverificationCount": sum(part["pendingReverificationCount"] for part in parts)}

    def reverify(self, engram_id: str, new_source_text: str | None = None, tenant: str | None = None,
                 token: str | None = None) -> dict:
        """Re-check a memory's quotes and parents, then restore or reject it. Re-verify parents first.

        Supplied new_source_text becomes the stored text of the single source the memory cites.
        """
        identity = self._authorize(token, "reverify", tenant)
        owner = self._engram_tenant(identity, engram_id, tenant)
        result = owner and self.recall_backend.reverify(
            owner, engram_id, new_source_text=new_source_text, authorize=self._record_check(identity))
        if not result:
            return {"error": "not_found", "engram_id": engram_id}
        return {**result, **self._metadata(identity)}

    def evidence_for(self, engram_id: str, include_ancestors: bool = True, tenant: str | None = None,
                     token: str | None = None) -> dict:
        """Check a memory's quotes against the current source text and return its derivation lineage."""
        identity = self._authorize(token, "evidence_for", tenant)
        owner = self._engram_tenant(identity, engram_id, tenant)
        result = owner and self.recall_backend.evidence_for(
            owner, engram_id, include_ancestors=include_ancestors, authorize=self._record_check(identity))
        if not result:
            return {"error": "not_found", "engram_id": engram_id}
        return {**result, **self._metadata(identity)}


def bind_tool(mcp: FastMCP, stdio, explicit, name: str):
    """Bind a service method, using the service without a default token for HTTP requests."""
    @wraps(getattr(stdio, name))
    def tool(*args, **kwargs):
        # FastMCP's HTTP transports include an ASGI request in the SDK context.
        try:
            http_request = getattr(mcp.get_context().request_context, "request", None)
        except ValueError:  # Direct FastMCP.call_tool, outside a protocol request.
            http_request = None
        return getattr(explicit if http_request is not None else stdio, name)(*args, **kwargs)
    return tool


def register_recall_tools(mcp: FastMCP, service: RecallMemoryToolService) -> None:
    explicit = RecallMemoryToolService(service.recall_backend, service.auth_registry, allow_default_token=False)
    for name, read_only, idempotent in (("recall_source", False, True), ("recall_status", True, True),
                                        ("reverify", False, False), ("evidence_for", True, True)):
        mcp.add_tool(bind_tool(mcp, service, explicit, name), annotations=ToolAnnotations(
            readOnlyHint=read_only, destructiveHint=not read_only, idempotentHint=idempotent, openWorldHint=False
        ))
