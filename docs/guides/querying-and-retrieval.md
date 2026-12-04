[`Docs`](../README.md) / Guides / **Querying, GraphViews & Retrieval**

# Querying, GraphViews & Retrieval

OntoLite gives you five complementary, pure-stdlib query surfaces over the same SQLite graph — from typed boolean filters, declarative `GraphView` projections, and grouped rollups to scoped bi-temporal snapshots, hybrid graph-RAG retrieval, and sandboxed SQL views.

---

## 1. Typed `EntitySet`, `refs(Model)` Boolean DSL & Grouped Rollups

`kb.entities.of(...)` and `kb.entities.implementing(...)` return lazy, immutable `EntitySet` builders with four orthogonal verbs: **`.where()`**, **`.pivot()`**, **`.include()`**, and **`.rollup()`** — compiling to parameterized SQLite queries and serializing to JSON AST via `.to_spec()`:

```python
from ontolite import refs

# Typed boolean OR / NOT / prefix / substring filters with IDE validation
c = refs(Control)
flagged = (
    kb.entities.of(Control)
    .where(((c.status == "waived") | (c.risk_score >= 80)) & ~c.key.prefix("DEV-"))
    .order_by(c.risk_score.desc())
    .all()
)

# Case-sensitive substring, case-insensitive icontains, and JSON array contains
lead_ctls = kb.entities.of(Control).where(c.summary.icontains("lead")).all()
tier1_ctls = kb.entities.of(Control).where(c.tags.contains("tier1")).all()

# Read-only batched link rollups (.rollup() / .with_derived()) & inline eager hydration (.include())
enriched = (
    kb.entities.of(Control)
    .where(status="active")
    .include("owner", "OWNED_BY", direction="out", many=False)
    .rollup("req_count", "MAPS_TO", direction="out", agg="count")  # count | names | ids
    .all()
)

# Grouped aggregations without dropping down to raw SQL
counts = kb.entities.of(Control).count_by("status")
# -> {"active": 42, "waived": 5}

by_status = kb.entities.of(Control).group_by(
    "status",
    agg={"count": "*", "total_risk": ("sum", "risk_score"), "max_risk": ("max", "risk_score")},
)

# Polymorphic @interface queries, bi-temporal pivots & set algebra
expiring = kb.entities.implementing("Expirable").where({"expires_at": {"<": "2026-04-01"}}).all()
soc2 = kb.entities.of("Framework").where(code="SOC2").pivot("MAPS_TO", direction="in", target_type="Control")
iso = kb.entities.of("Framework").where(code="ISO").pivot("MAPS_TO", direction="in", target_type="Control")
shared = soc2.intersect(iso).all()
```

---

## 2. Declarative `GraphView` Projections (`kb.views`)

Declare a typed multi-hop view once and hydrate root entities plus incoming/outgoing neighbors (and optional edge metadata via `EdgeHop`) in batched SQL queries with **zero N+1 round-trips**:

```python
from typing import Optional
from ontolite import GraphView, hop, refs

class ControlDossier(GraphView):
    root: Control
    owner: Optional[Owner] = hop("OWNED_BY", direction="out")
    requirements: list[Requirement] = hop("MAPS_TO", direction="out")
    evidence: list[Evidence] = hop("PROVES", direction="in", include_edge_props=True)

q = refs(ControlDossier)
dossiers = (
    kb.views.of(ControlDossier)
    .where(q.root.status == "active")
    .order_by(q.risk_score.desc())
    .all()
)
for d in dossiers:
    print(d.root.name, d.owner.name if d.owner else None, [e.props["coverage"] for e in d.evidence])

# Hydrate a single dossier by root ID
one = kb.views.get(ControlDossier, "control:mfa-everywhere")
```

---

## 3. Scoped Bi-Temporal Time-Travel (`kb.at(...)`)

Pin a read-only bi-temporal clock once so every entity read, `EntitySet`, `GraphView`, `neighborhood()`, and `retrieve()` shares the exact same `(as_of, known_at)` timeline without repeating parameters:

```python
q1 = kb.at(as_of="2026-03-01T00:00:00Z", known_at="2026-03-15T00:00:00Z")

control = q1.entities.get("control:mfa-everywhere")
dossier = q1.views.get(ControlDossier, "control:mfa-everywhere")
hood = q1.neighborhood("control:mfa-everywhere", relation_types=["OWNED_BY", "MAPS_TO"])
ctx = q1.retrieve("MFA control owner", grounding=True).context

# Consistent history verb across both entities & relations
ent_history = kb.entities.history("control:mfa-everywhere")
rel_history = kb.relations.history(hood.outgoing[0].id)
```

> [!NOTE]
> `kb.at(...)` returns a read-only `TemporalKB` view — calling `.create()`, `.update()`, `.delete()`, `.remember()`, or `.batch()` on it raises `ValidationError(code="read_only")`.

---

## 4. Hybrid Retrieval, Progressive Disclosure & Ontology Grounding

`kb.retrieve()`, `kb.brief()`, and `kb.recall()` share a unified **`max_tokens`**, **`detail`** (`"compact"` | `"summary"` | `"full"`), and **`grounding`** (`True` / `False`) vocabulary and return typed dataclasses (`Retrieval`, `BriefResult`, `RecallResult`):

| Level | `detail=` Value | Behavior |
|---|---|---|
| **L0** | `"compact"` | Lightweight `{id, type, name}` items + tight token budget (`400` tokens) |
| **L1** | `"summary"` *(default)* | Full `Entity` / `Relation` records + balanced context (`1500` tokens) |
| **L2** | `"full"` | Expanded budget (`3000` tokens) + zero-LLM `## Ontology grounding` + `## Review comments` |

```python
# L0 compact scan -> BriefResult (supports both .context and ["context"])
scan = kb.brief("MFA", detail="compact", max_tokens=500)

# L1 summary with explicit deterministic zero-LLM ontology grounding -> RecallResult
summary = kb.recall("Who owns MFA Everywhere?", detail="summary", max_tokens=1200, grounding=True)
print(summary.answerable, summary.context)

# L2 full dossier (automatically enables ontology grounding + review comments)
deep = kb.recall("Who owns MFA Everywhere?", detail="full")

# Direct retrieve() with stage override
ret = kb.retrieve("MFA control owner", traversal="ppr", detail="full", grounding=True)
```

### Abstention & Answerability

```python
ans = kb.check_answerable("What is Acme's Q4 revenue?")
if not ans.answerable:
    print("Abstain:", ans.reason)
```

---

## 5. Sandboxed Read-Only SQL Analytics

Materialize typed SQL views over JSON properties and query them safely through `kb.sql()` (enforced strictly read-only via `sqlite3.Connection.set_authorizer()`):

```python
view = kb.schema.create_view("Control")  # e.g., v_control
rows = kb.sql(
    f"SELECT status, COUNT(*) AS n, AVG(risk_score) AS avg_risk FROM {view} GROUP BY status"
)
```

---

[← Modeling & Schema Design](modeling-schema.md) · [Next: Scenarios & Staging Branches →](branching-and-staging.md)
