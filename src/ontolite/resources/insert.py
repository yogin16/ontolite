"""Insert resource: structured facts, text ingestion, 2-phase prepare -> commit write flow, and source replacement."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from ..models import (
    DECISION_KEYS,
    ENTITY_KEYS,
    PREFERENCE_KEYS,
    RELATION_KEYS,
    Decision,
    Entity,
    InsertResult,
    Preference,
    Relation,
    SourceDiff,
    ValidationError,
    Warning,
    dumps,
    loads,
    normalize_rel_type,
    reject_unknown,
    relation_id,
)
from ..protocols import (
    ContradictionDecision,
    ExtractionContext,
    RelationDraft,
    ResolutionDecision,
)
from ..stages.contradict import build_contradiction_resolver
from ..stages.extract import build_extractor, split_chunks
from ..stages.resolve import build_resolver
from .._primitives import new_id as _new
from .._primitives import parse_confidence as _confidence
from .._primitives import parse_time as _time

if TYPE_CHECKING:
    from ..kb import KB


def _infer_source(source: str | None, metadata: Any) -> str | None:
    if source is not None and str(source).strip():
        return str(source).strip()
    if isinstance(metadata, dict):
        raw = metadata.get("connector") or metadata.get("source")
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    return None


class _InsertResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def facts(
        self,
        payload: dict[str, Any],
        *,
        event_time: Any = None,
        metadata: dict[str, Any] | None = None,
        resolver: Any = None,
        contradiction: Any = None,
        schema_mode: str | None = None,
        when: str | None = None,
        from_text: bool = False,
        source: str | None = None,
        survivorship: Any = None,
    ) -> InsertResult:
        """Ingest structured entities, relations, preferences, and decisions via 2-phase prepare -> commit."""
        return self._kb_facts(
            payload,
            event_time=event_time,
            metadata=metadata,
            resolver=resolver,
            contradiction=contradiction,
            schema_mode=schema_mode,
            when=when,
            from_text=from_text,
            source=source,
            survivorship=survivorship,
        )

    def text(
        self,
        text: str,
        source_id: str | None = None,
        *,
        search_text: str | None = None,
        event_time: Any = None,
        metadata: dict[str, Any] | None = None,
        extraction: Any = None,
        resolver: Any = None,
        contradiction: Any = None,
        schema_mode: str | None = None,
        replace_source: bool = False,
        instructions: Any = None,
        prompts: dict[str, Any] | None = None,
        source: str | None = None,
        survivorship: Any = None,
    ) -> InsertResult:
        """Extract facts from raw text, record source chunks & evidence, and commit atomically."""
        return self._kb_text(
            text,
            source_id,
            search_text=search_text,
            event_time=event_time,
            metadata=metadata,
            extraction=extraction,
            resolver=resolver,
            contradiction=contradiction,
            schema_mode=schema_mode,
            replace_source=replace_source,
            instructions=instructions,
            prompts=prompts,
            source=source,
            survivorship=survivorship,
        )

    def _prepare_facts(
        self,
        payload: dict,
        *,
        resolver_mode: Any,
        resolver_obj: Any,
        contradiction_mode: Any,
        contra_resolver: Any,
        payload_event: str | None,
        when: str,
        from_text: bool,
    ) -> tuple[
        dict[int, tuple[str, str, str, ResolutionDecision | None]],
        dict[int, tuple[ContradictionDecision, dict[str, tuple[int, str | None]], bool]],
    ]:
        kb = self._kb
        external_resolver = resolver_mode in {"embedding", "llm"} or not isinstance(resolver_mode, str)
        external_contra = contradiction_mode == "llm" or not isinstance(contradiction_mode, str)

        prepared_entities: dict[int, tuple[str, str, str, ResolutionDecision | None]] = {}
        if external_resolver:
            for index, spec in enumerate(payload.get("entities") or []):
                if not isinstance(spec, dict):
                    raise ValidationError("entity must be an object", code="invalid_entity", field=f"entities[{index}]")
                reject_unknown(spec, ENTITY_KEYS, where=f"entities[{index}]")
                try:
                    prepared_entities[index] = kb._resolve_entity_plan(spec, resolver_obj)
                except ValidationError:
                    if from_text:
                        continue
                    raise

        prepared_relations: dict[int, tuple[ContradictionDecision, dict[str, tuple[int, str | None]], bool]] = {}
        if external_contra:
            for index, spec in enumerate(payload.get("relations") or []):
                if not isinstance(spec, dict):
                    raise ValidationError("relation must be an object", code="invalid_relation")
                reject_unknown(spec, RELATION_KEYS, where=f"relations[{index}]")
                src_raw = spec.get("from_entity", spec.get("from"))
                dst_raw = spec.get("to_entity", spec.get("to"))
                if not src_raw or not dst_raw or not spec.get("type"):
                    raise ValidationError("relation needs from_entity, type, and to_entity", code="missing_field")
                try:
                    src_id, _, _ = kb._canonical(str(src_raw))
                    dst_id, _, _ = kb._canonical(str(dst_raw))
                    rel_type = normalize_rel_type(str(spec["type"]))
                except ValidationError:
                    if from_text:
                        continue
                    raise
                props = dict(spec.get("props") or {})
                props.update(spec.get("properties") or {})
                relation_event = _time(spec["event_time"], "event_time") if spec.get("event_time") else payload_event
                rid = spec.get("id") or relation_id(src_id, rel_type, dst_id)
                conf = _confidence(spec.get("confidence", 1.0))
                draft = RelationDraft(
                    id=rid,
                    from_entity=src_id,
                    type=rel_type,
                    to_entity=dst_id,
                    props=props,
                    event_time=relation_event or when,
                    confidence=conf,
                )
                prepared_relations[index] = kb._prepare_contradiction(draft, contradiction_mode, contra_resolver)

        return prepared_entities, prepared_relations

    def _commit_entities(
        self,
        specs: list[Any],
        *,
        resolver_mode: Any,
        resolver_obj: Any,
        schema_mode: str,
        payload_event: str | None,
        when: str,
        from_text: bool,
        prepared_entities: dict[int, tuple[str, str, str, ResolutionDecision | None]],
        warnings: list[Warning],
        source: str | None,
        survivorship: Any,
    ) -> tuple[list[Entity], list[tuple[int, Entity]], dict[str, Any]]:
        kb = self._kb
        entities: list[Entity] = []
        entity_indexed: list[tuple[int, Entity]] = []
        escalated = 0
        model: str | None = None
        used = resolver_mode if isinstance(resolver_mode, str) else "custom"

        for index, spec in enumerate(specs):
            if not isinstance(spec, dict):
                raise ValidationError("entity must be an object", code="invalid_entity", field=f"entities[{index}]")
            reject_unknown(spec, ENTITY_KEYS, where=f"entities[{index}]")
            try:
                if index in prepared_entities:
                    eid, type_name, name, decision = prepared_entities[index]
                else:
                    eid, type_name, name, decision = kb._resolve_entity_plan(spec, resolver_obj)
            except ValidationError:
                if from_text:
                    warnings.append(Warning("invalid_entity", f"skipped entities[{index}]", field="entities"))
                    continue
                raise
            if decision is not None:
                if decision.escalated:
                    escalated += 1
                    used = decision.tier_used
                if decision.model:
                    model = decision.model
                if decision.escalated or decision.match in {"fuzzy", "embedding", "llm", "custom"}:
                    kb._write_audit(
                        stage="resolver",
                        target_id=eid,
                        tier_used=decision.tier_used,
                        model=decision.model,
                        verdict=decision.match if decision.target_id else "new",
                        reason=decision.reason,
                        confidence=decision.confidence,
                        meta={"candidate_name": name, "candidate_type": type_name, "target_id": decision.target_id},
                        when=when,
                    )
            props = dict(spec.get("props") or {})
            props.update(spec.get("properties") or {})
            entity_event = _time(spec["event_time"], "event_time") if spec.get("event_time") else payload_event
            entity = kb._upsert_entity(
                eid=eid,
                type_name=type_name,
                name=name,
                aliases=list(spec.get("aliases") or []),
                props=props,
                external_ids=spec.get("external_ids") or {},
                source_times=spec.get("source_times") or {},
                domain=spec.get("domain"),
                when=when,
                schema_mode=schema_mode,
                warnings=warnings,
                from_text=from_text,
                domain_set="domain" in spec,
                source=source,
                event_time=entity_event,
                survivorship=survivorship,
            )
            if entity:
                entities.append(entity)
                entity_indexed.append((index, entity))

        label = resolver_mode if isinstance(resolver_mode, str) else "custom"
        trace = {"configured": label, "used": used, "model": model, "escalated": escalated}
        return entities, entity_indexed, trace

    def _commit_relations(
        self,
        specs: list[Any],
        *,
        contradiction_mode: Any,
        contra_resolver: Any,
        schema_mode: str,
        payload_event: str | None,
        when: str,
        from_text: bool,
        prepared_relations: dict[int, tuple[ContradictionDecision, dict[str, tuple[int, str | None]], bool]],
        warnings: list[Warning],
    ) -> tuple[list[Relation], list[tuple[int, Relation]], dict[str, Any]]:
        kb = self._kb
        relations: list[Relation] = []
        relation_indexed: list[tuple[int, Relation]] = []
        escalated = 0
        model: str | None = None
        used = contradiction_mode if isinstance(contradiction_mode, str) else "custom"

        for index, spec in enumerate(specs):
            if not isinstance(spec, dict):
                raise ValidationError("relation must be an object", code="invalid_relation")
            reject_unknown(spec, RELATION_KEYS, where=f"relations[{index}]")
            src_raw = spec.get("from_entity", spec.get("from"))
            dst_raw = spec.get("to_entity", spec.get("to"))
            if not src_raw or not dst_raw or not spec.get("type"):
                raise ValidationError("relation needs from_entity, type, and to_entity", code="missing_field")
            src = kb._ensure_ref(str(src_raw), when, schema_mode, warnings, from_text)
            dst = kb._ensure_ref(str(dst_raw), when, schema_mode, warnings, from_text)
            if src is None or dst is None:
                continue
            props = dict(spec.get("props") or {})
            props.update(spec.get("properties") or {})
            relation_event = _time(spec["event_time"], "event_time") if spec.get("event_time") else payload_event
            prep = prepared_relations.get(index)
            if prep is not None:
                cdec = prep[0]
                if cdec.escalated:
                    escalated += 1
                    used = cdec.tier_used
                if cdec.model:
                    model = cdec.model
            relation = kb._write_relation(
                from_id=src[0],
                rel_type=normalize_rel_type(str(spec["type"])),
                to_id=dst[0],
                props=props,
                event_time=relation_event,
                when=when,
                explicit_id=spec.get("id"),
                confidence=_confidence(spec.get("confidence", 1.0)),
                contradiction=contradiction_mode,
                schema_mode=schema_mode,
                warnings=warnings,
                from_text=from_text,
                create_only=False,
                prepared=prep,
                contra_resolver=contra_resolver,
            )
            if relation:
                relations.append(relation)
                relation_indexed.append((index, relation))

        label = contradiction_mode if isinstance(contradiction_mode, str) else "custom"
        trace = {"configured": label, "used": used, "model": model, "escalated": escalated}
        return relations, relation_indexed, trace

    def _commit_facts(
        self,
        payload: dict,
        *,
        resolver_mode: Any,
        resolver_obj: Any,
        contradiction_mode: Any,
        contra_resolver: Any,
        schema_mode: str,
        payload_event: str | None,
        when: str,
        from_text: bool,
        metadata: Any,
        prepared_entities: dict[int, tuple[str, str, str, ResolutionDecision | None]],
        prepared_relations: dict[int, tuple[ContradictionDecision, dict[str, tuple[int, str | None]], bool]],
        source: str | None = None,
        survivorship: Any = None,
    ) -> tuple[InsertResult, list[tuple[int, Entity]], list[tuple[int, Relation]]]:
        kb = self._kb
        warnings: list[Warning] = []
        if metadata:
            kb.db.execute(
                "INSERT INTO ol_ingest (namespace, id, metadata, event_time, created_at) VALUES (?, ?, ?, ?, ?)",
                (kb.namespace, _new("ingest"), dumps(metadata), payload_event or when, when),
            )
        entities, entity_indexed, resolver_trace = self._commit_entities(
            list(payload.get("entities") or []),
            resolver_mode=resolver_mode,
            resolver_obj=resolver_obj,
            schema_mode=schema_mode,
            payload_event=payload_event,
            when=when,
            from_text=from_text,
            prepared_entities=prepared_entities,
            warnings=warnings,
            source=source,
            survivorship=survivorship,
        )
        relations, relation_indexed, contra_trace = self._commit_relations(
            list(payload.get("relations") or []),
            contradiction_mode=contradiction_mode,
            contra_resolver=contra_resolver,
            schema_mode=schema_mode,
            payload_event=payload_event,
            when=when,
            from_text=from_text,
            prepared_relations=prepared_relations,
            warnings=warnings,
        )
        preferences: list[Preference] = []
        for index, spec in enumerate(payload.get("preferences") or []):
            reject_unknown(spec, PREFERENCE_KEYS, where=f"preferences[{index}]")
            pref_event = _time(spec["event_time"], "event_time") if spec.get("event_time") else payload_event
            preferences.append(kb.preferences._create_from_spec(spec, when, pref_event or when, warnings))

        decisions: list[Decision] = []
        for index, spec in enumerate(payload.get("decisions") or []):
            reject_unknown(spec, DECISION_KEYS, where=f"decisions[{index}]")
            decision_event = _time(spec["event_time"], "event_time") if spec.get("event_time") else payload_event
            decisions.append(kb.decisions._create_from_spec(spec, when, decision_event or when))

        result = InsertResult(
            entities=entities,
            relations=relations,
            preferences=preferences,
            decisions=decisions,
            warnings=warnings,
            tiers={
                "resolution": resolver_trace["configured"],
                "resolver": resolver_trace["configured"],
                "contradiction": contra_trace["configured"],
                "schema": schema_mode,
            },
            trace={"resolver": resolver_trace, "contradiction": contra_trace},
        )
        return result, entity_indexed, relation_indexed

    def _kb_facts(self, payload: dict, **kwargs) -> InsertResult:
        kb = self._kb
        if not isinstance(payload, dict):
            raise ValidationError("facts payload must be an object", code="invalid_payload")
        reject_unknown(payload, {"entities", "relations", "preferences", "decisions"}, where="facts")
        when = kwargs.get("when") or kb.now()
        payload_event = _time(kwargs["event_time"], "event_time") if kwargs.get("event_time") else None
        schema_mode = kwargs.get("schema_mode") or kb.schema_mode
        resolver_mode = kb.tier_config.resolve_override(
            "resolver",
            kwargs.get("resolver"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        contradiction_mode = kb.tier_config.resolve_override(
            "contradiction",
            kwargs.get("contradiction"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        resolver_obj = build_resolver(kb, resolver_mode)
        contra_resolver = build_contradiction_resolver(kb, contradiction_mode)
        from_text = bool(kwargs.get("from_text"))

        # Phase 1: Prepare external resolution & contradiction decisions OUTSIDE BEGIN IMMEDIATE.
        prepared_entities, prepared_relations = self._prepare_facts(
            payload,
            resolver_mode=resolver_mode,
            resolver_obj=resolver_obj,
            contradiction_mode=contradiction_mode,
            contra_resolver=contra_resolver,
            payload_event=payload_event,
            when=when,
            from_text=from_text,
        )

        # Phase 2: Atomic commit inside BEGIN IMMEDIATE.
        eff_source = _infer_source(kwargs.get("source"), kwargs.get("metadata"))
        with kb.db.transaction():
            result, _, _ = self._commit_facts(
                payload,
                resolver_mode=resolver_mode,
                resolver_obj=resolver_obj,
                contradiction_mode=contradiction_mode,
                contra_resolver=contra_resolver,
                schema_mode=schema_mode,
                payload_event=payload_event,
                when=when,
                from_text=from_text,
                metadata=kwargs.get("metadata"),
                prepared_entities=prepared_entities,
                prepared_relations=prepared_relations,
                source=eff_source,
                survivorship=kwargs.get("survivorship"),
            )
        return result

    @staticmethod
    def _flatten_extraction_chunks(
        extraction_out: Any,
        chunks: list[Any],
        full_text: str,
    ) -> tuple[dict[str, list[Any]], list[tuple[str | None, str, float]], list[tuple[str | None, str]]]:
        chunk_by_id = {c.chunk_id: c for c in chunks}
        default_chunk = chunks[0] if chunks else None
        entities: list[Any] = []
        relations: list[Any] = []
        preferences: list[Any] = []
        decisions: list[Any] = []
        entity_meta: list[tuple[str | None, str, float]] = []
        relation_meta: list[tuple[str | None, str]] = []

        for chunk_fact in extraction_out.chunks:
            cid = chunk_fact.chunk_id or (default_chunk.chunk_id if default_chunk else None)
            ctext = (
                chunk_by_id[cid].text
                if cid and cid in chunk_by_id
                else (default_chunk.text if default_chunk else full_text)
            )
            for spec in chunk_fact.entities:
                entities.append(spec)
                conf = _confidence(spec.get("confidence", 1.0)) if isinstance(spec, dict) else 1.0
                entity_meta.append((cid, ctext, conf))
            for spec in chunk_fact.relations:
                relations.append(spec)
                relation_meta.append((cid, ctext))
            preferences.extend(chunk_fact.preferences)
            decisions.extend(chunk_fact.decisions)

        payload = {
            "entities": entities,
            "relations": relations,
            "preferences": preferences,
            "decisions": decisions,
        }
        return payload, entity_meta, relation_meta

    def _record_source_version(
        self,
        *,
        source_id: str,
        version_id: str,
        previous: Any,
        text: str,
        search_text: str | None,
        digest: str,
        event_time: str,
        metadata: dict[str, Any] | None,
        chunks: list[Any],
        when: str,
    ) -> None:
        kb = self._kb
        if (
            kb.db.fetchone("SELECT 1 FROM ol_source WHERE namespace = ? AND source_id = ?", (kb.namespace, source_id))
            is None
        ):
            kb.db.execute(
                "INSERT INTO ol_source (namespace, source_id, created_at) VALUES (?, ?, ?)",
                (kb.namespace, source_id, when),
            )
        if previous:
            kb.db.execute(
                "UPDATE ol_source_version SET replaced_at = ? WHERE namespace = ? AND id = ?",
                (when, kb.namespace, previous["id"]),
            )
        kb.db.execute(
            """
            INSERT INTO ol_source_version (
                namespace, id, source_id, text, search_text, content_hash, event_time, metadata, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (kb.namespace, version_id, source_id, text, search_text, digest, event_time, dumps(metadata or {}), when),
        )
        for chunk in chunks:
            kb.db.execute(
                """
                INSERT INTO ol_chunk (namespace, id, version_id, source_id, ordinal, text, search_text)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (kb.namespace, chunk.chunk_id, version_id, source_id, chunk.ordinal, chunk.text, chunk.search_text),
            )
            kb.db.fts_chunk(chunk.chunk_id, chunk.search_text or chunk.text)

    def _attach_chunk_evidence(
        self,
        *,
        source_id: str,
        version_id: str,
        entity_indexed: list[tuple[int, Entity]],
        relation_indexed: list[tuple[int, Relation]],
        entity_chunk_meta: list[tuple[str | None, str, float]],
        relation_chunk_meta: list[tuple[str | None, str]],
        when: str,
    ) -> None:
        kb = self._kb
        for idx, entity in entity_indexed:
            cid, ctext, conf = entity_chunk_meta[idx]
            kb._add_evidence(
                kind="entity",
                target_id=entity.id,
                source_id=source_id,
                version_id=version_id,
                chunk_id=cid,
                quote=ctext,
                confidence=conf,
                when=when,
            )
        for idx, relation in relation_indexed:
            cid, ctext = relation_chunk_meta[idx]
            kb._add_evidence(
                kind="relation",
                target_id=relation.id,
                source_id=source_id,
                version_id=version_id,
                chunk_id=cid,
                quote=ctext,
                confidence=relation.confidence,
                when=when,
            )

    def _kb_text(self, text: str, source_id: str | None, **kwargs) -> InsertResult:
        kb = self._kb
        extraction_mode = kb.tier_config.resolve_override(
            "extraction",
            kwargs.get("extraction"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        resolver_mode = kb.tier_config.resolve_override(
            "resolver",
            kwargs.get("resolver"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        contradiction_mode = kb.tier_config.resolve_override(
            "contradiction",
            kwargs.get("contradiction"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        schema_mode = kwargs.get("schema_mode") or kb.schema_mode
        extractor = build_extractor(kb, extraction_mode)
        resolver_obj = build_resolver(kb, resolver_mode)
        contra_resolver = build_contradiction_resolver(kb, contradiction_mode)

        when = kb.now()
        event_time = _time(kwargs.get("event_time"), "event_time") or when
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        source_id = source_id or f"text:{digest[:16]}"

        previous = kb.db.fetchone(
            """
            SELECT * FROM ol_source_version
            WHERE namespace = ? AND source_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (kb.namespace, source_id),
        )
        extraction_label = extraction_mode if isinstance(extraction_mode, str) else "custom"
        resolver_label = resolver_mode if isinstance(resolver_mode, str) else "custom"
        contra_label = contradiction_mode if isinstance(contradiction_mode, str) else "custom"
        if previous and previous["content_hash"] == digest and previous["text"] == text:
            return InsertResult(
                tiers={
                    "extraction": extraction_label,
                    "resolution": resolver_label,
                    "resolver": resolver_label,
                    "contradiction": contra_label,
                    "schema": schema_mode,
                },
                warnings=[],
            )

        version_id = "version:" + hashlib.sha256(f"{source_id}\n{digest}".encode()).hexdigest()[:20]
        chunks = split_chunks(text, kwargs.get("search_text"), version_id)
        known_rows = kb.db.fetchall(
            """
            SELECT id, type, name, aliases FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
            ORDER BY id
            LIMIT 500
            """,
            (kb.namespace,),
        )
        known_entities = [
            {"id": row["id"], "type": row["type"], "name": row["name"], "aliases": loads(row["aliases"], [])}
            for row in known_rows
        ]
        context = ExtractionContext(
            source_id=source_id,
            catalog=kb.catalog,
            known_entities=known_entities,
            instructions=kwargs.get("instructions"),
            prompts=kwargs.get("prompts"),
        )

        # Phase 1a: Run extraction completely OUTSIDE BEGIN IMMEDIATE.
        extraction_out = extractor.extract(chunks, context)
        extracted_payload, entity_chunk_meta, relation_chunk_meta = self._flatten_extraction_chunks(
            extraction_out, chunks, text
        )
        payload_event = _time(kwargs["event_time"], "event_time") if kwargs.get("event_time") else None

        # Phase 1b: Prepare external resolution & contradiction decisions OUTSIDE BEGIN IMMEDIATE.
        prepared_entities, prepared_relations = self._prepare_facts(
            extracted_payload,
            resolver_mode=resolver_mode,
            resolver_obj=resolver_obj,
            contradiction_mode=contradiction_mode,
            contra_resolver=contra_resolver,
            payload_event=payload_event,
            when=when,
            from_text=True,
        )

        # Phase 2: Atomic commit inside BEGIN IMMEDIATE.
        with kb.db.transaction():
            self._record_source_version(
                source_id=source_id,
                version_id=version_id,
                previous=previous,
                text=text,
                search_text=kwargs.get("search_text"),
                digest=digest,
                event_time=event_time,
                metadata=kwargs.get("metadata"),
                chunks=chunks,
                when=when,
            )
            eff_source = _infer_source(kwargs.get("source"), kwargs.get("metadata"))
            result, entity_indexed, relation_indexed = self._commit_facts(
                extracted_payload,
                resolver_mode=resolver_mode,
                resolver_obj=resolver_obj,
                contradiction_mode=contradiction_mode,
                contra_resolver=contra_resolver,
                schema_mode=schema_mode,
                payload_event=payload_event,
                when=when,
                from_text=True,
                metadata=None,
                prepared_entities=prepared_entities,
                prepared_relations=prepared_relations,
                source=eff_source,
                survivorship=kwargs.get("survivorship"),
            )
            self._attach_chunk_evidence(
                source_id=source_id,
                version_id=version_id,
                entity_indexed=entity_indexed,
                relation_indexed=relation_indexed,
                entity_chunk_meta=entity_chunk_meta,
                relation_chunk_meta=relation_chunk_meta,
                when=when,
            )
            if extraction_out.escalated or extraction_out.tier_used == "llm":
                kb._write_audit(
                    stage="extraction",
                    target_id=source_id,
                    tier_used=extraction_out.tier_used,
                    model=extraction_out.model,
                    verdict="extracted",
                    reason=f"chunks={len(chunks)}",
                    confidence=1.0,
                    meta={
                        "version_id": version_id,
                        "entities": len(result.entities),
                        "relations": len(result.relations),
                        "escalated": extraction_out.escalated,
                    },
                    when=when,
                )

            source_diff = None
            if kwargs.get("replace_source"):
                source_diff = _replace_source(
                    kb,
                    source_id,
                    version_id,
                    [relation.id for relation in result.relations],
                    when,
                )

            result.tiers = {
                "extraction": extraction_out.tier_used,
                "resolution": result.tiers.get("resolution", resolver_label),
                "resolver": result.tiers.get("resolver", resolver_label),
                "contradiction": result.tiers.get("contradiction", contra_label),
                "schema": schema_mode,
            }
            result.trace = {
                "extraction": {
                    "configured": extraction_label,
                    "used": extraction_out.tier_used,
                    "model": extraction_out.model,
                    "chunks": len(chunks),
                    "escalated": extraction_out.escalated,
                },
                **result.trace,
            }
            result.source_diff = source_diff
            return result

    def _extract_stored_version(
        self,
        *,
        source_id: str,
        version_id: str,
        text: str,
        chunks: list[Any],
        event_time: Any = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> InsertResult:
        """Run 2-phase extraction over an already-stored `ol_source_version` without rewriting source metadata."""
        kb = self._kb
        extraction_mode = kb.tier_config.resolve_override(
            "extraction",
            kwargs.get("extraction"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        resolver_mode = kb.tier_config.resolve_override(
            "resolver",
            kwargs.get("resolver"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        contradiction_mode = kb.tier_config.resolve_override(
            "contradiction",
            kwargs.get("contradiction"),
            has_llm=kb.llm is not None,
            has_embedder=kb.embedder is not None,
        )
        schema_mode = kwargs.get("schema_mode") or kb.schema_mode
        extractor = build_extractor(kb, extraction_mode)
        resolver_obj = build_resolver(kb, resolver_mode)
        contra_resolver = build_contradiction_resolver(kb, contradiction_mode)

        when = kb.now()
        payload_event = _time(event_time, "event_time") if event_time else None
        extraction_label = extraction_mode if isinstance(extraction_mode, str) else "custom"
        resolver_label = resolver_mode if isinstance(resolver_mode, str) else "custom"
        contra_label = contradiction_mode if isinstance(contradiction_mode, str) else "custom"

        known_rows = kb.db.fetchall(
            """
            SELECT id, type, name, aliases FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
            ORDER BY id
            LIMIT 500
            """,
            (kb.namespace,),
        )
        known_entities = [
            {"id": row["id"], "type": row["type"], "name": row["name"], "aliases": loads(row["aliases"], [])}
            for row in known_rows
        ]
        context = ExtractionContext(
            source_id=source_id,
            catalog=kb.catalog,
            known_entities=known_entities,
            instructions=kwargs.get("instructions"),
            prompts=kwargs.get("prompts"),
        )

        extraction_out = extractor.extract(chunks, context)
        extracted_payload, entity_chunk_meta, relation_chunk_meta = self._flatten_extraction_chunks(
            extraction_out, chunks, text
        )
        prepared_entities, prepared_relations = self._prepare_facts(
            extracted_payload,
            resolver_mode=resolver_mode,
            resolver_obj=resolver_obj,
            contradiction_mode=contradiction_mode,
            contra_resolver=contra_resolver,
            payload_event=payload_event,
            when=when,
            from_text=True,
        )

        with kb.db.transaction():
            eff_source = _infer_source(kwargs.get("source"), metadata)
            result, entity_indexed, relation_indexed = self._commit_facts(
                extracted_payload,
                resolver_mode=resolver_mode,
                resolver_obj=resolver_obj,
                contradiction_mode=contradiction_mode,
                contra_resolver=contra_resolver,
                schema_mode=schema_mode,
                payload_event=payload_event,
                when=when,
                from_text=True,
                metadata=None,
                prepared_entities=prepared_entities,
                prepared_relations=prepared_relations,
                source=eff_source,
                survivorship=kwargs.get("survivorship"),
            )
            self._attach_chunk_evidence(
                source_id=source_id,
                version_id=version_id,
                entity_indexed=entity_indexed,
                relation_indexed=relation_indexed,
                entity_chunk_meta=entity_chunk_meta,
                relation_chunk_meta=relation_chunk_meta,
                when=when,
            )
            if extraction_out.escalated or extraction_out.tier_used == "llm":
                kb._write_audit(
                    stage="extraction",
                    target_id=source_id,
                    tier_used=extraction_out.tier_used,
                    model=extraction_out.model,
                    verdict="extracted",
                    reason=f"chunks={len(chunks)}",
                    confidence=1.0,
                    meta={
                        "version_id": version_id,
                        "entities": len(result.entities),
                        "relations": len(result.relations),
                        "escalated": extraction_out.escalated,
                    },
                    when=when,
                )
            source_diff = None
            if kwargs.get("replace_source"):
                source_diff = _replace_source(
                    kb,
                    source_id,
                    version_id,
                    [relation.id for relation in result.relations],
                    when,
                )
            result.tiers = {
                "extraction": extraction_out.tier_used,
                "resolution": result.tiers.get("resolution", resolver_label),
                "resolver": result.tiers.get("resolver", resolver_label),
                "contradiction": result.tiers.get("contradiction", contra_label),
                "schema": schema_mode,
            }
            result.trace = {
                "extraction": {
                    "configured": extraction_label,
                    "used": extraction_out.tier_used,
                    "model": extraction_out.model,
                    "chunks": len(chunks),
                    "escalated": extraction_out.escalated,
                },
                **result.trace,
            }
            result.source_diff = source_diff
            return result


def _replace_source(kb: KB, source_id: str, version_id: str, new_ids: list[str], when: str) -> SourceDiff:
    rows = kb.db.fetchall(
        """
        SELECT target_id, version_id, source_id FROM ol_evidence
        WHERE namespace = ? AND target_kind = 'relation' AND (
            source_id = ? OR target_id IN (
                SELECT target_id FROM ol_evidence
                WHERE namespace = ? AND target_kind = 'relation' AND source_id = ?
            )
        )
        """,
        (kb.namespace, source_id, kb.namespace, source_id),
    )
    by_target: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for row in rows:
        by_target[row["target_id"]].add((row["source_id"], row["version_id"]))
    kept, retired = [], []
    new_set = set(new_ids)
    for target_id, support in by_target.items():
        versions_here = {version for source, version in support if source == source_id}
        other = {source for source, _version in support if source != source_id}
        current = kb._relation_current(target_id)
        if current is None:
            continue
        if version_id in versions_here or target_id in new_set:
            kept.append(target_id)
            continue
        if current.certified_by or other:
            kept.append(target_id)
            continue
        kb._retire_relation_id(target_id, invalidated_at=when, invalidated_by="replace_source", when=when)
        retired.append(target_id)
    added = [item for item in new_ids if item not in by_target or item not in kept]
    return SourceDiff(kept=sorted(set(kept)), added=sorted(set(added)), retired=sorted(set(retired)))
