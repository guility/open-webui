"""Helpers for recognizing the configured RelRAG managed knowledge source."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, StrictBool


# Keep on Open WebUI upgrades. The Documents selector and both search
# transports read the same settings from the external connection.
class RelRAGSearchOptions(BaseModel):
    retrieval_mode: Literal['hybrid', 'vector', 'fts', 'trigram'] = 'hybrid'
    use_query_instruction: StrictBool = True
    ef_search: int | None = Field(default=None, strict=True, ge=40, le=1000)

    def search_payload(self) -> dict:
        # Null resets the connection to auto. RelRAG expects the key to be absent in auto mode.
        return self.model_dump(
            exclude_none=True, exclude={'ef_search'} if self.retrieval_mode in ('fts', 'trigram') else set()
        )


def is_relrag_blob(file, bucket: str | None) -> bool:
    path = getattr(file, 'path', None)
    return bool(
        bucket and isinstance(path, str) and path.startswith((f's3://{bucket}/blobs/', f's3://{bucket}/uploads/'))
    )


def is_relrag_file(file, bucket: str | None) -> bool:
    if not is_relrag_blob(file, bucket):
        return False
    meta = getattr(file, 'meta', None) or {}
    if isinstance(meta, BaseModel):
        meta = meta.model_dump()
    if 'relrag_managed' in meta:
        return meta['relrag_managed'] is True
    # A user-configured S3 prefix alone is not an ownership marker.
    return bool(re.fullmatch(r'[a-f0-9]{64}', file.path.removeprefix(f's3://{bucket}/blobs/')))


def is_relrag_connection(connection: dict, provider: str | None = None) -> bool:
    """Never delegate identity to a user-supplied endpoint or another path on the same host."""
    from open_webui.config import RELRAG_API_URL, get_relrag_litellm_url

    provider = provider or (connection.get('provider') or '').lower()
    endpoint = (connection.get('endpoint') or '').rstrip('/')
    if not endpoint or not connection.get('enabled', True):
        return False
    if provider == 'litellm':
        return endpoint == get_relrag_litellm_url() and bool((connection.get('auth_config') or {}).get('api_key'))
    return provider == 'relrag' and endpoint == RELRAG_API_URL.rstrip('/')


def is_relrag_collection(meta: dict | None, collection_id: str | None) -> bool:
    """A shared collection must be scoped on reads, regardless of write capabilities."""
    external = (meta or {}).get('external') or {}
    source = external.get('source') or {}
    return bool(
        collection_id
        and source.get('name') == collection_id
        and (external.get('provider') or '').lower() in ('relrag', 'litellm')
    )


def is_relrag_managed_metadata(
    meta: dict | None,
    *,
    enabled: bool,
    collection_id: str | None,
) -> bool:
    """Return whether metadata points at this deployment's writable RelRAG collection."""
    if not enabled or not collection_id:
        return False

    meta = meta or {}
    external = meta.get('external') or {}
    # Keep on upgrade. Both trusted transports use the same S3 collection.
    return bool(
        meta.get('source') == 'external'
        and (external.get('source') or {}).get('type', 'collection') == 'collection'
        and not external.get('test_only')
        and is_relrag_collection(meta, collection_id)
    )


def normalize_relrag_managed_metadata(
    meta: dict | None,
    *,
    enabled: bool,
    collection_id: str | None,
) -> dict | None:
    """Expose managed capabilities for old matching records without changing other sources."""
    if not is_relrag_managed_metadata(meta, enabled=enabled, collection_id=collection_id):
        return meta

    normalized = dict(meta or {})
    external = dict(normalized.get('external') or {})
    capabilities = dict(external.get('capabilities') or {})
    capabilities.update({'retrieve': True, 'manage_files': True})
    external.update({'managed_storage': 'relrag_s3', 'capabilities': capabilities})
    normalized.update({'source': 'external', 'read_only': False, 'external': external})
    return normalized
