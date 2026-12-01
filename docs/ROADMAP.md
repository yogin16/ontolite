# OntoLite Roadmap

## v0.2 (Current — Implemented & Tested)
- Pure-stdlib SQLite core (`KB`, `SQLiteStore`, `Schema`, `TierConfig`) with zero required dependencies and zero background threads.
- Unified 4-level tier ladder (`light`, `balanced`, `semantic`, `max`), per-stage overrides, `max_tier` ceiling, and `cap_policy` (`raise` / `downgrade`).
- Pluggable `Protocol` interfaces across all 8 pipeline stages (`Extractor`, `Resolver`, `ContradictionResolver`, `QueryPlanner`, `Seeder`, `Traverser`, `Reranker`, `AnswerabilityChecker`) plus `LLMClient` and `Embedder`.
- Two-phase prepare -> commit writes (external I/O outside `BEGIN IMMEDIATE`), rival fingerprint verification, hard `certified_by` lock protection, per-chunk `ol_evidence`, and `ol_audit` logging (`kb.audit.list()`).
- Read-only `sqlite3.Connection.set_authorizer()` SQL sandboxing for `kb.sql()` and `query_planner="llm_sql"`.
- FTS5 candidate seeding, chunked `IN` queries for large corpora, optional `ol_embedding` JSON vector cache (`vector_cache=True` + `kb.maintenance.reindex_embeddings()`), batched `bfs` and pure-stdlib `ppr` traversal, and `lexical`/`embedding`/`llm` reranking and answerability.
- Schema compilation via `Schema.from_tables()` and `Schema.from_models()` (plain classes, `@dataclass`, and zero-import Pydantic v2 `BaseModel` with optional `ontolite[pydantic]` extra), field-level `prop(index=..., identity=..., enum=..., min=..., max=..., pattern=..., survivorship=...)`, `source_priority(...)`, `kb.schema.lint()`, atomic `kb.schema.patch(..., check_existing_data=...)`, Draft 2020-12 `Schema.to_json_schema()` / `Schema.from_json_schema()`, tiered schema maintenance (`kb.schema.propose_patch()`, `kb.schema.apply_proposal()`, `kb.maintenance.propose_schema()`), runtime partial expression indexes, and namespace-scoped `v_*` views (including hyphenated namespaces).
- Arrival-order-independent `supersede` tie-breaking and non-destructive endpoint re-settling on `delete`, `uncertify`, `update(event_time=...)`, and `unmerge`.
- Opinionated operations & maintenance primitives: `kb.neighborhood()`, `kb.checkpoint()`, `kb.maintenance.{expire,overdue,orphans,conflict_digest,propose_schema}`.
- First-class decorator & event contracts: transaction-aware `EventBus` (`kb.on(...)`), governed `Ops` (`@ops.write`/`@ops.read`, hooks, atomic batching, idempotency keys, `reads`/`writes` metadata, `validator`, `ops.preview()` dry-run rollback, `AccessPolicy`/`SecurityContext`, MCP auto-registration), passive `Maintenance` (`@maint.every`/`@maint.cron`/`@maint.on` + `kb.meta` watermarks), and unifying `Service` blueprint.
- Backend-portable ontology contracts: pluggable `Store`, `StoreCapabilities`, & 5-domain `StoreOps` repository facade (`SQLiteStore` / `SQLiteStoreOps` default), structural `@interface` / `implements` polymorphism (`kb.entities.implementing(...)`), composable lazy `ObjectSet` (`_EntitySet` chaining, bi-temporal `.pivot(...)`, `.union()`/`.intersect()`/`.subtract()`, `.to_spec()`), optimistic concurrency (`expected_revision`), multi-format `ontolite.yaml`/`.toml`/`.json` profiles, and canonical logical `kb.export_snapshot()` / `kb.import_snapshot()`.
- CLI (`ontolite <db> ...` and `python -m ontolite`) with `--config`/`--profile` and tier flags, pure-YAML starter presets (`coding-agent`, `agent-memory`, `research`, `ops-ledger`) with `ontolite init`/`ingest`/`review`, simple `remember()`/`recall()`/`brief()` verbs, stdio MCP server (`ontolite mcp --db ... --toolset agent|full|readonly --read-only`), and zero-dependency OpenAI/Anthropic tool exporters.
- Typed model-instance persistence & relation traversal by target type (`src/ontolite/resources/links.py`), plus multi-operator property range queries (`{">=": ..., "<=": ...}`) and the `examples/legal_fact_intelligence.py` litigation showcase.
- Zero-dependency local web console (`ontolite console <db>`) built on stdlib `http.server` + a single offline HTML file: interactive SVG ontology graph, Master Chronology rug-plot, bi-temporal entity inspector (`pin`/`unpin`, `certify`/`uncertify`, revisions, comments), conflicts & audit trail, hybrid recall, and sandboxed read-only SQL workbench.
- Zero-dependency `OpenAICompatibleModel` and `OpenAICompatibleEmbedder` in `src/ontolite/adapters/local_llm.py`.

## v0.3 — Scalable Backends, Optional Accelerators & Lightweight Ergonomics
- Multi-writer / scalable `Store` + `StoreOps` optional adapters (e.g., `PostgresStore`, `DuckDBStore`) plugging directly behind `Store` + `StoreCapabilities` + `StoreOps` + `export_snapshot()` / `import_snapshot()` without breaking domain `Service`, `ObjectSet`, or MCP interfaces.
- **Progressive prose disclosure (`L0`/`L1`/`L2`):** Optional `detail="summary" | "full"` (and designated body/summary fields) on `kb.brief()`, `kb.recall()`, and MCP tools so mixed structured + long-form prose entities (e.g., legal `Fact` narratives, `WorkProduct` briefs, agent docs) stay compact inside tight token budgets until explicitly expanded.
- **One-way Markdown / Obsidian dossier export:** Optional `kb.export_markdown(dir, body_prop=...)` / `ontolite <db> export-wiki <dir>` rendering `<Type>/<Name>.md` with YAML frontmatter, `[[wikilinks]]`, `index.md`, and `chronology.md` — strictly one-way (SQLite remains the sole source of truth; no two-way Markdown sync).
- Zero-LLM `## Ontology grounding` context blocks in `retrieve()` and read-only derived link rollups (`with_derived`) on `_EntitySet`.
- Optional `sqlite-vec` accelerator when installed (keeping the stdlib JSON `ol_embedding` cache as fallback).
- Optional enterprise MDM scale-ups: raw source crosswalk (`XREF`) retention for rule-change golden-record replay and multi-attribute blocking for 100k+ entity graphs.
- Thin framework adapters under `src/ontolite/adapters/` for LangGraph and other agent harnesses.
- Graph export helpers (`DOT` / `Mermaid`) and optional Neo4j Ontology Graph Spec 1.1.0 YAML/JSON schema interop.

## v0.4 — Console Enhancements & Streamable HTTP MCP
- Extended `ontolite console` views: interactive schema proposal (`propose_patch`) review, checkpoint `diff` explorer, and pan/zoom multi-hop subgraph inspection.
- Optional streamable HTTP MCP transport (`ontolite mcp --http`) for multi-user local/team deployments.
