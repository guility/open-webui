"""Authenticated requests for personal memory and persisted chat attachments."""

from typing import Literal

import httpx
from fastapi import HTTPException

from open_webui import config
from open_webui.models.config import Config
from open_webui.retrieval import relrag_obo
from open_webui.retrieval.external import KnowledgeSearchUnavailable

STORAGE_CONFIG_KEY = 'knowledge.private_storage'
PrivateProvider = Literal['openwebui', 'relrag']


def configured() -> bool:
    return bool(
        config.RELRAG_API_URL
        and config.RELRAG_OBO_OAUTH_PROVIDER
        and len((config.RELRAG_OBO_HMAC_SECRET or '').encode('utf-8')) >= 32
    )


async def _selection(request=None) -> tuple[PrivateProvider, bool]:
    # Keep on upgrade. Pin the choice for the entire request, even if an admin
    # saves a new setting during embedding or a multi-user reindex.
    state = getattr(request, 'state', None)
    selected = getattr(state, 'relrag_private_storage', None)
    if isinstance(selected, tuple):
        return selected
    provider = await Config.get(STORAGE_CONFIG_KEY)
    explicit = provider is not None
    if provider is None:
        provider = 'relrag' if config.RELRAG_PRIVATE_STORAGE else 'openwebui'
    if provider not in ('openwebui', 'relrag'):
        raise KnowledgeSearchUnavailable(503, 'Invalid private storage configuration.')
    if state is not None:
        state.relrag_private_storage = (provider, explicit)
    return provider, explicit


async def get_provider() -> PrivateProvider:
    provider, _ = await _selection()
    return provider


async def enabled(request=None) -> bool:
    provider, _ = await _selection(request)
    return provider == 'relrag'


async def guard_local_memory(request=None) -> bool:
    # After a switch back, stale vectors are only safe through the SQL-checked memory API.
    provider, explicit = await _selection(request)
    return explicit or provider == 'relrag'


def private_subject(user) -> str:
    # Existing attachments retain their original binding when the default changes.
    if not configured():
        raise HTTPException(503, 'RelRAG private storage is not configured.')
    try:
        return relrag_obo.get_openwebui_relrag_principal(user)
    except relrag_obo.MissingRelRAGIdentity as exc:
        raise HTTPException(403, 'RelRAG requires a linked sign-in identity.') from exc
    except RuntimeError as exc:
        raise HTTPException(503, 'RelRAG identity provider is not configured.') from exc


async def private_request(user, method: str, path: str, *, json=None, params=None, binary=False):
    # Port with the signed adapter on upgrade. No caller-supplied endpoint, owner or gateway key.
    subject = private_subject(user)
    try:
        token = relrag_obo.issue_openwebui_obo_assertion(subject)
    except RuntimeError as exc:
        raise HTTPException(503, 'RelRAG delegation is not configured.') from exc
    url = f'{config.RELRAG_API_URL.rstrip("/")}/v1/external/{path}'
    headers = relrag_obo.relrag_api_headers(token, binary=binary)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=10)) as client:
            response = await client.request(method, url, json=json, params=params, headers=headers)
    except httpx.TimeoutException as exc:
        raise HTTPException(504, 'RelRAG request timed out.') from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, 'Could not connect to RelRAG.') from exc
    if not response.is_success:
        code = response.status_code if response.is_error else 502
        message = {
            401: 'RelRAG authentication failed.',
            403: 'Access to private data denied.',
            404: 'Private index entry not found.',
            409: 'Private index not ready or embedding dimensions changed.',
            413: 'Document exceeds the RelRAG upload limit.',
            422: 'RelRAG could not extract text from this document.',
            429: 'RelRAG rate limit reached.',
            503: 'RelRAG indexing or search is temporarily unavailable.',
            504: 'RelRAG request timed out.',
        }.get(code, 'RelRAG private storage request failed.')
        raise HTTPException(code, message)
    if binary:
        return response.content
    try:
        payload = relrag_obo.decode_relrag_response(response, headers)
    except ValueError as exc:
        raise HTTPException(502, 'Invalid RelRAG response.') from exc
    if not isinstance(payload, dict):
        raise HTTPException(502, 'Invalid RelRAG response.')
    return payload
