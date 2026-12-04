[`Docs`](../README.md) / Core Concepts / **Bi-Temporal History**

# Bi-Temporal History

Overwriting a row erases institutional memory. OntoLite **never destroys active history** — every entity update and relation change writes a new revision while preserving two independent time axes.

---

## Two Independent Time Axes

| Axis | Query Parameter | Columns | Question Answered |
|---|---|---|---|
| **Valid Time** | `as_of` | `event_time`, `invalidated_at` | *"What was true in the real world on date X?"* |
| **Transaction Time** | `known_at` | `created_at`, `invalidated_known_at` | *"What did this database believe on date Y?"* |

```text
Valid time (event_time) ──►  2026-01-15: Ann joined Acme
                             2026-06-01: Ann moved to Globex (supersedes Acme)
                             2026-07-10: Backdated correction learned on 2026-07-10

Query (as_of="2026-03-01")                         -> Acme
Query (as_of="2026-07-01", known_at="2026-07-05")  -> state BEFORE the July 10 correction arrived
Query (as_of="2026-07-01", known_at="2026-07-15")  -> state AFTER the July 10 correction arrived
```

> [!IMPORTANT]
> When a relation is retired or superseded, OntoLite atomically stamps **both** `invalidated_at` (valid time) and `invalidated_known_at` (transaction time) inside the same SQLite transaction as the new revision.

---

## Arrival-Order-Independent Superseding

Real-world feeds arrive out of order (a Q1 bordereaux resend arrives after Q2, or a backdated endorsement lands late). OntoLite's `supersede` mode settles rival relations deterministically by `(event_time, id)` regardless of arrival order — and automatically re-settles endpoints non-destructively on `delete`, `uncertify`, `event_time` shifts, and `unmerge` while preserving `known_at` immutability.

---

## Bi-Temporal APIs Across the SDK

- **Entity revisions:** `kb.entities.get(id, as_of=..., known_at=...)` and `kb.entities.versions(id)`
- **Relation history:** `kb.relations.list(..., as_of=..., known_at=...)` and `kb.relations.revisions(rel_id)`
- **1-hop graph slice:** `kb.neighborhood(id, as_of=..., known_at=...)` reconstructs an entity + all incoming/outgoing edges + hydrated neighbors at one exact `(as_of, known_at)` point
- **Retrieval & pivots:** `kb.retrieve(query, as_of=..., known_at=...)` and `ObjectSet.pivot(..., as_of=..., known_at=...)`
- **Audit diffs & checkpoints:** `kb.diff(since, until)` returns everything learned in a transaction-time window; `kb.checkpoint(name, prev_name=..., snapshot_path=...)` records a named watermark, diff, and consistent backup in one call

---

[← Entities, Relations & IDs](entities-and-relations.md) · [Next: Resolution, Survivorship & Human Locks →](resolution-and-locks.md)
