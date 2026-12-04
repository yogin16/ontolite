"""Tests for branch registry, PR-style ChangeProposals (`kb.proposals`), CLI, MCP, ConsoleApp, and LedgerHub demo."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Annotated

import ontolite
from ontolite import ConflictError, Schema, cli, entity, prop, relation
from ontolite.console import ConsoleApp
from ontolite.tools import handle as tool_handle


@entity
class _PrCompany:
    key: Annotated[str, prop(identity=True)]
    tier: Annotated[str, prop(enum=("free", "pro", "enterprise"), index=True)] = "enterprise"


@entity
class _PrContract:
    code: Annotated[str, prop(identity=True)]
    value_cents: int = 0
    renewal_date: str = ""


@relation(from_=_PrContract, to=_PrCompany, cardinality="N:1")
class _PR_FOR_COMPANY:
    pass


class ProposalWorkflowTest(unittest.TestCase):
    def _seed_base(self, db_path: Path):
        schema = Schema.from_models(_PrCompany, _PrContract, _PR_FOR_COMPANY)
        kb = ontolite.open(db_path, schema=schema)
        acme = kb.entities.create(_PrCompany(name="Acme Corp", key="ACME", tier="enterprise"))
        msa = kb.entities.create(
            _PrContract(name="Acme MSA", code="MSA-1", value_cents=500_000, renewal_date="2026-06-30")
        )
        rel = kb.relations.create(msa.id, "_PR_FOR_COMPANY", acme.id, event_time="2025-07-01")
        kb.entities.pin(msa.id, ["value_cents"], by="cfo:maya")
        kb.relations.certify(rel.id, by="counsel:elena")
        return kb, acme, msa, rel

    def test_branch_registry_and_proposal_full_lifecycle_with_locks_and_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.db"
            kb, acme, msa, rel = self._seed_base(db_path)
            events_seen: list[str] = []
            kb.events.on("branch.*", lambda ev: events_seen.append(ev.name))
            kb.events.on("proposal.*", lambda ev: events_seen.append(ev.name))

            try:
                # 1. Fork branch and verify base KB branch registry
                with kb.branches.create("agent/addendum-q2", created_by="agent:bot") as br:
                    doc = br.media.put(
                        "doc:addendum-q2",
                        text="Renewal extended to 2027-06-30. Proposed fee $400,000.",
                        mime_type="text/plain",
                        title="Q2 Addendum",
                    )
                    chunks = br.media.chunks(doc.source_id)
                    globex = br.entities.create(_PrCompany(name="Globex", key="GLBX", tier="pro"))
                    br.entities.update(
                        msa.id,
                        props={"renewal_date": "2027-06-30", "value_cents": 400_000},
                        source="agent:bot",
                        override_pins=True,
                    )
                    br.media.attach(
                        msa.id,
                        doc.source_id,
                        chunk_id=chunks[0].id if chunks else None,
                        quote="Renewal extended to 2027-06-30",
                        confidence=0.95,
                    )
                    pr = kb.proposals.open(
                        br,
                        title="Extract Q2 Addendum updates",
                        description="Automated extraction with MediaSet citation",
                        author="agent:bot",
                        reviewers=["counsel:elena", "cfo:maya"],
                        labels=["ai-extraction"],
                    )

                refs = kb.branches.list()
                self.assertEqual(len(refs), 1)
                self.assertEqual(refs[0].name, "agent/addendum-q2")
                self.assertTrue(refs[0].exists)
                self.assertIsNotNone(kb.branches.get("agent/addendum-q2"))

                # Duplicate open PR for same branch is rejected
                with self.assertRaises(ConflictError) as dup_ctx:
                    kb.proposals.open("agent/addendum-q2", title="Duplicate PR")
                self.assertEqual(dup_ctx.exception.code, "proposal_exists")

                # 2. Structured diff via unified `diff(..., detailed=True)` and `detailed_diff(...)`
                dd = kb.proposals.diff(pr.id, detailed=True)
                self.assertEqual(dd, kb.proposals.detailed_diff(pr.id))
                self.assertEqual(dd["summary"]["entities_created"], 1)
                self.assertEqual(dd["summary"]["entities_revised"], 1)
                self.assertEqual(dd["summary"]["media_added"], 1)
                self.assertEqual(dd["summary"]["lock_conflicts"], 1)
                rev_entry = dd["entities_revised"][0]
                by_field = {c["field"]: c for c in rev_entry["changes"]}
                self.assertEqual(by_field["value_cents"]["before"], 500_000)
                self.assertEqual(by_field["value_cents"]["after"], 400_000)
                self.assertEqual(by_field["value_cents"]["pinned_by"], "cfo:maya")
                self.assertEqual(by_field["renewal_date"]["after"], "2027-06-30")
                self.assertEqual(len(rev_entry["citations"]), 1)
                self.assertEqual(rev_entry["citations"][0]["source_id"], "doc:addendum-q2")

                # 3. Passive CI checks
                report = kb.proposals.check(pr.id)
                self.assertTrue(report.passed)
                check_map = {c.name: c for c in report.checks}
                self.assertEqual(check_map["schema_lint"].status, "pass")
                self.assertEqual(check_map["lock_conflicts"].status, "warn")

                # 4. Review gating: request_changes blocks merge until reviewer approves
                kb.proposals.request_changes(
                    pr.id,
                    body="Wait for CFO check",
                    by="cfo:maya",
                    target_id=msa.id,
                    field="value_cents",
                )
                with self.assertRaises(ConflictError) as rc_ctx:
                    kb.proposals.merge(pr.id, by="counsel:elena")
                self.assertEqual(rc_ctx.exception.code, "changes_requested")

                # Override with approval from same reviewer
                kb.proposals.approve(pr.id, body="Looks good with respect_locks", by="cfo:maya")
                kb.proposals.comment(pr.id, "Documenting audit trail", by="counsel:elena")
                fetched = kb.proposals.get(1)  # integer lookup works
                assert fetched is not None
                self.assertEqual(fetched.approvals, ["cfo:maya"])
                self.assertEqual(fetched.changes_requested_by, [])

                # Require 2 approvals fails when only 1 exists
                with self.assertRaises(ConflictError) as ap_ctx:
                    kb.proposals.merge(pr.id, by="counsel:elena", require_approvals=2)
                self.assertEqual(ap_ctx.exception.code, "approvals_required")

                # 5. Merge with respect_locks + discard_branch=True
                merged = kb.proposals.merge(
                    pr.id,
                    on_conflict="respect_locks",
                    by="counsel:elena",
                    require_approvals=1,
                    discard_branch=True,
                )
                self.assertEqual(merged.proposal.status, "merged")
                self.assertTrue(merged.promote.applied)
                self.assertEqual(len(merged.promote.skipped_locks), 1)
                self.assertEqual(merged.proposal.merge_checkpoint, "promoted:agent/addendum-q2")

                # Verify main KB received unlocked update + new entity + media + citation, while preserving CFO pin!
                updated_msa = kb.entities.get(msa.id)
                assert updated_msa is not None
                self.assertEqual(updated_msa.props["renewal_date"], "2027-06-30")
                self.assertEqual(updated_msa.props["value_cents"], 500_000)  # CFO pin preserved!
                self.assertIsNotNone(kb.entities.get(globex.id))
                self.assertIsNotNone(kb.media.get("doc:addendum-q2"))
                cites = kb.media.citations("doc:addendum-q2")
                self.assertGreaterEqual(len(cites["entities"]), 1)

                # Branch was discarded, yet merged PR still preserves detailed_diff snapshot!
                self.assertEqual(kb.branches.list(), [])
                post_merge_diff = kb.proposals.detailed_diff(pr.id)
                self.assertEqual(post_merge_diff["summary"]["entities_created"], 1)

                # Verify lifecycle events emitted
                for expected_ev in ("branch.created", "proposal.opened", "proposal.checked", "proposal.reviewed", "proposal.merged", "branch.deleted"):
                    self.assertIn(expected_ev, events_seen)
            finally:
                kb.close()

    def test_proposal_close_and_cli_mcp_console_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "repo.db"
            kb, _, msa, _ = self._seed_base(db_path)
            kb.wiki.write("README.md", title="Repo README", body="# Repo README\n")
            kb.media.put("doc:seed", text="Seed document text for search", mime_type="text/plain", title="Seed")
            with kb.branches.create("feat/pr-cli") as br:
                br.entities.update(msa.id, props={"renewal_date": "2028-01-01"}, source="cli-test")
            kb.close()

            # CLI: branch list + pr open + pr check + pr review + pr merge
            def run_cli(argv: list[str]) -> tuple[int, dict]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = cli.main(argv)
                return code, json.loads(buf.getvalue())

            code, blist = run_cli(["branch", "list", str(db_path)])
            self.assertEqual(code, 0)
            self.assertEqual(len(blist), 1)

            code, opened = run_cli(["pr", "open", str(db_path), "feat/pr-cli", "--title", "CLI PR", "--author", "dev:alice"])
            self.assertEqual(code, 0)
            self.assertEqual(opened["id"], "pr:1")

            code, checked = run_cli(["pr", "check", str(db_path), "pr:1"])
            self.assertEqual(code, 0)
            self.assertTrue(checked["passed"])

            code, reviewed = run_cli(["pr", "review", str(db_path), "pr:1", "--verdict", "approve", "--by", "steward:maya"])
            self.assertEqual(code, 0)
            self.assertEqual(reviewed["verdict"], "approve")

            # ConsoleApp + MCP tools on the same DB
            with ontolite.open(db_path) as kb2:
                # MCP read-only blocks merge, allows proposal_diff
                diff_via_mcp = tool_handle(kb2, "proposal_diff", {"proposal_id": "pr:1"}, read_only=True)
                self.assertEqual(diff_via_mcp["summary"]["entities_revised"], 1)
                with self.assertRaises(ontolite.OntoliteError):
                    tool_handle(kb2, "proposal_merge", {"proposal_id": "pr:1"}, read_only=True)

                app = ConsoleApp(kb2, actor="steward:maya")
                st, _, raw = app.dispatch("GET", "/api/proposals?status=open")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(raw)["counts"]["open"], 1)

                st, _, raw = app.dispatch("GET", "/api/proposals/pr:1")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(raw)["proposal"]["id"], "pr:1")

                st, _, raw = app.dispatch("GET", "/api/wiki")
                self.assertEqual(st, 200)
                self.assertEqual(len(json.loads(raw)["pages"]), 1)

                st, _, raw = app.dispatch("GET", "/api/media?q=Seed")
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(json.loads(raw)["hits"]), 1)

                st, _, raw = app.dispatch("POST", "/api/proposals/pr:1/merge", {"on_conflict": "respect_locks"})
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(raw)["proposal"]["status"], "merged")

                # Open a second PR via MCP with actor auto-attribution and close it via ConsoleApp
                with kb2.branches.create("feat/discard-me") as br2:
                    br2.entities.create(_PrCompany(name="TempCo", key="TMP", tier="free"))
                opened_mcp = tool_handle(
                    kb2,
                    "proposal_open",
                    {"branch": "feat/discard-me", "title": "Close me"},
                    actor="agent:cursor",
                )
                self.assertEqual(opened_mcp.author, "agent:cursor")
                self.assertEqual(kb2.actions.list(), kb2.actions.catalog())
                st, _, raw = app.dispatch("POST", f"/api/proposals/{opened_mcp.id}/close", {"reason": "Superseded", "discard_branch": True})
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(raw)["status"], "closed")

    def test_ledger_hub_demo_end_to_end(self):
        hub_dir = Path(__file__).resolve().parents[1] / "examples" / "ledger_hub"
        spec = importlib.util.spec_from_file_location("ledger_hub_server", hub_dir / "server.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["ledger_hub_server"] = mod
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            mod.seed_workspace(ws, force=True)
            app = mod.LedgerHubApp(ws, actor="steward:maya")

            # 1. List 3 seeded repos
            st, _, raw = app.dispatch("GET", "/api/repos")
            self.assertEqual(st, 200)
            repos = json.loads(raw)["repos"]
            self.assertEqual(len(repos), 3)
            legal = next(r for r in repos if r["slug"] == "acme/legal-contracts")
            self.assertEqual(legal["counts"]["open_proposals"], 1)

            # 2. Merge PR #2 (AI Agent PR with CFO pin conflict) -> triggers deferred outbox job!
            st, _, raw = app.dispatch(
                "POST",
                "/api/repos/acme/legal-contracts/proposals/pr:2/merge",
                {"on_conflict": "respect_locks"},
            )
            self.assertEqual(st, 200)
            merged = json.loads(raw)
            self.assertEqual(merged["proposal"]["status"], "merged")
            self.assertEqual(len(merged["promote"]["skipped_locks"]), 1)

            # 3. Drain triggered action job from Actions tab
            st, _, raw = app.dispatch("GET", "/api/repos/acme/legal-contracts/actions")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(json.loads(raw)["pending"]), 1)

            st, _, raw = app.dispatch("POST", "/api/repos/acme/legal-contracts/actions/drain", {"dry_run": False})
            self.assertEqual(st, 200)
            self.assertGreaterEqual(json.loads(raw)["succeeded"], 1)

            # 4. Simulate live AI Agent PR
            st, _, raw = app.dispatch("POST", "/api/repos/acme/legal-contracts/simulate-agent-pr", {})
            self.assertEqual(st, 200)
            sim = json.loads(raw)
            self.assertEqual(sim["proposal"]["status"], "open")
            self.assertTrue(sim["checks"]["passed"])


if __name__ == "__main__":
    unittest.main()
