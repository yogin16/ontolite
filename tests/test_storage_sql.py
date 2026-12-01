"""Offline tests for SQLite storage, read-only SQL sandbox, namespaces, FTS, and chunked queries."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import ontolite
from ontolite.models import ValidationError
from _helpers import Clock, kb


class StorageAndSQLTest(unittest.TestCase):
    def test_sql_authorizer_blocks_unsafe_queries_and_preserves_codes(self):
        with kb() as graph:
            graph.entities.create("Active user", "Definition", props={"origin": "learned", "tags": ["core"]})
            rows = graph.sql("SELECT id, name FROM entities WHERE type = ?", ["Definition"])
            self.assertEqual(rows, [{"id": "definition:active-user", "name": "Active user"}])

            tag_rows = graph.sql(
                "SELECT e.id, j.value AS tag FROM entities e, json_each(e.props, '$.tags') j"
            )
            self.assertEqual(tag_rows, [{"id": "definition:active-user", "tag": "core"}])

            with self.assertRaises(ValidationError) as multi:
                graph.sql("SELECT id FROM entities; SELECT id FROM entities")
            self.assertEqual(multi.exception.code, "multiple_statements")

            for bad in (
                "SELECT * FROM ol_entity",
                "SELECT * FROM sqlite_master",
                "DELETE FROM entities",
                "DROP VIEW entities",
                "INSERT INTO ol_entity VALUES ('a','b','c','d','e',NULL,'[]','{}','{}','{}',NULL,0,NULL,NULL,NULL,'2026','2026')",
                "PRAGMA table_info(ol_entity)",
                "ATTACH DATABASE ':memory:' AS extra",
            ):
                with self.assertRaises(ValidationError) as err:
                    graph.sql(bad)
                self.assertEqual(err.exception.code, "invalid_sql", msg=f"expected invalid_sql for: {bad}")

            graph.entities.create("Second", "Definition")
            self.assertIsNotNone(graph.entities.get("definition:second"))

    def test_hyphenated_namespace_partial_indexes_and_isolated_views(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "multi.db")
            with ontolite.open(path, namespace="acme-prod") as prod:
                for i in range(3):
                    prod.entities.create(
                        f"Metric {i}",
                        "Definition",
                        id=f"definition:m-{i}",
                        props={"origin": "learned", "tier": "gold"},
                    )
                proposals = prod.schema.suggest(min_nodes=3)
                prod.schema.approve(proposals[0], index_top_fields=2, create_view=True)
                views = sorted(prod.db.allowed_views())
                scoped = [v for v in views if v.startswith("v_acme_prod_") and v.endswith("_definition")]
                self.assertEqual(len(scoped), 1)
                rows = prod.sql(f"SELECT id, origin FROM {scoped[0]} ORDER BY id")
                self.assertEqual(len(rows), 3)
                indexes = [r["name"] for r in prod.db.fetchall("SELECT name FROM sqlite_master WHERE type='index'")]
                self.assertTrue(any(name.startswith("idx_acme_prod_") for name in indexes))

            with ontolite.open(path, namespace="beta-stage") as stage:
                with self.assertRaises(ValidationError) as err:
                    stage.sql(f"SELECT * FROM {scoped[0]}")
                self.assertEqual(err.exception.code, "invalid_sql")

            with ontolite.open(path, namespace="default") as default_kb:
                for i in range(3):
                    default_kb.entities.create(f"Def {i}", "Definition", props={"origin": "learned"})
                p = default_kb.schema.suggest(min_nodes=3)
                default_kb.schema.approve(p[0], index_top_fields=1, create_view=True)
                self.assertIn("v_definition", default_kb.db.allowed_views())
                self.assertEqual(len(default_kb.sql("SELECT id FROM v_definition")), 3)

    def test_confidence_zero_is_preserved(self):
        class ExtractZero:
            def extract(self, text, *, source_id):
                return {
                    "entities": [{"id": "definition:zero", "type": "Definition", "name": "Zero", "confidence": 0.0}],
                    "relations": [
                        {
                            "from_entity": "definition:zero",
                            "type": "MENTIONS",
                            "to_entity": "definition:other",
                            "confidence": 0.0,
                        }
                    ],
                }

        with kb(extractor=ExtractZero()) as graph:
            rel = graph.relations.create("Person:Ann", "KNOWS", "Person:Bob", confidence=0.0)
            self.assertEqual(rel.confidence, 0.0)
            self.assertEqual(graph.relations.get(rel.id).confidence, 0.0)

            res = graph.insert.facts(
                {
                    "relations": [
                        {"from_entity": "Person:Ann", "type": "LIKES", "to_entity": "Person:Cat", "confidence": 0.0}
                    ]
                }
            )
            self.assertEqual(res.relations[0].confidence, 0.0)

            txt = graph.insert.text("zero confidence passage", source_id="s-zero")
            self.assertEqual(txt.relations[0].confidence, 0.0)
            ev = graph.entities.evidence("definition:zero").items[0]
            self.assertEqual(ev.confidence, 0.0)

    def test_entities_update_honors_schema_mode_and_updates_fts_in_tx(self):
        schema = {
            "entities": [
                {
                    "name": "Definition",
                    "props": {"origin": "string", "authority": "float"},
                    "required": ["origin"],
                }
            ]
        }
        with kb(schema=schema, schema_mode="strict") as graph:
            graph.entities.create("Active user", "Definition", props={"origin": "learned", "authority": 0.5})
            with self.assertRaises(ValidationError) as err:
                graph.entities.update("definition:active-user", props={"authority": "bad-type"})
            self.assertEqual(err.exception.code, "property_type_mismatch")
            with self.assertRaises(ValidationError) as req:
                graph.entities.update("definition:active-user", remove_properties=["origin"])
            self.assertEqual(req.exception.code, "missing_required_property")
            graph.entities.update("definition:active-user", aliases=["XYZQUX"])
            found = graph.retrieve("XYZQUX")
            self.assertEqual([s.id for s in found.seeds], ["definition:active-user"])

    def test_entities_delete_stamps_both_bitemporal_columns_on_preferences(self):
        clock = Clock("2026-11-20T12:00:00Z")
        with kb(clock=clock) as graph:
            graph.entities.create("Maya", "Person", id="person:maya")
            pref = graph.preferences.create("person:maya", "theme", "dark")
            graph.entities.delete("person:maya")
            row = graph.db.fetchone("SELECT * FROM ol_preference WHERE id = ?", (pref.id,))
            self.assertEqual(row["is_current"], 0)
            self.assertEqual(row["invalidated_at"], "2026-11-20T12:00:00Z")
            self.assertEqual(row["invalidated_known_at"], "2026-11-20T12:00:00Z")

    def test_merge_and_unmerge_refresh_fts_and_retarget_all_references(self):
        class Ext:
            def extract(self, text, *, source_id):
                return {"entities": [{"id": "person:maya-l", "type": "Person", "name": "Maya L"}]}

        with kb(extractor=Ext()) as graph:
            graph.entities.create("Maya Lin", "Person", id="person:maya")
            graph.insert.text("Maya L authored the spec.", source_id="doc1")
            pref = graph.preferences.create("person:maya-l", "editor", "vim")
            dec = graph.decisions.create(
                "Pick SQLite",
                actor="person:maya-l",
                outcome_entity="person:maya-l",
                alternative_entities=["person:maya-l"],
            )
            comment = graph.comments.add("person:maya-l", "Great reviewer", by="person:maya-l")

            rec = graph.entities.merge("person:maya", "person:maya-l", reason="dedup")

            fts_row = graph.db.fetchone(
                "SELECT body FROM ol_entity_fts WHERE namespace = ? AND entity_id = ?",
                (graph.namespace, "person:maya"),
            )
            self.assertIn("Maya L", fts_row["body"])

            self.assertEqual(graph.preferences.get(pref.id).subject, "person:maya")
            merged_dec = graph.decisions.get(dec.id)
            self.assertEqual(merged_dec.actor, "person:maya")
            self.assertEqual(merged_dec.outcome_entity, "person:maya")
            self.assertEqual(merged_dec.alternative_entities, ["person:maya"])
            c_after = graph.comments.list("person:maya").items
            self.assertEqual(len(c_after), 1)
            self.assertEqual(c_after[0].id, comment.id)
            self.assertEqual(c_after[0].by, "person:maya")
            self.assertEqual(len(graph.entities.evidence("person:maya").items), 1)

            graph.entities.unmerge(rec.id)
            self.assertEqual(graph.preferences.get(pref.id).subject, "person:maya-l")
            restored_dec = graph.decisions.get(dec.id)
            self.assertEqual(restored_dec.actor, "person:maya-l")
            self.assertEqual(restored_dec.outcome_entity, "person:maya-l")
            self.assertEqual(restored_dec.alternative_entities, ["person:maya-l"])
            c_restored = graph.comments.list("person:maya-l").items
            self.assertEqual(len(c_restored), 1)
            self.assertEqual(c_restored[0].by, "person:maya-l")
            self.assertEqual(len(graph.entities.evidence("person:maya-l").items), 1)

    def test_large_corpus_over_1000_entities_fts_and_chunked_in(self):
        with kb() as graph:
            payload = {
                "entities": [
                    {
                        "id": f"item:node-{i:04d}",
                        "type": "Item",
                        "name": f"Catalog Entry {i:04d}",
                        "props": {"text": "unique quantum needle" if i == 777 else f"standard entry {i}"},
                    }
                    for i in range(1100)
                ]
            }
            graph.insert.facts(payload)
            found = graph.retrieve("quantum needle")
            self.assertEqual(found.seeds[0].id, "item:node-0777")
            self.assertTrue(found.trace["seeds"]["fts_used"])
            plan = graph.maintenance.decay(half_life_days=30, dry_run=False)
            self.assertEqual(len(plan.entities), 1100)


if __name__ == "__main__":
    unittest.main()
