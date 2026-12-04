"""End-to-end Compliance Ops & Continuous Controls Monitoring LedgerService on `ontolite`.

Follows `docs/guides/modeling-schema.md`:
- Normalized multi-framework crosswalk: `Control -[:MAPS_TO (M:N)]-> FrameworkRequirement -[:PART_OF_REGULATION (N:1)]-> Regulation`
  (no denormalized `framework` / `framework_ref` strings inside `Control`)
- Normalized Evidence actor provenance: `Evidence -[:COLLECTED_BY (N:1)]-> Owner` and
  `Evidence -[:REVIEWED_BY (N:1)]-> Owner` (no raw owner-ID string foreign keys)
- Human-readable business keys (`CON-007`, `REQ-001`, `REG-001`, `OWN-001`, `SYS-001`,
  `EVD-001`, `EXC-001`, `FND-001`) indexed in `external_ids={"ledger_key": ...}`
- Per-field survivorship (`source_priority`, `most_recent_source_time`, `longest`),
  CCO/auditor field pins (`pin`), and certified relation locks (`certify`)
- Bi-temporal auditor reconstruction (`as_of` / `known_at`), materialized SQL views,
  read-only MCP copilot tools, and caller-triggered maintenance sweeps

Run offline with zero dependencies:
    PYTHONPATH=src python3 examples/compliance_ledger.py
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

import ontolite
from ontolite import KB, Event, Schema, Service, ToolRegistry, entity, prop, relation, source_priority


# ---------------------------------------------------------------------------
# 1. Domain Ontology (Field-level `prop(...)` indexing & survivorship)
# ---------------------------------------------------------------------------

CCO_LADDER = source_priority("cco_review", "auditor", "vanta", "scanner")
RISK_LADDER = source_priority("cco_review", "auditor", "scanner")
EVIDENCE_LADDER = source_priority("sla_policy", "auditor", "cco_review", "vanta", "scanner")


@entity()
class Control:
    """Governed internal control (`CON-007`); framework refs live on `FrameworkRequirement` via `MAPS_TO`."""

    key: str = prop(index=True)                                                 # e.g. "CON-007"
    control_domain: str = prop(index=True)                                      # e.g. "Access Control"
    control_type: str = prop(index=True)                                        # "preventive" | "detective" | "corrective"
    automation_level: str = prop(index=True)                                    # "automated" | "semi_automated" | "manual"
    frequency: str = prop(index=True)                                           # "continuous" | "daily" | "quarterly" | "annual"
    status: str = prop(index=True, survivorship=CCO_LADDER)                     # "passing" | "failing" | "waived" | "not_applicable"
    implementation_status: str = prop(index=True, survivorship=CCO_LADDER)      # "implemented" | "partially_implemented" | "planned"
    effectiveness: str = prop(index=True, survivorship=CCO_LADDER)              # "effective" | "ineffective" | "not_tested"
    risk_rating: str = prop(default="medium", index=True, survivorship=RISK_LADDER)
    objective: str = ""
    test_procedure: str = prop(default="", survivorship="longest")
    evidence_spec: str = ""
    last_tested_at: str | None = prop(default=None, survivorship="most_recent_source_time")
    next_review_at: str | None = None
    control_notes: str = prop(default="", survivorship="longest")


@entity()
class FrameworkRequirement:
    """Individual regulatory or framework clause (`REQ-001` -> e.g. `AC-2`, `CC6.1`, `A.8.5`)."""

    key: str = prop(index=True)
    ref_code: str = prop(index=True)
    category: str = prop(index=True)
    mandatory: bool = prop(default=True, index=True)
    description: str = ""


@entity()
class Regulation:
    """Regulatory regime or assurance standard (`REG-001` = SOC 2 Type II, `REG-002` = ISO 27001)."""

    key: str = prop(index=True)
    standard: str = prop(index=True)
    version: str = ""
    jurisdiction: str = prop(default="Global", index=True)
    authority: str = ""
    mandatory: bool = prop(default=False, index=True)
    effective_date: str = ""
    audit_cycle: str = prop(default="annual", index=True)
    next_audit_date: str | None = None


@entity()
class Owner:
    """Accountable control owner, operator, approver, or auditor (`OWN-001`)."""

    key: str = prop(index=True)
    email: str = prop(index=True)
    role: str = prop(index=True)
    department: str = prop(index=True)
    title: str = ""
    can_approve_waivers: bool = False
    active: bool = prop(default=True, index=True)


@entity()
class SystemAsset:
    """In-scope production system or infrastructure boundary governed by controls (`SYS-001`)."""

    key: str = prop(index=True)
    environment: str = prop(index=True)
    criticality: str = prop(index=True)
    data_classification: str = prop(index=True)
    owner_team: str = ""


@entity()
class Evidence:
    """Tamper-evident audit evidence record (`EVD-001`); actors link via `COLLECTED_BY` / `REVIEWED_BY`."""

    key: str = prop(index=True)
    evidence_type: str = prop(index=True)
    status: str = prop(index=True, survivorship=EVIDENCE_LADDER)
    collection_method: str = prop(index=True)
    source_system: str = prop(index=True)
    period: str = prop(index=True)
    collected_at: str = ""
    valid_until: str = prop(default="", index=True)
    uri: str = ""
    sha256: str = ""
    notes: str = prop(default="", survivorship="longest")


@entity()
class ExceptionWaiver:
    """Time-bound risk waiver (`EXC-001`) with compensating controls and remediation plan."""

    key: str = prop(index=True)
    status: str = prop(index=True)
    risk_level: str = prop(index=True)
    expires_at: str = prop(index=True)
    approved_at: str | None = None
    compensating_control: str = ""
    remediation_plan: str = ""
    ticket_ref: str = ""


@entity()
class Finding:
    """Audit or security finding (`FND-001`) linked to impacted controls."""

    key: str = prop(index=True)
    severity: str = prop(index=True)
    status: str = prop(index=True)
    source: str = prop(index=True)
    detected_at: str = ""
    due_date: str = prop(default="", index=True)
    root_cause: str = ""
    remediation_plan: str = ""
    summary: str = ""


# -- Normalized Relations (Explicit Cardinalities) --------------------------


@relation(from_types=["Owner"], to_types=["Control"], to_max=1)
class Owns:
    """1:N — one owner can own many controls; each control has at most one accountable owner."""


@relation(from_types=["FrameworkRequirement"], to_types=["Regulation"], from_max=1)
class PartOfRegulation:
    """N:1 — each requirement clause belongs to exactly one Regulation."""


@relation(from_types=["Control"], to_types=["FrameworkRequirement"])
class MapsTo:
    """M:N — one control satisfies many framework clauses, and one clause can require many controls."""


@relation(from_types=["ExceptionWaiver"], to_types=["Control"])
class Waives:
    """M:N — links an approved risk waiver to the control(s) it covers."""


@relation(from_types=["Finding"], to_types=["Control"])
class Affects:
    """M:N — links an audit/security finding to the control(s) it impacts."""


@relation(from_types=["Control"], to_types=["SystemAsset"])
class Scopes:
    """M:N — binds controls to the in-scope production systems they govern."""


@relation(from_types=["Evidence"], to_types=["Control"])
class Evidences:
    """M:N — attaches tamper-evident `Evidence` to the control(s) it substantiates."""


@relation(from_types=["Evidence"], to_types=["Owner"], from_max=1, from_name="collector", to_name="collected_evidence")
class CollectedBy:
    """N:1 — records which `Owner` (human or automation principal) collected an `Evidence` artifact."""


@relation(from_types=["Evidence"], to_types=["Owner"], from_max=1, from_name="reviewer", to_name="reviewed_evidence")
class ReviewedBy:
    """N:1 — records which `Owner` (auditor/CCO) reviewed an `Evidence` artifact."""


COMPLIANCE_SCHEMA = Schema.from_models(
    [
        Control,
        FrameworkRequirement,
        Regulation,
        Owner,
        SystemAsset,
        Evidence,
        ExceptionWaiver,
        Finding,
        Owns,
        PartOfRegulation,
        MapsTo,
        Waives,
        Affects,
        Scopes,
        Evidences,
        CollectedBy,
        ReviewedBy,
    ]
)


# ---------------------------------------------------------------------------
# 2. ComplianceLedgerService Product Layer
# ---------------------------------------------------------------------------


class ComplianceLedgerService:
    """Domain service backed by `ontolite.Service` (Schema + Views + Events + Actions + Maintenance)."""

    def __init__(self, db_path: Path, *, program: str = "soc2_2026", clock: Any = None):
        self.program = program
        self.conflict_events: list[Event] = []
        self._maintenance_period = "2026-Q1"
        self.service = Service(
            name=f"compliance:{program}",
            schema=COMPLIANCE_SCHEMA,
            schema_mode="strict",
            views=("Control", "FrameworkRequirement", "Evidence"),
            maintenance_defaults=True,
        )

        @self.service.on("conflict.*")
        def _record_conflict(_kb: KB, event: Event) -> None:
            self.conflict_events.append(event)

        @self.service.read("compliance_audit_posture", expose_mcp=True)
        def _op_audit_posture(kb: KB, control_key: str, as_of: str, known_at: str) -> dict[str, Any]:
            """Reconstruct a control's bi-temporal compliance posture by business key (e.g. `CON-007`)."""
            return self.audit_posture_at(control_key, as_of=as_of, known_at=known_at)

        @self.service.read("compliance_regulation_coverage", expose_mcp=True)
        def _op_regulation_coverage(kb: KB, regulation_key: str) -> dict[str, Any]:
            """Report mapped controls and unmapped requirement gaps for a Regulation (e.g. `REG-002`)."""
            return self.regulation_coverage_report(regulation_key)

        @self.service.write("review_evidence", source="auditor", atomic=True, audit=True, idempotent=True)
        def _op_review_evidence(
            kb: KB,
            *,
            evidence_ref: str,
            reviewer_ref: str,
            accepted: bool,
            notes: str = "",
        ):
            """Auditor/CCO review of Evidence with atomic pin & relation certification."""
            return self._review_evidence_impl(
                evidence_ref,
                reviewer_ref=reviewer_ref,
                accepted=accepted,
                notes=notes,
            )

        @self.service.write("approve_waiver", source="cco_review", atomic=True, audit=True, idempotent=True)
        def _op_approve_waiver(kb: KB, **kwargs: Any) -> dict[str, Any]:
            """Verify approver authority, mint waiver, pin control status, and certify links."""
            kwargs.pop("actor", None)
            kwargs.pop("idempotency_key", None)
            return self._approve_waiver_impl(**kwargs)

        @self.service.write("record_retroactive_finding", source="auditor", atomic=True, audit=True, idempotent=True)
        def _op_record_retroactive_finding(kb: KB, **kwargs: Any) -> dict[str, Any]:
            """Record a backdated audit finding without erasing prior close history."""
            kwargs.pop("actor", None)
            kwargs.pop("idempotency_key", None)
            return self._record_retroactive_finding_impl(**kwargs)

        @self.service.every("1d", name="expire_waivers")
        def _maint_expire_waivers(_kb: KB, dry_run: bool = True) -> dict[str, Any]:
            return self.expire_waivers(dry_run=dry_run)

        @self.service.every("1d", name="evidence_slas")
        def _maint_evidence_slas(_kb: KB, dry_run: bool = True) -> dict[str, Any]:
            return self.audit_evidence_slas(period=self._maintenance_period, dry_run=dry_run)

        @self.service.every("1d", name="owner_hygiene", mutate=False)
        def _maint_owner_hygiene(_kb: KB) -> dict[str, Any]:
            return self.audit_control_owners()

        @self.service.every("6h", name="overdue_findings", mutate=False)
        def _maint_overdue_findings(_kb: KB) -> list[dict[str, Any]]:
            return self.escalate_overdue_findings()

        self.kb: KB = self.service.open(
            db_path,
            namespace=program,
            contradiction="supersede",
            clock=clock,
        )
        self.control_view = self.kb.schema.view_name("Control")
        self.requirement_view = self.kb.schema.view_name("FrameworkRequirement")
        self.evidence_view = self.kb.schema.view_name("Evidence")

    def close(self) -> None:
        self.kb.close()

    def __enter__(self) -> ComplianceLedgerService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def next_key(self, prefix: str) -> str:
        """Mint the next sequential business key (`CON-001`, `REQ-001`, `EXC-001`, `FND-001`, `EVD-001`)."""
        clean = prefix.strip().upper()
        seq = int(self.kb.meta.get(f"seq:{clean}", 0)) + 1
        self.kb.meta.set(f"seq:{clean}", seq)
        return f"{clean}-{seq:03d}"

    def resolve_ref(self, ref: str) -> str:
        """Accept either a business key (`CON-007`, `REQ-001`, `EVD-001`) or a canonical entity ID."""
        if ":" in ref:
            return ref
        key = ref.strip().upper()
        page = self.kb.entities.list(external_id=("ledger_key", key), limit=1)
        if page.items:
            return page.items[0].id
        raise KeyError(f"Unknown compliance ledger key: {ref!r}")

    def get_by_key(self, key: str, *, as_of: str | None = None, known_at: str | None = None):
        """Fetch any ledger item by business key (e.g. `CON-007`), with optional bi-temporal travel."""
        return self.kb.entities.get(self.resolve_ref(key), as_of=as_of, known_at=known_at)

    def sync_scanner_snapshot(
        self,
        *,
        controls: list[dict[str, Any]],
        owners: list[dict[str, Any]] | None = None,
        regulations: list[dict[str, Any]] | None = None,
        requirements: list[dict[str, Any]] | None = None,
        systems: list[dict[str, Any]] | None = None,
        relations: list[dict[str, Any]] | None = None,
        as_of: str,
        source: str = "scanner",
    ) -> dict[str, Any]:
        """Ingest a compliance scanner or GRC snapshot using normalized entities and relations."""
        entities_payload: list[dict[str, Any]] = []
        relations_payload: list[dict[str, Any]] = list(relations or [])

        for item in regulations or []:
            key = item["key"].strip().upper()
            reg_props: dict[str, Any] = {
                "key": key,
                "standard": item["standard"],
                "version": item.get("version", ""),
                "jurisdiction": item.get("jurisdiction", "Global"),
                "authority": item.get("authority", ""),
                "mandatory": bool(item.get("mandatory", False)),
                "effective_date": item.get("effective_date", ""),
                "audit_cycle": item.get("audit_cycle", "annual"),
            }
            if item.get("next_audit_date") is not None:
                reg_props["next_audit_date"] = item["next_audit_date"]
            entities_payload.append(
                {
                    "id": ontolite.entity_id("Regulation", key),
                    "type": "Regulation",
                    "name": item["name"],
                    "aliases": [key, item["standard"]],
                    "external_ids": {"ledger_key": key},
                    "props": reg_props,
                }
            )

        for item in requirements or []:
            key = item["key"].strip().upper()
            req_id = ontolite.entity_id("FrameworkRequirement", key)
            entities_payload.append(
                {
                    "id": req_id,
                    "type": "FrameworkRequirement",
                    "name": item["title"],
                    "aliases": [key, item["ref_code"]],
                    "external_ids": {"ledger_key": key, "ref_code": item["ref_code"]},
                    "props": {
                        "key": key,
                        "ref_code": item["ref_code"],
                        "category": item["category"],
                        "mandatory": bool(item.get("mandatory", True)),
                        "description": item.get("description", ""),
                    },
                }
            )
            if item.get("regulation_key"):
                reg_id = ontolite.entity_id("Regulation", item["regulation_key"].strip().upper())
                relations_payload.append(
                    {"from_entity": req_id, "type": "PART_OF_REGULATION", "to_entity": reg_id}
                )

        for item in owners or []:
            key = item["key"].strip().upper()
            entities_payload.append(
                {
                    "id": ontolite.entity_id("Owner", key),
                    "type": "Owner",
                    "name": item["name"],
                    "aliases": [key, item["email"]],
                    "external_ids": {"ledger_key": key, "email": item["email"]},
                    "props": {
                        "key": key,
                        "email": item["email"],
                        "role": item["role"],
                        "department": item["department"],
                        "title": item.get("title", ""),
                        "can_approve_waivers": bool(item.get("can_approve_waivers", False)),
                        "active": bool(item.get("active", True)),
                    },
                }
            )

        for item in systems or []:
            key = item["key"].strip().upper()
            entities_payload.append(
                {
                    "id": ontolite.entity_id("SystemAsset", key),
                    "type": "SystemAsset",
                    "name": item["name"],
                    "aliases": [key],
                    "external_ids": {"ledger_key": key},
                    "props": {
                        "key": key,
                        "environment": item["environment"],
                        "criticality": item["criticality"],
                        "data_classification": item["data_classification"],
                        "owner_team": item.get("owner_team", ""),
                    },
                }
            )

        for item in controls:
            key = item["key"].strip().upper()
            control_id = ontolite.entity_id("Control", key)
            external_ids = {"ledger_key": key, **dict(item.get("external_ids") or {})}
            ctrl_props: dict[str, Any] = {
                "key": key,
                "control_domain": item["control_domain"],
                "control_type": item["control_type"],
                "automation_level": item["automation_level"],
                "frequency": item["frequency"],
                "status": item["status"],
                "implementation_status": item["implementation_status"],
                "effectiveness": item["effectiveness"],
                "risk_rating": item.get("risk_rating", "medium"),
                "objective": item.get("objective", ""),
                "test_procedure": item.get("test_procedure", ""),
                "evidence_spec": item.get("evidence_spec", ""),
                "last_tested_at": item.get("last_tested_at", as_of),
                "control_notes": item.get("control_notes", ""),
            }
            if item.get("next_review_at") is not None:
                ctrl_props["next_review_at"] = item["next_review_at"]
            entities_payload.append(
                {
                    "id": control_id,
                    "type": "Control",
                    "name": item["title"],
                    "domain": item.get("business_unit", "cloud_infra"),
                    "aliases": [key],
                    "external_ids": external_ids,
                    "source_times": {source: {"updated_at": as_of}},
                    "event_time": as_of,
                    "props": ctrl_props,
                }
            )

        res = self.kb.insert.facts(
            {"entities": entities_payload, "relations": relations_payload},
            source=source,
            event_time=as_of,
            resolver="exact",
        )
        return {
            "entities_written": len(res.entities),
            "relations_written": len(res.relations),
            "warnings": [(w.code, w.field, w.message) for w in res.warnings],
        }

    def map_control_to_requirement(
        self,
        control_ref: str,
        requirement_ref: str,
        *,
        coverage: str = "full",
        rationale: str = "",
        certify_by_ref: str | None = None,
    ):
        """Link a `Control` to a `FrameworkRequirement` (`M:N`) with edge props and optional auditor certification."""
        control_id = self.resolve_ref(control_ref)
        req_id = self.resolve_ref(requirement_ref)
        with self.kb.batch():
            rel = self.kb.relations.create(
                control_id,
                "MAPS_TO",
                req_id,
                props={"coverage": coverage, "rationale": rationale},
            )
            if certify_by_ref:
                rel = self.kb.relations.certify(rel.id, by=self.resolve_ref(certify_by_ref))
            return rel

    def collect_evidence(
        self,
        *,
        control_ref: str,
        title: str,
        evidence_type: str,
        collection_method: str,
        source_system: str,
        period: str,
        valid_until: str,
        collected_by_ref: str,
        uri: str,
        content_bytes: bytes,
        notes: str = "",
        evidence_key: str | None = None,
    ):
        """Mint a tamper-evident `Evidence` (`EVD-001`) linked via `EVIDENCES` and `COLLECTED_BY`."""
        control_id = self.resolve_ref(control_ref)
        collector_id = self.resolve_ref(collected_by_ref)
        digest = hashlib.sha256(content_bytes).hexdigest()
        with self.kb.batch():
            key = (evidence_key or self.next_key("EVD")).strip().upper()
            evd = self.kb.entities.create(
                title,
                "Evidence",
                id=ontolite.entity_id("Evidence", key),
                aliases=[key],
                external_ids={"ledger_key": key, "sha256": digest},
                props={
                    "key": key,
                    "evidence_type": evidence_type,
                    "status": "collected",
                    "collection_method": collection_method,
                    "source_system": source_system,
                    "period": period,
                    "collected_at": self.kb.now(),
                    "valid_until": valid_until,
                    "uri": uri,
                    "sha256": digest,
                    "notes": notes,
                },
                source="vanta",
            )
            self.kb.relations.create(evd.id, "EVIDENCES", control_id)
            self.kb.relations.create(evd.id, "COLLECTED_BY", collector_id)
            return evd

    def review_evidence(
        self,
        evidence_ref: str,
        *,
        reviewer_ref: str,
        accepted: bool,
        notes: str = "",
        idempotency_key: str | None = None,
    ):
        """Governed `@service.write` auditor/CCO review of `Evidence` (atomic + audited + idempotent)."""
        return self.service.actions.call(
            "review_evidence",
            self.kb,
            evidence_ref=evidence_ref,
            reviewer_ref=reviewer_ref,
            accepted=accepted,
            notes=notes,
            actor=reviewer_ref,
            idempotency_key=idempotency_key,
        )

    def _review_evidence_impl(
        self,
        evidence_ref: str,
        *,
        reviewer_ref: str,
        accepted: bool,
        notes: str = "",
    ):
        evd_id = self.resolve_ref(evidence_ref)
        reviewer_id = self.resolve_ref(reviewer_ref)
        verdict = "accepted" if accepted else "rejected"
        props: dict[str, Any] = {"status": verdict}
        if notes:
            props["notes"] = notes
        evd = self.kb.entities.update(
            evd_id,
            props=props,
            source="auditor",
            override_pins=True,
        )
        rev_rel = self.kb.relations.create(
            evd_id,
            "REVIEWED_BY",
            reviewer_id,
            props={"verdict": verdict},
        )
        if accepted:
            evd = self.kb.entities.pin(evd_id, ["status", "sha256"], by=reviewer_id)
            self.kb.relations.certify(rev_rel.id, by=reviewer_id)
            for rel in self.kb.relations.list(from_entity=evd_id, type="EVIDENCES").items:
                self.kb.relations.certify(rel.id, by=reviewer_id)
        return evd

    def ingest_approval_memo(self, text: str, *, source_id: str, event_time: str) -> dict[str, Any]:
        """Store an unstructured policy/approval memo and attach provenance quotes to entities."""
        res = self.kb.insert.text(
            text,
            source_id=source_id,
            source="cco_review",
            event_time=event_time,
            schema_mode="warn",
        )
        return {
            "entities": [e.id for e in res.entities],
            "relations": [r.id for r in res.relations],
            "warnings": [(w.code, w.message) for w in res.warnings],
        }

    def approve_waiver(
        self,
        *,
        control_ref: str,
        title: str,
        risk_level: str,
        expires_at: str,
        compensating_control: str,
        remediation_plan: str,
        ticket_ref: str,
        approver_ref: str,
        rationale: str,
        waiver_key: str | None = None,
        certify_owner_ref: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Governed `@service.write`: verify approver authority, mint `EXC-001`, pin status, certify links, and log decision."""
        return self.service.actions.call(
            "approve_waiver",
            self.kb,
            control_ref=control_ref,
            title=title,
            risk_level=risk_level,
            expires_at=expires_at,
            compensating_control=compensating_control,
            remediation_plan=remediation_plan,
            ticket_ref=ticket_ref,
            approver_ref=approver_ref,
            rationale=rationale,
            waiver_key=waiver_key,
            certify_owner_ref=certify_owner_ref,
            actor=approver_ref,
            idempotency_key=idempotency_key,
        )

    def _approve_waiver_impl(
        self,
        *,
        control_ref: str,
        title: str,
        risk_level: str,
        expires_at: str,
        compensating_control: str,
        remediation_plan: str,
        ticket_ref: str,
        approver_ref: str,
        rationale: str,
        waiver_key: str | None = None,
        certify_owner_ref: str | None = None,
    ) -> dict[str, Any]:
        control_id = self.resolve_ref(control_ref)
        approver_id = self.resolve_ref(approver_ref)
        approver = self.kb.entities.get(approver_id)
        if approver is None or not approver.props.get("can_approve_waivers"):
            raise PermissionError(f"{approver_ref!r} is not authorized to approve compliance waivers")

        with self.kb.batch():
            key = (waiver_key or self.next_key("EXC")).strip().upper()
            waiver = self.kb.entities.create(
                title,
                "ExceptionWaiver",
                id=ontolite.entity_id("ExceptionWaiver", key),
                aliases=[key, ticket_ref],
                external_ids={"ledger_key": key, "ticket": ticket_ref},
                props={
                    "key": key,
                    "status": "approved",
                    "risk_level": risk_level,
                    "expires_at": expires_at,
                    "approved_at": self.kb.now(),
                    "compensating_control": compensating_control,
                    "remediation_plan": remediation_plan,
                    "ticket_ref": ticket_ref,
                },
                source="cco_review",
            )
            waives_rel = self.kb.relations.create(waiver.id, "WAIVES", control_id)
            self.kb.relations.certify(waives_rel.id, by=approver_id)

            ctrl = self.kb.entities.update(
                control_id,
                props={
                    "status": "waived",
                    "control_notes": f"Waived under {key} ({ticket_ref}) until {expires_at}. Compensating: {compensating_control}",
                },
                source="cco_review",
                override_pins=True,
            )
            ctrl = self.kb.entities.pin(control_id, ["status"], by=approver_id)

            owner_rel = None
            if certify_owner_ref:
                owner_id = self.resolve_ref(certify_owner_ref)
                existing = self.kb.relations.list(from_entity=owner_id, to_entity=control_id, type="OWNS").items
                owner_rel = existing[0] if existing else self.kb.relations.create(owner_id, "OWNS", control_id)
                owner_rel = self.kb.relations.certify(owner_rel.id, by=approver_id)

            self.kb.decisions.create(
                title=f"Approve waiver {key} ({ticket_ref}) for {control_ref}",
                actor=approver_id,
                outcome=waiver.id,
                rationale=rationale,
                status="approved",
            )
            self.kb.comments.add(
                control_id,
                f"CCO approved waiver {key} until {expires_at}; pinned status='waived'.",
                by=approver_id,
            )
            return {
                "waiver_key": key,
                "waiver": waiver,
                "control": ctrl,
                "certified_owner_relation": owner_rel,
            }

    def record_retroactive_finding(
        self,
        *,
        control_ref: str,
        title: str,
        effective_date: str,
        severity: str,
        source: str,
        due_date: str,
        root_cause: str,
        remediation_plan: str,
        finding_summary: str,
        reporter_ref: str,
        finding_key: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Governed `@service.write`: record a backdated finding without erasing prior close history."""
        return self.service.actions.call(
            "record_retroactive_finding",
            self.kb,
            control_ref=control_ref,
            title=title,
            effective_date=effective_date,
            severity=severity,
            source=source,
            due_date=due_date,
            root_cause=root_cause,
            remediation_plan=remediation_plan,
            finding_summary=finding_summary,
            reporter_ref=reporter_ref,
            finding_key=finding_key,
            actor=reporter_ref,
            idempotency_key=idempotency_key,
        )

    def _record_retroactive_finding_impl(
        self,
        *,
        control_ref: str,
        title: str,
        effective_date: str,
        severity: str,
        source: str,
        due_date: str,
        root_cause: str,
        remediation_plan: str,
        finding_summary: str,
        reporter_ref: str,
        finding_key: str | None = None,
    ) -> dict[str, Any]:
        control_id = self.resolve_ref(control_ref)
        reporter_id = self.resolve_ref(reporter_ref)
        key = (finding_key or self.next_key("FND")).strip().upper()
        finding = self.kb.entities.create(
            title,
            "Finding",
            id=ontolite.entity_id("Finding", key),
            aliases=[key],
            external_ids={"ledger_key": key},
            props={
                "key": key,
                "severity": severity,
                "status": "open",
                "source": source,
                "detected_at": self.kb.now(),
                "due_date": due_date,
                "root_cause": root_cause,
                "remediation_plan": remediation_plan,
                "summary": finding_summary,
            },
            event_time=effective_date,
            source="auditor",
        )
        self.kb.relations.create(finding.id, "AFFECTS", control_id, event_time=effective_date)
        updated = self.kb.entities.update(
            control_id,
            props={
                "status": "failing",
                "effectiveness": "ineffective",
                "risk_rating": severity,
                "control_notes": f"Retroactive finding {key} ({severity}): {finding_summary}",
            },
            source="auditor",
            event_time=effective_date,
        )
        self.kb.comments.add(
            control_id,
            f"Retroactive finding {key} ({effective_date}): {finding_summary}",
            by=reporter_id,
        )
        return {"finding_key": key, "finding": finding, "control": updated}

    def close_attestation(self, period: str, *, prev_period: str | None, snapshot_dir: Path) -> dict[str, Any]:
        """Freeze an attestation checkpoint using `kb.checkpoint()` with SQL posture summary."""
        controls = self.kb.entities.of("Control")
        passing = controls.count(where={"status": "passing"})
        waived = controls.count(where={"status": "waived"})
        failing = controls.count(where={"status": "failing"})

        snapshot_dir.mkdir(parents=True, exist_ok=True)
        ckpt = self.kb.checkpoint(
            f"attestation:{period}",
            prev_name=f"attestation:{prev_period}" if prev_period else None,
            snapshot_path=snapshot_dir / f"{self.program}_{period}.sqlite",
        )
        return {
            "period": period,
            "attested_at": ckpt.recorded_at,
            "passing": passing,
            "waived": waived,
            "failing": failing,
            "entities_created": len(ckpt.diff.entities_created),
            "entities_revised": len(ckpt.diff.entities_revised),
            "snapshot": ckpt.snapshot_path,
        }

    # -----------------------------------------------------------------------
    # Cross-Framework Coverage & Bidirectional Gap Queries
    # -----------------------------------------------------------------------

    def regulation_coverage_report(self, reg_ref: str) -> dict[str, Any]:
        """Traverse `Regulation <-[:PART_OF_REGULATION]- FrameworkRequirement <-[:MAPS_TO]- Control` for gaps."""
        reg_id = self.resolve_ref(reg_ref)
        reg = self.kb.entities.get(reg_id)
        if reg is None:
            raise KeyError(f"Regulation {reg_ref!r} not found")
        req_rels = self.kb.relations.list(to_entity=reg_id, type="PART_OF_REGULATION").items
        clauses: list[dict[str, Any]] = []
        unmapped_gaps: list[str] = []
        for rel in req_rels:
            req = self.kb.entities.get(rel.from_entity)
            if req is None:
                continue
            ctrl_rels = self.kb.relations.list(to_entity=req.id, type="MAPS_TO").items
            mapped_controls = []
            for crel in ctrl_rels:
                ctrl = self.kb.entities.get(crel.from_entity)
                if ctrl:
                    mapped_controls.append(
                        {
                            "control_key": ctrl.props["key"],
                            "status": ctrl.props["status"],
                            "coverage": crel.props.get("coverage", "full"),
                            "certified_by": crel.certified_by,
                        }
                    )
            if not mapped_controls:
                unmapped_gaps.append(f"{req.props['key']} ({req.props['ref_code']})")
            clauses.append(
                {
                    "requirement_key": req.props["key"],
                    "ref_code": req.props["ref_code"],
                    "title": req.name,
                    "controls": mapped_controls,
                }
            )
        return {
            "regulation_key": reg.props["key"],
            "standard": reg.props["standard"],
            "total_requirements": len(clauses),
            "unmapped_gaps": unmapped_gaps,
            "clauses": sorted(clauses, key=lambda c: c["requirement_key"]),
        }

    # -----------------------------------------------------------------------
    # Explicit Caller-Triggered Maintenance Jobs (cron / Temporal / K8s)
    # -----------------------------------------------------------------------

    def expire_waivers(self, *, dry_run: bool = True) -> list[dict[str, Any]]:
        """Expire past-due `ExceptionWaiver` records and auto-unpin waived controls via `kb.maintenance.expire()`."""
        plan = self.kb.maintenance.expire(
            "ExceptionWaiver",
            date_field="expires_at",
            active_statuses={"approved"},
            expired_status="expired",
            source="cco_review",
            retire_relations=["WAIVES"],
            unpin_related={"WAIVES": ["status"]},
            dry_run=dry_run,
        )
        return [
            {
                "waiver_key": (self.kb.entities.get(item.entity_id).props["key"] if self.kb.entities.get(item.entity_id) else item.entity_id),
                "expired_at": item.expired_at,
                "unpinned_controls": list(item.unpinned_related.keys()),
                "applied": not dry_run,
            }
            for item in plan.items
        ]

    def audit_evidence_slas(self, *, period: str, dry_run: bool = True) -> dict[str, Any]:
        """Flag stale `Evidence` via `kb.maintenance.expire()` (keeping `sha256` pinned) and missing period evidence."""
        stale_plan = self.kb.maintenance.expire(
            "Evidence",
            date_field="valid_until",
            expired_status="stale",
            source="sla_policy",
            unpin_fields=["status"],
            dry_run=dry_run,
        )
        stale_keys = sorted(
            self.kb.entities.get(item.entity_id).props["key"]
            for item in stale_plan.items
            if self.kb.entities.get(item.entity_id) is not None
        )

        missing_controls: list[str] = []
        for ctrl in self.kb.entities.of("Control").iterate():
            evd_rels = self.kb.relations.list(to_entity=ctrl.id, type="EVIDENCES").items
            has_accepted = any(
                (evd := self.kb.entities.get(rel.from_entity)) is not None
                and evd.props.get("period") == period
                and evd.props.get("status") == "accepted"
                for rel in evd_rels
            )
            if not has_accepted:
                missing_controls.append(ctrl.props["key"])

        return {
            "period": period,
            "stale_evidence": stale_keys,
            "controls_missing_accepted_evidence": sorted(missing_controls),
        }

    def audit_control_owners(self) -> dict[str, list[str]]:
        """Detect orphaned or offboarded-owner controls via `kb.maintenance.orphans()`."""
        report = self.kb.maintenance.orphans(
            "Control",
            relation_type="OWNS",
            direction="incoming",
            actor_active_field="active",
        )
        def _keys(ids: list[str]) -> list[str]:
            return sorted(
                self.kb.entities.get(eid).props["key"]
                for eid in ids
                if self.kb.entities.get(eid) is not None
            )
        return {
            "orphaned_controls": _keys(report.unlinked),
            "offboarded_owner_controls": _keys(report.inactive_linked),
        }

    def escalate_overdue_findings(self) -> list[dict[str, Any]]:
        """Return open findings past `due_date` via `kb.maintenance.overdue()`."""
        overdue = self.kb.maintenance.overdue(
            "Finding",
            due_field="due_date",
            active_statuses={"open", "in_remediation"},
            severity_field="severity",
        )
        return [
            {
                "finding_key": fnd.props["key"],
                "severity": fnd.props["severity"],
                "due_date": fnd.props["due_date"],
                "impacted_controls": [r.to_entity for r in self.kb.relations.list(from_entity=fnd.id, type="AFFECTS").items],
            }
            for fnd in overdue
        ]

    def pin_conflict_digest(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Surface recent `pinned_kept`, `survivorship_kept`, and `reject_new` events via `kb.maintenance.conflict_digest()`."""
        return [
            {
                "at": entry.created_at,
                "stage": entry.stage,
                "verdict": entry.verdict,
                "target_id": entry.target_id,
                "reason": entry.reason,
            }
            for entry in self.kb.maintenance.conflict_digest(limit=limit)
        ]

    def run_maintenance(self, *, period: str, dry_run: bool = True) -> dict[str, Any]:
        """Run the full Compliance Ops maintenance cycle via `Service.run_maintenance` (safe in `dry_run=True`)."""
        self._maintenance_period = period
        report = self.service.run_maintenance(self.kb, dry_run=dry_run)
        readiness = self.kb.readiness()
        return {
            "run_at": report.ran_at,
            "dry_run": dry_run,
            "ready": readiness.ready,
            "readiness_counts": readiness.counts,
            "tasks_ran": report.ran,
            "schema_lints": [(l.code, l.id) for l in report.results["schema_lint"]],
            "contradictions": len(self.kb.contradictions.list()),
            "duplicates": len(report.results["duplicates"]),
            "dedupe_relation_groups": len(report.results["dedupe_relations"].groups),
            "expired_waivers": report.results["expire_waivers"],
            "evidence_slas": report.results["evidence_slas"],
            "owner_hygiene": report.results["owner_hygiene"],
            "overdue_findings": report.results["overdue_findings"],
            "pin_conflicts": self.pin_conflict_digest(),
            "conflict_events_captured": len(self.conflict_events),
        }

    # -----------------------------------------------------------------------
    # Bi-Temporal Auditor Posture, SQL Views & Read-Only MCP Surface
    # -----------------------------------------------------------------------

    def audit_posture_at(self, control_ref: str, *, as_of: str, known_at: str) -> dict[str, Any]:
        """Reconstruct a control's exact bi-temporal posture in one `kb.neighborhood()` call."""
        control_id = self.resolve_ref(control_ref)
        hood = self.kb.neighborhood(control_id, as_of=as_of, known_at=known_at)
        control = hood.entity
        owners = [r for r in hood.incoming if r.type == "OWNS"]
        waivers = [r for r in hood.incoming if r.type == "WAIVES"]
        findings = [r for r in hood.incoming if r.type == "AFFECTS"]
        evidence = [r for r in hood.incoming if r.type == "EVIDENCES"]
        systems = [r for r in hood.outgoing if r.type == "SCOPES"]
        maps_to = [r for r in hood.outgoing if r.type == "MAPS_TO"]

        mapped_requirements: list[dict[str, Any]] = []
        for rel in maps_to:
            req = hood.neighbors.get(rel.to_entity)
            if not req:
                continue
            reg_hood = self.kb.neighborhood(req.id, as_of=as_of, known_at=known_at, relation_types=["PART_OF_REGULATION"])
            reg = next(iter(reg_hood.neighbors.values()), None)
            mapped_requirements.append(
                {
                    "key": req.props["key"],
                    "ref_code": req.props["ref_code"],
                    "regulation": reg.props["standard"] if reg else None,
                    "coverage": rel.props.get("coverage", "full"),
                    "certified_by": rel.certified_by,
                }
            )

        return {
            "key": control.props["key"] if control else control_ref,
            "control_id": control_id,
            "title": control.name if control else None,
            "as_of": as_of,
            "known_at": known_at,
            "status": control.props["status"] if control else None,
            "effectiveness": control.props["effectiveness"] if control else None,
            "risk_rating": control.props["risk_rating"] if control else None,
            "mapped_requirements": mapped_requirements,
            "owner_ids": [rel.from_entity for rel in owners],
            "waiver_ids": [rel.from_entity for rel in waivers],
            "finding_ids": [rel.from_entity for rel in findings],
            "scoped_systems": [rel.to_entity for rel in systems],
            "evidence_ids": [rel.from_entity for rel in evidence],
            "pinned_props": list(control.pinned_props) if control else [],
        }

    def control_posture_sql(self) -> list[dict[str, Any]]:
        """Query the materialized read-only Control SQL view ordered by business key."""
        return self.kb.sql(
            f"""
            SELECT key, control_domain, control_type, automation_level,
                   frequency, status, effectiveness, risk_rating, name
            FROM {self.control_view}
            ORDER BY key
            """
        )

    def requirement_register_sql(self) -> list[dict[str, Any]]:
        """Query the materialized read-only FrameworkRequirement SQL view ordered by key."""
        return self.kb.sql(
            f"""
            SELECT key, ref_code, category, mandatory, name
            FROM {self.requirement_view}
            ORDER BY key
            """
        )

    def evidence_register_sql(self) -> list[dict[str, Any]]:
        """Query the materialized read-only Evidence SQL view ordered by business key."""
        return self.kb.sql(
            f"""
            SELECT key, period, evidence_type, status, source_system, valid_until, sha256, name
            FROM {self.evidence_view}
            ORDER BY key
            """
        )

    def build_auditor_copilot_registry(self) -> ToolRegistry:
        """Expose read-only ontolite tools + `@service.read` posture & coverage tools over MCP."""
        return self.service.tools(read_only=True)


# ---------------------------------------------------------------------------
# 3. Runnable Walkthrough: Multi-Framework Crosswalk -> Attestation -> Maintenance
# ---------------------------------------------------------------------------


def main() -> None:
    clock_state = {"now": "2026-03-15T10:00:00Z"}

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db_path = root / "compliance_soc2_2026.sqlite"
        snapshots = root / "attestations"

        with ComplianceLedgerService(db_path, program="soc2_2026", clock=lambda: clock_state["now"]) as svc:
            print("=== Step 1: Ingest Q1 Multi-Framework Register (SOC 2 + ISO 27001 Crosswalk) ===")
            baseline = svc.sync_scanner_snapshot(
                as_of="2026-03-15T10:00:00Z",
                regulations=[
                    {
                        "key": "REG-001",
                        "name": "SOC 2 Type II",
                        "standard": "SOC 2 Type II",
                        "version": "2017 Trust Services Criteria",
                        "jurisdiction": "US",
                        "authority": "AICPA",
                        "mandatory": False,
                        "effective_date": "2018-12-15",
                        "audit_cycle": "annual",
                        "next_audit_date": "2026-10-01",
                    },
                    {
                        "key": "REG-002",
                        "name": "ISO/IEC 27001:2022",
                        "standard": "ISO/IEC 27001:2022",
                        "version": "2022 Annex A",
                        "jurisdiction": "Global",
                        "authority": "ISO/IEC",
                        "mandatory": True,
                        "effective_date": "2022-10-25",
                        "audit_cycle": "annual",
                        "next_audit_date": "2026-11-15",
                    },
                ],
                requirements=[
                    {
                        "key": "REQ-001",
                        "ref_code": "AC-2",
                        "title": "Privileged Account & Hardware MFA Enforcement",
                        "category": "Access Control",
                        "regulation_key": "REG-001",
                    },
                    {
                        "key": "REQ-002",
                        "ref_code": "CC6.1",
                        "title": "Logical Access Security & Centralized SSO",
                        "category": "Access Control",
                        "regulation_key": "REG-001",
                    },
                    {
                        "key": "REQ-003",
                        "ref_code": "A.8.5",
                        "title": "Secure Authentication Across Privileged Endpoints",
                        "category": "Authentication",
                        "regulation_key": "REG-002",
                    },
                    {
                        "key": "REQ-004",
                        "ref_code": "A.5.15",
                        "title": "Annual Access Control Policy Review",
                        "category": "Governance",
                        "regulation_key": "REG-002",
                    },
                ],
                owners=[
                    {
                        "key": "OWN-001",
                        "name": "Priya Nair",
                        "email": "priya.nair@acme.io",
                        "role": "cco",
                        "department": "Compliance",
                        "title": "Chief Compliance Officer",
                        "can_approve_waivers": True,
                        "active": True,
                    },
                    {
                        "key": "OWN-002",
                        "name": "Devon Brooks",
                        "email": "devon.brooks@acme.io",
                        "role": "control_owner",
                        "department": "Security",
                        "title": "Staff Security Engineer",
                        "can_approve_waivers": False,
                        "active": True,
                    },
                    {
                        "key": "OWN-003",
                        "name": "GRC Auto-Assign Bot",
                        "email": "grc-bot@acme.io",
                        "role": "automation",
                        "department": "Automation",
                        "title": "Automated Ownership Sync",
                        "can_approve_waivers": False,
                        "active": True,
                    },
                ],
                systems=[
                    {
                        "key": "SYS-001",
                        "name": "Production AWS Core",
                        "environment": "production",
                        "criticality": "tier0",
                        "data_classification": "restricted_pii",
                        "owner_team": "Platform Security",
                    }
                ],
                controls=[
                    {
                        "key": "CON-007",
                        "title": "Bastion Hardware MFA Enforcement",
                        "control_domain": "Access Control",
                        "control_type": "preventive",
                        "automation_level": "automated",
                        "frequency": "continuous",
                        "status": "failing",
                        "implementation_status": "partially_implemented",
                        "effectiveness": "ineffective",
                        "risk_rating": "high",
                        "objective": "Require phishing-resistant FIDO2/hardware MFA for all privileged SSH sessions.",
                        "test_procedure": "Inspect IAM & bastion PAM policies; sample 25 production SSH sessions.",
                        "evidence_spec": "Daily PAM session log export + Okta FIDO2 policy snapshot.",
                        "next_review_at": "2026-06-30T00:00:00Z",
                        "external_ids": {"vanta": "vnt_ctrl_007"},
                        "control_notes": "Legacy SSH bastion lacks hardware MFA.",
                    },
                    {
                        "key": "CON-012",
                        "title": "Production AWS SSO Enforcement",
                        "control_domain": "Access Control",
                        "control_type": "preventive",
                        "automation_level": "automated",
                        "frequency": "continuous",
                        "status": "passing",
                        "implementation_status": "implemented",
                        "effectiveness": "effective",
                        "risk_rating": "medium",
                        "objective": "Enforce centralized SAML SSO and prohibit standalone static IAM user credentials.",
                        "test_procedure": "Query AWS IAM credential report and verify zero active non-SSO human keys.",
                        "evidence_spec": "Weekly AWS IAM credential report CSV.",
                        "next_review_at": "2026-06-30T00:00:00Z",
                        "external_ids": {"vanta": "vnt_ctrl_012"},
                        "control_notes": "SSO enforced across all production AWS accounts.",
                    },
                ],
                relations=[
                    {"from_entity": "owner:own-002", "type": "OWNS", "to_entity": "control:con-007"},
                    {"from_entity": "owner:own-002", "type": "OWNS", "to_entity": "control:con-012"},
                    {"from_entity": "control:con-007", "type": "SCOPES", "to_entity": "systemasset:sys-001"},
                    {"from_entity": "control:con-012", "type": "SCOPES", "to_entity": "systemasset:sys-001"},
                ],
            )
            # True M:N crosswalk: CON-007 & CON-012 each map to multiple framework clauses,
            # and ISO 27001 A.8.5 (REQ-003) is jointly satisfied by both controls!
            svc.map_control_to_requirement(
                "CON-007", "REQ-001", coverage="full", rationale="Hardware MFA enforces SOC 2 AC-2", certify_by_ref="OWN-001"
            )
            svc.map_control_to_requirement(
                "CON-007", "REQ-003", coverage="partial", rationale="Covers SSH bastion half of ISO A.8.5"
            )
            svc.map_control_to_requirement(
                "CON-012", "REQ-002", coverage="full", rationale="AWS SSO satisfies SOC 2 CC6.1", certify_by_ref="OWN-001"
            )
            svc.map_control_to_requirement(
                "CON-012", "REQ-003", coverage="partial", rationale="Covers AWS console half of ISO A.8.5", certify_by_ref="OWN-001"
            )
            print("Baseline ingested:", baseline["entities_written"], "entities,", baseline["relations_written"], "base relations + 4 M:N crosswalks")

            # Collect & accept tamper-evident Evidence EVD-001 with normalized COLLECTED_BY / REVIEWED_BY links.
            evd = svc.collect_evidence(
                control_ref="CON-012",
                title="AWS IAM Credential Report (2026-03-15)",
                evidence_type="config_snapshot",
                collection_method="automated",
                source_system="aws_iam",
                period="2026-Q1",
                valid_until="2026-06-30T23:59:59Z",
                collected_by_ref="OWN-002",
                uri="s3://acme-compliance-vault/2026-Q1/con-012-iam-report.csv",
                content_bytes=b"user,password_enabled,mfa_active\nsso-admin,false,true\n",
                notes="Zero standalone IAM password users present in production AWS account.",
            )
            evd = svc.review_evidence("EVD-001", reviewer_ref="OWN-001", accepted=True)
            print(
                f"Evidence {evd.props['key']} -> status={evd.props['status']} "
                f"| sha256={evd.props['sha256'][:12]}... | pinned={sorted(evd.pinned_props.keys())}"
            )

            print("\n=== Step 2: CCO (OWN-001) Approves Waiver EXC-001 for CON-007 (Pin Status + Certify Owner) ===")
            clock_state["now"] = "2026-03-20T14:00:00Z"
            approval = svc.approve_waiver(
                control_ref="CON-007",
                title="Temporary Bastion MFA Waiver During Migration",
                risk_level="high",
                expires_at="2026-06-30T23:59:59Z",
                compensating_control="IP allowlist + session recording + daily PAM audit log review",
                remediation_plan="Decommission legacy SSH bastion and migrate to AWS SSM Session Manager by May 31.",
                ticket_ref="SEC-412",
                approver_ref="OWN-001",
                rationale="Bastion retirement scheduled for May migration; compensating controls verified.",
                certify_owner_ref="OWN-002",
            )
            print(
                f"CON-007 status={approval['control'].props['status']} "
                f"| minted waiver={approval['waiver_key']} ({approval['waiver'].props['ticket_ref']}) "
                f"| pinned={list(approval['control'].pinned_props)} "
                f"| owner certified_by={approval['certified_owner_relation'].certified_by}"
            )
            assert approval["waiver_key"] == "EXC-001"

            svc.ingest_approval_memo(
                "Compliance committee approved EXC-001 waiving CON-007 (AC-2 / A.8.5) with compensating PAM session recording.",
                source_id="memo:cab-2026-03-20",
                event_time="2026-03-20T14:05:00Z",
            )

            print("\n=== Step 3: Q1 Attestation Close & Multi-Framework Gap Report ===")
            clock_state["now"] = "2026-03-31T23:00:00Z"
            q1_close = svc.close_attestation("2026-Q1", prev_period=None, snapshot_dir=snapshots)
            q1_close_ts = q1_close["attested_at"]
            iso_cov = svc.regulation_coverage_report("REG-002")
            print(
                f"Q1 close ({q1_close_ts}): passing={q1_close['passing']} "
                f"waived={q1_close['waived']} failing={q1_close['failing']} "
                f"snapshot={Path(q1_close['snapshot']).name}"
            )
            print(
                f"ISO 27001 coverage -> total_clauses={iso_cov['total_requirements']} "
                f"unmapped_gaps={iso_cov['unmapped_gaps']}"
            )
            assert q1_close["passing"] == 1 and q1_close["waived"] == 1 and q1_close["failing"] == 0
            assert iso_cov["unmapped_gaps"] == ["REQ-004 (A.5.15)"]

            print("\n=== Step 4: Automated Scanner Drift on CON-007 Blocked by Pin & Certified Owner Lock ===")
            clock_state["now"] = "2026-04-02T08:00:00Z"
            drift = svc.sync_scanner_snapshot(
                as_of="2026-04-02T08:00:00Z",
                controls=[
                    {
                        "key": "CON-007",
                        "title": "Bastion Hardware MFA Enforcement",
                        "control_domain": "Access Control",
                        "control_type": "preventive",
                        "automation_level": "automated",
                        "frequency": "continuous",
                        "status": "failing",  # blocked by CCO pin!
                        "implementation_status": "partially_implemented",
                        "effectiveness": "ineffective",
                        "risk_rating": "high",
                    }
                ],
                relations=[
                    {"from_entity": "owner:own-003", "type": "OWNS", "to_entity": "control:con-007"}
                ],
            )
            print("Scanner drift warnings:", drift["warnings"])
            con7_now = svc.get_by_key("CON-007")
            assert con7_now is not None and con7_now.props["status"] == "waived"
            active_owners = svc.kb.relations.list(to_entity="control:con-007", type="OWNS").items
            assert [r.from_entity for r in active_owners] == ["owner:own-002"]

            print("\n=== Step 5: Retroactive Finding FND-001 on CON-012 (Effective March 25, Discovered April 10) ===")
            clock_state["now"] = "2026-04-10T16:00:00Z"
            finding_res = svc.record_retroactive_finding(
                control_ref="CON-012",
                title="Break-Glass IAM Role Bypassed Production SSO",
                effective_date="2026-03-25T00:00:00Z",
                severity="high",
                source="internal_audit",
                due_date="2026-04-25T00:00:00Z",
                root_cause="Emergency incident break-glass IAM user lacked automated TTL revocation.",
                remediation_plan="Replace static break-glass IAM user with short-lived STS role + PagerDuty approval.",
                finding_summary="Break-glass IAM role created March 25 bypassed SSO until April 9.",
                reporter_ref="OWN-001",
            )
            print(f"Minted {finding_res['finding_key']} affecting CON-012 (due {finding_res['finding'].props['due_date']})")
            assert finding_res["finding_key"] == "FND-001"

            print("\n=== Step 6: Bi-Temporal Auditor Reconstruction (What Did We Know at Q1 Close vs Now?) ===")
            as_attested = svc.audit_posture_at("CON-012", as_of="2026-03-31T23:59:59Z", known_at=q1_close_ts)
            restated = svc.audit_posture_at("CON-012", as_of="2026-03-31T23:59:59Z", known_at="2026-04-10T18:00:00Z")
            print(
                f"CON-012 on 2026-03-31 -> as-attested: status={as_attested['status']} "
                f"reqs={[r['ref_code'] for r in as_attested['mapped_requirements']]} "
                f"findings={as_attested['finding_ids']} evidence={as_attested['evidence_ids']}\n"
                f"                      -> restated:    status={restated['status']} findings={restated['finding_ids']}"
            )
            assert as_attested["status"] == "passing" and as_attested["finding_ids"] == []
            assert {r["ref_code"] for r in as_attested["mapped_requirements"]} == {"CC6.1", "A.8.5"}
            assert as_attested["evidence_ids"] == ["evidence:evd-001"]
            assert restated["status"] == "failing" and restated["finding_ids"] == ["finding:fnd-001"]

            print("\n=== Step 7: SQL Views (Control, Requirement & Evidence) + Read-Only Auditor MCP Tools ===")
            print(f"SQL Control Register ({svc.control_view}):")
            for row in svc.control_posture_sql():
                print(
                    f"  {row['key']:<8} {row['control_type']:<10} {row['automation_level']:<10} "
                    f"status={row['status']:<7} eff={row['effectiveness']:<11} risk={row['risk_rating']:<6} {row['name']}"
                )
            print(f"SQL Framework Requirements ({svc.requirement_view}):")
            for row in svc.requirement_register_sql():
                print(f"  {row['key']:<8} {row['ref_code']:<7} {row['category']:<15} {row['name']}")
            print(f"SQL Evidence Register ({svc.evidence_view}):")
            for row in svc.evidence_register_sql():
                print(
                    f"  {row['key']:<8} {row['period']}  {row['evidence_type']:<15} "
                    f"status={row['status']:<9} sha256={row['sha256'][:10]}...  {row['name']}"
                )

            ans = svc.kb.check_answerable("Does EXC-001 waive CON-007 under SOC 2 Type II?")
            print("Answerability check:", ans.verdict)

            tools = svc.build_auditor_copilot_registry()
            rpc_out = tools.call(
                svc.kb,
                "compliance_audit_posture",
                {"control_key": "CON-007", "as_of": "2026-03-31T23:59:59Z", "known_at": q1_close_ts},
                read_only=True,
            )
            assert {r["ref_code"] for r in rpc_out["mapped_requirements"]} == {"AC-2", "A.8.5"}
            print("MCP compliance_audit_posture:", json.dumps({
                "key": rpc_out["key"],
                "status": rpc_out["status"],
                "mapped_requirements": rpc_out["mapped_requirements"],
            }))

            print("\n=== Step 8: Post-Q2 Maintenance Sweep (Waiver Expiry + Auto-Unpin + Evidence SLA + Finding SLA) ===")
            clock_state["now"] = "2026-07-02T09:00:00Z"
            svc.kb.entities.update("owner:own-002", props={"active": False}, source="vanta")

            preview = svc.run_maintenance(period="2026-Q1", dry_run=True)
            print(
                "Maintenance dry-run -> "
                f"expired_waivers={[w['waiver_key'] for w in preview['expired_waivers']]} "
                f"stale_evidence={preview['evidence_slas']['stale_evidence']} "
                f"offboarded_owners={preview['owner_hygiene']['offboarded_owner_controls']} "
                f"overdue_findings={[f['finding_key'] for f in preview['overdue_findings']]} "
                f"pin_conflicts={len(preview['pin_conflicts'])}"
            )
            assert preview["expired_waivers"][0]["waiver_key"] == "EXC-001"
            assert preview["evidence_slas"]["stale_evidence"] == ["EVD-001"]
            assert set(preview["owner_hygiene"]["offboarded_owner_controls"]) == {"CON-007", "CON-012"}
            assert preview["overdue_findings"][0]["finding_key"] == "FND-001"

            applied = svc.run_maintenance(period="2026-Q1", dry_run=False)
            con7_after = svc.get_by_key("CON-007")
            evd1_after = svc.get_by_key("EVD-001")
            exc1_after = svc.get_by_key("EXC-001")
            assert con7_after is not None and "status" not in con7_after.pinned_props
            assert evd1_after is not None and evd1_after.props["status"] == "stale"
            assert "sha256" in evd1_after.pinned_props
            assert exc1_after is not None and exc1_after.props["status"] == "expired"
            print(
                "Maintenance applied -> "
                f"EXC-001={exc1_after.props['status']}, "
                f"CON-007 pinned={list(con7_after.pinned_props)}, "
                f"EVD-001={evd1_after.props['status']} (sha256 pinned={sorted(evd1_after.pinned_props.keys())}), "
                f"missing_accepted_evidence={applied['evidence_slas']['controls_missing_accepted_evidence']}"
            )


if __name__ == "__main__":
    main()
