"""RelRAG Compatible API, using the user's own upstream identity."""

import re
from functools import lru_cache

import httpx
from fastapi import HTTPException
from open_webui import config
from open_webui.models.knowledge import KnowledgeModel
from open_webui.retrieval import relrag_obo
from open_webui.retrieval.relrag_citations import source_location

PREFIX = 'ext:relrag-core:'
ID = r'[a-zA-Z0-9_~-][a-zA-Z0-9._~-]{0,254}'


@lru_cache(maxsize=1)
def _tls_context():
    # Preserve HTTPX certificate verification, including configured CA bundles.
    # Reading them on every call needlessly blocks the event loop.
    return httpx.create_ssl_context()


def gateway_client(timeout: float) -> httpx.AsyncClient:
    # Share only the trust store. Cookies and delegated headers stay request-local.
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, verify=_tls_context())


def api_headers(user) -> dict[str, str]:
    if not config.RELRAG_COMPATIBLE_API:
        raise HTTPException(404)
    if not config.RELRAG_PASSTHROUGH_API_KEY:
        raise HTTPException(503)
    try:
        subject = relrag_obo.get_openwebui_relrag_principal(user)
        token = relrag_obo.issue_openwebui_obo_assertion(subject)
    except relrag_obo.MissingRelRAGIdentity:
        raise HTTPException(403) from None
    except RuntimeError:
        raise HTTPException(503) from None
    # Core uses JSON and original bytes, never the legacy MessagePack negotiation.
    return relrag_obo.relrag_api_headers(token, binary=True)


def checked_citation(citation, knowledge_id, file_id, location) -> dict:
    if (
        not isinstance(citation, dict)
        or citation.get('knowledge_id') != knowledge_id
        or citation.get('file_id') != file_id
    ):
        raise ValueError('Unexpected citation scope')
    version = citation.get('version_id')
    element = citation.get('element_id')
    if not all(isinstance(key, str) and re.fullmatch(ID, key) for key in (knowledge_id, file_id, version, element)):
        raise ValueError('Invalid citation identifiers')
    path = f'/v1/knowledge-bases/{knowledge_id}/files/{file_id}/versions/{version}/elements/{element}'
    if (
        citation.get('href') != path
        or not source_location(location)
        or source_location(location) != citation.get('location')
    ):
        raise ValueError('Unexpected citation target')
    return citation


def identifier(virtual_id: str) -> str:
    kb = virtual_id.removeprefix(PREFIX)
    if not virtual_id.startswith(PREFIX) or not re.fullmatch(ID, kb):
        raise ValueError('Malformed virtual ID')
    return kb


def virtual_kb(kb: str, entry: dict | None = None) -> KnowledgeModel:
    # Only a placeholder is constructed without an authenticated user. Loading a
    # saved chat on another account never reads cached names or grants.
    if entry and (entry['knowledge_id'] != kb or not re.fullmatch(ID, entry['collection_id'])):
        raise ValueError('Unexpected catalogue entry')
    return KnowledgeModel(
        id=PREFIX + kb,
        name=entry['name'] if entry else 'RelRAG',
        description='',
        user_id='',
        created_at=0,
        updated_at=0,
        meta={
            'source': 'external',
            'read_only': True,
            'external': {
                'provider': 'relrag',
                'connection_id': 'relrag-core',
                'source': {'type': 'collection', 'name': kb},
                'effective_role': entry['effective_role'] if entry else None,
                'capabilities': {'retrieve': True},
            },
        },
    )


async def _get(client, user, path, **params):
    response = await client.get(f'{config.RELRAG_API_URL}/v1/{path}', params=params, headers=api_headers(user))
    response.raise_for_status()
    return response.json()


async def resolve_element(user, citation):
    """Read one immutable element as the current user. Never replay text or a URL from chat."""
    kb, file_id = citation['knowledge_id'], citation['file_id']
    expected = checked_citation(citation, kb, file_id, citation['location'])
    try:
        async with gateway_client(10) as client:
            data = await _get(client, user, expected['href'].removeprefix('/v1/'))
        current = checked_citation(data.get('citation'), kb, file_id, expected['location'])
        if current['href'] != expected['href'] or not isinstance(data.get('text'), str) or not data['text'].strip():
            raise PermissionError
        return data
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise PermissionError from None


async def catalogue(user, query):
    if not user or not config.RELRAG_COMPATIBLE_API:
        return []
    async with gateway_client(10) as client:
        profile = await _get(client, user, 'capabilities')
        if (
            profile.get('contract') != 'RelRAG Compatible API'
            or profile.get('version') != '0.2.0-draft'
            or 'core' not in profile['profiles']
        ):
            raise ValueError('Unsupported profile')
        result = []
        seen = set()
        cursor = None
        for _ in range(100):
            page = await _get(client, user, 'knowledge-bases', **({'cursor': cursor} if cursor else {}))
            for row in page['items']:
                kb = identifier(PREFIX + row['knowledge_id'])
                if query in row['name'].lower():
                    result.append(virtual_kb(kb, row))
            cursor = page['next_cursor']
            if cursor is None:
                return result
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        raise ValueError('Incomplete catalogue')


async def lookup(virtual_id, user):
    if not config.RELRAG_COMPATIBLE_API:
        return None
    try:
        kb = identifier(virtual_id)
        async with gateway_client(10) as client:
            row = await _get(client, user, f'knowledge-bases/{kb}')
        return virtual_kb(kb, row)
    except (HTTPException, ValueError, KeyError, TypeError, httpx.HTTPError):
        return None


async def search(virtual_id, user, query, limit, file_id):
    kb = identifier(virtual_id)
    filters = {'knowledge_id': {'eq': kb}}
    if file_id is not None:
        filters['external_ref_id'] = {'eq': file_id}
    api = config.RELRAG_API_URL.rstrip('/') + '/v1'
    # Both endpoints must be bound to the same configured RelRAG gateway.
    vector = config.get_relrag_litellm_url() == api and bool(config.RELRAG_PASSTHROUGH_API_KEY)
    async with gateway_client(30) as client:
        row = await _get(client, user, f'knowledge-bases/{kb}')
        knowledge = virtual_kb(kb, row)
        endpoint = 'vector_stores' if vector else 'collections'
        payload = {'query': query, 'filters': filters, 'max_num_results' if vector else 'limit': limit}
        response = await client.post(
            f'{api}/{endpoint}/{row["collection_id"]}/search',
            headers=api_headers(user),
            json=payload,
        )
        response.raise_for_status()
        body = response.json()
    generation = body['generation_id']
    if not isinstance(generation, str) or not generation:
        raise ValueError('Missing search generation')
    names = {}
    for hit in body['data' if vector else 'results']:
        metadata = hit['attributes' if vector else 'metadata']
        ref = metadata['external_ref_id']
        if metadata['knowledge_id'] != kb or (file_id is not None and ref != file_id):
            raise ValueError('Unrequested file')
        if vector and metadata['document_id'] != hit['file_id']:
            raise ValueError('Unexpected document')
        if not (metadata if vector else hit).get('citation'):
            raise ValueError('Missing citation')
        names[ref] = metadata['source_file_name']
    return body, 'litellm' if vector else 'relrag', knowledge.model_copy(update={'id': kb}), names
