"""The admin command must rebuild the managed files without clearing local collections."""

import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from fastapi import HTTPException
from open_webui import config
from open_webui.retrieval import assistant_bindings, relrag_obo
from open_webui.retrieval.relrag_obo import sync_relrag_knowledge_memberships as sync_memberships
from open_webui.routers import knowledge as api

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

ADMIN = SimpleNamespace(id='a', role='admin', oauth={'oidc': {'sub': 'test-owner'}})


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setattr(
        assistant_bindings,
        'reconcile',
        AsyncMock(
            return_value={
                'checked': 1,
                'repaired': 0,
                'unresolved': 0,
                'items': [],
            }
        ),
    )
    for obj in [api, config]:
        monkeypatch.setattr(obj, 'RELRAG_MANAGED_STORAGE', True)
        monkeypatch.setattr(obj, 'RELRAG_S3_COLLECTION_ID', 'collection')
        monkeypatch.setattr(obj, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(config, 'RELRAG_API_URL', 'http://gateway/relrag')
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'local')
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'oidc')
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 'x' * 32)
    settings = {
        'rag.bypass_embedding_and_retrieval': True,
        api.KNOWLEDGE_STORAGE_CONFIG_KEY: {'provider': 'openwebui', 'connection_id': None},
    }
    monkeypatch.setattr(
        api,
        '_get_external_connections',
        AsyncMock(return_value=[{'id': 'gateway', 'provider': 'relrag', 'endpoint': config.RELRAG_API_URL}]),
    )
    monkeypatch.setattr(api.Config, 'get', AsyncMock(side_effect=settings.get))
    monkeypatch.setattr(api, 'publish_event', AsyncMock())
    monkeypatch.setattr(api, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock())
    monkeypatch.setattr(api, 'process_file', AsyncMock())
    monkeypatch.setattr(api, 'require_relrag_connection', AsyncMock())
    meta = api._external_knowledge_metadata('gateway', 'relrag', {'type': 'collection', 'name': 'collection'})
    kbs = [SimpleNamespace(id=k, name=k, meta=meta) for k in ('kb', 'empty', 'shared')]
    kbs += [
        SimpleNamespace(id='other', name='other', meta={'source': 'external'}),
        SimpleNamespace(id='native', name='native', meta={}),
    ]
    doc = SimpleNamespace(
        id='doc',
        filename='doc.txt',
        path='s3://bucket/blobs/' + 'a' * 64,
        meta={'file_hash': hashlib.sha256(b'original').hexdigest()},
        data={},
    )
    files = {'kb': [doc], 'empty': [], 'shared': [doc], 'native': [], 'other': []}
    monkeypatch.setattr(api.Knowledges, 'get_knowledge_bases', AsyncMock(return_value=kbs))
    monkeypatch.setattr(
        api.Knowledges, 'get_file_ids_by_id', AsyncMock(side_effect=lambda key, **kw: [file.id for file in files[key]])
    )
    monkeypatch.setattr(api.Knowledges, 'get_files_by_id', AsyncMock(side_effect=lambda key, **kw: files[key]))
    monkeypatch.setattr(api.Storage, 'read_relrag_original', Mock(return_value=b'original'), raising=False)
    sync = AsyncMock()
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', sync)
    result = {'status': 'ready', 'knowledge_id': 'kb', 'file_id': 'doc', 'document_id': 'document'}
    post = AsyncMock(return_value=httpx.Response(200, json=result, request=httpx.Request('POST', 'http://gateway')))
    monkeypatch.setattr(httpx.AsyncClient, 'post', post)
    return SimpleNamespace(db=AsyncMock(), sync=sync, post=post, settings=settings, doc=doc, kbs=kbs, files=files)


@pytest.mark.parametrize('unchanged', [True, False, None])
async def test_incremental_checks_one_shared_document_and_all_memberships(ctx, unchanged, monkeypatch):
    monkeypatch.setattr(api.relrag_reindex_jobs, 'progress', AsyncMock())
    reply = {**ctx.post.return_value.json(), 'unchanged': unchanged}
    ctx.post.return_value = httpx.Response(200, json=reply, request=httpx.Request('POST', 'http://gateway'))
    job = SimpleNamespace(mode='incremental', id='54b6365f-cca8-42fb-82df-f402f40002e6')
    request = SimpleNamespace(state=SimpleNamespace(reindex_job=job))
    if unchanged is None:
        with pytest.raises(HTTPException) as error:
            await api.reindex_knowledge_files(request, ADMIN, ctx.db)
        assert error.value.status_code == 502
        return
    report = await api.reindex_knowledge_files(request, ADMIN, ctx.db, report=True)
    assert report['unchanged_files'] == int(unchanged)
    assistant_bindings.reconcile.assert_awaited_once_with(ctx.db, ADMIN)
    assert report['assistant_bindings']['checked'] == 1
    assert report['relrag_files'] == 1
    ctx.post.assert_awaited_once()
    assert ctx.post.await_args.kwargs['json']['mode'] == 'incremental'
    assert ctx.post.await_args.kwargs['json']['operation_id'] == job.id
    assert ctx.sync.await_count == 3


async def test_rebuild_includes_empty_and_shared_knowledge_without_resetting_others(ctx):
    result = await api.reindex_knowledge_files(None, ADMIN, ctx.db, report=True)
    assert (result['relrag_bases'], result['relrag_files']) == (3, 1)
    assert ctx.sync.await_args_list == [
        call(k, ids, ADMIN, verify=True) for k, ids in [('kb', ['doc']), ('empty', []), ('shared', ['doc'])]
    ]
    ctx.post.assert_awaited_once()
    args, kwargs = ctx.post.await_args
    assert args[0] == 'http://gateway/relrag/v1/external/files/doc/reindex'
    assert kwargs['json'] == {
        'knowledge_id': 'kb',
        'collection_id': 'collection',
        'content_sha256': hashlib.sha256(b'original').hexdigest(),
    }
    api.Storage.read_relrag_original.assert_not_called()
    token = kwargs['headers']['X-Pass-X-RelRAG-OBO']
    claims = json.loads(base64.urlsafe_b64decode(token.split('.')[1] + '=='))
    assert claims['sub'] == 'test-owner' and claims['scope'] == 'knowledge:reindex'
    assert (claims['file_id'], claims['knowledge_id'], claims['collection_id']) == ('doc', 'kb', 'collection')
    api.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_not_called()
    api.process_file.assert_not_called()


@pytest.mark.parametrize(
    'failure, expected',
    [
        ('denied', 403),
        ('unavailable', 503),
        ('mismatch', 409),
        ('bad_ack', 502),
        ('invalid_hash', 409),
    ],
)
async def test_failed_rebuild_is_not_reported_as_success(ctx, failure, expected):
    if failure == 'invalid_hash':
        ctx.doc.meta['file_hash'] = 'not-a-digest'
    else:
        code = 200 if failure == 'bad_ack' else expected
        ctx.post.return_value = httpx.Response(
            code, json={'status': 'ready'}, request=httpx.Request('POST', 'http://gateway')
        )
    with pytest.raises(HTTPException) as error:
        await api.reindex_knowledge_files(None, ADMIN, ctx.db)
    assert error.value.status_code == expected
    assistant_bindings.reconcile.assert_not_awaited()
    if failure == 'invalid_hash':
        ctx.post.assert_not_called()
    api.publish_event.assert_not_called()
    api.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_not_called()


async def test_no_user_reindex_or_blind_empty_sync(ctx):
    with pytest.raises(HTTPException):
        await api.reindex_knowledge_files(None, SimpleNamespace(role='user'), ctx.db)
    ctx.sync.assert_not_called()
    ctx.post.assert_not_called()


async def test_native_compatibility(ctx):
    ctx.settings['rag.bypass_embedding_and_retrieval'] = False
    ctx.kbs[:] = [ctx.kbs[-1]]
    assert await api.reindex_knowledge_files(None, ADMIN, ctx.db) is True
    assistant_bindings.reconcile.assert_awaited_once_with(ctx.db, ADMIN)
    api.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_awaited_once_with(collection_name='native')
    ctx.post.assert_not_called()


@pytest.fixture
def migration(ctx, monkeypatch):
    ctx.settings[api.KNOWLEDGE_STORAGE_CONFIG_KEY] = {'provider': 'relrag', 'connection_id': 'gateway'}
    doc = api.FileModel(
        id='local',
        user_id='owner',
        filename='local.txt',
        path=ctx.doc.path,
        created_at=1,
        updated_at=1,
        meta={**ctx.doc.meta, 'relrag_managed': False},
    )
    empty = SimpleNamespace(id='blank', name='empty', meta={})
    ctx.kbs[:] = [ctx.kbs[-1], empty, ctx.kbs[-2]]
    ctx.files.update(native=[doc], blank=[])
    ctx.save = AsyncMock(return_value=True)
    ctx.publish = Mock()
    ctx.status = AsyncMock(side_effect=[None, {'status': 'parsing'}, {'status': 'ready'}])
    monkeypatch.setattr(api.Storage, 'publish_relrag_manifest', ctx.publish, raising=False)
    monkeypatch.setattr(api.Knowledges, 'migrate_to_relrag', ctx.save, raising=False)
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', ctx.status)
    return ctx


@pytest.mark.parametrize('bypass', [True, False])
async def test_migrate_all_native_including_empty_and_skip_unrelated(migration, bypass):
    ctx = migration
    ctx.settings['rag.bypass_embedding_and_retrieval'] = bypass
    result = await api.reindex_knowledge_files(None, ADMIN, ctx.db, report=True)
    assert result == dict(
        relrag_bases=2,
        migrated_bases=2,
        relrag_files=1,
        native_bases=0,
        skipped=1,
        assistant_bindings=assistant_bindings.reconcile.return_value,
    )
    assert ctx.status.await_count == 3
    ctx.publish.assert_called_once()
    assert ctx.sync.await_args_list == [
        call('native', ['local'], ADMIN, verify=True),
        call('blank', [], ADMIN, verify=True),
    ]
    assert ctx.save.await_count == 2
    for args, _ in ctx.save.await_args_list:
        assert args[3]['external']['connection_id'] == 'gateway' and not args[3]['read_only']
    ctx.post.assert_not_awaited()
    api.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_not_called()


@pytest.mark.parametrize('problem, code', [('failed', 503), ('conflict', 409), ('private', 403), ('stale', 409)])
async def test_migration_does_not_claim_partial_success(migration, problem, code):
    ctx = migration
    if problem == 'private':
        ctx.files['native'][0].meta['relrag_chat'] = True
    if problem == 'failed':
        ctx.status.side_effect = [None, {'status': 'failed'}]
    if problem == 'conflict':
        ctx.save.return_value = False
    kwargs = {'expected_provider': 'openwebui'} if problem == 'stale' else {}
    with pytest.raises(HTTPException) as exc:
        await api.reindex_knowledge_files(None, ADMIN, ctx.db, report=True, **kwargs)
    assert exc.value.status_code == code
    if problem != 'conflict':
        ctx.save.assert_not_awaited()
    if problem in ('private', 'stale'):
        ctx.publish.assert_not_called()
    api.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_not_called()
    api.publish_event.assert_not_called()


async def test_resume_migration_reindexes_existing_file_once(migration):
    ctx = migration
    ctx.files['blank'] = ctx.files['native']
    ctx.status.side_effect = [{'status': 'ready'}]
    ctx.post.return_value = httpx.Response(
        200,
        json={'knowledge_id': 'native', 'file_id': 'local', 'document_id': 'd', 'status': 'ready'},
        request=httpx.Request('POST', 'http://gateway'),
    )
    result = await api.reindex_knowledge_files(None, ADMIN, ctx.db, report=True)
    assert result['migrated_bases'] == 2 and result['relrag_files'] == 1
    ctx.post.assert_awaited_once()
    ctx.publish.assert_not_called()


async def test_native_metadata_bypass_preserves_catalog_on_embedding_error(ctx, monkeypatch):
    ctx.kbs[:] = [SimpleNamespace(id='k', name='n', description='d')]
    monkeypatch.setattr(api, 'embed_knowledge_base_metadata', AsyncMock(return_value=False))
    result = await api.reindex_knowledge_base_metadata_embeddings(None, ADMIN)
    assert result == {'success': 0, 'total': 1}
    api.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_not_called()


async def test_reindex_verifies_membership_acknowledgement(ctx, monkeypatch):
    response = httpx.Response(
        200, json={'knowledge_id': 'other', 'updated': 0}, request=httpx.Request('PUT', 'http://gateway')
    )
    monkeypatch.setattr(httpx.AsyncClient, 'put', AsyncMock(return_value=response))
    with pytest.raises(ValueError):
        await sync_memberships('empty', [], ADMIN, verify=True)


@pytest.mark.parametrize('matched', [None, False, 0, 1, 2, 3])
async def test_reindex_requires_all_unique_files_ready(ctx, monkeypatch, matched):
    result = {'knowledge_id': 'kb', 'updated': 0}
    if matched is not None:
        result['matched'] = matched
    put = AsyncMock(return_value=httpx.Response(200, json=result, request=httpx.Request('PUT', 'http://gateway')))
    monkeypatch.setattr(httpx.AsyncClient, 'put', put)
    if matched == 2:
        await sync_memberships('kb', ['a', 'b', 'a'], ADMIN, verify=True)
        assert put.await_args.kwargs['json']['require_ready'] is True
    else:
        with pytest.raises(ValueError):
            await sync_memberships('kb', ['a', 'b'], ADMIN, verify=True)


async def test_read_reindex_original_without_disk_cache():
    from io import BytesIO

    from open_webui.storage.provider import S3StorageProvider

    provider = S3StorageProvider.__new__(S3StorageProvider)
    provider.bucket_name = 'bucket'
    provider.relrag_managed = True
    provider.s3_client = Mock()
    stream = BytesIO(b'source')
    provider.s3_client.get_object.return_value = {'Body': stream}
    assert provider.read_relrag_original('s3://bucket/blobs/a') == b'source'
    provider.s3_client.get_object.assert_called_once_with(Bucket='bucket', Key='blobs/a')
    assert stream.closed


@pytest.mark.parametrize('kind', ['legacy-s3', 'local', 'sql', 'foreign', 'corrupt', 'missing'])
async def test_stage_native_original_without_deleting_existing_copy(tmp_path, monkeypatch, kind):
    from io import BytesIO

    from open_webui.storage import provider

    store = provider.S3StorageProvider.__new__(provider.S3StorageProvider)
    store.bucket_name = 'bucket'
    store.relrag_managed = True
    store.s3_client = Mock()
    store.s3_client.get_object.return_value = {'Body': BytesIO(b'source')}
    store.upload_file = Mock(return_value=(b'source', 's3://bucket/blobs/new'))
    monkeypatch.setattr(provider, 'UPLOAD_DIR', tmp_path)
    path = tmp_path / 'upload.txt'
    path.write_bytes(b'source')
    file = SimpleNamespace(filename='upload.txt', path='s3://bucket/old/name', data={'content': 'source'}, meta={})
    if kind == 'local':
        file.path = str(path)
    elif kind == 'sql':
        file.path = None
    elif kind == 'foreign':
        file.path = 's3://foreign/old/name'
    elif kind == 'corrupt':
        file.meta['file_hash'] = '0' * 64
    elif kind == 'missing':
        file.filename = 'missing.pdf'
        file.path = None
    if kind in ('foreign', 'corrupt', 'missing'):
        with pytest.raises(ValueError):
            store.copy_relrag_original(file)
        store.upload_file.assert_not_called()
    else:
        assert store.copy_relrag_original(file) == ('s3://bucket/blobs/new', hashlib.sha256(b'source').hexdigest())
        assert store.upload_file.call_args.args[0].getvalue() == b'source'
    assert path.read_bytes() == b'source'
    store.s3_client.delete_object.assert_not_called()
    if kind in ('legacy-s3', 'corrupt'):
        store.s3_client.get_object.assert_called_once_with(Bucket='bucket', Key='old/name')
    else:
        store.s3_client.get_object.assert_not_called()


async def test_changed_connection_requires_new_confirmation(migration):
    with pytest.raises(HTTPException) as exc:
        await api.reindex_knowledge_files(
            None, ADMIN, migration.db, report=True, expected_provider='relrag', expected_connection_id='old-gateway'
        )
    assert exc.value.status_code == 409
    migration.publish.assert_not_called()
    migration.save.assert_not_awaited()
    migration.sync.assert_not_awaited()


async def test_missing_target_refuses_migration_before_s3(migration):
    migration.settings[api.KNOWLEDGE_STORAGE_CONFIG_KEY]['connection_id'] = 'offline'
    with pytest.raises(HTTPException) as exc:
        await api.reindex_knowledge_files(None, ADMIN, migration.db)
    assert exc.value.status_code == 503
    migration.publish.assert_not_called()
    migration.save.assert_not_awaited()
    migration.sync.assert_not_awaited()
