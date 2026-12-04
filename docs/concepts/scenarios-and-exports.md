[`Docs`](../README.md) / Core Concepts / **Scenarios, Branching & Exports**

# Scenarios, Branching & Exports

In OntoLite, the **single ACID SQLite file is always the sole source of truth**. What-if sandboxes, staging branches, the local web console, graph snapshots, and Obsidian Markdown wikis all project from — or promote cleanly back into — that file.

---

## Ephemeral Scenarios, Staging Branches & Proposals

| Primitive | Lifetime | Purpose | Modifies Main? |
|---|---|---|---|
| **`with kb.scenario(name) as sim:`** | Context block (auto-deleted on exit) | Counterfactual simulations, dry-run what-ifs, policy testing | Never |
| **`with kb.branches.create(name) as br:`** | Short-lived `.db` staging file (tracked in `kb.branches.list()`) | Bulk ETL ingests, AI agent batches, isolated staging | Only on explicit atomic `br.promote()` |
| **`br.propose(title=...)` / `kb.proposals`** | Persisted review record in `ol_meta` (`open` → `merged` / `closed`) | GitHub-style PR review, passive CI `check()`, approval gates, atomic `merge()` (including MediaSet docs & citations) | Only when checks & review gates pass on `merge()` |

### Revision-Manifest Diffing & Lock-Safe Promotion

When `kb.branches.create()` forks a `.db` via SQLite's fast `backup()`, it stores an exact **fork revision manifest** (`ol_meta`) recording every active entity, relation, source version, and evidence ID at fork time. That makes `br.diff()` and `kb.proposals.diff(..., detailed=True)` immune to wall-clock granularity and detects three conflict types before touching main:

- **`pinned_field`** — branch edited a field pinned on main
- **`certified_relation`** — branch retired a relation certified on main
- **`concurrent_entity_edit`** — main and branch both modified the same field since fork

Choose how `br.promote()` / `kb.proposals.merge()` handles conflicts:
- **`on_conflict="raise"`** *(default)* — abort with `ConflictError` before writing anything
- **`on_conflict="respect_locks"`** — preserve pinned fields and certified relations while promoting all unlocked changes
- **`on_conflict="prefer_main"`** — preserve all locks *and* concurrent edits on main while promoting non-conflicting additions/updates

---

## Strictly One-Way Projections (Console, Graphs & Obsidian Wiki)

- **Local Web Console (`ontolite console <db>`):** Live zero-dependency UI over your SQLite file (supports `--read-only` to disable `Pin` and `Certify`).
- **Offline Graph Exports (`export-graph`):** Standalone interactive HTML, Mermaid, or Graphviz DOT (plus inline Jupyter `_repr_html_()`).
- **One-Way Markdown / Obsidian Export (`export_markdown()` / `export-wiki`):** Writes `<Type>/<slug>.md`, YAML frontmatter, `[[Type/slug|Name]]` wikilinks, `index.md`, `chronology.md`, and `log.md`.

> [!WARNING]
> **Why one-way Markdown?** Two-way Markdown ↔ SQLite sync breaks bi-temporal `known_at` immutability, cardinality validation, and `certified_by` locks. OntoLite stamps generated pages with `<!-- generated-by: ontolite -->` so `clean=True` prunes deleted entities while **never touching human-authored notes** in the same vault.

---

[← Tiers & Pipeline Stages](tiers-and-stages.md) · [Next: Modeling & Schema Design →](../guides/modeling-schema.md)
