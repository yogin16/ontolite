"""Palantir-style ephemeral what-if scenarios and short-lived staging branches for OntoLite."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .models import (
    BranchConflict,
    BranchDiff,
    BranchRef,
    ChangeProposal,
    ConflictError,
    NotFoundError,
    PromoteResult,
    ProposalCheck,
    ProposalCheckReport,
    ProposalMergeResult,
    ProposalReview,
    ValidationError,
    plain,
)

_CONFLICT_POLICIES = frozenset({"raise", "respect_locks", "prefer_main"})
_REVIEW_VERDICTS = frozenset({"approve", "request_changes", "comment"})
_PROPOSAL_STATUSES = frozenset({"open", "merged", "closed"})
_BRANCH_META_PREFIX = "branch:ref:"
_PROPOSAL_META_PREFIX = "proposal:item:"
_PROPOSAL_SEQ_KEY = "proposal:seq"
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def _slug(name: str) -> str:
    cleaned = _SLUG_RE.sub("-", str(name or "").strip()).strip("-_").lower()
    return cleaned or "staging"


def _clone_open_kb(base_kb: Any, dest_path: Path) -> Any:
    """Back up `base_kb` to `dest_path` and open a matching `KB` instance on the copy."""
    base_kb.backup(dest_path)
    kb_cls = type(base_kb)
    return kb_cls(
        dest_path,
        namespace=base_kb.namespace,
        llm=getattr(base_kb, "llm", None),
        embedder=getattr(base_kb, "embedder", None),
        extractor=getattr(base_kb, "extractor", None),
        config=getattr(base_kb, "tier_config", None),
        schema_mode=getattr(base_kb, "schema_mode", "warn"),
        clock=getattr(base_kb, "_clock", None),
        survivorship=getattr(base_kb, "survivorship", None),
        vector_cache=bool(getattr(base_kb, "vector_cache", False)),
    )


class ScenarioHandle:
    """Context manager yielding an isolated writable clone of a `KB` that auto-discards on exit."""

    def __init__(self, base_kb: Any, name: str = "scenario") -> None:
        """Prepare an ephemeral what-if scenario cloned from `base_kb`."""
        self._base_kb = base_kb
        self.name = str(name or "scenario").strip() or "scenario"
        self._tmp_dir: str | None = None
        self._kb: Any = None

    def __enter__(self) -> Any:
        """Create the temporary SQLite clone and return an open `KB`."""
        self._tmp_dir = tempfile.mkdtemp(prefix=f"ontolite_scenario_{_slug(self.name)}_")
        dest = Path(self._tmp_dir) / f"{_slug(self.name)}.db"
        kb = _clone_open_kb(self._base_kb, dest)
        kb.meta.set("scenario:name", self.name)
        kb.meta.set("scenario:base_time", self._base_kb.now())
        self._kb = kb
        return kb

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Close and delete the temporary scenario SQLite files."""
        if self._kb is not None:
            try:
                self._kb.close()
            finally:
                self._kb = None
        if self._tmp_dir is not None:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None


def create_branch(
    base_kb: Any,
    name: str,
    *,
    path: str | os.PathLike[str] | None = None,
    created_by: str | None = None,
) -> Any:
    """Create a short-lived staging branch SQLite file cloned from `base_kb` and return an open `KB`."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValidationError("branch name is required", code="invalid_name", field="name")
    slug = _slug(clean_name)

    if path is not None:
        dest = Path(path)
    else:
        base_path_str = str(getattr(getattr(base_kb, "store", None), "path", "") or getattr(base_kb.db, "path", ""))
        if not base_path_str or base_path_str == ":memory:":
            raise ValidationError(
                "in-memory KB requires an explicit `path=` when creating a branch",
                code="invalid_path",
                field="path",
            )
        base_p = Path(base_path_str)
        dest = base_p.with_name(f"{base_p.stem}.branch-{slug}{base_p.suffix or '.db'}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(dest) + suffix)
        if candidate.exists():
            candidate.unlink()

    base_time = base_kb.now()
    # Capture exact revision manifest at fork time so diff/promote works reliably even within the same second.
    rev_rows = base_kb.db.fetchall(
        "SELECT id, MAX(revision) AS rev FROM ol_entity_revision WHERE namespace = ? GROUP BY id",
        (base_kb.namespace,),
    )
    rev_by_eid = {str(r["id"]): int(r["rev"] or 1) for r in rev_rows}
    base_entities = {
        str(r["id"]): rev_by_eid.get(str(r["id"]), 1)
        for r in base_kb.db.fetchall(
            "SELECT id FROM ol_entity WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL",
            (base_kb.namespace,),
        )
    }
    base_relations = {
        str(r["id"]): int(r["revision"] or 1)
        for r in base_kb.db.fetchall(
            "SELECT id, revision FROM ol_relation WHERE namespace = ? AND is_current = 1",
            (base_kb.namespace,),
        )
    }
    base_preferences = [
        str(r["id"])
        for r in base_kb.db.fetchall(
            "SELECT id FROM ol_preference WHERE namespace = ? AND is_current = 1",
            (base_kb.namespace,),
        )
    ]
    base_decisions = [
        str(r["id"])
        for r in base_kb.db.fetchall(
            "SELECT id FROM ol_decision WHERE namespace = ?",
            (base_kb.namespace,),
        )
    ]
    base_comments = [
        str(r["id"])
        for r in base_kb.db.fetchall(
            "SELECT id FROM ol_comment WHERE namespace = ?",
            (base_kb.namespace,),
        )
    ]
    base_source_versions = [
        str(r["id"])
        for r in base_kb.db.fetchall(
            "SELECT id FROM ol_source_version WHERE namespace = ?",
            (base_kb.namespace,),
        )
    ]
    base_evidence = [
        str(r["id"])
        for r in base_kb.db.fetchall(
            "SELECT id FROM ol_evidence WHERE namespace = ?",
            (base_kb.namespace,),
        )
    ]
    branch_kb = _clone_open_kb(base_kb, dest)
    branch_kb.meta.set("branch:name", clean_name)
    branch_kb.meta.set("branch:slug", slug)
    branch_kb.meta.set("branch:base_time", base_time)
    branch_kb.meta.set(
        "branch:base_path",
        str(getattr(getattr(base_kb, "store", None), "path", "") or getattr(base_kb.db, "path", "")),
    )
    branch_kb.meta.set("branch:base_entities", base_entities)
    branch_kb.meta.set("branch:base_relations", base_relations)
    branch_kb.meta.set("branch:base_preferences", base_preferences)
    branch_kb.meta.set("branch:base_decisions", base_decisions)
    branch_kb.meta.set("branch:base_comments", base_comments)
    branch_kb.meta.set("branch:base_source_versions", base_source_versions)
    branch_kb.meta.set("branch:base_evidence", base_evidence)

    # Register branch ref on parent KB so `kb.branches.list()` and `kb.proposals` can discover it.
    ref_payload = {
        "name": clean_name,
        "slug": slug,
        "path": str(dest.resolve()),
        "created_at": base_time,
        "base_time": base_time,
        "created_by": created_by,
    }
    base_kb.meta.set(f"{_BRANCH_META_PREFIX}{slug}", ref_payload)
    if hasattr(base_kb, "_emit"):
        base_kb._emit("branch.created", target_id=clean_name, data=dict(ref_payload))
    return branch_kb


def _branch_ref_from_dict(data: dict[str, Any]) -> BranchRef:
    path_str = str(data.get("path") or "")
    return BranchRef(
        name=str(data.get("name") or ""),
        slug=str(data.get("slug") or _slug(str(data.get("name") or ""))),
        path=path_str,
        created_at=str(data.get("created_at") or ""),
        base_time=str(data.get("base_time") or ""),
        created_by=data.get("created_by"),
        exists=bool(path_str and Path(path_str).exists()),
    )


def _lookup_branch_ref(base_kb: Any, name_or_slug: str) -> BranchRef | None:
    raw = str(name_or_slug or "").strip()
    if not raw:
        return None
    direct = base_kb.meta.get(f"{_BRANCH_META_PREFIX}{_slug(raw)}")
    if isinstance(direct, dict):
        return _branch_ref_from_dict(direct)
    for item in base_kb.meta.list(prefix=_BRANCH_META_PREFIX).values():
        if isinstance(item, dict) and (item.get("name") == raw or item.get("slug") == raw):
            return _branch_ref_from_dict(item)
    return None


def _resolve_branch_kb(base_kb: Any, branch: Any) -> tuple[Any, bool]:
    if isinstance(branch, Branch):
        return branch.kb, False
    if isinstance(branch, BranchRef):
        branch = Path(branch.path)
    if isinstance(branch, (str, os.PathLike)):
        candidate = Path(branch)
        if not candidate.exists() and isinstance(branch, str):
            ref = _lookup_branch_ref(base_kb, branch)
            if ref is not None:
                candidate = Path(ref.path)
        if not candidate.exists():
            raise NotFoundError(f"branch not found: {branch}", code="branch_not_found")
        kb_cls = type(base_kb)
        opened = kb_cls(
            candidate,
            namespace=base_kb.namespace,
            config=getattr(base_kb, "tier_config", None),
            schema_mode=getattr(base_kb, "schema_mode", "warn"),
            clock=getattr(base_kb, "_clock", None),
            survivorship=getattr(base_kb, "survivorship", None),
        )
        return opened, True
    return branch, False


class Branch:
    """Fluent handle to a staging branch cloned from `base_kb` (`br.diff()`, `br.promote()`, `br.discard()`)."""

    def __init__(self, base_kb: Any, branch_kb: Any, *, name: str, path: Path) -> None:
        self._base_kb = base_kb
        self._kb = branch_kb
        self.name = name
        self.path = Path(path)
        self._closed = False

    @property
    def kb(self) -> Any:
        return self._kb

    def __enter__(self) -> Branch:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __getattr__(self, item: str) -> Any:
        return getattr(self._kb, item)

    def diff(self) -> BranchDiff:
        """Compute semantic diff and lock/conflict report against the parent KB."""
        return diff_branch(self._base_kb, self._kb)

    def promote(
        self,
        *,
        on_conflict: str = "raise",
        dry_run: bool = False,
        actor: str = "promote",
    ) -> PromoteResult:
        """Atomically promote this branch's delta into its parent KB while honoring pins and certifications."""
        return promote_branch(
            self._base_kb,
            self._kb,
            on_conflict=on_conflict,
            dry_run=dry_run,
            actor=actor,
        )

    def propose(
        self,
        *,
        title: str,
        description: str = "",
        author: str = "user",
        reviewers: list[str] | None = None,
        labels: list[str] | None = None,
    ) -> ChangeProposal:
        """Open a pull-request-style `ChangeProposal` on the parent KB for this branch."""
        return self._base_kb.proposals.open(
            self,
            title=title,
            description=description,
            author=author,
            reviewers=reviewers,
            labels=labels,
        )

    def close(self) -> None:
        """Close the staging SQLite connection without deleting the branch file."""
        if not self._closed:
            self._kb.close()
            self._closed = True

    def discard(self) -> None:
        """Close and delete this staging branch SQLite file (including WAL/SHM sidecars) and unregister it."""
        self.close()
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            if candidate.exists():
                candidate.unlink()
        slug = _slug(self.name)
        try:
            self._base_kb.meta.delete(f"{_BRANCH_META_PREFIX}{slug}")
            if hasattr(self._base_kb, "_emit"):
                self._base_kb._emit("branch.deleted", target_id=self.name, data={"name": self.name, "slug": slug})
        except Exception:
            pass


class _BranchResource:
    """Resource surface `kb.branches` for staging branch lifecycle (`create`, `list`, `get`, `open`, `diff`, `promote`, `delete`)."""

    def __init__(self, base_kb: Any) -> None:
        self._base_kb = base_kb

    def create(
        self,
        name: str,
        *,
        path: str | os.PathLike[str] | None = None,
        created_by: str | None = None,
    ) -> Branch:
        """Fork a new staging branch and return a fluent `Branch` handle."""
        branch_kb = create_branch(self._base_kb, name, path=path, created_by=created_by)
        branch_path = Path(str(getattr(getattr(branch_kb, "store", None), "path", "") or getattr(branch_kb.db, "path", "")))
        return Branch(self._base_kb, branch_kb, name=name, path=branch_path)

    def list(self, *, include_missing: bool = False) -> list[BranchRef]:
        """List registered staging branches tracked on this parent KB."""
        items = self._base_kb.meta.list(prefix=_BRANCH_META_PREFIX)
        refs: list[BranchRef] = []
        for val in items.values():
            if not isinstance(val, dict):
                continue
            ref = _branch_ref_from_dict(val)
            if include_missing or ref.exists:
                refs.append(ref)
        refs.sort(key=lambda r: (r.created_at, r.name), reverse=True)
        return refs

    def get(self, name: str) -> BranchRef | None:
        """Look up a registered staging branch by name or slug."""
        return _lookup_branch_ref(self._base_kb, name)

    def open(self, branch_or_path: str | os.PathLike[str]) -> Branch:
        """Re-open an existing staging branch by registered name/slug or SQLite file path."""
        ref = _lookup_branch_ref(self._base_kb, str(branch_or_path)) if isinstance(branch_or_path, str) and not Path(branch_or_path).exists() else None
        target_path = Path(ref.path) if ref is not None else Path(branch_or_path)
        branch_kb, _ = _resolve_branch_kb(self._base_kb, target_path)
        name = str(branch_kb.meta.get("branch:name") or (ref.name if ref is not None else target_path.stem))
        return Branch(self._base_kb, branch_kb, name=name, path=target_path)

    def delete(self, name: str, *, delete_file: bool = True) -> bool:
        """Unregister a staging branch and optionally delete its SQLite file (and WAL/SHM sidecars)."""
        ref = _lookup_branch_ref(self._base_kb, name)
        if ref is None:
            return False
        if delete_file and ref.path:
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(ref.path) + suffix)
                if candidate.exists():
                    candidate.unlink()
        removed = self._base_kb.meta.delete(f"{_BRANCH_META_PREFIX}{ref.slug}")
        if hasattr(self._base_kb, "_emit"):
            self._base_kb._emit("branch.deleted", target_id=ref.name, data={"name": ref.name, "slug": ref.slug})
        return bool(removed)

    def diff(self, branch: Branch | BranchRef | Any) -> BranchDiff:
        """Compute semantic diff and conflicts between `branch` and this KB."""
        return diff_branch(self._base_kb, branch)

    def promote(
        self,
        branch: Branch | BranchRef | Any,
        *,
        on_conflict: str = "raise",
        dry_run: bool = False,
        actor: str = "promote",
    ) -> PromoteResult:
        """Atomically promote `branch` into this KB while honoring pins and certifications."""
        return promote_branch(
            self._base_kb,
            branch,
            on_conflict=on_conflict,
            dry_run=dry_run,
            actor=actor,
        )


def _changed_fields_since_rev(kb: Any, entity_id: str, base_rev: int) -> dict[str, tuple[Any, Any]]:
    """Return `{field: (before_val, after_val)}` for an entity modified after `base_rev`."""
    current = kb.entities.get(entity_id)
    if current is None or int(getattr(current, "revision", 1) or 1) <= base_rev:
        return {}
    versions = kb.entities.versions(entity_id)
    before_props: dict[str, Any] = {}
    for ver in versions:
        if int(getattr(ver, "revision", 0) or 0) <= base_rev:
            before_props = dict(ver.props)
    changed: dict[str, tuple[Any, Any]] = {}
    all_keys = set(before_props.keys()) | set(current.props.keys())
    for k in sorted(all_keys):
        old_v = before_props.get(k)
        new_v = current.props.get(k)
        if old_v != new_v:
            changed[k] = (old_v, new_v)
    return changed


def diff_branch(base_kb: Any, branch: Any) -> BranchDiff:
    """Compare a staging branch against `base_kb` since fork time and detect lock & concurrent-edit conflicts."""
    branch_kb, should_close = _resolve_branch_kb(base_kb, branch)
    try:
        branch_name = str(
            branch_kb.meta.get("branch:name")
            or Path(str(getattr(getattr(branch_kb, "store", None), "path", "branch"))).stem
        )
        base_time = str(branch_kb.meta.get("branch:base_time") or "1970-01-01T00:00:00Z")
        base_entities: dict[str, int] = dict(branch_kb.meta.get("branch:base_entities") or {})
        base_relations: dict[str, int] = dict(branch_kb.meta.get("branch:base_relations") or {})
        base_preferences: set[str] = set(branch_kb.meta.get("branch:base_preferences") or [])
        base_decisions: set[str] = set(branch_kb.meta.get("branch:base_decisions") or [])
        base_comments: set[str] = set(branch_kb.meta.get("branch:base_comments") or [])

        branch_rev_rows = branch_kb.db.fetchall(
            "SELECT id, MAX(revision) AS rev FROM ol_entity_revision WHERE namespace = ? GROUP BY id",
            (branch_kb.namespace,),
        )
        branch_rev_by_eid = {str(r["id"]): int(r["rev"] or 1) for r in branch_rev_rows}
        branch_ent_rows = branch_kb.db.fetchall(
            """
            SELECT id
            FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
            ORDER BY id
            """,
            (branch_kb.namespace,),
        )
        entities_created: list[str] = []
        entities_revised: dict[str, list[str]] = {}
        conflicts: list[BranchConflict] = []

        for row in branch_ent_rows:
            eid = str(row["id"])
            branch_rev = branch_rev_by_eid.get(eid, 1)
            fork_rev = base_entities.get(eid)
            base_ent = base_kb.entities.get(eid)
            if fork_rev is None:
                if base_ent is None:
                    entities_created.append(eid)
                continue

            if branch_rev <= fork_rev:
                continue

            branch_changes = _changed_fields_since_rev(branch_kb, eid, fork_rev)
            if not branch_changes:
                continue
            entities_revised[eid] = sorted(branch_changes.keys())

            if base_ent is None:
                continue
            base_changes = _changed_fields_since_rev(base_kb, eid, fork_rev)
            base_pins = base_ent.pinned_props

            for field_name, (_old_val, branch_val) in branch_changes.items():
                base_val = base_ent.props.get(field_name)
                if field_name in base_pins and branch_val != base_val:
                    pin_info = base_pins[field_name]
                    locked_by = pin_info.get("pinned_by") if isinstance(pin_info, dict) else str(pin_info)
                    conflicts.append(
                        BranchConflict(
                            kind="pinned_field",
                            target_id=eid,
                            field=field_name,
                            base_value=base_val,
                            branch_value=branch_val,
                            locked_by=locked_by,
                            message=f"{eid}.{field_name} is pinned by {locked_by} on base",
                        )
                    )
                elif field_name in base_changes and branch_val != base_val:
                    conflicts.append(
                        BranchConflict(
                            kind="concurrent_entity_edit",
                            target_id=eid,
                            field=field_name,
                            base_value=base_val,
                            branch_value=branch_val,
                            message=f"{eid}.{field_name} was modified on both base and branch '{branch_name}'",
                        )
                    )

        # Relations created or retired on branch since fork
        branch_current_rels = {
            str(r["id"]): int(r["revision"] or 1)
            for r in branch_kb.db.fetchall(
                "SELECT id, revision FROM ol_relation WHERE namespace = ? AND is_current = 1 ORDER BY id",
                (branch_kb.namespace,),
            )
        }
        relations_created: list[str] = [
            rid
            for rid in sorted(branch_current_rels.keys())
            if rid not in base_relations and base_kb.relations.get(rid) is None
        ]

        relations_retired: list[str] = []
        for rid in sorted(base_relations.keys()):
            if rid in branch_current_rels:
                continue
            base_rel = base_kb.relations.get(rid)
            if base_rel is not None:
                relations_retired.append(rid)
                if base_rel.certified_by:
                    conflicts.append(
                        BranchConflict(
                            kind="certified_relation",
                            target_id=rid,
                            locked_by=base_rel.certified_by,
                            message=f"relation {rid} is certified by {base_rel.certified_by} on base",
                        )
                    )

        # Preferences, decisions, comments added on branch since fork
        pref_rows = branch_kb.db.fetchall(
            "SELECT id FROM ol_preference WHERE namespace = ? AND is_current = 1 ORDER BY id",
            (branch_kb.namespace,),
        )
        preferences_created = [
            str(r["id"])
            for r in pref_rows
            if str(r["id"]) not in base_preferences
            and base_kb.db.fetchone(
                "SELECT 1 FROM ol_preference WHERE namespace = ? AND id = ? AND is_current = 1",
                (base_kb.namespace, r["id"]),
            )
            is None
        ]

        dec_rows = branch_kb.db.fetchall(
            "SELECT id FROM ol_decision WHERE namespace = ? ORDER BY id",
            (branch_kb.namespace,),
        )
        decisions_created = [
            str(r["id"])
            for r in dec_rows
            if str(r["id"]) not in base_decisions
            and base_kb.db.fetchone(
                "SELECT 1 FROM ol_decision WHERE namespace = ? AND id = ?",
                (base_kb.namespace, r["id"]),
            )
            is None
        ]

        com_rows = branch_kb.db.fetchall(
            "SELECT id FROM ol_comment WHERE namespace = ? ORDER BY id",
            (branch_kb.namespace,),
        )
        comments_created = [
            str(r["id"])
            for r in com_rows
            if str(r["id"]) not in base_comments
            and base_kb.db.fetchone(
                "SELECT 1 FROM ol_comment WHERE namespace = ? AND id = ?",
                (base_kb.namespace, r["id"]),
            )
            is None
        ]

        return BranchDiff(
            branch_name=branch_name,
            base_time=base_time,
            entities_created=entities_created,
            entities_revised=entities_revised,
            relations_created=relations_created,
            relations_retired=relations_retired,
            preferences_created=preferences_created,
            decisions_created=decisions_created,
            comments_created=comments_created,
            conflicts=conflicts,
        )
    finally:
        if should_close:
            branch_kb.close()


def promote_branch(
    base_kb: Any,
    branch: Any,
    *,
    on_conflict: str = "raise",
    dry_run: bool = False,
    actor: str | None = None,
) -> PromoteResult:
    """Semantically merge a staging branch's delta onto `base_kb`, honoring `pin`/`certify` locks."""
    if on_conflict not in _CONFLICT_POLICIES:
        raise ValidationError(
            f"on_conflict must be one of {sorted(_CONFLICT_POLICIES)}",
            code="invalid_policy",
            field="on_conflict",
        )

    branch_kb, should_close = _resolve_branch_kb(base_kb, branch)
    try:
        plan = diff_branch(base_kb, branch_kb)
        lock_conflicts = [c for c in plan.conflicts if c.kind in {"pinned_field", "certified_relation"}]
        edit_conflicts = [c for c in plan.conflicts if c.kind == "concurrent_entity_edit"]

        if on_conflict == "raise" and plan.conflicts:
            summary = "; ".join(c.message for c in plan.conflicts[:5])
            raise ConflictError(
                f"cannot promote branch '{plan.branch_name}': {len(plan.conflicts)} conflict(s): {summary}",
                code="branch_conflict",
            )
        if on_conflict == "respect_locks" and edit_conflicts:
            summary = "; ".join(c.message for c in edit_conflicts[:5])
            raise ConflictError(
                f"cannot promote branch '{plan.branch_name}': {len(edit_conflicts)} concurrent edit conflict(s): {summary}",
                code="branch_conflict",
            )

        skipped_fields_by_ent: dict[str, set[str]] = {}
        skipped_rels: set[str] = set()
        for c in lock_conflicts:
            if c.kind == "pinned_field" and c.field:
                skipped_fields_by_ent.setdefault(c.target_id, set()).add(c.field)
            elif c.kind == "certified_relation":
                skipped_rels.add(c.target_id)
        if on_conflict == "prefer_main":
            for c in edit_conflicts:
                if c.field:
                    skipped_fields_by_ent.setdefault(c.target_id, set()).add(c.field)

        # Compute exact counts for both dry-run and real apply.
        ent_updates_to_apply: list[tuple[str, dict[str, Any]]] = []
        for eid, fields in plan.entities_revised.items():
            branch_ent = branch_kb.entities.get(eid)
            if branch_ent is None:
                continue
            skip_f = skipped_fields_by_ent.get(eid, set())
            patch = {f: branch_ent.props[f] for f in fields if f not in skip_f and f in branch_ent.props}
            if patch:
                ent_updates_to_apply.append((eid, patch))

        rels_to_retire = [rid for rid in plan.relations_retired if rid not in skipped_rels]
        source_tag = f"branch:{plan.branch_name}"
        cp_name = f"promoted:{plan.branch_name}"

        result = PromoteResult(
            branch_name=plan.branch_name,
            dry_run=bool(dry_run),
            applied=not bool(dry_run),
            on_conflict=on_conflict,
            entities_created=len(plan.entities_created),
            entities_updated=len(ent_updates_to_apply),
            relations_created=len(plan.relations_created),
            relations_retired=len(rels_to_retire),
            preferences_created=len(plan.preferences_created),
            decisions_created=len(plan.decisions_created),
            comments_created=len(plan.comments_created),
            skipped_locks=lock_conflicts,
            skipped_conflicts=edit_conflicts if on_conflict == "prefer_main" else [],
            checkpoint=None if dry_run else cp_name,
        )
        if dry_run:
            return result

        with base_kb.batch():
            # 1. Create new entities
            for eid in plan.entities_created:
                ent = branch_kb.entities.get(eid)
                if ent is None:
                    continue
                created = base_kb.entities.create(
                    ent.name,
                    ent.type,
                    id=ent.id,
                    domain=ent.domain,
                    aliases=list(ent.aliases),
                    props=dict(ent.props),
                    external_ids=dict(ent.external_ids),
                    source=source_tag,
                )
                if ent.pinned_props:
                    for field_name, meta in ent.pinned_props.items():
                        by_actor = meta.get("pinned_by") if isinstance(meta, dict) else (actor or source_tag)
                        base_kb.entities.pin(created.id, [field_name], by=str(by_actor or source_tag))

            # 2. Update revised entities (only unlocked / non-conflicting fields)
            for eid, patch in ent_updates_to_apply:
                base_kb.entities.update(eid, props=patch, source=source_tag)

            # 3. Create new relations
            for rid in plan.relations_created:
                rel = branch_kb.relations.get(rid)
                if rel is None:
                    continue
                created_rel = base_kb.relations.create(
                    rel.from_entity,
                    rel.type,
                    rel.to_entity,
                    props=dict(rel.props),
                    event_time=rel.event_time,
                    confidence=rel.confidence,
                    id=rel.id,
                )
                if rel.certified_by:
                    base_kb.relations.certify(created_rel.id, by=rel.certified_by)

            # 4. Retire relations deleted on branch (skipping certified locks)
            for rid in rels_to_retire:
                if base_kb.relations.get(rid) is not None:
                    base_kb.relations.delete(rid)

            # 5. Replay preferences, decisions, comments
            for pid in plan.preferences_created:
                row = branch_kb.db.fetchone(
                    "SELECT * FROM ol_preference WHERE namespace = ? AND id = ? AND is_current = 1",
                    (branch_kb.namespace, pid),
                )
                if row is not None:
                    base_kb.preferences.create(
                        row["subject_id"],
                        row["key"],
                        row["value"],
                        stance=row["stance"],
                        strength=row["strength"],
                        about_entity=row["about_id"],
                        event_time=row["event_time"],
                    )

            for did in plan.decisions_created:
                row = branch_kb.db.fetchone(
                    "SELECT * FROM ol_decision WHERE namespace = ? AND id = ?",
                    (branch_kb.namespace, did),
                )
                if row is not None:
                    base_kb.decisions.create(
                        row["title"],
                        actor=row["actor_id"],
                        rationale=row["rationale"],
                        summary=row["summary"],
                        status=row["status"],
                        event_time=row["event_time"],
                    )

            for cid in plan.comments_created:
                row = branch_kb.db.fetchone(
                    "SELECT * FROM ol_comment WHERE namespace = ? AND id = ?",
                    (branch_kb.namespace, cid),
                )
                if row is not None:
                    base_kb.comments.add(
                        row["entity_id"],
                        row["body"],
                        by=row["by_id"] or actor or source_tag,
                    )

            # 6. Carry over newly created media blobs, sources, source versions, chunks, and evidence
            base_sv_ids = set(branch_kb.meta.get("branch:base_source_versions") or [])
            branch_svs = branch_kb.db.fetchall(
                "SELECT * FROM ol_source_version WHERE namespace = ?",
                (branch_kb.namespace,),
            )
            new_svs = [r for r in branch_svs if str(r["id"]) not in base_sv_ids]
            if new_svs:
                # Copy any referenced SQLite media blobs first
                for blob in branch_kb.db.fetchall(
                    "SELECT * FROM ol_media_blob WHERE namespace = ?",
                    (branch_kb.namespace,),
                ):
                    base_kb.db.execute(
                        """
                        INSERT OR IGNORE INTO ol_media_blob
                            (namespace, sha256, encoding, size_bytes, stored_bytes, data, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            base_kb.namespace,
                            blob["sha256"],
                            blob["encoding"],
                            blob["size_bytes"],
                            blob["stored_bytes"],
                            blob["data"],
                            blob["created_at"],
                        ),
                    )
                seen_src_ids: set[str] = set()
                for sv in new_svs:
                    src_id = str(sv["source_id"])
                    if src_id not in seen_src_ids:
                        seen_src_ids.add(src_id)
                        src_row = branch_kb.db.fetchone(
                            "SELECT * FROM ol_source WHERE namespace = ? AND source_id = ?",
                            (branch_kb.namespace, src_id),
                        )
                        base_kb.db.execute(
                            "INSERT OR IGNORE INTO ol_source (namespace, source_id, created_at) VALUES (?, ?, ?)",
                            (
                                base_kb.namespace,
                                src_id,
                                str(src_row["created_at"] if src_row else sv["created_at"]),
                            ),
                        )
                    base_kb.db.execute(
                        """
                        INSERT OR IGNORE INTO ol_source_version
                            (namespace, id, source_id, text, search_text, content_hash, event_time, metadata, created_at, replaced_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            base_kb.namespace,
                            sv["id"],
                            sv["source_id"],
                            sv["text"],
                            sv["search_text"],
                            sv["content_hash"],
                            sv["event_time"],
                            sv["metadata"],
                            sv["created_at"],
                            sv["replaced_at"],
                        ),
                    )
                    chunks = branch_kb.db.fetchall(
                        "SELECT * FROM ol_chunk WHERE namespace = ? AND version_id = ?",
                        (branch_kb.namespace, sv["id"]),
                    )
                    for ch in chunks:
                        existing_ch = base_kb.db.fetchone(
                            "SELECT 1 FROM ol_chunk WHERE namespace = ? AND id = ?",
                            (base_kb.namespace, ch["id"]),
                        )
                        if existing_ch is None:
                            base_kb.db.execute(
                                """
                                INSERT INTO ol_chunk (namespace, id, version_id, source_id, ordinal, text, search_text)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    base_kb.namespace,
                                    ch["id"],
                                    ch["version_id"],
                                    ch["source_id"],
                                    ch["ordinal"],
                                    ch["text"],
                                    ch["search_text"],
                                ),
                            )
                            base_kb.db.execute(
                                "INSERT INTO ol_chunk_fts (chunk_id, namespace, body) VALUES (?, ?, ?)",
                                (ch["id"], base_kb.namespace, ch["search_text"] or ch["text"]),
                            )

            base_ev_ids = set(branch_kb.meta.get("branch:base_evidence") or [])
            for ev in branch_kb.db.fetchall(
                "SELECT * FROM ol_evidence WHERE namespace = ?",
                (branch_kb.namespace,),
            ):
                if str(ev["id"]) in base_ev_ids:
                    continue
                base_kb.db.execute(
                    """
                    INSERT OR IGNORE INTO ol_evidence
                        (namespace, id, target_kind, target_id, source_id, version_id, chunk_id, quote, confidence, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        base_kb.namespace,
                        ev["id"],
                        ev["target_kind"],
                        ev["target_id"],
                        ev["source_id"],
                        ev["version_id"],
                        ev["chunk_id"],
                        ev["quote"],
                        ev["confidence"],
                        ev["created_at"],
                    ),
                )

            base_kb._write_audit(
                stage="promote",
                target_id=plan.branch_name,
                tier_used="light",
                model=None,
                verdict="promoted",
                reason=f"promoted branch '{plan.branch_name}' by {actor or 'caller'}",
                meta=plain(result),
            )

        base_kb.checkpoint(cp_name)
        return result
    finally:
        if should_close:
            branch_kb.close()


def _citations_for_target(kb: Any, target_kind: str, target_id: str) -> list[dict[str, Any]]:
    rows = kb.db.fetchall(
        """
        SELECT source_id, chunk_id, quote, confidence, created_at
        FROM ol_evidence
        WHERE namespace = ? AND target_kind = ? AND target_id = ?
        ORDER BY created_at DESC
        LIMIT 10
        """,
        (kb.namespace, target_kind, target_id),
    )
    return [
        {
            "source_id": str(r["source_id"]),
            "chunk_id": r["chunk_id"],
            "quote": r["quote"],
            "confidence": float(r["confidence"] if r["confidence"] is not None else 1.0),
        }
        for r in rows
    ]


def detailed_branch_diff(base_kb: Any, branch: Any) -> dict[str, Any]:
    """Return a rich UI/review-friendly diff payload with field before/after values, locks, and citations."""
    branch_kb, should_close = _resolve_branch_kb(base_kb, branch)
    try:
        plan = diff_branch(base_kb, branch_kb)
        base_entities_meta = branch_kb.meta.get("branch:base_entities") or {}
        conflict_by_ent_field: dict[tuple[str, str], BranchConflict] = {}
        conflict_by_rel: dict[str, BranchConflict] = {}
        for c in plan.conflicts:
            if c.kind in {"pinned_field", "concurrent_entity_edit"} and c.field:
                conflict_by_ent_field[(c.target_id, c.field)] = c
            elif c.kind == "certified_relation":
                conflict_by_rel[c.target_id] = c

        entities_created: list[dict[str, Any]] = []
        for eid in plan.entities_created:
            ent = branch_kb.entities.get(eid)
            if ent is None:
                continue
            entities_created.append(
                {
                    "id": ent.id,
                    "type": ent.type,
                    "name": ent.name,
                    "domain": ent.domain,
                    "props": dict(ent.props),
                    "citations": _citations_for_target(branch_kb, "entity", ent.id),
                }
            )

        entities_revised: list[dict[str, Any]] = []
        for eid, fields in plan.entities_revised.items():
            branch_ent = branch_kb.entities.get(eid)
            base_ent = base_kb.entities.get(eid)
            if branch_ent is None:
                continue
            base_rev = int(base_entities_meta.get(eid, 1))
            field_deltas = _changed_fields_since_rev(branch_kb, eid, base_rev)
            changes: list[dict[str, Any]] = []
            for f in fields:
                old_v, new_v = field_deltas.get(f, (base_ent.props.get(f) if base_ent else None, branch_ent.props.get(f)))
                base_val = base_ent.props.get(f) if base_ent else old_v
                c = conflict_by_ent_field.get((eid, f))
                pin_meta = (base_ent.pinned_props or {}).get(f) if base_ent else None
                changes.append(
                    {
                        "field": f,
                        "before": base_val,
                        "after": new_v,
                        "pinned_by": pin_meta.get("pinned_by") if isinstance(pin_meta, dict) else None,
                        "conflict": plain(c) if c is not None else None,
                    }
                )
            entities_revised.append(
                {
                    "id": eid,
                    "type": branch_ent.type,
                    "name": branch_ent.name,
                    "changes": changes,
                    "citations": _citations_for_target(branch_kb, "entity", eid),
                }
            )

        def _ent_name(kb_obj: Any, eid: str) -> str:
            e = kb_obj.entities.get(eid)
            return e.name if e is not None else eid

        relations_created: list[dict[str, Any]] = []
        for rid in plan.relations_created:
            rel = branch_kb.relations.get(rid)
            if rel is None:
                continue
            relations_created.append(
                {
                    "id": rel.id,
                    "type": rel.type,
                    "from_id": rel.from_entity,
                    "from_name": _ent_name(branch_kb, rel.from_entity),
                    "to_id": rel.to_entity,
                    "to_name": _ent_name(branch_kb, rel.to_entity),
                    "event_time": rel.event_time,
                    "props": dict(rel.props),
                    "confidence": rel.confidence,
                    "citations": _citations_for_target(branch_kb, "relation", rel.id),
                }
            )

        relations_retired: list[dict[str, Any]] = []
        for rid in plan.relations_retired:
            rel = base_kb.relations.get(rid)
            if rel is None:
                continue
            c = conflict_by_rel.get(rid)
            relations_retired.append(
                {
                    "id": rel.id,
                    "type": rel.type,
                    "from_id": rel.from_entity,
                    "from_name": _ent_name(base_kb, rel.from_entity),
                    "to_id": rel.to_entity,
                    "to_name": _ent_name(base_kb, rel.to_entity),
                    "certified_by": rel.certified_by,
                    "conflict": plain(c) if c is not None else None,
                }
            )

        base_sv_ids = set(branch_kb.meta.get("branch:base_source_versions") or [])
        media_added: list[dict[str, Any]] = []
        for sv in branch_kb.db.fetchall(
            "SELECT id, source_id, metadata, created_at FROM ol_source_version WHERE namespace = ? AND replaced_at IS NULL",
            (branch_kb.namespace,),
        ):
            if str(sv["id"]) in base_sv_ids:
                continue
            media_added.append(
                {
                    "source_id": str(sv["source_id"]),
                    "version_id": str(sv["id"]),
                    "created_at": str(sv["created_at"]),
                }
            )

        lock_count = sum(1 for c in plan.conflicts if c.kind in {"pinned_field", "certified_relation"})
        return {
            "branch_name": plan.branch_name,
            "base_time": plan.base_time,
            "entities_created": entities_created,
            "entities_revised": entities_revised,
            "relations_created": relations_created,
            "relations_retired": relations_retired,
            "media_added": media_added,
            "preferences_created": list(plan.preferences_created),
            "decisions_created": list(plan.decisions_created),
            "comments_created": list(plan.comments_created),
            "conflicts": [plain(c) for c in plan.conflicts],
            "summary": {
                "entities_created": len(entities_created),
                "entities_revised": len(entities_revised),
                "relations_created": len(relations_created),
                "relations_retired": len(relations_retired),
                "media_added": len(media_added),
                "conflicts": len(plan.conflicts),
                "lock_conflicts": lock_count,
            },
        }
    finally:
        if should_close:
            branch_kb.close()


def _normalize_proposal_id(proposal_id: str | int) -> str:
    if isinstance(proposal_id, int):
        return f"pr:{proposal_id}"
    raw = str(proposal_id or "").strip()
    if raw.isdigit():
        return f"pr:{int(raw)}"
    return raw


def _proposal_from_dict(data: dict[str, Any]) -> ChangeProposal:
    reviews_raw = data.get("reviews") or []
    reviews: list[ProposalReview] = []
    for item in reviews_raw:
        if not isinstance(item, dict):
            continue
        reviews.append(
            ProposalReview(
                id=str(item.get("id") or ""),
                proposal_id=str(item.get("proposal_id") or data.get("id") or ""),
                verdict=str(item.get("verdict") or "comment"),
                body=str(item.get("body") or ""),
                by=str(item.get("by") or "reviewer"),
                created_at=str(item.get("created_at") or ""),
                target_id=item.get("target_id"),
                field=item.get("field"),
            )
        )
    return ChangeProposal(
        id=str(data.get("id") or ""),
        number=int(data.get("number") or 0),
        title=str(data.get("title") or ""),
        description=str(data.get("description") or ""),
        branch_name=str(data.get("branch_name") or ""),
        branch_path=str(data.get("branch_path") or ""),
        status=str(data.get("status") or "open"),
        author=str(data.get("author") or "user"),
        created_at=str(data.get("created_at") or ""),
        updated_at=str(data.get("updated_at") or ""),
        reviewers=list(data.get("reviewers") or []),
        labels=list(data.get("labels") or []),
        reviews=reviews,
        last_check=data.get("last_check"),
        merged_at=data.get("merged_at"),
        merged_by=data.get("merged_by"),
        merge_checkpoint=data.get("merge_checkpoint"),
        merge_result=data.get("merge_result"),
        merged_diff=data.get("merged_diff"),
        closed_at=data.get("closed_at"),
        closed_by=data.get("closed_by"),
    )


def _proposal_to_dict(pr: ChangeProposal) -> dict[str, Any]:
    return {
        "id": pr.id,
        "number": pr.number,
        "title": pr.title,
        "description": pr.description,
        "branch_name": pr.branch_name,
        "branch_path": pr.branch_path,
        "status": pr.status,
        "author": pr.author,
        "created_at": pr.created_at,
        "updated_at": pr.updated_at,
        "reviewers": list(pr.reviewers),
        "labels": list(pr.labels),
        "reviews": [plain(r) for r in pr.reviews],
        "last_check": pr.last_check,
        "merged_at": pr.merged_at,
        "merged_by": pr.merged_by,
        "merge_checkpoint": pr.merge_checkpoint,
        "merge_result": pr.merge_result,
        "merged_diff": pr.merged_diff,
        "closed_at": pr.closed_at,
        "closed_by": pr.closed_by,
    }


class _ProposalResource:
    """Pull-request-style change proposal workflow (`open`, `list`, `get`, `diff`, `detailed_diff`, `check`, `review`, `merge`, `close`)."""

    def __init__(self, base_kb: Any) -> None:
        self._base_kb = base_kb

    def _save(self, pr: ChangeProposal) -> None:
        self._base_kb.meta.set(f"{_PROPOSAL_META_PREFIX}{pr.id}", _proposal_to_dict(pr))

    def _require(self, proposal_id: str | int) -> ChangeProposal:
        pr = self.get(proposal_id)
        if pr is None:
            raise NotFoundError(f"proposal not found: {proposal_id}", code="proposal_not_found")
        return pr

    def open(
        self,
        branch: Branch | BranchRef | str | os.PathLike[str],
        *,
        title: str,
        description: str = "",
        author: str = "user",
        reviewers: list[str] | None = None,
        labels: list[str] | None = None,
    ) -> ChangeProposal:
        """Open a new pull-request-style `ChangeProposal` targeting `main` from a staging branch."""
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValidationError("proposal title is required", code="invalid_title", field="title")

        if isinstance(branch, Branch):
            branch_name = branch.name
            branch_path = str(branch.path.resolve())
        elif isinstance(branch, BranchRef):
            branch_name = branch.name
            branch_path = str(Path(branch.path).resolve())
        else:
            ref = _lookup_branch_ref(self._base_kb, str(branch)) if isinstance(branch, str) and not Path(branch).exists() else None
            if ref is not None:
                branch_name = ref.name
                branch_path = str(Path(ref.path).resolve())
            else:
                p = Path(branch)
                if not p.exists():
                    raise NotFoundError(f"branch not found: {branch}", code="branch_not_found")
                bkb, should_close = _resolve_branch_kb(self._base_kb, p)
                try:
                    branch_name = str(bkb.meta.get("branch:name") or p.stem)
                finally:
                    if should_close:
                        bkb.close()
                branch_path = str(p.resolve())

        for existing in self.list(status="open"):
            if existing.branch_name == branch_name:
                raise ConflictError(
                    f"an open proposal ({existing.id}) already exists for branch '{branch_name}'",
                    code="proposal_exists",
                )

        seq = int(self._base_kb.meta.get(_PROPOSAL_SEQ_KEY) or 0) + 1
        now = self._base_kb.now()
        pr = ChangeProposal(
            id=f"pr:{seq}",
            number=seq,
            title=clean_title,
            description=str(description or "").strip(),
            branch_name=branch_name,
            branch_path=branch_path,
            status="open",
            author=str(author or "user").strip() or "user",
            created_at=now,
            updated_at=now,
            reviewers=[str(r).strip() for r in (reviewers or []) if str(r).strip()],
            labels=[str(lb).strip() for lb in (labels or []) if str(lb).strip()],
        )
        self._base_kb.meta.set(_PROPOSAL_SEQ_KEY, seq)
        self._save(pr)
        self._base_kb._write_audit(
            stage="proposal",
            target_id=pr.id,
            tier_used="light",
            model=None,
            verdict="opened",
            reason=f"opened {pr.id} '{pr.title}' from branch '{pr.branch_name}' by {pr.author}",
            meta={"branch_name": pr.branch_name, "author": pr.author, "labels": pr.labels},
        )
        if hasattr(self._base_kb, "_emit"):
            self._base_kb._emit(
                "proposal.opened",
                target_id=pr.id,
                data={"id": pr.id, "number": pr.number, "title": pr.title, "branch_name": pr.branch_name, "author": pr.author},
            )
        return pr

    def get(self, proposal_id: str | int) -> ChangeProposal | None:
        """Fetch a `ChangeProposal` by ID (`'pr:1'`) or integer number (`1`)."""
        pid = _normalize_proposal_id(proposal_id)
        raw = self._base_kb.meta.get(f"{_PROPOSAL_META_PREFIX}{pid}")
        if not isinstance(raw, dict):
            return None
        return _proposal_from_dict(raw)

    def list(
        self,
        *,
        status: str | None = None,
        author: str | None = None,
        label: str | None = None,
        limit: int = 100,
    ) -> list[ChangeProposal]:
        """List proposals newest-first, optionally filtered by `status`, `author`, or `label`."""
        if status is not None and status not in _PROPOSAL_STATUSES:
            raise ValidationError(
                f"status must be one of {sorted(_PROPOSAL_STATUSES)}",
                code="invalid_status",
                field="status",
            )
        rows = self._base_kb.meta.list(prefix=_PROPOSAL_META_PREFIX)
        out: list[ChangeProposal] = []
        for val in rows.values():
            if not isinstance(val, dict):
                continue
            pr = _proposal_from_dict(val)
            if status is not None and pr.status != status:
                continue
            if author is not None and pr.author != author:
                continue
            if label is not None and label not in pr.labels:
                continue
            out.append(pr)
        out.sort(key=lambda p: p.number, reverse=True)
        return out[: max(0, int(limit))]

    def diff(self, proposal_id: str | int, *, detailed: bool = False) -> BranchDiff | dict[str, Any]:
        """Compute the semantic diff for a proposal (`BranchDiff`, or structured dict when `detailed=True`)."""
        if detailed:
            return self.detailed_diff(proposal_id)
        pr = self._require(proposal_id)
        return diff_branch(self._base_kb, Path(pr.branch_path))

    def detailed_diff(self, proposal_id: str | int) -> dict[str, Any]:
        """Return a structured diff (before/after field deltas, locks, citations) for UI or review."""
        pr = self._require(proposal_id)
        if pr.status == "merged" and pr.merged_diff is not None and not Path(pr.branch_path).exists():
            return dict(pr.merged_diff)
        if not Path(pr.branch_path).exists():
            if pr.merged_diff is not None:
                return dict(pr.merged_diff)
            return {
                "branch_name": pr.branch_name,
                "base_time": pr.created_at,
                "entities_created": [],
                "entities_revised": [],
                "relations_created": [],
                "relations_retired": [],
                "media_added": [],
                "preferences_created": [],
                "decisions_created": [],
                "comments_created": [],
                "conflicts": [],
                "summary": {
                    "entities_created": 0,
                    "entities_revised": 0,
                    "relations_created": 0,
                    "relations_retired": 0,
                    "media_added": 0,
                    "conflicts": 0,
                    "lock_conflicts": 0,
                },
                "branch_missing": True,
            }
        return detailed_branch_diff(self._base_kb, Path(pr.branch_path))

    def check(
        self,
        proposal_id: str | int,
        *,
        fail_on_lint_error: bool = True,
        fail_on_locks: bool = False,
    ) -> ProposalCheckReport:
        """Run passive CI checks (`schema.lint`, `readiness`, lock & concurrent-edit checks) on a proposal branch."""
        pr = self._require(proposal_id)
        branch_kb, should_close = _resolve_branch_kb(self._base_kb, Path(pr.branch_path))
        try:
            plan = diff_branch(self._base_kb, branch_kb)
            checks: list[ProposalCheck] = []

            # 1. Schema lint
            lints = branch_kb.schema.lint()
            lint_errors = [l for l in lints if getattr(l, "severity", "") == "error"]
            lint_warns = [l for l in lints if getattr(l, "severity", "") != "error"]
            if lint_errors:
                lint_status = "fail" if fail_on_lint_error else "warn"
                lint_summary = f"{len(lint_errors)} schema error(s), {len(lint_warns)} warning(s)"
            elif lint_warns:
                lint_status = "warn"
                lint_summary = f"{len(lint_warns)} schema warning(s)"
            else:
                lint_status = "pass"
                lint_summary = "No schema lint issues"
            checks.append(
                ProposalCheck(
                    name="schema_lint",
                    status=lint_status,
                    summary=lint_summary,
                    details={"errors": len(lint_errors), "warnings": len(lint_warns), "items": [plain(l) for l in lints[:20]]},
                )
            )

            # 2. Readiness
            readiness = branch_kb.readiness()
            r_issues = list(getattr(readiness, "issues", []) or [])
            r_errors = [i for i in r_issues if getattr(i, "severity", "") == "error"]
            checks.append(
                ProposalCheck(
                    name="readiness",
                    status="warn" if (r_issues or r_errors) else "pass",
                    summary=f"{len(r_issues)} readiness finding(s)" if r_issues else "Branch readiness checks passed",
                    details={"counts": dict(getattr(readiness, "counts", {}) or {}), "issues": [plain(i) for i in r_issues[:20]]},
                )
            )

            # 3. Human truth lock conflicts (pinned fields / certified relations)
            lock_conflicts = [c for c in plan.conflicts if c.kind in {"pinned_field", "certified_relation"}]
            if lock_conflicts:
                lock_status = "fail" if fail_on_locks else "warn"
                lock_summary = f"{len(lock_conflicts)} protected lock conflict(s) (safe with on_conflict='respect_locks')"
            else:
                lock_status = "pass"
                lock_summary = "No pinned-field or certified-relation conflicts"
            checks.append(
                ProposalCheck(
                    name="lock_conflicts",
                    status=lock_status,
                    summary=lock_summary,
                    details={"count": len(lock_conflicts), "conflicts": [plain(c) for c in lock_conflicts]},
                )
            )

            # 4. Concurrent edits on main since fork
            edit_conflicts = [c for c in plan.conflicts if c.kind == "concurrent_entity_edit"]
            checks.append(
                ProposalCheck(
                    name="concurrent_edits",
                    status="warn" if edit_conflicts else "pass",
                    summary=f"{len(edit_conflicts)} concurrent edit(s) on main since fork" if edit_conflicts else "Clean merge against main (no concurrent edits)",
                    details={"count": len(edit_conflicts), "conflicts": [plain(c) for c in edit_conflicts]},
                )
            )

            passed = all(c.status != "fail" for c in checks)
            checked_at = self._base_kb.now()
            report = ProposalCheckReport(
                proposal_id=pr.id,
                branch_name=pr.branch_name,
                passed=passed,
                checked_at=checked_at,
                checks=checks,
                diff=plan,
            )
            pr.last_check = {
                "passed": passed,
                "checked_at": checked_at,
                "checks": [plain(c) for c in checks],
            }
            pr.updated_at = checked_at
            self._save(pr)
            if hasattr(self._base_kb, "_emit"):
                self._base_kb._emit(
                    "proposal.checked",
                    target_id=pr.id,
                    data={"id": pr.id, "passed": passed, "checks": len(checks)},
                )
            return report
        finally:
            if should_close:
                branch_kb.close()

    def review(
        self,
        proposal_id: str | int,
        *,
        verdict: str = "comment",
        body: str = "",
        by: str | None = None,
        actor: str | None = None,
        target_id: str | None = None,
        field: str | None = None,
    ) -> ProposalReview:
        """Attach an approval, change-request, or inline entity/field comment to a proposal."""
        if verdict not in _REVIEW_VERDICTS:
            raise ValidationError(
                f"verdict must be one of {sorted(_REVIEW_VERDICTS)}",
                code="invalid_verdict",
                field="verdict",
            )
        pr = self._require(proposal_id)
        if pr.status != "open":
            raise ConflictError(
                f"cannot review proposal {pr.id} with status '{pr.status}'",
                code="proposal_not_open",
            )
        now = self._base_kb.now()
        reviewer = str(by or actor or "reviewer").strip() or "reviewer"
        rev = ProposalReview(
            id=f"rev:{uuid.uuid4().hex[:10]}",
            proposal_id=pr.id,
            verdict=verdict,
            body=str(body or "").strip(),
            by=reviewer,
            created_at=now,
            target_id=target_id,
            field=field,
        )
        pr.reviews.append(rev)
        pr.updated_at = now
        self._save(pr)
        self._base_kb._write_audit(
            stage="proposal",
            target_id=pr.id,
            tier_used="light",
            model=None,
            verdict=verdict,
            reason=f"{rev.by} submitted '{verdict}' on {pr.id}" + (f": {rev.body[:120]}" if rev.body else ""),
            meta=plain(rev),
        )
        if hasattr(self._base_kb, "_emit"):
            self._base_kb._emit("proposal.reviewed", target_id=pr.id, data=plain(rev))
        return rev

    def approve(
        self,
        proposal_id: str | int,
        *,
        body: str = "",
        by: str | None = None,
        actor: str | None = None,
    ) -> ProposalReview:
        """Submit an `approve` review verdict on an open proposal."""
        return self.review(proposal_id, verdict="approve", body=body, by=by, actor=actor)

    def request_changes(
        self,
        proposal_id: str | int,
        *,
        body: str = "",
        by: str | None = None,
        actor: str | None = None,
        target_id: str | None = None,
        field: str | None = None,
    ) -> ProposalReview:
        """Submit a `request_changes` review verdict blocking merge until resolved."""
        return self.review(
            proposal_id,
            verdict="request_changes",
            body=body,
            by=by,
            actor=actor,
            target_id=target_id,
            field=field,
        )

    def comment(
        self,
        proposal_id: str | int,
        body: str,
        *,
        by: str | None = None,
        actor: str | None = None,
        target_id: str | None = None,
        field: str | None = None,
    ) -> ProposalReview:
        """Post a non-blocking comment (optionally scoped to an entity/field) on an open proposal."""
        return self.review(
            proposal_id,
            verdict="comment",
            body=body,
            by=by,
            actor=actor,
            target_id=target_id,
            field=field,
        )

    def merge(
        self,
        proposal_id: str | int,
        *,
        on_conflict: str = "respect_locks",
        by: str | None = None,
        actor: str | None = None,
        require_approvals: int = 0,
        block_on_changes_requested: bool = True,
        run_checks: bool = True,
        dry_run: bool = False,
        discard_branch: bool = False,
    ) -> ProposalMergeResult:
        """Validate review/check gates and atomically merge a proposal's staging branch into `main`."""
        pr = self._require(proposal_id)
        if pr.status != "open":
            raise ConflictError(
                f"cannot merge proposal {pr.id} with status '{pr.status}'",
                code="proposal_not_open",
            )
        if block_on_changes_requested and pr.changes_requested_by:
            raise ConflictError(
                f"proposal {pr.id} has unresolved change requests from: {', '.join(pr.changes_requested_by)}",
                code="changes_requested",
            )
        if int(require_approvals) > 0 and len(pr.approvals) < int(require_approvals):
            raise ConflictError(
                f"proposal {pr.id} requires {int(require_approvals)} approval(s); currently has {len(pr.approvals)}",
                code="approvals_required",
            )

        check_report: ProposalCheckReport | None = None
        if run_checks:
            check_report = self.check(pr.id, fail_on_lint_error=True, fail_on_locks=False)
            if not check_report.passed:
                failed = [c.name for c in check_report.checks if c.status == "fail"]
                raise ConflictError(
                    f"proposal {pr.id} failed required check(s): {', '.join(failed)}",
                    code="checks_failed",
                )

        # Capture structured diff snapshot before promotion so merged PRs retain full diff history.
        who = str(by or actor or "maintainer").strip() or "maintainer"
        diff_snapshot = detailed_branch_diff(self._base_kb, Path(pr.branch_path))
        promote_res = promote_branch(
            self._base_kb,
            Path(pr.branch_path),
            on_conflict=on_conflict,
            dry_run=dry_run,
            actor=who,
        )
        if dry_run:
            return ProposalMergeResult(proposal=pr, promote=promote_res, checks=check_report)

        now = self._base_kb.now()
        pr.status = "merged"
        pr.merged_at = now
        pr.merged_by = who
        pr.merge_checkpoint = promote_res.checkpoint
        pr.merge_result = plain(promote_res)
        pr.merged_diff = diff_snapshot
        pr.updated_at = now
        self._save(pr)

        if discard_branch:
            self._base_kb.branches.delete(pr.branch_name, delete_file=True)

        self._base_kb._write_audit(
            stage="proposal",
            target_id=pr.id,
            tier_used="light",
            model=None,
            verdict="merged",
            reason=f"merged {pr.id} ('{pr.branch_name}') by {pr.merged_by}",
            meta={"checkpoint": pr.merge_checkpoint, "promote": pr.merge_result},
        )
        if hasattr(self._base_kb, "_emit"):
            self._base_kb._emit(
                "proposal.merged",
                target_id=pr.id,
                data={
                    "id": pr.id,
                    "branch_name": pr.branch_name,
                    "merged_by": pr.merged_by,
                    "checkpoint": pr.merge_checkpoint,
                },
            )
        return ProposalMergeResult(proposal=pr, promote=promote_res, checks=check_report)

    def close(
        self,
        proposal_id: str | int,
        *,
        by: str | None = None,
        actor: str | None = None,
        reason: str = "",
        discard_branch: bool = False,
    ) -> ChangeProposal:
        """Close an open proposal without merging, optionally deleting its staging branch."""
        pr = self._require(proposal_id)
        if pr.status != "open":
            raise ConflictError(
                f"cannot close proposal {pr.id} with status '{pr.status}'",
                code="proposal_not_open",
            )
        now = self._base_kb.now()
        who = str(by or actor or "maintainer").strip() or "maintainer"
        if str(reason or "").strip():
            pr.reviews.append(
                ProposalReview(
                    id=f"rev:{uuid.uuid4().hex[:10]}",
                    proposal_id=pr.id,
                    verdict="comment",
                    body=str(reason).strip(),
                    by=who,
                    created_at=now,
                )
            )
        pr.status = "closed"
        pr.closed_at = now
        pr.closed_by = who
        pr.updated_at = now
        self._save(pr)
        if discard_branch:
            self._base_kb.branches.delete(pr.branch_name, delete_file=True)
        self._base_kb._write_audit(
            stage="proposal",
            target_id=pr.id,
            tier_used="light",
            model=None,
            verdict="closed",
            reason=f"closed {pr.id} by {who}" + (f": {reason}" if reason else ""),
            meta={"branch_name": pr.branch_name, "discard_branch": discard_branch},
        )
        if hasattr(self._base_kb, "_emit"):
            self._base_kb._emit("proposal.closed", target_id=pr.id, data={"id": pr.id, "closed_by": who})
        return pr


__all__ = [
    "Branch",
    "ScenarioHandle",
    "_BranchResource",
    "_ProposalResource",
    "create_branch",
    "detailed_branch_diff",
    "diff_branch",
    "promote_branch",
]
