"""Schema from Python models: all relation cardinalities (`N:1`, `1:N`, `M:N`, `1:1`), typed queries, and SQL views.

Follows `docs/guides/modeling-schema.md`:
- Normalize cross-references into typed `@relation` edges rather than scalar strings.
- Express cardinalities explicitly with `from_max` / `to_max` (or `link(...)` / `list[...]`).
- Materialize typed read-only SQL views via `kb.schema.create_view(...)` (never overwrite typed
  schemas with `kb.schema.approve(...)`).
"""

from __future__ import annotations

from dataclasses import dataclass

import ontolite
from ontolite import Schema, entity, link, prop, relation, source_priority


@entity(aliases=["def"])
class Definition:
    """Canonical business metric or term definition."""

    key: str = prop(index=True)
    origin: str = prop(index=True, survivorship=source_priority("steward", "learned"))
    authority: float = prop(default=0.0, index=True)
    summary: str | None = prop(default=None, survivorship="longest")


@dataclass
class Team:
    area: str | None = None


@entity()
class DomainTag:
    """Reusable domain taxonomy tag linked `M:N` to definitions."""

    key: str = prop(index=True)


@entity()
class Runbook:
    """Canonical verification runbook linked `1:1` to a definition."""

    key: str = prop(index=True)


class Person:
    # N:1 inline link (`from_max=1`, `to_max=None`): each person belongs to one team.
    team: link(Team, type="MEMBER_OF")


@relation(from_types=["Person"], to_types=["Definition"], to_max=1)
class Owns:
    """1:N: one person can own many definitions; each definition has at most one owner."""


@relation(from_types=["Definition"], to_types=["DomainTag"])
class TaggedWith:
    """M:N: one definition can carry many tags, and one tag can classify many definitions."""


@relation(from_types=["Definition"], to_types=["Runbook"], from_max=1, to_max=1)
class VerifiedBy:
    """1:1: one primary verification runbook per definition."""


def main() -> None:
    schema = Schema.from_models([Definition, Team, DomainTag, Runbook, Person, Owns, TaggedWith, VerifiedBy])
    with ontolite.open(":memory:", schema=schema, schema_mode="strict", contradiction="supersede") as kb:
        kb.entities.create(
            "Active user",
            "Definition",
            external_ids={"ledger_key": "DEF-001"},
            props={"key": "DEF-001", "origin": "modeled", "authority": 0.95, "summary": "28d active"},
        )
        kb.entities.create(
            "Retention rate",
            "Definition",
            external_ids={"ledger_key": "DEF-002"},
            props={"key": "DEF-002", "origin": "modeled", "authority": 0.85, "summary": "7d return"},
        )
        kb.entities.create(
            "Signup burst",
            "Definition",
            external_ids={"ledger_key": "DEF-003"},
            props={"key": "DEF-003", "origin": "learned", "authority": 0.35, "summary": "spike alert"},
        )
        kb.entities.create("Growth", "Team", props={"area": "acquisition"})
        kb.entities.create("Core KPI", "DomainTag", props={"key": "TAG-KPI"})
        kb.entities.create("Product Analytics", "DomainTag", props={"key": "TAG-ANALYTICS"})
        kb.entities.create("Active User SQL Audit", "Runbook", props={"key": "RBK-001"})
        kb.entities.create("Maya Lin", "Person")

        # N:1, 1:N, M:N (with edge props), and 1:1 links
        kb.relations.create("person:maya-lin", "MEMBER_OF", "team:growth")
        kb.relations.create("person:maya-lin", "OWNS", "definition:active-user")
        kb.relations.create("definition:active-user", "TAGGED_WITH", "domaintag:core-kpi", props={"primary": True})
        kb.relations.create("definition:active-user", "TAGGED_WITH", "domaintag:product-analytics")
        kb.relations.create("definition:active-user", "VERIFIED_BY", "runbook:active-user-sql-audit")

        defs = kb.entities.of("def")
        top_modeled = defs.list(where={"origin": "modeled", "authority": {">=": 0.8}}, order="-authority")
        print("Typed query (modeled, authority >= 0.8):", [item.id for item in top_modeled.items])
        print("Sum of authority:", defs.aggregate("sum", "authority"))
        tags = kb.relations.list(from_entity="definition:active-user", type="TAGGED_WITH").items
        print("M:N tags on Active user:", [r.to_entity for r in tags])

        # Materialize a namespace-scoped read-only SQL view without overwriting typed schema metadata.
        view_name = kb.schema.create_view("Definition")
        rows = kb.sql(f"SELECT key, id, name, origin, authority FROM {view_name} ORDER BY key")
        print(f"SQL view ({view_name}) rows:", rows)


if __name__ == "__main__":
    main()
