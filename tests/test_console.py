"""Tests for the zero-dependency local web console (`ontolite.console` & `ontolite console`)."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from urllib.request import Request, urlopen

import ontolite
from ontolite import cli
from ontolite.console import ConsoleApp, create_server
from ontolite.viz import export_graph_html, extract_graph, render_graph_html


def _seed_sample_kb(kb: ontolite.KB) -> dict[str, str]:
    kb.schema.define(
        "Fact",
        props={"key": "str", "event_date": "str", "status": "str", "posture": "str"},
        index=["key", "event_date", "status"],
    )
    kb.schema.define(
        "Document",
        props={"bates_number": "str", "doc_type": "str"},
        index=["bates_number"],
    )
    kb.schema.define(
        "Inconsistency",
        props={"key": "str", "severity": "str", "status": "str", "explanation": "str"},
        index=["key", "severity"],
    )
    kb.schema.define_relation("CITED_IN", from_types=["Fact"], to_types=["Document"])
    kb.schema.define_relation("CONFLICTS_WITH", from_types=["Inconsistency"], to_types=["Fact"])
    kb.schema.create_view("Fact")
    kb.schema.create_view("Document")

    doc1 = kb.entities.create(
        "Dressler Warning Email",
        "Document",
        external_ids={"bates": "MFH-0013482"},
        props={"bates_number": "MFH-0013482", "doc_type": "email"},
    )
    doc2 = kb.entities.create(
        "Forensic Audit Report",
        "Document",
        external_ids={"bates": "MFH-0099401"},
        props={"bates_number": "MFH-0099401", "doc_type": "report"},
    )
    f1 = kb.entities.create(
        "Dressler warned Halcyon about routing failures in March 2024",
        "Fact",
        props={"key": "F-001", "event_date": "2024-03-10", "status": "verified", "posture": "favorable"},
        source="email_batch_1",
    )
    f1 = kb.entities.update(f1.id, props={"status": "verified"}, source="partner_review")
    kb.entities.pin(f1.id, ["status"], by="partner:sarah")

    f2 = kb.entities.create(
        "Forensic audit recovered live routing logs in Halcyon backup share",
        "Fact",
        props={"key": "F-002", "event_date": "2025-11-20", "status": "alleged", "posture": "unfavorable"},
        source="audit_batch_2",
    )
    rel1 = kb.relations.create(f1.id, "CITED_IN", doc1.id, props={"page": 2, "quote": "routing failures"})
    kb.relations.certify(rel1.id, by="partner:sarah")
    rel2 = kb.relations.create(f2.id, "CITED_IN", doc2.id, props={"page": 7, "quote": "readable copies"})

    inc = kb.entities.create(
        "Deletion claim contradicted by forensic audit",
        "Inconsistency",
        props={
            "key": "INC-001",
            "severity": "critical",
            "status": "open",
            "explanation": "Certificate claims deletion; audit found copies.",
        },
    )
    kb.relations.create(inc.id, "CONFLICTS_WITH", f2.id)
    kb.entities.reject_duplicate(f1.id, f2.id, reason="Distinct events across years")
    kb.preferences.create(f1.id, "citation_style", "Bluebook", stance="preference")
    kb.decisions.create("Use Bates numbers as canonical exhibit IDs", rationale="Court order", actor="partner:sarah")
    kb.comments.add(f1.id, "Verified directly against exhibit copy", by="partner:sarah")

    return {"doc1": doc1.id, "doc2": doc2.id, "f1": f1.id, "f2": f2.id, "rel1": rel1.id, "rel2": rel2.id, "inc": inc.id}


class ConsoleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "console_test.db"
        self.kb = ontolite.open(self.db_path, level="balanced")
        self.ids = _seed_sample_kb(self.kb)

    def tearDown(self) -> None:
        self.kb.close()
        self._tmp.cleanup()

    def test_html_overview_chronology_entities_conflicts_memory_recall_and_sql(self) -> None:
        app = ConsoleApp(self.kb, actor="partner:sarah", title="Test Matter")

        # 1. HTML UI loads offline with no external CDN script/stylesheet links.
        status, ctype, raw_html = app.dispatch("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        html = raw_html.decode("utf-8")
        self.assertIn("OntoLite Console", html)
        self.assertNotIn("https://cdn", html)
        self.assertNotIn("unpkg.com", html)

        # 2. Overview
        status, _, body = app.dispatch("GET", "/api/overview")
        self.assertEqual(status, 200)
        ov = json.loads(body)
        self.assertEqual(ov["title"], "Test Matter")
        self.assertFalse(ov["read_only"])
        self.assertEqual(ov["counts"]["entities"], 6)
        self.assertEqual(ov["counts"]["pinned_entities"], 1)
        self.assertEqual(ov["counts"]["certified_relations"], 1)
        self.assertEqual(ov["counts"]["inconsistencies"], 1)
        self.assertEqual(ov["counts"]["non_duplicates"], 1)
        self.assertIn("v_fact", ov["views"])

        # 3. Chronology + date window + verified filter
        status, _, body = app.dispatch("GET", "/api/chronology")
        self.assertEqual(status, 200)
        chron = json.loads(body)
        self.assertEqual(chron["count"], 2)
        self.assertEqual([e["key"] for e in chron["entries"]], ["F-001", "F-002"])
        self.assertTrue(chron["entries"][0]["verified"])
        self.assertEqual(chron["entries"][0]["citations"][0]["bates_number"], "MFH-0013482")

        status, _, body = app.dispatch("GET", "/api/chronology?date_from=2024-01-01&date_to=2024-12-31&verified=1")
        self.assertEqual(status, 200)
        chron_filtered = json.loads(body)
        self.assertEqual(chron_filtered["count"], 1)
        self.assertEqual(chron_filtered["entries"][0]["key"], "F-001")

        # 4. Entity list + detail drawer payload
        status, _, body = app.dispatch("GET", "/api/entities?type=Fact&q=routing")
        self.assertEqual(status, 200)
        ents = json.loads(body)
        self.assertEqual(ents["count"], 2)

        status, _, body = app.dispatch("GET", f"/api/entities/{self.ids['f1']}")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertEqual(detail["entity"]["id"], self.ids["f1"])
        self.assertGreaterEqual(len(detail["versions"]), 2)
        self.assertEqual(len(detail["outgoing"]), 1)
        self.assertEqual(len(detail["comments"]), 1)

        # 5. Conflicts, NonDuplicate, Audit & Memory
        status, _, body = app.dispatch("GET", "/api/conflicts")
        self.assertEqual(status, 200)
        conf = json.loads(body)
        self.assertEqual(len(conf["inconsistencies"]), 1)
        self.assertEqual(len(conf["rejected_duplicates"]), 1)

        status, _, body = app.dispatch("GET", "/api/memory")
        self.assertEqual(status, 200)
        mem = json.loads(body)
        self.assertEqual(len(mem["preferences"]), 1)
        self.assertEqual(len(mem["decisions"]), 1)

        # 6. Hybrid recall
        status, _, body = app.dispatch("GET", "/api/recall?q=routing+failures+Dressler")
        self.assertEqual(status, 200)
        rec = json.loads(body)
        self.assertIn("entities", rec)
        self.assertGreaterEqual(len(rec["entities"]), 1)

        # 7. Sandboxed SQL allows view SELECT and blocks mutating statements
        status, _, body = app.dispatch("POST", "/api/sql", {"query": "SELECT key, status FROM v_fact ORDER BY key"})
        self.assertEqual(status, 200)
        sql_res = json.loads(body)
        self.assertEqual(sql_res["count"], 2)
        self.assertEqual(sql_res["rows"][0]["key"], "F-001")

        status, _, body = app.dispatch("POST", "/api/sql", {"query": "DELETE FROM ol_entity"})
        self.assertIn(status, (400, 403))

    def test_mutations_and_read_only_mode(self) -> None:
        ro_app = ConsoleApp(self.kb, read_only=True)
        for path, payload in (
            (f"/api/entities/{self.ids['f2']}/pin", {"fields": ["status"]}),
            (f"/api/entities/{self.ids['f2']}/unpin", {"fields": ["status"]}),
            (f"/api/entities/{self.ids['f2']}/comments", {"body": "blocked"}),
            (f"/api/relations/{self.ids['rel2']}/certify", {}),
            (f"/api/relations/{self.ids['rel2']}/uncertify", {}),
        ):
            status, _, body = ro_app.dispatch("POST", path, payload)
            self.assertEqual(status, 403, f"expected 403 on {path}")
            self.assertEqual(json.loads(body)["code"], "read_only")

        rw_app = ConsoleApp(self.kb, read_only=False, actor="partner:sarah")
        status, _, body = rw_app.dispatch("POST", f"/api/entities/{self.ids['f2']}/pin", {"fields": ["status"]})
        self.assertEqual(status, 200)
        self.assertIn("status", json.loads(body)["pinned_props"])

        status, _, body = rw_app.dispatch("POST", f"/api/entities/{self.ids['f2']}/unpin", {"fields": ["status"]})
        self.assertEqual(status, 200)
        self.assertNotIn("status", json.loads(body)["pinned_props"])

        status, _, body = rw_app.dispatch("POST", f"/api/relations/{self.ids['rel2']}/certify", {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["certified_by"], "partner:sarah")

        status, _, body = rw_app.dispatch("POST", f"/api/relations/{self.ids['rel2']}/uncertify", {})
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(body)["certified_by"])

        status, _, body = rw_app.dispatch("POST", f"/api/entities/{self.ids['f2']}/comments", {"body": "Checked exhibit"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["body"], "Checked exhibit")

    def test_live_http_server_roundtrip(self) -> None:
        # Open the KB inside the server thread to match SQLite thread affinity.
        ready = threading.Event()
        holder: dict[str, object] = {}

        def _run() -> None:
            with ontolite.open(self.db_path, level="balanced") as thread_kb:
                srv = create_server(thread_kb, host="127.0.0.1", port=0, read_only=True)
                holder["server"] = srv
                holder["port"] = srv.server_address[1]
                ready.set()
                srv.serve_forever(poll_interval=0.05)
                srv.server_close()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        self.assertTrue(ready.wait(timeout=5.0))
        port = int(holder["port"])  # type: ignore[arg-type]
        try:
            with urlopen(f"http://127.0.0.1:{port}/api/overview", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["counts"]["entities"], 6)
            req = Request(
                f"http://127.0.0.1:{port}/api/sql",
                data=json.dumps({"query": "SELECT COUNT(*) AS n FROM v_fact"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["rows"][0]["n"], 2)
        finally:
            holder["server"].shutdown()  # type: ignore[union-attr]
            t.join(timeout=5.0)

    def test_viz_instance_graph_repr_html_and_cli_export(self) -> None:
        app = ConsoleApp(self.kb, actor="partner:sarah")

        # 1. /api/graph full & centered
        status, _, body = app.dispatch("GET", "/api/graph")
        self.assertEqual(status, 200)
        g_full = json.loads(body)
        self.assertEqual(g_full["node_count"], 6)
        self.assertGreaterEqual(g_full["edge_count"], 3)

        status, _, body = app.dispatch("GET", f"/api/graph?center={self.ids['f1']}&depth=1")
        self.assertEqual(status, 200)
        g_center = json.loads(body)
        self.assertEqual(g_center["center_id"], self.ids["f1"])
        self.assertEqual(g_center["node_count"], 2)  # f1 + doc1
        self.assertEqual(g_center["edge_count"], 1)

        # 2. /api/graph.html standalone offline export
        status, ctype, raw_html = app.dispatch("GET", "/api/graph.html")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        doc = raw_html.decode("utf-8")
        self.assertIn("<!doctype html>", doc.lower())
        self.assertIn("MFH-0013482", doc)
        self.assertNotIn("https://cdn", doc)

        # 3. Jupyter _repr_html_() on Neighborhood and Retrieval (unique IDs, embedded fragment)
        nb = self.kb.neighborhood(self.ids["f1"])
        nb_html_1 = nb._repr_html_()
        nb_html_2 = nb._repr_html_()
        self.assertIn("olviz_", nb_html_1)
        self.assertNotIn("<!doctype html>", nb_html_1.lower())
        self.assertNotEqual(nb_html_1[:32], nb_html_2[:32])

        ret = self.kb.retrieve("routing failures Dressler")
        ret_html = ret._repr_html_()
        self.assertIn("OntoLite Retrieval", ret_html)

        # 4. export_graph_html + CLI export-html
        out_a = Path(self._tmp.name) / "graph_a.html"
        saved = export_graph_html(self.kb, out_a, center_id=self.ids["f1"], depth=1, title="Dressler Subgraph")
        self.assertEqual(saved, str(out_a))
        self.assertIn("Dressler Subgraph", out_a.read_text(encoding="utf-8"))

        out_b = Path(self._tmp.name) / "graph_b.html"
        with redirect_stdout(io.StringIO()):
            rc = cli.main([str(self.db_path), "export-html", str(out_b), "--center", self.ids["f1"], "--depth", "1"])
        self.assertEqual(rc, 0)
        self.assertTrue(out_b.exists())
        self.assertIn("MFH-0013482", out_b.read_text(encoding="utf-8"))

        # 5. Direct extract_graph / render_graph_html smoke check
        self.assertEqual(extract_graph(nb)["node_count"], 2)
        self.assertIn("olviz_", render_graph_html(ret, embedded=True))


if __name__ == "__main__":
    unittest.main()
