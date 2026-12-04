# OntoLite

**A versioned, bi-temporal knowledge base & ontology ledger in one SQLite file.**
Pure Python stdlib (3.9–3.14) · zero required dependencies · zero servers · zero background threads.

> [**Docs Home**](docs/README.md) · [**Quickstart**](docs/getting-started/quickstart.md) · [**Core Concepts**](docs/concepts/entities-and-relations.md) · [**Guides**](docs/guides/modeling-schema.md) · [**Reference**](docs/reference/python-sdk.md) · [**Architecture**](docs/internals/architecture.md) · [**Research**](docs/internals/research.md) · [**Roadmap**](docs/internals/roadmap.md) · [**Changelog**](CHANGELOG.md)

<p align="center">
  <img src="docs/assets/console-overview.png" alt="OntoLite Local Web Console — Ontology Graph and KPI Overview" width="100%" />
</p>

---

## Why OntoLite?

Agent memory, operational ledgers, and domain knowledge systems rarely need 10-hop global graph analytics. They need **typed entities & relations, 1–3 hop hybrid retrieval, bi-temporal truth (`as_of` + `known_at`), per-field survivorship, human verification locks (`pin` / `certify`), and passive hygiene** — without operating separate relational, graph, and vector databases.

- **One ACID SQLite file, zero dependencies:** Pure Python stdlib (`dependencies = []`, SQLite 3.38+ WAL + FTS5 + JSON `TEXT`). No daemon, no background threads, no mandatory LLM or API keys.
- **Non-destructive bi-temporal history & hard human locks:** Every revision is preserved. Human-pinned fields and certified relations can never be silently overwritten by automated syncs, LLM resolvers, or branch promotions.
- **Progressive by design:** Start with 3 verbs (`remember` / `recall` / `brief`) or zero-code MCP presets — then graduate to typed `@entity`/`@relation`/`@interface` schemas, lazy `ObjectSet` queries, `scenario()`/`branch()` staging, and governed `Service` actions on the exact same `.db` file.
- **Portable contracts:** Swap in embeddings, an LLM, or a future `PostgresStore` / `DuckDBStore` behind `Store` + `StoreOps` + `export_snapshot()` without rewriting domain logic.

---

## Install

```bash
pip install ontolite
pip install "ontolite[pydantic]"   # optional: Pydantic v2 BaseModel support
pip install "ontolite[yaml]"       # optional: PyYAML (pure-stdlib YAML works without it)
```

---

## 60-Second Quickstart

### Option A — Typed Python Ontology, Time Travel & Local Console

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

    # Typed boolean filters, batched rollups & grouped aggregations
    c = ontolite.refs(Company)
    accounts = kb.entities.of(Company).where(c.tier == "enterprise").rollup("contracts", "FOR_COMPANY", direction="in").all()
    by_tier = kb.entities.of(Company).count_by("tier")

    # Scoped bi-temporal read-only view with deterministic zero-LLM ontology grounding
    ctx = kb.at(as_of="2026-01-20").retrieve("Acme contract", grounding=True).context
```

### Option B — Zero-Code AI Agent Memory (Cursor, Claude Code, Codex)

```bash
# 1. Create a memory DB, starter ontolite.yaml, and copy-paste MCP config (with agent guardrails)
ontolite init .ontolite/memory.db --preset coding-agent --write-config ontolite.yaml --mcp cursor --actor agent:cursor

# 2. Seed context from repo docs & inspect visually in your browser
ontolite .ontolite/memory.db ingest ./README.md ./docs
ontolite console .ontolite/memory.db --port 8765
```

> Want the 3-verb simple memory API (`remember` / `recall` / `brief`), OpenAI/Anthropic tool loops, or presets? See the [**Quickstart**](docs/getting-started/quickstart.md) and [**AI Agents & MCP Guide**](docs/guides/agents-and-mcp.md).

---

## Key Capabilities

### 1. Zero-Dependency Local Web Console, Graph & Wiki Exports

Inspect any `.db` file locally via Python's stdlib `http.server` + a single offline HTML file — or export standalone graphs (HTML, Mermaid, DOT, Jupyter `_repr_html_()`) and one-way Obsidian Markdown vaults:

```bash
ontolite console ledger.db --port 8765 --actor steward:maya       # add --read-only to disable Pin/Certify writes
python3 examples/legal_fact_intelligence.py --db meridian.db --console  # launch full Legal Fact Intelligence demo
ontolite export graph ledger.db graph.mmd --format mermaid        # html | mermaid | dot
ontolite export wiki ledger.db ./vault --body-prop summary        # one-way Obsidian vault (preserves human notes)
```

<details>
<summary><strong>Preview Console Screenshots</strong> (Instance Graph Explorer · Master Chronology · Conflicts & Inspector Drawer)</summary>

<br />

**Instance Graph Explorer** — color-coded zero-overlap type columns, double-click radial 1–2 hop focus, certified edges (`✓`), and one-click HTML export:

![OntoLite Console — Instance Graph Explorer](docs/assets/console-graph.png)

**Master Chronology** — interactive temporal rug-plot, source/Bates citation pills, and `🛡️ Verified` lock badges:

![OntoLite Console — Master Chronology](docs/assets/console-chronology.png)

**Conflicts, Audit & Entity Inspector Drawer** — side-by-side conflicts, `NonDuplicate` locks, bi-temporal revisions, 1-hop mini-graph, and one-click `Pin` / `Certify ✓`:

![OntoLite Console — Conflicts and Entity Inspector Drawer](docs/assets/console-drawer.png)

</details>

### 2. What-If Scenarios, Staging Branches & Pull-Request Proposals

Simulate changes safely or stage bulk ETL / AI agent runs in isolated SQLite clones, review structured field/edge diffs with human-lock warnings and passive CI checks, and merge atomically without breaking pins or certifications:

```python
with kb.scenario("pricing-what-if") as sim:
    sim.entities.update(acme.id, props={"tier": "pro"}, override_pins=True)
# Main KB untouched; temporary clone auto-cleaned on exit.

with kb.branches.create("agent/ingest-q2", path="staging.db") as br:
    br.entities.create(Company(name="Globex", key="GLBX", tier="pro"))
    pr = br.propose(title="Q2 agent ingest", author="agent:bot", reviewers=["steward:maya"])

kb.proposals.check(pr.id)                                          # passive schema_lint, readiness & lock checks
kb.proposals.approve(pr.id, body="Verified", by="steward:maya")
kb.proposals.merge(pr.id, on_conflict="respect_locks", by="steward:maya", discard_branch=True)
```

Browse that same flow in [LedgerHub](examples/ledger_hub/README.md), a zero-dependency GitHub-style UI over several ledger repos: `PYTHONPATH=src python3 examples/ledger_hub/server.py --port 8787`.

### 3. Progressive 4-Tier Ladder (Offline & Free by Default)

Every write and retrieval stage runs deterministically at Tier 0 (`light` / `balanced`), with optional opt-in escalation to `semantic` (embeddings + PPR) or `max` (gray-zone LLM) capped by `max_tier`:

| Tier (`level`) | External Clients | Network / LLM Calls | Offline Eval (`evals/runner.py`) | Best Fit |
|---|---|---|---|---|
| **`light`** | None (pure stdlib) | `0` | `3/8` (`0` embed, `0` LLM) | CI, fast unit tests, strict ledgers |
| **`balanced`** *(default)* | None (pure stdlib) | `0` | `6/8` (`0` embed, `0` LLM) | Local dev, offline MDM & agent memory |
| **`semantic`** | `Embedder` *(optional)* | Embeddings only | `7/8` (`7` embed, `0` LLM) | Paraphrase retrieval & PPR traversal |
| **`max`** | `Embedder` + `LLMClient` | Gray-zone only | `8/8` (`7` embed, `23` LLM) | Unstructured text ingest & QA escalation |

---

## How OntoLite Compares

| Capability | Palantir OSDK | Graphiti / Zep | Cognee | TypeDB 3 | TerminusDB | **OntoLite (v0.3)** |
|---|---|---|---|---|---|---|
| **Runtime** | Managed cloud | External graph DB | Tri-store / `cognee-rs` | Rust server | Rust + Prolog server | **Single SQLite file, pure stdlib, zero threads** |
| **Zero-LLM Offline Mode** | N/A | No (LLM on write) | No (LLM on ingest) | Yes | Yes | **Yes (`light` / `balanced` default + `max_tier` cap)** |
| **Bi-Temporal History** | Transaction-time opt-in | Bi-temporal edges | Evolving graph | Manual | Transaction-time only | **Full bi-temporal entities & relations + arrival-order-independent `supersede`** |
| **MDM Survivorship & Locks** | Upstream pipelines | LLM dedup only | Extraction dedup | Constraints only | Doc IDs only | **Per-field `survivorship`, `pin`, `certify`, reversible `merge`/`unmerge`, `NonDuplicate`** |
| **Scenarios & Staging** | Cloud Scenarios | None | None | None | Git branch DAG | **Ephemeral `scenario()` + lock-safe `branch()` / `diff_branch()` / `promote()`** |
| **Console, Visual & Wiki** | Managed Foundry UI | Neo4j Browser | Cognee UI | TypeDB Studio | Dashboard | **Zero-dep `ontolite console`, HTML/Mermaid/DOT, Jupyter `_repr_html_()`, one-way `export-wiki`** |

*See [`docs/internals/research.md`](docs/internals/research.md) for the full 7-platform, 14-row fact-checked matrix (including SelfGraph and Drivine) and primary-source citations.*

---

## Documentation

Browse the full Mintlify-structured handbook starting at [**`docs/README.md`**](docs/README.md):

| Section | Start Here | Highlights |
|---|---|---|
| **Getting Started** | [**Introduction**](docs/getting-started/introduction.md) · [**Installation**](docs/getting-started/installation.md) · [**Quickstart**](docs/getting-started/quickstart.md) | 5-minute tracks for zero-code AI agents, 3-verb memory, and typed ontologies |
| **Core Concepts** | [**Entities & Relations**](docs/concepts/entities-and-relations.md) · [**Bi-Temporal History**](docs/concepts/bitemporal-history.md) · [**Locks & Survivorship**](docs/concepts/resolution-and-locks.md) | Deterministic IDs, `as_of`/`known_at`, human locks, 4-tier ladder & staging |
| **Guides** | [**Modeling & Schema**](docs/guides/modeling-schema.md) · [**Querying & Retrieval**](docs/guides/querying-and-retrieval.md) · [**Branching**](docs/guides/branching-and-staging.md) · [**Console & Exports**](docs/guides/console-and-exports.md) | `@interface`, `ObjectSet`, `with_derived()`, `Service`/`Actions`, `kb.media`, `ontolite console`, `export-wiki`, MCP & configs |
| **Reference** | [**Python SDK**](docs/reference/python-sdk.md) · [**CLI**](docs/reference/cli.md) · [**MCP & Agent Tools**](docs/reference/mcp.md) | Complete signatures, `where` operators, CLI flags, toolsets & guardrails |
| **Internals** | [**Architecture**](docs/internals/architecture.md) · [**ADRs**](docs/internals/decisions.md) · [**Research**](docs/internals/research.md) · [**Roadmap**](docs/internals/roadmap.md) | SQLite schema, 2-phase commits, ADRs 001–012, competitive analysis & v0.4 roadmap |

---

## Runnable Examples

All examples run 100% offline with zero API keys (`PYTHONPATH=src python3 examples/<file>.py`):

- [`examples/quickstart.py`](examples/quickstart.py) & [`examples/schema_models.py`](examples/schema_models.py) — core SDK, typed models across all cardinalities, and SQL views
- [`examples/ledger_hub/`](examples/ledger_hub/README.md) — GitHub-style multi-repo UI for pull requests, human locks, wiki, and MediaSet (`PYTHONPATH=src python3 examples/ledger_hub/server.py --port 8787`)
- [`examples/legal_fact_intelligence.py`](examples/legal_fact_intelligence.py) — litigation fact graph, Master Chronology, Bates citations, partner verification locks, and `--console` viewer
- [`examples/compliance_ledger.py`](examples/compliance_ledger.py), [`examples/bordereaux_ledger.py`](examples/bordereaux_ledger.py), [`examples/cx_voc_ledger.py`](examples/cx_voc_ledger.py) — multi-source operational ledgers with survivorship, `Service`, and passive `Maintenance`
- [`examples/maintenance_cron.py`](examples/maintenance_cron.py), [`examples/custom_protocols.py`](examples/custom_protocols.py), [`examples/tiered_ollama.py`](examples/tiered_ollama.py) — external scheduling, custom stages, and local OpenAI-compatible / Ollama endpoints

## License

[MIT](LICENSE)
