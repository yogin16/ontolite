"""Offline tests for agent-first MCP batteries, bundled YAML presets, CLI init/ingest/review, and PEP 649 typing."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import ontolite
from ontolite import cli
from ontolite._typing import own_annotations
from ontolite.models import OntoliteError, ValidationError
from ontolite.presets import apply_preset, list_presets, load_preset, render_mcp_config
from ontolite.tools import AGENT_TOOLS, _dispatch, default_registry, handle, serve, tool_specs


class _FakeStdioBuffer:
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


class AgentBatteriesTest(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, dict | list | str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        raw = out.getvalue().strip() or err.getvalue().strip()
        try:
            return code, json.loads(raw) if raw else ""
        except json.JSONDecodeError:
            return code, raw

    def test_bundled_presets_load_apply_and_views(self):
        presets = list_presets()
        names = {p["name"] for p in presets}
        self.assertEqual(names, {"coding-agent", "agent-memory", "research", "ops-ledger"})

        for name in sorted(names):
            with ontolite.open(":memory:") as kb:
                summary = apply_preset(kb, name)
                self.assertEqual(summary["preset"], name)
                self.assertGreaterEqual(len(summary["views"]), 4)
                self.assertEqual(kb.meta.get("preset"), name)
                # Idempotent re-apply
                again = apply_preset(kb, name)
                self.assertEqual(again["views"], summary["views"])
                # Every created view is queryable under the read-only authorizer
                for view in summary["views"]:
                    rows = kb.sql(f"SELECT id, name FROM {view}")
                    self.assertEqual(rows, [])

        # External custom YAML preset file works identically
        with tempfile.TemporaryDirectory() as tmp:
            custom_yaml = Path(tmp) / "custom.yaml"
            custom_yaml.write_text(
                "name: custom-team\n"
                "description: Custom test preset\n"
                "schema:\n"
                "  entities:\n"
                "    - type: Widget\n"
                "      props:\n"
                "        sku: string\n"
                "      identity_fields: [sku]\n"
                "views: [Widget]\n",
                encoding="utf-8",
            )
            loaded = load_preset(custom_yaml)
            self.assertEqual(loaded["name"], "custom-team")
            with ontolite.open(":memory:") as kb:
                res = apply_preset(kb, custom_yaml)
                self.assertEqual(res["views"], ["v_widget"])
                self.assertIn("sku", kb.catalog.identity_fields("Widget"))

        with self.assertRaises(ValidationError) as bad:
            load_preset("does-not-exist")
        self.assertEqual(bad.exception.code, "unknown_preset")

    def test_agent_verbs_resources_guardrails_and_framework_exporters(self):
        with ontolite.open(":memory:") as kb:
            apply_preset(kb, "coding-agent")

            # Agent toolset exposes focused 10-tool subset
            agent_specs = tool_specs(toolset="agent")
            self.assertEqual({s["name"] for s in agent_specs}, set(AGENT_TOOLS))
            self.assertEqual(len(agent_specs), len(AGENT_TOOLS))

            # OpenAI and Anthropic zero-dep exporters
            oai = default_registry.to_openai_tools(toolset="agent", no_certify=True, no_delete=True)
            self.assertEqual(len(oai), len(AGENT_TOOLS))
            self.assertEqual(oai[0]["type"], "function")
            self.assertIn("parameters", oai[0]["function"])

            anth = default_registry.to_anthropic_tools(toolset="agent", no_certify=True, no_delete=True)
            self.assertEqual(len(anth), len(AGENT_TOOLS))
            self.assertIn("input_schema", anth[0])

            # Remember all 5 kinds with --actor provenance stamping
            fact_res = handle(
                kb,
                "remember",
                {
                    "kind": "fact",
                    "entity_type": "Module",
                    "entity_name": "Auth Service",
                    "props": {"path": "src/auth.py", "role": "JWT verification", "status": "active"},
                },
                toolset="agent",
                actor="agent:cursor",
                no_certify=True,
                no_delete=True,
            )
            self.assertEqual(len(fact_res.entities), 1)
            mod_id = fact_res.entities[0].id

            pref = handle(
                kb,
                "remember",
                {"kind": "preference", "key": "test_runner", "value": "python3 -m unittest"},
                toolset="agent",
                actor="agent:cursor",
            )
            self.assertEqual(pref.key, "test_runner")

            dec = handle(
                kb,
                "remember",
                {
                    "kind": "decision",
                    "title": "Use SQLite JSON TEXT",
                    "rationale": "Preserves SQLite 3.38+ compatibility",
                },
                toolset="agent",
                actor="agent:cursor",
            )
            self.assertEqual(dec.title, "Use SQLite JSON TEXT")

            note = handle(
                kb,
                "remember",
                {"kind": "note", "entity_id": mod_id, "content": "Needs rate-limit test coverage"},
                toolset="agent",
                actor="agent:cursor",
            )
            self.assertEqual(note.by, "agent:cursor")

            txt = handle(
                kb,
                "remember",
                {"kind": "text", "content": "Alice owns Auth Service."},
                toolset="agent",
                actor="agent:cursor",
            )
            self.assertIsNotNone(txt)

            # Audit trail captured agent writes
            mcp_audits = kb.audit.list(stage="mcp").items
            self.assertGreaterEqual(len(mcp_audits), 5)
            self.assertEqual(mcp_audits[0].reason, "agent:cursor")

            # Brief, Recall (with budget truncation), Schema inspect, SQL query, Neighborhood
            briefing = handle(kb, "brief", {"topic": "Auth Service"}, toolset="agent")
            self.assertEqual(briefing["preset"], "coding-agent")
            self.assertGreaterEqual(len(briefing["preferences"]), 1)
            self.assertGreaterEqual(len(briefing["decisions"]), 1)

            recalled = handle(kb, "recall", {"question": "Auth Service", "budget_chars": 25}, toolset="agent")
            self.assertIn(recalled["answerable"], {"answerable", "partial", "uncertain", "unanswerable"})
            self.assertLessEqual(len(recalled["context"]), 25)

            schema_info = handle(kb, "schema_inspect", {}, toolset="agent")
            self.assertEqual(schema_info["preset"], "coding-agent")
            self.assertIn("v_module", schema_info["views"])
            self.assertEqual(schema_info["entity_counts"]["Module"], 1)

            sql_rows = handle(kb, "sql_query", {"query": "SELECT name, path FROM v_module"}, toolset="agent")
            self.assertEqual(sql_rows, [{"name": "Auth Service", "path": "src/auth.py"}])

            hood = handle(kb, "neighborhood", {"entity_id": mod_id}, toolset="agent")
            self.assertEqual(hood.entity.id, mod_id)

            # Guardrails: --no-certify, --no-delete, toolset='agent', toolset='readonly'
            with self.assertRaises(OntoliteError) as no_cert:
                handle(kb, "certify", {"id": "rel:1", "by": "agent:cursor"}, no_certify=True)
            self.assertEqual(no_cert.exception.code, "certify_disabled")

            with self.assertRaises(OntoliteError) as no_pin:
                handle(kb, "entity_pin", {"id": mod_id, "fields": ["status"], "by": "agent"}, no_certify=True)
            self.assertEqual(no_pin.exception.code, "certify_disabled")

            with self.assertRaises(OntoliteError) as no_del:
                handle(kb, "entity_delete", {"id": mod_id}, no_delete=True)
            self.assertEqual(no_del.exception.code, "delete_disabled")

            with self.assertRaises(OntoliteError) as not_in_agent:
                handle(kb, "entity_delete", {"id": mod_id}, toolset="agent")
            self.assertEqual(not_in_agent.exception.code, "tool_not_in_toolset")

            with self.assertRaises(OntoliteError) as ro_err:
                handle(kb, "remember", {"kind": "text", "content": "nope"}, toolset="readonly")
            self.assertEqual(ro_err.exception.code, "read_only")

            # MCP initialize instructions + resources/list + resources/read
            init_resp = _dispatch(kb, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertIn("resources", init_resp["result"]["capabilities"])
            self.assertIn("brief", init_resp["result"]["instructions"])

            res_list = _dispatch(kb, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
            uris = {r["uri"] for r in res_list["result"]["resources"]}
            self.assertEqual(
                uris,
                {
                    "ontolite://index",
                    "ontolite://schema",
                    "ontolite://preferences",
                    "ontolite://decisions",
                    "ontolite://conflicts",
                },
            )
            for uri in sorted(uris):
                read_resp = _dispatch(kb, {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": uri}})
                contents = read_resp["result"]["contents"]
                self.assertEqual(len(contents), 1)
                self.assertEqual(contents[0]["uri"], uri)
                if contents[0]["mimeType"] == "application/json":
                    parsed = json.loads(contents[0]["text"])
                    self.assertIsNotNone(parsed)
                else:
                    self.assertEqual(contents[0]["mimeType"], "text/markdown")
                    self.assertIn("# Knowledge Map", contents[0]["text"])

    def test_mcp_stdio_mirrors_ndjson_and_content_length_framing(self):
        with ontolite.open(":memory:") as kb:
            # 1. NDJSON in -> NDJSON out
            ndjson_in = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
            fake_in = _FakeStdioBuffer(ndjson_in.encode("utf-8"))
            fake_out = _FakeStdioBuffer(b"")
            with mock.patch.object(sys, "stdin", fake_in), mock.patch.object(sys, "stdout", fake_out):
                serve(kb, toolset="agent")
            raw_out = fake_out.buffer.getvalue().decode("utf-8")
            self.assertFalse(raw_out.startswith("Content-Length:"))
            self.assertTrue(raw_out.endswith("\n"))
            self.assertEqual(json.loads(raw_out.strip())["id"], 1)

            # 2. Content-Length in -> Content-Length out
            req_body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
            framed_in = f"Content-Length: {len(req_body)}\r\n\r\n".encode("ascii") + req_body
            fake_in2 = _FakeStdioBuffer(framed_in)
            fake_out2 = _FakeStdioBuffer(b"")
            with mock.patch.object(sys, "stdin", fake_in2), mock.patch.object(sys, "stdout", fake_out2):
                serve(kb, toolset="agent")
            raw_out2 = fake_out2.buffer.getvalue().decode("utf-8")
            self.assertTrue(raw_out2.startswith("Content-Length: "))
            _, body_part = raw_out2.split("\r\n\r\n", 1)
            self.assertEqual(json.loads(body_part)["id"], 2)

    def test_cli_init_ingest_review_and_memory_commands(self):
        code, listed = self._run_cli(["init", "--list-presets"])
        self.assertEqual(code, 0)
        self.assertEqual({p["name"] for p in listed["presets"]}, {"coding-agent", "agent-memory", "research", "ops-ledger"})

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / ".ontolite" / "memory.db")
            cfg_path = str(Path(tmp) / "ontolite.yaml")
            docs_dir = Path(tmp) / "docs"
            docs_dir.mkdir()
            (docs_dir / "architecture.md").write_text(
                "# Payment Architecture\n\n"
                "Billing Service depends on Ledger Engine for settlement.\n\n"
                "## Invariants\n\n"
                "Never mutate historical ledger entries.\n",
                encoding="utf-8",
            )

            # 1. ontolite init with preset + starter config + Cursor MCP snippet
            code, init_out = self._run_cli(
                [
                    "init",
                    db_path,
                    "--preset",
                    "coding-agent",
                    "--write-config",
                    cfg_path,
                    "--mcp",
                    "cursor",
                    "--actor",
                    "agent:cursor",
                ]
            )
            self.assertEqual(code, 0)
            self.assertEqual(init_out["preset"]["preset"], "coding-agent")
            self.assertTrue(Path(cfg_path).is_file())
            self.assertEqual(init_out["mcp"]["client"], "cursor")
            self.assertIn("--no-certify", init_out["mcp"]["json"]["mcpServers"]["ontolite"]["args"])
            self.assertIn("--no-delete", init_out["mcp"]["json"]["mcpServers"]["ontolite"]["args"])

            # Codex MCP config snippet renders valid TOML
            codex_cfg = render_mcp_config(db_path, client="codex", actor="agent:codex")
            self.assertIn("[mcp_servers.ontolite]", codex_cfg["toml"])
            self.assertIn("--actor", codex_cfg["toml"])

            # 2. ontolite <db> ingest ./docs (idempotent)
            code, ing = self._run_cli([db_path, "ingest", str(docs_dir)])
            self.assertEqual(code, 0)
            self.assertEqual(ing["files_ingested"], 1)
            self.assertGreaterEqual(ing["total_entities"], 1)

            # 3. CLI preferences, decisions, schema inspect, sql
            code, pref = self._run_cli([db_path, "preferences", "create", "user:dev", "style", "concise"])
            self.assertEqual(code, 0)
            self.assertEqual(pref["key"], "style")

            code, dec = self._run_cli(
                [db_path, "decisions", "create", "Keep zero deps", "--rationale", "Fast install", "--actor", "user:dev"]
            )
            self.assertEqual(code, 0)
            self.assertEqual(dec["title"], "Keep zero deps")

            code, sch = self._run_cli([db_path, "schema", "inspect"])
            self.assertEqual(code, 0)
            self.assertEqual(sch["preset"], "coding-agent")

            code, rows = self._run_cli([db_path, "sql", "SELECT name FROM entities WHERE type = 'Document'"])
            self.assertEqual(code, 0)
            self.assertEqual(rows[0]["name"], "Payment Architecture")

            # 4. ontolite <db> review --propose-schema
            code, rev = self._run_cli([db_path, "review", "--since", "1970-01-01T00:00:00Z", "--propose-schema"])
            self.assertEqual(code, 0)
            self.assertEqual(rev["preset"], "coding-agent")
            self.assertGreaterEqual(len(rev["preferences"]["items"]), 1)
            self.assertGreaterEqual(len(rev["decisions"]["items"]), 1)
            self.assertIn("schema_proposal", rev)

    def test_open_with_preset_and_python_simple_verbs(self):
        with ontolite.open(":memory:", preset="coding-agent") as kb:
            self.assertEqual(kb.meta.get("preset"), "coding-agent")
            self.assertEqual(kb.contradiction, "supersede")
            kb.remember("Use SQLite JSON TEXT for 3.38+ compatibility", kind="decision", title="Storage format")
            kb.remember("python3 -m unittest", kind="preference", key="test_runner")
            kb.remember(
                entity_type="Module",
                entity_name="Auth Service",
                props={"path": "src/auth.py", "status": "active"},
            )
            brief = kb.brief("Auth Service")
            self.assertEqual(brief["preset"], "coding-agent")
            self.assertGreaterEqual(len(brief["preferences"]), 1)
            self.assertGreaterEqual(len(brief["decisions"]), 1)
            recalled = kb.recall("Auth Service", budget_chars=500)
            self.assertIn("Auth Service", recalled["context"])

    def test_pep649_own_annotations_compatibility(self):
        class Base:
            base_field: str

        class Child(Base):
            pass

        class Derived(Base):
            own_field: int

        self.assertEqual(own_annotations(Base), {"base_field": "str"})
        self.assertEqual(own_annotations(Child), {})
        self.assertEqual(own_annotations(Derived), {"own_field": "int"})

        # Simulate Python 3.14 PEP 649 deferred __annotate__ via mocked annotationlib
        class DeferredModel:
            __annotate__ = staticmethod(lambda _fmt: {"sku": str, "qty": int})

        class FakeFormat:
            FORWARDREF = 2
            STRING = 3

        fake_annotationlib = types.SimpleNamespace(
            Format=FakeFormat,
            get_annotations=lambda obj, format=None: obj.__annotate__(format),
        )
        with mock.patch("ontolite._typing._annotationlib", fake_annotationlib):
            self.assertEqual(own_annotations(DeferredModel), {"sku": str, "qty": int})

    def test_multi_operator_range_where_and_chained_merge(self):
        schema = {
            "entities": [
                {
                    "name": "Event",
                    "props": {"event_date": "string", "score": "integer"},
                    "index": ["event_date", "score"],
                }
            ]
        }
        with ontolite.open(":memory:", schema=schema) as kb:
            kb.entities.create("Early", "Event", props={"event_date": "2023-03-12", "score": 10})
            kb.entities.create("Mid", "Event", props={"event_date": "2024-03-14", "score": 50})
            kb.entities.create("Late", "Event", props={"event_date": "2025-10-14", "score": 90})

            # Single-call multi-operator date & numeric ranges
            in_2024 = kb.entities.of("Event").where(event_date={">=": "2024-01-01", "<=": "2024-12-31"}).all()
            self.assertEqual([e.name for e in in_2024], ["Mid"])

            mid_scores = kb.entities.of("Event").where(score={">": 10, "<": 90}).all()
            self.assertEqual([e.name for e in mid_scores], ["Mid"])

            # Chained .where() on the same field merges operator dicts instead of overwriting
            chained = (
                kb.entities.of("Event")
                .where(event_date={">=": "2023-01-01"})
                .where(event_date={"<=": "2024-12-31"})
                .order_by("event_date")
                .all()
            )
            self.assertEqual([e.name for e in chained], ["Early", "Mid"])

            with self.assertRaises(ValidationError) as empty_ops:
                kb.entities.of("Event").where(event_date={}).all()
            self.assertEqual(empty_ops.exception.code, "invalid_where")


if __name__ == "__main__":
    unittest.main()
