---
name: ontolite-memory
description: Use an OntoLite SQLite knowledge base via MCP as durable, bi-temporal memory for repository architecture, design decisions, user preferences, and bug root causes.
---

# OntoLite Agent Memory

Use the connected `ontolite` MCP server as durable, queryable memory across sessions.

## Session Start — Read Before Acting

1. Before architectural changes, cross-module refactors, or unfamiliar debugging, call **`brief(topic="<area>", detail="compact")`** first for a token-efficient overview (or `detail="summary"` / `detail="full"` when you need ontology grounding and review comments):
   - relevant entities & relations,
   - active user/repo **preferences**,
   - prior **decisions** and rationale,
   - open **contradictions**.
2. For targeted factual questions or historical checks ("what changed since last week?", "why was X deprecated?"), call **`recall(question=..., detail="summary", ontology_grounding=True, as_of=...)`** (use `detail="compact"` to scan cheaply or `detail="full"` to pull review comments and schema definitions) or **`diff(since=...)`**.
3. Before writing SQL, call **`schema_inspect()`** to see declared entity/relation types and typed views (`v_*`), then run read-only **`sql_query(...)`**.

## During Work — Write Durable Signal Only

Use **`remember(...)`** selectively for facts that will still matter in future sessions (avoid dumping ephemeral scratchpad noise):

- **User or repo convention learned** → `remember(kind="preference", subject="user:default", key="test_runner", value="use pytest -q", stance="preference")`
- **Architecture or trade-off decided** → `remember(kind="decision", title="Keep SQLite JSON TEXT", rationale="Preserves SQLite 3.38+ compatibility", status="accepted")`
- **Durable system fact or bug root cause** → `remember(kind="fact", entity_type="Issue", entity_name="ISSUE-42", props={"key": "ISSUE-42", "status": "resolved", "root_cause": "..."})`
- **Note attached to an existing entity** → `remember(kind="note", entity_id="module:auth", content="...")`

## Governance Rules

- Never try to override human-certified (`certified_by`) relations or pinned fields; surface conflicts to the user instead.
- Prefer non-destructive bi-temporal updates over deletions so history (`as_of` / `known_at`) stays auditable.
- Check **`contradictions_list()`** when facts disagree and report unresolved conflicts clearly.
