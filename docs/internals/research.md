[`Docs`](../README.md) / Internals / **Ecosystem Research**

# Ecosystem Research, Fact-Checked Matrix & Strategic Positioning

Primary-source research across SQLite primitives, enterprise ontology platforms, temporal knowledge graph SDKs, GraphView OGM libraries, and native graph/document databases (verified December 2026) — followed by the concrete architectural decisions OntoLite adopts, defers, or explicitly rejects to protect its lite core.

---

## 1. Core SQLite Primitives Used
- **Recursive CTEs (`WITH RECURSIVE`):** Official SQLite support for tree and graph traversals with cycle detection ([SQLite WITH Clause Docs](https://www.sqlite.org/lang_with.html)).
- **Full-Text Search (`FTS5`):** Built-in BM25 lexical ranking virtual tables ([SQLite FTS5 Extension](https://sqlite.org/fts5.html)).
- **JSON Functions & JSONB:** Built-in `json_extract`, `json_each`, `json_valid`, and `->`/`->>` since SQLite 3.38; binary `JSONB` since 3.45 ([SQLite JSON Functions](https://www.sqlite.org/json1.html)).
- **Partial & Expression Indexes:** Indexing JSON paths selectively per node `kind` without table rewrites ([SQLite Indexes On Expressions](https://www.sqlite.org/expridx.html), [SQLite Partial Indexes](https://www.sqlite.org/partialindex.html)).
- **Embedded Vector Search:** [sqlite-vec](https://github.com/asg017/sqlite-vec) provides optional pure-C `vec0` vector search virtual tables inside the same `.db` file.

---

## 2. Primary-Source Prior Art

### Palantir Foundry Ontology & OSDK
- **Sources:** [Palantir OSDK Overview](https://www.palantir.com/docs/foundry/ontology-sdk/overview), [OSDK Concepts](https://palantir.github.io/osdk-ts/concepts/ontology), [OSDK Actions (`$validateOnly` / `$returnEdits`)](https://palantir.github.io/osdk-ts/sdk/actions), [`foundry-platform-python` ObjectSet](https://github.com/palantir/foundry-platform-python/blob/develop/docs/v2/Ontologies/models/ObjectSet.md).
- **Design choices:**
  - Managed enterprise platform (**Object Storage V2** for strong read-after-write consistency; no embedded/local mode).
  - **Object Types, Link Types (`ONE`/`MANY`), `InterfaceType`, and `InterfaceLinkType`** for polymorphic traits and links across object types.
  - **Lazy Discriminated-Union `ObjectSet`:** Composes `base`, `interfaceBase`, `filter`, `searchAround` / `pivotTo`, `union`, `intersect`, `subtract`, `nearestNeighbors`, `withProperties`, and `aggregate` without exposing backend SQL.
  - **Governed `ActionType`:** Supports `applyAction(params, { $validateOnly: true })` (non-throwing `VALID`/`INVALID` pre-flight check) and `{ $returnEdits: true }`, plus `MANDATORY`/`CBAC` security markings.
  - **History model:** Opt-in transaction-time `editsHistory` audit log per object type (`editsHistoryConfig`) plus `TimeSeriesProperty` for numeric/sensor series — not general-purpose bi-temporal (`as_of` + `known_at`) graph edges. MDM/survivorship runs upstream in Foundry Data Pipelines rather than inside OSDK writes.

### SelfGraph (`hydra-db/selfgraph`, v0.2.2)
- **Sources:** [hydra-db/selfgraph](https://github.com/hydra-db/selfgraph), [Releases](https://github.com/hydra-db/selfgraph/releases), [docs/resources.md](https://github.com/hydra-db/selfgraph/blob/main/docs/resources.md), [PR #487](https://github.com/hydra-db/selfgraph/pull/487), [Issue #338](https://github.com/hydra-db/selfgraph/issues/338).
- **Design choices:**
  - Async Python & TypeScript SDKs behind one API over **Neo4j, Memgraph/Bolt Cypher, FalkorDB, HydraDB, and embedded Kuzu**.
  - **Bi-temporal relation/preference/decision history** (`as_of` valid time + `known_at` system time + known-time `diff(since, until)`), non-destructive `supersede` retirement, endpoint re-settling on delete/unmerge/uncertify, and `certified` protection.
  - **3-level tier ladder** (`light`, `balanced`, `max` + `max_tier`), ontology types/synonyms/definitions, and LLM-free `check_answerable()`.
  - **Notable gaps vs. OntoLite:** No per-field entity survivorship (`source_priority`, `most_recent_source_time`, `union`), no field pinning (`pin`/`unpin`), no bi-temporal entity field revision history, no `@interface` polymorphism, no composable `ObjectSet`, no governed `Service`/`Actions`/`preview()`, and requires external graph DB drivers (not pure-stdlib single-file SQLite).

### Graphiti / Zep (`getzep/graphiti`, v0.32.1)
- **Sources:** [getzep/graphiti](https://github.com/getzep/graphiti), [v0.32.1 Release (Kuzu removal, Relate driver)](https://github.com/getzep/graphiti/releases/tag/v0.32.1), [Driver Operations Refactor (#1235)](https://github.com/getzep/graphiti/commit/5bca426cd179fe88510b75aa9255a5c0835e1c3e).
- **Design choices:**
  - Temporal context graph over a **single graph DB**: **Neo4j, FalkorDB (including embedded FalkorDBLite on Python 3.12+), Amazon Neptune (+ OpenSearch Serverless for FTS), or Relate** (*Kuzu driver was removed in v0.32.0*).
  - **Clean driver-ops decomposition:** Each backend driver implements 11 focused operation classes (`entity_node_ops`, `episode_node_ops`, `entity_edge_ops`, `search_ops`, etc.).
  - **Bi-temporal edges over immutable Episodes:** Edges track `valid_at`, `invalid_at`, `created_at`, and `expired_at`; entities carry evolving summaries; custom entity/edge types use Pydantic models.
  - **Notable gaps vs. OntoLite:** Ingestion is LLM-centric (no deterministic zero-LLM Tier 0), no per-field MDM survivorship, no field pinning or `certified_by` human locks, no reversible `merge`/`unmerge`, and no governed `Actions`/dry-run preview (enterprise tenancy & access control live in hosted Zep).

### Cognee (`topoteretes/cognee` v1.6.11 & `cognee-rs`)
- **Sources:** [Cognee Changelog](https://docs.cognee.ai/changelog), [DataPoints](https://docs.cognee.ai/core-concepts/building-blocks/datapoints), [Rust Custom Graph Schema](https://docs.cognee.ai/rust/guides/custom-graph-schema), [Dataset Schema PATCH](https://docs.cognee.ai/cognee-cloud/functionality/configuration-and-ontologies).
- **Design choices:**
  - **Two runtimes:** Python SDK over **tri-store adapters** (relational SQLite/Postgres + graph Kuzu/LadybugDB/Neo4j/Neptune + vector LanceDB/pgvector/Qdrant) **plus** the **Cognee Rust Engine (`cognee-rs`)**, an embedded single-binary memory engine (~350 ms cold start) with Python/TS/C/Java bindings.
  - **v1.0 High-Level API + ECL Pipelines:** `remember()`, `recall()`, `improve()`, `forget()` over composable Extract -> Cognify -> Load `Task`s.
  - **Portable Schema Evolution (`v1.6.7`–`v1.6.9`):** Moved beyond Python-only Pydantic `DataPoint` classes by compiling plain `BaseModel`s or a language-neutral `GraphSchemaSpec` into a self-contained **JSON Schema (`graph_schema`)** with `$defs` and policy metadata (`identity_fields`, `index_fields`); added atomic `PATCH /datasets/{id}/schema` (upserts + referentially checked removals) and optional `ontology_uri` for RDF/OWL IRI grounding.
  - **Notable gaps vs. OntoLite:** Evolving graph rather than full bi-temporal (`as_of` + `known_at`) history, LLM-centric ingestion (no zero-LLM deterministic Tier 0), no per-field survivorship (`source_priority`), no field pins / `certified_by` locks, no reversible `merge`/`unmerge`, and no OCC.

### TypeDB 3.x (`typedb/typedb`, v3.14.1)
- **Sources:** [TypeDB Schema Modeling](https://typedb.com/docs/guides/schema-modeling/), [Entities, Relations, Attributes](https://typedb.com/docs/core-concepts/typeql/entities-relations-attributes/), [TypeDB 3 Architecture](https://infokontak.com/en/TypeDB).
- **Design choices:**
  - Rust-rewritten distributed ACID graph DB (**RocksDB + gRPC + Raft**) implementing the Polymorphic Entity-Relation-Attribute (PERA) model: single inheritance (`sub`) + role/attribute interfaces (`plays`/`owns`), first-class n-ary relations, recursive Datalog-like functions, TypeQL pipelines, and TypeDB MCP Server.
  - **Notable gaps vs. OntoLite:** No native bi-temporal time-travel, no unstructured text/vector/FTS retrieval, no SQL/Parquet interop, no MDM survivorship or entity resolution, and requires running a server process.

### TerminusDB (`terminusdb/terminusdb`)
- **Sources:** [TerminusDB Document Model](https://terminusdb.com/docs/documents-explanation/), [Immutability & Concurrency](https://terminusdb.com/docs/immutability-and-concurrency/).
- **Design choices:**
  - Rust + Prolog native graph engine storing **immutable append-only delta layers** exposed as schema-validated JSON-LD documents, subdocuments, and `@shared` documents, queried via WOQL and GraphQL.
  - **Git-like branching & transaction-time history** (commit/branch time travel & undo) plus **Optimistic Concurrency Control (OCC)** with commit-time conflict detection and retry.
  - **Notable gaps vs. OntoLite:** Transaction-time branching (no native valid-time `as_of` edge invalidation), no hybrid text/vector retrieval or LLM extraction, and no MDM entity resolution or survivorship.

### Lightweight SQLite Graph & Memory Projects
- **[simple-graph](https://github.com/dpapathanasiou/simple-graph):** Minimal nodes-and-edges graph in SQLite using JSON and CTEs.
- **[GraphQLite](https://github.com/colliery-io/graphqlite) & [agentflare-ai/sqlite-graph](https://github.com/agentflare-ai/sqlite-graph):** Loadable C extensions bringing Cypher syntax into SQLite.
- **[CortexDB](https://github.com/liliang-cn/cortexdb), [mem-c](https://github.com/yc111233/mem-c), [graph-memory](https://github.com/divyanshailani/graph-memory), [sqlite-memory](https://github.com/sqliteai/sqlite-memory):** Local-first SQLite agent memories combining graphs, temporal edges, and hybrid retrieval.

---

## 3. Fact-Checked Capability Matrix

| Concept / Contract | Palantir OSDK | SelfGraph (v0.2.2) | Graphiti / Zep (v0.32.1) | Cognee (v1.6.11 & `cognee-rs`) | TypeDB 3 (`v3.14`) | TerminusDB (`v12.0`) | **OntoLite (v0.3)** |
|---|---|---|---|---|---|---|---|
| **Runtime & Deployment** | Managed cloud platform (Object Storage V2) | Async SDK + external graph DB (or embedded Kuzu) | Async SDK + external graph DB (or FalkorDBLite Py3.12+) | Python tri-store SDK **or** single-binary `cognee-rs` (~350 ms start) | Client-server (Rust + RocksDB + gRPC + Raft) | Client-server (Rust + Prolog delta layers) | **Pure-stdlib embedded library (`dependencies=[]`, single SQLite file, zero threads)** |
| **Backend Abstraction** | Managed Foundry | Pluggable graph `Store` (Neo4j, Memgraph, FalkorDB, HydraDB, Kuzu) | Pluggable `GraphDriver` with 11 op classes (Neo4j, FalkorDB, Neptune+AOSS, Relate; *Kuzu removed*) | Pluggable relational + graph + vector adapters (SQLite/PG, Ladybug/Neo4j/Neptune, LanceDB/pgvector) | Native RocksDB only | Native delta-layer store only | **Pluggable `Store` + `StoreCapabilities` + 5-domain `StoreOps` repository facade (`SQLiteStoreOps` default; ready for v0.4 Postgres/DuckDB)** |
| **Schema & Polymorphism** | Object Types, Link Types, `InterfaceType`, `InterfaceLinkType` | Types, aliases, synonyms, certified definitions | Custom Pydantic entity & edge models | Pydantic `DataPoint` **or** portable JSON Schema (`graph_schema` / `GraphSchemaSpec`, `identity_fields`, `PATCH` schema) + `ontology_uri` / OWL | `sub` inheritance + `plays`/`owns` interfaces + n-ary relations + `@values`/`@range` constraints | Schema-validated JSON-LD classes, subdocuments, `@shared`, weakening/strengthening migrations | **Plain classes, `@dataclass`, or zero-import Pydantic v2; `@entity(identity_fields=...)`, `prop(identity=True, enum/min/max/pattern)`, `@relation(cardinality=...)`, `@interface`, atomic `kb.schema.patch(..., check_existing_data=...)`, & Draft 2020-12 `to_json_schema()`/`from_json_schema()`** |
| **Query & Composable API** | Lazy `ObjectSet` (`where`, `pivotTo`, `withProperties`, `union`/`intersect`/`subtract`, `aggregate`, `nearestNeighbors`) | Hybrid retrieval (`retrieve`, `check_answerable`) + Cypher | Hybrid BM25 + vector + BFS search over edges/nodes | `recall()` auto-router + `SearchType` (graph/RAG/Cypher/temporal) + zero-LLM ontology grounding | TypeQL declarative pipelines + Datalog functions | WOQL + GraphQL + Document API | **Lazy `_EntitySet` (`where`, bi-temporal `pivot`, `with_derived`, set algebra, `implementing`, `.link.<side>`, `to_spec()`) + tiered `retrieve(ontology_grounding=...)` + progressive `detail="compact\|summary\|full"` + authorizer-sandboxed `kb.sql()`** |
| **Bi-Temporal History** | Opt-in transaction-time `editsHistory` + `TimeSeriesProperty` (not bi-temporal graph edges) | Full bi-temporal (`as_of` + `known_at` + `diff`) + arrival-order-independent `supersede` + endpoint re-settling | Bi-temporal edges (`valid_at`/`invalid_at` + `created_at`/`expired_at`) over immutable Episodes | Evolving graph (`improve()` rewrites with provenance; dated events in temporal mode, not full bi-temporal) | None built-in (model `valid_from`/`valid_to` manually) | Transaction-time only (Git-like branch/commit history & undo) | **Full bi-temporal entities & relations (`as_of`, `known_at`, `versions`, `diff`) + arrival-order-independent `supersede` + non-destructive endpoint re-settling on delete/uncertify/time-shift/unmerge + hard `certified_by` & `pinned_by` locks** |
| **Zero-LLM Offline Mode** | N/A (structured platform) | **Yes** (`light`/`balanced` default, `max_tier` cap) | No (LLM required for episode extraction/dedup) | No (LLM required for `cognify` extraction) | **Yes** (deterministic DB) | **Yes** (deterministic DB) | **Yes** (`light`/`balanced` pure-stdlib deterministic default + `max_tier` ceiling) |
| **Entity Resolution, Survivorship & MDM** | Upstream Foundry Data Pipelines (not in OSDK writes) | Tiered resolution + reversible `merge`/`unmerge` + endpoint re-settling; *no field survivorship/pins* | LLM entity/edge dedup & contradiction invalidation; *no field survivorship/pins/unmerge* | Extraction dedup + `identity_fields`; *no field survivorship/pins/unmerge* | Schema constraints only | Document IDs & schema constraints only | **Tiered resolution (`exact`->`llm`), `candidates()`, per-field `prop(survivorship=...)` + `source_priority()`, field pinning, reversible `merge`/`unmerge`, `NonDuplicate` locks** |
| **Concurrency Safety** | Server-side atomic Actions | Backend DB transactions | Backend DB transactions | Per-task idempotency | ACID parallel transactions | **OCC with commit-time conflict detection & retry** | **2-phase prepare -> commit + rival fingerprints + `expected_revision` OCC (`ConflictError`)** |
| **Scenarios & Staging Branches** | Cloud Foundry Scenarios (what-if overlays & rebase) | None | None | None | None | Full Git-like persistent branch/commit DAG | **Ephemeral `kb.scenario()` what-if clones + revision-manifest `kb.branch()` → `diff_branch()` → lock-safe atomic `promote(on_conflict=...)`** |
| **Governed Actions & Events** | `ActionType` (`$validateOnly`, `$returnEdits`, action lineage, markings, webhooks) | Direct SDK/CLI/MCP calls | Episode ingestion API | Composable ECL `Task` pipelines | Transactional queries | Branch commits | **`Service` / `Actions` (`@write`/`@read`, `reads`/`writes`, `validator`, `actions.preview()` rolled-back dry-run, `AccessPolicy`/`SecurityContext`, post-commit `EventBus`)** |
| **Maintenance & Auto-Ontology** | Foundry Pipelines & Ontology Manager UI (manual schema authoring) | Caller-triggered hygiene (`decay`, `prune`, `duplicates`); manual catalog | LLM community summaries; manual Pydantic models | Gated `improve()` + cloud **Auto-Ontology** ($99/mo LLM taxonomy inference & chat editor) | Manual TypeQL `redefine` migrations; no auto-induction | Manual schema commits (`weakening`/`strengthening` checks); no auto-induction | **Passive caller-triggered `Maintenance` (`@every`/`@cron`/`@on`, `decay`/`prune`/`expire`/`overdue`/`orphans`/`conflict_digest`, zero threads) + tiered Auto-Ontology (`propose_patch()`/`apply_proposal()`/`propose_schema()` — Tier-0 offline induction + opt-in LLM `instruction`, `weakening`/`strengthening` gating & `dry_run` preview)** |
| **Local Console, Visual & Wiki Export** | Managed Foundry apps (Object Explorer, Vertex) | External DB UIs (Neo4j Browser / Memgraph Lab) | Zep Cloud / Neo4j Browser | Cognee UI / cloud studio | TypeDB Studio | TerminusDB Dashboard | **Zero-dep `ontolite console` (SVG ontology & instance graph explorer, chronology rug-plot, inspector drawer, sandboxed SQL) + offline `export-graph` (`html`/`mermaid`/`dot`), Jupyter `_repr_html_()`, & one-way Obsidian `export-wiki`** |
| **Config & Migration Portability** | Foundry exports / pipelines | Settings + per-store backends | Graph DB dumps | Per-store backups / dataset APIs | Data export | Git-like branch push/pull | **Multi-format `ontolite.yaml`/`.toml`/`.json` profiles + canonical `kb.export_snapshot()` / `kb.import_snapshot()` (`format_version: 1`)** |

---

## 4. 2025–2026 Competitive Evolution Analysis & Strategic Architecture Decisions

| System | Key 2025–2026 Evolutions | OntoLite Verdict |
|---|---|---|
| **Palantir Foundry OSDK (`@osdk/client@2.88`)** | Query-time derived properties (`withProperties`) over links/aggregates; interface-scoped actions; interface-rooted `pivotTo`; scenario rebase; MediaSet & `MediaReference` properties. | **Adopted:** `@interface`, lazy `ObjectSet`, `with_derived(...)`, `actions.preview()` (`$validateOnly`), `AccessPolicy`, ephemeral `kb.scenario()`, `kb.media` MediaSet & `MediaRef` properties. **Rejected:** WebSocket reactive subscriptions / cloud-only scenario servers. |
| **SelfGraph (`v0.2.2`, PR `#487`, `#511`)** | Arrival-order-independent `supersede` history; non-destructive endpoint re-settling on `delete`, `uncertify`, `event_time` shift, and `unmerge`; known-time `diff(since, until)`. | **Adopted:** Arrival-order-independent `supersede`, deterministic `(event_time, id)` tie-breaking, and `settle_relation_endpoints()` preserving `known_at` immutability. |
| **Graphiti / Zep (`v0.29`–`v0.32.1`)** | 11-class driver-ops boundary (`#1235`); Kuzu driver removed (`#2151`); strict `group_id` isolation (`#2178`); combined node+edge LLM extraction. | **Adopted:** 5-domain `StoreOps` / `SQLiteStoreOps` repository boundary (`src/ontolite/storage_ops.py`); strict `namespace` isolation. **Rejected:** LLM-mandatory writes and external graph daemon sprawl in core. |
| **Cognee (`v1.6.5`–`v1.6.11` & `cognee-rs v0.2`)** | Single-binary `cognee-rs`; deterministic IDs; portable JSON Schema + `identity_fields` + atomic `PATCH /schema`; zero-LLM `## Ontology grounding` in search (`#5189`); Auto-Ontology. | **Adopted:** `prop(identity=True)`, atomic `kb.schema.patch(...)`, Draft 2020-12 JSON Schema, tiered `propose_patch()`/`apply_proposal()`, and zero-LLM `ontology_grounding=True` in `retrieve()`. **Rejected:** Silent background LLM taxonomy rewrites & tri-store split. |
| **TypeDB 3 (`v3.0`–`v3.14`)** | Rust rewrite; declarative value constraints (`@values`, `@range`); transactional `redefine` checking live data. | **Adopted:** `prop(enum=..., min=..., max=..., pattern=...)` + `kb.schema.patch(..., check_existing_data=True)`. **Rejected:** Custom query language (TypeQL) & Raft server process. |
| **TerminusDB (`v12.0`–`v12.0.4`)** | Weakening-vs-strengthening migrations; OCC commit retry; Git-like branching. | **Adopted:** `expected_revision` OCC + `check_existing_data=True` + lightweight revision-manifest `kb.branch()`/`promote()`. **Rejected:** Prolog engine & complex multi-branch DAG rebase engine in Tier 0. |

### Explicitly Rejected (Non-Goals That Protect the Lite Core)
1. **No tri-store split in Tier 0:** Single-file SQLite + FTS5 + JSON keeps writes atomic and zero-dependency.
2. **No hard dependency on Pydantic, PyYAML, Rust extensions, or LLM SDKs:** Keep `dependencies = []`; duck-type Pydantic v2 (`ontolite[pydantic]`) and PyYAML (`ontolite[yaml]`).
3. **No background threads or implicit daemons:** `ontolite.open()` stays 100% passive.
4. **No custom graph query language (TypeQL/WOQL/Cypher) in core:** Composable Python `ObjectSet` + authorizer-sandboxed SQL over materialized views gives full expressiveness with zero new syntax.
5. **No mandatory LLM calls on write:** Deterministic `light` and `balanced` tiers remain first-class, free, offline, and reproducible.

---

## 5. Target Agent Harness Integration Surfaces
- **LangGraph / DeepAgents:** Cross-thread long-term memory plugs into the [`BaseStore`](https://docs.langchain.com/oss/python/langgraph/stores) interface ([LangGraph Memory](https://docs.langchain.com/oss/python/langgraph/add-memory), [DeepAgents Memory](https://docs.langchain.com/oss/python/deepagents/memory)).
- **Agno:** Agents attach capabilities through the [`Toolkit`](https://docs.agno.com/tools/overview) pattern alongside session memory hooks ([Agno Memory Overview](https://docs.agno.com/memory/overview)).
- **Claude Code:** Combines MCP tool servers (`ontolite mcp --db ... --read-only`) with deterministic lifecycle [Hooks](https://code.claude.com/docs/en/hooks).

---

## 6. Late-2026 Adjacent Ontology & GraphView Paradigms (Verified December 2026)

| Category & Representative Projects | Core Philosophy | OntoLite Verdict |
|---|---|---|
| **Declarative GraphView OGMs** ([`liberation-data/drivine-python`](https://github.com/liberation-data/drivine-python)) | Async Pydantic-v2 GraphView OGM compiling structured `@graph_view` models + typed `refs(Model)` boolean DSL (`OR`/`NOT`) + `group_by` into Cypher across Neo4j, FalkorDB, Neptune, AgensGraph, PostgreSQL (via embedded Rust Cypher-to-SQL), and in-memory mocks. No bi-temporal history, FTS/vector retrieval, survivorship, human locks, or local console. | **Positioning:** Pure graph-persistence OGM layer (no bi-temporal ledger, MDM, or hybrid RAG). **Shipped in v0.3 (zero extra deps):** (1) declarative eager-hydrated `GraphView` + `hop(...)` / `EntitySet.include(...)` batched SQL hydration; (2) typed `refs(Model)` / `refs(GraphView)` boolean `&`/`\|`/`~` DSL + `.substring()`/`.icontains()` + `.asc()`/`.desc()`; (3) `EntitySet.count_by()` / `group_by()`. **Rejected:** Mandatory Pydantic/async, Cypher-to-SQL Rust wheels, and multi-graph-DB wire protocols in core. |
| **Embedded Action/Policy Ontologies** ([`JayLZhou/nano-ontology`](https://github.com/JayLZhou/nano-ontology)) | YAML-defined typed actions, AST policy expressions, multi-role approval queues, read masking, and a zero-build single-HTML local web console over SQLite/MCP. No bi-temporal history, retrieval, or MDM. | **Adopted:** Zero-dependency local web console (`ontolite console <db>` via stdlib `http.server` + single offline HTML). **Rejected:** YAML AST expression language for business logic (Python `@svc.write` + `Actions` stays strongly typed). |
| **Embedded Property-Graph Engines** ([`relatedb/relate`](https://github.com/relatedb/relate) from Neo4j Labs) | RAM-resident Rust engine speaking Cypher 25 / GQL / Bolt / MCP with `.rl` WAL+Parquet files, Markdown folder mode (`--markdown-body-properties`), and Neo4j Ontology Graph Spec 1.1.0 validation. | **Positioning:** Complementary lower layer (raw graph DB engine; no bi-temporal history, survivorship, locks, or MDM). **Adopted in v0.3:** `body_prop=` on one-way Markdown export. **Tracked for v0.4:** Neo4j Ontology Graph Spec YAML/JSON interop. |
| **Filesystem-Native Markdown Memory ("Files as Ontology")** (Karpathy LLM Wiki, Google [OKF v0.2](https://wavect.io/blog/open-knowledge-format-okf/), [MEMM](https://memm.dev/docs/paper/), [OpenViking](https://github.com/volcengine/OpenViking), [Letta Context Repositories](https://www.letta.com/blog/context-repositories/), Basic Memory, [`auto-ontology-mcp`](https://github.com/gogoymh/auto-ontology-mcp)) | Markdown files + YAML frontmatter + `[[wikilinks]]` + Git, popularized for human readability and `L0`/`L1`/`L2` token-budgeted progressive disclosure. Breaks down on referential integrity, cardinalities, bi-temporal queries, SQL analytics, field survivorship, and scale. | **Shipped in v0.3:** (1) `L0`/`L1`/`L2` progressive disclosure (`detail="compact"\|"summary"\|"full"`) in `brief()`/`recall()` & MCP; (2) strictly **one-way** Markdown/Obsidian wiki export (`kb.export_markdown()` / `export-wiki`) preserving human notes via `<!-- generated-by: ontolite -->`. **Rejected:** Markdown as source of truth and two-way Markdown <-> SQLite sync. |
| **Prose-as-Ontology / Warehouse Business Glossaries** ([Snowflake Business Ontology](https://www.snowflake.com/en/blog/engineering/business-ontology-context/), [NVIDIA Auto Ontology](https://github.com/nvidia/auto-ontology), Atlan, Collibra, dbt Semantic Layer) | Natural-language definitions of business terms/metrics, warehouse table lineage, and BI SQL compilation. | **Explicitly Out of Scope:** Different product category (BI glossary vs. operational entity ontology). OntoLite already covers agent schema comprehension via typed `description`/`definitions`/`aliases` and zero-LLM `ontology_grounding=True`. |
| **Vertical Legal Fact Intelligence** (Legora Fact Intelligence, Harvey Facts & Chronologies) | Matter-scoped fact graphs with content-hash dedup + multi-Bates citations, Master Chronology rug-plot & date windows, "who knew what & when", partner verification locks, side-by-side inconsistencies, and stale-brief invalidation. | **Validated & Shipped (`v0.2`–`v0.3`):** Multi-operator ISO range filters (`{">=": ..., "<=": ...}`), `examples/legal_fact_intelligence.py`, the `ontolite console` Master Chronology + Inspector + Conflicts workflow, and `kb.scenario()` / `kb.branch()` staging. |

---

[← Architecture Decision Records](decisions.md) · [Next: Roadmap →](roadmap.md)
