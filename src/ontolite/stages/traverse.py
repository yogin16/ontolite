"""Graph traversal stages: batched BFS and pure-stdlib Personalized PageRank (PPR)."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from .._primitives import DEFAULT_HUB_DEGREE
from ..models import Entity, Subgraph
from ..protocols import TierLevel, Traverser
from .registry import stages


def _hub_degree(options: dict[str, Any]) -> int:
    raw = options.get("hub_degree")
    return DEFAULT_HUB_DEGREE if raw is None else int(raw)


@stages.register("traversal", "bfs", tier="light")
class BFSTraverser:
    """Batched breadth-first graph traversal with hub dampening."""

    name = "bfs"
    tier: TierLevel = "light"

    def walk(
        self,
        seeds: list[Entity],
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[Subgraph, list[str], set[str], dict[str, Any]]:
        depth = 3 if options.get("depth") is None else int(options["depth"])
        skip_hubs = bool(options.get("skip_hubs"))
        min_conf = float(options.get("min_confidence") or 0.0)
        as_of = options.get("as_of")
        known_at = options.get("known_at")
        hub_degree = _hub_degree(options)

        seen: dict[str, Entity] = {entity.id: entity for entity in seeds}
        frontier: list[Entity] = list(seeds)
        relations = []
        seen_rel: set[tuple[str, int]] = set()
        hubs: list[str] = []
        hub_set: set[str] = set()
        via: set[str] = set()
        max_nodes = 200

        for _ in range(max(depth, 0)):
            if not frontier:
                break
            frontier_ids = [entity.id for entity in frontier]
            degrees = kb._degrees_batch(frontier_ids, as_of, known_at)
            expand_ids: list[str] = []
            for eid in frontier_ids:
                is_hub = degrees.get(eid, 0) >= hub_degree
                if is_hub and eid not in hub_set:
                    hub_set.add(eid)
                    hubs.append(eid)
                if is_hub and skip_hubs:
                    continue
                expand_ids.append(eid)
            if not expand_ids:
                break

            adj_map = kb._adjacent_batch(
                expand_ids,
                relation_types=options.get("relation_types"),
                omit_types=options.get("omit_types"),
                relation_where=options.get("relation_where"),
                as_of=as_of,
                known_at=known_at,
                min_confidence=min_conf,
            )

            next_ids: list[str] = []
            next_seen: set[str] = set()
            for eid in expand_ids:
                is_hub = eid in hub_set
                for relation in adj_map.get(eid, []):
                    key = (relation.id, relation.revision)
                    if key not in seen_rel:
                        seen_rel.add(key)
                        relations.append(relation)
                    if is_hub:
                        via.add(relation.id)
                    other_id = relation.to_entity if relation.from_entity == eid else relation.from_entity
                    if other_id in seen or other_id in next_seen:
                        continue
                    if len(seen) + len(next_ids) >= max_nodes:
                        continue
                    next_seen.add(other_id)
                    next_ids.append(other_id)

            if not next_ids:
                break
            fetched = kb._entities_by_ids(next_ids, as_of=as_of, known_at=known_at)
            nxt: list[Entity] = []
            for other_id in next_ids:
                other = fetched.get(other_id)
                if other is None:
                    continue
                seen[other.id] = other
                nxt.append(other)
            frontier = nxt

        ids = list(seen)
        subgraph = Subgraph(
            entities=list(seen.values()),
            relations=relations,
            preferences=kb._preferences_for(ids),
            decisions=kb._decisions_for(ids),
        )
        return subgraph, hubs, via, {"configured": "bfs", "used": "bfs", "nodes": len(seen), "edges": len(relations)}


@stages.register("traversal", "ppr", tier="balanced")
class PPRTraverser:
    """Pure-stdlib Personalized PageRank over the batched local neighborhood."""

    name = "ppr"
    tier: TierLevel = "balanced"

    def __init__(self, *, alpha: float = 0.15, iterations: int = 20, max_nodes: int = 100):
        self.alpha = alpha
        self.iterations = iterations
        self.max_nodes = max_nodes

    def walk(
        self,
        seeds: list[Entity],
        kb: Any,
        options: dict[str, Any],
    ) -> tuple[Subgraph, list[str], set[str], dict[str, Any]]:
        if not seeds:
            return Subgraph(), [], set(), {"configured": "ppr", "used": "ppr", "nodes": 0, "edges": 0}
        bfs_sub, hubs, via, _ = BFSTraverser().walk(seeds, kb, options)
        if not bfs_sub.relations:
            return bfs_sub, hubs, via, {
                "configured": "ppr",
                "used": "ppr",
                "nodes": len(bfs_sub.entities),
                "edges": 0,
            }

        node_ids = [entity.id for entity in bfs_sub.entities]
        node_set = set(node_ids)
        degrees = kb._degrees_batch(node_ids, options.get("as_of"), options.get("known_at"))
        adj: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for rel in bfs_sub.relations:
            if rel.from_entity not in node_set or rel.to_entity not in node_set:
                continue
            base_w = max(0.05, float(rel.confidence))
            if rel.certified_by:
                base_w *= 1.5
            w_to = base_w / math.sqrt(max(1, degrees.get(rel.to_entity, 1)))
            w_from = base_w / math.sqrt(max(1, degrees.get(rel.from_entity, 1)))
            adj[rel.from_entity].append((rel.to_entity, w_to))
            adj[rel.to_entity].append((rel.from_entity, w_from))

        seed_scores: dict[str, float] = options.get("_seed_scores") or {}
        personal: dict[str, float] = {}
        total_seed = 0.0
        for entity in seeds:
            sc = max(0.01, float(seed_scores.get(entity.id, 1.0)))
            personal[entity.id] = sc
            total_seed += sc
        for eid in list(personal):
            personal[eid] /= total_seed

        ranks: dict[str, float] = {nid: personal.get(nid, 0.0) for nid in node_ids}
        for _ in range(self.iterations):
            nxt: dict[str, float] = {nid: self.alpha * personal.get(nid, 0.0) for nid in node_ids}
            dangling = 0.0
            for nid in node_ids:
                neighbors = adj.get(nid)
                if not neighbors:
                    dangling += ranks[nid]
                    continue
                out_total = sum(w for _, w in neighbors)
                if out_total <= 0.0:
                    dangling += ranks[nid]
                    continue
                share = (1.0 - self.alpha) * ranks[nid]
                for nbr, weight in neighbors:
                    nxt[nbr] += share * (weight / out_total)
            if dangling > 0.0:
                for sid, pval in personal.items():
                    nxt[sid] += (1.0 - self.alpha) * dangling * pval
            ranks = nxt

        seed_id_set = {e.id for e in seeds}
        norm_ranks: dict[str, float] = {}
        for nid in node_ids:
            deg = max(1, degrees.get(nid, 1))
            norm_ranks[nid] = ranks.get(nid, 0.0) if nid in seed_id_set else ranks.get(nid, 0.0) / math.sqrt(deg)

        ordered_entities = sorted(
            bfs_sub.entities,
            key=lambda e: (0 if e.id in seed_id_set else 1, -norm_ranks.get(e.id, 0.0), e.id),
        )
        kept_entities = ordered_entities[: self.max_nodes]
        kept_ids = {e.id for e in kept_entities}
        kept_relations = [
            rel
            for rel in bfs_sub.relations
            if rel.from_entity in kept_ids and rel.to_entity in kept_ids
        ]
        kept_relations.sort(
            key=lambda rel: (
                -(norm_ranks.get(rel.from_entity, 0.0) + norm_ranks.get(rel.to_entity, 0.0)),
                rel.id,
            )
        )
        kept_id_list = list(kept_ids)
        subgraph = Subgraph(
            entities=kept_entities,
            relations=kept_relations,
            preferences=kb._preferences_for(kept_id_list),
            decisions=kb._decisions_for(kept_id_list),
        )
        return subgraph, hubs, via, {
            "configured": "ppr",
            "used": "ppr",
            "nodes": len(kept_entities),
            "edges": len(kept_relations),
            "iterations": self.iterations,
        }


def build_traverser(kb: Any, mode: Any) -> Traverser:
    return stages.build("traversal", mode, llm=kb.llm, embedder=kb.embedder)


__all__ = [
    "BFSTraverser",
    "PPRTraverser",
    "build_traverser",
]
