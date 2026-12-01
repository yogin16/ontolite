"""Tests for opinionated Schema, Operations, and Maintenance SDK primitives."""

from __future__ import annotations

import datetime
import enum
import tempfile
import unittest
import uuid
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Annotated, Literal, get_args

import ontolite
from ontolite import Schema, ValidationError, entity, indexed, link, prop, relation, source_priority
from tests._helpers import Clock


_PYDANTIC_LADDER = source_priority("cco", "crm_sync")


class _PriorityEnum(enum.IntEnum):
    LOW = 1
    HIGH = 2


@dataclass
@entity()
class _PlainAnnotatedModel:
    key: Annotated[str, prop(index=True)]
    health: Annotated[Literal["green", "red"], prop(index=True, survivorship=_PYDANTIC_LADDER)] = "green"
    score_tier: Literal[1, 2, 3] = 1
    priority: _PriorityEnum = _PriorityEnum.LOW
    external_uuid: uuid.UUID = dc_field(default_factory=uuid.uuid4)
    cutoff_time: datetime.time = datetime.time(9, 0)
    handles: Annotated[list[str], prop(survivorship="union")] = dc_field(default_factory=list)


class OpinionsPrimitivesTest(unittest.TestCase):
    def test_schema_lint_detects_unnormalized_ref_unbounded_singular_and_missing_survivorship(self) -> None:
        @entity(index=["framework_ref"])
        class BadControl:
            framework_ref: indexed(str)
            reviewed_by: str = ""
            status: str = "passing"

        @entity()
        class BadOwner:
            active: bool = True

        @relation(from_types=["BadOwner"], to_types=["BadControl"])
        class Owns:
            """Missing to_max=1 cap."""

        schema = Schema.from_models([BadControl, BadOwner, Owns])
        with ontolite.open(":memory:", schema=schema, schema_mode="strict") as kb:
            kb.entities.create(
                "MFA",
                "BadControl",
                id="badcontrol:c1",
                props={"framework_ref": "CC6.1", "status": "passing"},
                source="scanner",
            )
            kb.entities.update(
                "badcontrol:c1",
                props={"status": "failing"},
                source="auditor",
            )
            lints = kb.schema.lint()
            codes = {(l.code, l.id) for l in lints}
            self.assertIn(("potential_unnormalized_ref", "BadControl.framework_ref"), codes)
            self.assertIn(("potential_unnormalized_ref", "BadControl.reviewed_by"), codes)
            self.assertIn(("unbounded_singular_relation", "OWNS"), codes)
            self.assertIn(("multi_source_no_survivorship", "BadControl"), codes)

    def test_neighborhood_returns_bitemporal_center_edges_and_neighbors(self) -> None:
        clock = Clock("2026-03-15T10:00:00Z")
        with ontolite.open(":memory:", contradiction="supersede", clock=clock) as kb:
            kb.entities.create("Control 1", "Control", id="control:c1", props={"status": "passing"})
            kb.entities.create("Owner A", "Owner", id="owner:a", props={"active": True})
            kb.entities.create("Req 1", "Requirement", id="requirement:r1", props={"code": "CC6.1"})
            kb.relations.create("owner:a", "OWNS", "control:c1", event_time="2026-03-01T00:00:00Z")
            kb.relations.create("control:c1", "MAPS_TO", "requirement:r1", event_time="2026-03-01T00:00:00Z")

            t1 = "2026-03-31T23:00:00Z"
            clock.value = "2026-04-10T12:00:00Z"
            kb.entities.create("Finding 1", "Finding", id="finding:f1", event_time="2026-03-25T00:00:00Z")
            kb.relations.create("finding:f1", "AFFECTS", "control:c1", event_time="2026-03-25T00:00:00Z")
            kb.entities.update("control:c1", props={"status": "failing"}, event_time="2026-03-25T00:00:00Z")

            hood_at_close = kb.neighborhood("control:c1", as_of="2026-03-31T23:59:59Z", known_at=t1)
            self.assertIsNotNone(hood_at_close.entity)
            self.assertEqual(hood_at_close.entity.props["status"], "passing")
            self.assertEqual([r.type for r in hood_at_close.incoming], ["OWNS"])
            self.assertEqual([r.type for r in hood_at_close.outgoing], ["MAPS_TO"])
            self.assertEqual(set(hood_at_close.neighbors.keys()), {"owner:a", "requirement:r1"})

            hood_restated = kb.neighborhood("control:c1", as_of="2026-03-31T23:59:59Z", known_at="2026-04-10T18:00:00Z")
            self.assertEqual(hood_restated.entity.props["status"], "failing")
            self.assertEqual({r.type for r in hood_restated.incoming}, {"OWNS", "AFFECTS"})
            self.assertIn("finding:f1", hood_restated.neighbors)

    def test_checkpoint_records_meta_diff_and_backup_snapshot(self) -> None:
        clock = Clock("2026-03-31T18:00:00Z")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            snap1 = Path(tmp) / "q1.sqlite"
            snap2 = Path(tmp) / "q2.sqlite"
            with ontolite.open(db_path, clock=clock) as kb:
                kb.entities.create("Alpha", "Account", id="account:alpha")
                c1 = kb.checkpoint("q1", snapshot_path=snap1)
                self.assertEqual(c1.name, "q1")
                self.assertEqual(c1.diff.entities_created, ["account:alpha"])
                self.assertTrue(Path(c1.snapshot_path).exists())
                self.assertEqual(kb.meta.get("checkpoint:q1"), "2026-03-31T18:00:00Z")

                clock.value = "2026-06-30T18:00:00Z"
                kb.entities.create("Beta", "Account", id="account:beta")
                c2 = kb.checkpoint("q2", prev_name="q1", snapshot_path=snap2)
                self.assertEqual(c2.previous_at, "2026-03-31T18:00:00Z")
                self.assertEqual(c2.diff.entities_created, ["account:beta"])
                self.assertTrue(Path(c2.snapshot_path).exists())

    def test_maintenance_expire_overdue_orphans_and_conflict_digest(self) -> None:
        @entity(
            index=["status", "valid_until"],
            survivorship={
                "status": {"strategy": "source_priority", "priority": ["sla_policy", "auditor", "scanner"]},
            },
        )
        class Artifact:
            status: indexed(str)
            valid_until: indexed(str)
            sha256: str = ""

        @entity(index=["status", "expires_at"])
        class Waiver:
            status: indexed(str)
            expires_at: indexed(str)

        @entity(index=["status", "due_date", "severity"])
        class Issue:
            status: indexed(str)
            due_date: indexed(str)
            severity: indexed(str)

        @entity(index=["status"])
        class Item:
            status: indexed(str)

        @entity(index=["active"])
        class Actor:
            active: bool = True

        @relation(from_types=["Waiver"], to_types=["Item"])
        class Waives:
            pass

        @relation(from_types=["Actor"], to_types=["Item"], to_max=1)
        class Owns:
            pass

        schema = Schema.from_models([Artifact, Waiver, Issue, Item, Actor, Waives, Owns])
        clock = Clock("2026-03-01T00:00:00Z")
        with ontolite.open(":memory:", schema=schema, schema_mode="strict", contradiction="supersede", clock=clock) as kb:
            kb.entities.create("Item 1", "Item", id="item:i1", props={"status": "waived"})
            kb.entities.pin("item:i1", ["status"], by="actor:cco")
            kb.entities.create("Item 2", "Item", id="item:i2", props={"status": "passing"})
            kb.entities.create("Actor Off", "Actor", id="actor:off", props={"active": False})
            kb.relations.create("actor:off", "OWNS", "item:i1")

            # Generate a pin conflict so conflict_digest sees it.
            kb.entities.update("item:i1", props={"status": "failing"}, source="scanner")

            kb.entities.create("Waiver 1", "Waiver", id="waiver:w1", props={"status": "approved", "expires_at": "2026-04-01T00:00:00Z"})
            kb.relations.create("waiver:w1", "WAIVES", "item:i1")

            kb.entities.create(
                "Art 1",
                "Artifact",
                id="artifact:a1",
                props={"status": "accepted", "valid_until": "2026-04-01T00:00:00Z", "sha256": "abc123"},
                source="auditor",
            )
            kb.entities.pin("artifact:a1", ["status", "sha256"], by="actor:cco")

            kb.entities.create("Low Issue", "Issue", id="issue:low", props={"status": "open", "due_date": "2026-03-10T00:00:00Z", "severity": "low"})
            kb.entities.create("Crit Issue", "Issue", id="issue:crit", props={"status": "open", "due_date": "2026-03-20T00:00:00Z", "severity": "critical"})

            clock.value = "2026-05-01T00:00:00Z"

            # 1) Expire dry-run + apply for waivers (retire edge + auto-unpin related item).
            w_preview = kb.maintenance.expire(
                "Waiver",
                active_statuses={"approved"},
                retire_relations=["WAIVES"],
                unpin_related={"WAIVES": ["status"]},
                dry_run=True,
            )
            self.assertEqual([i.entity_id for i in w_preview.items], ["waiver:w1"])
            self.assertEqual(w_preview.items[0].unpinned_related, {"item:i1": ["status"]})
            self.assertIn("status", kb.entities.get("item:i1").pinned_props)  # untouched in dry_run

            kb.maintenance.expire(
                "Waiver",
                active_statuses={"approved"},
                retire_relations=["WAIVES"],
                unpin_related={"WAIVES": ["status"]},
                dry_run=False,
            )
            self.assertEqual(kb.entities.get("waiver:w1").props["status"], "expired")
            self.assertNotIn("status", kb.entities.get("item:i1").pinned_props)
            self.assertEqual(kb.relations.list(from_entity="waiver:w1", type="WAIVES").items, [])

            # 2) Expire artifact status while keeping sha256 pinned forever.
            kb.maintenance.expire(
                "Artifact",
                date_field="valid_until",
                expired_status="stale",
                source="sla_policy",
                unpin_fields=["status"],
                dry_run=False,
            )
            art = kb.entities.get("artifact:a1")
            self.assertEqual(art.props["status"], "stale")
            self.assertEqual(list(art.pinned_props.keys()), ["sha256"])

            # 3) Overdue sorted by severity rank (critical before low despite later due date).
            overdue = kb.maintenance.overdue("Issue", active_statuses={"open"}, severity_field="severity")
            self.assertEqual([e.id for e in overdue], ["issue:crit", "issue:low"])

            # 4) Orphans detects both unlinked (item:i2) and inactive-linked (item:i1).
            orph = kb.maintenance.orphans("Item", relation_type="OWNS", direction="incoming", actor_active_field="active")
            self.assertEqual(orph.unlinked, ["item:i2"])
            self.assertEqual(orph.inactive_linked, ["item:i1"])

            # 5) Conflict digest surfaces the earlier pin conflict.
            digest = kb.maintenance.conflict_digest()
            self.assertTrue(any(entry.verdict == "pinned_kept" and entry.target_id == "item:i1" for entry in digest))

    def test_field_level_prop_source_priority_and_union_list_ergonomics(self) -> None:
        from dataclasses import dataclass

        ladder = source_priority("cco", "auditor", "scanner")
        self.assertEqual(ladder, {"strategy": "source_priority", "priority": ["cco", "auditor", "scanner"]})

        with self.assertRaises(ValidationError):
            source_priority()
        with self.assertRaises(ValidationError):
            prop(default="x", default_factory=list)
        with self.assertRaises(ValidationError):
            prop(survivorship="not_a_strategy")

        @entity(survivorship={"*": "last_write"})
        class Account:
            key: str = prop(index=True)
            health: str = prop(index=True, survivorship=ladder)
            notes: str = prop(default="", survivorship="longest")
            handles: list[str] = prop(default_factory=list, survivorship="union")

        @dataclass
        @entity()
        class DcItem:
            code: str = prop(index=True)
            label: str = prop(default="", survivorship="longest")

        schema = Schema.from_models([Account, DcItem])
        by_name = {item["name"]: item for item in schema.entities}
        acc_spec = by_name["Account"]
        self.assertEqual(acc_spec["props"], {"key": "string", "health": "string", "notes": "string", "handles": "list"})
        self.assertEqual(acc_spec["required"], ["key", "health"])
        self.assertEqual(acc_spec["index"], ["key", "health"])
        self.assertEqual(acc_spec["survivorship"]["health"], ladder)
        self.assertEqual(acc_spec["survivorship"]["notes"], "longest")
        self.assertEqual(acc_spec["survivorship"]["handles"], "union")
        self.assertEqual(acc_spec["survivorship"]["*"], "last_write")

        dc_spec = by_name["DcItem"]
        self.assertEqual(dc_spec["required"], ["code"])
        self.assertEqual(dc_spec["index"], ["code"])
        self.assertEqual(dc_spec["survivorship"]["label"], "longest")

        # Indexing a list property is rejected cleanly.
        class BadIndexedList:
            tags: list[str] = prop(default_factory=list, index=True, survivorship="union")

        with self.assertRaises(ValidationError):
            Schema.from_models([BadIndexedList])

        # End-to-end runtime verification of survivorship + list validation under strict schema.
        with ontolite.open(":memory:", schema=schema, schema_mode="strict") as kb:
            kb.entities.create(
                "Acme",
                "Account",
                id="account:acme",
                props={"key": "ACC-1", "health": "red", "notes": "Detailed CCO review note", "handles": ["@acme"]},
                source="cco",
            )
            res = kb.entities.update(
                "account:acme",
                props={"health": "green", "notes": "Short", "handles": ["@acme_dev"]},
                source="scanner",
            )
            self.assertEqual(res.props["health"], "red")
            self.assertEqual(res.props["notes"], "Detailed CCO review note")
            self.assertEqual(res.props["handles"], ["@acme", "@acme_dev"])

            with self.assertRaises(ValidationError):
                kb.entities.update("account:acme", props={"handles": "not-a-list"}, source="cco")

    def test_pydantic_v2_duck_typing_annotated_prop_metadata_and_inheritance(self) -> None:
        ladder = _PYDANTIC_LADDER

        class _FakeConstraint:
            """Stand-in for annotated-types / Pydantic FieldInfo metadata like Gt(0) or Pattern."""

            def __init__(self, rule: str):
                self.rule = rule

        class _FakeFieldInfo:
            """Pydantic v2 FieldInfo shape: stripped `annotation`, `metadata`, `json_schema_extra`, `is_required()`."""

            def __init__(
                self,
                annotation,
                *,
                required: bool = True,
                metadata: list | None = None,
                json_schema_extra=None,
            ):
                self.annotation = annotation
                self._required = required
                self.metadata = list(metadata or [])
                self.json_schema_extra = json_schema_extra

            def is_required(self) -> bool:
                return self._required

        # Pydantic v2 BaseModel duck-typing (2.0-2.10 `model_fields` + 2.11+ `__pydantic_fields__`).
        @entity()
        class Team:
            key: str = prop(index=True)

        class _MixinBase:
            """Non-entity Pydantic mixin (NOT passed to Schema.from_models) whose fields copy onto subclasses."""

            __pydantic_fields__ = {
                "key": _FakeFieldInfo(
                    str,
                    required=True,
                    metadata=[prop(index=True), _FakeConstraint("pattern=^ACC-")],
                ),
            }

        @entity(aliases=["acct"])
        class PydanticAsset(_MixinBase):
            __pydantic_fields__ = {
                **_MixinBase.__pydantic_fields__,
                "health": _FakeFieldInfo(
                    Literal["green", "red"],
                    required=False,
                    metadata=[prop(index=True, survivorship=ladder)],
                ),
                "owner": _FakeFieldInfo(
                    Team,
                    required=True,
                    metadata=[get_args(link(Team, type="OWNED_BY"))[1]],
                ),
                "code": _FakeFieldInfo(
                    str,
                    required=True,
                    metadata=[get_args(indexed(str))[1]],
                ),
                "handles": _FakeFieldInfo(
                    list[str],
                    required=False,
                    metadata=[prop(survivorship="union")],
                ),
                "notes": _FakeFieldInfo(
                    str,
                    required=False,
                    json_schema_extra={"survivorship": "longest"},
                ),
                "callable_extra": _FakeFieldInfo(
                    str,
                    required=False,
                    json_schema_extra=lambda schema: schema.update({"title": "ok"}),
                ),
            }

        @entity()
        class PydanticSubAsset(PydanticAsset):
            # Overrides only `notes` in __annotations__; inherits `owner` & `key` from PydanticAsset without duplicating OWNED_BY.
            notes: str
            hostname: str
            __pydantic_fields__ = {
                **PydanticAsset.__pydantic_fields__,
                "notes": _FakeFieldInfo(str, required=False, metadata=[prop(survivorship="first_write")]),
                "hostname": _FakeFieldInfo(str, required=True, metadata=[prop(index=True)]),
            }

        schema = Schema.from_models([_PlainAnnotatedModel, Team, PydanticAsset, PydanticSubAsset])
        by_name = {item["name"]: item for item in schema.entities}

        plain_spec = by_name["_PlainAnnotatedModel"]
        self.assertEqual(
            plain_spec["props"],
            {
                "key": "string",
                "health": "string",
                "score_tier": "integer",
                "priority": "integer",
                "external_uuid": "string",
                "cutoff_time": "string",
                "handles": "list",
            },
        )
        self.assertEqual(plain_spec["required"], ["key"])
        self.assertEqual(plain_spec["index"], ["key", "health"])
        self.assertEqual(plain_spec["survivorship"]["health"], ladder)
        self.assertEqual(plain_spec["survivorship"]["handles"], "union")

        asset_spec = by_name["PydanticAsset"]
        self.assertEqual(asset_spec["aliases"], ["acct"])
        self.assertEqual(
            asset_spec["props"],
            {
                "key": "string",
                "health": "string",
                "code": "string",
                "handles": "list",
                "notes": "string",
                "callable_extra": "string",
            },
        )
        self.assertEqual(asset_spec["required"], ["key", "code"])
        self.assertEqual(asset_spec["index"], ["key", "health", "code"])
        self.assertEqual(asset_spec["survivorship"]["health"], ladder)
        self.assertEqual(asset_spec["survivorship"]["handles"], "union")
        self.assertEqual(asset_spec["survivorship"]["notes"], "longest")

        sub_spec = by_name["PydanticSubAsset"]
        self.assertEqual(sub_spec["parent"], "PydanticAsset")
        self.assertEqual(sub_spec["props"], {"notes": "string", "hostname": "string"})
        self.assertEqual(sub_spec["required"], ["hostname"])
        self.assertEqual(sub_spec["index"], ["hostname"])
        self.assertEqual(sub_spec["survivorship"]["notes"], "first_write")

        owned_by = [rel for rel in schema.relations if rel["type"] == "OWNED_BY"]
        self.assertEqual(len(owned_by), 1)
        self.assertEqual(owned_by[0]["from_types"], ["PydanticAsset"])
        self.assertEqual(owned_by[0]["to_types"], ["Team"])
        self.assertEqual(owned_by[0]["from_max"], 1)


if __name__ == "__main__":
    unittest.main()
