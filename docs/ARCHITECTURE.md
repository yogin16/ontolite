# OntoLite Architecture

> **Doc Map:** [`README.md`](../README.md) (SDK Reference) · [`DEVELOPER_GUIDE.md`](DEVELOPER_GUIDE.md) (How to Build on OntoLite) · [`MODELING_GUIDELINES.md`](MODELING_GUIDELINES.md) (Schema & Ledger Standards) · [`RESEARCH.md`](RESEARCH.md) (Ecosystem Comparison) · [`DECISIONS.md`](DECISIONS.md) (ADRs) · [`ROADMAP.md`](ROADMAP.md)

## 1. Core Premise & Layered Contract Architecture

Agent memory and domain-knowledge workloads are rarely deep 10-hop global graph analytics problems. They are **hybrid retrieval + local 1-to-3 hop context expansion + bi-temporal truth tracking + provenance + caller-triggered hygiene**.

Running separate vector, graph, and relational databases introduces operational overhead and distributed sync bugs whenever a fact is superseded, merged, or archived. OntoLite collapses them into a single ACID SQLite file (`WAL` mode, pure Python stdlib core) **while keeping user-facing contracts backend-agnostic** so SQLite can be swapped for a scalable store later without rewriting domain code.

```text
┌─────────────────────────────────────────────────────────────────────────┐
│  Application / Agent / MCP Server / CLI                                 │
├─────────────────────────────────────────────────────────────────────────┤
│  Service Blueprint (service.py)                                         │
│   ├── Governed Ops (ops.py): @write/@read, preview(), AccessPolicy      │
│   ├── Transaction-Aware EventBus (events.py): post-commit pub/sub       │
│   └── Passive Maintenance (maintenance.py): @every/@cron + watermarks   │
├─────────────────────────────────────────────────────────────────────────┤
│  Ontology & Query Contracts                                             │
│   ├── Schema (schema.py): @interface, @entity, @relation, prop()        │
│   ├── Composable ObjectSet (resources/entities.py): pivot/set-ops/AST   │
│   └── Bi-Temporal MDM & OCC: revisions, pins, certified_by, expected_rev│
├─────────────────────────────────────────────────────────────────────────┤
│  8 Pluggable Pipeline Stages (stages/ + protocols.py + tiers.py)        │
│   └── light -> balanced -> semantic -> max (YAML / TOML / JSON configs) │
├─────────────────────────────────────────────────────────────────────────┤
│  Store Boundary (protocols.Store + StoreCapabilities)                   │
│   ├── SQLiteStore (built-in Tier 0: WAL + FTS5 + JSON + Views)          │
│   └── Future Postgres / DuckDB / Graph Store + export/import_snapshot() │
└─────────────────────────────────────────────────────────────────────────┘
```

## 2. Storage Schema (`src/ontolite/db.py`)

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
           ol_meta (watermarks, @interface definitions, implements map)
           ol_audit (tier/model escalation, survivorship & contradiction audit log)
```

### Key Storage Properties
- **SQLite 3.38+ JSON `TEXT` (`user_version=5`):** Every JSON column (`props`, `prop_meta`, `aliases`, `external_ids`, `source_times`, `survivorship`, `meta`, `vector`) is stored as `TEXT CHECK (json_valid(...))`. Older v2/v3/v4 files upgrade automatically on open and backfill revision `1` into `ol_entity_revision`.
- **Namespace-scoped views & partial indexes:**
  - Read-only temp views (`entities`, `relations`, `preferences`, `decisions`, `comments`, `sources`) isolate the opened namespace.
  - Hot JSON properties get partial expression indexes (`idx_<ns_ident>_<Type>_<field>`) and typed views (`v_<type>` for `"default"`, `v_<ns_ident>_<type>` for other namespaces, safely handling hyphenated namespaces).
  - `@interface` definitions and `implements` bindings live in `ol_meta` (`schema:interfaces`, `schema:implements`) with zero destructive DDL, propagating partial expression indexes onto concrete implementers.
- **Airtight read-only SQL sandbox:** `kb.sql()` installs a `sqlite3.Connection.set_authorizer()` policy restricting queries to `SELECT` over the opened namespace's views and safe table-valued functions (`json_each`, `json_tree`), blocking DDL, DML, `PRAGMA`, `ATTACH`, and raw `ol_*` table access.
- **Chunked `IN (...)` queries:** All batch helpers chunk ID lists (`<= 500` bind parameters) so corpora with >1,000 entities never hit `SQLITE_MAX_VARIABLE_NUMBER`.

## 3. Unified 4-Level Tier Ladder & Pluggable Protocols (`src/ontolite/tiers.py`, `src/ontolite/protocols.py`, `src/ontolite/stages/`)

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

## 4. Two-Phase Prepare -> Commit Writes (`src/ontolite/kb.py`, `src/ontolite/resources/`, `src/ontolite/stages/{extract,resolve,contradict}.py`)

`KB` exposes modular resources under `src/ontolite/resources/` (`insert.py`, `entities.py`, `relations.py`, `records.py`, `admin.py`) over shared internal DB/graph primitives in `src/ontolite/kb.py`.

SQLite supports one writer at a time, so external I/O must never run while holding `BEGIN IMMEDIATE`:

1. **Prepare (outside write lock):**
   - `insert.text()` splits chunks and runs `Extractor.extract()` with catalog context.
   - `Resolver.resolve()` uses indexed SQL lookups (`external_ids`, `name_fold`, `aliases`) before bounded fuzzy/embedding/LLM escalation.
   - `ContradictionResolver.evaluate()` inspects active rivals and records `(id, revision, certified_by)` fingerprints.
2. **Commit (inside `BEGIN IMMEDIATE`):**
   - Re-verifies rival fingerprints and optional `expected_revision` optimistic-concurrency guards before mutating rows (raising `ConflictError` on concurrent drift).
   - Enforces the hard **`certified_by` lock invariant** on relations, **`pinned_by` field locks** + per-property survivorship (`src/ontolite/survivorship.py`) on entities, and **`ol_non_duplicate` split locks** across merge and resolution.
   - Atomically stamps both `invalidated_at` and `invalidated_known_at` on retired entity and relation revisions, writes per-chunk `ol_evidence`, and records `ol_audit` entries (`kb.audit.list()`).

## 5. Retrieval Pipeline (`src/ontolite/query.py`, `src/ontolite/stages/{plan,seed,traverse,rerank,answerable}.py`)

1. **Query Planning (`stages/plan.py`):** `none`, schema `synonyms`, catalog-validated `llm_plan` (subqueries + structured `type`/`domain`/`where`/`as_of`), or view-aware `llm_sql` executed inside `kb.sql()`'s read-only authorizer sandbox with safe fallback.
2. **Candidate Seeding (`stages/seed.py`):** FTS5 (`ol_entity_fts` + `ol_chunk_fts`) candidate seeding with safe fallback, BM25 + substring scoring, source-count dampening, optional `ol_embedding` JSON cache (`vector_cache=True`, refreshed on demand via `kb.maintenance.reindex_embeddings()`), RRF fusion, and deterministic tie-breaking (certified -> authority -> recency -> relevance).
3. **Graph Traversal (`stages/traverse.py`):** Batched `bfs` or pure-stdlib Personalized PageRank (`ppr`) with degree hub dampening and certification weighting.
4. **Reranking & Context Rendering (`stages/rerank.py`, `query.py`):** `lexical`, `embedding`, or `llm` passage reranking, then budgeted rendering of `SQL |`, `SOURCE |`, `GRAPH`, `PREFERENCE |`, and `DECISION |` lines.
5. **Answerability (`stages/answerable.py`):** `lexical` coverage/connectivity check with optional `llm` escalation strictly on `partial` or `uncertain` reports.

## 6. Lifecycle Events, Governed Operations, Passive Schedules & `Service`

`ontolite.open()` spawns zero background threads. Beyond the low-level primitives in `src/ontolite/hygiene.py`, OntoLite provides four composable contracts for service implementers:

- **Transaction-aware Event Bus (`src/ontolite/events.py`, `kb.events` / `kb.on`):** Emits structured `Event` records (`entity.*`, `relation.*`, `conflict.*`, `checkpoint.created`, `op.*`, `maintenance.*`) with glob pattern subscriptions. Events inside `Database.transaction()` buffer until outermost `COMMIT` and discard cleanly on `ROLLBACK`.
- **Governed Operations (`src/ontolite/ops.py`):** `@ops.write` and `@ops.read` add atomic `kb.batch()` wrapping, structured `ol_audit` logging, `idempotency_key` deduplication, actor checks, `reads`/`writes` lineage metadata, pre-flight `validator` hooks, `AccessPolicy`/`SecurityContext` enforcement, `ops.preview()` transactional dry-run rollback (`OpPreview`), zero-import Pydantic v2 input duck-typing (`model_validate` + `model_json_schema`), and `ops.register_tools(registry, read_only=True)` MCP export.
- **Passive Maintenance (`src/ontolite/maintenance.py` & `src/ontolite/hygiene.py`):** `Maintenance(defaults=True)`, `@maint.every(...)`, `@maint.cron(...)` (5-field UTC cron), and `@maint.on(...)` reactive handlers run only when triggered by cron, Temporal, or Kubernetes CronJobs (`maint.due(kb)` / `maint.run(kb, only_due=True, dry_run=...)`), tracking `maintenance:last_run:<task>` watermarks in `kb.meta` only on live runs.
- **Unified Service Blueprint (`src/ontolite/service.py`):** `Service(...)` composes `Schema`, materialized SQL `views`, event hooks, `Ops`, `Maintenance`, and MCP `ToolRegistry` behind `svc.open(...)` and `svc.open_from_config(...)`.

## 7. Backend-Portable Contracts & Migration Boundary

OntoLite keeps the Tier 0 embedded store lightweight today while exposing backend-independent contracts so future multi-writer or distributed backends (Postgres, DuckDB, Lakehouse, Graph DB) can drop in without breaking domain code:

- **`Store` & `StoreCapabilities` (`protocols.py`):** `SQLiteStore` implements `Store.connect(namespace)` and declares `StoreCapabilities` (`transactions`, `bitemporal`, `fts`, `sql_views`, `vector_index`, `multi_writer`, `optimistic_concurrency`, `single_file`). `ontolite.open()` and `Service.open()` accept any `Store` and expose `kb.store` / `kb.capabilities`.
- **Structural `@interface` Polymorphism (`schema.py`):** Shared traits with `extends` inheritance allow polymorphic queries (`kb.entities.implementing("Expirable")`) and polymorphic relation endpoints without leaking backend schema details.
- **Composable Lazy `ObjectSet` (`resources/entities.py`):** `_EntitySet` builds an immutable, JSON-serializable query AST (`.where()`, `.domain()`, `.pivot(..., as_of=, known_at=)`, `.union()`, `.intersect()`, `.subtract()`, `.to_spec()`) rather than tying callers to SQLite SQL strings.
- **Optimistic Concurrency Control (`expected_revision`):** Both `kb.entities.update()` and `kb.relations.update()` accept `expected_revision`, raising `ConflictError(code="revision_conflict")` on concurrent drift.
- **Canonical Logical Snapshots (`kb.export_snapshot()` / `kb.import_snapshot()`):** Versioned (`format_version: 1`) JSON interchange capturing schema, interfaces, bi-temporal entity/relation history, pins, certifications, survivorship metadata, and `NonDuplicate` locks independently of SQLite storage layout.

## 8. Multi-Format Configuration (`src/ontolite/_config.py`, `src/ontolite/tiers.py`)

`TierConfig.from_file()`, `ontolite.open_from_config()`, `Service.open_from_config()`, and CLI `--config <file> --profile <name>` all accept explicit `.yaml` / `.yml`, `.toml` (Python 3.11+ stdlib `tomllib`), or `.json` files with named `profiles` and `${ENV_VAR:-default}` interpolation. YAML parsing works with zero third-party dependencies via a pure-stdlib config parser and automatically delegates to `PyYAML` when `ontolite[yaml]` is installed.
