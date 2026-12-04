"""Tests for Palantir-style `kb.media` MediaSet & Blobasaur-inspired `BlobStore` (`SQLiteBlobStore`, `LocalBlobStore`, custom)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass
from typing import Any

import ontolite
from ontolite import (
    BlobStore,
    LocalBlobStore,
    MediaChunk,
    MediaItem,
    MediaRef,
    OntoliteError,
    Schema,
    SQLiteBlobStore,
    ValidationError,
    entity,
    indexed,
)
from ontolite.cli import main as cli_main
from ontolite.tools import handle as mcp_handle
from tests._helpers import Clock


class _InMemoryCustomBlobStore:
    """Custom `BlobStore` implementation (simulating S3 / GCS / Zerodha Blobasaur over Redis)."""

    name = "custom_memory"

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], bytes] = {}

    def put(self, sha256: str, data: bytes, *, namespace: str = "default", created_at: str = "") -> dict[str, Any]:
        key = (namespace, sha256)
        dedup = key in self.store
        self.store[key] = bytes(data)
        return {
            "storage": self.name,
            "encoding": "identity",
            "size_bytes": len(data),
            "stored_bytes": len(data),
            "uri": f"blobasaur://{namespace}/{sha256}",
            "deduplicated": dedup,
        }

    def get(self, sha256: str, *, namespace: str = "default") -> bytes | None:
        return self.store.get((namespace, sha256))

    def exists(self, sha256: str, *, namespace: str = "default") -> bool:
        return (namespace, sha256) in self.store

    def delete(self, sha256: str, *, namespace: str = "default") -> bool:
        return self.store.pop((namespace, sha256), None) is not None

    def list_keys(self, *, namespace: str = "default") -> list[str]:
        return sorted(sha for ns, sha in self.store if ns == namespace)


class TestMediaSetAndBlobStore(unittest.TestCase):
    def test_sqlite_blob_compression_dedup_versioning_bitemporal_and_gc(self) -> None:
        clock = Clock("2026-07-01T00:00:00Z")
        with ontolite.open(":memory:", clock=clock) as kb:
            self.assertIsInstance(kb.media.blob_store, SQLiteBlobStore)
            self.assertIsInstance(kb.media.blob_store, BlobStore)

            # 1) Compressible payload (Blobasaur-style zlib compression saves >70% space)
            payload_v1 = ("Master Services Agreement — Indemnity cap is 2x annual fees. " * 40).encode("utf-8")
            m1 = kb.media.put(
                "doc:msa-acme",
                data=payload_v1,
                mime_type="application/pdf",
                filename="acme-msa-v1.pdf",
                title="Acme MSA v1",
                text="Master Services Agreement for Acme Corp. Indemnity cap is 2x annual fees.",
                metadata={"deal": "ACME-2026"},
                event_time="2026-07-01T00:00:00Z",
            )
            self.assertIsInstance(m1, MediaItem)
            self.assertIsInstance(m1.ref, MediaRef)
            self.assertEqual(m1.storage, "sqlite")
            self.assertEqual(m1.encoding, "zlib")
            self.assertLess(m1.stored_bytes, m1.size_bytes)
            self.assertEqual(kb.media.read_bytes("doc:msa-acme"), payload_v1)

            # 2) Content-addressed deduplication: identical bytes under another source_id share 1 blob row!
            m_dup = kb.media.put("doc:msa-acme-copy", data=payload_v1, mime_type="application/pdf")
            self.assertEqual(m_dup.sha256, m1.sha256)
            stats = kb.media.stats()
            self.assertEqual(stats["sqlite_blobs"], 1)
            self.assertLess(stats["compression_ratio"], 0.3)

            # 3) Incompressible random bytes automatically store as `identity` (zero bloat)
            incompressible = os.urandom(512)
            m_rand = kb.media.put("img:scan-01", data=incompressible, mime_type="image/png")
            self.assertEqual(m_rand.encoding, "identity")
            self.assertEqual(m_rand.stored_bytes, 512)
            self.assertEqual(kb.media.read_bytes("img:scan-01"), incompressible)

            # 4) Non-destructive versioning + bi-temporal `kb.at(as_of=...).media`
            clock.value = "2026-07-15T00:00:00Z"
            payload_v2 = ("Master Services Agreement — Indemnity cap raised to 3x annual fees. " * 40).encode("utf-8")
            m2 = kb.media.put(
                "doc:msa-acme",
                data=payload_v2,
                mime_type="application/pdf",
                title="Acme MSA v2",
                text="Master Services Agreement for Acme Corp. Indemnity cap raised to 3x annual fees.",
                event_time="2026-07-15T00:00:00Z",
            )
            self.assertNotEqual(m2.version_id, m1.version_id)
            vers = kb.media.versions("doc:msa-acme")
            self.assertEqual(len(vers), 2)
            self.assertIsNone(vers[0].replaced_at)
            self.assertIsNotNone(vers[1].replaced_at)

            # Bi-temporal view sees v1 on July 5, v2 today, and blocks writes!
            past = kb.at(as_of="2026-07-05T00:00:00Z")
            past_item = past.media.get("doc:msa-acme")
            assert past_item is not None
            self.assertEqual(past_item.version_id, m1.version_id)
            self.assertEqual(past.media.read_bytes("doc:msa-acme"), payload_v1)
            with self.assertRaises(ValidationError):
                past.media.put("doc:blocked", text="nope")

            # 5) Delete & passive GC
            kb.media.delete("img:scan-01")
            self.assertIsNone(kb.media.get("img:scan-01"))
            # Default GC preserves blobs referenced by historical versions
            gc_hist = kb.media.gc(dry_run=True, include_replaced=False)
            self.assertEqual(gc_hist["orphaned"], [])
            # GC with include_replaced=True flags the retired scan-01 blob (v1 is still referenced by msa-acme-copy!)
            gc_dry = kb.media.gc(dry_run=True, include_replaced=True)
            self.assertEqual(gc_dry["orphaned"], [m_rand.sha256])
            self.assertEqual(gc_dry["deleted"], [])
            gc_apply = kb.media.gc(dry_run=False, include_replaced=True)
            self.assertEqual(gc_apply["deleted"], [m_rand.sha256])
            self.assertFalse(kb.media.blob_store.exists(m_rand.sha256))

    def test_local_sidecar_blob_store_external_uri_and_custom_blob_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "ledger.db")
            media_dir = os.path.join(tmpdir, "media_blobs")
            sample_file = os.path.join(tmpdir, "policy.md")
            with open(sample_file, "w", encoding="utf-8") as fh:
                fh.write("# Security Policy\n\nAll production SSH access requires hardware MFA.\n")

            # 1) LocalBlobStore sidecar keeps binary bytes out of SQLite while SQLite holds chunks/FTS/metadata
            sidecar = LocalBlobStore(media_dir)
            self.assertIsInstance(sidecar, BlobStore)
            with ontolite.open(db_path, blob_store=sidecar) as kb:
                item = kb.media.put("doc:sec-policy", path=sample_file)
                self.assertEqual(item.storage, "local")
                self.assertEqual(item.mime_type, "text/markdown")
                self.assertIn("hardware MFA", item.text)
                self.assertTrue(item.uri and item.uri.startswith("file://"))
                # SQLite blob table has 0 rows; sidecar has 1 blob!
                self.assertEqual(kb.media.stats()["sqlite_blobs"], 0)
                self.assertEqual(len(sidecar.list_keys()), 1)
                self.assertIn(b"hardware MFA", kb.media.read_bytes("doc:sec-policy"))

                # 2) External S3 URI stores zero local bytes while indexing extracted OCR text
                ext = kb.media.put(
                    "doc:s3-audit",
                    uri="s3://audit-bucket/2026/soc2-report.pdf",
                    mime_type="application/pdf",
                    text="SOC2 Type II unqualified opinion with zero exceptions.",
                )
                self.assertEqual(ext.storage, "external")
                self.assertEqual(ext.stored_bytes, 0)
                with self.assertRaises(ValidationError):
                    kb.media.read_bytes("doc:s3-audit")
                hits = kb.media.search("unqualified opinion")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0].source_id, "doc:s3-audit")

            # 3) Custom BlobStore (e.g. Blobasaur / S3 adapter)
            custom = _InMemoryCustomBlobStore()
            self.assertIsInstance(custom, BlobStore)
            with ontolite.open(":memory:", blob_store=custom) as kb:
                c_item = kb.media.put("blob:layout-42", data=b'{"widgets":["chart","depth"]}', mime_type="application/json")
                self.assertEqual(c_item.storage, "custom_memory")
                self.assertTrue(c_item.uri and c_item.uri.startswith("blobasaur://default/"))
                self.assertEqual(kb.media.read_bytes("blob:layout-42"), b'{"widgets":["chart","depth"]}')
                self.assertIn('"widgets"', kb.media.read_text("blob:layout-42"))

    def test_palantir_ontology_attachment_fts_search_and_extraction_lineage(self) -> None:
        @entity()
        class Contract:
            name: str
            key: indexed(str)
            status: str = "active"
            media_ref: MediaRef | None = None

        @entity()
        class Person:
            role: str = ""

        @entity()
        class Company:
            tier: str = "enterprise"

        schema = Schema.from_models([Contract, Person, Company])
        by_name = {item["name"]: item for item in schema.entities}
        self.assertEqual(by_name["Contract"]["props"]["media_ref"], "media_ref")
        with ontolite.open(":memory:", schema=schema) as kb:
            doc = kb.media.put(
                "doc:acme-msa",
                text=(
                    "Alice works at Acme Corp.\n\n"
                    "Section 9: Liability cap is 24 months of recurring subscription fees."
                ),
                mime_type="text/plain",
                title="Acme Corp MSA",
            )
            chunks = kb.media.chunks("doc:acme-msa")
            self.assertGreaterEqual(len(chunks), 1)
            self.assertIsInstance(chunks[0], MediaChunk)

            # Store first-class MediaRef on typed Ontology entity AND attach chunk as ol_evidence
            assert doc.ref is not None
            contract = kb.entities.create(
                Contract(name="Acme MSA 2026", key="MSA-ACME-01", status="signed", media_ref=doc.ref),
            )
            self.assertEqual(contract.props["media_ref"]["source_id"], "doc:acme-msa")
            att = kb.media.attach(contract, "doc:acme-msa", chunk_id=chunks[0].id, confidence=0.98)
            self.assertEqual(att["target_id"], contract.id)
            self.assertEqual(att["source_id"], "doc:acme-msa")

            # FTS5 search over chunks finds exact clause
            hits = kb.media.search("Liability recurring")
            self.assertGreaterEqual(len(hits), 1)
            self.assertEqual(hits[0].source_id, "doc:acme-msa")

            # Run extraction pipeline directly over stored MediaItem -> creates typed facts + ol_evidence!
            extracted = kb.media.extract("doc:acme-msa", extraction="regex", schema_mode="warn")
            self.assertGreaterEqual(len(extracted.entities), 1)

            cites = kb.media.citations("doc:acme-msa")
            ent_ids = {e.id for e in cites["entities"]}
            self.assertIn(contract.id, ent_ids)
            self.assertGreaterEqual(len(cites["evidence"]), 1)

            # MCP media_* tools work and honor read_only=True
            listed = mcp_handle(kb, "media_list", {"mime_type": "text/*"}, read_only=True)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0].source_id, "doc:acme-msa")
            found_chunks = mcp_handle(kb, "media_search", {"query": "Liability"}, read_only=True)
            self.assertGreaterEqual(len(found_chunks), 1)
            with self.assertRaises(OntoliteError):
                mcp_handle(kb, "media_delete", {"source_id": "doc:acme-msa"}, read_only=True)

    def test_cli_media_commands_and_v5_to_v6_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "cli_media.db")
            note_file = os.path.join(tmpdir, "brief.txt")
            with open(note_file, "w", encoding="utf-8") as fh:
                fh.write("Q4 launch readiness checklist for Osaka rollout.\n")

            def run_cli(argv: list[str]) -> Any:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(argv)
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            put_out = run_cli(["media", "put", db_path, "doc:osaka-brief", "--file", note_file, "--title", "Osaka Brief"])
            self.assertEqual(put_out["source_id"], "doc:osaka-brief")
            self.assertEqual(put_out["storage"], "sqlite")

            list_out = run_cli(["media", "list", db_path, "--prefix", "doc:"])
            self.assertEqual(len(list_out), 1)

            search_out = run_cli(["media", "search", db_path, "Osaka rollout"])
            self.assertEqual(len(search_out), 1)
            self.assertEqual(search_out[0]["source_id"], "doc:osaka-brief")

            stats_out = run_cli(["media", "stats", db_path])
            self.assertEqual(stats_out["active_items"], 1)
            self.assertEqual(stats_out["sqlite_blobs"], 1)

            gc_out = run_cli(["media", "gc", db_path])
            self.assertTrue(gc_out["dry_run"])
            self.assertEqual(gc_out["orphaned"], [])

            # Verify seamless v5 -> v6 upgrade preserves existing DB & creates ol_media_blob
            v5_path = os.path.join(tmpdir, "legacy_v5.db")
            with ontolite.open(v5_path) as kb:
                legacy = kb.entities.create("Legacy Corp", "Company")
            conn = sqlite3.connect(v5_path)
            conn.execute("DROP TABLE ol_media_blob")
            conn.execute("PRAGMA user_version=5")
            conn.commit()
            conn.close()

            with ontolite.open(v5_path) as upgraded:
                self.assertEqual(upgraded.db.fetchone("PRAGMA user_version")[0], 6)
                self.assertIsNotNone(upgraded.entities.get(legacy.id))
                upgraded.media.put("doc:post-upgrade", data=b"hello v6" * 30, mime_type="text/plain")
                self.assertEqual(upgraded.media.read_bytes("doc:post-upgrade"), b"hello v6" * 30)


if __name__ == "__main__":
    unittest.main()
