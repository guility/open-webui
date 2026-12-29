"""Short-lived signed assertions for the RelRAG External Knowledge adapter."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Literal, NamedTuple
from urllib.parse import quote

import httpx


class RemovalTarget(NamedTuple):
    collection_id: str
    knowledge_id: str
    file_id: str
    keep_blob: bool
    action: str


class MissingRelRAGIdentity(RuntimeError):
    """Keep a missing user identity distinct from a missing server signing configuration."""


def get_openwebui_relrag_principal(user) -> str:
    """Return the configured OIDC subject, never Open WebUI's local user UUID."""
    from open_webui.config import RELRAG_OBO_OAUTH_PROVIDER

    if not RELRAG_OBO_OAUTH_PROVIDER:
        raise RuntimeError('RELRAG_OBO_OAUTH_PROVIDER is not configured')
    oauth = getattr(user, 'oauth', None)
    provider_identity = oauth.get(RELRAG_OBO_OAUTH_PROVIDER) if isinstance(oauth, dict) else None
    principal_id = provider_identity.get('sub') if isinstance(provider_identity, dict) else None
    if not isinstance(principal_id, str) or not principal_id.strip():
        raise MissingRelRAGIdentity('Authenticated Open WebUI user has no subject for the configured OIDC provider')
    return principal_id.strip()


def issue_openwebui_obo_assertion(
    principal_id: str,
    *,
    reindex_target: tuple[str, str, str] | None = None,
    chunking_target: tuple[str, str] | None = None,
    read_target: tuple[str, str | None, str | None] | None = None,
    removal_target: RemovalTarget | None = None,
) -> str:
    from open_webui.config import RELRAG_OBO_HMAC_SECRET

    secret = RELRAG_OBO_HMAC_SECRET or ''
    if len(secret.encode('utf-8')) < 32:
        raise RuntimeError('RelRAG OBO signing is not configured')
    if not principal_id:
        raise RuntimeError('Authenticated Open WebUI user is missing')

    now = int(time.time())
    header = {'alg': 'HS256', 'typ': 'JWT'}
    payload = {
        'iss': 'relrag-obo/open-webui',
        'aud': 'relrag-search',
        'sub': principal_id,
        'act': 'open-webui',
        'iat': now,
        'exp': now + 120,
        'jti': secrets.token_urlsafe(18),
    }
    if removal_target:
        if read_target or reindex_target or chunking_target:
            raise ValueError('Select only one maintenance scope')
        payload.update(
            scope='knowledge:remove',
            collection_id=removal_target.collection_id,
            knowledge_id=removal_target.knowledge_id,
            file_id=removal_target.file_id,
            keep_blob=removal_target.keep_blob,
            action=removal_target.action,
        )
    if read_target:
        if chunking_target or reindex_target:
            raise ValueError('Read and maintenance grants are mutually exclusive')
        collection_id, knowledge_id, file_id = read_target
        payload.update(scope='knowledge:read', collection_id=collection_id, knowledge_id=knowledge_id, file_id=file_id)
    if chunking_target:
        if reindex_target:
            raise ValueError('Select only one maintenance scope')
        collection_id, knowledge_id = chunking_target
        payload.update(scope='knowledge:chunking', collection_id=collection_id, knowledge_id=knowledge_id)
    if reindex_target:
        collection_id, knowledge_id, file_id = reindex_target
        payload.update(
            scope='knowledge:reindex', collection_id=collection_id, knowledge_id=knowledge_id, file_id=file_id
        )

    def encode(value: dict) -> str:
        raw = json.dumps(value, separators=(',', ':')).encode('utf-8')
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')

    signing_input = f'{encode(header)}.{encode(payload)}'
    signature = hmac.new(secret.encode('utf-8'), signing_input.encode('ascii'), hashlib.sha256).digest()
    signature_segment = base64.urlsafe_b64encode(signature).rstrip(b'=').decode('ascii')
    return f'{signing_input}.{signature_segment}'


# Keep on upgrade. Only use for RELRAG_API_URL. LiteLLM consumes Authorization
# and strips X-Pass- before forwarding the signed user assertion to RelRAG.
def relrag_api_headers(token: str, *, binary: bool = False) -> dict[str, str]:
    from open_webui.config import RELRAG_PASSTHROUGH_API_KEY, RELRAG_PASSTHROUGH_RESPONSE_FORMAT

    if RELRAG_PASSTHROUGH_API_KEY:
        headers = {
            'Authorization': f'Bearer {RELRAG_PASSTHROUGH_API_KEY}',
            'X-Pass-X-RelRAG-OBO': token,
            'Cache-Control': 'no-cache, no-store',
            'X-Pass-Cache-Control': 'no-cache, no-store',
        }
        if not binary and RELRAG_PASSTHROUGH_RESPONSE_FORMAT == 'msgpack':
            headers['Accept'] = headers['X-Pass-Accept'] = 'application/msgpack, application/json;q=0.5'
        return headers
    return {'Authorization': f'Bearer {token}'}


def decode_relrag_response(response: httpx.Response, headers: dict[str, str]):
    # Keep on upgrade. Negotiate only the passthrough response, never replay a write
    # for JSON fallback. Direct requests, previews and the Vector Store API stay unchanged.
    if 'X-Pass-Accept' in headers:
        media_type = response.headers.get('content-type', '').partition(';')[0].strip().lower()
        if media_type == 'application/msgpack':
            import msgspec

            return msgspec.msgpack.decode(response.content, type=dict[str, object])
        if media_type and media_type != 'application/json' and not media_type.endswith('+json'):
            raise ValueError('Unexpected RelRAG response content type')
    return response.json()


async def get_relrag_indexed_text(external_ref_id: str, user) -> str | None:
    """Read the parsed document text from the configured RelRAG collection."""
    return await get_relrag_file_view(external_ref_id, user, 'content')


# RelRAG keeps the extraction and preview tied to the original version. Port this
# authenticated handoff with the files route when upgrading Open WebUI.
async def get_relrag_file_view(external_ref_id: str, user, view: str, *, window=None):
    from open_webui.config import BYPASS_ADMIN_ACCESS_CONTROL, RELRAG_API_URL, RELRAG_S3_COLLECTION_ID

    if not RELRAG_S3_COLLECTION_ID:
        raise RuntimeError('RELRAG_S3_COLLECTION_ID is not configured')
    from open_webui.utils.access_control.files import has_access_to_file

    principal_id = get_openwebui_relrag_principal(user)
    bypass = getattr(user, 'role', None) == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL
    if not bypass and not await has_access_to_file(external_ref_id, 'read', user):
        return None
    token = issue_openwebui_obo_assertion(principal_id, read_target=(RELRAG_S3_COLLECTION_ID, None, external_ref_id))
    url = f'{RELRAG_API_URL.rstrip("/")}/v1/external/files/{quote(external_ref_id, safe="")}/content'
    headers = relrag_api_headers(token, binary=view == 'preview')
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            url,
            params={
                'collection_id': RELRAG_S3_COLLECTION_ID,
                **({'view': view} if view != 'content' else {}),
                **(window or {}),
            },
            headers=headers,
        )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    if view == 'preview':
        return response.content
    payload = decode_relrag_response(response, headers)
    if view in ('status', 'passages'):
        return payload
    if not isinstance(payload, dict) or not isinstance(payload.get('content'), str):
        raise RuntimeError('RelRAG returned an invalid indexed-text response')
    return payload['content']


async def sync_relrag_knowledge_memberships(
    knowledge_id: str,
    external_ref_ids: list[str],
    user,
    *,
    verify: bool = False,
    operation: Literal['add', 'remove'] | None = None,
) -> None:
    """Keep on upgrade. Only explicit reindexing can replace the full snapshot."""
    from open_webui.config import RELRAG_API_URL, RELRAG_S3_COLLECTION_ID

    if not RELRAG_S3_COLLECTION_ID:
        raise RuntimeError('RELRAG_S3_COLLECTION_ID is not configured')
    principal_id = get_openwebui_relrag_principal(user)
    token = issue_openwebui_obo_assertion(principal_id)
    headers = relrag_api_headers(token)
    url = (
        f'{RELRAG_API_URL.rstrip("/")}/v1/collections/{quote(RELRAG_S3_COLLECTION_ID, safe="")}'
        '/external/knowledge-memberships'
    )
    if operation is not None:
        # An old server must reject the delta rather than applying it as a full snapshot.
        body = {'operation': operation, 'change_ref_ids': external_ref_ids}
    else:
        body = {'external_ref_ids': external_ref_ids, **({'require_ready': True} if verify else {})}
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.put(
            url,
            json={'knowledge_id': knowledge_id, **body},
            headers=headers,
        )
        response.raise_for_status()
        if verify or operation is not None:
            result = decode_relrag_response(response, headers)
            if (
                not isinstance(result, dict)
                or result.get('knowledge_id') != knowledge_id
                or (operation is not None and result.get('operation') != operation)
                # Keep on upgrade. Zero updates also describes a successful retry.
                or type(result.get('matched')) is not int
                or result['matched'] != len(set(external_ref_ids))
                or type(result.get('updated')) is not int
                or result['updated'] < 0
            ):
                raise ValueError('Invalid RelRAG membership acknowledgement')


async def request_relrag_chunking(knowledge_id: str, user, payload: dict) -> dict:
    """Keep the target and destination server-side on Open WebUI upgrades."""
    from open_webui.config import RELRAG_API_URL, RELRAG_S3_COLLECTION_ID

    if user.role != 'admin' or not RELRAG_API_URL or not RELRAG_S3_COLLECTION_ID:
        raise RuntimeError('RelRAG chunking requires an administrator and a managed collection')
    token = issue_openwebui_obo_assertion(
        get_openwebui_relrag_principal(user), chunking_target=(RELRAG_S3_COLLECTION_ID, knowledge_id)
    )
    # Keep under LiteLLM's protected /external/files passthrough, alongside reindex.
    url = f'{RELRAG_API_URL.rstrip("/")}/v1/external/files/chunking/{quote(knowledge_id, safe="")}'
    headers = relrag_api_headers(token)
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, headers=headers, json=payload)
    response.raise_for_status()
    result = decode_relrag_response(response, headers)
    if (
        not isinstance(result, dict)
        or result.get('knowledge_id') != knowledge_id
        or result.get('collection_id') != RELRAG_S3_COLLECTION_ID
        or not isinstance(result.get('formats'), dict)
        or not isinstance(result.get('profiles'), dict)
        or not isinstance(result.get('group_modes'), list)
        or not isinstance(result.get('encoding'), str)
    ):
        raise ValueError('Incomplete chunking configuration from RelRAG')
    return result


async def reindex_relrag_file(
    knowledge_id: str, file_id: str, digest: str, user, *, incremental=False, operation_id: str | None = None
) -> bool:
    """Port with the admin reindex route. Authorize exactly one existing KB reference."""
    from open_webui.config import RELRAG_API_URL, RELRAG_S3_COLLECTION_ID

    if user.role != 'admin' or not RELRAG_S3_COLLECTION_ID:
        raise RuntimeError('RelRAG reindexing requires an administrator and a managed collection')
    token = issue_openwebui_obo_assertion(
        get_openwebui_relrag_principal(user), reindex_target=(RELRAG_S3_COLLECTION_ID, knowledge_id, file_id)
    )
    url = f'{RELRAG_API_URL.rstrip("/")}/v1/external/files/{quote(file_id, safe="")}/reindex'
    headers = relrag_api_headers(token)
    async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10)) as client:
        response = await client.post(
            url,
            headers=headers,
            json={
                'knowledge_id': knowledge_id,
                'collection_id': RELRAG_S3_COLLECTION_ID,
                # Keep on upgrade. The domain worker resolves and verifies the canonical S3 blob.
                'content_sha256': digest,
                **({'mode': 'incremental'} if incremental else {}),
                **({'operation_id': operation_id} if operation_id else {}),
            },
        )
    response.raise_for_status()
    result = decode_relrag_response(response, headers)
    if (
        not isinstance(result, dict)
        or result.get('status') != 'ready'
        or result.get('knowledge_id') != knowledge_id
        or result.get('file_id') != file_id
        or not result.get('document_id')
        or (incremental and type(result.get('unchanged')) is not bool)
    ):
        raise ValueError('Incomplete acknowledgement from RelRAG')
    return result.get('unchanged') is True


async def delete_relrag_file_reference(
    external_ref_id: str, user, mode: str = 'soft', *, knowledge_id: str | None = None, keep_blob: bool = False
) -> int | None:
    from open_webui.config import RELRAG_API_URL, RELRAG_MANAGED_STORAGE, RELRAG_S3_COLLECTION_ID

    if mode not in ('soft', 'trash', 'restore'):
        raise ValueError('Invalid managed file operation')
    if not RELRAG_MANAGED_STORAGE:
        if mode != 'soft':
            raise RuntimeError('RelRAG storage is disabled')
        return None
    if not RELRAG_S3_COLLECTION_ID:
        raise RuntimeError('RELRAG_S3_COLLECTION_ID is not configured')
    principal_id = get_openwebui_relrag_principal(user)
    if mode != 'soft':
        if not knowledge_id:
            raise ValueError('A knowledge base is required for scoped removal')
        token = issue_openwebui_obo_assertion(
            principal_id,
            removal_target=RemovalTarget(
                collection_id=RELRAG_S3_COLLECTION_ID,
                knowledge_id=knowledge_id,
                file_id=external_ref_id,
                keep_blob=keep_blob,
                action=mode,
            ),
        )
    else:
        token = issue_openwebui_obo_assertion(principal_id)
    headers = relrag_api_headers(token)
    url = f'{RELRAG_API_URL}/v1/external/files/{quote(external_ref_id, safe="")}'
    async with httpx.AsyncClient(timeout=15) as client:
        params = {'mode': mode, 'collection_id': RELRAG_S3_COLLECTION_ID}
        if mode == 'restore':
            response = await client.post(url + '/restore', json={}, params=params, headers=headers)
        else:
            response = await client.delete(url, params=params, headers=headers)
        response.raise_for_status()
        if mode == 'soft':
            return None
        result = decode_relrag_response(response, headers)
        if response.status_code == 200 and isinstance(result, dict):
            if mode == 'restore' and result == {
                'status': 'restored',
                'file_id': external_ref_id,
                'knowledge_id': knowledge_id,
            }:
                return None
            until = result.get('expires_at')
            if (
                mode == 'trash'
                and type(until) is int
                and until > time.time()
                and result == {'status': 'deleted', 'mode': 'trash', 'indexed': True, 'expires_at': until}
            ):
                return until
        raise RuntimeError('Invalid RelRAG removal acknowledgement')
