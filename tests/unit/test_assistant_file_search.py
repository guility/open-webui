"""Exercise both the native tool and the inline RAG path with individual model files."""

import json
import os
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault('WEBUI_SECRET_KEY', secrets.token_hex(32))

from open_webui.models.files import Files
from open_webui.retrieval import external, relrag_chat, relrag_obo, utils
from open_webui.retrieval.relrag_citations import passage_metadata
from open_webui.tools import builtin
from open_webui.utils import middleware, tools

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
USER = dict(id='me', email='me@example.test', name='User', role='user', last_active_at=0, updated_at=0, created_at=0)
REF = {'type': 'file', 'id': 'doc', 'name': 'Guide.pdf', 'knowledge_id': 'kb'}


@pytest.fixture
def ctx(monkeypatch):
    doc = SimpleNamespace(
        id='doc', filename='Guide.pdf', user_id='me', meta={'relrag_managed': True}, data={'content': 'full text'}
    )
    kb = SimpleNamespace(id='kb', name='Manuals', meta={'source': 'external'})
    passage = passage_metadata(
        'kb',
        doc.id,
        doc.filename,
        {
            'chunk_id': 'page-2',
            'location': {'version': 1, 'type': 'pdf_page', 'page': 2},
        },
    )
    local = AsyncMock(return_value=None)
    resolve = AsyncMock(return_value=(True, kb))
    search = AsyncMock(
        return_value={
            'documents': [['second page']],
            'metadatas': [[{**passage, 'external': True}]],
            'distances': [[0.1]],
        }
    )
    monkeypatch.setattr(Files, 'get_file_by_id', AsyncMock(return_value=doc))
    monkeypatch.setattr(Files, 'get_owner_ids_by_file_ids', AsyncMock(return_value={'doc': 'me'}))
    monkeypatch.setattr(Files, 'get_file_metadatas_by_ids', AsyncMock(return_value=[]))
    monkeypatch.setattr(builtin.Groups, 'get_groups_by_member_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(utils, 'filter_accessible_collections', AsyncMock(return_value=['file-doc']))
    monkeypatch.setattr(utils, 'query_collection', local)
    monkeypatch.setattr(external, 'resolve_relrag_file_knowledge', resolve, raising=False)
    monkeypatch.setattr(external, 'retrieve_external_knowledge', search)
    monkeypatch.setattr(utils, 'retrieve_external_knowledge', search)
    monkeypatch.setattr(
        middleware.Config, 'get_many', AsyncMock(return_value={'rag.enable_hybrid_search': False, 'rag.top_k': 3})
    )
    monkeypatch.setattr(middleware.Config, 'get', AsyncMock(return_value=False))
    monkeypatch.setattr(middleware, 'generate_queries', AsyncMock(return_value={}))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                RERANKING_FUNCTION=None,
                EMBEDDING_FUNCTION=AsyncMock(),
            )
        )
    )
    return SimpleNamespace(request=request, local=local, resolve=resolve, search=search, doc=doc, kb=kb)


async def inline(ctx, ref):
    body = {'metadata': {'files': [ref]}, 'model': 'q', 'messages': [{'role': 'user', 'content': 'question'}]}
    _, result = await middleware.chat_completion_files_handler(
        ctx.request, body, {'__event_emitter__': AsyncMock()}, SimpleNamespace(**USER)
    )
    return result['sources']


async def native(ctx, ref):
    attached = await tools.get_attached_knowledge(
        {'info': {'user_id': 'me', 'meta': {'knowledge': [ref]}}}, {}, SimpleNamespace(**USER)
    )
    return json.loads(
        await builtin.query_knowledge_files(
            'question', __request__=ctx.request, __user__=USER, __model_knowledge__=attached
        )
    )


async def test_model_file_needs_model_ownership_or_read_access(ctx, monkeypatch):
    user = SimpleNamespace(**USER)
    model = {'info': {'user_id': 'creator', 'meta': {'knowledge': [REF]}}}
    read = AsyncMock(return_value=False)
    monkeypatch.setattr(tools, 'has_access_to_file', read)
    assert await tools.get_attached_knowledge(model, {}, user) == []
    Files.get_owner_ids_by_file_ids.assert_awaited_once_with(['doc'])
    read.assert_awaited_once_with('doc', 'read', user)
    read.return_value = True
    assert await tools.get_attached_knowledge(model, {}, user) == [{**REF, 'source': 'model'}]


async def test_tool_shares_result_limit_between_attached_files(ctx, monkeypatch):
    async def lookup(file_id):
        return SimpleNamespace(id=file_id, meta={'relrag_managed': True})

    async def search(*args, file_id, **kwargs):
        hits = range(5 if file_id == 'doc' else 1)
        return {
            'documents': [[f'{file_id}-{i}' for i in hits]],
            'metadatas': [[passage_metadata('kb', file_id, 'Same.pdf', {'chunk_id': str(i)}) for i in hits]],
            'distances': [[0.01 for i in hits]],
        }

    monkeypatch.setattr(Files, 'get_file_by_id', lookup)
    ctx.search.side_effect = search
    rows = json.loads(
        await builtin.query_knowledge_files(
            'question',
            count=5,
            __request__=ctx.request,
            __user__=USER,
            __model_knowledge__=[REF, {**REF, 'id': 'other'}],
        )
    )
    assert [row['citation_key'] for row in rows] == ['kb:doc:0', 'kb:other:0', 'kb:doc:1', 'kb:doc:2', 'kb:doc:3']


@pytest.mark.parametrize('route', [native, inline])
@pytest.mark.parametrize('bypass', [True, False])
async def test_managed_file_search_is_scoped_and_citable(ctx, route, bypass):
    middleware.Config.get.return_value = bypass
    results = await route(ctx, REF.copy())
    ctx.local.assert_not_awaited()
    ctx.resolve.assert_awaited_once()
    assert ctx.resolve.await_args.args[0]['knowledge_id'] == 'kb'
    ctx.search.assert_awaited_once()
    assert ctx.search.await_args.args[1] == ctx.kb
    assert ctx.search.await_args.kwargs['file_id'] == 'doc'
    if route is native:
        assert results[0]['content'] == 'second page'
        results = middleware.get_citation_source_from_tool_result('query_knowledge_files', {}, json.dumps(results))
    assert results[0]['document'] == ['second page']
    assert results[0]['metadata'][0]['citation_key'] == 'kb:doc:page-2'


@pytest.mark.parametrize('route', [native, inline])
async def test_invalid_scope_cannot_fall_back_to_local_or_the_entire_collection(ctx, route):
    ctx.resolve.return_value = (True, None)
    assert await route(ctx, REF.copy()) == []
    ctx.resolve.assert_awaited_once()
    ctx.search.assert_not_awaited()
    ctx.local.assert_not_awaited()


@pytest.mark.parametrize('route', [native, inline])
async def test_local_file_still_uses_its_own_vector_collection(ctx, route):
    ctx.doc.meta = {}
    ctx.resolve.return_value = (False, None)
    await route(ctx, {'type': 'file', 'id': ctx.doc.id})
    ctx.search.assert_not_awaited()
    ctx.local.assert_awaited_once()
    assert set(ctx.local.await_args.kwargs['collection_names']) == {'file-doc'}


async def test_explicit_full_context_uses_verified_remote_content(ctx, monkeypatch):
    passages = AsyncMock(return_value={'passages': [{'chunk_id': 'c1', 'start': 0}]})
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', passages)
    content = AsyncMock(return_value='indexed text')
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', content)
    ref = {**REF, 'context': 'full', 'file': {'data': {'content': 'untrusted'}}}
    result = await inline(ctx, ref)
    assert result[0]['document'] == ['indexed text']
    assert 'file' not in result[0]['source']
    content.assert_awaited_once_with('doc', SimpleNamespace(**USER))
    passages.assert_awaited_once_with(
        'doc',
        SimpleNamespace(**USER),
        'passages',
        window={'start': 0, 'end': len('indexed text'), 'knowledge_id': 'kb'},
    )
    assert result[0]['metadata'][0]['citation_key'] == 'kb:doc:c1'
    passages.return_value = None
    with pytest.raises(external.KnowledgeSearchUnavailable) as error:
        await inline(ctx, ref)
    assert error.value.status_code == 404
    ctx.local.assert_not_awaited()
    ctx.search.assert_not_awaited()
    content.return_value = None
    with pytest.raises(external.KnowledgeSearchUnavailable) as error:
        await inline(ctx, ref)
    assert error.value.status_code == 404
    content.side_effect = RuntimeError('secret details')
    with pytest.raises(external.KnowledgeSearchUnavailable) as error:
        await inline(ctx, ref)
    assert error.value.status_code == 503 and 'secret' not in error.value.detail


async def test_local_inline_content_without_file_id_needs_no_lookup(ctx):
    item = {'type': 'file', 'context': 'full', 'name': 'Pasted text', 'file': {'data': {'content': 'from clipboard'}}}
    result = await inline(ctx, item)
    assert result[0]['document'] == ['from clipboard']
    ctx.resolve.assert_not_awaited()
    ctx.local.assert_not_awaited()
    ctx.search.assert_not_awaited()


async def test_private_model_file_only_uses_owners_chat_scope(ctx, monkeypatch):
    ctx.doc.meta = {'relrag_chat': True}
    ref = {'id': 'doc', 'type': 'file'}
    search = AsyncMock(return_value={'data': [{'chunk_id': 'c', 'content': 'private text', 'score': 1.0}]})
    monkeypatch.setattr(relrag_chat, 'private_request', search)
    result = await native(ctx, ref)
    assert result[0]['citation_key'] == 'chat-file-doc:doc:c'
    assert result[0]['content'] == 'private text'
    assert search.await_args.args[2] == 'chat-files/doc/search'
    ctx.doc.user_id = 'other'
    assert await native(ctx, ref) == []
    search.assert_awaited_once()
    ctx.resolve.assert_not_awaited()
    ctx.search.assert_not_awaited()
    ctx.local.assert_not_awaited()


async def test_legacy_pipeline_preserves_file_identity_even_with_a_collection_name(ctx, monkeypatch):
    ref = {**REF, 'collection_name': 'file-doc'}
    model = {'id': 'q', 'info': {'user_id': 'me', 'meta': {'knowledge': [ref]}}}
    ctx.request.state = SimpleNamespace()
    ctx.request.app.state.MODELS = {'q': model}
    monkeypatch.setattr(middleware, 'get_event_emitter', AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(middleware, 'get_event_call', AsyncMock())
    monkeypatch.setattr(middleware, 'get_system_oauth_token', AsyncMock())
    inlet = AsyncMock(side_effect=RuntimeError('stop at the pipeline boundary'))
    monkeypatch.setattr(middleware, 'process_pipeline_inlet_filter', inlet)
    with pytest.raises(RuntimeError, match='stop at the pipeline boundary'):
        await middleware.process_chat_payload(
            ctx.request,
            {'model': 'q', 'messages': [{'role': 'user', 'content': 'question'}]},
            SimpleNamespace(**USER),
            {'params': {'function_calling': 'legacy'}},
            model,
        )
    assert inlet.await_args.args[1]['files'] == [ref]
