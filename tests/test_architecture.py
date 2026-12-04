"""Architectural invariants, import DAG checks, API ergonomics, and MDM CLI parity tests."""

from __future__ import annotations

import ast
import importlib.util
import inspect
import io
import json
import pathlib
import sys
import sysconfig
import tempfile
import unittest
from contextlib import redirect_stdout

import ontolite
from ontolite import cli

SRC_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "ontolite"


def _module_name(path: pathlib.Path) -> str:
    rel = path.relative_to(SRC_ROOT.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_relative(cur: str, is_pkg: bool, level: int, module: str | None) -> str:
    base = cur.split(".") if is_pkg else cur.split(".")[:-1]
    if level > 1:
        base = base[: -(level - 1)]
    return ".".join(base + ([module] if module else []))


def _runtime_internal_imports(path: pathlib.Path, cur: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    is_pkg = path.name == "__init__.py"
    deps: set[str] = set()

    def walk(node: ast.AST) -> None:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            return
        if isinstance(node, ast.ImportFrom):
            if node.level:
                target = _resolve_relative(cur, is_pkg, node.level, node.module)
            else:
                target = node.module or ""
            if target.startswith("ontolite"):
                deps.add(target)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("ontolite"):
                    deps.add(alias.name)
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(tree)
    return deps


class ArchitectureInvariantTest(unittest.TestCase):
    def test_runtime_import_graph_is_strict_dag(self):
        all_mods: dict[str, pathlib.Path] = {}
        raw_edges: dict[str, set[str]] = {}
        for path in sorted(SRC_ROOT.rglob("*.py")):
            mod = _module_name(path)
            all_mods[mod] = path
            raw_edges[mod] = _runtime_internal_imports(path, mod)

        graph = {mod: sorted(d for d in deps if d in all_mods and d != mod) for mod, deps in raw_edges.items()}

        white, gray, black = 0, 1, 2
        color = {mod: white for mod in graph}
        stack: list[str] = []
        cycles: list[list[str]] = []

        def dfs(u: str) -> None:
            color[u] = gray
            stack.append(u)
            for v in graph[u]:
                if color[v] == gray:
                    cycles.append(stack[stack.index(v) :] + [v])
                elif color[v] == white:
                    dfs(v)
            stack.pop()
            color[u] = black

        for mod in sorted(graph):
            if color[mod] == white:
                dfs(mod)

        self.assertEqual(cycles, [], f"Runtime import cycles detected: {cycles}")

        # Stages must never import top-level ontolite, kb, or query at runtime.
        for mod, deps in raw_edges.items():
            if mod.startswith("ontolite.stages."):
                forbidden = {"ontolite", "ontolite.kb", "ontolite.query"} & deps
                self.assertEqual(forbidden, set(), f"{mod} has upward runtime imports: {forbidden}")

    def test_zero_third_party_imports_in_core(self):
        stdlib_names = getattr(sys, "stdlib_module_names", None)
        stdlib_dir = pathlib.Path(sysconfig.get_path("stdlib")).resolve()
        platstdlib_dir = pathlib.Path(sysconfig.get_path("platstdlib")).resolve()

        def is_stdlib(mod_name: str) -> bool:
            if mod_name == "__future__" or mod_name in sys.builtin_module_names:
                return True
            if stdlib_names is not None:
                return mod_name in stdlib_names
            spec = importlib.util.find_spec(mod_name)
            if spec is None:
                return False
            if spec.origin in (None, "built-in", "frozen"):
                return True
            origin = pathlib.Path(spec.origin).resolve()
            return stdlib_dir in origin.parents or platstdlib_dir in origin.parents

        third_party: list[tuple[str, str]] = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top != "ontolite" and not is_stdlib(top):
                            third_party.append((str(path), top))
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top != "ontolite" and not is_stdlib(top):
                        third_party.append((str(path), top))
        self.assertEqual(third_party, [], f"Unexpected third-party imports: {third_party}")

    def test_open_signature_pathlib_and_top_level_exports(self):
        sig = inspect.signature(ontolite.open)
        kinds = [p.kind for p in sig.parameters.values()]
        self.assertNotIn(inspect.Parameter.VAR_KEYWORD, kinds)
        for expected in ("path", "namespace", "level", "max_tier", "cap_policy", "schema", "survivorship"):
            self.assertIn(expected, sig.parameters)

        # Core user types & decorators are directly importable from ontolite.
        for name in (
            "Entity",
            "Relation",
            "Preference",
            "Decision",
            "Comment",
            "Candidate",
            "Evidence",
            "MergeRecord",
            "Page",
            "Retrieval",
            "InsertResult",
            "Diff",
            "Readiness",
            "AnswerReport",
            "Warning",
            "entity",
            "relation",
            "indexed",
            "link",
        ):
            self.assertTrue(hasattr(ontolite, name), f"ontolite.{name} should be exported")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "kb.sqlite"
            backup_path = pathlib.Path(tmp) / "backup.sqlite"
            with ontolite.open(db_path) as kb:
                kb.schema.define("Company", props={"tier": "string"})
                with kb.batch() as batched:
                    self.assertIs(batched, kb)
                    batched.entities.create("Acme Corp", "Company", props={"tier": "gold"})
                view = kb.schema.create_view("Company")
                self.assertEqual(view, "v_company")
                rows = kb.sql(f"SELECT id, name, tier FROM {view}")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["tier"], "gold")
                # Bi-temporal relations.list(as_of=..., known_at=...)
                kb.entities.create("Beta Corp", "Company")
                rel = kb.relations.create("company:acme", "PARTNER_OF", "company:beta", event_time="2026-02-01T00:00:00Z")
                self.assertEqual(len(kb.relations.list(type="PARTNER_OF", as_of="2026-01-15T00:00:00Z").items), 0)
                self.assertEqual([r.id for r in kb.relations.list(type="PARTNER_OF", as_of="2026-02-15T00:00:00Z").items], [rel.id])
                out = kb.backup(backup_path)
                self.assertEqual(out, str(backup_path))
                self.assertTrue(backup_path.exists())

    def test_public_resource_methods_have_docstrings(self):
        with ontolite.open(":memory:") as kb:
            surfaces = [
                kb,
                kb.insert,
                kb.entities,
                kb.relations,
                kb.preferences,
                kb.decisions,
                kb.comments,
                kb.schema,
                kb.maintenance,
                kb.audit,
                kb.contradictions,
                kb.usage,
                kb.meta,
                kb.media,
                kb.wiki,
                kb.export,
                kb.branches,
                kb.views,
                kb.actions,
            ]
            missing: list[str] = []
            for obj in surfaces:
                for name, member in inspect.getmembers(type(obj)):
                    if name.startswith("_"):
                        continue
                    if inspect.isfunction(member) or isinstance(member, property):
                        doc = member.fget.__doc__ if isinstance(member, property) else member.__doc__
                        if not (doc and doc.strip()):
                            missing.append(f"{type(obj).__name__}.{name}")
            self.assertEqual(missing, [], f"Public methods/properties missing docstrings: {missing}")


class CLIMDMTest(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, dict | list | str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(argv)
        raw = buf.getvalue().strip()
        try:
            return code, json.loads(raw) if raw else ""
        except json.JSONDecodeError:
            return code, raw

    def test_mdm_cli_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(pathlib.Path(tmp) / "mdm.sqlite")
            with ontolite.open(db_path, clock=lambda: "2026-01-01T00:00:00Z") as kb:
                c1 = kb.entities.create("Acme Corp", "Company", props={"tier": "gold"}, source="crm")
                c2 = kb.entities.create("Acme Robotics", "Company", props={"tier": "silver"}, source="billing")
            with ontolite.open(db_path, clock=lambda: "2026-02-01T00:00:00Z") as kb:
                kb.entities.update(c1.id, props={"tier": "platinum"}, source="crm")

            code, entity_t1 = self._run_cli([db_path, "entities", "get", c1.id, "--as-of", "2026-01-15T00:00:00Z"])
            self.assertEqual(code, 0)
            self.assertEqual(entity_t1["props"]["tier"], "gold")

            code, versions = self._run_cli([db_path, "entities", "versions", c1.id])
            self.assertEqual(code, 0)
            self.assertEqual(len(versions), 2)

            code, pinned = self._run_cli([db_path, "entities", "pin", c1.id, "tier", "--by", "steward:ana"])
            self.assertEqual(code, 0)
            self.assertEqual(pinned["prop_meta"]["tier"]["pinned_by"], "steward:ana")

            code, unpinned = self._run_cli([db_path, "entities", "unpin", c1.id, "tier"])
            self.assertEqual(code, 0)
            self.assertNotIn("pinned_by", unpinned["prop_meta"].get("tier", {}))

            code, cands = self._run_cli([db_path, "entities", "candidates", "Acme", "--type", "Company"])
            self.assertEqual(code, 0)
            self.assertGreaterEqual(len(cands), 1)

            code, rej = self._run_cli(
                [db_path, "entities", "reject-duplicate", c1.id, c2.id, "--reason", "distinct"]
            )
            self.assertEqual(code, 0)
            self.assertEqual(rej["reason"], "distinct")

            code, rejected_page = self._run_cli([db_path, "entities", "rejected-duplicates"])
            self.assertEqual(code, 0)
            self.assertEqual(len(rejected_page["items"]), 1)

            code, allowed = self._run_cli([db_path, "entities", "allow-duplicate", c1.id, c2.id])
            self.assertEqual(code, 0)
            self.assertTrue(allowed["removed"])


if __name__ == "__main__":
    unittest.main()
