"""RelRAG owns the private vector index. Open WebUI owns memory content and permissions."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from open_webui import config
from open_webui.models.memories import MemoryModel
from open_webui.models.users import UserModel
from open_webui.retrieval import relrag_private
from open_webui.retrieval.external import KnowledgeSearchUnavailable
from open_webui.routers import memories as api
from open_webui.tools import builtin
from open_webui.utils.memory import add_memory_context

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def owner(uid):
    return UserModel(
        id=uid,
        email=f'{uid}@example.test',
        name=uid,
        role='user',
        last_active_at=0,
        created_at=0,
        updated_at=0,
        oauth={'oidc': {'sub': 'subject-' + uid}},
    )


def memory(uid, mid):
    return MemoryModel(
        id=mid,
        user_id=uid,
        type='context',
        content='content-' + mid,
        path='my/path',
        created_at=1,
        updated_at=2,
    )


@pytest.fixture
def ctx(monkeypatch):
    user = owner('alice')
    row = memory(user.id, 'one')
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', True)
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'oidc')
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 'x' * 32)
    monkeypatch.setattr(config, 'RELRAG_API_URL', 'https://gateway.test/relrag')
    monkeypatch.setattr(api.Config, 'get_many', AsyncMock(return_value={'memories.enable': True}))
    monkeypatch.setattr(api.Config, 'get', AsyncMock(side_effect={'rag.relevance_threshold': 0.5}.get))
    monkeypatch.setattr(api, 'has_permission', AsyncMock(return_value=True))
    monkeypatch.setattr(api, 'publish_event', AsyncMock())
    sql = AsyncMock()
    sql.get_memories_by_user_id.return_value = [row]
    sql.get_memory_by_id.return_value = row
    sql.get_chat_memories.return_value = [row]
    sql.insert_new_memory.return_value = row
    sql.update_memory_by_id_and_user_id.return_value = row
    sql.delete_memory_by_id_and_user_id.return_value = True
    sql.delete_memories_by_user_id.return_value = True
    for method in (
        'get_memory_by_id',
        'get_chat_memories',
        'get_memories_by_user_id',
        'get_memories',
        'insert_new_memory',
        'update_memory_by_id_and_user_id',
        'delete_memory_by_id_and_user_id',
        'delete_memories_by_user_id',
        'apply_memory_operations',
    ):
        monkeypatch.setattr(api.Memories, method, getattr(sql, method))
    local = AsyncMock()
    monkeypatch.setattr(api, 'ASYNC_VECTOR_DB_CLIENT', local)
    remote = AsyncMock(return_value={'status': True})
    monkeypatch.setattr(relrag_private, 'private_request', remote)
    embed = AsyncMock(return_value=[0.5, 1.0])
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(EMBEDDING_FUNCTION=embed)), state=SimpleNamespace())
    return SimpleNamespace(
        user=user, row=row, sql=sql, local=local, remote=remote, req=req, embed=embed, payload=user.model_dump()
    )


async def test_manual_and_tool_writes_share_owner_and_send_only_vectors(ctx):
    await api.add_memory(ctx.req, api.AddMemoryForm(content=ctx.row.content), ctx.user)
    await api.update_memory_by_id(ctx.row.id, ctx.req, api.MemoryUpdateModel(path=ctx.row.path), ctx.user)
    for call in ctx.remote.await_args_list:
        assert call.args == (ctx.user, 'PUT', 'memories')
        assert call.kwargs['json'] == {
            'items': [{'id': 'one', 'vector': [0.5, 1.0]}],
            'delete_ids': [],
            'replace_all': False,
        }
    assert ctx.remote.await_count == 2
    ctx.sql.apply_memory_operations.return_value = [{'status': 'deleted', 'id': 'one', 'user_id': 'alice'}]
    result = json.loads(await builtin.update_memory([{'action': 'remove', 'id': 'one'}], ctx.req, ctx.payload))
    assert result[0]['status'] == 'deleted'
    assert ctx.remote.await_args.kwargs['json'] == {'items': [], 'delete_ids': ['one'], 'replace_all': False}
    assert await api.delete_memory_by_user_id(ctx.req, ctx.user, db=None)
    assert ctx.remote.await_args.kwargs['json'] == {'items': [], 'delete_ids': [], 'replace_all': True}
    assert not ctx.local.mock_calls


async def test_batch_coalesces_moves_and_deletions_in_one_request(ctx):
    ctx.sql.apply_memory_operations.return_value = [
        {'status': 'updated', 'memory': ctx.row},
        {'status': 'updated', 'memory': ctx.row},
        {'status': 'updated', 'memory': memory('alice', 'two')},
        {'status': 'deleted', 'id': 'two', 'user_id': 'alice'},
    ]
    form = api.UpdateMemoriesForm(operations=[{'action': 'remove', 'id': 'two'}])
    await api.update_memories(ctx.req, form, ctx.user)
    ctx.remote.assert_awaited_once_with(
        ctx.user,
        'PUT',
        'memories',
        json={'items': [{'id': 'one', 'vector': [0.5, 1.0]}], 'delete_ids': ['two'], 'replace_all': False},
    )
    assert not ctx.local.mock_calls


async def test_query_and_tool_only_return_current_owned_sql_rows_above_threshold(ctx):
    ctx.sql.get_memories_by_user_id.return_value = [ctx.row, memory('alice', 'weak')]
    ctx.remote.return_value = {
        'data': [
            {'id': 'foreign', 'score': 1.0},
            {'id': 'deleted', 'score': 0.95},
            {'id': 'one', 'score': 0.8},
            {'id': 'weak', 'score': 0.1},
        ]
    }
    result = await api.query_memory(ctx.req, api.QueryMemoryForm(content='question', k=5), ctx.user)
    ctx.remote.assert_awaited_once_with(
        ctx.user,
        'POST',
        'memories/search',
        json={'vector': [0.5, 1.0], 'limit': 5},
    )
    assert result.ids == [['one']] and result.distances == [[0.8]]
    assert result.documents == [['my/path\ncontent-one']]
    assert result.metadatas[0][0]['type'] == 'context'
    tool = json.loads(
        await builtin.search_memories('question', path='my/path', __request__=ctx.req, __user__=ctx.payload)
    )
    assert [m['id'] for m in tool] == ['one']
    assert ctx.remote.await_count == 2
    assert not ctx.local.mock_calls


async def test_admin_rebuild_uses_each_subject_and_skips_empty_unlinked_account(ctx, monkeypatch):
    bob = owner('bob')
    local = owner('local').model_copy(update={'oauth': None})
    monkeypatch.setattr(api.Users, 'get_users', AsyncMock(return_value={'users': [ctx.user, bob, local]}))
    ctx.sql.get_memories.return_value = [ctx.row]
    ctx.embed.return_value = [[0.5, 1.0]]
    report = await api.reindex_memories_from_vector_db(ctx.req, owner('admin'))
    assert report['total_memories'] == 1
    assert [c.args[0].id for c in ctx.remote.await_args_list] == ['alice', 'bob']
    full, empty = [c.kwargs['json'] for c in ctx.remote.await_args_list]
    assert full['replace_all'] and full['items'] == [{'id': 'one', 'vector': [0.5, 1.0]}]
    assert empty == {'replace_all': True, 'items': [], 'delete_ids': []}
    assert not ctx.local.mock_calls


async def test_failed_sql_read_is_not_treated_as_clear(ctx):
    ctx.sql.get_memories.return_value = None
    ctx.sql.get_memories_by_user_id.return_value = None
    with pytest.raises(HTTPException) as error:
        await api.reindex_memories_from_vector_db(ctx.req, owner('admin'))
    assert error.value.status_code == 503
    with pytest.raises(HTTPException):
        await api.reset_memory_from_vector_db(ctx.req, ctx.user)
    ctx.remote.assert_not_awaited()
    assert not ctx.local.mock_calls


async def test_rebuild_never_clears_before_embedding_or_accepts_false_success(ctx):
    ctx.embed.side_effect = RuntimeError('upstream unavailable')
    with pytest.raises(HTTPException) as error:
        await api.reset_memory_from_vector_db(ctx.req, ctx.user)
    assert error.value.status_code == 503
    ctx.remote.assert_not_awaited()
    ctx.embed.side_effect = None
    ctx.embed.return_value = [[0.5, 1.0]]
    ctx.remote.return_value = {'status': False}
    with pytest.raises(HTTPException) as error:
        await api.reset_memory_from_vector_db(ctx.req, ctx.user)
    assert error.value.status_code == 502
    assert not ctx.local.mock_calls


async def test_dimension_mismatch_rebuilds_only_owner(ctx):
    ctx.remote.side_effect = [HTTPException(409, 'dimension_mismatch'), {'status': True}]
    ctx.embed.side_effect = [[0.5, 1.0], [[0.5, 1.0]]]
    await api.add_memory(ctx.req, api.AddMemoryForm(content='test'), ctx.user)
    assert [call.kwargs['json']['replace_all'] for call in ctx.remote.await_args_list] == [False, True]
    ctx.sql.get_memories_by_user_id.assert_awaited_with('alice')
    assert not ctx.local.mock_calls


async def test_chat_memory_propagates_unavailable_search(ctx):
    ctx.remote.side_effect = HTTPException(503, 'temporarily offline')
    with pytest.raises(KnowledgeSearchUnavailable) as error:
        await add_memory_context(ctx.req, {'messages': [{'role': 'user', 'content': 'question'}]}, ctx.user)
    assert error.value.status_code == 503
    with pytest.raises(KnowledgeSearchUnavailable):
        await builtin.search_memories('question', __request__=ctx.req, __user__=ctx.payload)
    assert not ctx.local.mock_calls


@pytest.mark.parametrize('data', [None, [{'id': 'one', 'score': True}], [{'id': 'one', 'score': float('nan')}]])
async def test_malformed_memory_hits_do_not_fall_back_to_local_search(ctx, data):
    ctx.remote.return_value = {'data': data}
    with pytest.raises(KnowledgeSearchUnavailable) as error:
        await api.query_memory(ctx.req, api.QueryMemoryForm(content='question'), ctx.user)
    assert error.value.status_code == 502
    assert not ctx.local.mock_calls


async def test_missing_subject_or_permission_stops_before_sql_write(ctx):
    unlinked = ctx.user.model_copy(update={'oauth': None})
    with pytest.raises(HTTPException) as error:
        await api.add_memory(ctx.req, api.AddMemoryForm(content='test'), unlinked)
    assert error.value.status_code == 403
    api.has_permission.return_value = False
    with pytest.raises(HTTPException) as denied:
        await api.delete_memory_by_id('one', ctx.req, ctx.user, db=None)
    assert denied.value.status_code == 403
    ctx.sql.insert_new_memory.assert_not_awaited()
    ctx.sql.delete_memory_by_id_and_user_id.assert_not_awaited()
    ctx.remote.assert_not_awaited()


async def test_native_memory_route_is_unchanged_when_disabled(ctx, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', False)
    ctx.local.search.return_value = api.SearchResult(
        ids=[['one']],
        documents=[['my/path\ncontent-one']],
        metadatas=[[{'native': True}]],
        distances=[[0.8]],
    )
    result = await api.query_memory(ctx.req, api.QueryMemoryForm(content='test'), ctx.user)
    assert result == ctx.local.search.return_value
    ctx.sql.get_memories_by_user_id.assert_awaited_once_with(ctx.user.id)
    await api.add_memory(ctx.req, api.AddMemoryForm(content='test'), ctx.user)
    assert ctx.local.upsert.await_args.kwargs['collection_name'] == 'user-memory-alice'
    await api.delete_memory_by_id('one', ctx.req, ctx.user, db=None)
    ctx.local.delete.assert_awaited_once_with(collection_name='user-memory-alice', ids=['one'])
    ctx.remote.assert_not_awaited()


@pytest.mark.parametrize('threshold,expected', [(0.0, ['one', 'weak']), (0.5, ['one'])])
async def test_switching_back_filters_obsolete_local_vectors(ctx, monkeypatch, threshold, expected):
    settings = {relrag_private.STORAGE_CONFIG_KEY: 'openwebui', 'rag.relevance_threshold': threshold}
    monkeypatch.setattr(api.Config, 'get', AsyncMock(side_effect=settings.get))
    rows = [ctx.row, memory('alice', 'changed'), memory('alice', 'weak'), memory('bob', 'foreign')]
    ctx.sql.get_memories_by_user_id.side_effect = [rows + [memory('alice', 'deleted')], rows]
    ctx.local.search.return_value = api.SearchResult(
        ids=[['deleted', 'changed', 'foreign', 'one', 'weak']],
        documents=[
            [
                'my/path\ncontent-deleted',
                'old value',
                'my/path\ncontent-foreign',
                'my/path\ncontent-one',
                'my/path\ncontent-weak',
            ]
        ],
        metadatas=[[{'path': 'old path'}] * 5],
        distances=[[1.0, 0.98, 0.9, 0.7, 0.1]],
    )
    result = await api.query_memory(ctx.req, api.QueryMemoryForm(content='question', k=5), ctx.user)
    assert result.ids == [expected]
    assert result.documents == [[f'my/path\ncontent-{mid}' for mid in expected]]
    assert result.distances == [[0.7, 0.1][: len(expected)]]
    assert all(meta['path'] == 'my/path' for meta in result.metadatas[0])
    ctx.remote.assert_not_awaited()


async def test_switching_back_cannot_return_native_documents_without_ids(ctx, monkeypatch):
    settings = {relrag_private.STORAGE_CONFIG_KEY: 'openwebui'}
    monkeypatch.setattr(api.Config, 'get', AsyncMock(side_effect=settings.get))
    ctx.local.search.return_value = api.SearchResult(
        ids=None,
        documents=[['removed']],
        metadatas=None,
        distances=[[1.0]],
    )
    result = await api.query_memory(ctx.req, api.QueryMemoryForm(content='question'), ctx.user)
    assert result.ids == result.documents == result.metadatas == result.distances == [[]]


async def test_memory_write_uses_one_backend_until_the_next_request(ctx, monkeypatch):
    settings = {relrag_private.STORAGE_CONFIG_KEY: 'openwebui'}
    monkeypatch.setattr(api.Config, 'get', AsyncMock(side_effect=settings.get))

    async def switch_during_embedding(*args, **kwargs):
        settings[relrag_private.STORAGE_CONFIG_KEY] = 'relrag'
        return [0.5, 1.0]

    ctx.embed.side_effect = switch_during_embedding
    await api.add_memory(ctx.req, api.AddMemoryForm(content='test'), ctx.user)
    ctx.local.upsert.assert_awaited_once()
    ctx.remote.assert_not_awaited()

    new_request = SimpleNamespace(state=SimpleNamespace(), app=ctx.req.app)
    await api.add_memory(new_request, api.AddMemoryForm(content='still test'), ctx.user)
    ctx.remote.assert_awaited_once()
    ctx.local.upsert.assert_awaited_once()


async def test_invalid_saved_mode_never_writes_a_memory(ctx, monkeypatch):
    monkeypatch.setattr(api.Config, 'get', AsyncMock(return_value='broken-provider'))
    with pytest.raises(HTTPException) as error:
        await api.add_memory(ctx.req, api.AddMemoryForm(content='test'), ctx.user)
    assert error.value.status_code == 503
    ctx.sql.insert_new_memory.assert_not_awaited()
    ctx.remote.assert_not_awaited()
    assert not ctx.local.mock_calls


@pytest.mark.parametrize('only', [False, True])
async def test_folder_memory_keeps_native_acl_and_private_vectors_stay_personal(ctx, monkeypatch, only):
    folder = SimpleNamespace(id='project', data={'memory': 'folder'} if only else {})
    monkeypatch.setattr(api, 'get_memory_folder', AsyncMock(return_value=folder))
    shared = memory('bob', 'shared').model_copy(update={'folder_id': folder.id})
    ctx.sql.get_chat_memories.return_value = [shared] if only else [ctx.row, shared]
    ctx.remote.return_value = {'data': [{'id': 'one', 'score': 0.9}]}
    ctx.local.search.return_value = api.SearchResult(
        ids=[['shared', 'hidden']],
        documents=[['shared text', 'foreign text']],
        metadatas=[[{'folder_id': folder.id}, {'folder_id': 'other'}]],
        distances=[[0.8, 0.95]],
    )
    result = await api.query_memory(ctx.req, api.QueryMemoryForm(content='query', k=5, folder_id=folder.id), ctx.user)
    assert result.ids == ([['shared']] if only else [['one', 'shared']])
    ctx.sql.get_chat_memories.assert_awaited_once_with(ctx.user.id, folder.id, folder_only=only)
    ctx.local.search.assert_awaited_once_with(
        collection_name='user-memory-bob', vectors=[[0.5, 1.0]], filter={'folder_id': folder.id}, limit=5
    )
    if only:
        ctx.remote.assert_not_called()
    else:
        ctx.remote.assert_awaited_once_with(
            ctx.user, 'POST', 'memories/search', json={'vector': [0.5, 1.0], 'limit': 5}
        )


async def test_mixed_batch_never_sends_a_coauthors_folder_memory_to_relrag(ctx):
    ctx.sql.apply_memory_operations.return_value = [
        {'status': 'deleted', 'user_id': 'bob', 'folder_id': 'project', 'id': 'shared'},
        {'status': 'deleted', 'user_id': 'alice', 'folder_id': None, 'id': 'one'},
    ]
    form = api.UpdateMemoriesForm(operations=[{'action': 'remove', 'id': mid} for mid in ('shared', 'one')])
    await api.update_memories(ctx.req, form, ctx.user)
    ctx.local.delete.assert_awaited_once_with(collection_name='user-memory-bob', ids=['shared'])
    ctx.remote.assert_awaited_once_with(
        ctx.user, 'PUT', 'memories', json={'items': [], 'delete_ids': ['one'], 'replace_all': False}
    )
