"""Caller-owned passive maintenance schedule & event hooks: `@maint.every`, `@maint.cron`, `@kb.on`, and watermarks."""

from __future__ import annotations

import ontolite
from ontolite import Event, Maintenance


class _Clock:
    def __init__(self, value: str):
        self.value = value

    def __call__(self) -> str:
        return self.value


maint = Maintenance(defaults=True)


@maint.every("7d")
def relevance_decay(kb, dry_run: bool = True):
    """Apply 30-day exponential relevance decay across active entities."""
    return kb.maintenance.decay(half_life_days=30, dry_run=dry_run)


@maint.cron("0 3 * * *")
def stale_prune(kb, dry_run: bool = True, since: str | None = None):
    """Archive low-relevance uncertified entities nightly at 03:00 UTC."""
    changes = kb.diff(since=since) if since else None
    pruned = kb.maintenance.prune(min_relevance=0.45, dry_run=dry_run)
    return {"pruned": pruned, "diff": changes}


@maint.on("conflict.*")
def log_lock_collision(_kb, event: Event) -> None:
    """React synchronously when automated writes collide with human locks."""
    print(f"Event hook fired: {event.name} on {event.target_id}")


def main() -> None:
    clock = _Clock("2026-10-01T00:00:00Z")
    with ontolite.open(":memory:", clock=clock) as kb:
        maint.attach(kb)

        # Day 1: seed entities and certify a canonical ownership link
        kb.entities.create("Legacy Metric", "Definition", id="definition:legacy-metric")
        kb.entities.create("Active user", "Definition", id="definition:active-user")
        kb.entities.create("Active users", "Definition", id="definition:active-users")
        kb.entities.create("Maya", "Person", id="person:maya")
        rel = kb.relations.create("person:maya", "OWNS", "definition:active-user")
        kb.relations.certify(rel.id, by="data-governance")

        # Day 45: external cron / K8s CronJob / Temporal invokes passive maintenance
        clock.value = "2026-11-15T04:00:00Z"
        print("Due before run:", maint.due(kb))

        preview = maint.run(kb, only_due=True, dry_run=True)
        print("Dry-run pruned plan:", preview.results["stale_prune"]["pruned"].entities)

        applied = maint.run(kb, only_due=True, dry_run=False)
        print("Applied tasks:", applied.ran)
        print("Duplicate candidates:", [(d.left, d.right, d.score) for d in applied.results["duplicates"]])
        print("Decayed count:", len(applied.results["relevance_decay"].entities))
        print("Pruned (certified protected):", applied.results["stale_prune"]["pruned"].entities)
        print("Active user still present:", kb.entities.get("definition:active-user") is not None)
        print("Due right after run:", maint.due(kb))


if __name__ == "__main__":
    main()
