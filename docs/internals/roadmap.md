[`Docs`](../README.md) / Internals / **Roadmap**

# OntoLite Roadmap

---

## v0.3 (Current — Implemented & Tested)

- **Declarative `GraphView`, Typed `refs(Model)` DSL & Grouped Aggregations (`views.py`, `dsl.py`, `resources/entities.py`):**
  - Declarative `GraphView` + `hop(...)` + `EdgeHop` hydrated in batched SQLite queries with zero N+1 round-trips via `kb.views.of(View)` and `kb.views.get(View, id)`.
  - Typed `refs(Model)` / `refs(GraphView)` boolean filter DSL supporting `&`, `|`, `~`, `.prefix()`, `.substring()`, `.icontains()`, `.contains()`, `.in_()`, `.nin()`, `.exists()`, and typed `OrderSpec` (`.asc()` / `.desc()`), compiling directly into the backend-agnostic `EntitySet.to_spec()` JSON AST.
  - Public `EntitySet` with four orthogonal query verbs (`.where()`, `.pivot()`, `.include()`, `.rollup()` / `.with_derived()`) plus native `.count_by(field)` and `.group_by(field, agg=...)`.
- **Ergonomic API Cohesion (`kb.py`, `branching.py`, `resources/export.py`, `cli.py`):**
  - Scoped read-only bi-temporal view `kb.at(as_of=..., known_at=...)` (`TemporalKB`) threading time automatically across `.entities`, `.relations`, `.views`, `.neighborhood()`, `.retrieve()`, and `.recall()`.
  - Fluent `Branch` handle (`with kb.branches.create(...) as br:` → `br.diff()`, `br.promote()`, `br.discard()`) alongside ephemeral `with kb.scenario(...) as sim:`.
  - Unified `kb.export` namespace (`wiki`, `graph`, `html`, `mermaid`, `dot`, `snapshot`, `backup`) and subcommand-first CLI (`ontolite export graph|wiki|snapshot <db> ...`, `ontolite branch create|diff|promote <db> ...`, `ontolite mcp <db>`).
  - Consistent `.history(id)` across `entities` and `relations`, unified `kb.schema.propose()` / `kb.schema.apply()`, typed `BriefResult` / `RecallResult` with consistent `max_tokens` / `detail` / `grounding`, and a curated top-level `ontolite.__all__`.
- **Zero-Dependency Local Web Console & Visual Exporters (`console.py`, `viz.py`):**
  - `ontolite console <db> [--port] [--read-only] [--actor]` built on stdlib `http.server` + a single offline HTML file: interactive SVG Ontology Graph, Instance Graph Explorer, Master Chronology rug-plot, bi-temporal Entity Inspector Drawer (`pin`/`unpin`, `certify`/`uncertify`), Conflicts & Audit, Hybrid Recall, and sandboxed read-only SQL Workbench.
  - Offline interactive HTML graph export, inline Jupyter `_repr_html_()` on `Neighborhood` and `Retrieval`, plus pure-stdlib **Mermaid** and **Graphviz DOT** exporters.
- **One-Way Markdown / Obsidian Wiki Export (`export_md.py`):**
  - `kb.export.wiki(dest_dir, body_prop=..., types=..., clean=True)` rendering `<Type>/<slug>.md`, YAML frontmatter, `[[Type/slug|Name]]` wikilinks, `index.md`, `chronology.md`, and `log.md` while preserving human-authored notes via `<!-- generated-by: ontolite -->`.
- **Progressive Disclosure (`L0`/`L1`/`L2`), Zero-LLM Ontology Grounding & Typed `.link.<side>` Handles:**
  - `detail="compact" | "summary" | "full"` and `grounding=True` across `retrieve()`, `brief()`, `recall()`, and MCP tools, plus model-instance persistence (`kb.entities.create(Model(...))`).
- **Foundation Carried Forward from v0.2:**
  - Pure-stdlib SQLite core (`dependencies = []`, Python 3.9–3.14, SQLite 3.38+, zero background threads), unified 4-level tier ladder (`light` → `balanced` → `semantic` → `max`), 8 pluggable `Protocol` stages, 2-phase prepare → commit writes, bi-temporal entity/relation history, arrival-order-independent `supersede` & non-destructive endpoint re-settling, per-field survivorship + `pin`/`certify`/`NonDuplicate`, `@interface` polymorphism, `expected_revision` OCC, atomic `kb.schema.patch` + Draft 2020-12 JSON Schema, `Service`/`Actions`/`EventBus`/`Maintenance`, `kb.media` MediaSet & pluggable `BlobStore`, YAML/TOML/JSON profiles, bundled agent presets, stdio MCP server, and OpenAI/Anthropic exporters.

---

## v0.4 — Scalable Backends, Optional Accelerators & Team Transport

- **Optional Multi-Writer `Store` + `StoreOps` Adapters:** `PostgresStore` (`ontolite[postgres]`) and `DuckDBStore` (`ontolite[duckdb]`) plugging directly behind `Store` + `StoreCapabilities` + `StoreOps` + `kb.export.snapshot()` / `import_snapshot()` with zero changes to domain `Service`, `EntitySet`, `GraphView`, or MCP code.
- **Optional Vector Accelerator:** Opt-in `sqlite-vec` integration when installed, keeping the pure-stdlib JSON `ol_embedding` cache as zero-dep default.
- **Enterprise MDM Scale-Ups (Opt-In):** Raw source crosswalk (`XREF`) retention for rule-change golden-record replay and multi-attribute blocking + 3-band stewardship thresholds for 100k+ entity graphs.
- **Console v2 Views:** Interactive `schema.propose()` review UI, checkpoint & staging-branch `diff` viewer, and pan/zoom multi-hop subgraph inspection inside `ontolite console`.
- **Streamable HTTP MCP & Framework Adapters:** Optional `ontolite mcp --http` transport for shared local/team servers, thin optional adapters under `src/ontolite/adapters/` (LangGraph `BaseStore`, Agno `Toolkit`), and optional Neo4j Ontology Graph Spec YAML/JSON interop.

---

[← Ecosystem Research](research.md) · [Back to Docs Home →](../README.md)
