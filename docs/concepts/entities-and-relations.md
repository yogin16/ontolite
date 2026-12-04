[`Docs`](../README.md) / Core Concepts / **Entities, Relations & IDs**

# Entities, Relations & IDs

OntoLite stores a typed property graph inside a single SQLite file. Understanding what should be a **node**, what should be a **relation**, and what should stay a **scalar field** keeps your graph clean and fast.

---

## Entities (`ol_entity`)

An **entity** is a durable object you open, link, and track across revisions — such as a `Company`, `Person`, `Contract`, `Control`, `Definition`, or `Module`.

Every entity stores:
- **`id`** — deterministic slug (`type:slug`, e.g., `company:acme`)
- **`type`** and **`name`** — entity type and human display name (renaming does not change `id`)
- **`props`** — typed JSON object with per-field revision history, survivorship metadata (`prop_meta`), and locks (`pinned_props`)
- **`aliases`**, **`external_ids`**, **`source_times`** — O(1) resolution anchors and upstream system timestamps
- **`domain`** — scalar filter label (e.g., `"growth"`, `"security"`)

---

## Relations (`ol_relation`)

A **relation** is a directed, typed, bi-temporal edge connecting two entities (`WORKS_AT`, `FOR_COMPANY`, `MAPS_TO`, `OWNS`) with optional `props`, `confidence`, `event_time`, and declared **cardinalities** (`1:1`, `N:1`, `1:N`, `M:N`).

> [!TIP]
> **The 4-Question Normalization Rule:** Make it a first-class entity + relation if it is multi-valued, has its own lifecycle/attributes, will be queried in reverse, or needs its own bi-temporal window or `certified_by` lock. Keep closed enums and pure scalar values (`currency="USD"`, `tier="enterprise"`) as indexed props.

---

## What Is *Not* a Node

OntoLite deliberately keeps three common clutter traps *out* of `ol_entity` so graph walks stay high-signal:

| Concept | Where It Lives | Why |
|---|---|---|
| **Domain / category label** | `entity.domain` column | Filtered directly without wasting a graph hop; not stored as `domain:growth` |
| **Review comments** | `ol_comment` (`kb.comments`) | Attached to an entity as an audit thread; preserved across `replace_source()` |
| **Preferences & Decisions** | `ol_preference`, `ol_decision` | First-class versioned governance records surfaced in `brief()` and `retrieve()` |

---

## Deterministic IDs

Deterministic IDs mean two runs or two pipelines ingesting the same fact converge on the exact same ID without needing a central ID generator:

```python
ontolite.entity_id("Definition", "Active user")                 # "definition:active-user"
ontolite.entity_id("Company", "Acme, Inc.")                     # "company:acme"
ontolite.entity_id("Language", "C++")                           # "language:c-plus-plus"
ontolite.relation_id("definition:active-user", "defines", "metric:distinct-user")
ontolite.normalize_rel_type("works at")                         # "WORKS_AT"
```

- `"Definition:Active user"` is accepted anywhere an entity ID is accepted and normalized to `"definition:active-user"`.
- Organization-like types strip a leading `"The"` and trailing `"Inc"`, `"Ltd"`, or `"Holdings"`. Pass an explicit `id=` when distinct legal entities share a base name.

---

[← Quickstart](../getting-started/quickstart.md) · [Next: Bi-Temporal History →](bitemporal-history.md)
