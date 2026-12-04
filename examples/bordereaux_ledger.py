"""End-to-end Finance Ops Monthly Bordereaux LedgerService built on `ontolite`.

Follows `docs/guides/modeling-schema.md`:
- Normalized entities & explicit cardinalities:
  - `PolicyReturn -[:UNDERWRITTEN_UNDER (N:1)]-> Binder` (no denormalized `binder` string on `PolicyReturn`)
  - `PolicyReturn -[:COVERS (N:1)]-> Insured`
  - `PolicyReturn -[:REPORTED_IN (M:N)]-> BordereauxFile`
  - `PolicyReturn -[:ADJUSTED_BY (M:N)]-> Controller` (with adjustment `props` + `certify()`)
- Human-readable business keys (`BND-001`, `POL-1001`, `INS-001`, `FILE-001`, `CTL-001`) in
  `external_ids={"ledger_key": ...}` and integer-cent amounts (`*_cents: int`)
- Per-field survivorship (`source_priority`, `most_recent_source_time`, `longest`),
  controller field pinning (`pin`), duplicate insured lock (`reject_duplicate`),
  bi-temporal prior-period restatement (`restatement_delta`), read-only SQL views,
  read-only MCP copilot tool, and caller-triggered `run_maintenance()`

Run offline with zero dependencies:
    PYTHONPATH=src python3 examples/bordereaux_ledger.py
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import ontolite
from ontolite import KB, Event, Schema, Service, ToolRegistry, entity, prop, relation, source_priority


# ---------------------------------------------------------------------------
# 1. Domain Ontology (Field-level `prop(...)` indexing & survivorship)
# ---------------------------------------------------------------------------

FINANCE_LADDER = source_priority("finance_adj", "carrier_pas", "mga_bordereaux")


@entity()
class Binder:
    """Delegated authority / insurance binder (`BND-001`) under which policies are written."""

    key: str = prop(index=True)               # e.g. "BND-001"
    line_of_business: str = prop(index=True)  # e.g. "Marine Cargo"
    carrier: str = prop(index=True)           # e.g. "Lloyd's Syndicate 2026"
    effective_year: int = prop(index=True)


@entity()
class PolicyReturn:
    """Golden financial state of a policy reported on monthly bordereaux (amounts in integer cents)."""

    key: str = prop(index=True)                                           # e.g. "POL-1001"
    period: str = prop(index=True)                                        # e.g. "2026-03"
    currency: str = prop(index=True)                                      # e.g. "USD"
    status: str = prop(index=True, survivorship="most_recent_source_time")
    gross_premium_cents: int = prop(default=0, survivorship=FINANCE_LADDER)
    commission_cents: int = prop(default=0, survivorship=FINANCE_LADDER)
    net_premium_cents: int = prop(default=0, survivorship=FINANCE_LADDER)
    notes: str = prop(default="", survivorship="longest")


@entity()
class Insured:
    """Canonical insured entity deduplicated across MGA/broker naming drift (`INS-001`)."""

    key: str = prop(index=True)
    country: str = prop(index=True)


@entity()
class BordereauxFile:
    """Each monthly bordereaux submission file received from an MGA (`FILE-001`)."""

    key: str = prop(index=True)
    period: str = prop(index=True)


@entity()
class Controller:
    """Finance ops controller authorized to post adjustments and pin close values (`CTL-001`)."""

    key: str = prop(index=True)
    role: str = prop(default="controller", index=True)


# -- Normalized Relations (Explicit Cardinalities) --------------------------


@relation(from_types=["PolicyReturn"], to_types=["Binder"], from_max=1)
class UnderwrittenUnder:
    """N:1 — each policy return is written under one Binder; a Binder covers many policies."""


@relation(from_types=["PolicyReturn"], to_types=["Insured"], from_max=1)
class Covers:
    """N:1 — each policy return covers one canonical insured."""


@relation(from_types=["PolicyReturn"], to_types=["BordereauxFile"])
class ReportedIn:
    """M:N — audit link from a policy return to every monthly bordereaux file that reported it."""


@relation(from_types=["PolicyReturn"], to_types=["Controller"])
class AdjustedBy:
    """M:N — certified audit link recording which controller posted an adjustment on a policy."""


BORDEREAUX_SCHEMA = Schema.from_models(
    [
        Binder,
        PolicyReturn,
        Insured,
        BordereauxFile,
        Controller,
        UnderwrittenUnder,
        Covers,
        ReportedIn,
        AdjustedBy,
    ]
)


def _fmt_usd(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    return f"{sign}${whole:,.0f}.{frac:02d}"


# ---------------------------------------------------------------------------
# 2. LedgerService Product Layer
# ---------------------------------------------------------------------------


class BordereauxLedgerService:
    """Domain service wrapping a single-file `ontolite.KB` for an insurance binder namespace."""

    def __init__(self, db_path: Path, *, binder: str, clock: Any = None):
        self.binder = binder
        self.conflict_events: list[Event] = []
        self.service = Service(
            name=f"bordereaux:{binder}",
            schema=BORDEREAUX_SCHEMA,
            schema_mode="strict",
            views=("PolicyReturn", "Binder"),
            maintenance_defaults=True,
        )

        @self.service.on("conflict.*")
        def _record_conflict(_kb: KB, event: Event) -> None:
            self.conflict_events.append(event)

        @self.service.read("ledger_restatement_delta", expose_mcp=True)
        def _op_restatement_delta(
            kb: KB,
            policy_key: str,
            period_end: str,
            orig_close_ts: str,
            as_known_at: str | None = None,
        ) -> dict[str, Any]:
            """Compute prior-period net premium restatement delta for a policy between original close and now."""
            return self.restatement_delta(
                policy_key,
                period_end=period_end,
                orig_close_ts=orig_close_ts,
                as_known_at=as_known_at,
            )

        @self.service.write("post_finance_adjustment", source="finance_adj", atomic=True, audit=True, idempotent=True)
        def _op_post_finance_adjustment(
            kb: KB,
            *,
            policy_ref: str,
            gross_premium_cents: int,
            commission_cents: int,
            controller_ref: str,
            rationale: str,
            effective_date: str,
            pin_for_close: bool = True,
        ):
            """Apply a controller override atomically with `ADJUSTED_BY` link, decision rationale, and field pins."""
            return self._post_finance_adjustment_impl(
                policy_ref,
                gross_premium_cents=gross_premium_cents,
                commission_cents=commission_cents,
                controller_ref=controller_ref,
                rationale=rationale,
                effective_date=effective_date,
                pin_for_close=pin_for_close,
            )

        @self.service.every("1d", name="duplicate_insureds", mutate=False)
        def _maint_duplicate_insureds(kb: KB) -> list[Any]:
            return kb.maintenance.duplicates(type="Insured")

        self.kb: KB = self.service.open(
            db_path,
            namespace=binder,
            contradiction="warn",
            clock=clock,
        )
        self.policy_view = self.kb.schema.view_name("PolicyReturn")
        self.binder_view = self.kb.schema.view_name("Binder")

    def close(self) -> None:
        self.kb.close()

    def __enter__(self) -> BordereauxLedgerService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def next_key(self, prefix: str) -> str:
        clean = prefix.strip().upper()
        seq = int(self.kb.meta.get(f"seq:{clean}", 0)) + 1
        self.kb.meta.set(f"seq:{clean}", seq)
        return f"{clean}-{seq:03d}"

    def resolve_ref(self, ref: str) -> str:
        if ":" in ref:
            return ref
        key = ref.strip().upper()
        page = self.kb.entities.list(external_id=("ledger_key", key), limit=1)
        if page.items:
            return page.items[0].id
        raise KeyError(f"Unknown bordereaux ledger key: {ref!r}")

    def register_binder(
        self,
        *,
        key: str,
        name: str,
        line_of_business: str,
        carrier: str,
        effective_year: int,
    ):
        """Register the governing `Binder` entity (`BND-001`)."""
        clean = key.strip().upper()
        return self.kb.entities.create(
            name,
            "Binder",
            id=ontolite.entity_id("Binder", clean),
            aliases=[clean],
            external_ids={"ledger_key": clean},
            props={
                "key": clean,
                "line_of_business": line_of_business,
                "carrier": carrier,
                "effective_year": effective_year,
            },
            source="carrier_pas",
        )

    def register_controller(self, *, key: str, name: str, role: str = "controller"):
        """Register an authorized finance `Controller` (`CTL-001`)."""
        clean = key.strip().upper()
        return self.kb.entities.create(
            name,
            "Controller",
            id=ontolite.entity_id("Controller", clean),
            aliases=[clean],
            external_ids={"ledger_key": clean},
            props={"key": clean, "role": role},
            source="finance_adj",
        )

    def ingest_monthly_bordereaux(
        self,
        *,
        binder_ref: str,
        period: str,
        file_id: str,
        file_updated_at: str,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Validate integer-cent double-entry balance and ingest one month's MGA bordereaux rows."""
        binder_id = self.resolve_ref(binder_ref)
        file_key = self.next_key("FILE")
        file_entity_id = ontolite.entity_id("BordereauxFile", file_id)
        entities_payload: list[dict[str, Any]] = [
            {
                "id": file_entity_id,
                "type": "BordereauxFile",
                "name": file_id,
                "aliases": [file_key],
                "external_ids": {"ledger_key": file_key, "filename": file_id},
                "props": {"key": file_key, "period": period},
            }
        ]
        relations_payload: list[dict[str, Any]] = []

        for row in rows:
            gross = int(row["gross_premium_cents"])
            comm = int(row["commission_cents"])
            net = int(row["net_premium_cents"])
            if gross - comm != net:
                raise ValueError(
                    f"Unbalanced bordereaux row {row['policy_no']}: {gross} - {comm} != {net}"
                )

            pol_key = row["policy_no"].strip().upper()
            pol_id = ontolite.entity_id("PolicyReturn", pol_key)
            insured_key = row["insured_key"].strip().upper()
            insured_id = ontolite.entity_id("Insured", row["insured_name"])

            entities_payload.append(
                {
                    "id": pol_id,
                    "type": "PolicyReturn",
                    "name": pol_key,
                    "aliases": [pol_key],
                    "external_ids": {"ledger_key": pol_key, "mga_policy_no": pol_key},
                    "source_times": {"mga_bordereaux": {"updated_at": file_updated_at}},
                    "event_time": row["effective_date"],
                    "props": {
                        "key": pol_key,
                        "period": period,
                        "currency": row["currency"],
                        "status": row["status"],
                        "gross_premium_cents": gross,
                        "commission_cents": comm,
                        "net_premium_cents": net,
                        "notes": row.get("notes", ""),
                    },
                }
            )
            entities_payload.append(
                {
                    "id": insured_id,
                    "type": "Insured",
                    "name": row["insured_name"],
                    "aliases": [insured_key],
                    "external_ids": {"ledger_key": insured_key},
                    "props": {"key": insured_key, "country": row["country"]},
                }
            )
            relations_payload.extend(
                [
                    {
                        "from_entity": pol_id,
                        "type": "UNDERWRITTEN_UNDER",
                        "to_entity": binder_id,
                        "event_time": row["effective_date"],
                    },
                    {
                        "from_entity": pol_id,
                        "type": "COVERS",
                        "to_entity": insured_id,
                        "event_time": row["effective_date"],
                    },
                    {
                        "from_entity": pol_id,
                        "type": "REPORTED_IN",
                        "to_entity": file_entity_id,
                        "event_time": row["effective_date"],
                    },
                ]
            )

        res = self.kb.insert.facts(
            {"entities": entities_payload, "relations": relations_payload},
            source="mga_bordereaux",
            metadata={"period": period, "file": file_id},
            resolver="default",
        )
        return {
            "entities_written": len(res.entities),
            "relations_written": len(res.relations),
            "warnings": [(w.code, w.field, w.message) for w in res.warnings],
            "duplicate_insureds": self.kb.maintenance.duplicates(type="Insured"),
        }

    def post_finance_adjustment(
        self,
        policy_ref: str,
        *,
        gross_premium_cents: int,
        commission_cents: int,
        controller_ref: str,
        rationale: str,
        effective_date: str,
        pin_for_close: bool = True,
        idempotency_key: str | None = None,
    ):
        """Governed `@service.write` controller override (atomic + audited + idempotent)."""
        return self.service.actions.call(
            "post_finance_adjustment",
            self.kb,
            policy_ref=policy_ref,
            gross_premium_cents=gross_premium_cents,
            commission_cents=commission_cents,
            controller_ref=controller_ref,
            rationale=rationale,
            effective_date=effective_date,
            pin_for_close=pin_for_close,
            actor=controller_ref,
            idempotency_key=idempotency_key,
        )

    def _post_finance_adjustment_impl(
        self,
        policy_ref: str,
        *,
        gross_premium_cents: int,
        commission_cents: int,
        controller_ref: str,
        rationale: str,
        effective_date: str,
        pin_for_close: bool = True,
    ):
        policy_id = self.resolve_ref(policy_ref)
        controller_id = self.resolve_ref(controller_ref)
        net_cents = gross_premium_cents - commission_cents
        entity_obj = self.kb.entities.update(
            policy_id,
            props={
                "gross_premium_cents": gross_premium_cents,
                "commission_cents": commission_cents,
                "net_premium_cents": net_cents,
            },
            source="finance_adj",
            event_time=effective_date,
            override_pins=True,
        )
        adj_rel = self.kb.relations.create(
            policy_id,
            "ADJUSTED_BY",
            controller_id,
            event_time=effective_date,
            props={"rationale": rationale, "net_premium_cents": net_cents},
        )
        self.kb.relations.certify(adj_rel.id, by=controller_id)
        if pin_for_close:
            entity_obj = self.kb.entities.pin(
                policy_id,
                ["gross_premium_cents", "commission_cents", "net_premium_cents"],
                by=controller_id,
            )
        self.kb.decisions.create(
            title=f"Finance adjustment on {policy_ref}",
            actor=controller_id,
            outcome=policy_id,
            rationale=rationale,
            status="approved",
        )
        return entity_obj

    def close_month(
        self,
        period: str,
        *,
        prev_period: str | None,
        snapshot_dir: Path,
    ) -> dict[str, Any]:
        """Compute period totals and record an immutable checkpoint via `kb.checkpoint()`."""
        returns = self.kb.entities.of("PolicyReturn")
        gross = int(returns.aggregate("sum", "gross_premium_cents", where={"period": period}) or 0)
        comm = int(returns.aggregate("sum", "commission_cents", where={"period": period}) or 0)
        net = int(returns.aggregate("sum", "net_premium_cents", where={"period": period}) or 0)

        snapshot_dir.mkdir(parents=True, exist_ok=True)
        ckpt = self.kb.checkpoint(
            f"close:{period}",
            prev_name=f"close:{prev_period}" if prev_period else None,
            snapshot_path=snapshot_dir / f"{self.binder}_{period}.sqlite",
        )
        return {
            "period": period,
            "closed_at": ckpt.recorded_at,
            "policy_count": returns.count(where={"period": period}),
            "gross_premium_cents": gross,
            "commission_cents": comm,
            "net_premium_cents": net,
            "entities_created": len(ckpt.diff.entities_created),
            "entities_revised": len(ckpt.diff.entities_revised),
            "contradictions": len(self.kb.contradictions.list()),
            "snapshot": ckpt.snapshot_path,
        }

    def restatement_delta(
        self,
        policy_ref: str,
        *,
        period_end: str,
        orig_close_ts: str,
        as_known_at: str | None = None,
    ) -> dict[str, Any]:
        """Compare what was booked at original close vs. restated truth for the same effective period."""
        policy_id = self.resolve_ref(policy_ref)
        known_now = as_known_at or self.kb.now()
        as_reported = self.kb.entities.get(policy_id, as_of=period_end, known_at=orig_close_ts)
        restated = self.kb.entities.get(policy_id, as_of=period_end, known_at=known_now)
        orig_net = int(as_reported.props["net_premium_cents"]) if as_reported else 0
        new_net = int(restated.props["net_premium_cents"]) if restated else 0
        return {
            "policy_key": restated.props["key"] if restated else policy_ref,
            "policy_id": policy_id,
            "period_end": period_end,
            "as_reported_net_cents": orig_net,
            "restated_net_cents": new_net,
            "prior_period_adjustment_cents": new_net - orig_net,
        }

    def run_maintenance(self, *, dry_run: bool = True) -> dict[str, Any]:
        """Caller-triggered finance ledger hygiene check via `Service.run_maintenance`."""
        report = self.service.run_maintenance(self.kb, dry_run=dry_run)
        readiness = self.kb.readiness()
        dups = report.results["duplicate_insureds"]
        dedupe = report.results["dedupe_relations"]
        return {
            "dry_run": dry_run,
            "ready": readiness.ready,
            "counts": readiness.counts,
            "tasks_ran": report.ran,
            "schema_lints": [(l.code, l.id) for l in report.results["schema_lint"]],
            "contradictions": len(self.kb.contradictions.list()),
            "duplicate_insureds": [(d.left, d.right, round(d.score, 2)) for d in dups],
            "dedupe_relation_groups": len(dedupe.groups),
            "pin_conflicts": len(report.results["conflict_digest"]),
            "conflict_events_captured": len(self.conflict_events),
        }

    def ledger_rows_sql(self) -> list[dict[str, Any]]:
        """Run a read-only sandboxed SQL query against the materialized PolicyReturn view."""
        return self.kb.sql(
            f"""
            SELECT key, id, period, status, gross_premium_cents, commission_cents, net_premium_cents
            FROM {self.policy_view}
            ORDER BY key
            """
        )

    def build_copilot_registry(self) -> ToolRegistry:
        """Expose built-in ontolite tools + `@service.read` restatement tool for a read-only MCP copilot."""
        return self.service.tools(read_only=True)


# ---------------------------------------------------------------------------
# 3. Runnable Walkthrough: March 2026 Close -> April 2026 Restatement
# ---------------------------------------------------------------------------


def main() -> None:
    clock_state = {"now": "2026-03-31T18:00:00Z"}

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db_path = root / "marine_binder_2026.sqlite"
        snapshots = root / "closes"

        with BordereauxLedgerService(db_path, binder="marine_2026", clock=lambda: clock_state["now"]) as svc:
            print("=== Step 1: Register Binder & Controller + Ingest March 2026 MGA Bordereaux ===")
            svc.register_binder(
                key="BND-001",
                name="Marine Cargo Delegated Authority 2026",
                line_of_business="Marine Cargo",
                carrier="Lloyd's Syndicate 2026",
                effective_year=2026,
            )
            svc.register_controller(key="CTL-001", name="Maria Alvarez", role="senior_controller")

            march_res = svc.ingest_monthly_bordereaux(
                binder_ref="BND-001",
                period="2026-03",
                file_id="bdx_mga_2026_03.xlsx",
                file_updated_at="2026-03-31T12:00:00Z",
                rows=[
                    {
                        "policy_no": "POL-1001",
                        "insured_key": "INS-001",
                        "insured_name": "Acme Logistics",
                        "country": "US",
                        "currency": "USD",
                        "status": "bound",
                        "effective_date": "2026-03-10T00:00:00Z",
                        "gross_premium_cents": 100_000_00,   # $100,000.00
                        "commission_cents": 15_000_00,       #  $15,000.00
                        "net_premium_cents": 85_000_00,      #  $85,000.00
                    },
                    {
                        "policy_no": "POL-1002",
                        "insured_key": "INS-002",
                        "insured_name": "Acme Logistics UK",
                        "country": "GB",
                        "currency": "USD",
                        "status": "bound",
                        "effective_date": "2026-03-18T00:00:00Z",
                        "gross_premium_cents": 50_000_00,    #  $50,000.00
                        "commission_cents": 7_500_00,        #   $7,500.00
                        "net_premium_cents": 42_500_00,      #  $42,500.00
                    },
                ],
            )
            print("Ingested:", march_res["entities_written"], "entities,", march_res["relations_written"], "relations")

            print("\n=== Step 2: Ops Duplicate Triage (Do-Not-Merge Lock) ===")
            cands = svc.kb.entities.candidates("Acme Logistics", type="Insured")
            print("Candidates for 'Acme Logistics':", [(c.id, c.score, c.match) for c in cands])
            svc.kb.entities.reject_duplicate(
                "insured:acme-logistics",
                "insured:acme-logistics-uk",
                reason="Distinct legal entities (US parent vs UK subsidiary)",
            )
            print("Rejected duplicate pairs:", len(svc.kb.entities.rejected_duplicates().items))

            print("\n=== Step 3: Controller Adjustment + Certified ADJUSTED_BY + Field Pinning ===")
            clock_state["now"] = "2026-04-01T15:00:00Z"
            pol1 = svc.post_finance_adjustment(
                "POL-1001",
                gross_premium_cents=100_000_00,
                commission_cents=12_000_00,   # negotiated 12% override, not 15%
                controller_ref="CTL-001",
                rationale="Binder addendum #3 lowered commission to 12% effective March 10",
                effective_date="2026-03-10T00:00:00Z",
                pin_for_close=True,
            )
            print(
                "POL-1001 after finance adjustment:",
                _fmt_usd(pol1.props["net_premium_cents"]),
                "| pinned:",
                sorted(pol1.pinned_props.keys()),
            )

            print("\n=== Step 4: March 2026 Month-End Close ===")
            clock_state["now"] = "2026-04-02T17:00:00Z"
            march_close = svc.close_month("2026-03", prev_period=None, snapshot_dir=snapshots)
            march_close_ts = march_close["closed_at"]
            print(
                f"March close ({march_close_ts}): policies={march_close['policy_count']} "
                f"gross={_fmt_usd(march_close['gross_premium_cents'])} "
                f"net={_fmt_usd(march_close['net_premium_cents'])}"
            )
            print("Snapshot written:", Path(march_close["snapshot"]).name)

            print("\n=== Step 5: April 2026 Bordereaux (Stale Resend + Backdated March Endorsement) ===")
            clock_state["now"] = "2026-04-12T10:00:00Z"
            april_res = svc.ingest_monthly_bordereaux(
                binder_ref="BND-001",
                period="2026-03",
                file_id="bdx_mga_2026_04_restated.xlsx",
                file_updated_at="2026-04-12T09:00:00Z",
                rows=[
                    # Stale MGA resend on POL-1001 trying to revert commission to 15% -> BLOCKED by pin!
                    {
                        "policy_no": "POL-1001",
                        "insured_key": "INS-001",
                        "insured_name": "Acme Logistics",
                        "country": "US",
                        "currency": "USD",
                        "status": "bound",
                        "effective_date": "2026-03-10T00:00:00Z",
                        "gross_premium_cents": 100_000_00,
                        "commission_cents": 15_000_00,
                        "net_premium_cents": 85_000_00,
                    },
                    # Backdated March 20 endorsement on POL-1002 (+$20,000 gross / +$17,000 net)!
                    {
                        "policy_no": "POL-1002",
                        "insured_key": "INS-002",
                        "insured_name": "Acme Logistics UK",
                        "country": "GB",
                        "currency": "USD",
                        "status": "endorsed",
                        "effective_date": "2026-03-20T00:00:00Z",
                        "gross_premium_cents": 70_000_00,
                        "commission_cents": 10_500_00,
                        "net_premium_cents": 59_500_00,
                    },
                ],
            )
            print("April ingest warnings (pins protected POL-1001):", april_res["warnings"])

            pol1_now = svc.kb.entities.get(svc.resolve_ref("POL-1001"))
            assert pol1_now is not None
            assert pol1_now.props["net_premium_cents"] == 88_000_00
            pol1_files = svc.kb.relations.list(from_entity=pol1_now.id, type="REPORTED_IN").items
            assert len(pol1_files) == 2

            print("\n=== Step 6: Bi-Temporal Restatement Delta (As-Reported vs. Restated March) ===")
            delta = svc.restatement_delta(
                "POL-1002",
                period_end="2026-03-31T23:59:59Z",
                orig_close_ts=march_close_ts,
                as_known_at="2026-04-12T12:00:00Z",
            )
            print(
                f"POL-1002 March net -> as-reported: {_fmt_usd(delta['as_reported_net_cents'])}, "
                f"restated: {_fmt_usd(delta['restated_net_cents'])}, "
                f"PPA to book in April: {_fmt_usd(delta['prior_period_adjustment_cents'])}"
            )
            assert delta["as_reported_net_cents"] == 42_500_00
            assert delta["restated_net_cents"] == 59_500_00
            assert delta["prior_period_adjustment_cents"] == 17_000_00

            print("\n=== Step 7: Movement Diff, SQL Ledger View, MCP Copilot & Maintenance Check ===")
            diff = svc.kb.diff(march_close_ts, "2026-04-12T12:00:00Z")
            print("Entities revised since March close:", diff.entities_revised)
            print(f"SQL Ledger View ({svc.policy_view}):")
            for row in svc.ledger_rows_sql():
                print(
                    f"  {row['key']}  status={row['status']:<8}  "
                    f"gross={_fmt_usd(row['gross_premium_cents'])}  "
                    f"net={_fmt_usd(row['net_premium_cents'])}"
                )

            tools = svc.build_copilot_registry()
            rpc_out = tools.call(
                svc.kb,
                "ledger_restatement_delta",
                {
                    "policy_key": "POL-1002",
                    "period_end": "2026-03-31T23:59:59Z",
                    "orig_close_ts": march_close_ts,
                    "as_known_at": "2026-04-12T12:00:00Z",
                },
                read_only=True,
            )
            print("MCP read-only tool output:", json.dumps(rpc_out))

            maint = svc.run_maintenance(dry_run=True)
            print("Maintenance check:", maint)
            assert maint["ready"] is True
            assert maint["duplicate_insureds"] == []


if __name__ == "__main__":
    main()
