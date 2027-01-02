"""Failures must stop managed retrieval and keep the original ACL on every view."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))
from open_webui import config
from open_webui.models.knowledge import Knowledges
from open_webui.retrieval import external, relrag_obo
from open_webui.routers import files
from open_webui.tools import builtin
from open_webui.utils import middleware

pytestmark = pytest.mark.unit
USER = dict(id='me', email='me@example.test', name='User', role='user', last_active_at=0, updated_at=0, created_at=0)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['timeout', 429, 503])
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
async def test_outage_stops_attachment_and_native_tool_even_after_a_hit(monkeypatch, failure, provider):
    upstream = httpx.Request('POST', 'https://example.test/search')
    client = AsyncMock()
    if failure == 'timeout':
        client.post.side_effect = httpx.ReadTimeout('timeout', request=upstream)
    else:
        client.post.return_value = httpx.Response(failure, request=upstream)

    async def search(connection, kb, query, count, user):
        if query == 'first':
            return [{'metadata': {'citation_key': 'one'}, 'content': 'partial', 'distance': 0.1}]
        await external._search_response(client, str(upstream.url), {}, {})
        return []

    monkeypatch.setattr(external, '_retrieve_' + provider, search)
    monkeypatch.setattr(external, '_get_external_connection', AsyncMock(return_value={'provider': provider}))
    kb = SimpleNamespace(
        id='kb',
        user_id='me',
        name='test',
        meta={'source': 'external', 'external': {'connection_id': 'one', 'provider': provider}},
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(RERANKING_FUNCTION=None)))
    monkeypatch.setattr(Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=kb))
    monkeypatch.setattr(builtin.Groups, 'get_groups_by_member_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(
        middleware.Config, 'get_many', AsyncMock(return_value={'rag.enable_hybrid_search': False, 'rag.top_k': 3})
    )
    monkeypatch.setattr(middleware.Config, 'get', AsyncMock(return_value=False))
    monkeypatch.setattr(
        middleware,
        'generate_queries',
        AsyncMock(return_value={'choices': [{'message': {'content': json.dumps({'queries': ['first', 'second']})}}]}),
    )
    selected = [{'type': 'collection', 'id': 'kb'}]
    body = {'metadata': {'files': selected}, 'model': 'q', 'messages': [{'role': 'user', 'content': 'question'}]}
    emitter = AsyncMock()
    with pytest.raises(external.KnowledgeSearchUnavailable, match='Повторите'):
        await middleware.chat_completion_files_handler(
            request, body, {'__event_emitter__': emitter}, SimpleNamespace(**USER)
        )
    assert not any(call.args[0]['data']['action'] == 'sources_retrieved' for call in emitter.await_args_list)
    with pytest.raises(external.KnowledgeSearchUnavailable):
        await builtin.query_knowledge_files('second', __request__=request, __user__=USER, __model_knowledge__=selected)
    client.post.side_effect = None
    client.post.return_value = httpx.Response(200, json={'data': []}, request=upstream)
    assert (
        json.loads(
            await builtin.query_knowledge_files(
                'second', __request__=request, __user__=USER, __model_knowledge__=selected
            )
        )
        == []
    )
    ok = await external.retrieve_external_knowledge(request, kb, ['first', 'second'], 3, user=USER)
    assert ok['documents'] == [['partial']]


@pytest.mark.asyncio
@pytest.mark.parametrize('view', ['status', 'preview'])
async def test_derivatives_obey_file_access(monkeypatch, view):
    file = SimpleNamespace(path='s3://bucket/blobs/' + 'a' * 64, user_id='owner')
    monkeypatch.setattr(files.Files, 'get_file_by_id', AsyncMock(return_value=file))
    monkeypatch.setattr(files, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(files, 'has_access_to_file', AsyncMock(return_value=False))
    read = AsyncMock(return_value=b'proxy' if view == 'preview' else {'status': 'ready'})
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', read)
    with pytest.raises(HTTPException) as denied:
        await files.get_relrag_view('file', view, SimpleNamespace(**USER), None)
    assert denied.value.status_code == 404
    read.assert_not_called()
    await files.get_relrag_view('file', view, SimpleNamespace(id='owner', role='user'), None)
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_read_window_and_model_numbering(monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(config, 'S3_BUCKET_NAME', 'bucket')
    payload = {'passages': [{'content': 'same', 'location': {'block': i}, 'chunk_id': str(i)} for i in [2, 3]]}
    read = AsyncMock(return_value=payload)
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', read)
    result = {'id': 'file', 'filename': 'sample.txt', 'knowledge_id': 'other'}
    await builtin._attach_relrag_passages(
        result,
        SimpleNamespace(id='file', path='s3://bucket/blobs/' + 'a' * 64),
        USER,
        [{'type': 'collection', 'id': 'kb'}],
        5,
        15,
    )
    assert read.await_args.kwargs['window'] == {'knowledge_id': 'kb', 'start': 5, 'end': 15}
    sources = middleware.get_citation_source_from_tool_result('view_knowledge_file', {}, json.dumps(result))
    assert [s['metadata'][0]['citation_key'] for s in sources] == ['kb:file:2', 'kb:file:3']
    ids = {}
    context = middleware.get_source_context(sources + sources, ids)
    assert (
        ids == {middleware.PARAGRAPH_IDS_KEY: {}, 'kb:file:2': 1, 'kb:file:3': 2}
        and context.count('name="sample.txt"') == 4
    )
    assert [
        h['metadata']['citation_key']
        for h in external._merge_passages(
            [[{'metadata': {'citation_key': k}} for k in row] for row in [('a', 'b'), ('c', 'a')]], 3
        )
    ] == ['a', 'c', 'b']


@pytest.mark.asyncio
async def test_chat_collection_limits_tools_and_does_not_grant_arbitrary_file_access(monkeypatch):
    from open_webui.models.files import Files
    from open_webui.utils.tools import get_attached_knowledge

    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', True)
    selected = [{'type': 'collection', 'id': 'chosen', 'name': 'A'}]
    data = {'files': selected + [{'type': 'file', 'id': 'untrusted'}]}
    monkeypatch.setattr(Files, 'get_owner_ids_by_file_ids', AsyncMock(return_value={}))
    assert await get_attached_knowledge({}, data, SimpleNamespace(**USER)) == [{**selected[0], 'source': 'chat'}]
    monkeypatch.setattr(builtin.Groups, 'get_groups_by_member_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(Files, 'get_file_by_id', AsyncMock(return_value=SimpleNamespace(id='untrusted', user_id='me')))
    monkeypatch.setattr(
        Knowledges, 'get_knowledges_by_file_id', AsyncMock(return_value=[SimpleNamespace(id='other', user_id='me')])
    )
    get_text = AsyncMock()
    monkeypatch.setattr(builtin, '_get_knowledge_tool_file_content', get_text)
    result = await builtin.view_file('untrusted', __request__=object(), __user__=USER, __files__=selected)
    assert 'error' in json.loads(result)
    get_text.assert_not_called()
