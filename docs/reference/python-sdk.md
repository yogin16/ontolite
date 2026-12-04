[`Docs`](../README.md) / Reference / **Python SDK**

# Python SDK Reference

Complete reference for the `ontolite` Python SDK (`v0.3.0`), `where` filter operators, 8-stage tier modes, error hierarchy, and tenancy model.

---

## Opening a Database

```python
import ontolite
from ontolite import SQLiteStore

with ontolite.open("definitions.db") as kb: ...
with ontolite.open(":memory:") as kb: ...
with ontolite.open(SQLiteStore("definitions.db")) as kb: ...
with ontolite.open("memory.db", preset="coding-agent") as kb: ...
with ontolite.open_from_config("ontolite.yaml", profile="semantic", embedder=my_embedder) as kb: ...
```

### Pluggable `open(...)` Parameters

| Parameter | Used For | Not Used For |
|---|---|---|
| `llm` | LLM stage modes (`extraction="llm"`, `resolver="llm"`, `contradiction="llm"`, `query_planner="llm_plan"`/`"llm_sql"`, `reranker="llm"`, `answerability="llm"`) | Deterministic stages (`regex`, `rules`, `default`, `fuzzy`, `bm25`, `bfs`, `ppr`, `lexical`) |
| `embedder` | Embedding modes (`resolver="embedding"`, `seeds="embeddings"`, `reranker="embedding"`) & `reindex_embeddings()` | Writing SQL or mutating relations |
| `extractor` | Custom `kb.insert.text(...)` extractor | Structured `insert.facts` |
| `resolver` | Matching mentions (`exact`, `default`, `fuzzy`, `embedding`, `llm`, or custom `Resolver`) | Explicit IDs you already supplied |
| `contradiction` | Rival handling (`off`, `warn`, `supersede`, `llm`, or custom `ContradictionResolver`) | Breaking `certified_by` locks |
| `survivorship` | Default or per-field `SurvivorshipPolicy` / strategy map | Overriding `pinned_by` locks unless `override_pins=True` |
| `store` / `path` | Persistence (`SQLiteStore` or custom `Store` + `StoreOps`) | IDs, bi-temporal rules, or retrieval semantics |
| `blob_store` | Unstructured binary/text storage for `kb.media` (`SQLiteBlobStore` default, `LocalBlobStore` sharded sidecar, or custom `BlobStore`) | Structured entity/relation tables |
| `actions` | Plain Python `def` / `@action` functions (`[fn1, fn2]`) or an `Actions` registry bound to `kb.actions` | Automatic background execution (always passive) |

---

## Canonical Resource & Verb Map

Every `kb.<resource>` surface follows consistent, predictable verbs across the SDK, CLI, and MCP:

| Resource | Create / Write | Read / List | History / Diff | Governance / Lifecycle |
|---|---|---|---|---|
| `kb.entities` | `create`, `update`, `delete` | `get`, `list`, `iterate`, `count`, `of(Model)` | `history` (`versions`), `evidence` | `pin` / `unpin`, `merge` / `unmerge`, `reject_duplicate` |
| `kb.relations` | `create`, `update`, `delete` | `get`, `list`, `iterate` | `history` (`versions`, `revisions`), `evidence` | `certify` / `uncertify` |
| `kb.branches` | `create` | `get`, `list`, `open` | `diff` | `promote`, `delete`, `Branch.propose()`, `Branch.discard()` |
| `kb.proposals` | `open` | `get`, `list` | `diff(id, detailed=...)`, `detailed_diff` | `check`, `review`, `approve`, `request_changes`, `comment`, `merge`, `close` |
| `kb.media` | `put`, `delete` | `get`, `list`, `read_bytes`, `read_text`, `chunks`, `search` | `history` (`versions`), `citations` | `attach`, `extract`, `gc`, `stats` |
| `kb.wiki` | `write`, `delete` | `read`, `ls`, `glob`, `grep`, `exists`, `index` | `history` (`versions`), `backlinks` | `pin` / `unpin`, `materialize` |
| `kb.actions` | `register`, `register_many`, `trigger`, `enqueue` | `get`, `list` (`catalog`), `triggers`, `pending` | `preview` (rolled-back dry-run) | `call`, `drain`, `retry`, `ack`, `purge_queue`, `unregister` |
| `kb.schema` | `define`, `define_relation`, `define_interface`, `patch` | `view_name`, `implementers`, `to_json_schema` | `propose`, `lint` | `apply`, `create_view` |
| `kb.export` | `wiki`, `graph`, `snapshot`, `backup` | `html`, `mermaid`, `dot` | — | Strictly one-way projections |

> **Attribution parameter convention:** Human attribution uses `by=` across `entities.pin`, `relations.certify`, `comments.add`, `wiki.pin`, and `proposals.{review,approve,request_changes,comment,merge,close}` (`actor=` is also accepted seamlessly on `proposals.*`, `branches.promote`, `actions.*`, and CLI `--by` / `--actor`).

---

## Deterministic IDs

```python
ontolite.entity_id("Definition", "Active user")                 # "definition:active-user"
ontolite.entity_id("Company", "Acme, Inc.")                     # "company:acme"
ontolite.entity_id("Language", "C++")                           # "language:c-plus-plus"
ontolite.relation_id("definition:active-user", "defines", "metric:distinct-user")
ontolite.preference_id("person:maya", "preference", "wording", "page:active-user")
ontolite.decision_id("person:maya", "Adopt the 28 day definition")
ontolite.normalize_rel_type("works at")                         # "WORKS_AT"
```

---

## Writing Data (`insert`, `batch`, `remember`)

```python
# Atomic multi-table upsert across entities, relations, preferences, and decisions
res = kb.insert.facts(
    {
        "entities": [{"id": "definition:active-user", "type": "Definition", "name": "Active user", "props": {"authority": 0.8}}],
        "relations": [{"from_entity": "definition:active-user", "type": "DEFINES", "to_entity": "metric:distinct-user", "event_time": "2026-10-01"}],
        "preferences": [{"subject": "person:maya", "key": "wording", "value": "definition:active-user", "stance": "preference"}],
        "decisions": [{"title": "Keep 28-day window", "actor": "person:maya", "rationale": "Matches dashboard."}],
    },
    event_time="2026-10-01",
    source="jira",
    resolver="default",
    contradiction="warn",
    schema_mode="warn",
)

# 2-phase prepare -> commit unstructured text extraction & source replacement
kb.insert.text("Maya owns the active user definition.", source_id="notes/1", extraction="rules")
kb.insert.replace_source("notes/1", updated_text)  # preserves certified facts & comments

# Atomic transaction block (buffers EventBus events until commit; drops on rollback)
with kb.batch():
    ...

# Agent convenience verb (kind="fact" | "text" | "decision" | "preference" | "note")
kb.remember(...)
```

---

## Entities, `where` Operators & `ObjectSet`

```python
e = kb.entities.create("Active user", "Definition", domain="growth", props={"origin": "learned"}, source="manual")
e = kb.entities.create(Company(name="Acme Corp", key="ACME", tier="enterprise"))
kb.entities.get(e.id, as_of="2026-10-01", known_at="2026-10-15")
kb.entities.versions(e.id)
kb.entities.update(e.id, props={"origin": "modeled"}, source="manual", expected_revision=e.revision)
kb.entities.delete(e.id)

# Human pins, resolution candidates, reversible merge/unmerge & do-not-merge locks
kb.entities.pin(e.id, ["text"], by="maya")
kb.entities.unpin(e.id, ["text"])
kb.entities.candidates("AU", type="Definition", external_ids={"key": "DEF-14"}, limit=10)
kb.entities.merge("definition:active-user", "definition:au", reason="same term")
kb.entities.unmerge(merge_id)
kb.entities.reject_duplicate("company:acme-us", "company:acme-uk", reason="distinct legal entities")
kb.entities.rejected_duplicates()
kb.entities.allow_duplicate("company:acme-us", "company:acme-uk")
kb.entities.evidence(e.id, limit=50)
```

### `where` Filter Operators & Typed `refs(Model)` DSL

| Operator | Dict Example | Typed `refs(Model)` Example | Notes |
|---|---|---|---|
| Exact scalar | `{"tier": "enterprise"}` | `c.tier == "enterprise"` | Equality |
| Comparison | `{"value": {">=": 100, "<": 500}}` | `(c.value >= 100) & (c.value < 500)` | `>=`, `>`, `<=`, `<`, `!=` |
| Boolean logic | `{"$or": [...]}`, `{"$not": {...}}` | `(a \| b) & ~c` | Composable `&`, `\|`, `~` |
| Membership | `{"status": {"in": ["active", "waived"]}}` | `c.status.in_(["active", "waived"])` | `in`, `nin` (`not_in`) |
| Presence / prefix | `{"ticker": {"exists": True}}`, `{"key": {"prefix": "AC-"}}` | `c.ticker.exists()`, `c.key.prefix("AC-")` | Wildcards escaped automatically |
| Substring | `{"summary": {"substring": "Lead"}}`, `{"summary": {"icontains": "lead"}}` | `c.summary.substring("Lead")`, `c.summary.icontains("lead")` | Case-sensitive & case-insensitive string search |
| Array contains | `{"tags": {"contains": "soc2"}}` | `c.tags.contains("soc2")` | Uses `json_each` on JSON arrays |

### Public `EntitySet`, `GraphView` & Scoped `kb.at(...)`

```python
from ontolite import GraphView, hop, refs

c = refs(Company)
qs = (
    kb.entities.of(Company)                            # or kb.entities.implementing("Expirable")
    .where(((c.tier == "enterprise") | (c.arr_cents >= 100_000)) & ~c.key.prefix("TEST-"))
    .order_by(c.arr_cents.desc())
    .include("owner", "OWNED_BY", direction="out", many=False)
    .rollup("headcount", "WORKS_AT", direction="in", agg="count")      # count | names | ids (alias: with_derived)
)
qs.all() / qs.first() / qs.count() / qs.aggregate("sum", "arr_cents")
qs.count_by("tier")
qs.group_by("tier", agg={"count": "*", "total_arr": ("sum", "arr_cents")})
qs.list(limit=20, cursor=None)
qs.pivot("WORKS_AT", direction="in", target_type="Person", as_of="2026-01-01")
qs.union(other) / qs.intersect(other) / qs.subtract(other)
qs.to_spec()

# Declarative batched GraphView hydration (zero N+1 queries)
class CompanyDossier(GraphView):
    root: Company
    contracts: list[Contract] = hop("FOR_COMPANY", direction="in", include_edge_props=True)

kb.views.of(CompanyDossier).where(refs(CompanyDossier).root.tier == "enterprise").all()
kb.views.get(CompanyDossier, "company:acme")

# Read-only scoped bi-temporal view (threads as_of / known_at everywhere)
q1 = kb.at(as_of="2026-03-01", known_at="2026-03-15")
q1.entities.get("company:acme")
q1.views.get(CompanyDossier, "company:acme")
q1.neighborhood("company:acme")
q1.retrieve("Acme contracts", grounding=True)
```

---

## Relations, Governance Records & Schema

```python
# Relations & typed side-named handles
rel = kb.relations.create("person:ada", "WORKS_AT", "company:acme", event_time="2024-01-15", props={"role": "CTO"}, confidence=0.95)
kb.relations.get(rel.id)
kb.relations.list(from_entity="person:ada", type="WORKS_AT", as_of="2025-01-01", known_at="2025-02-01")
kb.relations.revisions(rel.id)
kb.relations.update(rel.id, props={"role": "Chief Architect"}, expected_revision=rel.revision)
kb.relations.certify(rel.id, by="steward:maya")
kb.relations.uncertify(rel.id)
kb.relations.delete(rel.id)
kb.relations.evidence(rel.id)

msa.link.company.set(acme, event_time="2026-01-15")
acme.link.contracts.all()

# Preferences, Decisions & Comments
kb.preferences.create("person:maya", "test_runner", "pytest -q", stance="preference", strength=0.9)
kb.decisions.create("Keep SQLite JSON TEXT", actor="person:maya", rationale="3.38+ compat", status="accepted")
kb.comments.add("definition:active-user", "Dedup across mobile too.", by="person:maya")

# Schema & JSON Schema
kb.schema.define("Definition", aliases=["def"], synonyms=["metric term"], props={"text": "string"}, required=["text"], index=["origin"])
kb.schema.define_relation("DEFINES", from_types=["Definition"], to_types=["Metric"], cardinality="many_to_one")
kb.schema.create_view("Definition")
kb.schema.lint()
kb.schema.patch(entities=[...], check_existing_data=True)
proposal = kb.schema.propose_patch(min_nodes=3)
kb.schema.apply_proposal(proposal, dry_run=True, allow_strengthening=False)
js = kb.schema.to_json_schema()
reloaded = ontolite.Schema.from_json_schema(js)
```

---

## Retrieval, Branching, Exports & Maintenance

```python
kb.entities.history(e.id)                              # unified revision history (alias: versions)
kb.relations.history(rel.id)                           # unified revision history (alias: versions / revisions)
kb.schema.propose(min_nodes=3)                         # unified schema proposal (alias: propose_patch)
kb.schema.apply(proposal, dry_run=True)                # unified apply/preview (alias: apply_proposal)

# Retrieval, progressive disclosure (detail="compact"|"summary"|"full") & analytics
found = kb.retrieve("what is an active user", depth=2, k=10, max_tokens=1500, detail="full", grounding=True)
kb.brief(topic="Auth Service", since="2026-11-01", limit=8, detail="compact", max_tokens=500)   # -> BriefResult
kb.recall("Who owns Auth Service?", detail="full", max_tokens=2000, grounding=True)              # -> RecallResult
kb.check_answerable("staff size by ad spend", as_of="2026-11-10", depth=3)
kb.neighborhood("company:acme", as_of="2026-06-01", known_at="2026-06-15")
kb.diff("2026-11-01", "2026-11-25")
kb.readiness()
kb.checkpoint("q4-close", prev_name="q3-close", snapshot_path="q4.db")
kb.sql("SELECT id, name FROM v_company WHERE tier = ?", ["enterprise"])
kb.audit.list(stage="contradiction", limit=50)
kb.usage.hit("definition:active-user")

# Scenarios, fluent staging branches & unified kb.export namespace
with kb.scenario("reorg") as sim: ...
with kb.branches.create("ingest-q2", path="staging.db") as br:
    diff = br.diff()                                   # BranchDiff (created/revised/retired + conflicts)
    res = br.promote(on_conflict="respect_locks", dry_run=False, actor="steward:ana")
    br.discard()                                       # optional cleanup
kb.branches.list() / kb.branches.get("ingest-q2") / kb.branches.open("ingest-q2") / kb.branches.delete("ingest-q2")

# Pull-request-style change proposals (`kb.proposals` & `br.propose(...)`)
pr = br.propose(title="Q2 Ingest", author="agent:bot", reviewers=["steward:ana"])   # or kb.proposals.open("ingest-q2", ...)
kb.proposals.list(status="open") / kb.proposals.get(pr.id) / kb.proposals.diff(pr.id, detailed=True)
kb.proposals.check(pr.id)
kb.proposals.approve(pr.id, body="LGTM", by="steward:ana")                          # or review/request_changes/comment
kb.proposals.merge(pr.id, on_conflict="respect_locks", by="steward:ana", require_approvals=1, discard_branch=True)
kb.proposals.close(pr.id, by="steward:ana", reason="Superseded")

# Palantir-style MediaSet (`kb.media` & read-only `kb.at(...).media`)
item = kb.media.put("doc:acme-msa", text="Section 9: Liability cap is 24 months.", mime_type="text/plain", title="Acme MSA")
kb.media.put("pdf:scan-01", path="scan.pdf", mime_type="application/pdf")      # or data=b"...", uri="s3://..."
kb.media.get("doc:acme-msa", as_of="2026-06-01")                               # -> MediaItem (with .ref: MediaRef)
kb.media.read_bytes("pdf:scan-01") / kb.media.read_text("doc:acme-msa")
kb.media.list(mime_type="text/*", limit=50)
kb.media.versions("doc:acme-msa")                                              # alias: history()
kb.media.chunks("doc:acme-msa")                                                # -> list[MediaChunk]
kb.media.search("Liability cap", mime_type="text/*")                           # FTS5 BM25 over chunks
kb.media.attach(contract, "doc:acme-msa", chunk_id=chunks[0].id, confidence=0.98)
kb.media.extract("doc:acme-msa", extraction="rules")                           # 2-phase extraction -> facts + ol_evidence
kb.media.citations("doc:acme-msa")                                             # linked entities, relations & evidence
kb.media.delete("doc:acme-msa")                                                # non-destructive retirement
kb.media.gc(dry_run=True, include_replaced=False)                              # unreferenced blob cleanup
kb.media.stats()

# SQLite-native virtual wiki (`kb.wiki` & read-only `kb.at(...).wiki`)
kb.wiki.write("projects/japan-sprint", body="# Japan Sprint\nLed by [[person:ada]] [cite:s-1].\n", tags=["design"])
kb.wiki.read("projects/japan-sprint", as_of="2026-06-01")
kb.wiki.ls("projects/", recursive=False)
kb.wiki.glob("projects/*.md")
kb.wiki.grep("Japan", prefix="projects", regex=False, include_entities=True, include_sessions=True)
kb.wiki.backlinks("person:ada")
kb.wiki.history("projects/japan-sprint")
kb.wiki.pin("projects/japan-sprint", by="steward:maya")
kb.wiki.unpin("projects/japan-sprint")
kb.wiki.index(format="markdown")                       # compact L0 Knowledge Map (also MCP ontolite://index)
kb.wiki.materialize("./memory", layout="brain")        # 3-layer knowledge/ + notes/ + sessions/

kb.export.wiki("./vault", body_prop="summary", types=None, clean=True, layout="flat")
kb.export.graph("graph.html", format="html", center_id=None, depth=2, type_name=None, limit=80)
kb.export.html(title="My Graph") / kb.export.mermaid(direction="LR", depth=2) / kb.export.dot(depth=2)
snap = kb.export.snapshot(include_audit=True)
kb.import_snapshot(snap)
kb.export.backup("snapshot.db")

# Programmatic actions, standalone @action/@trigger & passive durable outbox (`kb.actions`)
# Also pass plain def / @action / @trigger functions via ontolite.open(..., actions=[fn1, fn2]) or Actions.from_functions([...])
kb.actions.register(fn, name="auto_extract", mode="write", source="automation", idempotent=True)
kb.actions.list() / kb.actions.get("auto_extract") / kb.actions.triggers()
kb.actions.trigger(on="media.stored", action="auto_extract", map_args=lambda ev: {"source_id": ev.target_id}, mode="deferred")
kb.actions.call("auto_extract", source_id="doc:acme-msa") / kb.actions.preview("auto_extract", source_id="doc:acme-msa")
kb.actions.pending(status="pending")                                           # or status="dead_letter"
kb.actions.drain(limit=50, dry_run=False, actor="worker:1")                    # caller-owned worker loop (zero threads)
kb.actions.retry(job_id) / kb.actions.ack(job_id) / kb.actions.purge_queue(dry_run=True)

# Passive maintenance (destructive ops default to dry_run=True)
kb.maintenance.decay(half_life_days=30, dry_run=True)
kb.maintenance.prune(min_relevance=0.15, dry_run=True, delete=False, include_certified=False)
kb.maintenance.duplicates(type="Definition")
kb.maintenance.dedupe_relations(dry_run=True)
kb.maintenance.reindex_embeddings()
kb.maintenance.expire(type="Control", date_field="expires_at", dry_run=True)
kb.maintenance.overdue(type="Finding", due_field="due_date")
kb.maintenance.orphans(type="Control", relation_type="OWNED_BY", actor_active_field="active")
kb.maintenance.conflict_digest(since=None, limit=50)
kb.contradictions.list()
```

---

## Errors & Tenancy

- **Errors** (all inherit from `ontolite.OntoliteError` with `.code` and optional `.field`):
  - `ValidationError` (`invalid_argument`, `unknown_key`, `tier_capped`, `schema_violation`, ...)
  - `NotFoundError` (`not_found`)
  - `ConflictError` (`already_exists`, `revision_conflict`, `branch_conflict`, `certified_lock`, ...)
  - `kb.entities.get(...)` and `kb.relations.get(...)` return `None` on miss rather than raising.
- **Tenancy:** One tenant = one `.db` file (WAL enables concurrent readers; never share one SQLite write connection across threads). `namespace=` slices one owner's file into isolated SQL views (`v_<ns>_<type>`).

---

[← Extending Stages & Storage Backends](../guides/extending-and-backends.md) · [Next: CLI Reference →](cli.md)
