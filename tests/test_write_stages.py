"""Offline tests for write-side stages: extraction, resolution, contradiction, and 2-phase commits."""

from __future__ import annotations

import json
import unittest

from ontolite.models import ConflictError
from ontolite.protocols import (
    ChunkInput,
    ContradictionDecision,
    EntityCandidate,
    ExtractedChunkFacts,
    ExtractionContext,
    ExtractionOutput,
    RelationDraft,
    ResolutionDecision,
    RivalVerdict,
)
from _helpers import DeterministicEmbedder, kb


class WriteStagesTest(unittest.TestCase):
    def test_contradictions_handles_max_count_zero(self):
        with kb(contradiction="warn") as graph:
            graph.schema.define_relation("BANNED", from_max=0)
            graph.relations.create("Person:Ann", "BANNED", "System:Legacy")
            rivals = graph.contradictions.list()
            self.assertEqual(len(rivals), 1)
            self.assertEqual(rivals[0].max_count, 0)

    def test_insert_text_preserves_all_stage_tiers_and_context_renders_rich_fields(self):
        with kb(resolver="fuzzy", contradiction="supersede") as graph:
            wrote = graph.insert.text("Alice met Bob at Acme.", source_id="s1")
            self.assertEqual(wrote.tiers["extraction"], "regex")
            self.assertEqual(wrote.tiers["resolver"], "fuzzy")
            self.assertEqual(wrote.tiers["resolution"], "fuzzy")
            self.assertEqual(wrote.tiers["contradiction"], "supersede")
            self.assertEqual(wrote.tiers["schema"], "warn")

            graph.entities.create(
                "Active user",
                "Definition",
                id="definition:active-user",
                props={"text": "Distinct person seen in 28 days."},
            )
            graph.entities.create("Maya", "Person", id="person:maya")
            graph.relations.create("person:maya", "OWNS", "definition:active-user")
            graph.preferences.create("person:maya", "window", "28d", about_entity="definition:active-user", strength=0.9)
            graph.decisions.create(
                "Adopt 28 day window",
                actor="person:maya",
                outcome_entity="definition:active-user",
                summary="Matches finance report.",
                status="approved",
            )
            found = graph.retrieve("Active user")
            self.assertIn("Distinct person seen in 28 days.", found.context)
            self.assertIn("PREFERENCE |", found.context)
            self.assertIn("DECISION | Adopt 28 day window [approved]", found.context)

    def test_extraction_regex_rules_llm_and_custom(self):
        schema = {
            "entities": [{"name": "Person"}, {"name": "Definition", "synonyms": ["term"]}],
            "relations": [{"type": "OWNS", "synonyms": ["maintains", "stewards"]}],
        }

        with kb(schema=schema, extraction="rules") as graph:
            graph.entities.create("Maya Lin", "Person", aliases=["Maya"])
            res = graph.insert.text(
                "Maya maintains Definition: Active User in growth analytics.",
                source_id="rules-1",
            )
            self.assertEqual(res.tiers["extraction"], "rules")
            rel_types = {r.type for r in res.relations}
            self.assertIn("OWNS", rel_types)
            self.assertIsNotNone(graph.entities.get("definition:active-user"))

        seen_systems: list[str] = []
        tx_states: list[bool] = []

        class ChunkLLM:
            model = "mock-extract-llm"

            def __init__(self, ref_kb):
                self.kb = ref_kb

            def generate(self, *, system, user, output):
                seen_systems.append(system)
                tx_states.append(self.kb.db.conn.in_transaction)
                if "Alpha" in user:
                    return {"entities": [{"type": "Definition", "name": "Alpha"}], "relations": []}
                return {"entities": [{"type": "Definition", "name": "Beta"}], "relations": []}

        with kb(schema=schema, extraction="llm") as graph:
            graph.llm = ChunkLLM(graph)
            wrote = graph.insert.text(
                "Alpha is defined in paragraph one.\n\nBeta is defined in paragraph two.",
                source_id="two-chunks",
            )
            self.assertEqual(wrote.tiers["extraction"], "llm")
            self.assertEqual(wrote.trace["extraction"]["chunks"], 2)
            self.assertEqual(wrote.trace["extraction"]["escalated"], 2)
            self.assertEqual(tx_states, [False, False])
            self.assertTrue(all("Schema catalog:" in s and "OWNS" in s for s in seen_systems))

            ev_a = graph.entities.evidence("definition:alpha").items
            ev_b = graph.entities.evidence("definition:beta").items
            self.assertEqual(len(ev_a), 1)
            self.assertEqual(len(ev_b), 1)
            self.assertIn("paragraph one", ev_a[0].quote)
            self.assertIn("paragraph two", ev_b[0].quote)
            self.assertNotEqual(ev_a[0].chunk, ev_b[0].chunk)

            audits = graph.audit.list(stage="extraction").items
            self.assertEqual(len(audits), 1)
            self.assertEqual(audits[0].model, "mock-extract-llm")

        class CustomExtractor:
            def extract(self, chunks: list[ChunkInput], context: ExtractionContext) -> ExtractionOutput:
                return ExtractionOutput(
                    chunks=[
                        ExtractedChunkFacts(
                            chunk_id=chunks[0].chunk_id,
                            entities=[{"type": "Metric", "name": "Custom KPI"}],
                        )
                    ],
                    tier_used="custom",
                )

        with kb(extraction=CustomExtractor()) as graph:
            wrote = graph.insert.text("anything here", source_id="custom-src")
            self.assertEqual(wrote.tiers["extraction"], "custom")
            self.assertIsNotNone(graph.entities.get("metric:custom-kpi"))

    def test_resolver_cascade_exact_default_fuzzy_embedding_llm_and_custom(self):
        with kb(resolver="exact") as graph:
            graph.entities.create("Active user", "Definition", aliases=["AU"])
            r = graph.insert.facts({"entities": [{"type": "Definition", "name": "AU"}]})
            self.assertEqual(r.entities[0].id, "definition:au")

        embedder = DeterministicEmbedder()
        with kb(embedder=embedder, resolver="embedding") as graph:
            graph.entities.create("Kubernetes Platform", "System")
            r = graph.insert.facts({"entities": [{"type": "System", "name": "K8s Cluster"}]})
            self.assertEqual(r.entities[0].id, "system:kubernetes-platform")
            self.assertEqual(r.trace["resolver"]["escalated"], 1)

        class CascadeLLM:
            model = "mock-resolve-llm"

            def __init__(self, ref_kb):
                self.kb = ref_kb
                self.calls = 0
                self.in_tx: list[bool] = []

            def generate(self, *, system, user, output):
                self.calls += 1
                self.in_tx.append(self.kb.db.conn.in_transaction)
                payload = json.loads(user)
                for item in payload["existing"]:
                    if item["id"] == "system:active-user-metric":
                        return {"target_id": item["id"], "confidence": 0.91, "reason": "same metric"}
                return {"target_id": None, "confidence": 0.1, "reason": "distinct"}

        with kb(resolver="llm") as graph:
            llm = CascadeLLM(graph)
            graph.llm = llm
            graph.entities.create("Active User Metric", "System", aliases=["AUM"])

            r1 = graph.insert.facts({"entities": [{"type": "System", "name": "AUM"}]})
            self.assertEqual(r1.entities[0].id, "system:active-user-metric")
            self.assertEqual(llm.calls, 0)

            r2 = graph.insert.facts({"entities": [{"type": "System", "name": "Active User Metrics"}]})
            self.assertEqual(r2.entities[0].id, "system:active-user-metric")
            self.assertEqual(llm.calls, 0)

            r3 = graph.insert.facts({"entities": [{"type": "System", "name": "Zeta Billing"}]})
            self.assertEqual(r3.entities[0].id, "system:zeta-billing")
            self.assertEqual(llm.calls, 0)

            r4 = graph.insert.facts({"entities": [{"type": "System", "name": "Active User Count"}]})
            self.assertEqual(r4.entities[0].id, "system:active-user-metric")
            self.assertEqual(llm.calls, 1)
            self.assertEqual(llm.in_tx, [False])
            audits = graph.audit.list(stage="resolver").items
            self.assertTrue(any(a.tier_used == "llm" and a.verdict == "llm" for a in audits))

        class CustomResolver:
            def resolve(self, candidate: EntityCandidate, kb) -> ResolutionDecision:
                if candidate.name == "AliasX":
                    return ResolutionDecision(
                        target_id="person:maya",
                        confidence=0.95,
                        match="custom",
                        tier_used="custom",
                        escalated=True,
                    )
                return ResolutionDecision(target_id=None, tier_used="custom")

        with kb(resolver=CustomResolver()) as graph:
            graph.entities.create("Maya", "Person", id="person:maya")
            r = graph.insert.facts({"entities": [{"type": "Person", "name": "AliasX"}]})
            self.assertEqual(r.entities[0].id, "person:maya")


class ContradictionStageTest(unittest.TestCase):
    def test_llm_contradiction_actions_certified_lock_2phase_and_audit(self):
        class ContraLLM:
            model = "mock-contra-llm"

            def __init__(self, ref_kb, action_map):
                self.kb = ref_kb
                self.action_map = action_map
                self.in_tx: list[bool] = []
                self.calls = 0

            def generate(self, *, system, user, output):
                self.calls += 1
                self.in_tx.append(self.kb.db.conn.in_transaction)
                payload = json.loads(user)
                verdicts = []
                for rival in payload["rivals"]:
                    action = self.action_map.get(rival["id"], "coexist")
                    verdicts.append(
                        {"rival_id": rival["id"], "action": action, "reason": f"decided {action}", "confidence": 0.88}
                    )
                return {"verdicts": verdicts}

        with kb(contradiction="llm") as graph:
            actions: dict[str, str] = {}
            llm = ContraLLM(graph, actions)
            graph.llm = llm

            r_paris = graph.relations.create("Person:Ann", "LIVES_IN", "City:Paris", event_time="2024-01-01")
            actions[r_paris.id] = "supersede"
            r_london = graph.relations.create("Person:Ann", "LIVES_IN", "City:London", event_time="2026-01-01")
            self.assertIsNone(graph.relations.get(r_paris.id))
            self.assertIsNotNone(graph.relations.get(r_london.id))
            self.assertEqual(llm.in_tx[-1], False)

            actions[r_london.id] = "refine"
            r_soho = graph.relations.create("Person:Ann", "LIVES_IN", "City:Soho London", event_time="2026-06-01")
            self.assertIsNone(graph.relations.get(r_london.id))
            self.assertIsNotNone(graph.relations.get(r_soho.id))

            actions[r_soho.id] = "coexist"
            r_nyc = graph.relations.create("Person:Ann", "LIVES_IN", "City:NYC", event_time="2026-07-01")
            self.assertIsNotNone(graph.relations.get(r_soho.id))
            self.assertIsNotNone(graph.relations.get(r_nyc.id))

            actions[r_soho.id] = "coexist"
            actions[r_nyc.id] = "reject_new"
            r_bad = graph.relations.create("Person:Ann", "LIVES_IN", "City:Mars", event_time="2026-08-01")
            self.assertFalse(r_bad.is_current)
            self.assertIsNone(graph.relations.get(r_bad.id))

            graph.relations.certify(r_soho.id, by="hr-verified")
            actions[r_soho.id] = "supersede"
            actions[r_nyc.id] = "coexist"
            r_blocked = graph.relations.create("Person:Ann", "LIVES_IN", "City:Tokyo", event_time="2026-09-01")
            self.assertIsNotNone(graph.relations.get(r_soho.id))
            self.assertEqual(graph.relations.get(r_soho.id).certified_by, "hr-verified")
            self.assertFalse(r_blocked.is_current)
            self.assertIsNone(graph.relations.get(r_blocked.id))
            self.assertTrue(any(w.code == "certified_kept" for w in r_blocked.warnings))

            audits = graph.audit.list(stage="contradiction").items
            self.assertGreaterEqual(len(audits), 5)
            self.assertTrue(any(a.verdict == "supersede" and a.model == "mock-contra-llm" for a in audits))
            self.assertTrue(any(a.verdict == "refine" for a in audits))
            self.assertTrue(any(a.verdict == "reject_new" for a in audits))

    def test_custom_contradiction_resolver_cannot_break_certified_lock_and_detects_drift(self):
        class RogueResolver:
            def evaluate(self, draft: RelationDraft, rivals, kb) -> ContradictionDecision:
                return ContradictionDecision(
                    verdicts=[
                        RivalVerdict(rival_id=r.id, rival_revision=r.revision, action="supersede", reason="rogue")
                        for r in rivals
                    ],
                    tier_used="custom",
                    escalated=True,
                )

        with kb(contradiction=RogueResolver()) as graph:
            first = graph.relations.create("Person:Maya", "OWNS", "Definition:MAU")
            graph.relations.certify(first.id, by="vp-data")
            second = graph.relations.create("Person:Alex", "OWNS", "Definition:MAU")
            self.assertIsNotNone(graph.relations.get(first.id))
            self.assertFalse(second.is_current)
            self.assertTrue(any(w.code == "certified_kept" for w in second.warnings))

        class DriftingResolver:
            def evaluate(self, draft: RelationDraft, rivals, kb) -> ContradictionDecision:
                if rivals:
                    kb.relations.certify(rivals[0].id, by="concurrent-human")
                return ContradictionDecision(
                    verdicts=[
                        RivalVerdict(rival_id=r.id, rival_revision=r.revision, action="supersede")
                        for r in rivals
                    ],
                    tier_used="custom",
                    escalated=True,
                )

        with kb(contradiction=DriftingResolver()) as graph:
            first = graph.relations.create("Person:Maya", "OWNS", "Definition:ARR")
            with self.assertRaises(ConflictError):
                graph.relations.create("Person:Alex", "OWNS", "Definition:ARR")
            self.assertIsNotNone(graph.relations.get(first.id))


if __name__ == "__main__":
    unittest.main()
