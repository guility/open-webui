"""Private, owner-bound chat documents. Keep separate from shared KB manifests on upgrade."""

import re
from urllib.parse import quote

from fastapi import HTTPException

from open_webui.retrieval.external import KnowledgeSearchUnavailable
from open_webui.retrieval.relrag_citations import passage_metadata
from open_webui.retrieval.relrag_private import private_request


def has_chat_index(file) -> bool:
    # Only trust the marker written by the upload handler, never client metadata under meta.data.
    meta = getattr(file, 'meta', None)
    return (meta.get('relrag_chat') if isinstance(meta, dict) else getattr(meta, 'relrag_chat', None)) is True


def is_private(file) -> bool:
    # A file explicitly published to a KB uses that KB's normal ACL and citation path.
    if not has_chat_index(file):
        return False
    meta = file.meta
    return not (meta.get('relrag_managed') if isinstance(meta, dict) else getattr(meta, 'relrag_managed', False))


def hidden(file, user_id) -> bool:
    # Chat sharing and administrator bypass never grant the owner's private OBO identity.
    return is_private(file) and file.user_id != user_id


def scope(file) -> str:
    return f'chat-file-{file.id}'


async def request(file, user, method='GET', *, search=False, **kwargs):
    if file.user_id != user.id:
        raise KnowledgeSearchUnavailable(404)
    path = 'chat-files/' + quote(file.id, safe='') + ('/search' if search else '')
    try:
        return await private_request(user, method, path, **kwargs)
    except HTTPException as exc:
        # A retrieval error must stop the turn instead of producing an answer without sources.
        raise KnowledgeSearchUnavailable(exc.status_code, exc.detail) from exc


async def content(file, user) -> str:
    result = await request(file, user, params={'view': 'content'})
    if not isinstance(result.get('content'), str):
        raise KnowledgeSearchUnavailable(502)
    return result['content']


async def _window(file, user, start, end) -> list[dict]:
    result = await request(file, user, params={'view': 'passages', 'start': start, 'end': end})
    parts = result.get('passages')
    if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
        raise KnowledgeSearchUnavailable(502)
    return parts


async def passages(file, user, start, end) -> list[dict]:
    return _cited(file, await _window(file, user, start, end))


async def _full_document(file, user):
    text = await content(file, user)
    chunks = await split_full_document(text, lambda start, end: _window(file, user, start, end))
    return _cited(file, chunks)


async def split_full_document(text, read_window):
    # RelRAG clips each window at 50k. Chunk text can overlap, span multiple windows
    # or omit unanchored material. Use the distinct offsets to split the original once.
    anchors = {}
    for start in range(0, len(text), 50_000):
        parts = await read_window(start, min(start + 50_000, len(text)))
        if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
            raise KnowledgeSearchUnavailable(502)
        for part in parts:
            offset = part.get('start', 0)
            if type(offset) is not int or not 0 <= offset < len(text):
                raise KnowledgeSearchUnavailable(502)
            anchors[offset] = dict(part)
    if not anchors:
        return [{'content': text, 'chunk_id': 'full'}]
    offsets = sorted(anchors)
    parts = [anchors[offset] for offset in offsets]
    offsets[0] = 0  # Preserve the preamble before the first anchor.
    offsets.append(len(text))
    for index, part in enumerate(parts):
        part['content'] = text[offsets[index] : offsets[index + 1]]
    return parts


def _cited(file, parts):
    if not isinstance(parts, list):
        raise KnowledgeSearchUnavailable(502)
    try:
        return [
            {
                'content': part['content'],
                'score': part.get('score'),
                **passage_metadata(scope(file), file.id, file.filename, part),
            }
            for part in parts
        ]
    except (KeyError, AttributeError, TypeError, ValueError) as exc:
        raise KnowledgeSearchUnavailable(502) from exc


# RelRAG reranks at least 100 candidates (4 * limit). Asking for up to 25
# keeps the same ranking pool and uses a single embedding request.
_TIMED_WINDOW = 25
_TIMED_QUERY = re.compile(
    r'\b(?:тайм[ -]?код\w*|отмет\w+ времени|появлени\w*|вхождени\w*|показ(?:ы|ов|а)|'
    r'time[ -]?(?:code|stamp)s?|occurrences|appearances)\b',
    re.IGNORECASE,
)


def _timed_block(part):
    location = part['location'] or {}
    timecode = location.get('timecode')
    if location.get('type') == 'text_block' and isinstance(timecode, str):
        clock = timecode.removeprefix('[').removesuffix(']')
        if re.fullmatch(r'(?:\d{1,2}:)?[0-5]\d:[0-5]\d', clock):
            return location['block'], clock
    return None


def _include_timed_matches(parts, query, limit):
    """Retain ranked hits and add only separate timestamped occurrences, never overlapping chunks."""
    selected = parts[:limit]
    seen = {_timed_block(part) for part in selected}
    # Avoid admitting an unrelated slide on a short connective such as "для".
    # Keep three-letter acronyms and numbers used as labels.
    terms = {
        word.casefold()
        for word in re.findall(r'\w{3,}', _TIMED_QUERY.sub(' ', query))
        if len(word) >= 4 or word.isupper() or word.isdecimal()
    }

    def matches(part):
        return not terms.isdisjoint(re.findall(r'\w{3,}', part['content'].casefold()))

    # A request for all timestamps may name no slides. Only narrow by words
    # when the ranked captions themselves establish a lexical match.
    targeted = any(_timed_block(part) and matches(part) for part in parts)
    for part in parts[limit:]:
        block = _timed_block(part)
        if block and block not in seen and (not targeted or matches(part)):
            selected.append(part)
            seen.add(block)
    return selected


async def retrieve(file, user, query, limit, *, full=False, expand_timecodes=False):
    if full:
        parts = await _full_document(file, user)
    else:
        limit = max(1, min(100, limit or 5))
        window = max(limit, _TIMED_WINDOW) if expand_timecodes and _TIMED_QUERY.search(query) else limit
        response = await request(file, user, 'POST', search=True, json={'query': query, 'limit': window})
        parts = _cited(file, response.get('data'))[:window]
        if window > limit:
            parts = _include_timed_matches(parts, query, limit)
    return {
        'documents': [[part.pop('content') for part in parts]],
        'distances': [[part.pop('score') for part in parts]],
        'metadatas': [parts],
    }
