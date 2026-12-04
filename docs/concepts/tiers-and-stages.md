[`Docs`](../README.md) / Core Concepts / **Tiers & Pipeline Stages**

# Tiers & Pipeline Stages

OntoLite is **deterministic and 100% offline at Tier 0**, with a unified 4-level ladder and 8 pluggable pipeline stages so you pay for embeddings or LLM calls *only* where your workload genuinely benefits.

---

## The 4-Level Tier Ladder

```text
light ──────────► balanced (default) ──────────► semantic ──────────► max
Pure stdlib       Pure stdlib                    + Embedder           + Embedder + LLM
0 network calls   0 network calls                0 LLM calls          Gray-zone escalations only
CI & unit tests   Local dev & offline ledgers    Paraphrase + PPR     Unstructured text & QA
```

| Stage | `light` | `balanced` *(default)* | `semantic` | `max` |
|---|---|---|---|---|
| **Extraction** | `regex` | `regex` *(or `llm` if provided)* | `rules` | `llm` *(fallback `rules`)* |
| **Resolution** | `exact` (+ `identity_fields`) | `default` (+ `external_ids`, aliases) | `embedding` *(fallback `fuzzy`)* | `llm` *(fallback `embedding`)* |
| **Contradiction** | `warn` | `warn` | `supersede` | `llm` *(fallback `supersede`)* |
| **Query Planner** | `none` | `synonyms` | `synonyms` | `llm_plan` *(or `llm_sql`)* |
| **Seeds** | `bm25` | `synonyms` | `embeddings` *(fallback `synonyms`)* | `embeddings` *(fallback `synonyms`)* |
| **Traversal** | `bfs` | `bfs` | `ppr` | `ppr` |
| **Reranker** | `lexical` | `lexical` | `embedding` *(fallback `lexical`)* | `llm` *(fallback `embedding`)* |
| **Answerability** | `lexical` | `lexical` | `lexical` | `llm` *(gray-zone only)* |

---

## Ceilings & Per-Call Overrides

Control cost and determinism globally with `max_tier` and `cap_policy`:

```python
# Hard guarantee: raise ValidationError(code="tier_capped") if any call requests > balanced
kb = ontolite.open("ledger.db", level="balanced", max_tier="balanced", cap_policy="raise")

# Or silently cap to the highest allowed tier
kb = ontolite.open("ledger.db", llm=my_llm, level="max", max_tier="semantic", cap_policy="downgrade")

# Override a single stage for one call only
res = kb.retrieve("who owns MFA?", traversal="ppr", ontology_grounding=True)
```

---

## Two-Phase Prepare → Commit Safety

SQLite allows one active writer per file at a time. OntoLite **never holds SQLite's `BEGIN IMMEDIATE` write lock across an LLM or embedding network call**:

1. **Prepare (outside write lock):** Run extraction, candidate resolution, and rival contradiction evaluation; record rival `(id, revision, certified_by)` fingerprints.
2. **Commit (inside `BEGIN IMMEDIATE`):** Re-verify rival fingerprints and optional `expected_revision` guards (raising `ConflictError` on concurrent drift), enforce `pinned_by`/`certified_by` locks, write rows atomically, and log model verdicts to `ol_audit`.

> [!NOTE]
> Every rung produces the exact same deterministic IDs and SQLite schema, so a database written at `level="max"` can be opened and queried later at `level="light"` with no model or network at all.

---

[← Resolution, Survivorship & Human Locks](resolution-and-locks.md) · [Next: Scenarios, Branching & Exports →](scenarios-and-exports.md)
