"""HTTP contract shared by the admin probe and the two RelRAG search transports."""

import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))
from open_webui import config
from open_webui.retrieval import external
from open_webui.routers import knowledge

pytestmark = pytest.mark.unit


@pytest.fixture(params=['litellm', 'relrag'])
def probe(request, monkeypatch):
    provider = request.param
    gateway = 'https://gateway.test/v1'
    direct = 'https://index.test'
    endpoint = gateway if provider == 'litellm' else direct
    monkeypatch.setenv('RELRAG_LITELLM_URL', gateway)
    monkeypatch.setattr(config, 'RELRAG_API_URL', direct)
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'oidc')
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 's' * 32)
    for module in (external, knowledge):
        monkeypatch.setattr(module, 'RELRAG_S3_COLLECTION_ID', 'shared')

    app = FastAPI()
    app.post('/test')(knowledge.test_external_knowledge_source)
    user = SimpleNamespace(id='user', oauth={'oidc': {'sub': 'test-user'}})
    app.dependency_overrides[knowledge.get_admin_user] = lambda: user
    body = {
        'connection': {
            'name': 'Test',
            'provider': provider,
            'endpoint': endpoint,
            'auth_config': {'api_key': 'sentinel-value'} if provider == 'litellm' else {},
        },
        'source': {'name': 'shared'},
        'query': 'question',
    }
    calls = []

    async def send(reply):
        async def respond(client, url, **kwargs):
            calls.append(kwargs['json'])
            if isinstance(reply, Exception):
                raise reply
            reply.request = httpx.Request('POST', url)
            return reply

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as web:
            post = web.post
            monkeypatch.setattr(httpx.AsyncClient, 'post', respond)
            return await post('/test', json=body)

    return SimpleNamespace(
        send=send, user=user, body=body, calls=calls, field='data' if provider == 'litellm' else 'results'
    )


@pytest.mark.parametrize('status', [400, 401, 403, 404, 422, 429, 500, 502, 503, 504])
async def test_search_preserves_status_without_leaking_upstream_body(probe, status):
    response = await probe.send(httpx.Response(status, json={'error': {'message': 'sentinel-value'}}))
    assert response.status_code == status
    assert response.json()['detail'] and 'sentinel-value' not in response.text


@pytest.mark.parametrize(
    'error,status',
    [
        (httpx.ConnectError('sentinel-value'), 503),
        (httpx.ReadTimeout('sentinel-value'), 504),
        (httpx.Response(200, text='sentinel-value'), 502),
        (httpx.Response(200, json={'error': 'sentinel-value'}), 502),
    ],
)
async def test_search_transport_and_malformed_responses(probe, error, status):
    response = await probe.send(error)
    assert response.status_code == status
    assert response.json()['detail'] and 'sentinel-value' not in response.text


async def test_probe_requires_oidc_subject_before_search(probe):
    probe.user.oauth = {}
    response = await probe.send(httpx.Response(200, json={probe.field: []}))
    assert response.status_code == 403 and 'OIDC' in response.json()['detail']
    assert not probe.calls


@pytest.mark.parametrize('shared', [True, False])
async def test_empty_probe_only_authorizes_a_scoped_shared_index(probe, shared):
    if not shared:
        probe.body['source']['name'] = 'other'
    response = await probe.send(httpx.Response(200, json={probe.field: []}))
    assert response.status_code == 200 and response.json()['documents'] == []
    assert response.json()['can_save'] is shared
    if shared:
        assert probe.calls[0]['filters'] == {'knowledge_id': {'eq': 'external-test'}}
