"""Tests for v0.3 ergonomics overhaul: GraphView, refs(Model) DSL, count_by/group_by, kb.at(), kb.branches, kb.export, and subcommand-first CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Optional

import ontolite
from ontolite import (
    Branch,
    BriefResult,
    EdgeHop,
    EntitySet,
    GraphView,
    RecallResult,
    Schema,
    TemporalKB,
    ValidationError,
    entity,
    hop,
    prop,
    refs,
    relation,
)
from ontolite.cli import main as cli_main
from ontolite.filters import props_match


@entity(description="Security control")
class Control:
    key: str = prop(identity=True)
    status: str = prop(default="active", index=True)
    risk_score: int = prop(default=10, index=True)
    summary: str = prop(default="")
    tags: list[str] = prop(default_factory=list, survivorship="union")


@entity(description="Control owner")
class Owner:
    email: str = prop(index=True)


@entity(description="Compliance requirement")
class Requirement:
    code: str = prop(identity=True)


@entity(description="Audit evidence")
class Evidence:
    sha256: str = prop(default="")


@relation(type="OWNED_BY", from_types=["Control"], to_types=["Owner"], cardinality="many_to_one")
class OwnedBy:
    pass


@relation(type="MAPS_TO", from_types=["Control"], to_types=["Requirement"], cardinality="many_to_many")
class MapsTo:
    pass


@relation(type="PROVES", from_types=["Evidence"], to_types=["Control"], cardinality="many_to_many")
class Proves:
    pass


class ControlDossier(GraphView):
    root: Control
    owner: Optional[Owner] = hop("OWNED_BY", direction="out")
    requirements: list[Requirement] = hop("MAPS_TO", direction="out")
    evidence: list[Evidence] = hop("PROVES", direction="in", include_edge_props=True)


SCHEMA = Schema.from_models([Control, Owner, Requirement, Evidence, OwnedBy, MapsTo, Proves])


def _seed_ledger(kb: ontolite.KB) -> dict[str, ontolite.Entity]:
    t0 = "2026-01-10T00:00:00Z"
    sec = kb.entities.create(Owner(name="Security Team", email="sec@acme.io"), event_time=t0)
    eng = kb.entities.create(Owner(name="Platform Eng", email="eng@acme.io"), event_time=t0)
    soc2 = kb.entities.create(Requirement(name="SOC2 CC6.1", code="CC6.1"), event_time=t0)
    iso = kb.entities.create(Requirement(name="ISO A.8.5", code="A.8.5"), event_time=t0)

    mfa = kb.entities.create(
        Control(
            name="MFA Everywhere",
            key="AC-001",
            status="active",
            risk_score=90,
            summary="Enforces WebAuthn Lead policy across prod",
            tags=["auth", "tier1"],
        ),
        event_time="2026-01-10T00:00:00Z",
    )
    sso = kb.entities.create(
        Control(
            name="SSO Gate",
            key="AC-002",
            status="waived",
            risk_score=40,
            summary="Legacy contractor exception",
            tags=["auth"],
        ),
        event_time="2026-01-10T00:00:00Z",
    )
    dev_ctl = kb.entities.create(
        Control(
            name="Dev Sandbox Rule",
            key="DEV-001",
            status="waived",
            risk_score=95,
            summary="Sandbox lead test",
            tags=["dev"],
        ),
        event_time="2026-01-10T00:00:00Z",
    )
    ev1 = kb.entities.create(Evidence(name="Okta Export Q1", sha256="abc123"), event_time=t0)

    kb.relations.create(mfa.id, "OWNED_BY", sec.id, event_time="2026-01-15T00:00:00Z")
    kb.relations.create(sso.id, "OWNED_BY", eng.id, event_time="2026-01-15T00:00:00Z")
    kb.relations.create(mfa.id, "MAPS_TO", soc2.id, event_time="2026-01-15T00:00:00Z")
    kb.relations.create(mfa.id, "MAPS_TO", iso.id, event_time="2026-01-15T00:00:00Z")
    kb.relations.create(
        ev1.id,
        "PROVES",
        mfa.id,
        props={"coverage": "full", "quarter": "Q1"},
        event_time="2026-01-20T00:00:00Z",
    )
    return {"sec": sec, "eng": eng, "soc2": soc2, "iso": iso, "mfa": mfa, "sso": sso, "dev": dev_ctl, "ev1": ev1}


class TestErgonomicsAndViews(unittest.TestCase):
    def test_refs_boolean_dsl_order_and_substring_filters(self) -> None:
        with ontolite.open(":memory:", schema=SCHEMA) as kb:
            _seed_ledger(kb)
            c = refs(Control)

            # Invalid property raises AttributeError immediately
            with self.assertRaises(AttributeError):
                _ = c.nonexistent_field

            # Complex boolean OR + NOT + prefix + typed order_by
            expr = ((c.status == "waived") | (c.risk_score >= 80)) & ~c.key.prefix("DEV-")
            qs = kb.entities.of(Control).where(expr).order_by(c.risk_score.desc())
            self.assertIsInstance(qs, EntitySet)
            items = qs.all()
            self.assertEqual([e.props["key"] for e in items], ["AC-001", "AC-002"])

            # Verify JSON AST & Python props_match parity
            spec = qs.to_spec()
            self.assertEqual(spec["op"], "order")
            self.assertTrue(props_match(items[0].props, expr))
            self.assertFalse(props_match({"key": "DEV-001", "status": "waived", "risk_score": 95}, expr))

            # substring (case-sensitive) and icontains (case-insensitive) + array contains
            self.assertEqual(
                [e.props["key"] for e in kb.entities.of(Control).where(c.summary.substring("Lead")).all()],
                ["AC-001"],
            )
            self.assertEqual(
                sorted(e.props["key"] for e in kb.entities.of(Control).where(c.summary.icontains("lead")).all()),
                ["AC-001", "DEV-001"],
            )
            self.assertEqual(
                [e.props["key"] for e in kb.entities.of(Control).where(c.tags.contains("tier1")).all()],
                ["AC-001"],
            )

    def test_graph_view_and_inline_include_rollup(self) -> None:
        with ontolite.open(":memory:", schema=SCHEMA) as kb:
            seeded = _seed_ledger(kb)
            q = refs(ControlDossier)

            # Both q.root.status and q.status work seamlessly on refs(GraphView)
            dossiers = (
                kb.views.of(ControlDossier)
                .where(q.root.status == "active")
                .order_by(q.risk_score.desc())
                .all()
            )
            self.assertEqual(len(dossiers), 1)
            d = dossiers[0]
            self.assertIsInstance(d, ControlDossier)
            self.assertEqual(d.root.id, seeded["mfa"].id)
            self.assertIsNotNone(d.owner)
            self.assertEqual(d.owner.id, seeded["sec"].id)
            self.assertEqual(sorted(r.props["code"] for r in d.requirements), ["A.8.5", "CC6.1"])
            self.assertEqual(len(d.evidence), 1)
            self.assertIsInstance(d.evidence[0], EdgeHop)
            self.assertEqual(d.evidence[0].entity.id, seeded["ev1"].id)
            self.assertEqual(d.evidence[0].props["coverage"], "full")

            # Direct single lookup by ID
            one = kb.views.get(ControlDossier, seeded["sso"].id)
            self.assertIsNotNone(one)
            self.assertEqual(one.owner.id, seeded["eng"].id)
            self.assertEqual(one.requirements, [])

            # Inline EntitySet.include() + EntitySet.rollup() (zero mutation to SQLite)
            inline = (
                kb.entities.of(Control)
                .where(status="active")
                .include("owner", "OWNED_BY", direction="out", many=False)
                .rollup("req_count", "MAPS_TO", direction="out", agg="count")
                .all()
            )
            self.assertEqual(inline[0].props["owner"].id, seeded["sec"].id)
            self.assertEqual(inline[0].props["req_count"], 2)
            # Stored row remains unmodified
            stored = kb.entities.get(seeded["mfa"].id)
            self.assertNotIn("owner", stored.props)
            self.assertNotIn("req_count", stored.props)

    def test_count_by_and_group_by(self) -> None:
        with ontolite.open(":memory:", schema=SCHEMA) as kb:
            _seed_ledger(kb)
            counts = kb.entities.of(Control).count_by("status")
            self.assertEqual(counts, {"active": 1, "waived": 2})

            grouped = kb.entities.of(Control).group_by(
                "status",
                agg={"count": "*", "total_risk": ("sum", "risk_score"), "max_risk": ("max", "risk_score")},
            )
            by_status = {row["status"]: row for row in grouped}
            self.assertEqual(by_status["active"]["count"], 1)
            self.assertEqual(by_status["active"]["total_risk"], 90)
            self.assertEqual(by_status["waived"]["count"], 2)
            self.assertEqual(by_status["waived"]["total_risk"], 135)
            self.assertEqual(by_status["waived"]["max_risk"], 95)

            # Empty set returns cleanly
            empty_counts = kb.entities.of(Control).where(status="retired").count_by("status")
            self.assertEqual(empty_counts, {})

    def test_temporal_kb_at_view_and_readonly_guard(self) -> None:
        with ontolite.open(":memory:", schema=SCHEMA, contradiction="supersede") as kb:
            seeded = _seed_ledger(kb)
            # In Q2, MFA changes status to "waived" and ownership moves from Security Team -> Platform Eng
            kb.entities.update(
                seeded["mfa"].id,
                props={"status": "waived", "risk_score": 25},
                event_time="2026-04-01T00:00:00Z",
            )
            kb.relations.create(
                seeded["mfa"].id,
                "OWNED_BY",
                seeded["eng"].id,
                event_time="2026-04-01T00:00:00Z",
            )

            # Scoped Q1 view sees old status AND old owner across entities, relations, views, and neighborhood
            q1 = kb.at(as_of="2026-02-01T00:00:00Z")
            self.assertIsInstance(q1, TemporalKB)
            self.assertEqual(q1.entities.get(seeded["mfa"].id).props["status"], "active")
            hood = q1.neighborhood(seeded["mfa"].id)
            owned_targets = [r.to_entity for r in hood.outgoing if r.type == "OWNED_BY"]
            self.assertEqual(owned_targets, [seeded["sec"].id])

            q1_dossier = q1.views.get(ControlDossier, seeded["mfa"].id)
            self.assertEqual(q1_dossier.root.props["status"], "active")
            self.assertEqual(q1_dossier.owner.id, seeded["sec"].id)

            # Current KB sees Q2 state
            now_dossier = kb.views.get(ControlDossier, seeded["mfa"].id)
            self.assertEqual(now_dossier.root.props["status"], "waived")
            self.assertEqual(now_dossier.owner.id, seeded["eng"].id)

            # Read-only enforcement on TemporalKB
            with self.assertRaises(ValidationError) as ctx:
                q1.entities.create("Nope", "Control")
            self.assertEqual(ctx.exception.code, "read_only")
            with self.assertRaises(ValidationError):
                q1.remember("nope")

    def test_fluent_branches_export_history_schema_and_typed_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "main.db"
            branch_path = Path(tmp) / "staging.db"
            wiki_dir = Path(tmp) / "vault"
            mmd_path = Path(tmp) / "graph.mmd"
            dot_path = Path(tmp) / "graph.dot"
            html_path = Path(tmp) / "graph.html"
            snap_path = Path(tmp) / "snap.json"

            with ontolite.open(base_path, schema=SCHEMA) as kb:
                seeded = _seed_ledger(kb)
                kb.entities.pin(seeded["mfa"].id, "status", by="steward:maya")
                kb.entities.update(seeded["mfa"].id, props={"risk_score": 85})

                # Unified .history() on both entities and relations
                self.assertGreaterEqual(len(kb.entities.history(seeded["mfa"].id)), 2)
                rels = kb.relations.list(from_entity=seeded["mfa"].id, type="OWNED_BY").items
                self.assertEqual(len(kb.relations.history(rels[0].id)), 1)

                # Fluent Branch handle via kb.branches.create(...)
                with kb.branches.create("agent-q3", path=branch_path) as br:
                    self.assertIsInstance(br, Branch)
                    br.entities.create(Control(name="Audit Logging", key="AU-001", status="active", risk_score=30))
                    br.entities.update(seeded["mfa"].id, props={"status": "retired"}, override_pins=True)
                    diff = br.diff()
                    self.assertEqual(len(diff.entities_created), 1)
                    self.assertEqual(len(diff.conflicts), 1)
                    self.assertEqual(diff.conflicts[0].kind, "pinned_field")
                    res = br.promote(on_conflict="respect_locks", actor="steward:maya")
                    self.assertTrue(res.applied)
                    self.assertEqual(res.entities_created, 1)
                    self.assertEqual(len(res.skipped_locks), 1)
                    br.discard()
                self.assertFalse(branch_path.exists())
                # Main received new entity while pinned field stayed locked
                self.assertIsNotNone(kb.entities.get("control:audit-logging"))
                self.assertEqual(kb.entities.get(seeded["mfa"].id).props["status"], "active")

                # Unified kb.export resource
                wiki_res = kb.export.wiki(wiki_dir, body_prop="summary")
                self.assertGreater(wiki_res["entities_exported"], 0)
                kb.export.graph(mmd_path, format="mermaid")
                kb.export.graph(dot_path, format="dot")
                kb.export.graph(html_path, format="html")
                self.assertIn("flowchart", mmd_path.read_text(encoding="utf-8"))
                self.assertIn("digraph", dot_path.read_text(encoding="utf-8"))
                self.assertIn("<html", html_path.read_text(encoding="utf-8").lower())
                snap = kb.export.snapshot()
                self.assertEqual(snap["format_version"], 1)

                # Unified kb.schema.propose() & kb.schema.apply()
                proposal = kb.schema.propose(min_nodes=1)
                preview = kb.schema.apply(proposal, dry_run=True)
                self.assertTrue(preview["dry_run"])

                # Typed BriefResult & RecallResult with BOTH attribute & dict-key compatibility
                brief = kb.brief("MFA", detail="compact", max_tokens=500, grounding=True)
                self.assertIsInstance(brief, BriefResult)
                self.assertEqual(brief.detail, "compact")
                self.assertEqual(brief["detail"], "compact")

                rec = kb.recall("Who owns MFA Everywhere?", detail="summary", max_tokens=800, grounding=True)
                self.assertIsInstance(rec, RecallResult)
                self.assertEqual(rec.detail, "summary")
                self.assertEqual(rec["detail"], "summary")
                self.assertIn("Ontology grounding", rec.context)

                ret = kb.retrieve("MFA", detail="full", max_tokens=1000, grounding=True)
                self.assertIn("Ontology grounding", ret.context)

            # Subcommand-first CLI: ontolite export graph|wiki|snapshot & ontolite branch create|diff|promote
            cli_mmd = Path(tmp) / "cli.mmd"
            cli_wiki = Path(tmp) / "cli_vault"
            cli_br = Path(tmp) / "cli_branch.db"

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(["export", "graph", str(base_path), str(cli_mmd), "--format", "mermaid"]), 0)
            self.assertIn("flowchart", cli_mmd.read_text(encoding="utf-8"))

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(["export", "wiki", str(base_path), str(cli_wiki)]), 0)
            self.assertTrue((cli_wiki / "index.md").exists())

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(["export", "snapshot", str(base_path), str(snap_path)]), 0)
            self.assertEqual(json.loads(snap_path.read_text(encoding="utf-8"))["format_version"], 1)

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(["branch", "create", str(base_path), str(cli_br), "--name", "cli-test"]), 0)
            self.assertTrue(cli_br.exists())

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(["branch", "diff", str(base_path), str(cli_br)]), 0)
            diff_json = json.loads(buf.getvalue())
            self.assertEqual(diff_json["branch_name"], "cli-test")

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli_main(["branch", "promote", str(base_path), str(cli_br), "--dry-run"]), 0)
            prom_json = json.loads(buf.getvalue())
            self.assertTrue(prom_json["dry_run"])


if __name__ == "__main__":
    unittest.main()
