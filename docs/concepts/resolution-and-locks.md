[`Docs`](../README.md) / Core Concepts / **Resolution, Survivorship & Human Locks**

# Resolution, Survivorship & Human Locks

Multi-source graphs break down when noisy syncs overwrite human-verified facts or create duplicate nodes. OntoLite solves this natively with **tiered resolution**, **per-field survivorship**, and **hard human locks**.

---

## 1. Tiered Entity Resolution

Incoming mentions match existing entities using fast deterministic rules first, escalating only when configured:

1. **Tier 0 (`exact` / `default`):** Matches `external_ids`, declared business-key `identity_fields` (`prop(identity=True)`), exact normalized name, and declared `aliases`.
2. **Optional Escalation (`fuzzy` → `embedding` → `llm`):** Bounded candidate matching when names vary across unstructured sources.

To inspect potential matches without writing anything, call `kb.entities.candidates(surface, type=..., external_ids=...)`.

### Reversible Merges & Do-Not-Merge Locks

- **`kb.entities.merge(keep_id, drop_id, reason=...)`** atomically retargets all relations, evidence, and comments and records a reversible patch.
- **`kb.entities.unmerge(merge_id)`** restores the split entities and automatically creates a **`NonDuplicate` lock** (`prevent_rematch=True`).
- **`kb.entities.reject_duplicate(left, right, reason=...)`** permanently prevents look-alike distinct entities (e.g., `"Acme US"` vs. `"Acme UK"`) from ever being merged by resolvers or duplicate scans.

---

## 2. Per-Field Survivorship

Different fields on the same golden entity often have different trust rules. Declare survivorship directly on each field with `prop(survivorship=...)`:

| Strategy | Behavior | Ideal Field |
|---|---|---|
| `"last_write"` *(default)* | Latest write wins | Mutable operational fields |
| `"first_write"` | First non-empty value stays immutable | Origin / creation metadata |
| `source_priority("manual", "crm", "scanner")` | Higher-authority source wins | Status, risk rating, tier |
| `"most_recent_source_time"` | Newer upstream timestamp in `source_times` wins | Synced timestamps / statuses |
| `"longest"` | Longest string value wins | Descriptions, notes, verbatims |
| `"union"` | Merges JSON lists without duplicates | Tags, handles, secondary IDs |

Custom policies can implement the `SurvivorshipPolicy` protocol.

---

## 3. Hard Human Locks (`pin` & `certify`)

> [!IMPORTANT]
> Human verification locks are **commit-time invariants** — no automated sync, LLM contradiction resolver, or staging branch promotion can silently break them.

- **Field Pinning (`kb.entities.pin(entity_id, fields, by="steward:maya")`):** Blocks automated `upsert`, `update`, and property removal on the pinned fields (emitting `property_pinned` warnings, `conflict.pin_blocked` events, and `ol_audit` entries) unless a steward explicitly passes `override_pins=True`.
- **Relation Certification (`kb.relations.certify(rel_id, by="steward:maya")`):** Protects a relation from being retired by `supersede`, `ContradictionResolver` (even at `level="max"`), `replace_source()`, `prune()` (unless `include_certified=True`), or `kb.promote()`.

---

[← Bi-Temporal History](bitemporal-history.md) · [Next: Tiers & Pipeline Stages →](tiers-and-stages.md)
