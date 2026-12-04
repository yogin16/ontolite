"""Realistic multi-actor, multi-session fixtures for holistic OntoLite integration tests."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import ontolite
from ontolite import (
    EdgeHop,
    GraphView,
    KB,
    Schema,
    entity,
    hop,
    interface,
    prop,
    relation,
    source_priority,
)


class MutableClock:
    """Deterministic controllable UTC clock for multi-week bi-temporal test scenarios."""

    def __init__(self, initial: str = "2026-07-01T09:00:00Z") -> None:
        self.now = initial

    def set(self, value: str) -> None:
        self.now = value

    def __call__(self) -> str:
        return self.now


# ---------------------------------------------------------------------------
# Fixture 1: Executive Project & Agent Memory Workspace (Japan Design Sprint)
# ---------------------------------------------------------------------------


@entity
class SprintPerson:
    role: Annotated[str, prop(index=True)] = ""
    location: Annotated[str, prop(index=True)] = ""
    email: Annotated[str, prop(identity=True)] = ""


@entity
class SprintOrg:
    sector: str = ""
    city: Annotated[str, prop(index=True)] = ""
    summary: str = ""


@entity
class SprintProject:
    code: Annotated[str, prop(identity=True)]
    status: Annotated[str, prop(enum=("planning", "in_field", "completed"), index=True)] = "planning"
    budget_usd: Annotated[int, prop(min=0, survivorship=source_priority("finance", "pm", "bot"))] = 0
    event_date: str = ""
    summary: str = ""


@relation(from_=SprintPerson, to=SprintOrg, cardinality="N:1", from_name="employer", to_name="members")
class WORKS_AT:
    pass


@relation(from_=SprintPerson, to=SprintProject, cardinality="M:N", from_name="projects_led", to_name="leads")
class LEADS:
    pass


@relation(from_=SprintProject, to=SprintOrg, cardinality="M:N", from_name="partners", to_name="partner_projects")
class PARTNERS_WITH:
    pass


def build_japan_design_sprint_kb(
    path: str | Path = ":memory:",
    *,
    clock: MutableClock | None = None,
) -> tuple[KB, MutableClock]:
    """Build a multi-week bi-temporal workspace using typed `Schema.from_models()`, sessions, preferences, decisions & wiki."""
    clk = clock or MutableClock("2026-07-01T09:00:00Z")
    schema = Schema.from_models(
        SprintPerson,
        SprintOrg,
        SprintProject,
        WORKS_AT,
        LEADS,
        PARTNERS_WITH,
    )
    kb = ontolite.open(path, schema=schema, level="balanced", contradiction="supersede", clock=clk)

    # --- Phase 1: July 2026 Kickoff ---
    nadia = kb.entities.create(
        SprintPerson(
            name="Nadia Okafor",
            role="Principal Product Designer",
            location="London",
            email="nadia@civicstudio.io",
        ),
        source="hr",
    )
    kenji = kb.entities.create(
        SprintPerson(
            name="Kenji Sato",
            role="Transit Accessibility Director",
            location="Kyoto",
            email="kenji@soracitylab.jp",
        ),
        source="crm",
    )
    sora = kb.entities.create(
        SprintOrg(
            name="Sora City Lab",
            sector="Civic Innovation",
            city="Kyoto",
            summary="Municipal accessibility and transit signage research lab in Kyoto.",
        ),
        source="crm",
    )
    sprint = kb.entities.create(
        SprintProject(
            name="Japan Universal Design Sprint",
            code="JDS-2026",
            status="planning",
            budget_usd=120_000,
            event_date="2026-07-10",
            summary="Six-week field sprint redesigning bilingual tactile transit wayfinding in Kyoto.",
        ),
        source="pm",
    )

    kenji.link.employer.set(sora, event_time="2026-07-01T09:00:00Z")
    nadia.link.projects_led.add(sprint, event_time="2026-07-01T09:00:00Z")
    partner_rel = sprint.link.partners.add(
        sora,
        event_time="2026-07-01T09:00:00Z",
        props={"role": "field-host"},
    )
    kb.relations.certify(partner_rel.id, by="steward:nadia")
    kb.schema.create_view("SprintProject")

    kb.insert.text(
        (
            "Session 2026-07-01 Kickoff: Nadia Okafor confirmed the Japan Universal Design Sprint "
            "with Sora City Lab in Kyoto. Initial budget is $120,000 USD. Pilot focuses on tactile "
            "station wayfinding and high-contrast signage."
        ),
        source_id="session/2026-07-01-kickoff",
        event_time="2026-07-01T09:00:00Z",
    )
    kb.preferences.create(
        nadia.id,
        "briefing_format",
        "bulleted executive summary with citations",
        stance="preference",
        strength=0.95,
        event_time="2026-07-01T09:00:00Z",
    )
    kb.decisions.create(
        "Start pilot in Kyoto before Tokyo expansion",
        actor=nadia.id,
        rationale="Sora City Lab provides direct municipal transit station access.",
        status="accepted",
        event_time="2026-07-01T09:00:00Z",
    )
    kb.comments.add(sprint.id, "Verified initial $120k allocation with finance.", by="steward:nadia")

    # Initial living wiki pages
    kb.wiki.write(
        "projects/japan-sprint",
        body=(
            "# Japan Universal Design Sprint\n\n"
            f"Led by [[{nadia.id}|Nadia Okafor]] in partnership with [[{sora.id}]] "
            "[cite:session/2026-07-01-kickoff].\n\n"
            "## Scope (v1)\n"
            "- Status: planning\n"
            "- Initial budget: $120,000 USD\n"
            f"- Primary partner contact: [[{kenji.id}]]\n"
            "- See [[partners/sora-city-lab]] for lab logistics.\n"
        ),
        tags=["sprint", "japan", "accessibility"],
        source="session-sync",
        event_time="2026-07-01T09:00:00Z",
    )
    kb.wiki.write(
        "partners/sora-city-lab",
        body=(
            "# Sora City Lab\n\n"
            f"Kyoto civic research partner led by [[{kenji.id}]] [cite:session/2026-07-01-kickoff].\n"
            "Hosting the [[projects/japan-sprint]] field trials.\n"
        ),
        tags=["partner", "kyoto"],
        source="session-sync",
        event_time="2026-07-01T09:00:00Z",
    )
    kb.wiki.write(
        "playbooks/field-research",
        body=(
            "# Field Research Playbook\n\n"
            "Always obtain municipal accessibility review before installing prototype signage.\n"
            f"Format stakeholder readouts per [[{nadia.id}]]'s executive summary preference.\n"
        ),
        tags=["playbook"],
        source="handbook",
        event_time="2026-07-01T09:00:00Z",
    )

    # --- Phase 2: August 2026 Mid-Sprint Expansion & Revisions ---
    clk.set("2026-08-15T14:00:00Z")
    tokyo_org = kb.entities.create(
        SprintOrg(
            name="Metro East Transit",
            sector="Public Transit",
            city="Tokyo",
            summary="Commuter rail operator in eastern Tokyo.",
        ),
        source="crm",
    )
    kb.entities.update(
        sprint.id,
        props={"status": "in_field", "budget_usd": 165_000},
        source="finance",
        event_time="2026-08-15T14:00:00Z",
    )
    kb.entities.pin(sprint.id, ["budget_usd"], by="steward:finance")

    kb.insert.text(
        (
            "Session 2026-08-15 Site Review: Kyoto tactile prototypes cut wayfinding errors by 41%. "
            "Finance approved a budget increase to $165,000 USD to add a Tokyo follow-up pilot with "
            "Metro East Transit."
        ),
        source_id="session/2026-08-15-site-review",
        event_time="2026-08-15T14:00:00Z",
    )
    kb.wiki.write(
        "projects/japan-sprint",
        body=(
            "# Japan Universal Design Sprint\n\n"
            f"Led by [[{nadia.id}|Nadia Okafor]] with [[{sora.id}]] "
            "[cite:session/2026-07-01-kickoff, session/2026-08-15-site-review].\n\n"
            "## Scope (v2 — In Field)\n"
            "- Status: in_field (41% error reduction in Kyoto prototypes)\n"
            "- Approved budget: $165,000 USD\n"
            f"- Follow-up phase: [[projects/tokyo-pilot]] with [[{tokyo_org.id}]]\n"
        ),
        tags=["sprint", "japan", "accessibility", "in-field"],
        source="dream",
        event_time="2026-08-15T14:00:00Z",
    )
    kb.wiki.write(
        "projects/tokyo-pilot",
        body=(
            "# Tokyo Pilot\n\n"
            f"Follow-up commuter rail signage deployment with [[{tokyo_org.id}]], "
            "building directly on [[projects/japan-sprint]] [cite:session/2026-08-15-site-review].\n"
        ),
        tags=["pilot", "tokyo"],
        source="dream",
        event_time="2026-08-15T14:00:00Z",
    )
    kb.wiki.pin("playbooks/field-research", by="steward:nadia")

    return kb, clk


# ---------------------------------------------------------------------------
# Fixture 2: Enterprise SaaS Operations & MDM Ledger (Typed Models + GraphView)
# ---------------------------------------------------------------------------


@interface
class Expirable:
    expires_at: str


@entity(implements=[Expirable])
class Account:
    key: Annotated[str, prop(identity=True)]
    tier: Annotated[str, prop(enum=("free", "pro", "enterprise"), index=True)] = "free"
    arr_cents: Annotated[int, prop(min=0, index=True, survivorship=source_priority("billing", "crm", "support"))] = 0
    region: Annotated[str, prop(index=True)] = "NA"
    expires_at: str = "2027-12-31"
    tags: Annotated[list[str], prop(survivorship="union")] = []


@entity
class Team:
    code: Annotated[str, prop(identity=True)]
    active: bool = True


@entity
class Contract:
    code: Annotated[str, prop(identity=True)]
    value_cents: Annotated[int, prop(min=0)] = 0
    status: Annotated[str, prop(enum=("draft", "active", "expired"), index=True)] = "active"


@entity
class Incident:
    ticket: Annotated[str, prop(identity=True)]
    severity: Annotated[str, prop(enum=("sev1", "sev2", "sev3"), index=True)] = "sev2"
    due_date: str = "2026-09-01"
    resolved: bool = False


@relation(from_=Account, to=Team, cardinality="N:1", from_name="owner_team", to_name="accounts")
class OWNED_BY:
    pass


@relation(from_=Contract, to=Account, cardinality="N:1", from_name="account", to_name="contracts")
class FOR_ACCOUNT:
    pass


@relation(from_=Incident, to=Account, cardinality="N:1", from_name="account", to_name="incidents")
class AFFECTS:
    pass


class AccountDossier(GraphView):
    root: Account
    owner_team: Team | None = hop("OWNED_BY", direction="out", target_type="Team", many=False)
    contracts: list[EdgeHop] = hop("FOR_ACCOUNT", direction="in", target_type="Contract", include_edge_props=True)
    incidents: list[Incident] = hop("AFFECTS", direction="in", target_type="Incident")


def build_enterprise_saas_ops_kb(
    path: str | Path = ":memory:",
    *,
    clock: MutableClock | None = None,
    schema_mode: str = "warn",
    namespace: str = "default",
) -> tuple[KB, MutableClock]:
    """Build a typed SaaS revenue + incident ops ledger with MDM survivorship, pins, views & runbooks."""
    clk = clock or MutableClock("2026-09-01T10:00:00Z")
    schema = Schema.from_models(
        Expirable,
        Account,
        Team,
        Contract,
        Incident,
        OWNED_BY,
        FOR_ACCOUNT,
        AFFECTS,
    )
    kb = ontolite.open(
        path,
        namespace=namespace,
        schema=schema,
        schema_mode=schema_mode,
        contradiction="supersede",
        clock=clk,
    )

    ent_team = kb.entities.create(Team(name="Enterprise Success", code="TEAM-ENT", active=True), source="hr")
    smb_team = kb.entities.create(Team(name="Growth Pod", code="TEAM-SMB", active=True), source="hr")
    inactive_team = kb.entities.create(Team(name="Legacy Ops", code="TEAM-LEG", active=False), source="hr")

    acme_na = kb.entities.create(
        Account(
            name="Acme North America",
            key="ACME-NA",
            tier="enterprise",
            arr_cents=480_000_00,
            region="NA",
            expires_at="2027-06-30",
            tags=["soc2", "strategic"],
        ),
        source="billing",
    )
    acme_eu = kb.entities.create(
        Account(
            name="Acme Europe",
            key="ACME-EU",
            tier="enterprise",
            arr_cents=220_000_00,
            region="EU",
            expires_at="2026-08-15",  # already expired relative to 2026-09-01
            tags=["gdpr", "soc2"],
        ),
        source="billing",
    )
    beta = kb.entities.create(
        Account(
            name="Beta Analytics",
            key="BETA-01",
            tier="pro",
            arr_cents=48_000_00,
            region="NA",
            expires_at="2027-01-15",
            tags=["self-serve"],
        ),
        source="crm",
    )
    gamma = kb.entities.create(
        Account(
            name="Gamma Retail",
            key="GAMMA-01",
            tier="free",
            arr_cents=0,
            region="APAC",
            expires_at="2026-12-31",
            tags=["trial"],
        ),
        source="crm",
    )

    # Mark regional subsidiaries as a persistent do-not-merge pair
    kb.entities.reject_duplicate(acme_na.id, acme_eu.id, reason="distinct regional legal entities")

    # Ownership relations (certify Acme NA's ownership; leave Gamma owned by inactive team for orphan audit)
    r_acme_owner = kb.relations.create(acme_na.id, "OWNED_BY", ent_team.id, event_time="2026-01-10T00:00:00Z")
    kb.relations.certify(r_acme_owner.id, by="steward:revops")
    kb.relations.create(acme_eu.id, "OWNED_BY", ent_team.id, event_time="2026-01-10T00:00:00Z")
    kb.relations.create(beta.id, "OWNED_BY", smb_team.id, event_time="2026-03-01T00:00:00Z")
    kb.relations.create(gamma.id, "OWNED_BY", inactive_team.id, event_time="2026-04-01T00:00:00Z")

    # Contracts with link-scoped props
    c1 = kb.entities.create(Contract(name="MSA-ACME-2026", code="MSA-ACME-2026", value_cents=360_000_00, status="active"), source="billing")
    c2 = kb.entities.create(Contract(name="ADDON-SSO-2026", code="ADDON-SSO-2026", value_cents=120_000_00, status="active"), source="billing")
    c3 = kb.entities.create(Contract(name="MSA-EU-2026", code="MSA-EU-2026", value_cents=220_000_00, status="active"), source="billing")
    kb.relations.create(c1.id, "FOR_ACCOUNT", acme_na.id, props={"billing_cycle": "annual"}, event_time="2026-01-15T00:00:00Z")
    kb.relations.create(c2.id, "FOR_ACCOUNT", acme_na.id, props={"billing_cycle": "quarterly"}, event_time="2026-04-01T00:00:00Z")
    kb.relations.create(c3.id, "FOR_ACCOUNT", acme_eu.id, props={"billing_cycle": "annual"}, event_time="2026-02-01T00:00:00Z")

    # Incidents (one overdue relative to 2026-09-01)
    inc1 = kb.entities.create(
        Incident(name="INC-401 Auth Latency", ticket="INC-401", severity="sev1", due_date="2026-08-20", resolved=False),
        source="pagerduty",
    )
    kb.relations.create(inc1.id, "AFFECTS", acme_na.id, event_time="2026-08-18T11:30:00Z")

    # Pin authoritative billing ARR on Acme NA
    kb.entities.pin(acme_na.id, ["arr_cents"], by="steward:finance")

    # Materialize typed views for sandboxed SQL analytics
    kb.schema.create_view("Account")
    kb.schema.create_view("Contract")

    # Raw incident transcript + runbook & post-mortem wiki pages
    kb.insert.text(
        "INC-401 Postmortem Transcript: JWKS cache expired during key rotation affecting Acme North America.",
        source_id="incident/inc-401-log",
        event_time="2026-08-19T08:00:00Z",
    )
    kb.wiki.write(
        "runbooks/auth-failover",
        body=(
            "# Auth JWKS Failover Runbook\n\n"
            "Owned by [[team:enterprise-success]]. Triggered during [[incident:inc-401-auth-latency]] "
            "[cite:incident/inc-401-log].\n"
        ),
        tags=["runbook", "auth"],
        source="sre",
    )
    kb.wiki.write(
        "accounts/acme-north-america",
        body=(
            "# Acme North America Dossier\n\n"
            "Strategic NA enterprise account ([[account:acme-north-america]]). "
            "Impacted by [[incident:inc-401-auth-latency]]; follow [[runbooks/auth-failover]] [cite:incident/inc-401-log].\n"
        ),
        tags=["account", "enterprise"],
        source="revops",
    )

    return kb, clk


# ---------------------------------------------------------------------------
# Fixture 3: Coding Agent Memory Workspace (Preset + ADRs + Sessions)
# ---------------------------------------------------------------------------


def build_coding_agent_repo_kb(
    path: str | Path = ":memory:",
    *,
    clock: MutableClock | None = None,
) -> tuple[KB, MutableClock]:
    """Build a coding-agent memory KB using the bundled `coding-agent` preset."""
    clk = clock or MutableClock("2026-11-01T08:00:00Z")
    kb = ontolite.open(path, preset="coding-agent", clock=clk)
    kb.schema.create_view("Module")
    kb.insert.text(
        "PR #412 notes: Migrated JWT verification into src/auth/jwt.py using pure stdlib hmac.",
        source_id="pr/412",
        event_time="2026-11-01T08:00:00Z",
    )
    kb.preferences.create("person:developer", "test_command", "PYTHONPATH=src python3 -m unittest discover -s tests", stance="preference")
    kb.decisions.create(
        "Keep zero third-party core dependencies",
        actor="person:developer",
        rationale="Simplifies embedded deployment across Python 3.9-3.14.",
        status="accepted",
        event_time="2026-11-01T08:00:00Z",
    )
    kb.wiki.write(
        "architecture/auth-adr",
        body=(
            "# ADR-001: Pure-Stdlib JWT Verification\n\n"
            "All token verification must live in `src/auth/jwt.py` with zero external packages [cite:pr/412].\n"
        ),
        tags=["adr", "security"],
        source="architect",
    )
    return kb, clk


__all__ = [
    "MutableClock",
    "SprintPerson",
    "SprintOrg",
    "SprintProject",
    "WORKS_AT",
    "LEADS",
    "PARTNERS_WITH",
    "Expirable",
    "Account",
    "Team",
    "Contract",
    "Incident",
    "OWNED_BY",
    "FOR_ACCOUNT",
    "AFFECTS",
    "AccountDossier",
    "build_japan_design_sprint_kb",
    "build_enterprise_saas_ops_kb",
    "build_coding_agent_repo_kb",
]
