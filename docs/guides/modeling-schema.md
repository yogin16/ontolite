[`Docs`](../README.md) / Guides / **Modeling & Schema Design**

# Modeling & Schema Design

Declare your ontology as Python classes — plain classes, `@dataclass`, or **Pydantic v2 `BaseModel`** — with zero runtime lock-in. OntoLite stores schema definitions as data in `ol_entity_type` / `ol_relation_type` and materializes hot JSON fields via partial expression indexes and typed SQL views.

---

## 1. Entity + Relation vs. Scalar Property

Ask four questions before adding a scalar property to an entity:

1. Can it be **multi-valued** (`1:N` or `M:N`)?
2. Does it have its **own lifecycle, status, or attributes** (e.g., `Owner.active`, `Release.shipped_at`)?
3. Will anyone **query in reverse** (*"all controls mapped to ISO A.8.5"*)?
4. Does the link need its own **bi-temporal window, `certified_by` lock, or edge `props`**?

- If **any** answer is yes → model as a **first-class entity + `@relation`**.
- If **all four** are no (closed enums or pure scalar values like `currency="USD"`, `risk_score=40`) → keep as an **indexed scalar prop**.

---

## 2. Defining `@interface`, `@entity`, and `@relation`

```python
from ontolite import Schema, entity, interface, prop, relation, source_priority

HEALTH_LADDER = source_priority("sla_policy", "csm_lead", "support_lead", "crm_sync")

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
        survivorship=HEALTH_LADDER,
    )
    risk_score: int = prop(default=10, min=0, max=100)
    tags: list[str] = prop(default_factory=list, survivorship="union")

@entity(description="Owner team")
class Owner:
    email: str = prop(index=True)

# Endpoints accept concrete types OR @interface names
@relation(type="OWNED_BY", from_types=["Expirable"], to_types=["Owner"], cardinality="many_to_one")
class OwnedBy:
    pass

SCHEMA = Schema.from_models([Expirable, Control, Contract, Owner, OwnedBy])
```

### Supported Field Styles

| Style | Syntax | Best For |
|---|---|---|
| **Plain class + `= prop(...)`** *(recommended)* | `status: str = prop(default="active", index=True, survivorship=...)` | Cleanest schema definitions with zero boilerplate |
| **`@dataclass` + `field(metadata=...)`** | `status: str = field(default="active", metadata={"index": True})` | When you also instantiate Python dataclasses |
| **Pydantic v2 `BaseModel`** | `key: Annotated[str, prop(index=True)] = Field(pattern=r"^ACC-\d+$")` | Reusing existing Pydantic v2 models (`ontolite[pydantic]`) |
| **`Annotated[T, prop(...)]`** | Works identically across plain classes, dataclasses, and Pydantic v2 | Uniform metadata across mixed codebases |

> [!TIP]
> **Best practices across all ledgers:**
> - Mark business keys with `prop(identity=True)` (auto-indexed, deterministically resolved at Tier 0 even if names change); use `@entity(identity_fields=["region", "code"])` for composite keys.
> - Put upstream IDs (Salesforce, Vanta, Jira) in **`external_ids`**, not plain props.
> - Represent money in **integer minor units** (`arr_usd`, `gross_premium_cents`) and scores as bounded integers.
> - Bare `list[str]` without `prop(..., survivorship="union")` is rejected by `Schema.from_models` so multi-valued links default to `M:N` relations unless explicitly opted in.

---

## 3. Relation Cardinalities & Side-Named Links

Always declare explicit `cardinality` on `@relation(...)` or `kb.schema.define_relation(...)`:

| Preset | Shorthand | Underlying Cap (`max_outgoing` / `max_incoming`) | Example |
|---|---|---|---|
| `"many_to_many"` | `"M:N"` | `None` / `None` | `Control -[:MAPS_TO]-> Requirement` |
| `"many_to_one"` | `"N:1"` | `1` / `None` | `Evidence -[:REVIEWED_BY]-> Owner` |
| `"one_to_many"` | `"1:N"` | `None` / `1` | `Owner -[:OWNS]-> Control` |
| `"one_to_one"` | `"1:1"` | `1` / `1` | `Definition -[:VERIFIED_BY]-> Runbook` |
| Custom bounded | *(numeric)* | `max_outgoing=K, max_incoming=M` | `Owner -[:BACKUP_FOR]-> Control` (`max_incoming=2`) |

### Typed `.link.<side>` Handles

Stored entities expose ergonomic side-named relation handles derived from `@relation(from_=..., to=...)` (or custom `from_name=` / `to_name=`):

```python
with ontolite.open("ledger.db", schema=SCHEMA) as kb:
    sec_team = kb.entities.create(Owner(name="Security Team", email="sec@acme.io"))
    mfa = kb.entities.create(Control(name="MFA Everywhere", key="AC-001", expires_at="2027-01-01"))
    mfa.link.owner.set(sec_team, event_time="2026-01-15")

    owned = sec_team.link.expirables.all()
```

---

## 4. Schema Validation, Evolution & Linting

- **Field constraints & JSON Schema:** `prop(enum=..., min=..., max=..., pattern=...)` validates on write and exports natively to Draft 2020-12 JSON Schema (`Schema.to_json_schema()` / `Schema.from_json_schema()`).
- **Safe runtime evolution:** Evolve live schemas with `kb.schema.patch(..., check_existing_data=True)` (atomic rollback on live-data or referential violations) or tiered proposals (`kb.schema.propose_patch()` → `kb.schema.apply_proposal(proposal, dry_run=True)`).
- **Schema discovery (`suggest` / `approve`):** For schema-free KBs, inspect observed types with `kb.schema.suggest()` and promote them with `kb.schema.approve()`. Never call `approve()` over an already-typed `@entity` schema — call `kb.schema.create_view("EntityType")` instead.
- **Built-in smell linter (`kb.schema.lint()`):** Run in CI to flag `potential_unnormalized_ref` (`*_id`/`*_ref`/`*_by` string props), `unbounded_singular_relation`, and `multi_source_no_survivorship`.

---

[← Scenarios, Branching & Exports](../concepts/scenarios-and-exports.md) · [Next: Querying, Derived Rollups & Retrieval →](querying-and-retrieval.md)
