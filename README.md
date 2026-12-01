# OntoLite

**A versioned, bi-temporal knowledge base & ontology ledger in one SQLite file.**
Pure Python stdlib (3.9–3.14) · zero required dependencies · zero servers · zero background threads.

> **Docs:** [**Developer Guide**](docs/DEVELOPER_GUIDE.md) · [**Architecture**](docs/ARCHITECTURE.md) · [**Modeling Guidelines**](docs/MODELING_GUIDELINES.md) · [**Ecosystem Research**](docs/RESEARCH.md) · [**ADRs**](docs/DECISIONS.md) · [**Roadmap**](docs/ROADMAP.md) · [**Changelog**](CHANGELOG.md)

<p align="center">
  <img src="docs/assets/console-overview.png" alt="OntoLite Local Web Console — Ontology Graph and KPI Overview" width="100%" />
</p>

## Install

```bash
pip install ontolite
pip install "ontolite[pydantic]"   # optional Pydantic v2 extra
pip install "ontolite[yaml]"       # optional PyYAML extra (pure-stdlib YAML works without it)
```

## Quickstart — pick your interface

Start with 3 simple verbs or zero-code MCP presets, then opt into typed schemas, bi-temporal queries, or governed `Service` actions only when you need them.

### 1. Simple Python memory (3 verbs + optional preset)

```python
import ontolite

with ontolite.open("memory.db", preset="coding-agent") as kb:
    kb.remember("Use SQLite JSON TEXT for 3.38+ compatibility", kind="decision", title="Storage format")
    kb.remember("python3 -m unittest", kind="preference", key="test_runner")
    kb.remember(
        entity_type="Module",
        entity_name="Auth Service",
        props={"path": "src/auth.py", "role": "JWT verification", "status": "active"},
    )

    print(kb.recall("Auth Service")["context"])   # citation-backed context + answerability verdict
    briefing = kb.brief("Auth Service")           # context + active preferences + decisions + open conflicts
```

No preset is required — omit `preset=` for a completely blank graph, or pass any of the 4 bundled pure-YAML presets (`coding-agent`, `agent-memory`, `research`, `ops-ledger`) or your own `.yaml`/`.json` file.

### 2. Coding & AI agents (Cursor, Claude Code, Codex — zero Python)

```bash
# Create a memory DB, starter ontolite.yaml, and ready-to-paste MCP config (with safe agent guardrails)
ontolite init .ontolite/memory.db --preset coding-agent --write-config ontolite.yaml --mcp cursor --actor agent:cursor

# Seed initial context from existing repo docs (idempotent)
ontolite .ontolite/memory.db ingest ./README.md ./docs

# Review everything agents recorded, see open conflicts, and preview schema upgrades
ontolite .ontolite/memory.db review --since 2026-11-01 --propose-schema
```

Copy [`skills/ontolite-memory/SKILL.md`](skills/ontolite-memory/SKILL.md) into `.cursor/skills/ontolite-memory/` or `~/.claude/skills/ontolite-memory/` so coding agents automatically `brief` before acting and `remember` decisions, preferences, and bug root causes.

### 3. Typed Python ontology & time travel

```python
from typing import Annotated
import ontolite
from ontolite import Schema, entity, prop, relation

@entity
class Company:
    key: Annotated[str, prop(identity=True)]
    tier: Annotated[str, prop(enum=("free", "pro", "enterprise"), index=True)] = "free"

@entity
class Contract:
    code: Annotated[str, prop(identity=True)]
    value_cents: int

@relation(from_=Contract, to=Company, cardinality="N:1")
class FOR_COMPANY:
    pass

with ontolite.open("ledger.db", schema=Schema.from_models(Company, Contract, FOR_COMPANY)) as kb:
    acme = kb.entities.create(Company(name="Acme Corp", key="ACME", tier="enterprise"))
    msa = kb.entities.create(Contract(name="MSA-2026", code="MSA-2026", value_cents=250_000))
    msa.link.company.set(acme, event_time="2026-01-15")

    # The same relation, addressed from the other side
    enterprise_contracts = kb.entities.of(Company).where(tier="enterprise").link.contracts.all()
    history = kb.entities.versions(acme)
    as_of_jan = kb.retrieve("Acme contract", as_of="2026-01-20").context
```

### 4. OpenAI / Anthropic / LiteLLM tool loop (2 lines, zero extra deps)

```python
from ontolite.tools import default_registry, handle

tools = default_registry.to_openai_tools(toolset="agent", no_certify=True, no_delete=True)
# or: default_registry.to_anthropic_tools(toolset="agent", no_certify=True, no_delete=True)
# Dispatch any tool call returned by your model:
result = handle(kb, tool_name, tool_args, toolset="agent", actor="agent:assistant", no_certify=True, no_delete=True)
```

### Progressive API — use only the layer you need

| Layer | Surface | Best For |
|---|---|---|
| **0. Zero-code CLI, MCP & Console** | `ontolite init --preset ...`, `ontolite ingest`, `ontolite review`, `ontolite console`, `ontolite export-html`, `ontolite mcp --toolset agent` | Cursor, Claude Code, Codex, visual exploration & demos |
| **1. Simple Memory API** | `ontolite.open(..., preset=...)`, `kb.remember()`, `kb.recall()`, `kb.brief()` | Fast prototypes, assistants, personal/team memory |
| **2. Typed Ontology & MDM** | `@entity`, `@relation`, `@interface`, `kb.entities.where().pivot()`, `kb.sql()`, `as_of`/`known_at`, `pin`/`certify` | Structured graphs, deterministic resolution, time travel |
| **3. Governed Ledger App** | `Service`, `@svc.write`, `ops.preview()`, `AccessPolicy`, `EventBus`, `Maintenance` | Multi-source operational ledgers with audit trails |

`ontolite.open()` never spawns background threads, loads a model, or makes network calls unless you explicitly pass an `embedder=` or `llm=`.

## Local Web Console & Visual Explorer (zero dependencies)

Inspect any OntoLite SQLite file in your browser — **stdlib `http.server` + one offline HTML file**, no frontend build, no third-party packages:

```bash
# Open any existing knowledge base in the local web console
ontolite console memory.db --port 8765 --actor partner:sarah   # add --read-only to disable Pin/Certify writes

# Or seed and explore the Legal Fact Intelligence demo (Meridian v. Halcyon) in one command
python3 examples/legal_fact_intelligence.py --db meridian.db --console

# Export a standalone, 100% offline interactive HTML graph snapshot (or render inline in Jupyter via _repr_html_())
ontolite meridian.db export-html case_graph.html --depth 2
```

- **Instance Graph Explorer:** Color-coded zero-overlap type columns for full graphs, double-click any node to center in radial 1-hop/2-hop mode, certified edges highlighted in blue (`✓`), and one-click standalone HTML export.

![OntoLite Console — Instance Graph Explorer](docs/assets/console-graph.png)

- **Master Chronology:** Auto-detected temporal rug-plot (click any month bar to zoom), certified source/Bates citation pills, and `🛡️ Verified` blue-shield lock status.

![OntoLite Console — Master Chronology](docs/assets/console-chronology.png)

- **Conflicts, Audit & Entity Inspector Drawer:** Side-by-side flagged inconsistencies, `NonDuplicate` locks, full `ol_audit` trail, bi-temporal revision history, 1-hop neighborhood mini-graph, and one-click **`Pin`** / **`Certify ✓`** buttons.

![OntoLite Console — Conflicts and Entity Inspector Drawer](docs/assets/console-drawer.png)

## Why OntoLite?

### You don't need 10 hops — so you don't need a graph DB

Agent memory, operational ledgers, and enterprise knowledge workloads are rarely deep 10-hop global graph-analytics problems. They are **hybrid retrieval + bounded 1-to-3 hop context expansion + bi-temporal truth tracking + provenance + master-data survivorship + caller-triggered hygiene**.

Running separate relational, graph, and vector databases introduces operational overhead and distributed sync bugs every time a fact is superseded, merged, pinned, or archived. Meanwhile, existing tools force an uncomfortable trade-off:

- **Enterprise ontology platforms** (Palantir Foundry) give you typed objects, interfaces, lazy `ObjectSet`s, and governed actions — but only inside a managed cloud platform.
- **Native graph & document databases** (TypeDB, TerminusDB) give you rich schemas, value constraints, or branching — but require running a separate server, learning a custom query language, and building bi-temporal history, hybrid retrieval, and MDM survivorship yourself.
- **LLM-first memory graphs** (Graphiti/Zep, Cognee) give you extraction and hybrid search — but require an LLM on every write or split state across three separate databases, and lack per-field survivorship, human field pins, optimistic concurrency, or governed dry-run actions.

**OntoLite's premise:** collapse relational records, 1–3 hop graph traversal, FTS5 full-text search, optional cached embeddings, bi-temporal history, and MDM survivorship into **one ACID SQLite file** (`WAL` mode, pure Python stdlib, 100% deterministic and offline at Tier 0) — while keeping the public contracts (`Store` + `StoreOps`, `@interface`, `ObjectSet`, `Service`/`Ops`, Draft 2020-12 JSON Schema, logical snapshots) backend-agnostic so you can plug in embeddings, LLMs, or a larger store later without rewriting domain code.

### How OntoLite compares

| Concept / Contract | Palantir OSDK | SelfGraph (v0.2.2) | Graphiti / Zep (v0.32.1) | Cognee (v1.6.11 & `cognee-rs`) | TypeDB 3 (`v3.14`) | TerminusDB (`v12.0`) | **OntoLite (v0.2)** |
|---|---|---|---|---|---|---|---|
| **Runtime & Deployment** | Managed cloud platform (Object Storage V2) | Async SDK + external graph DB (or embedded Kuzu) | Async SDK + external graph DB (or FalkorDBLite Py3.12+) | Python tri-store SDK **or** single-binary `cognee-rs` | Client-server (Rust + RocksDB + Raft) | Client-server (Rust + Prolog delta layers) | **Pure-stdlib embedded library (`dependencies=[]`, single SQLite file, zero threads)** |
| **Backend Abstraction** | Managed Foundry | Pluggable graph `Store` (Neo4j, Memgraph, FalkorDB, HydraDB, Kuzu) | Pluggable `GraphDriver` with 11 op classes (Neo4j, FalkorDB, Neptune+AOSS, Relate; *Kuzu removed*) | Pluggable relational + graph + vector adapters | Native RocksDB only | Native delta-layer store only | **Pluggable `Store` + `StoreCapabilities` + 5-domain `StoreOps` repository facade (`SQLiteStoreOps` default)** |
| **Schema & Polymorphism** | Object Types, Link Types, `InterfaceType`, `InterfaceLinkType` | Types, aliases, synonyms, certified definitions | Custom Pydantic entity & edge models | Pydantic `DataPoint` or portable JSON Schema (`identity_fields`, `PATCH` schema) + OWL | `sub` + `plays`/`owns` interfaces, n-ary relations, `@values`/`@range` | JSON-LD classes, subdocuments, `@shared`, weakening/strengthening migrations | **Plain classes, `@dataclass`, or zero-import Pydantic v2; `@entity(identity_fields=...)`, `prop(identity, enum/min/max/pattern)`, `@relation(cardinality=...)`, `@interface`, atomic `kb.schema.patch(..., check_existing_data=...)`, Draft 2020-12 JSON Schema** |
| **Query & Composable API** | Lazy `ObjectSet` (`where`, `pivotTo`, `withProperties`, set algebra, `aggregate`) | Hybrid `retrieve`, `check_answerable` + Cypher | Hybrid BM25 + vector + BFS search | `recall()` auto-router + `SearchType` + zero-LLM ontology grounding | TypeQL pipelines + functions | WOQL + GraphQL + Document API | **Lazy `_EntitySet` (`where`, bi-temporal `pivot`, `union`/`intersect`/`subtract`, `implementing`, `to_spec()`) + tiered `retrieve()` + authorizer-sandboxed `kb.sql()`** |
| **Bi-Temporal History** | Opt-in transaction-time `editsHistory` + `TimeSeriesProperty` | Full bi-temporal (`as_of` + `known_at` + `diff`) + endpoint re-settling | Bi-temporal edges (`valid_at`/`invalid_at` + `created_at`/`expired_at`) over Episodes | Evolving graph (`improve()` rewrites with provenance) | None built-in | Transaction-time only (Git-like branching/undo) | **Full bi-temporal entities & relations (`as_of`, `known_at`, `versions`, `diff`) + arrival-order-independent `supersede` + non-destructive endpoint re-settling + hard `certified_by` & `pinned_by` locks** |
| **Zero-LLM Offline Mode** | N/A (structured platform) | **Yes** (`light`/`balanced` default, `max_tier` cap) | No (LLM required on write) | No (LLM required on `cognify`) | **Yes** | **Yes** | **Yes (`light`/`balanced` pure-stdlib deterministic default + `max_tier` ceiling)** |
| **Entity Resolution, Survivorship & MDM** | Upstream Foundry Pipelines (not OSDK writes) | Tiered resolution + reversible `merge`/`unmerge`; *no field survivorship/pins* | LLM dedup & edge invalidation; *no field survivorship/pins/unmerge* | Extraction dedup + `identity_fields`; *no field survivorship/pins/unmerge* | Schema constraints only | Document IDs & schema constraints only | **Tiered resolution (`exact`→`llm`) + `identity_fields`, `candidates()`, per-field `prop(survivorship=...)` + `source_priority()`, field pinning, reversible `merge`/`unmerge`, `NonDuplicate` locks** |
| **Concurrency Safety** | Server-side atomic Actions | Backend DB transactions | Backend DB transactions | Per-task idempotency | ACID parallel transactions | **OCC with commit-time conflict detection & retry** | **2-phase prepare → commit + rival fingerprints + `expected_revision` OCC (`ConflictError`)** |
| **Governed Actions & Events** | `ActionType` (`$validateOnly`, `$returnEdits`, markings, webhooks) | Direct SDK/CLI/MCP calls | Episode ingestion API | Composable ECL `Task` pipelines | Transactional queries | Branch commits | **`Service` / `Ops` (`@write`/`@read`, `reads`/`writes`, `validator`, `ops.preview()` rolled-back dry-run, `AccessPolicy`/`SecurityContext`, post-commit `EventBus`)** |
| **Config & Migration Portability** | Foundry pipelines | Settings + backend drivers | Graph DB dumps | Per-store backups / dataset APIs | Data export | Branch push/pull | **Multi-format `ontolite.yaml`/`.toml`/`.json` profiles + canonical `kb.export_snapshot()` / `kb.import_snapshot()` (`format_version: 1`)** |

*See [`docs/RESEARCH.md`](docs/RESEARCH.md) for primary-source citations, 2025–2026 platform evolution notes, and the non-goals OntoLite explicitly rejects to stay lightweight.*

### Four progressive tiers — deterministic & offline by default

Start at Tier 0 with **zero API keys and zero model calls**, then dial up specific stages or profiles (`ontolite.yaml`) only where your workload needs embeddings or an LLM.

| Tier (`level`) | External Clients | Network / LLM Calls | Offline Eval (`evals/runner.py`) | Best-Fit Profile / Use Case |
|---|---|---|---|---|
| **`light`** | None (pure stdlib) | `0` | `3/8` (`0` embed, `0` LLM) | `ci`, fast unit tests, strict deterministic ledgers |
| **`balanced`** *(default)* | None (pure stdlib) | `0` | `6/8` (`0` embed, `0` LLM) | Local dev, offline MDM & operational ledgers |
| **`semantic`** | `Embedder` *(optional)* | Embeddings only (`0` LLM) | `7/8` (`7` embed, `0` LLM) | Paraphrase retrieval & multi-hop context without LLM latency |
| **`max`** | `Embedder` + `LLMClient` | Gray-zone escalations only | `8/8` (`7` embed, `23` LLM) | Unstructured text ingest & ambiguous entity/conflict adjudication |

**Capabilities by tier**

| Capability | `light` | `balanced` *(default)* | `semantic` | `max` |
|---|---|---|---|---|
| **Extraction** | `regex` | `regex` *(or `llm` if provided)* | `rules` | `llm` *(fallback `rules`)* |
| **Entity resolution** | Exact + `identity_fields` | + `external_ids` & aliases | + `embedding` *(fallback `fuzzy`)* | + `llm` *(fallback `embedding`)* |
| **Contradictions** | `warn` | `warn` | `supersede` | `llm` *(fallback `supersede`)* |
| **Query planning & seeding** | `bm25` | `synonyms` | `embeddings` + `synonyms` | `llm_plan` / `llm_sql` + `embeddings` |
| **Graph traversal** | `bfs` | `bfs` | `ppr` | `ppr` |
| **Reranking & answerability** | `lexical` | `lexical` | `embedding` rerank + `lexical` | `llm` rerank + gray-zone `llm` QA |
| **Bi-temporal history, locks & `Ops`** | Yes | Yes | Yes | Yes |

Cap cost and latency globally with `max_tier="balanced"` and `cap_policy="raise" | "downgrade"`, or override any single stage per call. See [Levels & Pluggable Stages](#levels--pluggable-stages) and [Configuration & Profiles](#configuration-ontoliteyaml--toml--json--profiles) for the full 8-stage mode reference and `ontolite.yaml` profile examples.

## Opening a database

A path creates a single SQLite file next to your program. `":memory:"` is SQLite's name for an in-memory database that lives until the `with` block ends — ideal for tests.

```python
with ontolite.open("definitions.db") as kb:
    kb.insert.facts({
        "entities": [{"type": "Definition", "name": "Active user"}],
    })
    saved = kb.entities.get("definition:active-user")
    print(saved.name)          # Active user
# definitions.db now exists and still holds that row

with ontolite.open(":memory:") as kb:
    kb.insert.facts({
        "entities": [{"type": "Definition", "name": "Active user"}],
    })
    print(kb.entities.get("definition:active-user").name)   # Active user
# nothing was written to disk
```

## Swapping pieces

A path is the SQLite store. Pass a store, a model, or an embedder into `open` and every call below stays the same. The library ships `SQLiteStore` only. It does not ship a model or an embedder.

```python
from ontolite import SQLiteStore

ontolite.open("definitions.db")
ontolite.open(SQLiteStore("definitions.db"))          # the same object
ontolite.open(SQLiteStore(":memory:"))                # tests

class Claude:
    def generate(self, *, system: str, user: str, output: dict) -> dict:
        return {"entities": [{"type": "Person", "name": "Maya Lin"}]}

class LocalEmbedder:
    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(text)), 1.0] for text in texts]

with ontolite.open("definitions.db", llm=Claude(), embedder=LocalEmbedder(), seeds="embeddings") as kb:
    kb.insert.text("Maya owns the active user definition.", source_id="notes/1")
    kb.retrieve("who owns the active user definition")
```

Each object is one method. There is no provider name and no client library to install.

| You pass | It is used for | It is not used for |
|---|---|---|
| `llm` | stages set to an LLM mode (`extraction="llm"`, `resolver="llm"`, `contradiction="llm"`, `query_planner="llm_plan"`/`"llm_sql"`, `reranker="llm"`, `answerability="llm"`) | deterministic stages (`regex`, `rules`, `default`, `fuzzy`, `bm25`, `bfs`, `ppr`, `lexical`) |
| `embedder` | stages set to an embedding mode (`resolver="embedding"`, `seeds="embeddings"`, `reranker="embedding"`) and `kb.maintenance.reindex_embeddings()` | writing SQL or modifying relations |
| `extractor` | `insert.text`, instead of the built-in pass | anything else |
| `resolver` | deciding which new entity matches a stored one (`exact`, `default`, `fuzzy`, `embedding`, `llm`, or a custom `Resolver`) | ids you already set |
| `contradiction` | resolving rival relations (`off`, `warn`, `supersede`, `llm`, or a custom `ContradictionResolver`) | breaking `certified_by` human locks |
| a `Store` | where the rows go | facts, history, or retrieval rules |

Passing `llm=` at the default `level="balanced"` opts `insert.text` into `"llm"` extraction while keeping `retrieve`, `resolver`, and `contradiction` deterministic unless you raise `level` or opt a specific stage in. Two stores written with different models still use the same ids, so you can open the file later with no model at all.

```python
class OnlyPeople:
    def extract(self, text: str, *, source_id: str | None) -> dict:
        return {"entities": [{"type": "Person", "name": "Maya Lin"}], "relations": []}

ontolite.open("definitions.db", extractor=OnlyPeople())
```

The store implements row primitives. Versioning, ids, filters, and the dream-cycle scans live in the SDK, so a different store cannot change what `insert.facts` means.

## Ids

```python
ontolite.entity_id("Definition", "Active user")     # definition:active-user
ontolite.entity_id("Company", "Acme, Inc.")          # company:acme
ontolite.entity_id("Language", "C++")                # language:c-plus-plus
ontolite.relation_id("definition:active-user", "defines", "metric:distinct-user")
ontolite.preference_id("person:maya", "preference", "wording", "page:active-user")
ontolite.decision_id("person:maya", "Adopt the 28 day definition")
ontolite.normalize_rel_type("works at")              # WORKS_AT
```

`"Definition:Active user"` is accepted anywhere an id is, and stored as `definition:active-user`. The display name stays `"Active user"`. A rename does not change the id. Organization-like types drop a leading "The" and a trailing "Inc", "Ltd", or "Holdings". Pass an explicit `id` when those names must stay apart.

## What is a node

A node is something you would open and link: a definition, a person, a metric, a page, an asset. A domain label and a comment thread are not nodes.

`domain` is a field on every entity. Comments are a list hanging off one entity. `retrieve` does not walk either of them, and they are not stored as `domain:growth` or `comment:def-14-1`.

```python
kb.entities.create(
    "Active user",
    "Definition",
    domain="growth",
    props={"origin": "learned", "authority": 0.62},
)
kb.entities.list(type="Definition", domain="growth")
kb.retrieve("what is an active user", domain="growth")

note = kb.comments.add(
    "definition:active-user",
    "Dedup across mobile too, not only web.",
    by="person:maya",
)
thread = kb.comments.list("definition:active-user")
print(thread.items[0].body, thread.items[0].by, thread.items[0].at)
kb.comments.delete(note.id)
```

`by` may be a person id. The person is a node. The comment is not. Replacing a source does not touch the thread.

Make a `Domain` node only when Growth itself has an owner, a description, and links. The definition still carries `domain="growth"`, so the filter does not need a hop. A relation is for a fact between two nodes that can change over time (`DEFINES`, `OWNS`, `DERIVED_FROM`). A current label such as status can stay a field. The history of who owned the definition is a relation.

## insert.facts

Idempotent upsert. The same payload twice leaves the same rows. One transaction.

```python
result = kb.insert.facts(
    {
        "entities": [
            {
                "id": "definition:active-user",
                "type": "Definition",
                "name": "Active user",
                "aliases": ["AU"],
                "external_ids": {"key": "DEF-14"},
                "domain": "growth",
                "props": {
                    "text": "A distinct person_id with a session in the last 28 days.",
                    "origin": "learned",
                    "authority": 0.62,
                },
            },
            {"id": "metric:distinct-user", "type": "Metric", "name": "distinct user"},
            {"id": "person:maya", "type": "Person", "name": "Maya Lin"},
            {"id": "asset:dashboard-growth", "type": "Asset", "name": "Growth dashboard"},
        ],
        "relations": [
            {
                "from_entity": "definition:active-user",
                "type": "DEFINES",
                "to_entity": "metric:distinct-user",
                "event_time": "2026-10-01",
                "props": {"lang": "en"},
            },
            {"from_entity": "definition:active-user", "type": "DERIVED_FROM", "to_entity": "asset:dashboard-growth"},
            {"from_entity": "definition:active-user", "type": "AUTHORED_BY", "to_entity": "person:maya"},
        ],
        "preferences": [
            {"subject": "person:maya", "key": "wording", "value": "definition:active-user", "stance": "preference", "strength": 0.8},
        ],
        "decisions": [
            {
                "title": "Keep the learned row",
                "actor": "person:maya",
                "rationale": "The dashboard still says 28 days.",
                "outcome_entity": "definition:active-user",
            },
        ],
    },
    event_time="2026-10-01",
    metadata={"connector": "jira", "cursor": "DEF-14"},
    resolver="exact",
    contradiction="warn",
    schema_mode="warn",
)
result.entities
result.relations
result.warnings
result.tiers
```

`props` and `properties` are the same argument. `metadata` is stored on the source of this write. It is not copied onto the entity. Filterable fields belong in `props`.

`resolver="exact"` does not merge two entities that share a title. Use it for sync. `"default"` also merges on name, alias, and `external_ids`. `"fuzzy"` adds a high lexical score for the same type, and still refuses pairs that differ by a number, an initial, or "Jr".

## insert.text

```python
result = kb.insert.text(
    "An active user is a distinct person_id with a session in the last 28 days.",
    source_id="asset:dashboard-growth",
    event_time="2026-10-01",
    metadata={"connector": "dashboard"},
)
result.tiers["extraction"]     # "regex" with no llm
result.warnings
```

The same text under the same `source_id` is stored once. Changed text is a new version, and the old facts stay current until the new text replaces them.

```python
result = kb.insert.text(
    "An active user is a distinct person_id with a session in the last 28 days, web and mobile.",
    source_id="asset:dashboard-growth",
    replace_source=True,
    event_time="2026-11-25",
)
result.source_diff             # relation ids kept, added, retired
```

A fact another source still supports stays. A certified relation stays. Entities are not retired. Comments stay, because they are not facts extracted from the source.

```python
class LocalModel:
    def generate(self, *, system: str, user: str, output: dict) -> dict:
        if "entities" in output:
            return {"entities": [{"type": "Person", "name": "Maya Lin"}]}
        return {"relations": [{"from_entity": "Person:Maya Lin", "type": "OWNS", "to_entity": "Definition:Active user"}]}

with ontolite.open("definitions.db", llm=LocalModel()) as kb:
    wrote = kb.insert.text("Maya owns the active user definition.", source_id="notes/1")
    print(wrote.tiers["extraction"])          # llm

with ontolite.open("definitions.db", llm=LocalModel(), extraction="regex") as kb:
    wrote = kb.insert.text("Maya owns the active user definition.", source_id="notes/2")
    print(wrote.tiers["extraction"])          # regex
```

At the default `level="balanced"`, `llm=` is used by `insert.text` only unless you raise `level` or opt another stage in. `extraction="regex"` (or `"rules"`) keeps a configured model out of that call.

```python
kb.insert.text(
    notes,
    source_id="notes/3",
    instructions={"entities": "Use the definition title as the name."},
    prompts={
        "entities": {"system": "Extract definitions only.", "user": 'Text:\n"""\n{text}\n"""\n{instructions}', "version": "v1"},
    },
)
```

## batch

Single calls commit on their own. `batch` is one transaction around several creates.

```python
with kb.batch() as batch:
    batch.entities.create("Tax API", "Service")
    batch.relations.create("definition:active-user", "MENTIONS", "service:tax-api")
```

## entities

```python
created = kb.entities.create(
    "Alex Rivera",
    "Person",
    id="person:alex",
    aliases=["Alex"],
    props={"team": "growth"},
    external_ids={"key": "EMP-9"},
)
created.id

kb.entities.get("person:alex")          # the entity, or None
kb.entities.get("person:missing")       # None

kb.entities.update(
    "person:alex",
    name="Alex R. Rivera",
    aliases=["A. Rivera"],
    remove_aliases=["Alex"],
    props={"team": "data"},
    remove_properties=["desk"],
    external_ids={"github": "arivera"},
)

kb.entities.delete("person:alex")       # also removes relations, preferences, and evidence that use it
```

`create` raises `ConflictError` when the id exists. `update` and `delete` raise `NotFoundError` when it does not. `insert.facts` updates the existing row instead.

```python
page = kb.entities.list(
    type="Definition",
    where={
        "origin": {"in": ["learned", "modeled"]},
        "authority": {">=": 0.5},
        "text": {"exists": True},
    },
    updated_after="2026-11-01",
    created_before="2027-01-01",
    external_id=("key", "DEF-14"),
    limit=20,
)
page.items
page = kb.entities.list(type="Definition", cursor=page.next_cursor, limit=20)

for entity in kb.entities.iterate(type="Definition", where={"origin": "learned"}):
    print(entity.id, entity.props["authority"])
```

A scalar in `where` is equality. A dict is a comparison: `>=`, `>`, `<`, `<=`, `!=`, `in`, `nin`, `exists`, `prefix`, `contains` (for a JSON array property). Keys are identifiers. `updated_after`, `updated_before`, `created_after`, and `created_before` filter the file's ingestion timestamps. `source_times={"jira": {"created_at": "...", "updated_at": "..."}}` stores external system timestamps without touching ingestion time; filter them with `source_created_after`, `source_created_before`, `source_updated_after`, and `source_updated_before` as `(source, time)`. `external_id=(name, value)` matches `external_ids`. `linked_to=(relation, entity_id)` keeps entities with a current relation of that type in either direction.

`entities.candidates(surface, type=None, external_ids=None, domain=None, limit=10)` ranks existing entities a mention might name (`external_id`, `exact`, `alias`, `fuzzy`, `lexical`) and writes nothing.

`order` is `id` (ascending), `usage`, `created`, `updated`, or the name of an indexed property. `usage`, `created`, and `updated` put the newest or most-used row first. Prefix `-` to reverse that, or `+` to force ascending. A cursor belongs to the order that produced it. Ordering by a property skips rows where that property is missing. `count` and `aggregate` use the same filters.

```python
definitions = kb.entities.of("Definition")
page = definitions.list(where={"origin": "learned"}, order="-authority", limit=20)
page = definitions.list(order="-authority", cursor=page.next_cursor, limit=20)
definitions.count(where={"origin": "learned"})
definitions.aggregate("max", "authority")
definitions.linked("DEFINES", "metric:mau")
kb.entities.of("Definition", include_subtypes=True).list()
```

`of` reads the catalog. A `where` key must be a declared property, and the operator must fit that property's type. String comparisons are text. Numbers compare as numbers. `include_subtypes=True` adds child types. `list` without `of` still accepts any identifier in `where`.

```python
evidence = kb.entities.evidence("definition:active-user", limit=50)
evidence.items          # source, version, chunk, quote
evidence = kb.entities.evidence("definition:active-user", cursor=evidence.next_cursor)

merges = kb.entities.merges(limit=50)
kb.entities.unmerge(merges.items[0].id)                      # auto-records a do-not-merge lock (prevent_rematch=True)
kb.entities.reject_duplicate("company:acme-us", "company:acme-uk", reason="distinct legal entities")
kb.entities.rejected_duplicates()
kb.entities.allow_duplicate("company:acme-us", "company:acme-uk")

# Bi-temporal entity revisions & human field pinning
kb.entities.versions("definition:active-user")               # newest first
kb.entities.get("definition:active-user", as_of="2026-10-01", known_at="2026-10-15")
kb.entities.pin("definition:active-user", ["text"], by="maya")
kb.entities.unpin("definition:active-user", ["text"])
```

Entity properties support per-field survivorship rules (`last_write`, `first_write`, `source_priority`, `most_recent_source_time`, `longest`, `union`, or a custom `SurvivorshipPolicy`) configured via `schema.define(..., survivorship={...})`, `@entity(survivorship={...})`, `ontolite.open(..., survivorship=...)`, or per-write `survivorship=`. Pinned fields reject automated overwrites and removals unless `override_pins=True` is passed, logging `property_pinned` / `survivorship_kept` warnings and `ol_audit` entries.

Fields you filter often get a partial index from `kb.schema.define("Definition", index=["origin", "authority"])`.

## relations

```python
rel = kb.relations.create(
    "definition:active-user",
    "HAS_STATUS",
    "status:draft",
    props={"note": "imported"},
    event_time="2026-11-01",
    contradiction="supersede",
)
rel.id

kb.relations.get(rel.id)                 # current revision, or None when retired

revised = kb.relations.update(
    rel.id,
    set_properties={"note": "in review"},
    remove_properties=["imported_by"],
    event_time="2026-11-20",
)
kb.relations.versions(rel.id)            # newest first

page = kb.relations.list(
    from_entity="definition:active-user",
    to_entity="status:draft",
    type="HAS_STATUS",
    where={"note": "in review"},
    event_after="2026-11-01",
    event_before="2026-12-01",
    include_invalidated=False,
    limit=50,
)
for relation in kb.relations.iterate(from_entity="definition:active-user", type="HAS_STATUS"):
    print(relation.id)

kb.relations.evidence(rel.id)
kb.relations.certify(rel.id, by="growth-analytics")
kb.relations.uncertify(rel.id)
kb.relations.delete(rel.id)
```

`from.max_count` and `to.max_count` live on the relation type. `contradiction` decides a full endpoint:

```python
kb.relations.create("person:maya", "OWNS", "definition:active-user", event_time="2026-08-01", contradiction="supersede")
kb.relations.create("person:alex", "OWNS", "definition:active-user", event_time="2026-11-01", contradiction="supersede")
kb.relations.create("person:maya", "OWNS", "definition:active-user", event_time="2026-11-02", contradiction="off")
kb.relations.create("person:maya", "OWNS", "definition:active-user", event_time="2026-11-03", contradiction="warn")
```

`"supersede"` retires the older current facts. `"warn"` keeps them and adds a warning. `"off"` does not check the cap. The default on `open` is `"warn"`. A certified relation stays current when supersede or `replace_source` would retire it. Certifying again by the same person changes nothing. A later edit of that revision starts uncertified.

`event_time` is when the fact became true. Omit it and the fact is true as of the write.

## preferences

A stance a subject holds toward a value. Versioned like a relation.

```python
pref = kb.preferences.create(
    "person:maya",
    "wording",
    "page:active-user",
    stance="preference",       # or "avoid"
    strength=0.9,
    about_entity="definition:active-user",
    event_time="2026-11-20",
)
kb.preferences.get(pref.id)
kb.preferences.update(pref.id, strength=0.4)
kb.preferences.update(pref.id, clear=["strength", "about_entity", "event_time"])
kb.preferences.list("person:maya")
kb.preferences.list()                          # every subject
kb.preferences.versions(pref.id)
kb.preferences.delete(pref.id)
```

## decisions

A choice with steps, a rationale, and an outcome. Updated in place.

```python
step = kb.relations.create("person:maya", "COMPARED", "page:active-user")
decision = kb.decisions.create(
    "Adopt the 28 day definition",
    actor="person:maya",
    steps=[step.id],
    rationale="Matches the dashboard.",
    summary="Reviewed with finance.",
    outcome_entity="page:active-user",
    alternative_entities=["definition:active-user"],
    status="completed",
    event_time="2026-11-25",
)
kb.decisions.get(decision.id)
kb.decisions.update(decision.id, summary="Signed off.", status="completed")
kb.decisions.update(decision.id, rationale=None, alternative_entities=[])
page = kb.decisions.list(actor="person:maya", status="completed", limit=20)
kb.decisions.delete(decision.id)
```

## retrieve

```python
found = kb.retrieve(
    "what is an active user",
    type="Definition",
    domain="growth",
    where={"origin": "modeled"},
    linked_to=("DERIVED_FROM", "asset:dashboard-growth"),
    relation_types=["DEFINES", "DERIVED_FROM", "PREFERS_OVER"],
    relation_where={"lang": "en"},
    depth=2,
    k=10,
    budget_tokens=1500,
    as_of="2026-11-10",
    known_at="2026-11-09",
    skip_hubs=False,
    seeds="synonyms",
)
found.context
found.seeds            # [{id, score}, ...], best first
found.subgraph         # entities, relations, preferences, decisions
found.hubs             # entities on the walk with 50 or more current relations
found.tiers            # {"seeds": "synonyms", "traversal": "bfs"}
found.query
```

```text
SOURCE | An active user is a distinct person_id with a session in the last 28 days.
GRAPH [certified] | Active user -[DEFINES]-> distinct user
GRAPH | Active user [Definition]
```

`SOURCE |` lines are passages from `insert.text` with a `source_id`. `GRAPH` lines are records. A mark such as `[certified]` counts only in the header, before the first ` | `.

`where` restricts seeds before the walk. `linked_to` requires a current relation of that type to that id. `relation_types` and `omit_types` choose which relations the walk may cross. `relation_where` filters those relations by their props. `as_of` is when the fact was true. `known_at` is what the file had already stored. A correction learned later does not change a `known_at` view from before it was written. `skip_hubs=True` keeps hubs it reaches and does not walk through them.

`found.context` is for a caller who may see the whole file. Filter `found.subgraph` and render your own string when callers see different sources.

```python
class LocalEmbedder:
    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(text)), 1.0] for text in texts]

with ontolite.open("definitions.db", embedder=LocalEmbedder(), seeds="embeddings") as kb:
    found = kb.retrieve("the 28 day user definition")
    print(found.tiers["seeds"])               # embeddings
```

Vectors are computed on the fly by default so the file does not gain stored vectors unless you opt in. Pass `vector_cache=True` to cache entity embeddings in `ol_embedding` (keyed by content hash and model name), or populate the cache explicitly with `kb.maintenance.reindex_embeddings()`. FTS5 covers names, aliases, property text, and source chunks. `where` is for structured fields, not a substring search of the body.

## check_answerable

```python
report = kb.check_answerable(
    "staff size of the active user definition by ad spend",
    terms=None,                    # or pass your own term list
    as_of="2026-11-10",
    known_at="2026-11-09",
    depth=3,
)
report.verdict       # "answerable", "partial", "uncertain", "not_answerable"
report.terms         # term, status, matches, certified
report.missing       # ["ad", "spend"]
report.hub_only
```

The check is lexical. It uses names, aliases, synonyms, and schema definitions. A type that exists only in the schema, with no stored entity, counts as missing. `uncertain` means the terms exist and connect only through a hub.

## readiness

```python
report = kb.readiness()
report.ready
report.counts          # entities, relations, preferences, decisions, sources
report.lint            # orphan_entity, unsupported_fact, stale_decision_step, type_off_schema
report.has_schema
```

## diff

What was stored between two known times. The window is when the file learned the change, not `event_time`.

```python
change = kb.diff("2026-11-01", "2026-11-25")
change.entities_created
change.entities_revised
change.relations_added
change.relations_revised
change.relations_retired
change.relations_certified
change.relations_uncertified
change.preferences_added
change.preferences_revised
change.decisions_created
change.decisions_updated
change.entities_merged
change.entities_unmerged
change.source_versions_added
```

## sql

```python
kb.sql(
    "SELECT id, name FROM entities WHERE type = ? ORDER BY id",
    ["Definition"],
)
```

Parameters are bound. The statement sees only the namespace you opened.

## schema

```python
kb.schema.define(
    "Definition",
    description="a statement of what a term means",
    aliases=["def"],                              # "def:active-user" is stored as definition:active-user
    synonyms=["metric definition", "business term"],
    props={"text": "string", "authority": "float", "origin": "string"},
    required=["text"],
    index=["origin", "authority"],
    definitions=[
        {"name": "coverage", "expression": "count(Definition)", "synonyms": ["how many terms"]},
    ],
)
kb.schema.define("Page", parent="Definition", synonyms=["governed definition"])
kb.schema.define("Company", aliases=["org"], synonyms=["employer", "firm"])

kb.schema.define_relation(
    "DEFINES",
    from_types=["Definition", "Page"],
    to_types=["Metric"],
    cardinality="many_to_one",
    synonyms=["means", "is defined as"],
    description="the metric this term names",
)
kb.schema.define_relation(
    "OWNS",
    from_types=["Person"],
    to_types=["Definition"],
    cardinality="one_to_many",
)
kb.schema.define_relation(
    "HAS_STATUS",
    from_types=["Definition"],
    to_types=["Status"],
    cardinality="many_to_one",
)
```

An alias changes the stored id. A synonym is used by `retrieve` and `check_answerable` and is never written into an id. A parent shares its required props and satisfies its endpoints, so a `Page` passes a `Definition` endpoint. `index` adds a partial index per field. Filters on other fields still run.

You can pass the schema to `open` instead of calling `define`.

```python
schema = {
    "entities": [
        {"name": "Person"},
        {"name": "Company", "aliases": ["org"], "synonyms": ["employer"]},
    ],
    "relations": [
        {"type": "WORKS_AT", "from": {"types": ["Person"], "max_count": 1}, "to": {"types": ["Company"]}},
    ],
}
with ontolite.open("company.db", schema=schema, schema_mode="warn", contradiction="supersede") as kb:
    kb.relations.create("Person:Ann", "WORKS_AT", "Company:Acme", event_time="2020-01-01")
    kb.relations.create("Person:Ann", "WORKS_AT", "Company:Globex", event_time="2022-01-01")
    kb.retrieve("where does Ann work")                       # Globex
    kb.retrieve("where does Ann work", as_of="2021-06-01")   # Acme
```

`schema_mode` is separate from `contradiction`.

```python
kb.insert.facts(payload, schema_mode="warn")      # default: store, and record a warning
kb.insert.facts(payload, schema_mode="strict")    # raise before writing
kb.insert.facts(payload, schema_mode="off")       # do not check types
```

Warning codes: `unknown_entity_type`, `missing_required_property`, `property_type_mismatch`, `property_constraint_violation`, `endpoint_type_violation`, `contradiction`, `relation_superseded`, `certified_kept`. A `max_count` overflow in `warn` mode uses `contradiction`.

```python
for proposal in kb.schema.suggest(min_nodes=3):
    kb.schema.approve(proposal, index_top_fields=2, create_view=True)

# Atomic incremental schema evolution + live-data validation + JSON Schema export
kb.schema.patch(
    entities=[{"name": "Definition", "props": {"tier": "string"}, "index": ["tier"]}],
    check_existing_data=True,
)
json_schema = kb.schema.to_json_schema()        # Draft 2020-12 JSON Schema
reloaded = Schema.from_json_schema(json_schema) # lossless round-trip

# Tiered schema maintenance (Tier 0 deterministic offline; opt-in LLM instruction)
patch = kb.schema.propose_patch(min_nodes=3)    # classified: noop | weakening | strengthening
preview = kb.schema.apply_proposal(patch, dry_run=True)
applied = kb.schema.apply_proposal(patch, dry_run=False, allow_strengthening=False)
```

`Schema.from_tables(...)` builds a schema from table metadata without opening any database connection:

```python
from ontolite import Schema
Schema.from_tables([
    {
        "name": "growth.users",
        "columns": [
            {"name": "person_id", "type": "bigint"},
            {"name": "last_seen", "type": "date", "nullable": False},
            {"name": "account_id", "type": "bigint", "references": "growth.accounts"},
        ],
    },
    {"name": "growth.accounts", "columns": [{"name": "id", "type": "bigint"}]},
])
```

`Schema.from_models(...)` compiles plain Python classes, `@dataclass`, or Pydantic v2 `BaseModel`s (`__pydantic_fields__` / `model_fields`, `FieldInfo.metadata`, `json_schema_extra`) without importing `pydantic`. `name`, `id`, `domain`, `type`, `aliases`, `external_ids`, and `source_times` stay columns on `ol_entity`. Use `@interface` for shared traits, `@relation(cardinality=...)` for typed edges, and `prop(index=..., identity=..., enum=..., min=..., max=..., pattern=..., survivorship=...)` for field-level metadata:

```python
import ontolite
from ontolite import Schema, entity, interface, prop, relation, source_priority

@interface(description="Shared governance contract")
class Governed:
    owner_team: str = prop(index=True)

@entity(aliases=["def"])
class Definition(Governed):
    """A statement of what a term means."""

    key: str = prop(identity=True, pattern=r"^[A-Z]{3}-\d+$")
    origin: str = prop(index=True, enum=["manual", "learned"], survivorship=source_priority("manual", "learned"))
    authority: float = prop(default=0.0, index=True, min=0.0, max=1.0)

@entity()
class Metric:
    unit: str = "count"

@relation(type="DEFINES", from_types=["Definition"], to_types=["Metric"], cardinality="many_to_one")
class Defines:
    pass

schema = Schema.from_models([Governed, Definition, Metric, Defines])
with ontolite.open(":memory:", schema=schema, schema_mode="strict") as kb:
    kb.entities.create(
        "Active user",
        "Definition",
        props={"owner_team": "growth", "key": "DEF-14", "origin": "manual", "authority": 0.9},
    )
    kb.entities.implementing("Governed").where(owner_team="growth").order_by("-authority").all()
```

## Levels & Pluggable Stages

`level` sets all 8 pipeline stages along a unified 4-level ladder: `"light"`, `"balanced"` (default), `"semantic"`, and `"max"`. `max_tier` sets a hard ceiling; `cap_policy="raise"` (default) raises `ValidationError(code="tier_capped")` if a stage exceeds `max_tier`, while `cap_policy="downgrade"` caps it to the highest allowed tier.

```python
ontolite.open("definitions.db")
ontolite.open("definitions.db", level="light")
ontolite.open("definitions.db", embedder=LocalEmbedder(), level="semantic", vector_cache=True)
ontolite.open("definitions.db", llm=LocalModel(), embedder=LocalEmbedder(), level="max")
ontolite.open("definitions.db", llm=LocalModel(), level="max", max_tier="balanced")
ontolite.open("definitions.db", llm=LocalModel(), extraction="llm", max_tier="balanced", cap_policy="downgrade")
kb.tiers
```

| Stage | `light` | `balanced` *(default)* | `semantic` | `max` |
|---|---|---|---|---|
| `extraction` | `regex` | `regex` (or `llm` if `llm=` given with no `max_tier`) | `rules` | `llm` (fallback `rules`) |
| `resolver` | `exact` (+ declared `identity_fields`) | `default` (`external_ids`, `identity_fields`, exact, alias) | `embedding` (fallback `fuzzy`) | `llm` (fallback `embedding`/`fuzzy`) |
| `contradiction` | `warn` | `warn` | `supersede` | `llm` (fallback `supersede`) |
| `query_planner` | `none` | `synonyms` | `synonyms` | `llm_plan` (also supports `llm_sql`) |
| `seeds` | `bm25` | `synonyms` | `embeddings` (fallback `synonyms`) | `embeddings` (fallback `synonyms`) |
| `traversal` | `bfs` | `bfs` | `ppr` | `ppr` |
| `reranker` | `lexical` | `lexical` | `embedding` (fallback `lexical`) | `llm` (fallback `embedding`/`lexical`) |
| `answerability` | `lexical` | `lexical` | `lexical` | `llm` (escalates `partial`/`uncertain` only) |

Every rung writes the same ids, and every stage accepts either a mode string or a custom `Protocol` object (`Stage`, `Extractor`, `Resolver`, `ContradictionResolver`, `QueryPlanner`, `Seeder`, `Traverser`, `Reranker`, `AnswerabilityChecker`). Built-in and custom modes are registered in `ontolite.stages` (`StageRegistry`), and reusable tier profiles can be loaded explicitly from `.yaml`, `.toml`, or `.json` with `TierConfig.from_file(path, profile=...)` (no implicit dotfile discovery). One call can override the graph:

```python
cfg = ontolite.TierConfig.from_file("ontolite.yaml", profile="semantic")
with ontolite.open("definitions.db", config=cfg) as kb:
    kb.insert.facts(payload, resolver="fuzzy", contradiction="supersede")
    kb.insert.text(notes, source_id="notes/1", extraction="rules")
    kb.retrieve("active user", query_planner="llm_sql", seeds="bm25", traversal="ppr", reranker="lexical")
    kb.audit.list(stage="contradiction")
```

LLM calls run in a two-phase prepare -> commit flow outside SQLite's `BEGIN IMMEDIATE` write lock, verifying rival fingerprints before commit and logging escalations to `ol_audit`. Certified relations (`certified_by`) are never retired, even if an LLM contradiction resolver asks to supersede them.

## Maintenance

Nothing here runs until you call it. Decay, prune, and duplicate scans default to a dry run. `retrieve` does not change scores. There is no `dream` method. A product composes these primitives on a cron and applies its own policy.

```python
since = kb.meta.get("last_dream_at")
delta = kb.diff(since) if since else kb.diff("1970-01-01")
notes = kb.comments.list(since=since)                         # added since the watermark, every entity

scores = kb.maintenance.decay(half_life_days=30)              # plan
kb.maintenance.decay(half_life_days=30, dry_run=False)        # writes relevance, a seed tie-break

kb.usage.hit("definition:active-user")                       # one shown answer, not a prop rewrite
ranked = kb.entities.list(type="Definition", order="usage")

plan = kb.maintenance.prune(min_relevance=0.15)
plan = kb.maintenance.prune(older_than="2025-01-01", types=["Definition"], relation_types=["MENTIONS"])
kb.maintenance.prune(min_relevance=0.15, dry_run=False)       # soft-archive
kb.entities.list(type="Definition", include_archived=True)
kb.entities.update("definition:active-user", archived=False)  # revive
kb.maintenance.prune(min_relevance=0.15, dry_run=False, delete=True, include_certified=True)

pairs = kb.maintenance.duplicates(type="Definition")          # candidates, nothing written
kb.entities.merge("definition:active-user", "definition:au")  # keep, drop; reversible
kb.entities.unmerge(merge_id)

rivals = kb.contradictions.list()                            # current facts that break max_count and were left in place
kb.maintenance.dedupe_relations()
kb.maintenance.dedupe_relations(dry_run=False)

for proposal in kb.schema.suggest(min_nodes=3):
    pass                                                      # the product approves, the SDK does not

kb.meta.set("last_dream_at", "2026-11-25T00:00:00Z")
```

Certified relations, and the entities they connect, stay unless `include_certified=True`. Archiving an entity hides it from `retrieve` and keeps its comments. `diff` also lists `comments_added` for the same window.

## Events, Governed Operations, Passive Schedules & `Service`

OntoLite provides decorator-first contracts for operations, passive schedules, and transaction-aware lifecycle events — with zero background threads and optional Pydantic v2 support (`pip install "ontolite[pydantic]"`):

```python
from ontolite import Event, Schema, Service, entity, prop, source_priority

HEALTH_LADDER = source_priority("sla_policy", "csm_lead", "crm_sync")

@entity()
class Account:
    key: str = prop(index=True)
    health: str = prop(index=True, survivorship=HEALTH_LADDER)
    handles: list[str] = prop(default_factory=list, survivorship="union")

svc = Service(
    "cx_ledger",
    schema=Schema.from_models([Account]),
    views=["Account"],
    maintenance_defaults=True,
)

@svc.on("conflict.*")
def on_conflict(_kb, event: Event):
    print(f"Lock conflict: {event.name} on {event.target_id}")

@svc.write(source="csm_lead", atomic=True, audit=True, idempotent=True, require_actor=True)
def set_health(kb, *, account_id: str, health: str, actor: str):
    kb.entities.update(account_id, props={"health": health}, source="csm_lead")
    kb.entities.pin(account_id, "health", by=actor)
    return account_id

@svc.read(expose_mcp=True)
def account_brief(kb, account_id: str, as_of: str | None = None):
    return kb.neighborhood(account_id, as_of=as_of)

@svc.every("1d")
def check_conflicts(kb, since: str | None = None):
    return kb.maintenance.conflict_digest(since=since)

with svc.open("cx.sqlite") as kb:
    svc.bind(kb).set_health(account_id="account:acme", health="red", actor="csm:ana", idempotency_key="req-1")
    report = svc.run_maintenance(kb, only_due=True, dry_run=False)
    mcp_registry = svc.tools(read_only=True)   # auto-exposes @svc.read, blocks @svc.write
```

You can also use `kb.on(...)` (`ontolite.events`), `Ops` (`ontolite.ops`), and `Maintenance` (`ontolite.maintenance`, supporting `@maint.every("6h")` and `@maint.cron("0 2 * * *")`) standalone. Events emitted inside `with kb.batch():` buffer until `COMMIT` and drop cleanly on `ROLLBACK`.

## Configuration (`ontolite.yaml` / `.toml` / `.json`) & Profiles

Pass an explicit YAML, TOML (Python 3.11+), or JSON config file to manage store path, namespace, schema mode, and tier profiles (`light` in CI, `balanced` locally, `semantic`/`max` in production). Pure-stdlib YAML works out of the box with zero extra packages:

```yaml
# ontolite.yaml
store:
  backend: sqlite
  path: "${ONTOLITE_DB:-ledger.db}"
namespace: default
schema_mode: strict
tiers:
  level: balanced
  cap_policy: downgrade
profiles:
  ci:
    store: { path: ":memory:" }
    tiers: { level: light, max_tier: light }
  semantic:
    vector_cache: true
    tiers: { level: semantic, traversal: ppr, reranker: embedding }
```

```python
with ontolite.open_from_config("ontolite.yaml", profile="ci") as kb:
    ...
with svc.open_from_config("ontolite.yaml", profile="semantic", embedder=my_embedder) as kb:
    ...
```

## Portable Ontology Contracts (Backend-Agnostic)

OntoLite keeps Tier 0 single-file SQLite simple today while exposing contracts designed to survive a future swap to Postgres, DuckDB, or a distributed graph store:

- **Pluggable `Store`, `StoreCapabilities` & `StoreOps`:** `ontolite.open()` and `Service.open()` accept any `Store` implementation (`SQLiteStore` / `SQLiteStoreOps` is the default), expose `kb.capabilities`, and isolate dialect-specific storage operations behind a 5-domain `StoreOps` facade.
- **Structural `@interface` Polymorphism:** Declare shared traits (`@interface class Expirable`), query all implementing types with `kb.entities.implementing("Expirable")`, and reference interfaces in relation `from_types`/`to_types`.
- **Composable Lazy `ObjectSet`:** Chain `.where(...)`, bi-temporal `.pivot(rel, as_of=...)`, `.union()`/`.intersect()`/`.subtract()`, `.order_by(...)`, and `.to_spec()` without writing SQLite SQL.
- **Optimistic Concurrency & Dry-Run Preview:** Guard updates with `expected_revision=` (`ConflictError(code="revision_conflict")`), attach `AccessPolicy` + `SecurityContext`, and simulate `@svc.write` actions safely via `ops.preview(...)`.
- **Portable JSON Schema & Logical Snapshots:** Export/import schemas as Draft 2020-12 JSON Schema (`to_json_schema()`/`from_json_schema()`) and migrate full graph history losslessly via `kb.export_snapshot()` / `kb.import_snapshot()` (`format_version: 1`).

See [`docs/DEVELOPER_GUIDE.md`](docs/DEVELOPER_GUIDE.md) for full end-to-end recipes.

## Errors

```python
try:
    kb.entities.create("Active user", "Definition", id="definition:active-user")
except ontolite.ConflictError as err:
    err.code, err.field

try:
    kb.entities.update("definition:missing", name="Nope")
except ontolite.NotFoundError as err:
    err.code

try:
    kb.insert.facts({"entities": [{"nmae": "Active user"}]})
except ontolite.ValidationError as err:
    err.code          # "unknown_key", message names the closest field
```

`get` returns `None` for a miss. Every failure is an `ontolite.OntoliteError` with a `code` and, when one argument is at fault, a `field`.

## Tenancy

One tenant, one file. There is no `tenant_id` column.

```python
def open_tenant(tenant_id: str) -> ontolite.KB:
    return ontolite.open(f"/var/ontolite/{tenant_id}.db")

with ontolite.open("acme.db", namespace="billing") as kb:
    kb.namespace
```

A missed filter cannot return another tenant. Those rows are in another file. Delete, backup, and restore are the file. `kb.backup(dest)` writes a consistent SQLite snapshot of a live WAL file (`ontolite <db> backup DEST` on the CLI). Each file has its own writer. WAL allows many readers of that file. One process may hold many `KB`s. Do not write one connection from two threads.

`namespace` is a slice of one owner's file. It is not an account boundary. `kb.sql` sees only the namespace you opened. A question across tenants is your code opening two files.

## Drop-In Agent Memory (Cursor, Claude Code, Codex & Agent SDKs)

AI agents can use OntoLite directly out of the box—without a developer writing a custom `Service` or `Ops` app first—using bundled pure-YAML presets (`coding-agent`, `agent-memory`, `research`, `ops-ledger`), curated MCP toolsets, and built-in write guardrails:

```bash
# 1. Initialize a memory DB from a bundled preset (or any custom .yaml/.json file) and print MCP config
ontolite init .ontolite/memory.db --preset coding-agent --write-config ontolite.yaml --mcp cursor --actor agent:cursor

# 2. Seed initial context from existing repo docs (idempotent via replace_source)
ontolite .ontolite/memory.db ingest ./README.md ./docs

# 3. Audit what agents recorded, view conflicts, and preview induced schema upgrades
ontolite .ontolite/memory.db review --since 2026-11-01 --propose-schema
```

Run the MCP server with the focused 10-tool `agent` toolset (`brief`, `recall`, `remember`, `schema_inspect`, `sql_query`, `neighborhood`, `entity_get`, `entity_list`, `diff`, `contradictions_list`) and direct-write guardrails:

```json
{
  "mcpServers": {
    "ontolite": {
      "command": "python3",
      "args": [
        "-m", "ontolite", "mcp",
        "--db", ".ontolite/memory.db",
        "--toolset", "agent",
        "--actor", "agent:cursor",
        "--no-certify",
        "--no-delete"
      ]
    }
  }
}
```

- **Auto-framing MCP stdio:** `serve()` automatically mirrors either NDJSON (Cursor, Claude Code, Codex) or `Content-Length` framing, advertises live **MCP Resources** (`ontolite://schema`, `ontolite://preferences`, `ontolite://decisions`, `ontolite://conflicts`), and includes `initialize.instructions`.
- **Drop-in Agent Skill:** Copy [`skills/ontolite-memory/SKILL.md`](skills/ontolite-memory/SKILL.md) into `.cursor/skills/ontolite-memory/` or `~/.claude/skills/ontolite-memory/` so coding agents automatically `brief` before acting and `remember` decisions, preferences, and bug root causes.
- **Non-MCP Python agent loops (zero extra deps):** Export schemas straight from `ToolRegistry` for OpenAI/LiteLLM or Anthropic tool-calling:

```python
from ontolite.tools import default_registry

openai_tools = default_registry.to_openai_tools(toolset="agent", no_certify=True, no_delete=True)
anthropic_tools = default_registry.to_anthropic_tools(toolset="agent", no_certify=True, no_delete=True)
```

## CLI and MCP

```bash
ontolite init .ontolite/memory.db --list-presets
ontolite definitions.db insert facts facts.json --resolver fuzzy --contradiction supersede
ontolite definitions.db --config ontolite.yaml --profile ingest insert text "A qualified lead counts only after a demo is booked." --source notes
ontolite definitions.db ingest ./docs
ontolite definitions.db retrieve "what is a qualified lead" --as-of 2026-11-01 --traversal ppr
ontolite definitions.db entities list --type Definition
ontolite definitions.db relations list --from definition:active-user --type DEFINES
ontolite definitions.db preferences create user:default test_runner "pytest -q"
ontolite definitions.db decisions create "Keep SQLite JSON TEXT" --rationale "3.38+ compatibility"
ontolite definitions.db schema inspect
ontolite definitions.db sql "SELECT id, name FROM v_definition"
ontolite definitions.db audit list --stage contradiction
ontolite definitions.db readiness
ontolite definitions.db diff --since 2026-11-01
ontolite definitions.db review --since 2026-11-01 --propose-schema
ontolite definitions.db maintenance decay --half-life-days 30
ontolite definitions.db maintenance prune --min-relevance 0.15 --apply
ontolite mcp --db definitions.db --config ontolite.yaml --profile semantic --toolset agent --actor agent:cli --no-certify --no-delete
python -m ontolite --help
```

The MCP surface is powered by `ToolRegistry` (`ontolite.tools`), which derives JSON Schemas and stage-mode enums directly from handler signatures, supports `--toolset full|agent|readonly`, `--read-only`, `--actor`, `--no-certify`, and `--no-delete`, and lets applications register custom tools alongside the built-ins (`brief`, `recall`, `remember`, `insert_facts`, `insert_text`, `retrieve`, `check_answerable`, `readiness`, `diff`, `audit_list`, `schema_inspect`, `schema_lint`, `schema_patch`, `schema_propose_patch`, `sql_query`, `neighborhood`, `contradictions_list`, `preference_*`, `decision_*`, `comment_*`, entity/relation CRUD, `certify`, and `maintenance`).

## Examples & Modeling Guidelines

See [`docs/MODELING_GUIDELINES.md`](docs/MODELING_GUIDELINES.md) for schema normalization, relation cardinality (`M:N`, `1:N`, `N:1`, `1:1`), survivorship, pinning, SQL views, and passive maintenance standards. Runnable offline examples under `examples/`:

- [`examples/schema_models.py`](examples/schema_models.py) — typed `@entity`/`@relation` models across all cardinalities + `kb.schema.create_view(...)`
- [`examples/bordereaux_ledger.py`](examples/bordereaux_ledger.py) — Finance Ops monthly bordereaux ledger (`Binder`, `PolicyReturn`, `Insured`, `BordereauxFile`, `Controller`)
- [`examples/compliance_ledger.py`](examples/compliance_ledger.py) — Compliance Ops ledger (`Control`, `FrameworkRequirement`, `Regulation`, `Evidence`, `ExceptionWaiver`, `Finding`, `Owner`, `SystemAsset`)
- [`examples/cx_voc_ledger.py`](examples/cx_voc_ledger.py) — CX / Voice of Customer & Support Intelligence ledger (`CustomerAccount`, `ProductArea`, `VocSignal`, `VocTrend`, `CustomerMoment`, `AgentPersona`)
- [`examples/legal_fact_intelligence.py`](examples/legal_fact_intelligence.py) — Legal Fact Intelligence & Chronologies service (`Document` content-hash dedup + multi-Bates citations, Master Chronology, "who knew what & when", Partner Verify locks, `NonDuplicate` event separation, `Inconsistency` triage, `EventBus` stale brief flagging, and read-only `test_position` agent tool)
- [`examples/quickstart.py`](examples/quickstart.py), [`examples/maintenance_cron.py`](examples/maintenance_cron.py), [`examples/custom_protocols.py`](examples/custom_protocols.py), [`examples/tiered_ollama.py`](examples/tiered_ollama.py) — core SDK, passive maintenance, custom protocols, and local LLM/embedder patterns

## License

[MIT](LICENSE)
