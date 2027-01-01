# grounded-memory/mcp-server

Stage 3 (exit layer) of Grounded Organizational Memory: a shared, read-only
MCP server over Engram RDF v0.2.0. It returns memory with source provenance,
re-checks evidence quotes against the stored source text at read time, and
applies per-bot tenant and trust-level permissions. The default server does not
ingest or modify memory. The optional [Recall Memory](#recall-memory-tools)
tools change lifecycle state in a separate recall store.

Part of the [grounded-memory](https://github.com/grounded-memory) project.

## Read-only MCP tools

| Tool | Returns |
|---|---|
| `search_memories(query, token, tenant, status, limit)` | Matching memories with provenance and an evidence-check summary. |
| `get_memory(engram_id, token)` | One memory with evidence quotes, source raw events, page/line/paragraph locators when present, recorded `verificationStatus`, and live `evidenceCheck`. Also includes strength, status, `trustLevel`, and `previousVersions`. |
| `list_rejected_claims(token, tenant, reason, limit)` | Rejected claims with rejection reasons, available provenance, and live quote checks. |
| `get_procedural_memories(task_type, token, tenant, include_errors, limit)` | Learned procedures and, optionally, error-avoidance memories, with evidence. |
| `get_store_summary(token)` | Counts and tenants visible to the caller. |

A live evidence check does not overwrite the recorded verification status. A
missing source or quote is not a passing check.

## Recall Memory tools

Passing `recall_backend` to `create_mcp_server` adds four tools. Without it, the
server exposes only the read-only tools listed earlier. The CLI does not enable them.

| Tool | Effect |
|---|---|
| `recall_source(source_id, revision_hash, new_text, reason, tenant, token)` | Marks memories grounded in or derived from a source as `recalled` and queues them for re-verification. Omitting `new_text` retracts the source and records rejected claims. |
| `recall_status(source_id, recall_id, tenant, token)` | Lists recall events, recalled memories, and the pending count. |
| `reverify(engram_id, new_source_text, tenant, token)` | Restores a memory if its quotes match and its parents are active; otherwise rejects it. |
| `evidence_for(engram_id, include_ancestors, tenant, token)` | Checks quotes against the current source text and returns lineage. |

```python
from grounded_mcp_server.mcp_tools import SQLiteRecallBackend
from grounded_mcp_server.server import create_mcp_server

recall = SQLiteRecallBackend("recall.db")  # or ":memory:"
recall.put_source("tenant-a", "policy", "Refunds take 30 days.")
recall.add_engram("tenant-a", "refunds", "Refund window", evidence=[("policy", "30 days")])
create_mcp_server(recall_backend=recall).run()
```

`SQLiteRecallBackend.from_memory_store(rdf_paths, path)` copies Engram RDF into a
new recall store, using `grounded_memory_store` to load it when installed. Changes
are not written back to the RDF, so the read-only tools do not show recall state.

- Bots with `allowed_tools` of `*`, including every built-in bot, can call the
  two state-changing tools once a recall backend is enabled. Set `allowed_tools`
  to restrict them.
- `recall_source` needs an explicit `tenant` unless the bot has exactly one
  concrete tenant. It changes nothing if any affected memory is outside the
  bot's trust scope.
- A `revision_hash` is applied once per tenant and source. Use a new value when
  a source returns to earlier text.
- Re-verify parents before the memories derived from them. A memory checked while
  its parent is recalled is rejected, and can be re-verified later.
- `new_source_text` replaces the stored source text. Other memories citing that
  source are not recalled, but their live checks use the new text.
- A passing quote check shows that the quote is present, not that it supports the
  memory's claim.

## Per-bot permissions

| Bot | Allowed tenants | Allowed `eng:trustLevel` | Token environment variable |
|---|---|---|---|
| `book-bot` | `mvp-samples`, `tenant-book-pipeline-syn` | `operatorData`, `reviewedData` | `GROUNDED_MCP_TOKEN_BOOK_BOT` |
| `question-writing-bot` | `mvp-samples`, `tenant-question-review-syn` | `operatorData`, `reviewedData` | `GROUNDED_MCP_TOKEN_QUESTION_WRITING_BOT` |
| `review-bot` | `mvp-samples`, `tenant-book-pipeline-syn`, `tenant-question-review-syn` | `operatorData`, `reviewedData` | `GROUNDED_MCP_TOKEN_REVIEW_BOT` |
| `dev-agent` | `*` (all tenants) | `operatorData`, `reviewedData`, `untrustedData` | `GROUNDED_MCP_TOKEN_DEV_AGENT` |

- `GROUNDED_MCP_BOT_TOKENS_JSON`: optional JSON object mapping tokens to bot
  policy objects (`bot_id`, with optional `display_name`, `allowed_tenants`,
  `allowed_trust_levels`, and `allowed_tools`).
- `GROUNDED_MCP_DEFAULT_TOKEN`: optional fallback when a stdio tool call
  omits `token`. Set it to the configured token for a single-bot client;
  leave it unset on a shared server so each bot supplies its own token.

Never commit real tokens or share client configs containing them. Private book
records must never be exposed to external AI. Use only the bundled synthetic
samples with external AI clients, and do not give those clients the wildcard
`dev-agent` identity.

## Backends

| `GROUNDED_MCP_BACKEND` | Data source |
|---|---|
| `rdflib` (default) | Offline, in-memory graph loaded from bundled Turtle sample outputs from `extractor` and `process-miner`. |
| `trustgraph` | Read-only SPARQL against an existing TrustGraph 3.2.5 collection. |

For `trustgraph`, set `TRUSTGRAPH_URL` to the server URL and
`TRUSTGRAPH_COLLECTION` to the collection name. If TrustGraph requires
credentials, set `TRUSTGRAPH_TOKEN` in the environment. It is separate from
MCP bot tokens and should have read-only access to that collection.

## Offline quickstart

With Python 3.10 or newer, from this checkout:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m pytest -v
```

### Claude Desktop or Cursor

Add a server entry under `mcpServers`. Replace the executable path with the
absolute path in your checkout and replace both placeholders with the same
locally configured token. This starts a server for `book-bot` only.

```json
{
  "mcpServers": {
    "grounded-memory": {
      "command": "/absolute/path/to/mcp-server/.venv/bin/grounded-mcp-server",
      "args": ["--transport", "stdio"],
      "env": {
        "GROUNDED_MCP_BACKEND": "rdflib",
        "GROUNDED_MCP_TOKEN_BOOK_BOT": "REPLACE_WITH_BOOK_BOT_TOKEN",
        "GROUNDED_MCP_DEFAULT_TOKEN": "REPLACE_WITH_BOOK_BOT_TOKEN"
      }
    }
  }
}
```

### Generic stdio client

Use the same executable and environment settings in your client's stdio
transport configuration. This example omits the default token; pass the
configured book-bot token as the `token` argument on each tool call.

```json
{
  "command": "/absolute/path/to/mcp-server/.venv/bin/python",
  "args": ["-m", "grounded_mcp_server", "--transport", "stdio"],
  "env": {
    "GROUNDED_MCP_BACKEND": "rdflib",
    "GROUNDED_MCP_TOKEN_BOOK_BOT": "REPLACE_WITH_BOOK_BOT_TOKEN"
  }
}
```

## Live TrustGraph parity check

Use an existing TrustGraph 3.2.5 collection preloaded with exactly the triples
in the Turtle files passed to the script. The script does not load or change
anything in TrustGraph. Set `TRUSTGRAPH_TOKEN` in the environment if needed.

```sh
python -m pip install -e '.[trustgraph]'
python scripts/live_trustgraph_check.py \
  --trustgraph-url http://localhost:8888/ \
  --collection grounded-mvp \
  --rdf-files examples/rdf/sample-contracts.ttl \
              examples/rdf/sample-noori.ttl \
              examples/rdf/sample-lecture.ttl \
  --out parity.json
```

`--cli-binary` defaults to `tg-invoke-sparql-query`. The JSON report is printed
on stdout and optionally saved to `--out`. Exit status `0` means the backends
agree on counts, matched memory IDs, and quote-check results; a mismatch or
failed check exits nonzero. Agreement does not mean every quote passed. The
report contains memory IDs; keep it local if the collection is private.

## Licenses

| Component | License |
|---|---|
| This package | Apache-2.0 |
| `mcp` (official Model Context Protocol Python SDK) | MIT |
| `rdflib` | BSD-3-Clause |

See `LICENSE` and `NOTICE` for terms and attribution.
