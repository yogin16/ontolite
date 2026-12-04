[`Docs`](../README.md) / Guides / **Console, Graph Exports & Obsidian Wiki**

# Console, Graph Exports & Obsidian Wiki

OntoLite gives humans three zero-dependency ways to inspect, explore, and share a knowledge base — all projecting cleanly from your single SQLite file via `ontolite console`, the unified `kb.export` namespace, and `ontolite export`.

---

## 1. Local Web Console (`ontolite console`)

Launch an offline, pure-stdlib web UI over any OntoLite database:

```bash
ontolite console ledger.db --port 8765 --actor steward:ana
# Pass --read-only to disable Pin/Unpin and Certify/Uncertify actions
```

### Schema Ontology Graph
Visualizes every entity type, interface, relation cardinality, and live node count across your ontology:

![OntoLite Console — Schema Overview & Ontology Graph](../assets/console-overview.png)

### Instance-Level Graph Explorer & Master Chronology
- **Graph Explorer:** Interactive SVG force/radial graph of actual entities and bi-temporal edges, with type filtering, depth control, and one-click HTML/Mermaid/DOT export.
- **Chronology:** Interactive rug-plot timeline across valid time (`event_time`) and transaction time (`created_at`).

![OntoLite Console — Instance Graph Explorer](../assets/console-graph.png)

![OntoLite Console — Master Chronology](../assets/console-chronology.png)

### Bi-Temporal Entity Inspector, Proposals (PRs), Wiki/Media & SQL Workbench
- **Entity Inspector Drawer:** Inspect entity props, 1-hop SVG mini-graph, full revision history, review comments, and one-click `Pin` / `Unpin` and `Certify` / `Uncertify`.
- **Proposals (PRs) & Wiki/Media Tabs:** Review `kb.proposals` with structured field/edge diffs, lock warnings, passive CI checks, inline Approve / Request Changes / Merge buttons, and inspect `kb.wiki` pages and `kb.media` documents/chunks.
- **Conflicts, Audit & SQL Workbench:** Review contradiction/pin alerts, audit logs, hybrid `recall`, and run sandboxed read-only SQL against materialized views.
- **Multi-Repo GitHub-Style Demo (`examples/ledger_hub/`):** Launch `PYTHONPATH=src python3 examples/ledger_hub/server.py --port 8787` to explore multiple `.db` ledgers side-by-side with Primer Light/Dark themes, `⌘K` command palette, PR review/merge boxes, live AI Agent PR simulation, and passive Actions outbox draining.

![OntoLite Console — Conflicts and Entity Inspector Drawer](../assets/console-drawer.png)

---

## 2. Unified `kb.export` Namespace (Graphs, Wiki, Snapshots & Backups)

Every read-only projection lives under **`kb.export`**:

```python
# Offline visual graphs (HTML, Mermaid, Graphviz DOT)
kb.export.graph("graph.html", format="html", depth=2)
kb.export.graph("graph.mmd",  format="mermaid", depth=2)
kb.export.graph("graph.dot",  format="dot", depth=2)

# Or return strings directly in memory
mermaid_src = kb.export.mermaid(depth=2, direction="LR")
dot_src = kb.export.dot(depth=2)
html_src = kb.export.html(title="Compliance Graph")

# Canonical logical snapshot & consistent SQLite backup
snap = kb.export.snapshot(include_audit=True)
kb.export.backup("ledger-backup.db")
```

```bash
# Subcommand-first CLI
ontolite export graph ledger.db graph.html --format html --depth 2
ontolite export graph ledger.db graph.mmd  --format mermaid --depth 2
ontolite export graph ledger.db graph.dot  --format dot --depth 2
ontolite export snapshot ledger.db snapshot.json --include-audit
```

### Jupyter / IPython Inline Rendering

`Neighborhood` and `Retrieval` implement `_repr_html_()`, so evaluating `kb.neighborhood(entity_id)` or `kb.retrieve("...")` in a notebook renders an interactive offline graph inline automatically.

---

## 3. SQLite-Native Virtual Wiki (`kb.wiki`) & One-Way Materialization

Alongside structured entities and relations, `kb.wiki` stores living Markdown pages at hierarchical paths inside the **same ACID SQLite file** (zero DDL migration, full bi-temporal history, human `pin` locks, and `kb.branches` staging):

```python
# Write a living page: auto-syncs [[wikilinks]] -> LINKS_TO & [cite:source] -> ol_evidence!
kb.wiki.write(
    "projects/japan-sprint",
    body="# Japan Sprint\nLed by [[person:maya]] [cite:session/2026-08-12].\n",
    tags=["design"],
)

# Filesystem-like exploration & L0 Knowledge Map (also exposed at MCP ontolite://index)
kb.wiki.index()                      # compact L0 Markdown map of pages, entities, notes & sessions
kb.wiki.ls("projects/")              # immediate subdirectories + pages
kb.wiki.glob("projects/*.md")        # path pattern matching
kb.wiki.grep("Japan", include_entities=True, include_sessions=True)
kb.wiki.backlinks("person:maya")
kb.wiki.history("projects/japan-sprint")
kb.wiki.pin("projects/japan-sprint", by="steward:maya")

# One-way 3-layer Brain workspace materialization (knowledge/, notes/, sessions/, index.md)
kb.wiki.materialize("./memory")      # layout="brain" (default)
```

For classic flat Obsidian vaults (`<Type>/<slug>.md` with `[cite:N]` evidence footnotes):

```python
summary = kb.export.wiki(
    "./vault",
    body_prop="summary",   # optional prop rendered as main Markdown prose
    types=None,            # or ["Control", "Owner"] to export a subset
    layout="flat",         # "flat" (Obsidian vault) or "brain" (knowledge/ + notes/ + sessions/)
    clean=True,            # prunes stale generated pages; preserves human notes!
)
```

```bash
ontolite wiki index ledger.db
ontolite wiki ls ledger.db projects/
ontolite wiki grep ledger.db "Japan" --include-entities --include-sessions
ontolite wiki materialize ledger.db ./memory
ontolite export wiki ledger.db ./vault --body-prop summary --layout flat
```

### Materialized Layouts (`layout="flat"` vs `layout="brain"`)

```text
memory/  (layout="brain" — kb.wiki.materialize)
├── index.md                         # Compact L0 Knowledge Map
├── chronology.md                    # Unified timeline of dated entities & bi-temporal relations
├── log.md                           # Recent audit & decision log
├── knowledge/
│   ├── projects/japan-sprint.md     # Authored WikiPage + backlinks + [cite:N] evidence footnotes
│   └── Control/mfa-everywhere.md    # Structured entity dossier + [[wikilinks]] + [cite:N]
├── notes/
│   ├── preferences.md
│   ├── decisions.md
│   └── comments.md
└── sessions/
    ├── index.md
    └── session-2026-08-12.md        # Raw ingested source transcripts
```

> [!TIP]
> Every generated file carries `<!-- generated-by: ontolite -->`. When `clean=True` runs on subsequent exports, OntoLite removes stale generated pages while **never touching human-authored Markdown notes** you keep in the same folder.

---

[← Scenarios & Staging Branches](branching-and-staging.md) · [Next: Building a Governed Service →](governed-services.md)
