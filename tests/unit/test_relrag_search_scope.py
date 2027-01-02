"""Shared collection invariants for attachments, native tools and admin configuration."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from open_webui import config
from open_webui.models.knowledge import Knowledges
from open_webui.retrieval import external, relrag_obo
from open_webui.routers import knowledge
from open_webui.tools import builtin
from open_webui.utils import middleware

pytestmark = pytest.mark.unit

USER = dict(id='me', email='me@example.test', name='User', role='user', last_active_at=0, updated_at=0, created_at=0)
GATEWAY = 'https://gateway.test/v1'
API = 'https://relrag.test/api'
LOCATION = {'version': 1, 'type': 'spreadsheet_range', 'sheet': 'Data', 'range': 'A3:C3'}


def connection(provider='litellm', endpoint=None):
    return {
        'id': 'conn',
        'enabled': True,
        'provider': provider,
        'endpoint': endpoint or (GATEWAY if provider == 'litellm' else API),
        'auth_config': {'api_key': 'service'},
    }


def collection(provider='litellm'):
    return SimpleNamespace(
        id='kb',
        user_id='me',
        name='KB',
        meta={
            'source': 'external',
            'external': {'provider': provider, 'connection_id': 'conn', 'source': {'name': 'shared'}},
        },
    )


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setenv('RELRAG_LITELLM_URL', GATEWAY + '/')
    monkeypatch.setattr(config, 'RELRAG_API_URL', API)
    monkeypatch.setattr(knowledge, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(knowledge, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(knowledge, 'RELRAG_S3_COLLECTION_ID', 'shared')
    monkeypatch.setattr(external, 'RELRAG_S3_COLLECTION_ID', 'shared')
    monkeypatch.setattr(relrag_obo, 'get_openwebui_relrag_principal', lambda user: 'me')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', Mock(return_value='signed'))
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', AsyncMock())
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(side_effect=AssertionError('loaded full files')))
    monkeypatch.setattr(
        Knowledges, 'get_membership_file_names', AsyncMock(return_value={'a': 'same.xlsx', 'b': 'same.xlsx'})
    )
    monkeypatch.setattr(external, '_get_external_connection', AsyncMock(return_value=connection()))
    monkeypatch.setattr(external, '_search_response', AsyncMock(return_value={'data': [], 'results': []}))


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
async def test_read_grant_follows_kb_access_and_exact_file(managed, provider, monkeypatch):
    kb = collection(provider)
    kb.user_id = 'another'
    lookup = AsyncMock(return_value=False)
    monkeypatch.setattr(external.AccessGrants, 'has_access', lookup)
    for allowed in (False, True, False):
        lookup.return_value = allowed
        search = external.retrieve_external_knowledge_for_connection(
            None, kb, connection(provider), ['query'], 3, user=USER, file_id='a'
        )
        if allowed:
            await search
            relrag_obo.issue_openwebui_obo_assertion.assert_called_once_with('me', read_target=('shared', 'kb', 'a'))
        else:
            with pytest.raises(external.KnowledgeSearchUnavailable) as denied:
                await search
            assert denied.value.status_code == 403
    external._search_response.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
async def test_admin_bypass_only_when_enabled(managed, provider, monkeypatch):
    kb = collection(provider)
    kb.user_id = 'other'
    monkeypatch.setattr(external.AccessGrants, 'has_access', AsyncMock(return_value=False))
    for bypass in (False, True, False):
        monkeypatch.setattr(config, 'BYPASS_ADMIN_ACCESS_CONTROL', bypass)
        search = external.retrieve_external_knowledge_for_connection(
            None, kb, connection(provider), ['q'], 1, user={**USER, 'role': 'admin'}
        )
        if bypass:
            await search
        else:
            with pytest.raises(external.KnowledgeSearchUnavailable) as denied:
                await search
            assert denied.value.status_code == 403
    relrag_obo.issue_openwebui_obo_assertion.assert_called_once_with('me', read_target=('shared', 'kb', None))
    external._search_response.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_server_expanded_items_forward_their_folder(managed, monkeypatch):
    from open_webui.retrieval import utils

    kb = collection()
    kb.user_id = 'owner'
    folder = SimpleNamespace(id='folder', user_id='owner')
    entry = {'type': 'collection', 'id': 'kb'}
    monkeypatch.setattr(utils.Config, 'get_many', AsyncMock(return_value={}))
    monkeypatch.setattr(utils.AccessGrants, 'has_access', AsyncMock(return_value=False))
    monkeypatch.setattr(utils.Folders, 'get_folder_by_id', AsyncMock(return_value=folder))
    monkeypatch.setattr(utils.Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=kb))
    monkeypatch.setattr(utils, 'has_folder_access', AsyncMock(return_value=True))
    monkeypatch.setattr(utils, 'get_owner_accessible_folder_files', AsyncMock(return_value=[entry]))
    retrieve = AsyncMock(return_value={'documents': [['slide']], 'metadatas': [[{'external': True}]]})
    monkeypatch.setattr(utils, 'retrieve_external_knowledge', retrieve)

    async def lookup(item):
        return await utils.get_sources_from_items(
            None, [item], ['q'], None, 1, None, 1, 0, 0.5, False, user=SimpleNamespace(**USER)
        )

    assert not await lookup({**entry, 'folder_id': 'folder'})
    assert (await lookup({'type': 'folder', 'id': 'folder'}))[0]['document'] == ['slide']
    assert retrieve.await_args.kwargs['folder_id'] == 'folder'
    utils.has_folder_access.return_value = False
    assert not await lookup({'type': 'folder', 'id': 'folder'})
    retrieve.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
async def test_shared_folder_checks_reader_owner_and_exact_membership(managed, provider, monkeypatch):
    from open_webui.models.folders import Folders
    from open_webui.utils.access_control import files, folders

    kb = collection(provider)
    kb.user_id = 'owner'
    monkeypatch.setattr(external, '_get_external_connection', AsyncMock(return_value=connection(provider)))
    monkeypatch.setattr(config, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    monkeypatch.setattr(external.AccessGrants, 'has_access', AsyncMock(return_value=False))
    folder = SimpleNamespace(id='folder', user_id='owner')
    monkeypatch.setattr(Folders, 'get_folder_by_id', AsyncMock(return_value=folder))
    reader, owner = AsyncMock(), AsyncMock()
    monkeypatch.setattr(folders, 'has_folder_access', reader)
    monkeypatch.setattr(files, 'get_owner_accessible_folder_files', owner)
    for readable, entry, allowed in [
        (False, 'kb', False),
        (True, 'kb', True),
        (True, 'other', False),
        (True, None, False),
        (False, 'kb', False),
    ]:
        reader.return_value = readable
        owner.return_value = [{'type': 'collection', 'id': entry}] if entry else []
        search = external.retrieve_external_knowledge(None, kb, ['q'], 2, user=USER, folder_id='folder')
        if allowed:
            await search
        else:
            with pytest.raises(external.KnowledgeSearchUnavailable) as denied:
                await search
            assert denied.value.status_code == 403
    with pytest.raises(external.KnowledgeSearchUnavailable):
        await external.retrieve_external_knowledge(None, kb, ['q'], 2, user=USER)
    relrag_obo.issue_openwebui_obo_assertion.assert_called_once_with('me', read_target=('shared', 'kb', None))
    external._search_response.assert_awaited_once()


def hit(kb, file_id, chunk, provider='litellm'):
    attributes = {'knowledge_id': kb, 'external_ref_id': file_id, 'location': json.dumps(LOCATION), 'chunk_id': chunk}
    if provider == 'relrag':
        return {'content': 'text', 'metadata': attributes, 'location': attributes['location'], 'chunk_id': chunk}
    return {'content': [{'text': 'text'}], 'attributes': attributes, 'filename': 'incorrect.pdf'}


def assert_passages(items):
    assert [m['source'] for m in items] == ['kb:a:one', 'kb:a:two', 'kb:b:one']
    for meta in items:
        assert meta['source'] == meta['citation_key']
        assert meta['name'] == meta['source_file_name'] == 'same.xlsx'
        assert meta['location'] == LOCATION


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
@pytest.mark.parametrize(
    'options',
    [
        {},
        {'retrieval_mode': 'vector', 'use_query_instruction': False},
        {'retrieval_mode': 'hybrid', 'use_query_instruction': True, 'ef_search': 500},
    ],
)
async def test_search_options_keep_identity_and_kb_scope(managed, provider, options, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', None)
    external._get_external_connection.return_value = {**connection(provider), 'config': options}
    await external.retrieve_external_knowledge(None, collection(provider), ['query'], 5, user=USER)
    payload, headers = external._search_response.await_args.args[2:]
    expected = options or {'retrieval_mode': 'hybrid', 'use_query_instruction': True}
    assert payload['filters'] == {'knowledge_id': {'eq': 'kb'}}
    if provider == 'relrag':
        assert payload['candidate_limit'] == 100
        assert expected.items() <= payload.items()
        assert headers['Authorization'] == 'Bearer signed'
    else:
        assert payload['ranking_options'] == {'relrag': expected}
        assert headers == {'Authorization': 'Bearer service', 'X-API-Key': 'signed'}


@pytest.mark.asyncio
async def test_litellm_passthrough_separates_delegation_and_service_auth(managed, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_API_URL', GATEWAY.removesuffix('/v1'))
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'file-proxy')
    await external.retrieve_external_knowledge(None, collection(), ['query'], 5, user=USER)
    headers = external._search_response.await_args.args[3]
    assert headers == {
        'Authorization': 'Bearer service',
        'X-Pass-X-RelRAG-OBO': 'signed',
        'Cache-Control': 'no-cache, no-store',
        'X-Pass-Cache-Control': 'no-cache, no-store',
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
async def test_same_versioned_citation_survives_both_search_transports(managed, provider):
    citation = {
        'knowledge_id': 'kb', 'file_id': 'a', 'version_id': 'v1', 'element_id': 'e1',
        'location': LOCATION, 'href': '/v1/knowledge-bases/kb/files/a/versions/v1/elements/e1',
    }
    direct = provider == 'relrag'
    row = hit('kb', 'a', 'one', provider)
    (row if direct else row['attributes'])['citation'] = citation
    external._get_external_connection.return_value = connection(provider)
    external._search_response.return_value = {'results' if direct else 'data': [row]}
    data = await external.retrieve_external_knowledge(None, collection(provider), ['query'], 1, user=USER)
    meta = data['metadatas'][0][0]
    assert meta['citation'] == citation and meta['location'] == citation['location']
    for key, wrong in [('knowledge_id', 'other'), ('file_id', 'b'), ('version_id', 'v2'),
                       ('href', 'https://wrong.test'), ('location', {**LOCATION, 'range': 'B4'})]:
        (row if direct else row['attributes'])['citation'] = {**citation, key: wrong}
        with pytest.raises(external.KnowledgeSearchUnavailable) as invalid:
            await external.retrieve_external_knowledge(None, collection(provider), ['query'], 1, user=USER)
        assert invalid.value.status_code == 502


@pytest.mark.asyncio
async def test_regular_litellm_never_receives_relrag_options_or_assertion(managed):
    other = collection()
    other.meta['external']['source']['name'] = 'unrelated'
    external._get_external_connection.return_value = {
        **connection(endpoint=GATEWAY + '-other'),
        'config': {'retrieval_mode': 'fts', 'use_query_instruction': False},
    }
    await external.retrieve_external_knowledge(None, other, ['query'], 5, user=USER)
    payload, headers = external._search_response.await_args.args[2:]
    assert payload == {'query': 'query', 'max_num_results': 5}
    assert headers == {'Authorization': 'Bearer service'}
    relrag_obo.issue_openwebui_obo_assertion.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('registered', ['relrag', 'litellm'])
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
@pytest.mark.parametrize('writes', [True, False])
async def test_shared_index_always_checks_kb_and_file_once(managed, monkeypatch, registered, provider, writes):
    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', writes)
    external._get_external_connection.return_value = connection(provider)
    external._search_response.return_value = {
        'results' if provider == 'relrag' else 'data': [
            hit('kb', 'a', 'one', provider),
            hit('other', 'a', 'other-kb', provider),
            hit('kb', 'unknown', 'other-file', provider),
            hit('kb', 'a', 'two', provider),
            hit('kb', 'b', 'one', provider),
        ]
    }
    data = await external.retrieve_external_knowledge(
        None, collection(registered), ['one', 'two'], 5, user=USER, original_query='full'
    )
    requests = external._search_response.await_args_list
    assert [r.args[2]['query'] for r in requests] == ['full', 'one', 'two']
    assert all(r.args[2]['filters'] == {'knowledge_id': {'eq': 'kb'}} for r in requests)
    Knowledges.get_membership_file_names.assert_awaited_once_with('kb')
    Knowledges.get_files_by_id.assert_not_called()
    relrag_obo.sync_relrag_knowledge_memberships.assert_not_awaited()
    assert_passages(data['metadatas'][0])


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
async def test_file_scope_filters_before_ranking_and_after_gateway(managed, provider):
    external._get_external_connection.return_value = connection(provider)
    external._search_response.return_value = {
        'results' if provider == 'relrag' else 'data': [
            hit('kb', 'a', 'same-name', provider),
            hit('other', 'b', 'wrong-kb', provider),
            hit('kb', 'b', 'chosen', provider),
        ]
    }
    result = await external.retrieve_external_knowledge(
        None, collection(provider), ['one', 'two'], 1, user=USER, original_query='full', file_id='b'
    )
    calls = external._search_response.await_args_list
    assert [r.args[2]['query'] for r in calls] == ['full', 'one', 'two']
    expected = {'knowledge_id': {'eq': 'kb'}, 'external_ref_id': {'eq': 'b'}}
    assert all(r.args[2]['filters'] == expected for r in calls)
    assert [m['source'] for m in result['metadatas'][0]] == ['kb:b:chosen']
    assert result['metadatas'][0][0]['location'] == LOCATION


@pytest.mark.asyncio
async def test_file_scope_cannot_be_widened_to_whole_index(managed):
    for file_id in ('', 'missing'):
        result = await external.retrieve_external_knowledge(
            None, collection(), ['query'], 1, user=USER, file_id=file_id
        )
        assert not result['documents'][0]
    other = collection()
    other.meta['external']['source']['name'] = 'other'
    with pytest.raises(external.KnowledgeSearchUnavailable):
        await external.retrieve_external_knowledge(None, other, ['query'], 1, user=USER, file_id='b')
    external._search_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_bound_file_checks_membership_and_acl_even_if_file_is_readable(managed, monkeypatch):
    from open_webui.models.access_grants import AccessGrants

    kb = collection()
    kb.user_id = 'other'
    doc = SimpleNamespace(id='a', user_id='me', meta={'relrag_managed': True})
    user = SimpleNamespace(**USER)
    item = {'type': 'file', 'id': 'a', 'knowledge_id': 'kb'}
    parents = AsyncMock(return_value=[kb])
    monkeypatch.setattr(Knowledges, 'get_knowledges_by_file_id', parents)
    read = AsyncMock(return_value=False)
    monkeypatch.setattr(AccessGrants, 'has_access', read)
    resolve = external.resolve_relrag_file_knowledge
    assert await resolve(item, doc, user) == (True, None)
    read.assert_awaited_once_with(user_id='me', resource_type='knowledge', resource_id='kb', permission='read')
    read.return_value = True
    assert await resolve(item, doc, user) == (True, kb)
    assert await resolve({**item, 'knowledge_id': 'wrong'}, doc, user) == (True, None)
    assert await resolve({**item, 'collection': {'id': 'other'}}, doc, user) == (True, None)
    other = collection()
    other.id = 'other'
    legacy = {'type': 'file', 'id': 'a'}
    assert await resolve(legacy, doc, user) == (True, kb)
    parents.return_value = [kb, other]
    assert await resolve(legacy, doc, user) == (True, None)
    assert await resolve({**legacy, 'collection': {'id': 'other'}}, doc, user) == (True, other)
    parents.return_value = []
    assert await resolve(item, doc, user) == (True, None)
    assert await resolve(item, None, user) == (True, None)
    assert await resolve(legacy, SimpleNamespace(id='a', meta={}), user) == (False, None)


@pytest.mark.asyncio
async def test_unreadable_membership_is_not_an_empty_base(managed):
    Knowledges.get_membership_file_names.side_effect = RuntimeError('database unavailable')
    with pytest.raises(external.KnowledgeSearchUnavailable) as exc:
        await external.retrieve_external_knowledge(None, collection(), ['query'], 2, user=USER)
    assert exc.value.status_code == 503
    relrag_obo.sync_relrag_knowledge_memberships.assert_not_called()
    external._search_response.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'invalid',
    [
        None,
        connection('relrag', API + '-other'),
        connection('litellm', GATEWAY + '-other'),
        connection('qdrant'),
        {**connection(), 'enabled': False},
        {**connection(), 'auth_config': {}},
    ],
)
async def test_configuration_error_stops_search_before_any_delegation(managed, invalid):
    external._get_external_connection.return_value = invalid
    with pytest.raises(external.KnowledgeSearchUnavailable):
        await external.retrieve_external_knowledge(None, collection(), ['query'], 2, user=USER)
    external._search_response.assert_not_called()
    relrag_obo.issue_openwebui_obo_assertion.assert_not_called()
    relrag_obo.sync_relrag_knowledge_memberships.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'bad',
    [
        {'error': 'embedding failed'},
        {'data': [hit('kb', 'a', None)]},
        {'data': [hit('kb', 'a', '')]},
        {'data': None},
    ],
)
async def test_malformed_or_unaddressable_response_stops_generation(managed, bad):
    external._search_response.return_value = bad
    with pytest.raises(external.KnowledgeSearchUnavailable):
        await external.retrieve_external_knowledge(None, collection(), ['query'], 2, user=USER)


@pytest.mark.asyncio
async def test_only_one_exact_gateway_is_eligible_for_creation(managed, monkeypatch):
    other = {**connection(endpoint=GATEWAY + '-other'), 'id': 'other'}
    connections = AsyncMock(return_value=[other, connection()])
    monkeypatch.setattr(knowledge, '_get_external_connections', connections)
    meta = await knowledge._get_relrag_managed_knowledge_metadata()
    assert meta['external']['connection_id'] == 'conn'
    for connections.return_value in ([other], [connection(), {**connection(), 'id': 'duplicate'}]):
        with pytest.raises(HTTPException) as error:
            await knowledge._get_relrag_managed_knowledge_metadata()
        assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_identical_keys_for_chat_query_and_file_window(managed, monkeypatch):
    monkeypatch.setattr(Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=collection()))
    monkeypatch.setattr(builtin.Groups, 'get_groups_by_member_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(
        middleware.Config, 'get_many', AsyncMock(return_value={'rag.enable_hybrid_search': False, 'rag.top_k': 5})
    )
    monkeypatch.setattr(middleware.Config, 'get', AsyncMock(return_value=False))
    monkeypatch.setattr(middleware, 'generate_queries', AsyncMock(return_value={}))
    external._search_response.return_value = {
        'data': [hit('kb', 'a', 'one'), hit('kb', 'a', 'two'), hit('kb', 'b', 'one'), hit('kb', 'a', 'one')]
    }
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(RERANKING_FUNCTION=None)))
    selected = [{'type': 'collection', 'id': 'kb', 'name': 'KB'}]
    body = {'metadata': {'files': selected}, 'model': 'q', 'messages': [{'role': 'user', 'content': 'question'}]}
    _, result = await middleware.chat_completion_files_handler(
        request, body, {'__event_emitter__': AsyncMock()}, SimpleNamespace(**USER)
    )
    assert_passages(result['sources'][0]['metadata'])
    tool = await builtin.query_knowledge_files(
        'question', __request__=request, __user__=USER, __model_knowledge__=selected
    )
    assert_passages(json.loads(tool))
    query = middleware.get_citation_source_from_tool_result('query_knowledge_files', {}, tool)
    assert_passages([source['metadata'][0] for source in query])
    window = {
        'id': 'a',
        'knowledge_id': 'kb',
        'filename': 'same.xlsx',
        'relrag_passages': [{'chunk_id': 'one', 'content': 'view', 'location': json.dumps(LOCATION)}],
    }
    view = middleware.get_citation_source_from_tool_result('view_file', {}, json.dumps(window))
    assert view[0]['metadata'][0] == query[0]['metadata'][0]
    web = middleware.get_citation_source_from_tool_result('fetch_url', {'url': 'https://test.example'}, 'web')
    numbers = {}
    context = middleware.get_source_context([*result['sources'], *query, *view, *web], numbers)
    assert numbers == {
        middleware.PARAGRAPH_IDS_KEY: {},
        'kb:a:one': 1,
        'kb:a:two': 2,
        'kb:b:one': 3,
        'https://test.example': 4,
    }
    assert context.count('name="same.xlsx"') == 7


@pytest.mark.parametrize('location', [json.dumps(LOCATION), '{', '[]', [], 1, None])
def test_context_handles_json_or_malformed_saved_locations(location):
    meta = {'citation_key': 'kb:a:one', 'source': 'old', 'location': location}
    ids = {}
    context = middleware.get_source_context([{'metadata': [meta], 'document': ['text']}], ids)
    assert ids == {middleware.PARAGRAPH_IDS_KEY: {}, 'kb:a:one': 1}
    assert ('spreadsheet record' in context) == (location == json.dumps(LOCATION))


@pytest.mark.parametrize(
    'value',
    [
        {'type': 'pdf_page', 'page': 0},
        {'type': 'pptx_slide', 'slide': -1},
        {'type': 'docx_table_row', 'row': '2'},
        {'type': 'docx_paragraph', 'paragraph': True},
        {'type': 'text_block', 'block': 1, 'occurrence': 0},
        {'type': 'text_block', 'block': 1, 'quote': []},
        {'type': 'image_region', 'frame': 1, 'rect': [0, 0, 1, 2]},
        {**LOCATION, 'sheet': ' '},
        {**LOCATION, 'range': 'B3:A1'},
        {**LOCATION, 'range': 'A0'},
        {**LOCATION, 'range': 'XFE1'},
        {**LOCATION, 'range': 'B2:'},
        {**LOCATION, 'version': 2},
    ],
)
def test_unusable_location_does_not_drop_identity(value):
    from open_webui.retrieval.relrag_citations import passage_metadata

    data = passage_metadata('kb', 'f', 'name', {'chunk_id': 'chunk', 'location': {'version': 1, **value}})
    assert data['location'] is None and data['source'] == 'kb:f:chunk'


@pytest.mark.asyncio
async def test_read_only_scope_does_not_allow_model_tools_to_search_all_folders(monkeypatch):
    from open_webui.models.files import Files
    from open_webui.utils.tools import get_attached_knowledge

    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', False)
    monkeypatch.setattr(config, 'RELRAG_S3_COLLECTION_ID', 'shared')
    selected = [{'type': 'collection', 'id': 'kb', 'name': 'KB'}]
    monkeypatch.setattr(Files, 'get_owner_ids_by_file_ids', AsyncMock(return_value={}))
    assert await get_attached_knowledge({}, {'files': selected}, SimpleNamespace(**USER)) == [
        {**selected[0], 'source': 'chat'}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['pending', 'failed', 'retrying', 'ready'])
async def test_grep_uses_only_ready_text_in_mixed_kb(monkeypatch, state):
    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(config, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(builtin.Groups, 'get_groups_by_member_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=collection()))
    local = SimpleNamespace(id='local', filename='local.txt', path='local', data={'content': 'foo local'})
    indexed = SimpleNamespace(
        id='a', filename='a.txt', path='s3://bucket/blobs/' + 'a' * 64, data={'content': 'foo stale'}
    )
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[local, indexed]))
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', AsyncMock(return_value={'status': state}))
    read = AsyncMock(return_value='foo fresh')
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', read)
    output = await builtin.grep_knowledge_files(
        'foo', __request__=object(), __user__=USER, __model_knowledge__=[{'type': 'collection', 'id': 'kb'}]
    )
    assert 'foo local' in output and 'stale' not in output
    assert ('foo fresh' in output) == (state == 'ready')
    assert read.await_count == int(state == 'ready')


@pytest.mark.asyncio
async def test_admin_probe_cannot_read_or_mutate_shared_collection(managed, monkeypatch):
    Knowledges.get_membership_file_names.return_value = {}
    source = knowledge.ExternalKnowledgeSourceForm(name='shared')
    external._search_response.return_value = {'data': [hit('kb', 'a', 'one')]}
    response = await knowledge._get_external_source_test_result(
        None, {**connection(), 'name': 'test'}, source, 'query', 2, SimpleNamespace(id='me')
    )
    assert response['documents'] == []
    assert external._search_response.await_args.args[2]['filters'] == {'knowledge_id': {'eq': 'external-test'}}
    relrag_obo.sync_relrag_knowledge_memberships.assert_not_called()


@pytest.mark.asyncio
async def test_reject_gateway_replacement_before_saving_or_testing(managed, monkeypatch):
    monkeypatch.setattr(knowledge, '_get_external_connections', AsyncMock(return_value=[connection()]))
    monkeypatch.setattr(Knowledges, 'get_knowledge_bases', AsyncMock(return_value=[collection()]))
    persist = AsyncMock()
    monkeypatch.setattr(knowledge, '_set_external_connections', persist)
    form = knowledge.ExternalKnowledgeConnectionForm(name='other', provider='litellm', endpoint=GATEWAY + '-other')
    with pytest.raises(HTTPException) as error:
        await knowledge.update_external_knowledge_connection(None, 'conn', form, None)
    assert error.value.status_code == 503
    persist.assert_not_called()
    external._search_response.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['litellm', 'relrag'])
@pytest.mark.parametrize('mode,ef', [('vector', 250), ('hybrid', None), ('fts', None)])
async def test_benchmark_scoped_draft_and_trace(managed, provider, mode, ef, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', None)
    data = hit('kb', 'a', 'one', provider)
    attrs = data['attributes' if provider == 'litellm' else 'metadata']
    opts = {'retrieval_mode': mode, 'ef_search': ef, 'use_query_instruction': False}
    actual = None if mode == 'fts' else ef or 100
    if actual:
        attrs['ef_search'] = actual
    ms = dict.fromkeys(('scope', 'config', 'embedding', 'vector', 'fts', 'trigram', 'fusion', 'metadata', 'other'), 0)
    attrs['relrag_trace_ms'] = json.dumps({**ms, 'total': 0})
    external._search_response.return_value = {'data' if provider == 'litellm' else 'results': [data]}
    updates = [
        event
        async for event in external.benchmark_relrag_search(
            request=None,
            connection={**connection(provider), 'config': opts},
            knowledge=collection(provider),
            query='draft',
            count=9,
            user=USER,
            benchmark_mode='full',
        )
    ]
    assert [event['samples'] for event in updates] == list(range(21))
    assert [event['type'] for event in updates] == ['warmup', *['progress'] * 19, 'complete']
    assert all(event['embedding_once_ms'] is None and event['benchmark_mode'] == 'full' for event in updates)
    assert updates[1]['p50_ms'] == updates[1]['p95_ms']
    result = updates[-1]
    calls = external._search_response.await_args_list
    assert len(calls) == 21 and result['samples'] == 20 and result['ef_search'] == actual
    assert 0 <= result['p50_ms'] <= result['p95_ms']
    assert {row['id'] for row in result['stages']} == {*ms, 'webui_prepare', 'transport', 'webui_finish'}
    assert 'draft' not in str(result) and 'signed' not in str(result)
    for call in calls:
        payload, headers = call.args[2:]
        assert payload['filters'] == {'knowledge_id': {'eq': 'kb'}}
        assert payload['query'] == 'draft'
        fields = payload if provider == 'relrag' else payload['ranking_options']['relrag']
        assert fields['trace_search'] and fields.get('ef_search') == ef and fields['retrieval_mode'] == mode
        assert fields['use_query_instruction'] is False
        assert 'benchmark_embedding' not in fields
        assert payload.get('limit', payload.get('max_num_results')) == 9
        assert headers['Cache-Control'] == 'no-cache'


@pytest.mark.asyncio
@pytest.mark.parametrize('broken', ['missing', 'nonfinite', 'stale', 'wrong-scope', 'negative', 'invalid'])
async def test_benchmark_never_returns_invented_timings(managed, broken):
    data = hit('other' if broken == 'wrong-scope' else 'kb', 'a', 'one')
    ms = dict.fromkeys(('scope', 'config', 'embedding', 'vector', 'fts', 'trigram', 'fusion', 'metadata', 'other'), 0)
    ms.update(total=0)
    if broken == 'nonfinite':
        ms.update(vector=float('nan'))
    if broken == 'negative':
        ms.update(scope=-1)
    data['attributes']['ef_search'] = 500 if broken == 'stale' else 250
    if broken != 'missing':
        data['attributes']['relrag_trace_ms'] = 'bad' if broken == 'invalid' else json.dumps(ms)
    external._search_response.return_value = {'data': [data]}
    with pytest.raises(HTTPException) as err:
        await anext(
            external.benchmark_relrag_search(
                request=None,
                connection={**connection(), 'config': {'ef_search': 250}},
                knowledge=collection(),
                query='draft',
                count=3,
                user=USER,
            )
        )
    assert err.value.status_code == (422 if broken == 'wrong-scope' else 502)
    external._search_response.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['litellm', 'relrag'])
@pytest.mark.parametrize('mode', ['hybrid', 'vector', 'fts', 'trigram'])
async def test_fast_benchmark_scoped_reuse_and_live_intervals(managed, provider, mode, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', None)
    vector = mode in ('hybrid', 'vector')
    marker = 'sealed-handle-test'
    calls = []

    async def respond(client, url, body, headers):
        item = hit('kb', 'a', 'one', provider)
        fields = body if provider == 'relrag' else body['ranking_options']['relrag']
        assert body['filters'] == {'knowledge_id': {'eq': 'kb'}} and fields['trace_search']
        attrs = item['metadata' if provider == 'relrag' else 'attributes']
        trace = dict.fromkeys(external._TRACE_STAGES, 0)
        if vector:
            attrs['ef_search'] = 500
            if not calls:
                attrs['relrag_benchmark_embedding'] = marker
                trace['embedding'] = 0.001
            else:
                attrs['relrag_embedding_reused'] = 1
        attrs['relrag_trace_ms'] = json.dumps({**trace, 'total': sum(trace.values())})
        calls.append(fields.get('benchmark_embedding'))
        return {'results' if provider == 'relrag' else 'data': [item]}

    external._search_response.side_effect = respond
    events = external.benchmark_relrag_search(
        request=None,
        connection={**connection(provider), 'config': {'retrieval_mode': mode}},
        knowledge=collection(provider),
        query='draft',
        count=3,
        user=USER,
    )
    warmup = await anext(events)
    assert len(calls) == 1 and warmup['type'] == 'warmup'
    assert warmup['embedding_once_ms'] == (0.001 if vector else None)
    assert 'p95_ms' not in warmup and marker not in str(warmup)
    for i in range(1, 21):
        event = await anext(events)
        assert len(calls) == i + 1 and event['samples'] == i and event['total'] == 20
        assert event['type'] == ('complete' if i == 20 else 'progress')
        assert event['benchmark_mode'] == 'fast' and marker not in str(event)
        assert event['embedding_once_ms'] == warmup['embedding_once_ms']
        assert next(row for row in event['stages'] if row['id'] == 'embedding')['p95_ms'] == 0
    assert calls == (['prepare'] + [marker] * 20 if vector else [None] * 21)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['missing_prepare', 'missing_reuse', 'recomputed', 'disconnect'])
async def test_fast_benchmark_stops_on_missing_confirmation_or_disconnect(managed, fault):
    item = hit('kb', 'a', 'one')
    attrs = item['attributes']
    ms = dict.fromkeys(external._TRACE_STAGES, 0)
    attrs.update(ef_search=100, relrag_trace_ms=json.dumps({**ms, 'total': 0}))
    external._search_response.return_value = {'data': [item]}
    request = SimpleNamespace(is_disconnected=AsyncMock(side_effect=[False, fault == 'disconnect']))
    events = external.benchmark_relrag_search(
        request=request,
        connection={**connection(), 'config': {}},
        knowledge=collection(),
        query='draft',
        count=3,
        user=USER,
    )
    if fault != 'missing_prepare':
        attrs['relrag_benchmark_embedding'] = 'sealed'
        await anext(events)
        attrs.pop('relrag_benchmark_embedding')
        if fault == 'recomputed':
            attrs.update(
                relrag_embedding_reused=1, relrag_trace_ms=json.dumps({**ms, 'embedding': 0.001, 'total': 0.001})
            )
    with pytest.raises(HTTPException) as err:
        await anext(events)
    assert err.value.status_code == (499 if fault == 'disconnect' else 502)
    assert external._search_response.await_count == (1 if fault in ('missing_prepare', 'disconnect') else 2)
