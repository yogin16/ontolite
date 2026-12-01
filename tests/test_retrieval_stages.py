"""Offline tests for retrieval stages: query planner, seeding & vector cache, PPR traversal, rerankers, and answerability."""

from __future__ import annotations

import json
import unittest

from _helpers import DeterministicEmbedder, kb


class RetrievalStagesTest(unittest.TestCase):
    def test_query_planner_none_synonyms_llm_plan_and_sandboxed_llm_sql(self):
        schema = {
            "entities": [
                {
                    "name": "Definition",
                    "synonyms": ["business term"],
                    "props": {"origin": "string", "authority": "float"},
                    "index": ["origin", "authority"],
                },
                {"name": "Person"},
                {"name": "Company"},
            ],
            "relations": [{"type": "WORKS_AT", "from": {"types": ["Person"], "max_count": 1}, "to": {"types": ["Company"]}}],
        }

        with kb(schema=schema, contradiction="supersede") as graph:
            graph.entities.create("Active user", "Definition", props={"origin": "modeled", "authority": 0.9})
            graph.entities.create("Draft user", "Definition", props={"origin": "learned", "authority": 0.2})
            graph.relations.create("Person:Ann", "WORKS_AT", "Company:Acme", event_time="2020-01-01")
            graph.relations.create("Person:Ann", "WORKS_AT", "Company:Globex", event_time="2024-01-01")

            r_none = graph.retrieve("business term", query_planner="none", seeds="bm25")
            self.assertEqual(r_none.tiers["query_planner"], "none")
            self.assertEqual(r_none.seeds, [])

            r_syn = graph.retrieve("business term", query_planner="synonyms", seeds="synonyms")
            self.assertEqual(r_syn.tiers["query_planner"], "synonyms")
            self.assertTrue(r_syn.seeds)

            class PlanLLM:
                model = "mock-plan-llm"

                def generate(self, *, system, user, output):
                    q = json.loads(user)["query"]
                    if "2021" in q:
                        return {"subqueries": ["Ann"], "as_of": "2021-06-01"}
                    return {
                        "subqueries": ["user"],
                        "type": "Definition",
                        "where": {"origin": "modeled", "bogus_field": "ignored"},
                    }

            graph.llm = PlanLLM()
            r_plan = graph.retrieve("show modeled user metrics", query_planner="llm_plan")
            self.assertEqual(r_plan.tiers["query_planner"], "llm_plan")
            self.assertEqual([s.id for s in r_plan.seeds], ["definition:active-user"])

            r_past = graph.retrieve("where did Ann work in 2021?", query_planner="llm_plan")
            self.assertIn("Acme", r_past.context)
            self.assertNotIn("Globex", r_past.context)

            class SafeSQLLLM:
                model = "mock-sql-llm"

                def generate(self, *, system, user, output):
                    return {
                        "sql": "SELECT id, name FROM entities WHERE type = ? AND json_extract(props, '$.origin') = ?",
                        "params": ["Definition", "modeled"],
                    }

            graph.llm = SafeSQLLLM()
            r_sql = graph.retrieve("modeled definitions", query_planner="llm_sql")
            self.assertEqual(r_sql.tiers["query_planner"], "llm_sql")
            self.assertIn("SQL |", r_sql.context)
            self.assertEqual(r_sql.seeds[0].id, "definition:active-user")
            self.assertEqual(r_sql.trace["query_planner"]["sql_rows"], 1)

            for unsafe_sql in ("DROP TABLE entities", "SELECT * FROM ol_entity"):
                class UnsafeSQLLLM:
                    def generate(self, *, system, user, output, _sql=unsafe_sql):
                        return {"sql": _sql, "params": []}

                graph.llm = UnsafeSQLLLM()
                r_safe = graph.retrieve("Active user", query_planner="llm_sql")
                self.assertIn("sql_fallback:", r_safe.trace["query_planner"].get("note", ""))
                self.assertIsNotNone(graph.entities.get("definition:active-user"))

    def test_vector_cache_and_reindex_embeddings(self):
        embedder = DeterministicEmbedder()
        with kb(embedder=embedder, seeds="embeddings", vector_cache=True) as graph:
            graph.entities.create("Active user", "Definition", props={"text": "28 day active user"})
            graph.entities.create("Annual revenue", "Metric", props={"text": "billing ARR"})

            stats = graph.maintenance.reindex_embeddings()
            self.assertEqual(stats["total"], 2)
            self.assertEqual(stats["indexed"], 2)
            self.assertEqual(stats["cached"], 0)
            calls_after_reindex = len(embedder.calls)

            stats2 = graph.maintenance.reindex_embeddings()
            self.assertEqual(stats2["indexed"], 0)
            self.assertEqual(stats2["cached"], 2)
            self.assertEqual(len(embedder.calls), calls_after_reindex)

            found = graph.retrieve("28 day MAU definition")
            self.assertEqual(found.seeds[0].id, "definition:active-user")
            self.assertEqual(found.trace["seeds"]["cache_hits"], 2)
            self.assertEqual(found.trace["seeds"]["embedded"], 0)
            self.assertEqual(len(embedder.calls), calls_after_reindex + 1)
            self.assertEqual(embedder.calls[-1], ["28 day MAU definition"])

            graph.entities.update("definition:active-user", props={"text": "30 day active user"})
            found2 = graph.retrieve("30 day active user")
            self.assertEqual(found2.trace["seeds"]["cache_hits"], 1)
            self.assertEqual(found2.trace["seeds"]["embedded"], 1)

    def test_ppr_traversal_hub_dampening_and_certification_boost(self):
        with kb() as graph:
            graph.entities.create("Anchor", "Node", id="node:anchor")
            graph.entities.create("Certified Leaf", "Node", id="node:certified-leaf")
            graph.entities.create("Plain Leaf", "Node", id="node:plain-leaf")
            graph.entities.create("Noisy Hub", "Node", id="node:noisy-hub")
            rel_cert = graph.relations.create("node:anchor", "LINKS", "node:certified-leaf")
            graph.relations.certify(rel_cert.id, by="reviewer")
            graph.relations.create("node:anchor", "LINKS", "node:plain-leaf")
            graph.relations.create("node:anchor", "LINKS", "node:noisy-hub")
            for i in range(15):
                graph.entities.create(f"Spoke {i}", "Node", id=f"node:spoke-{i:02d}")
                graph.relations.create("node:noisy-hub", "LINKS", f"node:spoke-{i:02d}")

            bfs_res = graph.retrieve("Anchor", traversal="bfs", depth=2)
            ppr_res = graph.retrieve("Anchor", traversal="ppr", depth=2)
            self.assertEqual([s.id for s in ppr_res.seeds], ["node:anchor"])
            self.assertEqual(bfs_res.tiers["traversal"], "bfs")
            self.assertEqual(ppr_res.tiers["traversal"], "ppr")
            ppr_ids = [e.id for e in ppr_res.subgraph.entities]
            self.assertEqual(ppr_ids[0], "node:anchor")
            self.assertLess(ppr_ids.index("node:certified-leaf"), ppr_ids.index("node:plain-leaf"))
            self.assertLess(ppr_ids.index("node:plain-leaf"), ppr_ids.index("node:noisy-hub"))

    def test_rerankers_lexical_embedding_and_llm(self):
        class MultiExtract:
            def extract(self, text, *, source_id):
                return {"entities": [{"id": "definition:k8s", "type": "Definition", "name": "Kubernetes"}]}

        embedder = DeterministicEmbedder()
        with kb(extractor=MultiExtract(), embedder=embedder) as graph:
            graph.insert.text("Kubernetes notes about billing and invoice totals.", source_id="doc-billing")
            graph.insert.text("Kubernetes cluster pods and k8s deployment guide.", source_id="doc-k8s")

            r_lex = graph.retrieve("kubernetes cluster pods", reranker="lexical")
            self.assertEqual(r_lex.tiers["reranker"], "lexical")

            r_emb = graph.retrieve("kubernetes cluster pods", reranker="embedding")
            self.assertEqual(r_emb.tiers["reranker"], "embedding")
            source_lines = [line for line in r_emb.context.splitlines() if line.startswith("SOURCE |")]
            self.assertIn("cluster pods", source_lines[0])

            class ReverseRerankLLM:
                model = "mock-rerank-llm"

                def generate(self, *, system, user, output):
                    passages = json.loads(user)["passages"]
                    return {"order": list(reversed(range(len(passages))))}

            graph.llm = ReverseRerankLLM()
            r_llm = graph.retrieve("kubernetes cluster pods", reranker="llm")
            self.assertEqual(r_llm.tiers["reranker"], "llm")
            self.assertEqual(r_llm.trace["reranker"]["escalated"], 1)

    def test_answerability_lexical_and_llm_escalation_only_on_gray_zone(self):
        class AnswerLLM:
            model = "mock-answer-llm"

            def __init__(self):
                self.calls = 0

            def generate(self, *, system, user, output):
                self.calls += 1
                return {"verdict": "answerable", "reason": "implicitly covered by definition props"}

        llm = AnswerLLM()
        with kb(llm=llm, answerability="llm") as graph:
            graph.entities.create("Active user", "Definition", props={"text": "28 day active user"})

            rep_ok = graph.check_answerable("active user")
            self.assertEqual(rep_ok.verdict, "answerable")
            self.assertEqual(rep_ok.tier, "lexical")
            self.assertEqual(llm.calls, 0)

            rep_no = graph.check_answerable("quantum astrophysics")
            self.assertEqual(rep_no.verdict, "not_answerable")
            self.assertEqual(rep_no.tier, "lexical")
            self.assertEqual(llm.calls, 0)

            rep_partial = graph.check_answerable("active user retention spend")
            self.assertEqual(rep_partial.verdict, "answerable")
            self.assertEqual(rep_partial.tier, "llm")
            self.assertEqual(llm.calls, 1)


if __name__ == "__main__":
    unittest.main()
