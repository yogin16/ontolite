[`Docs`](../README.md) / Reference / **CLI Reference**

# CLI Reference

Invoke via `ontolite ...` or `python3 -m ontolite ...`. Any database command accepts `--config <file>`, `--profile <name>`, `--level`, `--max-tier`, `--cap-policy`, and `--namespace`.

---

## Workspace Bootstrap & Local Web Console

```bash
# List bundled presets
ontolite init --list-presets

# Bootstrap DB + starter ontolite.yaml + MCP config snippet (cursor | claude | codex)
ontolite init project.db --preset coding-agent --write-config ontolite.yaml --mcp claude --actor agent:cli

# Launch zero-dependency local web console
ontolite console ledger.db --port 8765 --actor steward:ana
ontolite console ledger.db --read-only
```

---

## Ingest, CRUD & Query

```bash
# Ingest Markdown / text files into chunks, entities & relations
ontolite ledger.db ingest docs/ notes.md

# Structured JSON facts & unstructured text
ontolite ledger.db insert facts payload.json --resolver fuzzy --contradiction supersede
ontolite ledger.db insert text "Maya owns Auth Service." --source notes/1 --extraction rules

# Inspect entities, relations, preferences & decisions
ontolite ledger.db entities list --type Control --domain security
ontolite ledger.db relations list --from control:mfa --type OWNED_BY
ontolite ledger.db preferences create person:maya test_runner "pytest -q"
ontolite ledger.db decisions create "Keep SQLite JSON TEXT" --rationale "3.38+ compatibility"

# Hybrid retrieval & sandboxed read-only SQL
ontolite ledger.db retrieve "Who owns MFA?" --as-of 2026-06-01 --traversal ppr
ontolite ledger.db sql "SELECT id, name FROM v_entity"
```

---

## Staging Branches

```bash
ontolite branch create ledger.db staging.db --name agent-ingest-q3
ontolite branch list ledger.db
ontolite branch delete ledger.db agent-ingest-q3
ontolite branch diff ledger.db staging.db
ontolite branch promote ledger.db staging.db --dry-run
ontolite branch promote ledger.db staging.db --on-conflict respect_locks --by steward:ana

# Pull-request proposals (`kb.proposals`, `--by` and `--actor` are interchangeable)
ontolite pr open ledger.db agent-ingest-q3 --title "Q3 ingest" --author agent:bot
ontolite pr list ledger.db [--status open|merged|closed]
ontolite pr get ledger.db pr:1
ontolite pr diff ledger.db pr:1 [--detailed]
ontolite pr check ledger.db pr:1
ontolite pr review ledger.db pr:1 --verdict approve --by steward:ana --body "Verified"
ontolite pr merge ledger.db pr:1 --on-conflict respect_locks --by steward:ana [--require-approvals 1] [--discard-branch]
ontolite pr close ledger.db pr:1 --by steward:ana [--discard-branch]
```

`--on-conflict` accepts `raise` *(default)*, `respect_locks`, or `prefer_main`.

---

## MediaSet (`ontolite media`)

```bash
ontolite media put ledger.db doc:acme-msa --file contract.pdf --title "Acme MSA"
ontolite media put ledger.db doc:s3-archive --uri s3://bucket/contract.pdf --mime application/pdf
ontolite media get ledger.db doc:acme-msa [--as-of 2026-06-01] [--out restored.pdf]
ontolite media list ledger.db [--mime "text/*"] [--limit 50]
ontolite media search ledger.db "Liability cap" [--mime "text/*"]
ontolite media citations ledger.db doc:acme-msa
ontolite media stats ledger.db
ontolite media gc ledger.db [--include-replaced] [--apply]
```

---

## Virtual Wiki & 3-Layer Workspace Materialization

```bash
ontolite wiki index ledger.db [--format markdown|dict]
ontolite wiki ls ledger.db [prefix] [--recursive] [--as-of 2026-06-01]
ontolite wiki read ledger.db projects/japan-sprint [--as-of 2026-06-01]
ontolite wiki write ledger.db projects/japan-sprint --body "# Sprint\nLed by [[person:maya]] [cite:s-1]."
ontolite wiki grep ledger.db "Sprint" [--prefix projects] [--regex] [--include-entities] [--include-sessions]
ontolite wiki history ledger.db projects/japan-sprint
ontolite wiki backlinks ledger.db person:maya
ontolite wiki pin ledger.db projects/japan-sprint --by steward:maya
ontolite wiki unpin ledger.db projects/japan-sprint
ontolite wiki materialize ledger.db ./memory [--layout brain|flat]
```

---

## Visual Graph, Snapshot & Obsidian Wiki Exports

```bash
# Multi-format graph export (html | mermaid | dot)
ontolite export graph ledger.db graph.html --format html --depth 2 --center company:acme --title "Acme Graph"
ontolite export graph ledger.db graph.mmd  --format mermaid --depth 2
ontolite export graph ledger.db graph.dot  --format dot --depth 2

# Strictly one-way Obsidian / Markdown wiki export (`flat` or 3-layer `brain`)
ontolite export wiki ledger.db ./vault --body-prop summary --type Control --layout flat
ontolite export wiki ledger.db ./memory --layout brain
ontolite export wiki ledger.db ./vault --no-clean

# Canonical logical snapshot JSON
ontolite export snapshot ledger.db snapshot.json --include-audit
```

---

## Governance, Audit, Backup & Passive Maintenance

```bash
ontolite ledger.db schema inspect
ontolite ledger.db audit list --stage contradiction --limit 50
ontolite ledger.db readiness
ontolite ledger.db diff --since 2026-11-01 --until 2026-11-30
ontolite ledger.db review --since 2026-11-01 --propose-schema
ontolite ledger.db backup snapshot.db

# Destructive maintenance defaults to dry-run; pass --apply to commit
ontolite ledger.db maintenance decay --half-life-days 30 --apply
ontolite ledger.db maintenance prune --min-relevance 0.15 --apply
```

---

[← Python SDK Reference](python-sdk.md) · [Next: MCP Server & Agent Tools →](mcp.md)
