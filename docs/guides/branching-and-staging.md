[`Docs`](../README.md) / Guides / **Scenarios & Staging Branches**

# Scenarios & Staging Branches

Test counterfactuals, run untrusted AI agent batches, or stage bulk ETL imports in isolated SQLite clones — then inspect semantic diffs and promote cleanly back to main without ever breaking `pinned_by` or `certified_by` locks.

---

## 1. Ephemeral What-If Scenarios (`kb.scenario()`)

Use `with kb.scenario(name) as sim:` when you want to simulate changes and discard everything automatically on exit:

```python
with kb.scenario("q3-reorg") as sim:
    sim.entities.update("control:mfa-everywhere", props={"status": "waived"})
    active = sim.entities.of("Control").where(status="active").count()
    print("Simulated active controls:", active)

# Main KB is completely untouched; temporary SQLite clone is deleted automatically.
```

> [!NOTE]
> `kb.scenario()` works for both file-backed and `:memory:` KBs via SQLite's consistent `backup()` API.

---

## 2. Fluent Staging Branches (`kb.branches.create(...)`)

Use `kb.branches.create(...)` to get a fluent `Branch` handle with `.diff()`, `.promote()`, and `.discard()` — no passing staging file paths back and forth:

```python
with kb.branches.create("agent-ingest-q3", path="staging-q3.db") as br:
    br.entities.create(Control(name="SSO Enforcement", key="AC-002", expires_at="2027-06-01"))
    br.entities.update("control:mfa-everywhere", props={"risk_score": 5})
    br.relations.create("control:sso-enforcement", "OWNED_BY", "owner:security-team")

    # 1. Exact semantic diff & conflict report against main
    diff = br.diff()
    print("Created:", diff.entities_created, "Revised:", diff.entities_revised, "Conflicts:", diff.conflicts)

    # 2. Dry-run preview first
    preview = br.promote(dry_run=True, actor="steward:ana")

    # 3. Promote atomically while respecting human pins & certifications
    result = br.promote(on_conflict="respect_locks", actor="steward:ana")
    print("Applied:", result.applied, "Checkpoint:", result.checkpoint)  # "promoted:agent-ingest-q3"

    # 4. Optional cleanup of the staging SQLite file
    br.discard()
```

Re-open a persisted branch later with `with kb.branches.open("staging-q3.db") as br:` — or pass a path directly to `kb.branches.diff("staging-q3.db")` / `kb.branches.promote("staging-q3.db", ...)`.

---

## 3. Conflict Detection & Resolution Policies

Because fork time records exact entity/relation revision manifests in `ol_meta`, `br.diff()` and `br.promote()` detect three conflict kinds deterministically:

| Conflict Kind | Trigger |
|---|---|
| `pinned_field` | Branch modified a field that is pinned (`pinned_by`) on main |
| `certified_relation` | Branch retired a relation that is certified (`certified_by`) on main |
| `concurrent_entity_edit` | Main and branch both changed the same field independently since fork |

### Choosing `on_conflict`

| Policy | Behavior | Recommended For |
|---|---|---|
| `"raise"` *(default)* | Raises `ConflictError` before writing anything if *any* conflict exists | Strict CI pipelines & high-assurance reviews |
| `"respect_locks"` | Preserves pinned fields & certified relations on main; promotes unlocked changes (raises on unlocked `concurrent_entity_edit`) | Automated enrichment & AI agent staging runs |
| `"prefer_main"` | Preserves all locks **and** concurrent edits on main; promotes all non-conflicting additions/updates | Periodic background syncs where main always wins ties |

Every successful promotion runs inside a single `kb.batch()` transaction, writes a `stage="promote"` entry to `ol_audit`, and creates a `promoted:<name>` checkpoint.

---

## 4. Pull-Request Proposals (`kb.proposals`) & GitHub-Like Review

Layer full PR-style review, passive CI checks, and lock-safe merges directly on top of staging branches (stored in `ol_meta`, zero DDL, zero threads):

```python
with kb.branches.create("agent/addendum-q2", created_by="agent:bot") as br:
    doc = br.media.put("doc:addendum-q2", text="Renewal extended to 2027-06-30.", mime_type="text/plain")
    br.entities.update("contract:msa-1", props={"renewal_date": "2027-06-30"}, source="agent:bot")
    br.media.attach("contract:msa-1", doc.source_id, quote="Renewal extended to 2027-06-30")
    pr = br.propose(
        title="Extract Q2 Addendum updates",
        author="agent:bot",
        reviewers=["counsel:elena", "cfo:maya"],
        labels=["ai-extraction"],
    )

# Inspect rich before/after field diff, lock warnings & citations
dd = kb.proposals.diff(pr.id, detailed=True)

# Run passive CI checks (schema_lint, readiness, lock_conflicts, concurrent_edits)
report = kb.proposals.check(pr.id)

# Human review (`approve`, `request_changes`, `comment`, or `review(verdict=...)`)
kb.proposals.approve(pr.id, body="Verified against executed PDF.", by="cfo:maya")

# Atomic merge honoring pins/certifications + carrying over MediaSet docs & citations
merged = kb.proposals.merge(
    pr.id,
    on_conflict="respect_locks",
    by="counsel:elena",
    require_approvals=1,
    discard_branch=True,
)
```

Try the interactive GitHub-like multi-repo demo (`examples/ledger_hub/`):

```bash
PYTHONPATH=src python3 examples/ledger_hub/server.py --port 8787
```

---

## 5. CLI Workflow

```bash
ontolite branch create ledger.db staging-q3.db --name agent-ingest-q3
ontolite branch list ledger.db
# ... run ingestion or agent writes against staging-q3.db ...
ontolite branch diff ledger.db staging-q3.db
ontolite branch promote ledger.db staging-q3.db --dry-run
ontolite branch promote ledger.db staging-q3.db --on-conflict respect_locks --by steward:ana

# Pull-request proposal workflow (`--by` and `--actor` are interchangeable)
ontolite pr open ledger.db agent-ingest-q3 --title "Q3 agent ingest" --author agent:bot
ontolite pr list ledger.db --status open
ontolite pr diff ledger.db pr:1 --detailed
ontolite pr check ledger.db pr:1
ontolite pr review ledger.db pr:1 --verdict approve --by steward:ana --body "LGTM"
ontolite pr merge ledger.db pr:1 --on-conflict respect_locks --by steward:ana --discard-branch
```

---

[← Querying, GraphViews & Retrieval](querying-and-retrieval.md) · [Next: Console, Graph Exports & Obsidian Wiki →](console-and-exports.md)
