# OntoLite Design & Modeling Guidelines (Schema, Operations & Maintenance)

Everything teams build on top of `ontolite` falls into three surfaces: **Schema Design**, **Operations Design**, and **Maintenance Design**. This document defines OntoLite's opinionated baseline across all three pillars — and maps each opinion to its built-in SDK primitive.

All domain examples under `examples/` follow these guidelines.

---

## Pillar 1: Schema Design

### 1.1 The 4-Question Normalization Litmus Test (Entity + Relation vs. Scalar Prop)

Put **intrinsic, single-valued attributes** on the entity (`status`, `risk_rating`, `currency`, `arr_usd`, `sha256`). Put **cross-references, multi-valued links, and anything with its own identity, lifecycle, or certification** into `ol_relation` connecting first-class entities.

Ask four questions before adding a scalar property:
1. Can it be **multi-valued** (`1:N` or `M:N`)?
2. Does it have its **own lifecycle, status, or attributes** (e.g., `Owner.active`, `Release.shipped_at`, `Contact` changing jobs)?
3. Will anyone **query in reverse** (*"all controls mapped to ISO A.8.5"*, *"all policies under Binder `BND-001`"* )?
4. Does the link need its own **bi-temporal window, `certified_by` lock, or edge `props`**?

- If **any** answer is yes -> model as **first-class entity + `@relation`** (e.g., `Control -[:MAPS_TO]-> FrameworkRequirement -[:PART_OF_REGULATION]-> Regulation`, `Evidence -[:REVIEWED_BY]-> Owner`, `PolicyReturn -[:UNDERWRITTEN_UNDER]-> Binder`).
- If **all four** are no (closed enums or pure values like `currency="USD"`, `frequency="continuous"`, `channel="x_twitter"`) -> keep as an **indexed scalar property**.

### 1.2 Explicit Relation Cardinalities (`cardinality` & `max_outgoing`/`max_incoming`)

Always declare cardinality explicitly on `@relation(...)` or `kb.schema.define_relation(...)` using `cardinality="many_to_one"` / `"one_to_many"` / `"one_to_one"` / `"many_to_many"` (shorthand `"N:1"`, `"1:N"`, `"1:1"`, `"M:N"` and spaces like `"many to one"` also work). `ontolite`'s contradiction stage (`contradiction="warn"` or `"supersede"`) enforces these caps automatically while preserving `certified_by` locks:

| Relationship | `cardinality` preset | Underlying cap (`max_outgoing` / `max_incoming`) | Example |
|---|---|---|---|
| **Many-to-Many (`M:N`)** | `"many_to_many"` | `None` / `None` | `Control -[:MAPS_TO]-> FrameworkRequirement`, `VocSignal -[:PART_OF_TREND]-> VocTrend` |
| **Many-to-One (`N:1`)** | `"many_to_one"` | `1` / `None` | `FrameworkRequirement -[:PART_OF_REGULATION]-> Regulation`, `PolicyReturn -[:COVERS]-> Insured`, `Evidence -[:REVIEWED_BY]-> Owner` |
| **One-to-Many (`1:N`)** | `"one_to_many"` | `None` / `1` | `Owner -[:OWNS]-> Control`, `AgentPersona -[:ACCOUNTABLE_FOR]-> CustomerAccount` |
| **One-to-One (`1:1`)** | `"one_to_one"` | `1` / `1` | `Definition -[:VERIFIED_BY]-> Runbook` |
| **Custom Bounded (`K:M`)** | *(numeric)* | `max_outgoing=K`, `max_incoming=M` | `Owner -[:BACKUP_FOR]-> Control` (`max_incoming=2`) |

### 1.3 Advanced Structural Patterns

- **Self-referential hierarchies (`A -> A`):** Keep distinct legal entities separate with `reject_duplicate`, then connect them via `SUBSIDIARY_OF` (`from_max=1`), `REPORTS_TO` (`from_max=1`), or `DEPENDS_ON` (`M:N`) for group rollups.
- **Polymorphic endpoints:** Pass multiple entity types in `from_types` / `to_types` (e.g., `from_types=["Evidence", "Finding"], to_types=["Control", "SystemAsset"]`).
- **Reified event / join entities:** When a relationship joins **3+ entities** or has its own approval/testing workflow (e.g., `ControlTest` linking `Control + Auditor + Period + Evidence`), promote the event itself into an entity.
- **Relationship-scoped metadata:** Store attributes that belong to the link (`coverage="full"`, `rationale`, `net_premium_cents`) on `ol_relation.props`.
- **Parallel edges caveat:** Default `relation_id(src, type, dst)` hashes `(from_id, type, to_id)`. If two entities genuinely need multiple simultaneous edges of the same type, either promote the link target to an entity (preferred) or supply an explicit deterministic `id=...`.

### 1.4 Field-Level Ergonomics (`prop(...)` & `source_priority(...)`)

Colocate indexing, survivorship, and defaults directly on each field with `prop(...)` and reusable `source_priority(...)` ladders instead of duplicating `index=[...]` and nested dicts on `@entity(...)`:

```python
from ontolite import entity, prop, source_priority

HEALTH_LADDER = source_priority("sla_policy", "csm_lead", "support_lead", "crm_sync")

@entity()
class CustomerAccount:
    key: str = prop(index=True)
    health_status: str = prop(index=True, survivorship=HEALTH_LADDER)
    renewal_date: str = prop(default="", index=True)
    social_handles: list[str] = prop(default_factory=list, survivorship="union")
    account_notes: str = prop(default="", survivorship="longest")
```

If you already use **Pydantic v2 `BaseModel`**, wrap field markers in `Annotated[T, prop(...)]` so Pydantic keeps full control of `Field(...)` constraints, `Literal[...]`, validators, and JSON Schema while `Schema.from_models` reads `__pydantic_fields__` / `model_fields`, `FieldInfo.metadata`, and `json_schema_extra` with zero core dependency on `pydantic`:

```python
from typing import Annotated, Literal
from pydantic import BaseModel, Field
from ontolite import entity, prop, source_priority

@entity()
class CustomerAccount(BaseModel):
    key: Annotated[str, prop(index=True)] = Field(pattern=r"^ACC-\d+$")
    health_status: Annotated[
        Literal["green", "yellow", "red"],
        prop(index=True, survivorship=HEALTH_LADDER),
    ] = "green"
    arr_usd: int = Field(default=0, ge=0)
    social_handles: Annotated[list[str], prop(survivorship="union")] = Field(default_factory=list)
```

- Bare `list[str]` without `prop(..., survivorship="union")` is still rejected by `Schema.from_models` so multi-valued links default to `M:N` relations unless explicitly opted in as a union JSON array.
- Give domain entities an indexed `key: str = prop(index=True)` (`CON-007`, `REQ-001`, `EVD-001`, `POL-1001`, `BND-001`, `ACC-001`, `TRD-001`, `MOM-001`) backed by deterministic entity IDs (`ontolite.entity_id("Control", key)`).
- Store upstream keys (`ledger_key`, Salesforce IDs, Vanta IDs, MGA policy numbers) in **`external_ids`** for O(1) indexed resolution rather than plain string props.
- Represent money in **integer minor units** (`gross_premium_cents: int`, `arr_usd: int`) and scores as bounded integers (`sentiment_score: int`) to avoid floating-point drift in SQL rollups.
- Never shadow reserved `ol_entity` columns (`id`, `name`, `domain`, `type`, `aliases`, `external_ids`, `source_times`).

### 1.5 Built-In Schema Smell Linter (`kb.schema.lint()`)

Run `kb.schema.lint()` in CI or `run_maintenance()` to catch common modeling smells automatically:
- `potential_unnormalized_ref` — scalar string props ending in `_id`, `_ref`, or `_by`.
- `unbounded_singular_relation` — singular-sounding relations (`OWNS`, `PART_OF*`, `ACCOUNTABLE_FOR`, `EMITTED_BY`, `REVIEWED_BY`, `COLLECTED_BY`, `UNDERWRITTEN_UNDER`, `OCCURS_FOR`, `COVERS`) declared with `from_max=None, to_max=None`.
- `multi_source_no_survivorship` — entity types receiving writes from `>= 2` distinct sources without explicit `survivorship` rules.

---

## Pillar 2: Operations Design

### 2.1 Source Authority Ladder & Governed Mutations

- Declare per-field `survivorship` rules on every multi-source golden entity:
  - `source_priority` for authority ladders (`["sla_policy", "cco_review", "auditor", "vanta", "scanner"]` or `["finance_adj", "carrier_pas", "mga_bordereaux"]`).
  - `most_recent_source_time` for monotonic status/timestamps backed by `source_times`.
  - `longest` for qualitative descriptions (`control_notes`, `recommended_talk_track`, `account_notes`, `verbatim`).
  - `union` for additive JSON arrays (`social_handles`).
  - `first_write` for immutable origin facts.
- Wrap high-stakes mutations atomically inside `with kb.batch():` combining entity update + **`kb.entities.pin()`** + **`kb.relations.certify()`** + **`kb.decisions.create()`** + **`kb.comments.add()`**.
- Reserve a dedicated top-priority `"sla_policy"` source for automated lifecycle expiry transitions so they can unpin expiring statuses while immutable hashes (`sha256`) stay permanently locked.

### 2.2 Identity Resolution & Do-Not-Merge Guardrails

- Consolidate confirmed duplicates via `kb.entities.merge(keep, drop, reason=...)` (atomically retargets all relations and supports `unmerge`).
- Permanently protect look-alike distinct legal entities (e.g., `"Acme Logistics"` vs. `"Acme Logistics UK"`, `"Acme Global"` vs. `"Acme Global EU"`) via `kb.entities.reject_duplicate(left, right, reason=...)`.

### 2.3 Two-Axis Bi-Temporal Truth & Neighborhood Reads (`kb.neighborhood()`)

- Always pass `event_time` when business effective time differs from ingestion time (backdated endorsements, retroactive audit findings, social capture timestamps).
- Use **`kb.neighborhood(entity_id, as_of=..., known_at=..., relation_types=...)`** to reconstruct an entity together with all its 1-hop incoming/outgoing relations and hydrated neighbor entities at the exact same `(as_of, known_at)` point in time — instead of issuing 5–7 manual `relations.list` + `entities.get` queries.

### 2.4 Immutable Period Checkpoints (`kb.checkpoint()`)

- Use **`kb.checkpoint(name, prev_name=..., snapshot_path=...)`** for month-end closes, quarterly attestations, and weekly VoC baselines. In one call it records `checkpoint:<name>` in `kb.meta`, computes `kb.diff(prev_ts, now)`, and writes a consistent SQLite backup via `kb.backup(snapshot_path)`.

### 2.5 Materialized SQL Views & Read-Only Copilot Surfaces

- Always materialize typed views with **`kb.schema.create_view("EntityType")`** (never call `kb.schema.approve()` on an already-typed `@entity` schema; `suggest()`/`approve()` is strictly for schema-free discovery).
- Query views through `kb.sql(...)` (sandboxed via `sqlite3.Connection.set_authorizer()`).
- Build domain MCP tool surfaces by copying **`default_registry.copy()`** and registering `read_only=True` domain brief tools alongside **`kb.check_answerable(...)`** abstention checks.

### 2.6 Declarative Operations, Lifecycle Hooks & Event-Driven Services (`ontolite.ops`, `ontolite.events`, `ontolite.Service`)

Instead of repeating `with kb.batch():`, `ol_audit` logging, idempotency checks, and manual `ToolRegistry` registration in every domain service, use the decorator-first contracts:

- **Transaction-aware lifecycle events (`kb.on(...)` / `kb.events`):** Subscribe with glob patterns (`"entity.*"`, `"conflict.*"`, `"relation.certified"`, `"checkpoint.created"`, `"op.*"`, `"maintenance.*"`). Events emitted inside `with kb.batch():` buffer until `COMMIT` and are dropped cleanly on `ROLLBACK`.
- **Governed operations (`ontolite.ops.Ops`):** Decorate mutations with `@ops.write(source=..., atomic=True, audit=True, idempotent=True, require_actor=True)` and queries with `@ops.read(expose_mcp=True)`. Add `@ops.before(...)` guards, `@ops.after(...)` / `@ops.on_error(...)` hooks, optional Pydantic v2 `BaseModel` argument validation, and auto-export to MCP via `ops.register_tools(registry, read_only=True)`.
- **Unified service blueprint (`ontolite.Service`):** Compose `schema`, `views`, `@svc.on(...)`, `@svc.on_open`, `@svc.write(...)`, `@svc.read(...)`, `@svc.every(...)` / `@svc.cron(...)`, and `svc.tools(read_only=True)` into a single domain service contract (`with svc.open(path) as kb:`).

---

## Pillar 3: Maintenance Design

`ontolite` is strictly passive — `ontolite.open()` spawns zero background threads. Declare recurring jobs with **`ontolite.maintenance.Maintenance`** (`@maint.every("6h")`, `@maint.cron("0 2 * * *")`, `@maint.on("conflict.*")`, plus `Maintenance(defaults=True)` for baseline hygiene) and trigger `maint.run(kb, only_due=True, dry_run=...)` from cron, Temporal, or Kubernetes CronJobs. Watermarks (`maintenance:last_run:<task>`) advance only on live runs (`dry_run=False`).

Built-in maintenance primitives called inside your tasks:

1. **Lifecycle Expiry & Auto-Unpin — `kb.maintenance.expire(...)`**
   Finds active entities past `date_field` (`expires_at`, `valid_until`), transitions status using `source="sla_policy"` (or domain authority), optionally unpins expiring operational fields on the entity itself (`unpin_fields=["status"]`, keeping `sha256` pinned), retires expired links (`retire_relations=["WAIVES"]`), and auto-unpins locked fields on related targets (`unpin_related={"WAIVES": ["status"]}` or `{"OCCURS_FOR": ["health_status"]}`).
2. **SLA Breach / Overdue Escalation — `kb.maintenance.overdue(...)`**
   Returns active entities past `due_field` (`due_date`, `sla_due_at`), sorted by severity/urgency rank (`p0`/`critical` -> `p3`/`low`) then due date.
3. **Orphan & Offboarded-Actor Hygiene — `kb.maintenance.orphans(...)`**
   Detects entities missing an active link of `relation_type` (`unlinked`) OR linked solely to inactive counterparties where `actor_active_field` is `False` (`inactive_linked`) — catching orphaned controls, offboarded owners, and unmapped framework clauses in one call.
4. **Pin & Survivorship Conflict Digest — `kb.maintenance.conflict_digest(...)`**
   Surfaces recent `pinned_kept`, `survivorship_kept`, and `reject_new` events from `ol_audit` so operators see whenever automated scanners, CRM syncs, or MGA resends collide with human locks.
5. **Core Graph Hygiene Composition**
   Combine `kb.schema.lint()`, `kb.readiness()`, `kb.contradictions.list()`, `kb.maintenance.duplicates()` (automatically honoring `reject_duplicate`), `kb.maintenance.dedupe_relations(dry_run=...)`, `kb.maintenance.decay()`, and `kb.maintenance.prune()` (protecting certified locks).
