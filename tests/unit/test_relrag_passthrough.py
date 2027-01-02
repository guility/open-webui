"""The native RelRAG provider delegates the user independently of gateway authentication."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from open_webui import config
from open_webui.models.knowledge import Knowledges
from open_webui.retrieval import external, relrag_obo
from open_webui.routers import files as files_router, knowledge

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
API = 'https://gateway.test/relrag'
CONNECTION = {'id': 'native', 'provider': 'relrag', 'endpoint': API, 'enabled': True}
USER = SimpleNamespace(id='reader', oauth={'test': {'sub': 'delegated'}})


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_API_URL', API)
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'gateway-only')
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'test')
    monkeypatch.setattr(external, 'RELRAG_S3_COLLECTION_ID', 'shared')
    for module in (config, knowledge):
        monkeypatch.setattr(module, 'RELRAG_MANAGED_STORAGE', True)
        monkeypatch.setattr(module, 'RELRAG_S3_COLLECTION_ID', 'shared')
        monkeypatch.setattr(module, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', Mock(return_value='user-only'))
    monkeypatch.setattr(Knowledges, 'get_membership_file_names', AsyncMock(return_value={'f': 'a.pdf'}))
    monkeypatch.setattr(knowledge, '_get_external_connections', AsyncMock(return_value=[CONNECTION]))
    calls = []

    def upstream(request):
        calls.append(request)
        if request.method == 'PUT':
            return httpx.Response(200, json={'knowledge_id': 'kb', 'operation': 'add', 'matched': 1, 'updated': 1})
        return httpx.Response(200, json={'results': [], 'content': 'parsed'})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(upstream), **kw))
    return calls


@pytest.mark.parametrize('view', ['status', 'preview', 'content'])
@pytest.mark.parametrize('code', [401, 403, 429, 502, 504])
async def test_file_gateway_errors_keep_status_without_leaking_details(monkeypatch, view, code):
    file = SimpleNamespace(user_id=USER.id, path='s3://bucket/blobs/' + 'a' * 64, data={})
    monkeypatch.setattr(files_router.Files, 'get_file_by_id', AsyncMock(return_value=file))
    monkeypatch.setattr(files_router, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files_router, 'S3_BUCKET_NAME', 'bucket')
    request = httpx.Request('GET', API)
    error = (
        httpx.ReadTimeout('internal', request=request)
        if code == 504
        else httpx.HTTPStatusError('internal', request=request, response=httpx.Response(code, text='internal'))
    )
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', AsyncMock(side_effect=error))
    with pytest.raises(HTTPException) as exc:
        if view == 'content':
            await files_router.get_file_data_content_by_id('f', user=USER, db=None)
        else:
            await files_router.get_relrag_view('f', view, user=USER, db=None)
    assert exc.value.status_code == code
    assert 'internal' not in exc.value.detail and API not in exc.value.detail


async def test_file_admin_bypass_only_when_enabled(gateway, monkeypatch):
    from open_webui.utils.access_control import files

    admin = SimpleNamespace(**vars(USER), role='admin')
    monkeypatch.setattr(files, 'has_access_to_file', AsyncMock(return_value=False))
    monkeypatch.setattr(config, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    assert await relrag_obo.get_relrag_indexed_text('f', admin) is None
    assert not gateway
    relrag_obo.issue_openwebui_obo_assertion.assert_not_called()
    monkeypatch.setattr(config, 'BYPASS_ADMIN_ACCESS_CONTROL', True)
    assert await relrag_obo.get_relrag_indexed_text('f', admin) == 'parsed'
    assert len(gateway) == 1


async def test_file_does_not_delegate_without_read_access(gateway, monkeypatch):
    from open_webui.utils.access_control import files

    lookup = AsyncMock(return_value=False)
    monkeypatch.setattr(files, 'has_access_to_file', lookup)
    assert await relrag_obo.get_relrag_indexed_text('f', USER) is None
    assert not gateway
    relrag_obo.issue_openwebui_obo_assertion.assert_not_called()
    lookup.return_value = True
    assert await relrag_obo.get_relrag_indexed_text('f', USER) == 'parsed'
    relrag_obo.issue_openwebui_obo_assertion.assert_called_once_with('delegated', read_target=('shared', None, 'f'))


async def test_scoped_removal_requires_explicit_acknowledgement(gateway):
    with pytest.raises(RuntimeError, match='acknowledgement'):
        await relrag_obo.delete_relrag_file_reference('f', USER, mode='trash', knowledge_id='kb')
    relrag_obo.issue_openwebui_obo_assertion.assert_called_once_with(
        'delegated', removal_target=('shared', 'kb', 'f', False, 'trash')
    )
    assert gateway[0].url.params['mode'] == 'trash'
    assert gateway[0].url.params['collection_id'] == 'shared'
    with pytest.raises(RuntimeError, match='acknowledgement'):
        await relrag_obo.delete_relrag_file_reference('f', USER, mode='restore', knowledge_id='kb')
    assert gateway[1].method == 'POST' and gateway[1].url.path.endswith('/f/restore')
    assert gateway[1].url.params['mode'] == 'restore'
    relrag_obo.issue_openwebui_obo_assertion.assert_called_with(
        'delegated', removal_target=('shared', 'kb', 'f', False, 'restore')
    )


@pytest.mark.parametrize('passthrough', [True, False])
async def test_native_search_and_file_requests_use_the_same_credentials(gateway, monkeypatch, passthrough):
    if not passthrough:
        monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', None)
    meta = knowledge._external_knowledge_metadata('native', 'relrag', {'type': 'collection', 'name': 'shared'})
    assert meta['read_only'] is False and meta['external']['capabilities']['manage_files']
    kb = SimpleNamespace(id='kb', meta=meta, user_id=USER.id)
    monkeypatch.setattr('open_webui.utils.access_control.files.has_access_to_file', AsyncMock(return_value=True))
    await relrag_obo.sync_relrag_knowledge_memberships('kb', ['f'], USER, operation='add')
    await external.retrieve_external_knowledge_for_connection(None, kb, CONNECTION, ['query'], 1, user=USER)
    for view in ('status', 'content', 'passages', 'preview'):
        await relrag_obo.get_relrag_file_view('f', USER, view)
    await relrag_obo.delete_relrag_file_reference('f', USER)
    assert [(r.method, str(r.url).split('?')[0]) for r in gateway] == [
        ('PUT', API + '/v1/collections/shared/external/knowledge-memberships'),
        ('POST', API + '/v1/collections/shared/search'),
        *[('GET', API + '/v1/external/files/f/content')] * 4,
        ('DELETE', API + '/v1/external/files/f'),
    ]
    assert json.loads(gateway[0].content) == {'knowledge_id': 'kb', 'operation': 'add', 'change_ref_ids': ['f']}
    assert json.loads(gateway[1].content)['filters'] == {'knowledge_id': {'eq': 'kb'}}
    assert [r.url.params.get('view') for r in gateway[2:6]] == ['status', None, 'passages', 'preview']
    assert all(r.url.params.get('collection_id') == 'shared' for r in gateway[2:])
    assert gateway[-1].url.params['mode'] == 'soft'
    for request in gateway:
        if passthrough:
            assert request.headers['Authorization'] == 'Bearer gateway-only'
            assert request.headers['X-Pass-X-RelRAG-OBO'] == 'user-only'
        else:
            assert request.headers['Authorization'] == 'Bearer user-only'
            assert 'X-Pass-X-RelRAG-OBO' not in request.headers


async def test_passthrough_does_not_delegate_to_another_path(gateway):
    kb = SimpleNamespace(meta={'external': {'source': {'name': 'other'}}})
    with pytest.raises(RuntimeError, match='RELRAG_API_URL'):
        await external._retrieve_relrag({**CONNECTION, 'endpoint': API + '/other'}, kb, 'query', 1, USER)
    assert not gateway
    relrag_obo.issue_openwebui_obo_assertion.assert_not_called()


async def test_managed_creation_uses_unique_native_provider_without_replacing_litellm(gateway, monkeypatch):
    meta = await knowledge._get_relrag_managed_knowledge_metadata()
    assert meta['external']['provider'] == 'relrag' and not meta['read_only']
    connections = knowledge._get_external_connections.return_value
    connections.append({**CONNECTION, 'id': 'duplicate'})
    with pytest.raises(HTTPException) as exc:
        await knowledge._get_relrag_managed_knowledge_metadata()
    assert exc.value.status_code == 503
    monkeypatch.setenv('RELRAG_LITELLM_URL', 'https://gateway.test/v1')
    connections.append(
        {
            'id': 'vector',
            'provider': 'litellm',
            'endpoint': 'https://gateway.test/v1',
            'auth_config': {'api_key': 'key'},
        }
    )
    meta = await knowledge._get_relrag_managed_knowledge_metadata()
    assert meta['external']['connection_id'] == 'vector' and meta['external']['provider'] == 'litellm'


async def test_disabled_writes_are_never_acknowledged_as_soft_deletion(gateway, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', False)
    with pytest.raises(RuntimeError, match='disabled'):
        await relrag_obo.delete_relrag_file_reference('file', USER)
    assert gateway == []
