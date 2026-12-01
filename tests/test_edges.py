"""Edge cases for resolution, filters, pages, and cardinality."""

from __future__ import annotations

import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import ontolite
from ontolite.cli import main
from ontolite.models import ValidationError
from ontolite.schema import Schema
from ontolite.tools import _dispatch
from _helpers import Clock, ids as _ids, kb


class ResolutionTest(unittest.TestCase):
    def test_fuzzy_merges_a_close_name_and_refuses_the_guards(self):
        with kb(level="max") as graph:
            graph.entities.create("Active user", "Definition")
            again = graph.insert.facts({"entities": [{"type": "Definition", "name": "Active users"}]})
            self.assertEqual(again.entities[0].id, "definition:active-user")
            self.assertIn("Active users", again.entities[0].aliases)
            graph.insert.facts(
                {
                    "entities": [
                        {"type": "Company", "name": "Acme 1"},
                        {"type": "Company", "name": "Acme 2"},
                        {"type": "Person", "name": "Ann B"},
                        {"type": "Person", "name": "Ann C"},
                        {"type": "Person", "name": "Bob Jr"},
                        {"type": "Person", "name": "Bob"},
                    ]
                }
            )
            self.assertIsNotNone(graph.entities.get("company:acme-1"))
            self.assertIsNotNone(graph.entities.get("company:acme-2"))
            self.assertIsNotNone(graph.entities.get("person:ann-b"))
            self.assertIsNotNone(graph.entities.get("person:ann-c"))
            self.assertIsNotNone(graph.entities.get("person:bob-jr"))
            self.assertIsNotNone(graph.entities.get("person:bob"))

    def test_default_resolver_does_not_fuzzy_merge(self):
        with kb() as graph:
            graph.entities.create("Active user", "Definition")
            made = graph.insert.facts({"entities": [{"type": "Definition", "name": "Active users"}]})
            self.assertEqual(made.entities[0].id, "definition:active-users")

    def test_external_id_match_picks_the_lowest_id(self):
        with kb() as graph:
            graph.entities.create("Beta", "Company", id="company:b", external_ids={"key": "SAME"})
            graph.entities.create("Alpha", "Company", id="company:a", external_ids={"key": "SAME"})
            matched = graph.insert.facts(
                {"entities": [{"type": "Company", "name": "Elsewhere", "external_ids": {"key": "SAME"}}]}
            )
            self.assertEqual(matched.entities[0].id, "company:a")

    def test_explicit_id_is_not_merged(self):
        with kb(level="max") as graph:
            graph.entities.create("Active user", "Definition")
            other = graph.entities.create("Active users", "Definition", id="definition:other")
            self.assertEqual(other.id, "definition:other")
            self.assertIsNotNone(graph.entities.get("definition:active-user"))


class FilterAndPageTest(unittest.TestCase):
    def test_string_membership_is_not_split_into_characters(self):
        with kb() as graph:
            graph.entities.create("Active user", "Definition", props={"origin": "learned"})
            with self.assertRaises(ValidationError) as caught:
                graph.entities.list(where={"origin": {"in": "learned"}})
            self.assertEqual(caught.exception.code, "invalid_where")

    def test_prefix_escapes_like_wildcards(self):
        schema = {"entities": [{"name": "Definition", "props": {"origin": "string"}, "index": ["origin"]}]}
        with kb(schema=schema) as graph:
            graph.entities.create("A", "Definition", id="definition:a", props={"origin": "a_b"})
            graph.entities.create("B", "Definition", id="definition:b", props={"origin": "ab"})
            graph.entities.create("C", "Definition", id="definition:c", props={"origin": "a%b"})
            underscored = graph.entities.of("Definition").list(where={"origin": {"prefix": "a_"}})
            percent = graph.entities.of("Definition").list(where={"origin": {"prefix": "a%"}})
            self.assertEqual(_ids(underscored), ["definition:a"])
            self.assertEqual(_ids(percent), ["definition:c"])

    def test_boolean_equality_and_pages_cover_each_row_once(self):
        clock = Clock("2026-11-01T00:00:00Z")
        schema = {
            "entities": [
                {
                    "name": "Definition",
                    "props": {"origin": "string", "authority": "float", "active": "boolean"},
                    "index": ["origin", "authority"],
                }
            ]
        }
        with kb(clock=clock, schema=schema) as graph:
            graph.entities.create(
                "A", "Definition", id="definition:a", props={"origin": "learned", "authority": 1, "active": True}
            )
            clock.value = "2026-11-02T00:00:00Z"
            graph.entities.create(
                "B", "Definition", id="definition:b", props={"origin": "modeled", "authority": 2, "active": False}
            )
            clock.value = "2026-11-03T00:00:00Z"
            graph.entities.create(
                "C", "Definition", id="definition:c", props={"origin": "learned", "authority": 2, "active": True}
            )
            active = graph.entities.of("Definition").list(where={"active": True})
            self.assertEqual(_ids(active), ["definition:a", "definition:c"])
            seen = []
            cursor = None
            while True:
                page = graph.entities.of("Definition").list(order="-authority", limit=1, cursor=cursor)
                seen.extend(_ids(page))
                if not page.next_cursor:
                    break
                cursor = page.next_cursor
            self.assertEqual(seen, ["definition:b", "definition:c", "definition:a"])
            graph.entities.create("M", "Definition", id="definition:m", props={"origin": "modeled", "authority": 0})
            same_time = []
            cursor = None
            while True:
                page = graph.entities.list(type="Definition", order="updated", limit=1, cursor=cursor)
                same_time.extend(_ids(page))
                if not page.next_cursor:
                    break
                cursor = page.next_cursor
            self.assertEqual(same_time, ["definition:c", "definition:m", "definition:b", "definition:a"])
            oldest = _ids(graph.entities.list(type="Definition", order="+updated", limit=1))
            self.assertEqual(oldest, ["definition:a"])
            descending = []
            cursor = None
            while True:
                page = graph.entities.list(type="Definition", order="-id", limit=2, cursor=cursor)
                descending.extend(_ids(page))
                if not page.next_cursor:
                    break
                cursor = page.next_cursor
            self.assertEqual(descending, ["definition:m", "definition:c", "definition:b", "definition:a"])
            with self.assertRaises(ValidationError) as bad_cursor:
                graph.entities.list(cursor="%%%")
            self.assertEqual(bad_cursor.exception.code, "invalid_cursor")
            with self.assertRaises(ValidationError) as injected:
                graph.entities.of("Definition").list(order="authority; drop table")
            self.assertEqual(injected.exception.code, "invalid_ident")

    def test_retrieve_uses_the_alias_and_compares_strings_as_text(self):
        schema = {
            "entities": [
                {"name": "Definition", "aliases": ["def"], "props": {"origin": "string"}, "index": ["origin"]}
            ]
        }
        with kb(schema=schema) as graph:
            graph.entities.create("Alpha learned", "Definition", props={"origin": "learned"})
            graph.entities.create("Alpha modeled", "Definition", props={"origin": "modeled"})
            found = graph.retrieve("alpha", type="def", where={"origin": {">=": "m"}})
            self.assertEqual([seed.id for seed in found.seeds], ["definition:alpha-modeled"])

    def test_empty_aggregate_and_archive(self):
        schema = {"entities": [{"name": "Definition", "props": {"origin": "string", "authority": "float"}}]}
        with kb(schema=schema) as graph:
            self.assertEqual(graph.entities.of("Definition").count(), 0)
            self.assertIsNone(graph.entities.of("Definition").aggregate("max", "authority"))
            self.assertIsNone(graph.entities.of("Definition").aggregate("sum", "authority"))
            graph.entities.create("A", "Definition", id="definition:a", props={"origin": "learned", "authority": 1})
            graph.entities.update("definition:a", archived=True)
            self.assertEqual(graph.entities.of("Definition").count(), 0)
            self.assertEqual(graph.entities.count(type="Definition", include_archived=True), 1)
            with self.assertRaises(ValidationError) as caught:
                graph.entities.of("Definition").aggregate("sum", "origin")
            self.assertEqual(caught.exception.code, "invalid_operator")


class CardinalityTest(unittest.TestCase):
    def test_zero_cap_retires_the_new_fact(self):
        with kb(contradiction="supersede") as graph:
            graph.schema.define_relation("OWNS", from_types=["Person"], to_types=["Definition"], to_max=0)
            made = graph.relations.create("Person:Ann", "OWNS", "Definition:Term", event_time="2026-01-01")
            self.assertFalse(made.is_current)
            self.assertIsNone(graph.relations.get(made.id))

    def test_negative_cap_is_rejected(self):
        with kb() as graph:
            with self.assertRaises(ValidationError) as caught:
                graph.schema.define_relation("OWNS", to_max=-1)
            self.assertEqual(caught.exception.code, "invalid_cardinality")
            with self.assertRaises(ValidationError):
                graph.schema.define_relation("OWNS", from_max=True)


class SourceTimesTest(unittest.TestCase):
    def test_external_source_times_stay_separate_from_ingestion_clock(self):
        clock = Clock("2026-11-25T10:00:00Z")
        with kb(clock=clock) as graph:
            created = graph.entities.create(
                "Active user",
                "Definition",
                external_ids={"jira": "DEF-14"},
                source_times={"jira": {"created_at": "2026-08-01", "updated_at": "2026-10-15T12:00:00Z"}},
            )
            self.assertEqual(created.created_at, "2026-11-25T10:00:00Z")
            self.assertEqual(created.updated_at, "2026-11-25T10:00:00Z")
            self.assertEqual(
                created.source_times,
                {"jira": {"created_at": "2026-08-01T00:00:00Z", "updated_at": "2026-10-15T12:00:00Z"}},
            )
            clock.value = "2026-11-26T00:00:00Z"
            graph.insert.facts(
                {
                    "entities": [
                        {
                            "id": "definition:active-user",
                            "type": "Definition",
                            "name": "Active user",
                            "source_times": {
                                "jira": {"updated_at": "2026-11-20T09:00:00Z"},
                                "wiki": {"created_at": "2026-09-01", "updated_at": "2026-09-10"},
                            },
                        },
                        {
                            "id": "definition:older",
                            "type": "Definition",
                            "name": "Older term",
                            "source_times": {"jira": {"created_at": "2025-01-01", "updated_at": "2025-06-01"}},
                        },
                    ]
                }
            )
            fresh = graph.entities.get("definition:active-user")
            self.assertEqual(fresh.created_at, "2026-11-25T10:00:00Z")
            self.assertEqual(fresh.updated_at, "2026-11-26T00:00:00Z")
            self.assertEqual(fresh.source_times["jira"]["created_at"], "2026-08-01T00:00:00Z")
            self.assertEqual(fresh.source_times["jira"]["updated_at"], "2026-11-20T09:00:00Z")
            self.assertEqual(fresh.source_times["wiki"]["updated_at"], "2026-09-10T00:00:00Z")

            recent = graph.entities.list(type="Definition", source_updated_after=("jira", "2026-11-01"))
            self.assertEqual(_ids(recent), ["definition:active-user"])
            early = graph.entities.list(type="Definition", source_created_before=("jira", "2026-01-01"))
            self.assertEqual(_ids(early), ["definition:older"])
            wiki = graph.entities.list(type="Definition", source_updated_after=("wiki", "2026-09-01"))
            self.assertEqual(_ids(wiki), ["definition:active-user"])
            found = graph.retrieve("active", source_updated_after=("jira", "2026-11-01"))
            self.assertEqual([seed.id for seed in found.seeds], ["definition:active-user"])
            missed = graph.retrieve("active", source_updated_before=("jira", "2026-01-01"))
            self.assertEqual(missed.seeds, [])

            updated = graph.entities.update(
                "definition:older",
                source_times={"jira": {"updated_at": "2026-11-22"}},
            )
            self.assertEqual(updated.source_times["jira"]["created_at"], "2025-01-01T00:00:00Z")
            self.assertEqual(updated.source_times["jira"]["updated_at"], "2026-11-22T00:00:00Z")

            with self.assertRaises(ValidationError) as bad_key:
                graph.entities.create("Bad", "Definition", source_times={"jira": {"deleted_at": "2026-01-01"}})
            self.assertEqual(bad_key.exception.code, "unknown_key")
            with self.assertRaises(ValidationError) as bad_source:
                graph.entities.list(source_updated_after=("jira; drop", "2026-01-01"))
            self.assertEqual(bad_source.exception.code, "invalid_ident")

    def test_v2_file_gains_source_times_column_on_open_and_merge_keeps_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "legacy.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE ol_entity (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    name_fold TEXT NOT NULL,
                    domain TEXT,
                    aliases TEXT NOT NULL DEFAULT '[]',
                    props TEXT NOT NULL DEFAULT '{}',
                    external_ids TEXT NOT NULL DEFAULT '{}',
                    relevance REAL,
                    usage_count INTEGER NOT NULL DEFAULT 0,
                    usage_at TEXT,
                    archived_at TEXT,
                    merged_into TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (namespace, id)
                );
                INSERT INTO ol_entity VALUES (
                    'default', 'definition:legacy', 'Definition', 'Legacy', 'legacy',
                    NULL, '[]', '{}', '{}', NULL, 0, NULL, NULL, NULL,
                    '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                );
                PRAGMA user_version=2;
                """
            )
            conn.commit()
            conn.close()
            with ontolite.open(path) as graph:
                legacy = graph.entities.get("definition:legacy")
                self.assertEqual(legacy.source_times, {})
                graph.entities.create(
                    "Keep",
                    "Company",
                    id="company:keep",
                    external_ids={"crm": "C-1"},
                    source_times={"crm": {"updated_at": "2026-10-01"}},
                )
                graph.entities.create(
                    "Drop",
                    "Company",
                    id="company:drop",
                    external_ids={"jira": "J-2", "crm": "C-OLD"},
                    source_times={
                        "jira": {"created_at": "2025-05-01"},
                        "crm": {"updated_at": "2025-01-01"},
                    },
                )
                graph.entities.merge("company:keep", "company:drop")
                kept = graph.entities.get("company:keep")
                self.assertEqual(kept.external_ids, {"crm": "C-1", "jira": "J-2"})
                self.assertEqual(kept.source_times["crm"]["updated_at"], "2026-10-01T00:00:00Z")
                self.assertEqual(kept.source_times["jira"]["created_at"], "2025-05-01T00:00:00Z")


class LinkingAndSQLiteWrapsTest(unittest.TestCase):
    def test_candidates_rank_without_writing_and_mcp_exposes_it(self):
        schema = {"entities": [{"name": "Definition", "aliases": ["def"], "props": {"origin": "string"}}]}
        with kb(schema=schema) as graph:
            graph.entities.create(
                "Active user",
                "Definition",
                aliases=["MAU"],
                external_ids={"jira": "DEF-14"},
                props={"origin": "learned"},
            )
            graph.entities.create("Active users", "Definition", id="definition:active-users-2")
            graph.entities.create("Retention rate", "Definition", props={"origin": "user cohort"})
            before = graph.entities.count()

            by_ext = graph.entities.candidates("unrelated", type="def", external_ids={"jira": "DEF-14"})
            self.assertEqual(by_ext[0].id, "definition:active-user")
            self.assertEqual(by_ext[0].match, "external_id")

            by_alias = graph.entities.of("def").candidates("mau")
            self.assertEqual(by_alias[0].id, "definition:active-user")
            self.assertEqual(by_alias[0].match, "alias")

            by_fuzzy = graph.entities.candidates("Active usr", type="Definition")
            self.assertEqual(by_fuzzy[0].id, "definition:active-user")
            self.assertEqual(by_fuzzy[0].match, "fuzzy")

            by_lex = graph.entities.candidates("cohort", type="Definition")
            self.assertEqual(by_lex[0].id, "definition:retention-rate")
            self.assertEqual(by_lex[0].match, "lexical")

            self.assertEqual(graph.entities.count(), before)

            reply = _dispatch(
                graph,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "entity_candidates", "arguments": {"surface": "MAU", "type": "Definition"}},
                },
            )
            self.assertIn("definition:active-user", reply["result"]["content"][0]["text"])

    def test_json_each_contains_analyze_backup_and_model_node_fields(self):
        class Ticket:
            name: str
            aliases: list[str]
            external_ids: dict[str, str]
            source_times: dict[str, dict[str, str]]
            origin: str

        compiled = Schema.from_models([Ticket])
        self.assertEqual(compiled.entities[0]["props"], {"origin": "string"})

        with tempfile.TemporaryDirectory() as folder:
            src = str(Path(folder) / "live.db")
            dst = str(Path(folder) / "snapshot.db")
            cli_dst = str(Path(folder) / "cli-snapshot.db")
            with ontolite.open(src) as graph:
                # Older SQLite writes no sqlite_stat1 row when ANALYZE sees an empty table.
                graph.entities.create("One", "Definition", props={"origin": "learned", "tags": ["pii", "core"]})
                graph.schema.define("Definition", props={"origin": "string"}, index=["origin"])
                graph.entities.create("Two", "Definition", props={"origin": "modeled", "tags": "pii"})
                hits = graph.entities.list(type="Definition", where={"tags": {"contains": "pii"}})
                self.assertEqual(_ids(hits), ["definition:one"])
                stats = graph.db.fetchall("SELECT tbl FROM sqlite_stat1 WHERE tbl = 'ol_entity'")
                self.assertTrue(stats)
                graph.backup(dst)
                graph.entities.create("After backup", "Definition", props={"origin": "learned"})
            with ontolite.open(dst) as snap:
                self.assertIsNotNone(snap.entities.get("definition:one"))
                self.assertIsNone(snap.entities.get("definition:after-backup"))
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main([src, "backup", cli_dst])
            self.assertEqual(code, 0)
            with ontolite.open(cli_dst) as cli_snap:
                self.assertIsNotNone(cli_snap.entities.get("definition:after-backup"))


if __name__ == "__main__":
    unittest.main()
