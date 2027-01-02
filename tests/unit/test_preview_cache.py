"""Exercise the actual file routes, including FastAPI's conditional request headers."""

import os
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault('WEBUI_SECRET_KEY', secrets.token_hex(32))

from open_webui.retrieval import relrag_obo
from open_webui.routers import files

pytestmark = pytest.mark.unit


@pytest.fixture
def preview(monkeypatch, tmp_path):
    user = SimpleNamespace(id='reader', role='user')
    doc = SimpleNamespace(id='d', filename='book.doc', path='s3://bucket/blobs/' + 'a' * 64, meta={}, user_id='owner')
    path = tmp_path / doc.filename
    path.write_bytes(b'first')
    storage = Mock(return_value=str(path))
    access = AsyncMock(return_value=True)
    rendition = AsyncMock(return_value=b'converted')
    status = AsyncMock(return_value={'status': 'ready'})

    async def remote(file_id, actor, view):
        return await (status if view == 'status' else rendition)(file_id, actor, view)

    monkeypatch.setattr(files.Files, 'get_file_by_id', AsyncMock(return_value=doc))
    monkeypatch.setattr(files, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(files, 'has_access_to_file', access)
    monkeypatch.setattr(files.Storage, 'get_file', storage)
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', remote)
    app = FastAPI()
    app.include_router(files.router)
    app.dependency_overrides[files.get_verified_user] = lambda: user
    app.dependency_overrides[files.get_async_session] = lambda: None
    with TestClient(app) as client:
        yield SimpleNamespace(
            get=client.get,
            head=client.head,
            status=status,
            doc=doc,
            path=path,
            storage=storage,
            access=access,
            rendition=rendition,
            user=user,
        )


@pytest.mark.parametrize('url', ['/d/content?preview=true', '/d/relrag/preview'])
def test_reopen_validates_access_and_version_before_reusing_bytes(preview, url):
    first = preview.get(url)
    assert first.status_code == 200
    headers = {'If-None-Match': first.headers['etag']}
    again = preview.get(url, headers=headers)
    assert (again.status_code, again.content) == (304, b'')
    assert again.headers['etag'] == first.headers['etag']
    assert 'no-store' in again.headers['cache-control']
    if 'content' in url:
        preview.storage.assert_called_once_with(preview.doc.path)
    else:
        assert preview.rendition.await_count == 2  # Recheck RelRAG authorization and conversion.
    preview.access.return_value = False
    assert preview.get(url, headers=headers).status_code == 404
    preview.access.return_value = True
    preview.user.id = 'another-reader'
    assert preview.get(url, headers=headers).status_code == 200
    preview.user.id = 'reader'
    if 'content' in url:
        preview.doc.path = 's3://bucket/blobs/' + 'b' * 64
        preview.path.write_bytes(b'next')
    else:
        preview.rendition.return_value = None
        assert preview.get(url, headers=headers).status_code == 409
        preview.rendition.return_value = b'next'
    changed = preview.get(url, headers=headers)
    assert (changed.status_code, changed.content) == (200, b'next')
    assert changed.headers['etag'] != first.headers['etag']


@pytest.mark.parametrize(
    'url', ['/d/content?preview=true', '/d/content?attachment=true', '/d/content/file.doc', '/d/content/html']
)
def test_revoked_remote_grant_blocks_bytes_and_cached_original(preview, monkeypatch, url):
    monkeypatch.setattr(files.Users, 'get_user_by_id', AsyncMock(return_value=SimpleNamespace(role='admin')))
    etag = preview.get('/d/content?preview=true').headers['etag']
    preview.storage.reset_mock()
    preview.status.return_value = None
    assert preview.get(url, headers={'If-None-Match': etag}).status_code == 404
    assert preview.head('/d/citation-access').status_code == 404
    preview.storage.assert_not_called()


def test_managed_admin_does_not_bypass_disabled_acl(preview, monkeypatch):
    monkeypatch.setattr(files, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    preview.user.role = 'admin'
    preview.access.return_value = False
    assert preview.get('/d/content').status_code == 404
    assert preview.head('/d/citation-access').status_code == 404
    preview.status.assert_not_awaited()
    preview.storage.assert_not_called()


def test_partial_s3_copy_cannot_be_cached(preview):
    preview.doc.meta['size'] = 10
    response = preview.get('/d/content?preview=true')
    assert response.status_code == 503
    assert 'etag' not in response.headers


@pytest.mark.parametrize('remote', [False, True])
def test_native_files_check_real_content_and_download_bypasses_preview(preview, remote):
    preview.doc.path = 's3://bucket/uploads/old' if remote else str(preview.path)
    url = '/d/content?preview=true'
    first = preview.get(url)
    headers = {'If-None-Match': first.headers['etag']}
    if remote:
        preview.path.write_bytes(b'first')
    assert preview.get(url, headers=headers).status_code == 304
    assert preview.get('/d/content?attachment=true', headers=headers).content == b'first'
    assert preview.get('/d/content', headers=headers).content == b'first'
    preview.path.write_bytes(b'other')
    assert preview.get(url, headers=headers).content == b'other'
    preview.path.unlink()
    assert preview.get(url, headers=headers).status_code == 404


@pytest.mark.parametrize('query', ['', '?preview=true', '?attachment=true'])
def test_generated_html_uses_binary_transport_for_card_and_download(preview, query):
    preview.doc.filename = 'report.html'
    preview.doc.meta = {'content_type': 'text/html', 'data': {'purpose': 'generated'}}
    original = '<!doctype html><body>Пример</body>'.encode()
    preview.path.write_bytes(original)
    response = preview.get('/d/content' + query)
    assert response.status_code == 200
    assert response.headers['content-type'] == 'application/octet-stream'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert response.headers['content-disposition'] == "attachment; filename*=UTF-8''report.html"
    assert response.content == original
    assert preview.doc.meta['content_type'] == 'text/html'
    preview.access.return_value = False
    assert preview.get('/d/content' + query).status_code == 404


def test_ordinary_html_upload_keeps_its_media_type(preview):
    preview.doc.filename = 'report.html'
    preview.doc.meta = {'content_type': 'text/html', 'data': {'purpose': 'chat'}}
    response = preview.get('/d/content')
    assert response.status_code == 200
    assert response.headers['content-type'].split(';')[0] == 'text/html'
