import asyncio
import json
import logging
import math
import re
import statistics
import time
from itertools import zip_longest
from typing import Any, Optional
from urllib.parse import quote

import aiohttp
import httpx
from fastapi import HTTPException

from open_webui import config as webui_config
from open_webui.config import RELRAG_S3_COLLECTION_ID
from open_webui.env import AIOHTTP_CLIENT_SESSION_SSL
from open_webui.models.access_grants import AccessGrants
from open_webui.models.config import Config
from open_webui.models.knowledge import KnowledgeModel, Knowledges
from open_webui.retrieval import relrag_compatible
from open_webui.retrieval.relrag_citations import passage_metadata
from open_webui.retrieval.relrag_managed import (
    RelRAGSearchOptions,
    is_relrag_collection,
    is_relrag_connection,
    is_relrag_file,
)
from open_webui.retrieval.relrag_obo import decode_relrag_response, relrag_api_headers
from open_webui.utils.session_pool import get_session

log = logging.getLogger(__name__)

EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY = 'external_knowledge.connections'
IDENTIFIER_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

# OpenAI caps vector store search at 50 results and list pages at 100 stores.
OPENAI_VECTOR_STORE_MAX_RESULTS = 50
OPENAI_VECTOR_STORE_PAGE_SIZE = 100
# Stops a server that always reports more pages; allows 10,000 stores.
OPENAI_VECTOR_STORE_MAX_PAGES = 100


async def _get_external_connection(connection_id: str) -> Optional[dict]:
    connections = await Config.get(EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY, []) or []
    return next((connection for connection in connections if connection.get('id') == connection_id), None)


def _get_path(data: Any, path: Optional[str], default=None):
    if not path:
        return default
    value = data
    for part in path.split('.'):
        if isinstance(value, dict):
            value = value.get(part, default)
        else:
            return default
    return value


def _normalize_result(result: dict, mapping: dict, knowledge: KnowledgeModel, distance: Optional[float] = None) -> dict:
    content = _get_path(result, mapping.get('content_field', 'content'), '')
    title = _get_path(result, mapping.get('title_field', 'title'), None)
    source = _get_path(result, mapping.get('source_field', 'source'), None)
    url = _get_path(result, mapping.get('url_field', 'url'), None)
    document_id = _get_path(result, mapping.get('document_id_field', 'document_id'), None)
    page = _get_path(result, mapping.get('page_field', 'page'), None)
    metadata = _get_path(result, mapping.get('metadata_field', 'metadata'), {}) or {}
    score = _get_path(result, mapping.get('score_field', 'score'), distance)

    if not isinstance(metadata, dict):
        metadata = {'external_metadata': metadata}

    metadata = dict(metadata)
    metadata.pop('citation_key', None)
    source_name = source or title or metadata.get('source') or metadata.get('name') or knowledge.name
    metadata.update(
        {
            'name': title or metadata.get('name') or source_name,
            'source': source_name,
            'url': url,
            'knowledge_id': knowledge.id,
            'knowledge_name': knowledge.name,
            'external': True,
        }
    )
    # external results are not Open WebUI files, even when the payload carries a file_id
    metadata.pop('file_id', None)
    if page is not None:
        metadata['page'] = page
    if document_id is not None:
        metadata['document_id'] = document_id

    return {
        'content': content,
        'metadata': metadata,
        'distance': score,
    }


def _source_config(knowledge: KnowledgeModel) -> dict:
    external = (knowledge.meta or {}).get('external', {})
    source = external.get('source') or {}
    return source.get('config') or {}


def _root_field(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    return path.split('.')[0]


def _safe_identifier(value: str, label: str) -> str:
    if not value or not IDENTIFIER_RE.match(value):
        raise RuntimeError(f'Invalid {label}')
    return value


async def _retrieve_qdrant(connection, auth_config, knowledge, query, count, embedding_function) -> list[dict]:
    try:
        from qdrant_client import QdrantClient
    except ImportError as exc:
        raise RuntimeError('qdrant-client is not installed') from exc

    if not embedding_function:
        raise RuntimeError('Embedding function is not configured')

    config = connection.get('config') or {}
    external = (knowledge.meta or {}).get('external', {})
    source = external.get('source') or {}
    collection_name = source.get('name')
    if not collection_name:
        raise RuntimeError('External source collection is not configured')
    source_config = _source_config(knowledge)
    vector_field = source_config.get('vector_field') or None

    vector = await embedding_function(query, prefix=await Config.get('rag.embedding_query_prefix'))

    def _search():
        client = QdrantClient(
            url=connection.get('endpoint'),
            api_key=(auth_config or {}).get('api_key'),
            timeout=config.get('timeout') or 30,
        )
        return client.query_points(
            collection_name=collection_name,
            query=vector,
            using=vector_field,
            limit=count,
        )

    response = await asyncio.to_thread(_search)
    mapping = {
        'content_field': source_config.get('content_field') or 'payload.text',
        'metadata_field': source_config.get('metadata_field') or 'payload.metadata',
        'document_id_field': source_config.get('document_id_field') or 'id',
        'score_field': 'score',
    }

    normalized = []
    for point in response.points:
        normalized.append(_normalize_result(point.model_dump(), mapping, knowledge, distance=point.score))
    return normalized


async def _retrieve_milvus(connection, auth_config, knowledge, query, count, embedding_function) -> list[dict]:
    try:
        from pymilvus import MilvusClient
    except ImportError as exc:
        raise RuntimeError('pymilvus is not installed') from exc

    if not embedding_function:
        raise RuntimeError('Embedding function is not configured')

    config = connection.get('config') or {}
    external = (knowledge.meta or {}).get('external', {})
    source = external.get('source') or {}
    collection_name = source.get('name')
    if not collection_name:
        raise RuntimeError('Milvus collection is not configured')
    source_config = _source_config(knowledge)
    vector_field = source_config.get('vector_field') or 'vector'
    content_field = source_config.get('content_field') or 'data.text'
    metadata_field = source_config.get('metadata_field') or 'metadata'

    vector = await embedding_function(query, prefix=await Config.get('rag.embedding_query_prefix'))

    def _search():
        client_kwargs = {
            'uri': connection.get('endpoint'),
        }
        token = (auth_config or {}).get('api_key') or (auth_config or {}).get('token')
        if token:
            client_kwargs['token'] = token
        if config.get('db_name'):
            client_kwargs['db_name'] = config.get('db_name')

        client = MilvusClient(**client_kwargs)
        output_fields = {
            field
            for field in (
                _root_field(content_field),
                _root_field(metadata_field),
                _root_field(source_config.get('document_id_field')),
            )
            if field and field != vector_field
        }
        kwargs = {
            'collection_name': collection_name,
            'data': [vector],
            'anns_field': vector_field,
            'limit': count,
            'output_fields': list(output_fields),
        }
        return client.search(**kwargs)

    response = await asyncio.to_thread(_search)
    mapping = {
        'content_field': content_field,
        'metadata_field': metadata_field,
        'document_id_field': source_config.get('document_id_field') or 'id',
        'score_field': 'distance',
    }

    normalized = []
    for hit in response[0] if response else []:
        item = dict(hit)
        entity = item.get('entity') or {}
        result = {
            **entity,
            'id': item.get('id') or entity.get('id'),
            'distance': item.get('distance'),
        }
        normalized.append(_normalize_result(result, mapping, knowledge, distance=item.get('distance')))
    return normalized


async def _retrieve_pgvector(connection, auth_config, knowledge, query, count, embedding_function) -> list[dict]:
    try:
        import psycopg
        from pgvector import Vector
        from pgvector.psycopg import register_vector
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError('psycopg and pgvector are required for pgvector retrieval') from exc

    if not embedding_function:
        raise RuntimeError('Embedding function is not configured')

    config = connection.get('config') or {}
    external = (knowledge.meta or {}).get('external', {})
    source = external.get('source') or {}
    collection_name = source.get('name')
    if not collection_name:
        raise RuntimeError('pgvector collection is not configured')
    source_config = _source_config(knowledge)
    table_name = source_config.get('table_name') or 'document_chunk'
    collection_field = source_config.get('collection_field') or 'collection_name'
    content_field = source_config.get('content_field') or 'text'
    vector_field = source_config.get('vector_field') or 'vector'
    metadata_field = source_config.get('metadata_field') or 'vmetadata'
    document_id_field = source_config.get('document_id_field') or 'id'

    vector = await embedding_function(query, prefix=await Config.get('rag.embedding_query_prefix'))

    def _search():
        from psycopg import sql

        table_identifier = sql.SQL('.').join(
            sql.Identifier(_safe_identifier(part, 'table name')) for part in table_name.split('.')
        )
        collection_identifier = sql.Identifier(_safe_identifier(collection_field, 'collection field'))
        content_identifier = sql.Identifier(_safe_identifier(content_field, 'content field'))
        vector_identifier = sql.Identifier(_safe_identifier(vector_field, 'vector field'))
        document_id_identifier = sql.Identifier(_safe_identifier(document_id_field, 'document id field'))
        metadata_sql = (
            sql.Identifier(_safe_identifier(metadata_field, 'metadata field'))
            if metadata_field
            else sql.SQL("'{}'::jsonb")
        )

        with psycopg.connect(
            connection.get('endpoint'),
            row_factory=dict_row,
            connect_timeout=config.get('timeout') or 30,
        ) as conn:
            register_vector(conn)
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL(
                        """
                    SELECT {document_id} AS id,
                           {content} AS content,
                           {metadata} AS metadata,
                           {vector_column} <=> %s AS distance
                    FROM {table_name}
                    WHERE {collection} = %s
                    ORDER BY distance ASC
                    LIMIT %s
                    """
                    ).format(
                        document_id=document_id_identifier,
                        content=content_identifier,
                        metadata=metadata_sql,
                        vector_column=vector_identifier,
                        table_name=table_identifier,
                        collection=collection_identifier,
                    ),
                    (Vector(vector), collection_name, count),
                )
                return cur.fetchall()

    rows = await asyncio.to_thread(_search)
    mapping = {
        'content_field': 'content',
        'metadata_field': 'metadata',
        'document_id_field': 'id',
        'score_field': 'distance',
    }
    return [_normalize_result(row, mapping, knowledge, distance=row.get('distance')) for row in rows]


# Keep this HTTPException subclass on upgrade. Tools propagate it by type and
# synchronous chat would otherwise convert every upstream error to HTTP 400.
class KnowledgeSearchUnavailable(HTTPException):
    def __init__(self, status_code=503, detail=None):
        messages = {
            400: 'Сервис поиска отклонил запрос. Проверьте параметры поиска и идентификатор индекса.',
            401: 'Сервис поиска отклонил авторизацию. Проверьте учётные данные и доступ к индексу.',
            403: 'Нет доступа к указанному индексу. Проверьте права учётной записи.',
            404: 'Сервис поиска не нашёл ресурс. Проверьте адрес подключения и идентификатор индекса.',
            422: 'Сервис поиска не смог обработать запрос. Проверьте формат параметров поиска.',
            429: 'Превышен лимит запросов к сервису поиска. Повторите запрос позже.',
            502: 'Получен некорректный ответ от сервиса поиска.',
            503: 'Поиск по базе знаний временно недоступен. Повторите запрос позже.',
            504: 'Сервис поиска не ответил вовремя. Повторите запрос позже.',
        }
        super().__init__(status_code, detail or messages.get(status_code, 'Ошибка внешнего сервиса поиска.'))


def _search_error(exc):
    # Never pass through gateway bodies, headers or exception URLs. They may contain credentials.
    from open_webui.retrieval.relrag_obo import MissingRelRAGIdentity

    if isinstance(exc, MissingRelRAGIdentity):
        return KnowledgeSearchUnavailable(403, 'Для доступа к индексу войдите через настроенный провайдер OIDC.')
    if isinstance(exc, RuntimeError):
        return KnowledgeSearchUnavailable(503, 'Сервер не настроен для передачи идентификатора пользователя в RelRAG.')
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return KnowledgeSearchUnavailable(code if 400 <= code < 600 else 502)
    if isinstance(exc, httpx.TimeoutException):
        return KnowledgeSearchUnavailable(504)
    if isinstance(exc, httpx.InvalidURL):
        return KnowledgeSearchUnavailable(400, 'Проверьте адрес подключения к сервису поиска.')
    if isinstance(exc, ValueError):
        return KnowledgeSearchUnavailable(502)
    return KnowledgeSearchUnavailable()


async def _search_response(client, url, payload, headers):
    try:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        return decode_relrag_response(response, headers)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise _search_error(exc) from None


def _scoped_collection(knowledge, provider):
    external = (knowledge.meta or {}).get('external') or {}
    source = external.get('source') or {}
    scoped = is_relrag_collection(knowledge.meta, RELRAG_S3_COLLECTION_ID)
    if scoped:
        if provider not in ('relrag', 'litellm') or source.get('type', 'collection') != 'collection':
            raise KnowledgeSearchUnavailable()
    elif external.get('managed_storage') == 'relrag_s3' or (
        provider in ('relrag', 'litellm') and RELRAG_S3_COLLECTION_ID and source.get('name') == RELRAG_S3_COLLECTION_ID
    ):
        # A stale binding must never turn a shared index into an unfiltered search.
        raise KnowledgeSearchUnavailable()
    return scoped


def _passage_identity(kb, file_id, name, passage):
    try:
        identity = passage_metadata(kb, file_id, name, passage)
        if 'citation' in passage:
            identity['citation'] = relrag_compatible.checked_citation(
                passage['citation'], kb, file_id, passage.get('location')
            )
        return identity
    except ValueError:
        raise KnowledgeSearchUnavailable(502) from None


def _normalize_passages(body, provider, knowledge, file_names):
    direct = provider == 'relrag'
    results = body.get('results' if direct else 'data') if isinstance(body, dict) else None
    if not isinstance(results, list) or body.get('error'):
        raise KnowledgeSearchUnavailable(502)

    normalized = []
    for result in results:
        if not isinstance(result, dict):
            raise KnowledgeSearchUnavailable(502)
        attributes = result.get('metadata' if direct else 'attributes')
        if not isinstance(attributes, dict):
            attributes = {}
        file_id = attributes.get('external_ref_id')
        if file_names is not None and (
            attributes.get('knowledge_id') != knowledge.id or not isinstance(file_id, str) or file_id not in file_names
        ):
            continue

        content = result.get('content')
        if not isinstance(content, str if direct else list):
            raise KnowledgeSearchUnavailable(502)
        if not direct:
            if any(not isinstance(part, dict) or not isinstance(part.get('text'), str) for part in content):
                raise KnowledgeSearchUnavailable(502)
            content = '\n'.join(part['text'] for part in content if part['text'])
        if not content:
            continue
        hit = _normalize_result(
            {
                'content': content,
                'title': result.get('document_title' if direct else 'filename'),
                'document_id': result.get('document_id')
                if direct
                else attributes.get('document_id') or result.get('file_id'),
                'metadata': attributes,
                'score': result.get('score'),
            },
            {},
            knowledge,
        )
        if file_names is not None:
            passage = {**attributes, **result} if direct else attributes
            hit['metadata'].update(_passage_identity(knowledge.id, file_id, file_names[file_id], passage))
        normalized.append(hit)
    return normalized


async def _membership_file_names(knowledge, file_id=None) -> dict[str, str]:
    # Preserve on upgrade. Searching must never write to the shared RelRAG index.
    if (knowledge.meta.get('external') or {}).get('test_only'):
        return {}
    try:
        if file_id is not None:
            return await Knowledges.get_membership_file_names(knowledge.id, file_id=file_id)
        return await Knowledges.get_membership_file_names(knowledge.id)
    except Exception as exc:
        raise KnowledgeSearchUnavailable() from exc


async def resolve_relrag_file_knowledge(item, file, user) -> tuple[bool, KnowledgeModel | None]:
    """Keep both native tools and chat retrieval on the same file scope on upgrade.

    Only False permits the legacy local vector lookup. A stale or ambiguous
    managed attachment must never fall back to the local index or a whole KB.
    """
    if not file or not user or file.id != item.get('id'):
        return True, None
    parent = item.get('collection')
    legacy_id = parent.get('id') if isinstance(parent, dict) else None
    kb_id = item.get('knowledge_id') or legacy_id
    if legacy_id and legacy_id != kb_id:
        return True, None
    managed = (getattr(file, 'meta', None) or {}).get('relrag_managed') is True or is_relrag_file(
        file, webui_config.S3_BUCKET_NAME
    )
    if not managed:
        return False, None
    # Resolve membership from Open WebUI, never from the supplied file snapshot.
    parents = await Knowledges.get_knowledges_by_file_id(file.id)
    matching = [
        kb for kb in parents if (not kb_id or kb.id == kb_id) and is_relrag_collection(kb.meta, RELRAG_S3_COLLECTION_ID)
    ]
    if len(matching) != 1:
        return True, None
    kb = matching[0]
    if (
        kb.user_id == user.id
        or (user.role == 'admin' and webui_config.BYPASS_ADMIN_ACCESS_CONTROL)
        or await AccessGrants.has_access(
            user_id=user.id, resource_type='knowledge', resource_id=kb.id, permission='read'
        )
    ):
        return True, kb
    return True, None


async def _search_passages(
    provider, connection, knowledge, user, url, payload, headers, file_names, timing=None, *, file_id=None
):
    if _scoped_collection(knowledge, provider):
        if file_names is None:
            file_names = await _membership_file_names(knowledge, file_id)
        if not file_names and not knowledge.meta['external'].get('test_only'):
            return []
        payload['filters'] = {'knowledge_id': {'eq': knowledge.id}}
        if file_id is not None:
            # Filter before ranking and independently validate the returned
            # external_ref_id. Vector Store file_id can refer to a deduplicated document.
            if file_id not in file_names:
                return []
            payload['filters']['external_ref_id'] = {'eq': file_id}
            file_names = {file_id: file_names[file_id]}
    elif file_id is not None:
        raise KnowledgeSearchUnavailable()
    timeout = (connection.get('config') or {}).get('timeout') or 30
    # Keep on upgrade. Use the regular scoped client even for an unsaved admin probe.
    if timing is not None:
        options = payload if provider == 'relrag' else payload['ranking_options']['relrag']
        options['trace_search'] = True
        if 'benchmark_embedding' in timing:
            options['benchmark_embedding'] = timing['benchmark_embedding']
        headers['Cache-Control'] = 'no-cache'
        timing['sent'] = time.perf_counter()
    async with httpx.AsyncClient(timeout=timeout) as client:
        body = await _search_response(client, url, payload, headers)
    if timing is not None:
        timing['received'] = time.perf_counter()
    return _normalize_passages(body, provider, knowledge, file_names)


async def _folder_delegates_knowledge(uid, folder_id, knowledge):
    # Recheck both ends of the share at signing time. A client-provided folder id
    # or an earlier snapshot of folder.data cannot by itself grant KB access.
    from open_webui.models.folders import Folders
    from open_webui.utils.access_control.files import get_owner_accessible_folder_files
    from open_webui.utils.access_control.folders import has_folder_access

    folder = await Folders.get_folder_by_id(folder_id)
    if not folder or not await has_folder_access(uid, folder, 'read', db=None):
        return False
    if not webui_config.BYPASS_ADMIN_ACCESS_CONTROL and folder.user_id != knowledge.user_id:
        if not await AccessGrants.has_access(
            user_id=folder.user_id, resource_type='knowledge', resource_id=knowledge.id, permission='read'
        ):
            return False
    return any(
        entry.get('type') == 'collection' and entry.get('id') == knowledge.id
        for entry in await get_owner_accessible_folder_files(folder)
    )


async def _relrag_assertion(user, knowledge, provider, file_id, folder_id=None):
    from open_webui.retrieval.relrag_obo import (
        get_openwebui_relrag_principal,
        issue_openwebui_obo_assertion,
    )

    try:
        principal = get_openwebui_relrag_principal(user)
        if not _scoped_collection(knowledge, provider) or knowledge.meta['external'].get('test_only'):
            return issue_openwebui_obo_assertion(principal)

        # Check live grants at the signing boundary, including direct tool and benchmark calls.
        uid = user.get('id') if isinstance(user, dict) else getattr(user, 'id', None)
        role = user.get('role') if isinstance(user, dict) else getattr(user, 'role', None)
        if not uid or not (
            uid == knowledge.user_id
            or (role == 'admin' and webui_config.BYPASS_ADMIN_ACCESS_CONTROL)
            or await AccessGrants.has_access(
                user_id=uid, resource_type='knowledge', resource_id=knowledge.id, permission='read'
            )
            or (folder_id and await _folder_delegates_knowledge(uid, folder_id, knowledge))
        ):
            raise KnowledgeSearchUnavailable(403)
        return issue_openwebui_obo_assertion(principal, read_target=(RELRAG_S3_COLLECTION_ID, knowledge.id, file_id))
    except RuntimeError as exc:
        raise _search_error(exc) from None


async def _retrieve_relrag(
    connection, knowledge, query, count, user=None, *, file_names=None, timing=None, file_id=None, folder_id=None
) -> list[dict]:
    source = ((knowledge.meta or {}).get('external') or {}).get('source') or {}
    collection_id = source.get('name')
    if not collection_id:
        raise RuntimeError('RelRAG Search Index UUID is not configured')
    if not is_relrag_connection(connection, 'relrag'):
        raise RuntimeError('RelRAG knowledge requires the configured RELRAG_API_URL')
    token = await _relrag_assertion(user, knowledge, 'relrag', file_id, folder_id)
    config = connection.get('config') or {}
    endpoint = connection['endpoint']
    url = f'{endpoint.rstrip("/")}/v1/collections/{quote(str(collection_id), safe="")}/search'
    payload = {
        'query': query,
        'limit': count,
        'fusion': config.get('fusion', 'rrf'),
        'candidate_limit': config.get('candidate_limit', 100),
        **RelRAGSearchOptions.model_validate(config).search_payload(),
    }
    headers = relrag_api_headers(token)
    return await _search_passages(
        'relrag', connection, knowledge, user, url, payload, headers, file_names, timing, file_id=file_id
    )


async def _retrieve_litellm(
    connection, knowledge, query, count, user=None, *, file_names=None, timing=None, file_id=None, folder_id=None
) -> list[dict]:
    source = ((knowledge.meta or {}).get('external') or {}).get('source') or {}
    vector_store_id = source.get('name')
    if not vector_store_id:
        raise RuntimeError('LiteLLM vector store ID is not configured')
    api_key = (connection.get('auth_config') or {}).get('api_key')
    if not api_key:
        raise RuntimeError('LiteLLM API key is not configured')
    endpoint = (connection.get('endpoint') or '').rstrip('/')
    url = f'{endpoint}/vector_stores/{quote(str(vector_store_id), safe="")}/search'
    payload = {'query': query, 'max_num_results': count}
    scoped = _scoped_collection(knowledge, 'litellm')
    headers = {'Authorization': f'Bearer {api_key}'}
    if is_relrag_connection(connection, 'litellm'):
        assertion = await _relrag_assertion(user, knowledge, 'litellm', file_id, folder_id)
        # Forward delegation only to the configured gateway. Keep standard
        # Vector Store authentication for legacy connections on other routes.
        if webui_config.RELRAG_PASSTHROUGH_API_KEY and endpoint == webui_config.RELRAG_API_URL.rstrip('/') + '/v1':
            headers.update({'X-Pass-X-RelRAG-OBO': assertion, 'Cache-Control': 'no-cache, no-store',
                            'X-Pass-Cache-Control': 'no-cache, no-store'})
        else:
            headers['X-API-Key'] = assertion
        # Keep on upgrade. Only the trusted RelRAG gateway accepts this Vector Store extension.
        options = RelRAGSearchOptions.model_validate(connection.get('config') or {})
        payload['ranking_options'] = {'relrag': options.search_payload()}
    elif scoped:
        raise RuntimeError('RelRAG knowledge requires the configured RELRAG_LITELLM_URL')

    return await _search_passages(
        'litellm', connection, knowledge, user, url, payload, headers, file_names, timing, file_id=file_id
    )


async def _openai_vector_store_request(
    connection: dict,
    auth_config: Optional[dict],
    method: str,
    path: str,
    params: Optional[dict] = None,
    json: Optional[dict] = None,
) -> dict:
    """Call an OpenAI-compatible vector store API (OpenAI, LiteLLM, Azure OpenAI v1 at /openai/v1)."""
    base_url = (connection.get('endpoint') or '').strip().rstrip('/')
    if not base_url:
        raise RuntimeError('Endpoint is not configured')

    headers = {'Accept': 'application/json'}
    api_key = (auth_config or {}).get('api_key')
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'

    timeout = aiohttp.ClientTimeout(total=(connection.get('config') or {}).get('timeout') or 30)
    session = await get_session()
    try:
        async with session.request(
            method,
            f'{base_url}{path}',
            headers=headers,
            params=params,
            json=json,
            timeout=timeout,
            ssl=AIOHTTP_CLIENT_SESSION_SSL,
        ) as r:
            if r.status >= 400:
                detail = (await r.text())[:500]
                raise RuntimeError(f'Vector store request failed ({r.status}): {detail}')
            try:
                data = await r.json(content_type=None)
            except ValueError as exc:
                raise RuntimeError(f'Vector store endpoint returned a non-JSON response ({r.status})') from exc
    except aiohttp.ClientError as exc:
        raise RuntimeError(f'Vector store request failed: {exc}') from exc

    if not isinstance(data, dict):
        raise RuntimeError('Vector store endpoint returned an unexpected response')
    return data


def get_vector_store_ids(source: dict) -> list[str]:
    """Store IDs a text-search source covers; older sources keep a single ID in `name`."""
    ids = (source.get('config') or {}).get('vector_store_ids')
    if not isinstance(ids, list):
        ids = (source.get('name') or '').split(',')
    return list(dict.fromkeys(str(store_id).strip() for store_id in ids if str(store_id).strip()))


async def _search_openai_vector_store(connection, auth_config, knowledge, vector_store_id, query, count) -> list[dict]:
    data = await _openai_vector_store_request(
        connection,
        auth_config,
        'POST',
        f'/vector_stores/{quote(vector_store_id, safe="")}/search',
        json={
            'query': query,
            'max_num_results': max(1, min(count, OPENAI_VECTOR_STORE_MAX_RESULTS)),
        },
    )

    normalized = []
    for item in data.get('data') or []:
        if not isinstance(item, dict):
            continue
        content = '\n'.join(
            part['text']
            for part in item.get('content') or []
            if isinstance(part, dict) and isinstance(part.get('text'), str) and part['text']
        )
        if not content:
            continue
        attributes = item.get('attributes') if isinstance(item.get('attributes'), dict) else {}
        result = {
            'content': content,
            'title': item.get('filename'),
            # Kept from the file's attributes, which _normalize_result would otherwise overwrite.
            'url': attributes.get('url'),
            'document_id': item.get('file_id'),
            'metadata': attributes,
            'score': item.get('score'),
        }
        normalized.append(_normalize_result(result, {}, knowledge, distance=item.get('score')))
    return normalized[:count]


async def _retrieve_openai(connection, auth_config, knowledge, query, count, embedding_function) -> list[dict]:
    # The server embeds the query, so the Open WebUI embedding model is not involved.
    source = (knowledge.meta or {}).get('external', {}).get('source') or {}
    vector_store_ids = get_vector_store_ids(source)
    if not vector_store_ids:
        raise RuntimeError('Vector store ID is not configured')

    results = await asyncio.gather(
        *(
            _search_openai_vector_store(connection, auth_config, knowledge, store_id, query, count)
            for store_id in vector_store_ids
        ),
        return_exceptions=True,
    )
    # One unreachable store should not hide the others; fail only when every store failed.
    failures = [result for result in results if isinstance(result, BaseException)]
    for store_id, result in zip(vector_store_ids, results):
        if isinstance(result, BaseException):
            log.warning('Vector store %s search failed: %s', store_id, result)
    if len(failures) == len(results):
        raise failures[0]

    # Stores may sit on different backends with incomparable scores, so interleave by rank.
    merged = [
        chunk
        for chunks_at_rank in zip_longest(*(result for result in results if not isinstance(result, BaseException)))
        for chunk in chunks_at_rank
        if chunk
    ]
    return merged[:count]


async def list_openai_vector_stores(connection: dict) -> list[dict]:
    """List the vector stores a connection can search, as {id, name, description}.

    LiteLLM's registry comes first since it covers every backend LiteLLM proxies; servers without
    it (OpenAI, Azure) are listed through the OpenAI vector stores API.
    """
    auth_config = connection.get('auth_config') or {}

    try:
        data = await _openai_vector_store_request(
            connection, auth_config, 'GET', '/vector_store/list', params={'page_size': 1000}
        )
        if isinstance(data.get('data'), list):
            return [
                {
                    'id': item['vector_store_id'],
                    'name': item.get('vector_store_name') or item['vector_store_id'],
                    'description': item.get('vector_store_description') or '',
                }
                for item in data['data']
                if isinstance(item, dict) and item.get('vector_store_id')
            ]
    except RuntimeError:
        pass

    stores = []
    after = None
    for _ in range(OPENAI_VECTOR_STORE_MAX_PAGES):
        data = await _openai_vector_store_request(
            connection,
            auth_config,
            'GET',
            '/vector_stores',
            params={'limit': OPENAI_VECTOR_STORE_PAGE_SIZE, **({'after': after} if after else {})},
        )
        items = [item for item in data.get('data') or [] if isinstance(item, dict) and item.get('id')]
        stores.extend(
            {
                'id': item['id'],
                'name': item.get('name') or item['id'],
                'description': (
                    item['metadata'].get('description') or '' if isinstance(item.get('metadata'), dict) else ''
                ),
            }
            for item in items
        )
        if not data.get('has_more') or not items:
            break
        after = data.get('last_id') or items[-1]['id']
    return stores


# A connection with `config.store_ids` lists its stores as read-only knowledge bases, like `model_ids` on
# provider connections: empty means every store the endpoint lists. The endpoint stays the source of
# truth; nothing is copied into the database, so stores added or removed upstream show up on the next listing.

VIRTUAL_KNOWLEDGE_PREFIX = 'ext:'
STORE_LIST_CACHE_TTL = 60
_store_list_cache: dict[str, tuple[float, Any, list[dict]]] = {}


def is_virtual_knowledge_id(id: Any) -> bool:
    return isinstance(id, str) and id.startswith(VIRTUAL_KNOWLEDGE_PREFIX)


async def _get_connections_with_store_ids() -> list[dict]:
    connections = await Config.get(EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY, []) or []
    return [
        connection
        for connection in connections
        if connection.get('enabled', True) and isinstance((connection.get('config') or {}).get('store_ids'), list)
    ]


async def _get_connection_stores(connection: dict) -> list[dict]:
    """The connection's stores narrowed by Store IDs. The endpoint's list is cached briefly per
    endpoint and key; a failed listing serves the last good one."""
    cached = _store_list_cache.get(connection['id'])
    # Only what reaches the endpoint keys the cache, so Store ID edits apply on the next read.
    version = (connection.get('endpoint'), (connection.get('auth_config') or {}).get('api_key'))
    if cached and cached[1] == version and time.monotonic() - cached[0] < STORE_LIST_CACHE_TTL:
        stores = cached[2]
    else:
        try:
            stores = await list_openai_vector_stores(connection)
            _store_list_cache[connection['id']] = (time.monotonic(), version, stores)
        except RuntimeError as e:
            log.warning('Listing vector stores for connection %s failed: %s', connection['id'], e)
            stores = cached[2] if cached and cached[1] == version else []

    store_ids = (connection.get('config') or {}).get('store_ids') or []
    return [store for store in stores if store['id'] in store_ids] if store_ids else stores


def _to_virtual_knowledge(connection: dict, store: dict) -> KnowledgeModel:
    return KnowledgeModel(
        id=f'{VIRTUAL_KNOWLEDGE_PREFIX}{connection["id"]}:{store["id"]}',
        # Owned by no one, so nobody gets owner rights; reading goes through the connection's access.
        user_id='',
        name=store['name'],
        description=store.get('description') or '',
        meta={
            'source': 'external',
            'read_only': True,
            'external': {
                'connection_id': connection['id'],
                'source': {'type': 'collection', 'name': store['id'], 'config': {'vector_store_ids': [store['id']]}},
                'provider': connection.get('provider'),
                'auth_mode': 'service_account',
                'capabilities': {'retrieve': True},
            },
        },
        created_at=connection.get('created_at') or 0,
        updated_at=connection.get('updated_at') or 0,
    )


async def _can_read_connection(user_id: str, connection: dict) -> bool:
    from open_webui.models.users import Users
    from open_webui.utils.access_control import has_connection_access

    user = await Users.get_user_by_id(user_id)
    return bool(user) and await has_connection_access(user, connection)


async def _get_connection_for_virtual_knowledge(id: str) -> Optional[dict]:
    connection_id = id[len(VIRTUAL_KNOWLEDGE_PREFIX) :].partition(':')[0]
    return next((item for item in await _get_connections_with_store_ids() if item.get('id') == connection_id), None)


async def get_virtual_knowledge(id: str) -> Optional[KnowledgeModel]:
    if id.startswith(relrag_compatible.PREFIX):
        if webui_config.RELRAG_COMPATIBLE_API:
            try:
                return relrag_compatible.virtual_kb(relrag_compatible.identifier(id))
            except ValueError:
                pass
        return None
    connection = await _get_connection_for_virtual_knowledge(id)
    if not connection:
        return None
    store_id = id[len(VIRTUAL_KNOWLEDGE_PREFIX) :].partition(':')[2]
    store = next((store for store in await _get_connection_stores(connection) if store['id'] == store_id), None)
    return _to_virtual_knowledge(connection, store) if store else None


async def has_virtual_knowledge_access(user_id: str, id: str, permission: str = 'read') -> bool:
    if permission != 'read':
        return False
    if id.startswith(relrag_compatible.PREFIX):
        from open_webui.models.users import Users

        user = await Users.get_user_by_id(user_id)
        return bool(user and await relrag_compatible.lookup(id, user))
    connection = await _get_connection_for_virtual_knowledge(id)
    return bool(connection) and await _can_read_connection(user_id, connection)


async def list_virtual_knowledge(
    user_id: Optional[str] = None, query: Optional[str] = None, *, acting_user_id: Optional[str] = None
) -> list[KnowledgeModel]:
    """Stores of every connection listing them that the user can read; no user_id means no filtering."""
    query = (query or '').lower()
    knowledge = []
    if webui_config.RELRAG_COMPATIBLE_API and (acting_user_id or user_id):
        from open_webui.models.users import Users

        user = await Users.get_user_by_id(acting_user_id or user_id)
        try:
            knowledge.extend(await relrag_compatible.catalogue(user, query))
        except (HTTPException, httpx.HTTPError, KeyError, ValueError, TypeError):
            # Keep local results available. Never substitute another identity or a stale ACL.
            log.warning('RelRAG catalogue unavailable for current user')
    for connection in await _get_connections_with_store_ids():
        if user_id and not await _can_read_connection(user_id, connection):
            continue
        for store in await _get_connection_stores(connection):
            item = _to_virtual_knowledge(connection, store)
            if not query or query in f'{item.name} {item.description}'.lower():
                knowledge.append(item)
    return knowledge


async def _rerank(request, query: str, chunks: list[dict], embedding_function, user=None) -> list[dict]:
    """Rescore chunks with the configured reranker, keeping the top TOP_K_RERANKER above RELEVANCE_THRESHOLD."""
    from open_webui.retrieval.loaders.base import Document
    from open_webui.retrieval.utils import RerankCompressor, get_app_reranking_function

    if not chunks:
        return []

    config = await Config.get_many('rag.top_k_reranker', 'rag.relevance_threshold')
    compressor = RerankCompressor(
        embedding_function=embedding_function,
        top_n=config.get('rag.top_k_reranker'),
        reranking_function=await get_app_reranking_function(request.app, user),
        r_score=config.get('rag.relevance_threshold'),
    )
    documents = await compressor.acompress_documents(
        [Document(page_content=chunk['content'], metadata=chunk['metadata']) for chunk in chunks], query
    )
    return [
        {'content': doc.page_content, 'metadata': doc.metadata, 'distance': doc.metadata.get('score')}
        for doc in documents
    ]


async def _retrieve_core(knowledge_id, user, prompts, count, file_id):
    # A publication can race subqueries. Discard the whole attempt and retry once.
    for _ in range(2):
        batches = []
        generation = None
        for query in prompts:
            body, provider, entry, names = await relrag_compatible.search(knowledge_id, user, query, count, file_id)
            if generation is not None and generation != body['generation_id']:
                break
            generation = body['generation_id']
            passages = _normalize_passages(body, provider, entry, names)
            for passage in passages:
                passage['metadata']['generation_id'] = generation
            batches.append(passages)
        else:
            return _retrieval_result(list(_merge_passages(batches, count)))
    raise KnowledgeSearchUnavailable()


async def retrieve_external_knowledge(
    request,
    knowledge: KnowledgeModel,
    queries: list[str],
    count: int,
    user=None,
    original_query: str | None = None,
    *,
    file_id: str | None = None,
    folder_id: str | None = None,
) -> dict:
    external = (knowledge.meta or {}).get('external', {})
    connection_id = external.get('connection_id')
    try:
        if isinstance(knowledge.id, str) and knowledge.id.startswith(relrag_compatible.PREFIX):
            prompts = dict.fromkeys(([original_query] if original_query else []) + queries)
            return await _retrieve_core(knowledge.id, user, prompts, count, file_id)
        if not connection_id:
            raise RuntimeError('External knowledge connection is not configured')
        connection = await _get_external_connection(connection_id)
        if not connection:
            raise RuntimeError('External knowledge connection not found')

        # Preserve the original sheet / row constraints when the generated queries split them.
        if original_query and is_relrag_collection(knowledge.meta, RELRAG_S3_COLLECTION_ID):
            queries = list(dict.fromkeys([original_query, *queries]))
        return await retrieve_external_knowledge_for_connection(
            request, knowledge, connection, queries, count, user=user, file_id=file_id, folder_id=folder_id
        )
    except KnowledgeSearchUnavailable:
        raise
    except Exception as exc:
        # Chat otherwise interprets configuration, OIDC or transport failures as zero hits.
        if (external.get('provider') or '').lower() in ('relrag', 'litellm') or external.get('managed_storage'):
            if isinstance(exc, httpx.HTTPError):
                raise _search_error(exc) from None
            raise KnowledgeSearchUnavailable() from exc
        raise


def _merge_passages(batches, count):
    """Retain top hits from distinct subqueries without duplicating citations."""
    seen = set()
    for row in zip_longest(*batches):
        for hit in row:
            if hit is None:
                continue
            key = hit['metadata'].get('citation_key')
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            yield hit
            count -= 1
            if count <= 0:
                return


async def retrieve_external_knowledge_for_connection(
    request,
    knowledge: KnowledgeModel,
    connection: dict,
    queries: list[str],
    count: int,
    user=None,
    *,
    timing=None,
    file_id: str | None = None,
    folder_id: str | None = None,
) -> dict:
    auth_config = connection.get('auth_config') or {}
    if not connection.get('enabled', True):
        raise RuntimeError('External knowledge connection is disabled')

    started_at = time.monotonic()
    chunks = []
    provider = (connection.get('provider') or '').lower()

    scope = {}
    if _scoped_collection(knowledge, provider):
        if not is_relrag_connection(connection) or not knowledge.id:
            raise KnowledgeSearchUnavailable()
        scope['file_names'] = await _membership_file_names(knowledge, file_id)
        if folder_id is not None:
            scope['folder_id'] = folder_id
        if file_id is not None:
            scope['file_id'] = file_id
        if timing is not None:
            scope['timing'] = timing
    elif file_id is not None:
        raise KnowledgeSearchUnavailable()

    retrieve = {
        'qdrant': _retrieve_qdrant,
        'milvus': _retrieve_milvus,
        'pgvector': _retrieve_pgvector,
        'openai': _retrieve_openai,
        'relrag': _retrieve_relrag,
        'litellm': _retrieve_litellm,
    }.get(provider)
    if not retrieve:
        raise RuntimeError(f'Unsupported external knowledge provider: {connection.get("provider")}')

    embedding_function = getattr(getattr(getattr(request, 'app', None), 'state', None), 'EMBEDDING_FUNCTION', None)
    if provider in ('relrag', 'litellm'):
        query_chunks = await asyncio.gather(
            *(retrieve(connection, knowledge, query, count, user=user, **scope) for query in queries)
        )
    else:
        query_chunks = await asyncio.gather(
            *(retrieve(connection, auth_config, knowledge, query, count, embedding_function) for query in queries)
        )

    if (connection.get('config') or {}).get('rerank'):
        query_chunks = await asyncio.gather(
            *(
                _rerank(request, query, query_result, embedding_function, user)
                for query, query_result in zip(queries, query_chunks)
            )
        )
        # Reranker scores share one scale, so merge by score like internal knowledge.
        merged = sorted(
            (chunk for result in query_chunks for chunk in result),
            key=lambda chunk: float('-inf') if chunk['distance'] is None else chunk['distance'],
            reverse=True,
        )
    elif scope:
        # Preserve distinct anchors even where multiple passages have identical text.
        merged = _merge_passages(query_chunks, count)
    else:
        # Score direction differs per provider and metric, so merge by rank
        merged = (chunk for chunks_at_rank in zip_longest(*query_chunks) for chunk in chunks_at_rank if chunk)

    seen = set()
    for chunk in merged:
        key = chunk['metadata'].get('citation_key') if scope else None
        key = key or chunk['content']
        if key not in seen:
            seen.add(key)
            chunks.append(chunk)
    chunks = chunks[:count]
    log.info(
        'external_knowledge_retrieval knowledge_id=%s connection_id=%s provider=%s user_id=%s latency_ms=%s result_count=%s',
        knowledge.id,
        connection.get('id'),
        connection.get('provider'),
        getattr(user, 'id', None),
        round((time.monotonic() - started_at) * 1000),
        len(chunks),
    )

    return _retrieval_result(chunks)


def _retrieval_result(chunks):
    return {
        'documents': [[chunk['content'] for chunk in chunks]],
        'metadatas': [[chunk['metadata'] for chunk in chunks]],
        'distances': [[chunk['distance'] for chunk in chunks]],
    }


_TRACE_STAGES = ('scope', 'config', 'embedding', 'vector', 'fts', 'trigram', 'fusion', 'metadata', 'other')


def _checked_trace(meta, elapsed_ms, vector_search, expected_ef):
    # Accept only the bounded numeric schema from RelRAG. Never echo gateway metadata to the admin.
    try:
        trace = json.loads(meta['relrag_trace_ms'])
        if not isinstance(trace, dict) or set(trace) != {*_TRACE_STAGES, 'total'}:
            raise ValueError
        if any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in trace.values()):
            raise ValueError
        total = trace.pop('total')
        if abs(total - sum(trace.values())) > 0.01 or total > elapsed_ms + 0.01:
            raise ValueError
        applied = meta.get('ef_search')
        if vector_search and (
            type(applied) is not int
            or not 40 <= applied <= 1000
            or (expected_ef is not None and applied != expected_ef)
        ):
            raise ValueError
        if not vector_search and applied is not None:
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise KnowledgeSearchUnavailable(502, 'RelRAG не подтвердил параметры или время этапов поиска.') from exc
    return trace, max(0, elapsed_ms - total), applied


def _percentiles(values):
    # Linear interpolation at (n-1)*q, same convention as the offline comparison.
    p95 = values[0] if len(values) == 1 else statistics.quantiles(values, n=20, method='inclusive')[-1]
    return {
        'p50_ms': round(statistics.median(values), 3),
        'p95_ms': round(p95, 3),
    }


async def benchmark_relrag_search(*, request, knowledge, connection, query, count, user, benchmark_mode='fast'):
    """Yield a warm-up confirmation, then cumulative statistics after each scoped search."""
    options = RelRAGSearchOptions.model_validate(connection['config'])
    vector_search = options.retrieval_mode in ('vector', 'hybrid')
    expected_ef = options.ef_search if vector_search else None
    # Keep the prepared vector server-side and local to this run on Open WebUI upgrades.
    # The gateway still authenticates each query and RelRAG rechecks the search scope.
    reuse = vector_search and benchmark_mode == 'fast'
    prepared = None
    info = {'benchmark_mode': benchmark_mode, 'total': 20, 'embedding_once_ms': None}
    samples = []
    for iteration in range(info['total'] + 1):
        if request is not None and await request.is_disconnected():
            raise HTTPException(499, 'Benchmark cancelled.')
        timing = {'benchmark_embedding': prepared or 'prepare'} if reuse else {}
        started = time.perf_counter()
        data = await retrieve_external_knowledge_for_connection(
            request,
            knowledge,
            connection,
            [query],
            count,
            user=user,
            timing=timing,
        )
        finished = time.perf_counter()
        hits = data['metadatas'][0]
        if not hits:
            raise HTTPException(422, 'Нет доступных фрагментов для замера. Измените запрос или базу знаний.')
        trace, transport, expected_ef = _checked_trace(
            hits[0],
            (timing['received'] - timing['sent']) * 1000,
            vector_search,
            expected_ef,
        )
        reused = hits[0].get('relrag_embedding_reused')
        if reuse and iteration:
            if type(reused) is not int or reused != 1 or trace['embedding'] != 0:
                raise KnowledgeSearchUnavailable(502, 'RelRAG не подтвердил повторное использование эмбеддинга.')
        elif reused is not None:
            raise KnowledgeSearchUnavailable(502)
        if not iteration:
            if reuse:
                prepared = hits[0].get('relrag_benchmark_embedding')
                if not isinstance(prepared, str) or not 0 < len(prepared) <= 32768 or prepared == 'prepare':
                    raise KnowledgeSearchUnavailable(502, 'RelRAG не подготовил эмбеддинг для быстрого замера.')
                info['embedding_once_ms'] = trace['embedding']
            yield {**info, 'type': 'warmup', 'samples': 0}
            continue
        samples.append(
            {
                'total': (finished - started) * 1000,
                'webui_prepare': (timing['sent'] - started) * 1000,
                'transport': transport,
                **trace,
                'webui_finish': (finished - timing['received']) * 1000,
            }
        )
        yield {
            **info,
            'type': 'complete' if iteration == info['total'] else 'progress',
            'ef_search': expected_ef,
            'samples': iteration,
            **_percentiles([s['total'] for s in samples]),
            'stages': [
                {'id': key, **_percentiles([s[key] for s in samples])}
                for key in ('webui_prepare', 'transport', *_TRACE_STAGES, 'webui_finish')
            ],
        }
