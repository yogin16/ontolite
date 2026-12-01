# Changelog

All notable changes to `ontolite` are documented in this file.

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
  - `Service`, `Ops` (`@write`/`@read`, `reads`/`writes`, `validator`, rolled-back `ops.preview()`, `AccessPolicy`/`SecurityContext`), transaction-aware `EventBus`, passive `Maintenance` schedules, and read-only MCP stdio server (`ontolite mcp --read-only`).
  - Pluggable `Store` + `StoreCapabilities` + 5-domain `StoreOps` repository facade (`SQLiteStoreOps` default) and canonical `kb.export_snapshot()` / `kb.import_snapshot()` (`format_version: 1`).
- **Drop-In Agent Memory & Batteries-Included MCP:**
  - Bundled pure-YAML starter presets (`coding-agent`, `agent-memory`, `research`, `ops-ledger`) + generic `ontolite.presets` loader (`ontolite init <db> --preset ... --write-config ... --mcp cursor|claude|codex`).
  - Auto-framing MCP stdio server (mirrors NDJSON or `Content-Length`), live MCP Resources (`ontolite://schema`, `ontolite://preferences`, `ontolite://decisions`, `ontolite://conflicts`), `initialize.instructions`, curated `--toolset agent|full|readonly`, high-level agent verbs (`brief`, `recall`, `remember`), direct-write guardrails (`--actor`, `--no-certify`, `--no-delete`), zero-dep `ToolRegistry.to_openai_tools()` / `to_anthropic_tools()`, `ontolite <db> ingest`, `ontolite <db> review`, and ready-to-use `skills/ontolite-memory/SKILL.md`.
