"""Offline tests for MDM / golden-record primitives:
1. Do-not-merge pairs (negative match / split locks)
2. Per-property survivorship rules & entity-field pinning
3. Bi-temporal entity revisions (as_of, known_at, versions, diff.entities_revised, v2/v3/v4 -> v5 migration)
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

import ontolite
from ontolite.models import Entity, NonDuplicate, NotFoundError, ValidationError
from ontolite.protocols import EntityCandidate, SurvivorshipDecision, SurvivorshipPolicy
from ontolite.schema import Schema, entity
from ontolite.tools import _dispatch, handle, tool_specs
from _helpers import Clock, DeterministicEmbedder, kb


class DoNotMergeTest(unittest.TestCase):
    def test_reject_allow_list_and_canonical_validation(self):
        clock = Clock("2026-11-01T00:00:00Z")
        with kb(clock=clock) as graph:
            graph.entities.create("Acme US", "Company", id="company:acme-us")
            graph.entities.create("Acme UK", "Company", id="company:acme-uk")

            with self.assertRaises(ValidationError) as self_err:
                graph.entities.reject_duplicate("company:acme-us", "Company:Acme US")
            self.assertEqual(self_err.exception.code, "invalid_pair")

            # Reversed order is canonicalized to (min, max)
            rec = graph.entities.reject_duplicate("company:acme-us", "company:acme-uk", reason="distinct legal entities")
            self.assertIsInstance(rec, NonDuplicate)
            self.assertEqual(rec.left, "company:acme-uk")
            self.assertEqual(rec.right, "company:acme-us")
            self.assertEqual(rec.reason, "distinct legal entities")
            self.assertEqual(rec.at, "2026-11-01T00:00:00Z")

            # Idempotent upsert keeps a single row
            rec2 = graph.entities.reject_duplicate("company:acme-uk", "company:acme-us", reason="verified distinct")
            self.assertEqual(rec2.reason, "verified distinct")

            page = graph.entities.rejected_duplicates()
            self.assertEqual(len(page.items), 1)
            self.assertEqual((page.items[0].left, page.items[0].right), ("company:acme-uk", "company:acme-us"))

            audits = graph.audit.list(stage="non_duplicate").items
            self.assertGreaterEqual(len(audits), 1)
            self.assertEqual(audits[0].verdict, "rejected_duplicate")

            # Removing lock works and returns False when absent
            self.assertTrue(graph.entities.allow_duplicate("company:acme-us", "company:acme-uk"))
            self.assertFalse(graph.entities.allow_duplicate("company:acme-us", "company:acme-uk"))
            self.assertEqual(graph.entities.rejected_duplicates().items, [])

    def test_duplicates_scan_candidates_merge_and_unmerge_lock(self):
        with kb() as graph:
            graph.entities.create("Active user", "Definition", id="definition:active-user")
            graph.entities.create("Active users", "Definition", id="definition:active-users")

            pairs = graph.maintenance.duplicates(type="Definition")
            self.assertEqual(len(pairs), 1)

            # Merge then unmerge automatically records a do-not-merge lock
            rec = graph.entities.merge("definition:active-user", "definition:active-users", reason="test")
            graph.entities.unmerge(rec.id)

            rejected = graph.entities.rejected_duplicates().items
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0].reason, "unmerged")

            # duplicates() now skips the rejected pair
            self.assertEqual(graph.maintenance.duplicates(type="Definition"), [])

            # candidates(..., exclude_rejected_for=...) filters out the locked partner
            cands = graph.entities.candidates(
                "Active user",
                type="Definition",
                exclude_rejected_for="definition:active-user",
            )
            self.assertNotIn("definition:active-users", [c.id for c in cands])

            # merge() without force=True raises rejected_duplicate
            with self.assertRaises(ValidationError) as blocked:
                graph.entities.merge("definition:active-user", "definition:active-users")
            self.assertEqual(blocked.exception.code, "rejected_duplicate")

            # merge(..., force=True) overrides and removes the lock
            forced = graph.entities.merge("definition:active-user", "definition:active-users", force=True)
            self.assertEqual(forced.keep, "definition:active-user")
            self.assertEqual(graph.entities.rejected_duplicates().items, [])

            # unmerge(..., prevent_rematch=False) does not add a lock
            graph.entities.unmerge(forced.id, prevent_rematch=False)
            self.assertEqual(graph.entities.rejected_duplicates().items, [])
            self.assertEqual(len(graph.maintenance.duplicates(type="Definition")), 1)

    def test_resolvers_respect_non_duplicate_locks(self):
        # 1. FuzzyResolver
        with kb(resolver="fuzzy") as graph:
            graph.entities.create("Active user", "Definition")
            graph.entities.reject_duplicate("definition:active-user", "definition:active-users", reason="distinct")
            res = graph.insert.facts({"entities": [{"type": "Definition", "name": "Active users"}]})
            self.assertEqual(res.entities[0].id, "definition:active-users")
            self.assertIsNotNone(graph.entities.get("definition:active-users"))

        # 2. EmbeddingResolver
        embedder = DeterministicEmbedder()
        with kb(embedder=embedder, resolver="embedding") as graph:
            graph.entities.create("Kubernetes Platform", "System")
            graph.entities.reject_duplicate("system:kubernetes-platform", "system:k8s-cluster", reason="different env")
            res = graph.insert.facts({"entities": [{"type": "System", "name": "K8s Cluster"}]})
            self.assertEqual(res.entities[0].id, "system:k8s-cluster")

        # 3. LLMResolver
        seen_shortlist_ids: list[list[str]] = []

        class MockResolveLLM:
            model = "mock-llm"

            def generate(self, *, system, user, output):
                payload = json.loads(user)
                seen_shortlist_ids.append([item["id"] for item in payload["existing"]])
                return {"target_id": payload["existing"][0]["id"], "confidence": 0.99, "reason": "same"}

        with kb(llm=MockResolveLLM(), resolver="llm") as graph:
            graph.entities.create("Active User Metric", "System")
            graph.entities.reject_duplicate("system:active-user-metric", "system:active-user-count")
            res = graph.insert.facts({"entities": [{"type": "System", "name": "Active User Count"}]})
            self.assertEqual(res.entities[0].id, "system:active-user-count")
            self.assertEqual(seen_shortlist_ids, [])  # blocked entity excluded before LLM call

        # 4. DefaultResolver (alias/external_id blocked when derived ID is locked against target)
        with kb(resolver="default") as graph:
            graph.entities.create("Active user", "Definition", aliases=["AU"], external_ids={"jira": "D-1"})
            graph.entities.reject_duplicate("definition:active-user", "definition:au")
            res = graph.insert.facts(
                {"entities": [{"type": "Definition", "name": "AU", "external_ids": {"jira": "D-1"}}]}
            )
            self.assertEqual(res.entities[0].id, "definition:au")

    def test_mcp_non_duplicate_tools(self):
        with kb() as graph:
            graph.entities.create("Alpha", "Term", id="term:alpha")
            graph.entities.create("Alphas", "Term", id="term:alphas")

            ro_names = {spec["name"] for spec in tool_specs(read_only=True)}
            self.assertIn("entity_rejected_duplicates", ro_names)
            self.assertNotIn("entity_reject_duplicate", ro_names)
            self.assertNotIn("entity_allow_duplicate", ro_names)

            resp = _dispatch(
                graph,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "entity_reject_duplicate",
                        "arguments": {"left": "term:alpha", "right": "term:alphas", "reason": "human split"},
                    },
                },
            )
            self.assertFalse(resp["result"].get("isError", False))
            body = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(body["left"], "term:alpha")
            self.assertEqual(body["right"], "term:alphas")

            listed = handle(graph, "entity_rejected_duplicates", {}, read_only=True)
            self.assertEqual(len(listed.items), 1)

            allowed = handle(graph, "entity_allow_duplicate", {"left": "term:alpha", "right": "term:alphas"})
            self.assertEqual(allowed, {"allowed": True})
            self.assertEqual(graph.entities.rejected_duplicates().items, [])


class PinningAndSurvivorshipTest(unittest.TestCase):
    def test_pin_unpin_blocks_upsert_update_remove_and_allows_steward_override(self):
        clock = Clock("2026-11-01T00:00:00Z")
        with kb(clock=clock) as graph:
            created = graph.entities.create(
                "Active user",
                "Definition",
                props={"text": "28-day active person_id", "owner": "growth"},
                source="governance",
            )
            self.assertEqual(created.revision, 1)
            self.assertEqual(created.pinned_props, {})

            clock.value = "2026-11-02T00:00:00Z"
            pinned = graph.entities.pin("definition:active-user", ["text", "owner"], by="maya")
            self.assertEqual(pinned.revision, 2)
            self.assertEqual(pinned.pinned_props["text"]["pinned_by"], "maya")
            self.assertEqual(pinned.pinned_props["text"]["pinned_at"], "2026-11-02T00:00:00Z")
            self.assertIn("owner", pinned.pinned_props)

            # Automated insert.facts cannot overwrite pinned property
            clock.value = "2026-11-03T00:00:00Z"
            res = graph.insert.facts(
                {
                    "entities": [
                        {
                            "id": "definition:active-user",
                            "type": "Definition",
                            "name": "Active user",
                            "props": {"text": "7-day clicker", "notes": "added"},
                        }
                    ]
                },
                metadata={"connector": "slack"},
            )
            self.assertTrue(any(w.code == "property_pinned" and w.field == "text" for w in res.warnings))
            fresh = graph.entities.get("definition:active-user")
            self.assertEqual(fresh.props["text"], "28-day active person_id")
            self.assertEqual(fresh.props["notes"], "added")

            # entities.update without override_pins cannot overwrite or remove pinned fields
            clock.value = "2026-11-04T00:00:00Z"
            blocked_upd = graph.entities.update(
                "definition:active-user",
                props={"text": "wrong text"},
                remove_properties=["owner"],
            )
            self.assertEqual(blocked_upd.props["text"], "28-day active person_id")
            self.assertEqual(blocked_upd.props["owner"], "growth")
            warn_fields = {(w.code, w.field) for w in blocked_upd.warnings}
            self.assertIn(("property_pinned", "text"), warn_fields)
            self.assertIn(("property_pinned", "owner"), warn_fields)

            audits = graph.audit.list(stage="survivorship", target_id="definition:active-user").items
            self.assertTrue(any(a.verdict == "pinned_kept" for a in audits))

            # Steward override_pins=True succeeds and preserves the pin
            clock.value = "2026-11-05T00:00:00Z"
            overridden = graph.entities.update(
                "definition:active-user",
                props={"text": "30-day verified person_id"},
                override_pins=True,
                source="governance",
            )
            self.assertEqual(overridden.props["text"], "30-day verified person_id")
            self.assertEqual(overridden.pinned_props["text"]["pinned_by"], "maya")

            # Unpinning allows normal updates again
            clock.value = "2026-11-06T00:00:00Z"
            unpinned = graph.entities.unpin("definition:active-user", "text")
            self.assertNotIn("text", unpinned.pinned_props)
            self.assertIn("owner", unpinned.pinned_props)

            clock.value = "2026-11-07T00:00:00Z"
            updated = graph.entities.update("definition:active-user", props={"text": "14-day window"})
            self.assertEqual(updated.props["text"], "14-day window")

            # MCP pin & unpin tools
            ro_names = {spec["name"] for spec in tool_specs(read_only=True)}
            self.assertNotIn("entity_pin", ro_names)
            self.assertNotIn("entity_unpin", ro_names)

            pinned_mcp = handle(
                graph,
                "entity_pin",
                {"id": "definition:active-user", "fields": ["text"], "by": "steward-bot"},
            )
            self.assertEqual(pinned_mcp.pinned_props["text"]["pinned_by"], "steward-bot")
            unpinned_mcp = handle(
                graph,
                "entity_unpin",
                {"id": "definition:active-user", "fields": ["text"]},
            )
            self.assertNotIn("text", unpinned_mcp.pinned_props)

    def test_all_builtin_survivorship_strategies_and_schema_integration(self):
        @entity(
            survivorship={
                "title": {"strategy": "source_priority", "priority": ["workday", "jira", "slack"]},
                "origin": "first_write",
                "description": "longest",
                "status": "most_recent_source_time",
                "tags": "union",
                "*": "last_write",
            }
        )
        class Employee:
            title: str
            origin: str
            description: str
            status: str

        schema = Schema.from_models([Employee])
        clock = Clock("2026-11-01T00:00:00Z")
        with kb(clock=clock, schema=schema) as graph:
            graph.insert.facts(
                {
                    "entities": [
                        {
                            "id": "employee:maya",
                            "type": "Employee",
                            "name": "Maya Lin",
                            "props": {
                                "title": "Staff Engineer",
                                "origin": "workday_import",
                                "description": "Leads the analytics platform architecture team.",
                                "status": "active",
                                "tags": ["eng", "analytics"],
                                "office": "NYC",
                            },
                            "source_times": {"workday": {"updated_at": "2026-10-20T00:00:00Z"}},
                        }
                    ]
                },
                metadata={"connector": "workday"},
            )

            # Slack writes later with lower priority, shorter description, older source_time, overlapping tags
            clock.value = "2026-11-02T00:00:00Z"
            res = graph.insert.facts(
                {
                    "entities": [
                        {
                            "id": "employee:maya",
                            "type": "Employee",
                            "name": "Maya Lin",
                            "props": {
                                "title": "Engineer",
                                "origin": "slack_profile",
                                "description": "Engineer",
                                "status": "away",
                                "tags": ["analytics", "oncall"],
                                "office": "SF",
                            },
                            "source_times": {"slack": {"updated_at": "2026-10-10T00:00:00Z"}},
                        }
                    ]
                },
                metadata={"connector": "slack"},
            )
            maya = graph.entities.get("employee:maya")
            # source_priority: workday beats slack even though slack wrote later
            self.assertEqual(maya.props["title"], "Staff Engineer")
            # first_write: kept original origin
            self.assertEqual(maya.props["origin"], "workday_import")
            # longest: kept longer description
            self.assertEqual(maya.props["description"], "Leads the analytics platform architecture team.")
            # most_recent_source_time: 2026-10-20 > 2026-10-10 kept active
            self.assertEqual(maya.props["status"], "active")
            # union: merged deduplicated list preserving order
            self.assertEqual(maya.props["tags"], ["eng", "analytics", "oncall"])
            # '*': last_write overwrote office
            self.assertEqual(maya.props["office"], "SF")

            kept_fields = {w.field for w in res.warnings if w.code == "survivorship_kept"}
            self.assertEqual(kept_fields, {"title", "origin", "description", "status"})

            audits = graph.audit.list(stage="survivorship", target_id="employee:maya").items
            self.assertTrue(any(a.verdict == "survivorship_kept" and a.meta.get("field") == "title" for a in audits))

            # Newer source time from jira updates status; workday beats jira on title; longer description wins
            clock.value = "2026-11-03T00:00:00Z"
            graph.insert.facts(
                {
                    "entities": [
                        {
                            "id": "employee:maya",
                            "type": "Employee",
                            "name": "Maya Lin",
                            "props": {
                                "title": "Principal Engineer",
                                "status": "on_leave",
                                "description": "Leads the analytics platform architecture and governance engineering team.",
                            },
                            "source_times": {"workday": {"updated_at": "2026-11-01T00:00:00Z"}},
                        }
                    ]
                },
                source="workday",
            )
            updated = graph.entities.get("employee:maya")
            self.assertEqual(updated.props["title"], "Principal Engineer")
            self.assertEqual(updated.props["status"], "on_leave")
            self.assertIn("governance engineering team", updated.props["description"])

    def test_schema_define_survivorship_and_custom_protocol(self):
        class MaxNumericPolicy:
            def resolve_prop(self, field, current_value, incoming_value, *, current_meta, incoming_meta, rule):
                if isinstance(current_value, (int, float)) and isinstance(incoming_value, (int, float)):
                    if current_value > incoming_value:
                        return SurvivorshipDecision(
                            value=current_value,
                            winner="current",
                            reason="max_numeric kept higher value",
                            strategy="max_numeric",
                        )
                return SurvivorshipDecision(
                    value=incoming_value,
                    winner="incoming",
                    reason="max_numeric accepted incoming",
                    strategy="max_numeric",
                )

        policy = MaxNumericPolicy()
        self.assertIsInstance(policy, SurvivorshipPolicy)

        with kb(survivorship=policy) as graph:
            graph.entities.create("Metric A", "Metric", props={"score": 100})
            res = graph.insert.facts(
                {"entities": [{"id": "metric:metric-a", "type": "Metric", "name": "Metric A", "props": {"score": 40}}]}
            )
            self.assertEqual(graph.entities.get("metric:metric-a").props["score"], 100)
            self.assertTrue(any(w.code == "survivorship_kept" and w.field == "score" for w in res.warnings))

            graph.insert.facts(
                {"entities": [{"id": "metric:metric-a", "type": "Metric", "name": "Metric A", "props": {"score": 250}}]}
            )
            self.assertEqual(graph.entities.get("metric:metric-a").props["score"], 250)

        # schema.define(..., survivorship=...) and invalid rule validation
        with kb() as graph:
            graph.schema.define(
                "Definition",
                props={"text": "string"},
                survivorship={"text": {"strategy": "source_priority", "priority": ["governance", "jira"]}},
            )
            graph.entities.create("ARR", "Definition", props={"text": "Gov ARR"}, source="governance")
            res = graph.insert.facts(
                {"entities": [{"id": "definition:arr", "type": "Definition", "name": "ARR", "props": {"text": "Jira ARR"}}]},
                source="jira",
            )
            self.assertEqual(graph.entities.get("definition:arr").props["text"], "Gov ARR")
            self.assertTrue(any(w.code == "survivorship_kept" for w in res.warnings))

            with self.assertRaises(ValidationError) as bad_rule:
                graph.schema.define("Bad", survivorship={"text": "magic"})
            self.assertEqual(bad_rule.exception.code, "invalid_survivorship")


class BiTemporalEntityRevisionsTest(unittest.TestCase):
    def test_versions_as_of_known_at_backdated_correction_and_diff(self):
        clock = Clock("2026-01-01T00:00:00Z")
        with kb(clock=clock) as graph:
            v1 = graph.entities.create(
                "Active user",
                "Definition",
                props={"text": "Distinct user with session in 30 days"},
                event_time="2026-01-01",
            )
            self.assertEqual(v1.revision, 1)

            # Edit on June 1, backdated to effective date Feb 1
            clock.value = "2026-06-01T00:00:00Z"
            v2 = graph.entities.update(
                "definition:active-user",
                props={"text": "Distinct user with session in 28 days"},
                event_time="2026-02-01",
            )
            self.assertEqual(v2.revision, 2)

            # versions() returns newest first with atomic bi-temporal invalidation stamps
            versions = graph.entities.versions("definition:active-user")
            self.assertEqual([v.revision for v in versions], [2, 1])
            self.assertTrue(versions[0].is_current)
            self.assertFalse(versions[1].is_current)
            self.assertEqual(versions[1].invalidated_at, "2026-02-01T00:00:00Z")
            self.assertEqual(versions[1].invalidated_known_at, "2026-06-01T00:00:00Z")

            # Current read sees v2
            self.assertEqual(graph.entities.get("definition:active-user").props["text"], "Distinct user with session in 28 days")

            # as_of Jan 15 sees v1
            jan = graph.entities.get("definition:active-user", as_of="2026-01-15")
            self.assertIsNotNone(jan)
            self.assertEqual(jan.revision, 1)
            self.assertIn("30 days", jan.props["text"])

            # as_of March 1 (now) sees the backdated v2
            mar_now = graph.entities.get("definition:active-user", as_of="2026-03-01")
            self.assertIsNotNone(mar_now)
            self.assertEqual(mar_now.revision, 2)
            self.assertIn("28 days", mar_now.props["text"])

            # as_of March 1, known_at April 1: backdated June 1 correction MUST NOT leak!
            mar_apr = graph.entities.get("definition:active-user", as_of="2026-03-01", known_at="2026-04-01")
            self.assertIsNotNone(mar_apr)
            self.assertEqual(mar_apr.revision, 1)
            self.assertIn("30 days", mar_apr.props["text"])

            # Before creation returns None
            self.assertIsNone(graph.entities.get("definition:active-user", as_of="2025-12-01"))
            self.assertIsNone(graph.entities.get("definition:active-user", known_at="2025-12-01"))

            # retrieve() honors as_of and known_at for historical entity text!
            past_ret = graph.retrieve("30 days", as_of="2026-01-15")
            self.assertIn("30 days", past_ret.context)
            self.assertNotIn("28 days", past_ret.context)

            no_leak_ret = graph.retrieve("active user", as_of="2026-03-01", known_at="2026-04-01")
            self.assertIn("30 days", no_leak_ret.context)
            self.assertNotIn("28 days", no_leak_ret.context)

            now_ret = graph.retrieve("active user")
            self.assertIn("28 days", now_ret.context)
            self.assertNotIn("30 days", now_ret.context)

            # diff.entities_revised tracks revision > 1 in the known_at window
            change = graph.diff("2026-05-01", "2026-07-01")
            self.assertEqual(change.entities_created, [])
            self.assertEqual(change.entities_revised, ["definition:active-user"])

            # MCP entity_get(as_of/known_at) and entity_versions
            ro_names = {spec["name"] for spec in tool_specs(read_only=True)}
            self.assertIn("entity_versions", ro_names)

            mcp_hist = handle(
                graph,
                "entity_get",
                {"id": "definition:active-user", "as_of": "2026-03-01", "known_at": "2026-04-01"},
                read_only=True,
            )
            self.assertIn("30 days", mcp_hist.props["text"])

            mcp_vers = handle(graph, "entity_versions", {"id": "definition:active-user"}, read_only=True)
            self.assertEqual([v.revision for v in mcp_vers], [2, 1])

            # Delete retires current revision non-destructively while removing active row
            clock.value = "2026-08-01T00:00:00Z"
            graph.entities.delete("definition:active-user")
            self.assertIsNone(graph.entities.get("definition:active-user"))
            self.assertIsNone(graph.entities.get("definition:active-user", as_of="2026-09-01"))
            self.assertEqual(graph.entities.get("definition:active-user", as_of="2026-07-01").revision, 2)
            all_vers = graph.entities.versions("definition:active-user")
            self.assertEqual(len(all_vers), 2)
            self.assertFalse(all_vers[0].is_current)
            self.assertEqual(all_vers[0].invalidated_at, "2026-08-01T00:00:00Z")
            self.assertEqual(all_vers[0].invalidated_known_at, "2026-08-01T00:00:00Z")

            with self.assertRaises(NotFoundError):
                graph.entities.versions("definition:never-existed")

    def test_v2_v4_migration_to_v5_backfills_revisions_and_adds_columns(self):
        before_threads = threading.active_count()
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "legacy_v4.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE ol_entity (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    name_fold TEXT NOT NULL,
                    domain TEXT,
                    aliases TEXT NOT NULL DEFAULT '[]',
                    props TEXT NOT NULL DEFAULT '{}',
                    external_ids TEXT NOT NULL DEFAULT '{}',
                    source_times TEXT NOT NULL DEFAULT '{}',
                    relevance REAL,
                    usage_count INTEGER NOT NULL DEFAULT 0,
                    usage_at TEXT,
                    archived_at TEXT,
                    merged_into TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (namespace, id)
                );
                CREATE TABLE ol_entity_type (
                    namespace TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT,
                    aliases TEXT NOT NULL DEFAULT '[]',
                    synonyms TEXT NOT NULL DEFAULT '[]',
                    props TEXT NOT NULL DEFAULT '{}',
                    required TEXT NOT NULL DEFAULT '[]',
                    definitions TEXT NOT NULL DEFAULT '[]',
                    parent TEXT,
                    indexed TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (namespace, name)
                );
                INSERT INTO ol_entity VALUES (
                    'default', 'definition:legacy', 'Definition', 'Legacy', 'legacy',
                    NULL, '[]', '{"text":"Old legacy text"}', '{}', '{}', NULL, 0, NULL, NULL, NULL,
                    '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z'
                );
                INSERT INTO ol_entity_type VALUES (
                    'default', 'Definition', 'Legacy type', '[]', '[]', '{"text":"string"}', '[]', '[]', NULL, '[]'
                );
                PRAGMA user_version=4;
                """
            )
            conn.commit()
            conn.close()

            clock = Clock("2026-06-01T00:00:00Z")
            with ontolite.open(path, clock=clock) as graph:
                uv = graph.db.fetchone("PRAGMA user_version")[0]
                self.assertGreaterEqual(uv, 5)

                # Backfilled rev 1 is immediately queryable
                vers = graph.entities.versions("definition:legacy")
                self.assertEqual(len(vers), 1)
                self.assertEqual(vers[0].revision, 1)
                self.assertEqual(vers[0].props["text"], "Old legacy text")
                self.assertEqual(
                    graph.entities.get("definition:legacy", as_of="2025-06-01").props["text"],
                    "Old legacy text",
                )

                # Subsequent update creates rev 2 while preserving rev 1
                graph.entities.update("definition:legacy", props={"text": "New v5 text"})
                self.assertEqual(len(graph.entities.versions("definition:legacy")), 2)
                self.assertEqual(
                    graph.entities.get("definition:legacy", as_of="2025-06-01").props["text"],
                    "Old legacy text",
                )
                self.assertEqual(
                    graph.entities.get("definition:legacy").props["text"],
                    "New v5 text",
                )
                # entities temp view exposes prop_meta
                rows = graph.sql("SELECT id, prop_meta FROM entities WHERE id = ?", ["definition:legacy"])
                self.assertEqual(len(rows), 1)
                self.assertIn("prop_meta", rows[0])

        self.assertEqual(threading.active_count(), before_threads)


if __name__ == "__main__":
    unittest.main()
