"""Tests for transactional lifecycle events/hooks, `ontolite.ops`, `ontolite.maintenance`, and `ontolite.Service`."""

from __future__ import annotations

import threading
import unittest
from typing import Any

import ontolite
from ontolite import (
    Event,
    Maintenance,
    Ops,
    Schema,
    Service,
    ValidationError,
    entity,
    prop,
    relation,
    source_priority,
)
from ontolite.maintenance import cron_due, parse_cron, parse_interval
from ontolite.models import plain
from ontolite.tools import default_registry
from tests._helpers import Clock


class _FakePydanticInput:
    """Pydantic-v2-shaped input model (zero third-party import)."""

    def __init__(self, control_id: str, reason: str = ""):
        self.control_id = control_id
        self.reason = reason

    @classmethod
    def model_validate(cls, data: dict[str, Any]) -> _FakePydanticInput:
        if "control_id" not in data or not str(data["control_id"]).strip():
            raise ValueError("control_id is required")
        return cls(control_id=str(data["control_id"]), reason=str(data.get("reason", "")))

    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "control_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["control_id"],
        }

    def model_dump(self, *, mode: str = "python") -> dict[str, Any]:
        return {"control_id": self.control_id, "reason": self.reason, "mode": mode}


class EventsAndHooksTest(unittest.TestCase):
    def test_transactional_events_commit_rollback_wildcards_and_error_policies(self) -> None:
        clock = Clock("2026-03-01T00:00:00Z")
        ladder = source_priority("cco", "scanner")

        @entity()
        class Control:
            key: str = prop(index=True)
            status: str = prop(index=True, survivorship=ladder)

        @entity()
        class Owner:
            key: str = prop(index=True)

        @relation(from_types=["Owner"], to_types=["Control"], to_max=1)
        class OWNS:
            pass

        schema = Schema.from_models([Control, Owner, OWNS])
        seen: list[tuple[str, str | None]] = []
        conflicts: list[Event] = []

        with ontolite.open(":memory:", schema=schema, schema_mode="strict", contradiction="supersede", clock=clock) as kb:
            @kb.on("entity.*")
            def on_entity(event: Event) -> None:
                seen.append((event.name, event.target_id))

            @kb.on("conflict.*")
            def on_conflict(_kb, event: Event) -> None:
                conflicts.append(event)

            # 1) Atomic batch commit dispatches buffered events in FIFO order AFTER commit.
            with kb.batch():
                kb.entities.create("MFA", "Control", id="control:mfa", props={"key": "C-1", "status": "passing"}, source="cco")
                kb.entities.create("Alice", "Owner", id="owner:alice", props={"key": "O-1"}, source="cco")
                kb.entities.create("Bob", "Owner", id="owner:bob", props={"key": "O-2"}, source="cco")
                # Nothing fired yet while inside transaction!
                self.assertEqual(seen, [])
            self.assertEqual(
                seen,
                [
                    ("entity.created", "control:mfa"),
                    ("entity.created", "owner:alice"),
                    ("entity.created", "owner:bob"),
                ],
            )

            # 2) Rolled-back batch drops all buffered events cleanly.
            seen.clear()
            with self.assertRaises(RuntimeError):
                with kb.batch():
                    kb.entities.create("Ghost", "Control", id="control:ghost", props={"key": "C-2", "status": "passing"}, source="cco")
                    raise RuntimeError("abort batch")
            self.assertEqual(seen, [])
            self.assertIsNone(kb.entities.get("control:ghost"))

            # 3) Pin + survivorship + certified lock conflicts fire `conflict.*` events.
            kb.entities.pin("control:mfa", "status", by="cco:priya")
            kb.entities.update("control:mfa", props={"status": "failing"}, source="scanner")
            kb.entities.unpin("control:mfa", "status")
            kb.entities.update("control:mfa", props={"status": "failing"}, source="scanner")

            rel = kb.relations.create("owner:alice", "OWNS", "control:mfa")
            kb.relations.certify(rel.id, by="cco:priya")
            kb.relations.create("owner:bob", "OWNS", "control:mfa")

            conflict_names = [ev.name for ev in conflicts]
            self.assertIn("conflict.pin_blocked", conflict_names)
            self.assertIn("conflict.survivorship_kept", conflict_names)
            self.assertIn("conflict.certified_lock", conflict_names)

            # 4) Merge / unmerge / reject_duplicate / checkpoint events + audit error policy.
            @kb.on("checkpoint.*", on_error="audit")
            def broken_hook(_event: Event) -> None:
                raise RuntimeError("downstream webhook offline")

            cp = kb.checkpoint("q1")
            self.assertEqual(cp.name, "q1")
            hook_audits = kb.audit.list(stage="event_hook").items
            self.assertEqual(len(hook_audits), 1)
            self.assertEqual(hook_audits[0].verdict, "hook_error")

            # Unsubscribe works cleanly.
            dups_seen: list[str] = []
            unsub = kb.on("entity.duplicate_rejected", lambda ev: dups_seen.append(ev.target_id or ""))
            kb.entities.reject_duplicate("owner:alice", "owner:bob", reason="distinct")
            self.assertEqual(dups_seen, ["owner:alice|owner:bob"])
            dups_seen.clear()
            unsub()
            kb.entities.reject_duplicate("owner:alice", "owner:bob", reason="still distinct")
            self.assertEqual(dups_seen, [])


class OpsContractTest(unittest.TestCase):
    def test_ops_atomic_hooks_idempotency_pydantic_and_mcp_registration(self) -> None:
        clock = Clock("2026-04-01T00:00:00Z")
        ops = Ops()
        trace: list[str] = []

        @ops.before("create_*")
        def guard(ctx, kwargs):
            trace.append(f"before:{ctx.name}:{ctx.actor}")
            if kwargs.get("payload") and getattr(kwargs["payload"], "reason", "") == "forbidden":
                raise ValidationError("blocked by policy guard", code="policy_blocked")

        @ops.after("*")
        def after_hook(ctx, _result):
            trace.append(f"after:{ctx.name}:replayed={ctx.replayed}")

        @ops.on_error("*")
        def err_hook(ctx, exc):
            trace.append(f"error:{ctx.name}:{type(exc).__name__}")

        @ops.write(source="cco_review", atomic=True, audit=True, idempotent=True, require_actor=True)
        def create_control(kb, *, payload: _FakePydanticInput, fail_after_write: bool = False):
            """Create a governed control from a validated payload."""
            ent = kb.entities.create(
                payload.control_id,
                "Control",
                id=f"control:{payload.control_id.lower()}",
                props={"reason": payload.reason},
                source="cco_review",
            )
            if fail_after_write:
                raise RuntimeError("boom after write")
            return {"id": ent.id, "payload": payload}

        @ops.read(expose_mcp=True)
        def control_brief(kb, payload: _FakePydanticInput):
            """Return a read-only brief for a control."""
            ent = kb.entities.get(f"control:{payload.control_id.lower()}")
            return {"found": ent is not None, "input": payload}

        with ontolite.open(":memory:", clock=clock) as kb:
            # 1) require_actor enforced before entering transaction.
            with self.assertRaises(ValidationError):
                create_control(kb, payload={"control_id": "C-1", "reason": "ok"})

            # 2) @ops.before guard blocks execution cleanly.
            with self.assertRaises(ValidationError):
                create_control(kb, payload={"control_id": "C-1", "reason": "forbidden"}, actor="cco:ana")
            self.assertIsNone(kb.entities.get("control:c-1"))

            # 3) Atomic rollback on exception leaves zero partial writes & fires on_error hook.
            with self.assertRaises(RuntimeError):
                create_control(
                    kb,
                    payload={"control_id": "C-ROLLBACK", "reason": "test"},
                    fail_after_write=True,
                    actor="cco:ana",
                    idempotency_key="req-rollback",
                )
            self.assertIsNone(kb.entities.get("control:c-rollback"))
            self.assertIn("error:create_control:RuntimeError", trace)

            # 4) Successful write with Pydantic-shaped dict validation + idempotency replay.
            bound = ops.bind(kb)
            first = bound.create_control(
                payload={"control_id": "C-1", "reason": "initial"},
                actor="cco:ana",
                idempotency_key="req-1",
            )
            self.assertEqual(first["id"], "control:c-1")
            self.assertIsInstance(first["payload"], _FakePydanticInput)
            self.assertEqual(plain(first)["payload"]["mode"], "json")

            # Replaying with same idempotency_key returns cached plain result without raising ConflictError!
            replayed = bound.create_control(
                payload={"control_id": "C-1", "reason": "duplicate retry"},
                actor="cco:ana",
                idempotency_key="req-1",
            )
            self.assertEqual(replayed["id"], "control:c-1")
            self.assertIn("after:create_control:replayed=True", trace)

            # Audit trail recorded the operation.
            op_audits = kb.audit.list(stage="operation").items
            self.assertTrue(any(entry.target_id == "create_control" and entry.verdict == "ok" for entry in op_audits))

            # 5) Auto-register onto MCP ToolRegistry with read_only=True safety + Pydantic model_json_schema.
            reg = ops.register_tools(default_registry.copy(), read_only=True)
            spec_map = {s["name"]: s for s in reg.specs(read_only=True)}
            self.assertIn("control_brief", spec_map)
            self.assertNotIn("create_control", spec_map)
            self.assertEqual(
                spec_map["control_brief"]["inputSchema"]["properties"]["payload"]["required"],
                ["control_id"],
            )
            brief = reg.call(kb, "control_brief", {"payload": {"control_id": "C-1"}}, read_only=True)
            self.assertTrue(brief["found"])
            self.assertIsInstance(brief["input"], _FakePydanticInput)

            # Catalog lists both operations cleanly.
            self.assertEqual({s.name for s in ops.catalog()}, {"create_control", "control_brief"})
            self.assertEqual([s.name for s in ops.catalog(mode="read")], ["control_brief"])


class MaintenanceContractTest(unittest.TestCase):
    def test_cron_and_interval_parsers(self) -> None:
        self.assertEqual(parse_interval("30m"), 1800.0)
        self.assertEqual(parse_interval("6h"), 21600.0)
        self.assertEqual(parse_interval("7d"), 604800.0)
        with self.assertRaises(ValidationError):
            parse_interval("0d")
        with self.assertRaises(ValidationError):
            parse_interval("every day")
        with self.assertRaises(ValidationError):
            parse_cron("invalid")

        # Daily at 02:00 UTC:
        self.assertTrue(cron_due("0 2 * * *", last_run=None, now="2026-04-01T01:00:00Z"))
        self.assertFalse(cron_due("0 2 * * *", last_run="2026-04-01T02:00:00Z", now="2026-04-01T23:59:00Z"))
        self.assertTrue(cron_due("0 2 * * *", last_run="2026-04-01T02:00:00Z", now="2026-04-02T02:00:00Z"))
        # Every 15 minutes:
        self.assertFalse(cron_due("*/15 * * * *", last_run="2026-04-01T02:00:00Z", now="2026-04-01T02:14:00Z"))
        self.assertTrue(cron_due("*/15 * * * *", last_run="2026-04-01T02:00:00Z", now="2026-04-01T02:15:00Z"))

    def test_passive_maintenance_watermarks_hooks_events_and_zero_threads(self) -> None:
        clock = Clock("2026-05-01T01:00:00Z")
        maint = Maintenance(defaults=True)
        hook_log: list[str] = []
        since_seen: list[str | None] = []

        @maint.every("6h")
        def check_overdue(kb):
            return kb.maintenance.overdue("Finding", due_field="due_date", severity_field="severity")

        @maint.cron("0 2 * * *")
        def nightly_digest(kb, *, dry_run: bool = True, since: str | None = None):
            since_seen.append(since)
            return {"dry_run": dry_run, "since": since}

        @maint.on("conflict.pin_blocked")
        def on_pin_conflict(kb, event: Event) -> None:
            hook_log.append(f"reactive:{event.target_id}:{event.data['field']}")

        @maint.before_run
        def before_run(_kb, dry_run: bool) -> None:
            hook_log.append(f"before_run:{dry_run}")

        @maint.after_run
        def after_run(_kb, report) -> None:
            hook_log.append(f"after_run:{len(report.ran)}")

        threads_before = threading.active_count()
        with ontolite.open(":memory:", clock=clock) as kb:
            kb.schema.define("Finding", props={"due_date": "string", "status": "string", "severity": "string"})
            detach = maint.attach(kb)
            kb.entities.create("F-1", "Finding", id="finding:f1", props={"due_date": "2026-04-01", "status": "open", "severity": "p0"})
            kb.entities.pin("finding:f1", "status", by="cco:ana")
            kb.entities.update("finding:f1", props={"status": "closed"}, source="scanner")
            self.assertEqual(hook_log, ["reactive:finding:f1:status"])
            detach()

            # Dry-run executes due tasks WITHOUT stamping watermarks.
            due_initial = maint.due(kb)
            self.assertIn("check_overdue", due_initial)
            self.assertIn("nightly_digest", due_initial)
            self.assertIn("schema_lint", due_initial)

            preview = maint.run(kb, only_due=True, dry_run=True)
            self.assertTrue(preview.ok)
            self.assertEqual(len(preview.results["check_overdue"]), 1)
            self.assertEqual(maint.due(kb), due_initial)

            # Live run stamps watermarks -> immediately re-running with only_due=True skips all tasks.
            applied = maint.run(kb, only_due=True, dry_run=False)
            self.assertTrue(applied.ok)
            self.assertEqual(maint.due(kb), [])
            skipped_run = maint.run(kb, only_due=True, dry_run=False)
            self.assertEqual(skipped_run.ran, [])
            self.assertEqual(len(skipped_run.skipped), len(maint.tasks()))

            # Advance clock 2 hours to 03:00 -> nightly_digest (02:00 UTC) becomes due, 6h task does NOT.
            clock.value = "2026-05-01T03:00:00Z"
            self.assertEqual(maint.due(kb), ["nightly_digest"])
            tick2 = maint.run(kb, only_due=True, dry_run=False)
            self.assertEqual(tick2.ran, ["nightly_digest"])
            self.assertEqual(since_seen[-1], "2026-05-01T01:00:00Z")

            # Advance clock to 07:30 -> 6h task (`check_overdue`) becomes due!
            clock.value = "2026-05-01T07:30:00Z"
            self.assertEqual(maint.due(kb), ["check_overdue"])

            # Error isolation when stop_on_error=False.
            @maint.task(name="flaky_check")
            def flaky(_kb):
                raise ValueError("transient failure")

            err_report = maint.run(kb, tasks=["flaky_check", "check_overdue"], dry_run=False, stop_on_error=False)
            self.assertFalse(err_report.ok)
            self.assertIn("flaky_check", err_report.errors)
            self.assertIn("check_overdue", err_report.ran)

        self.assertEqual(threading.active_count(), threads_before)


class ServiceBlueprintTest(unittest.TestCase):
    def test_unified_service_composes_schema_views_events_ops_maintenance_and_mcp(self) -> None:
        clock = Clock("2026-06-01T00:00:00Z")
        ladder = source_priority("sla_policy", "cco", "scanner")

        @entity()
        class Waiver:
            key: str = prop(index=True)
            status: str = prop(index=True, survivorship=ladder)
            expires_at: str = prop(index=True)

        svc = Service(
            "compliance_demo",
            schema=Schema.from_models([Waiver]),
            views=["Waiver"],
            maintenance_defaults=True,
        )
        alerts: list[str] = []

        @svc.on_open
        def mark_boot(kb) -> None:
            kb.meta.set("service_name", svc.name)

        @svc.on("conflict.pin_blocked")
        def track_collision(_kb, event: Event) -> None:
            alerts.append(f"{event.target_id}:{event.data['field']}")

        @svc.write(source="cco", atomic=True, audit=True, idempotent=True, require_actor=True)
        def grant_waiver(kb, *, key: str, expires_at: str, actor: str):
            w = kb.entities.create(
                key,
                "Waiver",
                id=f"waiver:{key.lower()}",
                props={"key": key, "status": "active", "expires_at": expires_at},
                source="cco",
            )
            kb.entities.pin(w.id, "status", by=actor)
            return w.id

        @svc.read(expose_mcp=True)
        def active_waivers(kb):
            """List active waivers from the materialized SQL view."""
            return kb.sql("SELECT id, key, status, expires_at FROM v_waiver WHERE status = 'active'")

        @svc.every("1d")
        def expire_waivers(kb, dry_run: bool = True):
            return kb.maintenance.expire(
                "Waiver",
                date_field="expires_at",
                status_field="status",
                active_statuses=["active"],
                unpin_fields=["status"],
                dry_run=dry_run,
            )

        with svc.open(":memory:", clock=clock) as kb:
            self.assertEqual(kb.meta.get("service_name"), "compliance_demo")
            bound = svc.bind(kb)
            wid = bound.grant_waiver(key="WAV-1", expires_at="2026-06-15", actor="cco:priya", idempotency_key="w1")
            self.assertEqual(wid, "waiver:wav-1")

            # Scanner tries to overwrite pinned status -> service event hook fires automatically.
            kb.entities.update(wid, props={"status": "revoked"}, source="scanner")
            self.assertEqual(alerts, ["waiver:wav-1:status"])

            # Read-only MCP tool queries the auto-materialized v_waiver view!
            reg = svc.tools(read_only=True)
            rows = reg.call(kb, "active_waivers", {}, read_only=True)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["key"], "WAV-1")

            # Advance past expiry and run passive scheduled maintenance.
            clock.value = "2026-06-20T00:00:00Z"
            report = svc.run_maintenance(kb, only_due=True, dry_run=False)
            self.assertTrue(report.ok)
            self.assertEqual(len(report.results["expire_waivers"].items), 1)
            self.assertEqual(kb.entities.get(wid).props["status"], "expired")


if __name__ == "__main__":
    unittest.main()
