[`Docs`](../README.md) / Internals / **Architecture**

# OntoLite Architecture

Agent memory and domain-knowledge workloads are rarely deep 10-hop global graph analytics problems. They are **hybrid retrieval + local 1-to-3 hop context expansion + bi-temporal truth tracking + provenance + caller-triggered hygiene**.

Running separate vector, graph, and relational databases introduces operational overhead and distributed sync bugs whenever a fact is superseded, merged, or archived. OntoLite collapses them into a single ACID SQLite file (`WAL` mode, pure Python stdlib core) **while keeping user-facing contracts backend-agnostic** so SQLite can be swapped for a scalable store later without rewriting domain code.

```text
┌─────────────────────────────────────────────────────────────────────────┐
│  Application / Agent / MCP Server / CLI / Local Web Console             │
│   ├── Console & Exporters (console.py, viz.py, export_md.py)            │
│   └── Scenarios & Staging Branches (branching.py)                       │
├─────────────────────────────────────────────────────────────────────────┤
│  Service Blueprint (service.py)                                         │
│   ├── Governed Actions (actions.py): @write/@read, preview(), policy   │
│   ├── Transaction-Aware EventBus (events.py): post-commit pub/sub       │
│   └── Passive Maintenance (maintenance.py): @every/@cron + watermarks   │
├─────────────────────────────────────────────────────────────────────────┤
│  Ontology & Query Contracts                                             │
│   ├── Schema (schema.py): @interface, @entity, @relation, prop()        │
│   ├── Composable ObjectSet & Links (resources/entities.py, links.py):   │
│   │     pivot/set-ops/with_derived/AST + typed .link.<side> handles     │
│   └── Bi-Temporal MDM & OCC: revisions, pins, certified_by, expected_rev│
├─────────────────────────────────────────────────────────────────────────┤
│  8 Pluggable Pipeline Stages (stages/ + protocols.py + tiers.py)        │
│   └── light -> balanced -> semantic -> max (YAML / TOML / JSON configs) │
├─────────────────────────────────────────────────────────────────────────┤
│  Store Boundary (protocols.Store + StoreCapabilities + StoreOps)        │
│   ├── SQLiteStore / SQLiteStoreOps (built-in Tier 0: WAL+FTS5+JSON+Views)│
│   └── Future Postgres / DuckDB / Graph Store + export/import_snapshot() │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 1. Storage Schema (`src/ontolite/db.py`)

```text
ol_source ─► ol_source_version ─► ol_chunk ──► ol_chunk_fts (FTS5)
                                      │
                                      ▼
                                 ol_evidence (per-chunk provenance + confidence)
                                      │
                   ┌──────────────────┴──────────────────┐
                   ▼                                     ▼
               ol_entity                            ol_relation (bi-temporal revisions)
      ├──► ol_entity_revision (bi-temporal history) (event_time, invalidated_at,
      ├──► ol_non_duplicate (do-not-merge locks)     invalidated_known_at, certified_by)
      ├──► ol_entity_fts (FTS5)
      ├──► ol_embedding (optional JSON cache)
      ├──► ol_preference (versioned)
      ├──► ol_decision / ol_comment / ol_merge
      └──► ol_entity_type / ol_relation_type (ontology & survivorship rules as data)
           ol_meta (watermarks, @interface definitions, implements map, action outbox)
           ol_media_blob (content-addressed zlib blobs for kb.media)
           ol_audit (tier/model escalation, survivorship & contradiction audit log)
```

### Key Storage Properties
- **SQLite 3.38+ JSON `TEXT` (`user_version=6`):** Every JSON column (`props`, `prop_meta`, `aliases`, `external_ids`, `source_times`, `survivorship`, `meta`, `vector`) is stored as `TEXT CHECK (json_valid(...))`. Older v2/v3/v4/v5 files upgrade automatically on open, backfilling revision `1` into `ol_entity_revision` and adding `ol_media_blob`.
- **Namespace-scoped views & partial indexes:**
  - Read-only temp views (`entities`, `relations`, `preferences`, `decisions`, `comments`, `sources`) isolate the opened namespace.
  - Hot JSON properties get partial expression indexes (`idx_<ns_ident>_<Type>_<field>`) and typed views (`v_<type>` for `"default"`, `v_<ns_ident>_<type>` for other namespaces, safely handling hyphenated namespaces).
  - `@interface` definitions and `implements` bindings live in `ol_meta` (`schema:interfaces`, `schema:implements`) with zero destructive DDL, propagating partial expression indexes onto concrete implementers.
- **Airtight read-only SQL sandbox:** `kb.sql()` installs a `sqlite3.Connection.set_authorizer()` policy restricting queries to `SELECT` over the opened namespace's views and safe table-valued functions (`json_each`, `json_tree`), blocking DDL, DML, `PRAGMA`, `ATTACH`, and raw `ol_*` table access.
- **Chunked `IN (...)` queries:** All batch helpers chunk ID lists (`<= 500` bind parameters) so corpora with >1,000 entities never hit `SQLITE_MAX_VARIABLE_NUMBER`.

---

## 2. Unified 4-Level Tier Ladder & Pluggable Protocols (`tiers.py`, `protocols.py`, `stages/`)

Every pipeline stage lives symmetrically under `src/ontolite/stages/`, with a typed `Protocol`, built-in cascading implementations across 4 macro levels (`light`, `balanced`, `semantic`, `max`), per-stage overrides on `ontolite.open()` or individual calls, and a hard `max_tier` ceiling (`cap_policy="raise"` or `"downgrade"`).

| Stage | Module | Protocol | Built-in Modes (Low -> High Cost) |
|---|---|---|---|
| Extraction | `stages/extract.py` | `Extractor` | `regex` -> `rules` -> `llm` (or custom / legacy `extractor`) |
| Resolution | `stages/resolve.py` | `Resolver` | `exact` -> `default` -> `fuzzy` -> `embedding` -> `llm` |
| Contradiction | `stages/contradict.py` | `ContradictionResolver` | `off` / `warn` -> `supersede` -> `llm` |
| Query Planner | `stages/plan.py` | `QueryPlanner` | `none` -> `synonyms` -> `llm_plan` / `llm_sql` |
| Seeds | `stages/seed.py` | `Seeder` | `bm25` -> `synonyms` -> `embeddings` |
| Traversal | `stages/traverse.py` | `Traverser` | `bfs` -> `ppr` |
| Reranker | `stages/rerank.py` | `Reranker` | `lexical` -> `embedding` -> `llm` |
| Answerability | `stages/answerable.py` | `AnswerabilityChecker` | `lexical` -> `llm` |

Higher tiers cascade cleanly: deterministic stages resolve easy hits first and only escalate ambiguous/gray-zone cases to embeddings or an LLM. Shared folding, stemming, BM25, RRF, and cosine helpers live in `src/ontolite/stages/_text.py`.

---

## 3. Two-Phase Prepare → Commit Writes

SQLite supports one writer at a time, so external I/O must never run while holding `BEGIN IMMEDIATE`:

1. **Prepare (outside write lock):**
   - `insert.text()` splits chunks and runs `Extractor.extract()` with catalog context.
   - `Resolver.resolve()` uses indexed SQL lookups (`external_ids`, `name_fold`, `aliases`) before bounded fuzzy/embedding/LLM escalation.
   - `ContradictionResolver.evaluate()` inspects active rivals and records `(id, revision, certified_by)` fingerprints.
2. **Commit (inside `BEGIN IMMEDIATE`):**
   - Re-verifies rival fingerprints and optional `expected_revision` optimistic-concurrency guards before mutating rows (raising `ConflictError` on concurrent drift).
   - Enforces the hard **`certified_by` lock invariant** on relations, **`pinned_by` field locks** + per-property survivorship (`src/ontolite/survivorship.py`) on entities, and **`ol_non_duplicate` split locks** across merge and resolution.
   - Atomically stamps both `invalidated_at` and `invalidated_known_at` on retired entity and relation revisions, writes per-chunk `ol_evidence`, and records `ol_audit` entries (`kb.audit.list()`).

---

## 4. Retrieval Pipeline (`query.py`, `stages/{plan,seed,traverse,rerank,answerable}.py`)

1. **Query Planning (`stages/plan.py`):** `none`, schema `synonyms`, catalog-validated `llm_plan` (subqueries + structured `type`/`domain`/`where`/`as_of`), or view-aware `llm_sql` executed inside `kb.sql()`'s read-only authorizer sandbox with safe fallback.
2. **Candidate Seeding (`stages/seed.py`):** FTS5 (`ol_entity_fts` + `ol_chunk_fts`) candidate seeding with safe fallback, BM25 + substring scoring, source-count dampening, optional `ol_embedding` JSON cache (`vector_cache=True`, refreshed on demand via `kb.maintenance.reindex_embeddings()`), RRF fusion, and deterministic tie-breaking (certified -> authority -> recency -> relevance).
3. **Graph Traversal (`stages/traverse.py`):** Batched `bfs` or pure-stdlib Personalized PageRank (`ppr`) with degree hub dampening and certification weighting.
4. **Reranking, Grounding & Context Rendering (`stages/rerank.py`, `query.py`):** `lexical`, `embedding`, or `llm` passage reranking, budgeted rendering of `SQL |`, `SOURCE |`, `GRAPH`, `PREFERENCE |`, and `DECISION |` lines, optional zero-LLM `## Ontology grounding` (`ontology_grounding=True`) from catalog descriptions/definitions/fields, and progressive `L0`/`L1`/`L2` disclosure (`detail="compact" | "summary" | "full"`) in `kb.brief()` and `kb.recall()`.
5. **Answerability (`stages/answerable.py`):** `lexical` coverage/connectivity check with optional `llm` escalation strictly on `partial` or `uncertain` reports.

---

## 5. Lifecycle Events, Governed Services, Backend Portability & Projections

- **Transaction-aware Event Bus (`events.py`):** Glob-matched events (`entity.*`, `relation.*`, `conflict.*`, `checkpoint.created`, `branch.*`, `proposal.*`, `action.*`, `media.*`, `maintenance.*`) buffer inside `Database.transaction()` and discard cleanly on `ROLLBACK`.
- **Governed Actions & Passive Maintenance (`actions.py`, `maintenance.py`, `service.py`):** `@action`, stackable `@trigger`, `@actions.write`/`@actions.read`, `actions.preview()` rolled-back dry-runs, durable SQLite outbox (`drain`/`retry`/`ack`), `AccessPolicy`/`SecurityContext`, watermarked `@maint.every`/`@maint.cron`/`@maint.on` (zero background threads), unified behind `Service`.
- **MediaSet & Pluggable Blob Storage (`resources/media.py`, `db.py` `user_version=6`):** First-class bi-temporal `kb.media` resource (`put`, `get`, `read_bytes`, `read_text`, `chunks`, `search`, `attach`, `citations`, `extract`, `gc`) and typed `MediaRef` entity properties backed by content-addressed `zlib`-compressed `ol_media_blob` (`SQLiteBlobStore`, inspired by Zerodha's Blobasaur pattern) or a pluggable `BlobStore` (`LocalBlobStore` sidecar, S3/GCS, or external URIs).
- **Backend-Portable Contracts (`protocols.py`, `storage_ops.py`):** `Store`, `StoreCapabilities`, 5-domain `StoreOps` (`SQLiteStoreOps` default), `@interface`, lazy AST `ObjectSet`, `expected_revision` OCC, and canonical `format_version: 1` JSON snapshots (`export_snapshot()` / `import_snapshot()`).
- **Local Console, Visuals, One-Way Wiki, Branching & Proposals (`console.py`, `viz.py`, `export_md.py`, `branching.py`):** Pure-stdlib local web console (with Proposals, Wiki & Media tabs), HTML/Mermaid/DOT graph exporters + Jupyter `_repr_html_()`, strictly one-way Obsidian Markdown export (`<!-- generated-by: ontolite -->`), ephemeral `kb.scenario()`, registered staging branches (`kb.branches`), and pull-request proposals (`kb.proposals` / `br.propose()`).

---

[← MCP Server & Agent Tools](../reference/mcp.md) · [Next: Architecture Decision Records →](decisions.md)
