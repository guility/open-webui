"""Response negotiation must not replay writes or change credentials, JSON requests or previews."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import msgspec
import pytest
from fastapi import HTTPException
from open_webui import config
from open_webui.retrieval import external, relrag_obo, relrag_private

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
USER = SimpleNamespace(role='admin', oauth={'test': {'sub': 'reader'}})
URL = 'https://gateway.test/relrag'


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_API_URL', URL)
    monkeypatch.setattr(config, 'RELRAG_S3_COLLECTION_ID', 'collection')
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'gateway')
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_RESPONSE_FORMAT', 'msgpack')
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'test')
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 'x' * 32)
    handler = Mock()
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    return handler


def packed(data):
    return httpx.Response(
        200, content=msgspec.msgpack.encode(data), headers={'Content-Type': 'Application/Msgpack; version=1'}
    )


@pytest.mark.parametrize('encode', [packed, lambda data: httpx.Response(200, json=data)], ids=['msgpack', 'json'])
async def test_negotiated_passthrough_and_same_request_fallback(gateway, encode):
    gateway.side_effect = [
        encode({'content': 'Извлечённый текст'}),
        encode({'passages': [{'page': 3}]}),
        encode({'status': 'ready'}),
        encode({'knowledge_id': 'kb', 'matched': 1, 'updated': 0}),
        encode({'status': 'ready', 'file_id': 'f', 'document_id': 'd', 'knowledge_id': 'kb', 'unchanged': True}),
        encode({'items': []}),
        encode({'results': []}),
    ]
    assert await relrag_obo.get_relrag_indexed_text('f', USER) == 'Извлечённый текст'
    assert await relrag_obo.get_relrag_file_view('f', USER, 'passages') == {'passages': [{'page': 3}]}
    assert await relrag_obo.get_relrag_file_view('f', USER, 'status') == {'status': 'ready'}
    await relrag_obo.sync_relrag_knowledge_memberships('kb', ['f'], USER, verify=True)
    assert await relrag_obo.reindex_relrag_file('kb', 'f', 'hash', USER, incremental=True)
    assert await relrag_private.private_request(USER, 'GET', 'memories') == {'items': []}
    async with httpx.AsyncClient() as client:
        headers = relrag_obo.relrag_api_headers('assertion')
        assert await external._search_response(client, URL, {'query': 'q'}, headers) == {'results': []}
    assert gateway.call_count == 7
    requests = [call.args[0] for call in gateway.call_args_list]
    assert json.loads(requests[4].content)['mode'] == 'incremental'
    for req in requests:
        assert req.headers['Accept'] == req.headers['X-Pass-Accept'] == 'application/msgpack, application/json;q=0.5'
        assert req.headers['Cache-Control'] == req.headers['X-Pass-Cache-Control'] == 'no-cache, no-store'
        assert req.headers['Authorization'] == 'Bearer gateway' and req.headers['X-Pass-X-RelRAG-OBO']
        if req.content:
            assert req.headers['Content-Type'] == 'application/json'


async def test_previews_and_json_only_clients_do_not_ask_for_msgpack(gateway, monkeypatch):
    gateway.side_effect = [httpx.Response(200, content=b'\xff\x11') for _ in range(2)] + [
        httpx.Response(200, json={'content': 'ok'})
    ]
    assert await relrag_obo.get_relrag_file_view('f', USER, 'preview') == b'\xff\x11'
    assert await relrag_private.private_request(USER, 'GET', 'chat-files/f', binary=True) == b'\xff\x11'
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_RESPONSE_FORMAT', 'json')
    assert await relrag_obo.get_relrag_indexed_text('f', USER) == 'ok'
    for call in gateway.call_args_list:
        headers = call.args[0].headers
        assert headers['Cache-Control'] == 'no-cache, no-store'
        assert 'X-Pass-Accept' not in headers and 'msgpack' not in headers['Accept']
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', '')
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_RESPONSE_FORMAT', 'msgpack')
    assert relrag_obo.relrag_api_headers('direct') == {'Authorization': 'Bearer direct'}


@pytest.mark.parametrize('status', [200, 403, 429, 503])
async def test_malformed_payload_or_refusal_never_retried(gateway, status):
    gateway.return_value = httpx.Response(status, content=b'\xc1', headers={'Content-Type': 'application/msgpack'})
    with pytest.raises(HTTPException) as error:
        await relrag_private.private_request(USER, 'PUT', 'memories', json={'items': []})
    assert error.value.status_code == (502 if status == 200 else status)
    gateway.assert_called_once()


async def test_binary_acknowledgement_still_requires_matching_file(gateway):
    gateway.return_value = packed({'status': 'ready', 'file_id': 'other', 'document_id': 'd', 'knowledge_id': 'kb'})
    with pytest.raises(ValueError, match='Incomplete acknowledgement'):
        await relrag_obo.reindex_relrag_file('kb', 'f', 'hash', USER)
    gateway.assert_called_once()


async def test_vector_store_stays_json_only(gateway):
    gateway.return_value = packed({'data': []})
    async with httpx.AsyncClient() as client:
        with pytest.raises(external.KnowledgeSearchUnavailable) as error:
            await external._search_response(client, 'https://gateway.test/v1/vector_stores/id/search', {}, {})
    assert error.value.status_code == 502
    gateway.assert_called_once()
