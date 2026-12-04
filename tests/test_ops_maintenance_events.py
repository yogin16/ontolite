"""Tests for transactional lifecycle events/hooks, `ontolite.actions`, `ontolite.maintenance`, and `ontolite.Service`."""

from __future__ import annotations

import threading
import unittest
from typing import Any

import ontolite
from ontolite import (
    Actions,
    Event,
    Maintenance,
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


class ActionsContractTest(unittest.TestCase):
    def test_actions_atomic_hooks_idempotency_pydantic_and_mcp_registration(self) -> None:
        clock = Clock("2026-04-01T00:00:00Z")
        actions = Actions()
        trace: list[str] = []

        @actions.before("create_*")
        def guard(ctx, kwargs):
            trace.append(f"before:{ctx.name}:{ctx.actor}")
            if kwargs.get("payload") and getattr(kwargs["payload"], "reason", "") == "forbidden":
                raise ValidationError("blocked by policy guard", code="policy_blocked")

        @actions.after("*")
        def after_hook(ctx, _result):
            trace.append(f"after:{ctx.name}:replayed={ctx.replayed}")

        @actions.on_error("*")
        def err_hook(ctx, exc):
            trace.append(f"error:{ctx.name}:{type(exc).__name__}")

        @actions.write(source="cco_review", atomic=True, audit=True, idempotent=True, require_actor=True)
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

        @actions.read(expose_mcp=True)
        def control_brief(kb, payload: _FakePydanticInput):
            """Return a read-only brief for a control."""
            ent = kb.entities.get(f"control:{payload.control_id.lower()}")
            return {"found": ent is not None, "input": payload}

        with ontolite.open(":memory:", clock=clock) as kb:
            # 1) require_actor enforced before entering transaction.
            with self.assertRaises(ValidationError):
                create_control(kb, payload={"control_id": "C-1", "reason": "ok"})

            # 2) @actions.before guard blocks execution cleanly.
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
            bound = actions.bind(kb)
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

            # Audit trail recorded the action.
            action_audits = kb.audit.list(stage="action").items
            self.assertTrue(any(entry.target_id == "create_control" and entry.verdict == "ok" for entry in action_audits))

            # 5) Auto-register onto MCP ToolRegistry with read_only=True safety + Pydantic model_json_schema.
            reg = actions.register_tools(default_registry.copy(), read_only=True)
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

            # Catalog lists both actions cleanly.
            self.assertEqual({s.name for s in actions.catalog()}, {"create_control", "control_brief"})
            self.assertEqual([s.name for s in actions.catalog(mode="read")], ["control_brief"])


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


class ProgrammaticActionsAndTriggersTest(unittest.TestCase):
    def test_programmatic_register_inline_triggers_rollback_safety_and_loop_guard(self) -> None:
        clock = Clock()
        with ontolite.open(":memory:", clock=clock) as kb:
            kb.schema.define("Contract", props={"status": "string", "reviewed": "boolean"})

            # 1. Programmatic (non-decorator) registration directly on kb.actions
            def mark_for_review(kb_arg, target_id: str, note: str = "auto", *, actor: str = "bot"):
                kb_arg.comments.add(target_id, f"[{actor}] {note}", by=actor)
                return {"target_id": target_id, "note": note}

            spec = kb.actions.register(
                mark_for_review,
                name="mark_for_review",
                mode="write",
                source="automation",
                writes=["Comment"],
                expose_mcp=True,
                description="Attach a review comment to a target entity.",
            )
            self.assertEqual(spec.name, "mark_for_review")
            self.assertEqual(spec.mode, "write")
            self.assertTrue(spec.expose_mcp)
            self.assertEqual([s.name for s in kb.actions.catalog()], ["mark_for_review"])

            # 2. Inline trigger on entity.created with `when` predicate + `map_args`
            trig = kb.actions.trigger(
                on="entity.created",
                action="mark_for_review",
                name="review_new_contracts",
                when=lambda ev: ev.data.get("type") == "Contract",
                map_args=lambda ev: {"target_id": ev.target_id, "note": f"new:{ev.data.get('name')}"},
                mode="inline",
                actor="auto:triage",
            )
            self.assertEqual(trig.name, "review_new_contracts")
            self.assertEqual(len(kb.actions.triggers()), 1)

            # Non-matching entity type does NOT trigger
            kb.entities.create("Alice", "Person")
            self.assertEqual(kb.comments.list("person:alice").items, [])

            # Rolled-back batch NEVER fires trigger
            try:
                with kb.batch():
                    kb.entities.create("Rollback MSA", "Contract", props={"status": "draft"})
                    raise RuntimeError("abort tx")
            except RuntimeError:
                pass
            self.assertIsNone(kb.entities.get("contract:rollback-msa"))
            self.assertEqual(kb.comments.list("contract:rollback-msa").items, [])

            # Previewing an action never fires triggers or mutates DB
            @kb.actions.write(source="manual")
            def create_contract(kb_arg, name: str):
                return kb_arg.entities.create(name, "Contract", props={"status": "draft"}).id

            prev = kb.actions.preview("create_contract", "Preview MSA")
            self.assertTrue(prev.ok)
            self.assertIsNone(kb.entities.get("contract:preview-msa"))
            self.assertEqual(kb.comments.list("contract:preview-msa").items, [])

            # Committed creation fires the inline trigger right after commit
            cid = kb.actions.create_contract("Acme MSA")
            comments = kb.comments.list(cid).items
            self.assertEqual(len(comments), 1)
            self.assertIn("[auto:triage] new:Acme MSA", comments[0].body)

            # Error policy `audit` records failure without crashing caller
            def failing_action(kb_arg, event):
                raise RuntimeError(f"boom on {event.target_id}")

            kb.actions.register(failing_action, name="failing_action", mode="write", audit=False)
            kb.actions.trigger(
                on="entity.updated",
                action="failing_action",
                name="audit_on_update",
                mode="inline",
                on_error="audit",
            )
            kb.entities.update(cid, props={"status": "signed"}, source="manual")
            trigger_audits = kb.audit.list(stage="action_trigger").items
            self.assertEqual(len(trigger_audits), 1)
            self.assertEqual(trigger_audits[0].verdict, "error")
            self.assertIn("boom on", trigger_audits[0].reason)

            # Unregistering trigger & action cleans up
            self.assertTrue(kb.actions.untrigger("audit_on_update"))
            self.assertTrue(kb.actions.unregister("failing_action"))
            self.assertIsNone(kb.actions.get("failing_action"))

    def test_deferred_durable_outbox_persists_across_reopen_retries_and_zero_threads(self) -> None:
        import os
        import tempfile

        threads_before = threading.active_count()
        clock = Clock()
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "outbox.db")
            seen_events: list[tuple[str, str | None]] = []
            flaky_state = {"calls": 0}

            svc = Service("media_auto", schema_mode="warn")

            def extract_and_log(kb_arg, source_id: str, event=None):
                res = kb_arg.media.extract(source_id, extraction="regex", schema_mode="warn")
                if event is not None:
                    seen_events.append((event.name, event.target_id))
                return {"source_id": source_id, "entities": len(res.entities)}

            def flaky_sync(kb_arg, target_id: str):
                flaky_state["calls"] += 1
                if flaky_state["calls"] <= 2:
                    raise RuntimeError("transient downstream outage")
                kb_arg.comments.add(target_id, "Synced after retry", by="worker:1")
                return {"synced": target_id}

            svc.register(extract_and_log, name="extract_and_log", mode="write", source="automation", idempotent=True)
            svc.register(flaky_sync, name="flaky_sync", mode="write", source="worker")

            # Deferred trigger on media.stored (durably queued into SQLite; zero background worker!)
            svc.trigger(
                on="media.stored",
                action="extract_and_log",
                name="queue_media_extract",
                map_args=lambda ev: {"source_id": ev.target_id, "event": ev},
                mode="deferred",
                idempotency_key=lambda ev: f"extract:{ev.target_id}",
                actor="worker:extract",
            )
            svc.trigger(
                on="entity.created",
                action="flaky_sync",
                name="queue_flaky_sync",
                when=lambda ev: ev.data.get("type") == "Company",
                mode="deferred",
                max_retries=2,
            )

            # Session 1: write media & entity -> jobs are enqueued in SQLite, NOT executed yet!
            with svc.open(db_path, clock=clock) as kb:
                kb.media.put("doc:msa-1", text="Alice works at Acme Corp.", mime_type="text/plain")
                # Duplicate manual enqueue with same idempotency_key deduplicates cleanly
                dup = kb.actions.enqueue(
                    "extract_and_log",
                    {"source_id": "doc:msa-1"},
                    idempotency_key="extract:doc:msa-1",
                )
                kb.entities.create("Globex Corp", "Company")
                pending_s1 = kb.actions.pending()
                self.assertEqual(len(pending_s1), 2)
                self.assertEqual(dup.id, pending_s1[0].id)
                self.assertEqual(seen_events, [])

            # Verify zero background threads were spawned
            self.assertEqual(threading.active_count(), threads_before)

            # Session 2: reopen the same SQLite DB in a fresh "worker" process and drain!
            with svc.open(db_path, clock=clock) as kb:
                self.assertEqual(len(kb.actions.pending()), 2)

                # Dry-run drain previews inside a rolled-back transaction: zero DB writes & queue unchanged
                dry = kb.actions.drain(dry_run=True)
                self.assertTrue(dry.dry_run)
                self.assertEqual(dry.processed, 2)
                self.assertEqual(dry.succeeded, 1)  # extract_and_log succeeds in preview
                self.assertEqual(dry.failed, 1)  # flaky_sync raises on call #1
                self.assertEqual(len(kb.actions.pending()), 2)
                self.assertEqual(kb.media.citations("doc:msa-1")["evidence"], [])

                # Reset in-memory test recorders for real drain run
                seen_events.clear()
                flaky_state["calls"] = 0

                # Drain #1: extract_and_log succeeds (Event reconstructed!); flaky_sync fails attempt 1/2
                r1 = kb.actions.drain(dry_run=False)
                self.assertEqual(r1.processed, 2)
                self.assertEqual(r1.succeeded, 1)
                self.assertEqual(r1.failed, 1)
                self.assertEqual(r1.dead_lettered, 0)
                self.assertEqual(r1.pending_remaining, 1)
                self.assertEqual(seen_events, [("media.stored", "doc:msa-1")])
                self.assertGreaterEqual(len(kb.media.citations("doc:msa-1")["evidence"]), 1)

                # Drain #2: flaky_sync fails attempt 2/2 -> transitions to dead_letter!
                r2 = kb.actions.drain(dry_run=False)
                self.assertEqual(r2.dead_lettered, 1)
                self.assertEqual(r2.pending_remaining, 0)
                dlq = kb.actions.pending(status="dead_letter")
                self.assertEqual(len(dlq), 1)
                self.assertEqual(dlq[0].attempts, 2)
                self.assertIn("transient downstream outage", dlq[0].last_error or "")

                # Readiness surfaces pending_actions, dead_letter_actions & dead_letter_action lint!
                ready_dlq = kb.readiness()
                self.assertEqual(ready_dlq.counts["pending_actions"], 0)
                self.assertEqual(ready_dlq.counts["dead_letter_actions"], 1)
                self.assertTrue(any(item.code == "dead_letter_action" for item in ready_dlq.lint))

                # Retry dead-lettered job -> readiness shows pending_actions=1 -> run_maintenance(drain_actions=True) drains it!
                retried = kb.actions.retry(dlq[0].id)
                self.assertEqual(retried.status, "pending")
                self.assertEqual(retried.attempts, 0)
                self.assertEqual(kb.readiness().counts["pending_actions"], 1)

                maint_dry = svc.run_maintenance(kb, dry_run=True, drain_actions=True)
                self.assertIsNotNone(maint_dry.drain_report)
                self.assertEqual(maint_dry.drain_report.succeeded, 1)
                self.assertEqual(kb.readiness().counts["pending_actions"], 1)

                # Reset flaky counter to 2 so next live call (#3) succeeds
                flaky_state["calls"] = 2
                maint_live = svc.run_maintenance(kb, dry_run=False, drain_actions=True)
                self.assertTrue(maint_live.ok)
                self.assertIsNotNone(maint_live.drain_report)
                self.assertEqual(maint_live.drain_report.succeeded, 1)
                self.assertEqual(maint_live.drain_report.pending_remaining, 0)
                self.assertEqual(kb.readiness().counts["pending_actions"], 0)
                self.assertEqual(kb.readiness().counts["dead_letter_actions"], 0)
                self.assertEqual(len(kb.comments.list("company:globex").items), 1)

                # Enqueue + ack + purge_queue safety
                j_extra = kb.actions.enqueue("flaky_sync", {"target_id": "company:globex"})
                self.assertEqual(kb.actions.purge_queue(dry_run=True)["matched"], 1)
                self.assertEqual(len(kb.actions.pending()), 1)
                self.assertTrue(kb.actions.ack(j_extra.id))
                self.assertEqual(len(kb.actions.pending()), 0)

        self.assertEqual(threading.active_count(), threads_before)

    def test_plain_python_def_functions_and_standalone_action_decorator(self) -> None:
        from ontolite import action, entity, Schema

        @entity()
        class Contract:
            name: str
            status: str = "draft"

        # 1. Completely plain Python `def` function (zero decorators!)
        def approve_contract(kb_arg, contract_id: str, *, actor: str = "steward") -> dict:
            """Approve a contract."""
            updated = kb_arg.entities.update(contract_id, props={"status": "approved"}, source="manual")
            return {"id": updated.id, "status": updated.props["status"], "by": actor}

        # 2. Bare `@action` decorator
        @action
        def flag_contract(kb_arg, contract_id: str, note: str = "flagged") -> str:
            kb_arg.comments.add(contract_id, note, by="bot")
            return note

        # 3. Parameterized `@action(...)` with model classes in `reads`/`writes` + declarative `on=...` trigger!
        @action(
            mode="write",
            source="automation",
            reads=[Contract],
            writes=[Contract],
            on="media.stored",
            map_args=lambda ev: {"source_id": ev.target_id},
            trigger_mode="deferred",
            expose_mcp=True,
        )
        def auto_extract_contract(kb_arg, source_id: str) -> dict:
            """Extract clauses from a stored media document."""
            res = kb_arg.media.extract(source_id, extraction="regex", schema_mode="warn")
            return {"source_id": source_id, "entities": len(res.entities)}

        # 4. Read-only `@action(mode="read")`
        @action(mode="read", reads=[Contract])
        def list_approved(kb_arg) -> list[str]:
            return [e.id for e in kb_arg.entities.of(Contract).where(status="approved").all()]

        # Pass plain defs + @action defs directly into ontolite.open(..., actions=[...])!
        schema = Schema.from_models([Contract])
        with ontolite.open(
            ":memory:",
            schema=schema,
            actions=[approve_contract, flag_contract, auto_extract_contract, list_approved],
        ) as kb:
            # Verify metadata & model-class resolution in reads/writes
            spec = kb.actions.get("auto_extract_contract")
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(spec.reads, ("Contract",))
            self.assertEqual(spec.writes, ("Contract",))
            self.assertTrue(spec.expose_mcp)
            self.assertEqual(len(kb.actions.triggers()), 1)

            # Plain undecorated function works as a full governed action (call + preview + audit)!
            c = kb.entities.create(Contract(name="Acme MSA", status="draft"))
            prev = kb.actions.preview("approve_contract", c.id, actor="ana")
            self.assertTrue(prev.ok)
            self.assertEqual(kb.entities.get(c.id).props["status"], "draft")

            out = kb.actions.approve_contract(c.id, actor="ana")
            self.assertEqual(out["status"], "approved")
            self.assertEqual(kb.actions.list_approved(), [c.id])
            self.assertEqual(kb.actions.flag_contract(c.id, "reviewed"), "reviewed")

            # Standalone @action function is STILL directly callable as a normal Python function!
            self.assertEqual(list_approved(kb), [c.id])

            # Declarative `on="media.stored", trigger_mode="deferred"` fired automatically!
            kb.media.put("doc:msa-2", text="Alice works at Acme Corp.", mime_type="text/plain")
            self.assertEqual(len(kb.actions.pending()), 1)
            report = kb.actions.drain(dry_run=False)
            self.assertEqual(report.succeeded, 1)

        # Also works identically via Service(..., actions=[...]) and Actions.from_functions([...])!
        svc = Service("legal", schema=schema, actions=[approve_contract, list_approved])
        with svc.open(":memory:") as kb:
            c = kb.entities.create(Contract(name="Beta MSA", status="draft"))
            kb.actions.approve_contract(c.id, actor="bob")
            self.assertEqual(kb.actions.list_approved(), [c.id])

    def test_stackable_trigger_decorator_with_and_without_action_decorator(self) -> None:
        from ontolite import action, entity, trigger, Schema

        @entity()
        class Contract:
            name: str
            status: str = "draft"

        call_order: list[str] = []

        # 1. Multiple stacked @trigger decorators ABOVE @action (preserves top-to-bottom order!)
        @trigger(
            "entity.created",
            name="on_contract_created",
            when=lambda ev: ev.data.get("type") == "Contract",
            map_args=lambda ev: {"target_id": ev.target_id, "tag": "created"},
            mode="inline",
        )
        @trigger(
            "media.stored",
            name="on_media_stored",
            map_args=lambda ev: {"target_id": ev.target_id, "tag": "media"},
            mode="deferred",
            idempotency_key=lambda ev: f"sync:{ev.target_id}",
        )
        @action(source="automation", writes=[Contract])
        def record_event(kb_arg, target_id: str, tag: str) -> dict:
            call_order.append(f"{tag}:{target_id}")
            if tag == "media":
                kb_arg.meta.set(f"processed:{target_id}", True)
            else:
                kb_arg.comments.add(target_id, f"tag={tag}", by="auto")
            return {"target_id": target_id, "tag": tag}

        # 2. @action ABOVE @trigger works identically
        @action(source="automation")
        @trigger(
            "entity.updated",
            name="on_contract_updated",
            map_args=lambda ev: {"target_id": ev.target_id},
            mode="inline",
        )
        def note_update(kb_arg, target_id: str) -> str:
            call_order.append(f"updated:{target_id}")
            return target_id

        # 3. Standalone @trigger on a completely plain undecorated `def` (multi-pattern list!)
        @trigger(["entity.created", "entity.updated"], name="plain_watcher", mode="inline")
        def watch_all(kb_arg, event) -> str:
            call_order.append(f"watch:{event.name}:{event.target_id}")
            return event.name

        schema = Schema.from_models([Contract])
        with ontolite.open(":memory:", schema=schema, actions=[record_event, note_update, watch_all]) as kb:
            trig_names = [t.name for t in kb.actions.triggers()]
            self.assertEqual(trig_names[:2], ["on_contract_created", "on_media_stored"])
            self.assertIn("on_contract_updated", trig_names)
            self.assertIn("plain_watcher#1", trig_names)
            self.assertIn("plain_watcher#2", trig_names)

            c = kb.entities.create(Contract(name="Delta MSA", status="draft"))
            self.assertIn(f"created:{c.id}", call_order)
            self.assertIn(f"watch:entity.created:{c.id}", call_order)

            kb.entities.update(c.id, props={"status": "signed"}, source="manual")
            self.assertIn(f"updated:{c.id}", call_order)
            self.assertIn(f"watch:entity.updated:{c.id}", call_order)

            # Deferred stacked @trigger queued in SQLite and drained by caller
            kb.media.put("doc:delta-1", text="Delta MSA terms.", mime_type="text/plain")
            self.assertEqual(len(kb.actions.pending()), 1)
            report = kb.actions.drain(dry_run=False)
            self.assertEqual(report.succeeded, 1)
            self.assertIn("media:doc:delta-1", call_order)

            # Original decorated function remains directly callable as a normal Python function
            self.assertEqual(note_update(kb, c.id), c.id)


if __name__ == "__main__":
    unittest.main()
