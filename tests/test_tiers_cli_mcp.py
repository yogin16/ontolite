"""Offline tests for tier ceilings, cap policy, TierConfig, CLI tier flags, MCP tools, and zero threads."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Annotated, Optional
from unittest import mock

import ontolite
from ontolite.cli import main
from ontolite.models import OntoliteError, ValidationError, plain
from ontolite.protocols import (
    AnswerabilityChecker,
    ContradictionResolver,
    Extractor,
    QueryPlanner,
    Reranker,
    Resolver,
    Seeder,
    Stage,
    TierLevel,
    Traverser,
)
from ontolite.stages import StageRegistry, stages
from ontolite.tiers import STAGE_MODES, TierConfig
from ontolite.tools import TOOLS, EnumValues, ToolRegistry, _dispatch, default_registry, handle, tool_specs
from _helpers import DeterministicEmbedder, kb


class TiersCliMcpTest(unittest.TestCase):
    def test_tier_ceilings_cap_policy_config_cli_mcp_and_zero_threads(self):
        before_threads = threading.active_count()

        with self.assertRaises(ValidationError) as bad:
            kb(level="turbo")
        self.assertEqual(bad.exception.code, "invalid_tier")

        with self.assertRaises(ValidationError) as bad_stage:
            kb(resolver="magic")
        self.assertEqual(bad_stage.exception.code, "invalid_tier")

        with self.assertRaises(ValidationError) as capped:
            kb(max_tier="balanced", extraction="llm")
        self.assertEqual(capped.exception.code, "tier_capped")

        with kb(max_tier="light") as graph:
            with self.assertRaises(ValidationError) as capped_call:
                graph.retrieve("hello", traversal="ppr")
            self.assertEqual(capped_call.exception.code, "tier_capped")

        with kb(max_tier="balanced", cap_policy="downgrade", extraction="llm", resolver="llm") as graph:
            self.assertEqual(graph.tiers["extraction"], "rules")
            self.assertEqual(graph.tiers["resolver"], "fuzzy")

        cfg = TierConfig.resolve(level="semantic", traversal="ppr")
        with kb(config=cfg) as graph:
            self.assertEqual(graph.tiers["effective"], "semantic")
            self.assertEqual(graph.tiers["traversal"], "ppr")

        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "tiers.db")
            buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(err_buf):
                code = main([path, "--max-tier", "light", "insert", "text", "Alice met Bob.", "--extraction", "llm"])
            self.assertEqual(code, 1)
            self.assertIn("tier_capped", err_buf.getvalue())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                code2 = main([path, "--level", "balanced", "insert", "text", "Alice met Bob.", "--extraction", "rules"])
            self.assertEqual(code2, 0)

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                code3 = main([path, "retrieve", "Alice", "--traversal", "ppr", "--seeds", "bm25"])
            self.assertEqual(code3, 0)
            self.assertIn("Alice", buf3.getvalue())

            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                code4 = main([path, "audit", "list"])
            self.assertEqual(code4, 0)
            self.assertIn("items", buf4.getvalue())

            with ontolite.open(path) as graph:
                tools_resp = _dispatch(graph, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                tools_by_name = {t["name"]: t for t in tools_resp["result"]["tools"]}
                self.assertIn("audit_list", tools_by_name)
                self.assertIn("query_planner", tools_by_name["retrieve"]["inputSchema"]["properties"])
                self.assertIn("extraction", tools_by_name["insert_text"]["inputSchema"]["properties"])

                call_resp = _dispatch(
                    graph,
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "audit_list", "arguments": {}}},
                )
                self.assertFalse(call_resp["result"].get("isError", False))

        self.assertEqual(threading.active_count(), before_threads)

    def test_stage_registry_builtins_protocols_requires_and_custom_passthrough(self):
        self.assertIs(STAGE_MODES, stages.stage_modes)
        self.assertEqual(
            stages.modes("extraction"),
            {"regex": "light", "rules": "balanced", "llm": "max", "extractor": "light"},
        )

        class DummyLLM:
            def generate(self, *, system, user, output):
                return {}

        class DummyExtractor:
            def extract(self, text, *, source_id):
                return {}

        embedder = DeterministicEmbedder()
        llm = DummyLLM()
        ext = DummyExtractor()

        expected_protocols = {
            "extraction": Extractor,
            "resolver": Resolver,
            "contradiction": ContradictionResolver,
            "query_planner": QueryPlanner,
            "seeds": Seeder,
            "traversal": Traverser,
            "reranker": Reranker,
            "answerability": AnswerabilityChecker,
        }
        for stage_name, proto in expected_protocols.items():
            for mode in stages.modes(stage_name):
                built = stages.build(stage_name, mode, llm=llm, embedder=embedder, extractor=ext)
                self.assertIsInstance(built, Stage, msg=f"{stage_name}:{mode} should satisfy Stage")
                self.assertIsInstance(built, proto, msg=f"{stage_name}:{mode} should satisfy {proto.__name__}")

        # `requires` validation raises consistent error codes.
        with self.assertRaises(ValidationError) as no_llm:
            stages.build("extraction", "llm")
        self.assertEqual(no_llm.exception.code, "missing_llm")

        with self.assertRaises(ValidationError) as no_emb:
            stages.build("seeds", "embeddings")
        self.assertEqual(no_emb.exception.code, "missing_embedder")

        with self.assertRaises(ValidationError) as no_ext:
            stages.build("extraction", "extractor")
        self.assertEqual(no_ext.exception.code, "missing_extractor")

        # Isolated registry custom registration & passthrough.
        local_reg = StageRegistry()

        @local_reg.register("reranker", "custom_ce", tier="semantic", requires=("embedder",))
        class CrossEncoderReranker:
            name = "custom_ce"
            tier: TierLevel = "semantic"

            def __init__(self, embedder):
                self.embedder = embedder

            def rerank(self, query, passages, subgraph, kb, options):
                return passages, {"used": "custom_ce"}

        self.assertEqual(local_reg.modes("reranker"), {"custom_ce": "semantic"})
        self.assertEqual(local_reg.stage_modes["reranker"]["custom_ce"], 2)
        built_ce = local_reg.build("reranker", "custom_ce", embedder=embedder)
        self.assertIsInstance(built_ce, CrossEncoderReranker)
        self.assertIsInstance(built_ce, Stage)
        self.assertIsInstance(built_ce, Reranker)

        # Custom Stage-conforming object passes through directly.
        self.assertIs(local_reg.build("reranker", built_ce), built_ce)

        # Invalid custom object is rejected.
        with self.assertRaises(ValidationError) as bad_custom:
            local_reg.build("reranker", object())
        self.assertEqual(bad_custom.exception.code, "invalid_tier")

    def test_tool_registry_reflection_enums_read_only_and_custom_tools(self):
        specs = {s["name"]: s for s in tool_specs()}
        self.assertEqual(len(TOOLS), len(specs))

        # Check STAGE_MODES-backed enums on all stage-mode parameters.
        self.assertEqual(
            specs["insert_text"]["inputSchema"]["properties"]["extraction"]["enum"],
            sorted(STAGE_MODES["extraction"]),
        )
        self.assertEqual(
            specs["insert_facts"]["inputSchema"]["properties"]["resolver"]["enum"],
            sorted(STAGE_MODES["resolver"]),
        )
        self.assertEqual(
            specs["insert_facts"]["inputSchema"]["properties"]["contradiction"]["enum"],
            sorted(STAGE_MODES["contradiction"]),
        )
        self.assertEqual(
            specs["retrieve"]["inputSchema"]["properties"]["query_planner"]["enum"],
            sorted(STAGE_MODES["query_planner"]),
        )
        self.assertEqual(
            specs["retrieve"]["inputSchema"]["properties"]["seeds"]["enum"],
            sorted(STAGE_MODES["seeds"]),
        )
        self.assertEqual(
            specs["retrieve"]["inputSchema"]["properties"]["traversal"]["enum"],
            sorted(STAGE_MODES["traversal"]),
        )
        self.assertEqual(
            specs["retrieve"]["inputSchema"]["properties"]["reranker"]["enum"],
            sorted(STAGE_MODES["reranker"]),
        )
        self.assertEqual(
            specs["check_answerable"]["inputSchema"]["properties"]["answerability"]["enum"],
            sorted(STAGE_MODES["answerability"]),
        )
        self.assertEqual(specs["retrieve"]["inputSchema"]["required"], ["query"])
        self.assertEqual(specs["entity_create"]["inputSchema"]["required"], ["name", "type"])
        self.assertEqual(
            specs["retrieve"]["inputSchema"]["properties"]["relation_types"],
            {"type": "array", "items": {"type": "string"}},
        )

        # Read-only filtering omits mutating tools and blocks write calls.
        ro_names = {s["name"] for s in tool_specs(read_only=True)}
        self.assertIn("retrieve", ro_names)
        self.assertIn("entity_list", ro_names)
        self.assertIn("audit_list", ro_names)
        self.assertNotIn("insert_facts", ro_names)
        self.assertNotIn("entity_create", ro_names)
        self.assertNotIn("certify", ro_names)

        with kb() as graph:
            # Backward-compatible raw payload shortcut on insert_facts.
            handle(graph, "insert_facts", {"entities": [{"type": "Definition", "name": "Active user"}]})
            self.assertIsNotNone(graph.entities.get("definition:active-user"))

            with self.assertRaises(OntoliteError) as ro_err:
                handle(graph, "entity_create", {"name": "Blocked", "type": "Definition"}, read_only=True)
            self.assertEqual(ro_err.exception.code, "read_only")

            ro_resp = _dispatch(
                graph,
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "entity_delete", "arguments": {"id": "definition:active-user"}}},
                read_only=True,
            )
            self.assertTrue(ro_resp["result"]["isError"])
            self.assertIn("read_only", ro_resp["result"]["content"][0]["text"])

            # Custom tool registration with Python 3.9 `X | None` + EnumValues reflection.
            custom_reg = default_registry.clone()

            @custom_reg.tool("custom_ping", read_only=True)
            def _ping(
                kb_arg,
                label: str,
                mode: Annotated[str | None, EnumValues(["fast", "full"])] = None,
                count: int = 1,
            ):
                """Ping the KB with a label."""
                return {"label": label, "mode": mode, "count": count, "ns": kb_arg.namespace}

            custom_specs = {s["name"]: s for s in custom_reg.specs(read_only=True)}
            self.assertIn("custom_ping", custom_specs)
            ping_schema = custom_specs["custom_ping"]["inputSchema"]
            self.assertEqual(custom_specs["custom_ping"]["description"], "Ping the KB with a label.")
            self.assertEqual(ping_schema["required"], ["label"])
            self.assertEqual(ping_schema["properties"]["mode"], {"type": "string", "enum": ["fast", "full"]})
            self.assertEqual(ping_schema["properties"]["count"], {"type": "integer"})

            ping_resp = _dispatch(
                graph,
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "custom_ping", "arguments": {"label": "ok", "mode": "fast", "count": 2}},
                },
                read_only=True,
                registry=custom_reg,
            )
            self.assertFalse(ping_resp["result"].get("isError", False))
            self.assertEqual(
                json.loads(ping_resp["result"]["content"][0]["text"]),
                {"label": "ok", "mode": "fast", "count": 2, "ns": "default"},
            )

    def test_tier_config_from_dict_from_file_and_cli_config_profile_and_mcp_read_only(self):
        raw_cfg = {
            "level": "balanced",
            "max_tier": "semantic",
            "cap_policy": "downgrade",
            "profiles": {
                "ingest": {"extraction": "rules", "contradiction": "supersede"},
                "read": {"level": "light", "traversal": "ppr", "seeds": "bm25"},
            },
        }
        base_cfg = TierConfig.from_dict(raw_cfg)
        self.assertEqual(base_cfg.level, "balanced")
        self.assertEqual(base_cfg.cap_policy, "downgrade")

        ingest_cfg = TierConfig.from_dict(raw_cfg, profile="ingest")
        self.assertEqual(ingest_cfg.extraction, "rules")
        self.assertEqual(ingest_cfg.contradiction, "supersede")

        read_cfg = TierConfig.from_dict(raw_cfg, profile="read")
        self.assertEqual(read_cfg.level, "light")
        self.assertEqual(read_cfg.traversal, "ppr")
        self.assertEqual(read_cfg.seeds, "bm25")

        with self.assertRaises(ValidationError) as missing_prof:
            TierConfig.from_dict(raw_cfg, profile="nope")
        self.assertEqual(missing_prof.exception.code, "unknown_profile")

        with self.assertRaises(ValidationError) as bad_tier:
            TierConfig.from_dict({"level": "warp"})
        self.assertEqual(bad_tier.exception.code, "invalid_tier")

        with self.assertRaises(ValidationError) as bad_key:
            TierConfig.from_dict({"bogus": "x"})
        self.assertEqual(bad_key.exception.code, "unknown_key")

        with tempfile.TemporaryDirectory() as folder:
            cfg_path = Path(folder) / "tiers.json"
            db_path = str(Path(folder) / "cfg.db")
            cfg_path.write_text(json.dumps(raw_cfg), encoding="utf-8")

            loaded = TierConfig.from_file(cfg_path, profile="ingest")
            self.assertEqual(loaded.extraction, "rules")
            self.assertEqual(loaded.contradiction, "supersede")

            with self.assertRaises(ValidationError) as missing_file:
                TierConfig.from_file(Path(folder) / "missing.json")
            self.assertEqual(missing_file.exception.code, "invalid_config")

            # CLI --config + --profile on regular subcommands.
            out = io.StringIO()
            with redirect_stdout(out):
                code = main([db_path, "--config", str(cfg_path), "--profile", "ingest", "insert", "text", "Alice met Bob."])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["tiers"]["extraction"], "rules")
            self.assertEqual(payload["tiers"]["contradiction"], "supersede")

            # CLI --profile without --config fails with invalid_config.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                code_no_cfg = main([db_path, "--profile", "read", "readiness"])
            self.assertEqual(code_no_cfg, 1)
            self.assertIn("invalid_config", err_buf.getvalue())

            # CLI rejects invalid stage choice via STAGE_MODES choices.
            bad_err = io.StringIO()
            with redirect_stderr(bad_err):
                code_bad_choice = main([db_path, "retrieve", "Alice", "--traversal", "bogus"])
            self.assertEqual(code_bad_choice, 2)

            # CLI `ontolite mcp --db ... --config ... --profile read --read-only` over stdio.
            req1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
            req2 = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "entity_create", "arguments": {"name": "X", "type": "Thing"}},
                }
            ).encode("utf-8")
            framed_in = (
                f"Content-Length: {len(req1)}\r\n\r\n".encode("ascii")
                + req1
                + f"Content-Length: {len(req2)}\r\n\r\n".encode("ascii")
                + req2
            )
            fake_stdin = mock.Mock(buffer=io.BytesIO(framed_in))
            fake_stdout = mock.Mock(buffer=io.BytesIO())
            # Python 3.14 argparse calls os.isatty(stdout.fileno()) while building help.
            fake_stdout.fileno.return_value = -1
            with mock.patch("sys.stdin", fake_stdin), mock.patch("sys.stdout", fake_stdout):
                mcp_code = main(["mcp", "--db", db_path, "--config", str(cfg_path), "--profile", "read", "--read-only"])
            self.assertEqual(mcp_code, 0)
            raw_out = fake_stdout.buffer.getvalue()
            responses = []
            idx = 0
            while idx < len(raw_out):
                hdr_end = raw_out.index(b"\r\n\r\n", idx)
                header = raw_out[idx:hdr_end].decode("ascii")
                length = int(header.split(":", 1)[1].strip())
                body_start = hdr_end + 4
                responses.append(json.loads(raw_out[body_start : body_start + length].decode("utf-8")))
                idx = body_start + length
            self.assertEqual(len(responses), 2)
            mcp_tool_names = {t["name"] for t in responses[0]["result"]["tools"]}
            self.assertIn("retrieve", mcp_tool_names)
            self.assertNotIn("entity_create", mcp_tool_names)
            self.assertTrue(responses[1]["result"]["isError"])
            self.assertIn("read_only", responses[1]["result"]["content"][0]["text"])

    def test_relation_warnings_field_and_explicit_signatures(self):
        schema = {
            "entities": [{"name": "Person"}, {"name": "Definition"}],
            "relations": [{"type": "OWNS", "to": {"types": ["Definition"], "max_count": 1}}],
        }
        with kb(schema=schema, contradiction="warn") as graph:
            r1 = graph.relations.create("Person:Maya", "OWNS", "Definition:MAU", event_time="2026-01-01")
            self.assertEqual(r1.warnings, [])
            self.assertEqual(plain(r1)["warnings"], [])

            r2 = graph.relations.create("Person:Alex", "OWNS", "Definition:MAU", event_time="2026-02-01")
            self.assertTrue(r2.warnings)
            serialized = plain(r2)
            self.assertEqual(len(serialized["warnings"]), 1)
            self.assertEqual(serialized["warnings"][0]["code"], "contradiction")

            # Verify explicit typed signatures reject unknown keyword arguments.
            for call in (
                lambda: graph.entities.create("X", "Person", bogus=1),
                lambda: graph.entities.update("person:maya", bogus=1),
                lambda: graph.entities.list(bogus=1),
                lambda: graph.entities.of("Person").list(bogus=1),
                lambda: graph.relations.create("Person:Maya", "OWNS", "Definition:MAU", bogus=1),
                lambda: graph.relations.list(bogus=1),
                lambda: graph.insert.facts({}, bogus=1),
                lambda: graph.insert.text("hi", bogus=1),
                lambda: graph.schema.define("Team", bogus=1),
                lambda: graph.schema.define_relation("LINKS", bogus=1),
                lambda: graph.maintenance.prune(bogus=1),
                lambda: graph.retrieve("MAU", bogus=1),
                lambda: graph.check_answerable("MAU", bogus=1),
            ):
                with self.assertRaises(TypeError):
                    call()

            # Verify unified iterate() pagination across multiple pages.
            for i in range(5):
                graph.entities.create(f"Item {i}", "Person", id=f"person:item-{i}")
            all_ids = [e.id for e in graph.entities.iterate(type="Person", limit=2)]
            self.assertEqual(len(all_ids), 7)
            self.assertEqual(len(set(all_ids)), 7)
            set_ids = [e.id for e in graph.entities.of("Person").iterate(limit=2)]
            self.assertEqual(set_ids, all_ids)
            rel_ids = [r.id for r in graph.relations.iterate(limit=1)]
            self.assertEqual(len(rel_ids), 2)


if __name__ == "__main__":
    unittest.main()
