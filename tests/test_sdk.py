"""The public SDK, offline and in memory."""

from __future__ import annotations

import io
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path

import ontolite
from ontolite.cli import main
from ontolite.models import ConflictError, NotFoundError, ValidationError
from ontolite.schema import Schema, entity, indexed, link, relation
from ontolite.tools import _dispatch
from _helpers import Clock, kb


@entity(aliases=["def"], index=["authority"])
class Definition:
    """a statement of what a term means"""

    origin: indexed(str)
    authority: float = 0
    summary: str | None = None


@dataclass
class Company:
    ticker: str | None = None


class Page(Definition):
    """a governed page"""

    path: str


class Person:
    employer: link(Company, type="WORKS_AT", to_name="employees")
    teams: link(list[Company], type="HAS_TEAMS", to_name="team_members")


@relation(from_types=["Person"], to_types=["Definition"], to_max=1)
class Owns:
    """stewardship"""


class _MetricField:
    def __init__(self, annotation, required, extra=None):
        self.annotation = annotation
        self.required = required
        self.json_schema_extra = extra

    def is_required(self):
        return self.required


class Metric:
    """a measured thing"""

    model_fields = {"unit": _MetricField(str, True, {"index": True})}


class IdsTest(unittest.TestCase):
    def test_slugs(self):
        self.assertEqual(ontolite.entity_id("Definition", "Active user"), "definition:active-user")
        self.assertEqual(ontolite.entity_id("Company", "Acme, Inc."), "company:acme")
        self.assertEqual(ontolite.entity_id("Language", "C++"), "language:c-plus-plus")
        self.assertEqual(ontolite.entity_id("Company", "The Acme Holdings"), "company:acme")
        self.assertEqual(
            ontolite.normalize_rel_type("works at"),
            ontolite.normalize_rel_type("worksAt"),
        )
        self.assertEqual(ontolite.normalize_rel_type("WORKS_AT"), "WORKS_AT")
        self.assertEqual(
            ontolite.relation_id("definition:active-user", "defines", "metric:distinct-user"),
            ontolite.relation_id("definition:active-user", "DEFINES", "metric:distinct-user"),
        )


class QuickstartTest(unittest.TestCase):
    def test_facts_round_trip(self):
        with kb() as graph:
            graph.insert.facts(
                {
                    "entities": [
                        {"type": "Definition", "name": "Active user"},
                        {"type": "Metric", "name": "distinct user"},
                    ],
                    "relations": [
                        {
                            "from_entity": "Definition:Active user",
                            "type": "defines",
                            "to_entity": "Metric:distinct user",
                        }
                    ],
                }
            )
            saved = graph.entities.get("definition:active-user")
            self.assertEqual(saved.name, "Active user")
            self.assertIn("Active user", graph.retrieve("what is an active user").context)
            again = graph.insert.facts(
                {
                    "entities": [
                        {"type": "Definition", "name": "Active user"},
                        {"type": "Metric", "name": "distinct user"},
                    ],
                    "relations": [
                        {
                            "from_entity": "Definition:Active user",
                            "type": "defines",
                            "to_entity": "Metric:distinct user",
                        }
                    ],
                }
            )
            self.assertEqual(again.relations[0].revision, 1)
            self.assertEqual(graph.entities.get("definition:active-user").updated_at, saved.updated_at)

    def test_domain_is_a_field_and_comments_are_not_nodes(self):
        with kb() as graph:
            graph.entities.create(
                "Active user",
                "Definition",
                domain="growth",
                props={"origin": "learned", "authority": 0.62},
            )
            self.assertEqual(graph.entities.list(type="Definition", domain="growth").items[0].id, "definition:active-user")
            note = graph.comments.add("definition:active-user", "Dedup across mobile too.", by="person:maya")
            self.assertEqual(note.by, "person:maya")
            found = graph.retrieve("what is an active user", domain="growth")
            self.assertNotIn(note.id, [item.id for item in found.subgraph.entities])
            self.assertIsNone(graph.entities.get(note.id))


class WriteTest(unittest.TestCase):
    def test_errors(self):
        with kb() as graph:
            graph.entities.create("Active user", "Definition", id="definition:active-user")
            with self.assertRaises(ConflictError) as caught:
                graph.entities.create("Active user", "Definition", id="definition:active-user")
            self.assertEqual(caught.exception.code, "conflict")
            self.assertIsNone(graph.entities.get("definition:missing"))
            with self.assertRaises(NotFoundError) as missing:
                graph.entities.update("definition:missing", name="Nope")
            self.assertEqual(missing.exception.code, "not_found")
            with self.assertRaises(ValidationError) as bad:
                graph.insert.facts({"entities": [{"nmae": "Active user"}]})
            self.assertEqual(bad.exception.code, "unknown_key")
            self.assertIn("name", str(bad.exception))

    def test_where_and_cursor(self):
        clock = Clock()
        with kb(clock=clock) as graph:
            graph.insert.facts(
                {
                    "entities": [
                        {
                            "id": "definition:active-user",
                            "type": "Definition",
                            "name": "Active user",
                            "external_ids": {"key": "DEF-14"},
                            "props": {"text": "28 days", "origin": "learned", "authority": 0.62},
                        },
                        {
                            "id": "definition:other",
                            "type": "Definition",
                            "name": "Other",
                            "props": {"text": "no", "origin": "modeled", "authority": 0.1},
                        },
                    ]
                }
            )
            page = graph.entities.list(
                type="Definition",
                where={"origin": {"in": ["learned", "modeled"]}, "authority": {">=": 0.5}, "text": {"exists": True}},
                updated_after="2026-11-01",
                created_before="2027-01-01",
                external_id=("key", "DEF-14"),
                limit=20,
            )
            self.assertEqual([item.id for item in page.items], ["definition:active-user"])
            with self.assertRaises(ValidationError):
                graph.entities.list(where={"origin; drop table": "x"})
            graph.entities.create("A", "Metric", id="metric:a")
            graph.entities.create("B", "Metric", id="metric:b")
            graph.entities.create("C", "Metric", id="metric:c")
            first = graph.entities.list(type="Metric", limit=2)
            second = graph.entities.list(type="Metric", limit=2, cursor=first.next_cursor)
            self.assertEqual([item.id for item in first.items], ["metric:a", "metric:b"])
            self.assertEqual([item.id for item in second.items], ["metric:c"])

    def test_supersede_and_as_of(self):
        schema = {
            "entities": [{"name": "Person"}, {"name": "Company", "aliases": ["org"]}],
            "relations": [
                {"type": "WORKS_AT", "from": {"types": ["Person"], "max_count": 1}, "to": {"types": ["Company"]}}
            ],
        }
        with kb(schema=schema, contradiction="supersede") as graph:
            graph.relations.create("Person:Ann", "WORKS_AT", "Company:Acme", event_time="2020-01-01")
            graph.relations.create("Person:Ann", "WORKS_AT", "Company:Globex", event_time="2022-01-01")
            current = graph.relations.list(from_entity="person:ann", type="WORKS_AT")
            self.assertEqual([item.to_entity for item in current.items], ["company:globex"])
            now = graph.retrieve("where does Ann work")
            self.assertIn("Globex", now.context)
            self.assertNotIn("Acme", now.context)
            past = graph.retrieve("where does Ann work", as_of="2021-06-01")
            self.assertIn("Acme", past.context)
            self.assertNotIn("Globex", past.context)
            graph.entities.create("Acme", "org", id="org:acme-2")
            self.assertEqual(graph.entities.get("company:acme-2").type, "Company")

    def test_certified_blocks_supersede(self):
        schema = {
            "entities": [{"name": "Person"}, {"name": "Definition"}],
            "relations": [{"type": "OWNS", "to": {"types": ["Definition"], "max_count": 1}}],
        }
        with kb(schema=schema, contradiction="supersede") as graph:
            first = graph.relations.create("Person:Maya", "OWNS", "Definition:Active user", event_time="2026-08-01")
            graph.relations.certify(first.id, by="growth-analytics")
            graph.relations.certify(first.id, by="growth-analytics")
            self.assertEqual(graph.relations.get(first.id).certified_by, "growth-analytics")
            second = graph.relations.create("Person:Alex", "OWNS", "Definition:Active user", event_time="2026-11-01")
            self.assertIsNotNone(graph.relations.get(first.id))
            self.assertIsNone(graph.relations.get(second.id))

    def test_warn_keeps_both_and_lists_the_contradiction(self):
        schema = {
            "relations": [{"type": "OWNS", "to": {"types": ["Definition"], "max_count": 1}}],
        }
        with kb(schema=schema, contradiction="warn") as graph:
            graph.relations.create("Person:Maya", "OWNS", "Definition:Active user", event_time="2026-08-01")
            result_relation = graph.relations.create(
                "Person:Alex", "OWNS", "Definition:Active user", event_time="2026-11-01", contradiction="warn"
            )
            self.assertTrue(result_relation.warnings)
            self.assertEqual(result_relation.warnings[0].code, "contradiction")
            rivals = graph.contradictions.list()
            self.assertEqual(len(rivals), 1)
            self.assertEqual(rivals[0].max_count, 1)

    def test_revisions_and_known_at(self):
        clock = Clock("2026-11-01T00:00:00Z")
        with kb(clock=clock) as graph:
            created = graph.relations.create(
                "Person:Ann",
                "OWNS",
                "Definition:Active user",
                props={"note": "first"},
                event_time="2026-08-01",
            )
            clock.value = "2026-11-20T00:00:00Z"
            revised = graph.relations.update(created.id, set_properties={"note": "second"})
            self.assertEqual(revised.revision, 2)
            self.assertIsNone(revised.certified_by)
            self.assertEqual(graph.relations.get(created.id, known_at="2026-11-10T00:00:00Z").props["note"], "first")
            self.assertEqual(graph.relations.get(created.id).props["note"], "second")
            self.assertEqual(graph.relations.versions(created.id)[0].revision, 2)

    def test_preferences_and_decisions(self):
        with kb() as graph:
            graph.entities.create("Maya Lin", "Person", id="person:maya")
            pref = graph.preferences.create(
                "person:maya",
                "wording",
                "page:active-user",
                stance="preference",
                strength=0.9,
                about_entity="definition:active-user",
            )
            graph.preferences.update(pref.id, strength=0.4)
            cleared = graph.preferences.update(pref.id, clear=["strength", "about_entity", "event_time"])
            self.assertIsNone(cleared.strength)
            self.assertIsNone(cleared.about_entity)
            self.assertEqual(len(graph.preferences.versions(pref.id)), 3)
            step = graph.relations.create("person:maya", "COMPARED", "page:active-user")
            decision = graph.decisions.create(
                "Adopt the 28 day definition",
                actor="person:maya",
                steps=[step.id],
                rationale="Matches the dashboard.",
                outcome_entity="page:active-user",
                status="completed",
            )
            graph.decisions.update(decision.id, rationale=None, alternative_entities=[])
            self.assertIsNone(graph.decisions.get(decision.id).rationale)
            graph.decisions.delete(decision.id)
            self.assertIsNone(graph.decisions.get(decision.id))

    def test_batch_rolls_back(self):
        with kb() as graph:
            graph.entities.create("Active user", "Definition")
            with graph.batch() as batch:
                batch.entities.create("Tax API", "Service")
                batch.relations.create("definition:active-user", "MENTIONS", "service:tax-api")
            self.assertIsNotNone(graph.entities.get("service:tax-api"))
            with self.assertRaises(RuntimeError):
                with graph.batch() as batch:
                    batch.entities.create("Nope", "Service", id="service:nope")
                    raise RuntimeError("boom")
            self.assertIsNone(graph.entities.get("service:nope"))

    def test_delete_removes_current_relation(self):
        with kb() as graph:
            graph.entities.create("Maya", "Person", id="person:maya")
            graph.entities.create("Active user", "Definition")
            relation = graph.relations.create("person:maya", "OWNS", "definition:active-user")
            graph.entities.delete("person:maya")
            self.assertIsNone(graph.entities.get("person:maya"))
            self.assertIsNone(graph.relations.get(relation.id))


class SchemaTest(unittest.TestCase):
    def test_strict_warn_and_off(self):
        with kb() as graph:
            graph.schema.define("Definition", props={"text": "string"}, required=["text"])
            with self.assertRaises(ValidationError) as caught:
                graph.insert.facts(
                    {"entities": [{"type": "Definition", "name": "Active user"}]},
                    schema_mode="strict",
                )
            self.assertEqual(caught.exception.code, "missing_required_property")
            self.assertIsNone(graph.entities.get("definition:active-user"))
            warned = graph.insert.facts(
                {"entities": [{"type": "Definition", "name": "Active user"}]},
                schema_mode="warn",
            )
            self.assertEqual(warned.warnings[0].code, "missing_required_property")
            self.assertIsNotNone(graph.entities.get("definition:active-user"))
            quiet = graph.insert.facts(
                {"entities": [{"type": "Thing", "name": "Loose"}]},
                schema_mode="off",
            )
            self.assertEqual(quiet.warnings, [])

    def test_parent_satisfies_endpoint(self):
        with kb(schema_mode="warn") as graph:
            graph.schema.define("Definition", props={"text": "string"}, required=["text"])
            graph.schema.define("Page", parent="Definition")
            graph.schema.define("Metric")
            graph.schema.define_relation("DEFINES", from_types=["Definition"], to_types=["Metric"])
            relation = graph.relations.create(
                "Page:Home",
                "DEFINES",
                "Metric:mau",
                props={"text": "kept on the relation"},
            )
            self.assertEqual(graph.entities.get("page:home").type, "Page")
            self.assertEqual(relation.type, "DEFINES")

    def test_from_tables_reads_no_database(self):
        schema = Schema.from_tables(
            [
                {
                    "name": "growth.users",
                    "columns": [
                        {"name": "person_id", "type": "bigint"},
                        {"name": "last_seen", "type": "date", "nullable": False},
                        {"name": "account_id", "type": "bigint", "references": "growth.accounts"},
                    ],
                },
                {"name": "growth.accounts", "columns": [{"name": "id", "type": "bigint"}]},
            ]
        )
        names = {item["name"] for item in schema.entities}
        self.assertIn("User", names)
        self.assertIn("Account", names)
        self.assertEqual(schema.relations[0]["type"], "HAS_ACCOUNT")
        self.assertEqual(schema.relations[0]["from_max"], 1)

    def test_suggest_and_approve_index_view(self):
        with kb() as graph:
            for index in range(3):
                graph.entities.create(
                    f"Term {index}",
                    "Definition",
                    id=f"definition:term-{index}",
                    props={"origin": "learned", "authority": 0.5, "text": "body"},
                )
            proposals = graph.schema.suggest(min_nodes=3)
            self.assertEqual(proposals[0].type, "Definition")
            graph.schema.approve(proposals[0], index_top_fields=2, create_view=True)
            names = [row["name"] for row in graph.db.fetchall("SELECT name FROM sqlite_master")]
            self.assertIn("v_definition", names)
            self.assertTrue(any(name.startswith("idx_default_Definition_") for name in names))

    def test_from_models_and_entity_set(self):
        class Tags:
            labels: list[str]

        with self.assertRaises(ValidationError) as caught:
            Schema.from_models([Tags])
        self.assertEqual(caught.exception.code, "unsupported_property")

        schema = Schema.from_models([Definition, Company, Page, Person, Owns, Metric])
        by_name = {item["name"]: item for item in schema.entities}
        self.assertEqual(by_name["Definition"]["required"], ["origin"])
        self.assertEqual(by_name["Definition"]["props"]["authority"], "float")
        self.assertEqual(by_name["Definition"]["props"]["summary"], "string")
        self.assertEqual(by_name["Definition"]["index"], ["authority", "origin"])
        self.assertEqual(by_name["Definition"]["description"], "a statement of what a term means")
        self.assertEqual(by_name["Page"]["parent"], "Definition")
        self.assertEqual(by_name["Page"]["required"], ["path"])
        self.assertEqual(by_name["Company"]["props"]["ticker"], "string")
        self.assertEqual(by_name["Metric"]["props"]["unit"], "string")
        self.assertEqual(by_name["Metric"]["index"], ["unit"])
        relations = {item["type"]: item for item in schema.relations}
        self.assertEqual(relations["WORKS_AT"]["from_max"], 1)
        self.assertEqual(relations["WORKS_AT"]["to_types"], ["Company"])
        self.assertIsNone(relations["HAS_TEAMS"]["from_max"])
        self.assertEqual(relations["OWNS"]["to_max"], 1)
        self.assertEqual(relations["OWNS"]["description"], "stewardship")

        clock = Clock("2026-11-01T00:00:00Z")
        with kb(clock=clock, schema=schema, schema_mode="strict") as graph:
            names = [row["name"] for row in graph.db.fetchall("SELECT name FROM sqlite_master")]
            self.assertIn("idx_default_Definition_origin", names)
            self.assertIn("idx_default_Definition_authority", names)
            with self.assertRaises(ValidationError):
                graph.entities.create("Active user", "Definition", props={"authority": "high"})
            with self.assertRaises(ValidationError):
                graph.entities.create("Home", "Page", props={"path": "/"})
            graph.entities.create(
                "A",
                "Definition",
                id="definition:a",
                props={"origin": "learned", "authority": 1},
            )
            clock.value = "2026-11-02T00:00:00Z"
            graph.entities.create(
                "B",
                "Definition",
                id="definition:b",
                props={"origin": "modeled", "authority": 2},
            )
            clock.value = "2026-11-03T00:00:00Z"
            graph.entities.create(
                "C",
                "Definition",
                id="definition:c",
                props={"origin": "learned", "authority": 2},
            )
            graph.entities.create(
                "Home",
                "Page",
                id="page:home",
                props={"path": "/", "origin": "learned"},
            )
            graph.entities.create("Acme", "Company", id="company:acme")
            graph.entities.create("Ann", "Person", id="person:ann")
            graph.relations.create("person:ann", "WORKS_AT", "company:acme")

            definitions = graph.entities.of("def")
            self.assertEqual(definitions.type, "Definition")
            modeled = definitions.list(where={"origin": {">=": "m"}})
            self.assertEqual([item.id for item in modeled.items], ["definition:b"])
            self.assertEqual(definitions.count(where={"origin": "learned"}), 2)
            self.assertEqual(definitions.aggregate("max", "authority"), 2)
            self.assertEqual(definitions.aggregate("sum", "authority", where={"origin": "learned"}), 3)
            newest = definitions.list(order="updated", limit=2)
            self.assertEqual([item.id for item in newest.items], ["definition:c", "definition:b"])
            rest = definitions.list(order="updated", limit=2, cursor=newest.next_cursor)
            self.assertEqual([item.id for item in rest.items], ["definition:a"])
            by_authority = definitions.list(order="-authority", limit=2)
            self.assertEqual([item.id for item in by_authority.items], ["definition:b", "definition:c"])
            with self.assertRaises(ValidationError) as unknown:
                definitions.list(where={"text": "x"})
            self.assertEqual(unknown.exception.code, "unknown_property")
            with self.assertRaises(ValidationError) as bad_op:
                definitions.list(where={"authority": {"prefix": "1"}})
            self.assertEqual(bad_op.exception.code, "invalid_operator")
            with self.assertRaises(ValidationError) as unordered:
                definitions.list(order="summary")
            self.assertEqual(unordered.exception.code, "unordered_field")
            with self.assertRaises(ValidationError):
                definitions.list(order="id", cursor=newest.next_cursor)
            wide = graph.entities.of("Definition", include_subtypes=True)
            wide_ids = [item.id for item in wide.list().items]
            self.assertIn("page:home", wide_ids)
            self.assertNotIn("page:home", [item.id for item in definitions.list().items])
            with self.assertRaises(ValidationError) as shared:
                wide.list(order="origin")
            self.assertEqual(shared.exception.code, "unordered_field")
            linked = graph.entities.of("Company").linked("WORKS_AT", "person:ann")
            self.assertEqual([item.id for item in linked.items], ["company:acme"])
            self.assertEqual(graph.entities.count(type="Definition"), 3)


class RetrieveTest(unittest.TestCase):
    def test_synonyms_and_answerable(self):
        with kb() as graph:
            graph.schema.define(
                "Definition",
                synonyms=["business term"],
                definitions=[{"name": "coverage", "synonyms": ["how many terms"]}],
            )
            graph.entities.create("Active user", "Definition", props={"text": "A distinct person in 28 days."})
            found = graph.retrieve("business term")
            self.assertEqual(found.tiers["seeds"], "synonyms")
            self.assertEqual(found.seeds[0].id, "definition:active-user")
            bare = ontolite.open(":memory:")
            bare.entities.create("Active user", "Definition")
            self.assertEqual(bare.retrieve("business term").tiers["seeds"], "bm25")
            bare.close()
            report = graph.check_answerable("staff size of the active user definition by ad spend")
            self.assertEqual(report.verdict, "partial")
            self.assertIn("ad", report.missing)
            graph.schema.define("Metric")
            missing = graph.check_answerable("metric")
            self.assertEqual(missing.verdict, "not_answerable")
            self.assertIn("metric", missing.missing)

    def test_passage_seeds_entity_and_quotes_original_text(self):
        class Extract:
            def extract(self, text, *, source_id):
                return {"entities": [{"id": "definition:quota", "type": "Definition", "name": "Quota"}]}

        with kb(extractor=Extract()) as graph:
            graph.insert.text("the appendix is quiet", source_id="doc", search_text="ZEBRA-99")
            found = graph.retrieve("ZEBRA-99")
            self.assertEqual(found.seeds[0].id, "definition:quota")
            self.assertNotIn("ZEBRA-99", found.context)
            self.assertIn("the appendix is quiet", found.context)

    def test_min_confidence_skips_weak_evidence_and_relations(self):
        class Extract:
            def extract(self, text, *, source_id):
                return {
                    "entities": [
                        {"id": "definition:quota", "type": "Definition", "name": "Quota", "confidence": 0.2}
                    ]
                }

        with kb(extractor=Extract()) as graph:
            graph.insert.text("token AUTH-503 lives here", source_id="doc")
            self.assertEqual(graph.retrieve("AUTH-503").seeds[0].id, "definition:quota")
            self.assertEqual(graph.retrieve("AUTH-503", min_confidence=0.5).seeds, [])
            graph.entities.create("Maya", "Person", id="person:maya")
            graph.entities.create("Active user", "Definition")
            weak = graph.relations.create("person:maya", "OWNS", "definition:active-user", confidence=0.2)
            found = graph.retrieve("maya", min_confidence=0.5)
            self.assertNotIn(weak.id, [item.id for item in found.subgraph.relations])

    def test_certified_wins_a_tie(self):
        with kb() as graph:
            graph.entities.create("Revenue", "Metric", id="metric:a")
            graph.entities.create("Revenue", "Metric", id="metric:b")
            graph.entities.create("Other", "Metric", id="metric:c")
            relation = graph.relations.create("metric:b", "RELATES", "metric:c")
            graph.relations.certify(relation.id, by="ada")
            found = graph.retrieve("revenue")
            self.assertEqual(found.seeds[0].id, "metric:b")

    def test_source_count_dampens(self):
        class Extract:
            def extract(self, text, *, source_id):
                return {"entities": [{"id": "term:beta", "type": "Term", "name": "Alpha Signal"}]}

        with kb(extractor=Extract()) as graph:
            graph.entities.create("Alpha Signal", "Term", id="term:alpha")
            graph.entities.create("Alpha Signal", "Term", id="term:beta")
            for index in range(6):
                graph.insert.text("Alpha Signal", source_id=f"b{index}")
            found = graph.retrieve("alpha signal")
            self.assertEqual(found.seeds[0].id, "term:alpha")

    def test_embeddings_do_not_need_a_stored_vector(self):
        class Embedder:
            def embed(self, texts):
                return [[float(len(text)), 1.0] for text in texts]

        with kb(embedder=Embedder(), seeds="embeddings") as graph:
            graph.entities.create("Active user", "Definition")
            found = graph.retrieve("the 28 day user definition")
            self.assertEqual(found.tiers["seeds"], "embeddings")
            self.assertTrue(found.seeds)

    def test_hub_path_is_uncertain(self):
        import ontolite.query as query

        previous = query.HUB_DEGREE
        query.HUB_DEGREE = 1
        try:
            with kb() as graph:
                graph.entities.create("Alpha", "Term", id="term:alpha")
                graph.entities.create("Hub", "Term", id="term:hub")
                graph.entities.create("Beta", "Term", id="term:beta")
                graph.relations.create("term:alpha", "LINKS", "term:hub")
                graph.relations.create("term:hub", "LINKS", "term:beta")
                report = graph.check_answerable("alpha beta", terms=["alpha", "beta"])
                self.assertEqual(report.verdict, "uncertain")
                self.assertTrue(report.hub_only)
        finally:
            query.HUB_DEGREE = previous


class TextAndMaintenanceTest(unittest.TestCase):
    def test_llm_regex_and_ceiling(self):
        class Model:
            def generate(self, *, system, user, output):
                self.called = True
                self.assert_output = "entities" in output
                return {"entities": [{"type": "Person", "name": "Maya Lin"}], "relations": []}

        model = Model()
        with kb(llm=model) as graph:
            wrote = graph.insert.text("Maya owns the active user definition.", source_id="notes/1")
            self.assertEqual(wrote.tiers["extraction"], "llm")
            self.assertTrue(model.called)
        with kb(llm=model, extraction="regex") as graph:
            wrote = graph.insert.text("Maya owns the active user definition.", source_id="notes/2")
            self.assertEqual(wrote.tiers["extraction"], "regex")

        class Boom:
            def generate(self, **kwargs):
                raise AssertionError("llm should not be called")

        with kb(llm=Boom(), level="max", max_tier="balanced") as graph:
            wrote = graph.insert.text("hello", source_id="notes/3")
            self.assertEqual(wrote.tiers["extraction"], "regex")
            self.assertEqual(graph.tiers["effective"], "balanced")

    def test_replace_source_keeps_certified_and_comments(self):
        class Extract:
            def __init__(self):
                self.drop = False

            def extract(self, text, *, source_id):
                if self.drop:
                    return {"entities": [{"type": "Person", "name": "Maya"}], "relations": []}
                return {
                    "entities": [{"type": "Person", "name": "Maya"}],
                    "relations": [
                        {"from_entity": "Person:Maya", "type": "OWNS", "to_entity": "Definition:Active user"}
                    ],
                }

        extractor = Extract()
        with kb(extractor=extractor) as graph:
            first = graph.insert.text("Maya owns it.", source_id="notes")
            relation_id = first.relations[0].id
            graph.relations.certify(relation_id, by="ada")
            note = graph.comments.add("person:maya", "keep me")
            extractor.drop = True
            replaced = graph.insert.text("Maya is mentioned.", source_id="notes", replace_source=True)
            self.assertIn(relation_id, replaced.source_diff.kept)
            self.assertIsNotNone(graph.relations.get(relation_id))
            self.assertEqual(graph.comments.list("person:maya").items[0].id, note.id)
            self.assertIsNotNone(graph.entities.get("person:maya"))

    def test_replace_source_retires_an_uncertified_fact(self):
        class Extract:
            def __init__(self):
                self.drop = False

            def extract(self, text, *, source_id):
                if self.drop:
                    return {"entities": [{"type": "Person", "name": "Maya"}], "relations": []}
                return {
                    "relations": [
                        {"from_entity": "Person:Maya", "type": "OWNS", "to_entity": "Definition:Active user"}
                    ]
                }

        extractor = Extract()
        with kb(extractor=extractor) as graph:
            first = graph.insert.text("old", source_id="notes")
            relation_id = first.relations[0].id
            extractor.drop = True
            replaced = graph.insert.text("new", source_id="notes", replace_source=True)
            self.assertIn(relation_id, replaced.source_diff.retired)
            self.assertIsNone(graph.relations.get(relation_id))

    def test_maintenance_diff_and_usage(self):
        clock = Clock("2026-11-10T00:00:00Z")
        with kb(clock=clock) as graph:
            graph.entities.create("Active user", "Definition", id="definition:active-user")
            graph.comments.add("definition:active-user", "a note")
            change = graph.diff("2026-11-01T00:00:00Z", "2026-11-25T00:00:00Z")
            self.assertIn("definition:active-user", change.entities_created)
            self.assertTrue(change.comments_added)
            plan = graph.maintenance.decay(half_life_days=30)
            self.assertTrue(plan.dry_run)
            self.assertIsNone(graph.entities.get("definition:active-user").relevance)
            graph.maintenance.decay(half_life_days=30, dry_run=False)
            self.assertIsNotNone(graph.entities.get("definition:active-user").relevance)
            prune_plan = graph.maintenance.prune(min_relevance=0.9)
            self.assertIn("definition:active-user", prune_plan.entities)
            self.assertIsNotNone(graph.entities.get("definition:active-user"))
            graph.maintenance.prune(min_relevance=0.9, dry_run=False)
            self.assertIsNone(graph.entities.get("definition:active-user"))
            self.assertEqual(
                graph.entities.list(type="Definition", include_archived=True).items[0].id,
                "definition:active-user",
            )
            graph.entities.update("definition:active-user", archived=False)
            self.assertIsNotNone(graph.entities.get("definition:active-user"))
            graph.usage.hit("definition:active-user", weight=3)
            graph.entities.create("Other", "Definition", id="definition:other")
            graph.usage.hit("definition:other", weight=1)
            ranked = graph.entities.list(type="Definition", order="usage")
            self.assertEqual(ranked.items[0].id, "definition:active-user")
            graph.meta.set("last_dream_at", "2026-11-25T00:00:00Z")
            self.assertEqual(graph.meta.get("last_dream_at"), "2026-11-25T00:00:00Z")
            pairs = graph.maintenance.duplicates(type="Definition")
            self.assertIsInstance(pairs, list)
            report = graph.readiness()
            self.assertTrue(report.ready)
            self.assertIn("entities", report.counts)

    def test_merge_unmerge_and_dedupe(self):
        with kb() as graph:
            graph.entities.create("Maya Lin", "Person", id="person:maya")
            graph.entities.create("Maya L", "Person", id="person:maya-l")
            graph.entities.create("Active user", "Definition")
            relation = graph.relations.create("person:maya-l", "OWNS", "definition:active-user")
            record = graph.entities.merge("person:maya", "person:maya-l", reason="same person")
            self.assertIsNone(graph.entities.get("person:maya-l"))
            self.assertEqual(graph.relations.get(relation.id).from_entity, "person:maya")
            graph.entities.unmerge(record.id)
            self.assertEqual(graph.entities.get("person:maya-l").name, "Maya L")
            self.assertEqual(graph.relations.get(relation.id).from_entity, "person:maya-l")
            graph.relations.create("person:maya", "KNOWS", "person:maya-l", id="relation:one", props={"x": 1})
            graph.relations.create("person:maya", "KNOWS", "person:maya-l", id="relation:two", props={"y": 2})
            planned = graph.maintenance.dedupe_relations()
            self.assertTrue(planned.dry_run)
            self.assertIsNotNone(graph.relations.get("relation:two"))
            graph.maintenance.dedupe_relations(dry_run=False)
            kept = graph.relations.get("relation:one")
            self.assertEqual(kept.props, {"x": 1, "y": 2})
            self.assertIsNone(graph.relations.get("relation:two"))

    def test_namespace_sql_and_json_text(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "tenant.db")
            with ontolite.open(path, namespace="billing") as billing:
                billing.entities.create("Invoice", "Definition", id="definition:invoice")
                self.assertEqual(billing.namespace, "billing")
            with ontolite.open(path, namespace="growth") as growth:
                self.assertIsNone(growth.entities.get("definition:invoice"))
                self.assertEqual(growth.sql("SELECT id FROM entities"), [])
            with ontolite.open(path, namespace="billing") as billing:
                rows = billing.sql("SELECT id, name FROM entities WHERE type = ? ORDER BY id", ["Definition"])
                self.assertEqual(rows, [{"id": "definition:invoice", "name": "Invoice"}])
                kind = billing.db.fetchone("SELECT typeof(props) AS kind FROM ol_entity")
                self.assertEqual(kind["kind"], "text")
                with self.assertRaises(ValidationError):
                    billing.sql("SELECT * FROM ol_entity")

    def test_open_does_not_start_a_thread(self):
        before = threading.active_count()
        with kb() as graph:
            graph.insert.facts({"entities": [{"type": "Definition", "name": "Active user"}]})
        self.assertEqual(threading.active_count(), before)


class CliTest(unittest.TestCase):
    def test_readiness_and_mcp_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "cli.db")
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = main([path, "readiness"])
            self.assertEqual(code, 0)
            self.assertIn("entities", buffer.getvalue())
            with ontolite.open(path) as graph:
                response = _dispatch(graph, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = [tool["name"] for tool in response["result"]["tools"]]
            self.assertIn("retrieve", names)
            self.assertIn("insert_facts", names)
            self.assertIn("certify", names)


if __name__ == "__main__":
    unittest.main()
