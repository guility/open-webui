"""Workspace storage is selected by the administrator, not the creator."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from open_webui import config
from open_webui.models import knowledge as models
from open_webui.retrieval import relrag_private
from open_webui.routers import knowledge
from open_webui.utils.auth import get_current_user

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PATH = '/config/storage'
RELRAG = {'provider': 'relrag', 'connection_id': 'native'}
OPENWEBUI = {'provider': 'openwebui', 'connection_id': None}
FORM = {'name': 'New', 'description': 'Knowledge'}


@pytest_asyncio.fixture
async def workspace(monkeypatch):
    api = 'https://gateway.test/relrag'
    vector = 'https://gateway.test/v1'
    monkeypatch.setattr(config, 'RELRAG_API_URL', api)
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', False)
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', None)
    monkeypatch.setenv('RELRAG_LITELLM_URL', vector)
    monkeypatch.setattr(knowledge, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(knowledge, 'RELRAG_S3_COLLECTION_ID', 'shared-index')
    monkeypatch.setattr(knowledge, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(knowledge, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    monkeypatch.setattr(knowledge.Groups, 'get_groups_by_member_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(models.Knowledges, 'search_knowledge_bases', AsyncMock(return_value=SimpleNamespace(items=[])))
    native = {'id': 'native', 'name': 'Native', 'provider': 'relrag', 'endpoint': api}
    connections = [
        {**native, 'id': 'disabled', 'enabled': False},
        {**native, 'id': 'wrong-path', 'endpoint': api + '/other'},
        {
            'id': 'vector',
            'name': 'Vector',
            'provider': 'litellm',
            'endpoint': vector,
            'auth_config': {'api_key': 'never-return-this'},
        },
        native,
    ]
    settings = {}
    monkeypatch.setattr(knowledge.Config, 'get', AsyncMock(side_effect=settings.get))
    monkeypatch.setattr(knowledge.Config, 'upsert', AsyncMock(side_effect=settings.update))
    monkeypatch.setattr(
        knowledge,
        '_get_external_connections',
        AsyncMock(side_effect=lambda: settings.get(knowledge.EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY, connections)),
    )
    monkeypatch.setattr(knowledge, 'filter_allowed_access_grants', AsyncMock(return_value=[]))
    monkeypatch.setattr(knowledge, 'has_permission', AsyncMock(return_value=True))
    monkeypatch.setattr(knowledge, 'publish_event', AsyncMock())
    monkeypatch.setattr(knowledge, 'embed_knowledge_base_metadata', AsyncMock())
    monkeypatch.setattr(models.AccessGrants, 'set_access_grants', AsyncMock())
    monkeypatch.setattr(models.Knowledges, '_get_access_grants', AsyncMock(return_value=[]))
    inserted = []

    @asynccontextmanager
    async def session(_db):
        # Exercise the real INSERT mapping and capture exactly what would be committed.
        yield SimpleNamespace(add=inserted.append, commit=AsyncMock(), refresh=AsyncMock())

    monkeypatch.setattr(models, 'get_async_db_context', session)
    user = SimpleNamespace(id='creator', role='admin', archived_at=None)
    app = FastAPI()
    app.include_router(knowledge.router)
    app.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        yield SimpleNamespace(
            client=client, settings=settings, user=user, native=native, connections=connections, inserted=inserted
        )


async def test_switch_only_changes_new_workspace_bases(workspace):
    client = workspace.client
    old = await client.get(PATH)
    assert old.status_code == 200
    assert old.json() == {
        'provider': 'relrag',
        'connection_id': 'vector',
        'available': True,
        'collection_id': 'shared-index',
        'private_provider': 'openwebui',
        'private_available': False,
        'benchmark_knowledge': [],
        'connections': [
            {
                'id': 'vector',
                'name': 'Vector',
                'provider': 'litellm',
                'retrieval_mode': 'hybrid',
                'use_query_instruction': True,
            },
            {
                'id': 'native',
                'name': 'Native',
                'provider': 'relrag',
                'retrieval_mode': 'hybrid',
                'use_query_instruction': True,
            },
        ],
    }
    assert (await client.post('/create', json=FORM)).json()['meta']['external']['provider'] == 'litellm'
    for selection in (OPENWEBUI, RELRAG, OPENWEBUI):
        result = await client.post(PATH, json=selection)
        assert result.status_code == 200
        assert result.json() == (await client.get(PATH)).json()
        assert list(workspace.settings.values()) == [selection]
        workspace.user.role = 'user'
        created = await client.post('/create', json={**FORM, 'meta': {'source': 'fake'}, 'connection_id': 'wrong-path'})
        assert created.status_code == 200
        assert created.json()['meta'] == workspace.inserted[-1].meta
        workspace.user.role = 'admin'

    legacy, first, second, last = workspace.inserted
    assert legacy.meta['external']['connection_id'] == 'vector'
    assert first.meta == last.meta == {'max_file_count': None, 'max_file_size': None}
    assert second.meta['max_file_count'] is None and second.meta['max_file_size'] is None
    assert second.meta['read_only'] is False
    external = second.meta['external']
    assert external['provider'] == 'relrag' and external['connection_id'] == 'native'
    assert external['source']['name'] == 'shared-index'
    assert external['managed_storage'] == 'relrag_s3' and external['capabilities']['manage_files']


async def test_search_options_belong_to_selected_connection_and_survive_old_clients(workspace):
    client = workspace.client
    selection = {**RELRAG, 'connection_id': 'vector'}
    options = {'retrieval_mode': 'vector', 'use_query_instruction': False}
    vector = workspace.connections[2]
    vector['config'] = {'timeout': 15, 'extra': 'private-config'}
    saved = await client.post(PATH, json={**selection, **options, 'private_provider': 'openwebui'})
    assert saved.status_code == 200
    assert 'never-return-this' not in saved.text and 'private-config' not in saved.text
    assert saved.json() == (await client.get(PATH)).json()
    assert saved.json()['connections'][0] == {'id': 'vector', 'name': 'Vector', 'provider': 'litellm', **options}
    knowledge.Config.upsert.assert_awaited_once()
    assert workspace.settings[knowledge.KNOWLEDGE_STORAGE_CONFIG_KEY] == selection
    assert workspace.settings[relrag_private.STORAGE_CONFIG_KEY] == 'openwebui'
    connections = workspace.settings[knowledge.EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY]
    assert connections[:2] == workspace.connections[:2] and connections[3] == workspace.native
    assert connections[2]['auth_config'] == vector['auth_config']
    assert connections[2]['config'] == {'timeout': 15, 'extra': 'private-config', **options}
    assert 'retrieval_mode' not in vector['config']

    assert (await client.post(PATH, json={**selection, 'retrieval_mode': 'fts'})).is_success
    assert (await client.post(PATH, json=RELRAG)).is_success
    result = await client.patch(
        '/external/connections/vector',
        json={
            'name': 'New name',
            'endpoint': vector['endpoint'],
            'provider': 'litellm',
            'config': {'timeout': 20},
        },
    )
    assert result.is_success and result.json()['auth_configured']
    first, second = (await client.get(PATH)).json()['connections']
    assert first['retrieval_mode'] == 'fts' and first['use_query_instruction'] is False
    assert second['retrieval_mode'] == 'hybrid' and second['use_query_instruction'] is True


@pytest.mark.parametrize(
    'options',
    [
        {'retrieval_mode': 'unknown'},
        {'use_query_instruction': 'false'},
        {'use_query_instruction': 1},
        {'ef_search': 39},
        {'ef_search': 1001},
        {'ef_search': '100'},
        {'ef_search': 99.1},
        {'ef_search': True},
    ],
)
async def test_invalid_search_options_never_persist(workspace, options):
    assert (await workspace.client.post(PATH, json={**RELRAG, **options})).status_code == 422
    for connection in workspace.connections[2:]:
        result = await workspace.client.patch(
            f'/external/connections/{connection["id"]}', json={**connection, 'config': options}
        )
        assert result.status_code == 400
    knowledge.Config.upsert.assert_not_awaited()


async def test_external_form_and_documents_read_the_same_search_options(workspace):
    options = {'retrieval_mode': 'trigram', 'use_query_instruction': False}
    response = await workspace.client.patch(
        '/external/connections/native',
        json={
            **workspace.native,
            'config': {**options, 'candidate_limit': 32, 'unknown': 'ignored'},
        },
    )
    assert response.is_success and response.json()['config'] == {**options, 'candidate_limit': 32, 'rerank': False}
    response = await workspace.client.post(PATH, json={**RELRAG, 'use_query_instruction': True})
    assert response.is_success and response.json()['connections'][1]['retrieval_mode'] == 'trigram'
    external = (await workspace.client.get('/external/connections/native')).json()
    assert external['config'] == {
        'retrieval_mode': 'trigram',
        'use_query_instruction': True,
        'candidate_limit': 32,
        'rerank': False,
    }


async def test_search_options_require_a_trusted_relrag_selection(workspace):
    for selection in (OPENWEBUI, {**RELRAG, 'connection_id': 'wrong-path'}, {**RELRAG, 'connection_id': 'disabled'}):
        result = await workspace.client.post(PATH, json={**selection, 'retrieval_mode': 'vector'})
        assert result.status_code == 400
    knowledge.Config.upsert.assert_not_awaited()


async def test_stale_selection_never_falls_back_to_another_connection_or_local(workspace):
    assert (await workspace.client.post(PATH, json=RELRAG)).is_success
    workspace.native['enabled'] = False
    assert (await workspace.client.get(PATH)).json()['connection_id'] == 'native'
    assert (await workspace.client.post('/create', json=FORM)).status_code == 503
    assert not workspace.inserted


@pytest.mark.parametrize('connection_id', [None, 'absent', 'disabled', 'wrong-path'])
async def test_invalid_relrag_connection_is_not_saved(workspace, connection_id):
    result = await workspace.client.post(PATH, json={**RELRAG, 'connection_id': connection_id})
    assert result.status_code == 400
    assert not workspace.settings


async def test_native_installation_without_relrag(workspace, monkeypatch):
    monkeypatch.setattr(knowledge, 'RELRAG_MANAGED_STORAGE', False)
    assert (await workspace.client.get(PATH)).json() == {
        **OPENWEBUI,
        'available': False,
        'connections': [],
        'collection_id': None,
        'benchmark_knowledge': [],
        'private_provider': 'openwebui',
        'private_available': False,
    }
    assert (await workspace.client.post(PATH, json=RELRAG)).status_code == 400
    assert (await workspace.client.post('/create', json=FORM)).json()['meta'] is None
    knowledge._get_external_connections.assert_not_awaited()


async def test_admin_only_and_workspace_permissions_are_preserved(workspace):
    workspace.user.role = 'user'
    knowledge.has_permission.return_value = False
    assert (await workspace.client.get(PATH)).status_code == 401
    assert (await workspace.client.post(PATH, json=RELRAG)).status_code == 401
    assert (await workspace.client.post(PATH, json={**OPENWEBUI, 'private_provider': 'relrag'})).status_code == 401
    assert (await workspace.client.post('/create', json=FORM)).status_code == 401
    assert not workspace.settings and not workspace.inserted


async def test_admin_private_choice_is_independent_persisted_and_compatible(workspace, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 'x' * 32)
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'oidc')
    client = workspace.client
    response = await client.post(PATH, json={**OPENWEBUI, 'private_provider': 'relrag'})
    assert response.is_success and response.json()['private_available']
    assert response.json()['provider'] == 'openwebui' and response.json()['private_provider'] == 'relrag'
    assert 'x' * 32 not in response.text
    knowledge.Config.upsert.assert_awaited_once()
    assert response.json() == (await client.get(PATH)).json()
    assert await relrag_private.enabled()
    # Clients from before the private selector omit the field. Their saves must not change it.
    legacy = await client.post(PATH, json=RELRAG)
    assert legacy.json()['private_provider'] == 'relrag' and await relrag_private.enabled()
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', True)
    assert (await client.post(PATH, json={**RELRAG, 'private_provider': 'openwebui'})).is_success
    assert not await relrag_private.enabled()
    assert (await client.get(PATH)).json()['private_provider'] == 'openwebui'


async def test_invalid_private_or_kb_choice_never_partially_saves(workspace, monkeypatch):
    client = workspace.client
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', True)
    initial = (await client.get(PATH)).json()
    assert initial['private_provider'] == 'relrag' and not initial['private_available']
    assert (await client.post(PATH, json={**OPENWEBUI, 'private_provider': 'relrag'})).status_code == 503
    assert (await client.post(PATH, json={**OPENWEBUI, 'private_provider': 'unknown'})).status_code == 422
    assert (await client.post(PATH, json={'provider': 'relrag', 'private_provider': 'openwebui'})).status_code == 400
    assert (await client.get(PATH)).json() == initial
    knowledge.Config.upsert.assert_not_awaited()
    assert not workspace.settings


@pytest.mark.parametrize('ef', [40, 100, 250, 500, 1000])
async def test_storage_ef_round_trip_and_auto(workspace, ef):
    client = workspace.client
    assert (await client.post(PATH, json={**RELRAG, 'ef_search': ef})).is_success
    assert (await client.get(PATH)).json()['connections'][1]['ef_search'] == ef
    assert (await client.post(PATH, json=RELRAG)).json()['connections'][1]['ef_search'] == ef
    reset = await client.post(PATH, json={**RELRAG, 'ef_search': None})
    assert reset.is_success and reset.json()['connections'][1].get('ef_search') is None


async def test_chunking_bound_to_admin_connection_and_knowledge(workspace, monkeypatch):
    from open_webui.retrieval import relrag_obo

    kb = SimpleNamespace(
        id='kb',
        name='Trials',
        user_id=workspace.user.id,
        meta={
            'source': 'external',
            'external': {
                'connection_id': 'native',
                'provider': 'relrag',
                'source': {'name': 'shared-index'},
            },
        },
    )
    models.Knowledges.search_knowledge_bases.return_value = SimpleNamespace(items=[kb])
    monkeypatch.setattr(models.Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=kb))
    request = AsyncMock(return_value={'knowledge_id': 'kb'})
    monkeypatch.setattr(relrag_obo, 'request_relrag_chunking', request)
    path = PATH + '/chunking'
    scope = {'knowledge_id': 'kb', 'connection_id': 'native'}
    rule = {'file_type': 'md', 'profile': {'mode': 'headings', 'heading_depth': 2, 'max_tokens': 1000}}
    for invalid in [dict(scope, connection_id='wrong-path'), dict(scope, knowledge_id='other')]:
        assert (await workspace.client.post(path, json=invalid)).status_code == 404
    for invalid in [dict(scope, profile={}), dict(scope, file_type='md'), dict(scope, collection_id='other')]:
        assert (await workspace.client.post(path, json=invalid)).status_code == 422
    workspace.user.role = 'user'
    assert (await workspace.client.post(path, json={**scope, **rule})).status_code == 401
    request.assert_not_awaited()
    workspace.user.role = 'admin'
    kb.user_id = 'another-owner'
    monkeypatch.setattr(knowledge.AccessGrants, 'has_access', AsyncMock(return_value=False))
    assert (await workspace.client.post(path, json={**scope, **rule})).status_code == 403
    knowledge.AccessGrants.has_access.assert_awaited_once_with(
        user_id=workspace.user.id, resource_type='knowledge', resource_id='kb', permission='write'
    )
    request.assert_not_awaited()
    kb.user_id = workspace.user.id
    for body in [
        {},
        rule,
        {'file_type': 'pdf', 'profile': {'mode': 'pages', 'group_size': 2, 'max_tokens': 900}},
        {'file_type': 'md', 'profile': {'mode': 'collection'}},
    ]:
        assert (await workspace.client.post(path, json={**scope, **body})).status_code == 200
        request.assert_awaited_with('kb', workspace.user, body)
    request.side_effect = RuntimeError('internal data')
    error = await workspace.client.post(path, json=scope)
    assert error.status_code == 502 and 'internal data' not in error.text
    assert not workspace.settings


async def test_chunking_uses_scoped_obo_and_rejects_mismatched_reply(monkeypatch):
    import base64
    from open_webui.retrieval import relrag_obo

    monkeypatch.setattr(config, 'RELRAG_API_URL', 'https://gateway.test/relrag')
    monkeypatch.setattr(config, 'RELRAG_S3_COLLECTION_ID', 'index')
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 'x' * 40)
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'oidc')
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'test')
    user = SimpleNamespace(role='admin', oauth={'oidc': {'sub': 'subject'}})
    body = {'file_type': 'csv', 'profile': {'mode': 'rows', 'group_size': 3, 'max_tokens': 500}}
    result = {
        'knowledge_id': 'kb',
        'collection_id': 'index',
        'profiles': {'csv': body['profile']},
        'formats': {'csv': ['rows']},
        'group_modes': ['rows'],
        'encoding': 'cl100k_base',
    }

    async def send(self, url, headers, **kwargs):
        assert url == 'https://gateway.test/relrag/v1/external/files/chunking/kb'
        assert kwargs['json'] == body
        claims = headers['X-Pass-X-RelRAG-OBO'].split('.')[1]
        payload = json.loads(base64.urlsafe_b64decode(claims + '=='))
        assert payload['scope'] == 'knowledge:chunking' and payload['sub'] == 'subject'
        assert payload['knowledge_id'] == 'kb' and payload['collection_id'] == 'index'
        return httpx.Response(200, json=result, request=httpx.Request('POST', url))

    monkeypatch.setattr(httpx.AsyncClient, 'post', send)
    assert await relrag_obo.request_relrag_chunking('kb', user, body) == result
    result['knowledge_id'] = 'other'
    with pytest.raises(ValueError):
        await relrag_obo.request_relrag_chunking('kb', user, body)
    user.role = 'user'
    with pytest.raises(RuntimeError):
        await relrag_obo.request_relrag_chunking('kb', user, body)


async def test_benchmark_authorized_scope_unsaved_settings_and_no_writes(workspace, monkeypatch):
    kb = SimpleNamespace(
        id='kb',
        name='Trials',
        user_id=workspace.user.id,
        meta={
            'source': 'external',
            'external': {
                'connection_id': 'native',
                'provider': 'relrag',
                'source': {'name': 'shared-index'},
            },
        },
    )
    models.Knowledges.search_knowledge_bases.return_value = SimpleNamespace(items=[kb])
    monkeypatch.setattr(models.Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=kb))
    calls = []

    async def run(**kwargs):
        calls.append(kwargs)
        if kwargs['query'] == 'warmup error':
            raise knowledge.HTTPException(422, 'No results')
        yield {'type': 'warmup', 'samples': 0}
        yield {'type': 'progress', 'samples': 1}
        if kwargs['query'] == 'later error':
            raise knowledge.HTTPException(504, 'Timeout')
        yield {'type': 'complete', 'samples': 20}

    monkeypatch.setattr(knowledge, 'benchmark_relrag_search', run)
    result = await workspace.client.get(PATH)
    assert result.json()['benchmark_knowledge'] == [{'id': 'kb', 'name': 'Trials', 'connection_id': 'native'}]
    assert models.Knowledges.search_knowledge_bases.await_args.kwargs['filter']['user_id'] == workspace.user.id
    draft = dict(
        connection_id='native',
        knowledge_id='kb',
        ef_search=250,
        query='study',
        top_k=7,
        retrieval_mode='vector',
        use_query_instruction=False,
    )
    url = PATH + '/benchmark'
    assert (await workspace.client.post(url, json=draft)).json() == {'type': 'complete', 'samples': 20}
    assert calls[0]['benchmark_mode'] == 'fast'
    assert calls[0]['connection']['config'] == {
        'ef_search': 250,
        'retrieval_mode': 'vector',
        'use_query_instruction': False,
    }
    assert calls[0]['count'] == 7
    headers = {'Accept': 'application/x-ndjson'}
    response = await workspace.client.post(url, json={**draft, 'benchmark_mode': 'full'}, headers=headers)
    assert response.headers['content-type'] == 'application/x-ndjson'
    assert response.headers['x-accel-buffering'] == 'no'
    assert [json.loads(row)['type'] for row in response.text.splitlines()] == ['warmup', 'progress', 'complete']
    assert calls[-1]['benchmark_mode'] == 'full'
    assert 'benchmark_mode' not in calls[-1]['connection']['config']
    warmup = await workspace.client.post(url, json={**draft, 'query': 'warmup error'}, headers=headers)
    assert warmup.status_code == 422
    partial = await workspace.client.post(url, json={**draft, 'query': 'later error'}, headers=headers)
    assert json.loads(partial.text.splitlines()[-1]) == {'type': 'error', 'status': 504, 'detail': 'Timeout'}
    assert 'complete' not in partial.text
    assert (await workspace.client.post(url, json={**draft, 'query': 'later error'})).status_code == 504
    assert 'config' not in workspace.native
    for bad in (
        {'top_k': 101},
        {'ef_search': 0},
        {'query': '   '},
        {'query': 'x' * 513},
        {'benchmark_mode': 'unknown'},
        {'benchmark_embedding': 'untrusted'},
        {'knowledge_id': ''},
        {'endpoint': 'https://other.test'},
    ):
        assert (await workspace.client.post(url, json={**draft, **bad})).status_code == 422
    assert (await workspace.client.post(url, json={**draft, 'connection_id': 'vector'})).status_code == 404
    kb.user_id = 'someone-else'
    monkeypatch.setattr(knowledge.AccessGrants, 'has_access', AsyncMock(return_value=False))
    assert (await workspace.client.post(url, json=draft)).status_code == 404
    workspace.user.role = 'user'
    assert (await workspace.client.post(url, json=draft)).status_code == 401
    assert len(calls) == 5
    knowledge.Config.upsert.assert_not_awaited()
