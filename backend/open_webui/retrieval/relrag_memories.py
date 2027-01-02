"""Private memory vectors. The OBO subject scopes every request, SQL supplies all text."""

import math

from fastapi import HTTPException
from open_webui.retrieval import relrag_private


async def embed(request, text, *, prefix, user):
    """Never send a partial replacement when a batch or the embedding service fails."""
    try:
        values = await request.app.state.EMBEDDING_FUNCTION(text, prefix=prefix, user=user)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, 'Memory embeddings are unavailable.') from exc

    batch = isinstance(text, list)
    vectors = values if batch else [values]
    if not isinstance(vectors, list) or len(vectors) != (len(text) if batch else 1):
        raise HTTPException(503, 'Incomplete memory embeddings.')
    for vector in vectors:
        if (
            not isinstance(vector, list)
            or not vector
            or len(vector) != len(vectors[0])
            or not all(type(v) in (int, float) and math.isfinite(v) for v in vector)
            or not any(vector)
        ):
            raise HTTPException(503, 'Invalid memory embedding.')
    return values


async def write_vectors(user, items, *, delete_ids=(), replace_all=False):
    # A tool may edit a memory several times, then remove it in the same SQL transaction.
    deleted = set(delete_ids)
    vectors = {item['id']: item['vector'] for item in items if item['id'] not in deleted}
    result = await relrag_private.private_request(
        user,
        'PUT',
        'memories',
        json={
            'items': [{'id': mid, 'vector': vector} for mid, vector in vectors.items()],
            'delete_ids': sorted(deleted),
            'replace_all': replace_all,
        },
    )
    if not isinstance(result, dict) or result.get('status') is not True:
        raise HTTPException(502, 'RelRAG did not confirm the memory index update.')


async def search_vectors(user, vector, limit):
    limit = max(1, min(limit or 1, 100))
    result = await relrag_private.private_request(
        user, 'POST', 'memories/search', json={'vector': vector, 'limit': limit}
    )
    hits = result.get('data') if isinstance(result, dict) else None
    if not isinstance(hits, list) or len(hits) > limit:
        raise HTTPException(502, 'Invalid memory search response from RelRAG.')
    ranked = {}
    for hit in hits:
        mid = hit.get('id') if isinstance(hit, dict) else None
        score = hit.get('score') if isinstance(hit, dict) else None
        if not isinstance(mid, str) or not mid or mid in ranked:
            raise HTTPException(502, 'Invalid memory ID from RelRAG.')
        if type(score) not in (int, float) or not -1 <= score <= 1:
            raise HTTPException(502, 'Invalid memory search result from RelRAG.')
        ranked[mid] = score
    return ranked
