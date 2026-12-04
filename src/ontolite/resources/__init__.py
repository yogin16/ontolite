"""Internal resource classes attached to `KB`."""

from __future__ import annotations

from ._paging import cursor_decode, cursor_encode, iterate_pages, paginate_rows
from .admin import (
    _AuditResource,
    _ContradictionResource,
    _MaintenanceResource,
    _MetaResource,
    _SchemaResource,
    _UsageResource,
)
from .entities import EntitySet, _EntityResource, _EntitySet
from .export import _ExportResource
from .insert import _InsertResource, _replace_source
from .records import _CommentResource, _DecisionResource, _PreferenceResource
from .relations import _RelationResource
from .media import LocalBlobStore, SQLiteBlobStore, _MediaResource, _TemporalMediaView
from .wiki import _TemporalWikiView, _WikiResource

__all__ = [
    "_InsertResource",
    "_replace_source",
    "_EntityResource",
    "EntitySet",
    "_EntitySet",
    "_ExportResource",
    "_RelationResource",
    "_PreferenceResource",
    "_DecisionResource",
    "_CommentResource",
    "_SchemaResource",
    "_MaintenanceResource",
    "_AuditResource",
    "_ContradictionResource",
    "_UsageResource",
    "_MetaResource",
    "_MediaResource",
    "_TemporalMediaView",
    "SQLiteBlobStore",
    "LocalBlobStore",
    "_WikiResource",
    "_TemporalWikiView",
    "cursor_encode",
    "cursor_decode",
    "paginate_rows",
    "iterate_pages",
]
