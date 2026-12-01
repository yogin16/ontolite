# Architecture Decision Records (ADRs)

## ADR-001: Pure SQLite Core Over Dedicated Graph + Vector Infrastructure
- **Status:** Accepted
- **Context:** Multi-database stacks (Neo4j + Qdrant/Pinecone + Postgres) create operational overhead and distributed sync bugs when facts are superseded, merged, or archived.
- **Decision:** Store entities, bi-temporal relations, preferences, decisions, comments, FTS5 full-text indexes, schema catalog, per-chunk evidence, audit logs, and optional cached embeddings inside a single SQLite `.db` file using Python stdlib `sqlite3`.
- **Consequences:** Zero external dependencies, ACID atomic updates across graph + search + provenance + audit, and simple one-file-per-tenant isolation (`kb.backup()` for consistent WAL snapshots).

## ADR-002: Ontology Stored as Data + Runtime Partial Expression Indexes
- **Status:** Accepted
- **Context:** Callers need schema evolution (`Schema.from_tables`, `Schema.from_models`, `kb.schema.suggest/approve`) without destructive `ALTER TABLE` migrations.
- **Decision:** Keep `ol_entity` fixed with validated JSON `TEXT` (`CHECK (json_valid(props))`) for SQLite 3.38+ compatibility. Store entity and relation definitions in `ol_entity_type` / `ol_relation_type`, materialize hot JSON properties via partial expression indexes (`idx_<ns_ident>_<Type>_<field>`), and expose namespace-scoped SQL views (`v_<type>` for `"default"`, `v_<ns_ident>_<type>` for other namespaces).
- **Consequences:** Non-destructive evolution, fast indexed queries, and safe hyphenated namespace isolation.

## ADR-003: Bi-Temporal Non-Destructive History & Human Certification Locks
- **Status:** Accepted
- **Context:** Overwriting facts destroys institutional history, and automated or LLM-driven contradiction resolution must never silently overwrite human-verified ground truth.
- **Decision:** Every relation and preference update creates a new revision and atomically stamps both `invalidated_at` (valid time) and `invalidated_known_at` (transaction time) on the prior revision. Relations with `certified_by IS NOT NULL` are protected by a hard commit-time invariant that neither deterministic `supersede` nor an LLM `ContradictionResolver` can break.
- **Consequences:** Full `as_of` / `known_at` time travel, reversible merges (`entities.merge`/`unmerge`), and guaranteed preservation of certified facts.

## ADR-004: Passive Embedded Library (Zero Background Threads)
- **Status:** Accepted
- **Context:** Background threads or daemons break serverless deployments, CLI invocations, and deterministic unit tests.
- **Decision:** `ontolite.open()` never starts background workers. Callers explicitly invoke `kb.maintenance.decay()`, `prune()`, `duplicates()`, `dedupe_relations()`, and `reindex_embeddings()`.
- **Consequences:** Predictable latency, zero surprise API calls, and safe embedding in any process.

## ADR-005: Unified 4-Level Tier Ladder, Pluggable Protocols, and 2-Phase Commits
- **Status:** Accepted
- **Context:** Different workloads need different cost/accuracy trade-offs (offline deterministic regex/BM25 vs. local embeddings vs. LLM extraction/resolution/contradiction/planning), and SQLite's single-writer lock must not be held across LLM network calls.
- **Decision:**
  - Define minimal `@runtime_checkable` `Protocol`s in `src/ontolite/protocols.py` (`LLMClient`, `Embedder`, `Extractor`, `Resolver`, `ContradictionResolver`, `QueryPlanner`, `Seeder`, `Traverser`, `Reranker`, `AnswerabilityChecker`).
  - Unify all 8 stages under a 4-level ladder (`light`, `balanced`, `semantic`, `max`) with per-stage overrides, `max_tier` ceiling, and `cap_policy` (`raise` / `downgrade`).
  - Execute external I/O in a prepare phase outside `BEGIN IMMEDIATE`, recording rival `(id, revision, certified_by)` fingerprints and verifying them before atomic commit, while logging escalations and verdicts to `ol_audit`.
- **Consequences:** Tier 0 stays 100% pure-stdlib and offline; higher tiers cascade cleanly without holding write locks; every model decision is auditable via `kb.audit.list()`.

## ADR-006: Read-Only SQL Sandboxing via `sqlite3.Connection.set_authorizer()`
- **Status:** Accepted
- **Context:** Regex-based SQL filtering is brittle against comments, CTEs, DML, and raw table access, especially when supporting `query_planner="llm_sql"`.
- **Decision:** Enforce read-only view isolation at the SQLite authorizer layer in `Database.execute_readonly()`, permitting only `SELECT` over the opened namespace's views and safe JSON table-valued functions (`json_each`, `json_tree`).
- **Consequences:** Both user-supplied `kb.sql()` and LLM-generated `llm_sql` queries cannot mutate data, execute `PRAGMA`/`ATTACH`, or read raw `ol_*` tables or other namespaces.

## ADR-007: Field-Level Survivorship & Zero-Import Pydantic v2 Duck-Typing
- **Status:** Accepted
- **Context:** Repeating `index=[...]` and nested `survivorship={...}` dicts on `@entity(...)` drifted from field definitions, and teams already using Pydantic v2 `BaseModel` wanted to reuse their existing validation models without forcing a hard core dependency.
- **Decision:** Provide `prop(index=..., survivorship=...)` and `source_priority(...)` (usable both as field defaults and inside `Annotated[T, prop(...)]`), duck-type Pydantic v2 (`__pydantic_fields__` / `model_fields`, `FieldInfo.metadata`, `json_schema_extra`, `model_validate`, `model_json_schema`, `model_dump`) without importing `pydantic` in core, and expose `pydantic>=2.0` as an optional `ontolite[pydantic]` extra.
- **Consequences:** Single-record validation stays in Pydantic when installed, graph/temporal/survivorship semantics stay in `ontolite`, and Tier 0 core remains 100% pure-stdlib.

## ADR-008: Transaction-Aware Lifecycle Events, Governed Operations & Passive Maintenance Schedules
- **Status:** Accepted
- **Context:** Domain services repeatedly hand-wrote `kb.batch()` wrappers, `ol_audit` logging, idempotency guards, MCP `ToolRegistry` wiring, and `kb.meta` watermark maintenance loops — while ADR-004 forbids spawning background scheduler threads.
- **Decision:** Add composable, decorator-first contracts:
  - `src/ontolite/events.py` (`EventBus`, `kb.on(...)`) wired to `Database.transaction()` commit/rollback hooks so events fire strictly post-commit and drop cleanly on rollback.
  - `src/ontolite/ops.py` (`Ops`, `@ops.write`, `@ops.read`) providing atomic batching, audit entries, idempotency keys, lifecycle hooks, Pydantic input validation, and `read_only=True` MCP export.
  - `src/ontolite/maintenance.py` (`Maintenance`, `@maint.every`, `@maint.cron`, `@maint.on`) providing passive, watermark-tracked interval and 5-field UTC cron schedules triggered by external orchestrators (cron, Temporal, K8s CronJob).
  - `src/ontolite/service.py` (`Service`) unifying schema, views, events, ops, maintenance, and MCP tools behind `with svc.open(path) as kb:`.
- **Consequences:** Zero background threads, full transactional fidelity on hooks/events, and dramatic boilerplate reduction across domain ledgers.

## ADR-009: Backend-Portable Ontology Contracts (Store Protocol, `@interface`, Composable `ObjectSet`, OCC & Logical Snapshots)
- **Status:** Accepted
- **Context:** Ecosystem research across Palantir Foundry OSDK, SelfGraph, Graphiti, Cognee, TypeDB, and TerminusDB showed that teams starting with an embedded single-file store often hit a rewrite cliff when moving to a multi-writer or distributed ontology store if caller code leaks SQLite details, lacks optimistic concurrency, lacks polymorphic interfaces, or cannot migrate logical history cleanly.
- **Decision:** Introduce lightweight, zero-dependency, backward-compatible contracts in core without sacrificing SQLite simplicity:
  1. **`Store` & `StoreCapabilities` (`protocols.py`, `kb.py`):** `SQLiteStore` implements `Store.connect(namespace)` and declares `StoreCapabilities`; `ontolite.open()` and `Service.open()` accept any `Store` implementation.
  2. **Structural `@interface` / `implements` (`schema.py`, `resources/admin.py`):** Shared traits with `extends` inheritance, polymorphic relation endpoints, inherited expression indexes, and `kb.entities.implementing(interface)` queries — stored in `ol_meta` with zero destructive DDL.
  3. **Composable Lazy `ObjectSet` (`resources/entities.py`):** Immutable chaining on `_EntitySet` (`.where()`, `.domain()`, `.pivot(..., as_of=, known_at=)`, `.union()`, `.intersect()`, `.subtract()`, `.to_spec()`) compiling queries from a backend-agnostic AST.
  4. **Optimistic Concurrency Control (`expected_revision`):** Optional `expected_revision` on `kb.entities.update()` and `kb.relations.update()`, raising `ConflictError(code="revision_conflict")` on stale writes.
  5. **Action Preview & Access Policy (`ops.py`, `protocols.py`):** `OpSpec.reads`/`writes`, `validator`, `SecurityContext`/`AccessPolicy`, and `ops.preview()` executing write actions inside a rolled-back transaction to return `OpPreview(ok, result, events, error)` with zero committed side-effects.
  6. **Canonical Logical Snapshot (`kb.export_snapshot()` / `kb.import_snapshot()`):** Versioned (`format_version: 1`) backend-independent JSON interchange preserving schema, interfaces, bi-temporal entity/relation revisions, pins, certifications, survivorship provenance, and `NonDuplicate` pairs.
- **Consequences:** Tier 0 remains 100% pure-stdlib SQLite with zero extra runtime overhead, while future Postgres, DuckDB, or distributed graph/lakehouse backends can drop in behind `Store` and `import_snapshot()` without breaking user-facing ontology, `ObjectSet`, `Service`, or MCP interfaces.


