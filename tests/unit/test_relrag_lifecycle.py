"""Exercise S3 registration, scoped removal and soft deletion at the Open WebUI API boundary."""

import hashlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException, UploadFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))
from open_webui.models.files import FileModel, Files
from open_webui.models.knowledge import KnowledgeModel, Knowledges
from open_webui.retrieval import relrag_obo
from open_webui.routers import files, knowledge
from open_webui.storage.provider import LocalStorageProvider, S3StorageProvider

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
USER = SimpleNamespace(id='owner', role='user', email='me@example.test', name='Owner', oauth={'test': {'sub': 'sub'}})


@pytest.fixture
def state(monkeypatch):
    kb = KnowledgeModel(
        id='kb',
        user_id=USER.id,
        name='KB',
        description='',
        created_at=1,
        updated_at=1,
        meta={
            'source': 'external',
            'external': {
                'provider': 'litellm',
                'connection_id': 'conn',
                'source': {'name': 'index', 'type': 'collection'},
            },
        },
    )
    calls, records, links, objects = [], {}, set(), {}

    def put_object(**obj):
        calls.append(obj['Bucket'])
        objects[obj['Bucket'], obj['Key']] = obj

    def head_object(Bucket, Key):
        if (Bucket, Key) not in objects:
            raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')
        obj = objects[Bucket, Key]
        return {'Metadata': obj['Metadata'], 'ContentLength': len(obj['Body'])}

    storage = object.__new__(S3StorageProvider)
    storage.relrag_managed = True
    storage.bucket_name = 'bucket'
    storage.ingress_bucket_name = 'ingress'
    storage.relrag_domain = 'test'
    storage.dedup_secret = b'x' * 32
    storage.s3_client = Mock(put_object=Mock(side_effect=put_object), head_object=Mock(side_effect=head_object))

    def copy_object(Bucket, Key, CopySource):
        objects[Bucket, Key] = dict(objects[CopySource['Bucket'], CopySource['Key']], Key=Key)

    storage.s3_client.copy_object.side_effect = copy_object
    storage.s3_client.get_object.side_effect = lambda Bucket, Key: {'Body': io.BytesIO(objects[Bucket, Key]['Body'])}
    monkeypatch.setattr(LocalStorageProvider, 'delete_file', Mock())
    for router in [files, knowledge]:
        monkeypatch.setattr(router, 'Storage', storage)
        monkeypatch.setattr(router, 'RELRAG_MANAGED_STORAGE', True)
        monkeypatch.setattr(router, 'S3_BUCKET_NAME', 'bucket')
        monkeypatch.setattr(router, 'RELRAG_S3_COLLECTION_ID', 'index', raising=False)
        monkeypatch.setattr(router, 'publish_event', AsyncMock())
        monkeypatch.setattr(router, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock())
        monkeypatch.setattr(router, 'has_access_to_file', AsyncMock(return_value=False))
    monkeypatch.setattr(knowledge, 'require_relrag_connection', AsyncMock(), raising=False)
    monkeypatch.setattr(
        files.Config,
        'get',
        AsyncMock(side_effect=lambda key, default=None: 1 if key == 'rag.file.max_size' else default),
    )
    monkeypatch.setattr(files.AccessGrants, 'has_access', AsyncMock(return_value=False))
    monkeypatch.setattr(Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=kb))
    monkeypatch.setattr(Knowledges, 'get_directory_by_id', AsyncMock(return_value=None))
    monkeypatch.setattr(Knowledges, 'get_file_metadatas_by_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(
        Knowledges,
        'get_knowledges_by_file_id',
        AsyncMock(
            side_effect=lambda file_id, **kw: [kb.model_copy(update={'id': k}) for k, f in links if f == file_id]
        ),
    )
    monkeypatch.setattr(
        Knowledges,
        'has_file',
        AsyncMock(side_effect=lambda knowledge_id, file_id, **kw: (knowledge_id, file_id) in links),
    )

    async def insert(user_id, form, **kw):
        file = FileModel(**form.model_dump(), user_id=user_id, created_at=1, updated_at=1)
        records[file.id] = file
        return file

    async def link(knowledge_id, file_id, **kw):
        calls.append('link')
        links.add((knowledge_id, file_id))
        return True

    async def unlink(knowledge_id, file_id, **kw):
        calls.append('unlink')
        links.discard((knowledge_id, file_id))
        return True

    async def delete(file_id, **kw):
        calls.append('delete')
        return bool(records.pop(file_id))

    def update(id, values, field):
        getattr(records[id], field).update(values)
        return records[id]

    monkeypatch.setattr(Knowledges, 'add_file_to_knowledge_by_id', AsyncMock(side_effect=link))
    monkeypatch.setattr(Knowledges, 'remove_file_from_knowledge_by_id', AsyncMock(side_effect=unlink))
    monkeypatch.setattr(
        Knowledges,
        'lock_file_for_removal',
        AsyncMock(
            side_effect=lambda file, **kw: (
                {k for k, f in links if f == file.id},
                any(
                    other.id != file.id and other.path == file.path and not other.meta.get('relrag_managed')
                    for other in records.values()
                ),
            )
        ),
        raising=False,
    )
    monkeypatch.setattr(Files, 'insert_new_file', AsyncMock(side_effect=insert))
    monkeypatch.setattr(Files, 'delete_file_by_id', AsyncMock(side_effect=delete))
    monkeypatch.setattr(Files, 'get_file_by_id', AsyncMock(side_effect=lambda id, **kw: records.get(id)))
    monkeypatch.setattr(
        Files,
        'get_files_by_ids',
        AsyncMock(side_effect=lambda ids, **kw: [records[i] for i in set(ids) if i in records]),
    )
    monkeypatch.setattr(
        Files, 'update_file_data_by_id', AsyncMock(side_effect=lambda id, data, **kw: update(id, data, 'data'))
    )
    monkeypatch.setattr(
        Files, 'update_file_metadata_by_id', AsyncMock(side_effect=lambda id, meta, **kw: update(id, meta, 'meta'))
    )
    monkeypatch.setattr(files, 'process_file', AsyncMock())
    monkeypatch.setattr(files, 'index_file', AsyncMock())
    monkeypatch.setattr(files, 'emit_to_users', AsyncMock())
    monkeypatch.setattr(
        Knowledges, 'get_file_ids_by_id', AsyncMock(side_effect=lambda key, **kw: [f for k, f in links if k == key])
    )
    remote = AsyncMock(side_effect=lambda *a, **kw: calls.append('remote') or 2100000000)
    db = AsyncMock()
    db.add = Mock()
    monkeypatch.setattr(relrag_obo, 'delete_relrag_file_reference', remote)
    sync = AsyncMock()
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', sync)
    monkeypatch.setattr(
        Knowledges,
        'get_membership_file_names',
        AsyncMock(side_effect=lambda key, **kw: {f: records[f].filename for k, f in links if k == key}),
    )
    return SimpleNamespace(
        kb=kb,
        sync=sync,
        calls=calls,
        records=records,
        links=links,
        objects=objects,
        remote=remote,
        db=db,
        storage=storage,
        put_object=put_object,
    )


async def upload(state, content=b'hello', **metadata):
    result = await files.upload_file_handler(
        None, UploadFile(io.BytesIO(content), filename='test.txt'), metadata, False, False, USER, db=None
    )
    return state.records[result['id']] if isinstance(result, dict) else result


@pytest.mark.parametrize('code', [403, 404, 413])
async def test_reject_before_s3_or_file_insert(state, code):
    if code == 403:
        state.kb.user_id = 'other'
    with pytest.raises(HTTPException) as exc:
        await upload(
            state,
            content=b'x' * (1024 * 1024 + 1) if code == 413 else b'hello',
            knowledge_id='kb',
            directory_id='missing' if code == 404 else None,
        )
    assert exc.value.status_code == code
    assert not state.calls and not state.records


async def test_personal_attachment_never_publishes_or_calls_relrag(state):
    file = await upload(state, relrag_managed=True)
    assert state.calls == ['bucket']
    assert file.meta['relrag_managed'] is False
    await files.update_file_data_content_by_id(None, file.id, files.ContentForm(content='new'), USER, None)
    files.process_file.assert_awaited_once()
    await files.delete_file_by_id(None, file.id, USER, None)
    state.remote.assert_not_awaited()
    files.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_awaited_once_with(collection_name=f'file-{file.id}')


@pytest.mark.parametrize('direct', [False, True])
async def test_managed_deletion_without_local_vector_db(state, direct):
    file = await upload(state, knowledge_id='kb')
    # A slim deployment has no local index. A failed cleanup after commit must
    # never turn an already completed RelRAG deletion into a client error.
    for router in (files, knowledge):
        router.ASYNC_VECTOR_DB_CLIENT.delete.side_effect = HTTPException(503, 'No local index')
        router.ASYNC_VECTOR_DB_CLIENT.has_collection.side_effect = HTTPException(503, 'No local index')
    if direct:
        await files.delete_file_by_id(None, file.id, USER, None)
    else:
        form = knowledge.KnowledgeFileIdForm(file_id=file.id)
        await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, True, USER, state.db)
    if direct:
        state.remote.assert_awaited_once_with(file.id, USER, mode='soft')
    else:
        state.remote.assert_awaited_once_with(file.id, USER, mode='trash', knowledge_id='kb', keep_blob=False)
    assert not state.records and not state.links
    for router in (files, knowledge):
        router.ASYNC_VECTOR_DB_CLIENT.delete.assert_not_awaited()
        router.ASYNC_VECTOR_DB_CLIENT.has_collection.assert_not_awaited()


async def test_managed_registration_is_after_link_with_verified_hash(state):
    file = await upload(state, knowledge_id='kb', file_hash='spoofed')
    assert state.calls == ['bucket', 'link', 'ingress']
    assert file.meta['relrag_managed'] and file.data['status'] == 'completed'
    manifest = json.loads(state.objects['ingress', f'__relrag_refs/openwebui/{file.id}.json']['Body'])
    assert manifest['sha256'] == file.meta['file_hash'] == hashlib.sha256(b'hello').hexdigest()
    assert manifest['external_ref_id'] == file.id and manifest['filename'] == file.filename
    assert manifest['metadata']['OpenWebUI-Knowledge-Id'] == 'kb'
    assert file.path == 's3://bucket/' + manifest['blob_key']


@pytest.mark.parametrize('batch', [False, True])
async def test_promote_existing_attachment_once_then_share_same_ref(state, batch):
    file = await upload(state)
    assert 'ingress' not in state.calls
    file.data = {'status': 'completed', 'content': 'old local extraction'}
    form = knowledge.KnowledgeFileIdForm(file_id=file.id)
    for target in ['kb', 'kb', 'other']:
        state.kb.id = target
        if batch:
            await knowledge.add_files_to_knowledge_batch(None, target, [form, form], USER, None)
        else:
            await knowledge.add_file_to_knowledge_by_id(None, target, form, USER, None)
    assert state.calls == ['bucket', 'link', 'bucket', 'ingress', 'link']
    assert file.meta['relrag_managed'] is True
    assert state.links == {('kb', file.id), ('other', file.id)}
    state.sync.assert_awaited_once_with('other', [file.id], USER, operation='add')


@pytest.mark.parametrize('direct', [False, True])
async def test_relrag_access_denied_keeps_link_and_reports_forbidden(state, direct):
    file = await upload(state, knowledge_id='kb')
    request = httpx.Request('DELETE', 'https://relrag.test/v1/external/files/' + file.id)
    state.remote.side_effect = httpx.HTTPStatusError(
        'Forbidden', request=request, response=httpx.Response(403, request=request)
    )
    with pytest.raises(HTTPException) as denied:
        if direct:
            await files.delete_file_by_id(None, file.id, USER, None)
        else:
            form = knowledge.KnowledgeFileIdForm(file_id=file.id)
            await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, True, USER, state.db)
    assert denied.value.status_code == 403
    assert ('kb', file.id) in state.links and file.id in state.records


@pytest.mark.parametrize('direct', [False, True])
async def test_full_user_and_delete_before_unlink_even_after_remote_failure(state, direct):
    file = await upload(state, knowledge_id='kb')

    async def remove():
        if direct:
            return await files.delete_file_by_id(None, file.id, USER, None)
        form = knowledge.KnowledgeFileIdForm(file_id=file.id)
        return await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, True, USER, state.db)

    state.remote.side_effect = RuntimeError('offline')
    with pytest.raises(HTTPException) as exc:
        await remove()
    assert exc.value.status_code == 503
    assert ('kb', file.id) in state.links and file.id in state.records
    if direct:
        state.remote.assert_awaited_once_with(file.id, USER, mode='soft')
    else:
        state.remote.assert_awaited_once_with(file.id, USER, mode='trash', knowledge_id='kb', keep_blob=False)
    state.remote.side_effect = lambda *a, **kw: state.calls.append('remote') or 2100000000
    await remove()
    assert state.calls.index('remote') < state.calls.index('unlink')
    assert not state.records and not state.links


@pytest.mark.parametrize('shared,delete', [(True, True), (True, False)])
async def test_unlink_preserves_shared_or_retained_file(state, shared, delete):
    file = await upload(state, knowledge_id='kb')
    if shared:
        state.links.add(('other', file.id))
    form = knowledge.KnowledgeFileIdForm(file_id=file.id)
    await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, delete, USER, None)
    assert file.id in state.records and ('kb', file.id) not in state.links
    state.remote.assert_not_awaited()
    state.sync.assert_awaited_once_with('kb', [file.id], USER, operation='remove')


@pytest.mark.parametrize('role', ['user', 'admin'])
async def test_knowledge_removal_requires_the_same_write_access_as_the_viewer(state, monkeypatch, role):
    file = await upload(state, knowledge_id='kb')
    monkeypatch.setattr(knowledge, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    actor = SimpleNamespace(id='reader', role=role)
    form = knowledge.KnowledgeFileIdForm(file_id=file.id)
    with pytest.raises(HTTPException) as exc:
        await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, False, actor, None)
    assert exc.value.status_code == 403
    state.sync.assert_not_awaited()
    assert state.links == {('kb', file.id)}
    assert file.id in state.records


async def test_removing_one_of_two_equal_names_keeps_the_other_link_and_blob(state):
    first = await upload(state, content=b'first', knowledge_id='kb')
    second = await upload(state, content=b'other', knowledge_id='kb')
    state.links.add(('control', first.id))
    before = set(state.objects)
    form = knowledge.KnowledgeFileIdForm(file_id=first.id)
    await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, True, USER, state.db)
    assert state.links == {('control', first.id), ('kb', second.id)}
    assert set(state.objects) == before and set(state.records) == {first.id, second.id}
    state.remote.assert_not_awaited()
    state.sync.assert_awaited_once_with('kb', [first.id], USER, operation='remove')


async def test_editor_removal_hides_last_file_from_owner_and_saves_recovery_record(state, monkeypatch):
    file = await upload(state, knowledge_id='kb')
    editor = SimpleNamespace(id='editor', role='user')
    monkeypatch.setattr(knowledge.AccessGrants, 'has_access', AsyncMock(return_value=True))
    state.remote.side_effect = None
    state.remote.return_value = 2100000000
    db = AsyncMock()
    db.add = Mock()
    await knowledge.remove_file_from_knowledge_by_id(
        None, 'kb', knowledge.KnowledgeFileIdForm(file_id=file.id), True, editor, db
    )
    assert not state.records and not state.links
    state.remote.assert_awaited_once_with(file.id, editor, mode='trash', knowledge_id='kb', keep_blob=False)
    saved = db.add.call_args.args[0]
    assert saved.file_id == file.id and saved.knowledge_id == 'kb' and saved.expires_at == 2100000000
    assert saved.snapshot['user_id'] == USER.id
    state.storage.s3_client.delete_object.assert_not_called()


async def test_last_membership_preserves_a_separate_attachment_with_identical_bytes(state):
    private = await upload(state)
    file = await upload(state, knowledge_id='kb')
    form = knowledge.KnowledgeFileIdForm(file_id=file.id)
    await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, True, USER, state.db)
    assert private.path != file.path
    state.remote.assert_awaited_once_with(file.id, USER, mode='trash', knowledge_id='kb', keep_blob=False)
    assert set(state.records) == {private.id} and not state.links
    state.storage.s3_client.delete_object.assert_not_called()


async def test_conflicting_remote_memberships_never_drop_the_local_link(state):
    file = await upload(state, knowledge_id='kb')
    request = httpx.Request('DELETE', 'https://relrag.test/v1/external/files/' + file.id)
    state.remote.side_effect = httpx.HTTPStatusError(
        'Conflict', request=request, response=httpx.Response(409, request=request)
    )
    form = knowledge.KnowledgeFileIdForm(file_id=file.id)
    with pytest.raises(HTTPException) as error:
        await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, True, USER, state.db)
    assert error.value.status_code == 409
    assert state.links == {('kb', file.id)} and file.id in state.records
    state.sync.assert_not_awaited()


async def test_second_base_failure_removes_only_new_link(state):
    file = await upload(state, knowledge_id='kb')
    state.sync.assert_not_awaited()
    state.kb.id = 'other'
    state.sync.side_effect = RuntimeError('offline')
    with pytest.raises(HTTPException) as exc:
        form = knowledge.KnowledgeFileIdForm(file_id=file.id)
        await knowledge.add_file_to_knowledge_by_id(None, 'other', form, USER, None)
    assert exc.value.status_code == 503
    assert state.links == {('kb', file.id)}
    assert state.calls.count('ingress') == 1


@pytest.mark.parametrize('operation', ['remove', 'delete', 'reset', 'sync', 'directory'])
async def test_pending_manifest_cannot_be_detached_before_registration(state, monkeypatch, operation):
    first = await upload(state, knowledge_id='kb')
    request = httpx.Request('PUT', 'https://example.test')
    state.links.add(('still-linked', first.id))
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[first]))
    state.sync.side_effect = httpx.HTTPStatusError(
        'private upstream details', request=request, response=httpx.Response(409, request=request)
    )
    monkeypatch.setattr(knowledge, 'ENABLE_KNOWLEDGE_FILE_RETENTION', True)
    monkeypatch.setattr(Knowledges, 'get_directory_by_id', AsyncMock(return_value=SimpleNamespace(knowledge_id='kb')))
    monkeypatch.setattr(Knowledges, 'get_files_by_id_and_directory_id', AsyncMock(return_value=[first]))
    monkeypatch.setattr(Knowledges, 'delete_directory', AsyncMock(return_value=True))
    monkeypatch.setattr(Knowledges, 'delete_knowledge_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(Knowledges, 'reset_knowledge_by_id', AsyncMock(return_value=state.kb))
    monkeypatch.setattr(knowledge.Models, 'get_all_models', AsyncMock(return_value=[]))
    monkeypatch.setattr(knowledge, 'remove_knowledge_base_metadata_embedding', AsyncMock())
    with pytest.raises(HTTPException) as exc:
        if operation == 'remove':
            form = knowledge.KnowledgeFileIdForm(file_id=first.id)
            await knowledge.remove_file_from_knowledge_by_id(None, 'kb', form, False, USER, None)
        elif operation == 'delete':
            await knowledge.delete_knowledge_by_id(None, 'kb', USER, None)
        elif operation == 'reset':
            await knowledge.reset_knowledge_by_id(None, 'kb', True, USER, None)
        elif operation == 'sync':
            form = knowledge.SyncCleanupForm(file_ids=[], dir_ids=['dir'])
            await knowledge.sync_knowledge_cleanup('kb', form, USER, None)
        else:
            await knowledge.delete_knowledge_directory(None, 'kb', 'dir', False, USER, None)
    assert exc.value.status_code == 409 and 'private' not in exc.value.detail
    state.sync.assert_awaited_once_with('kb', [first.id], USER, operation='remove')
    assert ('kb', first.id) in state.links
    Knowledges.delete_directory.assert_not_called()
    Knowledges.reset_knowledge_by_id.assert_not_called()
    Knowledges.delete_knowledge_by_id.assert_not_called()
    knowledge.remove_knowledge_base_metadata_embedding.assert_not_called()


async def test_cannot_edit_managed_index(state):
    file = await upload(state, knowledge_id='kb')
    with pytest.raises(HTTPException) as exc:
        await files.update_file_data_content_by_id(None, file.id, files.ContentForm(content='new'), USER, None)
    assert exc.value.status_code == 409
    files.process_file.assert_not_called()


async def test_dedup_shares_bytes_but_keeps_independent_file_ids(state):
    first = await upload(state, knowledge_id='kb')
    second = await upload(state, knowledge_id='kb')
    third = await upload(state, b'changed', knowledge_id='kb')
    assert first.id != second.id and first.path == second.path != third.path
    assert state.calls.count('bucket') == 2 and state.calls.count('ingress') == 3
    await files.delete_file_by_id(None, second.id, USER, None)
    state.remote.assert_awaited_once_with(second.id, USER, mode='soft')
    assert set(state.records) == {first.id, third.id}
    state.storage.s3_client.delete_object.assert_not_called()


async def test_failed_s3_link_can_be_retried(state):
    file = await upload(state)
    form = knowledge.KnowledgeFileIdForm(file_id=file.id)
    state.storage.s3_client.put_object.side_effect = ClientError({'Error': {'Code': '503'}}, 'PutObject')
    with pytest.raises(HTTPException) as exc:
        await knowledge.add_file_to_knowledge_by_id(None, 'kb', form, USER, None)
    assert exc.value.status_code == 503 and not state.links
    assert not file.meta['relrag_managed']
    state.storage.s3_client.put_object.side_effect = state.put_object
    await knowledge.add_file_to_knowledge_by_id(None, 'kb', form, USER, None)
    assert file.meta['relrag_managed'] and state.calls.count('ingress') == 1


async def test_failed_db_link_does_not_publish_or_stay_pending(state):
    Knowledges.add_file_to_knowledge_by_id.side_effect = None
    Knowledges.add_file_to_knowledge_by_id.return_value = None
    with pytest.raises(HTTPException):
        await files.upload_file_handler(
            None,
            UploadFile(io.BytesIO(b'hello'), filename='test.txt'),
            {'knowledge_id': 'kb'},
            True,
            False,
            USER,
            db=None,
        )
    assert 'ingress' not in state.calls
    assert all(file.data.get('status') != 'pending' for file in state.records.values())


async def test_untrusted_connection_rejected_before_upload(state):
    knowledge.require_relrag_connection.side_effect = HTTPException(status_code=503)
    with pytest.raises(HTTPException) as exc:
        await upload(state, knowledge_id='kb')
    assert exc.value.status_code == 503 and not state.calls


@pytest.mark.parametrize('batch', [False, True])
async def test_read_only_attachment_cannot_be_made_immutable_by_another_user(state, batch):
    own = await upload(state)
    other = await upload(state, b'other')
    other.user_id = 'other'
    other.data = {'status': 'completed'}
    knowledge.has_access_to_file.side_effect = lambda id, permission, *a, **kw: permission == 'read'
    forms = [knowledge.KnowledgeFileIdForm(file_id=file.id) for file in [own, other]]
    with pytest.raises(HTTPException) as exc:
        if batch:
            await knowledge.add_files_to_knowledge_batch(None, 'kb', forms, USER, None)
        else:
            await knowledge.add_file_to_knowledge_by_id(None, 'kb', forms[1], USER, None)
    assert exc.value.status_code == 403
    assert not state.links and 'ingress' not in state.calls


async def test_legacy_file_flag_for_detail_and_workspace_and_fresh_indexed_text(state, monkeypatch):
    from open_webui.models.knowledge import FileUserResponse, KnowledgeFileListResponse

    file = await upload(state, knowledge_id='kb')
    file.meta.pop('relrag_managed')
    file.data['content'] = 'stale'
    items = [FileUserResponse(**file.model_dump())]
    listing = KnowledgeFileListResponse(items=items, total=1)
    monkeypatch.setattr(Knowledges, 'search_files_by_id', AsyncMock(return_value=listing))
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', AsyncMock(return_value='fresh'))
    result = await knowledge.get_knowledge_files_by_id('kb', user=USER, db=None)
    assert result.model_dump()['items'][0]['meta']['relrag_managed'] is True
    detail = await files.get_file_by_id(file.id, USER, None)
    assert detail['meta']['relrag_managed'] is True
    assert 'content' not in detail['data'] and 'content' not in result.items[0].data
    assert await files.get_file_data_content_by_id(file.id, USER, None) == {'content': 'fresh'}


@pytest.mark.parametrize('operation', ['reset', 'directory', 'sync'])
@pytest.mark.parametrize('shared_first', [True, False])
async def test_cleanup_keeps_links_on_remote_failure_and_preserves_shared_files(
    state, monkeypatch, operation, shared_first
):
    first, shared = sorted(
        [await upload(state, knowledge_id='kb') for _ in range(2)], key=lambda f: f.id, reverse=shared_first
    )
    state.links.add(('other', shared.id))
    monkeypatch.setattr(knowledge, 'ENABLE_KNOWLEDGE_FILE_RETENTION', False)

    async def remaining(*args, **kwargs):
        return [f for f in (first, shared) if ('kb', f.id) in state.links]

    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(side_effect=remaining))
    monkeypatch.setattr(Knowledges, 'get_directory_by_id', AsyncMock(return_value=SimpleNamespace(knowledge_id='kb')))
    monkeypatch.setattr(Knowledges, 'get_files_by_id_and_directory_id', AsyncMock(side_effect=remaining))
    monkeypatch.setattr(Knowledges, 'delete_directory', AsyncMock(return_value=True))
    monkeypatch.setattr(Knowledges, 'reset_knowledge_by_id', AsyncMock(return_value=state.kb))

    async def run():
        if operation == 'reset':
            await knowledge.reset_knowledge_by_id(None, 'kb', True, USER, state.db)
        elif operation == 'directory':
            await knowledge.delete_knowledge_directory(None, 'kb', 'dir', False, USER, state.db)
        else:
            form = knowledge.SyncCleanupForm(file_ids=[first.id, shared.id], dir_ids=[])
            await knowledge.sync_knowledge_cleanup('kb', form, USER, state.db)

    state.remote.side_effect = RuntimeError('offline')
    with pytest.raises(HTTPException) as exc:
        await run()
    assert exc.value.status_code == 503 and ('kb', first.id) in state.links
    Knowledges.delete_directory.assert_not_called()
    Knowledges.reset_knowledge_by_id.assert_not_called()
    # Locks are acquired in UUID order. A shared unlink can precede the failed
    # last-file operation. Remote and local memberships agree after a partial failure.
    assert ('other', shared.id) in state.links
    assert (('kb', shared.id) in state.links) != shared_first
    if shared_first:
        state.sync.assert_awaited_once_with('kb', [shared.id], USER, operation='remove')
    else:
        state.sync.assert_not_awaited()
    state.sync.reset_mock()
    state.remote.reset_mock(side_effect=True)
    await run()
    state.remote.assert_awaited_once_with(first.id, USER, mode='trash', knowledge_id='kb', keep_blob=False)
    assert state.db.add.call_args.args[0].file_id == first.id
    assert shared.id in state.records and first.id not in state.records
    if shared_first:
        # The retry skips previously committed removals.
        assert ('kb', shared.id) not in state.links and ('other', shared.id) in state.links
        state.sync.assert_not_awaited()
    else:
        state.sync.assert_awaited_once_with('kb', [shared.id], USER, operation='remove')


async def test_upload_after_trash_has_independent_storage_lifetime(state, monkeypatch):
    old = await upload(state, knowledge_id='kb')
    await knowledge.remove_file_from_knowledge_by_id(
        None, 'kb', knowledge.KnowledgeFileIdForm(file_id=old.id), True, USER, state.db
    )
    active = await upload(state)
    key = active.path.removeprefix('s3://bucket/')
    assert active.path != old.path
    del state.objects['bucket', old.path.removeprefix('s3://bucket/')]
    assert state.objects['bucket', key]['Body'] == b'hello'
    await files.delete_file_by_id(None, active.id, USER, None)
    state.storage.s3_client.delete_object.assert_called_once_with(Bucket='bucket', Key=key)


async def test_block_bulk_delete_before_sql_or_s3(state, monkeypatch):
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(Files, 'delete_all_files', delete)
    with pytest.raises(HTTPException) as error:
        await files.delete_all_files(None, USER, state.db)
    assert error.value.status_code == 409
    delete.assert_not_awaited()
    with pytest.raises(RuntimeError):
        state.storage.delete_all_files()
    state.storage.s3_client.list_objects_v2.assert_not_called()


async def test_local_retention_flag_cannot_orphan_the_last_relrag_membership(state):
    file = await upload(state, knowledge_id='kb')
    await knowledge.remove_file_from_knowledge_by_id(
        None, 'kb', knowledge.KnowledgeFileIdForm(file_id=file.id), False, USER, state.db
    )
    state.remote.assert_awaited_once_with(file.id, USER, mode='trash', knowledge_id='kb', keep_blob=False)
    assert state.db.add.call_args.args[0].file_id == file.id
    assert not state.records


async def test_stale_promotion_confirms_membership_after_manifest_conflict(state):
    file = await upload(state)

    def publish(**obj):
        if obj['Bucket'] == 'ingress':
            state.objects['ingress', obj['Key']] = {'Body': b'{"pending_key":"winner"}'}
            raise ClientError({'Error': {'Code': 'PreconditionFailed'}}, 'PutObject')
        state.put_object(**obj)

    state.storage.s3_client.put_object.side_effect = publish
    await knowledge.link_relrag_file(state.kb, file, None, USER, None)
    discarded = state.storage.s3_client.delete_object.call_args.kwargs['Key']
    assert discarded.startswith(f'pending/openwebui/{file.id}/')
    state.sync.assert_awaited_once_with('kb', [file.id], USER, operation='add')


async def test_attachment_cannot_be_republished_while_retained(state):
    file = await upload(state)
    file.meta['relrag_chat'] = True
    state.db.get.return_value = SimpleNamespace(file_id=file.id)
    with pytest.raises(HTTPException) as exc:
        await knowledge.link_relrag_file(state.kb, file, None, USER, state.db)
    assert exc.value.status_code == 409 and not state.links


async def test_accepted_manifest_survives_gc_before_first_worker_read(state):
    first = await upload(state, knowledge_id='kb')
    await knowledge.remove_file_from_knowledge_by_id(
        None, 'kb', knowledge.KnowledgeFileIdForm(file_id=first.id), False, USER, state.db
    )
    second = await upload(state, knowledge_id='kb')
    manifest = json.loads(state.objects['ingress', f'__relrag_refs/openwebui/{second.id}.json']['Body'])
    del state.objects['bucket', manifest['blob_key']]
    assert state.objects['bucket', manifest['pending_key']]['Body'] == b'hello'


async def test_no_admin_bypass_for_managed_attachment_or_bulk_changes(state, monkeypatch):
    original = await upload(state, knowledge_id='kb')
    monkeypatch.setattr(knowledge, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    admin = SimpleNamespace(id='other', role='admin')
    for action in (
        knowledge._verify_knowledge_write_access('kb', admin, state.db),
        knowledge._verify_attach_access(state.kb, original, admin, state.db),
    ):
        with pytest.raises(HTTPException) as denied:
            await action
        assert denied.value.status_code == 403
    state.remote.assert_not_awaited()
    state.sync.assert_not_awaited()


async def test_deleting_kb_trashes_last_reference_only(state, monkeypatch):
    only, shared = [await upload(state, knowledge_id='kb') for _ in range(2)]
    state.links.add(('other', shared.id))
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[only, shared]))
    monkeypatch.setattr(Knowledges, 'delete_knowledge_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(knowledge.Models, 'get_all_models', AsyncMock(return_value=[]))
    monkeypatch.setattr(knowledge, 'remove_knowledge_base_metadata_embedding', AsyncMock())
    await knowledge.delete_knowledge_by_id(None, 'kb', USER, state.db)
    assert only.id not in state.records and shared.id in state.records
    state.remote.assert_awaited_once_with(only.id, USER, mode='trash', knowledge_id='kb', keep_blob=False)
    state.sync.assert_awaited_once_with('kb', [shared.id], USER, operation='remove')


async def test_normal_bucket_prefix_is_not_a_managed_file():
    from open_webui.retrieval.relrag_managed import is_relrag_file

    assert not is_relrag_file(SimpleNamespace(path='s3://bucket/blobs/uuid_name.txt', meta={}), 'bucket')


async def test_retention_survives_failed_second_removal(state):
    files = [await upload(state, knowledge_id='kb') for _ in range(2)]
    first, second = sorted(files, key=lambda f: f.id)
    state.remote.side_effect = [2000000000, RuntimeError('offline')]
    with pytest.raises(HTTPException) as error:
        await knowledge._prepare_file_removals(state.kb, files, USER, state.db, delete_files=True, batch=True)
    assert error.value.status_code == 503
    assert first.id not in state.records and ('kb', first.id) not in state.links
    assert ('kb', second.id) in state.links and second.id in state.records
    assert state.db.add.call_args.args[0].file_id == first.id
    Files.delete_file_by_id.assert_awaited_once_with(first.id, db=state.db)


async def test_managed_metadata_never_contains_pre_migration_extraction(state):
    from open_webui.models.files import FileModelResponse

    item = await upload(state, knowledge_id='kb')
    item.data['content'] = 'stale'
    assert 'content' not in FileModelResponse.model_validate(item, from_attributes=True).data
    assert 'content' not in (await files.get_file_by_id(item.id, USER, state.db))['data']
    assert item.data['content'] == 'stale'


async def test_managed_read_and_rename_after_switching_off_writes(state, monkeypatch):
    from open_webui import config

    item = await upload(state, knowledge_id='kb')
    item.data['content'] = 'old SQL text'
    monkeypatch.setattr(config, 'RELRAG_S3_COLLECTION_ID', 'index')
    monkeypatch.setattr(files, 'RELRAG_MANAGED_STORAGE', False)
    monkeypatch.setattr(files, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', AsyncMock(return_value=None))
    monkeypatch.setattr(Files, 'update_file_name_by_id', AsyncMock(return_value=item))
    with pytest.raises(HTTPException) as denied:
        await files.get_file_data_content_by_id(item.id, USER, state.db)
    assert denied.value.status_code == 409
    relrag_obo.get_relrag_indexed_text.assert_awaited_once_with(item.id, USER)
    rename = files.FileRenameForm(filename='New.txt')
    with pytest.raises(HTTPException):
        await files.rename_file_by_id(None, item.id, rename, SimpleNamespace(id='reader', role='admin'), state.db)
    Files.update_file_name_by_id.assert_not_awaited()
    renamed = await files.rename_file_by_id(None, item.id, rename, USER, state.db)
    assert 'content' not in renamed.data


@pytest.fixture
def read_only(state, monkeypatch):
    from open_webui import config
    from open_webui.storage import provider

    def disable():
        for module in (config, files, knowledge, provider):
            monkeypatch.setattr(module, 'RELRAG_MANAGED_STORAGE', False)
            monkeypatch.setattr(module, 'RELRAG_S3_COLLECTION_ID', 'index', raising=False)
        state.storage.relrag_managed = False

    return disable


async def test_read_only_cannot_retire_shared_blob(state, read_only):
    first = await upload(state, knowledge_id='kb')
    second = await upload(state, knowledge_id='kb')
    assert first.id != second.id and first.path == second.path
    links = state.links.copy()
    read_only()
    with pytest.raises(HTTPException) as error:
        await files.delete_file_by_id(None, first.id, USER, state.db)
    assert error.value.status_code == 409
    assert set(state.records) == {first.id, second.id} and state.links == links
    state.remote.assert_not_awaited()
    state.storage.s3_client.delete_object.assert_not_called()


async def test_read_only_provider_protects_only_the_canonical_key(state, read_only):
    item = await upload(state, knowledge_id='kb')
    read_only()
    state.storage.delete_file(item.path)
    state.storage.s3_client.delete_object.assert_not_called()
    state.storage.delete_file('s3://bucket/blobs/ordinary.txt')
    state.storage.s3_client.delete_object.assert_called_once_with(Bucket='bucket', Key='blobs/ordinary.txt')


async def test_read_only_block_bulk_sql_and_bucket(state, monkeypatch, read_only):
    read_only()
    monkeypatch.setattr(Files, 'delete_all_files', AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as error:
        await files.delete_all_files(None, USER, state.db)
    assert error.value.status_code == 409
    Files.delete_all_files.assert_not_awaited()
    with pytest.raises(RuntimeError):
        state.storage.delete_all_files()
    state.storage.s3_client.list_objects_v2.assert_not_called()


async def test_read_only_does_not_drop_linked_catalog(state, monkeypatch, read_only):
    from open_webui.routers import retrieval

    read_only()
    monkeypatch.setattr(Knowledges, 'delete_knowledge_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(Knowledges, 'delete_all_knowledge', AsyncMock(return_value=True))
    monkeypatch.setattr(Knowledges, 'get_knowledge_bases', AsyncMock(return_value=[state.kb]))
    monkeypatch.setattr(knowledge.Models, 'get_all_models', AsyncMock(return_value=[]))
    monkeypatch.setattr(retrieval, 'publish_event', AsyncMock())
    monkeypatch.setattr(retrieval, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock())
    admin = SimpleNamespace(id=USER.id, role='admin')
    with pytest.raises(HTTPException) as err:
        await knowledge.delete_knowledge_by_id(None, 'kb', admin, state.db)
    assert err.value.status_code == 409
    with pytest.raises(HTTPException) as err:
        await retrieval.reset_vector_db(None, admin, state.db)
    assert err.value.status_code == 409
    Knowledges.delete_knowledge_by_id.assert_not_awaited()
    Knowledges.delete_all_knowledge.assert_not_awaited()
    retrieval.ASYNC_VECTOR_DB_CLIENT.reset.assert_not_awaited()
    state.sync.assert_not_awaited()


async def test_read_only_blocks_deletion_of_a_shared_file_from_native_knowledge(state, read_only):
    item = await upload(state, knowledge_id='kb')
    read_only()
    with pytest.raises(HTTPException) as error:
        await knowledge._prepare_file_deletion('kb', item, USER, state.db)
    assert error.value.status_code == 409
    assert item.id in state.records and ('kb', item.id) in state.links
    state.remote.assert_not_awaited()


async def test_reset_after_partial_migration_preserves_native_vectors_on_denial(state, read_only, monkeypatch):
    item = await upload(state, knowledge_id='kb')
    native = state.kb.model_copy(update={'meta': {}})
    monkeypatch.setattr(Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=native))
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[item]))
    monkeypatch.setattr(Knowledges, 'reset_knowledge_by_id', AsyncMock())
    monkeypatch.setattr(knowledge, 'ENABLE_KNOWLEDGE_FILE_RETENTION', False)
    read_only()
    with pytest.raises(HTTPException) as error:
        await knowledge.reset_knowledge_by_id(None, 'kb', True, USER, state.db)
    assert error.value.status_code == 409
    knowledge.ASYNC_VECTOR_DB_CLIENT.delete_collection.assert_not_awaited()
    Knowledges.reset_knowledge_by_id.assert_not_awaited()
    assert ('kb', item.id) in state.links and item.id in state.records


@pytest.fixture
def directory(state, monkeypatch):
    monkeypatch.setattr(Knowledges, 'get_directory_by_id', AsyncMock(return_value=SimpleNamespace(knowledge_id='kb')))
    monkeypatch.setattr(Knowledges, 'delete_directory', AsyncMock(return_value=True))

    async def contents(knowledge_id, directory_id, **kwargs):
        return [state.records[f] for k, f in sorted(state.links) if k == knowledge_id]

    monkeypatch.setattr(Knowledges, 'get_files_by_id_and_directory_id', AsyncMock(side_effect=contents))

    async def remove(user=USER, *, move=False, sync=False):
        if sync:
            form = knowledge.SyncCleanupForm(file_ids=[], dir_ids=['dir'])
            return await knowledge.sync_knowledge_cleanup('kb', form, user, state.db)
        return await knowledge.delete_knowledge_directory(None, 'kb', 'dir', move, user, state.db)

    return remove


@pytest.mark.parametrize('editor,retention,sync', [(False, False, False), (True, True, False), (True, False, True)])
async def test_directory_uses_delegated_trash_for_the_last_link(state, directory, monkeypatch, editor, retention, sync):
    file = await upload(state, knowledge_id='kb')
    actor = SimpleNamespace(id='editor', role='user') if editor else USER
    monkeypatch.setattr(knowledge.AccessGrants, 'has_access', AsyncMock(return_value=True))
    monkeypatch.setattr(knowledge, 'ENABLE_KNOWLEDGE_FILE_RETENTION', retention)

    async def restricted(ref, user, *, mode, **kwargs):
        if mode != 'trash':
            req = httpx.Request('DELETE', 'https://example.test')
            raise httpx.HTTPStatusError('Denied', request=req, response=httpx.Response(403, request=req))
        return 2100000000

    state.remote.side_effect = restricted
    result = await directory(actor, sync=sync)
    assert result['status'] is True
    if not sync:
        assert result['file_ids'] == [file.id]
    state.remote.assert_awaited_once_with(file.id, actor, mode='trash', knowledge_id='kb', keep_blob=False)
    state.sync.assert_not_awaited()
    assert not state.links and not state.records
    saved = state.db.add.call_args.args[0]
    assert saved.file_id == file.id and saved.knowledge_id == 'kb' and saved.expires_at == 2100000000
    assert saved.snapshot['user_id'] == USER.id
    state.storage.s3_client.delete_object.assert_not_called()


@pytest.mark.parametrize('status', [403, 409, 503])
async def test_directory_retry_after_partial_failure_preserves_the_shared_copy(state, directory, status):
    shared, last = sorted(
        [await upload(state, knowledge_id='kb'), await upload(state, knowledge_id='kb')], key=lambda item: item.id
    )
    state.links.add(('other', shared.id))
    request = httpx.Request('DELETE', 'https://example.test')
    state.remote.side_effect = httpx.HTTPStatusError(
        'upstream detail', request=request, response=httpx.Response(status, request=request)
    )
    with pytest.raises(HTTPException) as error:
        await directory()
    assert error.value.status_code == status and 'upstream detail' not in error.value.detail
    assert state.links == {('other', shared.id), ('kb', last.id)}
    assert set(state.records) == {shared.id, last.id}
    Knowledges.delete_directory.assert_not_called()
    state.db.add.assert_not_called()
    state.remote.reset_mock(side_effect=True)
    state.remote.return_value = 2100000000
    assert (await directory())['file_ids'] == [last.id]
    state.sync.assert_awaited_once_with('kb', [shared.id], USER, operation='remove')
    # RelRAG tracks the remaining managed reference itself.
    state.remote.assert_awaited_once_with(last.id, USER, mode='trash', knowledge_id='kb', keep_blob=False)
    assert set(state.records) == {shared.id} and state.links == {('other', shared.id)}
    state.storage.s3_client.delete_object.assert_not_called()


@pytest.mark.parametrize('move', [False, True])
async def test_directory_empty_or_move_to_parent_does_not_remove_memberships(state, directory, move):
    if move:
        await upload(state, knowledge_id='kb')
    before = set(state.links)
    assert (await directory(move=move)) == {'status': True, 'file_ids': []}
    assert state.links == before
    Knowledges.delete_directory.assert_awaited_once()
    # A newly arriving file was never part of the original selection.
    assert Knowledges.delete_directory.await_args.kwargs['move_files_to_parent'] is True
    state.sync.assert_not_awaited()
    state.remote.assert_not_awaited()
    state.db.add.assert_not_called()


@pytest.mark.parametrize('role', ['user', 'admin'])
async def test_directory_requires_current_editor_before_delegation(state, directory, monkeypatch, role):
    item = await upload(state, knowledge_id='kb')
    monkeypatch.setattr(knowledge, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    with pytest.raises(HTTPException) as error:
        await directory(SimpleNamespace(id='other', role=role))
    assert error.value.status_code == 403
    assert state.links == {('kb', item.id)}
    state.sync.assert_not_awaited()
    state.remote.assert_not_awaited()
    Knowledges.delete_directory.assert_not_called()


async def test_directory_from_another_base_is_never_processed(state, directory):
    Knowledges.get_directory_by_id.return_value = SimpleNamespace(knowledge_id='elsewhere')
    with pytest.raises(HTTPException) as error:
        await directory()
    assert error.value.status_code == 404
    Knowledges.get_files_by_id_and_directory_id.assert_not_called()
    Knowledges.delete_directory.assert_not_called()
    state.remote.assert_not_awaited()


@pytest.mark.parametrize('failure', [None, 409, 503])
async def test_delete_whole_base_as_editor_archives_unparsed_and_keeps_shared(state, monkeypatch, failure):
    last = await upload(state, content=b'unsupported', knowledge_id='kb')
    shared = await upload(state, content=b'shared', knowledge_id='kb')
    state.links.add(('other', shared.id))
    editor = SimpleNamespace(id='editor', role='user')
    monkeypatch.setattr(knowledge.AccessGrants, 'has_access', AsyncMock(return_value=True))
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[shared, last]))
    monkeypatch.setattr(Knowledges, 'delete_knowledge_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(knowledge.Models, 'get_all_models', AsyncMock(return_value=[]))
    monkeypatch.setattr(knowledge, 'remove_knowledge_base_metadata_embedding', AsyncMock())
    if failure:
        request = httpx.Request('DELETE', 'https://example.test')
        state.remote.side_effect = httpx.HTTPStatusError(
            'internal', request=request, response=httpx.Response(failure, request=request)
        )
        with pytest.raises(HTTPException) as exc:
            await knowledge.delete_knowledge_by_id(None, 'kb', editor, state.db)
        assert exc.value.status_code == failure
        assert ('kb', last.id) in state.links
        knowledge.Models.get_all_models.assert_not_called()
        Knowledges.delete_knowledge_by_id.assert_not_called()
        state.db.add.assert_not_called()
    else:
        assert await knowledge.delete_knowledge_by_id(None, 'kb', editor, state.db)
        Knowledges.get_files_by_id.assert_awaited_once_with('kb', db=state.db, strict=True)
        state.remote.assert_awaited_once_with(last.id, editor, mode='trash', knowledge_id='kb', keep_blob=False)
        state.sync.assert_awaited_once_with('kb', [shared.id], editor, operation='remove')
        assert state.db.add.call_args.args[0].file_id == last.id
        assert state.links == {('other', shared.id)} and set(state.records) == {shared.id}
        assert Knowledges.delete_knowledge_by_id.await_args.kwargs['require_empty'] is True
    assert ('other', shared.id) in state.links
    state.storage.s3_client.delete_object.assert_not_called()


async def test_delete_whole_managed_base_does_not_bypass_file_editor(state, monkeypatch):
    monkeypatch.setattr(knowledge, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    monkeypatch.setattr(knowledge.Models, 'get_all_models', AsyncMock(return_value=[]))
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(Knowledges, 'delete_knowledge_by_id', AsyncMock(return_value=True))
    monkeypatch.setattr(knowledge, 'remove_knowledge_base_metadata_embedding', AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await knowledge.delete_knowledge_by_id(None, 'kb', SimpleNamespace(id='other', role='admin'), state.db)
    assert exc.value.status_code in (400, 403)
    Knowledges.get_files_by_id.assert_not_called()
    Knowledges.delete_knowledge_by_id.assert_not_called()
