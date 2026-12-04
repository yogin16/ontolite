"""Zero-dependency local web console for inspecting and curating an OntoLite knowledge base."""

from __future__ import annotations

import json
import re
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from ontolite.models import OntoliteError, ValidationError, plain
from ontolite.viz import extract_graph, render_graph_html

_HTML_PATH = Path(__file__).resolve().with_name("console_ui.html")
_DATE_PROP_KEYS = (
    "event_date",
    "date",
    "occurred_at",
    "sent_at",
    "filed_at",
    "effective_date",
    "issued_at",
    "due_date",
    "timestamp",
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _load_ui_html() -> str:
    return _HTML_PATH.read_text(encoding="utf-8")


def _entity_dict(ent: Any) -> dict[str, Any]:
    data = plain(ent)
    if isinstance(data, dict):
        data["pinned_props"] = plain(getattr(ent, "pinned_props", {}) or {})
    return data


def _extract_date_value(props: dict[str, Any]) -> tuple[str | None, str | None]:
    for key in _DATE_PROP_KEYS:
        val = props.get(key)
        if isinstance(val, str) and _ISO_DATE_RE.match(val.strip()):
            return val.strip(), key
    for key, val in props.items():
        if isinstance(val, str) and _ISO_DATE_RE.match(val.strip()):
            return val.strip(), key
    return None, None


class ConsoleApp:
    """In-process JSON API and HTML controller backing `ontolite console`."""

    def __init__(
        self,
        kb: Any,
        *,
        read_only: bool = False,
        actor: str = "console",
        title: str | None = None,
    ) -> None:
        """Create a console application bound to an open `KB`."""
        self.kb = kb
        self.read_only = bool(read_only)
        self.actor = str(actor or "console").strip() or "console"
        self.title = title or Path(str(getattr(kb, "path", "ontolite"))).name

    def _require_writable(self) -> None:
        if self.read_only:
            raise OntoliteError("console is running in read-only mode", code="read_only")

    def overview(self) -> dict[str, Any]:
        """Return ontology graph metadata, KPI counts, views, and tier configuration."""
        kb = self.kb
        entity_counts_rows = kb.db.fetchall(
            """
            SELECT type, COUNT(*) AS n
            FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
            GROUP BY type
            ORDER BY n DESC, type ASC
            """,
            (kb.namespace,),
        )
        entity_counts = {str(r["type"]): int(r["n"]) for r in entity_counts_rows}

        rel_counts_rows = kb.db.fetchall(
            """
            SELECT type, COUNT(*) AS n
            FROM ol_relation
            WHERE namespace = ? AND is_current = 1
            GROUP BY type
            ORDER BY n DESC, type ASC
            """,
            (kb.namespace,),
        )
        relation_counts = {str(r["type"]): int(r["n"]) for r in rel_counts_rows}

        et_rows = kb.db.fetchall(
            """
            SELECT name, description, props, required, indexed, parent
            FROM ol_entity_type
            WHERE namespace = ?
            ORDER BY name
            """,
            (kb.namespace,),
        )
        entity_types: list[dict[str, Any]] = []
        declared_et_names: set[str] = set()
        for row in et_rows:
            name = str(row["name"])
            declared_et_names.add(name)
            entity_types.append(
                {
                    "name": name,
                    "description": row["description"],
                    "props": json.loads(row["props"] or "{}"),
                    "required": json.loads(row["required"] or "[]"),
                    "indexed": json.loads(row["indexed"] or "[]"),
                    "parent": row["parent"],
                    "count": entity_counts.get(name, 0),
                }
            )
        for name, count in entity_counts.items():
            if name not in declared_et_names:
                entity_types.append(
                    {
                        "name": name,
                        "description": None,
                        "props": {},
                        "required": [],
                        "indexed": [],
                        "parent": None,
                        "count": count,
                    }
                )

        rt_rows = kb.db.fetchall(
            """
            SELECT type, description, from_types, to_types, from_max, to_max
            FROM ol_relation_type
            WHERE namespace = ?
            ORDER BY type
            """,
            (kb.namespace,),
        )
        relation_types: list[dict[str, Any]] = []
        declared_rt_names: set[str] = set()
        for row in rt_rows:
            rtype = str(row["type"])
            declared_rt_names.add(rtype)
            relation_types.append(
                {
                    "type": rtype,
                    "description": row["description"],
                    "from_types": json.loads(row["from_types"] or "[]"),
                    "to_types": json.loads(row["to_types"] or "[]"),
                    "from_max": row["from_max"],
                    "to_max": row["to_max"],
                    "count": relation_counts.get(rtype, 0),
                }
            )

        observed_edges_rows = kb.db.fetchall(
            """
            SELECT r.type AS rtype, e1.type AS from_type, e2.type AS to_type, COUNT(*) AS n
            FROM ol_relation r
            JOIN ol_entity e1 ON e1.id = r.from_id AND e1.namespace = r.namespace
            JOIN ol_entity e2 ON e2.id = r.to_id AND e2.namespace = r.namespace
            WHERE r.namespace = ? AND r.is_current = 1
            GROUP BY r.type, e1.type, e2.type
            ORDER BY n DESC
            """,
            (kb.namespace,),
        )
        observed_edges = [
            {
                "type": str(r["rtype"]),
                "from_type": str(r["from_type"]),
                "to_type": str(r["to_type"]),
                "count": int(r["n"]),
            }
            for r in observed_edges_rows
        ]
        for rtype, count in relation_counts.items():
            if rtype not in declared_rt_names:
                from_t = sorted({e["from_type"] for e in observed_edges if e["type"] == rtype})
                to_t = sorted({e["to_type"] for e in observed_edges if e["type"] == rtype})
                relation_types.append(
                    {
                        "type": rtype,
                        "description": None,
                        "from_types": from_t,
                        "to_types": to_t,
                        "from_max": None,
                        "to_max": None,
                        "count": count,
                    }
                )

        pinned_entities = int(
            kb.db.fetchone(
                """
                SELECT COUNT(*) AS n
                FROM ol_entity
                WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
                  AND prop_meta LIKE '%"pinned_by"%'
                """,
                (kb.namespace,),
            )["n"]
        )
        certified_relations = int(
            kb.db.fetchone(
                """
                SELECT COUNT(*) AS n
                FROM ol_relation
                WHERE namespace = ? AND is_current = 1
                  AND certified_by IS NOT NULL
                """,
                (kb.namespace,),
            )["n"]
        )
        revision_count = int(
            kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_entity_revision WHERE namespace = ?",
                (kb.namespace,),
            )["n"]
        )
        pref_count = int(
            kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_preference WHERE namespace = ? AND is_current = 1",
                (kb.namespace,),
            )["n"]
        )
        dec_count = int(
            kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_decision WHERE namespace = ?",
                (kb.namespace,),
            )["n"]
        )
        non_dup_count = int(
            kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_non_duplicate WHERE namespace = ?",
                (kb.namespace,),
            )["n"]
        )
        contradictions = kb.contradictions.list()
        inconsistency_count = entity_counts.get("Inconsistency", 0)
        views = sorted(kb.db.allowed_views()) if hasattr(kb.db, "allowed_views") else []
        open_proposals = len(kb.proposals.list(status="open")) if hasattr(kb, "proposals") else 0
        total_proposals = len(kb.proposals.list()) if hasattr(kb, "proposals") else 0
        branches_count = len(kb.branches.list()) if hasattr(kb, "branches") else 0
        wiki_pages = len(kb.wiki.ls(recursive=True)) if hasattr(kb, "wiki") else 0
        media_items = len(kb.media.list(limit=500)) if hasattr(kb, "media") else 0
        pending_actions = len(kb.actions.pending(status="pending")) if hasattr(kb, "actions") else 0

        return {
            "title": self.title,
            "namespace": kb.namespace,
            "preset": kb.meta.get("preset"),
            "read_only": self.read_only,
            "actor": self.actor,
            "tiers": plain(kb.tiers),
            "counts": {
                "entities": sum(entity_counts.values()),
                "relations": sum(relation_counts.values()),
                "pinned_entities": pinned_entities,
                "certified_relations": certified_relations,
                "revisions": revision_count,
                "contradictions": len(contradictions),
                "inconsistencies": inconsistency_count,
                "preferences": pref_count,
                "decisions": dec_count,
                "non_duplicates": non_dup_count,
                "views": len(views),
                "branches": branches_count,
                "open_proposals": open_proposals,
                "total_proposals": total_proposals,
                "wiki_pages": wiki_pages,
                "media_items": media_items,
                "pending_actions": pending_actions,
            },
            "entity_types": entity_types,
            "relation_types": relation_types,
            "observed_edges": observed_edges,
            "views": views,
        }

    def list_entities(
        self,
        *,
        type_name: str | None = None,
        q: str | None = None,
        as_of: str | None = None,
        known_at: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """List entities with optional type, substring, and bi-temporal `(as_of, known_at)` filters."""
        lim = max(1, min(int(limit or 200), 500))
        page = self.kb.entities.list(type=type_name or None, limit=500)
        raw_items = list(page.items)
        if as_of or known_at:
            resolved = []
            for ent in raw_items:
                snap = self.kb.entities.get(ent.id, as_of=as_of or None, known_at=known_at or None)
                if snap is not None:
                    resolved.append(snap)
            raw_items = resolved

        needle = (q or "").strip().lower()
        items: list[dict[str, Any]] = []
        for ent in raw_items:
            if needle:
                hay = " ".join(
                    [
                        ent.name,
                        ent.type,
                        ent.id,
                        json.dumps(ent.props, ensure_ascii=False),
                        json.dumps(ent.external_ids, ensure_ascii=False),
                    ]
                ).lower()
                if needle not in hay:
                    continue
            d_val, d_field = _extract_date_value(ent.props)
            data = _entity_dict(ent)
            data["detected_date"] = d_val
            data["detected_date_field"] = d_field
            items.append(data)
            if len(items) >= lim:
                break

        return {
            "count": len(items),
            "as_of": as_of or None,
            "known_at": known_at or None,
            "items": items,
        }

    def entity_detail(
        self,
        entity_id: str,
        *,
        as_of: str | None = None,
        known_at: str | None = None,
    ) -> dict[str, Any]:
        """Return full entity state, 1-hop neighborhood, revisions, and comments."""
        nb = self.kb.neighborhood(entity_id, as_of=as_of or None, known_at=known_at or None)
        if nb.entity is None:
            raise OntoliteError(f"entity {entity_id} not found", code="not_found")
        versions = self.kb.entities.versions(nb.entity.id)
        comments = self.kb.comments.list(entity_id_=nb.entity.id, limit=100).items
        return {
            "entity": _entity_dict(nb.entity),
            "outgoing": plain(nb.outgoing),
            "incoming": plain(nb.incoming),
            "neighbors": {k: _entity_dict(v) for k, v in nb.neighbors.items()},
            "versions": [_entity_dict(v) for v in versions],
            "comments": plain(comments),
            "as_of": nb.as_of,
            "known_at": nb.known_at,
        }

    def chronology(
        self,
        *,
        type_name: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        q: str | None = None,
        only_verified: bool = False,
    ) -> dict[str, Any]:
        """Build a unified chronological timeline from dated entities and active relations."""
        page = self.kb.entities.list(type=type_name or None, limit=500)
        all_entities = {e.id: e for e in page.items}
        if type_name:
            # Fetch neighbor names even when filtering by a single type.
            full_page = self.kb.entities.list(limit=500)
            neighbor_lookup = {e.id: e for e in full_page.items}
        else:
            neighbor_lookup = all_entities

        adj = self.kb._adjacent_batch(list(all_entities.keys())) if all_entities else {}
        needle = (q or "").strip().lower()
        entries: list[dict[str, Any]] = []
        bucket_counts: dict[str, int] = {}

        for ent in page.items:
            date_val, date_field = _extract_date_value(ent.props)
            if not date_val:
                continue
            rels = adj.get(ent.id, [])
            citations: list[dict[str, Any]] = []
            linked: list[dict[str, Any]] = []
            certified_edges = 0
            for r in rels:
                other_id = r.to_entity if r.from_entity == ent.id else r.from_entity
                other = neighbor_lookup.get(other_id)
                other_name = other.name if other else other_id
                other_type = other.type if other else "Entity"
                other_ext = other.external_ids if other else {}
                if r.certified_by:
                    certified_edges += 1
                item_ref = {
                    "relation_id": r.id,
                    "relation_type": r.type,
                    "direction": "out" if r.from_entity == ent.id else "in",
                    "entity_id": other_id,
                    "entity_name": other_name,
                    "entity_type": other_type,
                    "certified_by": r.certified_by,
                    "props": r.props,
                    "bates_number": (other.props.get("bates_number") if other else None)
                    or other_ext.get("bates"),
                }
                if r.type in {"CITED_IN", "EVIDENCED_BY", "SOURCED_FROM"} or item_ref["bates_number"]:
                    citations.append(item_ref)
                else:
                    linked.append(item_ref)

            verified = bool(ent.pinned_props) or certified_edges > 0
            if only_verified and not verified:
                continue
            date_day = date_val[:10]
            if date_from and date_day < date_from[:10]:
                continue
            if date_to and date_day > date_to[:10]:
                continue
            if needle:
                hay = " ".join(
                    [
                        ent.name,
                        ent.type,
                        date_val,
                        json.dumps(ent.props, ensure_ascii=False),
                        " ".join(c["entity_name"] + " " + str(c.get("bates_number") or "") for c in citations),
                    ]
                ).lower()
                if needle not in hay:
                    continue

            month_key = date_day[:7]
            bucket_counts[month_key] = bucket_counts.get(month_key, 0) + 1
            entries.append(
                {
                    "entity_id": ent.id,
                    "type": ent.type,
                    "key": ent.props.get("key") or ent.id[:8],
                    "name": ent.name,
                    "date": date_val,
                    "date_field": date_field,
                    "status": ent.props.get("status"),
                    "posture": ent.props.get("posture"),
                    "key_event": bool(ent.props.get("key_event")),
                    "verified": verified,
                    "pinned_props": ent.pinned_props,
                    "certified_edges": certified_edges,
                    "citations": citations,
                    "linked": linked[:8],
                    "props": ent.props,
                }
            )

        entries.sort(key=lambda r: (r["date"], str(r["key"])))
        buckets = [{"period": k, "count": bucket_counts[k]} for k in sorted(bucket_counts)]
        return {
            "count": len(entries),
            "date_min": entries[0]["date"][:10] if entries else None,
            "date_max": entries[-1]["date"][:10] if entries else None,
            "buckets": buckets,
            "entries": entries,
        }

    def conflicts(self) -> dict[str, Any]:
        """Return open relation contradictions, domain Inconsistency nodes, rejected duplicates, and audit trail."""
        kb = self.kb
        contradictions = plain(kb.contradictions.list())
        conflict_audit = plain(kb.maintenance.conflict_digest(limit=50))
        audit = plain(kb.audit.list(limit=60).items)
        rejected = plain(kb.entities.rejected_duplicates(limit=50).items)

        # Enrich domain Inconsistency nodes if the schema defines them (e.g. Legal Fact Intelligence).
        inconsistencies: list[dict[str, Any]] = []
        inc_page = kb.entities.list(type="Inconsistency", limit=100)
        if inc_page.items:
            all_ents = {e.id: e for e in kb.entities.list(limit=500).items}
            adj = kb._adjacent_batch([e.id for e in inc_page.items])
            for inc in inc_page.items:
                linked_items = []
                for rel in adj.get(inc.id, []):
                    other_id = rel.to_entity if rel.from_entity == inc.id else rel.from_entity
                    other = all_ents.get(other_id)
                    linked_items.append(
                        {
                            "relation_id": rel.id,
                            "relation_type": rel.type,
                            "entity_id": other_id,
                            "entity_type": other.type if other else "Entity",
                            "entity_name": other.name if other else other_id,
                            "entity_key": other.props.get("key") if other else None,
                            "props": other.props if other else {},
                        }
                    )
                inconsistencies.append(
                    {
                        "id": inc.id,
                        "name": inc.name,
                        "props": inc.props,
                        "linked": linked_items,
                    }
                )

        return {
            "contradictions": contradictions,
            "inconsistencies": inconsistencies,
            "conflict_digest": conflict_audit,
            "rejected_duplicates": rejected,
            "audit": audit,
        }

    def memory_records(self) -> dict[str, Any]:
        """Return active preferences, decisions, and recent comments."""
        return {
            "preferences": plain(self.kb.preferences.list(limit=100).items),
            "decisions": plain(self.kb.decisions.list(limit=100).items),
            "comments": plain(self.kb.comments.list(limit=100).items),
        }

    def recall(self, q: str, *, k: int = 8, as_of: str | None = None, known_at: str | None = None) -> dict[str, Any]:
        """Run OntoLite's tiered hybrid recall (`kb.recall`) and return structured matches."""
        query_text = (q or "").strip()
        if not query_text:
            raise ValidationError("query text is required", code="invalid_query", field="q")
        res = self.kb.recall(query_text, k=max(1, min(int(k or 8), 30)), as_of=as_of or None, known_at=known_at or None)
        return plain(res)

    def graph(
        self,
        *,
        center_id: str | None = None,
        depth: int = 1,
        type_name: str | None = None,
        limit: int = 60,
    ) -> dict[str, Any]:
        """Return an instance-level subgraph (nodes, edges, type colors) for interactive SVG visualization."""
        return extract_graph(
            self.kb,
            center_id=center_id or None,
            depth=max(1, min(int(depth or 1), 3)),
            type_name=type_name or None,
            limit=max(1, min(int(limit or 60), 200)),
        )

    def run_sql(self, statement: str) -> dict[str, Any]:
        """Execute a sandboxed read-only SQL query via `kb.sql()`."""
        stmt = (statement or "").strip()
        if not stmt:
            raise ValidationError("SQL statement is required", code="invalid_sql", field="query")
        rows = self.kb.sql(stmt)
        columns = list(rows[0].keys()) if rows else []
        return {"columns": columns, "count": len(rows), "rows": rows}

    def pin_entity(self, entity_id: str, fields: list[str], *, by: str | None = None) -> dict[str, Any]:
        """Pin one or more entity properties against automated overwrites."""
        self._require_writable()
        actor = (by or self.actor).strip() or self.actor
        ent = self.kb.entities.pin(entity_id, fields, by=actor)
        return _entity_dict(ent)

    def unpin_entity(self, entity_id: str, fields: list[str]) -> dict[str, Any]:
        """Remove field-level pin locks from an entity."""
        self._require_writable()
        ent = self.kb.entities.unpin(entity_id, fields)
        return _entity_dict(ent)

    def certify_relation(self, relation_id: str, *, by: str | None = None) -> dict[str, Any]:
        """Certify an active relation with a human lock (`certified_by`)."""
        self._require_writable()
        actor = (by or self.actor).strip() or self.actor
        rel = self.kb.relations.certify(relation_id, by=actor)
        return plain(rel)

    def uncertify_relation(self, relation_id: str) -> dict[str, Any]:
        """Remove a human certification lock from an active relation."""
        self._require_writable()
        rel = self.kb.relations.uncertify(relation_id)
        return plain(rel)

    def add_comment(self, entity_id: str, body: str, *, by: str | None = None) -> dict[str, Any]:
        """Attach an audit/review comment to an entity."""
        self._require_writable()
        actor = (by or self.actor).strip() or self.actor
        comment = self.kb.comments.add(entity_id, body, by=actor)
        return plain(comment)

    def branches(self) -> dict[str, Any]:
        """Return registered staging branches on this KB."""
        return {"branches": [plain(b) for b in self.kb.branches.list(include_missing=True)]}

    def proposals(self, *, status: str | None = None) -> dict[str, Any]:
        """Return change proposals (PRs) and status counts."""
        all_prs = self.kb.proposals.list(limit=200)
        counts = {
            "open": sum(1 for p in all_prs if p.status == "open"),
            "merged": sum(1 for p in all_prs if p.status == "merged"),
            "closed": sum(1 for p in all_prs if p.status == "closed"),
        }
        filtered = [p for p in all_prs if status is None or p.status == status]
        items: list[dict[str, Any]] = []
        for pr in filtered:
            d = plain(pr)
            d["approvals"] = pr.approvals
            d["changes_requested_by"] = pr.changes_requested_by
            items.append(d)
        return {"counts": counts, "proposals": items}

    def proposal_detail(self, proposal_id: str) -> dict[str, Any]:
        """Return full proposal metadata, reviews, checks, and rich structured diff."""
        pr = self.kb.proposals.get(proposal_id)
        if pr is None:
            raise OntoliteError(f"proposal not found: {proposal_id}", code="not_found")
        data = plain(pr)
        data["approvals"] = pr.approvals
        data["changes_requested_by"] = pr.changes_requested_by
        return {
            "proposal": data,
            "diff": self.kb.proposals.detailed_diff(pr.id),
        }

    def check_proposal(self, proposal_id: str, *, fail_on_locks: bool = False) -> dict[str, Any]:
        """Run passive checks on a proposal branch."""
        report = self.kb.proposals.check(proposal_id, fail_on_locks=fail_on_locks)
        return plain(report)

    def review_proposal(
        self,
        proposal_id: str,
        *,
        verdict: str = "comment",
        body: str = "",
        by: str | None = None,
        target_id: str | None = None,
        field: str | None = None,
    ) -> dict[str, Any]:
        """Submit a review verdict or inline comment on an open proposal."""
        self._require_writable()
        actor = (by or self.actor).strip() or self.actor
        rev = self.kb.proposals.review(
            proposal_id,
            verdict=verdict,
            body=body,
            by=actor,
            target_id=target_id,
            field=field,
        )
        return plain(rev)

    def merge_proposal(
        self,
        proposal_id: str,
        *,
        on_conflict: str = "respect_locks",
        by: str | None = None,
        actor: str | None = None,
        require_approvals: int = 0,
        discard_branch: bool = False,
    ) -> dict[str, Any]:
        """Atomically merge an open proposal into `main`."""
        self._require_writable()
        who = (by or actor or self.actor).strip() or self.actor
        res = self.kb.proposals.merge(
            proposal_id,
            on_conflict=on_conflict,
            by=who,
            require_approvals=require_approvals,
            discard_branch=discard_branch,
        )
        return plain(res)

    def close_proposal(
        self,
        proposal_id: str,
        *,
        by: str | None = None,
        reason: str = "",
        discard_branch: bool = False,
    ) -> dict[str, Any]:
        """Close an open proposal without merging."""
        self._require_writable()
        who = (by or self.actor).strip() or self.actor
        pr = self.kb.proposals.close(proposal_id, by=who, reason=reason, discard_branch=discard_branch)
        return plain(pr)

    def wiki_list(self) -> dict[str, Any]:
        """List virtual wiki pages in `kb.wiki`."""
        entries = self.kb.wiki.ls(recursive=True)
        return {"pages": [plain(e) for e in entries]}

    def wiki_read(self, page_path: str) -> dict[str, Any]:
        """Read a single `kb.wiki` page with backlinks and history count."""
        page = self.kb.wiki.read(page_path)
        if page is None:
            raise OntoliteError(f"wiki page not found: {page_path}", code="not_found")
        return {
            "page": plain(page),
            "backlinks": [plain(b) for b in self.kb.wiki.backlinks(page.path)],
            "history_count": len(self.kb.wiki.history(page.path)),
        }

    def media_list(self, *, q: str | None = None) -> dict[str, Any]:
        """List or search `kb.media` items."""
        if q and q.strip():
            hits = self.kb.media.search(q.strip(), limit=40)
            return {"query": q.strip(), "hits": [plain(h) for h in hits], "items": [plain(i) for i in self.kb.media.list(limit=100)]}
        return {"items": [plain(i) for i in self.kb.media.list(limit=100)], "stats": plain(self.kb.media.stats())}

    def media_detail(self, source_id: str) -> dict[str, Any]:
        """Fetch a `kb.media` item, its chunks, and its citations."""
        item = self.kb.media.get(source_id)
        if item is None:
            raise OntoliteError(f"media item not found: {source_id}", code="not_found")
        return {
            "item": plain(item),
            "chunks": [plain(c) for c in self.kb.media.chunks(source_id)],
            "citations": plain(self.kb.media.citations(source_id)),
        }

    def actions_summary(self) -> dict[str, Any]:
        """Return registered action specs, triggers, and passive outbox jobs."""
        specs = [plain(s) for s in self.kb.actions.list()]
        triggers = [plain(t) for t in self.kb.actions.triggers()]
        pending = [plain(j) for j in self.kb.actions.pending(status="pending")]
        dead = [plain(j) for j in self.kb.actions.pending(status="dead_letter")]
        return {
            "specs": specs,
            "triggers": triggers,
            "pending": pending,
            "dead_letter": dead,
        }

    def drain_actions(self, *, limit: int = 50, dry_run: bool = False) -> dict[str, Any]:
        """Run one passive outbox drain pass via `kb.actions.drain()`."""
        if not dry_run:
            self._require_writable()
        return plain(self.kb.actions.drain(limit=limit, dry_run=dry_run, actor=self.actor))

    def dispatch(
        self,
        method: str,
        raw_path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, str, bytes]:
        """Route an HTTP method + path to either HTML UI or a JSON API response."""
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
        payload = body or {}

        try:
            if method == "GET" and path == "/":
                return int(HTTPStatus.OK), "text/html; charset=utf-8", _load_ui_html().encode("utf-8")

            if method == "GET" and path == "/api/overview":
                return self._json(HTTPStatus.OK, self.overview())

            if method == "GET" and path == "/api/entities":
                return self._json(
                    HTTPStatus.OK,
                    self.list_entities(
                        type_name=qs.get("type"),
                        q=qs.get("q"),
                        as_of=qs.get("as_of"),
                        known_at=qs.get("known_at"),
                        limit=int(qs.get("limit", "200")),
                    ),
                )

            if method == "GET" and path.startswith("/api/entities/"):
                eid = unquote(path[len("/api/entities/") :])
                if "/" not in eid and eid:
                    return self._json(
                        HTTPStatus.OK,
                        self.entity_detail(eid, as_of=qs.get("as_of"), known_at=qs.get("known_at")),
                    )

            if method == "GET" and path == "/api/chronology":
                return self._json(
                    HTTPStatus.OK,
                    self.chronology(
                        type_name=qs.get("type"),
                        date_from=qs.get("date_from"),
                        date_to=qs.get("date_to"),
                        q=qs.get("q"),
                        only_verified=qs.get("verified") in {"1", "true", "yes"},
                    ),
                )

            if method == "GET" and path == "/api/conflicts":
                return self._json(HTTPStatus.OK, self.conflicts())

            if method == "GET" and path == "/api/memory":
                return self._json(HTTPStatus.OK, self.memory_records())

            if method == "GET" and path == "/api/recall":
                return self._json(
                    HTTPStatus.OK,
                    self.recall(
                        qs.get("q", ""),
                        k=int(qs.get("k", "8")),
                        as_of=qs.get("as_of"),
                        known_at=qs.get("known_at"),
                    ),
                )

            if method == "GET" and path == "/api/graph":
                return self._json(
                    HTTPStatus.OK,
                    self.graph(
                        center_id=qs.get("center"),
                        depth=int(qs.get("depth", "1")),
                        type_name=qs.get("type"),
                        limit=int(qs.get("limit", "60")),
                    ),
                )

            if method == "GET" and path == "/api/graph.html":
                html_doc = render_graph_html(
                    self.kb,
                    title=qs.get("title") or f"OntoLite · {self.title}",
                    center_id=qs.get("center"),
                    depth=int(qs.get("depth", "1")),
                    type_name=qs.get("type"),
                    limit=int(qs.get("limit", "80")),
                    height=640,
                    embedded=False,
                )
                return int(HTTPStatus.OK), "text/html; charset=utf-8", html_doc.encode("utf-8")

            if method == "POST" and path == "/api/sql":
                return self._json(HTTPStatus.OK, self.run_sql(str(payload.get("query", ""))))

            if method == "POST" and path.startswith("/api/entities/"):
                rest = path[len("/api/entities/") :]
                parts = rest.split("/")
                if len(parts) == 2:
                    eid = unquote(parts[0])
                    action = parts[1]
                    if action == "pin":
                        fields = payload.get("fields") or []
                        return self._json(HTTPStatus.OK, self.pin_entity(eid, list(fields), by=payload.get("by")))
                    if action == "unpin":
                        fields = payload.get("fields") or []
                        return self._json(HTTPStatus.OK, self.unpin_entity(eid, list(fields)))
                    if action == "comments":
                        return self._json(
                            HTTPStatus.OK,
                            self.add_comment(eid, str(payload.get("body", "")), by=payload.get("by")),
                        )

            if method == "POST" and path.startswith("/api/relations/"):
                rest = path[len("/api/relations/") :]
                parts = rest.split("/")
                if len(parts) == 2:
                    rid = unquote(parts[0])
                    action = parts[1]
                    if action == "certify":
                        return self._json(HTTPStatus.OK, self.certify_relation(rid, by=payload.get("by")))
                    if action == "uncertify":
                        return self._json(HTTPStatus.OK, self.uncertify_relation(rid))

            if method == "GET" and path == "/api/branches":
                return self._json(HTTPStatus.OK, self.branches())

            if method == "GET" and path == "/api/proposals":
                return self._json(HTTPStatus.OK, self.proposals(status=qs.get("status")))

            if method == "GET" and path.startswith("/api/proposals/"):
                pid = unquote(path[len("/api/proposals/") :])
                if "/" not in pid and pid:
                    return self._json(HTTPStatus.OK, self.proposal_detail(pid))

            if method == "POST" and path.startswith("/api/proposals/"):
                rest = path[len("/api/proposals/") :]
                parts = rest.split("/")
                if len(parts) == 2:
                    pid = unquote(parts[0])
                    action = parts[1]
                    if action == "check":
                        return self._json(
                            HTTPStatus.OK,
                            self.check_proposal(pid, fail_on_locks=bool(payload.get("fail_on_locks"))),
                        )
                    if action == "review":
                        return self._json(
                            HTTPStatus.OK,
                            self.review_proposal(
                                pid,
                                verdict=str(payload.get("verdict") or "comment"),
                                body=str(payload.get("body") or ""),
                                by=payload.get("by") or payload.get("actor"),
                                target_id=payload.get("target_id"),
                                field=payload.get("field"),
                            ),
                        )
                    if action == "merge":
                        return self._json(
                            HTTPStatus.OK,
                            self.merge_proposal(
                                pid,
                                on_conflict=str(payload.get("on_conflict") or "respect_locks"),
                                by=payload.get("by") or payload.get("actor"),
                                require_approvals=int(payload.get("require_approvals") or 0),
                                discard_branch=bool(payload.get("discard_branch")),
                            ),
                        )
                    if action == "close":
                        return self._json(
                            HTTPStatus.OK,
                            self.close_proposal(
                                pid,
                                by=payload.get("by") or payload.get("actor"),
                                reason=str(payload.get("reason") or ""),
                                discard_branch=bool(payload.get("discard_branch")),
                            ),
                        )

            if method == "GET" and path == "/api/wiki":
                return self._json(HTTPStatus.OK, self.wiki_list())

            if method == "GET" and path.startswith("/api/wiki/"):
                wpath = unquote(path[len("/api/wiki/") :])
                if wpath:
                    return self._json(HTTPStatus.OK, self.wiki_read(wpath))

            if method == "GET" and path == "/api/media":
                return self._json(HTTPStatus.OK, self.media_list(q=qs.get("q")))

            if method == "GET" and path.startswith("/api/media/"):
                sid = unquote(path[len("/api/media/") :])
                if sid:
                    return self._json(HTTPStatus.OK, self.media_detail(sid))

            if method == "GET" and path == "/api/actions":
                return self._json(HTTPStatus.OK, self.actions_summary())

            if method == "POST" and path == "/api/actions/drain":
                return self._json(
                    HTTPStatus.OK,
                    self.drain_actions(
                        limit=int(payload.get("limit") or 50),
                        dry_run=bool(payload.get("dry_run")),
                    ),
                )

            return self._json(HTTPStatus.NOT_FOUND, {"code": "not_found", "message": f"unknown route: {method} {path}"})
        except OntoliteError as exc:
            status = HTTPStatus.BAD_REQUEST
            if exc.code in {"not_found", "proposal_not_found", "branch_not_found"}:
                status = HTTPStatus.NOT_FOUND
            elif exc.code in {"read_only", "sql_forbidden"}:
                status = HTTPStatus.FORBIDDEN
            elif exc.code in {"branch_conflict", "proposal_exists", "proposal_not_open", "changes_requested", "approvals_required", "checks_failed"}:
                status = HTTPStatus.CONFLICT
            return self._json(status, {"code": exc.code, "message": str(exc)})
        except ValueError as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"code": "invalid_request", "message": str(exc)})

    @staticmethod
    def _json(status: HTTPStatus, data: Any) -> tuple[int, str, bytes]:
        encoded = json.dumps(plain(data), ensure_ascii=False).encode("utf-8")
        return int(status), "application/json; charset=utf-8", encoded


def create_server(
    kb: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    read_only: bool = False,
    actor: str = "console",
    title: str | None = None,
) -> HTTPServer:
    """Create a local stdlib `HTTPServer` serving the OntoLite web console for `kb`."""
    app = ConsoleApp(kb, read_only=read_only, actor=actor, title=title)

    class _Handler(BaseHTTPRequestHandler):
        def _send(self, method: str) -> None:
            body_obj: dict[str, Any] | None = None
            if method == "POST":
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    parsed = json.loads(raw.decode("utf-8") or "{}")
                    body_obj = parsed if isinstance(parsed, dict) else {}
                except json.JSONDecodeError:
                    status, ctype, out = ConsoleApp._json(
                        HTTPStatus.BAD_REQUEST, {"code": "invalid_json", "message": "request body must be valid JSON"}
                    )
                    self._write_response(status, ctype, out)
                    return
            status, ctype, out = app.dispatch(method, self.path, body_obj)
            self._write_response(status, ctype, out)

        def _write_response(self, status: int, ctype: str, out: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(out)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self) -> None:  # noqa: N802
            self._send("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._send("POST")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    server = HTTPServer((host, int(port)), _Handler)
    server.console_app = app  # type: ignore[attr-defined]
    return server


def serve(
    kb: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    read_only: bool = False,
    actor: str = "console",
    title: str | None = None,
    open_browser: bool = False,
    quiet: bool = False,
) -> None:
    """Run the local OntoLite web console until interrupted (`Ctrl+C`)."""
    server = create_server(kb, host=host, port=port, read_only=read_only, actor=actor, title=title)
    actual_host, actual_port = server.server_address[:2]
    url = f"http://{actual_host}:{actual_port}"
    if not quiet:
        mode = "read-only" if read_only else f"writable (actor={actor})"
        print(f"OntoLite Console running at {url}  [{mode}]  (Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


__all__ = ["ConsoleApp", "create_server", "serve"]
