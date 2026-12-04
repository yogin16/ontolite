"""Tests for OntoLite v0.3.0 features: scenarios/branching, Markdown wiki export,
progressive disclosure (L0/L1/L2), zero-LLM ontology grounding, derived rollups, and Mermaid/DOT export."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import ontolite
from ontolite import ConflictError, Schema, ValidationError, entity, entity_id, indexed, relation
from ontolite.cli import main as cli_main
from ontolite.tools import handle as mcp_handle
from ontolite.viz import extract_graph, render_dot, render_mermaid


@entity
class Company:
    """An organization in the graph."""

    name: str
    ticker: indexed(str) = ""
    summary: str = ""
    tier: str = "standard"


@entity
class Person:
    """An individual linked to a company."""

    name: str
    role: str = ""
    bio: str = ""


@relation(from_=Person, to=Company, cardinality="N:1")
class WorksAt:
    """Employment relationship between a person and a company."""


def _build_demo_kb(path: str | Path) -> ontolite.KB:
    kb = ontolite.open(path, schema=Schema.from_models(Company, Person, WorksAt))
    acme = kb.entities.create("Acme Corp", "Company", props={"ticker": "ACME", "summary": "Cloud widgets", "tier": "gold"})
    kb.entities.create("Beta Labs", "Company", props={"ticker": "BETA", "summary": "AI sensors", "tier": "silver"})
    ada = kb.entities.create("Ada Lovelace", "Person", props={"role": "CTO", "bio": "First programmer"})
    grace = kb.entities.create("Grace Hopper", "Person", props={"role": "VP Eng", "bio": "Built COBOL"})
    kb.relations.create(ada.id, "WORKS_AT", acme.id, event_time="2024-01-15T00:00:00Z", props={"since": "2024"})
    kb.relations.create(grace.id, "WORKS_AT", acme.id, event_time="2024-03-01T00:00:00Z", props={"since": "2024"})
    kb.comments.add(acme.id, "Primary enterprise design partner.", by="alice")
    kb.decisions.create("Use SQLite WAL", summary="WAL mode", rationale="Concurrent readers")
    kb.preferences.create(ada.id, "style", "pure-stdlib")
    return kb


class ScenarioAndBranchingTest(unittest.TestCase):
    def test_scenario_isolates_mutations_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "main.db"
            kb = _build_demo_kb(db_path)
            try:
                acme_id = entity_id("Company", "Acme Corp")
                gamma_id = entity_id("Company", "Gamma Inc")
                scenario_dir: Path | None = None
                with kb.scenario("pricing-what-if") as sim:
                    scenario_dir = Path(sim.db.path).parent
                    self.assertTrue(scenario_dir.exists())
                    sim.entities.create("Gamma Inc", "Company", props={"ticker": "GAMA", "tier": "platinum"})
                    sim.entities.update(acme_id, props={"tier": "platinum"})
                    self.assertIsNotNone(sim.entities.get(gamma_id))
                    self.assertEqual(sim.entities.get(acme_id).props["tier"], "platinum")

                assert scenario_dir is not None
                self.assertFalse(scenario_dir.exists())
                self.assertIsNone(kb.entities.get(gamma_id))
                self.assertEqual(kb.entities.get(acme_id).props["tier"], "gold")
            finally:
                kb.close()

    def test_branch_diff_dry_run_and_clean_promote(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "main.db"
            branch_path = Path(tmp) / "staging.db"
            kb = _build_demo_kb(db_path)
            try:
                ada_id = entity_id("Person", "Ada Lovelace")
                nova_id = entity_id("Company", "Nova Bio")
                bkb = kb.branch("ingest-q2", path=branch_path)
                try:
                    nova = bkb.entities.create("Nova Bio", "Company", props={"ticker": "NOVA", "summary": "Genomics"})
                    bkb.entities.update(ada_id, props={"role": "Chief Architect"})
                    bkb.relations.create(ada_id, "WORKS_AT", nova.id, props={"since": "2025"})
                finally:
                    bkb.close()

                diff = kb.diff_branch(branch_path)
                self.assertEqual(diff.branch_name, "ingest-q2")
                self.assertEqual(diff.entities_created, [nova_id])
                self.assertIn(ada_id, diff.entities_revised)
                self.assertEqual(len(diff.relations_created), 1)
                self.assertEqual(diff.conflicts, [])

                dry = kb.promote(branch_path, dry_run=True, actor="ci-bot")
                self.assertTrue(dry.dry_run)
                self.assertFalse(dry.applied)
                self.assertEqual(dry.entities_created, 1)
                self.assertEqual(dry.entities_updated, 1)
                self.assertIsNone(kb.entities.get(nova_id))

                res = kb.promote(branch_path, actor="ci-bot")
                self.assertFalse(res.dry_run)
                self.assertTrue(res.applied)
                self.assertEqual(res.entities_created, 1)
                self.assertEqual(res.entities_updated, 1)
                self.assertGreaterEqual(res.relations_created, 1)
                self.assertEqual(res.checkpoint, "promoted:ingest-q2")
                self.assertIsNotNone(kb.entities.get(nova_id))
                self.assertEqual(kb.entities.get(ada_id).props["role"], "Chief Architect")
                audits = kb.audit.list(stage="promote", limit=10).items
                self.assertTrue(any(a.verdict == "promoted" for a in audits))
            finally:
                kb.close()

    def test_branch_conflict_policies_honor_pins_and_certifications(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "main.db"
            branch_path = Path(tmp) / "agent.db"
            kb = _build_demo_kb(db_path)
            try:
                acme_id = entity_id("Company", "Acme Corp")
                ada_id = entity_id("Person", "Ada Lovelace")
                kb.entities.pin(acme_id, "tier", by="steward")
                rel = kb.relations.list(from_entity=ada_id, type="WORKS_AT").items[0]
                kb.relations.certify(rel.id, by="steward")

                bkb = kb.branch("agent-run", path=branch_path)
                try:
                    bkb.entities.update(acme_id, props={"summary": "Updated cloud widgets"})
                    bkb.entities.update(acme_id, props={"tier": "bronze"}, override_pins=True)
                    bkb.relations.uncertify(rel.id)
                    bkb.relations.delete(rel.id)
                finally:
                    bkb.close()

                diff = kb.diff_branch(branch_path)
                kinds = {c.kind for c in diff.conflicts}
                self.assertIn("pinned_field", kinds)
                self.assertIn("certified_relation", kinds)

                with self.assertRaises(ConflictError):
                    kb.promote(branch_path, on_conflict="raise")

                res = kb.promote(branch_path, on_conflict="respect_locks", actor="reviewer")
                self.assertGreaterEqual(len(res.skipped_locks), 2)
                acme_after = kb.entities.get(acme_id)
                self.assertEqual(acme_after.props["tier"], "gold")
                self.assertEqual(acme_after.props["summary"], "Updated cloud widgets")
                rel_after = kb.relations.get(rel.id)
                self.assertIsNotNone(rel_after)
                self.assertEqual(rel_after.certified_by, "steward")
            finally:
                kb.close()

    def test_concurrent_edit_conflict_and_prefer_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "main.db"
            branch_path = Path(tmp) / "concurrent.db"
            kb = _build_demo_kb(db_path)
            try:
                acme_id = entity_id("Company", "Acme Corp")
                delta_id = entity_id("Company", "Delta Co")
                bkb = kb.branch("parallel", path=branch_path)
                try:
                    bkb.entities.update(acme_id, props={"summary": "Branch summary"})
                    bkb.entities.create("Delta Co", "Company", props={"ticker": "DLTA"})
                finally:
                    bkb.close()

                kb.entities.update(acme_id, props={"summary": "Main summary"})
                diff = kb.diff_branch(branch_path)
                self.assertTrue(any(c.kind == "concurrent_entity_edit" for c in diff.conflicts))

                with self.assertRaises(ConflictError):
                    kb.promote(branch_path, on_conflict="raise")

                res = kb.promote(branch_path, on_conflict="prefer_main")
                self.assertGreaterEqual(len(res.skipped_conflicts), 1)
                self.assertEqual(kb.entities.get(acme_id).props["summary"], "Main summary")
                self.assertIsNotNone(kb.entities.get(delta_id))
            finally:
                kb.close()


class MarkdownExportAndVizTest(unittest.TestCase):
    def test_export_markdown_wikilinks_chronology_and_clean_preserves_human_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = _build_demo_kb(Path(tmp) / "kb.db")
            vault = Path(tmp) / "vault"
            try:
                vault.mkdir(parents=True, exist_ok=True)
                human_note = vault / "my-handwritten-notes.md"
                human_note.write_text("# My Notes\nDo not delete me!\n", encoding="utf-8")

                summary = kb.export_markdown(vault, body_prop="summary")
                self.assertGreaterEqual(summary["entities_exported"], 4)
                self.assertTrue((vault / "index.md").exists())
                self.assertTrue((vault / "chronology.md").exists())
                self.assertTrue((vault / "log.md").exists())
                self.assertTrue((vault / "Company" / "index.md").exists())

                acme_md = (vault / "Company" / "acme-corp.md").read_text(encoding="utf-8")
                self.assertIn("<!-- generated-by: ontolite -->", acme_md)
                self.assertIn("Cloud widgets", acme_md)
                self.assertIn("[[Person/ada-lovelace|Ada Lovelace]]", acme_md)
                self.assertIn("Primary enterprise design partner.", acme_md)

                chron = (vault / "chronology.md").read_text(encoding="utf-8")
                self.assertIn("2024-01-15", chron)
                self.assertIn("WORKS_AT", chron)

                beta_id = entity_id("Company", "Beta Labs")
                self.assertTrue((vault / "Company" / "beta-labs.md").exists())
                kb.entities.delete(beta_id)
                res2 = kb.export_markdown(vault, body_prop="summary", clean=True)
                self.assertGreaterEqual(res2["files_pruned"], 1)
                self.assertFalse((vault / "Company" / "beta-labs.md").exists())
                self.assertTrue(human_note.exists())
                self.assertIn("Do not delete me!", human_note.read_text(encoding="utf-8"))
            finally:
                kb.close()

    def test_mermaid_and_dot_renderers(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = _build_demo_kb(Path(tmp) / "kb.db")
            try:
                graph = extract_graph(kb)
                mmd = render_mermaid(graph)
                self.assertTrue(mmd.startswith("flowchart LR"))
                self.assertIn("Acme Corp", mmd)
                self.assertIn("WORKS_AT", mmd)

                dot = render_dot(graph)
                self.assertIn("digraph OntoLite", dot)
                self.assertIn("Acme Corp", dot)
                self.assertIn("WORKS_AT", dot)
            finally:
                kb.close()


class DisclosureGroundingAndDerivedTest(unittest.TestCase):
    def test_progressive_disclosure_and_ontology_grounding(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = _build_demo_kb(Path(tmp) / "kb.db")
            try:
                ret_plain = kb.retrieve("Acme Corp", ontology_grounding=False)
                self.assertNotIn("## Ontology grounding", ret_plain.context)
                ret_grounded = kb.retrieve("Acme Corp", ontology_grounding=True)
                self.assertIn("## Ontology grounding", ret_grounded.context)
                self.assertIn("Entity `Company`", ret_grounded.context)
                self.assertIn("Relation `WORKS_AT`", ret_grounded.context)

                b_compact = kb.brief("Acme Corp", detail="compact")
                self.assertEqual(b_compact["detail"], "compact")
                self.assertIsInstance(b_compact["entities"][0], dict)
                self.assertEqual(set(b_compact["entities"][0].keys()), {"id", "type", "name"})

                b_summary = kb.brief("Acme Corp", detail="summary")
                self.assertEqual(b_summary["detail"], "summary")
                self.assertTrue(hasattr(b_summary["entities"][0], "props"))

                b_full = kb.brief("Acme Corp", detail="full")
                self.assertEqual(b_full["detail"], "full")
                self.assertIn("## Ontology grounding", b_full["context"])
                self.assertIn("## Review comments", b_full["context"])
                self.assertIn("Primary enterprise design partner.", b_full["context"])

                r_compact = kb.recall("Who works at Acme Corp?", detail="compact")
                self.assertEqual(r_compact["detail"], "compact")
                self.assertIsInstance(r_compact["entities"][0], dict)

                r_full = kb.recall("Who works at Acme Corp?", detail="full")
                self.assertEqual(r_full["detail"], "full")
                self.assertIn("## Ontology grounding", r_full["context"])
                self.assertIn("comments", r_full)

                with self.assertRaises(ValidationError):
                    kb.brief("Acme", detail="invalid")
                with self.assertRaises(ValidationError):
                    kb.recall("Acme", detail="invalid")

                payload = mcp_handle(
                    kb,
                    "recall",
                    {"question": "Acme Corp", "detail": "compact"},
                )
                self.assertEqual(payload["detail"], "compact")
                self.assertEqual(set(payload["entities"][0].keys()), {"id", "type", "name"})
            finally:
                kb.close()

    def test_entity_set_with_derived_rollups_are_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            kb = _build_demo_kb(Path(tmp) / "kb.db")
            try:
                companies = (
                    kb.entities.of("Company")
                    .with_derived("headcount", "WORKS_AT", direction="in", agg="count")
                    .with_derived("employees", "WORKS_AT", direction="in", agg="names")
                    .with_derived("employee_ids", "WORKS_AT", direction="in", agg="ids")
                )
                spec = companies.to_spec()
                self.assertEqual(spec["op"], "derived")
                self.assertEqual(spec["alias"], "employee_ids")

                rows = {c.name: c for c in companies.all()}
                self.assertEqual(rows["Acme Corp"].props["headcount"], 2)
                self.assertEqual(rows["Acme Corp"].props["employees"], ["Ada Lovelace", "Grace Hopper"])
                self.assertEqual(len(rows["Acme Corp"].props["employee_ids"]), 2)
                self.assertEqual(rows["Beta Labs"].props["headcount"], 0)
                self.assertEqual(rows["Beta Labs"].props["employees"], [])

                acme_raw = kb.entities.get(entity_id("Company", "Acme Corp"))
                self.assertNotIn("headcount", acme_raw.props)
                self.assertNotIn("employees", acme_raw.props)
            finally:
                kb.close()


class V03CLITest(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(argv)
        return code, buf.getvalue()

    def test_cli_export_wiki_export_graph_and_branch_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cli.db"
            kb = _build_demo_kb(db_path)
            kb.close()

            wiki_dir = Path(tmp) / "wiki"
            code, out = self._run_cli([str(db_path), "export-wiki", str(wiki_dir), "--body-prop", "summary"])
            self.assertEqual(code, 0)
            self.assertGreaterEqual(json.loads(out)["entities_exported"], 4)
            self.assertTrue((wiki_dir / "index.md").exists())

            mmd_path = Path(tmp) / "graph.mmd"
            code, out = self._run_cli([str(db_path), "export-graph", str(mmd_path), "--format", "mermaid"])
            self.assertEqual(code, 0)
            self.assertIn("flowchart LR", mmd_path.read_text(encoding="utf-8"))

            dot_path = Path(tmp) / "graph.dot"
            code, out = self._run_cli([str(db_path), "export-graph", str(dot_path), "--format", "dot"])
            self.assertEqual(code, 0)
            self.assertIn("digraph OntoLite", dot_path.read_text(encoding="utf-8"))

            branch_db = Path(tmp) / "staging.db"
            code, out = self._run_cli([str(db_path), "branch", "create", str(branch_db), "--name", "cli-stage"])
            self.assertEqual(code, 0)
            self.assertTrue(branch_db.exists())

            with ontolite.open(branch_db) as bkb:
                bkb.entities.create("CLI Co", "Company", props={"ticker": "CLIC"})

            code, out = self._run_cli([str(db_path), "branch", "diff", str(branch_db)])
            self.assertEqual(code, 0)
            diff_data = json.loads(out)
            self.assertEqual(len(diff_data["entities_created"]), 1)

            code, out = self._run_cli([str(db_path), "branch", "promote", str(branch_db), "--dry-run"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["dry_run"])

            code, out = self._run_cli([str(db_path), "branch", "promote", str(branch_db), "--actor", "cli-test"])
            self.assertEqual(code, 0)
            self.assertFalse(json.loads(out)["dry_run"])
            with ontolite.open(db_path) as check_kb:
                self.assertIsNotNone(check_kb.entities.get(entity_id("Company", "CLI Co")))


if __name__ == "__main__":
    unittest.main()
