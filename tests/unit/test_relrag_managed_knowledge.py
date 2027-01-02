"""Regression tests for writable RelRAG knowledge source metadata."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2] / 'backend'
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from open_webui.retrieval.relrag_managed import (  # noqa: E402
    is_relrag_managed_metadata,
    normalize_relrag_managed_metadata,
)

pytestmark = pytest.mark.unit


def _external_meta(collection_id: str = 'relrag-index') -> dict:
    return {
        'source': 'external',
        'read_only': True,
        'external': {
            'connection_id': 'connection-1',
            'provider': 'LiteLLM',
            'source': {'type': 'collection', 'name': collection_id, 'config': {}},
            'capabilities': {'retrieve': True},
        },
    }


def test_matching_configured_litellm_source_is_managed():
    meta = _external_meta()

    normalized = normalize_relrag_managed_metadata(meta, enabled=True, collection_id='relrag-index')

    assert is_relrag_managed_metadata(meta, enabled=True, collection_id='relrag-index')
    assert normalized is not meta
    assert normalized['read_only'] is False
    assert normalized['external']['managed_storage'] == 'relrag_s3'
    assert normalized['external']['capabilities'] == {'retrieve': True, 'manage_files': True}
    assert normalized['external']['connection_id'] == 'connection-1'


@pytest.mark.parametrize(
    ('meta', 'enabled', 'collection_id'),
    [
        (_external_meta('other-index'), True, 'relrag-index'),
        (_external_meta(), False, 'relrag-index'),
        (_external_meta(), True, None),
        ({'source': 'local'}, True, 'relrag-index'),
    ],
)
def test_unmatched_or_disabled_source_stays_read_only(meta, enabled, collection_id):
    assert not is_relrag_managed_metadata(meta, enabled=enabled, collection_id=collection_id)
    assert normalize_relrag_managed_metadata(meta, enabled=enabled, collection_id=collection_id) is meta
