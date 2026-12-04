# LedgerHub — GitHub-Like Multi-Repo `LedgerService` Demo

A zero-dependency, pure-stdlib reference demo showing how to build a **GitHub-like UI & Pull-Request workflow for ontology ledgers** on top of `ontolite` core (`kb.branches`, `kb.proposals`, `kb.wiki`, `kb.media`, `kb.actions`, and `ConsoleApp`).

## Run Locally (Zero Dependencies)

```bash
PYTHONPATH=src python3 examples/ledger_hub/server.py --port 8787
```

Then open **http://127.0.0.1:8787/** in your browser.

Flags:
- `--dir <path>` — workspace directory for the `.db` repos (default: `examples/ledger_hub/.demo_workspace`)
- `--actor <id>` — reviewer/maintainer identity used for approvals and merges (default: `steward:maya`)
- `--reseed` — reset all 3 demo repos to their fresh initial state
- `--read-only` — disable approvals, merges, outbox draining, and agent PR simulation
- `--check` — seed and verify the HTTP router non-interactively (used in CI/smoke tests)

## UI

**Repo directory** — three seeded ledgers, open pull requests, and human locks:

![LedgerHub repo directory](assets/home.png)

**Pull request** — structured diff, MediaSet citations, and a CFO-pinned `value_cents` that merge keeps:

![LedgerHub pull request diff with a pinned field](assets/pull-request.png)

**Records and wiki** — live entities, the pinned contract value, schema mix, and the repo `README` page:

![LedgerHub records table and virtual wiki](assets/records-wiki.png)

## What It Demonstrates

1. **Ontology-as-Repo Directory (`acme/legal-contracts`, `acme/compliance-controls`, `acme/customer-voice`):**
   Each ledger is a standalone SQLite file with typed `@entity`/`@relation` schemas, materialized SQL views, virtual wiki (`README.md`), and `MediaSet` documents.
2. **Pull Request Workflow (`kb.proposals`):**
   - `acme/legal-contracts` includes **PR #1 (Merged)** and **PR #2 (Open)** opened by `agent:contract-bot`.
   - PR #2 attaches a new MediaSet document (`doc:acme-addendum-2026`), proposes a new `Clause` + relation with citations, extends `renewal_date`, **and attempts to overwrite `value_cents` (which is pinned by `cfo:maya`)**.
   - Merging PR #2 with `respect_locks` atomically applies the new document, citations, clause, relation, and unlocked `renewal_date` — while **preserving the CFO's pinned value**, stamping a `promoted:...` checkpoint, and triggering a deferred `@action` job (`notify_downstream_on_merge`) in the **Actions** tab.
3. **Live Agent Simulation:**
   Click **+ Simulate AI Agent PR** in any repo to watch an automated agent fork a branch, upload a MediaSet memo, stage a cited entity, run passive CI checks (`schema_lint`, `readiness`, `lock_conflicts`, `concurrent_edits`), and open a live PR.
