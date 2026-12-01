"""Offline deterministic (and optional live-endpoint) tier comparison runner for OntoLite."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import ontolite
from ontolite.adapters.local_llm import OpenAICompatibleEmbedder, OpenAICompatibleModel

TIERS = ("light", "balanced", "semantic", "max")
DATASET_PATH = Path(__file__).parent / "datasets" / "golden.jsonl"


class _EvalEmbedder:
    """Deterministic keyword-bucket embedder for reproducible offline evals."""

    model = "eval-offline-embed"

    def __init__(self):
        self.calls = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        vecs: list[list[float]] = []
        for text in texts:
            low = text.lower()
            vecs.append(
                [
                    1.0 if any(k in low for k in ("kubernetes", "k8s", "container", "orchestration", "cluster")) else 0.0,
                    1.0 if any(k in low for k in ("active", "user", "mau", "28", "business term")) else 0.0,
                    1.0 if "ann" in low.split() else 0.0,
                    1.0 if "anchor" in low else 0.0,
                    0.0,
                ]
            )
        return vecs


class _EvalLLM:
    """Deterministic offline LLM mock implementing `LLMClient` for reproducible evals."""

    model = "eval-offline-llm"

    def __init__(self):
        self.calls = 0

    def generate(self, *, system: str, user: str, output: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        if "verdicts" in output:
            payload = json.loads(user)
            rel_type = payload.get("new_relation", {}).get("type")
            action = "supersede" if rel_type in {"WORKS_AT", "OWNS"} else "coexist"
            return {
                "verdicts": [
                    {"rival_id": r["id"], "action": action, "reason": f"{action} for {rel_type}", "confidence": 0.9}
                    for r in payload.get("rivals", [])
                ]
            }
        if "verdict" in output:
            payload = json.loads(user)
            if payload.get("lexical_verdict") == "partial" and payload.get("matched_entities"):
                return {"verdict": "answerable", "reason": "covered by definition props"}
            return {"verdict": payload.get("lexical_verdict", "not_answerable"), "reason": "insufficient evidence"}
        if "subqueries" in output:
            q = json.loads(user).get("query", "")
            return {"subqueries": [q]}
        if "order" in output:
            passages = json.loads(user).get("passages", [])
            return {"order": list(range(len(passages)))}
        return {"entities": [], "relations": []}


def _seed_corpus(kb: Any) -> None:
    # 1) Temporal employer history
    kb.relations.create("Person:Ann", "WORKS_AT", "Company:Acme", event_time="2020-01-01")
    kb.relations.create("Person:Ann", "WORKS_AT", "Company:Globex", event_time="2024-01-01")

    # 2) Certified ownership lock + attempted conflicting write
    kb.entities.create(
        "Active user",
        "Definition",
        id="definition:active-user",
        props={"text": "Distinct active person in a 28-day rolling window."},
    )
    owns_maya = kb.relations.create("Person:Maya", "OWNS", "definition:active-user", event_time="2025-01-01")
    kb.relations.certify(owns_maya.id, by="data-governance")
    kb.relations.create("Person:Alex", "OWNS", "definition:active-user", event_time="2026-01-01")

    # 3) Semantic paraphrase target
    kb.entities.create(
        "Kubernetes Platform",
        "System",
        id="system:kubernetes-platform",
        props={"text": "Internal K8s deployment runtime"},
    )

    # 4) Hub graph: anchor -> certified leaf, plain leaf, noisy 15-spoke hub
    kb.entities.create("Anchor", "Node", id="node:anchor")
    kb.entities.create("Certified Leaf", "Node", id="node:certified-leaf")
    kb.entities.create("Plain Leaf", "Node", id="node:plain-leaf")
    kb.entities.create("Noisy Hub", "Node", id="node:noisy-hub")
    cert_edge = kb.relations.create("node:anchor", "LINKS", "node:certified-leaf")
    kb.relations.certify(cert_edge.id, by="graph-curator")
    kb.relations.create("node:anchor", "LINKS", "node:plain-leaf")
    kb.relations.create("node:anchor", "LINKS", "node:noisy-hub")
    for idx in range(15):
        kb.entities.create(f"Spoke {idx:02d}", "Node", id=f"node:spoke-{idx:02d}")
        kb.relations.create("node:noisy-hub", "LINKS", f"node:spoke-{idx:02d}")


def _evaluate_case(kb: Any, case: dict[str, Any]) -> tuple[bool, int]:
    escalations = 0
    if case["kind"] == "retrieve":
        kwargs: dict[str, Any] = {"k": 5}
        if case.get("as_of"):
            kwargs["as_of"] = case["as_of"]
        res = kb.retrieve(case["query"], **kwargs)
        for stage_trace in res.trace.values():
            if isinstance(stage_trace, dict):
                escalations += int(stage_trace.get("escalated") or 0)
        ok = True
        for needle in case.get("expect_in_context") or []:
            if needle not in res.context:
                ok = False
        for banned in case.get("forbid_in_context") or []:
            if banned in res.context:
                ok = False
        if case.get("expect_top_seed"):
            top = res.seeds[0].id if res.seeds else None
            if top != case["expect_top_seed"]:
                ok = False
        if case.get("expect_entity_order"):
            ids = [e.id for e in res.subgraph.entities]
            first, second = case["expect_entity_order"]
            if first not in ids or second not in ids or ids.index(first) >= ids.index(second):
                ok = False
        return ok, escalations

    report = kb.check_answerable(case["query"])
    if report.tier == "llm":
        escalations += 1
    return report.verdict == case["expect_verdict"], escalations


def run_eval(dataset_path: Path, *, base_url: str | None, model: str, embed_model: str) -> list[dict[str, Any]]:
    cases = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    schema = {
        "entities": [
            {"name": "Definition", "synonyms": ["business term"]},
            {"name": "Person"},
            {"name": "Company"},
            {"name": "System"},
            {"name": "Node"},
        ],
        "relations": [
            {"type": "WORKS_AT", "from": {"types": ["Person"], "max_count": 1}, "to": {"types": ["Company"]}},
            {"type": "OWNS", "to": {"types": ["Definition"], "max_count": 1}},
        ],
    }

    rows: list[dict[str, Any]] = []
    for tier in TIERS:
        if base_url:
            llm: Any = OpenAICompatibleModel(model, base_url=base_url) if tier == "max" else None
            embedder: Any = OpenAICompatibleEmbedder(embed_model, base_url=base_url) if tier in {"semantic", "max"} else None
        else:
            llm = _EvalLLM() if tier == "max" else None
            embedder = _EvalEmbedder() if tier in {"semantic", "max"} else None

        open_kwargs: dict[str, Any] = {
            "level": tier,
            "max_tier": tier,
            "schema": schema,
            "llm": llm,
            "embedder": embedder,
            "vector_cache": tier in {"semantic", "max"},
        }
        if tier == "balanced":
            open_kwargs["contradiction"] = "supersede"

        with ontolite.open(":memory:", **open_kwargs) as kb:
            _seed_corpus(kb)
            if embedder is not None:
                kb.maintenance.reindex_embeddings()
            passed = 0
            total_escalations = 0
            failed_ids: list[str] = []
            for case in cases:
                ok, esc = _evaluate_case(kb, case)
                total_escalations += esc
                if ok:
                    passed += 1
                else:
                    failed_ids.append(case["id"])
            hit_rate = passed / len(cases) if cases else 0.0
            rows.append(
                {
                    "tier": tier,
                    "passed": passed,
                    "total": len(cases),
                    "hit_rate": hit_rate,
                    "escalations": total_escalations,
                    "llm_calls": getattr(llm, "calls", 0),
                    "embed_calls": getattr(embedder, "calls", 0),
                    "failed": failed_ids,
                }
            )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare OntoLite tiers against golden.jsonl.")
    parser.add_argument("--dataset", type=Path, default=DATASET_PATH)
    parser.add_argument("--base-url", default=None, help="Optional OpenAI-compatible endpoint for live evals.")
    parser.add_argument("--model", default="llama3.2")
    parser.add_argument("--embed-model", default="nomic-embed-text")
    args = parser.parse_args()

    results = run_eval(args.dataset, base_url=args.base_url, model=args.model, embed_model=args.embed_model)
    mode = f"live ({args.base_url})" if args.base_url else "offline deterministic"
    print(f"OntoLite Tier Eval ({mode}) — {args.dataset.name}\n")
    print(f"{'Tier':<10} {'Passed':<9} {'Hit Rate':<10} {'Escalations':<13} {'EmbedCalls':<12} {'LLMCalls':<10} Missed")
    print("-" * 88)
    for r in results:
        missed = ", ".join(r["failed"]) if r["failed"] else "-"
        print(
            f"{r['tier']:<10} {r['passed']}/{r['total']:<7} {r['hit_rate']*100:>6.1f}%   "
            f"{r['escalations']:<13} {r['embed_calls']:<12} {r['llm_calls']:<10} {missed}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
