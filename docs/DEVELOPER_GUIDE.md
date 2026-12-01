# OntoLite Developer Guide

A practical handbook for developers building domain ledgers, agent memory services, MCP servers, custom pipeline stages, or alternative storage backends on top of `ontolite`.

> **New to OntoLite?** Read the 2-minute quickstart in [`README.md`](../README.md) first. For internals and invariants, see [`docs/ARCHITECTURE.md`](ARCHITECTURE.md). For schema normalization rules, see [`docs/MODELING_GUIDELINES.md`](MODELING_GUIDELINES.md).

---

## 1. Mental Model

OntoLite separates **stable domain contracts** from **pluggable execution tiers** and the **storage backend**:

```text
Your App / AI Agent / MCP Client
  └── Service (Schema + Views + Events + Ops + Maintenance + MCP Tools)
        ├── Ontology & Queries (@interface, @entity, @relation, ObjectSet, kb.retrieve)
        ├── Governance (expected_revision OCC, ops.preview(), AccessPolicy, certified_by / pinned_by)
        ├── 8 Pluggable Stages (light -> balanced -> semantic -> max)
        └── Store Protocol (SQLiteStore today; Postgres / DuckDB / Graph later + export_snapshot)
```

Everything in Tier 0 core is **pure Python stdlib** with **zero background threads**.

---

## 2. Configuration Files (`ontolite.yaml`, `.toml`, `.json`)

OntoLite never auto-discovers hidden dotfiles; you pass a config path explicitly. `.yaml` / `.yml` works **out of the box with zero dependencies** (automatically upgrading to `PyYAML` if `pip install "ontolite[yaml]"` is installed). `.toml` uses stdlib `tomllib` on Python 3.11+.

### Example `ontolite.yaml`

```yaml
# Base settings shared by all profiles
store:
  backend: sqlite
  path: "${ONTOLITE_DB:-ledger.db}"
namespace: default
schema_mode: strict
vector_cache: false

tiers:
  level: balanced          # deterministic by default (free, offline, fast)
  cap_policy: downgrade    # "raise" (default) or "downgrade" if a stage exceeds max_tier

profiles:
  ci:
    store:
      path: ":memory:"
    tiers:
      level: light
      max_tier: light      # hard guarantee: zero embedding or LLM calls

  semantic:
    vector_cache: true
    tiers:
      level: semantic      # adds embeddings + PPR traversal + embedding rerank
      traversal: ppr
      reranker: embedding

  prod:
    vector_cache: true
    tiers:
      level: max
      contradiction: llm
      query_planner: llm_sql
```

### Loading in Python, Services, and CLI

```python
import ontolite

# 1. Direct KB instantiation from config + profile
with ontolite.open_from_config("ontolite.yaml", profile="ci") as kb:
    print(kb.level, kb.effective, kb.namespace)

# 2. Load only TierConfig (works with .yaml, .yml, .toml, or .json)
cfg = ontolite.TierConfig.from_file("ontolite.yaml", profile="semantic", embedder=my_embedder)
with ontolite.open("ledger.db", config=cfg, embedder=my_embedder) as kb:
    ...

# 3. Service instantiation from config
with svc.open_from_config("ontolite.yaml", profile="prod", llm=my_llm, embedder=my_embedder) as kb:
    ...
```

```bash
# 4. Same YAML config + profile in CLI and MCP server
ontolite ledger.db --config ontolite.yaml --profile ci readiness
ontolite mcp --db ledger.db --config ontolite.yaml --profile semantic --read-only
```

---

## 3. Modeling Your Ontology (`@interface`, `@entity`, `@relation`)

Define schemas with plain Python classes (cleanest default), `@dataclass`, or **Pydantic v2 `BaseModel`** (duck-typed with zero core import).

```python
from ontolite import Schema, entity, interface, prop, relation, source_priority

@interface(description="Shared expiration contract implemented by governance artifacts.")
class Expirable:
    expires_at: str = prop(index=True)

@entity(description="Security control")
class Control(Expirable):
    key: str = prop(identity=True, pattern=r"^[A-Z]{2}-\d{3}$")
    status: str = prop(
        default="active",
        index=True,
        enum=["active", "waived", "retired"],
        survivorship=source_priority("manual", "scanner"),
    )
    risk_score: int = prop(default=10, min=0, max=100)
    tags: list[str] = prop(default_factory=list, survivorship="union")

@entity(description="Vendor contract")
class Contract(Expirable):
    vendor_code: str = prop(index=True)

@entity(description="Owner team")
class Owner:
    email: str = prop(index=True)

# Relation endpoints can reference concrete types OR @interface names
@relation(type="OWNED_BY", from_types=["Expirable"], to_types=["Owner"], cardinality="many_to_one")
class OwnedBy:
    pass

SCHEMA = Schema.from_models([Expirable, Control, Contract, Owner, OwnedBy])
```

### Supported Field-Level Styles

Python doesn't allow `@decorator` syntax on class attributes, so OntoLite supports whichever model style your codebase already uses:

| Style | Example | When to use |
|---|---|---|
| **Plain class + `= prop(...)`** *(recommended)* | `status: str = prop(default="active", index=True, survivorship=...)` | Cleanest syntax when classes are ontology schemas (zero boilerplate). |
| **`@dataclass` + `field(metadata=...)`** | `status: str = field(default="active", metadata={"index": True, "survivorship": ...})` | When you also want instantiated Python `@dataclass` objects. |
| **Pydantic v2 `BaseModel` + `Field(...)`** | `status: str = Field(default="active", json_schema_extra={"index": True, "survivorship": ...})` | When you reuse existing Pydantic v2 request/domain models (`ontolite[pydantic]`). |
| **`Annotated[T, prop(...)]`** | `status: Annotated[str, prop(index=True, survivorship=...)] = "active"` | Works identically across plain classes, `@dataclass`, and Pydantic v2 models. |

Key benefits:
- `prop(identity=True)` marks business-key identity fields (auto-indexed, deterministically resolved at Tier 0 even when display names change); use `@entity(identity_fields=["region", "code"])` for composite keys.
- `prop(enum=..., min=..., max=..., pattern=...)` declares field value constraints checked on write and exported natively to Draft 2020-12 JSON Schema (`Schema.to_json_schema()` / `Schema.from_json_schema()`).
- `@interface` propagates properties, survivorship rules, and partial expression indexes to every implementing `@entity`.
- Evolve schemas safely at runtime with `kb.schema.patch(..., check_existing_data=True)` (atomic rollback on referential or live-data violations) and tiered schema maintenance (`kb.schema.propose_patch()` -> `kb.schema.apply_proposal(proposal, dry_run=True)`).
- Call `kb.schema.lint()` during tests or CI to catch missing cardinalities, unindexed hot fields, or modeling smells.

---

## 4. Querying with Composable Lazy `ObjectSet`

Avoid scattering raw SQL across application code. Compose queries using the backend-agnostic `ObjectSet` API (`kb.entities.of(...)` and `kb.entities.implementing(...)`):

```python
# Polymorphic query across Control + Contract (every implementer of Expirable)
expiring = (
    kb.entities.implementing("Expirable")
    .where({"expires_at": {"<": "2026-04-01"}})
    .order_by("expires_at")
)
for item in expiring.all():
    print(item.type, item.name, item.props["expires_at"])

# Multi-hop graph pivot (supports bi-temporal as_of / known_at!)
owners_of_active_controls = (
    kb.entities.of("Control")
    .where(status="active")
    .pivot("OWNED_BY", direction="out", target_type="Owner", as_of="2026-03-01T00:00:00Z")
)

# Set algebra: union, intersect, subtract
soc2_ctls = kb.entities.of("Framework").where(code="SOC2").pivot("MAPS_TO", direction="in", target_type="Control")
iso_ctls = kb.entities.of("Framework").where(code="ISO").pivot("MAPS_TO", direction="in", target_type="Control")
shared = soc2_ctls.intersect(iso_ctls).all()

# Export backend-agnostic query AST (JSON-serializable)
ast_dict = owners_of_active_controls.to_spec()
```

For SQL analytics over materialized views, use `kb.schema.create_view("Control")` and `kb.sql(f"SELECT ... FROM {kb.schema.view_name('Control')}")` — enforced read-only via SQLite's `set_authorizer()`.

---

## 5. Building a Governed Domain `Service`

`Service` bundles schema, SQL views, transaction-aware lifecycle events, governed read/write operations, passive maintenance, and MCP tools into one cohesive module:

```python
from ontolite import SecurityContext, Service, ValidationError

class ScopePolicy:
    def authorize(self, *, action: str, context: SecurityContext, resource=None) -> bool:
        if getattr(resource, "mode", None) == "read":
            return True
        return "ledger:write" in context.scopes

svc = Service(
    "compliance",
    schema=SCHEMA,
    schema_mode="strict",
    views=["Control", "Contract", "Owner"],
    policy=ScopePolicy(),
)

@svc.on("conflict.pin_blocked")
def on_pin_blocked(event):
    print("Blocked overwrite of pinned field:", event.target_id, event.data)

@svc.write(
    source="manual",
    idempotent=True,
    require_actor=True,
    reads=["Control"],
    writes=["Control"],
)
def update_control_status(
    kb,
    control_id: str,
    status: str,
    *,
    actor: str,
    expected_revision: int | None = None,
) -> dict:
    updated = kb.entities.update(
        control_id,
        props={"status": status},
        source="manual",
        expected_revision=expected_revision,  # Optimistic concurrency guard
    )
    return {"id": updated.id, "revision": updated.revision, "status": updated.props["status"]}

@svc.read(reads=["Control"])
def active_controls(kb) -> list[dict]:
    return [
        {"id": e.id, "name": e.name, "status": e.props.get("status")}
        for e in kb.entities.of("Control").where(status="active").all()
    ]
```

### Safe Dry-Run Preview Before Committing

Agents and UIs can validate and simulate any `@svc.write` operation with **zero committed mutations** and **zero delivered live events**:

```python
with svc.open("compliance.db") as kb:
    ops = svc.bind(kb)
    sec = SecurityContext(principal="ana", scopes=("ledger:write",))

    # Dry-run inside a rolled-back transaction
    preview = ops.preview("update_control_status", "control:mfa", "retired", actor="ana", security=sec)
    if preview.ok:
        print("Would emit events:", [e.name for e in preview.events])
        # Commit for real with idempotency_key
        ops.update_control_status(
            "control:mfa",
            "retired",
            actor="ana",
            security=sec,
            idempotency_key="req-42",
        )
```

---

## 6. Passive Maintenance & External Scheduling

`ontolite.open()` never starts background threads. Register maintenance jobs with `@svc.every(...)` or `@svc.cron(...)` (5-field UTC cron) and invoke them from your orchestrator (cron, Kubernetes CronJob, Temporal, GitHub Actions):

```python
@svc.every("6h", name="conflict_digest", mutate=False)
def digest(kb, dry_run: bool):
    return kb.maintenance.conflict_digest(limit=20)

@svc.cron("0 2 * * *", name="expire_controls")
def expire(kb, dry_run: bool):
    return kb.maintenance.expire(type="Control", field="expires_at", dry_run=dry_run)

# Called by your external scheduler:
with svc.open("compliance.db") as kb:
    report = svc.run_maintenance(kb, only_due=True, dry_run=False)
```

Watermarks (`maintenance:last_run:<task>`) live in `kb.meta` and advance **only on live runs** (`dry_run=False`).

---

## 7. Extending Pipeline Stages (`LLMClient`, `Embedder`, Custom Stages)

Every pipeline stage is a `@runtime_checkable` `Protocol` in `src/ontolite/protocols.py`. Plug in any model or custom stage without installing SDK lock-in:

```python
class MyLLM:
    model = "my-org-llm-v1"
    def generate(self, *, system: str, user: str, output: dict) -> dict:
        ...

class MyEmbedder:
    name = "my-embed-v1"
    def embed(self, texts: list[str]) -> list[list[float]]:
        ...

# Built-in zero-dependency OpenAI-compatible client for Ollama / vLLM / OpenAI:
from ontolite.adapters.local_llm import OpenAICompatibleEmbedder, OpenAICompatibleModel
```

Pass custom `Extractor`, `Resolver`, `ContradictionResolver`, `QueryPlanner`, `Seeder`, `Traverser`, `Reranker`, `AnswerabilityChecker`, or `SurvivorshipPolicy` directly into `ontolite.open(...)` or register reusable named modes via `ontolite.stages`.

---

## 8. Exposing Safe MCP Tools to AI Agents

Always hand read-only agents a **copied** `ToolRegistry` with `read_only=True`:

```python
from ontolite.tools import serve

registry = svc.tools(read_only=True)  # includes @svc.read ops + built-in read tools; blocks all writes
with svc.open("compliance.db") as kb:
    serve(kb, registry=registry, read_only=True)
```

Or run the CLI server directly:

```bash
ontolite mcp --db compliance.db --config ontolite.yaml --profile semantic --read-only
```

---

## 9. Swapping Storage Backends & Migrating Data

To move a workload from single-file SQLite to a multi-writer or distributed store later without changing your `@entity`/`@interface` models, `ObjectSet` queries, `Service` operations, or MCP tools:

1. **Implement `Store` + `StoreCapabilities` (`ontolite.protocols`):**
   ```python
   from ontolite import StoreCapabilities

   class PostgresStore:
       backend = "postgres"
       capabilities = StoreCapabilities(
           backend="postgres",
           transactions=True,
           bitemporal=True,
           fts=True,
           sql_views=True,
           multi_writer=True,
           optimistic_concurrency=True,
           single_file=False,
       )
       def connect(self, namespace: str):
           ...  # returns a StoreConnection

       def ops(self, db, namespace: str):
           ...  # optional: returns a 5-domain StoreOps repository facade (entities, relations, schema, records, search)
   ```
2. **Keep caller code portable:**
   - Check `kb.capabilities` instead of assuming SQLite internals.
   - Prefer `ObjectSet` (`.where()`, `.pivot()`, `.implementing()`) and `expected_revision` OCC on updates.
3. **Migrate logical history losslessly via `export_snapshot()` / `import_snapshot()`:**
   ```python
   with ontolite.open("legacy.db") as old_kb:
       snapshot = old_kb.export_snapshot(include_audit=True)  # format_version: 1 JSON dict

   with ontolite.open(new_store) as new_kb:
       new_kb.import_snapshot(snapshot)  # restores schema, interfaces, revisions, pins, certifications
   ```
