"""Seed realistic multi-repo OntoLite ledgers for the GitHub-like LedgerHub demo.

Pure Python stdlib + OntoLite core (zero third-party dependencies, zero network calls).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated, Any

import ontolite
from ontolite import Actions, Schema, action, entity, prop, relation, trigger
from ontolite.models import plain


# ---------------------------------------------------------------------------
# Repo 1 Schema: acme/legal-contracts
# ---------------------------------------------------------------------------


@entity
class Company:
    key: Annotated[str, prop(identity=True)]
    tier: Annotated[str, prop(enum=("free", "pro", "enterprise"), index=True)] = "enterprise"
    region: str = "US"


@entity
class Contract:
    code: Annotated[str, prop(identity=True)]
    status: Annotated[str, prop(enum=("draft", "active", "renewal_pending", "expired"), index=True)] = "active"
    value_cents: int = 0
    renewal_date: str = ""
    owner: str = ""


@entity
class Clause:
    code: Annotated[str, prop(identity=True)]
    category: Annotated[str, prop(index=True)] = "liability"
    summary: str = ""
    cap_months: int = 12


@relation(from_=Contract, to=Company, cardinality="N:1")
class FOR_COMPANY:
    pass


@relation(from_=Contract, to=Clause, cardinality="1:N")
class HAS_CLAUSE:
    pass


# ---------------------------------------------------------------------------
# Repo 2 Schema: acme/compliance-controls
# ---------------------------------------------------------------------------


@entity
class Control:
    code: Annotated[str, prop(identity=True)]
    framework: Annotated[str, prop(index=True)] = "SOC2"
    status: Annotated[str, prop(enum=("passing", "needs_review", "failing"), index=True)] = "passing"
    owner: str = ""


@entity
class Finding:
    code: Annotated[str, prop(identity=True)]
    severity: Annotated[str, prop(enum=("low", "medium", "high", "critical"), index=True)] = "medium"
    status: Annotated[str, prop(enum=("open", "mitigated", "closed"), index=True)] = "open"
    summary: str = ""


@relation(from_=Finding, to=Control, cardinality="N:1")
class AFFECTS_CONTROL:
    pass


# ---------------------------------------------------------------------------
# Repo 3 Schema: acme/customer-voice
# ---------------------------------------------------------------------------


@entity
class Account:
    key: Annotated[str, prop(identity=True)]
    arr_cents: int = 0
    segment: Annotated[str, prop(index=True)] = "enterprise"


@entity
class Theme:
    key: Annotated[str, prop(identity=True)]
    priority: Annotated[str, prop(enum=("p0", "p1", "p2"), index=True)] = "p1"
    summary: str = ""


@relation(from_=Account, to=Theme, cardinality="M:N")
class REQUESTED_THEME:
    pass


# ---------------------------------------------------------------------------
# Governed Actions attached to LedgerHub repos
# ---------------------------------------------------------------------------


@action(mode="write", description="Sync merged proposal summary to downstream ERP / audit log")
@trigger(on="proposal.merged", mode="deferred", map_args=lambda ev: {"proposal_id": ev.target_id or ""})
def notify_downstream_on_merge(kb: Any, proposal_id: str) -> dict[str, Any]:
    """Record a downstream notification decision when a proposal merges."""
    pr = kb.proposals.get(proposal_id)
    title = pr.title if pr is not None else proposal_id
    kb.decisions.create(
        f"Downstream sync acknowledged for {proposal_id}",
        actor="worker:erp-sync",
        rationale=f"Automatically triggered after merging '{title}'",
        status="accepted",
    )
    return {"synced": proposal_id, "title": title}


@action(mode="read", description="Summarize open lock conflicts and active proposals")
def governance_digest(kb: Any) -> dict[str, Any]:
    """Compute a read-only governance digest."""
    return {
        "open_proposals": len(kb.proposals.list(status="open")),
        "merged_proposals": len(kb.proposals.list(status="merged")),
        "conflicts": len(kb.contradictions.list()),
    }


def build_demo_actions() -> Actions:
    """Return the shared Actions registry bound when LedgerHub opens any demo repo."""
    return Actions.from_functions([notify_downstream_on_merge, governance_digest])


REPO_SPECS: list[dict[str, str]] = [
    {
        "slug": "acme/legal-contracts",
        "file": "acme__legal-contracts.db",
        "description": "Commercial contracts, liability clauses, CFO-pinned deal values, and AI-extracted addendum PRs.",
        "topic": "Legal & Revenue Ledger",
    },
    {
        "slug": "acme/compliance-controls",
        "file": "acme__compliance-controls.db",
        "description": "SOC 2 controls, security findings, audit evidence attachments, and automated scanner PRs.",
        "topic": "Security & Compliance",
    },
    {
        "slug": "acme/customer-voice",
        "file": "acme__customer-voice.db",
        "description": "Enterprise customer accounts, synthesized VoC product themes, and living wiki briefs.",
        "topic": "Product & VoC",
    },
]


def _seed_legal(db_path: Path) -> None:
    schema = Schema.from_models(Company, Contract, Clause, FOR_COMPANY, HAS_CLAUSE)
    with ontolite.open(db_path, schema=schema, actions=build_demo_actions()) as kb:
        kb.meta.set("repo:slug", "acme/legal-contracts")
        kb.meta.set("repo:description", REPO_SPECS[0]["description"])
        kb.meta.set("repo:topic", REPO_SPECS[0]["topic"])
        kb.schema.create_view("Company")
        kb.schema.create_view("Contract")
        kb.schema.create_view("Clause")

        acme = kb.entities.create(Company(name="Acme Corp", key="ACME", tier="enterprise", region="US"))
        globex = kb.entities.create(Company(name="Globex Holdings", key="GLBX", tier="enterprise", region="EU"))
        msa = kb.entities.create(
            Contract(
                name="Acme Master Services Agreement 2025",
                code="MSA-ACME-2025",
                status="active",
                value_cents=48_000_000,
                renewal_date="2026-06-30",
                owner="counsel:elena",
            )
        )
        globex_msa = kb.entities.create(
            Contract(
                name="Globex Enterprise Order Form",
                code="OF-GLBX-2025",
                status="active",
                value_cents=22_000_000,
                renewal_date="2026-09-15",
                owner="counsel:elena",
            )
        )
        cap_clause = kb.entities.create(
            Clause(
                name="Standard Liability Cap (12M)",
                code="CL-CAP-12M",
                category="liability",
                summary="Aggregate liability capped at 12 months of fees paid.",
                cap_months=12,
            )
        )

        r_for = msa.link.company.set(acme, event_time="2025-07-01")
        globex_msa.link.company.set(globex, event_time="2025-09-15")
        msa.link.clauses.add(cap_clause, event_time="2025-07-01")

        # Human truth locks: CFO pins signed contract value; legal counsel certifies primary counterparty edge.
        kb.entities.pin(msa.id, ["value_cents"], by="cfo:maya")
        kb.relations.certify(r_for.id, by="counsel:elena")

        # MediaSet document + citation
        msa_doc = kb.media.put(
            "doc:acme-msa-2025",
            text=(
                "Section 1. Parties: Agreement between OntoLite Inc. and Acme Corp (Enterprise Tier).\n\n"
                "Section 4. Fees: Annual subscription value is $480,000 USD, billed annually.\n\n"
                "Section 9. Limitation of Liability: Total aggregate liability shall not exceed 12 months of fees."
            ),
            mime_type="text/plain",
            title="Acme MSA 2025 (Executed PDF Text)",
            event_time="2025-07-01",
        )
        chunks = kb.media.chunks(msa_doc.source_id)
        kb.media.attach(msa.id, msa_doc.source_id, chunk_id=chunks[0].id if chunks else None, quote="Annual subscription value is $480,000 USD", confidence=0.99)
        kb.media.attach(cap_clause.id, msa_doc.source_id, chunk_id=chunks[-1].id if chunks else None, quote="shall not exceed 12 months of fees", confidence=0.97)

        # Virtual Wiki README & playbook
        kb.wiki.write(
            "README.md",
            title="Acme Legal & Contracts Ledger",
            body=(
                "# Acme Legal & Contracts Ledger\n\n"
                "Authoritative bi-temporal repository for executed enterprise contracts and clauses.\n\n"
                "## Governance Rules\n"
                "- **CFO Pin Lock:** `Contract.value_cents` is pinned by `cfo:maya` on executed deals.\n"
                "- **Counsel Certification:** `FOR_COMPANY` edges are certified by `counsel:elena`.\n"
                "- **AI Agent Workflow:** Extraction bots open Pull Requests (`kb.proposals.open`) rather than writing to `main`.\n\n"
                "See [[playbooks/renewal-policy]] and [cite:doc:acme-msa-2025].\n"
            ),
            tags=["governance", "readme"],
        )
        kb.wiki.write(
            "playbooks/renewal-policy.md",
            title="Renewal & Addendum Review Policy",
            body=(
                "# Renewal & Addendum Review Policy\n\n"
                "1. Upload executed addendum text into `kb.media`.\n"
                "2. Stage extracted updates on a branch and open a Proposal.\n"
                "3. Verify passive checks (`schema_lint`, `lock_conflicts`) and merge with `respect_locks`.\n"
            ),
            tags=["playbook"],
        )

        kb.decisions.create(
            "Require PR workflow for all automated contract extractions",
            actor="counsel:elena",
            rationale="Prevents LLM extraction drift from overwriting CFO-pinned contract values.",
            status="accepted",
        )

        # PR #1 (Already merged — demonstrates full GitHub history!)
        with kb.branches.create("legal/q1-globex-renewal-date", created_by="counsel:elena") as br1:
            br1.entities.update(globex_msa.id, props={"renewal_date": "2026-10-01"}, source="legal-review")
            pr1 = br1.propose(
                title="Update Globex renewal date per Q1 addendum",
                description="Extends Globex renewal window by 16 days to align with EU fiscal close.",
                author="counsel:elena",
                reviewers=["cfo:maya"],
                labels=["renewal", "approved"],
            )
        kb.proposals.approve(pr1.id, body="Confirmed against signed Q1 addendum.", by="cfo:maya")
        kb.proposals.merge(pr1.id, on_conflict="respect_locks", by="counsel:elena", discard_branch=True)

        # PR #2 (Open AI Agent PR — adds MediaSet doc + Clause + collides with CFO pin!)
        with kb.branches.create("agent/acme-q2-addendum", created_by="agent:contract-bot") as br2:
            add_doc = br2.media.put(
                "doc:acme-addendum-2026",
                text=(
                    "Addendum No. 2 to Acme Master Services Agreement (Effective 2026-06-01).\n\n"
                    "1. Renewal Extension: Renewal date extended to 2027-06-30.\n"
                    "2. Enhanced Liability Cap: Liability cap raised to 24 months for data protection breaches.\n"
                    "3. Draft Pricing Note (unapproved): Proposed tier adjustment $450,000 USD."
                ),
                mime_type="text/plain",
                title="Acme Q2 2026 Addendum (OCR Draft)",
                event_time="2026-06-01",
            )
            add_chunks = br2.media.chunks(add_doc.source_id)
            new_clause = br2.entities.create(
                Clause(
                    name="Data Protection Super-Cap (24M)",
                    code="CL-DPA-24M",
                    category="data_protection",
                    summary="Raises liability cap to 24 months for data protection breaches.",
                    cap_months=24,
                )
            )
            br2.media.attach(
                new_clause.id,
                add_doc.source_id,
                chunk_id=add_chunks[0].id if add_chunks else None,
                quote="Liability cap raised to 24 months for data protection breaches",
                confidence=0.94,
            )
            # Update unlocked renewal_date + attempt to overwrite CFO-pinned value_cents!
            br2.entities.update(
                msa.id,
                props={"renewal_date": "2027-06-30", "status": "renewal_pending", "value_cents": 45_000_000},
                source="agent:contract-bot",
                override_pins=True,
            )
            br2.media.attach(
                msa.id,
                add_doc.source_id,
                chunk_id=add_chunks[0].id if add_chunks else None,
                quote="Renewal date extended to 2027-06-30",
                confidence=0.96,
            )
            r_new_clause = br2.relations.create(msa.id, "HAS_CLAUSE", new_clause.id, event_time="2026-06-01")
            br2.media.attach(
                r_new_clause.id,
                add_doc.source_id,
                target_kind="relation",
                chunk_id=add_chunks[0].id if add_chunks else None,
                quote="Enhanced Liability Cap: 24 months",
                confidence=0.93,
            )
            pr2 = br2.propose(
                title="Extract Acme Q2 2026 Addendum clauses & renewal extension",
                description=(
                    "Automated extraction from `doc:acme-addendum-2026`.\n"
                    "- Adds `Clause: Data Protection Super-Cap (24M)` with citation\n"
                    "- Extends `MSA-ACME-2025.renewal_date` to `2027-06-30`\n"
                    "- Note: OCR draft also suggested `$450,000`, which collides with the `cfo:maya` pin lock — merging with `respect_locks` preserves `$480,000`."
                ),
                author="agent:contract-bot",
                reviewers=["counsel:elena", "cfo:maya"],
                labels=["ai-extraction", "needs-review"],
            )
        kb.proposals.check(pr2.id)
        kb.proposals.comment(
            pr2.id,
            "Clause citation looks accurate! Keep `value_cents` locked at $480k when merging.",
            by="counsel:elena",
            target_id=msa.id,
            field="value_cents",
        )


def _seed_compliance(db_path: Path) -> None:
    schema = Schema.from_models(Control, Finding, AFFECTS_CONTROL)
    with ontolite.open(db_path, schema=schema, actions=build_demo_actions()) as kb:
        kb.meta.set("repo:slug", "acme/compliance-controls")
        kb.meta.set("repo:description", REPO_SPECS[1]["description"])
        kb.meta.set("repo:topic", REPO_SPECS[1]["topic"])
        kb.schema.create_view("Control")
        kb.schema.create_view("Finding")

        cc6 = kb.entities.create(Control(name="CC6.1 Logical Access MFA", code="SOC2-CC6.1", framework="SOC2", status="passing", owner="secops:raj"))
        cc7 = kb.entities.create(Control(name="CC7.2 Audit Log Retention", code="SOC2-CC7.2", framework="SOC2", status="passing", owner="secops:raj"))
        kb.entities.pin(cc6.id, ["owner"], by="ciso:lin")

        kb.wiki.write(
            "README.md",
            title="SOC 2 Controls & Findings Ledger",
            body="# SOC 2 Controls & Findings Ledger\n\nTracks production security controls, scanner findings, and auditor evidence.\n",
            tags=["compliance", "readme"],
        )

        with kb.branches.create("scanner/cc7-retention-gap", created_by="agent:audit-scanner") as br:
            ev = br.media.put(
                "scan:aws-cloudtrail-2026-q2",
                text="Scanner Report: Staging bucket `logs-staging-eu` retention is 90 days; SOC2-CC7.2 requires 365 days.",
                mime_type="text/plain",
                title="CloudTrail Retention Scan Q2",
            )
            finding = br.entities.create(
                Finding(
                    name="Staging CloudTrail retention below 365d",
                    code="FND-2026-014",
                    severity="high",
                    status="open",
                    summary="Staging EU log bucket configured for 90d retention instead of 365d.",
                )
            )
            br.entities.update(cc7.id, props={"status": "needs_review"}, source="agent:audit-scanner")
            br.relations.create(finding.id, "AFFECTS_CONTROL", cc7.id, event_time="2026-06-02")
            br.media.attach(finding.id, ev.source_id, quote="retention is 90 days; SOC2-CC7.2 requires 365 days", confidence=0.98)
            pr = kb.proposals.open(
                br,
                title="Flag SOC2-CC7.2 log retention gap in staging EU",
                description="Automated CloudTrail scanner detected 90-day retention on `logs-staging-eu`.",
                author="agent:audit-scanner",
                reviewers=["secops:raj"],
                labels=["security", "soc2"],
            )
        kb.proposals.check(pr.id)


def _seed_voc(db_path: Path) -> None:
    schema = Schema.from_models(Account, Theme, REQUESTED_THEME)
    with ontolite.open(db_path, schema=schema, actions=build_demo_actions()) as kb:
        kb.meta.set("repo:slug", "acme/customer-voice")
        kb.meta.set("repo:description", REPO_SPECS[2]["description"])
        kb.meta.set("repo:topic", REPO_SPECS[2]["topic"])
        kb.schema.create_view("Account")
        kb.schema.create_view("Theme")

        northstar = kb.entities.create(Account(name="Northstar Logistics", key="NSTAR", arr_cents=65_000_000, segment="enterprise"))
        theme_pr = kb.entities.create(
            Theme(
                name="GitHub-style PR workflow for ledger edits",
                key="THEME-PR-WORKFLOW",
                priority="p0",
                summary="Enterprise buyers want branch-and-merge approval gates before AI agents mutate production records.",
            )
        )
        northstar.link.themes.add(theme_pr, event_time="2026-05-20")
        kb.wiki.write(
            "README.md",
            title="Customer Voice (VoC) Ledger",
            body="# Customer Voice Ledger\n\nSynthesizes enterprise interviews, support escalations, and product themes.\n",
            tags=["voc", "readme"],
        )

        with kb.branches.create("agent/q2-interview-synthesis", created_by="agent:voc-synthesizer") as br:
            doc = br.media.put(
                "interview:northstar-vp-eng",
                text="VP Eng (Northstar): We love single-file SQLite portability, and we need SSO + approval rules on every agent PR.",
                mime_type="text/plain",
                title="Northstar VP Eng Interview Transcript",
            )
            sso_theme = br.entities.create(
                Theme(
                    name="RBAC & Approval Gates for Ledger PRs",
                    key="THEME-PR-RBAC",
                    priority="p0",
                    summary="Require >=1 steward approval and passing schema lint before merging agent proposals.",
                )
            )
            br.relations.create(northstar.id, "REQUESTED_THEME", sso_theme.id, event_time="2026-06-03")
            br.media.attach(sso_theme.id, doc.source_id, quote="need SSO + approval rules on every agent PR", confidence=0.95)
            pr = kb.proposals.open(
                br,
                title="Add P0 theme: RBAC & Approval Gates from Northstar interview",
                description="Synthesized from Q2 enterprise customer interview transcript.",
                author="agent:voc-synthesizer",
                reviewers=["pm:priya"],
                labels=["voc", "p0"],
            )
        kb.proposals.check(pr.id)


def seed_workspace(workspace_dir: Path, *, force: bool = False) -> list[Path]:
    """Ensure all 3 demo ontology repos exist inside `workspace_dir`."""
    workspace_dir.mkdir(parents=True, exist_ok=True)
    seeders = [
        (REPO_SPECS[0]["file"], _seed_legal),
        (REPO_SPECS[1]["file"], _seed_compliance),
        (REPO_SPECS[2]["file"], _seed_voc),
    ]
    paths: list[Path] = []
    for fname, fn in seeders:
        p = workspace_dir / fname
        if force:
            for extra in workspace_dir.glob(f"{p.stem}*"):
                if extra.is_file():
                    extra.unlink()
        if not p.exists():
            fn(p)
        paths.append(p)
    return paths


def simulate_agent_pr(db_path: Path, repo_slug: str) -> dict[str, Any]:
    """Fork a fresh branch, ingest a MediaSet note, stage an entity + citation, run checks, and open a live PR."""
    stamp = int(time.time()) % 100000
    branch_name = f"agent/auto-extract-{stamp}"
    with ontolite.open(db_path, actions=build_demo_actions()) as kb:
        types = sorted(kb.catalog.entity_types.keys())
        primary_type = types[0] if types else "Note"
        type_spec = kb.catalog.entity_types.get(primary_type)
        props: dict[str, Any] = {"summary": f"Proposed automatically by agent:ontolite-bot from doc:agent-ingest-{stamp}"}
        if type_spec is not None:
            for req_field in type_spec.required:
                if req_field not in props:
                    props[req_field] = f"AUTO-{stamp}"
        existing = kb.entities.list(limit=1).items
        with kb.branches.create(branch_name, created_by="agent:ontolite-bot") as br:
            src_id = f"doc:agent-ingest-{stamp}"
            br.media.put(
                src_id,
                text=(
                    f"Automated extraction memo ({stamp}) for {repo_slug}.\n"
                    f"Observed new signal requiring steward review before merging into main."
                ),
                mime_type="text/plain",
                title=f"Agent Extraction Memo #{stamp}",
            )
            new_ent = br.entities.create(
                f"Agent Proposed Record #{stamp}",
                primary_type,
                props=props,
                source="agent:ontolite-bot",
            )
            br.media.attach(
                new_ent.id,
                src_id,
                quote="Observed new signal requiring steward review",
                confidence=0.92,
            )
            if existing:
                br.comments.add(
                    existing[0].id,
                    f"Cross-referenced with new agent proposal from {src_id}",
                    by="agent:ontolite-bot",
                )
            pr = kb.proposals.open(
                br,
                title=f"Agent extraction #{stamp}: propose new {primary_type} with citation",
                description=f"Opened live via LedgerHub demo button from `{src_id}`.",
                author="agent:ontolite-bot",
                reviewers=["steward:maya"],
                labels=["ai-extraction", "live-demo"],
            )
        report = kb.proposals.check(pr.id)
        return {
            "proposal": plain(kb.proposals.get(pr.id)),
            "checks": plain(report),
        }
