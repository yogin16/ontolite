# AGENTS.md — Coding Agent Handoff Guide

This file gives coding agents (Claude Code, Cursor, Gemini CLI, etc.) immediate context to safely extend `ontolite`.

## Running Tests

Zero third-party dependencies are required for the core test suite:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Every PR or refactor must keep `tests/` passing quickly (under 2 seconds) with **no network calls and no API keys**.

## Non-Negotiable Architectural Invariants

1. **Pure-stdlib Tier 0 core:** Everything under `src/ontolite/` (core modules, `src/ontolite/resources/`, `src/ontolite/stages/`, and `src/ontolite/adapters/local_llm.py`) MUST NOT import any third-party packages unconditionally. Keep Python 3.9+ compatibility (`from __future__ import annotations`, no runtime `X | Y` type expressions, no `match/case`). Optional integrations live behind lazy imports or under `src/ontolite/adapters/`.
2. **Passive embedded library:** Never spawn background threads, daemons, or implicit schedulers inside `ontolite.open()`. Decay, prune, embedding reindexing, and duplicate scans run only when the caller invokes `kb.maintenance`.
3. **Ontology as data, not destructive DDL:** Never run `ALTER TABLE ... ADD COLUMN` to learn a field. Store types in `ol_entity_type` / `ol_relation_type` and materialize hot JSON fields with partial expression indexes and namespace-scoped typed `VIEW`s.
4. **Bi-temporal non-destructive history & human locks:** Never overwrite or hard-delete an active relation to change it. Stamp both `invalidated_at` and `invalidated_known_at` on the old revision in the same transaction as the new one. Relations with `certified_by IS NOT NULL` are NEVER retired by automatic superseding or an LLM contradiction resolver.
5. **Two-phase prepare -> commit:** External I/O (LLM extraction, entity resolution, contradiction evaluation) MUST run outside `BEGIN IMMEDIATE`. Record rival `(id, revision, certified_by)` fingerprints before evaluation and verify them inside the atomic write transaction.
6. **SQLite 3.38+ compatibility:** Keep property documents and optional cached vectors as validated JSON `TEXT` (`CHECK (json_valid(...))`) rather than requiring SQLite 3.45+ `jsonb()`. Chunk `IN (...)` queries (`<= 500` items) to stay below `SQLITE_MAX_VARIABLE_NUMBER`.
7. **Identifier & SQL safety:** Every dynamic SQL identifier (type, relation, indexed JSON field, view name, namespace identifier) MUST pass `models.validate_ident()` (`^[A-Za-z_][A-Za-z0-9_]*$`). `kb.sql()` enforces read-only view sandboxing via `sqlite3.Connection.set_authorizer()`.

## Module Map

- `src/ontolite/_config.py` — pure-stdlib multi-format config loader (`.yaml`/`.yml`, `.toml`, `.json`) with profile deep-merging and `${ENV_VAR:-default}` interpolation backing `TierConfig.from_file`, `ontolite.open_from_config`, and `Service.open_from_config`.
- `src/ontolite/_typing.py` — Python 3.9-safe typing/annotation reflection (`get_hints`, `unwrap_hint`, `is_optional`, `UNION_ORIGINS`) shared by `schema.py` and `tools.py`.
- `src/ontolite/_primitives.py` — Layer-0 shared primitives (IDs, bi-temporal visibility, time/unit/cardinality parsers, source-time helpers, `DEFAULT_HUB_DEGREE`) keeping the runtime import graph strictly acyclic.
- `src/ontolite/_entity_ops.py` — internal entity revision history, per-property survivorship updates, and upsert persistence helpers backing `KB`.
- `src/ontolite/models.py` — records (`Entity` with `revision`/`prop_meta`/`pinned_props`/`warnings`, `Relation` with `warnings`, `MediaRef`, `MediaItem`, `MediaChunk`, `NonDuplicate`, `AuditEntry`, `InsertResult`, `Retrieval`, `Diff` with `entities_revised`, `BranchConflict`, `BranchDiff`, `PromoteResult`, etc.), errors, `validate_ident`, and id helpers.
- `src/ontolite/protocols.py` — `Stage` base `Protocol` (`name`, `tier`), pluggable `Protocol` interfaces (`LLMClient`, `Embedder`, `Extractor`, `Resolver`, `ContradictionResolver`, `QueryPlanner`, `Seeder`, `Traverser`, `Reranker`, `AnswerabilityChecker`, `SurvivorshipPolicy`, `BlobStore`), and typed stage contracts.
- `src/ontolite/survivorship.py` — pure-stdlib per-property survivorship strategies (`last_write`, `first_write`, `source_priority`, `most_recent_source_time`, `longest`, `union`), rule validation, and `DefaultSurvivorshipPolicy`.
- `src/ontolite/tiers.py` — unified 4-level tier ladder (`light`, `balanced`, `semantic`, `max`), `TierConfig` (`resolve`, `from_dict`, explicit `from_file(path, profile=...)`), `STAGE_MODES` (synced from `StageRegistry`), `max_tier` ceiling, and `cap_policy` (`raise` / `downgrade`).
- `src/ontolite/db.py` — SQLite connection, DDL (`ol_*`, `ol_entity_revision`, `ol_non_duplicate`, `ol_audit`, `ol_embedding`, `ol_media_blob`, FTS5, `user_version=6`), chunked `IN` helper, namespace-safe view/index naming, and `set_authorizer()` read-only SQL sandbox.
- `src/ontolite/storage_ops.py` — 5-domain backend-portable repository protocols (`StoreOps`, `EntityStoreOps`, `RelationStoreOps`, `SchemaStoreOps`, `RecordStoreOps`, `SearchStoreOps`) and default `SQLiteStoreOps` implementation isolating SQLite dialect queries.
- `src/ontolite/kb.py` — `SQLiteStore`, `KB` lifecycle/properties/tiers/batch/sql/events, and shared internal DB/graph primitives.
- `src/ontolite/events.py` — transaction-aware in-process `EventBus`, `Event`, `EVENT_NAMES`, glob pattern subscriptions, and commit/rollback buffering.
- `src/ontolite/actions.py` — governed actions (`Actions`, `BoundActions` on `kb.actions`, standalone `@action` & stackable `@trigger` decorators, `Actions.from_functions()`, `ActionSpec`, `ActionPreview`, `ActionContext`, `ActionTrigger`, `ActionJob`, `DrainReport`), programmatic `register()`, `@write`/`@read`, event-to-action `trigger(on=..., mode="inline"|"deferred")`, durable SQLite outbox (`enqueue`/`pending`/`drain`/`retry`/`ack` — zero background threads), rolled-back `preview()`, atomic `kb.batch()`, idempotency keys, Pydantic v2 input duck-typing, and `ToolRegistry` export.
- `src/ontolite/maintenance.py` — decorator-first passive maintenance schedules (`Maintenance`, `@maint.every`, `@maint.cron`, `@maint.on`, `kb.meta` watermarks, `MaintenanceReport`, zero background threads).
- `src/ontolite/service.py` — unifying `Service` blueprint composing schema, views, event hooks, `Actions`, `Maintenance`, and MCP tool registration.
- `src/ontolite/resources/` — internal resource surfaces attached to `KB`:
  - `resources/_paging.py` — shared `cursor_encode`, `cursor_decode`, `paginate_rows`, and `iterate_pages` helpers.
  - `resources/_merge.py` — transactional per-table entity merge/unmerge retargeting and patch restoration helpers.
  - `resources/links.py` — typed side-named relation handles (`entity.link.<side>`, `ObjectSet.link.<side>`) and model-instance persistence helpers.
  - `resources/insert.py` — `_InsertResource` and `_replace_source` (facts, text, 2-phase prepare -> commit write flow).
  - `resources/entities.py` — `_EntityResource`, `_EntitySet` (including read-only `with_derived(...)` link rollups), cursor/order/aggregate/source-time helpers, bi-temporal `get(..., as_of=, known_at=)` & `versions()`, field pinning (`pin`/`unpin`), `candidates`, `merge`/`unmerge`/`merges`, and do-not-merge pairs (`reject_duplicate`/`allow_duplicate`/`rejected_duplicates`).
  - `resources/relations.py` — `_RelationResource` (bi-temporal CRUD, revisions, evidence, `certify`/`uncertify`).
  - `resources/records.py` — `_PreferenceResource`, `_DecisionResource`, `_CommentResource`.
  - `resources/admin.py` — `_SchemaResource`, `_MaintenanceResource`, `_AuditResource`, `_ContradictionResource`, `_UsageResource`, `_MetaResource`.
  - `resources/export.py` — unified `_ExportResource` (`kb.export.{wiki,graph,html,mermaid,dot,snapshot,backup}`).
  - `resources/media.py` — Palantir-style MediaSet & Blobasaur-inspired content-addressed blob storage (`_MediaResource`, `_TemporalMediaView`, `SQLiteBlobStore`, `LocalBlobStore`: `put`, `get`, `read_bytes`, `read_text`, `list`, `versions`/`history`, `chunks`, `search`, `attach`, `citations`, `extract`, `delete`, `gc`, `stats`) backed by `ol_source_version`, `ol_chunk`/`ol_chunk_fts`, `ol_evidence`, and `ol_media_blob` (or pluggable `BlobStore`).
  - `resources/wiki.py` — SQLite-native virtual wiki & filesystem-like store (`_WikiResource`, `_TemporalWikiView`: `ls`, `read`, `write`, `glob`, `grep`, `backlinks`, `history`, `pin`/`unpin`, `delete`, `index`, `materialize`) auto-syncing `[[wikilinks]]` -> `LINKS_TO` and `[cite:source]` -> `ol_evidence`.
- `src/ontolite/stages/` — all 8 pluggable write & retrieval pipeline stages plus registry and shared text/scoring primitives:
  - `stages/registry.py` — single-source-of-truth `StageRegistry` (`stages`) registering built-in modes, validating `requires`, passing through custom `Stage` implementations, and backing `tiers.STAGE_MODES`.
  - `stages/_text.py` — folding, stemming, tokenization, `document_text`, BM25, RRF, and single deduplicated `cosine()`.
  - `stages/extract.py` — cascading text extraction (`regex`, `rules`, catalog/chunk-aware `llm`, custom `Extractor`).
  - `stages/resolve.py` — indexed lookups and cascading entity resolution (`exact`, `default`, `fuzzy`, `embedding`, `llm`, custom `Resolver`).
  - `stages/contradict.py` — cascading contradiction resolution (`off`, `warn`, `supersede`, `llm`, custom `ContradictionResolver`) preserving `certified_by` locks.
  - `stages/plan.py` — `QueryPlanner` implementations (`none`, `synonyms`, `llm_plan`, sandboxed `llm_sql`).
  - `stages/seed.py` — `Seeder` implementations (`bm25`, `synonyms`, `embeddings`) and `ol_embedding` cache helpers.
  - `stages/traverse.py` — `Traverser` implementations (`bfs`, pure-stdlib `ppr`).
  - `stages/rerank.py` — `Reranker` implementations (`lexical`, `embedding`, `llm`).
  - `stages/answerable.py` — `AnswerabilityChecker` implementations (`lexical`, gray-zone `llm`).
- `src/ontolite/query.py` — retrieval orchestrator (`retrieve`, `check_answerable`, `_context`, `HUB_DEGREE`, compatibility re-exports).
- `src/ontolite/schema.py` — types, validation, `suggest`, `Schema.from_tables`, `Schema.from_models`.
- `src/ontolite/hygiene.py` — caller-triggered `decay`, `prune`, `duplicates`, `contradictions`, `dedupe_relations`, `reindex_embeddings`, `diff`, `readiness`, `schema_lint`, `expire_entities`, `overdue_entities`, `orphan_entities`, and `conflict_digest`.
- `src/ontolite/filters.py` — bound `where` clauses. Keys are identifiers.
- `src/ontolite/rows.py` — SQLite row-to-dataclass mappers.
- `src/ontolite/presets/` — domain-agnostic loader (`list_presets`, `load_preset`, `apply_preset`, `render_mcp_config`, `render_starter_config`) plus bundled pure-YAML starter presets (`coding-agent.yaml`, `agent-memory.yaml`, `research.yaml`, `ops-ledger.yaml`).
- `src/ontolite/tools.py` — reflection-backed `ToolRegistry` (deriving MCP `inputSchema` and `STAGE_MODES` enums from signatures, `agent`/`full`/`readonly` toolsets, `--actor`/`--no-certify`/`--no-delete` guardrails, OpenAI/Anthropic exporters, MCP Resources) and auto-framing (NDJSON / Content-Length) stdio JSON-RPC server.
- `src/ontolite/dsl.py` — pure-stdlib typed `refs(Model)` / `refs(GraphView)` boolean filter DSL (`FilterExpr`, `FieldRef`, `OrderSpec`) supporting `&`, `|`, `~`, `.prefix()`, `.substring()`, `.icontains()`, `.contains()`, `.in_()`, `.nin()`, `.exists()`, and `.asc()`/`.desc()`.
- `src/ontolite/views.py` — declarative batched `GraphView` projections (`hop(...)`, `EdgeHop`, `ViewSet`, `_ViewResource` at `kb.views`) with zero N+1 SQL hydration and bi-temporal `(as_of, known_at)` support.
- `src/ontolite/resources/export.py` — unified `_ExportResource` (`kb.export.wiki`, `.graph`, `.html`, `.mermaid`, `.dot`, `.snapshot`, `.backup`).
- `src/ontolite/branching.py` — pure-stdlib ephemeral what-if scenarios (`kb.scenario()`), branch registry (`kb.branches.{create,list,get,open,delete,diff,promote}`), and pull-request-style change proposals (`br.propose()`, `kb.proposals.{open,list,get,diff,detailed_diff,check,review,approve,request_changes,comment,merge,close}`) with MediaSet/evidence carry-over, hard `pinned_field`/`certified_relation` lock checks, atomic commit, `ol_audit`, and `promoted:<name>` checkpoint.
- `src/ontolite/export_md.py` — zero-internal-import, strictly one-way Obsidian-compatible Markdown wiki exporter (`kb.export_markdown()`, `export_markdown()`, `ontolite <db> export-wiki`) writing `<Type>/<slug>.md`, `[[Type/slug|Name]]` wikilinks, `index.md`, `chronology.md`, and `log.md`, preserving human-authored notes via `<!-- generated-by: ontolite -->`.
- `src/ontolite/viz.py` — pure-stdlib, zero-dependency graph exporters (`extract_graph`, `render_graph_html`, `export_graph_html`, `render_mermaid`, `render_dot`) backing Jupyter `_repr_html_()` on `Neighborhood`/`Retrieval`, `ontolite <db> export-html` / `export-graph`, and the console Graph Explorer.
- `src/ontolite/console.py` & `src/ontolite/console_ui.html` — pure-stdlib, zero-dependency local web console (`ConsoleApp`, `create_server`, `serve`) powering `ontolite console <db>` with an interactive SVG ontology graph, instance-level Graph Explorer, Master Chronology rug-plot, bi-temporal entity inspector (with 1-hop SVG mini-graph, `pin`/`unpin`, `certify`/`uncertify`, revisions, comments), conflicts & audit view, hybrid recall, and sandboxed read-only SQL workbench.
- `src/ontolite/cli.py` — `ontolite init [--preset] [--mcp]`, `ontolite console <db> [--port] [--read-only] [--actor]`, `ontolite <db> ingest|review|export-html|export-graph|export-wiki|branch|preferences|decisions|comments|schema|sql|...` with `--config`/`--profile`, and `ontolite mcp --db [--toolset agent|full|readonly] [--read-only] [--actor] [--no-certify] [--no-delete]`.
- `src/ontolite/adapters/local_llm.py` — optional `urllib` client implementing `LLMClient` and `Embedder`. Not imported by the core.

## Schema & Ledger Modeling Guidelines

All domain examples under `examples/` follow `docs/guides/modeling-schema.md`:
- Normalize cross-references and multi-valued links into `ol_relation` (never embed foreign keys or `M:N` refs like `framework_ref` or `binder` as scalar strings on an entity when they have their own identity, lifecycle, or certification).
- Declare explicit relation cardinalities (`from_max`, `to_max`) covering `M:N`, `1:N`, `N:1`, and `1:1`, and place link-scoped metadata in `ol_relation.props`.
- Use indexed human-readable business keys (`key: indexed(str)`), store upstream IDs in `external_ids`, and represent money/scores as integers.
- Materialize typed SQL views via `kb.schema.create_view("EntityType")` (never overwrite typed `@entity` schemas with `kb.schema.approve()`).
- Keep maintenance explicit and caller-triggered (`run_maintenance(dry_run=...)`), leveraging `kb.schema.lint()`, `kb.neighborhood()`, `kb.checkpoint()`, and `kb.maintenance.{expire,overdue,orphans,conflict_digest}`, plus `default_registry.copy()` + `read_only=True` for agent MCP tools.
