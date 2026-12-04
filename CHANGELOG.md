# Changelog

All notable changes to `ontolite` are documented in this file.

## [0.3.0] - 2026-12-02

Declarative `GraphView` projections, typed `refs(Model)` boolean DSL, ergonomic API cohesion (`kb.at()`, `kb.branches`, `kb.export`), zero-dependency local web console, safe what-if scenarios & staging branches, one-way Obsidian Markdown export, and progressive agent context disclosure — still 100% pure Python stdlib (`dependencies = []`) with zero background threads.

### Highlights

- **Declarative `GraphView`, Typed `refs(Model)` Filter DSL & Grouped Aggregations (`views.py`, `dsl.py`, `resources/entities.py`):**
  - Declare multi-hop views with `GraphView` + `hop(...)` (including `include_edge_props=True` → `EdgeHop`) and hydrate them in batched zero-N+1 SQL queries via `kb.views.of(View)` and `kb.views.get(View, id)`.
  - Typed `refs(Model)` / `refs(GraphView)` boolean filter DSL supporting `&`, `|`, `~`, `.prefix()`, `.substring()`, `.icontains()`, `.contains()`, `.in_()`, `.nin()`, `.exists()`, and typed `.asc()` / `.desc()` `OrderSpec`, compiling into `EntitySet.to_spec()`.
  - Public `EntitySet` with `.include()`, `.rollup()` (alias `.with_derived()`), `.count_by(field)`, and `.group_by(field, agg=...)`.
- **Cohesive Developer Ergonomics & Subcommand-First CLI (`kb.py`, `branching.py`, `resources/export.py`, `cli.py`):**
  - Read-only bi-temporal clock scope `kb.at(as_of=..., known_at=...)` (`TemporalKB`) threading time across `.entities`, `.relations`, `.views`, `.neighborhood()`, `.retrieve()`, and `.recall()`.
  - Fluent `Branch` handle (`with kb.branches.create(...) as br:` → `br.diff()`, `br.promote()`, `br.discard()`) alongside ephemeral `with kb.scenario(...) as sim:`.
  - Unified `kb.export` namespace (`wiki`, `graph`, `html`, `mermaid`, `dot`, `snapshot`, `backup`), unified `.history(id)` across entities and relations, unified `kb.schema.propose()` / `kb.schema.apply()`, typed `BriefResult` / `RecallResult` with consistent `max_tokens` / `detail` / `grounding`, curated top-level `ontolite.__all__`, and subcommand-first CLI (`ontolite export graph|wiki|snapshot <db> ...`, `ontolite branch create|diff|promote <db> ...`, `ontolite mcp <db>`).
- **Zero-Dependency Local Web Console & Visual Exporters (`console.py`, `console_ui.html`, `viz.py`):**
  - Launch `ontolite console <db> [--port 8765] [--read-only] [--actor ...]` to inspect any SQLite KB locally via stdlib `http.server` + a single offline HTML file: interactive SVG Ontology Graph, zero-overlap Instance Graph Explorer (full column layout + double-click radial 1-hop/2-hop neighborhood focus), Master Chronology rug-plot with Bates/source pills & `🛡️ Verified` badges, bi-temporal Entity Inspector Drawer (1-hop mini-graph, `Pin`/`Unpin`, `Certify ✓`/`Uncertify`, revisions, comments), Conflicts & Audit view, Hybrid Recall, and sandboxed read-only SQL Workbench.
  - Standalone offline interactive HTML graph snapshots, inline Jupyter `_repr_html_()` on `Neighborhood` and `Retrieval`, plus pure-stdlib **Mermaid** and **Graphviz DOT** exporters via `kb.export.graph(...)` and `ontolite export graph`.
- **Ephemeral What-If Scenarios, Staging Branches & Pull-Request Proposals (`branching.py`, `console.py`, `examples/ledger_hub/`):**
  - `with kb.scenario("name") as sim:` clones SQLite via fast `backup()` into a temporary isolated KB and cleans up automatically on exit.
  - Parent-tracked branch registry (`kb.branches.{create,list,get,open,diff,promote,delete}`) and revision-manifest promotion (`on_conflict="raise"|"respect_locks"|"prefer_main"`, `dry_run=True`) protecting `pinned_field` and `certified_relation` locks, carrying over branch MediaSet blobs/chunks/citations atomically, logging `stage="promote"` audit entries, and recording `promoted:<name>` checkpoints.
  - First-class Pull-Request-style change proposals (`br.propose()`, `kb.proposals.{open,list,get,diff,detailed_diff,check,review,approve,request_changes,comment,merge,close}`) stored in `ol_meta` (zero DDL, zero threads) with passive CI checks (`schema_lint`, `readiness`, `lock_conflicts`, `concurrent_edits`), CLI (`ontolite pr ...`), MCP (`proposal_*` tools), upgraded `ontolite console` Proposals/Wiki/Media tabs, and the runnable multi-repo GitHub-like `examples/ledger_hub/` demo.
- **SQLite-Native Virtual Wiki & 3-Layer Brain Materializer (`resources/wiki.py`, `export_md.py`, `tools.py`, `cli.py`):**
  - First-class hierarchical virtual wiki inside the same ACID SQLite file (`kb.wiki.write()`, `.read()`, `.ls()`, `.glob()`, `.grep()`, `.backlinks()`, `.history()`, `.pin()`/`.unpin()`, `.delete()`, `.index()`, `.materialize()`) — zero DDL migration, full bi-temporal `kb.at().wiki` support, human `pin` locks, and staging via `kb.branches`.
  - Automatically extracts `[[wikilinks]]` into `LINKS_TO` graph edges (never retiring `certified_by` links) and `[cite:source_id]` references into `ol_evidence`.
  - Compact L0 Knowledge Map via `kb.wiki.index()` and live MCP resource `ontolite://index` (`text/markdown`), plus `wiki_*` MCP tools and `ontolite wiki ...` CLI commands.
  - Strictly one-way Obsidian / Markdown export (`kb.export.wiki(..., layout="flat"|"brain")` and `kb.wiki.materialize("./memory")`) adding `[cite:N]` evidence footnotes and 3-layer `knowledge/` + `notes/` + `sessions/` workspace materialization while preserving human-authored notes via `<!-- generated-by: ontolite -->`.
- **Palantir-Style MediaSet (`kb.media`), `MediaRef` Property Type & Pluggable `BlobStore` (`resources/media.py`, `db.py` `user_version=6`):**
  - First-class bi-temporal, versioned unstructured document & binary media store (`kb.media.put`, `.get`, `.read_bytes`, `.read_text`, `.list`, `.versions`/`.history`, `.chunks`, `.search`, `.attach`, `.citations`, `.extract`, `.delete`, `.gc`, `.stats`, plus read-only `kb.at(...).media`).
  - Default `SQLiteBlobStore` (inspired by Zerodha's Blobasaur pattern) stores content-addressed SHA-256 deduplicated, `zlib`-compressed blobs inside `ol_media_blob` with single-file ACID semantics; swap in `LocalBlobStore` (sharded sidecar directory) or any custom `BlobStore` (S3/GCS/Blobasaur) via `ontolite.open(..., blob_store=...)`, or reference external URIs with zero local bytes.
  - Typed `MediaRef` entity property support in `Schema.from_models()`, FTS5 chunk search, `ol_evidence` lineage via `kb.media.attach()` / `kb.media.extract()`, MCP `media_*` tools, and `ontolite media put|get|list|search|citations|stats|gc` CLI commands.
- **Governed `Actions`, Event Triggers & Passive Durable Outbox (`actions.py`, `kb.py`, `service.py`, `events.py`):**
  - Renamed governed ontology mutations from `Ops` → `Actions` (`Actions`, `BoundActions`, `ActionSpec`, `ActionPreview`, `ActionContext`, `Service.actions`, `actions.preview()`, `action.before` / `action.after` / `action.error` events, `stage="action"` audit entries).
  - First-class `kb.actions` bound on every `KB`, standalone `@action` and stackable `@trigger` decorators (like `@entity`/`@relation`), plain Python `def` support via `Actions.from_functions([...])` / `ontolite.open(..., actions=[...])` / `Service(..., actions=[...])` / `kb.actions.register(fn)`, declarative event-to-action `trigger(on=..., action=..., when=..., map_args=..., mode="inline"|"deferred")`, and a zero-background-thread durable SQLite outbox (`enqueue`, `pending`, `drain`, `retry`, `ack`, `purge_queue`) with retry/dead-letter tracking so callers control worker scheduling.
- **Progressive Context Disclosure (`L0`/`L1`/`L2`), Zero-LLM Ontology Grounding & Typed `.link.<side>` Handles:**
  - `detail="compact"|"summary"|"full"` and `grounding=True` across `retrieve()`, `brief()`, `recall()`, and MCP tools, plus model-instance persistence (`kb.entities.create(Model(...))`) and `.link.<side>` traversal.

## [0.2.0] - 2026-12-01

Initial public beta release of OntoLite — a versioned, bi-temporal ontology & MDM knowledge base in a single SQLite file with zero required dependencies.

### Highlights

- **Pure-stdlib Tier 0 core (`dependencies = []`, Python 3.9–3.14, SQLite 3.38+):** Passive embedded SQLite engine (`ol_*`, FTS5, JSON `TEXT`, partial expression indexes, namespace-scoped read-only SQL `VIEW`s with `set_authorizer()` sandboxing), PEP 649-safe annotation reflection, and zero background threads.
- **Unified 4-Level Tier Ladder & Multi-Format Config:** `light`, `balanced`, `semantic`, and `max` tiers with `max_tier` ceiling, `cap_policy` (`raise` / `downgrade`), and pure-stdlib `.yaml` / `.toml` / `.json` config files with profile deep-merging and `${ENV_VAR:-default}` interpolation (`TierConfig.from_file`, `ontolite.open_from_config`, `Service.open_from_config`, CLI `--config`/`--profile`).
- **Ontology Modeling, Polymorphism & Schema Evolution:**
  - `Schema.from_models()` supporting plain classes, `@dataclass`, and zero-import Pydantic v2 duck-typing (`ontolite[pydantic]` optional).
  - Structural `@interface` / `implements` / `extends` polymorphism and readable relation `cardinality` presets (`"many_to_one"`, `"one_to_many"`, `"one_to_one"`, `"many_to_many"`, `"N:1"`, `"1:N"`, `"1:1"`, `"M:N"`, `max_outgoing`/`max_incoming`).
  - Declarative business-key identity (`prop(identity=True)` / `@entity(identity_fields=[...])`) with automatic partial indexing and deterministic Tier-0 resolution.
  - Declarative value constraints (`prop(enum=..., min=..., max=..., pattern=...)`), atomic `kb.schema.patch(..., check_existing_data=...)`, Draft 2020-12 `Schema.to_json_schema()` / `Schema.from_json_schema()`, and tiered schema maintenance (`kb.schema.propose_patch()`, `kb.schema.apply_proposal()`, `kb.maintenance.propose_schema()`).
- **Bi-Temporal History & MDM Golden Record:**
  - Non-destructive entity & relation revision history (`as_of`, `known_at`, `versions()`, `diff()`).
  - Arrival-order-independent `supersede` tie-breaking and non-destructive endpoint re-settling on `delete`, `uncertify`, `update(event_time=...)`, and `unmerge`.
  - Per-field survivorship (`last_write`, `first_write`, `source_priority`, `most_recent_source_time`, `longest`, `union`), hard `certified_by` & `pinned_by` human locks, reversible `merge`/`unmerge`, and persistent `NonDuplicate` do-not-merge pairs.
- **Composable Queries, Governed Operations & Portability:**
  - Lazy composable `ObjectSet` on `_EntitySet` (`.where()`, `.domain()`, `.linked_to()`, `.external_id()`, bi-temporal `.pivot()`, `.union()`, `.intersect()`, `.subtract()`, `.implementing()`, `.to_spec()`).
  - Optimistic concurrency control (`expected_revision` -> `ConflictError(code="revision_conflict")`).
  - `Service`, `Actions` (`@write`/`@read`, `reads`/`writes`, `validator`, rolled-back `actions.preview()`, `AccessPolicy`/`SecurityContext`), transaction-aware `EventBus`, passive `Maintenance` schedules, and read-only MCP stdio server (`ontolite mcp --read-only`).
  - Pluggable `Store` + `StoreCapabilities` + 5-domain `StoreOps` repository facade (`SQLiteStoreOps` default) and canonical `kb.export_snapshot()` / `kb.import_snapshot()` (`format_version: 1`).
- **Drop-In Agent Memory & Batteries-Included MCP:**
  - Bundled pure-YAML starter presets (`coding-agent`, `agent-memory`, `research`, `ops-ledger`) + generic `ontolite.presets` loader (`ontolite init <db> --preset ... --write-config ... --mcp cursor|claude|codex`).
  - Auto-framing MCP stdio server (mirrors NDJSON or `Content-Length`), live MCP Resources (`ontolite://schema`, `ontolite://preferences`, `ontolite://decisions`, `ontolite://conflicts`), `initialize.instructions`, curated `--toolset agent|full|readonly`, high-level agent verbs (`brief`, `recall`, `remember`), direct-write guardrails (`--actor`, `--no-certify`, `--no-delete`), zero-dep `ToolRegistry.to_openai_tools()` / `to_anthropic_tools()`, `ontolite <db> ingest`, `ontolite <db> review`, and ready-to-use `skills/ontolite-memory/SKILL.md`.
