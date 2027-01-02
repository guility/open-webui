"""Exercise the Open WebUI boundary using a fixed, offline HTTP transport."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from open_webui import config
from open_webui.retrieval import external, relrag_obo
from open_webui.routers import knowledge
from open_webui.utils.auth import get_verified_user

pytestmark = pytest.mark.unit
PREFIX = '/api/v1/knowledge/relrag/v1'
KB = '494fdd44-fc67-4947-a406-45adf921405d'
BASE = f'{PREFIX}/knowledge-bases/{KB}'
FILE = f'{BASE}/files/f/versions/v'
USER = SimpleNamespace(id='me', oauth={'oidc': {'sub': 'caller'}})


@pytest.fixture
async def boundary(monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_COMPATIBLE_API', True)
    monkeypatch.setattr(config, 'RELRAG_API_URL', 'http://gateway/relrag')
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'gateway-token')
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'oidc')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda subject, **kw: f'signed-{subject}')
    app = FastAPI()
    app.include_router(knowledge.router, prefix='/api/v1/knowledge')
    app.dependency_overrides[get_verified_user] = lambda: USER
    calls = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://client') as client:

        async def gateway(request):
            calls.append(request)
            if request.url.path.endswith('/original'):
                return httpx.Response(
                    206,
                    content=b'cd',
                    headers={
                        'Content-Range': 'bytes 2-3/6',
                        'ETag': '"digest"',
                        'Content-Type': 'application/octet-stream',
                        'Set-Cookie': 'danger=true',
                    },
                )
            return httpx.Response(200, json={'items': [], 'next_cursor': None}, headers={'ETag': '"revision"'})

        upstream = httpx.AsyncClient
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: upstream(transport=httpx.MockTransport(gateway), **kw))
        yield client, calls


@pytest.mark.asyncio
async def test_scoped_profile_through_authenticated_knowledge_router(boundary):
    client, calls = boundary
    result = await client.get(
        f'{FILE}/original',
        headers={
            'Range': 'bytes=2-3',
            'Authorization': 'Bearer browser',
            'X-Pass-X-RelRAG-OBO': 'spoof',
        },
    )
    assert result.status_code == 206 and result.content == b'cd'
    assert result.headers['content-range'] == 'bytes 2-3/6'
    assert result.headers['cache-control'] == 'private, no-store' and result.headers['etag'] == '"digest"'
    assert 'set-cookie' not in result.headers
    assert str(calls[0].url) == f'http://gateway/relrag/v1/knowledge-bases/{KB}/files/f/versions/v/original'
    headers = calls[0].headers
    assert headers['authorization'] == 'Bearer gateway-token'
    assert headers['x-pass-x-relrag-obo'] == 'signed-caller' and headers['x-pass-range'] == 'bytes=2-3'
    assert (
        await client.put(f'{BASE}/permissions', json={'grants': {'me': 'admin'}}, headers={'If-Match': '"revision"'})
    ).headers['etag'] == '"revision"'
    assert calls[-1].headers['x-pass-if-match'] == '"revision"'
    assert 'cookie' not in calls[-1].headers
    assert json.loads(calls[-1].content)['grants'] == {'me': 'admin'}
    for path in ('/external/files/a', '/keys', '/knowledge-bases/k/secrets'):
        assert (await client.get(PREFIX + path)).status_code == 404
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_reject_ambiguous_headers_before_gateway_and_hide_legacy_search(boundary):
    client, calls = boundary
    ambiguous = [('Range', 'bytes=0-9'), ('range', 'bytes=8-11')]
    assert (await client.get(f'{FILE}/original', headers=ambiguous)).status_code == 400
    assert not calls
    response = await client.post(
        f'{PREFIX}/collections/{KB}/search',
        json={'query': 'x', 'filters': {'knowledge_id': {'eq': KB}}},
    )
    assert response.status_code == 502
    assert 'items' not in response.json()


@pytest.mark.asyncio
async def test_check_duplicate_grants_before_a_gateway_normalizes_keys(boundary):
    client, calls = boundary
    response = await client.put(
        f'{BASE}/permissions',
        headers={'Content-Type': 'application/json', 'If-Match': '"revision"'},
        content=b'{"grants":{"owner":"viewer","owner":"admin"}}',
    )
    assert response.status_code == 400
    assert not calls


@pytest.mark.asyncio
async def test_client_does_not_forward_when_disabled_or_identity_missing(boundary, monkeypatch):
    client, calls = boundary
    monkeypatch.setattr(config, 'RELRAG_COMPATIBLE_API', False)
    assert (await client.get(BASE)).status_code == 404
    monkeypatch.setattr(config, 'RELRAG_COMPATIBLE_API', True)
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'other')
    assert (await client.get(BASE)).status_code == 403
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', '')
    assert (await client.get(BASE)).status_code == 503
    assert not calls


@pytest.mark.asyncio
async def test_large_acl_json_is_rejected_before_forwarding(boundary):
    client, calls = boundary
    response = await client.put(f'{BASE}/permissions', json={'grants': {'x' * (256 * 1024): 'admin'}})
    assert response.status_code == 413
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['relrag', 'litellm'])
async def test_global_catalogue_search_needs_no_local_file_or_membership(boundary, monkeypatch, provider):
    from open_webui.models.users import Users

    monkeypatch.setattr(Users, 'get_user_by_id', AsyncMock(return_value=USER))
    monkeypatch.setattr(external, '_get_connections_with_store_ids', AsyncMock(return_value=[]))
    monkeypatch.setattr(external.Knowledges, 'get_membership_file_names', AsyncMock(side_effect=AssertionError))
    monkeypatch.setenv('RELRAG_LITELLM_URL', 'http://gateway/relrag/v1' if provider == 'litellm' else '')
    catalogue = {'knowledge_id': KB, 'collection_id': KB, 'name': 'Report', 'effective_role': 'viewer'}
    location = {'version': 1, 'type': 'text_block', 'block': 2}
    citation = {
        'knowledge_id': KB,
        'file_id': 'f',
        'version_id': 'v',
        'element_id': 'e',
        'location': location,
        'href': f'/v1/knowledge-bases/{KB}/files/f/versions/v/elements/e',
    }
    meta = {'knowledge_id': KB, 'external_ref_id': 'f', 'source_file_name': 'F.txt'}
    row = {'document_id': 'doc', 'chunk_id': 'c', 'location': location, 'citation': citation}
    expected_filters = {'knowledge_id': {'eq': KB}, 'external_ref_id': {'eq': 'f'}}

    async def gateway(request):
        path = request.url.path
        assert request.headers['x-pass-x-relrag-obo'] == 'signed-caller'
        if path.endswith('/capabilities'):
            return httpx.Response(
                200,
                json={
                    'contract': 'RelRAG Compatible API',
                    'version': '0.2.0-draft',
                    'profiles': ['core', 'vector_stores'],
                },
            )
        if path.endswith('/knowledge-bases'):
            return httpx.Response(200, json={'items': [catalogue], 'next_cursor': None})
        if path.endswith(KB):
            return httpx.Response(200, json=catalogue)
        filters = json.loads(request.content)['filters']
        assert filters == expected_filters
        if provider == 'litellm':
            assert path.endswith(f'/vector_stores/{KB}/search')
            body = {
                'data': [
                    {
                        'attributes': {**meta, **row},
                        'file_id': 'doc',
                        'filename': 'F.txt',
                        'content': [{'text': 'phrase'}],
                    }
                ]
            }
        else:
            assert path.endswith(f'/collections/{KB}/search')
            body = {'results': [{**row, 'content': 'phrase', 'metadata': meta}]}
        return httpx.Response(200, json={**body, 'generation_id': 'g1'})

    original = httpx._client.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(gateway), **kw))
    listed = await external.list_virtual_knowledge('me', 'rep')
    assert len(listed) == 1 and listed[0].id == 'ext:relrag-core:' + KB
    assert listed[0].name == 'Report'
    assert await external.has_virtual_knowledge_access('me', listed[0].id)
    kb = await external.get_virtual_knowledge(listed[0].id)
    result = await external.retrieve_external_knowledge(None, kb, ['phrase'], 5, user=USER, file_id='f')
    assert result['documents'] == [['phrase']]
    assert result['metadatas'][0][0]['citation'] == citation
    assert result['metadatas'][0][0]['generation_id'] == 'g1'
    client, _ = boundary
    expected_filters = {'knowledge_id': {'eq': KB}}
    probe = await client.post(
        '/api/v1/knowledge/external/connections/relrag-core/retrieve-test',
        json={'query': 'phrase', 'source': listed[0].meta['external']['source']},
    )
    assert probe.status_code == 200 and probe.json()['documents'] == ['phrase']


@pytest.mark.asyncio
async def test_one_chat_never_merges_different_search_generations(monkeypatch):
    kb = external.relrag_compatible.virtual_kb(KB)

    async def run(generations):
        pending = iter(generations)
        calls = []

        async def search(virtual_id, user, query, count, file_id):
            calls.append(query)
            gen = next(pending, 'g4')
            return {'generation_id': gen, 'query': query}, 'relrag', kb, {}

        def passages(body, *args):
            key = body['query']
            return [{'content': key + body['generation_id'], 'distance': 1, 'metadata': {'citation_key': key}}]

        monkeypatch.setattr(external.relrag_compatible, 'search', search)
        monkeypatch.setattr(external, '_normalize_passages', passages)
        result = await external.retrieve_external_knowledge(None, kb, ['B'], 5, user=USER, original_query='A')
        return result, calls

    result, calls = await run(['g1', 'g2', 'g2', 'g2'])
    assert result['documents'] == [['Ag2', 'Bg2']]
    assert calls == ['A', 'B', 'A', 'B']
    with pytest.raises(external.KnowledgeSearchUnavailable):
        await run(['g1', 'g2', 'g3', 'g4'])
