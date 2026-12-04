"""Tests for backend-portable ontology contracts: Store protocol, ObjectSet, @interface, OCC, Action preview/policy, and snapshots."""

from __future__ import annotations

import json
import unittest
from dataclasses import dataclass
from typing import Annotated, Any

import ontolite
from ontolite import (
    ActionPreview,
    ConflictError,
    InterfaceType,
    Schema,
    SchemaPatchProposal,
    SecurityContext,
    Service,
    SQLiteStore,
    SQLiteStoreOps,
    Store,
    StoreCapabilities,
    StoreOps,
    ValidationError,
    entity,
    indexed,
    interface,
    prop,
    relation,
    source_priority,
)


class _CustomWrappedStore:
    """Proves any `Store` implementation can back `ontolite.open()` and `Service.open()` without touching caller code."""

    backend = "custom-sqlite-wrapper"
    capabilities = StoreCapabilities(
        backend="custom-sqlite-wrapper",
        transactions=True,
        bitemporal=True,
        fts=True,
        sql_views=True,
        vector_index=False,
        multi_writer=True,
        optimistic_concurrency=True,
        single_file=False,
    )

    def __init__(self, path: str = ":memory:") -> None:
        self._inner = SQLiteStore(path)
        self.connect_calls: list[str] = []

    def connect(self, namespace: str):
        self.connect_calls.append(namespace)
        return self._inner.connect(namespace)


class _ScopePolicy:
    """Minimal `AccessPolicy` allowing ops only when the caller holds the required scope."""

    def __init__(self, required_scope: str = "ledger:write") -> None:
        self.required_scope = required_scope
        self.checked: list[tuple[str, str | None]] = []

    def authorize(self, *, action: str, context: SecurityContext, resource: Any = None) -> bool:
        self.checked.append((action, context.principal))
        if getattr(resource, "mode", None) == "read":
            return True
        return self.required_scope in context.scopes


class StoreProtocolTest(unittest.TestCase):
    def test_sqlite_store_and_custom_store_implement_protocol(self):
        default_store = SQLiteStore(":memory:")
        self.assertIsInstance(default_store, Store)
        self.assertEqual(default_store.backend, "sqlite")
        self.assertTrue(default_store.capabilities.bitemporal)
        self.assertTrue(default_store.capabilities.optimistic_concurrency)

        wrapped = _CustomWrappedStore(":memory:")
        self.assertIsInstance(wrapped, Store)
        with ontolite.open(wrapped, namespace="tenant-a") as kb:
            self.assertIs(kb.store, wrapped)
            self.assertEqual(wrapped.connect_calls, ["tenant-a"])
            self.assertEqual(kb.capabilities.backend, "custom-sqlite-wrapper")
            self.assertTrue(kb.capabilities.multi_writer)
            e = kb.entities.create("Acme", "Company")
            self.assertEqual(kb.entities.get(e.id).name, "Acme")

        svc = Service("portable")
        with svc.open(wrapped, namespace="tenant-b") as kb:
            self.assertEqual(wrapped.connect_calls, ["tenant-a", "tenant-b"])
            self.assertEqual(kb.capabilities.backend, "custom-sqlite-wrapper")


class OntologyInterfaceTest(unittest.TestCase):
    def test_interface_polymorphism_inheritance_and_endpoints(self):
        @interface(description="Entities with a review expiration date.")
        @dataclass
        class Expirable:
            expires_at: Annotated[str, prop(index=True)]

        @interface(description="Owned and expirable governance artifacts.")
        @dataclass
        class GovernedArtifact(Expirable):
            owner_team: Annotated[str, prop(index=True)]
            status: Annotated[str, prop(index=True, survivorship=source_priority("manual", "sync"))] = "active"

        @entity(description="Security control")
        @dataclass
        class Control(GovernedArtifact):
            key: indexed(str) = ""

        @entity(description="Corporate policy", implements=[GovernedArtifact])
        @dataclass
        class Policy:
            key: indexed(str)
            expires_at: str = ""
            owner_team: str = ""
            status: str = "active"

        @entity(description="Auditor")
        @dataclass
        class Auditor:
            email: indexed(str)

        @relation(type="REVIEWS", from_types=["Auditor"], to_types=["GovernedArtifact"])
        class Reviews:
            pass

        schema = Schema.from_models([Expirable, GovernedArtifact, Control, Policy, Auditor, Reviews])
        self.assertIn("interfaces", schema.to_dict())

        with ontolite.open(":memory:", schema=schema, schema_mode="strict") as kb:
            self.assertIsInstance(kb.catalog.interfaces["Expirable"], InterfaceType)
            self.assertEqual(sorted(kb.schema.implementers("Expirable")), ["Control", "Policy"])
            self.assertEqual(sorted(kb.schema.implementers("GovernedArtifact")), ["Control", "Policy"])

            c1 = kb.entities.create(
                "MFA Control",
                "Control",
                props={"key": "CTL-1", "expires_at": "2026-01-15", "owner_team": "secops", "status": "active"},
            )
            p1 = kb.entities.create(
                "Access Policy",
                "Policy",
                props={"key": "POL-1", "expires_at": "2026-02-01", "owner_team": "secops", "status": "active"},
            )
            p2 = kb.entities.create(
                "Retention Policy",
                "Policy",
                props={"key": "POL-2", "expires_at": "2026-09-01", "owner_team": "legal", "status": "draft"},
            )
            aud = kb.entities.create("Ana", "Auditor", props={"email": "ana@example.com"})

            # Interface-typed relation endpoints validate polymorphically in strict mode.
            r1 = kb.relations.create(aud.id, "REVIEWS", c1.id)
            r2 = kb.relations.create(aud.id, "REVIEWS", p1.id)
            self.assertEqual(r1.type, "REVIEWS")
            self.assertEqual(r2.type, "REVIEWS")
            with self.assertRaises(ValidationError):
                kb.relations.create(aud.id, "REVIEWS", aud.id)

            # Polymorphic ObjectSet across all implementers of Expirable.
            expiring = (
                kb.entities.implementing("Expirable")
                .where({"expires_at": {"<": "2026-03-01"}})
                .order_by("expires_at")
            )
            items = expiring.all()
            self.assertEqual([e.id for e in items], [c1.id, p1.id])
            self.assertEqual(kb.entities.implementing("GovernedArtifact").where(owner_team="secops").count(), 2)
            self.assertEqual(
                kb.entities.implementing("GovernedArtifact").where(owner_team="legal").first().id,
                p2.id,
            )

    def test_readable_relation_cardinality_and_max_outgoing_incoming(self):
        @relation(
            type="OWNED_BY",
            from_types=["Control"],
            to_types=["Owner"],
            cardinality="many_to_one",
            from_name="owner",
            to_name="owned_controls",
        )
        class OwnedBy:
            pass

        @relation(
            type="LEADS",
            from_types=["Owner"],
            to_types=["Control"],
            cardinality="one to many",
            from_name="led_controls",
            to_name="lead",
        )
        class Leads:
            pass

        @relation(
            type="PRIMARY_FOR",
            from_types=["Owner"],
            to_types=["Control"],
            cardinality="one_to_one",
            from_name="primary_control",
            to_name="primary_owner",
        )
        class PrimaryFor:
            pass

        @relation(
            type="BACKUP_FOR",
            from_types=["Owner"],
            to_types=["Control"],
            max_incoming=2,
            from_name="backup_controls",
            to_name="backup_owners",
        )
        class BackupFor:
            pass

        schema = Schema.from_models([OwnedBy, Leads, PrimaryFor, BackupFor])
        with ontolite.open(":memory:", schema=schema) as kb:
            owned = kb.catalog.relation_types["OWNED_BY"]
            self.assertEqual((owned.from_max, owned.to_max, owned.cardinality), (1, None, "many_to_one"))
            leads = kb.catalog.relation_types["LEADS"]
            self.assertEqual((leads.from_max, leads.to_max, leads.cardinality), (None, 1, "one_to_many"))
            primary = kb.catalog.relation_types["PRIMARY_FOR"]
            self.assertEqual((primary.from_max, primary.to_max, primary.cardinality), (1, 1, "one_to_one"))
            backup = kb.catalog.relation_types["BACKUP_FOR"]
            self.assertEqual((backup.from_max, backup.to_max), (None, 2))
            with self.assertRaises(ValidationError):
                kb.schema.define_relation("BAD", from_types=["A"], to_types=["B"], cardinality="N:1", max_outgoing=2)


class ComposableObjectSetTest(unittest.TestCase):
    def test_lazy_chaining_bitemporal_pivot_set_algebra_and_spec(self):
        schema = {
            "entities": [
                {"name": "Framework", "props": {"code": "string"}, "index": ["code"]},
                {"name": "Control", "props": {"status": "string", "score": "integer"}, "index": ["status", "score"]},
                {"name": "System", "props": {"env": "string"}, "index": ["env"]},
            ],
            "relations": [
                {"type": "MAPS_TO", "from_types": ["Control"], "to_types": ["Framework"]},
                {"type": "COVERS", "from_types": ["Control"], "to_types": ["System"]},
            ],
        }
        with ontolite.open(":memory:", schema=schema, clock=lambda: "2026-01-01T00:00:00Z") as kb:
            soc2 = kb.entities.create("SOC2", "Framework", props={"code": "SOC2"})
            iso = kb.entities.create("ISO27001", "Framework", props={"code": "ISO"})
            c1 = kb.entities.create("C1", "Control", domain="sec", props={"status": "active", "score": 90})
            c2 = kb.entities.create("C2", "Control", domain="sec", props={"status": "active", "score": 70})
            c3 = kb.entities.create("C3", "Control", domain="ops", props={"status": "draft", "score": 40})
            s_prod = kb.entities.create("Billing Prod", "System", props={"env": "prod"})
            s_dev = kb.entities.create("Billing Dev", "System", props={"env": "dev"})

            kb.relations.create(c1.id, "MAPS_TO", soc2.id, event_time="2026-01-01T00:00:00Z")
            kb.relations.create(c2.id, "MAPS_TO", soc2.id, event_time="2026-01-01T00:00:00Z")
            kb.relations.create(c2.id, "MAPS_TO", iso.id, event_time="2026-01-01T00:00:00Z")
            kb.relations.create(c3.id, "MAPS_TO", iso.id, event_time="2026-01-01T00:00:00Z")
            kb.relations.create(c1.id, "COVERS", s_prod.id, event_time="2026-01-01T00:00:00Z")
            kb.relations.create(c2.id, "COVERS", s_dev.id, event_time="2026-03-01T00:00:00Z")

            # Lazy filter chaining & aggregate.
            active_sec = kb.entities.of("Control").domain("sec").where(status="active")
            self.assertTrue(active_sec.exists())
            self.assertEqual(active_sec.count(), 2)
            self.assertEqual(active_sec.aggregate("sum", "score"), 160)
            self.assertEqual([e.id for e in active_sec.order_by("-score").all()], [c1.id, c2.id])

            # Multi-hop pivot (Palantir searchAround / pivotTo): Framework <-MAPS_TO- Control -COVERS-> System.
            prod_systems = (
                kb.entities.of("Framework")
                .where(code="SOC2")
                .pivot("MAPS_TO", direction="in", target_type="Control")
                .where(status="active")
                .pivot("COVERS", direction="out", target_type="System")
                .where(env="prod")
            )
            self.assertEqual(prod_systems.ids(), [s_prod.id])

            # Bi-temporal pivot: as_of 2026-02-01 only c1->s_prod existed (c2->s_dev started 2026-03-01).
            feb_systems = kb.entities.of("Control").pivot(
                "COVERS", direction="out", target_type="System", as_of="2026-02-01T00:00:00Z"
            )
            self.assertEqual(feb_systems.ids(), [s_prod.id])
            apr_systems = kb.entities.of("Control").pivot(
                "COVERS", direction="out", target_type="System", as_of="2026-04-01T00:00:00Z"
            )
            self.assertEqual(sorted(apr_systems.ids()), sorted([s_prod.id, s_dev.id]))

            # Set algebra: union, intersect, subtract.
            soc2_ctls = kb.entities.of("Framework").where(code="SOC2").pivot("MAPS_TO", direction="in", target_type="Control")
            iso_ctls = kb.entities.of("Framework").where(code="ISO").pivot("MAPS_TO", direction="in", target_type="Control")
            self.assertEqual(sorted(soc2_ctls.intersect(iso_ctls).ids()), [c2.id])
            self.assertEqual(sorted(soc2_ctls.subtract(iso_ctls).ids()), [c1.id])
            self.assertEqual(sorted(soc2_ctls.union(iso_ctls).ids()), sorted([c1.id, c2.id, c3.id]))

            # Backend-agnostic query AST is JSON-serializable.
            spec = prod_systems.to_spec()
            encoded = json.dumps(spec)
            self.assertIn('"pivot"', encoded)
            self.assertIn('"COVERS"', encoded)


class OptimisticConcurrencyTest(unittest.TestCase):
    def test_expected_revision_prevents_lost_updates(self):
        with ontolite.open(":memory:") as kb:
            a = kb.entities.create("Acme", "Company", props={"tier": "silver"})
            b = kb.entities.create("Beta", "Company")
            self.assertEqual(a.revision, 1)

            a2 = kb.entities.update(a.id, props={"tier": "gold"}, expected_revision=1)
            self.assertEqual(a2.revision, 2)
            with self.assertRaises(ConflictError) as ctx:
                kb.entities.update(a.id, props={"tier": "bronze"}, expected_revision=1)
            self.assertEqual(ctx.exception.code, "revision_conflict")
            self.assertEqual(kb.entities.get(a.id).props["tier"], "gold")

            rel = kb.relations.create(a.id, "PARTNER_OF", b.id, props={"level": "basic"})
            self.assertEqual(rel.revision, 1)
            rel2 = kb.relations.update(rel.id, props={"level": "premier"}, expected_revision=1)
            self.assertEqual(rel2.revision, 2)
            with self.assertRaises(ConflictError) as rctx:
                kb.relations.update(rel.id, props={"level": "stale"}, expected_revision=1)
            self.assertEqual(rctx.exception.code, "revision_conflict")
            self.assertEqual(kb.relations.get(rel.id).props["level"], "premier")


class ActionPreviewAndPolicyTest(unittest.TestCase):
    def test_ops_preview_policy_and_reads_writes_metadata(self):
        policy = _ScopePolicy(required_scope="controls:write")
        svc = Service(
            "gov",
            schema={"entities": [{"name": "Control", "props": {"status": "string"}}]},
            policy=policy,
        )

        def _validate_status(kb, name: str, status: str = "active", **_kwargs: Any) -> None:
            if status not in {"draft", "active", "retired"}:
                raise ValidationError(f"invalid status {status}", code="invalid_status", field="status")

        @svc.write(
            reads=["Control"],
            writes=["Control"],
            validator=_validate_status,
            require_actor=True,
        )
        def upsert_control(kb, name: str, status: str = "active", *, actor: str) -> dict[str, Any]:
            e = kb.entities.create(name, "Control", props={"status": status}, source="manual")
            return {"id": e.id, "status": e.props["status"]}

        @svc.read(reads=["Control"])
        def count_controls(kb) -> int:
            return kb.entities.of("Control").count()

        spec = svc.actions.get("upsert_control")
        self.assertEqual(spec.reads, ("Control",))
        self.assertEqual(spec.writes, ("Control",))

        live_events: list[str] = []
        with svc.open(":memory:") as kb:
            kb.on("*", lambda ev: live_events.append(ev.name))
            actions = svc.bind(kb)

            # Policy denies write without required scope.
            denied_sec = SecurityContext(principal="bob", scopes=("controls:read",))
            with self.assertRaises(ValidationError) as dctx:
                actions.upsert_control("MFA", status="active", actor="bob", security=denied_sec)
            self.assertEqual(dctx.exception.code, "forbidden")
            self.assertEqual(actions.count_controls(), 0)

            # Preview validates & simulates write, captures events, and rolls back cleanly.
            live_events.clear()
            ok_sec = SecurityContext(principal="ana", scopes=("controls:write",))
            prev = actions.preview("upsert_control", "MFA", status="active", actor="ana", security=ok_sec)
            self.assertIsInstance(prev, ActionPreview)
            self.assertEqual(prev.action, "upsert_control")
            self.assertTrue(prev.ok)
            self.assertEqual(prev.result["status"], "active")
            self.assertTrue(any(ev.name == "entity.created" for ev in prev.events))
            # Zero DB mutation and zero delivered live events!
            self.assertEqual(kb.entities.of("Control").count(), 0)
            self.assertEqual(live_events, [])

            # Preview catches validator failure cleanly without raising.
            bad_prev = actions.preview("upsert_control", "MFA", status="bogus", actor="ana", security=ok_sec)
            self.assertFalse(bad_prev.ok)
            self.assertEqual(bad_prev.error_type, "ValidationError")
            self.assertIn("invalid status", bad_prev.error or "")

            # Real commit succeeds with policy & emits live events.
            res = actions.upsert_control("MFA", status="active", actor="ana", security=ok_sec)
            self.assertEqual(res["status"], "active")
            self.assertEqual(kb.entities.of("Control").count(), 1)
            self.assertIn("entity.created", live_events)


class PortableSnapshotTest(unittest.TestCase):
    def test_snapshot_round_trip_preserves_bitemporal_history_pins_and_certifications(self):
        @interface()
        @dataclass
        class Tagged:
            tag: indexed(str)

        @entity()
        @dataclass
        class Account(Tagged):
            tier: str = "silver"

        schema = Schema.from_models([Tagged, Account])
        times = iter(["2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z", "2026-04-01T00:00:00Z"])
        clock = lambda: next(times, "2026-05-01T00:00:00Z")

        with ontolite.open(":memory:", schema=schema, clock=clock) as src:
            a = src.entities.create(
                "Acme",
                "Account",
                props={"tag": "ent", "tier": "silver"},
                external_ids={"crm": "ACC-1"},
                source="crm",
            )
            b = src.entities.create("Beta", "Account", props={"tag": "smb", "tier": "gold"}, source="crm")
            src.entities.update(a.id, props={"tier": "platinum"}, source="crm")
            src.entities.pin(a.id, "tier", by="steward:ana")
            src.entities.reject_duplicate(a.id, b.id, reason="distinct_accounts")
            rel = src.relations.create(a.id, "PARENT_OF", b.id, event_time="2026-01-15T00:00:00Z")
            src.relations.certify(rel.id, by="auditor:ben")
            src.meta.set("watermark", {"cursor": 42})

            snapshot = src.export_snapshot(include_audit=True)
            # Must be cleanly JSON-serializable (backend-independent interchange).
            serialized = json.dumps(snapshot)
            reloaded = json.loads(serialized)

        with ontolite.open(":memory:") as dst:
            counts = dst.import_snapshot(reloaded)
            self.assertEqual(counts["entities"], 2)
            self.assertEqual(counts["relations"], 1)
            self.assertEqual(counts["non_duplicates"], 1)

            # Interfaces, pins, revisions, certifications, and meta all survived!
            self.assertEqual(dst.schema.implementers("Tagged"), ["Account"])
            self.assertEqual(dst.entities.implementing("Tagged").where(tag="ent").ids(), [a.id])

            got_a = dst.entities.get(a.id)
            self.assertEqual(got_a.props["tier"], "platinum")
            self.assertIn("tier", got_a.pinned_props)
            self.assertEqual(got_a.external_ids["crm"], "ACC-1")
            self.assertGreaterEqual(len(dst.entities.versions(a.id)), 2)

            got_rel = dst.relations.get(rel.id)
            self.assertEqual(got_rel.certified_by, "auditor:ben")
            self.assertEqual(dst.meta.get("watermark"), {"cursor": 42})
            self.assertEqual(len(dst.entities.rejected_duplicates().items), 1)
            # FTS search was re-synced on import.
            ret = dst.retrieve("Acme")
            self.assertTrue(any(e.id == a.id for e in ret.seeds))


class TestIdentityFieldsPatchAndJsonSchema(unittest.TestCase):
    def test_identity_fields_resolution_composite_keys_and_snapshot(self):
        @entity()
        class Vendor:
            tax_id: str = prop(identity=True)
            tier: str = prop(default="standard", index=True)

        @entity(identity_fields=["region", "account_code"])
        class RegionalAccount:
            region: str
            account_code: str
            status: str = "active"

        @entity()
        class StrategicVendor(Vendor):
            executive_sponsor: str = ""

        schema = Schema.from_models([Vendor, RegionalAccount, StrategicVendor])
        with ontolite.open(":memory:", schema=schema, level="light") as kb:
            # Identity fields are auto-indexed in SQLite and inherited by child types.
            self.assertEqual(kb.catalog.identity_fields("Vendor"), ["tax_id"])
            self.assertEqual(kb.catalog.identity_fields("StrategicVendor"), ["tax_id"])
            self.assertEqual(kb.catalog.identity_fields("RegionalAccount"), ["region", "account_code"])
            self.assertIn("tax_id", kb.catalog.entity_types["Vendor"].indexed)
            idx_rows = kb.db.fetchall("SELECT name FROM sqlite_master WHERE type = 'index'")
            idx_names = {r["name"] for r in idx_rows}
            self.assertTrue(any("tax_id" in name for name in idx_names))

            # Deterministic business-key resolution even when display name changes completely!
            first = kb.insert.facts(
                {"entities": [{"type": "Vendor", "name": "Acme Corp", "props": {"tax_id": "US-99100", "tier": "silver"}}]},
                source="erp",
            )
            vendor_id = first.entities[0].id
            renamed = kb.insert.facts(
                {
                    "entities": [
                        {
                            "type": "Vendor",
                            "name": "Acme Holdings International LLC",
                            "props": {"tax_id": "US-99100", "tier": "gold"},
                        }
                    ]
                },
                source="crm",
            )
            self.assertEqual(renamed.entities[0].id, vendor_id)
            self.assertEqual(kb.entities.of("Vendor").count(), 1)
            self.assertEqual(kb.entities.get(vendor_id).props["tier"], "gold")

            # Human do-not-merge lock STILL wins even when identity_fields match!
            kb.entities.reject_duplicate(vendor_id, "vendor:acme-subsidiary", reason="distinct legal entity")
            locked_insert = kb.insert.facts(
                {
                    "entities": [
                        {
                            "type": "Vendor",
                            "name": "Acme Subsidiary",
                            "props": {"tax_id": "US-99100"},
                        }
                    ]
                }
            )
            self.assertEqual(locked_insert.entities[0].id, "vendor:acme-subsidiary")
            self.assertEqual(kb.entities.of("Vendor").count(), 2)

            # candidates(..., props=...) ranks identity_fields hits at 1.0.
            cands = kb.entities.of("Vendor").candidates("", props={"tax_id": "US-99100"})
            self.assertGreaterEqual(len(cands), 1)
            self.assertEqual(cands[0].id, vendor_id)
            self.assertEqual(cands[0].match, "identity_fields")
            self.assertEqual(cands[0].score, 1.0)

            # Composite identity key requires ALL declared identity fields to match.
            a1 = kb.insert.facts(
                {
                    "entities": [
                        {
                            "type": "RegionalAccount",
                            "name": "EMEA Main",
                            "props": {"region": "EMEA", "account_code": "A-100"},
                        }
                    ]
                }
            ).entities[0]
            a2 = kb.insert.facts(
                {
                    "entities": [
                        {
                            "type": "RegionalAccount",
                            "name": "APAC Main",
                            "props": {"region": "APAC", "account_code": "A-100"},
                        }
                    ]
                }
            ).entities[0]
            self.assertNotEqual(a1.id, a2.id)
            a1_again = kb.insert.facts(
                {
                    "entities": [
                        {
                            "type": "RegionalAccount",
                            "name": "Europe HQ Account",
                            "props": {"region": "EMEA", "account_code": "A-100", "status": "verified"},
                        }
                    ]
                }
            ).entities[0]
            self.assertEqual(a1_again.id, a1.id)
            self.assertEqual(kb.entities.of("RegionalAccount").count(), 2)

            # Snapshot round-trip preserves identity_fields.
            snap = kb.export_snapshot()
            with ontolite.open(":memory:") as restored:
                restored.import_snapshot(snap)
                self.assertEqual(restored.catalog.identity_fields("Vendor"), ["tax_id"])
                self.assertEqual(restored.catalog.identity_fields("RegionalAccount"), ["region", "account_code"])

    def test_identity_field_validation_rejects_lists_and_unknown_fields(self):
        @entity()
        class BadListId:
            tags: list[str] = prop(identity=True, survivorship="union")

        with self.assertRaises(ValidationError) as ctx:
            Schema.from_models([BadListId])
        self.assertEqual(ctx.exception.code, "invalid_schema")

        @entity(identity_fields=["nonexistent"])
        class BadMissingId:
            code: str

        with self.assertRaises(ValidationError) as ctx2:
            Schema.from_models([BadMissingId])
        self.assertEqual(ctx2.exception.code, "invalid_schema")

    def test_schema_patch_atomic_evolution_and_referential_safety(self):
        @entity()
        class Control:
            code: str = prop(identity=True)
            legacy_code: str = ""

        @entity()
        class Owner:
            email: str = prop(identity=True)

        @relation(type="OWNS", from_types=["Owner"], to_types=["Control"], cardinality="1:N")
        class Owns:
            pass

        with ontolite.open(":memory:", schema=Schema.from_models([Control, Owner, Owns])) as kb:
            # 1. Incremental merge preserves existing props & adds new indexed field + new type.
            res = kb.schema.patch(
                entities=[
                    {"name": "Control", "props": {"tier": "string"}, "index": ["tier"]},
                    {"name": "TemporaryNote", "props": {"body": "string"}},
                ],
                remove_fields=[("Control", "legacy_code")],
            )
            self.assertEqual(res["entities_upserted"], ["Control", "TemporaryNote"])
            self.assertEqual(res["fields_removed"], [("Control", "legacy_code")])
            ctrl = kb.catalog.entity_types["Control"]
            self.assertIn("code", ctrl.props)
            self.assertIn("tier", ctrl.props)
            self.assertNotIn("legacy_code", ctrl.props)
            self.assertEqual(ctrl.identity_fields, ["code"])
            self.assertIn("tier", ctrl.indexed)

            # 2. Removing an entity referenced by OWNS fails AND rolls back earlier changes in the same patch!
            with self.assertRaises(ValidationError) as ctx:
                kb.schema.patch(
                    entities=[{"name": "ShouldRollBack", "props": {"x": "string"}}],
                    remove_entities=["Control"],
                )
            self.assertEqual(ctx.exception.code, "entity_type_in_use")
            self.assertNotIn("ShouldRollBack", kb.catalog.entity_types)
            self.assertIn("Control", kb.catalog.entity_types)

            # 3. Removing the referencing relation + entity together in one atomic patch succeeds.
            res2 = kb.schema.patch(
                remove_relations=["OWNS"],
                remove_entities=["TemporaryNote", "Owner"],
            )
            self.assertEqual(res2["relations_removed"], ["OWNS"])
            self.assertEqual(res2["entities_removed"], ["TemporaryNote", "Owner"])
            self.assertNotIn("OWNS", kb.catalog.relation_types)
            self.assertNotIn("Owner", kb.catalog.entity_types)

    def test_json_schema_export_and_import_round_trip(self):
        @interface()
        class Governed:
            owner_team: str = prop(index=True)

        @entity()
        class ServiceNode(Governed):
            service_key: str = prop(identity=True)
            tier: str = prop(default="tier2", survivorship=source_priority("cmdb", "manual"))
            port: int = 8080

        @relation(type="DEPENDS_ON", from_types=["ServiceNode"], to_types=["ServiceNode"], cardinality="M:N")
        class DependsOn:
            pass

        orig = Schema.from_models([Governed, ServiceNode, DependsOn])
        with ontolite.open(":memory:", schema=orig) as kb:
            doc = kb.schema.to_json_schema(title="InfraOntology")
            self.assertEqual(doc["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertEqual(doc["title"], "InfraOntology")
            self.assertEqual(doc["$defs"]["Governed"]["x-ontolite"]["kind"], "interface")
            self.assertEqual(doc["$defs"]["ServiceNode"]["x-ontolite"]["identity_fields"], ["service_key"])
            self.assertEqual(doc["$defs"]["ServiceNode"]["properties"]["port"], {"type": "integer"})
            self.assertEqual(doc["x-ontolite-relations"][0]["cardinality"], "many_to_many")

            # Round-trip back via Schema.from_json_schema into a fresh KB.
            rebuilt = Schema.from_json_schema(json.loads(json.dumps(doc)))
            with ontolite.open(":memory:", schema=rebuilt, level="light") as kb2:
                self.assertEqual(kb2.schema.implementers("Governed"), ["ServiceNode"])
                self.assertEqual(kb2.catalog.identity_fields("ServiceNode"), ["service_key"])
                self.assertEqual(kb2.catalog.prop_types("ServiceNode")["port"], "integer")
                self.assertEqual(kb2.catalog.relation_types["DEPENDS_ON"].cardinality, "many_to_many")
                self.assertEqual(
                    kb2.catalog.survivorship_rules("ServiceNode")["tier"]["priority"],
                    ["cmdb", "manual"],
                )

        # Also parse a plain external JSON Schema without any x-ontolite extensions.
        plain_doc = {
            "$defs": {
                "Customer": {
                    "type": "object",
                    "description": "External CRM customer",
                    "properties": {
                        "email": {"type": "string"},
                        "seats": {"type": ["integer", "null"]},
                        "active": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                    },
                    "required": ["email"],
                }
            }
        }
        plain_schema = Schema.from_json_schema(plain_doc)
        self.assertEqual(plain_schema.entities[0]["name"], "Customer")
        self.assertEqual(
            plain_schema.entities[0]["props"],
            {"email": "string", "seats": "integer", "active": "boolean"},
        )
        self.assertEqual(plain_schema.entities[0]["required"], ["email"])


class TestSupersedeHardeningAndEndpointSettling(unittest.TestCase):
    def _schema(self):
        @entity()
        class Person:
            role: str = ""

        @entity()
        class Company:
            sector: str = ""

        @relation(type="WORKS_AT", from_types=["Person"], to_types=["Company"], cardinality="many_to_one")
        class WorksAt:
            pass

        return Schema.from_models([Person, Company, WorksAt])

    def test_order_independent_supersede_and_same_timestamp_tie_breaking(self):
        # Forward order (T1 then T2) vs Reverse order (T2 then T1) yield identical current state & as_of history!
        def run_pair(order):
            with ontolite.open(":memory:", schema=self._schema(), contradiction="supersede") as kb:
                p = kb.entities.create("Alice", "Person")
                c1 = kb.entities.create("OldCo", "Company")
                c2 = kb.entities.create("NewCo", "Company")
                spec_map = {
                    "old": (p.id, "WORKS_AT", c1.id, "2024-01-01T00:00:00Z"),
                    "new": (p.id, "WORKS_AT", c2.id, "2025-01-01T00:00:00Z"),
                }
                created = {}
                for tag in order:
                    f, t, to, ts = spec_map[tag]
                    created[tag] = kb.relations.create(f, t, to, event_time=ts)
                cur = kb.relations.list(from_entity=p.id, type="WORKS_AT").items
                at_2024 = kb.relations.list(from_entity=p.id, type="WORKS_AT", as_of="2024-06-01T00:00:00Z").items
                at_2025 = kb.relations.list(from_entity=p.id, type="WORKS_AT", as_of="2025-06-01T00:00:00Z").items
                old_latest = kb.relations.versions(created["old"].id)[0]
                return (
                    [r.to_entity for r in cur],
                    [r.to_entity for r in at_2024],
                    [r.to_entity for r in at_2025],
                    old_latest.invalidated_at,
                    old_latest.invalidated_by == created["new"].id,
                )

        fwd = run_pair(["old", "new"])
        rev = run_pair(["new", "old"])
        self.assertEqual(fwd, rev)
        self.assertEqual(fwd[0], ["company:newco"])
        self.assertEqual(fwd[1], ["company:oldco"])
        self.assertEqual(fwd[2], ["company:newco"])
        self.assertEqual(fwd[3], "2025-01-01T00:00:00Z")
        self.assertTrue(fwd[4])

        # Identical timestamps in BOTH insertion orders pick the exact same deterministic winner!
        def run_tie(order):
            with ontolite.open(":memory:", schema=self._schema(), contradiction="supersede") as kb:
                p = kb.entities.create("Bob", "Person")
                ca = kb.entities.create("Alpha", "Company")
                cb = kb.entities.create("Beta", "Company")
                targets = {"a": ca.id, "b": cb.id}
                for tag in order:
                    kb.relations.create(p.id, "WORKS_AT", targets[tag], event_time="2025-05-05T00:00:00Z")
                cur = kb.relations.list(from_entity=p.id, type="WORKS_AT").items
                return [r.to_entity for r in cur]

        self.assertEqual(run_tie(["a", "b"]), run_tie(["b", "a"]))
        self.assertEqual(len(run_tie(["a", "b"])), 1)

    def test_delete_uncertify_and_event_time_update_resettle_endpoints_non_destructively(self):
        clock_now = ["2025-01-01T00:00:00Z"]
        events = []

        with ontolite.open(
            ":memory:",
            schema=self._schema(),
            contradiction="supersede",
            clock=lambda: clock_now[0],
        ) as kb:
            kb.on("relation.restored", lambda ev: events.append(ev))
            p = kb.entities.create("Alice", "Person")
            c1 = kb.entities.create("CoOne", "Company")
            c2 = kb.entities.create("CoTwo", "Company")
            c3 = kb.entities.create("CoThree", "Company")

            r1 = kb.relations.create(p.id, "WORKS_AT", c1.id, event_time="2023-01-01T00:00:00Z")
            clock_now[0] = "2025-02-01T00:00:00Z"
            r2 = kb.relations.create(p.id, "WORKS_AT", c2.id, event_time="2024-01-01T00:00:00Z")
            clock_now[0] = "2025-03-01T00:00:00Z"
            r3 = kb.relations.create(p.id, "WORKS_AT", c3.id, event_time="2025-01-01T00:00:00Z")
            self.assertEqual([r.id for r in kb.relations.list(from_entity=p.id).items], [r3.id])

            # Delete r3 -> r2 is restored as a new current revision, while known_at before delete still sees r3!
            clock_now[0] = "2025-04-01T00:00:00Z"
            kb.relations.delete(r3.id)
            cur = kb.relations.list(from_entity=p.id).items
            self.assertEqual([r.id for r in cur], [r2.id])
            self.assertEqual(cur[0].revision, 2)
            self.assertEqual(cur[0].event_time, "2024-01-01T00:00:00Z")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].target_id, r2.id)

            # Historical known_at before delete still shows r3 current and r2 retired.
            before_del = kb.relations.list(
                from_entity=p.id,
                as_of="2025-02-15T00:00:00Z",
                known_at="2025-03-15T00:00:00Z",
            ).items
            self.assertEqual([r.id for r in before_del], [r3.id])

            # Deleting r2 restores r1, AND never resurrects deleted r3!
            clock_now[0] = "2025-05-01T00:00:00Z"
            kb.relations.delete(r2.id)
            self.assertEqual([r.id for r in kb.relations.list(from_entity=p.id).items], [r1.id])

            # Certify r1, insert newer r4 (blocked by certified r1), then uncertify r1 -> r4 takes over!
            clock_now[0] = "2025-06-01T00:00:00Z"
            kb.relations.certify(r1.id, by="steward:ana")
            c4 = kb.entities.create("CoFour", "Company")
            clock_now[0] = "2025-07-01T00:00:00Z"
            r4 = kb.relations.create(p.id, "WORKS_AT", c4.id, event_time="2025-06-15T00:00:00Z")
            self.assertEqual([r.id for r in kb.relations.list(from_entity=p.id).items], [r1.id])

            clock_now[0] = "2025-08-01T00:00:00Z"
            kb.relations.uncertify(r1.id)
            self.assertEqual([r.id for r in kb.relations.list(from_entity=p.id).items], [r4.id])

            # Moving r4's event_time earlier than r1 re-settles so r1 becomes current again!
            clock_now[0] = "2025-09-01T00:00:00Z"
            kb.relations.update(r4.id, event_time="2022-01-01T00:00:00Z")
            self.assertEqual([r.id for r in kb.relations.list(from_entity=p.id).items], [r1.id])


class TestStoreOpsAndValueConstraints(unittest.TestCase):
    def test_store_ops_protocol_and_custom_store_ops_interception(self):
        calls = {"identity": 0, "rivals": 0}

        class InstrumentedStore(SQLiteStore):
            def ops(self, db, namespace):
                base = SQLiteStoreOps(db, namespace)
                orig_find_id = base.entities.find_by_identity_fields
                orig_rivals = base.relations.fetch_active_rivals

                def wrapped_find_id(type_name, fields):
                    calls["identity"] += 1
                    return orig_find_id(type_name, fields)

                def wrapped_rivals(rel_type, column, endpoint, exclude_id):
                    calls["rivals"] += 1
                    return orig_rivals(rel_type, column, endpoint, exclude_id)

                base.entities.find_by_identity_fields = wrapped_find_id  # type: ignore[method-assign]
                base.relations.fetch_active_rivals = wrapped_rivals  # type: ignore[method-assign]
                return base

        @entity()
        class Asset:
            serial: str = prop(identity=True)

        @entity()
        class Rack:
            code: str = ""

        @relation(type="MOUNTED_IN", from_types=["Asset"], to_types=["Rack"], cardinality="many_to_one")
        class MountedIn:
            pass

        with ontolite.open(InstrumentedStore(":memory:"), schema=Schema.from_models([Asset, Rack, MountedIn])) as kb:
            self.assertIsInstance(kb.store_ops, StoreOps)
            a = kb.insert.facts({"entities": [{"type": "Asset", "name": "Srv-1", "props": {"serial": "SN-01"}}]}).entities[0]
            a2 = kb.insert.facts({"entities": [{"type": "Asset", "name": "Renamed Server", "props": {"serial": "SN-01"}}]}).entities[0]
            self.assertEqual(a.id, a2.id)
            r1 = kb.entities.create("Rack-A", "Rack")
            r2 = kb.entities.create("Rack-B", "Rack")
            kb.relations.create(a.id, "MOUNTED_IN", r1.id)
            kb.relations.create(a.id, "MOUNTED_IN", r2.id)
            self.assertGreaterEqual(calls["identity"], 1)
            self.assertGreaterEqual(calls["rivals"], 1)

    def test_value_constraints_and_check_existing_data_on_schema_patch(self):
        @entity()
        class Control:
            code: str = prop(identity=True, pattern=r"^[A-Z]{2}-\d{3}$")
            tier: str = prop(enum=["tier1", "tier2", "tier3"], default="tier2")
            risk_score: int = prop(min=0, max=100, default=10)

        schema = Schema.from_models([Control])
        with ontolite.open(":memory:", schema=schema, schema_mode="strict") as kb:
            ok = kb.entities.create("IAM-1", "Control", props={"code": "AC-001", "tier": "tier1", "risk_score": 80})
            self.assertEqual(ok.props["risk_score"], 80)

            # Invalid enum, range, and pattern all rejected in strict mode.
            with self.assertRaises(ValidationError):
                kb.entities.create("BadEnum", "Control", props={"code": "AC-002", "tier": "tier99", "risk_score": 10})
            with self.assertRaises(ValidationError):
                kb.entities.create("BadRange", "Control", props={"code": "AC-003", "tier": "tier1", "risk_score": 150})
            with self.assertRaises(ValidationError):
                kb.entities.create("BadPattern", "Control", props={"code": "bad-code", "tier": "tier1", "risk_score": 10})

            # Constraints export natively to JSON Schema and round-trip losslessly!
            js = kb.schema.to_json_schema()
            ctrl_props = js["$defs"]["Control"]["properties"]
            self.assertEqual(ctrl_props["tier"]["enum"], ["tier1", "tier2", "tier3"])
            self.assertEqual(ctrl_props["risk_score"]["minimum"], 0)
            self.assertEqual(ctrl_props["risk_score"]["maximum"], 100)
            self.assertEqual(ctrl_props["code"]["pattern"], r"^[A-Z]{2}-\d{3}$")

            rebuilt = Schema.from_json_schema(json.loads(json.dumps(js)))
            self.assertEqual(rebuilt.entities[0]["constraints"]["risk_score"], {"min": 0, "max": 100})

            # Strengthening patch with check_existing_data=True fails & rolls back atomically (existing row has risk_score=80 > 50)!
            with self.assertRaises(ValidationError) as ctx:
                kb.schema.patch(
                    entities=[{"name": "Control", "constraints": {"risk_score": {"min": 0, "max": 50}}}],
                    check_existing_data=True,
                )
            self.assertEqual(ctx.exception.code, "existing_data_violation")
            # Rolled back: max is still 100!
            self.assertEqual(kb.catalog.prop_constraints("Control")["risk_score"]["max"], 100)

            # Conforming / weakening patch succeeds with check_existing_data=True!
            kb.schema.patch(
                entities=[
                    {
                        "name": "Control",
                        "props": {"owner_notes": "string"},
                        "constraints": {"risk_score": {"min": 0, "max": 90}},
                    }
                ],
                check_existing_data=True,
            )
            self.assertEqual(kb.catalog.prop_constraints("Control")["risk_score"]["max"], 90)
            self.assertIn("owner_notes", kb.catalog.entity_types["Control"].props)


class TestTieredSchemaMaintenance(unittest.TestCase):
    def test_tier0_deterministic_propose_patch_dry_run_and_apply(self):
        events = []
        with ontolite.open(":memory:", schema_mode="off") as kb:
            kb.on("schema.patched", lambda ev: events.append(ev))
            # Seed uncataloged entities + relations cleanly offline (zero LLM!).
            for i in range(4):
                v = kb.entities.create(
                    f"Vendor {i}",
                    "Vendor",
                    props={
                        "vendor_code": f"V-00{i}",
                        "region": "US" if i % 2 == 0 else "EU",
                        "spend": 1000 * (i + 1),
                    },
                )
                c = kb.entities.create(f"Contract {i}", "Contract", props={"contract_id": f"C-00{i}", "active": True})
                kb.relations.create(v.id, "SIGNED", c.id)

            proposal = kb.maintenance.propose_schema(min_nodes=3)
            self.assertIsInstance(proposal, SchemaPatchProposal)
            self.assertEqual(proposal.tier_used, "deterministic")
            self.assertEqual(proposal.classification, "weakening")
            self.assertFalse(proposal.is_empty)

            by_name = {spec["name"]: spec for spec in proposal.entities}
            self.assertIn("Vendor", by_name)
            self.assertIn("Contract", by_name)
            self.assertEqual(by_name["Vendor"]["identity_fields"], ["vendor_code"])
            self.assertEqual(by_name["Vendor"]["props"]["spend"], "integer")
            self.assertEqual(by_name["Vendor"]["constraints"]["region"], {"enum": ["EU", "US"]})
            self.assertEqual(by_name["Contract"]["identity_fields"], ["contract_id"])
            self.assertEqual(by_name["Contract"]["props"]["active"], "boolean")
            self.assertEqual([r["type"] for r in proposal.relations], ["SIGNED"])

            # Dry-run verifies against live data AND rolls back 100% of writes!
            preview = kb.schema.apply_proposal(proposal, dry_run=True)
            self.assertFalse(preview["applied"])
            self.assertTrue(preview["dry_run"])
            self.assertEqual(preview["classification"], "weakening")
            self.assertEqual(kb.catalog.entity_types, {})
            self.assertEqual(events, [])

            # Applying commits atomically, emits schema.patched, and logs an audit entry.
            applied = kb.schema.apply_proposal(proposal, dry_run=False)
            self.assertTrue(applied["applied"])
            self.assertIn("Vendor", kb.catalog.entity_types)
            self.assertEqual(kb.catalog.identity_fields("Vendor"), ["vendor_code"])
            self.assertIn("SIGNED", kb.catalog.relation_types)
            self.assertEqual(len(events), 1)
            audit_rows = kb.audit.list(stage="schema_evolution").items
            self.assertEqual(len(audit_rows), 1)
            self.assertEqual(audit_rows[0].verdict, "applied")

            # Re-running propose_patch immediately is a clean noop!
            noop = kb.schema.propose_patch(min_nodes=3)
            self.assertEqual(noop.classification, "noop")
            self.assertTrue(noop.is_empty)

            # Adding a newly recurring uncataloged field on an existing type yields a weakening proposal.
            for ent in kb.entities.of("Vendor").all():
                kb.entities.update(ent.id, props={"tier": "gold"})
            drift = kb.schema.propose_patch(min_nodes=3)
            self.assertEqual(drift.classification, "weakening")
            self.assertEqual(drift.entities, [{"name": "Vendor", "props": {"tier": "string"}}])

    def test_opt_in_llm_plain_language_proposal_and_strengthening_gate(self):
        class StubSchemaLLM:
            model = "stub-schema-v1"

            def generate(self, *, system: str, user: str, output: dict) -> dict:
                payload = json.loads(user)
                self.last_instruction = payload["instruction"]
                return {
                    "entities": [
                        {
                            "name": "Account",
                            "props": {"tier": "string", "seats": "integer"},
                            "required": ["tier"],
                            "constraints": {"seats": {"min": 1, "max": 500}},
                        }
                    ],
                    "reasons": ["Enforce required tier and seat bounds per user instruction"],
                }

        @entity()
        class Account:
            tier: str = ""
            seats: int = 10

        llm = StubSchemaLLM()
        with ontolite.open(":memory:", schema=Schema.from_models([Account]), llm=llm) as kb:
            kb.entities.create("Acme", "Account", props={"tier": "enterprise", "seats": 25})
            proposal = kb.schema.propose_patch(
                instruction="Make tier required and constrain seats between 1 and 500",
            )
            self.assertEqual(proposal.tier_used, "llm")
            self.assertEqual(proposal.model, "stub-schema-v1")
            self.assertEqual(proposal.classification, "strengthening")
            self.assertIn("tier required", llm.last_instruction)

            # Blocked by default because it is strengthening!
            with self.assertRaises(ValidationError) as ctx:
                kb.schema.apply_proposal(proposal, dry_run=False)
            self.assertEqual(ctx.exception.code, "strengthening_requires_approval")

            # Approved explicitly -> validates live data and applies cleanly!
            res = kb.schema.apply_proposal(proposal, dry_run=False, allow_strengthening=True)
            self.assertTrue(res["applied"])
            self.assertIn("tier", kb.catalog.entity_types["Account"].required)
            self.assertEqual(kb.catalog.prop_constraints("Account")["seats"], {"min": 1, "max": 500})

        # Without an LLM client, requesting use_llm/instruction fails clearly with missing_llm.
        with ontolite.open(":memory:") as no_llm_kb:
            with self.assertRaises(ValidationError) as ctx2:
                no_llm_kb.schema.propose_patch(instruction="Infer an ontology")
            self.assertEqual(ctx2.exception.code, "missing_llm")


class RecordHandlesTest(unittest.TestCase):
    def test_created_records_and_model_classes_replace_ids(self):
        @entity
        class Company:
            key: Annotated[str, prop(identity=True)]
            tier: str = "free"

        @entity
        class Contract:
            code: Annotated[str, prop(identity=True)]
            value_cents: int = 0

        @relation(from_=Contract, to=Company, cardinality="N:1")
        class FOR_COMPANY:
            pass

        schema = Schema.from_models(Company, Contract, FOR_COMPANY)
        with ontolite.open(":memory:", schema=schema) as kb:
            acme = kb.entities.create("Acme Corp", Company, props={"key": "ACME", "tier": "enterprise"})
            msa = kb.entities.create("MSA-2026", Contract, props={"code": "MSA-2026", "value_cents": 250_000})
            link = kb.relations.create(msa, FOR_COMPANY, acme, event_time="2026-01-15")

            self.assertEqual(kb.entities.get(acme).name, "Acme Corp")
            self.assertEqual(kb.entities.versions(acme)[0].id, acme.id)
            self.assertEqual(kb.relations.get(link).type, "FOR_COMPANY")
            self.assertEqual(kb.neighborhood(acme).entity.id, acme.id)

            contracts = kb.entities.of(Company).where(tier="enterprise").pivot(FOR_COMPANY, direction="in").all()
            self.assertEqual([item.id for item in contracts], [msa.id])
            linked = kb.entities.of(Contract).linked_to(FOR_COMPANY, acme).all()
            self.assertEqual([item.id for item in linked], [msa.id])

            note = kb.comments.add(acme, "signed", by="steward")
            self.assertEqual(kb.comments.list(acme).items[0].id, note.id)
            kb.comments.delete(note)
            self.assertEqual(kb.comments.list(acme).items, [])

            pref = kb.preferences.create(acme, "billing", "annual")
            self.assertEqual(kb.preferences.list(acme).items[0].id, pref.id)
            decision = kb.decisions.create("Renew MSA", actor=acme, outcome_entity=msa)
            self.assertEqual(kb.decisions.get(decision).actor, acme.id)
            self.assertEqual(kb.decisions.get(decision).outcome_entity, msa.id)

    def test_relation_side_names_and_model_instances(self):
        @entity
        class Company:
            key: Annotated[str, prop(identity=True)]
            tier: str = "free"

        @entity
        class Contract:
            code: Annotated[str, prop(identity=True)]
            value_cents: int = 0

        @relation(from_=Contract, to=Company, cardinality="N:1")
        class FOR_COMPANY:
            pass

        schema = Schema.from_models(Company, Contract, FOR_COMPANY)
        with ontolite.open(":memory:", schema=schema) as kb:
            stored = kb.catalog.relation_types["FOR_COMPANY"]
            self.assertEqual(stored.from_name, "company")
            self.assertEqual(stored.to_name, "contracts")

            acme = kb.entities.create(Company(name="Acme Corp", key="ACME", tier="enterprise"))
            self.assertEqual(acme.props["key"], "ACME")
            self.assertEqual(acme.props["tier"], "enterprise")
            beta = Company(key="BETA")
            named = kb.entities.create(beta)
            self.assertEqual(named.name, "BETA")
            self.assertEqual(kb.entities.create(beta).id, named.id)

            msa = kb.entities.create(Contract(name="MSA-2026", code="MSA-2026", value_cents=250_000))
            link = msa.link.company.set(acme, event_time="2026-01-15")
            self.assertEqual(link.type, "FOR_COMPANY")
            self.assertTrue(str(link.event_time).startswith("2026-01-15"))
            self.assertEqual(msa.link.company.get().id, acme.id)

            contracts = kb.entities.of(Company).where(tier="enterprise").link.contracts.all()
            self.assertEqual([item.id for item in contracts], [msa.id])
            self.assertEqual([item.id for item in acme.link.contracts.all()], [msa.id])

            other = kb.entities.create(Company(name="Other", key="OTHER"))
            msa.link.company.set(other)
            self.assertEqual(msa.link.company.get().id, other.id)
            self.assertEqual(acme.link.contracts.all(), [])

            with self.assertRaises(ValidationError) as ctx:
                msa.link.vendor
            self.assertEqual(ctx.exception.code, "unknown_link")

    def test_shared_default_link_name_asks_for_from_name_or_to_name(self):
        @entity
        class Company:
            key: str = ""

        @entity
        class Contract:
            code: str = ""

        @relation(from_=Contract, to=Company, cardinality="N:1")
        class ForCompany:
            pass

        @relation(from_=Contract, to=Company, cardinality="N:1")
        class Governs:
            pass

        with self.assertRaises(ValidationError) as ctx:
            Schema.from_models(Company, Contract, ForCompany, Governs)
        self.assertEqual(ctx.exception.code, "duplicate_link_name")
        message = str(ctx.exception)
        self.assertIn("Contract.company", message)
        self.assertIn("Company.contracts", message)
        self.assertIn("FOR_COMPANY", message)
        self.assertIn("GOVERNS", message)
        self.assertIn("from_name", message)
        self.assertIn("to_name", message)


if __name__ == "__main__":
    unittest.main()
