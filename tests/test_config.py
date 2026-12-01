"""Tests for YAML / TOML / JSON multi-format config loading and `open_from_config`."""

from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

import ontolite
from ontolite import Service, TierConfig, ValidationError, cli
from ontolite._config import _parse_yaml_stdlib


class _FakeEmbedder:
    name = "fake-embed"

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, float(len(t))] for t in texts]


class _FakeLLM:
    model = "fake-llm"

    def generate(self, *, system: str, user: str, output: dict) -> dict:
        return {}


class MultiFormatConfigTest(unittest.TestCase):
    def test_pure_stdlib_yaml_parser_handles_nested_profiles_lists_and_comments(self):
        raw = """
        # Full OntoLite config
        store:
          backend: sqlite
          path: ":memory:"
        namespace: acme-prod  # inline comment
        schema_mode: strict
        vector_cache: true
        tiers:
          level: balanced
          cap_policy: downgrade
          traversal: ppr
        profiles:
          ci:
            namespace: ci-test
            tiers:
              level: light
              max_tier: light
          semantic:
            vector_cache: true
            tiers:
              level: semantic
              reranker: embedding
        """
        parsed = _parse_yaml_stdlib(raw)
        self.assertEqual(parsed["store"]["backend"], "sqlite")
        self.assertEqual(parsed["namespace"], "acme-prod")
        self.assertIs(parsed["vector_cache"], True)
        self.assertEqual(parsed["tiers"]["traversal"], "ppr")
        self.assertEqual(parsed["profiles"]["ci"]["tiers"]["max_tier"], "light")
        self.assertEqual(parsed["profiles"]["semantic"]["tiers"]["reranker"], "embedding")

    def test_open_from_yaml_config_with_profiles_and_env_interpolation(self):
        yaml_text = """
store:
  backend: sqlite
  path: "${ONTOLITE_TEST_DB:-:memory:}"
namespace: default
schema_mode: warn
vector_cache: false
tiers:
  level: balanced
  cap_policy: downgrade
profiles:
  ci:
    namespace: ci-run
    schema_mode: strict
    tiers:
      level: light
      max_tier: light
  semantic:
    vector_cache: true
    tiers:
      level: semantic
      traversal: ppr
      reranker: embedding
  max:
    tiers:
      level: max
      contradiction: llm
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "ontolite.yaml"
            cfg_path.write_text(yaml_text, encoding="utf-8")
            db_file = str(pathlib.Path(tmp) / "from_env.db")

            # TierConfig.from_file reads YAML directly (including nested `tiers:` block).
            ci_tiers = TierConfig.from_file(cfg_path, profile="ci")
            self.assertEqual(ci_tiers.level, "light")
            self.assertEqual(ci_tiers.max_tier, "light")
            self.assertEqual(ci_tiers.effective, "light")

            # Full KB instantiation from YAML + env var override.
            prev_env = os.environ.get("ONTOLITE_TEST_DB")
            os.environ["ONTOLITE_TEST_DB"] = db_file
            try:
                with ontolite.open_from_config(cfg_path, profile="ci") as kb:
                    self.assertEqual(kb.namespace, "ci-run")
                    self.assertEqual(kb.schema_mode, "strict")
                    self.assertEqual(kb.level, "light")
                    self.assertEqual(kb.max_tier, "light")
                    self.assertEqual(kb.store.path, db_file)

                with ontolite.open_from_config(
                    cfg_path,
                    profile="semantic",
                    embedder=_FakeEmbedder(),
                ) as kb:
                    self.assertTrue(kb.vector_cache)
                    self.assertEqual(kb.effective, "semantic")
                    self.assertEqual(kb.traversal, "ppr")
                    self.assertEqual(kb.reranker, "embedding")

                with ontolite.open_from_config(
                    cfg_path,
                    profile="max",
                    llm=_FakeLLM(),
                    embedder=_FakeEmbedder(),
                ) as kb:
                    self.assertEqual(kb.effective, "max")
                    self.assertEqual(kb.contradiction, "llm")
            finally:
                if prev_env is None:
                    os.environ.pop("ONTOLITE_TEST_DB", None)
                else:
                    os.environ["ONTOLITE_TEST_DB"] = prev_env

    def test_service_open_from_config_and_cli_yaml(self):
        svc = Service(
            "demo",
            schema={"entities": [{"name": "Control", "props": {"status": "string"}}]},
            views=["Control"],
        )
        yaml_text = """
namespace: secops
tiers:
  level: balanced
profiles:
  strict-ci:
    schema_mode: strict
    tiers:
      level: light
      max_tier: light
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "service.yml"
            cfg_path.write_text(yaml_text, encoding="utf-8")
            db_path = str(pathlib.Path(tmp) / "svc.db")

            with svc.open_from_config(cfg_path, profile="strict-ci", path=db_path) as kb:
                self.assertEqual(kb.namespace, "secops")
                self.assertEqual(kb.level, "light")
                kb.entities.create("MFA", "Control", props={"status": "active"})
                rows = kb.sql(f"SELECT name, status FROM {kb.schema.view_name('Control')}")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "active")

            # CLI accepts the same YAML config + profile.
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main([db_path, "--namespace", "secops", "--config", str(cfg_path), "--profile", "strict-ci", "readiness"])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["counts"]["entities"], 1)

    @unittest.skipIf(sys.version_info < (3, 11), "stdlib tomllib requires Python 3.11+")
    def test_toml_config_support(self):
        toml_text = """
namespace = "billing"
schema_mode = "strict"
vector_cache = true

[store]
backend = "sqlite"
path = ":memory:"

[tiers]
level = "balanced"
traversal = "ppr"

[profiles.ci.tiers]
level = "light"
max_tier = "light"
traversal = "bfs"
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "ontolite.toml"
            cfg_path.write_text(toml_text, encoding="utf-8")
            with ontolite.open_from_config(cfg_path, profile="ci") as kb:
                self.assertEqual(kb.namespace, "billing")
                self.assertEqual(kb.schema_mode, "strict")
                self.assertTrue(kb.vector_cache)
                self.assertEqual(kb.level, "light")
                self.assertEqual(kb.max_tier, "light")
                self.assertEqual(kb.traversal, "bfs")

    def test_config_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_ext = pathlib.Path(tmp) / "config.ini"
            bad_ext.write_text("[default]\nlevel=light\n", encoding="utf-8")
            with self.assertRaises(ValidationError) as ctx:
                ontolite.open_from_config(bad_ext)
            self.assertEqual(ctx.exception.code, "invalid_config")

            bad_profile = pathlib.Path(tmp) / "ontolite.yaml"
            bad_profile.write_text("level: light\nprofiles:\n  ci:\n    level: light\n", encoding="utf-8")
            with self.assertRaises(ValidationError) as pctx:
                ontolite.open_from_config(bad_profile, profile="missing")
            self.assertEqual(pctx.exception.code, "unknown_profile")

            missing_env = pathlib.Path(tmp) / "env.yaml"
            missing_env.write_text('path: "${ONTOLITE_DEFINITELY_UNSET_VAR_XYZ}"\n', encoding="utf-8")
            with self.assertRaises(ValidationError) as ectx:
                ontolite.open_from_config(missing_env)
            self.assertEqual(ectx.exception.code, "missing_env")


if __name__ == "__main__":
    unittest.main()
