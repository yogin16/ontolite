"""Strictly one-way Markdown / Obsidian dossier and 3-layer wiki exporter for an OntoLite knowledge base."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_GENERATED_MARKER = "<!-- generated-by: ontolite -->"
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_DEFAULT_BODY_PROPS = ("body", "description", "notes", "content", "summary", "explanation")
_DATE_PROP_KEYS = ("event_date", "date", "occurred_at", "sent_at", "filed_at", "effective_date", "created_at")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_WIKI_PAGE_TYPE = "WikiPage"
_VALID_LAYOUTS = frozenset({"flat", "brain"})


def _safe_slug(text: str, fallback: str) -> str:
    clean = _SLUG_RE.sub("-", str(text or "").strip()).strip("-._").lower()
    if not clean:
        clean = _SLUG_RE.sub("-", fallback).strip("-._").lower() or "item"
    return clean[:80]


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    s = str(value)
    if not s or any(ch in s for ch in (":", "#", "\n", "[", "]", "{", "}", '"', "'", ",")) or s[0] in "-?&*!|>%@`":
        return json.dumps(s, ensure_ascii=False)
    return s


def _pick_body_prop(props: dict[str, Any], preferred: str | None) -> tuple[str | None, str | None]:
    if preferred:
        val = props.get(preferred)
        if isinstance(val, str) and val.strip():
            return preferred, val.strip()
        return None, None
    for key in _DEFAULT_BODY_PROPS:
        val = props.get(key)
        if isinstance(val, str) and val.strip():
            return key, val.strip()
    return None, None


def _extract_date(props: dict[str, Any]) -> str | None:
    for key in _DATE_PROP_KEYS:
        val = props.get(key)
        if isinstance(val, str) and _ISO_DATE_RE.match(val.strip()):
            return val.strip()
    return None


def _prune_generated(root: Path) -> int:
    removed = 0
    if not root.exists():
        return 0
    for md in root.rglob("*.md"):
        try:
            head = md.read_text(encoding="utf-8")[:2048]
        except Exception:
            continue
        if _GENERATED_MARKER in head:
            md.unlink()
            removed += 1
    return removed


def _load_evidence_map(kb: Any, target_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    if not target_ids or not hasattr(kb, "db"):
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for idx in range(0, len(target_ids), 400):
        chunk = target_ids[idx : idx + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = kb.db.fetchall(
            f"""
            SELECT target_kind, target_id, source_id, version_id, chunk_id, quote, confidence, created_at
            FROM ol_evidence
            WHERE namespace = ? AND target_id IN ({placeholders})
            ORDER BY created_at ASC, id ASC
            """,
            (kb.namespace, *chunk),
        )
        for r in rows:
            tid = str(r["target_id"])
            out.setdefault(tid, []).append(
                {
                    "target_kind": str(r["target_kind"]),
                    "source_id": str(r["source_id"]),
                    "version_id": str(r["version_id"]),
                    "chunk_id": r["chunk_id"],
                    "quote": r["quote"],
                    "confidence": float(r["confidence"]) if r["confidence"] is not None else 1.0,
                    "created_at": r["created_at"],
                }
            )
    return out


def _load_active_sources(kb: Any, limit: int = 500) -> list[dict[str, Any]]:
    if not hasattr(kb, "db"):
        return []
    rows = kb.db.fetchall(
        """
        SELECT v.id, v.source_id, v.text, v.event_time, v.metadata, v.created_at
        FROM ol_source_version v
        WHERE v.namespace = ? AND v.replaced_at IS NULL
        ORDER BY v.created_at DESC, v.source_id ASC
        LIMIT ?
        """,
        (kb.namespace, int(limit)),
    )
    seen: set[str] = set()
    sources: list[dict[str, Any]] = []
    for r in rows:
        sid = str(r["source_id"])
        if sid in seen:
            continue
        seen.add(sid)
        meta: dict[str, Any] = {}
        try:
            raw_meta = r["metadata"]
            if raw_meta:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    meta = parsed
        except Exception:
            meta = {}
        sources.append(
            {
                "version_id": str(r["id"]),
                "source_id": sid,
                "text": str(r["text"] or ""),
                "event_time": r["event_time"],
                "metadata": meta,
                "created_at": r["created_at"],
            }
        )
    return sources


def _format_evidence_section(
    ev_rows: list[dict[str, Any]],
    session_links: dict[str, str],
) -> list[str]:
    if not ev_rows:
        return []
    dedup: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for row in ev_rows:
        key = (row["source_id"], str(row.get("quote") or ""))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        dedup.append(row)

    lines = ["## Evidence & Citations", ""]
    for idx, row in enumerate(dedup, start=1):
        sid = row["source_id"]
        target = session_links.get(sid)
        src_md = f"[[{target}|{sid}]]" if target else f"`{sid}`"
        quote = (row.get("quote") or "").strip()
        q_part = f' — "{quote[:200]}"' if quote else ""
        lines.append(f"- `[cite:{idx}]` {src_md}{q_part}")
    lines.append("")
    return lines


def export_markdown(
    kb: Any,
    dest_dir: str | os.PathLike[str],
    *,
    body_prop: str | None = None,
    types: list[str] | None = None,
    clean: bool = True,
    layout: str = "flat",
) -> dict[str, Any]:
    """Export an OntoLite `KB` one-way into an Obsidian-compatible Markdown folder or 3-layer Brain workspace.

    SQLite remains the sole source of truth. Generated files carry a hidden
    `<!-- generated-by: ontolite -->` marker so `clean=True` only prunes
    previously exported files and never touches human-authored notes.

    - `layout="flat"` (default): exports `<Type>/<slug>.md`, `wiki/<path>.md` (for authored `WikiPage`s),
      `chronology.md`, `log.md`, and `index.md`.
    - `layout="brain"`: exports the 3-layer workspace (`knowledge/`, `notes/`, `sessions/`,
      `chronology.md`, `log.md`, and compact L0 `index.md`).
    """
    eff_layout = str(layout or "flat").strip().lower()
    if eff_layout not in _VALID_LAYOUTS:
        raise ValueError(f"unsupported layout {layout!r}; expected one of {sorted(_VALID_LAYOUTS)}")

    out_root = Path(dest_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    pruned = _prune_generated(out_root) if clean else 0

    def _write_md(rel_path: str, lines: list[str]) -> Path:
        full = out_root / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text("\n".join(lines), encoding="utf-8")
        return full

    all_entities = list(kb.entities.list(limit=2000).items)
    allowed_types = set(types) if types else None
    wiki_pages = [
        e
        for e in all_entities
        if e.type == _WIKI_PAGE_TYPE and (allowed_types is None or _WIKI_PAGE_TYPE in allowed_types)
    ]
    entities = [
        e
        for e in all_entities
        if e.type != _WIKI_PAGE_TYPE and (allowed_types is None or e.type in allowed_types)
    ]
    entity_by_id = {e.id: e for e in all_entities}

    # Prefix for structured knowledge files & authored wiki pages.
    entity_prefix = "knowledge/" if eff_layout == "brain" else ""
    page_prefix = "knowledge/" if eff_layout == "brain" else "wiki/"

    # Assign unique deterministic wiki paths for every entity and WikiPage.
    used_paths: set[str] = set()
    wiki_path: dict[str, str] = {}
    for ent in sorted(all_entities, key=lambda e: (e.type, e.name, e.id)):
        if ent.type == _WIKI_PAGE_TYPE:
            raw_p = str(ent.props.get("path") or "").strip().strip("/")
            if not raw_p:
                raw_p = _safe_slug(ent.name, ent.id)
            rel_no_ext = f"{page_prefix}{raw_p}"
            n = 2
            while rel_no_ext.lower() in used_paths:
                rel_no_ext = f"{page_prefix}{raw_p}-{n}"
                n += 1
            used_paths.add(rel_no_ext.lower())
            wiki_path[ent.id] = rel_no_ext
            continue
        key_hint = str(ent.props.get("key") or ent.props.get("bates_number") or ent.name)
        base_slug = _safe_slug(key_hint if len(key_hint) <= 48 else ent.name, ent.id)
        rel_no_ext = f"{entity_prefix}{ent.type}/{base_slug}"
        n = 2
        while rel_no_ext.lower() in used_paths:
            rel_no_ext = f"{entity_prefix}{ent.type}/{base_slug}-{n}"
            n += 1
        used_paths.add(rel_no_ext.lower())
        wiki_path[ent.id] = rel_no_ext

    # Load active raw sources / sessions for brain layout & citation wikilinks.
    active_sources = _load_active_sources(kb) if eff_layout == "brain" else []
    session_links: dict[str, str] = {}
    used_session_paths: set[str] = set()
    if eff_layout == "brain":
        for src in active_sources:
            base_slug = _safe_slug(src["source_id"], src["version_id"])
            rel_s = f"sessions/{base_slug}"
            n = 2
            while rel_s.lower() in used_session_paths:
                rel_s = f"sessions/{base_slug}-{n}"
                n += 1
            used_session_paths.add(rel_s.lower())
            session_links[src["source_id"]] = rel_s

    exported_ids = [e.id for e in entities] + [p.id for p in wiki_pages]
    adj = kb._adjacent_batch(exported_ids) if exported_ids else {}
    rel_ids: list[str] = []
    for rel_list in adj.values():
        for r in rel_list:
            rel_ids.append(r.id)
    evidence_map = _load_evidence_map(kb, list(dict.fromkeys(exported_ids + rel_ids)))

    written_files = 0
    by_type: dict[str, list[Any]] = {}
    chronology_rows: list[tuple[str, Any, list[str]]] = []

    # 1. Export authored WikiPages
    for page_ent in sorted(wiki_pages, key=lambda e: (str(e.props.get("path") or ""), e.id)):
        rel_list = adj.get(page_ent.id, [])
        outgoing = sorted([r for r in rel_list if r.from_entity == page_ent.id], key=lambda r: (r.type, r.to_entity, r.id))
        incoming = sorted([r for r in rel_list if r.to_entity == page_ent.id], key=lambda r: (r.type, r.from_entity, r.id))
        p_path = str(page_ent.props.get("path") or "")
        body_text = str(page_ent.props.get("body") or "")
        summary = str(page_ent.props.get("summary") or "")
        tags = list(page_ent.props.get("tags") or [])
        citations = list(page_ent.props.get("citations") or [])
        pinned_body = "body" in (page_ent.pinned_props or {})

        fm_lines = [
            "---",
            f"id: {_yaml_scalar(page_ent.id)}",
            "type: WikiPage",
            f"path: {_yaml_scalar(p_path)}",
            f"title: {_yaml_scalar(page_ent.name)}",
            f"revision: {int(page_ent.revision or 1)}",
            f"pinned: {'true' if pinned_body else 'false'}",
        ]
        if summary:
            fm_lines.append(f"summary: {_yaml_scalar(summary)}")
        if tags:
            fm_lines.append(f"tags: {_yaml_scalar(tags)}")
        if citations:
            fm_lines.append(f"citations: {_yaml_scalar(citations)}")
        if page_ent.pinned_props:
            fm_lines.append(f"pinned_fields: {_yaml_scalar(sorted(page_ent.pinned_props.keys()))}")
        fm_lines.append("---")

        md_lines = list(fm_lines)
        md_lines.append(_GENERATED_MARKER)
        md_lines.append("")
        if body_text.strip():
            if not body_text.lstrip().startswith("# "):
                md_lines.append(f"# {page_ent.name}")
                md_lines.append("")
            md_lines.append(body_text.rstrip())
            md_lines.append("")
        else:
            md_lines.append(f"# {page_ent.name}")
            md_lines.append("")

        if outgoing or incoming:
            md_lines.append("## Graph Links")
            md_lines.append("")
            for r in outgoing:
                other = entity_by_id.get(r.to_entity)
                other_wp = wiki_path.get(r.to_entity, r.to_entity)
                other_label = other.name if other else r.to_entity
                md_lines.append(f"- `→ {r.type}` [[{other_wp}|{other_label}]]")
            for r in incoming:
                other = entity_by_id.get(r.from_entity)
                other_wp = wiki_path.get(r.from_entity, r.from_entity)
                other_label = other.name if other else r.from_entity
                md_lines.append(f"- `← {r.type}` [[{other_wp}|{other_label}]]")
            md_lines.append("")

        ev_rows = list(evidence_map.get(page_ent.id, []))
        md_lines.extend(_format_evidence_section(ev_rows, session_links))

        _write_md(f"{wiki_path[page_ent.id]}.md", md_lines)
        written_files += 1

    # 2. Export structured entities
    for ent in sorted(entities, key=lambda e: (e.type, e.name, e.id)):
        by_type.setdefault(ent.type, []).append(ent)
        rel_list = adj.get(ent.id, [])
        outgoing = sorted([r for r in rel_list if r.from_entity == ent.id], key=lambda r: (r.type, r.to_entity, r.id))
        incoming = sorted([r for r in rel_list if r.to_entity == ent.id], key=lambda r: (r.type, r.from_entity, r.id))
        comments = list(kb.comments.list(entity_id_=ent.id, limit=50).items)

        picked_key, body_text = _pick_body_prop(ent.props, body_prop)
        certified_out = sum(1 for r in outgoing if r.certified_by)
        verified = bool(ent.pinned_props) or certified_out > 0

        fm_lines = [
            "---",
            f"id: {_yaml_scalar(ent.id)}",
            f"type: {_yaml_scalar(ent.type)}",
            f"name: {_yaml_scalar(ent.name)}",
            f"revision: {int(ent.revision or 1)}",
            f"verified: {'true' if verified else 'false'}",
        ]
        if ent.pinned_props:
            fm_lines.append(f"pinned_fields: {_yaml_scalar(sorted(ent.pinned_props.keys()))}")
        if ent.external_ids:
            fm_lines.append(f"external_ids: {_yaml_scalar(ent.external_ids)}")
        for k in sorted(ent.props.keys()):
            if k == picked_key:
                continue
            fm_lines.append(f"{k}: {_yaml_scalar(ent.props[k])}")

        out_by_rel: dict[str, list[str]] = {}
        for r in outgoing:
            target_wp = wiki_path.get(r.to_entity, r.to_entity)
            out_by_rel.setdefault(r.type, []).append(f"[[{target_wp}]]")
        for rtype, links in sorted(out_by_rel.items()):
            fm_lines.append(f"{rtype}:")
            for link in links:
                fm_lines.append(f'  - "{link}"')
        fm_lines.append("---")

        md_lines = list(fm_lines)
        md_lines.append(_GENERATED_MARKER)
        md_lines.append("")
        md_lines.append(f"# {ent.name}")
        md_lines.append("")
        if body_text:
            md_lines.append(body_text)
            md_lines.append("")

        if outgoing or incoming:
            md_lines.append("## Relations")
            md_lines.append("")
            for r in outgoing:
                other = entity_by_id.get(r.to_entity)
                other_wp = wiki_path.get(r.to_entity, r.to_entity)
                other_label = other.name if other else r.to_entity
                cert = f" *(certified by `{r.certified_by}`)*" if r.certified_by else ""
                p_str = (
                    " — " + ", ".join(f"{k}={v}" for k, v in sorted(r.props.items()) if v is not None and v != "")
                    if r.props
                    else ""
                )
                md_lines.append(f"- `→ {r.type}` [[{other_wp}|{other_label}]]{cert}{p_str}")
            for r in incoming:
                other = entity_by_id.get(r.from_entity)
                other_wp = wiki_path.get(r.from_entity, r.from_entity)
                other_label = other.name if other else r.from_entity
                cert = f" *(certified by `{r.certified_by}`)*" if r.certified_by else ""
                md_lines.append(f"- `← {r.type}` [[{other_wp}|{other_label}]]{cert}")
            md_lines.append("")

        ev_rows = list(evidence_map.get(ent.id, []))
        for r in outgoing:
            ev_rows.extend(evidence_map.get(r.id, []))
        md_lines.extend(_format_evidence_section(ev_rows, session_links))

        if comments:
            md_lines.append("## Review Comments")
            md_lines.append("")
            for cm in comments:
                who = cm.by or "reviewer"
                md_lines.append(f"- **{who}** ({(cm.at or '')[:19]}): {cm.body}")
            md_lines.append("")

        _write_md(f"{wiki_path[ent.id]}.md", md_lines)
        written_files += 1

        d_val = _extract_date(ent.props)
        if d_val:
            cites = [
                f"[[{wiki_path.get(r.to_entity, r.to_entity)}]]"
                for r in outgoing
                if r.type in {"CITED_IN", "EVIDENCED_BY", "SOURCED_FROM"}
            ]
            chronology_rows.append((d_val, ent, cites))

    # 3. Per-type index.md
    for tname, items in sorted(by_type.items()):
        lines = [
            "---",
            "type: index",
            f"entity_type: {_yaml_scalar(tname)}",
            f"count: {len(items)}",
            "---",
            _GENERATED_MARKER,
            "",
            f"# {tname} ({len(items)})",
            "",
        ]
        for ent in items:
            key = ent.props.get("key") or ent.props.get("bates_number")
            prefix = f"`{key}` — " if key else ""
            lines.append(f"- {prefix}[[{wiki_path[ent.id]}|{ent.name}]]")
        lines.append("")
        _write_md(f"{entity_prefix}{tname}/index.md", lines)
        written_files += 1

    # 4. Brain 3-layer notes/ and sessions/
    preferences_list = list(kb.preferences.list(limit=200).items) if eff_layout == "brain" else []
    decisions_all = list(kb.decisions.list(limit=200).items)
    comments_all = list(kb.comments.list(limit=200).items) if eff_layout == "brain" else []
    sessions_exported = 0

    if eff_layout == "brain":
        (out_root / "notes").mkdir(parents=True, exist_ok=True)

        # notes/preferences.md
        pref_lines = [
            "---",
            "type: notes",
            "category: preferences",
            f"count: {len(preferences_list)}",
            "---",
            _GENERATED_MARKER,
            "",
            f"# Active Preferences ({len(preferences_list)})",
            "",
        ]
        if preferences_list:
            for pref in preferences_list:
                subj = entity_by_id.get(pref.subject)
                subj_label = f"[[{wiki_path[subj.id]}|{subj.name}]]" if subj and subj.id in wiki_path else f"`{pref.subject}`"
                strength = f" (strength={pref.strength})" if pref.strength is not None else ""
                pref_lines.append(f"- {subj_label} · **{pref.key}** = `{pref.value}` *[{pref.stance}]*{strength}")
        else:
            pref_lines.append("_No active preferences recorded._")
        pref_lines.append("")
        _write_md("notes/preferences.md", pref_lines)
        written_files += 1

        # notes/decisions.md
        dec_lines = [
            "---",
            "type: notes",
            "category: decisions",
            f"count: {len(decisions_all)}",
            "---",
            _GENERATED_MARKER,
            "",
            f"# Decisions ({len(decisions_all)})",
            "",
        ]
        if decisions_all:
            for dec in decisions_all:
                st = f" `[{dec.status}]`" if dec.status else ""
                dec_lines.append(f"## {dec.title}{st}")
                dec_lines.append("")
                if dec.rationale:
                    dec_lines.append(f"**Rationale:** {dec.rationale}")
                if dec.summary:
                    dec_lines.append(f"**Summary:** {dec.summary}")
                if dec.steps:
                    dec_lines.append("")
                    for step in dec.steps:
                        dec_lines.append(f"- {step}")
                dec_lines.append("")
        else:
            dec_lines.append("_No decisions recorded._")
            dec_lines.append("")
        _write_md("notes/decisions.md", dec_lines)
        written_files += 1

        # notes/comments.md
        cm_lines = [
            "---",
            "type: notes",
            "category: comments",
            f"count: {len(comments_all)}",
            "---",
            _GENERATED_MARKER,
            "",
            f"# Review Comments ({len(comments_all)})",
            "",
        ]
        if comments_all:
            for cm in comments_all:
                target = entity_by_id.get(cm.entity_id)
                t_label = f"[[{wiki_path[target.id]}|{target.name}]]" if target and target.id in wiki_path else f"`{cm.entity_id}`"
                who = cm.by or "reviewer"
                cm_lines.append(f"- {t_label} · **{who}** ({(cm.at or '')[:19]}): {cm.body}")
        else:
            cm_lines.append("_No comments recorded._")
        cm_lines.append("")
        _write_md("notes/comments.md", cm_lines)
        written_files += 1

        # sessions/
        (out_root / "sessions").mkdir(parents=True, exist_ok=True)
        sess_index = [
            "---",
            "type: index",
            "layer: sessions",
            f"count: {len(active_sources)}",
            "---",
            _GENERATED_MARKER,
            "",
            f"# Raw Sources & Sessions ({len(active_sources)})",
            "",
        ]
        for src in active_sources:
            rel_s = session_links[src["source_id"]]
            first_line = next((ln.strip() for ln in src["text"].splitlines() if ln.strip()), "")[:140]
            ts = (src["event_time"] or src["created_at"] or "")[:19]
            sess_index.append(f"- [[{rel_s}|{src['source_id']}]] ({ts}) — {first_line}")
            s_lines = [
                "---",
                "type: session",
                f"source_id: {_yaml_scalar(src['source_id'])}",
                f"version_id: {_yaml_scalar(src['version_id'])}",
                f"created_at: {_yaml_scalar(src['created_at'])}",
            ]
            if src["event_time"]:
                s_lines.append(f"event_time: {_yaml_scalar(src['event_time'])}")
            s_lines.append("---")
            s_lines.append(_GENERATED_MARKER)
            s_lines.append("")
            s_lines.append(f"# {src['source_id']}")
            s_lines.append("")
            s_lines.append(src["text"])
            s_lines.append("")
            _write_md(f"{rel_s}.md", s_lines)
            written_files += 1
            sessions_exported += 1
        if not active_sources:
            sess_index.append("_No raw text sources ingested yet._")
        sess_index.append("")
        _write_md("sessions/index.md", sess_index)
        written_files += 1

    # 5. Master chronology.md (dated entities and dated relations)
    chronology_path: str | None = None
    chron_entries: list[tuple[str, str, str, str, str]] = []
    for d_val, ent, cites in chronology_rows:
        ver = "🛡️" if ent.pinned_props else ""
        c_str = ", ".join(cites) if cites else "—"
        chron_entries.append((d_val, ent.type, f"[[{wiki_path[ent.id]}|{ent.name}]]", c_str, ver))
    seen_rel_ids: set[str] = set()
    for ent in entities:
        for rel in adj.get(ent.id, []):
            if rel.from_entity != ent.id or rel.id in seen_rel_ids or not rel.event_time:
                continue
            seen_rel_ids.add(rel.id)
            src_ent = entity_by_id.get(rel.from_entity)
            dst_ent = entity_by_id.get(rel.to_entity)
            src_link = f"[[{wiki_path[src_ent.id]}|{src_ent.name}]]" if src_ent and src_ent.id in wiki_path else rel.from_entity
            dst_link = f"[[{wiki_path[dst_ent.id]}|{dst_ent.name}]]" if dst_ent and dst_ent.id in wiki_path else rel.to_entity
            ver = "🛡️" if rel.certified_by else ""
            chron_entries.append((str(rel.event_time), rel.type, f"{src_link} → {dst_link}", "—", ver))
    if chron_entries:
        chron_entries.sort(key=lambda item: (item[0], item[1], item[2]))
        c_lines = [
            "---",
            "type: chronology",
            f"count: {len(chron_entries)}",
            "---",
            _GENERATED_MARKER,
            "",
            "# Master Chronology",
            "",
            "| Date | Type | Entry | Citations | Verified |",
            "|---|---|---|---|---|",
        ]
        for d_val, kind, entry_md, c_str, ver in chron_entries:
            c_lines.append(f"| `{d_val[:10]}` | `{kind}` | {entry_md} | {c_str} | {ver} |")
        c_lines.append("")
        chronology_path = _write_md("chronology.md", c_lines)
        written_files += 1

    # 6. Recent decisions & audit log.md
    decisions = decisions_all[:50]
    audit_entries = list(kb.audit.list(limit=50).items)
    log_lines = [
        "---",
        "type: log",
        f"decisions: {len(decisions)}",
        f"audit_entries: {len(audit_entries)}",
        "---",
        _GENERATED_MARKER,
        "",
        "# Activity & Decisions Log",
        "",
    ]
    if decisions:
        log_lines.append("## Decisions")
        log_lines.append("")
        for dec in decisions:
            st = f" [{dec.status}]" if dec.status else ""
            rat = f" — {dec.rationale}" if dec.rationale else ""
            log_lines.append(f"- **{dec.title}**{st}{rat}")
        log_lines.append("")
    if audit_entries:
        log_lines.append("## Recent Audit Trail")
        log_lines.append("")
        for a in audit_entries:
            reason = f" — {a.reason}" if a.reason else ""
            log_lines.append(f"- `{(a.created_at or '')[:19]}` `{a.stage}` `{a.verdict}` ({a.target_id or '—'}){reason}")
        log_lines.append("")
    _write_md("log.md", log_lines)
    written_files += 1

    # 7. Root index.md
    root_lines = [
        "---",
        "type: index",
        f"layout: {eff_layout}",
        f"namespace: {_yaml_scalar(kb.namespace)}",
        f"wiki_pages: {len(wiki_pages)}",
        f"entities: {len(entities)}",
        "---",
        _GENERATED_MARKER,
        "",
        f"# OntoLite Knowledge Map (`{kb.namespace}`)",
        "",
        "> Generated one-way from SQLite by OntoLite. Edit the SQLite knowledge base, not these exported pages.",
        "",
        "## Navigation",
        "",
    ]
    if eff_layout == "brain":
        root_lines.append(f"- [[notes/preferences|Active Preferences]] ({len(preferences_list)})")
        root_lines.append(f"- [[notes/decisions|Decisions]] ({len(decisions_all)})")
        root_lines.append(f"- [[notes/comments|Review Comments]] ({len(comments_all)})")
        root_lines.append(f"- [[sessions/index|Raw Sources & Sessions]] ({sessions_exported})")
    if chronology_path:
        root_lines.append(f"- [[chronology|Master Chronology]] ({len(chron_entries)} dated entries)")
    root_lines.append("- [[log|Activity & Decisions Log]]")
    root_lines.append("")

    if wiki_pages:
        root_lines.append("## Wiki Pages")
        root_lines.append("")
        for page_ent in sorted(wiki_pages, key=lambda e: (str(e.props.get("path") or ""), e.id)):
            p_path = str(page_ent.props.get("path") or "")
            summ = str(page_ent.props.get("summary") or "").strip()
            shield = " 🛡️" if "body" in (page_ent.pinned_props or {}) else ""
            tail = f" — {summ}" if summ else ""
            root_lines.append(f"- `{p_path}` [[{wiki_path[page_ent.id]}|{page_ent.name}]]{shield}{tail}")
        root_lines.append("")

    if by_type:
        root_lines.append("## Entity Types")
        root_lines.append("")
        for tname, items in sorted(by_type.items()):
            root_lines.append(f"- [[{entity_prefix}{tname}/index|{tname}]] ({len(items)})")
        root_lines.append("")

    _write_md("index.md", root_lines)
    written_files += 1

    return {
        "dest": str(out_root),
        "layout": eff_layout,
        "wiki_pages_exported": len(wiki_pages),
        "entities_exported": len(entities),
        "sessions_exported": sessions_exported,
        "types": sorted(by_type.keys()),
        "files_written": written_files,
        "files_pruned": pruned,
        "has_chronology": chronology_path is not None,
    }


__all__ = ["export_markdown"]
