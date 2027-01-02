"""Local chat attachments must survive the switch to RelRAG-managed S3."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from open_webui.routers import files
from open_webui.storage import provider

pytestmark = pytest.mark.unit


@pytest.fixture
def storage(tmp_path, monkeypatch):
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    monkeypatch.setattr(provider, 'UPLOAD_DIR', uploads)
    store = provider.S3StorageProvider.__new__(provider.S3StorageProvider)
    store.bucket_name = 'bucket'
    store.relrag_managed = True
    store.s3_client = Mock()
    return store


@pytest.mark.asyncio
async def test_local_attachment_download_and_delete_after_cutover(storage, monkeypatch):
    path = provider.UPLOAD_DIR / 'старый.pdf'
    path.write_bytes(b'original')
    record = SimpleNamespace(
        id='file', user_id='owner', filename=path.name, path=str(path), meta={}, data={'content': 'indexed'}
    )
    user = SimpleNamespace(id='other', role='user')
    monkeypatch.setattr(files, 'Storage', storage)
    monkeypatch.setattr(files, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files, 'S3_BUCKET_NAME', storage.bucket_name)
    monkeypatch.setattr(files.Files, 'get_file_by_id', AsyncMock(return_value=record))
    monkeypatch.setattr(files.Files, 'delete_file_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(files.Knowledges, 'get_knowledges_by_file_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(files, 'has_access_to_file', AsyncMock(return_value=False))
    monkeypatch.setattr(files, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock())
    monkeypatch.setattr(files, 'publish_event', AsyncMock())
    app = FastAPI()
    app.include_router(files.router)
    app.dependency_overrides[files.get_verified_user] = lambda: user
    app.dependency_overrides[files.get_async_session] = lambda: None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.get('/file/content')).status_code == 404
        assert (await client.delete('/file')).status_code == 404
        files.Files.delete_file_by_id.assert_not_awaited()
        user.id = record.user_id
        response = await client.get('/file/content')
        assert response.status_code == 200 and response.content == b'original'
        assert (await client.get('/file/content/document.pdf')).content == b'original'
        assert (await client.delete('/file')).status_code == 200
        assert not path.exists()
        files.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_awaited_once_with(collection_name='file-file')
        # A second legacy record may still point at a vanished file.
        assert (await client.get('/file/content')).status_code == 404
        assert (await client.get('/file/content/document.pdf')).content == b'indexed'
    assert not storage.s3_client.mock_calls


def test_only_plain_uploads_are_accepted_as_legacy_paths(storage, tmp_path):
    uploads = provider.UPLOAD_DIR
    outside = tmp_path / 'document'
    outside.write_bytes(b'private')
    same_name = uploads / outside.name
    same_name.write_bytes(b'other upload')
    alias = uploads / 'link'
    alias.symlink_to(outside)
    for path in (str(outside), str(uploads / '..' / outside.name), str(alias), 's3://other/document'):
        with pytest.raises(ValueError):
            storage.get_file(path)
        with pytest.raises(ValueError):
            storage.delete_file(path)
        with pytest.raises(ValueError):
            storage.copy_relrag_original(SimpleNamespace(path=path))
    with pytest.raises(ValueError):
        storage.get_file('s3://bucket/blobs/link')
    assert outside.read_bytes() == b'private'
    assert same_name.read_bytes() == b'other upload'
    assert not storage.s3_client.mock_calls


@pytest.mark.parametrize('key', ['blobs/object', 'legacy/object'])
def test_only_managed_blobs_keep_the_s3_object_on_delete(storage, key):
    path = f's3://bucket/{key}'
    storage.s3_client.download_fileobj.side_effect = lambda bucket, key, sink: sink.write(b'object')
    cache = provider.UPLOAD_DIR / 'object'
    assert storage.get_file(path) == str(cache)
    assert cache.read_bytes() == b'object'
    storage.delete_file(path)
    assert not cache.exists()
    if key.startswith('blobs/'):
        storage.s3_client.delete_object.assert_not_called()
    else:
        storage.s3_client.delete_object.assert_called_once_with(Bucket='bucket', Key=key)
