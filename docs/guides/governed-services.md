[`Docs`](../README.md) / Guides / **Building a Governed Service**

# Building a Governed Service

Instead of repeating `with kb.batch():`, audit logging, authorization checks, idempotency guards, and MCP registration across every endpoint, compose your domain into a single **`Service`** blueprint.

---

## 1. Defining a `Service` (`Schema`, `Events`, `Actions`, `AccessPolicy`)

```python
from ontolite import SecurityContext, Service

class ScopePolicy:
    def authorize(self, *, action: str, context: SecurityContext, resource=None) -> bool:
        if getattr(resource, "mode", None) == "read":
            return True
        return "ledger:write" in context.scopes

svc = Service(
    "compliance",
    schema=SCHEMA,
    schema_mode="strict",
    views=["Control", "Contract", "Owner"],
    policy=ScopePolicy(),
)

# Transaction-aware event listener (buffers during kb.batch(), drops on rollback)
@svc.on("conflict.pin_blocked")
def on_pin_blocked(event):
    print("Blocked overwrite of pinned field:", event.target_id, event.data)

@svc.write(
    source="manual",
    idempotent=True,
    require_actor=True,
    reads=["Control"],
    writes=["Control"],
)
def update_control_status(
    kb,
    control_id: str,
    status: str,
    *,
    actor: str,
    expected_revision: int | None = None,
) -> dict:
    updated = kb.entities.update(
        control_id,
        props={"status": status},
        source="manual",
        expected_revision=expected_revision,  # Optimistic concurrency control
    )
    return {"id": updated.id, "revision": updated.revision, "status": updated.props["status"]}

@svc.read(reads=["Control"])
def active_controls(kb) -> list[dict]:
    return [
        {"id": e.id, "name": e.name, "status": e.props.get("status")}
        for e in kb.entities.of("Control").where(status="active").all()
    ]
```

---

## 2. Dry-Run Previews & Idempotent Commits (`actions.preview()`)

UI forms and AI agents can validate authorization, constraints, and side effects inside a rolled-back transaction before committing:

```python
with svc.open("compliance.db") as kb:
    actions = svc.bind(kb)
    sec = SecurityContext(principal="ana", scopes=("ledger:write",))

    # Simulates the write inside a rolled-back transaction (0 committed writes, 0 live events)
    preview = actions.preview(
        "update_control_status",
        "control:mfa-everywhere",
        "retired",
        actor="ana",
        security=sec,
    )
    if preview.ok:
        print("Would emit events:", [e.name for e in preview.events])
        actions.update_control_status(
            "control:mfa-everywhere",
            "retired",
            actor="ana",
            security=sec,
            idempotency_key="req-42",
        )
```

---

## 3. Plain Python `def` Actions, `@action`, `@trigger` & Passive Durable Outbox

Just like `@entity` and `@relation` work on plain Python classes, actions can be written as **standalone plain Python `def` functions** — completely undecorated OR decorated with stackable `@action` and `@trigger` decorators — and passed directly into `ontolite.open(..., actions=[...])`, `Actions.from_functions([...])`, `Service(..., actions=[...])`, or `kb.actions.register(fn)`.

You can wire any OntoLite lifecycle event (`entity.created`, `media.stored`, `conflict.pin_blocked`, `relation.superseded`, `*`, etc.) in one of two zero-background-thread modes:

- **`mode="inline"`** — runs synchronously immediately after the triggering transaction commits (rolled-back batches and `actions.preview()` never fire triggers).
- **`mode="deferred"`** — durably enqueues an `ActionJob` into SQLite (`ol_meta`) so your own external worker, cron job, FastAPI task, or CLI calls `kb.actions.drain(...)` / `svc.drain(kb)` when ready.

```python
from ontolite import action, entity, trigger, Schema
import ontolite

@entity()
class Contract:
    name: str
    status: str = "draft"

# 1. Completely plain Python `def` (zero decorators — still gets atomic batch, preview & audit!)
def approve_contract(kb, contract_id: str, *, actor: str = "steward") -> dict:
    """Approve a contract."""
    updated = kb.entities.update(contract_id, props={"status": "approved"}, source="manual")
    return {"id": updated.id, "status": updated.props["status"]}

# 2. Stackable `@trigger` + `@action` (preserves original function; order of decorators doesn't matter!)
@trigger("media.stored", mode="deferred", map_args=lambda ev: {"source_id": ev.target_id}, max_retries=3)
@action(source="automation", idempotent=True, reads=[Contract], writes=[Contract])
def auto_extract(kb, source_id: str) -> dict:
    return {"entities": len(kb.media.extract(source_id, extraction="rules").entities)}

# 3. Pass plain functions directly into open() — or register programmatically via kb.actions.register()
with ontolite.open("ledger.db", schema=Schema.from_models([Contract]), actions=[approve_contract, auto_extract]) as kb:
    kb.actions.approve_contract("contract:acme", actor="steward:ana")
    kb.media.put("doc:acme-msa", text="Alice works at Acme Corp.", mime_type="text/plain")

    # Later, in your worker / cron / scheduler loop (zero background threads!):
    pending = kb.actions.pending()
    report = kb.actions.drain(limit=50, dry_run=False, actor="worker:1")
    # Failed jobs move to status="dead_letter" after max_retries; replay with kb.actions.retry(job_id)
```

---

## 4. Passive Maintenance & External Scheduling

`ontolite.open()` never spawns background threads or daemons. Register recurring jobs directly on your `Service` (or standalone `Maintenance`) and invoke `run_maintenance()` from cron, Kubernetes CronJobs, Temporal, or GitHub Actions:

```python
@svc.every("6h", name="conflict_digest", mutate=False)
def digest(kb, dry_run: bool):
    return kb.maintenance.conflict_digest(limit=20)

@svc.cron("0 2 * * *", name="expire_controls")
def expire(kb, dry_run: bool):
    return kb.maintenance.expire(
        type="Control",
        date_field="expires_at",
        unpin_fields=["status"],
        dry_run=dry_run,
    )

# Invoked by your external scheduler (optionally draining deferred action jobs in the same tick):
with svc.open("compliance.db") as kb:
    report = svc.run_maintenance(kb, only_due=True, dry_run=False, drain_actions=True)
```

> [!NOTE]
> Watermarks (`maintenance:last_run:<task>`) live in `kb.meta` and advance **only on live runs** (`dry_run=False`). `kb.readiness()` also reports `counts["pending_actions"]`, `counts["dead_letter_actions"]`, and `dead_letter_action` lints so health checks immediately spot any un-drained outbox backlog.

### Built-In Maintenance Primitives

| Primitive | What It Does |
|---|---|
| `kb.maintenance.expire(...)` | Finds entities past `date_field`, transitions status under authority (e.g. `sla_policy`), optionally unpins operational fields (`unpin_fields`) while preserving immutable pins (`sha256`), retires expired links, and unpins related targets |
| `kb.maintenance.overdue(...)` | Returns active entities past `due_field`, sorted by severity/urgency then due date |
| `kb.maintenance.orphans(...)` | Detects entities missing an active `relation_type` OR linked solely to inactive actors (`actor_active_field`) |
| `kb.maintenance.conflict_digest(...)` | Surfaces recent `pinned_kept`, `survivorship_kept`, and `reject_new` events from `ol_audit` |
| `kb.maintenance.duplicates()` / `dedupe_relations()` / `decay()` / `prune()` | Core graph hygiene respecting `reject_duplicate` and `certified_by` locks |

---

[← Console, Graph Exports & Obsidian Wiki](console-and-exports.md) · [Next: AI Agents & MCP Server →](agents-and-mcp.md)
