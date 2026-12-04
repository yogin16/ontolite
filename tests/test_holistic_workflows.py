"""Holistic end-to-end integration tests exercising OntoLite across all subsystems with realistic fixtures."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import ontolite
from ontolite import ConflictError, OntoliteError, ValidationError, cli, entity_id, refs, wiki_page_id
from ontolite.console import ConsoleApp
from ontolite.tools import _dispatch, handle, serve

from fixtures import (
    Account,
    AccountDossier,
    MutableClock,
    build_coding_agent_repo_kb,
    build_enterprise_saas_ops_kb,
    build_japan_design_sprint_kb,
)


class _FakeStdioBuffer:
    def __init__(self, payload: bytes = b"") -> None:
        self.buffer = io.BytesIO(payload)


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(argv)
    return code, buf.getvalue().strip()


class HolisticWorkflowTest(unittest.TestCase):
    def test_multi_week_executive_memory_lifecycle_bitemporal_materialize_and_snapshot(self):
        """End-to-end executive memory workflow: bi-temporal time travel, diff, 3-layer materialize & snapshot round-trip."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "executive.db"
            kb, clk = build_japan_design_sprint_kb(db_path)
            try:
                sprint_id = entity_id("SprintProject", "Japan Universal Design Sprint")
                nadia_id = entity_id("SprintPerson", "Nadia Okafor")
                sora_id = entity_id("SprintOrg", "Sora City Lab")

                # 1. Bi-temporal time travel across BOTH structured entities and wiki pages
                july = kb.at(as_of="2026-07-15T00:00:00Z")
                aug = kb.at(as_of="2026-08-20T00:00:00Z")

                sprint_july = july.entities.get(sprint_id)
                sprint_aug = aug.entities.get(sprint_id)
                self.assertIsNotNone(sprint_july)
                self.assertIsNotNone(sprint_aug)
                self.assertEqual(sprint_july.props["budget_usd"], 120_000)
                self.assertEqual(sprint_july.props["status"], "planning")
                self.assertEqual(sprint_aug.props["budget_usd"], 165_000)
                self.assertEqual(sprint_aug.props["status"], "in_field")

                wiki_july = july.wiki.read("projects/japan-sprint")
                wiki_aug = aug.wiki.read("projects/japan-sprint")
                self.assertIn("Scope (v1)", wiki_july.body)
                self.assertNotIn("tokyo-pilot", wiki_july.body)
                self.assertIn("Scope (v2 — In Field)", wiki_aug.body)
                self.assertIn("41% error reduction", wiki_aug.body)

                # Tokyo pilot did not exist in July, exists in August
                self.assertIsNone(july.wiki.read("projects/tokyo-pilot"))
                self.assertIsNotNone(aug.wiki.read("projects/tokyo-pilot"))

                # Backlinks connect wiki pages and typed entities seamlessly
                self.assertEqual(
                    [p.path for p in kb.wiki.backlinks("projects/japan-sprint")],
                    ["partners/sora-city-lab", "projects/tokyo-pilot"],
                )
                self.assertIn("projects/japan-sprint", [p.path for p in kb.wiki.backlinks(sora_id)])

                # 2. Temporal diff between July and late August captures entity revisions & wiki evolution
                delta = kb.diff("2026-07-15T00:00:00Z", "2026-08-20T00:00:00Z")
                self.assertIn(sprint_id, delta.entities_revised)
                self.assertIn(wiki_page_id("projects/japan-sprint"), delta.entities_revised)
                self.assertIn(wiki_page_id("projects/tokyo-pilot"), delta.entities_created)

                # 3. Human pin protects playbook prose and finance-pinned budget against automated overwrites
                blocked_budget = kb.entities.update(sprint_id, props={"budget_usd": 99_000}, source="bot")
                self.assertEqual(blocked_budget.props["budget_usd"], 165_000)
                self.assertTrue(any(w.code == "property_pinned" for w in blocked_budget.warnings))

                blocked_playbook = kb.wiki.write(
                    "playbooks/field-research",
                    body="# Field Research\nSkip municipal review to move faster.\n",
                    source="bot",
                )
                self.assertIn("Always obtain municipal accessibility review", blocked_playbook.body)
                self.assertTrue(any(w.code == "property_pinned" for w in blocked_playbook.warnings))

                # 4. L0 Knowledge Map & 3-layer Brain materialization (knowledge/, notes/, sessions/)
                l0_map = kb.wiki.index()
                self.assertIn("projects/japan-sprint", l0_map)
                self.assertIn("playbooks/field-research", l0_map)
                self.assertIn("[pinned]", l0_map)
                self.assertIn("session/2026-07-01-kickoff", l0_map)
                self.assertIn("session/2026-08-15-site-review", l0_map)

                mem_dir = Path(tmp) / "memory"
                mem_dir.mkdir(parents=True, exist_ok=True)
                human_file = mem_dir / "my-field-sketch.md"
                human_file.write_text("# Field Sketch\nHandwritten notes.\n", encoding="utf-8")

                mat = kb.wiki.materialize(mem_dir)
                self.assertEqual(mat["layout"], "brain")
                self.assertEqual(mat["wiki_pages_exported"], 4)
                self.assertEqual(mat["sessions_exported"], 2)
                self.assertTrue((mem_dir / "knowledge" / "projects" / "japan-sprint.md").exists())
                self.assertTrue((mem_dir / "knowledge" / "SprintOrg" / "sora-city-lab.md").exists())
                self.assertTrue((mem_dir / "notes" / "preferences.md").exists())
                self.assertTrue((mem_dir / "notes" / "decisions.md").exists())
                self.assertTrue((mem_dir / "sessions" / "session-2026-08-15-site-review.md").exists())

                sprint_md = (mem_dir / "knowledge" / "projects" / "japan-sprint.md").read_text(encoding="utf-8")
                self.assertIn("[cite:1]", sprint_md)
                self.assertIn("[[sessions/session-2026-07-01-kickoff|session/2026-07-01-kickoff]]", sprint_md)
                self.assertIn("[[sessions/session-2026-08-15-site-review|session/2026-08-15-site-review]]", sprint_md)

                # Delete one draft page, re-materialize -> stale file pruned, human sketch preserved
                kb.wiki.write("projects/temp-scratch", body="# Temp\nDiscard me.\n")
                kb.wiki.materialize(mem_dir, clean=True)
                self.assertTrue((mem_dir / "knowledge" / "projects" / "temp-scratch.md").exists())
                kb.wiki.delete("projects/temp-scratch")
                mat2 = kb.wiki.materialize(mem_dir, clean=True)
                self.assertGreaterEqual(mat2["files_pruned"], 1)
                self.assertFalse((mem_dir / "knowledge" / "projects" / "temp-scratch.md").exists())
                self.assertTrue(human_file.exists())

                # 5. Full logical snapshot export -> import into a fresh SQLite DB preserves everything!
                snap = kb.export.snapshot(include_audit=True)
                clone_path = Path(tmp) / "restored.db"
                with ontolite.open(clone_path, clock=clk) as restored:
                    restored.import_snapshot(snap)
                    self.assertEqual(restored.entities.get(sprint_id).props["budget_usd"], 165_000)
                    self.assertIn("budget_usd", restored.entities.get(sprint_id).pinned_props)
                    restored_page = restored.wiki.read("projects/japan-sprint")
                    self.assertIsNotNone(restored_page)
                    self.assertIn("41% error reduction", restored_page.body)
                    self.assertEqual(len(restored.wiki.history("projects/japan-sprint")), 2)
                    self.assertTrue(restored.wiki.read("playbooks/field-research").pinned)
                    self.assertEqual(
                        restored.at(as_of="2026-07-15T00:00:00Z").entities.get(sprint_id).props["budget_usd"],
                        120_000,
                    )
                    # Certified relation survived round-trip
                    partner_rels = restored.relations.list(from_entity=sprint_id, type="PARTNERS_WITH").items
                    self.assertEqual(len(partner_rels), 1)
                    self.assertEqual(partner_rels[0].certified_by, "steward:nadia")
                    _ = nadia_id
            finally:
                kb.close()

    def test_enterprise_mdm_views_dsl_scenarios_staging_sql_and_maintenance(self):
        """End-to-end enterprise SaaS ledger: typed DSL, GraphView, MDM locks, scenarios, branches, SQL & hygiene."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "saas.db"
            kb, clk = build_enterprise_saas_ops_kb(db_path)
            try:
                acme_na_id = entity_id("Account", "Acme North America")
                acme_eu_id = entity_id("Account", "Acme Europe")
                ent_team_id = entity_id("Team", "Enterprise Success")
                smb_team_id = entity_id("Team", "Growth Pod")

                # 1. Typed refs(Model) boolean DSL, ordering, grouped aggregations & rollups
                a = refs(Account)
                ent_accounts = (
                    kb.entities.of(Account)
                    .where(((a.tier == "enterprise") & a.tags.contains("soc2")) | a.key.prefix("BETA-"))
                    .order_by(a.arr_cents.desc())
                    .rollup("contract_count", "FOR_ACCOUNT", direction="in", agg="count")
                    .all()
                )
                self.assertEqual([e.props["key"] for e in ent_accounts], ["ACME-NA", "ACME-EU", "BETA-01"])
                self.assertEqual(ent_accounts[0].props["contract_count"], 2)
                self.assertEqual(ent_accounts[1].props["contract_count"], 1)

                tier_counts = kb.entities.of(Account).count_by("tier")
                self.assertEqual(tier_counts, {"enterprise": 2, "free": 1, "pro": 1})

                region_stats = kb.entities.of(Account).group_by(
                    "region",
                    agg={"accounts": "*", "total_arr": ("sum", "arr_cents")},
                )
                by_region = {row["region"]: row for row in region_stats}
                self.assertEqual(by_region["NA"]["accounts"], 2)
                self.assertEqual(by_region["NA"]["total_arr"], 528_000_00)

                # 2. Declarative batched GraphView hydration (owner_team + EdgeHop contracts + incidents)
                dossiers = (
                    kb.views.of(AccountDossier)
                    .where(refs(AccountDossier).root.tier == "enterprise")
                    .order_by(refs(AccountDossier).root.arr_cents.desc())
                    .all()
                )
                self.assertEqual(len(dossiers), 2)
                top = dossiers[0]
                self.assertEqual(top.root.props["key"], "ACME-NA")
                self.assertEqual(top.owner_team.id, ent_team_id)
                self.assertEqual(len(top.contracts), 2)
                self.assertEqual(
                    sorted(edge.relation.props["billing_cycle"] for edge in top.contracts),
                    ["annual", "quarterly"],
                )
                self.assertEqual(len(top.incidents), 1)
                self.assertEqual(top.incidents[0].props["ticket"], "INC-401")

                # 3. MDM survivorship (`billing` > `crm` > `support`) & do-not-merge subsidiary protection
                kb.entities.update(acme_eu_id, props={"arr_cents": 199_000_00}, source="support")
                # Billing won over lower-priority support!
                self.assertEqual(kb.entities.get(acme_eu_id).props["arr_cents"], 220_000_00)
                kb.entities.update(acme_eu_id, props={"arr_cents": 250_000_00}, source="billing")
                self.assertEqual(kb.entities.get(acme_eu_id).props["arr_cents"], 250_000_00)

                # Do-not-merge keeps Acme NA and Acme EU separate even under fuzzy resolution
                cands = kb.entities.candidates("Acme", type="Account", exclude_rejected_for=acme_na_id)
                self.assertNotIn(acme_eu_id, [c.id for c in cands])

                # 4. Ephemeral what-if scenario never leaks into main KB
                with kb.scenario("q4-pricing-sim") as sim:
                    sim.entities.update(acme_eu_id, props={"arr_cents": 999_000_00}, source="billing")
                    self.assertEqual(sim.entities.get(acme_eu_id).props["arr_cents"], 999_000_00)
                self.assertEqual(kb.entities.get(acme_eu_id).props["arr_cents"], 250_000_00)

                # 5. Nightly staging branch with mixed clean updates + pin/certified conflicts
                branch_path = Path(tmp) / "crm-sync.db"
                with kb.branches.create("crm-sync-nightly", path=branch_path) as br:
                    # Clean update to Beta + new wiki post-mortem
                    br.entities.update(entity_id("Account", "Beta Analytics"), props={"tier": "enterprise"}, source="crm")
                    br.wiki.write(
                        "incidents/inc-401-postmortem",
                        body="# INC-401 Postmortem\n\nRoot cause resolved for [[account:acme-north-america]] [cite:incident/inc-401-log].\n",
                        source="sre",
                    )
                    # Conflicting attempt on pinned ARR & certified OWNED_BY relation
                    br.entities.update(acme_na_id, props={"arr_cents": 100_000_00}, source="billing", override_pins=True)
                    owner_rel = br.relations.list(from_entity=acme_na_id, type="OWNED_BY").items[0]
                    br.relations.uncertify(owner_rel.id)
                    br.relations.delete(owner_rel.id)
                    br.relations.create(acme_na_id, "OWNED_BY", smb_team_id, event_time="2026-09-02T00:00:00Z")

                    diff = br.diff()
                    conflict_kinds = {c.kind for c in diff.conflicts}
                    self.assertIn("pinned_field", conflict_kinds)
                    self.assertIn("certified_relation", conflict_kinds)

                    with self.assertRaises(ConflictError):
                        br.promote(on_conflict="raise")

                    res = br.promote(on_conflict="respect_locks", actor="crm-sync")
                    self.assertTrue(res.applied)
                    self.assertGreaterEqual(len(res.skipped_locks), 2)
                    self.assertIsNotNone(res.checkpoint)

                # Verify clean changes promoted & human locks stayed completely intact!
                self.assertEqual(kb.entities.get(entity_id("Account", "Beta Analytics")).props["tier"], "enterprise")
                self.assertIsNotNone(kb.wiki.read("incidents/inc-401-postmortem"))
                self.assertEqual(kb.entities.get(acme_na_id).props["arr_cents"], 480_000_00)
                active_owner = kb.relations.list(from_entity=acme_na_id, type="OWNED_BY").items
                self.assertEqual(len(active_owner), 1)
                self.assertEqual(active_owner[0].to_entity, ent_team_id)
                self.assertEqual(active_owner[0].certified_by, "steward:revops")

                # 6. Sandboxed SQL over materialized views + unsafe SQL rejection
                rows = kb.sql("SELECT key, tier, arr_cents FROM v_account WHERE tier = ? ORDER BY arr_cents DESC", ("enterprise",))
                self.assertEqual([r["key"] for r in rows], ["ACME-NA", "ACME-EU", "BETA-01"])
                with self.assertRaises(OntoliteError):
                    kb.sql("DELETE FROM ol_entity")

                # 7. Passive maintenance hygiene suite (expire, overdue, orphans, lint, readiness)
                exp_plan = kb.maintenance.expire(
                    type="Account",
                    date_field="expires_at",
                    status_field="tier",
                    active_statuses=("enterprise", "pro", "free"),
                    dry_run=True,
                )
                self.assertEqual([item.entity_id for item in exp_plan.items], [acme_eu_id])

                overdue = kb.maintenance.overdue(
                    type="Incident",
                    due_field="due_date",
                    status_field="resolved",
                    active_statuses=(False,),
                )
                self.assertEqual(len(overdue), 1)
                self.assertEqual(overdue[0].props["ticket"], "INC-401")

                orphans = kb.maintenance.orphans(
                    type="Account",
                    relation_type="OWNED_BY",
                    direction="outgoing",
                    actor_active_field="active",
                )
                self.assertEqual(orphans.inactive_linked, [entity_id("Account", "Gamma Retail")])

                lint = kb.schema.lint()
                self.assertIsNotNone(lint)
                ready = kb.readiness()
                self.assertGreaterEqual(ready.counts["entities"], 8)
            finally:
                kb.close()

    def test_coding_agent_mcp_stdio_dream_consolidation_console_and_exports(self):
        """End-to-end coding-agent workflow: MCP stdio + guardrails + CLI pin + Dream branch + ConsoleApp + exports."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "agent.db"
            kb, clk = build_coding_agent_repo_kb(db_path)
            try:
                # 1. MCP stdio NDJSON session: initialize + read ontolite://index + remember + wiki_write
                req_lines = "\n".join(
                    [
                        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "ontolite://index"}}),
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "remember",
                                    "arguments": {
                                        "kind": "fact",
                                        "entity_type": "Module",
                                        "entity_name": "JWT Verifier",
                                        "props": {"path": "src/auth/jwt.py", "role": "Token validation"},
                                    },
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 4,
                                "method": "tools/call",
                                "params": {
                                    "name": "wiki_write",
                                    "arguments": {
                                        "path": "modules/jwt-verifier",
                                        "body": "# JWT Verifier\n\nImplements [[architecture/auth-adr]] in [[module:jwt-verifier]] [cite:pr/412].\n",
                                    },
                                },
                            }
                        ),
                        # Blocked by --no-certify guardrail
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 5,
                                "method": "tools/call",
                                "params": {
                                    "name": "wiki_pin",
                                    "arguments": {"path": "architecture/auth-adr", "by": "agent:cursor"},
                                },
                            }
                        ),
                    ]
                ) + "\n"
                fake_in = _FakeStdioBuffer(req_lines.encode("utf-8"))
                fake_out = _FakeStdioBuffer(b"")
                with mock.patch.object(sys, "stdin", fake_in), mock.patch.object(sys, "stdout", fake_out):
                    serve(kb, toolset="agent", actor="agent:cursor", no_certify=True, no_delete=True)

                responses = [
                    json.loads(line)
                    for line in fake_out.buffer.getvalue().decode("utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(responses), 5)
                self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "0.3.0")
                self.assertIn("architecture/auth-adr", responses[1]["result"]["contents"][0]["text"])
                self.assertFalse(responses[2]["result"].get("isError", False))
                self.assertFalse(responses[3]["result"].get("isError", False))
                self.assertTrue(responses[4]["result"].get("isError", False))
                self.assertIn("certify_disabled", responses[4]["result"]["content"][0]["text"])

                # Audit trail captured agent:cursor writes
                mcp_audits = kb.audit.list(stage="mcp", limit=20).items
                self.assertGreaterEqual(len(mcp_audits), 2)
                self.assertTrue(all(a.reason == "agent:cursor" for a in mcp_audits))
            finally:
                kb.close()

            # 2. Human steward pins ADR via CLI
            code, pin_out = _run_cli(["wiki", "pin", str(db_path), "architecture/auth-adr", "--by", "steward:lead"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(pin_out)["pinned"])

            # 3. Nightly Dream branch consolidation + readonly review agent + ConsoleApp + graph exports
            with ontolite.open(db_path, clock=clk) as kb:
                branch_path = Path(tmp) / "dream.db"
                with kb.branches.create("dream-nightly", path=branch_path) as br:
                    br.wiki.write(
                        "playbooks/testing",
                        body="# Testing Playbook\n\nRun unittest with zero deps; see [[modules/jwt-verifier]].\n",
                        source="dream",
                    )
                    # Dream tries to edit the human-pinned ADR
                    br.wiki.write(
                        "architecture/auth-adr",
                        body="# ADR-001\n\nSwitch to PyJWT.\n",
                        source="dream",
                        override_pins=True,
                    )
                    res = br.promote(on_conflict="respect_locks", actor="dream")
                    self.assertTrue(res.applied)
                    self.assertGreaterEqual(len(res.skipped_locks), 1)

                # Verify Dream playbook landed while pinned ADR stayed untouched
                self.assertIsNotNone(kb.wiki.read("playbooks/testing"))
                self.assertIn("zero external packages", kb.wiki.read("architecture/auth-adr").body)

                # Read-only review agent queries across wiki + graph + recall(grounding=True)
                brief = handle(kb, "brief", {"topic": "JWT", "detail": "compact"}, toolset="readonly")
                self.assertIn("JWT", brief.context)
                recalled = handle(
                    kb,
                    "recall",
                    {"question": "Where does JWT verification live?", "detail": "full", "ontology_grounding": True},
                    toolset="readonly",
                )
                self.assertIn("src/auth/jwt.py", recalled.context)
                hits = handle(
                    kb,
                    "wiki_grep",
                    {"query": "hmac", "include_entities": True, "include_sessions": True},
                    toolset="readonly",
                )
                self.assertTrue(any(h.kind == "session" and "pr/412" in h.path for h in hits))
                backlinks = handle(kb, "wiki_backlinks", {"path_or_id": "architecture/auth-adr"}, toolset="readonly")
                self.assertEqual([p.path for p in backlinks], ["modules/jwt-verifier"])

                # Visual exports (HTML, Mermaid, DOT)
                html_path = Path(tmp) / "graph.html"
                mmd_path = Path(tmp) / "graph.mmd"
                dot_path = Path(tmp) / "graph.dot"
                kb.export.graph(html_path, format="html")
                kb.export.graph(mmd_path, format="mermaid")
                kb.export.graph(dot_path, format="dot")
                self.assertIn("<svg", html_path.read_text(encoding="utf-8"))
                self.assertTrue(mmd_path.read_text(encoding="utf-8").startswith("flowchart"))
                self.assertIn("digraph", dot_path.read_text(encoding="utf-8"))

                # ConsoleApp API serves live overview, entities, chronology & recall cleanly
                app = ConsoleApp(kb, read_only=True)
                status, _, body = app.dispatch("GET", "/api/overview")
                self.assertEqual(status, 200)
                overview = json.loads(body.decode("utf-8"))
                self.assertGreaterEqual(overview["counts"]["entities"], 1)

                status, _, body = app.dispatch("GET", "/api/recall?q=JWT")
                self.assertEqual(status, 200)
                self.assertIn("context", json.loads(body.decode("utf-8")))

    def test_strict_schema_hyphenated_namespace_and_replace_source_resilience(self):
        """Holistic edge-case test: strict schema_mode + hyphenated namespace + replace_source + wiki citations."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "strict.db"
            kb, clk = build_enterprise_saas_ops_kb(
                db_path,
                schema_mode="strict",
                namespace="prod-eu-1",
            )
            try:
                # Wiki pages, links, citations & typed SQL views all work under strict schema + hyphenated namespace
                page = kb.wiki.read("accounts/acme-north-america")
                self.assertIsNotNone(page)
                self.assertIn(entity_id("Account", "Acme North America"), page.resolved_links)
                self.assertEqual(page.citations, ["incident/inc-401-log"])

                # Hyphenated namespace view naming & sandboxed SQL
                views = sorted(kb.db.allowed_views())
                self.assertTrue(any("account" in v for v in views))
                acct_view = [v for v in views if v.endswith("_account")][0]
                rows = kb.sql(f"SELECT key FROM {acct_view} ORDER BY key")
                self.assertEqual([r["key"] for r in rows], ["ACME-EU", "ACME-NA", "BETA-01", "GAMMA-01"])

                # replace_source updates raw transcript without breaking certified relations or wiki pages
                clk.set("2026-09-05T12:00:00Z")
                kb.insert.text(
                    "INC-401 Updated Postmortem: Automated JWKS pre-refresh deployed to prevent future expiry.",
                    source_id="incident/inc-401-log",
                    replace_source=True,
                    event_time="2026-09-05T12:00:00Z",
                )
                acme_na_id = entity_id("Account", "Acme North America")
                cert_rels = kb.relations.list(from_entity=acme_na_id, type="OWNED_BY").items
                self.assertEqual(len(cert_rels), 1)
                self.assertEqual(cert_rels[0].certified_by, "steward:revops")

                # Grep across sessions sees updated transcript; materialize emits updated session content
                session_hits = kb.wiki.grep("pre-refresh", include_sessions=True)
                self.assertEqual(len(session_hits), 1)
                self.assertEqual(session_hits[0].kind, "session")

                out_dir = Path(tmp) / "brain-eu"
                kb.wiki.materialize(out_dir)
                sess_md = (out_dir / "sessions" / "incident-inc-401-log.md").read_text(encoding="utf-8")
                self.assertIn("Automated JWKS pre-refresh deployed", sess_md)

                # Strict mode still rejects undeclared entity types on direct entity writes
                with self.assertRaises(ValidationError):
                    kb.entities.create("Rogue Node", "UndeclaredType")
            finally:
                kb.close()


if __name__ == "__main__":
    unittest.main()
