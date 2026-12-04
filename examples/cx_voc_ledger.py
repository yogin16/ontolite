"""CX / Voice of Customer (VoC) & Support Intelligence Ledger on ``ontolite``.

Demonstrates how a CX, VoC, or Support Engineering team can build a
production-grade ``CxVocLedgerService`` on top of ``ontolite`` for both
**VoC Analysts/Agents** (social & multi-channel trend detection, ARR-at-risk
rollups, before/after release impact) and **Customer Support Agents**
(real-time customer situation briefs, talk tracks, VIP guardrails, and
read-only MCP copilot tools).

Domain model with human-readable business keys:
  - ``CustomerAccount`` (``ACC-001``) — golden account with ``source_priority``
    health status, ``union`` social handles, and ``longest`` notes
  - ``ProductArea``     (``PRD-001``) — product surface & release state
  - ``VocSignal``       (``SIG-001``) — social post, G2 review, NPS verbatim,
    or Zendesk ticket with reach & integer sentiment score (-100..100)
  - ``VocTrend``        (``TRD-001``) — aggregated VoC theme with root cause
    and Support-ready ``recommended_talk_track``
  - ``CustomerMoment``  (``MOM-001``) — time-bounded customer situation
    (``renewal_at_risk``, ``public_callout``, ``exec_escalation``, etc.)
  - ``AgentPersona``    (``AGT-001``) — accountable TAM / Support Lead / VoC Lead

Relations:
  - ``EMITTED_BY``      (VocSignal -> CustomerAccount, from_max=1)
  - ``PART_OF_TREND``   (VocSignal -> VocTrend)
  - ``IMPACTS_PRODUCT`` (VocTrend -> ProductArea)
  - ``TRIGGERED_BY``    (CustomerMoment -> VocSignal)
  - ``OCCURS_FOR``      (CustomerMoment -> CustomerAccount, from_max=1)
  - ``LINKED_TO_TREND`` (CustomerMoment -> VocTrend)
  - ``ACCOUNTABLE_FOR`` (AgentPersona -> CustomerAccount, to_max=1)

Workflows exercised end-to-end (zero API keys, zero network calls):
  1. Seed accounts, product areas, TAMs, VIP support preferences, and a
     do-not-merge subsidiary guardrail (``reject_duplicate``)
  2. Ingest multi-channel social/support signals + merge a social stub
     (``@acme_finops``) into golden ``ACC-001``
  3. VoC Lead confirms emerging ``TRD-001`` and publishes Support talk track
  4. Detect P0 ``CustomerMoment`` (``MOM-001``), pin ``ACC-001.health_status``,
     and record an exec-sponsor decision
  5. Nightly NLP/CRM sync blocked by pins, survivorship & certified TAM lock
     (while cleanly union-merging a new social handle)
  6. Hotfix ships + bi-temporal pre-hotfix vs. post-hotfix reconstruction
  7. Materialized SQL views + answerability check + read-only MCP copilot tools
     (``cx_customer_brief`` for Support Agents, ``cx_trend_brief`` for VoC Agents)
  8. Explicit caller-triggered maintenance sweep (expire moments & auto-unpin,
     detect SLA breaches, flag untriaged signals, check duplicate candidates)

Run with:
    PYTHONPATH=src python3 examples/cx_voc_ledger.py
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import ontolite
from ontolite import Entity, Event, Schema, Service, entity, prop, relation, source_priority


# ---------------------------------------------------------------------------
# 1. Domain Schema (Field-level `prop(...)` indexing & survivorship)
# ---------------------------------------------------------------------------

CX_HEALTH_LADDER = source_priority("sla_policy", "csm_lead", "support_lead", "voc_lead", "nlp_pipeline", "crm_sync")
VOC_TRIAGE_LADDER = source_priority("voc_lead", "support_lead", "nlp_pipeline")
MOMENT_STATUS_LADDER = source_priority("sla_policy", "csm_lead", "support_lead", "voc_lead", "nlp_pipeline")
MOMENT_URGENCY_LADDER = source_priority("csm_lead", "support_lead", "voc_lead", "nlp_pipeline")


@entity()
class CustomerAccount:
    """Golden customer account (`ACC-001`) shared by Support, CSM, and VoC teams."""

    key: str = prop(index=True)                                           # e.g. "ACC-001"
    segment: str = prop(index=True)                                       # "enterprise" | "mid_market" | "smb"
    plan_tier: str = prop(index=True)                                     # "platinum" | "enterprise" | "pro" | "starter"
    health_status: str = prop(index=True, survivorship=CX_HEALTH_LADDER)  # "green" | "yellow" | "red"
    arr_usd: int                                                          # integer USD ARR (no float drift)
    region: str = prop(index=True)                                        # "NA" | "EMEA" | "APAC"
    renewal_date: str = prop(default="", index=True)                      # ISO date, e.g. "2026-06-30"
    social_handles: list[str] = prop(default_factory=list, survivorship="union")
    account_notes: str = prop(default="", survivorship="longest")


@entity()
class ProductArea:
    """Product surface (`PRD-001`) mapped to emerging VoC trends and incidents."""

    key: str = prop(index=True)                       # e.g. "PRD-001"
    product_line: str = prop(index=True)              # "billing" | "analytics" | "integrations" | "auth" | "mobile"
    owner_team: str = prop(index=True)
    release_version: str = ""
    status: str = prop(default="healthy", index=True) # "healthy" | "degraded" | "incident"


@entity()
class VocSignal:
    """Individual social post, review, NPS verbatim, call snippet, or support ticket (`SIG-001`)."""

    key: str = prop(index=True)                                         # e.g. "SIG-001"
    channel: str = prop(index=True)                                     # "x_twitter" | "reddit" | "g2" | "trustpilot" | "zendesk" | "gong" | "nps"
    sentiment: str = prop(index=True, survivorship=VOC_TRIAGE_LADDER)   # "very_negative" | "negative" | "neutral" | "positive"
    sentiment_score: int                                                # -100..100 integer score for exact SQL rollups
    author_handle: str = ""
    reach: int = 0                                                      # followers / impressions / upvotes
    external_url: str = ""
    verbatim: str = prop(default="", survivorship="longest")
    captured_at: str = prop(default="", index=True)
    triaged_status: str = prop(default="new", index=True)               # "new" | "triaged" | "linked" | "dismissed"


@entity()
class VocTrend:
    """Emerging social / multi-channel VoC theme (`TRD-001`) with Support talk track."""

    key: str = prop(index=True)                                         # e.g. "TRD-001"
    category: str = prop(index=True)                                    # "bug" | "pricing" | "ux_friction" | "competitor_switch" | "praise" | "outage"
    status: str = prop(index=True, survivorship=VOC_TRIAGE_LADDER)      # "emerging" | "confirmed" | "mitigating" | "monitoring" | "resolved"
    severity: str = prop(index=True, survivorship=VOC_TRIAGE_LADDER)    # "critical" | "high" | "medium" | "low"
    velocity_7d: int = 0                                                # signal count over trailing 7 days
    peak_reach: int = 0                                                 # max social reach across linked signals
    first_seen_at: str = ""
    root_cause_summary: str = prop(default="", survivorship="longest")
    recommended_talk_track: str = prop(default="", survivorship="longest")


@entity()
class CustomerMoment:
    """High-signal, time-bounded customer situation (`MOM-001`) requiring CX/Support action."""

    key: str = prop(index=True)                                             # e.g. "MOM-001"
    moment_type: str = prop(index=True)                                     # "renewal_at_risk" | "exec_escalation" | "public_callout" | "champion_departure" | "expansion_signal"
    status: str = prop(index=True, survivorship=MOMENT_STATUS_LADDER)       # "active" | "mitigated" | "resolved" | "expired"
    urgency: str = prop(index=True, survivorship=MOMENT_URGENCY_LADDER)     # "p0" | "p1" | "p2" | "p3"
    channel_origin: str = ""
    detected_at: str = ""
    sla_due_at: str = prop(default="", index=True)
    expires_at: str = prop(default="", index=True)
    summary: str = ""
    next_best_action: str = prop(default="", survivorship="longest")


@entity()
class AgentPersona:
    """Accountable CX / Support / VoC owner (`AGT-001`)."""

    key: str = prop(index=True)    # e.g. "AGT-001"
    role: str = prop(index=True)   # "tam" | "support_lead" | "voc_lead" | "csm"
    team: str = prop(index=True)
    email: str = ""
    active: bool = prop(default=True, index=True)


@relation(from_types=["VocSignal"], to_types=["CustomerAccount"], from_max=1)
class EmittedBy:
    """Attributes a social post, ticket, or review to a single customer account."""


@relation(from_types=["VocSignal"], to_types=["VocTrend"])
class PartOfTrend:
    """Groups a VoC signal into an emerging or confirmed VoC trend."""


@relation(from_types=["VocTrend"], to_types=["ProductArea"])
class ImpactsProduct:
    """Maps a VoC trend to the affected product area."""


@relation(from_types=["CustomerMoment"], to_types=["VocSignal"])
class TriggeredBy:
    """Links a customer situation to the signal(s) that sparked it."""


@relation(from_types=["CustomerMoment"], to_types=["CustomerAccount"], from_max=1)
class OccursFor:
    """Attaches a customer moment to its single customer account."""


@relation(from_types=["CustomerMoment"], to_types=["VocTrend"])
class LinkedToTrend:
    """Connects a customer moment to a broader multi-customer VoC trend."""


@relation(from_types=["AgentPersona"], to_types=["CustomerAccount"], to_max=1)
class AccountableFor:
    """Assigns a single accountable TAM/CSM to a customer account."""


CX_VOC_SCHEMA = Schema.from_models(
    [
        CustomerAccount,
        ProductArea,
        VocSignal,
        VocTrend,
        CustomerMoment,
        AgentPersona,
        EmittedBy,
        PartOfTrend,
        ImpactsProduct,
        TriggeredBy,
        OccursFor,
        LinkedToTrend,
        AccountableFor,
    ]
)


# ---------------------------------------------------------------------------
# 2. CxVocLedgerService Product Layer
# ---------------------------------------------------------------------------


class CxVocLedgerService:
    """Embedded CX / VoC & Support Intelligence ledger built on ``ontolite``."""

    def __init__(self, db_path: Path, *, workspace: str, clock: Any = None) -> None:
        self.workspace = workspace
        self.conflict_events: list[Event] = []
        self.service = Service(
            name=f"cx_voc:{workspace}",
            schema=CX_VOC_SCHEMA,
            schema_mode="strict",
            views=("CustomerAccount", "VocSignal", "VocTrend", "CustomerMoment"),
            maintenance_defaults=True,
        )

        @self.service.on("conflict.*")
        def _record_conflict(_kb: ontolite.KB, event: Event) -> None:
            self.conflict_events.append(event)

        @self.service.read(
            "cx_customer_brief",
            description="Support Agent brief: bi-temporal account health, active moments, signals, talk tracks, and VIP guardrails.",
            expose_mcp=True,
        )
        def _cx_customer_brief(
            kb: ontolite.KB,
            account_key: str,
            as_of: str | None = None,
            known_at: str | None = None,
        ) -> dict[str, Any]:
            return self.agent_customer_brief(account_key, as_of=as_of, known_at=known_at)

        @self.service.read(
            "cx_trend_brief",
            description="VoC Agent brief: bi-temporal trend status, total social reach, impacted accounts, and ARR at risk.",
            expose_mcp=True,
        )
        def _cx_trend_brief(
            kb: ontolite.KB,
            trend_key: str,
            as_of: str | None = None,
            known_at: str | None = None,
        ) -> dict[str, Any]:
            return self.voc_trend_brief(trend_key, as_of=as_of, known_at=known_at)

        @self.service.write("confirm_trend", source="voc_lead", atomic=True, audit=True, idempotent=True)
        def _op_confirm_trend(kb: ontolite.KB, **kwargs: Any) -> Entity:
            """Mint/confirm a `VocTrend`, link signals & product area, and pin human VoC triage."""
            kwargs.pop("actor", None)
            kwargs.pop("idempotency_key", None)
            return self._confirm_trend_impl(**kwargs)

        @self.service.write("open_customer_moment", source="csm_lead", atomic=True, audit=True, idempotent=True)
        def _op_open_customer_moment(kb: ontolite.KB, **kwargs: Any) -> Entity:
            """Open a time-bounded `CustomerMoment` and optionally pin account health."""
            kwargs.pop("actor", None)
            kwargs.pop("idempotency_key", None)
            return self._open_customer_moment_impl(**kwargs)

        @self.service.every("1d", name="expire_moments")
        def _maint_expire_moments(_kb: ontolite.KB, dry_run: bool = True) -> list[dict[str, Any]]:
            return self.expire_moments(dry_run=dry_run)

        @self.service.every("6h", name="sla_breaches", mutate=False)
        def _maint_sla_breaches(_kb: ontolite.KB) -> list[dict[str, Any]]:
            return self.detect_sla_breaches()

        @self.service.every("6h", name="untriaged_signals", mutate=False)
        def _maint_untriaged_signals(_kb: ontolite.KB) -> list[str]:
            return self.flag_untriaged_signals()

        @self.service.every("1d", name="duplicate_accounts", mutate=False)
        def _maint_duplicate_accounts(kb: ontolite.KB) -> list[Any]:
            return kb.maintenance.duplicates(type="CustomerAccount")

        self.kb = self.service.open(
            db_path,
            namespace=workspace,
            clock=clock,
        )
        # Namespace-scoped read-only SQL views for VoC & Support analytics (auto-materialized by Service).
        self.account_view = self.kb.schema.view_name("CustomerAccount")
        self.signal_view = self.kb.schema.view_name("VocSignal")
        self.trend_view = self.kb.schema.view_name("VocTrend")
        self.moment_view = self.kb.schema.view_name("CustomerMoment")

    def close(self) -> None:
        self.kb.close()

    def _next_key(self, prefix: str) -> str:
        """Mint sequential human-readable business keys (ACC-001, SIG-001, TRD-001, MOM-001)."""
        meta_key = f"seq:{prefix}"
        current = int(self.kb.meta.get(meta_key) or 0) + 1
        self.kb.meta.set(meta_key, str(current))
        return f"{prefix}-{current:03d}"

    def _resolve_key(self, entity_type: str, key: str) -> Entity:
        clean = key.strip().upper()
        page = self.kb.entities.list(external_id=("ledger_key", clean), limit=1)
        if page.items:
            return page.items[0]
        matches = self.kb.entities.of(entity_type).list(where={"key": clean}, limit=1).items
        if not matches:
            raise KeyError(f"{entity_type} {key!r} not found")
        return matches[0]

    # -- Core Ingestion & Triage Operations ---------------------------------

    def register_account(
        self,
        *,
        name: str,
        segment: str,
        plan_tier: str,
        health_status: str,
        arr_usd: int,
        region: str,
        renewal_date: str = "",
        external_crm_id: str = "",
        social_handles: list[str] | None = None,
        account_notes: str = "",
        tam_key: str | None = None,
        certify_tam_by: str | None = None,
        key: str | None = None,
        source: str = "crm_sync",
    ) -> Entity:
        """Register a golden `CustomerAccount` and optionally certify its TAM."""
        acc_key = (key or self._next_key("ACC")).strip().upper()
        acc_id = f"customeraccount:{acc_key.lower()}"
        ext_ids = {"ledger_key": acc_key}
        if external_crm_id:
            ext_ids["crm_id"] = external_crm_id
        with self.kb.batch():
            acc = self.kb.entities.create(
                name,
                "CustomerAccount",
                id=acc_id,
                aliases=[acc_key],
                external_ids=ext_ids,
                props={
                    "key": acc_key,
                    "segment": segment,
                    "plan_tier": plan_tier,
                    "health_status": health_status,
                    "arr_usd": arr_usd,
                    "region": region,
                    "renewal_date": renewal_date,
                    "social_handles": list(social_handles or []),
                    "account_notes": account_notes,
                },
                source=source,
            )
            if tam_key:
                tam = self._resolve_key("AgentPersona", tam_key)
                rel = self.kb.relations.create(
                    tam.id,
                    "ACCOUNTABLE_FOR",
                    acc.id,
                    contradiction="supersede",
                )
                if certify_tam_by:
                    self.kb.relations.certify(rel.id, by=certify_tam_by)
            return acc

    def ingest_signal(
        self,
        *,
        title: str,
        channel: str,
        sentiment: str,
        sentiment_score: int,
        verbatim: str,
        author_handle: str = "",
        reach: int = 0,
        external_url: str = "",
        account_key: str | None = None,
        account_id: str | None = None,
        trend_key: str | None = None,
        captured_at: str | None = None,
        source: str = "nlp_pipeline",
    ) -> Entity:
        """Ingest a social post, G2 review, NPS verbatim, or support ticket as a `VocSignal`."""
        sig_key = self._next_key("SIG")
        sig_id = f"vocsignal:{sig_key.lower()}"
        ts = captured_at or self.kb.now()
        with self.kb.batch():
            sig = self.kb.entities.create(
                title,
                "VocSignal",
                id=sig_id,
                aliases=[sig_key],
                external_ids={"ledger_key": sig_key},
                event_time=ts,
                props={
                    "key": sig_key,
                    "channel": channel,
                    "sentiment": sentiment,
                    "sentiment_score": sentiment_score,
                    "author_handle": author_handle,
                    "reach": reach,
                    "external_url": external_url,
                    "verbatim": verbatim,
                    "captured_at": ts,
                    "triaged_status": "linked" if trend_key else "new",
                },
                source=source,
            )
            resolved_acc_id = account_id
            if resolved_acc_id is None and account_key:
                resolved_acc_id = self._resolve_key("CustomerAccount", account_key).id
            if resolved_acc_id:
                self.kb.relations.create(
                    sig.id,
                    "EMITTED_BY",
                    resolved_acc_id,
                    event_time=ts,
                    contradiction="supersede",
                )
            if trend_key:
                trend = self._resolve_key("VocTrend", trend_key)
                self.kb.relations.create(
                    sig.id,
                    "PART_OF_TREND",
                    trend.id,
                    event_time=ts,
                )
            return sig

    def confirm_trend(
        self,
        *,
        title: str,
        category: str,
        severity: str,
        product_key: str,
        signal_keys: list[str],
        root_cause_summary: str,
        recommended_talk_track: str,
        voc_lead_key: str,
        status: str = "confirmed",
        pin_triage: bool = True,
        idempotency_key: str | None = None,
    ) -> Entity:
        """Governed `@service.write`: mint/confirm a `VocTrend`, link signals & product area, and pin triage."""
        return self.service.actions.call(
            "confirm_trend",
            self.kb,
            title=title,
            category=category,
            severity=severity,
            product_key=product_key,
            signal_keys=signal_keys,
            root_cause_summary=root_cause_summary,
            recommended_talk_track=recommended_talk_track,
            voc_lead_key=voc_lead_key,
            status=status,
            pin_triage=pin_triage,
            actor=voc_lead_key,
            idempotency_key=idempotency_key,
        )

    def _confirm_trend_impl(
        self,
        *,
        title: str,
        category: str,
        severity: str,
        product_key: str,
        signal_keys: list[str],
        root_cause_summary: str,
        recommended_talk_track: str,
        voc_lead_key: str,
        status: str = "confirmed",
        pin_triage: bool = True,
    ) -> Entity:
        trd_key = self._next_key("TRD")
        trd_id = f"voctrend:{trd_key.lower()}"
        voc_lead = self._resolve_key("AgentPersona", voc_lead_key)
        product = self._resolve_key("ProductArea", product_key)
        signals = [self._resolve_key("VocSignal", sk) for sk in signal_keys]
        peak_reach = max((int(s.props.get("reach", 0)) for s in signals), default=0)
        first_seen = min((s.props.get("captured_at") or self.kb.now() for s in signals), default=self.kb.now())

        trend = self.kb.entities.create(
            title,
            "VocTrend",
            id=trd_id,
            aliases=[trd_key],
            external_ids={"ledger_key": trd_key},
            event_time=first_seen,
            props={
                "key": trd_key,
                "category": category,
                "status": status,
                "severity": severity,
                "velocity_7d": len(signals),
                "peak_reach": peak_reach,
                "first_seen_at": first_seen,
                "root_cause_summary": root_cause_summary,
                "recommended_talk_track": recommended_talk_track,
            },
            source="voc_lead",
        )
        prod_rel = self.kb.relations.create(
            trend.id,
            "IMPACTS_PRODUCT",
            product.id,
            event_time=first_seen,
        )
        self.kb.relations.certify(prod_rel.id, by=voc_lead.id)

        for sig in signals:
            self.kb.relations.create(sig.id, "PART_OF_TREND", trend.id, event_time=sig.props["captured_at"])
            self.kb.entities.update(sig.id, props={"triaged_status": "linked"}, source="voc_lead")

        if pin_triage:
            self.kb.entities.pin(trend.id, ["severity", "status"], by=voc_lead.id)

        self.kb.comments.add(
            trend.id,
            f"VoC Lead {voc_lead_key} confirmed {trd_key} ({severity}) across {len(signals)} signals (peak reach {peak_reach:,}).",
            by=voc_lead.id,
        )
        return self.kb.entities.get(trend.id) or trend

    def open_customer_moment(
        self,
        *,
        account_key: str,
        title: str,
        moment_type: str,
        urgency: str,
        channel_origin: str,
        sla_due_at: str,
        expires_at: str,
        summary: str,
        next_best_action: str,
        signal_keys: list[str] | None = None,
        trend_key: str | None = None,
        actor_key: str | None = None,
        pin_account_health: str | None = None,
        source: str = "csm_lead",
        idempotency_key: str | None = None,
    ) -> Entity:
        """Governed `@service.write`: open a time-bounded `CustomerMoment` and optionally pin account health."""
        return self.service.actions.call(
            "open_customer_moment",
            self.kb,
            account_key=account_key,
            title=title,
            moment_type=moment_type,
            urgency=urgency,
            channel_origin=channel_origin,
            sla_due_at=sla_due_at,
            expires_at=expires_at,
            summary=summary,
            next_best_action=next_best_action,
            signal_keys=signal_keys,
            trend_key=trend_key,
            actor_key=actor_key,
            pin_account_health=pin_account_health,
            source=source,
            actor=actor_key or source,
            idempotency_key=idempotency_key,
        )

    def _open_customer_moment_impl(
        self,
        *,
        account_key: str,
        title: str,
        moment_type: str,
        urgency: str,
        channel_origin: str,
        sla_due_at: str,
        expires_at: str,
        summary: str,
        next_best_action: str,
        signal_keys: list[str] | None = None,
        trend_key: str | None = None,
        actor_key: str | None = None,
        pin_account_health: str | None = None,
        source: str = "csm_lead",
    ) -> Entity:
        mom_key = self._next_key("MOM")
        mom_id = f"customermoment:{mom_key.lower()}"
        acc = self._resolve_key("CustomerAccount", account_key)
        actor_id = self._resolve_key("AgentPersona", actor_key).id if actor_key else source
        now = self.kb.now()

        moment = self.kb.entities.create(
            title,
            "CustomerMoment",
            id=mom_id,
            aliases=[mom_key],
            external_ids={"ledger_key": mom_key},
            event_time=now,
            props={
                "key": mom_key,
                "moment_type": moment_type,
                "status": "active",
                "urgency": urgency,
                "channel_origin": channel_origin,
                "detected_at": now,
                "sla_due_at": sla_due_at,
                "expires_at": expires_at,
                "summary": summary,
                "next_best_action": next_best_action,
            },
            source=source,
        )
        self.kb.relations.create(
            moment.id,
            "OCCURS_FOR",
            acc.id,
            event_time=now,
            contradiction="supersede",
        )
        for sk in signal_keys or []:
            sig = self._resolve_key("VocSignal", sk)
            self.kb.relations.create(moment.id, "TRIGGERED_BY", sig.id, event_time=now)

        if trend_key:
            trend = self._resolve_key("VocTrend", trend_key)
            self.kb.relations.create(moment.id, "LINKED_TO_TREND", trend.id, event_time=now)

        if pin_account_health:
            self.kb.entities.update(acc.id, props={"health_status": pin_account_health}, source=source)
            self.kb.entities.pin(acc.id, "health_status", by=actor_id)

        self.kb.comments.add(
            acc.id,
            f"Opened {urgency.upper()} moment {mom_key} ({moment_type}): {summary}",
            by=actor_id,
        )
        return moment

    def simulate_nightly_nlp_crm_sync(self, *, account_key: str, trend_key: str, rogue_tam_key: str) -> dict[str, Any]:
        """Simulate an automated CRM/NLP batch job attempting stale overrides on locked fields."""
        acc = self._resolve_key("CustomerAccount", account_key)
        trend = self._resolve_key("VocTrend", trend_key)
        rogue_tam = self._resolve_key("AgentPersona", rogue_tam_key)

        # 1. Automated CRM sync tries to flip pinned health_status back to green,
        #    while legitimately adding a newly discovered handle via `union` survivorship.
        acc_res = self.kb.entities.update(
            acc.id,
            props={
                "health_status": "green",
                "social_handles": ["@acme_global_hq"],
                "account_notes": "Automated CRM note",
            },
            source="crm_sync",
        )
        # 2. Automated NLP pipeline tries to downgrade confirmed trend severity.
        trend_res = self.kb.entities.update(
            trend.id,
            props={"severity": "medium", "status": "emerging"},
            source="nlp_pipeline",
        )
        # 3. Automated CRM territory script tries to overwrite certified TAM ownership.
        rel_res = self.kb.relations.create(
            rogue_tam.id,
            "ACCOUNTABLE_FOR",
            acc.id,
            contradiction="supersede",
        )
        warnings = (
            [(w.code, w.field, w.message) for w in acc_res.warnings]
            + [(w.code, w.field, w.message) for w in trend_res.warnings]
            + [(w.code, w.field, w.message) for w in rel_res.warnings]
        )
        return {
            "account_health": acc_res.props["health_status"],
            "account_handles": acc_res.props["social_handles"],
            "trend_severity": trend_res.props["severity"],
            "warnings": warnings,
        }

    # -- Support Agent & VoC Agent Copilot Read APIs ------------------------

    def agent_customer_brief(
        self,
        account_key: str,
        *,
        as_of: str | None = None,
        known_at: str | None = None,
    ) -> dict[str, Any]:
        """Support Agent brief built from a single bi-temporal `kb.neighborhood()` call."""
        acc_now = self._resolve_key("CustomerAccount", account_key)
        hood = self.kb.neighborhood(acc_now.id, as_of=as_of, known_at=known_at)
        acc = hood.entity
        if acc is None:
            raise KeyError(f"Account {account_key} did not exist at as_of={as_of}, known_at={known_at}")

        tam_rels = [r for r in hood.incoming if r.type == "ACCOUNTABLE_FOR"]
        mom_rels = [r for r in hood.incoming if r.type == "OCCURS_FOR"]
        sig_rels = [r for r in hood.incoming if r.type == "EMITTED_BY"]

        moments: list[dict[str, Any]] = []
        talk_tracks: list[dict[str, str]] = []
        seen_trends: set[str] = set()
        for rel in mom_rels:
            mom = hood.neighbors.get(rel.from_entity)
            if not mom:
                continue
            moments.append(
                {
                    "key": mom.props["key"],
                    "moment_type": mom.props["moment_type"],
                    "status": mom.props["status"],
                    "urgency": mom.props["urgency"],
                    "next_best_action": mom.props["next_best_action"],
                }
            )
            mom_hood = self.kb.neighborhood(
                mom.id, as_of=as_of, known_at=known_at, relation_types=["LINKED_TO_TREND"]
            )
            for trel in mom_hood.outgoing:
                if trel.to_entity in seen_trends:
                    continue
                seen_trends.add(trel.to_entity)
                trend = mom_hood.neighbors.get(trel.to_entity)
                if trend:
                    talk_tracks.append(
                        {
                            "trend_key": trend.props["key"],
                            "trend_status": trend.props["status"],
                            "talk_track": trend.props["recommended_talk_track"],
                        }
                    )

        signals = [
            {
                "key": sig.props["key"],
                "channel": sig.props["channel"],
                "sentiment": sig.props["sentiment"],
                "reach": sig.props["reach"],
            }
            for rel in sig_rels
            if (sig := hood.neighbors.get(rel.from_entity)) is not None
        ]

        # Pull active support guardrails & recent executive decisions for this account.
        prefs = [f"{p.key}: {p.value}" for p in self.kb.preferences.list(subject=acc.id).items]
        decisions = [d.title for d in self.kb.decisions.list().items if acc.props["key"] in (d.title + " " + d.rationale)]

        return {
            "account_key": acc.props["key"],
            "name": acc.name,
            "segment": acc.props["segment"],
            "arr_usd": acc.props["arr_usd"],
            "health_status": acc.props["health_status"],
            "pinned_props": sorted(acc.pinned_props.keys()),
            "social_handles": acc.props.get("social_handles", []),
            "tam_ids": [r.from_entity for r in tam_rels],
            "moments": moments,
            "signals": signals,
            "talk_tracks": talk_tracks,
            "guardrail_preferences": prefs,
            "recent_decisions": decisions,
            "as_of": as_of,
            "known_at": known_at,
        }

    def voc_trend_brief(
        self,
        trend_key: str,
        *,
        as_of: str | None = None,
        known_at: str | None = None,
    ) -> dict[str, Any]:
        """VoC Agent brief: bi-temporal trend state, linked signals, total reach, and ARR at risk."""
        trd_now = self._resolve_key("VocTrend", trend_key)
        trend = self.kb.entities.get(trd_now.id, as_of=as_of, known_at=known_at)
        if trend is None:
            raise KeyError(f"Trend {trend_key} did not exist at as_of={as_of}, known_at={known_at}")

        sig_rels = self.kb.relations.list(to_entity=trend.id, type="PART_OF_TREND", as_of=as_of, known_at=known_at).items
        prod_rels = self.kb.relations.list(from_entity=trend.id, type="IMPACTS_PRODUCT", as_of=as_of, known_at=known_at).items

        total_reach = 0
        channels: set[str] = set()
        account_ids: set[str] = set()
        for rel in sig_rels:
            sig = self.kb.entities.get(rel.from_entity, as_of=as_of, known_at=known_at)
            if not sig:
                continue
            total_reach += int(sig.props.get("reach", 0))
            channels.add(sig.props["channel"])
            for erel in self.kb.relations.list(from_entity=sig.id, type="EMITTED_BY", as_of=as_of, known_at=known_at).items:
                account_ids.add(erel.to_entity)

        arr_at_risk = 0
        impacted_accounts: list[str] = []
        for aid in sorted(account_ids):
            acc = self.kb.entities.get(aid, as_of=as_of, known_at=known_at)
            if acc:
                arr_at_risk += int(acc.props.get("arr_usd", 0))
                impacted_accounts.append(acc.props["key"])

        return {
            "trend_key": trend.props["key"],
            "title": trend.name,
            "category": trend.props["category"],
            "status": trend.props["status"],
            "severity": trend.props["severity"],
            "signal_count": len(sig_rels),
            "channels": sorted(channels),
            "total_reach": total_reach,
            "impacted_accounts": impacted_accounts,
            "arr_at_risk_usd": arr_at_risk,
            "product_ids": [r.to_entity for r in prod_rels],
            "recommended_talk_track": trend.props["recommended_talk_track"],
            "as_of": as_of,
            "known_at": known_at,
        }

    def query_voc_dashboard_sql(self) -> dict[str, list[dict[str, Any]]]:
        """Run read-only SQL views powering VoC executive & Support queue dashboards."""
        trends = self.kb.sql(
            f"SELECT key, name, category, status, severity, velocity_7d, peak_reach "
            f"FROM {self.trend_view} ORDER BY peak_reach DESC, key"
        )
        moments = self.kb.sql(
            f"SELECT key, name, moment_type, status, urgency, sla_due_at "
            f"FROM {self.moment_view} ORDER BY urgency, key"
        )
        signals = self.kb.sql(
            f"SELECT channel, COUNT(*) AS cnt, SUM(reach) AS total_reach, AVG(sentiment_score) AS avg_sentiment "
            f"FROM {self.signal_view} GROUP BY channel ORDER BY total_reach DESC"
        )
        return {"trends": trends, "moments": moments, "channel_rollup": signals}

    # -- Explicit Caller-Triggered Maintenance Suite ------------------------

    def expire_moments(self, *, dry_run: bool = True) -> list[dict[str, Any]]:
        """Close past-`expires_at` moments and auto-unpin account `health_status` via `kb.maintenance.expire()`."""
        plan = self.kb.maintenance.expire(
            "CustomerMoment",
            date_field="expires_at",
            active_statuses={"active", "mitigated"},
            expired_status="expired",
            source="sla_policy",
            unpin_related={"OCCURS_FOR": ["health_status"]},
            dry_run=dry_run,
        )
        return [
            {
                "moment_key": (self.kb.entities.get(item.entity_id).props["key"] if self.kb.entities.get(item.entity_id) else item.entity_id),
                "expires_at": item.expired_at,
                "unpinned_accounts": list(item.unpinned_related.keys()),
                "applied": not dry_run,
            }
            for item in plan.items
        ]

    def detect_sla_breaches(self) -> list[dict[str, Any]]:
        """Find active `CustomerMoment` items past `sla_due_at` via `kb.maintenance.overdue()`."""
        overdue = self.kb.maintenance.overdue(
            "CustomerMoment",
            due_field="sla_due_at",
            active_statuses={"active"},
            severity_field="urgency",
        )
        return [
            {
                "moment_key": mom.props["key"],
                "urgency": mom.props["urgency"],
                "sla_due_at": mom.props["sla_due_at"],
                "summary": mom.props["summary"],
            }
            for mom in overdue
        ]

    def flag_untriaged_signals(self) -> list[str]:
        """Return `VocSignal` keys still in `new` state awaiting VoC agent triage."""
        return [s.props["key"] for s in self.kb.entities.of("VocSignal").list(where={"triaged_status": "new"}).items]

    def run_maintenance(self, *, dry_run: bool = True) -> dict[str, Any]:
        """Run full caller-triggered CX/VoC maintenance cycle via `Service.run_maintenance`."""
        report = self.service.run_maintenance(self.kb, dry_run=dry_run)
        readiness = self.kb.readiness()
        dup_pairs = report.results["duplicate_accounts"]
        dedupe = report.results["dedupe_relations"]
        return {
            "dry_run": dry_run,
            "tasks_ran": report.ran,
            "schema_lints": [(l.code, l.id) for l in report.results["schema_lint"]],
            "expired_moments": report.results["expire_moments"],
            "sla_breaches": report.results["sla_breaches"],
            "untriaged_signals": report.results["untriaged_signals"],
            "pin_conflicts": len(report.results["conflict_digest"]),
            "conflict_events_captured": len(self.conflict_events),
            "duplicate_account_candidates": [
                (d.left, d.right, round(d.score, 2)) for d in dup_pairs
            ],
            "dedupe_relation_groups": len(dedupe.groups),
            "ready": readiness.ready,
            "counts": readiness.counts,
        }

    # -- Read-Only MCP Copilot Tool Registry --------------------------------

    def build_copilot_mcp_registry(self) -> Any:
        """Return a read-only MCP registry tailored for Support Agents & VoC Agents via `Service.tools`."""
        return self.service.tools(read_only=True)


# ---------------------------------------------------------------------------
# 3. End-to-End Walkthrough (Simulated Multi-Day CX / VoC Incident & Recovery)
# ---------------------------------------------------------------------------


def main() -> None:
    clock_state = {"now": "2026-05-04T09:00:00Z"}  # Monday morning
    clock = lambda: clock_state["now"]

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "cx_voc_2026.sqlite"
        svc = CxVocLedgerService(db_path, workspace="cx_voc_2026", clock=clock)
        try:
            # ---------------------------------------------------------------
            # Step 1: Seed Golden Accounts, Product Area, TAMs & VIP Guardrails
            # ---------------------------------------------------------------
            print("=== Step 1: Seed Accounts, Product Areas, TAMs & VIP Support Guardrails ===")
            tam = svc.kb.entities.create(
                "Maya Lin",
                "AgentPersona",
                id="agentpersona:agt-001",
                aliases=["AGT-001"],
                external_ids={"ledger_key": "AGT-001", "email": "maya@example.com"},
                props={"key": "AGT-001", "role": "tam", "team": "enterprise_cs", "email": "maya@example.com", "active": True},
                source="hr_directory",
            )
            svc.kb.entities.create(
                "Devon Brooks",
                "AgentPersona",
                id="agentpersona:agt-002",
                aliases=["AGT-002"],
                external_ids={"ledger_key": "AGT-002", "email": "devon@example.com"},
                props={"key": "AGT-002", "role": "voc_lead", "team": "voc_insights", "email": "devon@example.com", "active": True},
                source="hr_directory",
            )
            svc.kb.entities.create(
                "Territory Bot",
                "AgentPersona",
                id="agentpersona:agt-003",
                aliases=["AGT-003"],
                external_ids={"ledger_key": "AGT-003", "email": "bot@example.com"},
                props={"key": "AGT-003", "role": "csm", "team": "smb_cs", "email": "bot@example.com", "active": True},
                source="crm_sync",
            )
            svc.kb.entities.create(
                "Billing & Invoice Export",
                "ProductArea",
                id="productarea:prd-001",
                aliases=["PRD-001"],
                external_ids={"ledger_key": "PRD-001"},
                props={"key": "PRD-001", "product_line": "billing", "owner_team": "fin-platform", "release_version": "v4.2.0", "status": "degraded"},
                source="release_feed",
            )

            acc1 = svc.register_account(
                key="ACC-001",
                name="Acme Global",
                segment="enterprise",
                plan_tier="platinum",
                health_status="green",
                arr_usd=480_000,
                region="NA",
                renewal_date="2026-06-30",
                external_crm_id="SFDC-001A",
                social_handles=["@acme_global"],
                account_notes="Strategic Platinum enterprise account renewing June 30; CFO sponsors quarterly QBR.",
                tam_key="AGT-001",
                certify_tam_by=tam.id,
            )
            # Distinct European legal entity with near-identical name: lock against auto-merge!
            acc2 = svc.register_account(
                key="ACC-002",
                name="Acme Global EU",
                segment="enterprise",
                plan_tier="enterprise",
                health_status="green",
                arr_usd=210_000,
                region="EMEA",
                renewal_date="2026-11-30",
                external_crm_id="SFDC-002E",
                social_handles=["@acme_eu"],
                account_notes="Independent EU subsidiary under separate MSA and billing entity.",
            )
            svc.kb.entities.reject_duplicate(
                acc1.id,
                acc2.id,
                reason="Separate legal subsidiary under independent EMEA MSA",
            )
            acc3 = svc.register_account(
                key="ACC-003",
                name="Northstar Logistics",
                segment="mid_market",
                plan_tier="pro",
                health_status="green",
                arr_usd=95_000,
                region="NA",
                renewal_date="2026-09-15",
            )
            # Store VIP Support Agent guardrail directly on ACC-001.
            svc.kb.preferences.create(
                acc1.id,
                "vip_escalation_guardrail",
                "Never send automated CSAT/NPS survey while an active P0/P1 CustomerMoment exists; loop TAM Maya Lin on all replies.",
            )
            print(f"Seeded {acc1.props['key']} (${acc1.props['arr_usd']:,} ARR), {acc2.props['key']} (do-not-merge locked), {acc3.props['key']}")

            # ---------------------------------------------------------------
            # Step 2: Ingest Multi-Channel Social/Support Signals & Merge Handle Stub
            # ---------------------------------------------------------------
            print("\n=== Step 2: Multi-Channel VoC Signals + Identity Merge (@acme_finops -> ACC-001) ===")
            clock_state["now"] = "2026-05-04T11:30:00Z"
            # Social ingestion initially creates a stub account for an unmapped X handle.
            stub = svc.register_account(
                key="ACC-999",
                name="Acme FinOps Social",
                segment="enterprise",
                plan_tier="platinum",
                health_status="yellow",
                arr_usd=480_000,
                region="NA",
                social_handles=["@acme_finops"],
                source="nlp_pipeline",
            )
            sig1 = svc.ingest_signal(
                title="Viral X thread: v4.2 invoice CSV export double-counting VAT",
                channel="x_twitter",
                sentiment="very_negative",
                sentiment_score=-92,
                author_handle="@acme_finops",
                reach=85_000,
                external_url="https://x.com/acme_finops/status/1001",
                verbatim="Since upgrading to v4.2 our monthly CSV invoice exports double-count VAT lines. Board close is blocked!",
                account_id=stub.id,
            )
            # Analyst resolves @acme_finops stub into golden ACC-001 (retargets EMITTED_BY!).
            svc.kb.entities.merge(acc1.id, stub.id, reason="Verified @acme_finops belongs to Acme Global FinOps lead")
            svc.kb.entities.update(acc1.id, props={"social_handles": ["@acme_finops"]}, source="voc_lead")

            sig2 = svc.ingest_signal(
                title="Zendesk P1 #88412: Duplicate tax lines in v4.2 billing CSV export",
                channel="zendesk",
                sentiment="very_negative",
                sentiment_score=-88,
                author_handle="controller@acme.example",
                reach=1,
                verbatim="Ticket #88412: Every invoice exported after v4.2.0 shows 2x tax total. Escalating to CFO if unresolved today.",
                account_key="ACC-001",
                source="support_lead",
            )
            sig3 = svc.ingest_signal(
                title="Reddit r/SaaSOps: Anyone else seeing broken CSV exports on v4.2?",
                channel="reddit",
                sentiment="negative",
                sentiment_score=-70,
                author_handle="u/northstar_revops",
                reach=14_500,
                verbatim="Our finance team just noticed v4.2 invoice CSV exports duplicate tax rows. Switching to manual export.",
                account_key="ACC-003",
            )
            sig4 = svc.ingest_signal(
                title="G2 Review: Great analytics, painful v4.2 billing export regression",
                channel="g2",
                sentiment="negative",
                sentiment_score=-55,
                author_handle="Verified Enterprise User",
                reach=3_200,
                verbatim="Love the reporting UI, but the v4.2 billing CSV export bug stalled our month-end reconciliation.",
                account_key="ACC-001",
            )
            # An untriaged unrelated signal to be surfaced later by maintenance.
            sig5_untriaged = svc.ingest_signal(
                title="Trustpilot mention: Mobile dark-mode contrast feedback",
                channel="trustpilot",
                sentiment="neutral",
                sentiment_score=-10,
                author_handle="j_patel_ops",
                reach=420,
                verbatim="Mobile dashboard looks crisp overall, though dark-mode chart labels are a bit faint.",
                account_key="ACC-002",
            )
            print(f"Ingested {sig1.props['key']}..{sig5_untriaged.props['key']}; merged @acme_finops stub into ACC-001")

            # ---------------------------------------------------------------
            # Step 3: VoC Lead Confirms Emerging Trend (TRD-001) + Talk Track
            # ---------------------------------------------------------------
            print("\n=== Step 3: VoC Lead Confirms Trend TRD-001 & Publishes Support Talk Track ===")
            clock_state["now"] = "2026-05-04T13:00:00Z"
            trd1 = svc.confirm_trend(
                title="v4.2 Invoice CSV Export Double-Tax Bug",
                category="bug",
                severity="critical",
                product_key="PRD-001",
                signal_keys=[sig1.props["key"], sig2.props["key"], sig3.props["key"], sig4.props["key"]],
                root_cause_summary="v4.2.0 CSV serializer joined tax_lines twice when multi-jurisdiction VAT is enabled.",
                recommended_talk_track=(
                    "Acknowledge the v4.2.0 CSV tax duplication regression immediately; share workaround flag "
                    "'legacy_csv_v41=true' and ETA for hotfix v4.2.1 (May 6 18:00 UTC); do not deny impact."
                ),
                voc_lead_key="AGT-002",
            )
            monday_ts = clock_state["now"]
            print(f"Confirmed {trd1.props['key']} ({trd1.props['severity']}) | pinned={sorted(trd1.pinned_props.keys())}")

            # ---------------------------------------------------------------
            # Step 4: Open P0 CustomerMoment (MOM-001) on ACC-001 & Pin Health
            # ---------------------------------------------------------------
            print("\n=== Step 4: Detect P0 CustomerMoment MOM-001 on ACC-001 (Pin Health + Decision) ===")
            clock_state["now"] = "2026-05-04T13:15:00Z"
            mom1 = svc.open_customer_moment(
                account_key="ACC-001",
                title="Acme Global Renewal At Risk — Viral X Callout + P1 Close Blocker",
                moment_type="renewal_at_risk",
                urgency="p0",
                channel_origin="x_twitter",
                sla_due_at="2026-05-04T16:00:00Z",
                expires_at="2026-05-11T23:59:59Z",
                summary="Platinum $480k account renewing in 8 weeks posted viral X thread (85k reach) + P1 ticket over v4.2 tax bug.",
                next_best_action="TAM Maya Lin to host CFO bridge call within 2h, enable legacy_csv_v41 flag, and coordinate public X reply.",
                signal_keys=[sig1.props["key"], sig2.props["key"]],
                trend_key=trd1.props["key"],
                actor_key="AGT-001",
                pin_account_health="red",
            )
            svc.kb.decisions.create(
                "Approve 1-month service credit + dedicated FinPlatform engineer for ACC-001",
                actor=tam.id,
                outcome="approved",
                rationale="ACC-001 ($480k Platinum renewal on 2026-06-30) blocked by v4.2.0 CSV export regression.",
            )
            # Also open a second P1 moment on ACC-003 that will miss its SLA in Step 8.
            mom2 = svc.open_customer_moment(
                account_key="ACC-003",
                title="Northstar Logistics Public Reddit Complaint on v4.2 Export",
                moment_type="public_callout",
                urgency="p1",
                channel_origin="reddit",
                sla_due_at="2026-05-05T18:00:00Z",
                expires_at="2026-05-20T23:59:59Z",
                summary="Mid-market revops lead posted v4.2 bug on r/SaaSOps (14.5k reach).",
                next_best_action="Send proactive workaround guide and link to v4.2.1 release tracker.",
                signal_keys=[sig3.props["key"]],
                trend_key=trd1.props["key"],
                actor_key="AGT-002",
                source="voc_lead",
            )
            pre_hotfix_ts = "2026-05-04T14:00:00Z"
            clock_state["now"] = pre_hotfix_ts
            print(f"Opened {mom1.props['key']} (P0 on ACC-001, health pinned=red) and {mom2.props['key']} (P1 on ACC-003)")

            # ---------------------------------------------------------------
            # Step 5: Automated Nightly NLP / CRM Sync Blocked by Locks
            # ---------------------------------------------------------------
            print("\n=== Step 5: Nightly CRM/NLP Sync Blocked by Pin, Survivorship & Certified TAM Lock ===")
            clock_state["now"] = "2026-05-05T02:00:00Z"
            sync_out = svc.simulate_nightly_nlp_crm_sync(
                account_key="ACC-001",
                trend_key=trd1.props["key"],
                rogue_tam_key="AGT-003",
            )
            print(f"Post-sync ACC-001 health={sync_out['account_health']} | handles={sync_out['account_handles']}")
            print(f"Post-sync TRD-001 severity={sync_out['trend_severity']} | blocked warnings={len(sync_out['warnings'])}")
            assert sync_out["account_health"] == "red"
            assert "@acme_global_hq" in sync_out["account_handles"]
            assert "@acme_finops" in sync_out["account_handles"]
            assert sync_out["trend_severity"] == "critical"
            warning_codes = {w[0] for w in sync_out["warnings"]}
            assert {"property_pinned", "survivorship_kept", "certified_kept"}.issubset(warning_codes)

            # ---------------------------------------------------------------
            # Step 6: Hotfix v4.2.1 Ships + Bi-Temporal Before/After Comparison
            # ---------------------------------------------------------------
            print("\n=== Step 6: Hotfix v4.2.1 Ships + Bi-Temporal VoC & Support Reconstruction ===")
            clock_state["now"] = "2026-05-08T15:00:00Z"  # Friday afternoon
            svc.kb.entities.update(
                trd1.id,
                props={"status": "monitoring"},
                source="voc_lead",
                override_pins=True,
            )
            svc.kb.entities.update(
                mom1.id,
                props={
                    "status": "mitigated",
                    "next_best_action": "Confirm zero export discrepancies during May 11 dry-run before closing escalation.",
                },
                source="csm_lead",
            )
            svc.ingest_signal(
                title="Follow-up X post: @acme_finops thanks team for rapid v4.2.1 fix",
                channel="x_twitter",
                sentiment="positive",
                sentiment_score=80,
                author_handle="@acme_finops",
                reach=42_000,
                verbatim="Credit where it's due — hotfix v4.2.1 resolved our invoice exports and Maya's team got our close unblocked!",
                account_key="ACC-001",
                trend_key=trd1.props["key"],
                source="voc_lead",
            )
            friday_ts = clock_state["now"]

            brief_monday = svc.agent_customer_brief("ACC-001", as_of=pre_hotfix_ts, known_at=pre_hotfix_ts)
            brief_friday = svc.agent_customer_brief("ACC-001", as_of=friday_ts, known_at=friday_ts)
            trend_monday = svc.voc_trend_brief("TRD-001", as_of=pre_hotfix_ts, known_at=pre_hotfix_ts)
            trend_friday = svc.voc_trend_brief("TRD-001", as_of=friday_ts, known_at=friday_ts)
            week_diff = svc.kb.diff(monday_ts, friday_ts)

            print(
                f"ACC-001 Monday -> moment={brief_monday['moments'][0]['status']} signals={len(brief_monday['signals'])} "
                f"| Friday -> moment={brief_friday['moments'][0]['status']} signals={len(brief_friday['signals'])}"
            )
            print(
                f"TRD-001 Monday -> status={trend_monday['status']} reach={trend_monday['total_reach']:,} ARR@risk=${trend_monday['arr_at_risk_usd']:,} "
                f"| Friday -> status={trend_friday['status']} reach={trend_friday['total_reach']:,}"
            )
            print(f"Weekly ledger diff: +{len(week_diff.entities_created)} entities, {len(week_diff.entities_revised)} revised")
            assert brief_monday["moments"][0]["status"] == "active"
            assert brief_friday["moments"][0]["status"] == "mitigated"
            assert trend_monday["status"] == "confirmed"
            assert trend_friday["status"] == "monitoring"
            assert trend_monday["arr_at_risk_usd"] == 575_000  # ACC-001 ($480k) + ACC-003 ($95k)

            # ---------------------------------------------------------------
            # Step 7: SQL Views + Answerability + Read-Only MCP Copilot Tools
            # ---------------------------------------------------------------
            print("\n=== Step 7: SQL VoC Dashboards + Answerability + Read-Only MCP Copilot Tools ===")
            dash = svc.query_voc_dashboard_sql()
            print(f"SQL Channel Rollup ({svc.signal_view}):")
            for row in dash["channel_rollup"]:
                print(
                    f"  {row['channel']:11s} signals={row['cnt']} reach={row['total_reach']:7,} avg_sentiment={row['avg_sentiment']:+.1f}"
                )

            ans = svc.kb.check_answerable("Acme Global v4.2 invoice CSV export tax bug")
            abstain = svc.kb.check_answerable("Acme Global office catering budget 2028")
            print(f"Support Copilot answerability -> in-scope={ans.verdict}, out-of-scope={abstain.verdict}")
            assert ans.verdict == "answerable"
            assert abstain.verdict in ("unanswerable", "partial")

            reg = svc.build_copilot_mcp_registry()
            support_payload = reg.call(
                svc.kb,
                "cx_customer_brief",
                {"account_key": "ACC-001"},
                read_only=True,
            )
            voc_payload = reg.call(
                svc.kb,
                "cx_trend_brief",
                {"trend_key": "TRD-001"},
                read_only=True,
            )
            print("MCP cx_customer_brief (Support Agent):", json.dumps({
                "account_key": support_payload["account_key"],
                "health_status": support_payload["health_status"],
                "guardrails": support_payload["guardrail_preferences"],
                "talk_tracks": [t["trend_key"] for t in support_payload["talk_tracks"]],
            }))
            print("MCP cx_trend_brief (VoC Agent):      ", json.dumps({
                "trend_key": voc_payload["trend_key"],
                "status": voc_payload["status"],
                "arr_at_risk_usd": voc_payload["arr_at_risk_usd"],
                "impacted_accounts": voc_payload["impacted_accounts"],
            }))
            assert len(support_payload["guardrail_preferences"]) == 1
            assert support_payload["talk_tracks"][0]["trend_key"] == "TRD-001"
            assert voc_payload["arr_at_risk_usd"] == 575_000

            # ---------------------------------------------------------------
            # Step 8: Caller-Triggered Maintenance Sweep (Expiry, SLAs, Dedup)
            # ---------------------------------------------------------------
            print("\n=== Step 8: Post-Window CX Maintenance Sweep (Moment Expiry + SLA Breaches + Dedup Guard) ===")
            clock_state["now"] = "2026-05-12T08:00:00Z"  # Past MOM-001 expires_at & MOM-002 sla_due_at
            preview = svc.run_maintenance(dry_run=True)
            print(
                f"Dry-run -> expiring={[m['moment_key'] for m in preview['expired_moments']]} "
                f"sla_breaches={[b['moment_key'] for b in preview['sla_breaches']]} "
                f"untriaged={preview['untriaged_signals']} "
                f"dup_candidates={preview['duplicate_account_candidates']}"
            )
            assert [m["moment_key"] for m in preview["expired_moments"]] == ["MOM-001"]
            assert [b["moment_key"] for b in preview["sla_breaches"]] == ["MOM-002"]
            assert preview["untriaged_signals"] == [sig5_untriaged.props["key"]]
            # ACC-001 and ACC-002 MUST NOT appear as duplicate candidates thanks to reject_duplicate!
            assert all({a, b} != {acc1.id, acc2.id} for a, b, _ in preview["duplicate_account_candidates"])

            applied = svc.run_maintenance(dry_run=False)
            mom1_after = svc.kb.entities.get(mom1.id)
            acc1_after = svc.kb.entities.get(acc1.id)
            assert mom1_after is not None and mom1_after.props["status"] == "expired"
            assert acc1_after is not None and "health_status" not in acc1_after.pinned_props
            print(
                f"Applied -> MOM-001={mom1_after.props['status']}, "
                f"ACC-001 pinned={sorted(acc1_after.pinned_props.keys())}, "
                f"ready={applied['ready']}"
            )
        finally:
            svc.close()


if __name__ == "__main__":
    main()
