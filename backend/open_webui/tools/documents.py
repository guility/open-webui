"""Native, owner-bound downloads. The model only sees handles and short element labels."""

import asyncio
import base64
import hashlib
import io
import logging
import re
import zipfile
from pathlib import Path
from typing import Literal

from fastapi import HTTPException, Request, UploadFile
from starlette.datastructures import Headers

from open_webui.models.files import Files
from open_webui.models.users import UserModel
from open_webui.retrieval import relrag_chat
from open_webui.storage.provider import Storage
from open_webui.utils import document_references as refs
from open_webui.utils.json_codec import JSONCodec

log = logging.getLogger(__name__)

MIME = {
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'pdf': 'application/pdf',
    'html': 'text/html',
    'md': 'text/markdown',
    'csv': 'text/csv',
    'eml': 'message/rfc822',
    'ics': 'text/calendar',
    'svg': 'image/svg+xml',
    'png': 'image/png',
    'jpg': 'image/jpeg',
}
LIMIT = 32 * 1024**2


def _read(path):
    with Path(Storage.get_file(path)).open('rb') as stream:
        return stream.read(LIMIT + 1)


async def _messages(user, chat_id):
    from open_webui.models.chats import Chats

    chat = await Chats.get_chat_by_id_and_user_id(chat_id, user.id) if chat_id else None
    if not chat:
        raise PermissionError
    history = chat.chat.get('history', {})
    messages = history.get('messages', {})
    selected = {}
    key = history.get('currentId')
    while key and key in messages and key not in selected:
        message = messages[key]
        if message.get('role') not in ('user', 'assistant'):
            break
        selected[key] = message
        key = message.get('parentId')
    return selected


def _arguments(item):
    args = item.get('arguments', {})
    try:
        args = JSONCodec.loads(args) if isinstance(args, str) else args
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


def _cited_elements(message):
    from open_webui import config
    from open_webui.retrieval.relrag_compatible import checked_citation

    if not config.RELRAG_COMPATIBLE_API or message.get('role') != 'assistant':
        return
    for group in message.get('sources') or []:
        if not isinstance(group, dict):
            continue
        for meta in group.get('metadata') or []:
            if not isinstance(meta, dict) or not meta.get('citation'):
                continue
            try:
                citation = checked_citation(
                    meta['citation'], meta.get('knowledge_id'), meta.get('file_id'), meta.get('location')
                )
            except ValueError:
                continue
            handle = 'relrag:' + hashlib.sha256(citation['href'].encode()).hexdigest()
            yield handle, meta, citation


def _chat_items(key, message):
    for handle, meta, citation in _cited_elements(message):
        location = citation['location']
        coordinates = ('type', 'page', 'slide', 'paragraph', 'row', 'block', 'sheet', 'range', 'frame')
        yield {
            'source': handle,
            'element': 'indexed',
            'version': citation['version_id'],
            'name': str(meta.get('source_file_name') or 'RelRAG')[:160],
            'location': {key: location[key] for key in coordinates if key in location},
        }
    if message.get('content'):
        yield {'source': 'message:' + key, 'name': message['role'], 'characters': len(message['content'])}
    for item in message.get('files') or []:
        src = item.get('url') or item.get('id')
        if src and (src.startswith('/api/v1/files/') or re.fullmatch(r'[\w-]+', src)):
            yield {'source': src, 'name': item.get('name', 'file')}
    for i, item in enumerate(message.get('output') or [], 1):
        if item.get('name') == 'render_visualization':
            yield {'source': f'visualization:{key}:{i}', 'name': _arguments(item).get('title', 'visualization')}
        if item.get('type') == 'function_call_output':
            yield from _result_handles(item)


def _result_handles(item):
    for part in item.get('output') or []:
        try:
            data = JSONCodec.loads(part.get('text') or '{}')
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict) and data.get('source') == 'open_webui' and data.get('path'):
            yield {'source': data['path'], 'name': data.get('name', 'file')}
        if isinstance(data, dict) and str(data.get('url')).startswith('/artifacts/') and data.get('id'):
            yield {'source': 'artifact:' + data['id'], 'name': data.get('title', 'artifact')}


async def _from_message(kind, key, user, chat_id):
    mid, _, index = key.partition(':')
    message = (await _messages(user, chat_id)).get(mid)
    if message:
        if kind == 'message' and isinstance(message.get('content'), str):
            return 'message.md', message['content'].encode()
        items = message.get('output') or []
        if kind == 'visualization' and index.isdigit() and 0 < int(index) <= len(items):
            item = items[int(index) - 1]
            if item.get('name') == 'render_visualization':
                return 'visualization.html', _arguments(item)['html'].encode()
    raise PermissionError


async def _object(source, user, chat_id):
    kind, _, key = source.partition(':')
    if kind == 'artifact':
        from open_webui.models.artifacts import get_artifact_snapshot
        from open_webui.routers.artifacts import check_artifacts_enabled, get_artifact_with_access
        from open_webui.utils.artifacts import read_file

        await check_artifacts_enabled(user=user)
        aid, _, path = key.partition('/')
        artifact = await get_artifact_with_access(aid, user, 'read', None)
        snapshot = await get_artifact_snapshot(artifact)
        for item in snapshot['data']['files']:
            if item['path'] == (path or 'index.html') and item['size'] <= LIMIT:
                return item['path'].split('/')[-1], await read_file(item)
    if kind == 'note':
        from open_webui.models.notes import Notes
        from open_webui.routers.notes import check_notes_access
        from open_webui.utils.access_control.notes import has_note_access

        await check_notes_access(user, None)
        note = await Notes.get_note_by_id(key)
        if note and (user.role == 'admin' or await has_note_access(user.id, note, 'read')):
            return 'note.md', note.data['content']['md'].encode()
    if kind == 'canvas':
        from open_webui.routers.canvases import check_canvas_enabled, get_canvas_with_access
        from open_webui.utils.canvases import draw_canvas, read_canvas_data, read_images, resolve_refs

        await check_canvas_enabled(user, None)
        canvas = await get_canvas_with_access(key, user, 'read', None)
        data = await read_canvas_data(canvas)
        nodes = data['nodes']
        image = await asyncio.to_thread(
            draw_canvas, nodes, data['edges'], await resolve_refs(nodes, user), await read_images(nodes, user)
        )
        if image:
            return 'canvas.png', base64.b64decode(image.split(',', 1)[1], validate=True)
    if kind in ('message', 'visualization'):
        return await _from_message(kind, key, user, chat_id)
    raise PermissionError


class SourceChanged(ValueError):
    pass


async def _chat_element(source, user, chat_id):
    from open_webui.retrieval.relrag_compatible import resolve_element

    for message in (await _messages(user, chat_id)).values():
        for handle, _, citation in _cited_elements(message):
            if source != handle:
                continue
            live = await resolve_element(user, citation)
            title = ' '.join(live['bibliography']['title'].split())[:200]
            reference = {
                'id': citation['file_id'],
                'core': {key: citation[key] for key in ('knowledge_id', 'version_id', 'element_id')},
                'title': title,
                'author': '',
                'year': '',
            }
            return 'element.txt', b'', live['text'], reference, None
    raise PermissionError


async def _resolve(source, user, files, model_knowledge, chat_id, *, citation=False):
    from open_webui.tools.builtin import (
        _get_knowledge_tool_file_content,
        _has_read_access_to_file,
        _is_relrag_tool_file,
        _readable_knowledge_scope,
    )

    if source.startswith(('artifact:', 'canvas:', 'message:', 'note:', 'visualization:')):
        name, data = await _object(source, user, chat_id)
        return name, data, '', None, None
    match = re.fullmatch(r'(?:/(?:open-webui/)?api/v1/files/([\w-]+)/content|([\w-]+))', source)
    if not match:
        raise ValueError('Use a file ID or a saved chat object. External URLs and paths are not accepted.')
    file = await Files.get_file_by_id(match[1] or match[2])
    identity = user.model_dump()
    if not file or not await _has_read_access_to_file(file, identity, model_knowledge):
        raise PermissionError
    indexed = ''
    reference = None
    if relrag_chat.is_private(file) or _is_relrag_tool_file(file):
        await _readable_knowledge_scope(file, files, model_knowledge, identity)
        # Enforce the same delegated RelRAG read as view_file before accessing the original.
        indexed = await _get_knowledge_tool_file_content(file, identity)
        reference = refs.describe(file)
    elif citation:
        raise PermissionError
    meta = file.meta or {}
    if not file.path or (meta.get('size') or 0) > LIMIT:
        raise ValueError('Original file unavailable or too large')
    data = await asyncio.to_thread(_read, file.path)
    if meta.get('file_hash') and hashlib.sha256(data).hexdigest() != meta['file_hash']:
        raise SourceChanged('Source contents changed. Reopen the file.')
    converted = None
    if reference and file.filename.lower().endswith(('.doc', '.xls')):
        from open_webui.retrieval.relrag_obo import get_relrag_file_view

        if relrag_chat.is_private(file):
            try:
                converted = await relrag_chat.request(file, user, params={'view': 'preview'}, binary=True)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
        else:
            converted = await get_relrag_file_view(file.id, user, 'preview')
    return file.filename, data, indexed, reference, converted


async def _run(job, request, identity, files, model_knowledge, chat_id):
    from open_webui.routers.files import upload_file_handler
    from open_webui.tools.builtin import display_file
    from open_webui.utils.document_worker import render_document

    try:
        if not identity or not request:
            raise PermissionError
        user = UserModel(**identity)
        if 'format' not in job and job['blocks'][0]['source'] == 'chat':
            messages = await _messages(user, chat_id)
            items = [i for key, message in messages.items() for i in _chat_items(key, message)]
            offset = max(0, int(job['offset']))
            return JSONCodec.dumps({'total': len(items), 'elements': items[offset : offset + 30]}, ensure_ascii=False)
        payload = await _payload(job, user, files, model_knowledge, chat_id)
        data = await render_document(payload)
        if 'format' not in job:
            return data.decode()
        fmt = job['format']
        stem = re.sub(r'[^\w .()-]', '_', job['title']).strip(' .')
        stem = re.sub(r'\.' + fmt + '$', '', stem, flags=re.I) or 'document'
        filename = stem.encode()[:180].decode('utf8', 'ignore') + '.' + fmt
        upload = UploadFile(
            io.BytesIO(data), size=len(data), filename=filename, headers=Headers({'content-type': MIME[fmt]})
        )
        stored = await upload_file_handler(
            request,
            upload,
            metadata={'purpose': 'generated'},
            process=False,
            user=user,
            document_references=job.get('bibliography'),
        )
        return await display_file(stored.id, __request__=request, __user__=identity)
    except PermissionError:
        return JSONCodec.dumps({'error': 'Source not found or access denied'})
    except ValueError as exc:
        return JSONCodec.dumps({'error': str(exc)[:240]})
    except HTTPException as exc:
        return JSONCodec.dumps({'error': f'Document unavailable ({exc.status_code})'})
    except Exception as exc:
        log.warning('Document operation failed: %s', type(exc).__name__)
        return JSONCodec.dumps({'error': 'Could not read the selected source or save the document'})


async def list_document_elements(
    source: str,
    offset: int = 0,
    __request__: Request = None,
    __user__: dict = None,
    __files__: list[dict] | None = None,
    __model_knowledge__: list[dict] | None = None,
    __chat_id__: str = None,
) -> str:
    """
    List short copy references from an authorized RelRAG or chat file for create_document.
    Use source="chat" to find previously generated images, documents, messages and static visualizations.
    For saved RelRAG chat citations use the returned source, element and version unchanged.
    Only labels and handles are returned. Do not retype content or image data.

    :param source: File ID, /api/v1/files/ID/content from generate_image, artifact:ID[/asset], note:ID,
        canvas:ID, message:ID, chat or a source from the chat catalog.
    :param offset: Zero-based catalog offset for the next page
    :return: Element keys, short labels and version to use with create_document
    """
    return await _run(
        {'blocks': [{'source': source}], 'offset': offset},
        __request__,
        __user__,
        __files__,
        __model_knowledge__,
        __chat_id__,
    )


async def create_document(
    format: Literal['docx', 'xlsx', 'pptx', 'pdf', 'eml', 'md', 'ics', 'csv', 'html', 'svg', 'png', 'jpg'],
    title: str,
    content: str = '',
    blocks: list[dict] | None = None,
    to: str = '',
    cc: str = '',
    start: str = '',
    end: str = '',
    timezone: str = '',
    location: str = '',
    citation_style: Literal['default', 'gost', 'apa', 'ieee'] = 'default',
    __request__: Request = None,
    __user__: dict = None,
    __files__: list[dict] | None = None,
    __model_knowledge__: list[dict] | None = None,
    __chat_id__: str = None,
) -> str:
    """
    Create one downloadable file in the requested format. Its card provides preview and download.
    Use once per file. Do not invent links, repeat file contents, or convert Office requests to HTML.
    Use manage_artifact for interactive pages. Never send mail or schedule meetings.
    Reuse existing files, generated images, chat objects and RelRAG elements via list_document_elements.
    For each RelRAG quotation, table or figure use a source block with element and version.
    Links and a bibliography are added automatically. Never type citation numbers or source URLs yourself.

    :param format: File extension. Use docx for Word, xlsx for Excel, pptx for PowerPoint, md for Markdown,
        eml for an unsent draft and ics for a calendar file. For png/jpg supply SVG or one image source.
    :param title: File name without extension, also the email subject or event summary
    :param content: Body text, literal Markdown, comma-separated CSV, static HTML or SVG.
        For slides separate titles and bodies by newlines and slides by a line of three dashes.
    :param blocks: Ordered objects like [{"heading":"Report"},{"text":"Intro"},{"rows":[["Item","Qty"],["A",2]]},
        {"slide":"Next title"},{"source":"FILE_ID","element":"image:1"}]. Use JSON numbers for numeric cells.
        To copy use source with optional element and version from list_document_elements.
        For relrag: chat handles copy the selected element and version as returned, without offsets.
        For a file ID select only the passage using version, zero-based start and exclusive end.
        To cite a paraphrase without copying the source, follow the text with a source block with cite_only=true.
        Use the generate_image /api/v1/files/ID/content URL as source for pictures.
        To attach files in an EML draft use {"source":"FILE_ID","attachment":true}.
    :param to: Draft recipients separated by commas, only if supplied
    :param cc: Draft CC recipients
    :param start: ICS start in ISO 8601 with offset, or date for all-day
    :param end: ICS exclusive end in the same form
    :param timezone: IANA timezone for local ICS times, e.g. Europe/Moscow
    :param location: ICS location
    :param citation_style: Leave default to use the user's preference. Override only if explicitly requested.
    :return: File card with authenticated path, or an error
    """
    if format not in MIME or not isinstance(title, str) or not title.strip() or re.search(r'[\r\n\0]', title):
        return JSONCodec.dumps({'error': 'Provide a supported format and a single-line title'})
    job = dict(
        format=format,
        title=title,
        content=content,
        blocks=blocks or [],
        to=to,
        cc=cc,
        start=start,
        end=end,
        timezone=timezone,
        location=location,
        citation_style=citation_style,
    )
    return await _run(job, __request__, __user__, __files__, __model_knowledge__, __chat_id__)


def _source_keys(job):
    blocks = job['blocks']
    if not isinstance(blocks, list) or len(blocks) > 200 or len(JSONCodec.dumps(job)) > 2_000_000:
        raise ValueError('Document input too large')
    keys = {}
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError('Each block must be an object')
        if 'source' in block:
            key = block['source']
            if not isinstance(key, str) or not key or len(key) > 512:
                raise ValueError('Invalid source')
            keys[key] = None
    if len(keys) > 16:
        raise ValueError('Use up to 16 sources')
    return keys


def _add_source(archive, slot, source):
    name, raw, indexed, reference, converted = source
    text = indexed.encode()
    if archive.fp.tell() + len(raw) + len(text) + len(converted or b'') > LIMIT:
        raise ValueError('Source limit exceeded')
    info = {'name': name, 'slot': slot, 'version': hashlib.sha256(raw + b'\0' + text).hexdigest()}
    if converted:
        info['converted'] = slot + '.office'
        archive.writestr(info['converted'], converted)
        info['version'] = hashlib.sha256(bytes.fromhex(info['version']) + converted).hexdigest()
    if reference:
        info['reference'] = reference
        if reference.get('core'):
            info['version'] = reference['core']['version_id']
    archive.writestr(slot, raw)
    if text:
        archive.writestr(slot + '.txt', text)
    return info


async def _payload(job, user, files, model_knowledge, chat_id):
    sources = {}
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as archive:
        for key in _source_keys(job):
            if key.startswith('relrag:'):
                source = await _chat_element(key, user, chat_id)
            else:
                source = await _resolve(key, user, files, model_knowledge, chat_id)
            sources[key] = _add_source(archive, str(len(sources)), source)
        if 'format' in job:
            style = job['citation_style']
            if style == 'default':
                style = (user.settings.ui or {}).get('documentCitationStyle') if user.settings else None
                style = style or 'gost'
            job['citations'], job['bibliography'] = refs.references({**job, 'sources': sources}, style)
        archive.writestr('job.json', JSONCodec.dumps({**job, 'sources': sources}))
    return payload.getvalue()


async def show_citation(file_id, version, locator, user, *, viewer=False):
    """Reopen the exact selection as the current reader, with no chat or model grants."""
    from html import escape

    from open_webui.utils.document_worker import render_document
    from open_webui.utils.document_render import html_document

    if not re.fullmatch(r'[\w-]{1,128}', file_id) or not re.fullmatch('[a-f0-9]{64}', version):
        raise PermissionError
    position = refs.location(locator)
    source = await _resolve(file_id, user, None, None, None, citation=True)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as archive:
        info = _add_source(archive, '0', source)
        if info['version'] != version:
            raise SourceChanged('Source changed')
        name = info['name']
        caption = f'RelRAG · {position} · версия {version[:12]}'
        if viewer:
            job = dict(sources={file_id: info}, focus=locator)
        elif locator == 'file':
            link = {'label': 'Открыть вложение', 'url': f'{refs.public_base()}/api/v1/files/{file_id}/content'}
            return html_document(name, f'<h2>{escape(name)}</h2><p>{caption}</p>' + refs.anchor(link))
        else:
            # A verified read can display a full element referenced by a paraphrase.
            # The restricted copy path is only used for document creation.
            info.pop('reference', None)
            block = {'source': file_id, 'version': version, **refs.selection(locator)}
            job = dict(
                format='html',
                title=name,
                content='',
                blocks=[{'heading': name}, {'text': caption}, block],
                sources={file_id: info},
            )
        archive.writestr('job.json', JSONCodec.dumps(job))
    result = await render_document(payload.getvalue())
    if not viewer:
        return result
    return {
        'name': name,
        'caption': caption,
        'target': JSONCodec.loads(result),
        'original': base64.b64encode(source[1]).decode('ascii'),
        'indexed': source[2],
    }
