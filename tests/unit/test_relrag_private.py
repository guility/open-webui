"""The private adapter must neither delegate to the wrong endpoint nor expose server errors."""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException

from open_webui import config
from open_webui.retrieval import relrag_obo, relrag_private
from open_webui.routers import knowledge

from .test_relrag_lifecycle import USER, state  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture
def private(monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_API_URL', 'https://gateway.test/relrag')
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', True)
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 'x' * 32)
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'test-only')
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'oidc')
    issue = Mock(return_value='assertion')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', issue)
    handler = Mock(return_value=httpx.Response(200, json={'status': True}))
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    return SimpleNamespace(user=SimpleNamespace(oauth={'oidc': {'sub': 'owner'}}), handler=handler, issue=issue)


async def test_private_calls_use_fixed_gateway_and_server_identity(private):
    assert await relrag_private.private_request(private.user, 'PUT', 'memories', json={'items': []}) == {'status': True}
    req = private.handler.call_args.args[0]
    private.issue.assert_called_once_with('owner')
    assert str(req.url) == 'https://gateway.test/relrag/v1/external/memories'
    assert req.headers['Authorization'] == 'Bearer test-only'
    assert req.headers['X-Pass-X-RelRAG-OBO'] == 'assertion'
    with pytest.raises(HTTPException) as denied:
        await relrag_private.private_request(SimpleNamespace(), 'GET', 'chat-files/f')
    assert denied.value.status_code == 403
    private.handler.assert_called_once()


async def test_bound_file_keeps_delegation_after_disabling_defaults(private, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', False)
    assert await relrag_private.private_request(private.user, 'GET', 'chat-files/f') == {'status': True}
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', None)
    with pytest.raises(HTTPException) as blocked:
        await relrag_private.private_request(private.user, 'GET', 'chat-files/f')
    assert blocked.value.status_code == 503
    private.handler.assert_called_once()


@pytest.mark.parametrize('code', [401, 403, 404, 409, 429, 503, 504])
async def test_failure_code_is_preserved_without_private_payload(private, code):
    private.handler.return_value = httpx.Response(code, text='sensitive')
    with pytest.raises(HTTPException) as error:
        await relrag_private.private_request(private.user, 'POST', 'memories/search', json={})
    assert error.value.status_code == code and 'sensitive' not in error.value.detail


async def test_private_file_cannot_be_published_by_another_administrator(state):
    file = SimpleNamespace(id='attachment', user_id='other', meta={'relrag_chat': True})
    with pytest.raises(HTTPException) as denied:
        await knowledge._verify_attach_access(state.kb, file, SimpleNamespace(role='admin', id='caller'), None)
    assert denied.value.status_code == 403


async def test_removing_last_kb_link_does_not_delete_the_original_attachment(state):
    file = SimpleNamespace(
        id='attachment',
        user_id=USER.id,
        meta={'relrag_chat': True, 'relrag_managed': True},
        path='s3://bucket/blobs/' + 'a' * 64,
    )
    state.records[file.id] = file
    state.links.add((state.kb.id, file.id))
    assert not await knowledge._prepare_file_deletion(state.kb.id, file, USER, None)
    assert state.calls == ['remote']
    assert not file.meta['relrag_managed'] and file.meta['relrag_chat']
