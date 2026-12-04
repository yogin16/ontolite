"""Administrative resources: schema, maintenance, audit, contradictions, usage, and meta."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .._primitives import resolve_cardinality as _resolve_cardinality
from ..db import create_partial_index, create_type_view, view_name
from ..hygiene import (
    conflict_digest,
    contradictions,
    decay,
    dedupe_relations,
    duplicates,
    expire_entities,
    orphan_entities,
    overdue_entities,
    prune,
    reindex_embeddings,
    schema_lint,
)
from ..models import (
    AuditEntry,
    Entity,
    ExpirePlan,
    Lint,
    NotFoundError,
    OrphanReport,
    Page,
    PruneResult,
    SchemaPatchProposal,
    ValidationError,
    dumps,
    loads,
    normalize_rel_type,
    validate_ident,
)
from ..rows import audit_from_row
from ..schema import (
    catalog_to_schema,
    check_entity,
    classify_schema_patch,
    entity_type_row,
    propose_schema_patch,
    store_link_names,
    suggest_types,
    validate_constraints,
)
from ..survivorship import validate_survivorship
from ._paging import cursor_decode, paginate_rows

if TYPE_CHECKING:
    from ..kb import KB


class _SchemaResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def define(
        self,
        name: str,
        *,
        description: str = "",
        aliases: list[str] | None = None,
        synonyms: list[str] | None = None,
        props: dict[str, str] | None = None,
        required: list[str] | None = None,
        index: list[str] | None = None,
        identity_fields: list[str] | None = None,
        definitions: list[dict[str, Any]] | None = None,
        parent: str | None = None,
        survivorship: dict[str, Any] | None = None,
        implements: list[str] | None = None,
        constraints: dict[str, Any] | None = None,
    ) -> None:
        """Define or update an entity type in the ontology catalog and materialize requested indexes."""
        kb = self._kb
        impl_list: list[str] = []
        for item in implements or []:
            validate_ident(str(item), what="interface")
            if str(item) not in impl_list:
                impl_list.append(str(item))
        clean_constraints = validate_constraints(constraints) if constraints is not None else None
        id_field_list: list[str] = []
        if identity_fields is not None:
            for item in identity_fields:
                ident = validate_ident(str(item), what="field")
                if props is not None and ident not in props:
                    raise ValidationError(
                        f"identity field {ident} is not a property of {name}",
                        code="invalid_schema",
                        field=ident,
                    )
                if props is not None and props.get(ident) == "list":
                    raise ValidationError(
                        f"{ident} is a list property and cannot be an identity field",
                        code="invalid_schema",
                        field=ident,
                    )
                if ident not in id_field_list:
                    id_field_list.append(ident)
        indexed_list = list(dict.fromkeys(list(index or []) + id_field_list))
        spec = {
            "name": name,
            "description": description,
            "aliases": aliases,
            "synonyms": synonyms,
            "props": props,
            "required": required,
            "index": indexed_list,
            "definitions": definitions,
            "parent": parent,
            "survivorship": survivorship,
        }
        row = entity_type_row(spec)
        with kb.db.transaction():
            kb.db.execute(
                """
                INSERT INTO ol_entity_type (
                    namespace, name, description, aliases, synonyms, props, required, definitions, parent, indexed, survivorship
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, name) DO UPDATE SET
                    description = excluded.description,
                    aliases = excluded.aliases,
                    synonyms = excluded.synonyms,
                    props = excluded.props,
                    required = excluded.required,
                    definitions = excluded.definitions,
                    parent = excluded.parent,
                    indexed = excluded.indexed,
                    survivorship = excluded.survivorship
                """,
                (kb.namespace, *row),
            )
            if implements is not None:
                raw_impls = kb.db.fetchone(
                    "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
                    (kb.namespace, "schema:implements"),
                )
                impl_map = loads(raw_impls["value"], {}) if raw_impls else {}
                if not isinstance(impl_map, dict):
                    impl_map = {}
                if impl_list:
                    impl_map[name] = impl_list
                else:
                    impl_map.pop(name, None)
                kb.db.execute(
                    """
                    INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
                    ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
                    """,
                    (kb.namespace, "schema:implements", dumps(impl_map)),
                )
            if identity_fields is not None:
                raw_id = kb.db.fetchone(
                    "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
                    (kb.namespace, "schema:identity_fields"),
                )
                id_map = loads(raw_id["value"], {}) if raw_id else {}
                if not isinstance(id_map, dict):
                    id_map = {}
                if id_field_list:
                    id_map[name] = id_field_list
                else:
                    id_map.pop(name, None)
                kb.db.execute(
                    """
                    INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
                    ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
                    """,
                    (kb.namespace, "schema:identity_fields", dumps(id_map)),
                )
            if clean_constraints is not None:
                raw_c = kb.db.fetchone(
                    "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
                    (kb.namespace, "schema:constraints"),
                )
                c_map = loads(raw_c["value"], {}) if raw_c else {}
                if not isinstance(c_map, dict):
                    c_map = {}
                if clean_constraints:
                    c_map[name] = clean_constraints
                else:
                    c_map.pop(name, None)
                kb.db.execute(
                    """
                    INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
                    ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
                    """,
                    (kb.namespace, "schema:constraints", dumps(c_map)),
                )
            for field_name in indexed_list:
                create_partial_index(kb.db, name, field_name)
            if indexed_list:
                kb.db.execute("ANALYZE ol_entity")
        kb._catalog = None

    def define_interface(
        self,
        name: str,
        *,
        description: str = "",
        props: dict[str, str] | None = None,
        required: list[str] | None = None,
        index: list[str] | None = None,
        survivorship: dict[str, Any] | None = None,
        extends: list[str] | None = None,
    ) -> None:
        """Define or update a shared ontology interface (structural trait) in the catalog."""
        kb = self._kb
        validate_ident(name, what="interface")
        clean_extends: list[str] = []
        for parent_iface in extends or []:
            validate_ident(str(parent_iface), what="interface")
            if str(parent_iface) not in clean_extends:
                clean_extends.append(str(parent_iface))
        clean_index: list[str] = []
        for field_name in index or []:
            validate_ident(str(field_name), what="field")
            if str(field_name) not in clean_index:
                clean_index.append(str(field_name))
        clean_surv = validate_survivorship(survivorship)
        spec = {
            "name": name,
            "description": description or "",
            "props": dict(props or {}),
            "required": list(required or []),
            "index": clean_index,
            "survivorship": clean_surv,
            "extends": clean_extends,
        }
        with kb.db.transaction():
            raw = kb.db.fetchone(
                "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
                (kb.namespace, "schema:interfaces"),
            )
            existing = loads(raw["value"], []) if raw else []
            if not isinstance(existing, list):
                existing = []
            updated = [item for item in existing if isinstance(item, dict) and item.get("name") != name]
            updated.append(spec)
            kb.db.execute(
                """
                INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
                ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
                """,
                (kb.namespace, "schema:interfaces", dumps(updated)),
            )
        kb._catalog = None

    def implementers(self, interface_name: str) -> list[str]:
        """Return concrete entity type names implementing `interface_name`."""
        resolved = self._kb.catalog.resolve_interface(interface_name)
        if resolved is None:
            raise ValidationError(
                f"unknown interface {interface_name}",
                code="unknown_interface",
                field="interface",
            )
        return self._kb.catalog.implementers(resolved)

    def define_relation(
        self,
        type: str,
        *,
        description: str = "",
        from_types: list[str] | None = None,
        to_types: list[str] | None = None,
        cardinality: str | None = None,
        max_outgoing: int | None = None,
        max_incoming: int | None = None,
        from_max: int | None = None,
        to_max: int | None = None,
        synonyms: list[str] | None = None,
        from_name: str | None = None,
        to_name: str | None = None,
    ) -> None:
        """Define or update a relation type, endpoint constraints, and cardinality (`'N:1'`, `'1:N'`, `'1:1'`, `'M:N'`).

        `from_name` and `to_name` are the side names used by `entity.link`, one on each endpoint.
        """
        kb = self._kb
        rel_type = normalize_rel_type(type)
        source_side = validate_ident(from_name, what="link") if from_name else None
        target_side = validate_ident(to_name, what="link") if to_name else None
        for owner, side in (
            *[(str(item), source_side) for item in (from_types or [])],
            *[(str(item), target_side) for item in (to_types or [])],
        ):
            if not side:
                continue
            try:
                found, _direction = kb.catalog.link_side(owner, side)
            except ValidationError as exc:
                if exc.code != "unknown_link":
                    raise
                continue
            if found.type != rel_type:
                raise ValidationError(
                    f"{owner}.{side} is already the side name for {found.type}. "
                    "Set from_name or to_name so each link has its own name.",
                    code="duplicate_link_name",
                    field=side,
                )
        norm_from_max, norm_to_max = _resolve_cardinality(
            cardinality,
            from_max=from_max,
            to_max=to_max,
            max_outgoing=max_outgoing,
            max_incoming=max_incoming,
        )
        with kb.db.transaction():
            kb.db.execute(
                """
                INSERT INTO ol_relation_type (
                    namespace, type, description, from_types, to_types, from_max, to_max, synonyms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, type) DO UPDATE SET
                    description = excluded.description,
                    from_types = excluded.from_types,
                    to_types = excluded.to_types,
                    from_max = excluded.from_max,
                    to_max = excluded.to_max,
                    synonyms = excluded.synonyms
                """,
                (
                    kb.namespace,
                    rel_type,
                    description or "",
                    dumps(list(from_types or [])),
                    dumps(list(to_types or [])),
                    norm_from_max,
                    norm_to_max,
                    dumps(list(synonyms or [])),
                ),
            )
            store_link_names(kb.db, kb.namespace, rel_type, source_side, target_side)
        kb._catalog = None

    def suggest(self, min_nodes: int = 3):
        """Propose schema definitions inferred from recurring entity properties across the graph."""
        rows = self._kb.db.fetchall(
            """
            SELECT id, type, props FROM ol_entity
            WHERE namespace = ? AND archived_at IS NULL AND merged_into IS NULL
            """,
            (self._kb.namespace,),
        )
        entities = [{"id": row["id"], "type": row["type"], "props": loads(row["props"], {})} for row in rows]
        return suggest_types(entities, min_nodes=min_nodes)

    def approve(self, proposal, index_top_fields: int = 0, create_view: bool = False) -> None:
        """Promote a suggested schema proposal into the catalog, optionally indexing fields and creating a view."""
        if isinstance(proposal, dict):
            type_name = proposal["type"]
            fields = list(proposal.get("fields") or [])
        else:
            type_name = proposal.type
            fields = list(proposal.fields)
        index = fields[:index_top_fields] if index_top_fields else []
        self.define(type_name, props={field_name: "string" for field_name in fields}, index=index)
        if create_view:
            create_type_view(self._kb.db, type_name, fields)

    def create_view(self, type_name: str, fields: list[str] | None = None) -> str:
        """Materialize a namespace-scoped read-only SQL `VIEW` for a defined entity type and return its name."""
        resolved = self._kb.catalog.resolve_type(type_name)
        if resolved is None:
            raise ValidationError(
                f"unknown entity type {type_name}; define it in schema before creating a view",
                code="unknown_entity_type",
                field="type",
            )
        spec = self._kb.catalog.entity_types[resolved]
        view_fields = list(fields) if fields is not None else list(spec.props)
        with self._kb.db.transaction():
            create_type_view(self._kb.db, resolved, view_fields)
        return view_name(resolved, self._kb.namespace)

    def view_name(self, type_name: str) -> str:
        """Return the namespace-scoped SQL `VIEW` name for `type_name` without running DDL."""
        resolved = self._kb.catalog.resolve_type(type_name) or type_name
        return view_name(resolved, self._kb.namespace)

    def lint(self) -> list[Lint]:
        """Audit catalog types, relation cardinalities, and survivorship rules for modeling smells."""
        return schema_lint(self._kb)

    def to_json_schema(self, *, title: str = "OntoLiteSchema") -> dict[str, Any]:
        """Export the live ontology catalog as a portable JSON Schema (Draft 2020-12) document."""
        return catalog_to_schema(self._kb.catalog).to_json_schema(title=title)

    def patch(
        self,
        *,
        interfaces: list[dict[str, Any]] | None = None,
        entities: list[dict[str, Any]] | None = None,
        relations: list[dict[str, Any]] | None = None,
        remove_fields: list[Any] | None = None,
        remove_relations: list[str] | None = None,
        remove_entities: list[str] | None = None,
        check_existing_data: bool = False,
    ) -> dict[str, Any]:
        """Atomically apply incremental schema additions/merges, referentially-safe removals, and optional live-data validation."""
        kb = self._kb
        summary: dict[str, Any] = {
            "interfaces_upserted": [],
            "entities_upserted": [],
            "relations_upserted": [],
            "fields_removed": [],
            "relations_removed": [],
            "entities_removed": [],
        }
        try:
            with kb.db.transaction():
                # 1. Upsert / merge interfaces
                for spec in interfaces or []:
                    if not isinstance(spec, dict) or not spec.get("name"):
                        raise ValidationError("interface patch entry requires name", code="invalid_schema", field="interfaces")
                    name = str(spec["name"])
                    existing = kb.catalog.interfaces.get(name)
                    merged_props = dict(existing.props) if existing else {}
                    merged_props.update(dict(spec.get("props") or {}))
                    merged_req = list(dict.fromkeys((list(existing.required) if existing else []) + list(spec.get("required") or [])))
                    merged_idx = list(dict.fromkeys((list(existing.indexed) if existing else []) + list(spec.get("index") or spec.get("indexed") or [])))
                    merged_surv = dict(existing.survivorship) if existing else {}
                    merged_surv.update(dict(spec.get("survivorship") or {}))
                    merged_ext = list(dict.fromkeys((list(existing.extends) if existing else []) + list(spec.get("extends") or [])))
                    desc = spec["description"] if "description" in spec else (existing.description if existing else "")
                    self.define_interface(
                        name,
                        description=desc or "",
                        props=merged_props,
                        required=merged_req,
                        index=merged_idx,
                        survivorship=merged_surv,
                        extends=merged_ext,
                    )
                    summary["interfaces_upserted"].append(name)

                # 2. Upsert / merge entities
                for spec in entities or []:
                    if not isinstance(spec, dict) or not spec.get("name"):
                        raise ValidationError("entity patch entry requires name", code="invalid_schema", field="entities")
                    name = str(spec["name"])
                    existing = kb.catalog.entity_types.get(name)
                    merged_props = dict(existing.props) if existing else {}
                    merged_props.update(dict(spec.get("props") or {}))
                    merged_req = list(dict.fromkeys((list(existing.required) if existing else []) + list(spec.get("required") or [])))
                    merged_idx = list(dict.fromkeys((list(existing.indexed) if existing else []) + list(spec.get("index") or spec.get("indexed") or [])))
                    merged_aliases = list(dict.fromkeys((list(existing.aliases) if existing else []) + list(spec.get("aliases") or [])))
                    merged_syns = list(dict.fromkeys((list(existing.synonyms) if existing else []) + list(spec.get("synonyms") or [])))
                    merged_surv = dict(existing.survivorship) if existing else {}
                    merged_surv.update(dict(spec.get("survivorship") or {}))
                    merged_impls = (
                        list(dict.fromkeys((list(existing.implements) if existing else []) + list(spec["implements"] or [])))
                        if "implements" in spec
                        else (list(existing.implements) if existing else None)
                    )
                    merged_id_fields = (
                        list(dict.fromkeys((list(existing.identity_fields) if existing else []) + list(spec["identity_fields"] or [])))
                        if "identity_fields" in spec
                        else (list(existing.identity_fields) if existing else None)
                    )
                    merged_constraints = (
                        {**(dict(existing.constraints) if existing else {}), **dict(spec["constraints"] or {})}
                        if "constraints" in spec
                        else (dict(existing.constraints) if existing else None)
                    )
                    desc = spec["description"] if "description" in spec else (existing.description if existing else "")
                    parent = spec["parent"] if "parent" in spec else (existing.parent if existing else None)
                    defs = spec["definitions"] if "definitions" in spec else (list(existing.definitions) if existing else None)
                    self.define(
                        name,
                        description=desc or "",
                        aliases=merged_aliases,
                        synonyms=merged_syns,
                        props=merged_props,
                        required=merged_req,
                        index=merged_idx,
                        identity_fields=merged_id_fields,
                        definitions=defs,
                        parent=parent,
                        survivorship=merged_surv,
                        implements=merged_impls,
                        constraints=merged_constraints,
                    )
                    summary["entities_upserted"].append(name)

                # 3. Upsert relations
                for spec in relations or []:
                    if not isinstance(spec, dict) or not (spec.get("type") or spec.get("name")):
                        raise ValidationError("relation patch entry requires type", code="invalid_schema", field="relations")
                    rel_type = normalize_rel_type(spec.get("type") or spec.get("name"))
                    self.define_relation(
                        rel_type,
                        description=spec.get("description") or "",
                        from_types=spec.get("from_types"),
                        to_types=spec.get("to_types"),
                        cardinality=spec.get("cardinality"),
                        max_outgoing=spec.get("max_outgoing"),
                        max_incoming=spec.get("max_incoming"),
                        from_max=spec.get("from_max"),
                        to_max=spec.get("to_max"),
                        synonyms=spec.get("synonyms"),
                        from_name=spec.get("from_name"),
                        to_name=spec.get("to_name"),
                    )
                    summary["relations_upserted"].append(rel_type)

                # 4. Remove fields from entity types
                for item in remove_fields or []:
                    if isinstance(item, (tuple, list)) and len(item) == 2:
                        ent_name, field_name = str(item[0]), str(item[1])
                    elif isinstance(item, dict) and item.get("entity") and item.get("field"):
                        ent_name, field_name = str(item["entity"]), str(item["field"])
                    else:
                        raise ValidationError(
                            "remove_fields items must be (entity, field) tuples or {'entity', 'field'} dicts",
                            code="invalid_schema",
                            field="remove_fields",
                        )
                    spec = kb.catalog.entity_types.get(ent_name)
                    if spec is None:
                        raise ValidationError(f"unknown entity type {ent_name}", code="unknown_entity_type", field="remove_fields")
                    if field_name not in spec.props:
                        raise ValidationError(
                            f"field {field_name} does not exist on {ent_name}",
                            code="missing_field",
                            field=field_name,
                        )
                    new_props = {k: v for k, v in spec.props.items() if k != field_name}
                    new_req = [k for k in spec.required if k != field_name]
                    new_idx = [k for k in spec.indexed if k != field_name]
                    new_surv = {k: v for k, v in spec.survivorship.items() if k != field_name}
                    new_id = [k for k in spec.identity_fields if k != field_name]
                    new_constraints = {k: v for k, v in spec.constraints.items() if k != field_name}
                    self.define(
                        spec.name,
                        description=spec.description,
                        aliases=spec.aliases,
                        synonyms=spec.synonyms,
                        props=new_props,
                        required=new_req,
                        index=new_idx,
                        identity_fields=new_id,
                        definitions=spec.definitions,
                        parent=spec.parent,
                        survivorship=new_surv,
                        implements=spec.implements,
                        constraints=new_constraints,
                    )
                    summary["fields_removed"].append((ent_name, field_name))

                # 5. Remove relations before checking entity references
                for raw_rel in remove_relations or []:
                    rel_type = normalize_rel_type(str(raw_rel))
                    if rel_type not in kb.catalog.relation_types:
                        raise ValidationError(
                            f"unknown relation type {rel_type}",
                            code="unknown_relation_type",
                            field="remove_relations",
                        )
                    kb.db.execute(
                        "DELETE FROM ol_relation_type WHERE namespace = ? AND type = ?",
                        (kb.namespace, rel_type),
                    )
                    store_link_names(kb.db, kb.namespace, rel_type, None, None)
                    kb._catalog = None
                    summary["relations_removed"].append(rel_type)

                # 6. Referentially-safe entity type removals
                remove_set = set(str(x) for x in (remove_entities or []))
                for ent_name in remove_entities or []:
                    name = str(ent_name)
                    if name not in kb.catalog.entity_types:
                        raise ValidationError(
                            f"unknown entity type {name}",
                            code="unknown_entity_type",
                            field="remove_entities",
                        )
                    for rel_spec in kb.catalog.relation_types.values():
                        if name in rel_spec.from_types or name in rel_spec.to_types:
                            raise ValidationError(
                                f"cannot remove entity type {name}: referenced by relation {rel_spec.type}",
                                code="entity_type_in_use",
                                field="remove_entities",
                            )
                    for other in kb.catalog.entity_types.values():
                        if other.parent == name and other.name not in remove_set:
                            raise ValidationError(
                                f"cannot remove entity type {name}: parent of {other.name}",
                                code="entity_type_in_use",
                                field="remove_entities",
                            )
                    kb.db.execute(
                        "DELETE FROM ol_entity_type WHERE namespace = ? AND name = ?",
                        (kb.namespace, name),
                    )
                    for meta_key in ("schema:implements", "schema:identity_fields", "schema:constraints"):
                        raw_meta = kb.db.fetchone(
                            "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
                            (kb.namespace, meta_key),
                        )
                        if raw_meta:
                            mapping = loads(raw_meta["value"], {})
                            if isinstance(mapping, dict) and name in mapping:
                                mapping.pop(name, None)
                                kb.db.execute(
                                    """
                                    INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
                                    ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
                                    """,
                                    (kb.namespace, meta_key, dumps(mapping)),
                                )
                    kb._catalog = None
                    summary["entities_removed"].append(name)

                # 7. Optional existing-data conformance check (TypeDB / TerminusDB weakening-vs-strengthening guard)
                if check_existing_data:
                    kb._catalog = None
                    touched_types = list(dict.fromkeys(summary["entities_upserted"]))
                    for iface_name in summary["interfaces_upserted"]:
                        for impl_type in kb.catalog.implementers(iface_name):
                            if impl_type not in touched_types:
                                touched_types.append(impl_type)
                    for type_name in touched_types:
                        rows = kb.db.fetchall(
                            """
                            SELECT id, props FROM ol_entity
                            WHERE namespace = ? AND type = ? AND archived_at IS NULL AND merged_into IS NULL
                            ORDER BY id
                            """,
                            (kb.namespace, type_name),
                        )
                        for row in rows:
                            warnings = check_entity(kb.catalog, type_name, loads(row["props"], {}), "warn")
                            if warnings:
                                first = warnings[0]
                                raise ValidationError(
                                    f"existing entity {row['id']} violates patched schema: {first.message}",
                                    code="existing_data_violation",
                                    field=first.field or type_name,
                                )
        finally:
            kb._catalog = None
        return summary

    def propose_patch(
        self,
        *,
        min_nodes: int = 3,
        min_field_ratio: float = 0.5,
        enum_max_values: int = 8,
        infer_enums: bool = True,
        infer_relations: bool = True,
        instruction: str | None = None,
        use_llm: bool = False,
        llm: Any = None,
    ) -> SchemaPatchProposal:
        """Propose a reviewable `SchemaPatchProposal` from live graph data (Tier 0 deterministic, opt-in LLM)."""
        return propose_schema_patch(
            self._kb,
            min_nodes=min_nodes,
            min_field_ratio=min_field_ratio,
            enum_max_values=enum_max_values,
            infer_enums=infer_enums,
            infer_relations=infer_relations,
            instruction=instruction,
            use_llm=use_llm,
            llm=llm,
        )

    def propose(
        self,
        *,
        min_nodes: int = 3,
        min_field_ratio: float = 0.5,
        enum_max_values: int = 8,
        infer_enums: bool = True,
        infer_relations: bool = True,
        instruction: str | None = None,
        use_llm: bool = False,
        llm: Any = None,
    ) -> SchemaPatchProposal:
        """Propose a reviewable schema patch (unified verb for `propose_patch`)."""
        return self.propose_patch(
            min_nodes=min_nodes,
            min_field_ratio=min_field_ratio,
            enum_max_values=enum_max_values,
            infer_enums=infer_enums,
            infer_relations=infer_relations,
            instruction=instruction,
            use_llm=use_llm,
            llm=llm,
        )

    def apply(
        self,
        proposal: SchemaPatchProposal,
        *,
        dry_run: bool = True,
        allow_strengthening: bool = False,
        check_existing_data: bool = True,
    ) -> dict[str, Any]:
        """Apply or dry-run preview a `SchemaPatchProposal` (unified verb for `apply_proposal`)."""
        return self.apply_proposal(
            proposal,
            dry_run=dry_run,
            allow_strengthening=allow_strengthening,
            check_existing_data=check_existing_data,
        )

    def apply_proposal(
        self,
        proposal: SchemaPatchProposal,
        *,
        dry_run: bool = True,
        allow_strengthening: bool = False,
        check_existing_data: bool = True,
    ) -> dict[str, Any]:
        """Validate or apply a `SchemaPatchProposal` with weakening/strengthening gating and rolled-back dry-run."""
        kb = self._kb
        if not isinstance(proposal, SchemaPatchProposal):
            raise ValidationError("proposal must be a SchemaPatchProposal", code="invalid_schema", field="proposal")
        classification = classify_schema_patch(kb.catalog, proposal)
        if classification == "noop" or proposal.is_empty:
            return {
                "applied": False,
                "dry_run": bool(dry_run),
                "classification": "noop",
                "entities_upserted": [],
                "relations_upserted": [],
                "interfaces_upserted": [],
                "fields_removed": [],
                "relations_removed": [],
                "entities_removed": [],
            }
        if classification == "strengthening" and not allow_strengthening:
            raise ValidationError(
                "strengthening schema proposal requires allow_strengthening=True",
                code="strengthening_requires_approval",
                field="proposal",
            )

        kwargs = proposal.to_patch_kwargs()
        if dry_run:
            class _DryRunRollback(Exception):
                def __init__(self, summary: dict[str, Any]):
                    self.summary = summary

            try:
                with kb.db.transaction():
                    summary = self.patch(**kwargs, check_existing_data=check_existing_data)
                    raise _DryRunRollback(summary)
            except _DryRunRollback as preview:
                return {
                    "applied": False,
                    "dry_run": True,
                    "classification": classification,
                    **preview.summary,
                }
            finally:
                kb._catalog = None

        when = kb.now()
        with kb.db.transaction():
            summary = self.patch(**kwargs, check_existing_data=check_existing_data)
            kb._write_audit(
                stage="schema_evolution",
                target_id=kb.namespace,
                tier_used=proposal.tier_used,
                model=proposal.model,
                verdict="applied",
                reason="; ".join(proposal.reasons) if proposal.reasons else f"applied {classification} schema patch",
                confidence=1.0,
                meta={"classification": classification, **summary},
                when=when,
            )
            kb._emit("schema.patched", kb.namespace, when=when, classification=classification, **summary)
        return {
            "applied": True,
            "dry_run": False,
            "classification": classification,
            **summary,
        }


class _MaintenanceResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def decay(self, half_life_days: float = 30, dry_run: bool = True):
        """Recompute entity relevance scores using exponential decay from last update/usage."""
        return decay(self._kb, half_life_days=half_life_days, dry_run=dry_run)

    def prune(
        self,
        *,
        min_relevance: float | None = None,
        older_than: str | None = None,
        types: list[str] | None = None,
        relation_types: list[str] | None = None,
        include_certified: bool = False,
        delete: bool = False,
        dry_run: bool = True,
    ) -> PruneResult:
        """Archive or delete low-relevance/stale entities and relations (dry-run by default)."""
        return prune(
            self._kb,
            min_relevance=min_relevance,
            older_than=older_than,
            types=types,
            relation_types=relation_types,
            include_certified=include_certified,
            delete=delete,
            dry_run=dry_run,
        )

    def duplicates(self, type: str | None = None):
        """Scan for candidate duplicate entity pairs excluding rejected do-not-merge pairs."""
        return duplicates(self._kb, type)

    def dedupe_relations(self, dry_run: bool = True):
        """Detect or retire duplicate active relations sharing `(from_id, type, to_id)`."""
        return dedupe_relations(self._kb, dry_run=dry_run)

    def reindex_embeddings(self, type: str | None = None, batch_size: int = 64):
        """Compute and cache entity embeddings in `ol_embedding` for active entities."""
        return reindex_embeddings(self._kb, type_name=type, batch_size=batch_size)

    def expire(
        self,
        type: str,
        *,
        date_field: str = "expires_at",
        status_field: str = "status",
        active_statuses: list[str] | set[str] | tuple[str, ...] | None = None,
        expired_status: str = "expired",
        source: str = "sla_policy",
        unpin_fields: list[str] | None = None,
        retire_relations: list[str] | None = None,
        unpin_related: dict[str, list[str]] | None = None,
        dry_run: bool = True,
    ) -> ExpirePlan:
        """Expire time-bounded entities past `date_field`, optionally retiring links and auto-unpinning fields."""
        return expire_entities(
            self._kb,
            type,
            date_field=date_field,
            status_field=status_field,
            active_statuses=active_statuses,
            expired_status=expired_status,
            source=source,
            unpin_fields=unpin_fields,
            retire_relations=retire_relations,
            unpin_related=unpin_related,
            dry_run=dry_run,
        )

    def overdue(
        self,
        type: str,
        *,
        due_field: str = "due_date",
        status_field: str = "status",
        active_statuses: list[str] | set[str] | tuple[str, ...] | None = None,
        severity_field: str | None = None,
    ) -> list[Entity]:
        """Return active entities of `type` past `due_field`, ordered by severity rank then due date."""
        return overdue_entities(
            self._kb,
            type,
            due_field=due_field,
            status_field=status_field,
            active_statuses=active_statuses,
            severity_field=severity_field,
        )

    def orphans(
        self,
        type: str,
        *,
        relation_type: str,
        direction: str = "incoming",
        actor_active_field: str | None = None,
    ) -> OrphanReport:
        """Detect entities missing an active `relation_type` link or linked solely to inactive counterparties."""
        return orphan_entities(
            self._kb,
            type,
            relation_type=relation_type,
            direction=direction,
            actor_active_field=actor_active_field,
        )

    def conflict_digest(self, *, since: Any = None, limit: int = 50) -> list[AuditEntry]:
        """Return recent `pinned_kept`, `survivorship_kept`, and `reject_new` lock/conflict audit entries."""
        return conflict_digest(self._kb, since=since, limit=limit)

    def propose_schema(
        self,
        *,
        min_nodes: int = 3,
        min_field_ratio: float = 0.5,
        enum_max_values: int = 8,
        infer_enums: bool = True,
        infer_relations: bool = True,
        instruction: str | None = None,
        use_llm: bool = False,
        llm: Any = None,
    ) -> SchemaPatchProposal:
        """Run passive schema induction during maintenance and return a reviewable `SchemaPatchProposal`."""
        return self._kb.schema.propose_patch(
            min_nodes=min_nodes,
            min_field_ratio=min_field_ratio,
            enum_max_values=enum_max_values,
            infer_enums=infer_enums,
            infer_relations=infer_relations,
            instruction=instruction,
            use_llm=use_llm,
            llm=llm,
        )


class _AuditResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def list(
        self,
        stage: str | None = None,
        target_id: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page:
        """Return a cursor-paginated `Page` of audit entries, optionally filtered by stage or target."""
        kb = self._kb
        clauses = ["namespace = ?"]
        params: list[Any] = [kb.namespace]
        if stage:
            clauses.append("stage = ?")
            params.append(str(stage))
        if target_id:
            clauses.append("target_id = ?")
            params.append(str(target_id))
        decoded = cursor_decode(cursor)
        if decoded:
            clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
            params.extend([decoded["created_at"], decoded["created_at"], decoded["id"]])
        lim = max(1, int(limit))
        params.append(lim + 1)
        rows = kb.db.fetchall(
            f"""
            SELECT * FROM ol_audit
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            params,
        )
        return paginate_rows(
            rows,
            lim,
            audit_from_row,
            cursor_key=lambda last, _row: {"created_at": last.created_at, "id": last.id},
        )


class _ContradictionResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def list(self):
        """List active relation groups that violate schema cardinality constraints."""
        return contradictions(self._kb)


class _UsageResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def hit(self, target_id: str, weight: int = 1) -> None:
        """Increment an entity's usage counter and stamp `usage_at` for relevance decay."""
        kb = self._kb
        try:
            eid, _, _ = kb._canonical(target_id)
        except ValidationError:
            eid = target_id
        row = kb._entity_row(eid)
        if row is None:
            raise NotFoundError(f"{target_id} was not found", code="not_found", field="id")
        when = kb.now()
        kb.db.execute(
            """
            UPDATE ol_entity
            SET usage_count = usage_count + ?, usage_at = ?
            WHERE namespace = ? AND id = ?
            """,
            (weight, when, kb.namespace, eid),
        )


class _MetaResource:
    def __init__(self, kb: KB):
        self._kb = kb

    def get(self, key: str, default: Any = None) -> Any:
        """Fetch a JSON-serialized namespace metadata value by `key`."""
        row = self._kb.db.fetchone(
            "SELECT value FROM ol_meta WHERE namespace = ? AND key = ?",
            (self._kb.namespace, key),
        )
        if row is None:
            return default
        return loads(row["value"], default)

    def set(self, key: str, value: Any) -> None:
        """Store or overwrite a JSON-serialized namespace metadata value at `key`."""
        self._kb.db.execute(
            """
            INSERT INTO ol_meta (namespace, key, value) VALUES (?, ?, ?)
            ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value
            """,
            (self._kb.namespace, key, dumps(value)),
        )

    def delete(self, key: str) -> bool:
        """Delete namespace metadata at `key`; returns True if a row was removed."""
        cur = self._kb.db.execute(
            "DELETE FROM ol_meta WHERE namespace = ? AND key = ?",
            (self._kb.namespace, key),
        )
        return cur.rowcount > 0

    def list(self, *, prefix: str = "") -> dict[str, Any]:
        """List namespace metadata entries, optionally filtered by key `prefix`."""
        if prefix:
            rows = self._kb.db.fetchall(
                "SELECT key, value FROM ol_meta WHERE namespace = ? AND key LIKE ? ESCAPE '\\' ORDER BY key",
                (
                    self._kb.namespace,
                    prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",
                ),
            )
        else:
            rows = self._kb.db.fetchall(
                "SELECT key, value FROM ol_meta WHERE namespace = ? ORDER BY key",
                (self._kb.namespace,),
            )
        return {str(row["key"]): loads(row["value"], None) for row in rows}
