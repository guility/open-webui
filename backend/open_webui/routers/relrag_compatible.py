"""Authenticated, allowlisted Open WebUI entry point for RelRAG Compatible API."""

import json
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from open_webui import config
from open_webui.retrieval.relrag_compatible import ID, api_headers, gateway_client
from open_webui.utils.auth import get_verified_user

router = APIRouter()
_KB = f'knowledge-bases/{ID}'
_FILE = f'{_KB}/files/{ID}'
_VERSION = f'{_FILE}/versions/{ID}'
_PATHS = {
    'capabilities': {'GET'},
    'knowledge-bases': {'GET', 'POST'},
    _KB: {'GET', 'PATCH'},
    f'{_KB}/permissions': {'GET', 'PUT'},
    f'{_KB}/(?:uploads|reindex)/{ID}': {'PUT'},
    f'{_KB}/operations/statuses': {'POST'},
    f'{_KB}/operations/{ID}': {'GET'},
    f'{_KB}/files': {'GET'},
    _FILE: {'GET', 'PUT', 'DELETE'},
    f'{_FILE}/restore': {'POST'},
    f'{_VERSION}/original': {'GET'},
    f'{_VERSION}/elements/{ID}': {'GET'},
    f'(?:collections|vector_stores)/{ID}/search': {'POST'},
}
_PRIVATE = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}


class _Original(StreamingResponse):
    """Release the transport even when downstream disconnects mid-range."""

    def __init__(self, client, upstream, headers):
        self.client, self.upstream = client, upstream
        super().__init__(
            upstream.aiter_bytes(),
            status_code=upstream.status_code,
            headers={**headers, 'Content-Disposition': 'attachment'},
            media_type='application/octet-stream',
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.upstream.aclose()
            await self.client.aclose()


def _failure(status: int, headers=None):
    return JSONResponse({'detail': 'RelRAG request failed.'}, status_code=status, headers=headers or _PRIVATE)


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Duplicate JSON key')
    return obj


def _gateway_headers(request, user):
    headers = api_headers(user)
    headers['Accept-Encoding'] = 'identity'
    # Do not let different layers select different values for the same precondition.
    for name in ('Range', 'If-Match', 'If-None-Match', 'Idempotency-Key', 'Content-Type', 'Content-Length'):
        if len(request.headers.getlist(name)) > 1:
            raise HTTPException(400)
    for name in ('Range', 'If-Match', 'If-None-Match', 'Idempotency-Key'):
        if name in request.headers:
            headers[f'X-Pass-{name}'] = request.headers[name]
    return headers


async def _request_body(path, request, headers):
    body = None
    if request.method in ('POST', 'PUT', 'PATCH'):
        mime = request.headers.get('content-type', '')
        expected = 'multipart/form-data' if '/uploads/' in path else 'application/json'
        if mime.partition(';')[0].strip().lower() != expected:
            return _failure(415)
        headers['Content-Type'] = mime
        if 'content-length' in request.headers:
            headers['Content-Length'] = request.headers['content-length']
        body = request.stream()
        if expected == 'application/json':
            # Check the actual wire data before a gateway parses it into a mapping.
            # Otherwise a repeated principal silently replaces the first grant.
            data = bytearray()
            async for part in body:
                if len(data) + len(part) > 256 * 1024:
                    return _failure(413)
                data.extend(part)
            try:
                if not isinstance(json.loads(data.decode('utf-8'), object_pairs_hook=_unique_object), dict):
                    raise ValueError
            except (ValueError, RecursionError):
                return JSONResponse(
                    {'error': {'code': 'VALIDATION_ERROR', 'message': 'Invalid JSON object.'}},
                    status_code=400,
                    headers=_PRIVATE,
                )
            body = bytes(data)
    return body


def _response_headers(result, request, path):
    output = dict(_PRIVATE)
    allowed = {
        'ETag': (200, 201, 202, 206, 304),
        'Accept-Ranges': (200, 206, 304, 416),
        'Content-Range': (206, 416),
        'Retry-After': (429, 503),
    }
    for name, codes in allowed.items():
        if result.status_code in codes and name in result.headers:
            output[name] = result.headers[name]
    location = result.headers.get('location', '')
    if result.status_code in (200, 202) and re.fullmatch(f'/v1/{_KB}/operations/{ID}', location):
        output['Location'] = request.url.path.removesuffix('/v1/' + path) + location
    return output


def _gateway_error(result, status, output):
    # Only propagate a protocol error code. Gateway diagnostics can include secrets.
    try:
        code = result.json()['error']['code']
    except (KeyError, ValueError, TypeError):
        code = None
    if isinstance(code, str) and re.fullmatch('[A-Z][A-Z0-9_]{0,63}', code):
        return JSONResponse(
            {'error': {'code': code, 'message': 'RelRAG request failed.'}}, status_code=status, headers=output
        )
    return _failure(status, output)


async def _response(client, result, request, path):
    status = result.status_code
    output = _response_headers(result, request, path)
    if status == 304:
        return Response(status_code=status, headers=output)
    if 300 <= status < 400:
        return _failure(502)
    if path.endswith('/original') and status in (200, 206):
        if result.headers.get('content-type', '').partition(';')[0] != 'application/octet-stream':
            return _failure(502)
        return _Original(client, result, output)
    await result.aread()
    if status >= 400:
        return _gateway_error(result, status, output)
    payload = result.json()
    if not isinstance(payload, dict):
        return _failure(502)
    # Legacy collection search shares the path. Only return versioned Core results here.
    if path.startswith(('collections/', 'vector_stores/')) and not payload.get('generation_id'):
        return _failure(502)
    return JSONResponse(payload, status_code=status, headers=output)


@router.api_route('/v1/{path:path}', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'], include_in_schema=False)
async def proxy(path: str, request: Request, user=Depends(get_verified_user)):
    if not any(request.method in methods and re.fullmatch(pattern, path) for pattern, methods in _PATHS.items()):
        return _failure(404)
    try:
        headers = _gateway_headers(request, user)
    except HTTPException as exc:
        return _failure(exc.status_code)
    body = await _request_body(path, request, headers)
    if isinstance(body, Response):
        return body
    params = {k: v for k, v in request.query_params.items() if k in ('cursor', 'state')}
    client = gateway_client(60)
    streaming = False
    try:
        req = client.build_request(
            request.method,
            f'{config.RELRAG_API_URL}/v1/{path}',
            headers=headers,
            params=params,
            content=body,
        )
        result = await client.send(req, stream=True)
        response = await _response(client, result, request, path)
        streaming = isinstance(response, _Original)
        return response
    except (httpx.HTTPError, ValueError):
        return _failure(502)
    finally:
        if not streaming:
            await client.aclose()
