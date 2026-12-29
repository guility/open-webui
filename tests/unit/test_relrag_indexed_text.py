"""Tests for displaying managed RelRAG document text in the Knowledge UI."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

BACKEND_ROOT = Path(__file__).resolve().parents[2] / 'backend'
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from open_webui.retrieval import relrag_obo  # noqa: E402
from open_webui.routers import files as files_router  # noqa: E402


@pytest.mark.asyncio
async def test_file_content_endpoint_reads_empty_managed_file_content_from_relrag(monkeypatch):
    user = SimpleNamespace(id='user-1', role='user')
    file = SimpleNamespace(
        user_id=user.id,
        path='s3://managed-bucket/blobs/content-addressed-key',
        data={},
    )
    monkeypatch.setattr(files_router.Files, 'get_file_by_id', AsyncMock(return_value=file))
    monkeypatch.setattr(files_router, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files_router, 'S3_BUCKET_NAME', 'managed-bucket')
    get_indexed_text = AsyncMock(return_value='Text extracted from the source HTML.')
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', get_indexed_text, raising=False)

    result = await files_router.get_file_data_content_by_id('file-123', user=user, db=None)

    assert result == {'content': 'Text extracted from the source HTML.'}
    get_indexed_text.assert_awaited_once_with('file-123', user)


@pytest.mark.asyncio
async def test_file_content_endpoint_keeps_local_indexed_content(monkeypatch):
    user = SimpleNamespace(id='user-1', role='user')
    file = SimpleNamespace(user_id=user.id, path='/local/file.txt', data={'content': 'Local text'})
    monkeypatch.setattr(files_router.Files, 'get_file_by_id', AsyncMock(return_value=file))
    monkeypatch.setattr(files_router, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files_router, 'S3_BUCKET_NAME', 'managed-bucket')
    get_indexed_text = AsyncMock()
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', get_indexed_text, raising=False)

    result = await files_router.get_file_data_content_by_id('file-123', user=user, db=None)

    assert result == {'content': 'Local text'}
    get_indexed_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_file_content_endpoint_reports_managed_file_still_indexing(monkeypatch):
    user = SimpleNamespace(id='user-1', role='user')
    file = SimpleNamespace(
        user_id=user.id,
        path='s3://managed-bucket/blobs/content-addressed-key',
        data={},
    )
    monkeypatch.setattr(files_router.Files, 'get_file_by_id', AsyncMock(return_value=file))
    monkeypatch.setattr(files_router, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files_router, 'S3_BUCKET_NAME', 'managed-bucket')
    get_indexed_text = AsyncMock(return_value=None)
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', get_indexed_text, raising=False)

    with pytest.raises(HTTPException) as error:
        await files_router.get_file_data_content_by_id('file-123', user=user, db=None)

    assert error.value.status_code == 409
    assert 'not finished indexing' in error.value.detail
    get_indexed_text.assert_awaited_once_with('file-123', user)


@pytest.mark.asyncio
async def test_get_relrag_indexed_text_uses_user_assertion_and_collection(monkeypatch):
    import open_webui.config as config

    monkeypatch.setattr(config, 'RELRAG_API_URL', 'https://relrag.test/api')
    monkeypatch.setattr(config, 'RELRAG_S3_COLLECTION_ID', 'collection-123')
    monkeypatch.setattr(relrag_obo, 'get_openwebui_relrag_principal', lambda user: 'oidc-subject')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda principal, **kw: 'short-lived-assertion')
    requests = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {'content': 'Parsed source content'}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, *, params, headers):
            requests.append((url, params, headers))
            return FakeResponse()

    monkeypatch.setattr(relrag_obo.httpx, 'AsyncClient', FakeClient)

    result = await relrag_obo.get_relrag_indexed_text('file/id', SimpleNamespace(role='admin'))

    assert result == 'Parsed source content'
    assert requests == [
        (
            'https://relrag.test/api/v1/external/files/file%2Fid/content',
            {'collection_id': 'collection-123'},
            {'Authorization': 'Bearer short-lived-assertion'},
        )
    ]
