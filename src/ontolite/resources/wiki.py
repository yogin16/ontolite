"""SQLite-native virtual wiki and hierarchical filesystem-like store (`kb.wiki`)."""

from __future__ import annotations

import fnmatch
import os
import re
from typing import Any

from ..export_md import export_markdown as _export_markdown
from ..models import (
    WIKI_PAGE_TYPE,
    NotFoundError,
    ValidationError,
    WikiEntry,
    WikiHit,
    WikiPage,
    normalize_wiki_path,
    wiki_page_id,
)

_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
_CITE_RE = re.compile(r"\[cite:([^\]]+)\]", re.IGNORECASE)
_H1_RE = re.compile(r"^#\s+(.+?)\s*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


def _strip_code(text: str) -> str:
    """Remove fenced code blocks and inline code spans before parsing wikilinks and citations."""
    out_lines: list[str] = []
    in_fence = False
    for line in (text or "").splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        out_lines.append(_INLINE_CODE_RE.sub("", line))
    return "\n".join(out_lines)


def _extract_wikilinks(body: str) -> list[str]:
    clean = _strip_code(body)
    seen: set[str] = set()
    links: list[str] = []
    for match in _WIKILINK_RE.finditer(clean):
        raw = match.group(1).split("|", 1)[0].split("#", 1)[0].strip()
        if not raw or raw in seen:
            continue
        seen.add(raw)
        links.append(raw)
    return links


def _extract_citations(body: str) -> list[str]:
    clean = _strip_code(body)
    seen: set[str] = set()
    cites: list[str] = []
    for match in _CITE_RE.finditer(clean):
        for part in match.group(1).split(","):
            sid = part.strip()
            if not sid or sid in seen:
                continue
            seen.add(sid)
            cites.append(sid)
    return cites


def _extract_title(body: str, norm_path: str) -> str:
    in_fence = False
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _H1_RE.match(stripped)
        if m:
            return m.group(1).strip()
    leaf = norm_path.rsplit("/", 1)[-1]
    return re.sub(r"[-_]+", " ", leaf).strip().title() or leaf


def _extract_summary(body: str, max_chars: int = 220) -> str:
    in_fence = False
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        if stripped.startswith(("#", "|", "---", "![", "<!--")):
            continue
        if stripped.startswith(("- ", "* ", "> ")):
            stripped = stripped[2:].strip()
        if stripped:
            return stripped[:max_chars]
    return ""


def _normalize_prefix(prefix: str | None) -> str:
    if not prefix:
        return ""
    raw = str(prefix).strip().replace("\\", "/").strip("/")
    if not raw:
        return ""
    return normalize_wiki_path(raw)


def _snippet_for_match(text: str, needle_re: re.Pattern[str], max_chars: int = 180) -> tuple[int | None, str]:
    lines = (text or "").splitlines()
    for idx, line in enumerate(lines, start=1):
        m = needle_re.search(line)
        if m:
            start = max(0, m.start() - 50)
            end = min(len(line), m.end() + 110)
            frag = line[start:end].strip()
            if start > 0:
                frag = "..." + frag
            if end < len(line):
                frag = frag + "..."
            return idx, frag[:max_chars]
    m = needle_re.search(text or "")
    if m:
        start = max(0, m.start() - 50)
        end = min(len(text), m.end() + 110)
        return None, (text[start:end].replace("\n", " ").strip())[:max_chars]
    return None, (text or "").replace("\n", " ").strip()[:max_chars]


class _WikiResource:
    """SQLite-native virtual wiki and hierarchical filesystem-like store attached at `kb.wiki`."""

    def __init__(self, kb: Any) -> None:
        self._kb = kb

    def _entity_schema_mode(self) -> str | None:
        if WIKI_PAGE_TYPE in self._kb.catalog.entity_types:
            return None
        return "off"

    def _link_schema_mode(self) -> str | None:
        if "LINKS_TO" in self._kb.catalog.relation_types:
            return None
        return "off"

    def _to_page(
        self,
        ent: Any,
        *,
        as_of: Any = None,
        known_at: Any = None,
        resolved_links: list[str] | None = None,
    ) -> WikiPage:
        props = dict(ent.props or {})
        raw_path = str(props.get("path") or "")
        if not raw_path and str(ent.id).startswith("wikipage:"):
            raw_path = str(ent.id)[len("wikipage:") :]
        folder = str(props.get("folder") or (raw_path.rsplit("/", 1)[0] if "/" in raw_path else ""))
        pinned_props = dict(ent.pinned_props or {})
        body_pin = pinned_props.get("body")
        if isinstance(body_pin, dict):
            pinned_by = body_pin.get("pinned_by")
        else:
            pinned_by = str(body_pin) if body_pin else None
        if resolved_links is None:
            rels = self._kb.relations.list(
                from_entity=ent.id,
                type="LINKS_TO",
                as_of=as_of,
                known_at=known_at,
                limit=500,
            ).items
            resolved = sorted({r.to_entity for r in rels})
        else:
            resolved = list(resolved_links)
        return WikiPage(
            id=ent.id,
            path=raw_path,
            title=ent.name,
            body=str(props.get("body") or ""),
            summary=str(props.get("summary") or ""),
            folder=folder,
            tags=list(props.get("tags") or []),
            links=list(props.get("links") or []),
            resolved_links=resolved,
            citations=list(props.get("citations") or []),
            revision=int(ent.revision or 1),
            pinned="body" in pinned_props,
            pinned_by=str(pinned_by) if pinned_by else None,
            created_at=ent.created_at,
            updated_at=ent.updated_at,
            warnings=list(ent.warnings or []),
        )

    def _resolve_link_target(self, raw_target: str) -> str | None:
        target = raw_target.strip()
        if not target:
            return None
        # 1. Exact entity ID (only when `type:slug` syntax is present)
        if ":" in target:
            try:
                direct = self._kb.entities.get(target)
            except ValidationError:
                direct = None
            if direct is not None and not direct.archived_at:
                return direct.id
        # 2. Wiki page path (including optional leading `knowledge/` prefix)
        if ":" not in target:
            candidates = [target]
            if target.lower().startswith("knowledge/"):
                candidates.append(target[len("knowledge/") :])
            for cand in candidates:
                try:
                    pid = wiki_page_id(cand)
                except ValidationError:
                    continue
                found = self._kb.entities.get(pid)
                if found is not None and not found.archived_at:
                    return found.id
        # 3. Unambiguous case-insensitive exact entity name match
        rows = self._kb.db.fetchall(
            """
            SELECT id FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL AND name_fold = ?
            LIMIT 2
            """,
            (self._kb.namespace, target.casefold()),
        )
        if len(rows) == 1:
            return str(rows[0]["id"])
        return None

    def _sync_links(self, page_id: str, raw_links: list[str], *, event_time: Any = None) -> list[str]:
        desired: list[str] = []
        seen: set[str] = set()
        for raw in raw_links:
            target_id = self._resolve_link_target(raw)
            if target_id and target_id != page_id and target_id not in seen:
                seen.add(target_id)
                desired.append(target_id)

        existing_rels = self._kb.relations.list(from_entity=page_id, type="LINKS_TO", limit=500).items
        existing_by_to = {r.to_entity: r for r in existing_rels}
        rel_schema_mode = self._link_schema_mode()

        for target_id in desired:
            if target_id not in existing_by_to:
                self._kb.relations.create(
                    page_id,
                    "LINKS_TO",
                    target_id,
                    event_time=event_time,
                    schema_mode=rel_schema_mode,
                )

        desired_set = set(desired)
        kept_certified: list[str] = []
        for target_id, rel in existing_by_to.items():
            if target_id in desired_set:
                continue
            if rel.certified_by is not None:
                kept_certified.append(target_id)
                continue
            self._kb.relations.delete(rel.id)

        return sorted(desired_set | set(kept_certified))

    def _sync_citations(self, page_id: str, citations: list[str]) -> None:
        now = self._kb.now()
        cite_set = set(citations)
        with self._kb.db.transaction():
            # Remove stale wiki-authored citation evidence rows (preserve chunk-level extraction evidence).
            existing = self._kb.db.fetchall(
                """
                SELECT id, source_id FROM ol_evidence
                WHERE namespace = ? AND target_kind = 'entity' AND target_id = ? AND chunk_id IS NULL
                """,
                (self._kb.namespace, page_id),
            )
            for row in existing:
                if str(row["source_id"]) not in cite_set:
                    self._kb.db.execute(
                        "DELETE FROM ol_evidence WHERE namespace = ? AND id = ?",
                        (self._kb.namespace, str(row["id"])),
                    )
            for sid in citations:
                ver_row = self._kb.db.fetchone(
                    """
                    SELECT id FROM ol_source_version
                    WHERE namespace = ? AND source_id = ? AND replaced_at IS NULL
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (self._kb.namespace, sid),
                )
                version_id = str(ver_row["id"]) if ver_row else f"cite:{sid}"
                self._kb._add_evidence(
                    kind="entity",
                    target_id=page_id,
                    source_id=sid,
                    version_id=version_id,
                    chunk_id=None,
                    quote=None,
                    confidence=1.0,
                    when=now,
                )

    def _resolve_id_or_path(self, path_or_id: str) -> str:
        raw = str(path_or_id or "").strip()
        if not raw:
            raise ValidationError("wiki path or entity id is required", code="invalid_path", field="path")
        if ":" in raw:
            return raw
        return wiki_page_id(raw)

    def write(
        self,
        path: str,
        body: str,
        *,
        title: str | None = None,
        summary: str | None = None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        source: str | None = None,
        event_time: Any = None,
        override_pins: bool = False,
        sync_links: bool = True,
        sync_citations: bool = True,
    ) -> WikiPage:
        """Create or update a versioned virtual wiki page at `path`, syncing `[[wikilinks]]` and `[cite:]` evidence."""
        if not isinstance(body, str):
            raise ValidationError("wiki page body must be a string", code="invalid_body", field="body")
        norm_path = normalize_wiki_path(path)
        pid = wiki_page_id(norm_path)
        folder = norm_path.rsplit("/", 1)[0] if "/" in norm_path else ""
        eff_title = title.strip() if isinstance(title, str) and title.strip() else _extract_title(body, norm_path)
        eff_summary = (
            summary.strip() if isinstance(summary, str) and summary.strip() else _extract_summary(body)
        )
        parsed_links = _extract_wikilinks(body)
        parsed_citations = _extract_citations(body)

        existing = self._kb.entities.get(pid)
        ent_schema_mode = self._entity_schema_mode()
        body_locked = bool(existing is not None and "body" in (existing.pinned_props or {}) and not override_pins)

        props: dict[str, Any] = dict(meta or {})
        props["path"] = norm_path
        props["folder"] = folder
        props["body"] = body
        if not body_locked:
            props["summary"] = eff_summary
            props["links"] = parsed_links
            props["citations"] = parsed_citations
        if tags is not None:
            props["tags"] = [str(t).strip() for t in tags if str(t).strip()]
        elif existing is None:
            props.setdefault("tags", [])

        if existing is None:
            ent = self._kb.entities.create(
                eff_title,
                WIKI_PAGE_TYPE,
                id=pid,
                props=props,
                source=source,
                event_time=event_time,
                schema_mode=ent_schema_mode,
            )
        else:
            ent = self._kb.entities.update(
                pid,
                name=eff_title if not body_locked else existing.name,
                props=props,
                archived=False,
                source=source,
                event_time=event_time,
                override_pins=override_pins,
                schema_mode=ent_schema_mode,
            )

        resolved_links: list[str] | None = None
        if not body_locked:
            if sync_links:
                resolved_links = self._sync_links(pid, parsed_links, event_time=event_time)
            if sync_citations:
                self._sync_citations(pid, parsed_citations)

        return self._to_page(ent, resolved_links=resolved_links)

    def read(self, path: str, *, as_of: Any = None, known_at: Any = None) -> WikiPage | None:
        """Read a virtual wiki page by `path` (or `wikipage:...` id), optionally at historical `(as_of, known_at)`."""
        pid = self._resolve_id_or_path(path)
        ent = self._kb.entities.get(pid, as_of=as_of, known_at=known_at)
        if ent is None or ent.type != WIKI_PAGE_TYPE or ent.archived_at:
            return None
        return self._to_page(ent, as_of=as_of, known_at=known_at)

    def exists(self, path: str, *, as_of: Any = None, known_at: Any = None) -> bool:
        """Return `True` if an active virtual wiki page exists at `path`."""
        return self.read(path, as_of=as_of, known_at=known_at) is not None

    def _list_page_entities(self, *, as_of: Any = None, known_at: Any = None) -> list[Any]:
        if as_of is None and known_at is None:
            return list(self._kb.entities.list(type=WIKI_PAGE_TYPE, limit=2000).items)
        rows = self._kb.db.fetchall(
            """
            SELECT id FROM ol_entity
            WHERE namespace = ? AND type = ? AND merged_into IS NULL
            ORDER BY id ASC
            """,
            (self._kb.namespace, WIKI_PAGE_TYPE),
        )
        out: list[Any] = []
        for r in rows:
            ent = self._kb.entities.get(str(r["id"]), as_of=as_of, known_at=known_at)
            if ent is not None and ent.type == WIKI_PAGE_TYPE and not ent.archived_at:
                out.append(ent)
        return out

    def ls(
        self,
        prefix: str = "",
        *,
        recursive: bool = False,
        as_of: Any = None,
        known_at: Any = None,
    ) -> list[WikiEntry]:
        """List virtual directories and wiki pages under `prefix` (immediate children or `recursive=True`)."""
        norm_prefix = _normalize_prefix(prefix)
        prefix_slash = f"{norm_prefix}/" if norm_prefix else ""
        entities = self._list_page_entities(as_of=as_of, known_at=known_at)

        pages: list[tuple[str, Any]] = []
        for ent in entities:
            p = str(ent.props.get("path") or "")
            if not p and str(ent.id).startswith("wikipage:"):
                p = str(ent.id)[len("wikipage:") :]
            if not norm_prefix or p == norm_prefix or p.startswith(prefix_slash):
                pages.append((p, ent))

        pages.sort(key=lambda item: item[0])
        if recursive:
            return [
                WikiEntry(
                    path=p,
                    kind="page",
                    title=ent.name,
                    summary=str(ent.props.get("summary") or ""),
                    updated_at=ent.updated_at,
                    pinned="body" in (ent.pinned_props or {}),
                )
                for p, ent in pages
            ]

        dirs: set[str] = set()
        direct_pages: list[WikiEntry] = []
        for p, ent in pages:
            rel = p[len(prefix_slash) :] if prefix_slash and p.startswith(prefix_slash) else p
            if norm_prefix and p == norm_prefix:
                direct_pages.append(
                    WikiEntry(
                        path=p,
                        kind="page",
                        title=ent.name,
                        summary=str(ent.props.get("summary") or ""),
                        updated_at=ent.updated_at,
                        pinned="body" in (ent.pinned_props or {}),
                    )
                )
                continue
            if "/" in rel:
                child_dir = rel.split("/", 1)[0]
                full_dir = f"{prefix_slash}{child_dir}/"
                dirs.add(full_dir)
            else:
                direct_pages.append(
                    WikiEntry(
                        path=p,
                        kind="page",
                        title=ent.name,
                        summary=str(ent.props.get("summary") or ""),
                        updated_at=ent.updated_at,
                        pinned="body" in (ent.pinned_props or {}),
                    )
                )

        entries: list[WikiEntry] = [WikiEntry(path=d, kind="dir") for d in sorted(dirs)]
        entries.extend(direct_pages)
        return entries

    def glob(self, pattern: str, *, as_of: Any = None, known_at: Any = None) -> list[WikiPage]:
        """Return wiki pages whose normalized path matches a glob `pattern` (e.g. `'projects/*'`)."""
        raw = str(pattern or "").strip().replace("\\", "/").lstrip("/")
        if raw.lower().endswith(".md"):
            raw = raw[:-3]
        if not raw:
            raise ValidationError("glob pattern is required", code="invalid_pattern", field="pattern")
        pat = raw.lower()
        out: list[WikiPage] = []
        for ent in sorted(
            self._list_page_entities(as_of=as_of, known_at=known_at),
            key=lambda e: str(e.props.get("path") or e.id),
        ):
            p = str(ent.props.get("path") or "")
            if fnmatch.fnmatchcase(p, pat) or (pat.startswith("**/") and fnmatch.fnmatchcase(p, pat[3:])):
                out.append(self._to_page(ent, as_of=as_of, known_at=known_at))
        return out

    def grep(
        self,
        query: str,
        *,
        prefix: str = "",
        regex: bool = False,
        include_entities: bool = False,
        include_sessions: bool = False,
        limit: int = 20,
        as_of: Any = None,
        known_at: Any = None,
    ) -> list[WikiHit]:
        """Search wiki pages (and optionally entities and raw sessions) with line numbers and snippets."""
        q = str(query or "").strip()
        if not q:
            raise ValidationError("grep query cannot be empty", code="invalid_query", field="query")
        if regex:
            try:
                pattern = re.compile(q, re.IGNORECASE)
            except re.error as exc:
                raise ValidationError(f"invalid regex {q!r}: {exc}", code="invalid_regex", field="query") from exc
            terms: list[str] = []
        else:
            pattern = re.compile(re.escape(q), re.IGNORECASE)
            terms = [t for t in re.split(r"\s+", q.casefold()) if t]

        norm_prefix = _normalize_prefix(prefix)
        prefix_slash = f"{norm_prefix}/" if norm_prefix else ""
        hits: list[WikiHit] = []

        # 1. Search WikiPages
        for ent in self._list_page_entities(as_of=as_of, known_at=known_at):
            p = str(ent.props.get("path") or "")
            if norm_prefix and not (p == norm_prefix or p.startswith(prefix_slash)):
                continue
            body = str(ent.props.get("body") or "")
            title = str(ent.name or "")
            tags_str = " ".join(str(t) for t in (ent.props.get("tags") or []))
            haystack = f"{p}\n{title}\n{tags_str}\n{body}"

            score = 0.0
            if regex:
                if not pattern.search(haystack):
                    continue
                score = 2.0 if (pattern.search(p) or pattern.search(title)) else 1.0
                line_no, snip = _snippet_for_match(body or title, pattern)
            else:
                low_hay = haystack.casefold()
                exact = bool(pattern.search(haystack))
                term_hits = sum(1 for t in terms if t in low_hay)
                if not exact and term_hits < len(terms):
                    continue
                if pattern.search(p) or pattern.search(title):
                    score += 3.0
                if exact:
                    score += 2.0
                score += 0.5 * term_hits
                active_pat = pattern if exact else re.compile(re.escape(terms[0]), re.IGNORECASE)
                line_no, snip = _snippet_for_match(body or title, active_pat)

            hits.append(
                WikiHit(
                    path=p,
                    id=ent.id,
                    title=title,
                    snippet=snip,
                    line=line_no,
                    score=round(score, 3),
                    kind="page",
                )
            )

        # 2. Optional structured entities search
        if include_entities:
            all_ents = self._kb.entities.list(limit=1000).items
            for ent in all_ents:
                if ent.type == WIKI_PAGE_TYPE:
                    continue
                props_text = " ".join(f"{k}: {v}" for k, v in sorted((ent.props or {}).items()))
                haystack = f"{ent.type} {ent.name} {props_text}"
                if regex:
                    if not pattern.search(haystack):
                        continue
                    score = 1.5 if pattern.search(ent.name) else 0.8
                    _, snip = _snippet_for_match(props_text or ent.name, pattern)
                else:
                    low_hay = haystack.casefold()
                    exact = bool(pattern.search(haystack))
                    term_hits = sum(1 for t in terms if t in low_hay)
                    if not exact and term_hits < len(terms):
                        continue
                    score = (2.0 if pattern.search(ent.name) else 0.0) + (1.0 if exact else 0.4 * term_hits)
                    active_pat = pattern if exact else re.compile(re.escape(terms[0]), re.IGNORECASE)
                    _, snip = _snippet_for_match(props_text or ent.name, active_pat)
                hits.append(
                    WikiHit(
                        path=f"knowledge/{ent.type}/{ent.id}",
                        id=ent.id,
                        title=ent.name,
                        snippet=snip,
                        line=None,
                        score=round(score, 3),
                        kind="entity",
                    )
                )

        # 3. Optional raw ingested sources / sessions search
        if include_sessions:
            rows = self._kb.db.fetchall(
                """
                SELECT id, source_id, text FROM ol_source_version
                WHERE namespace = ? AND replaced_at IS NULL
                ORDER BY created_at DESC LIMIT 500
                """,
                (self._kb.namespace,),
            )
            seen_src: set[str] = set()
            for r in rows:
                sid = str(r["source_id"])
                if sid in seen_src:
                    continue
                seen_src.add(sid)
                text = str(r["text"] or "")
                haystack = f"{sid}\n{text}"
                if regex:
                    if not pattern.search(haystack):
                        continue
                    score = 1.0
                    line_no, snip = _snippet_for_match(text, pattern)
                else:
                    low_hay = haystack.casefold()
                    exact = bool(pattern.search(haystack))
                    term_hits = sum(1 for t in terms if t in low_hay)
                    if not exact and term_hits < len(terms):
                        continue
                    score = 1.2 if exact else 0.4 * term_hits
                    active_pat = pattern if exact else re.compile(re.escape(terms[0]), re.IGNORECASE)
                    line_no, snip = _snippet_for_match(text, active_pat)
                hits.append(
                    WikiHit(
                        path=f"sessions/{sid}",
                        id=str(r["id"]),
                        title=sid,
                        snippet=snip,
                        line=line_no,
                        score=round(score, 3),
                        kind="session",
                    )
                )

        hits.sort(key=lambda h: (-h.score, h.path))
        return hits[: max(1, int(limit))]

    def backlinks(self, path_or_id: str, *, as_of: Any = None, known_at: Any = None) -> list[WikiPage]:
        """Return all active wiki pages that link to `path_or_id` via `[[wikilinks]]` (`LINKS_TO`)."""
        target_id = self._resolve_id_or_path(path_or_id)
        rels = self._kb.relations.list(
            to_entity=target_id,
            type="LINKS_TO",
            as_of=as_of,
            known_at=known_at,
            limit=500,
        ).items
        pages: list[WikiPage] = []
        seen: set[str] = set()
        for rel in rels:
            if rel.from_entity in seen:
                continue
            seen.add(rel.from_entity)
            ent = self._kb.entities.get(rel.from_entity, as_of=as_of, known_at=known_at)
            if ent is not None and ent.type == WIKI_PAGE_TYPE and not ent.archived_at:
                pages.append(self._to_page(ent, as_of=as_of, known_at=known_at))
        pages.sort(key=lambda p: p.path)
        return pages

    def history(self, path: str) -> list[WikiPage]:
        """Return all bi-temporal revisions of the wiki page at `path`, newest first."""
        pid = self._resolve_id_or_path(path)
        revs = self._kb.entities.history(pid)
        return [self._to_page(ent, resolved_links=[]) for ent in revs if ent.type == WIKI_PAGE_TYPE]

    versions = history

    def pin(self, path: str, *, by: str, fields: list[str] | None = None) -> WikiPage:
        """Pin a wiki page's body (or specified fields) against automated overwrites."""
        pid = self._resolve_id_or_path(path)
        existing = self._kb.entities.get(pid)
        if existing is None or existing.type != WIKI_PAGE_TYPE:
            raise NotFoundError(f"wiki page {path!r} not found")
        ent = self._kb.entities.pin(pid, fields or ["body"], by=by)
        return self._to_page(ent)

    def unpin(self, path: str, *, fields: list[str] | None = None) -> WikiPage:
        """Remove human pin locks from a wiki page's body (or specified fields)."""
        pid = self._resolve_id_or_path(path)
        existing = self._kb.entities.get(pid)
        if existing is None or existing.type != WIKI_PAGE_TYPE:
            raise NotFoundError(f"wiki page {path!r} not found")
        ent = self._kb.entities.unpin(pid, fields or ["body"])
        return self._to_page(ent)

    def delete(self, path: str) -> None:
        """Archive the wiki page at `path` and retire its uncertified outgoing `LINKS_TO` edges."""
        pid = self._resolve_id_or_path(path)
        existing = self._kb.entities.get(pid)
        if existing is None or existing.type != WIKI_PAGE_TYPE:
            raise NotFoundError(f"wiki page {path!r} not found")
        for rel in self._kb.relations.list(from_entity=pid, type="LINKS_TO", limit=500).items:
            if rel.certified_by is None:
                self._kb.relations.delete(rel.id)
        self._kb.entities.update(pid, archived=True, schema_mode=self._entity_schema_mode())

    def index(
        self,
        *,
        max_pages: int = 100,
        max_entities_per_type: int = 8,
        include_notes: bool = True,
        include_sessions: bool = True,
        format: str = "markdown",
        as_of: Any = None,
        known_at: Any = None,
    ) -> str | dict[str, Any]:
        """Render a compact L0 Knowledge Map (wiki pages, entity types, notes, and sessions) for agent context prefill."""
        fmt = str(format or "markdown").strip().lower()
        if fmt not in {"markdown", "dict"}:
            raise ValidationError(
                f"unsupported index format {format!r}; expected 'markdown' or 'dict'",
                code="invalid_format",
                field="format",
            )

        page_ents = sorted(
            self._list_page_entities(as_of=as_of, known_at=known_at),
            key=lambda e: str(e.props.get("path") or e.id),
        )[: max(0, int(max_pages))]
        pages_data = [
            {
                "path": str(e.props.get("path") or ""),
                "title": e.name,
                "summary": str(e.props.get("summary") or ""),
                "pinned": "body" in (e.pinned_props or {}),
                "updated_at": e.updated_at,
            }
            for e in page_ents
        ]

        # Structured entities grouped by type (excluding WikiPage)
        all_ents = self._kb.entities.list(limit=1000).items
        by_type: dict[str, list[Any]] = {}
        for ent in all_ents:
            if ent.type == WIKI_PAGE_TYPE:
                continue
            by_type.setdefault(ent.type, []).append(ent)
        entity_summary = {
            tname: {
                "count": len(items),
                "sample": [e.name for e in sorted(items, key=lambda x: x.name)[: max(1, int(max_entities_per_type))]],
            }
            for tname, items in sorted(by_type.items())
        }

        prefs = list(self._kb.preferences.list(limit=30).items) if include_notes else []
        decs = list(self._kb.decisions.list(limit=30).items) if include_notes else []
        sessions: list[str] = []
        if include_sessions:
            s_rows = self._kb.db.fetchall(
                """
                SELECT DISTINCT source_id FROM ol_source_version
                WHERE namespace = ? AND replaced_at IS NULL
                ORDER BY source_id ASC LIMIT 50
                """,
                (self._kb.namespace,),
            )
            sessions = [str(r["source_id"]) for r in s_rows]

        structured = {
            "namespace": self._kb.namespace,
            "wiki_pages": pages_data,
            "entities": entity_summary,
            "notes": {
                "preferences": len(prefs),
                "decisions": len(decs),
            },
            "sessions": sessions,
        }
        if fmt == "dict":
            return structured

        lines = [
            f"# Knowledge Map (`{self._kb.namespace}`)",
            "",
        ]
        if pages_data:
            lines.append(f"## Wiki Pages ({len(pages_data)})")
            for p in pages_data:
                shield = " [pinned]" if p["pinned"] else ""
                tail = f" — {p['summary']}" if p["summary"] else ""
                lines.append(f"- `{p['path']}` ({p['title']}){shield}{tail}")
            lines.append("")
        if entity_summary:
            total_ents = sum(v["count"] for v in entity_summary.values())
            lines.append(f"## Knowledge Graph ({total_ents} entities)")
            for tname, info in entity_summary.items():
                sample = ", ".join(info["sample"])
                more = f" (+{info['count'] - len(info['sample'])} more)" if info["count"] > len(info["sample"]) else ""
                lines.append(f"- **{tname}** ({info['count']}): {sample}{more}")
            lines.append("")
        if include_notes and (prefs or decs):
            lines.append("## Notes")
            if prefs:
                lines.append(f"- **Preferences** ({len(prefs)}): " + "; ".join(f"{pr.key}={pr.value}" for pr in prefs[:6]))
            if decs:
                lines.append(f"- **Decisions** ({len(decs)}): " + "; ".join(d.title for d in decs[:6]))
            lines.append("")
        if include_sessions and sessions:
            lines.append(f"## Raw Sources & Sessions ({len(sessions)})")
            lines.append("- " + ", ".join(f"`{s}`" for s in sessions[:20]))
            lines.append("")
        if len(lines) == 2:
            lines.append("_Knowledge base is currently empty._")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def materialize(
        self,
        dest_dir: str | os.PathLike[str],
        *,
        layout: str = "brain",
        body_prop: str | None = None,
        types: list[str] | None = None,
        clean: bool = True,
    ) -> dict[str, Any]:
        """Materialize a strictly one-way filesystem workspace (`knowledge/`, `notes/`, `sessions/`, `index.md`) into `dest_dir`."""
        return _export_markdown(
            self._kb,
            dest_dir,
            body_prop=body_prop,
            types=types,
            clean=clean,
            layout=layout,
        )


def _readonly_wiki_error(op: str) -> ValidationError:
    return ValidationError(
        f"cannot call 'wiki.{op}' on a read-only temporal view (`kb.at(...)`)",
        code="read_only",
        field="temporal_view",
    )


class _TemporalWikiView:
    """Read-only virtual wiki facade pinned to `(as_of, known_at)`."""

    def __init__(self, kb: Any, *, as_of: str | None, known_at: str | None) -> None:
        self._kb = kb
        self._as_of = as_of
        self._known_at = known_at

    def read(self, path: str) -> WikiPage | None:
        """Read a wiki page at this temporal view's `(as_of, known_at)`."""
        return self._kb.wiki.read(path, as_of=self._as_of, known_at=self._known_at)

    def exists(self, path: str) -> bool:
        """Check whether a wiki page exists at this temporal view's `(as_of, known_at)`."""
        return self._kb.wiki.exists(path, as_of=self._as_of, known_at=self._known_at)

    def ls(self, prefix: str = "", *, recursive: bool = False) -> list[WikiEntry]:
        """List wiki directories and pages at this temporal view's `(as_of, known_at)`."""
        return self._kb.wiki.ls(prefix, recursive=recursive, as_of=self._as_of, known_at=self._known_at)

    def glob(self, pattern: str) -> list[WikiPage]:
        """Glob wiki pages at this temporal view's `(as_of, known_at)`."""
        return self._kb.wiki.glob(pattern, as_of=self._as_of, known_at=self._known_at)

    def grep(
        self,
        query: str,
        *,
        prefix: str = "",
        regex: bool = False,
        include_entities: bool = False,
        include_sessions: bool = False,
        limit: int = 20,
    ) -> list[WikiHit]:
        """Search wiki pages at this temporal view's `(as_of, known_at)`."""
        return self._kb.wiki.grep(
            query,
            prefix=prefix,
            regex=regex,
            include_entities=include_entities,
            include_sessions=include_sessions,
            limit=limit,
            as_of=self._as_of,
            known_at=self._known_at,
        )

    def backlinks(self, path_or_id: str) -> list[WikiPage]:
        """Return wiki pages linking to `path_or_id` at this temporal view's `(as_of, known_at)`."""
        return self._kb.wiki.backlinks(path_or_id, as_of=self._as_of, known_at=self._known_at)

    def history(self, path: str) -> list[WikiPage]:
        """Return all bi-temporal revisions of the wiki page at `path`, newest first."""
        return self._kb.wiki.history(path)

    versions = history

    def index(self, **kwargs: Any) -> str | dict[str, Any]:
        """Render the L0 Knowledge Map at this temporal view's `(as_of, known_at)`."""
        kwargs.setdefault("as_of", self._as_of)
        kwargs.setdefault("known_at", self._known_at)
        return self._kb.wiki.index(**kwargs)

    def write(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_wiki_error("write")

    def pin(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_wiki_error("pin")

    def unpin(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_wiki_error("unpin")

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_wiki_error("delete")


__all__ = ["_WikiResource", "_TemporalWikiView"]
