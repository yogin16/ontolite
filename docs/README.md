# OntoLite Documentation

**A versioned, bi-temporal knowledge base & ontology ledger in one SQLite file.**
Pure Python stdlib (3.9–3.14) · zero required dependencies · zero servers · zero background threads · `v0.3.0`

---

## Navigation

### Getting Started
- [Introduction](getting-started/introduction.md) — What OntoLite is, when to use it, and its 4 progressive layers
- [Installation](getting-started/installation.md) — Python 3.9–3.14 setup, optional extras, and verification
- [Quickstart](getting-started/quickstart.md) — Zero to running in 5 minutes across AI agents, simple Python, or typed ontologies

### Core Concepts
- [Entities, Relations & IDs](concepts/entities-and-relations.md) — Nodes, edges, deterministic slugs, and what is *not* a node
- [Bi-Temporal History](concepts/bitemporal-history.md) — Valid time (`as_of`) vs. transaction time (`known_at`), revisions, and `diff`
- [Resolution, Survivorship & Human Locks](concepts/resolution-and-locks.md) — Multi-source merging, per-field survivorship, `pin`, `certify`, and `NonDuplicate`
- [Tiers & Pipeline Stages](concepts/tiers-and-stages.md) — The 4-level ladder (`light` → `max`), 8 pluggable stages, and 2-phase commits
- [Scenarios, Branching & Exports](concepts/scenarios-and-exports.md) — Ephemeral what-if clones, lock-safe staging branches, and one-way projections

### Guides
- [Modeling & Schema Design](guides/modeling-schema.md) — `@entity`, `@relation`, `@interface`, `prop()`, normalization rules, `schema.propose()` & `lint()`
- [Querying, GraphViews & Retrieval](guides/querying-and-retrieval.md) — `EntitySet`, `GraphView`, `refs(Model)` boolean DSL, `.include()`, `.rollup()`, `.count_by()`, `kb.at()`, and `retrieve()`
- [Scenarios, Branching & Proposals](guides/branching-and-staging.md) — `kb.scenario()`, registered `kb.branches`, pull-request proposals (`br.propose()`, `kb.proposals`, `ontolite pr`), and lock policies
- [Local Console, Graphs & Wiki Export](guides/console-and-exports.md) — `ontolite console` (including Proposals, Wiki & Media tabs), `examples/ledger_hub/` multi-repo GitHub-like UI, unified `kb.export.*`, and Jupyter `_repr_html_()`
- [Governed Services & Maintenance](guides/governed-services.md) — `Service`, `@action`, stackable `@trigger`, passive durable outbox `drain()`, `actions.preview()`, `AccessPolicy`, `EventBus`, and passive `Maintenance`
- [AI Agents & MCP Server](guides/agents-and-mcp.md) — `ontolite init`, bundled presets, `SKILL.md`, stdio MCP guardrails, and OpenAI/Anthropic loops
- [Configuration & Profiles](guides/configuration.md) — Multi-format `ontolite.yaml` / `.toml` / `.json` profiles and `${ENV_VAR:-default}`
- [Extending Stages & Swapping Backends](guides/extending-and-backends.md) — Custom `LLMClient`/`Embedder`/`Stage` protocols, `Store`/`StoreOps`, `BlobStore` (`kb.media`), and portable snapshots

### Reference
- [Python SDK Reference](reference/python-sdk.md) — Complete API surface, `where` operators, 8-stage mode table, errors, and tenancy
- [CLI Reference](reference/cli.md) — Every `ontolite` command and flag grouped by workflow
- [MCP Reference](reference/mcp.md) — Toolsets (`agent` / `full` / `readonly`), MCP Resources, and write guardrails

### Internals & Ecosystem
- [Architecture](internals/architecture.md) — SQLite schema (`ol_*`), FTS5, views, `set_authorizer()` sandbox, and module boundaries
- [Architecture Decision Records (ADRs)](internals/decisions.md) — Design rationale (ADR-001 through ADR-012)
- [Ecosystem Research](internals/research.md) — Fact-checked comparison across Palantir OSDK, SelfGraph, Graphiti, Cognee, TypeDB, TerminusDB, and Drivine
- [Roadmap](internals/roadmap.md) — Shipped in `v0.3` and planned for `v0.4`

---

> [!TIP]
> **New here?** Start with [Introduction](getting-started/introduction.md) and [Quickstart](getting-started/quickstart.md), or launch the interactive Legal Fact Intelligence demo locally in one command:
> ```bash
> python3 examples/legal_fact_intelligence.py --db meridian.db --console
> ```
