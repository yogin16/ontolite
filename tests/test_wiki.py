"""Comprehensive tests for SQLite-native virtual wiki (`kb.wiki`), 3-layer Brain materialization, MCP & CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import ontolite
from ontolite import (
    ConflictError,
    OntoliteError,
    ValidationError,
    WikiEntry,
    WikiHit,
    WikiPage,
    cli,
    entity_id,
    normalize_wiki_path,
    wiki_page_id,
)
from ontolite.tools import _dispatch, handle


class WikiCoreTest(unittest.TestCase):
    def test_path_normalization_and_validation(self):
        self.assertEqual(normalize_wiki_path("/Projects/Japan Sprint.md"), "projects/japan-sprint")
        self.assertEqual(normalize_wiki_path("notes\\auth\\jwt.MD"), "notes/auth/jwt")
        pid = wiki_page_id("projects/japan-sprint")
        self.assertTrue(pid.startswith("wikipage:projects-japan-sprint-"))
        self.assertNotEqual(wiki_page_id("projects/japan-sprint"), wiki_page_id("projects-japan-sprint"))

        for bad in ("", "   ", "/", "../secret", "projects/../etc/passwd", "a/./b", "bad$path"):
            with self.assertRaises(ValidationError):
                normalize_wiki_path(bad)

    def test_write_read_ls_glob_grep_and_delete(self):
        with ontolite.open(":memory:") as kb:
            nadia = kb.entities.create("Nadia Okafor", "Person", props={"role": "Product Lead"})
            kb.insert.text(
                "Kickoff meeting notes for Kyoto transit wayfinding pilot.",
                source_id="session/2026-08-12",
            )

            p1 = kb.wiki.write(
                "projects/japan-sprint",
                body=(
                    "# Japan Universal Design Sprint\n\n"
                    "Led by [[person:nadia-okafor|Nadia]] in Kyoto [cite:session/2026-08-12].\n"
                    "See also [[projects/tokyo-pilot]].\n"
                    "```\n"
                    "[[ignored:code-block]] [cite:ignored-source]\n"
                    "```\n"
                    "Inline `[[ignored:inline]]` should not link.\n"
                ),
                tags=["design", "japan"],
                source="dream",
            )
            self.assertIsInstance(p1, WikiPage)
            self.assertEqual(p1.path, "projects/japan-sprint")
            self.assertEqual(p1.title, "Japan Universal Design Sprint")
            self.assertEqual(p1.folder, "projects")
            self.assertIn("Led by [[person:nadia-okafor|Nadia]]", p1.summary)
            self.assertEqual(p1.tags, ["design", "japan"])
            # Fenced/inline code blocks ignored!
            self.assertEqual(p1.links, ["person:nadia-okafor", "projects/tokyo-pilot"])
            self.assertEqual(p1.citations, ["session/2026-08-12"])
            self.assertEqual(p1.resolved_links, [nadia.id])

            # Second page linking back to first page by wiki path
            p2 = kb.wiki.write(
                "projects/tokyo-pilot",
                body="# Tokyo Pilot\n\nFollow-up to [[projects/japan-sprint]] with [[Nadia Okafor]].\n",
            )
            self.assertEqual(p2.resolved_links, sorted([nadia.id, p1.id]))

            # Nested folder & root page
            kb.wiki.write("projects/archive/2025-q4", body="# Q4 Archive\n\nOld sprint notes.\n")
            kb.wiki.write("overview", body="# Overview\n\nTop-level workspace map.\n")

            # Backlinks (by path and by entity id)
            self.assertEqual([p.path for p in kb.wiki.backlinks("projects/japan-sprint")], ["projects/tokyo-pilot"])
            self.assertEqual(
                [p.path for p in kb.wiki.backlinks(nadia.id)],
                ["projects/japan-sprint", "projects/tokyo-pilot"],
            )

            # Evidence recorded in ol_evidence referencing real ol_source_version
            ev_rows = kb.db.fetchall(
                "SELECT source_id, version_id FROM ol_evidence WHERE namespace = ? AND target_id = ?",
                (kb.namespace, p1.id),
            )
            self.assertEqual(len(ev_rows), 1)
            self.assertEqual(ev_rows[0]["source_id"], "session/2026-08-12")
            self.assertFalse(str(ev_rows[0]["version_id"]).startswith("cite:"))

            # ls non-recursive at root -> dir + page
            root_ls = kb.wiki.ls()
            self.assertEqual([(e.kind, e.path) for e in root_ls], [("dir", "projects/"), ("page", "overview")])
            self.assertIsInstance(root_ls[0], WikiEntry)

            # ls non-recursive under projects/
            proj_ls = kb.wiki.ls("projects/")
            self.assertEqual(
                [(e.kind, e.path) for e in proj_ls],
                [
                    ("dir", "projects/archive/"),
                    ("page", "projects/japan-sprint"),
                    ("page", "projects/tokyo-pilot"),
                ],
            )

            # ls recursive
            rec = kb.wiki.ls("projects", recursive=True)
            self.assertEqual(
                [e.path for e in rec],
                ["projects/archive/2025-q4", "projects/japan-sprint", "projects/tokyo-pilot"],
            )

            # glob
            globbed = kb.wiki.glob("projects/*.md")
            self.assertEqual([p.path for p in globbed], ["projects/archive/2025-q4", "projects/japan-sprint", "projects/tokyo-pilot"])
            self.assertEqual([p.path for p in kb.wiki.glob("projects/japan-*")], ["projects/japan-sprint"])

            # grep across pages, entities, and sessions
            hits = kb.wiki.grep("Kyoto")
            self.assertEqual(len(hits), 1)
            self.assertIsInstance(hits[0], WikiHit)
            self.assertEqual(hits[0].path, "projects/japan-sprint")
            self.assertEqual(hits[0].line, 3)

            all_hits = kb.wiki.grep("wayfinding", include_entities=True, include_sessions=True)
            self.assertTrue(any(h.kind == "session" and "session/2026-08-12" in h.path for h in all_hits))

            ent_hits = kb.wiki.grep("Product Lead", include_entities=True)
            self.assertTrue(any(h.kind == "entity" and h.id == nadia.id for h in ent_hits))

            regex_hits = kb.wiki.grep(r"Q4\s+Archive", regex=True)
            self.assertEqual([h.path for h in regex_hits], ["projects/archive/2025-q4"])

            # delete archives page and retires uncertified outgoing links
            self.assertTrue(kb.wiki.exists("projects/tokyo-pilot"))
            kb.wiki.delete("projects/tokyo-pilot")
            self.assertFalse(kb.wiki.exists("projects/tokyo-pilot"))
            self.assertIsNone(kb.wiki.read("projects/tokyo-pilot"))
            self.assertEqual(kb.wiki.backlinks("projects/japan-sprint"), [])

    def test_certified_link_preservation_and_pin_locks(self):
        with ontolite.open(":memory:") as kb:
            alice = kb.entities.create("Alice", "Person")
            bob = kb.entities.create("Bob", "Person")

            page = kb.wiki.write("team/roster", body="# Roster\n\nCore: [[person:alice]] and [[person:bob]].\n")
            self.assertEqual(page.resolved_links, sorted([alice.id, bob.id]))

            # Certify the LINKS_TO relation to Alice
            rels = kb.relations.list(from_entity=page.id, type="LINKS_TO").items
            alice_rel = [r for r in rels if r.to_entity == alice.id][0]
            kb.relations.certify(alice_rel.id, by="steward:maya")

            # Rewrite removing both links: Bob link retired, certified Alice link MUST survive!
            updated = kb.wiki.write("team/roster", body="# Roster\n\nEmpty draft.\n")
            self.assertEqual(updated.resolved_links, [alice.id])

            # Pin the wiki page body against automated overwrites
            pinned = kb.wiki.pin("team/roster", by="steward:maya")
            self.assertTrue(pinned.pinned)
            self.assertEqual(pinned.pinned_by, "steward:maya")

            blocked = kb.wiki.write("team/roster", body="# Roster\n\nAutomated overwrite attempt [cite:bad].\n")
            self.assertIn("Empty draft.", blocked.body)
            self.assertTrue(any(w.code == "property_pinned" for w in blocked.warnings))
            self.assertEqual(blocked.citations, [])

            # Explicit override_pins=True succeeds
            overridden = kb.wiki.write(
                "team/roster",
                body="# Roster\n\nApproved update [cite:review-1].\n",
                override_pins=True,
            )
            self.assertIn("Approved update", overridden.body)
            self.assertEqual(overridden.citations, ["review-1"])

            unpinned = kb.wiki.unpin("team/roster")
            self.assertFalse(unpinned.pinned)

    def test_bitemporal_history_and_temporal_kb_wiki(self):
        clock_val = ["2026-01-01T00:00:00Z"]
        with ontolite.open(":memory:", clock=lambda: clock_val[0]) as kb:
            kb.wiki.write("guides/deploy", body="# Deploy\n\nVersion 1: blue/green.\n")
            clock_val[0] = "2026-02-01T00:00:00Z"
            kb.wiki.write("guides/deploy", body="# Deploy\n\nVersion 2: canary rollout.\n")

            hist = kb.wiki.history("guides/deploy")
            self.assertEqual(len(hist), 2)
            self.assertIn("Version 2", hist[0].body)
            self.assertIn("Version 1", hist[1].body)

            jan = kb.at(as_of="2026-01-15T00:00:00Z")
            old_page = jan.wiki.read("guides/deploy")
            self.assertIsNotNone(old_page)
            self.assertIn("Version 1", old_page.body)
            self.assertEqual([e.path for e in jan.wiki.ls("guides")], ["guides/deploy"])
            self.assertEqual(len(jan.wiki.grep("blue/green")), 1)
            self.assertEqual(len(jan.wiki.grep("canary")), 0)

            with self.assertRaises(ValidationError) as ro_err:
                jan.wiki.write("guides/deploy", body="nope")
            self.assertEqual(ro_err.exception.code, "read_only")

    def test_dream_staging_branch_with_wiki_and_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "main.db"
            branch_path = Path(tmp) / "dream.db"
            with ontolite.open(db_path) as kb:
                kb.wiki.write("notes/locked", body="# Locked\n\nHuman verified truth.\n")
                kb.wiki.pin("notes/locked", by="steward:maya")

                with kb.branches.create("dream-2026-12-02", path=branch_path) as br:
                    br.wiki.write("projects/new-idea", body="# New Idea\n\nSynthesized by dream agent [cite:s-1].\n")
                    # Simulate branch editing locked page with override on staging
                    br.wiki.write("notes/locked", body="# Locked\n\nDream attempted rewrite.\n", override_pins=True)

                    diff = br.diff()
                    self.assertIn(wiki_page_id("projects/new-idea"), diff.entities_created)
                    self.assertTrue(any(c.kind == "pinned_field" for c in diff.conflicts))

                    with self.assertRaises(ConflictError):
                        br.promote(on_conflict="raise")

                    res = br.promote(on_conflict="respect_locks", actor="dream")
                    self.assertTrue(res.applied)
                    self.assertGreaterEqual(len(res.skipped_locks), 1)

                # New page promoted, locked page preserved!
                promoted_new = kb.wiki.read("projects/new-idea")
                self.assertIsNotNone(promoted_new)
                self.assertIn("Synthesized by dream agent", promoted_new.body)
                locked = kb.wiki.read("notes/locked")
                self.assertIn("Human verified truth.", locked.body)

    def test_wiki_index_and_brain_3layer_materialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            with ontolite.open(":memory:") as kb:
                alice = kb.entities.create("Alice Chen", "Person", props={"role": "Architect", "event_date": "2026-05-01"})
                kb.insert.text("Alice Chen leads the zero-trust migration.", source_id="session/arch-01")
                kb.preferences.create(alice.id, "editor", "neovim", stance="preference")
                kb.decisions.create("Adopt SQLite WAL", rationale="Single-file ACID simplicity", status="accepted")
                kb.comments.add(alice.id, "Confirmed architecture owner.", by="steward:maya")
                kb.wiki.write(
                    "architecture/zero-trust",
                    body="# Zero Trust\n\nOwner: [[person:alice-chen]] [cite:session/arch-01].\n",
                    tags=["security"],
                )
                kb.wiki.pin("architecture/zero-trust", by="steward:maya")

                # L0 Knowledge Map (Markdown & dict)
                md_index = kb.wiki.index()
                self.assertIn("# Knowledge Map", md_index)
                self.assertIn("architecture/zero-trust", md_index)
                self.assertIn("[pinned]", md_index)
                self.assertIn("Person", md_index)
                self.assertIn("Adopt SQLite WAL", md_index)
                self.assertIn("session/arch-01", md_index)

                dict_index = kb.wiki.index(format="dict")
                self.assertEqual(len(dict_index["wiki_pages"]), 1)
                self.assertEqual(dict_index["notes"]["decisions"], 1)
                self.assertIn("session/arch-01", dict_index["sessions"])

                # Materialize 3-layer Brain filesystem tree
                mem_dir = Path(tmp) / "memory"
                mem_dir.mkdir(parents=True, exist_ok=True)
                human_note = mem_dir / "scratchpad.md"
                human_note.write_text("# My Hand-Written Note\nKeep forever.\n", encoding="utf-8")

                summary = kb.wiki.materialize(mem_dir)
                self.assertEqual(summary["layout"], "brain")
                self.assertEqual(summary["wiki_pages_exported"], 1)
                self.assertGreaterEqual(summary["entities_exported"], 1)
                self.assertEqual(summary["sessions_exported"], 1)

                # Verify 3 layers exist!
                self.assertTrue((mem_dir / "index.md").exists())
                self.assertTrue((mem_dir / "knowledge" / "architecture" / "zero-trust.md").exists())
                self.assertTrue((mem_dir / "knowledge" / "Person" / "alice-chen.md").exists())
                self.assertTrue((mem_dir / "notes" / "preferences.md").exists())
                self.assertTrue((mem_dir / "notes" / "decisions.md").exists())
                self.assertTrue((mem_dir / "notes" / "comments.md").exists())
                self.assertTrue((mem_dir / "sessions" / "index.md").exists())
                self.assertTrue((mem_dir / "sessions" / "session-arch-01.md").exists())

                # Verify [cite:1] evidence footnote links down to sessions/!
                zt_md = (mem_dir / "knowledge" / "architecture" / "zero-trust.md").read_text(encoding="utf-8")
                self.assertIn("## Evidence & Citations", zt_md)
                self.assertIn("[cite:1]", zt_md)
                self.assertIn("[[sessions/session-arch-01|session/arch-01]]", zt_md)

                # Re-materialize with clean=True preserves human-authored note
                kb.wiki.materialize(mem_dir, clean=True)
                self.assertTrue(human_note.exists())
                self.assertIn("Keep forever.", human_note.read_text(encoding="utf-8"))

    def test_mcp_wiki_tools_resource_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "wiki.db"
            mat_dir = Path(tmp) / "materialized"

            # MCP resource + tools
            with ontolite.open(db_path) as kb:
                created = handle(
                    kb,
                    "wiki_write",
                    {"path": "guides/mcp", "body": "# MCP Guide\n\nUse `ontolite://index` first [cite:docs-1].\n"},
                    toolset="agent",
                )
                self.assertEqual(created.path, "guides/mcp")

                listed = handle(kb, "wiki_ls", {"prefix": "guides"}, toolset="agent")
                self.assertEqual([e.path for e in listed], ["guides/mcp"])

                hits = handle(kb, "wiki_grep", {"query": "ontolite://index"}, toolset="agent")
                self.assertEqual(len(hits), 1)

                # Guardrails: --no-certify blocks wiki_pin; readonly blocks wiki_write
                with self.assertRaises(OntoliteError) as cert_err:
                    handle(kb, "wiki_pin", {"path": "guides/mcp", "by": "bot"}, no_certify=True)
                self.assertEqual(cert_err.exception.code, "certify_disabled")

                with self.assertRaises(OntoliteError) as ro_err:
                    handle(kb, "wiki_write", {"path": "guides/x", "body": "no"}, toolset="readonly")
                self.assertEqual(ro_err.exception.code, "read_only")

                # MCP ontolite://index resource
                res = _dispatch(
                    kb,
                    {"jsonrpc": "2.0", "id": 10, "method": "resources/read", "params": {"uri": "ontolite://index"}},
                )
                content = res["result"]["contents"][0]
                self.assertEqual(content["mimeType"], "text/markdown")
                self.assertIn("guides/mcp", content["text"])

            # CLI subcommand-first `ontolite wiki ...`
            def _run(argv: list[str]) -> tuple[int, str]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = cli.main(argv)
                return code, buf.getvalue().strip()

            code, out = _run(["wiki", "write", str(db_path), "notes/cli", "--body", "# CLI Note\n\nWritten via CLI.\n"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["path"], "notes/cli")

            code, out = _run(["wiki", "ls", str(db_path), "--recursive"])
            self.assertEqual(code, 0)
            self.assertEqual([e["path"] for e in json.loads(out)], ["guides/mcp", "notes/cli"])

            code, out = _run(["wiki", "grep", str(db_path), "Written via CLI"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)[0]["path"], "notes/cli")

            code, out = _run(["wiki", "index", str(db_path)])
            self.assertEqual(code, 0)
            self.assertIn("# Knowledge Map", out)
            self.assertIn("notes/cli", out)

            code, out = _run(["wiki", "materialize", str(db_path), str(mat_dir)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["layout"], "brain")
            self.assertTrue((mat_dir / "knowledge" / "notes" / "cli.md").exists())


if __name__ == "__main__":
    unittest.main()
