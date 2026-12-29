"""Regression tests for original-file references in RelRAG citations."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2] / 'backend'
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from open_webui.models.knowledge import Knowledges  # noqa: E402
from open_webui.retrieval import external, relrag_obo  # noqa: E402


@pytest.mark.parametrize(
    ('knowledge_id', 'external_ref_id', 'expected_file_id'),
    [
        ('knowledge-id', 'file-in-knowledge', 'file-in-knowledge'),
        ('another-knowledge-id', 'file-from-another-knowledge', None),
    ],
)
def test_managed_litellm_results_are_scoped_by_openwebui_knowledge_id(
    monkeypatch: pytest.MonkeyPatch,
    knowledge_id: str,
    external_ref_id: str,
    expected_file_id: str | None,
) -> None:
    response_body = {
        'data': [
            {
                'file_id': 'relrag-document-id',
                'filename': 'source.pdf',
                'content': [{'type': 'text', 'text': 'Relevant document passage.'}],
                'attributes': {
                    'document_id': 'relrag-document-id',
                    'knowledge_id': knowledge_id,
                    'external_ref_id': external_ref_id,
                    'source_file_name': 'source.pdf',
                    'source_file_type': 'pdf',
                    'chunk_id': 'chunk-9',
                    'page': 2,
                    'location': {'version': 1, 'type': 'pdf_page', 'page': 9},
                },
                'score': 0.82,
            }
        ]
    }
    request_payload: dict = {}
    sent_headers: dict = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return response_body

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def post(self, url: str, *, json: dict, headers: dict) -> FakeResponse:
            request_payload.update(json)
            sent_headers.update(headers)
            return FakeResponse()

    monkeypatch.setenv('RELRAG_LITELLM_URL', 'http://litellm/')
    monkeypatch.setattr(external.httpx, 'AsyncClient', FakeClient)
    monkeypatch.setattr(external, 'RELRAG_S3_COLLECTION_ID', 'relrag-collection')
    monkeypatch.setattr(
        Knowledges,
        'get_membership_file_names',
        AsyncMock(return_value={'file-in-knowledge': 'source.pdf'}),
    )
    monkeypatch.setattr(relrag_obo, 'get_openwebui_relrag_principal', lambda user: 'test-user')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda principal_id, **kw: 'assertion')
    sync_memberships = AsyncMock()
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', sync_memberships)

    knowledge = SimpleNamespace(
        id='knowledge-id',
        user_id='test-user',
        name='Knowledge',
        meta={
            'source': 'external',
            'external': {
                'provider': 'litellm',
                'source': {'type': 'collection', 'name': 'relrag-collection'},
            },
        },
    )
    result = asyncio.run(
        external._retrieve_litellm(
            {'endpoint': 'http://litellm', 'auth_config': {'api_key': 'test-key'}},
            knowledge,
            'Find the source passage',
            3,
            user=SimpleNamespace(id='test-user'),
        )
    )

    assert sent_headers == {'Authorization': 'Bearer test-key', 'X-API-Key': 'assertion'}
    assert request_payload['filters'] == {'knowledge_id': {'eq': 'knowledge-id'}}
    sync_memberships.assert_not_called()
    if expected_file_id is None:
        assert result == []
        return
    assert result[0]['metadata'].get('file_id') == expected_file_id
    assert result[0]['metadata']['source'] == 'knowledge-id:file-in-knowledge:chunk-9'
    assert result[0]['metadata'].get('source_file_name') == 'source.pdf'
    assert result[0]['metadata']['page'] == 2
    assert result[0]['metadata']['location'] == {
        'version': 1,
        'type': 'pdf_page',
        'page': 9,
    }
    assert result[0]['content'] == 'Relevant document passage.'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('endpoint', 'expected'),
    [
        ('https://gateway.test/v1', {'X-API-Key': 'signed-subject'}),
        ('https://gateway.test/v1-other', {}),
    ],
)
async def test_litellm_delegates_only_to_the_configured_relrag_gateway(monkeypatch, endpoint, expected):
    monkeypatch.setenv('RELRAG_LITELLM_URL', 'https://gateway.test/v1')
    monkeypatch.setattr(relrag_obo, 'get_openwebui_relrag_principal', lambda user: user.subject)
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda subject: f'signed-{subject}')
    search = AsyncMock(return_value={'data': []})
    monkeypatch.setattr(external, '_search_response', search)
    kb = SimpleNamespace(meta={'external': {'test_only': True, 'source': {'name': 'private'}}})
    await external._retrieve_litellm(
        {'endpoint': endpoint, 'auth_config': {'api_key': 'service'}},
        kb,
        'query',
        1,
        user=SimpleNamespace(subject='subject') if expected else None,
    )
    assert search.await_args.args[3] == {'Authorization': 'Bearer service', **expected}


@pytest.mark.asyncio
async def test_managed_search_rejects_wrong_gateway_before_sync(monkeypatch):
    monkeypatch.setenv('RELRAG_LITELLM_URL', 'https://trusted.test/v1')
    monkeypatch.setattr(external, 'RELRAG_S3_COLLECTION_ID', 'managed')
    sync = AsyncMock()
    monkeypatch.setattr(external, '_membership_file_names', sync)
    kb = SimpleNamespace(
        meta={'source': 'external', 'external': {'provider': 'litellm', 'source': {'name': 'managed'}}}
    )
    with pytest.raises(RuntimeError, match='RELRAG_LITELLM_URL'):
        await external._retrieve_litellm(
            {'endpoint': 'https://other.test/v1', 'auth_config': {'api_key': 'service'}}, kb, 'query', 1
        )
    sync.assert_not_awaited()


def test_managed_relrag_search_is_scoped_to_knowledge_id_and_filters_unrelated_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_payload: dict = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                'results': [
                    {
                        'content': 'Passage from the selected Knowledge.',
                        'document_title': 'selected.pdf',
                        'document_id': 'selected-document',
                        'chunk_id': 'chunk-3',
                        'location': {'version': 1, 'type': 'pdf_page', 'page': 3},
                        'metadata': {
                            'knowledge_id': 'knowledge-id',
                            'external_ref_id': 'file-in-knowledge',
                            'page': 2,
                        },
                        'score': 0.82,
                    },
                    {
                        'content': 'Passage from another Knowledge.',
                        'document_title': 'unrelated.txt',
                        'document_id': 'unrelated-document',
                        'metadata': {
                            'knowledge_id': 'another-knowledge-id',
                            'external_ref_id': 'file-from-another-knowledge',
                        },
                        'score': 0.81,
                    },
                ]
            }

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def post(self, url: str, *, json: dict, headers: dict) -> FakeResponse:
            request_payload.update(json)
            return FakeResponse()

    monkeypatch.setattr(external.httpx, 'AsyncClient', FakeClient)
    monkeypatch.setattr(external, 'RELRAG_S3_COLLECTION_ID', 'relrag-collection')
    monkeypatch.setattr(
        Knowledges,
        'get_membership_file_names',
        AsyncMock(return_value={'file-in-knowledge': 'selected.pdf'}),
    )
    monkeypatch.setattr(relrag_obo, 'get_openwebui_relrag_principal', lambda user: 'test-user')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda principal_id, **kw: 'assertion')
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', AsyncMock())

    knowledge = SimpleNamespace(
        id='knowledge-id',
        user_id='test-user',
        name='Knowledge',
        meta={
            'source': 'external',
            'external': {
                'provider': 'litellm',
                'source': {'type': 'collection', 'name': 'relrag-collection'},
            },
        },
    )
    result = asyncio.run(
        external._retrieve_relrag(
            {'endpoint': 'http://relrag-api:8000'},
            knowledge,
            'Find the source passage',
            3,
            user=SimpleNamespace(id='test-user'),
        )
    )

    assert request_payload['filters'] == {'knowledge_id': {'eq': 'knowledge-id'}}
    assert len(result) == 1
    assert result[0]['content'] == 'Passage from the selected Knowledge.'
    assert result[0]['metadata']['file_id'] == 'file-in-knowledge'
    assert result[0]['metadata']['location']['page'] == 3
    assert result[0]['metadata']['chunk_id'] == 'chunk-3'
    assert result[0]['metadata']['citation_key'] == 'knowledge-id:file-in-knowledge:chunk-3'


def test_managed_relrag_search_returns_no_results_when_knowledge_has_no_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(external, 'RELRAG_S3_COLLECTION_ID', 'relrag-collection')
    monkeypatch.setattr(Knowledges, 'get_membership_file_names', AsyncMock(return_value={}))
    monkeypatch.setattr(
        external.httpx,
        'AsyncClient',
        lambda *args, **kwargs: pytest.fail('RelRAG must not be queried without a Knowledge file'),
    )
    monkeypatch.setattr(relrag_obo, 'get_openwebui_relrag_principal', lambda user: 'test-user')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda principal_id, **kw: 'assertion')
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', AsyncMock())

    knowledge = SimpleNamespace(
        id='empty-knowledge-id',
        user_id='test-user',
        name='Empty Knowledge',
        meta={
            'source': 'external',
            'external': {
                'provider': 'litellm',
                'source': {'type': 'collection', 'name': 'relrag-collection'},
            },
        },
    )

    result = asyncio.run(
        external._retrieve_relrag(
            {'endpoint': 'http://relrag-api:8000'},
            knowledge,
            'Find anything',
            3,
            user=SimpleNamespace(id='test-user'),
        )
    )

    assert result == []
