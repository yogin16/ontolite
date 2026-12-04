"""First-class versioned unstructured MediaSet & BlobStore (`kb.media`), inspired by Palantir Media Sets and Zerodha Blobasaur."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import tempfile
import urllib.parse
import zlib
from pathlib import Path
from typing import Any

from .._primitives import new_id as _new_id
from .._primitives import parse_time as _parse_time
from ..models import (
    Entity,
    InsertResult,
    MediaChunk,
    MediaItem,
    MediaRef,
    NotFoundError,
    Relation,
    ValidationError,
    dumps,
    loads,
)
from ..protocols import BlobStore, ChunkInput
from ..stages.extract import split_chunks

_TEXT_MIME_PREFIXES = ("text/",)
_TEXT_MIME_EXACT = frozenset(
    {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/javascript",
        "application/sql",
        "application/csv",
    }
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NS_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _validate_sha256(sha256: str) -> str:
    clean = str(sha256 or "").strip().lower()
    if not _SHA256_RE.match(clean):
        raise ValidationError(f"invalid sha256 digest: {sha256!r}", code="invalid_digest", field="sha256")
    return clean


def _is_text_mime(mime_type: str) -> bool:
    mt = str(mime_type or "").split(";", 1)[0].strip().lower()
    return mt.startswith(_TEXT_MIME_PREFIXES) or mt in _TEXT_MIME_EXACT


def _guess_mime(filename: str | None, uri: str | None, *, has_binary: bool, has_text: bool) -> str:
    for hint in (filename, uri):
        if hint:
            guessed, _ = mimetypes.guess_type(str(hint))
            if guessed:
                return guessed
            low = str(hint).lower()
            if low.endswith(".md") or low.endswith(".markdown"):
                return "text/markdown"
            if low.endswith(".jsonl") or low.endswith(".ndjson"):
                return "application/x-ndjson"
            if low.endswith(".yaml") or low.endswith(".yml"):
                return "application/yaml"
    if has_text and not has_binary:
        return "text/plain"
    return "application/octet-stream"


def _maybe_compress(data: bytes, *, compress: bool, level: int = 6) -> tuple[str, bytes]:
    """Compress with stdlib `zlib` only when it strictly reduces size (Blobasaur-style)."""
    if compress and len(data) >= 64:
        comp = zlib.compress(data, level)
        if len(comp) < len(data):
            return "zlib", comp
    return "identity", data


def _maybe_decompress(encoding: str, data: bytes) -> bytes:
    if encoding == "zlib":
        return zlib.decompress(data)
    return data


class SQLiteBlobStore:
    """Default pure-stdlib content-addressed compressed blob store backed by `ol_media_blob` in SQLite.

    Inspired by Zerodha's Blobasaur architecture: compresses payloads with stdlib `zlib` when beneficial,
    stores raw bytes for incompressible formats (JPEG/PNG/PDF), and deduplicates by `(namespace, sha256)`
    inside the same ACID SQLite file.
    """

    name = "sqlite"

    def __init__(self, db: Any, *, compress: bool = True, compress_level: int = 6) -> None:
        self._db = db
        self._compress = bool(compress)
        self._compress_level = int(compress_level)

    def put(self, sha256: str, data: bytes, *, namespace: str = "default", created_at: str = "") -> dict[str, Any]:
        digest = _validate_sha256(sha256)
        raw = bytes(data)
        existing = self._db.fetchone(
            "SELECT encoding, size_bytes, stored_bytes FROM ol_media_blob WHERE namespace = ? AND sha256 = ?",
            (namespace, digest),
        )
        if existing is not None:
            return {
                "storage": self.name,
                "encoding": str(existing["encoding"]),
                "size_bytes": int(existing["size_bytes"]),
                "stored_bytes": int(existing["stored_bytes"]),
                "uri": None,
                "deduplicated": True,
            }
        encoding, payload = _maybe_compress(raw, compress=self._compress, level=self._compress_level)
        self._db.execute(
            """
            INSERT OR IGNORE INTO ol_media_blob (
                namespace, sha256, encoding, size_bytes, stored_bytes, data, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (namespace, digest, encoding, len(raw), len(payload), payload, created_at),
        )
        return {
            "storage": self.name,
            "encoding": encoding,
            "size_bytes": len(raw),
            "stored_bytes": len(payload),
            "uri": None,
            "deduplicated": False,
        }

    def get(self, sha256: str, *, namespace: str = "default") -> bytes | None:
        digest = _validate_sha256(sha256)
        row = self._db.fetchone(
            "SELECT encoding, data FROM ol_media_blob WHERE namespace = ? AND sha256 = ?",
            (namespace, digest),
        )
        if row is None:
            return None
        return _maybe_decompress(str(row["encoding"]), bytes(row["data"]))

    def exists(self, sha256: str, *, namespace: str = "default") -> bool:
        digest = _validate_sha256(sha256)
        row = self._db.fetchone(
            "SELECT 1 FROM ol_media_blob WHERE namespace = ? AND sha256 = ?",
            (namespace, digest),
        )
        return row is not None

    def delete(self, sha256: str, *, namespace: str = "default") -> bool:
        digest = _validate_sha256(sha256)
        cur = self._db.execute(
            "DELETE FROM ol_media_blob WHERE namespace = ? AND sha256 = ?",
            (namespace, digest),
        )
        return bool(cur.rowcount)

    def list_keys(self, *, namespace: str = "default") -> list[str]:
        rows = self._db.fetchall(
            "SELECT sha256 FROM ol_media_blob WHERE namespace = ? ORDER BY sha256",
            (namespace,),
        )
        return [str(r["sha256"]) for r in rows]


class LocalBlobStore:
    """Pure-stdlib content-addressed sidecar directory `BlobStore` for multi-MB binary media outside SQLite WAL."""

    name = "local"

    def __init__(self, root_dir: str | os.PathLike[str], *, compress: bool = True, compress_level: int = 6) -> None:
        self._root = Path(root_dir).resolve()
        self._compress = bool(compress)
        self._compress_level = int(compress_level)

    @property
    def root(self) -> Path:
        return self._root

    def _ns_dir(self, namespace: str) -> Path:
        safe = _SAFE_NS_RE.sub("_", str(namespace or "default")).strip("_") or "default"
        return self._root / safe

    def _paths(self, sha256: str, namespace: str) -> tuple[Path, Path]:
        digest = _validate_sha256(sha256)
        shard = self._ns_dir(namespace) / digest[:2]
        return shard / f"{digest}.zlib", shard / f"{digest}.bin"

    def put(self, sha256: str, data: bytes, *, namespace: str = "default", created_at: str = "") -> dict[str, Any]:
        digest = _validate_sha256(sha256)
        raw = bytes(data)
        z_path, b_path = self._paths(digest, namespace)
        for enc, existing in (("zlib", z_path), ("identity", b_path)):
            if existing.is_file():
                return {
                    "storage": self.name,
                    "encoding": enc,
                    "size_bytes": len(raw),
                    "stored_bytes": existing.stat().st_size,
                    "uri": existing.as_uri(),
                    "deduplicated": True,
                }
        encoding, payload = _maybe_compress(raw, compress=self._compress, level=self._compress_level)
        target = z_path if encoding == "zlib" else b_path
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".ol_blob_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return {
            "storage": self.name,
            "encoding": encoding,
            "size_bytes": len(raw),
            "stored_bytes": len(payload),
            "uri": target.as_uri(),
            "deduplicated": False,
        }

    def get(self, sha256: str, *, namespace: str = "default") -> bytes | None:
        z_path, b_path = self._paths(sha256, namespace)
        if z_path.is_file():
            return zlib.decompress(z_path.read_bytes())
        if b_path.is_file():
            return b_path.read_bytes()
        return None

    def exists(self, sha256: str, *, namespace: str = "default") -> bool:
        z_path, b_path = self._paths(sha256, namespace)
        return z_path.is_file() or b_path.is_file()

    def delete(self, sha256: str, *, namespace: str = "default") -> bool:
        z_path, b_path = self._paths(sha256, namespace)
        removed = False
        for p in (z_path, b_path):
            if p.is_file():
                p.unlink()
                removed = True
        return removed

    def list_keys(self, *, namespace: str = "default") -> list[str]:
        ns_root = self._ns_dir(namespace)
        if not ns_root.exists():
            return []
        keys: set[str] = set()
        for p in ns_root.rglob("*"):
            if not p.is_file():
                continue
            stem = p.stem.lower()
            if _SHA256_RE.match(stem):
                keys.add(stem)
        return sorted(keys)


def _fts_query(raw: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", str(raw or ""))
    if not tokens:
        return ""
    return " AND ".join(f'"{tok}"' for tok in tokens[:16])


class _MediaResource:
    """First-class versioned unstructured MediaSet & provenance resource attached at `kb.media`."""

    def __init__(self, kb: Any, blob_store: BlobStore | None = None) -> None:
        self._kb = kb
        self._blob_store: BlobStore = blob_store if blob_store is not None else SQLiteBlobStore(kb.db)

    @property
    def blob_store(self) -> BlobStore:
        """Underlying pluggable `BlobStore` (`SQLiteBlobStore` by default, or `LocalBlobStore` / custom)."""
        return self._blob_store

    def _row_to_item(self, row: Any, *, chunk_count: int | None = None) -> MediaItem:
        meta_raw = loads(row["metadata"], {})
        if not isinstance(meta_raw, dict):
            meta_raw = {}
        media_meta = meta_raw.get("media") if isinstance(meta_raw.get("media"), dict) else {}
        user_meta = meta_raw.get("user") if isinstance(meta_raw.get("user"), dict) else {
            k: v for k, v in meta_raw.items() if k != "media"
        }
        source_id = str(row["source_id"])
        version_id = str(row["id"])
        text = str(row["text"] or "")
        sha256 = str(media_meta.get("sha256") or row["content_hash"] or "")
        mime_type = str(media_meta.get("mime_type") or "text/plain")
        size_bytes = int(media_meta.get("size_bytes") if media_meta.get("size_bytes") is not None else len(text.encode("utf-8")))
        stored_bytes = int(media_meta.get("stored_bytes") if media_meta.get("stored_bytes") is not None else size_bytes)
        encoding = str(media_meta.get("encoding") or "identity")
        storage = str(media_meta.get("storage") or ("text" if not media_meta else "sqlite"))
        uri = media_meta.get("uri")
        filename = media_meta.get("filename")
        title = str(media_meta.get("title") or filename or source_id)
        if chunk_count is None:
            cnt_row = self._kb.db.fetchone(
                "SELECT COUNT(*) AS n FROM ol_chunk WHERE namespace = ? AND version_id = ?",
                (self._kb.namespace, version_id),
            )
            chunk_count = int(cnt_row["n"]) if cnt_row else 0
        ref = MediaRef(
            source_id=source_id,
            version_id=version_id,
            sha256=sha256,
            mime_type=mime_type,
            size_bytes=size_bytes,
            storage=storage,
            uri=uri,
        )
        return MediaItem(
            source_id=source_id,
            version_id=version_id,
            title=title,
            mime_type=mime_type,
            sha256=sha256,
            size_bytes=size_bytes,
            stored_bytes=stored_bytes,
            encoding=encoding,
            storage=storage,
            uri=uri,
            filename=filename,
            text=text,
            metadata=user_meta,
            event_time=row["event_time"],
            created_at=str(row["created_at"]),
            replaced_at=row["replaced_at"],
            chunk_count=chunk_count,
            ref=ref,
        )

    def put(
        self,
        source_id: str,
        *,
        data: bytes | bytearray | None = None,
        text: str | None = None,
        path: str | os.PathLike[str] | None = None,
        uri: str | None = None,
        mime_type: str | None = None,
        title: str | None = None,
        filename: str | None = None,
        metadata: dict[str, Any] | None = None,
        event_time: Any = None,
        search_text: str | None = None,
        extract: bool = False,
        extraction: Any = None,
        resolver: Any = None,
        contradiction: Any = None,
        schema_mode: str | None = None,
    ) -> MediaItem:
        """Store or version an unstructured document/media item (`bytes`, `text`, local `path`, or external `uri`), chunking text into FTS5 and deduplicating binaries by SHA-256."""
        clean_id = str(source_id or "").strip()
        if not clean_id:
            raise ValidationError("source_id is required", code="missing_field", field="source_id")

        raw_bytes: bytes | None = bytes(data) if data is not None else None
        eff_filename = filename
        if path is not None:
            p = Path(path)
            if not p.is_file():
                raise NotFoundError(f"media file not found: {path}")
            if raw_bytes is None:
                raw_bytes = p.read_bytes()
            if not eff_filename:
                eff_filename = p.name

        if raw_bytes is None and text is None and not uri:
            raise ValidationError(
                "kb.media.put() requires at least one of `data`, `text`, `path`, or `uri`",
                code="missing_field",
                field="data",
            )

        eff_mime = mime_type or _guess_mime(
            eff_filename,
            uri,
            has_binary=raw_bytes is not None,
            has_text=text is not None,
        )

        # Decode text automatically for text/* or JSON/YAML/XML bytes when text wasn't explicitly provided.
        eff_text = text
        if eff_text is None and raw_bytes is not None and _is_text_mime(eff_mime):
            try:
                eff_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                eff_text = ""
        eff_text = str(eff_text or "")

        when = self._kb.now()
        eff_event_time = _parse_time(event_time, "event_time") or when

        # Compute deterministic SHA-256 over binary bytes if present, otherwise over UTF-8 text or URI.
        if raw_bytes is not None:
            sha256 = hashlib.sha256(raw_bytes).hexdigest()
            size_bytes = len(raw_bytes)
        elif eff_text:
            encoded = eff_text.encode("utf-8")
            sha256 = hashlib.sha256(encoded).hexdigest()
            size_bytes = len(encoded)
        else:
            sha256 = hashlib.sha256(str(uri).encode("utf-8")).hexdigest()
            size_bytes = 0

        # Check idempotency against current active version.
        previous = self._kb.db.fetchone(
            """
            SELECT * FROM ol_source_version
            WHERE namespace = ? AND source_id = ? AND replaced_at IS NULL
            ORDER BY created_at DESC LIMIT 1
            """,
            (self._kb.namespace, clean_id),
        )
        if previous is not None:
            prev_meta = loads(previous["metadata"], {})
            prev_media = prev_meta.get("media") if isinstance(prev_meta, dict) and isinstance(prev_meta.get("media"), dict) else {}
            if (
                str(previous["content_hash"]) == sha256
                and str(previous["text"] or "") == eff_text
                and prev_media.get("uri") == uri
                and str(prev_media.get("mime_type") or eff_mime) == eff_mime
            ):
                item = self._row_to_item(previous)
                if extract and eff_text:
                    self.extract(
                        clean_id,
                        extraction=extraction,
                        resolver=resolver,
                        contradiction=contradiction,
                        schema_mode=schema_mode,
                    )
                return item

        version_id = "version:" + hashlib.sha256(
            f"{clean_id}\n{sha256}\n{eff_text[:256]}\n{when}\n{_new_id('mv')}".encode("utf-8")
        ).hexdigest()[:20]

        chunks = split_chunks(eff_text, search_text, version_id) if eff_text.strip() else []
        eff_title = (title or eff_filename or clean_id).strip()

        with self._kb.db.transaction():
            blob_info: dict[str, Any]
            if raw_bytes is not None:
                blob_info = self._blob_store.put(
                    sha256,
                    raw_bytes,
                    namespace=self._kb.namespace,
                    created_at=when,
                )
            elif uri:
                blob_info = {
                    "storage": "external",
                    "encoding": "none",
                    "size_bytes": size_bytes,
                    "stored_bytes": 0,
                    "uri": str(uri),
                }
            else:
                blob_info = {
                    "storage": "text",
                    "encoding": "identity",
                    "size_bytes": size_bytes,
                    "stored_bytes": size_bytes,
                    "uri": None,
                }

            eff_uri = str(uri) if uri else blob_info.get("uri")
            stored_meta = {
                "media": {
                    "mime_type": eff_mime,
                    "title": eff_title,
                    "filename": eff_filename,
                    "sha256": sha256,
                    "size_bytes": int(blob_info.get("size_bytes", size_bytes)),
                    "stored_bytes": int(blob_info.get("stored_bytes", size_bytes)),
                    "encoding": str(blob_info.get("encoding", "identity")),
                    "storage": str(blob_info.get("storage", "sqlite")),
                    "uri": eff_uri,
                },
                "user": dict(metadata or {}),
            }

            self._kb.db.execute(
                "INSERT OR IGNORE INTO ol_source(namespace, source_id, created_at) VALUES (?, ?, ?)",
                (self._kb.namespace, clean_id, when),
            )
            if previous is not None:
                self._kb.db.execute(
                    "UPDATE ol_source_version SET replaced_at = ? WHERE namespace = ? AND source_id = ? AND replaced_at IS NULL",
                    (when, self._kb.namespace, clean_id),
                )
                old_chunks = self._kb.db.fetchall(
                    "SELECT id FROM ol_chunk WHERE namespace = ? AND version_id = ?",
                    (self._kb.namespace, previous["id"]),
                )
                for oc in old_chunks:
                    self._kb.db.fts_chunk(str(oc["id"]), None)

            self._kb.db.execute(
                """
                INSERT INTO ol_source_version (
                    namespace, id, source_id, text, search_text, content_hash, event_time, metadata, created_at, replaced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    self._kb.namespace,
                    version_id,
                    clean_id,
                    eff_text,
                    search_text,
                    sha256,
                    eff_event_time,
                    dumps(stored_meta),
                    when,
                ),
            )
            for chunk in chunks:
                self._kb.db.execute(
                    """
                    INSERT INTO ol_chunk (namespace, id, version_id, source_id, ordinal, text, search_text)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (self._kb.namespace, chunk.chunk_id, version_id, clean_id, chunk.ordinal, chunk.text, chunk.search_text),
                )
                self._kb.db.fts_chunk(chunk.chunk_id, f"{eff_title}\n{chunk.search_text or chunk.text}")

            self._kb._emit(
                "media.stored",
                clean_id,
                when=when,
                version_id=version_id,
                mime_type=eff_mime,
                sha256=sha256,
                size_bytes=size_bytes,
                storage=stored_meta["media"]["storage"],
                chunks=len(chunks),
            )

        row = self._kb.db.fetchone(
            "SELECT * FROM ol_source_version WHERE namespace = ? AND id = ?",
            (self._kb.namespace, version_id),
        )
        item = self._row_to_item(row, chunk_count=len(chunks))

        if extract and eff_text.strip():
            self.extract(
                clean_id,
                extraction=extraction,
                resolver=resolver,
                contradiction=contradiction,
                schema_mode=schema_mode,
            )

        return item

    def get(
        self,
        source_id: str,
        *,
        version_id: str | None = None,
        as_of: Any = None,
    ) -> MediaItem | None:
        """Fetch a `MediaItem` by `source_id` (latest active version, specific `version_id`, or historical `as_of`)."""
        clean_id = str(source_id or "").strip()
        if not clean_id:
            return None
        if version_id:
            row = self._kb.db.fetchone(
                "SELECT * FROM ol_source_version WHERE namespace = ? AND source_id = ? AND id = ?",
                (self._kb.namespace, clean_id, version_id),
            )
            return self._row_to_item(row) if row is not None else None
        if as_of is not None:
            ts = _parse_time(as_of, "as_of")
            row = self._kb.db.fetchone(
                """
                SELECT * FROM ol_source_version
                WHERE namespace = ? AND source_id = ?
                  AND COALESCE(event_time, created_at) <= ?
                  AND (replaced_at IS NULL OR replaced_at > ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (self._kb.namespace, clean_id, ts, ts),
            )
            return self._row_to_item(row) if row is not None else None
        row = self._kb.db.fetchone(
            """
            SELECT * FROM ol_source_version
            WHERE namespace = ? AND source_id = ? AND replaced_at IS NULL
            ORDER BY created_at DESC LIMIT 1
            """,
            (self._kb.namespace, clean_id),
        )
        return self._row_to_item(row) if row is not None else None

    def read_bytes(self, source_id: str, *, version_id: str | None = None, as_of: Any = None) -> bytes:
        """Read raw binary bytes for `source_id` from the `BlobStore` (or UTF-8 encoded text if text-only)."""
        item = self.get(source_id, version_id=version_id, as_of=as_of)
        if item is None:
            raise NotFoundError(f"media item {source_id!r} not found")
        if item.storage == "text":
            return item.text.encode("utf-8")
        if item.storage == "external":
            if item.uri and item.uri.startswith("file://"):
                parsed = urllib.parse.urlparse(item.uri)
                local_path = Path(urllib.parse.unquote(parsed.path))
                if not local_path.is_file():
                    raise NotFoundError(f"external local file not found: {item.uri}")
                return local_path.read_bytes()
            raise ValidationError(
                f"media item {source_id!r} is stored externally at {item.uri!r}; fetch from external URI",
                code="external_media",
                field="uri",
            )
        blob = self._blob_store.get(item.sha256, namespace=self._kb.namespace)
        if blob is not None:
            return blob
        if item.text:
            return item.text.encode("utf-8")
        raise NotFoundError(f"blob {item.sha256!r} missing from blob store for media item {source_id!r}")

    def read_text(self, source_id: str, *, version_id: str | None = None, as_of: Any = None) -> str:
        """Read indexed UTF-8 text content for `source_id`."""
        item = self.get(source_id, version_id=version_id, as_of=as_of)
        if item is None:
            raise NotFoundError(f"media item {source_id!r} not found")
        if item.text:
            return item.text
        if _is_text_mime(item.mime_type):
            return self.read_bytes(source_id, version_id=item.version_id).decode("utf-8")
        return ""

    def list(
        self,
        *,
        mime_type: str | None = None,
        prefix: str | None = None,
        include_replaced: bool = False,
        limit: int = 50,
    ) -> list[MediaItem]:
        """List media items, optionally filtered by `mime_type` (exact or prefix like `'image/'`) or `source_id` prefix."""
        where = ["namespace = ?"]
        params: list[Any] = [self._kb.namespace]
        if not include_replaced:
            where.append("replaced_at IS NULL")
        if prefix:
            where.append("source_id LIKE ?")
            params.append(f"{prefix}%")
        rows = self._kb.db.fetchall(
            f"""
            SELECT * FROM ol_source_version
            WHERE {' AND '.join(where)}
            ORDER BY created_at DESC, source_id ASC
            LIMIT ?
            """,
            (*params, max(1, int(limit)) * 4 if mime_type else max(1, int(limit))),
        )
        out: list[MediaItem] = []
        seen_src: set[str] = set()
        for row in rows:
            sid = str(row["source_id"])
            if not include_replaced and sid in seen_src:
                continue
            item = self._row_to_item(row)
            if mime_type:
                want = mime_type.strip().lower()
                got = item.mime_type.lower()
                if want.endswith("/"):
                    if not got.startswith(want):
                        continue
                elif want.endswith("/*"):
                    if not got.startswith(want[:-1]):
                        continue
                elif got != want:
                    continue
            seen_src.add(sid)
            out.append(item)
            if len(out) >= max(1, int(limit)):
                break
        return out

    def versions(self, source_id: str) -> list[MediaItem]:
        """Return all immutable versions of `source_id`, newest first."""
        rows = self._kb.db.fetchall(
            """
            SELECT * FROM ol_source_version
            WHERE namespace = ? AND source_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (self._kb.namespace, str(source_id or "").strip()),
        )
        return [self._row_to_item(r) for r in rows]

    history = versions

    def chunks(self, source_id: str, *, version_id: str | None = None, as_of: Any = None) -> list[MediaChunk]:
        """Return ordered `MediaChunk` rows for `source_id` (latest active version or specified `version_id`)."""
        item = self.get(source_id, version_id=version_id, as_of=as_of)
        if item is None:
            return []
        rows = self._kb.db.fetchall(
            """
            SELECT id, source_id, version_id, ordinal, text, search_text
            FROM ol_chunk
            WHERE namespace = ? AND version_id = ?
            ORDER BY ordinal ASC
            """,
            (self._kb.namespace, item.version_id),
        )
        return [
            MediaChunk(
                id=str(r["id"]),
                source_id=str(r["source_id"]),
                version_id=str(r["version_id"]),
                ordinal=int(r["ordinal"]),
                text=str(r["text"]),
                search_text=r["search_text"],
            )
            for r in rows
        ]

    def search(
        self,
        query: str,
        *,
        mime_type: str | None = None,
        limit: int = 20,
    ) -> list[MediaChunk]:
        """Full-text BM25 search across active `MediaItem` chunks via SQLite FTS5 (`ol_chunk_fts`)."""
        q = str(query or "").strip()
        if not q:
            return []
        fts_q = _fts_query(q)
        rows: list[Any] = []
        if fts_q:
            try:
                rows = self._kb.db.fetchall(
                    """
                    SELECT c.id, c.source_id, c.version_id, c.ordinal, c.text, c.search_text,
                           v.metadata, -bm25(ol_chunk_fts) AS score
                    FROM ol_chunk_fts f
                    JOIN ol_chunk c ON c.id = f.chunk_id AND c.namespace = f.namespace
                    JOIN ol_source_version v ON v.id = c.version_id AND v.namespace = c.namespace
                    WHERE f.namespace = ? AND v.replaced_at IS NULL AND ol_chunk_fts MATCH ?
                    ORDER BY score DESC, c.ordinal ASC
                    LIMIT ?
                    """,
                    (self._kb.namespace, fts_q, max(1, int(limit)) * 3),
                )
            except Exception:
                rows = []
        if not rows:
            like_pat = f"%{q}%"
            rows = self._kb.db.fetchall(
                """
                SELECT c.id, c.source_id, c.version_id, c.ordinal, c.text, c.search_text,
                       v.metadata, 1.0 AS score
                FROM ol_chunk c
                JOIN ol_source_version v ON v.id = c.version_id AND v.namespace = c.namespace
                WHERE c.namespace = ? AND v.replaced_at IS NULL
                  AND (c.text LIKE ? OR COALESCE(c.search_text, '') LIKE ?)
                ORDER BY c.ordinal ASC
                LIMIT ?
                """,
                (self._kb.namespace, like_pat, like_pat, max(1, int(limit)) * 3),
            )
        out: list[MediaChunk] = []
        for r in rows:
            if mime_type:
                meta_raw = loads(r["metadata"], {})
                mm = meta_raw.get("media") if isinstance(meta_raw, dict) and isinstance(meta_raw.get("media"), dict) else {}
                got = str(mm.get("mime_type") or "text/plain").lower()
                want = mime_type.strip().lower()
                if want.endswith("/"):
                    if not got.startswith(want):
                        continue
                elif want.endswith("/*"):
                    if not got.startswith(want[:-1]):
                        continue
                elif got != want:
                    continue
            out.append(
                MediaChunk(
                    id=str(r["id"]),
                    source_id=str(r["source_id"]),
                    version_id=str(r["version_id"]),
                    ordinal=int(r["ordinal"]),
                    text=str(r["text"]),
                    search_text=r["search_text"],
                    score=round(float(r["score"] or 0.0), 4),
                )
            )
            if len(out) >= max(1, int(limit)):
                break
        return out

    def attach(
        self,
        target: Entity | Relation | str,
        source_id: str,
        *,
        target_kind: str | None = None,
        version_id: str | None = None,
        chunk_id: str | None = None,
        quote: str | None = None,
        confidence: float = 1.0,
    ) -> dict[str, Any]:
        """Attach a stored `MediaItem` (and optional `chunk_id`/`quote`) as `ol_evidence` on any `Entity` or `Relation`."""
        if isinstance(target, Entity):
            eff_kind = target_kind or "entity"
            eff_target_id = target.id
        elif isinstance(target, Relation):
            eff_kind = target_kind or "relation"
            eff_target_id = target.id
        else:
            eff_target_id = str(target or "").strip()
            eff_kind = target_kind or ("relation" if eff_target_id.startswith("rel:") else "entity")
        if eff_kind not in {"entity", "relation"}:
            raise ValidationError("target_kind must be 'entity' or 'relation'", code="invalid_argument", field="target_kind")
        if not eff_target_id:
            raise ValidationError("target is required", code="missing_field", field="target")

        item = self.get(source_id, version_id=version_id)
        if item is None:
            raise NotFoundError(f"media item {source_id!r} not found")

        if chunk_id is not None:
            chk = self._kb.db.fetchone(
                "SELECT id, text FROM ol_chunk WHERE namespace = ? AND id = ? AND version_id = ?",
                (self._kb.namespace, chunk_id, item.version_id),
            )
            if chk is None:
                raise NotFoundError(f"chunk {chunk_id!r} not found on media item {source_id!r}")
            if quote is None:
                quote = str(chk["text"])[:240]

        when = self._kb.now()
        with self._kb.db.transaction():
            self._kb._add_evidence(
                kind=eff_kind,
                target_id=eff_target_id,
                source_id=item.source_id,
                version_id=item.version_id,
                chunk_id=chunk_id,
                quote=quote,
                confidence=float(confidence),
                when=when,
            )
            self._kb._emit(
                "media.attached",
                eff_target_id,
                when=when,
                target_kind=eff_kind,
                source_id=item.source_id,
                version_id=item.version_id,
                chunk_id=chunk_id,
            )
        return {
            "target_kind": eff_kind,
            "target_id": eff_target_id,
            "source_id": item.source_id,
            "version_id": item.version_id,
            "chunk_id": chunk_id,
            "quote": quote,
            "confidence": float(confidence),
        }

    def citations(self, source_id: str) -> dict[str, Any]:
        """Return all typed `entities`, `relations`, and raw `evidence` rows grounded in `source_id`."""
        clean_id = str(source_id or "").strip()
        rows = self._kb.db.fetchall(
            """
            SELECT id, target_kind, target_id, source_id, version_id, chunk_id, quote, confidence, created_at
            FROM ol_evidence
            WHERE namespace = ? AND source_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (self._kb.namespace, clean_id),
        )
        evidence = [dict(r) for r in rows]
        ent_ids = list(dict.fromkeys(str(r["target_id"]) for r in rows if r["target_kind"] == "entity"))
        rel_ids = list(dict.fromkeys(str(r["target_id"]) for r in rows if r["target_kind"] == "relation"))
        entities = [e for eid in ent_ids if (e := self._kb.entities.get(eid)) is not None]
        relations = [r for rid in rel_ids if (r := self._kb.relations.get(rid)) is not None]
        return {
            "source_id": clean_id,
            "entities": entities,
            "relations": relations,
            "evidence": evidence,
        }

    def extract(
        self,
        source_id: str,
        *,
        version_id: str | None = None,
        extraction: Any = None,
        resolver: Any = None,
        contradiction: Any = None,
        schema_mode: str | None = None,
        replace_source: bool = False,
        instructions: Any = None,
        prompts: dict[str, Any] | None = None,
        source: str | None = None,
        survivorship: Any = None,
    ) -> InsertResult:
        """Run OntoLite's 2-phase extraction pipeline over a stored `MediaItem`'s text, linking extracted facts back via `ol_evidence`."""
        item = self.get(source_id, version_id=version_id)
        if item is None:
            raise NotFoundError(f"media item {source_id!r} not found")
        if not item.text.strip():
            raise ValidationError(
                f"media item {source_id!r} has no indexed text to extract from",
                code="empty_text",
                field="text",
            )
        stored_chunks = self.chunks(item.source_id, version_id=item.version_id)
        chunk_inputs = [
            ChunkInput(chunk_id=c.id, ordinal=c.ordinal, text=c.text, search_text=c.search_text)
            for c in stored_chunks
        ]
        if not chunk_inputs:
            chunk_inputs = split_chunks(item.text, None, item.version_id)
        return self._kb.insert._extract_stored_version(
            source_id=item.source_id,
            version_id=item.version_id,
            text=item.text,
            chunks=chunk_inputs,
            event_time=item.event_time,
            metadata=item.metadata,
            extraction=extraction,
            resolver=resolver,
            contradiction=contradiction,
            schema_mode=schema_mode,
            replace_source=replace_source,
            instructions=instructions,
            prompts=prompts,
            source=source or item.source_id,
            survivorship=survivorship,
        )

    def delete(self, source_id: str) -> dict[str, Any]:
        """Non-destructively retire active version(s) of `source_id` by stamping `replaced_at` and clearing FTS index rows."""
        clean_id = str(source_id or "").strip()
        active = self._kb.db.fetchall(
            "SELECT id FROM ol_source_version WHERE namespace = ? AND source_id = ? AND replaced_at IS NULL",
            (self._kb.namespace, clean_id),
        )
        if not active:
            raise NotFoundError(f"media item {source_id!r} not found")
        when = self._kb.now()
        with self._kb.db.transaction():
            self._kb.db.execute(
                "UPDATE ol_source_version SET replaced_at = ? WHERE namespace = ? AND source_id = ? AND replaced_at IS NULL",
                (when, self._kb.namespace, clean_id),
            )
            for row in active:
                chunks = self._kb.db.fetchall(
                    "SELECT id FROM ol_chunk WHERE namespace = ? AND version_id = ?",
                    (self._kb.namespace, row["id"]),
                )
                for chk in chunks:
                    self._kb.db.fts_chunk(str(chk["id"]), None)
            self._kb._emit("media.deleted", clean_id, when=when, retired_versions=len(active))
        return {"source_id": clean_id, "retired_versions": len(active), "retired_at": when}

    def gc(self, *, dry_run: bool = True, include_replaced: bool = False) -> dict[str, Any]:
        """Passive, caller-triggered garbage collection of unreferenced blobs in the configured `BlobStore`."""
        where = "namespace = ?" if not include_replaced else "namespace = ? AND replaced_at IS NULL"
        rows = self._kb.db.fetchall(
            f"SELECT content_hash, metadata FROM ol_source_version WHERE {where}",
            (self._kb.namespace,),
        )
        referenced: set[str] = set()
        for r in rows:
            if r["content_hash"]:
                referenced.add(str(r["content_hash"]).lower())
            meta_raw = loads(r["metadata"], {})
            if isinstance(meta_raw, dict) and isinstance(meta_raw.get("media"), dict):
                sha = meta_raw["media"].get("sha256")
                if sha:
                    referenced.add(str(sha).lower())

        stored_keys = self._blob_store.list_keys(namespace=self._kb.namespace)
        orphans = [k for k in stored_keys if k.lower() not in referenced]
        deleted: list[str] = []
        if not dry_run and orphans:
            with self._kb.db.transaction():
                for key in orphans:
                    if self._blob_store.delete(key, namespace=self._kb.namespace):
                        deleted.append(key)
        return {
            "dry_run": bool(dry_run),
            "storage": getattr(self._blob_store, "name", type(self._blob_store).__name__),
            "total_blobs": len(stored_keys),
            "orphaned": orphans,
            "deleted": deleted,
        }

    def stats(self) -> dict[str, Any]:
        """Return storage & compression statistics for `kb.media` in the active namespace."""
        active_rows = self._kb.db.fetchall(
            "SELECT * FROM ol_source_version WHERE namespace = ? AND replaced_at IS NULL",
            (self._kb.namespace,),
        )
        all_ver_row = self._kb.db.fetchone(
            "SELECT COUNT(*) AS n FROM ol_source_version WHERE namespace = ?",
            (self._kb.namespace,),
        )
        chunk_row = self._kb.db.fetchone(
            "SELECT COUNT(*) AS n FROM ol_chunk WHERE namespace = ?",
            (self._kb.namespace,),
        )
        blob_row = self._kb.db.fetchone(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS raw_b, COALESCE(SUM(stored_bytes), 0) AS stored_b FROM ol_media_blob WHERE namespace = ?",
            (self._kb.namespace,),
        )
        raw_b = int(blob_row["raw_b"]) if blob_row else 0
        stored_b = int(blob_row["stored_b"]) if blob_row else 0
        ratio = round(stored_b / raw_b, 4) if raw_b > 0 else 1.0
        return {
            "storage": getattr(self._blob_store, "name", type(self._blob_store).__name__),
            "active_items": len({str(r["source_id"]) for r in active_rows}),
            "total_versions": int(all_ver_row["n"]) if all_ver_row else 0,
            "total_chunks": int(chunk_row["n"]) if chunk_row else 0,
            "sqlite_blobs": int(blob_row["n"]) if blob_row else 0,
            "sqlite_raw_bytes": raw_b,
            "sqlite_stored_bytes": stored_b,
            "compression_ratio": ratio,
        }


def _readonly_media_error(op: str) -> ValidationError:
    return ValidationError(
        f"cannot call 'media.{op}' on a read-only temporal view (`kb.at(...)`)",
        code="read_only",
        field="media",
    )


class _TemporalMediaView:
    """Read-only bi-temporal projection of `kb.media` attached at `kb.at(as_of=...).media`."""

    def __init__(self, kb: Any, *, as_of: Any = None, known_at: Any = None) -> None:
        self._kb = kb
        self._as_of = as_of
        self._known_at = known_at

    def get(self, source_id: str, *, version_id: str | None = None) -> MediaItem | None:
        """Read a historical `MediaItem` visible at `kb.at(as_of=...)`."""
        return self._kb.media.get(source_id, version_id=version_id, as_of=self._as_of)

    def read_bytes(self, source_id: str, *, version_id: str | None = None) -> bytes:
        """Read raw bytes for a historical `MediaItem` visible at `kb.at(as_of=...)`."""
        return self._kb.media.read_bytes(source_id, version_id=version_id, as_of=self._as_of)

    def read_text(self, source_id: str, *, version_id: str | None = None) -> str:
        """Read indexed text for a historical `MediaItem` visible at `kb.at(as_of=...)`."""
        return self._kb.media.read_text(source_id, version_id=version_id, as_of=self._as_of)

    def chunks(self, source_id: str, *, version_id: str | None = None) -> list[MediaChunk]:
        """Return ordered chunks for a historical `MediaItem` visible at `kb.at(as_of=...)`."""
        return self._kb.media.chunks(source_id, version_id=version_id, as_of=self._as_of)

    def versions(self, source_id: str) -> list[MediaItem]:
        """Return all versions of `source_id`."""
        return self._kb.media.versions(source_id)

    history = versions

    def citations(self, source_id: str) -> dict[str, Any]:
        """Return all entities, relations, and evidence rows grounded in `source_id`."""
        return self._kb.media.citations(source_id)

    def put(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_media_error("put")

    def attach(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_media_error("attach")

    def extract(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_media_error("extract")

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_media_error("delete")

    def gc(self, *args: Any, **kwargs: Any) -> Any:
        """Blocked on read-only temporal views."""
        raise _readonly_media_error("gc")


__all__ = ["LocalBlobStore", "SQLiteBlobStore", "_MediaResource", "_TemporalMediaView"]
